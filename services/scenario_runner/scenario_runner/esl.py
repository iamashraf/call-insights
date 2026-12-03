"""Just enough FreeSWITCH event socket to originate a scenario call.

Protocol and commands checked against FreeSWITCH v1.11.4:
- mod_event_socket.c parse_command(): `auth`, `event plain`, `bgapi`; api_exec(): BACKGROUND_JOB
  with Job-UUID and the reply as body; outbound frames carry Content-Length/Content-Type.
- switch_event.c switch_event_serialize(): header values are URL-encoded, the body is not.
- mod_commands.c originate_function(): `originate {vars}url &app(arg)`.
- switch_core_session.c: `origination_uuid`; switch_ivr_originate.c: `ignore_early_media`,
  `originate_timeout`, `origination_caller_id_number`.
- mod_sofia.c sofia_outgoing_channel(): `sofia/<profile>/<dest>`; sofia_glue.c
  sofia_glue_get_extra_headers(): `sip_h_X-...` variables become SIP headers.
- switch_core_media.c: `rtp_secure_media=mandatory`.
- switch_channel.c switch_channel_event_set_extended_data(): CHANNEL_ANSWER carries variables.
"""

import asyncio
import contextlib
import re
import ssl
from urllib.parse import unquote

from scenario_runner.library import valid_id

_MAX_BODY = 1_000_000
_PATH = re.compile(r"/[A-Za-z0-9._/-]+\.wav")


class EslError(Exception):
    pass


def _headers(block: str) -> dict[str, str]:
    return {k: v for k, _, v in (line.partition(": ") for line in block.splitlines()) if k}


async def _read(reader: asyncio.StreamReader) -> tuple[dict[str, str], str]:
    lines: list[str] = []
    while (line := await reader.readline()) != b"\n":
        if not line.endswith(b"\n") or len(lines) >= 100:
            raise EslError("connection closed or malformed message")
        lines.append(line.decode(errors="replace"))
    headers = _headers("".join(lines))
    length = int(headers.get("Content-Length", "0"))
    if not 0 <= length <= _MAX_BODY:
        raise EslError("message too large")
    return headers, (await reader.readexactly(length)).decode(errors="replace")


def _event(body: str) -> tuple[dict[str, str], str]:
    head, _, rest = body.partition("\n\n")
    return {k: unquote(v) for k, v in _headers(head).items()}, rest


class _Connection:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer
        self.events: list[tuple[dict[str, str], str]] = []

    def send(self, command: str) -> None:
        self.writer.write(f"{command}\n\n".encode())

    async def _next(self) -> tuple[dict[str, str], str]:
        headers, body = await _read(self.reader)
        if headers.get("Content-Type") in ("text/disconnect-notice", "text/rude-rejection"):
            raise EslError("disconnected by FreeSWITCH")
        return headers, body

    async def command(self, command: str) -> dict[str, str]:
        """Send and wait for its command/reply, keeping any events that arrive first."""
        self.send(command)
        while True:
            headers, body = await self._next()
            if headers.get("Content-Type") == "command/reply":
                break
            if headers.get("Content-Type") == "text/event-plain":
                self.events.append(_event(body))
        if not headers.get("Reply-Text", "").startswith("+OK"):
            raise EslError(f"{command.split()[0]} failed: {headers.get('Reply-Text', '')}")
        return headers

    async def event(self) -> tuple[dict[str, str], str]:
        while not self.events:
            headers, body = await self._next()
            if headers.get("Content-Type") == "text/event-plain":
                self.events.append(_event(body))
        return self.events.pop(0)


async def _inbound_leg(conn: _Connection, uuid: str, job: str) -> str:
    """The inbound leg is the answered channel that shares our outbound leg's SIP Call-ID."""
    call_id = None
    inbound: dict[str, str] = {}
    while True:
        headers, body = await conn.event()
        name = headers.get("Event-Name")
        # BACKGROUND_JOB reaches every subscriber, so match our own Job-UUID.
        if name == "BACKGROUND_JOB" and headers.get("Job-UUID") == job and body.startswith("-ERR"):
            raise EslError(f"originate failed: {body.strip()}")
        if name == "CHANNEL_ANSWER":
            sip_call_id = headers.get("variable_sip_call_id", "")
            if headers.get("Unique-ID") == uuid:
                call_id = sip_call_id
            elif headers.get("Call-Direction") == "inbound" and sip_call_id:
                inbound[sip_call_id] = headers.get("Unique-ID", "")
        if call_id and call_id in inbound:
            return inbound[call_id]


async def originate_scenario(
    scenario_id: str,
    playback: str,
    *,
    host: str,
    port: int,
    password: str,
    ssl_context: ssl.SSLContext | None,
    uuid: str,
    timeout_s: float = 45,
) -> str:
    """Call sip:5000@kamailio from the generator profile; return the inbound call's uuid.

    `playback` is the caller WAV as FreeSWITCH sees it. ESL is line based, so every
    interpolated value is validated first.
    """
    valid_id(scenario_id)
    if not _PATH.fullmatch(playback) or "\n" in password or "\r" in password:
        raise ValueError("unsafe value for an ESL command")
    variables = ",".join(
        [
            f"origination_uuid={uuid}",
            "ignore_early_media=true",
            "originate_timeout=30",
            "rtp_secure_media=mandatory:AES_CM_128_HMAC_SHA1_80",
            "origination_caller_id_number=1900",
            f"sip_h_X-Scenario={scenario_id}",
        ]
    )
    originate = (
        f"bgapi originate {{{variables}}}sofia/generator/5000@kamailio:5062;transport=tls "
        f"&playback({playback})"
    )
    try:
        async with asyncio.timeout(timeout_s):
            reader, writer = await asyncio.open_connection(host, port, ssl=ssl_context)
            conn = _Connection(reader, writer)
            try:
                if (await conn._next())[0].get("Content-Type") != "auth/request":
                    raise EslError("no auth request")
                # ESL user with an API allow-list (freeswitch/conf/directory/esl.xml).
                await conn.command(f"userauth scenario-runner@esl:{password}")
                await conn.command("event plain CHANNEL_ANSWER BACKGROUND_JOB")
                try:
                    job = (await conn.command(originate)).get("Job-UUID", "")
                    return await _inbound_leg(conn, uuid, job)
                except BaseException:  # incl. timeout: do not leave the leg ringing or playing
                    conn.send(f"bgapi uuid_kill {uuid}")
                    with contextlib.suppress(OSError):
                        await writer.drain()
                    raise
            finally:
                writer.close()
    except TimeoutError:
        raise EslError("timed out waiting for the call to be answered") from None
    except (OSError, ValueError, asyncio.IncompleteReadError) as exc:
        raise EslError(f"event socket error: {type(exc).__name__}") from exc
