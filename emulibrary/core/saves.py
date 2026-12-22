from __future__ import annotations

import base64
import fnmatch
import json
import os
import re
import struct
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from emulibrary.core.catalog import Catalog, EmulatorSpec, LocationSpec, android_row_state, linux_row_on_mac
from emulibrary.core.detect import Environment
from emulibrary.core.errors import EmuError
from emulibrary.core.util import (
    atomic_write_bytes,
    backup_path,
    dir_size,
    is_relative_to,
    safe_component,
    safe_join,
    sha256_bytes,
    sha256_file,
    utc_now,
    walk_limited,
)

SAVE_KINDS = {"save", "memory_card"}
DEFAULT_KINDS = SAVE_KINDS
MAX_SAVE_BYTES = 64 * 1024 * 1024

SUFFIX_FORMATS = {
    ".srm": "sram",
    ".sav": "sram",
    ".dsv": "desmume-sav",
    ".mcd": "psx-memcard",
    ".mcr": "psx-memcard",
    ".vmu": "vmu",
    ".vmi": "vmu-index",
    ".eep": "n64-save",
    ".sra": "n64-save",
    ".fla": "n64-save",
    ".mpk": "n64-mempak",
    ".raw": "gcmemcard",
    ".gci": "gci",
    ".ps2": "ps2-memcard",
    ".p2s": "pcsx2-state",
    ".ppst": "ppsspp-state",
    ".mln": "melonds-state",
    ".frz": "snes9x-state",
    ".nv": "mame-nvram",
}

_SAVE_EXT_RE = re.compile(
    r"(?i)\.(?:state\.auto|state[0-9]?|srm|sav|mcd|mcr|vmu|vmi|dsv|eep|sra|fla|mpk|gci|raw|ps2|p2s|ppst|mln|frz|ss[1-9]|nv)$"
)
_TITLE_ID_RE = re.compile(r"^[0-9a-fA-F]{16}$")
_PS3_TITLE_RE = re.compile(r"^[A-Z]{4}[0-9]{5}$")
_GAME_ID_IN_PATH_RE = re.compile(r"/(?:title|savedata)/([0-9a-fA-F]{16}|[A-Z]{4}[0-9]{5})(?:/|$)", re.I)


def format_for_extension(path: Path | str) -> str:
    suffix = Path(path).suffix.lower()
    if suffix in SUFFIX_FORMATS:
        return SUFFIX_FORMATS[suffix]
    if re.match(r"^\.ss[1-9]$", suffix):
        return "mgba-state"
    if suffix.startswith(".state"):
        return "savestate"
    return "unknown"


def save_stem(filename: str) -> str:
    value = filename
    for _ in range(3):
        new = _SAVE_EXT_RE.sub("", value)
        if new == value:
            break
        value = new
    return value


def looks_like_game_id(value: str) -> bool:
    return bool(_TITLE_ID_RE.match(value) or _PS3_TITLE_RE.match(value))


def encode_save_id(emulator_id: str, platform_id: str, location_id: str,
                   relative_path: str, root_index: int | None = None) -> str:
    payload = [emulator_id, platform_id, location_id, relative_path]
    if root_index is not None:
        payload.append(root_index)
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "sv1_" + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_save_id(save_id: str) -> tuple[str, str, str, str, int | None]:
    if not save_id.startswith("sv1_"):
        raise EmuError("SAVE_ID_INVALID", "save id must start with sv1_", http_status=400)
    text = save_id[4:]
    padding = "=" * (-len(text) % 4)
    try:
        raw = base64.urlsafe_b64decode(text + padding)
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise EmuError("SAVE_ID_INVALID", "save id is not valid base64 JSON", http_status=400) from exc
    if not isinstance(payload, list) or len(payload) not in {4, 5}:
        raise EmuError("SAVE_ID_INVALID", "save id payload has the wrong shape", http_status=400)
    emulator, platform, location, relative = payload[:4]
    root_index = payload[4] if len(payload) == 5 else None
    if not all(isinstance(x, str) and x for x in (emulator, platform, location, relative)):
        raise EmuError("SAVE_ID_INVALID", "save id payload has empty fields", http_status=400)
    if root_index is not None and not isinstance(root_index, int):
        raise EmuError("SAVE_ID_INVALID", "save id root index is invalid", http_status=400)
    return emulator, platform, location, relative, root_index


def _glob_match(relative: str, pattern: str) -> bool:
    rel = relative.replace(os.sep, "/").lower()
    pat = pattern.replace("\\", "/").lower()
    if "/" not in pat:
        return fnmatch.fnmatchcase(rel.rsplit("/", 1)[-1], pat)
    if fnmatch.fnmatchcase(rel, pat):
        return True
    try:
        return PurePosixPath(rel).match(pat)
    except ValueError:
        return False


def _iter_dirs(root: Path, max_depth: int, max_entries: int = 20000) -> Iterable[tuple[Path, str, int]]:
    root = Path(root)
    count = 0
    base_depth = len(root.parts)
    for dirpath, dirnames, _ in os.walk(root, followlinks=False):
        current = Path(dirpath)
        depth = len(current.parts) - base_depth
        dirnames[:] = [d for d in dirnames if not os.path.islink(current / d)]
        if depth == 0:
            continue
        if depth > max_depth:
            dirnames[:] = []
            continue
        count += 1
        if count > max_entries:
            return
        yield current, current.relative_to(root).as_posix(), depth
        if depth >= max_depth:
            dirnames[:] = []


def _iso_mtime(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except OSError:
        return utc_now()


def _location_app_id(emulator: EmulatorSpec, location: LocationSpec) -> str | None:
    for variant in location.variants:
        if variant.startswith("flatpak:"):
            return variant.split(":", 1)[1]
    return emulator.flatpak_app_id


def _android_state(location: LocationSpec, env: Environment) -> str:
    return android_row_state(location.android_api, location.android_access, env.os, env.path_ctx.env)


def _location_status(emulator_id: str, location: LocationSpec, path: Path | None,
                     exists: bool, writable: bool, reason: str | None = None,
                     missing_vars: list[str] | None = None) -> dict[str, Any]:
    return {
        "emulator": emulator_id,
        "id": location.id,
        "kind": location.kind,
        "format": location.format,
        "scope": location.scope,
        "variants": list(location.variants),
        "mode": location.mode,
        "path": str(path) if path else None,
        "exists": exists,
        "writable": writable,
        "configured": location.configured,
        "confidence": location.confidence,
        "note": location.note,
        "reason": reason,
        "missing_vars": missing_vars or [],
    }


def _make_artifact(emulator: EmulatorSpec, platform_id: str, location: LocationSpec,
                   path: Path, relative: str, *, root_index: int | None,
                   checksum: bool, max_checksum_bytes: int) -> dict[str, Any]:
    is_dir = path.is_dir()
    if is_dir:
        size, file_count = dir_size(path)
        mtime = _iso_mtime(path)
    else:
        try:
            stat = path.stat()
            size = stat.st_size
            mtime = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        except OSError:
            size = 0
            mtime = utc_now()
        file_count = 1
    filename = path.name
    if location.rom_key == "none":
        rom_key = None
    elif location.rom_key == "dirname":
        rom_key = path.parent.name if not is_dir else path.name
    else:
        rom_key = save_stem(filename) if not is_dir else path.name
    game_id = None
    if location.game_id_regex:
        haystack = "/" + relative + ("/" if is_dir else "")
        match = re.search(location.game_id_regex, haystack, re.I)
        if match:
            game_id = match.group(1).upper()
    if game_id is None:
        match = _GAME_ID_IN_PATH_RE.search("/" + relative + ("/" if is_dir else ""))
        if match:
            game_id = match.group(1).upper()
    if game_id is None and is_dir and looks_like_game_id(filename):
        game_id = filename.upper()
    title_id = game_id if game_id and _TITLE_ID_RE.match(game_id) else None
    fmt = location.format
    if fmt in {"auto", "mixed", ""}:
        fmt = format_for_extension(path)
    digest = None
    if checksum and not is_dir and size <= max_checksum_bytes:
        try:
            digest = sha256_file(path)
        except OSError:
            digest = None
    # A save folder shared by many platforms cannot say which platform a file
    # belongs to (RetroArch keeps every system's .srm in one directory), so those
    # artifacts are only ever matched by name. A folder an emulator keeps for one
    # or two systems can be offered to an operator to bind explicitly.
    scope_platforms = set(location.platforms or emulator.platforms or [platform_id])
    return {
        "id": encode_save_id(emulator.id, platform_id, location.id, relative, root_index),
        "platform_scope": "shared" if len(scope_platforms) > 2 else "specific",
        "emulator": emulator.id,
        "emulator_name": emulator.name,
        "platform": platform_id,
        "variant": location.variants[0] if location.variants else "any",
        "variants": list(location.variants),
        "location_id": location.id,
        "kind": location.kind,
        "format": fmt,
        "scope": location.scope,
        "path": str(path),
        "relative_path": relative,
        "filename": filename,
        "rom_key": rom_key,
        "game_id": game_id,
        "title_id": title_id,
        "is_dir": is_dir,
        "file_count": file_count,
        "size_bytes": size,
        "mtime": mtime,
        "writable": os.access(path, os.W_OK),
        "sha256": digest,
        "duplicate_of": None,
        "orphan": None,
        "confidence": location.confidence,
        "note": location.note,
    }


def _switch_title_map(env: Environment, template: str, app_id: str | None) -> dict[str, str]:
    """Read Ryujinx's imkvdb.arc: save-data id -> title id.

    Ryujinx does not name its save directories after the title.  It uses a
    small save-data id (``0000000000000001``) and keeps the title mapping in a
    binary index of ``IMEN`` records: title id at +0x0C, save id at +0x4C, both
    little-endian u64.  Without this map every Switch save looks like a folder
    called ``0`` and belongs to no game.
    """
    path, _missing = env.path_ctx.expand(template, app_id=app_id)
    if not path or not path.is_file():
        return {}
    try:
        data = path.read_bytes()
    except OSError:
        return {}
    mapping: dict[str, str] = {}
    for marker in re.finditer(b"IMEN", data):
        offset = marker.start()
        if offset + 0x54 > len(data):
            break
        title_id = struct.unpack_from("<Q", data, offset + 0x0C)[0]
        save_id = struct.unpack_from("<Q", data, offset + 0x4C)[0]
        if title_id:
            mapping[f"{save_id:016X}"] = f"{title_id:016X}"
    return mapping


def _apply_game_ids(emulator: EmulatorSpec, location: LocationSpec,
                    artifacts: list[dict[str, Any]], env: Environment) -> None:
    """Name Switch saves by the game's title id instead of Ryujinx's save id."""
    if not location.game_ids:
        return
    mapping = _switch_title_map(env, location.game_ids, _location_app_id(emulator, location))
    if not mapping:
        return
    for item in artifacts:
        head = str(item.get("relative_path") or "").split("/", 1)[0].upper()
        title_id = mapping.get(head)
        if not title_id:
            continue
        item["game_id"] = title_id
        item["title_id"] = title_id
        item["rom_key"] = title_id
        # The directory is called "0"; the title id is the useful name in a
        # bind-your-saves list.
        item["filename"] = title_id


def _scan_location(catalog: Catalog, emulator: EmulatorSpec, platform_id: str,
                   location: LocationSpec, env: Environment, *, checksum: bool,
                   max_checksum_bytes: int, max_entries: int = 5000) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    ctx = env.path_ctx
    app_id = _location_app_id(emulator, location)
    artifacts: list[dict[str, Any]] = []

    if location.mode == "rom_adjacent":
        if not ctx.rom_dirs:
            return artifacts, _location_status(
                emulator.id, location, None, False, False,
                reason="ROM dirs are not configured; set EMULIB_ROM_DIRS or the config file's rom_dirs",
            )
        scanned_any = False
        for root_index, rom_dir in enumerate(ctx.rom_dirs):
            if not rom_dir.is_dir():
                continue
            scanned_any = True
            for candidate in walk_limited(rom_dir, max_depth=max(location.depth, 2), max_entries=max_entries):
                rel = candidate.relative_to(rom_dir).as_posix()
                if any(_glob_match(rel, glob) for glob in location.globs):
                    artifacts.append(_make_artifact(
                        emulator, platform_id, location, candidate, rel,
                        root_index=root_index, checksum=checksum,
                        max_checksum_bytes=max_checksum_bytes,
                    ))
        status = _location_status(emulator.id, location, None, scanned_any, any(os.access(d, os.W_OK) for d in ctx.rom_dirs))
        status["rom_dirs"] = [str(d) for d in ctx.rom_dirs]
        status["artifact_count"] = len(artifacts)
        return artifacts, status

    path, missing = ctx.expand(location.path_template, app_id=app_id)
    if path is None:
        return artifacts, _location_status(
            emulator.id, location, None, False, False,
            reason="unresolved path variables: " + ", ".join(missing),
            missing_vars=missing,
        )
    if _android_state(location, env) == "app_private":
        # Not "missing": the folder is there, but Android 11+ lets only its
        # owner read another app's Android/data.
        status = _location_status(
            emulator.id, location, path, False, False,
            reason="ANDROID_APP_PRIVATE: Android 11 and later keep another app's Android/data folder "
                   "private, even with All files access",
        )
        status["android_access"] = location.android_access
        return artifacts, status
    exists = path.is_dir()
    if not exists:
        return artifacts, _location_status(emulator.id, location, path, False, False, reason="directory does not exist")

    if location.mode == "file":
        for candidate in walk_limited(path, max_depth=location.depth, max_entries=max_entries):
            rel = candidate.relative_to(path).as_posix()
            if any(_glob_match(rel, glob) for glob in location.globs):
                artifacts.append(_make_artifact(
                    emulator, platform_id, location, candidate, rel,
                    root_index=None, checksum=checksum,
                    max_checksum_bytes=max_checksum_bytes,
                ))
    elif location.mode == "dir":
        patterns = list(location.globs) or ([location.dir_glob] if location.dir_glob else [])
        for candidate, rel, _depth in _iter_dirs(path, max_depth=location.depth, max_entries=max_entries):
            if any(_glob_match(rel, glob) for glob in patterns):
                artifacts.append(_make_artifact(
                    emulator, platform_id, location, candidate, rel,
                    root_index=None, checksum=checksum,
                    max_checksum_bytes=max_checksum_bytes,
                ))
    _apply_game_ids(emulator, location, artifacts, env)
    status = _location_status(emulator.id, location, path, True, os.access(path, os.W_OK))
    status["artifact_count"] = len(artifacts)
    return artifacts, status


def _rom_index(rom_dirs: list[Path], platform: Any, max_entries: int = 20000) -> dict[str, str]:
    index: dict[str, str] = {}
    exts = set(platform.rom_extensions if platform else [])
    for root in rom_dirs:
        if not root.is_dir():
            continue
        for candidate in walk_limited(root, max_depth=2, max_entries=max_entries):
            if exts and candidate.suffix.lower() not in exts:
                continue
            index.setdefault(candidate.stem, str(candidate))
    return index


# A RetroArch install can be told to keep saves anywhere; the app reads that from
# retroarch.cfg and passes it here, because a catalogue row can only describe the
# default.  The globs are RetroArch's own save extensions.
CONFIGURED_SAVE_GLOBS = ("*.srm", "*.sav", "*.eep", "*.sra", "*.fla", "*.dsv", "*.rtc")


def _configured_location(root: str, kind: str = "save") -> LocationSpec:
    """A location that exists only because the emulator's config says so."""
    return LocationSpec(
        id=f"configured-{kind}-{abs(hash(root)) % 100000}",
        kind=kind,
        format="auto",
        scope="game",
        mode="file",
        path_template=root,
        globs=CONFIGURED_SAVE_GLOBS if kind == "save" else ("*.state", "*.state[0-9]", "*.state.auto"),
        depth=3,
        variants=(),
        platforms=(),
        rom_key="basename",
        confidence="documented",
        note="Folder taken from the emulator's own configuration file.",
        configured=True,
    )


def _ini_last_value(text: str, section: str, key: str) -> str:
    """The last value of one INI key in one section (PCSX2's parser keeps it)."""
    current = ""
    value = ""
    wanted_section = section.casefold()
    wanted_key = key.casefold()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith((";", "#")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            continue
        if current.casefold() != wanted_section or "=" not in line:
            continue
        name, _, found = line.partition("=")
        if name.strip().casefold() == wanted_key:
            value = found.strip().strip('"')
    return value


def _pcsx2_config_path(emulator: EmulatorSpec, env: Environment) -> str:
    """The PCSX2.ini this machine's PCSX2 actually loads, or ""."""
    target = emulator.config_targets.get("pcsx2-ini")
    if target is None:
        return ""
    candidates: list[str] = []
    try:
        from emulibrary.core.configrender import resolve_target

        resolved = resolve_target(target, emulator, env) or {}
        if resolved.get("path"):
            candidates.append(str(resolved["path"]))
    except Exception:  # noqa: BLE001 - fall back to the raw templates
        pass
    for template in target.paths.values():
        try:
            path, _missing = env.path_ctx.expand(template, app_id=emulator.flatpak_app_id)
        except Exception:  # noqa: BLE001 - a foreign OS template does not expand
            continue
        if path is not None and str(path) not in candidates:
            candidates.append(str(path))
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return candidates[0] if candidates else ""


def _pcsx2_memcard_dir(emulator: EmulatorSpec, env: Environment) -> str:
    """The folder PCSX2's own PCSX2.ini says it keeps memory cards in.

    PCSX2 keeps `Folders/MemoryCards` outranked by nothing: EmuDeck and custom
    setups move it to `<Emulation>/saves/pcsx2/saves`, a sibling of the folder
    the catalogue's EmuDeck row names (`memcards/`).  Reading the config is the
    only way to know which one PCSX2 will actually open.  Relative values are
    resolved against PCSX2's data root, the parent of the `inis/` folder.
    """
    cfg = _pcsx2_config_path(emulator, env)
    if not cfg:
        return ""
    try:
        with open(cfg, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except OSError:
        return ""
    value = _ini_last_value(text, "Folders", "MemoryCards")
    if not value:
        return ""
    value = os.path.expandvars(os.path.expanduser(value))
    if not os.path.isabs(value):
        value = os.path.join(os.path.dirname(os.path.dirname(cfg)), value)
    return os.path.normpath(value)


def _configured_locations(emulator: EmulatorSpec,
                          env: Environment) -> list[LocationSpec]:
    """Emulator-specific folders its own config names, ahead of the catalogue."""
    if emulator.id != "pcsx2":
        return []
    folder = _pcsx2_memcard_dir(emulator, env)
    if not folder:
        return []
    return [
        LocationSpec(
            id="pcsx2-memcards-configured",
            kind="memory_card",
            format="ps2-memcard",
            scope="card",
            mode="file",
            path_template=folder,
            globs=("*.ps2", "*.mcd"),
            depth=1,
            variants=(),
            platforms=(),
            rom_key="basename",
            confidence="documented",
            note="Folder taken from PCSX2's own configuration file (Folders/MemoryCards).",
            configured=True,
        )
    ]


def scan_saves(catalog: Catalog, platform_id: str, emulator_id: str, env: Environment,
               *, kinds: set[str] | None = None, checksum: bool = False,
               include_missing: bool = False, include_locations: bool = False,
               max_checksum_bytes: int = 64 * 1024 * 1024,
               max_entries: int = 5000,
               extra_dirs: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    platform = catalog.platforms.get(platform_id)
    if not platform:
        raise EmuError("PLATFORM_NOT_FOUND", f"unknown platform {platform_id}", http_status=404)
    emulator = catalog.emulators.get(emulator_id)
    if not emulator:
        raise EmuError("EMULATOR_NOT_FOUND", f"unknown emulator {emulator_id}", http_status=404)
    if platform_id not in emulator.platforms:
        raise EmuError(
            "EMULATOR_PLATFORM_MISMATCH",
            f"{emulator.name} does not emulate {platform.name}",
            http_status=400,
            details={"emulator_platforms": emulator.platforms},
        )
    kinds = set(kinds or DEFAULT_KINDS)
    artifacts: list[dict[str, Any]] = []
    locations: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    scanned = (
        _configured_locations(emulator, env)
        + list(emulator.locations)
        + [_configured_location(str(root), kind) for root in extra_dirs for kind in ("save",)]
    )
    for location in scanned:
        if location.kind not in kinds:
            continue
        if location.platforms and platform_id not in location.platforms:
            continue
        if _android_state(location, env) == "other_version":
            continue
        if linux_row_on_mac(location.path_template, [item.path_template for item in emulator.locations], env.os):
            continue
        found, status = _scan_location(
            catalog, emulator, platform_id, location, env,
            checksum=checksum, max_checksum_bytes=max_checksum_bytes,
            max_entries=max_entries,
        )
        locations.append(status)
        for item in found:
            if item["path"] in seen_paths:
                continue
            seen_paths.add(item["path"])
            artifacts.append(item)

    rom_index: dict[str, str] | None = None
    if env.path_ctx.rom_dirs:
        rom_index = _rom_index(env.path_ctx.rom_dirs, platform)
    for item in artifacts:
        if item.get("sha256"):
            pass
        if item.get("rom_key") and rom_index is not None:
            item["orphan"] = item["rom_key"] not in rom_index
            item["matching_rom"] = rom_index.get(item["rom_key"])
    if checksum:
        by_hash: dict[str, str] = {}
        for item in artifacts:
            digest = item.get("sha256")
            if not digest:
                continue
            if digest in by_hash:
                item["duplicate_of"] = by_hash[digest]
            else:
                by_hash[digest] = item["id"]

    artifacts.sort(key=lambda x: ((x.get("rom_key") or "").lower(), x.get("path", "")))
    out: dict[str, Any] = {
        "platform": platform_id,
        "platform_name": platform.name,
        "emulator": emulator.id,
        "emulator_name": emulator.name,
        "count": len(artifacts),
        "saves": artifacts,
        "kinds": sorted(kinds),
        "checksum": checksum,
        "generated_at": utc_now(),
    }
    if include_locations:
        out["locations"] = locations
    else:
        out["location_summary"] = {
            "total": len(locations),
            "existing": sum(1 for loc in locations if loc["exists"]),
            "writable": sum(1 for loc in locations if loc["writable"]),
        }
    return out


def list_saves_for_platform(catalog: Catalog, platform_id: str, env: Environment,
                            *, emulator_id: str | None = None, kinds: set[str] | None = None,
                            checksum: bool = False, include_missing: bool = False,
                            include_locations: bool = False,
                            extra_dirs: dict[str, list[str]] | None = None) -> dict[str, Any]:
    platform = catalog.platforms.get(platform_id)
    if not platform:
        raise EmuError("PLATFORM_NOT_FOUND", f"unknown platform {platform_id}", http_status=404)
    if emulator_id:
        emulators = [catalog.emulators.get(emulator_id)]
        if not emulators[0]:
            raise EmuError("EMULATOR_NOT_FOUND", f"unknown emulator {emulator_id}", http_status=404)
    else:
        emulators = catalog.emulators_for_platform(platform_id)
    results = []
    all_saves: list[dict[str, Any]] = []
    for emulator in emulators:
        assert emulator is not None
        result = scan_saves(
            catalog, platform_id, emulator.id, env, kinds=kinds, checksum=checksum,
            include_missing=include_missing, include_locations=include_locations,
            extra_dirs=tuple((extra_dirs or {}).get(emulator.id, ())),
        )
        results.append({
            "emulator": emulator.id,
            "emulator_name": emulator.name,
            "count": result["count"],
            "saves": result["saves"],
            "location_summary": result.get("location_summary"),
            "locations": result.get("locations"),
        })
        all_saves.extend(result["saves"])
    all_saves.sort(key=lambda x: ((x.get("rom_key") or "").lower(), x.get("path", "")))
    return {
        "platform": platform_id,
        "platform_name": platform.name,
        "emulator": emulator_id,
        "count": len(all_saves),
        "saves": all_saves,
        "by_emulator": results,
        "kinds": sorted(kinds or DEFAULT_KINDS),
        "checksum": checksum,
        "generated_at": utc_now(),
    }


def get_save(catalog: Catalog, save_id: str, env: Environment, *, checksum: bool = False) -> dict[str, Any]:
    emulator_id, platform_id, location_id, relative, root_index = decode_save_id(save_id)
    emulator = catalog.emulators.get(emulator_id)
    if not emulator:
        raise EmuError("EMULATOR_NOT_FOUND", f"unknown emulator {emulator_id}", http_status=404)
    locations = list(emulator.locations) + _configured_locations(emulator, env)
    location = next((loc for loc in locations if loc.id == location_id), None)
    if not location:
        raise EmuError("LOCATION_NOT_FOUND", f"unknown save location {location_id}", http_status=404)
    if platform_id not in emulator.platforms:
        raise EmuError("PLATFORM_NOT_FOUND", f"{emulator.name} does not emulate {platform_id}", http_status=404)
    found, _status = _scan_location(
        catalog, emulator, platform_id, location, env,
        checksum=checksum, max_checksum_bytes=64 * 1024 * 1024,
    )
    for item in found:
        if item["relative_path"] == relative:
            if root_index is not None and location.mode == "rom_adjacent":
                # Re-scan only the requested root to avoid an ambiguous relative path.
                if root_index >= len(env.path_ctx.rom_dirs):
                    break
                root = env.path_ctx.rom_dirs[root_index]
                if not is_relative_to(Path(item["path"]), root):
                    continue
            item["location"] = {
                "id": location.id,
                "path": str(env.path_ctx.expand(location.path_template, app_id=_location_app_id(emulator, location))[0] or ""),
                "variants": list(location.variants),
            }
            return item
    raise EmuError("SAVE_NOT_FOUND", "save is no longer present at its recorded location", http_status=404)


def allowed_extensions(location: LocationSpec) -> list[str]:
    out: set[str] = set()
    for glob in location.globs:
        match = re.search(r"(\.[A-Za-z0-9]+)$", glob)
        if match and "*" not in match.group(1) and "[" not in match.group(1):
            out.add(match.group(1).lower())
    return sorted(out)


def _target_subdir(location: LocationSpec) -> Path:
    """Infer the fixed directory prefix from a location glob (e.g. memcards/*.mcd)."""
    candidates = [g for g in location.globs if "**" not in g and "[" not in g and "?" not in g]
    if not candidates:
        return Path()
    glob = candidates[0].replace("\\", "/")
    if "/" not in glob:
        return Path()
    prefix = glob.rsplit("/", 1)[0]
    if "*" in prefix:
        return Path()
    return Path(prefix)


def _target_candidates(catalog: Catalog, emulator: EmulatorSpec, platform_id: str,
                       env: Environment, kind: str, location_id: str | None) -> list[tuple[LocationSpec, Path, Path]]:
    candidates: list[tuple[LocationSpec, Path, Path]] = []
    for location in list(emulator.locations) + _configured_locations(emulator, env):
        if location.kind != kind:
            continue
        if location.mode != "file":
            continue
        if location.platforms and platform_id not in location.platforms:
            continue
        if location_id and location.id != location_id:
            continue
        if location.mode == "rom_adjacent":
            continue
        if _android_state(location, env) != "applies":
            continue  # another Android version's folder, or one this app may not write
        base, missing = env.path_ctx.expand(location.path_template, app_id=_location_app_id(emulator, location))
        if base is None:
            continue
        target = base / _target_subdir(location)
        candidates.append((location, base, target))

    def variant_rank(loc: LocationSpec) -> int:
        if loc.configured:
            return -1
        variant = loc.variants[0] if loc.variants else ""
        if variant.startswith("flatpak:"):
            return 0
        if variant == "native":
            return 1
        if variant == "emudeck":
            return 2
        return 3

    candidates.sort(key=lambda pair: (variant_rank(pair[0]), str(pair[2])))
    return candidates


def _sanitize_rom_key(value: str | None) -> str | None:
    if not value:
        return None
    return safe_component(value, fallback="save")


MEMORY_CARD_EXTS = {".mcd", ".mcr", ".vmu", ".vmi", ".ps2", ".raw", ".gci", ".mpk"}


def resolve_import_kind(kind: str, filename: str | None) -> str:
    if kind != "auto":
        return kind
    suffix = Path(filename or "").suffix.lower()
    return "memory_card" if suffix in MEMORY_CARD_EXTS else "save"


def import_save(catalog: Catalog, platform_id: str, emulator_id: str, env: Environment,
                data: bytes, *, filename: str | None = None, rom_key: str | None = None,
                kind: str = "auto", conflict: str = "backup", dry_run: bool = False,
                location_id: str | None = None, create_dirs: bool = False,
                force: bool = False, rom_dir: str | None = None,
                max_bytes: int = MAX_SAVE_BYTES) -> dict[str, Any]:
    platform = catalog.platforms.get(platform_id)
    if not platform:
        raise EmuError("PLATFORM_NOT_FOUND", f"unknown platform {platform_id}", http_status=404)
    emulator = catalog.emulators.get(emulator_id)
    if not emulator:
        raise EmuError("EMULATOR_NOT_FOUND", f"unknown emulator {emulator_id}", http_status=404)
    if platform_id not in emulator.platforms:
        raise EmuError("EMULATOR_PLATFORM_MISMATCH", f"{emulator.name} does not emulate {platform.name}", http_status=400)
    if kind == "auto":
        kind = resolve_import_kind(kind, filename)
    if kind not in {"save", "memory_card"}:
        raise EmuError("SAVE_KIND_UNSUPPORTED", f"importing kind '{kind}' is not supported", http_status=400)
    if len(data) > max_bytes:
        raise EmuError("SAVE_TOO_LARGE", f"save is larger than the {max_bytes} byte limit", http_status=413)
    if not data:
        raise EmuError("SAVE_EMPTY", "save payload is empty", http_status=400)
    if conflict not in {"backup", "fail", "overwrite"}:
        raise EmuError("SAVE_CONFLICT_POLICY", "conflict must be backup, fail, or overwrite", http_status=400)

    safe_rom_key = _sanitize_rom_key(rom_key)
    candidates = _target_candidates(catalog, emulator, platform_id, env, kind, location_id)
    rom_location = None
    for candidate in emulator.locations:
        if candidate.kind != kind or candidate.mode != "rom_adjacent":
            continue
        if location_id and candidate.id != location_id:
            continue
        if candidate.platforms and platform_id not in candidate.platforms:
            continue
        rom_location = candidate
        break

    file_dir_exists = any(target.is_dir() for _location, _base, target in candidates)
    use_rom_adjacent = bool(rom_location and (rom_dir or not file_dir_exists))
    rom_target_dir = None
    if use_rom_adjacent and rom_location:
        if rom_dir:
            root = Path(rom_dir).expanduser().resolve(strict=False)
            if env.path_ctx.rom_dirs and not any(is_relative_to(root, configured) for configured in env.path_ctx.rom_dirs):
                raise EmuError(
                    "ROM_DIR_NOT_ALLOWED", "rom_dir is not inside a configured ROM directory",
                    http_status=403,
                    remediation="Set EMULIB_ROM_DIRS to include this library root.",
                )
        elif len(env.path_ctx.rom_dirs) == 1:
            root = env.path_ctx.rom_dirs[0]
        else:
            raise EmuError(
                "ROM_DIR_REQUIRED",
                "this emulator writes saves next to the ROM; pass rom_dir to choose a library root",
                http_status=400,
                remediation="Configure EMULIB_ROM_DIRS or pass rom_dir explicitly.",
            )
        if not root.is_dir():
            raise EmuError("ROM_DIR_MISSING", f"ROM directory does not exist: {root}", http_status=409)
        rom_target_dir = root
        location = rom_location
        target_dir = rom_target_dir
    elif candidates:
        preferred = None
        for candidate, base, target in candidates:
            if target.is_dir() and os.access(target, os.W_OK):
                preferred = (candidate, target)
                break
        if preferred is None:
            fallback = candidates[0]
            preferred = (fallback[0], fallback[2])
            if not create_dirs:
                raise EmuError(
                    "SAVE_DIRECTORY_MISSING", f"save directory does not exist: {preferred[1]}",
                    http_status=409,
                    remediation="Launch the emulator once to create its directories, or pass create_dirs=true.",
                )
            if not dry_run:
                preferred[1].mkdir(parents=True, exist_ok=True)
        location, target_dir = preferred
    elif rom_location:
        raise EmuError(
            "ROM_DIR_REQUIRED",
            "this emulator writes saves next to the ROM; pass rom_dir to choose a library root",
            http_status=400,
            remediation="Configure EMULIB_ROM_DIRS or pass rom_dir explicitly.",
        )
    else:
        raise EmuError(
            "SAVE_TARGET_MISSING", "no writable file-based save location is registered for this emulator and platform",
            http_status=409,
            remediation="Install the emulator and launch it once, or pass location_id after checking GET /v1/saves.",
        )
    extensions = allowed_extensions(location)
    if filename:
        target_name = safe_component(filename, fallback="save")
        extension = Path(target_name).suffix.lower()
    elif safe_rom_key:
        extension = extensions[0] if extensions else ".srm"
        target_name = safe_component(f"{safe_rom_key}{extension}", fallback="save")
    else:
        raise EmuError(
            "SAVE_NAME_REQUIRED", "pass filename or rom_key so the save can be named",
            http_status=400,
        )
    if extensions and Path(target_name).suffix.lower() not in extensions and not force:
        raise EmuError(
            "SAVE_FORMAT_MISMATCH",
            f"{target_name} does not match this location's formats: {', '.join(extensions)}",
            http_status=400,
            remediation="Pass force=true only if you know the emulator accepts this extension.",
            details={"expected_extensions": extensions},
        )
    if Path(target_name).suffix.lower() in {".state", ".p2s", ".ppst"}:
        raise EmuError("SAVE_KIND_UNSUPPORTED", "save-state import is not supported; import battery saves or memory cards", http_status=400)
    try:
        target = safe_join(target_dir, target_name)
    except ValueError as exc:
        raise EmuError("SAVE_PATH_INVALID", str(exc), http_status=400) from exc
    if not is_relative_to(target, target_dir):
        raise EmuError("SAVE_PATH_INVALID", "target escaped its save directory", http_status=400)

    exists = target.exists()
    if exists and conflict == "fail":
        raise EmuError("SAVE_EXISTS", f"a save already exists at {target}", http_status=409,
                       remediation="Use conflict=backup or conflict=overwrite.")
    backup = None
    if exists and conflict == "backup" and not dry_run:
        backup = backup_path(target, env.path_ctx.state_home / "emulibrary" / "backups", reason="save import")
    digest = sha256_bytes(data)
    result = {
        "dry_run": dry_run,
        "platform": platform_id,
        "emulator": emulator.id,
        "kind": kind,
        "target": {
            "path": str(target),
            "directory": str(target_dir),
            "filename": target_name,
            "location_id": location.id,
            "variants": list(location.variants),
        },
        "conflict": conflict,
        "existing": exists,
        "bytes": len(data),
        "sha256": digest,
        "backup": backup,
        "backup_required": bool(exists and conflict == "backup" and dry_run),
        "rom_key": safe_rom_key,
        "format": location.format if location.format not in {"auto", "mixed", ""} else format_for_extension(target_name),
        "created_at": utc_now(),
    }
    if dry_run:
        return result
    atomic_write_bytes(target, data)
    if exists:
        result["replaced"] = True
    return result
