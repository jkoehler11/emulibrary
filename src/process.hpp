// Run a host program without a shell, and fetch files with the host's curl.
#ifndef EMULIBRARY_PROCESS_HPP
#define EMULIBRARY_PROCESS_HPP

#include "support.hpp"

#include <functional>
#include <map>
#include <optional>

namespace emulib {

using Environment = std::map<std::string, std::string>;

// This process's environment for a host program. An AppImage exports loader
// variables for its own tree, and a child such as `flatpak` then loads the
// bundle's libraries and dies with a symbol lookup error.
Environment host_environment();

// Where Homebrew links programs on a Mac; empty elsewhere.
std::vector<std::string> homebrew_dirs();

// The program's path, from `env`'s PATH. Empty when it is not installed.
std::string find_program(const std::string &name, const Environment &env);

enum class RunState { exited, not_started, cancelled, timed_out };

struct RunResult {
    RunState state = RunState::not_started;
    int code = 127;
    std::vector<std::string> lines;  // stdout and stderr, in order
    std::string error;               // why it could not start
    bool ok() const { return state == RunState::exited && code == 0; }
    std::string text() const;
};

struct RunOptions {
    int timeout_seconds = 60;
    std::string input;                                // written to stdin, then closed
    std::function<bool()> cancelled;                  // polled; true stops the program
    std::function<void(const std::string &)> on_line; // each output line as it arrives
    std::function<void()> on_tick;                    // about four times a second
};

// Runs argv[0] with the rest as its arguments and waits for it. A stopped
// program takes the programs it started with it.
RunResult run_program(const std::vector<std::string> &argv, const Environment &env,
                      const RunOptions &options = {});

// argv as one line a person can read and paste.
std::string join_command(const std::vector<std::string> &argv);

// Fetch `url` into `file`. Throws DomainError: HTTP_CLIENT_MISSING,
// DOWNLOAD_FAILED, DOWNLOAD_TOO_LARGE or INSTALL_CANCELLED.
void download_file(const std::string &url, const fs::path &file, const Environment &env,
                   uint64_t max_bytes, const std::function<bool()> &cancelled,
                   const std::function<void(uint64_t done, uint64_t total)> &progress);

struct HttpResponse {
    int status = 0;  // 0: the server was never reached
    std::string body;
    std::string error;
};

// A small GET. Headers may hold a token: they are not put on a command line.
HttpResponse http_get(const std::string &url, const std::vector<std::string> &headers,
                      const Environment &env, int timeout_seconds);

// POSTs a form. It may carry a password, so it is never on a command line: curl
// reads it from stdin. Without curl, wget reads it from a file only this user
// can open, which is removed at once.
HttpResponse http_post_form(const std::string &url, const std::vector<std::pair<std::string, std::string>> &form,
                            const Environment &env, int timeout_seconds);

std::string to_utf8(const fs::path &path);
fs::path from_utf8(const std::string &text);

}  // namespace emulib

#endif
