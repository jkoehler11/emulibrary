#!/usr/bin/env python3
"""Add the Windows install/launch contract to the emulibrary catalogue.

Every winget package id and every install path in this file was read off a real
install on Windows 11 (see the release notes for the probe), not inferred:
winget resolves `<publisher>.<package>`, and each package's binary lands in
Program Files, the WinGet Links shim directory, or (RetroArch) the drive root.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CATALOG_COPIES = [ROOT / "data" / "catalog.json", ROOT / "emulibrary" / "data" / "catalog.json"]
LAUNCH_COPIES = [ROOT / "data" / "launch.json", ROOT / "emulibrary" / "data" / "launch.json"]

LINKS = "{win_localappdata}/Microsoft/WinGet/Links"

# emulator id -> (winget package id, [binary paths], optional extra method fields)
WINGET: dict[str, tuple[str, list[str], dict]] = {
    "retroarch": ("Libretro.RetroArch",
                  ["C:/RetroArch-Win64/retroarch.exe", f"{LINKS}/retroarch.exe"], {}),
    "pcsx2": ("PCSX2Team.PCSX2", ["{program_files}/PCSX2/pcsx2-qt.exe"], {}),
    "duckstation": ("Stenzek.DuckStation", [f"{LINKS}/DuckStation.exe", f"{LINKS}/duckstation-qt-x64-ReleaseLTCG.exe"], {}),
    "ppsspp": ("PPSSPPTeam.PPSSPP",
               ["{program_files}/PPSSPP/PPSSPPWindows64.exe", "{program_files}/PPSSPP/PPSSPPWindows.exe"], {}),
    "mgba": ("JeffreyPfau.mGBA", ["{program_files}/mGBA/mGBA.exe"], {}),
    "melonds": ("melonDS.melonDS", [f"{LINKS}/melonDS.exe"], {}),
    "azahar": ("AzaharEmu.Azahar", ["{program_files}/Azahar/azahar.exe"], {}),
    "cemu": ("Cemu.Cemu", [f"{LINKS}/Cemu.exe"], {}),
    "xemu": ("xemu-project.xemu", [f"{LINKS}/xemu.exe"], {}),
    "ares": ("ares-emulator.ares", [f"{LINKS}/ares.exe"], {}),
    "desmume": ("DeSmuMETeam.DeSmuME", [f"{LINKS}/DeSmuME.exe"], {}),
    # MAME's winget manifest is a portable zip that refuses to install without a
    # location, so the plan passes one it owns.
    "mame": ("MAMEdev.MAME", ["{win_localappdata}/emulibrary/winget/mame/mame.exe"],
             {"location": "{win_localappdata}/emulibrary/winget/mame"}),
}

# Windows launch contracts. `select` mirrors the Linux row where the emulator
# needs a disc image rather than the file RomM stored.
LAUNCH_WINDOWS: dict[str, dict] = {
    "retroarch": {
        "args": ["{rom_path}"],
        "core": {
            "required": True,
            "args": ["-L", "{core_path}"],
            "dirs": ["C:/RetroArch-Win64/cores", "{win_localappdata}/RetroArch-Win64/cores"],
            "platform_cores": {},   # filled from the Linux row: the core names are the same
        },
        "notes": ["The winget RetroArch package installs the app without cores; install one per platform."],
    },
    "dolphin": {"args": ["-e", "{rom_path}"]},
    "pcsx2": {"args": ["{rom_path}"], "notes": ["PCSX2 2.x takes the disc image as its only argument on Windows."]},
    "duckstation": {"args": ["{rom_path}"]},
    "ppsspp": {"args": ["{rom_path}"]},
    "mgba": {"args": ["{rom_path}"]},
    "melonds": {"args": ["{rom_path}"]},
    "azahar": {"args": ["{rom_path}"]},
    "cemu": {"args": ["-g", "{rom_path}"]},
    "xemu": {"args": ["-dvd_path", "{rom_path}"], "select": "iso"},
    "ares": {"args": ["{rom_path}"]},
    "desmume": {"args": ["{rom_path}"]},
    "mame": {"args": ["{rom_path}"]},
    "rpcs3": {"args": ["{rom_path}"]},
    "ryujinx": {"args": ["{rom_path}"]},
    "eden": {"args": ["{rom_path}"]},
    "flycast": {"args": ["{rom_path}"]},
    "snes9x": {"args": ["{rom_path}"]},
    "lime3ds": {"args": ["{rom_path}"]},
    "xenia": {"args": ["{rom_path}"], "notes": ["Xenia Canary opens a .iso/.xex directly."]},
}

XENIA = {
    "id": "xenia",
    "name": "Xenia",
    "kind": "standalone",
    "homepage": "https://xenia.jp/",
    "platforms": ["xbox360"],
    "binaries": [],
    "binaries_windows": [f"{LINKS}/xenia_canary.exe"],
    "launcher_ids": ["xenia_canary"],
    "install_methods": [],
    "locations": [],
    "bios_dirs": [],
    "config_targets": [],
    "capabilities": {"saves": False, "bios": False, "configs": False},
    "notes": [
        "Windows-only Xbox 360 emulator. The catalogue previously mapped xbox360 to "
        "RetroArch, which has no Xbox 360 core and could never launch a game.",
    ],
    "sources": [{"url": "https://xenia.jp/", "confidence": "documented"}],
}


def winget_method(package: str, extra: dict) -> dict:
    method = {
        "id": "winget",
        "type": "winget",
        "packages": {"windows": package},
        "scope": "user",
        "os": {"families": ["windows"]},
        "runtime_support": "supported",
        "confidence": "documented",
        "source": "https://github.com/microsoft/winget-pkgs",
        "notes": ["Installed through App Installer (winget), which ships with Windows 11."],
    }
    method.update(extra)
    return method


def patch_catalog(path: Path) -> list[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    changed: list[str] = []
    for emulator in data["emulators"]:
        emu_id = emulator["id"]
        if emu_id in WINGET:
            package, binaries, extra = WINGET[emu_id]
            methods = emulator.setdefault("install_methods", [])
            others = [m for m in methods if m.get("type") != "winget"]
            # A wings method goes first: it is the only path the app can run.
            methods[:] = [winget_method(package, extra)] + others
            emulator["binaries_windows"] = binaries
            # The old Windows row claimed installer support was "planned", which
            # reported the whole row as unsupported_os.  It is now a manual
            # fallback beside the winget method.
            for method in methods[1:]:
                families = (method.get("os") or {}).get("families") or []
                if "windows" in families:
                    method["runtime_support"] = "manual"
                    method["notes"] = [
                        "Install this emulator by hand from its own site; emulibrary detects "
                        "the installer's binary afterwards.",
                    ]
            changed.append(emu_id)
    ids = {e["id"] for e in data["emulators"]}
    if "xenia" not in ids:
        entry = json.loads(json.dumps(XENIA))
        entry["install_methods"] = [winget_method("Xenia.XeniaCanary", {})]
        data["emulators"].append(entry)
        changed.append("xenia(new)")
    for platform in data["platforms"]:
        if platform["id"] == "xbox360":
            platform["default_emulator"] = "xenia"
            platform["emulator_ids"] = ["xenia"]
            changed.append("platform:xbox360")
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return changed


def patch_launch(path: Path) -> list[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    emulators = data["emulators"]
    # A launch row is only reachable through a catalogue emulator. Creating one
    # for an id the catalogue lacks is how an orphan `shadps4` row (the
    # catalogue's PS4 emulator is shadPS5) shipped unnoticed.
    known = {e["id"] for e in json.loads(CATALOG_COPIES[0].read_text(encoding="utf-8"))["emulators"]}
    changed: list[str] = []
    for emu_id, block in LAUNCH_WINDOWS.items():
        if emu_id not in known:
            print(f"skipping launch row for {emu_id}: not in the catalogue")
            continue
        row = emulators.get(emu_id)
        if row is None:
            row = emulators[emu_id] = {"runtime_support": "supported"}
        windows = dict(block)
        core = windows.get("core")
        if isinstance(core, dict) and not core.get("platform_cores"):
            # The core names are identical across platforms; only the file
            # suffix differs, and that is decided by the host family.
            linux_core = ((row.get("linux") or {}).get("core") or {})
            if linux_core.get("platform_cores"):
                core["platform_cores"] = linux_core["platform_cores"]
        row["windows"] = windows
        changed.append(emu_id)
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return changed


if __name__ == "__main__":
    for path in CATALOG_COPIES:
        print("catalog", path.name, patch_catalog(path))
    for path in LAUNCH_COPIES:
        print("launch", path.name, patch_launch(path))
    print("copies equal:",
          all((CATALOG_COPIES[0].read_bytes() == CATALOG_COPIES[1].read_bytes(),
               LAUNCH_COPIES[0].read_bytes() == LAUNCH_COPIES[1].read_bytes())))
