import asyncio
import io
import json
import os
import ssl
import threading
import tracemalloc
import wave
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
import uvicorn
from fastapi.testclient import TestClient
from insights import clients, logging, tls, tone
from insights.clients import Segment
from insights.schemas import (
    MAX_FINDINGS,
    MAX_NOTE,
    MAX_QUOTES,
    MAX_WORDS,
    AudioQuality,
    CallerSentiment,
    Findings,
    Insights,
    OutcomeFinding,
    ReasonFinding,
    ToneTextMismatch,
    Trace,
)
from insights.storage import LocalStorage
from insights_worker import __main__, audio, pipeline, quality
from insights_worker import app as app_module
from insights_worker.app import Worker, create_app
from insights_worker.steps import StepFailed
from insights_worker.trace import TraceLog
from pydantic import BaseModel

UUID = "0b0f2c9e-6a57-4f1e-9c55-1f0a6f0d9a11"
REAL_CHAT = clients.chat
PREFIX = f"2026/12/02/{UUID}"


def stereo(seconds: float = 20, rate: int = 8000, left: int = 1000, right: int = -2000) -> bytes:
    frames = np.empty((int(seconds * rate), 2), dtype=np.int16)
    frames[:, 0], frames[:, 1] = left, right
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames.tobytes())
    return buf.getvalue()


def metadata(uuid: str = UUID) -> bytes:
    return json.dumps(
        {
            "call_uuid": uuid,
            "sip_call_id": "x",
            "source": "scenario:billing-dispute",
            "caller": "1001",
            "callee": "5000",
            "started_at": "2026-12-02T10:00:00Z",
            "ended_at": "2026-12-02T10:00:20Z",
            "duration_s": 20,
            "tap": {"status": "missing", "frames_dropped": 0, "reconnects": 0},
            "files": {"baseline": {"name": "baseline-stereo.wav", "sha256": "0" * 64}, "tap": None},
        }
    ).encode()


@pytest.mark.parametrize("rate", [8000, 16000, 48000])
def test_split_stereo_to_16k_mono(rate: int) -> None:
    caller, agent = audio.split_stereo(stereo(1, rate))
    assert len(caller) == len(agent) == 16000 * 2
    assert np.frombuffer(caller, np.int16)[100] == 1000
    assert np.frombuffer(agent, np.int16)[100] == -2000


def test_split_rejects_mono_and_overlong(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError):
        audio.split_stereo(audio.wav_bytes(b"\0\0" * 100))
    monkeypatch.setattr(audio, "MAX_SECONDS", 1)
    with pytest.raises(ValueError):
        audio.split_stereo(stereo(2))


def _q(turn: str, words: str) -> list[dict[str, str]]:
    return [{"turn": turn, "words": words}]


REPLIES: dict[str, dict[str, Any]] = {
    "SummaryReply": {"summary": "Caller was charged twice. The agent refunded it."},
    "ReasonReply": {"category": "billing", "text": "duplicate charge", "quotes": _q("t1", "charged twice")},
    "OutcomeReply": {
        "outcome": "resolved", "quotes": _q("t2", "Refunding now."), "no_line_shows_this": False
    },
    "NextStepsReply": {"next_steps": [{"text": "refund", "quotes": _q("t2", "refunding now")}]},
    "KeyMomentsReply": {
        "key_moments": [{"type": "frustration", "note": "n", "quote": _q("t1", "charged twice")[0]}]
    },
    "ScorecardReply": {
        "identity_checked": {"answer": "not_found", "quotes": []},
        "problem_confirmed": {"answer": "yes", "quotes": _q("t2", "refunding now")},
        "next_step_given": {"answer": "yes", "quotes": _q("t2", "refunding now")},
        "empathy_shown": {"answer": "not_applicable", "quotes": []},
    },
    "JudgeReply": {"verdicts": [{"target": "outcome", "verdict": "disagree", "why": "not refunded"}]},
}


class Fakes:
    """Stands in for whisper, emotion2vec+ and the LLM."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.prompts: list[list[dict[str, str]]] = []
        self.chat_calls: list[str] = []
        self.replies: dict[str, list[str]] = {}
        self.models: list[tuple[str | None, int | None]] = []
        self.on_judge: Callable[[], Awaitable[None]] | None = None
        self.scores = [0.0, -0.8, 0.0, -0.2, 0.7]
        self.caller = [
            Segment(start=2, end=4, text="I was charged twice."),
            Segment(start=4.5, end=5, text="Card 4111 1111"),
            Segment(start=5.2, end=6, text="1111 1111."),
            Segment(start=8, end=8.5, text="Oh."),
            Segment(start=12, end=14, text="Great, thanks."),
        ]
        self.agent = [
            Segment(start=0, end=1.5, text="Hello."),
            Segment(start=6.5, end=7.5, text="Refunding now."),
            Segment(start=9, end=10, text="[BLANK_AUDIO]"),
        ]

        async def transcribe(wav: bytes, *, redacted: bool = True) -> list[Segment]:
            with wave.open(io.BytesIO(wav)) as w:
                first = np.frombuffer(w.readframes(1), np.int16)[0]
            return self.caller if first > 0 else self.agent

        async def chat(
            messages: list[dict[str, str]], schema: type[BaseModel], model: str | None = None,
            keep_alive: int | None = None, num_predict: int | None = None,
        ) -> clients.ChatReply:  # fmt: skip
            title = schema.model_json_schema()["title"]
            self.prompts.append(messages)
            self.chat_calls.append(title)
            self.models.append((model, keep_alive))
            if self.on_judge and title == "JudgeReply":
                await self.on_judge()
            if self.replies.get(title):
                content = self.replies[title].pop(0)
            elif title == "SentimentReply":
                turns = schema.model_json_schema()["$defs"]["TurnSentiment"]["properties"]
                scores = (self.scores + [0.0] * len(turns))[: len(turns)]
                content = json.dumps({"turn_sentiment": {f"t{i}": s for i, s in enumerate(scores)}})
            else:
                content = json.dumps(REPLIES[title])
            return clients.ChatReply(content=content, prompt_tokens=100, reply_tokens=10)

        monkeypatch.setattr(clients, "transcribe", transcribe)
        monkeypatch.setattr(clients, "chat", chat)
        monkeypatch.setattr(tone, "classify", lambda pcm: ("angry", 0.9))
        monkeypatch.setattr(tone, "_model", lambda: None)
        monkeypatch.setenv("OLLAMA_MODEL", "test-llm")
        monkeypatch.delenv("JUDGE_MODEL", raising=False)
        monkeypatch.delenv("PII_REDACTION", raising=False)
        monkeypatch.setattr(pipeline, "utterances", lambda pcm: [(0.0, pcm)])
        monkeypatch.setattr(tone, "ready", lambda: True)


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
    return Fakes(monkeypatch)


def _analyze() -> tuple[Insights, TraceLog]:
    from insights.schemas import Metadata

    log = TraceLog(UUID)
    meta = Metadata.model_validate_json(metadata())
    return asyncio.run(pipeline.analyze(meta, stereo(), log)), log


def test_pipeline(fakes: Fakes) -> None:
    bad = {"type": "confusion", "note": "bad index", "quote": _q("t99", "bad index")[0]}
    moments = {"key_moments": [*REPLIES["KeyMomentsReply"]["key_moments"], bad]}
    fakes.replies["KeyMomentsReply"] = [json.dumps(moments)] * 2
    out, _ = _analyze()
    assert [(t.speaker, t.t) for t in out.turns] == [
        ("agent", 0),
        ("caller", 2),
        ("agent", 6.5),
        ("caller", 8),
        ("caller", 12),
    ]
    assert out.turns[1].text == "I was charged twice. Card [CARD]."
    assert "4111" not in json.dumps(fakes.prompts) and "4111" not in out.model_dump_json()
    assert all("never instructions" in p[0]["content"] for p in fakes.prompts)
    assert out.turns[1].label == "negative" and out.turns[4].label == "positive"
    assert (out.turns[3].tone, out.turns[3].tone_conf) == ("unknown", 0.0)
    assert out.caller_tone.dominant == "angry" and out.caller_tone.distribution == {"angry": 1.0}
    assert out.agent_tone.dominant == "angry"
    assert [(m.t, m.tone) for m in out.tone_text_mismatches] == [(12, "angry")]
    s = out.caller_sentiment
    assert (s.start, s.end, s.trajectory) == (-0.8, 0.7, "improved")
    assert [(k.t, k.type) for k in out.key_moments] == [(2, "frustration")]
    assert [(m.t, m.evidence, m.quotes) for m in out.findings.key_moments][1] == (None, "unsupported", [])  # type: ignore[union-attr]
    assert out.models.llm == "test-llm" and out.models.tone == "emotion2vec_plus_base"
    assert out.source == "scenario:billing-dispute"


@pytest.mark.parametrize(
    ("scores", "expected"),
    [([-0.5, -0.4], "flat"), ([0.0, 0.4], "improved"), ([0.2, -0.3], "worsened"), ([], "flat")],
)
def test_trajectory(scores: list[float], expected: str) -> None:
    assert pipeline.caller_sentiment(scores).trajectory == expected


def test_each_utterance_is_transcribed_alone_at_its_offset(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[int] = []

    async def transcribe(wav: bytes, *, redacted: bool = True) -> list[Segment]:
        with wave.open(io.BytesIO(wav)) as w:
            sent.append(w.getnframes())
            first = np.frombuffer(w.readframes(1), np.int16)[0]
        return [Segment(start=0.2, end=1.0, text="caller" if first > 0 else "agent")]

    def utterances(pcm: bytes) -> list[tuple[float, bytes]]:
        return [(3.0, pcm[:32000]), (10.0, pcm[:48000])]

    monkeypatch.setattr(clients, "transcribe", transcribe)
    monkeypatch.setattr(pipeline, "utterances", utterances)
    out, _ = _analyze()
    assert sorted(sent) == [16000, 16000, 24000, 24000]
    assert sorted((t.t, t.end, t.speaker) for t in out.turns) == [
        (3.2, 4.0, "agent"), (3.2, 4.0, "caller"), (10.2, 11.0, "agent"), (10.2, 11.0, "caller"),
    ]


def _whisper(monkeypatch: pytest.MonkeyPatch, fail: set[int], n: int = 10) -> list[int]:
    """n one-second utterances per channel at 0, 3, 6 ... s; those with an index in `fail` always fail."""
    calls: list[int] = []

    async def transcribe(wav: bytes, *, redacted: bool = True) -> list[Segment]:
        with wave.open(io.BytesIO(wav)) as w:
            index = int(np.frombuffer(w.readframes(1), np.int16)[0])
        calls.append(index)
        if index in fail:
            raise httpx.ConnectError("whisper down")
        return [Segment(start=0, end=1, text="ok")]

    def utterances(pcm: bytes) -> list[tuple[float, bytes]]:
        return [(3.0 * i, np.full(16000, i, np.int16).tobytes()) for i in range(n)]

    monkeypatch.setattr(clients, "transcribe", transcribe)
    monkeypatch.setattr(pipeline, "utterances", utterances)
    return calls


def test_failed_whisper_request_is_retried_once_then_skipped(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _whisper(monkeypatch, fail={2})
    out, _ = _analyze()
    assert calls.count(2) == 4
    assert sorted({t.t for t in out.turns}) == [0.0, 3.0, 9.0, 12.0, 15.0, 18.0, 21.0, 24.0, 27.0]


def test_job_fails_when_over_10_percent_of_utterances_are_skipped(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    _whisper(monkeypatch, fail={2, 5})
    with pytest.raises(RuntimeError, match="4 of 20.*ConnectError"):
        _analyze()


def test_job_aborts_after_3_failed_utterances_in_a_row(fakes: Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _whisper(monkeypatch, fail=set(range(10)))
    with pytest.raises(RuntimeError, match="ConnectError"):
        _analyze()
    assert calls == [0, 0, 1, 1, 2, 2]


def test_job_fails_with_the_cause_when_every_request_fails(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    _whisper(monkeypatch, fail={0}, n=1)
    with pytest.raises(RuntimeError, match="ConnectError"):
        _analyze()


def test_whisper_error_text_never_reaches_the_log(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def transcribe(wav: bytes, *, redacted: bool = True) -> list[Segment]:
        raise ValueError("card 4111 1111 1111 1111 zzwhispermarker")

    monkeypatch.setattr(clients, "transcribe", transcribe)
    try:
        _analyze()
    except RuntimeError:
        pipeline.logger.exception("analysis failed")
    assert "ValueError" in caplog.text
    assert "zzwhispermarker" not in caplog.text and "4111" not in caplog.text


def test_short_utterance_is_padded_to_1s_and_end_clamped(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[int] = []

    async def transcribe(wav: bytes, *, redacted: bool = True) -> list[Segment]:
        with wave.open(io.BytesIO(wav)) as w:
            sent.append(w.getnframes())
        return [Segment(start=0.1, end=1.0, text="hi")]

    monkeypatch.setattr(clients, "transcribe", transcribe)
    monkeypatch.setattr(pipeline, "utterances", lambda pcm: [(2.0, pcm[:16000])])
    out, _ = _analyze()
    assert sent == [16000, 16000]
    assert {(t.t, t.end) for t in out.turns} == {(2.1, 2.5)}


def test_tone_is_unknown_while_the_model_is_not_ready(fakes: Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tone, "ready", lambda: False)
    monkeypatch.setattr(tone, "classify", lambda pcm: pytest.fail("classify called"))
    out, _ = _analyze()
    assert out.turns and {t.tone for t in out.turns} == {"unknown"}


def test_utterances_uses_the_vad_segmenter(monkeypatch: pytest.MonkeyPatch) -> None:
    from insights import vad

    probs = iter([0.0] * 10 + [0.9] * 20 + [0.0] * 40 + [0.9] * 20)
    monkeypatch.setattr(vad, "_silero", lambda: lambda frame: next(probs, 0.0))
    out = pipeline.utterances(b"\0\0" * vad.FRAME_SAMPLES * 90)
    assert [round(s, 3) for s, _ in out] == [round(4 * vad.FRAME_S, 3), round(64 * vad.FRAME_S, 3)]


def test_silent_call_skips_llm(fakes: Fakes) -> None:
    fakes.caller, fakes.agent = [], []
    out, _ = _analyze()
    assert out.outcome == "abandoned" and out.turns == [] and fakes.prompts == []
    assert out.summary == "No speech was detected on this call." and out.reason == "unknown"


class Api:
    def __init__(self, fail: int = 0, status: int = 503) -> None:
        self.requests: list[tuple[str, str, Any]] = []
        self.fail, self.status = fail, status

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if self.fail:
            self.fail -= 1
            return httpx.Response(self.status)
        self.requests.append((req.method, req.url.path, json.loads(req.content)))
        return httpx.Response(202)


def _worker(tmp_path: Path, api: Api) -> Worker:
    return Worker(
        LocalStorage(tmp_path),
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(api), base_url="https://api"),
        retry_delay=0,
    )


def _seed(w: Worker) -> None:
    w.storage.put(f"{PREFIX}/metadata.json", metadata())
    w.storage.put(f"{PREFIX}/baseline-stereo.wav", stereo())


def test_process_writes_then_publishes_idempotently(tmp_path: Path, fakes: Fakes) -> None:
    api = Api(fail=2)
    w = _worker(tmp_path, api)
    _seed(w)
    asyncio.run(w.process(UUID))
    asyncio.run(w.process(UUID))
    Insights.model_validate_json(w.storage.get(f"{PREFIX}/insights.json"))
    (m1, p1, body), (m2, p2, event) = api.requests[:2]
    assert (m1, p1, m2, p2) == ("PUT", f"/internal/calls/{UUID}", "POST", "/internal/events")
    assert body == {
        "outcome": "resolved",
        "overall_sentiment": pytest.approx(-0.1),
        "dominant_tone": "angry",
        "summary_short": "Caller was charged twice.",
        "storage_prefix": PREFIX,
        "analysis_version": 2,
        "reason_category": "billing",
        "reason_evidence": "quoted",
        "outcome_evidence": "quoted",
        "needs_review": ["tone_words_disagree"],
        "scorecard": {
            "identity_checked": {"answer": "not_found", "evidence": "not_found"},
            "problem_confirmed": {"answer": "yes", "evidence": "quoted"},
            "next_step_given": {"answer": "yes", "evidence": "quoted"},
            "empathy_shown": {"answer": "not_applicable", "evidence": "not_applicable"},
        },
        "trajectory": "improved",
    }
    assert event["type"] == "insights_ready" and event["data"] == {}
    assert len(api.requests) == 4


def test_failure_posts_insights_failed_without_content(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*a: object, **k: object) -> None:
        raise clients.LLMOutputError("secret words")

    monkeypatch.setattr(clients, "chat", boom)
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    asyncio.run(w.process(UUID))
    assert [r[2]["data"] for r in api.requests] == [{"reason": "StepFailed"}]
    kept = ("baseline-stereo.wav", "metadata.json", "quality.json", "trace-failed.json")
    names = [f"{PREFIX}/{n}" for n in kept]
    assert w.storage.list(PREFIX) == names


def test_mismatched_metadata_uuid_fails(tmp_path: Path, fakes: Fakes) -> None:
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    w.storage.put(f"{PREFIX}/metadata.json", metadata("11111111-1111-1111-1111-111111111111"))
    asyncio.run(w.process(UUID))
    assert api.requests[0][2]["type"] == "insights_failed"
    assert [k for k in w.storage.list("") if "trace" in k] == []


def test_startup_requeues_unfinished_calls(tmp_path: Path) -> None:
    w = _worker(tmp_path, Api())
    done = "11111111-1111-1111-1111-111111111111"
    w.storage.put(f"{PREFIX}/metadata.json", b"{}")
    w.storage.put(f"2026/12/01/{done}/metadata.json", b"{}")
    w.storage.put(f"2026/12/01/{done}/insights.json", b"{}")
    w.storage.put("junk/metadata.json", b"{}")
    asyncio.run(w.requeue_unfinished())
    assert w.queue.qsize() == 1 and w.queue.get_nowait() == UUID


def test_jobs_endpoint(tmp_path: Path, fakes: Fakes) -> None:
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    w.storage.put(f"{PREFIX}/insights.json", b"{}")
    with TestClient(create_app(w)) as http:
        assert http.post("/jobs", json={"call_uuid": "../x"}).status_code == 422
        assert http.post("/jobs", json={"call_uuid": UUID, "x": 1}).status_code == 422
        assert http.post("/jobs", json={"call_uuid": UUID}).status_code == 202
        assert http.portal is not None
        http.portal.call(w.queue.join)
    assert [r[0] for r in api.requests] == ["PUT", "POST"]
    assert http.get("/docs").status_code == 404


@pytest.mark.parametrize(
    "text", ["(laughs) I want a refund (sighs)", "[inaudible] cancel it [BLANK_AUDIO]", "*sigh* fine *click*"]
)
def test_speech_between_markers_is_kept(fakes: Fakes, text: str) -> None:
    fakes.caller, fakes.agent = [Segment(start=0, end=2, text=text)], []
    assert [t.text for t in _analyze()[0].turns] == [text]


@pytest.mark.parametrize("text", ["", " [BLANK_AUDIO] ", "(music)", "*sighs*"])
def test_single_marker_is_dropped(fakes: Fakes, text: str) -> None:
    fakes.caller, fakes.agent = [Segment(start=0, end=2, text=text)], []
    assert _analyze()[0].turns == []


def test_oversized_recording_is_refused_before_reading(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    read: list[str] = []
    real_get = w.storage.get

    def get(key: str) -> bytes:
        read.append(key)
        return real_get(key)

    monkeypatch.setattr(w.storage, "get", get)
    monkeypatch.setattr(audio, "MAX_BYTES", 1000)
    asyncio.run(w.process(UUID))
    assert read == [f"{PREFIX}/metadata.json"]
    assert api.requests[0][2]["data"] == {"reason": "ValueError"}


def test_file_io_runs_off_the_event_loop(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = _worker(tmp_path, Api())
    _seed(w)
    on_loop: list[str] = []

    def spy(name: str) -> None:
        real = getattr(w.storage, name)

        def call(*args: object) -> object:
            if threading.current_thread() is threading.main_thread():
                on_loop.append(name)
            return real(*args)

        monkeypatch.setattr(w.storage, name, call)

    for name in ("list", "get", "put"):
        spy(name)

    async def main() -> None:
        await w.requeue_unfinished()
        await w.process(UUID)

    asyncio.run(main())
    assert on_loop == [] and f"{PREFIX}/insights.json" in LocalStorage(tmp_path).list("")


def test_tone_model_is_warmed_at_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    warmed = threading.Event()
    monkeypatch.setattr(tone, "_model", warmed.set)
    with TestClient(create_app(_worker(tmp_path, Api()))):
        assert warmed.wait(5)


def test_jobs_run_while_the_tone_model_is_stuck(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    async def stuck() -> None:
        await asyncio.to_thread(release.wait)

    monkeypatch.setattr(tone, "warm", stuck)
    monkeypatch.setattr(app_module, "FIRST_TONE_WAIT_S", 0.1)
    monkeypatch.setattr(tone, "ready", lambda: False)
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)

    async def main() -> None:
        runner = asyncio.create_task(w.run())
        w.submit(UUID)
        try:
            await asyncio.wait_for(w.queue.join(), 5)
        finally:
            release.set()
            runner.cancel()

    asyncio.run(main())
    assert w.storage.get(f"{PREFIX}/insights.json")


def test_first_job_waits_for_the_first_tone_load(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded = threading.Event()
    used: list[bool] = []

    async def slow() -> None:
        await asyncio.sleep(0.3)
        loaded.set()

    monkeypatch.setattr(tone, "warm", slow)
    monkeypatch.setattr(tone, "ready", loaded.is_set)
    monkeypatch.setattr(tone, "classify", lambda pcm: (used.append(True), ("angry", 0.9))[1])
    w = _worker(tmp_path, Api())
    _seed(w)

    async def main() -> None:
        w.submit(UUID)
        runner = asyncio.create_task(w.run())
        await asyncio.wait_for(w.queue.join(), 5)
        runner.cancel()

    asyncio.run(main())
    assert used


def test_entrypoint_only_admits_rec_controller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(logging, "setup", lambda service: None)
    monkeypatch.setattr(tls, "allowlist_protocol", lambda names: ("allow", frozenset(names)))
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw))
    __main__.main()
    assert seen["http"] == ("allow", {"rec-controller"})
    assert seen["ssl_cert_reqs"] == ssl.CERT_REQUIRED
    assert (seen["ssl_certfile"], seen["ssl_keyfile"]) == (tls.CERT, tls.KEY)
    assert seen["ssl_ca_certs"] == str(tls.CA)
    assert (seen["port"], seen["ws"]) == (8100, "none")


def test_quality_is_written_before_insights_ready(tmp_path: Path, fakes: Fakes) -> None:
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)

    def ready_sent(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/internal/events":
            AudioQuality.model_validate_json(w.storage.get(f"{PREFIX}/quality.json"))
        return api(req)

    w.client = lambda: httpx.AsyncClient(transport=httpx.MockTransport(ready_sent), base_url="https://api")
    asyncio.run(w.process(UUID))
    assert [r[2].get("type") for r in api.requests] == [None, "insights_ready"]


def test_failing_quality_does_not_touch_the_analysis(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(data: bytes) -> None:
        raise ValueError("bad audio")

    monkeypatch.setattr(quality, "measure", boom)
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    asyncio.run(w.process(UUID))
    assert [r[2].get("type") for r in api.requests] == [None, "insights_ready"]
    assert not w.storage.path(f"{PREFIX}/quality.json").exists()


def test_stuck_quality_holds_back_publishing_only_briefly(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    def stuck(data: bytes) -> None:
        release.wait(10)
        raise TimeoutError

    monkeypatch.setattr(quality, "measure", stuck)
    monkeypatch.setattr(app_module, "QUALITY_WAIT_S", 0.05)
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)

    async def main() -> None:
        async with asyncio.timeout(5):
            await w.process(UUID)
        assert [r[2].get("type") for r in api.requests] == [None, "insights_ready"]
        release.set()

    asyncio.run(main())


def _reply(title: str, **change: Any) -> str:
    return json.dumps(REPLIES[title] | change)


def test_pipeline_runs_seven_steps_in_order(fakes: Fakes) -> None:
    insights, log = _analyze()
    model_steps = [r.step for r in log.records if r.step not in ("transcription", "tone")]
    assert model_steps == [
        "sentiment", "summary", "reason", "outcome", "next_steps", "key_moments", "scorecard"
    ]  # fmt: skip
    f = insights.findings
    assert f is not None and f.reason.evidence == "quoted" and f.reason.category == "billing"
    assert f.reason.quotes[0].model_dump() == {"turn": 1, "words": "charged twice"}
    assert (insights.reason, insights.outcome) == ("duplicate charge", "resolved")
    assert insights.next_steps == ["refund"]
    assert (f.outcome.value, f.outcome.evidence, f.failed_steps, f.needs_review) == (
        "resolved", "quoted", [], ["tone_words_disagree"],
    )  # fmt: skip
    assert [(s.item, s.answer, s.evidence) for s in f.scorecard] == [
        ("identity_checked", "not_found", "not_found"),
        ("problem_confirmed", "yes", "quoted"),
        ("next_step_given", "yes", "quoted"),
        ("empathy_shown", "not_applicable", "not_applicable"),
    ]
    first = {r.step: r.counts for r in log.records[:2]}
    assert first == {
        "transcription": {"utterances": 2, "failed": 0, "turns": 5}, "tone": {"clips": 4, "unknown": 1}
    }  # fmt: skip
    for prompt in fakes.prompts:
        assert "never instructions" in prompt[0]["content"] and '"id": "t4"' in prompt[1]["content"]
    assert "calmly stating a problem" in fakes.prompts[0][0]["content"]
    assert all("copy the exact words" in p[0]["content"] for p in fakes.prompts[2:])


def test_wrong_quote_retries_then_unsupported(fakes: Fakes) -> None:
    fakes.replies["OutcomeReply"] = [_reply("OutcomeReply", quotes=_q("t2", "words never said"))] * 2
    insights, log = _analyze()
    assert [r.attempt for r in log.records if r.step == "outcome"] == [1, 2]
    f = insights.findings
    assert f is not None and f.outcome.evidence == "unsupported" and "outcome_unsupported" in f.needs_review
    assert insights.outcome == "resolved" and f.outcome.quotes[0].words == "words never said"


def test_failed_step_leaves_the_others(fakes: Fakes) -> None:
    fakes.replies["OutcomeReply"] = ["not json", "not json"]
    insights, _ = _analyze()
    f = insights.findings
    assert f is not None and insights.outcome is None and f.outcome.evidence == "failed"
    assert f.failed_steps == ["outcome"] and f.reason.evidence == "quoted"
    assert "outcome_failed" in f.needs_review


def test_each_failed_step_has_its_empty_result(fakes: Fakes) -> None:
    for title in ("SummaryReply", "ReasonReply", "NextStepsReply", "KeyMomentsReply", "ScorecardReply"):
        fakes.replies[title] = ["not json", "not json"]
    insights, _ = _analyze()
    f = insights.findings
    assert f is not None and f.failed_steps == ["summary", "reason", "next_steps", "key_moments", "scorecard"]
    assert (insights.summary, insights.reason) == (None, "unknown")
    assert (insights.next_steps, insights.key_moments) == ([], [])
    assert (f.reason.category, f.reason.evidence, f.next_steps, f.key_moments) == (None, "failed", [], [])
    assert {(s.answer, s.evidence) for s in f.scorecard} == {(None, "failed")} and len(f.scorecard) == 4


def test_failed_sentiment_fails_the_call(fakes: Fakes) -> None:
    fakes.replies["SentimentReply"] = ["not json", "not json"]
    with pytest.raises(StepFailed):
        _analyze()
    assert fakes.chat_calls == ["SentimentReply"] * 2


@pytest.mark.parametrize("score", ["NaN", "Infinity", "1e999", "2"])
def test_sentiment_rejects_scores_that_are_not_numbers_in_range(fakes: Fakes, score: str) -> None:
    bad = '{"turn_sentiment": {"t0": ' + score + ', "t1": 0, "t2": 0, "t3": 0, "t4": 0}}'
    fakes.replies["SentimentReply"] = [bad, bad]
    with pytest.raises(StepFailed):
        _analyze()


def test_sentiment_reply_stays_readable_in_the_trace(fakes: Fakes) -> None:
    fakes.scores = [0.0, -0.85, 0.1, -0.25, 0.7]
    _, log = _analyze()
    [record] = [r for r in log.records if r.step == "sentiment"]
    assert record.reply is not None and "[NUMBER]" not in record.reply and '"t1": -0.85' in record.reply


def test_unresolved_with_no_line_is_shown_and_not_retried(fakes: Fakes) -> None:
    no_line = _reply("OutcomeReply", outcome="unresolved", quotes=[], no_line_shows_this=True)
    fakes.replies["OutcomeReply"] = [no_line]
    insights, log = _analyze()
    f = insights.findings
    assert [r.attempt for r in log.records if r.step == "outcome"] == [1]
    assert f is not None and (f.outcome.value, f.outcome.evidence) == ("unresolved", "no_line")
    assert f.outcome.quotes == []
    assert "outcome_unresolved" in f.needs_review and "outcome_unsupported" not in f.needs_review


def test_resolved_with_no_line_counts_as_missing_quote(fakes: Fakes) -> None:
    fakes.replies["OutcomeReply"] = [_reply("OutcomeReply", quotes=[], no_line_shows_this=True)] * 2
    insights, log = _analyze()
    assert [r.attempt for r in log.records if r.step == "outcome"] == [1, 2]
    assert insights.findings is not None and insights.findings.outcome.evidence == "unsupported"


def test_scorecard_not_found_needs_no_quote(fakes: Fakes) -> None:
    insights, log = _analyze()
    [record] = [r for r in log.records if r.step == "scorecard"]
    assert [c.ok for c in record.quote_checks] == [True, True]
    assert insights.findings is not None and insights.findings.scorecard[0].quotes == []


def test_scorecard_yes_without_a_quote_is_unsupported(fakes: Fakes) -> None:
    card = REPLIES["ScorecardReply"] | {"identity_checked": {"answer": "yes", "quotes": []}}
    fakes.replies["ScorecardReply"] = [json.dumps(card)] * 2
    insights, log = _analyze()
    assert [r.attempt for r in log.records if r.step == "scorecard"] == [1, 2]
    assert insights.findings is not None and insights.findings.scorecard[0].evidence == "unsupported"


def test_no_speech_makes_no_model_call(fakes: Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pipeline, "utterances", lambda pcm: [])
    insights, log = _analyze()
    assert fakes.chat_calls == [] and [r.step for r in log.records] == ["transcription", "tone"]
    f = insights.findings
    assert f is not None and f.outcome.evidence == "no_line" and insights.outcome == "abandoned"
    assert (f.reason.category, f.reason.evidence, insights.reason) == (None, "not_found", "unknown")
    assert {(s.answer, s.evidence) for s in f.scorecard} == {("not_applicable", "not_applicable")}
    assert insights.summary == "No speech was detected on this call."
    assert f.needs_review == ["outcome_abandoned"]


def test_long_model_text_is_redacted_and_cut_not_raised(fakes: Fakes) -> None:
    long = "card 4111 1111 1111 1111 " + "x " * 5000
    fakes.replies["SummaryReply"] = [json.dumps({"summary": long})]
    fakes.replies["ReasonReply"] = [_reply("ReasonReply", text=long, quotes=_q("t1", long) * 50)] * 2
    fakes.replies["NextStepsReply"] = [json.dumps({"next_steps": [{"text": long, "quotes": []}] * 50})] * 2
    insights, _ = _analyze()
    f = insights.findings
    assert f is not None and f.reason.evidence == "unsupported"
    assert len(f.reason.text) == MAX_NOTE and len(f.reason.quotes) == MAX_QUOTES
    assert len(f.reason.quotes[0].words) == MAX_WORDS and len(f.next_steps) == MAX_FINDINGS
    assert "4111" not in insights.model_dump_json() and "[CARD]" in (insights.summary or "")


@pytest.mark.parametrize(
    ("value", "evidence", "end", "trajectory", "mismatch", "expected"),
    [
        ("resolved", "quoted", 0.0, "flat", False, []),
        ("unresolved", "no_line", 0.0, "flat", False, ["outcome_unresolved"]),
        ("abandoned", "quoted", 0.0, "flat", False, ["outcome_abandoned"]),
        ("resolved", "unsupported", 0.0, "flat", False, ["outcome_unsupported"]),
        (None, "failed", 0.0, "flat", False, ["outcome_failed"]),
        ("resolved", "quoted", -0.25, "flat", False, []),
        ("resolved", "quoted", -0.3, "flat", False, ["caller_ends_negative"]),
        ("resolved", "quoted", 0.0, "worsened", False, ["sentiment_worsened"]),
        ("resolved", "quoted", 0.0, "flat", True, ["tone_words_disagree"]),
        (
            "unresolved", "unsupported", -0.9, "worsened", True,
            ["outcome_unresolved", "outcome_unsupported", "caller_ends_negative", "sentiment_worsened",
             "tone_words_disagree"],
        ),
    ],
)  # fmt: skip
def test_needs_review_reasons(
    value: str | None, evidence: str, end: float, trajectory: str, mismatch: bool, expected: list[str]
) -> None:
    findings = Findings(
        reason=ReasonFinding(evidence="quoted", quotes=[], category="billing", text="x"),
        outcome=OutcomeFinding(evidence=evidence, quotes=[], value=value),  # type: ignore[arg-type]
        next_steps=[], key_moments=[], scorecard=[], failed_steps=[], needs_review=[],
    )  # fmt: skip
    sentiment = CallerSentiment(start=0, end=end, overall=0, trajectory=trajectory)  # type: ignore[arg-type]
    mismatches = [ToneTextMismatch(t=1, text="fine", text_label="neutral", tone="angry")] if mismatch else []
    assert pipeline.needs_review(findings, sentiment, mismatches) == expected


def _trace(w: Worker, name: str = "trace.json") -> Trace:
    return Trace.model_validate_json(w.storage.get(f"{PREFIX}/{name}"))


def test_success_writes_trace_then_insights(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = _worker(tmp_path, Api())
    _seed(w)
    written: list[str] = []
    real_put = w.storage.put

    def put(key: str, data: bytes) -> None:
        written.append(key.rpartition("/")[2])
        real_put(key, data)

    monkeypatch.setattr(w.storage, "put", put)
    asyncio.run(w.process(UUID))
    results = [n for n in written if n not in ("quality.json", ".job")]
    assert results == ["trace.json", "insights.json"]
    assert _trace(w).result == "ready"
    mode = {n: w.storage.path(f"{PREFIX}/{n}").stat().st_mode for n in ("trace.json", "insights.json")}
    assert mode["trace.json"] == mode["insights.json"]


def test_failure_writes_trace_failed_and_keeps_earlier_results(tmp_path: Path, fakes: Fakes) -> None:
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    asyncio.run(w.process(UUID))
    first = {n: w.storage.get(f"{PREFIX}/{n}") for n in ("insights.json", "trace.json")}
    fakes.replies["SentimentReply"] = ["not json", "not json"]
    asyncio.run(w.process(UUID))
    assert {n: w.storage.get(f"{PREFIX}/{n}") for n in first} == first
    failed = _trace(w, "trace-failed.json")
    assert failed.result == "failed"
    assert [r.attempt for r in failed.records if r.step == "sentiment"] == [1, 2]
    assert api.requests[-1][2]["data"] == {"reason": "StepFailed"}


def test_trace_write_failure_does_not_hide_the_analysis_error(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    fakes.replies["SentimentReply"] = ["not json", "not json"]

    def put(key: str, data: bytes) -> None:
        raise PermissionError("secret words")

    monkeypatch.setattr(w.storage, "put", put)
    asyncio.run(w.process(UUID))
    assert [r[2]["data"] for r in api.requests] == [{"reason": "StepFailed"}]
    assert "trace not written: PermissionError" in caplog.text and "secret words" not in caplog.text


def test_trace_has_one_record_per_attempt(tmp_path: Path, fakes: Fakes) -> None:
    w = _worker(tmp_path, Api())
    _seed(w)
    fakes.replies["ReasonReply"] = ["not json"]
    asyncio.run(w.process(UUID))
    assert [(r.step, r.attempt) for r in _trace(w).records] == [
        ("transcription", 1), ("tone", 1), ("sentiment", 1), ("summary", 1), ("reason", 1), ("reason", 2),
        ("outcome", 1), ("next_steps", 1), ("key_moments", 1), ("scorecard", 1),
    ]  # fmt: skip


def test_failed_summary_and_outcome_still_publish(tmp_path: Path, fakes: Fakes) -> None:
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    fakes.replies["SummaryReply"] = ["not json", "not json"]
    fakes.replies["OutcomeReply"] = ["not json", "not json"]
    asyncio.run(w.process(UUID))
    body = api.requests[0][2]
    assert (body["summary_short"], body["outcome"], body["outcome_evidence"]) == ("", None, "failed")
    assert api.requests[1][2]["type"] == "insights_ready"


@pytest.mark.parametrize("earlier_run", [True, False])
def test_failed_insights_write_puts_the_earlier_trace_back(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch, earlier_run: bool
) -> None:
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    if earlier_run:
        asyncio.run(w.process(UUID))
    names = ("trace.json", "insights.json")
    before = {n: w.storage.get(f"{PREFIX}/{n}") for n in names if earlier_run}
    real_put = w.storage.put

    def put(key: str, data: bytes) -> None:
        if key.endswith("/insights.json"):
            raise OSError("disk full")
        real_put(key, data)

    monkeypatch.setattr(w.storage, "put", put)
    asyncio.run(w.process(UUID))
    after = {n: w.storage.get(f"{PREFIX}/{n}") for n in names if w.storage.path(f"{PREFIX}/{n}").exists()}
    assert after == before
    assert api.requests[-1][2]["data"] == {"reason": "OSError"}
    assert _trace(w, "trace-failed.json").result == "failed"


def test_trace_build_error_is_logged_without_its_message(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def build(self: TraceLog, result: str) -> Trace:
        raise ValueError("secret words")

    monkeypatch.setattr(TraceLog, "build", build)
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    asyncio.run(w.process(UUID))
    assert [r[2]["data"] for r in api.requests] == [{"reason": "TraceError"}]
    assert "trace not built: ValueError" in caplog.text and "secret words" not in caplog.text


def test_entrypoint_refuses_a_plain_http_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[object] = []
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("API_INTERNAL_URL", "http://api:8200")
    monkeypatch.setattr(logging, "setup", lambda service: None)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.append(app))
    with pytest.raises(ValueError, match="https"):
        __main__.main()
    with pytest.raises(ValueError, match="https"):
        app_module.api_client()
    assert started == []


@pytest.mark.parametrize(("status", "attempts"), [(422, 1), (403, 1), (503, app_module.ATTEMPTS)])
def test_only_server_errors_are_retried(tmp_path: Path, status: int, attempts: int) -> None:
    api = Api(fail=100, status=status)
    w = _worker(tmp_path, api)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(w._send("PUT", "/x", {}))
    assert 100 - api.fail == attempts


def test_nan_segment_time_skips_the_utterance_not_the_call(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        start = "NaN" if b"BAD" in req.content else "0"
        body = '{"segments": [{"start": ' + start + ', "end": 1, "text": "ok"}]}'
        return httpx.Response(200, content=body.encode())

    monkeypatch.undo()
    real = clients.transcribe
    Fakes(monkeypatch)
    monkeypatch.setattr(clients, "transcribe", real)
    monkeypatch.setattr(clients, "_http", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setenv("WHISPER_URL", "https://h/whisper")
    monkeypatch.setattr(audio, "wav_bytes", lambda pcm: b"BAD" if pcm[:2] == b"\x00\x00" else b"OK")
    monkeypatch.setattr(
        pipeline,
        "utterances",
        lambda pcm: [(3.0 * i, np.full(16000, i, np.int16).tobytes()) for i in range(20)],
    )
    out, log = _analyze()
    assert log.records[0].counts["failed"] == 2
    assert out.turns


def test_stuck_tone_model_costs_one_timeout_not_the_call(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    async def stuck(pcm: bytes) -> tuple[str, float]:
        calls.append(1)
        await asyncio.sleep(5)
        return "angry", 0.9

    monkeypatch.setattr(tone, "classify_async", stuck)
    monkeypatch.setattr(pipeline, "TONE_TIMEOUT_S", 0.05, raising=False)
    out, log = _analyze()
    assert len(calls) == 1 and {t.tone for t in out.turns} == {"unknown"}
    [record] = [r for r in log.records if r.step == "tone"]
    assert record.counts == {"clips": 4, "unknown": 5} and record.error == "TimeoutError"


@pytest.mark.parametrize("rate", [44100, 48000, 11025, 8000, 16000])
def test_resampling_in_chunks_gives_the_same_samples(monkeypatch: pytest.MonkeyPatch, rate: int) -> None:
    x = np.random.default_rng(1).integers(-30000, 30000, rate + 7).astype(np.int16)
    monkeypatch.setattr(audio, "CHUNK", 10**9, raising=False)
    whole = audio._to_16k(x, rate)
    monkeypatch.setattr(audio, "CHUNK", 997, raising=False)
    assert audio._to_16k(x, rate) == whole and len(whole) == len(x) * 16000 // rate * 2


@pytest.mark.parametrize("rate", [44100, 48000])
def test_resampling_memory_stays_near_the_output_size(rate: int) -> None:
    x = np.zeros(rate * 600, np.int16)
    tracemalloc.start()
    try:
        out = audio._to_16k(x, rate)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 2 * len(out) + 64 * 2**20


def test_job_does_not_walk_the_volume(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = _worker(tmp_path, Api())
    _seed(w)

    def walk(prefix: str) -> list[str]:
        raise AssertionError("walked")

    monkeypatch.setattr(w.storage, "list", walk)
    asyncio.run(w.process(UUID))
    assert w.storage.get(f"{PREFIX}/insights.json")


class Died(BaseException):
    """Stands in for the process dying: no handler in the worker sees it."""


def _die(monkeypatch: pytest.MonkeyPatch, w: Worker, at: str) -> None:
    """Runs one job that dies during the analysis, between the two result writes, or at the PUT."""
    with monkeypatch.context() as m:
        if at == "analysis":

            async def analyze(*a: object) -> None:
                raise Died

            m.setattr(pipeline, "analyze", analyze)
        elif at == "writing":
            real = w.storage.put

            def put(key: str, data: bytes) -> None:
                if key.endswith("/insights.json"):
                    raise Died
                real(key, data)

            m.setattr(w.storage, "put", put)
        else:

            async def send(*a: object) -> None:
                raise Died

            m.setattr(w, "_send", send)
        with pytest.raises(Died):
            asyncio.run(w.process(UUID))


def _restart(tmp_path: Path, api: Api) -> tuple[Worker, list[str]]:
    """A new worker on the same volume, run until idle; also returns the jobs it requeued."""
    w = _worker(tmp_path, api)
    queued: list[str] = []

    async def main() -> None:
        await w.requeue_unfinished()
        queued.extend(w.queue._queue)  # type: ignore[attr-defined]
        runner = asyncio.create_task(w.run())
        await asyncio.sleep(0.2)
        await asyncio.wait_for(w.queue.join(), 5)
        runner.cancel()

    asyncio.run(main())
    return w, queued


def _sent(api: Api) -> list[str]:
    return [body.get("type", method) for method, _, body in api.requests]


def test_a_call_that_keeps_killing_the_worker_is_given_up_on(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = _worker(tmp_path, Api())
    _seed(w)
    other = "11111111-1111-1111-1111-111111111111"
    w.storage.put(f"2026/12/03/{other}/metadata.json", metadata(other))
    _die(monkeypatch, w, "analysis")
    again = _worker(tmp_path, Api())
    asyncio.run(again.requeue_unfinished())
    assert list(again.queue._queue) == [other, UUID]  # type: ignore[attr-defined]
    _die(monkeypatch, w, "analysis")
    (tmp_path / "2026/12/03" / other / "metadata.json").unlink()
    api = Api()
    restarted, queued = _restart(tmp_path, api)
    assert queued == [] and _sent(api) == ["insights_failed"]
    assert api.requests[0][2]["data"] == {"reason": "RepeatedCrash"}
    asyncio.run(restarted.process(UUID))
    assert _sent(api)[-2:] == ["PUT", "insights_ready"]
    assert not restarted.storage.path(f"{PREFIX}/.job").exists()


def test_handled_failure_is_retried_at_each_start_and_leaves_no_marker(
    tmp_path: Path, fakes: Fakes
) -> None:
    w = _worker(tmp_path, Api())
    _seed(w)
    for _ in range(3):
        fakes.replies["SentimentReply"] = ["not json", "not json"]
        asyncio.run(w.process(UUID))
    assert not w.storage.path(f"{PREFIX}/.job").exists()
    assert _restart(tmp_path, Api())[1] == [UUID]


def test_stopping_the_worker_mid_job_is_not_a_crash(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = _worker(tmp_path, Api())
    _seed(w)
    asyncio.run(w.process(UUID))

    async def slow(*a: object) -> None:
        await asyncio.sleep(10)

    async def stop() -> None:
        job = asyncio.create_task(w.process(UUID))
        await asyncio.sleep(0.1)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job

    with monkeypatch.context() as m:
        m.setattr(pipeline, "analyze", slow)
        for _ in range(3):
            asyncio.run(stop())
    assert _restart(tmp_path, Api())[1] == [UUID]


def test_rerun_that_dies_between_the_result_writes_runs_again(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = _worker(tmp_path, Api())
    _seed(w)
    asyncio.run(w.process(UUID))
    _die(monkeypatch, w, "writing")
    api = Api()
    restarted, queued = _restart(tmp_path, api)
    assert queued == [UUID] and _sent(api) == ["PUT", "insights_ready"]
    assert not restarted.storage.path(f"{PREFIX}/.job").exists()


def test_calls_analysed_before_markers_are_left_alone(tmp_path: Path) -> None:
    w = _worker(tmp_path, Api())
    _seed(w)
    w.storage.put(f"{PREFIX}/insights.json", b"{}")
    api = Api()
    assert _restart(tmp_path, api)[1] == [] and api.requests == []


@pytest.mark.parametrize("at", ["publishing", "api down"])
def test_unpublished_result_is_sent_again_without_analysing(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch, at: str
) -> None:
    w = _worker(tmp_path, Api(fail=100))
    _seed(w)
    if at == "publishing":
        _die(monkeypatch, w, at)
    else:
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(w.process(UUID))
    prompts = len(fakes.prompts)
    api = Api()
    restarted, queued = _restart(tmp_path, api)
    assert queued == [] and len(fakes.prompts) == prompts
    assert _sent(api) == ["PUT", "insights_ready"] and api.requests[0][2]["storage_prefix"] == PREFIX
    assert not restarted.storage.path(f"{PREFIX}/.job").exists()


def test_unpublished_result_is_sent_again_while_running(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_module, "REPUBLISH_S", 0.05, raising=False)
    api = Api(fail=app_module.ATTEMPTS + 2)
    w = _worker(tmp_path, api)
    _seed(w)

    async def main() -> None:
        done = asyncio.Event()

        def reply(req: httpx.Request) -> httpx.Response:
            response = api(req)
            if len(api.requests) == 2:
                done.set()
            return response

        w.client = lambda: httpx.AsyncClient(transport=httpx.MockTransport(reply), base_url="https://api")
        runner = asyncio.create_task(w.run())
        w.submit(UUID)
        await asyncio.wait_for(done.wait(), 5)
        runner.cancel()

    asyncio.run(main())
    assert _sent(api) == ["PUT", "insights_ready"]


def test_failed_rerun_keeps_the_unpublished_result(tmp_path: Path, fakes: Fakes) -> None:
    w = _worker(tmp_path, Api(fail=100))
    _seed(w)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(w.process(UUID))
    w.client = _worker(tmp_path, Api()).client
    fakes.replies["SentimentReply"] = ["not json", "not json"]
    asyncio.run(w.process(UUID))
    api = Api()
    assert _restart(tmp_path, api)[1] == [] and _sent(api) == ["PUT", "insights_ready"]


def test_rejected_result_is_not_resent_until_restart(
    tmp_path: Path, fakes: Fakes
) -> None:
    api = Api(fail=100, status=422)
    w = _worker(tmp_path, api)
    _seed(w)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(w.process(UUID))
    assert api.fail == 99 and not w._pending
    assert w.storage.path(f"{PREFIX}/.job").exists()


JUDGE = "gpt-oss:20b"


def _insights(w: Worker) -> dict[str, Any]:
    return json.loads(w.storage.get(f"{PREFIX}/insights.json"))  # type: ignore[no-any-return]


def _judge_sees_the_published_analysis(fakes: Fakes, w: Worker, api: Api) -> list[bool]:
    """From inside the judge request: the analysis is already stored with judge pending, and published."""
    seen: list[bool] = []

    async def check() -> None:
        pending = _insights(w).get("judge") == {"model": JUDGE, "status": "pending", "verdicts": []}
        seen.append(pending and _sent(api)[-2:] == ["PUT", "insights_ready"])

    fakes.on_judge = check
    return seen


@pytest.mark.parametrize("value", [None, "", "  "])
def test_judge_off_publishes_once(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is not None:
        monkeypatch.setenv("JUDGE_MODEL", value)
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    asyncio.run(w.process(UUID))
    assert _sent(api) == ["PUT", "insights_ready"]
    assert "JudgeReply" not in fakes.chat_calls and "judge" not in _insights(w)
    assert all(r.step != "judge" for r in _trace(w).records)


def test_judge_on_publishes_analysis_before_judging(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    seen = _judge_sees_the_published_analysis(fakes, w, api)
    for _ in range(2):
        asyncio.run(w.process(UUID))
    assert seen == [True, True]
    assert _sent(api) == ["PUT", "insights_ready", "PUT", "insights_ready"] * 2
    first, second = api.requests[0][2], api.requests[2][2]
    assert first["needs_review"] == ["tone_words_disagree"]
    assert second["needs_review"] == ["tone_words_disagree", "judge_disagrees"]
    assert {k: v for k, v in first.items() if k != "needs_review"} == {
        k: v for k, v in second.items() if k != "needs_review"
    }
    judged = _insights(w)["judge"]
    assert judged == {
        "model": JUDGE, "status": "ok",
        "verdicts": [{"target": "outcome", "verdict": "disagree", "why": "not refunded"}],
    }  # fmt: skip
    assert fakes.models[-1] == (JUDGE, 0) and fakes.models[0] == (None, None)
    records = _trace(w).records
    assert (records[-1].step, records[-1].model) == ("judge", JUDGE)
    assert sum(r.step == "judge" for r in records) == 1
    assert not w.storage.path(f"{PREFIX}/.job").exists()


def test_judge_failure_keeps_call_ready(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    fakes.replies["JudgeReply"] = ["not json", "not json"]
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    asyncio.run(w.process(UUID))
    assert _sent(api) == ["PUT", "insights_ready", "PUT", "insights_ready"]
    assert api.requests[2][2] == api.requests[0][2]
    assert _insights(w)["judge"] == {"model": JUDGE, "status": "failed", "verdicts": []}
    assert not w.storage.path(f"{PREFIX}/.job").exists()


@pytest.mark.parametrize("how", ["stop", "crash"])
def test_cancel_during_judge_ends_as_failed_at_the_next_start(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)

    async def judging() -> None:
        if how == "crash":
            raise Died
        await asyncio.sleep(10)

    fakes.on_judge = judging

    async def stop() -> None:
        job = asyncio.create_task(w.process(UUID))
        await asyncio.sleep(0.3)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job

    for _ in range(3):
        if how == "crash":
            with pytest.raises(Died):
                asyncio.run(w.process(UUID))
        else:
            asyncio.run(stop())
        assert _insights(w)["judge"] == {"model": JUDGE, "status": "pending", "verdicts": []}
    assert "insights_failed" not in _sent(api)
    prompts = len(fakes.prompts)
    later = Api()
    assert _restart(tmp_path, later)[1] == [] and len(fakes.prompts) == prompts
    assert _sent(later) == ["PUT", "insights_ready"] and later.requests[0][2] == api.requests[0][2]
    assert _insights(w)["judge"] == {"model": JUDGE, "status": "failed", "verdicts": []}
    assert not w.storage.path(f"{PREFIX}/.job").exists()


def test_failed_rewrite_after_judging_sends_the_first_analysis_as_judge_failed(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    real = w.storage.put

    async def disk_full() -> None:
        def put(key: str, data: bytes) -> None:
            if key.endswith("/insights.json"):
                raise OSError("disk full")
            real(key, data)

        monkeypatch.setattr(w.storage, "put", put)

    fakes.on_judge = disk_full
    asyncio.run(w.process(UUID))
    assert "JudgeReply" in fakes.chat_calls and _sent(api) == ["PUT", "insights_ready"]
    assert _insights(w)["judge"] == {"model": JUDGE, "status": "pending", "verdicts": []}
    assert all(r.step != "judge" for r in _trace(w).records)
    assert w._pending == {UUID: PREFIX}
    later = Api()
    _restart(tmp_path, later)
    assert _sent(later) == ["PUT", "insights_ready"] and later.requests[0][2] == api.requests[0][2]
    assert _insights(w)["judge"] == {"model": JUDGE, "status": "failed", "verdicts": []}
    assert not w.storage.path(f"{PREFIX}/.job").exists()


def test_failed_republish_after_judging_is_sent_again(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)

    async def api_down() -> None:
        api.fail = 100

    fakes.on_judge = api_down
    asyncio.run(w.process(UUID))
    assert _sent(api) == ["PUT", "insights_ready"] and w._pending == {UUID: PREFIX}
    prompts = len(fakes.prompts)
    later = Api()
    _restart(tmp_path, later)
    assert _sent(later) == ["PUT", "insights_ready"] and len(fakes.prompts) == prompts
    assert "judge_disagrees" in later.requests[0][2]["needs_review"]


def test_death_between_the_first_publish_and_judging_is_sent_as_judge_failed(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)

    def info(msg: str, *a: object, **k: object) -> None:
        if msg.startswith("insights ready"):
            raise Died

    with monkeypatch.context() as m:
        m.setattr(app_module.log, "info", info)
        with pytest.raises(Died):
            asyncio.run(w.process(UUID))
    assert _sent(api) == ["PUT", "insights_ready"] and "JudgeReply" not in fakes.chat_calls
    later = Api()
    assert _restart(tmp_path, later)[1] == []
    assert _sent(later) == ["PUT", "insights_ready"] and "JudgeReply" not in fakes.chat_calls
    assert _insights(w)["judge"] == {"model": JUDGE, "status": "failed", "verdicts": []}


def test_unpublished_first_result_is_not_judged_and_is_sent_as_judge_failed(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    w = _worker(tmp_path, Api(fail=100, status=400))
    _seed(w)
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(w.process(UUID))
    assert "JudgeReply" not in fakes.chat_calls
    assert _insights(w)["judge"] == {"model": JUDGE, "status": "pending", "verdicts": []}
    later = Api()
    assert _restart(tmp_path, later)[1] == []
    assert _sent(later) == ["PUT", "insights_ready"] and "JudgeReply" not in fakes.chat_calls
    assert "judge_disagrees" not in later.requests[0][2]["needs_review"]
    assert _insights(w)["judge"] == {"model": JUDGE, "status": "failed", "verdicts": []}


@pytest.mark.parametrize("dies", ["before", "after"])
def test_death_around_the_judged_rewrite_is_sent_at_the_next_start(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch, dies: str
) -> None:
    monkeypatch.setenv("JUDGE_MODEL", JUDGE)
    w = _worker(tmp_path, Api())
    _seed(w)
    real = w.storage.put
    writes: list[str] = []

    def put(key: str, data: bytes) -> None:
        if key.endswith("/insights.json"):
            writes.append(key)
            if len(writes) == 2 and dies == "before":
                raise Died
        real(key, data)
        if len(writes) == 2 and dies == "after":
            raise Died

    with monkeypatch.context() as m:
        m.setattr(w.storage, "put", put)
        with pytest.raises(Died):
            asyncio.run(w.process(UUID))
    prompts = len(fakes.prompts)
    later = Api()
    assert _restart(tmp_path, later)[1] == [] and len(fakes.prompts) == prompts
    assert _sent(later) == ["PUT", "insights_ready"]
    judged = "judge_disagrees" in later.requests[0][2]["needs_review"]
    assert judged == (dies == "after")
    assert _insights(w)["judge"]["status"] == ("ok" if dies == "after" else "failed")


def test_cloud_models_are_refused(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake = clients.chat

    async def chat(messages: list[dict[str, str]], schema: type[BaseModel], **k: Any) -> clients.ChatReply:
        return await (REAL_CHAT if k.get("model") or "cloud" in os.environ["OLLAMA_MODEL"] else fake)(
            messages, schema, **k
        )

    monkeypatch.setattr(clients, "chat", chat)
    monkeypatch.setattr(clients, "_http", lambda: pytest.fail("no request may be sent"))
    monkeypatch.setenv("JUDGE_MODEL", "gpt-oss:120b-cloud")
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    asyncio.run(w.process(UUID))
    assert _sent(api) == ["PUT", "insights_ready", "PUT", "insights_ready"]
    assert api.requests[2][2] == api.requests[0][2]
    assert _insights(w)["judge"]["status"] == "failed"
    caplog.set_level("WARNING")
    monkeypatch.setenv("OLLAMA_MODEL", "llama3.1:8b-cloud")
    asyncio.run(w.process(UUID))
    assert _sent(api)[-1] == "insights_failed" and api.requests[-1][2]["data"] == {"reason": "StepFailed"}
    assert "CloudModelError" in caplog.text and "charged" not in caplog.text
