"""`make e2e-tap` helpers (stdlib only). run.sh drives the live stack; this file asserts what it saved.

  check.py tones DIR    caller.wav 440 Hz and agent.wav 1000 Hz, 8 kHz mono, SECONDS long
  check.py verify OUT   asserts every case from OUT/facts, OUT/r/*.txt, OUT/events.log, OUT/calls/<uuid>/

A tap's left channel is what FreeSWITCH reads from the tapped leg (caller), the right what it writes
(agent). On the inbound leg that is 440 Hz left and 1000 Hz right; on the generator leg it is reversed.
Distinct tones catch swapped, duplicated or silent channels. Pure tones keep Silero VAD quiet.
"""

import array
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import wave
from urllib.parse import unquote

CALLER_HZ, AGENT_HZ, SECONDS = 440, 1000, 150
TAP_URL = "wss://tap-receiver:9300/tap"
WIN = 0.1
SILENT_DB, TONE_DB = -60.0, -40.0
EDGE = 0.5
FRAME_S = 0.02
fails: list[str] = []
OUT = ""
F: dict[str, list[str]] = {}
EV: list[dict] = []


def check(ok: object, what: str) -> bool:
    print(("ok   " if ok else "FAIL ") + what, flush=True)
    if not ok:
        fails.append(what)
    return bool(ok)


def tones(out: str) -> None:
    os.makedirs(out, exist_ok=True)
    for name, hz in (("caller", CALLER_HZ), ("agent", AGENT_HZ)):
        pcm = array.array(
            "h", (int(8000 * math.sin(2 * math.pi * hz * i / 8000)) for i in range(8000 * SECONDS))
        )
        if sys.byteorder == "big":
            pcm.byteswap()
        with wave.open(os.path.join(out, f"{name}.wav"), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(pcm.tobytes())
    print(f"tones written to {out}")


_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_HEADER = re.compile(r"([A-Za-z][A-Za-z0-9_-]*): (.*)")


def parse_events(text: str) -> list[dict]:
    """fs_cli `/event plain` output: header lines in any order (maybe URL-encoded), then a one-line
    JSON body, which ends the event."""
    events, headers = [], {}
    for line in _ANSI.sub("", text).splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                body = json.loads(line)
            except ValueError:
                continue
            events.append(
                {
                    "name": headers.get("Event-Subclass", ""),
                    "uuid": headers.get("Unique-ID", ""),
                    "tap": headers.get("Tap-Name", ""),
                    "body": body if isinstance(body, dict) else {},
                }
            )
            headers = {}
        elif m := _HEADER.fullmatch(line):
            headers[m[1]] = unquote(m[2])
    return events


def parse_json(text: str) -> dict | None:
    a, b = text.find("{"), text.rfind("}")
    try:
        value = json.loads(text[a : b + 1]) if 0 <= a < b else None
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def read_wav(path: str) -> tuple[int, array.array, array.array]:
    with wave.open(path, "rb") as w:
        if w.getnchannels() != 2 or w.getsampwidth() != 2:
            raise ValueError("expected 16-bit stereo")
        rate, a = w.getframerate(), array.array("h", w.readframes(w.getnframes()))
    if sys.byteorder == "big":
        a.byteswap()
    return rate, a[0::2], a[1::2]


def wav_seconds(path: str) -> float:
    with wave.open(path, "rb") as w:
        return w.getnframes() / w.getframerate()


def levels(x: array.array, rate: int) -> list[float]:
    """dBFS of each WIN-long window."""
    n, out = int(rate * WIN), []
    for i in range(0, len(x) - n + 1, n):
        p = sum(v * v for v in x[i : i + n]) / n
        out.append(10 * math.log10(p / 32768**2) if p else -120.0)
    return out


def silent_runs(db: list[float]) -> list[tuple[float, float]]:
    """(start_s, len_s) of silences of 0.3 s or more that touch neither the first nor the last EDGE s."""
    runs, start, edge = [], None, round(EDGE / WIN)
    for i, v in enumerate([*db, 0.0]):
        if v < SILENT_DB and start is None:
            start = i
        elif v >= SILENT_DB and start is not None:
            if i - start >= 3 and start >= edge and i <= len(db) - edge:
                runs.append((round(start * WIN, 1), round((i - start) * WIN, 1)))
            start = None
    return runs


def goertzel(x: array.array, rate: int, hz: float) -> float:
    k = 2 * math.cos(2 * math.pi * hz / rate)
    s1 = s2 = 0.0
    for v in x:
        s1, s2 = v + k * s1 - s2, s1
    return s1 * s1 + s2 * s2 - k * s1 * s2


def channel(label: str, x: array.array, rate: int, want: int, other: int | None) -> list[float]:
    """Checks the first and the last whole second of steady audio carry `want`, not `other`.
    other None (the far channel is not a test tone, as in c8): the other test tone."""
    if other is None:
        other = CALLER_HZ if want == AGENT_HZ else AGENT_HZ
    db, k = levels(x, rate), round(1 / WIN)
    good = [i for i in range(round(EDGE / WIN), len(db) - k + 1) if all(v > TONE_DB for v in db[i : i + k])]
    if check(good, f"{label}: carries 1 s of audio above {TONE_DB:.0f} dBFS"):
        for i in sorted({good[0], good[-1]}):
            seg = x[int(i * WIN * rate) : int((i * WIN + 1) * rate)]
            p_want, p_other = goertzel(seg, rate, want), goertzel(seg, rate, other)
            check(p_want > 100 * p_other, f"{label} at {i * WIN:.1f} s is the {want} Hz tone, not {other} Hz")
    return db


def load(out: str) -> None:
    global OUT, F, EV
    OUT, F = out, {}
    try:
        with open(f"{out}/facts") as f:
            for line in f:
                key, _, value = line.strip().partition(" ")
                F.setdefault(key, []).append(value)
    except OSError:
        pass
    try:
        with open(f"{out}/events.log", errors="replace") as f:
            EV = parse_events(f.read())
    except OSError:
        EV = []


def one(key: str) -> str | None:
    return F.get(key, [None])[0]


def reply(name: str) -> str:
    try:
        with open(f"{OUT}/r/{name}.txt") as f:
            return f.read().strip()
    except OSError:
        return ""


def js(name: str) -> dict:
    return parse_json(reply(name)) or {}


def ev(kind: str, uuid: str, tap: str | None = "default") -> list[dict]:
    return [
        e for e in EV if e["name"] == f"audio_tap::{kind}" and e["uuid"] == uuid and tap in (None, e["tap"])
    ]


def delta(case: str, field: str, a: str = "stats0", b: str = "stats1") -> float | None:
    x, y = js(f"{case}.{a}"), js(f"{case}.{b}")
    return y.get(field, 0) - x.get(field, 0) if x and y else None


def folder(label, uuid, left, right, status=None, reason="hangup", paused_s=0.0, base_tol=0.3) -> dict | None:
    """Checks every tapped call shares. status: rec-controller's expected tap.status; None when it does not
    record the leg. paused_s: the pause the receiver filled with silence (host-timed, so looser)."""
    d = f"{OUT}/calls/{uuid}"
    try:
        with open(f"{d}/tap-stats.json") as f:
            st = json.load(f)
        rate, lx, rx = read_wav(f"{d}/tap-stereo.wav")
    except (OSError, ValueError, TypeError) as e:
        check(False, f"{label}: tap-stereo.wav and tap-stats.json saved for {uuid} ({type(e).__name__})")
        return None
    secs = len(lx) / rate
    print(f"     {label} {uuid}: tap {secs:.2f} s, tap-stats {st}", flush=True)
    stops = ev("stopped", uuid)
    stop = stops[-1]["body"] if stops else {}
    check(
        len(stops) == 1 and stop.get("reason") == reason,
        f"{label}: one audio_tap::stopped, reason {reason} ({stop})",
    )
    check(st["complete"] is True, f"{label}: tap-stats complete (the stop message arrived and was saved)")
    total = stop.get("frames_sent", -1) + stop.get("frames_dropped", 0)
    got = st["frames_received"] + st["frames_missing"]
    check(
        got == total, f"{label}: received + missing ({got}) == module frames_sent + frames_dropped ({total})"
    )
    want_s = got * FRAME_S + paused_s
    check(
        abs(want_s - secs) <= (1.5 if paused_s else 0.2),
        f"{label}: file length {secs:.2f} s fits the frame count ({want_s:.2f} s)",
    )
    info = {"st": st, "secs": secs, "stop": stop}
    info["left"] = channel(f"{label} left/caller", lx, rate, left, right) if left else levels(lx, rate)
    info["right"] = channel(f"{label} right/agent", rx, rate, right, left) if right else levels(rx, rate)
    if status is None:
        return info
    try:
        with open(f"{d}/metadata.json") as f:
            meta = json.load(f)
        base = wav_seconds(f"{d}/baseline-stereo.wav")
        with open(f"{d}/tap-stereo.wav", "rb") as f:
            sha = hashlib.sha256(f.read()).hexdigest()
    except (OSError, ValueError, wave.Error, EOFError) as e:
        check(False, f"{label}: metadata.json and baseline-stereo.wav saved ({type(e).__name__})")
        return info
    tap = meta.get("tap", {})
    print(
        f"     {label}: metadata tap {tap}, duration_s {meta.get('duration_s')}, baseline {base:.2f} s",
        flush=True,
    )
    check(meta.get("call_uuid") == uuid, f"{label}: metadata names the call")
    consistent = "ok" if st["complete"] and not st["frames_missing"] else "partial"
    check(
        tap.get("status") == consistent == status,
        f"{label}: metadata tap.status {tap.get('status')} (want {status}; tap-stats say {consistent})",
    )
    check(
        tap.get("frames_dropped") == st["frames_missing"] and tap.get("reconnects") == st["reconnects"],
        f"{label}: metadata tap counts match tap-stats",
    )
    check(
        meta.get("files", {}).get("tap", {}).get("sha256") == sha,
        f"{label}: metadata sha256 is the saved tap file",
    )
    if base_tol is not None:
        check(
            abs(secs - base) <= base_tol, f"{label}: tap {secs:.2f} s as long as the recording {base:.2f} s"
        )
    info.update(meta=meta, base=base)
    return info


def runs_check(label: str, db: list[float], want: list[float], tol: float) -> None:
    runs = silent_runs(db)
    ok = len(runs) == len(want) and all(abs(r[1] - w) <= tol for r, w in zip(runs, want, strict=False))
    check(ok, f"{label}: silences {runs}, want lengths {want} (+-{tol} s)")


def c1() -> None:
    """Three concurrent calls: start, status, stats, connect, stop at hangup, reload, refused unload."""
    labels = [k for k in ("c1a", "c1b", "c1c") if one(f"{k}.i")]
    check(len(labels) == 3, "c1: three concurrent calls answered and tapped by rec-controller")
    for k in labels:
        i = one(f"{k}.i")
        st = js(f"{k}.mid")
        fmt = {f: st.get(f) for f in ("state", "rate", "channels", "subprotocol", "paused", "muted")}
        check(
            fmt
            == {
                "state": "connected",
                "rate": 16000,
                "channels": 2,
                "subprotocol": "audio-tap.v1",
                "paused": False,
                "muted": False,
            },
            f"{k}: mid-call status {fmt}",
        )
        check(
            st.get("frames_sent", 0) >= 600 and st.get("frames_dropped") == 0 and st.get("reconnects") == 0,
            f"{k}: 12 s in, >= 600 frames sent, none dropped, no reconnect ({st.get('frames_sent')})",
        )
        check(
            isinstance(st.get("last_ping_rtt_ms"), int | float),
            f"{k}: a ping was answered (last_ping_rtt_ms {st.get('last_ping_rtt_ms')})",
        )
        con = ev("connect", i)
        body = con[0]["body"] if con else {}
        check(
            len(con) == 1 and body.get("url") == TAP_URL and body.get("subprotocol") == "audio-tap.v1",
            f"{k}: one audio_tap::connect to {TAP_URL} with audio-tap.v1 ({body})",
        )
        bad = [kind for kind in ("reconnect", "connect_failed", "disconnect", "overrun") if ev(kind, i)]
        check(not bad, f"{k}: no reconnect, connect_failed, disconnect or overrun events ({bad})")
        f = folder(k, i, CALLER_HZ, AGENT_HZ, "ok")
        if f:
            check(
                f["stop"].get("frames_dropped") == 0 and not f["st"]["gaps"], f"{k}: nothing dropped, no gaps"
            )
            check(
                f["meta"].get("caller") == one(f"{k}.cid"),
                f"{k}: the folder holds this call (caller {one(f'{k}.cid')})",
            )
            check(
                not silent_runs(f["left"]) and not silent_runs(f["right"]), f"{k}: no silence inside the tap"
            )
    mid = js("c1.mid-stats")
    check(
        mid.get("active_taps", 0) >= 3 and mid.get("connected_taps", 0) >= 3,
        f"c1: stats: {mid.get('active_taps')} active, {mid.get('connected_taps')} connected taps",
    )
    check(
        delta("c1", "taps_started") == 3,
        f"c1: taps_started rose by exactly 3 ({delta('c1', 'taps_started')})",
    )
    check(
        reply("c1.reload").startswith("+OK"),
        f"c1: reloadxml then audio_tap reload answers +OK ({reply('c1.reload')!r})",
    )
    after = js("c1a.after-reload")
    check(
        after.get("state") == "connected" and after.get("reconnects") == 0,
        "c1: the reload did not cut the live tap",
    )
    check(
        reply("c1.unload").startswith("-ERR") and "true" in reply("c1.module"),
        f"c1: unload refused while taps run, module still loaded ({reply('c1.unload')!r})",
    )


def c2() -> None:
    """Pause and resume on the rec-controller tap; DTMF while paused and after."""
    i = one("c2.i")
    if not check(i, "c2: call answered and tapped"):
        return
    p1, p2, after = js("c2.paused"), js("c2.paused2"), js("c2.after")
    check(
        reply("c2.pause").startswith("+OK") and reply("c2.resume").startswith("+OK"),
        "c2: pause and resume answer +OK",
    )
    check(p1.get("paused") is True and p2.get("paused") is True, "c2: status says paused during the pause")
    check(
        p1.get("dtmf_suppressed", 0) >= 1,
        f"c2: DTMF during the pause counted as suppressed ({p1.get('dtmf_suppressed')})",
    )
    sent = p2.get("frames_sent", -1) - p1.get("frames_sent", 0)
    check(0 <= sent <= 2, f"c2: no frames sent while paused ({sent} in 2 s)")
    check(
        after.get("paused") is False
        and after.get("reconnects") == 0
        and after.get("dtmf_suppressed") == p1.get("dtmf_suppressed"),
        f"c2: resumed, no reconnect, later DTMF not suppressed ({after.get('dtmf_suppressed')})",
    )
    check(
        not ev("disconnect", i), "c2: the receiver kept the connection through pause, resume and DTMF events"
    )
    pause = float(one("c2.pause_s") or 0)
    f = folder("c2", i, CALLER_HZ, AGENT_HZ, "ok", paused_s=pause)
    if f:
        check(f["st"]["frames_missing"] == 0, "c2: the pause is not counted as loss")
        runs_check("c2 left", f["left"], [pause], 1.5)
        runs_check("c2 right", f["right"], [pause], 1.5)


def c3() -> None:
    """SIP hold from the generator leg, then uuid_audio read mute on the tapped leg."""
    i = one("c3.i")
    if not check(i, "c3: call answered and tapped"):
        return
    h1, h2, after, muted = js("c3.held1"), js("c3.held2"), js("c3.after"), js("c3.audio-muted")
    check(
        reply("c3.hold").startswith("+OK") and reply("c3.unhold").startswith("+OK"),
        "c3: uuid_hold and uuid_hold off answer +OK",
    )
    held = h2.get("frames_sent", 10**6) - h1.get("frames_sent", 0)
    check(held <= 25, f"c3: no audio reaches the tap while the far end holds (LIMITS): {held} frames in 4 s")
    resumed = after.get("frames_sent", 0) - h2.get("frames_sent", 10**6)
    check(resumed >= 150, f"c3: audio flows again after unhold ({resumed} frames in 4 s)")
    check(
        after.get("reconnects") == 0 and not ev("disconnect", i),
        "c3: the receiver accepted the hold and unhold events",
    )
    check(
        muted.get("muted") is False and delta("c3", "mutes_applied") == 0,
        "c3: uuid_audio mute is not a tap mute (muted false, mutes_applied unchanged)",
    )
    f = folder("c3", i, CALLER_HZ, AGENT_HZ, "ok", base_tol=None)
    if f:
        hold, mute, dur = (
            float(one("c3.hold_s") or 0),
            float(one("c3.mute_s") or 0),
            f.get("meta", {}).get("duration_s", 0),
        )
        runs_check("c3 left (uuid_audio read mute)", f["left"], [mute], 1.5)
        runs_check("c3 right (not muted)", f["right"], [], 0)
        check(
            dur - hold - 2 <= f["secs"] <= dur - hold + 1.5,
            f"c3: the held {hold:.0f} s are absent from the tap ({f['secs']:.1f} s of a {dur} s call)",
        )
        if "base" in f:
            print(
                f"     c3: record_session baseline {f['base']:.2f} s vs tap {f['secs']:.2f} s (matrix row 36)"
            )


ERRORS = {
    "usage": "-USAGE",
    "nochannel": "-ERR no such channel",
    "notap": "-ERR no such tap",
    "badname": "-ERR",
    "badreason": "-ERR reason",
    "dup": "-ERR a tap of this name already runs",
    "field": "-ERR",
    "rate": "-ERR",
    "ws": "-ERR",
    "header": "-ERR",
}


def c4() -> None:
    """Generator leg: dialplan app, API errors, options, refused handshakes, stop reasons, max-taps."""
    g = one("c4.g")
    if not check(g and one("c4.i"), "c4: call answered"):
        return
    check(
        js("c4.g-default").get("state") == "connected", "c4: the dialplan application started a connected tap"
    )
    check(reply("c4.version") == "0.1.0", f"c4: audio_tap version is 0.1.0 ({reply('c4.version')!r})")
    for name, want in ERRORS.items():
        got = reply(f"c4.err-{name}")
        check(got.startswith(want), f"c4: {name} refused with {want!r} ({got!r})")
    x = js("c4.x-status")
    check(
        reply("c4.x-start") == "+OK"
        and x.get("name") == "x"
        and x.get("rate") == 8000
        and x.get("channels") == 1,
        f"c4: options name/rate/mix reach the tap (rate {x.get('rate')}, channels {x.get('channels')})",
    )
    check(
        ev("connect", g, "x") and ev("disconnect", g, "x"),
        "c4: tap x connects (bearer, mTLS ok), then the receiver closes it (takes default 16 kHz only)",
    )
    check(
        js("c4.d-status").get("subprotocol") == "audio.drachtio.org",
        "c4: the subprotocol option reaches the tap",
    )
    for name, why in (
        ("d", "the receiver does not select audio.drachtio.org"),
        ("b", "a wrong per-start bearer gets 401"),
        ("ip", "the receiver's IP fails the certificate host-name check"),
    ):
        check(
            reply(f"c4.{name}-start") == "+OK"
            and ev("connect_failed", g, name)
            and not ev("connect", g, name),
            f"c4: tap {name} never connects, only connect_failed: {why}",
        )
    url = js("c4.q-status").get("url", "e2e-query-secret")
    check("e2e-query-secret" not in url, f"c4: status hides the URL query ({url})")
    xs = ev("stopped", g, "x")
    check(
        reply("c4.x-stop") == "+OK" and xs and xs[-1]["body"].get("reason") == "api",
        "c4: stop without a reason stops with reason api",
    )
    check(reply("c4.stop-default") == "+OK", "c4: stop with a custom reason answers +OK")
    f = folder("c4 generator leg", g, AGENT_HZ, CALLER_HZ, reason="e2e.custom-1")
    if f:
        print("     c4: known gap: a mid-call stop still saves complete=true (matrix probably-wrong #2)")
    fill = reply("c4.max-fill").splitlines()
    started = int(fill[-1].split()[-1]) if fill and fill[-1].startswith("started ") else -1
    refusal = fill[0] if len(fill) > 1 else ""
    before, mx = int(one("c4.max_before") or -1), int(one("c4.max_taps") or -1)
    s0, s1 = js("c4.max-stats0"), js("c4.max-stats1")
    check(
        started == mx - before > 0,
        f"c4: {started} more taps started from {before} active, up to max-taps {mx}",
    )
    check(refusal.startswith("-ERR max-taps reached"), f"c4: the next start is refused ({refusal!r})")
    check(s1.get("active_taps") == mx, f"c4: active_taps {s1.get('active_taps')} == max-taps {mx}")
    check(
        s1.get("taps_refused", 0) - s0.get("taps_refused", 0) == 1,
        "c4: the refusal counts once in taps_refused",
    )
    check(
        js("c4.m1-status").get("state") in ("connecting", "reconnecting"),
        "c4: a tap to a closed port is connecting or reconnecting",
    )
    ms = [
        e
        for e in EV
        if e["name"] == "audio_tap::stopped" and e["uuid"] == g and re.fullmatch(r"m\d+", e["tap"])
    ]
    check(
        len(ms) == started and all(e["body"].get("reason") == "hangup" for e in ms),
        f"c4: the hangup stopped all {started} named taps with reason hangup ({len(ms)})",
    )


def c5() -> None:
    """Receiver restart mid-call: disconnect, connect_failed, overrun, reconnect, resume with a gap."""
    i = one("c5.i")
    if not check(i, "c5: call answered and tapped"):
        return
    up, down, back = js("c5.up"), js("c5.down"), js("c5.back")
    check(up.get("state") == "connected", "c5: connected before the restart")
    check(
        down.get("state") in ("connecting", "reconnecting") and down.get("last_error"),
        f"c5: receiver down: state {down.get('state')}, last_error {down.get('last_error')!r}",
    )
    check(
        back.get("state") == "connected"
        and back.get("reconnects", 0) >= 1
        and back.get("frames_dropped", 0) >= 1,
        f"c5: back: {back.get('reconnects')} reconnects, {back.get('frames_dropped')} frames dropped",
    )
    for kind in ("disconnect", "connect_failed", "reconnect"):
        check(ev(kind, i), f"c5: audio_tap::{kind} fired")
    rec = ev("reconnect", i)
    check(
        rec and rec[0]["body"].get("subprotocol") == "audio-tap.v1",
        "c5: the reconnect event names audio-tap.v1",
    )
    over = ev("overrun", i)
    check(
        over and all(e["body"].get("frames_dropped", 0) > 0 for e in over),
        "c5: audio_tap::overrun with frames_dropped > 0 (outage > buffer-seconds)",
    )
    for field in ("disconnects", "connect_failures"):
        check((delta("c5", field) or 0) >= 1, f"c5: stats {field} rose ({delta('c5', field)})")
    f = folder("c5", i, CALLER_HZ, AGENT_HZ, "partial")
    if f:
        st, stop = f["st"], f["stop"]
        check(
            stop.get("frames_dropped", 0) >= 1
            and st["frames_missing"] >= stop["frames_dropped"]
            and st["gaps"]
            and st["reconnects"] >= 1,
            f"c5: tap-stats: reconnect, gap>=drops ({st['frames_missing']} >= {stop.get('frames_dropped')})",
        )
        lost = st["frames_missing"] * FRAME_S
        runs_check("c5 left (gap kept in time)", f["left"], [lost], 0.6)
        runs_check("c5 right (gap kept in time)", f["right"], [lost], 0.6)


def c6() -> None:
    """Receiver frozen 55 s while the tap is paused: ping timeout, reconnect, pause replayed, no loss."""
    i = one("c6.i")
    if not check(i, "c6: call answered and tapped"):
        return
    frozen, back = js("c6.frozen"), js("c6.back")
    check(
        frozen.get("paused") is True and frozen.get("state") in ("connecting", "reconnecting"),
        f"c6: frozen receiver: the paused tap dropped the dead connection (state {frozen.get('state')})",
    )
    check(
        (delta("c6", "ping_timeouts") or 0) >= 1,
        f"c6: stats ping_timeouts rose ({delta('c6', 'ping_timeouts')})",
    )
    check(
        back.get("state") == "connected" and back.get("reconnects", 0) >= 1,
        "c6: reconnected after the receiver thawed",
    )
    check(ev("disconnect", i) and ev("reconnect", i), "c6: audio_tap::disconnect and ::reconnect fired")
    pause = float(one("c6.pause_s") or 0)
    f = folder("c6", i, CALLER_HZ, AGENT_HZ, "ok", paused_s=pause)
    if f:
        check(
            f["stop"].get("frames_dropped") == 0 and f["st"]["frames_missing"] == 0,
            "c6: nothing lost: paused audio not buffered, replayed pause not loss (matrix rows 41, 42)",
        )
        runs_check("c6 left", f["left"], [pause], 2.0)
        runs_check("c6 right", f["right"], [pause], 2.0)


def c7() -> None:
    """tap-receiver refuses clients before the upgrade."""
    probes = dict((line.split(" ", 1) + [""])[:2] for line in reply("c7.probes").splitlines() if line)
    check(
        "nocert" in probes and not probes["nocert"].startswith("HTTP/"),
        "c7: no client certificate: TLS refused, no HTTP answer",
    )
    check(
        probes.get("api", "").startswith("HTTP/1.1 403"),
        f"c7: a dev-CA certificate that is not freeswitch gets 403 ({probes.get('api')!r})",
    )
    check(
        probes.get("freeswitch", "").startswith("HTTP/1.1 401"),
        f"c7: the freeswitch certificate without the bearer gets 401 ({probes.get('freeswitch')!r})",
    )


def c8() -> None:
    """Conference mute and hold of the generator leg (CONFERENCE=on)."""
    g = one("c8.g")
    if not check(g, "c8: conference call answered"):
        return
    m, h, a = js("c8.muted"), js("c8.held"), js("c8.after")
    check(
        m.get("muted") is True and h.get("muted") is True and a.get("muted") is False,
        "c8: status muted during mute and hold, not after",
    )
    check(
        (delta("c8", "mutes_applied") or 0) >= 2 and (delta("c8", "unmutes_applied") or 0) >= 2,
        "c8: mutes_applied and unmutes_applied rose by 2",
    )
    mute, hold = float(one("c8.mute_s") or 0), float(one("c8.hold_s") or 0)
    check(
        (delta("c8", "frames_silenced") or 0) >= 50 * (mute + hold - 2),
        f"c8: frames_silenced {delta('c8', 'frames_silenced')}",
    )
    f = folder("c8 member", g, AGENT_HZ, None)
    if f:
        check(f["st"]["frames_missing"] == 0, "c8: frames keep coming while muted")
        runs_check("c8 left (member's own audio)", f["left"], [mute, hold], 1.5)


def overall() -> None:
    a, b = js("run.stats0"), js("run.stats1")
    if check(a and b, "run: stats read at start and end"):
        for field in ("server_stops", "invalid_server_messages", "binary_rejected", "format_errors"):
            check(
                b.get(field, 0) == a.get(field, 0),
                f"run: {field} unchanged ({a.get(field)} -> {b.get(field)})",
            )
        check(not b.get("network_thread_dead"), "run: the network thread is alive")
    check(EV, f"run: the listener captured {len(EV)} audio_tap events")
    check(
        not [e for e in EV if e["name"] == "audio_tap::server_message"],
        "run: no server_message events (our receiver sends none)",
    )


CASES = (c1, c2, c3, c4, c5, c6, c7, c8, overall)


def verify(out: str) -> None:
    load(out)
    for case in CASES:
        name = case.__name__
        if one(f"skip.{name}") is not None:
            print(f"skip {name}: {one(f'skip.{name}')}")
            continue
        print(f"--- {name}: {(case.__doc__ or '').strip()}", flush=True)
        try:
            case()
        except Exception as e:
            check(False, f"{name}: {type(e).__name__}: {e}")
    print(f"{len(fails)} failed" if fails else "all passed")


def forget(db: str, uuids: list[str]) -> int:
    """Deletes the api rows (calls, live_turns) of the given test calls; returns the calls removed."""
    uuids = [u for u in uuids if re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", u)]
    if not uuids:
        return 0
    marks = ",".join("?" * len(uuids))
    con = sqlite3.connect(db, timeout=30)
    try:
        with con:
            con.execute(f"DELETE FROM live_turns WHERE call_uuid IN ({marks})", uuids)  # noqa: S608
            return con.execute(f"DELETE FROM calls WHERE uuid IN ({marks})", uuids).rowcount  # noqa: S608
    finally:
        con.close()


if __name__ == "__main__":
    if sys.argv[1] == "tones":
        tones(sys.argv[2])
    elif sys.argv[1] == "forget":
        print(f"removed {forget(sys.argv[2], sys.argv[3:])} test call rows from the api database")
    else:
        verify(sys.argv[2])
        sys.exit(1 if fails else 0)
