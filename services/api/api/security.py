"""Sessions, login rate limit and the two ASGI middlewares."""

import hashlib
import hmac
import secrets
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from starlette.datastructures import MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

COOKIE = "__Host-session"
IDLE_S = 15 * 60
ABSOLUTE_S = 12 * 3600
# Per client address, and for everyone together: addresses can be made up by whoever reaches the port.
ATTEMPTS, GLOBAL_ATTEMPTS, WINDOW_S = 5, 30, 60
MAX_BODY = 64 * 1024

Clock = Callable[[], float]


@dataclass
class _Session:
    created: float
    seen: float


# shortcut: sessions and rate limits live in memory (one api process); a restart logs the user out.
class Auth:
    def __init__(self, password: str, session_key: bytes, clock: Clock) -> None:
        self.hasher = PasswordHasher()
        self.password_hash = self.hasher.hash(password)
        self.key = session_key
        self.clock = clock
        self.sessions: dict[str, _Session] = {}
        # (time, client), oldest first; never longer than GLOBAL_ATTEMPTS.
        self.attempts: deque[tuple[float, str]] = deque()

    def allow_attempt(self, client: str) -> bool:
        now = self.clock()
        while self.attempts and now - self.attempts[0][0] >= WINDOW_S:
            self.attempts.popleft()
        if len(self.attempts) >= GLOBAL_ATTEMPTS or sum(c == client for _, c in self.attempts) >= ATTEMPTS:
            return False
        self.attempts.append((now, client))
        return True

    def verify(self, password: str) -> bool:
        try:
            return self.hasher.verify(self.password_hash, password)
        except VerifyMismatchError:
            return False

    def create(self, client: str) -> str:
        self.attempts = deque(a for a in self.attempts if a[1] != client)
        now = self.clock()
        self.sessions = {k: v for k, v in self.sessions.items() if self._alive(v, now)}
        token = secrets.token_urlsafe(32)
        self.sessions[token] = _Session(now, now)
        return token

    def _alive(self, session: _Session, now: float) -> bool:
        return now - session.seen < IDLE_S and now - session.created < ABSOLUTE_S

    def check(self, token: str | None, *, touch: bool = True) -> bool:
        session = self.sessions.get(token or "")
        now = self.clock()
        if session is None or not self._alive(session, now):
            return False
        if touch:
            session.seen = now
        return True

    def revoke(self, token: str) -> None:
        self.sessions.pop(token, None)

    def csrf(self, token: str) -> str:
        return hmac.new(self.key, token.encode(), hashlib.sha256).hexdigest()


class SecurityHeaders:
    HEADERS = {
        "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
        "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).update(self.HEADERS)
            await send(message)

        await self.app(scope, receive, with_headers if scope["type"] == "http" else send)


class BodyLimit:
    """Reads the whole request body up front, so chunked bodies are capped too."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        body = b""
        more = True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if len(body) > MAX_BODY:
                return await PlainTextResponse("body too large", 413)(scope, receive, send)
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)
