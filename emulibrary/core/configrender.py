from __future__ import annotations

import difflib
import json
import os
import re
from pathlib import Path
from typing import Any

from emulibrary.core.catalog import Catalog, ConfigTargetSpec, EmulatorSpec, os_spec_matches
from emulibrary.core.detect import Environment
from emulibrary.core.errors import EmuError
from emulibrary.core.osinfo import OsTarget
from emulibrary.core.util import atomic_write_text, backup_path, sha256_bytes, utc_now


def _format_ini(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "True" if value else "False"
    return str(value)


def _format_cfg(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _find_section(lines: list[str], section: str) -> tuple[int | None, int]:
    target = f"[{section}]"
    start = None
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped == target:
            start = index
            break
    if start is None:
        return None, -1
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if re.match(r"^\s*\[[^\]]+\]\s*$", lines[index]):
            end = index
            break
    return start, end


def merge_ini_text(existing: str | None, settings: dict[str, dict[str, Any]]) -> str:
    lines = (existing or "").splitlines()
    for section, values in settings.items():
        start, end = _find_section(lines, section)
        if start is None:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(f"[{section}]")
            start = len(lines) - 1
            end = len(lines)
        for key, value in values.items():
            formatted = _format_ini(value)
            pattern = re.compile(rf"^(\s*){re.escape(key)}\s*=")
            found = None
            for index in range(start + 1, end):
                if pattern.match(lines[index]):
                    found = index
                    break
            if formatted is None:
                if found is not None:
                    del lines[found]
                    end -= 1
                continue
            new_line = f"{key} = {formatted}"
            if found is not None:
                lines[found] = new_line
            else:
                insert_at = end
                while insert_at > start + 1 and not lines[insert_at - 1].strip():
                    insert_at -= 1
                lines.insert(insert_at, new_line)
                end += 1
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + "\n"


def merge_cfg_text(existing: str | None, settings: dict[str, Any]) -> str:
    lines = (existing or "").splitlines()
    for key, value in settings.items():
        formatted = _format_cfg(value)
        pattern = re.compile(rf"^(\s*){re.escape(key)}\s*=")
        found = None
        for index, line in enumerate(lines):
            if pattern.match(line):
                found = index
                break
        if formatted is None:
            if found is not None:
                del lines[found]
            continue
        new_line = f"{key} = {formatted}"
        if found is not None:
            lines[found] = new_line
        else:
            lines.append(new_line)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + "\n"


def _deep_merge(base: Any, patch: Any) -> Any:
    if isinstance(base, dict) and isinstance(patch, dict):
        out = dict(base)
        for key, value in patch.items():
            if value is None:
                out.pop(key, None)
            else:
                out[key] = _deep_merge(out.get(key), value)
        return out
    return patch


def merge_json_text(existing: str | None, settings: dict[str, Any]) -> tuple[str, str | None]:
    base: Any = {}
    warning = None
    if existing:
        try:
            base = json.loads(existing)
        except ValueError:
            warning = "existing JSON could not be parsed; the new config replaces it"
            base = {}
    merged = _deep_merge(base, settings)
    return json.dumps(merged, indent=2, ensure_ascii=False) + "\n", warning


def render_text(fmt: str, existing: str | None, settings: dict[str, Any]) -> tuple[str, str | None]:
    if fmt == "ini":
        return merge_ini_text(existing, settings), None
    if fmt == "cfg":
        return merge_cfg_text(existing, settings), None
    if fmt == "json":
        return merge_json_text(existing, settings)
    raise EmuError("CONFIG_FORMAT_UNSUPPORTED", f"unsupported config format {fmt}", http_status=500)


def _config_target_os(emulator: EmulatorSpec, config: dict[str, Any]) -> OsTarget | None:
    spec = config.get("os") or {}
    families = spec.get("families") or ([spec.get("family")] if spec.get("family") else [])
    distros = spec.get("distros") or ([spec.get("distro")] if spec.get("distro") else [])
    versions = spec.get("versions") or ([spec.get("version")] if spec.get("version") else [])
    return OsTarget(
        family=str(families[0]) if families else "unknown",
        distro=str(distros[0]) if distros else None,
        version=str(versions[0]) if versions else None,
    )


def resolve_target(target: ConfigTargetSpec, emulator: EmulatorSpec,
                   env: Environment, target_os: OsTarget | None = None) -> dict[str, Any]:
    paths = target.paths
    os_family = (target_os.family if target_os else env.os.family)
    key = None
    if os_family == "linux":
        flatpak_installed = bool(emulator.flatpak_app_id and emulator.flatpak_app_id in env.flatpak_apps)
        # SteamOS is Flatpak-first even when this preview is being rendered on a
        # non-Deck Linux host that has no Flatpak app installed yet.
        prefer_flatpak = flatpak_installed or bool(target_os and target_os.distro == "steamos")
        if prefer_flatpak and "linux-flatpak" in paths:
            key = "linux-flatpak"
        elif "linux-native" in paths:
            key = "linux-native"
        elif "linux-emudeck" in paths and env.path_ctx.emudeck.detected:
            key = "linux-emudeck"
        elif "linux-flatpak" in paths:
            key = "linux-flatpak"
    elif os_family == "windows":
        key = "windows" if "windows" in paths else None
    elif os_family == "macos":
        key = "macos" if "macos" in paths else None
    if key is None:
        return {
            "target": target.id,
            "format": target.format,
            "strategy": target.strategy,
            "path_key": None,
            "path": None,
            "path_display": None,
            "resolved": False,
            "exists": False,
            "writable": False,
            "error": f"no path is registered for {os_family}",
        }
    template = paths[key]
    if os_family == "linux" and env.os.family != "linux":
        return {
            "target": target.id,
            "format": target.format,
            "strategy": target.strategy,
            "path_key": key,
            "template": template,
            "path": None,
            "path_display": None,
            "resolved": False,
            "exists": False,
            "writable": False,
            "error": "Linux paths are not local to this host",
        }
    if os_family == "linux":
        path, missing = env.path_ctx.expand(template, app_id=emulator.flatpak_app_id)
        if path is None:
            return {
                "target": target.id,
                "format": target.format,
                "strategy": target.strategy,
                "path_key": key,
                "template": template,
                "path": None,
                "path_display": None,
                "resolved": False,
                "exists": False,
                "writable": False,
                "error": "unresolved path variables: " + ", ".join(missing),
                "missing_vars": missing,
            }
        return {
            "target": target.id,
            "format": target.format,
            "strategy": target.strategy,
            "path_key": key,
            "template": template,
            "path": str(path),
            "path_display": str(path),
            "resolved": True,
            "exists": path.is_file(),
            "writable": path.is_file() and os.access(path, os.W_OK) or (not path.exists() and os.access(path.parent, os.W_OK)),
        }
    display, remaining = env.path_ctx.foreign_path(template, os_family)
    return {
        "target": target.id,
        "format": target.format,
        "strategy": target.strategy,
        "path_key": key,
        "template": template,
        "path": display,
        "path_display": display,
        "resolved": False,
        "exists": False,
        "writable": False,
        "error": ("unresolved path variables: " + ", ".join(remaining)) if remaining else "path is not local to this host",
        "missing_vars": remaining,
    }


def render_config(config: dict[str, Any], catalog: Catalog, env: Environment,
                  *, include_content: bool = True, include_diff: bool = True) -> dict[str, Any]:
    emulator = catalog.emulators.get(config.get("emulator", ""))
    if not emulator:
        raise EmuError("CONFIG_EMULATOR_UNKNOWN", f"configuration references unknown emulator {config.get('emulator')}", http_status=500)
    os_spec = config.get("os") or {}
    config_os = _config_target_os(emulator, config)
    matches_host = os_spec_matches(os_spec, env.os)
    device_match = not config.get("device") or config.get("device") == env.device.device_id
    warnings: list[str] = []
    if not matches_host:
        warnings.append(f"this config targets {_os_label(os_spec)}, not the host OS {env.os.canonical}")
    if not device_match:
        warnings.append(f"this config targets device {config.get('device')}, not {env.device.device_id}")
    files = []
    for entry in (config.get("settings") or {}).get("files", []):
        target = emulator.config_targets.get(entry.get("target"))
        if not target:
            files.append({
                "target": entry.get("target"),
                "error": "target is not registered for this emulator",
                "rendered": None,
            })
            continue
        resolved = resolve_target(target, emulator, env, target_os=config_os)
        existing_text = None
        if resolved["resolved"] and resolved["path"]:
            candidate = Path(resolved["path"])
            if candidate.is_file():
                try:
                    existing_text = candidate.read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    warnings.append(f"could not read {candidate}: {exc}")
        rendered, render_warning = render_text(target.format, existing_text, entry.get("settings") or {})
        if render_warning:
            warnings.append(f"{target.name or target.id}: {render_warning}")
        changed = existing_text is None or rendered != existing_text
        diff = None
        if include_diff and existing_text is not None and changed:
            diff_lines = list(difflib.unified_diff(
                existing_text.splitlines(), rendered.splitlines(),
                fromfile="existing", tofile="rendered", lineterm="",
            ))
            diff = "\n".join(diff_lines[:500])
            if len(diff_lines) > 500:
                diff += "\n... diff truncated ..."
        item = {
            "target": target.id,
            "name": target.name or target.id,
            "format": target.format,
            "strategy": target.strategy,
            "settings": entry.get("settings") or {},
            "path": resolved["path"],
            "path_display": resolved["path_display"],
            "path_key": resolved["path_key"],
            "resolved": resolved["resolved"],
            "exists": resolved["exists"],
            "changed": changed,
            "diff": diff,
            "error": resolved.get("error"),
            "missing_vars": resolved.get("missing_vars", []),
        }
        if include_content:
            item["rendered"] = rendered
        files.append(item)
    return {
        "config": {
            "id": config.get("id"),
            "slug": config.get("slug"),
            "name": config.get("name"),
            "emulator": emulator.id,
            "emulator_name": emulator.name,
            "platforms": config.get("platforms", []),
            "os": os_spec,
            "os_label": _os_label(os_spec),
            "device": config.get("device"),
            "author": config.get("author"),
            "license": config.get("license"),
            "tested": config.get("tested"),
            "tags": config.get("tags", []),
            "status": config.get("status"),
            "description": config.get("description"),
            "version": config.get("version", 1),
        },
        "host": {
            "os": env.os.to_dict(),
            "device": env.device.device_id,
        },
        "matches_host": matches_host,
        "device_match": device_match,
        "applicable_on_this_host": matches_host and device_match,
        "files": files,
        "warnings": warnings,
        "generated_at": utc_now(),
    }


def apply_config(config: dict[str, Any], catalog: Catalog, env: Environment,
                 *, dry_run: bool = True, backup: bool = True,
                 create_dirs: bool = True, force: bool = False) -> dict[str, Any]:
    rendered = render_config(config, catalog, env, include_content=True, include_diff=True)
    if not rendered["matches_host"] and not force:
        raise EmuError(
            "CONFIG_OS_MISMATCH",
            f"configuration targets {rendered['config']['os_label']} but this host is {env.os.canonical}",
            http_status=409,
            remediation="Pass force=true only to render, not to apply on this host.",
        )
    if not rendered["device_match"] and not force:
        raise EmuError(
            "CONFIG_DEVICE_MISMATCH",
            f"configuration targets device {config.get('device')} but this host is {env.device.device_id}",
            http_status=409,
            remediation="Pass force=true to apply a config curated for a different device.",
        )
    results = []
    ok = True
    for item in rendered["files"]:
        status: dict[str, Any] = {
            "target": item["target"],
            "name": item.get("name"),
            "path": item.get("path"),
            "changed": item.get("changed"),
            "action": "noop",
            "error": item.get("error"),
        }
        if item.get("error") and not item.get("resolved"):
            status["action"] = "error"
            status["error"] = item["error"]
            ok = False
            results.append(status)
            continue
        if item.get("rendered") is None:
            status["action"] = "error"
            status["error"] = "renderer produced no content"
            ok = False
            results.append(status)
            continue
        if not item.get("changed"):
            status["action"] = "unchanged"
            results.append(status)
            continue
        if dry_run:
            status["action"] = "would_write"
            status["bytes"] = len(item["rendered"].encode("utf-8"))
            results.append(status)
            continue
        target_path = Path(item["path"])
        if not target_path.parent.exists():
            if not create_dirs:
                status["action"] = "error"
                status["error"] = f"parent directory does not exist: {target_path.parent}"
                ok = False
                results.append(status)
                continue
            target_path.parent.mkdir(parents=True, exist_ok=True)
        backup_info = None
        if target_path.exists() and backup:
            backup_info = backup_path(target_path, env.path_ctx.state_home / "emulibrary" / "backups", reason="config apply")
        mode = 0o644
        if target_path.exists():
            try:
                mode = target_path.stat().st_mode & 0o777
            except OSError:
                pass
        atomic_write_text(target_path, item["rendered"], mode=mode)
        status.update({
            "action": "written",
            "bytes": len(item["rendered"].encode("utf-8")),
            "sha256": sha256_bytes(item["rendered"].encode("utf-8")),
            "backup": backup_info,
        })
        results.append(status)
    summary = {
        "files": len(results),
        "written": sum(1 for r in results if r["action"] == "written"),
        "would_write": sum(1 for r in results if r["action"] == "would_write"),
        "unchanged": sum(1 for r in results if r["action"] == "unchanged"),
        "errors": sum(1 for r in results if r["action"] == "error"),
    }
    return {
        "config": rendered["config"],
        "dry_run": dry_run,
        "ok": ok and summary["errors"] == 0,
        "summary": summary,
        "files": results,
        "warnings": rendered["warnings"],
        "applied_at": utc_now(),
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
