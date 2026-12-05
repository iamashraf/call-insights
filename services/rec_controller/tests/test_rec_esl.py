import asyncio
import json
from typing import Any

import pytest
from rec_controller.esl import SUBSCRIBE, EslError, events, login, read_message


def packet(headers: str, body: bytes = b"") -> bytes:
    length = f"Content-Length: {len(body)}\n" if body else ""
    return f"{headers}\n{length}\n".encode() + body


def reader(*packets: bytes) -> asyncio.StreamReader:
    r = asyncio.StreamReader()
    r.feed_data(b"".join(packets))
    r.feed_eof()
    return r


class Writer:
    def __init__(self) -> None:
        self.sent = b""

    def write(self, data: bytes) -> None:
        self.sent += data

    async def drain(self) -> None:
        pass


AUTH = packet("Content-Type: auth/request")
OK = packet("Content-Type: command/reply\nReply-Text: +OK accepted")


def test_login_authenticates_then_subscribes() -> None:
    async def main() -> None:
        w = Writer()
        await login(reader(AUTH, OK, OK), w, "pw")
        assert w.sent == f"userauth rec-controller@esl:pw\n\n{SUBSCRIBE}\n\n".encode()
        assert SUBSCRIBE.startswith("event json CHANNEL_ANSWER RECORD_STOP CHANNEL_HANGUP_COMPLETE ")
        custom = SUBSCRIBE.split(" CUSTOM ")[1].split()
        assert "audio_tap::connect_failed" in custom and all("*" not in c for c in custom)

    asyncio.run(main())


@pytest.mark.parametrize(
    "packets",
    [
        (OK,),
        (AUTH, packet("Content-Type: command/reply\nReply-Text: -ERR invalid")),
        (packet("Content-Type: text/rude-rejection", b"no\n"),),
    ],
)
def test_login_failures(packets: tuple[bytes, ...]) -> None:
    async def main() -> None:
        with pytest.raises(EslError):
            await login(reader(*packets), Writer(), "pw")

    asyncio.run(main())


def test_password_cannot_inject_commands() -> None:
    async def main() -> None:
        with pytest.raises(EslError):
            await login(reader(AUTH), Writer(), "pw\n\napi shutdown")

    asyncio.run(main())


@pytest.mark.parametrize(
    "data",
    [
        b"Content-Length: 99999999\n\n",
        b"Content-Length: -1\n\n",
        b"Content-Length: x\n\n",
        b"no colon here\n\n",
        b"A: b\n" * 200 + b"\n",
        b"A: " + b"x" * 100_000 + b"\n\n",
        b"Content-Length: 10\n\nabc",  # truncated body
        b"",
    ],
)
def test_hostile_framing(data: bytes) -> None:
    async def main() -> None:
        with pytest.raises((EslError, asyncio.IncompleteReadError)):
            await read_message(reader(data))

    asyncio.run(main())


def test_events_yields_json_events_only_and_ends_on_disconnect() -> None:
    event = {"Event-Name": "CHANNEL_ANSWER", "Unique-ID": "u"}

    async def main() -> None:
        got: list[dict[str, Any]] = []
        stream = reader(
            packet("Content-Type: command/reply\nReply-Text: +OK Job-UUID: 1\nJob-UUID: 1"),
            packet("Content-Type: text/event-json", json.dumps(event).encode()),
            packet("Content-Type: text/event-json", b"not json"),
            packet("Content-Type: text/event-json", b"[1]"),
            packet("Content-Type: text/disconnect-notice", b"bye\n"),
        )
        with pytest.raises(EslError):
            async for e in events(stream, Writer()):
                got.append(e)
        assert got == [event]

    asyncio.run(main())
