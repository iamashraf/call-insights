import asyncio
import hashlib
import json
import os
import wave
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, BinaryIO

import pytest
from insights.storage import LocalStorage, call_prefix
from rec_controller.controller import Controller

UUID = "6f1c2b3a-1111-4222-8333-944455556666"
ANSWERED = 1764669600_000000  # 2025-12-02T10:00:00Z in microseconds
PREFIX = f"2025/12/02/{UUID}"
AUDIO = b"RIFF" + b"\x01" * 5000


class World:
    def __init__(self, tmp: Path, **kw: Any) -> None:
        self.recordings = tmp / "recordings"
        self.recordings.mkdir()
        self.storage = LocalStorage(tmp / "data")
        self.commands: list[str] = []
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.jobs: list[str] = []
        self.job_failures = 0
        self.spawned: list[asyncio.Future[None]] = []

        async def post_event(kind: str, uuid: str, data: dict[str, Any]) -> None:
            self.events.append((kind, data))

        async def post_job(uuid: str) -> None:
            if self.job_failures:
                self.job_failures -= 1
                raise OSError("worker down")
            assert self.storage.path(f"{PREFIX}/metadata.json").is_file()
            self.jobs.append(uuid)

        async def send(command: str) -> None:
            self.commands.append(command)

        self.controller = Controller(
            self.storage,
            call_prefix,
            post_event,
            post_job,
            send,
            self.recordings,
            "wss://tap-receiver:9300/tap",
            **{"tap_wait": 0.2, "baseline_wait": 0.05, "retry_delay": 0.01, **kw},
        )

    def record(self) -> None:
        (self.recordings / f"{UUID}.wav").write_bytes(AUDIO)

    def tap(self, missing: int = 0, complete: bool = True) -> None:
        self.storage.put(f"{PREFIX}/tap-stereo.wav", b"tap")
        stats: dict[str, object] = {
            "frames_received": 10,
            "frames_missing": missing,
            "reconnects": 1 if missing else 0,
            "gaps": [],
            "complete": complete,
        }
        self.storage.put(f"{PREFIX}/tap-stats.json", json.dumps(stats).encode())

    def metadata(self) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.storage.path(f"{PREFIX}/metadata.json").read_bytes())
        return data


def event(name: str, **over: str) -> dict[str, Any]:
    e = {
        "Event-Name": name,
        "Unique-ID": UUID,
        "Call-Direction": "inbound",
        "Caller-Caller-ID-Number": "1001",
        "Caller-Destination-Number": "1000",
        "Caller-Channel-Created-Time": str(ANSWERED - 1_000000),
        "Caller-Channel-Answered-Time": str(ANSWERED),
        "Caller-Channel-Hangup-Time": "0" if name != "CHANNEL_HANGUP_COMPLETE" else str(ANSWERED + 65_000000),
        "variable_call_source": "softphone",
        "variable_record_path": f"/recordings/{UUID}.wav",
        "variable_sip_call_id": "a84b@host",
    }
    if name == "RECORD_STOP":
        e["Record-File-Path"] = f"/recordings/{UUID}.wav"
    e.update(over)
    return e


def run(tmp: Path, scenario: Callable[[World], Awaitable[None]], **kw: Any) -> None:
    async def main() -> None:
        world = World(tmp, **kw)
        async with asyncio.timeout(10):
            await scenario(world)

    asyncio.run(main())


def test_answer_starts_tap_and_posts_call_started(tmp_path: Path) -> None:
    async def scenario(w: World) -> None:
        await w.controller.handle(event("CHANNEL_ANSWER"))
        await w.controller.handle(event("CHANNEL_ANSWER"))
        await w.controller.drain()
        assert len(w.commands) == 1
        verb, api, uuid, action, url, options = w.commands[0].split(" ")
        assert (verb, api, uuid, action, url) == (
            "bgapi",
            "audio_tap",
            UUID,
            "start",
            "wss://tap-receiver:9300/tap",
        )
        assert json.loads(options) == {
            "metadata": {
                "call_source": "softphone",
                "caller": "1001",
                "callee": "1000",
                "sip_call_id": "a84b@host",
                "call_started_at": "2025-12-02T10:00:00+00:00",
            },
        }
        assert w.events == [
            (
                "call_started",
                {
                    "source": "softphone",
                    "caller": "1001",
                    "callee": "1000",
                    "started_at": "2025-12-02T10:00:00+00:00",
                },
            )
        ]

    run(tmp_path, scenario)


def test_hostile_caller_values_cannot_inject(tmp_path: Path) -> None:
    async def scenario(w: World) -> None:
        evil = "1001 stop'\"\\\n\napi shutdown" + "9" * 500
        await w.controller.handle(
            event("CHANNEL_ANSWER", **{"Caller-Caller-ID-Number": evil, "variable_sip_call_id": evil})
        )
        command = w.commands[0]
        assert len(command.split(" ")) == 6
        assert not set("'\\\n\r") & set(command)
        assert len(command) < 1000

    run(tmp_path, scenario)


@pytest.mark.parametrize(
    "over",
    [
        {"Unique-ID": "x api shutdown"},
        {"Unique-ID": UUID + "\n"},
        {"Call-Direction": "outbound"},
        {"variable_call_source": ""},
        {"variable_call_source": "scenario:../x"},
        {"variable_call_source": "scenario:a--b"},
        {"variable_record_path": ""},
        {"Caller-Channel-Answered-Time": "junk", "Caller-Channel-Created-Time": "0"},
        {"Caller-Channel-Answered-Time": "9" * 40, "Caller-Channel-Created-Time": "9" * 40},
    ],
)
def test_other_legs_ignored(tmp_path: Path, over: dict[str, str]) -> None:
    async def scenario(w: World) -> None:
        w.record()
        for name in ("CHANNEL_ANSWER", "RECORD_STOP", "CHANNEL_HANGUP_COMPLETE"):
            await w.controller.handle(event(name, **over))
        await w.controller.drain()
        assert (w.commands, w.events, w.jobs) == ([], [], [])

    run(tmp_path, scenario)


@pytest.mark.parametrize(
    "order",
    [
        ("RECORD_STOP", "CHANNEL_HANGUP_COMPLETE"),
        ("CHANNEL_HANGUP_COMPLETE", "RECORD_STOP"),
        ("CHANNEL_HANGUP_COMPLETE",),
    ],
)
def test_finished_call_in_any_event_order(tmp_path: Path, order: tuple[str, ...]) -> None:
    async def scenario(w: World) -> None:
        w.record()
        w.tap()
        for name in order:
            await w.controller.handle(event(name))
        await w.controller.drain()
        assert w.storage.path(f"{PREFIX}/baseline-stereo.wav").read_bytes() == AUDIO
        assert not (w.recordings / f"{UUID}.wav").exists()
        assert w.metadata() == {
            "call_uuid": UUID,
            "sip_call_id": "a84b@host",
            "source": "softphone",
            "caller": "1001",
            "callee": "1000",
            "started_at": "2025-12-02T10:00:00+00:00",
            "ended_at": "2025-12-02T10:01:05+00:00",
            "duration_s": 65.0,
            "tap": {"status": "ok", "frames_dropped": 0, "reconnects": 0},
            "files": {
                "baseline": {"name": "baseline-stereo.wav", "sha256": hashlib.sha256(AUDIO).hexdigest()},
                "tap": {"name": "tap-stereo.wav", "sha256": hashlib.sha256(b"tap").hexdigest()},
            },
        }
        assert w.jobs == [UUID]
        assert ("call_ended", {"ended_at": "2025-12-02T10:01:05+00:00", "duration_s": 65.0}) in w.events

    run(tmp_path, scenario)


@pytest.mark.parametrize(
    ("setup", "status"),
    [
        (lambda w: None, "missing"),
        (lambda w: w.tap(missing=3), "partial"),
        (lambda w: w.tap(complete=False), "partial"),
        (lambda w: w.tap(missing=5, complete=False), "partial"),  # tail lost at stop
    ],
)
def test_job_runs_whatever_happened_to_the_tap(
    tmp_path: Path, setup: Callable[[World], None], status: str
) -> None:
    async def scenario(w: World) -> None:
        w.record()
        setup(w)
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE"))
        await w.controller.drain()
        meta = w.metadata()
        assert meta["tap"]["status"] == status
        assert (meta["files"]["tap"] is None) == (status == "missing")
        assert w.jobs == [UUID]

    run(tmp_path, scenario)


def test_max_taps_refusal_still_runs_the_job(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """mod_audio_tap refuses the start with -ERR: no connection, so no tap reaches the receiver."""

    async def scenario(w: World) -> None:
        w.record()
        await w.controller.handle(event("CHANNEL_ANSWER"))
        await w.controller.handle(
            {
                "Event-Name": "BACKGROUND_JOB",
                "Job-Command": "audio_tap",
                "Job-Command-Arg": f"{UUID} start wss://tap-receiver:9300/tap {{}}",
                "_body": "-ERR max-taps reached\n",  # mod_audio_tap.c:765
            }
        )
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE"))
        await w.controller.drain()
        assert w.metadata()["tap"] == {"status": "missing", "frames_dropped": 0, "reconnects": 0}
        assert w.metadata()["files"]["tap"] is None
        assert w.jobs == [UUID]

    caplog.set_level("INFO")
    run(tmp_path, scenario)
    assert "audio_tap start failed" in caplog.text


def test_waits_for_late_tap_stats(tmp_path: Path) -> None:
    async def scenario(w: World) -> None:
        w.record()
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE"))
        await asyncio.sleep(0.2)
        w.tap()
        await w.controller.drain()
        assert w.metadata()["tap"]["status"] == "ok"

    run(tmp_path, scenario, tap_wait=5)


@pytest.mark.parametrize("junk", [b"{", b"[]", b'{"frames_missing":"x"}', b'{"complete":true}'])
def test_corrupt_tap_stats_do_not_stop_the_job(tmp_path: Path, junk: bytes) -> None:
    async def scenario(w: World) -> None:
        w.record()
        w.tap()
        w.storage.put(f"{PREFIX}/tap-stats.json", junk)
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE"))
        await w.controller.drain()
        assert w.metadata()["tap"]["status"] == "missing"
        assert w.jobs == [UUID]

    run(tmp_path, scenario)


def test_no_baseline_means_no_job(tmp_path: Path) -> None:
    async def scenario(w: World) -> None:
        w.tap()
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE"))
        await w.controller.drain()
        assert w.jobs == []
        assert not w.storage.path(f"{PREFIX}/metadata.json").exists()
        assert [k for k, _ in w.events] == ["call_ended"]

    run(tmp_path, scenario)


def test_symlinked_recording_is_refused(tmp_path: Path) -> None:
    async def scenario(w: World) -> None:
        secret = tmp_path / "secret"
        secret.write_bytes(b"password")
        (w.recordings / f"{UUID}.wav").symlink_to(secret)
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE"))
        await w.controller.drain()
        assert w.jobs == [] and secret.exists()
        assert not w.storage.path(f"{PREFIX}/baseline-stereo.wav").exists()

    run(tmp_path, scenario)


def test_job_post_is_retried(tmp_path: Path) -> None:
    async def scenario(w: World) -> None:
        w.record()
        w.job_failures = 2
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE"))
        await w.controller.drain()
        assert w.jobs == [UUID]

    run(tmp_path, scenario)


def test_failing_send_and_posts_are_contained(tmp_path: Path) -> None:
    async def scenario(w: World) -> None:
        async def broken(*args: Any) -> None:
            raise OSError("down")

        w.controller.send = broken
        w.controller.post_event = broken
        w.record()
        await w.controller.handle(event("CHANNEL_ANSWER"))
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE"))
        await w.controller.drain()
        assert w.jobs == [UUID]

    run(tmp_path, scenario)


def test_tap_events_and_failed_jobs_are_logged_without_bodies(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario(w: World) -> None:
        await w.controller.handle(
            {
                "Event-Name": "CUSTOM",
                "Event-Subclass": "audio_tap::connect_failed",
                "Unique-ID": UUID,
                "_body": "sensitive",
            }
        )
        await w.controller.handle(
            {
                "Event-Name": "BACKGROUND_JOB",
                "Job-Command": "audio_tap",
                "Job-Command-Arg": f"{UUID} start sensitive",
                "_body": "-ERR no\n",
            }
        )

    caplog.set_level("INFO")
    run(tmp_path, scenario)
    assert "audio_tap::connect_failed" in caplog.text
    assert "audio_tap start failed" in caplog.text
    assert "sensitive" not in caplog.text


def test_records_keep_raw_values_while_the_command_is_sanitized(tmp_path: Path) -> None:
    raw = "a=b/c?d <e>@host"

    async def scenario(w: World) -> None:
        w.record()
        over = {"variable_sip_call_id": raw, "Caller-Caller-ID-Number": "+44 20"}
        await w.controller.handle(event("CHANNEL_ANSWER", **over))
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE", **over))
        await w.controller.drain()
        assert json.loads(w.commands[0].split(" ")[5])["metadata"]["sip_call_id"] == "abcde@host"
        assert (w.metadata()["sip_call_id"], w.metadata()["caller"]) == (raw, "+44 20")
        assert w.events[0][1]["caller"] == "+44 20"

    run(tmp_path, scenario)


def tokenize(command: str) -> list[str]:
    """FreeSWITCH v1.11.4 switch_utils.c: separate_string_blank_delim, then cleanup_separated_string."""
    raw, i, quoted, current = [], 0, False, ""
    while i < len(command):
        c = command[i]
        if c == "\\":
            current += command[i : i + 2]
            i += 2
            continue
        if c == "'":
            quoted = not quoted
        if c == " " and not quoted:
            raw.append(current)
            current = ""
            while i < len(command) and command[i] == " ":
                i += 1
            continue
        current += c
        i += 1
    raw.append(current)
    return [cleanup(token) for token in raw if token]


def cleanup(token: str) -> str:
    out, i, quoted, end = "", 0, False, 0
    token = token.lstrip(" ")
    escapes = {"n": "\n", "r": "\r", "t": "\t", "s": " "}
    while i < len(token):
        c, nxt = token[i], token[i + 1 : i + 2]
        if c == "\\" and (nxt in ("'", '"', "\\") or nxt in escapes):
            out += escapes.get(nxt, nxt)
            end, i = len(out), i + 2
            continue
        if c == "'" and (quoted or "'" in token[i + 1 :]):
            quoted = not quoted
            if quoted:
                end = len(out)
        else:
            out += c
            if c != " " or quoted:
                end = len(out)
        i += 1
    return out[:end]


def test_tokenizer_port_matches_the_rules_it_copies() -> None:
    assert tokenize("a  'b c' d\\se") == ["a", "b c", "d e"]
    assert tokenize('x {"k":"a b"}') == ["x", '{"k":"a', 'b"}']


@pytest.mark.parametrize(
    "value", ["1001", "a b", "o'neil", "x\\sy", 'q"q', "\\'", "${api shutdown}", "^^:a:b", "\u00e9\t\n"]
)
def test_bgapi_argument_survives_the_freeswitch_tokenizer(tmp_path: Path, value: str) -> None:
    async def scenario(w: World) -> None:
        over = {
            "Caller-Caller-ID-Number": value,
            "Caller-Destination-Number": value,
            "variable_sip_call_id": value,
        }
        await w.controller.handle(event("CHANNEL_ANSWER", **over))
        argument = w.commands[0].removeprefix("bgapi audio_tap ")
        uuid, verb, url, options = argument.split(" ")
        assert tokenize(argument) == [uuid, verb, url, options]
        assert json.loads(options)["metadata"]["call_source"] == "softphone"
        assert "$" not in argument
        await w.controller.drain()

    run(tmp_path, scenario)


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_recording_is_opened_without_following_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    async def scenario(w: World) -> None:
        path = w.recordings / f"{UUID}.wav"
        secret = tmp_path / "secret"
        secret.write_bytes(b"password")
        if kind == "symlink":
            path.symlink_to(secret)
            # as if the link replaced the file after any check by name
            monkeypatch.setattr(Path, "is_symlink", lambda self: False)
        else:
            os.mkfifo(path)
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE"))
        await w.controller.drain()
        assert w.jobs == []
        assert not w.storage.path(f"{PREFIX}/baseline-stereo.wav").exists()

    run(tmp_path, scenario)


PENDING = f"pending/{UUID}.json"


def freeswitch(w: World, alive: set[str]) -> None:
    """Answers `bgapi uuid_exists` with a BACKGROUND_JOB event."""

    async def send(command: str) -> None:
        w.commands.append(command)
        if command.startswith("bgapi uuid_exists "):
            uuid = command.split(" ")[2]
            reply = {
                "Event-Name": "BACKGROUND_JOB",
                "Job-Command": "uuid_exists",
                "Job-Command-Arg": uuid,
                "_body": "true" if uuid in alive else "false",
            }
            asyncio.get_running_loop().call_soon(
                lambda: w.spawned.append(asyncio.ensure_future(w.controller.handle(reply)))
            )

    w.controller.send = send


def wav_recording(path: Path, seconds: int, ended: float) -> None:
    with wave.open(str(path), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(8000)
        out.writeframes(bytes(seconds * 32000))
    os.utime(path, (ended, ended))


@pytest.mark.parametrize("record_stop_seen", [False, True])
def test_sweep_completes_a_call_whose_hangup_was_missed(tmp_path: Path, record_stop_seen: bool) -> None:
    async def scenario(w: World) -> None:
        freeswitch(w, alive=set())
        await w.controller.handle(event("CHANNEL_ANSWER"))
        await w.controller.drain()
        w.record()
        ended = ANSWERED / 1_000_000 + 30
        os.utime(w.recordings / f"{UUID}.wav", (ended, ended))
        if record_stop_seen:
            await w.controller.handle(event("RECORD_STOP"))
            await w.controller.drain()
            os.utime(w.storage.path(f"{PREFIX}/baseline-stereo.wav"), (ended, ended))
        w.tap()
        await w.controller.sweep()
        await w.controller.drain()
        meta = w.metadata()
        assert (meta["caller"], meta["sip_call_id"], meta["duration_s"]) == ("1001", "a84b@host", 30.0)
        assert w.jobs == [UUID]
        assert not w.storage.path(PENDING).exists()
        await w.controller.sweep()
        await w.controller.drain()
        assert w.jobs == [UUID]

    run(tmp_path, scenario)


def test_sweep_completes_a_call_it_never_saw(tmp_path: Path) -> None:
    async def scenario(w: World) -> None:
        freeswitch(w, alive=set())
        wav_recording(w.recordings / f"{UUID}.wav", 5, ANSWERED / 1_000_000 + 5)
        await w.controller.sweep()
        await w.controller.drain()
        meta = w.metadata()
        assert (meta["source"], meta["caller"], meta["duration_s"]) == ("softphone", "", 5.0)
        assert meta["started_at"] == "2025-12-02T10:00:00+00:00"
        assert w.jobs == [UUID]

    run(tmp_path, scenario)


@pytest.mark.parametrize("answer", ["alive", "silent"])
def test_sweep_leaves_calls_it_cannot_prove_finished(tmp_path: Path, answer: str) -> None:
    async def scenario(w: World) -> None:
        if answer == "alive":
            freeswitch(w, alive={UUID})
        w.record()
        (w.recordings / "not-a-uuid api shutdown.wav").write_bytes(b"x")
        await w.controller.sweep()
        await w.controller.drain()
        assert w.jobs == [] and (w.recordings / f"{UUID}.wav").exists()
        assert [c for c in w.commands if c != f"bgapi uuid_exists {UUID}"] == []

    run(tmp_path, scenario, query_timeout=0.05)


def test_failed_copy_is_retried_by_the_next_sweep(tmp_path: Path) -> None:
    async def scenario(w: World) -> None:
        freeswitch(w, alive=set())
        await w.controller.handle(event("CHANNEL_ANSWER"))
        await w.controller.drain()
        w.record()
        real = w.storage.open_writer

        def full(key: str) -> BinaryIO:
            if key.endswith("baseline-stereo.wav"):
                raise OSError("disk full")
            return real(key)

        w.storage.open_writer = full  # type: ignore[method-assign]
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE"))
        await w.controller.drain()
        assert w.jobs == []
        w.storage.open_writer = real  # type: ignore[method-assign]
        await w.controller.sweep()
        await w.controller.drain()
        assert w.jobs == [UUID]

    run(tmp_path, scenario)


def test_failed_finish_is_retried_without_an_esl_reconnect(tmp_path: Path) -> None:
    async def scenario(w: World) -> None:
        freeswitch(w, alive=set())
        await w.controller.handle(event("CHANNEL_ANSWER"))
        await w.controller.drain()
        w.record()
        real, failures = w.storage.open_writer, [1, 2]

        def full(key: str) -> BinaryIO:
            if key.endswith("baseline-stereo.wav") and failures:
                failures.pop()
                raise OSError("disk full")
            return real(key)

        w.storage.open_writer = full  # type: ignore[method-assign]
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE"))
        await w.controller.drain()
        assert w.jobs == []
        sweeper = asyncio.create_task(w.controller.sweep_forever())
        while not w.jobs:  # noqa: ASYNC110 (the first pass fails too)
            await asyncio.sleep(0.01)
        sweeper.cancel()
        await w.controller.drain()
        assert w.jobs == [UUID] and not failures

    run(tmp_path, scenario, sweep_every=0.02)


def test_a_failing_sweep_does_not_stop_the_timer(tmp_path: Path) -> None:
    async def scenario(w: World) -> None:
        passes: list[int] = []

        async def broken() -> None:
            passes.append(1)
            raise OSError("volume gone")

        w.controller.sweep = broken  # type: ignore[method-assign]
        sweeper = asyncio.create_task(w.controller.sweep_forever())
        while len(passes) < 3:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        sweeper.cancel()

    run(tmp_path, scenario, sweep_every=0.01)


@pytest.mark.parametrize(
    ("answered", "seconds"),
    [
        (ANSWERED / 1_000_000, 5),
        (1764719999.0, 0),  # 2025-12-02T23:59:59Z, and the recording ends after midnight
    ],
)
def test_sweep_finds_a_completed_call_without_walking_the_volume(
    tmp_path: Path, answered: float, seconds: int
) -> None:
    """A recording that could not be removed stays behind after its call was completed."""

    async def scenario(w: World) -> None:
        freeswitch(w, alive=set())
        wav_recording(w.recordings / f"{UUID}.wav", seconds, answered + seconds + 2)
        w.storage.put(f"{PREFIX}/metadata.json", b"{}")
        listed: list[str] = []
        real = w.storage.list

        def spy(prefix: str) -> list[str]:
            listed.append(prefix)
            return real(prefix)

        w.storage.list = spy  # type: ignore[method-assign]
        await w.controller.sweep()
        await w.controller.drain()
        assert (w.jobs, w.events) == ([], [])
        assert real("") == [f"{PREFIX}/metadata.json"]
        assert listed == ["pending/"]

    run(tmp_path, scenario)


# --- RTP stats per leg (switch_core_media.c set_stats, FreeSWITCH v1.11.4) ---
AGENT_LEG = "7a2d3c4b-2222-4333-8444-a55566667777"
RTP = {
    "in_raw_bytes": "331200", "in_media_bytes": "331200", "in_packet_count": "3250",
    "in_media_packet_count": "3240", "in_skip_packet_count": "2", "in_jitter_packet_count": "0",
    "in_dtmf_packet_count": "0", "in_cng_packet_count": "0", "in_flush_packet_count": "0",
    "in_largest_jb_size": "0", "in_jitter_min_variance": "0.10", "in_jitter_max_variance": "12.53",
    "in_jitter_loss_rate": "0.01", "in_jitter_burst_rate": "0.00", "in_mean_interval": "20.01",
    "in_flaw_total": "7", "in_quality_percentage": "99.00", "in_mos": "4.48",
}  # fmt: skip
RTP_PARSED = {k: float(v) for k, v in RTP.items()}


def rtp_vars(values: dict[str, str] = RTP) -> dict[str, str]:
    return {f"variable_rtp_audio_{k}": v for k, v in values.items()}


def agent_hangup(**over: str) -> dict[str, Any]:
    """The bridged agent leg: outbound, no call_source; `originator` is the caller leg."""
    return {
        "Event-Name": "CHANNEL_HANGUP_COMPLETE",
        "Unique-ID": AGENT_LEG,
        "Call-Direction": "outbound",
        "variable_originator": UUID,
        "Caller-Channel-Answered-Time": str(ANSWERED + 10_000000),
        "Caller-Channel-Hangup-Time": str(ANSWERED + 70_000000),  # 60 s answered
        **rtp_vars(),
        **over,
    }


def leg_file(w: World, leg: str) -> Any:
    path = w.storage.path(f"{PREFIX}/rtp-{leg}.json")
    return json.loads(path.read_bytes()) if path.is_file() else None


def stats(w: World, leg: str) -> Any:
    found = leg_file(w, leg)
    return found and found["stats"]


@pytest.mark.parametrize("agent_first", [True, False])
def test_rtp_stats_are_kept_per_leg_in_either_order(tmp_path: Path, agent_first: bool) -> None:
    async def scenario(w: World) -> None:
        w.record()
        await w.controller.handle(event("CHANNEL_ANSWER"))
        caller = event("CHANNEL_HANGUP_COMPLETE", **rtp_vars(RTP | {"in_mos": "3.90"}))
        if agent_first:
            await w.controller.handle(agent_hangup())
        await w.controller.handle(caller)
        await w.controller.drain()  # the caller's call is finished and forgotten
        if not agent_first:
            await w.controller.handle(agent_hangup())
            await w.controller.drain()
        assert leg_file(w, "caller") == {
            "stats": RTP_PARSED | {"in_mos": 3.9}, "answered_s": 65.0, "flaws_verified": True,
        }  # fmt: skip
        assert leg_file(w, "agent") == {"stats": RTP_PARSED, "answered_s": 60.0, "flaws_verified": True}
        assert "rtp" not in json.dumps(w.metadata())  # metadata.json is unchanged
        assert w.jobs == [UUID]

    run(tmp_path, scenario)


@pytest.mark.parametrize(
    "values",
    [
        {},  # no media handle: FreeSWITCH sets none of them
        RTP | {"in_media_packet_count": "0"},  # nothing received: R and MOS keep their defaults
        {k: "nan" for k in RTP},
    ],
)
def test_leg_that_received_no_media_has_no_stats(tmp_path: Path, values: dict[str, str]) -> None:
    async def scenario(w: World) -> None:
        w.record()
        await w.controller.handle(event("CHANNEL_ANSWER"))
        await w.controller.handle(agent_hangup(**({k: "" for k in rtp_vars()} | rtp_vars(values))))
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE", **rtp_vars(values)))
        await w.controller.drain()
        assert (stats(w, "caller"), stats(w, "agent")) == (None, None)
        assert w.jobs == [UUID]

    run(tmp_path, scenario)


def test_hostile_rtp_values_are_dropped(tmp_path: Path) -> None:
    hostile = {
        "in_mos": "inf",
        "in_quality_percentage": "1e999",
        "in_flaw_total": "1_000",
        "in_skip_packet_count": "٣",  # an Arabic-Indic digit: int() would take it
        "in_jitter_loss_rate": "-0.50",
        "in_raw_bytes": "9" * 40,
        "in_jitter_burst_rate": " 1",
    }

    async def scenario(w: World) -> None:
        w.record()
        await w.controller.handle(event("CHANNEL_ANSWER"))
        extra = {"variable_rtp_audio_in_evil": "1", "variable_rtp_audio_out_packet_count": "5"}
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE", **rtp_vars(RTP | hostile), **extra))
        await w.controller.drain()
        assert stats(w, "caller") == {k: v for k, v in RTP_PARSED.items() if k not in hostile}

    run(tmp_path, scenario)


@pytest.mark.parametrize(
    "over",
    [
        {"variable_originator": "6f1c2b3a-0000-4222-8333-944455556666"},  # a call we never answered
        {"variable_originator": f"../{UUID}"},
        {"variable_originator": ""},
        {"Call-Direction": "inbound"},
    ],
)
def test_agent_leg_of_another_call_is_ignored(tmp_path: Path, over: dict[str, str]) -> None:
    async def scenario(w: World) -> None:
        await w.controller.handle(event("CHANNEL_ANSWER"))
        await w.controller.handle(agent_hangup(**over))
        await w.controller.drain()
        assert stats(w, "agent") is None
        assert w.storage.list("") == [f"pending/{UUID}.json"]

    run(tmp_path, scenario)


PERFECT = RTP | {"in_flaw_total": "0", "in_quality_percentage": "100.00", "in_mos": "4.50"}


@pytest.mark.parametrize(
    ("values", "verified"),
    [
        (PERFECT, True),  # 3240 x 20.01 ms covers the 65 s answered
        (PERFECT | {"in_media_packet_count": "500"}, False),  # most of the call is missing
        (PERFECT | {"in_mean_interval": "0.00"}, False),  # check_jitter never ran: defaults
        (RTP, True),  # flaws were counted, so they are not the defaults
        ({k: v for k, v in PERFECT.items() if k != "in_flaw_total"}, False),
    ],
)
def test_perfect_looking_stats_are_verified_against_the_answered_time(
    tmp_path: Path, values: dict[str, str], verified: bool
) -> None:
    """FreeSWITCH zeroes flaws when they pass the received count, and R/MOS keep 100/4.5 until
    check_jitter runs (v1.11.4 switch_rtp.c do_mos, switch_rtp_create)."""

    async def scenario(w: World) -> None:
        w.record()
        await w.controller.handle(event("CHANNEL_ANSWER"))
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE", **rtp_vars(values)))
        await w.controller.drain()
        assert leg_file(w, "caller")["flaws_verified"] is verified

    run(tmp_path, scenario)


def test_agent_who_never_answered_has_no_stats(tmp_path: Path) -> None:
    async def scenario(w: World) -> None:
        await w.controller.handle(event("CHANNEL_ANSWER"))
        await w.controller.handle(agent_hangup(**{"Caller-Channel-Answered-Time": "0"}))
        await w.controller.drain()
        assert leg_file(w, "agent") is None

    run(tmp_path, scenario)


def test_unanswered_call_gets_no_call_folder(tmp_path: Path) -> None:
    async def scenario(w: World) -> None:
        unanswered = {"Caller-Channel-Answered-Time": "0", **rtp_vars()}
        await w.controller.handle(event("CHANNEL_HANGUP_COMPLETE", **unanswered))
        await w.controller.drain()
        assert w.events == []  # a call_ended alone would leave the api showing it as processing
        assert not any("rtp-" in k for k in w.storage.list(""))
        assert w.storage.list("2025/") == []

    run(tmp_path, scenario)
