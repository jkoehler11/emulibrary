from __future__ import annotations

import os
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePath, PurePosixPath
from typing import Any

from emulibrary.core.catalog import BiosFileSpec, BiosGroupSpec, Catalog, EmulatorSpec, android_row_state, linux_row_on_mac
from emulibrary.core.detect import Environment
from emulibrary.core.errors import EmuError
from emulibrary.core.util import md5_file, sha1_file, utc_now

MAX_HASH_BYTES = 64 * 1024 * 1024


@dataclass
class BiosDirIndex:
    path: Path
    source: str
    emulator_id: str | None
    variant: str | None
    subdir: str | None
    exists: bool
    files: dict[str, list[tuple[Path, str]]] = field(default_factory=dict)
    dirs: dict[str, list[tuple[Path, str]]] = field(default_factory=dict)
    archives: list[Path] = field(default_factory=list)
    zip_members: dict[str, list[tuple[Path, str]]] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "exists": self.exists,
            "source": self.source,
            "emulator": self.emulator_id,
            "variant": self.variant,
            "subdir": self.subdir,
            "file_count": sum(len(v) for v in self.files.values()),
            "archive_count": len(self.archives),
            "error": self.error,
        }


# A BIOS tree can hold tens of thousands of files (and thousands of zip
# archives).  Walking it takes hundreds of milliseconds, and the scanner asks
# for one platform at a time: opening the home page resolves every platform, so
# the same tree was walked dozens of times per page load.  Cache the directory
# index, validated by a cheap stamp of the indexed directories (their mtimes
# change when files are added or removed) and of the archives it parsed.
_INDEX_CACHE: dict[str, tuple[tuple[Any, ...], BiosDirIndex]] = {}
_INDEX_CACHE_LOCK = threading.Lock()
_INDEX_CACHE_MAX = 128


def _dir_stamp(path: Path) -> tuple[tuple[str, int], ...]:
    """Directory-mtime stamp of the tree an index covers (depth <= 4)."""
    entries: list[tuple[str, int]] = []

    def visit(directory: Path, relative: str, depth: int) -> None:
        try:
            entries.append((relative, directory.stat().st_mtime_ns))
        except OSError:
            return
        if depth >= 4:
            return
        try:
            with os.scandir(directory) as children:
                for entry in children:
                    try:
                        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                            continue
                        visit(Path(entry.path), f"{relative}/{entry.name}", depth + 1)
                    except OSError:
                        continue
        except OSError:
            return

    visit(path, "", 0)
    return tuple(entries)


def _archive_stamp(idx: BiosDirIndex) -> tuple[tuple[str, int, int | None], ...]:
    archives: list[tuple[str, int, int | None]] = []
    for archive in idx.archives:
        try:
            stat = archive.stat()
            archives.append((str(archive), stat.st_size, stat.st_mtime_ns))
        except OSError:
            archives.append((str(archive), -1, None))
    return tuple(archives)


def _index_stamp(path: Path, idx: BiosDirIndex) -> tuple[Any, ...]:
    return (_dir_stamp(path), _archive_stamp(idx))


def _index_dir(path: Path, source: str, emulator_id: str | None = None,
               variant: str | None = None, subdir: str | None = None) -> BiosDirIndex:
    if not path.is_dir():
        return BiosDirIndex(path=path, source=source, emulator_id=emulator_id,
                            variant=variant, subdir=subdir, exists=False)
    key = str(path)
    with _INDEX_CACHE_LOCK:
        cached = _INDEX_CACHE.get(key)
    if cached is not None:
        stamp, idx = cached
        if stamp == _index_stamp(path, idx):
            # Same directory listing, possibly a different role in this scan.
            return BiosDirIndex(
                path=idx.path, source=source, emulator_id=emulator_id,
                variant=variant, subdir=subdir, exists=idx.exists,
                files=idx.files, dirs=idx.dirs, archives=idx.archives,
                zip_members=idx.zip_members, error=idx.error,
            )
    before = _dir_stamp(path)
    idx = _build_index_dir(path, source, emulator_id, variant, subdir)
    # Store the stamp taken before the walk: a change that landed during it
    # makes the next validation miss, so the index cannot stick stale.
    stamp = (before, _archive_stamp(idx))
    with _INDEX_CACHE_LOCK:
        if len(_INDEX_CACHE) >= _INDEX_CACHE_MAX and key not in _INDEX_CACHE:
            _INDEX_CACHE.pop(next(iter(_INDEX_CACHE)), None)
        _INDEX_CACHE[key] = (stamp, idx)
    return idx


def clear_index_cache() -> None:
    """Drop cached BIOS directory indexes (tests, or after a mass file change)."""
    with _INDEX_CACHE_LOCK:
        _INDEX_CACHE.clear()


def _build_index_dir(path: Path, source: str, emulator_id: str | None = None,
                     variant: str | None = None, subdir: str | None = None) -> BiosDirIndex:
    idx = BiosDirIndex(path=path, source=source, emulator_id=emulator_id,
                       variant=variant, subdir=subdir, exists=path.is_dir())
    if not idx.exists:
        return idx
    try:
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            current = Path(dirpath)
            dirnames[:] = [d for d in dirnames if not os.path.islink(current / d)]
            depth = len(current.parts) - len(path.parts)
            if depth >= 4:
                dirnames[:] = []
            for dirname in dirnames:
                target = current / dirname
                rel = target.relative_to(path).as_posix()
                idx.dirs.setdefault(dirname.lower(), []).append((target, rel))
            for filename in filenames:
                target = current / filename
                if target.is_symlink() and not target.exists():
                    continue
                rel = target.relative_to(path).as_posix()
                idx.files.setdefault(filename.lower(), []).append((target, rel))
                if filename.lower().endswith(".zip") and len(idx.archives) < 50:
                    idx.archives.append(target)
                    try:
                        with zipfile.ZipFile(target) as archive:
                            for member in archive.namelist()[:5000]:
                                if member.endswith("/"):
                                    continue
                                idx.zip_members.setdefault(PurePosixPath(member).name.lower(), []).append((target, member))
                    except (OSError, zipfile.BadZipFile) as exc:
                        idx.error = f"{target}: {exc}"
    except OSError as exc:
        idx.error = str(exc)
    return idx


def firmware_dir(emu: EmulatorSpec, platform_id: str, env: Environment) -> Path | None:
    """The folder of the build that has been started here, else of the first."""
    first = None
    if env.os.family == "android":
        return None
    paths = [item.path_template for item in emu.firmware_dirs]
    for spec in emu.firmware_dirs:
        if platform_id not in spec.platforms or linux_row_on_mac(spec.path_template, paths, env.os):
            continue
        path, _missing = env.path_ctx.expand(spec.path_template, app_id=emu.flatpak_app_id)
        home, _missing = env.path_ctx.expand(spec.home_template, app_id=emu.flatpak_app_id)
        if path is None:
            continue
        if home is not None and home.is_dir():
            return path
        first = first or path
    return first


def _sets_in(spec: BiosFileSpec, index: BiosDirIndex) -> list[dict[str, Any]]:
    """Firmware that is many files: each folder and archive holding some of them.

    An installed one may keep each file as a folder of its name."""
    import fnmatch

    pattern = (spec.pattern or "*").lower()
    folders: dict[Path, int] = {}
    archives: dict[Path, int] = {}
    for entries in (index.files, index.dirs):
        for name, items in entries.items():
            if fnmatch.fnmatchcase(name, pattern):
                for path, _relative in items:
                    folders[path.parent] = folders.get(path.parent, 0) + 1
    for name, members in index.zip_members.items():
        if fnmatch.fnmatchcase(name, pattern):
            for archive, _member in members:
                archives[archive] = archives.get(archive, 0) + 1
    found = [(path, count, "present_unverified" if count >= spec.min_files else "incomplete")
             for path, count in folders.items()]
    found += [(path, count, "packed") for path, count in archives.items() if count >= spec.min_files]
    out = []
    for path, count, status in sorted(found):
        item = _candidate(spec, path, path.name, index)
        item.update(status=status, file_count=count, size_bytes=None, size_ok=None, hash_status="not_available",
                    case_mismatch=False, misplaced=False, packed=status == "packed")
        out.append(item)
    return out


def _collect_indexes(catalog: Catalog, platform_id: str, env: Environment,
                     emulator: EmulatorSpec | None) -> list[BiosDirIndex]:
    indexes: dict[str, BiosDirIndex] = {}

    def add(path: Path, source: str, emulator_id: str | None, variant: str | None,
            subdir: str | None) -> None:
        key = str(path.resolve(strict=False))
        if key in indexes:
            existing = indexes[key]
            if emulator_id and emulator_id not in existing.source:
                existing.source = f"{existing.source}, {emulator_id}"
            return
        indexes[key] = _index_dir(path, source, emulator_id, variant, subdir)

    emulators = [emulator] if emulator else catalog.emulators_for_platform(platform_id)
    for emu in emulators:
        assert emu is not None
        paths = [item.path_template for item in emu.bios_dirs]
        for spec in catalog.bios_dirs_for(emu.id, platform_id):
            if linux_row_on_mac(spec.path_template, paths, env.os):
                continue
            # Another Android version's folder, or another app's private
            # Android/data on 11+: neither can hold a BIOS this host can use.
            if android_row_state(spec.android_api, spec.android_access, env.os, env.path_ctx.env) != "applies":
                continue
            app_id = None
            for variant in spec.variants:
                if variant.startswith("flatpak:"):
                    app_id = variant.split(":", 1)[1]
                    break
            if app_id is None:
                app_id = emu.flatpak_app_id
            path, _missing = env.path_ctx.expand(spec.path_template, app_id=app_id)
            if path is None:
                continue
            add(path, f"{emu.id}:{spec.confidence}", emu.id,
                spec.variants[0] if spec.variants else None, spec.subdir)
        firmware = firmware_dir(emu, platform_id, env)
        if firmware:
            add(firmware, f"{emu.id}:firmware", emu.id, None, None)

    if env.path_ctx.emudeck.bios:
        add(env.path_ctx.emudeck.bios, "emudeck", None, "emudeck", None)
        folder = catalog.platform_folder(platform_id)
        if folder:
            add(env.path_ctx.emudeck.bios / folder, "emudeck", None, "emudeck", folder)
    add(env.path_ctx.layout.bios_root, "layout", None, f"layout:{env.path_ctx.layout.preset}", None)
    folder = None
    platform = catalog.platforms.get(platform_id)
    if platform:
        from emulibrary.core.layout import platform_folder

        folder = platform_folder(platform, env.path_ctx.layout.naming)
    if folder:
        add(env.path_ctx.layout.bios_root / folder, "layout", None,
            f"layout:{env.path_ctx.layout.preset}", folder)
    return list(indexes.values())


def _hash_status(path: Path, spec: BiosFileSpec) -> tuple[str, str | None, str | None, bool]:
    """Return (hash_status, md5, sha1, hash_checked)."""
    if not spec.md5 and not spec.sha1:
        return "not_available", None, None, False
    try:
        if path.stat().st_size > MAX_HASH_BYTES:
            return "too_large", None, None, False
        md5 = md5_file(path)
        sha1 = sha1_file(path)
    except OSError:
        return "error", None, None, False
    if spec.md5 and md5.lower() not in {h.lower() for h in spec.md5}:
        return "mismatch", md5, sha1, True
    if spec.sha1 and sha1.lower() not in {h.lower() for h in spec.sha1}:
        return "mismatch", md5, sha1, True
    return "match", md5, sha1, True


def _candidate(spec: BiosFileSpec, path: Path, relative: str, index: BiosDirIndex,
               *, packed: bool = False, archive_member: str | None = None) -> dict[str, Any]:
    case_mismatch = path.name.lower() in {n.lower() for n in spec.all_names} and path.name not in spec.all_names
    parent = str(PurePosixPath(relative).parent)
    if parent == ".":
        parent = ""
    misplaced = False
    if spec.expected_subdirs and not packed:
        expected = {s.strip("/").lower() for s in spec.expected_subdirs}
        parts = [p.lower() for p in PurePosixPath(relative).parts[:-1]]
        misplaced = not any("/".join(parts[-len(e.split("/")):]) == e for e in expected) if parts else True
    size = None
    hash_status = "not_available"
    md5 = sha1 = None
    if not packed:
        try:
            size = path.stat().st_size
        except OSError:
            size = None
        hash_status, md5, sha1, _checked = _hash_status(path, spec)
    size_ok = None if spec.size_bytes is None or size is None else size == spec.size_bytes
    status = "present_unverified"
    if hash_status == "match":
        status = "valid"
    elif hash_status == "mismatch":
        status = "invalid_hash"
    elif size_ok is False:
        status = "invalid_size"
    if packed:
        status = "packed"
    return {
        "path": str(path),
        "relative_path": relative,
        "directory": str(index.path),
        "source": index.source,
        "variant": index.variant,
        "packed": packed,
        "archive_member": archive_member,
        "size_bytes": size,
        "expected_size_bytes": spec.size_bytes,
        "size_ok": size_ok,
        "md5": md5,
        "sha1": sha1,
        "hash_status": hash_status,
        "case_mismatch": case_mismatch,
        "misplaced": misplaced,
        "status": status,
    }


def _rank_candidate(item: dict[str, Any]) -> tuple[int, int, int, int]:
    status_rank = {
        "valid": 0,
        "present_unverified": 1,
        "invalid_size": 2,
        "invalid_hash": 3,
        "packed": 4,
    }.get(item.get("status"), 5)
    return (
        0 if item.get("status") == "valid" else 1,
        status_rank,
        0 if not item.get("misplaced") else 1,
        0 if not item.get("packed") else 1,
    )


def _zip_candidate(spec: BiosFileSpec, archive_path: Path, member: str, index: BiosDirIndex) -> dict[str, Any]:
    item = _candidate(spec, archive_path, f"{archive_path.name}:{member}", index, packed=True, archive_member=member)
    try:
        with zipfile.ZipFile(archive_path) as archive:
            info = archive.getinfo(member)
            item["size_bytes"] = info.file_size
            item["expected_size_bytes"] = spec.size_bytes
            item["size_ok"] = None if spec.size_bytes is None else info.file_size == spec.size_bytes
            if spec.md5 or spec.sha1:
                if info.file_size <= MAX_HASH_BYTES:
                    import hashlib
                    digest_md5 = hashlib.md5()
                    digest_sha1 = hashlib.sha1()
                    with archive.open(member) as fh:
                        while True:
                            chunk = fh.read(1024 * 1024)
                            if not chunk:
                                break
                            digest_md5.update(chunk)
                            digest_sha1.update(chunk)
                    item["md5"] = digest_md5.hexdigest()
                    item["sha1"] = digest_sha1.hexdigest()
                    if spec.md5 and item["md5"] not in {h.lower() for h in spec.md5}:
                        item["hash_status"] = "mismatch"
                    elif spec.sha1 and item["sha1"] not in {h.lower() for h in spec.sha1}:
                        item["hash_status"] = "mismatch"
                    else:
                        item["hash_status"] = "match"
                    # It is still packed: extraction is required before use.
                    item["status"] = "packed"
                else:
                    item["status"] = "packed"
    except (OSError, KeyError, zipfile.BadZipFile):
        pass
    return item


def _find_file(spec: BiosFileSpec, indexes: list[BiosDirIndex]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    names = {n.lower() for n in spec.all_names}
    basename = spec.basename.lower()
    for index in indexes:
        if not index.exists:
            continue
        if spec.match == "set":
            found += _sets_in(spec, index)
            continue
        if spec.match == "dir":
            for name_lower in names:
                for path, relative in index.dirs.get(name_lower, []):
                    item = _candidate(spec, path, relative, index)
                    item["status"] = "present_unverified"
                    item["size_bytes"] = None
                    item["size_ok"] = None
                    item["hash_status"] = "not_available"
                    found.append(item)
            # A configured BIOS directory may itself be the firmware directory
            # (for example rpcs3/dev_flash), not just a parent of it.
            if index.path.name.lower() in names:
                item = _candidate(spec, index.path, index.path.name, index)
                item["status"] = "present_unverified"
                item["size_bytes"] = None
                item["size_ok"] = None
                item["hash_status"] = "not_available"
                found.append(item)
            continue
        for name_lower in names:
            for path, relative in index.files.get(name_lower, []):
                found.append(_candidate(spec, path, relative, index))
        for archive_path in index.archives:
            for archive_path2, member in index.zip_members.get(basename, []):
                if archive_path2 == archive_path:
                    found.append(_zip_candidate(spec, archive_path2, member, index))
    # Deduplicate by path, keeping the best candidate.
    by_key: dict[tuple[str, str | None], dict[str, Any]] = {}
    for item in found:
        key = (item["path"], item.get("archive_member"))
        current = by_key.get(key)
        if current is None or _rank_candidate(item) < _rank_candidate(current):
            by_key[key] = item
    return sorted(by_key.values(), key=_rank_candidate)


def _pattern_candidates(group: BiosGroupSpec, indexes: list[BiosDirIndex]) -> list[dict[str, Any]]:
    if not group.filename_patterns:
        return []
    import fnmatch
    found: list[dict[str, Any]] = []
    for index in indexes:
        if not index.exists:
            continue
        for lower_name, entries in index.files.items():
            if any(fnmatch.fnmatchcase(lower_name, pattern.lower()) for pattern in group.filename_patterns):
                for path, relative in entries:
                    synthetic = BiosFileSpec(
                        name=path.name, aliases=(), region=None, md5=(), sha1=(),
                        size_bytes=None, match="file", required=True,
                        note="Matched a filename pattern but is not in the named list.",
                    )
                    item = _candidate(synthetic, path, relative, index)
                    item["unknown_named_file"] = True
                    found.append(item)
    return found


def _display_name(path: Any) -> str:
    """A discovered file's own name, from a POSIX or a Windows path.

    `Path.name` is host-dependent: on Windows `"C:\\bios\\dc_boot.bin".rsplit("/")`
    returns the whole string, so the BIOS dialog showed an absolute path as the
    file name and a repair copy aimed at its own source.
    """
    return PurePath(str(path).replace("\\", "/")).name


def _group_level(group: BiosGroupSpec, emulator: EmulatorSpec | None) -> str:
    if emulator is None:
        return "required" if group.required else "recommended"
    if emulator.id in group.required_for:
        return "required"
    if emulator.id in group.recommended_for:
        return "recommended"
    return "informational"


def _satisfied(item: dict[str, Any]) -> bool:
    return item.get("status") in {"valid", "present_unverified"}


def scan_bios(catalog: Catalog, platform_id: str, env: Environment,
              emulator_id: str | None = None,
              *, extra_dirs: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    platform = catalog.platforms.get(platform_id)
    if not platform:
        raise EmuError("PLATFORM_NOT_FOUND", f"unknown platform {platform_id}", http_status=404)
    emulator = None
    if emulator_id:
        emulator = catalog.emulators.get(emulator_id)
        if not emulator:
            raise EmuError("EMULATOR_NOT_FOUND", f"unknown emulator {emulator_id}", http_status=404)
        if platform_id not in emulator.platforms:
            raise EmuError("EMULATOR_PLATFORM_MISMATCH", f"{emulator.name} does not emulate {platform.name}", http_status=400)

    indexes = _collect_indexes(catalog, platform_id, env, emulator)
    # An emulator's own configuration can name a firmware folder the catalogue
    # does not know: a portable RetroArch writes `system_directory = ":\system"`
    # next to its executable, and its cores then refuse to start without the BIOS
    # that lives there.  Scan it rather than report a false "ready".
    known = {str(index.path.resolve(strict=False)) for index in indexes}
    for root in extra_dirs:
        path = Path(str(root))
        if not str(root).strip():
            continue
        resolved = str(path.resolve(strict=False))
        if resolved in known:
            continue
        indexes.append(_index_dir(path, "emulator config",
                                  emulator.id if emulator is not None else None))
        known.add(resolved)
    groups = catalog.bios_groups_for(platform_id)
    results: list[dict[str, Any]] = []
    ready = True
    for group in groups:
        level = _group_level(group, emulator)
        file_results: list[dict[str, Any]] = []
        for spec in group.files:
            candidates = _find_file(spec, indexes)
            best = candidates[0] if candidates else None
            file_results.append({
                "name": spec.name,
                "aliases": list(spec.aliases),
                "region": spec.region,
                "required": spec.required,
                "match": spec.match,
                "pattern": spec.pattern,
                "min_files": spec.min_files,
                "installer": spec.installer,
                "expected_size_bytes": spec.size_bytes,
                "expected_md5": list(spec.md5),
                "expected_subdirs": list(spec.expected_subdirs),
                "status": best["status"] if best else "missing",
                "present": best is not None,
                "misplaced": bool(best and best.get("misplaced")),
                "case_mismatch": bool(best and best.get("case_mismatch")),
                "packed": bool(best and best.get("packed")),
                "found": best,
                "candidates": candidates[:10],
                "note": spec.note,
            })
        unknown = []
        if group.allow_unknown and not any(f["status"] in {"valid", "present_unverified"} for f in file_results):
            unknown = _pattern_candidates(group, indexes)
            for item in unknown[:10]:
                # A Windows path keeps its backslashes: splitting on "/" alone
                # leaves the whole path as the "file name", which then shows up in
                # the BIOS dialog and makes a repair copy target the source file.
                file_results.append({
                    "name": _display_name(item["path"]),
                    "aliases": [],
                    "region": None,
                    "required": True,
                    "match": "file",
                    "expected_size_bytes": None,
                    "expected_md5": [],
                    "expected_subdirs": [],
                    "status": "present_unverified",
                    "present": True,
                    "misplaced": item.get("misplaced", False),
                    "case_mismatch": item.get("case_mismatch", False),
                    "packed": item.get("packed", False),
                    "found": item,
                    "candidates": [item],
                    "note": "Matched a filename pattern but is not in the named list.",
                })
        if group.mode == "all_of":
            relevant = [f for f in file_results if f["required"]]
            satisfied = all(_satisfied(f) for f in relevant) if relevant else any(_satisfied(f) for f in file_results)
            missing = [f["name"] for f in relevant if not _satisfied(f)]
            invalid = [f["name"] for f in relevant if f["present"] and not _satisfied(f)]
        else:
            satisfied = any(_satisfied(f) for f in file_results)
            missing = [] if satisfied else [f["name"] for f in file_results]
            invalid = [f["name"] for f in file_results if f["present"] and not _satisfied(f)]
            if group.allow_unknown and unknown and not satisfied:
                satisfied = True
                missing = []
        if satisfied:
            group_status = "satisfied"
        elif any(f["present"] for f in file_results):
            group_status = "invalid"
        else:
            group_status = "missing"
        if level == "required" and group.required and not satisfied:
            ready = False
        issues: list[dict[str, str]] = []
        for f in file_results:
            if f["status"] == "missing":
                issues.append({
                    "code": "BIOS_MISSING",
                    "message": f"{f['name']} is missing",
                    "remediation": f"Place {f['name']} in one of the reported BIOS directories" + (f" under {', '.join(f['expected_subdirs'])}" if f["expected_subdirs"] else ""),
                })
            elif f["status"] == "invalid_hash":
                issues.append({
                    "code": "BIOS_HASH_MISMATCH",
                    "message": f"{f['name']} is present but its hash does not match a known dump",
                    "remediation": "Re-dump the file from your console or replace it with a verified copy",
                })
            elif f["status"] == "invalid_size":
                issues.append({
                    "code": "BIOS_SIZE_MISMATCH",
                    "message": f"{f['name']} has an unexpected size",
                    "remediation": "The file is probably truncated, compressed, or not the expected image",
                })
            elif f["status"] == "packed":
                issues.append({
                    "code": "BIOS_PACKED",
                    "message": f"{f['name']} is only available inside an archive",
                    "remediation": "Extract the file into the BIOS directory; most emulators do not read zipped BIOS files",
                })
            elif f["status"] == "incomplete":
                issues.append({
                    "code": "BIOS_INCOMPLETE",
                    "message": f"{f['name']} is only partly here",
                    "remediation": "Add the rest of its files to the same folder",
                })
            if f["misplaced"]:
                issues.append({
                    "code": "BIOS_MISPLACED",
                    "message": f"{f['name']} is present but not in the expected subdirectory",
                    "remediation": f"Move it under {', '.join(f['expected_subdirs']) or 'the platform folder'}",
                })
            if f["case_mismatch"]:
                issues.append({
                    "code": "BIOS_CASE_MISMATCH",
                    "message": f"{f['name']} is present with different letter case",
                    "remediation": "Rename it to the exact filename; Linux is case-sensitive even when the file came from a FAT SD card",
                })
        results.append({
            "id": group.id,
            "label": group.label,
            "platform": group.platform,
            "kind": group.kind,
            "mode": group.mode,
            "level": level,
            "required": group.required and level == "required",
            "status": group_status,
            "satisfied": satisfied,
            "files": file_results,
            "missing": missing,
            "invalid": invalid,
            "allow_unknown": group.allow_unknown,
            "unknown_matches": [u["path"] for u in unknown[:10]],
            "notes": group.notes,
            "issues": issues,
        })

    required_groups = [g for g in results if g["required"]]
    satisfied_required = [g for g in required_groups if g["satisfied"]]
    # The summary answered "not ready" with no reason: a page needs the names of
    # the files to fetch.  Only an unsatisfied group contributes them — an any_of
    # group that one region already satisfies has nothing missing.
    missing_names: list[str] = []
    for group in results:
        if group["satisfied"]:
            continue
        for entry in group["files"]:
            if entry["required"] and not _satisfied(entry):
                missing_names.append(entry["name"])
    return {
        "platform": platform_id,
        "platform_name": platform.name,
        "emulator": emulator.id if emulator else None,
        "emulator_name": emulator.name if emulator else None,
        "ready": ready,
        "summary": {
            "groups": len(results),
            "required_groups": len(required_groups),
            "required_satisfied": len(satisfied_required),
            "required_missing": len(required_groups) - len(satisfied_required),
            "groups_satisfied": sum(1 for g in results if g["satisfied"]),
            "groups_missing": sum(1 for g in results if g["status"] == "missing"),
            "groups_invalid": sum(1 for g in results if g["status"] == "invalid"),
        },
        "missing": missing_names,
        "required": [entry["name"] for group in results for entry in group["files"] if entry["required"]],
        "groups": results,
        "search_dirs": [index.to_dict() for index in indexes],
        "scanned_at": utc_now(),
    }


def bios_registry_summary(catalog: Catalog, env: Environment) -> dict[str, Any]:
    platforms = []
    for platform in catalog.platforms.values():
        groups = catalog.bios_groups_for(platform.id)
        if not groups:
            continue
        platforms.append({
            "platform": platform.id,
            "name": platform.name,
            "groups": len(groups),
            "kinds": sorted({g.kind for g in groups}),
            "required_for": sorted({emu for g in groups for emu in g.required_for}),
            "recommended_for": sorted({emu for g in groups for emu in g.recommended_for}),
        })
    return {
        "platforms": platforms,
        "groups": len(catalog.bios_groups),
        "note": "Pass ?platform=<id> to scan a platform. BIOS files are validated by name, size, and known hashes; emulibrary never downloads or bundles them.",
        "generated_at": utc_now(),
    }
