# EmuLibrary

<p align="center">
  <a href="https://github.com/jkoehler11/emulibrary/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/jkoehler11/emulibrary?style=flat-square&amp;color=55f2a4"></a>
  <a href="https://github.com/jkoehler11/emulibrary/actions/workflows/native.yml"><img alt="Native build" src="https://img.shields.io/github/actions/workflow/status/jkoehler11/emulibrary/native.yml?branch=main&amp;label=native&amp;style=flat-square"></a>
  <img alt="Linux, macOS, Windows and Android" src="https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows%20%7C%20Android-39e6ff?style=flat-square">
  <img alt="C++17 core with a stable C ABI" src="https://img.shields.io/badge/core-C%2B%2B17%20%2B%20C%20ABI-00599C?logo=cplusplus&amp;logoColor=white&amp;style=flat-square">
  <a href="LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-lightgrey?style=flat-square"></a>
  <a href="https://chat.koehlerkilleen.org/signup_user_complete/?id=1yx14gk13t8ktjocjauyfrfbqa"><img alt="Join the Mattermost team" src="https://img.shields.io/badge/Mattermost-Join%20the%20team-0058CC?logo=mattermost&amp;logoColor=white&amp;style=flat-square"></a>
</p>

EmuLibrary is a cross-platform emulator, BIOS, save, configuration, layout and
launch manager for Linux, macOS, Windows and Android (8 and later). The core is a C++17 shared library
with a small, stable C ABI and JSON messages; C, C++, C#, Python, Rust and other
front-ends can embed it without running a web service.

The project started as a Python/FastAPI service. The HTTP service has been
retired: the native library is the runtime, and the catalogue is plain JSON data
that ships beside the binary. A small Python compatibility layer remains for
callers that already use the Python API, but it is not a server.

## What the library owns

- **Catalogue** - platforms, emulators, install methods, save locations, BIOS
  groups, config targets and device profiles (`data/*.json`).
- **Detection** - host OS, distro, device, EmuDeck tree, Flatpak apps and native
  emulator installs.
- **Layout** - `auto`, `emudeck`, `romm`, `portable` and `custom` directory
  presets, persisted atomically in `~/.config/emulibrary/config.json`.
- **Launch planning** - dependency-free argv/env/cwd plans. The caller spawns the
  process; EmuLibrary never launches a game itself.
- **BIOS inventory** - scans the configured BIOS roots and reports required,
  present and missing files. It never downloads or bundles firmware or keys.
- **Save inventory** - bounded scans of the catalogue's save and memory-card
  locations, with stable artifact IDs.
- **Config catalogue** - per-OS configuration documents and render targets.

## Build

Requirements: CMake 3.20+, a C++17 compiler, and no third-party runtime
dependencies. JSON is vendored as a single header.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --parallel
ctest --test-dir build --output-on-failure
```

On macOS, add `"-DCMAKE_OSX_ARCHITECTURES=arm64;x86_64"` to the first command for the
universal library CI ships. The library targets macOS 11 or later whichever Mac builds it
(`CMAKE_OSX_DEPLOYMENT_TARGET`).

Outputs:

| Host | Library | Package artifact |
| --- | --- | --- |
| Linux | `build/libemulibrary.so` | `EmuLibrary-linux-x86_64` |
| macOS | `build/libemulibrary.dylib` (universal: arm64 + x86_64, macOS 11+) | `EmuLibrary-macos-universal` (also published as `EmuLibrary-macos-x86_64`) |
| Windows | `build/Release/emulibrary.dll` + `.lib` | `EmuLibrary-windows-x64` |
| Android | `jniLibs/<abi>/libemulibrary.so` (arm64-v8a, x86_64; API 26+, 16 KB aligned) | `EmuLibrary-android` |

The Android build uses the NDK toolchain (`-DCMAKE_TOOLCHAIN_FILE=$NDK/build/cmake/android.toolchain.cmake
-DANDROID_ABI=arm64-v8a -DANDROID_PLATFORM=android-26`); `.github/workflows/android.yml` builds
both ABIs and runs the native tests on Android 8, 10, 11, 13, 15, 16 and 17 emulators.

The GitHub Actions workflow `.github/workflows/native.yml` builds and tests all
three platforms and uploads one package per platform. Each package contains the
shared library, `include/emulibrary/emulibrary.h`, the Python ctypes binding and
the JSON data directory.

Install locally with `cmake --install build --prefix /usr/local`; the data goes
to `<prefix>/share/emulibrary/data`.

## C API

```c
#include <emulibrary/emulibrary.h>

EmuLibraryHandle *lib = emulibrary_create("{\"home\":\"/home/me\"}");
char *raw = emulibrary_call(lib, "status", "{}");
/* raw is {"ok":true,"data":{...}} */
emulibrary_free_string(raw);
emulibrary_destroy(lib);
```

Every call returns a heap-allocated JSON string and is freed with
`emulibrary_free_string`. Errors are JSON objects with `ok:false` and an
`error.code`/`error.message` pair. `emulibrary_last_error()` is retained for
diagnostics. The ABI version is reported by `emulibrary_abi_version()`.

Configuration passed to `emulibrary_create` is optional and may contain:

| Key | Meaning |
| --- | --- |
| `home` | User home override (tests and portable installs). |
| `data_dir` | Directory containing `catalog.json`, `bios.json`, `launch.json`, etc. |
| `config_file` | Layout/config JSON path. Defaults to `~/.config/emulibrary/config.json`. |
| `state_dir` | Writable state directory. Defaults to `~/.local/state/emulibrary`. |
| `emulation_root` | Override EmuDeck-compatible root detection. |
| `create_layout` | Create layout directories on startup. |

## Methods

| Method | Payload | Returns |
| --- | --- | --- |
| `status` | `{}` | OS, device, catalogue counts, EmuDeck detection, layout, warnings. |
| `catalog` | `{}` | Full catalogue JSON. |
| `catalog.summary` | `{}` | Counts only. |
| `layout` | `{}` | Active layout and platform folders. |
| `layout.set` | `{"preset":"emudeck","root":"/games","create":true}` | Validated and persisted layout. |
| `emulators` | `{"platform":"snes"}` (optional) | Detected emulators and installs. |
| `platform_mapping` | `{"platform":"snes","emulator":"snes9x"}` (emulator optional) | ROM folder, launcher, BIOS state and detected emulators. |
| `launch_plan` | `{"platform":"snes","rom_path":"/games/foo.sfc"}` | `command`, `argv`, `env`, `cwd`, core and BIOS state. |
| `bios` | `{"platform":"psx","emulator":"retroarch"}` | BIOS groups, files and readiness, checked by name, size and MD5. |
| `bios.repair` | `{"platform":"psx","emulator":"retroarch","dry_run":false}` | Copies BIOS files found elsewhere into the folder the emulator reads. |
| `cores` | `{"platform":"snes"}` | Installed libretro cores and the ones the platform prefers. |
| `core.install`, `core.uninstall` | `{"platform":"snes","core":"snes9x","dry_run":false}` | Downloads or removes one libretro core. |
| `saves` | `{"platform":"snes"}` | Save and memory-card inventory. |
| `configs` | `{"emulator":"retroarch"}` | Built-in configuration documents. |
| `config` | `{"slug":"retroarch-crt"}` | One configuration document. |
| `install` | `{"emulator":"dolphin","dry_run":false}` | An install job. `dry_run` defaults to `true`: the plan only. |
| `update` | `{"emulator":"dolphin","kind":"flatpak","app_id":"…","dry_run":false}` | An update job for one existing install. |
| `uninstall` | `{"emulator":"dolphin","dry_run":false}` | Removes a user-scoped Flatpak or AppImage. |
| `jobs`, `job`, `job.cancel` | `{}`, `{"id":"job_…"}` | Job history, one job, and stopping one. |

`launch_plan` also accepts `emulator` and `core` overrides. It returns
`available:false` with a stable `reason` (`EMULATOR_NOT_INSTALLED`,
`CORE_REQUIRED`, `ROM_SELECTION_FAILED`, `LAUNCH_NOT_SUPPORTED`, ...) when the
caller must install or select something first. On a foreign-OS target the
library returns `OS_MISMATCH`/`OS_NOT_SUPPORTED_YET` rather than touching the
local filesystem.

The RetroAchievements account calls are not native methods yet: they live in the
Python layer and the `emulibrary cheevos` CLI (see
[RetroAchievements](#retroachievements)). The native library answers them with
`METHOD_NOT_FOUND`.

| Python/CLI only | Payload | Returns |
| --- | --- | --- |
| `cheevos.status` | `{}` | Installed emulators that keep a RetroAchievements account, the account each holds, the ones with no support, and the platforms/cores each can report. |
| `cheevos.login` | `{"emulator":"retroarch","username":"me","token":"…"}` | Merge the account into that emulator's own settings; `--all` writes every installed emulator that supports it. |
| `cheevos.logout` | `{"emulator":"retroarch"}` | Clear the account keys and disable achievements in that emulator. |

## RetroAchievements

An account is not one setting: RetroArch keeps `cheevos_*` in `retroarch.cfg`,
Dolphin keeps `Username`/`ApiToken` under `[Achievements]` in
`RetroAchievements.ini`, PCSX2 keeps `Username`/`Token` in `PCSX2.ini` (and the
token in `secrets.ini` on current builds), PPSSPP keeps the username in
`ppsspp.ini` and the token in `ppsspp_retroachievements.dat`, Flycast keeps
`UserName`/`Token` under `[achievements]` in `emu.cfg`, and DuckStation keeps
`Username`/`Token` under `[Cheevos]` in `settings.ini`. The catalogue describes
each emulator's files (`config_targets` and an optional `token_store`) and a
`retroachievements` block names the keys, so `cheevos login` merges the account
through the same backup-and-write path a named config uses and changes nothing
else. DuckStation encrypts its token with a key salted by the machine identifier;
`token_cipher` in the catalogue says so and the writer derives the same key.

RetroArch is one frontend with a core per platform, and only some cores report
achievements. Its block carries the supported-core list per platform, and
`cheevos support --emulator retroarch --platform snes --core bsnes` answers with
the reason and the cores that would work. `cheevos status` rows carry the same
`platforms` map, plus `writable`/`write_reason` for a host that cannot write one.
Emulators RetroAchievements does not support at all (MAME, standalone Snes9x and
mGBA, the 3DS/Switch/PS3/Wii U emulators) carry a `supported: false` block with
the reason, so a client can say why instead of guessing.

```bash
emulibrary cheevos status
emulibrary cheevos login --emulator retroarch --username me --password
emulibrary cheevos login --all --username me --password
emulibrary cheevos login --all --username me --token <login-token>
emulibrary cheevos logout --emulator dolphin
```

The credential the emulators keep is the **Connect API login token**, not the
Web API key. `--password` is sent to `dorequest.php?r=login2` once; the token
that call returns is what gets written, and the password is never stored.
`--token` skips the exchange and writes an existing login token (checked with
the same endpoint unless `--no-verify` is passed). A wrong password is a 401,
not six broken configs.

Only emulators whose keys are verified are listed: RetroArch, Dolphin, PCSX2,
DuckStation, PPSSPP and Flycast today. An installed emulator with no block is reported as unsupported
instead of being guessed at.

## Python binding

```python
from emulibrary_native import NativeLibrary

with NativeLibrary("/usr/local/lib/libemulibrary.so", {"home": "/home/me"}) as lib:
    print(lib.version)
    print(lib.call("platform_mapping", {"platform": "snes"}))
    plan = lib.call("launch_plan", {"platform": "snes", "rom_path": "/games/foo.sfc"})
    print(plan["argv"])
```

The binding is `bindings/python/emulibrary_native.py`; it has no dependencies
outside the standard library. Set `EMULIBRARY_NATIVE_LIB` and
`EMULIBRARY_DATA_DIR` when the files are not beside the binding.

## Data files

- `data/catalog.json` - platforms, emulators, install methods.
- `data/bios.json` - BIOS groups and file expectations.
- `data/launch.json` - per-emulator argv/core/select contracts.
- `data/configs.json` - built-in config documents.
- `data/devices.json`, `data/os.json` - device and OS profiles.

The library never embeds a catalogue in the binary. A package can update the
JSON data independently, and callers can point `data_dir` at a custom set.

## Repository layout

```
include/emulibrary/     Public C ABI header
src/                    C++17 implementation
bindings/python/        ctypes binding
data/                   Runtime catalogue
tests/                  C++ tests plus the Python compatibility test suite
emulibrary/             Python compatibility core (no HTTP server)
docs/                   API and design notes
tools/                  One-off catalogue patch scripts
```

## Safety

- Read-only by default for detection, BIOS, saves and config inspection.
- BIOS, firmware, keys and copyrighted ROMs are never downloaded or bundled.
- Every mutation is explicit; `layout.set` validates absolute paths and refuses
  the filesystem root.
- The native library is side-effect-free for launch: it returns a plan and lets
  the front-end decide whether and how to spawn it.

## Community

Questions, bug reports, catalogue corrections and named-config contributions happen in the
**EmuLibrary** team on Mattermost — [join the team](https://chat.koehlerkilleen.org/signup_user_complete/?id=1yx14gk13t8ktjocjauyfrfbqa).

## License

MIT. See [LICENSE](LICENSE). EmuLibrary is an independent project; emulator names
and BIOS files belong to their respective owners.
