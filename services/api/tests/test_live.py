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


def test_events_are_pushed_redacted(env: Any) -> None:
    env.login()
    with env.public, env.internal:
        with env.public.websocket_connect("/api/live", headers=cookie_headers(env, env.ORIGIN)) as ws:
            data = {"turn_id": 1, "speaker": "agent", "t": 0, "end": 1, "text": "4111111111111111"}
            env.event("utterance", data)
            assert ws.receive_json() == {
                "type": "utterance",
                "call_uuid": env.UUID,
                "at": "2026-12-02T10:00:00Z",
                "data": {"turn_id": 1, "speaker": "agent", "t": 0.0, "end": 1.0, "text": "[CARD]"},
            }


def test_socket_closes_when_the_session_expires(env: Any) -> None:
    env.login()
    with env.public.websocket_connect("/api/live", headers=cookie_headers(env, env.ORIGIN)) as ws:
        env.clock.now += 3600
        env.event("insights_ready", {})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
