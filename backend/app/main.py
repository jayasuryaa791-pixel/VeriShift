from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import db
from app.api.routes import router
from app.config import settings
from app.services import instance_lock, orchestrator

log = logging.getLogger(__name__)


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    # Create any missing tables before the first request, so a fresh DATABASE_URL works. create_all never drops or
    # alters an existing table. Called through the module so tests can replace it.
    #
    # MVP constraint: one server process per SQLite database (see app.services.instance_lock); a non-SQLite
    # DATABASE_URL is refused. The lock is taken BEFORE any run is touched; without it the app does not start.
    # Holding it proves no other live process can be executing runs of this database, so when THIS lifespan is the
    # first holder in the process, every run still queued/running was interrupted by a previous shutdown and is
    # marked failed, once, before the first request. A nested lifespan in the same process (lock.first is False)
    # never runs recovery: the first holder may be executing runs right now. A recovery failure prevents startup
    # (runs could otherwise stay active forever). The lock is released on shutdown and on any startup failure.
    lock = instance_lock.acquire_for_database(db.engine.url)
    try:
        db.init_db()
        if lock.first:
            _recover_or_refuse_to_start()
        else:
            log.info("Nested application lifespan in the same process: startup recovery skipped")
        yield
    finally:
        lock.release()


class StartupRecoveryError(RuntimeError):
    """Interrupted runs could not be marked failed at startup; the server does not start."""


def _recover_or_refuse_to_start() -> None:
    failed = False
    try:
        orchestrator.recover_interrupted_runs()
    except Exception as exc:
        # Logged without the exception chain or unredacted text (orchestrator.safe_traceback).
        log.error("Startup recovery of interrupted runs failed:\n%s", orchestrator.safe_traceback(exc))
        failed = True
    if failed:
        # Raised outside the except block, so it carries no __context__ to the ASGI server's traceback.
        raise StartupRecoveryError(
            "Startup recovery of interrupted runs failed; the server did not start (details in the log)."
        )


def create_app() -> FastAPI:
    app = FastAPI(title=settings.app_name, version=settings.app_version, lifespan=_lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:5174",
            "http://127.0.0.1:5174",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(router)

    @app.exception_handler(HTTPException)
    async def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail
        if isinstance(detail, dict) and "message" in detail:
            code = str(detail.get("code", f"http_{exc.status_code}"))
            message = str(detail["message"])
            details = detail.get("details", {})
        else:
            code = f"http_{exc.status_code}"
            message = str(detail) if detail else "Request failed"
            details = {}

        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": code,
                    "message": message,
                    "details": details,
                }
            },
        )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()