// Phase-4A gate tests: the stateful `HouseholdController` (passphrase auth,
// lockout, encrypted local state), the Logos adapter seams (callback + shared
// directory transports) and the KDP2 pairing / rotation / recovery-restore E2E.
//
// No test framework: the same CHECK/REQUIRE macros as the other kindesk_core
// test binaries keep the standalone build dependency-free. Every test uses 100%
// synthetic data in a throwaway mkdtemp directory; no PHI, no real vault, and
// no secret is ever printed.
#include <algorithm>
#include <array>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <map>
#include <memory>
#include <span>
#include <string>
#include <vector>

#include <arpa/inet.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#include "crypto.hpp"
#include "device_identity.hpp"
#include "engine_supervisor.hpp"
#include "household_controller.hpp"
#include "logos_adapters.hpp"
#include "secret_wipe.hpp"
#include "storage_adapter.hpp"
#include "sync_engine.hpp"
#include "sync_store.hpp"

#ifndef KINDESK_PYTHON_BIN
#define KINDESK_PYTHON_BIN ""
#endif
#ifndef KINDESK_REPO_ROOT
#define KINDESK_REPO_ROOT ""
#endif

namespace {

using kindesk::BackupResult;
using kindesk::CallbackMessagingTransport;
using kindesk::CallbackStorageAdapter;
using kindesk::DeviceIdentity;
using kindesk::EnvelopeHeader;
using kindesk::EnvelopeKind;
using kindesk::EpochKey;
using kindesk::EpochKeyring;
using kindesk::HouseholdController;
using kindesk::HouseholdControllerConfig;
using kindesk::LocalDirStorageAdapter;
using kindesk::MessagingTransport;
using kindesk::RestoreResult;
using kindesk::RbsrKey;
using kindesk::SealedEventStore;
using kindesk::SecretBytes;
using kindesk::SharedDirMessagingTransport;
using kindesk::SignedSealedEvent;
using kindesk::SyncEngine;
using kindesk::SyncStats;
using kindesk::TrustedPeerSet;

const char kSyntheticPassphrase[] = "synthetic-phase4a-passphrase";
const char kCanaryPatient[] = "SYNTH_CANARY_PATIENT_MEERA_7741";
const char kCanaryBiomarker[] = "SYNTH_CANARY_BIOMARKER_TSH_991";
const char kCanaryNote[] = "SYNTH_CANARY_NOTE_PRIVATE_882";
const char kCanaryEpoch2[] = "EPOCH2_SECRET_ALLERGY_CANARY";

// ---------------------------------------------------------------- framework --

int g_checks = 0;
int g_failures = 0;
const char* g_current_test = "";

void reportFailure(const char* file, int line, const std::string& message) {
    ++g_failures;
    std::printf("  FAIL %s:%d [%s] %s\n", file, line, g_current_test, message.c_str());
}

#define CHECK(condition)                                                          \
    do {                                                                          \
        ++g_checks;                                                               \
        if (!(condition)) {                                                       \
            reportFailure(__FILE__, __LINE__, "CHECK(" #condition ")");           \
        }                                                                         \
    } while (false)

#define REQUIRE(condition)                                                        \
    do {                                                                          \
        ++g_checks;                                                               \
        if (!(condition)) {                                                       \
            reportFailure(__FILE__, __LINE__, "REQUIRE(" #condition ")");         \
            return;                                                               \
        }                                                                         \
    } while (false)

/// Throwaway directory removed on scope exit.
class TempDir {
public:
    explicit TempDir(const char* pattern) {
        std::vector<char> buffer(pattern, pattern + std::strlen(pattern) + 1);
        if (::mkdtemp(buffer.data()) != nullptr) {
            path_ = buffer.data();
        }
    }
    ~TempDir() {
        if (!path_.empty()) {
            std::error_code ec;
            std::filesystem::remove_all(path_, ec);
        }
    }
    TempDir(const TempDir&) = delete;
    TempDir& operator=(const TempDir&) = delete;

    const std::string& path() const { return path_; }

private:
    std::string path_;
};

// ------------------------------------------------------------------ helpers --

std::vector<std::uint8_t> bytesOf(const std::string& text) {
    return std::vector<std::uint8_t>(text.begin(), text.end());
}

bool readFileBytes(const std::string& path, std::vector<std::uint8_t>* out) {
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        return false;
    }
    out->assign(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
    return true;
}

bool writePrivateFile(const std::string& path, const std::vector<std::uint8_t>& bytes) {
    std::error_code ec;
    const std::filesystem::path parent = std::filesystem::path(path).parent_path();
    std::filesystem::create_directories(parent, ec);
    if (ec) {
        return false;
    }
    ::chmod(parent.c_str(), 0700);
    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    if (!out) {
        return false;
    }
    out.write(reinterpret_cast<const char*>(bytes.data()),
              static_cast<std::streamsize>(bytes.size()));
    out.close();
    return ::chmod(path.c_str(), 0600) == 0;
}

bool containsBytes(const std::vector<std::uint8_t>& haystack, const std::string& needle) {
    if (needle.empty() || haystack.size() < needle.size()) {
        return false;
    }
    return std::search(haystack.begin(), haystack.end(), needle.begin(), needle.end()) !=
           haystack.end();
}

/// True when any regular file under `root` contains `needle`.
bool directoryContains(const std::string& root, const std::string& needle) {
    std::error_code ec;
    if (!std::filesystem::exists(root, ec)) {
        return false;
    }
    for (const auto& entry : std::filesystem::recursive_directory_iterator(root, ec)) {
        if (ec) {
            return false;
        }
        if (!entry.is_regular_file(ec)) {
            continue;
        }
        std::vector<std::uint8_t> bytes;
        if (!readFileBytes(entry.path().string(), &bytes)) {
            continue;
        }
        if (containsBytes(bytes, needle)) {
            return true;
        }
    }
    return false;
}

/// True when the single file `path` contains the raw `needle` bytes.
bool fileContainsBytes(const std::string& path, const std::vector<std::uint8_t>& needle) {
    if (needle.empty()) {
        return false;
    }
    std::vector<std::uint8_t> bytes;
    if (!readFileBytes(path, &bytes) || bytes.size() < needle.size()) {
        return false;
    }
    return std::search(bytes.begin(), bytes.end(), needle.begin(), needle.end()) != bytes.end();
}

/// True when the single file `path` contains `needle`.
bool fileContains(const std::string& path, const std::string& needle) {
    std::vector<std::uint8_t> bytes;
    if (!readFileBytes(path, &bytes)) {
        return false;
    }
    return containsBytes(bytes, needle);
}

/// The permission bits of `path`, or 0 when it cannot be stat'ed.
std::uint32_t fileModeOf(const std::string& path) {
    struct stat st {};
    if (::lstat(path.c_str(), &st) != 0) {
        return 0;
    }
    return static_cast<std::uint32_t>(st.st_mode & 0777);
}

bool isLowerHex(const std::string& value, std::size_t expected_length) {
    if (value.size() != expected_length) {
        return false;
    }
    for (const char c : value) {
        const bool digit = c >= '0' && c <= '9';
        const bool lower = c >= 'a' && c <= 'f';
        if (!digit && !lower) {
            return false;
        }
    }
    return true;
}

bool allZero(const std::vector<std::uint8_t>& bytes) {
    return std::all_of(bytes.begin(), bytes.end(),
                       [](std::uint8_t b) { return b == 0; });
}

/// A synthetic opaque topic id: 64 lowercase hex characters.
std::string syntheticTopicIdHex() {
    return kindesk::sha256Hex(bytesOf("synthetic-phase4a-topic"));
}

std::string paddedIndex(std::size_t value) {
    std::string digits = std::to_string(value);
    while (digits.size() < 6) {
        digits.insert(digits.begin(), '0');
    }
    return digits;
}

bool hasMagic(const std::vector<std::uint8_t>& wire, const char* magic) {
    return wire.size() >= 4 && std::memcmp(wire.data(), magic, 4) == 0;
}

/// Builds a synthetic sync event JSON of exactly `total_bytes` bytes whose
/// payload filler embeds `canaries` verbatim.
std::string buildEventJson(const std::string& event_id, const std::string& hlc,
                           std::size_t total_bytes, const std::vector<std::string>& canaries) {
    const std::string prefix = "{\"event_id\":\"" + event_id + "\",\"hlc\":\"" + hlc +
                               "\",\"kind\":\"entity.upsert\",\"origin_device\":\"device-a\""
                               ",\"payload\":\"";
    const std::string suffix = "\",\"created_at\":\"2026-01-01T00:00:00+00:00\"}";
    if (prefix.size() + suffix.size() >= total_bytes) {
        return std::string();
    }
    std::string filler;
    filler.reserve(total_bytes - prefix.size() - suffix.size());
    std::size_t cursor = 0;
    while (filler.size() < total_bytes - prefix.size() - suffix.size()) {
        if (!canaries.empty()) {
            filler += canaries[cursor % canaries.size()];
            filler += ' ';
            ++cursor;
            continue;
        }
        filler += 'S';
    }
    filler.resize(total_bytes - prefix.size() - suffix.size());
    return prefix + filler + suffix;
}

// ------------------------------------------------------ tiny JSON readers ----

/// The offset just past `"key":` in `json`, whitespace tolerant.
bool findJsonValue(const std::string& json, const std::string& key, std::size_t* at_out) {
    const std::string needle = "\"" + key + "\"";
    std::size_t at = json.find(needle);
    if (at == std::string::npos) {
        return false;
    }
    at += needle.size();
    while (at < json.size() && (json[at] == ' ' || json[at] == '\t' || json[at] == '\n')) {
        ++at;
    }
    if (at >= json.size() || json[at] != ':') {
        return false;
    }
    ++at;
    while (at < json.size() && (json[at] == ' ' || json[at] == '\t' || json[at] == '\n')) {
        ++at;
    }
    if (at >= json.size()) {
        return false;
    }
    *at_out = at;
    return true;
}

bool jsonBoolField(const std::string& json, const std::string& key, bool* out) {
    std::size_t at = 0;
    if (!findJsonValue(json, key, &at)) {
        return false;
    }
    if (json.compare(at, 4, "true") == 0) {
        *out = true;
        return true;
    }
    if (json.compare(at, 5, "false") == 0) {
        *out = false;
        return true;
    }
    return false;
}

bool jsonIntField(const std::string& json, const std::string& key, long long* out) {
    std::size_t at = 0;
    if (!findJsonValue(json, key, &at)) {
        return false;
    }
    std::size_t end = at;
    if (end < json.size() && (json[end] == '-' || json[end] == '+')) {
        ++end;
    }
    const std::size_t digits_start = end;
    while (end < json.size() && json[end] >= '0' && json[end] <= '9') {
        ++end;
    }
    if (end == digits_start) {
        return false;
    }
    *out = std::strtoll(json.substr(at, end - at).c_str(), nullptr, 10);
    return true;
}

// --------------------------------------------------------- process helpers ---

std::string resolveConfigured(const char* env_name, const char* compiled) {
    const char* from_env = ::getenv(env_name);
    if (from_env != nullptr && from_env[0] != '\0') {
        return std::string(from_env);
    }
    return std::string(compiled);
}

bool pickFreeLoopbackPort(std::uint16_t* port_out) {
    const int fd = ::socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        return false;
    }
    struct sockaddr_in addr {};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = 0;
    if (::bind(fd, reinterpret_cast<struct sockaddr*>(&addr), sizeof(addr)) != 0) {
        ::close(fd);
        return false;
    }
    socklen_t len = sizeof(addr);
    if (::getsockname(fd, reinterpret_cast<struct sockaddr*>(&addr), &len) != 0) {
        ::close(fd);
        return false;
    }
    *port_out = ntohs(addr.sin_port);
    ::close(fd);
    return *port_out != 0;
}

/// Runs `program` with `args` in `cwd`, capturing stdout. stderr is discarded.
bool runCommand(const std::string& program, const std::vector<std::string>& args,
                const std::string& cwd, std::string* stdout_out, std::string* error_out) {
    int pipe_fds[2];
    if (::pipe(pipe_fds) != 0) {
        *error_out = std::string("pipe: ") + std::strerror(errno);
        return false;
    }
    const pid_t child = ::fork();
    if (child < 0) {
        ::close(pipe_fds[0]);
        ::close(pipe_fds[1]);
        *error_out = std::string("fork: ") + std::strerror(errno);
        return false;
    }
    if (child == 0) {
        ::close(pipe_fds[0]);
        ::dup2(pipe_fds[1], STDOUT_FILENO);
        const int devnull = ::open("/dev/null", O_WRONLY);
        if (devnull >= 0) {
            ::dup2(devnull, STDERR_FILENO);
            ::close(devnull);
        }
        ::close(pipe_fds[1]);
        if (::chdir(cwd.c_str()) != 0) {
            ::_exit(126);
        }
        std::vector<std::string> argv_storage;
        argv_storage.push_back(program);
        for (const std::string& arg : args) {
            argv_storage.push_back(arg);
        }
        std::vector<char*> argv;
        argv.reserve(argv_storage.size() + 1);
        for (std::string& arg : argv_storage) {
            argv.push_back(arg.data());
        }
        argv.push_back(nullptr);
        ::execv(program.c_str(), argv.data());
        ::_exit(127);
    }

    ::close(pipe_fds[1]);
    std::string captured;
    char buffer[8192];
    while (true) {
        const ssize_t n = ::read(pipe_fds[0], buffer, sizeof(buffer));
        if (n > 0) {
            captured.append(buffer, static_cast<std::size_t>(n));
            continue;
        }
        if (n == 0) {
            break;
        }
        if (errno == EINTR) {
            continue;
        }
        break;
    }
    ::close(pipe_fds[0]);

    int status = 0;
    while (::waitpid(child, &status, 0) < 0 && errno == EINTR) {
    }
    if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) {
        *error_out = "command failed: " + program;
        return false;
    }
    *stdout_out = captured;
    return true;
}

// ---------------------------------------------------------- sync scaffolding --

/// One synthetic household device: identity, trust set, keyring and store.
struct SyntheticDevice {
    DeviceIdentity identity;
    TrustedPeerSet trusted_peers;
    EpochKeyring keyring;
    SealedEventStore store;
};

bool makeEpochKey(std::uint32_t epoch, EpochKey& out) {
    std::string error;
    return kindesk::generateEpochKey(epoch, out, &error);
}

/// Copies `source` into a second `EpochKey` so two devices can hold the same
/// random epoch secret without ever sharing an object.
EpochKey cloneEpochKey(const EpochKey& source) {
    EpochKey copy;
    copy.epoch = source.epoch;
    copy.secret = source.secret.clone();
    return copy;
}

/// Everything the shared-directory spool currently holds for `topic_hex`.
struct SpoolAudit {
    std::size_t frames = 0;
    std::size_t bytes = 0;
    std::size_t max_frame = 0;
    std::size_t kdr1_frames = 0;
    std::size_t kds1_frames = 0;
    bool all_within_budget = true;
};

bool auditSpool(const std::string& spool_dir, const std::string& topic_hex, SpoolAudit* out) {
    const std::string topic_dir = spool_dir + "/" + topic_hex;
    std::error_code ec;
    if (!std::filesystem::exists(topic_dir, ec)) {
        return false;
    }
    for (const auto& entry : std::filesystem::directory_iterator(topic_dir, ec)) {
        if (ec) {
            return false;
        }
        if (!entry.is_regular_file(ec)) {
            continue;
        }
        std::vector<std::uint8_t> wire;
        if (!readFileBytes(entry.path().string(), &wire)) {
            continue;
        }
        ++out->frames;
        out->bytes += wire.size();
        out->max_frame = std::max(out->max_frame, wire.size());
        if (wire.size() > kindesk::kMaxDeliveryMessageBytes) {
            out->all_within_budget = false;
        }
        if (hasMagic(wire, "KDR1")) {
            ++out->kdr1_frames;
        }
        if (hasMagic(wire, "KDS1")) {
            ++out->kds1_frames;
        }
    }
    return true;
}

/// Relative path -> SHA-256 hex for every regular file under `root`.
bool fileSha256Map(const std::string& root, std::map<std::string, std::string>* out) {
    std::error_code ec;
    if (!std::filesystem::exists(root, ec)) {
        return false;
    }
    for (const auto& entry : std::filesystem::recursive_directory_iterator(root, ec)) {
        if (ec) {
            return false;
        }
        if (!entry.is_regular_file(ec)) {
            continue;
        }
        std::vector<std::uint8_t> bytes;
        if (!readFileBytes(entry.path().string(), &bytes)) {
            return false;
        }
        const std::string rel =
            std::filesystem::relative(entry.path(), root, ec).generic_string();
        if (ec) {
            return false;
        }
        (*out)[rel] = kindesk::sha256Hex(
            std::span<const std::uint8_t>(bytes.data(), bytes.size()));
    }
    return true;
}

/// The deterministic injected clock used by the auth / lockout test.
std::uint64_t g_now_ms = 0;

// ------------------------- 1. core auth, lockout and encrypted local state --

void test_household_core_auth_lockout_and_encrypted_state() {
    TempDir scratch("/tmp/kd-p4a-auth-XXXXXX");
    REQUIRE(!scratch.path().empty());

    g_now_ms = 1'760'000'000'000ull;

    const std::string passphrase = kSyntheticPassphrase;
    const std::string short_passphrase = "short77";  // 7 characters: refused

    HouseholdControllerConfig config;
    config.state_dir = scratch.path() + "/state";
    config.storage_dir = scratch.path() + "/storage";
    config.transport_dir = scratch.path() + "/transport";
    config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
    config.session_idle_timeout_ms = 60'000;
    config.max_auth_failures = 3;
    config.lockout_window_ms = 120'000;
    config.now_ms_fn = []() { return g_now_ms; };

    HouseholdController controller(config);
    CHECK(!controller.isInitialized());
    CHECK(!controller.isUnlocked());
    CHECK(controller.syncEngineForTesting() == nullptr);

    // A passphrase shorter than the fail-closed minimum never creates anything.
    {
        std::string token;
        std::string phrase;
        std::string wrap_cid;
        std::string error;
        CHECK(!controller.initializeHousehold(short_passphrase, token, phrase, wrap_cid, error));
        CHECK(!error.empty());
        CHECK(!controller.isInitialized());
        CHECK(!controller.isUnlocked());
        kindesk::wipeString(phrase);
    }

    std::string session_token;
    std::string recovery_phrase;
    std::string recovery_wrap_cid;
    std::string error;
    REQUIRE(controller.initializeHousehold(passphrase, session_token, recovery_phrase,
                                           recovery_wrap_cid, error));
    CHECK(controller.isInitialized());
    CHECK(controller.isUnlocked());
    CHECK(isLowerHex(session_token, 64));
    CHECK(kindesk::isValidCid(recovery_wrap_cid));

    // Exactly 24 lowercase words from the recovery wordlist, single-spaced.
    {
        std::size_t words = 0;
        bool shape_ok = !recovery_phrase.empty();
        std::size_t start = 0;
        while (start <= recovery_phrase.size()) {
            const std::size_t space = recovery_phrase.find(' ', start);
            const std::size_t end =
                space == std::string::npos ? recovery_phrase.size() : space;
            const std::string word = recovery_phrase.substr(start, end - start);
            std::uint16_t index = 0;
            if (word.empty() || !kindesk::recoveryWordIndex(word, &index)) {
                shape_ok = false;
            }
            ++words;
            if (space == std::string::npos) {
                break;
            }
            start = space + 1;
        }
        CHECK(shape_ok);
        CHECK(words == kindesk::kRecoveryWordCount);
        for (std::size_t i = 0; i < recovery_phrase.size(); ++i) {
            const char c = recovery_phrase[i];
            const bool ok = (c >= 'a' && c <= 'z') || c == ' ';
            if (!ok) {
                CHECK(false);
                break;
            }
        }
    }

    // The auth file is 0600 and holds only version / salt / verifier / iterations.
    const std::string auth_path = config.state_dir + "/household_auth.json";
    const std::string state_path = config.state_dir + "/keyring_state.kdl1";
    CHECK(fileModeOf(auth_path) == 0600);
    CHECK(fileModeOf(state_path) == 0600);

    std::vector<std::uint8_t> auth_bytes;
    REQUIRE(readFileBytes(auth_path, &auth_bytes));
    const std::string auth_text(auth_bytes.begin(), auth_bytes.end());
    CHECK(auth_text.find("\"version\"") != std::string::npos);
    CHECK(auth_text.find("\"salt_hex\"") != std::string::npos);
    CHECK(auth_text.find("\"verifier_hex\"") != std::string::npos);
    CHECK(auth_text.find("\"iterations\"") != std::string::npos);
    CHECK(!containsBytes(auth_bytes, passphrase));
    CHECK(auth_text.find("passphrase") == std::string::npos);
    CHECK(auth_text.find("recovery") == std::string::npos);
    CHECK(auth_text.find("seed") == std::string::npos);
    CHECK(auth_text.find("epoch_key") == std::string::npos);

    // The local state is a sealed LocalKeyringState KDL1 envelope padded to a
    // 16 KiB multiple, so its length leaks nothing about the payload.
    std::vector<std::uint8_t> state_bytes;
    REQUIRE(readFileBytes(state_path, &state_bytes));
    EnvelopeHeader header;
    std::string header_error;
    REQUIRE(kindesk::inspectEnvelopeHeader(state_bytes, header, &header_error));
    CHECK(header.kind == EnvelopeKind::LocalKeyringState);
    CHECK(header.version == 1);
    CHECK(header.epoch == 1);
    REQUIRE(state_bytes.size() > kindesk::kEnvelopeHeaderBytes +
                                    kindesk::kEnvelopeLengthPrefixBytes +
                                    kindesk::kEnvelopeTagBytes);
    const std::size_t inner_size = state_bytes.size() - kindesk::kEnvelopeHeaderBytes -
                                   kindesk::kEnvelopeLengthPrefixBytes -
                                   kindesk::kEnvelopeTagBytes;
    CHECK(inner_size > 0);
    CHECK(inner_size % (16u * 1024u) == 0);

    // Nothing secret ever reaches the state directory in plaintext.
    CHECK(!directoryContains(config.state_dir, passphrase));
    CHECK(!directoryContains(config.state_dir, recovery_phrase));
    CHECK(!directoryContains(config.state_dir, session_token));
    {
        std::size_t start = 0;
        while (start < recovery_phrase.size()) {
            const std::size_t space = recovery_phrase.find(' ', start);
            const std::size_t end =
                space == std::string::npos ? recovery_phrase.size() : space;
            const std::string word = recovery_phrase.substr(start, end - start);
            // Only the long words: a 4-character word can collide with random
            // ciphertext by chance, a 6+ character one effectively cannot.
            if (word.size() >= 6) {
                CHECK(!directoryContains(config.state_dir, word));
            }
            if (space == std::string::npos) {
                break;
            }
            start = space + 1;
        }
    }

    // The device's own public identity is inside the sealed blob, never in the
    // clear on disk.
    std::string device_id;
    std::string ed25519_pub_hex;
    std::string x25519_pub_hex;
    REQUIRE(controller.getDevicePublicIdentity(session_token, device_id, ed25519_pub_hex,
                                               x25519_pub_hex, error));
    CHECK(isLowerHex(device_id, 16));
    CHECK(isLowerHex(ed25519_pub_hex, 64));
    CHECK(isLowerHex(x25519_pub_hex, 64));
    {
        std::vector<std::uint8_t> ed_pub;
        std::vector<std::uint8_t> x_pub;
        REQUIRE(kindesk::fromHex(ed25519_pub_hex, ed_pub));
        REQUIRE(kindesk::fromHex(x25519_pub_hex, x_pub));
        CHECK(!containsBytes(state_bytes, ed25519_pub_hex));
        CHECK(!containsBytes(state_bytes, x25519_pub_hex));
        CHECK(!fileContainsBytes(state_path, ed_pub));
        CHECK(!fileContainsBytes(state_path, x_pub));
    }

    // A wrong token is refused for an authenticated call.
    {
        std::string bad_id;
        std::string bad_ed;
        std::string bad_x;
        std::string bad_error;
        CHECK(!controller.getDevicePublicIdentity(std::string(64, '0'), bad_id, bad_ed, bad_x,
                                                  bad_error));
        CHECK(!bad_error.empty());
    }

    // ------------------------------------------------- locked status is clean --

    controller.forceLock();
    CHECK(!controller.isUnlocked());
    CHECK(controller.syncEngineForTesting() == nullptr);

    const std::string auth_locked = controller.authStatusJson();
    bool flag = true;
    long long number = -1;
    REQUIRE(jsonBoolField(auth_locked, "initialized", &flag));
    CHECK(flag);
    REQUIRE(jsonBoolField(auth_locked, "unlocked", &flag));
    CHECK(!flag);
    REQUIRE(jsonBoolField(auth_locked, "locked_out", &flag));
    CHECK(!flag);
    REQUIRE(jsonIntField(auth_locked, "failed_attempts", &number));
    CHECK(number == 0);
    CHECK(auth_locked.find(session_token) == std::string::npos);
    CHECK(auth_locked.find(passphrase) == std::string::npos);
    CHECK(auth_locked.find(recovery_phrase) == std::string::npos);

    const std::string sync_locked = controller.syncStatusJson();
    REQUIRE(jsonBoolField(sync_locked, "initialized", &flag));
    CHECK(flag);
    REQUIRE(jsonBoolField(sync_locked, "joined", &flag));
    CHECK(!flag);
    REQUIRE(jsonBoolField(sync_locked, "unlocked", &flag));
    CHECK(!flag);
    // A locked controller never discloses the device id: it is authenticated
    // data, handed out only by getDevicePublicIdentity().
    CHECK(sync_locked.find("device_id") == std::string::npos);
    REQUIRE(jsonIntField(sync_locked, "active_epoch", &number));
    CHECK(number == 0);
    REQUIRE(jsonIntField(sync_locked, "trusted_peers_active", &number));
    CHECK(number == 0);
    REQUIRE(jsonIntField(sync_locked, "trusted_peers_revoked", &number));
    CHECK(number == 0);
    REQUIRE(jsonIntField(sync_locked, "stored_frames", &number));
    CHECK(number == 0);
    REQUIRE(jsonIntField(sync_locked, "purged_ids", &number));
    CHECK(number == 0);
    REQUIRE(jsonIntField(sync_locked, "last_pulled_seq", &number));
    CHECK(number == 0);
    REQUIRE(jsonBoolField(sync_locked, "has_latest_backup", &flag));
    CHECK(!flag);
    CHECK(sync_locked.find(session_token) == std::string::npos);
    CHECK(sync_locked.find(passphrase) == std::string::npos);
    CHECK(sync_locked.find(recovery_phrase) == std::string::npos);
    CHECK(sync_locked.find(device_id) == std::string::npos);

    // ------------------------------------------- failures, lockout, recovery --

    for (int attempt = 1; attempt <= 3; ++attempt) {
        std::string token;
        std::string attempt_error;
        CHECK(!controller.unlockSession("wrong-passphrase-" + std::to_string(attempt), token,
                                        attempt_error));
        CHECK(!controller.isUnlocked());
        long long failed = -1;
        REQUIRE(jsonIntField(controller.authStatusJson(), "failed_attempts", &failed));
        CHECK(failed == attempt);
    }
    REQUIRE(jsonBoolField(controller.authStatusJson(), "locked_out", &flag));
    CHECK(flag);

    // A correct passphrase inside the lockout window is still refused.
    {
        std::string token;
        std::string window_error;
        g_now_ms += config.lockout_window_ms - 1;
        CHECK(!controller.unlockSession(passphrase, token, window_error));
        CHECK(!controller.isUnlocked());
        CHECK(!window_error.empty());
    }

    // Once the injected clock passes the window, the same passphrase works and
    // the failure counter resets.
    std::string unlocked_token;
    {
        std::string unlock_error;
        g_now_ms += 2;
        REQUIRE(controller.unlockSession(passphrase, unlocked_token, unlock_error));
        CHECK(controller.isUnlocked());
        CHECK(isLowerHex(unlocked_token, 64));
        CHECK(unlocked_token != session_token);
        long long failed = -1;
        REQUIRE(jsonIntField(controller.authStatusJson(), "failed_attempts", &failed));
        CHECK(failed == 0);
        REQUIRE(jsonBoolField(controller.authStatusJson(), "locked_out", &flag));
        CHECK(!flag);
    }

    // Unauthenticated syncStatusJson never discloses device_id, tokens or secrets.
    {
        const std::string sync_open = controller.syncStatusJson();
        CHECK(sync_open.find("device_id") == std::string::npos);
        CHECK(sync_open.find(device_id) == std::string::npos);
        CHECK(sync_open.find(unlocked_token) == std::string::npos);
        CHECK(sync_open.find(passphrase) == std::string::npos);
    }

    // The token works for an authenticated call.
    std::string again_id;
    std::string again_ed;
    std::string again_x;
    REQUIRE(controller.getDevicePublicIdentity(unlocked_token, again_id, again_ed, again_x,
                                               error));
    CHECK(again_id == device_id);
    CHECK(again_ed == ed25519_pub_hex);

    // An idle timeout past the window auto-locks and wipes.
    g_now_ms += config.session_idle_timeout_ms + 1;
    std::string idle_error;
    CHECK(!controller.getDevicePublicIdentity(unlocked_token, again_id, again_ed, again_x,
                                              idle_error));
    CHECK(!idle_error.empty());
    CHECK(!controller.isUnlocked());
    CHECK(controller.syncEngineForTesting() == nullptr);
    REQUIRE(jsonBoolField(controller.authStatusJson(), "unlocked", &flag));
    CHECK(!flag);
    const std::string sync_after_idle = controller.syncStatusJson();
    CHECK(sync_after_idle.find("device_id") == std::string::npos);
    CHECK(sync_after_idle.find(device_id) == std::string::npos);

    // forceLock() wipes a live session too, and the token stops working.
    {
        std::string relock_token;
        std::string relock_error;
        REQUIRE(controller.unlockSession(passphrase, relock_token, relock_error));
        CHECK(controller.isUnlocked());
        controller.forceLock();
        CHECK(!controller.isUnlocked());
        CHECK(controller.syncEngineForTesting() == nullptr);
        std::string force_error;
        CHECK(!controller.getDevicePublicIdentity(relock_token, again_id, again_ed, again_x,
                                                  force_error));
        kindesk::wipeString(relock_token);
    }

    // lockSession() validates the token it is given.
    {
        std::string final_token;
        std::string final_error;
        REQUIRE(controller.unlockSession(passphrase, final_token, final_error));
        std::string bogus_error;
        CHECK(!controller.lockSession(std::string(64, 'a'), bogus_error));
        CHECK(controller.isUnlocked());
        std::string lock_error;
        CHECK(controller.lockSession(final_token, lock_error));
        CHECK(!controller.isUnlocked());
        CHECK(controller.syncEngineForTesting() == nullptr);
        kindesk::wipeString(final_token);
    }

    // The state directory still holds no secret after every unlock / lock cycle.
    CHECK(!directoryContains(config.state_dir, passphrase));
    CHECK(!directoryContains(config.state_dir, recovery_phrase));
    CHECK(!directoryContains(config.state_dir, session_token));
    CHECK(!directoryContains(config.state_dir, unlocked_token));

    kindesk::wipeString(recovery_phrase);
    kindesk::wipeString(session_token);
    kindesk::wipeString(unlocked_token);
}

// --------------------------------------- 2. adapter seams fail closed -------

void test_callback_adapters_fail_closed_on_tamper_and_oversize() {
    TempDir scratch("/tmp/kd-p4a-adapters-XXXXXX");
    REQUIRE(!scratch.path().empty());

    const std::string topic = syntheticTopicIdHex();
    REQUIRE(topic.size() == 64);
    CHECK(kindesk::isValidTopicIdHex(topic));
    CHECK(!kindesk::isValidTopicIdHex(std::string()));
    CHECK(!kindesk::isValidTopicIdHex(std::string(63, 'a')));
    CHECK(!kindesk::isValidTopicIdHex(std::string(64, 'A')));
    CHECK(!kindesk::isValidTopicIdHex("not-a-topic"));

    // ------------------------------------------------ CallbackStorageAdapter --

    std::map<std::string, std::vector<std::uint8_t>> blobs;
    std::size_t put_calls = 0;
    std::size_t get_calls = 0;
    std::size_t has_calls = 0;

    CallbackStorageAdapter::PutFn put_fn =
        [&](const std::string& cid_in, std::span<const std::uint8_t> sealed_bytes,
            std::string& error_out) {
            (void)error_out;
            ++put_calls;
            blobs[cid_in] = std::vector<std::uint8_t>(sealed_bytes.begin(), sealed_bytes.end());
            return true;
        };
    CallbackStorageAdapter::GetFn get_fn =
        [&](const std::string& cid_in, std::vector<std::uint8_t>& bytes_out,
            std::string& error_out) {
            ++get_calls;
            const auto found = blobs.find(cid_in);
            if (found == blobs.end()) {
                error_out = "blob not found";
                return false;
            }
            bytes_out = found->second;
            return true;
        };
    CallbackStorageAdapter::HasFn has_fn = [&](const std::string& cid_in) {
        ++has_calls;
        return blobs.find(cid_in) != blobs.end();
    };

    CallbackStorageAdapter adapter(put_fn, get_fn, has_fn);
    const std::vector<std::uint8_t> payload = bytesOf("synthetic-sealed-blob-payload");

    std::string cid;
    std::string error;
    REQUIRE(adapter.putBlob(payload, cid, error));
    CHECK(cid == std::string(kindesk::kCidPrefix) +
                    kindesk::sha256Hex(std::span<const std::uint8_t>(payload.data(),
                                                                     payload.size())));
    CHECK(kindesk::isValidCid(cid));
    CHECK(put_calls == 1);
    CHECK(adapter.hasBlob(cid));
    CHECK(has_calls == 1);

    std::vector<std::uint8_t> fetched;
    REQUIRE(adapter.getBlob(cid, fetched, error));
    CHECK(fetched == payload);
    CHECK(adapter.verifyBlob(cid));

    // A gateway that substitutes bytes fails closed and the buffer is wiped.
    CallbackStorageAdapter::GetFn tamper_get =
        [](const std::string& cid_in, std::vector<std::uint8_t>& bytes_out,
           std::string& error_out) {
            (void)cid_in;
            (void)error_out;
            bytes_out = std::vector<std::uint8_t>(32, 0x5a);
            return true;
        };
    CallbackStorageAdapter tamper_adapter(put_fn, tamper_get, has_fn);
    std::vector<std::uint8_t> tampered = bytesOf("stale-buffer-that-must-be-wiped");
    CHECK(!tamper_adapter.getBlob(cid, tampered, error));
    CHECK(!error.empty());
    CHECK(allZero(tampered));
    CHECK(!tamper_adapter.verifyBlob(cid));

    // An invalid CID is refused before the host callback is reached.
    {
        const std::size_t gets_before = get_calls;
        const std::size_t has_before = has_calls;
        std::vector<std::uint8_t> refused;
        CHECK(!adapter.getBlob("not-a-cid", refused, error));
        CHECK(!adapter.getBlob("kdc1_" + std::string(63, 'a'), refused, error));
        CHECK(!adapter.hasBlob("kdc1_" + std::string(64, 'A')));
        CHECK(get_calls == gets_before);
        CHECK(has_calls == has_before);
    }

    // A missing callback fails closed instead of throwing.
    {
        CallbackStorageAdapter::PutFn no_put;
        CallbackStorageAdapter::GetFn no_get;
        CallbackStorageAdapter::HasFn no_has;
        CallbackStorageAdapter empty_adapter(no_put, no_get, no_has);
        std::string empty_cid;
        std::string empty_error;
        CHECK(!empty_adapter.putBlob(payload, empty_cid, empty_error));
        std::vector<std::uint8_t> empty_bytes;
        CHECK(!empty_adapter.getBlob(cid, empty_bytes, empty_error));
        CHECK(!empty_adapter.hasBlob(cid));
        CHECK(!empty_adapter.verifyBlob(cid));
    }

    // ------------------------------------------- CallbackMessagingTransport --

    std::size_t publish_calls = 0;
    std::string published_topic;
    std::vector<std::uint8_t> published_bytes;
    CallbackMessagingTransport::PublishFn publish_fn =
        [&](const std::string& topic_hex, std::span<const std::uint8_t> wire_bytes,
            std::string& error_out) {
            (void)error_out;
            ++publish_calls;
            published_topic = topic_hex;
            published_bytes.assign(wire_bytes.begin(), wire_bytes.end());
            return true;
        };

    std::size_t subscribe_calls = 0;
    std::string subscribed_topic;
    MessagingTransport::MessageCallback subscribed_cb;
    CallbackMessagingTransport::SubscribeFn subscribe_fn =
        [&](const std::string& topic_hex, MessagingTransport::MessageCallback cb) {
            ++subscribe_calls;
            subscribed_topic = topic_hex;
            subscribed_cb = std::move(cb);
        };

    CallbackMessagingTransport transport(publish_fn, subscribe_fn);

    const std::vector<std::uint8_t> frame = bytesOf("KDS1-synthetic-frame");
    const std::vector<std::uint8_t> oversize(kindesk::kMaxDeliveryMessageBytes + 1, 0x41);

    CHECK(!transport.publish(topic, oversize, error));
    CHECK(!error.empty());
    CHECK(!transport.publish("not-a-topic", frame, error));
    CHECK(!transport.publish(std::string(64, 'A'), frame, error));
    CHECK(!transport.publish(std::string(63, 'a'), frame, error));
    CHECK(publish_calls == 0);

    REQUIRE(transport.publish(topic, frame, error));
    CHECK(publish_calls == 1);
    CHECK(published_topic == topic);
    CHECK(published_bytes == frame);

    // Exactly at the budget is still allowed; one byte over is not.
    const std::vector<std::uint8_t> at_budget(kindesk::kMaxDeliveryMessageBytes, 0x42);
    CHECK(transport.publish(topic, at_budget, error));
    CHECK(publish_calls == 2);

    transport.subscribe("not-a-topic", [](std::span<const std::uint8_t>) {});
    CHECK(subscribe_calls == 0);

    std::vector<std::uint8_t> delivered;
    transport.subscribe(topic, [&delivered](std::span<const std::uint8_t> wire) {
        delivered.assign(wire.begin(), wire.end());
    });
    CHECK(subscribe_calls == 1);
    CHECK(subscribed_topic == topic);
    REQUIRE(static_cast<bool>(subscribed_cb));
    subscribed_cb(std::span<const std::uint8_t>(frame.data(), frame.size()));
    CHECK(delivered == frame);

    // --------------------------------------- SharedDirMessagingTransport -----

    const std::string spool = scratch.path() + "/spool";
    REQUIRE(::mkdir(spool.c_str(), 0700) == 0);

    CHECK(SharedDirMessagingTransport::isValidPeerId("peer-a"));
    CHECK(!SharedDirMessagingTransport::isValidPeerId(std::string()));
    CHECK(!SharedDirMessagingTransport::isValidPeerId(std::string(65, 'a')));
    CHECK(!SharedDirMessagingTransport::isValidPeerId("bad/peer"));

    SharedDirMessagingTransport transport_a(spool, "peer-a");
    SharedDirMessagingTransport transport_b(spool, "peer-b");
    CHECK(transport_a.isOnline());
    CHECK(transport_b.isOnline());
    CHECK(transport_a.spoolDir() == spool);
    CHECK(transport_b.peerId() == "peer-b");

    std::vector<std::vector<std::uint8_t>> delivered_a;
    std::vector<std::vector<std::uint8_t>> delivered_b;
    transport_a.subscribe(topic, [&delivered_a](std::span<const std::uint8_t> wire) {
        delivered_a.emplace_back(wire.begin(), wire.end());
    });
    transport_b.subscribe(topic, [&delivered_b](std::span<const std::uint8_t> wire) {
        delivered_b.emplace_back(wire.begin(), wire.end());
    });

    std::string poll_error;
    CHECK(!transport_a.publish("not-a-topic", frame, error));
    CHECK(!transport_a.publish(topic, oversize, error));
    CHECK(delivered_a.empty());
    CHECK(delivered_b.empty());

    // A published frame reaches the OTHER instance and is never echoed back.
    REQUIRE(transport_a.publish(topic, frame, error));
    CHECK(transport_b.pollIncoming(&poll_error) == 1);
    REQUIRE(delivered_b.size() == 1);
    CHECK(delivered_b[0] == frame);
    CHECK(transport_a.pollIncoming(&poll_error) == 0);
    CHECK(delivered_a.empty());
    // A second poll delivers nothing new.
    CHECK(transport_b.pollIncoming(&poll_error) == 0);
    CHECK(delivered_b.size() == 1);

    // An offline instance publishes nothing and polls nothing.
    REQUIRE(transport_b.publish(topic, bytesOf("KDS1-synthetic-frame-b"), error));
    transport_a.setOnline(false);
    CHECK(!transport_a.isOnline());
    std::string offline_error;
    CHECK(!transport_a.publish(topic, frame, offline_error));
    CHECK(offline_error.find("offline") != std::string::npos);
    CHECK(transport_a.pollIncoming(&poll_error) == 0);
    CHECK(delivered_a.empty());

    transport_a.setOnline(true);
    CHECK(transport_a.isOnline());
    CHECK(transport_a.pollIncoming(&poll_error) == 1);
    REQUIRE(delivered_a.size() == 1);
    CHECK(delivered_a[0] == bytesOf("KDS1-synthetic-frame-b"));

    // A symlink dropped into the topic directory is refused.
    const std::string topic_dir = spool + "/" + topic;
    {
        const std::string outside = scratch.path() + "/outside.wire";
        REQUIRE(writePrivateFile(outside, bytesOf("KDS1-symlink-payload")));
        const std::string link =
            topic_dir + "/0000000000000000_000001_peer-x_0123456789abcdef.wire";
        REQUIRE(::symlink(outside.c_str(), link.c_str()) == 0);
        const std::size_t before = delivered_b.size();
        CHECK(transport_b.pollIncoming(&poll_error) == 0);
        CHECK(delivered_b.size() == before);
    }

    // A frame larger than the budget is refused even when it is already on disk.
    {
        const std::string big =
            topic_dir + "/0000000000000001_000001_peer-y_fedcba9876543210.wire";
        REQUIRE(writePrivateFile(big, oversize));
        const std::size_t before = delivered_b.size();
        CHECK(transport_b.pollIncoming(&poll_error) == 0);
        CHECK(delivered_b.size() == before);
    }
}

// ------------------------------------ 3. RLN budget: 100 events + catch-up --

void test_rln_budget_100_events_benchmark() {
    TempDir scratch("/tmp/kd-p4a-rln-XXXXXX");
    REQUIRE(!scratch.path().empty());

    const std::string topic = syntheticTopicIdHex();
    const std::string spool = scratch.path() + "/spool";
    REQUIRE(::mkdir(spool.c_str(), 0700) == 0);

    std::string error;
    SyntheticDevice device_a;
    SyntheticDevice device_b;
    REQUIRE(DeviceIdentity::generate(device_a.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_b.identity, &error));
    REQUIRE(device_a.trusted_peers.add(device_b.identity.publicPeer(), &error));
    REQUIRE(device_b.trusted_peers.add(device_a.identity.publicPeer(), &error));

    EpochKey epoch_key;
    REQUIRE(makeEpochKey(1, epoch_key));
    REQUIRE(device_a.keyring.addEpochKey(cloneEpochKey(epoch_key)));
    REQUIRE(device_b.keyring.addEpochKey(cloneEpochKey(epoch_key)));

    REQUIRE(device_a.store.open(scratch.path() + "/store-a", &error));
    REQUIRE(device_b.store.open(scratch.path() + "/store-b", &error));

    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    SharedDirMessagingTransport transport_a(spool, "rln-peer-a");
    SharedDirMessagingTransport transport_b(spool, "rln-peer-b");

    SyncEngine engine_a(nullptr, device_a.identity, device_a.trusted_peers, device_a.keyring, 1,
                        topic, device_a.store, storage, transport_a);
    SyncEngine engine_b(nullptr, device_b.identity, device_b.trusted_peers, device_b.keyring, 1,
                        topic, device_b.store, storage, transport_b);
    REQUIRE(engine_a.isConfigured());
    REQUIRE(engine_b.isConfigured());

    const std::vector<std::string> canaries = {kCanaryPatient, kCanaryBiomarker, kCanaryNote};
    const std::size_t kEventCount = 100;

    // 100 synthetic clinical events, sealed into A's index only: nothing has
    // been published yet, so only the wire-level KDR1 exchange can move them.
    for (std::size_t i = 0; i < kEventCount; ++i) {
        const std::string event_id = "a-evt-" + paddedIndex(i);
        const std::string hlc = "0001765000000000-" + paddedIndex(i) + "-device-a";
        const std::string json = buildEventJson(event_id, hlc, 2048u, canaries);
        REQUIRE(!json.empty());
        SignedSealedEvent signed_ev;
        std::vector<std::uint8_t> wire;
        bool offloaded = false;
        std::string seal_error;
        REQUIRE(engine_a.sealAndSignEventJson(event_id, hlc, json, signed_ev, wire, &offloaded,
                                              seal_error));
        REQUIRE(!offloaded);
        REQUIRE(wire.size() <= kindesk::kMaxDeliveryMessageBytes);
        std::string put_error;
        REQUIRE(device_a.store.put(signed_ev, &put_error));
    }
    CHECK(device_a.store.size() == kEventCount);
    CHECK(device_b.store.size() == 0);

    // Nothing has been published yet, so the spool holds no frame at all.
    SpoolAudit audit_before;
    (void)auditSpool(spool, topic, &audit_before);
    CHECK(audit_before.frames == 0);
    CHECK(audit_before.bytes == 0);

    // B is offline: it neither publishes nor receives, and its index stays empty.
    transport_b.setOnline(false);
    CHECK(!transport_b.isOnline());
    std::string poll_error;
    CHECK(transport_b.pollIncoming(&poll_error) == 0);
    std::string offline_error;
    CHECK(!transport_b.publish(topic, bytesOf("KDR1-offline-probe"), offline_error));
    CHECK(device_b.store.size() == 0);

    // Reconnect and run the offline -> online KDR1 RBSR catch-up.
    transport_b.setOnline(true);
    REQUIRE(engine_a.initiateCatchup(error));

    std::size_t delivered_total = 0;
    std::size_t rounds = 0;
    while (rounds < 64) {
        const std::size_t from_b = transport_a.pollIncoming(&poll_error);
        const std::size_t from_a = transport_b.pollIncoming(&poll_error);
        delivered_total += from_a + from_b;
        ++rounds;
        if (from_a == 0 && from_b == 0) {
            break;
        }
    }
    CHECK(delivered_total > 0);

    // Convergence: every one of the 100 events is in both indexes.
    for (std::size_t i = 0; i < kEventCount; ++i) {
        CHECK(device_b.store.hasEventId("a-evt-" + paddedIndex(i)));
    }
    CHECK(device_b.store.size() == kEventCount);
    CHECK(device_a.store.size() == kEventCount);

    // Catch-up runs on change and on reconnect only: an idle round costs zero
    // messages and writes zero new frames.
    SpoolAudit audit_idle;
    REQUIRE(auditSpool(spool, topic, &audit_idle));
    CHECK(transport_a.pollIncoming(&poll_error) == 0);
    CHECK(transport_b.pollIncoming(&poll_error) == 0);
    SpoolAudit audit_after_idle;
    REQUIRE(auditSpool(spool, topic, &audit_after_idle));
    CHECK(audit_after_idle.frames == audit_idle.frames);
    CHECK(audit_after_idle.bytes == audit_idle.bytes);

    // Every wire frame stays inside the 150 KiB Delivery budget and carries no
    // plaintext canary.
    SpoolAudit audit;
    REQUIRE(auditSpool(spool, topic, &audit));
    CHECK(audit.frames > 0);
    CHECK(audit.all_within_budget);
    CHECK(audit.max_frame <= kindesk::kMaxDeliveryMessageBytes);
    CHECK(audit.kdr1_frames > 0);
    CHECK(audit.kds1_frames >= kEventCount);
    for (const std::string& canary : canaries) {
        CHECK(!directoryContains(spool, canary));
        CHECK(!directoryContains(scratch.path() + "/storage", canary));
        CHECK(!directoryContains(scratch.path() + "/store-a", canary));
        CHECK(!directoryContains(scratch.path() + "/store-b", canary));
    }

    std::printf("[RLN-BENCH] events=%zu messages=%zu frames=%zu kdr1_frames=%zu "
                "kds1_frames=%zu bytes=%zu max_frame_bytes=%zu\n",
                kEventCount, audit.frames, delivered_total, audit.kdr1_frames,
                audit.kds1_frames, audit.bytes, audit.max_frame);
}

// --------------------- 4. KDP2 pairing, rotation and recovery restore (E2E) --

const char kGateHelperScript[] = R"PY(
import hashlib
import json
import os
import sys
from pathlib import Path

from backend.backup import canonical_db_dump
from backend.db import get_connection, sync_document_fts
from backend.sync_fold import _utcnow, canonical_synced_state, emit_local_upsert

command = sys.argv[1]
data_dir = Path(sys.argv[2])
conn = get_connection(data_dir / "kindesk.db")

try:
    if command == "seed":
        now = _utcnow()
        member_id = "synthetic-member-0001"
        document_id = "synthetic-document-0001"
        conn.execute(
            "INSERT INTO members(id, name, relationship, birth_year, blood_group,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (member_id, "SYNTH_CANARY_PATIENT_MEERA_7741", "self", 1984, "O+", now, now),
        )
        conn.execute(
            "INSERT INTO documents(id, member_id, kind, title, original_filename, mime_type,"
            " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (document_id, member_id, "lab_report", "SYNTH_CANARY_NOTE_PRIVATE_882",
             "synthetic.pdf", "application/pdf", "ready", now, now),
        )
        conn.execute(
            "INSERT INTO conditions(member_id, name, status, course, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?)",
            (member_id, "Synthetic hypothyroidism", "active", "chronic", now, now),
        )
        conn.execute(
            "INSERT INTO biomarkers(member_id, document_id, canonical_key, display_name,"
            " raw_name, value_num, unit, observed_on, verified, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (member_id, document_id, "tsh", "SYNTH_CANARY_BIOMARKER_TSH_991", "TSH", 2.5,
             "mIU/L", "2026-01-05", 1, now, now),
        )
        conn.execute(
            "INSERT INTO medications(member_id, name, dose, frequency, active, verified,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (member_id, "Synthetic levothyroxine", "50 mcg", "once daily", 1, 1, now, now),
        )
        sync_document_fts(conn, document_id)
        conn.commit()
        extra = data_dir / "files" / "synthetic-extra"
        extra.mkdir(parents=True, exist_ok=True)
        (extra / "note.txt").write_bytes(b"synthetic phase4a payload\n" * 64)
        print("seeded")
    elif command == "emit_epoch2":
        now = _utcnow()
        member_id = conn.execute("SELECT id FROM members LIMIT 1").fetchone()[0]
        cursor = conn.execute(
            "INSERT INTO allergies(member_id, substance, reaction, severity, noted_on, verified,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (member_id, "EPOCH2_SECRET_ALLERGY_CANARY", "synthetic reaction", "mild",
             "2026-03-01", 1, now, now),
        )
        emit_local_upsert(conn, "allergies", cursor.lastrowid, commit=False)
        conn.commit()
        print("emitted")
    elif command == "state":
        print(json.dumps(canonical_synced_state(conn), sort_keys=True))
    elif command == "dump":
        # Content only: the canonical DB rows plus each vault file's SHA-256.
        # File modes are reported separately by "modes" — a restore deliberately
        # re-creates every file 0600, so the mode is a property of the restore,
        # not of the vault content.
        files = {}
        root = data_dir / "files"
        for path in sorted(root.rglob("*")):
            if path.is_file():
                rel = path.relative_to(root).as_posix()
                files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
        print(json.dumps({"db": canonical_db_dump(data_dir / "kindesk.db"), "files": files},
                         sort_keys=True))
    elif command == "modes":
        modes = {}
        root = data_dir / "files"
        for path in sorted(root.rglob("*")):
            if path.is_file():
                rel = path.relative_to(root).as_posix()
                modes[rel] = format(os.stat(path).st_mode & 0o777, "04o")
        print(json.dumps(modes, sort_keys=True))
    else:
        raise SystemExit(f"unknown command: {command}")
finally:
    conn.close()
)PY";

void test_household_kdp2_pairing_rotation_and_recovery_restore_e2e() {
    const std::string python = resolveConfigured("KINDESK_PYTHON_BIN", KINDESK_PYTHON_BIN);
    const std::string repo = resolveConfigured("KINDESK_REPO_ROOT", KINDESK_REPO_ROOT);
    if (python.empty() || repo.empty()) {
        reportFailure(__FILE__, __LINE__,
                      "KINDESK_PYTHON_BIN / KINDESK_REPO_ROOT are unset; configure them with "
                      "-DKINDESK_PYTHON_BIN=... -DKINDESK_REPO_ROOT=...");
        return;
    }

    TempDir scratch("/tmp/kd-p4a-e2e-XXXXXX");
    REQUIRE(!scratch.path().empty());
    const std::string vault_a = scratch.path() + "/vault-a";
    const std::string vault_b = scratch.path() + "/vault-b";
    const std::string vault_c = scratch.path() + "/vault-c";
    const std::string storage_dir = scratch.path() + "/storage";
    const std::string spool_dir = scratch.path() + "/spool";
    const std::string scripts_dir = scratch.path() + "/scripts";
    REQUIRE(::mkdir(scripts_dir.c_str(), 0700) == 0);
    REQUIRE(::mkdir(spool_dir.c_str(), 0700) == 0);

    const std::string helper = scripts_dir + "/gate_helper.py";
    REQUIRE(writePrivateFile(helper, bytesOf(kGateHelperScript)));

    std::string error;
    std::string output;
    REQUIRE(runCommand(python, {"-c", "import backend"}, repo, &output, &error));

    std::uint16_t port_a = 0;
    std::uint16_t port_b = 0;
    std::uint16_t port_c = 0;
    REQUIRE(pickFreeLoopbackPort(&port_a));
    REQUIRE(pickFreeLoopbackPort(&port_b));
    REQUIRE(pickFreeLoopbackPort(&port_c));
    REQUIRE(port_a != port_b && port_b != port_c && port_a != port_c);

    kindesk::EngineConfig config_a;
    config_a.python_executable = python;
    config_a.working_dir = repo;
    config_a.data_dir = vault_a;
    config_a.uds_path = vault_a + "/run/control.sock";
    config_a.port = port_a;
    config_a.auth_passphrase = kSyntheticPassphrase;
    config_a.startup_timeout_ms = 60000;
    config_a.shutdown_timeout_ms = 20000;

    kindesk::EngineConfig config_b = config_a;
    config_b.data_dir = vault_b;
    config_b.uds_path = vault_b + "/run/control.sock";
    config_b.port = port_b;

    kindesk::EngineConfig config_c = config_a;
    config_c.data_dir = vault_c;
    config_c.uds_path = vault_c + "/run/control.sock";
    config_c.port = port_c;

    kindesk::EngineSupervisor supervisor_a(config_a);
    kindesk::EngineSupervisor supervisor_b(config_b);
    kindesk::EngineSupervisor supervisor_c(config_c);

    struct SupervisorGuard {
        kindesk::EngineSupervisor& a;
        kindesk::EngineSupervisor& b;
        kindesk::EngineSupervisor& c;
        ~SupervisorGuard() {
            a.stop();
            b.stop();
            c.stop();
        }
    } guard{supervisor_a, supervisor_b, supervisor_c};

    if (!supervisor_a.start(error) || !supervisor_b.start(error) ||
        !supervisor_c.start(error)) {
        reportFailure(__FILE__, __LINE__, "engine failed to start: " + error);
        return;
    }

    REQUIRE(runCommand(python, {helper, "seed", vault_a}, repo, &output, &error));

    // The controllers are declared after the guard, so they are torn down
    // before the engines stop.
    const std::string passphrase = kSyntheticPassphrase;
    const auto make_config = [&](const std::string& name) {
        HouseholdControllerConfig config;
        config.state_dir = scratch.path() + "/state-" + name;
        config.storage_dir = storage_dir;
        config.transport_dir = spool_dir;
        config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
        config.session_idle_timeout_ms = 3'600'000;
        config.max_auth_failures = 5;
        config.lockout_window_ms = 300'000;
        return config;
    };

    HouseholdController controller_a(make_config("a"), &supervisor_a);
    HouseholdController controller_b(make_config("b"), &supervisor_b);
    HouseholdController controller_c(make_config("c"), &supervisor_c);

    // ------------------------------------------------- A creates the household --

    std::string token_a;
    std::string recovery_phrase;
    std::string wrap_cid_epoch1;
    REQUIRE(controller_a.initializeHousehold(passphrase, token_a, recovery_phrase,
                                            wrap_cid_epoch1, error));
    CHECK(controller_a.isInitialized());
    CHECK(controller_a.isUnlocked());
    CHECK(kindesk::isValidCid(wrap_cid_epoch1));

    // ------------------------------------------------------------ pair A -> B --

    std::string token_b;
    REQUIRE(controller_b.prepareJoinerIdentity(passphrase, token_b, error));
    CHECK(controller_b.isInitialized());
    CHECK(controller_b.isUnlocked());

    std::string b_device_id;
    std::string b_ed_hex;
    std::string b_x_hex;
    REQUIRE(controller_b.getDevicePublicIdentity(token_b, b_device_id, b_ed_hex, b_x_hex, error));
    REQUIRE(controller_a.addTrustedPeer(token_a, b_ed_hex, b_x_hex, error));

    std::string invite_b_hex;
    std::string a_ed_hex;
    REQUIRE(controller_a.createPairingInvite(token_a, b_x_hex, invite_b_hex, a_ed_hex, error));
    CHECK(!invite_b_hex.empty());
    REQUIRE(controller_b.acceptPairingInvite(token_b, a_ed_hex, invite_b_hex, error));

    // ------------------------------------------------- genesis + convergence --

    std::string genesis_response;
    REQUIRE(supervisor_a.triggerSyncGenesis(genesis_response, error));

    SyncStats stats_a;
    REQUIRE(controller_a.syncPullAndBroadcast(token_a, stats_a, error));
    CHECK(stats_a.pulled > 0);
    CHECK(stats_a.broadcast > 0);

    std::size_t delivered_b = 0;
    REQUIRE(controller_b.syncPollIncoming(token_b, delivered_b, error));
    CHECK(delivered_b > 0);
    for (int round = 0; round < 8; ++round) {
        std::size_t from_b = 0;
        std::size_t from_a = 0;
        REQUIRE(controller_a.syncPollIncoming(token_a, from_b, error));
        REQUIRE(controller_b.syncPollIncoming(token_b, from_a, error));
        if (from_a == 0 && from_b == 0) {
            break;
        }
    }

    std::string state_a;
    std::string state_b;
    REQUIRE(runCommand(python, {helper, "state", vault_a}, repo, &state_a, &error));
    REQUIRE(runCommand(python, {helper, "state", vault_b}, repo, &state_b, &error));
    CHECK(!state_a.empty());
    CHECK(state_a == state_b);
    if (state_a != state_b) {
        reportFailure(__FILE__, __LINE__, "engines A and B did not converge after pairing");
        return;
    }

    // ------------------------------------- rotate to epoch 2 and revoke B -----

    std::uint32_t new_epoch = 0;
    std::string wrap_cid_epoch2;
    REQUIRE(controller_a.rotateEpoch(token_a, recovery_phrase, b_ed_hex, new_epoch,
                                     wrap_cid_epoch2, error));
    CHECK(new_epoch == 2);
    CHECK(kindesk::isValidCid(wrap_cid_epoch2));

    // ------------------------------------------- pair C after the rotation ---

    std::string token_c;
    REQUIRE(controller_c.prepareJoinerIdentity(passphrase, token_c, error));
    std::string c_device_id;
    std::string c_ed_hex;
    std::string c_x_hex;
    REQUIRE(controller_c.getDevicePublicIdentity(token_c, c_device_id, c_ed_hex, c_x_hex, error));
    REQUIRE(controller_a.addTrustedPeer(token_a, c_ed_hex, c_x_hex, error));

    std::string invite_c_hex;
    std::string a_ed_hex_again;
    REQUIRE(controller_a.createPairingInvite(token_a, c_x_hex, invite_c_hex, a_ed_hex_again,
                                             error));
    REQUIRE(controller_c.acceptPairingInvite(token_c, a_ed_hex_again, invite_c_hex, error));

    // ---------------------------------------- an epoch-2 event on A, and sync --

    REQUIRE(runCommand(python, {helper, "emit_epoch2", vault_a}, repo, &output, &error));
    SyncStats stats_epoch2;
    REQUIRE(controller_a.syncPullAndBroadcast(token_a, stats_epoch2, error));
    CHECK(stats_epoch2.broadcast > 0);

    for (int round = 0; round < 8; ++round) {
        std::size_t from_b = 0;
        std::size_t from_a = 0;
        std::size_t from_c = 0;
        REQUIRE(controller_a.syncPollIncoming(token_a, from_b, error));
        REQUIRE(controller_b.syncPollIncoming(token_b, from_a, error));
        REQUIRE(controller_c.syncPollIncoming(token_c, from_c, error));
        if (from_a == 0 && from_b == 0 && from_c == 0) {
            break;
        }
    }

    SyncEngine* engine_a = controller_a.syncEngineForTesting();
    SyncEngine* engine_b = controller_b.syncEngineForTesting();
    SyncEngine* engine_c = controller_c.syncEngineForTesting();
    REQUIRE(engine_a != nullptr);
    REQUIRE(engine_b != nullptr);
    REQUIRE(engine_c != nullptr);
    CHECK(engine_a->activeEpoch() == 2);
    CHECK(engine_b->activeEpoch() == 1);

    // C catches up on BOTH epochs; B can never open epoch 2.
    {
        const std::vector<RbsrKey> keys_a = engine_a->store().keysInRange(nullptr, nullptr);
        std::size_t epoch1_frames = 0;
        std::size_t epoch2_frames = 0;
        for (const RbsrKey& key : keys_a) {
            const SignedSealedEvent* ev = engine_a->store().findByEventId(key.event_id);
            REQUIRE(ev != nullptr);
            if (ev->epoch == 1) {
                ++epoch1_frames;
            }
            if (ev->epoch == 2) {
                ++epoch2_frames;
                CHECK(!engine_b->store().hasEventId(key.event_id));
            }
            CHECK(engine_c->store().hasEventId(key.event_id));
        }
        CHECK(epoch1_frames > 0);
        CHECK(epoch2_frames > 0);
        CHECK(engine_c->store().size() == engine_a->store().size());
    }

    // The revoked device never learns the epoch-2 row, and C does.
    std::string state_c;
    REQUIRE(runCommand(python, {helper, "state", vault_a}, repo, &state_a, &error));
    REQUIRE(runCommand(python, {helper, "state", vault_b}, repo, &state_b, &error));
    REQUIRE(runCommand(python, {helper, "state", vault_c}, repo, &state_c, &error));
    CHECK(state_a.find(kCanaryEpoch2) != std::string::npos);
    CHECK(state_c.find(kCanaryEpoch2) != std::string::npos);
    CHECK(state_b.find(kCanaryEpoch2) == std::string::npos);

    // ------------------------------------ B cannot forge a new epoch-1 frame --

    {
        const std::string topic = engine_b->topicIdHex();
        REQUIRE(topic.size() == 64);
        const std::string forged_id = "forged-epoch1-evt-0001";
        const std::string forged_hlc = "0001765000000000-000999-device-b";
        const std::vector<std::string> canaries = {kCanaryPatient, kCanaryBiomarker, kCanaryNote};
        const std::string forged_json = buildEventJson(forged_id, forged_hlc, 2048u, canaries);
        REQUIRE(!forged_json.empty());

        SignedSealedEvent forged_signed;
        std::vector<std::uint8_t> forged_wire;
        bool forged_offloaded = false;
        REQUIRE(engine_b->sealAndSignEventJson(forged_id, forged_hlc, forged_json, forged_signed,
                                               forged_wire, &forged_offloaded, error));
        CHECK(forged_signed.epoch == 1);
        CHECK(forged_wire.size() <= kindesk::kMaxDeliveryMessageBytes);

        const std::string forged_path = spool_dir + "/" + topic +
                                        "/0000000000000002_000001_peer-forged_"
                                        "0011223344556677.wire";
        REQUIRE(writePrivateFile(forged_path, forged_wire));

        std::size_t delivered_forged_a = 0;
        std::size_t delivered_forged_c = 0;
        REQUIRE(controller_a.syncPollIncoming(token_a, delivered_forged_a, error));
        REQUIRE(controller_c.syncPollIncoming(token_c, delivered_forged_c, error));
        CHECK(delivered_forged_a >= 1);
        CHECK(delivered_forged_c >= 1);
        CHECK(!engine_a->store().hasEventId(forged_id));
        CHECK(!engine_c->store().hasEventId(forged_id));
        ::unlink(forged_path.c_str());
    }

    // ------------------------------------------- back up epoch 2 on device A --

    BackupResult backup_result;
    std::string backup_wrap_cid;
    REQUIRE(controller_a.createBackup(token_a, backup_result, backup_wrap_cid, error));
    CHECK(kindesk::isValidCid(backup_result.manifest_cid));
    CHECK(backup_result.epoch == 2);
    CHECK(backup_result.files_count > 0);
    CHECK(backup_result.db_chunks > 0);
    CHECK(kindesk::isValidCid(backup_wrap_cid));

    std::map<std::uint32_t, std::string> wrap_cids;
    REQUIRE(controller_a.getRecoveryWrapCids(token_a, wrap_cids, error));
    CHECK(wrap_cids.count(1) == 1);
    CHECK(wrap_cids.count(2) == 1);
    std::vector<std::string> wrap_cid_list;
    for (const auto& entry : wrap_cids) {
        wrap_cid_list.push_back(entry.second);
    }
    CHECK(!wrap_cid_list.empty());

    // ------------------------------------- wipe a target and restore from the --
    // 24-word phrase plus the manifest CID and the recovery wraps only.

    CHECK(supervisor_a.stop());

    std::string dump_before;
    REQUIRE(runCommand(python, {helper, "dump", vault_a}, repo, &dump_before, &error));
    CHECK(!dump_before.empty());
    CHECK(dump_before.find(kCanaryPatient) != std::string::npos);
    CHECK(dump_before.find("synthetic-extra/note.txt") != std::string::npos);

    const std::string restore_target = scratch.path() + "/restore-target";
    {
        std::error_code ec;
        std::filesystem::remove_all(restore_target, ec);
        CHECK(!std::filesystem::exists(restore_target));
    }

    RestoreResult restore_result;
    REQUIRE(controller_a.restoreFromRecoveryPhrase(token_a, backup_result.manifest_cid,
                                                   wrap_cid_list, recovery_phrase, 2,
                                                   restore_target, restore_result, error));
    CHECK(restore_result.epoch == 2);
    CHECK(restore_result.files_restored > 0);
    CHECK(restore_result.db_size > 0);

    std::string dump_after;
    REQUIRE(runCommand(python, {helper, "dump", restore_target}, repo, &dump_after, &error));
    CHECK(dump_after == dump_before);
    if (dump_after != dump_before) {
        // Report where the two canonical dumps diverge, so a restore mismatch
        // names the offending table/row/file instead of "strings differ".
        std::size_t offset = 0;
        const std::size_t limit = std::min(dump_before.size(), dump_after.size());
        while (offset < limit && dump_before[offset] == dump_after[offset]) {
            ++offset;
        }
        const std::size_t start = offset > 120 ? offset - 120 : 0;
        std::printf("dump mismatch at byte %zu (before=%zu bytes, after=%zu bytes)\n", offset,
                    dump_before.size(), dump_after.size());
        std::printf("  before: %s\n", dump_before.substr(start, 320).c_str());
        std::printf("  after : %s\n", dump_after.substr(start, 320).c_str());
        reportFailure(__FILE__, __LINE__,
                      "restored vault is not row-identical to the pre-wipe vault");
    }

    // SHA-256-identical vault files, compared directly in C++ as well.
    std::size_t restored_file_count = 0;
    {
        std::map<std::string, std::string> files_before;
        std::map<std::string, std::string> files_after;
        REQUIRE(fileSha256Map(vault_a + "/files", &files_before));
        REQUIRE(fileSha256Map(restore_target + "/files", &files_after));
        CHECK(!files_before.empty());
        CHECK(files_before == files_after);
        restored_file_count = files_after.size();
    }

    // A restore never widens a permission: every restored vault file is 0600,
    // even though the originals were created with the process umask.
    {
        std::string modes;
        REQUIRE(runCommand(python, {helper, "modes", restore_target}, repo, &modes, &error));
        CHECK(!modes.empty());
        std::size_t private_files = 0;
        for (std::size_t pos = modes.find("\"0600\""); pos != std::string::npos;
             pos = modes.find("\"0600\"", pos + 1)) {
            ++private_files;
        }
        CHECK(private_files == restored_file_count);
        CHECK(modes.find("0664") == std::string::npos);
        CHECK(modes.find("0644") == std::string::npos);
        CHECK(modes.find("0777") == std::string::npos);
    }

    // A restore below the manifest's epoch must be refused.
    {
        RestoreResult refused;
        std::string refused_error;
        CHECK(!controller_a.restoreFromRecoveryPhrase(token_a, backup_result.manifest_cid,
                                                      wrap_cid_list, recovery_phrase, 3,
                                                      scratch.path() + "/restore-refused",
                                                      refused, refused_error));
        CHECK(!refused_error.empty());
    }

    // ------------------------------------------- no plaintext egress at all --

    const std::vector<std::string> canaries = {kCanaryPatient, kCanaryBiomarker, kCanaryNote,
                                               kCanaryEpoch2};
    const std::vector<std::string> scanned_dirs = {
        spool_dir,
        storage_dir,
        scratch.path() + "/state-a",
        scratch.path() + "/state-b",
        scratch.path() + "/state-c",
        scratch.path() + "/state-a/sync_store",
        scratch.path() + "/state-b/sync_store",
        scratch.path() + "/state-c/sync_store",
    };
    for (const std::string& canary : canaries) {
        for (const std::string& directory : scanned_dirs) {
            CHECK(!directoryContains(directory, canary));
        }
    }
    for (const std::string& directory : scanned_dirs) {
        CHECK(!directoryContains(directory, passphrase));
        CHECK(!directoryContains(directory, recovery_phrase));
        CHECK(!directoryContains(directory, token_a));
        CHECK(!directoryContains(directory, token_b));
        CHECK(!directoryContains(directory, token_c));
    }
    for (const char* name : {"a", "b", "c"}) {
        const std::string state_file =
            scratch.path() + "/state-" + name + "/keyring_state.kdl1";
        CHECK(fileModeOf(state_file) == 0600);
        for (const std::string& canary : canaries) {
            CHECK(!fileContains(state_file, canary));
        }
        CHECK(!fileContains(state_file, passphrase));
        CHECK(!fileContains(state_file, recovery_phrase));
    }

    kindesk::wipeString(recovery_phrase);
    kindesk::wipeString(token_a);
    kindesk::wipeString(token_b);
    kindesk::wipeString(token_c);
}

// ------------------------- 5. a bad invite never corrupts a joined device ----

void test_bad_invite_on_joined_device_preserves_state_and_unlock() {
    TempDir scratch("/tmp/kd-p4a-badinvite-XXXXXX");
    REQUIRE(!scratch.path().empty());

    g_now_ms = 1'760'000'000'000ull;
    const std::string passphrase = kSyntheticPassphrase;

    HouseholdControllerConfig config_a;
    config_a.state_dir = scratch.path() + "/state-a";
    config_a.storage_dir = scratch.path() + "/storage-a";
    config_a.transport_dir = scratch.path() + "/transport-a";
    config_a.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
    config_a.session_idle_timeout_ms = 60'000;
    config_a.now_ms_fn = []() { return g_now_ms; };

    HouseholdControllerConfig config_b = config_a;
    config_b.state_dir = scratch.path() + "/state-b";
    config_b.storage_dir = scratch.path() + "/storage-b";
    config_b.transport_dir = scratch.path() + "/transport-b";

    HouseholdController device_a(config_a);
    HouseholdController device_b(config_b);

    std::string token_a;
    std::string phrase_a;
    std::string wrap_a;
    std::string error;
    REQUIRE(device_a.initializeHousehold(passphrase, token_a, phrase_a, wrap_a, error));

    std::string token_b;
    std::string phrase_b;
    std::string wrap_b;
    std::string error_b;
    REQUIRE(device_b.initializeHousehold(passphrase, token_b, phrase_b, wrap_b, error_b));

    std::string a_device_id;
    std::string a_ed_hex;
    std::string a_x_hex;
    REQUIRE(device_a.getDevicePublicIdentity(token_a, a_device_id, a_ed_hex, a_x_hex, error));

    std::string b_device_id;
    std::string b_ed_hex;
    std::string b_x_hex;
    REQUIRE(device_b.getDevicePublicIdentity(token_b, b_device_id, b_ed_hex, b_x_hex, error_b));

    // A stranger that device A currently trusts: the sender gate inside
    // `unsealKeyringInvite()` therefore lets its frame through.
    DeviceIdentity stranger;
    std::string generate_error;
    REQUIRE(DeviceIdentity::generate(stranger, &generate_error));
    const DeviceIdentity::PublicPeer stranger_peer = stranger.publicPeer();
    const std::string stranger_ed_hex = kindesk::toHex(std::span<const std::uint8_t>(
        stranger_peer.ed25519_pub.data(), stranger_peer.ed25519_pub.size()));
    const std::string stranger_x_hex = kindesk::toHex(std::span<const std::uint8_t>(
        stranger_peer.x25519_pub.data(), stranger_peer.x25519_pub.size()));

    REQUIRE(device_a.addTrustedPeer(token_a, b_ed_hex, b_x_hex, error));
    REQUIRE(device_a.addTrustedPeer(token_a, stranger_ed_hex, stranger_x_hex, error));

    // A real KDP2 frame from another household, sealed to device A.
    std::string invite_hex;
    std::string sender_ed_hex;
    REQUIRE(device_b.createPairingInvite(token_b, a_x_hex, invite_hex, sender_ed_hex, error_b));
    CHECK(sender_ed_hex == b_ed_hex);

    // A second, structurally valid frame that contradicts nothing device A
    // holds (it carries an epoch A does not have), so only the topic check can
    // refuse it.
    std::vector<std::uint8_t> a_x_bytes;
    REQUIRE(kindesk::fromHex(a_x_hex, a_x_bytes));
    REQUIRE(a_x_bytes.size() == 32);
    std::array<std::uint8_t, 32> a_recipient{};
    std::memcpy(a_recipient.data(), a_x_bytes.data(), a_recipient.size());

    EpochKey foreign_epoch;
    REQUIRE(makeEpochKey(2, foreign_epoch));
    EpochKeyring foreign_keyring;
    REQUIRE(foreign_keyring.addEpochKey(cloneEpochKey(foreign_epoch)));
    TrustedPeerSet foreign_roster;
    std::string roster_error;
    REQUIRE(foreign_roster.add(stranger_peer, &roster_error));
    std::vector<std::uint8_t> foreign_invite;
    std::string seal_error;
    REQUIRE(kindesk::sealKeyringInvite(stranger, a_recipient, foreign_keyring,
                                       syntheticTopicIdHex(), foreign_roster, foreign_invite,
                                       &seal_error));

    const std::string state_path = config_a.state_dir + "/keyring_state.kdl1";
    std::vector<std::uint8_t> state_before;
    REQUIRE(readFileBytes(state_path, &state_before));

    // Probe 1: a garbage paste.
    {
        std::string bad_error;
        CHECK(!device_a.acceptPairingInvite(token_a, a_ed_hex, "00", bad_error));
        CHECK(!bad_error.empty());
    }
    // Probe 2: a genuine invite from a different household.
    {
        std::string bad_error;
        CHECK(!device_a.acceptPairingInvite(token_a, b_ed_hex, invite_hex, bad_error));
        CHECK(!bad_error.empty());
    }
    // Probe 3: a genuine invite from a different household that carries an
    // epoch device A does not hold.
    {
        std::string bad_error;
        CHECK(!device_a.acceptPairingInvite(
            token_a, stranger_ed_hex,
            kindesk::toHex(std::span<const std::uint8_t>(foreign_invite.data(),
                                                         foreign_invite.size())),
            bad_error));
        CHECK(bad_error.find("different household") != std::string::npos);
    }

    // Not one byte of local state was rewritten, and the session is untouched.
    std::vector<std::uint8_t> state_after;
    REQUIRE(readFileBytes(state_path, &state_after));
    CHECK(state_before == state_after);
    CHECK(device_a.isUnlocked());

    {
        const std::string sync = device_a.syncStatusJson();
        long long epoch = 0;
        long long active = 0;
        CHECK(sync.find("device_id") == std::string::npos);
        CHECK(sync.find(a_device_id) == std::string::npos);
        REQUIRE(jsonIntField(sync, "active_epoch", &epoch));
        CHECK(epoch == 1);
        REQUIRE(jsonIntField(sync, "trusted_peers_active", &active));
        CHECK(active == 3);  // this device + B + the stranger
    }

    // The device is still fully usable: a third peer can be trusted, the
    // session locks, and the passphrase re-opens the very same household.
    const std::string third_ed_hex = kindesk::sha256Hex(bytesOf("synthetic-third-peer-ed25519"));
    const std::string third_x_hex = kindesk::sha256Hex(bytesOf("synthetic-third-peer-x25519"));
    REQUIRE(device_a.addTrustedPeer(token_a, third_ed_hex, third_x_hex, error));
    REQUIRE(device_a.lockSession(token_a, error));
    CHECK(!device_a.isUnlocked());

    std::string token_a2;
    REQUIRE(device_a.unlockSession(passphrase, token_a2, error));
    CHECK(device_a.isUnlocked());
    CHECK(isLowerHex(token_a2, 64));

    std::string reopened_device_id;
    std::string reopened_ed_hex;
    std::string reopened_x_hex;
    REQUIRE(device_a.getDevicePublicIdentity(token_a2, reopened_device_id, reopened_ed_hex,
                                             reopened_x_hex, error));
    CHECK(reopened_device_id == a_device_id);
    CHECK(reopened_ed_hex == a_ed_hex);
    CHECK(reopened_x_hex == a_x_hex);

    {
        const std::string sync = device_a.syncStatusJson();
        long long epoch = 0;
        long long active = 0;
        long long revoked = 0;
        REQUIRE(jsonIntField(sync, "active_epoch", &epoch));
        CHECK(epoch == 1);
        REQUIRE(jsonIntField(sync, "trusted_peers_active", &active));
        CHECK(active == 4);
        REQUIRE(jsonIntField(sync, "trusted_peers_revoked", &revoked));
        CHECK(revoked == 0);
    }

    std::map<std::uint32_t, std::string> wrap_cids;
    REQUIRE(device_a.getRecoveryWrapCids(token_a2, wrap_cids, error));
    CHECK(wrap_cids.size() == 1);
    CHECK(wrap_cids.count(1) == 1);
    if (wrap_cids.count(1) == 1) {
        CHECK(wrap_cids[1] == wrap_a);
    }
    CHECK(device_a.syncEngineForTesting() != nullptr);

    kindesk::wipeString(phrase_a);
    kindesk::wipeString(phrase_b);
    kindesk::wipeString(token_a);
    kindesk::wipeString(token_a2);
    kindesk::wipeString(token_b);
}

// ---------------- 6. idle expiry locks on status and allows a clean re-unlock -

void test_idle_expiry_clears_keys_on_status_and_allows_reunlock() {
    TempDir scratch("/tmp/kd-p4a-idle-XXXXXX");
    REQUIRE(!scratch.path().empty());

    g_now_ms = 1'760'000'000'000ull;
    const std::string passphrase = kSyntheticPassphrase;

    HouseholdControllerConfig config;
    config.state_dir = scratch.path() + "/state";
    config.storage_dir = scratch.path() + "/storage";
    config.transport_dir = scratch.path() + "/transport";
    config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
    config.session_idle_timeout_ms = 60'000;
    config.max_auth_failures = 5;
    config.lockout_window_ms = 120'000;
    config.now_ms_fn = []() { return g_now_ms; };

    HouseholdController controller(config);

    std::string session_token;
    std::string recovery_phrase;
    std::string recovery_wrap_cid;
    std::string error;
    REQUIRE(controller.initializeHousehold(passphrase, session_token, recovery_phrase,
                                           recovery_wrap_cid, error));
    std::string device_id;
    std::string ed25519_pub_hex;
    std::string x25519_pub_hex;
    REQUIRE(controller.getDevicePublicIdentity(session_token, device_id, ed25519_pub_hex,
                                               x25519_pub_hex, error));
    CHECK(controller.isUnlocked());

    // The clock passes the idle window. Nothing but a status call happens next.
    g_now_ms += config.session_idle_timeout_ms + 1;

    CHECK(!controller.isUnlocked());
    CHECK(controller.syncEngineForTesting() == nullptr);

    bool flag = true;
    REQUIRE(jsonBoolField(controller.authStatusJson(), "unlocked", &flag));
    CHECK(!flag);

    const std::string sync_locked = controller.syncStatusJson();
    REQUIRE(jsonBoolField(sync_locked, "unlocked", &flag));
    CHECK(!flag);
    CHECK(sync_locked.find("device_id") == std::string::npos);
    CHECK(sync_locked.find(device_id) == std::string::npos);

    // The token the device used to hold is dead, and so is any other token.
    std::string stale_id;
    std::string stale_ed;
    std::string stale_x;
    std::string stale_error;
    CHECK(!controller.getDevicePublicIdentity(session_token, stale_id, stale_ed, stale_x,
                                              stale_error));
    CHECK(!stale_error.empty());
    CHECK(!controller.getDevicePublicIdentity(std::string(64, '0'), stale_id, stale_ed, stale_x,
                                              stale_error));

    // The same device re-opens with the passphrase — no host restart needed.
    std::string reopened_token;
    REQUIRE(controller.unlockSession(passphrase, reopened_token, error));
    CHECK(controller.isUnlocked());
    CHECK(isLowerHex(reopened_token, 64));
    CHECK(reopened_token != session_token);

    std::string reopened_id;
    std::string reopened_ed;
    std::string reopened_x;
    REQUIRE(controller.getDevicePublicIdentity(reopened_token, reopened_id, reopened_ed,
                                               reopened_x, error));
    CHECK(reopened_id == device_id);
    CHECK(reopened_ed == ed25519_pub_hex);
    CHECK(controller.syncEngineForTesting() != nullptr);

    // ---- the spool never delivers an in-flight temp file or a hidden entry --
    const std::string spool = scratch.path() + "/spool";
    const std::string topic = syntheticTopicIdHex();
    SharedDirMessagingTransport reader(spool, "aaaa1111bbbb2222");
    SharedDirMessagingTransport writer(spool, "cccc3333dddd4444");

    std::size_t delivered = 0;
    reader.subscribe(topic, [&delivered](std::span<const std::uint8_t>) { ++delivered; });

    std::string publish_error;
    REQUIRE(writer.publish(topic, bytesOf("KDS1-synthetic-frame"), publish_error));

    const std::string topic_dir = spool + "/" + topic;
    REQUIRE(writePrivateFile(topic_dir + "/.tmp-7-0123456789abcdef.part",
                             bytesOf("half-written-frame")));
    REQUIRE(writePrivateFile(topic_dir + "/.hidden.wire", bytesOf("planted-frame")));

    std::string poll_error;
    CHECK(reader.pollIncoming(&poll_error) == 1);
    CHECK(delivered == 1);
    CHECK(poll_error.empty());
    CHECK(reader.pollIncoming(&poll_error) == 0);
    CHECK(delivered == 1);

    kindesk::wipeString(recovery_phrase);
    kindesk::wipeString(session_token);
    kindesk::wipeString(reopened_token);
}

struct TestCase {
    const char* name;
    void (*fn)();
};

const TestCase kTests[] = {
    {"test_household_core_auth_lockout_and_encrypted_state",
     &test_household_core_auth_lockout_and_encrypted_state},
    {"test_callback_adapters_fail_closed_on_tamper_and_oversize",
     &test_callback_adapters_fail_closed_on_tamper_and_oversize},
    {"test_rln_budget_100_events_benchmark", &test_rln_budget_100_events_benchmark},
    {"test_household_kdp2_pairing_rotation_and_recovery_restore_e2e",
     &test_household_kdp2_pairing_rotation_and_recovery_restore_e2e},
    {"test_bad_invite_on_joined_device_preserves_state_and_unlock",
     &test_bad_invite_on_joined_device_preserves_state_and_unlock},
    {"test_idle_expiry_clears_keys_on_status_and_allows_reunlock",
     &test_idle_expiry_clears_keys_on_status_and_allows_reunlock},
};

}  // namespace

int main(int argc, char** argv) {
    std::vector<std::string> selected;
    for (int i = 1; i < argc; ++i) {
        selected.emplace_back(argv[i]);
    }
    if (selected.size() == 1 && selected[0] == "--list") {
        for (const TestCase& test : kTests) {
            std::printf("%s\n", test.name);
        }
        return 0;
    }
    for (const std::string& name : selected) {
        const bool known =
            std::any_of(std::begin(kTests), std::end(kTests),
                        [&name](const TestCase& test) { return name == test.name; });
        if (!known) {
            std::printf("unknown test: %s\n", name.c_str());
            return 2;
        }
    }

    int ran = 0;
    for (const TestCase& test : kTests) {
        if (!selected.empty() &&
            std::find(selected.begin(), selected.end(), test.name) == selected.end()) {
            continue;
        }
        ++ran;
        g_current_test = test.name;
        const int before = g_failures;
        test.fn();
        std::printf("%s %s\n", g_failures == before ? "ok  " : "FAIL", test.name);
    }

    if (ran == 0) {
        std::printf("no test selected\n");
        return 2;
    }
    if (g_failures != 0) {
        std::printf("%d check(s) failed\n", g_failures);
        return 1;
    }
    std::printf("all %d check(s) passed in %d test(s)\n", g_checks, ran);
    return 0;
}
