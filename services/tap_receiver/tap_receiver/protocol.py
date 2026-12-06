"""audio-tap.v1 parsing (mod_audio_tap docs/PROTOCOL.md). Every input is hostile."""

import json
import re
import struct
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

SUBPROTOCOL = "audio-tap.v1"
PCM_BYTES = 1280  # 16000 / 50 * 2 channels * 2 bytes
_HEADER = struct.Struct(">BBHIQ")
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_FORMAT = {"encoding": "L16", "rate": 16000, "channels": 2, "layout": ["caller", "agent"], "frame_ms": 20}
_EVENTS = {"pause", "resume", "dtmf", "hold", "unhold"}


class ProtocolError(Exception):
    pass


@dataclass(frozen=True)
class Frame:
    seq: int
    ts_ms: int
    pcm: bytes


@dataclass(frozen=True)
class Start:
    call_uuid: str
    call_started_at: datetime  # UTC; selects the call folder
    resumed: bool
    last_seq: int | None


@dataclass(frozen=True)
class TapEvent:
    event: str
    ts_ms: int


@dataclass(frozen=True)
class Stop:
    frames_sent: int | None  # None: absent or invalid
    frames_dropped: int | None


def parse_frame(data: bytes) -> Frame:
    if len(data) != _HEADER.size + PCM_BYTES:
        raise ProtocolError("bad frame length")
    version, flags, reserved, seq, ts_ms = _HEADER.unpack_from(data)
    if version != 1 or flags & ~1 or reserved:
        raise ProtocolError("bad frame header")
    return Frame(seq, ts_ms, data[_HEADER.size :])


def _time(value: object) -> datetime | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(UTC) if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def parse_text(text: str) -> Start | TapEvent | Stop | None:
    """None for unknown types and events, which receivers ignore (PROTOCOL.md, "Client text messages")."""
    try:
        msg = json.loads(text)
    except (ValueError, RecursionError) as e:
        raise ProtocolError("bad JSON") from e
    if not isinstance(msg, dict):
        raise ProtocolError("not an object")
    kind = msg.get("type")
    if kind == "stop":
        return Stop(_count(msg.get("frames_sent")), _count(msg.get("frames_dropped")))
    if kind == "event":
        return _parse_event(msg)
    if kind == "start":
        return _parse_start(msg)
    if not isinstance(kind, str):
        raise ProtocolError("no type")
    return None


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**32 else None


def _parse_event(msg: dict[str, object]) -> TapEvent | None:
    event, ts_ms = msg.get("event"), msg.get("ts_ms")
    if not isinstance(event, str) or event not in _EVENTS:
        return None
    if type(ts_ms) is not int or not 0 <= ts_ms < 2**63:
        if event in ("pause", "resume"):  # the timeline depends on it
            raise ProtocolError("bad ts_ms")
        ts_ms = 0
    return TapEvent(event, ts_ms)


def _parse_start(msg: dict[str, object]) -> Start:
    version, uuid = msg.get("version"), msg.get("call_uuid")
    resumed, last_seq, metadata = msg.get("resumed"), msg.get("last_seq"), msg.get("metadata")
    if type(version) is not int or version != 1:
        raise ProtocolError("unsupported version")
    if msg.get("tap") != "default":
        raise ProtocolError("unsupported tap name")
    if not isinstance(uuid, str) or not UUID_RE.fullmatch(uuid):
        raise ProtocolError("bad call_uuid")
    fmt = msg.get("format")  # unknown members are ignored
    if not isinstance(fmt, dict) or any(fmt.get(key) != value for key, value in _FORMAT.items()):
        raise ProtocolError("unsupported format")
    if not isinstance(resumed, bool):
        raise ProtocolError("bad resumed")
    if last_seq is not None and (type(last_seq) is not int or not 0 <= last_seq < 2**32):
        raise ProtocolError("bad last_seq")
    if not isinstance(metadata, dict):
        raise ProtocolError("bad metadata")
    tap_started = _time(msg.get("started_at"))
    if tap_started is None:
        raise ProtocolError("bad started_at")
    # rec-controller passes the call start so both services pick the same UTC date folder.
    call_started = _time(metadata.get("call_started_at"))
    if call_started is None or abs(call_started - tap_started) > timedelta(days=1):
        call_started = tap_started
    return Start(uuid.lower(), call_started, resumed, last_seq)
