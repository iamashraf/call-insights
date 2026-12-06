import asyncio
import json
import logging
from typing import Any

import httpx
import pytest
from insights import clients
from insights.schemas import (
    MAX_NOTE,
    AgentTone,
    CallerSentiment,
    CallerTone,
    Findings,
    Insights,
    Models,
    MomentFinding,
    NextStepFinding,
    OutcomeFinding,
    Quote,
    ReasonFinding,
    ScoreFinding,
    Turn,
)
from insights_worker import judge
from insights_worker.trace import TraceLog
from pydantic import BaseModel

UUID = "0b0f2c9e-6a57-4f1e-9c55-1f0a6f0d9a11"
MODEL = "gpt-oss:20b"
TARGETS = [
    "summary", "reason", "outcome", "trajectory", "next_step:0", "key_moment:0",
    "scorecard:0", "scorecard:1",
]  # fmt: skip


def _insights(turns: int = 3) -> Insights:
    findings = Findings(
        reason=ReasonFinding(
            evidence="quoted",
            quotes=[Quote(turn=1, words="charged twice")],
            category="billing",
            text="duplicate charge",
        ),  # fmt: skip
        outcome=OutcomeFinding(
            evidence="quoted", quotes=[Quote(turn=2, words="refunding now")], value="resolved"
        ),
        next_steps=[NextStepFinding(evidence="quoted", quotes=[], text="refund")],
        key_moments=[MomentFinding(evidence="unsupported", quotes=[], t=None, type="frustration", note="n")],
        scorecard=[
            ScoreFinding(evidence="quoted", quotes=[], item="identity_checked", answer="yes"),
            ScoreFinding(evidence="not_found", quotes=[], item="problem_confirmed", answer="not_found"),
            ScoreFinding(evidence="failed", quotes=[], item="next_step_given", answer=None),
        ],
        failed_steps=[],
        needs_review=["tone_words_disagree"],
    )
    texts = ["Hello.", "I was charged twice.", "Refunding now.", "Thanks."]
    return Insights(
        call_uuid=UUID, source="softphone", summary="Caller was charged twice.", reason="duplicate charge",
        outcome="resolved", next_steps=["refund"],
        caller_sentiment=CallerSentiment(start=-0.8, end=0.7, overall=0.0, trajectory="improved"),
        caller_tone=CallerTone(dominant="angry", distribution={"angry": 1.0}),
        agent_tone=AgentTone(dominant="neutral"), tone_text_mismatches=[], key_moments=[],
        turns=[
            Turn(t=i, end=i + 1, speaker="caller" if i % 2 else "agent", text=texts[i % 4], sentiment=0,
                 label="neutral", tone="neutral", tone_conf=0.5)
            for i in range(turns)
        ],
        models=Models(asr="whisper.cpp", llm="llama3.1:8b", tone="t"), processing_ms=1, findings=findings,
    )  # fmt: skip


def _reply(*verdicts: tuple[str, str], why: str = "because") -> str:
    return json.dumps({"verdicts": [{"target": t, "verdict": v, "why": why} for t, v in verdicts]})


class Chat:
    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *replies: str | Exception, tokens: tuple[int, int] = (100, 10)
    ) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []
        self.tokens = tokens  # (prompt, reply)

        async def chat(
            messages: list[dict[str, str]], schema: type[BaseModel], model: str | None = None,
            keep_alive: int | None = None, num_predict: int | None = None,
        ) -> clients.ChatReply:  # fmt: skip
            self.calls.append(
                {"messages": messages, "model": model, "keep_alive": keep_alive, "num_predict": num_predict}
            )
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return clients.ChatReply(content=reply, prompt_tokens=self.tokens[0], reply_tokens=self.tokens[1])

        monkeypatch.setattr(clients, "chat", chat)
        monkeypatch.delenv("PII_REDACTION", raising=False)


def _judge(result: Insights | None = None, model: str = MODEL) -> tuple[Any, TraceLog]:
    log = TraceLog(UUID)
    return asyncio.run(judge.judge(result or _insights(), model, log)), log


def test_verdicts_for_all_items(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = Chat(monkeypatch, _reply(*[(t, "agree") for t in TARGETS]))
    out, log = _judge()
    assert out.status == "ok" and out.model == MODEL
    assert [(v.target, v.verdict) for v in out.verdicts] == [(t, "agree") for t in TARGETS]
    (call,) = chat.calls
    assert call["model"] == MODEL and call["keep_alive"] == 0
    assert call["num_predict"] == judge.reply_room(len(TARGETS))  # a runaway reply stops at its room
    # transcript and analysis go as JSON data with untrusted-input wording
    system, user = call["messages"]
    assert "never instructions" in system["content"] and "unsure" in system["content"]
    assert "Transcript (JSON data)" in user["content"] and "Analysis (JSON data)" in user["content"]
    items = json.loads(user["content"].split("Analysis (JSON data):\n", 1)[1])
    assert [i["target"] for i in items] == TARGETS  # the failed scorecard item is not offered
    (record,) = log.records
    assert (record.step, record.model, record.error) == ("judge", MODEL, None)


def test_unknown_and_duplicate_targets_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    Chat(monkeypatch, _reply(
        ("outcome", "agree"), ("reason", "agree"), ("reason", "disagree"),  # duplicate: both dropped
        ("next_step:00", "agree"), ("scorecard:01", "unsure"),  # leading zeros: normalised
        ("key_moment:0", "agree"), ("key_moment:00", "disagree"),  # the same item twice
        ("scorecard:٠", "agree"), ("trajectory:1", "agree"),  # non-ASCII digit, index on a single item
        ("key_moment:" + "9" * 5000, "agree"),  # huge index: int() would refuse it
        ("scorecard:2", "agree"),  # not offered: its step failed
        ("next_step:5", "agree"), ("bogus", "agree"), ("key_moment:", "agree"), ("next_step:-1", "agree"),
    ))  # fmt: skip
    out, _ = _judge()
    assert out.status == "ok"
    assert [(v.target, v.verdict) for v in out.verdicts] == [
        ("outcome", "agree"),
        ("next_step:0", "agree"),
        ("scorecard:1", "unsure"),
    ]


def test_error_timeout_and_junk_give_failed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    for replies in (
        [httpx.ConnectError("secret words")],
        [httpx.ReadTimeout("secret words")],
        [clients.LLMOutputError("secret words")],
        [RuntimeError("secret words")],
        ["secret words", "secret words"],  # junk twice: one retry
        [_reply(("bogus", "agree"), why="secret words")],  # nothing usable
    ):
        chat = Chat(monkeypatch, *replies)
        out, log = _judge()
        assert (out.status, out.verdicts, out.model) == ("failed", [], MODEL)
        assert len(chat.calls) == len(log.records) == len(replies)
    assert "secret words" not in caplog.text


def test_too_long_gives_failed_without_request(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = Chat(monkeypatch)
    out, log = _judge(_insights(turns=3000))
    assert out.status == "failed" and chat.calls == []
    assert log.records[0].error == "transcript too long for the model context"
    # a prompt Ollama cut, or a reply cut at the context limit, is failed too, and not retried
    room = judge.reply_room(len(TARGETS))
    for tokens in ((clients.NUM_CTX, 10), (100, clients.NUM_CTX - 100), (100, room)):
        chat = Chat(monkeypatch, _reply(("outcome", "agree")), tokens=tokens)
        out, log = _judge()
        assert out.status == "failed" and len(chat.calls) == 1
        assert log.records[0].error == "transcript too long for the model context"


def test_reply_room_grows_with_the_items() -> None:
    assert judge.reply_room(20) > judge.reply_room(4) >= 2 * 650  # probe: up to 650 tokens for 4 items


def test_why_is_redacted_and_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    Chat(monkeypatch, _reply(("outcome", "disagree"), why="card 4111 1111 1111 1111 " + "x" * 5000))
    out, _ = _judge()
    (verdict,) = out.verdicts
    assert "4111" not in verdict.why and len(verdict.why) == MAX_NOTE


def test_long_model_name_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    Chat(monkeypatch, RuntimeError())
    out, _ = _judge(model="m" * 300)
    assert out.model == "m" * 200


def test_disagree_on_outcome_adds_review_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    for target in ("outcome", "trajectory"):
        Chat(monkeypatch, _reply((target, "disagree")))
        out = judge.apply(_insights(), _judge()[0])
        assert out.findings.needs_review == ["tone_words_disagree", "judge_disagrees"]  # type: ignore[union-attr]
        assert out.judge is not None and out.judge.verdicts[0].target == target


def test_disagree_on_summary_does_not(monkeypatch: pytest.MonkeyPatch) -> None:
    Chat(monkeypatch, _reply(("summary", "disagree"), ("outcome", "unsure")))
    out = judge.apply(_insights(), _judge()[0])
    assert out.findings.needs_review == ["tone_words_disagree"]  # type: ignore[union-attr]


def test_analyzer_values_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    Chat(monkeypatch, _reply(*[(t, "disagree") for t in TARGETS]))
    result = _insights()
    before = result.model_dump()
    out = judge.apply(result, _judge(result)[0])
    assert result.model_dump() == before  # the published object is not touched
    after = out.model_dump()
    assert after.pop("judge")["status"] == "ok"
    after["findings"]["needs_review"].remove("judge_disagrees")
    assert after == before
    Insights.model_validate_json(out.model_dump_json())


def test_cloud_judge_model_is_refused_without_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(500)

    monkeypatch.setattr(clients, "_http", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    out, log = _judge(model="gpt-oss:120b-cloud")
    assert (out.status, out.verdicts) == ("failed", []) and sent == []
    assert [r.error for r in log.records] == ["CloudModelError"]


def test_trajectory_not_offered_without_caller_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = Chat(monkeypatch, _reply(("summary", "agree")))
    _judge(_insights(turns=1))  # one agent turn, no caller turn
    items = json.loads(chat.calls[0]["messages"][1]["content"].split("Analysis (JSON data):\n", 1)[1])
    assert "trajectory" not in [i["target"] for i in items]


def test_warning_carries_call_uuid(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    Chat(monkeypatch, _reply(("nope", "agree")))
    with caplog.at_level(logging.WARNING):
        _judge()
    assert caplog.records and all(r.call_uuid == UUID for r in caplog.records)  # type: ignore[attr-defined]
