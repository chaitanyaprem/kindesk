// Encrypted, deduplicated backups of a KinDesk vault and the matching restore.
//
// Only sealed bytes reach `StorageAdapter` (invariant 1), and every object name
// is a CID over those sealed bytes (invariant 2). Chunks are padded to a fixed
// size so their length leaks nothing about the plaintext, and identical files
// are uploaded once.
#pragma once

#include <cstddef>
#include <cstdint>
#include <map>
#include <string>
#include <vector>

#include "crypto.hpp"
#include "storage_adapter.hpp"

namespace kindesk {

class EngineSupervisor;

struct BackupResult {
    std::string manifest_cid;
    std::uint32_t epoch = 0;
    std::size_t db_chunks = 0;
    std::size_t files_count = 0;
    std::size_t chunks_uploaded = 0;
    std::size_t chunks_reused = 0;
};

struct RestoreResult {
    std::uint32_t epoch = 0;
    std::size_t db_size = 0;
    std::size_t files_restored = 0;
};

class BackupManager {
public:
    /// 256 KiB chunks: a 2 GB DICOM zip is ~8 192 chunks, and the fixed padded
    /// size hides the exact plaintext length.
    static constexpr std::size_t kDefaultChunkPlaintextBytes = 256u * 1024u;
    /// Manifests are padded to multiples of 64 KiB so their length leaks little.
    static constexpr std::size_t kManifestBlockBytes = 64u * 1024u;

    /// Recovery mode: every epoch key is derived deterministically from
    /// `root_key`. Use this only when the holder legitimately keeps the offline
    /// 24-word `HouseholdRootKey` (paper recovery, single-device setups).
    BackupManager(StorageAdapter& storage, const HouseholdRootKey& root_key,
                  std::uint32_t epoch = 1,
                  std::size_t chunk_size = kDefaultChunkPlaintextBytes);

    /// Device mode: only the epoch keys in `keyring` can be used. A backup or a
    /// restore at an epoch the keyring does not hold fails closed — a removed
    /// device cannot open a later epoch, because those epoch keys are random
    /// and are not derivable from anything it still holds.
    BackupManager(StorageAdapter& storage, const EpochKeyring& keyring,
                  std::uint32_t epoch = 1,
                  std::size_t chunk_size = kDefaultChunkPlaintextBytes);

    /// Backs up an already-staged snapshot described by the engine's snapshot
    /// JSON, reading the staged database and vault files from `data_dir`.
    bool createBackupFromSnapshotJson(const std::string& snapshot_json,
                                      const std::string& data_dir, BackupResult& result_out,
                                      std::string& error_out);

    /// Asks the running engine for a snapshot, backs it up, and ALWAYS deletes
    /// the staging directory again — including when sealing or upload fails.
    bool createBackupFromEngine(const EngineSupervisor& supervisor, BackupResult& result_out,
                                std::string& error_out);

    /// Restores `manifest_cid` into `target_data_dir`, refusing any epoch below
    /// `min_allowed_epoch` (revocation is forward-only).
    ///
    /// The restore is atomic: everything is materialised and verified inside a
    /// private staging directory and only then moved into place, so a failure
    /// at any point leaves NO `kindesk.db`, NO `files/` and no staging
    /// directory behind, and a retry after repairing storage succeeds cleanly.
    bool restoreBackupToDir(const std::string& manifest_cid, const std::string& target_data_dir,
                            std::uint32_t min_allowed_epoch, RestoreResult& result_out,
                            std::string& error_out);

    /// Seeds the dedup index from a previous manifest, so a second backup of an
    /// unchanged vault reuses the chunks already on Storage.
    bool loadDedupFromManifest(const std::string& manifest_cid, std::string& error_out);

    /// Opens the manifest and returns every distinct chunk locator it needs
    /// (database first, then each vault file in manifest order), stable and
    /// de-duplicated.
    bool listBackupBlobs(const std::string& manifest_cid,
                         std::vector<std::string>& chunk_cids_out, std::string& error_out);

    std::uint32_t epoch() const { return epoch_; }
    std::size_t chunkSize() const { return chunk_size_; }

private:
    std::string dedupKey(std::uint32_t epoch, const std::string& sha256, std::size_t size) const;
    /// The backup KEK for `epoch`, from the keyring (device mode) or derived
    /// from the root key (recovery mode). Fails closed when the epoch is not
    /// available.
    bool backupSubKey(std::uint32_t epoch, SubKey& out, std::string* error_out) const;

    StorageAdapter& storage_;
    const HouseholdRootKey* root_key_ = nullptr;
    const EpochKeyring* keyring_ = nullptr;
    std::uint32_t epoch_;
    std::size_t chunk_size_;
    /// `(epoch, sha256, size) -> chunk CIDs`, in memory only.
    std::map<std::string, std::vector<std::string>> dedup_;
};

/// Atomically puts `staged_dir` in the place of `live_dir`. When `live_dir`
/// exists the two are exchanged, so afterwards `staged_dir` holds the previous
/// contents for the caller to remove; otherwise `staged_dir` is moved. Both must
/// be on one filesystem. On failure neither directory has changed.
bool replaceDirectory(const std::string& staged_dir, const std::string& live_dir,
                      std::string& error_out);

/// True when a Storage download error is transient — a Logos Storage P2P miss
/// that may resolve if the restore is retried shortly: no result, a timeout,
/// "not found", or "no providers".
///
/// A wrong phrase, a digest mismatch or a wrong epoch is never transient, so a
/// caller that classifies before retrying still fails closed on those. The
/// match is a pure, SDK-free string test, unit-tested directly.
bool isTransientDownloadError(const std::string& error);

}  // namespace kindesk
