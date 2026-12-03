import sys
import types

import pytest
from insights import tone
from insights.vad import Segmenter

FRAME = 1024  # 512 samples, 32 ms


def prob(frame: bytes) -> float:
    return 1.0 if frame[0] else 0.0


def audio(ms: int, speech: bool) -> bytes:
    return (b"\x01" if speech else b"\x00") * (ms // 32 * FRAME)


def test_utterance_ends_after_600ms_silence() -> None:
    seg = Segmenter(prob)
    assert seg.feed(audio(960, False) + audio(992, True) + audio(576, False)) == []
    out = seg.feed(audio(64, False))
    assert len(out) == 1
    start, pcm = out[0]
    assert start == pytest.approx(0.96 - 6 * 0.032)  # pre-roll
    assert len(pcm) == (6 + 31 + 6) * FRAME
    assert seg.flush() == []


def test_arbitrary_chunking_and_flush() -> None:
    seg = Segmenter(prob)
    data = audio(992, True)
    out = [u for i in range(0, len(data), 700) for u in seg.feed(data[i : i + 700])]
    assert out == [] and seg.flush() == [(0.0, data)]


def test_cut_at_max_length() -> None:
    out = Segmenter(prob).feed(audio(32000, True))
    assert [round(s, 2) for s, _ in out] == [0.0, 14.98]
    assert all(len(p) <= 15 * 32000 for _, p in out)


def test_blip_is_dropped() -> None:
    seg = Segmenter(prob)
    assert seg.feed(audio(96, True) + audio(960, False)) == []


def test_tone_maps_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    class Model:
        def generate(self, audio: object, **kw: object) -> list[dict[str, object]]:
            assert kw["granularity"] == "utterance"
            return [{"labels": ["生气/angry", "中立/neutral", "<unk>"], "scores": self.scores}]

        scores = [0.8, 0.1, 0.1]

    fake_np = types.ModuleType("numpy")
    fake_np.int16 = fake_np.float32 = None  # type: ignore[attr-defined]

    class Arr:
        def astype(self, _: object) -> "Arr":
            return self

        def __truediv__(self, _: float) -> "Arr":
            return self

    fake_np.frombuffer = lambda *a, **k: Arr()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "numpy", fake_np)
    model = Model()
    monkeypatch.setattr(tone, "_model", lambda: model)
    assert tone.classify(b"\0\0") == ("angry", 0.8)
    model.scores = [0.0, 0.1, 0.9]
    assert tone.classify(b"\0\0") == ("unknown", 0.9)
    assert tone.classify(b"") == ("unknown", 0.0)
