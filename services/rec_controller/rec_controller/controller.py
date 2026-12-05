"""Turns FreeSWITCH events into a call folder, api events and the post-call job.

Nothing here writes to the call path: the commands sent are `audio_tap ... start` and `uuid_exists`.
The hangup event carries everything needed, so a restart mid-call still completes the call. A hangup
that is never seen is recovered by sweep(), run on a timer, from the recording and the record written
at answer.
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import stat
import wave
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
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
PENDING = "pending"  # DATA_DIR/pending/<uuid>.json: answered calls not yet completed
# What FreeSWITCH received on a leg, set just before CHANNEL_HANGUP_COMPLETE as rtp_audio_<name>
# (v1.11.4 switch_core_media.c set_stats: "%zu" counts, "%0.2f" for the rest).
RTP_STATS = (
    "in_raw_bytes", "in_media_bytes", "in_packet_count", "in_media_packet_count", "in_skip_packet_count",
    "in_jitter_packet_count", "in_dtmf_packet_count", "in_cng_packet_count", "in_flush_packet_count",
    "in_largest_jb_size", "in_jitter_min_variance", "in_jitter_max_variance", "in_jitter_loss_rate",
    "in_jitter_burst_rate", "in_mean_interval", "in_flaw_total", "in_quality_percentage", "in_mos",
)  # fmt: skip
# Received packets x mean interval must cover this share of the answered time before a flawless
# stream is believed: FreeSWITCH zeroes flaws when they pass the received count, and R and MOS keep
# 100 and 4.5 until check_jitter runs (switch_rtp.c do_mos, switch_rtp_create).
MIN_COVERAGE = 0.9
_NUMBER = re.compile(r"[0-9]{1,20}(\.[0-9]{1,6})?", re.ASCII)


class Storage(Protocol):
    def path(self, key: str) -> Path: ...
    def open_writer(self, key: str) -> BinaryIO: ...
    def put(self, key: str, data: bytes) -> None: ...
    def list(self, prefix: str) -> list[str]: ...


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


def parse_rtp(event: dict[str, Any]) -> dict[str, float] | None:
    """A leg's received-audio stats, or None when it received no media (R and MOS keep defaults then)."""
    found: dict[str, float] = {}
    for name in RTP_STATS:
        value = event.get(f"variable_rtp_audio_{name}")
        if isinstance(value, str) and _NUMBER.fullmatch(value):
            found[name] = float(value)
    return found if found.get("in_media_packet_count") else None


def _answered_s(event: dict[str, Any]) -> float | None:
    answered, ended = _time(event, "Caller-Channel-Answered-Time"), _time(event, "Caller-Channel-Hangup-Time")
    return round((ended - answered).total_seconds(), 3) if answered and ended and ended > answered else None


def flaws_verified(stats: dict[str, float], answered_s: float | None) -> bool:
    """False when flaw_total, quality and MOS may be FreeSWITCH's defaults rather than measured."""
    flaws, quality = stats.get("in_flaw_total"), stats.get("in_quality_percentage")
    if flaws is None or quality is None:
        return False
    if flaws > 0 or quality < 100:
        return True  # something was counted, so check_jitter ran
    covered = stats.get("in_media_packet_count", 0) * stats.get("in_mean_interval", 0) / 1000
    return answered_s is not None and covered >= MIN_COVERAGE * answered_s


def _open_recording(path: Path) -> BinaryIO | None:
    """Regular files only, never through a link. O_NONBLOCK so that a FIFO cannot hang us."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    return os.fdopen(fd, "rb")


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
        query_timeout: float = 5.0,
        sweep_every: float = 60.0,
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
        self.query_timeout = query_timeout
        self.sweep_every = sweep_every
        self._queries: dict[str, asyncio.Future[str]] = {}
        self._answered: dict[str, None] = {}
        self._stopped: dict[str, asyncio.Event] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # caller leg uuid -> call folder, kept after the call so a late agent leg still finds it
        self._folders: dict[str, str] = {}
        self._finishing: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    async def handle(self, event: dict[str, Any]) -> None:
        """Never waits on slow work, so the event socket keeps being read."""
        name = event.get("Event-Name")
        if name == "CUSTOM":
            self._log_tap_event(event)
        elif name == "BACKGROUND_JOB":
            if event.get("Job-Command") == "uuid_exists":
                query = self._queries.get(str(event.get("Job-Command-Arg", "")))
                if query and not query.done():
                    query.set_result(str(event.get("_body", "")).strip())
            elif event.get("Job-Command") == "audio_tap" and str(event.get("_body", "")).startswith("-ERR"):
                uuid = str(event.get("Job-Command-Arg", "")).split(" ")[0]
                log.error(
                    "audio_tap start failed", extra={"call_uuid": uuid if _UUID.fullmatch(uuid) else None}
                )
        elif name in ("CHANNEL_ANSWER", "RECORD_STOP", "CHANNEL_HANGUP_COMPLETE"):
            leg = parse_leg(event)
            if name == "CHANNEL_HANGUP_COMPLETE":
                self._save_rtp(leg, event)
            if not leg:
                return
            if name == "CHANNEL_ANSWER":
                await self._answer(leg)
            elif name == "RECORD_STOP":
                if str(event.get("Record-File-Path", "")).endswith(f"/{leg.uuid}.wav"):
                    self._spawn(leg.uuid, self._record_stopped(leg))
            elif leg.uuid not in self._finishing:
                self._finishing.add(leg.uuid)
                answered = _time(event, "Caller-Channel-Answered-Time") is not None
                self._spawn(leg.uuid, self._finish(leg, answered))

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

    def _save_rtp(self, leg: Leg | None, event: dict[str, Any]) -> None:
        """The caller leg's stats, or those of an agent leg bridged from a caller leg we answered."""
        if leg:
            uuid, folder, side = leg.uuid, self.call_prefix(leg.uuid, leg.started_at), "caller"
        else:
            uuid, side = str(event.get("variable_originator", "")), "agent"
            folder = self._folders.get(uuid, "") if event.get("Call-Direction") == "outbound" else ""
        stats = parse_rtp(event)
        answered = _answered_s(event)
        # an unanswered leg is not part of the call, and must not create a call folder
        if folder and stats and answered:
            verified = flaws_verified(stats, answered)
            data = json.dumps({"stats": stats, "answered_s": answered, "flaws_verified": verified}).encode()
            self._spawn(uuid, asyncio.to_thread(self.storage.put, f"{folder}/rtp-{side}.json", data))

    async def _post(self, kind: str, uuid: str, data: dict[str, Any]) -> None:
        try:
            await self.post_event(kind, uuid, data)
        except Exception as e:
            log.warning("event %s not delivered: %s", kind, type(e).__name__, extra={"call_uuid": uuid})

    async def _answer(self, leg: Leg) -> None:
        if leg.uuid in self._answered:
            return
        self._remember(self._answered, leg.uuid, None)
        self._remember(self._folders, leg.uuid, self.call_prefix(leg.uuid, leg.started_at))
        self._spawn(leg.uuid, asyncio.to_thread(self._save_pending, leg))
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
        opened = _open_recording(source)
        if opened is None:
            target = self.storage.path(key)
            return _sha256(target) if target.is_file() else None
        digest = hashlib.sha256()
        # The source is removed only after a full copy, so an interrupted copy is redone from it.
        # leaving the writer's block on an error discards the partial copy
        with opened as recording, self.storage.open_writer(key) as writer:
            while chunk := recording.read(1024 * 1024):
                digest.update(chunk)
                writer.write(chunk)
        try:
            source.unlink()
        except OSError:
            log.warning("recording not removed", extra={"call_uuid": leg.uuid})
        return digest.hexdigest()

    async def _finish(self, leg: Leg, answered: bool = True) -> None:
        try:
            ended = leg.ended_at or datetime.now(UTC)
            duration = round(max((ended - leg.started_at).total_seconds(), 0.0), 3)
            end = {"ended_at": ended.isoformat(), "duration_s": duration}
            # unanswered: no call_started, no job, so call_ended would leave it "processing" for good
            if answered:
                self._spawn(leg.uuid, self._post("call_ended", leg.uuid, end))
            try:
                async with asyncio.timeout(self.baseline_wait):
                    await self._stop_event(leg.uuid).wait()
            except TimeoutError:
                pass  # RECORD_STOP missed: take the file anyway
            baseline = await self._baseline(leg)
            if baseline is None:
                log.error("no baseline recording; no job", extra={"call_uuid": leg.uuid})
                await asyncio.to_thread(self._forget, leg.uuid)
                return
            await self._write_metadata(leg, end, baseline)
            await asyncio.to_thread(self._forget, leg.uuid)
            await self._post_job(leg.uuid)
        finally:
            self._finishing.discard(leg.uuid)
            for store in (self._answered, self._stopped, self._locks):
                store.pop(leg.uuid, None)

    def _save_pending(self, leg: Leg) -> None:
        record = asdict(leg) | {"started_at": leg.started_at.isoformat(), "ended_at": None}
        self.storage.put(f"{PENDING}/{leg.uuid}.json", json.dumps(record).encode())

    def _forget(self, uuid: str) -> None:
        self.storage.path(f"{PENDING}/{uuid}.json").unlink(missing_ok=True)

    async def sweep_forever(self) -> None:
        """Runs for as long as an ESL connection lasts; one pass at a time."""
        while True:
            try:
                await self.sweep()
            except Exception as e:  # the next pass may succeed
                log.error("sweep failed: %s", type(e).__name__)
            await asyncio.sleep(self.sweep_every)

    async def sweep(self) -> None:
        """Completes calls whose hangup we never saw, and retries those that failed to finish."""
        for uuid in await asyncio.to_thread(self._unfinished):
            if uuid in self._finishing or await self._channel_exists(uuid) is not False:
                continue
            leg = await asyncio.to_thread(self._orphan, uuid)
            if leg and uuid not in self._finishing:  # its hangup may have arrived meanwhile
                log.warning("completing a call whose hangup was missed", extra={"call_uuid": uuid})
                self._finishing.add(uuid)
                self._spawn(uuid, self._finish(leg))

    def _unfinished(self) -> list[str]:
        names = [p.stem for p in self.recordings_dir.glob("*.wav")]
        names += [Path(key).stem for key in self.storage.list(f"{PENDING}/")]
        return sorted({n for n in names if _UUID.fullmatch(n) and n == n.lower()})

    async def _channel_exists(self, uuid: str) -> bool | None:
        """mod_commands uuid_exists_function, answered in a BACKGROUND_JOB event. None: unknown."""
        query = self._queries[uuid] = asyncio.get_running_loop().create_future()
        try:
            await self.send(f"bgapi uuid_exists {uuid}")
            async with asyncio.timeout(self.query_timeout):
                return {"true": True, "false": False}.get(await query)
        except Exception as e:
            log.warning("uuid_exists failed: %s", type(e).__name__, extra={"call_uuid": uuid})
            return None
        finally:
            self._queries.pop(uuid, None)

    def _orphan(self, uuid: str) -> Leg | None:
        """The finished call as well as it is known, or None if there is nothing left to do."""
        try:
            record = json.loads(self.storage.path(f"{PENDING}/{uuid}.json").read_bytes())
            started: datetime | None = datetime.fromisoformat(record["started_at"])
            source, caller, callee, sip_call_id = (
                str(record[k]) for k in ("source", "caller", "callee", "sip_call_id")
            )
        except (OSError, ValueError, KeyError, TypeError):
            # never seen answered: the real source, parties and Call-ID are not recoverable
            started, source, caller, callee, sip_call_id = None, "softphone", "", "", ""
        # the file's last write is the closest thing to a hangup time
        recording = _open_recording(self.recordings_dir / f"{uuid}.wav")
        duration = 0.0
        if recording:
            with recording:
                ended = datetime.fromtimestamp(os.fstat(recording.fileno()).st_mtime, UTC)
                try:
                    with wave.open(recording, "rb") as audio:
                        duration = audio.getnframes() / audio.getframerate()
                except (wave.Error, EOFError, ZeroDivisionError):
                    log.warning("recording header unreadable", extra={"call_uuid": uuid})
        elif started:  # RECORD_STOP was handled, so the baseline is already in the call folder
            target = self.storage.path(f"{self.call_prefix(uuid, started)}/baseline-stereo.wav")
            ended = datetime.fromtimestamp(target.stat().st_mtime, UTC) if target.is_file() else started
        else:
            self._forget(uuid)
            return None
        started = started or ended - timedelta(seconds=duration)
        # a date derived from the recording can fall just after the midnight that follows the real one
        for day in (started, started - timedelta(days=1)):
            if self.storage.path(f"{self.call_prefix(uuid, day)}/metadata.json").is_file():
                self._forget(uuid)
                return None
        return Leg(uuid, source, caller, callee, sip_call_id, started, max(ended, started))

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
