"""HTTP 8300, for the api only: POST /run/{id} -> {call_uuid}."""

import logging
from typing import Annotated

from fastapi import FastAPI, HTTPException
from fastapi import Path as PathParam
from insights.schemas import SCENARIO_ID_PATTERN

from scenario_runner import esl, runner

log = logging.getLogger(__name__)
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.post("/run/{scenario_id}")
async def run(
    scenario_id: Annotated[str, PathParam(pattern=rf"^{SCENARIO_ID_PATTERN}$", max_length=64)],
) -> dict[str, str]:
    try:
        return {"call_uuid": await runner.run_scenario(scenario_id)}
    except FileNotFoundError:
        raise HTTPException(404, "unknown scenario") from None
    except esl.EslError:
        log.exception("originate failed")
        raise HTTPException(502, "could not start the call") from None
