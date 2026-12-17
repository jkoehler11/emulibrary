from __future__ import annotations

import json
import re
import sqlite3
import threading
import unicodedata
import uuid
from pathlib import Path
from typing import Any

from emulibrary.core.catalog import Catalog, os_spec_matches
from emulibrary.core.errors import EmuError
from emulibrary.core.osinfo import DISTRO_FAMILY, FAMILIES, OsTarget, parse_os_string, version_matches
from emulibrary.core.util import utc_now

STATUSES = {"builtin", "pending", "approved", "rejected"}
LICENSES = {"CC0-1.0", "CC-BY-4.0", "MIT", "Apache-2.0", "GPL-3.0", "unspecified"}
MAX_SETTINGS_BYTES = 64 * 1024
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")
SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_. /:-]{1,80}$")
SAFE_CFG_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
NEWLINE_RE = re.compile(r"[\r\n]")

SCHEMA = """
CREATE TABLE IF NOT EXISTS configs (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    emulator TEXT NOT NULL,
    platforms TEXT NOT NULL,
    os TEXT NOT NULL,
    device TEXT,
    settings TEXT NOT NULL,
    description TEXT,
    author TEXT,
    license TEXT,
    tested INTEGER NOT NULL DEFAULT 0,
    emulator_version TEXT,
    tags TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'user',
    provenance TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    approved_at TEXT,
    approved_by TEXT,
    review_note TEXT,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_configs_emulator ON configs(emulator);
CREATE INDEX IF NOT EXISTS idx_configs_status ON configs(status);
CREATE TABLE IF NOT EXISTS config_revisions (
    config_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    name TEXT,
    description TEXT,
    settings TEXT NOT NULL,
    author TEXT,
    created_at TEXT NOT NULL,
    note TEXT,
    PRIMARY KEY (config_id, revision)
);
"""


def slugify(name: str) -> str:
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    text = text[:60].strip("-")
    return text or "config"


def _scalar(value: Any, where: str, errors: list[str]) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        if isinstance(value, str) and NEWLINE_RE.search(value):
            errors.append(f"{where}: newlines are not allowed in config values")
        if isinstance(value, str) and CONTROL_RE.search(value):
            errors.append(f"{where}: control characters are not allowed in config values")
        return value
    errors.append(f"{where}: value must be a scalar (string, number, boolean, or null)")
    return None


def normalize_os_spec(spec: Any, catalog: Catalog, errors: list[str], warnings: list[str]) -> dict[str, Any]:
    families: list[str] = []
    distros: list[str] = []
    versions: list[str] = []
    if isinstance(spec, str):
        target = parse_os_string(spec)
        families = [target.family]
        distros = [target.distro] if target.distro else []
        versions = [target.version] if target.version else []
    elif isinstance(spec, dict):
        raw_families = spec.get("families") or spec.get("family") or []
        raw_distros = spec.get("distros") or spec.get("distro") or []
        raw_versions = spec.get("versions") or spec.get("version") or []
        families = [raw_families] if isinstance(raw_families, str) else [str(x) for x in raw_families]
        distros = [raw_distros] if isinstance(raw_distros, str) else [str(x) for x in raw_distros]
        versions = [str(raw_versions)] if isinstance(raw_versions, (str, int, float)) else [str(x) for x in raw_versions]
    else:
        errors.append("os must be a string or an object with families/distros/versions")
        return {}
    families = [f.strip().lower() for f in families if f and str(f).strip()]
    distros = [d.strip().lower() for d in distros if d and str(d).strip()]
    versions = [v.strip() for v in versions if v and str(v).strip()]
    if not families:
        if len(distros) == 1 and distros[0] in DISTRO_FAMILY:
            families = [DISTRO_FAMILY[distros[0]]]
        else:
            errors.append("os must name at least one family (linux, windows, macos or android)")
    for family in families:
        if family not in FAMILIES:
            errors.append(f"os family '{family}' is not supported")
    if "windows" in families and not distros:
        distros = ["windows"]
    if "macos" in families and not distros:
        distros = ["macos"]
    if "android" in families and not distros:
        distros = ["android"]
    os_data = catalog.os_data.get("families", {})
    for distro in distros:
        family = next((f for f in families if distro in {str(d.get("id")) for d in (os_data.get(f, {}) or {}).get("distros", [])}), None)
        if family is None:
            warnings.append(f"distro '{distro}' is not in the shipped OS catalogue; submissions are still accepted")
            continue
        known_versions = [
            str(v) for d in (os_data.get(family, {}) or {}).get("distros", [])
            if d.get("id") == distro for v in d.get("versions", [])
        ]
        for version in versions:
            if known_versions and not any(version_matches(version, known) for known in known_versions):
                warnings.append(f"version '{version}' is not in the shipped OS catalogue for {distro}")
    return {
        "families": sorted(set(families)),
        "distros": sorted(set(distros)),
        "versions": sorted(set(versions), key=lambda x: (len(x), x)),
    }


def validate_config_payload(payload: dict[str, Any], catalog: Catalog) -> tuple[dict[str, Any], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(payload, dict):
        raise EmuError("CONFIG_INVALID", "submission must be a JSON object", http_status=400)
    name = str(payload.get("name", "")).strip()
    if len(name) < 3 or len(name) > 80:
        errors.append("name must be between 3 and 80 characters")
    if NEWLINE_RE.search(name) or CONTROL_RE.search(name):
        errors.append("name must not contain control characters or newlines")
    emulator_id = str(payload.get("emulator", "")).strip().lower()
    emulator = catalog.emulators.get(emulator_id)
    if not emulator:
        errors.append(f"unknown emulator '{emulator_id}'")
        emulator = None
    platforms = payload.get("platforms") or (emulator.platforms if emulator else [])
    if not isinstance(platforms, list):
        errors.append("platforms must be an array")
        platforms = []
    platforms = [str(p).strip().lower() for p in platforms if str(p).strip()]
    if not platforms:
        errors.append("at least one platform is required")
    if emulator:
        for platform_id in platforms:
            if platform_id not in catalog.platforms:
                errors.append(f"unknown platform '{platform_id}'")
            elif platform_id not in emulator.platforms:
                errors.append(f"{emulator.id} does not emulate platform '{platform_id}'")
    os_spec = normalize_os_spec(payload.get("os"), catalog, errors, warnings)
    device = payload.get("device")
    if device is not None:
        device = str(device).strip().lower()
        device_spec = catalog.devices.get(device)
        if not device_spec:
            errors.append(f"unknown device '{device}'")
        elif device_spec.os_family not in os_spec.get("families", []):
            errors.append(f"device '{device}' is for {device_spec.os_family}, not {', '.join(os_spec.get('families', []))}")
    settings = payload.get("settings")
    if not isinstance(settings, dict) or not isinstance(settings.get("files"), list):
        errors.append("settings.files must be an array")
        settings = {"files": []}
    files = settings.get("files", [])
    if not files:
        errors.append("settings.files must contain at least one file")
    if len(files) > 8:
        errors.append("settings.files supports at most 8 files")
    normalized_files = []
    for index, entry in enumerate(files):
        where = f"settings.files[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{where} must be an object")
            continue
        target_id = str(entry.get("target", "")).strip()
        target = emulator.config_targets.get(target_id) if emulator else None
        if not target:
            errors.append(f"{where}: unknown target '{target_id}' for {emulator_id}")
            continue
        values = entry.get("settings")
        if not isinstance(values, dict):
            errors.append(f"{where}.settings must be an object")
            continue
        if target.format == "ini":
            normalized_sections: dict[str, dict[str, Any]] = {}
            for section, section_values in values.items():
                section_name = str(section)
                if not SAFE_KEY_RE.match(section_name):
                    errors.append(f"{where}: invalid section name '{section_name}'")
                    continue
                if not isinstance(section_values, dict):
                    errors.append(f"{where}.{section_name} must be an object")
                    continue
                normalized_sections[section_name] = {}
                for key, value in section_values.items():
                    key_name = str(key)
                    if not SAFE_KEY_RE.match(key_name):
                        errors.append(f"{where}.{section_name}: invalid key '{key_name}'")
                        continue
                    normalized_sections[section_name][key_name] = _scalar(value, f"{where}.{section_name}.{key_name}", errors)
            normalized_files.append({"target": target_id, "settings": normalized_sections})
        elif target.format == "cfg":
            normalized_flat: dict[str, Any] = {}
            for key, value in values.items():
                key_name = str(key)
                if not SAFE_CFG_KEY_RE.match(key_name):
                    errors.append(f"{where}: invalid key '{key_name}'")
                    continue
                normalized_flat[key_name] = _scalar(value, f"{where}.{key_name}", errors)
            normalized_files.append({"target": target_id, "settings": normalized_flat})
        elif target.format == "json":
            def walk_json(value: Any, path: str) -> Any:
                if isinstance(value, dict):
                    return {str(k): walk_json(v, f"{path}.{k}") for k, v in value.items()}
                if isinstance(value, list):
                    return [walk_json(v, f"{path}[{i}]") for i, v in enumerate(value)]
                return _scalar(value, path, errors)
            normalized_files.append({"target": target_id, "settings": walk_json(values, where)})
        else:
            errors.append(f"{where}: unsupported target format {target.format}")

    normalized = {
        "name": name,
        "slug": payload.get("slug") or slugify(name),
        "emulator": emulator_id,
        "platforms": sorted(set(platforms)),
        "os": os_spec,
        "device": device,
        "settings": {"files": normalized_files},
        "description": str(payload.get("description") or "").strip()[:2000],
        "author": str(payload.get("author") or "anonymous").strip()[:80] or "anonymous",
        "license": str(payload.get("license") or "unspecified").strip(),
        "tested": bool(payload.get("tested", False)),
        "emulator_version": (str(payload["emulator_version"]).strip()[:40] if payload.get("emulator_version") else None),
        "tags": [],
        "provenance": payload.get("provenance") or {"source": "user submission", "method": "unverified"},
    }
    if not SLUG_RE.match(normalized["slug"]):
        errors.append("slug must be 3-64 lowercase letters, numbers, or hyphens")
    if normalized["license"] not in LICENSES:
        errors.append(f"license must be one of {', '.join(sorted(LICENSES))}")
    if CONTROL_RE.search(normalized["description"]):
        errors.append("description must not contain control characters")
    raw_tags = payload.get("tags") or []
    if isinstance(raw_tags, str):
        raw_tags = [raw_tags]
    if not isinstance(raw_tags, list):
        errors.append("tags must be an array")
        raw_tags = []
    tags = []
    for tag in raw_tags[:12]:
        value = re.sub(r"[^a-z0-9-]+", "-", str(tag).lower()).strip("-")[:32]
        if value:
            tags.append(value)
    normalized["tags"] = sorted(set(tags))
    if len(json.dumps(normalized["settings"])) > MAX_SETTINGS_BYTES:
        errors.append(f"settings exceed the {MAX_SETTINGS_BYTES} byte limit")
    if errors:
        raise EmuError("CONFIG_INVALID", "configuration submission is invalid", http_status=400,
                       details={"errors": errors, "warnings": warnings})
    return normalized, warnings


class ConfigStore:
    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _row(self, row: sqlite3.Row, *, include_private: bool = False) -> dict[str, Any]:
        out = {
            "id": row["id"],
            "slug": row["slug"],
            "name": row["name"],
            "emulator": row["emulator"],
            "platforms": json.loads(row["platforms"] or "[]"),
            "os": json.loads(row["os"] or "{}"),
            "device": row["device"],
            "settings": json.loads(row["settings"] or "{}"),
            "description": row["description"],
            "author": row["author"],
            "license": row["license"],
            "tested": bool(row["tested"]),
            "emulator_version": row["emulator_version"],
            "tags": json.loads(row["tags"] or "[]"),
            "status": row["status"],
            "source": row["source"],
            "provenance": json.loads(row["provenance"]) if row["provenance"] else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "approved_at": row["approved_at"],
            "version": row["version"],
        }
        out["os_label"] = _os_label(out["os"])
        if include_private:
            out["approved_by"] = row["approved_by"]
            out["review_note"] = row["review_note"]
        return out

    def seed_builtins(self, configs: list[dict[str, Any]]) -> dict[str, int]:
        added = updated = skipped = 0
        now = utc_now()
        with self._lock:
            for config in configs:
                slug = str(config.get("slug") or slugify(config.get("name", "")))
                if not SLUG_RE.match(slug):
                    skipped += 1
                    continue
                config_id = str(config.get("id") or f"cfg_{slug}")
                values = (
                    config_id, slug, config.get("name") or slug, config.get("emulator") or "",
                    json.dumps(config.get("platforms") or []), json.dumps(config.get("os") or {}),
                    config.get("device"), json.dumps(config.get("settings") or {}),
                    config.get("description") or "", config.get("author") or "emulibrary",
                    config.get("license") or "CC0-1.0", 1 if config.get("tested") else 0,
                    config.get("emulator_version"), json.dumps(config.get("tags") or []),
                    "builtin", "builtin", json.dumps(config.get("provenance") or {}),
                    now, now, None, None, None, 1,
                )
                existing = self._conn.execute("SELECT id, source FROM configs WHERE slug = ? OR id = ?", (slug, config_id)).fetchone()
                if existing and existing["source"] != "builtin":
                    skipped += 1
                    continue
                if existing:
                    self._conn.execute(
                        """UPDATE configs SET name=?, emulator=?, platforms=?, os=?, device=?, settings=?,
                           description=?, author=?, license=?, tested=?, emulator_version=?, tags=?,
                           status='builtin', source='builtin', provenance=?, updated_at=?
                           WHERE id=?""",
                        (values[2], values[3], values[4], values[5], values[6], values[7], values[8],
                         values[9], values[10], values[11], values[12], values[13], values[16],
                         now, existing["id"]),
                    )
                    updated += 1
                else:
                    self._conn.execute(
                        """INSERT INTO configs
                           (id, slug, name, emulator, platforms, os, device, settings, description,
                            author, license, tested, emulator_version, tags, status, source,
                            provenance, created_at, updated_at, approved_at, approved_by,
                            review_note, version)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        values,
                    )
                    self._conn.execute(
                        "INSERT INTO config_revisions (config_id, revision, name, description, settings, author, created_at, note) VALUES (?,?,?,?,?,?,?,?)",
                        (config_id, 1, values[2], values[8], values[7], values[9], now, "builtin seed"),
                    )
                    added += 1
            self._conn.commit()
        return {"added": added, "updated": updated, "skipped": skipped}

    def list_configs(self, *, emulator: str | None = None, platform: str | None = None,
                     os_value: str | None = None, device: str | None = None,
                     status: str | None = None, q: str | None = None,
                     author: str | None = None, tag: str | None = None,
                     include_non_public: bool = False,
                     limit: int = 50, offset: int = 0,
                     sort: str = "name") -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM configs").fetchall()
        items = []
        target = parse_os_string(os_value) if os_value else None
        q_lower = q.lower() if q else None
        for row in rows:
            if not include_non_public and row["status"] not in {"builtin", "approved"}:
                continue
            if status and row["status"] != status:
                continue
            if emulator and row["emulator"] != emulator:
                continue
            platforms = json.loads(row["platforms"] or "[]")
            if platform and platform not in platforms:
                continue
            if device and row["device"] != device:
                continue
            if author and (row["author"] or "").lower() != author.lower():
                continue
            tags = json.loads(row["tags"] or "[]")
            if tag and tag not in tags:
                continue
            os_spec = json.loads(row["os"] or "{}")
            if target and not os_spec_matches(os_spec, target):
                continue
            if q_lower:
                haystack = " ".join([
                    row["name"] or "", row["slug"] or "", row["description"] or "",
                    row["author"] or "", " ".join(tags), row["emulator"] or "",
                ]).lower()
                if q_lower not in haystack:
                    continue
            item = self._row(row, include_private=include_non_public)
            if target:
                item["os_match"] = _os_match_quality(os_spec, target)
            items.append(item)
        if sort == "created_at":
            items.sort(key=lambda x: x["created_at"], reverse=True)
        elif sort == "updated_at":
            items.sort(key=lambda x: x["updated_at"], reverse=True)
        elif sort == "name":
            items.sort(key=lambda x: (x["name"].casefold(), x["slug"]))
        total = len(items)
        items = items[offset: offset + limit]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def get_config(self, id_or_slug: str, *, include_non_public: bool = False,
                   include_revisions: bool = False) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM configs WHERE id = ? OR slug = ?", (id_or_slug, id_or_slug)).fetchone()
        if not row:
            raise EmuError("CONFIG_NOT_FOUND", f"configuration '{id_or_slug}' was not found", http_status=404)
        if not include_non_public and row["status"] not in {"builtin", "approved"}:
            raise EmuError("CONFIG_NOT_FOUND", f"configuration '{id_or_slug}' was not found", http_status=404)
        item = self._row(row, include_private=include_non_public)
        if include_revisions:
            with self._lock:
                revisions = self._conn.execute(
                    "SELECT revision, name, description, author, created_at, note FROM config_revisions WHERE config_id = ? ORDER BY revision DESC",
                    (row["id"],),
                ).fetchall()
            item["revisions"] = [dict(r) for r in revisions]
        return item

    def create_submission(self, payload: dict[str, Any], catalog: Catalog,
                          *, auto_approve: bool = False, approved_by: str | None = None) -> tuple[dict[str, Any], list[str]]:
        normalized, warnings = validate_config_payload(payload, catalog)
        now = utc_now()
        with self._lock:
            slug = normalized["slug"]
            base = slug
            counter = 2
            while self._conn.execute("SELECT 1 FROM configs WHERE slug = ?", (slug,)).fetchone():
                slug = f"{base[:57]}-{counter}"
                counter += 1
            config_id = f"cfg_{uuid.uuid4().hex[:12]}"
            status = "approved" if auto_approve else "pending"
            self._conn.execute(
                """INSERT INTO configs
                   (id, slug, name, emulator, platforms, os, device, settings, description,
                    author, license, tested, emulator_version, tags, status, source, provenance,
                    created_at, updated_at, approved_at, approved_by, review_note, version)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    config_id, slug, normalized["name"], normalized["emulator"],
                    json.dumps(normalized["platforms"]), json.dumps(normalized["os"]),
                    normalized["device"], json.dumps(normalized["settings"]),
                    normalized["description"], normalized["author"], normalized["license"],
                    1 if normalized["tested"] else 0, normalized["emulator_version"],
                    json.dumps(normalized["tags"]), status, "user",
                    json.dumps(normalized["provenance"]), now, now,
                    now if auto_approve else None, approved_by if auto_approve else None, None, 1,
                ),
            )
            self._conn.execute(
                "INSERT INTO config_revisions (config_id, revision, name, description, settings, author, created_at, note) VALUES (?,?,?,?,?,?,?,?)",
                (config_id, 1, normalized["name"], normalized["description"],
                 json.dumps(normalized["settings"]), normalized["author"], now, "submitted"),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM configs WHERE id = ?", (config_id,)).fetchone()
        return self._row(row, include_private=True), warnings

    def set_status(self, id_or_slug: str, status: str, *, note: str | None = None,
                   reviewer: str | None = None) -> dict[str, Any]:
        if status not in {"approved", "rejected", "pending"}:
            raise EmuError("CONFIG_STATUS_INVALID", "status must be approved, rejected, or pending", http_status=400)
        with self._lock:
            row = self._conn.execute("SELECT * FROM configs WHERE id = ? OR slug = ?", (id_or_slug, id_or_slug)).fetchone()
            if not row:
                raise EmuError("CONFIG_NOT_FOUND", f"configuration '{id_or_slug}' was not found", http_status=404)
            if row["status"] == "builtin" or row["source"] == "builtin":
                raise EmuError("CONFIG_BUILTIN", "built-in configurations cannot be moderated", http_status=409)
            now = utc_now()
            self._conn.execute(
                "UPDATE configs SET status=?, updated_at=?, approved_at=?, approved_by=?, review_note=? WHERE id=?",
                (status, now, now if status == "approved" else None, reviewer, note, row["id"]),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM configs WHERE id = ?", (row["id"],)).fetchone()
        return self._row(updated, include_private=True)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT status, COUNT(*) AS count FROM configs GROUP BY status").fetchall()
        return {row["status"]: row["count"] for row in rows}

    def export_config(self, id_or_slug: str, *, include_non_public: bool = False) -> dict[str, Any]:
        config = self.get_config(id_or_slug, include_non_public=include_non_public)
        return {
            "schema": 1,
            "exported_at": utc_now(),
            "config": {
                key: config[key]
                for key in (
                    "slug", "name", "emulator", "platforms", "os", "device", "settings",
                    "description", "author", "license", "tested", "emulator_version",
                    "tags", "provenance", "status", "version",
                )
            },
        }


def _os_label(spec: dict[str, Any]) -> str:
    families = "/".join(spec.get("families", [])) or "any OS"
    distros = "/".join(spec.get("distros", []))
    versions = "/".join(spec.get("versions", []))
    parts = [families]
    if distros:
        parts.append(distros)
    if versions:
        parts.append(versions)
    return " ".join(parts)


def _os_match_quality(spec: dict[str, Any], target: OsTarget) -> str:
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
