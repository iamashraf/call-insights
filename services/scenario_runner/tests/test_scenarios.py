from pathlib import Path

import pytest
from scenario_runner.library import UnknownScenario, load

SCENARIOS = Path(__file__).parents[3] / "scenarios"
EXPECTED = {  # amendment 10 and spec B.6.8
    "billing-dispute": ("resolved", "improved"),
    "password-reset": ("resolved", "flat"),
    "cancel-service": ("unresolved", "worsened"),
    "fraud-alert": ("resolved", "improved"),
    "late-delivery-sarcastic": ("escalated", "worsened"),
    "ivr-loop": ("resolved", "worsened"),
}


def test_exactly_the_six() -> None:
    assert {p.stem for p in SCENARIOS.glob("*.yaml")} == set(EXPECTED)


@pytest.mark.parametrize("name", EXPECTED)
def test_scenario(name: str) -> None:
    s = load(SCENARIOS, name)
    assert (s.expected.outcome, s.expected.trajectory) == EXPECTED[name]
    words = sum(len(t.text.split()) for t in s.turns)
    pauses = sum(t.pause_after_ms for t in s.turns) / 1000
    # Calibrated against a real Piper render (95-107 s per scenario, about 2.9 words per second).
    assert 70 <= 1 + words / 2.9 + pauses <= 115, words
    assert {t.speaker for t in s.turns} == {"caller", "agent"}


@pytest.mark.parametrize("bad", ["../x", "a b", "x}", ""])
def test_load_rejects_invalid_ids(bad: str) -> None:
    with pytest.raises(ValueError):
        load(SCENARIOS, bad)


def test_unknown_scenario_is_distinct_from_a_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(UnknownScenario):
        load(SCENARIOS, "nope")
    with pytest.raises(FileNotFoundError):
        load(tmp_path / "not-mounted", "nope")


def test_load_rejects_id_file_mismatch(tmp_path: Path) -> None:
    (tmp_path / "other.yaml").write_text((SCENARIOS / "ivr-loop.yaml").read_text())
    with pytest.raises(ValueError):
        load(tmp_path, "other")
