# Native API reference

EmuLibrary exposes one C ABI. Every method takes a JSON object and returns a
JSON object, so the same surface is usable from C, C++, C#, Python, Rust, Go and
any language with a C FFI.

## Header

```c
#include <emulibrary/emulibrary.h>

int          emulibrary_abi_version(void);
const char  *emulibrary_version(void);
EmuLibraryHandle *emulibrary_create(const char *config_json);
void         emulibrary_destroy(EmuLibraryHandle *handle);
char        *emulibrary_call(EmuLibraryHandle *handle, const char *method,
                             const char *payload_json);
void         emulibrary_free_string(char *value);
const char  *emulibrary_last_error(void);
```

`emulibrary_call` returns a heap-allocated UTF-8 JSON string. Free it with
`emulibrary_free_string`. The handle is thread-safe; calls serialize internally.

## Envelope

Success:

```json
{"ok": true, "data": {}}
```

Failure:

```json
{"ok": false, "error": {"code": "PLATFORM_NOT_FOUND", "message": "unknown platform nope"}}
```

`emulibrary_last_error()` returns the most recent error message on the calling
thread. Error codes are stable; messages are diagnostic and may improve.

## Configuration

`emulibrary_create` accepts `{}` or an object:

| Key | Type | Meaning |
| --- | --- | --- |
| `home` | string | Override the user home used for derived paths. |
| `data_dir` | string | Catalogue directory. Defaults to the packaged data directory. |
| `config_file` | string | Layout config path. Defaults to `~/.config/emulibrary/config.json`. |
| `state_dir` | string | Writable state path. Defaults to `~/.local/state/emulibrary`. |
| `emulation_root` | string | Override EmuDeck-compatible root detection. |
| `create_layout` | bool | Create configured layout directories at startup. |

The library locates data in this order: explicit `data_dir`, a `data`
directory beside the caller, `share/emulibrary/data` relative to the library,
then the platform data directory. A missing catalogue produces an empty
catalogue rather than a crash.

## Methods

### `status`

Payload `{}`. Returns:

```json
{
  "available": true,
  "version": "1.0.0",
  "os": {"family": "linux", "distro": "endeavouros", "version": "", "canonical": "linux/endeavouros"},
  "device": {"id": "linux-desktop", "label": "Linux desktop"},
  "catalog": {"platforms": 151, "emulators": 18, "bios_groups": 53},
  "emudeck": {"detected": true, "root": "/home/me/Emulation"},
  "layout": {"preset": "emudeck", "root": "/home/me/Emulation", "roms_root": "..."},
  "warnings": []
}
```

### `layout` and `layout.set`

`layout` returns the resolved layout. `layout.set` accepts:

```json
{"preset": "emudeck", "root": "/home/me/Emulation", "create": true}
```

Presets: `auto`, `emudeck`, `romm`, `portable`, `custom`. `custom` needs a
`root` or explicit `roms_root`/`bios_root`. Paths must be absolute and cannot be
the filesystem root. The result is persisted atomically and returned in the same
shape as `layout`.

Errors: `LAYOUT_PRESET_UNKNOWN`, `LAYOUT_PATH_NOT_ABSOLUTE`,
`LAYOUT_PATH_UNSAFE`, `LAYOUT_CUSTOM_ROOTS_REQUIRED`, `CONFIG_WRITE_FAILED`.

### `emulators`

Payload `{"platform": "snes"}` or `{}` for all. Returns detected emulators with
`installed`, `install_state`, `installs`, `preferred_variant` and
`install_methods`.

### `platform_mapping`

Payload `{"platform": "snes"}`. Returns the platform's ROM folder, launcher,
launcher readiness, BIOS summary (`bios_required`, `bios_missing`,
`bios_status`, `bios_folder`), detected emulators and the active layout.

### `launch_plan`

Payload:

```json
{"platform": "snes", "emulator": "retroarch", "core": "snes9x",
 "rom_path": "/games/snes/Chrono Trigger (USA).sfc"}
```

Only `platform` and `rom_path` are required. The result contains `available`,
`command`, `argv`, `env`, `cwd`, `rom_path`, `source_rom`, `core`, `variant`,
`variant_kind`, `available_cores`, `bios_ready`, `warnings` and `notes`.

The plan is side-effect-free: EmuLibrary chooses the installed variant
(Flatpak, AppImage, native), selects a ROM file when the emulator expects an ISO
or game file, and resolves the libretro core. The caller spawns it.

Refusal reasons include `EMULATOR_NOT_INSTALLED`, `CORE_REQUIRED`,
`ROM_SELECTION_FAILED`, `ROM_PATH_NOT_ABSOLUTE`, `LAUNCH_NOT_SUPPORTED`,
`EMULATOR_PLATFORM_MISMATCH` and `PLATFORM_NOT_FOUND`.

### `bios`

Payload `{"platform": "psx", "emulator": "duckstation"}`. Returns groups with
`files[]` entries containing `name`, `required`, `status` (`valid`,
`present_unverified`, `missing`, ...) and `path`. EmuLibrary never invents a
hash: files without a known digest are `present_unverified`.

### `saves`

Payload `{"platform": "snes", "emulator": "retroarch"}`. Returns save and
memory-card artifacts with stable IDs, `kind`, `format`, `scope`, `rom_key`,
`platform_scope`, `filename`, `path`, `size_bytes`, `is_dir` and `file_count`.
Save states are not mixed into the battery-save list.

`platform_scope` says whether the folder a file was found in can name its platform:
`specific` when the emulator (or the location) serves at most two platforms, `shared`
when it serves more. RetroArch keeps every system's `.srm` in one `saves/` directory,
so its artifacts are `shared` — a client may still match one to a game by name, but
must not present it as "this platform's save".

### `configs` and `config`

`configs` returns built-in configuration documents, optionally filtered by
`emulator` or `platform`. `config` takes `{"slug": "..."}` and returns one
document.

### `cheevos`

> Python/CLI only for now: `emulibrary_call` answers `cheevos.*` with
> `METHOD_NOT_FOUND`. Use the Python layer or the `emulibrary cheevos` CLI.

RetroAchievements accounts live in each emulator's own configuration file. The
catalogue's `retroachievements` block says which file and which keys, so the
library can read and write the account without a per-emulator branch in a client.

- `cheevos status` lists the installed emulators that keep an account, the
  account each holds (username, whether a token is set), and the installed
  emulators with no block. A row also carries `writable` (and `write_reason` when
  it is false), the `platforms` it can report achievements for, and, for a
  frontend like RetroArch, the `cores` that report them per platform.
- `cheevos support --emulator <id> --platform <id> [--core <name>]` answers
  whether that emulator/core can report RetroAchievements for the platform,
  naming the cores that would work when it cannot.
- `cheevos login --password` takes `emulator`, `username`, a password and an
  optional `hardcore`; the password is traded once for a Connect API login token
  at `dorequest.php?r=login2`, and only the token is written. The files are
  backed up and only those keys are merged.
- `cheevos login --token` writes an existing login token instead; it is checked
  against retroachievements.org unless `--no-verify` is passed.
- `cheevos login --all` writes the same account into every installed emulator
  that supports it.
- `cheevos logout` clears the account keys (including PCSX2's `secrets.ini` and
  PPSSPP's `ppsspp_retroachievements.dat`) and turns achievements off.

### `catalog` and `catalog.summary`

Return the full catalogue or just counts. These are useful for diagnostics and
for checking that a packaged data directory loaded.

## Threading and lifetime

- One handle may be used from multiple threads; calls are serialized.
- A handle owns a snapshot of the config and catalogue at creation time.
  Settings changed outside the handle require a new handle.
- `emulibrary_destroy` invalidates the handle; outstanding result strings remain
  valid until individually freed.
- `emulibrary_free_string(NULL)` is a no-op.

## C example

```c
#include <stdio.h>
#include <stdlib.h>
#include <emulibrary/emulibrary.h>

int main(void) {
    EmuLibraryHandle *lib = emulibrary_create("{}");
    if (!lib) {
        fprintf(stderr, "%s\n", emulibrary_last_error());
        return 1;
    }
    char *raw = emulibrary_call(lib, "status", "{}");
    puts(raw);
    emulibrary_free_string(raw);
    emulibrary_destroy(lib);
    return 0;
}
```

## Python example

```python
from emulibrary_native import NativeLibrary

with NativeLibrary("/usr/local/lib/libemulibrary.so") as lib:
    plan = lib.call("launch_plan", {
        "platform": "psx",
        "rom_path": "/games/psx/Metal Gear Solid.chd",
    })
    print(plan["argv"])
```
