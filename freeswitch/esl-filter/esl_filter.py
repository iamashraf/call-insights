"""Deny-by-default filter in front of FreeSWITCH's event socket (stdlib only).

Runs in FreeSWITCH's network namespace between ghostunnel and 127.0.0.1:8021. Each listening
port serves one client identity (ghostunnel admits only that client's certificate on the
matching front port). A client command is forwarded only if it is one of the exact lines that
client's code builds (services/rec_controller/rec_controller/{esl,controller}.py,
services/scenario_runner/scenario_runner/esl.py). Anything else, including extra headers,
multi-line frames, oversized frames or non-ASCII, closes the connection.

FreeSWITCH's own allow-lists (directory/esl.xml) check only the command name: an allowed
`originate` could still run any app or API through channel variables (api_on_answer,
execute_on_answer), `&app(...)` or `${...}` expansion. This filter closes that gap.
"""

import argparse
import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass

MAX_FRAME = 4096
MAX_CONNECTIONS = 16
# A client that has not sent a valid userauth within this many seconds is dropped.
AUTH_TIMEOUT_S = 10.0
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# Characters of the ESL user passwords scripts/secrets.sh generates.
LOGIN_CHARS = r"[A-Za-z0-9]{16,128}"
SCENARIO_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
# rec_controller/controller.py _argument() keeps only these characters; call_started_at is ISO 8601.
META_VALUE = re.compile(r"[A-Za-z0-9._+@:~%!*()-]{0,256}")
META_KEYS = {"call_source", "caller", "callee", "sip_call_id", "call_started_at"}
_TAP_EVENTS = ("connect", "connect_failed", "disconnect", "reconnect", "overrun", "server_message", "stopped")
REC_SUBSCRIBE = "event json CHANNEL_ANSWER RECORD_STOP CHANNEL_HANGUP_COMPLETE BACKGROUND_JOB CUSTOM " + (
    " ".join(f"audio_tap::{name}" for name in _TAP_EVENTS)
)
RUNNER_SUBSCRIBE = "event plain CHANNEL_ANSWER BACKGROUND_JOB"
_ORIGINATE = re.compile(
    rf"bgapi originate \{{origination_uuid=({UUID}),ignore_early_media=true,originate_timeout=30,"
    r"rtp_secure_media=mandatory:AES_CM_128_HMAC_SHA1_80,origination_caller_id_number=1900,"
    r"sip_h_X-Scenario=([a-z0-9-]{1,64})\}sofia/generator/5000@kamailio:5062;transport=tls "
    r"&playback\(([A-Za-z0-9._/-]{1,512})\)"
)
_PRINTABLE = re.compile(r"[\x20-\x7e]+")
log = logging.getLogger("esl-filter")


@dataclass(frozen=True)
class Config:
    tap_url: str
    playback_dir: str


def parse_frame(frame: bytes) -> str | None:
    """A frame is one printable ASCII line followed by an empty line; anything else is None."""
    if not frame.endswith(b"\n\n"):
        return None
    body = frame[:-2]
    try:
        line = body.decode("ascii")
    except UnicodeDecodeError:
        return None
    if not _PRINTABLE.fullmatch(line):
        return None
    return line


def _tap_ok(line: str, cfg: Config) -> bool:
    prefix = re.match(rf"bgapi audio_tap {UUID} start ", line)
    if not prefix:
        return False
    rest = line[prefix.end() :]
    url = cfg.tap_url + " "
    if not rest.startswith(url):
        return False
    arg = rest[len(url) :]
    if "'" in arg or "\\" in arg or "${" in arg:
        return False
    try:
        obj = json.loads(arg)
    except ValueError:
        return False
    if not isinstance(obj, dict) or set(obj) != {"metadata"}:
        return False
    meta = obj["metadata"]
    if not isinstance(meta, dict) or not set(meta) <= META_KEYS:
        return False
    if not all(isinstance(v, str) and META_VALUE.fullmatch(v) for v in meta.values()):
        return False
    # Canonical form only: the exact serialization rec-controller produces.
    return json.dumps(obj, separators=(",", ":")) == arg


def _kill_ok(line: str, originated: frozenset[str]) -> bool:
    m = re.fullmatch(rf"bgapi uuid_kill ({UUID})", line)
    return m is not None and m.group(1) in originated


def _originate_ok(line: str, cfg: Config) -> bool:
    m = _ORIGINATE.fullmatch(line)
    if not m:
        return False
    scenario, playback = m.group(2), m.group(3)
    return bool(SCENARIO_ID.fullmatch(scenario)) and playback == f"{cfg.playback_dir}/{scenario}/caller.wav"


def originated_uuid(line: str) -> str | None:
    """The origination_uuid of an originate line, or None."""
    m = _ORIGINATE.fullmatch(line)
    return m.group(1) if m else None


def allowed(
    role: str, line: str, authed: bool, cfg: Config, originated: frozenset[str] = frozenset()
) -> bool:
    """originated: uuids this session has originated; uuid_kill is allowed only for those."""
    if not isinstance(line, str) or not _PRINTABLE.fullmatch(line) or len(line) > MAX_FRAME:
        return False
    if role == "rec-controller":
        if not authed:
            return re.fullmatch(rf"userauth rec-controller@esl:{LOGIN_CHARS}", line) is not None
        return (
            line == REC_SUBSCRIBE
            or re.fullmatch(rf"bgapi uuid_exists {UUID}", line) is not None
            or _tap_ok(line, cfg)
        )
    if role == "scenario-runner":
        if not authed:
            return re.fullmatch(rf"userauth scenario-runner@esl:{LOGIN_CHARS}", line) is not None
        return (
            line == RUNNER_SUBSCRIBE
            or _kill_ok(line, originated)
            or _originate_ok(line, cfg)
        )
    return False


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        writer.close()


async def _session(
    client_r: asyncio.StreamReader,
    client_w: asyncio.StreamWriter,
    role: str,
    up_host: str,
    up_port: int,
    cfg: Config,
    auth_timeout: float,
) -> None:
    try:
        up_r, up_w = await asyncio.open_connection(up_host, up_port)
    except OSError:
        client_w.close()
        return
    back = asyncio.create_task(_pump(up_r, client_w))
    authed = False
    originated: frozenset[str] = frozenset()
    try:
        while True:
            try:
                if authed:
                    frame = await client_r.readuntil(b"\n\n")
                else:
                    async with asyncio.timeout(auth_timeout):
                        frame = await client_r.readuntil(b"\n\n")
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, ValueError):
                break
            except TimeoutError:
                log.warning("no userauth from %s within %ss; closing", role, auth_timeout)
                break
            line = parse_frame(frame)
            if line is None or not allowed(role, line, authed, cfg, originated):
                # The first word only: userauth lines carry the password.
                word = (line or "").split(" ", 1)[0][:32]
                log.warning("refused a command from %s (%s); closing", role, word or "malformed frame")
                break
            authed = True
            if (new := originated_uuid(line)) is not None:
                originated |= {new}
            up_w.write(frame)
            await up_w.drain()
    finally:
        up_w.close()
        client_w.close()
        back.cancel()


async def serve(
    host: str,
    port: int,
    role: str,
    up_host: str,
    up_port: int,
    cfg: Config,
    auth_timeout: float = AUTH_TIMEOUT_S,
) -> asyncio.Server:
    slots = asyncio.Semaphore(MAX_CONNECTIONS)

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        if slots.locked():
            w.close()
            return
        async with slots:
            await _session(r, w, role, up_host, up_port, cfg, auth_timeout)

    return await asyncio.start_server(handle, host, port, limit=MAX_FRAME)


async def _main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    p.add_argument(
        "--route", action="append", required=True, help="host:port=role (rec-controller|scenario-runner)"
    )
    p.add_argument("--upstream", default="127.0.0.1:8021")
    a = p.parse_args()
    cfg = Config(
        tap_url=os.environ.get("TAP_URL", "wss://tap-receiver:9300/tap"),
        playback_dir=os.environ.get("PLAYBACK_DIR", "/scenarios"),
    )
    up_host, up_port = a.upstream.rsplit(":", 1)
    servers = []
    for route in a.route:
        addr, role = route.split("=", 1)
        if role not in ("rec-controller", "scenario-runner"):
            raise SystemExit(f"unknown role {role}")
        host, port = addr.rsplit(":", 1)
        servers.append(await serve(host, int(port), role, up_host, int(up_port), cfg))
        log.warning("listening on %s for %s", addr, role)
    await asyncio.gather(*(s.serve_forever() for s in servers))


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format='{"service":"esl-filter","level":"%(levelname)s","msg":"%(message)s"}'
    )
    asyncio.run(_main())
