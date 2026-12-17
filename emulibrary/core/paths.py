from __future__ import annotations

import os
import re
import string
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from emulibrary.core.layout import Layout, resolve_layout
from emulibrary.core.util import read_json


@dataclass
class EmuDeckLayout:
    detected: bool = False
    active_root: Path | None = None
    roms: Path | None = None
    bios: Path | None = None
    saves: Path | None = None
    tools: Path | None = None
    settings_sh: Path | None = None
    settings_json: Path | None = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        def s(path: Path | None) -> str | None:
            return str(path) if path else None
        return {
            "detected": self.detected,
            "active_root": s(self.active_root),
            "roms": s(self.roms),
            "bios": s(self.bios),
            "saves": s(self.saves),
            "tools": s(self.tools),
            "settings_sh": s(self.settings_sh),
            "settings_json": s(self.settings_json),
            "warnings": self.warnings,
        }


def _expand_value(value: str, home: Path, env: Mapping[str, str]) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1]
    replacements = {
        "$HOME": str(home), "${HOME}": str(home),
        "$XDG_CONFIG_HOME": env.get("XDG_CONFIG_HOME", str(home / ".config")),
        "$XDG_DATA_HOME": env.get("XDG_DATA_HOME", str(home / ".local/share")),
    }
    for key, replacement in replacements.items():
        text = text.replace(key, replacement)
    if text.startswith("~"):
        text = str(home) + text[1:]
    text = os.path.expandvars(text)
    return text


def parse_shell_assignments(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    out: dict[str, str] = {}
    pattern = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.+?)\s*$")
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        match = pattern.match(line)
        if not match:
            continue
        key, value = match.groups()
        if " #" in value and not value.lstrip().startswith(("'", '"')):
            value = value.split(" #", 1)[0]
        out[key] = value.strip().strip("'\"")
    return out


def detect_emudeck(home: Path | None = None, env: Mapping[str, str] | None = None,
                   override: str | Path | None = None) -> EmuDeckLayout:
    home = Path(home or Path.home())
    env = dict(os.environ if env is None else env)
    settings_sh = home / ".config/EmuDeck/settings.sh"
    settings_json = home / ".config/EmuDeck/settings.json"
    values_raw = parse_shell_assignments(settings_sh)
    values = {k: _expand_value(v, home, env) for k, v in values_raw.items()}
    json_data = read_json(settings_json, default={}) or {}
    if isinstance(json_data, dict) and json_data.get("storagePath"):
        values.setdefault("storagePath", str(json_data["storagePath"]))

    layout = EmuDeckLayout(settings_sh=settings_sh if settings_sh.exists() else None,
                           settings_json=settings_json if settings_json.exists() else None)

    configured_roms = Path(values["romsPath"]) if values.get("romsPath") else None
    configured_bios = Path(values["biosPath"]) if values.get("biosPath") else None
    configured_saves = Path(values["savesPath"]) if values.get("savesPath") else None
    configured_tools = Path(values["toolsPath"]) if values.get("toolsPath") else None
    storage = Path(values["storagePath"]) if values.get("storagePath") else None
    emulation_path = Path(values["emulationPath"]) if values.get("emulationPath") else None

    candidates: list[Path] = []
    if override:
        candidates.append(Path(override).expanduser())
    if configured_roms and configured_roms.name == "roms":
        candidates.append(configured_roms.parent)
    if configured_bios and configured_bios.name == "bios":
        candidates.append(configured_bios.parent)
    if configured_saves and configured_saves.name == "saves":
        candidates.append(configured_saves.parent)
    if configured_tools and configured_tools.name == "tools":
        candidates.append(configured_tools.parent)
    if emulation_path:
        candidates.append(emulation_path)
    if storage:
        candidates.append(storage)
        candidates.append(storage / "Emulation")
    candidates.append(home / "Emulation")
    candidates.append(home / "Emulation" / "Emulation")

    def score(candidate: Path) -> tuple[int, int]:
        if not candidate.exists():
            return (-100, 0)
        points = 0
        if (candidate / "roms").is_dir():
            points += 4
        if (candidate / "bios").is_dir():
            points += 2
        if (candidate / "saves").is_dir():
            points += 2
        if (candidate / "tools").is_dir():
            points += 1
        if candidate.name == "Emulation":
            points += 1
        return (points, len(candidate.parts))

    usable = sorted({c.resolve(strict=False) for c in candidates}, key=score, reverse=True)
    active = usable[0] if usable and score(usable[0])[0] > 0 else None
    if active is None:
        return layout

    layout.active_root = active
    layout.roms = configured_roms if configured_roms and configured_roms.exists() else active / "roms"
    layout.bios = configured_bios if configured_bios and configured_bios.exists() else active / "bios"
    layout.saves = configured_saves if configured_saves and configured_saves.exists() else active / "saves"
    layout.tools = configured_tools if configured_tools and configured_tools.exists() else active / "tools"
    layout.detected = any(p and p.exists() for p in (layout.roms, layout.bios, layout.saves))
    if storage and active != storage and str(active).startswith(str(storage) + os.sep):
        layout.warnings.append(
            f"EmuDeck storagePath points at {storage} but the active tree is nested at {active}"
        )
    return layout


class PathContext:
    """Expands catalogue path templates without guessing unresolved roots."""

    def __init__(self, home: Path, env: Mapping[str, str] | None = None,
                 emudeck: EmuDeckLayout | None = None,
                 rom_dirs: list[Path] | None = None,
                 layout: Layout | None = None,
                 family: str | None = None):
        env = dict(os.environ if env is None else env)
        self.home = Path(home)
        self.env = env
        self.emudeck = emudeck or EmuDeckLayout()
        self.layout = layout or resolve_layout(self.home, None, self.emudeck)
        self.rom_dirs = [Path(p).expanduser().resolve(strict=False) for p in (rom_dirs or [])]
        self.family = family or self._guess_family(env)
        if self.family == "windows":
            # Windows emulators keep their config under %APPDATA% and their data
            # under %LOCALAPPDATA%; XDG roots do not exist there.  Mapping the
            # templates instead of hand-writing a Windows row per emulator keeps
            # RetroArch (`{config_home}/retroarch/saves`) correct on both systems,
            # where a `.config` fallback silently pointed at a folder nobody writes.
            appdata = env.get("APPDATA") or str(self.home / "AppData" / "Roaming")
            local = env.get("LOCALAPPDATA") or str(self.home / "AppData" / "Local")
            self.config_home = Path(env.get("XDG_CONFIG_HOME") or appdata)
            self.data_home = Path(env.get("XDG_DATA_HOME") or local)
            self.state_home = Path(env.get("XDG_STATE_HOME") or local)
            self.cache_home = Path(env.get("XDG_CACHE_HOME") or local)
        else:
            self.config_home = Path(env.get("XDG_CONFIG_HOME", self.home / ".config"))
            self.data_home = Path(env.get("XDG_DATA_HOME", self.home / ".local/share"))
            self.state_home = Path(env.get("XDG_STATE_HOME", self.home / ".local/state"))
            self.cache_home = Path(env.get("XDG_CACHE_HOME", self.home / ".cache"))

    @staticmethod
    def _guess_family(env: Mapping[str, str]) -> str:
        """Windows when the process runs there; XDG roots are a POSIX idea.

        An explicit `family` from the detected OS wins; this only covers callers
        that build a context without one.
        """
        if os.name == "nt" and env.get("APPDATA"):
            return "windows"
        return "posix"

    @classmethod
    def create(cls, home: Path | None = None, env: Mapping[str, str] | None = None,
               emulation_root: str | Path | None = None,
               rom_dirs: list[Path] | None = None,
               layout_config: Mapping[str, Any] | None = None,
               family: str | None = None) -> "PathContext":
        home_path = Path(home or Path.home())
        env_map = dict(os.environ if env is None else env)
        emudeck = detect_emudeck(home_path, env_map, override=emulation_root)
        layout = resolve_layout(home_path, layout_config, emudeck)
        return cls(home_path, env_map, emudeck, rom_dirs=rom_dirs, layout=layout, family=family)

    def _base_vars(self) -> dict[str, str]:
        data = {
            "home": str(self.home),
            "config_home": str(self.config_home),
            "xdg_config": str(self.config_home),
            "data_home": str(self.data_home),
            "xdg_data": str(self.data_home),
            "state_home": str(self.state_home),
            "cache_home": str(self.cache_home),
            "layout_root": str(self.layout.root),
            "layout_roms": str(self.layout.roms_root),
            "layout_bios": str(self.layout.bios_root),
            "layout_saves": str(self.layout.saves_root),
            "layout_states": str(self.layout.states_root),
            "layout_tools": str(self.layout.tools_root),
            # Where libretro cores live when they came from the distro rather
            # than from a flatpak or a RetroArch "online updater": Raspberry Pi
            # OS, Debian and Arch all put them in a system directory.
            "libretro_dir": self.env.get("EMULIBRARY_LIBRETRO_DIR", "/usr/lib/libretro"),
        }
        # Windows installs: a catalogue row names the emulator's real binary
        # under Program Files or %LOCALAPPDATA%, because an installer does not
        # put it on PATH and `shutil.which` would report the emulator absent
        # while it runs fine from the Start menu.
        for key, names in (
            ("win_userprofile", ("USERPROFILE",)),
            ("win_appdata", ("APPDATA",)),
            ("win_localappdata", ("LOCALAPPDATA",)),
            ("program_files", ("ProgramFiles", "PROGRAMFILES")),
            ("program_files_x86", ("ProgramFiles(x86)", "PROGRAMFILES(X86)")),
            ("program_data", ("ProgramData", "PROGRAMDATA")),
        ):
            for name in names:
                value = self.env.get(name)
                if value:
                    data[key] = value
                    break

        # Windows emulators default their data to Documents (Dolphin, PCSX2,
        # DuckStation).  The variable only exists when USERPROFILE does, so a
        # POSIX context leaves those rows unresolved instead of inventing a path.
        if "win_userprofile" in data and "win_documents" not in data:
            data["win_documents"] = str(Path(data["win_userprofile"]) / "Documents")

        # macOS roots, only on a Mac, so the catalogue's macOS rows stay
        # unresolved everywhere else. {config_home} stays XDG on a Mac (mGBA and
        # PPSSPP use ~/.config there); emulators that use ~/Library get rows of
        # their own through these.
        if self.family == "macos":
            data["mac_library"] = str(self.home / "Library")
            data["mac_appsupport"] = str(self.home / "Library" / "Application Support")
            data["mac_documents"] = str(self.home / "Documents")

        # Android's shared storage (/storage/emulated/0, as EXTERNAL_STORAGE
        # names it), only on Android, so the catalogue's Android rows stay
        # unresolved everywhere else.  Other apps' Android/data folders sit
        # under it too; whether one may be read depends on the API level.
        if self.family == "android":
            data["android_storage"] = self.env.get("EXTERNAL_STORAGE") or "/storage/emulated/0"

        if self.emudeck.active_root:
            data["emulation_root"] = str(self.emudeck.active_root)
        else:
            data["emulation_root"] = str(self.layout.root)
        for key in ("roms", "bios", "saves", "tools"):
            value = getattr(self.emudeck, key)
            if value:
                data[f"emudeck_{key}"] = str(value)
        return data

    def variables(self, app_id: str | None = None) -> dict[str, str]:
        data = self._base_vars()
        # Flatpak does not exist on Windows; synthesising ~/.var/app there made
        # every flatpak location "resolve" to a path that cannot exist, and the
        # app then reported that dead path as the save/state root.
        if app_id and self.family != "windows":
            base = self.home / ".var/app" / app_id
            data.update({
                "flatpak_config": str(base / "config"),
                "flatpak_data": str(base / "data"),
                "flatpak_cache": str(base / "cache"),
            })
        return data

    def expand(self, template: str, app_id: str | None = None) -> tuple[Path | None, list[str]]:
        values = self.variables(app_id)
        missing: list[str] = []
        try:
            parsed = list(string.Formatter().parse(template))
        except ValueError:
            return None, ["<invalid template>"]
        for _, field_name, _, _ in parsed:
            if field_name is None:
                continue
            root_name = field_name.split(".", 1)[0].split("[", 1)[0]
            if root_name not in values:
                missing.append(root_name)
        if missing:
            return None, sorted(set(missing))
        try:
            rendered = template.format(**values)
        except (KeyError, ValueError, IndexError):
            return None, ["<invalid template>"]
        return Path(os.path.expanduser(rendered)).resolve(strict=False), []

    def all_variables(self) -> list[str]:
        names = set(self.variables("app.example.App"))
        names.update({"win_appdata", "win_localappdata", "win_documents", "win_userprofile",
                      "mac_library", "mac_appsupport", "mac_documents", "android_storage"})
        return sorted(names)

    def foreign_path(self, template: str, family: str) -> tuple[str | None, list[str]]:
        replacements = {
            "windows": {
                "{win_appdata}": "%APPDATA%",
                "{win_localappdata}": "%LOCALAPPDATA%",
                "{win_documents}": "%USERPROFILE%\\Documents",
                "{win_userprofile}": "%USERPROFILE%",
                "{home}": "%USERPROFILE%",
            },
            # What a Mac resolves locally: XDG roots for {config_home} and
            # {data_home}, ~/Library for the mac_ variables.
            "macos": {
                "{mac_appsupport}": "~/Library/Application Support",
                "{mac_library}": "~/Library",
                "{mac_documents}": "~/Documents",
                "{home}": "~",
                "{config_home}": "~/.config",
                "{data_home}": "~/.local/share",
            },
            "android": {"{android_storage}": "/storage/emulated/0"},
        }.get(family, {})
        text = template
        for key, value in replacements.items():
            text = text.replace(key, value)
        remaining = re.findall(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", text)
        if family == "windows":
            text = text.replace("/", "\\")
        return text, sorted(set(remaining))

    def describe(self) -> dict[str, Any]:
        return {
            "home": str(self.home),
            "config_home": str(self.config_home),
            "data_home": str(self.data_home),
            "state_home": str(self.state_home),
            "rom_dirs": [str(p) for p in self.rom_dirs],
            "emudeck": self.emudeck.to_dict(),
            "layout": self.layout.to_dict(),
        }
