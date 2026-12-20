#include "saves.hpp"

#include "hash.hpp"
#include "process.hpp"

#include <cstdint>
#include <functional>
#include <map>
#include <regex>
#include <set>

#if defined(_WIN32)
#  include <io.h>
#else
#  include <unistd.h>
#endif
#include <sys/stat.h>

namespace emulib {
namespace {

constexpr int kMaxFiles = 5000;
constexpr int kMaxFolderFiles = 50000;
constexpr std::uintmax_t kMaxChecksumBytes = 64 * 1024 * 1024;

std::string base64_url(const std::string &input) {
    static const char *alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    std::string output;
    std::uint32_t value = 0;
    int bits = 0;
    for (const unsigned char c : input) {
        value = (value << 8) | c;
        bits += 8;
        while (bits >= 6) {
            bits -= 6;
            output.push_back(alphabet[(value >> bits) & 0x3F]);
        }
    }
    if (bits > 0) output.push_back(alphabet[(value << (6 - bits)) & 0x3F]);
    return output;
}

std::string format_for_extension(const fs::path &path) {
    const std::string ext = lower(to_utf8(path.extension()));
    static const std::map<std::string, std::string> formats = {
        {".srm", "sram"}, {".sav", "sram"}, {".dsv", "desmume-sav"},
        {".mcd", "psx-memcard"}, {".mcr", "psx-memcard"}, {".vmu", "vmu"}, {".vmi", "vmu-index"},
        {".eep", "n64-save"}, {".sra", "n64-save"}, {".fla", "n64-save"},
        {".mpk", "n64-mempak"}, {".raw", "gcmemcard"}, {".gci", "gci"},
        {".ps2", "ps2-memcard"}, {".p2s", "pcsx2-state"}, {".ppst", "ppsspp-state"},
        {".mln", "melonds-state"}, {".frz", "snes9x-state"}, {".nv", "mame-nvram"},
    };
    const auto it = formats.find(ext);
    if (it != formats.end()) return it->second;
    if (ext.size() == 4 && starts_with(ext, ".ss") && ext[3] >= '1' && ext[3] <= '9') return "mgba-state";
    return starts_with(ext, ".state") ? "savestate" : "unknown";
}

std::string save_stem(const std::string &name) {
    static const std::regex suffix(
        R"(\.(state\.auto|state[0-9]?|srm|sav|mcd|mcr|vmu|vmi|dsv|eep|sra|fla|mpk|gci|raw|ps2|p2s|ppst|mln|frz|ss[1-9]|nv)$)",
        std::regex::icase);
    std::string value = name;
    for (int i = 0; i < 3; ++i) {
        const std::string next = std::regex_replace(value, suffix, "");
        if (next == value) break;
        value = next;
    }
    return value;
}

std::string iso_mtime(const fs::path &path) {
#if defined(_WIN32)
    struct _stat64 info {};
    if (::_wstat64(path.c_str(), &info) != 0) return now_iso();
    const __time64_t time = info.st_mtime;
    std::tm tm{};
    _gmtime64_s(&tm, &time);
#else
    struct stat info {};
    if (::stat(path.c_str(), &info) != 0) return now_iso();
    const std::time_t time = info.st_mtime;
    std::tm tm{};
    gmtime_r(&time, &tm);
#endif
    std::ostringstream out;
    out << std::put_time(&tm, "%Y-%m-%dT%H:%M:%SZ");
    return out.str();
}

bool is_writable(const fs::path &path) {
#if defined(_WIN32)
    return ::_waccess(path.c_str(), 2) == 0;
#else
    return ::access(path.c_str(), W_OK) == 0;
#endif
}

// Files first, then folders, each by name. Links to folders are not followed;
// a folder that cannot be read is an empty one; `tidy` leaves out the folders
// tools keep for themselves. `visit` gets the path below
// the root and its depth, and returns false to stop.
using Visit = std::function<bool(const fs::directory_entry &, const std::string &, int, bool)>;
bool walk(const fs::path &folder, const std::string &prefix, int depth, int max_depth, bool tidy, const Visit &visit) {
    std::error_code ec;
    std::vector<fs::directory_entry> files, folders;
    for (fs::directory_iterator it(folder, fs::directory_options::skip_permission_denied, ec), end; !ec && it != end; it.increment(ec)) {
        std::error_code entry_ec;
        if (it->is_directory(entry_ec)) {
            if (!it->is_symlink(entry_ec)) folders.push_back(*it);
        } else if (it->is_regular_file(entry_ec)) {
            files.push_back(*it);
        }
    }
    std::sort(files.begin(), files.end());
    std::sort(folders.begin(), folders.end());
    for (const auto &file : files) {
        if (!visit(file, prefix + to_utf8(file.path().filename()), depth, false)) return false;
    }
    if (depth >= max_depth) return true;
    for (const auto &child : folders) {
        const std::string name = to_utf8(child.path().filename());
        if (tidy && (name == ".git" || name == "node_modules" || name == "__pycache__")) continue;
        const std::string relative = prefix + name;
        if (!visit(child, relative, depth + 1, true)) return false;
        if (!walk(child.path(), relative + "/", depth + 1, max_depth, tidy, visit)) return false;
    }
    return true;
}

json text_or_null(const json &row, const std::string &key) {
    const std::string text = get_string(row, key);
    return text.empty() ? json(nullptr) : json(text);
}

std::string upper(std::string text) {
    for (char &c : text) c = static_cast<char>(std::toupper(static_cast<unsigned char>(c)));
    return text;
}

bool is_title_id(const std::string &text) {
    return text.size() == 16 && text.find_first_not_of("0123456789abcdefABCDEF") == std::string::npos;
}

json make_artifact(const json &emulator, const std::string &platform, const json &row,
                   const fs::path &path, const std::string &relative, bool is_dir, bool checksum) {
    static const std::regex id_in_path(R"(/(?:title|savedata)/([0-9a-f]{16}|[A-Z]{4}[0-9]{5})(?:/|$))", std::regex::icase);
    static const std::regex ps3_title(R"([A-Z]{4}[0-9]{5})");
    std::error_code ec;
    std::uintmax_t size = 0;
    int file_count = 0;
    if (is_dir) {
        walk(path, "", 0, 1 << 20, false, [&](const fs::directory_entry &entry, const std::string &, int, bool folder) {
            if (folder) return true;
            const auto bytes = entry.file_size(ec);
            if (!ec) size += bytes;
            return ++file_count < kMaxFolderFiles;
        });
    } else {
        size = fs::file_size(path, ec);
        if (ec) size = 0;
        file_count = 1;
    }
    const std::string filename = to_utf8(path.filename());
    const std::string rule = get_string(row, "rom_key", get_string(row, "mode") == "dir" ? "dirname" : "basename");
    json rom_key = is_dir ? filename : save_stem(filename);
    if (rule == "none") rom_key = nullptr;
    else if (rule == "dirname" && !is_dir) rom_key = to_utf8(path.parent_path().filename());

    const std::string haystack = "/" + relative + (is_dir ? "/" : "");
    std::string game_id;
    std::smatch match;
    const std::string own_rule = get_string(row, "game_id_regex");
    if (!own_rule.empty() && std::regex_search(haystack, match, std::regex(own_rule, std::regex::icase))) game_id = upper(match[1]);
    if (game_id.empty() && std::regex_search(haystack, match, id_in_path)) game_id = upper(match[1]);
    if (game_id.empty() && is_dir && (is_title_id(filename) || std::regex_match(filename, ps3_title))) game_id = upper(filename);

    std::string format = get_string(row, "format", "unknown");
    if (format == "auto" || format == "mixed" || format.empty()) format = format_for_extension(path);
    const std::string digest = checksum && !is_dir && size <= kMaxChecksumBytes ? sha256_file(path) : "";
    // A folder that serves more than two platforms (RetroArch keeps every
    // system's .srm in one) cannot say whose save a file is: a client may match
    // it by name only. A narrower folder can be offered for an explicit binding.
    const json scoped = row.value("platforms", json::array());
    const size_t served = scoped.empty() ? emulator.value("platforms", json::array()).size() : scoped.size();
    const json variants = row.value("variants", json::array());
    const std::string emulator_id = get_string(emulator, "id");
    return {
        {"id", "sv1_" + base64_url(dump_json(json::array({emulator_id, platform, get_string(row, "id"), relative})))},
        {"platform_scope", served > 2 ? "shared" : "specific"},
        {"emulator", emulator_id}, {"emulator_name", get_string(emulator, "name")}, {"platform", platform},
        {"variant", variants.empty() ? json("any") : variants[0]}, {"variants", variants},
        {"location_id", get_string(row, "id")}, {"kind", get_string(row, "kind", "save")},
        {"format", format}, {"scope", get_string(row, "scope", "game")},
        {"path", to_utf8(path)}, {"relative_path", relative}, {"filename", filename},
        {"rom_key", rom_key}, {"game_id", game_id.empty() ? json(nullptr) : json(game_id)},
        {"title_id", is_title_id(game_id) ? json(game_id) : json(nullptr)},
        {"is_dir", is_dir}, {"file_count", file_count}, {"size_bytes", size}, {"mtime", iso_mtime(path)},
        {"writable", is_writable(path)}, {"sha256", digest.empty() ? json(nullptr) : json(digest)},
        {"duplicate_of", nullptr}, {"orphan", nullptr},
        {"confidence", get_string(row, "confidence", "community")}, {"note", text_or_null(row, "note")},
    };
}

// Ryujinx names its save folders with a small number of its own. The index maps
// that to the title id: "IMEN" records, title id at +0x0C and save id at +0x4C,
// both little-endian.
std::map<std::string, std::string> title_index(const fs::path &path) {
    std::map<std::string, std::string> out;
    const std::string data = read_file(path);
    const auto number = [&](size_t at) {
        std::uint64_t value = 0;
        for (int i = 7; i >= 0; --i) value = (value << 8) | static_cast<unsigned char>(data[at + static_cast<size_t>(i)]);
        return value;
    };
    const auto hex = [](std::uint64_t value) {
        std::ostringstream text;
        text << std::uppercase << std::hex << std::setw(16) << std::setfill('0') << value;
        return text.str();
    };
    for (size_t at = data.find("IMEN"); at != std::string::npos; at = data.find("IMEN", at + 4)) {
        if (at + 0x54 > data.size()) break;
        if (const std::uint64_t title = number(at + 0x0C)) out[hex(number(at + 0x4C))] = hex(title);
    }
    return out;
}

bool match_part(const std::string &text, const std::string &pattern) {
    size_t t = 0, p = 0, star = std::string::npos, mark = 0;
    while (t < text.size()) {
        if (p < pattern.size() && pattern[p] == '*') {
            star = p++;
            mark = t;
        } else if (p < pattern.size() && (pattern[p] == '?' || pattern[p] == text[t])) {
            ++p;
            ++t;
        } else if (star != std::string::npos) {
            p = star + 1;
            t = ++mark;
        } else {
            return false;
        }
    }
    return pattern.find_first_not_of('*', p) == std::string::npos;
}

std::vector<std::string> split(const std::string &text) {
    std::vector<std::string> out;
    std::istringstream stream(text);
    for (std::string part; std::getline(stream, part, '/');) out.push_back(part);
    return out;
}

}  // namespace

bool save_kind(const std::string &kind) { return kind == "save" || kind == "memory_card"; }

bool glob_match(const std::string &relative, const std::string &pattern) {
    const std::string rel = lower(relative), pat = lower(pattern);
    if (pat.find('/') == std::string::npos) {
        const auto slash = rel.find_last_of('/');
        return match_part(slash == std::string::npos ? rel : rel.substr(slash + 1), pat);
    }
    if (match_part(rel, pat)) return true;
    const auto parts = split(rel), wanted = split(pat);
    if (wanted.size() > parts.size()) return false;
    for (size_t i = 0; i < wanted.size(); ++i) {
        if (!match_part(parts[parts.size() - wanted.size() + i], wanted[i])) return false;
    }
    return true;
}

SaveScan scan_save_location(const json &emulator, const std::string &platform, const SaveLocation &location, bool checksum) {
    const json &row = location.row;
    SaveScan out;
    const std::string mode = get_string(row, "mode", "file");
    out.status = {
        {"emulator", get_string(emulator, "id")}, {"id", get_string(row, "id")}, {"kind", get_string(row, "kind", "save")},
        {"format", get_string(row, "format", "unknown")}, {"scope", get_string(row, "scope", "game")},
        {"variants", row.value("variants", json::array())}, {"mode", mode},
        {"path", location.path ? json(to_utf8(*location.path)) : json(nullptr)}, {"exists", false}, {"writable", false},
        {"configured", location.configured}, {"confidence", get_string(row, "confidence", "community")},
        {"note", text_or_null(row, "note")},
        {"reason", location.reason.empty() ? json(nullptr) : json(location.reason)}, {"artifact_count", 0},
    };
    if (!location.reason.empty() || !location.path) return out;
    std::error_code ec;
    if (!fs::is_directory(*location.path, ec)) {
        out.status["reason"] = "directory does not exist";
        return out;
    }
    const bool dirs = mode == "dir";
    const auto globs = string_list(row, "globs");
    int seen = 0;
    walk(*location.path, "", 0, row.value("depth", 2), !dirs, [&](const fs::directory_entry &entry, const std::string &relative, int, bool is_dir) {
        if (is_dir != dirs) return true;
        if (++seen > kMaxFiles) return false;
        if (std::any_of(globs.begin(), globs.end(), [&](const std::string &glob) { return glob_match(relative, glob); })) {
            out.artifacts.push_back(make_artifact(emulator, platform, row, entry.path(), relative, is_dir, checksum));
        }
        return true;
    });
    if (!location.title_index.empty()) {
        const auto titles = title_index(location.title_index);
        for (auto &item : out.artifacts) {
            const auto title = titles.find(upper(split(get_string(item, "relative_path")).front()));
            if (title == titles.end()) continue;
            // The folder is called "0"; the title id is the useful name.
            for (const char *key : {"game_id", "title_id", "rom_key", "filename"}) item[key] = title->second;
        }
    }
    out.status["exists"] = true;
    out.status["writable"] = is_writable(*location.path);
    out.status["artifact_count"] = out.artifacts.size();
    return out;
}

}  // namespace emulib
