// Phase-3b tests for the encrypted sync coordinator: the 150 KiB Delivery
// budget, the no-plaintext-egress audit and a three-engine convergence E2E.
//
// No test framework: the same CHECK/REQUIRE macros as the other kindesk_core
// test binaries keep the standalone build dependency-free. Every test uses 100%
// synthetic data in a throwaway mkdtemp directory; no PHI, no real vault, and
// no secret is ever printed.
#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <memory>
#include <set>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include <fcntl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <netinet/in.h>
#include <unistd.h>

#include "auto_sync.hpp"
#include "crypto.hpp"
#include "device_identity.hpp"
#include "engine_supervisor.hpp"
#include "household_controller.hpp"
#include "secret_wipe.hpp"
#include "storage_adapter.hpp"
#include "sync_engine.hpp"
#include "sync_store.hpp"

#ifndef KINDESK_PYTHON_BIN
#define KINDESK_PYTHON_BIN ""
#endif
#ifndef KINDESK_REPO_ROOT
#define KINDESK_REPO_ROOT ""
#endif

namespace {

using kindesk::CapturedWireMessage;
using kindesk::DeviceIdentity;
using kindesk::EpochKey;
using kindesk::EpochKeyring;
using kindesk::InMemoryMessagingBus;
using kindesk::LocalDirStorageAdapter;
using kindesk::MessagingTransport;
using kindesk::SealedEventStore;
using kindesk::SecretBytes;
using kindesk::SignedSealedEvent;
using kindesk::SyncEngine;
using kindesk::SyncStats;
using kindesk::TrustedPeerSet;

const char kSyntheticPassphrase[] = "synthetic-phase3b-passphrase";
const char kCanaryPatient[] = "SYNTH_CANARY_PATIENT_MEERA_7741";
const char kCanaryBiomarker[] = "SYNTH_CANARY_BIOMARKER_TSH_991";
const char kCanaryNote[] = "SYNTH_CANARY_NOTE_PRIVATE_882";
const char kCanaryEpoch2[] = "EPOCH2_SECRET_ALLERGY_CANARY";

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

std::string textOf(const SecretBytes& bytes) {
    return std::string(reinterpret_cast<const char*>(bytes.data()), bytes.size());
}

bool readFileBytes(const std::string& path, std::vector<std::uint8_t>* out) {
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        return false;
    }
    out->assign(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
    return true;
}

bool writePrivateFile(const std::string& path, const std::vector<std::uint8_t>& bytes) {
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

bool containsBytes(const std::vector<std::uint8_t>& haystack, const std::string& needle) {
    if (needle.empty() || haystack.size() < needle.size()) {
        return false;
    }
    return std::search(haystack.begin(), haystack.end(), needle.begin(), needle.end()) !=
           haystack.end();
}

/// True when any file under `root` contains `needle`.
bool directoryContains(const std::string& root, const std::string& needle) {
    std::error_code ec;
    if (!std::filesystem::exists(root, ec)) {
        return false;
    }
    for (const auto& entry : std::filesystem::recursive_directory_iterator(root, ec)) {
        if (!entry.is_regular_file(ec)) {
            continue;
        }
        std::vector<std::uint8_t> bytes;
        if (!readFileBytes(entry.path().string(), &bytes)) {
            continue;
        }
        if (containsBytes(bytes, needle)) {
            return true;
        }
    }
    return false;
}

/// A synthetic opaque topic id: 64 lowercase hex characters.
std::string syntheticTopicIdHex() {
    return kindesk::sha256Hex(bytesOf("synthetic-phase3b-topic"));
}

/// A canonical-looking synthetic HLC (`{wall_ms:016d}-{counter:06d}-{device}`).
std::string syntheticHlc(const std::string& device) {
    return "0001765000000000-000000-" + device;
}

/// Builds a synthetic sync event JSON of exactly `total_bytes` bytes whose
/// payload filler embeds `canaries` verbatim.
std::string buildEventJson(const std::string& event_id, const std::string& hlc,
                           std::size_t total_bytes, const std::vector<std::string>& canaries) {
    const std::string prefix = "{\"event_id\":\"" + event_id + "\",\"hlc\":\"" + hlc +
                               "\",\"kind\":\"entity.upsert\",\"origin_device\":\"device-a\""
                               ",\"payload\":\"";
    const std::string suffix = "\",\"created_at\":\"2026-01-01T00:00:00+00:00\"}";
    if (prefix.size() + suffix.size() >= total_bytes) {
        return std::string();
    }
    std::string filler;
    filler.reserve(total_bytes - prefix.size() - suffix.size());
    std::size_t cursor = 0;
    while (filler.size() < total_bytes - prefix.size() - suffix.size()) {
        if (!canaries.empty()) {
            filler += canaries[cursor % canaries.size()];
            filler += ' ';
            ++cursor;
            continue;
        }
        filler += 'S';
    }
    filler.resize(total_bytes - prefix.size() - suffix.size());
    return prefix + filler + suffix;
}

std::string resolveConfigured(const char* env_name, const char* compiled) {
    const char* from_env = ::getenv(env_name);
    if (from_env != nullptr && from_env[0] != '\0') {
        return std::string(from_env);
    }
    return std::string(compiled);
}

bool pickFreeLoopbackPort(std::uint16_t* port_out) {
    const int fd = ::socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        return false;
    }
    struct sockaddr_in addr {};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = 0;
    if (::bind(fd, reinterpret_cast<struct sockaddr*>(&addr), sizeof(addr)) != 0) {
        ::close(fd);
        return false;
    }
    socklen_t len = sizeof(addr);
    if (::getsockname(fd, reinterpret_cast<struct sockaddr*>(&addr), &len) != 0) {
        ::close(fd);
        return false;
    }
    *port_out = ntohs(addr.sin_port);
    ::close(fd);
    return *port_out != 0;
}

/// Runs `program` with `args` in `cwd`, capturing stdout. stderr is discarded.
bool runCommand(const std::string& program, const std::vector<std::string>& args,
                const std::string& cwd, std::string* stdout_out, std::string* error_out) {
    int pipe_fds[2];
    if (::pipe(pipe_fds) != 0) {
        *error_out = std::string("pipe: ") + std::strerror(errno);
        return false;
    }
    const pid_t child = ::fork();
    if (child < 0) {
        ::close(pipe_fds[0]);
        ::close(pipe_fds[1]);
        *error_out = std::string("fork: ") + std::strerror(errno);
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
        std::vector<std::string> argv_storage;
        argv_storage.push_back(program);
        for (const std::string& arg : args) {
            argv_storage.push_back(arg);
        }
        std::vector<char*> argv;
        argv.reserve(argv_storage.size() + 1);
        for (std::string& arg : argv_storage) {
            argv.push_back(arg.data());
        }
        argv.push_back(nullptr);
        ::execv(program.c_str(), argv.data());
        ::_exit(127);
    }

    ::close(pipe_fds[1]);
    std::string captured;
    char buffer[8192];
    while (true) {
        const ssize_t n = ::read(pipe_fds[0], buffer, sizeof(buffer));
        if (n > 0) {
            captured.append(buffer, static_cast<std::size_t>(n));
            continue;
        }
        if (n == 0) {
            break;
        }
        if (errno == EINTR) {
            continue;
        }
        break;
    }
    ::close(pipe_fds[0]);

    int status = 0;
    while (::waitpid(child, &status, 0) < 0 && errno == EINTR) {
    }
    if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) {
        *error_out = "command failed: " + program;
        return false;
    }
    *stdout_out = captured;
    return true;
}

/// One synthetic household device: identity, trust set, keyring and store.
struct SyntheticDevice {
    DeviceIdentity identity;
    TrustedPeerSet trusted_peers;
    EpochKeyring keyring;
    SealedEventStore store;
};

bool makeEpochKey(std::uint32_t epoch, EpochKey& out) {
    std::string error;
    return kindesk::generateEpochKey(epoch, out, &error);
}

/// Copies `source` into a second `EpochKey` so two devices can hold the same
/// random epoch secret without ever sharing an object.
EpochKey cloneEpochKey(const EpochKey& source) {
    EpochKey copy;
    copy.epoch = source.epoch;
    copy.secret = source.secret.clone();
    return copy;
}

// ------------------------------------------- 1. Delivery budget + offload ----

void test_oversize_event_offloads_to_storage_under_150kb_budget() {
    const std::string topic = syntheticTopicIdHex();
    REQUIRE(topic.size() == 64);

    TempDir scratch("/tmp/kd-sync-budget-XXXXXX");
    REQUIRE(!scratch.path().empty());

    std::string error;
    SyntheticDevice device_a;
    SyntheticDevice device_b;
    REQUIRE(DeviceIdentity::generate(device_a.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_b.identity, &error));
    REQUIRE(device_a.trusted_peers.add(device_b.identity.publicPeer(), &error));
    REQUIRE(device_b.trusted_peers.add(device_a.identity.publicPeer(), &error));

    EpochKey epoch_key;
    REQUIRE(makeEpochKey(1, epoch_key));
    REQUIRE(device_a.keyring.addEpochKey(cloneEpochKey(epoch_key)));
    REQUIRE(device_b.keyring.addEpochKey(cloneEpochKey(epoch_key)));

    REQUIRE(device_a.store.open(scratch.path() + "/store-a", &error));
    REQUIRE(device_b.store.open(scratch.path() + "/store-b", &error));

    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    InMemoryMessagingBus bus;
    std::unique_ptr<MessagingTransport> transport_a = bus.attachPeer("device-a");
    std::unique_ptr<MessagingTransport> transport_b = bus.attachPeer("device-b");
    REQUIRE(transport_a != nullptr);
    REQUIRE(transport_b != nullptr);

    SyncEngine engine_a(nullptr, device_a.identity, device_a.trusted_peers, device_a.keyring, 1,
                        topic, device_a.store, storage, *transport_a);
    SyncEngine engine_b(nullptr, device_b.identity, device_b.trusted_peers, device_b.keyring, 1,
                        topic, device_b.store, storage, *transport_b);
    REQUIRE(engine_a.isConfigured());
    REQUIRE(engine_b.isConfigured());

    const std::string event_id = "evt-synthetic-oversize-0001";
    const std::string hlc = syntheticHlc("device-a");
    const std::string event_json = buildEventJson(event_id, hlc, 180u * 1024u, {});
    REQUIRE(event_json.size() == 180u * 1024u);

    SignedSealedEvent signed_ev;
    std::vector<std::uint8_t> wire;
    bool offloaded = false;
    REQUIRE(engine_a.sealAndSignEventJson(event_id, hlc, event_json, signed_ev, wire, &offloaded,
                                          error));
    CHECK(offloaded);
    CHECK(wire.size() <= SyncEngine::kMaxDeliveryMessageBytes);
    CHECK(signed_ev.event_id == event_id);
    CHECK(signed_ev.epoch == 1);

    REQUIRE(device_a.store.put(signed_ev, &error));
    std::string publish_error;
    REQUIRE(transport_a->publish(topic, wire, publish_error));

    // Every wire message the bus ever saw stays inside the Delivery budget.
    REQUIRE(bus.capturedMessages().size() == 1);
    for (const CapturedWireMessage& captured : bus.capturedMessages()) {
        CHECK(captured.wire_bytes.size() <= SyncEngine::kMaxDeliveryMessageBytes);
        CHECK(captured.topic_hex == topic);
        CHECK(captured.sender_peer_id == "device-a");
    }

    // 180 KiB of plaintext cannot travel inline, so it became padded chunks.
    CHECK(storage.listAllCids().size() >= 2);

    // The receiving peer opens the exact plaintext, byte for byte.
    CHECK(device_b.store.hasEventId(event_id));
    SignedSealedEvent opened_signed;
    SecretBytes opened_json;
    REQUIRE(engine_b.verifyAndOpenWireFrame(bus.capturedMessages().front().wire_bytes,
                                            opened_signed, opened_json, error));
    CHECK(opened_signed.event_id == event_id);
    CHECK(opened_signed.hlc == hlc);
    CHECK(opened_json.size() == event_json.size());
    CHECK(textOf(opened_json) == event_json);

    // A pointer that names a chunk this device cannot fetch must fail closed.
    {
        SignedSealedEvent tampered = signed_ev;
        tampered.sealed_envelope[tampered.sealed_envelope.size() - 1] ^= 0x01;
        std::vector<std::uint8_t> tampered_wire;
        REQUIRE(kindesk::buildSignedEventWire(tampered, tampered_wire, &error));
        SignedSealedEvent rejected_signed;
        SecretBytes rejected_json;
        std::string reject_error;
        CHECK(!engine_b.verifyAndOpenWireFrame(tampered_wire, rejected_signed, rejected_json,
                                               reject_error));
        CHECK(!reject_error.empty());
    }
}

// -------------------------------------------- 2. no-plaintext egress audit --

void test_no_plaintext_egress_across_wire_storage_and_index() {
    const std::string topic = syntheticTopicIdHex();
    REQUIRE(topic.size() == 64);

    TempDir scratch("/tmp/kd-sync-egress-XXXXXX");
    REQUIRE(!scratch.path().empty());

    std::string error;
    SyntheticDevice device_a;
    SyntheticDevice device_b;
    REQUIRE(DeviceIdentity::generate(device_a.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_b.identity, &error));
    REQUIRE(device_a.trusted_peers.add(device_b.identity.publicPeer(), &error));
    REQUIRE(device_b.trusted_peers.add(device_a.identity.publicPeer(), &error));

    EpochKey epoch_key;
    REQUIRE(makeEpochKey(1, epoch_key));
    REQUIRE(device_a.keyring.addEpochKey(cloneEpochKey(epoch_key)));
    REQUIRE(device_b.keyring.addEpochKey(cloneEpochKey(epoch_key)));

    const std::string store_a_dir = scratch.path() + "/store-a";
    const std::string store_b_dir = scratch.path() + "/store-b";
    const std::string storage_dir = scratch.path() + "/storage";
    REQUIRE(device_a.store.open(store_a_dir, &error));
    REQUIRE(device_b.store.open(store_b_dir, &error));

    LocalDirStorageAdapter storage(storage_dir);
    InMemoryMessagingBus bus;
    std::unique_ptr<MessagingTransport> transport_a = bus.attachPeer("device-a");
    std::unique_ptr<MessagingTransport> transport_b = bus.attachPeer("device-b");

    SyncEngine engine_a(nullptr, device_a.identity, device_a.trusted_peers, device_a.keyring, 1,
                        topic, device_a.store, storage, *transport_a);
    SyncEngine engine_b(nullptr, device_b.identity, device_b.trusted_peers, device_b.keyring, 1,
                        topic, device_b.store, storage, *transport_b);

    const std::vector<std::string> canaries = {kCanaryPatient, kCanaryBiomarker, kCanaryNote};
    const std::string small_id = "evt-synthetic-small-0001";
    const std::string large_id = "evt-synthetic-large-0002";
    const std::string small_json =
        buildEventJson(small_id, syntheticHlc("device-a"), 4096u, canaries);
    const std::string large_json =
        buildEventJson(large_id, syntheticHlc("device-a"), 120u * 1024u, canaries);
    REQUIRE(!small_json.empty());
    REQUIRE(!large_json.empty());
    REQUIRE(large_json.size() > SyncEngine::kInlinePlaintextThresholdBytes);

    {
        SignedSealedEvent signed_ev;
        std::vector<std::uint8_t> wire;
        bool offloaded = false;
        REQUIRE(engine_a.sealAndSignEventJson(small_id, syntheticHlc("device-a"), small_json,
                                              signed_ev, wire, &offloaded, error));
        CHECK(!offloaded);
        REQUIRE(device_a.store.put(signed_ev, &error));
        std::string publish_error;
        REQUIRE(transport_a->publish(topic, wire, publish_error));
    }
    {
        SignedSealedEvent signed_ev;
        std::vector<std::uint8_t> wire;
        bool offloaded = false;
        REQUIRE(engine_a.sealAndSignEventJson(large_id, syntheticHlc("device-a"), large_json,
                                              signed_ev, wire, &offloaded, error));
        CHECK(offloaded);
        REQUIRE(device_a.store.put(signed_ev, &error));
        std::string publish_error;
        REQUIRE(transport_a->publish(topic, wire, publish_error));
    }

    // Both events really did travel and open on the far side.
    CHECK(device_b.store.hasEventId(small_id));
    CHECK(device_b.store.hasEventId(large_id));
    REQUIRE(bus.capturedMessages().size() == 2);
    for (const CapturedWireMessage& captured : bus.capturedMessages()) {
        CHECK(captured.wire_bytes.size() <= SyncEngine::kMaxDeliveryMessageBytes);
    }
    {
        SignedSealedEvent signed_ev;
        SecretBytes opened;
        REQUIRE(engine_b.verifyAndOpenWireFrame(bus.capturedMessages().back().wire_bytes,
                                                signed_ev, opened, error));
        CHECK(textOf(opened) == large_json);
    }

    // The audit: no canary may appear on the wire, in the topic, on Storage or
    // anywhere in either sealed-event index.
    for (const std::string& canary : canaries) {
        for (const CapturedWireMessage& captured : bus.capturedMessages()) {
            CHECK(!containsBytes(captured.wire_bytes, canary));
            CHECK(captured.topic_hex.find(canary) == std::string::npos);
        }
        CHECK(topic.find(canary) == std::string::npos);
        CHECK(!directoryContains(storage_dir, canary));
        CHECK(!directoryContains(store_a_dir, canary));
        CHECK(!directoryContains(store_b_dir, canary));
    }
}

// ------------------------------------------------------ 3. three engines ----

const char kSyncHelperScript[] = R"PY(
import json
import sys
from pathlib import Path

from backend.db import get_connection, sync_document_fts
from backend.sync_fold import (
    _insert_event,
    _utcnow,
    canonical_synced_state,
    collect_descendant_sync_uids,
    emit_local_hard_delete,
    emit_local_patch,
    emit_local_upsert,
    ensure_device_id,
    generate_uuid7,
    hlc_tick,
)

command = sys.argv[1]
data_dir = Path(sys.argv[2])
conn = get_connection(data_dir / "kindesk.db")

try:
    if command == "seed":
        now = _utcnow()
        member_id = "synthetic-member-0001"
        document_id = "synthetic-document-0001"
        conn.execute(
            "INSERT INTO members(id, name, relationship, birth_year, blood_group,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            (member_id, "SYNTH_CANARY_PATIENT_MEERA_7741", "self", 1984, "O+", now, now),
        )
        conn.execute(
            "INSERT INTO documents(id, member_id, kind, title, original_filename, mime_type,"
            " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (document_id, member_id, "lab_report", "SYNTH_CANARY_NOTE_PRIVATE_882",
             "synthetic.pdf", "application/pdf", "ready", now, now),
        )
        conn.execute(
            "INSERT INTO conditions(member_id, name, status, course, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?)",
            (member_id, "Synthetic hypothyroidism", "active", "chronic", now, now),
        )
        conn.execute(
            "INSERT INTO biomarkers(member_id, document_id, canonical_key, display_name,"
            " raw_name, value_num, unit, observed_on, verified, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (member_id, document_id, "tsh", "SYNTH_CANARY_BIOMARKER_TSH_991", "TSH", 2.5,
             "mIU/L", "2026-01-05", 1, now, now),
        )
        conn.execute(
            "INSERT INTO medications(member_id, name, dose, frequency, active, verified,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (member_id, "Synthetic levothyroxine", "50 mcg", "once daily", 1, 1, now, now),
        )
        sync_document_fts(conn, document_id)
        conn.commit()
        print("seeded")
    elif command == "emit_a_offline":
        now = _utcnow()
        member_id = conn.execute("SELECT id FROM members LIMIT 1").fetchone()[0]
        cursor = conn.execute(
            "INSERT INTO medications(member_id, name, dose, frequency, active, verified,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (member_id, "Synthetic amlodipine", "5 mg", "once daily", 1, 1, now, now),
        )
        emit_local_upsert(conn, "medications", cursor.lastrowid, commit=False)
        conn.execute(
            "UPDATE members SET blood_group = ?, updated_at = ? WHERE id = ?",
            ("A+", now, member_id),
        )
        emit_local_patch(conn, "members", member_id, ["blood_group"], commit=False)
        conn.commit()
        print("emitted")
    elif command == "emit_b_offline":
        now = _utcnow()
        member_id = conn.execute("SELECT id FROM members LIMIT 1").fetchone()[0]
        cursor = conn.execute(
            "INSERT INTO allergies(member_id, substance, reaction, severity, noted_on, verified,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (member_id, "Synthetic penicillin", "rash", "moderate", "2026-02-01", 1, now, now),
        )
        emit_local_upsert(conn, "allergies", cursor.lastrowid, commit=False)
        # An unverified write against A's human-verified biomarker. The local row
        # is deliberately NOT mutated: this is the event B broadcasts, and the
        # fold on every peer must refuse it.
        uid = str(
            conn.execute(
                "SELECT sync_uid FROM biomarkers WHERE canonical_key = 'tsh' LIMIT 1"
            ).fetchone()[0]
        )
        payload = {
            "table": "biomarkers",
            "sync_uid": uid,
            "fields": {"verified": 0, "value_num": 99.0, "updated_at": now},
            "refs": {},
        }
        _insert_event(
            conn,
            generate_uuid7(),
            hlc_tick(conn, commit=False),
            "entity.patch",
            ensure_device_id(conn, commit=False),
            payload,
            now,
        )
        conn.commit()
        print("emitted")
    elif command == "emit_epoch2":
        now = _utcnow()
        member_id = conn.execute("SELECT id FROM members LIMIT 1").fetchone()[0]
        cursor = conn.execute(
            "INSERT INTO allergies(member_id, substance, reaction, severity, noted_on, verified,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (member_id, "EPOCH2_SECRET_ALLERGY_CANARY", "synthetic reaction", "mild",
             "2026-03-01", 1, now, now),
        )
        emit_local_upsert(conn, "allergies", cursor.lastrowid, commit=False)
        conn.commit()
        print("emitted")
    elif command == "hard_delete_member":
        member_id = conn.execute("SELECT id FROM members LIMIT 1").fetchone()[0]
        target_uid, descendants = collect_descendant_sync_uids(conn, "members", member_id)
        emit_local_hard_delete(conn, "members", target_uid, descendants, commit=True)
        print("deleted")
    elif command == "event_ids":
        rows = conn.execute("SELECT event_id FROM sync_events ORDER BY seq").fetchall()
        print(json.dumps([str(row[0]) for row in rows]))
    elif command == "plant_deferred_orphan":
        conn.execute(
            "INSERT OR REPLACE INTO sync_deferred_events"
            "(event_id, hlc, kind, origin_device, payload, created_at, reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "synthetic-deferred-orphan-0001",
                "0001765000000000-000000-synthetic-orphan",
                "entity.upsert",
                "synthetic-remote-device",
                json.dumps(
                    {
                        "table": "documents",
                        "sync_uid": generate_uuid7(),
                        "fields": {"title": "SYNTHETIC_ORPHAN_DOCUMENT"},
                        "refs": {"member_id": generate_uuid7()},
                    }
                ),
                "2026-01-01T00:00:00+00:00",
                "missing parent",
            ),
        )
        conn.commit()
        print("planted")
    elif command == "deferred_count":
        print(conn.execute("SELECT COUNT(*) FROM sync_deferred_events").fetchone()[0])
    elif command == "state":
        print(json.dumps(canonical_synced_state(conn), sort_keys=True))
    elif command == "biomarker":
        row = conn.execute(
            "SELECT value_num, verified FROM biomarkers WHERE canonical_key = 'tsh' LIMIT 1"
        ).fetchone()
        print(json.dumps({"value_num": row[0], "verified": int(row[1])}, sort_keys=True))
    else:
        raise SystemExit(f"unknown command: {command}")
finally:
    conn.close()
)PY";

void test_three_real_engines_offline_edit_reconnect_and_converge_e2e() {
    const std::string python = resolveConfigured("KINDESK_PYTHON_BIN", KINDESK_PYTHON_BIN);
    const std::string repo = resolveConfigured("KINDESK_REPO_ROOT", KINDESK_REPO_ROOT);
    if (python.empty() || repo.empty()) {
        reportFailure(__FILE__, __LINE__,
                      "KINDESK_PYTHON_BIN / KINDESK_REPO_ROOT are unset; configure them with "
                      "-DKINDESK_PYTHON_BIN=... -DKINDESK_REPO_ROOT=...");
        return;
    }

    TempDir scratch("/tmp/kd-e2e-sync-XXXXXX");
    REQUIRE(!scratch.path().empty());
    const std::string vault_a = scratch.path() + "/vault-a";
    const std::string vault_b = scratch.path() + "/vault-b";
    const std::string vault_c = scratch.path() + "/vault-c";
    const std::string vault_d = scratch.path() + "/vault-d";
    const std::string storage_dir = scratch.path() + "/storage";
    const std::string scripts_dir = scratch.path() + "/scripts";
    ::mkdir(scripts_dir.c_str(), 0700);

    const std::string helper = scripts_dir + "/sync_helper.py";
    REQUIRE(writePrivateFile(helper, bytesOf(kSyncHelperScript)));

    std::string error;
    std::string output;
    REQUIRE(runCommand(python, {"-c", "import backend"}, repo, &output, &error));

    std::uint16_t port_a = 0;
    std::uint16_t port_b = 0;
    std::uint16_t port_c = 0;
    std::uint16_t port_d = 0;
    REQUIRE(pickFreeLoopbackPort(&port_a));
    REQUIRE(pickFreeLoopbackPort(&port_b));
    REQUIRE(pickFreeLoopbackPort(&port_c));
    REQUIRE(pickFreeLoopbackPort(&port_d));
    REQUIRE(port_a != port_b && port_b != port_c && port_a != port_c);
    REQUIRE(port_d != port_a && port_d != port_b && port_d != port_c);

    kindesk::EngineConfig config_a;
    config_a.python_executable = python;
    config_a.working_dir = repo;
    config_a.data_dir = vault_a;
    config_a.uds_path = vault_a + "/run/control.sock";
    config_a.port = port_a;
    config_a.auth_passphrase = kSyntheticPassphrase;
    config_a.startup_timeout_ms = 60000;
    config_a.shutdown_timeout_ms = 20000;

    kindesk::EngineConfig config_b = config_a;
    config_b.data_dir = vault_b;
    config_b.uds_path = vault_b + "/run/control.sock";
    config_b.port = port_b;

    kindesk::EngineConfig config_c = config_a;
    config_c.data_dir = vault_c;
    config_c.uds_path = vault_c + "/run/control.sock";
    config_c.port = port_c;

    kindesk::EngineSupervisor supervisor_a(config_a);
    kindesk::EngineSupervisor supervisor_b(config_b);
    kindesk::EngineConfig config_d = config_a;
    config_d.data_dir = vault_d;
    config_d.uds_path = vault_d + "/run/control.sock";
    config_d.port = port_d;

    kindesk::EngineSupervisor supervisor_c(config_c);
    kindesk::EngineSupervisor supervisor_d(config_d);

    struct SupervisorGuard {
        kindesk::EngineSupervisor& a;
        kindesk::EngineSupervisor& b;
        kindesk::EngineSupervisor& c;
        kindesk::EngineSupervisor& d;
        ~SupervisorGuard() {
            a.stop();
            b.stop();
            c.stop();
            d.stop();
        }
    } guard{supervisor_a, supervisor_b, supervisor_c, supervisor_d};

    if (!supervisor_a.start(error) || !supervisor_b.start(error) ||
        !supervisor_c.start(error) || !supervisor_d.start(error)) {
        reportFailure(__FILE__, __LINE__, "engine failed to start: " + error);
        return;
    }

    // ---------------------------------------------------- synthetic seeding --

    REQUIRE(runCommand(python, {helper, "seed", vault_a}, repo, &output, &error));

    const std::string topic = syntheticTopicIdHex();
    EpochKey epoch_one;
    REQUIRE(makeEpochKey(1, epoch_one));

    SyntheticDevice device_a;
    SyntheticDevice device_b;
    SyntheticDevice device_c;
    REQUIRE(DeviceIdentity::generate(device_a.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_b.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_c.identity, &error));
    REQUIRE(device_a.trusted_peers.add(device_b.identity.publicPeer(), &error));
    REQUIRE(device_b.trusted_peers.add(device_a.identity.publicPeer(), &error));
    REQUIRE(device_a.keyring.addEpochKey(cloneEpochKey(epoch_one)));
    REQUIRE(device_b.keyring.addEpochKey(cloneEpochKey(epoch_one)));

    REQUIRE(device_a.store.open(scratch.path() + "/store-a", &error));
    REQUIRE(device_b.store.open(scratch.path() + "/store-b", &error));
    REQUIRE(device_c.store.open(scratch.path() + "/store-c", &error));

    LocalDirStorageAdapter storage(storage_dir);
    InMemoryMessagingBus bus;
    std::unique_ptr<MessagingTransport> transport_a = bus.attachPeer("device-a");
    std::unique_ptr<MessagingTransport> transport_b = bus.attachPeer("device-b");
    std::unique_ptr<MessagingTransport> transport_c = bus.attachPeer("device-c");

    SyncEngine sync_a(&supervisor_a, device_a.identity, device_a.trusted_peers,
                      device_a.keyring, 1, topic, device_a.store, storage, *transport_a);
    SyncEngine sync_b(&supervisor_b, device_b.identity, device_b.trusted_peers,
                      device_b.keyring, 1, topic, device_b.store, storage, *transport_b);

    // ------------------------------------------- genesis + first convergence --

    std::string genesis_response;
    REQUIRE(supervisor_a.triggerSyncGenesis(genesis_response, error));

    SyncStats stats_a;
    REQUIRE(sync_a.pullAndBroadcastLocalChanges(stats_a, error));
    CHECK(stats_a.pulled > 0);
    CHECK(stats_a.broadcast > 0);

    std::string state_a;
    std::string state_b;
    REQUIRE(runCommand(python, {helper, "state", vault_a}, repo, &state_a, &error));
    REQUIRE(runCommand(python, {helper, "state", vault_b}, repo, &state_b, &error));
    CHECK(!state_a.empty());
    CHECK(state_a == state_b);
    if (state_a != state_b) {
        reportFailure(__FILE__, __LINE__, "engines A and B did not converge after genesis");
        return;
    }

    // --------------------------------------------------- offline partition ---

    const std::size_t b_store_before_offline = device_b.store.size();
    bus.setPeerOnline("device-b", false);
    CHECK(!bus.isPeerOnline("device-b"));

    REQUIRE(runCommand(python, {helper, "emit_a_offline", vault_a}, repo, &output, &error));
    REQUIRE(runCommand(python, {helper, "emit_b_offline", vault_b}, repo, &output, &error));

    SyncStats offline_stats_a;
    REQUIRE(sync_a.pullAndBroadcastLocalChanges(offline_stats_a, error));
    CHECK(offline_stats_a.pulled > 0);
    // A is online, so its frames reach the bus — but an offline peer receives
    // nothing, so B's sealed index must not have grown.
    CHECK(device_b.store.size() == b_store_before_offline);

    // ------------------------------------------------- reconnect + catch-up --

    bus.setPeerOnline("device-b", true);

    SyncStats reconnect_a;
    SyncStats reconnect_b;
    REQUIRE(sync_a.pullAndBroadcastLocalChanges(reconnect_a, error));
    REQUIRE(sync_b.pullAndBroadcastLocalChanges(reconnect_b, error));

    SyncStats reconcile_local;
    SyncStats reconcile_peer;
    REQUIRE(sync_a.reconcileWithPeer(sync_b, reconcile_local, reconcile_peer, error));

    REQUIRE(runCommand(python, {helper, "state", vault_a}, repo, &state_a, &error));
    REQUIRE(runCommand(python, {helper, "state", vault_b}, repo, &state_b, &error));
    CHECK(state_a == state_b);
    if (state_a != state_b) {
        reportFailure(__FILE__, __LINE__, "engines A and B did not converge after reconnect");
        return;
    }

    std::string biomarker_a;
    std::string biomarker_b;
    REQUIRE(runCommand(python, {helper, "biomarker", vault_a}, repo, &biomarker_a, &error));
    REQUIRE(runCommand(python, {helper, "biomarker", vault_b}, repo, &biomarker_b, &error));
    CHECK(biomarker_a.find("\"verified\": 1") != std::string::npos);
    CHECK(biomarker_b.find("\"verified\": 1") != std::string::npos);
    CHECK(biomarker_a.find("2.5") != std::string::npos);
    CHECK(biomarker_b.find("2.5") != std::string::npos);

    // ------------------------------------------------ device C joins by invite -

    std::vector<std::uint8_t> invite;
    REQUIRE(kindesk::sealEpochInvite(device_a.identity, device_c.identity.x25519PublicKey(),
                                     epoch_one, topic, invite, &error));
    EpochKey invited_key;
    std::string invited_topic;
    REQUIRE(kindesk::unsealEpochInvite(device_c.identity,
                                       device_a.identity.ed25519PublicKey(), invite, invited_key,
                                       invited_topic, &error));
    CHECK(invited_topic == topic);
    CHECK(invited_key.epoch == 1);
    REQUIRE(device_c.keyring.addEpochKey(std::move(invited_key)));
    // C is joining the same household, so it trusts every device that already
    // holds epoch 1 — otherwise A's catch-up frames signed by B would be
    // refused and C could never reach the household state.
    REQUIRE(device_c.trusted_peers.add(device_a.identity.publicPeer(), &error));
    REQUIRE(device_c.trusted_peers.add(device_b.identity.publicPeer(), &error));
    REQUIRE(device_a.trusted_peers.add(device_c.identity.publicPeer(), &error));

    SyncEngine sync_c(&supervisor_c, device_c.identity, device_c.trusted_peers,
                      device_c.keyring, 1, topic, device_c.store, storage, *transport_c);

    SyncStats join_local;
    SyncStats join_peer;
    if (!sync_a.reconcileWithPeer(sync_c, join_local, join_peer, error)) {
        reportFailure(__FILE__, __LINE__, "reconcile A<->C failed: " + error);
        return;
    }

    std::string state_c;
    REQUIRE(runCommand(python, {helper, "state", vault_c}, repo, &state_c, &error));
    CHECK(state_c == state_a);
    if (state_c != state_a) {
        reportFailure(__FILE__, __LINE__, "device C did not converge with device A");
        return;
    }

    // ------------------------------------- device removal + epoch rotation ---

    EpochKey epoch_two;
    REQUIRE(makeEpochKey(2, epoch_two));
    const std::array<std::uint8_t, 32> revoked_b = device_b.identity.ed25519PublicKey();
    REQUIRE(sync_a.rotateActiveEpoch(cloneEpochKey(epoch_two), &revoked_b, error));
    CHECK(sync_a.activeEpoch() == 2);
    // Revocation is epoch-scoped, not a hard erase: B stays in the roster so
    // its epoch-1 history still verifies, while anything it signs at epoch 2
    // is refused.
    CHECK(device_a.trusted_peers.contains(revoked_b));
    CHECK(!device_a.trusted_peers.isCurrentlyActive(revoked_b));
    CHECK(device_a.trusted_peers.isTrustedForEpoch(revoked_b, 1));
    CHECK(!device_a.trusted_peers.isTrustedForEpoch(revoked_b, 2));

    std::vector<std::uint8_t> invite_two;
    REQUIRE(kindesk::sealEpochInvite(device_a.identity, device_c.identity.x25519PublicKey(),
                                     epoch_two, topic, invite_two, &error));
    EpochKey invited_key_two;
    std::string invited_topic_two;
    REQUIRE(kindesk::unsealEpochInvite(device_c.identity,
                                       device_a.identity.ed25519PublicKey(), invite_two,
                                       invited_key_two, invited_topic_two, &error));
    CHECK(invited_topic_two == topic);
    CHECK(invited_key_two.epoch == 2);
    REQUIRE(sync_c.rotateActiveEpoch(std::move(invited_key_two), &revoked_b, error));
    CHECK(sync_c.activeEpoch() == 2);
    CHECK(!device_c.trusted_peers.isCurrentlyActive(revoked_b));
    CHECK(device_c.trusted_peers.isTrustedForEpoch(revoked_b, 1));
    CHECK(!device_c.trusted_peers.isTrustedForEpoch(revoked_b, 2));

    REQUIRE(runCommand(python, {helper, "emit_epoch2", vault_a}, repo, &output, &error));
    const std::size_t captured_before_epoch2 = bus.capturedMessages().size();
    SyncStats epoch2_stats;
    REQUIRE(sync_a.pullAndBroadcastLocalChanges(epoch2_stats, error));
    CHECK(epoch2_stats.broadcast > 0);
    REQUIRE(bus.capturedMessages().size() > captured_before_epoch2);

    const CapturedWireMessage& epoch2_frame = bus.capturedMessages().back();
    CHECK(epoch2_frame.sender_peer_id == "device-a");
    CHECK(epoch2_frame.wire_bytes.size() <= SyncEngine::kMaxDeliveryMessageBytes);

    // The removed device cannot open an epoch it was never given.
    {
        SignedSealedEvent rejected_signed;
        SecretBytes rejected_json;
        std::string reject_error;
        CHECK(!sync_b.verifyAndOpenWireFrame(epoch2_frame.wire_bytes, rejected_signed,
                                             rejected_json, reject_error));
        CHECK(!reject_error.empty());
        CHECK(rejected_json.empty());
    }

    SyncStats epoch2_local;
    SyncStats epoch2_peer;
    REQUIRE(sync_a.reconcileWithPeer(sync_c, epoch2_local, epoch2_peer, error));

    REQUIRE(runCommand(python, {helper, "state", vault_a}, repo, &state_a, &error));
    REQUIRE(runCommand(python, {helper, "state", vault_c}, repo, &state_c, &error));
    REQUIRE(runCommand(python, {helper, "state", vault_b}, repo, &state_b, &error));
    CHECK(state_c == state_a);
    CHECK(state_a.find(kCanaryEpoch2) != std::string::npos);
    CHECK(state_c.find(kCanaryEpoch2) != std::string::npos);
    CHECK(state_b.find(kCanaryEpoch2) == std::string::npos);

    // --------------------------- wire-level catch-up + post-rotation joiner --

    // The same reconciliation must also work purely over MessagingTransport
    // wire bytes — no peeking into another engine's index.
    const std::size_t captured_before_catchup = bus.capturedMessages().size();
    REQUIRE(sync_a.initiateCatchup(error));
    REQUIRE(bus.capturedMessages().size() > captured_before_catchup);
    bool saw_kdr1 = false;
    for (std::size_t i = captured_before_catchup; i < bus.capturedMessages().size(); ++i) {
        const CapturedWireMessage& frame = bus.capturedMessages()[i];
        if (frame.wire_bytes.size() >= 4 &&
            std::memcmp(frame.wire_bytes.data(), "KDR1", 4) == 0) {
            saw_kdr1 = true;
        }
    }
    CHECK(saw_kdr1);

    // Device D joins AFTER the epoch-2 rotation. It must receive the full
    // keyring and the full roster — B's revocation epoch included — or it could
    // never read B's epoch-1 history and would wrongly accept a forged epoch-2
    // frame from the removed device.
    SyntheticDevice device_d;
    REQUIRE(DeviceIdentity::generate(device_d.identity, &error));
    REQUIRE(device_a.trusted_peers.add(device_d.identity.publicPeer(), &error));
    REQUIRE(device_c.trusted_peers.add(device_d.identity.publicPeer(), &error));
    REQUIRE(device_d.store.open(scratch.path() + "/store-d", &error));
    std::unique_ptr<MessagingTransport> transport_d = bus.attachPeer("device-d");

    std::vector<std::uint8_t> keyring_invite;
    REQUIRE(kindesk::sealKeyringInvite(device_a.identity, device_d.identity.x25519PublicKey(),
                                       device_a.keyring, topic, device_a.trusted_peers,
                                       keyring_invite, &error));
    EpochKeyring joiner_keyring;
    TrustedPeerSet joiner_roster;
    std::string joiner_topic;
    REQUIRE(kindesk::unsealKeyringInvite(device_d.identity,
                                         device_a.identity.ed25519PublicKey(), keyring_invite,
                                         joiner_keyring, joiner_topic, joiner_roster, &error));
    CHECK(joiner_topic == topic);
    CHECK(joiner_keyring.find(1) != nullptr);
    CHECK(joiner_keyring.find(2) != nullptr);
    CHECK(joiner_roster.isTrustedForEpoch(revoked_b, 1));
    CHECK(!joiner_roster.isTrustedForEpoch(revoked_b, 2));
    CHECK(!joiner_roster.isCurrentlyActive(revoked_b));
    CHECK(joiner_roster.isCurrentlyActive(device_a.identity.ed25519PublicKey()));

    SyncEngine sync_d(&supervisor_d, device_d.identity, joiner_roster, joiner_keyring, 2, topic,
                      device_d.store, storage, *transport_d);
    REQUIRE(sync_d.initiateCatchup(error));

    std::string state_d;
    REQUIRE(runCommand(python, {helper, "state", vault_d}, repo, &state_d, &error));
    CHECK(state_d == state_a);
    if (state_d != state_a) {
        reportFailure(__FILE__, __LINE__, "late-joining device D did not converge with device A");
        return;
    }

    // ------------------------------------------------- no-plaintext egress ---

    const std::vector<std::string> canaries = {kCanaryPatient, kCanaryBiomarker, kCanaryNote,
                                               kCanaryEpoch2};
    CHECK(!bus.capturedMessages().empty());
    for (const CapturedWireMessage& captured : bus.capturedMessages()) {
        CHECK(captured.wire_bytes.size() <= SyncEngine::kMaxDeliveryMessageBytes);
        for (const std::string& canary : canaries) {
            CHECK(!containsBytes(captured.wire_bytes, canary));
        }
    }
    for (const std::string& canary : canaries) {
        CHECK(!directoryContains(storage_dir, canary));
        CHECK(!directoryContains(scratch.path() + "/store-a", canary));
        CHECK(!directoryContains(scratch.path() + "/store-b", canary));
        CHECK(!directoryContains(scratch.path() + "/store-c", canary));
        CHECK(!directoryContains(scratch.path() + "/store-d", canary));
    }
}

// ------------------------------------------- 4. wire-level RBSR catch-up ----

std::string paddedIndex(std::size_t value) {
    std::string digits = std::to_string(value);
    while (digits.size() < 6) {
        digits.insert(digits.begin(), '0');
    }
    return digits;
}

bool hasMagic(const std::vector<std::uint8_t>& wire, const char* magic) {
    return wire.size() >= 4 && std::memcmp(wire.data(), magic, 4) == 0;
}

/// A stable synthetic HLC that sorts by event id.
std::string hlcFor(const std::string& device, const std::string& event_id) {
    return "0001765000000000-000000-" + device + "-" + event_id;
}

/// M4: catch-up must run purely over `MessagingTransport` wire bytes.
///
/// Nothing here peeks into another engine's index: the two stores start
/// disjoint and only `initiateCatchup()` moves a frame.
void test_wire_rbsr_catchup_respects_150kb_and_zero_plaintext() {
    const std::string topic = syntheticTopicIdHex();
    TempDir scratch("/tmp/kd-rbsr-wire-XXXXXX");
    REQUIRE(!scratch.path().empty());

    std::string error;
    SyntheticDevice device_a;
    SyntheticDevice device_b;
    REQUIRE(DeviceIdentity::generate(device_a.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_b.identity, &error));
    REQUIRE(device_a.trusted_peers.add(device_b.identity.publicPeer(), &error));
    REQUIRE(device_b.trusted_peers.add(device_a.identity.publicPeer(), &error));

    EpochKey epoch_key;
    REQUIRE(makeEpochKey(1, epoch_key));
    REQUIRE(device_a.keyring.addEpochKey(cloneEpochKey(epoch_key)));
    REQUIRE(device_b.keyring.addEpochKey(cloneEpochKey(epoch_key)));

    REQUIRE(device_a.store.open(scratch.path() + "/store-a", &error));
    REQUIRE(device_b.store.open(scratch.path() + "/store-b", &error));

    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    InMemoryMessagingBus bus;
    std::unique_ptr<MessagingTransport> transport_a = bus.attachPeer("device-a");
    std::unique_ptr<MessagingTransport> transport_b = bus.attachPeer("device-b");

    SyncEngine engine_a(nullptr, device_a.identity, device_a.trusted_peers, device_a.keyring, 1,
                        topic, device_a.store, storage, *transport_a);
    SyncEngine engine_b(nullptr, device_b.identity, device_b.trusted_peers, device_b.keyring, 1,
                        topic, device_b.store, storage, *transport_b);

    const std::vector<std::string> canaries = {kCanaryPatient, kCanaryBiomarker, kCanaryNote};

    // Seal straight into each index WITHOUT publishing, so the only thing that
    // can move these frames is the wire-level RBSR exchange.
    const auto seed_store = [&](SyncEngine& engine, SealedEventStore& store,
                                const std::string& device, std::size_t first, std::size_t last) {
        for (std::size_t i = first; i < last; ++i) {
            const std::string event_id = device + "-evt-" + paddedIndex(i);
            const std::string hlc = "0001765000000000-" + paddedIndex(i) + "-" + device;
            const std::string json = buildEventJson(event_id, hlc, 2048u, canaries);
            if (json.empty()) {
                return false;
            }
            SignedSealedEvent signed_ev;
            std::vector<std::uint8_t> wire;
            bool offloaded = false;
            std::string seal_error;
            if (!engine.sealAndSignEventJson(event_id, hlc, json, signed_ev, wire, &offloaded,
                                             seal_error)) {
                return false;
            }
            std::string put_error;
            if (!store.put(signed_ev, &put_error)) {
                return false;
            }
        }
        return true;
    };
    REQUIRE(seed_store(engine_a, device_a.store, "a", 0, 40));
    REQUIRE(seed_store(engine_b, device_b.store, "b", 0, 40));
    CHECK(device_a.store.size() == 40);
    CHECK(device_b.store.size() == 40);
    CHECK(bus.capturedMessages().empty());

    REQUIRE(engine_a.initiateCatchup(error));

    for (std::size_t i = 0; i < 40; ++i) {
        CHECK(device_b.store.hasEventId("a-evt-" + paddedIndex(i)));
        CHECK(device_a.store.hasEventId("b-evt-" + paddedIndex(i)));
    }
    CHECK(device_a.store.size() == 80);
    CHECK(device_b.store.size() == 80);

    std::size_t kdr1_frames = 0;
    std::size_t kdw1_frames = 0;
    for (const CapturedWireMessage& captured : bus.capturedMessages()) {
        CHECK(captured.wire_bytes.size() <= SyncEngine::kMaxDeliveryMessageBytes);
        CHECK(captured.topic_hex == topic);
        if (hasMagic(captured.wire_bytes, "KDR1")) {
            ++kdr1_frames;
        }
        if (hasMagic(captured.wire_bytes, "KDW1")) {
            ++kdw1_frames;
        }
        for (const std::string& canary : canaries) {
            CHECK(!containsBytes(captured.wire_bytes, canary));
            CHECK(captured.topic_hex.find(canary) == std::string::npos);
        }
    }
    CHECK(kdr1_frames > 0);
    CHECK(kdw1_frames > 0);
    for (const std::string& canary : canaries) {
        CHECK(!directoryContains(scratch.path() + "/storage", canary));
        CHECK(!directoryContains(scratch.path() + "/store-a", canary));
        CHECK(!directoryContains(scratch.path() + "/store-b", canary));
    }
}

// A device that was on the network before it was paired has already seen every
// stored frame, and the bearers drop bytes they have seen. Each catch-up answer
// must therefore be new bytes, except for a peer that predates `KDW1`.
void test_catchup_answers_are_never_byte_identical() {
    const std::string topic = syntheticTopicIdHex();
    TempDir scratch("/tmp/kd-resend-XXXXXX");
    REQUIRE(!scratch.path().empty());
    std::string error;
    SyntheticDevice device_a;
    SyntheticDevice device_b;
    REQUIRE(DeviceIdentity::generate(device_a.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_b.identity, &error));
    REQUIRE(device_a.trusted_peers.add(device_b.identity.publicPeer(), &error));
    REQUIRE(device_b.trusted_peers.add(device_a.identity.publicPeer(), &error));
    EpochKey epoch_key;
    REQUIRE(makeEpochKey(1, epoch_key));
    REQUIRE(device_a.keyring.addEpochKey(cloneEpochKey(epoch_key)));
    REQUIRE(device_b.keyring.addEpochKey(cloneEpochKey(epoch_key)));
    REQUIRE(device_a.store.open(scratch.path() + "/store-a", &error));
    REQUIRE(device_b.store.open(scratch.path() + "/store-b", &error));
    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    InMemoryMessagingBus bus;
    std::unique_ptr<MessagingTransport> transport_a = bus.attachPeer("device-a");
    std::unique_ptr<MessagingTransport> transport_b = bus.attachPeer("device-b");
    SyncEngine engine_a(nullptr, device_a.identity, device_a.trusted_peers, device_a.keyring, 1,
                        topic, device_a.store, storage, *transport_a);

    // Twenty events: more than one leaf, sent once while B is not paired yet.
    std::set<std::string> seen;
    const auto text = [](const std::vector<std::uint8_t>& wire) {
        return std::string(wire.begin(), wire.end());
    };
    for (std::size_t i = 0; i < 20; ++i) {
        const std::string id = "a-evt-" + paddedIndex(i);
        const std::string hlc = "0001765000000000-" + paddedIndex(i) + "-a";
        SignedSealedEvent signed_ev;
        std::vector<std::uint8_t> wire;
        bool offloaded = false;
        REQUIRE(engine_a.sealAndSignEventJson(id, hlc, buildEventJson(id, hlc, 512u, {}), signed_ev,
                                              wire, &offloaded, error));
        REQUIRE(device_a.store.put(signed_ev, &error));
        REQUIRE(transport_a->publish(topic, wire, error));
        seen.insert(text(wire));
    }

    SyncEngine engine_b(nullptr, device_b.identity, device_b.trusted_peers, device_b.keyring, 1,
                        topic, device_b.store, storage, *transport_b);
    CHECK(device_b.store.size() == 0);
    const std::size_t before = bus.capturedMessages().size();
    REQUIRE(engine_b.initiateCatchup(error));
    CHECK(device_b.store.size() == 20);
    for (std::size_t i = before; i < bus.capturedMessages().size(); ++i) {
        CHECK(seen.insert(text(bus.capturedMessages()[i].wire_bytes)).second);
    }

    // The same question from both generations of peer.
    const auto answer = [&](std::uint32_t seq) {
        kindesk::RbsrMessage ask;
        ask.type = kindesk::RbsrMessageType::NeedIds;
        ask.event_ids = {"a-evt-" + paddedIndex(0)};
        ask.timestamp_ms = static_cast<std::uint64_t>(
            std::chrono::duration_cast<std::chrono::milliseconds>(
                std::chrono::system_clock::now().time_since_epoch())
                .count());
        ask.seq = seq;
        std::vector<std::uint8_t> wire;
        SyncStats stats;
        CHECK(kindesk::encodeRbsrMessage(device_b.identity, topic, ask, wire, &error));
        CHECK(engine_a.handleIncomingRbsrFrame(wire, &stats, error));
        return bus.capturedMessages().back().wire_bytes;
    };
    const std::vector<std::uint8_t> old_peer = answer(7);
    CHECK(hasMagic(old_peer, "KDS1"));
    CHECK(seen.count(text(old_peer)) == 1);
    const std::vector<std::uint8_t> new_peer = answer(8 | kindesk::kRbsrFreshResendFlag);
    CHECK(hasMagic(new_peer, "KDW1"));
    CHECK(seen.count(text(new_peer)) == 0);
}

// --------------------------------- 5. post-rotation joiner (B1 + KDP2) -----

void test_post_rotation_joiner_catches_up_on_historical_and_new_epochs() {
    const std::string topic = syntheticTopicIdHex();
    TempDir scratch("/tmp/kd-rotation-joiner-XXXXXX");
    REQUIRE(!scratch.path().empty());

    std::string error;
    SyntheticDevice device_a;
    SyntheticDevice device_b;
    SyntheticDevice device_d;
    REQUIRE(DeviceIdentity::generate(device_a.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_b.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_d.identity, &error));
    REQUIRE(device_a.trusted_peers.add(device_b.identity.publicPeer(), &error));
    REQUIRE(device_b.trusted_peers.add(device_a.identity.publicPeer(), &error));

    EpochKey epoch_one;
    REQUIRE(makeEpochKey(1, epoch_one));
    REQUIRE(device_a.keyring.addEpochKey(cloneEpochKey(epoch_one)));
    REQUIRE(device_b.keyring.addEpochKey(cloneEpochKey(epoch_one)));

    REQUIRE(device_a.store.open(scratch.path() + "/store-a", &error));
    REQUIRE(device_b.store.open(scratch.path() + "/store-b", &error));
    REQUIRE(device_d.store.open(scratch.path() + "/store-d", &error));

    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    InMemoryMessagingBus bus;
    std::unique_ptr<MessagingTransport> transport_a = bus.attachPeer("device-a");
    std::unique_ptr<MessagingTransport> transport_b = bus.attachPeer("device-b");
    std::unique_ptr<MessagingTransport> transport_d = bus.attachPeer("device-d");

    SyncEngine engine_a(nullptr, device_a.identity, device_a.trusted_peers, device_a.keyring, 1,
                        topic, device_a.store, storage, *transport_a);
    SyncEngine engine_b(nullptr, device_b.identity, device_b.trusted_peers, device_b.keyring, 1,
                        topic, device_b.store, storage, *transport_b);

    const auto seal_publish = [&](SyncEngine& engine, SealedEventStore& store,
                                  MessagingTransport& transport, const std::string& event_id,
                                  const std::string& device,
                                  std::vector<std::uint8_t>& wire_out) {
        const std::string hlc = hlcFor(device, event_id);
        const std::string json = buildEventJson(event_id, hlc, 1024u, {});
        if (json.empty()) {
            return false;
        }
        SignedSealedEvent signed_ev;
        bool offloaded = false;
        std::string seal_error;
        if (!engine.sealAndSignEventJson(event_id, hlc, json, signed_ev, wire_out, &offloaded,
                                         seal_error)) {
            return false;
        }
        std::string put_error;
        if (!store.put(signed_ev, &put_error)) {
            return false;
        }
        std::string publish_error;
        return transport.publish(topic, wire_out, publish_error);
    };

    // --- epoch 1: A and B exchange one event each -------------------------
    const std::string a1_id = "a-epoch1-0001";
    const std::string b1_id = "b-epoch1-0001";
    std::vector<std::uint8_t> a1_wire;
    std::vector<std::uint8_t> b1_wire;
    REQUIRE(seal_publish(engine_a, device_a.store, *transport_a, a1_id, "device-a", a1_wire));
    REQUIRE(seal_publish(engine_b, device_b.store, *transport_b, b1_id, "device-b", b1_wire));
    CHECK(device_a.store.hasEventId(b1_id));
    CHECK(device_b.store.hasEventId(a1_id));

    // --- B is removed and the household rotates to epoch 2 ---------------
    EpochKey epoch_two;
    REQUIRE(makeEpochKey(2, epoch_two));
    const std::array<std::uint8_t, 32> revoked_b = device_b.identity.ed25519PublicKey();
    REQUIRE(engine_a.rotateActiveEpoch(cloneEpochKey(epoch_two), &revoked_b, error));
    CHECK(engine_a.activeEpoch() == 2);
    // Epoch-scoped revocation: B's epoch-1 history still verifies.
    CHECK(device_a.trusted_peers.contains(revoked_b));
    CHECK(!device_a.trusted_peers.isCurrentlyActive(revoked_b));
    CHECK(device_a.trusted_peers.isTrustedForEpoch(revoked_b, 1));
    CHECK(!device_a.trusted_peers.isTrustedForEpoch(revoked_b, 2));

    const std::string a2_id = "a-epoch2-0001";
    std::vector<std::uint8_t> a2_wire;
    REQUIRE(seal_publish(engine_a, device_a.store, *transport_a, a2_id, "device-a", a2_wire));
    // The removed device was never given epoch 2, so it cannot open the frame.
    CHECK(!device_b.store.hasEventId(a2_id));
    {
        SignedSealedEvent opened;
        SecretBytes json;
        std::string open_error;
        CHECK(!engine_b.verifyAndOpenWireFrame(a2_wire, opened, json, open_error));
        CHECK(!open_error.empty());
    }

    // --- D joins late, through a full-keyring invite ----------------------
    REQUIRE(device_a.trusted_peers.add(device_d.identity.publicPeer(), &error));
    std::vector<std::uint8_t> invite;
    REQUIRE(kindesk::sealKeyringInvite(device_a.identity, device_d.identity.x25519PublicKey(),
                                       device_a.keyring, topic, device_a.trusted_peers, invite,
                                       &error));
    EpochKeyring joiner_keyring;
    TrustedPeerSet joiner_roster;
    std::string joiner_topic;
    REQUIRE(kindesk::unsealKeyringInvite(device_d.identity,
                                         device_a.identity.ed25519PublicKey(), invite,
                                         joiner_keyring, joiner_topic, joiner_roster, &error));
    CHECK(joiner_topic == topic);
    REQUIRE(joiner_keyring.find(1) != nullptr);
    REQUIRE(joiner_keyring.find(2) != nullptr);
    CHECK(joiner_roster.isTrustedForEpoch(revoked_b, 1));
    CHECK(!joiner_roster.isTrustedForEpoch(revoked_b, 2));
    CHECK(!joiner_roster.isCurrentlyActive(revoked_b));
    // The inviter always lists itself, or the joiner could not verify a single
    // frame from the device that invited it.
    CHECK(joiner_roster.isCurrentlyActive(device_a.identity.ed25519PublicKey()));

    SyncEngine engine_d(nullptr, device_d.identity, joiner_roster, joiner_keyring, 2, topic,
                        device_d.store, storage, *transport_d);
    REQUIRE(engine_d.initiateCatchup(error));

    // D reads BOTH B's pre-removal epoch-1 event AND A's epoch-2 event.
    CHECK(device_d.store.hasEventId(a1_id));
    CHECK(device_d.store.hasEventId(b1_id));
    CHECK(device_d.store.hasEventId(a2_id));

    // A compromised B that somehow obtained the epoch-2 key still cannot forge
    // a frame D will accept.
    REQUIRE(device_b.keyring.addEpochKey(cloneEpochKey(epoch_two)));
    {
        kindesk::SubKey subkey;
        REQUIRE(kindesk::deriveSyncSubKey(epoch_two, subkey, &error));
        const std::string forged_id = "b-forged-epoch2";
        const std::string forged_hlc = hlcFor("device-b", forged_id);
        const std::string forged_json = buildEventJson(forged_id, forged_hlc, 1024u, {});
        REQUIRE(!forged_json.empty());
        std::vector<std::uint8_t> sealed;
        REQUIRE(kindesk::sealEnvelope(subkey, kindesk::EnvelopeKind::SyncEvent,
                                      bytesOf(forged_json), 4096u,
                                      "kindesk:sync:event:" + topic + ":" + forged_id + ":" +
                                          forged_hlc,
                                      sealed, &error));
        std::vector<std::uint8_t> forged_wire;
        REQUIRE(kindesk::encodeSignedEvent(device_b.identity, topic, forged_id, forged_hlc,
                                           sealed, forged_wire, &error));
        SignedSealedEvent decoded;
        std::string decode_error;
        CHECK(!kindesk::decodeAndVerifySignedEvent(topic, joiner_roster, forged_wire, decoded,
                                                   &decode_error));
        SignedSealedEvent opened;
        SecretBytes json;
        std::string open_error;
        CHECK(!engine_d.verifyAndOpenWireFrame(forged_wire, opened, json, open_error));
        CHECK(!device_d.store.hasEventId(forged_id));
    }

    for (const CapturedWireMessage& captured : bus.capturedMessages()) {
        CHECK(captured.wire_bytes.size() <= SyncEngine::kMaxDeliveryMessageBytes);
    }
}

// ------------------------- 6. hard-delete compaction vs a stale peer (M1) --

void test_hard_delete_compaction_prevents_stale_peer_resurrection() {
    const std::string python = resolveConfigured("KINDESK_PYTHON_BIN", KINDESK_PYTHON_BIN);
    const std::string repo = resolveConfigured("KINDESK_REPO_ROOT", KINDESK_REPO_ROOT);
    if (python.empty() || repo.empty()) {
        reportFailure(__FILE__, __LINE__,
                      "KINDESK_PYTHON_BIN / KINDESK_REPO_ROOT are unset; configure them with "
                      "-DKINDESK_PYTHON_BIN=... -DKINDESK_REPO_ROOT=...");
        return;
    }

    TempDir scratch("/tmp/kd-hard-delete-XXXXXX");
    REQUIRE(!scratch.path().empty());
    const std::string vault_a = scratch.path() + "/vault-a";
    const std::string storage_dir = scratch.path() + "/storage";
    const std::string scripts_dir = scratch.path() + "/scripts";
    ::mkdir(scripts_dir.c_str(), 0700);
    const std::string helper = scripts_dir + "/sync_helper.py";
    REQUIRE(writePrivateFile(helper, bytesOf(kSyncHelperScript)));

    std::string error;
    std::string output;
    REQUIRE(runCommand(python, {"-c", "import backend"}, repo, &output, &error));

    std::uint16_t port_a = 0;
    REQUIRE(pickFreeLoopbackPort(&port_a));

    kindesk::EngineConfig config_a;
    config_a.python_executable = python;
    config_a.working_dir = repo;
    config_a.data_dir = vault_a;
    config_a.uds_path = vault_a + "/run/control.sock";
    config_a.port = port_a;
    config_a.auth_passphrase = kSyntheticPassphrase;
    config_a.startup_timeout_ms = 60000;
    config_a.shutdown_timeout_ms = 20000;

    kindesk::EngineSupervisor supervisor_a(config_a);
    struct SupervisorGuard {
        kindesk::EngineSupervisor& a;
        ~SupervisorGuard() { a.stop(); }
    } guard{supervisor_a};

    if (!supervisor_a.start(error)) {
        reportFailure(__FILE__, __LINE__, "engine failed to start: " + error);
        return;
    }

    REQUIRE(runCommand(python, {helper, "seed", vault_a}, repo, &output, &error));

    const std::string topic = syntheticTopicIdHex();
    EpochKey epoch_one;
    REQUIRE(makeEpochKey(1, epoch_one));

    SyntheticDevice device_a;
    SyntheticDevice device_b;
    REQUIRE(DeviceIdentity::generate(device_a.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_b.identity, &error));
    REQUIRE(device_a.trusted_peers.add(device_b.identity.publicPeer(), &error));
    REQUIRE(device_b.trusted_peers.add(device_a.identity.publicPeer(), &error));
    REQUIRE(device_a.keyring.addEpochKey(cloneEpochKey(epoch_one)));
    REQUIRE(device_b.keyring.addEpochKey(cloneEpochKey(epoch_one)));
    REQUIRE(device_a.store.open(scratch.path() + "/store-a", &error));
    REQUIRE(device_b.store.open(scratch.path() + "/store-b", &error));

    LocalDirStorageAdapter storage(storage_dir);
    InMemoryMessagingBus bus;
    std::unique_ptr<MessagingTransport> transport_a = bus.attachPeer("device-a");
    std::unique_ptr<MessagingTransport> transport_b = bus.attachPeer("device-b");

    SyncEngine sync_a(&supervisor_a, device_a.identity, device_a.trusted_peers, device_a.keyring,
                      1, topic, device_a.store, storage, *transport_a);

    std::string genesis_response;
    REQUIRE(supervisor_a.triggerSyncGenesis(genesis_response, error));
    SyncStats genesis_stats;
    REQUIRE(sync_a.pullAndBroadcastLocalChanges(genesis_stats, error));
    REQUIRE(!device_a.store.keysInRange(nullptr, nullptr).empty());

    // Snapshot every pre-delete sealed frame — this is exactly what a stale
    // offline peer still holds.
    std::vector<std::vector<std::uint8_t>> stale_frames;
    std::vector<std::string> stale_ids;
    for (const kindesk::RbsrKey& key : device_a.store.keysInRange(nullptr, nullptr)) {
        const SignedSealedEvent* ev = device_a.store.findByEventId(key.event_id);
        REQUIRE(ev != nullptr);
        std::vector<std::uint8_t> wire;
        REQUIRE(kindesk::buildSignedEventWire(*ev, wire, &error));
        stale_frames.push_back(std::move(wire));
        stale_ids.push_back(key.event_id);
    }
    REQUIRE(!stale_frames.empty());

    bus.setPeerOnline("device-b", false);
    SyncEngine sync_b(nullptr, device_b.identity, device_b.trusted_peers, device_b.keyring, 1,
                      topic, device_b.store, storage, *transport_b);
    for (const std::vector<std::uint8_t>& wire : stale_frames) {
        SignedSealedEvent ev;
        REQUIRE(kindesk::parseSignedEventWire(wire, ev, &error));
        REQUIRE(device_b.store.put(ev, &error));
    }
    (void)sync_b;

    // A hard-deletes the member and compacts its sealed index over
    // `GET /sync/event-ids`.
    REQUIRE(runCommand(python, {helper, "hard_delete_member", vault_a}, repo, &output, &error));
    SyncStats delete_stats;
    REQUIRE(sync_a.pullAndBroadcastLocalChanges(delete_stats, error));
    CHECK(delete_stats.compacted > 0);

    std::size_t purged = 0;
    for (const std::string& id : stale_ids) {
        if (device_a.store.isPurged(id)) {
            ++purged;
        }
    }
    CHECK(purged == stale_ids.size());

    // The stale peer reconnects and replays everything it still holds.
    bus.setPeerOnline("device-b", true);
    for (const std::string& id : stale_ids) {
        const SignedSealedEvent* ev = device_b.store.findByEventId(id);
        REQUIRE(ev != nullptr);
        std::vector<std::uint8_t> wire;
        REQUIRE(kindesk::buildSignedEventWire(*ev, wire, &error));
        std::string publish_error;
        transport_b->publish(topic, wire, publish_error);
    }

    // Nothing came back: A's index never re-stored a purged frame, so RBSR can
    // never serve it to anyone again.
    std::size_t resurrected = 0;
    for (const std::string& id : stale_ids) {
        if (device_a.store.hasEventId(id)) {
            ++resurrected;
        }
    }
    CHECK(resurrected == 0);

    // ...and the engine's own log never took the events back either.
    std::string live_ids;
    REQUIRE(runCommand(python, {helper, "event_ids", vault_a}, repo, &live_ids, &error));
    for (const std::string& id : stale_ids) {
        CHECK(live_ids.find(id) == std::string::npos);
    }
}

// ------------- 7. revoked peer cannot forge new epoch-1 frames (N-B1) -------

void test_revoked_peer_cannot_forge_new_epoch1_events_after_removal() {
    const std::string topic = syntheticTopicIdHex();
    TempDir scratch("/tmp/kd-revoked-forge-XXXXXX");
    REQUIRE(!scratch.path().empty());

    std::string error;
    SyntheticDevice device_a;
    SyntheticDevice device_b;
    SyntheticDevice device_c;
    SyntheticDevice device_d;
    REQUIRE(DeviceIdentity::generate(device_a.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_b.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_c.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_d.identity, &error));
    REQUIRE(device_a.trusted_peers.add(device_b.identity.publicPeer(), &error));
    REQUIRE(device_a.trusted_peers.add(device_c.identity.publicPeer(), &error));
    REQUIRE(device_b.trusted_peers.add(device_a.identity.publicPeer(), &error));
    REQUIRE(device_c.trusted_peers.add(device_a.identity.publicPeer(), &error));
    REQUIRE(device_c.trusted_peers.add(device_b.identity.publicPeer(), &error));

    EpochKey epoch_one;
    REQUIRE(makeEpochKey(1, epoch_one));
    REQUIRE(device_a.keyring.addEpochKey(cloneEpochKey(epoch_one)));
    REQUIRE(device_b.keyring.addEpochKey(cloneEpochKey(epoch_one)));
    REQUIRE(device_c.keyring.addEpochKey(cloneEpochKey(epoch_one)));

    REQUIRE(device_a.store.open(scratch.path() + "/store-a", &error));
    REQUIRE(device_b.store.open(scratch.path() + "/store-b", &error));
    REQUIRE(device_c.store.open(scratch.path() + "/store-c", &error));
    REQUIRE(device_d.store.open(scratch.path() + "/store-d", &error));

    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    InMemoryMessagingBus bus;
    std::unique_ptr<MessagingTransport> transport_a = bus.attachPeer("device-a");
    std::unique_ptr<MessagingTransport> transport_b = bus.attachPeer("device-b");
    std::unique_ptr<MessagingTransport> transport_c = bus.attachPeer("device-c");
    std::unique_ptr<MessagingTransport> transport_d = bus.attachPeer("device-d");

    SyncEngine engine_a(nullptr, device_a.identity, device_a.trusted_peers, device_a.keyring, 1,
                        topic, device_a.store, storage, *transport_a);
    SyncEngine engine_b(nullptr, device_b.identity, device_b.trusted_peers, device_b.keyring, 1,
                        topic, device_b.store, storage, *transport_b);
    SyncEngine engine_c(nullptr, device_c.identity, device_c.trusted_peers, device_c.keyring, 1,
                        topic, device_c.store, storage, *transport_c);

    const auto seal_publish = [&](SyncEngine& engine, SealedEventStore& store,
                                  MessagingTransport& transport, const std::string& event_id,
                                  const std::string& device,
                                  std::vector<std::uint8_t>& wire_out) {
        const std::string hlc = hlcFor(device, event_id);
        const std::string json = buildEventJson(event_id, hlc, 1024u, {});
        if (json.empty()) {
            return false;
        }
        SignedSealedEvent signed_ev;
        bool offloaded = false;
        std::string seal_error;
        if (!engine.sealAndSignEventJson(event_id, hlc, json, signed_ev, wire_out, &offloaded,
                                         seal_error)) {
            return false;
        }
        std::string put_error;
        if (!store.put(signed_ev, &put_error)) {
            return false;
        }
        std::string publish_error;
        return transport.publish(topic, wire_out, publish_error);
    };

    // --- B is a full member and writes genuine epoch-1 history ---------------
    const std::string genuine_id = "b-epoch1-genuine-0001";
    std::vector<std::uint8_t> genuine_wire;
    REQUIRE(seal_publish(engine_b, device_b.store, *transport_b, genuine_id, "device-b",
                         genuine_wire));
    CHECK(device_a.store.hasEventId(genuine_id));
    CHECK(device_c.store.hasEventId(genuine_id));

    // --- C goes offline; A rotates to epoch 2 and revokes B -----------------
    bus.setPeerOnline("device-c", false);
    EpochKey epoch_two;
    REQUIRE(makeEpochKey(2, epoch_two));
    const std::array<std::uint8_t, 32> revoked_b = device_b.identity.ed25519PublicKey();
    REQUIRE(engine_a.rotateActiveEpoch(cloneEpochKey(epoch_two), &revoked_b, error));
    CHECK(engine_a.activeEpoch() == 2);
    CHECK(!device_a.trusted_peers.isCurrentlyActive(revoked_b));

    // --- the offline peer C learns BOTH the new epoch and the revocation ----
    std::vector<std::uint8_t> invite_c;
    REQUIRE(kindesk::sealKeyringInvite(device_a.identity, device_c.identity.x25519PublicKey(),
                                       device_a.keyring, topic, device_a.trusted_peers, invite_c,
                                       &error));
    {
        std::string invited_topic;
        REQUIRE(kindesk::unsealKeyringInvite(device_c.identity,
                                             device_a.identity.ed25519PublicKey(), invite_c,
                                             device_c.keyring, invited_topic,
                                             device_c.trusted_peers, &error));
        CHECK(invited_topic == topic);
        CHECK(device_c.keyring.find(2) != nullptr);
        CHECK(!device_c.trusted_peers.isCurrentlyActive(revoked_b));
    }
    bus.setPeerOnline("device-c", true);

    // --- a late joiner D receives the same state through KDP2 ---------------
    TrustedPeerSet joiner_roster;
    EpochKeyring joiner_keyring;
    std::vector<std::uint8_t> invite_d;
    REQUIRE(kindesk::sealKeyringInvite(device_a.identity, device_d.identity.x25519PublicKey(),
                                       device_a.keyring, topic, device_a.trusted_peers, invite_d,
                                       &error));
    {
        std::string joiner_topic;
        REQUIRE(kindesk::unsealKeyringInvite(device_d.identity,
                                             device_a.identity.ed25519PublicKey(), invite_d,
                                             joiner_keyring, joiner_topic, joiner_roster,
                                             &error));
        CHECK(joiner_topic == topic);
        CHECK(joiner_keyring.find(1) != nullptr);
        CHECK(joiner_keyring.find(2) != nullptr);
        CHECK(!joiner_roster.isCurrentlyActive(revoked_b));
    }
    SyncEngine engine_d(nullptr, device_d.identity, joiner_roster, joiner_keyring, 2, topic,
                        device_d.store, storage, *transport_d);

    // --- the removed device seals a BRAND-NEW epoch-1 frame ------------------
    const std::string forged_id = "b-epoch1-forged-after-removal";
    std::vector<std::uint8_t> forged_wire;
    REQUIRE(seal_publish(engine_b, device_b.store, *transport_b, forged_id, "device-b",
                         forged_wire));
    CHECK(!device_a.store.hasEventId(forged_id));
    CHECK(!device_c.store.hasEventId(forged_id));
    CHECK(!device_d.store.hasEventId(forged_id));
    for (SyncEngine* engine : {&engine_a, &engine_c, &engine_d}) {
        SignedSealedEvent opened;
        SecretBytes json;
        std::string open_error;
        CHECK(!engine->verifyAndOpenWireFrame(forged_wire, opened, json, open_error));
        CHECK(!open_error.empty());
    }

    // --- ...and tries to mutate an existing epoch-1 frame -------------------
    {
        const std::string mutated_id = genuine_id;
        const std::string mutated_hlc = hlcFor("device-b", "mutated");
        const std::string mutated_json = buildEventJson(mutated_id, mutated_hlc, 1024u, {});
        REQUIRE(!mutated_json.empty());
        SignedSealedEvent signed_ev;
        std::vector<std::uint8_t> mutated_wire;
        bool offloaded = false;
        std::string seal_error;
        REQUIRE(engine_b.sealAndSignEventJson(mutated_id, mutated_hlc, mutated_json, signed_ev,
                                              mutated_wire, &offloaded, seal_error));
        std::string publish_error;
        transport_b->publish(topic, mutated_wire, publish_error);
        CHECK(!device_a.store.hasEventId(mutated_id + "-mutated"));
        for (SyncEngine* engine : {&engine_a, &engine_c, &engine_d}) {
            SignedSealedEvent opened;
            SecretBytes json;
            std::string open_error;
            CHECK(!engine->verifyAndOpenWireFrame(mutated_wire, opened, json, open_error));
        }
    }

    // --- B's genuine pre-removal history is still accepted by the joiner ----
    {
        std::string publish_error;
        transport_b->publish(topic, genuine_wire, publish_error);
        CHECK(device_d.store.hasEventId(genuine_id));
        SignedSealedEvent opened;
        SecretBytes json;
        REQUIRE(engine_d.verifyAndOpenWireFrame(genuine_wire, opened, json, error));
        CHECK(opened.event_id == genuine_id);
    }

    for (const CapturedWireMessage& captured : bus.capturedMessages()) {
        CHECK(captured.wire_bytes.size() <= SyncEngine::kMaxDeliveryMessageBytes);
    }
}

// ------------------ 8. KDR1 replay cache + per-signer rate limit (N-M2) ----

std::size_t countMessagesFrom(const InMemoryMessagingBus& bus, const std::string& peer_id) {
    std::size_t count = 0;
    for (const CapturedWireMessage& captured : bus.capturedMessages()) {
        if (captured.sender_peer_id == peer_id) {
            ++count;
        }
    }
    return count;
}

std::uint64_t wallClockMs() {
    return static_cast<std::uint64_t>(std::chrono::duration_cast<std::chrono::milliseconds>(
                                         std::chrono::system_clock::now().time_since_epoch())
                                         .count());
}

void test_kdr1_replay_cache_and_rate_limit_block_amplification() {
    const std::string topic = syntheticTopicIdHex();
    TempDir scratch("/tmp/kd-rbsr-replay-XXXXXX");
    REQUIRE(!scratch.path().empty());

    std::string error;
    SyntheticDevice device_a;
    SyntheticDevice device_d;
    REQUIRE(DeviceIdentity::generate(device_a.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_d.identity, &error));
    REQUIRE(device_a.trusted_peers.add(device_d.identity.publicPeer(), &error));
    REQUIRE(device_d.trusted_peers.add(device_a.identity.publicPeer(), &error));

    EpochKey epoch_one;
    REQUIRE(makeEpochKey(1, epoch_one));
    REQUIRE(device_a.keyring.addEpochKey(cloneEpochKey(epoch_one)));
    REQUIRE(device_d.keyring.addEpochKey(cloneEpochKey(epoch_one)));
    REQUIRE(device_a.store.open(scratch.path() + "/store-a", &error));
    REQUIRE(device_d.store.open(scratch.path() + "/store-d", &error));

    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    InMemoryMessagingBus bus;
    std::unique_ptr<MessagingTransport> transport_a = bus.attachPeer("device-a");
    std::unique_ptr<MessagingTransport> transport_d = bus.attachPeer("device-d");

    SyncEngine engine_a(nullptr, device_a.identity, device_a.trusted_peers, device_a.keyring, 1,
                        topic, device_a.store, storage, *transport_a);
    SyncEngine engine_d(nullptr, device_d.identity, device_d.trusted_peers, device_d.keyring, 1,
                        topic, device_d.store, storage, *transport_d);

    // A holds events D does not, so a range request always produces replies.
    for (std::size_t i = 0; i < 8; ++i) {
        const std::string event_id = "a-evt-" + paddedIndex(i);
        const std::string hlc = "0001765000000000-" + paddedIndex(i) + "-device-a";
        const std::string json = buildEventJson(event_id, hlc, 1024u, {});
        REQUIRE(!json.empty());
        SignedSealedEvent signed_ev;
        std::vector<std::uint8_t> wire;
        bool offloaded = false;
        REQUIRE(engine_a.sealAndSignEventJson(event_id, hlc, json, signed_ev, wire, &offloaded,
                                              error));
        REQUIRE(device_a.store.put(signed_ev, &error));
    }

    // --- D drives a catch-up; capture every KDR1 frame it puts on the wire ---
    REQUIRE(engine_d.initiateCatchup(error));
    std::vector<std::vector<std::uint8_t>> d_frames;
    for (const CapturedWireMessage& captured : bus.capturedMessages()) {
        if (captured.sender_peer_id == "device-d" && hasMagic(captured.wire_bytes, "KDR1")) {
            d_frames.push_back(captured.wire_bytes);
        }
    }
    REQUIRE(!d_frames.empty());

    // --- replaying them 3x must publish nothing at all -----------------------
    const std::size_t a_replies_before = countMessagesFrom(bus, "device-a");
    for (int round = 0; round < 3; ++round) {
        for (const std::vector<std::uint8_t>& frame : d_frames) {
            std::string publish_error;
            transport_d->publish(topic, frame, publish_error);
        }
    }
    CHECK(countMessagesFrom(bus, "device-a") == a_replies_before);

    // --- a frame signed outside the skew window is refused -------------------
    {
        kindesk::RbsrMessage stale;
        stale.type = kindesk::RbsrMessageType::RangeReq;
        stale.timestamp_ms = wallClockMs() - 10u * 60u * 1000u;
        std::vector<std::uint8_t> wire;
        REQUIRE(kindesk::encodeRbsrMessage(device_d.identity, topic, stale, wire, &error));
        SyncStats stats;
        std::string stale_error;
        const std::size_t before = countMessagesFrom(bus, "device-a");
        CHECK(!engine_a.handleIncomingRbsrFrame(wire, &stats, stale_error));
        CHECK(stats.rejected == 1);
        CHECK(countMessagesFrom(bus, "device-a") == before);
    }

    // --- a per-signer flood is capped ---------------------------------------
    engine_a.setMaxRbsrRepliesPerWindow(3);
    {
        const std::size_t before = countMessagesFrom(bus, "device-a");
        SyncStats stats;
        std::string flood_error;
        for (std::uint32_t i = 0; i < 12; ++i) {
            kindesk::RbsrMessage probe;
            probe.type = kindesk::RbsrMessageType::RangeReq;
            probe.session_id.fill(0);
            probe.session_id[0] = static_cast<std::uint8_t>(i + 1);
            probe.seq = 5000 + i;
            probe.timestamp_ms = wallClockMs();
            std::vector<std::uint8_t> wire;
            REQUIRE(kindesk::encodeRbsrMessage(device_d.identity, topic, probe, wire, &error));
            engine_a.handleIncomingRbsrFrame(wire, &stats, flood_error);
        }
        const std::size_t replies = countMessagesFrom(bus, "device-a") - before;
        CHECK(replies <= 3);
        CHECK(stats.rejected > 0);
    }

    for (const CapturedWireMessage& captured : bus.capturedMessages()) {
        CHECK(captured.wire_bytes.size() <= SyncEngine::kMaxDeliveryMessageBytes);
    }
}

// ------- 9. a skipped event must not be indexed next to a deferred orphan ---

void test_apply_skipped_event_with_unrelated_deferred_orphan_does_not_store() {
    const std::string python = resolveConfigured("KINDESK_PYTHON_BIN", KINDESK_PYTHON_BIN);
    const std::string repo = resolveConfigured("KINDESK_REPO_ROOT", KINDESK_REPO_ROOT);
    if (python.empty() || repo.empty()) {
        reportFailure(__FILE__, __LINE__,
                      "KINDESK_PYTHON_BIN / KINDESK_REPO_ROOT are unset; configure them with "
                      "-DKINDESK_PYTHON_BIN=... -DKINDESK_REPO_ROOT=...");
        return;
    }

    TempDir scratch("/tmp/kd-outcomes-XXXXXX");
    REQUIRE(!scratch.path().empty());
    const std::string vault_a = scratch.path() + "/vault-a";
    const std::string scripts_dir = scratch.path() + "/scripts";
    ::mkdir(scripts_dir.c_str(), 0700);
    const std::string helper = scripts_dir + "/sync_helper.py";
    REQUIRE(writePrivateFile(helper, bytesOf(kSyncHelperScript)));

    std::string error;
    std::string output;
    REQUIRE(runCommand(python, {"-c", "import backend"}, repo, &output, &error));

    std::uint16_t port_a = 0;
    REQUIRE(pickFreeLoopbackPort(&port_a));

    kindesk::EngineConfig config_a;
    config_a.python_executable = python;
    config_a.working_dir = repo;
    config_a.data_dir = vault_a;
    config_a.uds_path = vault_a + "/run/control.sock";
    config_a.port = port_a;
    config_a.auth_passphrase = kSyntheticPassphrase;
    config_a.startup_timeout_ms = 60000;
    config_a.shutdown_timeout_ms = 20000;

    kindesk::EngineSupervisor supervisor_a(config_a);
    struct SupervisorGuard {
        kindesk::EngineSupervisor& a;
        ~SupervisorGuard() { a.stop(); }
    } guard{supervisor_a};

    if (!supervisor_a.start(error)) {
        reportFailure(__FILE__, __LINE__, "engine failed to start: " + error);
        return;
    }

    REQUIRE(runCommand(python, {helper, "seed", vault_a}, repo, &output, &error));

    const std::string topic = syntheticTopicIdHex();
    EpochKey epoch_one;
    REQUIRE(makeEpochKey(1, epoch_one));

    SyntheticDevice device_a;
    SyntheticDevice device_c;
    REQUIRE(DeviceIdentity::generate(device_a.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_c.identity, &error));
    REQUIRE(device_a.keyring.addEpochKey(cloneEpochKey(epoch_one)));
    REQUIRE(device_c.keyring.addEpochKey(cloneEpochKey(epoch_one)));
    REQUIRE(device_c.trusted_peers.add(device_a.identity.publicPeer(), &error));
    REQUIRE(device_a.store.open(scratch.path() + "/store-a", &error));
    REQUIRE(device_c.store.open(scratch.path() + "/store-c", &error));

    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    InMemoryMessagingBus bus;
    std::unique_ptr<MessagingTransport> transport_a = bus.attachPeer("device-a");
    std::unique_ptr<MessagingTransport> transport_c = bus.attachPeer("device-c");

    SyncEngine sync_a(&supervisor_a, device_a.identity, device_a.trusted_peers, device_a.keyring,
                      1, topic, device_a.store, storage, *transport_a);
    SyncEngine sync_c(&supervisor_a, device_c.identity, device_c.trusted_peers, device_c.keyring,
                      1, topic, device_c.store, storage, *transport_c);

    std::string genesis_response;
    REQUIRE(supervisor_a.triggerSyncGenesis(genesis_response, error));
    SyncStats genesis_stats;
    REQUIRE(sync_a.pullAndBroadcastLocalChanges(genesis_stats, error));
    REQUIRE(!device_a.store.keysInRange(nullptr, nullptr).empty());

    // One frame the engine already holds — C's index does not have it, so the
    // frame really does reach `POST /sync/apply`.
    const kindesk::RbsrKey first_key = device_a.store.keysInRange(nullptr, nullptr).front();
    const SignedSealedEvent* stored = device_a.store.findByEventId(first_key.event_id);
    REQUIRE(stored != nullptr);
    std::vector<std::uint8_t> duplicate_wire;
    REQUIRE(kindesk::buildSignedEventWire(*stored, duplicate_wire, &error));
    REQUIRE(!device_c.store.hasEventId(first_key.event_id));

    // An unrelated orphan is already waiting in the engine's deferred queue.
    REQUIRE(runCommand(python, {helper, "plant_deferred_orphan", vault_a}, repo, &output, &error));
    std::string deferred_count;
    REQUIRE(runCommand(python, {helper, "deferred_count", vault_a}, repo, &deferred_count, &error));
    CHECK(deferred_count.find('1') != std::string::npos);

    SyncStats stats;
    std::string apply_error;
    CHECK(sync_c.handleIncomingWireFrame(duplicate_wire, &stats, apply_error));
    // The engine skipped this event, so the frame must NOT be indexed — even
    // though the global `deferred` count is 1 because of the orphan.
    CHECK(stats.skipped == 1);
    CHECK(stats.applied == 0);
    CHECK(!device_c.store.hasEventId(first_key.event_id));
    CHECK(device_c.store.isPurged(first_key.event_id));

    // The orphan is still there: the skipped batch changed nothing.
    REQUIRE(runCommand(python, {helper, "deferred_count", vault_a}, repo, &deferred_count, &error));
    CHECK(deferred_count.find('1') != std::string::npos);
}

// ------- 10. rotateActiveEpoch is all-or-nothing for an unknown revokee ------

void test_rotate_active_epoch_is_atomic_for_unknown_revokee() {
    const std::string topic = syntheticTopicIdHex();
    TempDir scratch("/tmp/kd-rotate-atomic-XXXXXX");
    REQUIRE(!scratch.path().empty());

    std::string error;
    SyntheticDevice device_a;
    SyntheticDevice device_b;
    SyntheticDevice stranger;
    REQUIRE(DeviceIdentity::generate(device_a.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_b.identity, &error));
    REQUIRE(DeviceIdentity::generate(stranger.identity, &error));
    REQUIRE(device_a.trusted_peers.add(device_b.identity.publicPeer(), &error));

    EpochKey epoch_one;
    REQUIRE(makeEpochKey(1, epoch_one));
    REQUIRE(device_a.keyring.addEpochKey(cloneEpochKey(epoch_one)));
    REQUIRE(device_a.store.open(scratch.path() + "/store-a", &error));

    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    InMemoryMessagingBus bus;
    std::unique_ptr<MessagingTransport> transport_a = bus.attachPeer("device-a");
    REQUIRE(transport_a != nullptr);

    SyncEngine engine_a(nullptr, device_a.identity, device_a.trusted_peers, device_a.keyring, 1,
                        topic, device_a.store, storage, *transport_a);

    EpochKey epoch_two;
    REQUIRE(makeEpochKey(2, epoch_two));

    // An unknown revokee must be refused *before* anything is mutated.
    const std::array<std::uint8_t, 32> unknown = stranger.identity.ed25519PublicKey();
    std::string unknown_error;
    CHECK(!engine_a.rotateActiveEpoch(cloneEpochKey(epoch_two), &unknown, unknown_error));
    CHECK(!unknown_error.empty());
    CHECK(engine_a.activeEpoch() == 1);
    CHECK(device_a.keyring.find(2) == nullptr);
    CHECK(device_a.keyring.size() == 1);
    CHECK(device_a.trusted_peers.isCurrentlyActive(device_b.identity.ed25519PublicKey()));
    CHECK(!device_a.trusted_peers.contains(unknown));

    // Revoking this device itself is refused the same way.
    const std::array<std::uint8_t, 32> self = device_a.identity.ed25519PublicKey();
    std::string self_error;
    CHECK(!engine_a.rotateActiveEpoch(cloneEpochKey(epoch_two), &self, self_error));
    CHECK(!self_error.empty());
    CHECK(engine_a.activeEpoch() == 1);
    CHECK(device_a.keyring.find(2) == nullptr);

    // The very same EpochKey still works for a valid rotation.
    const std::array<std::uint8_t, 32> revoked_b = device_b.identity.ed25519PublicKey();
    std::string retry_error;
    REQUIRE(engine_a.rotateActiveEpoch(cloneEpochKey(epoch_two), &revoked_b, retry_error));
    CHECK(engine_a.activeEpoch() == 2);
    CHECK(device_a.keyring.find(2) != nullptr);
    CHECK(!device_a.trusted_peers.isCurrentlyActive(revoked_b));
}

// Spec A2, test 5: two real engines converge on a local edit with no manual
// `syncNow`, driven only by one `AutoSyncWorker` per device over a shared-dir
// transport. Gated with the other real-engine tests behind
// KINDESK_ENABLE_E2E_TESTS.
void test_auto_sync_workers_converge_without_manual_sync_e2e() {
    const std::string python = resolveConfigured("KINDESK_PYTHON_BIN", KINDESK_PYTHON_BIN);
    const std::string repo = resolveConfigured("KINDESK_REPO_ROOT", KINDESK_REPO_ROOT);
    if (python.empty() || repo.empty()) {
        reportFailure(__FILE__, __LINE__,
                      "KINDESK_PYTHON_BIN / KINDESK_REPO_ROOT are unset; configure them with "
                      "-DKINDESK_PYTHON_BIN=... -DKINDESK_REPO_ROOT=...");
        return;
    }

    TempDir scratch("/tmp/kd-a2-e2e-sync-XXXXXX");
    REQUIRE(!scratch.path().empty());
    const std::string vault_a = scratch.path() + "/vault-a";
    const std::string vault_b = scratch.path() + "/vault-b";
    const std::string spool = scratch.path() + "/spool";
    const std::string scripts_dir = scratch.path() + "/scripts";
    ::mkdir(scripts_dir.c_str(), 0700);
    const std::string helper = scripts_dir + "/sync_helper.py";
    REQUIRE(writePrivateFile(helper, bytesOf(kSyncHelperScript)));

    std::string error;
    std::string output;
    REQUIRE(runCommand(python, {"-c", "import backend"}, repo, &output, &error));

    std::uint16_t port_a = 0;
    std::uint16_t port_b = 0;
    REQUIRE(pickFreeLoopbackPort(&port_a));
    REQUIRE(pickFreeLoopbackPort(&port_b));
    REQUIRE(port_a != port_b);

    kindesk::EngineConfig config_a;
    config_a.python_executable = python;
    config_a.working_dir = repo;
    config_a.data_dir = vault_a;
    config_a.uds_path = vault_a + "/run/control.sock";
    config_a.port = port_a;
    config_a.auth_passphrase = kSyntheticPassphrase;
    config_a.startup_timeout_ms = 60000;
    config_a.shutdown_timeout_ms = 20000;

    kindesk::EngineConfig config_b = config_a;
    config_b.data_dir = vault_b;
    config_b.uds_path = vault_b + "/run/control.sock";
    config_b.port = port_b;

    kindesk::EngineSupervisor supervisor_a(config_a);
    kindesk::EngineSupervisor supervisor_b(config_b);
    struct SupervisorGuard {
        kindesk::EngineSupervisor& a;
        kindesk::EngineSupervisor& b;
        ~SupervisorGuard() {
            a.stop();
            b.stop();
        }
    } guard{supervisor_a, supervisor_b};

    if (!supervisor_a.start(error) || !supervisor_b.start(error)) {
        reportFailure(__FILE__, __LINE__, "engine failed to start: " + error);
        return;
    }

    REQUIRE(runCommand(python, {helper, "seed", vault_a}, repo, &output, &error));

    const std::string topic = syntheticTopicIdHex();
    EpochKey epoch_one;
    REQUIRE(makeEpochKey(1, epoch_one));

    SyntheticDevice device_a;
    SyntheticDevice device_b;
    REQUIRE(DeviceIdentity::generate(device_a.identity, &error));
    REQUIRE(DeviceIdentity::generate(device_b.identity, &error));
    REQUIRE(device_a.trusted_peers.add(device_b.identity.publicPeer(), &error));
    REQUIRE(device_b.trusted_peers.add(device_a.identity.publicPeer(), &error));
    REQUIRE(device_a.keyring.addEpochKey(cloneEpochKey(epoch_one)));
    REQUIRE(device_b.keyring.addEpochKey(cloneEpochKey(epoch_one)));
    REQUIRE(device_a.store.open(scratch.path() + "/store-a", &error));
    REQUIRE(device_b.store.open(scratch.path() + "/store-b", &error));

    LocalDirStorageAdapter storage_a(scratch.path() + "/storage-a");
    LocalDirStorageAdapter storage_b(scratch.path() + "/storage-b");
    kindesk::SharedDirMessagingTransport transport_a(spool, "aaaa1111bbbb2222");
    kindesk::SharedDirMessagingTransport transport_b(spool, "cccc3333dddd4444");

    SyncEngine sync_a(&supervisor_a, device_a.identity, device_a.trusted_peers,
                      device_a.keyring, 1, topic, device_a.store, storage_a, transport_a);
    SyncEngine sync_b(&supervisor_b, device_b.identity, device_b.trusted_peers,
                      device_b.keyring, 1, topic, device_b.store, storage_b, transport_b);

    std::string genesis_response;
    REQUIRE(supervisor_a.triggerSyncGenesis(genesis_response, error));

    // The hook body is exactly the controller's `autoSyncTick` pass, minus the
    // household auth the controller test already covers.
    const auto make_hooks = [](SyncEngine& engine, MessagingTransport& transport) {
        kindesk::AutoSyncHooks hooks;
        hooks.tick = [&engine, &transport](SyncStats& stats, bool& online,
                                           std::string& hook_error) {
            online = transport.isOnline();
            transport.pollIncoming(nullptr);
            if (!engine.pullAndBroadcastLocalChanges(stats, hook_error)) {
                return kindesk::AutoSyncOutcome::Error;
            }
            transport.pollIncoming(nullptr);
            return kindesk::AutoSyncOutcome::Ran;
        };
        hooks.catchup = [&engine](std::string& hook_error) {
            if (!engine.initiateCatchup(hook_error)) {
                return kindesk::AutoSyncOutcome::Error;
            }
            return kindesk::AutoSyncOutcome::Ran;
        };
        return hooks;
    };

    kindesk::AutoSyncConfig cfg;
    cfg.tick_interval_ms = 100;
    cfg.catchup_interval_ms = 3000;
    cfg.min_catchup_gap_ms = 500;
    kindesk::AutoSyncWorker worker_a(make_hooks(sync_a, transport_a), cfg);
    kindesk::AutoSyncWorker worker_b(make_hooks(sync_b, transport_b), cfg);
    worker_a.start();
    worker_b.start();

    const auto read_state = [&](const std::string& vault, std::string& out) {
        std::string cmd_error;
        return runCommand(python, {helper, "state", vault}, repo, &out, &cmd_error);
    };

    // Genesis on A reaches B with nobody pressing a button.
    std::string state_before;
    bool genesis_converged = false;
    for (int i = 0; i < 200 && !genesis_converged; ++i) {
        std::string a;
        std::string b;
        if (read_state(vault_a, a) && read_state(vault_b, b) && !a.empty() && a == b) {
            state_before = a;
            genesis_converged = true;
        } else {
            std::this_thread::sleep_for(std::chrono::milliseconds(50));
        }
    }
    CHECK(genesis_converged);
    if (!genesis_converged) {
        worker_a.stop();
        worker_b.stop();
        return;
    }

    // A local edit on A must show up on B within a few seconds.
    REQUIRE(runCommand(python, {helper, "emit_a_offline", vault_a}, repo, &output, &error));
    bool edited_converged = false;
    for (int i = 0; i < 300 && !edited_converged; ++i) {
        std::string a;
        std::string b;
        if (read_state(vault_a, a) && read_state(vault_b, b) && !a.empty() && a != state_before &&
            a == b) {
            edited_converged = true;
        } else {
            std::this_thread::sleep_for(std::chrono::milliseconds(50));
        }
    }
    CHECK(edited_converged);

    CHECK(worker_a.snapshot().running);
    CHECK(worker_b.snapshot().running);
    CHECK(worker_a.snapshot().ticks >= 1);
    CHECK(worker_b.snapshot().ticks >= 1);

    worker_a.stop();
    worker_b.stop();
}

// --------------- A2c: bounded pending-apply retry queue (no redelivery) -----

/// Two synthetic devices wired over the in-memory bus, with no real engine: a
/// test-only apply hook stands in for `EngineSupervisor::applySyncEventsJson`.
struct PendingApplyPair {
    std::string topic = syntheticTopicIdHex();
    InMemoryMessagingBus bus;
    SyntheticDevice device_a;
    SyntheticDevice device_b;
    std::unique_ptr<LocalDirStorageAdapter> storage;
    std::unique_ptr<MessagingTransport> transport_a;
    std::unique_ptr<MessagingTransport> transport_b;
    std::unique_ptr<SyncEngine> engine_a;
    std::unique_ptr<SyncEngine> engine_b;

    bool init(const std::string& root, std::string& error) {
        if (!DeviceIdentity::generate(device_a.identity, &error) ||
            !DeviceIdentity::generate(device_b.identity, &error)) {
            return false;
        }
        if (!device_a.trusted_peers.add(device_b.identity.publicPeer(), &error) ||
            !device_b.trusted_peers.add(device_a.identity.publicPeer(), &error)) {
            return false;
        }
        EpochKey epoch_one;
        if (!makeEpochKey(1, epoch_one)) {
            error = "could not mint a synthetic epoch key";
            return false;
        }
        if (!device_a.keyring.addEpochKey(cloneEpochKey(epoch_one)) ||
            !device_b.keyring.addEpochKey(cloneEpochKey(epoch_one))) {
            error = "could not add the synthetic epoch key";
            return false;
        }
        if (!device_a.store.open(root + "/store-a", &error) ||
            !device_b.store.open(root + "/store-b", &error)) {
            return false;
        }
        storage = std::make_unique<LocalDirStorageAdapter>(root + "/storage");
        transport_a = bus.attachPeer("device-a");
        transport_b = bus.attachPeer("device-b");
        if (transport_a == nullptr || transport_b == nullptr) {
            error = "could not attach the synthetic peers";
            return false;
        }
        engine_a = std::make_unique<SyncEngine>(nullptr, device_a.identity, device_a.trusted_peers,
                                                device_a.keyring, 1, topic, device_a.store,
                                                *storage, *transport_a);
        engine_b = std::make_unique<SyncEngine>(nullptr, device_b.identity, device_b.trusted_peers,
                                                device_b.keyring, 1, topic, device_b.store,
                                                *storage, *transport_b);
        return true;
    }
};

/// The exact `POST /sync/apply` answer shape the engine returns.
std::string applyOutcomeResponse(const std::string& event_id, const std::string& outcome) {
    return "{\"outcomes\":{\"" + event_id + "\":\"" + outcome + "\"}}";
}

/// Seals one synthetic event, indexes it on the sender, and publishes it so the
/// peer's subscription callback handles it.
bool sealAndPublishForPending(SyncEngine& engine, SyntheticDevice& device,
                              MessagingTransport& transport, const std::string& topic,
                              const std::string& event_id, const std::string& hlc,
                              std::vector<std::uint8_t>* wire_out, std::string& error) {
    const std::string json = buildEventJson(event_id, hlc, 1024u, {});
    if (json.empty()) {
        error = "synthetic event build failed";
        return false;
    }
    SignedSealedEvent signed_ev;
    bool offloaded = false;
    std::vector<std::uint8_t> wire;
    if (!engine.sealAndSignEventJson(event_id, hlc, json, signed_ev, wire, &offloaded, error)) {
        return false;
    }
    if (!device.store.put(signed_ev, &error)) {
        return false;
    }
    if (wire_out != nullptr) {
        *wire_out = wire;
    }
    return transport.publish(topic, wire, error);
}

void test_pending_apply_retries_transient_failure_without_redelivery() {
    TempDir scratch("/tmp/kd-a2c-pending-retry-XXXXXX");
    REQUIRE(!scratch.path().empty());
    PendingApplyPair pair;
    std::string error;
    REQUIRE(pair.init(scratch.path(), error));

    const std::string event_id = "pend-evt-0001";
    bool engine_up = false;
    pair.engine_b->setApplyHookForTesting(
        [&engine_up, &event_id](const std::string&, std::string& response, std::string& err) {
            if (!engine_up) {
                err = "engine is not running";
                return false;
            }
            response = applyOutcomeResponse(event_id, "applied");
            return true;
        });

    // The peer delivers the frame exactly once; the local engine is stopped, so
    // the apply stage fails after the frame fully verified.
    std::vector<std::uint8_t> wire;
    REQUIRE(sealAndPublishForPending(*pair.engine_a, pair.device_a, *pair.transport_a, pair.topic,
                                     event_id, hlcFor("device-a", event_id), &wire, error));
    CHECK(!pair.device_b.store.hasEventId(event_id));
    CHECK(pair.engine_b->pendingApplyCount() == 1);

    std::uint64_t now = 500'000;
    pair.engine_b->setSteadyClockForTesting([&now]() { return now; });

    // Still down: the retry keeps the frame and stops the pass.
    SyncStats down_stats;
    std::string down_error;
    CHECK(pair.engine_b->retryPendingApplies(down_stats, down_error) == 0);
    CHECK(pair.engine_b->pendingApplyCount() == 1);
    CHECK(!down_error.empty());

    // A second immediate retry is paced out and touches nothing.
    SyncStats paced_stats;
    std::string paced_error;
    CHECK(pair.engine_b->retryPendingApplies(paced_stats, paced_error) == 0);
    CHECK(pair.engine_b->pendingApplyCount() == 1);

    // The engine comes back. No peer re-sends anything; the held frame applies.
    engine_up = true;
    now += 6000;
    SyncStats retry_stats;
    std::string retry_error;
    CHECK(pair.engine_b->retryPendingApplies(retry_stats, retry_error) == 1);
    CHECK(pair.device_b.store.hasEventId(event_id));
    CHECK(pair.engine_b->pendingApplyCount() == 0);
    CHECK(pair.engine_b->pendingApplyDropped() == 0);
}

/// The controller hands the queue from the engine it destroys on lock to the
/// engine it builds on unlock; the frames must survive that round trip.
void test_pending_apply_frames_survive_take_and_restore() {
    TempDir scratch("/tmp/kd-a2c-pending-handoff-XXXXXX");
    REQUIRE(!scratch.path().empty());
    PendingApplyPair pair;
    std::string error;
    REQUIRE(pair.init(scratch.path(), error));

    const std::string event_id = "pend-evt-handoff";
    bool engine_up = false;
    pair.engine_b->setApplyHookForTesting(
        [&engine_up, &event_id](const std::string&, std::string& response, std::string& err) {
            if (!engine_up) {
                err = "engine is not running";
                return false;
            }
            response = applyOutcomeResponse(event_id, "applied");
            return true;
        });
    std::vector<std::uint8_t> wire;
    REQUIRE(sealAndPublishForPending(*pair.engine_a, pair.device_a, *pair.transport_a, pair.topic,
                                     event_id, hlcFor("device-a", event_id), &wire, error));
    REQUIRE(pair.engine_b->pendingApplyCount() == 1);

    std::vector<std::vector<std::uint8_t>> held = pair.engine_b->takePendingApplyFrames();
    CHECK(held.size() == 1);
    CHECK(pair.engine_b->pendingApplyCount() == 0);
    pair.engine_b->restorePendingApplyFrames(std::move(held));
    CHECK(pair.engine_b->pendingApplyCount() == 1);

    engine_up = true;
    SyncStats stats;
    std::string retry_error;
    CHECK(pair.engine_b->retryPendingApplies(stats, retry_error) == 1);
    CHECK(pair.device_b.store.hasEventId(event_id));
}

void test_pending_apply_rejected_outcome_is_transient() {
    TempDir scratch("/tmp/kd-a2c-pending-rejected-XXXXXX");
    REQUIRE(!scratch.path().empty());
    PendingApplyPair pair;
    std::string error;
    REQUIRE(pair.init(scratch.path(), error));

    const std::string event_id = "pend-evt-rejected";
    bool rejecting = true;
    pair.engine_b->setApplyHookForTesting(
        [&rejecting, &event_id](const std::string&, std::string& response, std::string& err) {
            (void)err;
            response = applyOutcomeResponse(event_id, rejecting ? "rejected" : "applied");
            return true;
        });

    REQUIRE(sealAndPublishForPending(*pair.engine_a, pair.device_a, *pair.transport_a, pair.topic,
                                     event_id, hlcFor("device-a", event_id), nullptr, error));
    CHECK(pair.engine_b->pendingApplyCount() == 1);
    CHECK(!pair.device_b.store.hasEventId(event_id));

    std::uint64_t now = 800'000;
    pair.engine_b->setSteadyClockForTesting([&now]() { return now; });
    rejecting = false;
    now += 6000;
    SyncStats stats;
    std::string retry_error;
    CHECK(pair.engine_b->retryPendingApplies(stats, retry_error) == 1);
    CHECK(pair.device_b.store.hasEventId(event_id));
    CHECK(pair.engine_b->pendingApplyCount() == 0);
}

void test_pending_apply_permanent_failures_are_never_queued() {
    TempDir scratch("/tmp/kd-a2c-pending-permanent-XXXXXX");
    REQUIRE(!scratch.path().empty());
    PendingApplyPair pair;
    std::string error;
    REQUIRE(pair.init(scratch.path(), error));

    // A tampered frame never verifies, so it is permanent and not queued.
    {
        const std::string event_id = "pend-evt-tamper";
        const std::string hlc = hlcFor("device-a", event_id);
        const std::string json = buildEventJson(event_id, hlc, 1024u, {});
        REQUIRE(!json.empty());
        SignedSealedEvent signed_ev;
        bool offloaded = false;
        std::vector<std::uint8_t> wire;
        REQUIRE(pair.engine_a->sealAndSignEventJson(event_id, hlc, json, signed_ev, wire,
                                                    &offloaded, error));
        std::vector<std::uint8_t> tampered = wire;
        tampered.back() ^= 0x01;
        REQUIRE(pair.transport_a->publish(pair.topic, tampered, error));
        CHECK(pair.engine_b->pendingApplyCount() == 0);
    }

    // An untrusted sender's genuine frame is refused before apply too.
    {
        SyntheticDevice stranger;
        REQUIRE(DeviceIdentity::generate(stranger.identity, &error));
        EpochKey stranger_key;
        REQUIRE(makeEpochKey(1, stranger_key));
        kindesk::SubKey subkey;
        REQUIRE(kindesk::deriveSyncSubKey(stranger_key, subkey, &error));
        const std::string event_id = "pend-evt-stranger";
        const std::string hlc = hlcFor("device-x", event_id);
        const std::string json = buildEventJson(event_id, hlc, 1024u, {});
        REQUIRE(!json.empty());
        std::vector<std::uint8_t> sealed;
        REQUIRE(kindesk::sealEnvelope(subkey, kindesk::EnvelopeKind::SyncEvent, bytesOf(json),
                                      4096u,
                                      "kindesk:sync:event:" + pair.topic + ":" + event_id +
                                          ":" + hlc,
                                      sealed, &error));
        std::vector<std::uint8_t> wire;
        REQUIRE(kindesk::encodeSignedEvent(stranger.identity, pair.topic, event_id, hlc, sealed,
                                           wire, &error));
        REQUIRE(pair.transport_a->publish(pair.topic, wire, error));
        CHECK(pair.engine_b->pendingApplyCount() == 0);
    }
}

void test_pending_apply_same_event_is_queued_once() {
    TempDir scratch("/tmp/kd-a2c-pending-dup-XXXXXX");
    REQUIRE(!scratch.path().empty());
    PendingApplyPair pair;
    std::string error;
    REQUIRE(pair.init(scratch.path(), error));

    const std::string event_id = "pend-evt-duplicate";
    pair.engine_b->setApplyHookForTesting(
        [](const std::string&, std::string&, std::string& err) {
            err = "engine is not running";
            return false;
        });

    std::vector<std::uint8_t> wire;
    REQUIRE(sealAndPublishForPending(*pair.engine_a, pair.device_a, *pair.transport_a, pair.topic,
                                     event_id, hlcFor("device-a", event_id), &wire, error));
    CHECK(pair.engine_b->pendingApplyCount() == 1);
    // The byte-identical re-send is held once, not twice.
    REQUIRE(pair.transport_a->publish(pair.topic, wire, error));
    CHECK(pair.engine_b->pendingApplyCount() == 1);
}

void test_pending_apply_overflow_drops_oldest() {
    TempDir scratch("/tmp/kd-a2c-pending-overflow-XXXXXX");
    REQUIRE(!scratch.path().empty());
    PendingApplyPair pair;
    std::string error;
    REQUIRE(pair.init(scratch.path(), error));

    // The production caps are the spec's, and the test shrinks them only to
    // avoid minting a thousand frames.
    CHECK(kindesk::kMaxPendingApplyFrames == 1024);
    CHECK(kindesk::kMaxPendingApplyBytes == 16u * 1024u * 1024u);
    pair.engine_b->setPendingApplyCapsForTesting(3, 16u * 1024u * 1024u);
    pair.engine_b->setApplyHookForTesting(
        [](const std::string&, std::string&, std::string& err) {
            err = "engine is not running";
            return false;
        });

    for (int i = 0; i < 4; ++i) {
        const std::string event_id = "pend-overflow-" + std::to_string(i);
        REQUIRE(sealAndPublishForPending(*pair.engine_a, pair.device_a, *pair.transport_a,
                                         pair.topic, event_id, hlcFor("device-a", event_id),
                                         nullptr, error));
    }
    CHECK(pair.engine_b->pendingApplyCount() == 3);
    CHECK(pair.engine_b->pendingApplyDropped() == 1);
}

void test_pending_apply_transient_during_retry_stops_pass() {
    TempDir scratch("/tmp/kd-a2c-pending-stop-XXXXXX");
    REQUIRE(!scratch.path().empty());
    PendingApplyPair pair;
    std::string error;
    REQUIRE(pair.init(scratch.path(), error));

    const std::string first_id = "pend-stop-evt-1";
    const std::string second_id = "pend-stop-evt-2";
    pair.engine_b->setApplyHookForTesting(
        [](const std::string&, std::string&, std::string& err) {
            err = "engine is not running";
            return false;
        });
    REQUIRE(sealAndPublishForPending(*pair.engine_a, pair.device_a, *pair.transport_a, pair.topic,
                                     first_id, hlcFor("device-a", first_id), nullptr, error));
    REQUIRE(sealAndPublishForPending(*pair.engine_a, pair.device_a, *pair.transport_a, pair.topic,
                                     second_id, hlcFor("device-a", second_id), nullptr, error));
    CHECK(pair.engine_b->pendingApplyCount() == 2);

    // The oldest still fails transiently; the second would apply. The pass must
    // stop at the first frame and leave both in the queue.
    pair.engine_b->setApplyHookForTesting(
        [&first_id, &second_id](const std::string& body, std::string& response,
                                std::string& err) {
            if (body.find(first_id) != std::string::npos) {
                err = "engine is not running";
                return false;
            }
            response = applyOutcomeResponse(second_id, "applied");
            return true;
        });
    std::uint64_t now = 900'000;
    pair.engine_b->setSteadyClockForTesting([&now]() { return now; });
    SyncStats stats;
    std::string retry_error;
    CHECK(pair.engine_b->retryPendingApplies(stats, retry_error) == 0);
    CHECK(pair.engine_b->pendingApplyCount() == 2);
    CHECK(!pair.device_b.store.hasEventId(first_id));
    CHECK(!pair.device_b.store.hasEventId(second_id));

    // Once the engine is fully up both apply.
    pair.engine_b->setApplyHookForTesting(
        [&first_id, &second_id](const std::string& body, std::string& response,
                                std::string& err) {
            (void)err;
            const std::string& id = body.find(first_id) != std::string::npos ? first_id : second_id;
            response = applyOutcomeResponse(id, "applied");
            return true;
        });
    now += 6000;
    SyncStats done_stats;
    std::string done_error;
    CHECK(pair.engine_b->retryPendingApplies(done_stats, done_error) == 2);
    CHECK(pair.device_b.store.hasEventId(first_id));
    CHECK(pair.device_b.store.hasEventId(second_id));
    CHECK(pair.engine_b->pendingApplyCount() == 0);
}

void test_pending_apply_revoked_sender_is_dropped_on_retry() {
    TempDir scratch("/tmp/kd-a2c-pending-revoked-XXXXXX");
    REQUIRE(!scratch.path().empty());
    PendingApplyPair pair;
    std::string error;
    REQUIRE(pair.init(scratch.path(), error));

    const std::string event_id = "pend-evt-revoked";
    pair.engine_b->setApplyHookForTesting(
        [](const std::string&, std::string&, std::string& err) {
            err = "engine is not running";
            return false;
        });
    REQUIRE(sealAndPublishForPending(*pair.engine_a, pair.device_a, *pair.transport_a, pair.topic,
                                     event_id, hlcFor("device-a", event_id), nullptr, error));
    CHECK(pair.engine_b->pendingApplyCount() == 1);

    // The sender is revoked before the retry. Re-running the full handler must
    // refuse it and drop the entry permanently.
    const std::array<std::uint8_t, 32> a_pub = pair.device_a.identity.ed25519PublicKey();
    REQUIRE(pair.device_b.trusted_peers.revokePeer(a_pub, 1));
    CHECK(!pair.device_b.trusted_peers.isTrustedForEpoch(a_pub, 1));

    std::uint64_t now = 1'100'000;
    pair.engine_b->setSteadyClockForTesting([&now]() { return now; });
    SyncStats stats;
    std::string retry_error;
    CHECK(pair.engine_b->retryPendingApplies(stats, retry_error) == 0);
    CHECK(pair.engine_b->pendingApplyCount() == 0);
    CHECK(!pair.device_b.store.hasEventId(event_id));
    CHECK(pair.engine_b->pendingApplyDropped() == 0);
}

void test_pending_apply_controller_status_and_autosync_tick() {
    TempDir scratch("/tmp/kd-a2c-pending-controller-XXXXXX");
    REQUIRE(!scratch.path().empty());

    InMemoryMessagingBus bus;
    std::unique_ptr<MessagingTransport> transport_a = bus.attachPeer("peer-a");
    std::unique_ptr<MessagingTransport> transport_b = bus.attachPeer("peer-b");
    REQUIRE(transport_a != nullptr && transport_b != nullptr);
    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    const auto make_config = [&](const std::string& name) {
        kindesk::HouseholdControllerConfig config;
        config.state_dir = scratch.path() + "/state-" + name;
        config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
        config.session_idle_timeout_ms = 3'600'000;
        return config;
    };
    kindesk::HouseholdController controller_a(make_config("a"), nullptr, &storage,
                                              transport_a.get());
    kindesk::HouseholdController controller_b(make_config("b"), nullptr, &storage,
                                              transport_b.get());

    std::string token_a;
    std::string recovery_phrase;
    std::string wrap_a;
    std::string error;
    REQUIRE(controller_a.initializeHousehold(kSyntheticPassphrase, token_a, recovery_phrase, wrap_a,
                                             error));
    std::string token_b;
    REQUIRE(controller_b.prepareJoinerIdentity(kSyntheticPassphrase, token_b, error));
    std::string b_id;
    std::string b_ed;
    std::string b_x;
    REQUIRE(controller_b.getDevicePublicIdentity(token_b, b_id, b_ed, b_x, error));
    REQUIRE(controller_a.addTrustedPeer(token_a, b_ed, b_x, error));
    std::string invite_b;
    std::string sender_ed;
    REQUIRE(controller_a.createPairingInvite(token_a, b_x, invite_b, sender_ed, error));
    REQUIRE(controller_b.acceptPairingInvite(token_b, sender_ed, invite_b, error));

    SyncEngine* engine_a = controller_a.syncEngineForTesting();
    SyncEngine* engine_b = controller_b.syncEngineForTesting();
    REQUIRE(engine_a != nullptr);
    REQUIRE(engine_b != nullptr);

    const std::string event_id = "a2c-controller-evt-1";
    const std::string hlc = hlcFor("device-a", event_id);
    bool engine_up = false;
    engine_b->setApplyHookForTesting(
        [&engine_up, &event_id](const std::string&, std::string& response, std::string& err) {
            if (!engine_up) {
                err = "engine is not running";
                return false;
            }
            response = applyOutcomeResponse(event_id, "applied");
            return true;
        });

    const std::string json = buildEventJson(event_id, hlc, 1024u, {});
    REQUIRE(!json.empty());
    kindesk::SignedSealedEvent signed_ev;
    std::vector<std::uint8_t> wire;
    bool offloaded = false;
    REQUIRE(engine_a->sealAndSignEventJson(event_id, hlc, json, signed_ev, wire, &offloaded,
                                           error));
    REQUIRE(transport_a->publish(engine_a->topicIdHex(), wire, error));

    CHECK(engine_b->pendingApplyCount() == 1);
    const std::string status_pending = controller_b.syncStatusJson();
    CHECK(status_pending.find("\"sync_pending_apply\":1") != std::string::npos);
    CHECK(status_pending.find("\"sync_pending_dropped\":0") != std::string::npos);

    // The background tick retries before the pull that fails closed with no
    // engine supervisor, so the held frame still lands.
    std::uint64_t now = 1'000'000;
    engine_b->setSteadyClockForTesting([&now]() { return now; });
    engine_up = true;
    now += 6000;
    SyncStats stats;
    bool online = false;
    std::string tick_error;
    (void)controller_b.autoSyncTick(stats, online, tick_error);
    CHECK(engine_b->store().hasEventId(event_id));
    CHECK(engine_b->pendingApplyCount() == 0);
    CHECK(controller_b.syncStatusJson().find("\"sync_pending_apply\":0") != std::string::npos);

    kindesk::wipeString(recovery_phrase);
    kindesk::wipeString(token_a);
    kindesk::wipeString(token_b);
}

struct TestCase {
    const char* name;
    void (*fn)();
};

const TestCase kTests[] = {
    {"test_oversize_event_offloads_to_storage_under_150kb_budget",
     &test_oversize_event_offloads_to_storage_under_150kb_budget},
    {"test_no_plaintext_egress_across_wire_storage_and_index",
     &test_no_plaintext_egress_across_wire_storage_and_index},
    {"test_three_real_engines_offline_edit_reconnect_and_converge_e2e",
     &test_three_real_engines_offline_edit_reconnect_and_converge_e2e},
    {"test_catchup_answers_are_never_byte_identical",
     &test_catchup_answers_are_never_byte_identical},
    {"test_wire_rbsr_catchup_respects_150kb_and_zero_plaintext",
     &test_wire_rbsr_catchup_respects_150kb_and_zero_plaintext},
    {"test_post_rotation_joiner_catches_up_on_historical_and_new_epochs",
     &test_post_rotation_joiner_catches_up_on_historical_and_new_epochs},
    {"test_hard_delete_compaction_prevents_stale_peer_resurrection",
     &test_hard_delete_compaction_prevents_stale_peer_resurrection},
    {"test_revoked_peer_cannot_forge_new_epoch1_events_after_removal",
     &test_revoked_peer_cannot_forge_new_epoch1_events_after_removal},
    {"test_kdr1_replay_cache_and_rate_limit_block_amplification",
     &test_kdr1_replay_cache_and_rate_limit_block_amplification},
    {"test_apply_skipped_event_with_unrelated_deferred_orphan_does_not_store",
     &test_apply_skipped_event_with_unrelated_deferred_orphan_does_not_store},
    {"test_rotate_active_epoch_is_atomic_for_unknown_revokee",
     &test_rotate_active_epoch_is_atomic_for_unknown_revokee},
    {"test_auto_sync_workers_converge_without_manual_sync_e2e",
     &test_auto_sync_workers_converge_without_manual_sync_e2e},
    {"test_pending_apply_retries_transient_failure_without_redelivery",
     &test_pending_apply_retries_transient_failure_without_redelivery},
    {"test_pending_apply_rejected_outcome_is_transient",
     &test_pending_apply_rejected_outcome_is_transient},
    {"test_pending_apply_permanent_failures_are_never_queued",
     &test_pending_apply_permanent_failures_are_never_queued},
    {"test_pending_apply_same_event_is_queued_once",
     &test_pending_apply_same_event_is_queued_once},
    {"test_pending_apply_overflow_drops_oldest", &test_pending_apply_overflow_drops_oldest},
    {"test_pending_apply_transient_during_retry_stops_pass",
     &test_pending_apply_transient_during_retry_stops_pass},
    {"test_pending_apply_revoked_sender_is_dropped_on_retry",
     &test_pending_apply_revoked_sender_is_dropped_on_retry},
    {"test_pending_apply_controller_status_and_autosync_tick",
     &test_pending_apply_controller_status_and_autosync_tick},
    {"test_pending_apply_frames_survive_take_and_restore",
     &test_pending_apply_frames_survive_take_and_restore},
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
