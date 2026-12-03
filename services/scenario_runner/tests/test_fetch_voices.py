import hashlib
import io
import urllib.request
from pathlib import Path

import pytest
import yaml
from scenario_runner import fetch_voices

SCENARIOS = Path(__file__).parents[3] / "scenarios"


@pytest.mark.parametrize("served", [b"voice", b"tampered"])
def test_only_pinned_content_is_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, served: bytes
) -> None:
    urls: list[str] = []

    def urlopen(url: str) -> io.BytesIO:
        urls.append(url)
        return io.BytesIO(served)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(fetch_voices, "WANT", {"en_US-joe-medium.onnx": hashlib.sha256(b"voice").hexdigest()})
    if served == b"voice":
        fetch_voices.fetch(tmp_path)
        assert (tmp_path / "en_US-joe-medium.onnx").read_bytes() == b"voice"
    else:
        with pytest.raises(SystemExit, match="checksum mismatch"):
            fetch_voices.fetch(tmp_path)
        assert not list(tmp_path.iterdir())
    assert urls == [f"{fetch_voices.BASE}/joe/medium/en_US-joe-medium.onnx"]


def test_every_scenario_voice_is_pinned() -> None:
    used = {v for f in SCENARIOS.glob("*.yaml") for v in yaml.safe_load(f.read_text())["voices"].values()}
    assert used
    assert {f"{v}{ext}" for v in used for ext in (".onnx", ".onnx.json")} == set(fetch_voices.WANT)
