// Phase-1 cryptographic foundation for kindesk_core.
//
// Everything here is built on OpenSSL 3.0 (`EVP_*`, `RAND_bytes`,
// `EVP_KDF`/`HKDF`, `CRYPTO_memcmp`, `OPENSSL_cleanse`) — no deprecated 1.x API.
//
// Two rules hold for every type in this header:
//
//  1. Key material and intermediate plaintext live in `SecretBytes` /
//     `SecretKey32`, which are wiped with `OPENSSL_cleanse` on every exit path
//     (destroy, clear, move-assign).
//  2. Nothing derived from a name, a date or a title ever reaches an identifier:
//     topic ids, key ids and CIDs are hashes of key material or of sealed bytes.
#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <map>
#include <span>
#include <string>
#include <string_view>
#include <vector>

#include <openssl/crypto.h>  // OPENSSL_cleanse, CRYPTO_memcmp

namespace kindesk {

// ---------------------------------------------------------------- secrets --

/// A byte buffer that is wiped before its storage is released.
class SecretBytes {
public:
    SecretBytes() = default;
    explicit SecretBytes(std::size_t size);
    ~SecretBytes();

    SecretBytes(SecretBytes&& other) noexcept;
    SecretBytes& operator=(SecretBytes&& other) noexcept;
    SecretBytes(const SecretBytes&) = delete;
    SecretBytes& operator=(const SecretBytes&) = delete;

    /// Explicit, deliberate copy — the only way to duplicate secret bytes.
    SecretBytes clone() const;

    /// Replaces the contents with `data`.
    void assign(std::span<const std::uint8_t> data);
    /// Resizes to `size` zero bytes; the previous contents are wiped first.
    void resize(std::size_t size);
    /// Wipes and empties the buffer.
    void clear();

    std::size_t size() const { return bytes_.size(); }
    bool empty() const { return bytes_.empty(); }
    std::uint8_t* data() { return bytes_.data(); }
    const std::uint8_t* data() const { return bytes_.data(); }
    std::span<const std::uint8_t> view() const {
        return std::span<const std::uint8_t>(bytes_.data(), bytes_.size());
    }
    std::span<std::uint8_t> mutableView() {
        return std::span<std::uint8_t>(bytes_.data(), bytes_.size());
    }

private:
    void wipe();

    std::vector<std::uint8_t> bytes_;
};

/// A fixed 32-byte symmetric key that is wiped before destruction.
class SecretKey32 {
public:
    static constexpr std::size_t kSize = 32;

    SecretKey32();
    ~SecretKey32();

    SecretKey32(SecretKey32&& other) noexcept;
    SecretKey32& operator=(SecretKey32&& other) noexcept;
    SecretKey32(const SecretKey32&) = delete;
    SecretKey32& operator=(const SecretKey32&) = delete;

    SecretKey32 clone() const;

    /// Copies `bytes` in; refuses anything that is not exactly 32 bytes.
    bool assign(std::span<const std::uint8_t> bytes);
    void wipe();

    std::span<const std::uint8_t, kSize> view() const {
        return std::span<const std::uint8_t, kSize>(key_.data(), kSize);
    }

private:
    std::array<std::uint8_t, kSize> key_{};
};

/// Overwrites `len` bytes at `data` (a no-op for a null/empty range).
void wipeBytes(std::uint8_t* data, std::size_t len);

// ------------------------------------------------------- CSPRNG and hashes --

/// `RAND_bytes` from the OpenSSL CSPRNG.
bool randomBytes(std::uint8_t* out, std::size_t len, std::string* error_out);

/// Lowercase hex rendering.
std::string toHex(std::span<const std::uint8_t> data);

/// Strict hex decode: accepts upper- and lowercase hex digits, requires an even
/// length, and fails closed (leaving `out` empty) on any other character.
bool fromHex(std::string_view hex, std::vector<std::uint8_t>& out);

/// One-shot SHA-256.
std::array<std::uint8_t, 32> sha256(std::span<const std::uint8_t> data);
std::string sha256Hex(std::span<const std::uint8_t> data);

/// HKDF-SHA256 with an explicit salt and info string.
///
/// Domain-separates independent subkeys from one input keying material (the
/// pairing rendezvous topic, session id and directional AEAD keys, for
/// example). `out_len` must be non-zero and fit in `int`.
bool hkdfSha256WithSalt(std::span<const std::uint8_t> ikm, std::string_view salt,
                        std::string_view info, std::uint8_t* out, std::size_t out_len,
                        std::string* error_out);

/// Streaming SHA-256 for data that must never be buffered whole.
class Sha256Hasher {
public:
    Sha256Hasher();
    ~Sha256Hasher();

    Sha256Hasher(Sha256Hasher&& other) noexcept;
    Sha256Hasher& operator=(Sha256Hasher&& other) noexcept;
    Sha256Hasher(const Sha256Hasher&) = delete;
    Sha256Hasher& operator=(const Sha256Hasher&) = delete;

    bool update(std::span<const std::uint8_t> data);
    /// Finalises the digest. The hasher must not be reused afterwards.
    bool final(std::array<std::uint8_t, 32>& out);
    bool finalHex(std::string& hex_out);

private:
    struct evp_md_ctx_st* ctx_ = nullptr;
};

// ------------------------------------------- household root key + recovery --

/// Number of words in a recovery phrase (256-bit key + 8-bit checksum).
constexpr std::size_t kRecoveryWordCount = 24;
/// Size of the deterministic wordlist (11-bit indices).
constexpr std::size_t kRecoveryWordlistSize = 2048;

/// The deterministic 2048-word list: 32 first syllables × 64 second
/// syllables, every word 4–7 lowercase ASCII characters, no duplicates.
const std::vector<std::string>& recoveryWordlist();

/// Index of `word` in `recoveryWordlist()`, or false when it is absent.
bool recoveryWordIndex(std::string_view word, std::uint16_t* index_out);

/// The household root key: the single secret every subkey is derived from.
class HouseholdRootKey {
public:
    /// Fresh 32 CSPRNG bytes.
    static bool generate(HouseholdRootKey& out, std::string* error_out);
    /// Adopts an existing 32-byte key (a paired device, a Keycard, a restore).
    static bool fromBytes(std::span<const std::uint8_t> bytes, HouseholdRootKey& out,
                          std::string* error_out);

    /// 24 lowercase words separated by single spaces.
    ///
    /// The returned string IS key material: callers must call
    /// `kindesk::wipeString()` (secret_wipe.hpp) on it as soon as it has been
    /// displayed or written down, and must never log it.
    std::string toRecoveryPhrase() const;
    /// Inverse of `toRecoveryPhrase()`; the checksum is verified in constant
    /// time and every temporary buffer is wiped.
    static bool fromRecoveryPhrase(const std::string& phrase, HouseholdRootKey& out,
                                   std::string* error_out);

    const SecretKey32& key() const { return key_; }

private:
    SecretKey32 key_;
};

// ------------------------------------------------------- subkey hierarchy --

struct SubKey {
    SecretKey32 key;
    std::array<std::uint8_t, 8> key_id{};
    std::uint32_t epoch = 0;
};

/// HKDF-SHA256 with the fixed domain salt `"kindesk-logos-v1"`.

/// An independent, per-epoch secret.
///
/// Epoch keys are what a *device* holds. They are generated randomly, so a
/// device removed at epoch N cannot derive epoch N+1: revocation is
/// cryptographic, not merely a policy check. The `HouseholdRootKey` stays
/// offline on paper and is used only to seal a new epoch key for recovery and
/// to derive keys in the deterministic single-device mode below.
struct EpochKey {
    std::uint32_t epoch = 0;
    SecretKey32 secret;
};

/// Fresh random 32-byte epoch key from the CSPRNG. `epoch` must be >= 1.
bool generateEpochKey(std::uint32_t epoch, EpochKey& out, std::string* error_out);

/// Deterministic epoch key, `HKDF(HouseholdRootKey, "kindesk:v1:epoch-key:" ||
/// be32(epoch))`, for the paper-phrase-only single-device mode.
///
/// WARNING: with this mode every past and future epoch key is derivable from
/// the `HouseholdRootKey` alone. A device that must be revocable without a full
/// root re-key MUST NOT hold the `HouseholdRootKey`; it must hold random
/// `EpochKey`s in an `EpochKeyring` instead.
bool deriveDeterministicEpochKey(const HouseholdRootKey& root, std::uint32_t epoch,
                                 EpochKey& out, std::string* error_out);

/// Backup key for `epoch_key.epoch`. `key_id` is the first 8 bytes of
/// `SHA-256("kindesk:v1:key-id:backup:" || be32(epoch) || key)`.
bool deriveBackupSubKey(const EpochKey& epoch_key, SubKey& out, std::string* error_out);

/// Messaging/sync epoch key for `epoch_key.epoch`.
bool deriveSyncSubKey(const EpochKey& epoch_key, SubKey& out, std::string* error_out);

/// File-transfer epoch key for `epoch_key.epoch`: independent of the sync key.
bool deriveFileSubKey(const EpochKey& epoch_key, SubKey& out, std::string* error_out);

/// AEAD key that seals a `KDB1` backup pointer: `HKDF-SHA256` over an epoch
/// key with the domain label `"kindesk/backup-pointer/v1"`.
bool deriveBackupPointerKey(const EpochKey& epoch_key, SecretKey32& key_out,
                           std::string* error_out);

/// AES-256-GCM with a caller-supplied 12-byte nonce and explicit AAD.
///
/// `sealed_out` is the ciphertext followed by the 16-byte GCM tag, so the
/// result is self-contained on the wire. Unlike `sealEnvelope`, this is a bare
/// AEAD seam for frame payloads that bind their own context as AAD.
bool sealAead(const SecretKey32& key, std::span<const std::uint8_t> nonce,
              std::span<const std::uint8_t> aad, std::span<const std::uint8_t> plaintext,
              std::vector<std::uint8_t>& sealed_out, std::string* error_out);

/// Inverse of `sealAead()`: authenticates and opens `sealed` (ciphertext ‖ tag).
bool openAead(const SecretKey32& key, std::span<const std::uint8_t> nonce,
              std::span<const std::uint8_t> aad, std::span<const std::uint8_t> sealed,
              SecretBytes& plaintext_out, std::string* error_out);

/// Backup key for `epoch` (>= 1), derived through `deriveDeterministicEpochKey`
/// so existing recovery-mode callers keep working.
bool deriveBackupKey(const HouseholdRootKey& root, std::uint32_t epoch, SubKey& out,
                     std::string* error_out);

/// Messaging/sync epoch key for `epoch` (>= 1), via `deriveDeterministicEpochKey`.
bool deriveSyncEpochKey(const HouseholdRootKey& root, std::uint32_t epoch, SubKey& out,
                        std::string* error_out);

/// Seals `epoch_key` under a KEK derived from `HouseholdRootKey`
/// (`info = "kindesk:v1:epoch-recovery-wrap"`), as an `EpochKeyRecovery`
/// envelope that binds the epoch in both its header and its AAD.
///
/// This is how the offline 24-word `HouseholdRootKey` recovers a *random*
/// epoch key that member devices hold but cannot derive.
bool sealEpochKeyForRecovery(const HouseholdRootKey& root, const EpochKey& epoch_key,
                             std::vector<std::uint8_t>& sealed_out, std::string* error_out);

/// Inverse of `sealEpochKeyForRecovery()`; fails closed on a wrong root, a
/// wrong kind, or a tampered envelope.
bool unsealEpochKeyForRecovery(const HouseholdRootKey& root,
                               std::span<const std::uint8_t> sealed, EpochKey& out,
                               std::string* error_out);

/// The set of epoch keys one device holds. Non-copyable; every key is wiped on
/// destruction. A device removed at epoch N keeps only the keys it was given,
/// so it can open nothing sealed under a later epoch.
class EpochKeyring {
public:
    EpochKeyring() = default;
    ~EpochKeyring();

    EpochKeyring(const EpochKeyring&) = delete;
    EpochKeyring& operator=(const EpochKeyring&) = delete;
    EpochKeyring(EpochKeyring&&) = default;
    EpochKeyring& operator=(EpochKeyring&&) = default;

    /// Adds `key`. Returns false for epoch 0 or when the epoch is already held.
    bool addEpochKey(EpochKey key);
    /// The key for `epoch`, or nullptr when this device does not hold it.
    const EpochKey* find(std::uint32_t epoch) const;
    /// The highest epoch held, or 0 when the keyring is empty.
    std::uint32_t latestEpoch() const;
    /// Every epoch this device holds, ascending. Lets a caller enumerate the
    /// keyring (for a full-keyring joiner invite) without copying key material.
    std::vector<std::uint32_t> epochs() const;
    std::size_t size() const { return keys_.size(); }
    /// Wipes and drops every key.
    void clear();

private:
    std::map<std::uint32_t, EpochKey> keys_;
};

// ------------------------------------------------ local passphrase auth ----

/// Default PBKDF2-HMAC-SHA256 iteration count for the local passphrase KDF.
constexpr std::uint32_t kDefaultPassphraseKdfIterations = 210000;
/// Floor below which the local passphrase KDF is refused.
constexpr std::uint32_t kMinPassphraseKdfIterations = 10000;
/// Ceiling above which the local passphrase KDF is refused. An auth file (or a
/// host configuration) can carry an arbitrary iteration count, so the count is
/// capped: a hostile value can never turn one unlock into an unbounded CPU burn.
constexpr std::uint32_t kMaxPassphraseKdfIterations = 10'000'000;

/// Derives a local state wrap SubKey and a 32-byte auth verifier from
/// `passphrase` and a 16+ byte random `salt` via PBKDF2-HMAC-SHA256 + HKDF-SHA256
/// domain separation (`"kindesk:v1:local-state-wrap"` and
/// `"kindesk:v1:local-auth-verifier"`).
///
/// Refuses an empty passphrase, a salt shorter than 16 bytes, or fewer than
/// `kMinPassphraseKdfIterations` iterations. The intermediate PBKDF2 output is
/// wiped on every exit path; on failure both outputs are wiped.
///
/// `wrap_key_out.epoch` is 1 and `wrap_key_out.key_id` is the first 8 bytes of
/// `SHA-256("kindesk:v1:key-id:local-state-wrap:" || be32(1) || key)`, so the
/// derived SubKey can be handed straight to `sealEnvelope` / `unsealEnvelope`.
bool deriveLocalAuthAndWrapKeys(std::string_view passphrase,
                                std::span<const std::uint8_t> salt, std::uint32_t iterations,
                                SubKey& wrap_key_out, std::array<std::uint8_t, 32>& verifier_out,
                                std::string* error_out);

/// Derives the deterministic 32-byte Ed25519 seed for the household's offline
/// rotation-authority keypair from `HouseholdRootKey`:
///   HKDF-SHA256(salt = "kindesk-v1-authority", ikm = root,
///               info = "kindesk:v1:household-authority-ed25519")
///
/// The private seed is NEVER persisted; it exists transiently only inside
/// `initializeHousehold()` (to record the public key) and `rotateEpoch()` (to
/// sign the rotation attestation).
bool deriveHouseholdAuthoritySeed(const HouseholdRootKey& root, SecretKey32& seed_out,
                                  std::string* error_out);

/// Opaque 64-hex-character messaging topic id (invariant 2: never derived from
/// a name, a date or a title).
bool deriveTopicIdHex(const HouseholdRootKey& root, std::string& hex_out,
                      std::string* error_out);

/// Opaque 64-hex-character local auth token.
bool deriveLocalAuthTokenHex(const HouseholdRootKey& root, std::string& hex_out,
                             std::string* error_out);

// ------------------------------------------------------------ KDL1 envelope --

enum class EnvelopeKind : std::uint8_t {
    BackupChunk = 1,
    BackupManifest = 2,
    SyncEvent = 3,
    /// A random `EpochKey` sealed for offline recovery under the
    /// `HouseholdRootKey`.
    EpochKeyRecovery = 4,
    /// The local device state (device seeds, epoch keyring, trusted roster,
    /// recovery-wrap CIDs) sealed under the passphrase-derived local wrap
    /// SubKey. Never leaves the device: it is never uploaded to Storage and
    /// never published to Messaging.
    LocalKeyringState = 5,
    /// One KDF1 file-transfer frame payload, sealed under the file subkey.
    FilePiece = 6,
};

struct EnvelopeHeader {
    std::uint8_t version = 0;
    EnvelopeKind kind = EnvelopeKind::BackupChunk;
    std::uint32_t epoch = 0;
    std::array<std::uint8_t, 8> key_id{};
};

/// `magic(4) + version(1) + kind(1) + epoch(4) + key_id(8) + wrap_nonce(12) +
/// wrapped_dek(32) + wrap_tag(16) + payload_nonce(12)`.
constexpr std::size_t kEnvelopeHeaderBytes = 90;
/// The 4-byte big-endian inner length prefix plus the payload GCM tag.
constexpr std::size_t kEnvelopeLengthPrefixBytes = 4;
constexpr std::size_t kEnvelopeTagBytes = 16;
/// Sanity cap on the padded inner plaintext of a single sealed object.
constexpr std::size_t kMaxPaddedPlaintextBytes = 16u << 20;  // 16 MiB

/// Every sealed object with the same padded size has exactly this length.
constexpr std::size_t sealedEnvelopeSize(std::size_t padded_plaintext_size) {
    return kEnvelopeHeaderBytes + kEnvelopeLengthPrefixBytes + padded_plaintext_size +
           kEnvelopeTagBytes;
}

/// Seals `plaintext` under a fresh random DEK, itself wrapped under `kek`.
///
/// `padded_plaintext_size` fixes the inner buffer length, so two objects with
/// the same padded size are indistinguishable by length on Storage.
bool sealEnvelope(const SubKey& kek, EnvelopeKind kind, std::span<const std::uint8_t> plaintext,
                  std::size_t padded_plaintext_size, std::string_view aad_context,
                  std::vector<std::uint8_t>& sealed_out, std::string* error_out);

/// Parses magic/version/kind/epoch/key_id without decrypting, so a restore can
/// derive the right epoch key before it holds one.
bool inspectEnvelopeHeader(std::span<const std::uint8_t> sealed, EnvelopeHeader& header_out,
                           std::string* error_out);

/// Opens a sealed object. Fails closed on a wrong kind, epoch, key id, tag, or
/// a single non-zero padding byte.
bool unsealEnvelope(const SubKey& kek, EnvelopeKind expected_kind,
                    std::span<const std::uint8_t> sealed, std::string_view aad_context,
                    SecretBytes& plaintext_out, std::string* error_out);

}  // namespace kindesk
