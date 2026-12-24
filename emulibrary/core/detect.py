from __future__ import annotations

import fnmatch
import os
import plistlib
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from emulibrary.core.catalog import Catalog, EmulatorSpec, InstallMethodSpec, android_methods, runs_on
from emulibrary.core.osinfo import OsTarget, host_os_known, load_os_catalog
from emulibrary.core.paths import PathContext
from emulibrary.core.util import CmdResult, run, runtime_path, utc_now, which

TOOL_COMMANDS = ["flatpak", "pacman", "apt-get", "apt", "dnf", "zypper", "nix", "brew", "winget", "sudo"]
# A tool's --version cannot change while the binary sits still, and the
# environment snapshot is rebuilt on a 10 s timer: probing every time spawned a
# process per tool per refresh.  Keyed by (tool, path, mtime) so an upgraded
# tool is asked again.
_TOOL_VERSIONS: dict[tuple[str, str, int], str] = {}
DMI_ROOT = Path("/sys/devices/virtual/dmi/id")
# A Raspberry Pi has no SMBIOS at all: /sys/devices/virtual/dmi/id does not exist,
# and the model string lives in the device tree instead.
DEVICE_TREE_MODEL = Path("/proc/device-tree/model")
DMI_FALLBACK = Path("/sys/class/dmi/id")


@dataclass
class DeviceInfo:
    device_id: str
    label: str
    os_family: str
    detected: bool
    confidence: str
    evidence: dict[str, Any]
    display: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.device_id,
            "label": self.label,
            "os_family": self.os_family,
            "detected": self.detected,
            "confidence": self.confidence,
            "evidence": self.evidence,
            "display": self.display,
            "notes": self.notes,
        }


@dataclass
class EmulatorStatus:
    emulator_id: str
    installed: bool
    install_state: str
    installs: list[dict[str, Any]]
    binaries: list[dict[str, Any]]
    emudeck: dict[str, Any] | None
    preferred_variant: str | None
    methods: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.emulator_id,
            "installed": self.installed,
            "install_state": self.install_state,
            "installs": self.installs,
            "binaries": self.binaries,
            "emudeck": self.emudeck,
            "preferred_variant": self.preferred_variant,
            "install_methods": self.methods,
        }


class Environment:
    def __init__(self, os_target: OsTarget, device: DeviceInfo, path_ctx: PathContext,
                 tools: dict[str, dict[str, Any]], flatpak_apps: dict[str, dict[str, Any]],
                 flatpak_remotes: list[dict[str, Any]], os_known: bool,
                 warnings: list[str] | None = None, path_env: str | None = None,
                 android_packages: dict[str, str] | None = None):
        self.os = os_target
        # Android: installed package -> where that was learned.  None off Android.
        self.android_packages = android_packages
        self.device = device
        self.path_ctx = path_ctx
        self.tools = tools
        self.flatpak_apps = flatpak_apps
        self.flatpak_remotes = flatpak_remotes
        self.os_known = os_known
        self.warnings = warnings or []
        self.path_env = runtime_path(path_ctx.home, path_env)
        self.generated_at = utc_now()

    def tool(self, name: str) -> dict[str, Any]:
        return self.tools.get(name, {"available": False, "path": None, "version": None})

    def to_dict(self) -> dict[str, Any]:
        return {
            "os": self.os.to_dict(),
            "os_known": self.os_known,
            "device": self.device.to_dict(),
            "tools": self.tools,
            "flatpak": {
                "available": self.tool("flatpak")["available"],
                "apps": self.flatpak_apps,
                "remotes": self.flatpak_remotes,
            },
            "emudeck": self.path_ctx.emudeck.to_dict(),
            "android": None if self.android_packages is None else {
                "api_level": self.os.api_level,
                "packages": sorted(self.android_packages),
            },
            "paths": self.path_ctx.describe(),
            "warnings": self.warnings,
            "generated_at": self.generated_at,
        }


def _read_first(paths: list[Path]) -> str | None:
    for path in paths:
        try:
            value = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if value:
            return value
    return None


def detect_device(catalog: Catalog, os_target: OsTarget, dmi_root: Path | None = None,
                  device_tree: Path | None = None) -> DeviceInfo:
    root = Path(dmi_root) if dmi_root else (DMI_ROOT if DMI_ROOT.exists() else DMI_FALLBACK)
    evidence: dict[str, Any] = {}
    for key, filename in (
        ("product_name", "product_name"),
        ("sys_vendor", "sys_vendor"),
        ("board_name", "board_name"),
        ("product_version", "product_version"),
        ("bios_version", "bios_version"),
    ):
        value = _read_first([root / filename, root / "device" / filename])
        if value:
            evidence[key] = value

    # No DMI (a Pi, and other ARM boards): the device tree carries the model, and
    # that is what a catalogue entry matches on.
    if not evidence.get("product_name"):
        model_path = Path(device_tree) if device_tree else DEVICE_TREE_MODEL
        try:
            model = model_path.read_text(encoding="utf-8", errors="replace").strip().strip("\x00").strip()
        except OSError:
            model = ""
        if model:
            evidence["device_tree_model"] = model
            evidence["product_name"] = model
    if os_target.family == "android":
        evidence.update({"product_name": os_target.model, "sys_vendor": os_target.maker,
                         "android_device": os_target.device})

    matched = None
    for device in catalog.devices.values():
        if device.os_family != os_target.family:
            continue
        spec = device.match or {}
        ok = True
        if spec.get("dmi_vendor"):
            # The vendor is checked against the model too: a device tree has no
            # separate vendor field, and "Raspberry Pi" is in the model string.
            haystack = f"{evidence.get('sys_vendor', '')} {evidence.get('product_name', '')}".lower()
            ok = ok and str(spec["dmi_vendor"]).lower() in haystack
        products = [str(p).lower() for p in (spec.get("dmi_product") or [])]
        if products:
            product = (evidence.get("product_name") or "").lower()
            ok = ok and any(p == product or p in product for p in products)
        boards = [str(p).lower() for p in (spec.get("dmi_board") or [])]
        if boards:
            board = (evidence.get("board_name") or "").lower()
            ok = ok and any(b == board or b in board for b in boards)
        if "android_tv" in spec:
            ok = ok and bool(spec["android_tv"]) == os_target.tv
        if spec.get("android_device"):
            ok = ok and os_target.device in spec["android_device"]
        if ok and any(spec.get(key) for key in ("dmi_product", "dmi_vendor", "dmi_board", "android_tv", "android_device")):
            matched = device
            break

    if matched:
        return DeviceInfo(
            device_id=matched.id,
            label=matched.label,
            os_family=matched.os_family,
            detected=True,
            confidence="high" if (matched.match.get("dmi_product") and matched.match.get("dmi_vendor"))
            or matched.match.get("android_device") else "medium",
            evidence=evidence,
            display=matched.display,
            notes=matched.notes,
        )

    fallback = catalog.device_for(os_target.family)
    if fallback:
        return DeviceInfo(
            device_id=fallback.id,
            label=fallback.label,
            os_family=fallback.os_family,
            detected=False,
            confidence="low",
            evidence=evidence,
            display=fallback.display,
            notes=fallback.notes,
        )
    return DeviceInfo("unknown", "Unknown device", os_target.family, False, "low", evidence, {}, [])


def _parse_flatpak_apps(result: CmdResult) -> dict[str, dict[str, Any]]:
    apps: dict[str, dict[str, Any]] = {}
    if not result.ok:
        return apps
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) < 1 or not parts[0]:
            continue
        app_id = parts[0]
        apps[app_id] = {
            "app_id": app_id,
            "version": parts[1] if len(parts) > 1 and parts[1] else None,
            "branch": parts[2] if len(parts) > 2 and parts[2] else None,
            "installation": parts[3] if len(parts) > 3 and parts[3] else None,
        }
    return apps


def _parse_flatpak_remotes(result: CmdResult) -> list[dict[str, Any]]:
    remotes: list[dict[str, Any]] = []
    if not result.ok:
        return remotes
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("\t")]
        if parts and parts[0]:
            remotes.append({
                "name": parts[0],
                "url": parts[1] if len(parts) > 1 else None,
                "scope": parts[2] if len(parts) > 2 else None,
            })
    return remotes


def _tool_version(name: str, path: str, path_env: str) -> str | None:
    commands = {
        "flatpak": [path, "--version"],
        "pacman": [path, "--version"],
        "apt-get": [path, "--version"],
        "apt": [path, "--version"],
        "dnf": [path, "--version"],
        "zypper": [path, "--version"],
        "nix": [path, "--version"],
        "brew": [path, "--version"],
        "winget": [path, "--version"],
        "sudo": [path, "--version"],
    }
    cmd = commands.get(name)
    if not cmd:
        return None
    try:
        stamp = os.stat(path).st_mtime_ns
    except OSError:
        stamp = 0
    key = (name, path, stamp)
    if key in _TOOL_VERSIONS:
        return _TOOL_VERSIONS[key] or None
    result = run(cmd, timeout=3, env={**os.environ, "PATH": path_env})
    if not result.ok:
        _TOOL_VERSIONS[key] = ""
        return None
    first = (result.stdout or result.stderr).splitlines()
    version = first[0].strip()[:160] if first else ""
    if len(_TOOL_VERSIONS) > 64:
        _TOOL_VERSIONS.clear()
    _TOOL_VERSIONS[key] = version
    return version or None


def mac_app_dirs(path_ctx: PathContext) -> list[Path]:
    """Where a Mac keeps applications.

    EMULIBRARY_MAC_APP_DIRS (an os.pathsep list) replaces the two standard
    folders, so tests never see the host's own apps.
    """
    override = path_ctx.env.get("EMULIBRARY_MAC_APP_DIRS")
    if override is not None:
        return [Path(item) for item in override.split(os.pathsep) if item]
    return [path_ctx.home / "Applications", Path("/Applications")]


def bundle_executable(bundle: Path) -> Path | None:
    """The executable a bundle runs: Info.plist's CFBundleExecutable, else
    Contents/MacOS/<bundle name>.  (Dolphin.app runs DolphinQt.)"""
    names: list[str] = []
    try:
        with (bundle / "Contents" / "Info.plist").open("rb") as handle:
            value = plistlib.load(handle).get("CFBundleExecutable")
        if isinstance(value, str) and value.strip() and "/" not in value:
            names.append(value.strip())
    except Exception:  # missing or unreadable plist: fall back to the bundle name
        pass
    names.append(bundle.stem)
    for name in names:
        candidate = bundle / "Contents" / "MacOS" / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def find_mac_apps(patterns: list[str], path_ctx: PathContext) -> list[tuple[Path, Path]]:
    """(bundle, executable) for each installed bundle matching the patterns."""
    found: list[tuple[Path, Path]] = []
    if not patterns:
        return found
    for directory in mac_app_dirs(path_ctx):
        try:
            bundles = sorted(entry for entry in directory.iterdir()
                             if entry.suffix.lower() == ".app" and entry.is_dir())
        except OSError:
            continue
        for pattern in patterns:
            for bundle in bundles:
                if not fnmatch.fnmatchcase(bundle.name.lower(), pattern.lower()):
                    continue
                executable = bundle_executable(bundle)
                if executable and all(executable != item[1] for item in found):
                    found.append((bundle, executable))
    return found


def snapshot(path_ctx: PathContext, os_target: OsTarget, catalog: Catalog,
             *, dmi_root: Path | None = None, path_env: str | None = None,
             os_data: dict[str, Any] | None = None) -> Environment:
    path_env = runtime_path(path_ctx.home, path_env, env=path_ctx.env)
    env_map = {**os.environ, "PATH": path_env}
    tools: dict[str, dict[str, Any]] = {}
    for name in TOOL_COMMANDS:
        found = which(name, path_env)
        tools[name] = {
            "available": bool(found),
            "path": str(found) if found else None,
            "version": _tool_version(name, str(found), path_env) if found else None,
        }

    flatpak_apps: dict[str, dict[str, Any]] = {}
    flatpak_remotes: list[dict[str, Any]] = []
    warnings: list[str] = []
    if tools["flatpak"]["available"]:
        apps_result = run(
            ["flatpak", "list", "--app", "--columns=application,version,branch,installation"],
            timeout=8, env=env_map,
        )
        flatpak_apps = _parse_flatpak_apps(apps_result)
        if not apps_result.ok:
            warnings.append(f"flatpak list failed: {apps_result.stderr.strip()[:200] or apps_result.error}")
        remotes_result = run(["flatpak", "remotes", "--columns=name,url"], timeout=5, env=env_map)
        flatpak_remotes = _parse_flatpak_remotes(remotes_result)
        if not remotes_result.ok:
            warnings.append(f"flatpak remotes failed: {remotes_result.stderr.strip()[:200] or remotes_result.error}")
    elif os_target.family != "android":
        warnings.append("flatpak is not installed; Flatpak installs and Flatpak app detection are unavailable")

    android_packages = None
    if os_target.family == "android":
        android_packages, android_warning = android_installed_packages({**env_map, **path_ctx.env})
        if android_warning:
            warnings.append(android_warning)

    os_data = os_data or load_os_catalog(catalog.data_dir)
    device = detect_device(catalog, os_target, dmi_root=dmi_root)
    return Environment(
        os_target=os_target,
        device=device,
        path_ctx=path_ctx,
        tools=tools,
        flatpak_apps=flatpak_apps,
        flatpak_remotes=flatpak_remotes,
        os_known=host_os_known(os_target, os_data),
        warnings=warnings,
        path_env=path_env,
        android_packages=android_packages,
    )


def method_applicability(method: InstallMethodSpec, env: Environment) -> dict[str, Any]:
    applicable = method.applies_to(env.os)
    available = applicable
    reason = None
    if method.runtime_support == "planned":
        available = False
        reason = "OS_NOT_SUPPORTED_YET"
    elif method.runtime_support == "manual":
        available = True
        reason = "MANUAL_INSTALL"
    elif method.type == "flatpak":
        if not env.tool("flatpak")["available"]:
            available = False
            reason = "FLATPAK_NOT_AVAILABLE"
        elif not any(r.get("name") == (method.remote or "flathub") for r in env.flatpak_remotes):
            available = False
            reason = "FLATPAK_REMOTE_MISSING"
    elif method.type == "system":
        manager = _system_manager(method, env)
        if not manager:
            available = False
            reason = "PACKAGE_MANAGER_NOT_AVAILABLE"
    elif method.type == "appimage":
        if not method.sha256 and not method.repo:
            available = False
            reason = "UNVERIFIED_DOWNLOAD_REFUSED"
    elif method.type == "winget":
        if not env.tool("winget")["available"]:
            available = False
            reason = "WINGET_NOT_AVAILABLE"
    elif method.type == "portable_zip":
        if not method.dest or not (
            (method.repo and method.asset) or (method.url and method.sha256)
        ):
            available = False
            reason = "PORTABLE_SPEC_INCOMPLETE"
    return {
        "id": method.id,
        "type": method.type,
        "app_id": method.app_id,
        "remote": method.remote,
        "scope": method.scope,
        "package": method.package_for(env.os),
        "manager": _system_manager(method, env),
        "url": method.url,
        "has_checksum": bool(method.sha256),
        "requires_root": method.requires_root,
        "os": method.os_spec,
        "runtime_support": method.runtime_support,
        "confidence": method.confidence,
        "source": method.source,
        "notes": method.notes,
        "applicable": applicable,
        "available": available,
        "reason": reason,
    }


def _system_manager(method: InstallMethodSpec, env: Environment) -> str | None:
    if method.manager:
        return method.manager if env.tool(method.manager)["available"] else None
    for name in ("pacman", "apt-get", "apt", "dnf", "zypper", "nix"):
        if env.tool(name)["available"]:
            if name == "apt" and env.tool("apt-get")["available"]:
                return "apt-get"
            return name
    return None


def android_installed_packages(env_map: dict[str, str]) -> tuple[dict[str, str], str | None]:
    """Installed Android packages.  A front-end app passes its own list in
    EMULIBRARY_ANDROID_PACKAGES (comma-separated): an app targeting Android 11+
    sees only the packages its manifest <queries> names, so it is the one that
    knows.  Otherwise ask the package manager, as Termux or adb shell can."""
    given = env_map.get("EMULIBRARY_ANDROID_PACKAGES")
    if given is not None:
        return {p.strip(): "caller" for p in given.split(",") if p.strip()}, None
    for argv in (["cmd", "package", "list", "packages"], ["pm", "list", "packages"]):
        result = run(argv, timeout=8, env=env_map)
        if result.ok:
            found = {line.split(":", 1)[1].strip(): "package manager"
                     for line in result.stdout.splitlines() if line.startswith("package:")}
            return found, None
    return {}, ("the Android package list is unavailable; set EMULIBRARY_ANDROID_PACKAGES "
                "to the emulator packages the app can see")


def _scan_appimages(emulator: EmulatorSpec, path_ctx: PathContext) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    needles = {emulator.name.lower(), emulator.id.lower(), *(b.lower() for b in emulator.binaries)}
    roots = [path_ctx.home / "Applications", path_ctx.home / ".local/bin", path_ctx.home / "Applications" / "Emulators",
             path_ctx.data_home / "emulibrary" / "appimages" / emulator.id]
    for root in roots:
        if not root.is_dir():
            continue
        try:
            entries = list(root.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_file() or not entry.name.lower().endswith(".appimage"):
                continue
            name = entry.name.lower()
            if any(needle and needle in name for needle in needles):
                out.append({
                    "variant": "appimage",
                    "kind": "appimage",
                    "path": str(entry),
                    "version": None,
                    "app_id": None,
                    "scope": "user",
                    "evidence": "filename match in applications directory",
                })
    return out


def _emudeck_launcher(emulator: EmulatorSpec, env: Environment) -> dict[str, Any] | None:
    layout = env.path_ctx.emudeck
    if not layout.detected or not layout.tools:
        return None
    for launcher_id in emulator.launcher_ids:
        path = layout.tools / "launchers" / f"{launcher_id}.sh"
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")[:4000]
        except OSError:
            text = ""
        evidence: list[str] = []
        flatpak_matches = re.findall(r"flatpak\s+run\s+([A-Za-z0-9_.-]+)", text)
        ready = False
        for app_id in flatpak_matches:
            if app_id in env.flatpak_apps:
                ready = True
                evidence.append(f"flatpak app installed: {app_id}")
        appimage_matches = re.findall(r"([^\"'\\s]+\\.AppImage)", text)
        for appimage in appimage_matches:
            expanded = appimage.replace("$HOME", str(env.path_ctx.home)).replace("${HOME}", str(env.path_ctx.home))
            if Path(expanded).exists():
                ready = True
                evidence.append(f"AppImage exists: {expanded}")
        return {
            "launcher_id": launcher_id,
            "path": str(path),
            "ready": ready,
            "evidence": evidence,
        }
    return None


def detect_emulator(catalog: Catalog, emulator: EmulatorSpec, env: Environment) -> EmulatorStatus:
    installs: list[dict[str, Any]] = []
    binaries: list[dict[str, Any]] = []
    # Android: an emulator is an app package; there is no binary to run.
    if env.os.family == "android" and env.android_packages is not None:
        for package in emulator.android_packages:
            if package in env.android_packages:
                installs.append({
                    "variant": f"android:{package}",
                    "kind": "android",
                    "app_id": package,
                    "version": None,
                    "branch": None,
                    "scope": "user",
                    "path": None,
                    "evidence": env.android_packages[package],
                })
    for method in emulator.install_methods:
        if not method.applies_to(env.os):
            continue
        if method.type == "flatpak" and method.app_id and method.app_id in env.flatpak_apps:
            app = env.flatpak_apps[method.app_id]
            installs.append({
                "variant": f"flatpak:{method.app_id}",
                "kind": "flatpak",
                "app_id": method.app_id,
                "version": app.get("version"),
                "branch": app.get("branch"),
                "scope": app.get("installation") or method.scope or "unknown",
                "path": None,
                "evidence": "flatpak list",
            })
        # A program the person put on PATH themselves is still an install, however
        # EmuLibrary would have installed it, and detection has to see it or the
        # emulator looks absent while it runs fine.
        if method.type in {"system", "flatpak", "manual", "appimage", "portable_zip"}:
            for binary in emulator.binaries:
                found = which(binary, env.path_env)
                if found:
                    item = {
                        "name": binary,
                        "path": str(found),
                        "kind": "native",
                    }
                    if item not in binaries:
                        binaries.append(item)
    for item in binaries:
        installs.append({
            "variant": "native",
            "kind": "native",
            "app_id": None,
            "version": None,
            "branch": None,
            "scope": "user" if item["path"].startswith(str(env.path_ctx.home)) else "system",
            "path": item["path"],
            "evidence": "binary on PATH",
        })
    # Windows installers land in Program Files or %LOCALAPPDATA% and never add
    # themselves to PATH, so the row carries its real binary paths as templates.
    # A release archive unpacked on Linux or a Mac is not on PATH either.
    templates = {"windows": emulator.binaries_windows, "linux": emulator.binaries_linux,
                 "macos": emulator.binaries_macos}
    if (env.os.family or "").lower() in templates:
        for template in templates[env.os.family.lower()]:
            path, unresolved = env.path_ctx.expand(template)
            if path is None or unresolved or not path.is_file():
                continue
            installs.append({
                "variant": "native",
                "kind": "native",
                "app_id": None,
                "version": None,
                "branch": None,
                "scope": "user" if str(path).startswith(f"{env.path_ctx.home}/") else "system",
                "path": str(path),
                "evidence": "installer path",
            })
    # A Mac app is a bundle dragged into /Applications or ~/Applications; it is
    # never on PATH. The catalogue names the bundles ("PCSX2*.app" covers
    # PCSX2's versioned release name) and the install is the executable inside.
    if (env.os.family or "").lower() == "macos":
        for bundle, executable in find_mac_apps(emulator.apps_macos, env.path_ctx):
            if any(existing.get("path") == str(executable) for existing in installs):
                continue
            installs.append({
                "variant": "native",
                "kind": "native",
                "app_id": None,
                "version": None,
                "branch": None,
                "scope": "user" if bundle.is_relative_to(env.path_ctx.home) else "system",
                "path": str(executable),
                "bundle": str(bundle),
                "evidence": "app bundle",
            })
    for item in _scan_appimages(emulator, env.path_ctx):
        if not any(existing.get("path") == item["path"] for existing in installs):
            installs.append(item)

    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None]] = set()
    for item in installs:
        key = (item["variant"], item.get("path"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)

    emudeck = _emudeck_launcher(emulator, env)
    preferred = None
    for candidate in deduped:
        if candidate["kind"] == "flatpak":
            preferred = candidate["variant"]
            break
    if not preferred and deduped:
        preferred = deduped[0]["variant"]
    installed = bool(deduped)
    # A row that carries both a working provider and a hand-install fallback is
    # installable, not manual: checking the fallback first reported every winget
    # capable emulator as `manual_required` and hid its install button.
    if installed:
        state = "installed"
    elif any(m.applies_to(env.os) and m.runtime_support == "supported" for m in emulator.install_methods):
        state = "not_installed"
    elif any(m.runtime_support == "manual" and m.applies_to(env.os) for m in emulator.install_methods):
        state = "manual_required"
    else:
        state = "unsupported_os"
    if env.os.family == "android":
        if not installed and not runs_on(emulator.android_abis, env.os):
            state = "unsupported_cpu"
        methods = [{**method_applicability(m, env), **extra} for m, extra in android_methods(emulator, env.os)]
    else:
        methods = [method_applicability(m, env) for m in emulator.install_methods]
    return EmulatorStatus(emulator.id, installed, state, deduped, binaries, emudeck, preferred, methods)


class EnvironmentCache:
    def __init__(self, path_ctx: PathContext, os_target: OsTarget, catalog: Catalog, ttl: float = 10.0,
                 dmi_root: Path | None = None, path_env: str | None = None,
                 os_data: dict[str, Any] | None = None):
        self.path_ctx = path_ctx
        self.os_target = os_target
        self.catalog = catalog
        self.ttl = ttl
        self.dmi_root = dmi_root
        self.path_env = path_env
        self.os_data = os_data
        self._lock = threading.Lock()
        self._value: Environment | None = None
        self._at = 0.0

    def get(self, refresh: bool = False) -> Environment:
        with self._lock:
            now = time.monotonic()
            if refresh or self._value is None or (now - self._at) > self.ttl:
                self._value = snapshot(
                    self.path_ctx, self.os_target, self.catalog,
                    dmi_root=self.dmi_root, path_env=self.path_env, os_data=self.os_data,
                )
                self._at = now
            return self._value

def method_applicability_for_target(method: InstallMethodSpec, env: Environment,
                                    target: OsTarget) -> dict[str, Any]:
    """Describe a method for a requested OS, without pretending it is installed locally."""
    base = {
        "id": method.id,
        "type": method.type,
        "app_id": method.app_id,
        "remote": method.remote,
        "scope": method.scope,
        "package": method.package_for(target),
        "manager": method.manager,
        "url": method.url,
        "has_checksum": bool(method.sha256),
        "requires_root": method.requires_root,
        "os": method.os_spec,
        "runtime_support": method.runtime_support,
        "confidence": method.confidence,
        "source": method.source,
        "notes": method.notes,
        "applicable": False,
        "available": False,
        "reason": None,
    }
    if not method.applies_to(target):
        base["reason"] = "OS_NOT_SUPPORTED"
        return base
    base["applicable"] = True
    if method.runtime_support == "planned":
        base["reason"] = "OS_NOT_SUPPORTED_YET"
        return base
    if target.family != env.os.family:
        base["reason"] = "FOREIGN_OS"
        return base
    if not target.matches(env.os):
        # Same family, different distro/version: catalogue support is known,
        # but local tool/package preflight would test the wrong distro.
        base["available"] = bool(
            method.type == "flatpak" and env.tool("flatpak")["available"]
        )
        base["reason"] = "TARGET_NOT_HOST"
        return base
    return method_applicability(method, env)
