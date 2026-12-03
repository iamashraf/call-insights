"""The one call the api makes to another service."""

import re
from collections.abc import Awaitable, Callable

import httpx


def runner(base_url: str, client: httpx.AsyncClient, uuid_pattern: str) -> Callable[[str], Awaitable[str]]:
    async def run(scenario_id: str) -> str:
        response = await client.post(f"{base_url.rstrip('/')}/run/{scenario_id}")
        response.raise_for_status()
        body = response.json()
        uuid = body.get("call_uuid") if isinstance(body, dict) else None
        if not isinstance(uuid, str) or not re.fullmatch(uuid_pattern, uuid):
            raise ValueError("runner returned no call uuid")
        return uuid

    return run
