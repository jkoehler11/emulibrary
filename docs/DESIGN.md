# Design

## Goals

EmuLibrary is a native C++ library with a C ABI, not an emulator process manager or a front-end. It answers
six questions for a caller:

1. Which emulators support this platform on this OS/distro/version?
2. Are they installed, where, and how?
3. Which BIOS/system files are required and what is wrong with the local copies?
4. Which saves exist, what shape are they, and how do I safely add one?
5. Which named configuration should be used for this emulator/OS/device, and what exactly will
   change if I apply it?
6. Given a platform, emulator and ROM path, what exact argv/env/cwd starts it?

Launch plans stop at the process boundary: EmuLibrary resolves variants, cores and
emulator-specific arguments, but the caller spawns and supervises the process. Non-goals:
downloading ROMs, downloading copyrighted BIOS/firmware, managing a ROM library, and GUI. Those
are natural clients of this API.

## Layers

```text
C ABI                   emulibrary_call(method, JSON) -> JSON
      │
Domain services         status, layout, platform mapping, launch plans, BIOS/save inventory
      │
Domain + catalogue      catalog.json, bios.json, launch.json, os.json, devices.json, configs.json
      │
Platform adapters       Linux/macOS/Windows OS detection, path templates, Flatpak/native/EmuDeck
```

The C++ library is the runtime. The Python compatibility core mirrors the older domain layer for
callers mid-migration; it has no web server. The C ABI is the only network-free boundary a
front-end needs.

## OS targeting

An `OsTarget` is `(family, distro, version, arch, version_full, build)`. Canonical strings are
`family/distro/version`; missing pieces are wildcards. The parser accepts `linux`,
`linux/steamos/3.6`, `arch`, `debian/13`, `windows/11`, `windows/windows/11`, and
`macos/15`.

Matching has three distinct uses:

- **Catalogue/config matching**: a config with `families: ["linux"]` matches every Linux distro;
  one with `distros: ["steamos"], versions: ["3.6"]` is exact. Listings return `os_match` so a
  client can prefer exact over family fallback. Pin a version only when the settings differ by
  release (Windows 10 vs 11). The Steam Deck configs pin `distros: ["steamos"]` and
  `device: "steamdeck"` but no version, so they keep matching as SteamOS updates.
- **Local scan**: `saves` and `bios` bind to the host. In the Python core a different
  distro/version is rejected with `OS_MISMATCH` rather than silently reading the host's files under
  another OS's label. The native library only answers for the host.
- **Install preflight**: plans are host-only. `install-options` for another OS reports catalogue
  applicability and `runtime_support`, with `FOREIGN_OS` / `OS_NOT_SUPPORTED_YET`, but does not
  pretend it can install it here.

Detection reads `/etc/os-release` (SteamOS `3.6.20` normalises to `3.6`; Arch is `rolling`), the
Windows NT build (`>= 22000` is Windows 11), or the macOS major release. Device detection reads
DMI product/vendor (`Jupiter`/`Galileo` + `Valve` → Steam Deck) and falls back to the family's
default device. A config with a `device` only applies on that device, in both cores, and both
compare family, distro and version the same way.

The native core reads the Windows build with `RtlGetVersion` (not `GetVersionEx`, which reports
6.2 to a process without a compatibility manifest), falling back to the registry's
`CurrentBuildNumber`. It reports `version` `10`/`11` and `version_full` `10.0.<build>`; Windows
Server follows the same build rule. `EMULIBRARY_OS_RELEASE`, `EMULIBRARY_WINDOWS_BUILD`,
`EMULIBRARY_DMI_ROOT`, `EMULIBRARY_DEVICE_TREE` and `EMULIBRARY_MAC_APP_DIRS` point the native
detector at fixture values.

On SteamOS and Bazzite a `system` (package-manager) install plan is refused with
`SYSTEM_READ_ONLY`: pacman (SteamOS) or dnf (Bazzite) is present, but the root filesystem is
read-only and every update replaces it. Flatpak is the install path there, and config previews
prefer an emulator's Flatpak path.

Bazzite reports `ID=bazzite` with `ID_LIKE=fedora`; both cores report it as `bazzite`, not
`fedora`, and its version is the Fedora base (`linux/bazzite/45`). `VARIANT_ID` (`bazzite-deck`,
`bazzite-gnome`, ...) is kept in the Python core's `extra`. The Steam Deck configs apply on
Bazzite as on SteamOS, when the device is a Deck. Both cores resolve distro ids the same way:
os-release `ID` through one alias table (`linuxmint` -> `mint`), else the first known `ID_LIKE`
entry (CachyOS -> `arch`), else the raw `ID`.

Android is detected before Linux (Android is a Linux kernel with no os-release). The native
core reads `ro.build.version.sdk` and `ro.build.version.release` with
`__system_property_get`; the Python core uses `platform.android_ver()` (Python 3.13+) or,
under Termux's Python (which reports Linux), `/system/build.prop`. Both report
`android/android/<release>` with `api_level`, and decide storage and launch rules by API level,
not by release name: 12 and 12L are both "12" but API 31 and 32. `EMULIBRARY_ANDROID_SDK`
(`34`, or `34:14`) stands in for a device on Linux, in both cores' tests.

## Directory layouts

`PathContext` owns a resolved `Layout`: `preset`, `root`, `naming`, `roms_root`, `bios_root`,
`saves_root`, `states_root`, and `tools_root`. `auto` uses a detected EmuDeck tree, otherwise a
portable `~/EmuLibrary`; `emudeck`, `romm`, `portable` and `custom` are explicit presets. The layout
is persisted in the EmuLibrary config file, so game installs, BIOS scans and launch plans agree on
one tree. `romm` naming maps RomM `fs_slug` values to folders (`ngc` → `gc`, `psx` → `ps`), while
`emudeck` keeps EmuDeck's folder names.

Emulator binaries are deliberately outside the layout: Flatpak, distro packages and AppImages keep
their normal locations.

## Paths and variants

Emulators can be installed several ways at once. Every catalogue location is a template plus a
variant filter:

```json
{
  "id": "duckstation-memcards-flatpak",
  "kind": "memory_card",
  "format": "psx-memcard",
  "mode": "file",
  "path": "{flatpak_config}/duckstation",
  "globs": ["memcards/*.mcd"],
  "variants": ["flatpak:org.duckstation.DuckStation"],
  "depth": 2,
  "rom_key": "basename"
}
```

`PathContext` expands only known variables: `home`, `config_home`, `data_home`, `state_home`,
`cache_home`, `flatpak_config`, `flatpak_data`, `flatpak_cache`, `emulation_root`,
`emudeck_roms`, `emudeck_bios`, `emudeck_saves`, `emudeck_tools`, `libretro_dir`. An unresolved
variable is reported, not replaced with a guess. `libretro_dir` is where a distribution keeps
libretro cores (`/usr/lib/libretro` by default, `EMULIBRARY_LIBRETRO_DIR` to override), and the
native core and the Python core answer it identically. Windows/macOS placeholders (`{win_appdata}`,
`{win_documents}`, `{mac_appsupport}`) render to `%APPDATA%` / `~/Library/...` with
`resolved: false` on Linux.

`detect_emudeck()` reads `~/.config/EmuDeck/settings.sh` and `settings.json`, prefers the active
tree containing `roms`, `bios`, `saves`, and `tools`, handles the nested
`Emulation/Emulation/roms` layout, and emits a warning when `storagePath` points at the outer
tree. EmuDeck is a path source, not an install variant; the launcher readiness is reported
separately.

Glob matching is bounded: a depth limit, an entry cap, no directory symlink following, and
relative-path matching (`GC/*.raw`, `memcards/*.mcd`, `**/title/**/data/00000001.sav`).

## Launch plans

`build_launch_plan()` is deterministic and side-effect free. It reads the launch catalogue, checks
the target OS is the host OS, resolves the requested or default emulator, and returns
`{available, emulator, method, command, argv, env, cwd, core, reason, warnings}`. The command uses
the detected Flatpak/native/AppImage variant. RetroArch gets `-L <core>` when the core exists;
Dolphin gets `-e`; xemu requires an XISO and picks a file from a folder; Ryujinx gets `--path`.
Missing emulators and unsupported systems are typed refusals (`EMULATOR_NOT_INSTALLED`,
`FOREIGN_OS`, `EMULATOR_PLATFORM_MISMATCH`), never a guessed command.

## BIOS/system files

`data/bios.json` groups requirements per platform. A group is `any_of` or `all_of`; files can be
required or optional, have aliases, regions, sizes, MD5/SHA-1 lists, and expected subdirectories.

The scanner indexes each search directory once (files, dirs, zip members), then evaluates:

| Status | Meaning |
| --- | --- |
| `valid` | hash matches a known dump |
| `present_unverified` | name/size present, no known hash to verify |
| `invalid_hash` | file present but hash does not match |
| `invalid_size` | file present but size is wrong |
| `packed` | only found inside a `.zip`; extraction required |
| `missing` | not found |

Orthogonal flags are `misplaced` (wrong subdirectory, e.g. `dc_boot.bin` outside `dc/` or
`dreamcast/`) and `case_mismatch` (FAT/SD-card filename case on a case-sensitive Linux
filesystem). Each issue carries a remediation. The group is satisfied only by valid/unverified
files; a required group that is not satisfied makes `ready: false`.

Unknown-name patterns (`scph*.bin` for PS2) can satisfy an `allow_unknown` group, with a
`present_unverified` entry and `unknown_matches`. This avoids claiming a complete PS2 hash
database that the project does not have.

No BIOS/firmware/keys are downloaded. PS3 firmware is detected by `dev_flash`; Switch keys are
reported but never bundled.

## Saves

A save is an **artifact**, not an abstract game slot. This is deliberate: a PS1 memory card can
hold many games; a PS2 card is card-scoped; a PSP save is a directory; a 3DS save is a title-ID
tree.

Fields: `kind` (`save`, `memory_card`, `state`), `format`, `scope` (`game`, `card`, `console`),
`is_dir`, `file_count`, `size_bytes`, `rom_key`, `game_id`, `title_id`, `path`, `variant`,
`confidence`.

- **Exact stem matching.** `Game (USA).srm` and `Game (USA) (En,Fr).srm` are different keys.
  Only known save extension suffixes are stripped. There is no shared-prefix or "stem + space"
  matching.
- **ROM-adjacent saves.** mGBA and Snes9x default to saving beside the ROM. Those locations have
  `mode: "rom_adjacent"` and scan only configured `EMULIB_ROM_DIRS`; import requires `rom_dir` or
  exactly one configured root. `orphan` is computed against a bounded ROM index.
- **ROM index.** When ROM dirs are configured, artifacts get `orphan` and `matching_rom` fields.
  For title-ID saves the key is a title id, not a filename.
- **Stable ids.** `id` is base64url JSON of emulator, platform, location, relative path, and an
  optional ROM-root index. The library validates the emulator/location/path and re-scans on read,
  so a crafted id cannot read arbitrary files.
- **Import.** File-based locations only in v0.1. `kind: "auto"` selects `memory_card` for
  `.mcd/.mcr/.vmu/.vmi/.ps2/.raw/.gci/.mpk`. The target directory is the fixed prefix of the
  location glob (`memcards/*.mcd` → `memcards/`). The filename is sanitized; the extension must
  be allowed unless `force`; the write is atomic. `conflict` is `backup` (default), `fail`, or
  `overwrite`; backups include a manifest and SHA-256.
- **Directory saves.** PSP SAVEDATA, RPCS3 savedata, Ryujinx title dirs, and 3DS title saves are
  listed as directory/file artifacts with game/title ids. Importing a whole directory is
  intentionally rejected (`SAVE_TARGET_MISSING` / not implemented) rather than zip-slipping a
  half-written tree.

## Named configurations

`ConfigStore` is SQLite (`configs`, `config_revisions`). Built-ins are seeded from
`data/configs.json` and updated by slug; user rows are never overwritten. Fields include name,
slug, emulator, platforms, OS constraint, device, settings, author, license, tested, tags,
status, source, provenance, version, review metadata.

Status flow: `builtin` (trusted), `pending` (submitted), `approved` (public), `rejected`.
Listings return builtin + approved only. The store is part of the Python core; the native library
reads the built-ins alone.

Submission validation:

- emulator exists; platforms are a non-empty subset of its platforms;
- OS spec parses and names a known family; unknown distro/version is a warning, not a rejection;
- device exists and belongs to that OS family;
- every settings target exists for the emulator;
- INI settings are section → key → scalar; cfg settings are flat key → scalar; JSON is recursive;
- no newlines/control characters, ≤ 64 KiB settings, ≤ 8 files;
- slug is 3–64 lowercase letters/numbers/hyphens; license is from the allowed set.

Rendering:

- INI: line-based merge preserving comments/unknown sections; replaces keys, appends missing ones.
- CFG: line-based `key = value` merge, quoting strings.
- JSON: deep merge.
- Paths are chosen from the catalogue target for the **config's OS** (`windows` →
  `%USERPROFILE%...`), not the host OS. `matches_host`/`device_match` describe whether applying
  here is appropriate.
- Applying defaults to `dry_run: true`; an actual apply backs up existing files and uses
  temp-file + `os.replace`.

## Installation

`InstallPlan` is deterministic: method, scope, steps, commands, warnings, already-installed
flag, and remediation. Providers:

- **Flatpak** (default on Linux): user scope, `flatpak install --user --noninteractive flathub
  <app>`, optional `remote-add`, then `flatpak info --show-version`. No sudo; system scope reports
  possible polkit authorization instead of prompting. The native library adds the distribution's
  `flatpak` package first where there is none.
- **System**: distro/version-gated package names; preflight checks the manager and package.
  Administrator rights come from being root, from explicitly allowed passwordless `sudo -n`, or, in
  the native library, from the desktop's own password question (`pkexec`); otherwise it refuses.
- **winget** (Windows): the package id from the catalogue, without prompts.
- **AppImage**: requires SHA-256, downloads to a managed data directory, verifies before
  `chmod`/rename; unverified downloads are refused. The native library first installs a system
  library the method `needs` and the host lacks, or warns where it cannot.
- **Portable archive** and **Mac app**: a release from the emulator's own project, checked against
  its published or pinned SHA-256 and unpacked into the user's data folder, or `~/Applications`.
  The native library runs these.
- **Manual/planned**: returns a structured reason and remediation; never runs an unverified
  installer.

The native library keeps one JSON file and one NDJSON log per job in `<state_dir>/jobs`; it has no
SQLite. The Python core persists jobs in SQLite (`install_jobs`) and as NDJSON logs. States: `queued`, `running`,
`succeeded`, `failed`, `cancelled`, `planned`. Messages have level/code/text/remediation.
Subprocess output is streamed; cancellation sends SIGTERM to the process group and then SIGKILL.
On restart, unfinished jobs become `failed` with `JOB_INTERRUPTED` rather than staying forever
"running". Successful installs verify with the provider and invalidate the detection cache.

## Error/status contract

Errors use the same envelope with `ok: false` and an `error` object containing `code`, `message`
and optional `remediation`. Important codes:
`PLATFORM_NOT_FOUND`, `EMULATOR_NOT_FOUND`, `EMULATOR_PLATFORM_MISMATCH`, `OS_MISMATCH`,
`OS_NOT_SUPPORTED_YET`, `READ_ONLY`, `SAVE_TARGET_MISSING`, `SAVE_FORMAT_MISMATCH`,
`SAVE_EXISTS`, `BIOS_*`, `CONFIG_INVALID`, `CONFIG_OS_MISMATCH`, `FLATPAK_NOT_AVAILABLE`,
`NEEDS_SUDO`, `SYSTEM_READ_ONLY`, `UNVERIFIED_DOWNLOAD_REFUSED`, `CHECKSUM_MISMATCH`, `INSTALL_CANCELLED`.

## Testing

The Python compatibility suite uses only stdlib `unittest`. Fixtures create fake homes with
Flatpak/XDG/EmuDeck trees, fake `flatpak` executables, and synthetic BIOS hashes. The native suite
is `ctest` and covers the C ABI, catalogue loading, layout persistence, detection and launch
planning. Tests assert failure states, not just happy paths: hash mismatch,
case mismatch, packed BIOS, traversal rejection, wrong ROM dir, read-only, auth, OS mismatch,
already-installed idempotency.

## Deliberate tradeoffs

- **Catalogue confidence over completeness.** Missing a platform entry is better than inventing
  hashes or paths. `confidence` and `sources` are part of each record.
- **BIOS repair only when asked.** `bios.repair` copies files the scan accepts into the folder the
  emulator reads, and never moves, renames or replaces one. A scan changes nothing.
- **No directory-save import yet.** Refusing is safer than a half-supported zip extraction.
- **Local-only v0.1 scanning.** A remote/multi-host deployment needs a host agent; the API shape
  is ready for it, but pretending a Linux process can scan Windows is not.
