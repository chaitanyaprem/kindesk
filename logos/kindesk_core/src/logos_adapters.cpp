// Phase-4 Logos adapter seams for kindesk_core — implementations.
//
// See `logos_adapters.hpp` for the contract. Nothing here inspects a payload:
// every byte that crosses a seam is an opaque sealed `KDL1` / `KDS1` / `KDR1`
// frame. The only content-derived value this file computes is the content
// address (`"kdc1_" + sha256Hex(bytes)`) and the 16-hex digest prefix that
// disambiguates a spool filename.

#include "logos_adapters.hpp"

#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <deque>
#include <functional>
#include <memory>
#include <mutex>
#include <span>
#include <string>
#include <vector>

#include <dirent.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#include "crypto.hpp"
#include "file_frames.hpp"
#include "storage_adapter.hpp"
#include "sync_engine.hpp"

namespace kindesk {
namespace {

// ------------------------------------------------------------ helpers ------

/// The same sanity cap `LocalDirStorageAdapter` enforces, so a remote gateway
/// cannot make this process buffer (and hash) an unbounded blob.
constexpr std::size_t kMaxCallbackBlobBytes = 64u << 20;

bool failWith(std::string& error_out, const std::string& message) {
    error_out = message;
    return false;
}

std::string errnoText(const std::string& what) {
    return what + ": " + std::strerror(errno);
}

void appendError(std::string* error_out, const std::string& message) {
    if (error_out == nullptr) {
        return;
    }
    if (error_out->empty()) {
        *error_out = message;
        return;
    }
    *error_out += "; ";
    *error_out += message;
}

bool isLowercaseHex(const std::string& value) {
    for (const char c : value) {
        const bool hex = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
        if (!hex) {
            return false;
        }
    }
    return true;
}

/// Overwrites a buffer that may have held caller bytes before it is released.
void wipeAndClear(std::vector<std::uint8_t>& bytes) {
    if (!bytes.empty()) {
        wipeBytes(bytes.data(), bytes.size());
    }
    bytes.clear();
}

bool writeAll(int fd, const std::uint8_t* data, std::size_t size) {
    std::size_t written = 0;
    while (written < size) {
        const ssize_t n = ::write(fd, data + written, size - written);
        if (n > 0) {
            written += static_cast<std::size_t>(n);
            continue;
        }
        if (n < 0 && errno == EINTR) {
            continue;
        }
        return false;
    }
    return true;
}

/// Zero-pads `value` on the left so lexicographic order equals numeric order.
std::string zeroPad(const std::string& value, std::size_t width) {
    if (value.size() >= width) {
        return value;
    }
    return std::string(width - value.size(), '0') + value;
}

std::string joinPath(const std::string& dir, const std::string& name) {
    if (dir.empty()) {
        return name;
    }
    if (dir.back() == '/') {
        return dir + name;
    }
    return dir + "/" + name;
}

bool endsWith(const std::string& value, const std::string& suffix) {
    return value.size() >= suffix.size() &&
           value.compare(value.size() - suffix.size(), suffix.size(), suffix) == 0;
}

/// Ancestor components that are symlinks by platform design (macOS points
/// `/tmp` at `/private/tmp` and `/var` at `/private/var`). Every other symlinked
/// ancestor is refused, so a hostile parent directory cannot capture the spool.
bool isPlatformSymlinkRoot(const std::string& prefix) {
    return prefix == "/tmp" || prefix == "/var" || prefix == "/private/tmp" ||
           prefix == "/private/var" || prefix == "/var/tmp" || prefix == "/private/var/tmp";
}

/// Creates `path` as a 0700 directory, creating any missing parent as it goes.
///
/// Only the final component is forced to 0700 and refused when it is a symlink.
/// An ancestor is not ours to chmod — `/tmp` is not ours to harden — so an
/// existing ancestor is only required to be a directory; a symlinked ancestor
/// is refused unless it is one of the platform temp roots macOS ships
/// (`/tmp` → `/private/tmp`, `/var` → `/private/var`).
bool ensurePrivateDirTree(const std::string& path, std::string& error_out) {
    if (path.empty()) {
        return failWith(error_out, "refusing to use an empty directory path");
    }

    std::size_t index = 0;
    while (index <= path.size()) {
        const std::size_t slash = path.find('/', index);
        const bool is_last = slash == std::string::npos;
        const std::size_t end = is_last ? path.size() : slash;
        const std::string prefix = path.substr(0, end);
        index = is_last ? path.size() + 1 : slash + 1;
        if (prefix.empty()) {
            continue;  // leading '/' of an absolute path
        }
        if (is_last) {
            break;  // the leaf is handled below
        }

        struct stat st {};
        if (::lstat(prefix.c_str(), &st) == 0) {
            if (S_ISLNK(st.st_mode)) {
                if (!isPlatformSymlinkRoot(prefix)) {
                    return failWith(error_out, "refusing to follow a symlink: " + prefix);
                }
                struct stat resolved {};
                if (::stat(prefix.c_str(), &resolved) != 0 || !S_ISDIR(resolved.st_mode)) {
                    return failWith(error_out, "refusing to use a non-directory path: " + prefix);
                }
                continue;
            }
            if (!S_ISDIR(st.st_mode)) {
                return failWith(error_out, "refusing to use a non-directory path: " + prefix);
            }
            continue;
        }
        if (errno != ENOENT) {
            return failWith(error_out, errnoText("lstat " + prefix));
        }
        if (::mkdir(prefix.c_str(), 0700) != 0 && errno != EEXIST) {
            return failWith(error_out, errnoText("mkdir(0700) " + prefix));
        }
    }

    struct stat leaf {};
    if (::lstat(path.c_str(), &leaf) == 0) {
        if (S_ISLNK(leaf.st_mode)) {
            return failWith(error_out, "refusing to follow a symlink: " + path);
        }
        if (!S_ISDIR(leaf.st_mode)) {
            return failWith(error_out, "refusing to use a non-directory path: " + path);
        }
    } else {
        if (errno != ENOENT) {
            return failWith(error_out, errnoText("lstat " + path));
        }
        if (::mkdir(path.c_str(), 0700) != 0 && errno != EEXIST) {
            return failWith(error_out, errnoText("mkdir(0700) " + path));
        }
        if (::lstat(path.c_str(), &leaf) != 0) {
            return failWith(error_out, errnoText("lstat " + path));
        }
        if (S_ISLNK(leaf.st_mode) || !S_ISDIR(leaf.st_mode)) {
            return failWith(error_out, "refusing to use a non-directory path: " + path);
        }
    }
    if (::chmod(path.c_str(), 0700) != 0) {
        return failWith(error_out, errnoText("chmod(0700) " + path));
    }
    return true;
}

/// Creates a single 0700 directory below an existing parent, refusing symlinks.
bool ensurePrivateTopicDir(const std::string& path, std::string& error_out) {
    struct stat existing {};
    if (::lstat(path.c_str(), &existing) == 0) {
        if (S_ISLNK(existing.st_mode)) {
            return failWith(error_out, "refusing to follow a symlink: " + path);
        }
        if (!S_ISDIR(existing.st_mode)) {
            return failWith(error_out, "refusing to use a non-directory path: " + path);
        }
        if (::chmod(path.c_str(), 0700) != 0) {
            return failWith(error_out, errnoText("chmod(0700) " + path));
        }
        return true;
    }
    if (errno != ENOENT) {
        return failWith(error_out, errnoText("lstat " + path));
    }
    if (::mkdir(path.c_str(), 0700) != 0 && errno != EEXIST) {
        return failWith(error_out, errnoText("mkdir(0700) " + path));
    }
    struct stat created {};
    if (::lstat(path.c_str(), &created) != 0) {
        return failWith(error_out, errnoText("lstat " + path));
    }
    if (S_ISLNK(created.st_mode) || !S_ISDIR(created.st_mode)) {
        return failWith(error_out, "refusing to use a non-directory path: " + path);
    }
    if (::chmod(path.c_str(), 0700) != 0) {
        return failWith(error_out, errnoText("chmod(0700) " + path));
    }
    return true;
}

/// Opens `path` as a directory without following a symlink, then lists its
/// `.wire` entries. Returns false when the directory is unusable.
bool listWireFiles(const std::string& dir_path, std::vector<std::string>& names_out,
                   std::string& error_out) {
    names_out.clear();

    struct stat dir_st {};
    if (::lstat(dir_path.c_str(), &dir_st) != 0) {
        return failWith(error_out, errnoText("lstat " + dir_path));
    }
    if (S_ISLNK(dir_st.st_mode)) {
        return failWith(error_out, "refusing to follow a symlink: " + dir_path);
    }
    if (!S_ISDIR(dir_st.st_mode)) {
        return failWith(error_out, "refusing to scan a non-directory path: " + dir_path);
    }

    const int fd = ::open(dir_path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return failWith(error_out, errnoText("open " + dir_path));
    }
    DIR* dir = ::fdopendir(fd);
    if (dir == nullptr) {
        const std::string reason = errnoText("fdopendir " + dir_path);
        ::close(fd);
        return failWith(error_out, reason);
    }
    while (const dirent* entry = ::readdir(dir)) {
        const std::string name = entry->d_name;
        // Hidden entries are never frames: a spool file that starts with '.'
        // is a publisher's in-flight temp file (or a hostile plant) and must
        // not be delivered.
        if (name.empty() || name[0] == '.') {
            continue;
        }
        if (!endsWith(name, ".wire")) {
            continue;
        }
        names_out.push_back(name);
    }
    ::closedir(dir);

    std::sort(names_out.begin(), names_out.end());
    return true;
}

/// Reads a regular, non-symlinked frame file of at most `kMaxDeliveryMessageBytes`.
bool readWireFile(const std::string& path, std::vector<std::uint8_t>& bytes_out,
                  std::string& error_out) {
    bytes_out.clear();

    struct stat path_st {};
    if (::lstat(path.c_str(), &path_st) != 0) {
        return failWith(error_out, errnoText("lstat " + path));
    }
    if (S_ISLNK(path_st.st_mode)) {
        return failWith(error_out, "refusing to follow a symlink: " + path);
    }
    if (!S_ISREG(path_st.st_mode)) {
        return failWith(error_out, "refusing to read a non-regular file: " + path);
    }

    const int fd = ::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return failWith(error_out, errnoText("open " + path));
    }
    struct stat st {};
    if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode)) {
        ::close(fd);
        return failWith(error_out, "refusing to read a non-regular file: " + path);
    }
    if (st.st_size < 0 || static_cast<std::size_t>(st.st_size) > kMaxDeliveryMessageBytes) {
        ::close(fd);
        return failWith(error_out, "frame exceeds the delivery budget: " + path);
    }

    std::vector<std::uint8_t> bytes(static_cast<std::size_t>(st.st_size));
    std::size_t filled = 0;
    while (filled < bytes.size()) {
        const ssize_t n = ::read(fd, bytes.data() + filled, bytes.size() - filled);
        if (n > 0) {
            filled += static_cast<std::size_t>(n);
            continue;
        }
        if (n < 0 && errno == EINTR) {
            continue;
        }
        const std::string reason = errnoText("read " + path);
        ::close(fd);
        wipeAndClear(bytes);
        return failWith(error_out, reason);
    }
    ::close(fd);

    bytes_out = std::move(bytes);
    return true;
}

/// Reads a regular, non-symlinked staging file of at most `kMaxCallbackBlobBytes`.
bool readStagingFile(const std::string& path, std::vector<std::uint8_t>& bytes_out,
                     std::string& error_out) {
    bytes_out.clear();
    const int fd = ::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return failWith(error_out, errnoText("open staging file"));
    }
    struct stat st {};
    if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode)) {
        ::close(fd);
        return failWith(error_out, "staging file is not a regular file");
    }
    if (st.st_size <= 0 || static_cast<std::size_t>(st.st_size) > kMaxCallbackBlobBytes) {
        ::close(fd);
        return failWith(error_out, "staging file size is outside the accepted range");
    }
    std::vector<std::uint8_t> bytes(static_cast<std::size_t>(st.st_size));
    std::size_t filled = 0;
    while (filled < bytes.size()) {
        const ssize_t n = ::read(fd, bytes.data() + filled, bytes.size() - filled);
        if (n > 0) {
            filled += static_cast<std::size_t>(n);
            continue;
        }
        if (n == 0) {
            ::close(fd);
            wipeAndClear(bytes);
            return failWith(error_out, "staging file ended early");
        }
        if (errno == EINTR) {
            continue;
        }
        const std::string reason = errnoText("read staging file");
        ::close(fd);
        wipeAndClear(bytes);
        return failWith(error_out, reason);
    }
    ::close(fd);
    bytes_out = std::move(bytes);
    return true;
}

/// Unlinks a download staging file on every exit path.
struct StagingFileGuard {
    const std::string& path;
    ~StagingFileGuard() { ::unlink(path.c_str()); }
};

/// Removes any leftover `.dl-*.tmp` regular files from a local cache root.
/// Symlinks and non-regular files are never followed or touched.
void sweepDownloadStagingFiles(const std::string& root_dir) {
    const int fd = ::open(root_dir.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return;
    }
    DIR* dir = ::fdopendir(fd);
    if (dir == nullptr) {
        ::close(fd);
        return;
    }
    std::vector<std::string> names;
    while (const dirent* entry = ::readdir(dir)) {
        const std::string name = entry->d_name;
        if (name.rfind(".dl-", 0) == 0 && endsWith(name, ".tmp")) {
            names.push_back(name);
        }
    }
    ::closedir(dir);
    for (const std::string& name : names) {
        const std::string path = joinPath(root_dir, name);
        struct stat st {};
        if (::lstat(path.c_str(), &st) == 0 && S_ISREG(st.st_mode)) {
            ::unlink(path.c_str());
        }
    }
}

/// Splits `<timestamp>_<seq>_<peer_id>_<digest16>.wire` into its segments.
bool parseFrameName(const std::string& name, std::vector<std::string>& segments_out) {
    segments_out.clear();
    const std::string stem = name.substr(0, name.size() - 5);  // strip ".wire"
    if (stem.empty()) {
        return false;
    }
    std::size_t start = 0;
    while (start <= stem.size()) {
        const std::size_t sep = stem.find('_', start);
        const std::size_t end = (sep == std::string::npos) ? stem.size() : sep;
        segments_out.push_back(stem.substr(start, end - start));
        if (sep == std::string::npos) {
            break;
        }
        start = sep + 1;
    }
    return segments_out.size() == 4;
}

/// Maps one base64 character to its 6-bit value, or -1 when it is not in the
/// standard or URL-safe alphabet. Padding is handled separately.
int base64Value(unsigned char c) {
    if (c >= 'A' && c <= 'Z') {
        return c - 'A';
    }
    if (c >= 'a' && c <= 'z') {
        return c - 'a' + 26;
    }
    if (c >= '0' && c <= '9') {
        return c - '0' + 52;
    }
    if (c == '+' || c == '-') {
        return 62;
    }
    if (c == '/' || c == '_') {
        return 63;
    }
    return -1;
}

/// Strict base64 decode accepting the standard and URL-safe alphabets, with or
/// without padding. Any other character, a stray `=` in the middle, or a
/// length of the form 4k+1 is refused. Returns false rather than decoding a
/// truncated or empty string.
bool decodeBase64(const std::string& in, std::vector<std::uint8_t>& out) {
    out.clear();
    if (in.empty()) {
        return false;
    }
    std::size_t len = in.size();
    std::size_t padding = 0;
    while (len > 0 && in[len - 1] == '=') {
        ++padding;
        --len;
    }
    if (padding > 2) {
        return false;
    }
    for (std::size_t i = 0; i < len; ++i) {
        if (base64Value(static_cast<unsigned char>(in[i])) < 0) {
            return false;
        }
    }
    if (padding > 0 && (len + padding) % 4 != 0) {
        return false;
    }
    const std::size_t remainder = len % 4;
    if (remainder == 1) {
        return false;
    }
    out.reserve((len / 4) * 3 + (remainder == 2 ? 1u : remainder == 3 ? 2u : 0u));
    int accumulator = 0;
    int bits = -8;
    for (std::size_t i = 0; i < len; ++i) {
        accumulator = (accumulator << 6) + base64Value(static_cast<unsigned char>(in[i]));
        bits += 6;
        if (bits >= 0) {
            out.push_back(static_cast<std::uint8_t>((accumulator >> bits) & 0xFF));
            bits -= 8;
        }
    }
    return !out.empty();
}

/// True when `bytes` begins with one of the KinDesk wire magics.
bool hasWireMagic(std::span<const std::uint8_t> bytes) {
    if (bytes.size() < 4) {
        return false;
    }
    return std::memcmp(bytes.data(), "KDS1", 4) == 0 ||
           std::memcmp(bytes.data(), "KDR1", 4) == 0 ||
           std::memcmp(bytes.data(), "KDW1", 4) == 0 ||
           std::memcmp(bytes.data(), "KDK1", 4) == 0 ||
           std::memcmp(bytes.data(), "KDB1", 4) == 0 ||
           std::memcmp(bytes.data(), "KDQ1", 4) == 0;
}

}  // namespace

// --------------------------------------------------------------- topics ----

bool isValidTopicIdHex(const std::string& topic_hex) {
    return topic_hex.size() == 64 && isLowercaseHex(topic_hex);
}

// ------------------------------------------------------- storage seam ------

CallbackStorageAdapter::CallbackStorageAdapter(PutFn put_fn, GetFn get_fn, HasFn has_fn,
                                               VerifyFn verify_fn)
    : put_fn_(std::move(put_fn)),
      get_fn_(std::move(get_fn)),
      has_fn_(std::move(has_fn)),
      verify_fn_(std::move(verify_fn)) {}

CallbackStorageAdapter::CallbackStorageAdapter(PutWithRemoteCidFn put_fn, GetFn get_fn,
                                               HasFn has_fn, VerifyFn verify_fn)
    : put_with_remote_fn_(std::move(put_fn)),
      get_fn_(std::move(get_fn)),
      has_fn_(std::move(has_fn)),
      verify_fn_(std::move(verify_fn)) {}

bool CallbackStorageAdapter::putBlob(std::span<const std::uint8_t> sealed_bytes,
                                     std::string& cid_out, std::string& error_out) {
    cid_out.clear();
    error_out.clear();
    if (sealed_bytes.empty()) {
        return failWith(error_out, "refusing to store an empty blob");
    }
    if (sealed_bytes.size() > kMaxCallbackBlobBytes) {
        return failWith(error_out, "blob exceeds the storage sanity cap");
    }
    if (!put_with_remote_fn_ && !put_fn_) {
        return failWith(error_out, "storage put callback is not configured");
    }

    const std::string local_cid = std::string(kCidPrefix) + sha256Hex(sealed_bytes);
    if (!isValidCid(local_cid)) {
        return failWith(error_out, "computed CID is malformed");
    }

    if (put_with_remote_fn_) {
        std::string remote_cid;
        std::string host_error;
        if (!put_with_remote_fn_(local_cid, sealed_bytes, remote_cid, host_error)) {
            cid_out.clear();
            return failWith(error_out,
                            host_error.empty() ? std::string("storage put callback failed")
                                               : host_error);
        }
        if (!remote_cid.empty() && !isValidRemoteStorageCid(remote_cid)) {
            cid_out.clear();
            return failWith(error_out, "storage callback returned a malformed remote CID");
        }
        cid_out = formatStorageLocator(local_cid, remote_cid);
        if (cid_out.empty()) {
            cid_out.clear();
            return failWith(error_out, "computed storage locator is malformed");
        }
        return true;
    }

    std::string host_error;
    if (!put_fn_(local_cid, sealed_bytes, host_error)) {
        cid_out.clear();
        return failWith(error_out, host_error.empty() ? std::string("storage put callback failed")
                                                      : host_error);
    }
    cid_out = local_cid;
    return true;
}

bool CallbackStorageAdapter::getBlob(const std::string& locator,
                                     std::vector<std::uint8_t>& bytes_out,
                                     std::string& error_out) {
    bytes_out.clear();
    error_out.clear();
    std::string local_cid;
    std::string remote_cid;
    if (!splitStorageLocator(locator, local_cid, remote_cid)) {
        return failWith(error_out, "malformed CID");
    }
    if (!get_fn_) {
        return failWith(error_out, "storage get callback is not configured");
    }

    std::string host_error;
    if (!get_fn_(locator, bytes_out, host_error)) {
        wipeAndClear(bytes_out);
        return failWith(error_out, host_error.empty() ? std::string("storage get callback failed")
                                                      : host_error);
    }
    // Bound what a hostile or buggy gateway can make this process hash.
    if (bytes_out.size() > kMaxCallbackBlobBytes) {
        wipeAndClear(bytes_out);
        return failWith(error_out, "blob exceeds the storage sanity cap: " + locator);
    }

    // Fail closed: a gateway that returns substituted bytes must not be able to
    // inject content. Wipe before the buffer is released.
    if (std::string(kCidPrefix) + sha256Hex(bytes_out) != local_cid) {
        wipeAndClear(bytes_out);
        return failWith(error_out, "blob content does not match its CID: " + locator);
    }
    return true;
}

bool CallbackStorageAdapter::hasBlob(const std::string& locator) const {
    if (!isValidStorageLocator(locator) || !has_fn_) {
        return false;
    }
    return has_fn_(locator);
}

bool CallbackStorageAdapter::verifyBlob(const std::string& cid) const {
    if (verify_fn_) {
        try {
            return verify_fn_(cid);
        } catch (...) {
            return false;
        }
    }
    // `getBlob()` is the only path that re-derives the digest, so verification
    // goes through it; the interface declares it non-const. The whole blob is
    // materialised (bounded by `kMaxCallbackBlobBytes`) and wiped before
    // release.
    auto* self = const_cast<CallbackStorageAdapter*>(this);
    std::vector<std::uint8_t> bytes;
    std::string error;
    const bool ok = self->getBlob(cid, bytes, error);
    wipeAndClear(bytes);
    return ok;
}

bool CallbackStorageAdapter::isRemotelyFetchableLocator(const std::string& locator) const {
    if (!put_with_remote_fn_) {
        return isValidStorageLocator(locator);
    }
    std::string local_cid;
    std::string remote_cid;
    return splitStorageLocator(locator, local_cid, remote_cid) && !remote_cid.empty();
}

// ------------------------------------------------------ messaging seam -----

CallbackMessagingTransport::CallbackMessagingTransport(PublishFn publish_fn,
                                                       SubscribeFn subscribe_fn)
    : publish_fn_(std::move(publish_fn)), subscribe_fn_(std::move(subscribe_fn)) {}

bool CallbackMessagingTransport::publish(const std::string& topic_hex,
                                         std::span<const std::uint8_t> wire_bytes,
                                         std::string& error_out) {
    error_out.clear();
    if (!isValidTopicIdHex(topic_hex)) {
        return failWith(error_out, "malformed topic id");
    }
    if (wire_bytes.size() > kMaxDeliveryMessageBytes) {
        return failWith(error_out, "wire message exceeds the delivery budget");
    }
    if (!publish_fn_) {
        return failWith(error_out, "messaging publish callback is not configured");
    }

    std::string host_error;
    if (!publish_fn_(topic_hex, wire_bytes, host_error)) {
        return failWith(error_out, host_error.empty()
                                        ? std::string("messaging publish callback failed")
                                        : host_error);
    }
    return true;
}

void CallbackMessagingTransport::subscribe(const std::string& topic_hex, MessageCallback cb) {
    if (!isValidTopicIdHex(topic_hex) || !subscribe_fn_) {
        return;
    }
    subscribe_fn_(topic_hex, std::move(cb));
}

// ---------------------------------------------------- shared-dir spool -----

bool SharedDirMessagingTransport::isValidPeerId(const std::string& peer_id) {
    if (peer_id.empty() || peer_id.size() > 64) {
        return false;
    }
    for (const char c : peer_id) {
        const bool allowed = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') ||
                             (c >= 'A' && c <= 'Z') || c == '_' || c == '-';
        if (!allowed) {
            return false;
        }
    }
    return true;
}

SharedDirMessagingTransport::SharedDirMessagingTransport(std::string spool_dir,
                                                         std::string peer_id)
    : spool_dir_(std::move(spool_dir)), peer_id_(std::move(peer_id)) {
    // Nothing here throws: an unusable spool is a permanently fail-closed
    // transport, encoded by an empty `spool_dir_` / an invalid `peer_id_`.
    if (!isValidPeerId(peer_id_) || spool_dir_.empty()) {
        spool_dir_.clear();
        online_ = false;
        return;
    }
    std::string error;
    if (!ensurePrivateDirTree(spool_dir_, error)) {
        spool_dir_.clear();
        online_ = false;
    }
}

SharedDirMessagingTransport::~SharedDirMessagingTransport() = default;

std::string SharedDirMessagingTransport::topicDir(const std::string& topic_hex) const {
    if (spool_dir_.empty()) {
        return std::string();
    }
    return joinPath(spool_dir_, topic_hex);
}

bool SharedDirMessagingTransport::publish(const std::string& topic_hex,
                                          std::span<const std::uint8_t> wire_bytes,
                                          std::string& error_out) {
    error_out.clear();
    if (!online_) {
        return failWith(error_out, "transport is offline");
    }
    if (!isValidPeerId(peer_id_) || spool_dir_.empty()) {
        return failWith(error_out, "transport spool is not usable");
    }
    if (!isValidTopicIdHex(topic_hex)) {
        return failWith(error_out, "malformed topic id");
    }
    if (wire_bytes.size() > kMaxDeliveryMessageBytes) {
        return failWith(error_out, "wire message exceeds the delivery budget");
    }

    const std::string dir_path = topicDir(topic_hex);
    if (!ensurePrivateTopicDir(dir_path, error_out)) {
        return false;
    }

    const auto now = std::chrono::system_clock::now().time_since_epoch();
    const auto millis = std::chrono::duration_cast<std::chrono::milliseconds>(now).count();
    const std::string timestamp =
        zeroPad(std::to_string(millis < 0 ? static_cast<long long>(0)
                                          : static_cast<long long>(millis)),
                13);
    const std::uint64_t seq = seq_++;
    const std::string digest = sha256Hex(wire_bytes).substr(0, 16);
    const std::string filename =
        timestamp + "_" + std::to_string(seq) + "_" + peer_id_ + "_" + digest + ".wire";
    const std::string final_path = joinPath(dir_path, filename);
    // The in-flight temp file is a dotfile AND does not end in `.wire`, so it
    // can never be listed as a deliverable frame even if the spool is scanned
    // mid-write.
    std::array<std::uint8_t, 8> suffix{};
    std::string suffix_error;
    if (!randomBytes(suffix.data(), suffix.size(), &suffix_error)) {
        return failWith(error_out, "could not name a temporary spool file");
    }
    const std::string temp_path =
        joinPath(dir_path, ".tmp-" + std::to_string(seq) + "-" +
                               toHex(std::span<const std::uint8_t>(suffix.data(), suffix.size())) +
                               ".part");

    const int fd = ::open(temp_path.c_str(),
                          O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) {
        return failWith(error_out, errnoText("open " + temp_path));
    }
    bool ok = writeAll(fd, wire_bytes.data(), wire_bytes.size());
    ok = (::fchmod(fd, 0600) == 0) && ok;
    ok = (::fsync(fd) == 0) && ok;
    ok = (::close(fd) == 0) && ok;
    if (!ok) {
        const std::string reason = errnoText("write " + temp_path);
        ::unlink(temp_path.c_str());
        return failWith(error_out, reason);
    }
    if (::rename(temp_path.c_str(), final_path.c_str()) != 0) {
        const std::string reason = errnoText("rename " + temp_path);
        ::unlink(temp_path.c_str());
        return failWith(error_out, reason);
    }

    // Never echo this instance's own frame back to itself.
    seen_[topic_hex].insert(filename);
    return true;
}

void SharedDirMessagingTransport::subscribe(const std::string& topic_hex, MessageCallback cb) {
    if (!isValidTopicIdHex(topic_hex)) {
        return;
    }
    subscriptions_[topic_hex] = std::move(cb);
}

void SharedDirMessagingTransport::setOnline(bool online) { online_ = online; }

bool SharedDirMessagingTransport::isOnline() const { return online_; }

std::size_t SharedDirMessagingTransport::pollIncoming(std::string* error_out) {
    if (!online_ || !isValidPeerId(peer_id_) || spool_dir_.empty()) {
        return 0;
    }
    if (subscriptions_.empty()) {
        return 0;
    }

    std::size_t delivered = 0;
    for (const auto& subscription : subscriptions_) {
        const std::string& topic_hex = subscription.first;
        const MessagingTransport::MessageCallback& callback = subscription.second;
        const std::string dir_path = topicDir(topic_hex);

        std::vector<std::string> names;
        std::string list_error;
        if (!listWireFiles(dir_path, names, list_error)) {
            appendError(error_out, list_error);
            continue;
        }

        std::set<std::string>& seen = seen_[topic_hex];
        for (const std::string& name : names) {
            if (seen.count(name) != 0) {
                continue;
            }

            std::vector<std::string> segments;
            if (!parseFrameName(name, segments)) {
                seen.insert(name);
                appendError(error_out, "skipping a malformed frame name in " + dir_path);
                continue;
            }
            // Segment 2 is the publisher's peer id by construction.
            if (segments[2] == peer_id_) {
                seen.insert(name);
                continue;
            }

            std::vector<std::uint8_t> bytes;
            std::string read_error;
            if (!readWireFile(joinPath(dir_path, name), bytes, read_error)) {
                // Record it so the scan does not stall on an unreadable frame.
                seen.insert(name);
                appendError(error_out, read_error);
                continue;
            }

            seen.insert(name);
            if (callback) {
                callback(std::span<const std::uint8_t>(bytes.data(), bytes.size()));
                ++delivered;
            }
            wipeAndClear(bytes);
        }
    }
    return delivered;
}

// --------------------------------------------------- delivery content topics

std::string formatDeliveryContentTopic(const std::string& topic_hex) {
    if (!isValidTopicIdHex(topic_hex)) {
        return std::string();
    }
    return std::string(kDeliveryTopicPrefix) + topic_hex + kDeliveryTopicSuffix;
}

bool parseDeliveryContentTopic(const std::string& content_topic, std::string& topic_hex_out) {
    topic_hex_out.clear();
    const std::string prefix(kDeliveryTopicPrefix);
    const std::string suffix(kDeliveryTopicSuffix);
    if (content_topic.size() != prefix.size() + 64 + suffix.size()) {
        return false;
    }
    if (content_topic.compare(0, prefix.size(), prefix) != 0) {
        return false;
    }
    if (content_topic.compare(content_topic.size() - suffix.size(), suffix.size(), suffix) != 0) {
        return false;
    }
    const std::string topic_hex = content_topic.substr(prefix.size(), 64);
    if (!isValidTopicIdHex(topic_hex)) {
        return false;
    }
    topic_hex_out = topic_hex;
    return true;
}

// ------------------------------------------------------- loam helpers -----

std::string base64Encode(std::span<const std::uint8_t> bytes) {
    static constexpr char kTable[] =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string out;
    out.reserve(((bytes.size() + 2) / 3) * 4);
    std::size_t i = 0;
    while (i + 3 <= bytes.size()) {
        const std::uint32_t value = (static_cast<std::uint32_t>(bytes[i]) << 16) |
                                    (static_cast<std::uint32_t>(bytes[i + 1]) << 8) |
                                    static_cast<std::uint32_t>(bytes[i + 2]);
        out.push_back(kTable[(value >> 18) & 0x3F]);
        out.push_back(kTable[(value >> 12) & 0x3F]);
        out.push_back(kTable[(value >> 6) & 0x3F]);
        out.push_back(kTable[value & 0x3F]);
        i += 3;
    }
    const std::size_t remainder = bytes.size() - i;
    if (remainder == 1) {
        const std::uint32_t value = static_cast<std::uint32_t>(bytes[i]) << 16;
        out.push_back(kTable[(value >> 18) & 0x3F]);
        out.push_back(kTable[(value >> 12) & 0x3F]);
        out.push_back('=');
        out.push_back('=');
    } else if (remainder == 2) {
        const std::uint32_t value = (static_cast<std::uint32_t>(bytes[i]) << 16) |
                                    (static_cast<std::uint32_t>(bytes[i + 1]) << 8);
        out.push_back(kTable[(value >> 18) & 0x3F]);
        out.push_back(kTable[(value >> 12) & 0x3F]);
        out.push_back(kTable[(value >> 6) & 0x3F]);
        out.push_back('=');
    }
    return out;
}

bool decodeLoamPayload(const std::string& payload_b64, std::vector<std::uint8_t>& out,
                       std::string& error_out) {
    out.clear();
    error_out.clear();
    if (payload_b64.empty()) {
        error_out = "empty loam payload";
        return false;
    }
    if (payload_b64.size() > kMaxLoamPayloadB64) {
        error_out = "loam payload exceeds the base64 budget";
        return false;
    }
    std::vector<std::uint8_t> first;
    if (!decodeBase64(payload_b64, first)) {
        error_out = "loam payload is not valid base64";
        return false;
    }
    const std::span<const std::uint8_t> first_span(first.data(), first.size());
    if (hasWireMagic(first_span)) {
        if (first.size() > kMaxDeliveryMessageBytes) {
            error_out = "loam frame exceeds the delivery budget";
            return false;
        }
        out = std::move(first);
        return true;
    }
    // A peer may have base64-encoded an already-base64 frame; peel one more
    // layer, but no more than that.
    const std::string inner(first.begin(), first.end());
    std::vector<std::uint8_t> second;
    if (decodeBase64(inner, second)) {
        const std::span<const std::uint8_t> second_span(second.data(), second.size());
        if (hasWireMagic(second_span)) {
            if (second.size() > kMaxDeliveryMessageBytes) {
                error_out = "loam frame exceeds the delivery budget";
                return false;
            }
            out = std::move(second);
            return true;
        }
    }
    error_out = "loam payload has no KinDesk wire magic";
    return false;
}

bool decodeLanMeshPayload(const std::string& payload_b64, std::vector<std::uint8_t>& out,
                          std::size_t max_bytes, std::string& error_out) {
    out.clear();
    error_out.clear();
    if (payload_b64.empty()) {
        error_out = "empty LAN payload";
        return false;
    }
    if (max_bytes == 0 || max_bytes > kMaxFileFrameBytes) {
        error_out = "LAN payload cap is out of range";
        return false;
    }
    const std::size_t max_b64 = ((max_bytes + 2) / 3) * 4 + 4;
    if (payload_b64.size() > max_b64) {
        error_out = "LAN payload exceeds the size cap";
        return false;
    }
    if (!decodeBase64(payload_b64, out)) {
        out.clear();
        error_out = "LAN payload is not valid base64";
        return false;
    }
    if (out.size() > max_bytes) {
        out.clear();
        error_out = "LAN payload exceeds the size cap";
        return false;
    }
    return true;
}

std::string loamFrameHash(const std::string& content_topic,
                          std::span<const std::uint8_t> bytes) {
    std::vector<std::uint8_t> buffer;
    buffer.reserve(content_topic.size() + 1 + bytes.size());
    buffer.insert(buffer.end(), content_topic.begin(), content_topic.end());
    buffer.push_back(0);
    buffer.insert(buffer.end(), bytes.begin(), bytes.end());
    const std::string digest =
        sha256Hex(std::span<const std::uint8_t>(buffer.data(), buffer.size()));
    return digest.substr(0, 32);
}

ActiveBearer chooseActiveBearer(bool loam_present, bool loam_connected,
                                bool delivery_connected, DeliveryTransportMode mode) {
    if (mode == DeliveryTransportMode::SpoolOnly) {
        return ActiveBearer::Spool;
    }
    if (mode == DeliveryTransportMode::DeliveryOnly) {
        // Never the spool in this mode: loam when it is actually up, otherwise
        // the direct Delivery path even while loam is still coming up.
        return (loam_present && loam_connected) ? ActiveBearer::Loam
                                                : ActiveBearer::Delivery;
    }
    if (loam_present) {
        // Do not fight loam for the node: while it is present but not yet
        // connected, spool rather than start a second Delivery path.
        return loam_connected ? ActiveBearer::Loam : ActiveBearer::Spool;
    }
    return delivery_connected ? ActiveBearer::Delivery : ActiveBearer::Spool;
}

// ------------------------------------------ LogosDeliveryTransportBridge --

LogosDeliveryTransportBridge::LogosDeliveryTransportBridge(
    DeliverySendFn send_fn, DeliverySubscribeFn subscribe_fn,
    DeliveryAvailableFn is_available_fn,
    std::unique_ptr<SharedDirMessagingTransport> fallback_spool,
    DeliveryTransportMode mode)
    : send_fn_(std::move(send_fn)),
      subscribe_fn_(std::move(subscribe_fn)),
      is_available_fn_(std::move(is_available_fn)),
      fallback_spool_(std::move(fallback_spool)),
      mode_(mode) {}

bool LogosDeliveryTransportBridge::isDeliveryAvailable() const {
    if (mode_ == DeliveryTransportMode::SpoolOnly || !is_available_fn_) {
        return false;
    }
    try {
        return is_available_fn_();
    } catch (...) {
        return false;
    }
}

void LogosDeliveryTransportBridge::onIncomingDeliveryMessage(
    const std::string& message_hash, const std::string& content_topic,
    std::span<const std::uint8_t> payload) {
    // Only KinDesk sync frames are ever accepted from Delivery. Everything
    // else is dropped before any topic parsing, hashing, dedup entry or copy.
    if (payload.size() < 4) {
        return;
    }
    const bool magic_ok =
        std::memcmp(payload.data(), "KDS1", 4) == 0 ||
        std::memcmp(payload.data(), "KDR1", 4) == 0 ||
        std::memcmp(payload.data(), "KDW1", 4) == 0 ||
        std::memcmp(payload.data(), "KDK1", 4) == 0 ||
        std::memcmp(payload.data(), "KDB1", 4) == 0 ||
        std::memcmp(payload.data(), "KDQ1", 4) == 0;
    if (!magic_ok) {
        return;
    }
    std::string topic_hex;
    if (!parseDeliveryContentTopic(content_topic, topic_hex)) {
        return;
    }
    if (payload.size() > kMaxDeliveryMessageBytes) {
        return;
    }
    std::string dedup_key;
    if (!message_hash.empty()) {
        dedup_key = "h:";
        const std::size_t limit = std::min<std::size_t>(message_hash.size(), 128);
        dedup_key.append(message_hash.data(), limit);
    } else {
        dedup_key = "s:" + sha256Hex(payload);
    }

    {
        std::lock_guard<std::mutex> lock(inbox_mu_);
        if (dedup_seen_.find(dedup_key) != dedup_seen_.end()) {
            dedup_dropped_.fetch_add(1, std::memory_order_relaxed);
            return;
        }
        // Tail-drop: when the bounded queue is full, reject the NEW frame and keep
        // the earlier legitimate frames intact.
        if (inbox_.size() >= kMaxQueuedInboundFrames ||
            queued_bytes_ + payload.size() > kMaxQueuedInboundBytes) {
            overflow_dropped_.fetch_add(1, std::memory_order_relaxed);
            return;
        }
        dedup_seen_.insert(dedup_key);
        dedup_order_.push_back(dedup_key);
        while (dedup_order_.size() > kMaxDedupEntries) {
            dedup_seen_.erase(dedup_order_.front());
            dedup_order_.pop_front();
        }
        std::vector<std::uint8_t> copy(payload.begin(), payload.end());
        queued_bytes_ += copy.size();
        inbox_.push_back(InboundFrame{std::move(topic_hex), std::move(copy)});
        rx_frames_.fetch_add(1, std::memory_order_relaxed);
    }
    // A wake-up hint for the host's background sync worker. Copied out under its
    // own mutex and invoked outside `inbox_mu_` so a slow notifier can never
    // stall the delivery thread's enqueue path.
    std::function<void()> notifier;
    {
        std::lock_guard<std::mutex> notifier_lock(notifier_mu_);
        notifier = incoming_notifier_;
    }
    if (notifier) {
        try {
            notifier();
        } catch (...) {
        }
    }
}

void LogosDeliveryTransportBridge::setIncomingNotifier(std::function<void()> notifier) {
    std::lock_guard<std::mutex> notifier_lock(notifier_mu_);
    incoming_notifier_ = std::move(notifier);
}

bool LogosDeliveryTransportBridge::ensureDeliverySubscribedFor(const std::string& topic_hex) {
    if (mode_ == DeliveryTransportMode::SpoolOnly || !subscribe_fn_) {
        return false;
    }
    {
        std::lock_guard<std::mutex> lock(subs_mu_);
        if (delivery_subscribed_topics_.count(topic_hex) != 0) {
            return true;
        }
    }
    const std::string content_topic = formatDeliveryContentTopic(topic_hex);
    if (content_topic.empty()) {
        return false;
    }
    std::string error;
    bool ok = false;
    try {
        ok = subscribe_fn_(content_topic, error);
    } catch (...) {
        ok = false;
    }
    if (!ok) {
        return false;
    }
    std::lock_guard<std::mutex> lock(subs_mu_);
    delivery_subscribed_topics_.insert(topic_hex);
    return true;
}

void LogosDeliveryTransportBridge::consumeDeliveryResubscribeNeeded() {
    if (!delivery_resubscribe_needed_.exchange(false, std::memory_order_acq_rel)) {
        return;
    }
    std::lock_guard<std::mutex> lock(subs_mu_);
    delivery_subscribed_topics_.clear();
}

void LogosDeliveryTransportBridge::ensureDeliverySubscribedBestEffort() {
    if (mode_ == DeliveryTransportMode::SpoolOnly || !subscribe_fn_ ||
        !isDeliveryAvailable()) {
        return;
    }
    consumeDeliveryResubscribeNeeded();
    std::vector<std::string> topics;
    {
        std::lock_guard<std::mutex> lock(subs_mu_);
        topics.reserve(subscriptions_.size());
        for (const auto& entry : subscriptions_) {
            topics.push_back(entry.first);
        }
    }
    for (const std::string& topic : topics) {
        (void)ensureDeliverySubscribedFor(topic);
    }
}

bool LogosDeliveryTransportBridge::publish(const std::string& topic_hex,
                                           std::span<const std::uint8_t> wire_bytes,
                                           std::string& error_out) {
    error_out.clear();
    if (!isValidTopicIdHex(topic_hex)) {
        return failWith(error_out, "malformed topic id");
    }
    if (wire_bytes.size() > kMaxDeliveryMessageBytes) {
        return failWith(error_out, "wire message exceeds the delivery budget");
    }
    const std::string content_topic = formatDeliveryContentTopic(topic_hex);
    if (content_topic.empty()) {
        return failWith(error_out, "malformed topic id");
    }

    if (mode_ == DeliveryTransportMode::DeliveryOnly) {
        if (!isDeliveryAvailable() || !send_fn_) {
            return failWith(error_out, "delivery transport is not available");
        }
        std::string send_error;
        bool sent = false;
        try {
            sent = send_fn_(content_topic, wire_bytes, send_error);
        } catch (...) {
            sent = false;
            send_error = "delivery send threw";
        }
        if (!sent) {
            return failWith(error_out, send_error.empty() ? std::string("delivery send failed")
                                                          : send_error);
        }
        tx_frames_.fetch_add(1, std::memory_order_relaxed);
        return true;
    }

    if (mode_ == DeliveryTransportMode::SpoolOnly) {
        if (!fallback_spool_) {
            return failWith(error_out, "no messaging transport is available");
        }
        return fallback_spool_->publish(topic_hex, wire_bytes, error_out);
    }

    // Auto: prefer live Delivery, then fall back to the shared-directory spool.
    if (isDeliveryAvailable() && send_fn_) {
        ensureDeliverySubscribedBestEffort();
        std::string delivery_error;
        bool sent = false;
        try {
            sent = send_fn_(content_topic, wire_bytes, delivery_error);
        } catch (...) {
            sent = false;
            delivery_error = "delivery send threw";
        }
        if (sent) {
            tx_frames_.fetch_add(1, std::memory_order_relaxed);
            return true;
        }
        if (fallback_spool_) {
            std::string spool_error;
            if (fallback_spool_->publish(topic_hex, wire_bytes, spool_error)) {
                return true;
            }
            error_out = delivery_error.empty() ? std::string("delivery send failed")
                                               : delivery_error;
            if (!spool_error.empty()) {
                error_out += "; spool: " + spool_error;
            }
            return false;
        }
        return failWith(error_out, delivery_error.empty() ? std::string("delivery send failed")
                                                          : delivery_error);
    }

    if (fallback_spool_) {
        return fallback_spool_->publish(topic_hex, wire_bytes, error_out);
    }
    return failWith(error_out, "no messaging transport is available");
}

void LogosDeliveryTransportBridge::subscribe(const std::string& topic_hex, MessageCallback cb) {
    if (!isValidTopicIdHex(topic_hex)) {
        return;
    }
    MessageCallback stored;
    {
        std::lock_guard<std::mutex> lock(subs_mu_);
        subscriptions_[topic_hex] = cb;
        stored = subscriptions_[topic_hex];
    }
    if (fallback_spool_ && mode_ != DeliveryTransportMode::DeliveryOnly) {
        fallback_spool_->subscribe(topic_hex, stored);
    }
    if (mode_ != DeliveryTransportMode::SpoolOnly && isDeliveryAvailable() && subscribe_fn_) {
        (void)ensureDeliverySubscribedFor(topic_hex);
    }
}

std::size_t LogosDeliveryTransportBridge::drainIncoming(std::string* error_out) {
    std::size_t delivered = 0;
    if (mode_ != DeliveryTransportMode::SpoolOnly && isDeliveryAvailable() && subscribe_fn_) {
        consumeDeliveryResubscribeNeeded();
        std::vector<std::string> topics;
        {
            std::lock_guard<std::mutex> lock(subs_mu_);
            topics.reserve(subscriptions_.size());
            for (const auto& entry : subscriptions_) {
                topics.push_back(entry.first);
            }
        }
        for (const std::string& topic : topics) {
            (void)ensureDeliverySubscribedFor(topic);
        }
    }

    std::deque<InboundFrame> pending;
    {
        std::lock_guard<std::mutex> lock(inbox_mu_);
        pending.swap(inbox_);
        queued_bytes_ = 0;
    }
    for (InboundFrame& frame : pending) {
        MessageCallback cb;
        {
            std::lock_guard<std::mutex> lock(subs_mu_);
            const auto found = subscriptions_.find(frame.topic_hex);
            if (found != subscriptions_.end()) {
                cb = found->second;
            }
        }
        if (cb) {
            bool ok = true;
            try {
                cb(std::span<const std::uint8_t>(frame.payload.data(), frame.payload.size()));
            } catch (...) {
                ok = false;
            }
            if (ok) {
                ++delivered;
            }
        }
        if (!frame.payload.empty()) {
            wipeBytes(frame.payload.data(), frame.payload.size());
        }
        frame.payload.clear();
    }

    if (fallback_spool_ && mode_ != DeliveryTransportMode::DeliveryOnly) {
        delivered += fallback_spool_->pollIncoming(error_out);
    }
    return delivered;
}

DeliveryBridgeStatus LogosDeliveryTransportBridge::status() const {
    DeliveryBridgeStatus out;
    const bool available = isDeliveryAvailable();
    const bool ready = available && static_cast<bool>(send_fn_);
    const bool spool_online = fallback_spool_ && fallback_spool_->isOnline();
    if (mode_ == DeliveryTransportMode::DeliveryOnly) {
        out.effective_mode = ready ? "delivery" : "offline";
    } else if (mode_ == DeliveryTransportMode::SpoolOnly) {
        out.effective_mode = spool_online ? "shared_dir_fallback" : "offline";
    } else {
        out.effective_mode =
            ready ? "delivery" : (spool_online ? "shared_dir_fallback" : "offline");
    }
    out.delivery_available = available;
    {
        std::lock_guard<std::mutex> lock(inbox_mu_);
        out.queued_inbound = inbox_.size();
    }
    out.rx_frames = rx_frames_.load(std::memory_order_relaxed);
    out.tx_frames = tx_frames_.load(std::memory_order_relaxed);
    out.dedup_dropped = dedup_dropped_.load(std::memory_order_relaxed);
    out.overflow_dropped = overflow_dropped_.load(std::memory_order_relaxed);
    return out;
}

// --------------------------------------------------- LogosStorageBridge ----

LogosStorageBridge::LogosStorageBridge(std::string local_cache_dir,
                                       StorageUploadFileFn upload_fn,
                                       StorageDownloadFileFn download_fn,
                                       StorageAvailableFn is_available_fn,
                                       StorageBridgeMode mode)
    : local_cache_(std::move(local_cache_dir)),
      adapter_(
          CallbackStorageAdapter::PutWithRemoteCidFn(
              [this](const std::string& local_cid, std::span<const std::uint8_t> sealed_bytes,
                     std::string& remote_cid_out, std::string& error_out) {
                  return putBlobImpl(local_cid, sealed_bytes, remote_cid_out, error_out);
              }),
          CallbackStorageAdapter::GetFn(
              [this](const std::string& cid, std::vector<std::uint8_t>& bytes_out,
                     std::string& error_out) { return getBlobImpl(cid, bytes_out, error_out); }),
          CallbackStorageAdapter::HasFn([this](const std::string& cid) {
              return hasBlobImpl(cid);
          }),
          CallbackStorageAdapter::VerifyFn([this](const std::string& cid) {
              return verifyBlobImpl(cid);
          })),
      upload_fn_(std::move(upload_fn)),
      download_fn_(std::move(download_fn)),
      is_available_fn_(std::move(is_available_fn)),
      mode_(mode) {
    sweepDownloadStagingFiles(local_cache_.rootDir());
}

bool LogosStorageBridge::isStorageAvailable() const {
    if (!is_available_fn_) {
        return false;
    }
    try {
        return is_available_fn_();
    } catch (...) {
        return false;
    }
}

bool LogosStorageBridge::putBlobImpl(const std::string& local_cid,
                                     std::span<const std::uint8_t> sealed_bytes,
                                     std::string& remote_cid_out, std::string& error_out) {
    error_out.clear();
    remote_cid_out.clear();

    std::string stored_local_cid;
    std::string local_error;
    if (!local_cache_.putBlob(sealed_bytes, stored_local_cid, local_error)) {
        return failWith(error_out, local_error.empty() ? std::string("local cache write failed")
                                                       : local_error);
    }
    if (stored_local_cid != local_cid) {
        return failWith(error_out, "local cache stored a mismatched CID");
    }

    if (mode_ == StorageBridgeMode::LocalOnly) {
        return true;
    }

    if (isStorageAvailable() && upload_fn_) {
        const std::string blob_path = local_cache_.blobPathForCid(local_cid);
        if (blob_path.empty()) {
            if (mode_ == StorageBridgeMode::LogosOnly) {
                return failWith(error_out, "local blob path is unavailable");
            }
            uploads_fallback_.fetch_add(1, std::memory_order_relaxed);
            return true;
        }
        std::string remote_cid;
        std::string upload_error;
        bool uploaded = false;
        try {
            uploaded = upload_fn_(blob_path, remote_cid, upload_error);
        } catch (...) {
            uploaded = false;
            upload_error = "storage upload threw";
        }
        if (uploaded && isValidRemoteStorageCid(remote_cid)) {
            remote_cid_out = std::move(remote_cid);
            uploads_ok_.fetch_add(1, std::memory_order_relaxed);
            return true;
        }
        if (mode_ == StorageBridgeMode::LogosOnly) {
            remote_cid_out.clear();
            if (!uploaded) {
                return failWith(error_out, upload_error.empty()
                                              ? std::string("storage upload failed")
                                              : upload_error);
            }
            return failWith(error_out, "storage callback returned a malformed remote CID");
        }
        remote_cid_out.clear();
        uploads_fallback_.fetch_add(1, std::memory_order_relaxed);
        return true;
    }

    if (mode_ == StorageBridgeMode::LogosOnly) {
        return failWith(error_out, "Logos storage module is not available");
    }
    uploads_fallback_.fetch_add(1, std::memory_order_relaxed);
    return true;
}

bool LogosStorageBridge::getBlobImpl(const std::string& locator,
                                     std::vector<std::uint8_t>& bytes_out,
                                     std::string& error_out) {
    bytes_out.clear();
    error_out.clear();
    std::string local_cid;
    std::string remote_cid;
    if (!splitStorageLocator(locator, local_cid, remote_cid)) {
        return failWith(error_out, "malformed CID");
    }

    std::string local_error;
    if (local_cache_.getBlob(local_cid, bytes_out, local_error)) {
        return true;
    }
    wipeAndClear(bytes_out);

    if (!remote_cid.empty() && mode_ != StorageBridgeMode::LocalOnly &&
        isStorageAvailable() && download_fn_) {
        std::array<std::uint8_t, 8> suffix{};
        std::string random_error;
        if (!randomBytes(suffix.data(), suffix.size(), &random_error)) {
            return failWith(error_out, "could not name a download staging file");
        }
        const std::string staging_path =
            local_cache_.rootDir() + "/.dl-" +
            toHex(std::span<const std::uint8_t>(suffix.data(), suffix.size())) + ".tmp";
        StagingFileGuard guard{staging_path};

        std::string download_error;
        bool downloaded = false;
        try {
            downloaded = download_fn_(remote_cid, staging_path, download_error);
        } catch (...) {
            downloaded = false;
            download_error = "storage download threw";
        }
        if (!downloaded) {
            return failWith(error_out, download_error.empty()
                                          ? std::string("storage download failed")
                                          : download_error);
        }
        std::vector<std::uint8_t> fetched;
        std::string read_error;
        if (!readStagingFile(staging_path, fetched, read_error)) {
            return failWith(error_out, read_error);
        }
        ::unlink(staging_path.c_str());

        if (std::string(kCidPrefix) + sha256Hex(fetched) != local_cid) {
            wipeAndClear(fetched);
            return failWith(error_out, "downloaded blob content does not match its CID");
        }
        std::string cache_cid;
        std::string cache_error;
        if (!local_cache_.putBlob(fetched, cache_cid, cache_error) ||
            cache_cid != local_cid) {
            wipeAndClear(fetched);
            return failWith(error_out, cache_error.empty()
                                          ? std::string("failed to cache the downloaded blob")
                                          : cache_error);
        }
        bytes_out = std::move(fetched);
        downloads_ok_.fetch_add(1, std::memory_order_relaxed);
        return true;
    }

    // The blob exists remotely but cannot be fetched now: say so instead of
    // surfacing the local cache miss as a missing file.
    if (!remote_cid.empty() && mode_ != StorageBridgeMode::LocalOnly) {
        return failWith(error_out,
                        "Logos Storage is offline on this device, so the backup cannot be "
                        "downloaded. Try again once Storage is online.");
    }

    return failWith(error_out, local_error.empty()
                                  ? std::string("blob is not available")
                                  : local_error);
}

bool LogosStorageBridge::hasBlobImpl(const std::string& locator) const {
    return local_cache_.hasBlob(locator);
}

bool LogosStorageBridge::verifyBlobImpl(const std::string& cid) const {
    std::string local_cid;
    std::string remote_cid;
    if (!splitStorageLocator(cid, local_cid, remote_cid)) {
        return false;
    }
    if (!local_cache_.verifyBlob(local_cid)) {
        return false;
    }
    // A plain local-only CID that was written while Logos Storage was offline
    // must be re-uploaded once remote Storage is available. Returning false
    // here tells BackupManager's dedup path to re-put the chunk instead of
    // reusing a locator that remote peers could never fetch.
    if (mode_ != StorageBridgeMode::LocalOnly && remote_cid.empty() && isStorageAvailable()) {
        return false;
    }
    return true;
}

StorageBridgeStatus LogosStorageBridge::status() const {
    StorageBridgeStatus out;
    const bool available = isStorageAvailable();
    if (mode_ == StorageBridgeMode::LocalOnly) {
        out.effective_mode = "local_only";
    } else if (mode_ == StorageBridgeMode::LogosOnly) {
        out.effective_mode = "logos_storage";
    } else {
        out.effective_mode = available ? "logos_storage" : "local_only";
    }
    out.storage_available = available;
    out.uploads_ok = uploads_ok_.load(std::memory_order_relaxed);
    out.uploads_fallback = uploads_fallback_.load(std::memory_order_relaxed);
    out.downloads_ok = downloads_ok_.load(std::memory_order_relaxed);
    return out;
}

}  // namespace kindesk
