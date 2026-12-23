#include "bios.hpp"

#include "hash.hpp"
#include "process.hpp"

#include <atomic>
#include <cstdint>
#include <cstring>
#include <set>

namespace emulib {

namespace {

constexpr int kDepth = 4;
constexpr int kMaxArchives = 50;
constexpr uint64_t kMaxHashBytes = 64ull * 1024 * 1024;

// A file time as text. File clocks tick as slowly as every 15 ms, so a second
// change can carry the same time: until it has settled, no two stamps match.
std::string time_stamp(const fs::path &path) {
    static std::atomic<uint64_t> serial {0};
    std::error_code ec;
    const auto time = fs::last_write_time(path, ec);
    std::string out = std::to_string(static_cast<long long>(time.time_since_epoch().count()));
    if (time > fs::file_time_type::clock::now() - std::chrono::seconds(2)) out += "+" + std::to_string(++serial);
    return out;
}

std::string file_stamp(const fs::path &path) {
    std::error_code ec;
    const uint64_t size = fs::file_size(path, ec);
    return std::to_string(size) + "@" + time_stamp(path);
}

// Visit the tree's folders in name order, following no links.
template <typename Visit>
void walk(const fs::path &folder, const std::string &relative, int depth, const Visit &visit) {
    std::error_code ec;
    std::vector<fs::directory_entry> entries;
    for (fs::directory_iterator it(folder, ec), end; !ec && it != end; it.increment(ec)) entries.push_back(*it);
    std::sort(entries.begin(), entries.end());
    visit(folder, relative, depth, entries);
    if (depth >= kDepth) return;
    for (const auto &entry : entries) {
        if (entry.is_symlink(ec) || !entry.is_directory(ec)) continue;
        walk(entry.path(), relative + to_utf8(entry.path().filename()) + "/", depth + 1, visit);
    }
}

// Folder times change when a file is added or removed, archive times when one
// is replaced: that is all an index depends on.
std::string tree_stamp(const fs::path &root) {
    std::string out;
    walk(root, "", 0, [&](const fs::path &folder, const std::string &relative, int, const std::vector<fs::directory_entry> &entries) {
        out += relative + "=" + time_stamp(folder) + "\n";
        for (const auto &entry : entries) {
            if (ends_with(lower(to_utf8(entry.path())), ".zip")) out += to_utf8(entry.path().filename()) + "=" + file_stamp(entry.path()) + "\n";
        }
    });
    return out;
}

BiosIndex build_index(const fs::path &root) {
    BiosIndex out;
    out.exists = true;
    walk(root, "", 0, [&](const fs::path &, const std::string &relative, int depth, const std::vector<fs::directory_entry> &entries) {
        std::error_code ec;
        for (const auto &entry : entries) {
            const std::string name = to_utf8(entry.path().filename()), key = lower(name);
            if (entry.is_directory(ec)) {
                if (depth < kDepth && !entry.is_symlink(ec)) out.dirs[key].push_back({entry.path(), relative + name});
                continue;
            }
            if (!entry.exists(ec)) continue;  // a link to nothing
            out.files[key].push_back({entry.path(), relative + name});
            if (!ends_with(key, ".zip") || out.archives >= kMaxArchives) continue;
            ++out.archives;
            try {
                for (const auto &[member, size] : zip_members(entry.path())) {
                    out.members[lower(member.substr(member.rfind('/') + 1))].push_back({entry.path(), member, size});
                }
            } catch (const std::exception &error) {
                out.error = to_utf8(entry.path()) + ": " + error.what();
            }
        }
    });
    return out;
}

struct Spec {
    std::string name;
    std::vector<std::string> names;  // the name and its aliases
    std::vector<std::string> md5;
    std::vector<std::string> subdirs;
    json size;
    std::string pattern;  // match "set": the names that make it up
    size_t least = 1;     // and how many of them are the whole set
};

Spec spec_of(const json &file) {
    Spec spec;
    spec.name = get_string(file, "name");
    spec.names = string_list(file, "aliases");
    spec.names.insert(spec.names.begin(), spec.name);
    for (const auto &hash : string_list(file, "md5")) spec.md5.push_back(lower(hash));
    spec.subdirs = string_list(file, "expected_subdirs");
    spec.size = file.value("size_bytes", json(nullptr));
    if (get_string(file, "match") == "set") {
        spec.pattern = lower(get_string(file, "pattern", "*"));
        spec.least = file.value("min_files", 1);
    }
    return spec;
}

template <typename Items, typename Item>
bool has(const Items &items, const Item &item) {
    return std::find(items.begin(), items.end(), item) != items.end();
}

// Whether the folder a file was found in ends with one of the expected ones.
bool misplaced(const Spec &spec, const std::string &relative) {
    if (spec.subdirs.empty()) return false;
    const size_t slash = relative.rfind('/');
    const std::string folder = slash == std::string::npos ? "" : "/" + lower(relative.substr(0, slash));
    return std::none_of(spec.subdirs.begin(), spec.subdirs.end(), [&](std::string wanted) {
        while (!wanted.empty() && wanted.front() == '/') wanted.erase(0, 1);
        while (!wanted.empty() && wanted.back() == '/') wanted.pop_back();
        return ends_with(folder, "/" + lower(wanted));
    });
}

json candidate(const Spec &spec, const fs::path &path, const std::string &relative, const BiosDir &dir) {
    const std::string name = to_utf8(path.filename());
    return {{"path", to_utf8(path)}, {"relative_path", relative}, {"directory", to_utf8(dir.path)},
            {"source", dir.source}, {"variant", dir.variant.empty() ? json(nullptr) : json(dir.variant)},
            {"packed", false}, {"archive_member", nullptr}, {"size_bytes", nullptr},
            {"expected_size_bytes", spec.size}, {"size_ok", nullptr}, {"md5", nullptr},
            {"hash_status", "not_available"}, {"case_mismatch", !has(spec.names, name)},
            {"misplaced", misplaced(spec, relative)}, {"status", "present_unverified"}};
}

int rank(const json &item) {
    static const std::vector<std::string> order = {"valid", "present_unverified", "invalid_size", "invalid_hash", "packed", "incomplete"};
    const std::string status = get_string(item, "status");
    return static_cast<int>(std::find(order.begin(), order.end(), status) - order.begin()) * 4 + (item["misplaced"] == true ? 2 : 0) +
           (item["case_mismatch"] == true ? 1 : 0);
}

bool satisfied(const json &file) {
    const std::string status = get_string(file, "status");
    return status == "valid" || status == "present_unverified";
}

json file_row(const json &file, const std::string &status, const json &best) {
    const bool present = !best.is_null();
    const auto flag = [&](const char *key) { return present && best[key] == true; };
    return {{"name", get_string(file, "name")}, {"aliases", file.value("aliases", json::array())},
            {"region", file.value("region", json(nullptr))}, {"required", file.value("required", true)},
            {"match", file.value("match", "file")}, {"pattern", file.value("pattern", json(nullptr))},
            {"min_files", file.value("min_files", 1)}, {"installer", file.value("installer", false)}, {"expected_size_bytes", file.value("size_bytes", json(nullptr))},
            {"expected_md5", spec_of(file).md5},
            {"expected_subdirs", file.value("expected_subdirs", json::array())},
            {"retroarch_subdir", file.value("retroarch_subdir", "")},
            {"status", status}, {"present", present}, {"path", present ? best["path"] : json("")},
            {"misplaced", flag("misplaced")}, {"case_mismatch", flag("case_mismatch")}, {"packed", flag("packed")},
            {"found", best}, {"candidates", json::array()}, {"note", file.value("note", json(nullptr))}};
}

std::string joined(const json &items) {
    std::string out;
    for (const auto &item : items) out += (out.empty() ? "" : ", ") + item.get<std::string>();
    return out;
}

json issues_of(const json &files) {
    json out = json::array();
    for (const auto &file : files) {
        const std::string name = file["name"], status = file["status"], folders = joined(file["expected_subdirs"]);
        const auto add = [&](const char *code, const std::string &message, const std::string &remediation) {
            out.push_back({{"code", code}, {"message", name + " " + message}, {"remediation", remediation}});
        };
        if (status == "missing") {
            add("BIOS_MISSING", "is missing", "Place " + name + " in one of the reported BIOS directories" +
                (folders.empty() ? "" : " under " + folders));
        } else if (status == "invalid_hash") {
            add("BIOS_HASH_MISMATCH", "is present but its hash does not match a known dump",
                "Re-dump the file from your console or replace it with a verified copy");
        } else if (status == "invalid_size") {
            add("BIOS_SIZE_MISMATCH", "has an unexpected size",
                "The file is probably truncated, compressed, or not the expected image");
        } else if (status == "packed") {
            add("BIOS_PACKED", "is only available inside an archive",
                "Extract the file into the BIOS directory; most emulators do not read zipped BIOS files");
        } else if (status == "incomplete") {
            add("BIOS_INCOMPLETE", "is only partly here", "Add the rest of its files to the same folder");
        }
        if (file["misplaced"] == true) {
            add("BIOS_MISPLACED", "is present but not in the expected subdirectory",
                "Move it under " + (folders.empty() ? "the platform folder" : folders));
        }
        if (file["case_mismatch"] == true) {
            add("BIOS_CASE_MISMATCH", "is present with different letter case",
                "Rename it to the exact filename; Linux is case-sensitive even when the file came from a FAT SD card");
        }
    }
    return out;
}

// Firmware that is many files: every folder holding some of them, and every
// archive. An installed one may keep each file as a folder of its name.
std::vector<json> sets_in(const Spec &spec, const BiosIndex &held, const BiosDir &dir) {
    std::map<fs::path, size_t> folders, archives;
    for (const auto *entries : {&held.files, &held.dirs}) {
        for (const auto &[name, items] : *entries) {
            if (!wildcard(spec.pattern.c_str(), name.c_str())) continue;
            for (const auto &item : items) ++folders[item.path.parent_path()];
        }
    }
    for (const auto &[name, items] : held.members) {
        if (!wildcard(spec.pattern.c_str(), name.c_str())) continue;
        for (const auto &item : items) ++archives[item.archive];
    }
    std::vector<json> out;
    const auto add = [&](const fs::path &path, size_t count, const char *status) {
        json item = candidate(spec, path, to_utf8(path.filename()), dir);
        item["case_mismatch"] = false;
        item["misplaced"] = false;
        item["packed"] = std::string(status) == "packed";
        item["file_count"] = count;
        item["status"] = status;
        out.push_back(item);
    };
    for (const auto &[path, count] : folders) add(path, count, count >= spec.least ? "present_unverified" : "incomplete");
    for (const auto &[path, count] : archives) if (count >= spec.least) add(path, count, "packed");
    return out;
}

}  // namespace

// Shell-style * and ?, on lower-case names.
bool wildcard(const char *pattern, const char *text) {
    if (!*pattern) return !*text;
    if (*pattern == '*') return wildcard(pattern + 1, text) || (*text && wildcard(pattern, text + 1));
    return *text && (*pattern == '?' || *pattern == *text) && wildcard(pattern + 1, text + 1);
}

std::vector<std::pair<std::string, uint64_t>> zip_members(const fs::path &archive) {
    std::ifstream stream(archive, std::ios::binary);
    stream.seekg(0, std::ios::end);
    const auto size = static_cast<int64_t>(stream.tellg());
    if (!stream || size < 22) throw std::runtime_error("File is not a zip file");
    const auto read = [&](int64_t at, int64_t count) {
        std::string out(static_cast<size_t>(count), '\0');
        stream.clear();
        stream.seekg(at);
        stream.read(out.data(), count);
        if (stream.gcount() != count) throw std::runtime_error("File is not a zip file");
        return out;
    };
    const auto number = [](const std::string &data, size_t at, size_t bytes) {
        uint64_t out = 0;
        for (size_t i = bytes; i-- > 0;) out = out << 8 | static_cast<unsigned char>(data.at(at + i));
        return out;
    };
    // The end record is last, before a comment of at most 64 KiB.
    const int64_t span = std::min<int64_t>(size, 22 + 65535);
    const std::string tail = read(size - span, span);
    const size_t end = tail.rfind("PK\5\6");
    if (end == std::string::npos || end + 22 > tail.size()) throw std::runtime_error("File is not a zip file");
    const uint64_t length = number(tail, end + 12, 4), start = number(tail, end + 16, 4);
    if (length > 64u * 1024 * 1024 || start + length > static_cast<uint64_t>(size)) {
        throw std::runtime_error("Bad offset for central directory");
    }
    const std::string table = read(static_cast<int64_t>(start), static_cast<int64_t>(length));
    std::vector<std::pair<std::string, uint64_t>> out;
    for (size_t at = 0; at + 46 <= table.size() && table.compare(at, 4, "PK\1\2") == 0 && out.size() < 5000;) {
        const size_t name = number(table, at + 28, 2), extra = number(table, at + 30, 2), comment = number(table, at + 32, 2);
        if (at + 46 + name > table.size()) break;
        const std::string member = table.substr(at + 46, name);
        if (!member.empty() && member.back() != '/') out.emplace_back(member, number(table, at + 24, 4));
        at += 46 + name + extra + comment;
    }
    return out;
}

const BiosIndex &BiosScanner::index(const fs::path &path) {
    static const BiosIndex none;
    std::error_code ec;
    if (!fs::is_directory(path, ec)) return none;
    const std::string key = to_utf8(path);
    // Taken before the walk: a change during it makes the next check miss.
    const std::string stamp = tree_stamp(path);
    const auto found = indexes_.find(key);
    if (found != indexes_.end() && found->second.stamp == stamp) return found->second.index;
    return (indexes_[key] = Cached{stamp, build_index(path)}).index;
}

std::string BiosScanner::md5(const fs::path &path) {
    const std::string key = to_utf8(path), stamp = file_stamp(path);
    const auto found = hashes_.find(key);
    if (found != hashes_.end() && found->second.first == stamp) return found->second.second;
    std::ifstream stream(path, std::ios::binary);
    if (!stream) return {};
    const std::string hash = md5_stream(stream);
    if (stream.bad()) return {};
    hashes_[key] = {stamp, hash};
    return hash;
}

json BiosScanner::scan(const std::vector<json> &groups, const std::vector<BiosDir> &dirs, const std::string &emulator) {
    std::vector<std::pair<const BiosDir *, const BiosIndex *>> indexes;
    json search_dirs = json::array();
    for (const auto &dir : dirs) {
        const BiosIndex &found = index(dir.path);
        indexes.emplace_back(&dir, &found);
        size_t files = 0;
        for (const auto &[name, entries] : found.files) files += entries.size();
        const auto text = [](const std::string &value) { return value.empty() ? json(nullptr) : json(value); };
        search_dirs.push_back({{"path", to_utf8(dir.path)}, {"exists", found.exists}, {"source", dir.source},
                               {"emulator", text(dir.emulator)}, {"variant", text(dir.variant)}, {"subdir", text(dir.subdir)},
                               {"file_count", files}, {"archive_count", found.archives}, {"error", text(found.error)}});
    }

    const auto check = [&](const Spec &spec, const fs::path &path, const std::string &relative, const BiosDir &dir) {
        json item = candidate(spec, path, relative, dir);
        std::error_code ec;
        const uint64_t size = fs::file_size(path, ec);
        if (ec) return item;
        item["size_bytes"] = size;
        if (spec.size.is_number()) item["size_ok"] = size == spec.size.get<uint64_t>();
        if (!spec.md5.empty()) {
            const std::string hash = size > kMaxHashBytes ? std::string() : md5(path);
            if (hash.empty()) item["hash_status"] = size > kMaxHashBytes ? "too_large" : "error";
            else {
                item["md5"] = hash;
                item["hash_status"] = has(spec.md5, hash) ? "match" : "mismatch";
            }
        }
        if (item["hash_status"] == "match") item["status"] = "valid";
        else if (item["hash_status"] == "mismatch") item["status"] = "invalid_hash";
        else if (item["size_ok"] == false) item["status"] = "invalid_size";
        return item;
    };

    const auto find = [&](const json &file) {
        const Spec spec = spec_of(file);
        std::set<std::string> names;
        for (const auto &name : spec.names) names.insert(lower(name));
        const std::string base = lower(spec.name.substr(spec.name.rfind('/') + 1));
        const bool folder = get_string(file, "match") == "dir";
        std::vector<json> found;
        for (const auto &[dir, held_index] : indexes) {
            const BiosIndex &held = *held_index;
            if (!held.exists) continue;
            if (!spec.pattern.empty()) {
                for (const auto &item : sets_in(spec, held, *dir)) found.push_back(item);
                continue;
            }
            for (const auto &name : names) {
                const auto &entries = folder ? held.dirs : held.files;
                const auto match = entries.find(name);
                if (match == entries.end()) continue;
                for (const auto &entry : match->second) {
                    found.push_back(folder ? candidate(spec, entry.path, entry.relative, *dir)
                                           : check(spec, entry.path, entry.relative, *dir));
                }
            }
            const std::string own = to_utf8(dir->path.filename());
            // The folder itself may be the firmware (rpcs3/dev_flash).
            if (folder && names.count(lower(own))) found.push_back(candidate(spec, dir->path, own, *dir));
            const auto packed = held.members.find(base);
            if (folder || packed == held.members.end()) continue;
            for (const auto &member : packed->second) {
                json item = candidate(spec, member.archive, to_utf8(member.archive.filename()) + ":" + member.name, *dir);
                item["packed"] = true;
                item["archive_member"] = member.name;
                item["size_bytes"] = member.size;
                if (spec.size.is_number()) item["size_ok"] = member.size == spec.size.get<uint64_t>();
                item["case_mismatch"] = false;
                item["misplaced"] = false;
                item["status"] = "packed";
                found.push_back(item);
            }
        }
        std::stable_sort(found.begin(), found.end(), [](const json &left, const json &right) { return rank(left) < rank(right); });
        // Nested search folders find the same file more than once.
        std::set<std::string> seen;
        json unique = json::array();
        for (const auto &item : found) {
            if (seen.insert(get_string(item, "path") + "\n" + get_string(item, "archive_member")).second) unique.push_back(item);
        }
        return unique;
    };

    const auto unknown = [&](const json &group) {
        json out = json::array();
        std::set<std::string> seen;
        for (const auto &[dir, held] : indexes) {
            for (const auto &[name, entries] : held->files) {
                const auto patterns = string_list(group, "filename_patterns");
                const std::string &text = name;
                if (std::none_of(patterns.begin(), patterns.end(), [&](const std::string &pattern) {
                        return wildcard(lower(pattern).c_str(), text.c_str());
                    })) continue;
                for (const auto &entry : entries) {
                    if (!seen.insert(to_utf8(entry.path)).second) continue;
                    Spec spec;
                    spec.name = to_utf8(entry.path.filename());
                    spec.names = {spec.name};
                    json item = check(spec, entry.path, entry.relative, *dir);
                    item["unknown_named_file"] = true;
                    if (out.size() < 10) out.push_back(item);
                }
            }
        }
        return out;
    };

    json results = json::array(), missing_names = json::array(), required_names = json::array();
    int required_groups = 0, required_satisfied = 0, groups_satisfied = 0, groups_missing = 0, groups_invalid = 0;
    for (const auto &group : groups) {
        const bool group_required = get_bool(group, "required", true);
        const std::string level = emulator.empty() ? (group_required ? "required" : "recommended")
                                : has(string_list(group, "required_for"), emulator) ? "required"
                                : has(string_list(group, "recommended_for"), emulator) ? "recommended" : "informational";
        json files = json::array();
        for (const auto &file : group.value("files", json::array())) {
            const json candidates = find(file);
            const json best = candidates.empty() ? json(nullptr) : candidates.front();
            json row = file_row(file, best.is_null() ? "missing" : get_string(best, "status"), best);
            for (const auto &item : candidates) if (row["candidates"].size() < 10) row["candidates"].push_back(item);
            files.push_back(row);
        }
        json unknown_matches = json::array();
        if (get_bool(group, "allow_unknown") && std::none_of(files.begin(), files.end(), satisfied)) {
            for (const auto &item : unknown(group)) {
                unknown_matches.push_back(item["path"]);
                json row = file_row({{"name", to_utf8(from_utf8(get_string(item, "path")).filename())},
                                     {"note", "Matched a filename pattern but is not in the named list."}},
                                    "present_unverified", item);
                row["candidates"].push_back(item);
                files.push_back(row);
            }
        }
        // all_of is judged by its required files; without any, by the whole
        // group, as any_of always is.
        const bool all_of = get_string(group, "mode", "any_of") == "all_of";
        const bool any_required = std::any_of(files.begin(), files.end(), [](const json &file) { return file["required"] == true; });
        json missing = json::array(), invalid = json::array();
        bool any = false, any_present = false;
        for (const auto &file : files) {
            const bool good = satisfied(file);
            any = any || good;
            any_present = any_present || file["present"] == true;
            if (good || (all_of && file["required"] != true)) continue;
            missing.push_back(file["name"]);
            if (file["present"] == true) invalid.push_back(file["name"]);
        }
        const bool ok = all_of && any_required ? missing.empty() : any;
        if (!all_of && ok) missing = json::array();
        const std::string status = ok ? "satisfied" : any_present ? "invalid" : "missing";
        const bool required = group_required && level == "required";
        required_groups += required;
        required_satisfied += required && ok;
        groups_satisfied += ok;
        groups_missing += status == "missing";
        groups_invalid += status == "invalid";
        for (const auto &file : files) {
            if (file["required"] != true) continue;
            required_names.push_back(file["name"]);
            if (!ok && !satisfied(file)) missing_names.push_back(file["name"]);
        }
        results.push_back({{"id", get_string(group, "id")}, {"label", get_string(group, "label", get_string(group, "id"))},
                           {"platform", get_string(group, "platform")}, {"kind", get_string(group, "kind", "bios")},
                           {"mode", all_of ? "all_of" : "any_of"}, {"level", level}, {"required", required},
                           {"status", status}, {"satisfied", ok}, {"files", files}, {"missing", missing},
                           {"invalid", invalid}, {"allow_unknown", get_bool(group, "allow_unknown")},
                           {"unknown_matches", unknown_matches}, {"notes", group.value("notes", json::array())},
                           {"issues", issues_of(files)}});
    }
    const size_t count = results.size();
    return {{"ready", required_satisfied == required_groups},
            {"summary", {{"groups", count}, {"satisfied", groups_satisfied}, {"required_groups", required_groups},
                         {"required_satisfied", required_satisfied}, {"required_missing", required_groups - required_satisfied},
                         {"groups_satisfied", groups_satisfied}, {"groups_missing", groups_missing},
                         {"groups_invalid", groups_invalid}}},
            {"missing", missing_names}, {"required", required_names}, {"groups", std::move(results)},
            {"search_dirs", search_dirs}, {"scanned_at", now_iso()}};
}

}  // namespace emulib
