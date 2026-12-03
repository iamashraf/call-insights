"""One call's tap-stereo.wav and tap-stats.json. Survives reconnects; owned by the server."""

import json
import logging
import wave
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, Protocol

from tap_receiver.protocol import Frame, ProtocolError

log = logging.getLogger(__name__)

SAMPLES_PER_MS = 16
FRAME_MS = 20
MAX_GAP_MS = 10 * 60 * 1000  # one hostile seq or ts must not write gigabytes of silence
MAX_CALL_MS = 4 * 60 * 60 * 1000
MAX_GAPS_LISTED = 1000
PAUSE_FILL_MS = 100  # smaller ts jumps are capture jitter

Sink = Callable[[int, bytes], None]  # (sample offset, stereo PCM); must not block


class Storage(Protocol):
    def path(self, key: str) -> Path: ...
    def open_writer(self, key: str) -> BinaryIO: ...
    def put(self, key: str, data: bytes) -> None: ...


class CallSession:
    # shortcut: audio is published when the session finalizes, so a hard crash (not SIGTERM) loses
    # what was received before it. Use a recoverable partial file if that has to survive.
    def __init__(
        self,
        storage: Storage,
        prefix: str,
        resumed: bool = False,
        last_seq: int | None = None,
        sink: Sink | None = None,
    ) -> None:
        self._storage = storage
        self._wav_key = f"{prefix}/tap-stereo.wav"
        self._stats_key = f"{prefix}/tap-stats.json"
        self.sink = sink
        self.received = self.missing = self.reconnects = 0
        self.gaps: list[dict[str, int]] = []
        self.pos = 0  # samples per channel written
        self.next_seq = 0
        self.closed = False
        self._first_may_jump = False
        self._pause: tuple[int, int | None] | None = None  # (from, to) in ts_ms, until audio passes it
        previous = storage.path(self._wav_key)
        has_previous = resumed and previous.is_file()
        self._file = storage.open_writer(self._wav_key)
        self._wav = wave.open(self._file, "wb")
        self._wav.setnchannels(2)
        self._wav.setsampwidth(2)
        self._wav.setframerate(16000)
        if not resumed:
            return
        self.next_seq = 0 if last_seq is None else last_seq + 1
        try:
            reloaded = has_previous and self._reload(previous)
        except BaseException as e:
            # discard: a writer left open would publish the partial copy over the previous audio
            self._file.__exit__(type(e), e, e.__traceback__)
            raise
        if not reloaded:
            self._first_may_jump = True
            self._lost(self.next_seq * FRAME_MS, self.next_seq)
        self.reconnects += 1

    def _reload(self, previous: Path) -> bool:
        try:
            with wave.open(str(previous), "rb") as old:
                while chunk := old.readframes(16000):
                    self._wav.writeframesraw(chunk)
                    self.pos += len(chunk) // 4
        except (wave.Error, EOFError):
            log.warning("previous tap audio unreadable")
            return False
        try:
            stats = json.loads(self._storage.path(self._stats_key).read_bytes())
            self.received = int(stats["frames_received"])
            self.missing = int(stats["frames_missing"])
            self.reconnects = int(stats["reconnects"])
            self.gaps = list(stats["gaps"])
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("previous tap stats unreadable")
        return True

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

    def write(self, frame: Frame) -> None:
        if self.closed or frame.seq < self.next_seq:
            return
        hole = frame.seq - self.next_seq
        pos_ms = self.pos // SAMPLES_PER_MS
        behind = frame.ts_ms - pos_ms
        paused = self._paused_ms(frame.ts_ms)
        # Paused time is silence, not loss. seq may or may not advance over it, so loss comes from
        # the time the pause does not explain, never more than the seq hole.
        unexplained = 0 if paused is None else (behind - paused + FRAME_MS // 2) // FRAME_MS
        lost = hole if paused is None else min(hole, max(unexplained, 0))
        jitter = 0 if paused is not None else PAUSE_FILL_MS
        fill_ms = max(lost * FRAME_MS, behind // FRAME_MS * FRAME_MS if behind >= jitter else 0)
        limit = MAX_CALL_MS if self._first_may_jump else MAX_GAP_MS
        if fill_ms > limit or pos_ms + fill_ms >= MAX_CALL_MS:
            raise ProtocolError("gap or call too long")
        self._first_may_jump = False
        self._lost(lost * FRAME_MS, lost)
        self._silence(fill_ms * SAMPLES_PER_MS)
        offset = self.pos
        self._wav.writeframesraw(frame.pcm)
        self.pos += len(frame.pcm) // 4
        self.received += 1
        self.next_seq = frame.seq + 1
        if self.sink:
            self.sink(offset, frame.pcm)

    def _silence(self, samples: int) -> None:
        self.pos += samples
        while samples > 0:
            n = min(samples, 16000)
            self._wav.writeframesraw(bytes(n * 4))
            samples -= n

    def finalize(self, complete: bool) -> None:
        if self.closed:
            return
        self.closed = True
        self._wav.close()  # patches the sizes; leaves our file object open
        self._file.close()  # publishes atomically
        stats = {
            "frames_received": self.received,
            "frames_missing": self.missing,
            "reconnects": self.reconnects,
            "gaps": self.gaps,
            "complete": complete,
        }
        self._storage.put(self._stats_key, json.dumps(stats).encode())
