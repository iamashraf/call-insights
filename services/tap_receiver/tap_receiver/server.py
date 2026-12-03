"""wss server for audio-tap.v1. mTLS client-name check and bearer auth happen before the upgrade."""

import asyncio
import hmac
import logging
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from typing import Protocol

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Request, Response
from websockets.typing import Subprotocol

from tap_receiver.protocol import (
    SUBPROTOCOL,
    ProtocolError,
    Start,
    Stop,
    TapEvent,
    parse_frame,
    parse_text,
)
from tap_receiver.session import CallSession, Storage

log = logging.getLogger(__name__)

MAX_MESSAGE_BYTES = 65536


class LiveCall(Protocol):
    def feed(self, offset: int, pcm: bytes) -> None: ...
    def close(self) -> None: ...


@dataclass
class _Tap:
    session: CallSession
    live: LiveCall | None
    ws: ServerConnection
    expiry: asyncio.TimerHandle | None = None


def _peer_names(connection: ServerConnection) -> set[str]:
    ssl_object = connection.transport.get_extra_info("ssl_object")
    cert = (ssl_object.getpeercert() if ssl_object else None) or {}
    names = {value for kind, value in cert.get("subjectAltName", ()) if kind == "DNS"}
    names |= {value for rdn in cert.get("subject", ()) for key, value in rdn if key == "commonName"}
    return names


class TapServer:
    def __init__(
        self,
        storage: Storage,
        call_prefix: Callable[[str, datetime], str],
        token: str,
        analyzer: Callable[[str], LiveCall | None] | None = None,
        client_name: str = "freeswitch",
        resume_grace: float = 10.0,
        start_timeout: float = 5.0,
        max_connections: int = 64,
    ) -> None:
        if not token:
            raise ValueError("empty bearer token")
        self._storage = storage
        self._call_prefix = call_prefix
        self._authorization = f"Bearer {token}".encode()
        self._analyzer = analyzer
        self._client_name = client_name
        self._resume_grace = resume_grace
        self._start_timeout = start_timeout
        self._max_connections = max_connections
        self._connections = 0
        self._taps: dict[str, _Tap] = {}
        self._closing: set[asyncio.Task[None]] = set()
        self._server: Server | None = None

    async def serve(self, host: str | None, port: int, ssl_context: ssl.SSLContext) -> Server:
        self._server = await serve(
            self._handle,
            host,
            port,
            ssl=ssl_context,
            subprotocols=[Subprotocol(SUBPROTOCOL)],
            process_request=self._check_request,
            compression=None,
            max_size=MAX_MESSAGE_BYTES,
        )
        return self._server

    async def close(self) -> None:
        if self._server:
            self._server.close()
        self._finalize_all()  # first: a slow peer must not use up the container's stop grace
        if self._server:
            await self._server.wait_closed()
        self._finalize_all()  # a start that was already in flight

    def _finalize_all(self) -> None:
        for uuid in list(self._taps):
            self._finalize(uuid, complete=False)

    def _check_request(self, connection: ServerConnection, request: Request) -> Response | None:
        if request.path != "/tap":
            return connection.respond(HTTPStatus.NOT_FOUND, "not found\n")
        if self._client_name not in _peer_names(connection):
            return connection.respond(HTTPStatus.FORBIDDEN, "forbidden\n")
        given = request.headers.get_all("Authorization")
        if len(given) != 1 or not hmac.compare_digest(
            given[0].encode("utf-8", "surrogateescape"), self._authorization
        ):
            return connection.respond(HTTPStatus.UNAUTHORIZED, "unauthorized\n")
        return None

    async def _handle(self, ws: ServerConnection) -> None:
        if self._connections >= self._max_connections:
            await ws.close(1013, "busy")
            return
        self._connections += 1
        uuid: str | None = None
        try:
            async with asyncio.timeout(self._start_timeout):
                first = await ws.recv()
            start = parse_text(first) if isinstance(first, str) else None
            if not isinstance(start, Start):
                raise ProtocolError("start must be first")
            self._attach(start, ws)
            uuid = start.call_uuid
            await self._stream(uuid, ws)
        except (ProtocolError, TimeoutError) as e:
            log.warning("tap rejected: %s", e or "start timeout", extra={"call_uuid": uuid})
            await ws.close(1008, "protocol error")
        except ConnectionClosed:
            pass
        except Exception as e:  # disk errors and the like end this tap only
            log.error("tap failed: %s", type(e).__name__, extra={"call_uuid": uuid})
            await ws.close(1011, "internal error")
        finally:
            self._connections -= 1
            tap = self._taps.get(uuid) if uuid else None
            if uuid and tap and tap.ws is ws:
                tap.expiry = asyncio.get_running_loop().call_later(
                    self._resume_grace, self._finalize, uuid, False
                )

    def _attach(self, start: Start, ws: ServerConnection) -> None:
        uuid = start.call_uuid
        tap = self._taps.get(uuid)
        if tap:
            if not start.resumed:
                raise ProtocolError("call already tapped")
            if tap.expiry:
                tap.expiry.cancel()
                tap.expiry = None
            old, tap.ws = tap.ws, ws
            tap.session.reconnects += 1
            # not awaited: a half-open peer must not delay the new connection's audio
            closing = asyncio.create_task(old.close(1001, "replaced"))
            self._closing.add(closing)
            closing.add_done_callback(self._closing.discard)
            return
        live = self._start_live(uuid)
        try:
            session = CallSession(
                self._storage,
                self._call_prefix(uuid, start.call_started_at),
                resumed=start.resumed,
                last_seq=start.last_seq,
                sink=self._sink(uuid, live) if live else None,
            )
        except BaseException:
            if live:
                live.close()
            raise
        self._taps[uuid] = _Tap(session, live, ws)
        log.info("tap started", extra={"call_uuid": uuid})

    def _start_live(self, uuid: str) -> LiveCall | None:
        try:
            return self._analyzer(uuid) if self._analyzer else None
        except Exception as e:
            log.error("live analysis unavailable: %s", type(e).__name__, extra={"call_uuid": uuid})
            return None

    @staticmethod
    def _sink(uuid: str, live: LiveCall) -> Callable[[int, bytes], None]:
        def feed(offset: int, pcm: bytes) -> None:
            try:
                live.feed(offset, pcm)
            except Exception as e:  # analysis must never stop audio writing
                log.debug("live feed failed: %s", type(e).__name__, extra={"call_uuid": uuid})

        return feed

    async def _stream(self, uuid: str, ws: ServerConnection) -> None:
        async for message in ws:
            tap = self._taps.get(uuid)
            if not tap or tap.ws is not ws:  # finalized or taken over
                return
            if isinstance(message, bytes):
                tap.session.write(parse_frame(message))
                continue
            parsed = parse_text(message)
            if isinstance(parsed, Start):
                raise ProtocolError("second start")
            if isinstance(parsed, Stop):
                self._finalize(uuid, complete=True)
            elif isinstance(parsed, TapEvent) and parsed.event == "pause":
                tap.session.pause(parsed.ts_ms)
            elif isinstance(parsed, TapEvent) and parsed.event == "resume":
                tap.session.resume(parsed.ts_ms)

    def _finalize(self, uuid: str, complete: bool) -> None:
        tap = self._taps.pop(uuid, None)
        if not tap:
            return
        if tap.expiry:
            tap.expiry.cancel()
        try:
            tap.session.finalize(complete)
            log.info("tap finalized complete=%s", complete, extra={"call_uuid": uuid})
        except Exception as e:
            log.error("tap finalize failed: %s", type(e).__name__, extra={"call_uuid": uuid})
        if tap.live:
            try:
                tap.live.close()
            except Exception as e:
                log.error("live close failed: %s", type(e).__name__, extra={"call_uuid": uuid})
