#include "kindesk_core_impl.h"

#include <cerrno>
#include <cstdint>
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

#if defined(__APPLE__) || defined(__linux__)
#include <spawn.h>
extern char** environ;
#endif

#include "backup_manager.hpp"
#include "crypto.hpp"
#include "engine_supervisor.hpp"
#include "kindesk_core_module.hpp"
#include "secret_wipe.hpp"
#include "storage_adapter.hpp"

namespace {

constexpr const char* kSyntheticPassphrase = "synthetic-test-passphrase";
constexpr const char* kUdsPath = "/tmp/kd-kindesk-bc/control.sock";
constexpr const char* kHandoffCaller = "kindesk_ui_backend";
constexpr std::uint16_t kPort = 8770;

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

std::string redact(std::string error, const std::string& persistence, const std::string& vault,
                   const std::string& storage, const std::string& phrase_path) {
    replaceAll(error, vault, "synthetic-test-vault");
    replaceAll(error, storage, "synthetic-backup-store");
    replaceAll(error, phrase_path, "synthetic-recovery-phrase");
    replaceAll(error, persistence, "module-data");
    replaceAll(error, kSyntheticPassphrase, "[passphrase]");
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

bool readPhraseFile(const std::string& path, std::string& phrase, std::string& error) {
    const int fd = ::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        error = "cannot read the synthetic recovery phrase file";
        return false;
    }
    struct stat st {};
    if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_uid != ::geteuid() ||
        (st.st_mode & 077) != 0 || st.st_size <= 0 || st.st_size > 512) {
        ::close(fd);
        error = "synthetic recovery phrase file has unsafe permissions or size";
        return false;
    }
    phrase.assign(static_cast<std::size_t>(st.st_size), '\0');
    const ssize_t n = ::read(fd, phrase.data(), phrase.size());
    ::close(fd);
    if (n < 0) {
        kindesk::wipeString(phrase);
        error = "cannot read the synthetic recovery phrase file";
        return false;
    }
    phrase.resize(static_cast<std::size_t>(n));
    while (!phrase.empty() && (phrase.back() == '\n' || phrase.back() == '\r')) {
        phrase.pop_back();
    }
    return true;
}

bool writePhraseFile(const std::string& path, const std::string& phrase, std::string& error) {
    const int fd = ::open(path.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) {
        error = "cannot create the synthetic recovery phrase file";
        return false;
    }
    std::string line = phrase;
    line.push_back('\n');
    WipeString wipe{line};
    const char* cursor = line.data();
    std::size_t left = line.size();
    while (left > 0) {
        const ssize_t n = ::write(fd, cursor, left);
        if (n < 0) {
            ::close(fd);
            ::unlink(path.c_str());
            error = "cannot write the synthetic recovery phrase file";
            return false;
        }
        cursor += n;
        left -= static_cast<std::size_t>(n);
    }
    if (::fsync(fd) != 0 || ::fchmod(fd, 0600) != 0) {
        ::close(fd);
        ::unlink(path.c_str());
        error = "cannot finish the synthetic recovery phrase file";
        return false;
    }
    ::close(fd);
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

#if defined(__APPLE__) || defined(__linux__)
const char* browserOpener() {
#if defined(__APPLE__)
    return "/usr/bin/open";
#else
    static const char* candidates[] = {
        "/usr/bin/xdg-open",
        "/usr/local/bin/xdg-open",
        "/run/current-system/sw/bin/xdg-open",
    };
    for (const char* candidate : candidates) {
        if (::access(candidate, X_OK) == 0) {
            return candidate;
        }
    }
    return nullptr;
#endif
}

bool spawnOpen(const std::string& url, std::string& error) {
    const char* program = browserOpener();
    if (program == nullptr) {
        error = "could not start the browser";
        return false;
    }
    posix_spawnattr_t attr;
    if (::posix_spawnattr_init(&attr) != 0) {
        error = "could not start the browser";
        return false;
    }
#ifdef POSIX_SPAWN_CLOEXEC_DEFAULT
    ::posix_spawnattr_setflags(&attr, POSIX_SPAWN_CLOEXEC_DEFAULT);
#endif
    char* argv[] = {const_cast<char*>(program), const_cast<char*>(url.c_str()), nullptr};
    pid_t child = -1;
    const int rc = ::posix_spawn(&child, program, nullptr, &attr, argv, environ);
    ::posix_spawnattr_destroy(&attr);
    if (rc != 0) {
        error = "could not start the browser";
        return false;
    }
    int status = 0;
    if (::waitpid(child, &status, 0) < 0 || !WIFEXITED(status) || WEXITSTATUS(status) != 0) {
        error = "the browser did not open";
        return false;
    }
    return true;
}
#endif

}  // namespace

struct KinDeskCoreImpl::Host {
    ~Host() { module.stopEngine(); }

    kindesk::KinDeskCoreModule module;
    std::mutex mu;
    bool configured = false;
    std::string configure_error;
    std::string persistence;
    std::string vault_dir;
    std::string storage_dir;
    std::string phrase_path;
    bool have_root = false;
    kindesk::HouseholdRootKey root;

    std::string redactError(std::string error) const {
        return redact(std::move(error), persistence, vault_dir, storage_dir, phrase_path);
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
        host_->configure_error = error;
        return false;
    }
    if (!checkAbsoluteNoDotDot(persistence, "persistence directory", error)) {
        host_->configure_error = error;
        return false;
    }
    std::string python;
    std::string repo;
    if (!loadPaths(modulePath(), python, repo, error)) {
        host_->configure_error = error;
        return false;
    }
    kindesk::EngineConfig config;
    config.python_executable = std::move(python);
    config.working_dir = std::move(repo);
    config.data_dir = persistence + "/synthetic-test-vault";
    config.uds_path = kUdsPath;
    config.port = kPort;
    config.auth_passphrase = kSyntheticPassphrase;
    config.startup_timeout_ms = 20000;
    config.shutdown_timeout_ms = 15000;
    if (!host_->module.configure(config, error)) {
        error = host_->redactError(error);
        host_->configure_error = error;
        kindesk::wipeString(config.auth_passphrase);
        return false;
    }
    kindesk::wipeString(config.auth_passphrase);
    host_->persistence = persistence;
    host_->vault_dir = config.data_dir;
    host_->storage_dir = persistence + "/synthetic-backup-store";
    host_->phrase_path = persistence + "/synthetic-recovery-phrase";
    host_->configure_error.clear();
    host_->configured = true;
    return true;
}

bool KinDeskCoreImpl::loadRootLocked(std::string& error) {
    if (host_->have_root) {
        return true;
    }
    struct stat st {};
    if (::lstat(host_->phrase_path.c_str(), &st) == 0) {
        std::string phrase;
        WipeString wipe{phrase};
        if (!readPhraseFile(host_->phrase_path, phrase, error)) {
            return false;
        }
        std::string phrase_error;
        if (!kindesk::HouseholdRootKey::fromRecoveryPhrase(phrase, host_->root, &phrase_error)) {
            error = "saved synthetic recovery phrase failed its checksum";
            return false;
        }
        host_->have_root = true;
        return true;
    }
    if (errno != ENOENT) {
        error = "cannot inspect the synthetic recovery phrase file";
        return false;
    }
    kindesk::HouseholdRootKey fresh;
    if (!kindesk::HouseholdRootKey::generate(fresh, &error)) {
        error = "could not generate a synthetic recovery phrase";
        return false;
    }
    std::string phrase = fresh.toRecoveryPhrase();
    WipeString wipe{phrase};
    if (!writePhraseFile(host_->phrase_path, phrase, error)) {
        return false;
    }
    host_->root = std::move(fresh);
    host_->have_root = true;
    return true;
}

void KinDeskCoreImpl::onContextReady() {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    (void)ensureConfiguredLocked(error);
}

std::string KinDeskCoreImpl::startEngine(const std::string& request) {
    touch(request);
    std::string error;
    {
        std::lock_guard<std::mutex> lock(host_->mu);
        if (!ensureConfiguredLocked(error)) {
            return failJson(error);
        }
    }
    if (!host_->module.startEngine(error)) {
        std::lock_guard<std::mutex> lock(host_->mu);
        return failJson(host_->redactError(error));
    }
    return statusJson(request);
}

std::string KinDeskCoreImpl::stopEngine(const std::string& request) {
    touch(request);
    {
        std::lock_guard<std::mutex> lock(host_->mu);
        std::string error;
        if (!ensureConfiguredLocked(error)) {
            return failJson(error);
        }
    }
    if (!host_->module.stopEngine()) {
        return failJson("the engine did not stop");
    }
    return statusJson(request);
}

std::string KinDeskCoreImpl::statusJson(const std::string& request) {
    touch(request);
    const std::string status = host_->module.statusJson();
    if (status.empty() || status.front() != '{') {
        return failJson("status unavailable");
    }
    return "{\"ok\":true," + status.substr(1);
}

std::string KinDeskCoreImpl::isRunning(const std::string& request) {
    touch(request);
    const bool running = host_->module.isRunning();
    return std::string("{\"ok\":true,\"running\":") + (running ? "true}" : "false}");
}

std::string KinDeskCoreImpl::pid(const std::string& request) {
    touch(request);
    const bool running = host_->module.isRunning();
    const long long pid = running ? static_cast<long long>(host_->module.pid()) : -1LL;
    return std::string("{\"ok\":true,\"pid\":") + std::to_string(pid) + "}";
}

std::string KinDeskCoreImpl::openKinDeskInBrowser(const std::string& request) {
    touch(request);
#if !defined(__APPLE__) && !defined(__linux__)
    return failJson("Open KinDesk in Browser is not implemented on this operating system");
#else
    std::string url;
    std::string error;
    WipeString wipe{url};
    if (!host_->module.requestLoginHandoffUrl(kHandoffCaller, url, error)) {
        std::lock_guard<std::mutex> lock(host_->mu);
        return failJson(host_->redactError(error));
    }
    if (!kindesk::EngineSupervisor::validateHandoffUrl(url, kPort)) {
        return failJson("refusing a login handoff URL that is not this engine's loopback handoff");
    }
    if (!spawnOpen(url, error)) {
        return failJson(error);
    }
    return "{\"ok\":true}";
#endif
}

std::string KinDeskCoreImpl::createBackup(const std::string& request) {
    touch(request);
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!host_->module.isRunning()) {
        return failJson("Start the engine before creating a backup");
    }
    if (!loadRootLocked(error)) {
        return failJson(error);
    }
    kindesk::LocalDirStorageAdapter storage(host_->storage_dir);
    kindesk::BackupManager manager(storage, host_->root, 1);
    std::string latest;
    if (storage.loadLatestManifestCid(latest, error) && !latest.empty()) {
        std::string dedup_error;
        if (!manager.loadDedupFromManifest(latest, dedup_error)) {
            return failJson(host_->redactError(dedup_error));
        }
    }
    kindesk::BackupResult result;
    if (!manager.createBackupFromEngine(host_->module.hostEngine(), result, error)) {
        return failJson(host_->redactError(error));
    }
    std::string pointer_error;
    const bool pointer_saved = storage.saveLatestManifestCid(result.manifest_cid, pointer_error);
    std::string json = "{\"ok\":true,\"manifest_cid\":\"" + jsonEscape(result.manifest_cid) +
                       "\",\"epoch\":" + std::to_string(result.epoch) +
                       ",\"files_count\":" + std::to_string(result.files_count) +
                       ",\"chunks_uploaded\":" + std::to_string(result.chunks_uploaded) +
                       ",\"chunks_reused\":" + std::to_string(result.chunks_reused) +
                       ",\"latest_pointer_saved\":" + (pointer_saved ? "true" : "false") + "}";
    return json;
}

std::string KinDeskCoreImpl::testingRecoveryPhrase(const std::string& request) {
    touch(request);
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!loadRootLocked(error)) {
        return failJson(error);
    }
    std::string phrase = host_->root.toRecoveryPhrase();
    WipeString wipe{phrase};
    return std::string("{\"ok\":true,\"recovery_phrase\":\"") + jsonEscape(phrase) + "\"}";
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
    if (target == host_->storage_dir || startsWith(target, host_->storage_dir + "/") ||
        target == host_->phrase_path) {
        error = "refusing to restore over the backup store";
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

std::string KinDeskCoreImpl::restoreIntoLocked(const std::string& manifest_cid,
                                              const std::string& recovery_phrase,
                                              const std::string& target, std::string& error) {
    if (!kindesk::isValidCid(manifest_cid)) {
        error = "malformed manifest CID";
        return {};
    }
    if (recovery_phrase.empty()) {
        error = "recovery phrase is empty";
        return {};
    }
    if (!targetAllowedLocked(target, error)) {
        return {};
    }
    kindesk::HouseholdRootKey key;
    std::string phrase_error;
    if (!kindesk::HouseholdRootKey::fromRecoveryPhrase(recovery_phrase, key, &phrase_error)) {
        error = "the recovery phrase did not open this backup";
        return {};
    }
    kindesk::LocalDirStorageAdapter storage(host_->storage_dir);
    kindesk::BackupManager manager(storage, key, 1);
    kindesk::RestoreResult result;
    if (!manager.restoreBackupToDir(manifest_cid, target, 1, result, error)) {
        error = host_->redactError(error);
        return {};
    }
    return std::string("{\"epoch\":") + std::to_string(result.epoch) +
           ",\"db_size\":" + std::to_string(result.db_size) +
           ",\"files_restored\":" + std::to_string(result.files_restored) + "}";
}

std::string KinDeskCoreImpl::restoreBackup(const std::string& manifest_cid,
                                           const std::string& recovery_phrase,
                                           const std::string& target_dir) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    const std::string body = restoreIntoLocked(manifest_cid, recovery_phrase, target_dir, error);
    if (body.empty()) {
        return failJson(error.empty() ? "restore failed" : error);
    }
    return std::string("{\"ok\":true,") + body.substr(1);
}

std::string KinDeskCoreImpl::wipeAndRestoreTest(const std::string& manifest_cid,
                                                const std::string& recovery_phrase) {
    std::lock_guard<std::mutex> lock(host_->mu);
    std::string error;
    if (!ensureConfiguredLocked(error)) {
        return failJson(error);
    }
    if (!kindesk::isValidCid(manifest_cid)) {
        return failJson("malformed manifest CID");
    }
    if (recovery_phrase.empty()) {
        return failJson("recovery phrase is empty");
    }
    if (host_->vault_dir != host_->persistence + "/synthetic-test-vault") {
        return failJson("refusing to wipe a vault that is not the synthetic test vault");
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
    const std::string body =
        restoreIntoLocked(manifest_cid, recovery_phrase, host_->vault_dir, error);
    if (body.empty()) {
        return failWiped(error.empty() ? "restore failed" : error);
    }
    return std::string("{\"ok\":true,\"wiped\":true,") + body.substr(1);
}
