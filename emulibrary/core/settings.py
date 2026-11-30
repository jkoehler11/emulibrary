from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from emulibrary.core.util import parse_bool, read_json

PACKAGE_DATA_DIR = Path(__file__).resolve().parent.parent / "data"


@dataclass
class Settings:
    home: Path
    data_dir: Path
    state_dir: Path
    config_file: Path
    emulation_root: Path | None = None
    rom_dirs: list[Path] = field(default_factory=list)
    read_only: bool = False
    api_token: str | None = None
    admin_token: str | None = None
    auto_approve_configs: bool = False
    install_scope: str = "user"
    allow_sudo: bool = False
    max_save_bytes: int = 64 * 1024 * 1024
    detection_ttl: float = 10.0
    http_host: str = "127.0.0.1"
    http_port: int = 8765
    layout: dict[str, Any] = field(default_factory=dict)
    env: dict[str, str] | None = field(default=None, repr=False, compare=False)
    extra: dict[str, Any] = field(default_factory=dict)
    _emudeck_layout: Any = field(default=None, init=False, repr=False, compare=False)

    @property
    def db_path(self) -> Path:
        return self.state_dir / "emulibrary.db"

    @property
    def backups_dir(self) -> Path:
        return self.state_dir / "backups"

    @classmethod
    def from_env(cls, home: Path | None = None) -> "Settings":
        home_path = Path(home or os.environ.get("EMULIB_HOME") or Path.home()).expanduser()
        env = os.environ
        data_dir = Path(env.get("EMULIB_DATA_DIR") or PACKAGE_DATA_DIR).expanduser()
        state_env = env.get("EMULIB_STATE_DIR")
        if state_env:
            state_dir = Path(state_env).expanduser()
        else:
            xdg_state = env.get("XDG_STATE_HOME") or str(home_path / ".local/state")
            state_dir = Path(xdg_state).expanduser() / "emulibrary"
        config_file = Path(env.get("EMULIB_CONFIG_FILE") or (home_path / ".config/emulibrary/config.json")).expanduser()
        file_data = read_json(config_file, default={}) or {}
        if not isinstance(file_data, dict):
            file_data = {}

        emulation_root = env.get("EMULIB_EMULATION_ROOT") or file_data.get("emulation_root")
        rom_dirs_raw = env.get("EMULIB_ROM_DIRS")
        if rom_dirs_raw:
            rom_dirs = [Path(p).expanduser() for p in rom_dirs_raw.split(os.pathsep) if p.strip()]
        else:
            rom_dirs = [Path(p).expanduser() for p in (file_data.get("rom_dirs") or [])]
        install_cfg = file_data.get("install") or {}
        scope = env.get("EMULIB_INSTALL_SCOPE") or install_cfg.get("scope") or "user"
        if scope not in {"user", "system"}:
            scope = "user"
        allow_sudo = parse_bool(env.get("EMULIB_ALLOW_SUDO"), parse_bool(install_cfg.get("allow_sudo"), False))
        try:
            max_save = int(env.get("EMULIB_MAX_SAVE_BYTES", file_data.get("max_save_bytes", 64 * 1024 * 1024)))
        except (TypeError, ValueError):
            max_save = 64 * 1024 * 1024
        try:
            ttl = float(env.get("EMULIB_DETECTION_TTL", file_data.get("detection_ttl", 10.0)))
        except (TypeError, ValueError):
            ttl = 10.0

        return cls(
            home=home_path,
            data_dir=data_dir,
            state_dir=state_dir,
            config_file=config_file,
            emulation_root=Path(emulation_root).expanduser() if emulation_root else None,
            rom_dirs=rom_dirs,
            read_only=parse_bool(env.get("EMULIB_READ_ONLY"), False),
            api_token=env.get("EMULIB_API_TOKEN") or None,
            admin_token=env.get("EMULIB_ADMIN_TOKEN") or None,
            auto_approve_configs=parse_bool(env.get("EMULIB_CONFIG_AUTO_APPROVE"), False),
            install_scope=scope,
            allow_sudo=allow_sudo,
            max_save_bytes=max_save,
            detection_ttl=ttl,
            http_host=env.get("EMULIB_HTTP_HOST", "127.0.0.1"),
            http_port=int(env.get("EMULIB_HTTP_PORT", "8765")),
            layout=file_data.get("layout") if isinstance(file_data.get("layout"), dict) else {},
            extra=file_data,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "home": str(self.home),
            "data_dir": str(self.data_dir),
            "state_dir": str(self.state_dir),
            "config_file": str(self.config_file),
            "emulation_root": str(self.emulation_root) if self.emulation_root else None,
            "rom_dirs": [str(p) for p in self.rom_dirs],
            "layout": dict(self.layout),
            "read_only": self.read_only,
            "auto_approve_configs": self.auto_approve_configs,
            "install_scope": self.install_scope,
            "allow_sudo": self.allow_sudo,
            "max_save_bytes": self.max_save_bytes,
            "detection_ttl": self.detection_ttl,
            "auth": {
                "api_token": bool(self.api_token),
                "admin_token": bool(self.admin_token),
            },
        }
