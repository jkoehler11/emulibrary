from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def read_json(path: Path, default: Any = None) -> Any:
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def atomic_write_bytes(path: Path, data: bytes, mode: int = 0o644) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def atomic_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def md5_file(path: Path, limit: int | None = None) -> str:
    digest = hashlib.md5()
    _hash_into(path, digest, limit)
    return digest.hexdigest()


def sha1_file(path: Path, limit: int | None = None) -> str:
    digest = hashlib.sha1()
    _hash_into(path, digest, limit)
    return digest.hexdigest()


def sha256_file(path: Path, limit: int | None = None) -> str:
    digest = hashlib.sha256()
    _hash_into(path, digest, limit)
    return digest.hexdigest()


def _hash_into(path: Path, digest: Any, limit: int | None) -> None:
    remaining = limit
    with Path(path).open("rb") as fh:
        while True:
            chunk_size = 1024 * 1024
            if remaining is not None:
                if remaining <= 0:
                    break
                chunk_size = min(chunk_size, remaining)
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_relative_to(path: Path, root: Path) -> bool:
    try:
        Path(path).resolve(strict=False).relative_to(Path(root).resolve(strict=False))
        return True
    except (ValueError, OSError):
        return False


def safe_component(name: str, fallback: str = "save", max_length: int = 180) -> str:
    """Make a single safe filename component, without inventing a new identity."""
    value = unicodedata.normalize("NFKC", str(name)).strip()
    value = value.replace("\x00", "")
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", value)
    value = re.sub(r"\s+", " ", value).strip().strip(".")
    if not value or value in {".", ".."}:
        value = fallback
    reserved = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    if value.split(".")[0].upper() in reserved:
        value = f"_{value}"
    return value[:max_length].rstrip(" .") or fallback


def safe_relative(rel: str) -> Path:
    """Validate a client-supplied relative path and return it as a Path."""
    raw = str(rel).replace("\\", "/")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ValueError("absolute paths are not allowed")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError("parent traversal is not allowed")
    if not parts:
        raise ValueError("empty path")
    return Path(*parts)


def safe_join(root: Path, rel: str | Path) -> Path:
    rel_path = safe_relative(str(rel))
    target = (Path(root) / rel_path).resolve(strict=False)
    if not is_relative_to(target, root):
        raise ValueError("path escapes its root")
    return target


def format_bytes(value: int | None) -> str:
    if value is None:
        return "unknown"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{value} B"


def normalize_unicode(value: str) -> str:
    return unicodedata.normalize("NFC", value)


def parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


# Windows gives every console child a console of its own, and Windows 11 routes
# those to the default terminal application: a tool's `--version` becomes a
# Terminal window that takes focus.  Probes run on a timer, so they must never
# ask for one.
CREATE_NO_WINDOW = 0x08000000


def quiet_spawn() -> dict[str, Any]:
    """``subprocess`` keywords that keep a child out of sight.

    Empty off Windows: a POSIX child inherits the terminal it was started from
    and can only be given one by asking for it explicitly.
    """
    if sys.platform != "win32":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    return {"creationflags": CREATE_NO_WINDOW, "startupinfo": startupinfo}


BUNDLE_ENV_VARS = ("LD_LIBRARY_PATH", "PYTHONHOME", "PYTHONPATH")


def host_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """The environment for a host command, without the app bundle's loader vars.

    An AppImage or PyInstaller launcher exports LD_LIBRARY_PATH (and sometimes
    PYTHONHOME/PYTHONPATH) for its own tree.  Children such as `flatpak` then
    load the bundle's glib/ostree against the host's installed binaries and
    die with a symbol lookup error, so every emulator looks absent.  Keep the
    user's normal loader path untouched; strip only when the environment says
    it came from a bundle.
    """
    out = dict(os.environ if env is None else env)
    library_path = out.get("LD_LIBRARY_PATH") or ""
    bundled = bool(out.get("APPDIR") or out.get("APPIMAGE"))
    if not bundled and library_path:
        bundled = any(
            marker in part
            for part in library_path.split(os.pathsep)
            for marker in ("/.mount_", "_internal")
        )
    if bundled:
        for name in BUNDLE_ENV_VARS:
            out.pop(name, None)
    return out


@dataclass
class CmdResult:
    cmd: list[str]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and self.error is None


def run(cmd: Iterable[str], timeout: float = 10.0, env: dict[str, str] | None = None,
        cwd: Path | None = None, stdin_data: str | None = None) -> CmdResult:
    argv = [str(c) for c in cmd]
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=host_env(env),
            cwd=str(cwd) if cwd else None,
            input=stdin_data,
            check=False,
            **quiet_spawn(),
        )
        return CmdResult(argv, completed.returncode, completed.stdout or "", completed.stderr or "")
    except subprocess.TimeoutExpired as exc:
        return CmdResult(
            argv,
            124,
            (exc.stdout or "") if isinstance(exc.stdout, str) else "",
            (exc.stderr or "") if isinstance(exc.stderr, str) else "",
            timed_out=True,
            error=f"timed out after {timeout}s",
        )
    except FileNotFoundError:
        return CmdResult(argv, 127, error="command not found")
    except OSError as exc:
        return CmdResult(argv, 126, error=str(exc))


def which(binary: str, path: str | None = None) -> Path | None:
    found = shutil.which(binary, path=path)
    return Path(found) if found else None


def runtime_path(home: Path | str | None, path: str | None = None,
                 env: dict[str, str] | None = None) -> str:
    """PATH plus the per-user binary directories a desktop session may not export.

    A GUI app started by systemd, a session manager or SSH inherits only the
    system PATH, so a binary the catalogue says to drop in ~/.local/bin stays
    invisible: the emulator reads as missing while it runs fine from a terminal.
    """
    environ = os.environ if env is None else env
    raw = environ.get("PATH", "") if path is None else path
    parts = [part for part in raw.split(os.pathsep) if part]
    if home:
        for candidate in (Path(home) / ".local/bin", Path(home) / "bin"):
            text = str(candidate)
            if text not in parts:
                parts.append(text)
    # Windows has the same problem in a different place: winget links portable
    # packages into %LOCALAPPDATA%\Microsoft\WinGet\Links, which no installer
    # adds to PATH.
    local_appdata = environ.get("LOCALAPPDATA") or environ.get("LocalAppData")
    if local_appdata:
        links = str(Path(local_appdata) / "Microsoft" / "WinGet" / "Links")
        if links not in parts:
            parts.append(links)
    return os.pathsep.join(parts)


def backup_path(source: Path, backup_root: Path, reason: str = "") -> dict[str, Any]:
    """Copy a file or directory into a timestamped backup folder with a manifest."""
    source = Path(source)
    stamp = utc_stamp()
    dest_dir = Path(backup_root) / f"{stamp}-{uuid.uuid4().hex[:6]}"
    dest_dir.mkdir(parents=True, exist_ok=False)
    dest = dest_dir / safe_component(source.name, fallback="backup")
    if source.is_dir():
        shutil.copytree(source, dest, symlinks=True)
        kind = "dir"
        size = sum(p.stat().st_size for p in source.rglob("*") if p.is_file())
    else:
        shutil.copy2(source, dest)
        kind = "file"
        size = source.stat().st_size
    manifest = {
        "created_at": utc_now(),
        "reason": reason,
        "source": str(source),
        "backup": str(dest),
        "kind": kind,
        "size_bytes": size,
        "sha256": sha256_file(source) if kind == "file" else None,
    }
    write_json(dest_dir / "manifest.json", manifest)
    return {
        "directory": str(dest_dir),
        "path": str(dest),
        "manifest": str(dest_dir / "manifest.json"),
        "created_at": manifest["created_at"],
        "size_bytes": size,
        "sha256": manifest["sha256"],
    }


def walk_limited(root: Path, max_depth: int = 2, max_entries: int = 20000,
                 skip_names: set[str] | None = None) -> Iterator[Path]:
    """Yield files beneath root without following directory symlinks or escaping depth."""
    root = Path(root)
    if not root.is_dir():
        return
    skip = skip_names or {".git", "node_modules", "__pycache__"}
    count = 0
    base_depth = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        depth = len(current.parts) - base_depth
        if depth >= max_depth:
            dirnames[:] = []
        dirnames[:] = [
            d for d in dirnames
            if d not in skip and not os.path.islink(current / d)
        ]
        for filename in filenames:
            count += 1
            if count > max_entries:
                return
            candidate = current / filename
            if candidate.is_symlink() and not candidate.exists():
                continue
            yield candidate


def dir_size(path: Path, max_entries: int = 50000) -> tuple[int, int]:
    total = 0
    count = 0
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        dirnames[:] = [d for d in dirnames if not os.path.islink(Path(dirpath) / d)]
        for filename in filenames:
            try:
                total += (Path(dirpath) / filename).stat().st_size
            except OSError:
                pass
            count += 1
            if count >= max_entries:
                return total, count
    return total, count


_email_like = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def is_email(value: str) -> bool:
    return bool(_email_like.match(value))


def retry(operation, attempts: int = 3, delay: float = 0.5):
    last: Exception | None = None
    for index in range(attempts):
        try:
            return operation()
        except Exception as exc:  # noqa: BLE001 - retry boundary
            last = exc
            if index + 1 < attempts:
                time.sleep(delay * (2 ** index))
    assert last is not None
    raise last
