// Real C++ tests for the single-file encrypted backup (.kindesk-backup).
// 100% synthetic data in throwaway mkdtemp directories; no PHI.
#include <algorithm>
#include <array>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iterator>
#include <map>
#include <memory>
#include <set>
#include <sstream>
#include <string>
#include <vector>

#include <fcntl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#include "backup_file.hpp"
#include "backup_manager.hpp"
#include "crypto.hpp"
#include "household_controller.hpp"
#include "secret_wipe.hpp"
#include "storage_adapter.hpp"

namespace {

using kindesk::BackupFileAdapter;
using kindesk::BackupFileHeader;
using kindesk::BackupManager;
using kindesk::BackupResult;
using kindesk::EpochKey;
using kindesk::EpochKeyring;
using kindesk::HouseholdController;
using kindesk::HouseholdControllerConfig;
using kindesk::HouseholdRootKey;
using kindesk::LocalDirStorageAdapter;
using kindesk::RestoreResult;
using kindesk::StorageAdapter;
using kindesk::SubKey;

const char kPassphrase[] = "synthetic-passphrase-for-file-backup";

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
    const auto found = std::search(haystack.begin(), haystack.end(), needle.begin(),
                                   needle.end());
    return found != haystack.end();
}

std::string jsonEscape(const std::string& value) {
    std::string out;
    for (const char raw : value) {
        const unsigned char c = static_cast<unsigned char>(raw);
        if (c == '"' || c == '\\') {
            out.push_back('\\');
            out.push_back(raw);
        } else if (c < 0x20) {
            char buffer[8];
            std::snprintf(buffer, sizeof(buffer), "\\u%04x", c);
            out += buffer;
        } else {
            out.push_back(raw);
        }
    }
    return out;
}

struct SyntheticFile {
    std::string relpath;
    std::vector<std::uint8_t> bytes;
};

struct SyntheticVault {
    std::string data_dir;
    std::string snapshot_id;
    std::string db_relpath;
    std::vector<std::uint8_t> db_bytes;
    std::vector<SyntheticFile> files;
    std::string snapshot_json;
};

bool buildSyntheticVault(const std::string& data_dir, std::size_t db_size,
                         const std::vector<SyntheticFile>& files, SyntheticVault* vault_out,
                         const std::string& db_marker = std::string()) {
    SyntheticVault vault;
    vault.data_dir = data_dir;
    vault.snapshot_id = "0123456789abcdef0123456789abcdef";
    vault.db_relpath = "tmp/snapshots/" + vault.snapshot_id + "/kindesk.db";
    vault.db_bytes = syntheticBytes(db_size, 7u);
    vault.files = files;
    if (!db_marker.empty() && vault.db_bytes.size() > 512 + db_marker.size()) {
        std::copy(db_marker.begin(), db_marker.end(), vault.db_bytes.begin() + 512);
    }
    if (!writePrivateFile(data_dir + "/" + vault.db_relpath, vault.db_bytes)) {
        return false;
    }
    for (const SyntheticFile& file : files) {
        if (!writePrivateFile(data_dir + "/files/" + file.relpath, file.bytes)) {
            return false;
        }
    }
    std::string json;
    json += "{\"snapshot_id\":\"" + vault.snapshot_id + "\"";
    json += ",\"created_at\":\"2026-01-01T00:00:00+00:00\"";
    json += ",\"db_relpath\":\"" + vault.db_relpath + "\"";
    json += ",\"db_size\":" + std::to_string(vault.db_bytes.size());
    json += ",\"db_sha256\":\"" +
            kindesk::sha256Hex(std::span<const std::uint8_t>(vault.db_bytes.data(),
                                                             vault.db_bytes.size())) +
            "\"";
    json += ",\"files\":[";
    for (std::size_t i = 0; i < files.size(); ++i) {
        if (i > 0) {
            json += ',';
        }
        json += "{\"relpath\":\"" + jsonEscape(files[i].relpath) + "\"";
        json += ",\"size\":" + std::to_string(files[i].bytes.size());
        json += ",\"sha256\":\"" +
                kindesk::sha256Hex(std::span<const std::uint8_t>(files[i].bytes.data(),
                                                                 files[i].bytes.size())) +
                "\"}";
    }
    json += "]}";
    vault.snapshot_json = json;
    *vault_out = vault;
    return true;
}

bool compareRestored(const SyntheticVault& vault, const std::string& restored_dir,
                     std::string* mismatch) {
    std::vector<std::uint8_t> db;
    if (!readFileBytes(restored_dir + "/kindesk.db", &db) || db != vault.db_bytes) {
        *mismatch = "restored database differs";
        return false;
    }
    for (const SyntheticFile& file : vault.files) {
        std::vector<std::uint8_t> restored;
        if (!readFileBytes(restored_dir + "/files/" + file.relpath, &restored) ||
            restored != file.bytes) {
            *mismatch = "restored file differs: " + file.relpath;
            return false;
        }
    }
    return true;
}

class MemoryStorage : public StorageAdapter {
public:
    bool putBlob(std::span<const std::uint8_t> sealed_bytes, std::string& cid_out,
                 std::string& error_out) override {
        error_out.clear();
        std::vector<std::uint8_t> bytes(sealed_bytes.begin(), sealed_bytes.end());
        cid_out = std::string(kindesk::kCidPrefix) + kindesk::sha256Hex(bytes);
        blobs[cid_out] = std::move(bytes);
        return true;
    }
    bool getBlob(const std::string& locator, std::vector<std::uint8_t>& bytes_out,
                 std::string& error_out) override {
        bytes_out.clear();
        error_out.clear();
        std::string local;
        std::string remote;
        if (!kindesk::splitStorageLocator(locator, local, remote)) {
            error_out = "malformed CID";
            return false;
        }
        const auto it = blobs.find(local);
        if (it == blobs.end()) {
            error_out = "missing blob";
            return false;
        }
        bytes_out = it->second;
        return true;
    }
    bool hasBlob(const std::string& locator) const override {
        std::string local;
        std::string remote;
        if (!kindesk::splitStorageLocator(locator, local, remote)) {
            return false;
        }
        return blobs.find(local) != blobs.end();
    }
    std::map<std::string, std::vector<std::uint8_t>> blobs;
};

bool makeEpochWrap(LocalDirStorageAdapter& storage, const HouseholdRootKey& root,
                   std::uint32_t epoch, std::string& wrap_cid_out, std::string& error) {
    EpochKey epoch_key;
    if (!kindesk::deriveDeterministicEpochKey(root, epoch, epoch_key, &error)) {
        return false;
    }
    std::vector<std::uint8_t> sealed;
    if (!kindesk::sealEpochKeyForRecovery(root, epoch_key, sealed, &error)) {
        return false;
    }
    return storage.putBlob(sealed, wrap_cid_out, error);
}

bool createBackupFileFixture(const std::string& scratch, const HouseholdRootKey& root,
                             std::uint32_t epoch, std::size_t db_size,
                             const std::vector<SyntheticFile>& files,
                             const std::string& file_name, std::string& file_path_out,
                             SyntheticVault& vault_out, BackupResult& backup_out,
                             LocalDirStorageAdapter& storage, std::string& error) {
    const std::string vault_dir = scratch + "/vault-" + std::to_string(epoch) + "-" +
                                  std::to_string(reinterpret_cast<std::uintptr_t>(&storage));
    if (!buildSyntheticVault(vault_dir, db_size, files, &vault_out)) {
        error = "could not build synthetic vault";
        return false;
    }
    std::string wrap_cid;
    if (!makeEpochWrap(storage, root, epoch, wrap_cid, error)) {
        return false;
    }
    BackupManager manager(storage, root, epoch, 64 * 1024);
    if (!manager.createBackupFromSnapshotJson(vault_out.snapshot_json, vault_dir, backup_out,
                                              error)) {
        return false;
    }
    std::vector<std::string> chunks;
    if (!manager.listBackupBlobs(backup_out.manifest_cid, chunks, error)) {
        return false;
    }
    std::vector<std::string> ordered;
    ordered.push_back(wrap_cid);
    ordered.push_back(backup_out.manifest_cid);
    for (const std::string& cid : chunks) {
        ordered.push_back(cid);
    }
    BackupFileHeader header;
    header.created_at_ms = 1765000000000ull;
    header.epoch = epoch;
    header.manifest_cid = backup_out.manifest_cid;
    header.recovery_wrap_cids.push_back(wrap_cid);
    file_path_out = scratch + "/" + file_name;
    return kindesk::writeBackupFile(storage, header, ordered, file_path_out, error);
}

struct SecondController {
    std::unique_ptr<LocalDirStorageAdapter> storage;
    std::unique_ptr<HouseholdController> controller;
    std::string token;
};

bool makeSecondController(const std::string& state_dir, const std::string& storage_dir,
                          SecondController& out, std::string& error) {
    out.storage = std::make_unique<LocalDirStorageAdapter>(storage_dir);
    HouseholdControllerConfig config;
    config.state_dir = state_dir;
    config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
    config.session_idle_timeout_ms = 3'600'000;
    out.controller = std::make_unique<HouseholdController>(config, nullptr, out.storage.get(),
                                                           nullptr);
    return out.controller->prepareJoinerIdentity(kPassphrase, out.token, error);
}

std::vector<std::uint8_t> buildRawBackup(const std::string& header_json,
                                         const std::vector<std::uint8_t>& payload) {
    std::vector<std::uint8_t> out;
    out.insert(out.end(), kindesk::kBackupFileMagic,
               kindesk::kBackupFileMagic + kindesk::kBackupFileMagicLength);
    out.push_back(kindesk::kBackupFileVersion);
    const std::uint32_t len = static_cast<std::uint32_t>(header_json.size());
    out.push_back(static_cast<std::uint8_t>((len >> 24) & 0xff));
    out.push_back(static_cast<std::uint8_t>((len >> 16) & 0xff));
    out.push_back(static_cast<std::uint8_t>((len >> 8) & 0xff));
    out.push_back(static_cast<std::uint8_t>(len & 0xff));
    out.insert(out.end(), header_json.begin(), header_json.end());
    const std::array<std::uint8_t, 32> digest =
        kindesk::sha256(std::span<const std::uint8_t>(out.data(), out.size()));
    out.insert(out.end(), digest.begin(), digest.end());
    out.insert(out.end(), payload.begin(), payload.end());
    return out;
}

// ------------------------------------------------------------ 1. round trip --

void test_round_trip_database_and_file_sizes() {
    TempDir scratch("/tmp/kd-bfile-rt-XXXXXX");
    REQUIRE(!scratch.path().empty());
    std::string error;
    HouseholdRootKey root;
    REQUIRE(HouseholdRootKey::generate(root, &error));
    std::string phrase = root.toRecoveryPhrase();

    LocalDirStorageAdapter storage(scratch.path() + "/storage-a");
    std::vector<SyntheticFile> files;
    files.push_back({"synthetic/zero.bin", {}});
    files.push_back({"synthetic/one.bin", syntheticBytes(1, 11u)});
    files.push_back({"synthetic/chunk.bin", syntheticBytes(256u * 1024u, 12u)});
    files.push_back({"synthetic/chunk-plus.bin", syntheticBytes(256u * 1024u + 1u, 13u)});
    files.push_back({"synthetic/large.bin", syntheticBytes(3u * 1024u * 1024u, 14u)});

    std::string file_path;
    SyntheticVault vault;
    BackupResult backup;
    REQUIRE(createBackupFileFixture(scratch.path(), root, 1, 100u * 1024u + 7u, files,
                                    "roundtrip.kindesk-backup", file_path, vault, backup,
                                    storage, error));

    SecondController restorer;
    REQUIRE(makeSecondController(scratch.path() + "/state-b", scratch.path() + "/empty-b",
                                 restorer, error));
    const std::string target = scratch.path() + "/restored";
    RestoreResult restored;
    REQUIRE(restorer.controller->restoreFromBackupFile(restorer.token, file_path, phrase, 1, target, restored,
                                              error));
    CHECK(restored.epoch == 1);
    CHECK(restored.files_restored == files.size());
    std::string mismatch;
    CHECK(compareRestored(vault, target, &mismatch));
    if (!mismatch.empty()) {
        reportFailure(__FILE__, __LINE__, mismatch);
    }
    kindesk::wipeString(phrase);
}

// ------------------------------------------------ 2. phrase / epoch refusals --

void test_wrong_phrase_other_household_and_min_epoch() {
    TempDir scratch("/tmp/kd-bfile-refuse-XXXXXX");
    REQUIRE(!scratch.path().empty());
    std::string error;
    HouseholdRootKey root;
    REQUIRE(HouseholdRootKey::generate(root, &error));
    HouseholdRootKey other;
    REQUIRE(HouseholdRootKey::generate(other, &error));
    std::string phrase = root.toRecoveryPhrase();
    std::string other_phrase = other.toRecoveryPhrase();

    LocalDirStorageAdapter storage(scratch.path() + "/storage-a");
    std::vector<SyntheticFile> files;
    files.push_back({"synthetic/note.txt", bytesOf("synthetic note\n")});
    std::string file_path;
    SyntheticVault vault;
    BackupResult backup;
    REQUIRE(createBackupFileFixture(scratch.path(), root, 1, 40u * 1024u, files,
                                    "refuse.kindesk-backup", file_path, vault, backup, storage,
                                    error));

    SecondController restorer;
    REQUIRE(makeSecondController(scratch.path() + "/state-b", scratch.path() + "/empty-b",
                                 restorer, error));

    {
        RestoreResult result;
        std::string refused;
        const std::string target = scratch.path() + "/wrong-target";
        CHECK(!restorer.controller->restoreFromBackupFile(restorer.token, file_path, other_phrase, 1, target,
                                                 result, refused));
        CHECK(refused.find("This recovery phrase doesn't match this backup.") !=
              std::string::npos);
        CHECK(!std::filesystem::exists(target));
    }
    {
        RestoreResult result;
        std::string refused;
        const std::string target = scratch.path() + "/min-epoch-target";
        CHECK(!restorer.controller->restoreFromBackupFile(restorer.token, file_path, phrase, 2, target, result,
                                                 refused));
        CHECK(!refused.empty());
        CHECK(!std::filesystem::exists(target));
    }
    kindesk::wipeString(phrase);
    kindesk::wipeString(other_phrase);
}

// ------------------------------------------------------- 3. hostile files --

void test_rejects_damaged_and_hostile_files() {
    TempDir scratch("/tmp/kd-bfile-bad-XXXXXX");
    REQUIRE(!scratch.path().empty());
    std::string error;

    MemoryStorage source;
    const std::vector<std::uint8_t> first = bytesOf("first-sealed-blob");
    const std::vector<std::uint8_t> second = bytesOf("second-sealed-blob!");
    std::string first_cid;
    std::string second_cid;
    REQUIRE(source.putBlob(first, first_cid, error));
    REQUIRE(source.putBlob(second, second_cid, error));

    BackupFileHeader header;
    header.created_at_ms = 1234567890;
    header.epoch = 1;
    header.manifest_cid = first_cid;
    header.recovery_wrap_cids.push_back(second_cid);
    const std::string valid_path = scratch.path() + "/valid.kindesk-backup";
    REQUIRE(kindesk::writeBackupFile(source, header, {first_cid, second_cid}, valid_path,
                                     error));
    std::vector<std::uint8_t> original;
    REQUIRE(readFileBytes(valid_path, &original));
    REQUIRE(original.size() > 50);
    const std::uint32_t header_len =
        (static_cast<std::uint32_t>(original[5]) << 24) |
        (static_cast<std::uint32_t>(original[6]) << 16) |
        (static_cast<std::uint32_t>(original[7]) << 8) |
        static_cast<std::uint32_t>(original[8]);
    const std::size_t hash_offset = 9 + header_len;
    const std::size_t data_offset = hash_offset + 32;

    // Every truncation of the small file is refused.
    for (std::size_t length = 0; length < original.size(); ++length) {
        const std::string truncated = scratch.path() + "/truncated";
        std::vector<std::uint8_t> bytes(original.begin(), original.begin() + length);
        REQUIRE(writePrivateFile(truncated, bytes));
        BackupFileAdapter adapter;
        std::string open_error;
        CHECK(!adapter.open(truncated, open_error));
    }

    // A flipped byte in each region.
    const auto flipped = [&](std::size_t offset) {
        std::vector<std::uint8_t> bytes = original;
        bytes[offset] = static_cast<std::uint8_t>(bytes[offset] ^ 0x01);
        return bytes;
    };
    {
        const std::string path = scratch.path() + "/bad-magic";
        REQUIRE(writePrivateFile(path, flipped(0)));
        BackupFileAdapter adapter;
        std::string open_error;
        CHECK(!adapter.open(path, open_error));
    }
    {
        std::vector<std::uint8_t> bytes = original;
        bytes[4] = 2;
        const std::string path = scratch.path() + "/bad-version";
        REQUIRE(writePrivateFile(path, bytes));
        BackupFileAdapter adapter;
        std::string open_error;
        CHECK(!adapter.open(path, open_error));
        CHECK(open_error.find("newer KinDesk") != std::string::npos);
    }
    {
        const std::string path = scratch.path() + "/bad-header";
        REQUIRE(writePrivateFile(path, flipped(10)));
        BackupFileAdapter adapter;
        std::string open_error;
        CHECK(!adapter.open(path, open_error));
    }
    {
        const std::string path = scratch.path() + "/bad-hash";
        REQUIRE(writePrivateFile(path, flipped(hash_offset + 3)));
        BackupFileAdapter adapter;
        std::string open_error;
        CHECK(!adapter.open(path, open_error));
    }
    {
        const std::string path = scratch.path() + "/bad-first-blob";
        REQUIRE(writePrivateFile(path, flipped(data_offset)));
        BackupFileAdapter adapter;
        REQUIRE(adapter.open(path, error));
        std::vector<std::uint8_t> out;
        std::string blob_error;
        CHECK(!adapter.getBlob(first_cid, out, blob_error));
        CHECK(blob_error.find("damaged") != std::string::npos);
    }
    {
        const std::string path = scratch.path() + "/bad-last-blob";
        REQUIRE(writePrivateFile(path, flipped(original.size() - 1)));
        BackupFileAdapter adapter;
        REQUIRE(adapter.open(path, error));
        std::vector<std::uint8_t> out;
        std::string blob_error;
        CHECK(!adapter.getBlob(second_cid + "@remote", out, blob_error));
        CHECK(blob_error.find("damaged") != std::string::npos);
    }
    {
        std::vector<std::uint8_t> bytes = original;
        bytes.push_back(0x00);
        const std::string path = scratch.path() + "/trailing";
        REQUIRE(writePrivateFile(path, bytes));
        BackupFileAdapter adapter;
        std::string open_error;
        CHECK(!adapter.open(path, open_error));
    }
    {
        const std::string header_json =
            "{\"created_at_ms\":1,\"epoch\":1,\"manifest_cid\":\"" + first_cid +
            "\",\"recovery_wrap_cids\":[\"" + second_cid + "\"],\"blobs\":[{\"cid\":\"" +
            first_cid + "\",\"size\":" + std::to_string(first.size()) +
            "},{\"cid\":\"" + first_cid + "\",\"size\":" + std::to_string(first.size()) + "}]}";
        std::vector<std::uint8_t> payload = first;
        payload.insert(payload.end(), first.begin(), first.end());
        const std::string path = scratch.path() + "/duplicate-cids";
        REQUIRE(writePrivateFile(path, buildRawBackup(header_json, payload)));
        BackupFileAdapter adapter;
        std::string open_error;
        CHECK(!adapter.open(path, open_error));
    }
    {
        const std::string header_json =
            "{\"created_at_ms\":1,\"epoch\":1,\"manifest_cid\":\"" + first_cid +
            "\",\"recovery_wrap_cids\":[\"" + second_cid + "\"],\"blobs\":[{\"cid\":\"" +
            first_cid + "\",\"size\":999999999999999999}]}";
        const std::string path = scratch.path() + "/huge-size";
        REQUIRE(writePrivateFile(path, buildRawBackup(header_json, first)));
        BackupFileAdapter adapter;
        std::string open_error;
        CHECK(!adapter.open(path, open_error));
    }
    {
        const std::string header_json =
            "{\"created_at_ms\":1,\"epoch\":1,\"manifest_cid\":\"" + first_cid +
            "\",\"recovery_wrap_cids\":[\"" + second_cid + "\"],\"blobs\":[{\"cid\":\"" +
            first_cid + "\",\"size\":999999999999999999},{\"cid\":\"" + second_cid +
            "\",\"size\":999999999999999999}]}";
        const std::string path = scratch.path() + "/overflow-sum";
        REQUIRE(writePrivateFile(path, buildRawBackup(header_json, first)));
        BackupFileAdapter adapter;
        std::string open_error;
        CHECK(!adapter.open(path, open_error));
    }
    {
        const std::string link = scratch.path() + "/symlink";
        REQUIRE(::symlink(valid_path.c_str(), link.c_str()) == 0);
        BackupFileAdapter adapter;
        std::string open_error;
        CHECK(!adapter.open(link, open_error));
    }
    {
        const std::string directory = scratch.path() + "/directory";
        REQUIRE(::mkdir(directory.c_str(), 0700) == 0);
        BackupFileAdapter adapter;
        std::string open_error;
        CHECK(!adapter.open(directory, open_error));
    }
    {
        const std::string fifo = scratch.path() + "/fifo";
        REQUIRE(::mkfifo(fifo.c_str(), 0600) == 0);
        BackupFileAdapter adapter;
        std::string open_error;
        CHECK(!adapter.open(fifo, open_error));
    }

    // A damaged real file is refused by a controller restore and leaves no target.
    {
        HouseholdRootKey root;
        REQUIRE(HouseholdRootKey::generate(root, &error));
        std::string phrase = root.toRecoveryPhrase();
        LocalDirStorageAdapter storage(scratch.path() + "/storage-real");
        std::vector<SyntheticFile> files;
        files.push_back({"synthetic/a.bin", syntheticBytes(1000, 5u)});
        std::string file_path;
        SyntheticVault vault;
        BackupResult backup;
        REQUIRE(createBackupFileFixture(scratch.path(), root, 1, 20u * 1024u, files,
                                        "real.kindesk-backup", file_path, vault, backup, storage,
                                        error));
        std::vector<std::uint8_t> bytes;
        REQUIRE(readFileBytes(file_path, &bytes));
        bytes[bytes.size() - 1] =
            static_cast<std::uint8_t>(bytes[bytes.size() - 1] ^ 0x01);
        REQUIRE(writePrivateFile(file_path, bytes));
        SecondController restorer;
        REQUIRE(makeSecondController(scratch.path() + "/state-bad", scratch.path() + "/empty-bad",
                                     restorer, error));
        RestoreResult result;
        std::string refused;
        const std::string target = scratch.path() + "/damaged-target";
        CHECK(!restorer.controller->restoreFromBackupFile(restorer.token, file_path, phrase, 1, target, result,
                                                 refused));
        CHECK(!std::filesystem::exists(target));
            kindesk::wipeString(phrase);
    }
}

// ----------------------------------------- 4. write failures and no partials --

void test_write_failures_leave_no_partial() {
    TempDir scratch("/tmp/kd-bfile-write-XXXXXX");
    REQUIRE(!scratch.path().empty());
    std::string error;
    HouseholdRootKey root;
    REQUIRE(HouseholdRootKey::generate(root, &error));
    LocalDirStorageAdapter storage(scratch.path() + "/storage-a");
    std::vector<SyntheticFile> files;
    files.push_back({"synthetic/a.bin", syntheticBytes(70u * 1024u, 3u)});
    std::string file_path;
    SyntheticVault vault;
    BackupResult backup;
    REQUIRE(createBackupFileFixture(scratch.path(), root, 1, 50u * 1024u, files,
                                    "fixture.kindesk-backup", file_path, vault, backup, storage,
                                    error));

    // Gather the ordered CIDs and wrap for write tests.
    std::string wrap_cid;
    REQUIRE(makeEpochWrap(storage, root, 1, wrap_cid, error));
    BackupManager manager(storage, root, 1, 64 * 1024);
    std::vector<std::string> chunks;
    REQUIRE(manager.listBackupBlobs(backup.manifest_cid, chunks, error));
    std::vector<std::string> ordered;
    ordered.push_back(wrap_cid);
    ordered.push_back(backup.manifest_cid);
    for (const std::string& cid : chunks) {
        ordered.push_back(cid);
    }
    BackupFileHeader header;
    header.created_at_ms = 1;
    header.epoch = 1;
    header.manifest_cid = backup.manifest_cid;
    header.recovery_wrap_cids.push_back(wrap_cid);

    // Destination exists: refused and untouched.
    {
        const std::string dest = scratch.path() + "/existing.kindesk-backup";
        const std::vector<std::uint8_t> sentinel = bytesOf("already here");
        REQUIRE(writePrivateFile(dest, sentinel));
        CHECK(!kindesk::writeBackupFile(storage, header, ordered, dest, error));
        std::vector<std::uint8_t> after;
        REQUIRE(readFileBytes(dest, &after));
        CHECK(after == sentinel);
        CHECK(!std::filesystem::exists(dest + ".partial"));
    }

    // Read-only folder: refused and no partial.
    if (::geteuid() != 0) {
        const std::string folder = scratch.path() + "/readonly";
        REQUIRE(::mkdir(folder.c_str(), 0700) == 0);
        REQUIRE(::chmod(folder.c_str(), 0500) == 0);
        const std::string dest = folder + "/out.kindesk-backup";
        CHECK(!kindesk::writeBackupFile(storage, header, ordered, dest, error));
        CHECK(!std::filesystem::exists(dest));
        CHECK(!std::filesystem::exists(dest + ".partial"));
        ::chmod(folder.c_str(), 0700);
    }

    // A missing or corrupt source blob fails with no partial left behind.
    {
        const std::string missing_cid = chunks.back();
        const std::string blob_path = storage.blobPathForCid(missing_cid);
        std::vector<std::uint8_t> original_blob;
        REQUIRE(readFileBytes(blob_path, &original_blob));
        REQUIRE(::unlink(blob_path.c_str()) == 0);
        const std::string dest = scratch.path() + "/missing-source.kindesk-backup";
        CHECK(!kindesk::writeBackupFile(storage, header, ordered, dest, error));
        CHECK(!std::filesystem::exists(dest));
        CHECK(!std::filesystem::exists(dest + ".partial"));
        REQUIRE(writePrivateFile(blob_path, original_blob));

        std::vector<std::uint8_t> corrupt = original_blob;
        corrupt[corrupt.size() / 2] =
            static_cast<std::uint8_t>(corrupt[corrupt.size() / 2] ^ 0xff);
        REQUIRE(writePrivateFile(blob_path, corrupt));
        const std::string corrupt_dest = scratch.path() + "/corrupt-source.kindesk-backup";
        CHECK(!kindesk::writeBackupFile(storage, header, ordered, corrupt_dest, error));
        CHECK(!std::filesystem::exists(corrupt_dest));
        CHECK(!std::filesystem::exists(corrupt_dest + ".partial"));
    }
}

// -------------------------------------- 5. confidentiality, no remote CIDs ----

void test_file_confidentiality_and_permissions() {
    TempDir scratch("/tmp/kd-bfile-secret-XXXXXX");
    REQUIRE(!scratch.path().empty());
    std::string error;
    HouseholdRootKey root;
    REQUIRE(HouseholdRootKey::generate(root, &error));
    std::string phrase = root.toRecoveryPhrase();
    LocalDirStorageAdapter storage(scratch.path() + "/storage-a");
    const std::string canary = "SYNTHETIC-CANARY-PLAINTEXT-DO-NOT-LEAK";
    std::vector<SyntheticFile> files;
    files.push_back({"synthetic/report.bin", syntheticBytes(120u * 1024u, 9u)});
    files.push_back({"synthetic/note.txt", bytesOf(canary + "\n")});
    const std::string vault_dir = scratch.path() + "/vault";
    SyntheticVault vault;
    REQUIRE(buildSyntheticVault(vault_dir, 30u * 1024u, files, &vault, canary));
    std::string wrap_cid;
    REQUIRE(makeEpochWrap(storage, root, 1, wrap_cid, error));
    BackupManager manager(storage, root, 1, 64 * 1024);
    BackupResult backup;
    REQUIRE(manager.createBackupFromSnapshotJson(vault.snapshot_json, vault_dir, backup,
                                                 error));
    std::vector<std::string> chunks;
    REQUIRE(manager.listBackupBlobs(backup.manifest_cid, chunks, error));
    std::vector<std::string> ordered;
    ordered.push_back(wrap_cid + "@remoteA");
    ordered.push_back(backup.manifest_cid + "@remoteB");
    for (const std::string& cid : chunks) {
        ordered.push_back(cid + "@remoteC");
    }
    BackupFileHeader header;
    header.created_at_ms = 77;
    header.epoch = 1;
    header.manifest_cid = backup.manifest_cid + "@remoteB";
    header.recovery_wrap_cids.push_back(wrap_cid + "@remoteA");
    const std::string file_path = scratch.path() + "/secret.kindesk-backup";
    REQUIRE(kindesk::writeBackupFile(storage, header, ordered, file_path, error));

    std::vector<std::uint8_t> bytes;
    REQUIRE(readFileBytes(file_path, &bytes));
    CHECK(!containsBytes(bytes, canary));
    CHECK(!containsBytes(bytes, phrase));
    CHECK(!containsBytes(bytes, "@remote"));
    struct stat st {};
    REQUIRE(::lstat(file_path.c_str(), &st) == 0);
    CHECK(S_ISREG(st.st_mode));
    CHECK((st.st_mode & 0777) == 0600);
    BackupFileAdapter adapter;
    REQUIRE(adapter.open(file_path, error));
    CHECK(adapter.manifestCid() == backup.manifest_cid);
    CHECK(adapter.recoveryWrapCids().size() == 1);
    CHECK(adapter.recoveryWrapCids()[0] == wrap_cid);
    kindesk::wipeString(phrase);
}

// ------------------------------------------ 6. shared chunk stored once -------

void test_shared_file_chunk_stored_once() {
    TempDir scratch("/tmp/kd-bfile-shared-XXXXXX");
    REQUIRE(!scratch.path().empty());
    std::string error;
    HouseholdRootKey root;
    REQUIRE(HouseholdRootKey::generate(root, &error));
    LocalDirStorageAdapter storage(scratch.path() + "/storage-a");
    const std::vector<std::uint8_t> shared = syntheticBytes(200u * 1024u, 21u);
    std::vector<SyntheticFile> files;
    files.push_back({"synthetic/member-a/scan.bin", shared});
    files.push_back({"synthetic/member-b/scan.bin", shared});
    std::string file_path;
    SyntheticVault vault;
    BackupResult backup;
    REQUIRE(createBackupFileFixture(scratch.path(), root, 1, 40u * 1024u, files,
                                    "shared.kindesk-backup", file_path, vault, backup, storage,
                                    error));
    BackupManager manager(storage, root, 1, 64 * 1024);
    std::vector<std::string> chunks;
    REQUIRE(manager.listBackupBlobs(backup.manifest_cid, chunks, error));
    std::set<std::string> unique(chunks.begin(), chunks.end());
    CHECK(unique.size() == chunks.size());

    // Ensure each distinct chunk CID appears only once in the file header.
    std::vector<std::uint8_t> file_bytes;
    REQUIRE(readFileBytes(file_path, &file_bytes));
    // Total distinct chunks cover both identical files as one set; the two
    // manifests' file entries reference the same CID, and the header lists it
    // once because writeBackupFile was given the de-duplicated list.
    std::size_t total_occurrences = 0;
    for (const std::string& cid : unique) {
        std::size_t count = 0;
        std::size_t pos = 0;
        while ((pos = std::string(file_bytes.begin(), file_bytes.end()).find(cid, pos)) !=
               std::string::npos) {
            ++count;
            pos += cid.size();
        }
        if (count > 1) {
            total_occurrences += count;
        }
    }
    CHECK(total_occurrences == 0);
    CHECK(unique.size() < files.size() * 4 + 2);

    SecondController restorer;
    REQUIRE(makeSecondController(scratch.path() + "/state-b", scratch.path() + "/empty-b",
                                 restorer, error));
    std::string phrase = root.toRecoveryPhrase();
    const std::string target = scratch.path() + "/restored-shared";
    RestoreResult restored;
    REQUIRE(restorer.controller->restoreFromBackupFile(restorer.token, file_path, phrase, 1, target, restored,
                                              error));
    std::string mismatch;
    CHECK(compareRestored(vault, target, &mismatch));
    kindesk::wipeString(phrase);
}

// ------------------------------------------------- 7. epoch rotation --------

void test_backups_before_and_after_rotation_both_restore() {
    TempDir scratch("/tmp/kd-bfile-epoch-XXXXXX");
    REQUIRE(!scratch.path().empty());
    std::string error;
    HouseholdRootKey root;
    REQUIRE(HouseholdRootKey::generate(root, &error));
    std::string phrase = root.toRecoveryPhrase();
    LocalDirStorageAdapter storage(scratch.path() + "/storage-a");

    std::vector<SyntheticFile> files1;
    files1.push_back({"synthetic/epoch1.bin", syntheticBytes(50u * 1024u, 31u)});
    std::string file1;
    SyntheticVault vault1;
    BackupResult backup1;
    REQUIRE(createBackupFileFixture(scratch.path() + "/one", root, 1, 20u * 1024u, files1,
                                    "before.kindesk-backup", file1, vault1, backup1, storage,
                                    error));

    std::vector<SyntheticFile> files2;
    files2.push_back({"synthetic/epoch2.bin", syntheticBytes(60u * 1024u, 32u)});
    std::string file2;
    SyntheticVault vault2;
    BackupResult backup2;
    REQUIRE(createBackupFileFixture(scratch.path() + "/two", root, 2, 25u * 1024u, files2,
                                    "after.kindesk-backup", file2, vault2, backup2, storage,
                                    error));

    SecondController restorer;
    REQUIRE(makeSecondController(scratch.path() + "/state-b", scratch.path() + "/empty-b",
                                 restorer, error));
    {
        RestoreResult restored;
        const std::string target = scratch.path() + "/restore-before";
        REQUIRE(restorer.controller->restoreFromBackupFile(restorer.token, file1, phrase, 1, target, restored,
                                                  error));
        CHECK(restored.epoch == 1);
        std::string mismatch;
        CHECK(compareRestored(vault1, target, &mismatch));
    }
    {
        RestoreResult restored;
        const std::string target = scratch.path() + "/restore-after";
        REQUIRE(restorer.controller->restoreFromBackupFile(restorer.token, file2, phrase, 1, target, restored,
                                                  error));
        CHECK(restored.epoch == 2);
        std::string mismatch;
        CHECK(compareRestored(vault2, target, &mismatch));
    }
    kindesk::wipeString(phrase);
}

// ------------------------------ 8. a device without the recovery wrap ----

void test_save_asks_for_phrase_when_the_wrap_is_not_here() {
    TempDir scratch("/tmp/kd-bfile-phrase-XXXXXX");
    REQUIRE(!scratch.path().empty());
    std::string error;
    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    HouseholdControllerConfig config;
    config.state_dir = scratch.path() + "/state";
    config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
    HouseholdController controller(config, nullptr, &storage, nullptr);
    std::string token;
    std::string phrase;
    std::string wrap_cid;
    REQUIRE(controller.initializeHousehold(kPassphrase, token, phrase, wrap_cid, error));

    const std::string dest = scratch.path() + "/out.kindesk-backup";
    const auto save = [&](const std::string& with_phrase, bool& needs_phrase) {
        BackupResult result;
        std::uint64_t bytes = 0;
        error.clear();
        const bool ok = controller.saveBackupFile(token, dest, scratch.path() + "/staging",
                                                  with_phrase, needs_phrase, result, bytes, error);
        CHECK(!ok);  // no engine in this test: the furthest it can get
        CHECK(!std::filesystem::exists(dest));
    };
    bool needs_phrase = false;
    save("", needs_phrase);
    CHECK(!needs_phrase);
    CHECK(error.find("engine") != std::string::npos);

    std::string local;
    std::string remote;
    REQUIRE(kindesk::splitStorageLocator(wrap_cid, local, remote));
    REQUIRE(::unlink(storage.blobPathForCid(local).c_str()) == 0);
    save("", needs_phrase);
    CHECK(needs_phrase);

    HouseholdRootKey other;
    REQUIRE(HouseholdRootKey::generate(other, &error));
    save(other.toRecoveryPhrase(), needs_phrase);
    CHECK(!needs_phrase);
    CHECK(error.find("different household") != std::string::npos);

    save(phrase, needs_phrase);
    CHECK(!needs_phrase);
    CHECK(error.find("engine") != std::string::npos);
    kindesk::wipeString(phrase);

    // Asked once only: also not after the app is closed and opened again.
    save("", needs_phrase);
    CHECK(!needs_phrase);
    HouseholdController reopened(config, nullptr, &storage, nullptr);
    std::string reopened_token;
    REQUIRE(reopened.unlockSession(kPassphrase, reopened_token, error));
    BackupResult result;
    std::uint64_t bytes = 0;
    CHECK(!reopened.saveBackupFile(reopened_token, dest, scratch.path() + "/staging", "",
                                   needs_phrase, result, bytes, error));
    CHECK(!needs_phrase);
}

}  // namespace

int main(int argc, char** argv) {
    if (argc != 2) {
        std::printf("usage: %s <test-name>\n", argv[0]);
        return 2;
    }
    const std::string name = argv[1];
    if (name == "test_round_trip_database_and_file_sizes") {
        g_current_test = name.c_str();
        test_round_trip_database_and_file_sizes();
    } else if (name == "test_wrong_phrase_other_household_and_min_epoch") {
        g_current_test = name.c_str();
        test_wrong_phrase_other_household_and_min_epoch();
    } else if (name == "test_rejects_damaged_and_hostile_files") {
        g_current_test = name.c_str();
        test_rejects_damaged_and_hostile_files();
    } else if (name == "test_write_failures_leave_no_partial") {
        g_current_test = name.c_str();
        test_write_failures_leave_no_partial();
    } else if (name == "test_file_confidentiality_and_permissions") {
        g_current_test = name.c_str();
        test_file_confidentiality_and_permissions();
    } else if (name == "test_shared_file_chunk_stored_once") {
        g_current_test = name.c_str();
        test_shared_file_chunk_stored_once();
    } else if (name == "test_backups_before_and_after_rotation_both_restore") {
        g_current_test = name.c_str();
        test_backups_before_and_after_rotation_both_restore();
    } else if (name == "test_save_asks_for_phrase_when_the_wrap_is_not_here") {
        g_current_test = name.c_str();
        test_save_asks_for_phrase_when_the_wrap_is_not_here();
    } else {
        std::printf("unknown test: %s\n", name.c_str());
        return 2;
    }
    std::printf("%s: %d checks, %d failures\n", name.c_str(), g_checks, g_failures);
    return g_failures == 0 ? 0 : 1;
}
