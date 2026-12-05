import asyncio
import json
import struct
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from insights.analysis import SENTIMENT_DEFINITION
from pydantic import BaseModel
from tap_fakes import UUID
from tap_receiver.live import LiveAnalyzer, LiveCall, SummaryReply

SILENT = bytes(1280)
CALLER = struct.pack("<hh", 1000, 0) * 320
AGENT = struct.pack("<hh", 0, 1000) * 320


class FakeSegmenter:
    """Emits an utterance when a 20 ms silent block follows speech."""

    def __init__(self) -> None:
        self.samples = 0
        self.speech = bytearray()
        self.start = 0.0
        self.total = bytearray()

    def feed(self, pcm16k: bytes) -> list[tuple[float, bytes]]:
        out = []
        self.total += pcm16k
        for i in range(0, len(pcm16k), 640):
            block = pcm16k[i : i + 640]
            if any(block):
                if not self.speech:
                    self.start = self.samples / 16000
                self.speech += block
            elif self.speech:
                out.append((self.start, bytes(self.speech)))
                self.speech.clear()
            self.samples += len(block) // 2
        return out

    def flush(self) -> list[tuple[float, bytes]]:
        out = [(self.start, bytes(self.speech))] if self.speech else []
        self.speech.clear()
        return out


class Fakes:
    def __init__(self) -> None:
        self.posted: list[tuple[str, dict[str, Any]]] = []
        self.chats: list[list[dict[str, str]]] = []
        self.segmenters: list[FakeSegmenter] = []
        self.sentiment: Any = {"sentiment": -0.5, "label": "negative"}
        self.text = "my card 4111 is broken"
        self.hang = False

    def segmenter(self) -> FakeSegmenter:
        self.segmenters.append(FakeSegmenter())
        return self.segmenters[-1]

    async def transcribe(self, wav_bytes: bytes) -> list[SimpleNamespace]:
        assert wav_bytes[:4] == b"RIFF"
        if self.hang:
            await asyncio.Event().wait()
        return [SimpleNamespace(text=self.text)]

    async def classify(self, pcm16k: bytes) -> tuple[str, float]:
        return "angry", 0.9

    async def chat_json(self, messages: list[dict[str, str]], schema: type[BaseModel]) -> BaseModel:
        self.chats.append(messages)
        raw = {"summary": "card 4111 trouble"} if schema is SummaryReply else self.sentiment
        return schema.model_validate(raw)

    def redact(self, text: str) -> str:
        return text.replace("4111", "[CARD]")

    async def post(self, kind: str, uuid: str, data: dict[str, Any]) -> None:
        assert uuid == UUID
        self.posted.append((kind, data))

    def analyzer(self, **kw: Any) -> LiveAnalyzer:
        return LiveAnalyzer(
            self.segmenter, self.transcribe, self.classify, self.chat_json, self.redact, self.post, **kw
        )

    def kinds(self) -> list[str]:
        return [k for k, _ in self.posted]


def say(call: LiveCall, offset: int, audio: bytes) -> int:
    call.feed(offset, audio)
    call.feed(offset + 320, SILENT)
    return offset + 640


async def until(cond: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not cond():  # noqa: ASYNC110 - polling test state
            await asyncio.sleep(0.01)


def start(analyzer: LiveAnalyzer, uuid: str = UUID) -> LiveCall:
    call = analyzer.start(uuid)
    assert call is not None
    return call


def test_utterances_are_redacted_posted_and_scored() -> None:
    async def main() -> None:
        f = Fakes()
        call = start(f.analyzer())
        say(call, say(call, 0, CALLER), AGENT)
        call.close()
        await call.wait()
        utterances = [d for k, d in f.posted if k == "utterance"]
        assert utterances[0] == {
            "turn_id": 1,
            "speaker": "caller",
            "t": 0.0,
            "end": 0.02,
            "text": "my card [CARD] is broken",
        }
        assert (utterances[1]["speaker"], utterances[1]["t"]) == ("agent", 0.04)
        assert utterances[1]["turn_id"] != 1
        assert (
            "turn_scored",
            {"turn_id": 1, "sentiment": -0.5, "label": "negative", "tone": "angry", "tone_conf": 0.9},
        ) in f.posted
        assert "4111" not in json.dumps(f.chats)
        assert "data" in f.chats[0][0]["content"]
        assert SENTIMENT_DEFINITION in f.chats[0][0]["content"]

    asyncio.run(main())


def test_context_is_last_six_turns_and_summary_every_four() -> None:
    async def main() -> None:
        f = Fakes()
        call = start(f.analyzer())
        offset = 0
        for _ in range(8):
            offset = say(call, offset, CALLER)
        call.close()
        await call.wait()
        assert f.kinds().count("summary_updated") == 2
        assert ("summary_updated", {"summary": "card [CARD] trouble"}) in f.posted
        scoring = [c for c in f.chats if "sentiment" in c[0]["content"]]
        assert len(json.loads(scoring[-1][1]["content"])) == 6

    asyncio.run(main())


def test_dropped_audio_is_padded_so_timestamps_hold() -> None:
    async def main() -> None:
        f = Fakes()
        call = start(f.analyzer())
        say(call, 16000, CALLER)
        call.close()
        await call.wait()
        assert f.posted[0][1]["t"] == 1.0

    asyncio.run(main())


def test_live_calls_are_capped_and_slot_is_released() -> None:
    async def main() -> None:
        f = Fakes()
        analyzer = f.analyzer(max_calls=2)
        a, b = start(analyzer), start(analyzer)
        assert analyzer.start(UUID) is None
        a.close()
        a.close()
        await a.wait()
        start(analyzer).close()
        b.close()
        await analyzer.close()
        assert analyzer.active == 0

    asyncio.run(main())


def test_hung_analysis_never_blocks_feed_and_drops_are_counted() -> None:
    async def main() -> None:
        f = Fakes()
        f.hang = True
        analyzer = f.analyzer(queue_frames=10, utterance_queue=2, drain_timeout=0.1, stage_timeout=60)
        call = start(analyzer)
        offset = 0
        for _ in range(200):  # synchronous: would deadlock here if feed could block
            offset = say(call, offset, CALLER)
        assert call.dropped >= 390
        call.close()
        async with asyncio.timeout(5):
            await call.wait()
        assert analyzer.active == 0

    asyncio.run(main())


def test_invalid_llm_output_skips_score_only() -> None:
    async def main() -> None:
        for bad in (
            {"sentiment": 7, "label": "negative"},
            {"label": "x"},
            "nonsense",
            {"sentiment": -2, "label": "neutral"},
        ):
            f = Fakes()
            f.sentiment = bad
            call = start(f.analyzer())
            say(call, say(call, 0, CALLER), CALLER)
            call.close()
            await call.wait()
            assert f.kinds() == ["utterance", "utterance"]

    asyncio.run(main())


def test_redaction_failure_never_leaks_raw_text() -> None:
    async def main() -> None:
        f = Fakes()

        def broken(text: str) -> str:
            raise ValueError(text)

        f.redact = broken  # type: ignore[method-assign]
        call = start(f.analyzer())
        say(call, 0, CALLER)
        call.close()
        await call.wait()
        assert f.posted == [] and f.chats == []

    asyncio.run(main())


def test_speech_still_open_at_hangup_is_flushed() -> None:
    async def main() -> None:
        f = Fakes()
        call = start(f.analyzer())
        call.feed(0, CALLER)
        call.close()
        await call.wait()
        assert f.kinds()[0] == "utterance"

    asyncio.run(main())


def test_stage_timeout_moves_on() -> None:
    async def main() -> None:
        f = Fakes()
        f.hang = True
        call = start(f.analyzer(stage_timeout=0.05))
        offset = say(call, 0, CALLER)
        await asyncio.sleep(0.2)
        f.hang = False
        say(call, offset, CALLER)
        await until(lambda: "utterance" in f.kinds())
        call.close()
        await call.wait()

    asyncio.run(main())


def test_long_gap_is_skipped_not_fed_to_the_vad() -> None:
    async def main() -> None:
        f = Fakes()
        call = start(f.analyzer())
        say(call, 3600 * 16000, CALLER)  # resumed an hour into a call
        call.close()
        await call.wait()
        assert f.posted[0][1]["t"] == 3600.0
        assert len(f.segmenters[0].total) < 10 * 32000

    asyncio.run(main())


def test_slow_model_load_does_not_stall_the_loop() -> None:
    async def main() -> None:
        f = Fakes()
        make = f.segmenter

        def slow() -> FakeSegmenter:
            time.sleep(0.3)
            return make()

        f.segmenter = slow  # type: ignore[method-assign]
        call = start(f.analyzer())
        began = time.monotonic()
        await asyncio.sleep(0.05)
        assert time.monotonic() - began < 0.25
        call.close()
        await call.wait()

    asyncio.run(main())


def test_a_dead_stage_frees_the_live_slot_at_once() -> None:
    async def main() -> None:
        f = Fakes()

        def broken() -> FakeSegmenter:
            raise ImportError("no vad model")

        f.segmenter = broken  # type: ignore[method-assign]
        analyzer = f.analyzer(drain_timeout=60)
        call = start(analyzer)
        async with asyncio.timeout(5):
            await call.wait()
        assert analyzer.active == 0
        call.feed(0, CALLER)
        call.close()

    asyncio.run(main())


def test_turn_ids_come_from_call_position_so_a_late_resume_cannot_repeat_them() -> None:
    async def main() -> None:
        f = Fakes()
        analyzer = f.analyzer()
        for offset in (0, 60 * 16000):  # the second run is what a resume after finalize creates
            call = start(analyzer)
            say(call, offset, CALLER)
            say(call, offset + 640, AGENT)
            call.close()
            await call.wait()
        ids = [d["turn_id"] for k, d in f.posted if k == "utterance"]
        assert len(set(ids)) == 4
        assert min(ids[2:]) > max(ids[:2])

    asyncio.run(main())
