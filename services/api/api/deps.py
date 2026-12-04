"""What the api needs from the outside world, so tests can fake it.

The Protocol mirrors the parts of the `insights` package the api uses (docs/CONTRACTS.md).
"""

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from api.db import Store
from api.live import Hub
from api.security import Auth


class Storage(Protocol):
    def get(self, key: str) -> bytes: ...
    def path(self, key: str) -> Path: ...


@dataclass(frozen=True, kw_only=True)
class Deps:
    storage: Storage
    call_prefix: Callable[[str, datetime], str]
    parse_insights: Callable[[bytes], dict[str, Any]]
    parse_rtp: Callable[[bytes], dict[str, Any]]  # rtp-<leg>.json
    parse_quality: Callable[[bytes], dict[str, Any]]  # quality.json
    parse_trace: Callable[[bytes], dict[str, Any]]  # trace.json, trace-failed.json
    scorecard_labels: dict[str, str]  # item id to label, in display order
    redact: Callable[[str], str]
    run_scenario: Callable[[str], Awaitable[str]]
    scenarios_dir: Path
    db_url: str
    ui_password: str
    session_key: bytes
    allowed_origins: frozenset[str]
    clock: Callable[[], float] = time.monotonic


class State:
    def __init__(self, deps: Deps) -> None:
        self.deps = deps
        self.store = Store(deps.db_url, deps.call_prefix)
        self.auth = Auth(deps.ui_password, deps.session_key, deps.clock)
        self.hub = Hub()
