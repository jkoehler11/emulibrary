#!/usr/bin/env python3
"""Give the emulators winget cannot install a real Windows hand-install row.

These four/five have no winget manifest at all (or a broken one), so the honest
Windows contract is "install it yourself; the app detects and launches it".  The
old rows said runtime_support=planned, which made the whole platform read
`unsupported_os` and offered no way forward.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path("/opt/data/workspace/emulibrary")
COPIES = [ROOT / "data" / "catalog.json", ROOT / "emulibrary" / "data" / "catalog.json"]

MANUAL: dict[str, tuple[list[str], str, str]] = {
    # id: (binary paths, download page, note)
    "dolphin": (
        ["{program_files}/Dolphin-x64/Dolphin.exe",
         "{win_localappdata}/Dolphin-x64/Dolphin.exe",
         "C:/Dolphin-x64/Dolphin.exe"],
        "https://dolphin-emu.org/download/",
        "winget's Dolphin package is 5.0 (2016) and its download currently 403s; "
        "use the dev build from dolphin-emu.org.",
    ),
    "rpcs3": (
        ["{win_localappdata}/rpcs3/rpcs3.exe", "C:/rpcs3/rpcs3.exe",
         "{program_files}/RPCS3/rpcs3.exe"],
        "https://rpcs3.net/download",
        "RPCS3 publishes no winget manifest; download the Windows build and extract it.",
    ),
    "ryujinx": (
        ["{win_localappdata}/Programs/Ryujinx/Ryujinx.exe",
         "{program_files}/Ryujinx/Ryujinx.exe", "C:/Ryujinx/Ryujinx.exe"],
        "https://ryujinx.app/",
        "Ryujinx was removed from winget; a hand-downloaded build is detected and launched.",
    ),
    "eden": (
        ["{win_localappdata}/Programs/Eden/Eden.exe", "C:/Eden/Eden.exe"],
        "https://eden-emu.dev/",
        "Eden publishes no winget manifest; the Switch 2 builds are its forks.",
    ),
    "flycast": (
        ["C:/flycast/flycast.exe", "{program_files}/flycast/flycast.exe",
         "{win_localappdata}/flycast/flycast.exe"],
        "https://github.com/flyinghead/flycast/releases",
        "Flycast publishes no winget manifest; download the Windows zip.",
    ),
    "snes9x": (
        ["{program_files}/Snes9x/snes9x-x64.exe", "C:/Snes9x/snes9x-x64.exe"],
        "https://www.snes9x.com/downloads.php",
        "Snes9x publishes no winget manifest; RetroArch with snes9x is the app-installable alternative.",
    ),
    "lime3ds": (
        ["{win_localappdata}/Programs/Lime3DS/lime3ds.exe"],
        "https://github.com/Lime3DS/Lime3DS/releases",
        "Lime3DS publishes no winget manifest; Azahar is the app-installable 3DS emulator.",
    ),
}


def patch(path: Path) -> list[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    changed: list[str] = []
    for emulator in data["emulators"]:
        emu_id = emulator["id"]
        if emu_id not in MANUAL:
            continue
        binaries, page, note = MANUAL[emu_id]
        emulator["binaries_windows"] = binaries
        methods = emulator.setdefault("install_methods", [])
        row = next((m for m in methods
                    if "windows" in ((m.get("os") or {}).get("families") or [])), None)
        if row is None:
            row = {"id": "manual", "type": "manual", "os": {"families": ["windows"]}}
            methods.append(row)
        row["runtime_support"] = "manual"
        row["confidence"] = "documented"
        row["source"] = page
        row["notes"] = [note]
        changed.append(emu_id)
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return changed


if __name__ == "__main__":
    for copy in COPIES:
        print(copy, patch(copy))
    print("equal:", COPIES[0].read_bytes() == COPIES[1].read_bytes())
