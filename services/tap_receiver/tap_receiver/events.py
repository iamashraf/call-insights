"""POST /internal/events on the api. Best effort: the post-call results replace live ones anyway."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx

log = logging.getLogger(__name__)


class EventPoster:
    def __init__(self, client: httpx.AsyncClient, now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self._client = client
        self._now = now

    async def __call__(self, kind: str, uuid: str, data: dict[str, Any]) -> None:
        body = {"type": kind, "call_uuid": uuid, "at": self._now().isoformat(), "data": data}
        try:
            (await self._client.post("/internal/events", json=body)).raise_for_status()
        except httpx.HTTPError as e:
            log.warning("event %s not delivered: %s", kind, type(e).__name__, extra={"call_uuid": uuid})
