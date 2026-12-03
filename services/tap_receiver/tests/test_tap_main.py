"""Wiring checks against the real `insights` package."""

import asyncio
import json
import os
import signal
import ssl
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import trustme
from insights import clients, tone, vad
from insights import logging as insights_logging
from tap_fakes import UUID
from tap_receiver import __main__ as app
from tap_receiver.events import EventPoster


def secrets(root: Path, bearer: str = "secret\n") -> Path:
    ca = trustme.CA()
    ca.cert_pem.write_to_path(root / "ca.crt")
    leaf = ca.issue_cert("tap-receiver")
    leaf.cert_chain_pems[0].write_to_path(root / "tls.crt")
    leaf.private_key_pem.write_to_path(root / "tls.key")
    (root / "audio_tap_token").write_text(bearer)
    return root


def test_build_wires_insights(tmp_path: Path) -> None:
    env = {"DATA_DIR": str(tmp_path), "API_INTERNAL_URL": "https://api:8200", "LIVE_MAX_CALLS": "3"}
    _, analyzer, ssl_context = app.build(env, secrets(tmp_path))
    assert analyzer.max_calls == 3
    assert analyzer.classify is tone.classify_async
    assert analyzer.transcribe is clients.transcribe
    assert analyzer.segmenter is vad.Segmenter
    assert ssl_context.verify_mode == ssl.CERT_REQUIRED


def test_empty_token_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        app.build({"API_INTERNAL_URL": "https://api:8200"}, secrets(tmp_path, "\n"))


@pytest.mark.parametrize("loads", [True, False])
def test_tone_is_warmed_at_start_without_holding_back_taps(
    monkeypatch: pytest.MonkeyPatch, loads: bool
) -> None:
    """The model takes minutes to load: the tap port must be open first, and a failure is not fatal."""
    order: list[str] = []

    class Tap:
        async def recover(self, root: Path) -> None:
            order.append("recover")

        async def serve(self, host: str | None, port: int, ssl_context: object) -> None:
            order.append("serve")

        async def close(self) -> None:
            order.append("close")

    class Analyzer:
        async def close(self) -> None:
            pass

    async def warm() -> None:
        order.append("warm")
        asyncio.get_running_loop().call_later(0.05, os.kill, os.getpid(), signal.SIGTERM)
        if not loads:
            raise ImportError("no funasr")

    monkeypatch.setattr(app, "build", lambda env, secrets: (Tap(), Analyzer(), None))
    monkeypatch.setattr(insights_logging, "setup", lambda service: None)
    monkeypatch.setattr(tone, "warm", warm)

    async def main() -> None:
        async with asyncio.timeout(5):
            await app.main()

    asyncio.run(main())
    assert order == ["recover", "serve", "warm", "close"]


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
