"""Clients for whisper-server and Ollama, reached through the host TLS proxy with mTLS."""

import os
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from insights import tls
from insights.redact import redact

_HOST = "https://host.containers.internal:9443"
_RETRY = "The previous reply did not match the schema. Reply again with only JSON that matches it."


class Segment(BaseModel):
    start: float
    end: float
    text: str


class _Transcription(BaseModel):
    segments: list[Segment]


class _Message(BaseModel):
    content: str


class _Chat(BaseModel):
    message: _Message


class LLMOutputError(Exception):
    """The model's reply failed schema validation twice. Carries no model output."""


def _http() -> httpx.AsyncClient:
    return httpx.AsyncClient(verify=tls.client_context(), timeout=httpx.Timeout(600, connect=10))


def _url(env: str, default: str, path: str) -> str:
    url = os.environ.get(env, default).rstrip("/") + path
    if not url.startswith("https://"):
        raise ValueError(f"{env} must be https")
    return url


async def transcribe(wav_bytes: bytes, *, redacted: bool = True) -> list[Segment]:
    """Segments with times in seconds. Pass redacted=False only if you redact() yourself."""
    url = _url("WHISPER_URL", f"{_HOST}/whisper", "/inference")
    # whisper.cpp examples/server/server.cpp: multipart field "file", response_format=verbose_json
    async with _http() as http:
        resp = await http.post(
            url,
            files={"file": ("audio.wav", wav_bytes, "audio/wav")},
            data={
                "response_format": "verbose_json",
                "temperature": "0.0",
                "no_language_probabilities": "true",
            },
        )
        resp.raise_for_status()
    segments = _Transcription.model_validate_json(resp.content).segments
    for s in segments:
        s.text = redact(s.text.strip()) if redacted else s.text.strip()
    return segments


async def chat_json[T: BaseModel](messages: list[dict[str, str]], schema: type[T]) -> T:
    """Ollama /api/chat with `schema` as the structured-output format; one retry on bad output."""
    url = _url("OLLAMA_URL", f"{_HOST}/ollama", "/api/chat")
    body: dict[str, Any] = {
        "model": os.environ["OLLAMA_MODEL"],
        "format": schema.model_json_schema(),
        "stream": False,
        "options": {"temperature": 0, "num_ctx": 8192},
    }
    async with _http() as http:
        for extra in ([], [{"role": "user", "content": _RETRY}]):
            resp = await http.post(url, json=body | {"messages": [*messages, *extra]})
            resp.raise_for_status()
            try:
                content = _Chat.model_validate_json(resp.content).message.content
                return schema.model_validate_json(content)
            except ValidationError:
                pass  # the error quotes model output, so it is neither logged nor chained
    raise LLMOutputError(f"invalid {schema.__name__} after retry")
