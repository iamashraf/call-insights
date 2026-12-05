import asyncio
import json

import httpx
import pytest
from insights import clients
from insights.clients import ChatReply
from insights.schemas import MAX_ERROR, MAX_TRACE_RECORDS, MAX_TRACE_TEXT, MAX_WORDS
from insights_worker.steps import ModelQuote, Needed, _schema_error, run_step
from insights_worker.trace import TraceLog
from pydantic import BaseModel, ValidationError

UUID = "0b0f2c9e-6a57-4f1e-9c55-1f0a6f0d9a11"
TRANSCRIPT = [
    {"id": "t0", "speaker": "caller", "tone": "neutral", "text": "I was charged twice."},
    {"id": "t1", "speaker": "agent", "tone": "neutral", "text": "I can refund that."},
]
MARKER = "zzreplymarker"


class Out(BaseModel):
    note: str
    quotes: list[ModelQuote]


def reply(
    words: str = "charged twice", turn: str = "t0", note: str = "n", tokens: int | None = 100
) -> ChatReply:
    content = json.dumps({"note": note, "quotes": [{"turn": turn, "words": words}]})
    return ChatReply(content=content, prompt_tokens=tokens, reply_tokens=7)


def raw(content: str, tokens: int | None = 100) -> ChatReply:
    return ChatReply(content=content, prompt_tokens=tokens, reply_tokens=7)


class FakeChat:
    def __init__(self) -> None:
        self.queue: list[ChatReply | Exception] = []
        self.calls: list[list[dict[str, str]]] = []

    async def __call__(self, messages: list[dict[str, str]], schema: type[BaseModel]) -> ChatReply:
        self.calls.append(list(messages))
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def fake_chat(monkeypatch: pytest.MonkeyPatch) -> FakeChat:
    fake = FakeChat()
    monkeypatch.setattr(clients, "chat", fake)
    monkeypatch.setenv("OLLAMA_MODEL", "llama-test")
    monkeypatch.delenv("PII_REDACTION", raising=False)
    return fake


def needed(out: Out) -> Needed:
    return [(q.turn, q.words) for q in out.quotes] or [("", "")]


def run(log: TraceLog) -> Out | None:
    return asyncio.run(run_step("outcome", "SYSTEM", TRANSCRIPT, Out, log, needed))


def test_valid_reply_takes_one_call(fake_chat: FakeChat) -> None:
    fake_chat.queue = [reply()]
    log = TraceLog(UUID)
    out = run(log)
    assert out is not None and out.quotes[0].words == "charged twice"
    [record] = log.records
    assert (record.step, record.attempt, record.model, record.error) == ("outcome", 1, "llama-test", None)
    assert (record.prompt_tokens, record.reply_tokens, record.duration_ms >= 0) == (100, 7, True)
    assert record.prompt == fake_chat.calls[0] and record.prompt[0] == {"role": "system", "content": "SYSTEM"}
    assert json.dumps(TRANSCRIPT) in record.prompt[1]["content"]
    assert record.parsed == out.model_dump() and [c.ok for c in record.quote_checks] == [True]


def test_bad_json_retries_once_then_fails(fake_chat: FakeChat, caplog: pytest.LogCaptureFixture) -> None:
    fake_chat.queue = [raw(f"{MARKER} not json"), raw(f'{{"note": "{MARKER}"}}')]
    log = TraceLog(UUID)
    assert run(log) is None
    assert [r.attempt for r in log.records] == [1, 2] and len(fake_chat.calls) == 2
    assert all(r.error and MARKER not in r.error and r.parsed is None for r in log.records)
    retry = fake_chat.calls[1]
    assert retry[-1]["role"] == "user" and log.records[0].error in retry[-1]["content"]
    assert MARKER not in json.dumps(retry) and MARKER not in caplog.text
    assert "outcome" in caplog.text and "ValidationError" in caplog.text


def test_bad_quote_retries_with_the_reason(fake_chat: FakeChat) -> None:
    fake_chat.queue = [reply("words never said"), reply("still never said")]
    log = TraceLog(UUID)
    out = run(log)
    assert out is not None and out.quotes[0].words == "still never said"
    prompt = fake_chat.calls[1][-1]["content"]
    why = log.records[0].quote_checks[0].why
    assert "words never said" in prompt and why and why in prompt
    assert [c.ok for r in log.records for c in r.quote_checks] == [False, False]


def test_good_retry_replaces_a_bad_quote(fake_chat: FakeChat) -> None:
    fake_chat.queue = [reply("words never said"), reply()]
    out = run(TraceLog(UUID))
    assert out is not None and out.quotes[0].words == "charged twice"


def test_missing_quote_is_retried(fake_chat: FakeChat) -> None:
    fake_chat.queue = [raw('{"note": "n", "quotes": []}'), reply()]
    log = TraceLog(UUID)
    assert run(log) is not None and len(fake_chat.calls) == 2
    assert "no quote given" in fake_chat.calls[1][-1]["content"]


def test_bad_json_then_bad_quote_returns_the_second_reply(fake_chat: FakeChat) -> None:
    fake_chat.queue = [raw("nope"), reply("never said at all")]
    out = run(TraceLog(UUID))
    assert out is not None and out.quotes[0].words == "never said at all"


@pytest.mark.parametrize(
    "second",
    [
        raw("not json"),
        reply(tokens=clients.NUM_CTX),
        clients.LLMOutputError("invalid reply from Ollama"),
        httpx.ConnectError("down"),
    ],
)
def test_bad_quote_then_unusable_retry_keeps_the_first_reply(
    fake_chat: FakeChat, second: ChatReply | Exception
) -> None:
    fake_chat.queue = [reply("words never said"), second]
    log = TraceLog(UUID)
    out = run(log)
    assert out is not None and out.quotes[0].words == "words never said"
    assert len(log.records) == 2 and log.records[1].error


@pytest.mark.parametrize("error", [clients.LLMOutputError("x"), httpx.ConnectError("x")])
def test_failed_model_call_is_traced_and_retried_once(fake_chat: FakeChat, error: Exception) -> None:
    fake_chat.queue = [error, error]
    log = TraceLog(UUID)
    assert run(log) is None
    assert [r.error for r in log.records] == [type(error).__name__] * 2
    assert log.records[0].reply is None and fake_chat.calls[0] == fake_chat.calls[1]


def test_prompt_near_context_limit_fails_the_step(fake_chat: FakeChat) -> None:
    fake_chat.queue = [reply(tokens=7200)]
    log = TraceLog(UUID)
    assert run(log) is None
    [record] = log.records
    assert record.error == "transcript too long for the model context"


def test_transcript_over_context_fails_before_the_model_call(fake_chat: FakeChat) -> None:
    # Ollama cuts such a prompt silently and reports the cut count, so the reply count cannot catch it.
    log = TraceLog(UUID)
    turns = [{"id": f"t{i}", "speaker": "caller", "text": "word " * 100} for i in range(50)]
    assert asyncio.run(run_step("outcome", "system", turns, Out, log)) is None
    assert fake_chat.calls == []
    [record] = log.records
    assert record.error == "transcript too long for the model context"


def test_sentiment_reserves_reply_room_per_turn(fake_chat: FakeChat) -> None:
    # The sentiment reply costs about 9 tokens a turn: 400 short turns fit a flat 1024-token room, not 4000.
    turns = [{"id": f"t{i}", "speaker": "caller", "text": "ok"} for i in range(400)]
    fake_chat.queue = [reply()]
    assert asyncio.run(run_step("outcome", "system", turns, Out, TraceLog(UUID))) is not None
    log = TraceLog(UUID)
    assert asyncio.run(run_step("sentiment", "system", turns, Out, log)) is None
    assert len(fake_chat.calls) == 1
    [record] = log.records
    assert record.error == "transcript too long for the model context"


def test_reply_cut_by_the_context_fails_without_a_retry(fake_chat: FakeChat) -> None:
    fake_chat.queue = [ChatReply(content="{", prompt_tokens=7000, reply_tokens=clients.NUM_CTX - 7000)]
    log = TraceLog(UUID)
    assert run(log) is None
    [record] = log.records
    assert record.error == "transcript too long for the model context"


def test_unknown_prompt_token_count_is_accepted(fake_chat: FakeChat) -> None:
    fake_chat.queue = [reply(tokens=None)]
    assert run(TraceLog(UUID)) is not None


def test_trace_is_redacted_and_never_logged(fake_chat: FakeChat, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    card = f"card 4111 1111 1111 1111 {MARKER}"
    fake_chat.queue = [reply(card), reply(card)]
    log = TraceLog(UUID)
    assert run(log) is not None
    dumped = json.dumps(log.build("ready").model_dump(mode="json"))
    assert "4111" not in dumped and "[CARD]" in dumped
    assert "4111" not in caplog.text and MARKER not in caplog.text


def test_over_long_reply_is_capped_in_the_trace_only(
    fake_chat: FakeChat, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    long = (MARKER + " ") * 20_000
    fake_chat.queue = [reply(long, turn=long, note=long), reply(long, turn=long, note=long)]
    log = TraceLog(UUID)
    out = run(log)
    assert out is not None and out.note == long  # the caller caps what it stores
    record = log.records[1]
    assert record.reply is not None and len(record.reply) == MAX_TRACE_TEXT
    assert record.parsed is not None and len(record.parsed["note"]) == MAX_TRACE_TEXT
    assert len(record.quote_checks[0].words) == MAX_WORDS
    assert record.prompt is not None and len(record.prompt[-1]["content"]) < MAX_WORDS
    assert log.build("ready").records and MARKER not in caplog.text


def test_many_bad_items_give_a_bounded_error(fake_chat: FakeChat) -> None:
    bad = raw(json.dumps({"note": "n", "quotes": [1] * 5000}))
    fake_chat.queue = [bad, bad]
    log = TraceLog(UUID)
    assert run(log) is None
    assert log.records[0].error is not None and len(log.records[0].error) <= MAX_ERROR


def test_trace_log_caps_any_record_and_the_record_count() -> None:
    log = TraceLog(UUID)
    long = "y " * MAX_TRACE_TEXT
    for _ in range(2):
        log.add(
            step="tone",
            attempt=1,
            model=long,
            prompt=[{"role": long, "content": long}] * 50,
            reply=long,
            parsed={long: [long] * 1000} | {str(i): i for i in range(1000)},
            started_at="2026-12-02T10:00:00Z",
            duration_ms=1,
            prompt_tokens=None,
            reply_tokens=None,
            quote_checks=[],
            counts={},
            error=long,
        )
    assert len(log.records) == 2
    for _ in range(MAX_TRACE_RECORDS + 3):
        log.add(
            step="tone", attempt=1, model="m", prompt=None, reply=None, parsed=None,
            started_at="2026-12-02T10:00:00Z", duration_ms=1, prompt_tokens=None, reply_tokens=None,
            quote_checks=[], counts={}, error=None,
        )  # fmt: skip
    assert len(log.build("failed").records) == MAX_TRACE_RECORDS


def test_trace_log_redacts_every_string() -> None:
    log = TraceLog(UUID)
    pii = "mail a@b.co"
    log.add(
        step="outcome", attempt=1, model="m", prompt=[{"role": "user", "content": pii}], reply=pii,
        parsed={"a": [{"b": pii}]}, started_at="2026-12-02T10:00:00Z", duration_ms=1, prompt_tokens=None,
        reply_tokens=None, quote_checks=[{"turn": pii, "words": pii, "ok": False, "why": pii}], counts={},
        error=pii,
    )  # fmt: skip
    assert "a@b.co" not in log.build("ready").model_dump_json()


def test_nested_parsed_dicts_keep_every_turn_and_redact_keys() -> None:
    log = TraceLog(UUID)
    scores = {f"t{i}": 0.5 for i in range(500)}
    log.add(
        step="sentiment", attempt=1, model="m", prompt=None, reply=None,
        parsed={"turn_sentiment": scores, "by": {"a@b.co": 1}}, started_at="2026-12-02T10:00:00Z",
        duration_ms=1, prompt_tokens=None, reply_tokens=None, quote_checks=[], counts={}, error=None,
    )  # fmt: skip
    parsed = log.records[0].parsed
    assert parsed is not None and parsed["turn_sentiment"] == scores
    assert parsed["by"] == {"[EMAIL]": 1}


def test_schema_error_is_redacted_before_it_is_cut() -> None:
    class Keyed(BaseModel):
        d: dict[str, int]

    key = "x" * (MAX_ERROR - 14) + "4111 1111 1111 1111"
    with pytest.raises(ValidationError) as e:
        Keyed.model_validate({"d": {key: "bad"}})
    error = _schema_error(e.value)
    assert "4111" not in error and "411" not in error[-20:] and len(error) <= MAX_ERROR
