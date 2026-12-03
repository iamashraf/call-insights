"""Voice tone with emotion2vec+ base through FunASR (extra `tone`, loaded on first use)."""

import importlib
import threading
from functools import lru_cache
from typing import Any, cast, get_args

from insights.schemas import Tone

MODEL_NAME = "emotion2vec_plus_base"
_lock = threading.Lock()


@lru_cache(maxsize=1)
def _model() -> Any:
    funasr = importlib.import_module("funasr")
    # Model card huggingface.co/emotion2vec/emotion2vec_plus_base: AutoModel(model="iic/...")
    return funasr.AutoModel(model=f"iic/{MODEL_NAME}", disable_update=True)


def classify(pcm16k: bytes) -> tuple[Tone, float]:
    """Label and confidence for 16 kHz mono s16le audio. Blocking; call from a thread."""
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
