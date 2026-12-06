"""Baseline stereo WAV to two 16 kHz mono PCM streams (left = caller, right = agent)."""

import io
import wave

import numpy as np

RATE = 16000
MAX_SECONDS = 3600
MAX_BYTES = MAX_SECONDS * 48000 * 4 + 65536
CHUNK = 1 << 18


def _to_16k(x: np.ndarray, rate: int) -> bytes:
    out = np.empty(len(x) * RATE // rate, dtype=np.int16)
    for a in range(0, len(out), CHUNK):
        b = min(a + CHUNK, len(out))
        if rate % RATE == 0:
            step = rate // RATE
            out[a:b] = x[a * step : b * step].reshape(-1, step).mean(axis=1)
        else:
            at = np.arange(a, b) * rate / RATE
            lo, hi = a * rate // RATE, min(int(at[-1]) + 2, len(x))
            out[a:b] = np.interp(at, np.arange(lo, hi), x[lo:hi])
    return out.tobytes()


def split_stereo(data: bytes) -> tuple[bytes, bytes]:
    with wave.open(io.BytesIO(data)) as w:
        rate = w.getframerate()
        if w.getnchannels() != 2 or w.getsampwidth() != 2 or not 8000 <= rate <= 48000:
            raise ValueError("expected 16-bit stereo PCM at 8-48 kHz")
        if w.getnframes() > rate * MAX_SECONDS:
            raise ValueError("recording too long")
        raw = w.readframes(w.getnframes())
    frames = np.frombuffer(raw[: len(raw) // 4 * 4], dtype=np.int16).reshape(-1, 2)
    return _to_16k(frames[:, 0], rate), _to_16k(frames[:, 1], rate)


def wav_bytes(pcm16k: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm16k)
    return buf.getvalue()


def clip(pcm16k: bytes, start_s: float, end_s: float) -> bytes:
    return pcm16k[int(start_s * RATE) * 2 : int(end_s * RATE) * 2]
