import ssl
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient
from insights import logging, tls
from scenario_runner import __main__, esl, render, runner
from scenario_runner.app import app

SCENARIOS = Path(__file__).parents[3] / "scenarios"
UUID = "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    monkeypatch.setenv("SCENARIOS_DIR", str(SCENARIOS))
    monkeypatch.setenv("SCENARIOS_BUILD_DIR", str(tmp_path))
    monkeypatch.delenv("ESL_PORT", raising=False)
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
        assert kw["password"] == "pw" and kw["host"] == "freeswitch" and kw["port"] == 8023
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


@pytest.mark.parametrize("what", ["secret", "directory", "piper"])
def test_setup_faults_are_not_reported_as_unknown_scenario(
    env: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, what: str
) -> None:
    def no_piper(*a: object, **k: object) -> None:
        raise subprocess.CalledProcessError(1, ["python", "-m", "piper"])

    if what == "secret":
        monkeypatch.setattr(runner, "ESL_PASSWORD_FILE", tmp_path / "absent")
    elif what == "directory":
        monkeypatch.setenv("SCENARIOS_DIR", str(tmp_path / "absent"))
    else:
        monkeypatch.setattr(render, "render", no_piper)
    response = TestClient(app).post("/run/ivr-loop")
    assert response.status_code == 500
    assert response.json() == {"detail": "scenario runner is misconfigured"}


def test_entrypoint_only_admits_api(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(sys, "argv", ["scenario_runner", "serve"])
    monkeypatch.setattr(logging, "setup", lambda service: None)
    monkeypatch.setattr(tls, "allowlist_protocol", lambda names: ("allow", frozenset(names)))
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(kw))
    monkeypatch.setattr(runner, "render_all", lambda: None)
    __main__.main()
    assert seen["http"] == ("allow", {"api"})
    assert seen["ssl_cert_reqs"] == ssl.CERT_REQUIRED


def test_serve_renders_every_scenario_before_listening(
    env: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "scenarios"
    source.mkdir()
    (source / "ivr-loop.yaml").write_text((SCENARIOS / "ivr-loop.yaml").read_text())
    (source / "broken.yaml").write_text("{not yaml")
    monkeypatch.setenv("SCENARIOS_DIR", str(source))
    monkeypatch.setattr(sys, "argv", ["scenario_runner", "serve"])
    monkeypatch.setattr(logging, "setup", lambda service: None)
    monkeypatch.setattr(tls, "allowlist_protocol", lambda names: None)
    rendered: list[int] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: rendered.append(len(env)))
    __main__.main()
    assert rendered == [1]  # the good one is done before listening; the broken one did not stop it
