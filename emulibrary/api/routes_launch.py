from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from emulibrary.api.common import ctx, ok, parse_os_param, require_api
from emulibrary.core.errors import EmuError
from emulibrary.core.launch import build_launch_plan

router = APIRouter(prefix="/v1", tags=["launch"], dependencies=[Depends(require_api)])


@router.get("/launch-plan")
def launch_plan(
    request: Request,
    platform: str,
    rom_path: str,
    emulator: str | None = None,
    core: str | None = None,
    os: str | None = None,
    check_bios: bool = False,
) -> dict[str, Any]:
    context = ctx(request)
    if not platform or not rom_path:
        raise EmuError("LAUNCH_ARGUMENT_MISSING", "platform and rom_path are required", http_status=400)
    target = parse_os_param(os, context) if os else context.os
    result = build_launch_plan(
        context.catalog, context.env(), platform, emulator, rom_path,
        core=core, target=target, check_bios=check_bios,
    )
    code = "LAUNCH_READY" if result.get("available") else str(result.get("reason") or "LAUNCH_UNAVAILABLE")
    message = "Launch plan is ready." if result.get("available") else str(result.get("message") or "")
    return ok(result, code=code, message=message, context=context)
