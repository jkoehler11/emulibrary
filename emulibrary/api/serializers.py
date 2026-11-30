from __future__ import annotations

from typing import Any

from emulibrary.core.catalog import Catalog, EmulatorSpec, PlatformSpec
from emulibrary.core.context import AppContext
from emulibrary.core.detect import Environment, detect_emulator, method_applicability_for_target
from emulibrary.core.osinfo import OsTarget


def platform_summary(catalog: Catalog, platform: PlatformSpec, *,
                     installed_ids: set[str] | None = None) -> dict[str, Any]:
    emulators = catalog.emulators_for_platform(platform.id)
    return {
        "id": platform.id,
        "name": platform.name,
        "short_name": platform.short_name,
        "manufacturer": platform.manufacturer,
        "aliases": platform.aliases,
        "emudeck_dir": platform.emudeck_dir,
        "rom_extensions": platform.rom_extensions,
        "default_emulator": platform.default_emulator,
        "emulator_ids": platform.emulator_ids,
        "emulator_count": len(emulators),
        "installed_emulator_ids": sorted(
            emu.id for emu in emulators if installed_ids is not None and emu.id in installed_ids
        ) if installed_ids is not None else None,
        "bios_group_ids": platform.bios_group_ids,
    }


def emulator_summary(context: AppContext, emulator: EmulatorSpec, env: Environment,
                     target_os: OsTarget | None = None, *,
                     include_installs: bool = False,
                     include_methods: bool = True,
                     include_paths: bool = False) -> dict[str, Any]:
    catalog = context.catalog
    target = target_os or env.os
    local_target = target.family == env.os.family and target.matches(env.os)
    if local_target:
        status = detect_emulator(catalog, emulator, env)
        installed: bool | None = status.installed
        install_state = status.install_state
        installs = status.installs
        binaries = status.binaries
        emudeck = status.emudeck
        preferred = status.preferred_variant
    else:
        installed = None
        install_state = "unknown"
        installs = []
        binaries = []
        emudeck = None
        preferred = None
    methods = [
        method_applicability_for_target(method, env, target)
        for method in emulator.install_methods
    ]

    bios_groups = sorted({
        group.id for platform_id in emulator.platforms
        for group in catalog.bios_groups_for(platform_id)
        if emulator.id in group.required_for or emulator.id in group.recommended_for or not group.required_for
    })
    out = {
        "id": emulator.id,
        "name": emulator.name,
        "kind": emulator.kind,
        "homepage": emulator.homepage,
        "platforms": emulator.platforms,
        "platform_names": [catalog.platforms[p].name for p in emulator.platforms if p in catalog.platforms],
        "installed": installed,
        "install_state": install_state,
        "preferred_variant": preferred,
        "binaries": binaries,
        "emudeck": emudeck,
        "capabilities": emulator.capabilities,
        "bios_group_ids": bios_groups,
        "config_targets": [
            {"id": target.id, "name": target.name, "format": target.format}
            for target in emulator.config_targets.values()
        ],
        "save_location_count": len([l for l in emulator.locations if l.kind in {"save", "memory_card", "state"}]),
        "bios_dir_count": len(emulator.bios_dirs),
        "notes": emulator.notes,
        "sources": emulator.sources,
    }
    if include_installs:
        out["installs"] = installs
    if include_methods:
        out["install_methods"] = methods
    else:
        out["install_method_ids"] = [method.id for method in emulator.install_methods]
    if include_paths:
        out["locations"] = [
            {
                "id": location.id,
                "kind": location.kind,
                "format": location.format,
                "scope": location.scope,
                "mode": location.mode,
                "path": location.path_template,
                "globs": list(location.globs),
                "depth": location.depth,
                "variants": list(location.variants),
                "platforms": list(location.platforms),
                "rom_key": location.rom_key,
                "confidence": location.confidence,
                "note": location.note,
            }
            for location in emulator.locations
        ]
        out["bios_dirs"] = [
            {
                "path": item.path_template,
                "variants": list(item.variants),
                "subdir": item.subdir,
                "platforms": list(item.platforms),
                "confidence": item.confidence,
            }
            for item in emulator.bios_dirs
        ]
        out["config_files"] = [
            {
                "id": target.id,
                "name": target.name,
                "format": target.format,
                "strategy": target.strategy,
                "paths": target.paths,
            }
            for target in emulator.config_targets.values()
        ]
    return out


def installed_emulator_ids(context: AppContext, env: Environment,
                           emulators: list[EmulatorSpec] | None = None) -> set[str]:
    out: set[str] = set()
    for emulator in emulators or list(context.catalog.emulators.values()):
        if detect_emulator(context.catalog, emulator, env).installed:
            out.add(emulator.id)
    return out
