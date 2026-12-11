#include "kindesk_core_impl.h"

#include <cerrno>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <string>
#include <utility>
#include <vector>

#include <dirent.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

#include "engine_supervisor.hpp"
#include "household_controller.hpp"
#include "kindesk_core_module.hpp"
#include "secret_wipe.hpp"
#include "storage_adapter.hpp"

namespace {

constexpr const char* kDefaultUdsPath = "/tmp/kd-kindesk-bc/control.sock";
constexpr const char* kHandoffCaller = "kindesk_ui_backend";
constexpr std::uint16_t kPort = 8770;
constexpr std::size_t kMaxUdsPathBytes = 103;
constexpr std::uint32_t kMinRestoreEpoch = 1;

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

bool readHostFile(const std::string& path, std::string& python, std::string& repo,
                  std::string& error) {
    const int fd = ::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        error = "host-paths.txt is missing next to the kindesk_core plugin";
        return false;
    }
    struct stat st {};
    if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size < 0 || st.st_size > 8192) {
        ::close(fd);
        error = "host-paths.txt is missing next to the kindesk_core plugin";
        return false;
    }
    std::string body(static_cast<std::size_t>(st.st_size), '\0');
    const ssize_t n = ::read(fd, body.data(), body.size());
    ::close(fd);
    if (n < 0) {
        error = "host-paths.txt is missing next to the kindesk_core plugin";
        return false;
    }
    body.resize(static_cast<std::size_t>(n));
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
    } else {
        if (module_path.empty()) {
            error = "host-paths.txt is missing next to the kindesk_core plugin";
            return false;
        }
        if (!readHostFile(module_path + "/host-paths.txt", python, repo, error)) {
            return false;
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
        if (!kindesk::isValidCid(token)) {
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

}  // namespace

struct KinDeskCoreImpl::Host {
    ~Host() {
        if (controller) {
            controller->forceLock();
        }
        module.stopEngine();
    }

    kindesk::KinDeskCoreModule module;
    std::unique_ptr<kindesk::HouseholdController> controller;
    std::mutex mu;
    bool configured = false;
    bool engine_configured = false;
    std::string persistence;
    std::string vault_dir;
    std::string state_dir;
    std::string storage_dir;
    std::string spool_dir;
    std::string uds_path;
    std::string python;
    std::string repo;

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
    if (host_->configured) {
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

    host_->persistence = persistence;
    host_->vault_dir = vault_dir;
    host_->state_dir = persistence + "/household-state";
    host_->storage_dir = storage_dir;
    host_->spool_dir = spool_dir;
    host_->uds_path = uds_path;
    host_->python = python;
    host_->repo = repo;

    kindesk::HouseholdControllerConfig config;
    config.state_dir = host_->state_dir;
    config.storage_dir = host_->storage_dir;
    config.transport_dir = host_->spool_dir;
    host_->controller = std::make_unique<kindesk::HouseholdController>(
        std::move(config), &host_->module.hostEngine());
    host_->configured = true;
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
    config.data_dir = host_->vault_dir;
    config.uds_path = host_->uds_path;
    config.port = kPort;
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
    config.data_dir = host_->vault_dir;
    config.uds_path = host_->uds_path;
    config.port = kPort;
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
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    (void)ensureConfiguredLocked(error);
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
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    reconcileLockStateLocked();
    return wrapOk(host_->controller->syncStatusJson());
}

std::string KinDeskCoreImpl::initializeHousehold(const std::string& passphrase) {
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
    std::string session_token;
    std::string recovery_phrase;
    std::string recovery_wrap_cid;
    if (!host_->controller->initializeHousehold(pass, session_token, recovery_phrase,
                                                recovery_wrap_cid, error)) {
        return failJson(host_->redactError(error));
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
    return std::string("{\"ok\":true,\"engine_configured\":") +
           (engine_configured ? "true" : "false") + ",\"session_token\":\"" +
           jsonEscape(session_token) + "\"" +
           (engine_configured
                ? std::string()
                : ",\"engine_error\":\"" + jsonEscape(host_->redactError(engine_error)) + "\"") +
           "}";
}

std::string KinDeskCoreImpl::lockSession(const std::string& session_token) {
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
    if (!kindesk::EngineSupervisor::validateHandoffUrl(url, kPort)) {
        return failJson("refusing a login handoff URL that is not this engine's loopback handoff");
    }
    std::string error;
    if (!spawnBrowser(url, error)) {
        return failJson(error);
    }
    return "{\"ok\":true}";
}

std::string KinDeskCoreImpl::createBackup(const std::string& session_token) {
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
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!authorizeLocked(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    if (!kindesk::isValidCid(manifest_cid)) {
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
    if (!host_->controller->restoreFromRecoveryPhrase(session_token, manifest_cid, wrap_cids,
                                                     phrase, kMinRestoreEpoch, target_dir, result,
                                                     error)) {
        return failJson(host_->redactError(error));
    }
    return std::string("{\"ok\":true,\"epoch\":") + std::to_string(result.epoch) +
           ",\"db_size\":" + std::to_string(result.db_size) +
           ",\"files_restored\":" + std::to_string(result.files_restored) + "}";
}

std::string KinDeskCoreImpl::wipeAndRestoreTest(const std::string& session_token,
                                                const std::string& manifest_cid,
                                                const std::string& recovery_wrap_cids_csv,
                                                const std::string& recovery_phrase) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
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
    if (!kindesk::isValidCid(manifest_cid)) {
        return failJson("malformed manifest CID");
    }
    std::vector<std::string> wrap_cids;
    if (!parseCidList(recovery_wrap_cids_csv, wrap_cids, error)) {
        return failJson(error);
    }
    if (recovery_phrase.empty()) {
        return failJson("recovery phrase is empty");
    }
    if (host_->module.isRunning() && !host_->module.stopEngine()) {
        return failJson("Stop the engine before wiping the synthetic vault");
    }
    if (host_->module.isRunning()) {
        return failJson("the engine is still running");
    }
    struct stat st {};
    if (::lstat(host_->vault_dir.c_str(), &st) == 0 && S_ISLNK(st.st_mode)) {
        return failJson("refusing to wipe a symlink");
    }
    if (!removeTree(host_->vault_dir, 0, true, error)) {
        return failJson(error);
    }
    if (!targetAllowedLocked(host_->vault_dir, error)) {
        return failWiped(error);
    }
    std::string phrase = recovery_phrase;
    WipeString wipe_phrase{phrase};
    kindesk::RestoreResult result;
    if (!host_->controller->restoreFromRecoveryPhrase(session_token, manifest_cid, wrap_cids,
                                                     phrase, kMinRestoreEpoch, host_->vault_dir,
                                                     result, error)) {
        return failWiped(host_->redactError(error));
    }
    return std::string("{\"ok\":true,\"wiped\":true,\"epoch\":") + std::to_string(result.epoch) +
           ",\"db_size\":" + std::to_string(result.db_size) +
           ",\"files_restored\":" + std::to_string(result.files_restored) + "}";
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

std::string KinDeskCoreImpl::rotateEpoch(const std::string& session_token,
                                         const std::string& recovery_phrase,
                                         const std::string& revoked_ed25519_pub_hex) {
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
    if (!host_->controller->rotateEpoch(session_token, phrase, revoked_ed25519_pub_hex, new_epoch,
                                        recovery_wrap_cid, error)) {
        return failJson(host_->redactError(error));
    }
    return std::string("{\"ok\":true,\"epoch\":") + std::to_string(new_epoch) +
           ",\"recovery_wrap_cid\":\"" + jsonEscape(recovery_wrap_cid) + "\"}";
}

std::string KinDeskCoreImpl::syncNow(const std::string& session_token) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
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
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!host_->controller->syncInitiateCatchup(session_token, error)) {
        return failJson(host_->redactError(error));
    }
    std::size_t polled_frames = 0;
    if (!host_->controller->syncPollIncoming(session_token, polled_frames, error)) {
        return failJson(host_->redactError(error));
    }
    return std::string("{\"ok\":true,\"polled_frames\":") + std::to_string(polled_frames) + "}";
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
