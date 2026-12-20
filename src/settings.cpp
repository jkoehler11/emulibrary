#include "settings.hpp"

#include "hash.hpp"
#include "process.hpp"

#include <random>

#if !defined(_WIN32)
#  include <sys/stat.h>
#endif

namespace emulib {

namespace {

std::vector<std::string> lines_of(const std::string &text) {
    std::vector<std::string> lines;
    std::istringstream stream(text);
    std::string line;
    while (std::getline(stream, line)) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        lines.push_back(line);
    }
    return lines;
}

std::string text_of(const json &value, bool cfg) {
    if (value.is_boolean()) return value.get<bool>() ? (cfg ? "true" : "True") : (cfg ? "false" : "False");
    if (!value.is_string()) return value.dump();
    if (!cfg) return value.get<std::string>();
    std::string out = "\"";
    for (const char ch : value.get<std::string>()) {
        if (ch == '\\' || ch == '"') out.push_back('\\');
        out.push_back(ch);
    }
    return out + "\"";
}

// The text before "=", or nothing when the line sets no key.
std::optional<std::string> key_of(const std::string &line) {
    const size_t equals = line.find('=');
    if (equals == std::string::npos) return std::nullopt;
    return trim(line.substr(0, equals));
}

std::optional<std::string> section_of(const std::string &line) {
    const std::string text = trim(line);
    if (text.size() < 3 || text.front() != '[' || text.back() != ']') return std::nullopt;
    return text.substr(1, text.size() - 2);
}

// Sets one key between two lines, and returns where the range ends now.
size_t set_key(std::vector<std::string> &lines, size_t from, size_t to, const std::string &key, const json &value, bool cfg) {
    size_t at = from;
    while (at < to && key_of(lines[at]) != key) ++at;
    const auto position = [&](size_t index) { return lines.begin() + static_cast<std::ptrdiff_t>(index); };
    if (value.is_null()) {
        if (at == to) return to;
        lines.erase(position(at));
        return to - 1;
    }
    const std::string line = key + " = " + text_of(value, cfg);
    if (at < to) {
        lines[at] = line;
        return to;
    }
    // After the last key, not after the blank lines that follow it.
    while (at > from && trim(lines[at - 1]).empty()) --at;
    lines.insert(position(at), line);
    return to + 1;
}

std::string merge_lines(const std::string &existing, const json &settings, bool cfg) {
    std::vector<std::string> lines = lines_of(existing);
    if (cfg) {
        size_t end = lines.size();
        for (const auto &[key, value] : settings.items()) end = set_key(lines, 0, end, key, value, true);
    } else {
        for (const auto &[section, values] : settings.items()) {
            size_t start = 0;
            while (start < lines.size() && section_of(lines[start]) != section) ++start;
            if (start == lines.size()) {
                if (!lines.empty() && !trim(lines.back()).empty()) lines.emplace_back();
                start = lines.size();
                lines.push_back("[" + section + "]");
            }
            size_t end = start + 1;
            while (end < lines.size() && !section_of(lines[end])) ++end;
            for (const auto &[key, value] : values.items()) end = set_key(lines, start + 1, end, key, value, false);
        }
    }
    while (!lines.empty() && trim(lines.back()).empty()) lines.pop_back();
    const char *newline = existing.find("\r\n") == std::string::npos ? "\n" : "\r\n";
    std::string out;
    for (const auto &line : lines) out += line + newline;
    return out;
}

json merge_json(const json &base, const json &patch) {
    if (!base.is_object() || !patch.is_object()) return patch;
    json out = base;
    for (const auto &[key, value] : patch.items()) {
        if (value.is_null()) out.erase(key);
        else out[key] = merge_json(out.contains(key) ? out[key] : json(), value);
    }
    return out;
}

std::string unquoted(const std::string &value) {
    if (value.size() < 2 || value.front() != '"' || value.back() != '"') return value;
    std::string out;
    for (size_t i = 1; i + 1 < value.size(); ++i) {
        if (value[i] == '\\' && i + 2 < value.size() && (value[i + 1] == '"' || value[i + 1] == '\\')) ++i;
        out.push_back(value[i]);
    }
    return out;
}

}  // namespace

std::string merge_settings(const std::string &format, const std::string &existing, const json &settings) {
    if (format == "ini" || format == "cfg") return merge_lines(existing, settings, format == "cfg");
    if (format != "json") throw DomainError("CONFIG_FORMAT_UNSUPPORTED", "unsupported config format " + format);
    json base = json::object();
    if (!trim(existing).empty()) {
        base = json::parse(existing, nullptr, false);
        // Replacing it would lose whatever the person had there.
        if (!base.is_object()) throw DomainError("CONFIG_UNREADABLE", "the existing settings file is not readable JSON");
    }
    return dump_json(merge_json(base, settings), 2) + "\n";
}

std::optional<std::string> read_setting(const std::string &format, const std::string &text,
                                        const std::string &section, const std::string &key) {
    std::optional<std::string> out;
    std::string current;
    for (const auto &line : lines_of(text)) {
        if (const auto name = format == "ini" ? section_of(line) : std::nullopt) {
            current = lower(trim(*name));
            continue;
        }
        if (format == "ini" && !section.empty() && current != lower(section)) continue;
        if (key_of(line) == key) out = unquoted(trim(line.substr(line.find('=') + 1)));
    }
    return out;
}

json absent_settings(const std::string &format, const std::string &text, const json &settings) {
    json out = json::object();
    for (const auto &[name, value] : settings.items()) {
        if (!value.is_object()) {
            if (!read_setting(format, text, "", name)) out[name] = value;
            continue;
        }
        for (const auto &[key, item] : value.items()) if (!read_setting(format, text, name, key)) out[name][key] = item;
    }
    return out;
}

json back_up(const fs::path &source, const fs::path &root, const std::string &reason) {
    std::random_device random;
    std::string stamp = now_iso();
    stamp.erase(std::remove_if(stamp.begin(), stamp.end(), [](unsigned char ch) { return !std::isalnum(ch); }), stamp.end());
    std::ostringstream name;
    name << stamp << "-" << std::hex << std::setw(6) << std::setfill('0') << (random() & 0xffffff);
    const fs::path folder = root / name.str(), copy = folder / source.filename();
    std::error_code ec;
    fs::create_directories(folder, ec);
#if !defined(_WIN32)
    ::chmod(folder.c_str(), 0700);  // a settings file can hold a login token
#endif
    if (!ec) fs::copy_file(source, copy, ec);
    if (ec) throw DomainError("BACKUP_FAILED", "could not back up " + to_utf8(source) + ": " + ec.message());
    const json manifest = {{"created_at", now_iso()}, {"reason", reason}, {"source", to_utf8(source)}, {"backup", to_utf8(copy)},
                           {"kind", "file"}, {"size_bytes", fs::file_size(copy, ec)}, {"sha256", sha256_file(copy)}};
    write_file_atomic(folder / "manifest.json", dump_json(manifest, 2));
    return {{"directory", to_utf8(folder)}, {"path", to_utf8(copy)}, {"manifest", to_utf8(folder / "manifest.json")},
            {"created_at", manifest["created_at"]}, {"size_bytes", manifest["size_bytes"]}, {"sha256", manifest["sha256"]}};
}

json write_settings(const SettingsWrite &write) {
    std::error_code ec;
    const bool exists = fs::is_regular_file(write.path, ec);
    const bool changed = write.text != (exists ? read_file(write.path) : std::string()) || (!exists && !write.remove_empty);
    const bool remove = write.remove_empty && write.text.empty();
    json out = {{"path", to_utf8(write.path)}, {"changed", changed},
                {"action", !changed ? "unchanged" : write.dry_run ? (remove ? "would_remove" : "would_write") : remove ? "removed" : "written"}};
    if (!changed || write.dry_run) return out;
    out["backup"] = exists ? back_up(write.path, write.backups, write.reason) : json(nullptr);
    if (remove) {
        if (!fs::remove(write.path, ec)) throw DomainError("CONFIG_WRITE_FAILED", "could not remove " + to_utf8(write.path));
        return out;
    }
    int mode = write.secret ? 0600 : 0644;
#if !defined(_WIN32)
    struct stat info {};
    if (exists && !write.secret && ::stat(write.path.c_str(), &info) == 0) mode = static_cast<int>(info.st_mode & 0777);
#endif
    // Through a link, not over it: dotfiles are often links into a repository.
    const fs::path target = fs::is_symlink(write.path, ec) ? fs::weakly_canonical(write.path, ec) : write.path;
    if (target.empty() || !write_file_atomic(target, write.text, mode)) {
        throw DomainError("CONFIG_WRITE_FAILED", "could not write " + to_utf8(write.path));
    }
    out["sha256"] = sha256_text(write.text);
    return out;
}

}  // namespace emulib
