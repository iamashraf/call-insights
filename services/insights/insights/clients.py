"""Clients for whisper-server and Ollama, reached through the host TLS proxy with mTLS."""

import os
from typing import Any

import httpx
from pydantic import BaseModel, Field, ValidationError

from insights import tls
from insights.redact import redact

NUM_CTX = 8192
_HOST = "https://host.containers.internal:9443"
_RETRY = "The previous reply did not match the schema. Reply again with only JSON that matches it."


class Segment(BaseModel):
    start: float = Field(allow_inf_nan=False)
    end: float = Field(allow_inf_nan=False)
    text: str


class _Transcription(BaseModel):
    segments: list[Segment]


class _Message(BaseModel):
    content: str


class _Chat(BaseModel):
    message: _Message
    prompt_eval_count: int | None = None
    eval_count: int | None = None


class ChatReply(BaseModel):
    content: str = Field(repr=False)  # raw model output
    prompt_tokens: int | None
    reply_tokens: int | None


class LLMOutputError(Exception):
    """The model's reply was unusable. Carries no model output."""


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


async def chat(
    messages: list[dict[str, str]], schema: type[BaseModel], model: str | None = None,
    keep_alive: int | None = None,
) -> ChatReply:  # fmt: skip
    """One Ollama /api/chat call with `schema` as the output format. `content` is not validated.

    `model` defaults to OLLAMA_MODEL; `keep_alive=0` unloads the model after the reply.
    """
    url = _url("OLLAMA_URL", f"{_HOST}/ollama", "/api/chat")
    body: dict[str, Any] = {
        "model": model or os.environ["OLLAMA_MODEL"],
        "messages": messages,
        "format": schema.model_json_schema(),
        "stream": False,
        "options": {"temperature": 0, "num_ctx": NUM_CTX},
    }
    if keep_alive is not None:
        body["keep_alive"] = keep_alive
    async with _http() as http:
        resp = await http.post(url, json=body)
        resp.raise_for_status()
    try:
        envelope = _Chat.model_validate_json(resp.content)
    except ValidationError:
        pass  # the error quotes model output, so it is neither logged nor chained
    else:
        return ChatReply(
            content=envelope.message.content,
            prompt_tokens=envelope.prompt_eval_count,
            reply_tokens=envelope.eval_count,
        )
    raise LLMOutputError("invalid reply from Ollama")


async def chat_json[T: BaseModel](messages: list[dict[str, str]], schema: type[T]) -> T:
    """`chat` plus validation against `schema`; one retry on bad output."""
    for extra in ([], [{"role": "user", "content": _RETRY}]):
        try:
            reply = await chat([*messages, *extra], schema)
            return schema.model_validate_json(reply.content)
        except (ValidationError, LLMOutputError):
            pass  # the error quotes model output, so it is neither logged nor chained
    raise LLMOutputError(f"invalid {schema.__name__} after retry")
