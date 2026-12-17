from __future__ import annotations

import functools
import os
import shutil
import sys
import tempfile
import textwrap
import time
from pathlib import Path

from emulibrary.core.context import AppContext
from emulibrary.core.detect import Environment, snapshot
from emulibrary.core.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "emulibrary" / "data"
SCRATCH = Path(os.environ.get("EMULIB_TEST_TMP")
               or Path(tempfile.gettempdir()) / "emulibrary-tests")
SCRATCH.mkdir(parents=True, exist_ok=True)


def host_path(*dirs: Path | str) -> str:
    """A PATH holding the given directories and nothing of the host's but python3.

    Appending the real PATH lets the host's own tools answer: a machine with
    Flatpak and Dolphin installed then fails every "not installed" assertion.
    The fake tools are Python scripts started through ``/usr/bin/env python3``,
    so python3 is the one host binary they need.
    """
    if os.name == "nt":
        return os.pathsep.join([*map(str, dirs), os.environ.get("PATH", "")])
    return os.pathsep.join([*map(str, dirs), str(_hostbin())])


@functools.cache
def _hostbin() -> Path:
    hostbin = Path(tempfile.mkdtemp(prefix="hostbin-", dir=str(SCRATCH)))
    (hostbin / "python3").symlink_to(shutil.which("python3") or sys.executable)
    return hostbin


def tempdir(prefix: str = "emulibrary-test-") -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix, dir=str(SCRATCH)))


def cleanup(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def test_env(home: Path) -> dict[str, str]:
    """A clean environment for tests: XDG roots follow the fake home."""
    env = dict(os.environ)
    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
    })
    return env


def write(path: Path, data: bytes | str = b"") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_bytes(data)
    return path


def make_context(home: Path, *, rom_dirs: list[Path] | None = None,
                 state_dir: Path | None = None, read_only: bool = False,
                 data_dir: Path | None = None) -> AppContext:
    settings = Settings(
        home=home,
        data_dir=data_dir or DATA_DIR,
        state_dir=state_dir or (home / ".emulibrary-state"),
        config_file=home / "config.json",
        rom_dirs=rom_dirs or [],
        read_only=read_only,
        env=test_env(home),
    )
    return AppContext(settings)


def make_env(context: AppContext, *, path_env: str | None = None) -> Environment:
    return snapshot(context.path_ctx, context.os, context.catalog,
                    path_env=path_env or host_path())


def make_flatpak(bin_dir: Path, state_file: Path) -> Path:
    script = bin_dir / "flatpak"
    script.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json, sys, time
            STATE = %r
            def load():
                try:
                    return json.load(open(STATE))
                except Exception:
                    return []
            def save(value):
                json.dump(value, open(STATE, "w"))
            args = sys.argv[1:]
            if not args:
                sys.exit(0)
            command = args[0]
            if command == "--version":
                print("Flatpak 1.15.99")
                sys.exit(0)
            if command == "list":
                for app in load():
                    print("%%s\\t2409\\tstable\\tsystem" %% app)
                sys.exit(0)
            if command == "remotes":
                print("flathub\\thttps://flathub.org/repo/flathub.flatpakrepo")
                sys.exit(0)
            if command == "remote-add":
                print("remote ready")
                sys.exit(0)
            if command == "install":
                app = args[-1]
                print("Looking for matches...")
                print("Installing %%s..." %% app)
                time.sleep(0.15)
                apps = load()
                if app not in apps:
                    apps.append(app)
                    save(apps)
                print("Installed %%s" %% app)
                sys.exit(0)
            if command == "info":
                app = args[-1]
                if app in load():
                    print("ID: %%s" %% app)
                    print("Ref: app/%%s/x86_64/stable" %% app)
                    print("Version: 2409")
                    print("Branch: stable")
                    sys.exit(0)
                print("not installed", file=sys.stderr)
                sys.exit(1)
            sys.exit(2)
            """
        ) % str(state_file),
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def make_winget(bin_dir: Path, state_file: Path) -> Path:
    """A fake `winget` that records installs in a JSON state file.

    Mirrors the parts of App Installer the provider depends on: `--version`,
    `list --id <id> --exact` (a table, or "No installed package found"), and
    `install --id <id>` which either installs or fails with an exit code that the
    provider must not trust on its own.
    """
    script = bin_dir / "winget"
    script.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            import json, sys
            STATE = %r
            def load():
                try:
                    return json.load(open(STATE))
                except Exception:
                    return {}
            def save(value):
                json.dump(value, open(STATE, "w"))
            args = sys.argv[1:]
            if not args:
                sys.exit(0)
            if args[0] == "--version":
                print("v1.29.380")
                sys.exit(0)
            def opt(name):
                return args[args.index(name) + 1] if name in args else ""
            if args[0] == "list":
                package = opt("--id")
                state = load()
                version = (state.get("installed") or {}).get(package)
                if version:
                    print("Name                Id                          Version   Available Source")
                    print("-----------------------------------------------------------------------")
                    print("RetroArch           %%-27s %%s             winget" %% (package, version))
                    sys.exit(0)
                print("No installed package found matching input criteria.")
                sys.exit(0)
            if args[0] in {"install", "upgrade"}:
                package = opt("--id")
                state = load()
                if state.get("fail"):
                    if state.get("elevation"):
                        print("Starting package install...")
                        print("The installer will request to run as administrator. Expect a prompt.")
                        print("You cancelled the installation.")
                        sys.exit(1)
                    print("Installer failed with exit code: 1603")
                    sys.exit(1)
                print("Found %%-20s [%%s]" %% ("App", package))
                print("Downloading https://example.invalid/%%s" %% package)
                print("Successfully installed")
                state.setdefault("installed", {})[package] = state.get("version", "1.20.0")
                save(state)
                sys.exit(0)
            sys.exit(0)
            """
        ) % str(state_file),
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def wait_job(manager, job_id: str, timeout: float = 10.0) -> dict:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        job = manager.get(job_id).to_dict()
        if job["state"] in {"succeeded", "failed", "cancelled", "planned"}:
            return job
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish in {timeout}s: {manager.get(job_id).to_dict()}")


def emudeck_layout(home: Path, *, nested: bool = True) -> Path:
    if nested:
        root = home / "Emulation" / "Emulation"
        storage = home / "Emulation"
    else:
        root = home / "Emulation"
        storage = root
    for name in ("roms", "bios", "saves", "tools"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (home / ".config/EmuDeck").mkdir(parents=True, exist_ok=True)
    (home / ".config/EmuDeck/settings.sh").write_text(
        f'storagePath="{storage}"\n'
        f'romsPath="{root}/roms"\n'
        f'biosPath="{root}/bios"\n'
        f'savesPath="{root}/saves"\n'
        f'toolsPath="{root}/tools"\n',
        encoding="utf-8",
    )
    return root
