// Spec B3: LAN-first exchange for offloaded large sync blobs.
//
// `SyncEngine` seals a large event into padded `KDL1` chunks and uploads them
// to Storage, putting only a small pointer event on Delivery. Fetching those
// chunks through Storage can take tens of seconds on a home network, so this
// exchange wraps the sync engine's storage adapter and lets the existing LAN
// file-transfer worker (`FileSyncWorker`) move `blob:<sha256>` objects instead.
//
// The exchange is SDK-free and thread-safe: every external call (storage,
// cache, engine hooks, clocks, LAN reachability and callbacks) runs without
// its mutex held.
#pragma once

#include <cstdint>
#include <functional>
#include <memory>
#include <optional>
#include <span>
#include <string>
#include <vector>

#include "storage_adapter.hpp"

namespace kindesk {

/// Engine endpoints the exchange forwards non-blob file keys to. Failures are
/// signalled by throwing (as the host hooks do for the file worker).
struct SyncBlobEngineFunctions {
    std::function<std::string(const std::string& after, int limit)> list_missing;
    std::function<std::string(const std::vector<std::string>& keys)> describe;
    std::function<std::optional<std::vector<std::uint8_t>>(const std::string& key,
                                                           std::uint64_t offset,
                                                           std::uint32_t length)>
        read_piece;
    std::function<std::string(const std::string& key, const std::string& sha256,
                              std::uint64_t total, std::uint64_t offset,
                              std::span<const std::uint8_t> data)>
        submit_piece;
};

struct SyncBlobExchangeCallbacks {
    /// Number of reachable LAN peers (0 means LAN is unavailable).
    std::function<std::uint64_t()> lan_peers;
    /// Called (without the exchange mutex) when a new CID enters the wanted list.
    std::function<void()> on_blob_wanted;
    /// Called (without the exchange mutex) after a blob completes assembly.
    std::function<void()> on_blob_complete;
    /// Injectable clock (milliseconds). Defaults to the system wall clock.
    std::function<std::uint64_t()> now_ms;
};

/// Largest blob the LAN path will describe, read, or assemble.
constexpr std::size_t kSyncBlobMaxServeBytes = 1u << 20;
/// At most this many wanted CIDs are tracked (oldest-asked dropped first).
constexpr std::size_t kSyncBlobMaxWanted = 256;
/// A wanted CID is dropped after this long without being asked for.
constexpr std::uint64_t kSyncBlobWantedExpiryMs = 10u * 60u * 1000u;
/// How long household devices get to send a blob before Storage is asked.
constexpr std::uint64_t kSyncBlobLanFirstMs = 60u * 1000u;
/// Pause after a failed Storage lookup, so file transfers get their turn.
constexpr std::uint64_t kSyncBlobStoragePauseMs = 10u * 1000u;
/// In-memory partial assemblies kept at once, and their idle expiry.
constexpr std::size_t kSyncBlobMaxAssemblies = 8;
constexpr std::uint64_t kSyncBlobAssemblyIdleMs = 60u * 1000u;
/// Persistent index cap for offloaded/fetched-sync CIDs.
constexpr std::size_t kSyncBlobIndexCap = 4096;

class SyncBlobExchange {
public:
    /// `storage` is the existing Storage path (pass-through target).
    /// `local_cache` is the local blob cache the exchange reads and writes
    /// itself (for the host, `LogosStorageBridge::localCache()`), so LAN
    /// receives never need a Storage upload.
    /// `index_path` is the private 0600 persistent CID index file.
    SyncBlobExchange(StorageAdapter& storage, StorageAdapter& local_cache,
                     std::string index_path, SyncBlobEngineFunctions engine,
                     SyncBlobExchangeCallbacks callbacks = {});
    /// Convenience overload when the storage adapter itself is the local cache
    /// (for example a `LocalDirStorageAdapter`).
    SyncBlobExchange(StorageAdapter& storage, std::string index_path,
                     SyncBlobEngineFunctions engine,
                     SyncBlobExchangeCallbacks callbacks = {});
    ~SyncBlobExchange();

    SyncBlobExchange(const SyncBlobExchange&) = delete;
    SyncBlobExchange& operator=(const SyncBlobExchange&) = delete;
    SyncBlobExchange(SyncBlobExchange&&) = delete;
    SyncBlobExchange& operator=(SyncBlobExchange&&) = delete;

    /// The storage adapter handed to `SyncEngine` (putBlob passes through;
    /// getBlob answers from the local cache only and otherwise records the blob
    /// as wanted: it never waits on the network).
    StorageAdapter& adapter();

    /// File-worker hook. The first page may also make one Storage lookup for a
    /// blob no household device sent. Returns the engine missing list with wanted blobs injected first
    /// on the first page. `missing_total` / `held_back_total` are preserved.
    std::string listMissing(const std::string& after, int limit);

    /// Overload for a caller that already fetched the engine list document.
    /// An unparsable/empty document is treated as an engine-list failure and
    /// still returns the wanted blobs on the first page.
    std::string listMissingFromEngineJson(const std::string& engine_json,
                                          const std::string& after, int limit);

    std::string describe(const std::vector<std::string>& keys);
    std::optional<std::vector<std::uint8_t>> readPiece(const std::string& key,
                                                       std::uint64_t offset,
                                                       std::uint32_t length);
    std::string submitPiece(const std::string& key, const std::string& sha256,
                            std::uint64_t total, std::uint64_t offset,
                            std::span<const std::uint8_t> data);

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

}  // namespace kindesk
