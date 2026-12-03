"""Wiring check against fake `insights` modules shaped like the signatures assumed from CONTRACTS.md."""

import asyncio
import json
import ssl
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
from tap_fakes import UUID, FakeStorage, call_prefix
from tap_receiver import __main__ as app
from tap_receiver.events import EventPoster


def fake_insights(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    def context(*, certfile: Path, keyfile: Path, cafile: Path) -> ssl.SSLContext:
        return ssl.create_default_context()

    modules: dict[str, dict[str, Any]] = {
        "storage": {"LocalStorage": lambda path: FakeStorage(path), "call_prefix": call_prefix},
        "logging": {"setup": lambda service: None},
        "tls": {"server_context": context, "client_context": context},
        "clients": {"transcribe": None, "chat_json": None},
        "tone": {"classify": None},
        "vad": {"Segmenter": object},
        "redact": {"redact": lambda text: "redacted"},
    }
    for name, attrs in modules.items():
        module = ModuleType(f"insights.{name}")
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, f"insights.{name}", module)


def test_build_reads_secrets_and_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_insights(monkeypatch, tmp_path)
    (tmp_path / "audio_tap_token").write_text("secret\n")
    env = {"DATA_DIR": str(tmp_path), "API_INTERNAL_URL": "https://api:8200", "LIVE_MAX_CALLS": "3"}
    tap, analyzer, ssl_context = app.build(env, tmp_path)
    assert analyzer.max_calls == 3
    assert analyzer.redact("x") == "redacted"
    assert app.build({**env, "PII_REDACTION": "off"}, tmp_path)[1].redact("x") == "x"


def test_empty_token_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fake_insights(monkeypatch, tmp_path)
    (tmp_path / "audio_tap_token").write_text("\n")
    with pytest.raises(ValueError):
        app.build({"API_INTERNAL_URL": "https://api:8200"}, tmp_path)


def test_event_post_shape_and_failures_swallowed() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) > 1:
            raise httpx.ConnectError("api down")
        return httpx.Response(204)

    async def main() -> None:
        async with httpx.AsyncClient(
            base_url="https://api:8200", transport=httpx.MockTransport(handler)
        ) as client:
            poster = EventPoster(client, now=lambda: datetime(2026, 12, 2, tzinfo=UTC))
            await poster("utterance", UUID, {"turn_id": 1})
            await poster("utterance", UUID, {"turn_id": 2})

    asyncio.run(main())
    assert seen[0].url.path == "/internal/events"
    assert json.loads(seen[0].content) == {
        "type": "utterance",
        "call_uuid": UUID,
        "at": "2026-12-02T00:00:00+00:00",
        "data": {"turn_id": 1},
    }
