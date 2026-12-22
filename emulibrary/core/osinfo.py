from __future__ import annotations

import platform
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from emulibrary.core.util import read_json

FAMILY_ALIASES = {
    "linux": "linux",
    "gnu/linux": "linux",
    "windows": "windows",
    "win": "windows",
    "win32": "windows",
    "macos": "macos",
    "mac": "macos",
    "osx": "macos",
    "darwin": "macos",
    "mac": "macos",
    "android": "android",
}

FAMILIES = {"linux", "windows", "macos", "android"}

KNOWN_DISTROS: dict[str, str] = {
    "arch": "arch",
    "archlinux": "arch",
    "manjaro": "manjaro",
    "endeavouros": "endeavouros",
    "debian": "debian",
    "raspbian": "debian",      # Raspberry Pi OS: Debian packages, ARM boards
    "ubuntu": "ubuntu",
    "pop": "pop",
    "popos": "pop",
    "linuxmint": "mint",
    "mint": "mint",
    "fedora": "fedora",
    "steamos": "steamos",
    "bazzite": "bazzite",      # Fedora Atomic (ID_LIKE=fedora), but read-only and Flatpak-first
    "opensuse": "opensuse",
    "opensuse-tumbleweed": "opensuse",
    "nixos": "nixos",
    "windows": "windows",
    "macos": "macos",
    "android": "android",
}

DISTRO_FAMILY = {
    "arch": "linux", "manjaro": "linux", "endeavouros": "linux",
    "debian": "linux", "ubuntu": "linux", "pop": "linux", "mint": "linux",
    "fedora": "linux", "steamos": "linux", "bazzite": "linux", "opensuse": "linux", "nixos": "linux",
    "windows": "windows", "macos": "macos", "android": "android",
}

# Android's API level names the platform behaviour (storage, package
# visibility, intents); the marketing version is what people say. 8 and 12
# each span two API levels (8.1 = 27, 12L = 32).
ANDROID_API_VERSIONS = {26: "8", 27: "8", 28: "9", 29: "10", 30: "11", 31: "12", 32: "12",
                        33: "13", 34: "14", 35: "15", 36: "16", 37: "17"}


def android_version_for_api(api: int) -> str:
    if api in ANDROID_API_VERSIONS:
        return ANDROID_API_VERSIONS[api]
    # From 13 (API 33) on, each version is one API level: 18 is expected at 38.
    return str(api - 20) if api > 37 else str(api)

# Distros whose root filesystem is read-only and replaced by every update:
# a package-manager install fails or disappears, so emulators come from Flatpak.
READ_ONLY_DISTROS = {
    "steamos": "SteamOS keeps its system partition read-only and replaces it on every update; "
               "install the Flatpak instead.",
    "bazzite": "Bazzite is an atomic (rpm-ostree) system: its root filesystem is read-only and "
               "dnf cannot install into it; install the Flatpak instead.",
}

_VERSION_RE = re.compile(r"^v?\d+(?:[._-]\d+)*$")
_ROLLING_DISTROS = {"arch", "manjaro", "endeavouros", "opensuse"}


def normalize_family(value: str | None) -> str | None:
    if value is None:
        return None
    key = value.strip().lower().replace(" ", "")
    return FAMILY_ALIASES.get(key, key or None)


def normalize_distro(value: str | None) -> str | None:
    if value is None:
        return None
    key = value.strip().lower().replace(" ", "-")
    return KNOWN_DISTROS.get(key, key or None)


def normalize_version(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.lower() in {"any", "*"}:
        return None
    if text.lower() in {"rolling", "latest"}:
        return "rolling"
    return text.removeprefix("v")


def _looks_like_version(value: str) -> bool:
    return bool(_VERSION_RE.match(value.strip()))


@dataclass(frozen=True)
class OsTarget:
    family: str
    distro: str | None = None
    version: str | None = None
    arch: str | None = None
    version_full: str | None = None
    build: str | None = None
    pretty: str | None = None
    source: str | None = None
    api_level: int | None = None
    # Android only: a TV or TV box, the processors its Android runs code for
    # (first preferred), and what the maker calls it.
    tv: bool = field(default=False, compare=False)
    abis: tuple[str, ...] = field(default=(), compare=False)
    maker: str = field(default="", compare=False)
    model: str = field(default="", compare=False)
    device: str = field(default="", compare=False)
    extra: dict[str, Any] = field(default_factory=dict, compare=False, hash=False)

    @property
    def canonical(self) -> str:
        pieces = [self.family]
        if self.distro:
            pieces.append(self.distro)
        if self.version:
            pieces.append(self.version)
        return "/".join(pieces)

    @property
    def label(self) -> str:
        if self.pretty:
            return self.pretty
        family = {"linux": "Linux", "windows": "Windows", "macos": "macOS",
                  "android": "Android"}.get(self.family, self.family.title())
        if self.distro and self.distro not in FAMILIES:
            family = f"{family} / {self.distro.title()}"
        if self.version:
            family = f"{family} {self.version}"
        return family

    def matches(self, other: "OsTarget") -> bool:
        if self.family and other.family and self.family != other.family:
            return False
        if self.distro and other.distro and self.distro != other.distro:
            return False
        if self.arch and other.arch and self.arch != other.arch:
            return False
        if self.version and other.version and not version_matches(self.version, other.version):
            return False
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "family": self.family,
            "distro": self.distro,
            "version": self.version,
            "version_full": self.version_full,
            "build": self.build,
            "arch": self.arch,
            "canonical": self.canonical,
            "label": self.label,
            "pretty": self.pretty,
            "source": self.source,
            "api_level": self.api_level,
            "tv": self.tv,
            "abis": list(self.abis),
        }


def version_matches(query: str | None, actual: str | None) -> bool:
    if not query or query in {"*", "any"}:
        return True
    q = normalize_version(query)
    a = normalize_version(actual)
    if q is None:
        return True
    if a is None:
        return q == "rolling"
    if q == "rolling" or a == "rolling":
        return True
    if q == a:
        return True
    return a.startswith(q + ".") or q.startswith(a + ".")


def parse_os_string(value: str | None, family: str | None = None,
                    distro: str | None = None, version: str | None = None,
                    arch: str | None = None) -> OsTarget:
    """Parse linux, linux/steamos/3.6, arch, windows/11, windows/windows/11, macos/15."""
    fam = normalize_family(family)
    dist = normalize_distro(distro)
    ver = normalize_version(version)

    raw = (value or "").strip()
    if raw:
        parts = [p for p in raw.replace(":", "/").split("/") if p]
        if len(parts) == 1:
            token = parts[0]
            token_family = normalize_family(token)
            token_distro = normalize_distro(token)
            if token_family in FAMILIES:
                fam = fam or token_family
            elif token_distro and token_distro in DISTRO_FAMILY:
                dist = dist or token_distro
                fam = fam or DISTRO_FAMILY[token_distro]
            elif _looks_like_version(token):
                ver = ver or normalize_version(token)
            else:
                fam = fam or "linux"
                dist = dist or token.lower()
        else:
            first = parts[0]
            first_family = normalize_family(first)
            first_distro = normalize_distro(first)
            if first_family in FAMILIES:
                fam = fam or first_family
            elif first_distro and first_distro in DISTRO_FAMILY:
                dist = dist or first_distro
                fam = fam or DISTRO_FAMILY[first_distro]
            else:
                fam = fam or "linux"
                dist = dist or first.lower()

            second = parts[1]
            second_distro = normalize_distro(second)
            if second_distro and second_distro in DISTRO_FAMILY and dist is None:
                dist = second_distro
                fam = fam or DISTRO_FAMILY[second_distro]
            elif _looks_like_version(second):
                ver = ver or normalize_version(second)
            elif dist is None:
                dist = second.lower()

            if len(parts) >= 3:
                ver = ver or normalize_version(parts[2])

    if fam is None:
        if dist and dist in DISTRO_FAMILY:
            fam = DISTRO_FAMILY[dist]
        else:
            fam = "unknown"
    if fam == "windows":
        dist = dist or "windows"
        if dist == "windows" and ver is None:
            pass
    elif fam == "macos":
        dist = dist or "macos"
    elif fam == "android":
        dist = dist or "android"
    elif fam == "linux" and dist is None:
        dist = None

    if dist and dist in _ROLLING_DISTROS and ver is None:
        ver = "rolling"

    return OsTarget(family=fam, distro=dist, version=ver, arch=arch)


def _parse_os_release(text: str) -> dict[str, str]:
    data: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        data[key.strip()] = value
    return data


def _normalize_arch(value: str | None) -> str | None:
    if not value:
        return None
    key = value.lower()
    mapping = {
        "x86_64": "x86_64", "amd64": "x86_64",
        "aarch64": "aarch64", "arm64": "aarch64",
        "i386": "x86", "i686": "x86",
    }
    return mapping.get(key, key)


def detect_os(root: Path | None = None, platform_module: Any = None) -> OsTarget:
    """Detect the host OS as family/distro/version. Read-only except for /etc/os-release."""
    plat = platform_module or platform
    system = plat.system()
    machine = _normalize_arch(plat.machine())

    android = _detect_android(Path(root or "/"), plat, system, machine)
    if android is not None:
        return android

    if system == "Linux":
        release_path = Path(root or "/") / "etc/os-release"
        try:
            data = _parse_os_release(release_path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            data = {}
        ident = data.get("ID", "").strip().lower()
        id_like = [x.strip().lower() for x in data.get("ID_LIKE", "").split() if x.strip()]
        distro = KNOWN_DISTROS.get(ident)
        if distro is None:
            for token in id_like:
                if token in KNOWN_DISTROS:
                    distro = KNOWN_DISTROS[token]
                    break
        if distro is None and ident:
            distro = ident
        version_full = data.get("VERSION_ID") or None
        if distro in _ROLLING_DISTROS:
            version = "rolling"
        else:
            version = normalize_version(version_full)
            if distro == "steamos" and version and version.count(".") > 1:
                version = ".".join(version.split(".")[:2])
        return OsTarget(
            family="linux",
            distro=distro or "linux",
            version=version,
            version_full=version_full,
            build=data.get("BUILD_ID") or None,
            arch=machine,
            pretty=data.get("PRETTY_NAME") or data.get("NAME") or "Linux",
            source=str(release_path),
            extra={"id": ident, "id_like": id_like, "variant_id": data.get("VARIANT_ID") or None},
        )

    if system == "Windows":
        version_string = plat.version() or ""
        build = None
        match = re.search(r"(\d+)$", version_string)
        if match:
            build = match.group(1)
        win_version = "11" if build and int(build) >= 22000 else "10"
        return OsTarget(
            family="windows",
            distro="windows",
            version=win_version,
            version_full=version_string or None,
            build=build,
            arch=machine,
            pretty=f"Windows {win_version}",
            source="platform",
        )

    if system == "Darwin":
        mac_version = plat.mac_ver()[0] if hasattr(plat, "mac_ver") else ""
        full = mac_version or None
        major = mac_version.split(".")[0] if mac_version else None
        return OsTarget(
            family="macos",
            distro="macos",
            version=major,
            version_full=full,
            arch=machine,
            pretty=f"macOS {full}" if full else "macOS",
            source="platform",
        )

    return OsTarget(
        family=system.lower() or "unknown",
        distro=None,
        version=None,
        arch=machine,
        pretty=system or "Unknown",
        source="platform",
    )


def _read_build_prop(path: Path) -> dict[str, str]:
    try:
        return _parse_os_release(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return {}


def _detect_android(root: Path, plat: Any, system: str, machine: str | None) -> OsTarget | None:
    """Android, from the API level: CPython 3.13+ reports system() == "Android"
    with android_ver(); Termux's Python reports Linux, so /system/build.prop
    decides there.  EMULIBRARY_ANDROID_SDK stands in for a device in tests, as
    EMULIBRARY_OS_RELEASE does for os-release."""
    import os

    api: int | None = None
    release = ""
    source = None
    hook = os.environ.get("EMULIBRARY_ANDROID_SDK", "").strip()
    hook_api, _, hook_release = hook.partition(":")
    if hook_api.isdigit():
        api, release, source = int(hook_api), hook_release.strip(), "EMULIBRARY_ANDROID_SDK"
    elif system == "Android" and hasattr(plat, "android_ver"):
        info = plat.android_ver()
        release, api, source = str(info.release or ""), int(info.api_level or 0) or None, "platform.android_ver"
    elif system == "Linux" and (root / "system/build.prop").is_file():
        props = _read_build_prop(root / "system/build.prop")
        sdk = props.get("ro.build.version.sdk", "")
        api = int(sdk) if sdk.isdigit() else None
        release, source = props.get("ro.build.version.release", ""), str(root / "system/build.prop")
    if api is None:
        return None
    # The version comes from the API level, as in the native core: a release
    # string may be "12L", "8.1.0" or a preview codename ("Baklava").
    major = android_version_for_api(api)
    props = _read_build_prop(root / "system/build.prop") if (root / "system/build.prop").is_file() else {}

    def fact(hook_name: str, prop: str) -> str:
        """What the front end was told by Android, else the system property."""
        return (os.environ.get(hook_name) or props.get(prop) or "").strip()

    def listed(text: str) -> tuple[str, ...]:
        return tuple(item.strip() for item in text.split(",") if item.strip())

    return OsTarget(
        family="android",
        distro="android",
        version=major,
        version_full=release or major,
        build=str(api),
        arch=machine,
        pretty=f"Android {release or major} (API {api})",
        source=source,
        api_level=api,
        tv=bool({"1", "tv"} & set(listed(fact("EMULIBRARY_ANDROID_TV", "ro.build.characteristics")))),
        abis=listed(fact("EMULIBRARY_ANDROID_ABIS", "ro.product.cpu.abilist")),
        maker=fact("EMULIBRARY_ANDROID_MAKER", "ro.product.manufacturer"),
        model=fact("EMULIBRARY_ANDROID_MODEL", "ro.product.model"),
        device=fact("EMULIBRARY_ANDROID_DEVICE", "ro.product.device"),
    )


def host_os_known(target: OsTarget, os_data: dict[str, Any] | None = None) -> bool:
    """Whether the detected distro/version appears in the shipped OS catalogue."""
    if not os_data:
        return target.family in FAMILIES
    family = os_data.get("families", {}).get(target.family)
    if not family:
        return False
    for distro in family.get("distros", []):
        if distro.get("id") != target.distro:
            continue
        versions = [str(v) for v in distro.get("versions", [])]
        if not target.version or target.version in versions:
            return True
        return any(version_matches(v, target.version) for v in versions)
    return False


def load_os_catalog(data_dir: Path) -> dict[str, Any]:
    return read_json(Path(data_dir) / "os.json", default={"families": {}}) or {"families": {}}


def os_catalog_flat(os_data: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for family_id, family in (os_data.get("families") or {}).items():
        for distro in family.get("distros", []):
            for version in distro.get("versions", []):
                out.append({
                    "family": family_id,
                    "distro": distro.get("id"),
                    "version": str(version),
                    "label": distro.get("label"),
                    "canonical": f"{family_id}/{distro.get('id')}/{version}",
                })
    return out
