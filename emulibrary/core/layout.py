"""EmuLibrary directory-structure presets.

The layout is deliberately separate from emulator installation.  A user can
keep an EmuDeck-shaped tree, mirror a RomM server, use a portable EmuLibrary
folder, or point at independent ROM/BIOS/save roots.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from emulibrary.core.errors import EmuError
from emulibrary.core.util import atomic_write_text, read_json, utc_now

PRESETS: dict[str, dict[str, Any]] = {
    "auto": {
        "label": "Automatic",
        "description": "Use a detected EmuDeck tree, otherwise a portable ~/EmuLibrary tree.",
        "naming": "auto",
    },
    "emudeck": {
        "label": "EmuDeck-compatible",
        "description": "<root>/roms, <root>/bios, <root>/saves and <root>/tools with EmuDeck folder names.",
        "naming": "emudeck",
    },
    "romm": {
        "label": "RomM mirror",
        "description": "<root>/roms/<server fs_slug>, <root>/bios, <root>/saves and <root>/states.",
        "naming": "romm",
    },
    "portable": {
        "label": "Portable EmuLibrary",
        "description": "A self-contained <root> with roms, bios, saves, states and tools.",
        "naming": "romm",
    },
    "custom": {
        "label": "Custom roots",
        "description": "Independent ROM, BIOS, save and state roots; naming can be RomM or EmuDeck.",
        "naming": "romm",
    },
}

ROOT_FIELDS = ("root", "roms_root", "bios_root", "saves_root", "states_root", "tools_root")

# RomM's fs_slug is not always the catalogue id.  The layout calls the preset
# a "RomM mirror", so use the server-facing folder names where they differ.
ROMM_FOLDERS = {
    "gc": "ngc",
}


@dataclass
class Layout:
    requested_preset: str
    preset: str
    root: Path
    roms_root: Path
    bios_root: Path
    saves_root: Path
    states_root: Path
    tools_root: Path
    naming: str
    configured: bool
    detected: bool
    warnings: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_preset": self.requested_preset,
            "preset": self.preset,
            "root": str(self.root),
            "roms_root": str(self.roms_root),
            "bios_root": str(self.bios_root),
            "saves_root": str(self.saves_root),
            "states_root": str(self.states_root),
            "tools_root": str(self.tools_root),
            "naming": self.naming,
            "configured": self.configured,
            "detected": self.detected,
            "exists": self.root.exists(),
            "warnings": self.warnings,
            "created": self.created,
            "presets": [
                {"id": key, **value, "available": True}
                for key, value in PRESETS.items()
            ],
        }


def _expand(value: Any, home: Path) -> Path | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text == "~":
        return Path(home)
    if text.startswith("~/"):
        return Path(home) / text[2:]
    return Path(text).expanduser()


def _safe_path(path: Path, label: str) -> Path:
    path = Path(path).expanduser()
    if not path.is_absolute():
        raise EmuError(
            "LAYOUT_PATH_NOT_ABSOLUTE", f"{label} must be an absolute path",
            http_status=400, details={"field": label, "value": str(path)},
        )
    if path == Path("/"):
        raise EmuError(
            "LAYOUT_PATH_UNSAFE", f"{label} cannot be the filesystem root",
            http_status=400, details={"field": label},
        )
    return path


def normalize_payload(payload: Mapping[str, Any] | None, home: Path) -> dict[str, Any]:
    raw = dict(payload or {})
    preset = str(raw.get("preset") or "auto").strip().lower()
    if preset not in PRESETS:
        raise EmuError(
            "LAYOUT_PRESET_UNKNOWN", f"unknown layout preset '{preset}'",
            http_status=400, details={"presets": list(PRESETS)},
        )
    normalized: dict[str, Any] = {"preset": preset}
    for key in ROOT_FIELDS:
        value = raw.get(key)
        if value in (None, ""):
            continue
        path = _safe_path(_expand(value, home) or Path(str(value)), key)
        normalized[key] = str(path)
    naming = str(raw.get("naming") or "").strip().lower()
    if naming and naming not in {"emudeck", "romm"}:
        raise EmuError("LAYOUT_NAMING_INVALID", "naming must be 'emudeck' or 'romm'", http_status=400)
    if naming:
        normalized["naming"] = naming
    if preset == "custom" and not any(normalized.get(key) for key in ("roms_root", "bios_root", "root")):
        raise EmuError(
            "LAYOUT_CUSTOM_ROOTS_REQUIRED",
            "custom layout needs a root or explicit roms_root/bios_root",
            http_status=400,
        )
    return normalized


def resolve_layout(home: Path, config: Mapping[str, Any] | None, emudeck: Any) -> Layout:
    home = Path(home).expanduser()
    cfg = dict(config or {})
    requested = str(cfg.get("preset") or "auto").strip().lower()
    if requested not in PRESETS:
        requested = "auto"
    detected = bool(getattr(emudeck, "detected", False) and getattr(emudeck, "active_root", None))
    active = getattr(emudeck, "active_root", None) if detected else None
    preset = ("emudeck" if detected else "portable") if requested == "auto" else requested
    if preset == "emudeck":
        root = _expand(cfg.get("root"), home) or (Path(active) if active else home / "Emulation")
    elif preset == "romm":
        root = _expand(cfg.get("root"), home) or home / "RomM"
    else:
        root = _expand(cfg.get("root"), home) or home / "EmuLibrary"
    root = _safe_path(root, "root")
    roms = _expand(cfg.get("roms_root"), home) or root / "roms"
    bios = _expand(cfg.get("bios_root"), home) or root / "bios"
    saves = _expand(cfg.get("saves_root"), home) or root / "saves"
    if preset == "emudeck":
        states = _expand(cfg.get("states_root"), home) or saves
        tools = _expand(cfg.get("tools_root"), home) or root / "tools"
        naming = str(cfg.get("naming") or "emudeck")
    else:
        states = _expand(cfg.get("states_root"), home) or root / "states"
        tools = _expand(cfg.get("tools_root"), home) or root / "tools"
        naming = str(cfg.get("naming") or PRESETS[preset]["naming"])
    if naming not in {"emudeck", "romm"}:
        naming = "romm"
    layout = Layout(
        requested_preset=requested, preset=preset, root=root,
        roms_root=_safe_path(roms, "roms_root"),
        bios_root=_safe_path(bios, "bios_root"),
        saves_root=_safe_path(saves, "saves_root"),
        states_root=_safe_path(states, "states_root"),
        tools_root=_safe_path(tools, "tools_root"),
        naming=naming, configured=bool(config), detected=detected,
    )
    if not layout.root.exists():
        layout.warnings.append(f"layout root does not exist yet: {layout.root}")
    if not layout.roms_root.exists():
        layout.warnings.append(f"ROM root does not exist yet: {layout.roms_root}")
    return layout


def write_config(settings: Any, payload: Mapping[str, Any] | None, *, create: bool = False) -> Layout:
    normalized = normalize_payload(payload, Path(settings.home))
    config_path = Path(settings.config_file)
    data = read_json(config_path, default={})
    if not isinstance(data, dict):
        data = {}
    data["layout"] = normalized
    atomic_write_text(config_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", mode=0o600)
    settings.layout = normalized
    layout = resolve_layout(Path(settings.home), normalized, getattr(settings, "_emudeck_layout", None))
    if create:
        layout.created = create_dirs(layout)
    return layout


def create_dirs(layout: Layout) -> list[str]:
    if not layout.root.is_absolute() or layout.root == Path("/"):
        raise EmuError("LAYOUT_PATH_UNSAFE", "refusing to create an unsafe layout root", http_status=400)
    created: list[str] = []
    for label, path in (
        ("root", layout.root), ("roms", layout.roms_root), ("bios", layout.bios_root),
        ("saves", layout.saves_root), ("states", layout.states_root), ("tools", layout.tools_root),
    ):
        existed = path.exists()
        path.mkdir(parents=True, exist_ok=True)
        if not existed:
            created.append(label)
    return created


def platform_folder(platform: Any, naming: str) -> str:
    key = getattr(platform, "id", "") or str(platform or "")
    if naming == "emudeck":
        return getattr(platform, "emudeck_dir", None) or key
    return ROMM_FOLDERS.get(key, key)


def layout_summary(layout: Layout, platforms: list[Any]) -> dict[str, Any]:
    data = layout.to_dict()
    data["platforms"] = [
        {
            "id": getattr(platform, "id", ""),
            "name": getattr(platform, "name", "") or getattr(platform, "id", ""),
            "folder": platform_folder(platform, layout.naming),
        }
        for platform in platforms
    ]
    data["updated_at"] = utc_now()
    return data
