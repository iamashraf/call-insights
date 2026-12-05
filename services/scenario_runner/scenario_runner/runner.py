"""render and run, configured from the environment (docs/CONTRACTS.md)."""

import asyncio
import logging
import os
import uuid
from pathlib import Path

from insights import tls
from insights.schemas import Scenario

from scenario_runner import esl, library, render

log = logging.getLogger(__name__)
ESL_PASSWORD_FILE = tls.SECRETS / "esl_password"
_render_lock = asyncio.Lock()


def _dirs() -> tuple[Path, Path]:
    source = Path(os.environ.get("SCENARIOS_DIR", "/scenarios"))
    return source, Path(os.environ.get("SCENARIOS_BUILD_DIR", source / "build"))


def render_scenario(scenario_id: str, *, force: bool = True) -> Scenario:
    source, build = _dirs()
    scenario = library.load(source, scenario_id)
    changed = (source / f"{scenario_id}.yaml").stat().st_mtime
    wavs = [build / scenario_id / f"{s}.wav" for s in ("caller", "agent")]
    if force or any(not w.exists() or w.stat().st_mtime < changed for w in wavs):
        render.render(scenario, build)
    return scenario


def render_all() -> None:
    """Renders what is missing or stale. A first render can outlast the api's request timeout."""
    for path in sorted(_dirs()[0].glob("*.yaml")):
        try:
            render_scenario(path.stem, force=False)
        except Exception as exc:  # one bad scenario must not keep the service down
            log.error("render of %s failed: %s", path.stem, type(exc).__name__)


async def run_scenario(scenario_id: str) -> str:
    async with _render_lock:
        await asyncio.to_thread(render_scenario, scenario_id, force=False)
    # Where FreeSWITCH mounts the build output (the dialplan plays <this>/<id>/agent.wav).
    playback = os.environ.get("PLAYBACK_DIR", "/scenarios")
    return await esl.originate_scenario(
        scenario_id,
        f"{playback}/{scenario_id}/caller.wav",
        host=os.environ.get("ESL_HOST", "freeswitch"),
        port=int(os.environ.get("ESL_PORT", "8023")),
        password=ESL_PASSWORD_FILE.read_text().strip(),
        ssl_context=tls.client_context(),
        uuid=str(uuid.uuid4()),
    )
