import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

import pytest
from rec_controller.controller import Controller

UUID = "6f1c2b3a-1111-4222-8333-944455556666"
ANSWERED = 1764669600_000000  # 2025-12-02T10:00:00Z in microseconds
PREFIX = f"2025/12/02/{UUID}"
AUDIO = b"RIFF" + b"\x01" * 5000


class Storage:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, key: str) -> Path:
        return self.root / key

    def open_writer(self, key: str) -> BinaryIO:
        self.path(key).parent.mkdir(parents=True, exist_ok=True)
        return self.path(key).open("wb")

    def put(self, key: str, data: bytes) -> None:
        with self.open_writer(key) as f:
            f.write(data)


def prefix(uuid: str, started_at: datetime) -> str:
    return f"{started_at:%Y/%m/%d}/{uuid}"


class World:
    def __init__(self, tmp: Path, **kw: Any) -> None:
        self.recordings = tmp / "recordings"
        self.recordings.mkdir()
        self.storage = Storage(tmp / "data")
        self.commands: list[str] = []
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.jobs: list[str] = []
        self.job_failures = 0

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
            prefix,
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
