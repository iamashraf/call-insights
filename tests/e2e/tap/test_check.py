"""check.py passes a good call and fails each wrong one. No containers: python3 -I test_check.py or pytest."""

import array
import hashlib
import json
import math
import os
import sys
import tempfile
import wave

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check  # noqa: E402
from check import AGENT_HZ, CALLER_HZ  # noqa: E402

UUID = "11111111-2222-3333-4444-555555555555"
EVENT = """RECV EVENT
\x1b[0mEvent-Name: CUSTOM
Core-UUID: 0f0f
Event-Subclass: audio_tap%3A%3A{kind}
Unique-ID: {uuid}
Tap-Name: default
Content-Length: 60

{body}
2026-12-06 10:00:00.000 [INFO] mod_audio_tap.c:1 noise: not an event
"""


def wav(path: str, segs: list[tuple[float, int | None, int | None]], rate: int = 16000) -> None:
    """segs: (seconds, left Hz, right Hz); None is digital silence."""
    a = array.array("h")
    for secs, lh, rh in segs:
        for n in range(int(secs * rate)):
            for hz in (lh, rh):
                a.append(int(8000 * math.sin(2 * math.pi * hz * n / rate)) if hz else 0)
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(a.tobytes())


def c2_out(tmp: str, leak=False, swap=False, missing=0, status="ok", reason="hangup", received=200) -> str:
    """A paused call as run.sh saves it: 2 s tone, 3 s pause, 2 s tone."""
    d = f"{tmp}/calls/{UUID}"
    os.makedirs(d)
    os.makedirs(f"{tmp}/r")
    tone = (AGENT_HZ, CALLER_HZ) if swap else (CALLER_HZ, AGENT_HZ)
    wav(f"{d}/tap-stereo.wav", [(2, *tone), (3, *(tone if leak else (None, None))), (2, *tone)])
    wav(f"{d}/baseline-stereo.wav", [(7.1, None, None)], rate=8000)
    stats = {
        "frames_received": received,
        "frames_missing": missing,
        "reconnects": 0,
        "gaps": [],
        "complete": True,
    }
    with open(f"{d}/tap-stats.json", "w") as f:
        json.dump(stats, f)
    with open(f"{d}/tap-stereo.wav", "rb") as f:
        sha = hashlib.sha256(f.read()).hexdigest()
    meta = {
        "call_uuid": UUID,
        "caller": "19921",
        "duration_s": 7.2,
        "tap": {"status": status, "frames_dropped": missing, "reconnects": 0},
        "files": {"tap": {"sha256": sha}},
    }
    with open(f"{d}/metadata.json", "w") as f:
        json.dump(meta, f)

    def status_of(**kw: object) -> str:
        return json.dumps({"state": "connected", "paused": False, "reconnects": 0, "dtmf_suppressed": 1} | kw)

    replies = {
        "c2.pause": "+OK",
        "c2.resume": "+OK",
        "c2.paused": status_of(paused=True, frames_sent=100),
        "c2.paused2": status_of(paused=True, frames_sent=100),
        "c2.after": status_of(frames_sent=300),
    }
    for name, text in replies.items():
        with open(f"{tmp}/r/{name}.txt", "w") as f:
            f.write(text + "\n")
    with open(f"{tmp}/facts", "w") as f:
        f.write(f"c2.g 99999999-2222-3333-4444-555555555555\nc2.i {UUID}\nc2.cid 19921\nc2.pause_s 3\n")
    body = json.dumps({"reason": reason, "frames_sent": 200, "frames_dropped": 0})
    with open(f"{tmp}/events.log", "w") as f:
        f.write(EVENT.format(kind="connect", uuid=UUID, body='{"url":"wss://tap-receiver:9300/tap"}'))
        f.write(EVENT.format(kind="stopped", uuid=UUID, body=body))
    return tmp


def run_c2(**kw: object) -> list[str]:
    with tempfile.TemporaryDirectory() as tmp:
        check.fails.clear()
        check.load(c2_out(tmp, **kw))
        check.c2()
        return list(check.fails)


def test_good_paused_call_passes() -> None:
    assert run_c2() == []


def test_tone_inside_the_pause_fails() -> None:
    assert any("silences" in f for f in run_c2(leak=True))


def test_swapped_channels_fail() -> None:
    assert any("is the 440 Hz tone" in f for f in run_c2(swap=True))


def test_ok_status_with_missing_frames_fails() -> None:
    failed = run_c2(missing=10)
    assert any("tap.status ok (want ok; tap-stats say partial)" in f for f in failed)
    assert any("not counted as loss" in f for f in failed)


def test_wrong_stop_reason_fails() -> None:
    assert any("reason hangup" in f for f in run_c2(reason="api"))


def test_frame_count_that_disagrees_with_the_file_fails() -> None:
    assert any("received + missing" in f for f in run_c2(received=150))


def test_channel_without_a_far_tone_still_checks_the_tone() -> None:
    # c8: the conference member's write side is not a test tone, so folder() passes other=None.
    def tone(hz: int) -> array.array:
        samples = (int(8000 * math.sin(2 * math.pi * hz * n / 16000)) for n in range(3 * 16000))
        return array.array("h", samples)

    check.fails.clear()
    check.channel("own", tone(AGENT_HZ), 16000, AGENT_HZ, None)
    assert check.fails == []
    check.channel("swapped", tone(CALLER_HZ), 16000, AGENT_HZ, None)
    assert any("is the 1000 Hz tone" in f for f in check.fails)


def test_forget_removes_only_the_given_calls() -> None:
    import sqlite3

    keep, gone = "11111111-2222-3333-4444-555555555555", "99999999-2222-3333-4444-555555555555"
    with tempfile.TemporaryDirectory() as tmp:
        db = f"{tmp}/api.sqlite3"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE calls (uuid TEXT PRIMARY KEY, source TEXT)")
        con.execute("CREATE TABLE live_turns (call_uuid TEXT, turn_id TEXT)")
        for u in (keep, gone):
            con.execute("INSERT INTO calls VALUES (?, 'x')", (u,))
            con.execute("INSERT INTO live_turns VALUES (?, '1')", (u,))
        con.commit()
        # A non-uuid argument (an empty fact, a glob, SQL) is ignored, not matched.
        assert check.forget(db, [gone, "", "*", "' OR 1=1 --"]) == 1
        assert check.forget(db, []) == 0
        assert con.execute("SELECT uuid FROM calls").fetchall() == [(keep,)]
        assert con.execute("SELECT call_uuid FROM live_turns").fetchall() == [(keep,)]
        con.close()


def test_events_parse_through_noise_and_encoding() -> None:
    text = "Content-Type: text/event-plain\n" + EVENT.format(
        kind="overrun", uuid=UUID, body='{"frames_dropped":5,"new":5}'
    )
    (e,) = check.parse_events(text)
    want = {
        "name": "audio_tap::overrun",
        "uuid": UUID,
        "tap": "default",
        "body": {"frames_dropped": 5, "new": 5},
    }
    assert e == want


def test_events_parse_whatever_the_header_order() -> None:
    def event(kind: str, uuid: str, tap: str, body: str) -> str:
        return (
            f"Event-Subclass: audio_tap::{kind}\nUnique-ID: {uuid}\nTap-Name: {tap}\n"
            f"Event-Name: CUSTOM\nCore-UUID: 0f0f\nContent-Length: {len(body)}\n\n{body}\n"
        )

    text = event("connect", UUID, "default", '{"url":"u"}') + event("stopped", "u2", "x", '{"reason":"api"}')
    a, b = check.parse_events(text)
    assert (a["name"], a["uuid"], a["tap"], a["body"]) == (
        "audio_tap::connect",
        UUID,
        "default",
        {"url": "u"},
    )
    assert (b["name"], b["uuid"], b["tap"], b["body"]) == ("audio_tap::stopped", "u2", "x", {"reason": "api"})


def test_parse_json_of_fs_cli_replies() -> None:
    assert check.parse_json('{"state":"connected"}\n\n') == {"state": "connected"}
    assert check.parse_json("-ERR no such tap") is None


def test_silent_runs_ignore_the_edges() -> None:
    db = [-10.0] * 10 + [-120.0] * 20 + [-10.0] * 10
    assert check.silent_runs(db) == [(1.0, 2.0)]
    assert check.silent_runs([-120.0] * 4 + [-10.0] * 30 + [-120.0] * 4) == []
    assert check.silent_runs([-10.0] * 10 + [-120.0] * 2 + [-10.0] * 10) == []


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"ok   {t.__name__}")
    print(f"{len(tests)} passed")
