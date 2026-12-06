import asyncio
import hashlib
import os
import sys
import threading
import types
from pathlib import Path

import pytest
from insights import tone
from insights.vad import Segmenter

FRAME = 1024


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
    assert start == pytest.approx(0.96 - 6 * 0.032)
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


def offline_hub(monkeypatch: pytest.MonkeyPatch) -> None:
    hub = types.ModuleType("hub")
    hub.snapshot_download = lambda *a, **k: pytest.fail("went online")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "modelscope.hub.snapshot_download", hub)


def fetched(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: bytes) -> Path:
    """A cache whose recorded snapshot holds model.pt with `content`; only b"weights" is pinned."""
    snap = tmp_path / "snap"
    snap.mkdir()
    (snap / "model.pt").write_bytes(content)
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / ".emotion2vec_plus_base.path").write_text(str(snap))
    monkeypatch.setenv("MODELSCOPE_CACHE", str(cache))
    monkeypatch.setattr(tone, "FILES", {"model.pt": hashlib.sha256(b"weights").hexdigest()})
    return snap


@pytest.mark.parametrize("content", [b"weights", b"tampered"])
def test_model_loads_offline_and_only_pinned_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: bytes
) -> None:
    snap = fetched(monkeypatch, tmp_path, content)
    offline_hub(monkeypatch)
    loaded: list[tuple[str, str | None]] = []

    def auto_model(model: str, disable_update: bool) -> None:
        assert disable_update
        loaded.append((model, os.environ.get("TORCH_FORCE_WEIGHTS_ONLY_LOAD")))

    funasr = types.ModuleType("funasr")
    funasr.AutoModel = auto_model  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "funasr", funasr)
    monkeypatch.setenv("TORCH_FORCE_WEIGHTS_ONLY_LOAD", "0")
    if content == b"weights":
        tone._model.__wrapped__()
        assert loaded == [(str(snap), "1")]
    else:
        with pytest.raises(RuntimeError, match="model.pt"):
            tone._model.__wrapped__()
        assert loaded == []


def test_unfetched_model_fails_without_going_online(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MODELSCOPE_CACHE", str(tmp_path))
    offline_hub(monkeypatch)
    with pytest.raises(RuntimeError, match="not fetched"):
        tone._model_dir()


def test_fetch_skips_the_network_when_the_cache_checks_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    snap = fetched(monkeypatch, tmp_path, b"weights")
    offline_hub(monkeypatch)
    assert tone.fetch() == str(snap)


@pytest.mark.parametrize("content", [b"weights", b"tampered"])
def test_fetch_downloads_checks_and_records(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: bytes
) -> None:
    import fcntl

    (tmp_path / "model.pt").write_bytes(content)
    cache = tmp_path / "cache"
    monkeypatch.setenv("MODELSCOPE_CACHE", str(cache))
    monkeypatch.setattr(tone, "FILES", {"model.pt": hashlib.sha256(b"weights").hexdigest()})
    held: list[bool] = []

    def snapshot_download(model: str, revision: str, allow_patterns: list[str]) -> str:
        assert (model, revision) == ("iic/emotion2vec_plus_base", tone.REVISION)
        assert allow_patterns == ["model.pt"]
        with (cache / ".emotion2vec_plus_base.lock").open("a") as other:
            try:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append(False)
            except BlockingIOError:
                held.append(True)
        return str(tmp_path)

    hub = types.ModuleType("hub")
    hub.snapshot_download = snapshot_download  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "modelscope.hub.snapshot_download", hub)
    if content == b"weights":
        assert tone.fetch() == str(tmp_path)
        assert tone._model_dir() == str(tmp_path)
    else:
        with pytest.raises(RuntimeError, match="model.pt"):
            tone.fetch()
        assert not (cache / ".emotion2vec_plus_base.path").exists()
    assert held == [True]


def test_fetch_lock_wait_is_bounded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import fcntl

    monkeypatch.setenv("MODELSCOPE_CACHE", str(tmp_path))
    monkeypatch.setattr(tone, "LOCK_WAIT_S", 0.2)
    offline_hub(monkeypatch)
    with (tmp_path / ".emotion2vec_plus_base.lock").open("a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        with pytest.raises(TimeoutError):
            tone.fetch()


def test_ready_only_after_a_successful_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tone, "_ready", threading.Event())
    monkeypatch.setattr(tone, "_model", lambda: (_ for _ in ()).throw(RuntimeError("no model")))
    with pytest.raises(RuntimeError):
        asyncio.run(tone.warm())
    assert not tone.ready()
    monkeypatch.setattr(tone, "_model", lambda: None)
    asyncio.run(tone.warm())
    assert tone.ready()


def test_classify_async_uses_its_own_single_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    threads: list[str] = []

    def fake(pcm: bytes) -> tuple[str, float]:
        threads.append(threading.current_thread().name)
        return "neutral", 1.0

    monkeypatch.setattr(tone, "classify", fake)
    monkeypatch.setattr(tone, "_model", lambda: threads.append(threading.current_thread().name))

    async def main() -> None:
        await tone.warm()
        assert await asyncio.gather(*(tone.classify_async(b"x") for _ in range(3))) == [("neutral", 1.0)] * 3

    asyncio.run(main())
    assert len(set(threads)) == 1 and threads[0].startswith("tone") and len(threads) == 4


def test_queued_tone_calls_leave_the_default_executor_free(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    ran: list[bytes] = []

    def slow(pcm: bytes) -> tuple[str, float]:
        ran.append(pcm)
        release.wait(5)
        return "neutral", 1.0

    monkeypatch.setattr(tone, "classify", slow)

    async def main() -> None:
        first = asyncio.create_task(tone.classify_async(b"1"))
        await asyncio.sleep(0)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(tone.classify_async(b"2"), 0.1)
        assert await asyncio.wait_for(asyncio.to_thread(lambda: 1), 1) == 1
        release.set()
        await first
        await tone.classify_async(b"3")

    asyncio.run(main())
    assert ran == [b"1", b"3"]
