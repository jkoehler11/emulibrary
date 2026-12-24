"""Launch-plan construction for installed emulators.

The library does not spawn processes; it returns an argv, environment and
working directory a front-end can execute.  This keeps launcher policy in the
library while leaving process ownership and display handoff to the client.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from emulibrary.core.catalog import Catalog, EmulatorSpec, runs_on
from emulibrary.core.detect import Environment, detect_emulator
from emulibrary.core.errors import EmuError
from emulibrary.core.osinfo import OsTarget
from emulibrary.core.util import read_json

CORE_SUFFIXES = {
    "linux": ("_libretro.so", "_libretro.so"),
    "windows": ("_libretro.dll", "_libretro.dll"),
    "macos": ("_libretro.dylib", "_libretro.dylib"),
}


@dataclass
class LaunchSpec:
    args: list[str] = field(default_factory=lambda: ["{rom_path}"])
    core_required: bool = False
    core_args: list[str] = field(default_factory=list)
    core_dirs: list[str] = field(default_factory=list)
    platform_cores: dict[str, list[str]] = field(default_factory=dict)
    select: str = ""
    select_extensions: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""
    runtime_support: str = "supported"
    notes: list[str] = field(default_factory=list)
    # What a Flatpak is given instead, where the sandbox changes it.
    args_flatpak: list[str] | None = None
    # A platform whose games start differently: its own args, select,
    # select_extensions and notes.
    platforms: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Android: the activity to start and what it is given (see _android_plan).
    android: dict[str, Any] | None = None


def load_specs(catalog: Catalog, family: str = "linux") -> dict[str, LaunchSpec]:
    """Launch contracts for one OS family.

    A row is read from `item[family]` and falls back to the Linux block only when
    that family has none, so a Windows install never inherits Linux argv (a
    `-batch` flag PCSX2 accepts on Linux is not one Windows accepts) while a row
    that is identical everywhere is still written once.
    """
    raw = read_json(Path(catalog.data_dir) / "launch.json", default={}) or {}
    out: dict[str, LaunchSpec] = {}
    for emulator_id, item in (raw.get("emulators") or {}).items():
        block = item.get(family)
        # Android starts an app with an intent; a desktop argv means nothing
        # there, so an emulator with no "android" row has no Android launch.
        if family == "android" and not isinstance(block, dict):
            continue
        if not isinstance(block, dict):
            block = item.get("linux")
        linux = block or {}
        if not isinstance(linux, dict):
            continue
        core_raw = linux.get("core")
        core: dict[str, Any] = core_raw if isinstance(core_raw, dict) else {}
        # An explicit empty list is a contract, not a missing value: the emulator
        # takes no game argument, and {rom_path} would be a path it ignores.
        args_raw = linux.get("args")
        args = [str(value) for value in args_raw] if isinstance(args_raw, list) else ["{rom_path}"]
        out[emulator_id] = LaunchSpec(
            args=args,
            platforms={} if family == "android" else dict(linux.get("platforms") or {}),
            args_flatpak=[str(value) for value in linux["args_flatpak"]] if "args_flatpak" in linux else None,
            core_required=bool(core.get("required", False)),
            core_args=[str(value) for value in (core.get("args") or ["-L", "{core_path}"])],
            core_dirs=[str(value) for value in (core.get("dirs") or [])],
            platform_cores={
                str(key): [str(value) for value in values]
                for key, values in (core.get("platform_cores") or linux.get("platform_cores") or {}).items()
            },
            select=str(linux.get("select") or ""),
            select_extensions=[str(value).lower() for value in (linux.get("select_extensions") or [])],
            env={str(key): str(value) for key, value in (linux.get("env") or {}).items()},
            cwd=str(linux.get("cwd") or ""),
            runtime_support=str(item.get("runtime_support") or "supported"),
            notes=[str(value) for value in (linux.get("notes") or [])],
            android=linux if family == "android" else None,
        )
    return out


def android_cores(package: str, env: Environment) -> tuple[bool, list[str]] | None:
    """What the caller says of a package's libretro cores, from
    EMULIBRARY_ANDROID_CORES ("com.retroarch=fceumm,snes9x;other=*"): whether
    it is the Play Store build, and the cores it has. None when it says nothing."""
    for entry in (env.path_ctx.env.get("EMULIBRARY_ANDROID_CORES") or "").split(";"):
        name, equals, value = entry.partition("=")
        if equals and name.strip() == package:
            if value.strip() == "*":
                return False, []
            return True, [core.strip() for core in value.split(",") if core.strip()]
    return None


def android_platform_cores(spec: LaunchSpec, package: str, platform_id: str, env: Environment) -> list[str]:
    """The cores `package` can run the platform with, an installed one first.
    RetroArch's Play Store build has only the cores the store carries."""
    cores = list(spec.platform_cores.get(platform_id, []))
    told = android_cores(package, env)
    limits = ((spec.android or {}).get("core") or {}).get("package_cores") or {}
    if package in limits and (told is None or told[0]):
        cores = [core for core in cores if core in limits[package]]
    if told and told[0]:
        cores.sort(key=lambda core: core not in told[1])
    return cores


# am start options for the intent flags a launch row may name.
_AM_FLAGS = {
    "ACTIVITY_CLEAR_TASK": "--activity-clear-task",
    "ACTIVITY_CLEAR_TOP": "--activity-clear-top",
    "ACTIVITY_NEW_TASK": "--activity-new-task",
}


def _android_plan(chosen: EmulatorSpec, status: Any, spec: LaunchSpec, platform_id: str,
                  platform_name: str, rom_path: str | Path, rom_uri: str | None,
                  core: str | None, env: Environment) -> dict[str, Any]:
    """An intent, not a process: a front-end app sends it with startActivity,
    and the equivalent `am start` command serves Termux or adb shell."""
    row = spec.android or {}
    base = {"platform": platform_id, "platform_name": platform_name,
            "emulator": chosen.id, "emulator_name": chosen.name}
    installs = [i for i in (status.installs or []) if i.get("kind") == "android" and i.get("app_id")]
    order = {package: index for index, package in enumerate(chosen.android_packages)}
    installs.sort(key=lambda item: order.get(item["app_id"], 99))
    if not installs:
        return {**base, "available": False, "reason": "EMULATOR_NOT_INSTALLED",
                "message": f"no {chosen.name} package is installed",
                "android_packages": list(chosen.android_packages),
                "install_state": status.install_state}
    # The build to start: one whose core is installed, else the first that has
    # a core for this platform.
    package, core_name, verified = installs[0]["app_id"], "", False
    if spec.core_required:
        package = ""
        for item in installs:
            cores = [core] if core else android_platform_cores(spec, item["app_id"], platform_id, env)
            if not cores or verified:
                continue
            told = android_cores(item["app_id"], env)
            has = bool(told and told[0] and cores[0] in told[1])
            if not package or has:
                package, core_name, verified = item["app_id"], cores[0], has
        if not package:
            return {**base, "available": False, "reason": "CORE_NOT_IN_BUILD",
                    "message": f"The installed {chosen.name} has no core for {platform_name}. Install {chosen.name} "
                               "from its own website, which has every core; both can stay installed."}
    rom_kind = str(row.get("rom") or "uri")
    notes = [str(n) for n in (row.get("notes") or [])]
    if rom_kind == "uri":
        if not rom_uri or not str(rom_uri).startswith("content://"):
            return {**base, "available": False, "reason": "ROM_URI_REQUIRED",
                    "message": f"{chosen.name} for Android opens games through the Storage Access Framework: "
                               "pass rom_uri, a content:// URI the front-end holds a grant for",
                    "package": package}
    else:
        if not Path(str(rom_path)).is_absolute():
            return {**base, "available": False, "reason": "ROM_PATH_NOT_ABSOLUTE",
                    "message": "rom_path must be an absolute path on this device", "package": package}
        if (env.os.api_level or 0) >= 30:
            notes.append(f"On Android 11 and later {chosen.name} needs All files access to open a file path.")
    # An emulator that starts installed titles needs the game's title ID, which
    # its file name carries or nothing does.
    title_pattern = str(row.get("title_id") or "")
    found = re.search(title_pattern, Path(str(rom_path)).name) if title_pattern else None
    title_id = found.group(0) if found else ""
    titled = not title_pattern or bool(title_id)
    # A platform of its own: MAME has to be told which machine to run and what
    # the file is.
    own = (row.get("platforms") or {}).get(platform_id) or {}
    media = (own.get("media") or {}).get(Path(str(rom_path)).suffix.lower(), own.get("media_default", ""))
    media_args = (own.get("media_args") or {}).get(media, "")
    lead_args = own.get("lead_args", "")
    bios_root = env.path_ctx.variables().get("layout_bios", "")
    # The game's own path goes in last: its name may hold any text.
    mapping = {
        "package": package, "core": core_name, "title_id": title_id,
        "android_storage": env.path_ctx.variables().get("android_storage", "/storage/emulated/0"),
        "lead_args": f" {lead_args}" if lead_args else "", "media_args": f" {media_args}" if media_args else "",
        "media": media, "bios_folder": f"{bios_root}/{platform_id}", "bios_root": bios_root,
        "rom_dir": str(Path(str(rom_path)).parent), "rom_uri": str(rom_uri or ""), "rom_path": str(rom_path),
    }

    def sub(value: Any) -> str:
        text = str(value)
        for key, replacement in mapping.items():
            text = text.replace("{" + key + "}", replacement)
        return text

    activity = sub(row.get("activity", ""))
    component = f"{package}/{activity}"
    action = sub(row["action"]) if row.get("action") else None
    categories = [sub(c) for c in (row.get("categories") or [])]
    data_spec = own.get("data") if own else row.get("data")
    data = sub(data_spec) if data_spec else None
    extras_spec = (row.get("platforms_extras" if own else "extras") or {}) if titled else {}
    extras = {str(k): sub(v) for k, v in extras_spec.items()}
    extras_array = {str(k): [sub(v) for v in values]
                    for k, values in ((row.get("extras_array") or {}) if titled else {}).items()}
    extras_bool = {str(k): bool(v) for k, v in (row.get("extras_bool") or {}).items()}
    flags = [str(f) for f in (row.get("flags") or [])]
    command = ["am", "start", "-n", component]
    if action:
        command += ["-a", action]
    for category in categories:
        command += ["-c", category]
    if data:
        command += ["-d", data]
    command += [_AM_FLAGS[f] for f in flags if f in _AM_FLAGS]
    for key, value in extras.items():
        command += ["-e", key, value]
    for key, value in extras_bool.items():
        command += ["--ez", key, "true" if value else "false"]
    for key, values in extras_array.items():
        command += ["--esa", key, ",".join(values)]
    if not titled:
        notes.append(f"The file name has no title ID, so {chosen.name} opens at its own list of games.")
    if (env.os.api_level or 0) >= 29:
        notes.append("Android 10 and later only let an app start another app's activity while it is in "
                     "the foreground.")
    plan = {
        **base,
        "available": True,
        "launch": "android_intent",
        "package": package,
        "intent": {"package": package, "component": component, "action": action,
                   "categories": categories, "data": data, "extras": extras,
                   "extras_bool": extras_bool, "extras_array": extras_array, "flags": flags},
        "command": command,
        "rom": {"kind": rom_kind, "path": str(rom_path), "uri": rom_uri},
        "api_level": env.os.api_level,
        "notes": notes,
    }
    if core_name:
        # A core lives in the emulator's internal storage, which no other app
        # can list: only the Play Store build's add-ons can be seen.
        told = android_cores(package, env)
        plan["core"] = {"name": core_name, "verified": verified, "missing": bool(told and told[0]) and not verified}
    if not titled and row.get("open_app_without_title"):
        plan["intent"]["open_app"] = True
        plan["command"] = ["monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1"]
    return plan


def _expand(env: Environment, template: str, app_id: str | None) -> Path | None:
    path, missing = env.path_ctx.expand(template, app_id=app_id)
    return path if not missing else None


def _installed_variant(status: Any, env: Environment) -> dict[str, Any] | None:
    installs = list(status.installs or [])
    order = {"flatpak": 0, "appimage": 1, "native": 2}
    installs.sort(key=lambda item: order.get(item.get("kind"), 9))
    for item in installs:
        if item.get("kind") == "flatpak" and item.get("app_id"):
            return item
        if item.get("kind") in ("appimage", "native") and item.get("path"):
            if Path(item["path"]).exists():
                return item
    return None


def _select_rom(rom_path: Path, spec: LaunchSpec, name: str) -> tuple[Path | None, str | None]:
    if not rom_path.exists():
        return None, f"ROM path does not exist: {rom_path}"
    if spec.select == "iso":
        if rom_path.is_file() and rom_path.suffix.lower() in {".iso", ".xiso"}:
            return rom_path, None
        candidates = []
        if rom_path.is_dir():
            candidates = [
                path for path in rom_path.iterdir()
                if path.is_file() and path.suffix.lower() in {".iso", ".xiso"}
            ]
        sibling = rom_path.with_suffix(".iso")
        if sibling.is_file():
            candidates.append(sibling)
        if not candidates:
            return None, "xemu needs an XISO (.iso) image; this install has no ISO"
        return sorted(candidates)[0], None
    if spec.select == "eboot":
        # shadPS4 and shadPS5 start from a game folder's eboot.bin. A
        # PKG is not a game it can read, so say that instead of handing it over.
        if rom_path.is_file():
            if rom_path.suffix.lower() in {".zar", ".elf"} or rom_path.name.lower() == "eboot.bin":
                return rom_path, None
            if rom_path.suffix.lower() == ".pkg":
                return None, f"{name} runs installed game folders, not .pkg files; install or extract the PKG first"
            return None, f"{name} needs a game folder with eboot.bin, a .zar archive or an .elf"
        eboot = rom_path / "eboot.bin"
        if eboot.is_file():
            return eboot, None
        return None, f"this game folder has no eboot.bin; {name} can only start an installed game"
    if spec.select == "game_file":
        extensions = set(spec.select_extensions or [".nsp", ".xci", ".nca", ".nro"])
        if rom_path.is_file() and rom_path.suffix.lower() in extensions:
            return rom_path, None
        candidates = []
        if rom_path.is_dir():
            for path in rom_path.rglob("*"):
                if path.is_file() and path.suffix.lower() in extensions:
                    candidates.append(path)
        if not candidates:
            return None, "this emulator needs a game file, but the install contains only loose files"
        return max(candidates, key=lambda path: path.stat().st_size), None
    return rom_path, None


def _available_cores(env: Environment, spec: LaunchSpec, app_id: str | None) -> list[tuple[str, Path]]:
    suffixes = CORE_SUFFIXES.get(env.os.family, CORE_SUFFIXES["linux"])
    found: dict[str, Path] = {}
    for template in spec.core_dirs:
        root = _expand(env, template, app_id)
        if root is None or not root.is_dir():
            continue
        for path in sorted(root.iterdir()):
            name = path.name
            for suffix in suffixes:
                if name.endswith(suffix):
                    core = name[: -len(suffix)]
                    found.setdefault(core, path)
    return sorted(found.items())


def _resolve_core(env: Environment, spec: LaunchSpec, platform_id: str, core: str | None,
                  app_id: str | None) -> tuple[Path | None, str | None, list[str]]:
    available = _available_cores(env, spec, app_id)
    if core:
        match = next((path for name, path in available if name == core), None)
        if match is None:
            return None, f"libretro core '{core}' is not installed", [name for name, _ in available]
        return match, None, [name for name, _ in available]
    preferred = spec.platform_cores.get(platform_id, [])
    for name in preferred:
        match = next((path for core_name, path in available if core_name == name), None)
        if match is not None:
            return match, None, [item for item, _ in available]
    if preferred:
        # The platform names the cores that can run it, and none of them is
        # installed.  Picking "the first core we found" instead means loading a
        # NES rom into a Game Boy emulator: it starts, and it is wrong.
        tried = ", ".join(preferred)
        return None, f"no libretro core for this platform is installed (tried {tried})", [
            name for name, _ in available
        ]
    if available:
        return available[0][1], None, [name for name, _ in available]
    return None, "no libretro core is installed for this platform", []


def _substitute(values: list[str], mapping: dict[str, str]) -> list[str]:
    out = []
    for item in values:
        text = item
        for key, value in mapping.items():
            text = text.replace("{" + key + "}", value)
        out.append(text)
    return out


def _game_folders(rom: Path, env: Environment) -> list[Path]:
    """What a sandboxed emulator must be let into to open a game.

    A Flatpak sees only what its package asks for: Dolphin, PCSX2 and
    DuckStation ask for no folder, and "home" leaves out a Steam Deck's SD card
    in /run/media.  The whole game library when the game is in it, as a disc
    names files outside its own folder; and where a link in it leads.
    """
    def folder_of(path: Path) -> Path:
        return path if path.is_dir() else path.parent

    layout = env.path_ctx.layout
    root = layout.roms_root if layout else None
    folders = [root if root and rom.is_relative_to(root) else folder_of(rom)]
    real = rom.resolve()
    if not real.is_relative_to(folders[0].resolve()):
        folders.append(folder_of(real))
    return folders


def _flatpak_path(path: Path) -> str:
    """Flatpak reads ":ro" and the like off the end, so a colon is escaped."""
    return str(path).replace("\\", "\\\\").replace(":", "\\:")


def build_launch_plan(catalog: Catalog, env: Environment, platform_id: str,
                      emulator_id: str | None, rom_path: str | Path,
                      *, core: str | None = None, target: OsTarget | None = None,
                      check_bios: bool = False, rom_uri: str | None = None) -> dict[str, Any]:
    target = target or env.os
    platform = catalog.platforms.get(platform_id)
    if platform is None:
        # RomM addresses a few platforms by their own slug ("new-nintendo-3ds"),
        # while the catalogue and every emulator's platform list use the canonical
        # id ("3ds").  Resolving the alias here keeps the candidate list from
        # collapsing to the one emulator that happens to name the slug.
        platform = catalog.find_platform(platform_id)
        if platform is not None:
            platform_id = platform.id
    if not platform:
        raise EmuError("PLATFORM_NOT_FOUND", f"unknown platform {platform_id}", http_status=404)
    if target.family != env.os.family:
        return {
            "platform": platform_id,
            "available": False,
            "reason": "FOREIGN_OS",
            "message": f"launch plans are local; this host is {env.os.canonical}",
            "requested_os": target.canonical,
        }
    if target.family == env.os.family and not target.matches(env.os):
        return {
            "platform": platform_id,
            "available": False,
            "reason": "OS_MISMATCH",
            "message": f"launch plans are local; this host is {env.os.canonical}",
            "requested_os": target.canonical,
        }

    candidates: list[EmulatorSpec] = []
    if emulator_id:
        emulator = catalog.emulators.get(emulator_id) or catalog.find_emulator(emulator_id)
        if emulator is None:
            raise EmuError("EMULATOR_NOT_FOUND", f"unknown emulator {emulator_id}", http_status=404)
        if platform_id not in emulator.platforms:
            raise EmuError("EMULATOR_PLATFORM_MISMATCH",
                           f"{emulator.name} does not emulate {platform.name}", http_status=400)
        candidates = [emulator]
    else:
        candidates = catalog.emulators_for_platform(platform_id)
    specs = load_specs(catalog, family=env.os.family or "linux")
    if env.os.family == "android" and not emulator_id:
        # An emulator with no Android launch cannot be the answer there, and
        # Android may prefer another than the desktop does.
        first = str(platform.raw.get("android_emulator") or "")
        by_choice = platform.raw.get("android_by_choice") or []
        candidates = sorted((item for item in candidates if item.id in specs and item.id not in by_choice
                             and runs_on(item.android_abis, env.os)),
                            key=lambda item: item.id != first)
    chosen = None
    status = None
    for candidate in candidates:
        candidate_status = detect_emulator(catalog, candidate, env)
        if candidate_status.installed:
            chosen, status = candidate, candidate_status
            break
    if chosen is None and candidates:
        chosen = candidates[0]
        status = detect_emulator(catalog, chosen, env)
    if chosen is None and env.os.family == "android" and env.os.abis:
        return {"platform": platform_id, "available": False, "reason": "NO_EMULATOR",
                "message": f"No emulator for {platform.name} runs on this device's processor ({env.os.abis[0]})."}
    if chosen is None or status is None:
        return {"platform": platform_id, "available": False, "reason": "NO_EMULATOR",
                "message": "no emulator is registered for this platform"}
    spec = specs.get(chosen.id)
    if spec is None:
        return {"platform": platform_id, "emulator": chosen.id, "available": False,
                "reason": "LAUNCH_NOT_SUPPORTED", "message": f"no launch contract for {chosen.name}"}
    if spec.runtime_support != "supported":
        return {"platform": platform_id, "emulator": chosen.id, "available": False,
                "reason": "OS_NOT_SUPPORTED_YET", "message": spec.runtime_support}
    if env.os.family == "android":
        return _android_plan(chosen, status, spec, platform_id, platform.name, rom_path, rom_uri, core, env)
    variant = _installed_variant(status, env)
    if variant is None:
        return {
            "platform": platform_id, "emulator": chosen.id, "emulator_name": chosen.name,
            "available": False, "reason": "EMULATOR_NOT_INSTALLED",
            "message": f"{chosen.name} is not installed for launch",
            "install_state": status.install_state,
        }
    if variant["kind"] not in ("flatpak", "native", "appimage"):
        return {"platform": platform_id, "emulator": chosen.id, "available": False,
                "reason": "LAUNCH_NOT_SUPPORTED", "message": f"unsupported variant {variant['kind']}"}

    own = spec.platforms.get(platform_id) or {}
    if own:
        spec = replace(spec, **{key: own[key] for key in ("args", "select", "select_extensions", "notes") if key in own})
    app_id = variant.get("app_id")
    source_rom = Path(rom_path).expanduser()
    if not source_rom.is_absolute():
        return {
            "platform": platform_id, "emulator": chosen.id, "emulator_name": chosen.name,
            "available": False, "reason": "ROM_PATH_NOT_ABSOLUTE",
            "message": "rom_path must be an absolute local path",
        }
    selected_rom, rom_error = _select_rom(source_rom, spec, chosen.name)
    if selected_rom is None:
        return {
            "platform": platform_id, "emulator": chosen.id, "emulator_name": chosen.name,
            "available": False, "reason": "ROM_SELECTION_FAILED", "message": rom_error,
            "source_rom": str(source_rom),
        }
    if variant["kind"] == "flatpak":
        folders = [f"--filesystem={_flatpak_path(folder)}" for folder in _game_folders(selected_rom, env)]
        base = ["flatpak", "run", *folders, variant["app_id"]]
    else:
        base = [str(variant["path"])]
    core_path = None
    available_cores: list[str] = []
    if spec.core_required:
        core_path, core_error, available_cores = _resolve_core(env, spec, platform_id, core, app_id)
        if core_path is None:
            return {
                "platform": platform_id, "emulator": chosen.id, "emulator_name": chosen.name,
                "available": False, "reason": "CORE_REQUIRED", "message": core_error,
                "available_cores": available_cores, "install_state": status.install_state,
            }

    mapping = {
        "rom_path": str(selected_rom),
        "source_rom": str(source_rom),
        "core_path": str(core_path) if core_path else "",
        "app_id": app_id or "",
        "binary": str(variant.get("path") or ""),
        "binary_dir": str(Path(variant["path"]).parent) if variant.get("path") else "",
        "rom_dir": str(selected_rom.parent),
        "rom_name": selected_rom.stem,
        "bios_folder": f"{env.path_ctx.variables().get('layout_bios', '')}/{platform_id}",
        "home": str(env.path_ctx.home),
        "data_home": str(env.path_ctx.data_home),
    }
    flatpak_args = spec.args_flatpak if variant["kind"] == "flatpak" else None
    args = _substitute(spec.args if flatpak_args is None else flatpak_args, mapping)
    command = list(base)
    if core_path is not None:
        command.extend(_substitute(spec.core_args, mapping))
    command.extend(args)
    warnings: list[str] = []
    cwd = str(selected_rom.parent if selected_rom.is_file() else selected_rom)
    if spec.cwd:
        # A portable emulator (shadPS5 writes user/ beside its working
        # directory) must not be started inside the game folder: that is a
        # read-only RomM share as often as not.
        cwd = _substitute([spec.cwd], mapping)[0] or cwd  # a Flatpak has no {binary_dir}
    bios = None
    if check_bios:
        from emulibrary.core.bios import scan_bios

        bios = scan_bios(catalog, platform_id, env, emulator_id=chosen.id)
        if not bios.get("ready"):
            warnings.append("required BIOS/system files are missing")
    return {
        "platform": platform_id,
        "platform_name": platform.name,
        "emulator": chosen.id,
        "emulator_name": chosen.name,
        "available": True,
        "variant": variant.get("variant"),
        "variant_kind": variant.get("kind"),
        "base": base,
        "command": command,
        "argv": command[1:],
        "command_display": shlex.join(command),
        "env": dict(spec.env),
        "cwd": cwd,
        "rom_path": str(selected_rom),
        "source_rom": str(source_rom),
        "core": str(core_path) if core_path else None,
        "available_cores": available_cores,
        "bios": bios,
        "bios_ready": bios.get("ready") if bios else None,
        "warnings": warnings,
        "notes": list(spec.notes),
        "install_state": status.install_state,
        "requested_os": target.canonical,
        "host_os": env.os.canonical,
    }
