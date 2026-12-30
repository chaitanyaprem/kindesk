#include "kindesk_core_impl.h"

#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <deque>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <span>
#include <stdexcept>
#include <string>
#include <thread>
#include <unordered_map>
#include <utility>
#include <vector>

#include <dirent.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

#include "auto_sync.hpp"
#include "crypto.hpp"
#include "engine_supervisor.hpp"
#include "file_frames.hpp"
#include "file_sync_worker.hpp"
#include "household_controller.hpp"
#include "json_min.hpp"
#include "kindesk_core_module.hpp"
#include "logos_adapters.hpp"
#include "logos_sdk.h"
#include "secret_wipe.hpp"
#include "storage_adapter.hpp"
#include "sync_blob_exchange.hpp"

namespace {

constexpr const char* kDefaultUdsPath = "/tmp/kd-kindesk-bc/control.sock";
constexpr const char* kHandoffCaller = "kindesk_ui_backend";
constexpr std::uint16_t kPort = 8770;
constexpr std::size_t kMaxUdsPathBytes = 103;

/// The engine's loopback port: `KINDESK_ENGINE_PORT` when it is a whole number
/// in 1024..65535 (so a test node can run beside a KinDesk already on 8770),
/// otherwise 8770.
std::uint16_t enginePort() {
    const char* raw = std::getenv("KINDESK_ENGINE_PORT");
    if (raw == nullptr || raw[0] == '\0') {
        return kPort;
    }
    unsigned long value = 0;
    for (const char* p = raw; *p != '\0'; ++p) {
        if (*p < '0' || *p > '9' || value > 65535) {
            return kPort;
        }
        value = value * 10 + static_cast<unsigned long>(*p - '0');
    }
    return (value >= 1024 && value <= 65535) ? static_cast<std::uint16_t>(value) : kPort;
}
constexpr std::uint32_t kMinRestoreEpoch = 1;

/// `loam_core` comes back after a restart; a 15 s probe cap (instead of the
/// default 60 s) bounds how long the host stays on the fallback bearer.
constexpr std::uint64_t kLoamProbeMaxIntervalMs = 15000;

/// Short PHI-free name for an `AutoSyncOutcome`, as emitted in the sync status.
const char* autoSyncOutcomeName(kindesk::AutoSyncOutcome outcome) {
    switch (outcome) {
    case kindesk::AutoSyncOutcome::Ran:
        return "ran";
    case kindesk::AutoSyncOutcome::Locked:
        return "locked";
    case kindesk::AutoSyncOutcome::NotJoined:
        return "not_joined";
    case kindesk::AutoSyncOutcome::Unavailable:
        return "unavailable";
    case kindesk::AutoSyncOutcome::EngineStopped:
        return "engine_stopped";
    case kindesk::AutoSyncOutcome::Error:
        return "error";
    }
    return "error";
}

struct WipeString {
    std::string& value;
    ~WipeString() { kindesk::wipeString(value); }
};

void touch(const std::string& request) { (void)request; }

std::string jsonEscape(const std::string& in) {
    std::string out;
    out.reserve(in.size() + 8);
    for (unsigned char c : in) {
        switch (c) {
        case '"':
            out += "\\\"";
            break;
        case '\\':
            out += "\\\\";
            break;
        case '\n':
            out += "\\n";
            break;
        case '\r':
            out += "\\r";
            break;
        case '\t':
            out += "\\t";
            break;
        default:
            if (c < 0x20) {
                constexpr char kHex[] = "0123456789abcdef";
                out += "\\u00";
                out += kHex[c >> 4];
                out += kHex[c & 0x0f];
            } else {
                out += static_cast<char>(c);
            }
            break;
        }
    }
    return out;
}

std::string failJson(const std::string& error) {
    return std::string("{\"ok\":false,\"error\":\"") + jsonEscape(error) + "\"}";
}

std::string failWiped(const std::string& error) {
    return std::string("{\"ok\":false,\"wiped\":true,\"error\":\"") + jsonEscape(error) + "\"}";
}

/// A transient Storage miss the caller can retry: `{"ok":false,"retryable":true,
/// "error":"…"}`. The local vault is unchanged.
std::string failRetryable(const std::string& error) {
    return std::string("{\"ok\":false,\"retryable\":true,\"error\":\"") + jsonEscape(error) + "\"}";
}

/// Runs one restore, retrying up to two extra times (4 s, then 8 s backoff) on
/// a transient Logos Storage P2P miss. No retry starts once 25 s have passed,
/// but a single attempt can itself wait up to the download timeout (~30 s), so
/// the call can outlast the UI's remote-call timeout; the UI treats a timed-out
/// call like a retryable miss. A permanent failure (bad
/// phrase, `kdc1_` digest mismatch, wrong epoch) is returned immediately with
/// the controller's own message; a still-transient one sets `retryable_out` and
/// the friendly retry guidance.
bool restoreWithRetry(kindesk::HouseholdController& controller,
                      const std::string& session_token, const std::string& manifest_cid,
                      const std::vector<std::string>& recovery_wrap_cids,
                      const std::string& recovery_phrase, const std::string& target_dir,
                      kindesk::RestoreResult& result_out, bool& retryable_out,
                      std::string& error_out) {
    retryable_out = false;
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(25);
    const std::chrono::seconds backoff[] = {std::chrono::seconds(4), std::chrono::seconds(8)};
    for (std::size_t attempt = 0; attempt < 3; ++attempt) {
        error_out.clear();
        if (controller.restoreFromRecoveryPhrase(session_token, manifest_cid, recovery_wrap_cids,
                                                 recovery_phrase, kMinRestoreEpoch, target_dir,
                                                 result_out, error_out)) {
            return true;
        }
        if (!kindesk::isTransientDownloadError(error_out)) {
            return false;
        }
        if (attempt + 1 >= 3) {
            break;
        }
        if (std::chrono::steady_clock::now() + backoff[attempt] >= deadline) {
            break;
        }
        std::this_thread::sleep_for(backoff[attempt]);
    }
    retryable_out = true;
    error_out =
        "The backup is still propagating on Logos Storage \u2014 try again in about 15 seconds.";
    return false;
}

/// Turns a controller status document into a reply by adding `"ok":true`.
std::string wrapOk(const std::string& document) {
    if (document.size() < 2 || document.front() != '{') {
        return failJson("status unavailable");
    }
    return "{\"ok\":true," + document.substr(1);
}

void replaceAll(std::string& text, const std::string& from, const std::string& to) {
    if (from.empty()) {
        return;
    }
    std::size_t pos = 0;
    while ((pos = text.find(from, pos)) != std::string::npos) {
        text.replace(pos, from.size(), to);
        pos += to.size();
    }
}

bool hasDotDot(const std::string& value) {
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

bool isAbsolute(const std::string& value) { return !value.empty() && value.front() == '/'; }

std::string trimTrailingSlash(std::string path) {
    while (path.size() > 1 && path.back() == '/') {
        path.pop_back();
    }
    return path;
}

bool startsWith(const std::string& value, const std::string& prefix) {
    return value.size() >= prefix.size() && value.compare(0, prefix.size(), prefix) == 0;
}

bool checkAbsoluteNoDotDot(const std::string& value, const char* label, std::string& error) {
    if (!isAbsolute(value) || value.find('\0') != std::string::npos || hasDotDot(value)) {
        error = std::string(label) + " must be an absolute path without a .. component";
        return false;
    }
    return true;
}

enum class EnvPath { Absent, Valid, Invalid };

/// Reads an optional absolute path override from the environment. An override
/// that is set but malformed fails closed instead of being silently ignored.
EnvPath readEnvPath(const char* name, std::size_t max_bytes, std::string& out,
                    std::string& error) {
    const char* raw = std::getenv(name);
    if (raw == nullptr || raw[0] == '\0') {
        return EnvPath::Absent;
    }
    std::string value(raw);
    if (!isAbsolute(value) || value.find('\0') != std::string::npos || hasDotDot(value) ||
        value.size() > max_bytes) {
        error = std::string(name) +
                " must be an absolute path without a .. component and at most " +
                std::to_string(max_bytes) + " bytes";
        return EnvPath::Invalid;
    }
    out = trimTrailingSlash(value);
    return EnvPath::Valid;
}

bool defaultUserHostPathsFile(std::string& path_out, std::string& error) {
    path_out.clear();
#if defined(__APPLE__)
    const char* home = std::getenv("HOME");
    if (home == nullptr || home[0] == '\0') {
        error = "HOME is not set";
        return false;
    }
    std::string home_str(home);
    if (!checkAbsoluteNoDotDot(home_str, "HOME", error)) {
        return false;
    }
    path_out = trimTrailingSlash(home_str) + "/Library/Application Support/KinDesk/host-paths.txt";
#else
    const char* xdg = std::getenv("XDG_CONFIG_HOME");
    if (xdg != nullptr && xdg[0] != '\0') {
        std::string xdg_str(xdg);
        if (isAbsolute(xdg_str) && xdg_str.find('\0') == std::string::npos &&
            !hasDotDot(xdg_str)) {
            path_out = trimTrailingSlash(xdg_str) + "/kindesk/host-paths.txt";
            return true;
        }
        // Match XDG Base Directory Spec and lgx_install.py: a relative or
        // `..`-bearing XDG_CONFIG_HOME is ignored in favor of ~/.config.
    }
    const char* home = std::getenv("HOME");
    if (home == nullptr || home[0] == '\0') {
        error = "HOME is not set";
        return false;
    }
    std::string home_str(home);
    if (!checkAbsoluteNoDotDot(home_str, "HOME", error)) {
        return false;
    }
    path_out = trimTrailingSlash(home_str) + "/.config/kindesk/host-paths.txt";
#endif
    return true;
}

bool readHostFile(const std::string& path, bool require_strict_perms, std::string& python,
                  std::string& repo, std::string& error, bool* missing_out = nullptr) {
    if (missing_out != nullptr) {
        *missing_out = false;
    }
    const int fd = ::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        if (errno == ENOENT) {
            if (missing_out != nullptr) {
                *missing_out = true;
            }
            error = "host-paths.txt is missing";
            return false;
        }
        error = "host-paths.txt could not be opened securely";
        return false;
    }
    struct stat st {};
    if (::fstat(fd, &st) != 0) {
        ::close(fd);
        error = "could not inspect host-paths.txt";
        return false;
    }
    if (!S_ISREG(st.st_mode) || st.st_size < 0 || st.st_size > 8192) {
        ::close(fd);
        error = "host-paths.txt must be a regular file of at most 8192 bytes";
        return false;
    }
    if (require_strict_perms) {
        if (st.st_uid != ::geteuid()) {
            ::close(fd);
            error = "host-paths.txt must be owned by this user";
            return false;
        }
        if ((st.st_mode & 0077) != 0) {
            ::close(fd);
            error = "host-paths.txt must not be accessible to other users";
            return false;
        }
        const std::size_t slash = path.find_last_of('/');
        const std::string parent = slash == std::string::npos
                                       ? std::string(".")
                                       : (slash == 0 ? std::string("/") : path.substr(0, slash));
        const int dir_fd = ::open(parent.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        if (dir_fd < 0) {
            ::close(fd);
            error = "host-paths.txt directory could not be opened securely";
            return false;
        }
        struct stat dir_st {};
        const bool dir_stat_ok = ::fstat(dir_fd, &dir_st) == 0;
        ::close(dir_fd);
        if (!dir_stat_ok || !S_ISDIR(dir_st.st_mode) || dir_st.st_uid != ::geteuid() ||
            (dir_st.st_mode & 0077) != 0) {
            ::close(fd);
            error = "host-paths.txt directory must be owned by this user with mode 0700";
            return false;
        }
    } else {
        if (st.st_uid != ::geteuid()) {
            ::close(fd);
            error = "host-paths.txt must be owned by this user";
            return false;
        }
        if ((st.st_mode & 0022) != 0) {
            ::close(fd);
            error = "host-paths.txt must not be writable by other users";
            return false;
        }
    }
    std::string body(static_cast<std::size_t>(st.st_size), '\0');
    std::size_t filled = 0;
    while (filled < body.size()) {
        const ssize_t n = ::read(fd, body.data() + filled, body.size() - filled);
        if (n > 0) {
            filled += static_cast<std::size_t>(n);
            continue;
        }
        if (n == 0) {
            break;
        }
        if (errno == EINTR) {
            continue;
        }
        ::close(fd);
        error = "could not read host-paths.txt";
        return false;
    }
    ::close(fd);
    body.resize(filled);
    std::size_t pos = 0;
    while (pos < body.size()) {
        std::size_t end = body.find('\n', pos);
        if (end == std::string::npos) {
            end = body.size();
        }
        std::string line = body.substr(pos, end - pos);
        pos = end + 1;
        if (!line.empty() && line.back() == '\r') {
            line.pop_back();
        }
        if (line.empty() || line.front() == '#') {
            continue;
        }
        const std::size_t eq = line.find('=');
        if (eq == std::string::npos) {
            continue;
        }
        const std::string key = line.substr(0, eq);
        const std::string value = line.substr(eq + 1);
        if (key == "python") {
            python = value;
        } else if (key == "repo_root") {
            repo = value;
        }
    }
    if (python.empty() || repo.empty()) {
        error = "host-paths.txt must set python and repo_root";
        return false;
    }
    return true;
}

bool loadPaths(const std::string& module_path, std::string& python, std::string& repo,
               std::string& error) {
    const char* env_python = std::getenv("KINDESK_PYTHON_BIN");
    const char* env_repo = std::getenv("KINDESK_REPO_ROOT");
    const bool have_python = env_python != nullptr && env_python[0] != '\0';
    const bool have_repo = env_repo != nullptr && env_repo[0] != '\0';
    if (have_python != have_repo) {
        error = "KINDESK_PYTHON_BIN and KINDESK_REPO_ROOT must be set together";
        return false;
    }
    if (have_python) {
        python = env_python;
        repo = env_repo;
    } else if (!module_path.empty() &&
               ::access((module_path + "/app/backend/launcher.py").c_str(), R_OK) == 0) {
        // The released package carries the whole app. It wins over host-paths.txt,
        // which may still point at the checkout of an older version.
        repo = module_path + "/app";
        python = repo + "/python/bin/python3.12";
    } else {
        std::string user_host_paths;
        if (!defaultUserHostPathsFile(user_host_paths, error)) {
            return false;
        }
        bool missing = false;
        if (!readHostFile(user_host_paths, true, python, repo, error, &missing)) {
            if (!missing) {
                // The user config file exists but is unsafe or malformed:
                // fail closed instead of silently falling back.
                return false;
            }
            if (module_path.empty()) {
                error = "host-paths.txt is missing";
                return false;
            }
            if (!readHostFile(module_path + "/host-paths.txt", false, python, repo, error)) {
                return false;
            }
        }
    }
    if (!checkAbsoluteNoDotDot(python, "python", error) ||
        !checkAbsoluteNoDotDot(repo, "repo root", error)) {
        return false;
    }
    if (::access(python.c_str(), X_OK) != 0) {
        error = "python interpreter is not executable";
        return false;
    }
    struct stat repo_st {};
    if (::stat(repo.c_str(), &repo_st) != 0 || !S_ISDIR(repo_st.st_mode)) {
        error = "repo root is not a directory";
        return false;
    }
    if (::access((repo + "/backend/launcher.py").c_str(), R_OK) != 0) {
        error = "repo root has no backend/launcher.py";
        return false;
    }
    if (::access((repo + "/frontend/dist/index.html").c_str(), R_OK) != 0) {
        error = "repo root has no frontend/dist/index.html. Build the SPA first.";
        return false;
    }
    return true;
}

bool removeTree(const std::string& path, int depth, bool root, std::string& error) {
    if (depth > 32) {
        error = "synthetic vault is too deep to wipe";
        return false;
    }
    struct stat st {};
    if (::lstat(path.c_str(), &st) != 0) {
        if (errno == ENOENT) {
            return true;
        }
        error = "cannot inspect the synthetic vault";
        return false;
    }
    if (S_ISLNK(st.st_mode)) {
        if (root) {
            error = "refusing to wipe a symlink";
            return false;
        }
        if (::unlink(path.c_str()) != 0 && errno != ENOENT) {
            error = "cannot remove a symlink in the synthetic vault";
            return false;
        }
        return true;
    }
    if (st.st_uid != ::geteuid()) {
        error = "refusing to wipe a path owned by another user";
        return false;
    }
    if (!S_ISDIR(st.st_mode)) {
        if (::unlink(path.c_str()) != 0 && errno != ENOENT) {
            error = "cannot remove a file in the synthetic vault";
            return false;
        }
        return true;
    }
    DIR* dir = ::opendir(path.c_str());
    if (dir == nullptr) {
        error = "cannot open the synthetic vault";
        return false;
    }
    std::vector<std::string> names;
    while (const dirent* ent = ::readdir(dir)) {
        const std::string name = ent->d_name;
        if (name != "." && name != "..") {
            names.push_back(name);
        }
    }
    ::closedir(dir);
    for (const std::string& name : names) {
        if (name.empty() || name == ".." || name.find('/') != std::string::npos) {
            error = "refusing an unsafe vault entry";
            return false;
        }
        if (!removeTree(path + "/" + name, depth + 1, false, error)) {
            return false;
        }
    }
    if (::rmdir(path.c_str()) != 0 && errno != ENOENT) {
        error = "cannot remove the synthetic vault directory";
        return false;
    }
    return true;
}

/// Splits a comma/whitespace separated CID list. An empty or malformed list
/// fails closed: a restore without recovery wraps must never fall back to a
/// root-derived key.
bool parseCidList(const std::string& csv, std::vector<std::string>& cids, std::string& error) {
    cids.clear();
    std::string token;
    const auto flush = [&]() {
        if (token.empty()) {
            return true;
        }
        if (!kindesk::isValidStorageLocator(token)) {
            error = "malformed recovery wrap CID";
            return false;
        }
        cids.push_back(token);
        token.clear();
        return true;
    };
    for (const char c : csv) {
        if (c == ',' || c == ' ' || c == '\t' || c == '\n' || c == '\r') {
            if (!flush()) {
                return false;
            }
            continue;
        }
        token.push_back(c);
    }
    if (!flush()) {
        return false;
    }
    if (cids.empty()) {
        error = "no recovery wrap CIDs were supplied";
        return false;
    }
    return true;
}

int hexValue(char c) {
    if (c >= '0' && c <= '9') {
        return c - '0';
    }
    if (c >= 'a' && c <= 'f') {
        return c - 'a' + 10;
    }
    if (c >= 'A' && c <= 'F') {
        return c - 'A' + 10;
    }
    return -1;
}

bool percentDecode(const std::string& in, std::string& out) {
    out.clear();
    out.reserve(in.size());
    for (std::size_t i = 0; i < in.size(); ++i) {
        if (in[i] != '%') {
            out.push_back(in[i]);
            continue;
        }
        if (i + 2 >= in.size()) {
            return false;
        }
        const int hi = hexValue(in[i + 1]);
        const int lo = hexValue(in[i + 2]);
        if (hi < 0 || lo < 0) {
            return false;
        }
        out.push_back(static_cast<char>((hi << 4) | lo));
        i += 2;
    }
    return true;
}

bool canonicalPath(const std::string& path, std::string& out) {
    char* resolved = ::realpath(path.c_str(), nullptr);
    if (resolved == nullptr) {
        return false;
    }
    out.assign(resolved);
    std::free(resolved);
    return true;
}

bool resolveBackupFolder(const std::string& raw, const std::string& persistence,
                         std::string& folder_out, std::string& error) {
    std::string value = raw;
    if (value.empty()) {
        const char* home = std::getenv("HOME");
        if (home == nullptr || home[0] == '\0') {
            error = "HOME is not set";
            return false;
        }
        std::string home_str(home);
        if (!checkAbsoluteNoDotDot(home_str, "HOME", error)) {
            return false;
        }
        home_str = trimTrailingSlash(home_str);
        const std::string downloads = home_str + "/Downloads";
        struct stat st {};
        if (::stat(downloads.c_str(), &st) == 0 && S_ISDIR(st.st_mode)) {
            value = downloads;
        } else {
            value = home_str;
        }
    } else if (startsWith(value, "file://")) {
        std::string rest = value.substr(7);
        if (startsWith(rest, "localhost/")) {
            rest = rest.substr(9);
        }
        std::string decoded;
        if (!percentDecode(rest, decoded)) {
            error = "backup folder URL is malformed";
            return false;
        }
        value = decoded;
    }
    if (!checkAbsoluteNoDotDot(value, "backup folder", error)) {
        return false;
    }
    value = trimTrailingSlash(value);
    if (value.empty() || value.find('\0') != std::string::npos) {
        error = "backup folder path is invalid";
        return false;
    }
    struct stat st {};
    if (::stat(value.c_str(), &st) != 0 || !S_ISDIR(st.st_mode)) {
        error = "backup folder must be an existing directory";
        return false;
    }
    if (::access(value.c_str(), W_OK | X_OK) != 0) {
        error = "backup folder is not writable";
        return false;
    }
    std::string real_folder;
    std::string real_persistence;
    if (!canonicalPath(value, real_folder) ||
        !canonicalPath(persistence, real_persistence)) {
        error = "backup folder could not be resolved";
        return false;
    }
    if (real_folder == real_persistence ||
        startsWith(real_folder, real_persistence + "/")) {
        error = "backup folder must not be inside this module's data directory";
        return false;
    }
    folder_out = value;
    return true;
}

bool chooseBackupFilePath(const std::string& folder, std::string& path_out,
                          std::string& error) {
    const std::time_t now = std::time(nullptr);
    struct tm local {};
    if (::localtime_r(&now, &local) == nullptr) {
        error = "could not determine the local time";
        return false;
    }
    char stamp[32] = {};
    if (std::strftime(stamp, sizeof(stamp), "%Y-%m-%d-%H%M", &local) == 0) {
        error = "could not format the backup file name";
        return false;
    }
    const std::string prefix = folder == "/" ? std::string("/") : folder + "/";
    for (int attempt = 1; attempt <= 1000; ++attempt) {
        std::string name = std::string("kindesk-") + stamp;
        if (attempt > 1) {
            name += "-" + std::to_string(attempt);
        }
        name += ".kindesk-backup";
        const std::string candidate = prefix + name;
        struct stat st {};
        if (::lstat(candidate.c_str(), &st) == 0) {
            continue;
        }
        if (errno != ENOENT) {
            error = "could not inspect the backup destination folder";
            return false;
        }
        path_out = candidate;
        return true;
    }
    error = "too many backup files already exist for this minute";
    return false;
}

/// Closes every descriptor above stderr so the browser helper cannot inherit a
/// descriptor owned by the Logos host. `keep` is left open (the exec-status
/// pipe, which is close-on-exec).
void closeInheritedFdsExcept(long max_fd, int keep) {
    for (long fd = 3; fd < max_fd; ++fd) {
        const int value = static_cast<int>(fd);
        if (value != keep) {
            ::close(value);
        }
    }
}

/// Opens the default browser without a shell and without a PATH search: the
/// binary is an explicit absolute path, so a planted `xdg-open` earlier in
/// `PATH` can never be executed with the one-time handoff URL.
///
/// The spawn is a double fork: the intermediate child exits as soon as it knows
/// `execv` succeeded, so Basecamp never blocks on a browser that keeps its
/// descriptors open, and no zombie is left behind. `execv` failure is reported
/// back through a close-on-exec pipe rather than by waiting for the browser.
bool spawnBrowser(const std::string& url, std::string& error) {
#if defined(__APPLE__)
    const char* program = "/usr/bin/open";
#else
    const char* program = nullptr;
    if (::access("/usr/bin/xdg-open", X_OK) == 0) {
        program = "/usr/bin/xdg-open";
    } else if (::access("/bin/xdg-open", X_OK) == 0) {
        program = "/bin/xdg-open";
    }
    if (program == nullptr) {
        error = "no xdg-open binary at /usr/bin/xdg-open or /bin/xdg-open";
        return false;
    }
#endif

    int status_pipe[2] = {-1, -1};
#if defined(__linux__)
    if (::pipe2(status_pipe, O_CLOEXEC) != 0) {
        error = "could not start the browser";
        return false;
    }
#else
    if (::pipe(status_pipe) != 0) {
        error = "could not start the browser";
        return false;
    }
    // Both ends are close-on-exec: a successful `execv` closes the write end,
    // which the intermediate child observes as end-of-file.
    for (const int fd : status_pipe) {
        ::fcntl(fd, F_SETFD, FD_CLOEXEC);
    }
#endif

    const pid_t intermediate = ::fork();
    if (intermediate < 0) {
        ::close(status_pipe[0]);
        ::close(status_pipe[1]);
        error = "could not start the browser";
        return false;
    }

    if (intermediate == 0) {
        const pid_t grandchild = ::fork();
        if (grandchild == 0) {
            long open_max = ::sysconf(_SC_OPEN_MAX);
            if (open_max < 0) {
                open_max = 1024;
            }
            if (open_max > 65536) {
                open_max = 65536;
            }
            closeInheritedFdsExcept(open_max, status_pipe[1]);
            char* argv[] = {const_cast<char*>(program), const_cast<char*>(url.c_str()), nullptr};
            ::execv(program, argv);
            const int exec_errno = errno;
            const ssize_t written = ::write(status_pipe[1], &exec_errno, sizeof(exec_errno));
            (void)written;
            ::_exit(127);
        }
        ::close(status_pipe[1]);
        int exec_errno = 0;
        ssize_t received = 0;
        do {
            received = ::read(status_pipe[0], &exec_errno, sizeof(exec_errno));
        } while (received < 0 && errno == EINTR);
        ::close(status_pipe[0]);
        // Any byte on the pipe means `execv` failed; end-of-file means the
        // browser owns the URL now.
        ::_exit(grandchild < 0 ? 127 : (received > 0 ? 126 : 0));
    }

    ::close(status_pipe[0]);
    ::close(status_pipe[1]);
    int status = 0;
    while (::waitpid(intermediate, &status, 0) < 0) {
        if (errno != EINTR) {
            error = "the browser did not open";
            return false;
        }
    }
    if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) {
        error = "the browser did not open";
        return false;
    }
    return true;
}

class StorageWaiterTable {
public:
    struct Completion {
        bool success = false;
        std::string cid;
        std::string error;
    };

    void cancelAllUnconditional() {
        std::lock_guard<std::mutex> lock(mu_);
        cancelled_ = true;
        cv_.notify_all();
    }

    void resetForGeneration(std::uint64_t gen) {
        std::lock_guard<std::mutex> lock(mu_);
        if (gen >= active_gen_) {
            active_gen_ = gen;
            cancelled_ = false;
        }
    }

    void cancelGeneration(std::uint64_t gen) {
        std::lock_guard<std::mutex> lock(mu_);
        if (gen == active_gen_) {
            cancelled_ = true;
            cv_.notify_all();
        }
    }

    bool isCancelledForGeneration(std::uint64_t gen) const {
        std::lock_guard<std::mutex> lock(mu_);
        return cancelled_ || gen != active_gen_;
    }

    void onUploadDoneJson(const std::string& payload) { onDoneJson("u:", payload); }
    void onDownloadDoneJson(const std::string& payload) { onDoneJson("d:", payload); }

    /// Drops a completion left by an abandoned download. storage_module uses the
    /// CID as the session id, so a retry of one CID would otherwise consume it.
    void forgetDownload(const std::string& session_id) {
        const std::string key = "d:" + session_id;
        std::lock_guard<std::mutex> lock(mu_);
        if (completed_.erase(key) != 0) {
            order_.erase(std::remove(order_.begin(), order_.end(), key), order_.end());
        }
    }

    bool waitForUpload(const std::string& session_id, std::chrono::milliseconds timeout,
                       Completion& out) {
        return waitFor("u:" + session_id, timeout, out);
    }

    bool waitForDownload(const std::string& session_id, std::chrono::milliseconds timeout,
                         Completion& out) {
        return waitFor("d:" + session_id, timeout, out);
    }

    bool waitFor(const std::string& key, std::chrono::milliseconds timeout,
                 Completion& out) {
        out = Completion{};
        if (key.size() <= 2) {
            return false;
        }
        std::unique_lock<std::mutex> lock(mu_);
        const auto extract = [&]() -> bool {
            const auto found = completed_.find(key);
            if (found == completed_.end()) {
                return false;
            }
            out = found->second;
            completed_.erase(found);
            for (auto it = order_.begin(); it != order_.end(); ++it) {
                if (*it == key) {
                    order_.erase(it);
                    break;
                }
            }
            return true;
        };
        if (extract()) {
            return true;
        }
        if (cancelled_) {
            return false;
        }
        const bool woke = cv_.wait_for(lock, timeout, [&]() {
            return completed_.find(key) != completed_.end() || cancelled_;
        });
        if (cancelled_) {
            return false;
        }
        if (!woke) {
            return false;
        }
        return extract();
    }

private:
    void onDoneJson(const char* prefix, const std::string& payload) {
        kindesk::JsonValue root;
        std::string parse_error;
        if (!kindesk::JsonParser(payload).parse(root, parse_error)) {
            return;
        }
        if (root.type != kindesk::JsonValue::Type::Object) {
            return;
        }
        std::string session_id;
        if (!kindesk::jsonString(root, "sessionId", &session_id) || session_id.empty() ||
            session_id.size() > 256) {
            return;
        }
        const std::string key = std::string(prefix) + session_id;
        Completion completion;
        if (const kindesk::JsonValue* success = kindesk::findMember(root, "success");
            success != nullptr && success->type == kindesk::JsonValue::Type::Bool) {
            completion.success = success->boolean;
        }
        (void)kindesk::jsonString(root, "cid", &completion.cid);
        (void)kindesk::jsonString(root, "error", &completion.error);

        std::lock_guard<std::mutex> lock(mu_);
        const auto found = completed_.find(key);
        if (found != completed_.end()) {
            found->second = std::move(completion);
        } else {
            while (completed_.size() >= kMaxCompletedEntries) {
                if (order_.empty()) {
                    break;
                }
                const std::string oldest = order_.front();
                order_.pop_front();
                completed_.erase(oldest);
            }
            completed_.emplace(key, std::move(completion));
            order_.push_back(key);
        }
        cv_.notify_all();
    }

    static constexpr std::size_t kMaxCompletedEntries = 128;
    mutable std::mutex mu_;
    std::condition_variable cv_;
    std::uint64_t active_gen_ = 0;
    bool cancelled_ = false;
    std::unordered_map<std::string, Completion> completed_;
    std::deque<std::string> order_;
};

/// Counts a Storage transfer in progress, during which the module may be too busy
/// to answer an availability probe.
struct StorageTransferGuard {
    std::atomic<int>& count;
    explicit StorageTransferGuard(std::atomic<int>& c) : count(c) { count.fetch_add(1); }
    ~StorageTransferGuard() { count.fetch_sub(1); }
    StorageTransferGuard(const StorageTransferGuard&) = delete;
    StorageTransferGuard& operator=(const StorageTransferGuard&) = delete;
};

struct InitStorageGuard {
    std::atomic<bool>& flag;
    explicit InitStorageGuard(std::atomic<bool>& f) : flag(f) {
        flag.store(true, std::memory_order_release);
    }
    ~InitStorageGuard() { flag.store(false, std::memory_order_release); }
    InitStorageGuard(const InitStorageGuard&) = delete;
    InitStorageGuard& operator=(const InitStorageGuard&) = delete;
};

std::uint64_t steadyNowMs() {
    const auto now = std::chrono::steady_clock::now().time_since_epoch();
    return static_cast<std::uint64_t>(
        std::chrono::duration_cast<std::chrono::milliseconds>(now).count());
}

std::uint64_t wallClockMs() {
    const auto now = std::chrono::system_clock::now().time_since_epoch();
    return static_cast<std::uint64_t>(
        std::chrono::duration_cast<std::chrono::milliseconds>(now).count());
}

bool parseDecimalU64(const std::string& text, std::uint64_t& out) {
    if (text.empty()) {
        return false;
    }
    std::uint64_t value = 0;
    for (const char c : text) {
        if (c < '0' || c > '9') {
            return false;
        }
        const std::uint64_t digit = static_cast<std::uint64_t>(c - '0');
        if (value > (UINT64_MAX - digit) / 10) {
            return false;
        }
        value = value * 10 + digit;
    }
    out = value;
    return true;
}

}  // namespace

struct KinDeskCoreImpl::Host {
    ~Host() {
        // The workers must be joined before the controller or the delivery
        // bridge is destroyed: their hooks reach both. Stop them first, then
        // drop the bridge's wake-up hint so no late SDK delivery can touch it.
        // `auto_sync` goes first because its hooks wake `file_sync`.
        if (auto_sync) {
            auto_sync->stop();
            auto_sync.reset();
        }
        if (file_sync) {
            file_sync->stop();
            file_sync.reset();
        }
        if (delivery_bridge) {
            delivery_bridge->setIncomingNotifier(nullptr);
        }
        if (storage_waiters) {
            storage_waiters->cancelAllUnconditional();
        }
        {
            std::lock_guard<std::mutex> lock(sdk_sub_mu_);
            if (delivery_events_armed) {
                cancelHandle(delivery_sub);
                delivery_events_armed = false;
            }
            if (loam_events_armed) {
                cancelHandle(loam_received_sub);
                cancelHandle(loam_status_sub);
                loam_events_armed = false;
            }
            if (lan_mesh_events_armed) {
                cancelHandle(lan_mesh_frame_sub);
                lan_mesh_events_armed = false;
            }
            if (storage_events_armed) {
                cancelHandle(storage_upload_sub);
                cancelHandle(storage_download_sub);
                storage_events_armed = false;
            }
        }
        if (controller) {
            controller->forceLock();
            controller.reset();
        }
        // The exchange outlives the controller's SyncEngine but is gone before
        // the storage/delivery bridges it points at.
        sync_blob_exchange.reset();
        module.stopEngine();
    }

    static void cancelHandle(logos::SubHandle& handle) {
        try {
            if (static_cast<bool>(handle)) {
                (void)handle.cancel();
            }
        } catch (...) {
        }
    }

    /// Arms the direct delivery_module receive subscription. When loam_core is
    /// present this stays disarmed so frames are not duplicated across two
    /// paths; the caller decides through `chooseActiveBearer`.
    void ensureDeliveryReceiver(KinDeskCoreImpl* self, bool want) {
        if (!self->isContextReady()) {
            return;
        }
        std::lock_guard<std::mutex> lock(sdk_sub_mu_);
        if (!want) {
            if (delivery_events_armed) {
                cancelHandle(delivery_sub);
                delivery_events_armed = false;
            }
            return;
        }
        if (delivery_events_armed) {
            return;
        }
        try {
            auto bridge = delivery_bridge;
            if (bridge) {
                delivery_sub = self->modules().delivery_module.onMessageReceived(
                    [bridge](const std::string& message_hash,
                             const std::string& content_topic,
                             const std::vector<std::uint8_t>& payload,
                             const std::string& /*source*/, int64_t /*timestamp*/) {
                        try {
                            bridge->onIncomingDeliveryMessage(
                                message_hash, content_topic,
                                std::span<const std::uint8_t>(payload.data(), payload.size()));
                        } catch (...) {
                        }
                    });
                delivery_events_armed = static_cast<bool>(delivery_sub);
            }
        } catch (...) {
            delivery_events_armed = false;
        }
    }

    void ensureStorageReceiver(KinDeskCoreImpl* self, bool force) {
        if (!self->isContextReady()) {
            return;
        }
        std::lock_guard<std::mutex> lock(sdk_sub_mu_);
        if (!force && storage_events_armed) {
            return;
        }
        if (storage_events_armed) {
            cancelHandle(storage_upload_sub);
            cancelHandle(storage_download_sub);
            storage_events_armed = false;
        }
        try {
            auto waiters = storage_waiters;
            storage_upload_sub = self->modules().storage_module.onStorageUploadDone(
                [waiters](const std::string& payload) {
                    try {
                        waiters->onUploadDoneJson(payload);
                    } catch (...) {
                    }
                });
            storage_download_sub = self->modules().storage_module.onStorageDownloadDone(
                [waiters](const std::string& payload) {
                    try {
                        waiters->onDownloadDoneJson(payload);
                    } catch (...) {
                    }
                });
            const bool both = static_cast<bool>(storage_upload_sub) &&
                              static_cast<bool>(storage_download_sub);
            if (!both) {
                cancelHandle(storage_upload_sub);
                cancelHandle(storage_download_sub);
                storage_events_armed = false;
            } else {
                storage_events_armed = true;
            }
        } catch (...) {
            cancelHandle(storage_upload_sub);
            cancelHandle(storage_download_sub);
            storage_events_armed = false;
        }
    }

    /// The `loam_core` config: `KINDESK_LOAM_CFG` when it parses as a JSON
    /// object, otherwise the layered default. A malformed override is noted by
    /// `loam_cfg_defaulted` and ignored.
    std::string loamConfig() {
        const char* raw = std::getenv("KINDESK_LOAM_CFG");
        if (raw != nullptr && raw[0] != '\0') {
            kindesk::JsonValue root;
            std::string parse_error;
            const std::string raw_config(raw);
            kindesk::JsonParser parser(raw_config);
            if (parser.parse(root, parse_error) &&
                root.type == kindesk::JsonValue::Type::Object) {
                loam_cfg_defaulted.store(false, std::memory_order_relaxed);
                return raw_config;
            }
            loam_cfg_defaulted.store(true, std::memory_order_relaxed);
        } else {
            loam_cfg_defaulted.store(false, std::memory_order_relaxed);
        }
        return std::string(
            "{\"mode\":\"Core\",\"preset\":\"logos.test\","
            "\"messagingOverrides\":{\"logLevel\":\"INFO\",\"tcp-port\":30303,"
            "\"discv5-udp-port\":9000},\"useLan\":true}");
    }

    /// Brings `loam_core` up once per process, in INTEGRATE.md's order: subscribe
    /// the events before `start()`, set the sender id, then `start()`. A second
    /// `start()` is harmless. `rearm` drops stale subscriptions first (the module
    /// was restarted, so the old handles point at a dead instance). Caller holds
    /// `probe_mu_`.
    void ensureLoamBringUp(KinDeskCoreImpl* self, bool rearm) {
        if (!self->isContextReady()) {
            return;
        }
        std::shared_ptr<std::atomic<std::uint64_t>> dropped = loam_rx_dropped;
        std::shared_ptr<std::atomic<bool>> connected_flag = loam_connected_flag;
        std::shared_ptr<std::atomic<bool>> probe_due = loam_probe_due;
        {
            std::lock_guard<std::mutex> lock(sdk_sub_mu_);
            if (rearm && loam_events_armed) {
                cancelHandle(loam_received_sub);
                cancelHandle(loam_status_sub);
                loam_events_armed = false;
            }
            if (!loam_events_armed) {
                try {
                    auto bridge = delivery_bridge;
                    loam_received_sub = self->modules().loam_core.onReceived(
                        [bridge, dropped, probe_due](const std::string& topic,
                                                     const std::string& /*sender_id*/,
                                                     const std::string& payload_b64,
                                                     int64_t /*ts*/) {
                            // File frames travel on their own LAN topic and are
                            // never part of the sync-event stream.
                            if (topic.rfind("/kindesk-files/", 0) == 0) {
                                return;
                            }
                            // The module is evidently back: probe it on the next
                            // availability refresh instead of waiting out the
                            // backoff.
                            if (probe_due) {
                                probe_due->store(true, std::memory_order_release);
                            }
                            if (!bridge) {
                                return;
                            }
                            std::vector<std::uint8_t> bytes;
                            std::string decode_error;
                            if (!kindesk::decodeLoamPayload(payload_b64, bytes, decode_error)) {
                                if (dropped) {
                                    dropped->fetch_add(1, std::memory_order_relaxed);
                                }
                                return;
                            }
                            try {
                                bridge->onIncomingDeliveryMessage(
                                    kindesk::loamFrameHash(
                                        topic, std::span<const std::uint8_t>(bytes.data(),
                                                                             bytes.size())),
                                    topic,
                                    std::span<const std::uint8_t>(bytes.data(), bytes.size()));
                            } catch (...) {
                            }
                        });
                    loam_status_sub = self->modules().loam_core.onStatusChanged(
                        [bridge, connected_flag, probe_due](const std::string& status) {
                            // Any status change means loam is alive again; make
                            // the next probe due immediately.
                            if (probe_due) {
                                probe_due->store(true, std::memory_order_release);
                            }
                            // "Connected" is loam's Delivery bearer coming up: mark
                            // usable and re-join every topic so that bearer
                            // subscribes too. Anything else is left to the probe,
                            // because loam stays usable over its LAN bearer while
                            // Delivery is still connecting.
                            if (status != "Connected") {
                                return;
                            }
                            if (connected_flag) {
                                connected_flag->store(true, std::memory_order_release);
                            }
                            if (bridge) {
                                bridge->markDeliveryResubscribeNeeded();
                            }
                        });
                    loam_events_armed = static_cast<bool>(loam_received_sub);
                } catch (...) {
                    loam_events_armed = false;
                }
            }
            if (!loam_events_armed) {
                return;
            }
        }
        try {
            std::array<std::uint8_t, 4> random_bytes{};
            std::string random_error;
            std::string sender_id = "kindesk-";
            if (kindesk::randomBytes(random_bytes.data(), random_bytes.size(), &random_error)) {
                sender_id += kindesk::toHex(
                    std::span<const std::uint8_t>(random_bytes.data(), random_bytes.size()));
            } else {
                sender_id += "00000000";
            }
            logos::CallError call_err;
            (void)self->modules().loam_core.setSenderId(sender_id, &call_err, 5000);
        } catch (...) {
        }
        try {
            logos::CallError call_err;
            (void)self->modules().loam_core.start(loamConfig(), &call_err, 5000);
        } catch (...) {
        }
        loam_bring_up_done = true;
    }

    /// Subscribes `lan_mesh.frameReceived` once the module answers, and re-arms
    /// it after a restart. The event callback keeps only a weak_ptr to the file
    /// worker. Caller holds `probe_mu_`.
    void ensureLanMeshSubscription(KinDeskCoreImpl* self, bool rearm) {
        if (!self->isContextReady() || !file_sync) {
            return;
        }
        std::weak_ptr<kindesk::FileSyncWorker> weak = file_sync;
        std::shared_ptr<std::atomic<bool>> probe_due = lan_mesh_probe_due;
        std::lock_guard<std::mutex> lock(sdk_sub_mu_);
        if (rearm && lan_mesh_events_armed) {
            cancelHandle(lan_mesh_frame_sub);
            lan_mesh_events_armed = false;
        }
        if (lan_mesh_events_armed) {
            return;
        }
        try {
            lan_mesh_frame_sub = self->modules().lan_mesh.onFrameReceived(
                [weak, probe_due](const std::string& topic, const std::string& /*sender_id*/,
                                  const std::string& payload_b64, int64_t /*ts*/) {
                    // lan_mesh reports every app's frames; most are not files.
                    if (topic.rfind("/kindesk-files/", 0) != 0) {
                        return;
                    }
                    if (probe_due) {
                        probe_due->store(true, std::memory_order_release);
                    }
                    auto worker = weak.lock();
                    if (!worker) {
                        return;
                    }
                    std::vector<std::uint8_t> wire;
                    std::string decode_error;
                    if (!kindesk::decodeLanMeshPayload(payload_b64, wire,
                                                       kindesk::kMaxFileFrameBytes,
                                                       decode_error)) {
                        return;
                    }
                    worker->onFrame(topic, wire);
                });
            lan_mesh_events_armed = static_cast<bool>(lan_mesh_frame_sub);
        } catch (...) {
            lan_mesh_events_armed = false;
        }
    }

    /// Reads the ready bearer names from `loam_core.metricsJson()` for the
    /// PHI-free status. Caller holds `probe_mu_`.
    void refreshLoamBearers(KinDeskCoreImpl* self) {
        try {
            logos::CallError call_err;
            const std::string metrics = self->modules().loam_core.metricsJson(&call_err, 1500);
            if (!call_err.ok()) {
                return;
            }
            kindesk::JsonValue root;
            std::string parse_error;
            kindesk::JsonParser parser(metrics);
            if (!parser.parse(root, parse_error) ||
                root.type != kindesk::JsonValue::Type::Object) {
                return;
            }
            const kindesk::JsonValue* bearers = kindesk::findMember(root, "bearers");
            if (bearers == nullptr || bearers->type != kindesk::JsonValue::Type::Array) {
                return;
            }
            std::vector<std::string> names;
            long peers = 0;
            for (const kindesk::JsonValue& item : bearers->items) {
                if (item.type != kindesk::JsonValue::Type::Object) {
                    continue;
                }
                const kindesk::JsonValue* ready = kindesk::findMember(item, "ready");
                const kindesk::JsonValue* name = kindesk::findMember(item, "name");
                if (ready != nullptr && ready->type == kindesk::JsonValue::Type::Bool &&
                    ready->boolean && name != nullptr &&
                    name->type == kindesk::JsonValue::Type::String && !name->text.empty()) {
                    names.push_back(name->text);
                    const kindesk::JsonValue* count = kindesk::findMember(item, "peers");
                    if (count != nullptr && count->type == kindesk::JsonValue::Type::Number) {
                        const long n = std::strtol(count->text.c_str(), nullptr, 10);
                        if (n > 0 && n < 100000) {
                            peers += n;
                        }
                    }
                }
            }
            loam_bearer_names = std::move(names);
            // A peer (re)appeared, e.g. a laptop woke up or rejoined the Wi-Fi.
            // Frames sent while it was away are lost on store-less bearers like
            // lan, so ask the auto-sync worker for a catch-up.
            if (peers > loam_peer_total) {
                loam_peer_rose.store(true, std::memory_order_release);
            }
            loam_peer_total = peers;
        } catch (...) {
        }
    }

    /// Fills the host-owned `active_bearer` / `loam_bearers` / `loam_rx_dropped`
    /// fields on a bridge status document, and reports `effective_mode` "loam"
    /// while loam is the active bearer.
    void fillDeliveryStatus(kindesk::DeliveryBridgeStatus& status) {
        std::vector<std::string> bearers;
        {
            std::lock_guard<std::mutex> lock(probe_mu_);
            bearers = loam_bearer_names;
        }
        const kindesk::ActiveBearer bearer = active_bearer.load(std::memory_order_acquire);
        if (bearer == kindesk::ActiveBearer::Loam) {
            // The Delivery bridge only knows its own mode; while loam carries
            // the traffic, the effective transport is loam.
            status.effective_mode = "loam";
            status.active_bearer = "loam_core";
            status.loam_bearers = std::move(bearers);
            status.loam_rx_dropped =
                loam_rx_dropped ? loam_rx_dropped->load(std::memory_order_relaxed) : 0;
        } else if (bearer == kindesk::ActiveBearer::Delivery) {
            status.active_bearer = "delivery";
        } else {
            status.active_bearer =
                status.effective_mode == "offline" ? "offline" : "shared_dir_fallback";
        }
    }

    void refreshAvailabilityUnlocked(KinDeskCoreImpl* self, bool force) {
        if (!configured.load(std::memory_order_acquire)) {
            return;
        }
        const std::uint64_t now = steadyNowMs();
        std::uint64_t last = last_probe_ms.load(std::memory_order_relaxed);
        if (!force && last != 0 && now >= last && (now - last) < 5000) {
            return;
        }
        std::lock_guard<std::mutex> probe_lock(probe_mu_);
        last = last_probe_ms.load(std::memory_order_relaxed);
        if (!force && last != 0 && now >= last && (now - last) < 5000) {
            return;
        }
        bool loam_present = cached_loam_present.load(std::memory_order_relaxed);
        bool loam_connected =
            loam_connected_flag && loam_connected_flag->load(std::memory_order_relaxed);
        bool delivery_connected = cached_delivery_connected.load(std::memory_order_relaxed);
        bool storage_running = false;
        bool storage_answered = false;

        if (self->isContextReady()) {
            // loam_core is probed on its own backoff schedule so an absent
            // module stops spamming the log. A failed call means "absent". A
            // loam event marks the probe due immediately (module restarted).
            bool loam_event_due = false;
            if (loam_probe_due) {
                loam_event_due = loam_probe_due->exchange(false, std::memory_order_acq_rel);
            }
            if (force || loam_event_due || loam_probe_backoff.due(now)) {
                bool answered = false;
                std::string status;
                try {
                    logos::CallError call_err;
                    std::string reply = self->modules().loam_core.status(&call_err, 1500);
                    if (call_err.ok()) {
                        answered = true;
                        status = std::move(reply);
                    }
                } catch (...) {
                    answered = false;
                }
                if (answered) {
                    loam_probe_backoff.success(now);
                    loam_present = true;
                } else {
                    loam_probe_backoff.failure(now);
                    loam_present = false;
                    loam_connected = false;
                    loam_bearer_names.clear();
                }
                // Newly answering (first sight, or the module was restarted):
                // subscribe and start() it again.
                const bool loam_rose =
                    loam_present && !cached_loam_present.load(std::memory_order_relaxed);
                if (loam_rose) {
                    loam_bring_up_done = false;
                }
                if (loam_present && !loam_bring_up_done) {
                    ensureLoamBringUp(self, loam_rose);
                }
                // loam is usable when its Delivery bearer is up ("Connected") or
                // any other bearer is ready (e.g. "lan" on a home network with no
                // RLN membership): join/sendSealed fan out to whatever is ready.
                if (loam_present) {
                    refreshLoamBearers(self);
                    loam_connected = (status == "Connected") || !loam_bearer_names.empty();
                }
            }
            bool lan_event_due = false;
            if (lan_mesh_probe_due) {
                lan_event_due =
                    lan_mesh_probe_due->exchange(false, std::memory_order_acq_rel);
            }
            if (force || lan_event_due || lan_mesh_probe_backoff.due(now)) {
                bool answered = false;
                try {
                    logos::CallError call_err;
                    (void)self->modules().lan_mesh.status(&call_err, 1500);
                    answered = call_err.ok();
                } catch (...) {
                    answered = false;
                }
                if (answered) {
                    lan_mesh_probe_backoff.success(now);
                } else {
                    lan_mesh_probe_backoff.failure(now);
                }
                const bool lan_rose = answered && !lan_mesh_present;
                if (lan_rose) {
                    lan_mesh_bring_up_done = false;
                }
                lan_mesh_present = answered;
                if (answered && !lan_mesh_bring_up_done) {
                    ensureLanMeshSubscription(self, lan_rose);
                    bool armed = false;
                    {
                        std::lock_guard<std::mutex> sub_lock(sdk_sub_mu_);
                        armed = lan_mesh_events_armed;
                    }
                    if (armed) {
                        lan_mesh_bring_up_done = true;
                    }
                }
                if (answered) {
                    try {
                        logos::CallError call_err;
                        const std::string count_text =
                            self->modules().lan_mesh.reachablePeers(&call_err, 1500);
                        std::uint64_t count = 0;
                        if (call_err.ok() && parseDecimalU64(count_text, count)) {
                            if (count > static_cast<std::uint64_t>(lan_mesh_peer_total)) {
                                lan_peer_rose.store(true, std::memory_order_release);
                            }
                            lan_mesh_peer_total = static_cast<long>(std::min<std::uint64_t>(
                                count, static_cast<std::uint64_t>(1000000)));
                        }
                    } catch (...) {
                    }
                }
            }
            if (force || delivery_probe_backoff.due(now)) {
                bool answered = false;
                bool connected = false;
                try {
                    logos::CallError call_err;
                    auto result =
                        self->modules().delivery_module.getConnectionStatus(&call_err, 1500);
                    if (call_err.ok() && result.success && result.value.is_string()) {
                        const std::string status = result.value.get<std::string>();
                        answered = true;
                        connected = (status == "Connected" || status == "PartiallyConnected");
                    }
                } catch (...) {
                    answered = false;
                }
                if (answered) {
                    delivery_probe_backoff.success(now);
                    delivery_connected = connected;
                } else {
                    delivery_probe_backoff.failure(now);
                    delivery_connected = false;
                }
            }
            try {
                logos::CallError call_err;
                const bool running =
                    self->modules().storage_module.isRunning(&call_err, 1500);
                storage_answered = call_err.ok();
                storage_running = storage_answered && running;
            } catch (...) {
                storage_answered = false;
                storage_running = false;
            }
            // A module busy with a transfer can miss one short probe. Marking
            // Storage offline on that fails the rest of a multi-part restore, so
            // only a clear "not running" or three misses in a row outside a
            // transfer count.
            if (storage_answered) {
                storage_probe_misses = 0;
            } else if (storage_transfers.load() > 0 || ++storage_probe_misses < 3) {
                storage_running = cached_storage_available.load(std::memory_order_relaxed);
            }
        }

        const kindesk::ActiveBearer previous =
            active_bearer.load(std::memory_order_acquire);
        const kindesk::ActiveBearer next = kindesk::chooseActiveBearer(
            loam_present, loam_connected, delivery_connected, transport_mode);

        cached_loam_present.store(loam_present, std::memory_order_release);
        if (loam_connected_flag) {
            loam_connected_flag->store(loam_connected, std::memory_order_release);
        }
        cached_delivery_connected.store(delivery_connected, std::memory_order_release);
        active_bearer.store(next, std::memory_order_release);

        ensureDeliveryReceiver(self, next == kindesk::ActiveBearer::Delivery);
        const bool storage_rose =
            storage_running && !cached_storage_available.load(std::memory_order_relaxed);
        ensureStorageReceiver(self, storage_rose);

        bool delivery_armed = false;
        bool storage_armed = false;
        {
            std::lock_guard<std::mutex> sub_lock(sdk_sub_mu_);
            delivery_armed = delivery_events_armed;
            storage_armed = storage_events_armed;
        }
        cached_delivery_available.store(delivery_connected && delivery_armed,
                                        std::memory_order_release);
        cached_storage_available.store(storage_running && storage_armed,
                                       std::memory_order_release);
        if (next != previous && delivery_bridge) {
            delivery_bridge->markDeliveryResubscribeNeeded();
        }
        last_probe_ms.store(steadyNowMs(), std::memory_order_relaxed);
    }

    kindesk::KinDeskCoreModule module;
    std::shared_ptr<StorageWaiterTable> storage_waiters;
    std::shared_ptr<kindesk::LogosStorageBridge> storage_bridge;
    std::shared_ptr<kindesk::LogosDeliveryTransportBridge> delivery_bridge;
    std::unique_ptr<kindesk::SyncBlobExchange> sync_blob_exchange;
    std::unique_ptr<kindesk::HouseholdController> controller;
    /// Background auto-sync worker. Stopped (joined) before `controller` and
    /// `delivery_bridge` are destroyed.
    std::shared_ptr<kindesk::AutoSyncWorker> auto_sync;
    std::uint64_t last_browser_check_ms = 0;  // auto-sync thread only
    /// Background file-transfer worker. Stopped before the controller and the
    /// LAN subscription callback targets are destroyed.
    std::shared_ptr<kindesk::FileSyncWorker> file_sync;
    std::atomic<bool> configured{false};
    std::atomic<bool> controller_ready{false};
    std::atomic<bool> allow_init_storage{false};
    std::mutex mu;
    bool engine_configured = false;
    std::string persistence;
    std::string vault_dir;
    std::string state_dir;
    std::string storage_dir;
    std::string spool_dir;
    std::string uds_path;
    std::string python;
    std::string repo;

    std::mutex probe_mu_;
    std::atomic<bool> cached_delivery_available{false};
    std::atomic<bool> cached_storage_available{false};
    int storage_probe_misses = 0;  ///< consecutive unanswered probes; `probe_mu_`
    std::atomic<int> storage_transfers{0};
    std::atomic<std::uint64_t> last_probe_ms{0};

    // Active transport bearer (loam_core preferred). `loam_probe_backoff`,
    // `delivery_probe_backoff`, `loam_bring_up_done` and `loam_bearer_names` are
    // guarded by `probe_mu_`; the rest are atomics.
    kindesk::ProbeBackoff loam_probe_backoff{kLoamProbeMaxIntervalMs};
    kindesk::ProbeBackoff delivery_probe_backoff;
    bool loam_bring_up_done = false;
    std::vector<std::string> loam_bearer_names;
    std::atomic<bool> cached_loam_present{false};
    std::atomic<bool> cached_delivery_connected{false};
    std::atomic<bool> loam_cfg_defaulted{false};
    std::atomic<kindesk::ActiveBearer> active_bearer{kindesk::ActiveBearer::Spool};
    std::shared_ptr<std::atomic<std::uint64_t>> loam_rx_dropped;
    // Shared with the loam status callback, which may run on a foreign thread
    // and must not reach back into a Host that might be being destroyed.
    std::shared_ptr<std::atomic<bool>> loam_connected_flag;
    // Set by any loam event callback so the next `refreshAvailabilityUnlocked`
    // probes `loam_core` immediately instead of waiting out its backoff. Shared
    // for the same foreign-thread reason as `loam_connected_flag`.
    std::shared_ptr<std::atomic<bool>> loam_probe_due;
    // Ready loam bearers' total peer count (guarded by `probe_mu_`), and a flag
    // set when it rises; the auto-sync worker consumes the flag and catches up.
    long loam_peer_total = 0;
    std::atomic<bool> loam_peer_rose{false};
    kindesk::ProbeBackoff lan_mesh_probe_backoff{kLoamProbeMaxIntervalMs};
    bool lan_mesh_present = false;
    bool lan_mesh_bring_up_done = false;
    long lan_mesh_peer_total = 0;
    std::atomic<bool> lan_peer_rose{false};
    std::shared_ptr<std::atomic<bool>> lan_mesh_probe_due;
    kindesk::DeliveryTransportMode transport_mode = kindesk::DeliveryTransportMode::Auto;

    std::mutex sdk_sub_mu_;
    bool delivery_events_armed = false;
    bool storage_events_armed = false;
    bool loam_events_armed = false;
    logos::SubHandle delivery_sub;
    logos::SubHandle storage_upload_sub;
    logos::SubHandle storage_download_sub;
    logos::SubHandle loam_received_sub;
    logos::SubHandle loam_status_sub;
    logos::SubHandle lan_mesh_frame_sub;
    bool lan_mesh_events_armed = false;

    /// Strips every host path from an error before it crosses the Logos API.
    std::string redactError(std::string error) const {
        replaceAll(error, vault_dir, "synthetic-test-vault");
        replaceAll(error, state_dir, "household-state");
        replaceAll(error, storage_dir, "synthetic-backup-store");
        replaceAll(error, spool_dir, "synthetic-sync-spool");
        replaceAll(error, persistence, "module-data");
        std::string out;
        out.reserve(error.size());
        for (std::size_t i = 0; i < error.size();) {
            if (error[i] == '/') {
                out += "[path]";
                while (i < error.size() && error[i] != ' ' && error[i] != '"' && error[i] != '\'') {
                    ++i;
                }
            } else {
                out += error[i++];
            }
        }
        if (out.size() > 400) {
            out.resize(400);
        }
        return out;
    }
};

KinDeskCoreImpl::KinDeskCoreImpl() : host_(std::make_unique<Host>()) {}

KinDeskCoreImpl::~KinDeskCoreImpl() = default;

bool KinDeskCoreImpl::ensureConfiguredLocked(std::string& error) {
    if (host_->configured.load(std::memory_order_acquire)) {
        return true;
    }
    const std::string persistence = trimTrailingSlash(instancePersistencePath());
    if (persistence.empty()) {
        error = "persistence directory is not set";
        return false;
    }
    if (!checkAbsoluteNoDotDot(persistence, "persistence directory", error)) {
        return false;
    }
    std::string python;
    std::string repo;
    if (!loadPaths(modulePath(), python, repo, error)) {
        return false;
    }

    std::string vault_dir = persistence + "/synthetic-test-vault";
    std::string storage_dir = persistence + "/synthetic-backup-store";
    std::string spool_dir = persistence + "/synthetic-sync-spool";
    std::string uds_path = kDefaultUdsPath;
    const EnvPath vault_env = readEnvPath("KINDESK_VAULT_DIR", 4096, vault_dir, error);
    if (vault_env == EnvPath::Invalid) {
        return false;
    }
    const EnvPath storage_env =
        readEnvPath("KINDESK_BACKUP_STORE_DIR", 4096, storage_dir, error);
    if (storage_env == EnvPath::Invalid) {
        return false;
    }
    const EnvPath spool_env = readEnvPath("KINDESK_SYNC_SPOOL_DIR", 4096, spool_dir, error);
    if (spool_env == EnvPath::Invalid) {
        return false;
    }
    const EnvPath uds_env = readEnvPath("KINDESK_UDS_PATH", kMaxUdsPathBytes, uds_path, error);
    if (uds_env == EnvPath::Invalid) {
        return false;
    }

    kindesk::DeliveryTransportMode transport_mode = kindesk::DeliveryTransportMode::Auto;
    const char* transport_raw = std::getenv("KINDESK_TRANSPORT_MODE");
    if (transport_raw != nullptr && transport_raw[0] != '\0') {
        const std::string value(transport_raw);
        if (value == "auto") {
            transport_mode = kindesk::DeliveryTransportMode::Auto;
        } else if (value == "delivery") {
            transport_mode = kindesk::DeliveryTransportMode::DeliveryOnly;
        } else if (value == "spool") {
            transport_mode = kindesk::DeliveryTransportMode::SpoolOnly;
        } else {
            error = "KINDESK_TRANSPORT_MODE must be one of auto, delivery, spool";
            return false;
        }
    }
    kindesk::StorageBridgeMode storage_mode = kindesk::StorageBridgeMode::Auto;
    const char* storage_mode_raw = std::getenv("KINDESK_STORAGE_MODE");
    if (storage_mode_raw != nullptr && storage_mode_raw[0] != '\0') {
        const std::string value(storage_mode_raw);
        if (value == "auto") {
            storage_mode = kindesk::StorageBridgeMode::Auto;
        } else if (value == "logos") {
            storage_mode = kindesk::StorageBridgeMode::LogosOnly;
        } else if (value == "local") {
            storage_mode = kindesk::StorageBridgeMode::LocalOnly;
        } else {
            error = "KINDESK_STORAGE_MODE must be one of auto, logos, local";
            return false;
        }
    }

    std::string peer_id;
    {
        const std::string instance = instanceId();
        if (!instance.empty()) {
            const std::string digest = kindesk::sha256Hex(std::span<const std::uint8_t>(
                reinterpret_cast<const std::uint8_t*>(instance.data()), instance.size()));
            peer_id = "bc-" + digest.substr(0, 16);
        } else {
            std::array<std::uint8_t, 8> peer_bytes{};
            std::string peer_error;
            if (!kindesk::randomBytes(peer_bytes.data(), peer_bytes.size(), &peer_error)) {
                error = "could not generate a transport peer id";
                return false;
            }
            peer_id = "bc-" + kindesk::toHex(
                std::span<const std::uint8_t>(peer_bytes.data(), peer_bytes.size()));
        }
    }

    host_->persistence = persistence;
    host_->vault_dir = vault_dir;
    host_->state_dir = persistence + "/household-state";
    host_->storage_dir = storage_dir;
    host_->spool_dir = spool_dir;
    host_->uds_path = uds_path;
    host_->python = python;
    host_->repo = repo;
    host_->transport_mode = transport_mode;
    host_->loam_rx_dropped = std::make_shared<std::atomic<std::uint64_t>>(0);
    host_->loam_connected_flag = std::make_shared<std::atomic<bool>>(false);
    host_->loam_probe_due = std::make_shared<std::atomic<bool>>(false);
    host_->lan_mesh_probe_due = std::make_shared<std::atomic<bool>>(false);

    auto waiters = std::make_shared<StorageWaiterTable>();
    host_->storage_waiters = waiters;

    auto storage_available_fn = [this]() -> bool {
        if (!host_) {
            return false;
        }
        return host_->cached_storage_available.load(std::memory_order_acquire);
    };
    auto upload_file_fn = [this, waiters](const std::string& file_path,
                                          std::string& remote_cid_out,
                                          std::string& error_out) -> bool {
        try {
            if (!isContextReady()) {
                error_out = "Logos storage module is not available";
                return false;
            }
            if (!host_->controller_ready.load(std::memory_order_acquire) ||
                !host_->controller) {
                error_out = "household controller is not ready";
                return false;
            }
            const bool allow_init =
                host_->allow_init_storage.load(std::memory_order_acquire);
            const auto base_timeout = std::chrono::milliseconds(30000);
            auto timeout = base_timeout;
            std::uint64_t op_gen = 0;
            if (!allow_init) {
                op_gen = host_->controller->currentSessionGenerationFast();
                const std::uint64_t remaining_idle =
                    host_->controller->remainingSessionIdleMsFast();
                if (remaining_idle == 0) {
                    error_out = "session expired";
                    return false;
                }
                timeout = std::chrono::milliseconds(static_cast<std::int64_t>(
                    std::min<std::uint64_t>(
                        static_cast<std::uint64_t>(base_timeout.count()), remaining_idle)));
            }
            if (waiters->isCancelledForGeneration(op_gen)) {
                error_out = "storage upload cancelled";
                return false;
            }
            logos::CallError call_err;
            auto result = modules().storage_module.uploadUrl(file_path, 65536, true, &call_err, 5000);
            if (!call_err.ok() || !result.success) {
                error_out = !result.error.empty()
                                ? result.error
                                : (call_err.message.empty() ? std::string("storage upload failed")
                                                            : call_err.message);
                return false;
            }
            if (!result.value.is_string()) {
                error_out = "storage upload returned no session id";
                return false;
            }
            const std::string session_id = result.value.get<std::string>();
            if (session_id.empty()) {
                error_out = "storage upload returned an empty session id";
                return false;
            }
            StorageWaiterTable::Completion completion;
            if (!waiters->waitForUpload(session_id, timeout, completion)) {
                try {
                    logos::CallError cancel_err;
                    (void)modules().storage_module.uploadCancel(session_id, &cancel_err, 2000);
                } catch (...) {
                }
                error_out = "storage upload timed out";
                return false;
            }
            if (!completion.success) {
                error_out = completion.error.empty() ? std::string("storage upload failed")
                                                     : completion.error;
                return false;
            }
            remote_cid_out = completion.cid;
            return true;
        } catch (...) {
            error_out = "storage upload failed";
            return false;
        }
    };
    auto download_file_fn = [this, waiters](const std::string& remote_cid,
                                            const std::string& dest_file_path,
                                            std::string& error_out) -> bool {
        try {
            if (!isContextReady()) {
                error_out = "Logos storage module is not available";
                return false;
            }
            if (!host_->controller_ready.load(std::memory_order_acquire) ||
                !host_->controller) {
                error_out = "household controller is not ready";
                return false;
            }
            const std::uint64_t op_gen = host_->controller->currentSessionGenerationFast();
            const std::uint64_t remaining_idle =
                host_->controller->remainingSessionIdleMsFast();
            if (remaining_idle == 0) {
                error_out = "session expired";
                return false;
            }
            const auto base_timeout = std::chrono::milliseconds(60000);
            const auto timeout = std::chrono::milliseconds(static_cast<std::int64_t>(
                std::min<std::uint64_t>(static_cast<std::uint64_t>(base_timeout.count()),
                                        remaining_idle)));
            if (waiters->isCancelledForGeneration(op_gen)) {
                error_out = "storage download cancelled";
                return false;
            }
            const StorageTransferGuard transfer(host_->storage_transfers);
            waiters->forgetDownload(remote_cid);
            // The call only returns once the module has located the manifest and
            // opened the dataset, each bounded by 30 s on its side. Giving up
            // sooner leaves a download running that a retry would collide with.
            const int start_timeout_ms = static_cast<int>(
                std::min<std::uint64_t>(65000, remaining_idle));
            logos::CallError call_err;
            auto result = modules().storage_module.downloadToUrl(
                remote_cid, dest_file_path, false, 65536, false, false, &call_err,
                start_timeout_ms);
            if (!call_err.ok() || !result.success) {
                error_out = !result.error.empty()
                                ? result.error
                                : (call_err.message.empty() ? std::string("storage download failed")
                                                            : call_err.message);
                return false;
            }
            if (!result.value.is_string()) {
                error_out = "storage download returned no session id";
                return false;
            }
            const std::string session_id = result.value.get<std::string>();
            if (session_id.empty()) {
                error_out = "storage download returned an empty session id";
                return false;
            }
            StorageWaiterTable::Completion completion;
            if (!waiters->waitForDownload(session_id, timeout, completion)) {
                try {
                    logos::CallError cancel_err;
                    (void)modules().storage_module.downloadCancel(session_id, &cancel_err, 2000);
                } catch (...) {
                }
                error_out = "storage download timed out";
                return false;
            }
            if (!completion.success) {
                error_out = completion.error.empty() ? std::string("storage download failed")
                                                     : completion.error;
                return false;
            }
            // A cancelled stream also ends in "success", with an empty file. A
            // sealed blob is never empty, so report it as a retryable miss.
            struct stat dest_st {};
            if (::stat(dest_file_path.c_str(), &dest_st) != 0 || dest_st.st_size == 0) {
                error_out = "storage download returned no result";
                return false;
            }
            return true;
        } catch (...) {
            error_out = "storage download failed";
            return false;
        }
    };

    host_->storage_bridge = std::make_shared<kindesk::LogosStorageBridge>(
        host_->storage_dir, upload_file_fn, download_file_fn, storage_available_fn, storage_mode);

    auto delivery_available_fn = [this]() -> bool {
        if (!host_) {
            return false;
        }
        const kindesk::ActiveBearer bearer =
            host_->active_bearer.load(std::memory_order_acquire);
        if (bearer == kindesk::ActiveBearer::Loam) {
            return host_->loam_connected_flag &&
                   host_->loam_connected_flag->load(std::memory_order_acquire);
        }
        if (bearer == kindesk::ActiveBearer::Delivery) {
            return host_->cached_delivery_available.load(std::memory_order_acquire);
        }
        return false;
    };
    // Sends dispatch to the active bearer: loam_core when it is up, otherwise
    // the direct delivery_module as before.
    auto delivery_send_fn = [this](const std::string& content_topic,
                                   std::span<const std::uint8_t> payload,
                                   std::string& error_out) -> bool {
        try {
            if (!isContextReady()) {
                error_out = "transport module is not available";
                return false;
            }
            if (host_->active_bearer.load(std::memory_order_acquire) ==
                kindesk::ActiveBearer::Loam) {
                const std::string sealed = kindesk::base64Encode(payload);
                logos::CallError call_err;
                const std::string reply =
                    modules().loam_core.sendSealed(content_topic, sealed, &call_err, 5000);
                if (!call_err.ok()) {
                    error_out = call_err.message.empty() ? std::string("loam send failed")
                                                         : call_err.message;
                    return false;
                }
                if (!reply.empty()) {
                    error_out = reply;
                    return false;
                }
                return true;
            }
            std::vector<std::uint8_t> bytes(payload.begin(), payload.end());
            logos::CallError call_err;
            auto result = modules().delivery_module.send(content_topic, bytes, &call_err, 5000);
            if (!call_err.ok() || !result.success) {
                error_out = !result.error.empty()
                                ? result.error
                                : (call_err.message.empty() ? std::string("delivery send failed")
                                                            : call_err.message);
                return false;
            }
            return true;
        } catch (...) {
            error_out = "transport send failed";
            return false;
        }
    };
    // Subscribes dispatch the same way; when loam_core is active the direct
    // delivery_module is never touched.
    auto delivery_subscribe_fn = [this](const std::string& content_topic,
                                        std::string& error_out) -> bool {
        try {
            if (!isContextReady()) {
                error_out = "transport module is not available";
                return false;
            }
            if (host_->active_bearer.load(std::memory_order_acquire) ==
                kindesk::ActiveBearer::Loam) {
                logos::CallError call_err;
                const std::string reply =
                    modules().loam_core.join(content_topic, &call_err, 5000);
                if (!call_err.ok()) {
                    error_out = call_err.message.empty() ? std::string("loam join failed")
                                                         : call_err.message;
                    return false;
                }
                if (!reply.empty()) {
                    error_out = reply;
                    return false;
                }
                return true;
            }
            logos::CallError call_err;
            auto result = modules().delivery_module.subscribe(content_topic, &call_err, 5000);
            if (!call_err.ok() || !result.success) {
                error_out = !result.error.empty()
                                ? result.error
                                : (call_err.message.empty()
                                       ? std::string("delivery subscribe failed")
                                       : call_err.message);
                return false;
            }
            return true;
        } catch (...) {
            error_out = "transport subscribe failed";
            return false;
        }
    };

    host_->delivery_bridge = std::make_shared<kindesk::LogosDeliveryTransportBridge>(
        delivery_send_fn, delivery_subscribe_fn, delivery_available_fn,
        std::make_unique<kindesk::SharedDirMessagingTransport>(host_->spool_dir, peer_id),
        transport_mode);

    auto lan_peer_count = [this]() -> std::uint64_t {
        if (!isContextReady()) {
            return 0;
        }
        logos::CallError call_err;
        const std::string text = modules().lan_mesh.reachablePeers(&call_err, 1500);
        if (!call_err.ok()) {
            return 0;
        }
        std::uint64_t count = 0;
        if (!parseDecimalU64(text, count)) {
            throw std::runtime_error("lan_mesh returned an invalid peer count");
        }
        return count;
    };

    // Spec B3: offloaded large sync chunks travel over the LAN file worker.
    // The exchange wraps the normal Storage path for SyncEngine only; backup,
    // restore and pairing keep the unmodified adapter through the controller.
    host_->sync_blob_exchange = std::make_unique<kindesk::SyncBlobExchange>(
        host_->storage_bridge->adapter(), host_->storage_bridge->localCache(),
        host_->state_dir + "/sync_blob_index",
        kindesk::SyncBlobEngineFunctions{
            [this](const std::string& after, int limit) {
                std::string json;
                std::string error;
                if (!host_->module.hostEngine().listMissingFiles(after, limit, json, error)) {
                    throw std::runtime_error(error);
                }
                return json;
            },
            [this](const std::vector<std::string>& keys) {
                std::string json;
                std::string error;
                if (!host_->module.hostEngine().describeFiles(keys, json, error)) {
                    throw std::runtime_error(error);
                }
                return json;
            },
            [this](const std::string& key, std::uint64_t offset,
                   std::uint32_t length) -> std::optional<std::vector<std::uint8_t>> {
                std::string bytes;
                std::string error;
                bool not_found = false;
                if (!host_->module.hostEngine().readFilePiece(key, offset, length, bytes, error,
                                                              &not_found)) {
                    if (not_found) {
                        return std::nullopt;
                    }
                    throw std::runtime_error(error);
                }
                return std::vector<std::uint8_t>(bytes.begin(), bytes.end());
            },
            [this](const std::string& key, const std::string& sha256, std::uint64_t total,
                   std::uint64_t offset, std::span<const std::uint8_t> data) {
                std::string response;
                std::string error;
                if (!host_->module.hostEngine().submitFilePiece(key, sha256, total, offset, data,
                                                                response, error)) {
                    throw std::runtime_error(error);
                }
                return response;
            }},
        kindesk::SyncBlobExchangeCallbacks{
            [lan_peer_count]() -> std::uint64_t { return lan_peer_count(); },
            [this]() {
                if (host_ && host_->file_sync) {
                    host_->file_sync->wake();
                }
            },
            [this]() {
                if (host_ && host_->auto_sync) {
                    host_->auto_sync->wake();
                }
            },
            []() { return wallClockMs(); }});

    kindesk::HouseholdControllerConfig config;
    config.state_dir = host_->state_dir;
    config.storage_dir = host_->storage_dir;
    config.transport_dir = host_->spool_dir;
    host_->controller = std::make_unique<kindesk::HouseholdController>(
        std::move(config), &host_->module.hostEngine(), &host_->storage_bridge->adapter(),
        host_->delivery_bridge.get(), &host_->sync_blob_exchange->adapter());
    host_->controller_ready.store(true, std::memory_order_release);

    // Background file transfer worker: one thread, one event loop, every
    // dependency injected. Controller hooks gate on the live session, so a lock
    // stops transfers by itself and the idle timer is never refreshed.
    host_->file_sync = std::make_shared<kindesk::FileSyncWorker>(
        kindesk::FileSyncHooks{
            [this](std::string& lan_topic, std::string& own_pub_hex,
                   std::uint64_t& session_gen) {
                if (!host_ || !host_->controller) {
                    return kindesk::AutoSyncOutcome::Unavailable;
                }
                return host_->controller->fileSyncReady(lan_topic, own_pub_hex, session_gen);
            },
            [this](std::uint64_t session_gen,
                   const std::array<std::uint8_t, kindesk::kFileRequestIdBytes>& request_id,
                   std::span<const std::uint8_t> plaintext, std::vector<std::uint8_t>& wire,
                   std::string& error) {
                if (!host_ || !host_->controller) {
                    error = "controller is not available";
                    return false;
                }
                return host_->controller->sealFileFrame(session_gen, request_id, plaintext, wire,
                                                        error);
            },
            [this](std::uint64_t session_gen, std::span<const std::uint8_t> wire,
                   kindesk::OpenedFileFrame& out, std::string& error) {
                if (!host_ || !host_->controller) {
                    error = "controller is not available";
                    return false;
                }
                return host_->controller->openFileFrame(session_gen, wire, out, error);
            },
            [this](const std::string& after, int limit) {
                if (!host_ || !host_->sync_blob_exchange) {
                    throw std::runtime_error("blob exchange is not available");
                }
                return host_->sync_blob_exchange->listMissing(after, limit);
            },
            [this](const std::vector<std::string>& keys) {
                if (!host_ || !host_->sync_blob_exchange) {
                    throw std::runtime_error("blob exchange is not available");
                }
                return host_->sync_blob_exchange->describe(keys);
            },
            [this](const std::string& key, std::uint64_t offset,
                   std::uint32_t length) -> std::optional<std::vector<std::uint8_t>> {
                if (!host_ || !host_->sync_blob_exchange) {
                    throw std::runtime_error("blob exchange is not available");
                }
                return host_->sync_blob_exchange->readPiece(key, offset, length);
            },
            [this](const std::string& key, const std::string& sha256, std::uint64_t total,
                   std::uint64_t offset, std::span<const std::uint8_t> data) {
                if (!host_ || !host_->sync_blob_exchange) {
                    throw std::runtime_error("blob exchange is not available");
                }
                return host_->sync_blob_exchange->submitPiece(key, sha256, total, offset, data);
            },
            [this](const std::string& topic, std::span<const std::uint8_t> wire) {
                if (!isContextReady()) {
                    throw std::runtime_error("lan_mesh is not available");
                }
                const std::string payload = kindesk::base64Encode(wire);
                logos::CallError call_err;
                const std::string reply =
                    modules().lan_mesh.flood(topic, payload, &call_err, 5000);
                if (!call_err.ok()) {
                    throw std::runtime_error(call_err.message.empty() ? "lan_mesh flood failed"
                                                                      : call_err.message);
                }
                if (!reply.empty()) {
                    throw std::runtime_error(reply);
                }
            },
            [lan_peer_count]() -> std::uint64_t { return lan_peer_count(); },
            [this]() { return wallClockMs(); }},
        kindesk::FileSyncConfig{});
    host_->file_sync->start();

    // Background auto-sync: a tick every 2 s plus a wake-up whenever an inbound
    // frame is accepted, so day-to-day use never needs "Sync Now". The hooks
    // never take `host_->mu`, so there is no lock-order inversion with the
    // manual paths (which take `host_->mu` then the controller's `mu_`).
    // `before_tick` reuses the same internally rate-limited availability probe
    // the UI drives, so a headless node re-evaluates its bearer too.
    host_->auto_sync = std::make_shared<kindesk::AutoSyncWorker>(
        kindesk::AutoSyncHooks{
            [this]() {
                host_->refreshAvailabilityUnlocked(this, false);
                // Working in the browser keeps the vault open; a page left open
                // does not.
                const std::uint64_t now = steadyNowMs();
                if (now - host_->last_browser_check_ms >= 30000) {
                    host_->last_browser_check_ms = now;
                    std::uint64_t idle_ms = 0;
                    if (host_->module.hostEngine().browserIdleMs(idle_ms)) {
                        host_->controller->noteBrowserUse(idle_ms);
                    }
                }
                // Runs on the worker thread, outside the worker's mutex.
                const bool peer_rose =
                    host_->loam_peer_rose.exchange(false, std::memory_order_acq_rel) |
                    host_->lan_peer_rose.exchange(false, std::memory_order_acq_rel);
                if (peer_rose) {
                    if (host_->auto_sync) {
                        host_->auto_sync->requestCatchup();
                    }
                    if (host_->file_sync) {
                        host_->file_sync->wake();
                    }
                }
            },
            [this](kindesk::SyncStats& stats, bool& transport_online,
                   std::string& hook_error) {
                const kindesk::AutoSyncOutcome outcome =
                    host_->controller->autoSyncTick(stats, transport_online, hook_error);
                // Records applied while polling count only as `received`.
                if (outcome == kindesk::AutoSyncOutcome::Ran &&
                    (stats.applied > 0 || stats.received > 0) && host_->file_sync) {
                    host_->file_sync->wake();
                }
                return outcome;
            },
            [this](std::string& hook_error) {
                return host_->controller->autoSyncCatchup(hook_error);
            }},
        kindesk::AutoSyncConfig{});
    {
        std::weak_ptr<kindesk::AutoSyncWorker> weak = host_->auto_sync;
        host_->delivery_bridge->setIncomingNotifier([weak]() {
            if (auto worker = weak.lock()) {
                worker->wake();
            }
        });
    }
    host_->auto_sync->start();

    // Optional modules may be absent or unloaded. The direct delivery receiver
    // is armed only when the probe settles on Delivery; loam_core is brought up
    // on the first probe that sees it answer.
    host_->ensureDeliveryReceiver(this, false);
    host_->ensureStorageReceiver(this, false);

    host_->configured.store(true, std::memory_order_release);
    return true;
}

bool KinDeskCoreImpl::authorizeLocked(const std::string& session_token, std::string& error) {
    if (!host_->controller) {
        error = "the household controller is not configured";
        return false;
    }
    if (session_token.empty()) {
        error = "a session token is required";
        return false;
    }
    std::string device_id;
    std::string ed25519_pub_hex;
    std::string x25519_pub_hex;
    if (!host_->controller->getDevicePublicIdentity(session_token, device_id, ed25519_pub_hex,
                                                    x25519_pub_hex, error)) {
        // If authorization failed because the session expired while the UI was
        // closed, tear down the engine and drop its passphrase immediately.
        reconcileLockStateLocked();
        return false;
    }
    return true;
}

bool KinDeskCoreImpl::configureEngineLocked(const std::string& passphrase, std::string& error) {
    kindesk::EngineConfig config;
    config.python_executable = host_->python;
    config.working_dir = host_->repo;
    config.bundled_python = host_->repo == modulePath() + "/app";
    config.data_dir = host_->vault_dir;
    config.uds_path = host_->uds_path;
    config.port = enginePort();
    config.auth_passphrase = passphrase;
    config.startup_timeout_ms = 20000;
    config.shutdown_timeout_ms = 15000;
    // The supervisor keeps its own copy for the child's environment; this one is
    // wiped before the call returns.
    WipeString wipe{config.auth_passphrase};
    if (!host_->module.configure(config, error)) {
        host_->engine_configured = false;
        error = host_->redactError(error);
        return false;
    }
    host_->engine_configured = true;
    return true;
}

void KinDeskCoreImpl::clearEnginePassphraseLocked() {
    kindesk::EngineConfig config;
    config.python_executable = host_->python;
    config.working_dir = host_->repo;
    config.bundled_python = host_->repo == modulePath() + "/app";
    config.data_dir = host_->vault_dir;
    config.uds_path = host_->uds_path;
    config.port = enginePort();
    config.startup_timeout_ms = 20000;
    config.shutdown_timeout_ms = 15000;
    std::string ignored;
    // `configure()` wipes the passphrase it previously held and refuses while an
    // engine is running; the caller stops the engine first.
    (void)host_->module.configure(config, ignored);
    host_->engine_configured = false;
}

void KinDeskCoreImpl::reconcileLockStateLocked() {
    if (!host_->controller || host_->controller->isUnlocked()) {
        return;
    }
    if (host_->module.isRunning() && !host_->module.stopEngine()) {
        // The engine refused to stop. The supervisor keeps its passphrase
        // until it does; the caller reports that instead of failing.
        host_->engine_configured = false;
        return;
    }
    clearEnginePassphraseLocked();
}

bool KinDeskCoreImpl::validateEngineInputsLocked(const std::string& passphrase,
                                                 std::string& error) const {
    if (passphrase.size() < kindesk::EngineSupervisor::kMinPassphraseLength) {
        error = "passphrase is too short";
        return false;
    }
    if (host_->python.empty() || ::access(host_->python.c_str(), X_OK) != 0) {
        error = "python interpreter is not executable";
        return false;
    }
    struct stat repo_st {};
    if (host_->repo.empty() || ::stat(host_->repo.c_str(), &repo_st) != 0 ||
        !S_ISDIR(repo_st.st_mode)) {
        error = "repo root is not a directory";
        return false;
    }
    if (::access((host_->repo + "/backend/launcher.py").c_str(), R_OK) != 0) {
        error = "repo root has no backend/launcher.py";
        return false;
    }
    if (::access((host_->repo + "/frontend/dist/index.html").c_str(), R_OK) != 0) {
        error = "repo root has no frontend/dist/index.html. Build the SPA first.";
        return false;
    }
    if (host_->uds_path.empty() || host_->uds_path.size() > kMaxUdsPathBytes) {
        error = "control socket path must be at most " + std::to_string(kMaxUdsPathBytes) +
                " bytes";
        return false;
    }
    if (host_->vault_dir.empty() || !isAbsolute(host_->vault_dir) ||
        hasDotDot(host_->vault_dir)) {
        error = "vault directory must be an absolute path without a .. component";
        return false;
    }
    return true;
}

void KinDeskCoreImpl::onContextReady() {
    host_->refreshAvailabilityUnlocked(this, true);
    {
        std::lock_guard<std::mutex> lock(host_->mu);
        std::string error;
        (void)ensureConfiguredLocked(error);
    }
    host_->refreshAvailabilityUnlocked(this, true);
}

std::string KinDeskCoreImpl::statusJson(const std::string& request) {
    touch(request);
    std::lock_guard<std::mutex> lock(host_->mu);
    reconcileLockStateLocked();
    return wrapOk(host_->module.statusJson());
}

std::string KinDeskCoreImpl::isRunning(const std::string& request) {
    touch(request);
    std::lock_guard<std::mutex> lock(host_->mu);
    reconcileLockStateLocked();
    const bool running = host_->module.isRunning();
    return std::string("{\"ok\":true,\"running\":") + (running ? "true}" : "false}");
}

std::string KinDeskCoreImpl::pid(const std::string& request) {
    touch(request);
    std::lock_guard<std::mutex> lock(host_->mu);
    reconcileLockStateLocked();
    const bool running = host_->module.isRunning();
    const long long value = running ? static_cast<long long>(host_->module.pid()) : -1LL;
    return std::string("{\"ok\":true,\"pid\":") + std::to_string(value) + "}";
}

std::string KinDeskCoreImpl::authStatusJson(const std::string& request) {
    touch(request);
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    reconcileLockStateLocked();
    return wrapOk(host_->controller->authStatusJson());
}

std::string KinDeskCoreImpl::syncStatusJson(const std::string& request) {
    touch(request);
    host_->refreshAvailabilityUnlocked(this, false);
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    reconcileLockStateLocked();
    std::string document = host_->controller->syncStatusJson();
    if (document.size() < 2 || document.back() != '}') {
        return failJson("status unavailable");
    }
    document.pop_back();
    kindesk::DeliveryBridgeStatus delivery_status;
    delivery_status.effective_mode = "offline";
    if (host_->delivery_bridge) {
        delivery_status = host_->delivery_bridge->status();
    }
    host_->fillDeliveryStatus(delivery_status);
    kindesk::StorageBridgeStatus storage_status;
    storage_status.effective_mode = "local_only";
    if (host_->storage_bridge) {
        storage_status = host_->storage_bridge->status();
    }
    document += ",\"transport_mode\":\"" + jsonEscape(delivery_status.effective_mode) + "\"";
    document += ",\"active_bearer\":\"" + jsonEscape(delivery_status.active_bearer) + "\"";
    if (delivery_status.active_bearer == "loam_core") {
        document += ",\"loam_bearers\":[";
        bool first_bearer = true;
        for (const std::string& name : delivery_status.loam_bearers) {
            if (!first_bearer) {
                document += ",";
            }
            document += "\"" + jsonEscape(name) + "\"";
            first_bearer = false;
        }
        document += "]";
        document += ",\"loam_rx_dropped\":";
        document += std::to_string(delivery_status.loam_rx_dropped);
        document += ",\"loam_config_defaulted\":";
        document += host_->loam_cfg_defaulted.load(std::memory_order_relaxed) ? "true"
                                                                             : "false";
    }
    document += ",\"delivery_available\":";
    document += delivery_status.delivery_available ? "true" : "false";
    document += ",\"storage_mode\":\"" + jsonEscape(storage_status.effective_mode) + "\"";
    document += ",\"storage_available\":";
    document += storage_status.storage_available ? "true" : "false";
    document += ",\"storage_uploads_fallback\":";
    document += std::to_string(storage_status.uploads_fallback);
    document += ",\"storage_uploads_ok\":";
    document += std::to_string(storage_status.uploads_ok);
    document += ",\"storage_downloads_ok\":";
    document += std::to_string(storage_status.downloads_ok);
    // PHI-free auto-sync counters: the worker's outcome, how stale the last
    // successful pass is, and the total it has applied. No payload or topic.
    const kindesk::AutoSyncSnapshot auto_sync =
        host_->auto_sync ? host_->auto_sync->snapshot() : kindesk::AutoSyncSnapshot{};
    const std::uint64_t auto_sync_now_ms = steadyNowMs();
    long long last_sync_age_ms = -1;
    if (auto_sync.last_activity_ms != 0 && auto_sync_now_ms >= auto_sync.last_activity_ms) {
        last_sync_age_ms =
            static_cast<long long>(auto_sync_now_ms - auto_sync.last_activity_ms);
    }
    long long last_catchup_age_ms = -1;
    if (auto_sync.last_catchup_ms != 0 && auto_sync_now_ms >= auto_sync.last_catchup_ms) {
        last_catchup_age_ms =
            static_cast<long long>(auto_sync_now_ms - auto_sync.last_catchup_ms);
    }
    document += ",\"auto_sync\":";
    document += auto_sync.running ? "true" : "false";
    document += ",\"auto_sync_last_outcome\":\"";
    document += autoSyncOutcomeName(auto_sync.last_outcome);
    document += "\",\"last_sync_age_ms\":";
    document += std::to_string(last_sync_age_ms);
    document += ",\"last_catchup_age_ms\":";
    document += std::to_string(last_catchup_age_ms);
    const kindesk::FileSyncSnapshot files =
        host_->file_sync ? host_->file_sync->snapshot() : kindesk::FileSyncSnapshot{};
    document += ",\"files\":{";
    document += "\"running\":";
    document += files.running ? "true" : "false";
    document += ",\"lan_peers\":" + std::to_string(files.lan_peers);
    document += ",\"files_missing\":" + std::to_string(files.files_missing);
    document += ",\"files_held_back\":" + std::to_string(files.files_held_back);
    document += ",\"files_received\":" + std::to_string(files.files_received);
    document += ",\"files_sent\":" + std::to_string(files.files_sent);
    document += ",\"bytes_received\":" + std::to_string(files.bytes_received);
    document += ",\"bytes_sent\":" + std::to_string(files.bytes_sent);
    document += ",\"active\":";
    document += files.active ? "true" : "false";
    document += ",\"no_space\":";
    document += files.no_space ? "true" : "false";
    document += ",\"inbox_dropped\":" + std::to_string(files.inbox_dropped);
    document += ",\"frames_rejected\":" + std::to_string(files.frames_rejected);
    document += ",\"errors\":" + std::to_string(files.errors);
    document += "}}";
    return wrapOk(document);
}

std::string KinDeskCoreImpl::initializeHousehold(const std::string& passphrase) {
    // First-ever initialization may not have been configured yet; ensure the
    // bridge exists and probe availability before taking Host::mu so the very
    // first recovery-wrap upload can use live Storage.
    if (!host_->configured.load(std::memory_order_acquire)) {
        std::lock_guard<std::mutex> setup_lock(host_->mu);
        std::string setup_error;
        if (!ensureConfiguredLocked(setup_error)) {
            return failJson(setup_error);
        }
    }
    host_->refreshAvailabilityUnlocked(this, true);
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    reconcileLockStateLocked();
    std::string pass = passphrase;
    WipeString wipe_pass{pass};
    // Every engine input is checked before a household exists, so a caller is
    // never handed a household it cannot run.
    if (!validateEngineInputsLocked(pass, error)) {
        return failJson(error);
    }
    if (host_->storage_waiters) {
        host_->storage_waiters->resetForGeneration(0);
    }
    std::string session_token;
    std::string recovery_phrase;
    std::string recovery_wrap_cid;
    bool initialized = false;
    {
        InitStorageGuard init_guard(host_->allow_init_storage);
        initialized = host_->controller->initializeHousehold(pass, session_token,
                                                             recovery_phrase,
                                                             recovery_wrap_cid, error);
    }
    if (!initialized) {
        return failJson(host_->redactError(error));
    }
    if (host_->storage_waiters) {
        host_->storage_waiters->resetForGeneration(
            host_->controller->currentSessionGenerationFast());
    }
    WipeString wipe_token{session_token};
    WipeString wipe_phrase{recovery_phrase};

    // The 24 words exist exactly once. An engine that cannot be configured must
    // never cost the household its only recovery path: the session stays
    // unlocked and the phrase is still returned.
    bool engine_configured = false;
    std::string engine_error;
    if (host_->module.isRunning()) {
        engine_error = "the engine is still running and could not be reconfigured";
    } else {
        engine_configured = configureEngineLocked(pass, engine_error);
    }
    if (host_->file_sync) {
        host_->file_sync->wake();
    }
    if (!engine_configured) {
        return std::string("{\"ok\":true,\"engine_configured\":false,\"engine_error\":\"") +
               jsonEscape(host_->redactError(engine_error)) + "\",\"session_token\":\"" +
               jsonEscape(session_token) + "\",\"recovery_phrase\":\"" +
               jsonEscape(recovery_phrase) + "\",\"recovery_wrap_cid\":\"" +
               jsonEscape(recovery_wrap_cid) + "\",\"active_epoch\":1}";
    }
    // The phrase is shown once and never persisted: it exists only in this reply.
    return std::string("{\"ok\":true,\"engine_configured\":true,\"session_token\":\"") +
           jsonEscape(session_token) + "\",\"recovery_phrase\":\"" + jsonEscape(recovery_phrase) +
           "\",\"recovery_wrap_cid\":\"" + jsonEscape(recovery_wrap_cid) +
           "\",\"active_epoch\":1}";
}

std::string KinDeskCoreImpl::prepareJoinerIdentity(const std::string& passphrase) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    reconcileLockStateLocked();
    std::string pass = passphrase;
    WipeString wipe_pass{pass};
    if (!validateEngineInputsLocked(pass, error)) {
        return failJson(error);
    }
    std::string session_token;
    if (!host_->controller->prepareJoinerIdentity(pass, session_token, error)) {
        return failJson(host_->redactError(error));
    }
    if (host_->storage_waiters) {
        host_->storage_waiters->resetForGeneration(
            host_->controller->currentSessionGenerationFast());
    }
    WipeString wipe_token{session_token};
    bool engine_configured = false;
    std::string engine_error;
    if (host_->module.isRunning()) {
        engine_error = "the engine is still running and could not be reconfigured";
    } else {
        engine_configured = configureEngineLocked(pass, engine_error);
    }
    return std::string("{\"ok\":true,\"engine_configured\":") +
           (engine_configured ? "true" : "false") + ",\"session_token\":\"" +
           jsonEscape(session_token) + "\"" +
           (engine_configured
                ? std::string()
                : ",\"engine_error\":\"" + jsonEscape(host_->redactError(engine_error)) + "\"") +
           "}";
}

std::string KinDeskCoreImpl::unlockSession(const std::string& passphrase) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    // A session that idled out is already locked here, so the engine is stopped
    // and its passphrase dropped before this unlock runs.
    reconcileLockStateLocked();
    std::string pass = passphrase;
    WipeString wipe_pass{pass};
    std::string session_token;
    if (!host_->controller->unlockSession(pass, session_token, error)) {
        return failJson(host_->redactError(error));
    }
    if (host_->storage_waiters) {
        host_->storage_waiters->resetForGeneration(
            host_->controller->currentSessionGenerationFast());
    }
    WipeString wipe_token{session_token};
    // Reconfiguring the engine is best effort: a session that unlocked must
    // never be thrown away because the engine could not be reconfigured.
    bool engine_configured = false;
    std::string engine_error;
    if (host_->module.isRunning()) {
        engine_error = "the engine is still running and could not be reconfigured";
    } else {
        engine_configured = configureEngineLocked(pass, engine_error);
    }
    if (host_->file_sync) {
        host_->file_sync->wake();
    }
    return std::string("{\"ok\":true,\"engine_configured\":") +
           (engine_configured ? "true" : "false") + ",\"session_token\":\"" +
           jsonEscape(session_token) + "\"" +
           (engine_configured
                ? std::string()
                : ",\"engine_error\":\"" + jsonEscape(host_->redactError(engine_error)) + "\"") +
           "}";
}

std::string KinDeskCoreImpl::lockSession(const std::string& session_token) {
    // Interrupt any in-flight Storage wait BEFORE taking Host::mu, but only for
    // a caller that presents the live session token: an unauthenticated caller
    // must not be able to cancel a legitimate backup/restore. Cancellation is
    // scoped to the token's exact session generation so a late lock from an
    // older session can never cancel a newer session's storage operations.
    std::uint64_t session_gen = 0;
    if (host_->controller_ready.load(std::memory_order_acquire) && host_->controller &&
        host_->controller->verifySessionTokenFast(session_token, &session_gen)) {
        if (host_->storage_waiters) {
            host_->storage_waiters->cancelGeneration(session_gen);
        }
    }
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!host_->controller->lockSession(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    // The supervisor still holds the engine passphrase in RAM; drop it too. The
    // engine has to stop first because reconfiguration is refused while it runs.
    bool engine_stopped = true;
    if (host_->module.isRunning() && !host_->module.stopEngine()) {
        engine_stopped = false;
    }
    if (engine_stopped) {
        clearEnginePassphraseLocked();
    } else {
        host_->engine_configured = false;
    }
    return std::string("{\"ok\":true,\"locked\":true,\"engine_stopped\":") +
           (engine_stopped ? "true}" : "false}");
}

std::string KinDeskCoreImpl::startEngine(const std::string& session_token) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    if (!host_->engine_configured) {
        return failJson("unlock the session before starting the engine");
    }
    if (!host_->module.startEngine(error)) {
        return failJson(host_->redactError(error));
    }
    return wrapOk(host_->module.statusJson());
}

std::string KinDeskCoreImpl::stopEngine(const std::string& session_token) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    if (!host_->module.stopEngine()) {
        return failJson("the engine did not stop");
    }
    return wrapOk(host_->module.statusJson());
}

std::string KinDeskCoreImpl::openKinDeskInBrowser(const std::string& session_token) {
    std::string url;
    WipeString wipe_url{url};
    {
        std::lock_guard<std::mutex> lock(host_->mu);
        std::string error;
        if (!ensureConfiguredLocked(error)) {
            return failJson(error);
        }
        if (!authorizeLocked(session_token, error)) {
            return failJson(host_->redactError(error));
        }
        if (!host_->module.isRunning()) {
            return failJson("Start the engine before opening KinDesk in the browser");
        }
        if (!host_->module.requestLoginHandoffUrl(kHandoffCaller, url, error)) {
            return failJson(host_->redactError(error));
        }
    }
    if (!kindesk::EngineSupervisor::validateHandoffUrl(url, enginePort())) {
        return failJson("refusing a login handoff URL that is not this engine's loopback handoff");
    }
    std::string error;
    if (!spawnBrowser(url, error)) {
        return failJson(error);
    }
    return "{\"ok\":true}";
}

std::string KinDeskCoreImpl::createBackup(const std::string& session_token) {
    host_->refreshAvailabilityUnlocked(this, false);
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    if (!host_->module.isRunning()) {
        return failJson("Start the engine before creating a backup");
    }
    kindesk::BackupResult result;
    std::string recovery_wrap_cid;
    if (!host_->controller->createBackup(session_token, result, recovery_wrap_cid, error)) {
        return failJson(host_->redactError(error));
    }
    return std::string("{\"ok\":true,\"manifest_cid\":\"") + jsonEscape(result.manifest_cid) +
           "\",\"recovery_wrap_cid\":\"" + jsonEscape(recovery_wrap_cid) +
           "\",\"epoch\":" + std::to_string(result.epoch) +
           ",\"files_count\":" + std::to_string(result.files_count) +
           ",\"chunks_uploaded\":" + std::to_string(result.chunks_uploaded) +
           ",\"chunks_reused\":" + std::to_string(result.chunks_reused) + "}";
}

std::string KinDeskCoreImpl::saveBackupFile(const std::string& session_token,
                                           const std::string& folder,
                                           const std::string& recovery_phrase) {
    host_->refreshAvailabilityUnlocked(this, false);
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    if (!host_->module.isRunning()) {
        return failJson("Start the engine before saving a backup file");
    }
    std::string resolved_folder;
    if (!resolveBackupFolder(folder, host_->persistence, resolved_folder, error)) {
        return failJson(host_->redactError(error));
    }
    std::string dest_path;
    if (!chooseBackupFilePath(resolved_folder, dest_path, error)) {
        return failJson(host_->redactError(error));
    }
    const std::string staging_dir = host_->persistence + "/backup-file-staging";
    if (!removeTree(staging_dir, 0, true, error)) {
        return failJson(host_->redactError(error));
    }
    std::string phrase = recovery_phrase;
    WipeString wipe_phrase{phrase};
    kindesk::BackupResult backup;
    std::uint64_t bytes = 0;
    bool needs_phrase = false;
    const bool saved = host_->controller->saveBackupFile(session_token, dest_path, staging_dir,
                                                         phrase, needs_phrase, backup, bytes,
                                                         error);
    std::string cleanup_error;
    (void)removeTree(staging_dir, 0, true, cleanup_error);
    if (!saved) {
        if (needs_phrase) {
            return std::string("{\"ok\":false,\"needs_phrase\":true,\"error\":\"") +
                   jsonEscape(error) + "\"}";
        }
        return failJson(host_->redactError(error));
    }
    return std::string("{\"ok\":true,\"path\":\"") + jsonEscape(dest_path) +
           "\",\"bytes\":" + std::to_string(bytes) +
           ",\"files_count\":" + std::to_string(backup.files_count) + "}";
}

bool KinDeskCoreImpl::targetAllowedLocked(const std::string& target, std::string& error) const {
    if (!isAbsolute(target) || target.back() == '/' || target.find('\0') != std::string::npos ||
        hasDotDot(target)) {
        error = "restore target must be an absolute path without .. or a trailing slash";
        return false;
    }
    const std::string persist_prefix = host_->persistence + "/";
    const bool under_persistence =
        startsWith(target, persist_prefix) && target.size() > persist_prefix.size();
    const bool under_tmp = startsWith(target, "/tmp/kd-") && target.size() > 8;
    if (!under_persistence && !under_tmp) {
        error = "restore target must sit under this module's data directory or /tmp/kd-";
        return false;
    }
    const std::string& storage_dir = host_->storage_dir;
    const std::string& state_dir = host_->state_dir;
    if (target == storage_dir || startsWith(target, storage_dir + "/") || target == state_dir ||
        startsWith(target, state_dir + "/")) {
        error = "refusing to restore over the backup store or the household state";
        return false;
    }
    struct stat st {};
    if (::lstat(target.c_str(), &st) == 0) {
        if (S_ISLNK(st.st_mode)) {
            error = "refusing to restore through a symlink";
            return false;
        }
        if (!S_ISDIR(st.st_mode)) {
            error = "restore target is not a directory";
            return false;
        }
    } else if (errno != ENOENT) {
        error = "cannot inspect the restore target";
        return false;
    }
    return true;
}

std::string KinDeskCoreImpl::restoreBackup(const std::string& session_token,
                                           const std::string& manifest_cid,
                                           const std::string& recovery_wrap_cids_csv,
                                           const std::string& recovery_phrase,
                                           const std::string& target_dir) {
    host_->refreshAvailabilityUnlocked(this, false);
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    if (!kindesk::isValidStorageLocator(manifest_cid)) {
        return failJson("malformed manifest CID");
    }
    std::vector<std::string> wrap_cids;
    if (!parseCidList(recovery_wrap_cids_csv, wrap_cids, error)) {
        return failJson(error);
    }
    if (recovery_phrase.empty()) {
        return failJson("recovery phrase is empty");
    }
    if (!targetAllowedLocked(target_dir, error)) {
        return failJson(error);
    }
    std::string phrase = recovery_phrase;
    WipeString wipe_phrase{phrase};
    kindesk::RestoreResult result;
    bool retryable = false;
    if (!restoreWithRetry(*host_->controller, session_token, manifest_cid, wrap_cids, phrase,
                          target_dir, result, retryable, error)) {
        return retryable ? failRetryable(error) : failJson(host_->redactError(error));
    }
    return std::string("{\"ok\":true,\"epoch\":") + std::to_string(result.epoch) +
           ",\"db_size\":" + std::to_string(result.db_size) +
           ",\"files_restored\":" + std::to_string(result.files_restored) + "}";
}

std::string KinDeskCoreImpl::latestBackupJson(const std::string& session_token) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    std::string document;
    if (!host_->controller->latestBackupJson(session_token, document, error)) {
        return failJson(host_->redactError(error));
    }
    return document;
}

std::string KinDeskCoreImpl::restoreLiveVaultLocked(
    const std::string& session_token, const std::string& recovery_phrase, bool allow_retry,
    const std::function<bool(const std::string& staged_dir, kindesk::RestoreResult& result,
                             bool& retryable, std::string& error)>& restore_staged) {
    std::string error;
    // A destructive call must never run against a vault the host pointed
    // somewhere else: an override is refused outright, not merely checked
    // against the default path.
    const char* vault_override = std::getenv("KINDESK_VAULT_DIR");
    if (vault_override != nullptr && vault_override[0] != '\0') {
        return failJson("refusing to wipe while KINDESK_VAULT_DIR overrides the vault directory");
    }
    if (host_->vault_dir != host_->persistence + "/synthetic-test-vault") {
        return failJson("refusing to wipe a vault that is not the synthetic test vault");
    }
    // The token is validated before anything is stopped or destroyed.
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    if (recovery_phrase.empty()) {
        return failJson("recovery phrase is empty");
    }
    if (!targetAllowedLocked(host_->vault_dir, error)) {
        return failJson(error);
    }
    // The whole backup is downloaded and verified beside the live vault first,
    // so a failed restore leaves the vault and the running engine untouched.
    const std::string staged_dir = host_->vault_dir + ".restore-incoming";
    if (!removeTree(staged_dir, 0, true, error)) {
        return failJson(error);
    }
    std::string phrase = recovery_phrase;
    WipeString wipe_phrase{phrase};
    kindesk::RestoreResult result;
    bool retryable = false;
    if (!restore_staged(staged_dir, result, retryable, error)) {
        std::string cleanup_error;
        (void)removeTree(staged_dir, 0, true, cleanup_error);
        return (retryable && allow_retry) ? failRetryable(error)
                                          : failJson(host_->redactError(error));
    }
    std::string cleanup_error;
    if ((host_->module.isRunning() && !host_->module.stopEngine()) ||
        host_->module.isRunning()) {
        (void)removeTree(staged_dir, 0, true, cleanup_error);
        return failJson("the engine could not be stopped; the vault was not changed");
    }
    if (!host_->controller->prepareForVaultReplacement(error) ||
        !kindesk::replaceDirectory(staged_dir, host_->vault_dir, error)) {
        (void)removeTree(staged_dir, 0, true, cleanup_error);
        return failJson(host_->redactError(error));
    }
    // After the exchange `staged_dir` holds the previous vault.
    if (!removeTree(staged_dir, 0, true, error)) {
        return failWiped("the backup was restored, but the previous vault copy could not be "
                         "removed: " + error);
    }
    return std::string("{\"ok\":true,\"wiped\":true,\"epoch\":") +
           std::to_string(result.epoch) +
           ",\"db_size\":" + std::to_string(result.db_size) +
           ",\"files_restored\":" + std::to_string(result.files_restored) + "}";
}

std::string KinDeskCoreImpl::wipeAndRestoreTest(const std::string& session_token,
                                                const std::string& manifest_cid,
                                                const std::string& recovery_wrap_cids_csv,
                                                const std::string& recovery_phrase) {
    host_->refreshAvailabilityUnlocked(this, false);
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    std::string phrase = recovery_phrase;
    WipeString wipe_phrase{phrase};
    return restoreLiveVaultLocked(
        session_token, phrase, true,
        [&](const std::string& staged_dir, kindesk::RestoreResult& result, bool& retryable,
            std::string& restore_error) -> bool {
            if (!kindesk::isValidStorageLocator(manifest_cid)) {
                restore_error = "malformed manifest CID";
                return false;
            }
            std::vector<std::string> wrap_cids;
            if (!parseCidList(recovery_wrap_cids_csv, wrap_cids, restore_error)) {
                return false;
            }
            return restoreWithRetry(*host_->controller, session_token, manifest_cid, wrap_cids,
                                    phrase, staged_dir, result, retryable, restore_error);
        });
}

std::string KinDeskCoreImpl::restoreFromFile(const std::string& session_token,
                                             const std::string& path,
                                             const std::string& recovery_phrase) {
    host_->refreshAvailabilityUnlocked(this, false);
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    std::string phrase = recovery_phrase;
    WipeString wipe_phrase{phrase};
    return restoreLiveVaultLocked(
        session_token, phrase, false,
        [&](const std::string& staged_dir, kindesk::RestoreResult& result, bool& retryable,
            std::string& restore_error) -> bool {
            retryable = false;
            if (path.empty()) {
                restore_error = "no backup file path was supplied";
                return false;
            }
            return host_->controller->restoreFromBackupFile(
                session_token, path, phrase, kMinRestoreEpoch, staged_dir, result,
                restore_error);
        });
}

std::string KinDeskCoreImpl::devicePublicIdentity(const std::string& session_token) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    std::string device_id;
    std::string ed25519_pub_hex;
    std::string x25519_pub_hex;
    if (!host_->controller->getDevicePublicIdentity(session_token, device_id, ed25519_pub_hex,
                                                   x25519_pub_hex, error)) {
        return failJson(host_->redactError(error));
    }
    return std::string("{\"ok\":true,\"device_id\":\"") + jsonEscape(device_id) +
           "\",\"ed25519_pub_hex\":\"" + jsonEscape(ed25519_pub_hex) +
           "\",\"x25519_pub_hex\":\"" + jsonEscape(x25519_pub_hex) + "\"}";
}

std::string KinDeskCoreImpl::addTrustedPeer(const std::string& session_token,
                                            const std::string& ed25519_pub_hex,
                                            const std::string& x25519_pub_hex) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!host_->controller->addTrustedPeer(session_token, ed25519_pub_hex, x25519_pub_hex, error)) {
        return failJson(host_->redactError(error));
    }
    return "{\"ok\":true}";
}

std::string KinDeskCoreImpl::createPairingInvite(const std::string& session_token,
                                                 const std::string& invitee_x25519_pub_hex) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    std::string invite_hex;
    std::string sender_ed25519_pub_hex;
    if (!host_->controller->createPairingInvite(session_token, invitee_x25519_pub_hex, invite_hex,
                                                sender_ed25519_pub_hex, error)) {
        return failJson(host_->redactError(error));
    }
    return std::string("{\"ok\":true,\"invite_hex\":\"") + jsonEscape(invite_hex) +
           "\",\"sender_ed25519_pub_hex\":\"" + jsonEscape(sender_ed25519_pub_hex) + "\"}";
}

std::string KinDeskCoreImpl::acceptPairingInvite(const std::string& session_token,
                                                 const std::string& sender_ed25519_pub_hex,
                                                 const std::string& invite_hex) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!host_->controller->acceptPairingInvite(session_token, sender_ed25519_pub_hex, invite_hex,
                                                error)) {
        return failJson(host_->redactError(error));
    }
    return "{\"ok\":true}";
}

std::string KinDeskCoreImpl::startPairingHost(const std::string& session_token) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    std::string code;
    std::string link;
    std::uint64_t expires_in_s = 0;
    if (!host_->controller->startPairingHost(session_token, code, link, expires_in_s, error)) {
        return failJson(host_->redactError(error));
    }
    return std::string("{\"ok\":true,\"code\":\"") + jsonEscape(code) + "\",\"link\":\"" +
           jsonEscape(link) + "\",\"expires_in_s\":" + std::to_string(expires_in_s) + "}";
}

std::string KinDeskCoreImpl::joinPairingByCode(const std::string& session_token,
                                               const std::string& code) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    if (!host_->controller->joinPairingByCode(session_token, code, error)) {
        return failJson(host_->redactError(error));
    }
    return "{\"ok\":true}";
}

std::string KinDeskCoreImpl::pairingStatus(const std::string& session_token) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    kindesk::PairingStatus status;
    if (!host_->controller->pairingStatus(session_token, status, error)) {
        return failJson(host_->redactError(error));
    }
    std::string document = "{\"ok\":true";
    document += ",\"role\":\"" + jsonEscape(status.role) + "\"";
    document += ",\"state\":\"" + jsonEscape(status.state) + "\"";
    if (!status.sas.empty()) {
        document += ",\"sas\":\"" + jsonEscape(status.sas) + "\"";
    }
    if (!status.code.empty()) {
        document += ",\"code\":\"" + jsonEscape(status.code) + "\"";
        document += ",\"expires_in_s\":" + std::to_string(status.expires_in_s);
    }
    if (!status.peer_device_id.empty()) {
        document += ",\"peer_device_id\":\"" + jsonEscape(status.peer_device_id) + "\"";
    }
    if (!status.message.empty()) {
        document += ",\"message\":\"" + jsonEscape(status.message) + "\"";
    }
    document += "}";
    return document;
}

std::string KinDeskCoreImpl::confirmPairingSas(const std::string& session_token,
                                               const std::string& match) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    const bool matched = match == "true" || match == "1";
    if (!host_->controller->confirmPairingSas(session_token, matched, error)) {
        return failJson(host_->redactError(error));
    }
    return "{\"ok\":true}";
}

std::string KinDeskCoreImpl::cancelPairing(const std::string& session_token) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    if (!host_->controller->cancelPairing(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    return "{\"ok\":true}";
}

std::string KinDeskCoreImpl::rotateEpoch(const std::string& session_token,
                                         const std::string& recovery_phrase,
                                         const std::string& revoked_ed25519_pub_hex) {
    host_->refreshAvailabilityUnlocked(this, false);
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (recovery_phrase.empty()) {
        return failJson("recovery phrase is empty");
    }
    std::string phrase = recovery_phrase;
    WipeString wipe_phrase{phrase};
    std::uint32_t new_epoch = 0;
    std::string recovery_wrap_cid;
    std::size_t peers_pushed = 0;
    std::size_t peers_pending = 0;
    std::size_t peers_failed = 0;
    if (!host_->controller->rotateEpoch(session_token, phrase, revoked_ed25519_pub_hex, new_epoch,
                                        recovery_wrap_cid, peers_pushed, peers_pending,
                                        peers_failed, error)) {
        return failJson(host_->redactError(error));
    }
    return std::string("{\"ok\":true,\"epoch\":") + std::to_string(new_epoch) +
           ",\"recovery_wrap_cid\":\"" + jsonEscape(recovery_wrap_cid) +
           "\",\"peers_pushed\":" + std::to_string(peers_pushed) +
           ",\"peers_pending\":" + std::to_string(peers_pending) +
           ",\"peers_failed\":" + std::to_string(peers_failed) + "}";
}

std::string KinDeskCoreImpl::syncNow(const std::string& session_token) {
    host_->refreshAvailabilityUnlocked(this, false);
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    std::size_t polled_before = 0;
    std::size_t polled_after = 0;
    if (!host_->controller->syncPollIncoming(session_token, polled_before, error)) {
        return failJson(host_->redactError(error));
    }
    kindesk::SyncStats stats;
    if (!host_->controller->syncPullAndBroadcast(session_token, stats, error)) {
        return failJson(host_->redactError(error));
    }
    error.clear();
    if (!host_->controller->syncPollIncoming(session_token, polled_after, error)) {
        return failJson(host_->redactError(error));
    }
    return std::string("{\"ok\":true,\"polled_frames\":") +
           std::to_string(polled_before + polled_after) +
           ",\"pulled\":" + std::to_string(stats.pulled) +
           ",\"broadcast\":" + std::to_string(stats.broadcast) +
           ",\"received\":" + std::to_string(stats.received) +
           ",\"applied\":" + std::to_string(stats.applied) +
           ",\"skipped\":" + std::to_string(stats.skipped) +
           ",\"rejected\":" + std::to_string(stats.rejected) +
           ",\"offloaded_blobs\":" + std::to_string(stats.offloaded_blobs) + "}";
}

std::string KinDeskCoreImpl::reconcileNow(const std::string& session_token) {
    host_->refreshAvailabilityUnlocked(this, false);
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    std::size_t polled_before = 0;
    std::size_t polled_after = 0;
    if (!host_->controller->syncPollIncoming(session_token, polled_before, error)) {
        return failJson(host_->redactError(error));
    }
    if (!host_->controller->syncInitiateCatchup(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    error.clear();
    if (!host_->controller->syncPollIncoming(session_token, polled_after, error)) {
        return failJson(host_->redactError(error));
    }
    return std::string("{\"ok\":true,\"polled_frames\":") +
           std::to_string(polled_before + polled_after) + "}";
}

std::string KinDeskCoreImpl::compactSyncStore(const std::string& session_token) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    std::size_t removed = 0;
    if (!host_->controller->syncCompact(session_token, removed, error)) {
        return failJson(host_->redactError(error));
    }
    return std::string("{\"ok\":true,\"removed\":") + std::to_string(removed) + "}";
}
