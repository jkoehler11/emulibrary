from __future__ import annotations

import base64
import binascii
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from emulibrary.api.common import ctx, kinds_from_query, ok, parse_os_param, require_api
from emulibrary.api.models import SaveImportBody
from emulibrary.core import saves as saves_core
from emulibrary.core.errors import EmuError
from emulibrary.core.util import format_bytes, is_relative_to, safe_component

router = APIRouter(prefix="/v1", tags=["saves"], dependencies=[Depends(require_api)])


def _filter_result(result: dict[str, Any], *, rom_key: str | None, fmt: str | None,
                   scope: str | None, orphan: bool | None, game_id: str | None) -> dict[str, Any]:
    def keep(item: dict[str, Any]) -> bool:
        if rom_key and (item.get("rom_key") or "").casefold() != rom_key.casefold():
            return False
        if game_id and (item.get("game_id") or "").casefold() != game_id.casefold():
            return False
        if fmt and item.get("format") != fmt:
            return False
        if scope and item.get("scope") != scope:
            return False
        if orphan is not None and bool(item.get("orphan")) is not orphan:
            return False
        return True

    filtered = [item for item in result.get("saves", []) if keep(item)]
    result["saves"] = filtered
    result["count"] = len(filtered)
    for group in result.get("by_emulator", []):
        group_saves = [item for item in group.get("saves", []) if keep(item)]
        group["saves"] = group_saves
        group["count"] = len(group_saves)
    return result


@router.get("/saves")
def list_saves(request: Request, platform: str, os: str | None = None,
               emulator: str | None = None, kind: str | None = None,
               kinds: str | None = None, include_states: bool = False,
               rom_key: str | None = None, game_id: str | None = None,
               format: str | None = None, scope: str | None = None,
               orphan: bool | None = None, checksum: bool = False,
               include_locations: bool = False) -> dict[str, Any]:
    context = ctx(request)
    env = context.env()
    parse_os_param(os, context, local_only=True)
    kind_set = kinds_from_query(kind, kinds, include_states)
    result = saves_core.list_saves_for_platform(
        context.catalog, platform, env,
        emulator_id=emulator, kinds=kind_set, checksum=checksum,
        include_locations=include_locations,
    )
    result = _filter_result(result, rom_key=rom_key, fmt=format, scope=scope,
                            orphan=orphan, game_id=game_id)
    return ok(result, context=context, env=env)


@router.get("/saves/{save_id}")
def save_detail(request: Request, save_id: str, checksum: bool = False) -> dict[str, Any]:
    context = ctx(request)
    env = context.env()
    item = saves_core.get_save(context.catalog, save_id, env, checksum=checksum)
    item["content_url"] = f"/v1/saves/{save_id}/content" if not item.get("is_dir") else None
    return ok(item, context=context, env=env)


@router.get("/saves/{save_id}/content")
def save_content(request: Request, save_id: str):
    context = ctx(request)
    env = context.env()
    item = saves_core.get_save(context.catalog, save_id, env)
    if item.get("is_dir"):
        raise EmuError(
            "SAVE_IS_DIRECTORY", "this save artifact is a directory; archive export is not implemented yet",
            http_status=409,
        )
    path = Path(item["path"])
    if not path.is_file():
        raise EmuError("SAVE_NOT_FOUND", "save file disappeared", http_status=404)
    return FileResponse(
        path=str(path),
        media_type="application/octet-stream",
        filename=safe_component(path.name, fallback="save"),
        headers={"X-EmuLibrary-Save-Id": save_id},
    )


def _resolve_payload(body: SaveImportBody, context) -> bytes:
    if bool(body.content_base64) == bool(body.source_path):
        raise EmuError(
            "SAVE_SOURCE_REQUIRED",
            "provide exactly one of content_base64 or source_path",
            http_status=400,
        )
    if body.content_base64:
        try:
            data = base64.b64decode(body.content_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise EmuError("SAVE_BASE64_INVALID", "content_base64 is not valid base64", http_status=400) from exc
    else:
        source = Path(body.source_path or "").expanduser().resolve(strict=False)
        if not source.is_file():
            raise EmuError("SAVE_SOURCE_NOT_FOUND", f"source_path is not a file: {source}", http_status=400)
        allowed = [context.settings.home, *context.settings.rom_dirs, Path("/tmp")]
        if not any(is_relative_to(source, root) for root in allowed):
            raise EmuError(
                "SAVE_SOURCE_NOT_ALLOWED",
                "source_path must be under the home directory, a configured ROM directory, or /tmp",
                http_status=403,
                remediation="Use the multipart upload endpoint for files from other locations.",
            )
        size = source.stat().st_size
        if size > context.settings.max_save_bytes:
            raise EmuError("SAVE_TOO_LARGE", f"save is {format_bytes(size)}; limit is {format_bytes(context.settings.max_save_bytes)}", http_status=413)
        data = source.read_bytes()
    if len(data) > context.settings.max_save_bytes:
        raise EmuError(
            "SAVE_TOO_LARGE",
            f"save is {format_bytes(len(data))}; limit is {format_bytes(context.settings.max_save_bytes)}",
            http_status=413,
        )
    return data


@router.post("/saves")
def import_save(request: Request, body: SaveImportBody):
    context = ctx(request)
    context.guard_writable()
    env = context.env()
    parse_os_param(body.os, context, local_only=True)
    data = _resolve_payload(body, context)
    result = saves_core.import_save(
        context.catalog, body.platform, body.emulator, env, data,
        filename=body.filename, rom_key=body.rom_key, kind=body.kind,
        conflict=body.conflict, dry_run=body.dry_run, location_id=body.location_id,
        create_dirs=body.create_dirs, force=body.force,
        rom_dir=body.rom_dir,
        max_bytes=context.settings.max_save_bytes,
    )
    code = "SAVE_IMPORT_PLANNED" if body.dry_run else "SAVE_IMPORTED"
    message = "Dry run: no file was written." if body.dry_run else "Save imported."
    payload = ok(result, code=code, message=message, context=context, env=env)
    return JSONResponse(status_code=200 if body.dry_run else 201, content=payload)


@router.post("/saves/upload")
async def upload_save(
    request: Request,
    platform: str = Form(...),
    emulator: str = Form(...),
    file: UploadFile = File(...),
    os: str | None = Form(None),
    rom_key: str | None = Form(None),
    filename: str | None = Form(None),
    kind: str = Form("auto"),
    conflict: str = Form("backup"),
    dry_run: bool = Form(False),
    location_id: str | None = Form(None),
    create_dirs: bool = Form(False),
    force: bool = Form(False),
    rom_dir: str | None = Form(None),
):
    context = ctx(request)
    context.guard_writable()
    env = context.env()
    parse_os_param(os, context, local_only=True)
    if kind not in {"auto", "save", "memory_card"}:
        raise EmuError("SAVE_KIND_UNSUPPORTED", "kind must be auto, save, or memory_card", http_status=400)
    if conflict not in {"backup", "fail", "overwrite"}:
        raise EmuError("SAVE_CONFLICT_POLICY", "conflict must be backup, fail, or overwrite", http_status=400)
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        size += len(chunk)
        if size > context.settings.max_save_bytes:
            raise EmuError(
                "SAVE_TOO_LARGE",
                f"uploaded save exceeds the {format_bytes(context.settings.max_save_bytes)} limit",
                http_status=413,
            )
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise EmuError("SAVE_EMPTY", "uploaded save is empty", http_status=400)
    result = saves_core.import_save(
        context.catalog, platform, emulator, env, data,
        filename=filename or file.filename, rom_key=rom_key, kind=kind,
        conflict=conflict, dry_run=dry_run, location_id=location_id,
        create_dirs=create_dirs, force=force,
        rom_dir=rom_dir,
        max_bytes=context.settings.max_save_bytes,
    )
    code = "SAVE_IMPORT_PLANNED" if dry_run else "SAVE_IMPORTED"
    payload = ok(result, code=code, message="Save upload processed.", context=context, env=env)
    return JSONResponse(status_code=200 if dry_run else 201, content=payload)
