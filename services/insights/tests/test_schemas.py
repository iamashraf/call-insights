from typing import Any

import pytest
from insights.schemas import AudioQuality, Event, Insights, LegRtp, Metadata, Scenario, TapStats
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
# spec B.6.5, verbatim shape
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
    assert dumped == INSIGHTS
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
        b'{"stats": {}, "answered_s": 60}',  # unverified must be said, not assumed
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
