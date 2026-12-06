"""Voice tone with emotion2vec+ base through FunASR (extra `tone`).

Async services call `await warm()` once at start, then `await classify_async()`. Both run on one
dedicated thread, so a slow model never occupies asyncio's default executor.
"""

import asyncio
import fcntl
import hashlib
import importlib
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from typing import Any, cast, get_args

from insights.schemas import Tone

MODEL_NAME = "emotion2vec_plus_base"
REVISION = "a4a780d91424116a2d46330c045336a6f62a66a1"
FILES = {
    "config.yaml": "50674ec187406b4f1208925594ceaf1f28f16a22333b5f2ac5b3d0cbffdd670e",
    "configuration.json": "8b6a745213025c7d4565f9f074cfef1b5cd5ef76e38e2a8f7f8a3db271e735b2",
    "model.pt": "60710b5aae1dbe69bdac8920028fb05882d4314fd09031922b4b61ee9e7aadbd",
    "tokens.txt": "654625c18ef0f0583441a3b811c20904f2cf30febb716f32e14810b8e6bb715c",
}
LOCK_WAIT_S = 1800.0
_lock = threading.Lock()
_ready = threading.Event()
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tone")


def _cache() -> Path:
    return Path(os.environ.get("MODELSCOPE_CACHE", Path.home() / ".cache" / "modelscope"))


def _check(path: Path) -> None:
    for name, sha in FILES.items():
        with (path / name).open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != sha:
                raise RuntimeError(f"checksum mismatch for {name}")


def _model_dir() -> str:
    """The snapshot fetch() recorded, checked. Never goes online: the workers have no route out."""
    try:
        path = Path((_cache() / f".{MODEL_NAME}.path").read_text().strip())
    except FileNotFoundError:
        raise RuntimeError("tone model not fetched (the model-fetch service downloads it)") from None
    _check(path)
    return str(path)


def fetch() -> str:
    """Download the pinned snapshot unless a checked copy is already recorded; record its path.

    Run by the model-fetch service (`python -m insights.tone`), the only container with a route out.
    """
    cache = _cache()
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / f".{MODEL_NAME}.lock").open("a") as lock:
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"model download lock held for over {LOCK_WAIT_S:.0f} s") from None
                time.sleep(1 if LOCK_WAIT_S > 5 else 0.05)
        try:
            return _model_dir()
        except (RuntimeError, OSError):
            pass
        hub = importlib.import_module("modelscope.hub.snapshot_download")
        path = Path(hub.snapshot_download(f"iic/{MODEL_NAME}", revision=REVISION, allow_patterns=list(FILES)))
        _check(path)
        tmp = cache / f".{MODEL_NAME}.path.tmp"
        tmp.write_text(str(path))
        tmp.replace(cache / f".{MODEL_NAME}.path")
    return str(path)


@lru_cache(maxsize=1)
def _model() -> Any:
    os.environ["TORCH_FORCE_WEIGHTS_ONLY_LOAD"] = "1"
    funasr = importlib.import_module("funasr")
    return funasr.AutoModel(model=_model_dir(), disable_update=True)


def _load() -> None:
    with _lock:
        _model()
    _ready.set()


def ready() -> bool:
    """True once the model has loaded; until then callers can skip tone instead of waiting."""
    return _ready.is_set()


async def warm() -> None:
    """Load the fetched model from the cache. Can take a minute; raises if it cannot load."""
    await asyncio.get_running_loop().run_in_executor(_executor, _load)


async def classify_async(pcm16k: bytes) -> tuple[Tone, float]:
    """classify() on the tone thread. A caller that times out while queued cancels its job."""
    return await asyncio.get_running_loop().run_in_executor(_executor, classify, pcm16k)


def classify(pcm16k: bytes) -> tuple[Tone, float]:
    """Label and confidence for 16 kHz mono s16le audio. Blocking; async code uses classify_async()."""
    if not pcm16k:
        return "unknown", 0.0
    np = importlib.import_module("numpy")
    audio = np.frombuffer(pcm16k, dtype=np.int16).astype(np.float32) / 32768.0
    with _lock:
        result = _model().generate(
            audio, granularity="utterance", extract_embedding=False, disable_pbar=True
        )[0]
    score, label = max(zip(result["scores"], result["labels"], strict=True))
    name = label.split("/")[-1]
    if name not in get_args(Tone):
        name = "unknown"
    return cast(Tone, name), min(max(float(score), 0.0), 1.0)


if __name__ == "__main__":
    print(f"tone model ready at {fetch()}")
