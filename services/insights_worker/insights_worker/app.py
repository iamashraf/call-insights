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

from insights_worker import audio, pipeline, quality
from insights_worker.trace import TraceLog

log = logging.getLogger(__name__)
FIRST_TONE_WAIT_S = 300.0  # jobs queued at start wait this long for the first model load
_CALL_KEY = re.compile(rf"(\d{{4}}/\d\d/\d\d/({UUID_RE.pattern}))/metadata\.json")
ATTEMPTS = 5
QUALITY_WAIT_S = 2.0  # quality runs beside the analysis; publishing waits at most this for it


class Job(BaseModel):
    model_config = ConfigDict(extra="forbid")
    call_uuid: CallUuid


def api_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=os.environ.get("API_INTERNAL_URL", "https://api:8200"),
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

    def submit(self, uuid: str) -> None:
        if uuid not in self._queued:
            self._queued.add(uuid)
            self.queue.put_nowait(uuid)

    async def requeue_unfinished(self) -> None:
        keys = set(await asyncio.to_thread(self.storage.list, ""))
        for key in sorted(keys):
            if (m := _CALL_KEY.fullmatch(key)) and f"{m[1]}/insights.json" not in keys:
                self.submit(m[2])

    async def run(self) -> None:
        """One job at a time, so the Mac's GPU is not overloaded."""
        # In the background: a stalled download must not hold up jobs (they get tone "unknown").
        warming = asyncio.create_task(self._warm())
        first = True
        while True:
            uuid = await self.queue.get()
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
        try:
            prefix, meta, baseline = await self._load(uuid)
            # Its own task: a failing or slow measure never fails or holds up the analysis.
            measuring.add(asyncio.create_task(self._quality(uuid, prefix, baseline)))
            result = await pipeline.analyze(meta, baseline, trace)
            body = result.model_dump_json(indent=2).encode()
            publish = _publish_body(result, prefix)  # before any write: nothing after them may raise
            await self._write_results(prefix, trace, body)
        except Exception as exc:
            log.exception("analysis failed", extra={"call_uuid": uuid})
            if prefix:  # earlier results and their trace stay as they are
                try:
                    await self._write_trace(f"{prefix}/trace-failed.json", trace, "failed")
                except Exception as e:
                    log.error("trace not written: %s", type(e).__name__, extra={"call_uuid": uuid})
            await self._settle(measuring)
            await self._event("insights_failed", uuid, {"reason": type(exc).__name__})
            return
        await self._settle(measuring)  # the UI reloads once, on the event below
        # shortcut: if the api stays down past the retries the row stays "processing" until
        # another POST /jobs; persist a "published" marker if that ever matters.
        await self._send("PUT", f"/internal/calls/{uuid}", publish)
        await self._event("insights_ready", uuid, {})
        log.info("insights ready in %d ms", result.processing_ms, extra={"call_uuid": uuid})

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

    async def _load(self, uuid: str) -> tuple[str, Metadata, bytes]:
        for key in await asyncio.to_thread(self.storage.list, ""):
            if (m := _CALL_KEY.fullmatch(key)) and m[2] == uuid:
                break
        else:
            raise FileNotFoundError("no call folder")
        prefix = m[1]
        meta = Metadata.model_validate_json(await asyncio.to_thread(self.storage.get, key))
        if meta.call_uuid != uuid:
            raise ValueError("metadata uuid does not match its folder")
        # The baseline recording alone triggers analysis; tap audio is never needed.
        recording = f"{prefix}/baseline-stereo.wav"
        size = (await asyncio.to_thread(self.storage.path(recording).stat)).st_size
        if size > audio.MAX_BYTES:
            raise ValueError("recording too large")
        baseline = await asyncio.to_thread(self.storage.get, recording)
        return prefix, meta, baseline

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
                except httpx.HTTPError:
                    if attempt == ATTEMPTS - 1:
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
