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
#include <cerrno>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <span>
#include <string>
#include <vector>

#include <dirent.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#include "crypto.hpp"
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

}  // namespace

// --------------------------------------------------------------- topics ----

bool isValidTopicIdHex(const std::string& topic_hex) {
    return topic_hex.size() == 64 && isLowercaseHex(topic_hex);
}

// ------------------------------------------------------- storage seam ------

CallbackStorageAdapter::CallbackStorageAdapter(PutFn put_fn, GetFn get_fn, HasFn has_fn)
    : put_fn_(std::move(put_fn)), get_fn_(std::move(get_fn)), has_fn_(std::move(has_fn)) {}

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
    if (!put_fn_) {
        return failWith(error_out, "storage put callback is not configured");
    }

    const std::string expected = std::string(kCidPrefix) + sha256Hex(sealed_bytes);
    std::string host_error;
    if (!put_fn_(expected, sealed_bytes, host_error)) {
        cid_out.clear();
        return failWith(error_out, host_error.empty() ? std::string("storage put callback failed")
                                                      : host_error);
    }

    cid_out = expected;
    if (!isValidCid(cid_out)) {
        cid_out.clear();
        return failWith(error_out, "computed CID is malformed");
    }
    return true;
}

bool CallbackStorageAdapter::getBlob(const std::string& cid,
                                     std::vector<std::uint8_t>& bytes_out,
                                     std::string& error_out) {
    bytes_out.clear();
    error_out.clear();
    if (!isValidCid(cid)) {
        return failWith(error_out, "malformed CID");
    }
    if (!get_fn_) {
        return failWith(error_out, "storage get callback is not configured");
    }

    std::string host_error;
    if (!get_fn_(cid, bytes_out, host_error)) {
        wipeAndClear(bytes_out);
        return failWith(error_out, host_error.empty() ? std::string("storage get callback failed")
                                                      : host_error);
    }
    // Bound what a hostile or buggy gateway can make this process hash.
    if (bytes_out.size() > kMaxCallbackBlobBytes) {
        wipeAndClear(bytes_out);
        return failWith(error_out, "blob exceeds the storage sanity cap: " + cid);
    }

    // Fail closed: a gateway that returns substituted bytes must not be able to
    // inject content. Wipe before the buffer is released.
    if (std::string(kCidPrefix) + sha256Hex(bytes_out) != cid) {
        wipeAndClear(bytes_out);
        return failWith(error_out, "blob content does not match its CID: " + cid);
    }
    return true;
}

bool CallbackStorageAdapter::hasBlob(const std::string& cid) const {
    if (!isValidCid(cid) || !has_fn_) {
        return false;
    }
    return has_fn_(cid);
}

bool CallbackStorageAdapter::verifyBlob(const std::string& cid) const {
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

}  // namespace kindesk
