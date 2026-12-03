import asyncio
from collections.abc import Awaitable, Callable
from urllib.parse import quote

import pytest
from scenario_runner import esl

OUT = "11111111-1111-1111-1111-111111111111"
IN = "22222222-2222-2222-2222-222222222222"


def event(headers: dict[str, str], body: str = "") -> bytes:
    """Framed as mod_event_socket does: URL-encoded headers, optional body, outer Content-Length."""
    inner = "".join(f"{k}: {quote(v)}\n" for k, v in headers.items())
    inner += f"Content-Length: {len(body)}\n\n{body}" if body else "\n"
    return f"Content-Length: {len(inner)}\nContent-Type: text/event-plain\n\n{inner}".encode()


def answer(uuid: str, direction: str, call_id: str) -> bytes:
    return event(
        {
            "Event-Name": "CHANNEL_ANSWER",
            "Unique-ID": uuid,
            "Call-Direction": direction,
            "variable_sip_call_id": call_id,
        }
    )


def reply(text: str) -> bytes:
    return f"Content-Type: command/reply\nReply-Text: {text}\n\n".encode()


class FakeSwitch:
    def __init__(self, after_originate: list[bytes], password: str = "pw", mute: bool = False) -> None:  # noqa: S107
        self.mute = mute  # never replies to originate
        self.after_originate = after_originate
        self.password = password
        self.commands: list[str] = []

    async def __call__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"Content-Type: auth/request\n\n")
        while data := await reader.readline():
            command = data.decode().rstrip("\n")
            await reader.readline()
            self.commands.append(command)
            if command.startswith("userauth "):
                ok = command == f"userauth scenario-runner@esl:{self.password}"
                writer.write(reply("+OK accepted" if ok else "-ERR invalid"))
            elif command.startswith("event "):
                writer.write(reply("+OK event listener enabled plain"))
            elif command.startswith("bgapi originate") and not self.mute:
                writer.write(reply("+OK Job-UUID: j\nJob-UUID: j"))
                self.originate = command
                writer.write(b"".join(self.after_originate))
            elif not command.startswith("bgapi originate"):
                writer.write(reply("+OK"))
        writer.close()


def run(switch: FakeSwitch, call: Callable[[int], Awaitable[str]]) -> str:
    async def main() -> str:
        server = await asyncio.start_server(switch, "127.0.0.1", 0)
        async with server:
            return await call(server.sockets[0].getsockname()[1])

    return asyncio.run(main())


def start(port: int, password: str = "pw", timeout_s: float = 5) -> Awaitable[str]:  # noqa: S107
    return esl.originate_scenario(
        "billing-dispute", "/scenarios/billing-dispute/caller.wav",
        host="127.0.0.1", port=port, password=password, ssl_context=None, uuid=OUT, timeout_s=timeout_s,
    )  # fmt: skip


def test_returns_inbound_uuid_matched_by_sip_call_id() -> None:
    switch = FakeSwitch(
        [
            answer("other", "inbound", "someone-else"),
            answer(IN, "inbound", "abc@host"),
            answer(OUT, "outbound", "abc@host"),
        ]
    )
    assert run(switch, start) == IN
    assert switch.commands[:2] == [
        "userauth scenario-runner@esl:pw",
        "event plain CHANNEL_ANSWER BACKGROUND_JOB",
    ]
    assert switch.originate == (
        "bgapi originate {origination_uuid=" + OUT + ",ignore_early_media=true,originate_timeout=30,"
        "rtp_secure_media=mandatory:AES_CM_128_HMAC_SHA1_80,origination_caller_id_number=1900,"
        "sip_h_X-Scenario=billing-dispute}sofia/generator/5000@kamailio:5062;transport=tls "
        "&playback(/scenarios/billing-dispute/caller.wav)"
    )


def test_ignores_other_connections_background_jobs() -> None:
    # BACKGROUND_JOB goes to every subscriber, e.g. rec-controller's failing `bgapi audio_tap`.
    switch = FakeSwitch(
        [
            event({"Event-Name": "BACKGROUND_JOB", "Job-UUID": "foreign"}, "-ERR no such channel\n"),
            answer(IN, "inbound", "abc@host"),
            answer(OUT, "outbound", "abc@host"),
        ]
    )
    assert run(switch, start) == IN


def test_originate_failure() -> None:
    switch = FakeSwitch([event({"Event-Name": "BACKGROUND_JOB", "Job-UUID": "j"}, "-ERR USER_BUSY\n")])
    with pytest.raises(esl.EslError, match="USER_BUSY"):
        run(switch, start)


def test_bad_password() -> None:
    with pytest.raises(esl.EslError, match="auth"):
        run(FakeSwitch([]), lambda p: start(p, password="nope"))


def test_timeout_hangs_up_the_generator_leg() -> None:
    switch = FakeSwitch([])
    with pytest.raises(esl.EslError, match="timed out"):
        run(switch, lambda p: start(p, timeout_s=0.2))
    assert switch.commands[-1] == f"bgapi uuid_kill {OUT}"


def test_timeout_before_the_originate_reply_also_hangs_up() -> None:
    switch = FakeSwitch([], mute=True)
    with pytest.raises(esl.EslError, match="timed out"):
        run(switch, lambda p: start(p, timeout_s=0.2))
    assert switch.commands[-1] == f"bgapi uuid_kill {OUT}"


def test_oversized_message_rejected() -> None:
    switch = FakeSwitch([b"Content-Length: 999999999\nContent-Type: text/event-plain\n\n"])
    with pytest.raises(esl.EslError):
        run(switch, start)


@pytest.mark.parametrize(
    ("scenario", "path", "password"),
    [
        ("a}b", "/s/c.wav", "pw"),
        ("a", "/s/c.wav)\n\napi shutdown", "pw"),
        ("a", "/s c.wav", "pw"),
        ("a", "/s/c.wav", "p\n\nw"),
    ],
)
def test_injection_rejected_before_connecting(scenario: str, path: str, password: str) -> None:
    with pytest.raises(ValueError):
        asyncio.run(
            esl.originate_scenario(
                scenario, path, host="127.0.0.1", port=1, password=password, ssl_context=None, uuid=OUT
            )
        )
