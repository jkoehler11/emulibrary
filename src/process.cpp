#include "process.hpp"

#include <array>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <mutex>
#include <random>
#include <thread>

#if !defined(_WIN32)
#  include <fcntl.h>
#  include <poll.h>
#  include <signal.h>
#  include <sys/types.h>
#  include <sys/wait.h>
#  include <unistd.h>
#  if defined(__APPLE__)
#    include <crt_externs.h>
#    define environ (*_NSGetEnviron())  // a dylib cannot link to `environ`
#  else
extern char **environ;
#  endif
#endif

namespace emulib {

namespace {

using Clock = std::chrono::steady_clock;
constexpr int kTickMs = 250;

#if defined(_WIN32)
constexpr char kPathSeparator = ';';

std::wstring widen(const std::string &text) {
    if (text.empty()) return {};
    const int size = MultiByteToWideChar(CP_UTF8, 0, text.data(), static_cast<int>(text.size()), nullptr, 0);
    std::wstring out(static_cast<size_t>(size), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, text.data(), static_cast<int>(text.size()), out.data(), size);
    return out;
}

std::string narrow(const std::wstring &text) {
    if (text.empty()) return {};
    const int size = WideCharToMultiByte(CP_UTF8, 0, text.data(), static_cast<int>(text.size()), nullptr, 0, nullptr, nullptr);
    std::string out(static_cast<size_t>(size), '\0');
    WideCharToMultiByte(CP_UTF8, 0, text.data(), static_cast<int>(text.size()), out.data(), size, nullptr, nullptr);
    return out;
}

// The quoting CommandLineToArgvW undoes.
std::wstring quote_argument(const std::wstring &text) {
    if (!text.empty() && text.find_first_of(L" \t\n\v\"") == std::wstring::npos) return text;
    std::wstring out = L"\"";
    size_t slashes = 0;
    for (const wchar_t ch : text) {
        if (ch == L'\\') {
            ++slashes;
            continue;
        }
        out.append(ch == L'"' ? slashes * 2 + 1 : slashes, L'\\');
        slashes = 0;
        out.push_back(ch);
    }
    out.append(slashes * 2, L'\\');
    out.push_back(L'"');
    return out;
}

struct Handle {
    HANDLE value = nullptr;
    Handle() = default;
    explicit Handle(HANDLE handle) : value(handle) {}
    Handle(const Handle &) = delete;
    Handle &operator=(const Handle &) = delete;
    ~Handle() { close(); }
    void close() {
        if (value && value != INVALID_HANDLE_VALUE) CloseHandle(value);
        value = nullptr;
    }
};
#else
constexpr char kPathSeparator = ':';

struct Descriptor {
    int value = -1;
    Descriptor() = default;
    Descriptor(const Descriptor &) = delete;
    Descriptor &operator=(const Descriptor &) = delete;
    ~Descriptor() { close(); }
    void close() {
        if (value >= 0) ::close(value);
        value = -1;
    }
};

bool make_pipe(Descriptor &read_end, Descriptor &write_end) {
    int ends[2];
    // Another thread's child must not keep these open.
#if defined(__linux__)
    if (::pipe2(ends, O_CLOEXEC) != 0) return false;
#else
    if (::pipe(ends) != 0) return false;
    for (const int end : ends) ::fcntl(end, F_SETFD, FD_CLOEXEC);
#endif
    read_end.value = ends[0];
    write_end.value = ends[1];
    return true;
}

// The child half of fork(): async-signal-safe calls only.
[[noreturn]] void run_child(char *const *argv, char *const *envp, int in, int out, int failed) {
    ::setpgid(0, 0);
    struct sigaction action {};
    action.sa_handler = SIG_DFL;
    ::sigaction(SIGPIPE, &action, nullptr);
    sigset_t none;
    sigemptyset(&none);
    ::sigprocmask(SIG_SETMASK, &none, nullptr);
    if (::dup2(in, 0) >= 0 && ::dup2(out, 1) >= 0 && ::dup2(out, 2) >= 0) ::execve(argv[0], argv, envp);
    const int error = errno;
    const ssize_t ignored = ::write(failed, &error, sizeof error);
    (void)ignored;
    ::_exit(127);
}

// Write without letting a program that stopped reading kill this one.
void feed(int pipe, const std::string &input) {
    sigset_t blocked, before;
    sigemptyset(&blocked);
    sigaddset(&blocked, SIGPIPE);
    ::pthread_sigmask(SIG_BLOCK, &blocked, &before);
    size_t sent = 0;
    while (sent < input.size()) {
        const ssize_t count = ::write(pipe, input.data() + sent, input.size() - sent);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) break;
        sent += static_cast<size_t>(count);
    }
    sigset_t pending;
    ::sigpending(&pending);
    if (sigismember(&pending, SIGPIPE) && !sigismember(&before, SIGPIPE)) {
        int signal = 0;
        ::sigwait(&blocked, &signal);
    }
    ::pthread_sigmask(SIG_SETMASK, &before, nullptr);
}
#endif

// Splits output into lines; a carriage return redraws a progress line.
class LineReader {
public:
    LineReader(RunResult &result, const RunOptions &options) : result_(result), options_(options) {}
    void add(const char *data, size_t size) {
        for (size_t i = 0; i < size; ++i) {
            if (data[i] == '\n' || data[i] == '\r') flush();
            else line_.push_back(data[i]);
        }
    }
    void flush() {
        if (line_.empty()) return;
        // Enough to explain a failure without holding a runaway log.
        if (result_.lines.size() < 5000) result_.lines.push_back(line_);
        if (options_.on_line) options_.on_line(line_);
        line_.clear();
    }
private:
    RunResult &result_;
    const RunOptions &options_;
    std::string line_;
};

fs::path temp_file(const fs::path &folder, const std::string &name) {
    std::random_device random;
    std::ostringstream out;
    out << name << '-' << std::hex << random() << random();
    return folder / out.str();
}

struct Removed {
    fs::path path;
    ~Removed() {
        std::error_code ec;
        fs::remove(path, ec);
    }
};

// The size the final answer announced; earlier blocks belong to redirects.
uint64_t announced_size(const fs::path &headers) {
    std::istringstream stream(read_file(headers));
    std::string line;
    uint64_t size = 0;
    while (std::getline(stream, line)) {
        line = lower(trim(line));
        if (starts_with(line, "http/")) size = 0;
        if (starts_with(line, "content-length:")) size = std::strtoull(line.c_str() + 15, nullptr, 10);
    }
    return size;
}

// A value inside curl's config syntax, which reads its secrets from stdin.
std::string config_quote(const std::string &text) {
    std::string out = "\"";
    for (const char ch : text) {
        if (ch == '"' || ch == '\\') out.push_back('\\');
        if (ch != '\n' && ch != '\r') out.push_back(ch);
    }
    return out + "\"";
}

// The last status line of `wget --server-response`: a redirect has its own.
int wget_status(const RunResult &result) {
    int status = 0;
    for (const auto &line : result.lines) {
        const std::string text = trim(line);
        const size_t space = text.find(' ');
        if (starts_with(text, "HTTP/") && space != std::string::npos) status = std::atoi(text.c_str() + space);
    }
    return status;
}

bool web_address(const std::string &url) {
    return starts_with(url, "https://") || starts_with(url, "http://");
}

std::string last_line(const RunResult &result) {
    if (result.lines.empty()) return result.error.empty() ? "no answer" : result.error;
    return result.lines.back();
}

}  // namespace

std::string to_utf8(const fs::path &path) {
#if defined(_WIN32)
    return narrow(path.wstring());
#else
    return path.string();
#endif
}

fs::path from_utf8(const std::string &text) {
#if defined(_WIN32)
    return fs::path(widen(text));
#else
    return fs::path(text);
#endif
}

std::string RunResult::text() const {
    std::string out;
    for (const auto &line : lines) out += line + "\n";
    return out;
}

std::vector<std::string> homebrew_dirs() {
#if defined(__APPLE__)
    // Tests name their own, so they never see the host's programs.
    if (const char *replaced = std::getenv("EMULIBRARY_HOMEBREW_BIN")) {
        return *replaced ? std::vector<std::string>{replaced} : std::vector<std::string>{};
    }
    return {"/opt/homebrew/bin", "/usr/local/bin"};
#else
    return {};
#endif
}

Environment host_environment() {
    Environment out;
#if defined(_WIN32)
    wchar_t *block = GetEnvironmentStringsW();
    for (const wchar_t *item = block; item && *item; item += std::wcslen(item) + 1) {
        const std::string text = narrow(item);
        // "=C:=C:\dir" entries hold a drive's folder: the name starts with '='.
        const size_t equals = text.find('=', 1);
        if (equals != std::string::npos) out[text.substr(0, equals)] = text.substr(equals + 1);
    }
    if (block) FreeEnvironmentStringsW(block);
#else
    for (char **item = environ; item && *item; ++item) {
        const std::string text = *item;
        const size_t equals = text.find('=');
        if (equals != std::string::npos) out[text.substr(0, equals)] = text.substr(equals + 1);
    }
#  if defined(__APPLE__)
    // An app opened from the Finder gets only the system's folders.
    std::string &path = out["PATH"];
    for (const auto &folder : homebrew_dirs()) {
        if ((":" + path + ":").find(":" + folder + ":") == std::string::npos) path += (path.empty() ? "" : ":") + folder;
    }
#  endif
    const auto value = [&](const char *name) {
        const auto found = out.find(name);
        return found == out.end() ? std::string() : found->second;
    };
    const std::string libraries = value("LD_LIBRARY_PATH");
    if (!value("APPDIR").empty() || !value("APPIMAGE").empty() ||
        libraries.find("/.mount_") != std::string::npos || libraries.find("_internal") != std::string::npos) {
        for (const char *name : {"LD_LIBRARY_PATH", "PYTHONHOME", "PYTHONPATH"}) out.erase(name);
    }
#endif
    return out;
}

std::string find_program(const std::string &name, const Environment &env) {
    std::error_code ec;
    const auto usable = [&](const fs::path &path) {
        if (!fs::is_regular_file(path, ec)) return false;
#if defined(_WIN32)
        return true;
#else
        return ::access(path.c_str(), X_OK) == 0;
#endif
    };
    const fs::path given = from_utf8(name);
    if (given.is_absolute()) return usable(given) ? name : std::string();
    std::string path;
    for (const auto &[key, value] : env) if (lower(key) == "path") path = value;
    std::stringstream parts(path);
    std::string part;
    while (std::getline(parts, part, kPathSeparator)) {
        if (part.empty()) continue;
#if defined(_WIN32)
        // `winget` is an app alias: a reparse point that is_regular_file may
        // not call a file, so ask for its attributes instead.
        const fs::path exe = from_utf8(part) / from_utf8(ends_with(lower(name), ".exe") ? name : name + ".exe");
        const DWORD attributes = GetFileAttributesW(exe.c_str());
        if (attributes != INVALID_FILE_ATTRIBUTES && !(attributes & FILE_ATTRIBUTE_DIRECTORY)) return to_utf8(exe);
#else
        if (usable(fs::path(part) / name)) return (fs::path(part) / name).string();
#endif
    }
    return {};
}

RunResult run_program(const std::vector<std::string> &argv, const Environment &env, const RunOptions &options) {
    RunResult result;
    const std::string program = argv.empty() ? std::string() : find_program(argv[0], env);
    if (program.empty()) {
        result.error = "command not found";
        return result;
    }
    LineReader reader(result, options);
    const auto deadline = Clock::now() + std::chrono::seconds(options.timeout_seconds);
    auto next_tick = Clock::now();
    // Why to stop the program now, if at all.
    const auto interrupted = [&]() -> std::optional<RunState> {
        if (options.cancelled && options.cancelled()) return RunState::cancelled;
        if (Clock::now() > deadline) return RunState::timed_out;
        if (options.on_tick && Clock::now() >= next_tick) {
            next_tick = Clock::now() + std::chrono::milliseconds(kTickMs);
            options.on_tick();
        }
        return std::nullopt;
    };
    std::array<char, 8192> buffer{};

#if defined(_WIN32)
    SECURITY_ATTRIBUTES inherit{sizeof(SECURITY_ATTRIBUTES), nullptr, TRUE};
    Handle out_read, out_write, in_read, in_write;
    if (!CreatePipe(&out_read.value, &out_write.value, &inherit, 0) ||
        !CreatePipe(&in_read.value, &in_write.value, &inherit, 0)) {
        result.error = "no pipe";
        return result;
    }
    SetHandleInformation(out_read.value, HANDLE_FLAG_INHERIT, 0);
    SetHandleInformation(in_write.value, HANDLE_FLAG_INHERIT, 0);

    std::wstring command;
    for (size_t i = 0; i < argv.size(); ++i) {
        if (i) command.push_back(L' ');
        command += quote_argument(widen(i ? argv[i] : program));
    }
    std::wstring block;
    for (const auto &[name, value] : env) block += widen(name + "=" + value) + L'\0';
    block.push_back(L'\0');

    // Only these two handles go to the child: another thread may be starting
    // a program of its own, and would otherwise keep this pipe open.
    SIZE_T size = 0;
    InitializeProcThreadAttributeList(nullptr, 1, 0, &size);
    std::vector<char> storage(size);
    STARTUPINFOEXW startup{};
    startup.StartupInfo.cb = sizeof startup;
    startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES;
    startup.StartupInfo.hStdInput = in_read.value;
    startup.StartupInfo.hStdOutput = out_write.value;
    startup.StartupInfo.hStdError = out_write.value;
    startup.lpAttributeList = reinterpret_cast<LPPROC_THREAD_ATTRIBUTE_LIST>(storage.data());
    HANDLE inherited[] = {in_read.value, out_write.value};
    InitializeProcThreadAttributeList(startup.lpAttributeList, 1, 0, &size);
    UpdateProcThreadAttribute(startup.lpAttributeList, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                              inherited, sizeof inherited, nullptr, nullptr);
    // A job object ends the programs an installer started along with it.
    Handle job(CreateJobObjectW(nullptr, nullptr));
    PROCESS_INFORMATION process{};
    const BOOL started = CreateProcessW(
        widen(program).c_str(), command.data(), nullptr, nullptr, TRUE,
        CREATE_NO_WINDOW | CREATE_SUSPENDED | CREATE_UNICODE_ENVIRONMENT | EXTENDED_STARTUPINFO_PRESENT,
        block.data(), nullptr, &startup.StartupInfo, &process);
    const DWORD start_error = GetLastError();
    DeleteProcThreadAttributeList(startup.lpAttributeList);
    if (!started) {
        result.code = 126;
        result.error = "Windows error " + std::to_string(start_error);
        return result;
    }
    Handle child(process.hProcess), thread(process.hThread);
    AssignProcessToJobObject(job.value, child.value);
    ResumeThread(thread.value);
    out_write.close();
    in_read.close();
    for (size_t sent = 0; sent < options.input.size();) {
        DWORD count = 0;
        if (!WriteFile(in_write.value, options.input.data() + sent,
                       static_cast<DWORD>(options.input.size() - sent), &count, nullptr) || !count) break;
        sent += count;
    }
    in_write.close();

    bool open = true;
    while (true) {
        if (const auto stop = interrupted()) {
            if (!TerminateJobObject(job.value, 1)) TerminateProcess(child.value, 1);
            WaitForSingleObject(child.value, 5000);
            reader.flush();
            result.state = *stop;
            return result;
        }
        DWORD ready = 0;
        if (open && !PeekNamedPipe(out_read.value, nullptr, 0, nullptr, &ready, nullptr)) open = false;
        if (open && ready) {
            DWORD count = 0;
            if (ReadFile(out_read.value, buffer.data(), static_cast<DWORD>(buffer.size()), &count, nullptr)) {
                reader.add(buffer.data(), count);
            }
            continue;
        }
        // Nothing left to read. A helper the program left running may hold the
        // pipe open for good, so the program's own end is what counts.
        if (WaitForSingleObject(child.value, 50) == WAIT_OBJECT_0) {
            if (open && PeekNamedPipe(out_read.value, nullptr, 0, nullptr, &ready, nullptr) && ready) continue;
            break;
        }
    }
    reader.flush();
    DWORD code = 0;
    GetExitCodeProcess(child.value, &code);
    result.state = RunState::exited;
    result.code = static_cast<int>(code);
#else
    std::vector<std::string> words = argv;
    words[0] = program;
    std::vector<std::string> pairs;
    for (const auto &[name, value] : env) pairs.push_back(name + "=" + value);
    const auto pointers = [](std::vector<std::string> &items) {
        std::vector<char *> out;
        for (auto &item : items) out.push_back(item.data());
        out.push_back(nullptr);
        return out;
    };
    const std::vector<char *> args = pointers(words), vars = pointers(pairs);

    Descriptor out_read, out_write, in_read, in_write, failed_read, failed_write;
    // Without pipe2, a fork between the pipe and its close-on-exec flag would
    // hand the pipe to another child: one start at a time.
    static std::mutex starting;
    std::unique_lock<std::mutex> start_lock(starting);
    if (!make_pipe(out_read, out_write) || !make_pipe(in_read, in_write) || !make_pipe(failed_read, failed_write)) {
        result.error = std::strerror(errno);
        return result;
    }
    const pid_t child = ::fork();
    if (child < 0) {
        result.error = std::strerror(errno);
        return result;
    }
    if (child == 0) run_child(args.data(), vars.data(), in_read.value, out_write.value, failed_write.value);
    start_lock.unlock();
    ::setpgid(child, child);  // both sides set it: whichever runs first
    out_write.close();
    in_read.close();
    failed_write.close();
    int exec_error = 0;
    ssize_t told = 0;
    while ((told = ::read(failed_read.value, &exec_error, sizeof exec_error)) < 0 && errno == EINTR) {}
    if (told == static_cast<ssize_t>(sizeof exec_error)) {
        ::waitpid(child, nullptr, 0);
        result.code = 126;
        result.error = std::strerror(exec_error);
        return result;
    }
    feed(in_write.value, options.input);
    in_write.close();

    int status = 0;
    bool reaped = false;
    const auto reap = [&](int flags) {
        while (!reaped) {
            const pid_t answer = ::waitpid(child, &status, flags);
            if (answer < 0 && errno == EINTR) continue;
            reaped = answer == child || answer < 0;
            break;
        }
        return reaped;
    };
    const auto stop_child = [&]() {
        ::kill(-child, SIGTERM);
        for (int i = 0; i < 30 && !reap(WNOHANG); ++i) std::this_thread::sleep_for(std::chrono::milliseconds(100));
        ::kill(-child, SIGKILL);
        reap(0);
    };
    bool open = true;
    while (open) {
        if (const auto stop = interrupted()) {
            stop_child();
            reader.flush();
            result.state = *stop;
            return result;
        }
        pollfd wait{out_read.value, POLLIN, 0};
        const int ready = ::poll(&wait, 1, kTickMs);
        if (ready > 0) {
            const ssize_t count = ::read(out_read.value, buffer.data(), buffer.size());
            if (count > 0) reader.add(buffer.data(), static_cast<size_t>(count));
            else if (count == 0 || errno != EINTR) open = false;
        } else if (ready == 0 && reap(WNOHANG)) {
            // The program ended, but a helper it left running holds the pipe.
            open = false;
        }
    }
    while (!reap(WNOHANG)) {
        if (const auto stop = interrupted()) {
            stop_child();
            result.state = *stop;
            return result;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
    }
    reader.flush();
    result.state = RunState::exited;
    result.code = WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
#endif
    return result;
}

std::string join_command(const std::vector<std::string> &argv) {
    std::string out;
    for (const auto &word : argv) {
        if (!out.empty()) out += " ";
        const bool plain = !word.empty() && std::all_of(word.begin(), word.end(), [](unsigned char ch) {
            return std::isalnum(ch) || std::strchr("_@%+=:,./-", ch) != nullptr;
        });
        if (plain) {
            out += word;
            continue;
        }
        out += "'";
        for (const char ch : word) out += ch == '\'' ? std::string("'\"'\"'") : std::string(1, ch);
        out += "'";
    }
    return out;
}

void download_file(const std::string &url, const fs::path &file, const Environment &env, uint64_t max_bytes,
                   const std::function<bool()> &cancelled,
                   const std::function<void(uint64_t, uint64_t)> &progress) {
    if (!web_address(url)) throw DomainError("DOWNLOAD_FAILED", "not a web address: " + url);
    const Removed headers{temp_file(file.parent_path(), file.filename().string() + ".headers")};
    std::vector<std::string> argv;
    if (!find_program("curl", env).empty()) {
        argv = {"curl", "--disable", "--fail", "--location", "--silent", "--show-error",
                "--proto", "=https,http", "--proto-redir", "=https,http", "--connect-timeout", "30",
                "--speed-limit", "1", "--speed-time", "60", "--user-agent", "emulibrary/1",
                "--dump-header", to_utf8(headers.path), "--output", to_utf8(file), "--", url};
    } else if (!find_program("wget", env).empty()) {
        argv = {"wget", "--no-verbose", "--timeout=60", "--tries=2", "--user-agent=emulibrary/1",
                "-O", to_utf8(file), "--", url};
    } else {
        throw DomainError("HTTP_CLIENT_MISSING", "downloads need curl or wget, and neither is installed",
                          "Install curl, then retry.");
    }
    bool too_large = false;
    RunOptions options;
    options.timeout_seconds = 6 * 3600;  // a stalled transfer ends by its speed, not by the clock
    options.cancelled = [&]() { return too_large || (cancelled && cancelled()); };
    options.on_tick = [&]() {
        std::error_code ec;
        const uint64_t done = fs::file_size(file, ec);
        if (ec) return;
        const uint64_t total = announced_size(headers.path);
        too_large = done > max_bytes || total > max_bytes;
        if (progress) progress(done, total);
    };
    const RunResult result = run_program(argv, env, options);
    if (too_large) throw DomainError("DOWNLOAD_TOO_LARGE", "the download is larger than the limit");
    if (result.state == RunState::cancelled) throw DomainError("INSTALL_CANCELLED", "download was cancelled");
    if (!result.ok()) throw DomainError("DOWNLOAD_FAILED", last_line(result).substr(0, 300));
    std::error_code ec;
    if (fs::file_size(file, ec) > max_bytes || ec) {
        throw DomainError(ec ? "DOWNLOAD_FAILED" : "DOWNLOAD_TOO_LARGE", ec ? "nothing was downloaded" : "the download is larger than the limit");
    }
}

HttpResponse http_get(const std::string &url, const std::vector<std::string> &headers,
                      const Environment &env, int timeout_seconds) {
    HttpResponse response;
    const Removed body{temp_file(fs::temp_directory_path(), "emulibrary-answer")};
    RunOptions options;
    options.timeout_seconds = timeout_seconds + 5;
    std::vector<std::string> argv;
    const bool curl = !find_program("curl", env).empty();
    if (curl) {
        argv = {"curl", "--disable", "--location", "--silent", "--show-error", "--proto", "=https,http",
                "--proto-redir", "=https,http", "--max-time", std::to_string(timeout_seconds),
                "--user-agent", "emulibrary/1", "--config", "-", "--output", to_utf8(body.path),
                "--write-out", "\nstatus:%{http_code}", "--", url};
        for (const auto &header : headers) options.input += "header = " + config_quote(header) + "\n";
    } else if (!find_program("wget", env).empty()) {
        argv = {"wget", "--no-verbose", "--server-response", "--tries=1",
                "--timeout=" + std::to_string(timeout_seconds), "--user-agent=emulibrary/1",
                "-O", to_utf8(body.path)};
        // wget takes headers on its command line only, so a token stays out.
        for (const auto &header : headers) {
            if (!starts_with(lower(header), "authorization:")) argv.push_back("--header=" + header);
        }
        argv.insert(argv.end(), {"--", url});
    } else {
        response.error = "this needs curl or wget, and neither is installed";
        return response;
    }
    const RunResult result = run_program(argv, env, options);
    for (const auto &line : result.lines) {
        const std::string text = trim(line);
        if (curl && starts_with(text, "status:")) response.status = std::atoi(text.c_str() + 7);
    }
    if (!curl) response.status = wget_status(result);
    if (response.status == 0) {
        response.error = result.state == RunState::timed_out ? "timed out" : (result.lines.empty() ? result.error : result.lines.front());
        return response;
    }
    response.body = read_file(body.path);
    return response;
}

HttpResponse http_post_form(const std::string &url, const std::vector<std::pair<std::string, std::string>> &form,
                            const Environment &env, int timeout_seconds) {
    HttpResponse response;
    const bool curl = !find_program("curl", env).empty();
    if (!curl && find_program("wget", env).empty()) {
        response.error = "this needs curl or wget, and neither is installed";
        return response;
    }
    std::string body;
    for (const auto &[name, value] : form) {
        body += (body.empty() ? "" : "&") + name + "=";
        for (const unsigned char ch : value) {
            if (std::isalnum(ch) || std::strchr("-_.~", ch)) {
                body.push_back(static_cast<char>(ch));
                continue;
            }
            char escaped[4];
            std::snprintf(escaped, sizeof escaped, "%%%02X", ch);
            body += escaped;
        }
    }
    RunOptions options;
    options.timeout_seconds = timeout_seconds + 5;
    if (!curl) {
        // wget takes a form from its command line, which others can read, or
        // from a file: one only this user can open, gone when this returns.
        const Removed sent{temp_file(fs::temp_directory_path(), "emulibrary-form")};
        const Removed answer{temp_file(fs::temp_directory_path(), "emulibrary-answer")};
        std::error_code ec;
        std::ofstream(sent.path).close();
        fs::permissions(sent.path, fs::perms::owner_read | fs::perms::owner_write, ec);
        std::ofstream(sent.path, std::ios::binary) << body;
        const RunResult result = run_program(
            {"wget", "--no-verbose", "--server-response", "--content-on-error", "--tries=1", "--timeout=" + std::to_string(timeout_seconds),
             "--user-agent=emulibrary/1", "--header=Accept: application/json", "--post-file=" + to_utf8(sent.path),
             "-O", to_utf8(answer.path), "--", url}, env, options);
        response.status = wget_status(result);
        response.body = read_file(answer.path);
        if (response.status == 0) response.error = result.state == RunState::timed_out ? "timed out" : "no answer";
        return response;
    }
    options.input = "data = " + config_quote(body) + "\n";
    const RunResult result = run_program(
        {"curl", "--disable", "--silent", "--show-error", "--proto", "=https,http", "--max-time", std::to_string(timeout_seconds),
         "--user-agent", "emulibrary/1", "--header", "Accept: application/json", "--config", "-",
         "--write-out", "\nstatus:%{http_code}", "--", url}, env, options);
    for (const auto &line : result.lines) {
        if (starts_with(line, "status:")) response.status = std::atoi(line.c_str() + 7);
        else response.body += line + "\n";
    }
    if (response.status == 0) response.error = result.state == RunState::timed_out ? "timed out" : "no answer";
    return response;
}

}  // namespace emulib
