from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from emulibrary.core import tokenbox
from emulibrary.core.errors import EmuError
from emulibrary.core.osinfo import OsTarget, parse_os_string, version_matches
from emulibrary.core.util import read_json

CATALOG_SCHEMA = 1
LOCATION_KINDS = {"save", "state", "memory_card", "bios", "keys", "firmware", "storage"}
LOCATION_MODES = {"file", "dir", "rom_adjacent"}
CONFIG_FORMATS = {"ini", "cfg", "json"}
INSTALL_TYPES = {"flatpak", "system", "appimage", "winget", "brew", "manual", "portable_zip", "mac_app"}
TEMPLATE_VAR_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")
SAFE_FILE_RE = re.compile(r"^[^/\\\x00]+$")
MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")
SHA1_RE = re.compile(r"^[0-9a-fA-F]{40}$")

BASE_TEMPLATE_VARS = {
    "home", "config_home", "xdg_config", "data_home", "xdg_data",
    "state_home", "cache_home", "flatpak_config", "flatpak_data", "flatpak_cache",
    "emulation_root", "emudeck_roms", "emudeck_bios", "emudeck_saves", "emudeck_tools",
    "win_appdata", "win_localappdata", "win_documents", "win_userprofile",
    "mac_library", "mac_appsupport", "mac_documents", "android_storage",
}

# Who may read an Android row's folder.  "shared": shared storage, readable by
# another app with legacy storage (Android 10 and earlier) or All files access
# (11+).  "app_data": another app's Android/data folder, which Android 11+
# keeps private even from All files access and the Storage Access Framework.
ANDROID_ACCESS = {"shared", "app_data"}
ANDROID_ABIS = {"arm64-v8a", "armeabi-v7a", "x86_64", "x86"}
ANDROID_APP_DATA_MIN_PRIVATE_API = 30


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _req(raw: dict[str, Any], key: str, context: str) -> Any:
    if key not in raw or raw[key] in (None, ""):
        raise EmuError("CATALOG_INVALID", f"{context}: missing required field '{key}'", http_status=500)
    return raw[key]


def _template_vars(template: str) -> set[str]:
    return set(TEMPLATE_VAR_RE.findall(template or ""))


@dataclass(frozen=True)
class InstallMethodSpec:
    id: str
    type: str
    os_spec: dict[str, Any]
    app_id: str | None = None
    remote: str | None = None
    scope: str | None = None
    packages: dict[str, str] = field(default_factory=dict)
    manager: str | None = None
    package: str | None = None
    url: str | None = None
    sha256: str | None = None
    binary_name: str | None = None
    # winget: a package whose manifest is a portable zip refuses to install
    # without an explicit directory, so the catalogue names one it owns.
    location: str | None = None
    # portable_zip: a release archive from the emulator's own GitHub releases.
    # `repo` + `asset` pick it, the asset's published SHA-256 is the only proof
    # the bytes are the release, `dest` is the directory emulibrary owns, and
    # `binaries` are the executables to find inside the archive.
    repo: str | None = None
    asset: str | None = None
    # The project's test builds count as releases (GitHub's "latest" omits them).
    prerelease: bool = False
    dest: str | None = None
    binaries: list[str] = field(default_factory=list)
    requires_root: bool = False
    # Tried before the other methods, whatever its type.
    preferred: bool = False
    runtime_support: str = "supported"
    confidence: str = "documented"
    source: str | None = None
    notes: list[str] = field(default_factory=list)
    # Android: the processors this build has code for (else the emulator's),
    # whether its Google Play page is offered on a TV, and the APKs a front end
    # can install itself: a pinned `url` + `sha256`, or a GitHub `repo` whose
    # newest release has one file matching `asset`.
    android_abis: list[str] = field(default_factory=list)
    android_tv: bool | None = None
    apk: list[dict[str, Any]] = field(default_factory=list)

    def applies_to(self, target: OsTarget) -> bool:
        spec = self.os_spec or {}
        families = _as_list(spec.get("families") or spec.get("family"))
        distros = _as_list(spec.get("distros") or spec.get("distro"))
        versions = [str(v) for v in _as_list(spec.get("versions"))]
        arches = _as_list(spec.get("arch") or spec.get("arches"))
        exclude_distros = _as_list(spec.get("exclude_distros"))
        if families and target.family not in families:
            return False
        if distros and target.distro not in distros:
            return False
        if exclude_distros and target.distro in exclude_distros:
            return False
        arch = "arm64" if target.arch == "aarch64" and target.family == "macos" else target.arch
        if arches and arch and arch not in arches:
            return False
        if versions and target.version:
            if not any(version_matches(v, target.version) for v in versions):
                return False
        return True

    def package_for(self, target: OsTarget) -> str | None:
        if self.packages:
            if target.distro and target.distro in self.packages:
                return self.packages[target.distro]
            if target.family in self.packages:
                return self.packages[target.family]
        return self.package


@dataclass(frozen=True)
class LocationSpec:
    id: str
    kind: str
    format: str
    scope: str
    mode: str
    path_template: str
    globs: tuple[str, ...]
    depth: int
    variants: tuple[str, ...]
    platforms: tuple[str, ...]
    rom_key: str
    confidence: str
    note: str | None
    game_id_regex: str | None = None
    dir_glob: str | None = None
    # A binary index that maps a save directory's numeric id to its title id
    # (Ryujinx's imkvdb.arc).  Empty when the location names no such index.
    game_ids: str | None = None
    # Android only: the API levels a row applies to (an emulator's folder moved
    # between versions) and who may read it; see ANDROID_ACCESS.
    android_api: tuple[int | None, int | None] = (None, None)
    # True when the folder came from the emulator's own configuration file
    # rather than from the catalogue defaults; it outranks those defaults.
    configured: bool = False
    android_access: str | None = None


@dataclass(frozen=True)
class BiosDirSpec:
    path_template: str
    variants: tuple[str, ...]
    platforms: tuple[str, ...]
    subdir: str | None
    confidence: str
    source: str | None
    android_api: tuple[int | None, int | None] = (None, None)
    android_access: str | None = None


@dataclass(frozen=True)
class FirmwareDirSpec:
    """Where an emulator keeps firmware that is many files.

    `home` is the emulator's own folder: the row whose home is on this machine
    is the build in use.  `layout` is "folder" for <id>.nca/00 or "flat".
    """
    path_template: str
    home_template: str
    platforms: tuple[str, ...]
    layout: str


@dataclass(frozen=True)
class ConfigTargetSpec:
    id: str
    format: str
    paths: dict[str, str]
    strategy: str
    name: str | None
    note: str | None


@dataclass
class EmulatorSpec:
    id: str
    name: str
    platforms: list[str]
    kind: str
    homepage: str | None
    binaries: list[str]
    launcher_ids: list[str]
    install_methods: list[InstallMethodSpec]
    # Real binary paths for OSes whose installers never touch PATH (Windows).
    # Each entry is a catalogue template: {program_files}..., {win_localappdata}...
    binaries_windows: list[str]
    binaries_linux: list[str]
    binaries_macos: list[str]
    apps_macos: list[str]
    android_packages: list[str]
    android_abis: list[str]
    locations: list[LocationSpec]
    bios_dirs: list[BiosDirSpec]
    firmware_dirs: list[FirmwareDirSpec]
    config_targets: dict[str, ConfigTargetSpec]
    capabilities: dict[str, Any]
    notes: list[str]
    sources: list[dict[str, Any]]
    raw: dict[str, Any]

    @property
    def flatpak_app_id(self) -> str | None:
        for method in self.install_methods:
            if method.type == "flatpak" and method.app_id:
                return method.app_id
        return None

    def supports_platform(self, platform_id: str) -> bool:
        return platform_id in self.platforms


@dataclass
class PlatformSpec:
    id: str
    name: str
    short_name: str
    manufacturer: str | None
    aliases: list[str]
    emudeck_dir: str | None
    rom_extensions: list[str]
    default_emulator: str | None
    emulator_ids: list[str]
    bios_group_ids: list[str]
    sources: list[dict[str, Any]]
    raw: dict[str, Any]

    def matches_folder(self, folder: str) -> bool:
        target = (self.emudeck_dir or "").lower()
        value = folder.lower()
        return value == target or value == self.id or value in {a.lower() for a in self.aliases}


@dataclass(frozen=True)
class BiosFileSpec:
    name: str
    aliases: tuple[str, ...]
    region: str | None
    md5: tuple[str, ...]
    sha1: tuple[str, ...]
    size_bytes: int | None
    match: str
    required: bool
    note: str | None
    expected_subdirs: tuple[str, ...] = ()
    # match "set": firmware that is many files, the names that make it up and
    # how many of them are the whole set.
    pattern: str | None = None
    min_files: int = 1
    # An update file the emulator unpacks itself, so nothing copies it anywhere.
    installer: bool = False

    @property
    def all_names(self) -> list[str]:
        return [self.name, *self.aliases]

    @property
    def basename(self) -> str:
        return self.name.rsplit("/", 1)[-1]


@dataclass
class BiosGroupSpec:
    id: str
    platform: str
    label: str
    mode: str
    kind: str
    required: bool
    required_for: list[str]
    recommended_for: list[str]
    files: list[BiosFileSpec]
    allow_unknown: bool
    filename_patterns: list[str]
    notes: list[str]
    sources: list[dict[str, Any]]
    raw: dict[str, Any]


@dataclass
class DeviceSpec:
    id: str
    label: str
    os_family: str
    match: dict[str, Any]
    display: dict[str, Any]
    default_for: list[str]
    notes: list[str]
    raw: dict[str, Any]


@dataclass
class Catalog:
    data_dir: Path
    schema: int
    updated: str
    platforms: dict[str, PlatformSpec]
    emulators: dict[str, EmulatorSpec]
    bios_groups: dict[str, BiosGroupSpec]
    devices: dict[str, DeviceSpec]
    os_data: dict[str, Any]
    builtin_configs: list[dict[str, Any]]
    raw_catalog: dict[str, Any]

    @classmethod
    def load(cls, data_dir: Path | str, *, strict: bool = True) -> "Catalog":
        data_path = Path(data_dir)
        catalog_data = read_json(data_path / "catalog.json")
        if not catalog_data:
            raise EmuError("CATALOG_MISSING", f"catalog.json not found under {data_path}", http_status=500)
        return cls.from_data(
            data_path,
            catalog_data,
            read_json(data_path / "bios.json", default={"groups": []}),
            read_json(data_path / "devices.json", default={"devices": []}),
            read_json(data_path / "os.json", default={"families": {}}),
            read_json(data_path / "configs.json", default={"configs": []}),
            strict=strict,
        )

    @classmethod
    def from_data(cls, data_dir: Path | str, catalog_data: dict[str, Any],
                  bios_data: dict[str, Any] | None = None,
                  devices_data: dict[str, Any] | None = None,
                  os_data: dict[str, Any] | None = None,
                  configs_data: dict[str, Any] | None = None,
                  *, strict: bool = False) -> "Catalog":
        catalog_data = catalog_data or {}
        bios_data = bios_data or {"groups": []}
        devices_data = devices_data or {"devices": []}
        os_data = os_data or {"families": {}}
        configs_data = configs_data or {"configs": []}

        platforms: dict[str, PlatformSpec] = {}
        for raw in catalog_data.get("platforms", []):
            platform = PlatformSpec(
                id=_req(raw, "id", "platform"),
                name=_req(raw, "name", "platform"),
                short_name=raw.get("short_name") or raw["name"],
                manufacturer=raw.get("manufacturer"),
                aliases=[str(a) for a in raw.get("aliases", [])],
                emudeck_dir=raw.get("emudeck_dir"),
                rom_extensions=[str(e).lower() for e in raw.get("rom_extensions", [])],
                default_emulator=raw.get("default_emulator"),
                emulator_ids=[str(e) for e in raw.get("emulator_ids", [])],
                bios_group_ids=[str(b) for b in raw.get("bios_group_ids", [])],
                sources=raw.get("sources", []),
                raw=raw,
            )
            if platform.id in platforms:
                raise EmuError("CATALOG_DUPLICATE", f"duplicate platform id {platform.id}", http_status=500)
            platforms[platform.id] = platform

        emulators: dict[str, EmulatorSpec] = {}
        for raw in catalog_data.get("emulators", []):
            emu_id = _req(raw, "id", "emulator")
            methods: list[InstallMethodSpec] = []
            for index, item in enumerate(raw.get("install_methods", [])):
                method_type = item.get("type", "manual")
                method_id = item.get("id") or f"{method_type}-{index}"
                methods.append(InstallMethodSpec(
                    id=method_id,
                    type=method_type,
                    os_spec=item.get("os") or {},
                    app_id=item.get("app_id"),
                    remote=item.get("remote") or "flathub",
                    scope=item.get("scope"),
                    packages={str(k): str(v) for k, v in (item.get("packages") or {}).items()},
                    manager=item.get("manager"),
                    package=item.get("package"),
                    url=item.get("url"),
                    sha256=item.get("sha256"),
                    binary_name=item.get("binary_name"),
                    location=item.get("location"),
                    repo=item.get("repo"),
                    asset=item.get("asset"),
                    prerelease=bool(item.get("prerelease", False)),
                    dest=item.get("dest"),
                    binaries=[str(b) for b in item.get("binaries", [])],
                    requires_root=bool(item.get("requires_root", method_type == "system")),
                    preferred=bool(item.get("preferred", False)),
                    runtime_support=item.get("runtime_support", "supported"),
                    confidence=item.get("confidence", "documented"),
                    source=item.get("source"),
                    notes=[str(n) for n in item.get("notes", [])],
                    android_abis=[str(a) for a in item.get("android_abis", [])],
                    android_tv=item.get("android_tv"),
                    apk=list(item.get("apk", [])),
                ))
            locations: list[LocationSpec] = []
            for raw_loc in raw.get("locations", []):
                mode = raw_loc.get("mode", "file")
                default_rom_key = "dirname" if mode == "dir" else "basename"
                locations.append(LocationSpec(
                    id=raw_loc["id"],
                    kind=raw_loc.get("kind", "save"),
                    format=raw_loc.get("format", "unknown"),
                    scope=raw_loc.get("scope", "game"),
                    mode=mode,
                    path_template=raw_loc["path"],
                    globs=tuple(str(g) for g in raw_loc.get("globs", [])),
                    depth=int(raw_loc.get("depth", 2)),
                    variants=tuple(str(v) for v in raw_loc.get("variants", [])),
                    platforms=tuple(str(p) for p in raw_loc.get("platforms", [])),
                    rom_key=raw_loc.get("rom_key", default_rom_key),
                    confidence=raw_loc.get("confidence", "community"),
                    note=raw_loc.get("note"),
                    game_id_regex=raw_loc.get("game_id_regex"),
                    dir_glob=raw_loc.get("dir_glob"),
                    game_ids=raw_loc.get("game_ids"),
                    android_api=_android_api(raw_loc),
                    android_access=raw_loc.get("android_access"),
                ))
            bios_dirs = [
                BiosDirSpec(
                    path_template=item["path"],
                    variants=tuple(str(v) for v in item.get("variants", [])),
                    platforms=tuple(str(p) for p in item.get("platforms", [])),
                    subdir=item.get("subdir"),
                    confidence=item.get("confidence", "community"),
                    source=item.get("source"),
                    android_api=_android_api(item),
                    android_access=item.get("android_access"),
                )
                for item in raw.get("bios_dirs", [])
            ]
            targets: dict[str, ConfigTargetSpec] = {}
            for item in raw.get("config_targets", []):
                targets[item["id"]] = ConfigTargetSpec(
                    id=item["id"],
                    format=item.get("format", "ini"),
                    paths={str(k): str(v) for k, v in (item.get("paths") or {}).items()},
                    strategy=item.get("strategy", "merge"),
                    name=item.get("name"),
                    note=item.get("note"),
                )
            emulator = EmulatorSpec(
                id=emu_id,
                name=_req(raw, "name", "emulator"),
                platforms=[str(p) for p in raw.get("platforms", [])],
                kind=raw.get("kind", "standalone"),
                homepage=raw.get("homepage"),
                binaries=[str(b) for b in raw.get("binaries", [])],
                launcher_ids=[str(l) for l in raw.get("launcher_ids", [])],
                binaries_windows=[str(b) for b in raw.get("binaries_windows", [])],
                binaries_linux=[str(b) for b in raw.get("binaries_linux", [])],
                binaries_macos=[str(b) for b in raw.get("binaries_macos", [])],
                apps_macos=[str(b) for b in raw.get("apps_macos", [])],
                android_packages=[str(b) for b in raw.get("android_packages", [])],
                android_abis=[str(b) for b in raw.get("android_abis", [])],
                install_methods=methods,
                locations=locations,
                bios_dirs=bios_dirs,
                firmware_dirs=[
                    FirmwareDirSpec(item["path"], item["home"],
                                    tuple(str(p) for p in item.get("platforms", [])), item.get("layout", "flat"))
                    for item in raw.get("firmware_dirs", [])
                ],
                config_targets=targets,
                capabilities=raw.get("capabilities", {}),
                notes=[str(n) for n in raw.get("notes", [])],
                sources=raw.get("sources", []),
                raw=raw,
            )
            if emulator.id in emulators:
                raise EmuError("CATALOG_DUPLICATE", f"duplicate emulator id {emulator.id}", http_status=500)
            emulators[emulator.id] = emulator

        bios_groups: dict[str, BiosGroupSpec] = {}
        for raw in bios_data.get("groups", []):
            files: list[BiosFileSpec] = []
            for item in raw.get("files", []):
                files.append(BiosFileSpec(
                    name=item["name"],
                    aliases=tuple(str(a) for a in item.get("aliases", [])),
                    region=item.get("region"),
                    md5=tuple(str(h).lower() for h in item.get("md5", [])),
                    sha1=tuple(str(h).lower() for h in item.get("sha1", [])),
                    size_bytes=item.get("size_bytes"),
                    match=item.get("match", "file"),
                    required=bool(item.get("required", True)),
                    note=item.get("note"),
                    expected_subdirs=tuple(str(s) for s in item.get("expected_subdirs", [])),
                    pattern=item.get("pattern"),
                    min_files=int(item.get("min_files", 1)),
                    installer=bool(item.get("installer", False)),
                ))
            group = BiosGroupSpec(
                id=raw["id"],
                platform=raw["platform"],
                label=raw.get("label", raw["id"]),
                mode=raw.get("mode", "any_of"),
                kind=raw.get("kind", "bios"),
                required=bool(raw.get("required", True)),
                required_for=[str(e) for e in raw.get("required_for", [])],
                recommended_for=[str(e) for e in raw.get("recommended_for", [])],
                files=files,
                allow_unknown=bool(raw.get("allow_unknown", False)),
                filename_patterns=[str(p) for p in raw.get("filename_patterns", [])],
                notes=[str(n) for n in raw.get("notes", [])],
                sources=raw.get("sources", []),
                raw=raw,
            )
            if group.id in bios_groups:
                raise EmuError("CATALOG_DUPLICATE", f"duplicate bios group id {group.id}", http_status=500)
            bios_groups[group.id] = group

        devices: dict[str, DeviceSpec] = {}
        for raw in devices_data.get("devices", []):
            device = DeviceSpec(
                id=raw["id"],
                label=raw.get("label", raw["id"]),
                os_family=raw.get("os_family", "linux"),
                match=raw.get("match", {}),
                display=raw.get("display", {}),
                default_for=[str(x) for x in raw.get("default_for", [])],
                notes=[str(n) for n in raw.get("notes", [])],
                raw=raw,
            )
            devices[device.id] = device

        catalog = cls(
            data_dir=Path(data_dir),
            schema=int(catalog_data.get("schema", CATALOG_SCHEMA)),
            updated=str(catalog_data.get("updated", "")),
            platforms=platforms,
            emulators=emulators,
            bios_groups=bios_groups,
            devices=devices,
            os_data=os_data,
            builtin_configs=list(configs_data.get("configs", [])),
            raw_catalog=catalog_data,
        )
        issues = catalog.validate()
        errors = [i for i in issues if i["severity"] == "error"]
        if strict and errors:
            first = errors[0]
            raise EmuError("CATALOG_INVALID", f"{first['code']}: {first['message']}",
                           http_status=500, details={"issues": errors[:20]})
        return catalog

    # ---- validation -----------------------------------------------------
    def validate(self) -> list[dict[str, Any]]:
        issues: list[dict[str, Any]] = []

        def issue(severity: str, code: str, message: str, where: str | None = None) -> None:
            issues.append({"severity": severity, "code": code, "message": message, "where": where})

        known_families = set((self.os_data.get("families") or {}).keys()) or {"linux", "windows", "macos"}
        known_distros: dict[str, set[str]] = {}
        for family_id, family in (self.os_data.get("families") or {}).items():
            known_distros[family_id] = {str(d.get("id")) for d in family.get("distros", [])}

        for platform in self.platforms.values():
            for emu_id in platform.emulator_ids:
                emu = self.emulators.get(emu_id)
                if not emu:
                    issue("error", "PLATFORM_EMULATOR_UNKNOWN", f"platform {platform.id} references unknown emulator {emu_id}", platform.id)
                elif platform.id not in emu.platforms:
                    issue("error", "PLATFORM_BACKREF", f"emulator {emu_id} does not list platform {platform.id}", platform.id)
            if platform.default_emulator and platform.default_emulator not in platform.emulator_ids:
                issue("error", "DEFAULT_EMULATOR", f"platform {platform.id} default emulator is not in emulator_ids", platform.id)
            for group_id in platform.bios_group_ids:
                group = self.bios_groups.get(group_id)
                if not group:
                    issue("error", "PLATFORM_BIOS_UNKNOWN", f"platform {platform.id} references unknown BIOS group {group_id}", platform.id)
                elif group.platform != platform.id:
                    issue("error", "PLATFORM_BIOS_MISMATCH", f"BIOS group {group_id} belongs to {group.platform}, not {platform.id}", platform.id)

        for emu in self.emulators.values():
            if not SAFE_ID_RE.match(emu.id):
                issue("error", "EMULATOR_ID", f"unsafe emulator id {emu.id}", emu.id)
            if not emu.platforms:
                issue("error", "EMULATOR_PLATFORMS", f"emulator {emu.id} lists no platforms", emu.id)
            for platform_id in emu.platforms:
                platform = self.platforms.get(platform_id)
                if not platform:
                    issue("error", "EMULATOR_PLATFORM_UNKNOWN", f"emulator {emu.id} references unknown platform {platform_id}", emu.id)
                elif emu.id not in platform.emulator_ids:
                    issue("warning", "EMULATOR_BACKREF", f"platform {platform_id} does not list emulator {emu.id}", emu.id)
            flatpak_ids = [m.app_id for m in emu.install_methods if m.type == "flatpak"]
            for method in emu.install_methods:
                if method.type not in INSTALL_TYPES:
                    issue("error", "INSTALL_TYPE", f"{emu.id}/{method.id}: unknown install type {method.type}", emu.id)
                if method.type == "flatpak" and not method.app_id:
                    issue("error", "FLATPAK_APP_ID", f"{emu.id}/{method.id}: flatpak method lacks app_id", emu.id)
                if method.type == "appimage" and not method.url and not (method.repo and method.asset):
                    issue("error", "APPIMAGE_URL", f"{emu.id}/{method.id}: appimage method lacks url, or repo and asset", emu.id)
                if method.type == "appimage" and method.url and not method.sha256:
                    issue("warning", "APPIMAGE_NO_CHECKSUM", f"{emu.id}/{method.id}: appimage has no sha256; installs will be refused", emu.id)
                if method.type == "system" and not (method.packages or method.package):
                    issue("error", "SYSTEM_PACKAGE", f"{emu.id}/{method.id}: system method lacks package names", emu.id)
                families = _as_list(method.os_spec.get("families") or method.os_spec.get("family"))
                for family in families:
                    if family not in known_families:
                        issue("warning", "INSTALL_OS_FAMILY", f"{emu.id}/{method.id}: unknown OS family {family}", emu.id)
                distros = _as_list(method.os_spec.get("distros") or method.os_spec.get("distro"))
                for distro in distros:
                    if not any(distro in s for s in known_distros.values()):
                        issue("warning", "INSTALL_OS_DISTRO", f"{emu.id}/{method.id}: unknown distro {distro}", emu.id)
                for apk in method.apk:
                    where = f"{emu.id}/{method.id}"
                    if not apk.get("abis") or not set(apk["abis"]) <= ANDROID_ABIS or not set(apk["abis"]) <= set(emu.android_abis):
                        issue("error", "APK_ABIS", f"{where}: an apk names its processors, each one of the emulator's android_abis", emu.id)
                    if apk.get("package") not in emu.android_packages:
                        issue("error", "APK_PACKAGE", f"{where}: apk package {apk.get('package')} is not one of its android_packages", emu.id)
                    pinned = str(apk.get("url", "")).startswith("https://") and len(str(apk.get("sha256", ""))) == 64
                    if not pinned and not (apk.get("repo") and apk.get("asset")):
                        issue("error", "APK_SOURCE", f"{where}: an apk needs url and sha256, or repo and asset", emu.id)
            if not set(emu.android_abis) <= ANDROID_ABIS:
                issue("error", "ANDROID_ABIS", f"emulator {emu.id}: unknown processor in android_abis", emu.id)
            if len(flatpak_ids) != len(set(flatpak_ids)):
                issue("warning", "FLATPAK_DUPLICATE", f"emulator {emu.id} has duplicate flatpak app ids", emu.id)

            loc_ids: set[str] = set()
            for loc in emu.locations:
                if loc.id in loc_ids:
                    issue("error", "LOCATION_DUPLICATE", f"emulator {emu.id} has duplicate location {loc.id}", emu.id)
                loc_ids.add(loc.id)
                if loc.kind not in LOCATION_KINDS:
                    issue("error", "LOCATION_KIND", f"{emu.id}/{loc.id}: unknown kind {loc.kind}", emu.id)
                if loc.mode not in LOCATION_MODES:
                    issue("error", "LOCATION_MODE", f"{emu.id}/{loc.id}: unknown mode {loc.mode}", emu.id)
                unknown = _template_vars(loc.path_template) - BASE_TEMPLATE_VARS
                if unknown:
                    issue("error", "LOCATION_TEMPLATE", f"{emu.id}/{loc.id}: unknown template vars {sorted(unknown)}", emu.id)
                if loc.mode == "rom_adjacent" and loc.path_template:
                    issue("warning", "LOCATION_ROM_ADJACENT_PATH", f"{emu.id}/{loc.id}: rom_adjacent ignores path_template", emu.id)
                if loc.mode == "file" and not loc.globs:
                    issue("error", "LOCATION_GLOB", f"{emu.id}/{loc.id}: file location needs globs", emu.id)
                if loc.mode == "rom_adjacent" and not loc.globs:
                    issue("error", "LOCATION_GLOB", f"{emu.id}/{loc.id}: rom_adjacent location needs globs", emu.id)
                if loc.mode == "dir" and not (loc.globs or loc.dir_glob):
                    issue("warning", "LOCATION_DIR_GLOB", f"{emu.id}/{loc.id}: dir location has no dir glob", emu.id)
                for variant in loc.variants:
                    if variant.startswith("flatpak:") and variant.split(":", 1)[1] not in flatpak_ids:
                        issue("error", "LOCATION_VARIANT", f"{emu.id}/{loc.id}: variant {variant} has no matching flatpak method", emu.id)
                    elif variant.startswith("android:") and variant.split(":", 1)[1] not in emu.android_packages:
                        issue("error", "LOCATION_VARIANT", f"{emu.id}/{loc.id}: variant {variant} is not one of its android_packages", emu.id)
                    elif variant not in {"native", "emudeck"} and not variant.startswith(("flatpak:", "android:")):
                        issue("error", "LOCATION_VARIANT", f"{emu.id}/{loc.id}: unknown variant {variant}", emu.id)
                if "{android_storage}" in loc.path_template and loc.android_access not in ANDROID_ACCESS:
                    issue("error", "LOCATION_ANDROID_ACCESS", f"{emu.id}/{loc.id}: an Android row needs android_access (shared or app_data)", emu.id)
                if loc.game_id_regex:
                    try:
                        re.compile(loc.game_id_regex)
                    except re.error as exc:
                        issue("error", "LOCATION_REGEX", f"{emu.id}/{loc.id}: bad game_id_regex: {exc}", emu.id)

            for bios_dir in emu.bios_dirs:
                unknown = _template_vars(bios_dir.path_template) - BASE_TEMPLATE_VARS
                if unknown:
                    issue("error", "BIOS_DIR_TEMPLATE", f"{emu.id}: unknown template vars in bios dir {sorted(unknown)}", emu.id)
                for platform_id in bios_dir.platforms:
                    if platform_id not in emu.platforms:
                        issue("warning", "BIOS_DIR_PLATFORM", f"{emu.id}: bios dir platform {platform_id} not supported", emu.id)

            for firmware in emu.firmware_dirs:
                unknown = (_template_vars(firmware.path_template) | _template_vars(firmware.home_template)) - BASE_TEMPLATE_VARS
                if unknown:
                    issue("error", "FIRMWARE_DIR_TEMPLATE", f"{emu.id}: unknown template vars in firmware dir {sorted(unknown)}", emu.id)
                if firmware.layout not in {"folder", "flat"}:
                    issue("error", "FIRMWARE_DIR_LAYOUT", f"{emu.id}: unknown firmware layout {firmware.layout}", emu.id)
                for platform_id in firmware.platforms:
                    if platform_id not in emu.platforms:
                        issue("error", "FIRMWARE_DIR_PLATFORM", f"{emu.id}: firmware dir platform {platform_id} not supported", emu.id)

            for target in emu.config_targets.values():
                if target.format not in CONFIG_FORMATS:
                    issue("error", "CONFIG_FORMAT", f"{emu.id}/{target.id}: unsupported format {target.format}", emu.id)
                if target.strategy not in {"merge", "replace"}:
                    issue("error", "CONFIG_STRATEGY", f"{emu.id}/{target.id}: unsupported strategy {target.strategy}", emu.id)
                if not target.paths:
                    issue("error", "CONFIG_PATHS", f"{emu.id}/{target.id}: no OS paths", emu.id)
                for key, template in target.paths.items():
                    if key not in {"linux-flatpak", "linux-native", "linux-emudeck", "windows", "macos"}:
                        issue("warning", "CONFIG_OS_KEY", f"{emu.id}/{target.id}: unknown OS path key {key}", emu.id)
                    unknown = _template_vars(template) - BASE_TEMPLATE_VARS
                    if unknown:
                        issue("error", "CONFIG_TEMPLATE", f"{emu.id}/{target.id}: unknown template vars {sorted(unknown)}", emu.id)

            raw_ra = emu.raw.get("retroachievements")
            if isinstance(raw_ra, dict) and raw_ra.get("supported") is not False:
                target_id = str(raw_ra.get("target") or "")
                if target_id not in emu.config_targets:
                    issue("error", "CHEEVOS_TARGET",
                          f"{emu.id}: retroachievements names unknown config target {target_id!r}", emu.id)
                fields = raw_ra.get("fields")
                if not isinstance(fields, dict):
                    issue("error", "CHEEVOS_FIELDS", f"{emu.id}: retroachievements has no fields", emu.id)
                else:
                    for role in ("username", "token", "enabled"):
                        if role not in fields:
                            issue("error", "CHEEVOS_FIELDS",
                                  f"{emu.id}: retroachievements has no {role} field", emu.id)
                cipher = str(raw_ra.get("token_cipher") or "")
                if cipher and cipher not in tokenbox.CIPHERS:
                    issue("error", "CHEEVOS_CIPHER",
                          f"{emu.id}: unknown token_cipher {cipher!r}", emu.id)
                cores = raw_ra.get("cores")
                if cores is not None:
                    if not isinstance(cores, dict):
                        issue("error", "CHEEVOS_CORES", f"{emu.id}: cores must map platforms to core names", emu.id)
                    else:
                        for platform_id, names in cores.items():
                            if platform_id not in self.platforms:
                                issue("error", "CHEEVOS_CORE_PLATFORM",
                                      f"{emu.id}: core list for unknown platform {platform_id}", emu.id)
                            elif platform_id not in emu.platforms:
                                issue("error", "CHEEVOS_CORE_PLATFORM",
                                      f"{emu.id}: core list for {platform_id}, which it does not play", emu.id)
                            if not isinstance(names, list) or not names:
                                issue("error", "CHEEVOS_CORES",
                                      f"{emu.id}: platform {platform_id} has no supported cores", emu.id)

        for group in self.bios_groups.values():
            platform = self.platforms.get(group.platform)
            if not platform:
                issue("error", "BIOS_PLATFORM", f"BIOS group {group.id} references unknown platform {group.platform}", group.id)
            if group.mode not in {"any_of", "all_of"}:
                issue("error", "BIOS_MODE", f"BIOS group {group.id}: unknown mode {group.mode}", group.id)
            if group.kind not in {"bios", "keys", "firmware", "storage"}:
                issue("error", "BIOS_KIND", f"BIOS group {group.id}: unknown kind {group.kind}", group.id)
            if not group.files and not group.allow_unknown:
                issue("error", "BIOS_FILES", f"BIOS group {group.id}: no files", group.id)
            for emu_id in [*group.required_for, *group.recommended_for]:
                emu = self.emulators.get(emu_id)
                if not emu:
                    issue("error", "BIOS_EMULATOR", f"BIOS group {group.id}: unknown emulator {emu_id}", group.id)
                elif platform and group.platform not in emu.platforms:
                    issue("warning", "BIOS_EMULATOR_PLATFORM", f"BIOS group {group.id}: {emu_id} does not support {group.platform}", group.id)
            for item in group.files:
                if item.match not in {"file", "dir", "set"}:
                    issue("error", "BIOS_MATCH", f"BIOS group {group.id}/{item.name}: match must be file, dir or set", group.id)
                if not SAFE_FILE_RE.match(item.name) and not item.name.endswith("/"):
                    issue("error", "BIOS_NAME", f"BIOS group {group.id}: unsafe name {item.name}", group.id)
                for alias in item.aliases:
                    if not SAFE_FILE_RE.match(alias) and not alias.endswith("/"):
                        issue("error", "BIOS_ALIAS", f"BIOS group {group.id}: unsafe alias {alias}", group.id)
                for digest in item.md5:
                    if not MD5_RE.match(digest):
                        issue("error", "BIOS_MD5", f"BIOS group {group.id}/{item.name}: bad md5 {digest}", group.id)
                for digest in item.sha1:
                    if not SHA1_RE.match(digest):
                        issue("error", "BIOS_SHA1", f"BIOS group {group.id}/{item.name}: bad sha1 {digest}", group.id)
                if item.size_bytes is not None and item.size_bytes <= 0:
                    issue("error", "BIOS_SIZE", f"BIOS group {group.id}/{item.name}: size must be positive", group.id)
            if platform and group.id not in platform.bios_group_ids:
                issue("warning", "BIOS_BACKREF", f"platform {platform.id} does not list BIOS group {group.id}", group.id)

        for device in self.devices.values():
            if device.os_family not in known_families:
                issue("error", "DEVICE_OS", f"device {device.id}: unknown OS family {device.os_family}", device.id)
            for family in device.default_for:
                if family not in known_families:
                    issue("warning", "DEVICE_DEFAULT_OS", f"device {device.id}: default_for unknown family {family}", device.id)

        for config in self.builtin_configs:
            slug = config.get("slug", "")
            if not SAFE_SLUG_RE.match(slug):
                issue("error", "CONFIG_SLUG", f"builtin config has unsafe slug {slug!r}", slug)
            emu = self.emulators.get(config.get("emulator"))
            if not emu:
                issue("error", "CONFIG_EMULATOR", f"builtin config {slug}: unknown emulator", slug)
                continue
            for platform_id in config.get("platforms", []):
                if platform_id not in emu.platforms:
                    issue("error", "CONFIG_PLATFORM", f"builtin config {slug}: {emu.id} does not support {platform_id}", slug)
            try:
                parse_os_string(_os_spec_to_string(config.get("os")))
            except Exception as exc:  # noqa: BLE001
                issue("error", "CONFIG_OS", f"builtin config {slug}: bad os spec: {exc}", slug)
            device = config.get("device")
            if device and device not in self.devices:
                issue("warning", "CONFIG_DEVICE", f"builtin config {slug}: unknown device {device}", slug)
            files = (config.get("settings") or {}).get("files", [])
            if not files:
                issue("error", "CONFIG_FILES", f"builtin config {slug}: no settings files", slug)
            for entry in files:
                target_id = entry.get("target")
                if target_id not in emu.config_targets:
                    issue("error", "CONFIG_TARGET", f"builtin config {slug}: unknown target {target_id}", slug)

        return issues

    # ---- lookups --------------------------------------------------------
    def errors(self) -> list[dict[str, Any]]:
        return [i for i in self.validate() if i["severity"] == "error"]

    def find_platform(self, value: str) -> PlatformSpec | None:
        key = (value or "").strip().lower()
        if key in self.platforms:
            return self.platforms[key]
        for platform in self.platforms.values():
            if key in {a.lower() for a in platform.aliases} or key == platform.emudeck_dir:
                return platform
        return None

    def find_emulator(self, value: str) -> EmulatorSpec | None:
        key = (value or "").strip().lower()
        if key in self.emulators:
            return self.emulators[key]
        for emulator in self.emulators.values():
            names = {emulator.name.lower(), *(a.lower() for a in emulator.raw.get("aliases", []))}
            if key in names:
                return emulator
        return None

    def emulators_for_platform(self, platform_id: str) -> list[EmulatorSpec]:
        platform = self.platforms.get(platform_id)
        if not platform:
            return []
        return [self.emulators[e] for e in platform.emulator_ids if e in self.emulators]

    def locations_for(self, emulator_id: str, kind: str | Iterable[str] | None = None) -> list[LocationSpec]:
        emulator = self.emulators.get(emulator_id)
        if not emulator:
            return []
        kinds = {kind} if isinstance(kind, str) else set(kind or [])
        return [loc for loc in emulator.locations if not kinds or loc.kind in kinds]

    def bios_dirs_for(self, emulator_id: str, platform_id: str | None = None) -> list[BiosDirSpec]:
        emulator = self.emulators.get(emulator_id)
        if not emulator:
            return []
        return [
            item for item in emulator.bios_dirs
            if not item.platforms or platform_id in item.platforms or platform_id is None
        ]

    def bios_groups_for(self, platform_id: str) -> list[BiosGroupSpec]:
        platform = self.platforms.get(platform_id)
        if not platform:
            return []
        return [self.bios_groups[g] for g in platform.bios_group_ids if g in self.bios_groups]

    def device_for(self, family: str) -> DeviceSpec | None:
        for device in self.devices.values():
            if family in device.default_for:
                return device
        for device in self.devices.values():
            if device.os_family == family:
                return device
        return None

    def flatpak_app_id(self, emulator_id: str) -> str | None:
        emulator = self.emulators.get(emulator_id)
        return emulator.flatpak_app_id if emulator else None

    def platform_folder(self, platform_id: str) -> str | None:
        platform = self.platforms.get(platform_id)
        return platform.emudeck_dir if platform else None

    def summary(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "updated": self.updated,
            "platforms": len(self.platforms),
            "emulators": len(self.emulators),
            "bios_groups": len(self.bios_groups),
            "devices": len(self.devices),
            "os_families": len(self.os_data.get("families", {})),
            "builtin_configs": len(self.builtin_configs),
        }

    def to_dict(self, include: set[str] | None = None) -> dict[str, Any]:
        include = include or {"platforms", "emulators", "devices", "os"}
        data: dict[str, Any] = {"schema": self.schema, "updated": self.updated, "summary": self.summary()}
        if "platforms" in include:
            data["platforms"] = [p.raw for p in self.platforms.values()]
        if "emulators" in include:
            data["emulators"] = [e.raw for e in self.emulators.values()]
        if "devices" in include:
            data["devices"] = [d.raw for d in self.devices.values()]
        if "os" in include:
            data["os"] = self.os_data
        if "bios" in include:
            data["bios"] = [g.raw for g in self.bios_groups.values()]
        return data


def _os_spec_to_string(spec: Any) -> str:
    if isinstance(spec, str):
        return spec
    if not isinstance(spec, dict):
        return ""
    family = spec.get("family") or (spec.get("families") or [None])[0]
    distro = spec.get("distro") or (spec.get("distros") or [None])[0]
    versions = spec.get("versions") or ([spec.get("version")] if spec.get("version") else [])
    version = versions[0] if versions else None
    parts = [p for p in (family, distro, version) if p]
    return "/".join(str(p) for p in parts)


def _android_api(raw: dict[str, Any]) -> tuple[int | None, int | None]:
    spec = raw.get("android_api") or {}
    low, high = spec.get("min"), spec.get("max")
    return (int(low) if low is not None else None, int(high) if high is not None else None)


def runs_on(abis: Iterable[str], target: OsTarget) -> bool:
    """Whether code for one of `abis` runs on this host.  Nothing said, on
    either side, rules nothing out."""
    wanted = set(abis)
    return target.family != "android" or not target.abis or not wanted or bool(wanted & set(target.abis))


def android_methods(emulator: EmulatorSpec, target: OsTarget) -> list[tuple[InstallMethodSpec, dict[str, Any]]]:
    """The ways to install an emulator that work on this Android device, each
    with its one download for this processor (`apk`).  A TV has no web browser
    and its Google Play lists only apps made for TVs, so a method that needs
    either is left out or says `needs_browser`."""
    out: list[tuple[InstallMethodSpec, dict[str, Any]]] = []
    for method in emulator.install_methods:
        if "android" not in _as_list(method.os_spec.get("families") or method.os_spec.get("family")):
            out.append((method, {}))
            continue
        if not runs_on(emulator.android_abis, target) or not runs_on(method.android_abis, target):
            continue
        apk = next((item for abi in target.abis for item in method.apk if abi in item.get("abis", [])), None)
        if method.apk and target.abis and apk is None:
            continue
        store = str(method.source or "").startswith("https://play.google.com/")
        if target.tv and store and method.android_tv is False:
            continue
        out.append((method, {"apk": apk, "needs_browser": target.tv and not store and apk is None}))
    return out


def android_row_state(api_range: tuple[int | None, int | None], access: str | None,
                      target: OsTarget, env: Any = None) -> str:
    """How an Android row stands on this host: "applies", "other_version" (the
    emulator does not use this folder on this API level) or "app_private"
    (another app's Android/data on Android 11+).  Rows of other families, and
    hosts that are not Android, always "apply" here; their templates decide.
    EMULIBRARY_ANDROID_FULL_ACCESS=1 (root, or adb shell) reads private rows."""
    if target.family != "android" or (access is None and api_range == (None, None)):
        return "applies"
    api = target.api_level
    low, high = api_range
    if api is not None and ((low is not None and api < low) or (high is not None and api > high)):
        return "other_version"
    if access == "app_data" and api is not None and api >= ANDROID_APP_DATA_MIN_PRIVATE_API:
        full = (env or {}).get("EMULIBRARY_ANDROID_FULL_ACCESS", "") if hasattr(env, "get") else ""
        if full not in {"1", "true", "yes"}:
            return "app_private"
    return "applies"


_XDG_VARS = ("{config_home}", "{data_home}", "{flatpak_config}", "{flatpak_data}", "{home}/.")
_MAC_VARS = ("{mac_library}", "{mac_appsupport}", "{mac_documents}")


def linux_row_on_mac(path: str, siblings: Iterable[str], target: OsTarget) -> bool:
    """Whether a folder row is Linux's on a Mac.  The XDG folders resolve there
    too, because mGBA and PPSSPP use them, but an emulator with macOS rows of
    its own never reads its Linux ones."""
    if target.family != "macos" or not any(name in path for name in _XDG_VARS):
        return False
    return any(name in sibling for sibling in siblings for name in _MAC_VARS)


def os_spec_matches(spec: Any, target: OsTarget) -> bool:
    if spec is None:
        return True
    if isinstance(spec, str):
        return parse_os_string(spec).matches(target)
    if not isinstance(spec, dict):
        return False
    families = _as_list(spec.get("families") or spec.get("family"))
    distros = _as_list(spec.get("distros") or spec.get("distro"))
    versions = [str(v) for v in _as_list(spec.get("versions") or spec.get("version"))]
    excludes = _as_list(spec.get("exclude_distros"))
    if families and target.family not in families:
        return False
    if distros and target.distro not in distros:
        return False
    if excludes and target.distro in excludes:
        return False
    if versions and not any(version_matches(v, target.version) for v in versions):
        return False
    return True


def os_spec_label(spec: Any) -> str:
    if isinstance(spec, str):
        return spec
    if not isinstance(spec, dict):
        return "any"
    families = _as_list(spec.get("families") or spec.get("family"))
    distros = _as_list(spec.get("distros") or spec.get("distro"))
    versions = _as_list(spec.get("versions") or spec.get("version"))
    parts = []
    if families:
        parts.append("/".join(str(x) for x in families))
    if distros:
        parts.append("/".join(str(x) for x in distros))
    if versions:
        parts.append("/".join(str(x) for x in versions))
    return " ".join(parts) if parts else "any"
