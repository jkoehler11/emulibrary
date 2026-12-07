from __future__ import annotations

from pathlib import Path
from typing import Any

from emulibrary.core.catalog import Catalog
from emulibrary.core.configdb import ConfigStore
from emulibrary.core.detect import Environment, EnvironmentCache
from emulibrary.core.errors import EmuError
from emulibrary.core.installs import JobManager
from emulibrary.core.osinfo import detect_os, load_os_catalog
from emulibrary.core.paths import PathContext
from emulibrary.core.settings import Settings


class AppContext:
    def __init__(self, settings: Settings):
        self.settings = settings
        settings.state_dir.mkdir(parents=True, exist_ok=True)
        self.catalog = Catalog.load(settings.data_dir, strict=True)
        self.os = detect_os()
        self.os_data = load_os_catalog(settings.data_dir)
        self.path_ctx = PathContext.create(
            home=settings.home,
            env=settings.env,
            emulation_root=settings.emulation_root,
            rom_dirs=settings.rom_dirs,
            layout_config=settings.layout,
            family=self.os.family,
        )
        settings._emudeck_layout = self.path_ctx.emudeck
        self.env_cache = EnvironmentCache(
            self.path_ctx, self.os, self.catalog,
            ttl=settings.detection_ttl, os_data=self.os_data,
        )
        self.configs = ConfigStore(settings.db_path)
        self.config_seed = self.configs.seed_builtins(self.catalog.builtin_configs)
        self.jobs = JobManager(settings.db_path, settings.state_dir)

    def env(self, refresh: bool = False) -> Environment:
        return self.env_cache.get(refresh=refresh)

    def cheevos(self):
        """RetroAchievements sign-in over the emulators' own configuration files."""
        from emulibrary.core.cheevos import Cheevos

        return Cheevos(
            self.catalog, self.env(), read_only=self.settings.read_only,
            backups_root=self.settings.state_dir / "backups",
        )

    def refresh(self) -> Environment:
        return self.env_cache.get(refresh=True)

    def layout(self) -> dict[str, Any]:
        from emulibrary.core.layout import layout_summary

        return layout_summary(self.path_ctx.layout, list(self.catalog.platforms.values()))

    def set_layout(self, payload: dict[str, Any], *, create: bool = False) -> dict[str, Any]:
        from emulibrary.core.layout import layout_summary, write_config

        layout = write_config(self.settings, payload, create=create)
        self.path_ctx = PathContext.create(
            home=self.settings.home,
            env=self.settings.env,
            emulation_root=self.settings.emulation_root,
            rom_dirs=self.settings.rom_dirs,
            layout_config=self.settings.layout,
            family=self.os.family,
        )
        self.settings._emudeck_layout = self.path_ctx.emudeck
        self.env_cache.path_ctx = self.path_ctx
        self.env_cache._value = None
        self.env_cache._at = 0.0
        return layout_summary(layout, list(self.catalog.platforms.values()))

    def close(self) -> None:
        self.jobs.close()
        self.configs.close()

    def guard_writable(self) -> None:
        if self.settings.read_only:
            raise EmuError(
                "READ_ONLY",
                "emulibrary is running in read-only mode",
                http_status=403,
                remediation="Unset EMULIB_READ_ONLY to allow imports, config applies, and installs.",
            )

    def system_summary(self, refresh: bool = False) -> dict[str, Any]:
        env = self.env(refresh=refresh)
        return {
            "version": __import__("emulibrary").__version__,
            "os": env.os.to_dict(),
            "os_known": env.os_known,
            "device": env.device.to_dict(),
            "tools": env.tools,
            "flatpak": {
                "available": env.tool("flatpak")["available"],
                "app_count": len(env.flatpak_apps),
                "remotes": env.flatpak_remotes,
            },
            "emudeck": self.path_ctx.emudeck.to_dict(),
            "layout": self.layout(),
            "paths": self.path_ctx.describe(),
            "settings": self.settings.to_dict(),
            "catalog": self.catalog.summary(),
            "config_db": self.configs.stats(),
            "read_only": self.settings.read_only,
            "warnings": env.warnings,
            "generated_at": env.generated_at,
        }
