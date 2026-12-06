"""JSON objects shared between services (docs/CONTRACTS.md, spec B.6.5 and B.6.8)."""

from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StrictBool, model_validator

from insights.storage import UUID_RE

SCENARIO_ID_PATTERN = r"[a-z0-9]+(-[a-z0-9]+)*"

CallUuid = Annotated[str, Field(pattern=rf"^{UUID_RE.pattern}$")]
Source = Annotated[str, Field(pattern=rf"^(softphone|scenario:{SCENARIO_ID_PATTERN})$", max_length=80)]
Speaker = Literal["caller", "agent"]
SentimentLabel = Literal["positive", "neutral", "negative"]
# The nine emotion2vec+ classes.
Tone = Literal["angry", "disgusted", "fearful", "happy", "neutral", "other", "sad", "surprised", "unknown"]
Outcome = Literal["resolved", "unresolved", "escalated", "abandoned"]
Trajectory = Literal["improved", "worsened", "flat"]
Score = Annotated[float, Field(ge=-1, le=1)]
Seconds = Annotated[float, Field(ge=0)]
Count = Annotated[int, Field(ge=0)]
ReasonCategory = Literal[
    "billing", "delivery", "account_access", "cancellation", "fraud", "technical_fault", "other"
]
# "quoted" means the words are in that turn, not that they justify the finding.
Evidence = Literal["quoted", "unsupported", "no_line", "not_found", "not_applicable", "failed"]
Answer = Literal["yes", "not_found", "not_applicable"]
MomentType = Literal["frustration", "escalation", "resolution", "confusion"]
StepName = Literal["sentiment", "summary", "reason", "outcome", "next_steps", "key_moments", "scorecard"]
ReviewReason = Literal[
    "outcome_unresolved",
    "outcome_abandoned",
    "outcome_unsupported",
    "outcome_failed",
    "caller_ends_negative",
    "sentiment_worsened",
    "tone_words_disagree",
    "judge_disagrees",
]
TraceStep = StepName | Literal["transcription", "tone", "judge"]

# Bounds on model and transcript text. Code that builds these types caps the values first, because a
# ValidationError would quote the text and fail the call.
MAX_TURN_ID = 32
MAX_WHY = 200
MAX_NOTE = 1000  # finding text, note and scorecard item
MAX_WORDS = 2000  # one quote
MAX_ERROR = 4000
MAX_TRACE_TEXT = 100_000  # one prompt message or reply
MAX_QUOTES = 10  # per finding
MAX_FINDINGS = 20  # next steps, key moments, scorecard items
MAX_PROMPT_MESSAGES = 8
MAX_QUOTE_CHECKS = 100
MAX_TRACE_RECORDS = 32
NoteText = Annotated[str, Field(max_length=MAX_NOTE)]
WordsText = Annotated[str, Field(max_length=MAX_WORDS)]
TraceText = Annotated[str, Field(max_length=MAX_TRACE_TEXT)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class TapInfo(_Model):
    status: Literal["ok", "partial", "missing"]
    frames_dropped: Count
    reconnects: Count


class FileInfo(_Model):
    name: str
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Files(_Model):
    baseline: FileInfo
    tap: FileInfo | None


class Metadata(_Model):
    call_uuid: CallUuid
    sip_call_id: str
    source: Source
    caller: str
    callee: str
    started_at: AwareDatetime
    ended_at: AwareDatetime
    duration_s: Seconds
    tap: TapInfo
    files: Files


class Gap(_Model):
    at_ms: Count
    len_ms: Count


class TapStats(_Model):
    frames_received: Count
    frames_missing: Count
    reconnects: Count
    gaps: list[Gap]
    complete: bool
    next_seq: Count | None = None  # absent in older files; null after a crash


class Turn(_Model):
    t: Seconds
    end: Seconds
    speaker: Speaker
    text: str
    sentiment: Score
    label: SentimentLabel
    tone: Tone
    tone_conf: Annotated[float, Field(ge=0, le=1)]


class CallerSentiment(_Model):
    start: Score
    end: Score
    overall: Score
    trajectory: Trajectory


class CallerTone(_Model):
    dominant: Tone
    distribution: dict[Tone, float]


class AgentTone(_Model):
    dominant: Tone


class ToneTextMismatch(_Model):
    t: Seconds
    text: str
    text_label: SentimentLabel
    tone: Tone


class KeyMoment(_Model):
    t: Seconds
    type: MomentType
    note: str


class Models(_Model):
    asr: str
    llm: str
    tone: str


class Quote(_Model):
    turn: Count  # index into Insights.turns
    words: WordsText


class Finding(_Model):
    evidence: Evidence
    quotes: Annotated[list[Quote], Field(max_length=MAX_QUOTES)]


class ReasonFinding(Finding):
    category: ReasonCategory | None
    text: NoteText


class OutcomeFinding(Finding):
    value: Outcome | None


class NextStepFinding(Finding):
    text: NoteText


class MomentFinding(Finding):
    t: Seconds | None
    type: MomentType
    note: NoteText


class ScoreFinding(Finding):
    item: NoteText
    answer: Answer | None


class Findings(_Model):
    reason: ReasonFinding
    outcome: OutcomeFinding
    next_steps: Annotated[list[NextStepFinding], Field(max_length=MAX_FINDINGS)]
    key_moments: Annotated[list[MomentFinding], Field(max_length=MAX_FINDINGS)]
    scorecard: Annotated[list[ScoreFinding], Field(max_length=MAX_FINDINGS)]
    failed_steps: Annotated[list[StepName], Field(max_length=7)]
    needs_review: Annotated[list[ReviewReason], Field(max_length=8)]


# The optional second model's review of the findings (JUDGE_MODEL).
JudgeTarget = Annotated[
    str, Field(pattern=r"^(summary|reason|outcome|trajectory|(next_step|key_moment|scorecard):\d{1,2})$")
]


class JudgeVerdict(_Model):
    target: JudgeTarget  # index = position in the matching findings list
    verdict: Literal["agree", "disagree", "unsure"]
    why: Annotated[str, Field(max_length=MAX_NOTE)]


class Judge(_Model):
    model: Annotated[str, Field(max_length=MAX_WHY)]
    status: Literal["ok", "failed"]
    verdicts: Annotated[list[JudgeVerdict], Field(max_length=64)]


class Insights(_Model):
    call_uuid: CallUuid
    source: Source
    summary: str | None
    reason: str
    outcome: Outcome | None
    next_steps: list[str]
    caller_sentiment: CallerSentiment
    caller_tone: CallerTone
    agent_tone: AgentTone
    tone_text_mismatches: list[ToneTextMismatch]
    key_moments: list[KeyMoment]
    turns: list[Turn]
    models: Models
    processing_ms: Count
    findings: Findings | None = None  # None: analysed before findings existed
    # Left out when None, so files and API responses do not change while the judge is off.
    judge: Judge | None = Field(default=None, exclude_if=lambda v: v is None)


# trace.json and trace-failed.json (insights-worker): one record per step attempt.
class QuoteCheck(_Model):
    turn: Annotated[str, Field(max_length=MAX_TURN_ID)]  # the id the model gave, which may not exist
    words: WordsText
    ok: bool
    why: Annotated[str, Field(max_length=MAX_WHY)] | None


class TraceRecord(_Model):
    step: TraceStep
    attempt: Annotated[int, Field(ge=1, le=2)]
    model: Annotated[str, Field(max_length=MAX_WHY)]
    prompt: Annotated[list[dict[str, TraceText]], Field(max_length=MAX_PROMPT_MESSAGES)] | None
    reply: TraceText | None
    parsed: Annotated[dict[str, Any], Field(max_length=50)] | None  # nested values: capped by TraceLog
    started_at: AwareDatetime
    duration_ms: Count
    prompt_tokens: Count | None
    reply_tokens: Count | None
    quote_checks: Annotated[list[QuoteCheck], Field(max_length=MAX_QUOTE_CHECKS)]
    counts: dict[str, Count]
    error: Annotated[str, Field(max_length=MAX_ERROR)] | None


class Trace(_Model):
    call_uuid: CallUuid
    started_at: AwareDatetime
    result: Literal["ready", "failed"]
    records: Annotated[list[TraceRecord], Field(max_length=MAX_TRACE_RECORDS)]


# quality.json (insights-worker) and rtp-<leg>.json (rec-controller); docs/QUALITY.md.
Dbfs = Annotated[float, Field(ge=-100, le=0)]
QualityFlag = Literal["no_signal", "low_level", "high_level", "clipping", "noisy"]


class ChannelQuality(_Model):
    speech_s: Seconds
    speech_level_dbfs: Dbfs | None
    peak_dbfs: Dbfs | None
    noise_floor_dbfs: Dbfs | None
    clipped_samples: Count
    clipped_share: Annotated[float, Field(ge=0, le=1)] | None
    flags: list[QualityFlag]


class Span(_Model):
    t: Seconds
    len_s: Seconds


class AudioQuality(_Model):
    caller: ChannelQuality
    agent: ChannelQuality
    long_silences: Annotated[list[Span], Field(max_length=50)]
    long_silence_s: Seconds
    talk_over_count: Count
    talk_over_s: Seconds


# The rtp_audio_<name> channel variables of FreeSWITCH v1.11.4 (switch_core_media.c set_stats).
RtpStatName = Literal[
    "in_raw_bytes", "in_media_bytes", "in_packet_count", "in_media_packet_count", "in_skip_packet_count",
    "in_jitter_packet_count", "in_dtmf_packet_count", "in_cng_packet_count", "in_flush_packet_count",
    "in_largest_jb_size", "in_jitter_min_variance", "in_jitter_max_variance", "in_jitter_loss_rate",
    "in_jitter_burst_rate", "in_mean_interval", "in_flaw_total", "in_quality_percentage", "in_mos",
]  # fmt: skip
RtpStats = dict[RtpStatName, Annotated[float, Field(ge=0)]]


class LegRtp(_Model):
    """rtp-<caller|agent>.json. flaws_verified false: flaws, quality and MOS may be FreeSWITCH defaults."""

    stats: RtpStats
    answered_s: Seconds
    flaws_verified: StrictBool


class _CallStarted(_Model):
    source: Source
    caller: str
    callee: str
    started_at: AwareDatetime


class _Utterance(_Model):
    turn_id: int
    speaker: Speaker
    t: Seconds
    end: Seconds
    text: str


class _TurnScored(_Model):
    turn_id: int
    sentiment: Score
    label: SentimentLabel
    tone: Tone
    tone_conf: Annotated[float, Field(ge=0, le=1)]


class _SummaryUpdated(_Model):
    summary: str


class _CallEnded(_Model):
    ended_at: AwareDatetime
    duration_s: Seconds


class _InsightsReady(_Model):
    pass


class _InsightsFailed(_Model):
    reason: str


EventType = Literal[
    "call_started",
    "utterance",
    "turn_scored",
    "summary_updated",
    "call_ended",
    "insights_ready",
    "insights_failed",
]
_EVENT_DATA: dict[str, type[_Model]] = {
    "call_started": _CallStarted,
    "utterance": _Utterance,
    "turn_scored": _TurnScored,
    "summary_updated": _SummaryUpdated,
    "call_ended": _CallEnded,
    "insights_ready": _InsightsReady,
    "insights_failed": _InsightsFailed,
}


class Event(_Model):
    """Body of POST /internal/events and of WS /api/live. `data` is validated per `type`."""

    type: EventType
    call_uuid: CallUuid
    at: AwareDatetime
    data: dict[str, Any]

    @model_validator(mode="after")
    def _check_data(self) -> "Event":
        self.data = _EVENT_DATA[self.type].model_validate(self.data).model_dump(mode="json")
        return self


ScenarioId = Annotated[str, Field(pattern=rf"^{SCENARIO_ID_PATTERN}$", max_length=64)]
VoiceName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")]


class Expected(_Model):
    outcome: Outcome
    trajectory: Trajectory


class Voices(_Model):
    caller: VoiceName
    agent: VoiceName


class ScenarioTurn(_Model):
    speaker: Speaker
    text: Annotated[str, Field(min_length=1, max_length=1000)]
    pause_after_ms: Annotated[int, Field(ge=0, le=15000)] = 300


class Scenario(_Model):
    id: ScenarioId
    title: str
    description: str
    expected: Expected
    voices: Voices
    turns: Annotated[list[ScenarioTurn], Field(min_length=1, max_length=100)]
