"""Utterance segmentation with Silero VAD (extra `vad`, loaded on first use)."""

import importlib
from collections import deque
from collections.abc import Callable

RATE = 16000
FRAME_SAMPLES = 512  # Silero's required chunk size at 16 kHz
FRAME_BYTES = FRAME_SAMPLES * 2
FRAME_S = FRAME_SAMPLES / RATE
_ON, _OFF = 0.5, 0.35  # hysteresis
_PAD = 6  # frames kept before the first and after the last speech frame (~190 ms)
_MIN_SPEECH = 8  # frames; shorter bursts are noise (~250 ms)

SpeechProb = Callable[[bytes], float]


def _silero() -> SpeechProb:
    silero = importlib.import_module("silero_vad")
    torch = importlib.import_module("torch")
    np = importlib.import_module("numpy")
    model = silero.load_silero_vad()  # stateful: one instance per audio stream

    def prob(frame: bytes) -> float:
        audio = np.frombuffer(frame, dtype=np.int16).astype(np.float32) / 32768.0
        with torch.no_grad():
            return float(model(torch.from_numpy(audio), RATE).item())

    return prob


class Segmenter:
    """One audio stream. feed() 16 kHz mono s16le; returns finished (start_s, pcm) utterances."""

    def __init__(
        self, speech_prob: SpeechProb | None = None, *, silence_ms: int = 600, max_s: float = 15.0
    ) -> None:
        self._prob = speech_prob or _silero()
        self._silence_frames = -(-silence_ms // int(FRAME_S * 1000))
        self._max_frames = int(max_s / FRAME_S)
        self._buf = bytearray()
        self._pre: deque[bytes] = deque(maxlen=_PAD)
        self._utt: list[bytes] = []
        self._index = self._start = self._speech = self._silence = 0

    def feed(self, pcm16k: bytes) -> list[tuple[float, bytes]]:
        self._buf += pcm16k
        out: list[tuple[float, bytes]] = []
        while len(self._buf) >= FRAME_BYTES:
            frame = bytes(self._buf[:FRAME_BYTES])
            del self._buf[:FRAME_BYTES]
            out += self._frame(frame)
        return out

    def flush(self) -> list[tuple[float, bytes]]:
        """Emit the utterance in progress; call when the stream ends."""
        return self._emit()

    def _frame(self, frame: bytes) -> list[tuple[float, bytes]]:
        p = self._prob(frame)
        index, self._index = self._index, self._index + 1
        if not self._utt:
            if p < _ON:
                self._pre.append(frame)
                return []
            self._start = index - len(self._pre)
            self._utt = [*self._pre]
            self._pre.clear()
        self._utt.append(frame)
        if p >= _OFF:
            self._speech += 1
            self._silence = 0
        else:
            self._silence += 1
        if self._silence >= self._silence_frames or len(self._utt) >= self._max_frames:
            return self._emit()
        return []

    def _emit(self) -> list[tuple[float, bytes]]:
        keep = len(self._utt) - max(self._silence - _PAD, 0)
        out = [(self._start * FRAME_S, b"".join(self._utt[:keep]))] if self._speech >= _MIN_SPEECH else []
        self._utt = []
        self._speech = self._silence = 0
        return out
