"""Sentiment accuracy of the configured model on a labelled set: `python -m insights_worker.evaluate <file>`.

Prompts are tuned on tuning.jsonl only, so the misses of holdout.jsonl are never printed.
"""

import asyncio
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from insights.schemas import SentimentLabel, Speaker
from pydantic import BaseModel

from insights_worker import pipeline, steps
from insights_worker.trace import TraceLog


class EvalTurn(BaseModel):
    speaker: Speaker
    text: str
    expected: SentimentLabel | None = None


class EvalCall(BaseModel):
    id: str
    turns: list[EvalTurn]


@dataclass
class Report:
    turns_ok: int
    turns_total: int
    accuracy: float
    misses: list[tuple[str, int, SentimentLabel, SentimentLabel]]  # call id, turn index, expected, got


def load(path: Path) -> list[EvalCall]:
    return [EvalCall.model_validate_json(line) for line in path.read_text().splitlines() if line.strip()]


def score(calls: list[EvalCall], scores: dict[str, list[float] | None]) -> Report:
    """Labelled caller turns only. A failed call (None) counts all of them wrong."""
    ok = total = 0
    misses: list[tuple[str, int, SentimentLabel, SentimentLabel]] = []
    for call in calls:
        got = scores[call.id]
        for i, turn in enumerate(call.turns):
            if turn.speaker != "caller" or turn.expected is None:
                continue
            total += 1
            if got is None:
                continue
            label = pipeline._label(got[i])
            if label == turn.expected:
                ok += 1
            else:
                misses.append((call.id, i, turn.expected, label))
    return Report(ok, total, ok / total if total else 0.0, misses)


async def _run(calls: list[EvalCall]) -> dict[str, list[float] | None]:
    """The sentiment step, one call at a time (shared GPU). Tone is unknown: the sets are text only."""
    scores: dict[str, list[float] | None] = {}
    for call in calls:
        transcript = [
            {"id": f"t{i}", "speaker": t.speaker, "tone": "unknown", "text": t.text}
            for i, t in enumerate(call.turns)
        ]
        started = time.monotonic()
        try:
            scores[call.id] = await steps.sentiment(transcript, TraceLog(call.id))
        except steps.StepFailed:
            scores[call.id] = None
        done = "failed" if scores[call.id] is None else "ok"
        print(f"{call.id}: {done}, {time.monotonic() - started:.1f}s", flush=True)
    return scores


def main(argv: list[str]) -> None:
    path = Path(argv[0])
    calls = load(path)
    print(f"model: {os.environ['OLLAMA_MODEL']}", flush=True)
    started = time.monotonic()
    scores = asyncio.run(_run(calls))
    seconds = (time.monotonic() - started) / max(len(calls), 1)
    failed = [call_id for call_id, got in scores.items() if got is None]
    if calls and len(failed) == len(calls):
        sys.exit(f"all {len(calls)} calls failed, so there is no score. Is the model reachable?")
    report = score(calls, scores)
    print(f"accuracy: {report.accuracy:.1%} ({report.turns_ok}/{report.turns_total} turns)")
    print(f"failed calls: {len(failed)}" + (f" ({', '.join(failed)})" if failed else ""))
    print(f"seconds per call: {seconds:.1f}")
    if path.name != "holdout.jsonl":
        for call_id, i, expected, got_label in report.misses:
            print(f"{call_id} t{i}: expected {expected}, got {got_label}")


if __name__ == "__main__":
    main(sys.argv[1:])
