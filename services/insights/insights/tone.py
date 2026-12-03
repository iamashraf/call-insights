"""Voice tone with emotion2vec+ base through FunASR (extra `tone`).

Async services call `await warm()` once at start, then `await classify_async()`. Both run on one
dedicated thread, so a slow model never occupies asyncio's default executor.
"""

import asyncio
import importlib
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Any, cast, get_args

from insights.schemas import Tone

MODEL_NAME = "emotion2vec_plus_base"
_lock = threading.Lock()
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tone")


@lru_cache(maxsize=1)
def _model() -> Any:
    funasr = importlib.import_module("funasr")
    # Model card huggingface.co/emotion2vec/emotion2vec_plus_base: AutoModel(model="iic/...")
    return funasr.AutoModel(model=f"iic/{MODEL_NAME}", disable_update=True)


def _load() -> None:
    with _lock:
        _model()


async def warm() -> None:
    """Load (and on first run download) the model. Can take minutes; raises if it cannot load."""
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
    name = label.split("/")[-1]  # labels look like "生气/angry" and "<unk>"
    if name not in get_args(Tone):
        name = "unknown"
    return cast(Tone, name), min(max(float(score), 0.0), 1.0)
