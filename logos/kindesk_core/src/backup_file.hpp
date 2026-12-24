// One-file encrypted KinDesk backup (`.kindesk-backup`).
//
// Format: magic "KDBF" | version 1 (1 byte) | header_len (4 BE) | header JSON |
// SHA-256(everything before) | blobs concatenated in header order.
//
// Blobs are the frozen sealed envelopes from Storage, byte for byte. The file
// leaks only blob count, sizes, date and epoch; nothing is readable without the
// 24-word recovery phrase.
#pragma once

#include <cstddef>
#include <cstdint>
#include <map>
#include <string>
#include <vector>

#include "storage_adapter.hpp"

namespace kindesk {

constexpr const char* kBackupFileMagic = "KDBF";
constexpr const std::size_t kBackupFileMagicLength = 4;
constexpr std::uint8_t kBackupFileVersion = 1;
constexpr std::size_t kBackupFileMaxHeaderBytes = 64u << 20;
constexpr std::size_t kBackupFileMaxBlobBytes = 64u << 20;
constexpr std::size_t kBackupFileFixedHeaderBytes =
    kBackupFileMagicLength + 1 + 4 + 32;  // magic + version + len + hash

struct BackupFileHeader {
    std::uint64_t created_at_ms = 0;
    std::uint32_t epoch = 0;
    std::string manifest_cid;
    std::vector<std::string> recovery_wrap_cids;
};

/// Verifies every ordered blob in `source`, then writes them to an encrypted
/// backup file without ever overwriting `dest_path`. Holds one blob in memory.
bool writeBackupFile(StorageAdapter& source, const BackupFileHeader& header,
                     const std::vector<std::string>& ordered_cids,
                     const std::string& dest_path, std::string& error_out);

/// Read-only StorageAdapter over a `.kindesk-backup` file.
class BackupFileAdapter : public StorageAdapter {
public:
    BackupFileAdapter() = default;
    ~BackupFileAdapter() override;

    BackupFileAdapter(const BackupFileAdapter&) = delete;
    BackupFileAdapter& operator=(const BackupFileAdapter&) = delete;

    /// Opens, validates the fixed header, header hash and header JSON, and
    /// checks that the blob sizes add up exactly to the file size.
    bool open(const std::string& path, std::string& error_out);

    bool putBlob(std::span<const std::uint8_t> sealed_bytes, std::string& cid_out,
                 std::string& error_out) override;
    bool getBlob(const std::string& cid, std::vector<std::uint8_t>& bytes_out,
                 std::string& error_out) override;
    bool hasBlob(const std::string& cid) const override;
    bool verifyBlob(const std::string& cid) const override;

    const std::string& manifestCid() const { return manifest_cid_; }
    const std::vector<std::string>& recoveryWrapCids() const { return recovery_wrap_cids_; }
    std::uint64_t createdAtMs() const { return created_at_ms_; }
    std::uint32_t epoch() const { return epoch_; }

private:
    struct BlobEntry {
        std::string cid;
        std::uint64_t size = 0;
        std::uint64_t offset = 0;
    };

    void reset();

    int fd_ = -1;
    std::uint64_t file_size_ = 0;
    std::uint64_t created_at_ms_ = 0;
    std::uint32_t epoch_ = 0;
    std::string manifest_cid_;
    std::vector<std::string> recovery_wrap_cids_;
    std::vector<BlobEntry> blobs_;
    std::map<std::string, std::size_t> index_by_cid_;
};

}  // namespace kindesk
