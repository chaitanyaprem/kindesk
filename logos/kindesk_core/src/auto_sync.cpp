// Spec A2: `AutoSyncWorker` implementation.
//
// The loop waits for the tick interval, a wake-up, or a stop request. Every
// hook runs outside `mu_`, so the worker can never deadlock against the
// controller mutex the hooks take. A hook that throws is counted and the thread
// keeps running.
#include "auto_sync.hpp"

#include <chrono>
#include <string>
#include <utility>

namespace kindesk {
namespace {

std::uint64_t steadyNowMs() {
    return static_cast<std::uint64_t>(std::chrono::duration_cast<std::chrono::milliseconds>(
                                          std::chrono::steady_clock::now().time_since_epoch())
                                          .count());
}

}  // namespace

AutoSyncWorker::AutoSyncWorker(AutoSyncHooks hooks, AutoSyncConfig cfg)
    : hooks_(std::move(hooks)), cfg_(std::move(cfg)) {
    if (!cfg_.now_ms) {
        cfg_.now_ms = &steadyNowMs;
    }
}

AutoSyncWorker::~AutoSyncWorker() { stop(); }

void AutoSyncWorker::start() {
    std::lock_guard<std::mutex> lock(mu_);
    if (running_) {
        return;
    }
    stop_requested_ = false;
    wake_requested_ = false;
    running_ = true;
    thread_ = std::thread([this] { run(); });
}

void AutoSyncWorker::stop() {
    std::thread to_join;
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!running_) {
            return;
        }
        stop_requested_ = true;
        cv_.notify_all();
        to_join = std::move(thread_);
    }
    if (to_join.joinable()) {
        to_join.join();
    }
    std::lock_guard<std::mutex> lock(mu_);
    running_ = false;
    stop_requested_ = false;
    wake_requested_ = false;
}

void AutoSyncWorker::wake() {
    {
        std::lock_guard<std::mutex> lock(mu_);
        wake_requested_ = true;
    }
    cv_.notify_all();
}

void AutoSyncWorker::requestCatchup() {
    {
        std::lock_guard<std::mutex> lock(mu_);
        catchup_pending_ = true;
        wake_requested_ = true;
    }
    cv_.notify_all();
}

AutoSyncSnapshot AutoSyncWorker::snapshot() const {
    std::lock_guard<std::mutex> lock(mu_);
    AutoSyncSnapshot out;
    out.running = running_;
    out.last_outcome = last_outcome_;
    out.last_tick_ms = last_tick_ms_;
    out.last_activity_ms = last_activity_ms_;
    out.last_catchup_ms = last_catchup_ms_;
    out.ticks = ticks_;
    out.catchups = catchups_;
    out.applied_total = applied_total_;
    out.broadcast_total = broadcast_total_;
    out.errors = errors_;
    return out;
}

std::uint64_t AutoSyncWorker::nowMs() const {
    return cfg_.now_ms ? cfg_.now_ms() : steadyNowMs();
}

void AutoSyncWorker::run() {
    while (true) {
        {
            std::unique_lock<std::mutex> lock(mu_);
            cv_.wait_for(lock, std::chrono::milliseconds(cfg_.tick_interval_ms),
                         [this] { return stop_requested_ || wake_requested_; });
            if (stop_requested_) {
                return;
            }
            wake_requested_ = false;
        }
        tickOnce();
    }
}

void AutoSyncWorker::tickOnce() {
    const std::uint64_t started_ms = nowMs();

    if (hooks_.before_tick) {
        try {
            hooks_.before_tick();
        } catch (...) {
            std::lock_guard<std::mutex> lock(mu_);
            ++errors_;
        }
    }

    if (!hooks_.tick) {
        std::lock_guard<std::mutex> lock(mu_);
        ++ticks_;
        last_tick_ms_ = started_ms;
        last_outcome_ = AutoSyncOutcome::Error;
        return;
    }

    SyncStats stats;
    bool transport_online = false;
    std::string error;
    bool tick_threw = false;
    AutoSyncOutcome outcome = AutoSyncOutcome::Error;
    try {
        outcome = hooks_.tick(stats, transport_online, error);
    } catch (...) {
        tick_threw = true;
        outcome = AutoSyncOutcome::Error;
    }

    bool want_catchup = false;
    {
        std::lock_guard<std::mutex> lock(mu_);
        ++ticks_;
        last_tick_ms_ = started_ms;
        if (tick_threw) {
            ++errors_;
            last_outcome_ = AutoSyncOutcome::Error;
        } else if (outcome == AutoSyncOutcome::Ran) {
            const std::uint64_t now = nowMs();
            applied_total_ += stats.applied;
            broadcast_total_ += stats.broadcast;
            last_activity_ms_ = started_ms;
            const bool previous_was_not_ran = last_outcome_ != AutoSyncOutcome::Ran;
            const bool came_online = transport_online && !last_transport_online_;
            const bool periodic_due =
                last_catchup_ms_ == 0 ||
                (now >= last_catchup_ms_ &&
                 now - last_catchup_ms_ >= cfg_.catchup_interval_ms);
            // A trigger stays pending until a catch-up succeeds, so a failed one
            // (transport still coming up) is retried, but attempts are spaced by
            // min_catchup_gap_ms whether they succeed or not.
            if (previous_was_not_ran || came_online || periodic_due) {
                catchup_pending_ = true;
            }
            const bool gap_ok =
                last_catchup_attempt_ms_ == 0 ||
                (now >= last_catchup_attempt_ms_ &&
                 now - last_catchup_attempt_ms_ >= cfg_.min_catchup_gap_ms);
            want_catchup = catchup_pending_ && gap_ok;
            if (want_catchup) {
                last_catchup_attempt_ms_ = now;
            }
            last_transport_online_ = transport_online;
            last_outcome_ = AutoSyncOutcome::Ran;
        } else {
            last_outcome_ = outcome;
        }
    }

    if (!want_catchup || !hooks_.catchup) {
        return;
    }

    std::string catchup_error;
    bool catchup_threw = false;
    AutoSyncOutcome catchup_outcome = AutoSyncOutcome::Error;
    try {
        catchup_outcome = hooks_.catchup(catchup_error);
    } catch (...) {
        catchup_threw = true;
    }
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (catchup_threw) {
            ++errors_;
        } else if (catchup_outcome == AutoSyncOutcome::Ran) {
            ++catchups_;
            last_catchup_ms_ = nowMs();
            catchup_pending_ = false;
        }
    }
}

}  // namespace kindesk
