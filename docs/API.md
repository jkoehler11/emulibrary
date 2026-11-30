# HTTP API reference

Base path: `/v1`. Interactive schema: `/openapi.json`, `/docs`.

## Envelope

Success:

```json
{"ok": true, "status": {"code": "OK", "message": "", "level": "info"}, "data": {}, "meta": {}}
```

Failure:

```json
{"ok": false, "status": {"code": "SAVE_EXISTS", "message": "...", "level": "error", "remediation": "..."}, "meta": {}}
```

`meta` contains the detected OS, device, catalogue version, `read_only`, and a timestamp.

## Auth

- If `EMULIB_API_TOKEN` is set, every `/v1` route except `/v1/health` requires
  `Authorization: Bearer <token>`.
- Config review (`GET /v1/config-submissions`, approve/reject) additionally requires localhost or
  `EMULIB_ADMIN_TOKEN`.
- If no tokens are set, the default localhost bind is the security boundary.

## Common query parameters

- `os`: `linux`, `linux/arch/rolling`, `linux/steamos/3.6`, `windows/10`, `windows/11`,
  `macos/15`, etc. Local scan endpoints reject a target that is not the host with `501
  OS_MISMATCH`.
- `emulator`: catalogue id or unique alias.
- `platform`: catalogue id or alias (`ps1`, `ngc`, `megadrive`, `dreamcast`).

## System

### `GET /v1/system?refresh=false`

Detected OS, device, tools, Flatpak apps/remotes, EmuDeck layout, path roots, settings, catalogue
counts, config DB counts, read-only state.

### `GET /v1/os`

Detected OS plus the shipped OS catalogue (`families[].distros[].versions[]`).

### `GET /v1/devices` · `GET /v1/devices/detect`

Device profiles and DMI evidence. `/devices/detect` returns:
`{device: {id, label, detected, confidence, evidence}, os: {...}}`.

### `GET /v1/catalog?include=platforms,emulators,devices,os,bios`
### `GET /v1/catalog/health`

`health` returns `healthy`, `errors`, `warnings`, and counts. Catalogue integrity errors are
startup failures; this endpoint is for diagnostics.

## Layout

### `GET /v1/layout`

Resolved directory structure: `preset`, `requested_preset`, `root`, `roms_root`, `bios_root`,
`saves_root`, `states_root`, `tools_root`, `naming`, `configured`, `exists`, `presets[]`,
`platforms[]`, `warnings[]`. `presets[]` includes label, description and default root; `platforms[]`
contains the actual ROM/save folder for each catalogue platform.

### `PUT /v1/layout`

Body: `{preset, root, create, roms_root?, bios_root?, saves_root?, states_root?, tools_root?}`.
`preset` is `auto`, `emudeck`, `romm`, `portable` or `custom`. `custom` requires at least one
explicit root. `create: true` makes the selected directories; the default is a preview. The layout
is persisted to the EmuLibrary config file. ROM/BIOS roots drive installs and scans; save/state/
tool roots are exposed for callers that stage files, while emulator save discovery remains native.

## Launch

### `GET /v1/launch-plan?platform=gc&emulator=dolphin&rom_path=/path/game.rvz`

Side-effect-free plan: `{available, platform, emulator, method, command[], argv[], env, cwd, core,
reason, warnings[]}`. `command` is the executable plus arguments. `available: false` carries a
typed `reason` such as `EMULATOR_NOT_INSTALLED`, `FOREIGN_OS`, `EMULATOR_NOT_FOUND` or
`EMULATOR_PLATFORM_MISMATCH`; no command is guessed. `emulator` is optional and defaults to the
platform's chosen emulator. The caller spawns the process.

## Platforms

### `GET /v1/platforms?os=&include_emulators=&q=`

Platforms with `default_emulator`, `emulator_ids`, `bios_group_ids`, and optional emulator
summaries. `installed_state_known` is false when `os` is not the host.

### `GET /v1/platforms/{platform_id}?os=&include_paths=`

Platform detail plus emulator summaries and BIOS group metadata. `include_paths=true` exposes
location templates/globs, BIOS dirs, and config targets (useful for debugging; no secrets).

## Emulators

### `GET /v1/emulators?platform=&os=&installed=&q=&include_installs=&include_paths=`

Each item has `installed` (bool or null when not the host), `install_state`
(`installed|not_installed|manual_required|unsupported_os|unknown`), `preferred_variant`,
`installs[]`, `capabilities`, `bios_group_ids`, `config_targets`, and `install_methods[]`.
Method entries include `applicable`, `available`, and a typed `reason`
(`FLATPAK_NOT_AVAILABLE`, `TARGET_NOT_HOST`, `FOREIGN_OS`, `OS_NOT_SUPPORTED_YET`, etc.).

### `GET /v1/emulators/{emulator_id}`

Full detail including locations, BIOS dirs, config file targets, named configs, notes, sources.

### `GET /v1/emulators/{emulator_id}/install-options?os=&scope=&allow_sudo=`

Method-by-method preflight. On the host this includes a concrete plan; for another OS it reports
catalogue applicability without pretending local tooling exists.

### `GET /v1/emulators/{emulator_id}/install-plan?method=&scope=&allow_sudo=`

A plan with exact commands, warnings, already-installed state, and remediation. Host OS only.

## BIOS / system files

### `GET /v1/bios?platform=&emulator=&scan=true`

Without `platform`: registry summary. With `platform`: scan.

Key response fields:

```json
{
  "ready": false,
  "summary": {"required_groups": 1, "required_satisfied": 0, "required_missing": 1},
  "groups": [{
    "id": "psx-bios", "mode": "any_of", "level": "required", "status": "invalid",
    "files": [{
      "name": "scph5501.bin", "status": "invalid_hash", "present": true,
      "misplaced": false, "case_mismatch": false, "packed": false,
      "found": {"path": "...", "hash_status": "mismatch", "md5": "..."}
    }],
    "issues": [{"code": "BIOS_HASH_MISMATCH", "message": "...", "remediation": "..."}]
  }],
  "search_dirs": [{"path": "...", "exists": true, "source": "duckstation:documented"}]
}
```

Statuses: `valid`, `present_unverified`, `invalid_hash`, `invalid_size`, `packed`, `missing`.
Flags: `misplaced`, `case_mismatch`. `allow_unknown` groups may be satisfied by a matching
filename pattern and return `unknown_matches`.

`GET /v1/bios/{platform}` and `GET /v1/system-files...` are aliases.

## Saves

### `GET /v1/saves?platform=&os=&emulator=&kind=&kinds=&include_states=&rom_key=&game_id=&format=&scope=&orphan=&checksum=&include_locations=`

Platform is required. `emulator` omitted means all emulators for the platform. Default kinds are
`save,memory_card`; `include_states=true` adds `state`.

Each artifact:

```json
{
  "id": "sv1_...",
  "emulator": "duckstation",
  "platform": "psx",
  "kind": "memory_card",
  "format": "psx-memcard",
  "scope": "card",
  "is_dir": false,
  "file_count": 1,
  "size_bytes": 131072,
  "rom_key": "Game",
  "game_id": null,
  "title_id": null,
  "path": "/home/.../memcards/Game.mcd",
  "relative_path": "memcards/Game.mcd",
  "variant": "flatpak:org.duckstation.DuckStation",
  "mtime": "...",
  "writable": true,
  "sha256": null,
  "duplicate_of": null,
  "orphan": null,
  "confidence": "documented"
}
```

`rom_key` matching is exact (case-insensitive). Directory artifacts report `is_dir: true` and a
recursive `size_bytes`/`file_count`.

### `GET /v1/saves/{save_id}` · `GET /v1/saves/{save_id}/content`

Metadata re-validated against the catalogue, or raw bytes for file artifacts. Directory artifacts
return `409 SAVE_IS_DIRECTORY` on `/content`.

### `POST /v1/saves` (JSON)

```json
{
  "platform": "psx",
  "emulator": "duckstation",
  "filename": "Game.mcd",
  "kind": "auto",
  "conflict": "backup",
  "dry_run": false,
  "content_base64": "TkVXLUNBUkQ="
}
```

Exactly one of `content_base64` or `source_path` is required. `source_path` must be under the
home, a configured ROM dir, or `/tmp`. `rom_key` + `rom_dir` supports ROM-adjacent emulators
(mGBA/Snes9x). `conflict` is `backup|fail|overwrite`. Response includes target path, bytes,
SHA-256, backup manifest, and `kind` (resolved from `auto`).

### `POST /v1/saves/upload` (multipart)

Fields: `platform`, `emulator`, `file`, optional `os`, `rom_key`, `filename`, `kind`, `conflict`,
`dry_run`, `location_id`, `create_dirs`, `force`, `rom_dir`. Same semantics as JSON, streamed with
the configured size limit.

## Named configs

### `GET /v1/configs?emulator=&platform=&os=&device=&status=&q=&author=&tag=&include_non_public=&limit=&offset=&sort=`

Returns `configs[]`, `total`, `limit`, `offset`, `order`. Public listing is builtin + approved.
Each item includes `os_match` (`exact|distro|family|...`), `device_match`, and
`applicable_on_this_host`. `status=pending|rejected` or `include_non_public=true` requires admin.

### `GET /v1/configs/{id_or_slug}?render=true&include_content=true`

Config metadata plus a rendered preview (`render.files[]`) with target path, resolved flag,
existing/changed state, diff, and rendered content. A Windows config rendered on Linux shows
`%USERPROFILE%...` with `resolved: false`.

### `POST /v1/configs/{id_or_slug}/apply`

```json
{"dry_run": true, "backup": true, "create_dirs": true, "force": false}
```

`dry_run` defaults to true. The response has `summary` (`written`, `would_write`, `unchanged`,
`errors`) and per-file action/backup. `force` only bypasses device/OS intent checks; unresolved
foreign paths still cannot be written.

### `GET /v1/configs/{id_or_slug}/export`

Portable JSON with schema, timestamp, and the named config.

### Submissions

`POST /v1/config-submissions` with the config body directly (name, emulator, platforms, os,
device, settings, author, license, description, tags, tested, emulator_version, provenance).

`GET /v1/config-submissions?status=&emulator=` (admin), `GET /v1/config-submissions/{id}`
(admin), `POST /v1/config-submissions/{id}/approve` and `/reject` with optional `{"note": "..."}`.

## Installs

### `GET /v1/installs?emulator=&state=&limit=`
### `POST /v1/installs`

```json
{"emulator": "dolphin", "method": "flatpak", "scope": "user", "dry_run": false}
```

Response `202` with a queued/running job, `200` for planned/already-installed, `409` for a failed
preflight. The job is persisted; `Location: /v1/installs/{id}`.

### `GET /v1/installs/{id}` · `POST /v1/installs/{id}/cancel` · `GET /v1/installs/{id}/log`

Job states: `queued`, `running`, `succeeded`, `failed`, `cancelled`, `planned`. Messages carry
`code`, `level`, `message`, optional `remediation`. The log is NDJSON.

## Error codes

| Code | HTTP | When |
| --- | --- | --- |
| `PLATFORM_NOT_FOUND` / `EMULATOR_NOT_FOUND` | 404 | unknown id |
| `EMULATOR_PLATFORM_MISMATCH` | 400 | emulator does not support platform |
| `OS_UNKNOWN` / `OS_MISMATCH` | 400/501 | bad target or non-host local scan |
| `VALIDATION_ERROR` | 422 | FastAPI body/query validation |
| `READ_ONLY` | 403 | mutation while read-only |
| `SAVE_TARGET_MISSING` / `SAVE_DIRECTORY_MISSING` | 409 | no target or missing dir |
| `SAVE_FORMAT_MISMATCH` | 400 | extension not allowed by location |
| `SAVE_EXISTS` | 409 | `conflict=fail` |
| `SAVE_TOO_LARGE` | 413 | import/upload cap |
| `ROM_DIR_REQUIRED` / `ROM_DIR_NOT_ALLOWED` | 400/403 | ROM-adjacent import |
| `CONFIG_INVALID` | 400 | submission validation |
| `CONFIG_OS_MISMATCH` / `CONFIG_DEVICE_MISMATCH` | 409 | apply on wrong target |
| `CONFIG_PATH_UNRESOLVED` | 409 | path variable/foreign path |
| `FLATPAK_NOT_AVAILABLE` | 409 | no Flatpak |
| `NEEDS_SUDO` | 409 | system package without root |
| `UNVERIFIED_DOWNLOAD_REFUSED` | 409 | AppImage without checksum |
| `CHECKSUM_MISMATCH` | 500 | AppImage verification failure |
| `INSTALL_CANCELLED` | 409 | job cancelled |
| `JOB_NOT_FOUND` | 404 | unknown job |
