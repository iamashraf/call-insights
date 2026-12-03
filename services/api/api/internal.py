"""Service-to-service routes, served only on the mTLS port."""

import logging
import re
from typing import Annotated

from fastapi import FastAPI, HTTPException, Path, Request

from api import models as m
from api.deps import State

log = logging.getLogger("api")

# Which service may send what (the name comes from its client certificate).
EVENT_SENDERS = {
    "call_started": "rec-controller",
    "call_ended": "rec-controller",
    "utterance": "tap-receiver",
    "turn_scored": "tap-receiver",
    "summary_updated": "tap-receiver",
    "insights_ready": "insights-worker",
    "insights_failed": "insights-worker",
}
RESULT_SENDER = "insights-worker"


def _require(request: Request, sender: str) -> None:
    name = request.scope.get("client_name")
    if name != sender:
        log.warning("refused %s %s from %r", request.method, request.url.path, name)
        raise HTTPException(403, "not allowed for this client")


def add_internal_routes(app: FastAPI, state: State) -> None:
    deps, store, hub = state.deps, state.store, state.hub

    @app.post("/internal/events", status_code=204)
    async def events(event: m.Event, request: Request) -> None:
        _require(request, EVENT_SENDERS[event.type])
        # Redact again here: nothing unredacted gets stored or shown, whoever sent it.
        if isinstance(event, m.UtteranceEvent):
            event.data.text = deps.redact(event.data.text)
        elif isinstance(event, m.SummaryUpdatedEvent):
            event.data.summary = deps.redact(event.data.summary)
        store.apply(event)
        hub.publish(event.model_dump(mode="json"))

    @app.put("/internal/calls/{uuid}", status_code=204)
    async def put_call(
        uuid: Annotated[str, Path(pattern=m.UUID_PATTERN)], result: m.CallResult, request: Request
    ) -> None:
        _require(request, RESULT_SENDER)
        if not re.fullmatch(rf"\d{{4}}/\d{{2}}/\d{{2}}/{uuid}/?", result.storage_prefix, re.ASCII):
            raise HTTPException(422, "storage_prefix does not belong to this call")
        result.summary_short = deps.redact(result.summary_short)
        try:
            meta = deps.storage.get(f"{result.storage_prefix.rstrip('/')}/metadata.json")
        except (OSError, KeyError):
            meta = None
        store.put_result(uuid, result, meta)
