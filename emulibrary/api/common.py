from __future__ import annotations

import hmac
from typing import Any

from fastapi import Request

from emulibrary.core.context import AppContext
from emulibrary.core.detect import Environment
from emulibrary.core.errors import EmuError, ok_status
from emulibrary.core.osinfo import OsTarget, parse_os_string
from emulibrary.core.util import utc_now

LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


def ctx(request: Request) -> AppContext:
    return request.app.state.ctx


def meta(context: AppContext, env: Environment | None = None, **extra: Any) -> dict[str, Any]:
    environment = env or context.env()
    out = {
        "os": environment.os.to_dict(),
        "device": environment.device.to_dict(),
        "catalog": {"schema": context.catalog.schema, "updated": context.catalog.updated},
        "read_only": context.settings.read_only,
        "generated_at": utc_now(),
    }
    out.update(extra)
    return out


def ok(data: Any, *, code: str = "OK", message: str = "", context: AppContext | None = None,
       env: Environment | None = None, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "ok": True,
        "status": ok_status(code, message),
        "data": data,
    }
    if context is not None:
        body["meta"] = meta(context, env, **extra)
    return body


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return None


def require_api(request: Request) -> None:
    context = ctx(request)
    provided = _bearer(request)
    admin = context.settings.admin_token
    if provided and admin and hmac.compare_digest(provided, admin):
        return
    expected = context.settings.api_token
    if not expected:
        return
    if not provided or not hmac.compare_digest(provided, expected):
        raise EmuError(
            "UNAUTHORIZED",
            "a valid API bearer token is required",
            http_status=401,
            remediation="Send Authorization: Bearer <EMULIB_API_TOKEN>.",
        )


def require_admin(request: Request) -> str:
    context = ctx(request)
    expected = context.settings.admin_token
    if expected:
        provided = _bearer(request)
        if not provided or not hmac.compare_digest(provided, expected):
            raise EmuError("FORBIDDEN", "the admin token is required", http_status=403)
        return "admin-token"
    client = request.client.host if request.client else ""
    if client in LOCAL_HOSTS:
        return "local"
    raise EmuError(
        "FORBIDDEN",
        "config review is only available from localhost or with EMULIB_ADMIN_TOKEN",
        http_status=403,
    )


def is_admin(request: Request) -> bool:
    context = ctx(request)
    if context.settings.admin_token:
        provided = _bearer(request)
        return bool(provided and hmac.compare_digest(provided, context.settings.admin_token))
    client = request.client.host if request.client else ""
    return client in LOCAL_HOSTS


def parse_os_param(value: str | None, context: AppContext, *, local_only: bool = False) -> OsTarget:
    target = parse_os_string(value) if value else context.os
    if target.family not in {"linux", "windows", "macos", "unknown"}:
        raise EmuError("OS_UNKNOWN", f"unknown OS family '{target.family}'", http_status=400)
    if local_only and not (target.family == context.os.family and target.matches(context.os)):
        raise EmuError(
            "OS_MISMATCH",
            f"this endpoint scans the local host ({context.os.canonical}) and cannot inspect {target.canonical}",
            http_status=501,
            remediation="Run emulibrary on that OS, or omit os to scan this host.",
        )
    return target


def kinds_from_query(kind: str | None, kinds: str | None, include_states: bool) -> set[str] | None:
    if kinds:
        value = {part.strip() for part in kinds.split(",") if part.strip()}
        if not value:
            raise EmuError("KINDS_INVALID", "kinds must name at least one kind", http_status=400)
        return value
    if kind:
        return {kind.strip()}
    if include_states:
        return {"save", "memory_card", "state"}
    return None


def pagination(limit: int, offset: int, *, max_limit: int = 200) -> tuple[int, int]:
    if limit < 1:
        raise EmuError("LIMIT_INVALID", "limit must be at least 1", http_status=400)
    if limit > max_limit:
        limit = max_limit
    if offset < 0:
        raise EmuError("OFFSET_INVALID", "offset must be zero or greater", http_status=400)
    return limit, offset
