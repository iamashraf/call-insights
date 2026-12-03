"""Load scenarios/<id>.yaml. The id is checked before it touches a path or an ESL command."""

import re
from pathlib import Path

import yaml
from insights.schemas import SCENARIO_ID_PATTERN, Scenario


class UnknownScenario(Exception):
    pass


def valid_id(scenario_id: str) -> str:
    if len(scenario_id) > 64 or not re.fullmatch(SCENARIO_ID_PATTERN, scenario_id):
        raise ValueError("invalid scenario id")
    return scenario_id


def load(directory: Path, scenario_id: str) -> Scenario:
    path = directory / f"{valid_id(scenario_id)}.yaml"
    # A missing directory is a mount fault and stays a FileNotFoundError.
    if directory.is_dir() and not path.exists():
        raise UnknownScenario(scenario_id)
    scenario = Scenario.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    if scenario.id != scenario_id:
        raise ValueError("scenario id does not match its file name")
    return scenario
