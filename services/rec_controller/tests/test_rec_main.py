import asyncio
import json
import ssl
import sys
from types import ModuleType
from typing import Any

import httpx
import pytest
from rec_controller import __main__ as app
from rec_controller.esl import EslError

UUID = "6f1c2b3a-1111-4222-8333-944455556666"


def test_posts_have_contract_shape_and_job_requires_202() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(202 if len(seen) < 3 else 200)

    async def main() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            post_event, post_job = app.posters(
                client, "https://api:8200", "https://insights-worker:8100/jobs"
            )
            await post_event("call_ended", UUID, {"duration_s": 1})
            await post_job(UUID)
            with pytest.raises(httpx.HTTPError):
                await post_job(UUID)

    asyncio.run(main())
    assert str(seen[0].url) == "https://api:8200/internal/events"
    body = json.loads(seen[0].content)
    assert (body["type"], body["call_uuid"], body["data"]) == ("call_ended", UUID, {"duration_s": 1})
    assert body["at"].endswith("+00:00")
    assert str(seen[1].url) == "https://insights-worker:8100/jobs"
    assert json.loads(seen[1].content) == {"call_uuid": UUID}


def test_esl_session_logs_in_and_sends_tap_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fake FreeSWITCH: auth, subscribe, one answered call, then disconnect."""
    received: list[str] = []
    handled: list[dict[str, Any]] = []
    swept: list[bool] = []

    async def freeswitch(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"Content-Type: auth/request\n\n")
        for _ in range(2):
            received.append((await reader.readuntil(b"\n\n")).decode().strip())
            writer.write(b"Content-Type: command/reply\nReply-Text: +OK\n\n")
        event = json.dumps({"Event-Name": "CHANNEL_ANSWER"}).encode()
        writer.write(b"Content-Length: %d\nContent-Type: text/event-json\n\n%s" % (len(event), event))
        received.append((await reader.readuntil(b"\n\n")).decode().strip())
        writer.close()

    async def main() -> None:
        server = await asyncio.start_server(freeswitch, "127.0.0.1", 0)
        link = app.EslLink("127.0.0.1", server.sockets[0].getsockname()[1], None, "pw")
        with pytest.raises(ConnectionError):
            await link.send("bgapi too early")

        async def handle(event: dict[str, Any]) -> None:
            handled.append(event)
            await link.send("bgapi audio_tap x start y {}")

        async def connected() -> None:
            swept.append(True)

        async with asyncio.timeout(5):
            with pytest.raises((EslError, OSError, asyncio.IncompleteReadError)):
                await link.session(handle, connected)
        assert swept == [True]
        server.close()

    asyncio.run(main())
    assert received[0] == "auth pw"
    assert received[2] == "bgapi audio_tap x start y {}"
    assert handled == [{"Event-Name": "CHANNEL_ANSWER"}]


def test_build_wires_insights(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    def context(**files: Any) -> ssl.SSLContext:
        return ssl.create_default_context()

    modules: dict[str, dict[str, Any]] = {
        "storage": {"LocalStorage": lambda path: object(), "call_prefix": lambda u, t: u},
        "tls": {"client_context": context},
    }
    for name, attrs in modules.items():
        module = ModuleType(f"insights.{name}")
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, f"insights.{name}", module)
    (tmp_path / "esl_password").write_text("pw\n")
    env = {
        "API_INTERNAL_URL": "https://api:8200",
        "JOBS_URL": "https://insights-worker:8100/jobs",
        "TAP_URL": "wss://tap-receiver:9300/tap",
        "ESL_HOST": "freeswitch",
        "ESL_PORT": "8022",
    }
    link, controller = app.build(env, tmp_path)
    assert (link.host, link.port) == ("freeswitch", 8022)
    assert controller.tap_url == env["TAP_URL"]
    with pytest.raises(ValueError):
        app.build({**env, "TAP_URL": "ws://tap-receiver:9300/tap"}, tmp_path)
