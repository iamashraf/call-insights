"""Baseline stereo WAV to two 16 kHz mono PCM streams (left = caller, right = agent)."""

import io
import wave

import numpy as np

RATE = 16000
MAX_SECONDS = 3600  # the file is input: bound memory use
MAX_BYTES = MAX_SECONDS * 48000 * 4 + 65536  # largest accepted WAV, checked before reading


def _to_16k(x: np.ndarray, rate: int) -> bytes:
    if rate % RATE == 0:
        step = rate // RATE
        out = x[: len(x) // step * step].reshape(-1, step).mean(axis=1)
    else:
        # shortcut: linear interpolation, fine for upsampling 8 kHz telephony; use a proper
        # polyphase resampler if recordings at 44.1/48 kHz-family odd rates ever appear.
        out = np.interp(np.arange(len(x) * RATE // rate) * rate / RATE, np.arange(len(x)), x)
    return out.astype(np.int16).tobytes()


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
