"""Shapes of everything that crosses a network boundary."""

from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

UUID_PATTERN = r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$"


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


Time = Annotated[datetime, AfterValidator(_utc)]
Uuid = Annotated[str, Field(pattern=UUID_PATTERN)]
Short = Annotated[str, Field(max_length=200)]
Party = Annotated[str, Field(max_length=256)]  # rec-controller truncates caller and callee here
Text = Annotated[str, Field(max_length=8000)]
Seconds = Annotated[float, Field(ge=0, le=86400)]
Score = Annotated[float, Field(ge=-1, le=1)]
Confidence = Annotated[float, Field(ge=0, le=1)]
TurnId = int | Annotated[str, Field(max_length=64)]


class In(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)


class CallStarted(In):
    source: Short
    caller: Party
    callee: Party
    started_at: Time


class Utterance(In):
    turn_id: TurnId
    speaker: Literal["caller", "agent"]
    t: Seconds
    end: Seconds
    text: Text


class TurnScored(In):
    turn_id: TurnId
    sentiment: Score
    label: Short
    tone: Short
    tone_conf: Confidence


class SummaryUpdated(In):
    summary: Text


class CallEnded(In):
    ended_at: Time
    duration_s: Seconds


class Empty(In):
    pass


class Failed(In):
    reason: Text


class Envelope(In):
    call_uuid: Uuid
    at: Time


class CallStartedEvent(Envelope):
    type: Literal["call_started"]
    data: CallStarted


class UtteranceEvent(Envelope):
    type: Literal["utterance"]
    data: Utterance


class TurnScoredEvent(Envelope):
    type: Literal["turn_scored"]
    data: TurnScored


class SummaryUpdatedEvent(Envelope):
    type: Literal["summary_updated"]
    data: SummaryUpdated


class CallEndedEvent(Envelope):
    type: Literal["call_ended"]
    data: CallEnded


class InsightsReadyEvent(Envelope):
    type: Literal["insights_ready"]
    data: Empty


class InsightsFailedEvent(Envelope):
    type: Literal["insights_failed"]
    data: Failed


Event = Annotated[
    CallStartedEvent
    | UtteranceEvent
    | TurnScoredEvent
    | SummaryUpdatedEvent
    | CallEndedEvent
    | InsightsReadyEvent
    | InsightsFailedEvent,
    Field(discriminator="type"),
]


# The api's own copies of insights.schemas; tests/test_contracts.py checks they stay equal.
Outcome = Literal["resolved", "unresolved", "escalated", "abandoned"]
Trajectory = Literal["improved", "worsened", "flat"]
ReasonCategory = Literal[
    "billing", "delivery", "account_access", "cancellation", "fraud", "technical_fault", "other"
]
Evidence = Literal["quoted", "unsupported", "no_line", "not_found", "not_applicable", "failed"]
Answer = Literal["yes", "not_found", "not_applicable"]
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
ScorecardId = Annotated[str, Field(pattern=r"^[a-z_]{1,40}$")]


class ScoreCell(In):
    answer: Answer | None
    evidence: Evidence


class CallResult(In):
    outcome: Outcome | None  # None: the outcome step failed, so it is unknown
    overall_sentiment: Score
    dominant_tone: Short
    summary_short: Text
    storage_prefix: Short
    # Optional, so a body from an older worker still validates.
    analysis_version: Literal[1, 2] = 1
    reason_category: ReasonCategory | None = None
    reason_evidence: Evidence | None = None
    outcome_evidence: Evidence | None = None
    needs_review: Annotated[list[ReviewReason], Field(max_length=8)] | None = None
    scorecard: Annotated[dict[ScorecardId, ScoreCell], Field(max_length=20)] | None = None
    trajectory: Trajectory | None = None


class Metadata(In):
    """The part of metadata.json the api needs."""

    source: Short
    caller: Party
    callee: Party
    started_at: Time
    duration_s: Seconds


class Login(In):
    password: Annotated[str, Field(max_length=256)]


class CallItem(BaseModel):
    uuid: str
    source: str
    caller: str
    callee: str
    started_at: str
    duration: float | None
    status: str
    outcome: str | None
    overall_sentiment: float | None
    dominant_tone: str | None
    summary_short: str | None
    reason_category: str | None
    needs_review: bool | None
    analysis_version: int | None


class CallFilter(In):
    """Query parameters of GET /api/calls, one per thing the dashboard can be clicked on."""

    needs_review: bool | None = None
    reason: ReasonCategory | None = None
    outcome: Outcome | None = None
    day: date | None = None  # UTC day of started_at, scored calls only
    scorecard_missed: str | None = None  # the route checks it is a known item id


class Bar(BaseModel):
    key: str
    count: int
    unsupported: int


class DayPoint(BaseModel):
    day: str
    average: float
    calls: int


class ScoreBar(BaseModel):
    item: str
    label: str
    passed: int
    missed: int
    unsupported: int
    rate: float | None


class Dashboard(BaseModel):
    """`calls` is every call, the rest ready calls. A share or average with nothing to count is None."""

    calls: int
    needs_review: int
    resolved_share: float | None
    outcomes_known: int
    average_sentiment: float | None
    sentiment_calls: int
    not_categorised: int
    unknown_outcomes: int
    reasons: list[Bar]
    outcomes: list[Bar]
    sentiment_by_day: list[DayPoint]
    scorecard: list[ScoreBar]


class TraceResponse(BaseModel):
    trace: dict[str, Any] | None
    failed_trace: dict[str, Any] | None


class LiveTurn(BaseModel):
    turn_id: str
    t: float
    end: float
    speaker: str
    text: str
    sentiment: float | None
    label: str | None
    tone: str | None
    tone_conf: float | None


class Network(BaseModel):
    caller: dict[str, Any] | None
    agent: dict[str, Any] | None


class Quality(BaseModel):
    """None wherever the file is missing or unreadable: unavailable, never zero."""

    network: Network
    audio: dict[str, Any] | None


class CallDetail(BaseModel):
    call: CallItem
    insights: dict[str, Any] | None
    live_turns: list[LiveTurn]
    summary: str | None
    quality: Quality


class Expected(In):
    outcome: Short
    trajectory: Short


class ScenarioCard(In):
    id: Annotated[str, Field(pattern=r"^[a-z0-9-]{1,64}$")]
    title: Short
    description: Text = ""
    expected: Expected
