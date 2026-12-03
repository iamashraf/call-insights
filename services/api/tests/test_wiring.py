import asyncio
import re

import httpx
import pytest
from api.models import UUID_PATTERN
from api.scenario_client import runner

UUID = "0b6f9a52-1111-4222-8333-444455556666"


def call(response: httpx.Response) -> tuple[str, list[str]]:
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url}")
        return response

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    run = runner("https://scenario-runner:8300/", client, UUID_PATTERN)

    async def go() -> str:
        return await run("billing-dispute")

    return asyncio.run(go()), seen


def test_runner_posts_and_returns_the_uuid() -> None:
    uuid, seen = call(httpx.Response(200, json={"call_uuid": UUID}))
    assert uuid == UUID and re.fullmatch(UUID_PATTERN, uuid)
    assert seen == ["POST https://scenario-runner:8300/run/billing-dispute"]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(200, json={"call_uuid": "../x"}),
        httpx.Response(200, json=[]),
        httpx.Response(200, text="nope"),
    ],
)
def test_runner_rejects_bad_answers(response: httpx.Response) -> None:
    with pytest.raises((httpx.HTTPError, ValueError)):
        call(response)
