"""Voice a scenario into caller.wav and agent.wav (8 kHz mono, equal length, taking turns)."""

import io
import os
import subprocess  # noqa: S404
import sys
import tempfile
import wave
from collections.abc import Callable
from pathlib import Path

import numpy as np
from insights.schemas import Scenario
from insights.storage import LocalStorage

RATE = 8000
LEAD_S = 1.0
Synth = Callable[[str, str], tuple[int, np.ndarray]]


def piper(voice: str, text: str) -> tuple[int, np.ndarray]:
    """piper1-gpl docs/CLI.md: python3 -m piper -m VOICE --data-dir DIR -f out.wav -- 'text'."""
    voices = os.environ.get("PIPER_VOICES_DIR", "/voices")
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "turn.wav"
        # Argument list, no shell; voice and text are validated by the Scenario schema.
        subprocess.run(  # noqa: S603
            [sys.executable, "-m", "piper", "-m", voice, "--data-dir", voices, "-f", str(out), "--", text],
            check=True,
            timeout=120,
        )
        with wave.open(str(out)) as w:
            if w.getnchannels() != 1 or w.getsampwidth() != 2:
                raise ValueError("expected 16-bit mono from piper")
            return w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), np.int16)


def to_8k(rate: int, pcm: np.ndarray) -> np.ndarray:
    x = pcm.astype(np.float64)
    if rate > RATE:
        # Windowed-sinc low-pass just under 4 kHz so downsampling does not alias.
        n = np.arange(-50, 51)
        taps = np.sinc(2 * 3700 / rate * n) * np.hamming(len(n))
        x = np.convolve(x, taps / taps.sum(), mode="same")
    out = np.interp(np.arange(len(x) * RATE // rate) * rate / RATE, np.arange(len(x)), x)
    return np.clip(out, -32768, 32767).astype(np.int16)


def _wav(pcm: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def render(scenario: Scenario, build_dir: Path, synth: Synth = piper) -> None:
    def silence(seconds: float) -> np.ndarray:
        return np.zeros(int(seconds * RATE), dtype=np.int16)

    tracks: dict[str, list[np.ndarray]] = {"caller": [silence(LEAD_S)], "agent": [silence(LEAD_S)]}
    for i, turn in enumerate(scenario.turns):
        speech = to_8k(*synth(getattr(scenario.voices, turn.speaker), turn.text))
        pause = silence(turn.pause_after_ms / 1000 if i < len(scenario.turns) - 1 else 0)
        for speaker, track in tracks.items():
            track += [speech if speaker == turn.speaker else np.zeros_like(speech), pause]
    storage = LocalStorage(build_dir)  # atomic, group-readable for FreeSWITCH (GID 10001)
    for speaker, track in tracks.items():
        storage.put(f"{scenario.id}/{speaker}.wav", _wav(np.concatenate(track)))
