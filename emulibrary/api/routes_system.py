from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from emulibrary.api.common import ctx, ok, require_api
from emulibrary.core.osinfo import os_catalog_flat

health_router = APIRouter(tags=["system"])
router = APIRouter(prefix="/v1", tags=["system"], dependencies=[Depends(require_api)])


@health_router.get("/v1/health")
def health(request: Request) -> dict[str, Any]:
    context = ctx(request)
    return {
        "ok": True,
        "status": {"code": "OK", "message": "emulibrary is running", "level": "info"},
        "data": {
            "status": "ok",
            "version": __import__("emulibrary").__version__,
            "read_only": context.settings.read_only,
        },
    }


@router.get("/system")
def system(request: Request, refresh: bool = False) -> dict[str, Any]:
    context = ctx(request)
    env = context.env(refresh=refresh)
    return ok(context.system_summary(refresh=False), context=context, env=env)


@router.get("/os")
def os_info(request: Request) -> dict[str, Any]:
    context = ctx(request)
    env = context.env()
    return ok({
        "detected": env.os.to_dict(),
        "known": env.os_known,
        "catalog": context.os_data,
        "supported": os_catalog_flat(context.os_data),
    }, context=context, env=env)


@router.get("/devices")
def devices(request: Request) -> dict[str, Any]:
    context = ctx(request)
    env = context.env()
    items = []
    for device in context.catalog.devices.values():
        items.append({
            "id": device.id,
            "label": device.label,
            "os_family": device.os_family,
            "match": device.match,
            "display": device.display,
            "default_for": device.default_for,
            "notes": device.notes,
            "detected": device.id == env.device.device_id,
        })
    return ok({"devices": items, "count": len(items), "detected": env.device.device_id},
              context=context, env=env)


@router.get("/devices/detect")
def detect_device_endpoint(request: Request) -> dict[str, Any]:
    context = ctx(request)
    env = context.env()
    return ok({
        "device": env.device.to_dict(),
        "os": env.os.to_dict(),
        "override": "Pass device=<id> to config queries to choose a profile explicitly.",
    }, context=context, env=env)


@router.get("/tools")
def tools(request: Request, refresh: bool = False) -> dict[str, Any]:
    context = ctx(request)
    env = context.env(refresh=refresh)
    return ok({
        "tools": env.tools,
        "flatpak_apps": env.flatpak_apps,
        "flatpak_remotes": env.flatpak_remotes,
        "warnings": env.warnings,
    }, context=context, env=env)


@router.get("/catalog")
def catalog_dump(request: Request, include: str = "platforms,emulators,devices,os") -> dict[str, Any]:
    context = ctx(request)
    wanted = {part.strip() for part in include.split(",") if part.strip()}
    return ok(context.catalog.to_dict(include=wanted), context=context)


@router.get("/catalog/health")
def catalog_health(request: Request) -> dict[str, Any]:
    context = ctx(request)
    issues = context.catalog.validate()
    errors = [item for item in issues if item["severity"] == "error"]
    warnings = [item for item in issues if item["severity"] == "warning"]
    return ok({
        "healthy": not errors,
        "summary": context.catalog.summary(),
        "errors": errors,
        "warnings": warnings,
        "issue_count": len(issues),
        "data_dir": str(context.settings.data_dir),
    }, context=context)
