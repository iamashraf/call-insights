import re
import sys
import types
from pathlib import Path

import pytest
from insights.analysis import SCORECARD
from insights.schemas import Insights, Judge, JudgeVerdict
from insights.storage import UUID_RE
from insights_worker import evaluate_judge, pipeline, quotes
from insights_worker.evaluate_judge import JudgeCase, load, score, targets
from insights_worker.trace import TraceLog

ROOT = Path(__file__).resolve().parents[3]
CASES = ROOT / "eval/judge.jsonl"


def first(case_id: str, planted: list[str]) -> JudgeCase:
    case = load(CASES)[0]
    return case.model_copy(update={"id": case_id, "planted": planted})


def judged(verdicts: dict[str, str], status: str = "ok") -> Judge:
    return Judge(
        model="fake",
        status=status,
        verdicts=[JudgeVerdict(target=t, verdict=v, why="SECRET why") for t, v in verdicts.items()],
    )


def test_score_counts_caught_and_false_alarms() -> None:
    case = first("a", ["summary", "reason", "outcome", "trajectory"])
    got = judged(
        {"summary": "disagree", "reason": "agree", "outcome": "unsure", "scorecard:0": "disagree",
         "scorecard:1": "unsure"}
    )  # fmt: skip

    r = score([case], {"a": got})

    n = len(targets(case.insights))
    assert (r.caught, r.planted, r.false_alarms, r.correct, r.failed) == (1, 4, 1, n - 4, 0)
    assert (r.skipped, r.unjudged, r.items) == (0, n - 5, n)
    assert r.missed == [("a", "reason"), ("a", "outcome"), ("a", "trajectory")]
    assert r.alarms == [("a", "scorecard:0")]


def test_failed_call_misses_its_planted_items_even_with_verdicts() -> None:
    case = first("a", ["outcome"])

    r = score([case], {"a": judged({"outcome": "disagree", "summary": "disagree"}, status="failed")})

    # Its correct items are no evidence either way, so they leave both denominators.
    assert (r.caught, r.planted, r.false_alarms, r.correct, r.failed) == (0, 1, 0, 0, 1)
    assert (r.skipped, r.unjudged, r.items) == (len(targets(case.insights)) - 1, 1, 1)


def test_load_rejects_duplicate_ids(tmp_path: Path) -> None:
    path = tmp_path / "judge.jsonl"
    path.write_text("".join(first(i, []).model_dump_json() + "\n" for i in ("a", "b", "a")))

    with pytest.raises(ValueError, match="duplicate case id: a"):
        load(path)


def run_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: dict[str, str]
) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []

    async def fake(result: Insights, model: str, log: TraceLog) -> Judge:
        seen.append((model, log.call_uuid))
        return judged({"outcome": "disagree", "summary": "disagree"}, status[log.call_uuid])

    path = tmp_path / "judge.jsonl"
    path.write_text("".join(first(i, ["outcome"]).model_dump_json() + "\n" for i in status))
    monkeypatch.setenv("JUDGE_MODEL", "judge-test")
    # main() imports insights_worker.judge only when it runs, so install the fake before.
    module = types.ModuleType("insights_worker.judge")
    module.judge = fake  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "insights_worker.judge", module)
    evaluate_judge.main([str(path)])
    return seen


def test_main_prints_counts_ids_and_targets_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = run_main(tmp_path, monkeypatch, {"a": "ok", "b": "failed"})

    out = capsys.readouterr().out
    n = len(targets(load(CASES)[0].insights))
    assert seen == [("judge-test", "a"), ("judge-test", "b")]
    assert "model: judge-test" in out
    # a: 2 verdicts of n items; b failed: n - 1 skipped, its planted item has no verdict.
    counts = f"caught 1/2, false alarms 1/{n - 1}, failed 1, skipped {n - 1}, no verdict {n - 1}/{n + 1}"
    assert counts in out.splitlines()
    assert "missed: b outcome" in out
    assert "false alarm: a summary" in out
    assert "SECRET" not in out
    assert load(CASES)[0].insights.turns[0].text not in out


def test_every_call_failed_exits_non_zero_without_a_score(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        run_main(tmp_path, monkeypatch, {"a": "failed", "b": "failed"})

    assert stopped.value.code == "all 2 calls failed, so there is no score. Is the model reachable?"
    assert "caught" not in capsys.readouterr().out


def test_case_file_is_valid() -> None:
    cases = load(CASES)  # validates every line against the schema
    assert sum(not c.planted for c in cases) >= 3  # clean controls
    planted = correct = 0
    for case in cases:
        result, findings = case.insights, case.insights.findings
        assert findings is not None and result.judge is None, case.id
        assert UUID_RE.fullmatch(result.call_uuid), case.id
        present = targets(result)
        assert len(set(case.planted)) == len(case.planted), case.id
        assert set(case.planted) <= set(present), case.id
        planted += len(case.planted)
        correct += len(present) - len(case.planted)

        # The case is what the worker would have published.
        assert result.summary, case.id
        assert (result.reason, result.outcome) == (findings.reason.text, findings.outcome.value), case.id
        assert result.next_steps == [s.text for s in findings.next_steps], case.id
        assert [(m.t, m.type, m.note) for m in result.key_moments] == [
            (m.t, m.type, m.note) for m in findings.key_moments
        ], case.id
        assert [s.item for s in findings.scorecard] == [i.id for i in SCORECARD], case.id
        assert all(t.label == pipeline._label(t.sentiment) for t in result.turns), case.id
        scores = [t.sentiment for t in result.turns if t.speaker == "caller"]
        assert result.caller_sentiment == pipeline.caller_sentiment(scores), case.id
        assert findings.needs_review == pipeline.needs_review(findings, result.caller_sentiment, []), case.id

        # Planted or not, every quote was really said, so the quote label gives nothing away.
        texts = [t.text for t in result.turns]
        for item in [findings.reason, findings.outcome, *findings.next_steps, *findings.key_moments,
                     *findings.scorecard]:  # fmt: skip
            assert all(quotes.check(f"t{q.turn}", q.words, texts).ok for q in item.quotes), case.id
            assert (item.evidence == "quoted") == bool(item.quotes), case.id
        for s in findings.scorecard:
            assert s.evidence == ("quoted" if s.answer == "yes" else s.answer), case.id
        for m in findings.key_moments:
            assert m.t == result.turns[m.quotes[0].turn].t, case.id
        # Nothing that looks like an account, card or phone number.
        assert not re.search(r"\d{5}", " ".join(texts)), case.id
    assert planted >= 12
    assert correct >= 30
    kinds = {p.split(":")[0] for c in cases for p in c.planted}
    assert kinds == {"summary", "reason", "outcome", "trajectory", "next_step", "key_moment", "scorecard"}


def test_targets_match_what_the_worker_offers() -> None:
    from insights_worker import judge

    case = first("a", [])
    f = case.insights.findings
    assert f is not None
    f.reason.category = None
    f.outcome.value = None
    f.scorecard[0].answer = None
    agent_only = [t for t in case.insights.turns if t.speaker == "agent"]
    result = case.insights.model_copy(update={"turns": agent_only})
    result.findings = f
    assert targets(result) == [i["target"] for i in judge._items(result)]
    assert "trajectory" not in targets(result) and "scorecard:0" not in targets(result)
