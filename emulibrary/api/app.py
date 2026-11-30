from __future__ import annotations

import json
import logging
import os
import traceback
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from emulibrary.core.context import AppContext
from emulibrary.core.errors import EmuError
from emulibrary.core.settings import Settings
from emulibrary.core.util import utc_now

from emulibrary.api import routes_catalog, routes_configs, routes_installs, routes_launch, routes_layout, routes_saves, routes_system

logger = logging.getLogger("emulibrary.api")


def _error_meta(request: Request) -> dict[str, Any] | None:
    context: AppContext | None = getattr(request.app.state, "ctx", None)
    if context is None:
        return None
    return {
        "os": context.os.to_dict(),
        "catalog": {"schema": context.catalog.schema, "updated": context.catalog.updated},
        "read_only": context.settings.read_only,
        "generated_at": utc_now(),
    }


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        context = AppContext(settings or Settings.from_env())
        app.state.ctx = context
        logger.info("emulibrary started: %s, catalog %s", context.os.canonical, context.catalog.updated)
        try:
            yield
        finally:
            context.close()

    app = FastAPI(
        title="emulibrary",
        version=__import__("emulibrary").__version__,
        description=(
            "API-first management of emulators, BIOS/system files, saves, and named per-OS "
            "configurations. Local filesystem operations are Linux-first; macOS and Windows "
            "targeting is modelled in the catalogue."
        ),
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )

    origins = [item.strip() for item in os.environ.get("EMULIB_CORS_ORIGINS", "").split(",") if item.strip()]
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
        )

    @app.exception_handler(EmuError)
    async def emu_error_handler(request: Request, exc: EmuError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={
                "ok": False,
                "status": exc.status(),
                "meta": _error_meta(request),
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "ok": False,
                "status": {
                    "code": "VALIDATION_ERROR",
                    "message": "request validation failed",
                    "level": "error",
                    "details": {"errors": jsonable_encoder(exc.errors())},
                },
                "meta": _error_meta(request),
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = "NOT_FOUND" if exc.status_code == 404 else "HTTP_ERROR"
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "ok": False,
                "status": {"code": code, "message": str(exc.detail), "level": "error"},
                "meta": _error_meta(request),
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.error("unhandled API error: %s\n%s", exc, traceback.format_exc())
        return JSONResponse(
            status_code=500,
            content={
                "ok": False,
                "status": {
                    "code": "INTERNAL_ERROR",
                    "message": "an unexpected error occurred; see the server log",
                    "level": "error",
                },
                "meta": _error_meta(request),
            },
        )

    app.include_router(routes_system.health_router)
    app.include_router(routes_system.router)
    app.include_router(routes_catalog.router)
    app.include_router(routes_layout.router)
    app.include_router(routes_launch.router)
    app.include_router(routes_saves.router)
    app.include_router(routes_configs.router)
    app.include_router(routes_installs.router)

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse(url="/docs")

    return app


app = create_app()
