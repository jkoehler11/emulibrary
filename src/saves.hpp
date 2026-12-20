// Battery saves and memory cards on disk. Internal: not installed.
#ifndef EMULIBRARY_SAVES_HPP
#define EMULIBRARY_SAVES_HPP

#include "support.hpp"

#include <optional>

namespace emulib {

bool save_kind(const std::string &kind);

// fnmatch on the file name, or on the whole path when the pattern has a "/".
// As with Python's Path.match, such a pattern may also match just the end.
bool glob_match(const std::string &relative, const std::string &pattern);

// One catalogue location, resolved for this machine.
struct SaveLocation {
    json row;                      // the catalogue's fields
    std::optional<fs::path> path;  // none when it cannot be resolved
    std::string reason;            // why it must not be read, when it must not
    fs::path title_index;          // Ryujinx's save id -> title id index
    bool configured = false;       // named by the emulator's own settings
};

// What was found in one location, and the location's own status.
struct SaveScan {
    json artifacts = json::array();
    json status;
};
SaveScan scan_save_location(const json &emulator, const std::string &platform, const SaveLocation &location, bool checksum);

}  // namespace emulib

#endif
