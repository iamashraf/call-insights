"""Process wiring. Apart from mtls, the only module that imports the shared `insights` package."""

import asyncio
import contextlib
import os
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from insights.analysis import SCORECARD
from insights.logging import setup
from insights.redact import redact
from insights.schemas import AudioQuality, Insights, LegRtp, Trace
from insights.storage import LocalStorage, call_prefix
from insights.tls import client_context

from api import models as m
from api.app import Deps, create_apps
from api.mtls import internal_config
from api.scenario_client import runner

PUBLIC_PORT, INTERNAL_PORT = 8000, 8200


def allowed_origins(env: dict[str, str]) -> frozenset[str]:
    if value := env.get("UI_ORIGIN"):
        return frozenset(o.strip().rstrip("/") for o in value.split(",") if o.strip())
    hosts = ("localhost", "127.0.0.1", "call-analytics.localhost")
    return frozenset(f"https://{h}:8443" for h in hosts)


async def serve(*servers: uvicorn.Server) -> None:
    tasks = [asyncio.create_task(s.serve()) for s in servers]
    # If either port stops, stop both so the container restarts as a whole.
    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for server in servers:
        server.should_exit = True
    await asyncio.gather(*tasks)


def main() -> None:
    setup("api")
    env = dict(os.environ)
    secrets = Path(env.get("SECRETS_DIR", "/run/secrets"))
    data = Path(env.get("DATA_DIR", "/data/calls"))
    cert, key, ca = secrets / "tls.crt", secrets / "tls.key", secrets / "ca.crt"

    client_ctx = client_context(ca=ca, cert=cert, key=key)

    def parse_insights(raw: bytes) -> dict[str, Any]:
        return dict(Insights.model_validate_json(raw).model_dump(mode="json"))

    public, internal = create_apps(
        Deps(
            storage=LocalStorage(data),
            call_prefix=call_prefix,
            parse_insights=parse_insights,
            parse_rtp=lambda raw: LegRtp.model_validate_json(raw).model_dump(mode="json"),
            parse_quality=lambda raw: AudioQuality.model_validate_json(raw).model_dump(mode="json"),
            parse_trace=lambda raw: Trace.model_validate_json(raw).model_dump(mode="json"),
            scorecard_labels={item.id: item.label for item in SCORECARD},
            redact=redact,  # honours PII_REDACTION itself
            run_scenario=runner(
                env.get("RUNNER_URL", "https://scenario-runner:8300"),
                httpx.AsyncClient(verify=client_ctx, timeout=60, trust_env=False),
                m.UUID_PATTERN,
            ),
            scenarios_dir=Path(env.get("SCENARIOS_DIR", "/scenarios")),
            db_url=f"sqlite:///{env.get('API_DB', data / 'api.sqlite3')}",
            ui_password=(secrets / "ui_password").read_text().strip(),
            session_key=(secrets / "session_key").read_bytes().strip(),
            allowed_origins=allowed_origins(env),
        )
    )
    host = "0.0.0.0"  # noqa: S104 - inside the container network; only the ui port is published
    public_server = uvicorn.Server(
        uvicorn.Config(
            public,
            host=host,
            port=PUBLIC_PORT,
            ssl_certfile=str(cert),
            ssl_keyfile=str(key),
            ws_max_size=4096,
            proxy_headers=False,
            server_header=False,
            log_config=None,
            limit_concurrency=100,
            timeout_graceful_shutdown=5,
        )
    )
    internal_server = uvicorn.Server(
        internal_config(internal, certfile=cert, keyfile=key, cafile=ca, host=host, port=INTERNAL_PORT)
    )
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve(public_server, internal_server))


if __name__ == "__main__":
    main()
