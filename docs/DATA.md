# Catalogue data and provenance

`emulibrary/data/` is plain JSON and is deliberately reviewable:

| File | Contents |
| --- | --- |
| `catalog.json` | platforms and emulators, install methods, save/BIOS locations, config targets |
| `bios.json` | BIOS/system-file groups, filenames, regions, sizes, hashes, requirements |
| `devices.json` | Steam Deck / Raspberry Pi 4 and 5 / Linux desktop / Windows / macOS profiles |
| `os.json` | supported OS families, distros, versions |
| `configs.json` | named built-in configurations |
| `launch.json` | how each emulator is started, and RetroArch's cores per platform |

`data/` holds the same files for the native packages. Both copies must be identical, and a test
compares them. Run `python3 -m emulibrary catalog check` after edits.

## Emulator entry

```json
{
  "id": "duckstation",
  "name": "DuckStation",
  "kind": "standalone",
  "homepage": "https://www.duckstation.org/",
  "platforms": ["psx"],
  "binaries": ["duckstation-qt", "duckstation"],
  "launcher_ids": ["duckstation"],
  "install_methods": [
    {
      "id": "flatpak", "type": "flatpak", "app_id": "org.duckstation.DuckStation",
      "remote": "flathub", "scope": "user", "os": {"families": ["linux"]},
      "confidence": "documented", "source": "https://flathub.org/apps/org.duckstation.DuckStation"
    }
  ],
  "locations": [
    {
      "id": "duckstation-memcards-flatpak", "kind": "memory_card",
      "format": "psx-memcard", "scope": "card", "mode": "file",
      "path": "{flatpak_config}/duckstation", "globs": ["memcards/*.mcd", "memcards/*.mcr"],
      "depth": 2, "variants": ["flatpak:org.duckstation.DuckStation"],
      "rom_key": "basename", "confidence": "documented"
    }
  ],
  "bios_dirs": [{"path": "{flatpak_config}/duckstation/bios", "variants": ["flatpak:org.duckstation.DuckStation"]}],
  "config_targets": [{"id": "duckstation-settings", "name": "settings.ini", "format": "ini",
    "strategy": "merge", "paths": {"linux-flatpak": "...", "linux-native": "...", "windows": "..."}}],
  "capabilities": {"bios": true, "saves": true, "save_import": true, "configs": true, "install": true},
  "sources": [{"url": "...", "checked": "2026-11-30"}]
}
```

### Location fields

- `kind`: `save`, `memory_card`, `state`, `bios`, `keys`, `firmware`, `storage`.
- `mode`: `file`, `dir`, or `rom_adjacent`. `rom_adjacent` has an empty path and scans
  `rom_dirs`.
- `path`: template. Only known variables are legal; unresolved values are reported.
- `globs`: relative to `path`; simple prefixes become import directories
  (`memcards/*.mcd` → `memcards/`).
- `depth`: bounded walk depth.
- `variants`: `native`, `emudeck`, or `flatpak:<app_id>`.
- `rom_key`: `basename` (strip save extension), `dirname` (title dirs), `none`.
- `game_id_regex`: optional capture group for title-ID paths.
- `game_ids`: optional path to a binary index that maps a directory id to a title id. Ryujinx's
  `imkvdb.arc` uses `IMEN` records (title id at +0x0C, save id at +0x4C); the scanner names each
  matched save with the title id it finds there.
- `confidence`: `documented`, `community`, or `inferred`.

### Windows path variables and `binaries_windows`

Both cores resolve these from the environment; a variable whose source is unset
stays unresolved and its row is skipped:

| Variable | Source |
| --- | --- |
| `{win_userprofile}` | `USERPROFILE` |
| `{win_appdata}` | `APPDATA` |
| `{win_localappdata}` | `LOCALAPPDATA` (the native core falls back to `<home>/AppData/Local` on a Windows host) |
| `{win_documents}` | `USERPROFILE\Documents` |
| `{program_files}` | `ProgramFiles` |
| `{program_files_x86}` | `ProgramFiles(x86)` |
| `{program_data}` | `ProgramData` |

An emulator's `binaries_windows` lists the full paths its Windows installer (or
a documented hand install) leaves the executable at, as templates. Installers do
not add themselves to `PATH`, so on a Windows host detection checks these paths
as well as `PATH`, and reports a hit with `"evidence": "installer path"`.
`binaries_linux` and `binaries_macos` do the same there, for a release archive that is
unpacked into a folder and is neither an AppImage nor an app bundle (Visual Pinball on
Linux, Supermodel and shadPS4 on a Mac).

### macOS path variables

`{config_home}` and `{data_home}` stay XDG on a Mac (`~/.config`, `~/.local/share`):
mGBA and PPSSPP really do keep their files there. Emulators that use `~/Library` or
`~/Documents` get macOS rows of their own, written with these variables, which both cores
resolve only on a macOS host (so the rows are inert elsewhere):

| Variable | Path |
| --- | --- |
| `{mac_library}` | `~/Library` |
| `{mac_appsupport}` | `~/Library/Application Support` |
| `{mac_documents}` | `~/Documents` |

An emulator's `apps_macos` lists the names of the app bundles its macOS release
ships (`Dolphin.app`; a `*` glob covers versioned names such as PCSX2's
`PCSX2-v2.9.239.app`). On a macOS host both cores look for them in
`~/Applications` and `/Applications`, which `EMULIBRARY_MAC_APP_DIRS` (a path
list) replaces in tests. The install's `path` is the executable the bundle runs,
`Contents/MacOS/<CFBundleExecutable>` from its `Info.plist` (Dolphin's is
`DolphinQt`), falling back to `Contents/MacOS/<bundle name>`; the bundle itself
is reported as `bundle`, with `"evidence": "app bundle"`. The native core reads
XML plists only, and uses the fallback for a binary one.

Those Linux folders resolve on a Mac too, so an emulator that has any `{mac_...}` row in a list
has its `{config_home}`, `{data_home}`, `{home}/.` and Flatpak rows in that list skipped there: a
BIOS copied to `~/.config/PCSX2/bios` on a Mac is one PCSX2 never reads.

An app in the user's own `~/Applications` is reported with `"removable": true`, and `uninstall`
removes it. One in `/Applications` is left to its owner. Programs that Homebrew links into
`/opt/homebrew/bin` or `/usr/local/bin` are found although an app opened from the Finder does not
have them on `PATH`.

#### Installing with winget

`"type": "winget"` names a package under `packages.windows`. `installer_type` picks one of the
installers a package offers, `location` is a folder for a package that only unpacks,
`"uninstall": false` keeps `uninstall` away from a package that deletes saves, and `portable_data`
lists what beside the program means that its saves are in the folder winget deletes.
`tests/winget_real.py` installs, finds and removes every one of them in CI.

#### Installing a portable archive

`"type": "portable_zip"` unpacks a release into its `dest`, a folder under the user's own data folder
(`{win_localappdata}/emulibrary/portable/<emulator>` on Windows). It names the file as an AppImage
does, below. Windows emulators that winget lacks come this way, and so do shadPS4 and Visual Pinball
on Linux and Supermodel and shadPS4 on a Mac. `uninstall` removes one only when the archive held an
AppImage (shadPS4 on Linux).

#### Installing an AppImage

`"type": "appimage"` puts one file in `{data_home}/emulibrary/appimages/<emulator>`. It names the
file by a pinned `url` and `sha256`, or by `repo` and `asset` for the newest GitHub release with a
published SHA-256. `"preferred": true` on any method puts it before the others: RPCS3's Flatpak asks
"Do you wish to use this build anyway?" before every game, so its own AppImage comes first.

A project that publishes only test builds has no "latest" release on GitHub. `"prerelease": true`
beside `repo` and `asset` takes the newest release of any kind that has a matching asset (Visual
Pinball 10.9, which also deletes its older builds, so a pinned `url` would soon stop working).

`"needs": ["libOpenGL.so.0"]` names the system libraries the AppImage expects and does not carry. A
new Ubuntu has neither that one nor `libfuse.so.2`, and the emulator would install and then never
start. The native library installs the distribution's package for it first; the package names are in
`library_package()` in `src/installs.cpp`. Start an AppImage on a new system before adding it here.

#### Installing on a Mac

`"type": "mac_app"` copies one app from its project's own release into `~/Applications`, which
needs no administrator. It names the file as `portable_zip` does: `repo` and `asset` for a GitHub
release with a published SHA-256, or a pinned `url` and `sha256`. Disk images are mounted hidden,
read and detached; zips are unpacked with `ditto`, other archives with `bsdtar`. The app is the one
that matches `apps_macos`. `os.arch` (`x86_64`, `arm64`) limits a method to one kind of Mac, for
projects that publish a build for each. Only the native library runs this method.

MAME has no Mac build of its own and comes from Homebrew (`"type": "system"`, `"manager": "brew"`).
RetroArch cores come from the buildbot's `nightly/apple/osx/<arch>/latest`.

The macOS rows were checked by installing each emulator's official macOS release on
macOS 26.7.4 and launching it once (RetroArch 1.22.2, Dolphin 2609b, PCSX2 2.9.239,
DuckStation, melonDS 1.1, Azahar, RPCS3, mGBA 0.10.5, Cemu 2.6, Flycast 2.7, xemu 0.8.141,
ares, DeSmuME 0.9.13, Snes9x 1.63). Note that RetroArch's `retroarch.cfg` is in
`Application Support/RetroArch/config/`, and that DeSmuME nests its folders by version.

A config target's `macos` path is the one used on a Mac; a target without one has no macOS
path. Every macOS row was read from the emulator's own source (for example RetroArch keeps
saves, states and `system/` under `~/Documents/RetroArch`, but its config and cores under
`~/Library/Application Support/RetroArch`).

### Android

Android is its own family (`android/android/<release>`), and its rows are split by API level,
because the folders an emulator can use, and whether another app may read them, changed from
release to release. `os.json` lists each release's API levels and the changes that matter
here, with links: scoped storage (10), private `Android/data` and package visibility (11),
media permissions (13), explicit intents (14), 16 KB pages (15), intent matching (16) and read-only native libraries (17).

An emulator's `android_packages` lists its package ids, first preferred (RetroArch's Play
build, then its own `aarch64` and `ra32` builds). Its `android` install method is `manual`
with the store or release page as `source`. Detection matches the packages against
`EMULIBRARY_ANDROID_PACKAGES`, a comma list the front-end app passes (an app targeting 11+
sees only the packages its manifest `<queries>` names), or `cmd package list packages`.

Android rows use `{android_storage}` (`$EXTERNAL_STORAGE`, else `/storage/emulated/0`),
resolved only on Android, a variant per package (`android:com.retroarch`), and:

| Field | Meaning |
| --- | --- |
| `android_access` | `shared`: shared storage, readable with legacy storage (10 and earlier) or All files access (11+). `app_data`: the emulator's own `Android/data` folder. |
| `android_api` | `{"min": 30}` / `{"max": 29}`: the API levels at which the emulator uses this folder. |

Both cores skip a row outside its API range. On API 30+ an `app_data` row is reported as
`ANDROID_APP_PRIVATE` (Python) and counted in `location_summary.android_private` (native)
rather than scanned, since Android 11 keeps it private even from All files access and SAF;
`EMULIBRARY_ANDROID_FULL_ACCESS=1` (root, adb shell) scans it anyway.

| Emulator | Shared storage | App data |
| --- | --- | --- |
| RetroArch | `RetroArch/{saves,states,system}`; `Android/media/<package>/RetroArch/...` from 11 without All files access | config in `Android/data/<package>/files` |
| Dolphin | `dolphin-emu` (10 and earlier, kept only with legacy storage) | `Android/data/org.dolphinemu.dolphinemu/files` |
| PPSSPP | `PSP/` at the storage root (10 and earlier); a fresh 11+ install builds `<picked folder>/PSP` | `Android/data/org.ppsspp.ppsspp/files/PSP` ("Skip" on first run) |
| DuckStation | | `Android/data/com.github.stenzek.duckstation/files` (`memcards/`, `savestates/`, `bios/`) |
| Flycast | | `Android/data/com.flycast.emulator/files/data` |
| Eden | | `Android/data/dev.eden.eden_emulator/files/nand`, `keys` |

melonDS (`me.magnum.melonds`) and Azahar keep their folders where the user
points them with the Storage Access Framework, so they have packages and launch rows but no
fixed folders. A front-end that knows such a folder (PPSSPP's `<folder>/PSP/SAVEDATA`, say)
passes it to the save scan in `extra_dirs`.

These rows were checked on a Pixel 8a running Android 17 (API 37) by installing each emulator
and starting it once: RetroArch 1.22 (Play build) wrote `Android/media/com.retroarch/RetroArch/
{saves,states,system}` into its `retroarch.cfg` in `Android/data/com.retroarch/files`;
Dolphin, DuckStation, Flycast and Eden 0.2.1 created their `Android/data/<package>/files` folders; PPSSPP
2.0.1 offered a picked folder (it built `<folder>/PSP/{SAVEDATA,PPSSPP_STATE,SYSTEM}`) or
"Skip" to app-private data; melonDS 2.0.1 and Azahar 2127.1.1 created no folders until given
one (Azahar then put `config/` and `log/` there). The folders were read from each emulator's source (RetroArch `platform_unix.c`, Dolphin
`DirectoryInitialization.kt`, Flycast `getExternalFilesDir`).

**Which emulator.** On Android a platform lists only emulators with an `android` launch row, and
one with nothing but an `android` row is not listed elsewhere. A platform's `android_emulator`
overrides `default_emulator` there: PS1, NAOMI and Atomiswave use RetroArch, whose BIOS folder
other apps can write, where DuckStation's and Flycast's are closed. An installed emulator that can
start the game now goes before RetroArch without its core. `android_by_choice` names emulators
used there only when a person picks them: Flycast plays none of the Arcade platform's MAME sets. A test starts every platform on a
simulated phone; only PS5, Taito Type X and Solarus have no Android emulator.

**RetroArch's two builds.** The Play Store build (`com.retroarch`) offers 50 cores as add-on
modules, listed in `core.package_cores` (read from the 1.22.2 APK's module names). The builds on
retroarch.com (`com.retroarch.aarch64`, `com.retroarch.ra32`) take any core and install beside it.
Each install method names its `android_packages`; for a platform the store build has no core for,
only the website's is offered (its row says `other_build` when just the store build is installed),
and a plan with just the store build is refused with `CORE_NOT_IN_BUILD`. A front end tells what the store build has with `android.cores`, or
`EMULIBRARY_ANDROID_CORES="com.retroarch=fceumm,snes9x"`; `com.retroarch=*` says it is another
build of that package (F-Droid's) that takes any core.

**`android_setup`** lists what a person does once inside the emulator, because no other app can:
choosing a folder, importing a BIOS or firmware. `{bios_folder}` and `{rom_folder}` are filled in;
an object `{"platforms": [...], "text": "..."}` is a step for those platforms only. For a RetroArch
build that hides its cores, the library adds a step naming the core to download. `bios.repair`
copies only into folders of an installed Android build and answers `manual: true` when there is none.

An Android launch row may also have `platforms` (MAME4droid: the machine in `data`, the media switch
by file extension, and its arguments, used in `platforms_extras`), `title_id` (a pattern read from
the file name, for emulators that start installed titles), `extras_array` and
`open_app_without_title`.

**Processors.** `android_abis` on an emulator lists the processors its APK has real code for, read
from the APK's `lib/` folders (Cemu's `armeabi-v7a` folder holds two helper libraries and no
emulator, so it lists only `arm64-v8a`). An install method may list its own. An emulator with no
code for this device is left out of a platform's emulators and says `"runs_here": false` and
`unsupported_cpu` in the full list. Nothing listed rules nothing out.

**APKs.** `apk` on an install method lists downloads a front end can install itself through Android's
package installer: a pinned `url` with `sha256`, or a GitHub `repo` whose newest release has one
file matching the regular expression `asset` (GitHub publishes its SHA-256 as `digest`). The library
answers with the one for this processor, as an object, or null.

**Google TV.** A TV or TV box is found by `ro.build.characteristics`, and its maker's name for it
(`ro.product.device`) picks its row in `devices.json`; `google-tv` is every other one, including TVs
with Google TV built in. The device names are from Google Play's
[list of supported devices](https://storage.googleapis.com/play_public/supported_devices.csv).
Two things differ from a phone:

- Most run a 32-bit Android, even on a 64-bit processor. No GameCube, Wii, 3DS, PS2 or Switch
  emulator has a 32-bit build, so those platforms have none there and a launch plan says why.
- There is no web browser, and Google Play lists only apps made for a TV. A Play method with
  `"android_tv": false` is left out, and one that only has a web page says `"needs_browser": true`.

`android.cores` also takes `installed`, the emulator packages here now, so one installed while the app
runs counts at once.

An app passes what Android tells it, since it may not read every property and an emulated TV has no
`tv` in its characteristics:
`EMULIBRARY_ANDROID_TV` (`1` or `0`), `EMULIBRARY_ANDROID_ABIS` (`Build.SUPPORTED_ABIS`, commas),
`EMULIBRARY_ANDROID_MAKER`, `_MODEL` and `_DEVICE`.

An Android launch row in `launch.json` (`android`) is an intent, not an argv: `activity`
(relative to the package), `action`, `categories`, `data`, `extras`, `extras_bool`, `flags`
and `rom` (`path` or `uri`). A plan returns `intent` for `startActivity` and the same intent
as an `am start` command. Emulators that open games through SAF (all but RetroArch) need a
`rom_uri` (`content://...`) or the plan is refused with `ROM_URI_REQUIRED`; RetroArch takes a
path plus `LIBRETRO=/data/data/<package>/cores/<core>_libretro_android.so`, which no other app
can verify, so the plan says `"verified": false`. An emulator without an `android` row has no
Android launch; the desktop argv is never used there. The activity names follow ES-DE's
Android rules.

## BIOS entry

```json
{
  "id": "saturn-bios", "platform": "saturn", "label": "Sega Saturn BIOS",
  "mode": "any_of", "kind": "bios", "required": true,
  "required_for": ["ares"], "recommended_for": ["retroarch"],
  "files": [
    {"name": "sega_101.bin", "region": "JP", "size_bytes": 524288,
     "md5": ["85ec9ca47d8f6807718151cbcca8b964"], "expected_subdirs": ["saturn"]}
  ],
  "sources": [{"url": "https://docs.libretro.com/library/beetle_saturn/", "checked": "2026-11-30"}]
}
```

Rules:

- `mode: any_of` is satisfied by one file; `all_of` requires all `required: true` files.
- `required_for` controls the group level for an emulator; `recommended_for` produces warnings.
- `allow_unknown` + `filename_patterns` handles systems without a complete hash list (PS2).
- `expected_subdirs` drives the `misplaced` flag (Dreamcast `dc/` or `dreamcast/`).
- Hashes are only included when a source displayed them. Never invent an MD5/SHA-1.
- `match: "dir"` is used for installed firmware (`dev_flash`).
- `match: "set"` is firmware that is many files (the Switch's): `min_files` names matching `pattern` in one
  folder. The emulator's `firmware_dirs` say where `bios.repair` installs it: `home` is the folder that shows
  which build is in use, and `layout` is `folder` (`<id>.nca/00`, Ryujinx) or `flat` (Eden).

### Known hash sources

The current PS1, Saturn, Dreamcast, NDS, GB/GBC/GBA, Genesis/Sega CD hashes come from the
Libretro docs tables:

- <https://docs.libretro.com/library/beetle_psx/>
- <https://docs.libretro.com/library/pcsx_rearmed/>
- <https://docs.libretro.com/library/beetle_saturn/>
- <https://docs.libretro.com/library/flycast/>
- <https://docs.libretro.com/library/melonds_ds/>
- <https://docs.libretro.com/library/mgba/>
- <https://docs.libretro.com/library/gambatte/>
- <https://docs.libretro.com/library/genesis_plus_gx/>
- <https://docs.libretro.com/library/opera/>
- <https://docs.libretro.com/library/puae/>
- <https://docs.libretro.com/library/atari800/>
- <https://docs.libretro.com/library/hatari/>
- <https://docs.libretro.com/library/handy/>
- <https://docs.libretro.com/library/freeintv/>
- <https://docs.libretro.com/library/o2em/>
- <https://docs.libretro.com/library/beetle_pce_fast/>
- <https://docs.libretro.com/library/beetle_pc_fx/>
- <https://docs.libretro.com/library/neocd_libretro/>
- <https://docs.libretro.com/library/fmsx/>
- <https://github.com/libretro/FreeChaF>
- <https://docs.libretro.com/library/px68k/>
- <https://docs.libretro.com/library/quasi88/>
- <https://docs.libretro.com/library/geartowns/>

Every BIOS group names its own page in `sources`; a file without a published hash is
reported `present_unverified`, never `valid`.

PS2 filenames are sourced from PCSX2's setup docs but deliberately lack a hash database; the
report says `present_unverified`. Xbox sizes/aliases come from xemu documentation and the
EmuDeck BIOS reference.

## OS catalogue

`os.json` is a support matrix, not a hard allowlist. Detected versions outside it still parse;
config submissions warn rather than reject. `distros[].versions` drives `known_os` and config
matching. Add new versions as they ship.

## Config entries

The native library reads the built-ins from this file; the Python core copies them into SQLite.
`slug` must be globally unique and is the public name. `os` uses
the same `families/distros/versions` shape. `settings.files[].target` must reference the
emulator's `config_targets`. See `docs/DESIGN.md` for validation and merge rules.

Configurations people add to the Python core stay in its SQLite file, not in `configs.json`.

## Launch contracts

`launch.json` holds one entry per emulator under `emulators`, keyed by emulator
id. `linux.args` is the argv tail after the emulator binary, with
`{rom_path}`, `{source_rom}`, `{core_path}`, `{app_id}`, `{binary}`, `{binary_dir}`
(the program's folder; empty for a Flatpak), `{home}`,
`{data_home}`, `{rom_dir}` (the game's folder), `{rom_name}` (its file name without
the ending) and `{bios_folder}` (this platform's) substituted. An **explicit empty list** means the emulator
takes no game argument; omitting `args` means `["{rom_path}"]`.

`args_flatpak` replaces `args` for a Flatpak whose sandbox changes them: Supermodel's Flatpak
has its list of games in `/app/bin/Config`, where the program does not look by itself.
`platforms` gives one platform its own `args`, `select`, `select_extensions` or `notes`:
EKA2L1 mounts an N-Gage card and starts it, but installs a Symbian package.

`select` narrows what is handed over: `iso` picks an XISO out of a folder,
`game_file` picks the largest file with a `select_extensions` suffix, and
`eboot` picks a game folder's `eboot.bin` (or a `.zar`/`.elf`) and refuses a
`.pkg` with a message saying so.

`cwd` sets the working directory, and is the difference between a portable
emulator that works and one that writes into the game share: shadPS5 keeps
`user/` beside its working directory, so its plan names `{data_home}/shadps5`
rather than the folder the game lives in. The client creates the directory
before spawning. Supermodel reads `Config/Games.xml` from its working directory,
so its plan names `{binary_dir}`. A `cwd` that comes out empty is ignored.

## Adding data safely

1. Add the emulator/platform/location with `confidence` and `sources`.
2. Use `{variables}` rather than absolute home paths.
3. Prefer `community` over `documented` when a path came from a forum/observation.
4. Add BIOS hashes only with a source; otherwise omit the hash and let the scanner say
   `present_unverified`.
5. Copy the changed files to `data/`, then run `make test` and
   `python3 -m emulibrary catalog check`.
6. Exercise the location with a fake home fixture; do not point tests at a real library.
7. Add a new emulator to the table in the README. A test compares the names and the counts.

## `retroachievements`

An optional block on an emulator. It names the config target and the keys in it
that hold the account:

```json
"retroachievements": {
  "target": "retroarch-cfg",
  "fields": {"username": "cheevos_username", "token": "cheevos_token",
             "enabled": "cheevos_enable", "hardcore": "cheevos_hardcore_mode_enable"},
  "enabled": "true",
  "disabled": "false",
  "source": "https://docs.libretro.com/guides/retroachievements/"
}
```

`section` names the INI section for emulators that use one. `enabled` and
`disabled` are the values written for those keys, in the target format's own
spelling (`"true"` for RetroArch's quoted cfg and PCSX2's lowercase ini, `true`
for Dolphin's and PPSSPP's `True`).

The account is the Connect API **login token** returned by
`dorequest.php?r=login2`, not the Web API key. Some emulators keep that token in
a secret file beside the target instead of (or as well as) the ini:

```json
"token_store": {"file": "secrets.ini", "section": "Achievements", "key": "Token"}
```

```json
"token_store": {"file": "ppsspp_retroachievements.dat"}
```

`file` is relative to the target config's directory. With `section` and `key`
the store is merged as INI; without them it is a raw token file (no trailing
newline) and an empty token deletes it. The writer backs the store up and keeps
it mode 0600.

`cores` is for a frontend whose support depends on the emulation core rather than
the frontend: it maps a platform to the core names that report achievements for
it. A platform absent from the map is unsupported, and so is a core the list does
not name - the catalogue says so instead of guessing. List every platform the
RetroAchievements emulator-support page covers, cross-checked against its
unsupported-cores page, and order each list with the core this catalogue launches
first: a platform that is supported must not launch a core that cannot report.

```json
"cores": {"dreamcast": ["flycast"], "snes": ["snes9x", "mesen-s"],
          "arcade": ["fbneo", "flycast"]}
```

`token_cipher` names a transform applied to the token before it is written, for
emulators that do not store it as text. `duckstation` derives its key from the
machine identifier and the username and encrypts with AES-128-CBC; a host whose
identifier cannot be read reports the emulator as not writable instead of writing
a token the emulator would reject.

An emulator RetroAchievements does not support carries the negative answer rather
than nothing, so a client can say why:

```json
"retroachievements": {"supported": false, "reason": "MAME has no RetroAchievements support.",
                      "source": "https://docs.retroachievements.org/general/emulator-support-and-issues.html"}
```

Only add a block after checking the emulator's real keys: a wrong key is a login
the emulator ignores, which is worse than saying the emulator is unsupported.
