// Spec A2 tests: the background `AutoSyncWorker`, the token-free controller
// entry points and the bridge's inbound wake-up notifier.
//
// No test framework: the same CHECK/REQUIRE macros as the other kindesk_core
// test binaries keep the standalone build dependency-free. Every test uses 100%
// synthetic data in a throwaway mkdtemp directory; no PHI and no secret is
// printed. The clock is injectable so no test sleeps for a production interval.
#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <memory>
#include <span>
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include "auto_sync.hpp"
#include "crypto.hpp"
#include "household_controller.hpp"
#include "logos_adapters.hpp"
#include "secret_wipe.hpp"
#include "storage_adapter.hpp"
#include "sync_engine.hpp"

namespace {

int g_checks = 0;
int g_failures = 0;
const char* g_current_test = "";

void reportFailure(const char* file, int line, const std::string& message) {
    ++g_failures;
    std::printf("  FAIL %s:%d [%s] %s\n", file, line, g_current_test, message.c_str());
}

#define CHECK(condition)                                                          \
    do {                                                                          \
        ++g_checks;                                                               \
        if (!(condition)) {                                                       \
            reportFailure(__FILE__, __LINE__, "CHECK(" #condition ")");           \
        }                                                                         \
    } while (false)

#define REQUIRE(condition)                                                        \
    do {                                                                          \
        ++g_checks;                                                               \
        if (!(condition)) {                                                       \
            reportFailure(__FILE__, __LINE__, "REQUIRE(" #condition ")");         \
            return;                                                               \
        }                                                                         \
    } while (false)

/// Polls `pred` every few milliseconds until it is true or `timeout_ms` passes.
template <typename Pred>
bool waitUntil(Pred pred, int timeout_ms) {
    const auto deadline =
        std::chrono::steady_clock::now() + std::chrono::milliseconds(timeout_ms);
    while (std::chrono::steady_clock::now() < deadline) {
        if (pred()) {
            return true;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(2));
    }
    return pred();
}

/// Throwaway directory removed on scope exit.
class TempDir {
public:
    explicit TempDir(const char* pattern) {
        std::vector<char> buffer(pattern, pattern + std::strlen(pattern) + 1);
        if (::mkdtemp(buffer.data()) != nullptr) {
            path_ = buffer.data();
        }
    }
    ~TempDir() {
        if (!path_.empty()) {
            std::error_code ec;
            std::filesystem::remove_all(path_, ec);
        }
    }
    TempDir(const TempDir&) = delete;
    TempDir& operator=(const TempDir&) = delete;

    const std::string& path() const { return path_; }

private:
    std::string path_;
};

std::span<const std::uint8_t> spanOf(const std::string& value) {
    return std::span<const std::uint8_t>(
        reinterpret_cast<const std::uint8_t*>(value.data()), value.size());
}

const char kSyntheticPassphrase[] = "synthetic-auto-sync-passphrase";
const std::string kTopic = kindesk::sha256Hex(spanOf("synthetic-auto-sync-topic"));

/// A `MessagingTransport` that only counts the calls the controller makes.
class CountingTransport : public kindesk::MessagingTransport {
public:
    bool publish(const std::string&, std::span<const std::uint8_t>, std::string&) override {
        publish_calls.fetch_add(1, std::memory_order_relaxed);
        return true;
    }
    void subscribe(const std::string&, MessageCallback) override {}
    std::size_t pollIncoming(std::string*) override {
        poll_calls.fetch_add(1, std::memory_order_relaxed);
        return 0;
    }
    bool isOnline() const override { return online.load(std::memory_order_relaxed); }

    std::atomic<int> poll_calls{0};
    std::atomic<int> publish_calls{0};
    std::atomic<bool> online{true};
};

/// Mutable state a fake `AutoSyncHooks` reads. Atomics so the tests stay clean
/// under TSan (the hooks run on the worker thread).
struct FakeTickState {
    std::atomic<int> outcome{static_cast<int>(kindesk::AutoSyncOutcome::Locked)};
    std::atomic<bool> online{false};
    std::atomic<std::uint64_t> now_ms{1000};
    std::atomic<int> tick_calls{0};
    std::atomic<int> catchup_calls{0};
    std::atomic<int> catchup_outcome{static_cast<int>(kindesk::AutoSyncOutcome::Ran)};
};

std::unique_ptr<kindesk::AutoSyncWorker> makeFakeWorker(FakeTickState& state,
                                                        kindesk::AutoSyncConfig cfg) {
    kindesk::AutoSyncHooks hooks;
    hooks.tick = [&state](kindesk::SyncStats& stats, bool& online, std::string&) {
        state.tick_calls.fetch_add(1, std::memory_order_relaxed);
        online = state.online.load(std::memory_order_relaxed);
        stats.applied = 1;
        stats.broadcast = 1;
        return static_cast<kindesk::AutoSyncOutcome>(state.outcome.load(std::memory_order_relaxed));
    };
    hooks.catchup = [&state](std::string&) {
        state.catchup_calls.fetch_add(1, std::memory_order_relaxed);
        return static_cast<kindesk::AutoSyncOutcome>(
            state.catchup_outcome.load(std::memory_order_relaxed));
    };
    return std::make_unique<kindesk::AutoSyncWorker>(std::move(hooks), std::move(cfg));
}

// ------------------------------------- 1. worker ticks, wake, stop, order --

void test_auto_sync_worker_ticks_wake_and_stop() {
    // Ticks on the interval, and `before_tick` runs before each tick.
    {
        std::atomic<int> ticks{0};
        std::atomic<int> befores{0};
        kindesk::AutoSyncConfig cfg;
        cfg.tick_interval_ms = 20;
        kindesk::AutoSyncWorker worker(
            kindesk::AutoSyncHooks{
                [&befores]() { befores.fetch_add(1, std::memory_order_relaxed); },
                [&ticks](kindesk::SyncStats&, bool& online, std::string&) {
                    ticks.fetch_add(1, std::memory_order_relaxed);
                    online = true;
                    return kindesk::AutoSyncOutcome::Ran;
                },
                {},
            },
            cfg);
        worker.start();
        CHECK(waitUntil([&] { return ticks.load() >= 3; }, 3000));
        CHECK(befores.load() >= ticks.load());
        worker.stop();
        CHECK(!worker.snapshot().running);
    }

    // `wake()` runs a tick well before a long interval.
    {
        std::atomic<int> ticks{0};
        kindesk::AutoSyncConfig cfg;
        cfg.tick_interval_ms = 60000;
        kindesk::AutoSyncWorker worker(
            kindesk::AutoSyncHooks{
                {},
                [&ticks](kindesk::SyncStats&, bool& online, std::string&) {
                    ticks.fetch_add(1, std::memory_order_relaxed);
                    online = true;
                    return kindesk::AutoSyncOutcome::Ran;
                },
                {},
            },
            cfg);
        worker.start();
        std::this_thread::sleep_for(std::chrono::milliseconds(60));
        CHECK(ticks.load() == 0);
        const auto start = std::chrono::steady_clock::now();
        worker.wake();
        CHECK(waitUntil([&] { return ticks.load() >= 1; }, 2000));
        const auto elapsed = std::chrono::steady_clock::now() - start;
        CHECK(elapsed < std::chrono::milliseconds(200));
        worker.stop();
    }

    // `stop()` joins promptly even while the thread waits on a long interval.
    {
        kindesk::AutoSyncConfig cfg;
        cfg.tick_interval_ms = 60000;
        kindesk::AutoSyncWorker worker(
            kindesk::AutoSyncHooks{
                {},
                [](kindesk::SyncStats&, bool& online, std::string&) {
                    online = true;
                    return kindesk::AutoSyncOutcome::Ran;
                },
                {},
            },
            cfg);
        worker.start();
        std::this_thread::sleep_for(std::chrono::milliseconds(50));
        const auto start = std::chrono::steady_clock::now();
        worker.stop();
        const auto elapsed = std::chrono::steady_clock::now() - start;
        CHECK(elapsed < std::chrono::milliseconds(500));
        // Idempotent: a second stop is a no-op and a restart works.
        worker.stop();
        worker.start();
        CHECK(worker.snapshot().running);
        worker.stop();
    }
}

// ------------------------------------------------ 2. catch-up triggers -----

void test_auto_sync_worker_catchup_triggers() {
    // (a) The first `Ran` after `Locked` runs exactly one catch-up.
    {
        FakeTickState state;
        kindesk::AutoSyncConfig cfg;
        cfg.tick_interval_ms = 3600000;
        cfg.catchup_interval_ms = 100000;
        cfg.min_catchup_gap_ms = 1000;
        cfg.now_ms = [&state] { return state.now_ms.load(std::memory_order_relaxed); };
        auto worker = makeFakeWorker(state, cfg);
        worker->start();

        worker->wake();
        CHECK(waitUntil([&] { return state.tick_calls.load() >= 1; }, 2000));
        CHECK(state.catchup_calls.load() == 0);

        state.outcome.store(static_cast<int>(kindesk::AutoSyncOutcome::Ran));
        state.online.store(true);
        worker->wake();
        CHECK(waitUntil([&] { return state.catchup_calls.load() >= 1; }, 2000));
        CHECK(state.catchup_calls.load() == 1);
        worker->stop();
    }

    // (b) `transport_online` false -> true runs a catch-up.
    {
        FakeTickState state;
        state.outcome.store(static_cast<int>(kindesk::AutoSyncOutcome::Ran));
        state.online.store(false);
        kindesk::AutoSyncConfig cfg;
        cfg.tick_interval_ms = 3600000;
        cfg.catchup_interval_ms = 1000000;
        cfg.min_catchup_gap_ms = 1000;
        cfg.now_ms = [&state] { return state.now_ms.load(std::memory_order_relaxed); };
        auto worker = makeFakeWorker(state, cfg);
        worker->start();

        worker->wake();
        CHECK(waitUntil([&] { return state.catchup_calls.load() >= 1; }, 2000));

        state.now_ms.fetch_add(5000, std::memory_order_relaxed);
        state.online.store(false);
        worker->wake();
        CHECK(waitUntil([&] { return state.tick_calls.load() >= 2; }, 2000));
        CHECK(state.catchup_calls.load() == 1);

        state.online.store(true);
        worker->wake();
        CHECK(waitUntil([&] { return state.catchup_calls.load() >= 2; }, 2000));
        CHECK(state.catchup_calls.load() == 2);
        worker->stop();
    }

    // (c) The periodic interval runs exactly one catch-up.
    {
        FakeTickState state;
        state.outcome.store(static_cast<int>(kindesk::AutoSyncOutcome::Ran));
        state.online.store(true);
        kindesk::AutoSyncConfig cfg;
        cfg.tick_interval_ms = 3600000;
        cfg.catchup_interval_ms = 5000;
        cfg.min_catchup_gap_ms = 1000;
        cfg.now_ms = [&state] { return state.now_ms.load(std::memory_order_relaxed); };
        auto worker = makeFakeWorker(state, cfg);
        worker->start();

        worker->wake();
        CHECK(waitUntil([&] { return state.catchup_calls.load() >= 1; }, 2000));

        state.now_ms.fetch_add(6000, std::memory_order_relaxed);
        worker->wake();
        CHECK(waitUntil([&] { return state.catchup_calls.load() >= 2; }, 2000));
        CHECK(state.catchup_calls.load() == 2);
        worker->stop();
    }

    // (d) `min_catchup_gap_ms` suppresses a periodic trigger inside the gap.
    {
        FakeTickState state;
        state.outcome.store(static_cast<int>(kindesk::AutoSyncOutcome::Ran));
        state.online.store(true);
        kindesk::AutoSyncConfig cfg;
        cfg.tick_interval_ms = 3600000;
        cfg.catchup_interval_ms = 3000;
        cfg.min_catchup_gap_ms = 10000;
        cfg.now_ms = [&state] { return state.now_ms.load(std::memory_order_relaxed); };
        auto worker = makeFakeWorker(state, cfg);
        worker->start();

        worker->wake();
        CHECK(waitUntil([&] { return state.catchup_calls.load() >= 1; }, 2000));

        // Periodic is now due, but the gap has not elapsed: suppressed.
        state.now_ms.fetch_add(3500, std::memory_order_relaxed);
        worker->wake();
        CHECK(waitUntil([&] { return state.tick_calls.load() >= 2; }, 2000));
        CHECK(state.catchup_calls.load() == 1);

        // Past the gap: the periodic trigger runs.
        state.now_ms.fetch_add(20000, std::memory_order_relaxed);
        worker->wake();
        CHECK(waitUntil([&] { return state.catchup_calls.load() >= 2; }, 2000));
        CHECK(state.catchup_calls.load() == 2);
        worker->stop();
    }

    // (e) No catch-up while every outcome is `Locked`.
    {
        FakeTickState state;
        kindesk::AutoSyncConfig cfg;
        cfg.tick_interval_ms = 3600000;
        cfg.now_ms = [&state] { return state.now_ms.load(std::memory_order_relaxed); };
        auto worker = makeFakeWorker(state, cfg);
        worker->start();
        for (int i = 1; i <= 4; ++i) {
            worker->wake();
            CHECK(waitUntil([&] { return state.tick_calls.load() >= i; }, 2000));
        }
        CHECK(state.catchup_calls.load() == 0);
        worker->stop();
    }

    // (f) requestCatchup() (a peer reappeared) runs one catch-up, gap permitting.
    {
        FakeTickState state;
        state.outcome.store(static_cast<int>(kindesk::AutoSyncOutcome::Ran));
        state.online.store(true);
        kindesk::AutoSyncConfig cfg;
        cfg.tick_interval_ms = 3600000;
        cfg.catchup_interval_ms = 1000000;
        cfg.min_catchup_gap_ms = 1000;
        cfg.now_ms = [&state] { return state.now_ms.load(std::memory_order_relaxed); };
        auto worker = makeFakeWorker(state, cfg);
        worker->start();
        worker->wake();
        CHECK(waitUntil([&] { return state.catchup_calls.load() >= 1; }, 2000));

        // Inside the gap: stays pending, no catch-up yet.
        worker->requestCatchup();
        CHECK(waitUntil([&] { return state.tick_calls.load() >= 2; }, 2000));
        CHECK(state.catchup_calls.load() == 1);

        // Past the gap, the pending request runs on the next tick.
        state.now_ms.fetch_add(2000, std::memory_order_relaxed);
        worker->wake();
        CHECK(waitUntil([&] { return state.catchup_calls.load() >= 2; }, 2000));
        CHECK(state.catchup_calls.load() == 2);
        worker->stop();
    }

    // (g) A failed catch-up stays pending and is retried after the gap.
    {
        FakeTickState state;
        state.outcome.store(static_cast<int>(kindesk::AutoSyncOutcome::Ran));
        state.online.store(true);
        state.catchup_outcome.store(static_cast<int>(kindesk::AutoSyncOutcome::Error));
        kindesk::AutoSyncConfig cfg;
        cfg.tick_interval_ms = 3600000;
        cfg.catchup_interval_ms = 1000000;
        cfg.min_catchup_gap_ms = 1000;
        cfg.now_ms = [&state] { return state.now_ms.load(std::memory_order_relaxed); };
        auto worker = makeFakeWorker(state, cfg);
        worker->start();
        worker->wake();
        CHECK(waitUntil([&] { return state.catchup_calls.load() >= 1; }, 2000));

        // Same instant: the gap blocks a retry.
        worker->wake();
        CHECK(waitUntil([&] { return state.tick_calls.load() >= 2; }, 2000));
        CHECK(state.catchup_calls.load() == 1);

        // After the gap: retried (and now succeeds), then no longer pending.
        state.catchup_outcome.store(static_cast<int>(kindesk::AutoSyncOutcome::Ran));
        state.now_ms.fetch_add(2000, std::memory_order_relaxed);
        worker->wake();
        CHECK(waitUntil([&] { return state.catchup_calls.load() >= 2; }, 2000));
        state.now_ms.fetch_add(2000, std::memory_order_relaxed);
        worker->wake();
        CHECK(waitUntil([&] { return state.tick_calls.load() >= 4; }, 2000));
        CHECK(state.catchup_calls.load() == 2);
        worker->stop();
    }
}

// ------------------------------------------------ 3. hook exceptions -------

void test_auto_sync_worker_hook_exceptions() {
    std::atomic<int> calls{0};
    kindesk::AutoSyncConfig cfg;
    cfg.tick_interval_ms = 3600000;
    kindesk::AutoSyncWorker worker(
        kindesk::AutoSyncHooks{
            {},
            [&calls](kindesk::SyncStats&, bool& online, std::string&) {
                const int n = calls.fetch_add(1, std::memory_order_relaxed);
                online = true;
                if (n == 0) {
                    throw std::runtime_error("synthetic tick failure");
                }
                return kindesk::AutoSyncOutcome::Ran;
            },
            {},
        },
        cfg);
    worker.start();
    worker.wake();
    CHECK(waitUntil([&] { return calls.load() >= 1; }, 2000));
    worker.wake();
    CHECK(waitUntil([&] { return calls.load() >= 2; }, 2000));
    // The thread survived the throw and kept ticking.
    CHECK(worker.snapshot().running);
    CHECK(worker.snapshot().errors >= 1);
    CHECK(worker.snapshot().ticks >= 2);
    worker.stop();
}

// --------------------------------------- 4. controller gating + idle lock ---

std::uint64_t g_now_ms = 0;

void test_controller_auto_sync_gating() {
    TempDir scratch("/tmp/kd-a2-gating-XXXXXX");
    REQUIRE(!scratch.path().empty());
    g_now_ms = 1'760'000'000'000ull;

    kindesk::HouseholdControllerConfig config;
    config.state_dir = scratch.path() + "/state";
    config.storage_dir = scratch.path() + "/storage";
    config.transport_dir = scratch.path() + "/transport";
    config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
    config.session_idle_timeout_ms = 1500;
    config.now_ms_fn = []() { return g_now_ms; };

    CountingTransport transport;
    kindesk::LocalDirStorageAdapter storage(config.storage_dir);
    kindesk::HouseholdController controller(config, nullptr, &storage, &transport);

    kindesk::SyncStats stats;
    bool online = true;
    std::string error;

    // Locked from the start: both entry points report Locked and never touch
    // the transport (or the engine).
    CHECK(controller.autoSyncTick(stats, online, error) == kindesk::AutoSyncOutcome::Locked);
    CHECK(controller.autoSyncCatchup(error) == kindesk::AutoSyncOutcome::Locked);
    CHECK(transport.poll_calls.load() == 0);
    CHECK(transport.publish_calls.load() == 0);

    std::string session_token;
    std::string recovery_phrase;
    std::string recovery_wrap_cid;
    REQUIRE(controller.initializeHousehold(kSyntheticPassphrase, session_token, recovery_phrase,
                                           recovery_wrap_cid, error));
    CHECK(controller.isUnlocked());

    // Repeated background ticks must never refresh the idle timer. The clock
    // advances past the timeout even though every tick runs.
    for (int i = 0; i < 10; ++i) {
        g_now_ms += 400;
        kindesk::SyncStats tick_stats;
        bool tick_online = false;
        std::string tick_error;
        (void)controller.autoSyncTick(tick_stats, tick_online, tick_error);
    }
    CHECK(!controller.isUnlocked());

    // Once locked, the transport is untouched again.
    const int polls_before = transport.poll_calls.load();
    CHECK(controller.autoSyncTick(stats, online, error) == kindesk::AutoSyncOutcome::Locked);
    CHECK(controller.autoSyncCatchup(error) == kindesk::AutoSyncOutcome::Locked);
    CHECK(transport.poll_calls.load() == polls_before);

    kindesk::wipeString(recovery_phrase);
    kindesk::wipeString(session_token);
}

// A joined, unlocked device whose engine process is not running reports
// `EngineStopped`, not `Error`, and still polls the transport so frames that
// arrive meanwhile reach the pending-apply queue.
void test_controller_engine_stopped_outcome() {
    TempDir scratch("/tmp/kd-a2-stopped-XXXXXX");
    REQUIRE(!scratch.path().empty());

    kindesk::HouseholdControllerConfig config;
    config.state_dir = scratch.path() + "/state";
    config.storage_dir = scratch.path() + "/storage";
    config.transport_dir = scratch.path() + "/transport";
    config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;

    CountingTransport transport;
    kindesk::LocalDirStorageAdapter storage(config.storage_dir);
    const kindesk::EngineSupervisor stopped_supervisor;  // never started
    REQUIRE(!stopped_supervisor.isRunning());
    kindesk::HouseholdController controller(config, &stopped_supervisor, &storage, &transport);

    std::string session_token;
    std::string recovery_phrase;
    std::string recovery_wrap_cid;
    std::string error;
    REQUIRE(controller.initializeHousehold(kSyntheticPassphrase, session_token, recovery_phrase,
                                           recovery_wrap_cid, error));

    kindesk::SyncStats stats;
    bool online = false;
    const int polls_before = transport.poll_calls.load();
    CHECK(controller.autoSyncTick(stats, online, error) ==
          kindesk::AutoSyncOutcome::EngineStopped);
    CHECK(error.empty());
    CHECK(transport.poll_calls.load() > polls_before);

    kindesk::wipeString(recovery_phrase);
    kindesk::wipeString(session_token);
}

// ------------------------------------------- 6. bridge incoming notifier ----

void test_bridge_incoming_notifier() {
    const std::string content_topic = kindesk::formatDeliveryContentTopic(kTopic);
    REQUIRE(!content_topic.empty());

    std::atomic<int> notified{0};
    auto send_fn = [](const std::string&, std::span<const std::uint8_t>, std::string&) {
        return true;
    };
    auto join_fn = [](const std::string&, std::string&) { return true; };
    auto available_fn = []() { return true; };

    kindesk::LogosDeliveryTransportBridge bridge(
        send_fn, join_fn, available_fn, nullptr,
        kindesk::DeliveryTransportMode::DeliveryOnly);
    bridge.setIncomingNotifier([&notified]() { notified.fetch_add(1, std::memory_order_relaxed); });

    const std::string frame = "KDS1-synthetic-auto-sync-frame";
    bridge.onIncomingDeliveryMessage("hash-accepted-1", content_topic, spanOf(frame));
    CHECK(notified.load() == 1);

    // A duplicate of the same hash is a dedup drop: accepted nowhere, notified
    // nowhere.
    bridge.onIncomingDeliveryMessage("hash-accepted-1", content_topic, spanOf(frame));
    CHECK(notified.load() == 1);
    CHECK(bridge.status().dedup_dropped == 1);

    // A non-KinDesk payload is dropped before the inbox.
    bridge.onIncomingDeliveryMessage("hash-rejected", content_topic, spanOf("XXXX-not-a-frame"));
    CHECK(notified.load() == 1);

    // A second distinct accepted frame notifies exactly once more.
    bridge.onIncomingDeliveryMessage("hash-accepted-2", content_topic,
                                     spanOf(std::string("KDR1-other-synthetic-frame")));
    CHECK(notified.load() == 2);
}

struct TestCase {
    const char* name;
    void (*fn)();
};

const TestCase kTests[] = {
    {"test_auto_sync_worker_ticks_wake_and_stop",
     &test_auto_sync_worker_ticks_wake_and_stop},
    {"test_auto_sync_worker_catchup_triggers",
     &test_auto_sync_worker_catchup_triggers},
    {"test_auto_sync_worker_hook_exceptions",
     &test_auto_sync_worker_hook_exceptions},
    {"test_controller_auto_sync_gating", &test_controller_auto_sync_gating},
    {"test_controller_engine_stopped_outcome", &test_controller_engine_stopped_outcome},
    {"test_bridge_incoming_notifier", &test_bridge_incoming_notifier},
};

}  // namespace

int main(int argc, char** argv) {
    std::vector<std::string> selected;
    for (int i = 1; i < argc; ++i) {
        selected.emplace_back(argv[i]);
    }
    if (selected.size() == 1 && selected[0] == "--list") {
        for (const TestCase& test : kTests) {
            std::printf("%s\n", test.name);
        }
        return 0;
    }
    if (selected.empty()) {
        for (const TestCase& test : kTests) {
            selected.emplace_back(test.name);
        }
    }
    for (const std::string& name : selected) {
        const TestCase* found = nullptr;
        for (const TestCase& test : kTests) {
            if (name == test.name) {
                found = &test;
                break;
            }
        }
        if (found == nullptr) {
            std::printf("unknown test: %s\n", name.c_str());
            return 2;
        }
        g_current_test = found->name;
        found->fn();
    }
    std::printf("%d checks, %d failures\n", g_checks, g_failures);
    return g_failures == 0 ? 0 : 1;
}
