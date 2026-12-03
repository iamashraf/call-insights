import io
import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest
from insights.schemas import Scenario
from scenario_runner import render

SCENARIO = Scenario.model_validate(
    {
        "id": "demo",
        "title": "t",
        "description": "d",
        "expected": {"outcome": "resolved", "trajectory": "flat"},
        "voices": {"caller": "c-voice", "agent": "a-voice"},
        "turns": [
            {"speaker": "agent", "text": "hello", "pause_after_ms": 500},
            {"speaker": "caller", "text": "-x; rm", "pause_after_ms": 0},
        ],
    }
)


def synth(voice: str, text: str) -> tuple[int, np.ndarray]:
    level = 1000 if voice == "c-voice" else 2000
    return 16000, np.full(16000, level, dtype=np.int16)  # one second


def read(path: Path) -> np.ndarray:
    with wave.open(io.BytesIO(path.read_bytes())) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (1, 2, 8000)
        return np.frombuffer(w.readframes(w.getnframes()), np.int16)


def test_timelines(tmp_path: Path) -> None:
    render.render(SCENARIO, tmp_path, synth)
    caller, agent = read(tmp_path / "demo/caller.wav"), read(tmp_path / "demo/agent.wav")
    assert len(caller) == len(agent) == 8000 * 7 // 2  # 1 lead + 1 + 0.5 pause + 1
    assert not caller[:8000].any() and not agent[:8000].any()
    assert abs(int(agent[12000]) - 2000) < 20 and not caller[8000:16000].any()
    assert abs(int(caller[24000]) - 1000) < 20 and not agent[20000:].any()
    assert (tmp_path / "demo/agent.wav").stat().st_mode & 0o777 == 0o640


def test_resample_removes_content_above_4khz() -> None:
    t = np.arange(22050) / 22050
    high = (10000 * np.sin(2 * np.pi * 6000 * t)).astype(np.int16)
    low = (10000 * np.sin(2 * np.pi * 400 * t)).astype(np.int16)
    assert np.abs(render.to_8k(22050, high)[100:-100]).max() < 1000
    assert np.abs(render.to_8k(22050, low)[100:-100]).max() > 9000


def test_piper_is_a_subprocess_without_shell(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def run(cmd: list[str], **kw: object) -> None:
        calls.append(cmd)
        assert kw["check"] is True and "shell" not in kw
        with wave.open(cmd[cmd.index("-f") + 1], "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(22050)
            w.writeframes(b"\1\0" * 10)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("PIPER_VOICES_DIR", str(tmp_path))
    rate, pcm = render.piper("en_US-joe-medium", "-n hi; rm -rf /")
    assert rate == 22050 and len(pcm) == 10
    assert calls[0][1:5] == ["-m", "piper", "-m", "en_US-joe-medium"]
    assert calls[0][-2:] == ["--", "-n hi; rm -rf /"]
    assert calls[0][calls[0].index("--data-dir") + 1] == str(tmp_path)
