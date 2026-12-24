// Content-addressed blob storage for sealed KinDesk objects.
//
// Invariant 1: only sealed bytes ever reach Storage. Invariant 2: a CID is
// `"kdc1_" + hex(sha256(sealed_bytes))` — never derived from a name, a date or a
// title — so the object names on Storage leak nothing about the vault.
#pragma once

#include <cstddef>
#include <cstdint>
#include <span>
#include <string>
#include <string_view>
#include <vector>

namespace kindesk {

constexpr const char* kCidPrefix = "kdc1_";

/// Error prefix returned by the LAN blob exchange when a valid sync blob is
/// waiting for LAN peers or Storage and may be retried.
inline constexpr const char* kBlobPendingErrorPrefix = "sync blob pending";
inline bool isBlobPendingError(std::string_view error) {
    return error.rfind(kBlobPendingErrorPrefix, 0) == 0;
}
constexpr std::size_t kCidPrefixLength = 5;
constexpr std::size_t kCidHexLength = 64;
constexpr std::size_t kCidLength = kCidPrefixLength + kCidHexLength;
/// Longest accepted remote storage-provider CID.
constexpr std::size_t kMaxRemoteStorageCidLength = 128;

/// True only for exactly `"kdc1_"` followed by 64 lowercase hex characters.
bool isValidCid(const std::string& cid);

/// True for 1..128 ASCII characters of [A-Za-z0-9_-] (no whitespace, '/', '.', '@').
bool isValidRemoteStorageCid(const std::string& remote_cid);

/// True for either a plain `kdc1_<64hex>` CID or a paired locator
/// `kdc1_<64hex>@<remote_cid>`.
bool isValidStorageLocator(const std::string& locator);

/// Splits a valid locator into its mandatory `kdc1_<64hex>` local CID and
/// optional `remote_cid` (empty for plain `kdc1_...`). Fails closed on any
/// malformed input, clearing both outputs.
bool splitStorageLocator(const std::string& locator, std::string& local_cid_out,
                         std::string& remote_cid_out);

/// Formats `local_cid` (when `remote_cid` is empty) or
/// `local_cid + "@" + remote_cid`. Returns empty string if either is invalid.
std::string formatStorageLocator(const std::string& local_cid, const std::string& remote_cid);

class StorageAdapter {
public:
    virtual ~StorageAdapter() = default;

    /// Stores `sealed_bytes` and returns the CID they are addressed by.
    virtual bool putBlob(std::span<const std::uint8_t> sealed_bytes, std::string& cid_out,
                         std::string& error_out) = 0;
    /// Fetches a blob, failing closed when the bytes do not hash to `cid`.
    virtual bool getBlob(const std::string& cid, std::vector<std::uint8_t>& bytes_out,
                         std::string& error_out) = 0;
    virtual bool hasBlob(const std::string& cid) const = 0;
    /// True when `cid` is stored AND its bytes still hash back to it. Dedup
    /// reuse must go through this, never through `hasBlob()` alone, so a
    /// corrupted stored chunk is detected and re-uploaded instead of reused.
    virtual bool verifyBlob(const std::string& cid) const { return hasBlob(cid); }
    /// True when `locator` can be fetched by another device (not a local-only
    /// fallback). Defaults to `isValidStorageLocator(locator)` for shared local
    /// adapters; remote-capable adapters override this to require `@<remote_cid>`.
    virtual bool isRemotelyFetchableLocator(const std::string& locator) const {
        return isValidStorageLocator(locator);
    }
};

/// Filesystem-backed adapter: `<root>/<cid[5..7]>/<cid>`, 0700 directories and
/// 0600 files written atomically (temp file + `rename`).
class LocalDirStorageAdapter : public StorageAdapter {
public:
    /// Creates (or adopts) `root_dir` as a private 0700 directory.
    explicit LocalDirStorageAdapter(std::string root_dir);

    bool putBlob(std::span<const std::uint8_t> sealed_bytes, std::string& cid_out,
                 std::string& error_out) override;
    bool getBlob(const std::string& cid, std::vector<std::uint8_t>& bytes_out,
                 std::string& error_out) override;
    bool hasBlob(const std::string& cid) const override;
    /// Streams the blob file and verifies `"kdc1_" + sha256Hex(bytes) == cid`.
    bool verifyBlob(const std::string& cid) const override;

    /// Every valid CID currently stored, sorted. For tests and audit.
    std::vector<std::string> listAllCids() const;
    const std::string& rootDir() const { return root_dir_; }

    /// Filesystem path of `cid` inside this adapter, or empty when `cid` is
    /// not a valid `kdc1_<64hex>` CID.
    std::string blobPathForCid(const std::string& cid) const;

    /// Optional local "latest manifest" pointer. A manual CID paste never needs
    /// it: restore takes a CID directly.
    bool saveLatestManifestCid(const std::string& cid, std::string& error_out) const;
    bool loadLatestManifestCid(std::string& cid_out, std::string& error_out) const;

private:
    std::string blobPath(const std::string& cid) const;
    std::string shardDir(const std::string& cid) const;

    std::string root_dir_;
};

}  // namespace kindesk
