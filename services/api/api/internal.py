"""Service-to-service routes, served only on the mTLS port."""

import re
from typing import Annotated

from fastapi import FastAPI, HTTPException, Path

from api import models as m
from api.deps import State


def add_internal_routes(app: FastAPI, state: State) -> None:
    deps, store, hub = state.deps, state.store, state.hub

    @app.post("/internal/events", status_code=204)
    async def events(event: m.Event) -> None:
        # Redact again here: nothing unredacted gets stored or shown, whoever sent it.
        if isinstance(event, m.UtteranceEvent):
            event.data.text = deps.redact(event.data.text)
        elif isinstance(event, m.SummaryUpdatedEvent):
            event.data.summary = deps.redact(event.data.summary)
        store.apply(event)
        hub.publish(event.model_dump(mode="json"))

    @app.put("/internal/calls/{uuid}", status_code=204)
    async def put_call(uuid: Annotated[str, Path(pattern=m.UUID_PATTERN)], result: m.CallResult) -> None:
        if not re.fullmatch(rf"\d{{4}}/\d{{2}}/\d{{2}}/{uuid}/?", result.storage_prefix, re.ASCII):
            raise HTTPException(422, "storage_prefix does not belong to this call")
        result.summary_short = deps.redact(result.summary_short)
        try:
            meta = deps.storage.get(f"{result.storage_prefix.rstrip('/')}/metadata.json")
        except (OSError, KeyError):
            meta = None
        store.put_result(uuid, result, meta)
