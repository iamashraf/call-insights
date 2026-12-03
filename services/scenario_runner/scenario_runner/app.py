"""HTTP 8300, for the api only: POST /run/{id} -> {call_uuid}."""

import logging
import subprocess  # noqa: S404
from typing import Annotated

from fastapi import FastAPI, HTTPException
from fastapi import Path as PathParam
from insights.schemas import SCENARIO_ID_PATTERN

from scenario_runner import esl, library, runner

log = logging.getLogger(__name__)
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.post("/run/{scenario_id}")
async def run(
    scenario_id: Annotated[str, PathParam(pattern=rf"^{SCENARIO_ID_PATTERN}$", max_length=64)],
) -> dict[str, str]:
    try:
        return {"call_uuid": await runner.run_scenario(scenario_id)}
    except library.UnknownScenario:
        raise HTTPException(404, "unknown scenario") from None
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        # Paths and scenario text only, no secrets or PII, so the message is safe to log.
        detail = exc.filename if isinstance(exc, OSError) else type(exc).__name__
        log.error("scenario setup failed: %s %s", type(exc).__name__, detail)
        raise HTTPException(500, "scenario runner is misconfigured") from None
    except esl.EslError:
        log.exception("originate failed")
        raise HTTPException(502, "could not start the call") from None
