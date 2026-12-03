import json
import wave

import pytest
from tap_fakes import UUID, FakeStorage, frame
from tap_receiver.protocol import ProtocolError, parse_frame
from tap_receiver.session import CallSession

PREFIX = f"2026/12/02/{UUID}"


def read_wav(storage: FakeStorage) -> tuple[int, bytes]:
    with wave.open(str(storage.path(f"{PREFIX}/tap-stereo.wav"))) as w:
        assert (w.getnchannels(), w.getframerate(), w.getsampwidth()) == (2, 16000, 2)
        return w.getnframes(), w.readframes(w.getnframes())


def stats(storage: FakeStorage) -> dict[str, object]:
    data: dict[str, object] = json.loads(storage.path(f"{PREFIX}/tap-stats.json").read_bytes())
    return data


def feed(s: CallSession, seq: int, ts: int | None = None) -> None:
    s.write(parse_frame(frame(seq, ts)))


def test_writes_wav_and_stats(storage: FakeStorage) -> None:
    s = CallSession(storage, PREFIX)
    for i in range(50):
        feed(s, i)
    s.finalize(complete=True)
    s.finalize(complete=False)  # idempotent
    assert read_wav(storage)[0] == 50 * 320
    assert stats(storage) == {
        "frames_received": 50,
        "frames_missing": 0,
        "reconnects": 0,
        "gaps": [],
        "complete": True,
    }


def test_seq_hole_is_filled_with_silence_and_recorded(storage: FakeStorage) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0)
    feed(s, 3)
    s.finalize(complete=True)
    n, pcm = read_wav(storage)
    assert n == 4 * 320
    assert pcm[1280 : 3 * 1280] == bytes(2560)
    assert stats(storage)["frames_missing"] == 2
    assert stats(storage)["gaps"] == [{"at_ms": 20, "len_ms": 40}]


def test_duplicate_and_backward_seq_ignored(storage: FakeStorage) -> None:
    s = CallSession(storage, PREFIX)
    for seq in (0, 1, 1, 0):
        feed(s, seq)
    s.finalize(complete=True)
    assert read_wav(storage)[0] == 2 * 320


def test_pause_keeps_timeline_without_counting_loss(storage: FakeStorage) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0, ts=0)
    feed(s, 1, ts=1000)
    s.finalize(complete=True)
    assert read_wav(storage)[0] == 1020 * 16
    assert stats(storage)["frames_missing"] == 0


@pytest.mark.parametrize(("seq", "ts"), [(2**32 - 1, 20), (1, 2**63)])
def test_huge_jump_is_rejected_not_written(storage: FakeStorage, seq: int, ts: int) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0)
    with pytest.raises(ProtocolError):
        feed(s, seq, ts=ts)
    s.finalize(complete=False)
    assert read_wav(storage)[0] == 320


def test_reopen_after_finalize_appends(storage: FakeStorage) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0)
    feed(s, 1)
    s.finalize(complete=False)
    s2 = CallSession(storage, PREFIX, resumed=True, last_seq=1)
    feed(s2, 3)
    s2.finalize(complete=True)
    n, pcm = read_wav(storage)
    assert n == 4 * 320
    assert pcm[:4] != bytes(4)
    assert stats(storage) == {
        "frames_received": 3,
        "frames_missing": 1,
        "reconnects": 1,
        "gaps": [{"at_ms": 40, "len_ms": 20}],
        "complete": True,
    }


def test_resume_with_no_previous_file_records_lost_head(storage: FakeStorage) -> None:
    s = CallSession(storage, PREFIX, resumed=True, last_seq=9)
    feed(s, 10)
    s.finalize(complete=True)
    assert read_wav(storage)[0] == 11 * 320
    assert stats(storage)["frames_missing"] == 10


def test_sink_gets_position_and_audio_including_silence_offsets(storage: FakeStorage) -> None:
    seen: list[tuple[int, int]] = []
    s = CallSession(storage, PREFIX, sink=lambda off, pcm: seen.append((off, len(pcm))))
    feed(s, 0)
    feed(s, 2)
    assert seen == [(0, 1280), (640, 1280)]
    s.finalize(complete=True)


def test_corrupt_previous_wav_does_not_stop_the_tap(storage: FakeStorage) -> None:
    storage.put(f"{PREFIX}/tap-stereo.wav", b"garbage")
    s = CallSession(storage, PREFIX, resumed=True, last_seq=4)
    feed(s, 5)
    s.finalize(complete=True)
    assert read_wav(storage)[0] == 6 * 320
    assert stats(storage)["frames_missing"] == 5
