// Installing, updating and removing emulators, and the jobs that do it.
#ifndef EMULIBRARY_INSTALLS_HPP
#define EMULIBRARY_INSTALLS_HPP

#include "process.hpp"

#include <atomic>
#include <condition_variable>
#include <deque>
#include <memory>
#include <mutex>
#include <thread>

namespace emulib {

// What planning needs from the library, copied so that asking winget or GitHub
// does not keep every other call waiting.
struct InstallHost {
    json emulator;                                   // the catalogue entry
    json detected;                                   // its row from `emulators`
    std::vector<json> matching_os;                   // the `os` blocks that fit this host
    std::function<std::optional<fs::path>(const std::string &)> expand;
    std::string family;
    std::string distro;
    std::string canonical;
    fs::path home;
    fs::path data_home;
    fs::path tools_root;
    Environment env;
};

struct InstallStep {
    std::string id;
    std::string phase;
    std::string description;
    std::vector<std::string> command;
    int timeout = 60;
    bool requires_root = false;
};

struct InstallPlan {
    std::string emulator;
    std::string name;
    std::string method;
    std::string type;
    std::string scope = "user";
    bool applicable = true;
    std::string reason;
    std::string remediation;
    bool already_installed = false;
    std::vector<InstallStep> steps;
    std::vector<std::string> warnings;
    std::vector<std::string> notes;
    json provider = json::object();
    Environment env;
    json to_json() const;
};

// A catalogue install method with whether it can run here, without asking any
// service: `applicable` is about the OS, `available` about what is installed.
// `host` needs only `family`, `distro` and `env`.
json describe_method(const InstallHost &host, json method, bool applicable);

// The plan for `install`: the named method, or the first one that can run here.
InstallPlan plan_install(const InstallHost &host, const json &payload);
// The plan for `update`: `kind` is flatpak, appimage or winget.
InstallPlan plan_update(const InstallHost &host, const json &payload);
// Removes a user-scoped Flatpak or AppImage; never a system package.
json uninstall(const InstallHost &host, const json &payload);

// One libretro core from the Libretro buildbot.
struct CoreInstall {
    std::string core;
    std::string family;
    std::string arch;
    fs::path folder;
    fs::path retroarch;   // the executable, whose version picks the Windows bundle
    fs::path cache;
    Environment env;
};
json install_core(const CoreInstall &request, bool dry_run);

// Runs install plans, two at a time, and remembers how each ended in
// <state>/jobs/<id>.json.
class JobRunner {
public:
    explicit JobRunner(const fs::path &state_dir);
    ~JobRunner();
    JobRunner(const JobRunner &) = delete;
    JobRunner &operator=(const JobRunner &) = delete;

    json create(InstallPlan plan, bool dry_run);
    json get(const std::string &id);
    json list(const json &filter);
    json cancel(const std::string &id);
    // Changes whenever a job may have changed what is installed.
    unsigned revision() const { return revision_; }

private:
    struct Job {
        json data;
        InstallPlan plan;
        std::atomic<bool> cancel{false};
        std::chrono::steady_clock::time_point saved{};
    };
    using JobPtr = std::shared_ptr<Job>;

    void load();
    void work();
    void run(const JobPtr &job);
    json execute(const JobPtr &job);
    void run_setup(const JobPtr &job, const InstallStep &step);
    json run_steps(const JobPtr &job);
    json run_download(const JobPtr &job);
    RunResult stream(const JobPtr &job, const InstallStep &step, int from, int to);
    void set(const JobPtr &job, const json &fields, bool now = true);
    void progress(const JobPtr &job, int value);
    void message(const JobPtr &job, const std::string &level, const std::string &code,
                 const std::string &text, const std::string &remediation = {});
    void save(const JobPtr &job, bool now);
    JobPtr find(const std::string &id);

    const fs::path folder_;
    std::mutex mutex_;  // guards everything below, and every job's data
    std::condition_variable wake_;
    bool loaded_ = false;
    bool stopping_ = false;
    std::vector<JobPtr> jobs_;  // oldest first
    std::deque<JobPtr> queue_;
    std::vector<std::thread> workers_;
    std::atomic<unsigned> revision_{0};
};

}  // namespace emulib

#endif
