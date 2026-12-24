// Spec B3 tests: LAN-first exchange for offloaded large sync blobs.
//
// Every byte and identifier here is synthetic, held in throwaway mkdtemp
// directories; no real vault, PHI or secret is ever read or printed.
#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <set>
#include <span>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include <sys/stat.h>
#include <unistd.h>

#include "crypto.hpp"
#include "engine_supervisor.hpp"
#include "file_frames.hpp"
#include "file_sync_worker.hpp"
#include "household_controller.hpp"
#include "json_min.hpp"
#include "secret_wipe.hpp"
#include "storage_adapter.hpp"
#include "sync_blob_exchange.hpp"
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

std::vector<std::uint8_t> synthBytes(std::size_t size, std::uint32_t seed) {
    std::vector<std::uint8_t> out(size);
    std::uint32_t state = seed * 2654435761u + 17u;
    for (std::size_t i = 0; i < size; ++i) {
        state = state * 1664525u + 1013904223u;
        out[i] = static_cast<std::uint8_t>((state >> 16) & 0xff);
    }
    return out;
}

std::string shaOf(const std::vector<std::uint8_t>& bytes) {
    return kindesk::sha256Hex(std::span<const std::uint8_t>(bytes.data(), bytes.size()));
}

std::string blobKeyForHash(const std::string& hash) { return "blob:" + hash; }

std::string cidForHash(const std::string& hash) { return std::string(kindesk::kCidPrefix) + hash; }

std::string cidForBytes(const std::vector<std::uint8_t>& bytes) {
    return cidForHash(shaOf(bytes));
}

std::string ghostCid(const std::string& seed) {
    const std::string hash = kindesk::sha256Hex(std::span<const std::uint8_t>(
        reinterpret_cast<const std::uint8_t*>(seed.data()), seed.size()));
    return cidForHash(hash);
}

std::string locatorFor(const std::string& cid, const std::string& remote) {
    return kindesk::formatStorageLocator(cid, remote);
}

std::string synthesizeEventJson(const std::string& event_id, const std::string& hlc,
                                std::size_t total_bytes) {
    const std::string prefix = "{\"event_id\":\"" + event_id + "\",\"hlc\":\"" + hlc +
                               "\",\"kind\":\"entity.upsert\",\"origin_device\":\"device-a\""
                               ",\"payload\":\"";
    const std::string suffix = "\",\"created_at\":\"2026-01-01T00:00:00+00:00\"}";
    if (prefix.size() + suffix.size() >= total_bytes) {
        return std::string();
    }
    std::string filler(total_bytes - prefix.size() - suffix.size(), 'S');
    return prefix + filler + suffix;
}

bool readFileText(const std::string& path, std::string& out) {
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        return false;
    }
    out.assign((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
    return true;
}

/// Shared simulated remote Storage, keyed by the local CID.
class SharedBlobStore {
public:
    void put(const std::string& local_cid, const std::vector<std::uint8_t>& bytes) {
        std::lock_guard<std::mutex> lock(mu_);
        blobs_[local_cid] = bytes;
    }
    bool get(const std::string& local_cid, std::vector<std::uint8_t>& bytes_out) const {
        std::lock_guard<std::mutex> lock(mu_);
        auto found = blobs_.find(local_cid);
        if (found == blobs_.end()) {
            return false;
        }
        bytes_out = found->second;
        return true;
    }
    std::size_t size() const {
        std::lock_guard<std::mutex> lock(mu_);
        return blobs_.size();
    }

private:
    mutable std::mutex mu_;
    std::map<std::string, std::vector<std::uint8_t>> blobs_;
};

/// Local cache + optional simulated remote upload/download. The local dir is
/// exposed as a separate `LocalDirStorageAdapter` so tests can pass it as the
/// exchange's local cache just like the host passes LogosStorageBridge's.
class TestStorageAdapter final : public kindesk::StorageAdapter {
public:
    TestStorageAdapter(std::string root, SharedBlobStore& remote)
        : local_(std::move(root)), remote_(remote) {}

    bool putBlob(std::span<const std::uint8_t> sealed_bytes, std::string& cid_out,
                 std::string& error_out) override {
        std::vector<std::uint8_t> copy(sealed_bytes.begin(), sealed_bytes.end());
        std::string local_cid;
        if (!local_.putBlob(sealed_bytes, local_cid, error_out)) {
            return false;
        }
        if (upload_enabled.load()) {
            remote_.put(local_cid, copy);
        }
        cid_out = use_remote_locator ? locatorFor(local_cid, "remote1") : local_cid;
        return true;
    }

    bool getBlob(const std::string& cid, std::vector<std::uint8_t>& bytes_out,
                 std::string& error_out) override {
        get_calls.fetch_add(1);
        bytes_out.clear();
        error_out.clear();
        std::string local_cid;
        std::string remote_cid;
        if (!kindesk::splitStorageLocator(cid, local_cid, remote_cid)) {
            error_out = "malformed CID";
            return false;
        }
        std::string local_error;
        if (local_.getBlob(local_cid, bytes_out, local_error)) {
            return true;
        }
        bytes_out.clear();
        if (download_enabled.load()) {
            std::vector<std::uint8_t> remote_bytes;
            if (remote_.get(local_cid, remote_bytes)) {
                std::string stored_cid;
                std::string store_error;
                if (local_.putBlob(remote_bytes, stored_cid, store_error) &&
                    stored_cid == local_cid) {
                    bytes_out = std::move(remote_bytes);
                    return true;
                }
            }
        }
        error_out = local_error.empty() ? std::string("blob is not available") : local_error;
        return false;
    }

    bool hasBlob(const std::string& cid) const override {
        std::string local_cid;
        std::string remote_cid;
        return kindesk::splitStorageLocator(cid, local_cid, remote_cid) &&
               local_.hasBlob(local_cid);
    }

    bool verifyBlob(const std::string& cid) const override {
        std::string local_cid;
        std::string remote_cid;
        return kindesk::splitStorageLocator(cid, local_cid, remote_cid) &&
               local_.verifyBlob(local_cid);
    }

    kindesk::LocalDirStorageAdapter& local() { return local_; }
    const kindesk::LocalDirStorageAdapter& local() const { return local_; }

    std::atomic<bool> upload_enabled{true};
    std::atomic<bool> download_enabled{true};
    bool use_remote_locator = true;
    std::atomic<int> get_calls{0};

private:
    kindesk::LocalDirStorageAdapter local_;
    SharedBlobStore& remote_;
};

kindesk::SyncBlobEngineFunctions emptyEngineFunctions() {
    kindesk::SyncBlobEngineFunctions funcs;
    funcs.list_missing = [](const std::string&, int) {
        return std::string("{\"items\":[],\"next\":null,\"missing_total\":0,"
                           "\"held_back_total\":0}");
    };
    funcs.describe = [](const std::vector<std::string>&) {
        return std::string("{\"files\":[]}");
    };
    funcs.read_piece = [](const std::string&, std::uint64_t,
                          std::uint32_t) -> std::optional<std::vector<std::uint8_t>> {
        return std::nullopt;
    };
    funcs.submit_piece = [](const std::string&, const std::string&, std::uint64_t,
                            std::uint64_t, std::span<const std::uint8_t>) {
        return std::string("{\"state\":\"rejected\",\"received\":0}");
    };
    return funcs;
}

// ====================================================== integrated fixture ==

const char kPassphrase[] = "synthetic-b3-sync-blob-passphrase";

/// Two paired controllers, two exchanges, in-memory messaging and a direct
/// in-memory LAN between their file workers. All work is driven by
/// `stepForTesting`, so timing is deterministic.
struct BlobSyncEnv {
    TempDir root{"/tmp/kd-b3-env-XXXXXX"};
    std::uint64_t now = 1'000'000;
    SharedBlobStore remote;
    std::unique_ptr<TestStorageAdapter> storage_a;
    std::unique_ptr<TestStorageAdapter> storage_b;
    std::unique_ptr<kindesk::SyncBlobExchange> exchange_a;
    std::unique_ptr<kindesk::SyncBlobExchange> exchange_b;
    std::unique_ptr<kindesk::EngineSupervisor> supervisor_a;
    std::unique_ptr<kindesk::EngineSupervisor> supervisor_b;
    kindesk::InMemoryMessagingBus bus;
    std::unique_ptr<kindesk::MessagingTransport> transport_a;
    std::unique_ptr<kindesk::MessagingTransport> transport_b;
    std::unique_ptr<kindesk::HouseholdController> controller_a;
    std::unique_ptr<kindesk::HouseholdController> controller_b;
    std::unique_ptr<kindesk::FileSyncWorker> worker_a;
    std::unique_ptr<kindesk::FileSyncWorker> worker_b;
    std::string token_a;
    std::string token_b;
    std::string recovery_phrase;

    std::uint64_t lan_peers_a = 1;
    std::uint64_t lan_peers_b = 1;
    bool online_a = true;
    bool online_b = true;

    std::atomic<int> complete_calls_a{0};
    std::atomic<int> complete_calls_b{0};
    std::atomic<int> wanted_calls_a{0};
    std::atomic<int> wanted_calls_b{0};

    std::mutex applied_mu;
    std::vector<std::string> applied_ids;
    std::vector<std::string> applied_bodies;

    bool ok = false;
    std::string error;

    BlobSyncEnv() { ok = init(); }
    ~BlobSyncEnv() {
        if (worker_a) {
            worker_a->stop();
        }
        if (worker_b) {
            worker_b->stop();
        }
        worker_a.reset();
        worker_b.reset();
        controller_a.reset();
        controller_b.reset();
        exchange_a.reset();
        exchange_b.reset();
        kindesk::wipeString(token_a);
        kindesk::wipeString(token_b);
        kindesk::wipeString(recovery_phrase);
    }

    bool installApplyHook(kindesk::SyncEngine* engine) {
        if (engine == nullptr) {
            return false;
        }
        engine->setSteadyClockForTesting([this]() { return now; });
        engine->setApplyHookForTesting(
            [this](const std::string& body, std::string& response, std::string& hook_error) {
                kindesk::JsonValue body_root;
                std::string parse_error;
                if (!kindesk::JsonParser(body).parse(body_root, parse_error)) {
                    hook_error = "apply body is not JSON";
                    return false;
                }
                const kindesk::JsonValue* events = kindesk::findMember(body_root, "events");
                if (events == nullptr || events->type != kindesk::JsonValue::Type::Array ||
                    events->items.empty()) {
                    hook_error = "apply body has no events";
                    return false;
                }
                std::string event_id;
                if (!kindesk::jsonString(events->items[0], "event_id", &event_id)) {
                    hook_error = "apply event has no event_id";
                    return false;
                }
                {
                    std::lock_guard<std::mutex> lock(applied_mu);
                    applied_ids.push_back(event_id);
                    applied_bodies.push_back(body);
                }
                response = "{\"outcomes\":{\"" + event_id + "\":\"applied\"}}";
                return true;
            });
        return true;
    }

    bool init() {
        if (root.path().empty()) {
            error = "mkdtemp failed";
            return false;
        }
        storage_a = std::make_unique<TestStorageAdapter>(root.path() + "/store-a", remote);
        storage_b = std::make_unique<TestStorageAdapter>(root.path() + "/store-b", remote);
        storage_b->download_enabled.store(false);

        auto make_callbacks = [this](bool is_a) {
            kindesk::SyncBlobExchangeCallbacks callbacks;
            callbacks.lan_peers = [this, is_a]() -> std::uint64_t {
                return is_a ? lan_peers_a : lan_peers_b;
            };
            callbacks.on_blob_wanted = [this, is_a]() {
                if (is_a) {
                    wanted_calls_a.fetch_add(1);
                } else {
                    wanted_calls_b.fetch_add(1);
                }
            };
            callbacks.on_blob_complete = [this, is_a]() {
                if (is_a) {
                    complete_calls_a.fetch_add(1);
                } else {
                    complete_calls_b.fetch_add(1);
                }
            };
            callbacks.now_ms = [this]() { return now; };
            return callbacks;
        };

        exchange_a = std::make_unique<kindesk::SyncBlobExchange>(
            *storage_a, storage_a->local(), root.path() + "/state-a-blob-index",
            emptyEngineFunctions(), make_callbacks(true));
        exchange_b = std::make_unique<kindesk::SyncBlobExchange>(
            *storage_b, storage_b->local(), root.path() + "/state-b-blob-index",
            emptyEngineFunctions(), make_callbacks(false));

        supervisor_a = std::make_unique<kindesk::EngineSupervisor>();
        supervisor_b = std::make_unique<kindesk::EngineSupervisor>();
        supervisor_a->setRunningForTesting(true);
        supervisor_b->setRunningForTesting(true);

        transport_a = bus.attachPeer("peer-a");
        transport_b = bus.attachPeer("peer-b");
        if (!transport_a || !transport_b) {
            error = "could not attach peers";
            return false;
        }

        kindesk::HouseholdControllerConfig ca;
        ca.state_dir = root.path() + "/state-a";
        ca.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
        ca.session_idle_timeout_ms = 3'600'000;
        ca.now_ms_fn = [this]() { return now; };
        kindesk::HouseholdControllerConfig cb = ca;
        cb.state_dir = root.path() + "/state-b";

        controller_a = std::make_unique<kindesk::HouseholdController>(
            ca, supervisor_a.get(), storage_a.get(), transport_a.get(),
            &exchange_a->adapter());
        controller_b = std::make_unique<kindesk::HouseholdController>(
            cb, supervisor_b.get(), storage_b.get(), transport_b.get(),
            &exchange_b->adapter());

        std::string wrap;
        if (!controller_a->initializeHousehold(kPassphrase, token_a, recovery_phrase, wrap,
                                               error)) {
            return false;
        }
        if (!controller_b->prepareJoinerIdentity(kPassphrase, token_b, error)) {
            return false;
        }
        std::string id_b;
        std::string ed_b;
        std::string x_b;
        if (!controller_b->getDevicePublicIdentity(token_b, id_b, ed_b, x_b, error)) {
            return false;
        }
        if (!controller_a->addTrustedPeer(token_a, ed_b, x_b, error)) {
            return false;
        }
        std::string invite;
        std::string sender_ed;
        if (!controller_a->createPairingInvite(token_a, x_b, invite, sender_ed, error)) {
            return false;
        }
        if (!controller_b->acceptPairingInvite(token_b, sender_ed, invite, error)) {
            return false;
        }
        if (!installApplyHook(controller_b->syncEngineForTesting())) {
            return false;
        }

        auto make_hooks = [this](int idx) {
            kindesk::FileSyncHooks hooks;
            kindesk::HouseholdController& controller =
                idx == 0 ? *controller_a : *controller_b;
            kindesk::SyncBlobExchange& exchange =
                idx == 0 ? *exchange_a : *exchange_b;
            hooks.ready = [&controller](std::string& topic, std::string& own_pub,
                                        std::uint64_t& gen) {
                return controller.fileSyncReady(topic, own_pub, gen);
            };
            hooks.seal = [&controller](
                             std::uint64_t gen,
                             const std::array<std::uint8_t,
                                              kindesk::kFileRequestIdBytes>& request_id,
                             std::span<const std::uint8_t> plaintext,
                             std::vector<std::uint8_t>& wire, std::string& hook_error) {
                return controller.sealFileFrame(gen, request_id, plaintext, wire, hook_error);
            };
            hooks.open = [&controller](std::uint64_t gen, std::span<const std::uint8_t> wire,
                                       kindesk::OpenedFileFrame& out,
                                       std::string& hook_error) {
                return controller.openFileFrame(gen, wire, out, hook_error);
            };
            hooks.list_missing = [&exchange](const std::string& after, int limit) {
                return exchange.listMissing(after, limit);
            };
            hooks.describe = [&exchange](const std::vector<std::string>& keys) {
                return exchange.describe(keys);
            };
            hooks.read_piece = [&exchange](const std::string& key, std::uint64_t offset,
                                           std::uint32_t length) {
                return exchange.readPiece(key, offset, length);
            };
            hooks.submit_piece = [&exchange](const std::string& key, const std::string& sha,
                                             std::uint64_t total, std::uint64_t offset,
                                             std::span<const std::uint8_t> data) {
                return exchange.submitPiece(key, sha, total, offset, data);
            };
            hooks.flood = [this, idx](const std::string& topic,
                                      std::span<const std::uint8_t> wire) {
                if (idx == 0) {
                    if (online_b && worker_b) {
                        worker_b->onFrame(topic, wire);
                    }
                } else {
                    if (online_a && worker_a) {
                        worker_a->onFrame(topic, wire);
                    }
                }
            };
            hooks.lan_peers = [this, idx]() -> std::uint64_t {
                return idx == 0 ? lan_peers_a : lan_peers_b;
            };
            hooks.now_ms = [this]() { return now; };
            return hooks;
        };

        worker_a = std::make_unique<kindesk::FileSyncWorker>(
            make_hooks(0), kindesk::FileSyncConfig{});
        worker_b = std::make_unique<kindesk::FileSyncWorker>(
            make_hooks(1), kindesk::FileSyncConfig{});
        return true;
    }

    kindesk::SyncEngine* engineA() { return controller_a->syncEngineForTesting(); }
    kindesk::SyncEngine* engineB() { return controller_b->syncEngineForTesting(); }

    bool publishEvent(const std::string& event_id, std::size_t size,
                      std::string& event_json_out) {
        kindesk::SyncEngine* engine = engineA();
        if (engine == nullptr) {
            return false;
        }
        const std::string hlc = "0001765000000000-000000-peer-a";
        event_json_out = synthesizeEventJson(event_id, hlc, size);
        if (event_json_out.empty()) {
            return false;
        }
        kindesk::SignedSealedEvent signed_ev;
        std::vector<std::uint8_t> wire;
        bool offloaded = false;
        if (!engine->sealAndSignEventJson(event_id, hlc, event_json_out, signed_ev, wire,
                                          &offloaded, error)) {
            return false;
        }
        return transport_a->publish(engine->topicIdHex(), wire, error);
    }

    void stepWorkers() {
        if (worker_a && online_a) {
            worker_a->stepForTesting(now);
        }
        if (worker_b && online_b) {
            worker_b->stepForTesting(now);
        }
    }

    void retryPendingB() {
        kindesk::SyncEngine* engine = engineB();
        if (engine == nullptr) {
            return;
        }
        kindesk::SyncStats stats;
        std::string retry_error;
        (void)engine->retryPendingApplies(stats, retry_error);
    }

    void advance(std::uint64_t delta_ms = 20) {
        now += delta_ms;
        stepWorkers();
        retryPendingB();
    }

    template <typename Pred>
    bool runUntil(Pred pred, std::uint64_t max_ms = 10000, std::uint64_t step_ms = 20) {
        const std::uint64_t deadline = now + max_ms;
        while (true) {
            if (pred()) {
                return true;
            }
            if (now >= deadline) {
                return pred();
            }
            advance(step_ms);
        }
    }

    bool applied(const std::string& event_id) {
        std::lock_guard<std::mutex> lock(applied_mu);
        return std::find(applied_ids.begin(), applied_ids.end(), event_id) != applied_ids.end();
    }

    std::string appliedBody(const std::string& event_id) {
        std::lock_guard<std::mutex> lock(applied_mu);
        for (std::size_t i = 0; i < applied_ids.size(); ++i) {
            if (applied_ids[i] == event_id) {
                return applied_bodies[i];
            }
        }
        return std::string();
    }
};

std::size_t countItems(const std::string& json) {
    kindesk::JsonValue root;
    std::string error;
    if (!kindesk::JsonParser(json).parse(root, error)) {
        return 0;
    }
    const kindesk::JsonValue* items = kindesk::findMember(root, "items");
    if (items == nullptr || items->type != kindesk::JsonValue::Type::Array) {
        return 0;
    }
    return items->items.size();
}

// ============================================================== 1 and 2 =====
void test_large_event_transfers_over_lan() {
    BlobSyncEnv env;
    REQUIRE(env.ok);

    const std::string event_id = "b3-large-event-0001";
    std::string event_json;
    REQUIRE(env.publishEvent(event_id, 400u * 1024u, event_json));
    REQUIRE(!env.applied(event_id));

    // All 7 chunks (400 KiB / 64 KiB) are wanted immediately: openVerifiedFrame
    // attempted every chunk before failing, rather than stopping at chunk 0.
    const std::string wanted_json = env.exchange_b->listMissing("", 200);
    CHECK(countItems(wanted_json) == 7);
    const std::size_t wanted_callbacks = static_cast<std::size_t>(env.wanted_calls_b.load());
    CHECK(wanted_callbacks >= 7);

    REQUIRE(env.runUntil([&]() { return env.applied(event_id); }, 10000, 20));
    CHECK(env.complete_calls_b.load() >= 7);
    const std::string expected_body = "{\"events\":[" + event_json + "]}";
    CHECK(env.appliedBody(event_id) == expected_body);
}

void test_small_event_not_blocked_by_large() {
    BlobSyncEnv env;
    REQUIRE(env.ok);

    const std::string large_id = "b3-large-0002";
    std::string large_json;
    REQUIRE(env.publishEvent(large_id, 400u * 1024u, large_json));
    REQUIRE(!env.applied(large_id));
    CHECK(env.engineB()->pendingApplyCount() == 1);

    // A small event sent while the large record waits for chunks applies at
    // once, without the file worker taking a step.
    const std::string small_id = "b3-small-0002";
    std::string small_json;
    REQUIRE(env.publishEvent(small_id, 2u * 1024u, small_json));
    CHECK(env.applied(small_id));
    CHECK(!env.applied(large_id));
    CHECK(env.engineB()->pendingApplyCount() == 1);

    // The large record still lands later.
    REQUIRE(env.runUntil([&]() { return env.applied(large_id); }, 10000, 20));
    CHECK(env.appliedBody(small_id) == "{\"events\":[" + small_json + "]}");
    CHECK(env.appliedBody(large_id) == "{\"events\":[" + large_json + "]}");
}

// ==================================================================== 3 =====
void test_lan_down_storage_fallback_pacing() {
    TempDir root("/tmp/kd-b3-fallback-XXXXXX");
    REQUIRE(!root.path().empty());
    SharedBlobStore remote;
    TestStorageAdapter storage(root.path() + "/store", remote);
    kindesk::LocalDirStorageAdapter cache(root.path() + "/cache");
    std::uint64_t now = 1000;
    std::uint64_t peers = 1;
    kindesk::SyncBlobExchange exchange(
        storage, cache, root.path() + "/index", emptyEngineFunctions(),
        kindesk::SyncBlobExchangeCallbacks{
            [&peers]() { return peers; }, nullptr, nullptr, [&now]() { return now; }});

    std::vector<std::uint8_t> out;
    std::string error;
    const auto want = [&](const std::string& cid) {
        return exchange.adapter().getBlob(locatorFor(cid, "remote1"), out, error);
    };

    // (a) LAN reachable: no Storage lookup for 60 s, and never from getBlob,
    // whose caller holds the controller's lock.
    const std::vector<std::uint8_t> bytes1 = synthBytes(4096, 11);
    const std::string cid1 = cidForBytes(bytes1);
    remote.put(cid1, bytes1);
    CHECK(!want(cid1));
    CHECK(kindesk::isBlobPendingError(error));
    now += 59999;
    (void)exchange.listMissing("", 200);
    CHECK(storage.get_calls.load() == 0);
    now += 1;
    CHECK(!want(cid1));
    CHECK(storage.get_calls.load() == 0);
    (void)exchange.listMissing("", 200);
    CHECK(storage.get_calls.load() == 1);
    REQUIRE(want(cid1));
    CHECK(out == bytes1);

    // (b) No LAN peers: Storage is asked at the next listing.
    peers = 0;
    const std::vector<std::uint8_t> bytes2 = synthBytes(2048, 22);
    const std::string cid2 = cidForBytes(bytes2);
    remote.put(cid2, bytes2);
    CHECK(!want(cid2));
    (void)exchange.listMissing("", 200);
    REQUIRE(want(cid2));
    CHECK(out == bytes2);
    CHECK(storage.get_calls.load() == 2);

    // (c) A blob nobody has: tries spread out, and other blobs still get theirs.
    const std::string ghost = ghostCid("b3-fallback-ghost");
    int before = storage.get_calls.load();
    for (int second = 0; second < 3600; second += 2) {
        CHECK(!want(ghost));
        (void)exchange.listMissing("", 200);
        now += 2000;
    }
    CHECK(storage.get_calls.load() - before == 4);  // at 0, 1, 6 and 21 minutes
    const std::vector<std::uint8_t> bytes3 = synthBytes(1024, 33);
    const std::string cid3 = cidForBytes(bytes3);
    remote.put(cid3, bytes3);
    CHECK(!want(cid3));
    (void)exchange.listMissing("", 200);
    CHECK(want(cid3));
}

// ==================================================================== 4 =====
std::string submitState(const std::string& json) {
    kindesk::JsonValue root;
    std::string error;
    if (!kindesk::JsonParser(json).parse(root, error)) {
        return std::string();
    }
    std::string state;
    kindesk::jsonString(root, "state", &state);
    return state;
}

std::uint64_t submitReceived(const std::string& json) {
    kindesk::JsonValue root;
    std::string error;
    if (!kindesk::JsonParser(json).parse(root, error)) {
        return 0;
    }
    std::size_t received = 0;
    kindesk::jsonSize(root, "received", &received);
    return static_cast<std::uint64_t>(received);
}

void test_tampered_wrong_hash_oversize_refused() {
    TempDir root("/tmp/kd-b3-refuse-XXXXXX");
    REQUIRE(!root.path().empty());
    SharedBlobStore remote;
    TestStorageAdapter storage(root.path() + "/store", remote);
    std::atomic<int> complete_count{0};
    kindesk::SyncBlobExchange exchange(
        storage, storage.local(), root.path() + "/index", emptyEngineFunctions(),
        kindesk::SyncBlobExchangeCallbacks{
            []() -> std::uint64_t { return 1; }, nullptr,
            [&complete_count]() { complete_count.fetch_add(1); },
            []() -> std::uint64_t { return 5000; }});

    const std::vector<std::uint8_t> blob = synthBytes(600u * 1024u, 44);
    const std::string hash = shaOf(blob);
    const std::string cid = cidForHash(hash);
    const std::string key = blobKeyForHash(hash);
    std::vector<std::uint8_t> discard;
    std::string error;
    CHECK(!exchange.adapter().getBlob(locatorFor(cid, "remote1"), discard, error));
    CHECK(kindesk::isBlobPendingError(error));

    const std::size_t piece0 = 512u * 1024u;
    const std::span<const std::uint8_t> data0(blob.data(), piece0);
    const std::span<const std::uint8_t> data1(blob.data() + piece0, blob.size() - piece0);

    // Wrong hash (must equal the key hash).
    const std::string wrong_sha = kindesk::sha256Hex(std::span<const std::uint8_t>(
        reinterpret_cast<const std::uint8_t*>("wrong"), 5));
    CHECK(submitState(exchange.submitPiece(key, wrong_sha, blob.size(), 0, data0)) ==
          "rejected");

    // Oversize total (> 1 MiB).
    CHECK(submitState(exchange.submitPiece(key, hash, kindesk::kSyncBlobMaxServeBytes + 1, 0,
                                           data0)) == "rejected");

    // Metadata-invalid piece (offset past declared total).
    CHECK(submitState(exchange.submitPiece(key, hash, blob.size(), blob.size() + 1, data0)) ==
          "rejected");

    // Tampered content: complete length but wrong final digest.
    const std::string partial = exchange.submitPiece(key, hash, blob.size(), 0, data0);
    CHECK(submitState(partial) == "partial");
    CHECK(submitReceived(partial) == piece0);
    std::vector<std::uint8_t> tampered(data1.begin(), data1.end());
    tampered[0] ^= 0xff;
    const std::string refused =
        exchange.submitPiece(key, hash, blob.size(), piece0,
                             std::span<const std::uint8_t>(tampered.data(), tampered.size()));
    CHECK(submitState(refused) == "rejected");
    CHECK(complete_count.load() == 0);

    // An honest second source can start from zero and complete.
    const std::string p0 = exchange.submitPiece(key, hash, blob.size(), 0, data0);
    CHECK(submitState(p0) == "partial");
    const std::string p1 = exchange.submitPiece(key, hash, blob.size(), piece0, data1);
    CHECK(submitState(p1) == "complete");
    CHECK(submitReceived(p1) == blob.size());
    CHECK(complete_count.load() == 1);

    // Stored in local cache and served/described.
    const std::string described = exchange.describe({key});
    kindesk::JsonValue root_json;
    std::string parse_error;
    REQUIRE(kindesk::JsonParser(described).parse(root_json, parse_error));
    const kindesk::JsonValue* files = kindesk::findMember(root_json, "files");
    REQUIRE(files != nullptr && files->type == kindesk::JsonValue::Type::Array);
    REQUIRE(files->items.size() == 1);
    std::size_t size = 0;
    CHECK(kindesk::jsonSize(files->items[0], "size", &size));
    CHECK(size == blob.size());
    auto piece = exchange.readPiece(key, 0, static_cast<std::uint32_t>(blob.size()));
    REQUIRE(piece.has_value());
    CHECK(*piece == blob);

    // No longer wanted after completion.
    CHECK(submitState(exchange.submitPiece(key, hash, blob.size(), 0, data0)) == "not_wanted");
}

// ==================================================================== 5 =====
void test_backup_chunk_not_served_and_index_persists() {
    TempDir root("/tmp/kd-b3-index-XXXXXX");
    REQUIRE(!root.path().empty());
    kindesk::LocalDirStorageAdapter storage(root.path() + "/store");
    const std::string index_path = root.path() + "/sync_blob_index";

    const std::vector<std::uint8_t> backup = synthBytes(1500, 55);
    std::string backup_cid;
    std::string error;
    REQUIRE(storage.putBlob(std::span<const std::uint8_t>(backup.data(), backup.size()),
                            backup_cid, error));
    const std::string backup_hash = backup_cid.substr(kindesk::kCidPrefixLength);
    const std::string backup_key = blobKeyForHash(backup_hash);

    const std::vector<std::uint8_t> offloaded = synthBytes(2000, 66);
    const std::vector<std::uint8_t> too_big = synthBytes(kindesk::kSyncBlobMaxServeBytes + 1, 77);
    const std::string off_hash = shaOf(offloaded);
    const std::string off_key = blobKeyForHash(off_hash);
    const std::string big_hash = shaOf(too_big);
    const std::string big_key = blobKeyForHash(big_hash);
    std::string off_cid;
    std::string big_cid;

    {
        kindesk::SyncBlobExchange exchange(storage, storage, index_path,
                                           emptyEngineFunctions());
        REQUIRE(exchange.adapter().putBlob(
            std::span<const std::uint8_t>(offloaded.data(), offloaded.size()), off_cid, error));
        REQUIRE(exchange.adapter().putBlob(
            std::span<const std::uint8_t>(too_big.data(), too_big.size()), big_cid, error));

        // Backup chunk is physically present in the same local store but is
        // neither in the index nor ever served/described.
        kindesk::JsonValue root_json;
        std::string parse_error;
        REQUIRE(kindesk::JsonParser(exchange.describe({backup_key})).parse(root_json,
                                                                          parse_error));
        const kindesk::JsonValue* files = kindesk::findMember(root_json, "files");
        REQUIRE(files != nullptr && files->type == kindesk::JsonValue::Type::Array);
        CHECK(files->items.empty());
        CHECK(!exchange.readPiece(backup_key, 0, 100).has_value());

        // Offloaded chunk is served.
        CHECK(exchange.describe({off_key}).find(off_hash) != std::string::npos);
        auto served = exchange.readPiece(off_key, 0, 2000);
        REQUIRE(served.has_value());
        CHECK(*served == offloaded);

        // Over 1 MiB is never described or served.
        CHECK(exchange.describe({big_key}).find("files\":[]") != std::string::npos);
        CHECK(!exchange.readPiece(big_key, 0, 100).has_value());
    }

    struct stat st {};
    REQUIRE(::stat(index_path.c_str(), &st) == 0);
    CHECK((st.st_mode & 0777) == 0600);

    // Restart: a fresh exchange loads the persistent index.
    {
        kindesk::SyncBlobExchange restarted(storage, storage, index_path,
                                            emptyEngineFunctions());
        CHECK(restarted.describe({off_key}).find(off_hash) != std::string::npos);
        auto served = restarted.readPiece(off_key, 100, 500);
        REQUIRE(served.has_value());
        CHECK(served->size() == 500);
        CHECK(std::equal(served->begin(), served->end(), offloaded.begin() + 100));
        CHECK(restarted.describe({backup_key}).find("files\":[]") != std::string::npos);
        CHECK(!restarted.readPiece(backup_key, 0, 100).has_value());
    }
}

// ==================================================================== 6 =====
void test_engine_isolation_mixed_and_counts() {
    TempDir root("/tmp/kd-b3-engine-XXXXXX");
    REQUIRE(!root.path().empty());
    kindesk::LocalDirStorageAdapter storage(root.path() + "/store");

    std::mutex mu;
    std::vector<std::string> list_calls;
    std::vector<std::vector<std::string>> describe_keys;
    std::vector<std::string> read_keys;
    std::vector<std::string> submit_keys;
    bool list_fails = false;
    const std::string file_key = "original:01234567-89ab-cdef-0123-456789abcdef";
    const std::string file_sha(64, 'a');

    kindesk::SyncBlobEngineFunctions funcs;
    funcs.list_missing = [&](const std::string& after, int limit) {
        std::lock_guard<std::mutex> lock(mu);
        list_calls.push_back(after + ":" + std::to_string(limit));
        if (list_fails) {
            throw std::runtime_error("synthetic engine missing-list failure");
        }
        if (after == "nextkey") {
            return std::string("{\"items\":[],\"next\":null,\"missing_total\":5,"
                               "\"held_back_total\":2}");
        }
        return std::string("{\"items\":[{\"key\":\"") + file_key +
               "\",\"document_sync_uid\":\"synth\",\"sha256\":\"" + file_sha +
               "\",\"size\":123,\"partial\":null}],\"next\":\"nextkey\","
               "\"missing_total\":5,\"held_back_total\":2}";
    };
    funcs.describe = [&](const std::vector<std::string>& keys) {
        std::lock_guard<std::mutex> lock(mu);
        describe_keys.push_back(keys);
        return std::string("{\"files\":[{\"key\":\"") + file_key +
               "\",\"size\":77,\"sha256\":\"" + file_sha + "\"}]}";
    };
    funcs.read_piece = [&](const std::string& key, std::uint64_t,
                           std::uint32_t length) -> std::optional<std::vector<std::uint8_t>> {
        std::lock_guard<std::mutex> lock(mu);
        read_keys.push_back(key);
        return std::vector<std::uint8_t>(length, 0x42);
    };
    funcs.submit_piece = [&](const std::string& key, const std::string&, std::uint64_t,
                             std::uint64_t, std::span<const std::uint8_t>) {
        std::lock_guard<std::mutex> lock(mu);
        submit_keys.push_back(key);
        return std::string("{\"state\":\"partial\",\"received\":3}");
    };

    std::uint64_t now = 9000;
    kindesk::SyncBlobExchange exchange(
        storage, storage, root.path() + "/index", funcs,
        kindesk::SyncBlobExchangeCallbacks{
            []() -> std::uint64_t { return 1; }, nullptr, nullptr,
            [&now]() { return now; }});

    const std::vector<std::uint8_t> offloaded = synthBytes(1800, 88);
    const std::string off_hash = shaOf(offloaded);
    const std::string off_key = blobKeyForHash(off_hash);
    std::string point_cid;
    std::string error;
    REQUIRE(exchange.adapter().putBlob(
        std::span<const std::uint8_t>(offloaded.data(), offloaded.size()), point_cid, error));

    // Create one wanted blob (no LAN peer would answer it).
    const std::string wanted_hash = shaOf(synthBytes(100, 99));
    const std::string wanted_key = blobKeyForHash(wanted_hash);
    std::vector<std::uint8_t> discard;
    CHECK(!exchange.adapter().getBlob(locatorFor(cidForHash(wanted_hash), "remote1"), discard,
                                      error));
    CHECK(kindesk::isBlobPendingError(error));

    // Mixed describe is split and merged; the engine never sees blob keys.
    const std::string mixed = exchange.describe({off_key, file_key});
    kindesk::JsonValue root_json;
    std::string parse_error;
    REQUIRE(kindesk::JsonParser(mixed).parse(root_json, parse_error));
    const kindesk::JsonValue* files = kindesk::findMember(root_json, "files");
    REQUIRE(files != nullptr && files->type == kindesk::JsonValue::Type::Array);
    CHECK(files->items.size() == 2);
    bool saw_blob = false;
    bool saw_engine = false;
    for (const auto& item : files->items) {
        std::string key;
        if (kindesk::jsonString(item, "key", &key)) {
            saw_blob = saw_blob || key == off_key;
            saw_engine = saw_engine || key == file_key;
        }
    }
    CHECK(saw_blob);
    CHECK(saw_engine);
    {
        std::lock_guard<std::mutex> lock(mu);
        REQUIRE(describe_keys.size() == 1);
        CHECK(describe_keys[0].size() == 1);
        CHECK(describe_keys[0][0] == file_key);
        CHECK(describe_keys[0][0].rfind("blob:", 0) != 0);
    }

    // Blob reads/submits never reach the engine; non-blob ones do.
    CHECK(exchange.readPiece(off_key, 0, 100).has_value());
    CHECK(!exchange.readPiece(wanted_key, 0, 100).has_value());
    CHECK(exchange.readPiece(file_key, 0, 4).has_value());
    CHECK(exchange.submitPiece(wanted_key, wanted_hash, 100, 0,
                               std::span<const std::uint8_t>(
                                   reinterpret_cast<const std::uint8_t*>("x"), 1)) ==
          "{\"state\":\"partial\",\"received\":1}");
    CHECK(submitState(exchange.submitPiece(file_key, file_sha, 4, 0,
                                           std::span<const std::uint8_t>(
                                               reinterpret_cast<const std::uint8_t*>("abcd"),
                                               4))) == "partial");
    {
        std::lock_guard<std::mutex> lock(mu);
        for (const std::string& key : read_keys) {
            CHECK(key.rfind("blob:", 0) != 0);
        }
        REQUIRE(read_keys.size() == 1);
        CHECK(read_keys[0] == file_key);
        REQUIRE(submit_keys.size() == 1);
        CHECK(submit_keys[0] == file_key);
    }

    // listMissing: wanted blobs come first on page one only; totals preserved.
    const std::string first = exchange.listMissing("", 200);
    kindesk::JsonValue missing_root;
    REQUIRE(kindesk::JsonParser(first).parse(missing_root, parse_error));
    const kindesk::JsonValue* items = kindesk::findMember(missing_root, "items");
    REQUIRE(items != nullptr && items->type == kindesk::JsonValue::Type::Array);
    REQUIRE(items->items.size() == 2);
    std::string first_key;
    std::string first_sha;
    REQUIRE(kindesk::jsonString(items->items[0], "key", &first_key));
    REQUIRE(kindesk::jsonString(items->items[0], "sha256", &first_sha));
    CHECK(first_key == wanted_key);
    CHECK(first_sha == wanted_hash);
    CHECK(kindesk::findMember(items->items[0], "size") != nullptr);
    CHECK(kindesk::findMember(items->items[0], "size")->type ==
          kindesk::JsonValue::Type::Null);
    CHECK(kindesk::findMember(items->items[0], "partial") != nullptr);
    CHECK(kindesk::findMember(items->items[0], "partial")->type ==
          kindesk::JsonValue::Type::Null);
    std::size_t total_missing = 0;
    std::size_t total_held = 0;
    CHECK(kindesk::jsonSize(missing_root, "missing_total", &total_missing));
    CHECK(kindesk::jsonSize(missing_root, "held_back_total", &total_held));
    CHECK(total_missing == 5);
    CHECK(total_held == 2);
    std::string next_token;
    CHECK(kindesk::jsonString(missing_root, "next", &next_token));
    CHECK(next_token == "nextkey");

    const std::string second = exchange.listMissing("nextkey", 200);
    CHECK(countItems(second) == 0);
    CHECK(second.find("blob:") == std::string::npos);

    // Engine failure still returns wanted blobs on the first page.
    {
        std::lock_guard<std::mutex> lock(mu);
        list_fails = true;
    }
    const std::string failed_page = exchange.listMissing("", 200);
    kindesk::JsonValue failed_root;
    REQUIRE(kindesk::JsonParser(failed_page).parse(failed_root, parse_error));
    const kindesk::JsonValue* failed_items = kindesk::findMember(failed_root, "items");
    REQUIRE(failed_items != nullptr &&
            failed_items->type == kindesk::JsonValue::Type::Array);
    REQUIRE(failed_items->items.size() == 1);
    std::string failed_key;
    REQUIRE(kindesk::jsonString(failed_items->items[0], "key", &failed_key));
    CHECK(failed_key == wanted_key);

    // Malformed engine JSON is treated the same way.
    const std::string bad_page = exchange.listMissingFromEngineJson("not-json", "", 200);
    CHECK(bad_page.find(wanted_key) != std::string::npos);

    // FileSyncWorker counts engine files only (totals are not inflated).
    {
        std::lock_guard<std::mutex> lock(mu);
        list_fails = false;
    }
    kindesk::FileSyncHooks hooks;
    hooks.ready = [](std::string& topic, std::string& pub, std::uint64_t& gen) {
        topic = "/kindesk-files/1/synthetic-topic/proto";
        pub = std::string(64, 'b');
        gen = 1;
        return kindesk::AutoSyncOutcome::Ran;
    };
    hooks.seal = [](std::uint64_t, const std::array<std::uint8_t, kindesk::kFileRequestIdBytes>&,
                    std::span<const std::uint8_t>, std::vector<std::uint8_t>&,
                    std::string&) { return false; };
    hooks.open = [](std::uint64_t, std::span<const std::uint8_t>, kindesk::OpenedFileFrame&,
                    std::string&) { return false; };
    hooks.list_missing = [&exchange](const std::string& after, int limit) {
        return exchange.listMissing(after, limit);
    };
    hooks.describe = [&exchange](const std::vector<std::string>& keys) {
        return exchange.describe(keys);
    };
    hooks.read_piece = [&exchange](const std::string& key, std::uint64_t offset,
                                   std::uint32_t length) {
        return exchange.readPiece(key, offset, length);
    };
    hooks.submit_piece = [&exchange](const std::string& key, const std::string& sha,
                                     std::uint64_t total, std::uint64_t offset,
                                     std::span<const std::uint8_t> data) {
        return exchange.submitPiece(key, sha, total, offset, data);
    };
    hooks.flood = [](const std::string&, std::span<const std::uint8_t>) {};
    hooks.lan_peers = []() -> std::uint64_t { return 0; };
    hooks.now_ms = [&now]() { return now; };
    kindesk::FileSyncWorker worker(hooks, kindesk::FileSyncConfig{});
    worker.stepForTesting(now);
    const kindesk::FileSyncSnapshot snap = worker.snapshot();
    CHECK(snap.files_missing == 5);
    CHECK(snap.files_held_back == 2);
}

// ==================================================================== 7 =====
void test_caps_and_expiry() {
    TempDir root("/tmp/kd-b3-caps-XXXXXX");
    REQUIRE(!root.path().empty());
    SharedBlobStore remote;
    TestStorageAdapter storage(root.path() + "/store", remote);
    std::uint64_t now = 20000;
    const std::string index_path = root.path() + "/index";

    // Wanted cap 256, oldest dropped.
    {
        kindesk::SyncBlobExchange exchange(
            storage, storage.local(), index_path, emptyEngineFunctions(),
            kindesk::SyncBlobExchangeCallbacks{
                []() -> std::uint64_t { return 1; }, nullptr, nullptr,
                [&now]() { return now; }});
        std::string oldest_key;
        for (int i = 0; i < 260; ++i) {
            const std::string cid = ghostCid("wanted-" + std::to_string(i));
            if (i == 0) {
                oldest_key = "blob:" + cid.substr(kindesk::kCidPrefixLength);
            }
            std::vector<std::uint8_t> discard;
            std::string error;
            CHECK(!exchange.adapter().getBlob(locatorFor(cid, "remote1"), discard, error));
            ++now;
        }
        const std::string listed = exchange.listMissing("", 200);
        CHECK(countItems(listed) == 256);
        CHECK(listed.find(oldest_key) == std::string::npos);
        const std::string newest_cid = ghostCid("wanted-259");
        CHECK(listed.find(blobKeyForHash(newest_cid.substr(kindesk::kCidPrefixLength))) !=
              std::string::npos);

        // 10 minutes idle drops every wanted CID.
        now += kindesk::kSyncBlobWantedExpiryMs;
        CHECK(countItems(exchange.listMissing("", 200)) == 0);
    }

    // Assembly cap: 8 blobs kept, LRU dropped.
    {
        kindesk::SyncBlobExchange exchange(
            storage, storage.local(), root.path() + "/index2", emptyEngineFunctions(),
            kindesk::SyncBlobExchangeCallbacks{
                []() -> std::uint64_t { return 1; }, nullptr, nullptr,
                [&now]() { return now; }});
        std::vector<std::vector<std::uint8_t>> blobs;
        std::vector<std::string> hashes;
        for (int i = 0; i < 9; ++i) {
            blobs.push_back(synthBytes(100, 300u + static_cast<unsigned>(i)));
            hashes.push_back(shaOf(blobs.back()));
            std::vector<std::uint8_t> discard;
            std::string error;
            CHECK(!exchange.adapter().getBlob(
                locatorFor(cidForHash(hashes.back()), "remote1"), discard, error));
            ++now;
        }
        for (int i = 0; i < 9; ++i) {
            const std::string key = blobKeyForHash(hashes[i]);
            const std::string response = exchange.submitPiece(
                key, hashes[i], 100, 0,
                std::span<const std::uint8_t>(blobs[i].data(), 50));
            CHECK(submitState(response) == "partial");
            CHECK(submitReceived(response) == 50);
            ++now;
        }
        // Blob 0 was least recently used among the 9 partials and was evicted;
        // blob 1 is still assembled and completes.
        const std::string kept = exchange.submitPiece(
            blobKeyForHash(hashes[1]), hashes[1], 100, 50,
            std::span<const std::uint8_t>(blobs[1].data() + 50, 50));
        CHECK(submitState(kept) == "complete");
        const std::string evicted = exchange.submitPiece(
            blobKeyForHash(hashes[0]), hashes[0], 100, 50,
            std::span<const std::uint8_t>(blobs[0].data() + 50, 50));
        CHECK(submitState(evicted) == "partial");
        CHECK(submitReceived(evicted) == 0);

        // 60 s idle drops a partial assembly.
        const std::vector<std::uint8_t> idle_blob = synthBytes(100, 999);
        const std::string idle_hash = shaOf(idle_blob);
        std::vector<std::uint8_t> discard;
        std::string error;
        CHECK(!exchange.adapter().getBlob(
            locatorFor(cidForHash(idle_hash), "remote1"), discard, error));
        const std::string key = blobKeyForHash(idle_hash);
        CHECK(submitState(exchange.submitPiece(
                  key, idle_hash, 100, 0,
                  std::span<const std::uint8_t>(idle_blob.data(), 50))) == "partial");
        now += kindesk::kSyncBlobAssemblyIdleMs + 1;
        const std::string after_idle = exchange.submitPiece(
            key, idle_hash, 100, 50,
            std::span<const std::uint8_t>(idle_blob.data() + 50, 50));
        CHECK(submitState(after_idle) == "partial");
        CHECK(submitReceived(after_idle) == 0);
    }

    // Persistent index cap 4096: oldest dropped when a new CID is added.
    {
        TempDir cap_root("/tmp/kd-b3-indexcap-XXXXXX");
        REQUIRE(!cap_root.path().empty());
        kindesk::LocalDirStorageAdapter cap_storage(cap_root.path() + "/store");
        const std::string cap_index = cap_root.path() + "/index";
        {
            std::ofstream out(cap_index, std::ios::binary | std::ios::trunc);
            REQUIRE(static_cast<bool>(out));
            for (int i = 0; i < 4100; ++i) {
                const std::string seed = "index-seed-" + std::to_string(i);
                const std::string digest = kindesk::sha256Hex(std::span<const std::uint8_t>(
                    reinterpret_cast<const std::uint8_t*>(seed.data()), seed.size()));
                out << "kdc1_" << digest << "\n";
            }
        }
        ::chmod(cap_index.c_str(), 0600);
        kindesk::SyncBlobExchange capped(cap_storage, cap_storage, cap_index,
                                         emptyEngineFunctions());
        const std::vector<std::uint8_t> fresh = synthBytes(64, 1234);
        std::string fresh_cid;
        std::string error;
        REQUIRE(capped.adapter().putBlob(
            std::span<const std::uint8_t>(fresh.data(), fresh.size()), fresh_cid, error));
        std::string text;
        REQUIRE(readFileText(cap_index, text));
        std::size_t lines = 0;
        for (char c : text) {
            if (c == '\n') {
                ++lines;
            }
        }
        CHECK(lines == kindesk::kSyncBlobIndexCap);
        CHECK(text.find(fresh_cid) != std::string::npos);
        const std::string first_seed = "index-seed-0";
        const std::string first_digest = kindesk::sha256Hex(std::span<const std::uint8_t>(
            reinterpret_cast<const std::uint8_t*>(first_seed.data()), first_seed.size()));
        CHECK(text.find("kdc1_" + first_digest) == std::string::npos);
    }
}

void test_lock_during_fetch_then_unlock_applies() {
    BlobSyncEnv env;
    REQUIRE(env.ok);

    const std::string event_id = "b3-lock-mid-fetch";
    std::string event_json;
    REQUIRE(env.publishEvent(event_id, 400u * 1024u, event_json));
    REQUIRE(!env.applied(event_id));

    // Let at least one chunk arrive, then lock before the event completes.
    REQUIRE(env.runUntil([&]() { return env.complete_calls_b.load() >= 1; }, 5000, 20));
    REQUIRE(!env.applied(event_id));

    std::string error;
    REQUIRE(env.controller_b->lockSession(env.token_b, error));
    kindesk::wipeString(env.token_b);
    env.token_b.clear();
    // The locked worker must not drain the remaining exchange state.
    env.stepWorkers();
    CHECK(!env.applied(event_id));

    std::string new_token;
    REQUIRE(env.controller_b->unlockSession(kPassphrase, new_token, error));
    env.token_b = new_token;
    kindesk::SyncEngine* new_engine = env.engineB();
    REQUIRE(new_engine != nullptr);
    REQUIRE(env.installApplyHook(new_engine));

    REQUIRE(env.runUntil([&]() { return env.applied(event_id); }, 10000, 20));
    CHECK(env.appliedBody(event_id) == "{\"events\":[" + event_json + "]}");
}

// ==================================================================== 8 =====
void test_concurrency_get_list_submit() {
    TempDir root("/tmp/kd-b3-stress-XXXXXX");
    REQUIRE(!root.path().empty());
    SharedBlobStore remote;
    TestStorageAdapter storage(root.path() + "/store", remote);
    std::atomic<int> complete_count{0};
    std::uint64_t now = 1'000'000;
    kindesk::SyncBlobExchange exchange(
        storage, storage.local(), root.path() + "/index", emptyEngineFunctions(),
        kindesk::SyncBlobExchangeCallbacks{
            []() -> std::uint64_t { return 1; },
            nullptr,
            [&complete_count]() { complete_count.fetch_add(1); },
            [&now]() { return now; }});

    // Local offloaded blobs for describe/read/getBlob.
    std::vector<std::string> local_keys;
    std::vector<std::vector<std::uint8_t>> local_blobs;
    for (int i = 0; i < 6; ++i) {
        local_blobs.push_back(synthBytes(4096, 700u + static_cast<unsigned>(i)));
        local_keys.push_back(blobKeyForHash(shaOf(local_blobs.back())));
        std::string cid;
        std::string error;
        REQUIRE(exchange.adapter().putBlob(
            std::span<const std::uint8_t>(local_blobs.back().data(),
                                          local_blobs.back().size()),
            cid, error));
    }

    // Wanted blobs for concurrent piece submission (2 pieces each).
    const std::size_t piece_size = 64u * 1024u;
    const std::size_t total = 2 * piece_size;
    const int wanted_count = 8;
    std::vector<std::string> wanted_hashes;
    std::vector<std::vector<std::uint8_t>> wanted_blobs;
    std::vector<std::string> ghost_cids;
    for (int i = 0; i < wanted_count; ++i) {
        wanted_blobs.push_back(synthBytes(total, 800u + static_cast<unsigned>(i)));
        wanted_hashes.push_back(shaOf(wanted_blobs.back()));
        std::string error;
        std::vector<std::uint8_t> discard;
        CHECK(!exchange.adapter().getBlob(
            locatorFor(cidForHash(wanted_hashes.back()), "remote1"), discard, error));
    }
    for (int i = 0; i < 12; ++i) {
        ghost_cids.push_back(ghostCid("stress-ghost-" + std::to_string(i)));
    }

    std::atomic<bool> failed{false};
    std::vector<std::thread> threads;

    // Submitters: 4 threads, two blobs each, two pieces per blob.
    for (int worker = 0; worker < 4; ++worker) {
        threads.emplace_back([&, worker]() {
            for (int j = 0; j < 2; ++j) {
                const int index = worker * 2 + j;
                const std::string key = blobKeyForHash(wanted_hashes[index]);
                const auto& blob = wanted_blobs[index];
                const std::string r0 = exchange.submitPiece(
                    key, wanted_hashes[index], total, 0,
                    std::span<const std::uint8_t>(blob.data(), piece_size));
                if (submitState(r0) != "partial") {
                    failed.store(true);
                }
                const std::string r1 = exchange.submitPiece(
                    key, wanted_hashes[index], total, piece_size,
                    std::span<const std::uint8_t>(blob.data() + piece_size, piece_size));
                if (submitState(r1) != "complete") {
                    failed.store(true);
                }
            }
        });
    }

    // Hammer getBlob (local hits + wanted misses), listMissing, describe/read.
    for (int worker = 0; worker < 2; ++worker) {
        threads.emplace_back([&, worker]() {
            for (int i = 0; i < 150; ++i) {
                const std::string& key = local_keys[static_cast<std::size_t>((i + worker) %
                                                                             local_keys.size())];
                const std::string hash = key.substr(5);
                std::vector<std::uint8_t> bytes;
                std::string error;
                const bool ok = exchange.adapter().getBlob(
                    locatorFor(cidForHash(hash), "remote1"), bytes, error);
                if (!ok || bytes.size() != 4096) {
                    failed.store(true);
                }
                const std::string ghost = ghost_cids[static_cast<std::size_t>(
                    (i + worker) % ghost_cids.size())];
                bytes.clear();
                (void)exchange.adapter().getBlob(locatorFor(ghost, "remote1"), bytes, error);
            }
        });
    }
    for (int worker = 0; worker < 2; ++worker) {
        threads.emplace_back([&, worker]() {
            for (int i = 0; i < 150; ++i) {
                const std::string json = exchange.listMissing("", 200);
                if (json.find("\"items\"") == std::string::npos) {
                    failed.store(true);
                }
                const std::string& key =
                    local_keys[static_cast<std::size_t>((i + worker) % local_keys.size())];
                const std::string described = exchange.describe({key});
                if (described.find(key.substr(5)) == std::string::npos) {
                    failed.store(true);
                }
                auto piece = exchange.readPiece(key, 0, 64);
                if (!piece.has_value() || piece->size() != 64) {
                    failed.store(true);
                }
            }
        });
    }
    for (std::thread& t : threads) {
        t.join();
    }

    CHECK(!failed.load());
    CHECK(complete_count.load() == wanted_count);
    for (int i = 0; i < wanted_count; ++i) {
        const std::string key = blobKeyForHash(wanted_hashes[i]);
        auto piece = exchange.readPiece(key, 0, static_cast<std::uint32_t>(total));
        CHECK(piece.has_value());
        if (piece.has_value()) {
            CHECK(*piece == wanted_blobs[static_cast<std::size_t>(i)]);
        }
    }
}

struct TestCase {
    const char* name;
    void (*fn)();
};

const TestCase kTests[] = {
    {"test_large_event_transfers_over_lan", &test_large_event_transfers_over_lan},
    {"test_small_event_not_blocked_by_large", &test_small_event_not_blocked_by_large},
    {"test_lan_down_storage_fallback_pacing", &test_lan_down_storage_fallback_pacing},
    {"test_tampered_wrong_hash_oversize_refused", &test_tampered_wrong_hash_oversize_refused},
    {"test_backup_chunk_not_served_and_index_persists",
     &test_backup_chunk_not_served_and_index_persists},
    {"test_engine_isolation_mixed_and_counts", &test_engine_isolation_mixed_and_counts},
    {"test_caps_and_expiry", &test_caps_and_expiry},
    {"test_lock_during_fetch_then_unlock_applies",
     &test_lock_during_fetch_then_unlock_applies},
    {"test_concurrency_get_list_submit", &test_concurrency_get_list_submit},
};

}  // namespace

int main(int argc, char** argv) {
    if (argc >= 2) {
        for (const TestCase& test : kTests) {
            if (std::strcmp(argv[1], test.name) == 0) {
                g_current_test = test.name;
                test.fn();
                std::printf("%s: %d checks, %d failures\n", test.name, g_checks, g_failures);
                return g_failures == 0 ? 0 : 1;
            }
        }
        std::printf("unknown test: %s\n", argv[1]);
        return 2;
    }
    for (const TestCase& test : kTests) {
        const int before_checks = g_checks;
        const int before_failures = g_failures;
        g_current_test = test.name;
        test.fn();
        std::printf("%s: %d checks, %d failures\n", test.name, g_checks - before_checks,
                    g_failures - before_failures);
    }
    std::printf("total: %d checks, %d failures\n", g_checks, g_failures);
    return g_failures == 0 ? 0 : 1;
}
