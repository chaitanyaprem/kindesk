// Real C++ tests for the Phase-1b crypto hierarchy, encrypted backups and
// restore.
//
// No test framework: the same CHECK/REQUIRE macros as test_supervisor.cpp keep
// the standalone build dependency-free. Every test uses 100% synthetic data in
// a throwaway mkdtemp directory; no PHI, no real vault, no secret is printed.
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
#include <set>
#include <sstream>
#include <string>
#include <vector>

#include <arpa/inet.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

#include "backup_manager.hpp"
#include "crypto.hpp"
#include "engine_supervisor.hpp"
#include "secret_wipe.hpp"
#include "storage_adapter.hpp"

#ifndef KINDESK_PYTHON_BIN
#define KINDESK_PYTHON_BIN ""
#endif
#ifndef KINDESK_REPO_ROOT
#define KINDESK_REPO_ROOT ""
#endif

namespace {

using kindesk::BackupManager;
using kindesk::BackupResult;
using kindesk::EnvelopeHeader;
using kindesk::EnvelopeKind;
using kindesk::HouseholdRootKey;
using kindesk::LocalDirStorageAdapter;
using kindesk::RestoreResult;
using kindesk::SecretBytes;
using kindesk::SubKey;

const char kSyntheticPassphrase[] = "synthetic-phase1b-passphrase";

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

// ------------------------------------------------------------------ helpers --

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

/// Materialises a synthetic vault (staged snapshot database + vault files) and
/// the snapshot JSON the engine would have produced for it. `db_marker` is
/// planted inside the database bytes so a leak test can search Storage for it.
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
        struct stat st {};
        if (::lstat((restored_dir + "/files/" + file.relpath).c_str(), &st) != 0 ||
            (st.st_mode & 0777) != 0600) {
            *mismatch = "restored file is not 0600: " + file.relpath;
            return false;
        }
    }
    return true;
}

/// Replaces the raw token that follows `"db_size":` with `token`.
std::string replaceDbSizeToken(const std::string& text, const std::string& token) {
    const std::string key = "\"db_size\":";
    const std::size_t at = text.find(key);
    if (at == std::string::npos) {
        return text;
    }
    const std::size_t start = at + key.size();
    std::size_t end = start;
    while (end < text.size() && text[end] != ',') {
        ++end;
    }
    return text.substr(0, start) + token + text.substr(end);
}

/// Replaces the raw characters between the quotes of `"created_at":"..."`.
std::string replaceCreatedAtToken(const std::string& text, const std::string& token) {
    const std::string key = "\"created_at\":\"";
    const std::size_t at = text.find(key);
    if (at == std::string::npos) {
        return text;
    }
    const std::size_t start = at + key.size();
    const std::size_t end = text.find('"', start);
    if (end == std::string::npos) {
        return text;
    }
    return text.substr(0, start) + token + text.substr(end);
}

/// The CID of the first chunk of the first file listed in a sealed manifest.
bool firstFileChunkCid(LocalDirStorageAdapter& storage, const std::string& manifest_cid,
                       const SubKey& kek, std::string* cid_out, std::string* error_out) {
    std::vector<std::uint8_t> blob;
    if (!storage.getBlob(manifest_cid, blob, *error_out)) {
        return false;
    }
    SecretBytes plaintext;
    if (!kindesk::unsealEnvelope(kek, EnvelopeKind::BackupManifest, blob,
                                 "kindesk:backup:manifest", plaintext, error_out)) {
        return false;
    }
    const std::string json(reinterpret_cast<const char*>(plaintext.data()), plaintext.size());
    const std::size_t files_at = json.find("\"files\":[");
    if (files_at == std::string::npos) {
        *error_out = "manifest has no file list";
        return false;
    }
    const std::size_t cid_at = json.find(kindesk::kCidPrefix, files_at);
    if (cid_at == std::string::npos || cid_at + kindesk::kCidLength > json.size()) {
        *error_out = "manifest file entry has no chunk CID";
        return false;
    }
    *cid_out = json.substr(cid_at, kindesk::kCidLength);
    if (!kindesk::isValidCid(*cid_out)) {
        *error_out = "manifest file chunk CID is malformed";
        return false;
    }
    return true;
}

std::string blobPathFor(const std::string& storage_dir, const std::string& cid) {
    return storage_dir + "/" + cid.substr(kindesk::kCidPrefixLength, 2) + "/" + cid;
}

bool hasEntryWithPrefix(const std::string& directory, const std::string& prefix) {
    std::error_code ec;
    for (std::filesystem::directory_iterator it(directory, ec), end; it != end; it.increment(ec)) {
        if (ec) {
            return false;
        }
        const std::string name = it->path().filename().string();
        if (name.rfind(prefix, 0) == 0) {
            return true;
        }
    }
    return false;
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

// ------------------------------------------------- 1. keys and recovery -----

void test_crypto_key_hierarchy_and_recovery_phrase() {
    const std::vector<std::string>& words = kindesk::recoveryWordlist();
    CHECK(words.size() == kindesk::kRecoveryWordlistSize);
    std::set<std::string> unique(words.begin(), words.end());
    CHECK(unique.size() == words.size());
    bool shape_ok = true;
    for (const std::string& word : words) {
        if (word.size() < 4 || word.size() > 7) {
            shape_ok = false;
            break;
        }
        for (const char c : word) {
            if (c < 'a' || c > 'z') {
                shape_ok = false;
                break;
            }
        }
    }
    CHECK(shape_ok);

    std::uint16_t index = 0;
    CHECK(kindesk::recoveryWordIndex(words[0], &index));
    CHECK(index == 0);
    CHECK(kindesk::recoveryWordIndex(words[2047], &index));
    CHECK(index == 2047);
    CHECK(!kindesk::recoveryWordIndex("notaword", &index));

    // Known SHA-256 vector.
    const std::string abc = "abc";
    CHECK(kindesk::sha256Hex(std::span<const std::uint8_t>(
              reinterpret_cast<const std::uint8_t*>(abc.data()), abc.size())) ==
          "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");

    std::string error;
    HouseholdRootKey root;
    REQUIRE(HouseholdRootKey::generate(root, &error));

    std::string phrase = root.toRecoveryPhrase();
    std::vector<std::string> phrase_words;
    {
        std::istringstream stream(phrase);
        std::string word;
        while (stream >> word) {
            phrase_words.push_back(word);
        }
    }
    REQUIRE(phrase_words.size() == kindesk::kRecoveryWordCount);

    HouseholdRootKey recovered;
    REQUIRE(HouseholdRootKey::fromRecoveryPhrase(phrase, recovered, &error));
    CHECK(recovered.toRecoveryPhrase() == phrase);
    CHECK(std::memcmp(recovered.key().view().data(), root.key().view().data(), 32) == 0);

    // Normalisation: uppercase and irregular whitespace still recover.
    std::string noisy = "  ";
    for (std::size_t i = 0; i < phrase_words.size(); ++i) {
        if (i > 0) {
            noisy += "\t\n ";
        }
        std::string upper = phrase_words[i];
        for (char& c : upper) {
            if (c >= 'a' && c <= 'z') {
                c = static_cast<char>(c - 'a' + 'A');
            }
        }
        noisy += upper;
    }
    HouseholdRootKey from_noisy;
    CHECK(HouseholdRootKey::fromRecoveryPhrase(noisy, from_noisy, &error));
    CHECK(from_noisy.toRecoveryPhrase() == phrase);

    // One substituted word breaks the checksum.
    std::string tampered = phrase;
    const std::size_t first_space = tampered.find(' ');
    tampered.replace(0, first_space, words[(words[0] == phrase_words[0]) ? 1 : 0]);
    HouseholdRootKey from_tampered;
    CHECK(!HouseholdRootKey::fromRecoveryPhrase(tampered, from_tampered, &error));
    CHECK(!error.empty());

    // Wrong word count and unknown words are refused.
    HouseholdRootKey from_short;
    CHECK(!HouseholdRootKey::fromRecoveryPhrase("bala nela", from_short, &error));
    CHECK(!HouseholdRootKey::fromRecoveryPhrase(phrase + " bala", from_short, &error));

    HouseholdRootKey from_bytes;
    const std::vector<std::uint8_t> short_key(31, 0x11);
    CHECK(!HouseholdRootKey::fromBytes(short_key, from_bytes, &error));
    const std::vector<std::uint8_t> exact_key(32, 0x22);
    CHECK(HouseholdRootKey::fromBytes(exact_key, from_bytes, &error));
    CHECK(from_bytes.toRecoveryPhrase() != phrase);

    // Subkey hierarchy.
    SubKey backup1;
    SubKey backup2;
    SubKey sync1;
    REQUIRE(kindesk::deriveBackupKey(root, 1, backup1, &error));
    REQUIRE(kindesk::deriveBackupKey(root, 2, backup2, &error));
    REQUIRE(kindesk::deriveSyncEpochKey(root, 1, sync1, &error));
    CHECK(backup1.epoch == 1);
    CHECK(backup1.key_id != backup2.key_id);
    CHECK(std::memcmp(backup1.key.view().data(), backup2.key.view().data(), 32) != 0);
    CHECK(std::memcmp(backup1.key.view().data(), sync1.key.view().data(), 32) != 0);
    CHECK(backup1.key_id != sync1.key_id);

    SubKey rejected;
    CHECK(!kindesk::deriveBackupKey(root, 0, rejected, &error));
    CHECK(!kindesk::deriveSyncEpochKey(root, 0, rejected, &error));

    // Determinism: the same root and epoch derive the same key.
    SubKey backup1_again;
    REQUIRE(kindesk::deriveBackupKey(root, 1, backup1_again, &error));
    CHECK(backup1_again.key_id == backup1.key_id);
    CHECK(std::memcmp(backup1_again.key.view().data(), backup1.key.view().data(), 32) == 0);

    std::string topic;
    std::string auth_token;
    REQUIRE(kindesk::deriveTopicIdHex(root, topic, &error));
    REQUIRE(kindesk::deriveLocalAuthTokenHex(root, auth_token, &error));
    CHECK(topic.size() == 64);
    CHECK(auth_token.size() == 64);
    CHECK(topic != auth_token);
    for (const char c : topic) {
        const bool hex = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
        CHECK(hex);
    }

    HouseholdRootKey other_root;
    REQUIRE(HouseholdRootKey::generate(other_root, &error));
    std::string other_topic;
    REQUIRE(kindesk::deriveTopicIdHex(other_root, other_topic, &error));
    CHECK(other_topic != topic);

    // The phrase is key material: wipe every copy once it has been used.
    kindesk::wipeString(phrase);
    kindesk::wipeString(noisy);
    kindesk::wipeString(tampered);
    CHECK(phrase.empty());
}

// ------------------------------------------------- 2. AEAD envelope ---------

void test_aead_envelope_padding_and_tamper() {
    std::string error;
    HouseholdRootKey root;
    REQUIRE(HouseholdRootKey::generate(root, &error));
    SubKey kek;
    REQUIRE(kindesk::deriveBackupKey(root, 3, kek, &error));

    const std::size_t padded = 8192;
    const std::vector<std::uint8_t> small = bytesOf("synthetic-clinical-marker-9.87");
    const std::vector<std::uint8_t> large = syntheticBytes(5000, 11u);

    std::vector<std::uint8_t> sealed_small;
    std::vector<std::uint8_t> sealed_large;
    REQUIRE(kindesk::sealEnvelope(kek, EnvelopeKind::BackupChunk,
                                  std::span<const std::uint8_t>(small.data(), small.size()),
                                  padded, "kindesk:backup:db:0", sealed_small, &error));
    REQUIRE(kindesk::sealEnvelope(kek, EnvelopeKind::BackupChunk,
                                  std::span<const std::uint8_t>(large.data(), large.size()),
                                  padded, "kindesk:backup:db:0", sealed_large, &error));

    // Fixed-size padding: identical sealed length regardless of plaintext size.
    CHECK(sealed_small.size() == kindesk::sealedEnvelopeSize(padded));
    CHECK(sealed_large.size() == sealed_small.size());
    CHECK(!containsBytes(sealed_small, "synthetic-clinical-marker"));
    CHECK(sealed_small != sealed_large);

    EnvelopeHeader header;
    REQUIRE(kindesk::inspectEnvelopeHeader(sealed_small, header, &error));
    CHECK(header.version == 1);
    CHECK(header.kind == EnvelopeKind::BackupChunk);
    CHECK(header.epoch == 3);
    CHECK(header.key_id == kek.key_id);

    SecretBytes opened;
    REQUIRE(kindesk::unsealEnvelope(kek, EnvelopeKind::BackupChunk, sealed_small,
                                    "kindesk:backup:db:0", opened, &error));
    CHECK(std::vector<std::uint8_t>(opened.view().begin(), opened.view().end()) == small);

    REQUIRE(kindesk::unsealEnvelope(kek, EnvelopeKind::BackupChunk, sealed_large,
                                    "kindesk:backup:db:0", opened, &error));
    CHECK(opened.size() == large.size());
    CHECK(std::memcmp(opened.data(), large.data(), large.size()) == 0);

    // Wrong AAD, kind, epoch and key id all fail closed.
    CHECK(!kindesk::unsealEnvelope(kek, EnvelopeKind::BackupChunk, sealed_small,
                                   "kindesk:backup:db:1", opened, &error));
    CHECK(!kindesk::unsealEnvelope(kek, EnvelopeKind::BackupManifest, sealed_small,
                                   "kindesk:backup:db:0", opened, &error));
    SubKey other_epoch;
    REQUIRE(kindesk::deriveBackupKey(root, 4, other_epoch, &error));
    CHECK(!kindesk::unsealEnvelope(other_epoch, EnvelopeKind::BackupChunk, sealed_small,
                                   "kindesk:backup:db:0", opened, &error));

    // Every single-byte tamper in the ciphertext is rejected.
    bool tamper_rejected = true;
    for (std::size_t offset : {std::size_t{31}, std::size_t{95}, std::size_t{200},
                               sealed_small.size() - 1}) {
        std::vector<std::uint8_t> tampered = sealed_small;
        tampered[offset] = static_cast<std::uint8_t>(tampered[offset] ^ 0x01);
        SecretBytes rejected;
        if (kindesk::unsealEnvelope(kek, EnvelopeKind::BackupChunk, tampered,
                                    "kindesk:backup:db:0", rejected, &error)) {
            tamper_rejected = false;
        }
    }
    CHECK(tamper_rejected);

    // Truncated objects and undersized padding requests are refused.
    std::vector<std::uint8_t> truncated(sealed_small.begin(),
                                        sealed_small.begin() + static_cast<long>(60));
    CHECK(!kindesk::inspectEnvelopeHeader(truncated, header, &error));
    std::vector<std::uint8_t> impossible;
    CHECK(!kindesk::sealEnvelope(kek, EnvelopeKind::BackupChunk,
                                 std::span<const std::uint8_t>(large.data(), large.size()),
                                 16, "aad", impossible, &error));
}

// --------------------------------------- 3. dedup and epoch rotation -------

void test_backup_dedup_and_epoch_rotation() {
    TempDir scratch("/tmp/kd-backup-XXXXXX");
    REQUIRE(!scratch.path().empty());

    const std::string vault_dir = scratch.path() + "/vault";
    const std::string storage_dir = scratch.path() + "/storage";
    const std::string restore_dir = scratch.path() + "/restore";

    std::vector<SyntheticFile> files;
    files.push_back({"synthetic-member-0001/report.bin", syntheticBytes(700 * 1024, 3u)});
    files.push_back({"synthetic-member-0001/note.txt", bytesOf("synthetic note\n")});

    SyntheticVault vault;
    REQUIRE(buildSyntheticVault(vault_dir, 300 * 1024, files, &vault));

    std::string error;
    HouseholdRootKey root;
    REQUIRE(HouseholdRootKey::generate(root, &error));
    LocalDirStorageAdapter storage(storage_dir);
    const std::size_t chunk_size = 64 * 1024;

    BackupResult first;
    {
        BackupManager manager(storage, root, 1, chunk_size);
        REQUIRE(manager.createBackupFromSnapshotJson(vault.snapshot_json, vault_dir, first,
                                                     error));
    }
    CHECK(first.epoch == 1);
    CHECK(first.files_count == 2);
    CHECK(first.db_chunks >= 4);
    CHECK(kindesk::isValidCid(first.manifest_cid));
    CHECK(first.chunks_reused == 0);
    CHECK(first.chunks_uploaded == first.db_chunks + 12);

    // Restore into a fresh directory and compare byte for byte.
    {
        BackupManager manager(storage, root, 1, chunk_size);
        RestoreResult restored;
        REQUIRE(manager.restoreBackupToDir(first.manifest_cid, restore_dir, 1, restored,
                                           error));
        CHECK(restored.epoch == 1);
        CHECK(restored.db_size == vault.db_bytes.size());
        CHECK(restored.files_restored == 2);
        std::string mismatch;
        CHECK(compareRestored(vault, restore_dir, &mismatch));
        if (!mismatch.empty()) {
            reportFailure(__FILE__, __LINE__, mismatch);
        }
    }

    // A second backup seeded from the first manifest reuses every file chunk.
    {
        BackupManager manager(storage, root, 1, chunk_size);
        REQUIRE(manager.loadDedupFromManifest(first.manifest_cid, error));
        BackupResult second;
        REQUIRE(manager.createBackupFromSnapshotJson(vault.snapshot_json, vault_dir, second,
                                                     error));
        CHECK(second.chunks_reused == 12);
        CHECK(second.chunks_uploaded == second.db_chunks);
        CHECK(second.manifest_cid != first.manifest_cid);
    }

    // A corrupted cached chunk must never be reused: dedup verifies the stored
    // blob before trusting the cache, so the whole file is re-uploaded cleanly.
    {
        SubKey kek;
        REQUIRE(kindesk::deriveBackupKey(root, 1, kek, &error));
        std::string chunk_cid;
        REQUIRE(firstFileChunkCid(storage, first.manifest_cid, kek, &chunk_cid, &error));
        const std::string chunk_path = blobPathFor(storage_dir, chunk_cid);
        std::vector<std::uint8_t> original;
        REQUIRE(readFileBytes(chunk_path, &original));
        std::vector<std::uint8_t> corrupted = original;
        corrupted[corrupted.size() / 2] =
            static_cast<std::uint8_t>(corrupted[corrupted.size() / 2] ^ 0xff);
        REQUIRE(writePrivateFile(chunk_path, corrupted));
        CHECK(!storage.verifyBlob(chunk_cid));

        BackupManager manager(storage, root, 1, chunk_size);
        REQUIRE(manager.loadDedupFromManifest(first.manifest_cid, error));
        BackupResult repaired;
        REQUIRE(manager.createBackupFromSnapshotJson(vault.snapshot_json, vault_dir, repaired,
                                                     error));
        // The 700 KiB report (11 chunks) is re-uploaded; the small note is reused.
        CHECK(repaired.chunks_reused == 1);
        CHECK(repaired.chunks_uploaded == repaired.db_chunks + 11);

        const std::string repaired_target = scratch.path() + "/restore-repaired";
        RestoreResult restored;
        REQUIRE(manager.restoreBackupToDir(repaired.manifest_cid, repaired_target, 1, restored,
                                           error));
        std::string mismatch;
        CHECK(compareRestored(vault, repaired_target, &mismatch));
        if (!mismatch.empty()) {
            reportFailure(__FILE__, __LINE__, mismatch);
        }
    }

    // Epoch rotation: forward-only revocation.
    BackupResult rotated;
    {
        BackupManager manager(storage, root, 2, chunk_size);
        REQUIRE(manager.createBackupFromSnapshotJson(vault.snapshot_json, vault_dir, rotated,
                                                     error));
    }
    CHECK(rotated.epoch == 2);

    {
        BackupManager manager(storage, root, 1, chunk_size);
        RestoreResult restored;
        const std::string rotated_target = scratch.path() + "/restore-epoch2";
        REQUIRE(manager.restoreBackupToDir(rotated.manifest_cid, rotated_target, 1, restored,
                                           error));
        CHECK(restored.epoch == 2);

        // The old epoch manifest is refused once epoch 2 is the floor.
        const std::string stale_target = scratch.path() + "/restore-stale";
        RestoreResult refused;
        CHECK(!manager.restoreBackupToDir(first.manifest_cid, stale_target, 2, refused,
                                          error));
        CHECK(!error.empty());
        CHECK(!std::filesystem::exists(stale_target + "/kindesk.db"));

        // A restore never clobbers a live vault.
        RestoreResult clobber;
        CHECK(!manager.restoreBackupToDir(first.manifest_cid, restore_dir, 1, clobber,
                                          error));
    }

    // A manifest CID that is not a manifest at all is refused.
    {
        BackupManager manager(storage, root, 1, chunk_size);
        RestoreResult restored;
        CHECK(!manager.restoreBackupToDir("kdc1_" + std::string(64, '0'),
                                          scratch.path() + "/restore-bogus", 1, restored,
                                          error));
    }

    // The optional local "latest manifest" pointer round-trips and is strictly
    // validated; restore never depends on it.
    {
        std::string pointer_error;
        CHECK(storage.saveLatestManifestCid(first.manifest_cid, pointer_error));
        std::string loaded;
        CHECK(storage.loadLatestManifestCid(loaded, pointer_error));
        CHECK(loaded == first.manifest_cid);
        CHECK(!storage.saveLatestManifestCid("not-a-cid", pointer_error));
        // A refused write leaves the previous pointer intact.
        CHECK(storage.loadLatestManifestCid(loaded, pointer_error));
        CHECK(loaded == first.manifest_cid);
    }
}

// --------------------------------------- 4. no plaintext egress ------------

void test_no_plaintext_egress_byte_scan() {
    TempDir scratch("/tmp/kd-egress-XXXXXX");
    REQUIRE(!scratch.path().empty());

    const std::string vault_dir = scratch.path() + "/vault";
    const std::string storage_dir = scratch.path() + "/storage";

    const std::string patient_marker = "SYNTHETIC-PATIENT-ZZZ";
    const std::string value_marker = "9.87 synthetic units";
    const std::string title_marker = "synthetic-report-title";

    std::vector<SyntheticFile> files;
    std::vector<std::uint8_t> report = syntheticBytes(120 * 1024, 5u);
    const std::vector<std::uint8_t> marker_bytes = bytesOf(patient_marker + value_marker);
    std::copy(marker_bytes.begin(), marker_bytes.end(), report.begin() + 1024);
    files.push_back({title_marker + ".pdf", report});

    SyntheticVault vault;
    REQUIRE(buildSyntheticVault(vault_dir, 200 * 1024, files, &vault, patient_marker));

    std::string error;
    HouseholdRootKey root;
    REQUIRE(HouseholdRootKey::generate(root, &error));
    LocalDirStorageAdapter storage(storage_dir);
    const std::size_t chunk_size = 64 * 1024;

    BackupResult result;
    {
        BackupManager manager(storage, root, 1, chunk_size);
        REQUIRE(manager.createBackupFromSnapshotJson(vault.snapshot_json, vault_dir, result,
                                                     error));
    }

    const std::vector<std::string> cids = storage.listAllCids();
    CHECK(!cids.empty());
    CHECK(cids.size() == result.chunks_uploaded + 1);

    bool names_opaque = true;
    bool no_plaintext = true;
    bool uniform_chunks = true;
    for (const std::string& cid : cids) {
        if (!kindesk::isValidCid(cid)) {
            names_opaque = false;
        }
        std::vector<std::uint8_t> blob;
        if (!storage.getBlob(cid, blob, error)) {
            no_plaintext = false;
            continue;
        }
        if (containsBytes(blob, patient_marker) || containsBytes(blob, value_marker) ||
            containsBytes(blob, title_marker)) {
            no_plaintext = false;
        }
        if (cid != result.manifest_cid &&
            blob.size() != kindesk::sealedEnvelopeSize(chunk_size)) {
            uniform_chunks = false;
        }
    }
    CHECK(names_opaque);
    CHECK(no_plaintext);
    CHECK(uniform_chunks);

    // No storage path may echo a vault path, a file name or a member id.
    bool paths_opaque = true;
    for (const auto& entry : std::filesystem::recursive_directory_iterator(storage_dir)) {
        const std::string name = entry.path().filename().string();
        if (entry.is_directory()) {
            if (name.size() != 2) {
                paths_opaque = false;
            }
            continue;
        }
        if (!kindesk::isValidCid(name)) {
            paths_opaque = false;
        }
    }
    CHECK(paths_opaque);
}

// --------------------------------------- 5. real engine E2E ----------------

const char kSeedScript[] = R"PY(
import sys
from pathlib import Path

from backend.db import init_db
from backend.demo_seed import reset_demo_family
from backend.vault import init_vault

data_dir = Path(sys.argv[1])
init_vault(data_dir)
db_path = data_dir / "kindesk.db"
init_db(db_path)
reset_demo_family(db_path, data_dir)

extra = data_dir / "files" / "synthetic-extra"
extra.mkdir(parents=True, exist_ok=True)
(extra / "note.txt").write_bytes(b"synthetic phase1b payload\n" * 64)
print("seeded")
)PY";

const char kDumpScript[] = R"PY(
import hashlib
import json
import os
import sys
from pathlib import Path

from backend.backup import canonical_db_dump

data_dir = Path(sys.argv[1])
files = {}
root = data_dir / "files"
for path in sorted(root.rglob("*")):
    if path.is_file():
        rel = path.relative_to(root).as_posix()
        files[rel] = {
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "mode": format(os.stat(path).st_mode & 0o777, "04o"),
        }
print(json.dumps({"db": canonical_db_dump(data_dir / "kindesk.db"), "files": files},
                 sort_keys=True))
)PY";

void test_real_engine_backup_wipe_restore_e2e() {
    const std::string python = resolveConfigured("KINDESK_PYTHON_BIN", KINDESK_PYTHON_BIN);
    const std::string repo = resolveConfigured("KINDESK_REPO_ROOT", KINDESK_REPO_ROOT);
    if (python.empty() || repo.empty()) {
        reportFailure(__FILE__, __LINE__,
                      "KINDESK_PYTHON_BIN / KINDESK_REPO_ROOT are unset; configure them with "
                      "-DKINDESK_PYTHON_BIN=... -DKINDESK_REPO_ROOT=...");
        return;
    }

    TempDir scratch("/tmp/kd-e2e-XXXXXX");
    REQUIRE(!scratch.path().empty());
    const std::string vault_a = scratch.path() + "/vault-a";
    const std::string vault_b = scratch.path() + "/vault-b";
    const std::string storage_dir = scratch.path() + "/storage";
    const std::string scripts_dir = scratch.path() + "/scripts";
    ::mkdir(scripts_dir.c_str(), 0700);

    const std::string seed_script = scripts_dir + "/seed.py";
    const std::string dump_script = scripts_dir + "/dump.py";
    REQUIRE(writePrivateFile(seed_script, bytesOf(kSeedScript)));
    REQUIRE(writePrivateFile(dump_script, bytesOf(kDumpScript)));

    std::string error;
    std::string output;
    REQUIRE(runCommand(python, {"-c", "import backend"}, repo, &output, &error));
    REQUIRE(runCommand(python, {seed_script, vault_a}, repo, &output, &error));

    std::uint16_t port = 0;
    REQUIRE(pickFreeLoopbackPort(&port));

    kindesk::EngineConfig config;
    config.python_executable = python;
    config.working_dir = repo;
    config.data_dir = vault_a;
    config.uds_path = vault_a + "/run/control.sock";
    config.port = port;
    config.auth_passphrase = kSyntheticPassphrase;
    config.startup_timeout_ms = 60000;
    config.shutdown_timeout_ms = 20000;

    std::string manifest_cid;
    std::string recovery_phrase;
    {
        kindesk::EngineSupervisor supervisor(config);
        if (!supervisor.start(error)) {
            reportFailure(__FILE__, __LINE__, "engine failed to start: " + error);
            return;
        }

        std::string error_out;
        HouseholdRootKey root;
        REQUIRE(HouseholdRootKey::generate(root, &error_out));
        recovery_phrase = root.toRecoveryPhrase();

        LocalDirStorageAdapter storage(storage_dir);
        BackupManager manager(storage, root, 1);
        BackupResult result;
        if (!manager.createBackupFromEngine(supervisor, result, error_out)) {
            reportFailure(__FILE__, __LINE__, "createBackupFromEngine failed: " + error_out);
            supervisor.stop();
            return;
        }
        manifest_cid = result.manifest_cid;
        CHECK(kindesk::isValidCid(manifest_cid));
        CHECK(result.files_count > 0);
        CHECK(result.db_chunks > 0);

        // The staging directory must never survive the backup.
        const std::string snapshots_root = vault_a + "/tmp/snapshots";
        if (std::filesystem::exists(snapshots_root)) {
            CHECK(std::filesystem::is_empty(snapshots_root));
        }

        CHECK(supervisor.stop());
    }

    // Capture the pre-wipe state from the now-quiescent vault.
    std::string dump_before;
    REQUIRE(runCommand(python, {dump_script, vault_a}, repo, &dump_before, &error));
    CHECK(!dump_before.empty());
    // The synthetic demo family really was in the vault that was backed up.
    CHECK(dump_before.find("Aarav Verma") != std::string::npos);
    CHECK(dump_before.find("synthetic-extra/note.txt") != std::string::npos);

    // Wipe vault A completely.
    std::error_code ec;
    std::filesystem::remove_all(vault_a, ec);
    CHECK(!std::filesystem::exists(vault_a));

    // Recover the household key from nothing but the 24-word phrase.
    HouseholdRootKey recovered;
    REQUIRE(HouseholdRootKey::fromRecoveryPhrase(recovery_phrase, recovered, &error));
    {
        std::string recovered_phrase = recovered.toRecoveryPhrase();
        CHECK(recovered_phrase == recovery_phrase);
        kindesk::wipeString(recovered_phrase);
    }
    kindesk::wipeString(recovery_phrase);

    LocalDirStorageAdapter storage(storage_dir);
    {
        BackupManager manager(storage, recovered, 1);
        RestoreResult restored;
        if (!manager.restoreBackupToDir(manifest_cid, vault_b, 1, restored, error)) {
            reportFailure(__FILE__, __LINE__, "restoreBackupToDir failed: " + error);
            return;
        }
        CHECK(restored.epoch == 1);
        CHECK(restored.files_restored > 0);
    }

    std::string dump_after;
    REQUIRE(runCommand(python, {dump_script, vault_b}, repo, &dump_after, &error));
    CHECK(dump_after == dump_before);
    if (dump_after != dump_before) {
        reportFailure(__FILE__, __LINE__,
                      "restored vault is not row-identical to the pre-wipe vault");
    }

    // A different household key must not be able to open the backup.
    {
        HouseholdRootKey stranger;
        REQUIRE(HouseholdRootKey::generate(stranger, &error));
        BackupManager manager(storage, stranger, 1);
        RestoreResult refused;
        CHECK(!manager.restoreBackupToDir(manifest_cid, scratch.path() + "/vault-stranger", 1,
                                          refused, error));
    }

    // The restored vault must boot a real engine.
    kindesk::EngineConfig restored_config = config;
    restored_config.data_dir = vault_b;
    restored_config.uds_path = vault_b + "/run/control.sock";
    std::uint16_t restored_port = 0;
    REQUIRE(pickFreeLoopbackPort(&restored_port));
    restored_config.port = restored_port;

    kindesk::EngineSupervisor restored_supervisor(restored_config);
    if (!restored_supervisor.start(error)) {
        reportFailure(__FILE__, __LINE__, "restored engine failed to start: " + error);
        return;
    }
    const std::string status = restored_supervisor.statusJson();
    CHECK(status.find("\"health_ok\":true") != std::string::npos);
    CHECK(restored_supervisor.stop());
}

// --------------------------------- 6. atomic restore on a corrupt chunk -----

void test_restore_is_atomic_when_a_chunk_is_corrupt() {
    TempDir scratch("/tmp/kd-atomic-XXXXXX");
    REQUIRE(!scratch.path().empty());

    const std::string vault_dir = scratch.path() + "/vault";
    const std::string storage_dir = scratch.path() + "/storage";

    std::vector<SyntheticFile> files;
    files.push_back({"synthetic-member-0001/report.bin", syntheticBytes(200 * 1024, 13u)});
    files.push_back({"synthetic-member-0001/note.txt", bytesOf("synthetic note\n")});

    SyntheticVault vault;
    REQUIRE(buildSyntheticVault(vault_dir, 120 * 1024, files, &vault));

    std::string error;
    HouseholdRootKey root;
    REQUIRE(HouseholdRootKey::generate(root, &error));
    LocalDirStorageAdapter storage(storage_dir);
    const std::size_t chunk_size = 64 * 1024;

    BackupResult backup;
    {
        BackupManager manager(storage, root, 1, chunk_size);
        REQUIRE(manager.createBackupFromSnapshotJson(vault.snapshot_json, vault_dir, backup,
                                                     error));
    }

    SubKey kek;
    REQUIRE(kindesk::deriveBackupKey(root, 1, kek, &error));
    std::string chunk_cid;
    REQUIRE(firstFileChunkCid(storage, backup.manifest_cid, kek, &chunk_cid, &error));
    const std::string chunk_path = blobPathFor(storage_dir, chunk_cid);
    std::vector<std::uint8_t> original;
    REQUIRE(readFileBytes(chunk_path, &original));
    std::vector<std::uint8_t> corrupted = original;
    corrupted[corrupted.size() / 2] =
        static_cast<std::uint8_t>(corrupted[corrupted.size() / 2] ^ 0xff);

    // ---- Case B: the target directory already exists ----
    const std::string target_b = scratch.path() + "/target-b";
    std::error_code ec;
    std::filesystem::create_directory(target_b, ec);
    REQUIRE(std::filesystem::is_directory(target_b));
    REQUIRE(::chmod(target_b.c_str(), 0700) == 0);

    REQUIRE(writePrivateFile(chunk_path, corrupted));
    {
        BackupManager manager(storage, root, 1, chunk_size);
        RestoreResult restored;
        CHECK(!manager.restoreBackupToDir(backup.manifest_cid, target_b, 1, restored, error));
        CHECK(!error.empty());
    }
    CHECK(!std::filesystem::exists(target_b + "/kindesk.db"));
    CHECK(!std::filesystem::exists(target_b + "/files"));
    CHECK(!hasEntryWithPrefix(target_b, ".restore-staging-"));

    // Repair storage and retry into the SAME directory: it must succeed.
    REQUIRE(writePrivateFile(chunk_path, original));
    {
        BackupManager manager(storage, root, 1, chunk_size);
        RestoreResult restored;
        REQUIRE(manager.restoreBackupToDir(backup.manifest_cid, target_b, 1, restored, error));
        CHECK(restored.epoch == 1);
        CHECK(restored.files_restored == 2);
        std::string mismatch;
        CHECK(compareRestored(vault, target_b, &mismatch));
        if (!mismatch.empty()) {
            reportFailure(__FILE__, __LINE__, mismatch);
        }
    }
    CHECK(!hasEntryWithPrefix(target_b, ".restore-staging-"));

    // ---- Case A: the target directory does not exist ----
    const std::string target_a = scratch.path() + "/target-a";
    REQUIRE(writePrivateFile(chunk_path, corrupted));
    {
        BackupManager manager(storage, root, 1, chunk_size);
        RestoreResult restored;
        CHECK(!manager.restoreBackupToDir(backup.manifest_cid, target_a, 1, restored, error));
        CHECK(!error.empty());
    }
    CHECK(!std::filesystem::exists(target_a));
    CHECK(!hasEntryWithPrefix(scratch.path(), ".kindesk-restore-"));

    REQUIRE(writePrivateFile(chunk_path, original));
    {
        BackupManager manager(storage, root, 1, chunk_size);
        RestoreResult restored;
        REQUIRE(manager.restoreBackupToDir(backup.manifest_cid, target_a, 1, restored, error));
        CHECK(restored.files_restored == 2);
        std::string mismatch;
        CHECK(compareRestored(vault, target_a, &mismatch));
        if (!mismatch.empty()) {
            reportFailure(__FILE__, __LINE__, mismatch);
        }
    }
    CHECK(!hasEntryWithPrefix(scratch.path(), ".kindesk-restore-"));
}

void test_failed_restore_keeps_the_live_vault() {
    TempDir scratch("/tmp/kd-replace-XXXXXX");
    REQUIRE(!scratch.path().empty());
    const std::string live = scratch.path() + "/vault";
    const std::string staged = live + ".restore-incoming";
    const std::string marker = "/marker";
    std::vector<std::uint8_t> bytes;
    std::string error;

    REQUIRE(::mkdir(live.c_str(), 0700) == 0);
    REQUIRE(writePrivateFile(live + marker, bytesOf("old")));

    // Nothing staged (the download failed): the live vault is untouched.
    CHECK(!kindesk::replaceDirectory(staged, live, error));
    CHECK(!error.empty());
    REQUIRE(readFileBytes(live + marker, &bytes));
    CHECK(bytes == bytesOf("old"));

    // Staged: exchanged, with the previous vault left for the caller.
    REQUIRE(::mkdir(staged.c_str(), 0700) == 0);
    REQUIRE(writePrivateFile(staged + marker, bytesOf("new")));
    REQUIRE(kindesk::replaceDirectory(staged, live, error));
    REQUIRE(readFileBytes(live + marker, &bytes));
    CHECK(bytes == bytesOf("new"));
    REQUIRE(readFileBytes(staged + marker, &bytes));
    CHECK(bytes == bytesOf("old"));

    // No live vault (a fresh or already emptied device): moved into place.
    const std::string fresh = scratch.path() + "/fresh";
    REQUIRE(kindesk::replaceDirectory(staged, fresh, error));
    CHECK(!std::filesystem::exists(staged));
    REQUIRE(readFileBytes(fresh + marker, &bytes));
    CHECK(bytes == bytesOf("old"));

    // A symlink is never replaced.
    const std::string link = scratch.path() + "/link";
    REQUIRE(::symlink(live.c_str(), link.c_str()) == 0);
    CHECK(!kindesk::replaceDirectory(fresh, link, error));
    CHECK(std::filesystem::is_symlink(link));
    CHECK(std::filesystem::exists(fresh + marker));
}

// --------------------------- 7. cryptographic epoch isolation + recovery ---

void test_epoch_key_isolation_and_recovery() {
    TempDir scratch("/tmp/kd-epoch-XXXXXX");
    REQUIRE(!scratch.path().empty());

    const std::string vault_dir = scratch.path() + "/vault";
    const std::string storage_dir = scratch.path() + "/storage";

    std::vector<SyntheticFile> files;
    files.push_back({"synthetic-member-0001/report.bin", syntheticBytes(150 * 1024, 17u)});
    SyntheticVault vault;
    REQUIRE(buildSyntheticVault(vault_dir, 100 * 1024, files, &vault));

    std::string error;
    HouseholdRootKey root;
    REQUIRE(HouseholdRootKey::generate(root, &error));
    LocalDirStorageAdapter storage(storage_dir);
    const std::size_t chunk_size = 64 * 1024;

    // Epoch 1 is a random key shared by device A and device B.
    kindesk::EpochKey epoch1;
    REQUIRE(kindesk::generateEpochKey(1, epoch1, &error));
    kindesk::EpochKey epoch1_for_b;
    epoch1_for_b.epoch = epoch1.epoch;
    epoch1_for_b.secret = epoch1.secret.clone();

    kindesk::EpochKeyring keyring_a;
    kindesk::EpochKeyring keyring_b;
    REQUIRE(keyring_a.addEpochKey(std::move(epoch1)));
    REQUIRE(keyring_b.addEpochKey(std::move(epoch1_for_b)));
    CHECK(keyring_a.latestEpoch() == 1);
    CHECK(keyring_b.latestEpoch() == 1);
    CHECK(keyring_a.find(1) != nullptr);
    CHECK(keyring_a.find(2) == nullptr);

    BackupResult backup1;
    {
        BackupManager manager(storage, keyring_a, 1, chunk_size);
        REQUIRE(manager.createBackupFromSnapshotJson(vault.snapshot_json, vault_dir, backup1,
                                                     error));
    }
    {
        BackupManager manager(storage, keyring_b, 1, chunk_size);
        RestoreResult restored;
        const std::string target = scratch.path() + "/restore-b1";
        REQUIRE(manager.restoreBackupToDir(backup1.manifest_cid, target, 1, restored, error));
        std::string mismatch;
        CHECK(compareRestored(vault, target, &mismatch));
    }

    // Device B is removed: device A rolls to a FRESH RANDOM epoch 2, sealed for
    // paper recovery only.
    kindesk::EpochKey epoch2;
    REQUIRE(kindesk::generateEpochKey(2, epoch2, &error));
    std::vector<std::uint8_t> sealed_epoch2;
    REQUIRE(kindesk::sealEpochKeyForRecovery(root, epoch2, sealed_epoch2, &error));
    REQUIRE(keyring_a.addEpochKey(std::move(epoch2)));
    CHECK(keyring_a.latestEpoch() == 2);
    CHECK(keyring_b.latestEpoch() == 1);

    // A random epoch key is not the deterministic root-derived one.
    {
        kindesk::EpochKey deterministic;
        REQUIRE(kindesk::deriveDeterministicEpochKey(root, 2, deterministic, &error));
        const kindesk::EpochKey* random_epoch2 = keyring_a.find(2);
        REQUIRE(random_epoch2 != nullptr);
        CHECK(std::memcmp(deterministic.secret.view().data(),
                          random_epoch2->secret.view().data(), 32) != 0);
    }

    BackupResult backup2;
    {
        BackupManager manager(storage, keyring_a, 2, chunk_size);
        REQUIRE(manager.createBackupFromSnapshotJson(vault.snapshot_json, vault_dir, backup2,
                                                     error));
    }
    CHECK(backup2.epoch == 2);

    // The removed device cannot restore epoch 2 — not even with a floor of 1.
    {
        BackupManager manager(storage, keyring_b, 1, chunk_size);
        RestoreResult restored;
        const std::string target = scratch.path() + "/restore-b2";
        CHECK(!manager.restoreBackupToDir(backup2.manifest_cid, target, 1, restored, error));
        CHECK(!error.empty());
        CHECK(!std::filesystem::exists(target));
    }

    // ... and cannot open an epoch-2 chunk or manifest with its epoch-1 key.
    {
        const kindesk::EpochKey* epoch1_key = keyring_b.find(1);
        REQUIRE(epoch1_key != nullptr);
        SubKey kek_b;
        REQUIRE(kindesk::deriveBackupSubKey(*epoch1_key, kek_b, &error));

        const kindesk::EpochKey* epoch2_key = keyring_a.find(2);
        REQUIRE(epoch2_key != nullptr);
        SubKey kek_a2;
        REQUIRE(kindesk::deriveBackupSubKey(*epoch2_key, kek_a2, &error));

        std::string chunk_cid;
        REQUIRE(firstFileChunkCid(storage, backup2.manifest_cid, kek_a2, &chunk_cid, &error));

        std::vector<std::uint8_t> chunk_blob;
        REQUIRE(storage.getBlob(chunk_cid, chunk_blob, error));
        const std::string aad = "kindesk:backup:file:" +
                                kindesk::sha256Hex(std::span<const std::uint8_t>(
                                    files[0].bytes.data(), files[0].bytes.size())) +
                                ":0";
        SecretBytes opened;
        CHECK(!kindesk::unsealEnvelope(kek_b, EnvelopeKind::BackupChunk, chunk_blob, aad, opened,
                                       &error));
        // Sanity: the owner's epoch-2 key does open the very same chunk.
        CHECK(kindesk::unsealEnvelope(kek_a2, EnvelopeKind::BackupChunk, chunk_blob, aad, opened,
                                      &error));

        std::vector<std::uint8_t> manifest_blob;
        REQUIRE(storage.getBlob(backup2.manifest_cid, manifest_blob, error));
        CHECK(!kindesk::unsealEnvelope(kek_b, EnvelopeKind::BackupManifest, manifest_blob,
                                       "kindesk:backup:manifest", opened, &error));
    }

    // The offline 24-word root key recovers the random epoch key and restores.
    {
        kindesk::EpochKey recovered;
        REQUIRE(kindesk::unsealEpochKeyForRecovery(root, sealed_epoch2, recovered, &error));
        CHECK(recovered.epoch == 2);

        kindesk::EpochKeyring keyring_owner;
        REQUIRE(keyring_owner.addEpochKey(std::move(recovered)));
        BackupManager manager(storage, keyring_owner, 2, chunk_size);
        RestoreResult restored;
        const std::string target = scratch.path() + "/restore-owner";
        REQUIRE(manager.restoreBackupToDir(backup2.manifest_cid, target, 1, restored, error));
        CHECK(restored.epoch == 2);
        std::string mismatch;
        CHECK(compareRestored(vault, target, &mismatch));
        if (!mismatch.empty()) {
            reportFailure(__FILE__, __LINE__, mismatch);
        }
    }

    // A different household cannot unseal the recovery envelope.
    {
        HouseholdRootKey stranger;
        REQUIRE(HouseholdRootKey::generate(stranger, &error));
        kindesk::EpochKey refused;
        CHECK(!kindesk::unsealEpochKeyForRecovery(stranger, sealed_epoch2, refused, &error));
        CHECK(!error.empty());
    }

    // Epoch 0 is never a valid epoch, and a keyring refuses duplicates.
    {
        kindesk::EpochKey refused;
        CHECK(!kindesk::generateEpochKey(0, refused, &error));
        CHECK(!kindesk::deriveDeterministicEpochKey(root, 0, refused, &error));
        kindesk::EpochKey duplicate;
        REQUIRE(kindesk::generateEpochKey(1, duplicate, &error));
        CHECK(!keyring_a.addEpochKey(std::move(duplicate)));
    }
}

// --------------------------------------- 8. strict JSON document parsing ---

void test_json_parser_rejects_malformed_documents() {
    TempDir scratch("/tmp/kd-json-XXXXXX");
    REQUIRE(!scratch.path().empty());

    const std::string vault_dir = scratch.path() + "/vault";
    const std::string storage_dir = scratch.path() + "/storage";

    std::vector<SyntheticFile> files;
    files.push_back({"synthetic-member-0001/note.txt", bytesOf("synthetic note\n")});
    SyntheticVault vault;
    REQUIRE(buildSyntheticVault(vault_dir, 32 * 1024, files, &vault));

    std::string error;
    HouseholdRootKey root;
    REQUIRE(HouseholdRootKey::generate(root, &error));
    LocalDirStorageAdapter storage(storage_dir);
    const std::size_t chunk_size = 64 * 1024;

    BackupManager manager(storage, root, 1, chunk_size);
    const auto runBackup = [&](const std::string& json, std::string* error_out) {
        BackupResult result;
        return manager.createBackupFromSnapshotJson(json, vault_dir, result, *error_out);
    };
    const auto rejected = [&](const std::string& json) {
        std::string parse_error;
        const bool ok = runBackup(json, &parse_error);
        return !ok && parse_error.find("malformed JSON") != std::string::npos;
    };
    const auto parses = [&](const std::string& json) {
        std::string parse_error;
        runBackup(json, &parse_error);
        return parse_error.find("malformed JSON") == std::string::npos;
    };

    // The untouched document still backs up.
    {
        std::string backup_error;
        CHECK(runBackup(vault.snapshot_json, &backup_error));
    }

    // RFC 8259 numbers only.
    for (const char* token : {"+1", "01", "1e", "1-e", "1.", ".5", "0x10", "-", "1.5e+"}) {
        CHECK(rejected(replaceDbSizeToken(vault.snapshot_json, token)));
    }
    CHECK(parses(replaceDbSizeToken(vault.snapshot_json, "0")));
    CHECK(parses(replaceDbSizeToken(vault.snapshot_json, "-0.5e+3")));

    // Unescaped control characters inside a string.
    CHECK(rejected(replaceCreatedAtToken(vault.snapshot_json,
                                         std::string("2026-01-01") + '\x01' + "T00:00:00")));

    // Surrogate pairs: a high surrogate must be followed by \u + low surrogate.
    CHECK(rejected(replaceCreatedAtToken(vault.snapshot_json, "\\ud800")));
    CHECK(rejected(replaceCreatedAtToken(vault.snapshot_json, "\\ud800\\u0041")));
    CHECK(rejected(replaceCreatedAtToken(vault.snapshot_json, "\\udc00")));
    CHECK(parses(replaceCreatedAtToken(vault.snapshot_json, "\\ud83d\\ude00")));
}

struct TestCase {
    const char* name;
    void (*fn)();
};

const TestCase kTests[] = {
    {"test_crypto_key_hierarchy_and_recovery_phrase",
     &test_crypto_key_hierarchy_and_recovery_phrase},
    {"test_aead_envelope_padding_and_tamper", &test_aead_envelope_padding_and_tamper},
    {"test_backup_dedup_and_epoch_rotation", &test_backup_dedup_and_epoch_rotation},
    {"test_no_plaintext_egress_byte_scan", &test_no_plaintext_egress_byte_scan},
    {"test_failed_restore_keeps_the_live_vault", &test_failed_restore_keeps_the_live_vault},
    {"test_restore_is_atomic_when_a_chunk_is_corrupt",
     &test_restore_is_atomic_when_a_chunk_is_corrupt},
    {"test_epoch_key_isolation_and_recovery", &test_epoch_key_isolation_and_recovery},
    {"test_json_parser_rejects_malformed_documents",
     &test_json_parser_rejects_malformed_documents},
    {"test_real_engine_backup_wipe_restore_e2e", &test_real_engine_backup_wipe_restore_e2e},
};

}  // namespace

int main(int argc, char** argv) {
    ::signal(SIGPIPE, SIG_IGN);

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
        const bool known = std::any_of(std::begin(kTests), std::end(kTests),
                                       [&name](const TestCase& test) {
                                           return name == test.name;
                                       });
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
