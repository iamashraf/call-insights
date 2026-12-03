"""FreeSWITCH event socket client (inbound mode).

Framing and commands follow FreeSWITCH v1.11.4 mod_event_socket.c: read_packet() and parse_command().
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any, Protocol

log = logging.getLogger(__name__)

MAX_HEADERS = 64
MAX_BODY = 1024 * 1024

_TAP_EVENTS = ("connect", "connect_failed", "disconnect", "reconnect", "overrun", "server_message", "stopped")
# Custom subclasses are matched exactly (no wildcard), and every token after CUSTOM is one: keep it last.
SUBSCRIBE = "event json CHANNEL_ANSWER RECORD_STOP CHANNEL_HANGUP_COMPLETE BACKGROUND_JOB CUSTOM " + " ".join(
    f"audio_tap::{name}" for name in _TAP_EVENTS
)


ESL_USER = "rec-controller@esl"


class EslError(Exception):
    pass


class Writer(Protocol):
    def write(self, data: bytes) -> None: ...
    async def drain(self) -> None: ...


async def read_message(reader: asyncio.StreamReader) -> tuple[dict[str, str], bytes]:
    headers: dict[str, str] = {}
    for _ in range(MAX_HEADERS):
        try:
            line = await reader.readuntil(b"\n")
        except asyncio.LimitOverrunError as e:
            raise EslError("header line too long") from e
        if line == b"\n":
            break
        name, colon, value = line.decode("utf-8", "replace").rstrip("\n").partition(":")
        if not colon:
            raise EslError("bad header")
        headers[name] = value.strip()
    else:
        raise EslError("too many headers")
    length = headers.get("Content-Length", "0")
    if not (length.isascii() and length.isdigit() and len(length) <= 8 and int(length) <= MAX_BODY):
        raise EslError("bad Content-Length")
    return headers, await reader.readexactly(int(length))


async def send(writer: Writer, command: str) -> None:
    if "\n" in command or "\r" in command:
        raise EslError("command contains a newline")
    writer.write(f"{command}\n\n".encode())
    await writer.drain()


async def _command(reader: asyncio.StreamReader, writer: Writer, command: str) -> None:
    await send(writer, command)
    headers, _ = await read_message(reader)
    if headers.get("Content-Type") != "command/reply" or not headers.get("Reply-Text", "").startswith("+OK"):
        raise EslError("command refused")


async def login(reader: asyncio.StreamReader, writer: Writer, password: str) -> None:
    headers, _ = await read_message(reader)
    if headers.get("Content-Type") != "auth/request":
        raise EslError("no auth request (connection refused by ACL?)")
    # ESL user with an API and event allow-list (freeswitch/conf/directory/esl.xml).
    await _command(reader, writer, f"userauth {ESL_USER}:{password}")
    await _command(reader, writer, SUBSCRIBE)


async def events(reader: asyncio.StreamReader) -> AsyncIterator[dict[str, Any]]:
    """Yields events until the connection ends; bgapi replies are consumed here."""
    while True:
        headers, body = await read_message(reader)
        kind = headers.get("Content-Type")
        if kind in ("text/disconnect-notice", "text/rude-rejection"):
            raise EslError("disconnected by FreeSWITCH")
        if kind == "command/reply" and headers.get("Reply-Text", "").startswith("-ERR"):
            log.warning("ESL command refused")
        if kind != "text/event-json":
            continue
        try:
            event = json.loads(body)
        except (ValueError, RecursionError):
            event = None
        if isinstance(event, dict):
            yield event
        else:
            log.warning("unreadable ESL event")
