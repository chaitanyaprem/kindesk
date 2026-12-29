// Real C++ tests for the Phase-3a device identity, pairing, signed sealed-event
// frames and the RBSR engine.
//
// No test framework: the same CHECK/REQUIRE macros as test_supervisor.cpp and
// test_backup_restore.cpp keep the standalone build dependency-free. Every test
// uses 100% synthetic data in a throwaway mkdtemp directory; no PHI, no real
// vault, and no secret is ever printed.
#include <algorithm>
#include <array>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <string>
#include <unordered_set>
#include <vector>

#include <sys/stat.h>
#include <unistd.h>

#include "crypto.hpp"
#include "device_identity.hpp"
#include "json_min.hpp"
#include "secret_wipe.hpp"
#include "sync_store.hpp"

namespace {

using kindesk::DeviceIdentity;
using kindesk::EnvelopeKind;
using kindesk::EpochKey;
using kindesk::EpochKeyring;
using kindesk::SealedEventStore;
using kindesk::SecretKey32;
using kindesk::SignedSealedEvent;
using kindesk::SubKey;
using kindesk::TrustedPeerSet;

// ---------------------------------------------------------------- framework --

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

// ------------------------------------------------------------------ helpers --

std::vector<std::uint8_t> bytesOf(const std::string& text) {
    return std::vector<std::uint8_t>(text.begin(), text.end());
}

std::vector<std::uint8_t> syntheticBytes(std::size_t size, std::uint32_t seed) {
    std::vector<std::uint8_t> out(size);
    std::uint32_t state = seed * 2654435761u + 1u;
    for (std::size_t i = 0; i < size; ++i) {
        state = state * 1664525u + 1013904223u;
        out[i] = static_cast<std::uint8_t>((state >> 24) & 0xff);
    }
    return out;
}

/// A synthetic opaque topic id: 64 lowercase hex characters, derived from a
/// fixed synthetic string so it is stable across the two tests.
std::string syntheticTopicIdHex() {
    return kindesk::sha256Hex(bytesOf("synthetic-phase3a-topic"));
}

std::string padIndex(std::size_t index, int width) {
    std::string digits = std::to_string(index);
    while (static_cast<int>(digits.size()) < width) {
        digits.insert(digits.begin(), '0');
    }
    return digits;
}

bool isLowerHexOfLength(const std::string& value, std::size_t length) {
    if (value.size() != length) {
        return false;
    }
    return std::all_of(value.begin(), value.end(), [](char c) {
        return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
    });
}

/// A sealed `SyncEvent` envelope under the epoch's sync subkey. The plaintext
/// is synthetic filler; the test never opens it, and neither does the store.
bool makeSealedEvent(const EpochKey& epoch_key, std::vector<std::uint8_t>& sealed_out) {
    SubKey kek;
    std::string error;
    if (!kindesk::deriveSyncSubKey(epoch_key, kek, &error)) {
        return false;
    }
    const std::vector<std::uint8_t> plaintext = syntheticBytes(96, 7);
    return kindesk::sealEnvelope(kek, EnvelopeKind::SyncEvent, plaintext, 128,
                                 "kindesk:v1:sync-event", sealed_out, &error);
}

bool makeEpochKey(std::uint32_t epoch, EpochKey& out) {
    std::string error;
    return kindesk::generateEpochKey(epoch, out, &error);
}

/// Seals an epoch invite from `sender` to `recipient` and returns the wire bytes.
bool makeInvite(const DeviceIdentity& sender,
                const std::array<std::uint8_t, 32>& recipient_x25519_pub,
                const EpochKey& epoch_key, const std::string& topic,
                std::vector<std::uint8_t>& invite_out) {
    std::string error;
    return kindesk::sealEpochInvite(sender, recipient_x25519_pub, epoch_key, topic, invite_out,
                                    &error);
}

std::size_t countFrameFiles(const std::string& dir) {
    std::size_t count = 0;
    std::error_code ec;
    for (const auto& entry : std::filesystem::directory_iterator(dir, ec)) {
        const std::string name = entry.path().filename().string();
        if (name.size() > 5 && name.compare(name.size() - 5, 5, ".kds1") == 0) {
            ++count;
        }
    }
    return count;
}

// -------------------------------------------------- test 1: identity/pairing --

void test_device_identity_pairing_and_epoch_rotation() {
    const std::string topic = syntheticTopicIdHex();
    REQUIRE(isLowerHexOfLength(topic, 64));

    std::string error;
    DeviceIdentity device_a;
    DeviceIdentity device_b;
    DeviceIdentity device_c;
    REQUIRE(DeviceIdentity::generate(device_a, &error));
    REQUIRE(DeviceIdentity::generate(device_b, &error));
    REQUIRE(DeviceIdentity::generate(device_c, &error));

    // Device ids are opaque and distinct.
    CHECK(isLowerHexOfLength(device_a.deviceIdHex(), 16));
    CHECK(device_a.deviceIdHex() != device_b.deviceIdHex());
    CHECK(device_a.deviceIdHex() != device_c.deviceIdHex());

    // --- Ed25519 sign / verify / tamper ---
    const std::vector<std::uint8_t> message = bytesOf("synthetic-phase3a-signed-payload");
    std::array<std::uint8_t, 64> signature{};
    REQUIRE(device_a.signEd25519(message, signature, &error));
    CHECK(DeviceIdentity::verifyEd25519(device_a.ed25519PublicKey(), message, signature));

    std::vector<std::uint8_t> tampered_message = message;
    tampered_message[0] ^= 0x01;
    CHECK(!DeviceIdentity::verifyEd25519(device_a.ed25519PublicKey(), tampered_message, signature));

    std::array<std::uint8_t, 64> tampered_signature = signature;
    tampered_signature[0] ^= 0x01;
    CHECK(!DeviceIdentity::verifyEd25519(device_a.ed25519PublicKey(), message, tampered_signature));

    CHECK(!DeviceIdentity::verifyEd25519(device_b.ed25519PublicKey(), message, signature));

    // --- X25519 pairing: A seals EpochKey(1) for B only ---
    EpochKey epoch1;
    REQUIRE(makeEpochKey(1, epoch1));
    std::vector<std::uint8_t> invite1;
    REQUIRE(makeInvite(device_a, device_b.x25519PublicKey(), epoch1, topic, invite1));

    EpochKey recovered;
    std::string recovered_topic;
    REQUIRE(kindesk::unsealEpochInvite(device_b, device_a.ed25519PublicKey(), invite1, recovered,
                                       recovered_topic, &error));
    CHECK(recovered.epoch == 1);
    CHECK(recovered_topic == topic);
    CHECK(recovered.secret.view().size() == SecretKey32::kSize);
    CHECK(std::equal(recovered.secret.view().begin(), recovered.secret.view().end(),
                     epoch1.secret.view().begin()));

    // A stranger holding a different X25519 key fails closed.
    {
        EpochKey stranger_key;
        std::string stranger_topic;
        std::string stranger_error;
        CHECK(!kindesk::unsealEpochInvite(device_c, device_a.ed25519PublicKey(), invite1,
                                          stranger_key, stranger_topic, &stranger_error));
        CHECK(!stranger_error.empty());
    }
    // So does pinning the wrong sender Ed25519 key.
    {
        EpochKey wrong_sender_key;
        std::string wrong_topic;
        std::string wrong_error;
        CHECK(!kindesk::unsealEpochInvite(device_b, device_c.ed25519PublicKey(), invite1,
                                          wrong_sender_key, wrong_topic, &wrong_error));
    }
    // So does a single flipped byte anywhere in the frame.
    {
        std::vector<std::uint8_t> tampered = invite1;
        tampered[tampered.size() / 2] ^= 0x01;
        EpochKey tampered_key;
        std::string tampered_topic;
        std::string tampered_error;
        CHECK(!kindesk::unsealEpochInvite(device_b, device_a.ed25519PublicKey(), tampered,
                                          tampered_key, tampered_topic, &tampered_error));
    }

    // --- KDS1 signed sealed event ---
    TrustedPeerSet trusted;
    REQUIRE(trusted.add(device_a.publicPeer(), &error));
    REQUIRE(trusted.add(device_b.publicPeer(), &error));
    REQUIRE(trusted.add(device_c.publicPeer(), &error));
    CHECK(trusted.size() == 3);

    std::vector<std::uint8_t> sealed1;
    REQUIRE(makeSealedEvent(epoch1, sealed1));

    std::vector<std::uint8_t> wire1;
    REQUIRE(kindesk::encodeSignedEvent(device_a, topic, "evt-0001", "hlc-0001", sealed1, wire1,
                                       &error));

    SignedSealedEvent decoded;
    REQUIRE(kindesk::decodeAndVerifySignedEvent(topic, trusted, wire1, decoded, &error));
    CHECK(decoded.event_id == "evt-0001");
    CHECK(decoded.hlc == "hlc-0001");
    CHECK(decoded.epoch == 1);
    CHECK(decoded.signer_ed25519_pub == device_a.ed25519PublicKey());
    CHECK(decoded.sealed_envelope == sealed1);

    // The frame round-trips byte-for-byte through the store's re-serialiser.
    {
        std::vector<std::uint8_t> rebuilt;
        REQUIRE(kindesk::buildSignedEventWire(decoded, rebuilt, &error));
        CHECK(rebuilt == wire1);
    }

    // Replayed onto another opaque topic: the signature covers the topic id.
    {
        const std::string other_topic = kindesk::sha256Hex(bytesOf("synthetic-other-topic"));
        SignedSealedEvent wrong_topic_event;
        std::string wrong_topic_error;
        CHECK(!kindesk::decodeAndVerifySignedEvent(other_topic, trusted, wire1, wrong_topic_event,
                                                   &wrong_topic_error));
    }

    // A tampered frame fails verification.
    {
        std::vector<std::uint8_t> tampered = wire1;
        tampered[10] ^= 0x01;
        SignedSealedEvent tampered_event;
        std::string tampered_error;
        CHECK(!kindesk::decodeAndVerifySignedEvent(topic, trusted, tampered, tampered_event,
                                                   &tampered_error));
    }

    // --- device removal rotates to a fresh random EpochKey(2) ---
    CHECK(trusted.remove(device_b.ed25519PublicKey()));
    CHECK(!trusted.contains(device_b.ed25519PublicKey()));
    CHECK(trusted.size() == 2);

    // A frame signed by the removed device no longer verifies.
    {
        std::vector<std::uint8_t> wire_b;
        REQUIRE(kindesk::encodeSignedEvent(device_b, topic, "evt-0002", "hlc-0002", sealed1,
                                           wire_b, &error));
        SignedSealedEvent revoked_event;
        std::string revoked_error;
        CHECK(!kindesk::decodeAndVerifySignedEvent(topic, trusted, wire_b, revoked_event,
                                                   &revoked_error));
    }

    EpochKey epoch2;
    REQUIRE(makeEpochKey(2, epoch2));
    CHECK(epoch2.epoch == 2);
    // The rotation is a genuinely fresh secret, not a re-derivation.
    CHECK(!std::equal(epoch2.secret.view().begin(), epoch2.secret.view().end(),
                      epoch1.secret.view().begin()));

    std::vector<std::uint8_t> invite2;
    REQUIRE(makeInvite(device_a, device_c.x25519PublicKey(), epoch2, topic, invite2));

    // The removed device cannot open the epoch-2 invite...
    {
        EpochKey removed_key;
        std::string removed_topic;
        std::string removed_error;
        CHECK(!kindesk::unsealEpochInvite(device_b, device_a.ed25519PublicKey(), invite2,
                                          removed_key, removed_topic, &removed_error));
    }
    // ...while the still-trusted device can.
    {
        EpochKey kept_key;
        std::string kept_topic;
        REQUIRE(kindesk::unsealEpochInvite(device_c, device_a.ed25519PublicKey(), invite2,
                                           kept_key, kept_topic, &error));
        CHECK(kept_key.epoch == 2);
        CHECK(kept_topic == topic);
        CHECK(std::equal(kept_key.secret.view().begin(), kept_key.secret.view().end(),
                         epoch2.secret.view().begin()));
    }

    // An epoch-2 frame signed by the removed device is rejected outright, and a
    // correct epoch-2 frame is only accepted from a device still in the set.
    std::vector<std::uint8_t> sealed2;
    REQUIRE(makeSealedEvent(epoch2, sealed2));
    {
        std::vector<std::uint8_t> wire2_b;
        REQUIRE(kindesk::encodeSignedEvent(device_b, topic, "evt-0003", "hlc-0003", sealed2,
                                           wire2_b, &error));
        SignedSealedEvent rejected;
        std::string rejected_error;
        CHECK(!kindesk::decodeAndVerifySignedEvent(topic, trusted, wire2_b, rejected,
                                                   &rejected_error));
    }
    {
        std::vector<std::uint8_t> wire2_a;
        REQUIRE(kindesk::encodeSignedEvent(device_a, topic, "evt-0003", "hlc-0003", sealed2,
                                           wire2_a, &error));
        SignedSealedEvent accepted;
        REQUIRE(kindesk::decodeAndVerifySignedEvent(topic, trusted, wire2_a, accepted, &error));
        CHECK(accepted.epoch == 2);
    }
}

// --------------------------------------------------- test 2: RBSR and budget --

void test_rbsr_reconciliation_and_rln_budget() {
    const std::string topic = syntheticTopicIdHex();

    std::string error;
    DeviceIdentity signer;
    REQUIRE(DeviceIdentity::generate(signer, &error));

    EpochKey epoch1;
    REQUIRE(makeEpochKey(1, epoch1));

    TempDir dir_a("/tmp/kd-rbsr-a-XXXXXX");
    TempDir dir_b("/tmp/kd-rbsr-b-XXXXXX");
    REQUIRE(!dir_a.path().empty());
    REQUIRE(!dir_b.path().empty());

    SealedEventStore store_a;
    SealedEventStore store_b;
    REQUIRE(store_a.open(dir_a.path(), &error));
    REQUIRE(store_b.open(dir_b.path(), &error));

    const auto make_event = [&](std::size_t index, SignedSealedEvent& out) {
        const std::string event_id = "evt-" + padIndex(index, 3);
        const std::string hlc = "hlc-" + padIndex(index, 3);
        std::vector<std::uint8_t> sealed;
        if (!makeSealedEvent(epoch1, sealed)) {
            return false;
        }
        std::vector<std::uint8_t> wire;
        if (!kindesk::encodeSignedEvent(signer, topic, event_id, hlc, sealed, wire, &error)) {
            return false;
        }
        return kindesk::parseSignedEventWire(wire, out, &error);
    };

    // 100 identical synthetic sealed events, persisted on both sides.
    for (std::size_t i = 0; i < 100; ++i) {
        SignedSealedEvent ev;
        REQUIRE(make_event(i, ev));
        REQUIRE(store_a.put(ev, &error));
        REQUIRE(store_b.put(ev, &error));
    }
    CHECK(store_a.size() == 100);
    CHECK(store_b.size() == 100);
    CHECK(countFrameFiles(dir_a.path()) == 100);

    // Identical stores: one root fingerprint comparison, no key exchange.
    {
        const SealedEventStore::RbsrDiff diff = SealedEventStore::reconcileStores(store_a, store_b);
        CHECK(diff.missing_on_a.empty());
        CHECK(diff.missing_on_b.empty());
        CHECK(diff.round_trips == 1);
        CHECK(diff.messages_exchanged == 2);
    }

    // Put is idempotent by event id.
    {
        SignedSealedEvent duplicate;
        REQUIRE(make_event(0, duplicate));
        REQUIRE(store_a.put(duplicate, &error));
        CHECK(store_a.size() == 100);
        CHECK(store_a.hasEventId("evt-000"));
        CHECK(store_a.findByEventId("evt-000") != nullptr);
        CHECK(store_a.findByEventId("evt-999") == nullptr);
    }

    // 3 unique to A, 2 unique to B.
    for (std::size_t i = 100; i < 103; ++i) {
        SignedSealedEvent ev;
        REQUIRE(make_event(i, ev));
        REQUIRE(store_a.put(ev, &error));
    }
    for (std::size_t i = 103; i < 105; ++i) {
        SignedSealedEvent ev;
        REQUIRE(make_event(i, ev));
        REQUIRE(store_b.put(ev, &error));
    }
    CHECK(store_a.size() == 103);
    CHECK(store_b.size() == 102);

    {
        const SealedEventStore::RbsrDiff diff = SealedEventStore::reconcileStores(store_a, store_b);
        CHECK(diff.missing_on_a.size() == 2);  // B's uniques, absent on A
        CHECK(diff.missing_on_b.size() == 3);  // A's uniques, absent on B
        CHECK(std::find(diff.missing_on_a.begin(), diff.missing_on_a.end(), "evt-103") !=
              diff.missing_on_a.end());
        CHECK(std::find(diff.missing_on_a.begin(), diff.missing_on_a.end(), "evt-104") !=
              diff.missing_on_a.end());
        CHECK(std::find(diff.missing_on_b.begin(), diff.missing_on_b.end(), "evt-100") !=
              diff.missing_on_b.end());
        CHECK(std::find(diff.missing_on_b.begin(), diff.missing_on_b.end(), "evt-101") !=
              diff.missing_on_b.end());
        CHECK(std::find(diff.missing_on_b.begin(), diff.missing_on_b.end(), "evt-102") !=
              diff.missing_on_b.end());
        // The whole point of RBSR: a 105-event catch-up must not cost one
        // message per event, because RLN gives each node one shared budget.
        CHECK(diff.messages_exchanged < 100);
        CHECK(diff.round_trips < 40);
    }

    // Range helpers behave as half-open windows.
    {
        const kindesk::RbsrKey lower{"hlc-010", "evt-010"};
        const kindesk::RbsrKey upper{"hlc-020", "evt-020"};
        const kindesk::RbsrRangeSummary summary = store_a.summarizeRange(&lower, &upper);
        CHECK(summary.count == 10);
        CHECK(summary.has_lower);
        CHECK(summary.has_upper);
        CHECK(store_a.keysInRange(&lower, &upper).size() == 10);
        CHECK(store_a.keysInRange(nullptr, nullptr).size() == 103);

        kindesk::RbsrKey midpoint{};
        CHECK(store_a.splitRange(nullptr, nullptr, midpoint));
        CHECK(store_a.summarizeRange(nullptr, &midpoint).count < 103);
        const kindesk::RbsrKey tiny_lower{"hlc-000", "evt-000"};
        const kindesk::RbsrKey tiny_upper{"hlc-005", "evt-005"};
        CHECK(!store_a.splitRange(&tiny_lower, &tiny_upper, midpoint));
    }

    // Cursor state persists across a restart, and every file is re-validated.
    REQUIRE(store_a.setLastPulledSeq(4242, &error));
    CHECK(store_a.lastPulledSeq() == 4242);
    REQUIRE(store_a.setMinAllowedEpoch(1, &error));
    CHECK(store_a.minAllowedEpoch() == 1);

    {
        SealedEventStore reloaded;
        REQUIRE(reloaded.open(dir_a.path(), &error));
        CHECK(reloaded.size() == 103);
        CHECK(reloaded.lastPulledSeq() == 4242);
        CHECK(reloaded.minAllowedEpoch() == 1);
        CHECK(reloaded.hasEventId("evt-102"));
        CHECK(reloaded.findByEventId("evt-102") != nullptr);
    }

    // A negative cursor is refused before anything is written.
    {
        std::string cursor_error;
        CHECK(!store_a.setLastPulledSeq(-1, &cursor_error));
        CHECK(store_a.lastPulledSeq() == 4242);
    }

    // Invariant 10: hard-delete compaction drops the sealed file too, without
    // the core ever decrypting anything.
    {
        std::unordered_set<std::string> live;
        for (std::size_t i = 0; i < 10; ++i) {
            live.insert("evt-" + padIndex(i, 3));
        }
        const std::size_t removed = store_a.compactRetainingEventIds(live, &error);
        CHECK(removed == 93);
        CHECK(store_a.size() == 10);
        CHECK(countFrameFiles(dir_a.path()) == 10);
        CHECK(!store_a.hasEventId("evt-100"));
        CHECK(store_a.hasEventId("evt-005"));

        SealedEventStore reloaded;
        REQUIRE(reloaded.open(dir_a.path(), &error));
        CHECK(reloaded.size() == 10);
    }

    // The epoch floor is enforced on the way in.
    {
        REQUIRE(store_a.setMinAllowedEpoch(2, &error));
        SignedSealedEvent old_epoch_event;
        REQUIRE(make_event(500, old_epoch_event));
        std::string floor_error;
        CHECK(!store_a.put(old_epoch_event, &floor_error));
        CHECK(!floor_error.empty());
    }
}

// --------------------------------------------- test 3: strict JSON members --

/// m1: a duplicate member name must be refused outright.
///
/// RFC 8259 leaves duplicates undefined, and the two implementations this
/// module talks to disagree: Python's `json` keeps the *last* member while a
/// first-match reader keeps the first. Refusing duplicates means the C++ core
/// and the Python engine can never read the same document differently.
void test_json_duplicate_key_rejected() {
    // `JsonParser` borrows its input, so every document is a named string.
    const auto parses = [](const std::string& text, std::string& error) {
        kindesk::JsonValue root;
        kindesk::JsonParser parser(text);
        return parser.parse(root, error);
    };

    {
        std::string error;
        CHECK(parses("{\"a\":1,\"b\":2}", error));
        CHECK(error.empty());
    }
    {
        std::string error;
        CHECK(!parses("{\"a\":1,\"a\":2}", error));
        CHECK(error.find("duplicate object key") != std::string::npos);
    }
    {
        // Nested objects are checked too, not just the top level.
        std::string error;
        CHECK(!parses("{\"outer\":{\"a\":1,\"a\":2}}", error));
        CHECK(error.find("duplicate object key") != std::string::npos);
    }
    {
        std::string error;
        CHECK(!parses("{\"a\":[{\"b\":1,\"b\":2}]}", error));
    }
    {
        // The same name in *different* objects is still perfectly legal.
        std::string error;
        CHECK(parses("{\"a\":{\"a\":1},\"b\":[{\"a\":2},{\"a\":3}]}", error));
        CHECK(error.empty());
    }
    {
        // An escaped spelling of the same name is still the same name.
        std::string error;
        CHECK(!parses("{\"a\":1,\"\\u0061\":2}", error));
    }
    {
        // A duplicate in a *later* sibling must not be hidden by the earlier
        // members having parsed cleanly.
        std::string error;
        CHECK(!parses("{\"x\":{\"y\":1},\"z\":2,\"z\":3}", error));
    }
}

// ------------------------------- test 4: frozen allowlist on revocation (N-B1) --

void test_frozen_allowlist_rejects_forged_frames_from_revoked_peer() {
    const std::string topic = syntheticTopicIdHex();

    std::string error;
    DeviceIdentity device_a;
    DeviceIdentity device_b;
    DeviceIdentity device_c;
    REQUIRE(DeviceIdentity::generate(device_a, &error));
    REQUIRE(DeviceIdentity::generate(device_b, &error));
    REQUIRE(DeviceIdentity::generate(device_c, &error));

    EpochKey epoch1;
    REQUIRE(makeEpochKey(1, epoch1));
    EpochKey epoch2;
    REQUIRE(makeEpochKey(2, epoch2));

    std::vector<std::uint8_t> sealed1;
    REQUIRE(makeSealedEvent(epoch1, sealed1));
    std::vector<std::uint8_t> sealed2;
    REQUIRE(makeSealedEvent(epoch2, sealed2));

    TrustedPeerSet trusted;
    REQUIRE(trusted.add(device_a.publicPeer(), &error));
    REQUIRE(trusted.add(device_b.publicPeer(), &error));

    // B's genuine pre-removal epoch-1 frame.
    std::vector<std::uint8_t> genuine_wire;
    REQUIRE(kindesk::encodeSignedEvent(device_b, topic, "evt-b-0001", "hlc-b-0001", sealed1,
                                       genuine_wire, &error));
    SignedSealedEvent genuine;
    REQUIRE(kindesk::decodeAndVerifySignedEvent(topic, trusted, genuine_wire, genuine, &error));
    const std::array<std::uint8_t, 32> genuine_digest =
        kindesk::computeSignedFrameDigest(genuine);

    // The digest is a pure function of the frame's content: re-parsing the same
    // wire bytes yields the same value.
    {
        SignedSealedEvent reparsed;
        REQUIRE(kindesk::parseSignedEventWire(genuine_wire, reparsed, &error));
        CHECK(kindesk::computeSignedFrameDigest(reparsed) == genuine_digest);
    }

    // Revoke B at epoch 2, freezing exactly the frame it authored before.
    REQUIRE(trusted.revokePeer(device_b.ed25519PublicKey(), 2, {genuine_digest}));
    CHECK(!trusted.isCurrentlyActive(device_b.ed25519PublicKey()));
    CHECK(trusted.isTrustedForEpoch(device_b.ed25519PublicKey(), 1));
    CHECK(trusted.isTrustedForFrame(device_b.ed25519PublicKey(), 1, genuine_digest));

    // The genuine history still verifies.
    {
        SignedSealedEvent accepted;
        REQUIRE(kindesk::decodeAndVerifySignedEvent(topic, trusted, genuine_wire, accepted,
                                                    &error));
        CHECK(accepted.event_id == "evt-b-0001");
    }

    // A BRAND-NEW epoch-1 frame sealed and signed after removal is refused: the
    // epoch alone is no longer enough.
    {
        std::vector<std::uint8_t> forged_wire;
        REQUIRE(kindesk::encodeSignedEvent(device_b, topic, "evt-b-forged", "hlc-b-9999",
                                           sealed1, forged_wire, &error));
        SignedSealedEvent forged;
        std::string forged_error;
        CHECK(!kindesk::decodeAndVerifySignedEvent(topic, trusted, forged_wire, forged,
                                                   &forged_error));
        CHECK(!forged_error.empty());
    }

    // So is a mutation of an existing epoch-1 frame: same event id, new HLC.
    {
        std::vector<std::uint8_t> mutated_wire;
        REQUIRE(kindesk::encodeSignedEvent(device_b, topic, "evt-b-0001", "hlc-b-0002", sealed1,
                                           mutated_wire, &error));
        SignedSealedEvent mutated;
        std::string mutated_error;
        CHECK(!kindesk::decodeAndVerifySignedEvent(topic, trusted, mutated_wire, mutated,
                                                   &mutated_error));
    }

    // And an epoch-2 frame from the removed device, as before.
    {
        std::vector<std::uint8_t> epoch2_wire;
        REQUIRE(kindesk::encodeSignedEvent(device_b, topic, "evt-b-epoch2", "hlc-b-0003",
                                           sealed2, epoch2_wire, &error));
        SignedSealedEvent rejected;
        std::string rejected_error;
        CHECK(!kindesk::decodeAndVerifySignedEvent(topic, trusted, epoch2_wire, rejected,
                                                   &rejected_error));
    }

    // An active peer is unaffected by the digest gate.
    {
        std::vector<std::uint8_t> wire_a;
        REQUIRE(kindesk::encodeSignedEvent(device_a, topic, "evt-a-0001", "hlc-a-0001", sealed1,
                                           wire_a, &error));
        SignedSealedEvent accepted;
        REQUIRE(kindesk::decodeAndVerifySignedEvent(topic, trusted, wire_a, accepted, &error));
    }

    // Revocation is monotonic: a second, later revocation keeps the earliest
    // epoch and never drops the digests already recorded.
    REQUIRE(trusted.revokePeer(device_b.ed25519PublicKey(), 3, {}));
    CHECK(trusted.isTrustedForEpoch(device_b.ed25519PublicKey(), 1));
    CHECK(!trusted.isTrustedForEpoch(device_b.ed25519PublicKey(), 2));
    CHECK(trusted.isTrustedForFrame(device_b.ed25519PublicKey(), 1, genuine_digest));

    // --- KDP2 carries the revocation and its frozen digests ------------------
    EpochKeyring keyring;
    {
        EpochKey one;
        one.epoch = epoch1.epoch;
        one.secret = epoch1.secret.clone();
        REQUIRE(keyring.addEpochKey(std::move(one)));
        EpochKey two;
        two.epoch = epoch2.epoch;
        two.secret = epoch2.secret.clone();
        REQUIRE(keyring.addEpochKey(std::move(two)));
    }

    std::vector<std::uint8_t> invite;
    REQUIRE(kindesk::sealKeyringInvite(device_a, device_c.x25519PublicKey(), keyring, topic,
                                       trusted, invite, &error));

    // A joiner that already knows B as an *active* peer still learns the
    // removal — the merge must not skip peers it already holds.
    TrustedPeerSet joiner_roster;
    REQUIRE(joiner_roster.add(device_a.publicPeer(), &error));
    REQUIRE(joiner_roster.add(device_b.publicPeer(), &error));
    CHECK(joiner_roster.isCurrentlyActive(device_b.ed25519PublicKey()));

    EpochKeyring joiner_keyring;
    std::string joiner_topic;
    REQUIRE(kindesk::unsealKeyringInvite(device_c, device_a.ed25519PublicKey(), invite,
                                         joiner_keyring, joiner_topic, joiner_roster, &error));
    CHECK(joiner_topic == topic);
    CHECK(joiner_keyring.find(1) != nullptr);
    CHECK(joiner_keyring.find(2) != nullptr);
    CHECK(!joiner_roster.isCurrentlyActive(device_b.ed25519PublicKey()));
    CHECK(joiner_roster.isTrustedForFrame(device_b.ed25519PublicKey(), 1, genuine_digest));

    // ...and it refuses the forged frame for exactly the same reason.
    {
        std::vector<std::uint8_t> forged_wire;
        REQUIRE(kindesk::encodeSignedEvent(device_b, topic, "evt-b-forged", "hlc-b-9999",
                                           sealed1, forged_wire, &error));
        SignedSealedEvent forged;
        std::string forged_error;
        CHECK(!kindesk::decodeAndVerifySignedEvent(topic, joiner_roster, forged_wire, forged,
                                                   &forged_error));
    }

    // An invite that contradicts an epoch key already held fails closed and
    // leaves the keyring untouched.
    {
        EpochKey other_epoch1;
        REQUIRE(makeEpochKey(1, other_epoch1));
        EpochKeyring merged;
        {
            EpochKey one;
            one.epoch = other_epoch1.epoch;
            one.secret = other_epoch1.secret.clone();
            REQUIRE(merged.addEpochKey(std::move(one)));
        }
        TrustedPeerSet roster;
        std::string merged_topic;
        std::string conflict_error;
        CHECK(!kindesk::unsealKeyringInvite(device_c, device_a.ed25519PublicKey(), invite,
                                            merged, merged_topic, roster, &conflict_error));
        CHECK(!conflict_error.empty());
        CHECK(merged.find(2) == nullptr);
        CHECK(roster.size() == 0);
    }
}

// ------ test 5: a revoked sender cannot re-admit itself through KDP2 (P1b) --

void test_revoked_sender_keyring_invite_is_refused() {
    const std::string topic = syntheticTopicIdHex();

    std::string error;
    DeviceIdentity device_a;
    DeviceIdentity device_b;
    DeviceIdentity device_c;
    DeviceIdentity sybil;
    REQUIRE(DeviceIdentity::generate(device_a, &error));
    REQUIRE(DeviceIdentity::generate(device_b, &error));
    REQUIRE(DeviceIdentity::generate(device_c, &error));
    REQUIRE(DeviceIdentity::generate(sybil, &error));

    EpochKey epoch1;
    REQUIRE(makeEpochKey(1, epoch1));
    std::vector<std::uint8_t> sealed1;
    REQUIRE(makeSealedEvent(epoch1, sealed1));

    // B's genuine pre-removal epoch-1 frame, as C learned it from A.
    std::vector<std::uint8_t> genuine_wire;
    REQUIRE(kindesk::encodeSignedEvent(device_b, topic, "evt-b-0001", "hlc-b-0001", sealed1,
                                       genuine_wire, &error));
    SignedSealedEvent genuine;
    REQUIRE(kindesk::parseSignedEventWire(genuine_wire, genuine, &error));
    const std::array<std::uint8_t, 32> genuine_digest =
        kindesk::computeSignedFrameDigest(genuine);

    // C already learned from A that B is revoked at epoch 2, with exactly the
    // genuine digest frozen.
    TrustedPeerSet roster_c;
    REQUIRE(roster_c.add(device_a.publicPeer(), &error));
    REQUIRE(roster_c.add(device_b.publicPeer(), &error));
    REQUIRE(roster_c.revokePeer(device_b.ed25519PublicKey(), 2, {genuine_digest}));
    CHECK(!roster_c.isCurrentlyActive(device_b.ed25519PublicKey()));

    EpochKeyring keyring_c;
    {
        EpochKey one;
        one.epoch = epoch1.epoch;
        one.secret = epoch1.secret.clone();
        REQUIRE(keyring_c.addEpochKey(std::move(one)));
    }

    // B forges a brand-new epoch-1 frame after removal...
    std::vector<std::uint8_t> forged_wire;
    REQUIRE(kindesk::encodeSignedEvent(device_b, topic, "evt-b-forged", "hlc-b-9999", sealed1,
                                       forged_wire, &error));
    SignedSealedEvent forged;
    REQUIRE(kindesk::parseSignedEventWire(forged_wire, forged, &error));
    const std::array<std::uint8_t, 32> forged_digest =
        kindesk::computeSignedFrameDigest(forged);

    // ...and seals a KDP2 to C that freezes the forged digest in B's own entry
    // and smuggles in a brand-new active sybil peer.
    TrustedPeerSet hostile_roster;
    REQUIRE(hostile_roster.add(device_b.publicPeer(), &error));
    REQUIRE(hostile_roster.revokePeer(device_b.ed25519PublicKey(), 2, {forged_digest}));
    REQUIRE(hostile_roster.add(sybil.publicPeer(), &error));

    EpochKeyring hostile_keyring;
    {
        EpochKey one;
        one.epoch = epoch1.epoch;
        one.secret = epoch1.secret.clone();
        REQUIRE(hostile_keyring.addEpochKey(std::move(one)));
    }

    std::vector<std::uint8_t> invite;
    REQUIRE(kindesk::sealKeyringInvite(device_b, device_c.x25519PublicKey(), hostile_keyring,
                                       topic, hostile_roster, invite, &error));

    const std::size_t roster_size_before = roster_c.size();
    const std::size_t keyring_size_before = keyring_c.size();
    std::string invited_topic;
    std::string refuse_error;
    CHECK(!kindesk::unsealKeyringInvite(device_c, device_b.ed25519PublicKey(), invite, keyring_c,
                                        invited_topic, roster_c, &refuse_error));
    CHECK(!refuse_error.empty());

    // Nothing was adopted: no sybil, no widened frozen allowlist, no key.
    CHECK(roster_c.size() == roster_size_before);
    CHECK(keyring_c.size() == keyring_size_before);
    CHECK(invited_topic.empty());
    CHECK(!roster_c.contains(sybil.ed25519PublicKey()));
    CHECK(!roster_c.isCurrentlyActive(sybil.ed25519PublicKey()));
    CHECK(!roster_c.isCurrentlyActive(device_b.ed25519PublicKey()));

    // C still rejects B's forged frame, and still accepts the genuine history.
    {
        SignedSealedEvent rejected;
        std::string forged_error;
        CHECK(!kindesk::decodeAndVerifySignedEvent(topic, roster_c, forged_wire, rejected,
                                                   &forged_error));
        CHECK(!forged_error.empty());
    }
    {
        SignedSealedEvent accepted;
        REQUIRE(kindesk::decodeAndVerifySignedEvent(topic, roster_c, genuine_wire, accepted,
                                                    &error));
        CHECK(accepted.event_id == "evt-b-0001");
    }
    CHECK(!roster_c.isTrustedForFrame(device_b.ed25519PublicKey(), 1, forged_digest));
}

struct TestCase {
    const char* name;
    void (*fn)();
};

const TestCase kTests[] = {
    {"test_device_identity_pairing_and_epoch_rotation",
     &test_device_identity_pairing_and_epoch_rotation},
    {"test_rbsr_reconciliation_and_rln_budget", &test_rbsr_reconciliation_and_rln_budget},
    {"test_json_duplicate_key_rejected", &test_json_duplicate_key_rejected},
    {"test_frozen_allowlist_rejects_forged_frames_from_revoked_peer",
     &test_frozen_allowlist_rejects_forged_frames_from_revoked_peer},
    {"test_revoked_sender_keyring_invite_is_refused",
     &test_revoked_sender_keyring_invite_is_refused},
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
        const int failures_before = g_failures;
        std::printf("[ RUN  ] %s\n", test.name);
        std::fflush(stdout);
        test.fn();
        std::printf("[ %s ] %s\n", g_failures == failures_before ? " OK " : "FAIL", test.name);
        std::fflush(stdout);
    }

    if (g_failures != 0) {
        std::printf("%d of %d check(s) failed\n", g_failures, g_checks);
        return 1;
    }
    std::printf("all %d check(s) passed in %d test(s)\n", g_checks, ran);
    return 0;
}
