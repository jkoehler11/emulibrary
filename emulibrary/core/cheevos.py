"""RetroAchievements sign-in for the emulators that keep it in their own settings.

There is no single place a RetroAchievements account lives: each emulator reads its
own config file and each names the fields differently.  The catalogue says where
that file is (``config_targets``); a ``retroachievements`` block on an emulator
says which keys in it hold the account.  This module reads those blocks and writes
the account through the same merge-and-backup path a named config uses, so a
login changes the account keys and nothing else.

Emulators sign in with the **Connect API login token**, not the Web API key: they
trade the username and password for a token at ``dorequest.php?r=login2`` and keep
the token that call returns.  The password is used once here and is never written
to an emulator's settings.  PCSX2 and PPSSPP keep that token in a separate secret
file beside their ini, and Dolphin keeps its own ``RetroAchievements.ini`` rather
than the main ``Dolphin.ini``; the catalogue names those stores too.

Only emulators with a documented, verified block are offered.  An emulator whose
settings are not known here is reported as unsupported rather than guessed at.
"""

from __future__ import annotations

import hashlib
import json
import platform
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from emulibrary import __version__
from emulibrary.core import tokenbox
from emulibrary.core.catalog import Catalog, ConfigTargetSpec, EmulatorSpec
from emulibrary.core.configrender import merge_cfg_text, merge_ini_text, resolve_target
from emulibrary.core.detect import Environment, detect_emulator
from emulibrary.core.errors import EmuError
from emulibrary.core.util import atomic_write_text, backup_path, utc_now

META_KEY = "retroachievements"
CONNECT_URL = "https://retroachievements.org/dorequest.php"
USER_AGENT = f"EmuLibrary/{__version__} ({platform.system()} {platform.machine()})"
VERIFY_TIMEOUT = 12
MAX_FIELD = 200

ROLES = ("username", "token", "enabled", "hardcore")

# Emulators that keep the login token encrypted in their own settings file.  The
# catalogue names the cipher; the writer below is what turns the Connect API
# token into the exact bytes that emulator reads back.
TOKEN_CIPHERS = {
    "duckstation": tokenbox.duckstation_token,
}


@dataclass
class CheevosSpec:
    target: ConfigTargetSpec
    section: str | None
    fields: dict[str, str]
    enabled: Any
    disabled: Any
    source: str
    token_store: dict[str, str] = field(default_factory=dict)
    # RetroArch is one emulator with a core per platform, and achievements only
    # work in cores that expose the game's memory: ``cores`` maps a platform to
    # the libretro cores RetroAchievements lists as supported for it.
    cores: dict[str, list[str]] = field(default_factory=dict)
    token_cipher: str = ""
    note: str = ""

    @property
    def supports_hardcore(self) -> bool:
        return "hardcore" in self.fields


def _token_store(raw: Any) -> dict[str, str] | None:
    """A secret file beside the target's config, or None when there is none."""
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("file") or "").strip()
    section = str(raw.get("section") or "").strip()
    key = str(raw.get("key") or "").strip()
    if not name or Path(name).is_absolute() or Path(name).name != name:
        return None
    if section and not key:
        return None
    return {"file": name, "section": section, "key": key}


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
    if "token_store" in raw and _token_store(raw.get("token_store")) is None:
        return None
    cipher = str(raw.get("token_cipher") or "").strip()
    if cipher and cipher not in TOKEN_CIPHERS:
        return None
    cores: dict[str, list[str]] = {}
    raw_cores = raw.get("cores")
    if isinstance(raw_cores, dict):
        for platform_id, values in raw_cores.items():
            if not isinstance(values, list):
                continue
            known = [str(value) for value in values if str(value).strip()]
            if known:
                cores[str(platform_id)] = known
    return CheevosSpec(
        target=target,
        section=(str(raw["section"]) if raw.get("section") else None),
        fields=fields,
        enabled=raw.get("enabled", True),
        disabled=raw.get("disabled", False),
        source=str(raw.get("source") or ""),
        token_store=_token_store(raw.get("token_store")) or {},
        cores=cores,
        token_cipher=cipher,
        note=str(raw.get("note") or ""),
    )


def _support(emulator: EmulatorSpec, spec: CheevosSpec, platform: str,
             core: str = "") -> dict[str, Any]:
    """Whether one emulator can report RetroAchievements for one platform.

    A standalone emulator either supports the platform or does not.  RetroArch
    is the exception: support lives in the libretro core, so the catalogue lists
    the cores RetroAchievements supports for each platform and an unknown core
    is reported unsupported rather than assumed to work.
    """
    if platform and platform not in emulator.platforms:
        return {"platform": platform, "supported": False, "cores": [], "core": "",
                "reason": f"{emulator.name} does not play {platform}."}
    if not spec.cores:
        return {"platform": platform, "supported": True, "cores": [], "core": "",
                "reason": ""}
    cores = list(spec.cores.get(platform) or [])
    if not cores:
        return {"platform": platform, "supported": False, "cores": [], "core": "",
                "reason": f"RetroArch has no RetroAchievements-capable core for {platform}."}
    wanted = str(core or "").strip()
    if wanted and wanted not in cores:
        return {"platform": platform, "supported": False, "cores": cores, "core": wanted,
                "reason": f"RetroArch's {wanted} core is not on RetroAchievements' supported "
                          f"list for {platform}."}
    return {"platform": platform, "supported": True, "cores": cores, "core": wanted,
            "reason": ""}


def _writable(spec: CheevosSpec, read_only: bool) -> tuple[bool, str]:
    """Whether this install can write the account, and why not when it cannot."""
    if read_only:
        return False, "EmuLibrary is running read-only."
    if spec.token_cipher == "duckstation" and not tokenbox.machine_key():
        return False, ("DuckStation encrypts its login token with this machine's identifier, "
                       "and that identifier cannot be read here. Sign in inside DuckStation.")
    return True, ""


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


def _check_field(name: str, value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise EmuError("CHEEVOS_FIELD_EMPTY", f"{name} is required", http_status=400)
    if len(text) > MAX_FIELD or any(ch in text for ch in "\r\n\t") or re.search(r"[\x00-\x1f]", text):
        raise EmuError("CHEEVOS_FIELD_INVALID", f"{name} contains characters an emulator would not read",
                       http_status=400)
    return text


def _server_message(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    text = str(data.get("Error") or data.get("error") or "").strip()
    text = " ".join(text.split())
    return text[:300]


def _json_or_none(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def _login2(params: dict[str, str], *, timeout: int = VERIFY_TIMEOUT) -> dict[str, Any]:
    """POST to the Connect API and return the account it names.

    ``params`` is ``r=login2`` with either a password (``p``) or an existing
    login token (``t``); both forms return a fresh token to store.
    """
    request = urllib.request.Request(
        CONNECT_URL,
        data=urllib.parse.urlencode(params).encode("utf-8"),
        method="POST",
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", "replace")
            status = response.status
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        status = exc.code
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise EmuError(
            "CHEEVOS_UNREACHABLE",
            f"retroachievements.org could not be reached ({type(exc).__name__})",
            http_status=502,
            remediation="Check this machine's internet access and try again.",
        ) from None

    data = _json_or_none(body)
    if status != 200 or not isinstance(data, dict) or not _is_true(data.get("Success")):
        message = _server_message(data) or f"retroachievements.org rejected the sign-in (HTTP {status})"
        raise EmuError(
            "CHEEVOS_LOGIN_REJECTED",
            message,
            http_status=401 if status in (401, 403) else 502,
            remediation="Check the RetroAchievements username and password, then try again. "
                        "The Web API key is not a login token.",
        )

    user = str(data.get("User") or "").strip()
    token = str(data.get("Token") or "").strip()
    if not user or not token:
        raise EmuError(
            "CHEEVOS_BAD_RESPONSE",
            "retroachievements.org returned no login token",
            http_status=502,
        )
    return {
        "username": user,
        "token": token,
        "profile": {
            "points": data.get("Score"),
            "softcore_points": data.get("SoftcoreScore"),
            "messages": data.get("Messages"),
            "account_type": data.get("AccountType"),
        },
    }


def connect_account(username: str, password: str, *, timeout: int = VERIFY_TIMEOUT) -> dict[str, Any]:
    """Trade a username and password for a Connect API login token.

    The password is sent to retroachievements.org once and is not returned or
    stored anywhere; callers that want to avoid asking again keep ``token``.
    """
    user = _check_field("username", username)
    secret = _check_field("password", password)
    return _login2({"r": "login2", "u": user, "p": secret}, timeout=timeout)


def verify_token(username: str, token: str, *, timeout: int = VERIFY_TIMEOUT) -> dict[str, Any]:
    """Validate an existing login token and exchange it for a fresh one."""
    user = _check_field("username", username)
    secret = _check_field("login token", token)
    return _login2({"r": "login2", "u": user, "t": secret}, timeout=timeout)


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

    def _read_store(self, target: Path, store: dict[str, str]) -> str:
        path = target.parent / store["file"]
        if not path.is_file():
            return ""
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        if store.get("section"):
            values = _read_ini(text, store["section"], [store["key"]])
            return values.get(store["key"], "")
        return text.strip()

    def _read(self, resolved: dict[str, Any], spec: CheevosSpec) -> dict[str, str]:
        path = Path(resolved["path"]) if resolved.get("path") else None
        values: dict[str, str] = {}
        if path and path.is_file():
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            values = read_values(text, spec.target.format, spec.section, list(spec.fields.values()))
        if path and spec.token_store:
            stored = self._read_store(path, spec.token_store)
            if stored:
                values[spec.fields["token"]] = stored
        return values

    def _row(self, emulator: EmulatorSpec, spec: CheevosSpec) -> dict[str, Any]:
        resolved = self._resolve(emulator, spec)
        values = self._read(resolved, spec)
        username = values.get(spec.fields["username"], "")
        token = values.get(spec.fields["token"], "")
        enabled = _is_true(values.get(spec.fields["enabled"], ""))
        hardcore = values.get(spec.fields.get("hardcore", "")) if spec.supports_hardcore else ""
        writable, write_reason = _writable(spec, self.read_only)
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
            # What the game page needs to answer "will this session earn anything?"
            # for the platform and, for RetroArch, the exact core that will run it.
            "writable": writable,
            "write_reason": write_reason,
            "note": spec.note,
            "platforms": {
                str(platform): _support(emulator, spec, str(platform))
                for platform in emulator.platforms
            },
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
            raw = emulator.raw.get(META_KEY)
            known = isinstance(raw, dict) and raw.get("supported") is False
            unsupported.append({
                "emulator": emulator.id,
                "name": emulator.name,
                "reason": (str(raw.get("reason") or "").strip() if known else "")
                          or "EmuLibrary has no verified RetroAchievements settings for this emulator.",
                "source": str(raw.get("source") or "") if isinstance(raw, dict) else "",
                "verified": known,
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
    def _write_one(self, path: Path, rendered: str, existing: str, *, dry_run: bool,
                   default_mode: int, delete_when_empty: bool = False,
                   force_mode: bool = False) -> dict[str, Any]:
        changed = rendered != existing
        entry: dict[str, Any] = {"path": str(path), "changed": changed}
        if not changed:
            entry["action"] = "unchanged"
            return entry
        if delete_when_empty and not rendered:
            if dry_run:
                entry["action"] = "would_remove"
                return entry
            backup = None
            if path.is_file():
                backup = backup_path(path, self.backups_root, reason="retroachievements")
                path.unlink()
            entry.update({"action": "removed", "backup": backup})
            return entry
        if dry_run:
            entry["action"] = "would_write"
            return entry
        backup = None
        mode = default_mode
        if path.is_file():
            if not force_mode:
                try:
                    mode = path.stat().st_mode & 0o777
                except OSError:
                    pass
            backup = backup_path(path, self.backups_root, reason="retroachievements")
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, rendered, mode=mode)
        entry.update({"action": "written", "backup": backup,
                      "sha256": hashlib.sha256(rendered.encode()).hexdigest()})
        return entry

    def _write(self, emulator: EmulatorSpec, spec: CheevosSpec, settings: dict[str, Any], *,
               token: str, dry_run: bool) -> dict[str, Any]:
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

        writes = [self._write_one(path, rendered, existing, dry_run=dry_run, default_mode=0o644)]
        if spec.token_store:
            store_path = path.parent / spec.token_store["file"]
            store_existing = (store_path.read_text(encoding="utf-8", errors="replace")
                              if store_path.is_file() else "")
            section = spec.token_store.get("section")
            if section:
                store_rendered = merge_ini_text(store_existing,
                                                {section: {spec.token_store["key"]: token}})
            else:
                store_rendered = token
            writes.append(self._write_one(
                store_path, store_rendered, store_existing, dry_run=dry_run,
                default_mode=0o600, delete_when_empty=not section, force_mode=True,
            ))

        changed = any(entry["changed"] for entry in writes)
        result: dict[str, Any] = {
            "emulator": emulator.id,
            "name": emulator.name,
            "target": spec.target.id,
            "path": str(path),
            "changed": changed,
            "dry_run": dry_run,
            "settings": {key: ("***" if key == spec.fields["token"] else value)
                         for key, value in settings.items()},
            "writes": writes,
        }
        if not changed:
            result["action"] = "unchanged"
        elif dry_run:
            result["action"] = "would_write"
        else:
            result["action"] = "written"
            result["backup"] = writes[0].get("backup")
            result["sha256"] = writes[0].get("sha256")
        return result

    def _token_value(self, spec: CheevosSpec, username: str, token: str) -> str:
        """The value the emulator reads for this token, encrypted when it asks."""
        if not token:
            return ""
        cipher = TOKEN_CIPHERS.get(spec.token_cipher)
        if cipher is None:
            return token
        try:
            return cipher(token, username)
        except ValueError as exc:
            raise EmuError(
                "CHEEVOS_TOKEN_CIPHER",
                str(exc),
                http_status=409,
                remediation="Sign in inside the emulator once, or run it on the machine "
                            "whose settings it reads.",
            ) from None

    def _settings(self, spec: CheevosSpec, username: str, token: str,
                  hardcore: bool | None) -> dict[str, Any]:
        settings: dict[str, Any] = {
            spec.fields["enabled"]: spec.enabled,
            spec.fields["username"]: username,
            spec.fields["token"]: self._token_value(spec, username, token),
        }
        if hardcore is not None and spec.supports_hardcore:
            settings[spec.fields["hardcore"]] = spec.enabled if hardcore else spec.disabled
        return settings

    # -- Connect API ---------------------------------------------------------
    def connect(self, username: str, password: str, *, timeout: int = VERIFY_TIMEOUT) -> dict[str, Any]:
        """Trade a username and password for a login token; nothing is written."""
        return connect_account(username, password, timeout=timeout)

    def verify(self, username: str, token: str, *, timeout: int = VERIFY_TIMEOUT) -> dict[str, Any]:
        """Validate an existing login token and return a fresh one; nothing is written."""
        return verify_token(username, token, timeout=timeout)

    # -- login / logout ------------------------------------------------------
    def platform_support(self, emulator_id: str, platform: str, core: str = "") -> dict[str, Any]:
        """Whether one emulator can report RetroAchievements for one platform."""
        emulator = self.catalog.find_emulator(emulator_id)
        if emulator is None:
            raise EmuError("EMULATOR_NOT_FOUND", f"unknown emulator '{emulator_id}'", http_status=404)
        spec = spec_for(emulator)
        if spec is None:
            raw = emulator.raw.get(META_KEY)
            reason = ""
            if isinstance(raw, dict) and raw.get("supported") is False:
                reason = str(raw.get("reason") or "").strip()
            return {
                "emulator": emulator.id, "name": emulator.name, "platform": platform,
                "supported": False, "cores": [], "core": str(core or ""),
                "reason": reason or "EmuLibrary has no verified RetroAchievements settings "
                                    "for this emulator.",
            }
        result = _support(emulator, spec, platform, core)
        result.update({"emulator": emulator.id, "name": emulator.name})
        return result

    def login(self, emulator_id: str, username: str, token: str, *,
              hardcore: bool | None = None, dry_run: bool = False,
              verify: bool = False) -> dict[str, Any]:
        """Write a Connect API login token into one emulator.

        ``token`` is the value returned by :meth:`connect` (or by an emulator's
        own login), never the Web API key.  With ``verify=True`` it is checked
        against retroachievements.org first and the refreshed token is written.
        """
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
        secret = _check_field("login token", token)
        profile = None
        if verify:
            account = verify_token(user, secret)
            user, secret, profile = account["username"], account["token"], account["profile"]
        result = self._write(emulator, spec, self._settings(spec, user, secret, hardcore),
                             token=secret, dry_run=dry_run)
        result["account"] = {"username": user, "profile": profile}
        return result

    def login_all(self, username: str, token: str, *, hardcore: bool | None = None,
                  dry_run: bool = False, verify: bool = False) -> dict[str, Any]:
        """One account, written into every installed emulator that can hold it."""
        user = _check_field("username", username)
        secret = _check_field("login token", token)
        profile = None
        if verify:
            account = verify_token(user, secret)
            user, secret, profile = account["username"], account["token"], account["profile"]
        results: list[dict[str, Any]] = []
        for emulator in self.catalog.emulators.values():
            spec = spec_for(emulator)
            if spec is None or not self._installed(emulator):
                continue
            try:
                results.append(self._write(emulator, spec, self._settings(spec, user, secret, hardcore),
                                           token=secret, dry_run=dry_run))
            except EmuError as exc:
                results.append({
                    "emulator": emulator.id, "name": emulator.name, "action": "error",
                    "error": exc.message, "status": exc.status(),
                })
        return {
            "account": {"username": user, "profile": profile},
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
        return self._write(emulator, spec, settings, token="", dry_run=dry_run)
