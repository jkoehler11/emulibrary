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
`emulibrary_free_string`. The handle is thread-safe; calls serialize internally,
except the install and job calls (see [Threading](#threading-and-lifetime)).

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
thread. Some errors also carry `remediation`, what the user can do about it.
Error codes are stable; messages are diagnostic and may improve.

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
  "version": "1.13.0",
  "os": {"family": "linux", "distro": "endeavouros", "version": "", "canonical": "linux/endeavouros"},
  "device": {"id": "linux-desktop", "label": "Linux desktop"},
  "catalog": {"platforms": 168, "emulators": 36, "bios_groups": 62},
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
`install_methods`. An install has `kind`, `path` or `app_id`, and `scope` (`user`
or `system`); a Flatpak also has `version` and `branch`. A method is `applicable`
when it is for this OS and `available` when it could run now; if not, `reason`
says why. Nothing is asked over the network, so a package may still turn out to be
missing from its source.

Two more fields tell a front-end what an install will ask of the user, so it can say
so first. `setup: "flatpak"` means this Linux has no Flatpak, as Ubuntu comes, and
`install` adds the distribution's own `flatpak` package before the emulator.
`setup: "libraries"` means the same for a system library an AppImage needs to start.
`needs_admin: true` means the desktop will ask for an administrator's password, through
`pkexec`. Without a desktop to ask with, the reason is `FLATPAK_NOT_AVAILABLE` or
`NEEDS_SUDO`.

### `platform_mapping`

Payload `{"platform": "snes"}`. Returns the platform's ROM folder, launcher,
launcher readiness, BIOS summary (`bios_required`, `bios_missing`,
`bios_status`, `bios_folder`), detected emulators and the active layout.

An optional `emulator` (id or name) is the one a person chose: it becomes the
launcher even before it is installed, and `emulator_choice` names it.
`states_root` is the folder it keeps save states in. With RetroArch, `core` is
the core a launch would use; `core_ready` is false when no core for the platform
is installed and no other installed emulator could run it, and `core_missing`
lists the cores that would.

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

On Android the plan has an `intent` to start instead of a program, and the same intent
as an `am start` command. Emulators that open games by `content://` address need it in
`rom_uri`.

Refusal reasons include `EMULATOR_NOT_INSTALLED`, `CORE_REQUIRED`,
`ROM_SELECTION_FAILED`, `ROM_PATH_NOT_ABSOLUTE`, `LAUNCH_NOT_SUPPORTED`,
`EMULATOR_PLATFORM_MISMATCH` and `PLATFORM_NOT_FOUND`, and on Android
`CORE_NOT_IN_BUILD` and `ROM_URI_REQUIRED`.

### `android.cores`

An Android app sees things the library cannot. This tells it which RetroArch cores and
which emulator apps are there, for the calls that follow:

```json
{"packages": {"com.retroarch": {"store": true, "cores": ["fceumm", "snes9x"]}},
 "installed": ["com.retroarch", "org.ppsspp.ppsspp"]}
```

`store` is `true` for the Play Store's RetroArch, which takes only its own cores.
Without `installed`, the emulator list stays as it was. [DATA.md](DATA.md#android) has
the rules.

### `bios`

Payload `{"platform": "psx", "emulator": "duckstation"}`. Returns groups with
`files[]` entries containing `name`, `required`, `status` and `path`. `status` is
`valid`, `present_unverified`, `invalid_hash`, `invalid_size`, `packed` (only
inside a zip) or `missing`. EmuLibrary never invents a hash: files without a
known digest are `present_unverified`. Each group also has `issues`, with what to
do about each file.

The scan covers the emulator's own BIOS folders, the one RetroArch's
`retroarch.cfg` names, EmuDeck's and the layout's, each four folders deep. The
hash of a file inside a zip is not checked.

With an `emulator`, a group is required only if that emulator needs it. Without
one, every emulator's folders are searched.

### `bios.repair`

Payload `{"platform": "psx", "emulator": "retroarch", "dry_run": false}`. Copies
BIOS files the scan found elsewhere into the folder the emulator reads, and
returns `target`, `copied`, `failed` and the new `status`. It copies only files
the scan accepts, and replaces nothing. `dry_run` defaults to `true`.

### `cores`, `core.install` and `core.uninstall`

`cores` takes `platform` and returns the `installed` libretro cores, the
`preferred` and `missing` ones for that platform, and `platform_core`, the one a
launch would use.

`core.install` and `core.uninstall` also take `core`; `dry_run` defaults to
`true`. Installing accepts only a preferred core, and `force` replaces one that is
there. Cores come from the Libretro buildbot: on Windows from the bundle that
matches the installed RetroArch, otherwise the current nightly. The buildbot
publishes no checksums, so these downloads rely on HTTPS alone. The call answers
when the download is done and does not hold up other calls.

### `saves`

Payload `{"platform": "snes", "emulator": "retroarch"}`. Returns save and
memory-card artifacts with stable IDs, `kind`, `format`, `scope`, `rom_key`,
`platform_scope`, `filename`, `path`, `relative_path`, `size_bytes`, `mtime`,
`writable`, `is_dir` and `file_count`. `game_id` and `title_id` are set when the
path names one; Ryujinx's numbered folders are translated to the title id. Save
states are not mixed into the battery-save list.

`checksum: true` also reads each file up to 64 MiB for `sha256`, and names the
first identical one in `duplicate_of`. `include_locations: true` lists every folder
looked in under `by_emulator[].locations`, with `exists`, `writable` and, when a
folder was not read, the `reason`.

`saves_folder` reads that folder instead of every known one, for a RetroArch that is
started on a folder of its own. It needs `"emulator": "retroarch"`; any other emulator
answers `UNSUPPORTED`.

The save folder in RetroArch's `retroarch.cfg` and the memory card folder in
`PCSX2.ini` are scanned as well, with `configured: true` on the location. Saves an
emulator keeps beside the games (mGBA, Snes9x) are not listed here; that location
says so in its `reason`.

`platform_scope` says whether the folder a file was found in can name its platform:
`specific` when the emulator (or the location) serves at most two platforms, `shared`
when it serves more. RetroArch keeps every system's `.srm` in one `saves/` directory,
so its artifacts are `shared` — a client may still match one to a game by name, but
must not present it as "this platform's save".

### `configs` and `config`

`configs` returns built-in configuration documents, optionally filtered by
`emulator` or `platform`. `config` takes `{"slug": "..."}` and returns one
document.

### `config.render`, `config.apply` and `config.first_run`

`config.render` takes a `slug` and returns each file the configuration touches:
`path`, whether it would be `changed`, and the whole `rendered` text.

`config.apply` writes it. Instead of a slug it also takes `emulator`, `target` (an
id from the catalogue's `config_targets`) and `settings`, to set a few keys:

```json
{"emulator": "dolphin", "target": "dolphin-main",
 "settings": {"Interface": {"SkipNKitWarning": "True"}}, "dry_run": false}
```

Only those keys change. Other lines, comments and line ends stay as they are, and
the old file is copied to `<state_dir>/backups` first. A JSON file that cannot be
read is an error, not something to replace. A configuration for another OS or
device needs `force`.

`config.first_run` takes an `emulator` and applies its first-run entry, if this OS
has one. It only adds settings the file lacks and marks a setup wizard as done; a
setting the person already has keeps its value.

`config.apply` and `config.first_run` take `dry_run`, which defaults to `true`.

### `cheevos`

RetroAchievements accounts live in each emulator's own configuration file. The
catalogue's `retroachievements` block says which file and which keys.

- `cheevos.status` lists the installed emulators that keep an account, the account
  each holds (`username`, `token_set`, `hardcore`, `signed_in`), and those with no
  support. `hardcore` is null when the emulator's file does not say. A row also
  carries `writable` (and `write_reason`) and, per platform, whether it can report
  achievements and with which cores.
- `cheevos.support` takes `emulator`, `platform` and an optional `core`, and says
  whether that combination can report achievements, and if not why.
- `cheevos.connect` trades `username` and `password` for a login token;
  `cheevos.verify` does the same with an earlier `token`. Nothing is written. The
  password is not kept, and is never on a command line. Needs `curl`.
- `cheevos.login` writes `username` and `token` (never the Web API key), and
  `hardcore` if given, into one `emulator`, or into every installed one that
  supports it. It does not check the token: call `cheevos.verify` first.
- `cheevos.logout` clears the account and turns achievements off, also in PCSX2's
  `secrets.ini` and PPSSPP's `ppsspp_retroachievements.dat`.

Login and logout take `dry_run`, which defaults to `true`, and back up what they
change. EmuLibrary writes DuckStation's token encrypted, as DuckStation does.

### `catalog` and `catalog.summary`

Return the full catalogue or just counts. These are useful for diagnostics and
for checking that a packaged data directory loaded.

### `install`, `update` and `uninstall`

All three take `dry_run`, which defaults to **true**: nothing is changed unless
the caller passes `false`.

`install` takes `emulator`, and optionally `method` (an id from the catalogue's
`install_methods`), `scope` (`user` or `system`) and `allow_sudo`. Without a
method, the first one that can run on this host is used: one the catalogue marks
`preferred`, then in the order Flatpak, system package, winget, portable archive, Mac
app, AppImage. It returns a job:

```json
{"id": "job_1f2e3d4c5b6a", "emulator": "dolphin", "method": "flatpak",
 "state": "running", "phase": "installing", "progress": 40,
 "plan": {"applicable": true, "steps": [], "warnings": [], "notes": []},
 "messages": [{"at": "…", "level": "info", "code": "COMMAND", "message": "flatpak install …"}],
 "result": null, "error": null, "cancel_requested": false}
```

`state` is `planned` (a dry run), `queued`, `running`, `cancelling`,
`succeeded`, `failed` or `cancelled`. A plan that cannot run gives a `failed`
job whose `error.code` is the plan's `reason`, such as `FLATPAK_NOT_AVAILABLE`,
`NEEDS_SUDO` or `MANUAL_INSTALL_REQUIRED`. When the desktop asked for an administrator's
password and did not get it, the code is `ADMIN_DECLINED` (the question was closed) or
`ADMIN_REFUSED`. While an emulator has an unfinished
job, another one for it answers `JOB_ACTIVE`.

`update` also returns a job. It takes `kind` and what identifies the install:

| `kind` | Also needs |
| --- | --- |
| `flatpak` | `app_id` (user-scoped only; else `UPDATE_SYSTEM_MANAGED`) |
| `appimage` | `path`, `url`, `sha256`, and optionally `version` |
| `winget` | `package_id` |

`uninstall` takes an optional `kind` and answers when it is done. It removes a
user-scoped Flatpak, an AppImage in a user-managed folder or a Mac app in the
user's own `~/Applications`, keeps the emulator's own data, and refuses anything
a package manager owns. On Windows it removes what winget installed, which its
row marks with `"removable": true` and `"manager": "winget"`; Windows may ask for
permission. RetroArch and MAME have no such mark: RetroArch's own uninstaller
deletes cores, saves and states, and winget only unpacks MAME. A Cemu or ares set
up as portable keeps its saves in the folder winget would delete, so that answers
`UNINSTALL_WOULD_LOSE_DATA`, and an update of it `UPDATE_WOULD_LOSE_DATA`. It does not remove a portable archive's folder yet, unless
an AppImage is what it held: that answers `UNINSTALL_SYSTEM_MANAGED`, and the user
deletes the folder.

Downloads use the host's `curl`, or `wget`; without either the job fails with
`HTTP_CLIENT_MISSING`. Nothing is installed without a matching SHA-256.
`GITHUB_TOKEN` or `GH_TOKEN` is used for release lookups when set, and
`EMULIBRARY_GITHUB_API` replaces the API's address.

### `jobs`, `job` and `job.cancel`

`jobs` lists newest first and takes `emulator`, `state` and `limit` (50).
`job` and `job.cancel` take an `id`. Jobs are kept as files in
`<state_dir>/jobs` (the newest 100), so they outlive the handle. The Python
core keeps its own history in SQLite; neither reads the other's.

## Threading and lifetime

- One handle may be used from multiple threads; calls are serialized.
- `jobs`, `job` and `job.cancel` never wait for another call, and `install`,
  `update` and `uninstall` do not hold up the others while they ask Flatpak,
  winget or GitHub. Jobs run on up to two threads of the library.
- `emulibrary_destroy` cancels the running jobs and waits for them to stop.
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
