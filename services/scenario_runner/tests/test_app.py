from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from insights import tls
from scenario_runner import esl, render, runner
from scenario_runner.app import app

SCENARIOS = Path(__file__).parents[3] / "scenarios"
UUID = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    monkeypatch.setenv("SCENARIOS_DIR", str(SCENARIOS))
    monkeypatch.setenv("SCENARIOS_BUILD_DIR", str(tmp_path))
    secret = tmp_path / "esl_password"
    secret.write_text("pw\n")
    monkeypatch.setattr(runner, "ESL_PASSWORD_FILE", secret)
    monkeypatch.setattr(tls, "client_context", lambda: None)
    renders: list[str] = []

    def fake_render(scenario: object, out: Path, synth: object = None) -> None:
        renders.append("r")
        d = out / scenario.id  # type: ignore[attr-defined]
        d.mkdir(exist_ok=True)
        (d / "caller.wav").write_bytes(b"x")
        (d / "agent.wav").write_bytes(b"x")

    async def originate(scenario_id: str, playback: str, **kw: object) -> str:
        assert playback == f"/scenarios/{scenario_id}/caller.wav"
        assert kw["password"] == "pw" and kw["host"] == "freeswitch" and kw["port"] == 8022
        return UUID

    monkeypatch.setattr(render, "render", fake_render)
    monkeypatch.setattr(esl, "originate_scenario", originate)
    return renders


def test_run_renders_once(env: list[str]) -> None:
    client = TestClient(app)
    for _ in range(2):
        assert client.post("/run/ivr-loop").json() == {"call_uuid": UUID}
    assert env == ["r"]


def test_unknown_and_hostile_ids(env: list[str]) -> None:
    client = TestClient(app)
    assert client.post("/run/nope").status_code == 404
    assert client.post("/run/a%7Db").status_code == 422
    assert env == []


def test_switch_failure_is_502(env: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*a: object, **k: object) -> str:
        raise esl.EslError("-ERR USER_BUSY")

    monkeypatch.setattr(esl, "originate_scenario", fail)
    assert TestClient(app).post("/run/ivr-loop").status_code == 502
