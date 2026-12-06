"""wss server for audio-tap.v1. mTLS client-name check and bearer auth happen before the upgrade."""

import asyncio
import hmac
import logging
import ssl
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import Protocol
from weakref import WeakValueDictionary

from insights.tls import peer_allowed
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
from tap_receiver.session import PART_NAME, CallSession, Storage, recover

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


def _leftovers(root: Path) -> list[Path]:
    return list(root.glob(f"*/*/*/*/{PART_NAME}"))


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
        self._expiring: set[asyncio.Task[None]] = set()
        # one per call: opening, writing and finalizing the same call must not overlap
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # not the default executor: live analysis threads must not delay audio files
        self._disk = ThreadPoolExecutor(max_workers=4, thread_name_prefix="tap-disk")
        self._server: Server | None = None

    def _lock(self, uuid: str) -> asyncio.Lock:
        lock = self._locks.get(uuid)
        if lock is None:
            lock = self._locks[uuid] = asyncio.Lock()
        return lock

    async def _on_disk[T](self, work: Callable[[], T]) -> T:
        return await asyncio.get_running_loop().run_in_executor(self._disk, work)

    async def recover(self, root: Path) -> None:
        """Run before serve(): publishes audio left by a crash."""
        for part in await self._on_disk(partial(_leftovers, root)):
            prefix = part.parent.relative_to(root).as_posix()
            try:
                await self._on_disk(partial(recover, self._storage, prefix))
            except Exception as e:
                log.error("tap recovery failed: %s", type(e).__name__)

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
        await self._finalize_all()  # first: a slow peer must not use up the container's stop grace
        if self._server:
            await self._server.wait_closed()
        await self._finalize_all()  # a start that was already in flight

    async def _finalize_all(self) -> None:
        await asyncio.gather(*(self._finalize(uuid, False) for uuid in list(self._taps)), *self._expiring)

    def _expire(self, uuid: str, ws: ServerConnection) -> None:
        task = asyncio.create_task(self._finalize(uuid, False, ws))
        self._expiring.add(task)
        task.add_done_callback(self._expiring.discard)

    def _check_request(self, connection: ServerConnection, request: Request) -> Response | None:
        if request.path != "/tap":
            return connection.respond(HTTPStatus.NOT_FOUND, "not found\n")
        ssl_object = connection.transport.get_extra_info("ssl_object")
        if not peer_allowed(ssl_object.getpeercert() if ssl_object else None, {self._client_name}):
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
            await self._attach(start, ws)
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
                tap.expiry = asyncio.get_running_loop().call_later(self._resume_grace, self._expire, uuid, ws)

    async def _attach(self, start: Start, ws: ServerConnection) -> None:
        uuid = start.call_uuid
        async with self._lock(uuid):  # waits for a finalize of this call to finish
            tap = self._taps.get(uuid)
            if tap:
                if not start.resumed:
                    raise ProtocolError("call already tapped")
                if tap.expiry:
                    tap.expiry.cancel()
                    tap.expiry = None
                old, tap.ws = tap.ws, ws
                tap.session.reconnected()
                # not awaited: a half-open peer must not delay the new connection's audio
                closing = asyncio.create_task(old.close(1001, "replaced"))
                self._closing.add(closing)
                closing.add_done_callback(self._closing.discard)
                return
            live = self._start_live(uuid)
            try:
                session = await self._on_disk(
                    partial(
                        CallSession,
                        self._storage,
                        self._call_prefix(uuid, start.call_started_at),
                        resumed=start.resumed,
                        last_seq=start.last_seq,
                    )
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
    def _feed(uuid: str, live: LiveCall, offset: int, pcm: bytes) -> None:
        try:
            live.feed(offset, pcm)
        except Exception as e:  # analysis must never stop audio writing
            log.debug("live feed failed: %s", type(e).__name__, extra={"call_uuid": uuid})

    async def _stream(self, uuid: str, ws: ServerConnection) -> None:
        async for message in ws:
            tap = self._taps.get(uuid)
            if not tap or tap.ws is not ws:  # finalized or taken over
                return
            if isinstance(message, bytes):
                frame = parse_frame(message)
                async with self._lock(uuid):  # a finalize or takeover must not overlap the write
                    if self._taps.get(uuid) is not tap or tap.ws is not ws:
                        return
                    offset = await self._on_disk(partial(tap.session.write, frame))
                    if offset is not None and tap.live:
                        self._feed(uuid, tap.live, offset, frame.pcm)
                continue
            parsed = parse_text(message)
            if isinstance(parsed, Start):
                raise ProtocolError("second start")
            if isinstance(parsed, Stop):
                await self._finalize(uuid, True, ws, parsed)
            elif isinstance(parsed, TapEvent) and parsed.event == "pause":
                tap.session.pause(parsed.ts_ms)
            elif isinstance(parsed, TapEvent) and parsed.event == "resume":
                tap.session.resume(parsed.ts_ms)

    async def _finalize(
        self, uuid: str, complete: bool, ws: ServerConnection | None = None, stop: Stop | None = None
    ) -> None:
        """With ws, only if that connection still owns the tap. stop's counts may show a lost tail."""
        async with self._lock(uuid):
            tap = self._taps.get(uuid)
            if not tap or (ws and tap.ws is not ws):
                return
            del self._taps[uuid]  # no more writes: the session now belongs to the disk thread
            if stop and stop.frames_sent is not None and stop.frames_dropped is not None:
                # still complete: the stream ended cleanly; frames_missing makes the tap partial
                tap.session.stopped(stop.frames_sent, stop.frames_dropped)
            if tap.expiry:
                tap.expiry.cancel()
            if tap.live:
                try:
                    tap.live.close()
                except Exception as e:
                    log.error("live close failed: %s", type(e).__name__, extra={"call_uuid": uuid})
            try:
                await self._on_disk(partial(tap.session.finalize, complete))
                log.info("tap finalized complete=%s", complete, extra={"call_uuid": uuid})
            except Exception as e:
                log.error("tap finalize failed: %s", type(e).__name__, extra={"call_uuid": uuid})
