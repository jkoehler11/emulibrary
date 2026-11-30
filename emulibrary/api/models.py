from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class SaveImportBody(BaseModel):
    platform: str
    emulator: str
    os: str | None = None
    rom_key: str | None = None
    filename: str | None = None
    kind: Literal["auto", "save", "memory_card"] = "auto"
    conflict: Literal["backup", "fail", "overwrite"] = "backup"
    dry_run: bool = False
    location_id: str | None = None
    source_path: str | None = None
    content_base64: str | None = None
    create_dirs: bool = False
    force: bool = False
    rom_dir: str | None = None


class ConfigApplyBody(BaseModel):
    dry_run: bool = True
    backup: bool = True
    create_dirs: bool = True
    force: bool = False


class ConfigNoteBody(BaseModel):
    note: str | None = None


class InstallBody(BaseModel):
    emulator: str
    method: str | None = None
    scope: Literal["user", "system"] | None = None
    dry_run: bool = False
    allow_sudo: bool | None = None


class SubmissionBody(BaseModel):
    payload: dict[str, Any] = Field(description="Named configuration submission")
