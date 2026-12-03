import json
import struct
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

UUID = "6f1c2b3a-1111-4222-8333-944455556666"


class AtomicFile:
    def __init__(self, target: Path) -> None:
        self.target = target
        self.tmp = target.with_name(target.name + ".tmp")
        self.f = self.tmp.open("wb")

    def __getattr__(self, name: str) -> Any:
        return getattr(self.f, name)

    def close(self) -> None:
        self.f.close()
        self.tmp.replace(self.target)


class FakeStorage:
    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, key: str) -> Path:
        return self.root / key

    def open_writer(self, key: str) -> BinaryIO:
        p = self.path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        return AtomicFile(p)  # type: ignore[return-value]

    def put(self, key: str, data: bytes) -> None:
        w = self.open_writer(key)
        w.write(data)
        w.close()


def call_prefix(uuid: str, started_at: datetime) -> str:
    return f"{started_at:%Y/%m/%d}/{uuid}"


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
