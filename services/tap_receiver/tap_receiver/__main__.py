"""Entrypoint: wires the shared `insights` package into the server."""

import asyncio
import logging
import signal
import ssl
from collections.abc import Mapping
from os import environ
from pathlib import Path

import httpx
from insights import clients, tls, tone, vad
from insights import logging as insights_logging
from insights.redact import redact
from insights.storage import LocalStorage, call_prefix

from tap_receiver.events import EventPoster
from tap_receiver.live import LiveAnalyzer
from tap_receiver.server import TapServer

SECRETS = Path("/run/secrets")
PORT = 9300


def build(env: Mapping[str, str], secrets: Path) -> tuple[TapServer, LiveAnalyzer, ssl.SSLContext]:
    files = {"ca": secrets / "ca.crt", "cert": secrets / "tls.crt", "key": secrets / "tls.key"}
    api = httpx.AsyncClient(
        base_url=env["API_INTERNAL_URL"], verify=tls.client_context(**files), timeout=5, trust_env=False
    )
    analyzer = LiveAnalyzer(
        vad.Segmenter,
        clients.transcribe,
        tone.classify_async,
        clients.chat_json,
        redact,  # honours PII_REDACTION itself
        EventPoster(api),
        max_calls=int(env.get("LIVE_MAX_CALLS", "2")),
    )
    tap = TapServer(
        LocalStorage(Path(env.get("DATA_DIR", "/data/calls"))),
        call_prefix,
        (secrets / "audio_tap_token").read_text().strip(),
        analyzer=analyzer.start,
    )
    return tap, analyzer, tls.server_context(**files)


async def _warm_tone() -> None:
    try:
        await tone.warm()
    except Exception as e:  # live scoring then fails per turn; audio and transcripts go on
        logging.getLogger(__name__).error("tone model warm-up failed: %s", type(e).__name__)


async def main() -> None:
    insights_logging.setup("tap-receiver")
    tap, analyzer, ssl_context = build(environ, SECRETS)
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    await tap.recover(Path(environ.get("DATA_DIR", "/data/calls")))  # before any new tap
    await tap.serve(None, PORT, ssl_context)
    logging.getLogger(__name__).info("listening on %d", PORT)
    warming = asyncio.create_task(_warm_tone())  # after serve: audio never waits on the model
    await stop.wait()
    warming.cancel()
    await tap.close()  # audio first
    try:
        async with asyncio.timeout(5):
            await analyzer.close()
    except TimeoutError:
        pass


if __name__ == "__main__":
    asyncio.run(main())
