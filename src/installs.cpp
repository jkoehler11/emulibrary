#include "installs.hpp"

#include "hash.hpp"
#include "saves.hpp"

#include <map>
#include <random>
#include <regex>
#include <set>

#if !defined(_WIN32)
#  include <signal.h>
#  include <unistd.h>
#endif
#if defined(__GLIBC__)
#  include <gnu/libc-version.h>
#endif

namespace emulib {

namespace {

constexpr uint64_t kGiB = 1024ull * 1024 * 1024;
constexpr size_t kKeptJobs = 100;
constexpr size_t kKeptMessages = 500;

const std::set<std::string> kTerminal = {"succeeded", "failed", "cancelled", "planned"};

json text_or_null(const std::string &text) { return text.empty() ? json(nullptr) : json(text); }

std::vector<std::string> words(std::initializer_list<std::string> items) { return items; }

RunResult ask(const std::vector<std::string> &argv, const Environment &env, int timeout) {
    RunOptions options;
    options.timeout_seconds = timeout;
    return run_program(argv, env, options);
}

// Where package installs cannot work: both roots are read-only and replaced by
// every update, so a package fails to install or vanishes with the next one.
std::string read_only_system(const std::string &distro) {
    if (distro == "steamos") {
        return "SteamOS keeps its system partition read-only and replaces it on every update; "
               "install the Flatpak instead.";
    }
    if (distro == "bazzite") {
        return "Bazzite is an atomic (rpm-ostree) system: its root filesystem is read-only and "
               "dnf cannot install into it; install the Flatpak instead.";
    }
    return {};
}

std::string package_for(const json &method, const InstallHost &host) {
    const json packages = method.value("packages", json::object());
    for (const std::string &key : {host.distro, host.family}) {
        const std::string package = get_string(packages, key);
        if (!key.empty() && !package.empty()) return package;
    }
    return get_string(method, "package");
}

bool applies(const InstallHost &host, const json &method) {
    const json os = method.value("os", json::object());
    return std::find(host.matching_os.begin(), host.matching_os.end(), os) != host.matching_os.end();
}

std::string file_component(const std::string &name, const std::string &fallback) {
    std::string out;
    for (const char ch : name.substr(name.find_last_of("/\\") + 1)) {
        out.push_back(static_cast<unsigned char>(ch) < 32 || std::string("<>:\"|?*").find(ch) != std::string::npos ? '-' : ch);
    }
    out = trim(out);
    return out.empty() || out == "." || out == ".." ? fallback : out.substr(0, 180);
}

// Whether winget lists the package, and at which version. The id column is the
// only stable anchor: the exit code is 0 for "nothing matches" as well.
struct WingetRow {
    bool installed = false;
    std::string version;
    bool exact = true;  // whether `--exact` finds it, so whether upgrade and uninstall do
};

std::vector<std::string> winget_list(const std::string &package) {
    return {"winget", "list", "--id", package, "--exact", "--accept-source-agreements", "--disable-interactivity"};
}

WingetRow winget_row(const std::string &package, const Environment &env) {
    static const std::regex version(R"(^\s+(\d+(?:\.\d+){0,3})\b)");
    // winget puts some portable packages (Cemu) in its list and still answers
    // "no installed package" when asked for that id with --exact.
    for (const bool exact : {true, false}) {
        auto command = winget_list(package);
        if (!exact) command.erase(std::find(command.begin(), command.end(), "--exact"));
        for (const auto &line : ask(command, env, 120).lines) {
            const auto at = lower(line).rfind(lower(package));
            if (at == std::string::npos) continue;
            // After the id: the name column may hold a number of its own, and
            // Cemu.Cemu.Experimental is another package.
            const std::string rest = line.substr(at + package.size());
            if (rest.empty() || !std::isspace(static_cast<unsigned char>(rest[0]))) continue;
            std::smatch match;
            return {true, std::regex_search(rest, match, version) ? match[1].str() : std::string(), exact};
        }
    }
    return {};
}

// How a portable package is registered; the one name `winget uninstall` takes
// for a package that --exact does not find.
std::string winget_product_code(const std::string &package) { return package + "_Microsoft.Winget.Source_8wekyb3d8bbwe"; }

const json *winget_method(const InstallHost &host) {
    const auto methods = host.emulator.find("install_methods");
    if (methods == host.emulator.end()) return nullptr;
    for (const auto &method : *methods) {
        if (lower(get_string(method, "type")) == "winget" && applies(host, method)) return &method;
    }
    return nullptr;
}

// winget deletes the folder an archive brought, with whatever is in it. Some
// emulators keep saves there once the user has asked for a portable setup.
void refuse_data_loss(const InstallHost &host, const json &method, const std::string &code) {
    for (const auto &install : host.detected.value("installs", json::array())) {
        std::error_code ec;
        const fs::path folder = fs::weakly_canonical(from_utf8(get_string(install, "path")), ec).parent_path();
        for (const auto &name : string_list(method, "portable_data")) {
            if (folder.empty() || !fs::exists(folder / from_utf8(name), ec)) continue;
            throw DomainError(code, get_string(host.emulator, "name") + " keeps its saves and settings in its own folder here, and winget would delete them: " + to_utf8(folder),
                              "Copy that folder somewhere safe, then use winget yourself.");
        }
    }
}

struct Release {
    json data;
    std::string problem;
};

// The newest of a repository's releases, test builds included, with an asset
// that matches `asset`.
json newest_with_asset(const json &releases, const std::string &asset) {
    const std::regex wanted(asset);
    for (const auto &release : releases) {
        if (!release.is_object() || get_bool(release, "draft")) continue;
        for (const auto &item : release.value("assets", json::array())) {
            if (std::regex_search(get_string(item, "name"), wanted)) return release;
        }
    }
    return nullptr;
}

// The repository's newest release, kept for five minutes: GitHub allows few
// anonymous requests an hour. With `asset`, test builds count too: GitHub's
// "latest" leaves them out.
Release latest_release(const std::string &repo, const Environment &env, const std::string &asset = {}) {
    static std::mutex mutex;
    static std::map<std::string, std::pair<std::chrono::steady_clock::time_point, Release>> cache;
    const std::string override_base = env_value("EMULIBRARY_GITHUB_API");
    const std::string url = (override_base.empty() ? "https://api.github.com" : override_base) + "/repos/" + repo +
                            (asset.empty() ? "/releases/latest" : "/releases?per_page=10");
    const std::string key = url + " " + asset;
    const auto now = std::chrono::steady_clock::now();
    {
        std::lock_guard<std::mutex> lock(mutex);
        const auto found = cache.find(key);
        if (found != cache.end() && now - found->second.first < std::chrono::minutes(5)) return found->second.second;
    }
    std::vector<std::string> headers = {"Accept: application/vnd.github+json"};
    for (const char *name : {"GITHUB_TOKEN", "GH_TOKEN"}) {
        const std::string token = env_value(name);
        if (token.empty()) continue;
        headers.push_back("Authorization: Bearer " + token);
        break;
    }
    const HttpResponse answer = http_get(url, headers, env, 20);
    Release release;
    if (answer.status == 0) release.problem = answer.error;
    else if (answer.status == 403 || answer.status == 429) release.problem = "GitHub rate-limited the release check";
    else if (answer.status != 200) release.problem = "GitHub answered " + std::to_string(answer.status) + " for " + repo;
    else {
        release.data = json::parse(answer.body, nullptr, false);
        if (!asset.empty() && release.data.is_array()) {
            release.data = newest_with_asset(release.data, asset);
            if (release.data.is_null()) release.problem = "None of " + repo + "'s newest releases has a build for this system";
        } else if (!release.data.is_object()) release = {nullptr, "GitHub's answer for " + repo + " was not readable"};
    }
    std::lock_guard<std::mutex> lock(mutex);
    cache[key] = {now, release};
    return release;
}

InstallPlan refused(InstallPlan plan, const std::string &reason, const std::string &remediation = {}) {
    plan.applicable = false;
    plan.reason = reason;
    plan.remediation = remediation;
    plan.steps.clear();
    return plan;
}

std::string remote_scope(const std::string &scope) { return scope == "system" ? "system" : "user"; }

std::string system_manager(const json &method, const InstallHost &host) {
    std::string manager = get_string(method, "manager");
    for (const char *name : {"pacman", "apt-get", "dnf", "zypper", "brew"}) {
        if (manager.empty() && !find_program(name, host.env).empty()) manager = name;
    }
    return manager;
}

bool is_root() {
#if defined(_WIN32)
    return false;
#else
    return ::geteuid() == 0;
#endif
}

// Whether the desktop can ask for an administrator's password: pkexec needs a
// session with something to show the question in.
bool desktop_asks(const InstallHost &host) {
    if (host.family != "linux" || find_program("pkexec", host.env).empty()) return false;
    const auto set = [&](const char *name) {
        const auto found = host.env.find(name);
        return found != host.env.end() && !found->second.empty();
    };
    return set("WAYLAND_DISPLAY") || set("DISPLAY");
}

// What to put before a command that needs administrator rights, or nothing
// when this process has no way to get them.
std::optional<std::vector<std::string>> admin_prefix(const InstallHost &host, bool allow_sudo) {
    if (is_root()) return std::vector<std::string>{};
    if (allow_sudo && ask({"sudo", "-n", "true"}, host.env, 4).ok()) return words({"sudo", "-n"});
    if (desktop_asks(host)) return words({"pkexec"});
    return std::nullopt;
}

// A new system updates itself in the background, and apt gives up at once when
// something else holds its lock. Its package list may also be older than the
// server's files; an apt too old for APT::Update ignores that.
std::vector<std::string> manager_install(const std::string &manager, const std::vector<std::string> &packages) {
    std::vector<std::string> out;
    if (manager == "pacman") out = {"pacman", "-S", "--noconfirm", "--needed"};
    else if (manager == "apt-get" || manager == "apt") {
        out = {manager, "-o", "APT::Update=true", "-o", "DPkg::Lock::Timeout=600", "install", "-y"};
    }
    else if (manager == "dnf") out = {"dnf", "install", "-y"};
    else if (manager == "zypper") out = {"zypper", "--non-interactive", "install"};
    else if (manager == "brew") out = {"brew", "install"};
    if (!out.empty()) out.insert(out.end(), packages.begin(), packages.end());
    return out;
}

// The package manager that can add what a Linux lacks; none on a system that
// takes no packages.
std::string setup_manager(const InstallHost &host) {
    if (host.family != "linux" || !read_only_system(host.distro).empty()) return {};
    const std::string manager = system_manager(json::object(), host);
    return manager == "brew" ? std::string() : manager;
}

// The distribution's own Flatpak package, for a system that comes without it,
// as Ubuntu does. Empty where a package cannot be installed.
std::vector<std::string> flatpak_package(const InstallHost &host) {
    const std::string manager = setup_manager(host);
    return manager.empty() ? std::vector<std::string>{} : manager_install(manager, {"flatpak"});
}

bool has_library(const std::string &name) {
    const std::string replaced = env_value("EMULIBRARY_LIBRARY_DIRS");  // tests name their own
    std::vector<std::string> folders = {"/usr/lib/x86_64-linux-gnu", "/usr/lib/aarch64-linux-gnu", "/usr/lib64", "/usr/lib", "/usr/local/lib"};
    if (!replaced.empty()) folders = {replaced};
    std::error_code ec;
    return std::any_of(folders.begin(), folders.end(), [&](const std::string &folder) { return fs::exists(fs::path(folder) / name, ec); });
}

// The system libraries a method's AppImage expects and this Linux lacks: it
// would install, and then never start.
std::vector<std::string> missing_libraries(const InstallHost &host, const json &method) {
    std::vector<std::string> out;
    if (host.family != "linux") return out;
    for (const auto &name : string_list(method, "needs")) if (!has_library(name)) out.push_back(name);
    return out;
}

// The package that brings a library. Names differ, and between versions of one
// distribution too: the first is the newest.
std::vector<std::string> library_package(const std::string &library, const std::string &manager) {
    static const std::map<std::string, std::map<std::string, std::vector<std::string>>> known = {
        {"libOpenGL.so.0", {{"apt-get", {"libopengl0"}}, {"dnf", {"libglvnd-opengl"}}, {"pacman", {"libglvnd"}}, {"zypper", {"libglvnd"}}}},
        {"libfuse.so.2", {{"apt-get", {"libfuse2t64", "libfuse2"}}, {"dnf", {"fuse-libs"}}, {"pacman", {"fuse2"}}, {"zypper", {"libfuse2"}}}},
    };
    const auto found = known.find(library);
    if (found == known.end() || !found->second.count(manager)) return {};
    return found->second.at(manager);
}

InstallPlan flatpak_plan(InstallPlan plan, const json &method, const InstallHost &host, bool allow_sudo) {
    const std::string app = get_string(method, "app_id");
    if (app.empty()) return refused(plan, "FLATPAK_APP_ID_MISSING", "Fix the catalogue entry.");
    if (find_program("flatpak", host.env).empty()) {
        plan.notes = {"Flatpak is the recommended Linux install path because it is distro-independent."};
        std::vector<std::string> command = flatpak_package(host);
        const auto prefix = command.empty() ? std::nullopt : admin_prefix(host, allow_sudo);
        if (!prefix) {
            return refused(plan, "FLATPAK_NOT_AVAILABLE", command.empty() ? "Install Flatpak first, then retry."
                           : "Run `sudo " + command.front() + " install flatpak` in a terminal, then retry.");
        }
        const std::string manager = command.front();
        command.insert(command.begin(), prefix->begin(), prefix->end());
        plan.steps.push_back({"setup-flatpak", "preflight", "Install Flatpak using " + manager, command, 1800, true});
        plan.warnings.push_back("Flatpak is not installed; the plan installs it first, which needs an administrator's password");
    }
    plan.scope = remote_scope(plan.scope);
    const std::string remote = get_string(method, "remote", "flathub");
    for (const auto &install : host.detected.value("installs", json::array())) {
        if (get_string(install, "kind") == "flatpak" && get_string(install, "app_id") == app) plan.already_installed = true;
    }
    if (!plan.already_installed) {
        // Remotes belong to one installation, so ask about the one used here.
        const RunResult remotes = ask({"flatpak", "remotes", "--" + plan.scope, "--columns=name"}, host.env, 20);
        const bool known = std::any_of(remotes.lines.begin(), remotes.lines.end(),
                                       [&](const std::string &line) { return trim(line) == remote; });
        if (!known) {
            if (remote != "flathub") {
                return refused(plan, "FLATPAK_REMOTE_MISSING", "Add the Flatpak remote `" + remote + "`, then retry.");
            }
            plan.steps.push_back({"ensure-remote", "preflight", "Add the " + remote + " remote for the " + plan.scope + " installation",
                                  {"flatpak", "remote-add", "--" + plan.scope, "--if-not-exists", remote,
                                   "https://flathub.org/repo/flathub.flatpakrepo"}, 300});
            plan.warnings.push_back("flathub is not configured for " + plan.scope + " installs; the plan adds it first");
        }
        plan.steps.push_back({"install", "installing", "Install " + app + " from Flathub",
                              {"flatpak", "install", "--" + plan.scope, "--noninteractive", remote, app}, 7200,
                              plan.scope == "system"});
        if (plan.scope == "system") plan.warnings.push_back("a system-scope Flatpak may need authorization");
    }
    plan.steps.push_back({"verify", "verifying", "Verify that " + app + " is installed", {"flatpak", "info", app}, 60});
    plan.notes = {"User-scope Flatpak installs require no sudo and are the default."};
    plan.provider = {{"app_id", app}, {"remote", remote}};
    return plan;
}

bool package_known(const std::string &manager, const std::string &package, const Environment &env) {
    std::vector<std::string> command;
    if (manager == "pacman") command = {"pacman", "-Si", package};
    if (manager == "apt-get" || manager == "apt") command = {"apt-cache", "show", package};
    if (manager == "dnf") command = {"dnf", "info", "-q", package};
    if (manager == "zypper") command = {"zypper", "--non-interactive", "info", package};
    if (manager == "brew") command = {"brew", "info", package};
    return !command.empty() && ask(command, env, 12).ok();
}

InstallPlan system_plan(InstallPlan plan, const json &method, const InstallHost &host, bool allow_sudo) {
    plan.scope = "system";
    const std::string read_only = read_only_system(host.distro);
    if (!read_only.empty()) return refused(plan, "SYSTEM_READ_ONLY", read_only);
    const std::string package = package_for(method, host);
    if (package.empty()) return refused(plan, "PACKAGE_NAME_MISSING", "No package name is registered for " + host.distro + ".");
    const std::string manager = system_manager(method, host);
    if (manager.empty()) {
        return refused(plan, "PACKAGE_MANAGER_NOT_AVAILABLE",
                       host.family == "macos" ? "Install Homebrew from https://brew.sh first, then retry." : "");
    }
    if (!package_known(manager, package, host.env)) {
        return refused(plan, "PACKAGE_NOT_FOUND", "`" + package + "` is not available from " + manager +
                       (host.family == "macos" ? "." : " on this distro/version. Use the Flatpak method instead."));
    }
    std::vector<std::string> install, verify;
    install = manager_install(manager, {package});
    if (install.empty()) throw DomainError("PACKAGE_MANAGER_UNSUPPORTED", "unsupported package manager " + manager);
    if (manager == "pacman") verify = {"pacman", "-Q", package};
    else if (manager == "apt-get" || manager == "apt") verify = {"dpkg", "-s", package};
    else if (manager == "brew") verify = {"brew", "list", package};
    else verify = {"rpm", "-q", package};
    if (manager != "brew") {  // Homebrew refuses to run as root
        const auto prefix = admin_prefix(host, allow_sudo);
        if (!prefix) {
            return refused(plan, "NEEDS_SUDO", "Run `sudo " + manager + " install " + package + "` manually, or use the Flatpak method.");
        }
        install.insert(install.begin(), prefix->begin(), prefix->end());
    }
    plan.steps = {{"install", "installing", "Install " + package + " using " + manager, install, 1800, manager != "brew"},
                  {"verify", "verifying", "Verify " + package + " is installed", verify, 60}};
    if (manager != "brew") plan.notes = {"Native distro packages are distro/version-specific; Flatpak is preferred for portability."};
    plan.provider = {{"manager", manager}, {"package", package}};
    return plan;
}

InstallPlan winget_plan(InstallPlan plan, const json &method, const InstallHost &host) {
    const std::string package = package_for(method, host);
    if (package.empty()) return refused(plan, "WINGET_PACKAGE_ID_MISSING", "Add the winget package id to the catalogue entry.");
    if (find_program("winget", host.env).empty()) {
        plan.notes = {"winget ships with Windows 11 through the App Installer package."};
        return refused(plan, "WINGET_NOT_AVAILABLE", "Install App Installer (winget) from the Microsoft Store, then retry.");
    }
    const WingetRow row = winget_row(package, host.env);
    plan.already_installed = row.installed;
    if (!row.installed) {
        auto command = words({"winget", "install", "--id", package, "--exact", "--silent", "--accept-package-agreements",
                              "--accept-source-agreements", "--disable-interactivity"});
        const std::string location = get_string(method, "location");
        if (const auto folder = location.empty() ? std::nullopt : host.expand(location)) {
            // A portable-zip manifest installs nothing without a location.
            plan.provider["location"] = to_utf8(*folder);
            command.insert(command.end(), {"--location", to_utf8(*folder)});
        }
        const std::string installer = get_string(method, "installer_type");
        if (!installer.empty()) command.insert(command.end(), {"--installer-type", installer});
        plan.steps.push_back({"install", "installing", "Install " + package + " with winget", command, 3600});
    }
    plan.steps.push_back({"verify", "verifying", "Verify that " + package + " is installed", winget_list(package), 180});
    plan.notes = {"winget installs user-scope builds where the package allows it; "
                  "an installer that needs elevation reports INSTALL_NEEDS_ELEVATION."};
    plan.provider["package_id"] = package;
    plan.provider["version"] = text_or_null(row.version);
    // MAME's package only unpacks: winget never lists it, but its program is there.
    plan.provider["binaries"] = json::array();
    for (const auto &binary : string_list(host.emulator, "binaries_windows")) {
        if (const auto path = host.expand(binary)) plan.provider["binaries"].push_back(to_utf8(*path));
    }
    return plan;
}

// The file a method installs. The hash comes from the catalogue or from
// GitHub's asset digest: no hash, no install.
struct Download {
    std::string url, sha256, asset, version, note;
    bool pinned = false;
    std::string reason, remediation;  // set when there is nothing to install
};

Download find_download(const json &method, const InstallHost &host) {
    Download out;
    out.url = get_string(method, "url");
    out.sha256 = lower(get_string(method, "sha256"));
    const std::string repo = get_string(method, "repo"), pattern = get_string(method, "asset");
    const auto none = [&](const std::string &reason, const std::string &remediation) {
        out.reason = reason;
        out.remediation = remediation;
        return out;
    };
    out.pinned = !out.url.empty() && !out.sha256.empty();
    if (out.pinned) {
        out.asset = file_component(out.url.substr(0, out.url.find_first_of("?#")), "archive.bin");
        out.note = "Installs from " + out.url + " (pinned SHA-256).";
        return out;
    }
    if (repo.empty() || pattern.empty()) {
        return none("PORTABLE_SPEC_INCOMPLETE", "Add repo+asset or url+sha256 to the catalogue entry.");
    }
    const Release release = latest_release(repo, host.env, get_bool(method, "prerelease") ? pattern : std::string());
    if (!release.data.is_object()) return none("RELEASE_FEED_UNAVAILABLE", release.problem);
    out.version = get_string(release.data, "tag_name");
    const std::regex wanted(pattern);
    for (const auto &item : release.data.value("assets", json::array())) {
        const std::string name = get_string(item, "name");
        if (!std::regex_search(name, wanted)) continue;
        const std::string digest = lower(get_string(item, "digest"));
        out.asset = file_component(name, "archive.bin");
        out.url = get_string(item, "browser_download_url");
        out.sha256 = starts_with(digest, "sha256:") ? digest.substr(7) : std::string();
        break;
    }
    if (out.asset.empty()) {
        return none("RELEASE_ASSET_MISSING", "The latest release (" + out.version + ") publishes no matching archive.");
    }
    if (out.sha256.empty()) {
        return none("UNVERIFIED_DOWNLOAD_REFUSED",
                    "The release publishes no SHA-256 for this asset; emulibrary will not install it.");
    }
    out.note = "Installs from " + repo + " release " + out.version + ".";
    return out;
}

// An AppImage from a pinned URL, or from the emulator's own newest release.
InstallPlan appimage_plan(InstallPlan plan, const json &method, const InstallHost &host, bool allow_sudo) {
    const bool released = !get_string(method, "repo").empty();
    if (!released && get_string(method, "url").empty()) return refused(plan, "APPIMAGE_URL_MISSING");
    if (!released && get_string(method, "sha256").empty()) {
        return refused(plan, "UNVERIFIED_DOWNLOAD_REFUSED",
                       "Add a SHA-256 checksum to the catalogue entry; emulibrary refuses unverified downloads.");
    }
    const Download file = find_download(method, host);
    if (!file.reason.empty()) return refused(plan, file.reason, file.remediation);
    const std::string name = file_component(get_string(method, "binary_name", file.asset), plan.emulator + ".AppImage");
    const std::string target = to_utf8(host.data_home / "emulibrary" / "appimages" / plan.emulator / from_utf8(name));
    plan.steps = {{"download", "downloading", "Download " + file.url, {}, 1800},
                  {"verify", "verifying", "Verify the SHA-256 checksum", {}, 60},
                  {"install", "installing", "Install the AppImage at " + target, {}, 60}};
    if (released) plan.notes = {file.note};
    plan.provider = {{"url", file.url}, {"sha256", file.sha256}, {"destination", target}, {"own_folder", true}};
    const auto missing = missing_libraries(host, method);
    if (missing.empty()) return plan;
    const std::string manager = setup_manager(host);
    std::vector<std::string> packages;
    std::string names;
    for (const auto &library : missing) {
        const auto choices = library_package(library, manager);
        if (choices.empty()) continue;
        const auto offered = std::find_if(choices.begin(), choices.end(), [&](const std::string &name) { return package_known(manager, name, host.env); });
        packages.push_back(offered == choices.end() ? choices.front() : *offered);
        names += (names.empty() ? "" : " and ") + packages.back();
    }
    const auto prefix = packages.size() == missing.size() ? admin_prefix(host, allow_sudo) : std::nullopt;
    if (!prefix) {
        // Only a warning: a library can be where this did not look.
        for (const auto &library : missing) plan.warnings.push_back(plan.name + " needs " + library + ", which was not found on this system");
        return plan;
    }
    auto command = manager_install(manager, packages);
    command.insert(command.begin(), prefix->begin(), prefix->end());
    plan.steps.insert(plan.steps.begin(), {"setup-libraries", "preflight", "Install " + names + " using " + manager, command, 1800, true});
    plan.warnings.push_back(plan.name + " needs " + names + ", which the plan installs first with an administrator's password");
    return plan;
}

// One emulator from its own release archive, into a folder EmuLibrary owns.
InstallPlan portable_plan(InstallPlan plan, const json &method, const InstallHost &host) {
    const std::string dest = get_string(method, "dest");
    if (dest.empty()) return refused(plan, "PORTABLE_SPEC_INCOMPLETE", "Add dest to the catalogue entry.");
    const Download file = find_download(method, host);
    if (!file.reason.empty()) return refused(plan, file.reason, file.remediation);
    const auto folder = host.expand(dest);
    if (!folder) return refused(plan, "DEST_UNRESOLVED", "Unresolved path variables in " + dest);
    const auto binaries = string_list(method, "binaries");
    std::error_code ec;
    for (const auto &name : binaries) if (fs::is_regular_file(*folder / from_utf8(name), ec)) plan.already_installed = true;
    if (!plan.already_installed) {
        plan.steps = {{"download", "downloading", "Download " + file.asset, {}, 3600},
                      {"verify", "verifying", file.pinned ? "Verify the pinned SHA-256" : "Verify the published SHA-256", {}, 120},
                      {"extract", "installing", "Unpack " + file.asset + " into " + to_utf8(*folder), {}, 600}};
    }
    plan.steps.push_back({"verify-binary", "verifying", "Verify the emulator executable is in place", {}, 60});
    plan.notes = {file.note};
    plan.provider = {{"url", file.url}, {"sha256", file.sha256}, {"dest", to_utf8(*folder)}, {"binaries", binaries},
                     {"asset", file.asset}, {"version", text_or_null(file.version)}};
    return plan;
}

// A Mac app from its own release: a disk image or an archive, into the user's
// own Applications folder, which needs no administrator.
InstallPlan mac_app_plan(InstallPlan plan, const json &method, const InstallHost &host) {
    plan.scope = "user";
    const auto apps = string_list(host.emulator, "apps_macos");
    if (apps.empty()) return refused(plan, "MAC_APP_NAME_MISSING", "Add apps_macos to the catalogue entry.");
    plan.already_installed = !host.detected.value("installs", json::array()).empty();
    if (plan.already_installed) return plan;
    const Download file = find_download(method, host);
    if (!file.reason.empty()) return refused(plan, file.reason, file.remediation);
    const std::string folder = to_utf8(host.home / "Applications");
    plan.steps = {{"download", "downloading", "Download " + file.asset, {}, 3600},
                  {"verify", "verifying", file.pinned ? "Verify the pinned SHA-256" : "Verify the published SHA-256", {}, 120},
                  {"extract", "installing", "Copy " + plan.name + " from " + file.asset + " into " + folder, {}, 600}};
    plan.notes = string_list(method, "notes");
    plan.notes.insert(plan.notes.begin(), file.note);
    plan.provider = {{"url", file.url}, {"sha256", file.sha256}, {"dest", folder}, {"apps", apps},
                     {"asset", file.asset}, {"version", text_or_null(file.version)}};
    return plan;
}

InstallPlan method_plan(const InstallHost &host, const json &method, const std::string &scope, bool allow_sudo) {
    InstallPlan plan;
    plan.emulator = get_string(host.emulator, "id");
    plan.name = get_string(host.emulator, "name", plan.emulator);
    plan.type = lower(get_string(method, "type"));
    plan.method = get_string(method, "id", plan.type);
    plan.scope = scope.empty() ? "user" : scope;
    plan.env = host.env;
    if (!applies(host, method)) {
        return refused(plan, "OS_NOT_SUPPORTED", "This method does not apply to " + host.canonical + ".");
    }
    const std::string support = get_string(method, "runtime_support", "supported");
    if (support == "planned") {
        return refused(plan, "OS_NOT_SUPPORTED_YET", "Runtime installation support for this OS is planned; "
                       "emulibrary will not run unverified installers.");
    }
    if (support == "manual" || plan.type == "manual") {
        const std::string source = get_string(method, "source");
        plan.type = "manual";
        plan.notes = string_list(method, "notes");
        if (!source.empty()) plan.provider = {{"source", source}};
        return refused(plan, "MANUAL_INSTALL_REQUIRED", "Install this emulator manually; emulibrary detects it afterwards." +
                       (source.empty() ? std::string() : " Get it from " + source));
    }
    if (scope.empty()) plan.scope = get_string(method, "scope", "user");
    if (plan.type == "flatpak") return flatpak_plan(plan, method, host, allow_sudo);
    if (plan.type == "system") return system_plan(plan, method, host, allow_sudo);
    if (plan.type == "winget") return winget_plan(plan, method, host);
    if (plan.type == "portable_zip") return portable_plan(plan, method, host);
    if (plan.type == "mac_app") return mac_app_plan(plan, method, host);
    plan.scope = "user";
    if (plan.type == "appimage") return appimage_plan(plan, method, host, allow_sudo);
    return refused(plan, "PROVIDER_NOT_IMPLEMENTED", "No provider is registered for this method.");
}

int method_order(const json &method) {
    static const std::vector<std::string> order = {"flatpak", "system", "winget", "portable_zip", "mac_app", "appimage", "manual", "brew"};
    return static_cast<int>(std::find(order.begin(), order.end(), lower(get_string(method, "type"))) - order.begin());
}

// `flatpak list` with each app's real installation: the catalogue's scope says
// where an install would go, not where this one is.
std::string flatpak_scope(const std::string &app, const Environment &env) {
    for (const auto &line : ask({"flatpak", "list", "--app", "--columns=application,installation"}, env, 30).lines) {
        std::istringstream fields(line);
        std::string name, scope;
        if (fields >> name >> scope && name == app) return lower(scope);
    }
    return {};
}

bool inside(const fs::path &path, const fs::path &root) {
    if (root.empty()) return false;
    std::error_code ec;
    const fs::path relative = fs::weakly_canonical(path, ec).lexically_relative(fs::weakly_canonical(root, ec));
    return !relative.empty() && *relative.begin() != ".." && relative != ".";
}

// Unpack with libarchive's tar, which refuses paths that leave the folder.
// With `only`, a pattern, just the entries it matches where the tool can.
void extract(const fs::path &archive, const fs::path &dest, const Environment &env, const std::function<bool()> &cancelled,
             const std::string &only = {}) {
    RunOptions options;
    options.timeout_seconds = 1800;
    options.cancelled = cancelled;
    const std::string from = to_utf8(archive), to = to_utf8(dest), name = lower(from);
    std::vector<std::string> command;
#if defined(_WIN32)
    // By its full path: Git puts a GNU tar on PATH, which reads neither zip nor 7z.
    const std::string root = env_value("SystemRoot");
    command = {(root.empty() ? std::string("C:\\Windows") : root) + "\\System32\\tar.exe", "-xf", from, "-C", to};
    if (!only.empty()) command.push_back(only);
#else
    if (!find_program("bsdtar", env).empty()) {
        command = {"bsdtar", "-xf", from, "-C", to};
        if (!only.empty()) command.push_back(only);
    }
    else if (ends_with(name, ".zip")) command = {"unzip", "-q", "-o", from, "-d", to};
    else if (ends_with(name, ".7z")) command = {"7z", "x", "-y", "-o" + to, from};
    else command = {"tar", "-xf", from, "-C", to};
#endif
    const RunResult result = run_program(command, env, options);
    if (result.state == RunState::cancelled) throw DomainError("INSTALL_CANCELLED", "installation was cancelled");
    if (result.state == RunState::not_started) {
        throw DomainError("EXTRACTOR_MISSING", "this archive needs " + command[0] + ", which is not installed");
    }
    if (!result.ok()) throw DomainError("EXTRACT_FAILED", trim(result.text()).substr(0, 300));
}

// A release archive wraps everything in a folder; the catalogue's paths point
// at <dest>/<binary>, so what surrounds the binary moves up.
std::optional<fs::path> promote(const fs::path &dest, const std::vector<std::string> &binaries) {
    std::error_code ec;
    for (const auto &name : binaries) if (fs::is_regular_file(dest / from_utf8(name), ec)) return dest / from_utf8(name);
    for (const auto &name : binaries) {
        std::vector<fs::path> found;
        for (const auto &entry : fs::recursive_directory_iterator(dest, fs::directory_options::skip_permission_denied)) {
            if (entry.is_regular_file(ec) && entry.path().filename() == from_utf8(name)) found.push_back(entry.path());
        }
        if (found.empty()) continue;
        const fs::path holder = std::min_element(found.begin(), found.end())->parent_path();
        // Moved aside first: the folder may hold an entry with its own name.
        const fs::path aside = dest / ".emulibrary-unpacked";
        fs::remove_all(aside, ec);
        fs::rename(holder, aside);
        for (const auto &entry : fs::directory_iterator(aside)) {
            const fs::path target = dest / entry.path().filename();
            fs::remove_all(target, ec);
            fs::rename(entry.path(), target);
        }
        fs::remove_all(aside, ec);
        for (fs::path stale = holder.parent_path(); inside(stale, dest) && fs::is_empty(stale, ec); stale = stale.parent_path()) {
            fs::remove(stale, ec);
        }
        return dest / from_utf8(name);
    }
    return std::nullopt;
}

// The app a release holds, wherever its archive puts it.
std::optional<fs::path> find_app(const fs::path &root, const std::vector<std::string> &patterns) {
    std::vector<fs::path> found;
    std::error_code ec;
    for (fs::recursive_directory_iterator it(root, fs::directory_options::skip_permission_denied, ec), end; !ec && it != end; it.increment(ec)) {
        std::error_code entry_ec;
        // A disk image's link to /Applications leads to the host's own apps.
        if (it->is_symlink(entry_ec) || !it->is_directory(entry_ec)) continue;
        if (lower(it->path().extension().string()) != ".app") {
            if (it.depth() >= 3) it.disable_recursion_pending();
            continue;
        }
        it.disable_recursion_pending();
        const std::string name = to_utf8(it->path().filename());
        if (std::any_of(patterns.begin(), patterns.end(), [&](const std::string &pattern) { return glob_match(name, pattern); })) {
            found.push_back(it->path());
        }
    }
    if (found.empty()) return std::nullopt;
    return *std::min_element(found.begin(), found.end());
}

// Copies the app out of a downloaded disk image or archive into `work`. Apple's
// own tools keep the links, permissions and signature a bundle needs.
fs::path unpack_app(const fs::path &archive, const fs::path &work, const std::vector<std::string> &patterns,
                    const Environment &env, const std::function<bool()> &cancelled) {
    RunOptions options;
    options.timeout_seconds = 600;
    options.cancelled = cancelled;
    const auto run = [&](const std::vector<std::string> &command, const std::string &code) {
        const RunResult result = run_program(command, env, options);
        if (result.state == RunState::cancelled) throw DomainError("INSTALL_CANCELLED", "installation was cancelled");
        if (!result.ok()) {
            const std::string detail = trim(result.text());
            throw DomainError(code, detail.empty() ? command[0] + " failed" : detail.substr(0, 300));
        }
    };
    const DomainError missing("INSTALL_VERIFY_FAILED", "the download did not hold the expected app",
                              "The release layout changed; update the catalogue entry.");
    const std::string from = to_utf8(archive), name = lower(from);
    const fs::path unpacked = work / "unpacked";
    fs::create_directories(unpacked);
    if (!ends_with(name, ".dmg")) {
        if (ends_with(name, ".zip")) run({"ditto", "-x", "-k", from, to_utf8(unpacked)}, "EXTRACT_FAILED");
        else extract(archive, unpacked, env, cancelled);
        const auto app = find_app(unpacked, patterns);
        if (!app) throw missing;
        return *app;
    }
    const fs::path volume = work / "volume";
    fs::create_directories(volume);
    options.input = "Y\n";  // an image may ask to agree to its licence first
    run({"hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", to_utf8(volume), from}, "DISK_IMAGE_FAILED");
    options.input.clear();
    struct Detach {
        std::string volume;
        const Environment &env;
        ~Detach() { ask({"hdiutil", "detach", "-force", volume}, env, 60); }
    } const detach{to_utf8(volume), env};
    std::error_code ec;
    const fs::directory_iterator readable(volume, ec);
    if (ec) {
        throw DomainError("DISK_IMAGE_BLOCKED", "macOS did not allow the disk image to be read",
                          "In System Settings, Privacy & Security, Files & Folders, allow removable volumes for this app, then retry.");
    }
    const auto app = find_app(volume, patterns);
    if (!app) throw missing;
    const fs::path copy = unpacked / app->filename();
    run({"ditto", to_utf8(*app), to_utf8(copy)}, "EXTRACT_FAILED");
    return copy;
}

int process_id() {
#if defined(_WIN32)
    return static_cast<int>(GetCurrentProcessId());
#else
    return static_cast<int>(::getpid());
#endif
}

bool process_alive(int pid) {
    if (pid <= 0) return false;
#if defined(_WIN32)
    const HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, static_cast<DWORD>(pid));
    DWORD code = 0;
    const bool alive = process && GetExitCodeProcess(process, &code) && code == STILL_ACTIVE;
    if (process) CloseHandle(process);
    return alive;
#else
    return ::kill(pid, 0) == 0 || errno == EPERM;
#endif
}

// What a caller sees; the owner's pid is only for the file.
json public_job(const json &data) {
    json out = data;
    out.erase("pid");
    return out;
}

std::string tail(const RunResult &result) {
    std::string out;
    for (size_t i = result.lines.size() > 10 ? result.lines.size() - 10 : 0; i < result.lines.size(); ++i) out += result.lines[i] + "\n";
    return out;
}

}  // namespace

json describe_method(const InstallHost &host, json method, bool applicable) {
    const std::string type = lower(get_string(method, "type")), support = get_string(method, "runtime_support", "supported");
    const std::string package = package_for(method, host);
    std::string reason;
    bool admin = false;  // the desktop asks for a password first
    if (!applicable) reason = "OS_NOT_SUPPORTED";
    else if (support == "planned") reason = "OS_NOT_SUPPORTED_YET";
    else if (support == "manual" || type == "manual") reason = "MANUAL_INSTALL_REQUIRED";
    else if (type == "flatpak") {
        if (find_program("flatpak", host.env).empty()) {
            const bool possible = !flatpak_package(host).empty() && (is_root() || desktop_asks(host));
            if (possible) method["setup"] = "flatpak";
            else reason = "FLATPAK_NOT_AVAILABLE";
            admin = possible && !is_root();
        }
    }
    else if (type == "winget") reason = package.empty() ? "WINGET_PACKAGE_ID_MISSING" : find_program("winget", host.env).empty() ? "WINGET_NOT_AVAILABLE" : "";
    else if (type == "appimage") {
        const auto missing = missing_libraries(host, method);
        const std::string manager = missing.empty() ? std::string() : setup_manager(host);
        if (get_string(method, "sha256").empty() && get_string(method, "repo").empty()) reason = "UNVERIFIED_DOWNLOAD_REFUSED";
        else if (!manager.empty() && (is_root() || desktop_asks(host)) &&
                 std::none_of(missing.begin(), missing.end(), [&](const std::string &name) { return library_package(name, manager).empty(); })) {
            method["setup"] = "libraries";
            admin = !is_root();
        }
    }
    else if (type == "system") {
        reason = !read_only_system(host.distro).empty() ? "SYSTEM_READ_ONLY" : package.empty() ? "PACKAGE_NAME_MISSING"
                 : system_manager(method, host).empty() ? "PACKAGE_MANAGER_NOT_AVAILABLE" : "";
        if (reason.empty() && host.family == "linux" && !is_root()) {
            admin = desktop_asks(host);
            if (!admin) reason = "NEEDS_SUDO";
        }
    }
    method["package"] = text_or_null(package);
    method["applicable"] = applicable;
    method["available"] = reason.empty();
    if (admin) method["needs_admin"] = true;
    method["reason"] = text_or_null(reason);
    return method;
}

json InstallPlan::to_json() const {
    json list = json::array();
    for (const auto &step : steps) {
        list.push_back({{"id", step.id}, {"phase", step.phase}, {"description", step.description},
                        {"command", step.command.empty() ? json(nullptr) : json(step.command)},
                        {"command_display", text_or_null(join_command(step.command))},
                        {"requires_root", step.requires_root}, {"timeout", step.timeout}});
    }
    return {{"emulator", emulator}, {"method", method}, {"method_type", type}, {"scope", scope},
            {"applicable", applicable}, {"reason", text_or_null(reason)}, {"already_installed", already_installed},
            {"steps", list}, {"warnings", warnings}, {"notes", notes}, {"remediation", text_or_null(remediation)}};
}

InstallPlan plan_install(const InstallHost &host, const json &payload) {
    const std::string wanted = get_string(payload, "method"), scope = get_string(payload, "scope");
    const bool allow_sudo = get_bool(payload, "allow_sudo");
    const std::string name = get_string(host.emulator, "name", get_string(host.emulator, "id"));
    std::vector<json> methods;
    for (const auto &method : host.emulator.value("install_methods", json::array())) {
        if (!wanted.empty() && get_string(method, "id", get_string(method, "type")) == wanted) {
            return method_plan(host, method, scope, allow_sudo);
        }
        if (applies(host, method)) methods.push_back(method);
    }
    if (!wanted.empty()) throw DomainError("INSTALL_METHOD_NOT_FOUND", name + " has no install method '" + wanted + "'");
    if (methods.empty()) throw DomainError("NO_INSTALL_METHOD", "no install method is registered for " + name + " on " + host.canonical);
    std::stable_sort(methods.begin(), methods.end(), [](const json &left, const json &right) {
        const bool ours = get_bool(left, "preferred"), theirs = get_bool(right, "preferred");
        if (ours != theirs) return ours;
        const int a = method_order(left), b = method_order(right);
        return a != b ? a < b : get_string(left, "id") < get_string(right, "id");
    });
    // The first that can run; else the first one's reason, the preferred way.
    std::optional<InstallPlan> first;
    for (const auto &method : methods) {
        InstallPlan plan = method_plan(host, method, scope, allow_sudo);
        if (plan.applicable) return plan;
        if (!first) first = std::move(plan);
    }
    return *first;
}

InstallPlan plan_update(const InstallHost &host, const json &payload) {
    const std::string kind = lower(get_string(payload, "kind")), version = get_string(payload, "version");
    InstallPlan plan;
    plan.emulator = get_string(host.emulator, "id");
    plan.name = get_string(host.emulator, "name", plan.emulator);
    plan.method = kind + "-update";
    plan.type = kind;
    plan.env = host.env;
    const json installs = host.detected.value("installs", json::array());
    if (kind == "appimage") {
        const std::string url = get_string(payload, "url"), sha256 = lower(trim(get_string(payload, "sha256")));
        const fs::path target = from_utf8(get_string(payload, "path"));
        if (!starts_with(url, "https://") && !starts_with(url, "http://")) {
            throw DomainError("UPDATE_ASSET_MISSING", "This release has no downloadable AppImage.");
        }
        if (!std::regex_match(sha256, std::regex("[0-9a-f]{64}"))) {
            throw DomainError("UPDATE_UNVERIFIABLE", "The release does not publish a SHA-256 for this AppImage, so it will not be downloaded.");
        }
        std::error_code ec;
        if (!target.is_absolute() || !fs::is_regular_file(target, ec)) {
            throw DomainError("EMULATOR_NOT_INSTALLED", to_utf8(target) + " is not an installed file.");
        }
        const bool owned = std::any_of(installs.begin(), installs.end(), [&](const json &item) {
            return get_string(item, "kind") == "appimage" && from_utf8(get_string(item, "path")) == target;
        });
        if (!owned) {
            throw DomainError("UPDATE_NOT_OWNED", to_utf8(target) + " is not an AppImage install EmuLibrary manages for " + plan.name + ".");
        }
        plan.provider = {{"url", url}, {"sha256", sha256}, {"destination", to_utf8(target)}};
        plan.notes = {"Replaces " + to_utf8(target) + " with " + (version.empty() ? "the latest release" : version) +
                      " from the emulator's own channel."};
        return plan;
    }
    if (kind == "flatpak") {
        const std::string app = trim(get_string(payload, "app_id"));
        if (app.empty()) throw DomainError("FLATPAK_APP_ID_MISSING", "This install has no Flatpak app id.");
        const bool installed = std::any_of(installs.begin(), installs.end(), [&](const json &item) {
            return get_string(item, "kind") == "flatpak" && get_string(item, "app_id") == app;
        });
        if (!installed) throw DomainError("EMULATOR_NOT_INSTALLED", plan.name + " is not installed as " + app + ".");
        if (flatpak_scope(app, host.env) == "system") {
            throw DomainError("UPDATE_SYSTEM_MANAGED", "This Flatpak is installed system-wide. Update it from your package manager.");
        }
        plan.steps = {{"update", "installing", "Update " + plan.name + " from Flathub",
                       {"flatpak", "update", "--user", "--noninteractive", app}, 3600},
                      {"verify", "verifying", "Verify " + plan.name, {"flatpak", "info", app}, 120}};
        plan.provider = {{"app_id", app}};
        return plan;
    }
    if (kind == "winget") {
        const std::string package = trim(get_string(payload, "package_id"));
        if (package.empty()) throw DomainError("WINGET_PACKAGE_ID_MISSING", "This install has no winget package id.");
        if (find_program("winget", host.env).empty()) throw DomainError("WINGET_NOT_AVAILABLE", "winget is not installed.");
        const json *method = winget_method(host);
        if (method) refuse_data_loss(host, *method, "UPDATE_WOULD_LOSE_DATA");
        // `install` replaces a package that `upgrade` cannot find with the newest one.
        const WingetRow row = winget_row(package, host.env);
        const std::string verb = row.installed && !row.exact ? "install" : "upgrade";
        plan.steps = {{"update", "installing", "Update " + plan.name + " with winget",
                       {"winget", verb, "--id", package, "--exact", "--silent", "--accept-package-agreements",
                        "--accept-source-agreements", "--disable-interactivity"}, 3600},
                      {"verify", "verifying", "Verify " + package, winget_list(package), 180}};
        plan.provider = {{"package_id", package}};
        return plan;
    }
    throw DomainError("UPDATE_UNSUPPORTED", "an update needs a kind: flatpak, appimage or winget");
}

json uninstall(const InstallHost &host, const json &payload) {
    const std::string id = get_string(host.emulator, "id"), name = get_string(host.emulator, "name", id);
    const std::string kind = get_string(payload, "kind");
    const bool dry_run = get_bool(payload, "dry_run", true);
    const json installs = host.detected.value("installs", json::array());
    json target = nullptr;
    for (const auto &item : installs) {
        const std::string found = get_string(item, "kind");
        if (target.is_null() && (found == "flatpak" || found == "appimage" || get_bool(item, "removable")) &&
            (kind.empty() || kind == found)) target = item;
    }
    if (target.is_null()) {
        if (installs.empty()) throw DomainError("EMULATOR_NOT_INSTALLED", name + " is not installed.");
        throw DomainError("UNINSTALL_SYSTEM_MANAGED", name + " is managed by the system package manager or another installer.");
    }
    json action = {{"emulator", id}, {"name", name}, {"kind", target["kind"]}, {"app_id", nullptr}, {"path", nullptr},
                   {"command", nullptr}, {"dry_run", dry_run}, {"deletes_user_data", false}};
    if (target["kind"] == "flatpak") {
        const std::string app = get_string(target, "app_id");
        if (flatpak_scope(app, host.env) == "system") {
            throw DomainError("UNINSTALL_SYSTEM_MANAGED", "This Flatpak is installed system-wide. Only user-scoped apps are removed from here.");
        }
        const auto command = words({"flatpak", "uninstall", "--user", "--noninteractive", app});
        action["app_id"] = app;
        action["command"] = command;
        if (dry_run) return action;
        const RunResult result = ask(command, host.env, 300);
        if (!result.ok()) {
            const std::string detail = trim(tail(result));
            throw DomainError("FLATPAK_UNINSTALL_FAILED", detail.empty() ? "flatpak exited " + std::to_string(result.code) : detail);
        }
        action["output"] = trim(tail(result));
    } else if (get_string(target, "manager") == "winget") {
        const json *method = winget_method(host);
        const std::string package = method ? package_for(*method, host) : std::string();
        const WingetRow row = package.empty() ? WingetRow{} : winget_row(package, host.env);
        if (!row.installed) {
            throw DomainError("UNINSTALL_SYSTEM_MANAGED", "winget does not know this copy of " + name + ".",
                              "Remove it in Windows Settings, Apps, or delete its folder.");
        }
        refuse_data_loss(host, *method, "UNINSTALL_WOULD_LOSE_DATA");
        auto command = words({"winget", "uninstall"});
        if (row.exact) command.insert(command.end(), {"--id", package, "--exact"});
        else command.insert(command.end(), {"--product-code", winget_product_code(package)});
        command.insert(command.end(), {"--silent", "--accept-source-agreements", "--disable-interactivity"});
        const fs::path program = from_utf8(get_string(target, "path"));
        action["package"] = package;
        action["path"] = to_utf8(program);
        action["command"] = command;
        if (dry_run) return action;
        const RunResult result = ask(command, host.env, 900);
        // An uninstaller can finish after winget has answered: the program
        // being gone is the evidence, not the exit code.
        std::error_code ec;
        const auto there = [&] { return fs::exists(fs::symlink_status(program, ec)); };
        for (int i = 0; i < (result.ok() ? 60 : 0) && there(); ++i) std::this_thread::sleep_for(std::chrono::milliseconds(500));
        if (there()) {
            const std::string detail = trim(tail(result));
            throw DomainError("UNINSTALL_FAILED", name + " is still installed" + (detail.empty() || result.ok() ? "." : ": " + detail),
                              "Close " + name + " and allow the change if Windows asks, or remove it in Windows Settings, Apps.");
        }
        action["output"] = trim(tail(result));
    } else if (get_bool(target, "removable")) {
        // A Mac app keeps its games' saves and settings in ~/Library, not here.
        std::error_code ec;
        const fs::path bundle = fs::weakly_canonical(from_utf8(get_string(target, "bundle")), ec);
        if (lower(bundle.extension().string()) != ".app" || !fs::is_directory(bundle, ec)) {
            throw DomainError("EMULATOR_NOT_INSTALLED", "The app is missing: " + to_utf8(bundle));
        }
        if (!inside(bundle, host.home / "Applications")) {
            throw DomainError("UNINSTALL_PATH_UNSAFE", "Refusing to remove an app outside your own Applications folder: " + to_utf8(bundle));
        }
        action["path"] = to_utf8(bundle);
        if (dry_run) return action;
        fs::remove_all(bundle, ec);
        if (ec) throw DomainError("UNINSTALL_FAILED", "The app could not be removed: " + ec.message());
    } else {
        std::error_code ec;
        const fs::path image = fs::weakly_canonical(from_utf8(get_string(target, "path")), ec);
        if (!fs::is_regular_file(image, ec)) throw DomainError("EMULATOR_NOT_INSTALLED", "AppImage is missing: " + to_utf8(image));
        if (!inside(image, host.home / "Applications") && !inside(image, host.home / ".local" / "bin") && !inside(image, host.tools_root) &&
            !inside(image, host.data_home / "emulibrary" / "appimages")) {
            throw DomainError("UNINSTALL_PATH_UNSAFE", "Refusing to remove an AppImage outside a user-managed directory: " + to_utf8(image));
        }
        action["path"] = to_utf8(image);
        if (dry_run) return action;
        if (!fs::remove(image, ec)) throw DomainError("UNINSTALL_FAILED", "The AppImage could not be removed: " + ec.message());
    }
    action["removed"] = true;
    return action;
}

json install_core(const CoreInstall &request, bool dry_run) {
    const bool windows = request.family == "windows", mac = request.family == "macos";
    if (!windows && !mac && request.family != "linux") {
        throw DomainError("CORE_INSTALL_UNSUPPORTED", "Core installation is not implemented for this OS; use RetroArch's online updater.");
    }
    const bool arm = request.arch == "aarch64" || request.arch == "arm64";
    if (!arm && request.arch != "x86_64" && request.arch != "amd64") {
        throw DomainError("CORE_ARCH_UNSUPPORTED", "Core downloads are not available for " + request.arch + ".");
    }
    const std::string filename = request.core + (windows ? "_libretro.dll" : mac ? "_libretro.dylib" : "_libretro.so");
    const std::string tree = !arm ? "x86_64" : windows || mac ? "arm64" : "aarch64";
    const std::string override_base = env_value("EMULIBRARY_LIBRETRO_BUILDBOT");
    const std::string base = override_base.empty() ? "https://buildbot.libretro.com" : override_base;
    const std::string nightly = base + "/nightly/" + (windows ? "windows/" : mac ? "apple/osx/" : "linux/") + tree + "/latest/" + filename + ".zip";
    const fs::path target = request.folder / from_utf8(filename);
    json out = {{"core", request.core}, {"path", to_utf8(target)}, {"source", nightly}, {"channel", "nightly"}, {"dry_run", dry_run}};
    if (dry_run) return out;

    // Unpacked beside its destination, so the last step is a rename.
    const fs::path work = request.folder / from_utf8(".emulibrary-" + std::to_string(process_id()) + "-" + request.core);
    struct Cleanup {
        fs::path path;
        ~Cleanup() {
            std::error_code ec;
            fs::remove_all(path, ec);
        }
    } const cleanup{work};
    const auto place = [&](const fs::path &archive, const std::string &only) {
        fs::create_directories(work);
        extract(archive, work, request.env, {}, only);
        for (const auto &entry : fs::recursive_directory_iterator(work)) {
            if (!entry.is_regular_file() || entry.path().filename() != from_utf8(filename)) continue;
#if defined(__GLIBC__)
            // The buildbot's ARM cores want a newer glibc than Raspberry Pi OS 12
            // has. A core that cannot load would hide the one that works. The
            // RetroArch Flatpak brings its own glibc.
            const std::string have = gnu_get_libc_version();
            const std::string needs = newer_glibc(read_file(entry.path()), have);
            if (!needs.empty() && to_utf8(request.folder).find("/.var/app/") == std::string::npos) {
                throw DomainError("CORE_NEEDS_NEWER_SYSTEM",
                                  "The " + request.core + " download needs glibc " + needs + " and this system has " + have +
                                      ", so RetroArch could not open it. Nothing was changed.",
                                  "Install a core from your distribution, use the RetroArch Flatpak, or upgrade the system.");
            }
#endif
            fs::permissions(entry.path(), fs::perms::owner_read | fs::perms::owner_write | fs::perms::group_read | fs::perms::others_read);
            fs::rename(entry.path(), target);
            out["size_bytes"] = fs::file_size(target);
            out["installed"] = true;
            return true;
        }
        return false;
    };
    fs::create_directories(work);

    // RetroArch's core interface moves faster than its releases: a core built
    // today can ask a stable RetroArch for something it lacks, and it then
    // exits at once. Each Windows release publishes the cores that match it.
    std::smatch version;
    std::string answer;
    if (windows && !request.retroarch.empty()) answer = ask({to_utf8(request.retroarch), "--version"}, request.env, 20).text();
    if (std::regex_search(answer, version, std::regex(R"(\d+\.\d+(\.\d+)?)"))) {
        const std::string release = version[0];
        const std::string url = base + "/stable/" + release + "/windows/" + tree + "/RetroArch_cores.7z";
        const fs::path bundle = request.cache / from_utf8("RetroArch_cores-" + release + "-" + tree + ".7z");
        std::error_code ec;
        try {
            if (!fs::is_regular_file(bundle, ec)) {
                fs::create_directories(request.cache);
                const fs::path part = work / "bundle.part";
                download_file(url, part, request.env, 2 * kGiB, {}, {});
                fs::copy_file(part, bundle, fs::copy_options::overwrite_existing);
            }
            if (place(bundle, "*/" + filename)) {
                out["source"] = url;
                out["channel"] = "stable-bundle";
                return out;
            }
        } catch (const std::exception &) {
            fs::remove(bundle, ec);  // not a usable bundle; the nightly core is next
        }
    }
    const fs::path archive = work / "core.zip";
    try {
        download_file(nightly, archive, request.env, 256ull * 1024 * 1024, {}, {});
    } catch (const DomainError &error) {
        if (error.code() != "DOWNLOAD_FAILED") throw;
        throw DomainError("CORE_DOWNLOAD_FAILED", "Could not download " + request.core + ": " + error.what());
    }
    if (!place(archive, {})) throw DomainError("CORE_ARCHIVE_INVALID", "The archive does not contain " + filename + ".");
    return out;
}

// ---------------------------------------------------------------------- jobs

JobRunner::JobRunner(const fs::path &state_dir) : folder_(state_dir / "jobs") {}

JobRunner::~JobRunner() {
    {
        std::lock_guard<std::mutex> lock(mutex_);
        stopping_ = true;
        for (const auto &job : jobs_) job->cancel = true;
    }
    wake_.notify_all();
    for (auto &worker : workers_) worker.join();
}

// Jobs of earlier runs. One that never finished, and whose process is gone,
// was cut off.
void JobRunner::load() {
    if (loaded_) return;
    loaded_ = true;
    std::error_code ec;
    for (const auto &entry : fs::directory_iterator(folder_, ec)) {
        if (entry.path().extension() != ".json") continue;
        const json data = read_json(entry.path(), nullptr);
        if (!data.is_object() || get_string(data, "id").empty()) continue;
        auto job = std::make_shared<Job>();
        job->data = data;
        jobs_.push_back(job);
    }
    std::stable_sort(jobs_.begin(), jobs_.end(), [](const JobPtr &left, const JobPtr &right) {
        return std::make_pair(get_string(left->data, "created_at"), left->data.value("order", 0.0)) <
               std::make_pair(get_string(right->data, "created_at"), right->data.value("order", 0.0));
    });
    while (jobs_.size() > kKeptJobs) {
        const std::string id = get_string(jobs_.front()->data, "id");
        for (const char *suffix : {".json", ".log"}) fs::remove(folder_ / (id + suffix), ec);
        jobs_.erase(jobs_.begin());
    }
    for (const auto &job : jobs_) {
        const int pid = job->data.value("pid", 0);
        if (kTerminal.count(get_string(job->data, "state")) || (pid != process_id() && process_alive(pid))) continue;
        job->data["state"] = "failed";
        job->data["phase"] = "interrupted";
        job->data["finished_at"] = now_iso();
        job->data["error"] = {{"code", "JOB_INTERRUPTED"}, {"message", "emulibrary stopped while this job was running"}};
        save(job, true);
    }
}

void JobRunner::save(const JobPtr &job, bool now) {
    // Output can arrive hundreds of lines a second; the disk need not know.
    const auto clock = std::chrono::steady_clock::now();
    if (!now && clock - job->saved < std::chrono::seconds(1)) return;
    job->saved = clock;
    write_file_atomic(folder_ / (get_string(job->data, "id") + ".json"), dump_json(job->data));
}

void JobRunner::set(const JobPtr &job, const json &fields, bool now) {
    std::lock_guard<std::mutex> lock(mutex_);
    for (const auto &[key, value] : fields.items()) job->data[key] = value;
    save(job, now);
}

void JobRunner::progress(const JobPtr &job, int value) {
    set(job, {{"progress", std::max(0, std::min(100, value))}}, false);
}

void JobRunner::message(const JobPtr &job, const std::string &level, const std::string &code, const std::string &text,
                        const std::string &remediation) {
    json item = {{"at", now_iso()}, {"level", level}, {"code", code}, {"message", text}};
    if (!remediation.empty()) item["remediation"] = remediation;
    std::lock_guard<std::mutex> lock(mutex_);
    json &messages = job->data["messages"];
    messages.push_back(item);
    if (messages.size() > kKeptMessages) messages.erase(messages.begin());
    std::ofstream(folder_ / (get_string(job->data, "id") + ".log"), std::ios::app | std::ios::binary) << dump_json(item) << "\n";
    save(job, false);
}

json JobRunner::create(InstallPlan plan, bool dry_run) {
    auto job = std::make_shared<Job>();
    std::random_device random;
    std::ostringstream id;
    id << "job_" << std::hex << std::setfill('0') << std::setw(8) << random() << std::setw(4) << (random() & 0xffff);
    const std::string now = now_iso();
    std::string state = "queued", level = "info", code = "QUEUED", text = "Installation of " + plan.name + " is queued.";
    json result = nullptr, error = nullptr;
    if (plan.already_installed) {
        state = "succeeded";
        code = "ALREADY_INSTALLED";
        text = plan.name + " is already installed via " + plan.method + ".";
        result = {{"installed", true}, {"already_installed", true}, {"method", plan.method}};
    } else if (dry_run) {
        state = "planned";
        code = "PLAN_READY";
        text = "Dry run: no changes were made.";
        result = {{"dry_run", true}, {"plan", plan.to_json()}};
    } else if (!plan.applicable) {
        state = "failed";
        level = "error";
        code = plan.reason;
        text = "Installation is not applicable.";
        error = {{"code", plan.reason}, {"message", "installation is not applicable"}, {"remediation", text_or_null(plan.remediation)}};
    }
    const bool queued = state == "queued";
    job->data = {{"id", id.str()}, {"emulator", plan.emulator}, {"method", plan.method}, {"method_type", plan.type},
                 {"scope", plan.scope}, {"dry_run", dry_run}, {"state", state},
                 {"phase", queued ? "queued" : state == "failed" ? "preflight" : "done"},
                 {"progress", state == "succeeded" ? 100 : 0}, {"plan", plan.to_json()}, {"messages", json::array()},
                 {"result", result}, {"error", error}, {"cancel_requested", false}, {"created_at", now},
                 {"started_at", queued ? json(nullptr) : json(now)}, {"finished_at", queued ? json(nullptr) : json(now)},
                 {"pid", process_id()}};
    const std::string remediation = plan.applicable ? std::string() : plan.remediation;
    job->plan = std::move(plan);
    {
        std::lock_guard<std::mutex> lock(mutex_);
        load();
        std::error_code ec;
        fs::create_directories(folder_, ec);
        // One emulator at a time: two writers of one install would fight.
        for (const auto &other : jobs_) {
            if (queued && !kTerminal.count(get_string(other->data, "state")) &&
                get_string(other->data, "emulator") == job->plan.emulator) {
                throw DomainError("JOB_ACTIVE", job->plan.name + " is already being installed or updated.");
            }
        }
        jobs_.push_back(job);
    }
    message(job, level, code, text, remediation);
    std::lock_guard<std::mutex> lock(mutex_);
    save(job, true);
    const json answer = public_job(job->data);
    if (queued) {
        queue_.push_back(job);
        if (workers_.size() < 2) workers_.emplace_back([this] { work(); });
        wake_.notify_one();
    }
    return answer;
}

JobRunner::JobPtr JobRunner::find(const std::string &id) {
    load();
    for (const auto &job : jobs_) if (get_string(job->data, "id") == id) return job;
    throw DomainError("JOB_NOT_FOUND", "install job " + id + " was not found");
}

json JobRunner::get(const std::string &id) {
    std::lock_guard<std::mutex> lock(mutex_);
    return public_job(find(id)->data);
}

json JobRunner::list(const json &filter) {
    const std::string emulator = get_string(filter, "emulator"), state = get_string(filter, "state");
    const json given = filter.value("limit", json(50));
    const size_t limit = given.is_number() ? static_cast<size_t>(std::max(0.0, given.get<double>())) : 50;
    std::lock_guard<std::mutex> lock(mutex_);
    load();
    json jobs = json::array();
    for (auto job = jobs_.rbegin(); job != jobs_.rend() && jobs.size() < limit; ++job) {
        if (!emulator.empty() && get_string((*job)->data, "emulator") != emulator) continue;
        if (!state.empty() && get_string((*job)->data, "state") != state) continue;
        jobs.push_back(public_job((*job)->data));
    }
    const size_t count = jobs.size();
    return {{"jobs", std::move(jobs)}, {"count", count}};
}

json JobRunner::cancel(const std::string &id) {
    JobPtr job;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        job = find(id);
        const std::string state = get_string(job->data, "state");
        if (kTerminal.count(state)) throw DomainError("JOB_TERMINAL", "job is already " + state);
        if (job->data.value("pid", 0) != process_id()) {
            throw DomainError("JOB_ELSEWHERE", "another program is running this job; cancel it there");
        }
        job->data["state"] = "cancelling";
        job->data["cancel_requested"] = true;
        job->cancel = true;
    }
    message(job, "warning", "CANCEL_REQUESTED", "Cancellation requested.");
    return get(id);
}

void JobRunner::work() {
    while (true) {
        JobPtr job;
        {
            std::unique_lock<std::mutex> lock(mutex_);
            wake_.wait(lock, [this] { return stopping_ || !queue_.empty(); });
            if (queue_.empty()) return;
            job = queue_.front();
            queue_.pop_front();
        }
        run(job);
    }
}

void JobRunner::run(const JobPtr &job) {
    const std::string name = job->plan.name;
    const auto cancelled = [&](const std::string &text) {
        set(job, {{"state", "cancelled"}, {"phase", "done"}, {"progress", 100}, {"error", nullptr}, {"finished_at", now_iso()}});
        message(job, "warning", "INSTALL_CANCELLED", text);
    };
    const auto failed = [&](const std::string &code, const std::string &text, const std::string &remediation) {
        set(job, {{"state", "failed"}, {"phase", "error"}, {"finished_at", now_iso()},
                  {"error", {{"code", code}, {"message", text}, {"remediation", text_or_null(remediation)}}}});
        message(job, "error", code, text, remediation);
    };
    if (job->cancel) {
        cancelled("Installation was cancelled before it started.");
    } else {
        set(job, {{"state", "running"}, {"phase", "preflight"}, {"progress", 5}, {"started_at", now_iso()}});
        message(job, "info", "STARTING", "Starting the " + job->plan.type + " job for " + name + ".");
        try {
            const json result = execute(job);
            ++revision_;
            set(job, {{"state", "succeeded"}, {"phase", "done"}, {"progress", 100}, {"result", result}, {"finished_at", now_iso()}});
            message(job, "info", "INSTALL_SUCCEEDED", name + " installed successfully.");
        } catch (const DomainError &error) {
            ++revision_;
            if (job->cancel || error.code() == "INSTALL_CANCELLED") cancelled("Installation was cancelled.");
            else failed(error.code(), error.what(), error.remediation());
        } catch (const std::exception &error) {
            ++revision_;
            failed("INSTALL_FAILED", error.what(), {});
        }
    }
    std::lock_guard<std::mutex> lock(mutex_);
    save(job, true);
}

// What the system needs first, from its own package manager.
void JobRunner::run_setup(const JobPtr &job, const InstallStep &step) {
    const RunResult result = stream(job, step, 2, 10);
    if (result.ok()) return;
    std::string by_hand = "sudo";
    const auto &words = step.command;
    for (size_t i = words.front() == "pkexec" ? 1 : words.front() == "sudo" ? 2 : 0; i < words.size(); ++i) {
        if (words[i] == "-o") ++i;
        else by_hand += " " + words[i];
    }
    // pkexec's own exit codes: 126 when the question was closed, 127 for a
    // wrong password, no right to ask or nothing to ask with.
    const std::string retry = "Retry, or run `" + by_hand + "` in a terminal.";
    if (words.front() == "pkexec" && result.code == 126) throw DomainError("ADMIN_DECLINED", "The password question was closed", retry);
    if (words.front() == "pkexec" && result.code == 127) throw DomainError("ADMIN_REFUSED", "The system did not give administrator rights", retry);
    throw DomainError("INSTALL_COMMAND_FAILED", step.description + " failed with exit code " + std::to_string(result.code),
                      "Check the job log, or run `" + by_hand + "` in a terminal.");
}

json JobRunner::execute(const JobPtr &job) {
    for (const auto &step : job->plan.steps) if (starts_with(step.id, "setup-")) run_setup(job, step);
    const std::string &type = job->plan.type;
    if (type == "flatpak" || type == "system" || type == "winget") return run_steps(job);
    if (type == "appimage" || type == "portable_zip" || type == "mac_app") return run_download(job);
    throw DomainError("PROVIDER_NOT_IMPLEMENTED", "no executor for " + type);
}

RunResult JobRunner::stream(const JobPtr &job, const InstallStep &step, int from, int to) {
    set(job, {{"phase", step.phase}, {"progress", from}});
    message(job, "info", "COMMAND", join_command(step.command));
    int reached = from;
    RunOptions options;
    options.timeout_seconds = step.timeout;
    options.cancelled = [job] { return job->cancel.load(); };
    options.on_line = [&](const std::string &line) {
        message(job, "info", "OUTPUT", line.substr(0, 2000));
        const std::string text = lower(line);
        if (text.find("installing") != std::string::npos || text.find("downloading") != std::string::npos) {
            reached = std::min(to - 1, std::max(from + 5, reached + 2));
        } else if (text.find("installed") != std::string::npos || text.find("complete") != std::string::npos) {
            reached = to;
        } else {
            return;
        }
        progress(job, reached);
    };
    RunResult result = run_program(step.command, job->plan.env, options);
    if (result.state == RunState::cancelled) throw DomainError("INSTALL_CANCELLED", "installation was cancelled");
    if (result.state == RunState::timed_out) throw DomainError("INSTALL_TIMEOUT", step.description + " timed out");
    if (result.state == RunState::not_started) result.lines.push_back(step.command[0] + ": " + result.error);
    return result;
}

json JobRunner::run_steps(const JobPtr &job) {
    const InstallPlan &plan = job->plan;
    const bool winget = plan.type == "winget";
    const std::string package = get_string(plan.provider, "package_id");
    const std::string location = get_string(plan.provider, "location");
    std::string version;
    if (!location.empty()) fs::create_directories(from_utf8(location));
    int index = 0;
    for (const auto &step : plan.steps) {
        if (starts_with(step.id, "setup-")) continue;  // done before these
        const int from = std::min(80, 10 + index * 30), to = std::min(95, from + 30);
        ++index;
        if (plan.type == "system" && step.requires_root) {
            run_setup(job, step);
            continue;
        }
        const RunResult result = stream(job, step, from, to);
        if (winget) {
            // A winget exit code is not evidence either way; its list is.
            const WingetRow row = winget_row(package, plan.env);
            if (row.installed) version = row.version;
            const auto unpacked = [&] {
                const auto binaries = string_list(plan.provider, "binaries");
                std::error_code ec;
                return std::any_of(binaries.begin(), binaries.end(), [&](const std::string &path) { return fs::is_regular_file(from_utf8(path), ec); });
            };
            if (step.id == "verify" && !row.installed && !unpacked()) {
                throw DomainError("INSTALL_VERIFY_FAILED", "winget finished but " + package + " is not in `winget list`",
                                  "Check the job log: the installer may have needed elevation.");
            }
            if (result.ok() || step.id == "verify") continue;
            if (row.installed && step.id == "install") {
                message(job, "info", "WINGET_EXIT_IGNORED",
                        "winget exited " + std::to_string(result.code) + " but " + package + " is installed.");
                continue;
            }
            if (row.installed) {  // an update: the old version is there whatever happened
                const std::string output = lower(tail(result));
                if (output.find("no available upgrade") != std::string::npos || output.find("no newer package") != std::string::npos) continue;
            }
            static const std::regex elevation("run as administrator|elevat|you cancelled the installation", std::regex::icase);
            if (std::regex_search(tail(result), elevation)) {
                throw DomainError("INSTALL_NEEDS_ELEVATION", plan.name + " (package " + package + ") installs only with administrator rights",
                                  "Install it yourself as administrator; it is detected afterwards.");
            }
        }
        if (!result.ok()) {
            std::string remediation;
            if (plan.type == "flatpak") {
                remediation = plan.scope == "user" ? "Check the network and Flathub availability, then retry. "
                                                     "User-scoped Flatpak installs do not need sudo."
                                                   : "Check the job log; a system-scope Flatpak may need authorization.";
            }
            throw DomainError("INSTALL_COMMAND_FAILED", step.description + " failed with exit code " + std::to_string(result.code), remediation);
        }
        if (plan.type == "flatpak" && step.id == "verify") {
            for (const auto &line : result.lines) {
                const std::string text = trim(line);
                if (starts_with(lower(text), "version:")) version = trim(text.substr(8));
            }
        }
    }
    json out = {{"installed", true}, {"method", plan.type}};
    if (winget) out["package"] = package;
    if (plan.type == "flatpak") {
        out["app_id"] = plan.provider["app_id"];
        out["scope"] = plan.scope;
    }
    if (plan.type == "system") {
        out["package"] = plan.provider["package"];
        out["manager"] = plan.provider["manager"];
    } else {
        out["version"] = text_or_null(version);
    }
    return out;
}

json JobRunner::run_download(const JobPtr &job) {
    const InstallPlan &plan = job->plan;
    const bool app = plan.type == "mac_app", archive = app || plan.type == "portable_zip";
    const std::string url = get_string(plan.provider, "url");
    const fs::path target = from_utf8(get_string(plan.provider, archive ? "dest" : "destination"));
    // Beside its destination, so the last step is a rename.
    const fs::path work = target / from_utf8(".emulibrary-" + get_string(job->data, "id"));
    const fs::path part = app ? work / from_utf8(get_string(plan.provider, "asset")) : archive ? target.parent_path() / from_utf8("download-" + get_string(job->data, "id") + "-" + get_string(plan.provider, "asset"))
                                  : target.parent_path() / from_utf8(to_utf8(target.filename()) + ".part");
    struct Cleanup {
        fs::path path;
        ~Cleanup() {
            std::error_code ec;
            fs::remove_all(path, ec);
        }
    } const cleanup{app ? work : part};
    const auto cancelled = [job] { return job->cancel.load(); };
    fs::create_directories(part.parent_path());
    set(job, {{"phase", "downloading"}, {"progress", 5}});
    message(job, "info", "DOWNLOADING", "Downloading " + url);
    download_file(url, part, plan.env, (archive ? 4 : 1) * kGiB, cancelled, [&](uint64_t done, uint64_t total) {
        if (total) progress(job, 5 + static_cast<int>(std::min<uint64_t>(done, total) * 55 / total));
    });
    set(job, {{"phase", "verifying"}, {"progress", 65}});
    if (sha256_file(part) != lower(get_string(plan.provider, "sha256"))) {
        throw DomainError("CHECKSUM_MISMATCH", "the download does not match the expected SHA-256", "The download was discarded; do not run it.");
    }
    if (cancelled()) throw DomainError("INSTALL_CANCELLED", "installation was cancelled");
    set(job, {{"phase", "installing"}, {"progress", 75}});
    if (!archive) {
        fs::permissions(part, fs::perms::owner_all | fs::perms::group_read | fs::perms::group_exec |
                                  fs::perms::others_read | fs::perms::others_exec);
        fs::rename(part, target);
        // An install's folder holds one emulator's AppImage, so an older one
        // goes. An update may be in ~/Applications, among other programs.
        std::error_code ec;
        std::vector<fs::path> older;
        if (get_bool(plan.provider, "own_folder")) {
            for (const auto &entry : fs::directory_iterator(target.parent_path(), ec)) {
                if (entry.path() != target && lower(entry.path().extension().string()) == ".appimage") older.push_back(entry.path());
            }
        }
        for (const auto &path : older) fs::remove(path, ec);
        message(job, "info", "INSTALLED", "AppImage installed at " + to_utf8(target));
        return {{"installed", true}, {"method", "appimage"}, {"path", to_utf8(target)}};
    }
    if (app) {
        const fs::path unpacked = unpack_app(part, work, string_list(plan.provider, "apps"), plan.env, cancelled);
        const fs::path place = target / unpacked.filename();
        std::error_code ec;
        if (fs::exists(place, ec)) throw DomainError("INSTALL_FAILED", to_utf8(place) + " is already there and could not be used");
        fs::rename(unpacked, place);
        message(job, "info", "INSTALLED", plan.name + " installed at " + to_utf8(place));
        return {{"installed", true}, {"method", "mac_app"}, {"path", to_utf8(place)}, {"dest", to_utf8(target)},
                {"version", plan.provider["version"]}, {"asset", plan.provider["asset"]}};
    }
    fs::create_directories(target);
    extract(part, target, plan.env, cancelled);
    set(job, {{"phase", "verifying"}, {"progress", 92}});
    const auto binary = promote(target, string_list(plan.provider, "binaries"));
    if (!binary) {
        throw DomainError("INSTALL_VERIFY_FAILED", "the archive did not hold the expected program",
                          "The release layout changed; update the catalogue entry.");
    }
#if !defined(_WIN32)
    // Not every project's zip marks its program as one that can run.
    fs::permissions(*binary, fs::perms::owner_exec | fs::perms::group_exec | fs::perms::others_exec, fs::perm_options::add);
#endif
    return {{"installed", true}, {"method", "portable_zip"}, {"path", to_utf8(*binary)}, {"dest", to_utf8(target)},
            {"version", plan.provider["version"]}, {"asset", plan.provider["asset"]}};
}

}  // namespace emulib
