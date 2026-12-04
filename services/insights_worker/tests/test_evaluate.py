import json
from pathlib import Path

import pytest
from insights_worker import evaluate, steps
from insights_worker.evaluate import EvalCall, load, score
from insights_worker.trace import TraceLog

ROOT = Path(__file__).resolve().parents[3]


def call(call_id: str = "a") -> EvalCall:
    return EvalCall(
        id=call_id,
        turns=[
            {"speaker": "caller", "text": "x", "expected": "negative"},
            {"speaker": "agent", "text": "y"},
            {"speaker": "caller", "text": "z", "expected": "neutral"},
        ],
    )


def test_score_counts_only_labelled_caller_turns() -> None:
    r = score([call()], {"a": [-0.9, 0.5, 0.1]})
    assert (r.turns_ok, r.turns_total, r.accuracy, r.misses) == (2, 2, 1.0, [])


def test_miss_names_call_turn_expected_and_got() -> None:
    r = score([call()], {"a": [-0.9, 0.0, 0.8]})
    assert (r.turns_ok, r.misses) == (1, [("a", 2, "neutral", "positive")])


def test_failed_call_counts_all_its_turns_wrong() -> None:
    r = score([call("a"), call("b")], {"a": [-0.9, 0.5, 0.1], "b": None})
    assert (r.turns_ok, r.turns_total, r.accuracy, r.misses) == (2, 4, 0.5, [])


@pytest.mark.parametrize(("name", "shown"), [("holdout.jsonl", False), ("tuning.jsonl", True)])
def test_misses_are_printed_except_for_holdout(
    name: str,
    shown: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[dict[str, str]]] = []

    async def fake(transcript: list[dict[str, str]], log: TraceLog) -> list[float]:
        seen.append(transcript)
        if len(seen) == 2:
            raise steps.StepFailed("sentiment")
        return [0.9, 0.0, 0.0]  # turn 0 is a miss

    monkeypatch.setattr(steps, "sentiment", fake)
    monkeypatch.setenv("OLLAMA_MODEL", "llama-test")
    path = tmp_path / name  # synthetic: the real held-out turns never reach test output
    path.write_text("".join(json.dumps(call(i).model_dump()) + "\n" for i in ("a", "b")))

    evaluate.main([str(path)])

    out = capsys.readouterr().out
    assert seen[0][1] == {"id": "t1", "speaker": "agent", "tone": "unknown", "text": "y"}
    assert "model: llama-test" in out
    assert "accuracy: 25.0% (1/4 turns)" in out
    assert "failed calls: 1 (b)" in out
    assert "seconds per call:" in out
    assert ("a t0: expected negative, got positive" in out) is shown
    assert ("expected" in out) is shown


def test_eval_files_load() -> None:
    # Counts only in the assert, so a failure cannot dump held-out turns.
    counts = len(load(ROOT / "eval/tuning.jsonl")), len(load(ROOT / "eval/holdout.jsonl"))
    assert counts == (30, 20)


def test_every_call_failed_exits_non_zero_without_a_score(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail(transcript: list[dict[str, str]], log: TraceLog) -> list[float]:
        raise steps.StepFailed("sentiment")

    monkeypatch.setattr(steps, "sentiment", fail)
    monkeypatch.setenv("OLLAMA_MODEL", "llama-test")
    path = tmp_path / "tuning.jsonl"
    path.write_text("".join(json.dumps(call(i).model_dump()) + "\n" for i in ("a", "b")))

    with pytest.raises(SystemExit) as stopped:
        evaluate.main([str(path)])

    assert stopped.value.code == "all 2 calls failed, so there is no score. Is the model reachable?"
    assert "accuracy" not in capsys.readouterr().out
