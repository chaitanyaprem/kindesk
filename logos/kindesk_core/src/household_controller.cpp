// Phase-4 stateful household controller for kindesk_core.
//
// The controller is the single object a Logos host holds to drive a household.
// It owns local passphrase auth, the encrypted local device state, pairing,
// epoch rotation, encrypted backup/restore and the encrypted sync engine.
//
// Two rules shape every function below:
//
//  * **Nothing secret ever reaches the disk in the clear.** `household_auth.json`
//    holds a random salt and a 32-byte verifier; `keyring_state.kdl1` is a
//    `EnvelopeKind::LocalKeyringState` KDL1 envelope sealed under a wrap SubKey
//    derived from the passphrase. The `HouseholdRootKey`, the 24-word phrase and
//    the session token exist in RAM only and are wiped on every exit path.
//  * **Every authenticated operation needs a live session token**, compared in
//    constant time and expired after `session_idle_timeout_ms` of inactivity —
//    at which point the controller locks itself and wipes every key it holds.
#include "household_controller.hpp"

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <cstdint>
#include <cstring>
#include <map>
#include <memory>
#include <mutex>
#include <span>
#include <string>
#include <utility>
#include <vector>

#include <fcntl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#include "backup_file.hpp"
#include "crypto.hpp"
#include "device_identity.hpp"
#include "json_min.hpp"
#include "secret_wipe.hpp"

namespace kindesk {
namespace {

constexpr std::uint8_t kStatePayloadVersion = 3;
constexpr std::uint8_t kStatePayloadVersionV2 = 2;
constexpr std::uint8_t kStatePayloadVersionV1 = 1;
constexpr std::size_t kStatePadQuantum = 16u * 1024u;  // 16 KiB
constexpr std::size_t kMaxStateFileBytes = 32u << 20;  // sanity cap on a read
constexpr std::size_t kAuthSaltBytes = 32;
constexpr std::size_t kSessionTokenBytes = 32;
constexpr std::size_t kSessionTokenHexBytes = kSessionTokenBytes * 2;
constexpr std::size_t kDeviceIdHexBytes = 16;

// Structural ceilings for the sealed state payload, so a corrupt (but
// correctly authenticated) or hostile file can never make this device allocate
// without bound.
constexpr std::uint32_t kMaxStateEpochKeys = 4096;
constexpr std::uint32_t kMaxStatePeers = 4096;
constexpr std::uint32_t kMaxStateFrozenDigests = 65536;
constexpr std::uint32_t kMaxStateRecoveryCids = 4096;
constexpr std::uint32_t kMaxStateCidBytes = 256;
constexpr std::uint32_t kMaxStateTopicBytes = 64;
/// A `KDB1` timestamp more than 10 minutes ahead of local wall time is refused,
/// so a peer with a wildly wrong clock cannot pin a bogus pointer.
constexpr std::uint64_t kBackupPointerMaxFutureSkewMs = 600'000;
/// Bounded pairing inbox: a hostile peer cannot make the controller queue
/// without bound while a session is active.
constexpr std::size_t kMaxPairingInboxFrames = 64;

constexpr char kStateAadContext[] = "kindesk:local-state:v1";
constexpr char kAuthFileName[] = "household_auth.json";
constexpr char kStateFileName[] = "keyring_state.kdl1";
constexpr char kSyncStoreDirName[] = "sync_store";
constexpr char kLocalStateKeyIdPrefix[] = "kindesk:v1:key-id:local-state-wrap:";

bool setError(std::string& error_out, const std::string& message) {
    error_out = message;
    return false;
}

std::string errnoText(const std::string& what) {
    return what + ": " + std::strerror(errno);
}

void appendBe32ToString(std::string& out, std::uint32_t value) {
    out.push_back(static_cast<char>((value >> 24) & 0xff));
    out.push_back(static_cast<char>((value >> 16) & 0xff));
    out.push_back(static_cast<char>((value >> 8) & 0xff));
    out.push_back(static_cast<char>(value & 0xff));
}

void appendBe32(std::vector<std::uint8_t>& out, std::uint32_t value) {
    out.push_back(static_cast<std::uint8_t>((value >> 24) & 0xff));
    out.push_back(static_cast<std::uint8_t>((value >> 16) & 0xff));
    out.push_back(static_cast<std::uint8_t>((value >> 8) & 0xff));
    out.push_back(static_cast<std::uint8_t>(value & 0xff));
}

void appendBe64(std::vector<std::uint8_t>& out, std::uint64_t value) {
    for (int shift = 56; shift >= 0; shift -= 8) {
        out.push_back(static_cast<std::uint8_t>((value >> shift) & 0xff));
    }
}

/// Unix milliseconds from the wall clock — the same clock `KDB1` frames and the
/// `KDR1` reconciliation protocol stamp, so a remote pointer's age and future
/// skew are meaningful across devices. The injectable `now_ms_fn` is
/// deliberately not used here: it exists to make idle expiry and lockout exact,
/// not to define a shared wire-clock.
std::uint64_t wallClockMs() {
    return static_cast<std::uint64_t>(
        std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch())
            .count());
}

/// Monotonic milliseconds for pairing rendezvous TTLs. A wall-clock jump must
/// never shorten (or silently extend) a code's 5-minute life.
std::uint64_t steadyNowMs() {
    return static_cast<std::uint64_t>(
        std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::steady_clock::now().time_since_epoch())
            .count());
}

/// A plaintext byte buffer that is cleansed before its storage is released.
/// The local state payload carries device seeds and epoch secrets, so it is
/// never held in a plain `std::vector` that would leave copies behind.
struct WipedBytes {
    std::vector<std::uint8_t> bytes;
    WipedBytes() = default;
    WipedBytes(const WipedBytes&) = delete;
    WipedBytes& operator=(const WipedBytes&) = delete;
    ~WipedBytes() { wipe(); }
    void wipe() {
        if (!bytes.empty()) {
            OPENSSL_cleanse(bytes.data(), bytes.size());
        }
        bytes.clear();
    }
};

/// Strictly bounds-checked reader over a decrypted payload.
class ByteReader {
public:
    explicit ByteReader(std::span<const std::uint8_t> data) : data_(data) {}

    std::size_t remaining() const { return data_.size() - pos_; }
    bool atEnd() const { return pos_ == data_.size(); }

    bool u8(std::uint8_t& out) {
        if (remaining() < 1) {
            return false;
        }
        out = data_[pos_];
        ++pos_;
        return true;
    }

    bool u32(std::uint32_t& out) {
        if (remaining() < 4) {
            return false;
        }
        out = (static_cast<std::uint32_t>(data_[pos_]) << 24) |
              (static_cast<std::uint32_t>(data_[pos_ + 1]) << 16) |
              (static_cast<std::uint32_t>(data_[pos_ + 2]) << 8) |
              static_cast<std::uint32_t>(data_[pos_ + 3]);
        pos_ += 4;
        return true;
    }

    bool u64(std::uint64_t& out) {
        if (remaining() < 8) {
            return false;
        }
        std::uint64_t value = 0;
        for (std::size_t i = 0; i < 8; ++i) {
            value = (value << 8) | static_cast<std::uint64_t>(data_[pos_ + i]);
        }
        pos_ += 8;
        out = value;
        return true;
    }

    bool bytes(std::size_t count, std::span<const std::uint8_t>& out) {
        if (remaining() < count) {
            return false;
        }
        out = data_.subspan(pos_, count);
        pos_ += count;
        return true;
    }

private:
    std::span<const std::uint8_t> data_;
    std::size_t pos_ = 0;
};

/// Constant-time equality over two byte ranges. A length mismatch returns
/// false without touching either buffer, so nothing about the expected value
/// leaks through timing.
bool constantTimeEquals(std::span<const std::uint8_t> lhs, std::span<const std::uint8_t> rhs) {
    if (lhs.size() != rhs.size() || lhs.empty()) {
        return false;
    }
    return CRYPTO_memcmp(lhs.data(), rhs.data(), lhs.size()) == 0;
}

bool constantTimeEquals(const std::string& lhs, const std::string& rhs) {
    return constantTimeEquals(
        std::span<const std::uint8_t>(reinterpret_cast<const std::uint8_t*>(lhs.data()),
                                      lhs.size()),
        std::span<const std::uint8_t>(reinterpret_cast<const std::uint8_t*>(rhs.data()),
                                      rhs.size()));
}

bool isAllZero(std::span<const std::uint8_t> bytes) {
    std::uint8_t accumulator = 0;
    for (const std::uint8_t byte : bytes) {
        accumulator = static_cast<std::uint8_t>(accumulator | byte);
    }
    return accumulator == 0;
}

std::span<const std::uint8_t> asBytes(const std::string& text) {
    return std::span<const std::uint8_t>(reinterpret_cast<const std::uint8_t*>(text.data()),
                                         text.size());
}

/// The device id of a peer: the first 16 lowercase hex characters of
/// `SHA-256(ed25519_pub)`, exactly as `DeviceIdentity::publicPeer()` computes it
/// for this device's own identity.
std::string deviceIdForEd25519PublicKey(const std::array<std::uint8_t, 32>& ed25519_pub) {
    const std::array<std::uint8_t, 32> digest =
        sha256(std::span<const std::uint8_t>(ed25519_pub.data(), ed25519_pub.size()));
    return toHex(std::span<const std::uint8_t>(digest.data(), 8));
}

/// Ancestor components that are symlinks by platform design (macOS points
/// `/tmp` at `/private/tmp` and `/var` at `/private/var`). Every other symlinked
/// ancestor is refused, so a hostile parent directory cannot capture the state,
/// storage or spool directory.
bool isPlatformSymlinkRoot(const std::string& prefix) {
    return prefix == "/tmp" || prefix == "/var" || prefix == "/private/tmp" ||
           prefix == "/private/var" || prefix == "/var/tmp" || prefix == "/private/var/tmp";
}

/// Creates every missing component of `path` as a 0700 directory and forces the
/// final component to 0700. An existing non-directory (or symlink) is refused,
/// and so is a symlinked ancestor that is not a platform temp root.
bool ensurePrivateDirPath(const std::string& path, std::string& error_out) {
    if (path.empty()) {
        return setError(error_out, "directory path is empty");
    }

    std::size_t index = 0;
    while (index <= path.size()) {
        const std::size_t slash = path.find('/', index);
        const bool is_last = slash == std::string::npos;
        const std::size_t end = is_last ? path.size() : slash;
        const std::string partial = path.substr(0, end);
        index = is_last ? path.size() + 1 : slash + 1;
        if (partial.empty()) {
            continue;  // leading '/'
        }
        if (is_last) {
            break;  // the leaf is hardened below
        }

        struct stat st {};
        if (::lstat(partial.c_str(), &st) == 0) {
            if (S_ISLNK(st.st_mode)) {
                // A symlinked ancestor is only tolerated for the platform temp
                // roots; anywhere else it could redirect our private files into
                // a directory someone else controls.
                if (!isPlatformSymlinkRoot(partial)) {
                    return setError(error_out, "refusing to follow a symlink: " + partial);
                }
                struct stat resolved {};
                if (::stat(partial.c_str(), &resolved) != 0 || !S_ISDIR(resolved.st_mode)) {
                    return setError(error_out, "refusing to use a non-directory path: " +
                                                   partial);
                }
                continue;
            }
            if (!S_ISDIR(st.st_mode)) {
                return setError(error_out, "refusing to use a non-directory path: " + partial);
            }
            continue;
        }
        if (errno != ENOENT) {
            return setError(error_out, errnoText("lstat " + partial));
        }
        if (::mkdir(partial.c_str(), 0700) != 0 && errno != EEXIST) {
            return setError(error_out, errnoText("mkdir(0700) " + partial));
        }
    }

    struct stat st {};
    if (::lstat(path.c_str(), &st) != 0) {
        if (errno != ENOENT) {
            return setError(error_out, errnoText("lstat " + path));
        }
        if (::mkdir(path.c_str(), 0700) != 0 && errno != EEXIST) {
            return setError(error_out, errnoText("mkdir(0700) " + path));
        }
        if (::lstat(path.c_str(), &st) != 0) {
            return setError(error_out, errnoText("lstat " + path));
        }
    }
    if (S_ISLNK(st.st_mode) || !S_ISDIR(st.st_mode)) {
        return setError(error_out, "refusing to use a non-directory path: " + path);
    }
    if (::chmod(path.c_str(), 0700) != 0) {
        return setError(error_out, errnoText("chmod(0700) " + path));
    }
    return true;
}

bool writeAll(int fd, const std::uint8_t* data, std::size_t size) {
    std::size_t written = 0;
    while (written < size) {
        const ssize_t chunk = ::write(fd, data + written, size - written);
        if (chunk < 0) {
            if (errno == EINTR) {
                continue;
            }
            return false;
        }
        written += static_cast<std::size_t>(chunk);
    }
    return true;
}

/// Writes `data` to `path` as a 0600 regular file, atomically: a private temp
/// file is written, fsynced and renamed over the target.
bool writePrivateFileAtomic(const std::string& path, std::span<const std::uint8_t> data,
                            std::string& error_out) {
    std::array<std::uint8_t, 8> suffix{};
    std::string error;
    if (!randomBytes(suffix.data(), suffix.size(), &error)) {
        return setError(error_out, "failed to generate a temporary file name: " + error);
    }
    const std::string temp_path = path + ".tmp-" + toHex(suffix);

    const int fd = ::open(temp_path.c_str(),
                          O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) {
        return setError(error_out, errnoText("open " + temp_path));
    }
    bool ok = writeAll(fd, data.data(), data.size());
    ok = (::fchmod(fd, 0600) == 0) && ok;
    ok = (::fsync(fd) == 0) && ok;
    ok = (::close(fd) == 0) && ok;
    if (!ok) {
        const std::string reason = errnoText("write " + temp_path);
        ::unlink(temp_path.c_str());
        return setError(error_out, reason);
    }
    if (::rename(temp_path.c_str(), path.c_str()) != 0) {
        const std::string reason = errnoText("rename " + temp_path);
        ::unlink(temp_path.c_str());
        return setError(error_out, reason);
    }
    return true;
}

/// Reads a regular file, refusing symlinks, non-regular files and anything
/// above `max_bytes`.
bool readFileBytes(const std::string& path, std::size_t max_bytes,
                   std::vector<std::uint8_t>& bytes_out, std::string& error_out) {
    bytes_out.clear();
    const int fd = ::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return setError(error_out, errnoText("open " + path));
    }
    struct stat st {};
    if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode)) {
        ::close(fd);
        return setError(error_out, "refusing to read a non-regular file: " + path);
    }
    if (st.st_size < 0 || static_cast<std::uint64_t>(st.st_size) > max_bytes) {
        ::close(fd);
        return setError(error_out, "file exceeds the accepted size: " + path);
    }
    bytes_out.resize(static_cast<std::size_t>(st.st_size));
    std::size_t read_total = 0;
    while (read_total < bytes_out.size()) {
        const ssize_t chunk =
            ::read(fd, bytes_out.data() + read_total, bytes_out.size() - read_total);
        if (chunk < 0) {
            if (errno == EINTR) {
                continue;
            }
            ::close(fd);
            bytes_out.clear();
            return setError(error_out, errnoText("read " + path));
        }
        if (chunk == 0) {
            break;
        }
        read_total += static_cast<std::size_t>(chunk);
    }
    ::close(fd);
    bytes_out.resize(read_total);
    return true;
}

bool fileExists(const std::string& path) {
    struct stat st {};
    return ::lstat(path.c_str(), &st) == 0 && S_ISREG(st.st_mode);
}

bool cloneKeyringSnapshot(const EpochKeyring& source, EpochKeyring& out) {
    for (const std::uint32_t epoch : source.epochs()) {
        const EpochKey* held = source.find(epoch);
        if (held == nullptr) {
            continue;
        }
        EpochKey copy;
        copy.epoch = held->epoch;
        copy.secret = held->secret.clone();
        if (!out.addEpochKey(std::move(copy))) {
            return false;
        }
    }
    return true;
}

std::string boolJson(bool value) { return value ? "true" : "false"; }

}  // namespace

// ------------------------------------------------------------------ ctor ----

HouseholdController::HouseholdController(HouseholdControllerConfig config,
                                         const EngineSupervisor* supervisor,
                                         StorageAdapter* external_storage,
                                         MessagingTransport* external_transport,
                                         StorageAdapter* external_sync_storage)
    : config_(std::move(config)), supervisor_(supervisor),
      pairing_alive_(std::make_shared<bool>(true)) {
    std::lock_guard<std::mutex> guard(mu_);

    std::string ignored;
    if (!config_.state_dir.empty()) {
        ensurePrivateDirPath(config_.state_dir, ignored);
    }
    if (!config_.storage_dir.empty()) {
        ensurePrivateDirPath(config_.storage_dir, ignored);
    }

    if (external_storage != nullptr) {
        storage_ = external_storage;
    } else if (!config_.storage_dir.empty()) {
        local_storage_ = std::make_unique<LocalDirStorageAdapter>(config_.storage_dir);
        storage_ = local_storage_.get();
    }
    sync_storage_ = external_sync_storage != nullptr ? external_sync_storage : storage_;

    if (external_transport != nullptr) {
        transport_ = external_transport;
        has_external_transport_ = true;
    } else if (!config_.transport_dir.empty()) {
        ensurePrivateDirPath(config_.transport_dir, ignored);
        // The built-in spool is created in `openStoreAndEngineLocked()`: its
        // peer id is derived from this device's Ed25519 public key, which only
        // exists once local state has been opened. Deriving it from the state
        // directory path instead would give two machines with identical home
        // paths the same peer id — and each would then discard the other's
        // frames as its own.
    }
}

HouseholdController::~HouseholdController() {
    // Drop the only strong reference the pairing transport callback can observe,
    // so a frame still in flight is ignored instead of using a dangling `this`.
    pairing_alive_.reset();
    forceLock();
    for (std::vector<std::uint8_t>& wire : held_pending_apply_) {
        if (!wire.empty()) {
            wipeBytes(wire.data(), wire.size());
        }
    }
}

// ------------------------------------------------------ private helpers -----

std::uint64_t HouseholdController::nowMsLocked() const {
    if (config_.now_ms_fn) {
        return config_.now_ms_fn();
    }
    // Idle expiry and the lockout window must not be defeatable by stepping the
    // wall clock, so the default is monotonic.
    const auto now = std::chrono::steady_clock::now().time_since_epoch();
    return static_cast<std::uint64_t>(
        std::chrono::duration_cast<std::chrono::milliseconds>(now).count());
}

std::string HouseholdController::authFilePathLocked() const {
    return config_.state_dir + "/" + kAuthFileName;
}

std::string HouseholdController::stateFilePathLocked() const {
    return config_.state_dir + "/" + kStateFileName;
}

std::string HouseholdController::syncStoreDirLocked() const {
    return config_.state_dir + "/" + kSyncStoreDirName;
}

bool HouseholdController::readAuthFileLocked(AuthFile& auth_out, std::string& error_out) const {
    std::vector<std::uint8_t> raw;
    if (!readFileBytes(authFilePathLocked(), 64u * 1024u, raw, error_out)) {
        return false;
    }
    const std::string text(reinterpret_cast<const char*>(raw.data()), raw.size());
    JsonValue root;
    std::string parse_error;
    JsonParser parser(text);
    if (!parser.parse(root, parse_error)) {
        return setError(error_out, "household_auth.json is malformed: " + parse_error);
    }

    std::size_t version = 0;
    if (!jsonSize(root, "version", &version) || version != 1) {
        return setError(error_out, "household_auth.json has an unsupported version");
    }
    std::string salt_hex;
    std::string verifier_hex;
    if (!jsonString(root, "salt_hex", &salt_hex) ||
        !jsonString(root, "verifier_hex", &verifier_hex)) {
        return setError(error_out, "household_auth.json is missing a field");
    }
    std::size_t iterations = 0;
    if (!jsonSize(root, "iterations", &iterations) || iterations == 0 ||
        iterations > kMaxPassphraseKdfIterations) {
        return setError(error_out, "household_auth.json has an unusable iteration count");
    }

    std::vector<std::uint8_t> salt;
    std::vector<std::uint8_t> verifier;
    if (!fromHex(salt_hex, salt) || salt.size() < 16) {
        return setError(error_out, "household_auth.json carries a malformed salt");
    }
    if (!fromHex(verifier_hex, verifier) || verifier.size() != 32) {
        return setError(error_out, "household_auth.json carries a malformed verifier");
    }

    auth_out.version = static_cast<std::uint32_t>(version);
    auth_out.salt = std::move(salt);
    std::memcpy(auth_out.verifier.data(), verifier.data(), auth_out.verifier.size());
    auth_out.iterations = static_cast<std::uint32_t>(iterations);
    return true;
}

bool HouseholdController::writeAuthFileLocked(const AuthFile& auth, std::string& error_out) const {
    if (auth.salt.size() < 16) {
        return setError(error_out, "refusing to write an auth file with a short salt");
    }
    std::string document = "{\"version\":1,\"salt_hex\":\"";
    document += toHex(std::span<const std::uint8_t>(auth.salt.data(), auth.salt.size()));
    document += "\",\"verifier_hex\":\"";
    document += toHex(std::span<const std::uint8_t>(auth.verifier.data(), auth.verifier.size()));
    document += "\",\"iterations\":";
    document += std::to_string(auth.iterations);
    document += "}";

    return writePrivateFileAtomic(authFilePathLocked(), asBytes(document), error_out);
}

bool HouseholdController::deriveAndVerifyLocked(const AuthFile& auth, const std::string& passphrase,
                                                SubKey& wrap_key_out,
                                                std::string& error_out) const {
    SubKey derived;
    std::array<std::uint8_t, 32> verifier{};
    std::string error;
    if (!deriveLocalAuthAndWrapKeys(passphrase,
                                    std::span<const std::uint8_t>(auth.salt.data(),
                                                                  auth.salt.size()),
                                    auth.iterations, derived, verifier, &error)) {
        return setError(error_out, "failed to derive the local wrap key: " + error);
    }

    const bool matches = CRYPTO_memcmp(verifier.data(), auth.verifier.data(),
                                       auth.verifier.size()) == 0;
    OPENSSL_cleanse(verifier.data(), verifier.size());
    if (!matches) {
        derived.key.wipe();
        return setError(error_out, "passphrase is incorrect");
    }

    wrap_key_out.key = derived.key.clone();
    wrap_key_out.key_id = derived.key_id;
    wrap_key_out.epoch = derived.epoch;
    derived.key.wipe();
    return true;
}

bool HouseholdController::sealStateLocked(std::string& error_out) const {
    if (isAllZero(wrap_key_.view())) {
        return setError(error_out, "no local wrap key is loaded");
    }

    // Fail closed on an inconsistent household: a joined device without a topic
    // id, an active epoch or the key for that epoch would seal state that the
    // next unlock could never use — and a not-yet-joined device carrying any of
    // them would silently look joined. Neither is ever written.
    if (joined_) {
        if (topic_id_hex_.size() != kMaxStateTopicBytes || active_epoch_ == 0 ||
            keyring_.find(active_epoch_) == nullptr) {
            return setError(error_out,
                            "refusing to seal inconsistent joined household state");
        }
    } else if (!topic_id_hex_.empty() || active_epoch_ != 0 || keyring_.size() != 0) {
        return setError(error_out,
                        "refusing to seal household state for a device that has not joined");
    }

    // Rebuild the exact SubKey the passphrase KDF produced: epoch 1 and a key
    // id over the domain prefix, so `unsealEnvelope` accepts it.
    std::string key_id_input(kLocalStateKeyIdPrefix);
    appendBe32ToString(key_id_input, 1);
    key_id_input.append(reinterpret_cast<const char*>(wrap_key_.view().data()),
                        SecretKey32::kSize);
    const std::array<std::uint8_t, 32> key_id_digest = sha256(asBytes(key_id_input));
    OPENSSL_cleanse(key_id_input.data(), key_id_input.size());

    SubKey wrap;
    wrap.key = wrap_key_.clone();
    std::memcpy(wrap.key_id.data(), key_id_digest.data(), wrap.key_id.size());
    wrap.epoch = 1;

    WipedBytes payload;
    std::vector<std::uint8_t>& bytes = payload.bytes;

    // Size the buffer exactly before the first byte is written: growing a
    // vector reallocates, and a freed intermediate buffer would keep the device
    // seeds and every epoch secret in the heap unwiped.
    std::size_t expected_size = 2 + 2 * SecretKey32::kSize;
    if (topic_id_hex_.size() == kMaxStateTopicBytes) {
        expected_size += kMaxStateTopicBytes;
    }
    if (joined_) {
        expected_size += authority_pub_.size();
    }
    expected_size += 4 + 4 + keyring_.size() * (4 + SecretKey32::kSize);
    const std::vector<DeviceIdentity::PublicPeer> roster = trusted_peers_.list();
    expected_size += 4;
    for (const DeviceIdentity::PublicPeer& peer : roster) {
        expected_size += peer.ed25519_pub.size() + peer.x25519_pub.size() +
                         kDeviceIdHexBytes + 4 + 4 +
                         peer.frozen_frame_digests.size() * 32;
    }
    expected_size += 4;
    for (const auto& entry : recovery_wrap_cids_) {
        expected_size += 4 + 4 + entry.second.size();
    }
    expected_size += 4 + latest_backup_.manifest_cid.size();
    expected_size += 4 + latest_backup_.recovery_wrap_cid.size();
    expected_size += 4 + 8;
    expected_size += 4 + latest_backup_.from_device_id.size();
    bytes.reserve(expected_size);

    bytes.push_back(kStatePayloadVersion);
    bytes.push_back(joined_ ? 1u : 0u);

    SecretKey32 ed25519_seed;
    SecretKey32 x25519_seed;
    if (!identity_.exportPrivateSeeds(ed25519_seed, x25519_seed)) {
        return setError(error_out, "device identity has no private seeds to persist");
    }
    bytes.insert(bytes.end(), ed25519_seed.view().begin(), ed25519_seed.view().end());
    bytes.insert(bytes.end(), x25519_seed.view().begin(), x25519_seed.view().end());
    ed25519_seed.wipe();
    x25519_seed.wipe();

    if (topic_id_hex_.size() != kMaxStateTopicBytes) {
        if (!topic_id_hex_.empty()) {
            return setError(error_out, "local topic id has an unusable length");
        }
    } else {
        bytes.insert(bytes.end(), topic_id_hex_.begin(), topic_id_hex_.end());
    }
    if (joined_) {
        bytes.insert(bytes.end(), authority_pub_.begin(), authority_pub_.end());
    }

    appendBe32(bytes, active_epoch_);

    const std::vector<std::uint32_t> epochs = keyring_.epochs();
    appendBe32(bytes, static_cast<std::uint32_t>(epochs.size()));
    for (const std::uint32_t epoch : epochs) {
        const EpochKey* key = keyring_.find(epoch);
        if (key == nullptr) {
            return setError(error_out, "keyring changed while sealing local state");
        }
        appendBe32(bytes, key->epoch);
        bytes.insert(bytes.end(), key->secret.view().begin(), key->secret.view().end());
    }

    const std::vector<DeviceIdentity::PublicPeer> peers = roster;
    appendBe32(bytes, static_cast<std::uint32_t>(peers.size()));
    for (const DeviceIdentity::PublicPeer& peer : peers) {
        bytes.insert(bytes.end(), peer.ed25519_pub.begin(), peer.ed25519_pub.end());
        bytes.insert(bytes.end(), peer.x25519_pub.begin(), peer.x25519_pub.end());
        if (peer.device_id_hex.size() != kDeviceIdHexBytes) {
            return setError(error_out, "a trusted peer has an unusable device id");
        }
        bytes.insert(bytes.end(), peer.device_id_hex.begin(), peer.device_id_hex.end());
        appendBe32(bytes, peer.revoked_at_epoch);
        appendBe32(bytes, static_cast<std::uint32_t>(peer.frozen_frame_digests.size()));
        for (const std::array<std::uint8_t, 32>& digest : peer.frozen_frame_digests) {
            bytes.insert(bytes.end(), digest.begin(), digest.end());
        }
    }

    appendBe32(bytes, static_cast<std::uint32_t>(recovery_wrap_cids_.size()));
    for (const auto& entry : recovery_wrap_cids_) {
        if (entry.second.empty() || entry.second.size() > kMaxStateCidBytes) {
            return setError(error_out, "a recovery wrap CID has an unusable length");
        }
        appendBe32(bytes, entry.first);
        appendBe32(bytes, static_cast<std::uint32_t>(entry.second.size()));
        bytes.insert(bytes.end(), entry.second.begin(), entry.second.end());
    }

    if (latest_backup_.manifest_cid.size() > kMaxStateCidBytes) {
        return setError(error_out, "the latest backup manifest CID is too long");
    }
    if (latest_backup_.recovery_wrap_cid.size() > kMaxStateCidBytes) {
        return setError(error_out, "the latest backup recovery wrap CID is too long");
    }
    if (latest_backup_.from_device_id.size() > kDeviceIdHexBytes) {
        return setError(error_out, "the latest backup source device id is too long");
    }
    appendBe32(bytes, static_cast<std::uint32_t>(latest_backup_.manifest_cid.size()));
    bytes.insert(bytes.end(), latest_backup_.manifest_cid.begin(),
                 latest_backup_.manifest_cid.end());
    appendBe32(bytes, static_cast<std::uint32_t>(latest_backup_.recovery_wrap_cid.size()));
    bytes.insert(bytes.end(), latest_backup_.recovery_wrap_cid.begin(),
                 latest_backup_.recovery_wrap_cid.end());
    appendBe32(bytes, latest_backup_.epoch);
    appendBe64(bytes, latest_backup_.timestamp_ms);
    appendBe32(bytes, static_cast<std::uint32_t>(latest_backup_.from_device_id.size()));
    bytes.insert(bytes.end(), latest_backup_.from_device_id.begin(),
                 latest_backup_.from_device_id.end());

    if (bytes.size() != expected_size) {
        return setError(error_out, "local state payload size disagrees with its layout");
    }

    const std::size_t padded =
        std::max<std::size_t>(kStatePadQuantum,
                              ((bytes.size() + kStatePadQuantum - 1) / kStatePadQuantum) *
                                  kStatePadQuantum);

    std::vector<std::uint8_t> sealed;
    std::string error;
    const bool sealed_ok =
        sealEnvelope(wrap, EnvelopeKind::LocalKeyringState,
                     std::span<const std::uint8_t>(bytes.data(), bytes.size()), padded,
                     kStateAadContext, sealed, &error);
    wrap.key.wipe();
    payload.wipe();
    if (!sealed_ok) {
        return setError(error_out, "failed to seal the local state: " + error);
    }

    return writePrivateFileAtomic(
        stateFilePathLocked(), std::span<const std::uint8_t>(sealed.data(), sealed.size()),
        error_out);
}

bool HouseholdController::openStateLocked(const SubKey& wrap_key, std::string& error_out) {
    std::vector<std::uint8_t> sealed;
    if (!readFileBytes(stateFilePathLocked(), kMaxStateFileBytes, sealed, error_out)) {
        return false;
    }

    SecretBytes plaintext;
    std::string error;
    if (!unsealEnvelope(wrap_key, EnvelopeKind::LocalKeyringState,
                        std::span<const std::uint8_t>(sealed.data(), sealed.size()),
                        kStateAadContext, plaintext, &error)) {
        return setError(error_out, "failed to open the local state: " + error);
    }

    ByteReader reader(plaintext.view());
    std::uint8_t version = 0;
    std::uint8_t joined = 0;
    if (!reader.u8(version) ||
        (version != kStatePayloadVersion && version != kStatePayloadVersionV2 &&
         version != kStatePayloadVersionV1)) {
        return setError(error_out, "local state has an unsupported version");
    }
    if (!reader.u8(joined) || joined > 1) {
        return setError(error_out, "local state carries a malformed joined flag");
    }

    std::span<const std::uint8_t> ed25519_seed_bytes;
    std::span<const std::uint8_t> x25519_seed_bytes;
    if (!reader.bytes(SecretKey32::kSize, ed25519_seed_bytes) ||
        !reader.bytes(SecretKey32::kSize, x25519_seed_bytes)) {
        return setError(error_out, "local state is truncated at the device seeds");
    }

    std::string topic;
    std::array<std::uint8_t, 32> parsed_authority{};
    if (joined == 1) {
        std::span<const std::uint8_t> topic_bytes;
        if (!reader.bytes(kMaxStateTopicBytes, topic_bytes)) {
            return setError(error_out, "local state is truncated at the topic id");
        }
        topic.assign(reinterpret_cast<const char*>(topic_bytes.data()), topic_bytes.size());
        if (version == kStatePayloadVersion || version == kStatePayloadVersionV2) {
            std::span<const std::uint8_t> authority_bytes;
            if (!reader.bytes(parsed_authority.size(), authority_bytes)) {
                return setError(error_out, "local state is truncated at the authority key");
            }
            std::memcpy(parsed_authority.data(), authority_bytes.data(),
                        parsed_authority.size());
        }
    }

    std::uint32_t active_epoch = 0;
    if (!reader.u32(active_epoch)) {
        return setError(error_out, "local state is truncated at the active epoch");
    }

    std::uint32_t epoch_count = 0;
    if (!reader.u32(epoch_count) || epoch_count > kMaxStateEpochKeys) {
        return setError(error_out, "local state declares an unusable epoch key count");
    }
    std::vector<EpochKey> parsed_keys;
    parsed_keys.reserve(epoch_count);
    for (std::uint32_t i = 0; i < epoch_count; ++i) {
        EpochKey key;
        std::span<const std::uint8_t> secret;
        if (!reader.u32(key.epoch) || key.epoch == 0 ||
            !reader.bytes(SecretKey32::kSize, secret) || !key.secret.assign(secret)) {
            return setError(error_out, "local state carries a malformed epoch key");
        }
        parsed_keys.push_back(std::move(key));
    }

    std::uint32_t peer_count = 0;
    if (!reader.u32(peer_count) || peer_count > kMaxStatePeers) {
        return setError(error_out, "local state declares an unusable peer count");
    }
    std::vector<DeviceIdentity::PublicPeer> parsed_peers;
    parsed_peers.reserve(peer_count);
    for (std::uint32_t i = 0; i < peer_count; ++i) {
        DeviceIdentity::PublicPeer peer;
        std::span<const std::uint8_t> ed25519_pub;
        std::span<const std::uint8_t> x25519_pub;
        std::span<const std::uint8_t> device_id;
        std::uint32_t digest_count = 0;
        if (!reader.bytes(32, ed25519_pub) || !reader.bytes(32, x25519_pub) ||
            !reader.bytes(kDeviceIdHexBytes, device_id) ||
            !reader.u32(peer.revoked_at_epoch) || !reader.u32(digest_count) ||
            digest_count > kMaxStateFrozenDigests) {
            return setError(error_out, "local state carries a malformed trusted peer");
        }
        std::memcpy(peer.ed25519_pub.data(), ed25519_pub.data(), peer.ed25519_pub.size());
        std::memcpy(peer.x25519_pub.data(), x25519_pub.data(), peer.x25519_pub.size());
        peer.device_id_hex.assign(reinterpret_cast<const char*>(device_id.data()),
                                  device_id.size());
        peer.frozen_frame_digests.reserve(digest_count);
        for (std::uint32_t d = 0; d < digest_count; ++d) {
            std::span<const std::uint8_t> digest;
            if (!reader.bytes(32, digest)) {
                return setError(error_out, "local state is truncated in a frozen digest list");
            }
            std::array<std::uint8_t, 32> entry{};
            std::memcpy(entry.data(), digest.data(), entry.size());
            peer.frozen_frame_digests.push_back(entry);
        }
        parsed_peers.push_back(std::move(peer));
    }

    std::uint32_t cid_count = 0;
    if (!reader.u32(cid_count) || cid_count > kMaxStateRecoveryCids) {
        return setError(error_out, "local state declares an unusable recovery CID count");
    }
    std::map<std::uint32_t, std::string> parsed_cids;
    for (std::uint32_t i = 0; i < cid_count; ++i) {
        std::uint32_t epoch = 0;
        std::uint32_t length = 0;
        std::span<const std::uint8_t> cid_bytes;
        if (!reader.u32(epoch) || !reader.u32(length) || length > kMaxStateCidBytes ||
            !reader.bytes(length, cid_bytes)) {
            return setError(error_out, "local state carries a malformed recovery wrap CID");
        }
        parsed_cids[epoch] =
            std::string(reinterpret_cast<const char*>(cid_bytes.data()), cid_bytes.size());
    }

    std::uint32_t manifest_length = 0;
    std::span<const std::uint8_t> manifest_bytes;
    if (!reader.u32(manifest_length) || manifest_length > kMaxStateCidBytes ||
        !reader.bytes(manifest_length, manifest_bytes)) {
        return setError(error_out, "local state carries a malformed backup manifest CID");
    }
    std::string manifest_cid(reinterpret_cast<const char*>(manifest_bytes.data()),
                             manifest_bytes.size());

    // Version 3 adds the recovery-wrap CID, epoch, timestamp and author of the
    // latest backup pointer. Older state files simply carry none of it.
    std::string recovery_cid;
    std::uint32_t backup_epoch = 0;
    std::uint64_t backup_timestamp_ms = 0;
    std::string backup_from_device;
    if (version == kStatePayloadVersion) {
        std::uint32_t recovery_length = 0;
        std::span<const std::uint8_t> recovery_bytes;
        if (!reader.u32(recovery_length) || recovery_length > kMaxStateCidBytes ||
            !reader.bytes(recovery_length, recovery_bytes)) {
            return setError(error_out, "local state carries a malformed backup recovery wrap CID");
        }
        recovery_cid.assign(reinterpret_cast<const char*>(recovery_bytes.data()),
                            recovery_bytes.size());
        if (!reader.u32(backup_epoch) || !reader.u64(backup_timestamp_ms)) {
            return setError(error_out, "local state is truncated at the backup pointer metadata");
        }
        std::uint32_t device_length = 0;
        std::span<const std::uint8_t> device_bytes;
        if (!reader.u32(device_length) || device_length > kDeviceIdHexBytes ||
            !reader.bytes(device_length, device_bytes)) {
            return setError(error_out, "local state carries a malformed backup source device id");
        }
        backup_from_device.assign(reinterpret_cast<const char*>(device_bytes.data()),
                                  device_bytes.size());
    }

    if (!reader.atEnd()) {
        return setError(error_out, "local state has trailing bytes");
    }

    // ---- consistency: the payload must describe exactly one of the two valid
    // shapes, so a joined device never loads without a topic id / active epoch /
    // matching key, and an unjoined one never loads household material ---------
    if (joined == 1) {
        if (topic.size() != kMaxStateTopicBytes || active_epoch == 0) {
            return setError(error_out, "local state claims to be joined without a usable topic "
                                       "id or active epoch");
        }
        bool has_active_key = false;
        for (const EpochKey& key : parsed_keys) {
            if (key.epoch == active_epoch) {
                has_active_key = true;
                break;
            }
        }
        if (!has_active_key) {
            return setError(error_out, "local state holds no key for its active epoch");
        }
    } else if (!topic.empty() || active_epoch != 0 || !parsed_keys.empty() ||
               !manifest_cid.empty() || !recovery_cid.empty() || backup_epoch != 0 ||
               backup_timestamp_ms != 0 || !backup_from_device.empty()) {
        return setError(error_out,
                        "local state carries household material for an unjoined device");
    }

    // ---- validation passed: apply ------------------------------------------------
    std::string identity_error;
    if (!DeviceIdentity::fromPrivateSeeds(ed25519_seed_bytes, x25519_seed_bytes, identity_,
                                          &identity_error)) {
        return setError(error_out, "local state carries an unusable device identity: " +
                                       identity_error);
    }

    EpochKeyring keyring;
    for (EpochKey& key : parsed_keys) {
        if (!keyring.addEpochKey(std::move(key))) {
            return setError(error_out, "local state repeats an epoch key");
        }
    }

    TrustedPeerSet roster;
    for (const DeviceIdentity::PublicPeer& peer : parsed_peers) {
        std::string peer_error;
        if (!roster.add(peer, &peer_error)) {
            return setError(error_out, "local state carries an unusable trusted peer: " +
                                           peer_error);
        }
    }

    keyring_ = std::move(keyring);
    trusted_peers_ = std::move(roster);
    topic_id_hex_ = std::move(topic);
    authority_pub_ = parsed_authority;
    recovery_wrap_cids_ = std::move(parsed_cids);
    latest_backup_ = LatestBackup{};
    latest_backup_.manifest_cid = std::move(manifest_cid);
    latest_backup_.recovery_wrap_cid = std::move(recovery_cid);
    latest_backup_.epoch = backup_epoch;
    latest_backup_.timestamp_ms = backup_timestamp_ms;
    latest_backup_.from_device_id = std::move(backup_from_device);
    joined_ = (joined == 1);
    active_epoch_ = active_epoch;
    return true;
}

bool HouseholdController::mintSessionLocked(std::string& session_token_out,
                                            std::string& error_out) {
    std::array<std::uint8_t, kSessionTokenBytes> token{};
    std::string error;
    if (!randomBytes(token.data(), token.size(), &error)) {
        OPENSSL_cleanse(token.data(), token.size());
        return setError(error_out, "failed to mint a session token: " + error);
    }
    session_token_ = toHex(std::span<const std::uint8_t>(token.data(), token.size()));
    OPENSSL_cleanse(token.data(), token.size());
    if (session_token_.size() != kSessionTokenHexBytes) {
        wipeString(session_token_);
        return setError(error_out, "minted session token has an unusable length");
    }
    last_activity_ms_ = nowMsLocked();
    {
        std::lock_guard<std::mutex> token_guard(token_mu_);
        fast_session_token_ = session_token_;
        fast_last_activity_ms_ = last_activity_ms_;
        ++fast_session_gen_;
    }
    session_token_out = session_token_;
    return true;
}

bool HouseholdController::expireIfIdleLocked() {
    if (session_token_.empty()) {
        return false;
    }
    const std::uint64_t now = nowMsLocked();
    // Overflow-safe and monotonic-safe: a clock that stepped backwards expires
    // nothing, and `now - last` can never wrap because `now >= last` is checked
    // first.
    if (now < last_activity_ms_ || (now - last_activity_ms_) <= config_.session_idle_timeout_ms) {
        return false;
    }
    wipeSecretsLocked();
    return true;
}

bool HouseholdController::validateSessionLocked(const std::string& session_token,
                                                std::string& error_out, bool refresh_activity) {
    // Expiry is enforced *before* the token is compared: an idle session is
    // already locked, so no token — not even the right one — can revive it or
    // refresh its activity.
    if (expireIfIdleLocked()) {
        return setError(error_out, "session expired through inactivity");
    }
    if (session_token_.empty()) {
        return setError(error_out, "no unlocked session");
    }
    if (!constantTimeEquals(session_token, session_token_)) {
        return setError(error_out, "invalid session token");
    }

    const std::uint64_t now = nowMsLocked();
    if (refresh_activity) {
        last_activity_ms_ = now;
    }
    {
        std::lock_guard<std::mutex> token_guard(token_mu_);
        if (!fast_session_token_.empty()) {
            fast_last_activity_ms_ = last_activity_ms_;
        }
    }
    return true;
}

bool HouseholdController::verifySessionTokenFast(const std::string& session_token,
                                                 std::uint64_t* gen_out) const {
    if (gen_out != nullptr) {
        *gen_out = 0;
    }
    std::lock_guard<std::mutex> token_guard(token_mu_);
    if (fast_session_token_.empty()) {
        return false;
    }
    if (!constantTimeEquals(session_token, fast_session_token_)) {
        return false;
    }
    if (gen_out != nullptr) {
        *gen_out = fast_session_gen_;
    }
    return true;
}

std::uint64_t HouseholdController::currentSessionGenerationFast() const {
    std::lock_guard<std::mutex> token_guard(token_mu_);
    return fast_session_gen_;
}

std::uint64_t HouseholdController::remainingSessionIdleMsFast() const {
    std::lock_guard<std::mutex> token_guard(token_mu_);
    if (fast_session_token_.empty()) {
        return 0;
    }
    const std::uint64_t timeout = config_.session_idle_timeout_ms;
    const std::uint64_t now = nowMsLocked();
    if (now <= fast_last_activity_ms_) {
        return timeout;
    }
    const std::uint64_t elapsed = now - fast_last_activity_ms_;
    if (elapsed >= timeout) {
        return 0;
    }
    return timeout - elapsed;
}

bool HouseholdController::openStoreAndEngineLocked(std::string& error_out) {
    closeStoreAndEngineLocked();

    if (config_.state_dir.empty()) {
        return setError(error_out, "no state directory is configured");
    }
    std::string ignored;
    ensurePrivateDirPath(syncStoreDirLocked(), ignored);

    auto store = std::make_unique<SealedEventStore>();
    std::string error;
    if (!store->open(syncStoreDirLocked(), &error)) {
        return setError(error_out, "failed to open the sealed event store: " + error);
    }
    store_ = std::move(store);

    if (!has_external_transport_ && !config_.transport_dir.empty()) {
        // The spool's peer id is this device's own id — 16 hex characters of
        // SHA-256 over its Ed25519 public key — so two machines that happen to
        // share a home path can never mistake each other's frames for their
        // own. The transport is rebuilt only when the identity changes, which
        // keeps the delivered-frame set and the online switch across a lock.
        const std::string peer_id = identity_.deviceIdHex();
        if (shared_transport_ == nullptr || shared_transport_->peerId() != peer_id) {
            shared_transport_ = std::make_unique<SharedDirMessagingTransport>(
                config_.transport_dir, peer_id);
        }
        transport_ = shared_transport_.get();
    }

    if (transport_ == nullptr || storage_ == nullptr) {
        // No delivery seam: every sync call fails closed below. The store is
        // still open so a later `acceptPairingInvite()` can re-attach.
        return true;
    }

    StorageAdapter& engine_storage = sync_storage_ != nullptr ? *sync_storage_ : *storage_;
    sync_engine_ = std::make_unique<SyncEngine>(supervisor_, identity_, trusted_peers_, keyring_,
                                                active_epoch_, topic_id_hex_, *store_,
                                                engine_storage, *transport_);
    sync_engine_->setHouseholdAuthorityPublicKey(authority_pub_);
    sync_engine_->restorePendingApplyFrames(std::move(held_pending_apply_));
    held_pending_apply_.clear();
    sync_engine_->setKeyUpdateCallback(
        [this](const KeyUpdateFrame& frame, std::string& callback_error) {
            return handleInboundKeyUpdateLocked(frame, callback_error);
        });
    sync_engine_->setBackupPointerCallback(
        [this](const BackupPointerFrame& frame, std::string& callback_error) {
            return handleInboundBackupPointerLocked(frame, callback_error);
        });
    return true;
}

void HouseholdController::closeStoreAndEngineLocked() {
    // The engine holds references to the store, keyring, roster and identity,
    // so it must be destroyed first. Its pending-apply frames outlive it.
    if (sync_engine_ != nullptr) {
        for (std::vector<std::uint8_t>& wire : sync_engine_->takePendingApplyFrames()) {
            held_pending_apply_.push_back(std::move(wire));
        }
        while (held_pending_apply_.size() > kMaxPendingApplyFrames) {
            wipeBytes(held_pending_apply_.front().data(), held_pending_apply_.front().size());
            held_pending_apply_.erase(held_pending_apply_.begin());
        }
    }
    sync_engine_.reset();
    store_.reset();
}

void HouseholdController::wipeSecretsLocked() {
    // Wipe any pairing session first (no ABORT: the transport may already be
    // gone, and a lock is local).
    cancelPairingLocked(0);
    closeStoreAndEngineLocked();
    identity_.clear();
    keyring_.clear();

    const std::vector<DeviceIdentity::PublicPeer> peers = trusted_peers_.list();
    for (const DeviceIdentity::PublicPeer& peer : peers) {
        trusted_peers_.remove(peer.ed25519_pub);
    }

    wrap_key_.wipe();
    wipeString(session_token_);
    {
        std::lock_guard<std::mutex> token_guard(token_mu_);
        wipeString(fast_session_token_);
        fast_last_activity_ms_ = 0;
    }
    topic_id_hex_.clear();
    authority_pub_.fill(0);
    recovery_wrap_cids_.clear();
    latest_backup_ = LatestBackup{};
    joined_ = false;
    active_epoch_ = 0;
    last_activity_ms_ = 0;
}

bool HouseholdController::requireJoinedLocked(std::string& error_out) const {
    if (!joined_) {
        return setError(error_out, "this device has not joined a household");
    }
    return true;
}

// --------------------------------------------------------- unauthenticated --

bool HouseholdController::isInitialized() const {
    std::lock_guard<std::mutex> guard(mu_);
    return fileExists(authFilePathLocked());
}

bool HouseholdController::isUnlocked() {
    std::lock_guard<std::mutex> guard(mu_);
    expireIfIdleLocked();
    return !session_token_.empty();
}

std::string HouseholdController::authStatusJson() {
    std::lock_guard<std::mutex> guard(mu_);
    expireIfIdleLocked();
    const bool initialized = fileExists(authFilePathLocked());
    const bool unlocked = !session_token_.empty();
    const bool locked_out = nowMsLocked() < locked_until_ms_;

    std::string document = "{\"initialized\":";
    document += boolJson(initialized);
    document += ",\"joined\":";
    document += boolJson(unlocked && joined_);
    document += ",\"unlocked\":";
    document += boolJson(unlocked);
    document += ",\"locked_out\":";
    document += boolJson(locked_out);
    document += ",\"failed_attempts\":";
    document += std::to_string(failed_attempts_);
    document += "}";
    return document;
}

std::string HouseholdController::syncStatusJson() {
    std::lock_guard<std::mutex> guard(mu_);
    expireIfIdleLocked();
    const bool initialized = fileExists(authFilePathLocked());
    const bool unlocked = !session_token_.empty();

    std::uint32_t active_epoch = 0;
    std::size_t peers_active = 0;
    std::size_t peers_revoked = 0;
    std::size_t stored_frames = 0;
    std::size_t purged_ids = 0;
    std::int64_t last_pulled_seq = 0;
    bool has_latest_backup = false;
    bool latest_backup_available = false;
    long long latest_backup_age_ms = -1;
    std::uint32_t latest_backup_epoch = 0;
    std::uint64_t kdb1_rejected = 0;
    std::size_t sync_pending_apply = 0;
    std::size_t sync_pending_dropped = 0;

    if (unlocked) {
        active_epoch = active_epoch_;
        for (const DeviceIdentity::PublicPeer& peer : trusted_peers_.list()) {
            if (peer.revoked_at_epoch == 0) {
                ++peers_active;
            } else {
                ++peers_revoked;
            }
        }
        if (store_ != nullptr) {
            stored_frames = store_->size();
            purged_ids = store_->purgedCount();
            last_pulled_seq = store_->lastPulledSeq();
        }
        has_latest_backup = !latest_backup_.manifest_cid.empty();
        latest_backup_available = has_latest_backup &&
                                  !latest_backup_.recovery_wrap_cid.empty() &&
                                  latest_backup_.epoch != 0;
        if (latest_backup_available) {
            latest_backup_epoch = latest_backup_.epoch;
            const std::uint64_t now = wallClockMs();
            if (latest_backup_.timestamp_ms != 0 && now >= latest_backup_.timestamp_ms) {
                latest_backup_age_ms =
                    static_cast<long long>(now - latest_backup_.timestamp_ms);
            }
        }
        if (sync_engine_ != nullptr) {
            kdb1_rejected = sync_engine_->kdb1RejectedCount();
            sync_pending_apply = sync_engine_->pendingApplyCount();
            sync_pending_dropped = sync_engine_->pendingApplyDropped();
        }
    }

    std::string document = "{\"initialized\":";
    document += boolJson(initialized);
    document += ",\"joined\":";
    document += boolJson(unlocked && joined_);
    document += ",\"unlocked\":";
    document += boolJson(unlocked);
    // `device_id` is deliberately omitted from this unauthenticated document;
    // callers must use authenticated `getDevicePublicIdentity()`.
    document += ",\"active_epoch\":";
    document += std::to_string(active_epoch);
    document += ",\"trusted_peers_active\":";
    document += std::to_string(peers_active);
    document += ",\"trusted_peers_revoked\":";
    document += std::to_string(peers_revoked);
    document += ",\"stored_frames\":";
    document += std::to_string(stored_frames);
    document += ",\"purged_ids\":";
    document += std::to_string(purged_ids);
    document += ",\"last_pulled_seq\":";
    document += std::to_string(last_pulled_seq);
    document += ",\"has_latest_backup\":";
    document += boolJson(has_latest_backup);
    document += ",\"latest_backup_available\":";
    document += boolJson(latest_backup_available);
    document += ",\"latest_backup_age_ms\":";
    document += std::to_string(latest_backup_age_ms);
    document += ",\"latest_backup_epoch\":";
    document += std::to_string(latest_backup_epoch);
    document += ",\"kdb1_rejected\":";
    document += std::to_string(kdb1_rejected);
    document += ",\"sync_pending_apply\":";
    document += std::to_string(sync_pending_apply);
    document += ",\"sync_pending_dropped\":";
    document += std::to_string(sync_pending_dropped);
    document += ",\"kdb1_stale\":";
    document += std::to_string(kdb1_stale_);
    document += ",\"pair_frames_rejected\":";
    document += std::to_string(pair_frames_rejected_);
    document += ",\"pairings_completed\":";
    document += std::to_string(pairings_completed_);
    document += "}";
    return document;
}

// --------------------------------------------------- lifecycle / init / auth

bool HouseholdController::initializeHousehold(const std::string& passphrase,
                                              std::string& session_token_out,
                                              std::string& recovery_phrase_out,
                                              std::string& recovery_wrap_cid_out,
                                              std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    wipeString(session_token_out);
    wipeString(recovery_phrase_out);
    recovery_wrap_cid_out.clear();

    if (fileExists(authFilePathLocked())) {
        return setError(error_out, "a household is already initialized on this device");
    }
    if (!session_token_.empty()) {
        return setError(error_out, "a session is already unlocked");
    }
    if (passphrase.size() < EngineSupervisor::kMinPassphraseLength) {
        return setError(error_out, "passphrase is too short");
    }
    if (config_.kdf_iterations < kMinPassphraseKdfIterations) {
        return setError(error_out, "configured KDF iterations are below the minimum");
    }
    if (storage_ == nullptr) {
        return setError(error_out, "no storage adapter is configured");
    }
    if (config_.state_dir.empty()) {
        return setError(error_out, "no state directory is configured");
    }

    // The root key lives only inside this scope; its destructor wipes it.
    HouseholdRootKey root;
    std::string error;
    if (!HouseholdRootKey::generate(root, &error)) {
        return setError(error_out, "failed to generate the household root key: " + error);
    }

    EpochKey epoch_key;
    if (!generateEpochKey(1, epoch_key, &error)) {
        return setError(error_out, "failed to generate the epoch 1 key: " + error);
    }

    if (!DeviceIdentity::generate(identity_, &error)) {
        wipeSecretsLocked();
        return setError(error_out, "failed to generate a device identity: " + error);
    }

    std::string topic_id_hex;
    if (!deriveTopicIdHex(root, topic_id_hex, &error)) {
        wipeSecretsLocked();
        return setError(error_out, "failed to derive the topic id: " + error);
    }

    SecretKey32 authority_seed;
    std::array<std::uint8_t, 32> authority_pub{};
    if (!deriveHouseholdAuthoritySeed(root, authority_seed, &error)) {
        authority_seed.wipe();
        wipeSecretsLocked();
        return setError(error_out, "failed to derive the household authority seed: " + error);
    }
    if (!deriveEd25519PublicKeyFromSeed(authority_seed.view(), authority_pub, &error)) {
        authority_seed.wipe();
        wipeSecretsLocked();
        return setError(error_out, "failed to derive the household authority key: " + error);
    }
    authority_seed.wipe();

    std::vector<std::uint8_t> recovery_wrap;
    if (!sealEpochKeyForRecovery(root, epoch_key, recovery_wrap, &error)) {
        wipeSecretsLocked();
        return setError(error_out, "failed to seal the epoch key for recovery: " + error);
    }
    std::string recovery_cid;
    if (!storage_->putBlob(std::span<const std::uint8_t>(recovery_wrap.data(),
                                                         recovery_wrap.size()),
                           recovery_cid, error_out)) {
        wipeSecretsLocked();
        return false;
    }

    AuthFile auth;
    auth.version = 1;
    auth.salt.resize(kAuthSaltBytes);
    if (!randomBytes(auth.salt.data(), auth.salt.size(), &error)) {
        wipeSecretsLocked();
        return setError(error_out, "failed to generate the auth salt: " + error);
    }
    auth.iterations = config_.kdf_iterations;

    SubKey wrap;
    std::array<std::uint8_t, 32> verifier{};
    if (!deriveLocalAuthAndWrapKeys(
            passphrase, std::span<const std::uint8_t>(auth.salt.data(), auth.salt.size()),
            auth.iterations, wrap, verifier, &error)) {
        wipeSecretsLocked();
        return setError(error_out, "failed to derive the local wrap key: " + error);
    }
    auth.verifier = verifier;
    OPENSSL_cleanse(verifier.data(), verifier.size());

    // Adopt the new state only now that every secret exists.
    keyring_.clear();
    if (!keyring_.addEpochKey(std::move(epoch_key))) {
        wipeSecretsLocked();
        return setError(error_out, "failed to build the epoch keyring");
    }
    trusted_peers_ = TrustedPeerSet();
    std::string peer_error;
    if (!trusted_peers_.add(identity_.publicPeer(), &peer_error)) {
        wipeSecretsLocked();
        return setError(error_out, "failed to add this device to the roster: " + peer_error);
    }
    topic_id_hex_ = std::move(topic_id_hex);
    authority_pub_ = authority_pub;
    joined_ = true;
    active_epoch_ = 1;
    recovery_wrap_cids_.clear();
    recovery_wrap_cids_[1] = recovery_cid;
    latest_backup_ = LatestBackup{};
    wrap_key_.assign(wrap.key.view());
    wrap.key.wipe();

    if (!sealStateLocked(error_out)) {
        wipeSecretsLocked();
        ::unlink(stateFilePathLocked().c_str());
        return false;
    }
    if (!writeAuthFileLocked(auth, error_out)) {
        wipeSecretsLocked();
        ::unlink(stateFilePathLocked().c_str());
        return false;
    }
    if (!openStoreAndEngineLocked(error_out)) {
        wipeSecretsLocked();
        return false;
    }
    if (!mintSessionLocked(session_token_out, error_out)) {
        wipeSecretsLocked();
        return false;
    }

    recovery_phrase_out = root.toRecoveryPhrase();
    recovery_wrap_cid_out = recovery_cid;
    return true;
}

bool HouseholdController::prepareJoinerIdentity(const std::string& passphrase,
                                                std::string& session_token_out,
                                                std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    wipeString(session_token_out);

    if (fileExists(authFilePathLocked())) {
        return setError(error_out, "a household is already initialized on this device");
    }
    if (!session_token_.empty()) {
        return setError(error_out, "a session is already unlocked");
    }
    if (passphrase.size() < EngineSupervisor::kMinPassphraseLength) {
        return setError(error_out, "passphrase is too short");
    }
    if (config_.kdf_iterations < kMinPassphraseKdfIterations) {
        return setError(error_out, "configured KDF iterations are below the minimum");
    }
    if (config_.state_dir.empty()) {
        return setError(error_out, "no state directory is configured");
    }

    std::string error;
    if (!DeviceIdentity::generate(identity_, &error)) {
        wipeSecretsLocked();
        return setError(error_out, "failed to generate a device identity: " + error);
    }

    AuthFile auth;
    auth.version = 1;
    auth.salt.resize(kAuthSaltBytes);
    if (!randomBytes(auth.salt.data(), auth.salt.size(), &error)) {
        wipeSecretsLocked();
        return setError(error_out, "failed to generate the auth salt: " + error);
    }
    auth.iterations = config_.kdf_iterations;

    SubKey wrap;
    std::array<std::uint8_t, 32> verifier{};
    if (!deriveLocalAuthAndWrapKeys(
            passphrase, std::span<const std::uint8_t>(auth.salt.data(), auth.salt.size()),
            auth.iterations, wrap, verifier, &error)) {
        wipeSecretsLocked();
        return setError(error_out, "failed to derive the local wrap key: " + error);
    }
    auth.verifier = verifier;
    OPENSSL_cleanse(verifier.data(), verifier.size());

    keyring_.clear();
    trusted_peers_ = TrustedPeerSet();
    topic_id_hex_.clear();
    authority_pub_.fill(0);
    recovery_wrap_cids_.clear();
    latest_backup_ = LatestBackup{};
    joined_ = false;
    active_epoch_ = 0;
    wrap_key_.assign(wrap.key.view());
    wrap.key.wipe();

    if (!sealStateLocked(error_out)) {
        wipeSecretsLocked();
        ::unlink(stateFilePathLocked().c_str());
        return false;
    }
    if (!writeAuthFileLocked(auth, error_out)) {
        wipeSecretsLocked();
        ::unlink(stateFilePathLocked().c_str());
        return false;
    }
    if (!mintSessionLocked(session_token_out, error_out)) {
        wipeSecretsLocked();
        return false;
    }
    return true;
}

bool HouseholdController::unlockSession(const std::string& passphrase,
                                        std::string& session_token_out, std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    wipeString(session_token_out);

    // A session that idled out is locked here rather than reported as "already
    // unlocked", so an expired device can be re-opened with the passphrase
    // without restarting the host.
    expireIfIdleLocked();

    if (!session_token_.empty()) {
        return setError(error_out, "a session is already unlocked");
    }
    if (config_.kdf_iterations < kMinPassphraseKdfIterations) {
        return setError(error_out, "configured KDF iterations are below the minimum");
    }

    const std::uint64_t now = nowMsLocked();
    if (now < locked_until_ms_) {
        return setError(error_out, "too many failed attempts; try again later");
    }

    AuthFile auth;
    if (!readAuthFileLocked(auth, error_out)) {
        return false;
    }

    SubKey wrap;
    if (!deriveAndVerifyLocked(auth, passphrase, wrap, error_out)) {
        ++failed_attempts_;
        if (failed_attempts_ >= config_.max_auth_failures) {
            // Saturating: an absurdly large window must not wrap the deadline
            // back into the past and hand out a free retry.
            locked_until_ms_ = (now > UINT64_MAX - config_.lockout_window_ms)
                                   ? UINT64_MAX
                                   : (now + config_.lockout_window_ms);
        }
        return false;
    }

    if (!openStateLocked(wrap, error_out)) {
        wrap.key.wipe();
        wipeSecretsLocked();
        return false;
    }
    wrap_key_.assign(wrap.key.view());
    wrap.key.wipe();

    if (joined_ && !openStoreAndEngineLocked(error_out)) {
        wipeSecretsLocked();
        return false;
    }

    if (!mintSessionLocked(session_token_out, error_out)) {
        wipeSecretsLocked();
        return false;
    }

    failed_attempts_ = 0;
    locked_until_ms_ = 0;
    return true;
}

bool HouseholdController::lockSession(const std::string& session_token, std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    wipeSecretsLocked();
    return true;
}

void HouseholdController::forceLock() {
    std::lock_guard<std::mutex> guard(mu_);
    wipeSecretsLocked();
}

// ------------------------------------------------------ authenticated ops ---

bool HouseholdController::getDevicePublicIdentity(const std::string& session_token,
                                                  std::string& device_id_out,
                                                  std::string& ed25519_pub_hex_out,
                                                  std::string& x25519_pub_hex_out,
                                                  std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    device_id_out = identity_.deviceIdHex();
    ed25519_pub_hex_out = toHex(std::span<const std::uint8_t>(
        identity_.ed25519PublicKey().data(), identity_.ed25519PublicKey().size()));
    x25519_pub_hex_out = toHex(std::span<const std::uint8_t>(
        identity_.x25519PublicKey().data(), identity_.x25519PublicKey().size()));
    return true;
}

bool HouseholdController::addTrustedPeer(const std::string& session_token,
                                         const std::string& ed25519_pub_hex,
                                         const std::string& x25519_pub_hex,
                                         std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    return addTrustedPeerLocked(ed25519_pub_hex, x25519_pub_hex, error_out);
}

bool HouseholdController::addTrustedPeerLocked(const std::string& ed25519_pub_hex,
                                               const std::string& x25519_pub_hex,
                                               std::string& error_out) {
    std::vector<std::uint8_t> ed25519_pub;
    std::vector<std::uint8_t> x25519_pub;
    if (!fromHex(ed25519_pub_hex, ed25519_pub) || ed25519_pub.size() != 32) {
        return setError(error_out, "ed25519 public key must be 32 bytes of hex");
    }
    if (!fromHex(x25519_pub_hex, x25519_pub) || x25519_pub.size() != 32) {
        return setError(error_out, "x25519 public key must be 32 bytes of hex");
    }

    DeviceIdentity::PublicPeer peer;
    std::memcpy(peer.ed25519_pub.data(), ed25519_pub.data(), peer.ed25519_pub.size());
    std::memcpy(peer.x25519_pub.data(), x25519_pub.data(), peer.x25519_pub.size());
    peer.device_id_hex = deviceIdForEd25519PublicKey(peer.ed25519_pub);

    // Revocation is monotonic: re-adding a key must never clear a revocation or
    // its frozen allowlist, so an existing roster entry is never replaced.
    if (trusted_peers_.contains(peer.ed25519_pub)) {
        for (const DeviceIdentity::PublicPeer& existing : trusted_peers_.list()) {
            if (existing.ed25519_pub != peer.ed25519_pub) {
                continue;
            }
            if (existing.revoked_at_epoch != 0 || !existing.frozen_frame_digests.empty()) {
                return setError(error_out,
                                "this device was revoked and cannot be re-admitted");
            }
            if (existing.x25519_pub != peer.x25519_pub) {
                return setError(error_out,
                                "this device is already trusted with a different X25519 key");
            }
            return true;  // already trusted with exactly these keys
        }
    }

    std::string peer_error;
    if (!trusted_peers_.add(peer, &peer_error)) {
        return setError(error_out, "failed to add the trusted peer: " + peer_error);
    }
    return sealStateLocked(error_out);
}

bool HouseholdController::createPairingInvite(const std::string& session_token,
                                              const std::string& invitee_x25519_pub_hex,
                                              std::string& invite_hex_out,
                                              std::string& sender_ed25519_pub_hex_out,
                                              std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    if (!requireJoinedLocked(error_out)) {
        return false;
    }
    return createPairingInviteLocked(invitee_x25519_pub_hex, invite_hex_out, sender_ed25519_pub_hex_out,
                                     error_out);
}

bool HouseholdController::createPairingInviteLocked(const std::string& invitee_x25519_pub_hex,
                                                    std::string& invite_hex_out,
                                                    std::string& sender_ed25519_pub_hex_out,
                                                    std::string& error_out) {
    invite_hex_out.clear();
    sender_ed25519_pub_hex_out.clear();
    std::vector<std::uint8_t> invitee_pub;
    if (!fromHex(invitee_x25519_pub_hex, invitee_pub) || invitee_pub.size() != 32) {
        return setError(error_out, "invitee x25519 public key must be 32 bytes of hex");
    }
    std::array<std::uint8_t, 32> recipient{};
    std::memcpy(recipient.data(), invitee_pub.data(), recipient.size());

    std::vector<std::uint8_t> invite;
    std::string error;
    const std::array<std::uint8_t, 32>* authority_ptr =
        isAllZero(authority_pub_) ? nullptr : &authority_pub_;
    if (!sealKeyringInvite(identity_, recipient, keyring_, topic_id_hex_, trusted_peers_, invite,
                           &error, authority_ptr)) {
        return setError(error_out, "failed to seal the pairing invite: " + error);
    }

    invite_hex_out = toHex(std::span<const std::uint8_t>(invite.data(), invite.size()));
    sender_ed25519_pub_hex_out = toHex(std::span<const std::uint8_t>(
        identity_.ed25519PublicKey().data(), identity_.ed25519PublicKey().size()));
    return true;
}

bool HouseholdController::acceptPairingInvite(const std::string& session_token,
                                              const std::string& sender_ed25519_pub_hex,
                                              const std::string& invite_hex,
                                              std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    return acceptPairingInviteLocked(sender_ed25519_pub_hex, invite_hex, error_out);
}

bool HouseholdController::acceptPairingInviteLocked(const std::string& sender_ed25519_pub_hex,
                                                    const std::string& invite_hex,
                                                    std::string& error_out) {
    std::vector<std::uint8_t> sender_pub;
    if (!fromHex(sender_ed25519_pub_hex, sender_pub) || sender_pub.size() != 32) {
        return setError(error_out, "sender ed25519 public key must be 32 bytes of hex");
    }
    std::array<std::uint8_t, 32> expected_sender{};
    std::memcpy(expected_sender.data(), sender_pub.data(), expected_sender.size());

    std::vector<std::uint8_t> invite;
    if (!fromHex(invite_hex, invite) || invite.empty()) {
        return setError(error_out, "pairing invite is not valid hex");
    }

    // ---- adopt atomically -----------------------------------------------------
    // The invite is opened into private copies of the keyring and the roster,
    // and its topic id into a local string. Nothing this device holds changes
    // until every check below has passed, so a bad paste — a truncated frame, a
    // malformed payload, or a well-formed KDP2 from a *different* household —
    // leaves local state byte-for-byte intact.
    EpochKeyring candidate_keyring;
    for (const std::uint32_t epoch : keyring_.epochs()) {
        const EpochKey* held = keyring_.find(epoch);
        if (held == nullptr) {
            continue;
        }
        EpochKey copy;
        copy.epoch = held->epoch;
        copy.secret = held->secret.clone();
        if (!candidate_keyring.addEpochKey(std::move(copy))) {
            return setError(error_out, "failed to snapshot the local keyring");
        }
    }
    TrustedPeerSet candidate_roster = trusted_peers_;
    std::string invite_topic;
    std::array<std::uint8_t, 32> candidate_authority_pub{};

    std::string error;
    if (!unsealKeyringInvite(identity_, expected_sender,
                             std::span<const std::uint8_t>(invite.data(), invite.size()),
                             candidate_keyring, invite_topic, candidate_roster, &error,
                             &candidate_authority_pub)) {
        return setError(error_out, "failed to open the pairing invite: " + error);
    }

    // A device that already belongs to a household must never adopt a second
    // one: the invite's topic id has to be this household's, compared in
    // constant time so nothing about the expected value leaks.
    if (joined_ && !constantTimeEquals(invite_topic, topic_id_hex_)) {
        wipeString(invite_topic);
        return setError(error_out, "pairing invite belongs to a different household");
    }

    if (!isAllZero(candidate_authority_pub)) {
        if (!isAllZero(authority_pub_) &&
            CRYPTO_memcmp(authority_pub_.data(), candidate_authority_pub.data(),
                          authority_pub_.size()) != 0) {
            wipeString(invite_topic);
            return setError(error_out,
                            "pairing invite carries a different household authority key");
        }
    } else {
        candidate_authority_pub = authority_pub_;
    }

    const std::uint32_t adopted_epoch = candidate_keyring.latestEpoch();
    if (adopted_epoch == 0) {
        wipeString(invite_topic);
        return setError(error_out, "the pairing invite carried no epoch key");
    }

    // The joiner must be able to verify its own frames.
    if (!candidate_roster.contains(identity_.ed25519PublicKey())) {
        std::string peer_error;
        if (!candidate_roster.add(identity_.publicPeer(), &peer_error)) {
            wipeString(invite_topic);
            return setError(error_out,
                            "failed to add this device to the roster: " + peer_error);
        }
    }

    // ---- commit ----------------------------------------------------------------
    keyring_ = std::move(candidate_keyring);
    trusted_peers_ = std::move(candidate_roster);
    topic_id_hex_ = std::move(invite_topic);
    authority_pub_ = candidate_authority_pub;
    active_epoch_ = adopted_epoch;
    joined_ = true;

    // From here on the adopted state must be durable: if it cannot be sealed to
    // disk, or the store/engine cannot be re-attached, the controller fails
    // closed by wiping the session rather than keeping household state in RAM
    // that the next unlock would silently discard.
    std::string persist_error;
    if (!sealStateLocked(persist_error)) {
        wipeSecretsLocked();
        return setError(error_out, "failed to persist local state; session locked: " +
                                       persist_error);
    }
    std::string attach_error;
    if (!openStoreAndEngineLocked(attach_error)) {
        wipeSecretsLocked();
        return setError(error_out, "failed to attach the sync engine; session locked: " +
                                       attach_error);
    }
    return true;
}

bool HouseholdController::rotateEpoch(const std::string& session_token,
                                      const std::string& recovery_phrase,
                                      const std::string& revoked_ed25519_pub_hex_or_empty,
                                      std::uint32_t& new_epoch_out,
                                      std::string& recovery_wrap_cid_out,
                                      std::string& error_out) {
    std::size_t peers_pushed = 0;
    std::size_t peers_pending = 0;
    std::size_t peers_failed = 0;
    return rotateEpoch(session_token, recovery_phrase, revoked_ed25519_pub_hex_or_empty,
                       new_epoch_out, recovery_wrap_cid_out, peers_pushed, peers_pending,
                       peers_failed, error_out);
}

bool HouseholdController::rotateEpoch(const std::string& session_token,
                                      const std::string& recovery_phrase,
                                      const std::string& revoked_ed25519_pub_hex_or_empty,
                                      std::uint32_t& new_epoch_out,
                                      std::string& recovery_wrap_cid_out,
                                      std::size_t& peers_pushed_out,
                                      std::size_t& peers_pending_out,
                                      std::string& error_out) {
    std::size_t peers_failed = 0;
    return rotateEpoch(session_token, recovery_phrase, revoked_ed25519_pub_hex_or_empty,
                       new_epoch_out, recovery_wrap_cid_out, peers_pushed_out,
                       peers_pending_out, peers_failed, error_out);
}

bool HouseholdController::rotateEpoch(const std::string& session_token,
                                      const std::string& recovery_phrase,
                                      const std::string& revoked_ed25519_pub_hex_or_empty,
                                      std::uint32_t& new_epoch_out,
                                      std::string& recovery_wrap_cid_out,
                                      std::size_t& peers_pushed_out,
                                      std::size_t& peers_pending_out,
                                      std::size_t& peers_failed_out,
                                      std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    new_epoch_out = 0;
    recovery_wrap_cid_out.clear();
    peers_pushed_out = 0;
    peers_pending_out = 0;
    peers_failed_out = 0;
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    if (!requireJoinedLocked(error_out)) {
        return false;
    }
    if (sync_engine_ == nullptr) {
        return setError(error_out, "no sync engine is attached");
    }
    if (storage_ == nullptr) {
        return setError(error_out, "no storage adapter is configured");
    }

    std::array<std::uint8_t, 32> revoked_pub{};
    bool has_revoked = false;
    if (!revoked_ed25519_pub_hex_or_empty.empty()) {
        std::vector<std::uint8_t> parsed;
        if (!fromHex(revoked_ed25519_pub_hex_or_empty, parsed) || parsed.size() != 32) {
            return setError(error_out, "revoked ed25519 public key must be 32 bytes of hex");
        }
        std::memcpy(revoked_pub.data(), parsed.data(), revoked_pub.size());
        has_revoked = true;
    }

    // The root key exists only inside this scope; its destructor wipes it.
    HouseholdRootKey root;
    std::string error;
    if (!HouseholdRootKey::fromRecoveryPhrase(recovery_phrase, root, &error)) {
        return setError(error_out, "recovery phrase is not valid: " + error);
    }
    std::string derived_topic;
    if (!deriveTopicIdHex(root, derived_topic, &error)) {
        return setError(error_out, "failed to derive the topic id: " + error);
    }
    const bool topic_matches = constantTimeEquals(derived_topic, topic_id_hex_);
    wipeString(derived_topic);
    if (!topic_matches) {
        return setError(error_out, "recovery phrase belongs to a different household");
    }

    SecretKey32 authority_seed;
    std::array<std::uint8_t, 32> derived_authority_pub{};
    if (!deriveHouseholdAuthoritySeed(root, authority_seed, &error)) {
        return setError(error_out, "failed to derive the household authority seed: " + error);
    }
    if (!deriveEd25519PublicKeyFromSeed(authority_seed.view(), derived_authority_pub, &error)) {
        return setError(error_out, "failed to derive the household authority key: " + error);
    }
    if (!isAllZero(authority_pub_) &&
        CRYPTO_memcmp(authority_pub_.data(), derived_authority_pub.data(),
                      authority_pub_.size()) != 0) {
        return setError(error_out,
                        "recovery phrase does not match this household's authority key");
    }

    const std::uint32_t new_epoch = active_epoch_ + 1;
    EpochKey new_key;
    if (!generateEpochKey(new_epoch, new_key, &error)) {
        return setError(error_out, "failed to generate the new epoch key: " + error);
    }

    std::vector<std::uint8_t> recovery_wrap;
    if (!sealEpochKeyForRecovery(root, new_key, recovery_wrap, &error)) {
        return setError(error_out, "failed to seal the new epoch key for recovery: " + error);
    }
    std::string recovery_cid;
    if (!storage_->putBlob(std::span<const std::uint8_t>(recovery_wrap.data(),
                                                         recovery_wrap.size()),
                           recovery_cid, error_out)) {
        return false;
    }

    if (!sync_engine_->rotateActiveEpoch(std::move(new_key),
                                         has_revoked ? &revoked_pub : nullptr, error_out)) {
        return false;
    }

    active_epoch_ = new_epoch;
    recovery_wrap_cids_[new_epoch] = recovery_cid;
    if (isAllZero(authority_pub_)) {
        authority_pub_ = derived_authority_pub;
        // A v1 household had no authority key persisted; the running engine
        // must learn it now so it verifies the next KDK1 it receives.
        sync_engine_->setHouseholdAuthorityPublicKey(authority_pub_);
    }
    std::string persist_error;
    if (!sealStateLocked(persist_error)) {
        // The engine, the keyring and the roster are already at epoch N+1 and
        // its recovery wrap is already on Storage, so this device cannot fall
        // back to epoch N without losing the ability to open — and to recover —
        // the new epoch. Fail closed and name the uploaded wrap CID, so the
        // household can still recover epoch N+1 from the 24-word phrase.
        wipeSecretsLocked();
        return setError(error_out,
                        "epoch " + std::to_string(new_epoch) +
                            " was rotated and its recovery wrap uploaded as " + recovery_cid +
                            ", but local state could not be persisted; session locked: " +
                            persist_error);
    }

    std::string distribute_error;
    if (!sync_engine_->distributeEpochKeyUpdates(
            authority_seed, recovery_cid,
            std::span<const std::uint8_t>(recovery_wrap.data(), recovery_wrap.size()),
            peers_pushed_out, peers_pending_out, peers_failed_out, distribute_error)) {
        error_out = distribute_error;
    }

    new_epoch_out = new_epoch;
    recovery_wrap_cid_out = recovery_cid;
    return true;
}

bool HouseholdController::handleInboundKeyUpdateLocked(const KeyUpdateFrame& frame,
                                                       std::string& error_out) {
    error_out.clear();
    if (session_token_.empty() || !joined_) {
        return setError(error_out, "no unlocked joined session to adopt a key update");
    }
    if (isAllZero(authority_pub_)) {
        return setError(error_out, "no household authority key is configured on this device");
    }
    if (frame.recipient_device_id != identity_.deviceIdHex()) {
        return setError(error_out, "key update frame is not addressed to this device");
    }
    if (frame.target_epoch <= active_epoch_) {
        return setError(error_out, "key update does not advance the active epoch");
    }
    if (frame.recovery_wrap_cid.empty() || !isValidStorageLocator(frame.recovery_wrap_cid)) {
        return setError(error_out, "key update carries no usable recovery wrap CID");
    }
    if (frame.recovery_wrap_bytes.empty() ||
        frame.recovery_wrap_bytes.size() > kMaxRecoveryWrapInlineBytes) {
        return setError(error_out, "key update carries no usable recovery wrap bytes");
    }
    std::string frame_wrap_local_cid;
    std::string frame_wrap_remote_cid;
    if (!splitStorageLocator(frame.recovery_wrap_cid, frame_wrap_local_cid,
                             frame_wrap_remote_cid) ||
        std::string(kCidPrefix) +
                sha256Hex(std::span<const std::uint8_t>(frame.recovery_wrap_bytes.data(),
                                                        frame.recovery_wrap_bytes.size())) !=
            frame_wrap_local_cid) {
        return setError(error_out, "key update recovery wrap does not match its CID");
    }
    if (storage_ == nullptr) {
        return setError(error_out, "no storage adapter is configured");
    }
    std::string stored_wrap_cid;
    std::string put_wrap_error;
    if (!storage_->putBlob(
            std::span<const std::uint8_t>(frame.recovery_wrap_bytes.data(),
                                          frame.recovery_wrap_bytes.size()),
            stored_wrap_cid, put_wrap_error)) {
        return setError(error_out, "failed to persist the key update recovery wrap: " +
                                       put_wrap_error);
    }
    std::string adopted_wrap_cid = stored_wrap_cid;
    if (!frame_wrap_remote_cid.empty()) {
        std::string stored_wrap_local_cid;
        std::string stored_wrap_remote_cid;
        if (!splitStorageLocator(stored_wrap_cid, stored_wrap_local_cid,
                                 stored_wrap_remote_cid)) {
            return setError(error_out, "storage returned a malformed recovery wrap CID");
        }
        if (stored_wrap_remote_cid.empty()) {
            adopted_wrap_cid = frame.recovery_wrap_cid;
        }
    }

    EpochKeyring candidate_keyring;
    if (!cloneKeyringSnapshot(keyring_, candidate_keyring)) {
        return setError(error_out, "failed to snapshot the local keyring");
    }
    TrustedPeerSet candidate_roster = trusted_peers_;
    std::string invite_topic;
    std::array<std::uint8_t, 32> candidate_authority_pub{};
    std::string error;
    if (!unsealKeyringInvite(identity_, frame.sender_ed25519_pub, frame.kdp2_invite,
                             candidate_keyring, invite_topic, candidate_roster, &error,
                             &candidate_authority_pub)) {
        wipeString(invite_topic);
        return setError(error_out, "failed to open the key update invite: " + error);
    }
    if (!constantTimeEquals(invite_topic, topic_id_hex_)) {
        wipeString(invite_topic);
        return setError(error_out, "key update invite belongs to a different household");
    }
    wipeString(invite_topic);
    if (!isAllZero(candidate_authority_pub) &&
        CRYPTO_memcmp(candidate_authority_pub.data(), authority_pub_.data(),
                      authority_pub_.size()) != 0) {
        return setError(error_out,
                        "key update invite carries a different household authority key");
    }
    if (!candidate_roster.isCurrentlyActive(identity_.ed25519PublicKey())) {
        return setError(error_out, "key update marks this device revoked");
    }

    const std::uint32_t adopted_epoch = candidate_keyring.latestEpoch();
    if (adopted_epoch == 0 || adopted_epoch != frame.target_epoch) {
        return setError(error_out, "key update epoch does not match its invite");
    }
    if (adopted_epoch <= active_epoch_) {
        return setError(error_out, "key update does not advance the active epoch");
    }
    if (candidate_keyring.find(adopted_epoch) == nullptr) {
        return setError(error_out, "key update keyring does not hold the adopted epoch key");
    }

    if (!candidate_roster.contains(identity_.ed25519PublicKey())) {
        std::string peer_error;
        if (!candidate_roster.add(identity_.publicPeer(), &peer_error)) {
            return setError(error_out, "failed to keep this device in the roster: " + peer_error);
        }
    }

    EpochKeyring rollback_keyring;
    if (!cloneKeyringSnapshot(keyring_, rollback_keyring)) {
        return setError(error_out, "failed to snapshot the local keyring for rollback");
    }
    TrustedPeerSet rollback_roster = trusted_peers_;
    const std::uint32_t rollback_epoch = active_epoch_;
    const std::map<std::uint32_t, std::string> rollback_recovery_wrap_cids = recovery_wrap_cids_;

    keyring_ = std::move(candidate_keyring);
    trusted_peers_ = std::move(candidate_roster);
    active_epoch_ = adopted_epoch;
    recovery_wrap_cids_[adopted_epoch] = adopted_wrap_cid;
    std::string persist_error;
    if (!sealStateLocked(persist_error)) {
        keyring_ = std::move(rollback_keyring);
        trusted_peers_ = std::move(rollback_roster);
        active_epoch_ = rollback_epoch;
        recovery_wrap_cids_ = rollback_recovery_wrap_cids;
        return setError(error_out, "failed to persist key update state: " + persist_error);
    }
    if (sync_engine_ != nullptr && active_epoch_ > sync_engine_->activeEpoch()) {
        std::string adopt_error;
        if (!sync_engine_->adoptActiveEpoch(active_epoch_, adopt_error)) {
            return setError(error_out, "failed to adopt the updated active epoch: " +
                                           adopt_error);
        }
    }
    for (const DeviceIdentity::PublicPeer& peer : trusted_peers_.list()) {
        if (peer.revoked_at_epoch != 0 && store_ != nullptr) {
            store_->removeKeyUpdate(peer.device_id_hex, nullptr);
        }
    }
    return true;
}

bool HouseholdController::handleInboundBackupPointerLocked(const BackupPointerFrame& frame,
                                                           std::string& error_out) {
    error_out.clear();
    if (session_token_.empty() || !joined_) {
        return setError(error_out, "no unlocked joined session to adopt a backup pointer");
    }
    if (frame.epoch == 0) {
        return setError(error_out, "backup pointer carries no usable epoch");
    }
    const EpochKey* epoch_key = keyring_.find(frame.epoch);
    if (epoch_key == nullptr) {
        return setError(error_out,
                        "backup pointer belongs to an epoch this device does not hold");
    }
    const std::uint64_t now = wallClockMs();
    if (frame.timestamp_ms > now + kBackupPointerMaxFutureSkewMs) {
        return setError(error_out, "backup pointer timestamp is too far in the future");
    }

    BackupPointerFrame opened = frame;
    if (!openBackupPointerFramePayload(*epoch_key, topic_id_hex_, opened, &error_out)) {
        return false;
    }
    if (!isValidStorageLocator(opened.manifest_cid) ||
        !isValidStorageLocator(opened.recovery_wrap_cid)) {
        return setError(error_out, "backup pointer carries a malformed storage locator");
    }

    // A device that joined by invite has no recovery wrap for its epoch until a
    // rotation, so it could not back up. The wrap is the same for everyone in an
    // epoch, and this one comes sealed and signed from an active trusted
    // device: record it if we have none, even when the pointer itself is old.
    bool learned_wrap = false;
    if (recovery_wrap_cids_.find(frame.epoch) == recovery_wrap_cids_.end()) {
        recovery_wrap_cids_[frame.epoch] = opened.recovery_wrap_cid;
        learned_wrap = true;
    }

    // An older or repeated pointer (a peer's catch-up re-publish) is normal:
    // count it as stale rather than as a rejected frame.
    if (frame.timestamp_ms <= latest_backup_.timestamp_ms) {
        ++kdb1_stale_;
        if (learned_wrap) {
            std::string persist_error;
            if (!sealStateLocked(persist_error)) {
                recovery_wrap_cids_.erase(frame.epoch);
                return setError(error_out,
                                "failed to persist the recovery wrap: " + persist_error);
            }
        }
        return true;
    }

    const LatestBackup previous = latest_backup_;
    latest_backup_.manifest_cid = std::move(opened.manifest_cid);
    latest_backup_.recovery_wrap_cid = std::move(opened.recovery_wrap_cid);
    latest_backup_.epoch = frame.epoch;
    latest_backup_.timestamp_ms = frame.timestamp_ms;
    latest_backup_.from_device_id = deviceIdForEd25519PublicKey(frame.sender_ed25519_pub);
    std::string persist_error;
    if (!sealStateLocked(persist_error)) {
        latest_backup_ = previous;
        if (learned_wrap) {
            recovery_wrap_cids_.erase(frame.epoch);
        }
        return setError(error_out, "failed to persist the backup pointer: " + persist_error);
    }
    return true;
}

bool HouseholdController::republishOwnBackupPointerLocked(std::string& error_out) {
    error_out.clear();
    if (latest_backup_.manifest_cid.empty() || latest_backup_.recovery_wrap_cid.empty() ||
        latest_backup_.epoch == 0) {
        return true;
    }
    // Only a pointer this device authored is ever re-published; another
    // device's frame is never relayed.
    if (latest_backup_.from_device_id != identity_.deviceIdHex()) {
        return true;
    }
    if (sync_engine_ == nullptr) {
        return true;
    }
    // Keep the backup's ORIGINAL timestamp: a peer that already holds this
    // pointer drops it as not newer, one that missed it adopts it, and a newer
    // backup made elsewhere still wins. A fresh timestamp would let an older
    // backup overwrite a newer one on a peer whose frame this device missed.
    std::string publish_error;
    if (!sync_engine_->publishBackupPointer(latest_backup_.epoch, latest_backup_.manifest_cid,
                                            latest_backup_.recovery_wrap_cid,
                                            latest_backup_.timestamp_ms, publish_error)) {
        error_out = publish_error;
        return false;
    }
    return true;
}

bool HouseholdController::createBackup(const std::string& session_token, BackupResult& result_out,
                                      std::string& recovery_wrap_cid_out,
                                      std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    recovery_wrap_cid_out.clear();
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    if (!requireJoinedLocked(error_out)) {
        return false;
    }
    if (supervisor_ == nullptr) {
        return setError(error_out, "no engine supervisor is attached");
    }
    if (storage_ == nullptr) {
        return setError(error_out, "no storage adapter is configured");
    }

    // Check for the recovery wrap before uploading anything, so a device that
    // can't complete a backup doesn't do the work first.
    if (recovery_wrap_cids_.find(active_epoch_) == recovery_wrap_cids_.end()) {
        return setError(error_out,
                        "this device has no recovery wrap for the active epoch yet; it "
                        "arrives with the first backup made on a paired device or an epoch "
                        "rotation");
    }

    BackupManager manager(*storage_, keyring_, active_epoch_);
    std::string error;
    if (!latest_backup_.manifest_cid.empty() &&
        !manager.loadDedupFromManifest(latest_backup_.manifest_cid, error)) {
        // A missing or unusable previous manifest only costs dedup reuse.
        error.clear();
    }

    BackupResult result;
    if (!manager.createBackupFromEngine(*supervisor_, result, error_out)) {
        return false;
    }

    const auto entry = recovery_wrap_cids_.find(active_epoch_);
    if (entry == recovery_wrap_cids_.end()) {
        return setError(error_out, "no recovery wrap is recorded for the active epoch");
    }
    const std::string previous_wrap_cid = entry->second;
    std::string wrap_cid_to_return = previous_wrap_cid;
    if (!storage_->verifyBlob(previous_wrap_cid)) {
        std::vector<std::uint8_t> wrap_bytes;
        std::string wrap_error;
        if (!storage_->getBlob(previous_wrap_cid, wrap_bytes, wrap_error)) {
            return setError(error_out,
                            "active epoch recovery wrap is missing from storage: " + wrap_error);
        }
        std::string upgraded_wrap_cid;
        std::string put_error;
        if (!storage_->putBlob(wrap_bytes, upgraded_wrap_cid, put_error) ||
            !isValidStorageLocator(upgraded_wrap_cid)) {
            return setError(error_out,
                            "active epoch recovery wrap could not be promoted to storage: " +
                                (put_error.empty() ? std::string("malformed storage locator")
                                                   : put_error));
        }
        if (upgraded_wrap_cid != previous_wrap_cid) {
            recovery_wrap_cids_[active_epoch_] = upgraded_wrap_cid;
            wrap_cid_to_return = upgraded_wrap_cid;
        }
    }

    const LatestBackup previous_backup = latest_backup_;
    latest_backup_.manifest_cid = result.manifest_cid;
    latest_backup_.recovery_wrap_cid = wrap_cid_to_return;
    latest_backup_.epoch = active_epoch_;
    latest_backup_.timestamp_ms = wallClockMs();
    latest_backup_.from_device_id = identity_.deviceIdHex();
    if (!sealStateLocked(error_out)) {
        latest_backup_ = previous_backup;
        recovery_wrap_cids_[active_epoch_] = previous_wrap_cid;
        return false;
    }

    result_out = result;
    recovery_wrap_cid_out = wrap_cid_to_return;
    // The backup is already on Storage and persisted locally, so a pointer
    // publish failure must not fail the operation: the next catch-up will
    // re-publish it, and the pointer can also be re-sent on demand.
    if (sync_engine_ != nullptr) {
        std::string publish_error;
        (void)sync_engine_->publishBackupPointer(latest_backup_.epoch,
                                                 latest_backup_.manifest_cid,
                                                 latest_backup_.recovery_wrap_cid,
                                                 latest_backup_.timestamp_ms, publish_error);
    }
    return true;
}

bool HouseholdController::restoreFromStorageLocked(
    StorageAdapter& source, const std::string& manifest_cid,
    const std::vector<std::string>& recovery_wrap_cids, const std::string& recovery_phrase,
    std::uint32_t min_allowed_epoch, const std::string& target_dir, RestoreResult& result_out,
    std::string& error_out) {
    if (recovery_wrap_cids.empty()) {
        return setError(error_out, "no recovery wraps were supplied");
    }
    if (manifest_cid.empty()) {
        return setError(error_out, "no manifest CID was supplied");
    }
    if (!isValidStorageLocator(manifest_cid)) {
        return setError(error_out, "malformed manifest CID");
    }
    for (const std::string& cid : recovery_wrap_cids) {
        if (!isValidStorageLocator(cid)) {
            return setError(error_out, "malformed recovery wrap CID");
        }
    }
    if (target_dir.empty()) {
        return setError(error_out, "no restore target directory was supplied");
    }

    // The root key exists only inside this scope; its destructor wipes it.
    HouseholdRootKey root;
    std::string error;
    if (!HouseholdRootKey::fromRecoveryPhrase(recovery_phrase, root, &error)) {
        return setError(error_out, "recovery phrase is not valid: " + error);
    }

    EpochKeyring temp_keyring;
    for (const std::string& cid : recovery_wrap_cids) {
        std::vector<std::uint8_t> blob;
        if (!source.getBlob(cid, blob, error_out)) {
            temp_keyring.clear();
            return false;
        }
        EpochKey epoch_key;
        if (!unsealEpochKeyForRecovery(root, std::span<const std::uint8_t>(blob.data(),
                                                                           blob.size()),
                                       epoch_key, &error)) {
            temp_keyring.clear();
            return setError(error_out, "This recovery phrase doesn't match this backup.");
        }
        if (!temp_keyring.addEpochKey(std::move(epoch_key))) {
            temp_keyring.clear();
            return setError(error_out, "a recovery wrap repeats an epoch");
        }
    }

    const std::uint32_t restore_epoch = temp_keyring.latestEpoch();
    if (restore_epoch == 0) {
        temp_keyring.clear();
        return setError(error_out, "no usable recovery wrap was opened");
    }

    // Device mode: a manifest sealed under an epoch this temporary keyring does
    // not hold fails closed — there is deliberately no root-derived fallback.
    BackupManager manager(source, temp_keyring, restore_epoch);
    const bool restored =
        manager.restoreBackupToDir(manifest_cid, target_dir, min_allowed_epoch, result_out,
                                   error_out);
    temp_keyring.clear();
    return restored;
}

bool HouseholdController::restoreFromRecoveryPhrase(
    const std::string& session_token, const std::string& manifest_cid,
    const std::vector<std::string>& recovery_wrap_cids, const std::string& recovery_phrase,
    std::uint32_t min_allowed_epoch, const std::string& target_dir, RestoreResult& result_out,
    std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    if (storage_ == nullptr) {
        return setError(error_out, "no storage adapter is configured");
    }
    return restoreFromStorageLocked(*storage_, manifest_cid, recovery_wrap_cids, recovery_phrase,
                                    min_allowed_epoch, target_dir, result_out, error_out);
}

bool HouseholdController::saveBackupFile(const std::string& session_token,
                                         const std::string& dest_path,
                                         const std::string& staging_dir,
                                         const std::string& recovery_phrase,
                                         bool& needs_phrase_out, BackupResult& result_out,
                                         std::uint64_t& bytes_out, std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    needs_phrase_out = false;
    bytes_out = 0;
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    if (!requireJoinedLocked(error_out)) {
        return false;
    }

    // The recovery wrap comes first: without it the file could never be opened.
    // A paired device may know the wrap's CID but not hold it, and must not wait
    // on Storage for it, so the phrase re-creates it here instead.
    std::vector<std::uint8_t> wrap;
    std::string error;
    if (!recovery_phrase.empty()) {
        const EpochKey* epoch_key = keyring_.find(active_epoch_);
        if (epoch_key == nullptr) {
            return setError(error_out, "this device does not hold the active epoch key");
        }
        HouseholdRootKey root;
        std::string derived_topic;
        if (!HouseholdRootKey::fromRecoveryPhrase(recovery_phrase, root, &error)) {
            return setError(error_out, "recovery phrase is not valid: " + error);
        }
        if (!deriveTopicIdHex(root, derived_topic, &error)) {
            return setError(error_out, "failed to derive the topic id: " + error);
        }
        const bool topic_matches = constantTimeEquals(derived_topic, topic_id_hex_);
        wipeString(derived_topic);
        if (!topic_matches) {
            return setError(error_out, "recovery phrase belongs to a different household");
        }
        if (!sealEpochKeyForRecovery(root, *epoch_key, wrap, &error)) {
            return setError(error_out, "failed to seal the recovery wrap: " + error);
        }
        // Keep the wrap, as the first device does, so the phrase is asked for
        // once. The backup itself does not depend on this.
        std::string wrap_cid;
        if (storage_ != nullptr && storage_->putBlob(wrap, wrap_cid, error)) {
            recovery_wrap_cids_[active_epoch_] = wrap_cid;
            (void)sealStateLocked(error);
        }
    } else {
        const auto known = recovery_wrap_cids_.find(active_epoch_);
        if (known == recovery_wrap_cids_.end() || storage_ == nullptr ||
            !storage_->hasBlob(known->second) ||
            !storage_->getBlob(known->second, wrap, error)) {
            needs_phrase_out = true;
            return setError(error_out,
                            "This device needs your recovery phrase to save a backup file.");
        }
    }
    if (supervisor_ == nullptr) {
        return setError(error_out, "no engine supervisor is attached");
    }

    // Sealed into its own folder: no Storage upload, and no second copy of the
    // vault left in the blob cache.
    LocalDirStorageAdapter staging(staging_dir);
    BackupManager manager(staging, keyring_, active_epoch_);
    BackupResult result;
    if (!manager.createBackupFromEngine(*supervisor_, result, error_out)) {
        return false;
    }
    BackupFileHeader header;
    header.created_at_ms = wallClockMs();
    header.epoch = active_epoch_;
    header.manifest_cid = result.manifest_cid;
    std::string wrap_cid;
    std::vector<std::string> chunks;
    if (!staging.putBlob(wrap, wrap_cid, error_out) ||
        !manager.listBackupBlobs(result.manifest_cid, chunks, error_out)) {
        return false;
    }
    header.recovery_wrap_cids.push_back(wrap_cid);
    std::vector<std::string> ordered = {wrap_cid, result.manifest_cid};
    ordered.insert(ordered.end(), chunks.begin(), chunks.end());
    if (!writeBackupFile(staging, header, ordered, dest_path, error_out)) {
        return false;
    }
    struct stat st {};
    if (::lstat(dest_path.c_str(), &st) != 0) {
        return setError(error_out, "the backup file could not be inspected after writing");
    }
    bytes_out = static_cast<std::uint64_t>(st.st_size);
    result_out = result;
    return true;
}

bool HouseholdController::restoreFromBackupFile(
    const std::string& session_token, const std::string& file_path,
    const std::string& recovery_phrase, std::uint32_t min_allowed_epoch,
    const std::string& target_dir, RestoreResult& result_out, std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    BackupFileAdapter adapter;
    if (!adapter.open(file_path, error_out)) {
        return false;
    }
    return restoreFromStorageLocked(adapter, adapter.manifestCid(), adapter.recoveryWrapCids(),
                                    recovery_phrase, min_allowed_epoch, target_dir, result_out,
                                    error_out);
}

bool HouseholdController::prepareForVaultReplacement(std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    // The restored database numbers its events from an older point, so the saved
    // read position would skip new edits. Reading from the start again is safe:
    // events the store already holds are not sent twice.
    return store_ == nullptr || store_->setLastPulledSeq(0, &error_out);
}

bool HouseholdController::syncPullAndBroadcast(const std::string& session_token,
                                               SyncStats& stats_out, std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    if (!requireJoinedLocked(error_out)) {
        return false;
    }
    if (sync_engine_ == nullptr) {
        return setError(error_out, "no sync engine is attached");
    }
    return sync_engine_->pullAndBroadcastLocalChanges(stats_out, error_out);
}

bool HouseholdController::syncInitiateCatchup(const std::string& session_token,
                                              std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    if (!requireJoinedLocked(error_out)) {
        return false;
    }
    if (sync_engine_ == nullptr) {
        return setError(error_out, "no sync engine is attached");
    }
    // The LAN bearer has no store, so a device that was away learns the latest
    // backup location from this re-published pointer. A failure here must not
    // block the catch-up itself.
    std::string republish_error;
    (void)republishOwnBackupPointerLocked(republish_error);
    return sync_engine_->initiateCatchup(error_out);
}

bool HouseholdController::syncPollIncoming(const std::string& session_token,
                                           std::size_t& frames_delivered_out,
                                           std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    frames_delivered_out = 0;
    // Background polling must not count as user activity: otherwise a host that
    // polls every few seconds would defeat the idle lock entirely.
    if (!validateSessionLocked(session_token, error_out, false)) {
        return false;
    }
    if (!requireJoinedLocked(error_out)) {
        return false;
    }
    if (transport_ == nullptr) {
        return setError(error_out, "no messaging transport is configured");
    }
    std::string error;
    frames_delivered_out = transport_->pollIncoming(&error);
    if (!error.empty()) {
        error_out = error;
    }
    return true;
}

bool HouseholdController::syncCompact(const std::string& session_token, std::size_t& removed_out,
                                      std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    removed_out = 0;
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    if (!requireJoinedLocked(error_out)) {
        return false;
    }
    if (sync_engine_ == nullptr) {
        return setError(error_out, "no sync engine is attached");
    }
    return sync_engine_->compactStoreWithEngine(&removed_out, error_out);
}

bool HouseholdController::getRecoveryWrapCids(const std::string& session_token,
                                              std::map<std::uint32_t, std::string>& out,
                                              std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    out.clear();
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    out = recovery_wrap_cids_;
    return true;
}

bool HouseholdController::latestBackupJson(const std::string& session_token,
                                           std::string& json_out, std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    json_out.clear();
    // The view also calls this when a peer's newer backup arrives, which is not
    // user activity: it must never refresh the idle timer.
    if (!validateSessionLocked(session_token, error_out, false)) {
        return false;
    }
    const bool available = !latest_backup_.manifest_cid.empty() &&
                           !latest_backup_.recovery_wrap_cid.empty() &&
                           latest_backup_.epoch != 0;
    if (!available) {
        json_out = "{\"ok\":true,\"available\":false}";
        return true;
    }
    long long age_ms = -1;
    const std::uint64_t now = wallClockMs();
    if (latest_backup_.timestamp_ms != 0 && now >= latest_backup_.timestamp_ms) {
        age_ms = static_cast<long long>(now - latest_backup_.timestamp_ms);
    }
    const bool from_this_device = !latest_backup_.from_device_id.empty() &&
                                  latest_backup_.from_device_id == identity_.deviceIdHex();
    json_out = "{\"ok\":true,\"available\":true,\"manifest_cid\":\"";
    json_out += latest_backup_.manifest_cid;
    json_out += "\",\"recovery_wrap_cid\":\"";
    json_out += latest_backup_.recovery_wrap_cid;
    json_out += "\",\"epoch\":";
    json_out += std::to_string(latest_backup_.epoch);
    json_out += ",\"age_ms\":";
    json_out += std::to_string(age_ms);
    json_out += ",\"from_this_device\":";
    json_out += boolJson(from_this_device);
    json_out += "}";
    return true;
}

// --------------------------------------------------- one-step pairing (A4) --

void HouseholdController::pairingInboxPush(const std::string& topic_hex,
                                           std::span<const std::uint8_t> frame) {
    std::lock_guard<std::mutex> guard(pairing_inbox_mu_);
    if (pairing_topic_hex_.empty() || topic_hex != pairing_topic_hex_) {
        return;
    }
    if (pairing_inbox_.size() >= kMaxPairingInboxFrames) {
        return;
    }
    pairing_inbox_.emplace_back(frame.begin(), frame.end());
}

void HouseholdController::subscribePairingLocked(const std::string& topic_hex) {
    if (transport_ == nullptr || topic_hex.empty()) {
        return;
    }
    std::weak_ptr<bool> guard = pairing_alive_;
    std::string topic = topic_hex;
    transport_->subscribe(topic_hex, [this, guard, topic](std::span<const std::uint8_t> wire) {
        if (guard.lock() == nullptr) {
            return;
        }
        pairingInboxPush(topic, wire);
    });
}

void HouseholdController::publishPairingFramesLocked(
    const std::vector<std::vector<std::uint8_t>>& frames) {
    if (transport_ == nullptr || frames.empty()) {
        return;
    }
    std::string topic;
    {
        std::lock_guard<std::mutex> guard(pairing_inbox_mu_);
        topic = pairing_topic_hex_;
    }
    if (topic.empty()) {
        return;
    }
    for (const std::vector<std::uint8_t>& frame : frames) {
        std::string publish_error;
        (void)transport_->publish(topic, frame, publish_error);
    }
}

void HouseholdController::cancelPairingLocked(std::uint8_t abort_reason) {
    if (abort_reason != 0 && transport_ != nullptr &&
        (pairing_host_ != nullptr || pairing_joiner_ != nullptr)) {
        std::string topic;
        {
            std::lock_guard<std::mutex> guard(pairing_inbox_mu_);
            topic = pairing_topic_hex_;
        }
        std::vector<std::uint8_t> abort_wire;
        std::string abort_error;
        bool built = false;
        if (pairing_host_ != nullptr) {
            built = pairing_host_->buildAbort(abort_reason, abort_wire, abort_error);
        } else {
            built = pairing_joiner_->buildAbort(abort_reason, abort_wire, abort_error);
        }
        if (built && !topic.empty() && !abort_wire.empty()) {
            std::string publish_error;
            (void)transport_->publish(topic, abort_wire, publish_error);
        }
    }
    pairing_host_.reset();
    pairing_joiner_.reset();
    {
        std::lock_guard<std::mutex> guard(pairing_inbox_mu_);
        wipeString(pairing_topic_hex_);
        pairing_inbox_.clear();
    }
    wipeString(pairing_code_);
}

bool HouseholdController::drivePairingLocked(
    std::uint64_t now_ms, std::vector<std::vector<std::uint8_t>>& out_frames) {
    if (pairing_host_ == nullptr && pairing_joiner_ == nullptr) {
        return true;
    }

    std::deque<std::vector<std::uint8_t>> inbox;
    {
        std::lock_guard<std::mutex> guard(pairing_inbox_mu_);
        inbox.swap(pairing_inbox_);
    }
    for (const std::vector<std::uint8_t>& frame : inbox) {
        std::string frame_error;
        bool ok = false;
        if (pairing_host_ != nullptr) {
            ok = pairing_host_->handleInbound(frame, now_ms, out_frames, frame_error);
        } else {
            ok = pairing_joiner_->handleInbound(frame, now_ms, out_frames, frame_error);
        }
        if (!ok) {
            ++pair_frames_rejected_;
        }
    }

    std::string tick_error;
    if (pairing_host_ != nullptr) {
        (void)pairing_host_->tick(now_ms, out_frames, tick_error);
    } else if (pairing_joiner_ != nullptr) {
        (void)pairing_joiner_->tick(now_ms, out_frames, tick_error);
    }

    // Host: trust the joiner and send the signed KDP2 invite only once both the
    // host user and the joiner have confirmed.
    if (pairing_host_ != nullptr && pairing_host_->wantsInvite()) {
        const std::array<std::uint8_t, 32> j_ed = pairing_host_->joinerEd25519();
        const std::array<std::uint8_t, 32> j_x = pairing_host_->joinerX25519();
        const std::string j_ed_hex = toHex(j_ed);
        const std::string j_x_hex = toHex(j_x);
        const bool already_trusted = trusted_peers_.contains(j_ed);
        std::string error;
        std::string invite_hex;
        std::string sender_hex;
        bool trusted_now = false;
        if (!already_trusted) {
            if (!addTrustedPeerLocked(j_ed_hex, j_x_hex, error)) {
                std::string ignore;
                (void)pairing_host_->failInvite("Pairing could not be completed. Start again.",
                                                out_frames, ignore);
                return true;
            }
            trusted_now = true;
        }
        const auto rollback = [&]() {
            if (!trusted_now) {
                return;
            }
            trusted_peers_.remove(j_ed);
            std::string ignore;
            (void)sealStateLocked(ignore);
        };
        std::vector<std::uint8_t> invite;
        if (!createPairingInviteLocked(j_x_hex, invite_hex, sender_hex, error) ||
            !fromHex(invite_hex, invite) || invite.empty()) {
            rollback();
            std::string ignore;
            (void)pairing_host_->failInvite("Pairing could not be completed. Start again.",
                                            out_frames, ignore);
            return true;
        }
        const std::size_t max_invite =
            kMaxPairingFrameBytes - kPairingFramePrefixBytes - 4 - kPairingTagBytes;
        if (invite.size() > max_invite) {
            rollback();
            std::string ignore;
            (void)pairing_host_->failInvite(
                "This household is too large for quick pairing. Use Manual pairing.", out_frames,
                ignore);
            return true;
        }
        std::string invite_error;
        (void)pairing_host_->provideInvite(invite, out_frames, invite_error);
    }

    // Joiner: adopt the invite once its own user confirmed.
    if (pairing_joiner_ != nullptr && pairing_joiner_->wantsAdopt()) {
        const std::string sender_hex = pairing_joiner_->expectedSenderEd25519Hex();
        const std::string invite_hex = pairing_joiner_->pendingInviteHex();
        std::string error;
        if (acceptPairingInviteLocked(sender_hex, invite_hex, error)) {
            std::string done_error;
            (void)pairing_joiner_->inviteAdopted(out_frames, done_error);
        } else {
            std::string fail_error;
            (void)pairing_joiner_->inviteFailed(error, out_frames, fail_error);
        }
    }

    if (pairing_host_ != nullptr && pairing_host_->takeCompletionFlag()) {
        ++pairings_completed_;
    }
    if (pairing_joiner_ != nullptr && pairing_joiner_->takeCompletionFlag()) {
        ++pairings_completed_;
    }
    return true;
}

bool HouseholdController::startPairingHost(const std::string& session_token,
                                           std::string& code_out, std::string& link_out,
                                           std::uint64_t& expires_in_s_out,
                                           std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    code_out.clear();
    link_out.clear();
    expires_in_s_out = 0;
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    if (!requireJoinedLocked(error_out)) {
        return false;
    }
    if (active_epoch_ == 0) {
        return setError(error_out, "this device has no active household key");
    }
    if (transport_ == nullptr) {
        return setError(error_out, "no messaging transport is configured");
    }
    cancelPairingLocked(static_cast<std::uint8_t>(PairingAbortReason::Cancelled));

    std::array<std::uint8_t, kPairingCodeBytes> code8{};
    std::string display;
    std::string link;
    std::string error;
    if (!generatePairingCode(code8, display, link, &error)) {
        return setError(error_out, "failed to create a pairing code: " + error);
    }
    auto session = std::make_unique<PairingHostSession>();
    if (!session->init(code8, identity_, steadyNowMs(), &error)) {
        return setError(error_out, "failed to start pairing: " + error);
    }
    session->setIsRevokedFn([this](const std::array<std::uint8_t, 32>& pub) {
        return trusted_peers_.contains(pub) && !trusted_peers_.isCurrentlyActive(pub);
    });
    pairing_host_ = std::move(session);
    pairing_code_ = display;
    {
        std::lock_guard<std::mutex> inbox_guard(pairing_inbox_mu_);
        pairing_topic_hex_ = pairing_host_->topicHex();
        pairing_inbox_.clear();
    }
    subscribePairingLocked(pairing_topic_hex_);
    code_out = display;
    link_out = link;
    expires_in_s_out = pairing_host_->expiresInS(steadyNowMs());
    return true;
}

bool HouseholdController::joinPairingByCode(const std::string& session_token,
                                            const std::string& code_input,
                                            std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    if (joined_) {
        return setError(error_out, "This device is already in a household.");
    }
    if (transport_ == nullptr) {
        return setError(error_out, "no messaging transport is configured");
    }
    std::array<std::uint8_t, kPairingCodeBytes> code8{};
    if (!parsePairingCode(code_input, code8, &error_out)) {
        return false;
    }
    cancelPairingLocked(static_cast<std::uint8_t>(PairingAbortReason::Cancelled));

    auto session = std::make_unique<PairingJoinerSession>();
    std::vector<std::vector<std::uint8_t>> hello;
    std::string error;
    if (!session->init(code8, identity_, steadyNowMs(), hello, &error)) {
        return setError(error_out, "failed to start pairing: " + error);
    }
    pairing_joiner_ = std::move(session);
    {
        std::lock_guard<std::mutex> inbox_guard(pairing_inbox_mu_);
        pairing_topic_hex_ = pairing_joiner_->topicHex();
        pairing_inbox_.clear();
    }
    subscribePairingLocked(pairing_topic_hex_);
    publishPairingFramesLocked(hello);
    return true;
}

bool HouseholdController::confirmPairingSas(const std::string& session_token, bool match,
                                            std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    if (pairing_host_ == nullptr && pairing_joiner_ == nullptr) {
        return setError(error_out, "no pairing session is active");
    }
    const std::uint64_t now = steadyNowMs();
    std::vector<std::vector<std::uint8_t>> frames;
    std::string error;
    if (pairing_host_ != nullptr) {
        if (!pairing_host_->confirmUser(match, now, frames, error)) {
            return setError(error_out, error);
        }
    } else if (!pairing_joiner_->confirmUser(match, now, frames, error)) {
        return setError(error_out, error);
    }
    (void)drivePairingLocked(now, frames);
    publishPairingFramesLocked(frames);
    return true;
}

bool HouseholdController::cancelPairing(const std::string& session_token,
                                        std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    cancelPairingLocked(static_cast<std::uint8_t>(PairingAbortReason::Cancelled));
    return true;
}

bool HouseholdController::pairingStatus(const std::string& session_token, PairingStatus& out,
                                        std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    out = PairingStatus{};
    // A 1 s poll is background work: it must never refresh the idle timer.
    if (!validateSessionLocked(session_token, error_out, false)) {
        return false;
    }
    if (transport_ != nullptr) {
        std::string poll_error;
        (void)transport_->pollIncoming(&poll_error);
    }
    std::vector<std::vector<std::uint8_t>> frames;
    const std::uint64_t now = steadyNowMs();
    (void)drivePairingLocked(now, frames);
    publishPairingFramesLocked(frames);

    if (pairing_host_ != nullptr) {
        out.role = "host";
        out.state = pairingStateName(pairing_host_->state());
        if (pairing_host_->sasShown()) {
            out.sas = pairing_host_->sasText();
        }
        if (pairing_host_->state() == PairingState::WaitingForJoiner) {
            out.code = pairing_code_;
            out.expires_in_s = pairing_host_->expiresInS(now);
        }
        out.peer_device_id = pairing_host_->peerDeviceId();
        out.message = pairing_host_->failureMessage();
    } else if (pairing_joiner_ != nullptr) {
        out.role = "joiner";
        out.state = pairingStateName(pairing_joiner_->state());
        if (pairing_joiner_->sasShown()) {
            out.sas = pairing_joiner_->sasText();
        }
        out.message = pairing_joiner_->failureMessage();
    }
    return true;
}

bool HouseholdController::setTransportOnline(const std::string& session_token, bool online,
                                             std::string& error_out) {
    std::lock_guard<std::mutex> guard(mu_);
    if (!validateSessionLocked(session_token, error_out)) {
        return false;
    }
    if (shared_transport_ == nullptr) {
        return setError(error_out, "no built-in shared-dir transport is configured");
    }
    shared_transport_->setOnline(online);
    return true;
}

AutoSyncOutcome HouseholdController::autoSyncTick(SyncStats& stats_out,
                                                 bool& transport_available_out,
                                                 std::string& error_out) {
    transport_available_out = false;
    error_out.clear();
    std::lock_guard<std::mutex> guard(mu_);
    // Background work must never count as user activity: an idle session is
    // expired here (and its keys wiped) rather than refreshed, exactly as the
    // host's manual polling path already does.
    if (expireIfIdleLocked() || session_token_.empty()) {
        return AutoSyncOutcome::Locked;
    }
    if (!joined_) {
        return AutoSyncOutcome::NotJoined;
    }
    if (sync_engine_ == nullptr || transport_ == nullptr) {
        return AutoSyncOutcome::Unavailable;
    }

    transport_available_out = transport_->isOnline();
    std::string poll_error;
    const std::size_t polled_before = transport_->pollIncoming(&poll_error);

    // A device that has just joined stops polling `pairingStatus` as soon as it
    // is done. If the other device missed that answer it repeats the invite, and
    // only this worker is left to answer again (at most kPairingMaxDoneResends).
    if (pairing_joiner_ != nullptr) {
        std::vector<std::vector<std::uint8_t>> pairing_frames;
        (void)drivePairingLocked(steadyNowMs(), pairing_frames);
        publishPairingFramesLocked(pairing_frames);
    }

    // A frame whose apply stage failed transiently (the engine was unreachable)
    // is retried before `pullAndBroadcastLocalChanges`, which itself fails closed
    // while the engine is down. A fresh enqueue makes this pass eligible; the
    // 5 s pacing still bounds how often it runs.
    SyncStats retry_stats_before;
    std::string retry_error_before;
    const std::size_t retried_before =
        sync_engine_->retryPendingApplies(retry_stats_before, retry_error_before);

    SyncStats stats;
    if (!sync_engine_->pullAndBroadcastLocalChanges(stats, error_out)) {
        // A stopped engine is a normal state (the user has not started it yet,
        // or stopped it), not a sync failure: report it as such.
        if (supervisor_ != nullptr && !supervisor_->isRunning()) {
            error_out.clear();
            return AutoSyncOutcome::EngineStopped;
        }
        return AutoSyncOutcome::Error;
    }
    error_out.clear();
    const std::size_t polled_after = transport_->pollIncoming(&poll_error);

    // Frames that just arrived through the second poll may need a retry too; run
    // again so they do not wait a whole pacing interval longer than needed.
    SyncStats retry_stats_after;
    std::string retry_error_after;
    const std::size_t retried_after =
        sync_engine_->retryPendingApplies(retry_stats_after, retry_error_after);

    stats_out.pulled += stats.pulled;
    stats_out.broadcast += stats.broadcast;
    // The engine folds every frame it *handled* into `stats.received`; the poll
    // counts frames handed to the subscription. Folding both in keeps one
    // observable "inbound work" total for the background pass.
    stats_out.received += stats.received + retry_stats_before.received +
                          retry_stats_after.received + polled_before + polled_after;
    stats_out.applied += retried_before + retried_after + stats.applied;
    stats_out.skipped += stats.skipped + retry_stats_before.skipped + retry_stats_after.skipped;
    stats_out.rejected +=
        stats.rejected + retry_stats_before.rejected + retry_stats_after.rejected;
    stats_out.offloaded_blobs += stats.offloaded_blobs;
    stats_out.compacted += stats.compacted;
    return AutoSyncOutcome::Ran;
}

AutoSyncOutcome HouseholdController::autoSyncCatchup(std::string& error_out) {
    error_out.clear();
    std::lock_guard<std::mutex> guard(mu_);
    if (expireIfIdleLocked() || session_token_.empty()) {
        return AutoSyncOutcome::Locked;
    }
    if (!joined_) {
        return AutoSyncOutcome::NotJoined;
    }
    if (sync_engine_ == nullptr || transport_ == nullptr) {
        return AutoSyncOutcome::Unavailable;
    }
    // Re-publish this device's own pointer so a peer that missed the original
    // frame learns the latest backup location on this catch-up.
    std::string republish_error;
    (void)republishOwnBackupPointerLocked(republish_error);
    if (!sync_engine_->initiateCatchup(error_out)) {
        return AutoSyncOutcome::Error;
    }
    return AutoSyncOutcome::Ran;
}

void HouseholdController::noteBrowserUse(std::uint64_t idle_ms) {
    std::lock_guard<std::mutex> guard(mu_);
    if (expireIfIdleLocked() || session_token_.empty()) {
        return;
    }
    const std::uint64_t now = nowMsLocked();
    if (idle_ms > now || now - idle_ms <= last_activity_ms_) {
        return;
    }
    last_activity_ms_ = now - idle_ms;
    std::lock_guard<std::mutex> token_guard(token_mu_);
    fast_last_activity_ms_ = last_activity_ms_;
}

AutoSyncOutcome HouseholdController::fileSyncReady(std::string& lan_topic_out,
                                                   std::string& own_pub_hex_out,
                                                   std::uint64_t& session_gen_out) {
    lan_topic_out.clear();
    own_pub_hex_out.clear();
    session_gen_out = 0;
    std::lock_guard<std::mutex> guard(mu_);
    if (expireIfIdleLocked() || session_token_.empty()) {
        return AutoSyncOutcome::Locked;
    }
    if (!joined_) {
        return AutoSyncOutcome::NotJoined;
    }
    if (supervisor_ == nullptr || !supervisor_->isRunning()) {
        return AutoSyncOutcome::EngineStopped;
    }
    const std::string topic = formatFileSyncLanTopic(topic_id_hex_);
    if (topic.empty()) {
        return AutoSyncOutcome::Unavailable;
    }
    lan_topic_out = topic;
    own_pub_hex_out = toHex(std::span<const std::uint8_t>(
        identity_.ed25519PublicKey().data(), identity_.ed25519PublicKey().size()));
    {
        std::lock_guard<std::mutex> token_guard(token_mu_);
        session_gen_out = fast_session_gen_;
    }
    return AutoSyncOutcome::Ran;
}

bool HouseholdController::sealFileFrame(
    std::uint64_t session_gen,
    const std::array<std::uint8_t, kFileRequestIdBytes>& request_id,
    std::span<const std::uint8_t> plaintext, std::vector<std::uint8_t>& wire_out,
    std::string& error_out) {
    wire_out.clear();
    error_out.clear();
    std::lock_guard<std::mutex> guard(mu_);
    if (expireIfIdleLocked() || session_token_.empty()) {
        return setError(error_out, "no unlocked session");
    }
    std::uint64_t current_gen = 0;
    {
        std::lock_guard<std::mutex> token_guard(token_mu_);
        current_gen = fast_session_gen_;
    }
    if (session_gen == 0 || current_gen != session_gen) {
        return setError(error_out, "session generation changed");
    }
    if (!joined_ || active_epoch_ == 0) {
        return setError(error_out, "this device has not joined a household");
    }
    const EpochKey* epoch_key = keyring_.find(active_epoch_);
    if (epoch_key == nullptr) {
        return setError(error_out, "the active epoch key is not held");
    }
    if (plaintext.empty() || plaintext.size() > kMaxPaddedPlaintextBytes) {
        return setError(error_out, "file frame plaintext size is out of range");
    }
    const std::uint8_t raw_type = plaintext[0];
    if (raw_type < static_cast<std::uint8_t>(FileFrameType::Want) ||
        raw_type > static_cast<std::uint8_t>(FileFrameType::Piece)) {
        return setError(error_out, "file frame type is out of range");
    }
    const FileFrameType type = static_cast<FileFrameType>(raw_type);
    std::size_t padded_size = 0;
    if (!filePaddedPlaintextSize(plaintext.size(), type, padded_size)) {
        return setError(error_out, "file frame exceeds the maximum wire size");
    }
    SubKey file_key;
    std::string derive_error;
    if (!deriveFileSubKey(*epoch_key, file_key, &derive_error)) {
        return setError(error_out, derive_error);
    }
    const std::string aad = "kindesk:files:" + topic_id_hex_ + ":" +
                            toHex(std::span<const std::uint8_t>(request_id.data(),
                                                                request_id.size()));
    std::vector<std::uint8_t> sealed;
    std::string seal_error;
    if (!sealEnvelope(file_key, EnvelopeKind::FilePiece, plaintext, padded_size, aad, sealed,
                      &seal_error)) {
        return setError(error_out, seal_error);
    }
    std::string wire_error;
    if (!encodeFileWireFrame(identity_, topic_id_hex_, request_id, active_epoch_,
                             std::span<const std::uint8_t>(sealed.data(), sealed.size()),
                             wire_out, &wire_error)) {
        wire_out.clear();
        return setError(error_out, wire_error);
    }
    return true;
}

bool HouseholdController::openFileFrame(std::uint64_t session_gen,
                                        std::span<const std::uint8_t> wire,
                                        OpenedFileFrame& out, std::string& error_out) {
    out = OpenedFileFrame{};
    error_out.clear();
    std::lock_guard<std::mutex> guard(mu_);
    if (expireIfIdleLocked() || session_token_.empty()) {
        return setError(error_out, "no unlocked session");
    }
    std::uint64_t current_gen = 0;
    {
        std::lock_guard<std::mutex> token_guard(token_mu_);
        current_gen = fast_session_gen_;
    }
    if (session_gen == 0 || current_gen != session_gen) {
        return setError(error_out, "session generation changed");
    }
    if (!joined_ || active_epoch_ == 0) {
        return setError(error_out, "this device has not joined a household");
    }
    FileWireFrame wire_frame;
    std::string error;
    if (!parseFileWireFrame(wire, wire_frame, &error)) {
        return setError(error_out, error);
    }
    if (!trusted_peers_.isCurrentlyActive(wire_frame.sender_ed25519)) {
        return setError(error_out, "file frame signer is not a currently active trusted peer");
    }
    const std::uint32_t min_epoch = store_ ? store_->minAllowedEpoch() : 1;
    if (wire_frame.epoch < min_epoch) {
        return setError(error_out, "file frame epoch is below the minimum allowed epoch");
    }
    const EpochKey* epoch_key = keyring_.find(wire_frame.epoch);
    if (epoch_key == nullptr) {
        return setError(error_out, "this device does not hold the file frame's epoch key");
    }
    if (!verifyFileWireFrameSignature(topic_id_hex_, wire, wire_frame, &error)) {
        return setError(error_out, error);
    }
    SubKey file_key;
    if (!deriveFileSubKey(*epoch_key, file_key, &error)) {
        return setError(error_out, error);
    }
    const std::string aad = "kindesk:files:" + topic_id_hex_ + ":" +
                            toHex(std::span<const std::uint8_t>(wire_frame.request_id.data(),
                                                                wire_frame.request_id.size()));
    SecretBytes plaintext;
    if (!unsealEnvelope(file_key, EnvelopeKind::FilePiece, wire_frame.sealed_envelope, aad,
                        plaintext, &error)) {
        return setError(error_out, error);
    }
    if (!decodeFilePlaintext(plaintext.view(), out, &error)) {
        out = OpenedFileFrame{};
        return setError(error_out, error);
    }
    // Use the injected clock when a caller supplied one (tests and
    // deterministic hosts), otherwise the shared wall-clock used by RBSR/KDB1.
    const std::uint64_t now = config_.now_ms_fn ? nowMsLocked() : wallClockMs();
    const std::uint64_t skew = out.timestamp_ms > now ? out.timestamp_ms - now : now - out.timestamp_ms;
    if (skew > kRbsrMaxClockSkewMs) {
        out = OpenedFileFrame{};
        return setError(error_out, "file frame timestamp is outside the allowed clock skew");
    }
    if (!out.addressedTo(identity_.ed25519PublicKey())) {
        out = OpenedFileFrame{};
        return setError(error_out, "file frame is addressed to another device");
    }
    out.request_id = wire_frame.request_id;
    out.sender_ed25519 = wire_frame.sender_ed25519;
    out.epoch = wire_frame.epoch;
    return true;
}

SyncEngine* HouseholdController::syncEngineForTesting() {
    std::lock_guard<std::mutex> guard(mu_);
    expireIfIdleLocked();
    if (session_token_.empty()) {
        return nullptr;
    }
    return sync_engine_.get();
}

void HouseholdController::seedLatestBackupForTesting(const std::string& manifest_cid,
                                                    const std::string& recovery_wrap_cid,
                                                    std::uint32_t epoch,
                                                    std::uint64_t timestamp_ms,
                                                    const std::string& from_device_id) {
    std::lock_guard<std::mutex> guard(mu_);
    latest_backup_.manifest_cid = manifest_cid;
    latest_backup_.recovery_wrap_cid = recovery_wrap_cid;
    latest_backup_.epoch = epoch;
    latest_backup_.timestamp_ms = timestamp_ms;
    latest_backup_.from_device_id = from_device_id;
}

}  // namespace kindesk
