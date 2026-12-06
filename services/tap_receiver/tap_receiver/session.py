"""One call's tap-stereo.wav and tap-stats.json. Survives reconnects; owned by the server.

Audio goes straight into a hidden .part file, header first, and is renamed into place at finalize.
A crash leaves the .part file, which recover() publishes. Opening, write() and finalizing do disk
work: the server runs all three off the event loop, one at a time per call.
"""

import json
import logging
import os
import struct
import wave
from pathlib import Path
from typing import Protocol

from tap_receiver.protocol import Frame, ProtocolError

log = logging.getLogger(__name__)

SAMPLES_PER_MS = 16
FRAME_MS = 20
MAX_GAP_MS = 10 * 60 * 1000  # one hostile seq or ts must not write gigabytes of silence
MAX_CALL_MS = 4 * 60 * 60 * 1000
MAX_GAPS_LISTED = 1000
PAUSE_FILL_MS = 100  # smaller ts jumps are capture jitter
HEADER_BYTES = 44
WAV_NAME = "tap-stereo.wav"
PART_NAME = ".tap-stereo.wav.part"  # hidden from Storage.list
COPY_NAME = ".tap-stereo.wav.copy"


class Storage(Protocol):
    def path(self, key: str) -> Path: ...
    def put(self, key: str, data: bytes) -> None: ...


def _header(data_bytes: int) -> bytes:
    """Canonical 16 kHz stereo 16-bit PCM WAV header."""
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", HEADER_BYTES - 8 + data_bytes, b"WAVE",
        b"fmt ", 16, 1, 2, 16000, 64000, 4, 16,
        b"data", data_bytes,
    )  # fmt: skip


def _create(path: Path) -> None:
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640)
    with os.fdopen(fd, "wb") as f:
        os.fchmod(f.fileno(), 0o640)
        f.write(_header(0))


def _publish(part: Path) -> bool:
    """Sets the sizes from what is on disk and renames into place. False if it may not be durable."""
    durable = True
    try:
        with part.open("r+b") as f:
            data = max(f.seek(0, os.SEEK_END) - HEADER_BYTES, 0) // 4 * 4
            f.truncate(HEADER_BYTES + data)
            f.seek(0)
            f.write(_header(data))
            f.flush()
            os.fsync(f.fileno())
    except OSError as e:
        durable = False
        log.error("tap audio not synced: %s", type(e).__name__)
    os.replace(part, part.with_name(WAV_NAME))
    return durable


def _read_stats(
    storage: Storage, prefix: str
) -> tuple[int, int, int, list[dict[str, int]], int | None] | None:
    try:
        stats = json.loads(storage.path(f"{prefix}/tap-stats.json").read_bytes())
        next_seq = stats.get("next_seq")  # absent in files written before it existed
        return (
            int(stats["frames_received"]),
            int(stats["frames_missing"]),
            int(stats["reconnects"]),
            list(stats["gaps"]),
            next_seq if type(next_seq) is int and 0 <= next_seq <= 2**32 else None,
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _put_stats(
    storage: Storage,
    prefix: str,
    received: int,
    missing: int,
    reconnects: int,
    gaps: list[dict[str, int]],
    complete: bool,
    next_seq: int | None,
) -> None:
    stats = {
        "frames_received": received,
        "frames_missing": missing,
        "reconnects": reconnects,
        "gaps": gaps,
        "complete": complete,
        "next_seq": next_seq,
    }
    storage.put(f"{prefix}/tap-stats.json", json.dumps(stats).encode())


def recover(storage: Storage, prefix: str) -> None:
    """Publishes the audio a crash (or a failed finalize) left behind."""
    part = storage.path(f"{prefix}/{PART_NAME}")
    storage.path(f"{prefix}/{COPY_NAME}").unlink(missing_ok=True)
    if not part.is_file():
        return
    samples = max(part.stat().st_size - HEADER_BYTES, 0) // 4
    if not samples:
        part.unlink()  # nothing in it; keep whatever was published before
        return
    _publish(part)
    received, missing, reconnects, gaps, _ = _read_stats(storage, prefix) or (0, 0, 0, [], None)
    # the counters died with the process: frames_received then includes any silence, and the
    # seq the audio reached is unknown, so the next resume takes its loss from ts_ms
    _put_stats(storage, prefix, max(received, samples // 320), missing, reconnects, gaps, False, None)
    log.warning("recovered tap audio", extra={"call_uuid": prefix.rsplit("/", 1)[-1]})


class CallSession:
    """Opening continues any audio already saved for this call; nothing earlier is overwritten."""

    def __init__(self, storage: Storage, prefix: str, resumed: bool = False, last_seq: int | None = None):
        self._storage = storage
        self._prefix = prefix
        self._wav_path = storage.path(f"{prefix}/{WAV_NAME}")
        self._part = storage.path(f"{prefix}/{PART_NAME}")
        self.received = self.missing = self.reconnects = 0
        self.gaps: list[dict[str, int]] = []
        self.pos = 0  # samples per channel written
        self.next_seq = 0
        self.closed = False
        self._base_ms = 0  # where this tap's ts_ms 0 falls in the file
        # a resumed tap may have run on for a long time that we never saw
        self._first_may_jump = resumed
        self._pause: tuple[int, int | None] | None = None  # (from, to) in ts_ms, until audio passes it
        self._saved_seq: int | None = None  # next_seq of the audio saved before this opening
        self._part.parent.mkdir(parents=True, exist_ok=True)
        recover(storage, prefix)
        continued = self._wav_path.is_file() and self._reload()
        if not continued:
            _create(self._part)
        self._file = self._part.open("r+b")
        # the client's last_seq may be ahead of what reached the disk. With the saved next_seq, seq
        # holes count that loss, also at a stop with no frame; without it the first frame after
        # reopening takes its loss from ts_ms against the file.
        self._trust_ts = resumed and continued and self._saved_seq is None
        if resumed:
            self.next_seq = 0 if last_seq is None else last_seq + 1
            if continued and self._saved_seq is not None:
                self.next_seq = self._saved_seq
            if not continued:
                self._lost(self.next_seq * FRAME_MS, self.next_seq)
        elif continued:  # a new tap on a call that already has audio: append to it
            self._base_ms = self.pos // SAMPLES_PER_MS
        if resumed or continued:
            self.reconnects += 1

    def _reload(self) -> bool:
        """Copies the saved audio into a new .part. The published file stays until finalize."""
        copy = self._part.with_name(COPY_NAME)
        try:
            with wave.open(str(self._wav_path), "rb") as old:
                _create(copy)
                with copy.open("ab") as out:
                    while chunk := old.readframes(16000):
                        out.write(chunk)
                        self.pos += len(chunk) // 4
        except (wave.Error, EOFError):
            log.warning("previous tap audio unreadable; kept aside")
            copy.unlink(missing_ok=True)
            self.pos = 0
            os.replace(self._wav_path, self._wav_path.with_name("tap-stereo.unreadable.wav"))
            return False
        except BaseException:
            copy.unlink(missing_ok=True)
            raise
        # renamed only when whole, so recover() never publishes a shorter copy over the original
        os.replace(copy, self._part)
        stats = _read_stats(self._storage, self._prefix)
        if stats:
            self.received, self.missing, self.reconnects, self.gaps, self._saved_seq = stats
        return True

    def reconnected(self) -> None:
        self.reconnects += 1
        self._first_may_jump = True

    def _lost(self, len_ms: int, frames: int) -> None:
        if frames <= 0:
            return
        self.missing += frames
        if len(self.gaps) < MAX_GAPS_LISTED:
            self.gaps.append({"at_ms": self.pos // SAMPLES_PER_MS, "len_ms": len_ms})

    def pause(self, ts_ms: int) -> None:
        self._pause = (self._pause[0] if self._pause else ts_ms, None)

    def resume(self, ts_ms: int) -> None:
        if self._pause:
            self._pause = (self._pause[0], max(ts_ms, self._pause[0]))

    def _paused_ms(self, ts_ms: int) -> int | None:
        """Length of the pause that lies before this frame; None if no pause does."""
        if not self._pause:
            return None
        start, end = self._pause
        # frames captured before the pause can still arrive after the event
        if ts_ms < (start + PAUSE_FILL_MS if end is None else max(end - FRAME_MS, start)):
            return None
        self._pause = None
        return (ts_ms if end is None else end) - start

    def write(self, frame: Frame) -> int | None:
        """Appends a frame. Returns its sample position, or None if it was ignored."""
        if self.closed or frame.seq < self.next_seq:
            return None
        hole = frame.seq - self.next_seq
        pos_ms = self.pos // SAMPLES_PER_MS
        behind = self._base_ms + frame.ts_ms - pos_ms
        paused = self._paused_ms(frame.ts_ms)
        # Paused time is silence, not loss. seq may or may not advance over it, so loss comes from
        # the time the pause does not explain, never more than the seq hole.
        unexplained = 0 if paused is None else (behind - paused + FRAME_MS // 2) // FRAME_MS
        lost = hole if paused is None else min(hole, max(unexplained, 0))
        if self._trust_ts and paused is None:
            lost = max(hole, behind // FRAME_MS)
        jitter = 0 if paused is not None or self._trust_ts else PAUSE_FILL_MS
        fill_ms = max(lost * FRAME_MS, behind // FRAME_MS * FRAME_MS if behind >= jitter else 0)
        # pause time is explained, so only the whole-call cap bounds it
        limit = MAX_CALL_MS if self._first_may_jump else MAX_GAP_MS
        if fill_ms - (paused or 0) > limit or pos_ms + fill_ms >= MAX_CALL_MS:
            raise ProtocolError("gap or call too long")
        offset = self.pos + fill_ms * SAMPLES_PER_MS
        if fill_ms:
            self._file.truncate(HEADER_BYTES + offset * 4)  # extends with zeros, without writing them
        self._file.seek(HEADER_BYTES + offset * 4)
        self._file.write(frame.pcm)
        self._file.flush()  # to the OS, so a crash of this process keeps it
        self._first_may_jump = self._trust_ts = False
        self._lost(lost * FRAME_MS, lost)
        self.pos = offset + len(frame.pcm) // 4
        self.received += 1
        self.next_seq = frame.seq + 1
        return offset

    def stopped(self, frames_sent: int, frames_dropped: int) -> None:
        """Counts the tail the client captured but never delivered as missing.

        Every captured frame has a seq and was either sent or dropped, so their sum is the seq count.
        Holes before next_seq are already counted, so loss mid-call is not counted twice.
        """
        tail = frames_sent + frames_dropped - self.next_seq
        self._lost(tail * FRAME_MS, tail)

    def finalize(self, complete: bool) -> None:
        """Always closes the file and writes stats; a .part that cannot be renamed stays for recover()."""
        if self.closed:
            return
        self.closed = True
        closed = durable = False
        try:
            try:
                self._file.close()
                closed = True
            finally:
                # next_seq null until the final stats land: a crash after the publish below must not
                # leave an older next_seq beside newer audio, so the next resume uses the ts_ms rule
                stats = (self.received, self.missing, self.reconnects, self.gaps)
                _put_stats(self._storage, self._prefix, *stats, False, None)
                durable = _publish(self._part) and closed
        finally:
            _put_stats(
                self._storage,
                self._prefix,
                self.received,
                self.missing,
                self.reconnects,
                self.gaps,
                complete and durable,
                self.next_seq,
            )
