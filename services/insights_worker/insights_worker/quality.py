"""Audio measures of the baseline recording, per channel (left = caller, right = agent).

Energy based, on the samples as recorded (no resampling, which would hide clipped peaks).
Every threshold is here and in docs/QUALITY.md.
"""

import io
import wave

import numpy as np
from insights.schemas import AudioQuality, ChannelQuality, QualityFlag, Span

FRAME_S = 0.02
FLOOR_DBFS = -100.0  # frames of digital silence are clamped here
FULL_SCALE = 32768.0  # 0 dBFS = RMS of a full-scale square wave (the dBov reference)
NOISE_PERCENTILE = 10  # the noise floor is the level of the quietest 10% of frames
SPEECH_GATE_DBFS = -50.0  # a frame is speech when at least this loud ...
SPEECH_ABOVE_FLOOR_DB = 10.0  # ... and this far above the channel's noise floor
HANGOVER_S = 0.3  # pauses shorter than this inside speech do not end it
LOW_LEVEL_DBFS = -36.0  # 10 dB either side of the -26 dBov nominal speech level
HIGH_LEVEL_DBFS = -16.0
NOISY_DBFS = -50.0
CLIP_ABS = 32000  # below the G.711 decode ceilings (mu-law 32124, A-law 32256)
CLIP_RUN = 3  # consecutive samples at the ceiling with one sign; single peaks are legal
CLIPPING_SHARE = 0.001  # of speech samples
LONG_SILENCE_S = 5.0  # neither side speaks
TALK_OVER_S = 1.0  # both sides speak; shorter overlaps are backchannels ("mhm")
MAX_SPANS = 50
CHUNK_FRAMES = 500  # 10 s read per pass


def _runs(values: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(starts, lengths, values) of the runs of equal values."""
    if not len(values):
        return (np.empty(0, int),) * 2 + (values,)
    starts = np.r_[0, np.flatnonzero(np.diff(values)) + 1]
    return starts, np.diff(np.r_[starts, len(values)]), values[starts]


def _clipped(x: np.ndarray) -> int:
    # shortcut: a run split by a 10 s chunk boundary is missed; negligible for a share of speech.
    ceiling = np.where(x >= CLIP_ABS, 1, np.where(x <= -CLIP_ABS, -1, 0))
    _, lengths, values = _runs(ceiling)
    return int(lengths[(values != 0) & (lengths >= CLIP_RUN)].sum())


def _db(power: np.ndarray | float) -> np.ndarray:
    return np.asarray(np.maximum(10 * np.log10(np.maximum(power, 1e-12) / FULL_SCALE**2), FLOOR_DBFS))


def _bridge(active: np.ndarray, frames: int) -> np.ndarray:
    """Fills inactive gaps shorter than `frames` that lie between active frames."""
    out = active.copy()
    starts, lengths, values = _runs(active)
    for start, length, value in zip(starts, lengths, values, strict=True):
        if not value and length < frames and start > 0 and start + length < len(active):
            out[start : start + length] = True
    return out


def _spans(mask: np.ndarray, min_s: float) -> list[Span]:
    starts, lengths, values = _runs(mask)
    keep = values & (lengths * FRAME_S >= min_s)
    pairs = zip(starts[keep], lengths[keep], strict=True)
    return [Span(t=round(s * FRAME_S, 2), len_s=round(n * FRAME_S, 2)) for s, n in pairs]


def _channel(power: np.ndarray, peak: int, clipped: int, frame: int) -> tuple[ChannelQuality, np.ndarray]:
    if peak == 0:
        none = ChannelQuality(
            speech_s=0, speech_level_dbfs=None, peak_dbfs=None, noise_floor_dbfs=None,
            clipped_samples=0, clipped_share=None, flags=["no_signal"],
        )  # fmt: skip
        return none, np.zeros(len(power), bool)
    db = _db(power)
    floor = float(np.percentile(db, NOISE_PERCENTILE))
    active = db >= max(SPEECH_GATE_DBFS, floor + SPEECH_ABOVE_FLOOR_DB)
    level = float(_db(power[active].mean())) if active.any() else None
    share = min(clipped / (active.sum() * frame), 1.0) if active.any() else None
    flags: list[QualityFlag] = []
    if level is not None and level < LOW_LEVEL_DBFS:
        flags.append("low_level")
    if level is not None and level > HIGH_LEVEL_DBFS:
        flags.append("high_level")
    if share is not None and share > CLIPPING_SHARE:
        flags.append("clipping")
    if floor > NOISY_DBFS:
        flags.append("noisy")
    result = ChannelQuality(
        speech_s=round(active.sum() * FRAME_S, 2),
        speech_level_dbfs=None if level is None else round(level, 1),
        peak_dbfs=round(min(20 * np.log10(peak / FULL_SCALE), 0.0), 1),
        noise_floor_dbfs=round(floor, 1),
        clipped_samples=clipped,
        clipped_share=None if share is None else round(share, 5),
        flags=flags,
    )
    return result, _bridge(active, round(HANGOVER_S / FRAME_S))


def measure(data: bytes) -> AudioQuality:
    """Raises on audio it cannot read (the same checks as audio.split_stereo)."""
    with wave.open(io.BytesIO(data)) as w:
        rate = w.getframerate()
        if w.getnchannels() != 2 or w.getsampwidth() != 2 or not 8000 <= rate <= 48000:
            raise ValueError("expected 16-bit stereo PCM at 8-48 kHz")
        frame = round(rate * FRAME_S)
        powers: list[list[np.ndarray]] = [[], []]
        peaks, clipped = [0, 0], [0, 0]
        # One chunk at a time, so memory stays bounded however long the call is.
        while raw := w.readframes(CHUNK_FRAMES * frame):
            samples = np.frombuffer(raw[: len(raw) // 4 * 4], dtype=np.int16).reshape(-1, 2)
            chunk = samples[: len(samples) // frame * frame].astype(np.int32)  # no int16 overflow
            if not len(chunk):
                break  # the partial frame at the end
            for ch in (0, 1):
                x = chunk[:, ch]
                powers[ch].append((x.astype(np.float64) ** 2).reshape(-1, frame).mean(axis=1))
                peaks[ch] = max(peaks[ch], int(np.abs(x).max()))
                clipped[ch] += _clipped(x)
    caller, caller_active = _channel(np.concatenate([np.empty(0), *powers[0]]), peaks[0], clipped[0], frame)
    agent, agent_active = _channel(np.concatenate([np.empty(0), *powers[1]]), peaks[1], clipped[1], frame)
    silences = _spans(~(caller_active | agent_active), LONG_SILENCE_S)
    overlaps = _spans(caller_active & agent_active, TALK_OVER_S)
    return AudioQuality(
        caller=caller,
        agent=agent,
        long_silences=silences[:MAX_SPANS],
        long_silence_s=round(sum(s.len_s for s in silences), 2),
        talk_over_count=len(overlaps),
        talk_over_s=round(sum(s.len_s for s in overlaps), 2),
    )
