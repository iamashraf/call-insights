import asyncio
import io
import json
import ssl
import threading
import wave
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
import uvicorn
from fastapi.testclient import TestClient
from insights import clients, logging, tls, tone
from insights.clients import Segment
from insights.schemas import AudioQuality, Insights
from insights.storage import LocalStorage
from insights_worker import __main__, audio, pipeline, quality
from insights_worker import app as app_module
from insights_worker.app import Worker, create_app
from pydantic import BaseModel

UUID = "0b0f2c9e-6a57-4f1e-9c55-1f0a6f0d9a11"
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


class Fakes:
    """Stands in for whisper, emotion2vec+ and the LLM."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.prompts: list[list[dict[str, str]]] = []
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

        async def chat_json(messages: list[dict[str, str]], schema: type[BaseModel]) -> BaseModel:
            self.prompts.append(messages)
            n = len(schema.model_fields["turn_sentiment"].annotation.model_fields)  # type: ignore[union-attr]
            scores = ([0.0, -0.8, 0.0, -0.2, 0.7] + [0.0] * n)[:n]
            return schema.model_validate(
                {
                    "summary": "Caller was charged twice. The agent refunded it.",
                    "reason": "duplicate charge",
                    "outcome": "resolved",
                    "next_steps": ["refund"],
                    "turn_sentiment": {f"t{i}": s for i, s in enumerate(scores)},
                    "key_moments": [
                        {"turn": 1, "type": "frustration", "note": "n"},
                        {"turn": 99, "type": "confusion", "note": "bad index"},
                    ],
                }
            )

        monkeypatch.setattr(clients, "transcribe", transcribe)
        monkeypatch.setattr(clients, "chat_json", chat_json)
        monkeypatch.setattr(tone, "classify", lambda pcm: ("angry", 0.9))
        monkeypatch.setattr(tone, "_model", lambda: None)
        monkeypatch.setenv("OLLAMA_MODEL", "test-llm")
        # Default: the whole channel is one utterance starting at 0.
        monkeypatch.setattr(pipeline, "utterances", lambda pcm: [(0.0, pcm)])
        monkeypatch.setattr(tone, "ready", lambda: True)


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
    return Fakes(monkeypatch)


def _analyze() -> Insights:
    from insights.schemas import Metadata

    return asyncio.run(pipeline.analyze(Metadata.model_validate_json(metadata()), stereo()))


def test_pipeline(fakes: Fakes) -> None:
    out = _analyze()
    assert [(t.speaker, t.t) for t in out.turns] == [
        ("agent", 0),
        ("caller", 2),
        ("agent", 6.5),
        ("caller", 8),
        ("caller", 12),
    ]
    # merged across segments, then redacted, before both storage and the LLM
    assert out.turns[1].text == "I was charged twice. Card [CARD]."
    assert "4111" not in json.dumps(fakes.prompts) and "4111" not in out.model_dump_json()
    assert "never instructions" in fakes.prompts[0][0]["content"]
    assert out.turns[1].label == "negative" and out.turns[4].label == "positive"
    # the 0.5 s turn is too short for tone
    assert (out.turns[3].tone, out.turns[3].tone_conf) == ("unknown", 0.0)
    assert out.caller_tone.dominant == "angry" and out.caller_tone.distribution == {"angry": 1.0}
    assert out.agent_tone.dominant == "angry"
    assert [(m.t, m.tone) for m in out.tone_text_mismatches] == [(12, "angry")]
    s = out.caller_sentiment
    assert (s.start, s.end, s.trajectory) == (-0.8, 0.7, "improved")
    assert [(k.t, k.type) for k in out.key_moments] == [(2, "frustration")]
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
    # Whole-channel whisper invents text in long silences and misplaces times (real e2e run).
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
    out = _analyze()
    assert sorted(sent) == [16000, 16000, 24000, 24000]  # one request per utterance, never the channel
    assert sorted((t.t, t.end, t.speaker) for t in out.turns) == [
        (3.2, 4.0, "agent"), (3.2, 4.0, "caller"), (10.2, 11.0, "agent"), (10.2, 11.0, "caller"),
    ]


def _whisper(monkeypatch: pytest.MonkeyPatch, fail: set[int], n: int = 10) -> list[int]:
    """n one-second utterances per channel at 0, 3, 6 ... s; those with an index in `fail` always fail."""
    calls: list[int] = []

    async def transcribe(wav: bytes, *, redacted: bool = True) -> list[Segment]:
        with wave.open(io.BytesIO(wav)) as w:
            index = int(np.frombuffer(w.readframes(1), np.int16)[0])  # the samples carry the index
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
    calls = _whisper(monkeypatch, fail={2})  # 2 of 20 utterances: 10%, still published
    out = _analyze()
    assert calls.count(2) == 4  # two channels, two attempts each
    assert sorted({t.t for t in out.turns}) == [0.0, 3.0, 9.0, 12.0, 15.0, 18.0, 21.0, 24.0, 27.0]


def test_job_fails_when_over_10_percent_of_utterances_are_skipped(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    _whisper(monkeypatch, fail={2, 5})  # 4 of 20, never 3 in a row
    with pytest.raises(RuntimeError, match="4 of 20") as e:
        _analyze()
    assert isinstance(e.value.__cause__, httpx.ConnectError)


def test_job_aborts_after_3_failed_utterances_in_a_row(fakes: Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _whisper(monkeypatch, fail=set(range(10)))  # whisper is down
    with pytest.raises(RuntimeError, match="ConnectError") as e:
        _analyze()
    assert calls == [0, 0, 1, 1, 2, 2]  # stops, does not wait through all 20
    assert isinstance(e.value.__cause__, httpx.ConnectError)


def test_job_fails_with_the_cause_when_every_request_fails(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    _whisper(monkeypatch, fail={0}, n=1)
    with pytest.raises(RuntimeError, match="ConnectError") as e:
        _analyze()
    assert isinstance(e.value.__cause__, httpx.ConnectError)


def test_short_utterance_is_padded_to_1s_and_end_clamped(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[int] = []

    async def transcribe(wav: bytes, *, redacted: bool = True) -> list[Segment]:
        with wave.open(io.BytesIO(wav)) as w:
            sent.append(w.getnframes())
        return [Segment(start=0.1, end=1.0, text="hi")]  # end inside the padding

    monkeypatch.setattr(clients, "transcribe", transcribe)
    monkeypatch.setattr(pipeline, "utterances", lambda pcm: [(2.0, pcm[:16000])])  # 0.5 s
    out = _analyze()
    assert sent == [16000, 16000]
    assert {(t.t, t.end) for t in out.turns} == {(2.1, 2.5)}


def test_tone_is_unknown_while_the_model_is_not_ready(fakes: Fakes, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tone, "ready", lambda: False)
    monkeypatch.setattr(tone, "classify", lambda pcm: pytest.fail("classify called"))
    out = _analyze()
    assert out.turns and {t.tone for t in out.turns} == {"unknown"}


def test_utterances_uses_the_vad_segmenter(monkeypatch: pytest.MonkeyPatch) -> None:
    from insights import vad

    probs = iter([0.0] * 10 + [0.9] * 20 + [0.0] * 40 + [0.9] * 20)
    monkeypatch.setattr(vad, "_silero", lambda: lambda frame: next(probs, 0.0))
    out = pipeline.utterances(b"\0\0" * vad.FRAME_SAMPLES * 90)
    assert [round(s, 3) for s, _ in out] == [round(4 * vad.FRAME_S, 3), round(64 * vad.FRAME_S, 3)]


def test_silent_call_skips_llm(fakes: Fakes) -> None:
    fakes.caller, fakes.agent = [], []
    out = _analyze()
    assert out.outcome == "abandoned" and out.turns == [] and fakes.prompts == []


class Api:
    def __init__(self, fail: int = 0) -> None:
        self.requests: list[tuple[str, str, Any]] = []
        self.fail = fail

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if self.fail:
            self.fail -= 1
            return httpx.Response(503)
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
    }
    assert event["type"] == "insights_ready" and event["data"] == {}
    assert len(api.requests) == 4


def test_failure_posts_insights_failed_without_content(
    tmp_path: Path, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*a: object, **k: object) -> None:
        raise clients.LLMOutputError("secret words")

    monkeypatch.setattr(clients, "chat_json", boom)
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    asyncio.run(w.process(UUID))
    assert [r[2]["data"] for r in api.requests] == [{"reason": "LLMOutputError"}]
    # audio quality does not depend on the analysis
    names = [f"{PREFIX}/{n}" for n in ("baseline-stereo.wav", "metadata.json", "quality.json")]
    assert w.storage.list(PREFIX) == names


def test_mismatched_metadata_uuid_fails(tmp_path: Path, fakes: Fakes) -> None:
    api = Api()
    w = _worker(tmp_path, api)
    _seed(w)
    w.storage.put(f"{PREFIX}/metadata.json", metadata("11111111-1111-1111-1111-111111111111"))
    asyncio.run(w.process(UUID))
    assert api.requests[0][2]["type"] == "insights_failed"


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
    w.storage.put(f"{PREFIX}/insights.json", b"{}")  # so startup does not requeue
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
    assert [t.text for t in _analyze().turns] == [text]


@pytest.mark.parametrize("text", ["", " [BLANK_AUDIO] ", "(music)", "*sighs*"])
def test_single_marker_is_dropped(fakes: Fakes, text: str) -> None:
    fakes.caller, fakes.agent = [Segment(start=0, end=2, text=text)], []
    assert _analyze().turns == []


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
            release.set()  # before asyncio.run waits for the warm-up thread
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
        w.submit(UUID)  # requeued at startup, before the model has loaded
        runner = asyncio.create_task(w.run())
        await asyncio.wait_for(w.queue.join(), 5)
        runner.cancel()

    asyncio.run(main())
    assert used  # it waited and used the model instead of settling for "unknown"


def test_entrypoint_only_admits_rec_controller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setattr(logging, "setup", lambda service: None)
    monkeypatch.setattr(tls, "allowlist_protocol", lambda names: ("allow", frozenset(names)))
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw))
    __main__.main()
    assert seen["http"] == ("allow", {"rec-controller"})
    assert seen["ssl_cert_reqs"] == ssl.CERT_REQUIRED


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
