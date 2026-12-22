// Spec A2: a small, SDK-free background auto-sync worker.
//
// `AutoSyncWorker` owns exactly one thread. Every piece of real work is an
// injected function, so the class carries no household, transport or engine
// dependency and can be unit-tested with fakes. It deliberately knows nothing
// about sessions: the injected `tick` / `catchup` hooks gate themselves and
// return `AutoSyncOutcome::Locked` while the household is locked, which is what
// keeps a background tick from refreshing the idle timer.
#pragma once

#include <condition_variable>
#include <cstdint>
#include <functional>
#include <mutex>
#include <thread>

#include "household_controller.hpp"
#include "sync_engine.hpp"

namespace kindesk {

/// Callbacks the worker drives. All are invoked on the worker thread, never
/// while the worker's own mutex is held, so a hook may take the controller
/// mutex or the host probe mutex without any lock-order risk.
struct AutoSyncHooks {
    /// Optional. Called before every tick. The host uses it to refresh its
    /// (internally rate-limited) transport/bearer availability probe, so a
    /// headless node re-evaluates the bearer even when no UI polls status.
    std::function<void()> before_tick;
    /// Required for a useful worker. One sync pass; a throw is caught and
    /// counted as an error.
    std::function<AutoSyncOutcome(SyncStats& stats_out, bool& transport_online,
                                  std::string& error_out)>
        tick;
    /// Optional. One catch-up pass; a throw is caught and counted as an error.
    std::function<AutoSyncOutcome(std::string& error_out)> catchup;
};

struct AutoSyncConfig {
    /// How often a tick runs when nothing wakes the worker sooner.
    std::uint64_t tick_interval_ms = 2000;
    /// How often a periodic repair catch-up runs even when nothing changed.
    std::uint64_t catchup_interval_ms = 300000;
    /// Floor between two catch-ups, whatever triggered the second one.
    std::uint64_t min_catchup_gap_ms = 15000;
    /// Injectable monotonic clock (milliseconds). Defaults to
    /// `std::chrono::steady_clock`; tests drive time without sleeping.
    std::function<std::uint64_t()> now_ms;
};

/// PHI-free operational snapshot of the background worker. No payload, topic,
/// token or secret is ever part of it.
struct AutoSyncSnapshot {
    bool running = false;
    AutoSyncOutcome last_outcome = AutoSyncOutcome::Locked;
    /// Timestamp of the most recent tick attempt, whatever its outcome.
    std::uint64_t last_tick_ms = 0;
    /// Timestamp of the most recent `Ran` tick (a successful sync pass).
    std::uint64_t last_activity_ms = 0;
    /// Timestamp of the most recent completed catch-up.
    std::uint64_t last_catchup_ms = 0;
    std::uint64_t ticks = 0;
    std::uint64_t catchups = 0;
    std::uint64_t applied_total = 0;
    std::uint64_t broadcast_total = 0;
    std::uint64_t errors = 0;
};

/// One background thread that drives the token-free auto-sync entry points.
class AutoSyncWorker {
public:
    AutoSyncWorker(AutoSyncHooks hooks, AutoSyncConfig cfg = {});
    ~AutoSyncWorker();

    AutoSyncWorker(const AutoSyncWorker&) = delete;
    AutoSyncWorker& operator=(const AutoSyncWorker&) = delete;
    AutoSyncWorker(AutoSyncWorker&&) = delete;
    AutoSyncWorker& operator=(AutoSyncWorker&&) = delete;

    /// Starts the thread. Idempotent.
    void start();
    /// Wakes the thread and joins it promptly. Idempotent.
    void stop();
    /// Any thread; lock-cheap. Runs a tick as soon as possible (an inbound
    /// frame just arrived). Never blocks the caller on the hooks.
    void wake();
    /// Any thread: mark a catch-up pending (e.g. a peer reappeared) and wake.
    /// It runs after the next `Ran` tick, still spaced by `min_catchup_gap_ms`.
    void requestCatchup();
    AutoSyncSnapshot snapshot() const;

private:
    void run();
    void tickOnce();
    std::uint64_t nowMs() const;

    AutoSyncHooks hooks_;
    AutoSyncConfig cfg_;

    mutable std::mutex mu_;
    std::condition_variable cv_;
    bool running_ = false;
    bool stop_requested_ = false;
    bool wake_requested_ = false;
    std::thread thread_;

    AutoSyncOutcome last_outcome_ = AutoSyncOutcome::Locked;
    bool last_transport_online_ = false;
    std::uint64_t last_tick_ms_ = 0;
    std::uint64_t last_activity_ms_ = 0;
    std::uint64_t last_catchup_ms_ = 0;
    std::uint64_t last_catchup_attempt_ms_ = 0;
    bool catchup_pending_ = false;
    std::uint64_t ticks_ = 0;
    std::uint64_t catchups_ = 0;
    std::uint64_t applied_total_ = 0;
    std::uint64_t broadcast_total_ = 0;
    std::uint64_t errors_ = 0;
};

}  // namespace kindesk
