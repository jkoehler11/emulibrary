# EmuLibrary

**API-first management of emulators, BIOS/system files, saves, named per-OS configurations,
directory layouts, and launch argv.**

EmuDeck is excellent at turning a Steam Deck into a curated appliance. EmuLibrary is the
opposite shape: a small library and HTTP API that another app, script, or front-end can call on
Linux, macOS, or Windows. It deliberately has no UI. The first implementation target is Linux;
Windows and macOS are modelled in the catalogue so clients can ask "what would this look like on
Windows 11?" without pretending the local filesystem is that machine.

```text
Platform + OS + Emulator
        │
        ├── emulators available / installed / why not
        ├── BIOS + firmware + keys: present, valid hash, wrong folder, wrong case, packed
        ├── saves: list, inspect, download, import with backup
        ├── named configs: list, render, dry-run, apply with backup
        └── installs: plan, job, typed status, cancellation, verification
```

## Current status

- **Linux local operations are implemented**: OS/distro/version detection, Flatpak/native/EmuDeck
  path resolution, BIOS scanning, save listing/import, config rendering/apply, Flatpak/system/
  AppImage install jobs.
- **Layout and launching are implemented**: named directory structures, ROM/BIOS/save/state/tool
  roots, and side-effect-free launch plans for Flatpak/native/AppImage emulators.
- **Windows and macOS are first-class targets in the metadata model**: named configs, OS
  matching, install-method support, and path placeholders. Runtime installers and local scans for
  those OSes are intentionally marked `planned` / `OS_NOT_SUPPORTED_YET` rather than guessed.
- **Catalogue now carries** 21 platforms, 18 emulators, 13 BIOS/system-file groups, 20 named
  built-in configs, and 78 save/BIOS path locations. Every BIOS hash is sourced; unknown hashes
  are represented as unknown.

## What it solves that is normally painful

1. **One emulator, several install topologies.** Flatpak sandboxes (`~/.var/app`), native XDG
   paths, AppImages, EmuDeck trees, and ROM-adjacent saves all have different roots. EmuLibrary
   resolves them per emulator and reports which variant a file came from.
2. **BIOS files lie.** A correct filename can contain the wrong region, a truncated dump, a
   zipped file, or the right file in the wrong subdirectory. The BIOS report separates
   `missing`, `invalid_hash`, `invalid_size`, `packed`, `misplaced`, and `case_mismatch`, and
   gives a remediation for each.
3. **Saves are not all `<rom>.srm`.** RetroArch sorts by core, DuckStation uses memory cards,
   Dolphin uses raw cards or GCI folders, PPSSPP saves are directories, 3DS/RPCS3/Ryujinx saves
   are title-ID trees, and mGBA/Snes9x write next to the ROM. The API returns a typed artifact
   with `kind`, `format`, `scope`, `rom_key`, `game_id`, and `is_dir`.
4. **"Same game" is exact.** `Game (USA).srm` and `Game (USA) (En,Fr).srm` are different saves.
   Matching uses the whole stem; no shared-prefix matching. This is the bug class that makes a
   game load the wrong save.
5. **Steam Deck is not a hostname.** Device detection reads DMI (`Jupiter` / `Galileo`, vendor
   `Valve`); explicit `device=` overrides it. OS detection is `family/distro/version`, not just
   `linux`.
6. **Installation is a job, not a boolean.** Every install has a plan, phases, progress, typed
   messages, a persisted log, verification, idempotent "already installed" behavior, and
   cancellation. It never prompts for sudo, and it refuses unverified AppImage downloads.
7. **Configs are data with names, not code.** Built-ins and user submissions live in a SQLite
   registry keyed by a stable slug. Render first, apply second; applying merges keys, preserves
   unknown keys and comments, writes atomically, and backs up the previous file.

## Quick start

Requires Python 3.11+.

```bash
cd emulibrary
python3 -m venv .venv && . .venv/bin/activate
pip install -e .
emulibrary serve --host 127.0.0.1 --port 8765
```

Open <http://127.0.0.1:8765/docs> for the generated OpenAPI UI. Every endpoint is under `/v1`
and returns the same envelope:

```json
{
  "ok": true,
  "status": {"code": "OK", "message": "", "level": "info"},
  "data": {},
  "meta": {
    "os": {"family": "linux", "distro": "debian", "version": "13", "canonical": "linux/debian/13"},
    "device": {"id": "linux-desktop"},
    "read_only": false
  }
}
```

## OS targeting: family → distro → version

The canonical form is `family/distro/version`:

| Query | Meaning |
| --- | --- |
| `os=linux` | any Linux |
| `os=linux/arch` | any Arch Linux |
| `os=linux/arch/rolling` | Arch rolling |
| `os=linux/steamos/3.6` | SteamOS 3.6 |
| `os=linux/debian/13` | Debian 13 |
| `os=windows/10` | Windows 10 |
| `os=windows/11` | Windows 11 |
| `os=macos/15` | macOS 15 |

Detection is real: `/etc/os-release` for Linux (SteamOS `3.6.20` normalises to `3.6`), the NT
build for Windows (`22631` → Windows 11, `19045` → Windows 10), and the macOS major release.
Catalog and config queries accept any target. **Local scan endpoints** (`/v1/saves`, `/v1/bios`)
reject a target that is not the host (`501 OS_MISMATCH`) instead of returning another machine's
files. Install preflight is host-only; `/install-options?os=...` still tells you what the
catalogue supports for another OS, with `FOREIGN_OS` / `OS_NOT_SUPPORTED_YET` reasons.

## API at a glance

All query endpoints are `GET`. Mutations are explicit `POST`s.

| Endpoint | Purpose |
| --- | --- |
| `GET /v1/health` | liveness; no auth |
| `GET /v1/system` | OS/distro/version, device, tools, paths, EmuDeck, counts |
| `GET /v1/os` | detected OS + supported OS catalogue |
| `GET /v1/devices` · `/v1/devices/detect` | device profiles and DMI evidence |
| `GET /v1/platforms` · `/v1/platforms/{id}` | platforms, default emulators, BIOS groups |
| `GET /v1/emulators?platform=&os=&installed=` | emulator list with install state and methods |
| `GET /v1/emulators/{id}` | detail, locations, paths, config targets, sources |
| `GET /v1/emulators/{id}/install-options?os=` | method-by-method applicability |
| `GET /v1/emulators/{id}/install-plan?method=` | exact commands without changes |
| `GET /v1/bios?platform=&emulator=` | BIOS/system-file scan |
| `GET /v1/saves?platform=&os=&emulator=` | save artifacts per platform/OS/emulator |
| `GET /v1/saves/{id}` · `/content` | artifact metadata and bytes |
| `POST /v1/saves` · `/v1/saves/upload` | import a save (JSON/base64 or multipart) |
| `GET /v1/configs?emulator=&os=&device=` | named configs from the DB |
| `GET /v1/configs/{id_or_slug}` | config + rendered preview |
| `POST /v1/configs/{id_or_slug}/apply` | dry-run/apply with merge and backup |
| `GET /v1/configs/{id_or_slug}/export` | portable JSON export |
| `POST /v1/config-submissions` | submit a named config for review |
| `GET /v1/config-submissions` | review queue (admin) |
| `POST /v1/config-submissions/{id}/approve` · `/reject` | moderation |
| `GET /v1/layout` · `PUT /v1/layout` | resolved directory structure and presets; set/create |
| `GET /v1/launch-plan?platform=&emulator=&rom_path=` | argv/env/cwd for an installed emulator |
| `GET /v1/installs` · `POST /v1/installs` | list/create install jobs |
| `GET /v1/installs/{id}` · `/cancel` · `/log` | status, cancellation, NDJSON log |
| `GET /v1/catalog` · `/v1/catalog/health` | full catalogue and data integrity report |

### Examples

```bash
# What is installed for PS2 on Arch Linux?
curl -s 'http://127.0.0.1:8765/v1/emulators?platform=ps2&os=linux/arch/rolling' | jq '.data.emulators[0] | {id, installed, install_state, install_methods}'

# What does DuckStation need for a US PlayStation BIOS?
curl -s 'http://127.0.0.1:8765/v1/bios?platform=psx&emulator=duckstation' | jq '.data | {ready, summary, groups: [.groups[].files[] | {name, status, misplaced, case_mismatch}]}'

# Choose a RomM-shaped tree (dry run by default)
curl -s -X PUT 'http://127.0.0.1:8765/v1/layout' -H 'Content-Type: application/json' \
  -d '{"preset":"romm","root":"/home/james/RomM","create":true}' | jq '.data | {preset, roms_root, bios_root}'

# Build a launch plan; the caller owns the process
curl -s 'http://127.0.0.1:8765/v1/launch-plan?platform=gc&emulator=dolphin&rom_path=/home/james/RomM/roms/ngc/game.rvz' | jq '.data | {available, command, cwd, reason}'

# List PS1 saves and how they are shaped
curl -s 'http://127.0.0.1:8765/v1/saves?platform=psx&emulator=duckstation' | jq '.data.saves[] | {rom_key, kind, format, scope, size_bytes, path}'

# Import a memory card, backing up the existing one
curl -s -X POST 'http://127.0.0.1:8765/v1/saves' \
  -H 'content-type: application/json' \
  -d '{"platform":"psx","emulator":"duckstation","filename":"Game.mcd","content_base64":"TkVXLUNBUkQ=","conflict":"backup"}' | jq

# A named Steam Deck config, rendered (no write)
curl -s 'http://127.0.0.1:8765/v1/configs?emulator=dolphin&os=linux/steamos/3.6&device=steamdeck' | jq '.data.configs[] | {slug, name, os, device, applicable_on_this_host}'

# Apply it after previewing; dry_run defaults to true
curl -s -X POST 'http://127.0.0.1:8765/v1/configs/dolphin-steamdeck-balanced/apply' \
  -H 'content-type: application/json' -d '{"dry_run":true}' | jq '.data.summary'

# Submit a user config (pending review)
curl -s -X POST 'http://127.0.0.1:8765/v1/config-submissions' \
  -H 'content-type: application/json' \
  -d '{"name":"My Arch Dolphin Profile","emulator":"dolphin","platforms":["gc"],"os":{"families":["linux"],"distros":["arch"],"versions":["rolling"]},"device":"linux-desktop","settings":{"files":[{"target":"dolphin-gfx","settings":{"Settings":{"InternalResolution":"6"}}}]},"author":"you","license":"CC0-1.0"}' | jq
```

### Install job shape

```json
{
  "id": "job_…",
  "emulator": "dolphin",
  "method": "flatpak",
  "method_type": "flatpak",
  "scope": "user",
  "state": "running",
  "phase": "installing",
  "progress": 35,
  "messages": [
    {"at": "…", "level": "info", "code": "STARTING", "message": "Starting flatpak installation of Dolphin."},
    {"at": "…", "level": "info", "code": "COMMAND", "message": "flatpak install --user --noninteractive flathub org.DolphinEmu.dolphin-emu"}
  ],
  "result": null,
  "error": null
}
```

`state` is one of `queued`, `running`, `succeeded`, `failed`, `cancelled`, `planned`. `error`
carries a code, message, and remediation. The job log is persisted
as NDJSON under `$EMULIB_STATE_DIR/jobs/<id>.log` and is available at `/v1/installs/{id}/log`.

## Named config database

Configs are stored in SQLite at `$EMULIB_STATE_DIR/emulibrary.db`.

- **Built-ins** have `status: "builtin"`, stable slugs (for example
  `dolphin-steamdeck-balanced`), and are re-seeded at startup without overwriting user rows.
- **Submissions** get a generated `cfg_…` id and a slug derived from their name. They are
  `pending` until approved, `approved` when public, or `rejected`. The review queue requires
  localhost or `EMULIB_ADMIN_TOKEN`.
- **Names are the interface.** `GET /v1/configs/{id_or_slug}` accepts either. Search is
  `?q=`. Tags and authors are filterable.
- **Submissions are validated** against the catalogue: emulator and platforms must exist, every
  settings target must exist for that emulator, INI/CFG values must be scalar and newline-free,
  sizes are capped, and a license is required.
- **Applying is merge-first.** INI/cfg keys are replaced in place; comments and unknown keys are
  preserved. Existing files are backed up before writes, and every write is atomic.

Set `EMULIB_CONFIG_AUTO_APPROVE=1` only on a trusted single-user instance. Otherwise leave
submissions pending and approve them via the API.

## Configuration

Environment variables (all optional):

| Variable | Default | Effect |
| --- | --- | --- |
| `EMULIB_HOME` | current home | home used for derived paths; useful for tests |
| `EMULIB_DATA_DIR` | packaged `emulibrary/data` | catalogue directory |
| `EMULIB_STATE_DIR` | `$XDG_STATE_HOME/emulibrary` | DB, backups, job logs |
| `EMULIB_CONFIG_FILE` | `~/.config/emulibrary/config.json` | roots/install policy |
| `EMULIB_EMULATION_ROOT` | auto-detected EmuDeck tree | override the active Emulation root |
| `EMULIB_ROM_DIRS` | from config file | `os.pathsep`-separated ROM roots, needed for ROM-adjacent saves |
| `EMULIB_READ_ONLY` | `0` | refuse all mutations with `403 READ_ONLY` |
| `EMULIB_API_TOKEN` | unset | require `Authorization: Bearer …` on `/v1` (health stays open) |
| `EMULIB_ADMIN_TOKEN` | unset | separate token for config review |
| `EMULIB_CONFIG_AUTO_APPROVE` | `0` | auto-approve submissions |
| `EMULIB_INSTALL_SCOPE` | `user` | default Flatpak scope |
| `EMULIB_ALLOW_SUDO` | `0` | allow `sudo -n` for system packages; never prompts |
| `EMULIB_MAX_SAVE_BYTES` | 64 MiB | import/upload cap |
| `EMULIB_DETECTION_TTL` | `10` | seconds to cache tool/Flatpak detection |
| `EMULIB_HTTP_HOST` / `EMULIB_HTTP_PORT` | `127.0.0.1` / `8765` | bind address |
| `EMULIB_CORS_ORIGINS` | unset | comma-separated browser origins |

Example `~/.config/emulibrary/config.json`:

```json
{
  "emulation_root": "/home/james/Emulation/Emulation",
  "rom_dirs": ["/home/james/Emulation/Emulation/roms"],
  "layout": {"preset": "emudeck", "root": "/home/james/Emulation/Emulation"},
  "install": {"scope": "user", "allow_sudo": false}
}
```

EmuDeck is detected from `~/.config/EmuDeck/settings.sh` / `settings.json`. It handles the
common nested layout where `storagePath` is `/home/james/Emulation` but `romsPath` points at
`/home/james/Emulation/Emulation/roms`; the active tree is the one containing `roms`, `bios`,
`saves`, and `tools`. The `emudeck.warnings` field calls out the nesting instead of silently
picking a stale outer tree.

## Safety and honesty

- **Read-only scanning by default.** GETs never write. `/v1/configs/{id}/apply` defaults to
  `dry_run: true`; save imports default to `conflict: backup`.
- **No silent privilege escalation.** System package installs are refused with `NEEDS_SUDO`
  unless root or passwordless `sudo -n` is explicitly allowed. Flatpak user scope is the default.
- **No unverified downloads.** An AppImage method without a SHA-256 is `UNVERIFIED_DOWNLOAD_REFUSED`.
- **No BIOS downloads.** The project reports and validates system files; it never bundles or
  fetches copyrighted BIOS/firmware/keys.
- **No invented hashes.** Each BIOS hash has a source in `data/bios.json`; files without a known
  hash are `present_unverified`, never `valid`.
- **Backups and atomic writes.** Save imports and config applies back up existing files and
  replace via temp file + `os.replace`.
- **Local by default.** Binds `127.0.0.1`; API/admin tokens are opt-in for remote deployments.

## Testing

```bash
PYTHONPATH=. python3 -m unittest discover -v
```

89 tests cover OS parsing/detection, EmuDeck nesting, layout presets and persistence, path
expansion, catalogue integrity, exact save matching, directory/title-ID saves, BIOS
hash/folder/case/zip states, config merge/apply, user submissions, Flatpak/AppImage install jobs,
launch plans, API auth/read-only behavior, and save uploads.

## Project layout

```
emulibrary/
├── emulibrary/
│   ├── api/                 FastAPI app, routes, serializers
│   ├── core/                OS/path/layout/catalog/detection/saves/BIOS/config/launch/install logic
│   └── data/                catalogue JSON (platforms, emulators, BIOS, OS, configs)
├── docs/                    design, API reference, data provenance
├── tests/                   stdlib unittest suite
├── pyproject.toml
└── README.md
```

## Roadmap

- macOS/Windows runtime adapters: install providers, path roots, and local save scans.
- Import/export of directory-shaped saves (PSP SAVEDATA, 3DS title trees) as safe archives.
- More curated named configs and a public config registry (signing, revisions, votes).
- Optional ROM library index for richer orphan matching and "save for this ROM" queries.
- Flatpak/AppImage update checks and uninstall jobs.
- Catalogue CI that verifies links and BIOS hashes against upstream documentation.

## License

MIT. See [LICENSE](LICENSE). EmuLibrary is an independent project; emulator names and BIOS
files belong to their respective owners.
