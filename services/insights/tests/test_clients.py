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


def test_chat_returns_the_raw_reply_and_token_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content))
        return httpx.Response(
            200, json={"message": {"content": "not json"}, "prompt_eval_count": 120, "eval_count": 30}
        )

    _mock(monkeypatch, handler)
    messages = [{"role": "user", "content": "q"}]
    reply = asyncio.run(clients.chat(messages, Out))
    assert reply == clients.ChatReply(content="not json", prompt_tokens=120, reply_tokens=30)
    assert len(bodies) == 1
    assert bodies[0]["messages"] == messages and bodies[0]["format"] == Out.model_json_schema()
    assert bodies[0]["options"] == {"temperature": 0, "num_ctx": clients.NUM_CTX}
    assert clients.NUM_CTX == 8192
    assert "keep_alive" not in bodies[0]


def test_chat_can_name_another_model_and_unload_it(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json={"message": {"content": "{}"}})

    _mock(monkeypatch, handler)
    asyncio.run(clients.chat([], Out, model="judge", keep_alive=0))
    assert bodies[0]["model"] == "judge" and bodies[0]["keep_alive"] == 0


def test_chat_counts_are_none_when_ollama_omits_them(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock(monkeypatch, lambda r: httpx.Response(200, json={"message": {"content": "{}"}}))
    reply = asyncio.run(clients.chat([], Out))
    assert reply.prompt_tokens is None and reply.reply_tokens is None


def test_chat_bad_envelope_does_not_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"message": "my private words"})

    _mock(monkeypatch, handler)
    with pytest.raises(clients.LLMOutputError) as err:
        asyncio.run(clients.chat([], Out))
    assert len(calls) == 1 and "private" not in str(err.value)
    assert err.value.__cause__ is None and err.value.__context__ is None
    with pytest.raises(clients.LLMOutputError):
        asyncio.run(clients.chat_json([], Out))
    assert len(calls) == 3  # chat_json still retries a bad envelope once


def test_chat_reply_repr_hides_content() -> None:
    reply = clients.ChatReply(content="my private words", prompt_tokens=1, reply_tokens=2)
    assert "private" not in repr(reply) and "private" not in str(reply)
    assert reply.content == "my private words"


@pytest.mark.parametrize("time", ["NaN", "Infinity", "1e999"])
def test_transcribe_rejects_times_that_are_not_finite(monkeypatch: pytest.MonkeyPatch, time: str) -> None:
    body = '{"segments": [{"start": ' + time + ', "end": 1, "text": "x"}]}'
    _mock(monkeypatch, lambda r: httpx.Response(200, content=body.encode()))
    with pytest.raises(ValueError):
        asyncio.run(clients.transcribe(b"RIFF"))


@pytest.mark.parametrize("name", ["gpt-oss:120b-cloud", "X:CLOUD", "llama3.1:8b-cloud"])
def test_chat_refuses_cloud_models_before_any_request(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    calls: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(200, json={"message": {"content": "{}"}})

    _mock(monkeypatch, handler)
    with pytest.raises(clients.CloudModelError):  # the judge's model
        asyncio.run(clients.chat([], Out, model=name))
    monkeypatch.setenv("OLLAMA_MODEL", name)
    with pytest.raises(clients.CloudModelError):  # OLLAMA_MODEL, not retried or hidden by chat_json
        asyncio.run(clients.chat_json([], Out))
    assert calls == []


@pytest.mark.parametrize("name", ["llama3.1:8b", "cloudy:1b", "mycloud", ""])
def test_chat_allows_local_model_names(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    bodies = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json={"message": {"content": "{}"}})

    _mock(monkeypatch, handler)
    monkeypatch.setenv("OLLAMA_MODEL", name)
    asyncio.run(clients.chat([], Out))
    assert bodies[0]["model"] == name


def test_chat_unset_model_still_fails_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock(monkeypatch, lambda r: httpx.Response(200, json={"message": {"content": "{}"}}))
    monkeypatch.delenv("OLLAMA_MODEL")
    with pytest.raises(KeyError):
        asyncio.run(clients.chat([], Out))


def test_chat_can_cap_the_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies = []

    def handler(req: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json={"message": {"content": "{}"}})

    _mock(monkeypatch, handler)
    asyncio.run(clients.chat([], Out, num_predict=300))
    assert bodies[0]["options"] == {"temperature": 0, "num_ctx": clients.NUM_CTX, "num_predict": 300}
