"""`make e2e-fake` helpers, run in the api image.

  check.py tones DIR             write the scenario audio: caller 440 Hz, agent 1000 Hz, 20 s each,
                                 then one piper sentence per side (scenario-runner image)
  check.py verify UUID DATA_DIR  check the tapped call's files and its status through the ui and api

Distinct tones per side catch swapped, duplicated or silent channels. The speech after the tones
is what the VAD in tap-receiver and insights-worker needs before they call the (fake) models.
"""

import glob
import json
import math
import os
import struct
import sys
import time
import wave

import httpx

CALLER_HZ, AGENT_HZ, SECONDS = 440, 1000, 20
SPEECH = (
    ("caller", "en_US-joe-medium", "Hello, I am calling about my last bill."),
    ("agent", "en_US-kristin-medium", "Thank you, let me check that for you."),
)
MIN_DBFS = -40.0  # a played tone is around -13 dBFS; silence or comfort noise is far below this
ORIGIN = "https://localhost:8443"
fails: list[str] = []


def check(ok: bool, what: str) -> None:
    print(("ok   " if ok else "FAIL ") + what, flush=True)
    if not ok:
        fails.append(what)


def tones(out: str) -> None:
    from scenario_runner.render import piper, to_8k  # only in the scenario-runner image

    os.makedirs(out, exist_ok=True)
    gap = b"\0\0" * 4000  # 0.5 s
    said = {s: to_8k(*piper(v, t)).tobytes() for s, v, t in SPEECH}
    for name, hz in (("caller", CALLER_HZ), ("agent", AGENT_HZ)):
        tone = b"".join(
            struct.pack("<h", int(8000 * math.sin(2 * math.pi * hz * i / 8000)))
            for i in range(8000 * SECONDS)
        )
        # Caller speaks, then agent; each side is silent while the other talks.
        speech = b"".join(gap + (said[s] if s == name else b"\0" * len(said[s])) for s, _, _ in SPEECH)
        with wave.open(os.path.join(out, f"{name}.wav"), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(tone + speech + gap)
    print(f"tones and speech written to {out}")


def goertzel(x: list[float], rate: int, hz: float) -> float:
    """Power of one frequency, normalised so a full-scale sine gives about 0.25."""
    k = 2 * math.cos(2 * math.pi * hz / rate)
    s1 = s2 = 0.0
    for v in x:
        s1, s2 = v + k * s1 - s2, s1
    return (s1 * s1 + s2 * s2 - k * s1 * s2) / (len(x) * len(x))


def channels(path: str) -> tuple[int, float, list[list[float]]]:
    with wave.open(path, "rb") as w:
        rate, n, frames = w.getframerate(), w.getnframes(), w.readframes(w.getnframes())
        assert w.getnchannels() == 2 and w.getsampwidth() == 2, "expected 16-bit stereo"
    samples = struct.unpack(f"<{n * 2}h", frames)
    return rate, n / rate, [[s / 32768 for s in samples[c::2]] for c in (0, 1)]


def audio(path: str, label: str) -> float:
    rate, seconds, (left, right) = channels(path)
    print(f"{label}: {rate} Hz, {seconds:.2f} s")
    sides = (("left/caller", left, CALLER_HZ, AGENT_HZ), ("right/agent", right, AGENT_HZ, CALLER_HZ))
    for side, x, want, other in sides:
        rms = math.sqrt(sum(v * v for v in x) / max(len(x), 1))
        dbfs = 20 * math.log10(rms) if rms else -120.0
        mid = x[rate * SECONDS // 4 : 3 * rate * SECONDS // 4]  # the tone part, clear of ringing and speech
        p_want, p_other = goertzel(mid, rate, want), goertzel(mid, rate, other)
        print(f"  {side}: rms {dbfs:.1f} dBFS, {want} Hz power {p_want:.2e}, {other} Hz power {p_other:.2e}")
        check(dbfs > MIN_DBFS, f"{label} {side} carries audio ({dbfs:.1f} dBFS > {MIN_DBFS})")
        check(p_want > 100 * p_other, f"{label} {side} is the {want} Hz tone, not the {other} Hz one")
    return seconds


def verify(uuid: str, data: str) -> None:
    folders = glob.glob(f"{data}/*/*/*/{uuid}")
    check(len(folders) == 1, f"one call folder for {uuid}")
    if not folders:
        return
    folder = folders[0]
    print("files:", sorted(os.listdir(folder)))
    tap_s = audio(f"{folder}/tap-stereo.wav", "tap")
    base_s = audio(f"{folder}/baseline-stereo.wav", "baseline")
    check(abs(tap_s - base_s) < 0.2, f"tap length {tap_s:.2f} s matches the recording {base_s:.2f} s")
    stats = json.load(open(f"{folder}/tap-stats.json"))
    print("tap-stats:", stats)
    check(stats["complete"] is True, "tap-stats: complete (the tap sent stop)")
    check(stats["frames_missing"] == 0 and stats["reconnects"] == 0,
          "tap-stats: no missing frames (tail loss at stop counts too), no reconnects")
    check(abs(stats["frames_received"] * 0.02 - tap_s) < 0.1, "frames received match the tap file length")
    meta = json.load(open(f"{folder}/metadata.json"))
    keys = ("source", "caller", "callee", "started_at", "duration_s", "tap")
    print("metadata:", {k: meta.get(k) for k in keys})
    call_s = meta["duration_s"]
    check(abs(call_s - tap_s) < 1.5, f"tap length {tap_s:.2f} s matches call duration {call_s} s")
    check(folder.endswith(uuid) and meta["source"] == "scenario:tapcheck", "metadata names the scenario call")

    password = open("/run/secrets/ui_password").read().strip()
    ca = "/run/secrets/ca.crt"
    with httpx.Client(base_url="https://ui:8443", verify=ca, headers={"Origin": ORIGIN}) as ui:
        check(ui.get("/").status_code == 200, "ui serves the app")
        check(ui.post("/api/auth/login", json={"password": password}).status_code == 200, "ui/api login")
        status = None
        for _ in range(60):
            call = ui.get(f"/api/calls/{uuid}").json()["call"]
            status = call["status"]
            if status in ("ready", "failed"):
                break
            time.sleep(2)
        print("api call:", call)
        check(status == "ready", f"api shows the call finished (status {status})")


if __name__ == "__main__":
    if sys.argv[1] == "tones":
        tones(sys.argv[2])
    else:
        verify(sys.argv[2], sys.argv[3])
        sys.exit(1 if fails else 0)
