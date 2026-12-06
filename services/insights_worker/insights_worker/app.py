"""POST /jobs, a single-consumer queue, and publishing results to the api."""

import asyncio
import contextlib
import logging
import os
import re
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any, Literal, cast

import httpx
from fastapi import FastAPI
from insights import tls, tone
from insights.schemas import CallUuid, Event, Findings, Insights, Metadata
from insights.storage import UUID_RE, Storage
from pydantic import BaseModel, ConfigDict

from insights_worker import audio, judge, pipeline, quality
from insights_worker.trace import TraceLog

log = logging.getLogger(__name__)
FIRST_TONE_WAIT_S = 300.0  # jobs queued at start wait this long for the first model load
_CALL_KEY = re.compile(rf"(\d{{4}}/\d\d/\d\d/({UUID_RE.pattern}))/metadata\.json")
ATTEMPTS = 5
QUALITY_WAIT_S = 2.0  # quality runs beside the analysis; publishing waits at most this for it
REPUBLISH_S = 60.0  # idle time before an undelivered result is sent again
# Per-call file naming outstanding work; absent when there is none. It holds "writing" (between the two
# result writes), "publish" (results written, api not told) or how often a job died during analysis.
MARK = ".job"
MAX_CRASHES = 2  # one death may be a deploy or a full host; after this many the call is not requeued
_OUTSTANDING = ("writing", "publish")


def _retryable(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return isinstance(exc, httpx.HTTPError)


def _crashes(state: str | None) -> int:
    return int(state) if state and state.isdecimal() else 0


class Job(BaseModel):
    model_config = ConfigDict(extra="forbid")
    call_uuid: CallUuid


def api_url() -> str:
    url = os.environ.get("API_INTERNAL_URL", "https://api:8200")
    if not url.startswith("https://"):
        raise ValueError("API_INTERNAL_URL must be https")
    return url


def api_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=api_url(),
        verify=tls.client_context(),
        timeout=15,
    )


def _short(summary: str) -> str:
    first = re.split(r"(?<=[.!?])\s", summary.strip(), maxsplit=1)[0]
    return first if len(first) <= 160 else first[:157] + "..."


class TraceError(Exception):
    """The trace could not be built. Carries nothing from the cause."""


def _publish_body(result: Insights, prefix: str) -> dict[str, Any]:
    """The PUT /internal/calls/{uuid} body."""
    findings = cast(Findings, result.findings)  # analyze always sets it
    return {
        "outcome": result.outcome,
        "overall_sentiment": result.caller_sentiment.overall,
        "dominant_tone": result.caller_tone.dominant,
        "summary_short": _short(result.summary or ""),
        "storage_prefix": prefix,
        "analysis_version": 2,
        "reason_category": findings.reason.category,
        "reason_evidence": findings.reason.evidence,
        "outcome_evidence": findings.outcome.evidence,
        "needs_review": findings.needs_review,
        "scorecard": {s.item: {"answer": s.answer, "evidence": s.evidence} for s in findings.scorecard},
        "trajectory": result.caller_sentiment.trajectory,
    }


class Worker:
    def __init__(
        self,
        storage: Storage,
        client: Callable[[], httpx.AsyncClient] = api_client,
        retry_delay: float = 1.0,
    ) -> None:
        self.storage = storage
        self.client = client
        self.retry_delay = retry_delay
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self._queued: set[str] = set()
        self._background: set[asyncio.Task[None]] = set()
        self._pending: dict[str, str] = {}  # uuid to folder: the api has not been told yet

    def submit(self, uuid: str) -> None:
        if uuid not in self._queued:
            self._queued.add(uuid)
            self.queue.put_nowait(uuid)

    async def requeue_unfinished(self) -> None:
        """Queues interrupted and unanalysed calls; run() delivers what only needs sending."""
        for uuid in await asyncio.to_thread(self._scan):
            self.submit(uuid)

    def _scan(self) -> list[str]:
        keys = set(self.storage.list(""))
        fresh: list[str] = []
        crashed: list[str] = []  # last, so a call that kills the worker again does not block the others
        for key in sorted(keys):
            if not (m := _CALL_KEY.fullmatch(key)):
                continue
            prefix, uuid = m[1], m[2]
            state = self._state(prefix)
            if state == "publish" or _crashes(state) >= MAX_CRASHES:
                self._pending[uuid] = prefix
            elif state is not None or f"{prefix}/insights.json" not in keys:
                (crashed if _crashes(state) else fresh).append(uuid)
        return fresh + crashed

    def _state(self, prefix: str) -> str | None:
        key = f"{prefix}/{MARK}"
        try:
            return self.storage.get(key).decode() if self.storage.path(key).exists() else None
        except (OSError, ValueError):
            return None

    async def _mark(self, prefix: str, state: str | None) -> None:
        """Best effort: a marker that cannot be written must not fail the job."""
        key = f"{prefix}/{MARK}"
        try:
            if state is None:
                await asyncio.to_thread(self.storage.path(key).unlink, missing_ok=True)
            else:
                await asyncio.to_thread(self.storage.put, key, state.encode())
        except OSError as e:
            log.warning("job marker not updated: %s", type(e).__name__)

    async def run(self) -> None:
        """One job at a time, so the Mac's GPU is not overloaded."""
        # In the background: a stalled download must not hold up jobs (they get tone "unknown").
        warming = asyncio.create_task(self._warm())
        first = True
        await self._deliver_pending()
        while True:
            try:
                uuid = await asyncio.wait_for(self.queue.get(), REPUBLISH_S if self._pending else None)
            except TimeoutError:
                await self._deliver_pending()
                continue
            if first:  # e.g. calls requeued at startup: give the first load a bounded chance
                first = False
                if not (await asyncio.wait({warming}, timeout=FIRST_TONE_WAIT_S))[0]:
                    log.warning("tone model still loading after %.0f s; tones are unknown", FIRST_TONE_WAIT_S)
            if warming.done() and not tone.ready():
                warming = asyncio.create_task(self._warm())  # each job retries a failed load
            self._queued.discard(uuid)  # a new POST while processing reruns it
            try:
                await self.process(uuid)
            except Exception:
                log.exception("job failed", extra={"call_uuid": uuid})
            finally:
                self.queue.task_done()

    @staticmethod
    async def _warm() -> None:
        try:
            await tone.warm()
        except Exception:
            log.exception("tone model warm-up failed")

    async def process(self, uuid: str) -> None:
        measuring: set[asyncio.Task[None]] = set()
        trace, prefix = TraceLog(uuid), ""
        folder, before, writing = "", None, False
        self._pending.pop(uuid, None)
        try:
            found = await asyncio.to_thread(self.storage.find_call, uuid)
            if found is None:
                raise FileNotFoundError("no call folder")
            folder = found
            before = await asyncio.to_thread(self._state, folder)
            # Before the recording is read: this stays behind if the job kills the process.
            await self._mark(folder, str(_crashes(before) + 1))
            meta, baseline = await self._load(uuid, folder)
            prefix = folder
            # Its own task: a failing or slow measure never fails or holds up the analysis.
            measuring.add(asyncio.create_task(self._quality(uuid, prefix, baseline)))
            result = await pipeline.analyze(meta, baseline, trace)
            body = result.model_dump_json(indent=2).encode()
            publish = _publish_body(result, prefix)  # before any write: nothing after them may raise
            await self._mark(prefix, "writing")
            writing = True
            await self._write_results(prefix, trace, body)
        except asyncio.CancelledError:  # a stop, not a crash: run it again without counting it
            if folder and not writing:
                await self._mark(folder, before if before in _OUTSTANDING else str(_crashes(before)))
            raise
        except Exception as exc:
            log.exception("analysis failed", extra={"call_uuid": uuid})
            if folder:  # what was outstanding before this run still is
                await self._mark(folder, before if before in _OUTSTANDING else None)
                if before == "publish":
                    self._pending[uuid] = folder
            if prefix:  # earlier results and their trace stay as they are
                try:
                    await self._write_trace(f"{prefix}/trace-failed.json", trace, "failed")
                except Exception as e:
                    log.error("trace not written: %s", type(e).__name__, extra={"call_uuid": uuid})
            await self._settle(measuring)
            await self._event("insights_failed", uuid, {"reason": type(exc).__name__})
            return
        await self._mark(prefix, "publish")
        await self._settle(measuring)  # the UI reloads once, on the event below
        try:
            await self._publish(uuid, prefix, publish)
        except Exception as exc:
            if _retryable(exc):  # a rejected result waits for the next start instead
                self._pending[uuid] = prefix
            raise
        log.info("insights ready in %d ms", result.processing_ms, extra={"call_uuid": uuid})
        if (model := os.environ.get("JUDGE_MODEL", "").strip()) and result.turns:
            await self._judge(uuid, prefix, trace, result, model)

    async def _judge(self, uuid: str, prefix: str, trace: TraceLog, result: Insights, model: str) -> None:
        """Runs after the first publish. A stop or crash while judging leaves the call ready, unjudged."""
        verdicts = await judge.judge(result, model, trace)
        written = False
        try:
            judged = judge.apply(result, verdicts)
            body = judged.model_dump_json(indent=2).encode()
            publish = _publish_body(judged, prefix)
            # Before the rewrite: a death after it must still send it. Before it, resending is harmless.
            await self._mark(prefix, "publish")
            # This run's first trace is the one put back if insights.json cannot be rewritten.
            await self._write_results(prefix, trace, body)
            written = True
            await self._publish(uuid, prefix, publish)
        except Exception as exc:  # the published analysis stands
            log.warning("judged result not published: %s", type(exc).__name__, extra={"call_uuid": uuid})
            if not written:  # the api already has what is on disk
                await self._mark(prefix, None)
            elif _retryable(exc):
                self._pending[uuid] = prefix

    async def _publish(self, uuid: str, prefix: str, body: dict[str, Any]) -> None:
        await self._send("PUT", f"/internal/calls/{uuid}", body)
        await self._event("insights_ready", uuid, {})
        await self._mark(prefix, None)

    async def _deliver_pending(self) -> None:
        for uuid, prefix in list(self._pending.items()):
            del self._pending[uuid]
            try:
                await self._deliver(uuid, prefix)
            except Exception as exc:
                log.warning("result not delivered: %s", type(exc).__name__, extra={"call_uuid": uuid})
                if _retryable(exc):  # the api is unwell: keep this one, leave the rest for later
                    self._pending[uuid] = prefix
                    return

    async def _deliver(self, uuid: str, prefix: str) -> None:
        """Sends stored results; a call given up on without any is reported as failed."""
        key = f"{prefix}/insights.json"
        if not await asyncio.to_thread(self.storage.path(key).exists):
            await self._event("insights_failed", uuid, {"reason": "RepeatedCrash"})
            return
        result = Insights.model_validate_json(await asyncio.to_thread(self.storage.get, key))
        await self._publish(uuid, prefix, _publish_body(result, prefix))

    async def _write_results(self, prefix: str, trace: TraceLog, insights: bytes) -> None:
        """trace.json first: a ready call has its trace, and a first run that crashes in between reruns."""
        key = f"{prefix}/trace.json"
        path = self.storage.path(key)
        previous = await asyncio.to_thread(self.storage.get, key) if path.exists() else None
        await self._write_trace(key, trace, "ready")
        try:
            await asyncio.to_thread(self.storage.put, f"{prefix}/insights.json", insights)
        except Exception:
            # Old results must not sit beside this run's trace.
            try:
                if previous is None:
                    await asyncio.to_thread(path.unlink, missing_ok=True)
                else:
                    await asyncio.to_thread(self.storage.put, key, previous)
            except Exception as e:
                log.error("earlier trace not restored: %s", type(e).__name__)
            raise

    async def _write_trace(self, key: str, trace: TraceLog, result: Literal["ready", "failed"]) -> None:
        try:
            body = trace.build(result).model_dump_json(indent=2).encode()
        except Exception as e:
            # A pydantic message quotes trace text: log the class only, and drop the chained cause.
            log.error("trace not built: %s", type(e).__name__, extra={"call_uuid": trace.call_uuid})
            raise TraceError from None
        await asyncio.to_thread(self.storage.put, key, body)

    async def _quality(self, uuid: str, prefix: str, baseline: bytes) -> None:
        try:
            measured = await asyncio.to_thread(quality.measure, baseline)
            body = measured.model_dump_json(indent=2).encode()
            await asyncio.to_thread(self.storage.put, f"{prefix}/quality.json", body)
        except Exception as exc:
            log.warning("audio quality not measured: %s", type(exc).__name__, extra={"call_uuid": uuid})

    async def _settle(self, measuring: set[asyncio.Task[None]]) -> None:
        if measuring and not (await asyncio.wait(measuring, timeout=QUALITY_WAIT_S))[0]:
            log.warning("audio quality still running; publishing without it")
            self._background |= measuring  # keep a reference until it ends
            for task in measuring:
                task.add_done_callback(self._background.discard)

    async def _load(self, uuid: str, prefix: str) -> tuple[Metadata, bytes]:
        key = f"{prefix}/metadata.json"
        meta = Metadata.model_validate_json(await asyncio.to_thread(self.storage.get, key))
        if meta.call_uuid != uuid:
            raise ValueError("metadata uuid does not match its folder")
        # The baseline recording alone triggers analysis; tap audio is never needed.
        recording = f"{prefix}/baseline-stereo.wav"
        size = (await asyncio.to_thread(self.storage.path(recording).stat)).st_size
        if size > audio.MAX_BYTES:
            raise ValueError("recording too large")
        baseline = await asyncio.to_thread(self.storage.get, recording)
        return meta, baseline

    async def _event(self, type_: str, uuid: str, data: dict[str, Any]) -> None:
        event = Event.model_validate(
            {"type": type_, "call_uuid": uuid, "at": datetime.now(UTC), "data": data}
        )
        await self._send("POST", "/internal/events", event.model_dump(mode="json"))

    async def _send(self, method: str, path: str, body: dict[str, Any]) -> None:
        async with self.client() as http:
            for attempt in range(ATTEMPTS):
                try:
                    (await http.request(method, path, json=body)).raise_for_status()
                    return
                except httpx.HTTPError as exc:
                    if attempt == ATTEMPTS - 1 or not _retryable(exc):
                        raise
                    await asyncio.sleep(self.retry_delay * 2**attempt)


def create_app(worker: Worker) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await worker.requeue_unfinished()
        task = asyncio.create_task(worker.run())
        yield
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/jobs", status_code=202)
    async def jobs(job: Job) -> None:
        worker.submit(job.call_uuid)

    return app
