from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from emulibrary.api.common import ctx, ok, parse_os_param, require_api
from emulibrary.api.serializers import emulator_summary, installed_emulator_ids, platform_summary
from emulibrary.core import bios as bios_core
from emulibrary.core.catalog import EmulatorSpec, PlatformSpec
from emulibrary.core.detect import method_applicability_for_target
from emulibrary.core.errors import EmuError
from emulibrary.core.installs import build_plan, resolve_plan

router = APIRouter(prefix="/v1", tags=["catalog"], dependencies=[Depends(require_api)])


def _platform(context, value: str) -> PlatformSpec:
    platform = context.catalog.find_platform(value)
    if not platform:
        raise EmuError("PLATFORM_NOT_FOUND", f"unknown platform '{value}'", http_status=404)
    return platform


def _emulator(context, value: str) -> EmulatorSpec:
    emulator = context.catalog.find_emulator(value)
    if not emulator:
        raise EmuError("EMULATOR_NOT_FOUND", f"unknown emulator '{value}'", http_status=404)
    return emulator


@router.get("/platforms")
def platforms(request: Request, os: str | None = None, include_emulators: bool = False,
              q: str | None = None) -> dict[str, Any]:
    context = ctx(request)
    env = context.env()
    target = parse_os_param(os, context)
    local_target = target.family == env.os.family and target.matches(env.os)
    emulators = list(context.catalog.emulators.values())
    installed_ids = installed_emulator_ids(context, env, emulators) if local_target else None
    query = (q or "").lower()
    items = []
    for platform in context.catalog.platforms.values():
        if query and query not in platform.name.lower() and query not in " ".join(platform.aliases).lower() and query != platform.id:
            continue
        item = platform_summary(context.catalog, platform, installed_ids=installed_ids)
        if include_emulators:
            item["emulators"] = [
                emulator_summary(context, emu, env, target_os=target, include_methods=False)
                for emu in context.catalog.emulators_for_platform(platform.id)
            ]
        items.append(item)
    return ok({
        "platforms": items,
        "count": len(items),
        "os": target.to_dict(),
        "installed_state_known": local_target,
    }, context=context, env=env)


@router.get("/platforms/{platform_id}")
def platform_detail(request: Request, platform_id: str, os: str | None = None,
                    include_paths: bool = False) -> dict[str, Any]:
    context = ctx(request)
    env = context.env()
    target = parse_os_param(os, context)
    platform = _platform(context, platform_id)
    local_target = target.family == env.os.family and target.matches(env.os)
    emulators = context.catalog.emulators_for_platform(platform.id)
    installed_ids = installed_emulator_ids(context, env, emulators) if local_target else None
    data = platform_summary(context.catalog, platform, installed_ids=installed_ids)
    data["emulators"] = [
        emulator_summary(context, emu, env, target_os=target, include_installs=True,
                         include_methods=True, include_paths=include_paths)
        for emu in emulators
    ]
    data["bios_groups"] = [
        {
            "id": group.id,
            "label": group.label,
            "mode": group.mode,
            "kind": group.kind,
            "required": group.required,
            "required_for": group.required_for,
            "recommended_for": group.recommended_for,
            "file_count": len(group.files),
            "allow_unknown": group.allow_unknown,
            "notes": group.notes,
        }
        for group in context.catalog.bios_groups_for(platform.id)
    ]
    data["os"] = target.to_dict()
    return ok(data, context=context, env=env)


@router.get("/emulators")
def emulators(request: Request, platform: str | None = None, os: str | None = None,
              installed: bool | None = None, q: str | None = None,
              include_installs: bool = True, include_paths: bool = False) -> dict[str, Any]:
    context = ctx(request)
    env = context.env()
    target = parse_os_param(os, context)
    if platform:
        platform_spec = _platform(context, platform)
        candidates = context.catalog.emulators_for_platform(platform_spec.id)
    else:
        candidates = list(context.catalog.emulators.values())
    query = (q or "").lower()
    local_target = target.family == env.os.family and target.matches(env.os)
    items = []
    for emulator in sorted(candidates, key=lambda e: e.name.casefold()):
        if query and query not in emulator.name.lower() and query not in emulator.id and query not in " ".join(
            str(a) for a in emulator.raw.get("aliases", [])
        ).lower():
            continue
        item = emulator_summary(
            context, emulator, env, target_os=target,
            include_installs=include_installs, include_methods=True, include_paths=include_paths,
        )
        if installed is not None:
            if not local_target:
                continue
            if bool(item["installed"]) is not installed:
                continue
        items.append(item)
    return ok({
        "emulators": items,
        "count": len(items),
        "platform": platform,
        "os": target.to_dict(),
        "installed_state_known": local_target,
    }, context=context, env=env)


@router.get("/emulators/{emulator_id}")
def emulator_detail(request: Request, emulator_id: str, os: str | None = None,
                    include_paths: bool = True) -> dict[str, Any]:
    context = ctx(request)
    env = context.env()
    target = parse_os_param(os, context)
    emulator = _emulator(context, emulator_id)
    item = emulator_summary(
        context, emulator, env, target_os=target,
        include_installs=True, include_methods=True, include_paths=include_paths,
    )
    item["os"] = target.to_dict()
    item["bios_groups"] = [
        {
            "id": group.id,
            "platform": group.platform,
            "label": group.label,
            "mode": group.mode,
            "kind": group.kind,
            "required": group.required,
            "required_for": group.required_for,
            "recommended_for": group.recommended_for,
            "file_count": len(group.files),
            "allow_unknown": group.allow_unknown,
            "notes": group.notes,
        }
        for platform_id in emulator.platforms
        for group in context.catalog.bios_groups_for(platform_id)
        if group.required_for or group.recommended_for
    ]
    item["configs"] = context.configs.list_configs(emulator=emulator.id, limit=100)["items"]
    return ok(item, context=context, env=env)


@router.get("/emulators/{emulator_id}/install-options")
def install_options(request: Request, emulator_id: str, os: str | None = None,
                    scope: str | None = None, allow_sudo: bool | None = None) -> dict[str, Any]:
    context = ctx(request)
    env = context.env()
    target = parse_os_param(os, context)
    emulator = _emulator(context, emulator_id)
    use_sudo = context.settings.allow_sudo if allow_sudo is None else allow_sudo
    local_target = target.family == env.os.family and target.matches(env.os)
    options = []
    recommended = None
    for method in emulator.install_methods:
        if local_target:
            plan = build_plan(context.catalog, emulator, method, env, scope=scope, allow_sudo=use_sudo)
            item = plan.to_dict()
            item["id"] = method.id
            item["confidence"] = method.confidence
            item["source"] = method.source
            if plan.applicable and recommended is None:
                recommended = method.id
        else:
            item = method_applicability_for_target(method, env, target)
            item["method"] = method.id
            item["method_type"] = method.type
            item["scope"] = scope or method.scope or "user"
            item["steps"] = []
            item["already_installed"] = False
            item["warnings"] = [
                f"this host is {env.os.canonical}; install preflight is only available for the host OS"
            ]
            if item.get("reason") is None:
                item["reason"] = "TARGET_NOT_HOST"
        options.append(item)
    return ok({
        "emulator": emulator.id,
        "emulator_name": emulator.name,
        "os": target.to_dict(),
        "scope": scope,
        "allow_sudo": use_sudo,
        "recommended_method": recommended,
        "options": options,
    }, context=context, env=env)


@router.get("/emulators/{emulator_id}/install-plan")
def install_plan(request: Request, emulator_id: str, method: str | None = None,
                 os: str | None = None, scope: str | None = None,
                 allow_sudo: bool | None = None) -> dict[str, Any]:
    context = ctx(request)
    env = context.env()
    target = parse_os_param(os, context)
    emulator = _emulator(context, emulator_id)
    if not (target.family == env.os.family and target.matches(env.os)):
        raise EmuError(
            "FOREIGN_OS", f"install plans can only be built for the host OS ({env.os.canonical})",
            http_status=501,
            remediation="Use install-options to inspect catalogue support for another OS.",
        )
    plan = resolve_plan(context.catalog, emulator, env, method_id=method, scope=scope,
                        allow_sudo=context.settings.allow_sudo if allow_sudo is None else allow_sudo)
    return ok({
        "emulator": emulator.id,
        "emulator_name": emulator.name,
        "os": env.os.to_dict(),
        "plan": plan.to_dict(),
    }, context=context, env=env)


@router.get("/bios")
@router.get("/system-files", include_in_schema=False)
def bios(request: Request, platform: str | None = None, emulator: str | None = None,
         os: str | None = None, scan: bool = True) -> dict[str, Any]:
    context = ctx(request)
    env = context.env()
    if os and platform:
        parse_os_param(os, context, local_only=True)
    if not platform:
        return ok(bios_core.bios_registry_summary(context.catalog, env), context=context, env=env)
    platform_spec = _platform(context, platform)
    emulator_spec = _emulator(context, emulator) if emulator else None
    if not scan:
        groups = context.catalog.bios_groups_for(platform_spec.id)
        return ok({
            "platform": platform_spec.id,
            "platform_name": platform_spec.name,
            "emulator": emulator_spec.id if emulator_spec else None,
            "ready": None,
            "summary": None,
            "groups": [
                {
                    "id": group.id,
                    "label": group.label,
                    "kind": group.kind,
                    "mode": group.mode,
                    "required": group.required,
                    "required_for": group.required_for,
                    "recommended_for": group.recommended_for,
                    "files": [
                        {
                            "name": file.name,
                            "aliases": list(file.aliases),
                            "region": file.region,
                            "required": file.required,
                            "match": file.match,
                            "expected_size_bytes": file.size_bytes,
                            "expected_md5": list(file.md5),
                            "expected_subdirs": list(file.expected_subdirs),
                            "note": file.note,
                        }
                        for file in group.files
                    ],
                    "notes": group.notes,
                }
                for group in groups
            ],
            "search_dirs": [],
            "scanned_at": None,
        }, context=context, env=env)
    result = bios_core.scan_bios(context.catalog, platform_spec.id, env, emulator_spec.id if emulator_spec else None)
    return ok(result, context=context, env=env)


@router.get("/bios/{platform_id}")
@router.get("/system-files/{platform_id}", include_in_schema=False)
def bios_platform(request: Request, platform_id: str, emulator: str | None = None,
                  os: str | None = None, scan: bool = True) -> dict[str, Any]:
    return bios(request, platform=platform_id, emulator=emulator, os=os, scan=scan)
