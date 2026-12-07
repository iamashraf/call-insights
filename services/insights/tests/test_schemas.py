from typing import Any, get_args

import pytest
from insights.analysis import REASON_CATEGORIES, SCORECARD
from insights.schemas import (
    AudioQuality,
    Event,
    Findings,
    Insights,
    JudgeVerdict,
    LegRtp,
    Metadata,
    NextStepFinding,
    Quote,
    QuoteCheck,
    ReasonCategory,
    ReviewReason,
    Scenario,
    TapStats,
    Trace,
    TraceRecord,
)
from pydantic import ValidationError

UUID = "0b0f2c9e-6a57-4f1e-9c55-1f0a6f0d9a11"
METADATA: dict[str, Any] = {
    "call_uuid": UUID,
    "sip_call_id": "abc@host",
    "source": "scenario:billing-dispute",
    "caller": "1001",
    "callee": "5000",
    "started_at": "2026-12-02T10:00:00Z",
    "ended_at": "2026-12-02T10:01:30Z",
    "duration_s": 90,
    "tap": {"status": "partial", "frames_dropped": 3, "reconnects": 1},
    "files": {"baseline": {"name": "baseline-stereo.wav", "sha256": "0" * 64}, "tap": None},
}
INSIGHTS: dict[str, Any] = {
    "call_uuid": UUID,
    "source": "softphone",
    "summary": "s",
    "reason": "duplicate charge",
    "outcome": "resolved",
    "next_steps": ["refund posts in 5 to 7 days"],
    "caller_sentiment": {"start": -0.7, "end": 0.3, "overall": -0.2, "trajectory": "improved"},
    "caller_tone": {"dominant": "angry", "distribution": {"angry": 0.4, "neutral": 0.6}},
    "agent_tone": {"dominant": "neutral"},
    "tone_text_mismatches": [{"t": 63.2, "text": "Great.", "text_label": "positive", "tone": "angry"}],
    "key_moments": [{"t": 41.0, "type": "frustration", "note": "n"}],
    "turns": [
        {
            "t": 12.4,
            "end": 15.1,
            "speaker": "caller",
            "text": "x",
            "sentiment": -0.7,
            "label": "negative",
            "tone": "angry",
            "tone_conf": 0.81,
        }
    ],
    "models": {"asr": "a", "llm": "l", "tone": "emotion2vec_plus_base"},
    "processing_ms": 0,
}


def test_contract_objects_round_trip() -> None:
    assert Metadata.model_validate(METADATA).files.tap is None
    dumped = Insights.model_validate(INSIGHTS).model_dump(mode="json")
    assert dumped == INSIGHTS | {"findings": None}
    TapStats.model_validate(
        {
            "frames_received": 1,
            "frames_missing": 0,
            "reconnects": 0,
            "gaps": [{"at_ms": 20, "len_ms": 40}],
            "complete": True,
        }
    )


@pytest.mark.parametrize(
    "patch",
    [{"call_uuid": "../x"}, {"source": "live"}, {"source": "scenario:../x"}, {"extra": 1}],
)
def test_metadata_rejects(patch: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Metadata.model_validate(METADATA | patch)


def test_insights_rejects_unknown_field_and_trajectory() -> None:
    with pytest.raises(ValidationError):
        Insights.model_validate(INSIGHTS | {"extra": 1})
    bad = INSIGHTS["caller_sentiment"] | {"trajectory": "worsened then flat"}
    with pytest.raises(ValidationError):
        Insights.model_validate(INSIGHTS | {"caller_sentiment": bad})


@pytest.mark.parametrize(
    ("type_", "data"),
    [
        (
            "call_started",
            {"source": "softphone", "caller": "a", "callee": "b", "started_at": "2026-12-02T10:00:00Z"},
        ),
        ("utterance", {"turn_id": 1, "speaker": "caller", "t": 0.0, "end": 1.0, "text": "hi"}),
        (
            "turn_scored",
            {"turn_id": 1, "sentiment": 0.1, "label": "neutral", "tone": "happy", "tone_conf": 0.5},
        ),
        ("summary_updated", {"summary": "x"}),
        ("call_ended", {"ended_at": "2026-12-02T10:00:00Z", "duration_s": 3.0}),
        ("insights_ready", {}),
        ("insights_failed", {"reason": "x"}),
    ],
)
def test_events(type_: str, data: dict[str, Any]) -> None:
    body = {"type": type_, "call_uuid": UUID, "at": "2026-12-02T10:00:00Z", "data": data}
    assert Event.model_validate(body).model_dump(mode="json")["data"] == data
    with pytest.raises(ValidationError):
        Event.model_validate(body | {"data": data | {"surprise": 1}})


def test_scenario_rejects_unsafe_id_and_voice() -> None:
    ok: dict[str, Any] = {
        "id": "a-b",
        "title": "t",
        "description": "d",
        "expected": {"outcome": "resolved", "trajectory": "flat"},
        "voices": {"caller": "en_US-joe-medium", "agent": "en_US-kristin-medium"},
        "turns": [{"speaker": "agent", "text": "hi"}],
    }
    assert Scenario.model_validate(ok).turns[0].pause_after_ms == 300
    for patch in ({"id": "a b"}, {"id": "../a"}, {"voices": {"caller": "-x", "agent": "a"}}):
        with pytest.raises(ValidationError):
            Scenario.model_validate(ok | patch)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"in_evil": 1}',
        b'{"in_mos": -1}',
        b'{"in_mos": NaN}',
        b'{"in_mos": Infinity}',
        b'{"in_mos": "4.2x"}',
        b"[]",
    ],
)
def test_rtp_stats_reject_what_freeswitch_never_writes(raw: bytes) -> None:
    LegRtp.model_validate_json(b'{"stats": {"in_mos": 4.2}, "answered_s": 60, "flaws_verified": true}')
    with pytest.raises(ValidationError):
        LegRtp.model_validate_json(b'{"stats": ' + raw + b', "answered_s": 60, "flaws_verified": true}')


@pytest.mark.parametrize(
    "raw",
    [
        b'{"stats": {}, "answered_s": 60}',
        b'{"stats": {}, "answered_s": -1, "flaws_verified": false}',
        b'{"stats": {}, "answered_s": 60, "flaws_verified": "yes"}',
    ],
)
def test_leg_rtp_needs_its_verification(raw: bytes) -> None:
    with pytest.raises(ValidationError):
        LegRtp.model_validate_json(raw)


def test_audio_quality_rejects_non_finite_and_unknown() -> None:
    channel = {
        "speech_s": 1, "speech_level_dbfs": -20, "peak_dbfs": -3, "noise_floor_dbfs": -60,
        "clipped_samples": 0, "clipped_share": 0, "flags": [],
    }  # fmt: skip
    good = {"caller": channel, "agent": channel, "long_silences": [], "long_silence_s": 0,
            "talk_over_count": 0, "talk_over_s": 0}  # fmt: skip
    AudioQuality.model_validate(good)
    for bad in (
        {**good, "caller": {**channel, "speech_level_dbfs": float("nan")}},
        {**good, "caller": {**channel, "peak_dbfs": 3}},
        {**good, "caller": {**channel, "flags": ["excellent"]}},
        {**good, "score": 5},
    ):
        with pytest.raises(ValidationError):
            AudioQuality.model_validate(bad)


def test_insights_written_before_the_redesign_still_parse() -> None:
    old = INSIGHTS
    parsed = Insights.model_validate(old)
    assert parsed.findings is None and parsed.outcome == old["outcome"]


def test_failed_outcome_is_stored_as_unknown() -> None:
    old = INSIGHTS
    failed = {"evidence": "failed", "quotes": []}
    findings = {
        "reason": failed | {"category": None, "text": ""},
        "outcome": failed | {"value": None},
        "next_steps": [],
        "key_moments": [],
        "scorecard": [],
        "failed_steps": ["reason", "outcome"],
        "needs_review": ["outcome_failed"],
    }
    i = Insights.model_validate(old | {"summary": None, "outcome": None, "findings": findings})
    assert i.outcome is None and i.findings is not None and i.findings.outcome.evidence == "failed"
    assert i.model_dump(mode="json")["outcome"] is None


def test_insights_without_judge_still_valid() -> None:
    parsed = Insights.model_validate(INSIGHTS)
    assert parsed.judge is None
    assert "judge" not in parsed.model_dump(mode="json")
    assert '"judge"' not in parsed.model_dump_json()


def test_judge_block_round_trips() -> None:
    targets = ["summary", "reason", "outcome", "trajectory", "next_step:0", "key_moment:19", "scorecard:3"]
    judge = {"model": "m", "status": "ok",
             "verdicts": [{"target": t, "verdict": "disagree", "why": "w"} for t in targets]}  # fmt: skip
    assert Insights.model_validate(INSIGHTS | {"judge": judge}).model_dump(mode="json")["judge"] == judge


def test_pending_judge_round_trips() -> None:
    judge = {"model": "m", "status": "pending", "verdicts": []}
    assert Insights.model_validate(INSIGHTS | {"judge": judge}).model_dump(mode="json")["judge"] == judge


@pytest.mark.parametrize(
    "target", ["turn:1", "next_step:abc", "next_step", "next_step:100", "summary:0", "outcome\n"]
)
def test_judge_target_rejects_unknown(target: str) -> None:
    with pytest.raises(ValidationError):
        JudgeVerdict(target=target, verdict="agree", why="")


def test_judge_step_allowed_in_trace_not_in_failed_steps() -> None:
    record = {
        "step": "judge", "attempt": 1, "model": "m", "prompt": None, "reply": None, "parsed": None,
        "started_at": "2026-12-05T10:00:00Z", "duration_ms": 1, "prompt_tokens": None,
        "reply_tokens": None, "quote_checks": [], "counts": {}, "error": None,
    }  # fmt: skip
    assert TraceRecord.model_validate(record).step == "judge"
    failed = {"evidence": "failed", "quotes": []}
    findings: dict[str, Any] = {
        "reason": failed | {"category": None, "text": ""},
        "outcome": failed | {"value": None},
        "next_steps": [],
        "key_moments": [],
        "scorecard": [],
        "failed_steps": [],
        "needs_review": list(get_args(ReviewReason)),
    }
    assert "judge_disagrees" in Findings.model_validate(findings).needs_review
    with pytest.raises(ValidationError):
        Findings.model_validate(findings | {"failed_steps": ["judge"]})


def test_trace_rejects_a_third_attempt_and_unknown_fields() -> None:
    record: dict[str, Any] = {
        "step": "outcome",
        "attempt": 2,
        "model": "m",
        "prompt": [{"role": "system", "content": "p"}],
        "reply": "{}",
        "parsed": {},
        "started_at": "2026-12-02T10:00:00Z",
        "duration_ms": 5,
        "prompt_tokens": None,
        "reply_tokens": None,
        "quote_checks": [{"turn": "t0", "words": "w", "ok": False, "why": "not in that turn"}],
        "counts": {},
        "error": None,
    }
    TraceRecord.model_validate(record)
    Trace.model_validate(
        {"call_uuid": UUID, "started_at": "2026-12-02T10:00:00Z", "result": "ready", "records": [record]}
    )
    for bad in ({"attempt": 3}, {"attempt": 0}, {"extra": 1}):
        with pytest.raises(ValidationError):
            TraceRecord.model_validate(record | bad)


def test_scorecard_ids_are_unique_and_match_the_spec() -> None:
    assert [i.id for i in SCORECARD] == [
        "identity_checked",
        "problem_confirmed",
        "next_step_given",
        "empathy_shown",
    ]


def test_reason_categories_cover_the_schema_literal() -> None:
    assert set(REASON_CATEGORIES) == set(get_args(ReasonCategory))


def test_model_text_in_findings_and_traces_is_bounded() -> None:
    long = "x" * 200_000
    quote = {"turn": 0, "words": "w"}
    for model, good, bad in (
        (Quote, quote, {"words": long}),
        (NextStepFinding, {"evidence": "quoted", "quotes": [quote], "text": "t"}, {"text": long}),
        (NextStepFinding, {"evidence": "quoted", "quotes": [quote], "text": "t"}, {"quotes": [quote] * 999}),
        (QuoteCheck, {"turn": "t0", "words": "w", "ok": True, "why": None}, {"words": long}),
        (QuoteCheck, {"turn": "t0", "words": "w", "ok": True, "why": None}, {"turn": long}),
        (QuoteCheck, {"turn": "t0", "words": "w", "ok": True, "why": None}, {"why": long}),
    ):
        model.model_validate(good)
        with pytest.raises(ValidationError):
            model.model_validate(good | bad)
    record = {
        "step": "outcome", "attempt": 1, "model": "m", "prompt": None, "reply": None, "parsed": None,
        "started_at": "2026-12-02T10:00:00Z", "duration_ms": 1, "prompt_tokens": None, "reply_tokens": None,
        "quote_checks": [], "counts": {}, "error": None,
    }  # fmt: skip
    for bad in ({"model": long}, {"reply": long}, {"error": long}, {"prompt": [{"role": long}]}):
        with pytest.raises(ValidationError):
            TraceRecord.model_validate(record | bad)
    with pytest.raises(ValidationError):
        records = [record] * 99
        Trace(call_uuid=UUID, started_at=record["started_at"], result="ready", records=records)
