import time
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


def connect(client: TestClient, origin: str) -> Any:
    return client.websocket_connect("wss://localhost:8443/api/live", headers={"Origin": origin})


def cookie_headers(env: Any, origin: str) -> dict[str, str]:
    return {"Origin": origin, "Cookie": f"__Host-session={env.public.cookies['__Host-session']}"}


def test_websocket_needs_session_and_origin(env: Any) -> None:
    with pytest.raises(WebSocketDisconnect), connect(env.public, env.ORIGIN):
        pass
    env.login()
    for origin in ("https://evil.example", None):
        headers = cookie_headers(env, origin or "")
        if origin is None:
            del headers["Origin"]
        with pytest.raises(WebSocketDisconnect):
            with env.public.websocket_connect("/api/live", headers=headers):
                pass


def live(env: Any) -> Any:
    return env.public.websocket_connect("/api/live", headers=cookie_headers(env, env.ORIGIN))


def test_events_are_pushed_redacted(one_loop: Any) -> None:
    env = one_loop
    env.login()
    with live(env) as ws:
        data = {"turn_id": 1, "speaker": "agent", "t": 0, "end": 1, "text": "4111111111111111"}
        env.event("utterance", data)
        assert ws.receive_json() == {
            "type": "utterance",
            "call_uuid": env.UUID,
            "at": "2026-12-02T10:00:00Z",
            "data": {"turn_id": 1, "speaker": "agent", "t": 0.0, "end": 1.0, "text": "[CARD]"},
        }


def test_an_open_socket_does_not_extend_the_session(one_loop: Any) -> None:
    env = one_loop
    env.login()
    with live(env) as ws:
        env.clock.now += 10 * 60
        env.event("insights_ready", {})
        assert ws.receive_json()["type"] == "insights_ready"
        env.clock.now += 6 * 60
        assert env.public.get("/api/calls").status_code == 401


def test_reconnecting_a_socket_does_not_extend_the_session(one_loop: Any) -> None:
    env = one_loop
    env.login()
    env.clock.now += 10 * 60
    with live(env):
        pass
    env.clock.now += 6 * 60
    assert env.public.get("/api/calls").status_code == 401


@pytest.mark.parametrize("action", ["logout", "login"])
def test_ending_a_session_closes_its_socket_at_once(
    one_loop: Any, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    monkeypatch.setattr("api.public.SESSION_RECHECK_S", 5)
    env = one_loop
    csrf = env.login()
    with live(env) as ws:
        began = time.monotonic()
        if action == "logout":
            headers = {"Origin": env.ORIGIN, "X-CSRF-Token": csrf}
            assert env.public.post("/api/auth/logout", headers=headers).status_code == 204
        else:
            env.login()
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
        assert time.monotonic() - began < 2


def test_socket_closes_when_the_session_expires(env: Any) -> None:
    env.login()
    with env.public.websocket_connect("/api/live", headers=cookie_headers(env, env.ORIGIN)) as ws:
        env.clock.now += 3600
        env.event("insights_ready", {})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
