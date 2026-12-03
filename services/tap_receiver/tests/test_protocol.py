import json
from datetime import UTC, datetime

import pytest
from tap_fakes import UUID, frame, start_msg
from tap_receiver.protocol import ProtocolError, Start, Stop, TapEvent, parse_frame, parse_text


def test_frame_header_from_protocol_doc() -> None:
    head = bytes.fromhex("01 00 00 00 00 00 00 01 00 00 00 00 00 00 00 14")
    f = parse_frame(head + bytes(1280))
    assert (f.seq, f.ts_ms, len(f.pcm)) == (1, 20, 1280)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        frame(0)[:-1],
        frame(0) + b"\0",
        b"\x02" + frame(0)[1:],  # version
        frame(0, flags=2),  # unknown flag bit
        frame(0)[:2] + b"\x00\x01" + frame(0)[4:],  # reserved
    ],
)
def test_bad_frames_rejected(data: bytes) -> None:
    with pytest.raises(ProtocolError):
        parse_frame(data)


def test_start_parsed_and_folder_date_from_metadata() -> None:
    s = parse_text(start_msg(metadata={"call_started_at": "2026-12-01T23:59:59+00:00"}))
    assert isinstance(s, Start)
    assert s.call_uuid == UUID
    assert s.call_started_at == datetime(2026, 12, 1, 23, 59, 59, tzinfo=UTC)


@pytest.mark.parametrize(
    "meta", [{}, {"call_started_at": "junk"}, {"call_started_at": "1999-01-01T00:00:00Z"}]
)
def test_folder_date_falls_back_to_tap_start(meta: dict[str, str]) -> None:
    s = parse_text(start_msg(metadata=meta))
    assert isinstance(s, Start)
    assert s.call_started_at == datetime(2026, 12, 2, 10, tzinfo=UTC)


@pytest.mark.parametrize(
    "over",
    [
        {"version": 2},
        {"version": True},
        {"tap": "other"},
        {"call_uuid": "../../etc/passwd"},
        {"call_uuid": UUID + "\n"},
        {"call_uuid": 5},
        {"started_at": "yesterday"},
        {"started_at": "2026-12-02T10:00:00"},
        {"resumed": "no"},
        {"last_seq": -1},
        {"last_seq": 2**32},
        {"metadata": []},
        {
            "format": {
                "encoding": "L16",
                "rate": 8000,
                "channels": 2,
                "layout": ["caller", "agent"],
                "frame_ms": 20,
            }
        },
        {
            "format": {
                "encoding": "L16",
                "rate": 16000,
                "channels": 2,
                "layout": ["agent", "caller"],
                "frame_ms": 20,
            }
        },
        {"format": None},
    ],
)
def test_bad_start_rejected(over: dict[str, object]) -> None:
    with pytest.raises(ProtocolError):
        parse_text(start_msg(**over))


@pytest.mark.parametrize("text", ["", "[]", "{", '{"type":"nope"}', "[" * 20000, '{"type":["start"]}'])
def test_bad_text_rejected(text: str) -> None:
    with pytest.raises(ProtocolError):
        parse_text(text)


def test_event_and_stop() -> None:
    assert parse_text(json.dumps({"type": "event", "event": "pause", "ts_ms": 5})) == TapEvent("pause")
    assert parse_text('{"type":"stop","reason":"hangup","frames_sent":1,"frames_dropped":0}') == Stop()
