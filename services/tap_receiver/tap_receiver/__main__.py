"""Entrypoint, and the only module that touches the shared `insights` package."""

import asyncio
import importlib
import logging
import signal
import ssl
from collections.abc import Mapping
from os import environ
from pathlib import Path
from typing import Any

import httpx

from tap_receiver.events import EventPoster
from tap_receiver.live import LiveAnalyzer
from tap_receiver.server import TapServer

SECRETS = Path("/run/secrets")
PORT = 9300


def _insights(name: str) -> Any:
    return importlib.import_module(f"insights.{name}")


def build(env: Mapping[str, str], secrets: Path) -> tuple[TapServer, LiveAnalyzer, ssl.SSLContext]:
    tls = _insights("tls")
    files = {"ca": secrets / "ca.crt", "cert": secrets / "tls.crt", "key": secrets / "tls.key"}
    api = httpx.AsyncClient(
        base_url=env["API_INTERNAL_URL"], verify=tls.client_context(**files), timeout=5, trust_env=False
    )
    clients = _insights("clients")
    analyzer = LiveAnalyzer(
        _insights("vad").Segmenter,
        clients.transcribe,
        _insights("tone").classify,
        clients.chat_json,
        _insights("redact").redact,  # honours PII_REDACTION itself
        EventPoster(api),
        max_calls=int(env.get("LIVE_MAX_CALLS", "2")),
    )
    storage = _insights("storage")
    tap = TapServer(
        storage.LocalStorage(Path(env.get("DATA_DIR", "/data/calls"))),
        storage.call_prefix,
        (secrets / "audio_tap_token").read_text().strip(),
        analyzer=analyzer.start,
    )
    return tap, analyzer, tls.server_context(**files)


async def main() -> None:
    _insights("logging").setup("tap-receiver")
    tap, analyzer, ssl_context = build(environ, SECRETS)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    await tap.recover(Path(environ.get("DATA_DIR", "/data/calls")))  # before any new tap
    await tap.serve(None, PORT, ssl_context)
    logging.getLogger(__name__).info("listening on %d", PORT)
    await stop.wait()
    await tap.close()  # audio first
    try:
        async with asyncio.timeout(5):
            await analyzer.close()
    except TimeoutError:
        pass


if __name__ == "__main__":
    asyncio.run(main())
