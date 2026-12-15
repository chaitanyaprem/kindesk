#include "sync_store.hpp"

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <iterator>
#include <optional>
#include <set>
#include <utility>

#include <dirent.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#include "secret_wipe.hpp"

namespace kindesk {
namespace {

constexpr char kRbsrDomain[] = "kindesk:rbsr:v1:";
constexpr char kRbsrFieldSeparator = '\x1f';
constexpr std::size_t kHexDigestBytes = 64;
constexpr char kFrameSuffix[] = ".kds1";
constexpr char kKeyUpdateFilePrefix[] = "kdk_";
constexpr char kKeyUpdateFileSuffix[] = ".kdk1";
constexpr std::size_t kKeyUpdateDeviceIdHexBytes = 16;
constexpr char kStateFileName[] = "state.bin";

constexpr char kStateMagic[4] = {'K', 'D', 'S', 'N'};
/// Version 1 had no purged-id section; version 2 adds one after the cursor.
constexpr std::uint8_t kStateVersionV1 = 0x01;
constexpr std::uint8_t kStateVersion = 0x02;
/// `magic(4) + version(1) + reserved(3) + seq(8) + epoch(4)` — the signed prefix.
constexpr std::size_t kStatePrefixBytes = 4 + 1 + 3 + 8 + 4;
constexpr std::size_t kStatePurgedCountBytes = 4;
constexpr std::size_t kStateDigestBytes = 32;
constexpr std::size_t kStateV1FileBytes = kStatePrefixBytes + kStateDigestBytes;
/// Upper bound on persisted purged ids, so `state.bin` stays bounded and the
/// length arithmetic stays far from overflow.
constexpr std::size_t kMaxPurgedEventIds = 65536;
constexpr std::size_t kMaxStateFileBytes = kStatePrefixBytes + kStatePurgedCountBytes +
                                           kMaxPurgedEventIds * (2 + kMaxEventIdBytes) +
                                           kStateDigestBytes;
constexpr char kTempSuffix[] = ".tmp";

bool failWith(std::string* error_out, const std::string& message) {
    if (error_out != nullptr) {
        *error_out = message;
    }
    return false;
}

std::string errnoText(const std::string& what) {
    return what + ": " + std::strerror(errno);
}

bool isLowerHex(const std::string& value, std::size_t expected_size) {
    if (value.size() != expected_size) {
        return false;
    }
    return std::all_of(value.begin(), value.end(), [](char c) {
        return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
    });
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

std::uint32_t readBe32(std::span<const std::uint8_t> data, std::size_t offset) {
    return (static_cast<std::uint32_t>(data[offset]) << 24) |
           (static_cast<std::uint32_t>(data[offset + 1]) << 16) |
           (static_cast<std::uint32_t>(data[offset + 2]) << 8) |
           static_cast<std::uint32_t>(data[offset + 3]);
}

std::uint16_t readBe16(std::span<const std::uint8_t> data, std::size_t offset) {
    return static_cast<std::uint16_t>((static_cast<std::uint16_t>(data[offset]) << 8) |
                                      static_cast<std::uint16_t>(data[offset + 1]));
}

/// Flushes a directory entry so a `rename`/`unlink` survives a crash.
///
/// `rename()` is atomic with respect to *content*, but the directory entry
/// itself is only durable after the parent directory is synced.
bool fsyncDirectory(const std::string& dir_path, std::string* error_out) {
    const int fd = ::open(dir_path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return failWith(error_out, errnoText("open " + dir_path));
    }
    const bool ok = ::fsync(fd) == 0;
    const std::string message = ok ? std::string() : errnoText("fsync " + dir_path);
    ::close(fd);
    if (!ok) {
        return failWith(error_out, message);
    }
    return true;
}

std::string parentDirectoryOf(const std::string& path) {
    const std::size_t slash = path.find_last_of('/');
    if (slash == std::string::npos) {
        return ".";
    }
    return slash == 0 ? "/" : path.substr(0, slash);
}

std::uint64_t readBe64(std::span<const std::uint8_t> data, std::size_t offset) {
    std::uint64_t value = 0;
    for (std::size_t i = 0; i < 8; ++i) {
        value = (value << 8) | static_cast<std::uint64_t>(data[offset + i]);
    }
    return value;
}

std::span<const std::uint8_t> asBytes(const std::string& text) {
    return std::span<const std::uint8_t>(reinterpret_cast<const std::uint8_t*>(text.data()),
                                         text.size());
}

std::span<const std::uint8_t> asBytes(const std::vector<std::uint8_t>& data) {
    return std::span<const std::uint8_t>(data.data(), data.size());
}

/// Creates `path` as 0700, or adopts an existing private directory.
///
/// A pre-existing directory is never chmodded: it is accepted only when it is a
/// real directory (never a symlink), owned by this user, and not group- or
/// world-accessible. Same fail-closed rule as the supervisor's vault root.
bool ensurePrivateDir(const std::string& path, std::string* error_out) {
    if (path.empty()) {
        return failWith(error_out, "sealed-event directory path is empty");
    }
    if (::mkdir(path.c_str(), 0700) == 0) {
        return true;
    }
    if (errno != EEXIST) {
        return failWith(error_out, errnoText("mkdir " + path));
    }
    const int fd = ::open(path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return failWith(error_out, errnoText("open " + path));
    }
    struct stat st {};
    const bool stat_ok = ::fstat(fd, &st) == 0;
    ::close(fd);
    if (!stat_ok) {
        return failWith(error_out, errnoText("fstat " + path));
    }
    if (!S_ISDIR(st.st_mode)) {
        return failWith(error_out, "not a directory: " + path);
    }
    if (st.st_uid != ::geteuid()) {
        return failWith(error_out, "refusing a sealed-event directory owned by another user: " +
                                       path);
    }
    if ((st.st_mode & (S_IRWXG | S_IRWXO)) != 0) {
        return failWith(error_out,
                        "refusing a group- or world-accessible sealed-event directory: " + path);
    }
    return true;
}

/// Reads a whole file, refusing symlinks and anything larger than `max_bytes`.
bool readPrivateFile(const std::string& path, std::size_t max_bytes,
                     std::vector<std::uint8_t>& out, std::string* error_out) {
    out.clear();
    const int fd = ::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return failWith(error_out, errnoText("open " + path));
    }
    struct stat st {};
    if (::fstat(fd, &st) != 0) {
        const std::string message = errnoText("fstat " + path);
        ::close(fd);
        return failWith(error_out, message);
    }
    if (!S_ISREG(st.st_mode)) {
        ::close(fd);
        return failWith(error_out, "not a regular file: " + path);
    }
    if (static_cast<std::uint64_t>(st.st_size) > static_cast<std::uint64_t>(max_bytes)) {
        ::close(fd);
        return failWith(error_out, "file exceeds the sealed-event size cap: " + path);
    }
    out.resize(static_cast<std::size_t>(st.st_size));
    std::size_t read_total = 0;
    while (read_total < out.size()) {
        const ssize_t n = ::read(fd, out.data() + read_total, out.size() - read_total);
        if (n > 0) {
            read_total += static_cast<std::size_t>(n);
            continue;
        }
        if (n == 0) {
            break;
        }
        if (errno == EINTR) {
            continue;
        }
        const std::string message = errnoText("read " + path);
        ::close(fd);
        return failWith(error_out, message);
    }
    ::close(fd);
    out.resize(read_total);
    return true;
}

/// Writes `bytes` to `path` atomically: a fresh 0600 temp file, `fsync`, then
/// `rename`. A reader never sees a half-written sealed frame.
bool writePrivateFileAtomic(const std::string& path, std::span<const std::uint8_t> bytes,
                            std::string* error_out) {
    const std::string tmp_path = path + ".tmp";
    ::unlink(tmp_path.c_str());
    const int fd = ::open(tmp_path.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC,
                          0600);
    if (fd < 0) {
        return failWith(error_out, errnoText("open " + tmp_path));
    }
    bool ok = true;
    std::string failure;
    std::size_t written = 0;
    while (written < bytes.size()) {
        const ssize_t n = ::write(fd, bytes.data() + written, bytes.size() - written);
        if (n > 0) {
            written += static_cast<std::size_t>(n);
            continue;
        }
        if (n < 0 && errno == EINTR) {
            continue;
        }
        ok = false;
        failure = n == 0 ? "write " + tmp_path + " wrote 0 bytes"
                         : errnoText("write " + tmp_path);
        break;
    }
    if (ok && ::fchmod(fd, 0600) != 0) {
        ok = false;
        failure = errnoText("fchmod " + tmp_path);
    }
    if (ok && ::fsync(fd) != 0) {
        ok = false;
        failure = errnoText("fsync " + tmp_path);
    }
    if (::close(fd) != 0 && ok) {
        ok = false;
        failure = errnoText("close " + tmp_path);
    }
    if (ok && ::rename(tmp_path.c_str(), path.c_str()) != 0) {
        ok = false;
        failure = errnoText("rename " + tmp_path);
    }
    if (ok) {
        // The rename is only durable once the directory entry itself is synced.
        std::string directory_error;
        if (!fsyncDirectory(parentDirectoryOf(path), &directory_error)) {
            ok = false;
            failure = directory_error;
        }
    }
    if (!ok) {
        ::unlink(tmp_path.c_str());
        return failWith(error_out, failure);
    }
    return true;
}

bool endsWith(const std::string& value, const std::string& suffix) {
    return value.size() >= suffix.size() &&
           value.compare(value.size() - suffix.size(), suffix.size(), suffix) == 0;
}

/// Sweeps the `*.tmp` files a killed write left behind.
///
/// A half-written temp file is never valid state, and leaving it there would
/// make a later `O_EXCL` create of the same name fail forever.
bool removeStaleTempFiles(const std::string& dir_path, std::string* error_out) {
    DIR* dir = ::opendir(dir_path.c_str());
    if (dir == nullptr) {
        return failWith(error_out, errnoText("opendir " + dir_path));
    }
    std::vector<std::string> stale;
    while (true) {
        errno = 0;
        const dirent* entry = ::readdir(dir);
        if (entry == nullptr) {
            if (errno != 0) {
                const std::string message = errnoText("readdir " + dir_path);
                ::closedir(dir);
                return failWith(error_out, message);
            }
            break;
        }
        const std::string name(entry->d_name);
        if (endsWith(name, kTempSuffix)) {
            stale.push_back(std::move(name));
        }
    }
    ::closedir(dir);

    bool removed_any = false;
    for (const std::string& name : stale) {
        if (::unlink((dir_path + "/" + name).c_str()) != 0 && errno != ENOENT) {
            return failWith(error_out, errnoText("unlink stale temp file " + name));
        }
        removed_any = true;
    }
    if (removed_any) {
        std::string directory_error;
        if (!fsyncDirectory(dir_path, &directory_error)) {
            return failWith(error_out, directory_error);
        }
    }
    return true;
}

}  // namespace

RbsrFingerprint rbsrItemFingerprint(const RbsrKey& key) {
    std::vector<std::uint8_t> buffer;
    buffer.reserve(sizeof(kRbsrDomain) - 1 + key.hlc.size() + 1 + key.event_id.size());
    const std::string domain_text(kRbsrDomain, sizeof(kRbsrDomain) - 1);
    const std::span<const std::uint8_t> domain = asBytes(domain_text);
    buffer.insert(buffer.end(), domain.begin(), domain.end());
    const std::span<const std::uint8_t> hlc = asBytes(key.hlc);
    buffer.insert(buffer.end(), hlc.begin(), hlc.end());
    buffer.push_back(static_cast<std::uint8_t>(kRbsrFieldSeparator));
    const std::span<const std::uint8_t> event_id = asBytes(key.event_id);
    buffer.insert(buffer.end(), event_id.begin(), event_id.end());

    const std::array<std::uint8_t, 32> digest = sha256(buffer);
    RbsrFingerprint fp{};
    std::copy(digest.begin(), digest.begin() + fp.size(), fp.begin());
    return fp;
}

// --------------------------------------------------------------- lifecycle --

bool SealedEventStore::open(const std::string& dir_path, std::string* error_out) {
    if (!dir_path_.empty()) {
        return failWith(error_out, "sealed-event store is already open");
    }
    if (!ensurePrivateDir(dir_path, error_out)) {
        return false;
    }
    dir_path_ = dir_path;
    if (!removeStaleTempFiles(dir_path, error_out)) {
        dir_path_.clear();
        return false;
    }
    if (!loadState(error_out)) {
        dir_path_.clear();
        return false;
    }
    if (!loadFrames(error_out)) {
        dir_path_.clear();
        return false;
    }
    if (!loadKeyUpdates(error_out)) {
        dir_path_.clear();
        return false;
    }
    return true;
}

bool SealedEventStore::loadState(std::string* error_out) {
    const std::string path = dir_path_ + "/" + kStateFileName;
    if (::access(path.c_str(), F_OK) != 0) {
        if (errno == ENOENT) {
            // A fresh directory simply has no cursor yet.
            return true;
        }
        return failWith(error_out, errnoText("access " + path));
    }
    std::vector<std::uint8_t> bytes;
    if (!readPrivateFile(path, kMaxStateFileBytes, bytes, error_out)) {
        return false;
    }
    if (bytes.size() < kStatePrefixBytes + kStateDigestBytes) {
        return failWith(error_out, "sealed-event state file has the wrong length");
    }
    if (std::memcmp(bytes.data(), kStateMagic, sizeof(kStateMagic)) != 0) {
        return failWith(error_out, "sealed-event state file has the wrong magic");
    }
    const std::uint8_t version = bytes[sizeof(kStateMagic)];
    if (version != kStateVersion && version != kStateVersionV1) {
        return failWith(error_out, "sealed-event state file has an unsupported version");
    }
    if (version == kStateVersionV1 && bytes.size() != kStateV1FileBytes) {
        return failWith(error_out, "sealed-event state file has the wrong length");
    }

    const std::size_t signed_bytes = bytes.size() - kStateDigestBytes;
    const std::array<std::uint8_t, 32> digest =
        sha256(std::span<const std::uint8_t>(bytes.data(), signed_bytes));
    if (std::memcmp(digest.data(), bytes.data() + signed_bytes, kStateDigestBytes) != 0) {
        return failWith(error_out, "sealed-event state file failed its integrity check");
    }
    const std::uint64_t raw_seq = readBe64(bytes, 4 + 1 + 3);
    const std::uint32_t epoch = readBe32(bytes, 4 + 1 + 3 + 8);
    if (raw_seq > static_cast<std::uint64_t>(INT64_MAX) || epoch == 0) {
        return failWith(error_out, "sealed-event state file carries an out-of-range value");
    }
    last_pulled_seq_ = static_cast<std::int64_t>(raw_seq);
    min_allowed_epoch_ = epoch;

    if (version == kStateVersionV1) {
        return true;
    }

    std::size_t offset = kStatePrefixBytes;
    if (signed_bytes - offset < kStatePurgedCountBytes) {
        return failWith(error_out, "sealed-event state file is missing its purged-id section");
    }
    const std::uint32_t purged_count = readBe32(bytes, offset);
    offset += kStatePurgedCountBytes;
    if (purged_count > kMaxPurgedEventIds) {
        return failWith(error_out, "sealed-event state file declares too many purged ids");
    }
    std::unordered_set<std::string> purged;
    purged.reserve(purged_count);
    for (std::uint32_t i = 0; i < purged_count; ++i) {
        if (signed_bytes - offset < 2) {
            return failWith(error_out, "sealed-event purged-id section is truncated");
        }
        const std::uint16_t length = readBe16(bytes, offset);
        offset += 2;
        if (length == 0 || length > kMaxEventIdBytes || signed_bytes - offset < length) {
            return failWith(error_out, "sealed-event purged-id section is malformed");
        }
        purged.emplace(reinterpret_cast<const char*>(bytes.data() + offset), length);
        offset += length;
    }
    if (offset != signed_bytes) {
        return failWith(error_out, "sealed-event state file has trailing bytes");
    }
    purged_event_ids_ = std::move(purged);
    return true;
}

bool SealedEventStore::loadFrames(std::string* error_out) {
    DIR* dir = ::opendir(dir_path_.c_str());
    if (dir == nullptr) {
        return failWith(error_out, errnoText("opendir " + dir_path_));
    }
    std::vector<std::string> names;
    while (true) {
        errno = 0;
        const dirent* entry = ::readdir(dir);
        if (entry == nullptr) {
            if (errno != 0) {
                const std::string message = errnoText("readdir " + dir_path_);
                ::closedir(dir);
                return failWith(error_out, message);
            }
            break;
        }
        const std::string name(entry->d_name);
        if (endsWith(name, kFrameSuffix)) {
            names.push_back(name);
        }
    }
    ::closedir(dir);
    std::sort(names.begin(), names.end());

    for (const std::string& name : names) {
        const std::string stem = name.substr(0, name.size() - (sizeof(kFrameSuffix) - 1));
        if (!isLowerHex(stem, kHexDigestBytes)) {
            return failWith(error_out, "sealed-event directory holds a misnamed frame file");
        }
        const std::string path = dir_path_ + "/" + name;
        std::vector<std::uint8_t> bytes;
        if (!readPrivateFile(path, kMaxSealedEnvelopeBytes + 512, bytes, error_out)) {
            return false;
        }
        SignedSealedEvent ev;
        std::string parse_error;
        if (!parseSignedEventWire(bytes, ev, &parse_error)) {
            return failWith(error_out, "sealed frame " + name + " is invalid: " + parse_error);
        }
        // The filename is the opaque handle for the event id it holds; a frame
        // that does not hash back to its own name was planted or swapped.
        if (sha256Hex(asBytes(ev.event_id)) != stem) {
            return failWith(error_out, "sealed frame " + name + " does not match its event id");
        }
        if (ev.epoch == 0) {
            return failWith(error_out, "sealed frame " + name + " carries epoch 0");
        }
        if (isPurged(ev.event_id)) {
            // A frame file that outlived its own purge is dead weight; it must
            // never re-enter the index.
            ::unlink(path.c_str());
            continue;
        }
        if (key_by_event_id_.find(ev.event_id) != key_by_event_id_.end()) {
            return failWith(error_out, "sealed frame " + name + " duplicates an event id");
        }
        const RbsrKey key{ev.hlc, ev.event_id};
        by_key_.emplace(key, ev);
        key_by_event_id_.emplace(ev.event_id, key);
    }
    return true;
}

bool SealedEventStore::loadKeyUpdates(std::string* error_out) {
    DIR* dir = ::opendir(dir_path_.c_str());
    if (dir == nullptr) {
        return failWith(error_out, errnoText("opendir " + dir_path_));
    }
    std::vector<std::string> names;
    while (true) {
        errno = 0;
        const dirent* entry = ::readdir(dir);
        if (entry == nullptr) {
            if (errno != 0) {
                const std::string message = errnoText("readdir " + dir_path_);
                ::closedir(dir);
                return failWith(error_out, message);
            }
            break;
        }
        const std::string name(entry->d_name);
        if (endsWith(name, kKeyUpdateFileSuffix)) {
            names.push_back(name);
        }
    }
    ::closedir(dir);
    std::sort(names.begin(), names.end());

    for (const std::string& name : names) {
        const std::string path = dir_path_ + "/" + name;
        const std::size_t prefix_len = sizeof(kKeyUpdateFilePrefix) - 1;
        const std::size_t suffix_len = sizeof(kKeyUpdateFileSuffix) - 1;
        if (name.size() <= prefix_len + suffix_len ||
            name.compare(0, prefix_len, kKeyUpdateFilePrefix) != 0) {
            ::unlink(path.c_str());
            continue;
        }
        const std::string device_id =
            name.substr(prefix_len, name.size() - prefix_len - suffix_len);
        if (!isLowerHex(device_id, kKeyUpdateDeviceIdHexBytes)) {
            ::unlink(path.c_str());
            continue;
        }
        std::vector<std::uint8_t> bytes;
        std::string read_error;
        if (!readPrivateFile(path, kMaxKeyUpdateFrameBytes, bytes, &read_error)) {
            ::unlink(path.c_str());
            continue;
        }
        KeyUpdateFrame parsed;
        std::string parse_error;
        if (!parseKeyUpdateFrameWire(bytes, parsed, &parse_error) ||
            parsed.recipient_device_id != device_id) {
            ::unlink(path.c_str());
            continue;
        }
        key_updates_[device_id] = std::move(bytes);
    }
    return true;
}

std::string SealedEventStore::framePathFor(const std::string& event_id) const {
    return dir_path_ + "/" + sha256Hex(asBytes(event_id)) + kFrameSuffix;
}

std::string SealedEventStore::keyUpdatePathFor(const std::string& recipient_device_id) const {
    return dir_path_ + "/" + kKeyUpdateFilePrefix + recipient_device_id + kKeyUpdateFileSuffix;
}

bool SealedEventStore::persistFrame(const SignedSealedEvent& ev, std::string* error_out) {
    std::vector<std::uint8_t> wire;
    if (!buildSignedEventWire(ev, wire, error_out)) {
        return false;
    }
    return writePrivateFileAtomic(framePathFor(ev.event_id), wire, error_out);
}

bool SealedEventStore::persistState(std::string* error_out) const {
    if (dir_path_.empty()) {
        return true;
    }
    // Deterministic ordering: `unordered_set` iteration order is unspecified, so
    // the ids are sorted before they are written.
    std::vector<const std::string*> purged;
    purged.reserve(purged_event_ids_.size());
    for (const std::string& id : purged_event_ids_) {
        purged.push_back(&id);
    }
    std::sort(purged.begin(), purged.end(),
              [](const std::string* lhs, const std::string* rhs) { return *lhs < *rhs; });

    std::size_t payload_bytes = kStatePrefixBytes + kStatePurgedCountBytes + kStateDigestBytes;
    for (const std::string* id : purged) {
        payload_bytes += 2 + id->size();
    }

    std::vector<std::uint8_t> bytes;
    bytes.reserve(payload_bytes);
    const std::span<const std::uint8_t> magic(
        reinterpret_cast<const std::uint8_t*>(kStateMagic), sizeof(kStateMagic));
    bytes.insert(bytes.end(), magic.begin(), magic.end());
    bytes.push_back(kStateVersion);
    bytes.push_back(0);
    bytes.push_back(0);
    bytes.push_back(0);
    appendBe64(bytes, static_cast<std::uint64_t>(last_pulled_seq_));
    appendBe32(bytes, min_allowed_epoch_);
    appendBe32(bytes, static_cast<std::uint32_t>(purged.size()));
    for (const std::string* id : purged) {
        bytes.push_back(static_cast<std::uint8_t>((id->size() >> 8) & 0xff));
        bytes.push_back(static_cast<std::uint8_t>(id->size() & 0xff));
        bytes.insert(bytes.end(), id->begin(), id->end());
    }
    const std::array<std::uint8_t, 32> digest = sha256(asBytes(bytes));
    bytes.insert(bytes.end(), digest.begin(), digest.end());
    return writePrivateFileAtomic(dir_path_ + "/" + kStateFileName, bytes, error_out);
}

// ------------------------------------------------------------------ mutation --

bool SealedEventStore::put(const SignedSealedEvent& ev, std::string* error_out) {
    if (ev.event_id.empty() || ev.event_id.size() > kMaxEventIdBytes) {
        return failWith(error_out, "event id must be 1..128 bytes");
    }
    if (ev.hlc.empty() || ev.hlc.size() > kMaxHlcBytes) {
        return failWith(error_out, "hlc must be 1..128 bytes");
    }
    if (ev.epoch < min_allowed_epoch_) {
        return failWith(error_out, "event epoch is below this device's minimum allowed epoch");
    }
    // A purged id is dead for good: a stale peer replaying the pre-hard-delete
    // frame must not resurrect it into this index or back onto the wire.
    if (isPurged(ev.event_id)) {
        return true;
    }
    // Idempotent by event id: a retried `POST /sync/apply` must not duplicate.
    if (key_by_event_id_.find(ev.event_id) != key_by_event_id_.end()) {
        return true;
    }
    if (!dir_path_.empty() && !persistFrame(ev, error_out)) {
        return false;
    }
    const RbsrKey key{ev.hlc, ev.event_id};
    by_key_.emplace(key, ev);
    key_by_event_id_.emplace(ev.event_id, key);
    return true;
}

bool SealedEventStore::hasEventId(const std::string& event_id) const {
    return key_by_event_id_.find(event_id) != key_by_event_id_.end();
}

bool SealedEventStore::isPurged(const std::string& event_id) const {
    return purged_event_ids_.find(event_id) != purged_event_ids_.end();
}

bool SealedEventStore::markPurged(const std::string& event_id, std::string* error_out) {
    if (event_id.empty() || event_id.size() > kMaxEventIdBytes) {
        return failWith(error_out, "event id must be 1..128 bytes");
    }
    if (purged_event_ids_.find(event_id) != purged_event_ids_.end()) {
        return true;
    }
    if (purged_event_ids_.size() >= kMaxPurgedEventIds) {
        return failWith(error_out, "purged event id set is full");
    }
    purged_event_ids_.insert(event_id);
    if (!persistState(error_out)) {
        purged_event_ids_.erase(event_id);
        return false;
    }
    return true;
}

const SignedSealedEvent* SealedEventStore::findByEventId(const std::string& event_id) const {
    const auto found = key_by_event_id_.find(event_id);
    if (found == key_by_event_id_.end()) {
        return nullptr;
    }
    const auto entry = by_key_.find(found->second);
    return entry == by_key_.end() ? nullptr : &entry->second;
}

bool SealedEventStore::setLastPulledSeq(std::int64_t seq, std::string* error_out) {
    if (seq < 0) {
        return failWith(error_out, "last pulled seq must not be negative");
    }
    const std::int64_t previous = last_pulled_seq_;
    last_pulled_seq_ = seq;
    if (!persistState(error_out)) {
        last_pulled_seq_ = previous;
        return false;
    }
    return true;
}

bool SealedEventStore::setMinAllowedEpoch(std::uint32_t epoch, std::string* error_out) {
    if (epoch == 0) {
        return failWith(error_out, "minimum allowed epoch must be at least 1");
    }
    const std::uint32_t previous = min_allowed_epoch_;
    min_allowed_epoch_ = epoch;
    if (!persistState(error_out)) {
        min_allowed_epoch_ = previous;
        return false;
    }
    return true;
}

bool SealedEventStore::putKeyUpdate(const std::string& recipient_device_id,
                                    std::span<const std::uint8_t> wire, std::string* error_out) {
    if (!isLowerHex(recipient_device_id, kKeyUpdateDeviceIdHexBytes)) {
        return failWith(error_out,
                        "key update recipient device id must be 16 lowercase hex characters");
    }
    KeyUpdateFrame parsed;
    if (!parseKeyUpdateFrameWire(wire, parsed, error_out)) {
        return false;
    }
    if (parsed.recipient_device_id != recipient_device_id) {
        return failWith(error_out, "key update frame is addressed to a different recipient");
    }
    const auto existing = key_updates_.find(recipient_device_id);
    if (existing != key_updates_.end()) {
        KeyUpdateFrame existing_frame;
        std::string existing_error;
        if (!parseKeyUpdateFrameWire(existing->second, existing_frame, &existing_error)) {
            return failWith(error_out, "stored key update frame for recipient is corrupt");
        }
        if (existing_frame.target_epoch > parsed.target_epoch) {
            return failWith(error_out, "refusing to downgrade a stored key update frame");
        }
    }
    std::vector<std::uint8_t> copy(wire.begin(), wire.end());
    if (!dir_path_.empty() &&
        !writePrivateFileAtomic(keyUpdatePathFor(recipient_device_id), copy, error_out)) {
        return false;
    }
    key_updates_[recipient_device_id] = std::move(copy);
    return true;
}

const std::vector<std::uint8_t>* SealedEventStore::findKeyUpdate(
    const std::string& recipient_device_id) const {
    const auto found = key_updates_.find(recipient_device_id);
    return found == key_updates_.end() ? nullptr : &found->second;
}

bool SealedEventStore::removeKeyUpdate(const std::string& recipient_device_id,
                                       std::string* error_out) {
    if (!isLowerHex(recipient_device_id, kKeyUpdateDeviceIdHexBytes)) {
        return failWith(error_out,
                        "key update recipient device id must be 16 lowercase hex characters");
    }
    bool unlinked = false;
    if (!dir_path_.empty()) {
        const std::string path = keyUpdatePathFor(recipient_device_id);
        if (::unlink(path.c_str()) != 0 && errno != ENOENT) {
            return failWith(error_out, errnoText("unlink " + path));
        }
        unlinked = true;
    }
    key_updates_.erase(recipient_device_id);
    if (unlinked) {
        std::string directory_error;
        if (!fsyncDirectory(dir_path_, &directory_error) && error_out != nullptr) {
            *error_out = directory_error;
        }
    }
    return true;
}

std::size_t SealedEventStore::compactRetainingEventIds(
    const std::unordered_set<std::string>& live_ids, std::string* error_out) {
    std::vector<RbsrKey> doomed;
    for (const auto& entry : by_key_) {
        if (live_ids.find(entry.first.event_id) == live_ids.end()) {
            doomed.push_back(entry.first);
        }
    }
    if (doomed.empty()) {
        return 0;
    }

    // Crash-safe order: the purge is recorded in `state.bin` FIRST, and the
    // `.kds1` frame files are only unlinked once that write succeeded. The
    // reverse order could lose a frame file while the purge was never persisted,
    // so a restart would re-index nothing and a replayed frame would come back.
    std::vector<std::string> newly_purged;
    newly_purged.reserve(doomed.size());
    for (const RbsrKey& key : doomed) {
        if (purged_event_ids_.find(key.event_id) != purged_event_ids_.end()) {
            continue;
        }
        if (purged_event_ids_.size() + newly_purged.size() >= kMaxPurgedEventIds) {
            if (error_out != nullptr) {
                *error_out = "purged event id set is full";
            }
            return 0;
        }
        newly_purged.push_back(key.event_id);
    }
    for (const std::string& id : newly_purged) {
        purged_event_ids_.insert(id);
    }
    std::string state_error;
    if (!persistState(&state_error)) {
        for (const std::string& id : newly_purged) {
            purged_event_ids_.erase(id);
        }
        if (error_out != nullptr) {
            *error_out = state_error;
        }
        return 0;
    }

    std::size_t removed = 0;
    bool unlinked_any = false;
    for (const RbsrKey& key : doomed) {
        if (!dir_path_.empty()) {
            if (::unlink(framePathFor(key.event_id).c_str()) != 0 && errno != ENOENT) {
                if (error_out != nullptr && error_out->empty()) {
                    *error_out = errnoText("unlink sealed frame");
                }
                continue;
            }
            unlinked_any = true;
        }
        by_key_.erase(key);
        key_by_event_id_.erase(key.event_id);
        ++removed;
    }
    if (removed == 0) {
        return 0;
    }
    if (unlinked_any) {
        std::string directory_error;
        if (!fsyncDirectory(dir_path_, &directory_error) && error_out != nullptr &&
            error_out->empty()) {
            *error_out = directory_error;
        }
    }
    return removed;
}

// ---------------------------------------------------------------------- RBSR --

SealedEventStore::EntryMap::const_iterator SealedEventStore::rangeBegin(
    const RbsrKey* lower) const {
    return lower == nullptr ? by_key_.begin() : by_key_.lower_bound(*lower);
}

SealedEventStore::EntryMap::const_iterator SealedEventStore::rangeEnd(
    const RbsrKey* upper) const {
    return upper == nullptr ? by_key_.end() : by_key_.lower_bound(*upper);
}

RbsrRangeSummary SealedEventStore::summarizeRange(const RbsrKey* lower,
                                                  const RbsrKey* upper) const {
    RbsrRangeSummary summary;
    if (lower != nullptr) {
        summary.lower = *lower;
        summary.has_lower = true;
    }
    if (upper != nullptr) {
        summary.upper = *upper;
        summary.has_upper = true;
    }
    for (auto it = rangeBegin(lower), end = rangeEnd(upper); it != end; ++it) {
        ++summary.count;
        const RbsrFingerprint item = rbsrItemFingerprint(it->first);
        for (std::size_t i = 0; i < summary.fp.size(); ++i) {
            summary.fp[i] = static_cast<std::uint8_t>(summary.fp[i] ^ item[i]);
        }
    }
    return summary;
}

std::vector<RbsrKey> SealedEventStore::keysInRange(const RbsrKey* lower,
                                                   const RbsrKey* upper) const {
    std::vector<RbsrKey> keys;
    for (auto it = rangeBegin(lower), end = rangeEnd(upper); it != end; ++it) {
        keys.push_back(it->first);
    }
    return keys;
}

bool SealedEventStore::splitRange(const RbsrKey* lower, const RbsrKey* upper,
                                  RbsrKey& midpoint_out) const {
    auto it = rangeBegin(lower);
    const auto end = rangeEnd(upper);
    const std::size_t count = static_cast<std::size_t>(std::distance(it, end));
    if (count <= kRbsrLeafThreshold) {
        return false;
    }
    std::advance(it, static_cast<std::ptrdiff_t>(count / 2));
    midpoint_out = it->first;
    return true;
}

SealedEventStore::RbsrDiff SealedEventStore::reconcileStores(const SealedEventStore& a,
                                                             const SealedEventStore& b) {
    RbsrDiff diff;
    std::set<std::string> only_on_b;
    std::set<std::string> only_on_a;

    using Bound = std::optional<RbsrKey>;
    std::vector<std::pair<Bound, Bound>> pending;
    pending.emplace_back(Bound{}, Bound{});

    while (!pending.empty()) {
        const std::pair<Bound, Bound> range = pending.back();
        pending.pop_back();
        ++diff.round_trips;

        const RbsrKey* lower = range.first ? &*range.first : nullptr;
        const RbsrKey* upper = range.second ? &*range.second : nullptr;

        const RbsrRangeSummary summary_a = a.summarizeRange(lower, upper);
        const RbsrRangeSummary summary_b = b.summarizeRange(lower, upper);
        diff.messages_exchanged += 2;

        if (summary_a.count == summary_b.count && summary_a.fp == summary_b.fp) {
            continue;  // identical range: one fingerprint comparison was enough
        }

        RbsrKey midpoint{};
        const bool splittable = (summary_a.count > kRbsrLeafThreshold &&
                                 a.splitRange(lower, upper, midpoint)) ||
                                (summary_b.count > kRbsrLeafThreshold &&
                                 b.splitRange(lower, upper, midpoint));
        if (splittable) {
            // Both halves are strictly smaller on the splitting side, and the
            // midpoint is a real key inside the range, so neither child can
            // equal the parent.
            pending.emplace_back(Bound(midpoint), range.second);
            pending.emplace_back(range.first, Bound(midpoint));
            continue;
        }

        const std::vector<RbsrKey> keys_a = a.keysInRange(lower, upper);
        const std::vector<RbsrKey> keys_b = b.keysInRange(lower, upper);
        diff.messages_exchanged += 2;

        std::set<std::string> ids_a;
        std::set<std::string> ids_b;
        for (const RbsrKey& key : keys_a) {
            ids_a.insert(key.event_id);
        }
        for (const RbsrKey& key : keys_b) {
            ids_b.insert(key.event_id);
        }
        for (const std::string& id : ids_b) {
            if (ids_a.find(id) == ids_a.end()) {
                only_on_b.insert(id);
            }
        }
        for (const std::string& id : ids_a) {
            if (ids_b.find(id) == ids_b.end()) {
                only_on_a.insert(id);
            }
        }
    }

    diff.missing_on_a.assign(only_on_b.begin(), only_on_b.end());
    diff.missing_on_b.assign(only_on_a.begin(), only_on_a.end());
    return diff;
}

}  // namespace kindesk
