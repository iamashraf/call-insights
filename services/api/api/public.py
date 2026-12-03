"""Browser-facing routes. Everything except login needs a session."""

import asyncio
import hmac
import logging
from typing import Annotated

import yaml
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Path, Query, Request, Response, WebSocket
from fastapi.responses import FileResponse
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from api import models as m
from api.db import Call
from api.deps import State
from api.security import COOKIE

log = logging.getLogger("api")

CallUuid = Annotated[str, Path(pattern=m.UUID_PATTERN)]
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
AUDIO_FILES = ("baseline-stereo.wav", "tap-stereo.wav")
SESSION_RECHECK_S = 15


def _item(call: Call) -> m.CallItem:
    return m.CallItem.model_validate(call.model_dump())


def add_public_routes(app: FastAPI, state: State) -> None:
    deps, auth, store, hub = state.deps, state.auth, state.store, state.hub

    def same_origin(request: Request) -> None:
        if request.headers.get("origin") not in deps.allowed_origins:
            raise HTTPException(403, "origin not allowed")

    def require_session(request: Request) -> str:
        token = request.cookies.get(COOKIE, "")
        if not auth.check(token):
            raise HTTPException(401, "login required")
        if request.method not in SAFE_METHODS:
            same_origin(request)
            sent = request.headers.get("x-csrf-token", "")
            if not hmac.compare_digest(sent.encode(), auth.csrf(token).encode()):
                raise HTTPException(403, "bad CSRF token")
        return token

    Session = Annotated[str, Depends(require_session)]
    api = APIRouter(prefix="/api", dependencies=[Depends(require_session)])

    @app.post("/api/auth/login", dependencies=[Depends(same_origin)])
    async def login(body: m.Login, request: Request, response: Response) -> dict[str, str]:
        # The ui proxy appends the browser's address; earlier entries are client-controlled.
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
        client = forwarded or (request.client.host if request.client else "unknown")
        if not auth.allow_attempt(client):
            raise HTTPException(429, "too many attempts, wait a minute")
        if not await asyncio.to_thread(auth.verify, body.password):
            log.warning("login failed")
            raise HTTPException(401, "wrong password")
        token = auth.create(client)
        response.set_cookie(COOKIE, token, path="/", secure=True, httponly=True, samesite="strict")
        return {"csrf_token": auth.csrf(token)}

    @api.get("/auth/session")
    async def session(token: Session) -> dict[str, str]:
        return {"csrf_token": auth.csrf(token)}

    @api.post("/auth/logout", status_code=204)
    async def logout(token: Session, response: Response) -> None:
        auth.revoke(token)
        response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")

    def find(uuid: str) -> Call:
        call = store.get(uuid)
        if call is None:
            raise HTTPException(404, "no such call")
        return call

    @api.get("/calls")
    async def calls(
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        source: Annotated[str | None, Query(max_length=200)] = None,
    ) -> list[m.CallItem]:
        return [_item(c) for c in store.calls(limit, source)]

    @api.get("/calls/{uuid}")
    async def call_detail(uuid: CallUuid) -> m.CallDetail:
        call = find(uuid)
        insights = None
        if call.status == "ready":
            try:
                insights = deps.parse_insights(deps.storage.get(f"{call.storage_prefix}/insights.json"))
            except (OSError, KeyError, ValueError):
                log.warning("insights unreadable", extra={"call_uuid": uuid})
        return m.CallDetail(
            call=_item(call),
            insights=insights,
            live_turns=[m.LiveTurn.model_validate(t.model_dump()) for t in store.turns(uuid)],
            summary=call.summary,
        )

    @api.get("/calls/{uuid}/audio")
    async def audio(uuid: CallUuid) -> FileResponse:
        call = find(uuid)
        # While the call runs the files are still being written.
        if call.status != "in_progress":
            for name in AUDIO_FILES:
                path = deps.storage.path(f"{call.storage_prefix}/{name}")
                if path.is_file():
                    return FileResponse(path, media_type="audio/wav")
        raise HTTPException(404, "no audio yet")

    def load_scenarios() -> dict[str, m.ScenarioCard]:
        cards = {}
        for path in sorted(deps.scenarios_dir.glob("*.y*ml")):
            try:
                card = m.ScenarioCard.model_validate(yaml.safe_load(path.read_text("utf-8")))
            except (OSError, UnicodeError, yaml.YAMLError, ValidationError):
                log.warning("skipping unreadable scenario %s", path.name)
                continue
            cards[card.id] = card
        return cards

    @api.get("/scenarios")
    async def scenarios() -> list[m.ScenarioCard]:
        return list(load_scenarios().values())

    @api.post("/scenarios/{scenario_id}/run")
    async def run(scenario_id: str) -> dict[str, str]:
        if scenario_id not in load_scenarios():
            raise HTTPException(404, "no such scenario")
        try:
            return {"call_uuid": await deps.run_scenario(scenario_id)}
        except Exception as exc:  # whatever went wrong, it is the runner's side
            log.error("scenario run failed: %s", type(exc).__name__)
            raise HTTPException(502, "scenario runner failed") from exc

    app.include_router(api)

    @app.websocket("/api/live")
    async def live(ws: WebSocket) -> None:
        token = ws.cookies.get(COOKIE, "")
        if ws.headers.get("origin") not in deps.allowed_origins or not auth.check(token) or hub.full():
            await ws.close(1008)
            return
        with hub.subscribe() as queue:
            await ws.accept()

            async def send() -> None:
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), SESSION_RECHECK_S)
                    except TimeoutError:
                        event = {}
                    # Watching does not extend the session.
                    if event is None or not auth.check(token, touch=False):
                        return
                    if event:
                        await ws.send_json(event)

            async def drain() -> None:
                while (await ws.receive())["type"] != "websocket.disconnect":
                    pass

            tasks = [asyncio.create_task(send()), asyncio.create_task(drain())]
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            results = await asyncio.gather(*tasks, return_exceptions=True)
            if not any(isinstance(r, WebSocketDisconnect) for r in results):
                try:
                    await ws.close(1008)
                except (RuntimeError, WebSocketDisconnect):
                    pass  # already closed by the client
