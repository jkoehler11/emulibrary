from __future__ import annotations

import hashlib
import json
import os
import shutil
import queue
import re
import shlex
import signal
import sqlite3
import subprocess
import tarfile
import threading
import time
import zipfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from emulibrary.core.catalog import Catalog, EmulatorSpec, InstallMethodSpec
from emulibrary.core.detect import Environment
from emulibrary.core.errors import EmuError
from emulibrary.core.osinfo import READ_ONLY_DISTROS
from emulibrary.core.util import (
    atomic_write_bytes,
    host_env,
    quiet_spawn,
    safe_component,
    sha256_bytes,
    utc_now,
    which,
)

INSTALL_SCHEMA = """
CREATE TABLE IF NOT EXISTS install_jobs (
    id TEXT PRIMARY KEY,
    emulator TEXT NOT NULL,
    method_id TEXT,
    method_type TEXT,
    scope TEXT,
    dry_run INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL,
    phase TEXT,
    progress INTEGER NOT NULL DEFAULT 0,
    plan TEXT,
    messages TEXT NOT NULL DEFAULT '[]',
    result TEXT,
    error TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_state ON install_jobs(state);
CREATE INDEX IF NOT EXISTS idx_jobs_emulator ON install_jobs(emulator);
"""

TERMINAL_STATES = {"succeeded", "failed", "cancelled", "planned"}


@dataclass
class InstallStep:
    id: str
    phase: str
    description: str
    command: list[str] | None = None
    requires_root: bool = False
    timeout: int = 1800

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "phase": self.phase,
            "description": self.description,
            "command": list(self.command) if self.command else None,
            "command_display": shlex.join(self.command) if self.command else None,
            "requires_root": self.requires_root,
            "timeout": self.timeout,
        }


@dataclass
class InstallPlan:
    emulator: str
    method_id: str
    method_type: str
    scope: str
    applicable: bool
    reason: str | None
    already_installed: bool
    steps: list[InstallStep]
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    remediation: str | None = None
    provider_data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "emulator": self.emulator,
            "method": self.method_id,
            "method_type": self.method_type,
            "scope": self.scope,
            "applicable": self.applicable,
            "reason": self.reason,
            "already_installed": self.already_installed,
            "steps": [step.to_dict() for step in self.steps],
            "warnings": self.warnings,
            "notes": self.notes,
            "remediation": self.remediation,
        }


def _run_env(env: Environment) -> dict[str, str]:
    out = host_env()
    out.update({
        "HOME": str(env.path_ctx.home),
        "XDG_CONFIG_HOME": str(env.path_ctx.config_home),
        "XDG_DATA_HOME": str(env.path_ctx.data_home),
        "XDG_STATE_HOME": str(env.path_ctx.state_home),
        "XDG_CACHE_HOME": str(env.path_ctx.cache_home),
        "PATH": env.path_env,
    })
    return out


def _manager_command(manager: str, package: str) -> tuple[list[str], list[str]]:
    if manager == "pacman":
        return ["pacman", "-S", "--noconfirm", package], ["pacman", "-Q", package]
    if manager == "apt-get":
        return ["apt-get", "install", "-y", package], ["dpkg", "-s", package]
    if manager == "apt":
        return ["apt", "install", "-y", package], ["dpkg", "-s", package]
    if manager == "dnf":
        return ["dnf", "install", "-y", package], ["rpm", "-q", package]
    if manager == "zypper":
        return ["zypper", "--non-interactive", "install", package], ["rpm", "-q", package]
    if manager == "brew":
        return ["brew", "install", package], ["brew", "list", package]
    raise EmuError("PACKAGE_MANAGER_UNSUPPORTED", f"unsupported package manager {manager}", http_status=501)


def _package_available(manager: str, package: str, env: Environment) -> bool:
    checks = {
        "pacman": ["pacman", "-Si", package],
        "apt-cache": ["apt-cache", "show", package],
        "dnf": ["dnf", "info", "-q", package],
        "zypper": ["zypper", "--non-interactive", "info", package],
        "brew": ["brew", "info", package],
    }
    if manager in {"apt-get", "apt"}:
        checker = "apt-cache"
    else:
        checker = manager
    command = checks.get(checker)
    if not command or not which(checker, env.path_env):
        return False
    from emulibrary.core.util import run
    result = run(command, timeout=12, env=_run_env(env))
    return result.ok


def _root_prefix(env: Environment, allow_sudo: bool) -> tuple[list[str], str | None]:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return [], None
    if allow_sudo:
        from emulibrary.core.util import run
        probe = run(["sudo", "-n", "true"], timeout=4, env=_run_env(env))
        if probe.ok:
            return ["sudo", "-n"], None
    return [], "root privileges are required; emulibrary does not prompt for a password"


def build_flatpak_plan(emulator: EmulatorSpec, method: InstallMethodSpec, env: Environment,
                       *, scope: str | None, allow_sudo: bool) -> InstallPlan:
    app_id = method.app_id
    if not app_id:
        return InstallPlan(emulator.id, method.id, method.type, scope or "user", False,
                           "FLATPAK_APP_ID_MISSING", False, [], remediation="Fix the catalogue entry.")
    if not env.tool("flatpak")["available"]:
        return InstallPlan(
            emulator.id, method.id, "flatpak", scope or method.scope or "user", False,
            "FLATPAK_NOT_AVAILABLE", False, [],
            remediation="Install Flatpak first, then retry.",
            notes=["Flatpak is the recommended Linux install path because it is distro-independent."],
        )
    chosen_scope = scope or method.scope or "user"
    if chosen_scope not in {"user", "system"}:
        chosen_scope = "user"
    installed = app_id in env.flatpak_apps
    remote_present = any(r.get("name") == (method.remote or "flathub") for r in env.flatpak_remotes)
    steps: list[InstallStep] = []
    warnings: list[str] = []
    if not installed:
        if not remote_present:
            remote = method.remote or "flathub"
            steps.append(InstallStep(
                "ensure-remote", "preflight",
                f"Add the {remote} remote for the {chosen_scope} installation",
                ["flatpak", "remote-add", f"--{chosen_scope}", "--if-not-exists", remote,
                 "https://flathub.org/repo/flathub.flatpakrepo"],
                timeout=300,
            ))
            warnings.append(f"flathub is not configured for {chosen_scope} installs; the plan adds it first")
        steps.append(InstallStep(
            "install", "installing",
            f"Install {app_id} from Flathub",
            ["flatpak", "install", f"--{chosen_scope}", "--noninteractive", method.remote or "flathub", app_id],
            requires_root=chosen_scope == "system",
            timeout=1800,
        ))
        if chosen_scope == "system":
            warnings.append("system-scope Flatpak may require polkit authorization; the API will report AUTHORIZATION_REQUIRED instead of prompting")
    steps.append(InstallStep(
        "verify", "verifying",
        f"Verify that {app_id} is installed",
        ["flatpak", "info", app_id],
        timeout=60,
    ))
    return InstallPlan(
        emulator.id, method.id, "flatpak", chosen_scope, True, None, installed, steps,
        warnings=warnings,
        notes=["User-scope Flatpak installs require no sudo and are the default."],
        provider_data={"app_id": app_id, "remote": method.remote or "flathub"},
    )


def build_system_plan(emulator: EmulatorSpec, method: InstallMethodSpec, env: Environment,
                      *, scope: str | None, allow_sudo: bool) -> InstallPlan:
    # SteamOS ships pacman and Bazzite ships dnf, but both root filesystems are
    # read-only and replaced by every update: a package install fails, or
    # vanishes with the next update. Say so, rather than "no package name".
    read_only = READ_ONLY_DISTROS.get((env.os.distro or "").lower())
    if read_only:
        return InstallPlan(emulator.id, method.id, "system", "system", False,
                           "SYSTEM_READ_ONLY", False, [], remediation=read_only)
    package = method.package_for(env.os)
    if not package:
        return InstallPlan(emulator.id, method.id, "system", "system", False,
                           "PACKAGE_NAME_MISSING", False, [],
                           remediation=f"No package name is registered for {env.os.distro}.")
    manager = method.manager
    if not manager:
        for candidate in ("pacman", "apt-get", "dnf", "zypper", "brew"):
            if env.tool(candidate)["available"]:
                manager = candidate
                break
    if not manager:
        return InstallPlan(emulator.id, method.id, "system", "system", False,
                           "PACKAGE_MANAGER_NOT_AVAILABLE", False, [])
    if not _package_available(manager, package, env):
        return InstallPlan(
            emulator.id, method.id, "system", "system", False,
            "PACKAGE_NOT_FOUND", False, [],
            remediation=f"`{package}` is not available from {manager} on this distro/version. Use the Flatpak method instead.",
        )
    prefix, root_error = _root_prefix(env, allow_sudo)
    if root_error:
        return InstallPlan(
            emulator.id, method.id, "system", "system", False,
            "NEEDS_SUDO", False, [],
            remediation=f"Run `sudo {manager} install {package}` manually, or use the Flatpak method.",
        )
    install_command, verify_command = _manager_command(manager, package)
    steps = [
        InstallStep("install", "installing", f"Install {package} using {manager}",
                    prefix + install_command, requires_root=True, timeout=1800),
        InstallStep("verify", "verifying", f"Verify {package} is installed",
                    verify_command, timeout=60),
    ]
    return InstallPlan(
        emulator.id, method.id, "system", "system", True, None, False, steps,
        notes=["Native distro packages are distro/version-specific; Flatpak is preferred for portability."],
        provider_data={"manager": manager, "package": package},
    )


def build_appimage_plan(emulator: EmulatorSpec, method: InstallMethodSpec, env: Environment,
                        *, scope: str | None, allow_sudo: bool) -> InstallPlan:
    def refused(reason: str, remediation: str | None = None) -> InstallPlan:
        return InstallPlan(emulator.id, method.id, "appimage", "user", False, reason, False, [], remediation=remediation)

    if method.repo and method.asset:
        release, problem = latest_github_release(method.repo, method.asset if method.prerelease else None)
        if release is None:
            return refused("RELEASE_FEED_UNAVAILABLE", problem)
        asset = _portable_asset(release, method.asset)
        if asset is None:
            return refused("RELEASE_ASSET_MISSING",
                           f"The latest release ({release.get('tag_name')}) publishes no matching archive.")
        method = replace(method, url=asset["url"], sha256=asset["sha256"],
                         binary_name=method.binary_name or asset["name"])
    if not method.url:
        return refused("APPIMAGE_URL_MISSING")
    if not method.sha256:
        return InstallPlan(
            emulator.id, method.id, "appimage", "user", False,
            "UNVERIFIED_DOWNLOAD_REFUSED", False, [],
            remediation="Add a SHA-256 checksum to the catalogue entry; emulibrary refuses unverified downloads.",
        )
    filename = safe_component(method.binary_name or Path(urllib.parse.urlparse(method.url).path).name or f"{emulator.id}.AppImage")
    destination = env.path_ctx.data_home / "emulibrary" / "appimages" / emulator.id / filename
    steps = [
        InstallStep("download", "downloading", f"Download {method.url}", None, timeout=1800),
        InstallStep("verify", "verifying", "Verify the SHA-256 checksum", None, timeout=60),
        InstallStep("install", "installing", f"Install the AppImage at {destination}", None, timeout=60),
    ]
    return InstallPlan(
        emulator.id, method.id, "appimage", "user", True, None, False, steps,
        provider_data={"url": method.url, "sha256": method.sha256.lower(), "destination": str(destination)},
    )


def _winget_installed(package: str, env: Environment) -> tuple[bool, str | None]:
    """Is `package` installed, and at which version?

    `winget list --id <id> --exact` prints a fixed-width table whose columns are
    Name / Id / Version / Available / Source.  The id column is the only stable
    anchor, so match that and take the first version-looking token after it --
    never the exit code, which is 0 for "no installed package matches" as well.
    """
    from emulibrary.core.util import run
    result = run(
        ["winget", "list", "--id", package, "--exact", "--accept-source-agreements",
         "--disable-interactivity"],
        timeout=120, env=_run_env(env),
    )
    text = result.stdout or ""
    for line in text.splitlines():
        lowered = line.lower()
        if package.lower() not in lowered:
            continue
        if "no installed package" in lowered:
            continue
        match = re.search(r"\b(\d+(?:\.\d+){1,3})\b", line)
        return True, match.group(1) if match else None
    return False, None


def build_winget_plan(emulator: EmulatorSpec, method: InstallMethodSpec, env: Environment,
                      *, scope: str | None, allow_sudo: bool) -> InstallPlan:
    """Windows installs through App Installer's `winget`.

    The catalogue entry carries the package id in `packages` keyed by OS family,
    so one catalogue file describes both platforms.  Silently accepting the
    agreements and disabling interactivity keeps the job non-interactive, and the
    plan always ends with a `list` verification because a winget exit code is not
    proof that the emulator is there.
    """
    package = method.package_for(env.os) or method.package
    chosen_scope = scope or method.scope or "user"
    if not package:
        return InstallPlan(emulator.id, method.id, "winget", chosen_scope, False,
                           "WINGET_PACKAGE_ID_MISSING", False, [],
                           remediation="Add the winget package id to the catalogue entry.")
    if not env.tool("winget")["available"]:
        return InstallPlan(
            emulator.id, method.id, "winget", chosen_scope, False,
            "WINGET_NOT_AVAILABLE", False, [],
            remediation="Install App Installer (winget) from the Microsoft Store, then retry.",
            notes=["winget ships with Windows 11 through the App Installer package."],
        )
    installed, version = _winget_installed(package, env)
    steps: list[InstallStep] = []
    if not installed:
        argv = ["winget", "install", "--id", package, "--exact", "--silent",
                "--accept-package-agreements", "--accept-source-agreements",
                "--disable-interactivity"]
        location = None
        if method.location:
            resolved, missing = env.path_ctx.expand(method.location)
            if resolved is not None and not missing:
                location = resolved
        if location is not None:
            # A portable-zip manifest answers "This package requires an install
            # location" and installs nothing without this.
            location.mkdir(parents=True, exist_ok=True)
            argv += ["--location", str(location)]
        steps.append(InstallStep(
            "install", "installing", f"Install {package} with winget",
            argv, timeout=3600,
        ))
    steps.append(InstallStep(
        "verify", "verifying", f"Verify that {package} is installed",
        ["winget", "list", "--id", package, "--exact", "--accept-source-agreements",
         "--disable-interactivity"],
        timeout=180,
    ))
    return InstallPlan(
        emulator.id, method.id, "winget", chosen_scope, True, None, installed, steps,
        notes=["winget installs user-scope builds where the package allows it; "
               "an installer that needs elevation reports AUTHORIZATION_REQUIRED."],
        provider_data={"package_id": package, "version": version},
    )


_RELEASE_CACHE: dict[str, tuple[float, dict[str, Any] | None, str]] = {}
_RELEASE_TTL = 300.0


def latest_github_release(repo: str, prerelease_asset: str | None = None) -> tuple[dict[str, Any] | None, str]:
    """The repository's newest release, cached for a few minutes.

    With `prerelease_asset`, the newest one with an asset matching that pattern,
    test builds included: GitHub's "latest" leaves those out.

    GitHub publishes a `digest` per asset (`sha256:…`); that is the checksum the
    plan verifies against, so an archive is only ever installed when the release
    itself names its hash.
    """
    now = time.time()
    key = f"{repo} {prerelease_asset or ''}"
    cached = _RELEASE_CACHE.get(key)
    if cached and now - cached[0] < _RELEASE_TTL:
        return cached[1], cached[2]
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/releases" + ("?per_page=10" if prerelease_asset else "/latest"),
        headers={"User-Agent": "emulibrary/1", "Accept": "application/vnd.github+json"},
    )
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            release = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        reason = ("GitHub rate-limited the release check" if exc.code in (403, 429)
                  else f"GitHub answered {exc.code} for {repo}")
        _RELEASE_CACHE[key] = (now, None, reason)
        return None, reason
    except Exception as exc:  # noqa: BLE001 - a feed failure is a message
        reason = f"{type(exc).__name__}: {exc}"
        _RELEASE_CACHE[key] = (now, None, reason[:300])
        return None, reason[:300]
    reason = ""
    if prerelease_asset:
        release = next((item for item in release if not item.get("draft")
                        and _portable_asset(item, prerelease_asset)), None)
        if release is None:
            reason = f"None of {repo}'s newest releases has a build for this system"
    _RELEASE_CACHE[key] = (now, release, reason)
    return release, reason


def _portable_asset(release: dict[str, Any], pattern: str) -> dict[str, Any] | None:
    regex = re.compile(pattern or "")
    for asset in release.get("assets") or []:
        name = str(asset.get("name") or "")
        if not regex.search(name):
            continue
        digest = str(asset.get("digest") or "")
        sha = digest.split(":", 1)[1].lower() if digest.lower().startswith("sha256:") else ""
        return {
            "name": name,
            "url": str(asset.get("browser_download_url") or ""),
            "size": int(asset.get("size") or 0),
            "sha256": sha,
            "version": str(release.get("tag_name") or ""),
        }
    return None


def build_portable_plan(emulator: EmulatorSpec, method: InstallMethodSpec, env: Environment,
                        *, scope: str | None, allow_sudo: bool) -> InstallPlan:
    """Install one emulator from its own GitHub release archive.

    Some emulators publish neither a winget manifest nor a Flatpak: RPCS3 and
    Flycast ship a Windows archive per release and nothing else.  The download is
    verified against the asset's published SHA-256 — no hash, no install.
    """
    chosen_scope = scope or method.scope or "user"
    if method.url and method.sha256 and method.dest:
        # A release published somewhere that is not GitHub — Dolphin serves its
        # builds from its own download host, with no release API to ask.  The
        # catalogue pins the URL and the hash, the same way a package manifest
        # does, so the bytes are still verified before anything is unpacked.
        dest_path, missing = env.path_ctx.expand(str(method.dest))
        if dest_path is None:
            return InstallPlan(emulator.id, method.id, "portable_zip", chosen_scope, False,
                               "DEST_UNRESOLVED", False, [],
                               remediation=f"Unresolved path variables: {', '.join(missing)}")
        installed = any((dest_path / name).is_file() for name in (method.binaries or []))
        steps: list[InstallStep] = []
        if not installed:
            steps.append(InstallStep("download", "downloading", f"Download {method.url.rsplit('/', 1)[-1]}",
                                     None, timeout=3600))
            steps.append(InstallStep("verify", "verifying", "Verify the pinned SHA-256", None, timeout=120))
            steps.append(InstallStep("extract", "installing", f"Unpack into {dest_path}", None, timeout=600))
        steps.append(InstallStep("verify-binary", "verifying",
                                 "Verify the emulator executable is in place", None, timeout=60))
        return InstallPlan(
            emulator.id, method.id, "portable_zip", chosen_scope, True, None, installed, steps,
            notes=[f"Installs from {method.url} (pinned SHA-256)."],
            provider_data={"url": str(method.url), "sha256": str(method.sha256),
                           "dest": str(dest_path), "binaries": list(method.binaries or []),
                           "asset": str(method.url).rsplit("/", 1)[-1], "version": None},
        )
    if not method.repo or not method.asset or not method.dest:
        return InstallPlan(emulator.id, method.id, "portable_zip", chosen_scope, False,
                           "PORTABLE_SPEC_INCOMPLETE", False, [],
                           remediation="Add repo+asset or url+sha256, and dest, to the catalogue entry.")
    release, reason = latest_github_release(method.repo, method.asset if method.prerelease else None)
    if release is None:
        return InstallPlan(emulator.id, method.id, "portable_zip", chosen_scope, False,
                           "RELEASE_FEED_UNAVAILABLE", False, [], remediation=reason)
    asset = _portable_asset(release, method.asset)
    if asset is None:
        return InstallPlan(
            emulator.id, method.id, "portable_zip", chosen_scope, False,
            "RELEASE_ASSET_MISSING", False, [],
            remediation=f"The latest release ({release.get('tag_name')}) publishes no matching archive.",
        )
    if not asset["sha256"]:
        return InstallPlan(
            emulator.id, method.id, "portable_zip", chosen_scope, False,
            "UNVERIFIED_DOWNLOAD_REFUSED", False, [],
            remediation="The release publishes no SHA-256 for this asset; emulibrary will not install it.",
        )
    dest, missing = env.path_ctx.expand(str(method.dest))
    if dest is None:
        return InstallPlan(emulator.id, method.id, "portable_zip", chosen_scope, False,
                           "DEST_UNRESOLVED", False, [],
                           remediation=f"Unresolved path variables: {', '.join(missing)}")
    installed = any((dest / name).is_file() for name in (method.binaries or []))
    steps: list[InstallStep] = []
    if not installed:
        steps.append(InstallStep("download", "downloading", f"Download {asset['name']}", None, timeout=3600))
        steps.append(InstallStep("verify", "verifying", "Verify the published SHA-256", None, timeout=120))
        steps.append(InstallStep("extract", "installing", f"Unpack {asset['name']} into {dest}", None, timeout=600))
    steps.append(InstallStep("verify-binary", "verifying",
                             "Verify the emulator executable is in place", None, timeout=60))
    return InstallPlan(
        emulator.id, method.id, "portable_zip", chosen_scope, True, None, installed, steps,
        notes=[f"Installs from {method.repo} release {asset['version']}."],
        provider_data={"url": asset["url"], "sha256": asset["sha256"], "dest": str(dest),
                       "binaries": list(method.binaries or []), "asset": asset["name"],
                       "version": asset["version"]},
    )


def build_plan(catalog: Catalog, emulator: EmulatorSpec, method: InstallMethodSpec,
               env: Environment, *, scope: str | None = None,
               allow_sudo: bool = False) -> InstallPlan:
    if not method.applies_to(env.os):
        return InstallPlan(
            emulator.id, method.id, method.type, scope or "user", False,
            "OS_NOT_SUPPORTED", False, [],
            remediation=f"This method does not apply to {env.os.canonical}.",
        )
    if method.runtime_support == "planned":
        return InstallPlan(
            emulator.id, method.id, method.type, scope or "user", False,
            "OS_NOT_SUPPORTED_YET", False, [],
            remediation="Runtime installation support for this OS is planned; emulibrary will not run unverified installers.",
        )
    if method.runtime_support == "manual" or method.type == "manual":
        return InstallPlan(
            emulator.id, method.id, "manual", scope or "user", False,
            "MANUAL_INSTALL_REQUIRED", False, [],
            remediation="Install this emulator manually; emulibrary detects it afterwards."
                        + (f" Get it from {method.source}" if method.source else ""),
            notes=method.notes,
            provider_data={"source": method.source} if method.source else {},
        )
    if method.type == "flatpak":
        return build_flatpak_plan(emulator, method, env, scope=scope, allow_sudo=allow_sudo)
    if method.type == "system":
        return build_system_plan(emulator, method, env, scope=scope, allow_sudo=allow_sudo)
    if method.type == "appimage":
        return build_appimage_plan(emulator, method, env, scope=scope, allow_sudo=allow_sudo)
    if method.type == "winget":
        return build_winget_plan(emulator, method, env, scope=scope, allow_sudo=allow_sudo)
    if method.type == "portable_zip":
        return build_portable_plan(emulator, method, env, scope=scope, allow_sudo=allow_sudo)
    if method.type == "mac_app":
        return InstallPlan(
            emulator.id, method.id, method.type, scope or "user", False,
            "PROVIDER_NOT_IMPLEMENTED", False, [],
            remediation="Mac apps are installed by the native library; from Python, install it by hand"
                        + (f" from {method.source}." if method.source else "."),
        )
    if method.type == "brew":
        return InstallPlan(
            emulator.id, method.id, method.type, scope or "user", False,
            "PROVIDER_NOT_IMPLEMENTED", False, [],
            remediation="The brew provider is planned; use a manual install for now.",
        )
    return InstallPlan(emulator.id, method.id, method.type, scope or "user", False,
                       "PROVIDER_NOT_IMPLEMENTED", False, [], remediation="No provider is registered for this method.")


def resolve_plan(catalog: Catalog, emulator: EmulatorSpec, env: Environment,
                 *, method_id: str | None = None, scope: str | None = None,
                 allow_sudo: bool = False) -> InstallPlan:
    methods = [m for m in emulator.install_methods if m.applies_to(env.os)]
    if method_id:
        method = next((m for m in emulator.install_methods if m.id == method_id), None)
        if not method:
            raise EmuError("INSTALL_METHOD_NOT_FOUND", f"{emulator.name} has no install method '{method_id}'", http_status=404)
        return build_plan(catalog, emulator, method, env, scope=scope, allow_sudo=allow_sudo)
    if not methods:
        raise EmuError(
            "NO_INSTALL_METHOD", f"no install method is registered for {emulator.name} on {env.os.canonical}",
            http_status=409,
        )
    order = {"flatpak": 0, "system": 1, "winget": 2, "portable_zip": 3, "mac_app": 4, "appimage": 5,
             "manual": 6, "brew": 7}
    methods.sort(key=lambda m: (not m.preferred, order.get(m.type, 9), m.id))
    first_plan = None
    for method in methods:
        plan = build_plan(catalog, emulator, method, env, scope=scope, allow_sudo=allow_sudo)
        if first_plan is None:
            first_plan = plan
        if plan.applicable:
            return plan
    assert first_plan is not None
    return first_plan


class Job:
    def __init__(self, manager: "JobManager", row: sqlite3.Row):
        self.manager = manager
        self.id = row["id"]
        self.emulator = row["emulator"]
        self.method_id = row["method_id"]
        self.method_type = row["method_type"]
        self.scope = row["scope"]
        self.dry_run = bool(row["dry_run"])
        self.state = row["state"]
        self.phase = row["phase"]
        self.progress = row["progress"]
        self.plan = json.loads(row["plan"]) if row["plan"] else None
        self.messages = json.loads(row["messages"] or "[]")
        self.result = json.loads(row["result"]) if row["result"] else None
        self.error = json.loads(row["error"]) if row["error"] else None
        self.cancel_requested = bool(row["cancel_requested"])
        self.created_at = row["created_at"]
        self.started_at = row["started_at"]
        self.finished_at = row["finished_at"]
        self._cancel_event = threading.Event()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "emulator": self.emulator,
            "method": self.method_id,
            "method_type": self.method_type,
            "scope": self.scope,
            "dry_run": self.dry_run,
            "state": self.state,
            "phase": self.phase,
            "progress": self.progress,
            "plan": self.plan,
            "messages": self.messages,
            "result": self.result,
            "error": self.error,
            "cancel_requested": self.cancel_requested,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }

    def add_message(self, level: str, code: str, message: str,
                    remediation: str | None = None, *, persist: bool = True) -> None:
        item = {"at": utc_now(), "level": level, "code": code, "message": message}
        if remediation:
            item["remediation"] = remediation
        self.messages.append(item)
        if len(self.messages) > 500:
            self.messages = self.messages[-500:]
        self.manager._append_log(self.id, item)
        if persist:
            self.manager._persist(self)

    def set_phase(self, phase: str, progress: int | None = None) -> None:
        self.phase = phase
        if progress is not None:
            self.progress = max(0, min(100, progress))
        self.manager._persist(self)

    def set_progress(self, progress: int) -> None:
        self.progress = max(0, min(100, progress))
        self.manager._persist(self)

    def request_cancel(self) -> None:
        self.cancel_requested = True
        self._cancel_event.set()
        self.manager._persist(self)


class JobManager:
    def __init__(self, db_path: Path | str, state_dir: Path | str, *, max_workers: int = 2):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_dir = Path(state_dir)
        (self.state_dir / "jobs").mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(INSTALL_SCHEMA)
            self._conn.commit()
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="emulibrary-install")
        self._active: dict[str, Job] = {}
        self._recover_interrupted()

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
        with self._lock:
            self._conn.close()

    def _recover_interrupted(self) -> None:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM install_jobs WHERE state IN ('queued','running','cancelling')"
            ).fetchall()
            for row in rows:
                self._conn.execute(
                    "UPDATE install_jobs SET state='failed', phase='interrupted', finished_at=?, error=? WHERE id=?",
                    (utc_now(), json.dumps({"code": "JOB_INTERRUPTED", "message": "emulibrary stopped while this job was running"}), row["id"]),
                )
            self._conn.commit()

    def _append_log(self, job_id: str, item: dict[str, Any]) -> None:
        path = self.state_dir / "jobs" / f"{job_id}.log"
        try:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _persist(self, job: Job) -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE install_jobs SET state=?, phase=?, progress=?, messages=?, result=?,
                   error=?, cancel_requested=?, started_at=?, finished_at=? WHERE id=?""",
                (
                    job.state, job.phase, job.progress, json.dumps(job.messages),
                    json.dumps(job.result) if job.result is not None else None,
                    json.dumps(job.error) if job.error is not None else None,
                    1 if job.cancel_requested else 0, job.started_at, job.finished_at, job.id,
                ),
            )
            self._conn.commit()

    def _insert(self, job: Job) -> None:
        with self._lock:
            self._conn.execute(
                """INSERT INTO install_jobs
                   (id, emulator, method_id, method_type, scope, dry_run, state, phase, progress,
                    plan, messages, result, error, cancel_requested, created_at, started_at, finished_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    job.id, job.emulator, job.method_id, job.method_type, job.scope,
                    1 if job.dry_run else 0, job.state, job.phase, job.progress,
                    json.dumps(job.plan), json.dumps(job.messages),
                    json.dumps(job.result) if job.result is not None else None,
                    json.dumps(job.error) if job.error is not None else None,
                    1 if job.cancel_requested else 0, job.created_at, job.started_at, job.finished_at,
                ),
            )
            self._conn.commit()

    def create(self, emulator: EmulatorSpec, plan: InstallPlan, env: Environment, *,
               dry_run: bool = False, on_success=None) -> dict[str, Any]:
        job_id = "job_" + uuid.uuid4().hex[:12]
        now = utc_now()
        if plan.already_installed:
            state = "succeeded"
            phase = "done"
            progress = 100
            result = {"installed": True, "already_installed": True, "method": plan.method_id}
            error = None
        elif dry_run:
            state = "planned"
            phase = "done"
            progress = 0
            result = {"dry_run": True, "plan": plan.to_dict()}
            error = None
        elif not plan.applicable:
            state = "failed"
            phase = "preflight"
            progress = 0
            result = None
            error = {"code": plan.reason or "INSTALL_NOT_APPLICABLE", "message": "installation is not applicable", "remediation": plan.remediation}
        else:
            state = "queued"
            phase = "queued"
            progress = 0
            result = None
            error = None
        row = {
            "id": job_id, "emulator": emulator.id, "method_id": plan.method_id,
            "method_type": plan.method_type, "scope": plan.scope, "dry_run": 1 if dry_run else 0,
            "state": state, "phase": phase, "progress": progress, "plan": json.dumps(plan.to_dict()),
            "messages": "[]", "result": json.dumps(result) if result is not None else None,
            "error": json.dumps(error) if error is not None else None, "cancel_requested": 0,
            "created_at": now, "started_at": now if state != "queued" else None,
            "finished_at": now if state in TERMINAL_STATES else None,
        }
        # sqlite3.Row is read-only; build the initial row, then read it back.
        with self._lock:
            self._conn.execute(
                """INSERT INTO install_jobs
                   (id, emulator, method_id, method_type, scope, dry_run, state, phase, progress,
                    plan, messages, result, error, cancel_requested, created_at, started_at, finished_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                tuple(row[key] for key in (
                    "id", "emulator", "method_id", "method_type", "scope", "dry_run", "state",
                    "phase", "progress", "plan", "messages", "result", "error",
                    "cancel_requested", "created_at", "started_at", "finished_at",
                )),
            )
            self._conn.commit()
            db_row = self._conn.execute("SELECT * FROM install_jobs WHERE id=?", (job_id,)).fetchone()
        job = Job(self, db_row)
        if state == "succeeded":
            job.add_message("info", "ALREADY_INSTALLED", f"{emulator.name} is already installed via {plan.method_id}.")
        elif state == "planned":
            job.add_message("info", "PLAN_READY", "Dry run: no changes were made.")
        elif state == "failed":
            job.add_message("error", plan.reason or "INSTALL_NOT_APPLICABLE",
                            "Installation is not applicable.", plan.remediation)
        else:
            job.add_message("info", "QUEUED", f"Installation of {emulator.name} is queued.")
            # Register before submitting so a cancel between submit and _run
            # mutates the same object the worker will use.
            self._active[job_id] = job
            self._executor.submit(self._run, job_id, emulator, plan, job, env, on_success)
        return job.to_dict()

    def _get_row(self, job_id: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute("SELECT * FROM install_jobs WHERE id=?", (job_id,)).fetchone()

    def get(self, job_id: str) -> Job:
        row = self._get_row(job_id)
        if not row:
            raise EmuError("JOB_NOT_FOUND", f"install job {job_id} was not found", http_status=404)
        job = self._active.get(job_id)
        return job if job else Job(self, row)

    def list(self, *, emulator: str | None = None, state: str | None = None,
             limit: int = 50) -> dict[str, Any]:
        query = "SELECT * FROM install_jobs"
        conditions = []
        params: list[Any] = []
        if emulator:
            conditions.append("emulator=?")
            params.append(emulator)
        if state:
            conditions.append("state=?")
            params.append(state)
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return {"jobs": [Job(self, row).to_dict() for row in rows], "count": len(rows)}

    def cancel(self, job_id: str) -> dict[str, Any]:
        job = self.get(job_id)
        if job.state in TERMINAL_STATES:
            raise EmuError("JOB_TERMINAL", f"job is already {job.state}", http_status=409)
        job.state = "cancelling"
        job.request_cancel()
        job.add_message("warning", "CANCEL_REQUESTED", "Cancellation requested.")
        if job.state == "cancelling" and job.id not in self._active:
            job.state = "cancelled"
            job.phase = "done"
            job.progress = 100
            job.finished_at = utc_now()
            job.add_message("warning", "CANCELLED", "Job was cancelled before it started.")
            self._persist(job)
        return job.to_dict()

    def _run(self, job_id: str, emulator: EmulatorSpec, plan: InstallPlan,
             job: Job, env: Environment, on_success) -> None:
        self._active[job_id] = job
        job.state = "running"
        job.phase = "preflight"
        job.started_at = utc_now()
        job.set_progress(5)
        job.add_message("info", "STARTING", f"Starting {plan.method_type} installation of {emulator.name}.")
        if job.cancel_requested or job._cancel_event.is_set():
            job.state = "cancelled"
            job.phase = "done"
            job.progress = 100
            job.finished_at = utc_now()
            job.add_message("warning", "INSTALL_CANCELLED", "Installation was cancelled before it started.")
            self._persist(job)
            self._active.pop(job_id, None)
            return
        try:
            if plan.method_type == "flatpak":
                result = _execute_flatpak(job, plan, env)
            elif plan.method_type == "system":
                result = _execute_system(job, plan, env)
            elif plan.method_type == "appimage":
                result = _execute_appimage(job, plan, env)
            elif plan.method_type == "winget":
                result = _execute_winget(job, plan, env)
            elif plan.method_type == "portable_zip":
                result = _execute_portable(job, plan, env)
            else:
                raise EmuError("PROVIDER_NOT_IMPLEMENTED", f"no executor for {plan.method_type}", http_status=501)
            job.result = result
            job.state = "succeeded"
            job.phase = "done"
            job.progress = 100
            job.finished_at = utc_now()
            job.add_message("info", "INSTALL_SUCCEEDED", f"{emulator.name} installed successfully.")
            if on_success:
                try:
                    on_success(job)
                except Exception:  # noqa: BLE001
                    pass
        except EmuError as exc:
            if exc.code == "INSTALL_CANCELLED" or job.cancel_requested or job._cancel_event.is_set():
                job.state = "cancelled"
                job.phase = "done"
                job.progress = 100
                job.error = None
                job.finished_at = utc_now()
                job.add_message("warning", "INSTALL_CANCELLED", "Installation was cancelled.")
            else:
                job.state = "failed"
                job.phase = "error"
                job.error = {"code": exc.code, "message": exc.message, "remediation": exc.remediation}
                job.finished_at = utc_now()
                job.add_message("error", exc.code, exc.message, exc.remediation)
        except Exception as exc:  # noqa: BLE001
            job.state = "failed"
            job.phase = "error"
            job.error = {"code": "INSTALL_FAILED", "message": str(exc)[:500]}
            job.finished_at = utc_now()
            job.add_message("error", "INSTALL_FAILED", str(exc)[:500])
        finally:
            self._persist(job)
            self._active.pop(job_id, None)


class _StreamOutcome:
    def __init__(self, state: str, returncode: int, lines: list[str]):
        self.state = state
        self.returncode = returncode
        self.lines = lines


def _close_stdout(proc: subprocess.Popen[str]) -> None:
    if proc.stdout is not None:
        try:
            proc.stdout.close()
        except OSError:
            pass


def _terminate(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()


def _stream_command(job: Job, argv: list[str], phase: str, env: Environment,
                    *, timeout: int = 1800, progress_start: int = 0,
                    progress_end: int = 100) -> _StreamOutcome:
    job.set_phase(phase, progress_start)
    job.add_message("info", "COMMAND", shlex.join(argv))
    try:
        proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            text=True, bufsize=1, start_new_session=True, env=_run_env(env),
            **quiet_spawn(),
        )
    except FileNotFoundError:
        return _StreamOutcome("error", 127, ["command not found"])
    except OSError as exc:
        return _StreamOutcome("error", 126, [str(exc)])
    assert proc.stdout is not None
    q: queue.Queue[tuple[bool, str | None]] = queue.Queue()

    def reader() -> None:
        try:
            for line in iter(proc.stdout.readline, ""):
                q.put((True, line.rstrip("\n")))
        finally:
            q.put((False, None))

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    lines: list[str] = []
    started = time.monotonic()
    while True:
        if job.cancel_requested or job._cancel_event.is_set():
            _terminate(proc)
            _close_stdout(proc)
            job.add_message("warning", "CANCELLED", f"Stopped {argv[0]} after cancellation.")
            return _StreamOutcome("cancelled", proc.returncode or 130, lines)
        if time.monotonic() - started > timeout:
            _terminate(proc)
            _close_stdout(proc)
            job.add_message("error", "INSTALL_TIMEOUT", f"{argv[0]} exceeded the {timeout}s timeout.")
            return _StreamOutcome("timeout", 124, lines)
        try:
            has_line, line = q.get(timeout=0.25)
        except queue.Empty:
            continue
        if not has_line:
            break
        if line is None:
            continue
        lines.append(line)
        job.add_message("info", "OUTPUT", line[:2000])
        lower = line.lower()
        if "installing" in lower or "downloading" in lower:
            job.set_progress(min(progress_end - 1, max(progress_start + 5, job.progress + 2)))
        elif "installed" in lower or "complete" in lower:
            job.set_progress(progress_end)
    rc = proc.wait()
    _close_stdout(proc)
    if job.cancel_requested or job._cancel_event.is_set():
        return _StreamOutcome("cancelled", rc, lines)
    return _StreamOutcome("ok" if rc == 0 else "error", rc, lines)


def _execute_flatpak(job: Job, plan: InstallPlan, env: Environment) -> dict[str, Any]:
    version = None
    for index, step in enumerate(plan.steps):
        if not step.command:
            continue
        outcome = _stream_command(
            job, step.command, step.phase, env,
            timeout=step.timeout,
            progress_start=10 + index * 20,
            progress_end=min(95, 35 + index * 20),
        )
        if outcome.state == "cancelled":
            raise EmuError("INSTALL_CANCELLED", "installation was cancelled", http_status=409)
        if outcome.state == "timeout":
            raise EmuError("INSTALL_TIMEOUT", f"{step.description} timed out", http_status=504)
        if outcome.state != "ok":
            remediation = (
                "Check the network and Flathub availability, then retry. "
                "User-scoped Flatpak installs do not need sudo."
                if plan.scope == "user"
                else "Check the job log; a system-scope Flatpak may need authorization."
            )
            raise EmuError(
                "INSTALL_COMMAND_FAILED",
                f"{step.description} failed with exit code {outcome.returncode}",
                http_status=500,
                remediation=remediation,
                details={"tail": outcome.lines[-10:]},
            )
        if step.id == "verify":
            # `flatpak info <app>` prints a labelled block; an older flatpak only
            # had `--show-version` and answered with the number alone.
            lines = [line.strip() for line in outcome.lines if line.strip()]
            for line in lines:
                if line.lower().startswith("version:"):
                    version = line.split(":", 1)[1].strip() or None
                    break
            else:
                if len(lines) == 1:
                    version = lines[-1]
    job.set_progress(100)
    return {
        "installed": True,
        "method": "flatpak",
        "app_id": plan.provider_data.get("app_id"),
        "scope": plan.scope,
        "version": version,
    }


def _execute_system(job: Job, plan: InstallPlan, env: Environment) -> dict[str, Any]:
    for index, step in enumerate(plan.steps):
        if not step.command:
            continue
        if step.requires_root and step.command and step.command[0] != "sudo":
            if hasattr(os, "geteuid") and os.geteuid() != 0:
                raise EmuError(
                    "NEEDS_SUDO", "root privileges are required for this install",
                    http_status=409,
                    remediation=plan.remediation,
                )
        outcome = _stream_command(
            job, step.command, step.phase, env,
            timeout=step.timeout,
            progress_start=10 + index * 30,
            progress_end=min(95, 40 + index * 30),
        )
        if outcome.state == "cancelled":
            raise EmuError("INSTALL_CANCELLED", "installation was cancelled", http_status=409)
        if outcome.state == "timeout":
            raise EmuError("INSTALL_TIMEOUT", f"{step.description} timed out", http_status=504)
        if outcome.state != "ok":
            raise EmuError(
                "INSTALL_COMMAND_FAILED", f"{step.description} failed with exit code {outcome.returncode}",
                http_status=500, details={"tail": outcome.lines[-10:]},
            )
    job.set_progress(100)
    return {"installed": True, "method": "system", "package": plan.provider_data.get("package"),
            "manager": plan.provider_data.get("manager")}


def _execute_winget(job: Job, plan: InstallPlan, env: Environment) -> dict[str, Any]:
    """Run the winget install, then prove the package is there.

    A winget exit code is not evidence: `winget install` returns 0 for
    "already installed" and can return a non-zero code for a package that did
    land.  The verify step reads `winget list` and the result reports the version
    it found, so a caller can show what is actually on the disk.
    """
    package = str(plan.provider_data.get("package_id") or "")
    version: str | None = None
    for index, step in enumerate(plan.steps):
        if not step.command:
            continue
        outcome = _stream_command(
            job, step.command, step.phase, env,
            timeout=step.timeout,
            progress_start=10 + index * 30,
            progress_end=min(95, 45 + index * 30),
        )
        if outcome.state == "cancelled":
            raise EmuError("INSTALL_CANCELLED", "installation was cancelled", http_status=409)
        if outcome.state == "timeout":
            raise EmuError("INSTALL_TIMEOUT", f"{step.description} timed out", http_status=504)
        if step.id == "verify":
            installed, found = _winget_installed(package, env)
            if not installed:
                raise EmuError(
                    "INSTALL_VERIFY_FAILED",
                    f"winget finished but {package} is not in `winget list`",
                    http_status=500,
                    remediation="Check the job log: the installer may have needed elevation.",
                    details={"tail": outcome.lines[-10:]},
                )
            version = found
            continue
        if outcome.state != "ok":
            # winget reports 0x8A15002B / -1978335189 for "no applicable upgrade"
            # and the same family for "already installed"; the verify step above
            # is what decides, so a failing install only fails the job when the
            # package really is absent.
            installed_after, found_after = _winget_installed(package, env)
            if installed_after:
                version = found_after
                job.add_message("info", "WINGET_EXIT_IGNORED",
                                f"winget exited {outcome.returncode} but {package} is installed.")
                continue
            tail = "\n".join(outcome.lines[-10:])
            if re.search(r"request to run as administrator|elevat|You cancelled the installation",
                         tail, re.IGNORECASE):
                # The package's own installer demands elevation, and a job that
                # runs from a window with a normal token cannot answer a UAC
                # prompt: winget's `--silent` install is auto-cancelled and the
                # log says "You cancelled the installation".  Say what to do
                # instead of reporting a generic command failure.
                raise EmuError(
                    "INSTALL_NEEDS_ELEVATION",
                    f"{plan.emulator} (package {package}) installs only with administrator rights",
                    http_status=409,
                    remediation="Run RomMArcade once as administrator to install this emulator, "
                                "or install it yourself and let the app detect it.",
                    details={"tail": outcome.lines[-10:]},
                )
            raise EmuError(
                "INSTALL_COMMAND_FAILED",
                f"{step.description} failed with exit code {outcome.returncode}",
                http_status=500,
                remediation="Check the winget output; a package that needs elevation cannot be "
                            "installed from a non-interactive job.",
                details={"tail": outcome.lines[-10:]},
            )
    job.set_progress(100)
    return {"installed": True, "method": "winget", "package": package, "version": version}

def _extract_archive(archive: Path, dest: Path, log) -> None:
    """Unpack a release archive: zip/tar via the stdlib, 7z via the system bsdtar.

    Windows 11 ships bsdtar as `tar`, and libarchive reads 7z; RPCS3 is one.  Not
    shelling out to an extractor that may not exist beats refusing the format,
    but the failure has to be explicit rather than a half-empty directory.
    """
    name = archive.name.lower()
    dest.mkdir(parents=True, exist_ok=True)
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(dest)
        return
    if name.endswith((".tar.gz", ".tgz", ".tar.xz", ".tar.bz2", ".tar")):
        with tarfile.open(archive) as bundle:
            bundle.extractall(dest)
        return
    tar = shutil.which("tar")
    if not tar:
        raise EmuError("EXTRACTOR_MISSING", "This archive needs bsdtar, which is not on PATH.",
                       http_status=500)
    done = subprocess.run([tar, "-xf", str(archive), "-C", str(dest)],
                          capture_output=True, text=True, timeout=1800, env=host_env(),
                          **quiet_spawn())
    if done.returncode != 0:
        raise EmuError("EXTRACT_FAILED", (done.stderr or done.stdout or "").strip()[:300],
                       http_status=500)


def _promote_binaries(dest: Path, binaries: list[str]) -> Path | None:
    """Flatten the archive's folder so `<dest>/<binary>` is the install.

    A release zip wraps everything in one directory (or in `publish/`); the
    catalogue's Windows paths point at the emulator's binary directly, so the
    folder that holds it becomes the install root.
    """
    for name in binaries:
        direct = dest / name
        if direct.is_file():
            return direct
    for name in binaries:
        matches = sorted(dest.rglob(name))
        if not matches:
            continue
        holder = matches[0].parent
        if holder == dest:
            return matches[0]
        for entry in holder.iterdir():
            target = dest / entry.name
            if target.exists():
                if target.is_dir():
                    shutil.rmtree(target, ignore_errors=True)
                else:
                    target.unlink()
            shutil.move(str(entry), str(target))
        try:
            holder.rmdir()
        except OSError:
            pass
        for stale in dest.iterdir():
            if stale.is_dir() and stale != dest:
                try:
                    if not any(stale.iterdir()):
                        stale.rmdir()
                except OSError:
                    pass
        return dest / name
    return None


def _execute_portable(job: Job, plan: InstallPlan, env: Environment) -> dict[str, Any]:
    """Download, verify, unpack, and prove the executable is there."""
    url = plan.provider_data["url"]
    expected = plan.provider_data["sha256"]
    dest = Path(plan.provider_data["dest"])
    binaries = list(plan.provider_data.get("binaries") or [])
    dest.mkdir(parents=True, exist_ok=True)
    # Keep the asset's own name: the extractor picks zip/tar/7z from the suffix,
    # and a bare ".download" file would be handed to bsdtar as if it were a tar.
    asset_name = str(plan.provider_data.get("asset") or "archive.bin")
    asset_path = Path(asset_name)
    suffixes = "".join(asset_path.suffixes) or ".bin"
    archive = dest.with_name(f"{asset_path.stem}.download{suffixes}")
    if archive.exists():
        archive.unlink()
    job.set_phase("downloading", 5)
    job.add_message("info", "DOWNLOADING", f"Downloading {url}")
    digest = hashlib.sha256()
    total = 0
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "emulibrary/1"})
        with urllib.request.urlopen(request, timeout=120) as response, archive.open("wb") as handle:
            length = response.headers.get("Content-Length")
            size = int(length) if length and length.isdigit() else None
            while True:
                if job.cancel_requested or job._cancel_event.is_set():
                    raise EmuError("INSTALL_CANCELLED", "download was cancelled", http_status=409)
                chunk = response.read(512 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
                digest.update(chunk)
                total += len(chunk)
                if total > 4 * 1024 * 1024 * 1024:
                    raise EmuError("DOWNLOAD_TOO_LARGE", "the archive is larger than 4 GiB", http_status=413)
                if size:
                    job.set_progress(5 + int(55 * total / size))
    except EmuError:
        archive.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001
        archive.unlink(missing_ok=True)
        raise EmuError("DOWNLOAD_FAILED", str(exc)[:300], http_status=502) from exc
    job.set_phase("verifying", 65)
    if digest.hexdigest().lower() != expected.lower():
        archive.unlink(missing_ok=True)
        raise EmuError("CHECKSUM_MISMATCH", "the archive does not match the published SHA-256",
                       http_status=500, remediation="The download was discarded; do not run it.")
    job.set_phase("installing", 75)
    try:
        _extract_archive(archive, dest, job.add_message)
    finally:
        archive.unlink(missing_ok=True)
    job.set_phase("verifying", 92)
    binary = _promote_binaries(dest, binaries)
    if binary is None or not binary.is_file():
        raise EmuError("INSTALL_VERIFY_FAILED",
                       f"none of {', '.join(binaries) or 'the expected binaries'} is in {dest}",
                       http_status=500,
                       remediation="The release layout changed; update the catalogue entry.")
    if os.name != "nt":
        # zipfile drops the mode bits, and not every project's zip has them.
        binary.chmod(binary.stat().st_mode | 0o111)
    job.set_progress(100)
    return {"installed": True, "method": "portable_zip", "path": str(binary),
            "dest": str(dest), "version": plan.provider_data.get("version"),
            "asset": plan.provider_data.get("asset")}


def _execute_appimage(job: Job, plan: InstallPlan, env: Environment) -> dict[str, Any]:
    url = plan.provider_data["url"]
    expected = plan.provider_data["sha256"]
    destination = Path(plan.provider_data["destination"])
    destination.parent.mkdir(parents=True, exist_ok=True)
    part = destination.with_name(destination.name + ".part")
    job.set_phase("downloading", 10)
    job.add_message("info", "DOWNLOADING", f"Downloading {url}")
    digest = hashlib.sha256()
    total = 0
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "emulibrary/0.1"})
        with urllib.request.urlopen(request, timeout=60) as response, part.open("wb") as fh:
            length = response.headers.get("Content-Length")
            content_length = int(length) if length and length.isdigit() else None
            while True:
                if job.cancel_requested or job._cancel_event.is_set():
                    raise EmuError("INSTALL_CANCELLED", "download was cancelled", http_status=409)
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                digest.update(chunk)
                total += len(chunk)
                if total > 1024 * 1024 * 1024:
                    raise EmuError("DOWNLOAD_TOO_LARGE", "download exceeded the 1 GiB limit", http_status=413)
                if content_length:
                    job.set_progress(10 + int(70 * total / content_length))
        job.set_phase("verifying", 85)
        if digest.hexdigest().lower() != expected:
            raise EmuError(
                "CHECKSUM_MISMATCH", "downloaded AppImage did not match the expected SHA-256",
                http_status=500, remediation="The download was discarded; do not run it.",
            )
    except EmuError:
        try:
            part.unlink()
        except OSError:
            pass
        raise
    except Exception as exc:  # noqa: BLE001
        try:
            part.unlink()
        except OSError:
            pass
        raise EmuError("DOWNLOAD_FAILED", str(exc)[:500], http_status=502) from exc
    os.chmod(part, 0o755)
    os.replace(part, destination)
    # An install's own folder holds one emulator's AppImage, so an older one goes.
    if destination.parent == env.path_ctx.data_home / "emulibrary" / "appimages" / plan.emulator:
        for entry in list(destination.parent.iterdir()):
            if entry != destination and entry.suffix.lower() == ".appimage":
                entry.unlink(missing_ok=True)
    job.set_phase("installing", 95)
    job.add_message("info", "INSTALLED", f"AppImage installed at {destination}")
    job.set_progress(100)
    return {"installed": True, "method": "appimage", "path": str(destination)}


