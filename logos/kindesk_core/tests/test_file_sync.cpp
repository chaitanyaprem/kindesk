// Spec B1c tests: KDF1 codec, two/three-household file transfer over a fake
// LAN with loss/delay/duplication/reordering, resume/recovery/serving rules,
// and the binary-safe engine client.
//
// No test framework: the same CHECK/REQUIRE macros as the other kindesk_core
// test binaries keep the standalone build dependency-free. Every byte in every
// test is synthetic; no PHI and no secret is ever printed.
#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <filesystem>
#include <fstream>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <random>
#include <set>
#include <span>
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include <arpa/inet.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

#include "crypto.hpp"
#include "device_identity.hpp"
#include "engine_supervisor.hpp"
#include "file_frames.hpp"
#include "file_sync_worker.hpp"
#include "household_controller.hpp"
#include "secret_wipe.hpp"
#include "storage_adapter.hpp"
#include "uds_client.hpp"

#ifndef KINDESK_PYTHON_BIN
#define KINDESK_PYTHON_BIN ""
#endif
#ifndef KINDESK_REPO_ROOT
#define KINDESK_REPO_ROOT ""
#endif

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

std::uint64_t realNowMs() {
    return static_cast<std::uint64_t>(std::chrono::duration_cast<std::chrono::milliseconds>(
                                          std::chrono::system_clock::now().time_since_epoch())
                                          .count());
}

std::vector<std::uint8_t> bytesOf(const std::string& value) {
    return std::vector<std::uint8_t>(value.begin(), value.end());
}

bool containsBytes(const std::vector<std::uint8_t>& haystack, const std::vector<std::uint8_t>& needle) {
    if (needle.empty() || haystack.size() < needle.size()) {
        return false;
    }
    return std::search(haystack.begin(), haystack.end(), needle.begin(), needle.end()) !=
           haystack.end();
}

bool containsString(const std::vector<std::uint8_t>& haystack, const std::string& needle) {
    return containsBytes(haystack, bytesOf(needle));
}

std::vector<std::uint8_t> synthBytes(std::size_t size, std::uint32_t seed) {
    std::vector<std::uint8_t> out(size);
    std::uint32_t state = seed * 2654435761u + 17u;
    for (std::size_t i = 0; i < size; ++i) {
        state = state * 1664525u + 1013904223u;
        out[i] = static_cast<std::uint8_t>((state >> 16) & 0xff);
    }
    return out;
}

std::string synthUuid(int n) {
    char buffer[64] = {};
    std::snprintf(buffer, sizeof(buffer), "%08x-1111-2222-3333-%012x", n & 0xffffffff,
                  n & 0xffffffff);
    return std::string(buffer);
}

std::string synthKey(const char* prefix, int n) {
    return std::string(prefix) + ":" + synthUuid(n);
}

std::string keySha(const std::vector<std::uint8_t>& bytes) {
    return kindesk::sha256Hex(std::span<const std::uint8_t>(bytes.data(), bytes.size()));
}

std::array<std::uint8_t, 32> pubFromHex(const std::string& hex) {
    std::vector<std::uint8_t> bytes;
    if (!kindesk::fromHex(hex, bytes) || bytes.size() != 32) {
        return std::array<std::uint8_t, 32>{};
    }
    std::array<std::uint8_t, 32> out{};
    std::copy(bytes.begin(), bytes.end(), out.begin());
    return out;
}

const char kTestPassphrase[] = "synthetic-b1c-file-sync-passphrase";

/// A transport that succeeds publish/subscribe and tracks nothing: file sync
/// only needs the controller's sync engine to exist for pairing/rotation.
class NullTransport : public kindesk::MessagingTransport {
public:
    bool publish(const std::string&, std::span<const std::uint8_t>, std::string&) override {
        return true;
    }
    void subscribe(const std::string&, MessageCallback) override {}
    bool isOnline() const override { return true; }
};

struct PairFixture {
    TempDir scratch{"/tmp/kd-b1c-fx-XXXXXX"};
    std::uint64_t now = 0;
    kindesk::EngineSupervisor supervisor;
    std::unique_ptr<kindesk::LocalDirStorageAdapter> storage;
    std::vector<std::unique_ptr<NullTransport>> transports;
    std::vector<std::unique_ptr<kindesk::HouseholdController>> controllers;
    std::vector<std::string> tokens;
    std::vector<std::string> device_ids;
    std::vector<std::string> ed_hexes;
    std::vector<std::string> x_hexes;
    std::string recovery_phrase;
    bool ok = false;
    std::string error;

    explicit PairFixture(int count, std::uint64_t idle_ms = 900000) {
        if (scratch.path().empty()) {
            error = "mkdtemp failed";
            return;
        }
        now = realNowMs();
        supervisor.setRunningForTesting(true);
        storage = std::make_unique<kindesk::LocalDirStorageAdapter>(scratch.path() + "/storage");
        for (int i = 0; i < count; ++i) {
            transports.push_back(std::make_unique<NullTransport>());
            kindesk::HouseholdControllerConfig config;
            config.state_dir = scratch.path() + "/state-" + std::to_string(i);
            config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
            config.session_idle_timeout_ms = idle_ms;
            config.now_ms_fn = [this]() { return now; };
            controllers.push_back(std::make_unique<kindesk::HouseholdController>(
                std::move(config), &supervisor, storage.get(), transports.back().get()));
            tokens.emplace_back();
            device_ids.emplace_back();
            ed_hexes.emplace_back();
            x_hexes.emplace_back();
        }
        if (count <= 0) {
            ok = true;
            return;
        }
        std::string wrap;
        if (!controllers[0]->initializeHousehold(kTestPassphrase, tokens[0], recovery_phrase, wrap,
                                                 error)) {
            return;
        }
        if (!controllers[0]->getDevicePublicIdentity(tokens[0], device_ids[0], ed_hexes[0],
                                                     x_hexes[0], error)) {
            return;
        }
        for (int i = 1; i < count; ++i) {
            if (!controllers[i]->prepareJoinerIdentity(kTestPassphrase, tokens[i], error) ||
                !controllers[i]->getDevicePublicIdentity(tokens[i], device_ids[i], ed_hexes[i],
                                                         x_hexes[i], error)) {
                return;
            }
            if (!controllers[0]->addTrustedPeer(tokens[0], ed_hexes[i], x_hexes[i], error)) {
                return;
            }
            std::string invite;
            std::string sender_ed;
            if (!controllers[0]->createPairingInvite(tokens[0], x_hexes[i], invite, sender_ed,
                                                     error) ||
                !controllers[i]->acceptPairingInvite(tokens[i], sender_ed, invite, error)) {
                return;
            }
            for (int j = 1; j < i; ++j) {
                if (!controllers[j]->addTrustedPeer(tokens[j], ed_hexes[i], x_hexes[i], error)) {
                    return;
                }
            }
        }
        ok = true;
    }

    ~PairFixture() {
        for (std::string& token : tokens) {
            kindesk::wipeString(token);
        }
        kindesk::wipeString(recovery_phrase);
        for (std::string& ed : ed_hexes) {
            kindesk::wipeString(ed);
        }
        for (std::string& x : x_hexes) {
            kindesk::wipeString(x);
        }
    }

    std::string householdTopicHex() {
        kindesk::SyncEngine* engine = controllers[0]->syncEngineForTesting();
        return engine == nullptr ? std::string() : engine->topicIdHex();
    }
};

/// A fake engine exposing the exact file-sync endpoint semantics over a map of
/// key -> bytes, including resumable incoming parts.
class FakeEngine {
public:
    struct Meta {
        bool has_sha = false;
        std::string sha;
        bool has_size = false;
        std::uint64_t size = 0;
    };
    struct Part {
        std::string sha;
        std::uint64_t total = 0;
        std::vector<std::uint8_t> data;
    };

    void expectKey(const std::string& key, bool has_sha, const std::string& sha, bool has_size,
                   std::uint64_t size) {
        std::lock_guard<std::mutex> lock(mu_);
        Meta meta;
        meta.has_sha = has_sha;
        meta.sha = sha;
        meta.has_size = has_size;
        meta.size = size;
        expected_[key] = meta;
    }

    void putHeld(const std::string& key, const std::vector<std::uint8_t>& bytes) {
        std::lock_guard<std::mutex> lock(mu_);
        held_[key] = bytes;
        Meta& meta = expected_[key];
        meta.has_sha = true;
        meta.sha = keySha(bytes);
        meta.has_size = true;
        meta.size = bytes.size();
    }

    void preloadPart(const std::string& key, const std::string& sha, std::uint64_t total,
                     const std::vector<std::uint8_t>& prefix) {
        std::lock_guard<std::mutex> lock(mu_);
        Part part;
        part.sha = sha;
        part.total = total;
        part.data = prefix;
        parts_[key] = std::move(part);
    }

    void setNoSpace(bool value) {
        std::lock_guard<std::mutex> lock(mu_);
        no_space_ = value;
    }
    void setRejectKey(const std::string& key) {
        std::lock_guard<std::mutex> lock(mu_);
        reject_keys_.insert(key);
    }
    void setNotWantedKey(const std::string& key) {
        std::lock_guard<std::mutex> lock(mu_);
        not_wanted_keys_.insert(key);
    }
    void setSubmitFails(bool value) {
        std::lock_guard<std::mutex> lock(mu_);
        submit_fails_ = value;
    }
    void setHeldBack(std::size_t value) {
        std::lock_guard<std::mutex> lock(mu_);
        held_back_ = value;
    }
    std::size_t describedKeys() {
        std::lock_guard<std::mutex> lock(mu_);
        return described_keys_;
    }
    void setReadDelayMs(std::uint64_t value) { read_delay_ms_.store(value); }

    bool heldEquals(const std::string& key, const std::vector<std::uint8_t>& bytes) {
        std::lock_guard<std::mutex> lock(mu_);
        auto found = held_.find(key);
        return found != held_.end() && found->second == bytes;
    }
    bool hasHeld(const std::string& key) {
        std::lock_guard<std::mutex> lock(mu_);
        return held_.find(key) != held_.end();
    }
    std::size_t partSize(const std::string& key) {
        std::lock_guard<std::mutex> lock(mu_);
        auto found = parts_.find(key);
        return found == parts_.end() ? 0 : found->second.data.size();
    }
    std::size_t heldSize(const std::string& key) {
        std::lock_guard<std::mutex> lock(mu_);
        auto found = held_.find(key);
        return found == held_.end() ? 0 : found->second.size();
    }
    void clearReadLog() {
        std::lock_guard<std::mutex> lock(mu_);
        read_log_.clear();
    }
    std::vector<std::uint64_t> readOffsets(const std::string& key) {
        std::lock_guard<std::mutex> lock(mu_);
        auto found = read_log_.find(key);
        return found == read_log_.end() ? std::vector<std::uint64_t>{} : found->second;
    }

    std::string listMissingJson(const std::string& after, int limit) {
        std::lock_guard<std::mutex> lock(mu_);
        std::vector<std::string> missing;
        for (const auto& entry : expected_) {
            if (held_.find(entry.first) == held_.end()) {
                missing.push_back(entry.first);
            }
        }
        // Like the engine: ordinary reports come before scans.
        std::sort(missing.begin(), missing.end(),
                  [](const std::string& a, const std::string& b) {
                      const bool scan_a = a.rfind("dicom:", 0) == 0;
                      const bool scan_b = b.rfind("dicom:", 0) == 0;
                      return scan_a != scan_b ? scan_b : a < b;
                  });
        std::size_t start = 0;
        if (!after.empty()) {
            for (std::size_t i = 0; i < missing.size(); ++i) {
                if (missing[i] == after) {
                    start = i + 1;
                    break;
                }
            }
        }
        std::vector<std::string> page;
        for (std::size_t i = start; i < missing.size() &&
                                    page.size() < static_cast<std::size_t>(std::max(1, limit));
             ++i) {
            page.push_back(missing[i]);
        }
        const bool has_next =
            !page.empty() && start + page.size() < missing.size();
        std::string json = "{\"items\":[";
        for (std::size_t i = 0; i < page.size(); ++i) {
            const std::string& key = page[i];
            const Meta& meta = expected_[key];
            if (i != 0) {
                json += ",";
            }
            json += "{\"key\":\"" + key + "\",\"document_sync_uid\":\"synth-doc\"";
            json += ",\"sha256\":";
            json += meta.has_sha ? "\"" + meta.sha + "\"" : "null";
            json += ",\"size\":";
            json += meta.has_size ? std::to_string(meta.size) : "null";
            json += ",\"partial\":";
            auto part = parts_.find(key);
            if (part != parts_.end() && !part->second.data.empty()) {
                json += "{\"sha256\":\"" + part->second.sha + "\",\"total\":" +
                        std::to_string(part->second.total) + ",\"received\":" +
                        std::to_string(part->second.data.size()) + "}";
            } else {
                json += "null";
            }
            json += "}";
        }
        json += "],\"next\":";
        json += has_next ? "\"" + page.back() + "\"" : "null";
        json += ",\"missing_total\":" + std::to_string(missing.size());
        json += ",\"held_back_total\":" + std::to_string(held_back_) + "}";
        return json;
    }

    std::string describeJson(const std::vector<std::string>& keys) {
        std::lock_guard<std::mutex> lock(mu_);
        described_keys_ += keys.size();
        std::string json = "{\"files\":[";
        bool first = true;
        for (const std::string& key : keys) {
            auto found = held_.find(key);
            if (found == held_.end()) {
                continue;
            }
            if (!first) {
                json += ",";
            }
            first = false;
            json += "{\"key\":\"" + key + "\",\"size\":" +
                    std::to_string(found->second.size()) + ",\"sha256\":\"" +
                    keySha(found->second) + "\"}";
        }
        json += "]}";
        return json;
    }

    std::optional<std::vector<std::uint8_t>> readPiece(const std::string& key,
                                                        std::uint64_t offset,
                                                        std::uint32_t length) {
        const std::uint64_t delay = read_delay_ms_.load();
        if (delay > 0) {
            std::this_thread::sleep_for(std::chrono::milliseconds(delay));
        }
        std::lock_guard<std::mutex> lock(mu_);
        read_log_[key].push_back(offset);
        auto found = held_.find(key);
        if (found == held_.end()) {
            return std::nullopt;
        }
        if (offset >= found->second.size()) {
            return std::nullopt;
        }
        const std::size_t count = static_cast<std::size_t>(
            std::min<std::uint64_t>(length, found->second.size() - offset));
        std::vector<std::uint8_t> out(found->second.begin() +
                                          static_cast<std::ptrdiff_t>(offset),
                                      found->second.begin() +
                                          static_cast<std::ptrdiff_t>(offset + count));
        return out;
    }

    std::string submitJson(const std::string& key, const std::string& sha, std::uint64_t total,
                           std::uint64_t offset, std::span<const std::uint8_t> data) {
        std::lock_guard<std::mutex> lock(mu_);
        if (submit_fails_) {
            throw std::runtime_error("synthetic engine failure");
        }
        if (not_wanted_keys_.count(key) != 0) {
            expected_.erase(key);
            parts_.erase(key);
            return "{\"state\":\"not_wanted\",\"received\":0}";
        }
        auto expected = expected_.find(key);
        if (expected == expected_.end()) {
            return "{\"state\":\"not_wanted\",\"received\":0}";
        }
        auto held = held_.find(key);
        if (held != held_.end()) {
            return "{\"state\":\"complete\",\"received\":" +
                   std::to_string(held->second.size()) + "}";
        }
        if (reject_keys_.count(key) != 0) {
            return "{\"state\":\"rejected\",\"received\":0}";
        }
        if (!kindesk::isValidFileSha256(sha) || total < 1 || data.empty() ||
            offset > total || data.size() > total - offset) {
            return "{\"state\":\"rejected\",\"received\":0}";
        }
        if (expected->second.has_sha && expected->second.sha != sha) {
            return "{\"state\":\"rejected\",\"received\":0}";
        }
        if (expected->second.has_size && expected->second.size != total) {
            return "{\"state\":\"rejected\",\"received\":0}";
        }
        Part& part = parts_[key];
        if (!part.data.empty() && (part.sha != sha || part.total != total)) {
            part = Part{};
        }
        if (part.sha.empty()) {
            part.sha = sha;
            part.total = total;
        }
        const std::uint64_t received = part.data.size();
        if (offset != received) {
            return "{\"state\":\"partial\",\"received\":" + std::to_string(received) + "}";
        }
        if (received == 0 && no_space_) {
            return "{\"state\":\"no_space\",\"received\":0}";
        }
        part.data.insert(part.data.end(), data.begin(), data.end());
        if (part.data.size() < total) {
            return "{\"state\":\"partial\",\"received\":" +
                   std::to_string(part.data.size()) + "}";
        }
        if (keySha(part.data) != sha) {
            parts_.erase(key);
            return "{\"state\":\"rejected\",\"received\":0}";
        }
        held_[key] = std::move(part.data);
        parts_.erase(key);
        return "{\"state\":\"complete\",\"received\":" + std::to_string(total) + "}";
    }

private:
    mutable std::mutex mu_;
    std::map<std::string, Meta> expected_;
    std::map<std::string, std::vector<std::uint8_t>> held_;
    std::map<std::string, Part> parts_;
    std::set<std::string> reject_keys_;
    std::set<std::string> not_wanted_keys_;
    bool no_space_ = false;
    bool submit_fails_ = false;
    std::size_t held_back_ = 0;
    std::size_t described_keys_ = 0;
    std::map<std::string, std::vector<std::uint64_t>> read_log_;
    std::atomic<std::uint64_t> read_delay_ms_{0};
};

/// In-memory LAN with switchable loss, duplication, delay and reordering.
class FakeLan {
public:
    struct Policy {
        double loss = 0.0;
        double duplicate = 0.0;
        std::uint64_t min_delay_ms = 0;
        std::uint64_t max_delay_ms = 0;
    };
    struct Capture {
        int from = 0;
        std::string topic;
        std::vector<std::uint8_t> wire;
        std::uint64_t time = 0;
    };
    struct Node {
        kindesk::FileSyncWorker* worker = nullptr;
        bool online = true;
    };
    struct Pending {
        std::uint64_t due = 0;
        std::uint64_t seq = 0;
        int from = 0;
        int to = 0;
        std::string topic;
        std::vector<std::uint8_t> wire;
    };

    void addNode(int id) {
        std::lock_guard<std::mutex> lock(mu_);
        nodes_[id] = Node{};
    }
    void setWorker(int id, kindesk::FileSyncWorker* worker) {
        std::lock_guard<std::mutex> lock(mu_);
        nodes_[id].worker = worker;
    }
    void setOnline(int id, bool online) {
        std::lock_guard<std::mutex> lock(mu_);
        auto found = nodes_.find(id);
        if (found != nodes_.end()) {
            found->second.online = online;
        }
    }
    bool isOnline(int id) {
        std::lock_guard<std::mutex> lock(mu_);
        auto found = nodes_.find(id);
        return found != nodes_.end() && found->second.online;
    }
    void setPolicy(const Policy& policy, std::uint64_t seed) {
        std::lock_guard<std::mutex> lock(mu_);
        policy_ = policy;
        rng_.seed(seed);
    }
    void setImmediate(bool value) {
        std::lock_guard<std::mutex> lock(mu_);
        immediate_ = value;
    }
    void setNow(std::uint64_t now) {
        std::lock_guard<std::mutex> lock(mu_);
        now_ = now;
    }
    void clearPending() {
        std::lock_guard<std::mutex> lock(mu_);
        pending_.clear();
    }
    std::uint64_t peerCount(int from) {
        std::lock_guard<std::mutex> lock(mu_);
        std::uint64_t count = 0;
        auto self = nodes_.find(from);
        if (self == nodes_.end() || !self->second.online) {
            return 0;
        }
        for (const auto& entry : nodes_) {
            if (entry.first != from && entry.second.online) {
                ++count;
            }
        }
        return count;
    }
    std::vector<Capture> captures() {
        std::lock_guard<std::mutex> lock(mu_);
        return captures_;
    }
    std::size_t captureCountFrom(int from) {
        std::lock_guard<std::mutex> lock(mu_);
        std::size_t count = 0;
        for (const Capture& capture : captures_) {
            if (capture.from == from) {
                ++count;
            }
        }
        return count;
    }
    void clearCaptures() {
        std::lock_guard<std::mutex> lock(mu_);
        captures_.clear();
    }

    void flood(int from, const std::string& topic, std::span<const std::uint8_t> wire) {
        struct Direct {
            int to = 0;
            std::string topic;
            std::vector<std::uint8_t> wire;
        };
        std::vector<Direct> direct;
        {
            std::lock_guard<std::mutex> lock(mu_);
            Capture cap;
            cap.from = from;
            cap.topic = topic;
            cap.wire.assign(wire.begin(), wire.end());
            cap.time = now_;
            captures_.push_back(std::move(cap));

            auto origin = nodes_.find(from);
            if (origin == nodes_.end() || !origin->second.online) {
                return;
            }
            std::uniform_real_distribution<double> chance(0.0, 1.0);
            std::uniform_int_distribution<std::uint64_t> delay_dist(
                policy_.min_delay_ms, policy_.max_delay_ms);
            for (const auto& entry : nodes_) {
                const int to = entry.first;
                if (to == from || !entry.second.online || entry.second.worker == nullptr) {
                    continue;
                }
                if (policy_.loss > 0.0 && chance(rng_) < policy_.loss) {
                    continue;
                }
                int copies = 1;
                if (policy_.duplicate > 0.0 && chance(rng_) < policy_.duplicate) {
                    copies = 2;
                }
                for (int copy = 0; copy < copies; ++copy) {
                    std::vector<std::uint8_t> copy_wire(wire.begin(), wire.end());
                    if (immediate_) {
                        direct.push_back(Direct{to, topic, std::move(copy_wire)});
                    } else {
                        Pending pending;
                        pending.due = now_ + delay_dist(rng_);
                        pending.seq = seq_++;
                        pending.from = from;
                        pending.to = to;
                        pending.topic = topic;
                        pending.wire = std::move(copy_wire);
                        pending_.push_back(std::move(pending));
                    }
                }
            }
        }
        for (Direct& item : direct) {
            kindesk::FileSyncWorker* worker = nullptr;
            {
                std::lock_guard<std::mutex> lock(mu_);
                auto found = nodes_.find(item.to);
                if (found != nodes_.end() && found->second.online) {
                    worker = found->second.worker;
                }
            }
            if (worker != nullptr) {
                worker->onFrame(item.topic, item.wire);
            }
        }
    }

    void pump(std::uint64_t now) {
        struct Delivery {
            kindesk::FileSyncWorker* worker = nullptr;
            std::string topic;
            std::vector<std::uint8_t> wire;
        };
        std::vector<Delivery> deliveries;
        {
            std::lock_guard<std::mutex> lock(mu_);
            now_ = now;
            std::vector<Pending> due;
            std::vector<Pending> later;
            for (Pending& pending : pending_) {
                if (pending.due <= now) {
                    due.push_back(std::move(pending));
                } else {
                    later.push_back(std::move(pending));
                }
            }
            pending_ = std::move(later);
            std::sort(due.begin(), due.end(), [](const Pending& a, const Pending& b) {
                if (a.due != b.due) {
                    return a.due < b.due;
                }
                return a.seq < b.seq;
            });
            for (Pending& pending : due) {
                auto from = nodes_.find(pending.from);
                auto to = nodes_.find(pending.to);
                if (from == nodes_.end() || !from->second.online ||
                    to == nodes_.end() || !to->second.online || to->second.worker == nullptr) {
                    continue;
                }
                deliveries.push_back(
                    Delivery{to->second.worker, pending.topic, std::move(pending.wire)});
            }
        }
        for (Delivery& delivery : deliveries) {
            delivery.worker->onFrame(delivery.topic, delivery.wire);
        }
    }

private:
    std::mutex mu_;
    std::map<int, Node> nodes_;
    Policy policy_;
    std::mt19937_64 rng_{1};
    std::vector<Pending> pending_;
    std::uint64_t seq_ = 0;
    std::uint64_t now_ = 0;
    bool immediate_ = false;
    std::vector<Capture> captures_;
};

struct Harness {
    PairFixture& fx;
    FakeLan lan;
    std::vector<std::unique_ptr<FakeEngine>> engines;
    std::vector<std::unique_ptr<kindesk::FileSyncWorker>> workers;

    explicit Harness(PairFixture& fixture, bool build_all = true) : fx(fixture) {
        const std::size_t count = fx.controllers.size();
        for (std::size_t i = 0; i < count; ++i) {
            engines.push_back(std::make_unique<FakeEngine>());
            workers.emplace_back();
            lan.addNode(static_cast<int>(i));
        }
        if (build_all) {
            for (std::size_t i = 0; i < count; ++i) {
                buildWorker(static_cast<int>(i));
            }
        }
    }

    FakeEngine& engine(int i) { return *engines[static_cast<std::size_t>(i)]; }

    kindesk::FileSyncHooks makeHooks(int idx) {
        kindesk::FileSyncHooks hooks;
        hooks.ready = [this, idx](std::string& topic, std::string& own_pub,
                                  std::uint64_t& gen) {
            return fx.controllers[static_cast<std::size_t>(idx)]->fileSyncReady(topic, own_pub,
                                                                                gen);
        };
        hooks.seal = [this, idx](std::uint64_t gen,
                                 const std::array<std::uint8_t,
                                                  kindesk::kFileRequestIdBytes>& request_id,
                                 std::span<const std::uint8_t> plaintext,
                                 std::vector<std::uint8_t>& wire, std::string& error) {
            return fx.controllers[static_cast<std::size_t>(idx)]->sealFileFrame(
                gen, request_id, plaintext, wire, error);
        };
        hooks.open = [this, idx](std::uint64_t gen, std::span<const std::uint8_t> wire,
                                 kindesk::OpenedFileFrame& out, std::string& error) {
            return fx.controllers[static_cast<std::size_t>(idx)]->openFileFrame(gen, wire, out,
                                                                                error);
        };
        hooks.list_missing = [this, idx](const std::string& after, int limit) {
            return engine(idx).listMissingJson(after, limit);
        };
        hooks.describe = [this, idx](const std::vector<std::string>& keys) {
            return engine(idx).describeJson(keys);
        };
        hooks.read_piece = [this, idx](const std::string& key, std::uint64_t offset,
                                       std::uint32_t length)
            -> std::optional<std::vector<std::uint8_t>> {
            return engine(idx).readPiece(key, offset, length);
        };
        hooks.submit_piece = [this, idx](const std::string& key, const std::string& sha,
                                         std::uint64_t total, std::uint64_t offset,
                                         std::span<const std::uint8_t> data) {
            return engine(idx).submitJson(key, sha, total, offset, data);
        };
        hooks.flood = [this, idx](const std::string& topic, std::span<const std::uint8_t> wire) {
            lan.flood(idx, topic, wire);
        };
        hooks.lan_peers = [this, idx]() { return lan.peerCount(idx); };
        hooks.now_ms = [this]() { return fx.now; };
        return hooks;
    }

    void buildWorker(int idx) {
        workers[static_cast<std::size_t>(idx)] =
            std::make_unique<kindesk::FileSyncWorker>(makeHooks(idx));
        lan.setWorker(idx, workers[static_cast<std::size_t>(idx)].get());
    }

    void rebuildWorkers() {
        for (std::size_t i = 0; i < workers.size(); ++i) {
            lan.setWorker(static_cast<int>(i), nullptr);
            workers[i].reset();
        }
        lan.clearPending();
        for (std::size_t i = 0; i < workers.size(); ++i) {
            buildWorker(static_cast<int>(i));
        }
    }

    void startWorkers() {
        for (auto& worker : workers) {
            if (worker) {
                worker->start();
            }
        }
    }
    void stopWorkers() {
        for (auto& worker : workers) {
            if (worker) {
                worker->stop();
            }
        }
    }

    void stepNow() {
        lan.setNow(fx.now);
        lan.pump(fx.now);
        for (std::size_t i = 0; i < workers.size(); ++i) {
            if (workers[i] && lan.isOnline(static_cast<int>(i))) {
                workers[i]->stepForTesting(fx.now);
            }
        }
        lan.pump(fx.now);
    }

    void stepOnce(std::uint64_t delta_ms) {
        fx.now += delta_ms;
        stepNow();
    }

    template <typename Pred>
    bool runUntil(Pred pred, std::uint64_t max_ms, std::uint64_t step_ms = 100) {
        const std::uint64_t deadline = fx.now + max_ms;
        while (true) {
            if (pred()) {
                return true;
            }
            if (fx.now > deadline) {
                return pred();
            }
            stepOnce(step_ms);
        }
    }
};

// ===================================================================== 1 ====
void test_codec_round_trip_and_rejections() {
    PairFixture fx(2);
    REQUIRE(fx.ok);
    Harness harness(fx, false);

    std::string topic_a;
    std::string pub_a;
    std::uint64_t gen_a = 0;
    std::string topic_b;
    std::string pub_b;
    std::uint64_t gen_b = 0;
    REQUIRE(fx.controllers[0]->fileSyncReady(topic_a, pub_a, gen_a) ==
            kindesk::AutoSyncOutcome::Ran);
    REQUIRE(fx.controllers[1]->fileSyncReady(topic_b, pub_b, gen_b) ==
            kindesk::AutoSyncOutcome::Ran);
    CHECK(topic_a == topic_b);
    CHECK(topic_a.rfind("/kindesk-files/1/", 0) == 0);
    CHECK(topic_a.size() == std::strlen("/kindesk-files/1/") + 64 + std::strlen("/proto"));
    CHECK(pub_a.size() == 64);
    CHECK(gen_a != 0);

    const std::string key = synthKey("original", 42);
    kindesk::OpenedFileFrame want;
    want.type = kindesk::FileFrameType::Want;
    want.request_id.fill(0x11);
    want.timestamp_ms = fx.now;
    want.to_ed25519.fill(0);
    want.want_keys = {key};

    std::vector<std::uint8_t> plaintext;
    std::string error;
    REQUIRE(kindesk::encodeFilePlaintext(want, plaintext, &error));
    std::vector<std::uint8_t> wire;
    REQUIRE(fx.controllers[0]->sealFileFrame(gen_a, want.request_id, plaintext, wire, error));
    kindesk::wipeBytes(plaintext.data(), plaintext.size());
    CHECK(wire.size() >= kindesk::kFileFrameOverheadBytes);
    CHECK(wire.size() > 4096);  // padded to a 4 KiB bucket

    kindesk::OpenedFileFrame opened;
    REQUIRE(fx.controllers[1]->openFileFrame(gen_b, wire, opened, error));
    CHECK(opened.type == kindesk::FileFrameType::Want);
    CHECK(opened.request_id == want.request_id);
    CHECK(opened.sender_ed25519 == pubFromHex(pub_a));
    CHECK(opened.epoch == 1);
    CHECK(opened.timestamp_ms == want.timestamp_ms);
    CHECK(opened.addressedToAll());
    CHECK(opened.want_keys == want.want_keys);

    // Piece round trip through the same codec.
    const std::vector<std::uint8_t> piece_bytes = {0x00, 0x01, 0x7f, 0xff, 0x00};
    kindesk::OpenedFileFrame piece;
    piece.type = kindesk::FileFrameType::Piece;
    piece.request_id.fill(0x22);
    piece.timestamp_ms = fx.now;
    piece.to_ed25519 = pubFromHex(pub_b);
    piece.piece_key = key;
    piece.piece_sha256 = keySha(piece_bytes);
    piece.piece_total = piece_bytes.size();
    piece.piece_offset = 0;
    piece.piece_data = piece_bytes;
    REQUIRE(kindesk::encodeFilePlaintext(piece, plaintext, &error));
    std::vector<std::uint8_t> piece_wire;
    REQUIRE(fx.controllers[0]->sealFileFrame(gen_a, piece.request_id, plaintext, piece_wire,
                                             error));
    kindesk::wipeBytes(plaintext.data(), plaintext.size());
    kindesk::OpenedFileFrame opened_piece;
    REQUIRE(fx.controllers[1]->openFileFrame(gen_b, piece_wire, opened_piece, error));
    CHECK(opened_piece.type == kindesk::FileFrameType::Piece);
    CHECK(opened_piece.piece_data == piece_bytes);
    CHECK(opened_piece.piece_total == piece_bytes.size());
    CHECK(opened_piece.addressedTo(pubFromHex(pub_b)));
    CHECK(!opened_piece.addressedToAll());

    // Each corrupted header/signature field is refused.
    const auto refused = [&](const std::vector<std::uint8_t>& candidate) {
        kindesk::OpenedFileFrame rejected;
        std::string reject_error;
        return !fx.controllers[1]->openFileFrame(gen_b, candidate, rejected, reject_error);
    };
    {
        std::vector<std::uint8_t> bad = wire;
        bad[0] ^= 0x01;
        CHECK(refused(bad));
    }
    {
        std::vector<std::uint8_t> bad = wire;
        bad[4] = 2;
        CHECK(refused(bad));
    }
    {
        std::vector<std::uint8_t> bad = wire;
        bad[5] ^= 0x01;
        CHECK(refused(bad));
    }
    {
        std::vector<std::uint8_t> bad = wire;
        bad[21] ^= 0x01;
        CHECK(refused(bad));
    }
    {
        std::vector<std::uint8_t> bad = wire;
        bad[56] ^= 0x01;
        CHECK(refused(bad));
    }
    {
        std::vector<std::uint8_t> bad = wire;
        bad[60] = 0xff;
        CHECK(refused(bad));
    }
    {
        std::vector<std::uint8_t> bad = wire;
        bad[61] ^= 0x01;
        CHECK(refused(bad));
    }
    {
        std::vector<std::uint8_t> bad = wire;
        bad[bad.size() - 1] ^= 0x01;
        CHECK(refused(bad));
    }
    {
        std::vector<std::uint8_t> bad = wire;
        bad.push_back(0x00);  // trailing byte
        CHECK(refused(bad));
    }
    {
        std::vector<std::uint8_t> bad = wire;
        bad[57] = 0xff;
        bad[58] = 0xff;
        bad[59] = 0xff;
        bad[60] = 0xff;
        CHECK(refused(bad));
    }
    {
        std::vector<std::uint8_t> bad(kindesk::kMaxFileFrameBytes + 1, 0);
        CHECK(refused(bad));
    }

    // Truncation at every length of the small frame is refused.
    bool all_truncations_refused = true;
    for (std::size_t length = 0; length < wire.size(); ++length) {
        kindesk::OpenedFileFrame rejected;
        std::string reject_error;
        if (fx.controllers[1]->openFileFrame(
                gen_b, std::span<const std::uint8_t>(wire.data(), length), rejected,
                reject_error)) {
            all_truncations_refused = false;
            break;
        }
    }
    CHECK(all_truncations_refused);

    // Control plaintext rejects trailing raw bytes; Piece rejects oversize raw.
    std::vector<std::uint8_t> want_plain;
    REQUIRE(kindesk::encodeFilePlaintext(want, want_plain, &error));
    want_plain.push_back(0x00);
    kindesk::OpenedFileFrame decoded;
    CHECK(!kindesk::decodeFilePlaintext(want_plain, decoded, &error));

    kindesk::OpenedFileFrame oversize_piece = piece;
    oversize_piece.piece_data.assign(kindesk::kFilePieceBytes + 1, 0x41);
    oversize_piece.piece_total = oversize_piece.piece_data.size();
    CHECK(!kindesk::encodeFilePlaintext(oversize_piece, plaintext, &error));

    // Key validator mirrors the B1c regex.
    CHECK(kindesk::isValidFileKey("original:01234567-89ab-cdef-0123-456789abcdef"));
    CHECK(kindesk::isValidFileKey("page:ABCDEF01-89AB-CDEF-0123-456789ABCDEF"));
    CHECK(kindesk::isValidFileKey("dicom:------------------------------------"));
    CHECK(!kindesk::isValidFileKey("original:short"));
    CHECK(!kindesk::isValidFileKey("other:01234567-89ab-cdef-0123-456789abcdef"));
    CHECK(!kindesk::isValidFileKey("original:01234567-89ab-cdef-0123-456789abcde!"));
    CHECK(!kindesk::isValidFileKey(""));
    // Spec B3: `blob:<64 lowercase hex>` is a valid file key.
    CHECK(kindesk::isValidFileKey("blob:" + std::string(64, 'a')));
    CHECK(!kindesk::isValidFileKey("blob:" + std::string(63, 'a')));
    CHECK(!kindesk::isValidFileKey("blob:" + std::string(63, 'a') + "A"));
    CHECK(!kindesk::isValidFileKey("blob:" + std::string(65, 'a')));
    CHECK(!kindesk::isValidFileKey("blob:"));
    CHECK(!kindesk::isValidFileKey("blobx:" + std::string(64, 'a')));
    CHECK(kindesk::formatFileSyncLanTopic("not-hex").empty());
}

// ===================================================================== 2 ====
void test_file_sizes_and_three_hundred_files() {
    PairFixture fx(2);
    REQUIRE(fx.ok);
    Harness harness(fx);
    FakeEngine& source = harness.engine(0);
    FakeEngine& receiver = harness.engine(1);

    struct Spec {
        std::string key;
        std::vector<std::uint8_t> bytes;
        bool known_meta = false;
    };
    std::vector<Spec> files;
    const std::size_t big_sizes[] = {1, 512u * 1024u, 512u * 1024u + 1, 5u * 1024u * 1024u};
    int id = 1;
    for (std::size_t i = 0; i < 4; ++i) {
        Spec spec;
        spec.key = synthKey(i % 2 == 0 ? "original" : "page", id++);
        spec.bytes = synthBytes(big_sizes[i], static_cast<std::uint32_t>(100 + i));
        spec.known_meta = (i % 2 == 0);
        files.push_back(std::move(spec));
    }
    for (int i = 0; i < 300; ++i) {
        Spec spec;
        spec.key = synthKey("page", id++);
        spec.bytes = synthBytes(static_cast<std::size_t>(1 + (i % 37)),
                                static_cast<std::uint32_t>(1000 + i));
        files.push_back(std::move(spec));
    }
    std::uint64_t total_bytes = 0;
    for (const Spec& spec : files) {
        source.putHeld(spec.key, spec.bytes);
        if (spec.known_meta) {
            receiver.expectKey(spec.key, true, keySha(spec.bytes), true, spec.bytes.size());
        } else {
            receiver.expectKey(spec.key, false, std::string(), false, 0);
        }
        total_bytes += spec.bytes.size();
    }

    const bool done = harness.runUntil(
        [&]() {
            for (const Spec& spec : files) {
                if (!receiver.heldEquals(spec.key, spec.bytes)) {
                    return false;
                }
            }
            return true;
        },
        40000, 100);
    if (!done) {
        std::size_t complete = 0;
        for (const Spec& spec : files) {
            if (receiver.heldEquals(spec.key, spec.bytes)) {
                ++complete;
            }
        }
        std::printf("  [test 2] complete=%zu/%zu B_received=%llu B_active=%d B_err=%llu\n",
                    complete, files.size(),
                    static_cast<unsigned long long>(harness.workers[1]->snapshot().files_received),
                    harness.workers[1]->snapshot().active ? 1 : 0,
                    static_cast<unsigned long long>(harness.workers[1]->snapshot().errors));
    }
    REQUIRE(done);
    for (const Spec& spec : files) {
        CHECK(receiver.heldEquals(spec.key, spec.bytes));
    }
    const kindesk::FileSyncSnapshot snap_a = harness.workers[0]->snapshot();
    const kindesk::FileSyncSnapshot snap_b = harness.workers[1]->snapshot();
    CHECK(snap_b.files_received == files.size());
    CHECK(snap_a.files_sent == files.size());
    CHECK(snap_b.bytes_received == total_bytes);
    CHECK(snap_a.bytes_sent == total_bytes);
    CHECK(snap_b.errors == 0);
    CHECK(snap_a.errors == 0);
    CHECK(!snap_b.active);
    CHECK(!snap_a.active);

    // A wake with nothing missing relists (at most every 2 s) and keeps zero.
    fx.now += 3000;
    harness.workers[1]->wake();
    harness.stepOnce(100);
    CHECK(harness.workers[1]->snapshot().files_missing == 0);
    CHECK(harness.workers[1]->snapshot().files_held_back == 0);
}

// ===================================================================== 3 ====
void test_loss_duplication_and_reordering() {
    PairFixture fx(2);
    REQUIRE(fx.ok);
    Harness harness(fx);
    FakeLan::Policy policy;
    policy.loss = 0.2;
    policy.duplicate = 0.2;
    policy.min_delay_ms = 0;
    policy.max_delay_ms = 500;
    harness.lan.setPolicy(policy, 987654321);

    FakeEngine& source = harness.engine(0);
    FakeEngine& receiver = harness.engine(1);
    struct Spec {
        std::string key;
        std::vector<std::uint8_t> bytes;
    };
    std::vector<Spec> files;
    const std::size_t sizes[] = {1, 700u * 1024u, 1536u * 1024u, 17, 4096};
    int id = 1;
    for (std::size_t i = 0; i < 5; ++i) {
        Spec spec;
        spec.key = synthKey(i % 2 == 0 ? "original" : "page", 500 + id++);
        spec.bytes = synthBytes(sizes[i], static_cast<std::uint32_t>(2000 + i));
        source.putHeld(spec.key, spec.bytes);
        receiver.expectKey(spec.key, false, std::string(), false, 0);
        files.push_back(std::move(spec));
    }

    const bool done = harness.runUntil(
        [&]() {
            for (const Spec& spec : files) {
                if (!receiver.heldEquals(spec.key, spec.bytes)) {
                    return false;
                }
            }
            return true;
        },
        200000, 100);
    if (!done) {
        std::printf("  [test 3] B_files_received=%llu B_errors=%llu B_rejected=%llu\n",
                    static_cast<unsigned long long>(harness.workers[1]->snapshot().files_received),
                    static_cast<unsigned long long>(harness.workers[1]->snapshot().errors),
                    static_cast<unsigned long long>(harness.workers[1]->snapshot().frames_rejected));
    }
    REQUIRE(done);
    for (const Spec& spec : files) {
        CHECK(receiver.heldEquals(spec.key, spec.bytes));
    }
    CHECK(harness.workers[1]->snapshot().errors == 0);
}

// ===================================================================== 4 ====
void test_resume_from_partial_after_worker_recreated() {
    PairFixture fx(2);
    REQUIRE(fx.ok);
    Harness harness(fx);
    FakeEngine& source = harness.engine(0);
    FakeEngine& receiver = harness.engine(1);
    const std::string key = synthKey("page", 700);
    const std::vector<std::uint8_t> bytes =
        synthBytes(12u * 512u * 1024u - 1234u, 4242);
    const std::string sha = keySha(bytes);
    source.putHeld(key, bytes);
    receiver.expectKey(key, false, std::string(), false, 0);

    const std::size_t target_piece = 512u * 1024u;
    const bool paused = harness.runUntil(
        [&]() {
            const std::size_t part = receiver.partSize(key);
            return part >= target_piece && part < bytes.size();
        },
        20000, 50);
    REQUIRE(paused);
    const std::size_t partial_received = receiver.partSize(key);
    REQUIRE(partial_received > 0);
    REQUIRE(partial_received < bytes.size());

    harness.rebuildWorkers();
    source.clearReadLog();

    const bool done = harness.runUntil([&]() { return receiver.heldEquals(key, bytes); },
                                       30000, 100);
    REQUIRE(done);
    const std::vector<std::uint64_t> offsets = source.readOffsets(key);
    REQUIRE(!offsets.empty());
    bool none_below_partial = true;
    for (const std::uint64_t offset : offsets) {
        if (offset < partial_received) {
            none_below_partial = false;
            break;
        }
    }
    CHECK(none_below_partial);
    CHECK(offsets.front() == partial_received);
}

// ===================================================================== 5 ====
void test_two_sources_with_different_sha_no_thrash() {
    PairFixture fx(3);
    REQUIRE(fx.ok);
    Harness harness(fx);
    FakeEngine& source_a = harness.engine(0);
    FakeEngine& receiver = harness.engine(1);
    FakeEngine& source_c = harness.engine(2);
    const std::string key = synthKey("page", 800);
    const std::vector<std::uint8_t> bytes_a =
        synthBytes(3u * 512u * 1024u + 77u, 5101);
    std::vector<std::uint8_t> bytes_c = synthBytes(3u * 512u * 1024u + 77u, 8202);
    // Ensure the two sources really differ in content and hash.
    bytes_c[0] ^= 0x5a;
    REQUIRE(keySha(bytes_a) != keySha(bytes_c));
    source_a.putHeld(key, bytes_a);
    source_c.putHeld(key, bytes_c);
    receiver.expectKey(key, false, std::string(), false, 0);

    const bool done = harness.runUntil(
        [&]() {
            return receiver.heldEquals(key, bytes_a) || receiver.heldEquals(key, bytes_c);
        },
        30000, 100);
    REQUIRE(done);
    const bool used_a = source_a.readOffsets(key).size() > 0;
    const bool used_c = source_c.readOffsets(key).size() > 0;
    CHECK(used_a != used_c);
    CHECK(receiver.heldEquals(key, used_a ? bytes_a : bytes_c));
    CHECK(harness.workers[1]->snapshot().errors == 0);
}

// ===================================================================== 6 ====
void test_source_vanishes_mid_file() {
    PairFixture fx(3);
    REQUIRE(fx.ok);
    Harness harness(fx);
    FakeEngine& source_a = harness.engine(0);
    FakeEngine& receiver = harness.engine(1);
    FakeEngine& source_c = harness.engine(2);
    const std::string key = synthKey("original", 900);
    const std::vector<std::uint8_t> bytes =
        synthBytes(11u * 512u * 1024u + 99u, 6060);
    source_a.putHeld(key, bytes);
    source_c.putHeld(key, bytes);
    receiver.expectKey(key, false, std::string(), false, 0);

    const bool first_part = harness.runUntil(
        [&]() {
            const std::size_t part = receiver.partSize(key);
            return part >= 512u * 1024u && part < bytes.size();
        },
        15000, 100);
    REQUIRE(first_part);
    // Source A leaves the LAN mid-file; C remains and had offered the file.
    harness.lan.setOnline(0, false);
    const std::size_t before_switch = receiver.partSize(key);
    REQUIRE(before_switch > 0);
    REQUIRE(before_switch < bytes.size());

    const bool done = harness.runUntil([&]() { return receiver.heldEquals(key, bytes); },
                                       90000, 100);
    REQUIRE(done);
    CHECK(harness.workers[1]->snapshot().errors == 0);
    const std::vector<std::uint64_t> c_offsets = source_c.readOffsets(key);
    REQUIRE(!c_offsets.empty());
    CHECK(c_offsets.front() >= before_switch);
}

// ===================================================================== 7 ====
void test_lock_mid_transfer_and_idle_expiry() {
    const std::uint64_t idle_ms = 5000;
    PairFixture fx(2, idle_ms);
    REQUIRE(fx.ok);
    Harness harness(fx);
    FakeLan::Policy policy;
    policy.min_delay_ms = 600;
    policy.max_delay_ms = 600;
    harness.lan.setPolicy(policy, 7);

    FakeEngine& source = harness.engine(0);
    FakeEngine& receiver = harness.engine(1);
    const std::string key = synthKey("original", 1001);
    const std::vector<std::uint8_t> bytes =
        synthBytes(20u * 512u * 1024u, 7070);
    source.putHeld(key, bytes);
    receiver.expectKey(key, true, keySha(bytes), true, bytes.size());

    const std::uint64_t start_ms = fx.now;
    const bool locked = harness.runUntil(
        [&]() { return !fx.controllers[1]->isUnlocked(); }, idle_ms + 4000, 100);
    REQUIRE(locked);
    const std::uint64_t locked_at_ms = fx.now;
    CHECK(locked_at_ms - start_ms <= idle_ms + 500);
    const std::size_t part_at_lock = receiver.partSize(key);
    CHECK(part_at_lock > 0);
    CHECK(part_at_lock < bytes.size());
    CHECK(harness.workers[1]->snapshot().files_missing == 0);
    CHECK(!harness.workers[1]->snapshot().active);

    // While locked, no new frame leaves device B.
    const std::size_t b_captures_at_lock = harness.lan.captureCountFrom(1);
    for (int i = 0; i < 20; ++i) {
        harness.stepOnce(100);
    }
    CHECK(harness.lan.captureCountFrom(1) == b_captures_at_lock);
    CHECK(!fx.controllers[1]->isUnlocked());

    // Both sessions idled out; unlock both and finish from the part the engine
    // already holds.
    for (int idx = 0; idx < 2; ++idx) {
        std::string new_token;
        std::string error;
        REQUIRE(fx.controllers[idx]->unlockSession(kTestPassphrase, new_token, error));
        kindesk::wipeString(fx.tokens[idx]);
        fx.tokens[idx] = new_token;
    }
    FakeLan::Policy fast;
    harness.lan.setPolicy(fast, 8);
    harness.workers[0]->wake();
    harness.workers[1]->wake();
    const bool done = harness.runUntil([&]() { return receiver.heldEquals(key, bytes); },
                                       20000, 100);
    REQUIRE(done);
    CHECK(fx.controllers[1]->isUnlocked());
    CHECK(harness.workers[1]->snapshot().errors == 0);
}

// ===================================================================== 8 ====
void test_hostile_frames_ignored_and_counted() {
    PairFixture fx(3);
    REQUIRE(fx.ok);
    Harness harness(fx, false);
    harness.buildWorker(1);  // device B is the target under test
    // B holds a file so a replayed Get would produce a Piece.
    const std::string held_key = synthKey("original", 1100);
    const std::vector<std::uint8_t> held_bytes = synthBytes(100, 1111);
    harness.engine(1).putHeld(held_key, held_bytes);

    harness.stepNow();  // B becomes ready and publishes its LAN topic

    std::string topic_b;
    std::string pub_b;
    std::uint64_t gen_b = 0;
    REQUIRE(fx.controllers[1]->fileSyncReady(topic_b, pub_b, gen_b) ==
            kindesk::AutoSyncOutcome::Ran);
    std::string topic_a;
    std::string pub_a;
    std::uint64_t gen_a = 0;
    REQUIRE(fx.controllers[0]->fileSyncReady(topic_a, pub_a, gen_a) ==
            kindesk::AutoSyncOutcome::Ran);
    std::string topic_c;
    std::string pub_c;
    std::uint64_t gen_c = 0;
    REQUIRE(fx.controllers[2]->fileSyncReady(topic_c, pub_c, gen_c) ==
            kindesk::AutoSyncOutcome::Ran);
    const std::string household_topic = fx.householdTopicHex();
    REQUIRE(household_topic.size() == 64);

    const auto deliver_to_b = [&](const std::string& topic,
                                  const std::vector<std::uint8_t>& wire) {
        harness.workers[1]->onFrame(topic, wire);
        harness.workers[1]->stepForTesting(fx.now);
    };
    const auto rejected_now = [&]() {
        return harness.workers[1]->snapshot().frames_rejected;
    };

    // Wrong topic: dropped before any crypto and counted.
    kindesk::OpenedFileFrame want;
    want.type = kindesk::FileFrameType::Want;
    want.request_id.fill(0x31);
    want.timestamp_ms = fx.now;
    want.to_ed25519.fill(0);
    want.want_keys = {synthKey("page", 1101)};
    std::vector<std::uint8_t> plaintext;
    std::string error;
    REQUIRE(kindesk::encodeFilePlaintext(want, plaintext, &error));
    std::vector<std::uint8_t> want_wire;
    REQUIRE(fx.controllers[0]->sealFileFrame(gen_a, want.request_id, plaintext, want_wire,
                                             error));
    kindesk::wipeBytes(plaintext.data(), plaintext.size());
    {
        const std::uint64_t before = rejected_now();
        deliver_to_b("/kindesk-files/1/" + std::string(64, 'a') + "/proto", want_wire);
        CHECK(rejected_now() > before);
    }

    // Stranger: valid outer shape and signature, but not a trusted active peer.
    {
        const std::uint64_t before = rejected_now();
        kindesk::DeviceIdentity stranger;
        REQUIRE(kindesk::DeviceIdentity::generate(stranger, &error));
        std::vector<std::uint8_t> dummy_sealed(
            kindesk::sealedEnvelopeSize(kindesk::kFileControlPadQuantum), 0);
        std::array<std::uint8_t, kindesk::kFileRequestIdBytes> req{};
        req.fill(0x32);
        std::vector<std::uint8_t> stranger_wire;
        REQUIRE(kindesk::encodeFileWireFrame(stranger, household_topic, req, 1, dummy_sealed,
                                             stranger_wire, &error));
        deliver_to_b(topic_b, stranger_wire);
        CHECK(rejected_now() > before);
    }

    // Stale timestamp (older than kRbsrMaxClockSkewMs).
    {
        const std::uint64_t before = rejected_now();
        kindesk::OpenedFileFrame stale = want;
        stale.request_id.fill(0x33);
        stale.timestamp_ms = fx.now - kindesk::kRbsrMaxClockSkewMs - 5000;
        REQUIRE(kindesk::encodeFilePlaintext(stale, plaintext, &error));
        std::vector<std::uint8_t> stale_wire;
        REQUIRE(fx.controllers[0]->sealFileFrame(gen_a, stale.request_id, plaintext, stale_wire,
                                                 error));
        kindesk::wipeBytes(plaintext.data(), plaintext.size());
        deliver_to_b(topic_b, stale_wire);
        CHECK(rejected_now() > before);
    }

    // Valid Get from A produces exactly one Piece; replay produces none.
    kindesk::OpenedFileFrame get_frame;
    get_frame.type = kindesk::FileFrameType::Get;
    get_frame.request_id.fill(0x41);
    get_frame.timestamp_ms = fx.now;
    get_frame.to_ed25519 = pubFromHex(pub_b);
    get_frame.get.key = held_key;
    get_frame.get.sha256 = keySha(held_bytes);
    get_frame.get.offset = 0;
    get_frame.get.length = static_cast<std::uint32_t>(held_bytes.size());
    REQUIRE(kindesk::encodeFilePlaintext(get_frame, plaintext, &error));
    std::vector<std::uint8_t> get_wire;
    REQUIRE(fx.controllers[0]->sealFileFrame(gen_a, get_frame.request_id, plaintext, get_wire,
                                             error));
    kindesk::wipeBytes(plaintext.data(), plaintext.size());
    const std::size_t b_captures_before = harness.lan.captureCountFrom(1);
    deliver_to_b(topic_b, get_wire);
    const std::size_t b_captures_after = harness.lan.captureCountFrom(1);
    CHECK(b_captures_after == b_captures_before + 1);
    {
        const std::uint64_t before = rejected_now();
        deliver_to_b(topic_b, get_wire);
        CHECK(rejected_now() > before);
        CHECK(harness.lan.captureCountFrom(1) == b_captures_after);
    }

    // Unsolicited Piece (small and large) is ignored and counted.
    {
        const std::uint64_t before = rejected_now();
        kindesk::OpenedFileFrame piece;
        piece.type = kindesk::FileFrameType::Piece;
        piece.request_id.fill(0x51);
        piece.timestamp_ms = fx.now;
        piece.to_ed25519.fill(0);  // everyone; still not an outstanding Get
        piece.piece_key = held_key;
        piece.piece_sha256 = keySha(held_bytes);
        piece.piece_total = held_bytes.size();
        piece.piece_offset = 0;
        piece.piece_data = held_bytes;
        REQUIRE(kindesk::encodeFilePlaintext(piece, plaintext, &error));
        std::vector<std::uint8_t> piece_wire;
        REQUIRE(fx.controllers[0]->sealFileFrame(gen_a, piece.request_id, plaintext, piece_wire,
                                                 error));
        kindesk::wipeBytes(plaintext.data(), plaintext.size());
        deliver_to_b(topic_b, piece_wire);
        CHECK(rejected_now() > before);
    }
    {
        const std::uint64_t before = rejected_now();
        kindesk::OpenedFileFrame piece;
        piece.type = kindesk::FileFrameType::Piece;
        piece.request_id.fill(0x52);
        piece.timestamp_ms = fx.now;
        piece.to_ed25519.fill(0);
        piece.piece_key = held_key;
        piece.piece_sha256 = keySha(held_bytes);
        piece.piece_total = 600000;
        piece.piece_offset = 0;
        piece.piece_data.assign(kindesk::kFilePieceBytes, 0x42);
        REQUIRE(kindesk::encodeFilePlaintext(piece, plaintext, &error));
        std::vector<std::uint8_t> piece_wire;
        REQUIRE(fx.controllers[0]->sealFileFrame(gen_a, piece.request_id, plaintext, piece_wire,
                                                 error));
        kindesk::wipeBytes(plaintext.data(), plaintext.size());
        deliver_to_b(topic_b, piece_wire);
        CHECK(rejected_now() > before);
    }

    // Piece from another trusted member device (sender mismatch) is ignored,
    // and the real source still completes the transfer.
    {
        Harness fetch(fx);
        FakeEngine& source_engine = fetch.engine(0);
        FakeEngine& receiver_engine = fetch.engine(1);
        const std::string key = synthKey("page", 1102);
        const std::vector<std::uint8_t> bytes = synthBytes(128, 2222);
        source_engine.putHeld(key, bytes);
        receiver_engine.expectKey(key, false, std::string(), false, 0);
        FakeLan::Policy slow;
        slow.min_delay_ms = 1000;
        slow.max_delay_ms = 1000;
        fetch.lan.setPolicy(slow, 10);

        const bool got_get = fetch.runUntil(
            [&]() {
                const std::vector<FakeLan::Capture> caps = fetch.lan.captures();
                int from_b = 0;
                for (const FakeLan::Capture& cap : caps) {
                    if (cap.from == 1) {
                        ++from_b;
                    }
                }
                return from_b >= 2;  // Want then Get
            },
            10000, 50);
        REQUIRE(got_get);
        std::vector<std::uint8_t> get_wire_b;
        for (const FakeLan::Capture& cap : fetch.lan.captures()) {
            if (cap.from == 1) {
                get_wire_b = cap.wire;
            }
        }
        kindesk::FileWireFrame structural;
        REQUIRE(kindesk::parseFileWireFrame(get_wire_b, structural, &error));

        kindesk::OpenedFileFrame c_piece;
        c_piece.type = kindesk::FileFrameType::Piece;
        c_piece.request_id = structural.request_id;
        c_piece.timestamp_ms = fx.now;
        c_piece.to_ed25519 = pubFromHex(pub_b);
        c_piece.piece_key = key;
        c_piece.piece_sha256 = keySha(bytes);
        c_piece.piece_total = bytes.size();
        c_piece.piece_offset = 0;
        c_piece.piece_data = bytes;
        REQUIRE(kindesk::encodeFilePlaintext(c_piece, plaintext, &error));
        std::vector<std::uint8_t> c_piece_wire;
        REQUIRE(fx.controllers[2]->sealFileFrame(gen_c, c_piece.request_id, plaintext,
                                                 c_piece_wire, error));
        kindesk::wipeBytes(plaintext.data(), plaintext.size());
        const std::uint64_t before = fetch.workers[1]->snapshot().frames_rejected;
        std::string recv_topic;
        std::string recv_pub;
        std::uint64_t recv_gen = 0;
        REQUIRE(fx.controllers[1]->fileSyncReady(recv_topic, recv_pub, recv_gen) ==
                kindesk::AutoSyncOutcome::Ran);
        fetch.workers[1]->onFrame(recv_topic, c_piece_wire);
        fetch.stepNow();
        CHECK(fetch.workers[1]->snapshot().frames_rejected > before);
        CHECK(!receiver_engine.hasHeld(key));

        FakeLan::Policy fast;
        fetch.lan.setPolicy(fast, 11);
        const bool done = fetch.runUntil(
            [&]() { return receiver_engine.heldEquals(key, bytes); }, 20000, 100);
        REQUIRE(done);
    }

    // Revoked sender: B revokes C, then C's validly signed frame is refused.
    {
        std::uint32_t new_epoch = 0;
        std::string wrap_cid;
        std::size_t pushed = 0;
        std::size_t pending = 0;
        std::string rotate_error;
        REQUIRE(fx.controllers[1]->rotateEpoch(fx.tokens[1], fx.recovery_phrase,
                                               fx.ed_hexes[2], new_epoch, wrap_cid, pushed,
                                               pending, rotate_error));
        CHECK(new_epoch == 2);
        kindesk::OpenedFileFrame c_want = want;
        c_want.request_id.fill(0x61);
        c_want.timestamp_ms = fx.now;
        REQUIRE(kindesk::encodeFilePlaintext(c_want, plaintext, &error));
        std::vector<std::uint8_t> c_want_wire;
        REQUIRE(fx.controllers[2]->sealFileFrame(gen_c, c_want.request_id, plaintext, c_want_wire,
                                                 error));
        kindesk::wipeBytes(plaintext.data(), plaintext.size());
        const std::uint64_t before = rejected_now();
        deliver_to_b(topic_b, c_want_wire);
        CHECK(rejected_now() > before);
    }
}

// ===================================================================== 9 ====
void test_no_space_rejected_not_wanted() {
    // (a) no_space pauses all fetching for 5 minutes, then resumes.
    {
        PairFixture fx(2);
        REQUIRE(fx.ok);
        Harness harness(fx);
        FakeEngine& source = harness.engine(0);
        FakeEngine& receiver = harness.engine(1);
        const std::string key = synthKey("original", 1200);
        const std::vector<std::uint8_t> bytes = synthBytes(1, 1212);
        source.putHeld(key, bytes);
        receiver.expectKey(key, true, keySha(bytes), true, bytes.size());
        receiver.setNoSpace(true);

        const bool paused = harness.runUntil(
            [&]() { return harness.workers[1]->snapshot().no_space; }, 10000, 50);
        REQUIRE(paused);
        CHECK(!receiver.hasHeld(key));
        const std::size_t captures_after_pause = harness.lan.captureCountFrom(1);
        // Four simulated minutes: B must not flood any new fetch frame.
        harness.runUntil([&]() { return false; }, 240000, 500);
        CHECK(harness.lan.captureCountFrom(1) == captures_after_pause);
        CHECK(harness.workers[1]->snapshot().no_space);
        receiver.setNoSpace(false);
        const bool done = harness.runUntil(
            [&]() { return receiver.heldEquals(key, bytes); }, 90000, 500);
        REQUIRE(done);
        CHECK(!harness.workers[1]->snapshot().no_space);
    }

    // (b) rejected retries then gives up while not_wanted forgets, and one bad
    // file never stops the good one.
    {
        PairFixture fx(2);
        REQUIRE(fx.ok);
        Harness harness(fx);
        FakeEngine& source = harness.engine(0);
        FakeEngine& receiver = harness.engine(1);
        const std::string good_key = synthKey("original", 1300);
        const std::string reject_key = synthKey("original", 1301);
        const std::string forget_key = synthKey("page", 1302);
        const std::vector<std::uint8_t> good_bytes = synthBytes(3u * 512u * 1024u + 5u, 1313);
        const std::vector<std::uint8_t> reject_bytes = synthBytes(32, 1314);
        const std::vector<std::uint8_t> forget_bytes = synthBytes(32, 1315);
        source.putHeld(good_key, good_bytes);
        source.putHeld(reject_key, reject_bytes);
        source.putHeld(forget_key, forget_bytes);
        receiver.expectKey(good_key, true, keySha(good_bytes), true, good_bytes.size());
        receiver.expectKey(reject_key, true, keySha(reject_bytes), true, reject_bytes.size());
        receiver.expectKey(forget_key, false, std::string(), false, 0);
        receiver.setRejectKey(reject_key);
        receiver.setNotWantedKey(forget_key);

        const bool done = harness.runUntil(
            [&]() { return receiver.heldEquals(good_key, good_bytes); }, 30000, 100);
        REQUIRE(done);
        const bool retried = harness.runUntil(
            [&]() { return source.readOffsets(reject_key).size() >= 3; }, 5000, 50);
        CHECK(retried);
        // Let the final rejection settle into its hold; no fourth request.
        harness.runUntil([&]() { return false; }, 500, 50);
        CHECK(!receiver.hasHeld(reject_key));
        CHECK(!receiver.hasHeld(forget_key));
        CHECK(source.readOffsets(forget_key).size() <= 1);
        CHECK(source.readOffsets(reject_key).size() == 3);
        CHECK(harness.workers[1]->snapshot().errors == 0);
    }
}

// ==================================================================== 10 ====
void test_inbox_bounds_and_third_device_ignores_others() {
    // Frame-count bound and max-8-per-step processing.
    {
        PairFixture fx(1);
        REQUIRE(fx.ok);
        Harness harness(fx);
        harness.stepNow();
        std::string topic;
        std::string pub;
        std::uint64_t gen = 0;
        REQUIRE(fx.controllers[0]->fileSyncReady(topic, pub, gen) ==
                kindesk::AutoSyncOutcome::Ran);
        const std::vector<std::uint8_t> junk(32, 0x00);
        for (int i = 0; i < 100; ++i) {
            harness.workers[0]->onFrame(topic, junk);
        }
        CHECK(harness.workers[0]->snapshot().inbox_dropped == 36);
        const std::uint64_t rejected_before = harness.workers[0]->snapshot().frames_rejected;
        harness.workers[0]->stepForTesting(fx.now);
        CHECK(harness.workers[0]->snapshot().frames_rejected == rejected_before + 8);
        harness.workers[0]->stepForTesting(fx.now);
        CHECK(harness.workers[0]->snapshot().frames_rejected == rejected_before + 16);
    }
    // Byte bound (48 MiB) drops the newest frames.
    {
        PairFixture fx(1);
        REQUIRE(fx.ok);
        Harness harness(fx);
        harness.stepNow();
        std::string topic;
        std::string pub;
        std::uint64_t gen = 0;
        REQUIRE(fx.controllers[0]->fileSyncReady(topic, pub, gen) ==
                kindesk::AutoSyncOutcome::Ran);
        const std::vector<std::uint8_t> big(900u * 1024u, 0x00);
        for (int i = 0; i < 64; ++i) {
            harness.workers[0]->onFrame(topic, big);
        }
        const kindesk::FileSyncSnapshot snap = harness.workers[0]->snapshot();
        CHECK(snap.inbox_dropped == 10);
    }
    // Third device ignores a frame addressed to someone else.
    {
        PairFixture fx(3);
        REQUIRE(fx.ok);
        Harness harness(fx, false);
        harness.buildWorker(2);
        harness.stepNow();
        std::string topic_b;
        std::string pub_b;
        std::uint64_t gen_b = 0;
        std::string topic_c;
        std::string pub_c;
        std::uint64_t gen_c = 0;
        std::string topic_a;
        std::string pub_a;
        std::uint64_t gen_a = 0;
        REQUIRE(fx.controllers[1]->fileSyncReady(topic_b, pub_b, gen_b) ==
                kindesk::AutoSyncOutcome::Ran);
        REQUIRE(fx.controllers[2]->fileSyncReady(topic_c, pub_c, gen_c) ==
                kindesk::AutoSyncOutcome::Ran);
        REQUIRE(fx.controllers[0]->fileSyncReady(topic_a, pub_a, gen_a) ==
                kindesk::AutoSyncOutcome::Ran);
        const std::string key = synthKey("page", 1400);
        const std::vector<std::uint8_t> bytes = synthBytes(64, 1414);
        harness.engine(2).putHeld(key, bytes);

        kindesk::OpenedFileFrame get_frame;
        get_frame.type = kindesk::FileFrameType::Get;
        get_frame.request_id.fill(0x71);
        get_frame.timestamp_ms = fx.now;
        get_frame.to_ed25519 = pubFromHex(pub_b);  // addressed to B, not C
        get_frame.get.key = key;
        get_frame.get.sha256 = keySha(bytes);
        get_frame.get.offset = 0;
        get_frame.get.length = static_cast<std::uint32_t>(bytes.size());
        std::vector<std::uint8_t> plaintext;
        std::string error;
        REQUIRE(kindesk::encodeFilePlaintext(get_frame, plaintext, &error));
        std::vector<std::uint8_t> wire;
        REQUIRE(fx.controllers[0]->sealFileFrame(gen_a, get_frame.request_id, plaintext, wire,
                                                 error));
        kindesk::wipeBytes(plaintext.data(), plaintext.size());
        const std::size_t c_captures_before = harness.lan.captureCountFrom(2);
        const std::uint64_t rejected_before = harness.workers[2]->snapshot().frames_rejected;
        harness.workers[2]->onFrame(topic_c, wire);
        harness.workers[2]->stepForTesting(fx.now);
        CHECK(harness.workers[2]->snapshot().frames_rejected > rejected_before);
        CHECK(harness.lan.captureCountFrom(2) == c_captures_before);
        CHECK(harness.engine(2).readOffsets(key).empty());
    }
}

// ==================================================================== 11 ====
void test_no_plaintext_or_key_on_wire() {
    PairFixture fx(2);
    REQUIRE(fx.ok);
    Harness harness(fx);
    FakeEngine& source = harness.engine(0);
    FakeEngine& receiver = harness.engine(1);
    const std::string key = synthKey("original", 1500);
    const std::string canary = "SYNTH_PLAINTEXT_CANARY_B1C_7741";
    std::vector<std::uint8_t> bytes = synthBytes(700u * 1024u, 1515);
    for (std::size_t pos = 0; pos + canary.size() < bytes.size(); pos += 4096) {
        std::memcpy(bytes.data() + pos, canary.data(), canary.size());
    }
    source.putHeld(key, bytes);
    receiver.expectKey(key, true, keySha(bytes), true, bytes.size());
    const bool done = harness.runUntil([&]() { return receiver.heldEquals(key, bytes); },
                                       30000, 100);
    REQUIRE(done);
    const std::vector<FakeLan::Capture> captures = harness.lan.captures();
    REQUIRE(!captures.empty());
    bool leaked_plaintext = false;
    bool leaked_key = false;
    const std::vector<std::uint8_t> canary_bytes = bytesOf(canary);
    for (const FakeLan::Capture& capture : captures) {
        if (containsBytes(capture.wire, canary_bytes)) {
            leaked_plaintext = true;
        }
        if (containsString(capture.wire, key)) {
            leaked_key = true;
        }
    }
    CHECK(!leaked_plaintext);
    CHECK(!leaked_key);
}

// ==================================================================== 12 ====
void test_threaded_start_stop_during_transfer() {
    PairFixture fx(2);
    REQUIRE(fx.ok);
    Harness harness(fx);
    harness.lan.setImmediate(true);
    FakeEngine& source = harness.engine(0);
    FakeEngine& receiver = harness.engine(1);
    source.setReadDelayMs(25);
    const std::string key = synthKey("original", 1600);
    const std::vector<std::uint8_t> bytes =
        synthBytes(16u * 512u * 1024u, 1616);
    source.putHeld(key, bytes);
    receiver.expectKey(key, true, keySha(bytes), true, bytes.size());

    // This test's clock stands still, so a request sent before the source listens
    // would never be repeated. Wait until the source is listening.
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(8);
    harness.workers[0]->start();
    while (harness.workers[0]->snapshot().lan_peers == 0 &&
           std::chrono::steady_clock::now() < deadline) {
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
    }
    harness.startWorkers();
    bool started = false;
    while (std::chrono::steady_clock::now() < deadline) {
        const std::size_t part = receiver.partSize(key);
        if (part > 0 && part < bytes.size()) {
            started = true;
            break;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(5));
    }
    CHECK(started);
    const auto stop_start = std::chrono::steady_clock::now();
    harness.stopWorkers();
    const auto stop_elapsed = std::chrono::steady_clock::now() - stop_start;
    CHECK(stop_elapsed < std::chrono::milliseconds(1500));
    for (const auto& worker : harness.workers) {
        CHECK(!worker->snapshot().running);
    }

    // Restart with the partial engine state and finish.
    source.setReadDelayMs(0);
    harness.startWorkers();
    const bool done = harness.runUntil([&]() { return receiver.heldEquals(key, bytes); },
                                       30000, 100);
    harness.stopWorkers();
    REQUIRE(done);
    CHECK(harness.workers[1]->snapshot().errors == 0);
}

// ==================================================================== 13 ====
struct ServerReply {
    int status = 200;
    std::string body;
    std::string content_type = "application/json";
};

class FakeUdsServer {
public:
    using Handler = std::function<ServerReply(const std::string& method, const std::string& path,
                                              const std::string& headers,
                                              const std::string& body)>;

    bool start(const std::string& socket_path, Handler handler, int max_requests) {
        handler_ = std::move(handler);
        max_requests_ = max_requests;
        if (socket_path.size() >= sizeof(sockaddr_un::sun_path)) {
            return false;
        }
        ::unlink(socket_path.c_str());
        listen_fd_ = ::socket(AF_UNIX, SOCK_STREAM, 0);
        if (listen_fd_ < 0) {
            return false;
        }
        sockaddr_un addr{};
        addr.sun_family = AF_UNIX;
        std::memcpy(addr.sun_path, socket_path.data(), socket_path.size());
        if (::bind(listen_fd_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0 ||
            ::listen(listen_fd_, 4) != 0) {
            ::close(listen_fd_);
            listen_fd_ = -1;
            return false;
        }
        socket_path_ = socket_path;
        thread_ = std::thread([this] { serve(); });
        return true;
    }

    ~FakeUdsServer() { stop(); }

    void stop() {
        stop_requested_.store(true);
        if (thread_.joinable()) {
            thread_.join();
        }
        if (listen_fd_ >= 0) {
            ::close(listen_fd_);
            listen_fd_ = -1;
        }
        if (!socket_path_.empty()) {
            ::unlink(socket_path_.c_str());
        }
    }

    int requestsHandled() const { return requests_.load(); }
    std::string lastMethod() {
        std::lock_guard<std::mutex> lock(obs_mu_);
        return last_method_;
    }
    std::string lastPath() {
        std::lock_guard<std::mutex> lock(obs_mu_);
        return last_path_;
    }
    std::string lastHeaders() {
        std::lock_guard<std::mutex> lock(obs_mu_);
        return last_headers_;
    }
    std::string lastBody() {
        std::lock_guard<std::mutex> lock(obs_mu_);
        return last_body_;
    }

private:
    void serve() {
        while (!stop_requested_.load() && requests_.load() < max_requests_) {
            pollfd pfd{};
            pfd.fd = listen_fd_;
            pfd.events = POLLIN;
            const int rc = ::poll(&pfd, 1, 50);
            if (rc <= 0) {
                continue;
            }
            const int client = ::accept(listen_fd_, nullptr, nullptr);
            if (client < 0) {
                continue;
            }
            std::string raw;
            char buffer[4096];
            std::size_t header_end = std::string::npos;
            std::size_t content_length = 0;
            bool have_length = false;
            while (true) {
                const ssize_t n = ::recv(client, buffer, sizeof(buffer), 0);
                if (n <= 0) {
                    break;
                }
                raw.append(buffer, static_cast<std::size_t>(n));
                if (header_end == std::string::npos) {
                    header_end = raw.find("\r\n\r\n");
                    if (header_end != std::string::npos) {
                        const std::string headers = raw.substr(0, header_end);
                        const std::string lower = lowerAscii(headers);
                        const std::size_t pos = lower.find("content-length:");
                        if (pos != std::string::npos) {
                            const std::size_t line_end = lower.find("\r\n", pos);
                            const std::string value =
                                trimAscii(headers.substr(pos + 15,
                                                         line_end == std::string::npos
                                                             ? std::string::npos
                                                             : line_end - pos - 15));
                            content_length = std::strtoull(value.c_str(), nullptr, 10);
                            have_length = true;
                        }
                    }
                }
                if (header_end != std::string::npos) {
                    const std::size_t body_have = raw.size() - (header_end + 4);
                    if (!have_length || body_have >= content_length) {
                        break;
                    }
                }
            }
            if (header_end == std::string::npos) {
                ::close(client);
                continue;
            }
            const std::string headers = raw.substr(0, header_end);
            const std::string first_line = headers.substr(0, headers.find("\r\n"));
            const std::size_t space1 = first_line.find(' ');
            const std::size_t space2 = first_line.find(' ', space1 + 1);
            const std::string method = first_line.substr(0, space1);
            const std::string path = first_line.substr(
                space1 + 1,
                space2 == std::string::npos ? std::string::npos : space2 - space1 - 1);
            const std::string body = raw.substr(header_end + 4);
            {
                std::lock_guard<std::mutex> lock(obs_mu_);
                last_method_ = method;
                last_path_ = path;
                last_headers_ = headers;
                last_body_ = body;
            }
            const ServerReply reply = handler_(method, path, headers, body);
            std::string response = "HTTP/1.1 " + std::to_string(reply.status) +
                                   " OK\r\nContent-Type: " + reply.content_type +
                                   "\r\nContent-Length: " +
                                   std::to_string(reply.body.size()) +
                                   "\r\nConnection: close\r\n\r\n";
            response += reply.body;
            std::size_t sent = 0;
            while (sent < response.size()) {
                const ssize_t n = ::send(client, response.data() + sent,
                                         response.size() - sent, MSG_NOSIGNAL);
                if (n <= 0) {
                    break;
                }
                sent += static_cast<std::size_t>(n);
            }
            ::close(client);
            requests_.fetch_add(1);
        }
    }

    static std::string lowerAscii(std::string value) {
        for (char& c : value) {
            if (c >= 'A' && c <= 'Z') {
                c = static_cast<char>(c - 'A' + 'a');
            }
        }
        return value;
    }
    static std::string trimAscii(const std::string& value) {
        const std::size_t begin = value.find_first_not_of(" \t");
        if (begin == std::string::npos) {
            return std::string();
        }
        const std::size_t end = value.find_last_not_of(" \t");
        return value.substr(begin, end - begin + 1);
    }

    Handler handler_;
    int max_requests_ = 0;
    int listen_fd_ = -1;
    std::string socket_path_;
    std::thread thread_;
    std::atomic<bool> stop_requested_{false};
    std::atomic<int> requests_{0};
    std::mutex obs_mu_;
    std::string last_method_;
    std::string last_path_;
    std::string last_headers_;
    std::string last_body_;
};

void test_engine_client_binary_404_416_oversize_bad_key() {
    TempDir scratch("/tmp/kd-b1c-uds-XXXXXX");
    REQUIRE(!scratch.path().empty());
    const std::string socket_path = scratch.path() + "/control.sock";
    const std::string key = synthKey("original", 1700);
    const std::string sha = keySha(synthBytes(10, 1717));
    const std::string binary_body("\x00\x01\x00\xff\x80", 5);
    std::string binary_reply;
    binary_reply.push_back('\0');
    binary_reply.push_back('A');
    binary_reply.push_back('\0');
    binary_reply.push_back('B');
    binary_reply.push_back('\0');

    // One server handles list/describe/submit/read in order.
    FakeUdsServer server;
    int step = 0;
    bool saw_octet_stream = false;
    bool saw_binary_submit = false;
    bool saw_describe_body = false;
    bool saw_missing_query = false;
    REQUIRE(server.start(
        socket_path,
        [&](const std::string& method, const std::string& path, const std::string& headers,
            const std::string& body) -> ServerReply {
            ++step;
            if (step == 1) {
                saw_missing_query =
                    method == "GET" && path == "/sync/files/missing?limit=200";
                return ServerReply{200,
                                   "{\"items\":[],\"next\":null,\"missing_total\":0,"
                                   "\"held_back_total\":0}",
                                   "application/json"};
            }
            if (step == 2) {
                saw_describe_body = method == "POST" &&
                                    path == "/sync/files/describe" &&
                                    body.find(key) != std::string::npos;
                return ServerReply{200, "{\"files\":[]}", "application/json"};
            }
            if (step == 3) {
                saw_octet_stream =
                    headers.find("Content-Type: application/octet-stream") != std::string::npos;
                saw_binary_submit = body == binary_body &&
                                    path.find("key=" + key) != std::string::npos &&
                                    path.find("sha256=" + sha) != std::string::npos &&
                                    path.find("total=4096") != std::string::npos &&
                                    path.find("offset=1024") != std::string::npos;
                return ServerReply{200, "{\"state\":\"partial\",\"received\":1029}",
                                   "application/json"};
            }
            return ServerReply{200, binary_reply, "application/octet-stream"};
        },
        4));
    kindesk::UdsControlClient client(socket_path, "synthetic-control-token");
    {
        kindesk::HttpResponse r = client.listMissingFiles("", 200);
        CHECK(r.error.empty());
        CHECK(r.status_code == 200);
    }
    {
        kindesk::HttpResponse r = client.describeFiles({key});
        CHECK(r.error.empty());
        CHECK(r.status_code == 200);
    }
    {
        std::span<const std::uint8_t> body_span(
            reinterpret_cast<const std::uint8_t*>(binary_body.data()), binary_body.size());
        kindesk::HttpResponse r = client.submitFilePiece(key, sha, 4096, 1024, body_span);
        CHECK(r.error.empty());
        CHECK(r.status_code == 200);
        CHECK(r.body.find("partial") != std::string::npos);
    }
    {
        kindesk::HttpResponse r = client.readFilePiece(key, 0, 5);
        CHECK(r.error.empty());
        CHECK(r.status_code == 200);
        CHECK(r.body == binary_reply);
        CHECK(r.body.size() == binary_reply.size());
    }
    server.stop();
    CHECK(saw_missing_query);
    CHECK(saw_describe_body);
    CHECK(saw_octet_stream);
    CHECK(saw_binary_submit);
    CHECK(server.requestsHandled() == 4);

    // 404 vs 416 statuses are preserved without turning into transport errors.
    {
        const std::string socket2 = scratch.path() + "/control2.sock";
        FakeUdsServer status_server;
        int call = 0;
        REQUIRE(status_server.start(
            socket2,
            [&](const std::string&, const std::string&, const std::string&,
                const std::string&) -> ServerReply {
                ++call;
                if (call == 1) {
                    return ServerReply{404, "{\"detail\":\"file not held\"}", "application/json"};
                }
                return ServerReply{416, "{\"detail\":\"offset out of range\"}",
                                   "application/json"};
            },
            2));
        kindesk::UdsControlClient c2(socket2, "synthetic-control-token");
        kindesk::HttpResponse not_found = c2.readFilePiece(key, 0, 4);
        CHECK(not_found.error.empty());
        CHECK(not_found.status_code == 404);
        kindesk::HttpResponse out_of_range = c2.readFilePiece(key, 9999, 4);
        CHECK(out_of_range.error.empty());
        CHECK(out_of_range.status_code == 416);
        status_server.stop();
    }

    // An oversize Piece response is refused by the 1 MiB response cap.
    {
        const std::string socket3 = scratch.path() + "/control3.sock";
        FakeUdsServer oversize_server;
        REQUIRE(oversize_server.start(
            socket3,
            [&](const std::string&, const std::string&, const std::string&,
                const std::string&) -> ServerReply {
                return ServerReply{200,
                                   std::string(kindesk::UdsControlClient::kFilePieceMaxBytes + 1, 'A'),
                                   "application/octet-stream"};
            },
            1));
        kindesk::UdsControlClient c3(socket3, "synthetic-control-token");
        kindesk::HttpResponse r = c3.readFilePiece(key, 0, 4);
        CHECK(!r.error.empty());
        CHECK(r.status_code == 0);
        oversize_server.stop();
    }

    // Bad keys and out-of-range parameters never reach the socket.
    {
        const std::string socket4 = scratch.path() + "/control4.sock";
        FakeUdsServer idle_server;
        REQUIRE(idle_server.start(
            socket4,
            [](const std::string&, const std::string&, const std::string&,
               const std::string&) -> ServerReply { return ServerReply{200, "{}", "application/json"}; },
            1));
        kindesk::UdsControlClient c4(socket4, "synthetic-control-token");
        CHECK(!c4.listMissingFiles("bad-key", 100).error.empty());
        CHECK(!c4.listMissingFiles("", 0).error.empty());
        CHECK(!c4.describeFiles({}).error.empty());
        CHECK(!c4.describeFiles({"original:short"}).error.empty());
        std::vector<std::string> too_many(17, key);
        CHECK(!c4.describeFiles(too_many).error.empty());
        CHECK(!c4.readFilePiece("bad-key", 0, 4).error.empty());
        CHECK(!c4.readFilePiece(key, 0, 0).error.empty());
        CHECK(!c4.readFilePiece(key, 0,
                                static_cast<std::uint32_t>(
                                    kindesk::UdsControlClient::kFilePieceMaxBytes + 1))
                   .error.empty());
        CHECK(!c4.submitFilePiece("bad-key", sha, 1, 0, binary_body).error.empty());
        CHECK(!c4.submitFilePiece(key, "not-a-sha", 1, 0, binary_body).error.empty());
        CHECK(!c4.submitFilePiece(key, sha, 0, 0, binary_body).error.empty());
        // Spec B3: the engine client must keep refusing blob: keys, which
        // belong only to the SDK-free LAN blob exchange.
        const std::string blob_key = "blob:" + std::string(64, 'b');
        const std::string blob_sha(64, 'b');
        CHECK(!c4.describeFiles({blob_key}).error.empty());
        CHECK(!c4.readFilePiece(blob_key, 0, 4).error.empty());
        CHECK(!c4.submitFilePiece(blob_key, blob_sha, 1, 0, binary_body).error.empty());
        CHECK(!c4.listMissingFiles(blob_key, 100).error.empty());
        idle_server.stop();
        CHECK(idle_server.requestsHandled() == 0);
    }
}


// ==================================================================== E2E ===
const char kFileSyncE2EHelper[] = R"PY(
import sys
from datetime import datetime, timezone
from pathlib import Path
from backend.db import get_connection

mode, vault, member_id, doc_id, uid, file_uuid, sha = sys.argv[1:8]
conn = get_connection(Path(vault) / "kindesk.db")
now = datetime.now(timezone.utc).isoformat()
try:
    if mode == "seed":
        member_uid = (
            "00000000-0000-4000-8000-000000000001"
            if member_id.endswith("a")
            else "00000000-0000-4000-8000-000000000002"
        )
        conn.execute(
            "INSERT INTO members(id, sync_uid, name, relationship, birth_year,"
            " blood_group, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (member_id, member_uid, "Synthetic File Member", "self", 1984, "O+",
             now, now),
        )
        conn.execute(
            "INSERT INTO documents(id, sync_uid, member_id, kind, modality, title,"
            " original_filename, mime_type, file_uuid, sha256, status, is_demo,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (doc_id, uid, member_id, "lab_report", "pdf", "Synthetic file transfer",
             "synthetic.pdf", "application/pdf", file_uuid, sha, "ready", 0,
             now, now),
        )
        conn.commit()
        print("seeded")
finally:
    conn.close()
)PY";

std::uint16_t pickFreePort() {
    const int fd = ::socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        return 0;
    }
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = 0;
    if (::bind(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
        ::close(fd);
        return 0;
    }
    socklen_t len = sizeof(addr);
    if (::getsockname(fd, reinterpret_cast<sockaddr*>(&addr), &len) != 0) {
        ::close(fd);
        return 0;
    }
    const std::uint16_t port = ntohs(addr.sin_port);
    ::close(fd);
    return port;
}

bool runE2ECommand(const std::string& program, const std::vector<std::string>& args,
                   const std::string& cwd, std::string* output, std::string* error) {
    int pipe_fds[2];
    if (::pipe(pipe_fds) != 0) {
        *error = "pipe failed";
        return false;
    }
    const pid_t child = ::fork();
    if (child < 0) {
        ::close(pipe_fds[0]);
        ::close(pipe_fds[1]);
        *error = "fork failed";
        return false;
    }
    if (child == 0) {
        ::close(pipe_fds[0]);
        ::dup2(pipe_fds[1], STDOUT_FILENO);
        const int devnull = ::open("/dev/null", O_WRONLY);
        if (devnull >= 0) {
            ::dup2(devnull, STDERR_FILENO);
            ::close(devnull);
        }
        ::close(pipe_fds[1]);
        if (::chdir(cwd.c_str()) != 0) {
            ::_exit(126);
        }
        std::vector<std::string> storage;
        storage.push_back(program);
        for (const std::string& arg : args) {
            storage.push_back(arg);
        }
        std::vector<char*> argv;
        for (std::string& arg : storage) {
            argv.push_back(arg.data());
        }
        argv.push_back(nullptr);
        ::execv(program.c_str(), argv.data());
        ::_exit(127);
    }
    ::close(pipe_fds[1]);
    std::string captured;
    char buffer[4096];
    while (true) {
        const ssize_t n = ::read(pipe_fds[0], buffer, sizeof(buffer));
        if (n > 0) {
            captured.append(buffer, static_cast<std::size_t>(n));
            continue;
        }
        if (n == 0 || errno != EINTR) {
            break;
        }
    }
    ::close(pipe_fds[0]);
    int status = 0;
    while (::waitpid(child, &status, 0) < 0 && errno == EINTR) {
    }
    if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) {
        *error = "helper failed";
        return false;
    }
    *output = captured;
    return true;
}

bool writeFileBytes(const std::string& path, const std::vector<std::uint8_t>& bytes) {
    std::error_code ec;
    const std::filesystem::path parent = std::filesystem::path(path).parent_path();
    std::filesystem::create_directories(parent, ec);
    if (ec) {
        return false;
    }
    ::chmod(parent.c_str(), 0700);
    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    if (!out) {
        return false;
    }
    out.write(reinterpret_cast<const char*>(bytes.data()),
              static_cast<std::streamsize>(bytes.size()));
    out.close();
    return ::chmod(path.c_str(), 0600) == 0;
}

bool readFileBytes(const std::string& path, std::vector<std::uint8_t>* out) {
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        return false;
    }
    out->assign(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
    return true;
}

void test_real_engine_file_transfer_e2e() {
    const std::string python = KINDESK_PYTHON_BIN;
    const std::string repo = KINDESK_REPO_ROOT;
    if (python.empty() || repo.empty()) {
        reportFailure(__FILE__, __LINE__,
                      "KINDESK_PYTHON_BIN / KINDESK_REPO_ROOT are unset");
        return;
    }
    TempDir scratch("/tmp/kd-b1c-e2e-XXXXXX");
    REQUIRE(!scratch.path().empty());
    const std::string vault_a = scratch.path() + "/vault-a";
    const std::string vault_b = scratch.path() + "/vault-b";
    const std::string storage_dir = scratch.path() + "/storage";
    const std::string scripts_dir = scratch.path() + "/scripts";
    ::mkdir(scripts_dir.c_str(), 0700);
    const std::string helper = scripts_dir + "/file_helper.py";
    {
        std::ofstream out(helper, std::ios::binary | std::ios::trunc);
        REQUIRE(static_cast<bool>(out));
        out << kFileSyncE2EHelper;
    }
    ::chmod(helper.c_str(), 0600);

    const std::uint16_t port_a = pickFreePort();
    const std::uint16_t port_b = pickFreePort();
    REQUIRE(port_a != 0 && port_b != 0 && port_a != port_b);

    kindesk::EngineConfig config_a;
    config_a.python_executable = python;
    config_a.working_dir = repo;
    config_a.data_dir = vault_a;
    config_a.uds_path = vault_a + "/run/control.sock";
    config_a.port = port_a;
    config_a.auth_passphrase = kTestPassphrase;
    config_a.startup_timeout_ms = 60000;
    config_a.shutdown_timeout_ms = 20000;
    kindesk::EngineConfig config_b = config_a;
    config_b.data_dir = vault_b;
    config_b.uds_path = vault_b + "/run/control.sock";
    config_b.port = port_b;

    kindesk::EngineSupervisor supervisor_a(config_a);
    kindesk::EngineSupervisor supervisor_b(config_b);
    struct StopGuard {
        kindesk::EngineSupervisor& a;
        kindesk::EngineSupervisor& b;
        ~StopGuard() {
            a.stop();
            b.stop();
        }
    } guard{supervisor_a, supervisor_b};
    std::string error;
    if (!supervisor_a.start(error)) {
        reportFailure(__FILE__, __LINE__, "engine A failed to start: " + error);
        return;
    }
    if (!supervisor_b.start(error)) {
        reportFailure(__FILE__, __LINE__, "engine B failed to start: " + error);
        return;
    }

    const std::string uid = "0192f3a4-5b6c-7d8e-9f01-234567890abc";
    const std::string file_uuid = "0123456789abcdef0123456789abcdef";
    const std::vector<std::uint8_t> bytes = synthBytes(700u * 1024u + 17u, 9182);
    const std::string sha = keySha(bytes);
    const std::string path_a =
        vault_a + "/files/synth-mem-a/" + file_uuid + ".pdf";
    REQUIRE(writeFileBytes(path_a, bytes));

    std::string output;
    REQUIRE(runE2ECommand(python,
                          {helper, "seed", vault_a, "synth-mem-a", "synth-doc-a", uid,
                           file_uuid, sha},
                          repo, &output, &error));
    REQUIRE(runE2ECommand(python,
                          {helper, "seed", vault_b, "synth-mem-b", "synth-doc-b", uid,
                           file_uuid, sha},
                          repo, &output, &error));

    kindesk::LocalDirStorageAdapter storage(storage_dir);
    NullTransport transport_a;
    NullTransport transport_b;
    kindesk::HouseholdControllerConfig ca;
    ca.state_dir = scratch.path() + "/state-a";
    ca.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
    kindesk::HouseholdControllerConfig cb = ca;
    cb.state_dir = scratch.path() + "/state-b";
    kindesk::HouseholdController controller_a(ca, &supervisor_a, &storage, &transport_a);
    kindesk::HouseholdController controller_b(cb, &supervisor_b, &storage, &transport_b);

    std::string token_a;
    std::string recovery_phrase;
    std::string wrap;
    REQUIRE(controller_a.initializeHousehold(kTestPassphrase, token_a, recovery_phrase, wrap,
                                             error));
    std::string token_b;
    REQUIRE(controller_b.prepareJoinerIdentity(kTestPassphrase, token_b, error));
    std::string id_b;
    std::string ed_b;
    std::string x_b;
    REQUIRE(controller_b.getDevicePublicIdentity(token_b, id_b, ed_b, x_b, error));
    REQUIRE(controller_a.addTrustedPeer(token_a, ed_b, x_b, error));
    std::string invite;
    std::string sender_ed;
    REQUIRE(controller_a.createPairingInvite(token_a, x_b, invite, sender_ed, error));
    REQUIRE(controller_b.acceptPairingInvite(token_b, sender_ed, invite, error));

    std::unique_ptr<kindesk::FileSyncWorker> worker_a;
    std::unique_ptr<kindesk::FileSyncWorker> worker_b;
    kindesk::FileSyncWorker* nodes[2] = {nullptr, nullptr};
    auto make_hooks = [&](int idx, kindesk::HouseholdController& controller,
                          const kindesk::EngineSupervisor& supervisor) {
        kindesk::FileSyncHooks hooks;
        hooks.ready = [&controller](std::string& topic, std::string& own_pub,
                                    std::uint64_t& gen) {
            return controller.fileSyncReady(topic, own_pub, gen);
        };
        hooks.seal = [&controller](
                         std::uint64_t gen,
                         const std::array<std::uint8_t,
                                          kindesk::kFileRequestIdBytes>& req,
                         std::span<const std::uint8_t> plaintext,
                         std::vector<std::uint8_t>& wire, std::string& err) {
            return controller.sealFileFrame(gen, req, plaintext, wire, err);
        };
        hooks.open = [&controller](std::uint64_t gen, std::span<const std::uint8_t> wire,
                                   kindesk::OpenedFileFrame& out, std::string& err) {
            return controller.openFileFrame(gen, wire, out, err);
        };
        hooks.list_missing = [&supervisor](const std::string& after, int limit) {
            std::string json;
            std::string err;
            if (!supervisor.listMissingFiles(after, limit, json, err)) {
                throw std::runtime_error(err);
            }
            return json;
        };
        hooks.describe = [&supervisor](const std::vector<std::string>& keys) {
            std::string json;
            std::string err;
            if (!supervisor.describeFiles(keys, json, err)) {
                throw std::runtime_error(err);
            }
            return json;
        };
        hooks.read_piece = [&supervisor](const std::string& key, std::uint64_t offset,
                                         std::uint32_t length)
            -> std::optional<std::vector<std::uint8_t>> {
            std::string data;
            std::string err;
            bool not_found = false;
            if (!supervisor.readFilePiece(key, offset, length, data, err, &not_found)) {
                if (not_found) {
                    return std::nullopt;
                }
                throw std::runtime_error(err);
            }
            return std::vector<std::uint8_t>(data.begin(), data.end());
        };
        hooks.submit_piece = [&supervisor](const std::string& key, const std::string& sha256,
                                           std::uint64_t total, std::uint64_t offset,
                                           std::span<const std::uint8_t> data) {
            std::string response;
            std::string err;
            if (!supervisor.submitFilePiece(key, sha256, total, offset, data, response, err)) {
                throw std::runtime_error(err);
            }
            return response;
        };
        hooks.flood = [&nodes, idx](const std::string& topic,
                                    std::span<const std::uint8_t> wire) {
            kindesk::FileSyncWorker* other = nodes[1 - idx];
            if (other != nullptr) {
                other->onFrame(topic, wire);
            }
        };
        hooks.lan_peers = []() -> std::uint64_t { return 1; };
        hooks.now_ms = []() { return realNowMs(); };
        return hooks;
    };
    worker_a = std::make_unique<kindesk::FileSyncWorker>(
        make_hooks(0, controller_a, supervisor_a));
    worker_b = std::make_unique<kindesk::FileSyncWorker>(
        make_hooks(1, controller_b, supervisor_b));
    nodes[0] = worker_a.get();
    nodes[1] = worker_b.get();

    const std::string path_b =
        vault_b + "/files/synth-mem-b/" + file_uuid + ".pdf";
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(30);
    bool done = false;
    while (std::chrono::steady_clock::now() < deadline) {
        const std::uint64_t now = realNowMs();
        worker_a->stepForTesting(now);
        worker_b->stepForTesting(now);
        std::vector<std::uint8_t> arrived;
        if (readFileBytes(path_b, &arrived) && arrived == bytes) {
            done = true;
            break;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(5));
    }
    if (!done) {
        const kindesk::FileSyncSnapshot snap_b = worker_b->snapshot();
        std::printf("  [e2e] B_missing=%llu B_received=%llu B_err=%llu B_rej=%llu\n",
                    static_cast<unsigned long long>(snap_b.files_missing),
                    static_cast<unsigned long long>(snap_b.files_received),
                    static_cast<unsigned long long>(snap_b.errors),
                    static_cast<unsigned long long>(snap_b.frames_rejected));
    }
    REQUIRE(done);
    std::vector<std::uint8_t> arrived;
    REQUIRE(readFileBytes(path_b, &arrived));
    CHECK(arrived == bytes);
    kindesk::wipeString(token_a);
    kindesk::wipeString(token_b);
    kindesk::wipeString(recovery_phrase);
}

// ============================================================== review ====
void test_reports_before_scans_and_requests_are_bounded() {
    PairFixture fx(2);
    REQUIRE(fx.ok);
    Harness harness(fx);
    FakeEngine& source = harness.engine(0);
    FakeEngine& receiver = harness.engine(1);
    std::vector<std::string> scans;
    for (int i = 0; i < 200; ++i) {
        scans.push_back(synthKey("dicom", 5000 + i));
        const std::vector<std::uint8_t> bytes = synthBytes(64, 5000u + static_cast<unsigned>(i));
        source.putHeld(scans.back(), bytes);
        receiver.expectKey(scans.back(), true, keySha(bytes), true, bytes.size());
    }
    const std::string page = synthKey("page", 5900);
    const std::vector<std::uint8_t> page_bytes = synthBytes(64, 5900);
    source.putHeld(page, page_bytes);
    receiver.expectKey(page, false, std::string(), false, 0);

    REQUIRE(harness.runUntil([&]() { return receiver.hasHeld(page); }, 20000, 100));
    std::size_t scans_done = 0;
    for (const std::string& key : scans) {
        scans_done += receiver.hasHeld(key) ? 1 : 0;
    }
    CHECK(scans_done < 4);  // the report shares the first four requests at most
    CHECK(source.describedKeys() <= 32);

    // A report that shows up mid-study does not wait for the whole study.
    const std::string late = synthKey("page", 5901);
    source.putHeld(late, page_bytes);
    receiver.expectKey(late, false, std::string(), false, 0);
    fx.now += 10000;
    harness.workers[1]->wake();
    REQUIRE(harness.runUntil([&]() { return receiver.hasHeld(late); }, 20000, 100));
    CHECK(!receiver.hasHeld(scans.back()));
    REQUIRE(harness.runUntil(
        [&]() {
            return harness.workers[1]->snapshot().files_received == scans.size() + 2;
        },
        60000, 100));
    CHECK(harness.workers[1]->snapshot().files_missing == 0);
}

void test_failing_engine_backs_off_then_recovers() {
    PairFixture fx(2);
    REQUIRE(fx.ok);
    Harness harness(fx);
    FakeEngine& source = harness.engine(0);
    FakeEngine& receiver = harness.engine(1);
    const std::string key = synthKey("original", 6000);
    const std::vector<std::uint8_t> bytes = synthBytes(600u * 1024u, 6000);
    source.putHeld(key, bytes);
    receiver.expectKey(key, true, keySha(bytes), true, bytes.size());
    receiver.setSubmitFails(true);
    harness.runUntil([&]() { return false; }, 60000, 100);
    CHECK(!receiver.hasHeld(key));
    // Three tries per hold of 10, 20 and 40 s, two pieces each at most.
    CHECK(source.readOffsets(key).size() >= 3);
    CHECK(source.readOffsets(key).size() <= 18);
    receiver.setSubmitFails(false);
    REQUIRE(harness.runUntil([&]() { return receiver.heldEquals(key, bytes); }, 60000, 100));
}

void test_approved_scan_starts_within_seconds() {
    PairFixture fx(2);
    REQUIRE(fx.ok);
    Harness harness(fx);
    FakeEngine& source = harness.engine(0);
    FakeEngine& receiver = harness.engine(1);
    receiver.setHeldBack(1);
    harness.runUntil([&]() { return false; }, 6000, 100);
    CHECK(harness.workers[1]->snapshot().files_held_back == 1);
    // The user chooses Download: the engine now lists the scan. Nothing wakes the worker.
    const std::string key = synthKey("dicom", 6200);
    const std::vector<std::uint8_t> bytes = synthBytes(64, 6200);
    source.putHeld(key, bytes);
    receiver.setHeldBack(0);
    receiver.expectKey(key, true, keySha(bytes), true, bytes.size());
    REQUIRE(harness.runUntil([&]() { return receiver.heldEquals(key, bytes); }, 6500, 100));
}

void test_browser_use_keeps_the_session_open() {
    PairFixture fx(2);
    REQUIRE(fx.ok);
    kindesk::HouseholdController& controller = *fx.controllers[0];
    const std::uint64_t timeout = controller.remainingSessionIdleMsFast();
    REQUIRE(timeout > 20000);
    fx.now += timeout - 5000;
    controller.noteBrowserUse(2000);
    CHECK(controller.remainingSessionIdleMsFast() == timeout - 2000);
    controller.noteBrowserUse(60000);  // older news changes nothing
    CHECK(controller.remainingSessionIdleMsFast() == timeout - 2000);
    fx.now += timeout - 5000;
    CHECK(controller.isUnlocked());
    fx.now += 5000;
    controller.noteBrowserUse(0);  // too late: already expired
    CHECK(!controller.isUnlocked());
}

void test_waiting_count_without_peer_and_clock_set_back() {
    PairFixture fx(2);
    REQUIRE(fx.ok);
    Harness harness(fx);
    FakeEngine& source = harness.engine(0);
    FakeEngine& receiver = harness.engine(1);
    const std::string key = synthKey("page", 6100);
    const std::vector<std::uint8_t> bytes = synthBytes(64, 6100);
    source.putHeld(key, bytes);
    receiver.expectKey(key, false, std::string(), false, 0);
    harness.lan.setOnline(0, false);
    harness.runUntil([&]() { return false; }, 5000, 100);
    CHECK(harness.workers[1]->snapshot().files_missing == 1);
    CHECK(harness.workers[1]->snapshot().lan_peers == 0);
    CHECK(harness.lan.captureCountFrom(1) == 0);

    fx.now -= 20000;  // the clock is corrected; nothing may stall on old deadlines
    harness.lan.clearPending();
    harness.lan.setOnline(0, true);
    REQUIRE(harness.runUntil([&]() { return receiver.heldEquals(key, bytes); }, 8000, 100));
    CHECK(harness.workers[1]->snapshot().files_missing == 0);
}

}  // namespace

int main(int argc, char** argv) {
    struct TestCase {
        const char* name;
        void (*fn)();
    };
    const TestCase kTests[] = {
        {"test_codec_round_trip_and_rejections", &test_codec_round_trip_and_rejections},
        {"test_file_sizes_and_three_hundred_files", &test_file_sizes_and_three_hundred_files},
        {"test_loss_duplication_and_reordering", &test_loss_duplication_and_reordering},
        {"test_resume_from_partial_after_worker_recreated",
         &test_resume_from_partial_after_worker_recreated},
        {"test_two_sources_with_different_sha_no_thrash",
         &test_two_sources_with_different_sha_no_thrash},
        {"test_source_vanishes_mid_file", &test_source_vanishes_mid_file},
        {"test_lock_mid_transfer_and_idle_expiry", &test_lock_mid_transfer_and_idle_expiry},
        {"test_hostile_frames_ignored_and_counted",
         &test_hostile_frames_ignored_and_counted},
        {"test_no_space_rejected_not_wanted", &test_no_space_rejected_not_wanted},
        {"test_inbox_bounds_and_third_device_ignores_others",
         &test_inbox_bounds_and_third_device_ignores_others},
        {"test_no_plaintext_or_key_on_wire", &test_no_plaintext_or_key_on_wire},
        {"test_threaded_start_stop_during_transfer",
         &test_threaded_start_stop_during_transfer},
        {"test_engine_client_binary_404_416_oversize_bad_key",
         &test_engine_client_binary_404_416_oversize_bad_key},
        {"test_reports_before_scans_and_requests_are_bounded",
         &test_reports_before_scans_and_requests_are_bounded},
        {"test_failing_engine_backs_off_then_recovers",
         &test_failing_engine_backs_off_then_recovers},
        {"test_browser_use_keeps_the_session_open", &test_browser_use_keeps_the_session_open},
        {"test_approved_scan_starts_within_seconds", &test_approved_scan_starts_within_seconds},
        {"test_waiting_count_without_peer_and_clock_set_back",
         &test_waiting_count_without_peer_and_clock_set_back},
        {"test_real_engine_file_transfer_e2e", &test_real_engine_file_transfer_e2e},
    };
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
