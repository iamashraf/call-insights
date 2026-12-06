import contextlib
import json
import os
import wave

import pytest
from insights.storage import LocalStorage
from tap_fakes import UUID, frame
from tap_receiver.protocol import ProtocolError, parse_frame
from tap_receiver.session import CallSession, recover

PREFIX = f"2026/12/02/{UUID}"


def read_wav(storage: LocalStorage) -> tuple[int, bytes]:
    with wave.open(str(storage.path(f"{PREFIX}/tap-stereo.wav"))) as w:
        assert (w.getnchannels(), w.getframerate(), w.getsampwidth()) == (2, 16000, 2)
        return w.getnframes(), w.readframes(w.getnframes())


def stats(storage: LocalStorage) -> dict[str, object]:
    data: dict[str, object] = json.loads(storage.path(f"{PREFIX}/tap-stats.json").read_bytes())
    return data


def feed(s: CallSession, seq: int, ts: int | None = None) -> None:
    s.write(parse_frame(frame(seq, ts)))


def test_writes_wav_and_stats(storage: LocalStorage) -> None:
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
        "next_seq": 50,
    }


def test_seq_hole_is_filled_with_silence_and_recorded(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0)
    feed(s, 3)
    s.finalize(complete=True)
    n, pcm = read_wav(storage)
    assert n == 4 * 320
    assert pcm[1280 : 3 * 1280] == bytes(2560)
    assert stats(storage)["frames_missing"] == 2
    assert stats(storage)["gaps"] == [{"at_ms": 20, "len_ms": 40}]


def test_duplicate_and_backward_seq_ignored(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    for seq in (0, 1, 1, 0):
        feed(s, seq)
    s.finalize(complete=True)
    assert read_wav(storage)[0] == 2 * 320


def test_pause_keeps_timeline_without_counting_loss(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0, ts=0)
    feed(s, 1, ts=1000)
    s.finalize(complete=True)
    assert read_wav(storage)[0] == 1020 * 16
    assert stats(storage)["frames_missing"] == 0


@pytest.mark.parametrize(("seq", "ts"), [(2**32 - 1, 20), (1, 2**63)])
def test_huge_jump_is_rejected_not_written(storage: LocalStorage, seq: int, ts: int) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0)
    with pytest.raises(ProtocolError):
        feed(s, seq, ts=ts)
    s.finalize(complete=False)
    assert read_wav(storage)[0] == 320


def test_reopen_after_finalize_appends(storage: LocalStorage) -> None:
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
        "next_seq": 4,
    }


def test_resume_with_no_previous_file_records_lost_head(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX, resumed=True, last_seq=9)
    feed(s, 10)
    s.finalize(complete=True)
    assert read_wav(storage)[0] == 11 * 320
    assert stats(storage)["frames_missing"] == 10


def test_write_returns_the_position_including_silence(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    assert s.write(parse_frame(frame(0))) == 0
    assert s.write(parse_frame(frame(2))) == 640
    assert s.write(parse_frame(frame(2))) is None
    s.finalize(complete=True)


def test_corrupt_previous_wav_does_not_stop_the_tap(storage: LocalStorage) -> None:
    storage.put(f"{PREFIX}/tap-stereo.wav", b"garbage")
    s = CallSession(storage, PREFIX, resumed=True, last_seq=4)
    feed(s, 5)
    s.finalize(complete=True)
    assert read_wav(storage)[0] == 6 * 320
    assert stats(storage)["frames_missing"] == 5


@pytest.mark.parametrize("seq_after", [1, 51])  # seq may or may not advance while paused
def test_paused_span_is_silence_not_loss(storage: LocalStorage, seq_after: int) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0, ts=0)
    s.pause(20)
    s.resume(1020)
    feed(s, seq_after, ts=1020)
    s.finalize(complete=True)
    n, pcm = read_wav(storage)
    assert n == 1040 * 16
    assert pcm[1280 : 1020 * 64] == bytes(1020 * 64 - 1280)
    assert (stats(storage)["frames_missing"], stats(storage)["gaps"]) == (0, [])


def test_loss_next_to_a_pause_is_still_counted(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0, ts=0)
    s.pause(60)
    s.resume(1060)
    feed(s, 53, ts=1060)  # seq advanced over 50 paused frames, and 2 more were lost
    s.finalize(complete=True)
    assert stats(storage)["frames_missing"] == 2


def test_frames_in_flight_before_a_pause_and_a_missed_resume(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    s.pause(40)
    feed(s, 0, ts=0)  # captured before the pause, arrives after it
    feed(s, 1, ts=20)
    feed(s, 2, ts=540)  # no resume seen
    feed(s, 4, ts=580)  # the pause is over: this hole is loss
    s.finalize(complete=True)
    assert stats(storage)["frames_missing"] == 1
    assert read_wav(storage)[0] == 600 * 16


def test_loss_next_to_a_pause_when_seq_does_not_advance_over_it(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0, ts=0)
    s.pause(60)
    s.resume(1060)
    feed(s, 3, ts=1060)  # frames 1 and 2 lost before the pause; paused audio got no seq
    s.finalize(complete=True)
    assert stats(storage)["frames_missing"] == 2
    assert read_wav(storage)[0] == 1080 * 16


PART = f"{PREFIX}/.tap-stereo.wav.part"


def test_audio_is_on_disk_before_finalize(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0)
    feed(s, 1)
    data = storage.path(PART).read_bytes()
    assert data[:4] == b"RIFF" and len(data) == 44 + 2 * 1280
    s.finalize(complete=True)
    assert not storage.path(PART).exists()


def test_crashed_session_is_recovered(storage: LocalStorage) -> None:
    crashed = CallSession(storage, PREFIX)
    feed(crashed, 0)
    feed(crashed, 1)
    with storage.path(PART).open("ab") as f:
        f.write(b"xy")  # cut off mid-sample by the crash
    recover(storage, PREFIX)
    assert read_wav(storage)[0] == 2 * 320
    assert stats(storage)["complete"] is False and stats(storage)["frames_received"] == 2
    assert not storage.path(PART).exists()


def test_resume_after_a_crash_keeps_the_audio(storage: LocalStorage) -> None:
    feed(CallSession(storage, PREFIX), 0)
    s = CallSession(storage, PREFIX, resumed=True, last_seq=0)
    feed(s, 1)
    s.finalize(complete=True)
    n, pcm = read_wav(storage)
    assert n == 2 * 320 and pcm[:4] != bytes(4)


def test_fresh_start_after_finalize_appends(storage: LocalStorage) -> None:
    first = CallSession(storage, PREFIX)
    feed(first, 0)
    feed(first, 1)
    first.finalize(complete=True)
    again = CallSession(storage, PREFIX)
    feed(again, 0)
    again.finalize(complete=True)
    n, pcm = read_wav(storage)
    assert n == 3 * 320 and pcm[:4] != bytes(4)
    assert stats(storage)["frames_received"] == 3 and stats(storage)["reconnects"] == 1


def test_unreadable_previous_audio_is_kept_aside(storage: LocalStorage) -> None:
    storage.put(f"{PREFIX}/tap-stereo.wav", b"garbage")
    s = CallSession(storage, PREFIX)
    s.finalize(complete=True)
    assert storage.path(f"{PREFIX}/tap-stereo.unreadable.wav").read_bytes() == b"garbage"


def test_long_pause_is_not_limited_by_the_gap_cap(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0, ts=0)
    s.pause(20)
    s.resume(30 * 60 * 1000)
    feed(s, 1, ts=30 * 60 * 1000)
    s.finalize(complete=True)
    assert read_wav_frames(storage) == (30 * 60 * 1000 + 20) * 16
    assert stats(storage)["frames_missing"] == 0


def test_pause_longer_than_the_call_cap_is_refused(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    s.pause(20)
    with pytest.raises(ProtocolError):
        feed(s, 0, ts=5 * 60 * 60 * 1000)
    s.finalize(complete=False)


def test_first_frame_after_a_reconnect_may_jump(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0)
    s.reconnected()
    feed(s, 1, ts=20 * 60 * 1000)
    s.finalize(complete=True)


def test_silence_is_not_written_byte_by_byte(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    sizes: list[int] = []
    real = s._file.write

    def spy(data: bytes) -> int:
        sizes.append(len(data))
        return real(data)

    s._file.write = spy  # type: ignore[method-assign,assignment]
    feed(s, 0)
    feed(s, 1, ts=9 * 60 * 1000)
    assert sizes == [1280, 1280]
    s.finalize(complete=True)
    assert read_wav_frames(storage) == (9 * 60 * 1000 + 20) * 16


@pytest.mark.parametrize(("broken", "published"), [("fsync", True), ("replace", False)])
def test_finalize_failure_closes_the_file_and_still_writes_stats(
    storage: LocalStorage, monkeypatch: pytest.MonkeyPatch, broken: str, published: bool
) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0)
    real = getattr(os, broken)
    calls: list[object] = []

    def fail(*args: object) -> None:
        # LocalStorage.put syncs and renames too, so only the audio's sync (second, after the
        # stats written before the publish) or rename fails
        calls.append(args[0])
        if (broken == "fsync" and len(calls) == 2) or str(args[0]).endswith(".part"):
            raise OSError("disk")
        real(*args)

    monkeypatch.setattr(os, broken, fail)
    with contextlib.nullcontext() if published else pytest.raises(OSError):
        s.finalize(complete=True)  # raises for the server to log, after the stats are written
    monkeypatch.undo()
    assert s._file.closed
    assert stats(storage)["complete"] is False
    names = sorted(p.name for p in storage.path(PREFIX).iterdir())
    if published:
        assert names == ["tap-stats.json", "tap-stereo.wav"]
    else:  # the audio stays where the next start recovers it
        assert names == [".tap-stereo.wav.part", "tap-stats.json"]
        recover(storage, PREFIX)
        assert read_wav(storage)[0] == 320


def read_wav_frames(storage: LocalStorage) -> int:
    with wave.open(str(storage.path(f"{PREFIX}/tap-stereo.wav"))) as w:
        return int(w.getnframes())


def test_a_failed_close_still_publishes_but_is_not_complete(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0)
    real = s._file.close

    def fail() -> None:
        real()
        raise OSError("flush failed")

    s._file.close = fail  # type: ignore[method-assign]
    with pytest.raises(OSError):
        s.finalize(complete=True)
    assert read_wav(storage)[0] == 320 and stats(storage)["complete"] is False


def test_reopen_counts_loss_even_when_last_seq_is_ahead_of_the_file(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0)
    feed(s, 1)
    s.finalize(complete=False)
    again = CallSession(storage, PREFIX, resumed=True, last_seq=5)  # 2..5 were sent, never saved
    feed(again, 6)
    feed(again, 7)
    again.finalize(complete=True)
    assert stats(storage)["frames_missing"] == 4
    assert stats(storage)["gaps"] == [{"at_ms": 40, "len_ms": 80}]
    assert read_wav(storage)[0] == 8 * 320


@pytest.mark.parametrize(
    ("sent", "dropped", "missing"),
    [
        (15, 5, 10),  # 20 seqs existed, 10 arrived
        (10, 5, 5),
        (10, 0, 0),
        (2, 0, 0),  # fewer than arrived: nothing to add
    ],
)
def test_stop_counts_the_tail_from_the_seq_count(
    storage: LocalStorage, sent: int, dropped: int, missing: int
) -> None:
    s = CallSession(storage, PREFIX)
    for i in range(10):
        feed(s, i)
    s.stopped(sent, dropped)
    s.finalize(complete=True)
    assert stats(storage)["frames_missing"] == missing


def test_restart_then_stop_with_no_frame_counts_what_the_old_receiver_lost(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    for i in range(5):
        feed(s, i)
    s.finalize(complete=False)  # the receiver stops; frames 5..7 reach no one
    again = CallSession(storage, PREFIX, resumed=True, last_seq=7)
    again.stopped(8, 0)
    again.finalize(complete=True)
    assert stats(storage)["frames_missing"] == 3
    assert stats(storage)["gaps"] == [{"at_ms": 100, "len_ms": 60}]


def test_stats_without_next_seq_still_reopen(storage: LocalStorage) -> None:
    s = CallSession(storage, PREFIX)
    feed(s, 0)
    feed(s, 1)
    s.finalize(complete=False)
    old = stats(storage)
    del old["next_seq"]  # written before next_seq existed
    storage.put(f"{PREFIX}/tap-stats.json", json.dumps(old).encode())
    again = CallSession(storage, PREFIX, resumed=True, last_seq=5)
    feed(again, 6)  # loss taken from ts_ms, as before
    again.finalize(complete=True)
    assert stats(storage)["frames_missing"] == 4


def test_stats_lost_after_publish_fall_back_to_the_ts_rule(
    storage: LocalStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = CallSession(storage, PREFIX)
    for i in range(5):
        feed(first, i)
    first.finalize(complete=False)  # stats say next_seq 5
    second = CallSession(storage, PREFIX, resumed=True, last_seq=4)
    for i in range(5, 10):
        feed(second, i)
    real = storage.put

    def crash_after_publish(key: str, data: bytes) -> None:
        if storage.path(f"{PREFIX}/tap-stereo.wav").is_file() and not storage.path(PART).exists():
            raise OSError("crash")  # the audio is published; the final stats never land
        real(key, data)

    monkeypatch.setattr(storage, "put", crash_after_publish)
    with pytest.raises(OSError):
        second.finalize(complete=True)
    monkeypatch.undo()
    assert read_wav(storage)[0] == 10 * 320
    third = CallSession(storage, PREFIX, resumed=True, last_seq=12)  # 10..12 lost
    feed(third, 13)
    third.finalize(complete=True)
    assert read_wav(storage)[0] == 14 * 320  # not padded from a stale next_seq 5
    assert stats(storage)["frames_missing"] == 3
