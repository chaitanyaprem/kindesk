#include "engine_supervisor.hpp"

#include "json_min.hpp"

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <csignal>
#include <cstdlib>
#include <cstring>
#include <string>
#include <string_view>
#include <thread>
#include <utility>
#include <vector>

#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#if defined(__linux__)
#include <sys/prctl.h>
#include <sys/syscall.h>
#endif

#include "secret_wipe.hpp"
#include "uds_client.hpp"

namespace kindesk {
namespace {

constexpr int kStartupPollIntervalMs = 50;
constexpr int kStartupProbeTimeoutMs = 750;
constexpr int kStatusProbeTimeoutMs = 1500;
constexpr int kHandoffProbeTimeoutMs = 2000;
constexpr int kShutdownProbeTimeoutMs = 2000;
// An online snapshot copies the whole database on the engine side, and the
// response carries the vault-file manifest, so the response cap is generous.
// The timeout comes from `UdsControlClient::kSnapshotTimeoutMs` so both sides
// agree on one value.
constexpr std::size_t kSnapshotMaxResponseBytes = 16u << 20;  // 16 MiB
// A catch-up page of sealed events is large; the cap comes from
// `UdsControlClient::kSyncMaxResponseBytes` so both sides agree on one value.
constexpr std::size_t kSyncMaxResponseBytes = 16u << 20;  // 16 MiB
constexpr int kReapPollIntervalMs = 25;
constexpr int kPrivateSocketGraceMs = 3000;
constexpr const char* kPlaceholderPassphrase = "change-me-household-passphrase";
/// Wipes a local copy of a secret on every scope exit, including early
/// returns. Used for the control token copied out from under `mu_` so a
/// snapshot round trip never needs to hold the supervisor lock.
class ScopedTokenWipe {
public:
    explicit ScopedTokenWipe(std::string& value) : value_(value) {}
    ~ScopedTokenWipe() { wipeString(value_); }
    ScopedTokenWipe(const ScopedTokenWipe&) = delete;
    ScopedTokenWipe& operator=(const ScopedTokenWipe&) = delete;

private:
    std::string& value_;
};

constexpr const char* kSupervisorLockName = "supervisor.lock";
constexpr const char* kEngineLogDirName = "logs";
constexpr const char* kEngineLogFileName = "engine.log";

/// Environment entries inherited from the host. Everything else — including any
/// stray `KINDESK_*` variable — is dropped so host state can never override the
/// explicit engine configuration (e.g. `KINDESK_AUTH_DISABLED`).
constexpr const char* kInheritedEnvAllowlist[] = {
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM",
    "HOME", "USER", "LOGNAME", "LD_LIBRARY_PATH", "VIRTUAL_ENV",
};

std::string errnoText(const std::string& what) {
    return what + ": " + std::strerror(errno);
}

bool isAbsolutePath(const std::string& value) {
    return !value.empty() && value.front() == '/';
}

/// True when any `/`-delimited component of `value` is exactly `..`.
bool hasDotDotComponent(const std::string& value) {
    std::size_t pos = 0;
    while (pos <= value.size()) {
        const std::size_t slash = value.find('/', pos);
        const std::string component =
            value.substr(pos, slash == std::string::npos ? std::string::npos : slash - pos);
        if (component == "..") {
            return true;
        }
        if (slash == std::string::npos) {
            break;
        }
        pos = slash + 1;
    }
    return false;
}

std::string parentDir(const std::string& path) {
    const std::size_t slash = path.find_last_of('/');
    if (slash == std::string::npos) {
        return ".";
    }
    if (slash == 0) {
        return "/";
    }
    return path.substr(0, slash);
}

std::string joinPath(const std::string& base, const std::string& leaf) {
    if (base.empty()) {
        return leaf;
    }
    if (base.back() == '/') {
        return base + leaf;
    }
    return base + "/" + leaf;
}

/// Creates `path` with mode 0700, or accepts an existing private directory.
///
/// A pre-existing directory is never chmodded: it is accepted only when it is a
/// real directory (never a symlink), owned by this user, and not group- or
/// world-accessible. Anything else fails closed, so a planted path can neither
/// redirect the vault root nor be silently tightened into something we did not
/// create.
bool ensurePrivateDir(const std::string& path, std::string* error_out) {
    if (path.empty()) {
        *error_out = "directory path is empty";
        return false;
    }

    const int existing = ::open(path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (existing >= 0) {
        struct stat st {};
        const bool ok = ::fstat(existing, &st) == 0;
        ::close(existing);
        if (!ok) {
            *error_out = errnoText("fstat " + path);
            return false;
        }
        if (st.st_uid != ::geteuid()) {
            *error_out = "refusing to use a directory owned by another user: " + path;
            return false;
        }
        if ((st.st_mode & 0777) & 0077) {
            *error_out = "refusing to use a group/world-accessible directory: " + path;
            return false;
        }
        return true;
    }
    if (errno == ELOOP || errno == ENOTDIR) {
        // Linux answers `O_DIRECTORY | O_NOFOLLOW` on a symlink with ENOTDIR
        // (ELOOP on other kernels), so look at the path itself to say *why*.
        const int saved = errno;
        struct stat link_st {};
        if (::lstat(path.c_str(), &link_st) == 0 && S_ISLNK(link_st.st_mode)) {
            *error_out = "refusing to follow a symlink: " + path;
            return false;
        }
        errno = saved;
        *error_out = errnoText("open " + path);
        return false;
    }
    if (errno != ENOENT) {
        *error_out = errnoText("open " + path);
        return false;
    }

    if (::mkdir(path.c_str(), 0700) != 0) {
        if (errno == EEXIST) {
            *error_out = "refusing to use a directory that appeared concurrently: " + path;
            return false;
        }
        *error_out = errnoText("mkdir(0700) " + path);
        return false;
    }
    const int created = ::open(path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (created < 0) {
        *error_out = errnoText("open " + path);
        return false;
    }
    struct stat created_st {};
    const bool fstat_ok = ::fstat(created, &created_st) == 0;
    // Only a directory we just created is ours to chmod.
    const bool chmod_ok = ::fchmod(created, 0700) == 0;
    ::close(created);
    if (!fstat_ok || !chmod_ok) {
        *error_out = errnoText("fchmod(0700) " + path);
        return false;
    }
    if (created_st.st_uid != ::geteuid()) {
        *error_out = "refusing to use a directory owned by another user: " + path;
        return false;
    }
    return true;
}

/// Reads `bytes` CSPRNG bytes from /dev/urandom and renders them as hex.
bool generateHexToken(std::size_t bytes, std::string* hex_out, std::string* error_out) {
    const int fd = ::open("/dev/urandom", O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        *error_out = errnoText("open(/dev/urandom)");
        return false;
    }
    std::vector<unsigned char> buffer(bytes, 0);
    std::size_t filled = 0;
    while (filled < bytes) {
        const ssize_t n = ::read(fd, buffer.data() + filled, bytes - filled);
        if (n > 0) {
            filled += static_cast<std::size_t>(n);
            continue;
        }
        if (n == 0) {
            ::close(fd);
            *error_out = "/dev/urandom returned EOF";
            return false;
        }
        if (errno == EINTR) {
            continue;
        }
        *error_out = errnoText("read(/dev/urandom)");
        ::close(fd);
        return false;
    }
    ::close(fd);

    static const char kHexDigits[] = "0123456789abcdef";
    hex_out->clear();
    hex_out->reserve(bytes * 2);
    for (const unsigned char byte : buffer) {
        hex_out->push_back(kHexDigits[byte >> 4]);
        hex_out->push_back(kHexDigits[byte & 0x0f]);
    }
    std::fill(buffer.begin(), buffer.end(), static_cast<unsigned char>(0));
    return true;
}

/// Builds a duplicate-free `envp` in the parent so the child never allocates.
class EnvBuilder {
public:
    void inherit(const char* name) {
        const char* value = ::getenv(name);
        if (value == nullptr || value[0] == '\0') {
            return;
        }
        set(name, value);
    }

    void set(const std::string& name, const std::string& value) {
        const std::string prefix = name + "=";
        for (std::string& entry : entries_) {
            if (entry.compare(0, prefix.size(), prefix) == 0) {
                entry = prefix + value;
                return;
            }
        }
        entries_.push_back(prefix + value);
    }

    std::vector<char*> pointers() {
        std::vector<char*> out;
        out.reserve(entries_.size() + 1);
        for (std::string& entry : entries_) {
            out.push_back(entry.data());
        }
        out.push_back(nullptr);
        return out;
    }

    /// Wipes every entry (passphrase and control token included) once the child
    /// has its own copy of the environment.
    void wipe() {
        for (std::string& entry : entries_) {
            wipeString(entry);
        }
        entries_.clear();
    }

private:
    std::vector<std::string> entries_;
};

/// Closes every descriptor above stderr so the engine cannot inherit (or write
/// to) a descriptor owned by the Logos host. Async-signal-safe.
void closeInheritedFds(long max_fd) {
#if defined(__linux__) && defined(SYS_close_range)
    if (::syscall(SYS_close_range, 3u, ~0u, 0u) == 0) {
        return;
    }
#endif
    for (long fd = 3; fd < max_fd; ++fd) {
        ::close(static_cast<int>(fd));
    }
}

std::string describeWaitStatus(int status) {
    if (WIFEXITED(status)) {
        return "exited with status " + std::to_string(WEXITSTATUS(status));
    }
    if (WIFSIGNALED(status)) {
        return "killed by signal " + std::to_string(WTERMSIG(status));
    }
    return "ended with an unknown wait status";
}

std::size_t skipJsonWhitespace(const std::string& json, std::size_t pos) {
    while (pos < json.size() &&
           (json[pos] == ' ' || json[pos] == '\t' || json[pos] == '\n' || json[pos] == '\r')) {
        ++pos;
    }
    return pos;
}

/// Extracts a JSON string value for `key` from a flat JSON object.
///
/// Handles the standard escapes a URL can contain. Returns false when the key
/// is absent or the value is not a string.
bool extractJsonString(const std::string& json, const std::string& key, std::string* out) {
    const std::string needle = "\"" + key + "\"";
    std::size_t pos = json.find(needle);
    if (pos == std::string::npos) {
        return false;
    }
    pos += needle.size();
    pos = skipJsonWhitespace(json, pos);
    if (pos >= json.size() || json[pos] != ':') {
        return false;
    }
    pos = skipJsonWhitespace(json, pos + 1);
    if (pos >= json.size() || json[pos] != '"') {
        return false;
    }
    ++pos;
    std::string value;
    while (pos < json.size()) {
        const char c = json[pos];
        if (c == '"') {
            *out = std::move(value);
            return true;
        }
        if (c == '\\') {
            if (pos + 1 >= json.size()) {
                return false;
            }
            const char escape = json[pos + 1];
            pos += 2;
            switch (escape) {
                case '"': value.push_back('"'); break;
                case '\\': value.push_back('\\'); break;
                case '/': value.push_back('/'); break;
                case 'b': value.push_back('\b'); break;
                case 'f': value.push_back('\f'); break;
                case 'n': value.push_back('\n'); break;
                case 'r': value.push_back('\r'); break;
                case 't': value.push_back('\t'); break;
                case 'u': {
                    if (pos + 4 > json.size()) {
                        return false;
                    }
                    unsigned int code = 0;
                    for (std::size_t i = 0; i < 4; ++i) {
                        const char digit = json[pos + i];
                        unsigned int nibble = 0;
                        if (digit >= '0' && digit <= '9') {
                            nibble = static_cast<unsigned int>(digit - '0');
                        } else if (digit >= 'a' && digit <= 'f') {
                            nibble = static_cast<unsigned int>(digit - 'a' + 10);
                        } else if (digit >= 'A' && digit <= 'F') {
                            nibble = static_cast<unsigned int>(digit - 'A' + 10);
                        } else {
                            return false;
                        }
                        code = code * 16 + nibble;
                    }
                    pos += 4;
                    if (code > 0x7f) {
                        return false;  // a handoff URL is plain ASCII
                    }
                    value.push_back(static_cast<char>(code));
                    break;
                }
                default:
                    return false;
            }
            continue;
        }
        value.push_back(c);
        ++pos;
    }
    return false;
}

/// Reads the bare (non-string) JSON value token that follows `"key":`.
bool extractJsonScalar(const std::string& json, const std::string& key, std::string* out) {
    const std::string needle = "\"" + key + "\"";
    std::size_t pos = json.find(needle);
    if (pos == std::string::npos) {
        return false;
    }
    pos = skipJsonWhitespace(json, pos + needle.size());
    if (pos >= json.size() || json[pos] != ':') {
        return false;
    }
    pos = skipJsonWhitespace(json, pos + 1);
    if (pos >= json.size() || json[pos] == '"') {
        return false;
    }
    std::size_t end = pos;
    while (end < json.size() && json[end] != ',' && json[end] != '}' && json[end] != ']' &&
           json[end] != ' ' && json[end] != '\t' && json[end] != '\n' && json[end] != '\r') {
        ++end;
    }
    if (end == pos) {
        return false;
    }
    *out = json.substr(pos, end - pos);
    return true;
}

bool jsonBoolIsTrue(const std::string& json, const std::string& key) {
    std::string token;
    return extractJsonScalar(json, key, &token) && token == "true";
}

bool jsonIntEquals(const std::string& json, const std::string& key, long long expected) {
    std::string token;
    if (!extractJsonScalar(json, key, &token) || token.empty() || token.size() > 18) {
        return false;
    }
    long long value = 0;
    for (const char c : token) {
        if (c < '0' || c > '9') {
            return false;
        }
        value = value * 10 + (c - '0');
    }
    return value == expected;
}

/// Opens (creating when needed) the 0600 engine log the child's stdout and
/// stderr are redirected to. Called before `fork()` so the child only has to
/// `dup2()` it.
bool openEngineLog(const std::string& path, int* fd_out, std::string* error_out) {
    const int fd = ::open(path.c_str(), O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC | O_NOFOLLOW,
                          0600);
    if (fd < 0) {
        *error_out = errnoText("open " + path);
        return false;
    }
    struct stat st {};
    if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_uid != ::geteuid()) {
        ::close(fd);
        *error_out = "refusing to log to a file that is not a regular file we own: " + path;
        return false;
    }
    if (::fchmod(fd, 0600) != 0) {
        *error_out = errnoText("fchmod(0600) " + path);
        ::close(fd);
        return false;
    }
    if (fd <= STDERR_FILENO) {
        const int moved = ::fcntl(fd, F_DUPFD_CLOEXEC, STDERR_FILENO + 1);
        ::close(fd);
        if (moved < 0) {
            *error_out = errnoText("fcntl(F_DUPFD_CLOEXEC) " + path);
            return false;
        }
        *fd_out = moved;
        return true;
    }
    *fd_out = fd;
    return true;
}

}  // namespace

EngineSupervisor::~EngineSupervisor() {
    stop();
    wipeString(config_.auth_passphrase);
}

bool EngineSupervisor::configure(const EngineConfig& config, std::string& error_out) {
    std::lock_guard<std::mutex> lock(mu_);
    error_out.clear();
    if (isRunningLocked()) {
        error_out = "refusing to reconfigure while the engine is running";
        return false;
    }
    wipeString(config_.auth_passphrase);
    config_ = config;
    return true;
}

EngineConfig EngineSupervisor::config() const {
    std::lock_guard<std::mutex> lock(mu_);
    return config_;
}

std::string EngineSupervisor::resolvedUdsPath() const {
    std::lock_guard<std::mutex> lock(mu_);
    return resolvedUdsPathLocked();
}

std::string EngineSupervisor::resolvedUdsPathLocked() const {
    if (!config_.uds_path.empty()) {
        return config_.uds_path;
    }
    if (config_.data_dir.empty()) {
        return std::string();
    }
    return joinPath(config_.data_dir, "run/control.sock");
}

pid_t EngineSupervisor::pid() const {
    std::lock_guard<std::mutex> lock(mu_);
    return pid_;
}

bool EngineSupervisor::validateHandoffUrl(const std::string& url, std::uint16_t port) {
    const std::string prefix = "http://127.0.0.1:" + std::to_string(static_cast<unsigned>(port)) +
                               "/api/auth/handoff?token=";
    if (url.size() <= prefix.size() || url.compare(0, prefix.size(), prefix) != 0) {
        return false;
    }
    const std::string token = url.substr(prefix.size());
    if (token.size() < kMinHandoffTokenLength) {
        return false;
    }
    for (const char c : token) {
        const bool allowed = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') ||
                             (c >= '0' && c <= '9') || c == '_' || c == '-';
        if (!allowed) {
            return false;
        }
    }
    return true;
}

bool EngineSupervisor::validateLocked(std::string& error_out) const {
    const auto requireAbsolute = [&error_out](const std::string& value, const char* field) {
        if (value.empty()) {
            error_out = std::string(field) + " is empty";
            return false;
        }
        if (value.find('\0') != std::string::npos) {
            error_out = std::string(field) + " contains a NUL byte";
            return false;
        }
        if (!isAbsolutePath(value)) {
            error_out = std::string(field) + " must be an absolute path";
            return false;
        }
        if (hasDotDotComponent(value)) {
            error_out = std::string(field) + " must not contain a \"..\" path component";
            return false;
        }
        return true;
    };

    if (!requireAbsolute(config_.python_executable, "python_executable")) {
        return false;
    }
    struct stat st {};
    if (::stat(config_.python_executable.c_str(), &st) != 0) {
        error_out = "python_executable not found: " + config_.python_executable;
        return false;
    }
    if (!S_ISREG(st.st_mode)) {
        error_out = "python_executable is not a regular file: " + config_.python_executable;
        return false;
    }
    if (::access(config_.python_executable.c_str(), X_OK) != 0) {
        error_out = "python_executable is not executable: " + config_.python_executable;
        return false;
    }
    if (!requireAbsolute(config_.working_dir, "working_dir")) {
        return false;
    }
    struct stat dir_st {};
    if (::stat(config_.working_dir.c_str(), &dir_st) != 0 || !S_ISDIR(dir_st.st_mode)) {
        error_out = "working_dir is not an existing directory: " + config_.working_dir;
        return false;
    }
    if (!requireAbsolute(config_.data_dir, "data_dir")) {
        return false;
    }
    if (!config_.uds_path.empty() && !requireAbsolute(config_.uds_path, "uds_path")) {
        return false;
    }
    if (config_.auth_passphrase.size() < kMinPassphraseLength) {
        error_out = "auth_passphrase must be at least " + std::to_string(kMinPassphraseLength) +
                    " characters";
        return false;
    }
    if (config_.auth_passphrase == kPlaceholderPassphrase) {
        error_out = "auth_passphrase is the shipped placeholder; the engine refuses to boot with it";
        return false;
    }
    if (config_.auth_passphrase.find('\0') != std::string::npos) {
        error_out = "auth_passphrase contains a NUL byte";
        return false;
    }
    if (config_.port == 0) {
        error_out = "port must be between 1 and 65535";
        return false;
    }
    if (config_.startup_timeout_ms <= 0 || config_.shutdown_timeout_ms <= 0) {
        error_out = "startup_timeout_ms and shutdown_timeout_ms must be positive";
        return false;
    }
    return true;
}

bool EngineSupervisor::waitForPrivateSocketLocked(const std::string& path, int grace_ms,
                                                  dev_t* dev_out, ino_t* ino_out) const {
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(grace_ms);
    while (true) {
        struct stat st {};
        if (::lstat(path.c_str(), &st) == 0 && S_ISSOCK(st.st_mode) &&
            st.st_uid == ::geteuid() && (st.st_mode & 0777) == 0600) {
            *dev_out = st.st_dev;
            *ino_out = st.st_ino;
            return true;
        }
        if (std::chrono::steady_clock::now() >= deadline) {
            return false;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(kReapPollIntervalMs));
    }
}

bool EngineSupervisor::reapUntilLocked(std::chrono::steady_clock::time_point deadline) {
    while (true) {
        int status = 0;
        const pid_t reaped = ::waitpid(pid_, &status, WNOHANG);
        if (reaped == pid_) {
            recordExitStatusLocked(status);
            pid_ = -1;
            pgid_ = -1;
            return true;
        }
        if (reaped < 0) {
            if (errno == EINTR) {
                continue;
            }
            if (errno == ECHILD) {
                pid_ = -1;  // reaped elsewhere (e.g. host set SIGCHLD to SIG_IGN)
                pgid_ = -1;
                return true;
            }
            return false;
        }
        if (std::chrono::steady_clock::now() >= deadline) {
            return false;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(kReapPollIntervalMs));
    }
}

void EngineSupervisor::recordExitStatusLocked(int status) const {
    last_exit_known_ = true;
    if (WIFEXITED(status)) {
        last_exit_code_ = WEXITSTATUS(status);
        last_exit_signal_ = 0;
    } else if (WIFSIGNALED(status)) {
        last_exit_code_ = -1;
        last_exit_signal_ = WTERMSIG(status);
    } else {
        last_exit_code_ = -1;
        last_exit_signal_ = 0;
    }
}

void EngineSupervisor::unlinkSocketIfPresentLocked() const {
    if (!owns_socket_) {
        return;  // we never proved this socket is ours
    }
    const std::string uds = resolvedUdsPathLocked();
    if (uds.empty()) {
        return;
    }
    struct stat st {};
    if (::lstat(uds.c_str(), &st) != 0 || !S_ISSOCK(st.st_mode)) {
        return;  // never delete anything that is not a socket
    }
    if (st.st_dev != socket_dev_ || st.st_ino != socket_ino_) {
        return;  // a different socket now lives at this path: leave it alone
    }
    ::unlink(uds.c_str());
}

void EngineSupervisor::releaseLockLocked() const {
    if (lock_fd_ >= 0) {
        ::close(lock_fd_);  // closing the descriptor drops the flock
        lock_fd_ = -1;
    }
}

void EngineSupervisor::finishStopLocked() {
    pid_ = -1;
    pgid_ = -1;
    wipeString(control_token_);
    unlinkSocketIfPresentLocked();
    owns_socket_ = false;
    socket_dev_ = 0;
    socket_ino_ = 0;
    releaseLockLocked();
}

bool EngineSupervisor::acquireLockLocked(std::string& error_out) {
    if (lock_fd_ >= 0) {
        return true;
    }
    const std::string path = joinPath(config_.data_dir, kSupervisorLockName);
    const int fd = ::open(path.c_str(), O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0) {
        error_out = errnoText("open " + path);
        return false;
    }
    struct stat st {};
    if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_uid != ::geteuid()) {
        ::close(fd);
        error_out = "refusing to lock a file that is not a regular file we own: " + path;
        return false;
    }
    if (::fchmod(fd, 0600) != 0) {
        error_out = errnoText("fchmod(0600) " + path);
        ::close(fd);
        return false;
    }
    if (::flock(fd, LOCK_EX | LOCK_NB) != 0) {
        const int saved = errno;
        ::close(fd);
        if (saved == EWOULDBLOCK || saved == EAGAIN || saved == EACCES) {
            error_out = "another supervisor already holds " + path;
        } else {
            errno = saved;
            error_out = errnoText("flock " + path);
        }
        return false;
    }
    // The lock file is deliberately never unlinked: unlinking it would let a
    // second supervisor lock a different inode.
    lock_fd_ = fd;
    return true;
}

bool EngineSupervisor::isRunning() const {
    std::lock_guard<std::mutex> lock(mu_);
    return isRunningLocked();
}

void EngineSupervisor::setRunningForTesting(bool running) {
    std::lock_guard<std::mutex> lock(mu_);
    test_running_ = running ? 1 : 0;
}

bool EngineSupervisor::isRunningLocked() const {
    if (test_running_ >= 0) {
        return test_running_ != 0;
    }
    if (pid_ <= 0) {
        return false;
    }
    int status = 0;
    const pid_t reaped = ::waitpid(pid_, &status, WNOHANG);
    if (reaped == pid_) {
        // Crash reporting: record how it died, drop the secret, free the lock.
        recordExitStatusLocked(status);
        pid_ = -1;
        pgid_ = -1;
        wipeString(control_token_);
        releaseLockLocked();
        return false;
    }
    if (reaped < 0 && errno == ECHILD) {
        pid_ = -1;
        pgid_ = -1;
        wipeString(control_token_);
        releaseLockLocked();
        return false;
    }
    return true;
}

void EngineSupervisor::signalEngineLocked(int signal_number) const {
    if (pid_ <= 0) {
        return;
    }
    if (pgid_ > 0 && pgid_ == pid_) {
        // The engine leads its own process group: signal the whole group so no
        // grandchild survives the shutdown ladder.
        ::kill(-pgid_, signal_number);
        return;
    }
    ::kill(pid_, signal_number);
}

bool EngineSupervisor::start(std::string& error_out) {
    std::lock_guard<std::mutex> lock(mu_);
    return startLocked(error_out);
}

bool EngineSupervisor::startLocked(std::string& error_out) {
    error_out.clear();
    if (isRunningLocked()) {
        error_out =
            "engine is already running (pid " + std::to_string(static_cast<long long>(pid_)) + ")";
        return false;
    }
    finishStopLocked();

    std::string error;
    if (!validateLocked(error)) {
        error_out = error;
        return false;
    }
    const std::string uds = resolvedUdsPathLocked();
    if (!UdsControlClient::validateSocketPath(uds, &error)) {
        error_out = error;
        return false;
    }
    if (!ensurePrivateDir(config_.data_dir, &error)) {
        error_out = "data_dir: " + error;
        return false;
    }
    if (!ensurePrivateDir(joinPath(config_.data_dir, "tmp"), &error)) {
        error_out = "data_dir/tmp: " + error;
        return false;
    }
    if (!ensurePrivateDir(parentDir(uds), &error)) {
        error_out = "control socket parent: " + error;
        return false;
    }
    const std::string log_dir = joinPath(config_.data_dir, kEngineLogDirName);
    if (!ensurePrivateDir(log_dir, &error)) {
        error_out = "data_dir/logs: " + error;
        return false;
    }
    int log_fd = -1;
    if (!openEngineLog(joinPath(log_dir, kEngineLogFileName), &log_fd, &error)) {
        error_out = "engine log: " + error;
        return false;
    }

    // Single instance: hold <data_dir>/supervisor.lock until finishStop().
    if (!acquireLockLocked(error)) {
        ::close(log_fd);
        error_out = error;
        return false;
    }

    std::string token;
    if (!generateHexToken(kControlTokenBytes, &token, &error)) {
        ::close(log_fd);
        error_out = error;
        finishStopLocked();
        return false;
    }

    // Everything the child touches is built here, before fork(): the child must
    // not allocate (malloc is not async-signal-safe) and must not see a shell.
    std::string argv0 = config_.python_executable;
    std::string dash_m = "-m";
    std::string module = "backend.launcher";
    std::vector<char*> argv = {argv0.data(), dash_m.data(), module.data(), nullptr};

    EnvBuilder env;
    for (const char* name : kInheritedEnvAllowlist) {
        const std::string_view key(name);
        if (config_.bundled_python && (key == "LD_LIBRARY_PATH" || key == "VIRTUAL_ENV")) {
            continue;
        }
        env.inherit(name);
    }
    env.set("TMPDIR", joinPath(config_.data_dir, "tmp"));
    env.set("KINDESK_LOGOS_MODE", "1");
    env.set("KINDESK_DISABLE_DOTENV", "1");
    env.set("KINDESK_DATA_DIR", config_.data_dir);
    env.set("KINDESK_UDS_PATH", uds);
    env.set("KINDESK_CONTROL_TOKEN", token);
    env.set("KINDESK_PORT", std::to_string(static_cast<unsigned>(config_.port)));
    env.set("KINDESK_AUTH_PASSPHRASE", config_.auth_passphrase);
    env.set("PYTHONNOUSERSITE", "1");
    env.set("PYTHONUNBUFFERED", "1");
    // The app may run from Basecamp's module folder, whose files must not change.
    env.set("PYTHONDONTWRITEBYTECODE", "1");
    std::vector<char*> envp = env.pointers();

    const std::string& python = config_.python_executable;
    const std::string& working_dir = config_.working_dir;
    const pid_t parent_pid = ::getpid();
    long open_max = ::sysconf(_SC_OPEN_MAX);
    if (open_max < 0) {
        open_max = 1024;
    }
    if (open_max > 65536) {
        open_max = 65536;
    }

    // Block every signal across fork() so the child can never be delivered a
    // host signal (or run a host handler) between fork() and execve().
    sigset_t all_set;
    sigset_t old_set;
    sigfillset(&all_set);
    const int mask_rc = ::pthread_sigmask(SIG_BLOCK, &all_set, &old_set);

    const pid_t child = ::fork();
    if (child < 0) {
        if (mask_rc == 0) {
            ::pthread_sigmask(SIG_SETMASK, &old_set, nullptr);
        }
        error_out = errnoText("fork");
        ::close(log_fd);
        wipeString(token);
        env.wipe();
        finishStopLocked();
        return false;
    }
    if (child == 0) {
        // ---- child: async-signal-safe calls only, no allocation, no logging ----
        ::umask(0077);
        // Own process group: the shutdown ladder signals -pgid, so grandchildren
        // of the engine can never be orphaned.
        ::setpgid(0, 0);

        // The host may ignore, block, or handle signals; the engine must start
        // from a clean, default disposition for every signal it can receive.
        struct sigaction dfl {};
        dfl.sa_handler = SIG_DFL;
        sigemptyset(&dfl.sa_mask);
        for (int signal_number = 1; signal_number < NSIG; ++signal_number) {
            if (signal_number == SIGKILL || signal_number == SIGSTOP) {
                continue;
            }
            ::sigaction(signal_number, &dfl, nullptr);
        }

        if (::chdir(working_dir.c_str()) != 0) {
            ::_exit(126);
        }

        const int devnull = ::open("/dev/null", O_RDONLY);
        if (devnull >= 0 && devnull != STDIN_FILENO) {
            ::dup2(devnull, STDIN_FILENO);
        }
        if (log_fd != STDOUT_FILENO) {
            ::dup2(log_fd, STDOUT_FILENO);
        }
        if (log_fd != STDERR_FILENO) {
            ::dup2(log_fd, STDERR_FILENO);
        }
        // Everything above stderr (including the original log and /dev/null
        // descriptors) is closed before execve.
        closeInheritedFds(open_max);

#if defined(__linux__)
        // A crashed kindesk_core must never orphan the engine.
        if (::prctl(PR_SET_PDEATHSIG, SIGTERM) != 0) {
            ::_exit(125);
        }
#endif
        if (::getppid() != parent_pid) {
            ::_exit(1);  // the parent died between fork() and prctl()
        }

        sigset_t empty_set;
        sigemptyset(&empty_set);
        ::pthread_sigmask(SIG_SETMASK, &empty_set, nullptr);

        ::execve(python.c_str(), argv.data(), envp.data());
        ::_exit(127);
    }

    // ---- parent ----
    if (mask_rc == 0) {
        ::pthread_sigmask(SIG_SETMASK, &old_set, nullptr);
    }
    ::close(log_fd);
    // Race-free: the child does the same call; whichever runs first wins.
    ::setpgid(child, child);
    pid_ = child;
    pgid_ = child;
    control_token_ = token;
    wipeString(token);
    env.wipe();

    UdsControlClient client(uds, control_token_);
    client.setTimeoutMs(kStartupProbeTimeoutMs);
    const auto deadline =
        std::chrono::steady_clock::now() + std::chrono::milliseconds(config_.startup_timeout_ms);
    std::string last_error = "control socket did not answer";

    while (true) {
        int status = 0;
        const pid_t reaped = ::waitpid(pid_, &status, WNOHANG);
        if (reaped == pid_) {
            recordExitStatusLocked(status);
            error_out = "engine exited during startup: " + describeWaitStatus(status);
            finishStopLocked();
            return false;
        }
        if (reaped < 0 && errno == ECHILD) {
            error_out = "engine was reaped by the host before startup completed";
            finishStopLocked();
            return false;
        }

        const HttpResponse health = client.health();
        if (health.error.empty() && health.status_code == 200) {
            if (!jsonBoolIsTrue(health.body, "logos_mode") ||
                !jsonIntEquals(health.body, "port",
                               static_cast<long long>(config_.port))) {
                last_error = "control health did not confirm logos_mode and port " +
                             std::to_string(static_cast<unsigned>(config_.port));
                break;
            }
            dev_t socket_dev = 0;
            ino_t socket_ino = 0;
            if (waitForPrivateSocketLocked(uds, kPrivateSocketGraceMs, &socket_dev,
                                           &socket_ino)) {
                // Only now is the socket provably ours: 0600, owned by this user.
                socket_dev_ = socket_dev;
                socket_ino_ = socket_ino;
                owns_socket_ = true;
                return true;
            }
            last_error = "control socket never became a 0600 socket owned by this user";
            break;
        }
        if (health.status_code == 401 || health.status_code == 403) {
            last_error = "control plane rejected the supervisor token (HTTP " +
                         std::to_string(health.status_code) + ")";
            break;
        }
        last_error = health.error.empty()
                         ? "control health returned HTTP " + std::to_string(health.status_code)
                         : health.error;
        if (std::chrono::steady_clock::now() >= deadline) {
            break;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(kStartupPollIntervalMs));
    }

    error_out = "engine did not become healthy within " +
                std::to_string(config_.startup_timeout_ms) + " ms: " + last_error;
    stopLocked();
    return false;
}

bool EngineSupervisor::stop() {
    std::lock_guard<std::mutex> lock(mu_);
    return stopLocked();
}

bool EngineSupervisor::stopLocked() {
    const pid_t child = pid_;
    if (child <= 0) {
        finishStopLocked();
        return true;
    }

    bool graceful_requested = false;
    if (!control_token_.empty()) {
        UdsControlClient client(resolvedUdsPathLocked(), control_token_);
        client.setTimeoutMs(kShutdownProbeTimeoutMs);
        const HttpResponse response = client.shutdown();
        graceful_requested = response.error.empty() && response.status_code == 200;
    }

    const auto now = std::chrono::steady_clock::now();
    const auto hard_deadline = now + std::chrono::milliseconds(config_.shutdown_timeout_ms);
    if (graceful_requested) {
        // Give the engine a grace window to unwind its lifespan on its own.
        const int grace_ms = std::min(config_.shutdown_timeout_ms / 4, kPrivateSocketGraceMs);
        if (reapUntilLocked(now + std::chrono::milliseconds(grace_ms))) {
            finishStopLocked();
            return true;
        }
    }

    signalEngineLocked(SIGTERM);  // best effort: the reap loop below is authoritative
    if (reapUntilLocked(hard_deadline)) {
        finishStopLocked();
        return true;
    }

    signalEngineLocked(SIGKILL);
    int status = 0;
    while (true) {
        const pid_t reaped = ::waitpid(child, &status, 0);
        if (reaped == child) {
            recordExitStatusLocked(status);
            break;
        }
        if (reaped < 0 && errno == EINTR) {
            continue;
        }
        if (reaped < 0 && errno == ECHILD) {
            break;  // already reaped elsewhere
        }
        return false;  // state left intact so a later stop() can retry
    }
    finishStopLocked();
    return true;
}

std::string EngineSupervisor::statusJson() const {
    std::lock_guard<std::mutex> lock(mu_);
    const bool running = isRunningLocked();
    bool health_ok = false;
    if (running) {
        UdsControlClient client(resolvedUdsPathLocked(), control_token_);
        client.setTimeoutMs(kStatusProbeTimeoutMs);
        const HttpResponse response = client.health();
        health_ok = response.error.empty() && response.status_code == 200;
    }

    std::string json;
    json.reserve(240);
    json += "{\"running\":";
    json += running ? "true" : "false";
    json += ",\"pid\":";
    json += std::to_string(running ? static_cast<long long>(pid_) : -1LL);
    json += ",\"host\":\"127.0.0.1\"";
    json += ",\"port\":";
    json += std::to_string(static_cast<unsigned>(config_.port));
    json += ",\"health_ok\":";
    json += health_ok ? "true" : "false";
    json += ",\"last_exit\":";
    if (last_exit_known_) {
        json += "{\"code\":";
        json += std::to_string(last_exit_code_);
        json += ",\"signal\":";
        json += std::to_string(last_exit_signal_);
        json += "}";
    } else {
        json += "null";
    }
    json += "}";
    return json;
}

bool EngineSupervisor::requestLoginHandoffUrl(std::string& url_out,
                                              std::string& error_out) const {
    std::lock_guard<std::mutex> lock(mu_);
    url_out.clear();
    error_out.clear();
    if (!isRunningLocked()) {
        error_out = "engine is not running";
        return false;
    }
    UdsControlClient client(resolvedUdsPathLocked(), control_token_);
    client.setTimeoutMs(kHandoffProbeTimeoutMs);
    HttpResponse response = client.requestLoginHandoff();
    if (!response.error.empty()) {
        error_out = "control login-handoff request failed: " + response.error;
        wipeString(response.body);
        return false;
    }
    if (response.status_code != 200) {
        error_out =
            "control login-handoff returned HTTP " + std::to_string(response.status_code);
        wipeString(response.body);
        return false;
    }
    std::string url;
    const bool extracted = extractJsonString(response.body, "url", &url);
    wipeString(response.body);  // the body carries the single-use token
    if (!extracted) {
        error_out = "control login-handoff response has no usable \"url\" field";
        return false;
    }
    if (!validateHandoffUrl(url, config_.port)) {
        wipeString(url);
        error_out = "refusing a login handoff URL that is not this engine's loopback handoff";
        return false;
    }
    url_out = std::move(url);
    return true;
}

bool EngineSupervisor::browserIdleMs(std::uint64_t& idle_ms_out) const {
    std::string uds_path;
    std::string token;
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!isRunningLocked()) {
            return false;
        }
        uds_path = resolvedUdsPathLocked();
        token = control_token_;
    }
    const ScopedTokenWipe token_wipe(token);
    UdsControlClient client(uds_path, token);
    client.setTimeoutMs(2000);
    const HttpResponse response = client.health();
    if (!response.error.empty() || response.status_code != 200) {
        return false;
    }
    JsonValue root;
    std::string error;
    JsonParser parser(response.body);
    std::size_t idle = 0;
    if (!parser.parse(root, error) || !jsonSize(root, "user_idle_ms", &idle)) {
        return false;
    }
    idle_ms_out = static_cast<std::uint64_t>(idle);
    return true;
}

bool EngineSupervisor::requestSnapshotJson(std::string& json_out, std::string& error_out) const {
    json_out.clear();
    error_out.clear();
    // `mu_` is held only long enough to read the state the round trip needs, so
    // `stop()` and `isRunning()` are never blocked by a slow snapshot.
    std::string uds_path;
    std::string token;
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!isRunningLocked()) {
            error_out = "engine is not running";
            return false;
        }
        uds_path = resolvedUdsPathLocked();
        token = control_token_;
    }
    const ScopedTokenWipe token_wipe(token);
    UdsControlClient client(uds_path, token);
    client.setTimeoutMs(UdsControlClient::kSnapshotTimeoutMs);
    client.setMaxResponseBytes(kSnapshotMaxResponseBytes);
    HttpResponse response = client.createSnapshot();
    if (!response.error.empty()) {
        error_out = "control snapshot request failed: " + response.error;
        wipeString(response.body);
        return false;
    }
    if (response.status_code != 200) {
        error_out = "control snapshot returned HTTP " + std::to_string(response.status_code);
        wipeString(response.body);
        return false;
    }
    json_out = std::move(response.body);
    return true;
}

bool EngineSupervisor::deleteSnapshot(const std::string& snapshot_id,
                                      std::string& error_out) const {
    error_out.clear();
    // `mu_` is held only long enough to read the state the round trip needs, so
    // `stop()` and `isRunning()` are never blocked by a slow delete.
    std::string uds_path;
    std::string token;
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!isRunningLocked()) {
            error_out = "engine is not running";
            return false;
        }
        uds_path = resolvedUdsPathLocked();
        token = control_token_;
    }
    const ScopedTokenWipe token_wipe(token);
    UdsControlClient client(uds_path, token);
    client.setTimeoutMs(UdsControlClient::kSnapshotTimeoutMs);
    client.setMaxResponseBytes(kSnapshotMaxResponseBytes);
    HttpResponse response = client.deleteSnapshot(snapshot_id);
    if (!response.error.empty()) {
        error_out = "control snapshot delete failed: " + response.error;
        return false;
    }
    if (response.status_code != 200) {
        error_out = "control snapshot delete returned HTTP " +
                    std::to_string(response.status_code);
        return false;
    }
    return true;
}


bool EngineSupervisor::pullSyncEventsJson(std::int64_t after_seq, int limit,
                                          std::string& json_out, std::string& error_out) const {
    json_out.clear();
    error_out.clear();
    // `mu_` is held only long enough to read the state the round trip needs, so
    // `stop()` and `isRunning()` are never blocked by a slow catch-up.
    std::string uds_path;
    std::string token;
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!isRunningLocked()) {
            error_out = "engine is not running";
            return false;
        }
        uds_path = resolvedUdsPathLocked();
        token = control_token_;
    }
    const ScopedTokenWipe token_wipe(token);
    UdsControlClient client(uds_path, token);
    client.setTimeoutMs(UdsControlClient::kSyncTimeoutMs);
    client.setMaxResponseBytes(kSyncMaxResponseBytes);
    HttpResponse response = client.pullSyncEvents(after_seq, limit);
    if (!response.error.empty()) {
        error_out = "control sync pull failed: " + response.error;
        wipeString(response.body);
        return false;
    }
    if (response.status_code != 200) {
        error_out = "control sync pull returned HTTP " + std::to_string(response.status_code);
        wipeString(response.body);
        return false;
    }
    json_out = std::move(response.body);
    return true;
}

bool EngineSupervisor::pullSyncEventIdsJson(std::int64_t after_seq, int limit,
                                            std::string& json_out,
                                            std::string& error_out) const {
    json_out.clear();
    error_out.clear();
    std::string uds_path;
    std::string token;
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!isRunningLocked()) {
            error_out = "engine is not running";
            return false;
        }
        uds_path = resolvedUdsPathLocked();
        token = control_token_;
    }
    const ScopedTokenWipe token_wipe(token);
    UdsControlClient client(uds_path, token);
    client.setTimeoutMs(UdsControlClient::kSyncTimeoutMs);
    client.setMaxResponseBytes(kSyncMaxResponseBytes);
    HttpResponse response = client.pullSyncEventIds(after_seq, limit);
    if (!response.error.empty()) {
        error_out = "control sync event-id pull failed: " + response.error;
        wipeString(response.body);
        return false;
    }
    if (response.status_code != 200) {
        error_out =
            "control sync event-id pull returned HTTP " + std::to_string(response.status_code);
        wipeString(response.body);
        return false;
    }
    json_out = std::move(response.body);
    return true;
}

bool EngineSupervisor::applySyncEventsJson(const std::string& body_json,
                                           std::string& response_out,
                                           std::string& error_out) const {
    response_out.clear();
    error_out.clear();
    std::string uds_path;
    std::string token;
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!isRunningLocked()) {
            error_out = "engine is not running";
            return false;
        }
        uds_path = resolvedUdsPathLocked();
        token = control_token_;
    }
    const ScopedTokenWipe token_wipe(token);
    UdsControlClient client(uds_path, token);
    client.setTimeoutMs(UdsControlClient::kSyncTimeoutMs);
    client.setMaxResponseBytes(kSyncMaxResponseBytes);
    HttpResponse response = client.applySyncEvents(body_json);
    if (!response.error.empty()) {
        error_out = "control sync apply failed: " + response.error;
        wipeString(response.body);
        return false;
    }
    if (response.status_code != 200) {
        error_out = "control sync apply returned HTTP " + std::to_string(response.status_code);
        wipeString(response.body);
        return false;
    }
    response_out = std::move(response.body);
    return true;
}

bool EngineSupervisor::triggerSyncGenesis(std::string& response_out,
                                          std::string& error_out) const {
    response_out.clear();
    error_out.clear();
    std::string uds_path;
    std::string token;
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!isRunningLocked()) {
            error_out = "engine is not running";
            return false;
        }
        uds_path = resolvedUdsPathLocked();
        token = control_token_;
    }
    const ScopedTokenWipe token_wipe(token);
    UdsControlClient client(uds_path, token);
    client.setTimeoutMs(UdsControlClient::kSyncGenesisTimeoutMs);
    client.setMaxResponseBytes(kSyncMaxResponseBytes);
    HttpResponse response = client.triggerSyncGenesis();
    if (!response.error.empty()) {
        error_out = "control sync genesis failed: " + response.error;
        wipeString(response.body);
        return false;
    }
    if (response.status_code != 200) {
        error_out = "control sync genesis returned HTTP " + std::to_string(response.status_code);
        wipeString(response.body);
        return false;
    }
    response_out = std::move(response.body);
    return true;
}

bool EngineSupervisor::listMissingFiles(const std::string& after, int limit,
                                        std::string& json_out, std::string& error_out) const {
    json_out.clear();
    error_out.clear();
    std::string uds_path;
    std::string token;
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!isRunningLocked()) {
            error_out = "engine is not running";
            return false;
        }
        uds_path = resolvedUdsPathLocked();
        token = control_token_;
    }
    const ScopedTokenWipe token_wipe(token);
    UdsControlClient client(uds_path, token);
    client.setTimeoutMs(UdsControlClient::kSyncTimeoutMs);
    client.setMaxResponseBytes(UdsControlClient::kSyncMaxResponseBytes);
    HttpResponse response = client.listMissingFiles(after, limit);
    if (!response.error.empty()) {
        error_out = "control file missing-list failed: " + response.error;
        wipeString(response.body);
        return false;
    }
    if (response.status_code != 200) {
        error_out = "control file missing-list returned HTTP " +
                    std::to_string(response.status_code);
        wipeString(response.body);
        return false;
    }
    json_out = std::move(response.body);
    return true;
}

bool EngineSupervisor::describeFiles(const std::vector<std::string>& keys,
                                     std::string& json_out, std::string& error_out) const {
    json_out.clear();
    error_out.clear();
    std::string uds_path;
    std::string token;
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!isRunningLocked()) {
            error_out = "engine is not running";
            return false;
        }
        uds_path = resolvedUdsPathLocked();
        token = control_token_;
    }
    const ScopedTokenWipe token_wipe(token);
    UdsControlClient client(uds_path, token);
    client.setTimeoutMs(UdsControlClient::kSyncTimeoutMs);
    client.setMaxResponseBytes(UdsControlClient::kSyncMaxResponseBytes);
    HttpResponse response = client.describeFiles(keys);
    if (!response.error.empty()) {
        error_out = "control file describe failed: " + response.error;
        wipeString(response.body);
        return false;
    }
    if (response.status_code != 200) {
        error_out = "control file describe returned HTTP " +
                    std::to_string(response.status_code);
        wipeString(response.body);
        return false;
    }
    json_out = std::move(response.body);
    return true;
}

bool EngineSupervisor::readFilePiece(const std::string& key, std::uint64_t offset,
                                     std::uint32_t length, std::string& bytes_out,
                                     std::string& error_out,
                                     bool* not_found_out) const {
    bytes_out.clear();
    error_out.clear();
    if (not_found_out != nullptr) {
        *not_found_out = false;
    }
    std::string uds_path;
    std::string token;
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!isRunningLocked()) {
            error_out = "engine is not running";
            return false;
        }
        uds_path = resolvedUdsPathLocked();
        token = control_token_;
    }
    const ScopedTokenWipe token_wipe(token);
    UdsControlClient client(uds_path, token);
    client.setTimeoutMs(UdsControlClient::kSyncTimeoutMs);
    client.setMaxResponseBytes(UdsControlClient::kFilePieceMaxBytes);
    HttpResponse response = client.readFilePiece(key, offset, length);
    if (!response.error.empty()) {
        error_out = "control file piece read failed: " + response.error;
        wipeString(response.body);
        return false;
    }
    if (response.status_code == 404) {
        if (not_found_out != nullptr) {
            *not_found_out = true;
        }
        error_out = "file not held";
        wipeString(response.body);
        return false;
    }
    if (response.status_code != 200) {
        error_out = "control file piece read returned HTTP " +
                    std::to_string(response.status_code);
        wipeString(response.body);
        return false;
    }
    bytes_out = std::move(response.body);
    return true;
}

bool EngineSupervisor::submitFilePiece(const std::string& key, const std::string& sha256,
                                       std::uint64_t total, std::uint64_t offset,
                                       std::span<const std::uint8_t> body,
                                       std::string& response_out, std::string& error_out) const {
    response_out.clear();
    error_out.clear();
    std::string uds_path;
    std::string token;
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!isRunningLocked()) {
            error_out = "engine is not running";
            return false;
        }
        uds_path = resolvedUdsPathLocked();
        token = control_token_;
    }
    const ScopedTokenWipe token_wipe(token);
    UdsControlClient client(uds_path, token);
    client.setTimeoutMs(UdsControlClient::kSyncTimeoutMs);
    client.setMaxResponseBytes(UdsControlClient::kSyncMaxResponseBytes);
    HttpResponse response = client.submitFilePiece(key, sha256, total, offset, body);
    if (!response.error.empty()) {
        error_out = "control file piece submit failed: " + response.error;
        wipeString(response.body);
        return false;
    }
    if (response.status_code != 200) {
        error_out = "control file piece submit returned HTTP " +
                    std::to_string(response.status_code);
        wipeString(response.body);
        return false;
    }
    response_out = std::move(response.body);
    return true;
}

bool EngineSupervisor::submitFilePiece(const std::string& key, const std::string& sha256,
                                       std::uint64_t total, std::uint64_t offset,
                                       const std::string& body, std::string& response_out,
                                       std::string& error_out) const {
    return submitFilePiece(key, sha256, total, offset,
                           std::span<const std::uint8_t>(
                               reinterpret_cast<const std::uint8_t*>(body.data()), body.size()),
                           response_out, error_out);
}

}  // namespace kindesk
