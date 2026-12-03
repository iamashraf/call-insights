import json
import struct
from typing import Any

UUID = "6f1c2b3a-1111-4222-8333-944455556666"


def start_msg(**over: Any) -> str:
    msg = {
        "type": "start",
        "version": 1,
        "tap": "default",
        "call_uuid": UUID,
        "sip_call_id": "abc",
        "caller": "1001",
        "callee": "1000",
        "started_at": "2026-12-02T10:00:00Z",
        "format": {
            "encoding": "L16",
            "rate": 16000,
            "channels": 2,
            "layout": ["caller", "agent"],
            "frame_ms": 20,
        },
        "resumed": False,
        "last_seq": None,
        "metadata": {},
    }
    msg.update(over)
    return json.dumps(msg)


def frame(seq: int, ts: int | None = None, fill: int = 1, flags: int = 0) -> bytes:
    head = struct.pack(">BBHIQ", 1, flags, 0, seq, seq * 20 if ts is None else ts)
    return head + struct.pack("<hh", fill, -fill) * 320
