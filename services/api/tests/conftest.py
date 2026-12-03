import json
from collections.abc import Iterator, Mapping
from datetime import datetime
from pathlib import Path

import pytest
from api.app import Deps, create_apps
from fastapi.testclient import TestClient
from starlette.types import ASGIApp, Receive, Scope, Send

ORIGIN = "https://localhost:8443"
PASSWORD = "correct horse battery"
UUID = "0b6f9a52-1111-4222-8333-444455556666"
PREFIX = f"2026/12/02/{UUID}"


class FakeStorage:
    """Stand-in for insights.storage.LocalStorage (only what the api uses)."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def get(self, key: str) -> bytes:
        return (self.root / key).read_bytes()

    def path(self, key: str) -> Path:
        return self.root / key

    def write(self, key: str, data: bytes) -> None:
        p = self.root / key
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


def call_prefix(uuid: str, started_at: datetime) -> str:
    return f"{started_at:%Y/%m/%d}/{uuid}"


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


SENDERS = {
    "call_started": "rec-controller",
    "call_ended": "rec-controller",
    "utterance": "tap-receiver",
    "turn_scored": "tap-receiver",
    "summary_updated": "tap-receiver",
    "insights_ready": "insights-worker",
    "insights_failed": "insights-worker",
}


def with_peer(app: ASGIApp) -> ASGIApp:
    """Plays the mTLS layer: the x-test-peer header becomes the verified client name."""

    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and (peer := dict(scope["headers"]).get(b"x-test-peer")):
            scope["client_name"] = peer.decode()
        await app(scope, receive, send)

    return wrapped


class Env:
    ORIGIN, PASSWORD, UUID, PREFIX = ORIGIN, PASSWORD, UUID, PREFIX

    def __init__(self, tmp: Path) -> None:
        self.storage = FakeStorage(tmp / "calls")
        self.scenarios = tmp / "scenarios"
        self.scenarios.mkdir()
        (self.scenarios / "billing-dispute.yaml").write_text(
            "id: billing-dispute\ntitle: Double charge\ndescription: A story\n"
            "expected: {outcome: resolved, trajectory: improved}\nturns: []\n"
        )
        self.ran: list[str] = []
        self.clock = Clock()

        async def run_scenario(scenario_id: str) -> str:
            self.ran.append(scenario_id)
            return UUID

        self.public_app, self.internal_app = create_apps(
            Deps(
                storage=self.storage,
                call_prefix=call_prefix,
                parse_insights=json.loads,
                redact=lambda s: s.replace("4111111111111111", "[CARD]"),
                run_scenario=run_scenario,
                scenarios_dir=self.scenarios,
                db_url=f"sqlite:///{tmp / 'api.db'}",
                ui_password=PASSWORD,
                session_key=b"k" * 32,
                allowed_origins=frozenset({ORIGIN}),
                clock=self.clock,
            )
        )
        self.public = TestClient(self.public_app, base_url=ORIGIN)
        self.internal = TestClient(with_peer(self.internal_app), base_url="https://api:8200")

    def login(self) -> str:
        r = self.public.post("/api/auth/login", json={"password": PASSWORD}, headers={"Origin": ORIGIN})
        assert r.status_code == 200, r.text
        return str(r.json()["csrf_token"])

    def event(self, type_: str, data: Mapping[str, object], uuid: str = UUID, peer: str = "") -> int:
        body = {"type": type_, "call_uuid": uuid, "at": "2026-12-02T10:00:00Z", "data": data}
        headers = {"x-test-peer": peer or SENDERS.get(type_, "rec-controller")}
        return int(self.internal.post("/internal/events", json=body, headers=headers).status_code)

    def start(self) -> None:
        data = {
            "source": "softphone",
            "caller": "1000",
            "callee": "2000",
            "started_at": "2026-12-02T10:00:00Z",
        }
        assert self.event("call_started", data) == 204

    def end(self) -> None:
        assert self.event("call_ended", {"ended_at": "2026-12-02T10:01:00Z", "duration_s": 60}) == 204

    def put(self, peer: str = "insights-worker", **over: object) -> int:
        body = {
            "outcome": "resolved",
            "overall_sentiment": 0.2,
            "dominant_tone": "neutral",
            "summary_short": "Refunded.",
            "storage_prefix": PREFIX,
            **over,
        }
        headers = {"x-test-peer": peer}
        return int(self.internal.put(f"/internal/calls/{UUID}", json=body, headers=headers).status_code)


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


@pytest.fixture
def one_loop(env: Env) -> Iterator[Env]:
    """Both apps and any socket on one event loop, as in production."""
    with env.public:
        env.internal.portal = env.public.portal
        yield env
        env.internal.portal = None
