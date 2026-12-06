from datetime import UTC, datetime

import pytest
from tap_fakes import UUID, frame, start_msg
from tap_receiver.protocol import ProtocolError, Start, Stop, TapEvent, parse_frame, parse_text


def test_frame_header_from_protocol_doc() -> None:
    head = bytes.fromhex("01 00 00 00 00 00 00 01 00 00 00 00 00 00 00 14")
    f = parse_frame(head + bytes(1280))
    assert (f.seq, f.ts_ms, len(f.pcm)) == (1, 20, 1280)


def test_gap_flag_is_accepted() -> None:
    assert parse_frame(frame(5, flags=1)).seq == 5  # bit 0: first frame after a gap, resume or reconnect


@pytest.mark.parametrize(
    "data",
    [
        b"",
        frame(0)[:-1],
        frame(0) + b"\0",
        b"\x02" + frame(0)[1:],  # version
        frame(0, flags=2),  # unknown flag bits: PROTOCOL.md says other bits are 0
        frame(0, flags=4),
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


def test_uppercase_uuid_is_lowercased() -> None:
    s = parse_text(start_msg(call_uuid=UUID.upper()))
    assert isinstance(s, Start) and s.call_uuid == UUID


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
        {"call_uuid": UUID + "0"},  # the module allows 256 characters; folders need the canonical 36
        {"call_uuid": UUID + "a" * 220},  # 256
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


@pytest.mark.parametrize("text", ["", "[]", "{", "{}", "[" * 20000, '{"type":["start"]}'])
def test_bad_text_rejected(text: str) -> None:
    with pytest.raises(ProtocolError):
        parse_text(text)


def test_event_and_stop_examples_from_protocol_doc() -> None:
    assert parse_text('{"type":"event","event":"pause","ts_ms":5120}') == TapEvent("pause", 5120)
    assert parse_text('{"type":"event","event":"resume","ts_ms":6120}') == TapEvent("resume", 6120)
    dtmf = '{"type":"event","event":"dtmf","ts_ms":7300,"digit":"5","duration_ms":160}'
    assert parse_text(dtmf) == TapEvent("dtmf", 7300)
    stop = '{"type":"stop","reason":"hangup","frames_sent":1500,"frames_dropped":0}'
    assert parse_text(stop) == Stop(frames_sent=1500, frames_dropped=0)
    assert parse_text('{"type":"event","event":"hold","ts_ms":1000}') == TapEvent("hold", 1000)
    assert parse_text('{"type":"event","event":"unhold","ts_ms":1000}') == TapEvent("unhold", 1000)


@pytest.mark.parametrize("bad", ['"5"', "-1", "1.5", "true", "null", str(2**32), "[]"])
def test_bad_stop_counts_are_unknown_not_errors(bad: str) -> None:
    stop = parse_text(f'{{"type":"stop","reason":"api","frames_sent":{bad},"frames_dropped":{bad}}}')
    assert stop == Stop(frames_sent=None, frames_dropped=None)
    assert parse_text('{"type":"stop"}') == Stop(frames_sent=None, frames_dropped=None)


def test_events_off_the_timeline_keep_a_bad_ts_as_zero() -> None:
    assert parse_text('{"type":"event","event":"hold","ts_ms":null}') == TapEvent("hold", 0)


@pytest.mark.parametrize(
    "text",
    [
        '{"type":"nope"}',
        '{"type":"event","event":"later","ts_ms":1}',
        '{"type":"event","event":["x"]}',
        '{"type":"event","event":"mute","ts_ms":1}',  # conference mute: not supported, so unknown
        '{"type":"event","event":"unmute","ts_ms":null}',
    ],
)
def test_unknown_types_and_events_are_ignored(text: str) -> None:
    assert parse_text(text) is None


@pytest.mark.parametrize("ts", ["null", "-1", "1.5", '"5"', "true"])
def test_pause_needs_a_valid_ts(ts: str) -> None:
    with pytest.raises(ProtocolError):
        parse_text(f'{{"type":"event","event":"pause","ts_ms":{ts}}}')


def test_unknown_members_are_ignored() -> None:
    fmt = {
        "encoding": "L16",
        "rate": 16000,
        "channels": 2,
        "layout": ["caller", "agent"],
        "frame_ms": 20,
        "later": 1,
    }
    assert isinstance(parse_text(start_msg(format=fmt, later=True)), Start)
