"""Turns FreeSWITCH events into a call folder, api events and the post-call job.

Nothing here writes to the call path: the only command sent is `audio_tap ... start`.
The hangup event carries everything needed, so a restart mid-call still completes the call.
"""

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Protocol

log = logging.getLogger(__name__)

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_SOURCE = re.compile(r"softphone|scenario:(?=.{1,64}$)[a-z0-9]+(-[a-z0-9]+)*")  # as insights.schemas.Source
# No space, quote or backslash: FreeSWITCH splits API arguments on them (switch_utils.c
# cleanup_separated_string).
_UNSAFE = re.compile(r"[^A-Za-z0-9._+@:~%!*()-]")
MAX_VALUE = 128  # in the command
MAX_RECORDED = 256  # in metadata.json and events
MAX_TRACKED = 1000  # entries whose hangup was missed are evicted oldest first
JOB_ATTEMPTS = 5


class Storage(Protocol):
    def path(self, key: str) -> Path: ...
    def open_writer(self, key: str) -> BinaryIO: ...
    def put(self, key: str, data: bytes) -> None: ...


PostEvent = Callable[[str, str, dict[str, Any]], Awaitable[None]]
PostJob = Callable[[str], Awaitable[None]]  # raises when the job was not accepted
Send = Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class Leg:
    uuid: str
    source: str
    caller: str
    callee: str
    sip_call_id: str
    started_at: datetime
    ended_at: datetime | None


def _time(event: dict[str, Any], header: str) -> datetime | None:
    """Channel times are microseconds since the epoch, "0" when unset (switch_caller.c)."""
    value = event.get(header)
    if not isinstance(value, str) or not (value.isascii() and value.isdigit()) or len(value) > 17:
        return None
    try:
        return datetime.fromtimestamp(int(value) / 1_000_000, UTC) if int(value) else None
    except (OverflowError, OSError, ValueError):
        return None


def _text(event: dict[str, Any], header: str) -> str:
    value = event.get(header)
    return value[:MAX_RECORDED] if isinstance(value, str) else ""


def _argument(value: str) -> str:
    return _UNSAFE.sub("", value)[:MAX_VALUE]


def parse_leg(event: dict[str, Any]) -> Leg | None:
    """Only inbound legs that the dialplan marked with call_source and record_path."""
    uuid, source = event.get("Unique-ID"), event.get("variable_call_source")
    started = _time(event, "Caller-Channel-Answered-Time") or _time(event, "Caller-Channel-Created-Time")
    if (
        event.get("Call-Direction") != "inbound"
        or not isinstance(uuid, str)
        or not _UUID.fullmatch(uuid)
        or not isinstance(source, str)
        or not _SOURCE.fullmatch(source)
        or not event.get("variable_record_path")
        or started is None
    ):
        return None
    return Leg(
        uuid.lower(),
        source,
        _text(event, "Caller-Caller-ID-Number"),
        _text(event, "Caller-Destination-Number"),
        _text(event, "variable_sip_call_id"),
        started,
        _time(event, "Caller-Channel-Hangup-Time"),
    )


def _sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


class Controller:
    def __init__(
        self,
        storage: Storage,
        call_prefix: Callable[[str, datetime], str],
        post_event: PostEvent,
        post_job: PostJob,
        send: Send,
        recordings_dir: Path,
        tap_url: str,
        tap_wait: float = 20.0,  # longer than the tap-receiver's resume grace
        baseline_wait: float = 5.0,
        retry_delay: float = 2.0,
    ) -> None:
        self.storage = storage
        self.call_prefix = call_prefix
        self.post_event = post_event
        self.post_job = post_job
        self.send = send
        self.recordings_dir = recordings_dir
        self.tap_url = tap_url
        self.tap_wait = tap_wait
        self.baseline_wait = baseline_wait
        self.retry_delay = retry_delay
        self._answered: dict[str, None] = {}
        self._stopped: dict[str, asyncio.Event] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._finishing: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    async def handle(self, event: dict[str, Any]) -> None:
        """Never waits on slow work, so the event socket keeps being read."""
        name = event.get("Event-Name")
        if name == "CUSTOM":
            self._log_tap_event(event)
        elif name == "BACKGROUND_JOB":
            if event.get("Job-Command") == "audio_tap" and str(event.get("_body", "")).startswith("-ERR"):
                uuid = str(event.get("Job-Command-Arg", "")).split(" ")[0]
                log.error(
                    "audio_tap start failed", extra={"call_uuid": uuid if _UUID.fullmatch(uuid) else None}
                )
        elif name in ("CHANNEL_ANSWER", "RECORD_STOP", "CHANNEL_HANGUP_COMPLETE"):
            leg = parse_leg(event)
            if not leg:
                return
            if name == "CHANNEL_ANSWER":
                await self._answer(leg)
            elif name == "RECORD_STOP":
                if str(event.get("Record-File-Path", "")).endswith(f"/{leg.uuid}.wav"):
                    self._spawn(leg.uuid, self._record_stopped(leg))
            elif leg.uuid not in self._finishing:
                self._finishing.add(leg.uuid)
                self._spawn(leg.uuid, self._finish(leg))

    async def drain(self) -> None:
        while self._tasks:
            await asyncio.wait(list(self._tasks))

    def _spawn(self, uuid: str, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)

        def done(finished: asyncio.Task[None]) -> None:
            self._tasks.discard(finished)
            if not finished.cancelled() and (error := finished.exception()):
                log.error("call handling failed: %s", type(error).__name__, extra={"call_uuid": uuid})

        task.add_done_callback(done)

    def _log_tap_event(self, event: dict[str, Any]) -> None:
        subclass, uuid = str(event.get("Event-Subclass", "")), str(event.get("Unique-ID", ""))
        if subclass.startswith("audio_tap::") and _UUID.fullmatch(uuid):
            # the body is not specified by any contract, so it is not read or logged
            log.info("%s", _UNSAFE.sub("", subclass)[:64], extra={"call_uuid": uuid})

    async def _post(self, kind: str, uuid: str, data: dict[str, Any]) -> None:
        try:
            await self.post_event(kind, uuid, data)
        except Exception as e:
            log.warning("event %s not delivered: %s", kind, type(e).__name__, extra={"call_uuid": uuid})

    async def _answer(self, leg: Leg) -> None:
        if leg.uuid in self._answered:
            return
        self._remember(self._answered, leg.uuid, None)
        started = leg.started_at.isoformat()
        options = {  # only metadata: the module rejects unknown option fields
            "metadata": {
                "call_source": leg.source,
                "caller": _argument(leg.caller),
                "callee": _argument(leg.callee),
                "sip_call_id": _argument(leg.sip_call_id),
                "call_started_at": started,
            },
        }
        # the bearer token is the module's config, never an argument: BACKGROUND_JOB echoes arguments
        argument = json.dumps(options, separators=(",", ":"))
        try:
            await self.send(f"bgapi audio_tap {leg.uuid} start {self.tap_url} {argument}")
        except Exception as e:
            log.error("audio_tap start not sent: %s", type(e).__name__, extra={"call_uuid": leg.uuid})
        data = {"source": leg.source, "caller": leg.caller, "callee": leg.callee, "started_at": started}
        self._spawn(leg.uuid, self._post("call_started", leg.uuid, data))

    @staticmethod
    def _remember[V](store: dict[str, V], key: str, value: V) -> V:
        if key not in store:
            if len(store) >= MAX_TRACKED:
                del store[next(iter(store))]
            store[key] = value
        return store[key]

    def _stop_event(self, uuid: str) -> asyncio.Event:
        return self._remember(self._stopped, uuid, asyncio.Event())

    async def _record_stopped(self, leg: Leg) -> None:
        stopped = self._stop_event(leg.uuid)
        try:
            await self._baseline(leg)
        finally:
            stopped.set()

    async def _baseline(self, leg: Leg) -> str | None:
        """Moves the recording into the call folder once; returns its sha256."""
        async with self._remember(self._locks, leg.uuid, asyncio.Lock()):
            return await asyncio.to_thread(self._move_baseline, leg)

    def _move_baseline(self, leg: Leg) -> str | None:
        # built from our own directory and the validated uuid, never from a path in the event
        source = self.recordings_dir / f"{leg.uuid}.wav"
        key = f"{self.call_prefix(leg.uuid, leg.started_at)}/baseline-stereo.wav"
        if source.is_symlink() or not source.is_file():
            target = self.storage.path(key)
            return _sha256(target) if target.is_file() else None
        digest = hashlib.sha256()
        # The source is removed only after a full copy, so an interrupted copy is redone from it.
        # leaving the writer's block on an error discards the partial copy
        with source.open("rb") as recording, self.storage.open_writer(key) as writer:
            while chunk := recording.read(1024 * 1024):
                digest.update(chunk)
                writer.write(chunk)
        try:
            source.unlink()
        except OSError:
            log.warning("recording not removed", extra={"call_uuid": leg.uuid})
        return digest.hexdigest()

    async def _finish(self, leg: Leg) -> None:
        try:
            ended = leg.ended_at or datetime.now(UTC)
            duration = round(max((ended - leg.started_at).total_seconds(), 0.0), 3)
            end = {"ended_at": ended.isoformat(), "duration_s": duration}
            self._spawn(leg.uuid, self._post("call_ended", leg.uuid, end))
            try:
                async with asyncio.timeout(self.baseline_wait):
                    await self._stop_event(leg.uuid).wait()
            except TimeoutError:
                pass  # RECORD_STOP missed: take the file anyway
            baseline = await self._baseline(leg)
            if baseline is None:
                log.error("no baseline recording; no job", extra={"call_uuid": leg.uuid})
                return
            await self._write_metadata(leg, end, baseline)
            await self._post_job(leg.uuid)
        finally:
            self._finishing.discard(leg.uuid)
            for store in (self._answered, self._stopped, self._locks):
                store.pop(leg.uuid, None)

    async def _write_metadata(self, leg: Leg, end: dict[str, Any], baseline: str) -> None:
        prefix = self.call_prefix(leg.uuid, leg.started_at)
        tap, tap_file = await self._tap_result(prefix)
        metadata = {
            "call_uuid": leg.uuid,
            "sip_call_id": leg.sip_call_id,
            "source": leg.source,
            "caller": leg.caller,
            "callee": leg.callee,
            "started_at": leg.started_at.isoformat(),
            **end,
            "tap": tap,
            "files": {"baseline": {"name": "baseline-stereo.wav", "sha256": baseline}, "tap": tap_file},
        }
        await asyncio.to_thread(self.storage.put, f"{prefix}/metadata.json", json.dumps(metadata).encode())

    def _read_stats(self, prefix: str) -> tuple[int, int, bool] | None:
        try:
            stats = json.loads(self.storage.path(f"{prefix}/tap-stats.json").read_bytes())
            return int(stats["frames_missing"]), int(stats["reconnects"]), stats["complete"] is True
        except (OSError, ValueError, KeyError, TypeError):
            return None

    async def _tap_result(self, prefix: str) -> tuple[dict[str, Any], dict[str, str] | None]:
        """Waits a bounded time for the tap-receiver to finalize. The tap never holds back the job."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.tap_wait
        while True:
            stats = self._read_stats(prefix)
            if (stats and stats[2]) or loop.time() >= deadline:
                break
            await asyncio.sleep(min(0.1, self.tap_wait))
        wav = self.storage.path(f"{prefix}/tap-stereo.wav")
        if not stats or not wav.is_file():
            return {"status": "missing", "frames_dropped": 0, "reconnects": 0}, None
        missing, reconnects, complete = stats
        status = "ok" if complete and not missing else "partial"
        sha256 = await asyncio.to_thread(_sha256, wav)
        return (
            {"status": status, "frames_dropped": missing, "reconnects": reconnects},
            {"name": "tap-stereo.wav", "sha256": sha256},
        )

    async def _post_job(self, uuid: str) -> None:
        for attempt in range(JOB_ATTEMPTS):
            try:
                await self.post_job(uuid)
                return
            except Exception as e:
                log.warning("job post failed: %s", type(e).__name__, extra={"call_uuid": uuid})
                await asyncio.sleep(self.retry_delay * 2**attempt)
        # insights-worker requeues folders with metadata.json and no insights.json when it starts
        log.error("job not accepted", extra={"call_uuid": uuid})
