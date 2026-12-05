import io
import wave

import numpy as np
import pytest
from insights.schemas import AudioQuality
from insights_worker import quality

RATE = 8000


def tone(seconds: float, rms_dbfs: float, freq: float = 440.0) -> np.ndarray:
    t = np.arange(int(seconds * RATE)) / RATE
    return np.sqrt(2) * 32768 * 10 ** (rms_dbfs / 20) * np.sin(2 * np.pi * freq * t)


def silence(seconds: float, rms_dbfs: float | None = None) -> np.ndarray:
    n = int(seconds * RATE)
    if rms_dbfs is None:
        return np.zeros(n)
    return np.random.default_rng(1).normal(0, 32768 * 10 ** (rms_dbfs / 20), n)


def wav(left: np.ndarray, right: np.ndarray, rate: int = RATE) -> bytes:
    frames = np.stack([left, right], axis=1).round().clip(-32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames.tobytes())
    return buf.getvalue()


def call() -> AudioQuality:
    """Caller talks 0-3 s, dead air 3-10 s, agent talks 10-16 s, both talk 14-16 s."""
    caller = np.concatenate([tone(3, -20), silence(11), tone(2, -20), silence(1)]) + silence(17, -70)
    agent = np.concatenate([silence(10), tone(6, -30, 300), silence(1)])
    return quality.measure(wav(caller, agent))


def test_levels_and_noise_floor_per_channel() -> None:
    q = call()
    assert q.caller.speech_level_dbfs == pytest.approx(-20, abs=0.5)
    assert q.caller.noise_floor_dbfs == pytest.approx(-70, abs=1.5)
    assert q.caller.peak_dbfs == pytest.approx(-17, abs=0.5)
    assert q.caller.speech_s == pytest.approx(5, abs=0.1)
    assert q.agent.speech_level_dbfs == pytest.approx(-30, abs=0.5)
    assert q.agent.noise_floor_dbfs == quality.FLOOR_DBFS  # digital silence, clamped
    assert q.caller.flags == q.agent.flags == []
    assert q.caller.clipped_samples == 0 and q.caller.clipped_share == 0


def test_long_silence_and_talk_over() -> None:
    q = call()
    [silence_] = q.long_silences
    assert (silence_.t, silence_.len_s) == (pytest.approx(3, abs=0.05), pytest.approx(7, abs=0.05))
    assert q.talk_over_count == 1 and q.talk_over_s == pytest.approx(2, abs=0.05)


def test_short_gaps_and_overlaps_do_not_count() -> None:
    # caller 0-2 s and 6.9-8.9 s (a 4.9 s gap), agent 8.4-9.7 s (0.5 s overlap)
    caller = np.concatenate([tone(2, -20), silence(4.9), tone(2, -20), silence(2.8)])
    agent = np.concatenate([silence(8.4), tone(1.3, -20, 300), silence(2)])
    q = quality.measure(wav(caller, agent))  # 0.5 s overlap is a backchannel, not talk-over
    assert q.long_silences == [] and q.talk_over_count == 0 and q.talk_over_s == 0


def test_flat_topped_runs_count_as_clipping_at_the_codec_ceiling() -> None:
    # G.711 mu-law decodes to at most +-32124, so the ceiling is below int16 full scale.
    speech = np.concatenate([silence(2), tone(2, 3).clip(-32124, 32124)])
    q = quality.measure(wav(speech, silence(4)))
    assert q.caller.clipped_samples > 0
    assert q.caller.clipped_share is not None and q.caller.clipped_share > quality.CLIPPING_SHARE
    assert "clipping" in q.caller.flags and "high_level" in q.caller.flags


def test_single_full_scale_peaks_are_not_clipping() -> None:
    speech = np.concatenate([silence(2), tone(2, -20)])
    speech[RATE * 2 :: 400] = 32767  # isolated samples, never 3 in a row
    q = quality.measure(wav(speech, silence(4)))
    assert q.caller.clipped_samples == 0 and q.caller.flags == []


def test_quiet_and_noisy_channels_are_flagged() -> None:
    q = quality.measure(wav(np.concatenate([tone(4, -45), silence(4)]) + silence(8, -75), silence(8, -40)))
    assert "low_level" in q.caller.flags
    assert "noisy" in q.agent.flags and q.agent.noise_floor_dbfs == pytest.approx(-40, abs=1)


@pytest.mark.parametrize("seconds", [0, 0.001, 3])
def test_channel_without_signal_is_unavailable_not_zero(seconds: float) -> None:
    q = quality.measure(wav(silence(seconds), silence(seconds)))
    for ch in (q.caller, q.agent):
        assert ch.flags == ["no_signal"]
        assert (ch.speech_level_dbfs, ch.peak_dbfs, ch.noise_floor_dbfs, ch.clipped_share) == (None,) * 4
    AudioQuality.model_validate_json(q.model_dump_json())  # no NaN or infinity reaches the file


@pytest.mark.parametrize("rate", [8000, 16000, 48000])
def test_any_supported_rate(rate: int) -> None:
    t = np.arange(rate * 2) / rate
    speech = np.r_[np.zeros(rate * 2), np.sqrt(2) * 32768 * 0.1 * np.sin(2 * np.pi * 440 * t)]  # -20 dBFS
    q = quality.measure(wav(speech, np.zeros(rate * 4), rate))
    assert q.caller.speech_level_dbfs == pytest.approx(-20, abs=0.5)


def test_bad_audio_raises() -> None:
    with pytest.raises((ValueError, EOFError, wave.Error)):
        quality.measure(b"RIFF junk")


# The thresholds below are literals on purpose: a changed constant must fail here.
@pytest.mark.parametrize(("pause", "talk_overs"), [(0.26, 1), (0.34, 2)])
def test_only_pauses_under_the_hangover_are_bridged(pause: float, talk_overs: int) -> None:
    caller = np.concatenate([tone(2, -20), silence(pause), tone(2, -20), silence(2)])
    agent = np.concatenate([tone(4 + pause, -20, 300), silence(2)])
    assert quality.measure(wav(caller, agent)).talk_over_count == talk_overs


@pytest.mark.parametrize(("level", "speech_s"), [(-48, 2), (-52, 0)])
def test_speech_gate(level: float, speech_s: float) -> None:
    caller = np.concatenate([silence(2), tone(2, level)])  # digital silence: only the gate applies
    assert quality.measure(wav(caller, silence(4))).caller.speech_s == speech_s


def test_steady_noise_is_not_speech() -> None:
    noise = silence(8, -40)  # above the gate, so only the distance to the floor rejects it
    assert quality.measure(wav(noise, noise)).caller.speech_s == 0


@pytest.mark.parametrize(("above_floor_db", "speech_s"), [(7, 0), (13, 2)])
def test_speech_must_stand_above_the_noise_floor(above_floor_db: float, speech_s: float) -> None:
    caller = np.concatenate([silence(8, -40), tone(2, -40 + above_floor_db)])
    assert quality.measure(wav(caller, silence(10))).caller.speech_s == speech_s


def test_silence_spans_are_capped_but_the_total_is_not() -> None:
    caller = np.tile(np.concatenate([tone(0.5, -20), silence(5.2)]), 52)
    q = quality.measure(wav(caller, np.zeros(len(caller))))
    assert len(q.long_silences) == 50
    assert q.long_silences[0].t == 0.5  # the earliest are kept
    assert q.long_silence_s == pytest.approx(52 * 5.2)
