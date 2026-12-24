#include "backup_file.hpp"

#include <algorithm>
#include <array>
#include <cerrno>
#include <cstdio>
#include <cstring>
#include <set>
#include <string>
#include <utility>
#include <vector>

#include <fcntl.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/types.h>
#include <unistd.h>

#include "crypto.hpp"
#include "json_min.hpp"

namespace kindesk {
namespace {

std::string errnoText(const std::string& what) {
    return what + ": " + std::strerror(errno);
}

bool fail(std::string& error_out, const std::string& message) {
    error_out = message;
    return false;
}

bool readExactAt(int fd, std::uint64_t offset, std::uint8_t* out, std::size_t size) {
    std::size_t filled = 0;
    while (filled < size) {
        const ssize_t n = ::pread(fd, out + filled, size - filled,
                                  static_cast<off_t>(offset + filled));
        if (n > 0) {
            filled += static_cast<std::size_t>(n);
            continue;
        }
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n == 0) {
            return false;
        }
        return false;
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

void appendBe32(std::vector<std::uint8_t>& out, std::uint32_t value) {
    out.push_back(static_cast<std::uint8_t>((value >> 24) & 0xff));
    out.push_back(static_cast<std::uint8_t>((value >> 16) & 0xff));
    out.push_back(static_cast<std::uint8_t>((value >> 8) & 0xff));
    out.push_back(static_cast<std::uint8_t>(value & 0xff));
}

std::uint32_t readBe32(const std::uint8_t* bytes) {
    return (static_cast<std::uint32_t>(bytes[0]) << 24) |
           (static_cast<std::uint32_t>(bytes[1]) << 16) |
           (static_cast<std::uint32_t>(bytes[2]) << 8) |
           static_cast<std::uint32_t>(bytes[3]);
}

std::string jsonEscape(const std::string& value) {
    std::string out;
    out.reserve(value.size() + 8);
    for (const char raw : value) {
        const unsigned char c = static_cast<unsigned char>(raw);
        if (c == '"' || c == '\\') {
            out.push_back('\\');
            out.push_back(raw);
        } else if (c < 0x20) {
            char buffer[8];
            std::snprintf(buffer, sizeof(buffer), "\\u%04x", c);
            out += buffer;
        } else {
            out.push_back(raw);
        }
    }
    return out;
}

/// Normalises a local or paired locator to its local `kdc1_<64hex>` CID.
bool localCid(const std::string& locator, std::string& local_out) {
    std::string remote;
    if (!splitStorageLocator(locator, local_out, remote)) {
        local_out.clear();
        return false;
    }
    return true;
}

std::string buildHeaderJson(const BackupFileHeader& header,
                            const std::vector<std::string>& header_cids,
                            const std::vector<std::uint64_t>& sizes) {
    std::string json;
    json.reserve(256 + header_cids.size() * 100);
    json += "{\"created_at_ms\":";
    json += std::to_string(header.created_at_ms);
    json += ",\"epoch\":";
    json += std::to_string(header.epoch);
    json += ",\"manifest_cid\":\"";
    json += jsonEscape(header.manifest_cid);
    json += "\",\"recovery_wrap_cids\":[";
    for (std::size_t i = 0; i < header.recovery_wrap_cids.size(); ++i) {
        if (i > 0) {
            json += ',';
        }
        json += '"';
        json += jsonEscape(header.recovery_wrap_cids[i]);
        json += '"';
    }
    json += "],\"blobs\":[";
    for (std::size_t i = 0; i < header_cids.size(); ++i) {
        if (i > 0) {
            json += ',';
        }
        json += "{\"cid\":\"";
        json += jsonEscape(header_cids[i]);
        json += "\",\"size\":";
        json += std::to_string(sizes[i]);
        json += '}';
    }
    json += "]}";
    return json;
}

class TempPathGuard {
public:
    explicit TempPathGuard(std::string path) : path_(std::move(path)) {}
    ~TempPathGuard() {
        if (armed_ && !path_.empty()) {
            ::unlink(path_.c_str());
        }
    }
    TempPathGuard(const TempPathGuard&) = delete;
    TempPathGuard& operator=(const TempPathGuard&) = delete;
    void release() { armed_ = false; }

private:
    std::string path_;
    bool armed_ = true;
};

class FdGuard {
public:
    explicit FdGuard(int fd) : fd_(fd) {}
    ~FdGuard() {
        if (fd_ >= 0) {
            ::close(fd_);
        }
    }
    FdGuard(const FdGuard&) = delete;
    FdGuard& operator=(const FdGuard&) = delete;
    int release() {
        const int fd = fd_;
        fd_ = -1;
        return fd;
    }

private:
    int fd_;
};

/// Gives `partial_path` its final name without ever replacing a file. FAT and
/// exFAT (most USB sticks) have no hard links, so there the check and the rename
/// are two steps.
bool publishWithoutOverwrite(const std::string& partial_path, const std::string& dest_path,
                             std::string& error_out) {
    if (::link(partial_path.c_str(), dest_path.c_str()) == 0) {
        (void)::unlink(partial_path.c_str());
        return true;
    }
    if (errno != EPERM && errno != ENOTSUP && errno != EOPNOTSUPP && errno != ENOSYS) {
        return fail(error_out, errnoText("publish " + dest_path));
    }
    struct stat st {};
    if (::lstat(dest_path.c_str(), &st) == 0 || errno != ENOENT) {
        return fail(error_out, "refusing to overwrite an existing backup file");
    }
    if (::rename(partial_path.c_str(), dest_path.c_str()) != 0) {
        return fail(error_out, errnoText("publish " + dest_path));
    }
    return true;
}

/// Reads one source blob and proves it is the one the header names.
bool readSourceBlob(StorageAdapter& source, const std::string& locator, const std::string& local,
                    std::vector<std::uint8_t>& blob_out, std::string& error_out) {
    if (!source.getBlob(locator, blob_out, error_out)) {
        return false;
    }
    if (blob_out.empty() || blob_out.size() > kBackupFileMaxBlobBytes) {
        return fail(error_out, "a source blob size is outside the accepted range");
    }
    if (std::string(kCidPrefix) + sha256Hex(blob_out) != local) {
        return fail(error_out, "a source blob does not match its CID");
    }
    return true;
}

}  // namespace

bool writeBackupFile(StorageAdapter& source, const BackupFileHeader& header,
                     const std::vector<std::string>& ordered_cids,
                     const std::string& dest_path, std::string& error_out) {
    error_out.clear();
    if (dest_path.empty() || dest_path.find('\0') != std::string::npos ||
        dest_path.back() == '/') {
        return fail(error_out, "backup destination path is invalid");
    }
    if (header.epoch == 0) {
        return fail(error_out, "backup file header has no usable epoch");
    }

    BackupFileHeader local_header = header;
    std::string local;
    if (!localCid(header.manifest_cid, local)) {
        return fail(error_out, "manifest CID is malformed");
    }
    local_header.manifest_cid = local;
    local_header.recovery_wrap_cids.clear();
    {
        std::set<std::string> seen_wraps;
        for (const std::string& wrap : header.recovery_wrap_cids) {
            if (!localCid(wrap, local)) {
                return fail(error_out, "a recovery wrap CID is malformed");
            }
            if (!seen_wraps.insert(local).second) {
                return fail(error_out, "duplicate recovery wrap CID in the header");
            }
            local_header.recovery_wrap_cids.push_back(local);
        }
    }

    std::vector<std::string> fetch_locators;
    std::vector<std::string> header_cids;
    {
        std::set<std::string> seen_blobs;
        fetch_locators.reserve(ordered_cids.size());
        header_cids.reserve(ordered_cids.size());
        for (const std::string& locator : ordered_cids) {
            if (!localCid(locator, local)) {
                return fail(error_out, "a backup blob CID is malformed");
            }
            if (!seen_blobs.insert(local).second) {
                return fail(error_out, "duplicate CIDs in the backup blob list");
            }
            fetch_locators.push_back(locator);
            header_cids.push_back(local);
        }
    }

    {
        struct stat st {};
        if (::lstat(dest_path.c_str(), &st) == 0) {
            return fail(error_out, "refusing to overwrite an existing backup file");
        }
        if (errno != ENOENT) {
            return fail(error_out, errnoText("lstat " + dest_path));
        }
    }

    // First pass: the header lists every size, so measure (and verify) before
    // anything is written to the destination.
    std::vector<std::uint64_t> sizes;
    sizes.reserve(fetch_locators.size());
    std::uint64_t payload_total = 0;
    std::vector<std::uint8_t> blob;
    for (std::size_t index = 0; index < fetch_locators.size(); ++index) {
        if (!readSourceBlob(source, fetch_locators[index], header_cids[index], blob, error_out)) {
            return false;
        }
        payload_total += static_cast<std::uint64_t>(blob.size());
        sizes.push_back(static_cast<std::uint64_t>(blob.size()));
    }

    // Free-space check: blob total + 64 MiB headroom.
    {
        const std::string parent = [&]() {
            const std::size_t slash = dest_path.find_last_of('/');
            if (slash == std::string::npos) {
                return std::string(".");
            }
            if (slash == 0) {
                return std::string("/");
            }
            return dest_path.substr(0, slash);
        }();
        struct statvfs vfs {};
        if (::statvfs(parent.c_str(), &vfs) != 0) {
            return fail(error_out, errnoText("statvfs " + parent));
        }
        const std::uint64_t available =
            static_cast<std::uint64_t>(vfs.f_bavail) * static_cast<std::uint64_t>(vfs.f_frsize);
        const std::uint64_t headroom = 64u << 20;
        if (payload_total > UINT64_MAX - headroom ||
            available < payload_total + headroom) {
            return fail(error_out, "not enough free space to save the backup file");
        }
    }

    const std::string header_json = buildHeaderJson(local_header, header_cids, sizes);
    if (header_json.size() > kBackupFileMaxHeaderBytes) {
        return fail(error_out, "backup file header is too large");
    }
    std::vector<std::uint8_t> prefix;
    prefix.reserve(9 + header_json.size());
    prefix.insert(prefix.end(), kBackupFileMagic, kBackupFileMagic + kBackupFileMagicLength);
    prefix.push_back(kBackupFileVersion);
    appendBe32(prefix, static_cast<std::uint32_t>(header_json.size()));
    prefix.insert(prefix.end(), header_json.begin(), header_json.end());
    const std::array<std::uint8_t, 32> digest =
        sha256(std::span<const std::uint8_t>(prefix.data(), prefix.size()));

    const std::string partial_path = dest_path + ".partial";
    const int partial_fd = ::open(partial_path.c_str(),
                                  O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (partial_fd < 0) {
        return fail(error_out, errnoText("open " + partial_path));
    }
    TempPathGuard partial_guard(partial_path);
    {
        FdGuard partial_guard_fd(partial_fd);
        if (!writeAll(partial_fd, prefix.data(), prefix.size()) ||
            !writeAll(partial_fd, digest.data(), digest.size())) {
            return fail(error_out, errnoText("write " + partial_path));
        }
        for (std::size_t index = 0; index < fetch_locators.size(); ++index) {
            if (!readSourceBlob(source, fetch_locators[index], header_cids[index], blob,
                                error_out)) {
                return false;
            }
            if (blob.size() != sizes[index]) {
                return fail(error_out, "a source blob changed while it was being saved");
            }
            if (!writeAll(partial_fd, blob.data(), blob.size())) {
                return fail(error_out, errnoText("write " + partial_path));
            }
        }
        if (::fsync(partial_fd) != 0) {
            return fail(error_out, errnoText("write " + partial_path));
        }
    }
    if (!publishWithoutOverwrite(partial_path, dest_path, error_out)) {
        return false;
    }
    partial_guard.release();
    return true;
}

BackupFileAdapter::~BackupFileAdapter() { reset(); }

void BackupFileAdapter::reset() {
    if (fd_ >= 0) {
        ::close(fd_);
        fd_ = -1;
    }
    file_size_ = 0;
    created_at_ms_ = 0;
    epoch_ = 0;
    manifest_cid_.clear();
    recovery_wrap_cids_.clear();
    blobs_.clear();
    index_by_cid_.clear();
}

bool BackupFileAdapter::open(const std::string& path, std::string& error_out) {
    error_out.clear();
    reset();
    if (path.empty() || path.find('\0') != std::string::npos) {
        return fail(error_out, "backup file path is invalid");
    }
    const int fd = ::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK);
    if (fd < 0) {
        if (errno == ELOOP) {
            return fail(error_out, "refusing to open a symlink backup file");
        }
        if (errno == ENOENT || errno == ENOTDIR) {
            return fail(error_out, "The backup file was not found.");
        }
        if (errno == EACCES) {
            return fail(error_out, "KinDesk is not allowed to read this backup file.");
        }
        return fail(error_out, errnoText("open " + path));
    }
    FdGuard fd_guard(fd);
    struct stat st {};
    if (::fstat(fd, &st) != 0) {
        return fail(error_out, errnoText("fstat " + path));
    }
    if (!S_ISREG(st.st_mode) || st.st_size < 0) {
        return fail(error_out, "refusing to open a backup file that is not a regular file");
    }
    const std::uint64_t file_size = static_cast<std::uint64_t>(st.st_size);
    if (file_size < kBackupFileFixedHeaderBytes) {
        return fail(error_out, "backup file is truncated");
    }

    std::uint8_t fixed[9] = {};
    if (!readExactAt(fd, 0, fixed, sizeof(fixed))) {
        return fail(error_out, "backup file is truncated");
    }
    if (std::memcmp(fixed, kBackupFileMagic, kBackupFileMagicLength) != 0) {
        return fail(error_out, "not a KinDesk backup file");
    }
    const std::uint8_t version = fixed[kBackupFileMagicLength];
    if (version != kBackupFileVersion) {
        return fail(error_out,
                    "this backup file was made by a newer KinDesk (unsupported version " +
                        std::to_string(version) + ")");
    }
    const std::uint32_t header_len = readBe32(fixed + kBackupFileMagicLength + 1);
    if (header_len > kBackupFileMaxHeaderBytes) {
        return fail(error_out, "backup file header is too large");
    }
    const std::uint64_t header_offset = 9;
    const std::uint64_t hash_offset = header_offset + header_len;
    const std::uint64_t data_offset = hash_offset + 32;
    if (data_offset > file_size) {
        return fail(error_out, "backup file is truncated");
    }

    std::string header_json(header_len, '\0');
    if (header_len > 0 &&
        !readExactAt(fd, header_offset,
                     reinterpret_cast<std::uint8_t*>(header_json.data()), header_len)) {
        return fail(error_out, "backup file is truncated");
    }
    std::array<std::uint8_t, 32> stored_hash{};
    if (!readExactAt(fd, hash_offset, stored_hash.data(), stored_hash.size())) {
        return fail(error_out, "backup file is truncated");
    }
    std::array<std::uint8_t, 32> computed{};
    {
        Sha256Hasher hasher;
        if (!hasher.update(std::span<const std::uint8_t>(fixed, sizeof(fixed))) ||
            !hasher.update(std::span<const std::uint8_t>(
                reinterpret_cast<const std::uint8_t*>(header_json.data()),
                header_json.size())) ||
            !hasher.final(computed)) {
            return fail(error_out, "failed to verify the backup file header");
        }
    }
    if (std::memcmp(stored_hash.data(), computed.data(), stored_hash.size()) != 0) {
        return fail(error_out, "backup file header is damaged");
    }

    JsonValue root;
    JsonParser parser(header_json);
    std::string parse_error;
    if (!parser.parse(root, parse_error)) {
        return fail(error_out, "backup file header is malformed");
    }
    if (root.type != JsonValue::Type::Object) {
        return fail(error_out, "backup file header is not a JSON object");
    }
    std::size_t created_at = 0;
    std::size_t epoch = 0;
    std::string manifest_cid;
    if (!jsonSize(root, "created_at_ms", &created_at) ||
        !jsonSize(root, "epoch", &epoch) || epoch == 0 || epoch > 0xffffffffu ||
        !jsonString(root, "manifest_cid", &manifest_cid) || !isValidCid(manifest_cid)) {
        return fail(error_out, "backup file header is missing required fields");
    }
    const JsonValue* wraps = findMember(root, "recovery_wrap_cids");
    if (wraps == nullptr || wraps->type != JsonValue::Type::Array) {
        return fail(error_out, "backup file header has no recovery wrap list");
    }
    std::vector<std::string> recovery_wrap_cids;
    std::set<std::string> seen_wraps;
    for (const JsonValue& item : wraps->items) {
        if (item.type != JsonValue::Type::String || !isValidCid(item.text)) {
            return fail(error_out, "backup file header carries an invalid CID");
        }
        if (!seen_wraps.insert(item.text).second) {
            return fail(error_out, "backup file header carries a duplicate CID");
        }
        recovery_wrap_cids.push_back(item.text);
    }
    const JsonValue* blob_list = findMember(root, "blobs");
    if (blob_list == nullptr || blob_list->type != JsonValue::Type::Array) {
        return fail(error_out, "backup file header has no blob list");
    }
    std::vector<BlobEntry> blobs;
    std::map<std::string, std::size_t> index_by_cid;
    std::uint64_t offset = data_offset;
    for (const JsonValue& item : blob_list->items) {
        if (item.type != JsonValue::Type::Object) {
            return fail(error_out, "backup file blob entry is malformed");
        }
        std::string cid;
        std::size_t size = 0;
        if (!jsonString(item, "cid", &cid) || !isValidCid(cid) ||
            !jsonSize(item, "size", &size)) {
            return fail(error_out, "backup file blob entry is missing required fields");
        }
        if (size == 0 || size > kBackupFileMaxBlobBytes) {
            return fail(error_out, "backup file declares an unusable blob size");
        }
        if (index_by_cid.find(cid) != index_by_cid.end()) {
            return fail(error_out, "backup file carries a duplicate CID");
        }
        if (offset > file_size || static_cast<std::uint64_t>(size) > file_size - offset) {
            return fail(error_out, "backup file blob sizes do not match the file size");
        }
        BlobEntry entry;
        entry.cid = cid;
        entry.size = static_cast<std::uint64_t>(size);
        entry.offset = offset;
        index_by_cid[cid] = blobs.size();
        offset += entry.size;
        blobs.push_back(std::move(entry));
    }
    if (offset != file_size) {
        return fail(error_out, "backup file blob sizes do not match the file size");
    }

    fd_ = fd_guard.release();
    file_size_ = file_size;
    created_at_ms_ = static_cast<std::uint64_t>(created_at);
    epoch_ = static_cast<std::uint32_t>(epoch);
    manifest_cid_ = std::move(manifest_cid);
    recovery_wrap_cids_ = std::move(recovery_wrap_cids);
    blobs_ = std::move(blobs);
    index_by_cid_ = std::move(index_by_cid);
    return true;
}

bool BackupFileAdapter::putBlob(std::span<const std::uint8_t> sealed_bytes,
                                std::string& cid_out, std::string& error_out) {
    (void)sealed_bytes;
    cid_out.clear();
    return fail(error_out, "a backup file is read-only");
}

bool BackupFileAdapter::getBlob(const std::string& cid,
                                std::vector<std::uint8_t>& bytes_out,
                                std::string& error_out) {
    bytes_out.clear();
    error_out.clear();
    std::string local;
    std::string remote;
    if (!splitStorageLocator(cid, local, remote)) {
        return fail(error_out, "malformed CID");
    }
    if (fd_ < 0) {
        return fail(error_out, "backup file is not open");
    }
    const auto found = index_by_cid_.find(local);
    if (found == index_by_cid_.end()) {
        return fail(error_out, "blob is not present in this backup file");
    }
    const BlobEntry& entry = blobs_[found->second];
    std::vector<std::uint8_t> bytes(static_cast<std::size_t>(entry.size));
    if (!readExactAt(fd_, entry.offset, bytes.data(), bytes.size())) {
        bytes.clear();
        return fail(error_out, "the backup file is damaged");
    }
    if (std::string(kCidPrefix) + sha256Hex(bytes) != local) {
        bytes.clear();
        return fail(error_out, "the backup file is damaged");
    }
    bytes_out = std::move(bytes);
    return true;
}

bool BackupFileAdapter::hasBlob(const std::string& cid) const {
    std::string local;
    std::string remote;
    if (!splitStorageLocator(cid, local, remote)) {
        return false;
    }
    return fd_ >= 0 && index_by_cid_.find(local) != index_by_cid_.end();
}

bool BackupFileAdapter::verifyBlob(const std::string& cid) const {
    std::string local;
    std::string remote;
    if (!splitStorageLocator(cid, local, remote) || fd_ < 0) {
        return false;
    }
    const auto found = index_by_cid_.find(local);
    if (found == index_by_cid_.end()) {
        return false;
    }
    const BlobEntry& entry = blobs_[found->second];
    Sha256Hasher hasher;
    std::array<std::uint8_t, 64u * 1024u> buffer{};
    std::uint64_t remaining = entry.size;
    std::uint64_t offset = entry.offset;
    while (remaining > 0) {
        const std::size_t want =
            static_cast<std::size_t>(std::min<std::uint64_t>(remaining, buffer.size()));
        if (!readExactAt(fd_, offset, buffer.data(), want)) {
            return false;
        }
        if (!hasher.update(std::span<const std::uint8_t>(buffer.data(), want))) {
            return false;
        }
        offset += want;
        remaining -= want;
    }
    std::string digest;
    if (!hasher.finalHex(digest)) {
        return false;
    }
    return std::string(kCidPrefix) + digest == local;
}

}  // namespace kindesk
