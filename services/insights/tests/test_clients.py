import asyncio
import json
from collections.abc import Callable

import httpx
import pytest
from insights import clients
from pydantic import BaseModel


class Out(BaseModel):
    n: int


def _mock(monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]) -> None:
    monkeypatch.setattr(clients, "_http", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setenv("OLLAMA_URL", "https://h:9443/ollama")
    monkeypatch.setenv("WHISPER_URL", "https://h:9443/whisper")
    monkeypatch.setenv("OLLAMA_MODEL", "m")


def test_transcribe_redacts_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            json={
                "segments": [{"id": 0, "start": 0.5, "end": 2.0, "text": " ssn 123-45-6789", "tokens": []}]
            },
        )

    _mock(monkeypatch, handler)
    segs = asyncio.run(clients.transcribe(b"RIFF"))
    assert [(s.start, s.end, s.text) for s in segs] == [(0.5, 2.0, "ssn [SSN]")]
    assert asyncio.run(clients.transcribe(b"RIFF", redacted=False))[0].text == "ssn 123-45-6789"
    assert str(seen[0].url) == "https://h:9443/whisper/inference"
    body = seen[0].content
    assert b'name="file"' in body and b"verbose_json" in body


def test_refuses_plain_http(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock(monkeypatch, lambda r: httpx.Response(200, json={"segments": []}))
    monkeypatch.setenv("WHISPER_URL", "http://h/whisper")
    with pytest.raises(ValueError):
        asyncio.run(clients.transcribe(b""))


def test_chat_json_retries_once(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = ['{"n": "nope"}', '{"n": 4}']
    bodies = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json={"message": {"content": replies.pop(0)}})

    _mock(monkeypatch, handler)
    assert asyncio.run(clients.chat_json([{"role": "user", "content": "q"}], Out)) == Out(n=4)
    assert str(len(bodies)) == "2"
    assert bodies[0]["format"] == Out.model_json_schema()
    assert bodies[0]["stream"] is False and bodies[0]["model"] == "m"
    assert len(bodies[1]["messages"]) == 2


def test_chat_json_gives_up_without_leaking(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"message": {"content": "my private words"}})

    _mock(monkeypatch, handler)
    with pytest.raises(clients.LLMOutputError) as err:
        asyncio.run(clients.chat_json([], Out))
    assert len(calls) == 2 and "private" not in str(err.value)
    assert err.value.__cause__ is None and err.value.__context__ is None
