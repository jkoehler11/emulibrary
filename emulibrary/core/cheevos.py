"""RetroAchievements sign-in for the emulators that keep it in their own settings.

There is no single place a RetroAchievements account lives: each emulator reads its
own config file and each names the fields differently.  The catalogue says where
that file is (``config_targets``); a ``retroachievements`` block on an emulator
says which keys in it hold the account.  This module reads those blocks and writes
the account through the same merge-and-backup path a named config uses, so a
login changes the account keys and nothing else.

Only emulators with a documented, verified block are offered.  An emulator whose
settings are not known here is reported as unsupported rather than guessed at.
"""

from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from emulibrary.core.catalog import Catalog, ConfigTargetSpec, EmulatorSpec
from emulibrary.core.configrender import merge_cfg_text, merge_ini_text, resolve_target
from emulibrary.core.detect import Environment, detect_emulator
from emulibrary.core.errors import EmuError
from emulibrary.core.util import atomic_write_text, backup_path, utc_now

META_KEY = "retroachievements"
PROFILE_URL = "https://retroachievements.org/API/API_GetUserProfile.php"
VERIFY_TIMEOUT = 12
MAX_FIELD = 200

ROLES = ("username", "token", "enabled", "hardcore")


@dataclass
class CheevosSpec:
    target: ConfigTargetSpec
    section: str | None
    fields: dict[str, str]
    enabled: Any
    disabled: Any
    source: str

    @property
    def supports_hardcore(self) -> bool:
        return "hardcore" in self.fields


def spec_for(emulator: EmulatorSpec) -> CheevosSpec | None:
    """The emulator's RetroAchievements block, or None when it has none."""
    raw = emulator.raw.get(META_KEY)
    if not isinstance(raw, dict) or not raw.get("fields"):
        return None
    target_id = str(raw.get("target") or "")
    target = emulator.config_targets.get(target_id)
    if target is None:
        return None
    fields = {str(k): str(v) for k, v in (raw.get("fields") or {}).items() if k in ROLES}
    if "username" not in fields or "token" not in fields or "enabled" not in fields:
        return None
    return CheevosSpec(
        target=target,
        section=(str(raw["section"]) if raw.get("section") else None),
        fields=fields,
        enabled=raw.get("enabled", True),
        disabled=raw.get("disabled", False),
        source=str(raw.get("source") or ""),
    )


def _strip_value(text: str) -> str:
    value = text.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return value


def _read_cfg(text: str, keys: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    patterns = {key: re.compile(rf"^\s*{re.escape(key)}\s*=\s*(.*)$") for key in keys}
    for line in text.splitlines():
        for key, pattern in patterns.items():
            match = pattern.match(line)
            if match:
                found[key] = _strip_value(match.group(1))
    return found


def _read_ini(text: str, section: str | None, keys: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    current = None
    wanted = {section.casefold()} if section else None
    patterns = {key: re.compile(rf"^\s*{re.escape(key)}\s*=\s*(.*)$") for key in keys}
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            current = stripped[1:-1].strip().casefold()
            continue
        if wanted is not None and current not in wanted:
            continue
        for key, pattern in patterns.items():
            match = pattern.match(stripped)
            if match:
                found[key] = _strip_value(match.group(1))
    return found


def read_values(text: str, fmt: str, section: str | None, keys: list[str]) -> dict[str, str]:
    if fmt == "cfg":
        return _read_cfg(text, keys)
    if fmt == "ini":
        return _read_ini(text, section, keys)
    return {}


def _is_true(value: Any) -> bool:
    return str(value).strip().strip('"').casefold() in ("true", "1", "yes", "on")


def _check_field(name: str, value: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise EmuError("CHEEVOS_FIELD_EMPTY", f"{name} is required", http_status=400)
    if len(text) > MAX_FIELD or any(ch in text for ch in "\r\n\t") or re.search(r"[\x00-\x1f]", text):
        raise EmuError("CHEEVOS_FIELD_INVALID", f"{name} contains characters an emulator would not read",
                       http_status=400)
    return text


def verify_account(username: str, token: str, *, timeout: int = VERIFY_TIMEOUT) -> dict[str, Any]:
    """Ask retroachievements.org whether this username and web API key are valid."""
    user = _check_field("username", username)
    key = _check_field("token", token)
    query = urllib.parse.urlencode({"u": user, "y": key})
    request = urllib.request.Request(
        f"{PROFILE_URL}?{query}",
        headers={"User-Agent": "emulibrary", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        raise EmuError(
            "CHEEVOS_LOGIN_REJECTED",
            "retroachievements.org did not accept that username and web API key",
            http_status=401 if exc.code in (401, 403) else 502,
            remediation="Copy the Web API Key from retroachievements.org/settings.",
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise EmuError(
            "CHEEVOS_UNREACHABLE",
            f"retroachievements.org could not be reached ({type(exc).__name__})",
            http_status=502,
            remediation="Check this machine's internet access and try again.",
        ) from None
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if status != 200 or not isinstance(data, dict) or not data.get("User"):
        raise EmuError(
            "CHEEVOS_LOGIN_REJECTED",
            "retroachievements.org did not accept that username and web API key",
            http_status=401,
            remediation="Copy the Web API Key from retroachievements.org/settings.",
        )
    return {
        "username": str(data.get("User")),
        "points": data.get("TotalPoints"),
        "member_since": data.get("MemberSince"),
        "rank": data.get("Rank"),
    }


class Cheevos:
    """Read and write the RetroAchievements account of installed emulators."""

    def __init__(self, catalog: Catalog, env: Environment, *, read_only: bool = False,
                 backups_root: Path | None = None):
        self.catalog = catalog
        self.env = env
        self.read_only = read_only
        self.backups_root = backups_root or (env.path_ctx.state_home / "emulibrary" / "backups")

    # -- discovery ---------------------------------------------------------
    def _installed(self, emulator: EmulatorSpec) -> bool:
        try:
            return bool(detect_emulator(self.catalog, emulator, self.env).installed)
        except Exception:  # noqa: BLE001 - one broken detector must not empty the page
            return False

    def _resolve(self, emulator: EmulatorSpec, spec: CheevosSpec) -> dict[str, Any]:
        return resolve_target(spec.target, emulator, self.env)

    def _read(self, path: Path | None, spec: CheevosSpec) -> dict[str, str]:
        if path is None or not path.is_file():
            return {}
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return {}
        return read_values(text, spec.target.format, spec.section, list(spec.fields.values()))

    def _row(self, emulator: EmulatorSpec, spec: CheevosSpec) -> dict[str, Any]:
        resolved = self._resolve(emulator, spec)
        values = self._read(Path(resolved["path"]) if resolved.get("path") else None, spec)
        username = values.get(spec.fields["username"], "")
        token = values.get(spec.fields["token"], "")
        enabled = _is_true(values.get(spec.fields["enabled"], ""))
        hardcore = values.get(spec.fields.get("hardcore", "")) if spec.supports_hardcore else ""
        return {
            "emulator": emulator.id,
            "name": emulator.name,
            "supported": True,
            "target": spec.target.id,
            "format": spec.target.format,
            "path": resolved.get("path"),
            "exists": bool(resolved.get("exists")),
            "signed_in": bool(enabled and username and token),
            "username": username,
            "token_set": bool(token),
            "hardcore": _is_true(hardcore) if spec.supports_hardcore and hardcore != "" else None,
            "supports_hardcore": spec.supports_hardcore,
            "source": spec.source,
            "error": resolved.get("error") or "",
        }

    def accounts(self) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        unsupported: list[dict[str, Any]] = []
        for emulator in self.catalog.emulators.values():
            spec = spec_for(emulator)
            if spec is None:
                continue
            if not self._installed(emulator):
                continue
            rows.append(self._row(emulator, spec))
        for emulator in self.catalog.emulators.values():
            if spec_for(emulator) is not None:
                continue
            if not self._installed(emulator):
                continue
            unsupported.append({
                "emulator": emulator.id,
                "name": emulator.name,
                "reason": "EmuLibrary has no verified RetroAchievements settings for this emulator.",
            })
        rows.sort(key=lambda row: row["name"].casefold())
        unsupported.sort(key=lambda row: row["name"].casefold())
        return {
            "accounts": rows,
            "unsupported": unsupported,
            "count": len(rows),
            "signed_in": sum(1 for row in rows if row["signed_in"]),
            "host": self.env.os.to_dict(),
            "generated_at": utc_now(),
        }

    # -- writes --------------------------------------------------------------
    def _write(self, emulator: EmulatorSpec, spec: CheevosSpec, settings: dict[str, Any],
               *, dry_run: bool) -> dict[str, Any]:
        if self.read_only:
            raise EmuError("READ_ONLY", "emulibrary is running in read-only mode", http_status=403)
        resolved = self._resolve(emulator, spec)
        if not resolved.get("path") or not resolved.get("resolved"):
            raise EmuError(
                "CHEEVOS_NO_CONFIG",
                resolved.get("error") or f"{emulator.name} has no configuration file on this machine yet",
                http_status=409,
                remediation="Launch the emulator once so it writes its configuration, then sign in again.",
            )
        path = Path(resolved["path"])
        existing = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        if spec.section:
            rendered = merge_ini_text(existing, {spec.section: settings})
        else:
            rendered = merge_cfg_text(existing, settings)
        changed = rendered != existing
        result: dict[str, Any] = {
            "emulator": emulator.id,
            "name": emulator.name,
            "target": spec.target.id,
            "path": str(path),
            "changed": changed,
            "dry_run": dry_run,
            "settings": {key: ("***" if key == spec.fields["token"] else value)
                         for key, value in settings.items()},
        }
        if not changed:
            result["action"] = "unchanged"
            return result
        if dry_run:
            result["action"] = "would_write"
            return result
        backup = None
        mode = 0o600
        if path.is_file():
            try:
                mode = path.stat().st_mode & 0o777
            except OSError:
                pass
            backup = backup_path(path, self.backups_root, reason="retroachievements")
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, rendered, mode=mode)
        result.update({"action": "written", "backup": backup,
                       "sha256": hashlib.sha256(rendered.encode()).hexdigest()})
        return result

    def _settings(self, spec: CheevosSpec, username: str, token: str,
                  hardcore: bool | None) -> dict[str, Any]:
        settings: dict[str, Any] = {
            spec.fields["enabled"]: spec.enabled,
            spec.fields["username"]: username,
            spec.fields["token"]: token,
        }
        if hardcore is not None and spec.supports_hardcore:
            settings[spec.fields["hardcore"]] = spec.enabled if hardcore else spec.disabled
        return settings

    def login(self, emulator_id: str, username: str, token: str, *,
              hardcore: bool | None = None, dry_run: bool = False,
              verify: bool = False) -> dict[str, Any]:
        emulator = self.catalog.find_emulator(emulator_id)
        if emulator is None:
            raise EmuError("EMULATOR_NOT_FOUND", f"unknown emulator '{emulator_id}'", http_status=404)
        spec = spec_for(emulator)
        if spec is None:
            raise EmuError(
                "CHEEVOS_UNSUPPORTED",
                f"EmuLibrary has no verified RetroAchievements settings for {emulator.name}",
                http_status=409,
            )
        user = _check_field("username", username)
        key = _check_field("token", token)
        profile = verify_account(user, key) if verify else None
        result = self._write(emulator, spec, self._settings(spec, user, key, hardcore), dry_run=dry_run)
        result["account"] = {"username": user, "verified": bool(profile), "profile": profile}
        return result

    def login_all(self, username: str, token: str, *, hardcore: bool | None = None,
                  dry_run: bool = False, verify: bool = False) -> dict[str, Any]:
        """One account, written into every installed emulator that can hold it."""
        user = _check_field("username", username)
        key = _check_field("token", token)
        profile = verify_account(user, key) if verify else None
        results: list[dict[str, Any]] = []
        for emulator in self.catalog.emulators.values():
            spec = spec_for(emulator)
            if spec is None or not self._installed(emulator):
                continue
            try:
                results.append(self._write(emulator, spec, self._settings(spec, user, key, hardcore),
                                           dry_run=dry_run))
            except EmuError as exc:
                results.append({
                    "emulator": emulator.id, "name": emulator.name, "action": "error",
                    "error": exc.message, "status": exc.status(),
                })
        return {
            "account": {"username": user, "verified": bool(profile), "profile": profile},
            "results": results,
            "written": sum(1 for row in results if row.get("action") == "written"),
            "would_write": sum(1 for row in results if row.get("action") == "would_write"),
            "unchanged": sum(1 for row in results if row.get("action") == "unchanged"),
            "errors": sum(1 for row in results if row.get("action") == "error"),
            "dry_run": dry_run,
            "at": utc_now(),
        }

    def logout(self, emulator_id: str, *, dry_run: bool = False) -> dict[str, Any]:
        emulator = self.catalog.find_emulator(emulator_id)
        if emulator is None:
            raise EmuError("EMULATOR_NOT_FOUND", f"unknown emulator '{emulator_id}'", http_status=404)
        spec = spec_for(emulator)
        if spec is None:
            raise EmuError(
                "CHEEVOS_UNSUPPORTED",
                f"EmuLibrary has no verified RetroAchievements settings for {emulator.name}",
                http_status=409,
            )
        settings: dict[str, Any] = {
            spec.fields["enabled"]: spec.disabled,
            spec.fields["username"]: "",
            spec.fields["token"]: "",
        }
        if spec.supports_hardcore:
            settings[spec.fields["hardcore"]] = spec.disabled
        return self._write(emulator, spec, settings, dry_run=dry_run)
