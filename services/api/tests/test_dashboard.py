import json
from typing import Any

from api import dashboard
from api.db import Call
from api.models import Bar, DayPoint, ScoreBar
from insights.analysis import SCORECARD

LABELS = {i.id: i.label for i in SCORECARD}


def row(n: int, **over: Any) -> Call:
    fields: dict[str, Any] = {
        "uuid": str(n), "started_at": "2026-12-02T10:00:00Z", "storage_prefix": "p", "status": "ready",
        "analysis_version": 2, "overall_sentiment": 0.0,
    }  # fmt: skip
    return Call(**{**fields, **over})


def card(**answers: str) -> str:
    cells = {}
    for item, value in answers.items():
        answer, _, evidence = value.partition(":")
        cells[item] = {"answer": None if answer == "failed" else answer, "evidence": evidence or answer}
    return json.dumps(cells)


def test_dashboard_counts() -> None:
    rows = [
        row(1, outcome="resolved", reason_category="billing", reason_evidence="quoted",
            outcome_evidence="quoted", needs_review=False, overall_sentiment=0.5),
        row(2, outcome="unresolved", reason_category="billing", reason_evidence="unsupported",
            outcome_evidence="unsupported", needs_review=True, overall_sentiment=-0.5),
        row(3, outcome=None, reason_category=None, reason_evidence="failed", outcome_evidence="failed",
            needs_review=True, overall_sentiment=0.3, started_at="2026-12-01T23:59:59Z"),
        row(4, outcome="resolved", analysis_version=None, overall_sentiment=-1.0),
    ]  # fmt: skip
    d = dashboard.build(rows, LABELS)
    assert d.calls == 4 and d.needs_review == 2 and d.not_categorised == 1 and d.unknown_outcomes == 1
    assert d.resolved_share == 2 / 3 and d.outcomes_known == 3
    assert d.reasons == [Bar(key="billing", count=2, unsupported=1)]
    assert d.outcomes == [
        Bar(key="resolved", count=2, unsupported=0), Bar(key="unresolved", count=1, unsupported=1)
    ]  # fmt: skip
    assert d.sentiment_calls == 3 and d.average_sentiment is not None
    assert abs(d.average_sentiment - 0.1) < 1e-9
    assert d.sentiment_by_day == [
        DayPoint(day="2026-12-01", average=0.3, calls=1), DayPoint(day="2026-12-02", average=0.0, calls=2)
    ]  # fmt: skip


def test_an_older_worker_result_is_not_categorised() -> None:
    d = dashboard.build([row(1, analysis_version=1, outcome="resolved")], LABELS)
    assert d.not_categorised == 1 and d.sentiment_calls == 0 and d.outcomes_known == 1


def test_scorecard_rate_ignores_not_applicable_and_failed() -> None:
    rows = [
        row(1, scorecard=card(identity_checked="yes:quoted", empathy_shown="not_applicable")),
        row(2, scorecard=card(identity_checked="yes:unsupported", empathy_shown="failed")),
        row(3, scorecard=card(identity_checked="not_found")),
        row(4, scorecard=card(identity_checked="failed", gone_item="yes:quoted")),
        row(5, analysis_version=1, scorecard=card(identity_checked="not_found")),
    ]
    bars = dashboard.build(rows, LABELS).scorecard
    assert [b.item for b in bars] == list(LABELS)
    assert bars[0] == ScoreBar(
        item="identity_checked", label="Identity checked", passed=2, missed=1, unsupported=1, rate=2 / 3
    )
    empathy = bars[-1]
    assert (empathy.passed, empathy.missed, empathy.rate) == (0, 0, None)


def test_no_calls_gives_no_shares() -> None:
    d = dashboard.build([], LABELS)
    assert (d.calls, d.resolved_share, d.average_sentiment, d.reasons, d.outcomes) == (0, None, None, [], [])
    assert d.sentiment_by_day == [] and all(b.rate is None for b in d.scorecard)


def test_a_scorecard_cell_without_evidence_still_counts() -> None:
    cell = json.dumps({"identity_checked": {"answer": "yes"}})
    bar = dashboard.build([row(1, scorecard=cell)], LABELS).scorecard[0]
    assert (bar.passed, bar.unsupported) == (1, 0)


def test_dashboard_route_needs_a_session_and_counts_every_call(env: Any) -> None:
    assert env.public.get("/api/dashboard").status_code == 401
    env.login()
    env.start()  # in progress
    failed = env.UUID.replace("0b6f9a52", "ffffffff")
    assert env.event("insights_failed", {"reason": "x"}, uuid=failed) == 204
    body = env.public.get("/api/dashboard").json()
    assert (body["calls"], body["not_categorised"], body["unknown_outcomes"]) == (2, 0, 0)
    assert env.put(analysis_version=2, reason_category="fraud", reason_evidence="quoted") == 204
    body = env.public.get("/api/dashboard").json()
    assert body["calls"] == 2 and body["reasons"] == [{"key": "fraud", "count": 1, "unsupported": 0}]
