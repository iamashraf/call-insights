"""Builds the two apps. They share one State, so internal events reach browser sockets."""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from api.deps import Deps, State
from api.internal import add_internal_routes
from api.public import add_public_routes
from api.security import BodyLimit, SecurityHeaders

__all__ = ["Deps", "create_apps"]


async def _invalid(_: Request, __: Exception) -> JSONResponse:
    # The default handler echoes the input, which can be a password or a transcript.
    return JSONResponse({"detail": "invalid request"}, 422)


def _app() -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_exception_handler(RequestValidationError, _invalid)
    app.add_middleware(BodyLimit)
    app.add_middleware(SecurityHeaders)
    return app


def create_apps(deps: Deps) -> tuple[FastAPI, FastAPI]:
    state = State(deps)
    public, internal = _app(), _app()
    add_public_routes(public, state)
    add_internal_routes(internal, state)
    return public, internal
