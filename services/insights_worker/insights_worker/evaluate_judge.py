"""What the judge model catches on planted errors: `python -m insights_worker.evaluate_judge <file>`.

Prints case ids and targets only, never transcript or model text.
"""

import asyncio
import os
import sys
import time
from collections import Counter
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
    skipped: int  # correct items of failed calls
    unjudged: int  # items without a verdict, of the `items` not skipped
    items: int
    missed: list[tuple[str, str]]  # case id, target
    alarms: list[tuple[str, str]]


def load(path: Path) -> list[JudgeCase]:
    cases = [JudgeCase.model_validate_json(line) for line in path.read_text().splitlines() if line.strip()]
    twice = [case_id for case_id, n in Counter(c.id for c in cases).items() if n > 1]
    if twice:
        raise ValueError(f"duplicate case id: {', '.join(twice)}")
    return cases


def targets(result: Insights) -> list[str]:
    """Everything the worker offers the judge in one analysis (see judge._items)."""
    f = result.findings
    found = ["summary"] if result.summary is not None else []
    if f is None:
        return found
    found += ["reason"] if f.reason.category is not None else []
    found += ["outcome"] if f.outcome.value is not None else []
    found += ["trajectory"] if any(t.speaker == "caller" for t in result.turns) else []
    found += [f"next_step:{i}" for i in range(len(f.next_steps))]
    found += [f"key_moment:{i}" for i in range(len(f.key_moments))]
    found += [f"scorecard:{i}" for i, s in enumerate(f.scorecard) if s.answer is not None]
    return found


def score(cases: list[JudgeCase], judged: dict[str, Judge]) -> Report:
    """Only `disagree` flags an item. A failed call misses its planted items and skips its correct ones."""
    r = Report(0, 0, 0, 0, 0, 0, 0, 0, [], [])
    for case in cases:
        got = judged[case.id]
        failed = got.status == "failed"
        r.failed += failed
        verdicts = {} if failed else {v.target: v.verdict for v in got.verdicts}
        flagged = {target for target, verdict in verdicts.items() if verdict == "disagree"}
        for target in targets(case.insights):
            if failed and target not in case.planted:
                r.skipped += 1
                continue
            r.items += 1
            r.unjudged += target not in verdicts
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
    print(
        f"caught {r.caught}/{r.planted}, false alarms {r.false_alarms}/{r.correct}, failed {r.failed}, "
        f"skipped {r.skipped}, no verdict {r.unjudged}/{r.items}"
    )
    for case_id, target in r.missed:
        print(f"missed: {case_id} {target}")
    for case_id, target in r.alarms:
        print(f"false alarm: {case_id} {target}")


if __name__ == "__main__":
    main(sys.argv[1:])
