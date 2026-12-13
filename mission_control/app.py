"""ASGI application and local server entry point."""

from os import getenv
from pathlib import Path
from typing import Literal

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .api import Collector, create_router

ASSETS = Path(__file__).with_name("static")
CONTENT_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)


class HealthResponse(BaseModel):
    status: Literal["ok"]


def health() -> HealthResponse:
    return HealthResponse(status="ok")


def _live_interval(override: float | None) -> float:
    error = "MISSION_CONTROL_LIVE_INTERVAL_SECONDS doit être compris entre 0.1 et 3600 secondes."
    try:
        seconds = float(override if override is not None else getenv("MISSION_CONTROL_LIVE_INTERVAL_SECONDS", "2"))
    except (ValueError, TypeError):
        raise ValueError(error) from None
    if not 0.1 <= seconds <= 3600:
        raise ValueError(error)
    return seconds


def create_app(collector: Collector | None = None, *, live_interval: float | None = None) -> FastAPI:
    application = FastAPI(title="Mission Control", openapi_url=None, redirect_slashes=False)
    application.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])
    application.add_api_route("/health", health, methods=["GET"])
    application.include_router(create_router(collector, _live_interval(live_interval)))

    @application.middleware("http")
    async def protect_response(request: Request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CONTENT_POLICY
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/api/") or request.url.path == "/":
            response.headers["Cache-Control"] = "no-store"
        return response

    @application.get("/")
    def dashboard() -> FileResponse:
        return FileResponse(ASSETS / "index.html", media_type="text/html")

    @application.get("/assets/styles.css")
    def styles() -> FileResponse:
        return FileResponse(ASSETS / "styles.css", media_type="text/css")

    @application.get("/assets/app.js")
    def javascript() -> FileResponse:
        return FileResponse(ASSETS / "app.js", media_type="text/javascript")

    return application


app = create_app()


def main() -> None:
    uvicorn.run(app, host="127.0.0.1", port=8000)
