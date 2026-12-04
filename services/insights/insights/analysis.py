"""What a call is judged against: the sentiment definition, reason categories and scorecard."""

from dataclasses import dataclass

from insights.schemas import ReasonCategory

SENTIMENT_DEFINITION = """\
- Neutral: a caller calmly stating a problem or asking a question.
- Negative: only frustration, upset or dissatisfaction, including sarcasm and polite anger.
- Positive: only satisfaction, relief or warmth.
- A bare "okay, thanks" is neutral."""

REASON_CATEGORIES: dict[ReasonCategory, str] = {
    "billing": "Billing",
    "delivery": "Delivery",
    "account_access": "Account access",
    "cancellation": "Cancellation",
    "fraud": "Fraud",
    "technical_fault": "Technical fault",
    "other": "Other",
}


@dataclass(frozen=True)
class ScorecardItem:
    id: str
    label: str
    question: str


SCORECARD: tuple[ScorecardItem, ...] = (
    ScorecardItem("identity_checked", "Identity checked", "Did the agent check the caller's identity?"),
    ScorecardItem(
        "problem_confirmed", "Problem confirmed", "Did the agent confirm what the caller's problem was?"
    ),
    ScorecardItem(
        "next_step_given", "Clear next step given", "Did the agent give the caller a clear next step?"
    ),
    ScorecardItem(
        "empathy_shown",
        "Empathy shown",
        "If the caller was upset, did the agent show empathy? "
        "Answer not applicable if the caller was never upset.",
    ),
)
