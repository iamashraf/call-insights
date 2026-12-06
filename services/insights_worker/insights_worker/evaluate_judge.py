"""What the judge model catches on planted errors: `python -m insights_worker.evaluate_judge <file>`.

Prints case ids and targets only, never transcript or model text.
"""

import asyncio
import os
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from insights.schemas import Insights, Judge
from pydantic import BaseModel, ConfigDict

from insights_worker.trace import TraceLog

JudgeFn = Callable[[Insights, str, TraceLog], Awaitable[Judge]]


class JudgeCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    insights: Insights
    planted: list[str]  # targets that are wrong; every other target is correct


@dataclass
class Report:
    caught: int
    planted: int
    false_alarms: int
    correct: int
    failed: int
    missed: list[tuple[str, str]]  # case id, target
    alarms: list[tuple[str, str]]


def load(path: Path) -> list[JudgeCase]:
    return [JudgeCase.model_validate_json(line) for line in path.read_text().splitlines() if line.strip()]


def targets(result: Insights) -> list[str]:
    """Everything in one analysis that can get a verdict."""
    found = ["summary"] if result.summary else []
    found += ["reason", "outcome", "trajectory"]
    if f := result.findings:
        sizes = {"next_step": len(f.next_steps), "key_moment": len(f.key_moments)}
        sizes["scorecard"] = len(f.scorecard)
        found += [f"{name}:{i}" for name, n in sizes.items() for i in range(n)]
    return found


def score(cases: list[JudgeCase], judged: dict[str, Judge]) -> Report:
    """Only `disagree` flags an item. A failed call flags nothing.

    The totals come from the set, not the replies, so runs stay comparable.
    """
    r = Report(0, 0, 0, 0, 0, [], [])
    for case in cases:
        got = judged[case.id]
        flagged: set[str] = set()
        if got.status == "failed":
            r.failed += 1
        else:
            flagged = {v.target for v in got.verdicts if v.verdict == "disagree"}
        for target in targets(case.insights):
            if target in case.planted:
                r.planted += 1
                if target in flagged:
                    r.caught += 1
                else:
                    r.missed.append((case.id, target))
            else:
                r.correct += 1
                if target in flagged:
                    r.false_alarms += 1
                    r.alarms.append((case.id, target))
    return r


async def _run(cases: list[JudgeCase], judge: JudgeFn, model: str) -> dict[str, Judge]:
    """One call at a time (shared GPU)."""
    judged: dict[str, Judge] = {}
    for case in cases:
        started = time.monotonic()
        judged[case.id] = await judge(case.insights, model, TraceLog(case.id))
        print(f"{case.id}: {judged[case.id].status}, {time.monotonic() - started:.1f}s", flush=True)
    return judged


def main(argv: list[str]) -> None:
    from insights_worker.judge import judge

    cases = load(Path(argv[0]))
    model = os.environ["JUDGE_MODEL"]
    print(f"model: {model}", flush=True)
    r = score(cases, asyncio.run(_run(cases, judge, model)))
    if cases and r.failed == len(cases):
        sys.exit(f"all {len(cases)} calls failed, so there is no score. Is the model reachable?")
    print(f"caught {r.caught}/{r.planted}, false alarms {r.false_alarms}/{r.correct}, failed {r.failed}")
    for case_id, target in r.missed:
        print(f"missed: {case_id} {target}")
    for case_id, target in r.alarms:
        print(f"false alarm: {case_id} {target}")


if __name__ == "__main__":
    main(sys.argv[1:])
