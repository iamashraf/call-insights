"""Entrypoint: wires the shared `insights` package into the controller."""

import asyncio
import logging
import re
import ssl
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from datetime import UTC, datetime
from os import environ
from pathlib import Path
from typing import Any

import httpx
from insights import logging as insights_logging
from insights import tls
from insights.storage import LocalStorage, call_prefix

from rec_controller import esl
from rec_controller.controller import Controller, PostEvent, PostJob
from rec_controller.esl import EslError

log = logging.getLogger(__name__)

SECRETS = Path("/run/secrets")


def _log_failure(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and (error := task.exception()):
        log.error("sweep failed: %s", type(error).__name__)


class EslLink:
    def __init__(
        self,
        host: str,
        port: int,
        ssl_context: ssl.SSLContext | None,
        password: str,
        idle_s: float = esl.IDLE_S,
    ) -> None:
        self.host, self.port = host, port
        self._idle_s = idle_s
        self._ssl = ssl_context
        self._password = password
        self._writer: asyncio.StreamWriter | None = None

    async def send(self, command: str) -> None:
        if not self._writer:
            raise ConnectionError("ESL not connected")
        await esl.send(self._writer, command)

    async def session(
        self,
        handle: Callable[[dict[str, Any]], Awaitable[None]],
        on_connect: Callable[[], Coroutine[Any, Any, None]] | None = None,
    ) -> None:
        """One connection; raises when it ends. on_connect runs beside the event loop of that connection."""
        async with asyncio.timeout(10):
            reader, writer = await asyncio.open_connection(self.host, self.port, ssl=self._ssl)
        connected: asyncio.Task[None] | None = None
        try:
            async with asyncio.timeout(10):
                await esl.login(reader, writer, self._password)
            self._writer = writer
            log.info("ESL connected")
            if on_connect:  # a task: it needs the replies this loop reads
                connected = asyncio.create_task(on_connect())
                connected.add_done_callback(_log_failure)
            async for event in esl.events(reader, writer, self._idle_s):
                try:
                    await handle(event)
                except Exception as e:  # one bad event must not drop the connection
                    log.error("event handling failed: %s", type(e).__name__)
        finally:
            if connected:
                connected.cancel()
            self._writer = None
            writer.close()

    async def run(
        self,
        handle: Callable[[dict[str, Any]], Awaitable[None]],
        on_connect: Callable[[], Coroutine[Any, Any, None]] | None = None,
    ) -> None:
        delay = 0.5
        while True:
            started = asyncio.get_running_loop().time()
            try:
                await self.session(handle, on_connect)
            except (OSError, EslError, TimeoutError, asyncio.IncompleteReadError) as e:
                log.warning("ESL connection lost: %s", type(e).__name__)
            if asyncio.get_running_loop().time() - started > 60:
                delay = 0.5
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10)


def posters(client: httpx.AsyncClient, api_url: str, jobs_url: str) -> tuple[PostEvent, PostJob]:
    async def post_event(kind: str, uuid: str, data: dict[str, Any]) -> None:
        body = {"type": kind, "call_uuid": uuid, "at": datetime.now(UTC).isoformat(), "data": data}
        (await client.post(f"{api_url.rstrip('/')}/internal/events", json=body)).raise_for_status()

    async def post_job(uuid: str) -> None:
        response = await client.post(jobs_url, json={"call_uuid": uuid})
        if response.status_code != 202:
            raise httpx.HTTPError(f"job refused with status {response.status_code}")

    return post_event, post_job


def build(env: Mapping[str, str], secrets: Path) -> tuple[EslLink, Controller]:
    context = tls.client_context(ca=secrets / "ca.crt", cert=secrets / "tls.crt", key=secrets / "tls.key")
    tap_url = env["TAP_URL"]
    if not re.fullmatch(r"wss://[A-Za-z0-9.-]+(:\d+)?/[A-Za-z0-9._/-]*", tap_url):
        raise ValueError("TAP_URL must be a plain wss:// URL")
    link = EslLink(
        env.get("ESL_HOST", "freeswitch"),
        int(env.get("ESL_PORT", "8022")),
        context,
        (secrets / "esl_password").read_text().strip(),
    )
    client = httpx.AsyncClient(verify=context, timeout=10, trust_env=False)
    post_event, post_job = posters(client, env["API_INTERNAL_URL"], env["JOBS_URL"])
    controller = Controller(
        LocalStorage(Path(env.get("DATA_DIR", "/data/calls"))),
        call_prefix,
        post_event,
        post_job,
        link.send,
        Path(env.get("RECORDINGS_DIR", "/recordings")),
        tap_url,
    )
    return link, controller


async def main() -> None:
    insights_logging.setup("rec-controller")
    link, controller = build(environ, SECRETS)
    await link.run(controller.handle, controller.sweep_forever)


if __name__ == "__main__":
    asyncio.run(main())
