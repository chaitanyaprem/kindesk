// Phase-3a device identity, pairing, epoch distribution and signed sealed-event
// frames for kindesk_core.
//
// Everything here is built on the OpenSSL 3.0 EVP API — Ed25519 signatures,
// X25519 ECDH, HKDF-SHA256 and AES-256-GCM. No deprecated 1.x API is used.
//
// Invariants this file exists to hold:
//
//  * Invariant 1 — nothing here ever sees plaintext event JSON. A
//    `SignedSealedEvent` carries `sealed_envelope` (KDL1 ciphertext) and
//    nothing else; the frame only authenticates *who* sealed it and *which
//    topic* it belongs to.
//  * Invariant 2 — the device id is the first 16 hex characters of
//    `SHA-256(ed25519_pub)`: opaque, never derived from a name.
//  * Revocation is cryptographic. An epoch invite is sealed to one recipient's
//    X25519 public key, so a device removed at epoch N cannot open the invite
//    for epoch N+1 and cannot verify a frame signed under it.
//  * Every private key, shared secret, derived key and plaintext buffer is
//    wiped on every exit path (`SecretKey32`, `SecretBytes`, `wipeBytes`).
#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <map>
#include <span>
#include <string>
#include <vector>

#include "crypto.hpp"

namespace kindesk {

/// Derives the 32-byte Ed25519 public key from a raw 32-byte Ed25519 seed,
/// using OpenSSL's `EVP_PKEY_new_raw_private_key(EVP_PKEY_ED25519, ...)`.
bool deriveEd25519PublicKeyFromSeed(std::span<const std::uint8_t> seed32,
                                    std::array<std::uint8_t, 32>& pub_out,
                                    std::string* error_out);

/// Signs `message` with a raw 32-byte Ed25519 seed (pure Ed25519, no prehash).
bool signEd25519WithSeed(std::span<const std::uint8_t> seed32,
                         std::span<const std::uint8_t> message,
                         std::array<std::uint8_t, 64>& sig_out, std::string* error_out);

/// A device's long-lived signing and key-agreement identity.
///
/// Non-copyable and non-movable: the private keys are wiped by the destructor,
/// and a move would leave a second copy of the key material behind.
class DeviceIdentity {
public:
    using PublicKey32 = std::array<std::uint8_t, 32>;
    using Signature64 = std::array<std::uint8_t, 64>;

    DeviceIdentity();
    ~DeviceIdentity();

    DeviceIdentity(const DeviceIdentity&) = delete;
    DeviceIdentity& operator=(const DeviceIdentity&) = delete;
    DeviceIdentity(DeviceIdentity&&) = delete;
    DeviceIdentity& operator=(DeviceIdentity&&) = delete;

    /// Fills `out` with a fresh Ed25519 signing keypair and a fresh X25519
    /// key-agreement keypair.
    static bool generate(DeviceIdentity& out, std::string* error_out);

    /// Adopts two existing 32-byte private seeds instead of generating fresh
    /// ones, deriving each public key with
    /// `EVP_PKEY_new_raw_private_key` + `EVP_PKEY_get_raw_public_key`.
    ///
    /// Fails closed when a seed is not exactly 32 bytes or is all zero, and
    /// leaves `out` fully wiped on every failure path.
    static bool fromPrivateSeeds(std::span<const std::uint8_t> ed25519_seed,
                                 std::span<const std::uint8_t> x25519_seed, DeviceIdentity& out,
                                 std::string* error_out);

    /// Copies the two private seeds out, so a device can persist its identity
    /// inside an encrypted local state blob. Fails closed (leaving both outputs
    /// wiped) when this identity is uninitialized.
    bool exportPrivateSeeds(SecretKey32& ed25519_seed_out, SecretKey32& x25519_seed_out) const;

    /// Wipes both private keys and zeroes both public keys, returning this
    /// identity to its uninitialized state.
    void clear();

    /// First 16 lowercase hex characters of `SHA-256(ed25519_pub)`.
    std::string deviceIdHex() const;

    const PublicKey32& ed25519PublicKey() const { return ed25519_pub_; }
    const PublicKey32& x25519PublicKey() const { return x25519_pub_; }

    /// X25519 ECDH against `peer_x25519_pub`. The private key never leaves this
    /// class, and `shared_out` is wiped by its own destructor.
    bool deriveX25519Shared(const PublicKey32& peer_x25519_pub, SecretKey32& shared_out,
                            std::string* error_out) const;

    /// Ed25519 over `message` (pure Ed25519, no prehash).
    bool signEd25519(std::span<const std::uint8_t> message, Signature64& sig_out,
                     std::string* error_out) const;

    /// Verifies an Ed25519 signature. Returns false — never throws, never
    /// distinguishes "bad key" from "bad signature" — for every failure.
    static bool verifyEd25519(const PublicKey32& pubkey, std::span<const std::uint8_t> message,
                              const Signature64& sig);

    /// The public half of this identity, safe to hand to a peer.
    struct PublicPeer {
        PublicKey32 ed25519_pub{};
        PublicKey32 x25519_pub{};
        std::string device_id_hex;
        /// `0` = still active. `E >= 1` = revoked starting at epoch `E`: frames
        /// signed by this device at an epoch `< E` stay valid history, frames
        /// at `>= E` are refused. Revocation is per-peer and *epoch-scoped*, so
        /// removing a device never invalidates the history it wrote.
        std::uint32_t revoked_at_epoch = 0;
        /// The exact digests (see `computeSignedFrameDigest`) of the frames this
        /// peer authored **before** it was revoked. Empty while the peer is
        /// active, and empty for a revoked peer that never authored a frame.
        ///
        /// This is the frozen historical allowlist: a revoked device keeps the
        /// right to have its genuine past frames verified, and nothing else. It
        /// cannot seal and sign a *brand-new* epoch-`(E-1)` frame after removal
        /// and have it accepted, because that frame's digest is not in the set.
        std::vector<std::array<std::uint8_t, 32>> frozen_frame_digests;
    };

    PublicPeer publicPeer() const;

private:
    SecretKey32 ed25519_priv_;
    PublicKey32 ed25519_pub_{};
    SecretKey32 x25519_priv_;
    PublicKey32 x25519_pub_{};
};

/// The family devices this device accepts signed frames from.
///
/// Trust is keyed on the raw Ed25519 public key. Revocation is *epoch-scoped*:
/// `revokePeer(pub, E)` keeps the peer in the roster with `revoked_at_epoch = E`,
/// so the frames it signed at epochs `< E` still verify — a device removed at
/// epoch N must not take the household's history with it, and a device that
/// joins later must still be able to read what the removed device wrote before
/// it was removed. Frames at `>= E` are refused outright. `remove(pub)` remains
/// the hard erase for the cases where history must not be readable either.
class TrustedPeerSet {
public:
    /// Adds (or replaces) `peer`. The device id must match the public key.
    bool add(const DeviceIdentity::PublicPeer& peer, std::string* error_out);
    /// Hard-erases `ed25519_pub`. Returns true when a peer was actually removed.
    bool remove(const std::array<std::uint8_t, 32>& ed25519_pub);
    /// Marks `ed25519_pub` revoked from `revoked_at_epoch` onwards, keeping the
    /// peer in the roster so its earlier epochs still verify. Returns false for
    /// `revoked_at_epoch == 0` or when the peer is not in the roster.
    ///
    /// `frozen_frame_digests` is the exact set of frame digests this peer
    /// authored before removal (empty when it authored none). Revocation is
    /// monotonic: an already-revoked peer keeps its **earliest** revocation
    /// epoch, and the digests already recorded are preserved alongside the ones
    /// supplied here, so a peer that learns about the same removal twice never
    /// loses history and never widens the allowlist past what a trusted device
    /// attested as pre-removal.
    bool revokePeer(const std::array<std::uint8_t, 32>& ed25519_pub,
                    std::uint32_t revoked_at_epoch,
                    std::vector<std::array<std::uint8_t, 32>> frozen_frame_digests = {});
    bool contains(const std::array<std::uint8_t, 32>& ed25519_pub) const;
    /// True iff the peer is in the roster AND the frame's epoch precedes its
    /// revocation epoch (or it was never revoked).
    ///
    /// This is the *epoch* half of the check only; a caller verifying a frame
    /// must use `isTrustedForFrame`, which also enforces the frozen digest set.
    bool isTrustedForEpoch(const std::array<std::uint8_t, 32>& ed25519_pub,
                           std::uint32_t epoch) const;
    /// True iff this exact frame is trusted: the peer is in the roster and
    /// either still active, or revoked at a later epoch than `epoch` **and**
    /// `frame_digest` is one of the digests frozen at revocation time.
    bool isTrustedForFrame(const std::array<std::uint8_t, 32>& ed25519_pub, std::uint32_t epoch,
                           const std::array<std::uint8_t, 32>& frame_digest) const;
    /// True iff the peer is in the roster and has never been revoked.
    bool isCurrentlyActive(const std::array<std::uint8_t, 32>& ed25519_pub) const;
    /// Every peer in the roster, ordered by Ed25519 public key, revoked ones
    /// included with their `revoked_at_epoch`.
    std::vector<DeviceIdentity::PublicPeer> list() const;
    std::size_t size() const { return peers_.size(); }

private:
    std::map<std::array<std::uint8_t, 32>, DeviceIdentity::PublicPeer> peers_;
};

// ------------------------------------------------------------ KDP1 invites --

/// `"KDP1"` + version + epoch(4) + sender_ed25519_pub(32) + ephem_x25519_pub(32)
/// + nonce(12) + ciphertext_len(4) + ciphertext + tag(16) + signature(64).
constexpr std::size_t kInviteSignatureBytes = 64;
/// `topic_id_hex` (64 ASCII characters) + the 32-byte epoch secret.
constexpr std::size_t kInvitePlaintextBytes = 64 + 32;
constexpr std::size_t kTopicIdHexBytes = 64;

/// Seals `epoch_key` and `topic_id_hex` to exactly one recipient.
///
/// The content key is `HKDF-SHA256(salt = "kindesk-pair-v1", ikm = X25519 ECDH,
/// info = "kindesk:v1:epoch-invite:" || ephem_pub || recipient_x25519_pub ||
/// sender_ed25519_pub)`. The whole frame is signed by `sender`, so a recipient
/// that pins the sender's Ed25519 key rejects a substituted invite.
bool sealEpochInvite(const DeviceIdentity& sender,
                     const std::array<std::uint8_t, 32>& recipient_x25519_pub,
                     const EpochKey& epoch_key, const std::string& topic_id_hex,
                     std::vector<std::uint8_t>& invite_out, std::string* error_out);

/// Inverse of `sealEpochInvite()`. Fails closed on a wrong expected sender, a
/// tampered frame, a wrong recipient key, or a bad GCM tag.
bool unsealEpochInvite(const DeviceIdentity& recipient,
                       const std::array<std::uint8_t, 32>& expected_sender_ed25519_pub,
                       std::span<const std::uint8_t> invite, EpochKey& epoch_key_out,
                       std::string& topic_id_hex_out, std::string* error_out);

// ------------------------------------------------------------ KDP2 invites --

/// `"KDP2"` + version + sender_ed25519_pub(32) + ephem_x25519_pub(32) +
/// nonce(12) + ciphertext_len(4) + ciphertext + tag(16) + signature(64).
///
/// Identical hardening to `KDP1` (fresh ephemeral X25519, HKDF-SHA256,
/// AES-256-GCM with the header as AAD, Ed25519 signature verified before any
/// ECDH). The recipient's X25519 public key is bound into the HKDF info — the
/// signed header itself carries only the sender key, the ephemeral key, the
/// nonce and the ciphertext length — so an invite replayed at another device
/// derives a different content key and fails the GCM tag check.
///
/// The plaintext carries the *whole* household state a joiner needs rather than
/// a single epoch key: every epoch key, plus the full roster with each peer's
/// `revoked_at_epoch` **and** its frozen frame-digest allowlist, so a peer that
/// was offline during a rotation learns both the new epoch and the removal.
///
/// Upper bounds on the two collections a keyring invite may carry, so a
/// hostile frame can never make a recipient allocate without bound.
constexpr std::size_t kMaxInviteEpochKeys = 1024;
constexpr std::size_t kMaxInvitePeers = 1024;
/// Per-peer ceiling on the frozen frame-digest allowlist carried in `KDP2`.
constexpr std::size_t kMaxFrozenFrameDigests = 65536;
/// Hard ceiling on a whole `KDP2` frame.
constexpr std::size_t kMaxKeyringInviteBytes = 1u << 20;

/// Seals the full keyring, the topic id and the full trusted roster to exactly
/// one recipient.
///
/// This is what a device joining *after* a rotation needs: every `EpochKey` the
/// sender holds (so the joiner can read historical frames) and every peer with
/// its `revoked_at_epoch` (so the joiner knows which devices were revoked at
/// which epoch and refuses their later frames).
///
/// The emitted roster always lists the sender, even when the sender's own
/// `TrustedPeerSet` does not: a joiner that cannot verify the device that
/// invited it could not accept a single frame.
bool sealKeyringInvite(const DeviceIdentity& sender,
                       const std::array<std::uint8_t, 32>& recipient_x25519_pub,
                       const EpochKeyring& keyring, const std::string& topic_id_hex,
                       const TrustedPeerSet& roster, std::vector<std::uint8_t>& invite_out,
                       std::string* error_out,
                       const std::array<std::uint8_t, 32>* authority_ed25519_pub = nullptr);

/// Inverse of `sealKeyringInvite()`. Every key and every secret derived while
/// opening the frame is wiped on every exit path.
///
/// The whole payload — topic id, every epoch key, the full roster and every
/// frozen digest list — is parsed and validated into local temporaries first;
/// `keyring_out` and `roster_out` are only touched once 100% of that validation
/// has succeeded, so a truncated or hostile frame can never leave a half-applied
/// household state behind.
///
/// The merge is additive and revocation-aware: an epoch already held is skipped
/// (and fails closed when the invite carries a *different* secret for it), a
/// peer already in the roster keeps its entry, and a peer the invite reports as
/// revoked is revoked here too — frozen digests included — so a device that was
/// offline during a rotation still learns the removal.
///
/// A device that already has a populated roster only accepts a `KDP2` frame
/// from a sender it currently trusts: a revoked or unknown sender is refused
/// before anything is opened or adopted.
bool unsealKeyringInvite(const DeviceIdentity& recipient,
                         const std::array<std::uint8_t, 32>& expected_sender_ed25519_pub,
                         std::span<const std::uint8_t> invite, EpochKeyring& keyring_out,
                         std::string& topic_id_hex_out, TrustedPeerSet& roster_out,
                         std::string* error_out,
                         std::array<std::uint8_t, 32>* authority_ed25519_pub_out = nullptr);

// ------------------------------------------------------------- KDK1 frames --

/// `"KDK1"` + version(2) + target_epoch(4) + recipient_device_id(16) +
/// sender_ed25519_pub(32) + timestamp_ms(8) + wrap_cid_len(2) +
/// recovery_wrap_cid + wrap_bytes_len(2) + recovery_wrap_bytes +
/// kdp2_cid_len(2) + kdp2_blob_cid + kdp2_len(4) + kdp2_invite +
/// authority_signature(64) + signature(64).
///
/// A `KDK1` frame is an over-the-wire encrypted epoch-rotation update: it
/// carries a `KDP2` keyring invite sealed to exactly one recipient device, so
/// only that recipient can open it. The recipient device id lets every other
/// peer drop a non-matching frame in O(1) without doing any ECDH. The
/// `authority_signature` proves possession of the offline 24-word recovery
/// phrase, so a compromised active peer cannot forge a rotation or revocation.
///
/// A `KDP2` that would push the frame past `kMaxKeyUpdateFrameBytes` (a large
/// revocation roster) is offloaded to Storage as an already-sealed blob and
/// referenced by `kdp2_blob_cid`; exactly one of `kdp2_blob_cid` or
/// `kdp2_invite` is non-empty.
constexpr std::size_t kMaxKeyUpdateFrameBytes = 140u * 1024u;
constexpr std::size_t kMaxRecoveryWrapInlineBytes = 4096;

struct KeyUpdateFrame {
    std::uint32_t target_epoch = 0;
    std::string recipient_device_id;
    std::array<std::uint8_t, 32> sender_ed25519_pub{};
    std::uint64_t timestamp_ms = 0;
    std::string recovery_wrap_cid;
    std::vector<std::uint8_t> recovery_wrap_bytes;
    std::string kdp2_blob_cid;
    std::vector<std::uint8_t> kdp2_invite;
    std::array<std::uint8_t, 64> authority_signature{};
    std::array<std::uint8_t, 64> signature{};
};

/// Strictly bounds-checked structural parse of a `KDK1` frame. Performs no
/// trust or signature check — see `decodeAndVerifyKeyUpdateFrame`.
bool parseKeyUpdateFrameWire(std::span<const std::uint8_t> wire, KeyUpdateFrame& out,
                             std::string* error_out);

/// Exact `KDK1` wire size for the given field lengths, including the fixed
/// prefix, all four length prefixes and both 64-byte signatures. Returns
/// `std::numeric_limits<std::size_t>::max()` on integer overflow.
std::size_t keyUpdateFrameWireBytes(std::size_t recovery_wrap_cid_len,
                                    std::size_t recovery_wrap_bytes_len,
                                    std::size_t kdp2_blob_cid_len,
                                    std::size_t kdp2_invite_len);

/// True when a `KDK1` frame carrying `kdp2_invite` inline (with no offloaded
/// `kdp2_blob_cid`) fits within `kMaxKeyUpdateFrameBytes`. Uses
/// `keyUpdateFrameWireBytes` directly: only size is checked, so malformed
/// empty inputs reach `encodeKeyUpdateFrame` and fail there instead of
/// triggering a Storage offload.
bool keyUpdateFrameFitsInline(std::size_t recovery_wrap_cid_len,
                              std::size_t recovery_wrap_bytes_len,
                              std::size_t kdp2_invite_len);

/// Signs `kdp2_invite` (or an offloaded `kdp2_blob_cid`) into a `KDK1` frame
/// addressed to `recipient_device_id`.
///
/// Requires `recovery_wrap_cid` to be a valid storage locator whose local CID
/// matches `"kdc1_" + sha256Hex(recovery_wrap_bytes)`, exactly one of
/// `kdp2_blob_cid` / `kdp2_invite` to be non-empty, and a total frame size
/// within `kMaxKeyUpdateFrameBytes`.
bool encodeKeyUpdateFrame(const DeviceIdentity& sender,
                          std::span<const std::uint8_t> authority_seed32,
                          const std::string& topic_id_hex,
                          const std::string& recipient_device_id, std::uint32_t target_epoch,
                          std::uint64_t timestamp_ms, const std::string& recovery_wrap_cid,
                          std::span<const std::uint8_t> recovery_wrap_bytes,
                          const std::string& kdp2_blob_cid,
                          std::span<const std::uint8_t> kdp2_invite,
                          std::vector<std::uint8_t>& wire_out, std::string* error_out);

/// Parses, trust-checks (currently-active sender only) and verifies a `KDK1`
/// frame over `expected_topic_id_hex`, including its outer device signature and
/// its household-authority signature under `expected_authority_pub`.
bool decodeAndVerifyKeyUpdateFrame(const std::string& expected_topic_id_hex,
                                   const std::array<std::uint8_t, 32>& expected_authority_pub,
                                   const TrustedPeerSet& trusted_peers,
                                   std::span<const std::uint8_t> wire, KeyUpdateFrame& out,
                                   std::string* error_out);

// ------------------------------------------------------------- KDB1 frames --

/// `"KDB1"` + version(1) + epoch(4) + sender_ed25519_pub(32) + timestamp_ms(8)
/// + nonce(12) + sealed_len(2) + sealed_payload + signature(64).
///
/// A `KDB1` frame advertises where a device's latest encrypted backup lives.
/// The two Storage CIDs (`manifest_cid`, `recovery_wrap_cid`) are **sealed**
/// with AES-256-GCM under an HKDF subkey of the epoch key, with
/// `magic ‖ topic id ‖ epoch ‖ sender pub ‖ timestamp` as AAD, so LAN and Waku
/// observers learn nothing about which blobs make up the backup. The whole
/// frame is signed over `magic ‖ epoch ‖ sender pub ‖ timestamp ‖ nonce ‖
/// ciphertext`, and the household topic id is folded into the signature
/// domain, so a frame cannot be replayed onto another household.
constexpr std::size_t kMaxBackupPointerFrameBytes = 2048;
constexpr std::size_t kMaxBackupPointerCidBytes = 256;
/// AEAD ciphertext plus the 16-byte GCM tag, upper-bounded by both CIDs at
/// their maximum length and their two 2-byte length prefixes.
constexpr std::size_t kMaxBackupPointerSealedBytes = 2 * kMaxBackupPointerCidBytes + 4 + 16;
constexpr std::size_t kBackupPointerNonceBytes = 12;

struct BackupPointerFrame {
    std::uint32_t epoch = 0;
    std::array<std::uint8_t, 32> sender_ed25519_pub{};
    std::uint64_t timestamp_ms = 0;
    std::array<std::uint8_t, kBackupPointerNonceBytes> nonce{};
    /// AEAD ciphertext followed by the 16-byte GCM tag; never a plaintext CID.
    std::vector<std::uint8_t> sealed_payload;
    std::array<std::uint8_t, 64> signature{};
    /// Only populated by `openBackupPointerFramePayload()`: a successful open is
    /// what unseals the CIDs, so a structural parse alone never yields them.
    std::string manifest_cid;
    std::string recovery_wrap_cid;
};

/// Strictly bounds-checked structural parse of a `KDB1` frame. Performs no
/// trust, signature or decryption check — see
/// `decodeAndVerifyBackupPointerFrame()` and `openBackupPointerFramePayload()`.
bool parseBackupPointerFrameWire(std::span<const std::uint8_t> wire, BackupPointerFrame& out,
                                 std::string* error_out);

/// Seals `{manifest_cid, recovery_wrap_cid}` under `epoch_key` and signs a
/// `KDB1` frame binding it to `topic_id_hex`.
///
/// Requires a valid topic id, both CIDs to be 1..256 printable ASCII bytes, and
/// a total frame within `kMaxBackupPointerFrameBytes`.
bool encodeBackupPointerFrame(const DeviceIdentity& sender, const EpochKey& epoch_key,
                              const std::string& topic_id_hex, std::uint64_t timestamp_ms,
                              const std::string& manifest_cid,
                              const std::string& recovery_wrap_cid,
                              std::vector<std::uint8_t>& wire_out, std::string* error_out);

/// Parses, trust-checks (a peer trusted for `frame.epoch`, so a revoked device
/// cannot advertise a pointer at or after its revocation) and verifies the
/// outer Ed25519 signature of a `KDB1` frame. Does not decrypt.
bool decodeAndVerifyBackupPointerFrame(const std::string& expected_topic_id_hex,
                                       const TrustedPeerSet& trusted_peers,
                                       std::span<const std::uint8_t> wire,
                                       BackupPointerFrame& out, std::string* error_out);

/// Derives the epoch pointer key, authenticates `frame.sealed_payload` with the
/// frame's AAD, and fills `frame.manifest_cid` / `frame.recovery_wrap_cid`.
///
/// The plaintext is parsed into strict temporaries first, so a frame that
/// decrypts to malformed CIDs leaves the outputs untouched.
bool openBackupPointerFramePayload(const EpochKey& epoch_key, const std::string& topic_id_hex,
                                   BackupPointerFrame& frame, std::string* error_out);

// --------------------------------------------------------------- KDS1 frames --

/// One sealed event as it travels on Messaging, plus its provenance.
///
/// There is deliberately no plaintext field: the envelope is KDL1 ciphertext.
struct SignedSealedEvent {
    std::string event_id;
    std::string hlc;
    std::uint32_t epoch = 0;
    std::array<std::uint8_t, 32> signer_ed25519_pub{};
    std::array<std::uint8_t, 64> signature{};
    std::vector<std::uint8_t> sealed_envelope;
};

constexpr std::size_t kMaxEventIdBytes = 128;
constexpr std::size_t kMaxHlcBytes = 128;
/// §7: an event is at most 150 KB on the wire; anything larger becomes a
/// Storage blob plus a pointer event.
constexpr std::size_t kMaxSealedEnvelopeBytes = 150u * 1024u;

/// The canonical identity of one sealed frame's *content*:
///
/// `SHA-256("KDS1-FRAME" || be32(epoch) || signer_ed25519_pub ||
///           be16(event_id.size) || event_id || be16(hlc.size) || hlc ||
///           be32(sealed_envelope.size) || sealed_envelope)`.
///
/// It covers everything a revoked device would have to change to turn a
/// genuine historical frame into a forged one — the epoch, the signer, the
/// event id, the HLC and the ciphertext — while staying stable across a
/// re-serialisation, because the signature is deliberately excluded.
///
/// This is the value frozen at revocation time and the value
/// `TrustedPeerSet::isTrustedForFrame` checks.
std::array<std::uint8_t, 32> computeSignedFrameDigest(const SignedSealedEvent& ev);

/// Serialises `ev` back into its exact `KDS1` wire bytes.
///
/// The layout is a pure function of the struct's fields, so a frame received
/// off the wire can be re-serialised byte-for-byte without the signer's
/// private key. That is what lets `SealedEventStore` persist the sealed frame.
bool buildSignedEventWire(const SignedSealedEvent& ev, std::vector<std::uint8_t>& wire_out,
                          std::string* error_out);

/// Strictly bounds-checked structural parse of a `KDS1` frame.
///
/// Performs **no** trust or signature check — see `decodeAndVerifySignedEvent`
/// for that. Used by the store to reload a persisted frame.
bool parseSignedEventWire(std::span<const std::uint8_t> wire, SignedSealedEvent& out,
                          std::string* error_out);

/// Signs a sealed envelope into a `KDS1` frame.
///
/// The signature covers `SHA-256("KDS1-SIG" || topic_id_hex || every byte of
/// the frame that precedes the signature)`, so a frame replayed onto another
/// opaque topic fails verification.
bool encodeSignedEvent(const DeviceIdentity& signer, const std::string& topic_id_hex,
                       const std::string& event_id, const std::string& hlc,
                       std::span<const std::uint8_t> sealed_envelope,
                       std::vector<std::uint8_t>& wire_out, std::string* error_out);

/// Parses, trust-checks and verifies a `KDS1` frame.
///
/// Fails closed when the signer is not in `trusted_peers`, when
/// `trusted_peers.isTrustedForFrame(signer, epoch, computeSignedFrameDigest(out))`
/// refuses the exact frame, when the signature does not verify under
/// `expected_topic_id_hex`, or when the sealed envelope's header does not say
/// `EnvelopeKind::SyncEvent` at the frame's own epoch.
bool decodeAndVerifySignedEvent(const std::string& expected_topic_id_hex,
                                const TrustedPeerSet& trusted_peers,
                                std::span<const std::uint8_t> wire, SignedSealedEvent& out,
                                std::string* error_out);

}  // namespace kindesk
