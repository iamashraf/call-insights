import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import trustme
from insights.storage import LocalStorage, call_prefix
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
    assert received[0] == "userauth rec-controller@esl:pw"
    assert received[2] == "bgapi audio_tap x start y {}"
    assert handled == [{"Event-Name": "CHANNEL_ANSWER"}]


PROBE = "bgapi uuid_exists 00000000-0000-0000-0000-000000000000"


@pytest.mark.parametrize("replies", [False, True])
def test_a_silent_connection_is_probed_and_dropped_only_if_unanswered(replies: bool) -> None:
    """FreeSWITCH can vanish without closing the socket, and an idle one sends nothing either."""
    probes: list[str] = []

    async def freeswitch(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        ok = b"Content-Type: command/reply\nReply-Text: +OK\n\n"
        writer.write(b"Content-Type: auth/request\n\n")
        try:
            for _ in range(2):
                await reader.readuntil(b"\n\n")
                writer.write(ok)
            while True:
                probes.append((await reader.readuntil(b"\n\n")).decode().strip())
                if replies:
                    writer.write(ok)
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()

    async def handle(event: dict[str, Any]) -> None:
        pass

    async def main() -> None:
        server = await asyncio.start_server(freeswitch, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        link = app.EslLink("127.0.0.1", port, None, "pw", idle_s=0.1)
        session = asyncio.create_task(link.session(handle))
        done, _ = await asyncio.wait({session}, timeout=0.8)
        if replies:
            assert not done and len(probes) >= 3
            session.cancel()
        else:
            assert done and isinstance(session.exception(), EslError)
        await asyncio.wait({session})
        server.close()

    asyncio.run(main())
    assert set(probes) == {PROBE}


def test_compose_gives_rec_controller_an_init_process() -> None:
    """Python as PID 1 has no SIGTERM handler, so the kernel drops the signal."""
    compose = (Path(__file__).parents[3] / "compose.yaml").read_text()
    service = compose.split("\n  rec-controller:\n")[1].split("\n\n")[0]
    assert "\n    init: true" in service


def test_build_wires_insights(tmp_path: Path) -> None:
    ca = trustme.CA()
    ca.cert_pem.write_to_path(tmp_path / "ca.crt")
    leaf = ca.issue_cert("rec-controller")
    leaf.cert_chain_pems[0].write_to_path(tmp_path / "tls.crt")
    leaf.private_key_pem.write_to_path(tmp_path / "tls.key")
    (tmp_path / "esl_password").write_text("pw\n")
    env = {
        "DATA_DIR": str(tmp_path),
        "API_INTERNAL_URL": "https://api:8200",
        "JOBS_URL": "https://insights-worker:8100/jobs",
        "TAP_URL": "wss://tap-receiver:9300/tap",
        "ESL_HOST": "freeswitch",
        "ESL_PORT": "8022",
    }
    link, controller = app.build(env, tmp_path)
    assert (link.host, link.port) == ("freeswitch", 8022)
    assert controller.tap_url == env["TAP_URL"]
    assert controller.call_prefix is call_prefix
    assert isinstance(controller.storage, LocalStorage)
    with pytest.raises(ValueError):
        app.build({**env, "TAP_URL": "ws://tap-receiver:9300/tap"}, tmp_path)
