// Spec A1 tests: the SDK-free pieces of the loam_core preferred transport.
//
// These cover the pure helpers in `logos_adapters.{hpp,cpp}` (base64 payload
// decoding, the loam frame-id hash, the probe backoff schedule and the active
// bearer choice) plus the existing `LogosDeliveryTransportBridge` driven by
// loam-style send/join/available callbacks.
//
// No test framework: the same CHECK/REQUIRE macros as the other kindesk_core
// test binaries keep the standalone build dependency-free. Every frame is 100%
// synthetic and lives only in this process; no PHI and no secret is printed.
#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <memory>
#include <mutex>
#include <span>
#include <string>
#include <vector>

#include "crypto.hpp"
#include "logos_adapters.hpp"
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

std::vector<std::uint8_t> bytesOf(const std::string& value) {
    return std::vector<std::uint8_t>(value.begin(), value.end());
}

std::span<const std::uint8_t> spanOf(const std::string& value) {
    return std::span<const std::uint8_t>(
        reinterpret_cast<const std::uint8_t*>(value.data()), value.size());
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

const std::string kTopic = kindesk::sha256Hex(spanOf("synthetic-loam-topic"));

// ---------------------------------------------- 1. decodeLoamPayload ------

void test_decode_loam_payload() {
    const std::vector<std::uint8_t> kds = bytesOf("KDS1-synthetic-frame-body-0001");
    const std::vector<std::uint8_t> kdr = bytesOf("KDR1-synthetic-frame-body-0002");
    const std::vector<std::uint8_t> kdk = bytesOf("KDK1-synthetic-frame-body-0003");
    const std::vector<std::uint8_t> kdb = bytesOf("KDB1-synthetic-frame-body-0004");
    const std::vector<std::uint8_t> kdq = bytesOf("KDQ1-synthetic-frame-body-0005");
    std::vector<std::uint8_t> out;
    std::string error;

    for (const std::vector<std::uint8_t>& frame : {kds, kdr, kdk, kdb, kdq}) {
        const std::string encoded = kindesk::base64Encode(frame);
        out.clear();
        error.clear();
        REQUIRE(kindesk::decodeLoamPayload(encoded, out, error));
        CHECK(out == frame);
        CHECK(error.empty());
    }

    // A peer that double-base64s its payload is peeled exactly once.
    const std::string single = kindesk::base64Encode(kds);
    const std::string double_b64 = kindesk::base64Encode(spanOf(single));
    out.clear();
    error.clear();
    REQUIRE(kindesk::decodeLoamPayload(double_b64, out, error));
    CHECK(out == kds);

    // URL-safe alphabet and missing padding are both accepted.
    std::string url_safe = single;
    for (char& c : url_safe) {
        if (c == '+') {
            c = '-';
        } else if (c == '/') {
            c = '_';
        }
    }
    std::string unpadded = url_safe;
    while (!unpadded.empty() && unpadded.back() == '=') {
        unpadded.pop_back();
    }
    out.clear();
    error.clear();
    REQUIRE(kindesk::decodeLoamPayload(unpadded, out, error));
    CHECK(out == kds);

    // Two decode layers that never reach a wire magic are refused.
    const std::string plain = "synthetic-not-a-frame";
    const std::string plain_b64 = kindesk::base64Encode(spanOf(plain));
    const std::string twice = kindesk::base64Encode(spanOf(plain_b64));
    out.clear();
    error.clear();
    CHECK(!kindesk::decodeLoamPayload(twice, out, error));
    CHECK(out.empty());
    CHECK(!error.empty());

    // Three layers are refused: at most two are ever peeled.
    const std::string thrice = kindesk::base64Encode(spanOf(twice));
    out.clear();
    error.clear();
    CHECK(!kindesk::decodeLoamPayload(thrice, out, error));
    CHECK(out.empty());

    // A stray character anywhere, including a newline, fails closed.
    std::string injected = single;
    injected.insert(injected.size() / 2, "\n");
    CHECK(!kindesk::decodeLoamPayload(injected, out, error));
    CHECK(!kindesk::decodeLoamPayload("!!!!", out, error));

    // Over the base64 budget is refused before any decoding allocates.
    const std::string oversize(kindesk::kMaxLoamPayloadB64 + 1, 'A');
    out.clear();
    error.clear();
    CHECK(!kindesk::decodeLoamPayload(oversize, out, error));
    CHECK(out.empty());

    // Empty input is refused.
    CHECK(!kindesk::decodeLoamPayload("", out, error));
    CHECK(out.empty());
}

// -------------------------------------------------- 2. loamFrameHash ------

void test_loam_frame_hash() {
    const std::string vector = "f9130398dfb098bec2195c54c2c5051c";
    CHECK(kindesk::loamFrameHash("topic", bytesOf("bytes")) == vector);
    CHECK(kindesk::loamFrameHash("topic", bytesOf("bytes")).size() == 32);
    CHECK(kindesk::loamFrameHash("topic1", bytesOf("bytes")) != vector);
    CHECK(kindesk::loamFrameHash("topic", bytesOf("bytes1")) != vector);
    CHECK(kindesk::loamFrameHash("topic2", bytesOf("bytes2")) !=
          kindesk::loamFrameHash("topic3", bytesOf("bytes3")));
}

// ----------------------------------------------------- 3. ProbeBackoff ----

void test_probe_backoff_schedule() {
    kindesk::ProbeBackoff backoff;
    CHECK(backoff.due(0));

    backoff.failure(0);  // next slot +5s, then double to 10s
    CHECK(!backoff.due(4999));
    CHECK(backoff.due(5000));

    backoff.failure(5000);  // +10s, then 20s
    CHECK(!backoff.due(14999));
    CHECK(backoff.due(15000));

    backoff.failure(15000);  // +20s, then 40s
    CHECK(!backoff.due(34999));
    CHECK(backoff.due(35000));

    backoff.failure(35000);  // +40s, then 60s (cap)
    CHECK(!backoff.due(74999));
    CHECK(backoff.due(75000));

    backoff.failure(75000);  // +60s, stays at the cap
    CHECK(!backoff.due(134999));
    CHECK(backoff.due(135000));

    backoff.failure(135000);  // +60s again
    CHECK(!backoff.due(194999));
    CHECK(backoff.due(195000));

    // A success resets the schedule to the short interval.
    backoff.success(195000);
    CHECK(!backoff.due(199999));
    CHECK(backoff.due(200000));

    // A custom cap bounds the doubling schedule. The loam_core probe uses a
    // 15 s cap so a module that came back is noticed quickly.
    kindesk::ProbeBackoff capped(15000);
    CHECK(capped.due(0));
    capped.failure(0);      // +5s, interval -> 10s
    capped.failure(5000);   // +10s, interval -> 15s (cap)
    CHECK(!capped.due(14999));
    CHECK(capped.due(15000));
    capped.failure(15000);  // +15s, stays at the cap
    CHECK(!capped.due(29999));
    CHECK(capped.due(30000));
}

// ------------------------------------------------ 4. chooseActiveBearer ---

void test_choose_active_bearer() {
    using kindesk::ActiveBearer;
    using kindesk::chooseActiveBearer;
    using kindesk::DeliveryTransportMode;

    // SpoolOnly always spools.
    CHECK(chooseActiveBearer(true, true, true, DeliveryTransportMode::SpoolOnly) ==
          ActiveBearer::Spool);
    CHECK(chooseActiveBearer(false, false, false, DeliveryTransportMode::SpoolOnly) ==
          ActiveBearer::Spool);

    // DeliveryOnly never spools.
    CHECK(chooseActiveBearer(true, true, false, DeliveryTransportMode::DeliveryOnly) ==
          ActiveBearer::Loam);
    CHECK(chooseActiveBearer(true, false, true, DeliveryTransportMode::DeliveryOnly) ==
          ActiveBearer::Delivery);
    CHECK(chooseActiveBearer(false, false, false, DeliveryTransportMode::DeliveryOnly) ==
          ActiveBearer::Delivery);

    // Auto: loam wins when connected; otherwise spool while it is coming up.
    CHECK(chooseActiveBearer(true, true, true, DeliveryTransportMode::Auto) ==
          ActiveBearer::Loam);
    CHECK(chooseActiveBearer(true, true, false, DeliveryTransportMode::Auto) ==
          ActiveBearer::Loam);
    CHECK(chooseActiveBearer(true, false, true, DeliveryTransportMode::Auto) ==
          ActiveBearer::Spool);
    CHECK(chooseActiveBearer(true, false, false, DeliveryTransportMode::Auto) ==
          ActiveBearer::Spool);

    // Auto without loam falls back to Delivery, then the spool.
    CHECK(chooseActiveBearer(false, false, true, DeliveryTransportMode::Auto) ==
          ActiveBearer::Delivery);
    CHECK(chooseActiveBearer(false, false, false, DeliveryTransportMode::Auto) ==
          ActiveBearer::Spool);
}

// ---------------------------- 5. bridge over loam-style transport callbacks

void test_bridge_driven_by_loam_style_transport() {
    TempDir scratch("/tmp/kd-a1-loam-XXXXXX");
    REQUIRE(!scratch.path().empty());

    const std::string content_topic = kindesk::formatDeliveryContentTopic(kTopic);
    REQUIRE(!content_topic.empty());

    struct Fake {
        std::mutex mu;
        bool available = true;
        std::vector<std::string> joined;
        std::vector<std::string> sent_b64;
    } fake;

    auto send_fn = [&fake](const std::string&, std::span<const std::uint8_t> payload,
                           std::string&) {
        std::lock_guard<std::mutex> lock(fake.mu);
        fake.sent_b64.push_back(kindesk::base64Encode(payload));
        return true;
    };
    auto join_fn = [&fake](const std::string& ct, std::string&) {
        std::lock_guard<std::mutex> lock(fake.mu);
        fake.joined.push_back(ct);
        return true;
    };
    auto available_fn = [&fake]() {
        std::lock_guard<std::mutex> lock(fake.mu);
        return fake.available;
    };

    const std::string spool_dir = scratch.path() + "/spool";
    kindesk::LogosDeliveryTransportBridge bridge(
        send_fn, join_fn, available_fn,
        std::make_unique<kindesk::SharedDirMessagingTransport>(spool_dir, "loam-bridge-peer"),
        kindesk::DeliveryTransportMode::Auto);

    std::vector<std::vector<std::uint8_t>> delivered;
    bridge.subscribe(kTopic, [&delivered](std::span<const std::uint8_t> wire) {
        delivered.emplace_back(wire.begin(), wire.end());
    });
    {
        std::lock_guard<std::mutex> lock(fake.mu);
        REQUIRE(!fake.joined.empty());
        CHECK(fake.joined.back() == content_topic);
    }

    // When the fake bearer is available, publish goes through it and the bytes
    // are handed over as base64 text.
    const std::vector<std::uint8_t> frame = bytesOf("KDS1-synthetic-loam-frame");
    std::string error;
    CHECK(bridge.publish(kTopic, frame, error));
    {
        std::lock_guard<std::mutex> lock(fake.mu);
        REQUIRE(fake.sent_b64.size() == 1);
        std::vector<std::uint8_t> decoded;
        std::string decode_error;
        CHECK(kindesk::decodeLoamPayload(fake.sent_b64.back(), decoded, decode_error));
        CHECK(decoded == frame);
    }

    // When it goes away, the same publish falls back to the shared-dir spool.
    {
        std::lock_guard<std::mutex> lock(fake.mu);
        fake.available = false;
    }
    kindesk::SharedDirMessagingTransport other_spool(spool_dir, "loam-other-peer");
    std::vector<std::vector<std::uint8_t>> spool_delivered;
    other_spool.subscribe(kTopic, [&spool_delivered](std::span<const std::uint8_t> bytes) {
        spool_delivered.emplace_back(bytes.begin(), bytes.end());
    });
    const std::vector<std::uint8_t> spooled_frame = bytesOf("KDS1-synthetic-loam-spooled");
    CHECK(bridge.publish(kTopic, spooled_frame, error));
    CHECK(other_spool.pollIncoming() == 1);
    REQUIRE(spool_delivered.size() == 1);
    CHECK(spool_delivered.front() == spooled_frame);

    // A loam-style receive uses the loam frame hash as the dedup key, so the
    // same frame delivered twice folds once.
    const std::string hash = kindesk::loamFrameHash(content_topic, frame);
    bridge.onIncomingDeliveryMessage(hash, content_topic, frame);
    bridge.onIncomingDeliveryMessage(hash, content_topic, frame);
    CHECK(bridge.status().dedup_dropped == 1);
    CHECK(bridge.status().rx_frames == 1);
    std::string drain_error;
    CHECK(bridge.drainIncoming(&drain_error) == 1);
    REQUIRE(delivered.size() == 1);
    CHECK(delivered.front() == frame);
}

struct TestCase {
    const char* name;
    void (*fn)();
};

const TestCase kTests[] = {
    {"test_decode_loam_payload", &test_decode_loam_payload},
    {"test_loam_frame_hash", &test_loam_frame_hash},
    {"test_probe_backoff_schedule", &test_probe_backoff_schedule},
    {"test_choose_active_bearer", &test_choose_active_bearer},
    {"test_bridge_driven_by_loam_style_transport",
     &test_bridge_driven_by_loam_style_transport},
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
    for (const std::string& name : selected) {
        const bool known =
            std::any_of(std::begin(kTests), std::end(kTests),
                        [&name](const TestCase& test) { return name == test.name; });
        if (!known) {
            std::printf("unknown test: %s\n", name.c_str());
            return 2;
        }
    }

    int ran = 0;
    for (const TestCase& test : kTests) {
        if (!selected.empty() &&
            std::find(selected.begin(), selected.end(), test.name) == selected.end()) {
            continue;
        }
        ++ran;
        g_current_test = test.name;
        const int before = g_failures;
        test.fn();
        std::printf("%s %s\n", g_failures == before ? "ok  " : "FAIL", test.name);
    }

    if (ran == 0) {
        std::printf("no test selected\n");
        return 2;
    }
    if (g_failures != 0) {
        std::printf("%d check(s) failed\n", g_failures);
        return 1;
    }
    std::printf("all %d check(s) passed in %d test(s)\n", g_checks, ran);
    return 0;
}
