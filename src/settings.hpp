// Changing a few keys in an emulator's own settings file.
#ifndef EMULIBRARY_SETTINGS_HPP
#define EMULIBRARY_SETTINGS_HPP

#include "support.hpp"

#include <optional>

namespace emulib {

// `existing` with `settings` merged in; every other line stays as it is. A
// null value removes its key. `format` is ini (settings by section), cfg
// (RetroArch's flat file) or json. Throws CONFIG_FORMAT_UNSUPPORTED.
std::string merge_settings(const std::string &format, const std::string &existing, const json &settings);

// One value, or nothing when the key is absent. `section` is for ini files.
std::optional<std::string> read_setting(const std::string &format, const std::string &text,
                                        const std::string &section, const std::string &key);

// Those of `settings` whose key the file does not have yet.
json absent_settings(const std::string &format, const std::string &text, const json &settings);

// Copies `source` into a new folder under `root`, with a manifest beside it.
json back_up(const fs::path &source, const fs::path &root, const std::string &reason);

struct SettingsWrite {
    fs::path path;
    std::string text;      // the whole new content
    fs::path backups;
    std::string reason;
    bool dry_run = true;
    bool secret = false;   // readable by this user only
    bool remove_empty = false;
};

// Writes the file, if it changes, after backing it up. Returns path, changed,
// action and backup.
json write_settings(const SettingsWrite &write);

}  // namespace emulib

#endif
