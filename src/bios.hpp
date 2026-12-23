// Finding and checking BIOS files. The library never downloads any.
#ifndef EMULIBRARY_BIOS_HPP
#define EMULIBRARY_BIOS_HPP

#include "support.hpp"

#include <map>
#include <optional>

namespace emulib {

struct BiosDir {
    fs::path path;
    std::string source;    // who reads it: "retroarch:documented", "layout", ...
    std::string emulator;
    std::string variant;
    std::string subdir;
};

// What one BIOS folder holds, four folders deep.
struct BiosIndex {
    struct Entry {
        fs::path path;
        std::string relative;
    };
    std::map<std::string, std::vector<Entry>> files;  // by lower-case name
    std::map<std::string, std::vector<Entry>> dirs;
    struct Member {
        fs::path archive;
        std::string name;
        uint64_t size = 0;
    };
    std::map<std::string, std::vector<Member>> members;  // inside zip archives
    int archives = 0;
    bool exists = false;
    std::string error;
};

class BiosScanner {
public:
    // `groups` are the platform's groups from bios.json. With an emulator, a
    // group is required only when that emulator is named in `required_for`.
    json scan(const std::vector<json> &groups, const std::vector<BiosDir> &dirs, const std::string &emulator);

private:
    struct Cached {
        std::string stamp;
        BiosIndex index;
    };
    const BiosIndex &index(const fs::path &path);
    std::string md5(const fs::path &path);

    std::map<std::string, Cached> indexes_;
    std::map<std::string, std::pair<std::string, std::string>> hashes_;  // path -> size and time, MD5
};

// Shell-style * and ?, on lower-case names.
bool wildcard(const char *pattern, const char *text);

// The names and sizes in a zip archive, from its central directory.
std::vector<std::pair<std::string, uint64_t>> zip_members(const fs::path &archive);

}  // namespace emulib

#endif
