// Spec B1c: background report/scan file transfer worker.
//
// One worker owns one thread and one event loop. It has no knowledge of Logos,
// the controller or the Python engine: every dependency is an injected hook,
// and every hook is allowed to throw (the worker catches and counts it). The
// controller pair `ready`/`seal`/`open` enforces the live-session and epoch
// rules, so locking the household stops transfers by itself.
//
// The snapshot is deliberately free of health data: no keys, names, hashes,
// topics or payload bytes ever appear in it.
#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <memory>
#include <optional>
#include <span>
#include <string>
#include <vector>

#include "file_frames.hpp"
#include "household_controller.hpp"

namespace kindesk {

struct FileSyncHooks {
    /// Returns `Ran` and fills the LAN topic, own public key hex and session
    /// generation only while a joined session and running engine exist.
    std::function<AutoSyncOutcome(std::string& lan_topic_out, std::string& own_pub_hex_out,
                                  std::uint64_t& session_gen_out)>
        ready;
    /// Seal one plaintext into a KDF1 wire frame for the current session.
    std::function<bool(std::uint64_t session_gen,
                       const std::array<std::uint8_t, kFileRequestIdBytes>& request_id,
                       std::span<const std::uint8_t> plaintext,
                       std::vector<std::uint8_t>& wire_out, std::string& error_out)>
        seal;
    /// Verify and open one KDF1 wire frame for the current session.
    std::function<bool(std::uint64_t session_gen, std::span<const std::uint8_t> wire,
                       OpenedFileFrame& out, std::string& error_out)>
        open;
    /// Engine `GET /sync/files/missing`, returning its raw JSON document.
    std::function<std::string(const std::string& after, int limit)> list_missing;
    /// Engine `POST /sync/files/describe`, returning its raw JSON document.
    std::function<std::string(const std::vector<std::string>& keys)> describe;
    /// Engine `GET /sync/files/piece`; nullopt means 404/416 (not held/range).
    std::function<std::optional<std::vector<std::uint8_t>>(const std::string& key,
                                                           std::uint64_t offset,
                                                           std::uint32_t length)>
        read_piece;
    /// Engine `POST /sync/files/piece`, returning its raw JSON document.
    std::function<std::string(const std::string& key, const std::string& sha256,
                              std::uint64_t total, std::uint64_t offset,
                              std::span<const std::uint8_t> data)>
        submit_piece;
    /// Flood one opaque KDF1 frame to every Loam device on the LAN.
    std::function<void(const std::string& topic, std::span<const std::uint8_t> wire)> flood;
    /// Number of reachable LAN peers as a decimal integer.
    std::function<std::uint64_t()> lan_peers;
    /// Wall-clock milliseconds used for frame timestamps and all timers.
    std::function<std::uint64_t()> now_ms;
};

struct FileSyncConfig {
    /// How often the background loop steps when nothing wakes it sooner.
    std::uint64_t tick_interval_ms = 250;
};

/// PHI-free operational snapshot. No keys, names, hashes or topics.
struct FileSyncSnapshot {
    bool running = false;
    std::uint64_t lan_peers = 0;
    std::uint64_t files_missing = 0;
    std::uint64_t files_held_back = 0;
    std::uint64_t files_received = 0;
    std::uint64_t files_sent = 0;
    std::uint64_t bytes_received = 0;
    std::uint64_t bytes_sent = 0;
    bool active = false;
    bool no_space = false;
    std::uint64_t inbox_dropped = 0;
    std::uint64_t frames_rejected = 0;
    std::uint64_t errors = 0;
};

class FileSyncWorker {
public:
    explicit FileSyncWorker(FileSyncHooks hooks, FileSyncConfig cfg = {});
    ~FileSyncWorker();

    FileSyncWorker(const FileSyncWorker&) = delete;
    FileSyncWorker& operator=(const FileSyncWorker&) = delete;
    FileSyncWorker(FileSyncWorker&&) = delete;
    FileSyncWorker& operator=(FileSyncWorker&&) = delete;

    /// Starts the event-loop thread. Idempotent.
    void start();
    /// Stops and joins the thread promptly. Idempotent.
    void stop();
    /// Any thread; never blocks. Requests a step, clears holds and allows a
    /// fresh missing-file listing.
    void wake();
    /// Any thread; never blocks. Queues one inbound LAN frame (bounded inbox).
    void onFrame(const std::string& topic, std::span<const std::uint8_t> wire);
    FileSyncSnapshot snapshot() const;
    /// Runs one deterministic loop step at `now_ms` without a thread or sleep.
    void stepForTesting(std::uint64_t now_ms);

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

}  // namespace kindesk
