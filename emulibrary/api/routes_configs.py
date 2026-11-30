from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse

from emulibrary.api.common import ctx, is_admin, ok, pagination, parse_os_param, require_admin, require_api
from emulibrary.api.models import ConfigApplyBody, ConfigNoteBody
from emulibrary.core.catalog import os_spec_matches
from emulibrary.core.configrender import apply_config, render_config
from emulibrary.core.errors import EmuError
from emulibrary.core.osinfo import version_matches

router = APIRouter(prefix="/v1", tags=["configs"], dependencies=[Depends(require_api)])


@router.get("/configs")
def list_configs(request: Request, emulator: str | None = None, platform: str | None = None,
                 os: str | None = None, device: str | None = None,
                 status: str | None = None, q: str | None = None,
                 author: str | None = None, tag: str | None = None,
                 include_non_public: bool = False, limit: int = 50, offset: int = 0,
                 sort: str = "name") -> dict[str, Any]:
    context = ctx(request)
    env = context.env()
    admin = is_admin(request)
    if status and status not in {"builtin", "approved"} and not admin:
        raise EmuError("FORBIDDEN", "pending and rejected configs require the admin token", http_status=403)
    if include_non_public and not admin:
        raise EmuError("FORBIDDEN", "include_non_public requires the admin token", http_status=403)
    limit, offset = pagination(limit, offset)
    result = context.configs.list_configs(
        emulator=emulator, platform=platform, os_value=os, device=device,
        status=status, q=q, author=author, tag=tag,
        include_non_public=include_non_public or admin,
        limit=limit, offset=offset, sort=sort,
    )
    target = parse_os_param(os, context) if os else None
    for item in result["items"]:
        item["os_match"] = "family" if not target else _os_match(item["os"], target)
        item["device_match"] = not item.get("device") or item.get("device") == env.device.device_id
        item["applicable_on_this_host"] = os_spec_matches(item["os"], env.os) and item["device_match"]
    return ok({
        "configs": result["items"],
        "count": len(result["items"]),
        "total": result["total"],
        "limit": result["limit"],
        "offset": result["offset"],
        "order": sort,
    }, context=context, env=env)


def _os_match(spec: dict[str, Any], target) -> str:
    families = spec.get("families", [])
    distros = spec.get("distros", [])
    versions = spec.get("versions", [])
    if not families:
        return "any"
    if target.family not in families:
        return "none"
    if distros and target.distro in distros:
        if versions and target.version and any(version_matches(v, target.version) for v in versions):
            return "exact"
        if versions:
            return "distro-version-miss"
        return "distro"
    if distros:
        return "family-miss"
    return "family"


@router.get("/configs/{id_or_slug}")
def get_config(request: Request, id_or_slug: str, render: bool = True,
               include_content: bool = True, include_revisions: bool = False) -> dict[str, Any]:
    context = ctx(request)
    env = context.env()
    admin = is_admin(request)
    config = context.configs.get_config(
        id_or_slug, include_non_public=admin, include_revisions=include_revisions and admin,
    )
    config["os_match"] = _os_match(config["os"], env.os)
    config["device_match"] = not config.get("device") or config.get("device") == env.device.device_id
    config["applicable_on_this_host"] = os_spec_matches(config["os"], env.os) and config["device_match"]
    if render:
        config["render"] = render_config(config, context.catalog, env,
                                         include_content=include_content, include_diff=True)
    return ok(config, context=context, env=env)


@router.post("/configs/{id_or_slug}/apply")
def apply_named_config(request: Request, id_or_slug: str, body: ConfigApplyBody):
    context = ctx(request)
    context.guard_writable()
    env = context.env()
    config = context.configs.get_config(id_or_slug, include_non_public=is_admin(request))
    result = apply_config(
        config, context.catalog, env,
        dry_run=body.dry_run, backup=body.backup,
        create_dirs=body.create_dirs, force=body.force,
    )
    code = "CONFIG_APPLY_PLANNED" if body.dry_run else "CONFIG_APPLIED"
    message = "Dry run: no files were written." if body.dry_run else "Configuration applied with backups."
    return ok(result, code=code, message=message, context=context, env=env)


@router.get("/configs/{id_or_slug}/export")
def export_config(request: Request, id_or_slug: str) -> dict[str, Any]:
    context = ctx(request)
    exported = context.configs.export_config(id_or_slug, include_non_public=is_admin(request))
    return ok(exported, code="CONFIG_EXPORTED", context=context)


@router.get("/configs/{id_or_slug}/revisions")
def config_revisions(request: Request, id_or_slug: str) -> dict[str, Any]:
    require_admin(request)
    context = ctx(request)
    config = context.configs.get_config(id_or_slug, include_non_public=True, include_revisions=True)
    return ok({
        "config": {k: config[k] for k in ("id", "slug", "name", "status", "version")},
        "revisions": config.get("revisions", []),
    }, context=context)


@router.post("/config-submissions", status_code=201)
def submit_config(request: Request, payload: dict[str, Any] = Body(...)):
    context = ctx(request)
    context.guard_writable()
    auto = context.settings.auto_approve_configs
    config, warnings = context.configs.create_submission(
        payload, context.catalog, auto_approve=auto, approved_by="auto" if auto else None,
    )
    code = "CONFIG_SUBMISSION_APPROVED" if auto else "CONFIG_SUBMISSION_PENDING"
    message = (
        "Submission was auto-approved by the operator setting."
        if auto else "Submission is pending review."
    )
    body = ok({"config": config, "warnings": warnings}, code=code, message=message, context=context)
    return JSONResponse(status_code=201, content=body)


@router.get("/config-submissions")
def list_submissions(request: Request, status: str | None = None,
                     emulator: str | None = None, limit: int = 50,
                     offset: int = 0) -> dict[str, Any]:
    require_admin(request)
    context = ctx(request)
    limit, offset = pagination(limit, offset)
    result = context.configs.list_configs(
        emulator=emulator, status=status, include_non_public=True,
        limit=limit, offset=offset, sort="created_at",
    )
    items = [item for item in result["items"] if item["status"] != "builtin"]
    return ok({
        "submissions": items,
        "count": len(items),
        "total": len(items),
        "limit": limit,
        "offset": offset,
    }, context=context)


@router.get("/config-submissions/{id_or_slug}")
def get_submission(request: Request, id_or_slug: str) -> dict[str, Any]:
    require_admin(request)
    context = ctx(request)
    config = context.configs.get_config(id_or_slug, include_non_public=True, include_revisions=True)
    if config["status"] == "builtin":
        raise EmuError("CONFIG_BUILTIN", "that id is a built-in configuration, not a submission", http_status=404)
    return ok(config, context=context)


@router.post("/config-submissions/{id_or_slug}/approve")
def approve_submission(request: Request, id_or_slug: str, body: ConfigNoteBody | None = None):
    reviewer = require_admin(request)
    context = ctx(request)
    config = context.configs.set_status(
        id_or_slug, "approved", note=(body.note if body else None), reviewer=reviewer,
    )
    return ok(config, code="CONFIG_APPROVED", message="Configuration approved.", context=context)


@router.post("/config-submissions/{id_or_slug}/reject")
def reject_submission(request: Request, id_or_slug: str, body: ConfigNoteBody | None = None):
    reviewer = require_admin(request)
    context = ctx(request)
    config = context.configs.set_status(
        id_or_slug, "rejected", note=(body.note if body else None), reviewer=reviewer,
    )
    return ok(config, code="CONFIG_REJECTED", message="Configuration rejected.", context=context)
