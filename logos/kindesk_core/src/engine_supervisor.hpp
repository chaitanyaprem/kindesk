// Phase-0 supervisor for the KinDesk Python engine (Linux/POSIX).
//
// The supervisor owns the engine process lifecycle and the private control
// socket. It never reads or writes vault contents, never exposes a PHI-bearing
// call, and never logs the passphrase, the control token, or a handoff URL.
//
// Threading: every mutable member is guarded by `mu_`. Public methods take it
// for their whole duration (the probe/shutdown round trips included), except
// `requestSnapshotJson()` and `deleteSnapshot()`, which hold it only long enough
// to copy the socket path and the control token out — so `stop()` and
// `isRunning()` are never blocked by a slow snapshot round trip. The module is
// safe to drive from several host threads even though `metadata.json` declares
// `"concurrency": "single"`.
//
// Lifetime: `start()` MUST be called from a long-lived supervisor thread. On
// Linux the child sets `prctl(PR_SET_PDEATHSIG, SIGTERM)`, which tracks the
// *forking thread* — an engine started from a short-lived thread is killed the
// moment that thread exits.
#pragma once

#include <chrono>
#include <cstddef>
#include <cstdint>
#include <mutex>
#include <span>
#include <string>
#include <utility>
#include <vector>

#include <sys/types.h>

namespace kindesk {

struct EngineConfig {
    /// Absolute path to the interpreter that runs `-m backend.launcher`.
    std::string python_executable;
    /// Controlled working directory for the child (the KinDesk repo root).
    std::string working_dir;
    /// The interpreter ships with its own libraries: do not let the host's
    /// LD_LIBRARY_PATH or an active virtualenv get in front of them.
    bool bundled_python = false;
    /// Vault root. Created (and forced) to mode 0700.
    std::string data_dir;
    /// Control socket path. Empty means `<data_dir>/run/control.sock`.
    std::string uds_path;
    std::uint16_t port = 8770;
    /// Handed to the child through its environment only — never argv, never logged.
    std::string auth_passphrase;
    int startup_timeout_ms = 15000;
    int shutdown_timeout_ms = 15000;
};

class EngineSupervisor {
public:
    /// Mirrors `backend.config.MIN_PASSPHRASE_LENGTH`.
    static constexpr std::size_t kMinPassphraseLength = 8;
    /// 32 CSPRNG bytes rendered as 64 lowercase hex characters.
    static constexpr std::size_t kControlTokenBytes = 32;
    /// Shortest accepted handoff token; `secrets.token_urlsafe(32)` yields 43.
    static constexpr std::size_t kMinHandoffTokenLength = 16;

    EngineSupervisor() = default;
    explicit EngineSupervisor(EngineConfig config) : config_(std::move(config)) {}
    ~EngineSupervisor();

    EngineSupervisor(const EngineSupervisor&) = delete;
    EngineSupervisor& operator=(const EngineSupervisor&) = delete;

    /// Replaces the configuration. Refuses while an engine is running.
    ///
    /// Install-time, host-only operation: it is deliberately absent from the
    /// universal Logos interface (see kindesk_core_module.hpp).
    bool configure(const EngineConfig& config, std::string& error_out);
    /// Snapshot of the current configuration.
    EngineConfig config() const;

    /// Spawns the engine and blocks until its control plane answers HTTP 200
    /// with a body confirming `logos_mode` and the configured port.
    ///
    /// Must be called from a long-lived supervisor thread (see the file header).
    bool start(std::string& error_out);

    /// Graceful shutdown over UDS, then SIGTERM, then SIGKILL. Idempotent.
    bool stop();

    /// Reaps an exited child without blocking. A crash wipes the control token,
    /// releases the single-instance lock, and records the exit status.
    bool isRunning() const;
    pid_t pid() const;

    /// PHI-free, secret-free status document.
    std::string statusJson() const;

    /// Mints a one-time browser handoff URL over the control socket.
    bool requestLoginHandoffUrl(std::string& url_out, std::string& error_out) const;

    /// Host/internal helper: stages an online snapshot of the live vault and
    /// returns the engine's raw snapshot JSON (snapshot id, database digest and
    /// the vault-file manifest).
    ///
    /// Deliberately absent from the universal Logos interface: the document is
    /// vault metadata, so it stays inside the core. The control token never
    /// leaves this class.
    bool requestSnapshotJson(std::string& json_out, std::string& error_out) const;

    /// Deletes a staged snapshot. `snapshot_id` must be 32 lowercase hex
    /// characters; anything else is refused before a request is built.
    bool deleteSnapshot(const std::string& snapshot_id, std::string& error_out) const;

    /// Host/internal helper: pulls one page of the engine's event log
    /// (`GET /sync/events?after_seq=&limit=`) and returns the raw JSON.
    ///
    /// Like `requestSnapshotJson()`, `mu_` is held only long enough to copy the
    /// socket path and the control token, so `stop()` and `isRunning()` are
    /// never blocked by a long catch-up round trip. Deliberately absent from
    /// the universal Logos interface: the document is vault metadata.
    bool pullSyncEventsJson(std::int64_t after_seq, int limit, std::string& json_out,
                            std::string& error_out) const;

    /// Host/internal helper: pulls one page of *event ids only*
    /// (`GET /sync/event-ids?after_seq=&limit=`). Lock-free, like
    /// `pullSyncEventsJson()`, and small enough that a compaction pass can page
    /// the whole log without ever approaching the response cap.
    bool pullSyncEventIdsJson(std::int64_t after_seq, int limit, std::string& json_out,
                              std::string& error_out) const;

    /// Host/internal helper: hands sealed events to the engine to fold
    /// (`POST /sync/apply`) and returns its raw JSON response.
    bool applySyncEventsJson(const std::string& body_json, std::string& response_out,
                             std::string& error_out) const;

    /// Host/internal helper: asks the engine to emit the genesis snapshot
    /// (`POST /sync/genesis`) — one event per pre-existing row.
    bool triggerSyncGenesis(std::string& response_out, std::string& error_out) const;

    /// Milliseconds since someone last clicked or typed in the browser app.
    /// False when nobody has, or the engine can't be asked.
    bool browserIdleMs(std::uint64_t& idle_ms_out) const;

    /// Host/internal helpers for the file-sync control endpoints. Lock-free of
    /// `mu_` during the round trip, like `pullSyncEventsJson()`.
    bool listMissingFiles(const std::string& after, int limit, std::string& json_out,
                          std::string& error_out) const;
    bool describeFiles(const std::vector<std::string>& keys, std::string& json_out,
                       std::string& error_out) const;
    bool readFilePiece(const std::string& key, std::uint64_t offset, std::uint32_t length,
                       std::string& bytes_out, std::string& error_out,
                       bool* not_found_out = nullptr) const;
    bool submitFilePiece(const std::string& key, const std::string& sha256,
                         std::uint64_t total, std::uint64_t offset,
                         std::span<const std::uint8_t> body, std::string& response_out,
                         std::string& error_out) const;
    bool submitFilePiece(const std::string& key, const std::string& sha256,
                         std::uint64_t total, std::uint64_t offset, const std::string& body,
                         std::string& response_out, std::string& error_out) const;

    /// Test-only seam: overrides `isRunning()` so controller tests can run
    /// without spawning the Python engine. Default leaves the real pid check.
    void setRunningForTesting(bool running);

    /// `uds_path`, or `<data_dir>/run/control.sock` when unset.
    std::string resolvedUdsPath() const;

    /// Pure validator for a handoff URL: only
    /// `http://127.0.0.1:<port>/api/auth/handoff?token=<[A-Za-z0-9_-]{16,}>`
    /// is accepted, so a compromised engine can never redirect the browser (and
    /// its single-use token) off-box, to another port, or to another path.
    static bool validateHandoffUrl(const std::string& url, std::uint16_t port);

private:
    // Every `*Locked` helper requires `mu_` to be held by the caller; none of
    // them re-locks, so the public entry points can never deadlock on each other.
    bool startLocked(std::string& error_out);
    bool stopLocked();
    bool isRunningLocked() const;
    void finishStopLocked();
    void unlinkSocketIfPresentLocked() const;
    void releaseLockLocked() const;
    void recordExitStatusLocked(int status) const;
    void signalEngineLocked(int signal_number) const;
    bool acquireLockLocked(std::string& error_out);
    bool validateLocked(std::string& error_out) const;
    bool reapUntilLocked(std::chrono::steady_clock::time_point deadline);
    bool waitForPrivateSocketLocked(const std::string& path, int grace_ms, dev_t* dev_out,
                                    ino_t* ino_out) const;
    std::string resolvedUdsPathLocked() const;

    EngineConfig config_;

    mutable std::mutex mu_;
    // `mutable` because a crash detected by the const `isRunning()` probe must
    // still drop the secret; every access is guarded by `mu_`.
    mutable std::string control_token_;  // in-memory only, never logged or persisted
    mutable pid_t pid_ = -1;
    mutable pid_t pgid_ = -1;
    mutable bool owns_socket_ = false;
    mutable dev_t socket_dev_ = 0;
    mutable ino_t socket_ino_ = 0;
    mutable int lock_fd_ = -1;
    mutable int test_running_ = -1;  // -1 = use pid check; 0/1 = test override
    mutable bool last_exit_known_ = false;
    mutable int last_exit_code_ = 0;
    mutable int last_exit_signal_ = 0;
};

}  // namespace kindesk
