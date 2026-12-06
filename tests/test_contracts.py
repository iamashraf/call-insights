"""Cross-package contract tests: each producer's real code against the real consumers, in one process.

Fakes: FreeSWITCH (ESL events and commands), whisper and Ollama (HTTP), the tone and VAD models.
mTLS is replaced by an ASGI shim that sets the client name; each package tests its own TLS.
"""

import asyncio
import json
import struct
import uuid
import wave
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, get_args
from urllib.parse import urlsplit

import httpx
import pytest
import yaml
from api import models as api_models
from api.app import Deps, create_apps
from api.scenario_client import runner
from fastapi.testclient import TestClient
from insights import clients, schemas, tone, vad
from insights.analysis import SCORECARD
from insights.redact import redact
from insights.schemas import (
    AudioQuality,
    Event,
    Insights,
    LegRtp,
    Metadata,
    RtpStatName,
    TapStats,
    Trace,
)
from insights.storage import LocalStorage, call_prefix
from insights.vad import Segmenter
from insights_worker.app import Worker, create_app
from rec_controller.__main__ import posters
from rec_controller.controller import RTP_STATS, Controller
from scenario_runner import app as scenario_app
from scenario_runner import library
from scenario_runner import runner as scenario_calls
from starlette.types import ASGIApp, Receive, Scope, Send
from tap_receiver.events import EventPoster
from tap_receiver.live import LiveAnalyzer
from tap_receiver.protocol import Start, Stop, parse_frame, parse_text
from tap_receiver.session import CallSession

ROOT = Path(__file__).parents[1]
SCENARIOS = ROOT / "scenarios"
FREESWITCH_XML = ROOT / "freeswitch/conf/freeswitch.xml"
AUDIO_TAP_CONF = ROOT / "freeswitch/conf/autoload_configs/audio_tap.conf.xml"
ORIGIN = "https://localhost:8443"
UUID = "6f1c2b3a-1111-4222-8333-944455556666"
# Answered just before midnight UTC, tapped just after: every service must pick the same call folder.
ANSWERED = datetime(2026, 12, 2, 23, 59, 59, 900000, tzinfo=UTC)
TAPPED = "2026-12-03T00:00:00.100Z"
PREFIX = f"2026/12/02/{UUID}"
CARD = "4111 1111 1111 1111"


class Stack:
    """The api and the worker over one data directory, plus a record of every internal request."""

    def __init__(self, tmp: Path) -> None:
        self.storage = LocalStorage(tmp / "calls")
        self.storage.root.mkdir()
        self.recordings = tmp / "recordings"
        self.recordings.mkdir()
        self.requests: list[tuple[str, str, str, bytes, int]] = []  # sender, method, path, body, status

        async def run_scenario(scenario_id: str) -> str:
            raise NotImplementedError

        self.public, self.internal = create_apps(
            Deps(
                storage=self.storage,
                call_prefix=call_prefix,
                parse_insights=lambda raw: Insights.model_validate_json(raw).model_dump(mode="json"),
                parse_rtp=lambda raw: LegRtp.model_validate_json(raw).model_dump(mode="json"),
                parse_quality=lambda raw: AudioQuality.model_validate_json(raw).model_dump(mode="json"),
                scorecard_labels={i.id: i.label for i in SCORECARD},
                parse_trace=lambda raw: Trace.model_validate_json(raw).model_dump(mode="json"),
                redact=redact,
                run_scenario=run_scenario,
                scenarios_dir=SCENARIOS,
                db_url=f"sqlite:///{self.storage.root / 'api.sqlite3'}",
                ui_password="pw",
                session_key=b"k" * 32,
                allowed_origins=frozenset({ORIGIN}),
            )
        )
        self.worker = Worker(self.storage, partial(self.client, "insights-worker"), retry_delay=0)

    def api_transport(self, sender: str) -> httpx.AsyncBaseTransport:
        async def as_peer(scope: Scope, receive: Receive, send: Send) -> None:
            await self.internal({**scope, "client_name": sender}, receive, send)

        return _Recording(as_peer, sender, self.requests)

    def client(self, sender: str, **kw: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url="https://api:8200", transport=self.api_transport(sender), **kw)

    def controller(self, send: Callable[[str], Awaitable[None]]) -> tuple[Controller, httpx.AsyncClient]:
        client = httpx.AsyncClient(
            mounts={
                "https://api:8200": self.api_transport("rec-controller"),
                "https://insights-worker:8100": httpx.ASGITransport(create_app(self.worker)),
            }
        )
        post_event, post_job = posters(client, "https://api:8200", "https://insights-worker:8100/jobs")
        controller = Controller(
            self.storage,
            call_prefix,
            post_event,
            post_job,
            send,
            self.recordings,
            "wss://tap-receiver:9300/tap",
            tap_wait=0.1,
            baseline_wait=0.1,
            retry_delay=0,
        )
        return controller, client

    def events(self) -> list[Event]:
        """Every posted event, checked against the shared schema as well as accepted by the api."""
        return [Event.model_validate_json(r[3]) for r in self.requests if r[2] == "/internal/events"]

    def get(self, path: str) -> Any:
        with TestClient(self.public, base_url=ORIGIN) as browser:
            browser.post("/api/auth/login", json={"password": "pw"}, headers={"Origin": ORIGIN})
            response = browser.get(path)
            assert response.status_code == 200, response.text
            return response.json()

    def detail(self, call_uuid: str = UUID) -> tuple[dict[str, Any], int]:
        with TestClient(self.public, base_url=ORIGIN) as browser:
            browser.post("/api/auth/login", json={"password": "pw"}, headers={"Origin": ORIGIN})
            detail = browser.get(f"/api/calls/{call_uuid}")
            assert detail.status_code == 200, detail.text
            return detail.json(), browser.get(f"/api/calls/{call_uuid}/audio").status_code


class _Recording(httpx.ASGITransport):
    def __init__(self, app: ASGIApp, sender: str, log: list[tuple[str, str, str, bytes, int]]) -> None:
        super().__init__(app)
        self.sender, self.log = sender, log

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await super().handle_async_request(request)
        body = await request.aread()
        self.log.append((self.sender, request.method, request.url.path, body, response.status_code))
        return response


# One reply per worker step. Turn t0 holds what the fake whisper heard.
_HEARD = [{"turn": "t0", "words": "I was charged twice"}]
_NOT_FOUND: dict[str, Any] = {"answer": "not_found", "quotes": []}
STEP_REPLIES: dict[str, dict[str, Any]] = {
    "SummaryReply": {"summary": "Caller was charged twice. The agent refunded it."},
    "ReasonReply": {"category": "billing", "text": "duplicate charge", "quotes": _HEARD},
    "OutcomeReply": {"outcome": "resolved", "quotes": _HEARD, "no_line_shows_this": False},
    "NextStepsReply": {"next_steps": [{"text": "refund", "quotes": _HEARD}]},
    "KeyMomentsReply": {"key_moments": [{"type": "frustration", "note": "twice", "quote": _HEARD[0]}]},
    "ScorecardReply": {item.id: _NOT_FOUND for item in SCORECARD},
}


def fake_models(monkeypatch: pytest.MonkeyPatch, *, whisper_status: int = 200, broken: str = "") -> None:
    """`broken` names a worker step schema that gets an unusable reply."""
    # whisper and Ollama answer over HTTP, so the real client code parses real-shaped replies.

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/whisper/inference":
            text = f"I was charged twice, my card is {CARD}"
            return httpx.Response(whisper_status, json={"segments": [{"start": 0, "end": 1.5, "text": text}]})
        assert request.url.path == "/ollama/api/chat"
        body = json.loads(request.content)
        schema = body["format"]
        # The live path shares two schema titles; only the worker sends the transcript under this heading.
        worker = body["messages"][1]["content"].startswith("Transcript (JSON data):")
        reply: dict[str, Any]
        if worker and schema["title"] == broken:
            reply = {}
        elif worker and schema["title"] == "SentimentReply":
            turns = schema["$defs"]["TurnSentiment"]["properties"]
            reply = {"turn_sentiment": {turn: -0.5 for turn in turns}}
        elif worker:
            reply = STEP_REPLIES[schema["title"]]
        elif "sentiment" in schema["properties"]:
            reply = {"sentiment": -0.5, "label": "negative"}
        else:
            reply = {"summary": "A double charge."}
        return httpx.Response(200, json={"message": {"content": json.dumps(reply)}})

    class Emotion:
        def generate(self, audio: object, **kw: object) -> list[dict[str, Any]]:
            return [{"labels": ["生气/angry", "中立/neutral"], "scores": [0.9, 0.1]}]

    monkeypatch.setattr(clients, "_http", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    monkeypatch.setattr(tone, "_model", Emotion)
    monkeypatch.setattr(vad, "_silero", lambda: lambda frame: 0.9 if any(frame) else 0.0)  # worker VAD
    monkeypatch.setenv("OLLAMA_MODEL", "test-llm")
    monkeypatch.delenv("PII_REDACTION", raising=False)


def esl_event(name: str, caller: str = "1001", **extra: str) -> dict[str, str]:
    micros = int(ANSWERED.timestamp() * 1_000_000)
    return {
        "Event-Name": name,
        "Unique-ID": UUID,
        "Call-Direction": "inbound",
        "variable_call_source": "scenario:billing-dispute",
        "variable_record_path": f"/recordings/{UUID}.wav",
        "variable_sip_call_id": "a84b@host",
        "Caller-Caller-ID-Number": caller,
        "Caller-Destination-Number": "5000",
        "Caller-Channel-Answered-Time": str(micros),
        "Caller-Channel-Hangup-Time": "0" if name == "CHANNEL_ANSWER" else str(micros + 20_000_000),
        **extra,
    }


def recording(path: Path, seconds: int = 4) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(struct.pack("<hh", 1000, -1000) * 8000 * seconds)


async def tap(stack: Stack, command: str) -> None:
    """What the module and tap-receiver do with rec-controller's audio_tap command."""
    options = json.loads(command.split(" ", 5)[5])
    start = parse_text(
        json.dumps(
            {
                "type": "start",
                "version": 1,
                "tap": "default",
                "call_uuid": UUID,
                "sip_call_id": "a84b@host",
                "caller": "1001",
                "callee": "5000",
                "started_at": TAPPED,
                "format": {
                    "encoding": "L16",
                    "rate": 16000,
                    "channels": 2,
                    "layout": ["caller", "agent"],
                    "frame_ms": 20,
                },
                "resumed": False,
                "last_seq": None,
                "metadata": options["metadata"],
            }
        )
    )
    assert isinstance(start, Start)
    async with stack.client("tap-receiver") as api:
        analyzer = LiveAnalyzer(
            partial(Segmenter, lambda frame: 0.9 if any(frame) else 0.0),
            clients.transcribe,
            tone.classify_async,
            clients.chat_json,
            redact,
            EventPoster(api),
        )
        live = analyzer.start(UUID)
        assert live
        session = CallSession(stack.storage, call_prefix(start.call_uuid, start.call_started_at))
        for seq in range(4 * 70):  # four turns (enough for a live summary): 0.5 s speech, 0.9 s silence
            level = 1000 if seq % 70 < 25 else 0
            agent = seq // 70 % 2
            samples = struct.pack("<hh", 0 if agent else level, level if agent else 0) * 320
            frame = parse_frame(struct.pack(">BBHIQ", 1, 0, 0, seq, seq * 20) + samples)
            offset = session.write(frame)
            assert offset is not None
            live.feed(offset, frame.pcm)
        live.close()
        await live.wait()
        session.finalize(complete=True)


async def run_call(
    stack: Stack, *, caller: str = "1001", with_tap: bool = True, legs: tuple[dict[str, str], ...] = ()
) -> None:
    """One call: rec-controller, then the tap, then the worker job, all reporting to the api."""
    commands: list[str] = []

    async def send(command: str) -> None:
        commands.append(command)

    controller, client = stack.controller(send)
    worker = asyncio.create_task(stack.worker.run())
    try:
        async with asyncio.timeout(20), client:
            await controller.handle(esl_event("CHANNEL_ANSWER", caller))
            await controller.drain()
            if with_tap:
                await tap(stack, commands[0])
            recording(stack.recordings / f"{UUID}.wav")
            path = f"/recordings/{UUID}.wav"
            await controller.handle(esl_event("RECORD_STOP", caller, **{"Record-File-Path": path}))
            await controller.handle(esl_event("CHANNEL_HANGUP_COMPLETE", caller, **(legs[0] if legs else {})))
            for leg in legs[1:]:
                await controller.handle(leg)
            await controller.drain()
            await stack.worker.queue.join()
    finally:
        worker.cancel()


def test_call_flows_from_rec_controller_through_worker_to_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_models(monkeypatch)
    stack = Stack(tmp_path)
    asyncio.run(run_call(stack))

    assert [r for r in stack.requests if r[4] >= 300] == []
    assert {(r[0], e.type) for r, e in zip(_posts(stack), stack.events(), strict=True)} == {
        ("rec-controller", "call_started"),
        ("rec-controller", "call_ended"),
        ("tap-receiver", "utterance"),
        ("tap-receiver", "turn_scored"),
        ("tap-receiver", "summary_updated"),
        ("insights-worker", "insights_ready"),
    }

    raw = stack.storage.get(f"{PREFIX}/metadata.json")
    meta = Metadata.model_validate_json(raw)
    api_models.Metadata.model_validate_json(raw)
    assert meta.tap.status == "ok" and meta.files.tap
    assert TapStats.model_validate_json(stack.storage.get(f"{PREFIX}/tap-stats.json")).complete
    insights = Insights.model_validate_json(stack.storage.get(f"{PREFIX}/insights.json"))
    assert insights.turns and insights.caller_tone.dominant == "angry"
    assert insights.findings is not None and insights.findings.reason.evidence == "quoted"
    assert insights.findings.failed_steps == []
    trace = stack.storage.get(f"{PREFIX}/trace.json").decode()
    assert Trace.model_validate_json(trace).result == "ready"
    assert "[CARD]" in trace and "4111" not in trace
    assert stack.storage.list("pending/") == []

    detail, audio_status = stack.detail()
    assert audio_status == 200
    assert detail["call"] | {"overall_sentiment": None} == {
        "uuid": UUID,
        "source": "scenario:billing-dispute",
        "caller": "1001",
        "callee": "5000",
        "started_at": "2026-12-02T23:59:59Z",
        "duration": 20.0,
        "status": "ready",
        "outcome": "resolved",
        "overall_sentiment": None,
        "dominant_tone": "angry",
        "summary_short": "Caller was charged twice.",
        "analysis_version": 2,
        "reason_category": insights.findings.reason.category,
        "needs_review": bool(insights.findings.needs_review),
    }
    # What the worker wrote is what the dashboard and the trace route can read.
    assert stack.get(f"/api/calls/{UUID}/trace")["trace"] == Trace.model_validate_json(trace).model_dump(
        mode="json"
    )
    dashboard = stack.get("/api/dashboard")
    assert dashboard["calls"] == 1 and dashboard["not_categorised"] == 0
    assert [bar["item"] for bar in dashboard["scorecard"]] == [i.id for i in SCORECARD]
    assert sum(bar["missed"] for bar in dashboard["scorecard"]) == len(SCORECARD)
    assert detail["insights"] == insights.model_dump(mode="json")
    live = detail["live_turns"]
    assert [t["speaker"] for t in live] == ["caller", "agent", "caller", "agent"]
    assert {(t["label"], t["tone"]) for t in live} == {("negative", "angry")}
    assert detail["summary"] == "A double charge."
    everything = json.dumps(detail) + "".join(r[3].decode() for r in stack.requests)
    assert "4111" not in everything and "[CARD]" in everything

    # api.sqlite3 and pending/ share the volume: a worker restart must not take them for calls.
    asyncio.run(stack.worker.requeue_unfinished())
    assert stack.worker.queue.qsize() == 0


def test_quality_flows_from_freeswitch_and_the_recording_to_the_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert get_args(RtpStatName) == RTP_STATS  # rec-controller writes what the api accepts
    fake_models(monkeypatch)
    stack = Stack(tmp_path)
    rtp = {f"variable_rtp_audio_{name}": "12.50" for name in RTP_STATS}
    agent = {
        "Event-Name": "CHANNEL_HANGUP_COMPLETE",
        "Unique-ID": str(uuid.uuid4()),
        "Call-Direction": "outbound",
        "variable_originator": UUID,
        "Caller-Channel-Answered-Time": esl_event("x")["Caller-Channel-Answered-Time"],
        "Caller-Channel-Hangup-Time": esl_event("CHANNEL_HANGUP_COMPLETE")["Caller-Channel-Hangup-Time"],
        **rtp,
        "variable_rtp_audio_in_mos": "4.10",
    }
    asyncio.run(run_call(stack, legs=(rtp, agent)))

    quality, _ = stack.detail()
    network, audio = quality["quality"]["network"], quality["quality"]["audio"]
    assert network["caller"] == {
        "stats": dict.fromkeys(RTP_STATS, 12.5), "answered_s": 20.0, "flaws_verified": True,
    }  # fmt: skip
    assert network["agent"]["stats"] == dict.fromkeys(RTP_STATS, 12.5) | {"in_mos": 4.1}
    assert audio == AudioQuality.model_validate_json(stack.storage.get(f"{PREFIX}/quality.json")).model_dump(
        mode="json"
    )
    # recording() is a constant 1000 / -1000: no pauses, so it reads as a noise floor, not speech
    assert audio["caller"]["noise_floor_dbfs"] == pytest.approx(-30.3, abs=0.1)
    assert (audio["caller"]["speech_s"], audio["caller"]["flags"]) == (0, ["noisy"])


def test_failed_outcome_step_still_publishes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_models(monkeypatch, broken="OutcomeReply")
    stack = Stack(tmp_path)
    asyncio.run(run_call(stack, with_tap=False))
    assert [(r[2], r[4]) for r in stack.requests if r[4] >= 300] == []
    assert stack.events()[-1].type == "insights_ready"
    call = stack.detail()[0]["call"]
    assert (call["status"], call["outcome"]) == ("ready", None)  # unknown


@pytest.mark.parametrize(
    "name", ["Outcome", "Trajectory", "ReasonCategory", "Evidence", "Answer", "ReviewReason"]
)
def test_api_and_worker_agree_on_vocab(name: str) -> None:
    assert set(get_args(getattr(api_models, name))) == set(get_args(getattr(schemas, name)))


def _posts(stack: Stack) -> list[tuple[str, str, str, bytes, int]]:
    return [r for r in stack.requests if r[2] == "/internal/events"]


def test_failed_analysis_reaches_the_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_models(monkeypatch, whisper_status=500)
    stack = Stack(tmp_path)
    asyncio.run(run_call(stack, with_tap=False))
    assert [r for r in stack.requests if r[4] >= 300] == []
    assert stack.events()[-1].type == "insights_failed"
    assert stack.detail()[0]["call"]["status"] == "failed"


def test_longest_caller_id_rec_controller_sends_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller chooses this value: it must not make the api refuse the call."""
    fake_models(monkeypatch)
    stack = Stack(tmp_path)
    asyncio.run(run_call(stack, caller="9" * 500, with_tap=False))
    assert [(r[2], r[4]) for r in stack.requests if r[4] >= 300] == []
    sent = stack.detail()[0]["call"]["caller"]
    assert sent == Metadata.model_validate_json(stack.storage.get(f"{PREFIX}/metadata.json")).caller
    api_models.Metadata.model_validate_json(stack.storage.get(f"{PREFIX}/metadata.json"))


def test_scenario_files_load_in_both_the_api_and_the_runner(tmp_path: Path) -> None:
    ids = sorted(p.stem for p in SCENARIOS.glob("*.yaml"))
    with TestClient(Stack(tmp_path).public, base_url=ORIGIN) as browser:
        browser.post("/api/auth/login", json={"password": "pw"}, headers={"Origin": ORIGIN})
        cards = browser.get("/api/scenarios").json()
    assert ids and sorted(c["id"] for c in cards) == ids
    for scenario_id in ids:
        library.load(SCENARIOS, scenario_id)


def test_api_understands_the_scenario_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    call_uuid = str(uuid.uuid4())

    async def run_scenario(scenario_id: str) -> str:
        return call_uuid

    monkeypatch.setattr(scenario_calls, "run_scenario", run_scenario)

    async def main() -> str:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(scenario_app.app)) as client:
            run = runner("https://scenario-runner:8300", client, api_models.UUID_PATTERN)
            return await run("billing-dispute")

    assert asyncio.run(main()) == call_uuid


def audio_tap_params() -> dict[str, str]:
    root = ET.parse(AUDIO_TAP_CONF).getroot()  # noqa: S314
    return {p.attrib["name"]: p.attrib["value"] for p in root.iter("param")}


def test_audio_tap_config_uses_the_pinned_module_params() -> None:
    params = audio_tap_params()
    assert set(params) == {
        "default-url",
        "allow-insecure",
        "tls-verify",
        "ssl-cacert-file",
        "ssl-cert-path",
        "ssl-key-path",
        "auth-bearer-file",
        "connect-timeout-ms",
        "ping-interval-s",
        "ping-timeout-s",
        "buffer-seconds",
        "reconnect-min-ms",
        "reconnect-max-ms",
        "max-taps",
        "max-message-bytes",
    }
    assert params["auth-bearer-file"] == "/run/secrets/audio_tap_token"
    assert "audio_tap_token" not in FREESWITCH_XML.read_text()  # no global variable holds it


def test_bearer_goes_to_the_url_rec_controller_starts() -> None:
    """The module sends the config bearer only to default-url's scheme, host and port."""
    default = urlsplit(audio_tap_params()["default-url"])
    tap_url = urlsplit(yaml.safe_load((ROOT / "compose.yaml").read_text())["x-tap-url"])
    expected = ("wss", "tap-receiver", 9300)
    assert (default.scheme, default.hostname, default.port) == expected
    assert (tap_url.scheme, tap_url.hostname, tap_url.port) == expected


def test_start_options_fit_the_module_limit(tmp_path: Path) -> None:
    """Strict JSON, one object, at most 16384 bytes, with the longest values rec-controller sends."""
    commands: list[str] = []

    async def send(command: str) -> None:
        commands.append(command)

    async def main() -> None:
        controller, client = Stack(tmp_path).controller(send)
        async with client:
            event = esl_event(
                "CHANNEL_ANSWER",
                "9" * 256,
                **{
                    "Caller-Destination-Number": "9" * 256,
                    "variable_sip_call_id": "a" * 256,
                    "variable_call_source": "scenario:" + "a" * 64,
                },
            )
            await controller.handle(event)
            await controller.drain()

    asyncio.run(main())
    options = commands[0].split(" ", 5)[5]
    assert len(options.encode()) <= 16384
    assert set(json.loads(options)) == {"metadata"}


def test_tail_loss_at_stop_reads_as_partial_without_waiting(tmp_path: Path) -> None:
    """tap-receiver counts a lost tail and stays complete; rec-controller reads tap-stats.json as partial."""
    stack = Stack(tmp_path)
    prefix = call_prefix(UUID, datetime(2025, 12, 2, 10, tzinfo=UTC))
    session = CallSession(stack.storage, prefix)
    for seq in range(10):
        session.write(parse_frame(struct.pack(">BBHIQ", 1, 0, 0, seq, seq * 20) + bytes(1280)))
    stop = parse_text('{"type":"stop","reason":"hangup","frames_sent":10,"frames_dropped":5}')
    assert isinstance(stop, Stop) and stop.frames_sent is not None and stop.frames_dropped is not None
    session.stopped(stop.frames_sent, stop.frames_dropped)  # what TapServer does on stop
    session.finalize(complete=True)

    async def send(command: str) -> None:
        pass

    async def main() -> dict[str, Any]:
        controller, client = stack.controller(send)
        controller.tap_wait = 5  # a stall waiting for complete would hit the timeout below
        async with client, asyncio.timeout(1):
            tap, _ = await controller._tap_result(prefix)
        return tap

    assert asyncio.run(main()) == {"status": "partial", "frames_dropped": 5, "reconnects": 0}
