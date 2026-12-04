"""Counts for the dashboard. Pure: rows in, numbers out."""

import json
from collections import Counter

from api import models as m
from api.db import Call


def _bars(pairs: list[tuple[str, str | None]]) -> list[m.Bar]:
    """(key, evidence) per finding; the biggest bar first."""
    counts = Counter(key for key, _ in pairs)
    unsupported = Counter(key for key, evidence in pairs if evidence == "unsupported")
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [m.Bar(key=key, count=n, unsupported=unsupported[key]) for key, n in ordered]


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


# shortcut: aggregates every row in Python; move to SQL GROUP BY if calls reach tens of thousands.
def build(rows: list[Call], labels: dict[str, str]) -> m.Dashboard:
    v2 = [r for r in rows if r.analysis_version == 2]
    outcomes = [(r.outcome, r.outcome_evidence) for r in rows if r.outcome is not None]
    scored = [(r.started_at[:10], r.overall_sentiment) for r in v2 if r.overall_sentiment is not None]
    days: dict[str, list[float]] = {}
    for day, score in sorted(scored):
        days.setdefault(day, []).append(score)
    cards = [json.loads(r.scorecard) for r in v2 if r.scorecard]
    scorecard = []
    for item, label in labels.items():
        cells = [card[item] for card in cards if item in card]
        passed = sum(c["answer"] == "yes" for c in cells)
        missed = sum(c["answer"] == "not_found" for c in cells)
        scorecard.append(
            m.ScoreBar(
                item=item,
                label=label,
                passed=passed,
                missed=missed,
                unsupported=sum(c["answer"] == "yes" and c.get("evidence") == "unsupported" for c in cells),
                rate=passed / (passed + missed) if passed + missed else None,
            )
        )
    return m.Dashboard(
        calls=len(rows),
        needs_review=sum(bool(r.needs_review) for r in rows),
        resolved_share=_mean([float(outcome == "resolved") for outcome, _ in outcomes]),
        outcomes_known=len(outcomes),
        average_sentiment=_mean([score for _, score in scored]),
        sentiment_calls=len(scored),
        # An older worker's result is stored as version 1: no categories either.
        not_categorised=sum(r.status == "ready" and r.analysis_version != 2 for r in rows),
        unknown_outcomes=sum(r.status == "ready" and r.outcome is None for r in rows),
        reasons=_bars(
            [(r.reason_category, r.reason_evidence) for r in v2
             if r.reason_category is not None and r.reason_evidence != "failed"]
        ),  # fmt: skip
        outcomes=_bars(outcomes),
        sentiment_by_day=[
            m.DayPoint(day=day, average=sum(s) / len(s), calls=len(s)) for day, s in days.items()
        ],
        scorecard=scorecard,
    )
