#include "storage_adapter.hpp"

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <string>
#include <vector>

#include <dirent.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#include "crypto.hpp"

namespace kindesk {
namespace {

constexpr std::size_t kMaxBlobBytes = 64u << 20;  // 64 MiB sanity cap
constexpr const char* kLatestManifestName = "latest_manifest.cid";

std::string errnoText(const std::string& what) {
    return what + ": " + std::strerror(errno);
}

bool fail(std::string& error_out, const std::string& message) {
    error_out = message;
    return false;
}

/// Creates `path` as a 0700 directory, or accepts an existing private one. A
/// symlink, a foreign owner or a group/world-accessible directory is refused.
bool ensurePrivateDir(const std::string& path, std::string& error_out) {
    const int existing = ::open(path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (existing >= 0) {
        struct stat st {};
        const bool stat_ok = ::fstat(existing, &st) == 0;
        ::close(existing);
        if (!stat_ok) {
            return fail(error_out, errnoText("fstat " + path));
        }
        if (st.st_uid != ::geteuid()) {
            return fail(error_out, "refusing to use a directory owned by another user: " + path);
        }
        if ((st.st_mode & 0777) & 0077) {
            return fail(error_out,
                        "refusing to use a group/world-accessible directory: " + path);
        }
        return true;
    }
    if (errno == ELOOP || errno == ENOTDIR) {
        struct stat link_st {};
        if (::lstat(path.c_str(), &link_st) == 0 && S_ISLNK(link_st.st_mode)) {
            return fail(error_out, "refusing to follow a symlink: " + path);
        }
        return fail(error_out, errnoText("open " + path));
    }
    if (errno != ENOENT) {
        return fail(error_out, errnoText("open " + path));
    }
    if (::mkdir(path.c_str(), 0700) != 0) {
        if (errno == EEXIST) {
            return fail(error_out, "refusing to use a directory that appeared concurrently: " +
                                       path);
        }
        return fail(error_out, errnoText("mkdir(0700) " + path));
    }
    const int created = ::open(path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (created < 0) {
        return fail(error_out, errnoText("open " + path));
    }
    struct stat created_st {};
    const bool stat_ok = ::fstat(created, &created_st) == 0;
    const bool chmod_ok = ::fchmod(created, 0700) == 0;
    ::close(created);
    if (!stat_ok || !chmod_ok) {
        return fail(error_out, errnoText("fchmod(0700) " + path));
    }
    if (created_st.st_uid != ::geteuid()) {
        return fail(error_out, "refusing to use a directory owned by another user: " + path);
    }
    return true;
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

}  // namespace

bool isValidCid(const std::string& cid) {
    if (cid.size() != kCidLength || cid.compare(0, kCidPrefixLength, kCidPrefix) != 0) {
        return false;
    }
    for (std::size_t i = kCidPrefixLength; i < cid.size(); ++i) {
        const char c = cid[i];
        const bool hex = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
        if (!hex) {
            return false;
        }
    }
    return true;
}

bool isValidRemoteStorageCid(const std::string& remote_cid) {
    if (remote_cid.empty() || remote_cid.size() > kMaxRemoteStorageCidLength) {
        return false;
    }
    for (const char c : remote_cid) {
        const bool allowed = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') ||
                             (c >= 'A' && c <= 'Z') || c == '_' || c == '-';
        if (!allowed) {
            return false;
        }
    }
    return true;
}

bool splitStorageLocator(const std::string& locator, std::string& local_cid_out,
                         std::string& remote_cid_out) {
    local_cid_out.clear();
    remote_cid_out.clear();
    const std::size_t at = locator.find('@');
    if (at == std::string::npos) {
        if (!isValidCid(locator)) {
            return false;
        }
        local_cid_out = locator;
        return true;
    }
    if (locator.find('@', at + 1) != std::string::npos) {
        return false;
    }
    const std::string local = locator.substr(0, at);
    const std::string remote = locator.substr(at + 1);
    if (!isValidCid(local) || !isValidRemoteStorageCid(remote)) {
        return false;
    }
    local_cid_out = local;
    remote_cid_out = remote;
    return true;
}

bool isValidStorageLocator(const std::string& locator) {
    std::string local;
    std::string remote;
    return splitStorageLocator(locator, local, remote);
}

std::string formatStorageLocator(const std::string& local_cid, const std::string& remote_cid) {
    if (!isValidCid(local_cid)) {
        return std::string();
    }
    if (remote_cid.empty()) {
        return local_cid;
    }
    if (!isValidRemoteStorageCid(remote_cid)) {
        return std::string();
    }
    return local_cid + "@" + remote_cid;
}

LocalDirStorageAdapter::LocalDirStorageAdapter(std::string root_dir)
    : root_dir_(std::move(root_dir)) {
    std::string ignored;
    ensurePrivateDir(root_dir_, ignored);
}

std::string LocalDirStorageAdapter::shardDir(const std::string& cid) const {
    return root_dir_ + "/" + cid.substr(kCidPrefixLength, 2);
}

std::string LocalDirStorageAdapter::blobPath(const std::string& cid) const {
    return shardDir(cid) + "/" + cid;
}

std::string LocalDirStorageAdapter::blobPathForCid(const std::string& cid) const {
    if (!isValidCid(cid)) {
        return std::string();
    }
    return blobPath(cid);
}

bool LocalDirStorageAdapter::putBlob(std::span<const std::uint8_t> sealed_bytes,
                                     std::string& cid_out, std::string& error_out) {
    cid_out.clear();
    error_out.clear();
    if (sealed_bytes.empty()) {
        return fail(error_out, "refusing to store an empty blob");
    }
    if (sealed_bytes.size() > kMaxBlobBytes) {
        return fail(error_out, "sealed blob exceeds the local storage cap");
    }
    if (!ensurePrivateDir(root_dir_, error_out)) {
        return false;
    }

    const std::string cid = std::string(kCidPrefix) + sha256Hex(sealed_bytes);
    if (!isValidCid(cid)) {
        return fail(error_out, "computed CID is malformed");
    }
    if (!ensurePrivateDir(shardDir(cid), error_out)) {
        return false;
    }

    std::array<std::uint8_t, 8> suffix{};
    std::string error;
    if (!randomBytes(suffix.data(), suffix.size(), &error)) {
        return fail(error_out, "failed to generate a temporary blob name: " + error);
    }
    const std::string temp_path = shardDir(cid) + "/.tmp-" + toHex(suffix);
    const std::string final_path = blobPath(cid);

    const int fd = ::open(temp_path.c_str(),
                          O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) {
        return fail(error_out, errnoText("open " + temp_path));
    }
    bool ok = writeAll(fd, sealed_bytes.data(), sealed_bytes.size());
    ok = (::fchmod(fd, 0600) == 0) && ok;
    ok = (::fsync(fd) == 0) && ok;
    ok = (::close(fd) == 0) && ok;
    if (!ok) {
        const std::string reason = errnoText("write " + temp_path);
        ::unlink(temp_path.c_str());
        return fail(error_out, reason);
    }
    if (::rename(temp_path.c_str(), final_path.c_str()) != 0) {
        const std::string reason = errnoText("rename " + temp_path);
        ::unlink(temp_path.c_str());
        return fail(error_out, reason);
    }

    cid_out = cid;
    return true;
}

bool LocalDirStorageAdapter::getBlob(const std::string& cid,
                                     std::vector<std::uint8_t>& bytes_out,
                                     std::string& error_out) {
    bytes_out.clear();
    error_out.clear();
    std::string local_cid;
    std::string remote_cid;
    if (!splitStorageLocator(cid, local_cid, remote_cid)) {
        return fail(error_out, "malformed CID");
    }
    const std::string path = blobPath(local_cid);
    const int fd = ::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return fail(error_out, errnoText("open " + path));
    }
    struct stat st {};
    if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode)) {
        ::close(fd);
        return fail(error_out, "refusing to read a blob that is not a regular file: " + path);
    }
    if (st.st_size <= 0 || static_cast<std::size_t>(st.st_size) > kMaxBlobBytes) {
        ::close(fd);
        return fail(error_out, "blob size is outside the accepted range: " + path);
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
        ::close(fd);
        return fail(error_out, errnoText("read " + path));
    }
    ::close(fd);

    // Fail closed: the bytes must hash back to the CID that was requested.
    if (std::string(kCidPrefix) + sha256Hex(bytes) != local_cid) {
        bytes.clear();
        return fail(error_out, "blob content does not match its CID: " + cid);
    }
    bytes_out = std::move(bytes);
    return true;
}

bool LocalDirStorageAdapter::hasBlob(const std::string& cid) const {
    std::string local_cid;
    std::string remote_cid;
    if (!splitStorageLocator(cid, local_cid, remote_cid)) {
        return false;
    }
    struct stat st {};
    if (::lstat(blobPath(local_cid).c_str(), &st) != 0) {
        return false;
    }
    return S_ISREG(st.st_mode);
}

bool LocalDirStorageAdapter::verifyBlob(const std::string& cid) const {
    std::string local_cid;
    std::string remote_cid;
    if (!splitStorageLocator(cid, local_cid, remote_cid)) {
        return false;
    }
    const std::string path = blobPath(local_cid);
    const int fd = ::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return false;
    }
    struct stat st {};
    if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size <= 0 ||
        static_cast<std::size_t>(st.st_size) > kMaxBlobBytes) {
        ::close(fd);
        return false;
    }

    Sha256Hasher hasher;
    std::vector<std::uint8_t> buffer(64u * 1024u);
    bool ok = true;
    while (ok) {
        const ssize_t n = ::read(fd, buffer.data(), buffer.size());
        if (n > 0) {
            ok = hasher.update(
                std::span<const std::uint8_t>(buffer.data(), static_cast<std::size_t>(n)));
            continue;
        }
        if (n == 0) {
            break;
        }
        if (errno != EINTR) {
            ok = false;
        }
    }
    ::close(fd);
    if (!ok) {
        return false;
    }
    std::string digest;
    if (!hasher.finalHex(digest)) {
        return false;
    }
    return std::string(kCidPrefix) + digest == local_cid;
}

std::vector<std::string> LocalDirStorageAdapter::listAllCids() const {
    std::vector<std::string> cids;
    DIR* root = ::opendir(root_dir_.c_str());
    if (root == nullptr) {
        return cids;
    }
    while (const dirent* shard = ::readdir(root)) {
        const std::string shard_name = shard->d_name;
        if (shard_name == "." || shard_name == "..") {
            continue;
        }
        DIR* shard_dir = ::opendir((root_dir_ + "/" + shard_name).c_str());
        if (shard_dir == nullptr) {
            continue;
        }
        while (const dirent* entry = ::readdir(shard_dir)) {
            const std::string name = entry->d_name;
            if (isValidCid(name)) {
                cids.push_back(name);
            }
        }
        ::closedir(shard_dir);
    }
    ::closedir(root);
    std::sort(cids.begin(), cids.end());
    return cids;
}

bool LocalDirStorageAdapter::saveLatestManifestCid(const std::string& cid,
                                                   std::string& error_out) const {
    error_out.clear();
    if (!isValidStorageLocator(cid)) {
        return fail(error_out, "malformed manifest CID");
    }
    const std::string path = root_dir_ + "/" + kLatestManifestName;
    const std::string temp_path = path + ".tmp";
    const int fd = ::open(temp_path.c_str(),
                          O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) {
        return fail(error_out, errnoText("open " + temp_path));
    }
    const std::string payload = cid + "\n";
    bool ok = writeAll(fd, reinterpret_cast<const std::uint8_t*>(payload.data()),
                       payload.size());
    ok = (::fchmod(fd, 0600) == 0) && ok;
    ok = (::close(fd) == 0) && ok;
    if (!ok) {
        const std::string reason = errnoText("write " + temp_path);
        ::unlink(temp_path.c_str());
        return fail(error_out, reason);
    }
    if (::rename(temp_path.c_str(), path.c_str()) != 0) {
        const std::string reason = errnoText("rename " + temp_path);
        ::unlink(temp_path.c_str());
        return fail(error_out, reason);
    }
    return true;
}

bool LocalDirStorageAdapter::loadLatestManifestCid(std::string& cid_out,
                                                   std::string& error_out) const {
    cid_out.clear();
    error_out.clear();
    const std::string path = root_dir_ + "/" + kLatestManifestName;
    const int fd = ::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return fail(error_out, errnoText("open " + path));
    }
    char buffer[kCidLength + 1 + kMaxRemoteStorageCidLength + 4];
    const ssize_t n = ::read(fd, buffer, sizeof(buffer));
    ::close(fd);
    if (n <= 0) {
        return fail(error_out, "latest manifest pointer is empty");
    }
    std::string raw(buffer, static_cast<std::size_t>(n));
    while (!raw.empty() && (raw.back() == '\n' || raw.back() == '\r')) {
        raw.pop_back();
    }
    if (!isValidStorageLocator(raw)) {
        return fail(error_out, "latest manifest pointer does not hold a valid CID");
    }
    cid_out = raw;
    return true;
}

}  // namespace kindesk
