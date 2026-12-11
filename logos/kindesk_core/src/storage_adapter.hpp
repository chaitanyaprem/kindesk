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
#include <vector>

namespace kindesk {

constexpr const char* kCidPrefix = "kdc1_";
constexpr std::size_t kCidPrefixLength = 5;
constexpr std::size_t kCidHexLength = 64;
constexpr std::size_t kCidLength = kCidPrefixLength + kCidHexLength;

/// True only for exactly `"kdc1_"` followed by 64 lowercase hex characters.
bool isValidCid(const std::string& cid);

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
