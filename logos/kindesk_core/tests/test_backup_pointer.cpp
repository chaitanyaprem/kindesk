// Spec A3 tests: the `KDB1` backup-pointer frame, the controller's adoption and
// persistence of the latest backup, the catch-up re-publish path and the
// transient Storage-download classifier.
//
// No test framework: the same CHECK/REQUIRE macros as the other kindesk_core
// test binaries keep the standalone build dependency-free. Every value here is
// 100% synthetic (throwaway mkdtemp directories, opaque hex CIDs); no PHI and
// no secret is ever printed.
#include <algorithm>
#include <array>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <memory>
#include <span>
#include <string>
#include <vector>

#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>

#include "backup_manager.hpp"
#include "crypto.hpp"
#include "device_identity.hpp"
#include "household_controller.hpp"
#include "logos_adapters.hpp"
#include "secret_wipe.hpp"
#include "storage_adapter.hpp"
#include "sync_engine.hpp"

namespace {

using kindesk::BackupPointerFrame;
using kindesk::DeviceIdentity;
using kindesk::EpochKey;
using kindesk::EpochKeyring;
using kindesk::HouseholdController;
using kindesk::HouseholdControllerConfig;
using kindesk::LocalDirStorageAdapter;
using kindesk::SyncEngine;
using kindesk::TrustedPeerSet;

const char kPassphrase[] = "synthetic-a3-backup-pointer-passphrase";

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

std::span<const std::uint8_t> spanOf(const std::string& value) {
    return std::span<const std::uint8_t>(
        reinterpret_cast<const std::uint8_t*>(value.data()), value.size());
}

std::string cidOf(char fill) {
    return std::string(kindesk::kCidPrefix) + std::string(64, fill);
}

std::uint64_t wallClockMs() {
    return static_cast<std::uint64_t>(
        std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::system_clock::now().time_since_epoch())
            .count());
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

void writePrivateFile(const std::string& path, std::span<const std::uint8_t> bytes) {
    const int fd = ::open(path.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0600);
    if (fd < 0) {
        return;
    }
    std::size_t written = 0;
    while (written < bytes.size()) {
        const ssize_t n = ::write(fd, bytes.data() + written, bytes.size() - written);
        if (n <= 0) {
            break;
        }
        written += static_cast<std::size_t>(n);
    }
    ::close(fd);
}

bool readWholeFile(const std::string& path, std::string& out) {
    std::ifstream stream(path, std::ios::binary);
    if (!stream) {
        return false;
    }
    out.assign(std::istreambuf_iterator<char>(stream), std::istreambuf_iterator<char>());
    return true;
}

std::string jsonStringField(const std::string& document, const std::string& key) {
    const std::string needle = "\"" + key + "\":\"";
    const std::size_t start = document.find(needle);
    if (start == std::string::npos) {
        return {};
    }
    const std::size_t value_start = start + needle.size();
    const std::size_t end = document.find('"', value_start);
    if (end == std::string::npos) {
        return {};
    }
    return document.substr(value_start, end - value_start);
}

bool jsonBoolField(const std::string& document, const std::string& key, bool* out) {
    const std::string needle = "\"" + key + "\":";
    const std::size_t start = document.find(needle);
    if (start == std::string::npos) {
        return false;
    }
    const std::string rest = document.substr(start + needle.size());
    if (rest.rfind("true", 0) == 0) {
        *out = true;
        return true;
    }
    if (rest.rfind("false", 0) == 0) {
        *out = false;
        return true;
    }
    return false;
}

// ---------------------------------------------------------------- 1. codec --

void test_kdb1_round_trip_and_rejects() {
    std::string error;
    DeviceIdentity sender;
    REQUIRE(DeviceIdentity::generate(sender, &error));
    EpochKey epoch_key;
    REQUIRE(kindesk::generateEpochKey(1, epoch_key, &error));
    EpochKey other_epoch;
    REQUIRE(kindesk::generateEpochKey(2, other_epoch, &error));

    TrustedPeerSet trusted;
    REQUIRE(trusted.add(sender.publicPeer(), &error));

    const std::string topic = kindesk::sha256Hex(spanOf("synthetic-a3-topic"));
    const std::string other_topic = kindesk::sha256Hex(spanOf("synthetic-a3-other-topic"));
    REQUIRE(topic.size() == 64);
    const std::string manifest = cidOf('a');
    const std::string wrap = cidOf('b');
    const std::uint64_t timestamp = 1'700'000'000'123ULL;

    std::vector<std::uint8_t> wire;
    REQUIRE(kindesk::encodeBackupPointerFrame(sender, epoch_key, topic, timestamp, manifest, wrap,
                                              wire, &error));
    CHECK(wire.size() >= 4 && std::memcmp(wire.data(), "KDB1", 4) == 0);
    CHECK(wire.size() <= kindesk::kMaxBackupPointerFrameBytes);
    // The plaintext CIDs never appear on the wire.
    CHECK(std::search(wire.begin(), wire.end(), manifest.begin(), manifest.end()) == wire.end());
    CHECK(std::search(wire.begin(), wire.end(), wrap.begin(), wrap.end()) == wire.end());

    BackupPointerFrame parsed;
    REQUIRE(kindesk::parseBackupPointerFrameWire(wire, parsed, &error));
    CHECK(parsed.epoch == 1);
    CHECK(parsed.sender_ed25519_pub == sender.ed25519PublicKey());
    CHECK(parsed.timestamp_ms == timestamp);
    CHECK(parsed.sealed_payload.size() >= 16);
    CHECK(parsed.manifest_cid.empty());

    BackupPointerFrame verified;
    REQUIRE(kindesk::decodeAndVerifyBackupPointerFrame(topic, trusted, wire, verified, &error));
    CHECK(verified.manifest_cid.empty());
    REQUIRE(kindesk::openBackupPointerFramePayload(epoch_key, topic, verified, &error));
    CHECK(verified.manifest_cid == manifest);
    CHECK(verified.recovery_wrap_cid == wrap);

    // A truncated frame is refused.
    {
        std::vector<std::uint8_t> short_wire(wire.begin(), wire.end() - 1);
        BackupPointerFrame out;
        CHECK(!kindesk::parseBackupPointerFrameWire(short_wire, out, &error));
    }
    // An oversize frame is refused before any field is trusted.
    {
        std::vector<std::uint8_t> huge(kindesk::kMaxBackupPointerFrameBytes + 1, 'A');
        std::memcpy(huge.data(), "KDB1", 4);
        BackupPointerFrame out;
        CHECK(!kindesk::parseBackupPointerFrameWire(huge, out, &error));
    }
    // A CID with a non-printable byte never gets encoded.
    {
        std::vector<std::uint8_t> bad_wire;
        std::string bad_cid = cidOf('c');
        bad_cid[10] = '\x01';
        CHECK(!kindesk::encodeBackupPointerFrame(sender, epoch_key, topic, timestamp, bad_cid,
                                                 wrap, bad_wire, &error));
        CHECK(!kindesk::encodeBackupPointerFrame(sender, epoch_key, topic, timestamp, "", wrap,
                                                 bad_wire, &error));
    }
    // A tampered signature, untrusted sender and wrong topic all fail closed.
    {
        std::vector<std::uint8_t> tampered = wire;
        tampered.back() ^= 0x5a;
        BackupPointerFrame out;
        CHECK(!kindesk::decodeAndVerifyBackupPointerFrame(topic, trusted, tampered, out, &error));
    }
    {
        TrustedPeerSet empty;
        BackupPointerFrame out;
        CHECK(!kindesk::decodeAndVerifyBackupPointerFrame(topic, empty, wire, out, &error));
    }
    {
        BackupPointerFrame out;
        CHECK(!kindesk::decodeAndVerifyBackupPointerFrame(other_topic, trusted, wire, out, &error));
    }
    // A frame opened with the wrong epoch key is refused.
    {
        BackupPointerFrame out;
        REQUIRE(kindesk::decodeAndVerifyBackupPointerFrame(topic, trusted, wire, out, &error));
        CHECK(!kindesk::openBackupPointerFramePayload(other_epoch, topic, out, &error));
    }
    // The nonce is inside the signed prefix, so tampering it fails the signature.
    {
        std::vector<std::uint8_t> tampered = wire;
        tampered[49] ^= 0x01;
        BackupPointerFrame out;
        CHECK(!kindesk::decodeAndVerifyBackupPointerFrame(topic, trusted, tampered, out, &error));
    }
    // A revoked sender at (or after) the frame epoch is refused.
    {
        TrustedPeerSet revoked;
        REQUIRE(revoked.add(sender.publicPeer(), &error));
        REQUIRE(revoked.revokePeer(sender.ed25519PublicKey(), 1));
        BackupPointerFrame out;
        CHECK(!kindesk::decodeAndVerifyBackupPointerFrame(topic, revoked, wire, out, &error));
    }
    // A sender revoked at a LATER epoch than the frame claims is refused too: a
    // revoked device keeps its old epoch keys and must not be able to steer
    // restores with a pre-revocation pointer.
    {
        TrustedPeerSet revoked_later;
        REQUIRE(revoked_later.add(sender.publicPeer(), &error));
        REQUIRE(revoked_later.revokePeer(sender.ed25519PublicKey(), 2));
        BackupPointerFrame out;
        CHECK(!kindesk::decodeAndVerifyBackupPointerFrame(topic, revoked_later, wire, out, &error));
    }

    kindesk::wipeString(error);
}

// -------------------------------------------------- 2. transient classifier --

void test_transient_download_classifier() {
    CHECK(kindesk::isTransientDownloadError("expected a result object, got null"));
    CHECK(kindesk::isTransientDownloadError("storage download timed out"));
    CHECK(kindesk::isTransientDownloadError("blob not found"));
    CHECK(kindesk::isTransientDownloadError("no providers available"));
    CHECK(kindesk::isTransientDownloadError("TIMEOUT"));
    CHECK(kindesk::isTransientDownloadError("failed to fetch chunk"));
    CHECK(!kindesk::isTransientDownloadError("restored object does not match the manifest digest"));
    CHECK(!kindesk::isTransientDownloadError("recovery phrase is not valid"));
    CHECK(!kindesk::isTransientDownloadError("sealed object belongs to a different epoch"));
    CHECK(!kindesk::isTransientDownloadError("failed to open the local state"));
    CHECK(!kindesk::isTransientDownloadError(""));
}

// ------------------------------------ 3. controller learn + persist + status --

void test_kdb1_controller_learns_and_persists() {
    TempDir scratch("/tmp/kd-a3-pointer-learn-XXXXXX");
    REQUIRE(!scratch.path().empty());

    kindesk::InMemoryMessagingBus bus;
    auto transport_a = bus.attachPeer("peer-a");
    auto transport_b = bus.attachPeer("peer-b");
    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    const auto make_config = [&](const std::string& name) {
        HouseholdControllerConfig config;
        config.state_dir = scratch.path() + "/state-" + name;
        config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
        config.session_idle_timeout_ms = 3'600'000;
        return config;
    };
    HouseholdController controller_a(make_config("a"), nullptr, &storage, transport_a.get());
    HouseholdController controller_b(make_config("b"), nullptr, &storage, transport_b.get());

    std::string token_a;
    std::string recovery_phrase;
    std::string wrap_a;
    std::string error;
    REQUIRE(controller_a.initializeHousehold(kPassphrase, token_a, recovery_phrase, wrap_a, error));
    std::string token_b;
    REQUIRE(controller_b.prepareJoinerIdentity(kPassphrase, token_b, error));
    std::string b_id;
    std::string b_ed;
    std::string b_x;
    REQUIRE(controller_b.getDevicePublicIdentity(token_b, b_id, b_ed, b_x, error));
    REQUIRE(controller_a.addTrustedPeer(token_a, b_ed, b_x, error));
    std::string invite_b;
    std::string sender_ed;
    REQUIRE(controller_a.createPairingInvite(token_a, b_x, invite_b, sender_ed, error));
    REQUIRE(controller_b.acceptPairingInvite(token_b, sender_ed, invite_b, error));

    const std::string manifest = cidOf('a');
    const std::string wrap = cidOf('b');
    const std::uint64_t first_timestamp = 1'700'000'000'000ULL;
    SyncEngine* engine_a = controller_a.syncEngineForTesting();
    REQUIRE(engine_a != nullptr);
    REQUIRE(engine_a->publishBackupPointer(1, manifest, wrap, first_timestamp, error));
    CHECK(engine_a->kdb1RejectedCount() == 0);

    std::string json;
    REQUIRE(controller_b.latestBackupJson(token_b, json, error));
    CHECK(json.find("\"available\":true") != std::string::npos);
    CHECK(json.find(manifest) != std::string::npos);
    CHECK(json.find(wrap) != std::string::npos);
    CHECK(json.find("\"from_this_device\":false") != std::string::npos);
    CHECK(jsonStringField(json, "manifest_cid") == manifest);
    CHECK(jsonStringField(json, "recovery_wrap_cid") == wrap);

    const std::string status_b = controller_b.syncStatusJson();
    bool available = false;
    REQUIRE(jsonBoolField(status_b, "latest_backup_available", &available));
    CHECK(available);
    CHECK(status_b.find("\"latest_backup_epoch\":1") != std::string::npos);
    CHECK(status_b.find("\"kdb1_rejected\":0") != std::string::npos);

    // The adopted pointer survives a lock + unlock (it is sealed in local state).
    REQUIRE(controller_b.lockSession(token_b, error));
    std::string token_b2;
    REQUIRE(controller_b.unlockSession(kPassphrase, token_b2, error));
    std::string json_after;
    REQUIRE(controller_b.latestBackupJson(token_b2, json_after, error));
    CHECK(jsonStringField(json_after, "manifest_cid") == manifest);
    CHECK(jsonStringField(json_after, "recovery_wrap_cid") == wrap);

    // A stale re-advert (an older timestamp) is a normal drop: counted as stale,
    // not as a rejection, and the stored pointer is untouched.
    SyncEngine* engine_b = controller_b.syncEngineForTesting();
    REQUIRE(engine_b != nullptr);
    REQUIRE(engine_a->publishBackupPointer(1, cidOf('d'), cidOf('e'), first_timestamp - 1000,
                                           error));
    CHECK(engine_b->kdb1RejectedCount() == 0);
    CHECK(controller_b.syncStatusJson().find("\"kdb1_stale\":1") != std::string::npos);
    std::string still_stored;
    REQUIRE(controller_b.latestBackupJson(token_b2, still_stored, error));
    CHECK(jsonStringField(still_stored, "manifest_cid") == manifest);

    // A pointer more than 10 minutes in the future is a real rejection.
    REQUIRE(engine_a->publishBackupPointer(1, cidOf('d'), cidOf('e'),
                                           wallClockMs() + 900'000, error));
    CHECK(engine_b->kdb1RejectedCount() == 1);

    kindesk::wipeString(recovery_phrase);
    kindesk::wipeString(token_a);
    kindesk::wipeString(token_b);
    kindesk::wipeString(token_b2);
}

// ------------------------------------------- 4. re-publish on catch-up --

void test_kdb1_controller_republishes_on_catchup() {
    TempDir scratch("/tmp/kd-a3-pointer-republish-XXXXXX");
    REQUIRE(!scratch.path().empty());

    kindesk::InMemoryMessagingBus bus;
    auto transport_a = bus.attachPeer("peer-a");
    auto transport_b = bus.attachPeer("peer-b");
    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    const auto make_config = [&](const std::string& name) {
        HouseholdControllerConfig config;
        config.state_dir = scratch.path() + "/state-" + name;
        config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
        config.session_idle_timeout_ms = 3'600'000;
        return config;
    };
    HouseholdController controller_a(make_config("a"), nullptr, &storage, transport_a.get());
    HouseholdController controller_b(make_config("b"), nullptr, &storage, transport_b.get());

    std::string token_a;
    std::string recovery_phrase;
    std::string wrap_a;
    std::string error;
    REQUIRE(controller_a.initializeHousehold(kPassphrase, token_a, recovery_phrase, wrap_a, error));
    std::string token_b;
    REQUIRE(controller_b.prepareJoinerIdentity(kPassphrase, token_b, error));
    std::string b_id;
    std::string b_ed;
    std::string b_x;
    REQUIRE(controller_b.getDevicePublicIdentity(token_b, b_id, b_ed, b_x, error));
    REQUIRE(controller_a.addTrustedPeer(token_a, b_ed, b_x, error));
    std::string invite_b;
    std::string sender_ed;
    REQUIRE(controller_a.createPairingInvite(token_a, b_x, invite_b, sender_ed, error));
    REQUIRE(controller_b.acceptPairingInvite(token_b, sender_ed, invite_b, error));
    {
        // A device that joined by invite starts without a recovery wrap.
        std::map<std::uint32_t, std::string> wraps;
        REQUIRE(controller_b.getRecoveryWrapCids(token_b, wraps, error));
        CHECK(wraps.count(1) == 0);
    }

    std::string a_id;
    std::string a_ed;
    std::string a_x;
    REQUIRE(controller_a.getDevicePublicIdentity(token_a, a_id, a_ed, a_x, error));
    const std::string manifest = cidOf('a');
    const std::string wrap = cidOf('b');
    // Simulate a completed createBackup on A (the real call needs a live engine).
    controller_a.seedLatestBackupForTesting(manifest, wrap, 1, 1, a_id);

    // B is away when the original pointer/backup happens, then reconnects.
    bus.setPeerOnline("peer-b", false);
    REQUIRE(controller_a.autoSyncCatchup(error) == kindesk::AutoSyncOutcome::Ran);
    {
        std::string json;
        REQUIRE(controller_b.latestBackupJson(token_b, json, error));
        CHECK(json.find("\"available\":false") != std::string::npos);
    }

    bus.setPeerOnline("peer-b", true);
    REQUIRE(controller_a.autoSyncCatchup(error) == kindesk::AutoSyncOutcome::Ran);
    {
        std::string json;
        REQUIRE(controller_b.latestBackupJson(token_b, json, error));
        CHECK(jsonStringField(json, "manifest_cid") == manifest);
        CHECK(jsonStringField(json, "recovery_wrap_cid") == wrap);
        CHECK(json.find("\"from_this_device\":false") != std::string::npos);
    }
    // B joined by invite and had no recovery wrap; it learns the epoch's wrap
    // from A's verified pointer, so B can make backups too.
    {
        std::map<std::uint32_t, std::string> wraps;
        REQUIRE(controller_b.getRecoveryWrapCids(token_b, wraps, error));
        REQUIRE(wraps.count(1) == 1);
        CHECK(wraps.at(1) == wrap);
    }

    // Newest backup wins: B makes a newer backup (ts 1000) that A never saw.
    // A re-publishing its older pointer (original ts 1) on catch-up must not
    // overwrite B's, and B's catch-up must bring A up to date.
    const std::string manifest_b = cidOf('c');
    const std::string wrap_b = cidOf('d');
    controller_b.seedLatestBackupForTesting(manifest_b, wrap_b, 1, 1000, b_id);
    REQUIRE(controller_a.autoSyncCatchup(error) == kindesk::AutoSyncOutcome::Ran);
    {
        std::string json;
        REQUIRE(controller_b.latestBackupJson(token_b, json, error));
        CHECK(jsonStringField(json, "manifest_cid") == manifest_b);
        CHECK(json.find("\"from_this_device\":true") != std::string::npos);
        // A's older pointer was a normal stale drop, not a rejection.
        const std::string status_b = controller_b.syncStatusJson();
        CHECK(status_b.find("\"kdb1_rejected\":0") != std::string::npos);
        CHECK(status_b.find("\"kdb1_stale\":0") == std::string::npos);
    }
    REQUIRE(controller_b.autoSyncCatchup(error) == kindesk::AutoSyncOutcome::Ran);
    {
        std::string json;
        REQUIRE(controller_a.latestBackupJson(token_a, json, error));
        CHECK(jsonStringField(json, "manifest_cid") == manifest_b);
        CHECK(jsonStringField(json, "recovery_wrap_cid") == wrap_b);
    }

    // A device that only learned another device's pointer still runs its own
    // catch-up without relaying the other device's frame.
    SyncEngine* engine_b = controller_b.syncEngineForTesting();
    REQUIRE(engine_b != nullptr);
    CHECK(controller_b.autoSyncCatchup(error) == kindesk::AutoSyncOutcome::Ran);

    kindesk::wipeString(recovery_phrase);
    kindesk::wipeString(token_a);
    kindesk::wipeString(token_b);
}

// ------------------------------------------- 5. old-format state loads --

void test_kdb1_old_state_without_pointer_loads() {
    TempDir scratch("/tmp/kd-a3-pointer-oldstate-XXXXXX");
    REQUIRE(!scratch.path().empty());

    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    HouseholdControllerConfig config;
    config.state_dir = scratch.path() + "/state";
    config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
    config.session_idle_timeout_ms = 3'600'000;
    HouseholdController controller(config, nullptr, &storage, nullptr);

    std::string token;
    std::string recovery_phrase;
    std::string wrap;
    std::string error;
    REQUIRE(controller.initializeHousehold(kPassphrase, token, recovery_phrase, wrap, error));
    REQUIRE(controller.lockSession(token, error));

    // Read the auth file so the crafted state seals under the same wrap key.
    std::string auth_file;
    REQUIRE(readWholeFile(scratch.path() + "/state/household_auth.json", auth_file));
    const std::string salt_hex = jsonStringField(auth_file, "salt_hex");
    REQUIRE(salt_hex.size() == 64);
    std::vector<std::uint8_t> salt;
    REQUIRE(kindesk::fromHex(salt_hex, salt));
    REQUIRE(salt.size() == 32);

    kindesk::SubKey wrap_key;
    std::array<std::uint8_t, 32> verifier{};
    REQUIRE(kindesk::deriveLocalAuthAndWrapKeys(kPassphrase,
                                                std::span<const std::uint8_t>(salt.data(),
                                                                              salt.size()),
                                                kindesk::kMinPassphraseKdfIterations, wrap_key,
                                                verifier, &error));

    // Build a version-2 payload: joined, one epoch key, no peers, no recovery
    // CIDs, a manifest CID but no `KDB1` pointer metadata at all.
    DeviceIdentity identity;
    REQUIRE(DeviceIdentity::generate(identity, &error));
    kindesk::SecretKey32 ed_seed;
    kindesk::SecretKey32 x_seed;
    REQUIRE(identity.exportPrivateSeeds(ed_seed, x_seed));
    EpochKey epoch_key;
    REQUIRE(kindesk::generateEpochKey(1, epoch_key, &error));
    const std::array<std::uint8_t, 32> authority{};
    const std::string topic = kindesk::sha256Hex(spanOf("synthetic-old-v2-topic"));
    const std::string manifest = cidOf('c');

    std::vector<std::uint8_t> payload;
    const auto push_u32 = [&payload](std::uint32_t value) {
        payload.push_back(static_cast<std::uint8_t>((value >> 24) & 0xff));
        payload.push_back(static_cast<std::uint8_t>((value >> 16) & 0xff));
        payload.push_back(static_cast<std::uint8_t>((value >> 8) & 0xff));
        payload.push_back(static_cast<std::uint8_t>(value & 0xff));
    };
    payload.push_back(2);  // version 2
    payload.push_back(1);  // joined
    payload.insert(payload.end(), ed_seed.view().begin(), ed_seed.view().end());
    payload.insert(payload.end(), x_seed.view().begin(), x_seed.view().end());
    payload.insert(payload.end(), topic.begin(), topic.end());
    payload.insert(payload.end(), authority.begin(), authority.end());
    push_u32(1);  // active epoch
    push_u32(1);  // epoch count
    push_u32(1);  // epoch
    payload.insert(payload.end(), epoch_key.secret.view().begin(), epoch_key.secret.view().end());
    push_u32(0);  // peer count
    push_u32(0);  // recovery CID count
    push_u32(static_cast<std::uint32_t>(manifest.size()));
    payload.insert(payload.end(), manifest.begin(), manifest.end());

    std::vector<std::uint8_t> sealed;
    REQUIRE(kindesk::sealEnvelope(
        wrap_key, kindesk::EnvelopeKind::LocalKeyringState,
        std::span<const std::uint8_t>(payload.data(), payload.size()), 16u * 1024u,
        "kindesk:local-state:v1", sealed, &error));
    writePrivateFile(scratch.path() + "/state/keyring_state.kdl1",
                     std::span<const std::uint8_t>(sealed.data(), sealed.size()));

    std::string token2;
    REQUIRE(controller.unlockSession(kPassphrase, token2, error));
    const std::string status = controller.syncStatusJson();
    bool had_manifest = false;
    bool available = true;
    REQUIRE(jsonBoolField(status, "has_latest_backup", &had_manifest));
    CHECK(had_manifest);
    REQUIRE(jsonBoolField(status, "latest_backup_available", &available));
    // The old format has no recovery wrap/epoch, so it is never advertised as a
    // usable pointer even though a manifest CID is present.
    CHECK(!available);
    CHECK(status.find("\"latest_backup_epoch\":0") != std::string::npos);

    std::string json;
    REQUIRE(controller.latestBackupJson(token2, json, error));
    CHECK(json.find("\"available\":false") != std::string::npos);

    kindesk::wipeString(recovery_phrase);
    kindesk::wipeString(token);
    kindesk::wipeString(token2);
}

struct TestCase {
    const char* name;
    void (*fn)();
};

const TestCase kTests[] = {
    {"test_kdb1_round_trip_and_rejects", &test_kdb1_round_trip_and_rejects},
    {"test_transient_download_classifier", &test_transient_download_classifier},
    {"test_kdb1_controller_learns_and_persists", &test_kdb1_controller_learns_and_persists},
    {"test_kdb1_controller_republishes_on_catchup",
     &test_kdb1_controller_republishes_on_catchup},
    {"test_kdb1_old_state_without_pointer_loads",
     &test_kdb1_old_state_without_pointer_loads},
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
