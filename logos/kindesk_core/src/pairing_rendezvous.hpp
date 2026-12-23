// Spec A4: one-step pairing with a short code and a 6-digit confirmation.
//
// This file is deliberately SDK-free and transport-free: it is pure codec and
// state-machine logic, so both state machines can be unit-tested without a
// controller, a transport or a running engine. `HouseholdController` owns at
// most one session at a time and drives it by feeding inbound frame bytes and
// an injected `now_ms`.
//
// Model. The pairing code carries 60 random bits; it derives the rendezvous
// topic, a session id and two directional AEAD keys (`j2h` for joiner -> host
// frames, `h2j` for host -> joiner frames). Without the code an observer cannot
// find, read or forge pairing frames. OpenSSL 3 has no PAKE, so the 6-digit SAS
// is what defends against an attacker who *does* know the code: a
// commit-then-reveal order makes a man-in-the-middle unable to grind keys until
// the two numbers match.
//
// Invariants this file exists to hold:
//
//  * Every wire parser is bounds-checked and fails closed. A wrong magic,
//    version, length, type or a failed AEAD tag drops the frame.
//  * The host does nothing irreversible (`addTrustedPeer`, `createPairingInvite`)
//    until **both** the host user confirmed and the joiner's CONFIRM arrived.
//  * Every secret (code bytes, derived keys, nonces, plaintext) is wiped when a
//    session ends for any reason, and in the destructor.
#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <span>
#include <string>
#include <utility>
#include <vector>

#include "crypto.hpp"
#include "device_identity.hpp"

namespace kindesk {

// --------------------------------------------------------------- constants --

/// Canonical code bytes: the 60-bit code value as 8 bytes big-endian, with the
/// top 4 bits zero.
constexpr std::size_t kPairingCodeBytes = 8;
/// 12 Crockford base32 symbols, 5 bits each, most-significant first.
constexpr std::size_t kPairingCodeSymbols = 12;
constexpr std::size_t kPairingNonceBytes = 12;
constexpr std::size_t kPairingSidBytes = 16;
constexpr std::size_t kPairingPubKeyBytes = 32;
constexpr std::size_t kPairingSeedBytes = 32;  ///< nj / nh
constexpr std::size_t kPairingTagBytes = 16;
/// Fixed prefix: magic(4) + version(1) + type(1) + nonce(12) + ct_len(4).
constexpr std::size_t kPairingFramePrefixBytes = 22;
/// Whole frame cap, reusing the key-update budget as the spec requires.
constexpr std::size_t kMaxPairingFrameBytes = kMaxKeyUpdateFrameBytes;

constexpr std::uint64_t kPairingHostTtlMs = 5u * 60u * 1000u;
constexpr std::uint64_t kPairingJoinerNoAnswerMs = 60u * 1000u;
constexpr std::uint64_t kPairingRetransmitMs = 3u * 1000u;
constexpr std::uint32_t kPairingMaxDoneResends = 3;

/// Frames to send, in order. The caller publishes each one verbatim.
using PairingOutFrames = std::vector<std::vector<std::uint8_t>>;

/// Injectable CSPRNG, so tests can make the commit-then-reveal order (and the
/// MITM non-matching SAS) deterministic. The default is `randomBytes`.
using PairingRandomFn = std::function<bool(std::uint8_t*, std::size_t, std::string*)>;

enum class PairingFrameType : std::uint8_t {
    Hello = 1,        ///< joiner -> host: j_ed, j_x, commit
    Challenge = 2,    ///< host -> joiner: commit_echo, h_ed, h_x, nh
    Reveal = 3,       ///< joiner -> host: nj
    Confirm = 4,      ///< joiner -> host: 0x01
    Invite = 5,       ///< host -> joiner: kdp2_len u32 BE, kdp2
    Done = 6,         ///< joiner -> host: 0x01
    AbortJoiner = 7,  ///< joiner -> host: reason u8 (sealed with j2h)
    AbortHost = 8,    ///< host -> joiner: reason u8 (sealed with h2j)
};

/// Predicate the controller installs so the host refuses a revoked peer's
/// HELLO before binding to it. The session itself holds no roster.
using PairingRevokedFn = std::function<bool(const std::array<std::uint8_t, 32>&)>;

/// Why a peer aborted. The numeric values are on the wire.
enum class PairingAbortReason : std::uint8_t {
    SasMismatch = 1,
    Cancelled = 2,
    Expired = 3,
    Rejected = 4,
};

enum class PairingRole { None, Host, Joiner };

enum class PairingState {
    None,
    SentHello,
    WaitingForJoiner,
    SasShown,
    HostConfirmed,
    JoinerConfirmed,
    InviteSent,
    Confirmed,
    Done,
    Failed,
};

/// Lowercase machine name used in the status document.
const char* pairingStateName(PairingState state);
/// Friendly text for an inbound ABORT reason.
std::string pairingAbortMessage(std::uint8_t reason);
/// Friendly text for a role-appropriate local expiry.
const char* pairingExpiredMessage();

// ------------------------------------------------------------------- code --

/// Renders `code8` as `KDP-XXXX-XXXX-XXXX`.
std::string formatPairingCode(std::span<const std::uint8_t, kPairingCodeBytes> code8);
/// Renders `code8` as the `kindesk://pair?c=…` link form.
std::string pairingLinkForCode(std::span<const std::uint8_t, kPairingCodeBytes> code8);

/// Fresh 60-bit code from `random_fn`. The top 4 bits of `code8_out` are zero.
bool generatePairingCode(std::array<std::uint8_t, kPairingCodeBytes>& code8_out,
                         std::string& display_out, std::string& link_out,
                         std::string* error_out, const PairingRandomFn& random_fn = {});

/// Parses a code with or without the `KDP` prefix, any case, with `-`, spaces
/// or nothing; also accepts a `kindesk://pair?c=<code>` link. `O` maps to `0`
/// and `I`/`L` map to `1`. The stripped input must be exactly 12 valid symbols.
bool parsePairingCode(std::string_view input,
                      std::array<std::uint8_t, kPairingCodeBytes>& code8_out,
                      std::string* error_out);

// ------------------------------------------------------------- derivation --

struct PairingKeys {
    /// Lowercase hex, 64 characters — the same form the household topic uses.
    std::string topic_hex;
    std::array<std::uint8_t, kPairingSidBytes> sid{};
    SecretKey32 j2h;
    SecretKey32 h2j;
};

/// `HKDF-SHA256(salt = "kindesk/pair/v1", ikm = code8)`, then four
/// `HKDF-Expand` outputs: topic (32 B), sid (16 B), j2h (32 B) and h2j (32 B).
bool derivePairingKeys(std::span<const std::uint8_t, kPairingCodeBytes> code8, PairingKeys& out,
                       std::string* error_out);

// -------------------------------------------------------------- frame codec --

struct PairingFrame {
    std::uint8_t type = 0;
    std::array<std::uint8_t, kPairingNonceBytes> nonce{};
    /// Ciphertext followed by the 16-byte GCM tag.
    std::vector<std::uint8_t> ciphertext;
};

/// Strictly bounds-checked structural parse. Performs no authentication.
bool parsePairingFrameWire(std::span<const std::uint8_t> wire, PairingFrame& out,
                           std::string* error_out);

/// Seals `plaintext` under `key` with a fresh random nonce. AAD is
/// `"KDQ1" ‖ version ‖ type ‖ sid`.
bool sealPairingFrame(const SecretKey32& key, std::uint8_t type,
                      std::span<const std::uint8_t, kPairingSidBytes> sid,
                      std::span<const std::uint8_t> plaintext,
                      std::vector<std::uint8_t>& wire_out, std::string* error_out);

/// Authenticates and opens `frame`. Fails closed on a tampered frame.
bool openPairingFramePayload(const SecretKey32& key,
                             std::span<const std::uint8_t, kPairingSidBytes> sid,
                             const PairingFrame& frame, SecretBytes& plaintext_out,
                             std::string* error_out);

// ------------------------------------------------------------------- SAS ---

/// `(first 4 bytes of SHA-256("kindesk/pair/v1/sas" ‖ sid ‖ j_ed ‖ j_x ‖
/// h_ed ‖ h_x ‖ nj ‖ nh) as u32 BE) mod 1 000 000`.
std::uint32_t computePairingSas(std::span<const std::uint8_t, kPairingSidBytes> sid,
                                const std::array<std::uint8_t, 32>& j_ed,
                                const std::array<std::uint8_t, 32>& j_x,
                                const std::array<std::uint8_t, 32>& h_ed,
                                const std::array<std::uint8_t, 32>& h_x,
                                std::span<const std::uint8_t, 32> nj,
                                std::span<const std::uint8_t, 32> nh);

/// Renders the SAS as `NNN-NNN`.
std::string formatPairingSas(std::uint32_t sas);

// --------------------------------------------------------------- host side --

/// The existing household device's half of a pairing rendezvous.
class PairingHostSession {
public:
    PairingHostSession() = default;
    ~PairingHostSession();
    PairingHostSession(const PairingHostSession&) = delete;
    PairingHostSession& operator=(const PairingHostSession&) = delete;
    PairingHostSession(PairingHostSession&&) noexcept = default;
    PairingHostSession& operator=(PairingHostSession&&) noexcept = default;

    /// Binds the code and this device's identity. Generates no frame.
    bool init(const std::array<std::uint8_t, kPairingCodeBytes>& code8,
              const DeviceIdentity& identity, std::uint64_t now_ms, std::string* error_out,
              const PairingRandomFn& random_fn = {});

    /// Handles one inbound frame. Returns false only for an unauthenticated or
    /// malformed frame (the caller counts it); a valid frame that fails the
    /// protocol transitions to `Failed` and returns true.
    bool handleInbound(std::span<const std::uint8_t> wire, std::uint64_t now_ms,
                       PairingOutFrames& out, std::string& error_out);
    /// The host user answered the SAS prompt.
    bool confirmUser(bool match, std::uint64_t now_ms, PairingOutFrames& out,
                     std::string& error_out);
    /// Retransmit / TTL check. Called on every status poll.
    bool tick(std::uint64_t now_ms, PairingOutFrames& out, std::string& error_out);

    /// True once both sides confirmed and the INVITE has not been sent yet.
    bool wantsInvite() const { return wants_invite_; }
    /// Seals and sends the INVITE with the supplied `KDP2` bytes.
    bool provideInvite(std::span<const std::uint8_t> kdp2, PairingOutFrames& out,
                       std::string& error_out);
    /// Fails the session after the controller could not produce a small enough
    /// invite. `message` is the friendly failure text.
    bool failInvite(const std::string& message, PairingOutFrames& out, std::string& error_out);
    /// Builds this side's ABORT frame (host type 8), for a cancel/wipe.
    bool buildAbort(std::uint8_t reason, std::vector<std::uint8_t>& wire_out,
                    std::string& error_out);

    PairingState state() const { return state_; }
    bool sasShown() const { return sas_shown_; }
    std::string sasText() const { return sas_text_; }
    std::uint64_t expiresInS(std::uint64_t now_ms) const;
    const std::string& peerDeviceId() const { return peer_device_id_; }
    const std::string& failureMessage() const { return failure_message_; }
    const std::array<std::uint8_t, 32>& joinerEd25519() const { return j_ed_; }
    const std::array<std::uint8_t, 32>& joinerX25519() const { return j_x_; }
    const std::string& topicHex() const { return keys_.topic_hex; }
    /// Installs the host roster's revocation check.
    void setIsRevokedFn(PairingRevokedFn fn) { is_revoked_fn_ = std::move(fn); }
    /// One-shot: true exactly once, the first time the session reached `Done`.
    bool takeCompletionFlag();

private:
    void wipe();
    bool randomFill(std::uint8_t* out, std::size_t len, std::string& error_out);
    bool sendChallenge(PairingOutFrames& out, std::string& error_out);
    void setFailed(std::string message);
    void setLastOutbound(std::vector<std::uint8_t> frame, std::uint64_t now_ms);

    PairingKeys keys_;
    std::array<std::uint8_t, kPairingCodeBytes> code8_{};
    std::array<std::uint8_t, 32> h_ed_{};
    std::array<std::uint8_t, 32> h_x_{};
    std::array<std::uint8_t, 32> j_ed_{};
    std::array<std::uint8_t, 32> j_x_{};
    std::array<std::uint8_t, 32> commit_{};
    std::array<std::uint8_t, 32> nj_{};
    std::array<std::uint8_t, 32> nh_{};
    std::array<std::uint8_t, 32> commit_echo_{};

    PairingState state_ = PairingState::None;
    bool bound_ = false;
    bool sas_shown_ = false;
    bool host_confirmed_ = false;
    bool joiner_confirmed_ = false;
    bool wants_invite_ = false;
    bool invite_sent_ = false;
    bool done_ = false;
    bool completion_reported_ = false;
    std::uint64_t started_ms_ = 0;

    std::string sas_text_;
    std::string peer_device_id_;
    std::string failure_message_;

    std::vector<std::uint8_t> challenge_wire_;
    std::vector<std::uint8_t> last_outbound_;
    std::uint64_t last_outbound_ms_ = 0;
    bool has_last_outbound_ = false;

    PairingRandomFn random_fn_;
    PairingRevokedFn is_revoked_fn_;
};

// -------------------------------------------------------------- joiner side --

/// The new, not-yet-joined device's half of a pairing rendezvous.
class PairingJoinerSession {
public:
    PairingJoinerSession() = default;
    ~PairingJoinerSession();
    PairingJoinerSession(const PairingJoinerSession&) = delete;
    PairingJoinerSession& operator=(const PairingJoinerSession&) = delete;
    PairingJoinerSession(PairingJoinerSession&&) noexcept = default;
    PairingJoinerSession& operator=(PairingJoinerSession&&) noexcept = default;

    /// Binds the code and this device's identity, then emits the initial HELLO.
    bool init(const std::array<std::uint8_t, kPairingCodeBytes>& code8,
              const DeviceIdentity& identity, std::uint64_t now_ms, PairingOutFrames& out,
              std::string* error_out, const PairingRandomFn& random_fn = {});

    bool handleInbound(std::span<const std::uint8_t> wire, std::uint64_t now_ms,
                       PairingOutFrames& out, std::string& error_out);
    bool confirmUser(bool match, std::uint64_t now_ms, PairingOutFrames& out,
                     std::string& error_out);
    bool tick(std::uint64_t now_ms, PairingOutFrames& out, std::string& error_out);

    /// True when an INVITE has been received and the joiner's own user has
    /// confirmed, so the controller must now call the accept path.
    bool wantsAdopt() const { return wants_adopt_; }
    /// The host Ed25519 key from CHALLENGE, hex, to pass as the expected sender.
    std::string expectedSenderEd25519Hex() const;
    /// The raw `KDP2` bytes to adopt, hex-encoded.
    std::string pendingInviteHex() const;
    /// The controller's accept path succeeded: emits DONE.
    bool inviteAdopted(PairingOutFrames& out, std::string& error_out);
    /// The controller's accept path failed: fails the session with `message`.
    bool inviteFailed(const std::string& message, PairingOutFrames& out, std::string& error_out);
    /// Builds this side's ABORT frame (joiner type 7), for a cancel/wipe.
    bool buildAbort(std::uint8_t reason, std::vector<std::uint8_t>& wire_out,
                    std::string& error_out);

    PairingState state() const { return state_; }
    bool sasShown() const { return sas_shown_; }
    std::string sasText() const { return sas_text_; }
    std::uint64_t expiresInS(std::uint64_t now_ms) const;
    const std::string& failureMessage() const { return failure_message_; }
    const std::string& topicHex() const { return keys_.topic_hex; }
    bool takeCompletionFlag();

private:
    void wipe();
    bool randomFill(std::uint8_t* out, std::size_t len, std::string& error_out);
    bool sendHello(PairingOutFrames& out, std::string& error_out);
    bool sendReveal(PairingOutFrames& out, std::string& error_out);
    bool sendConfirm(PairingOutFrames& out, std::string& error_out);
    bool sendAbort(std::uint8_t reason, PairingOutFrames& out, std::string& error_out);
    void setFailed(std::string message);
    void setLastOutbound(std::vector<std::uint8_t> frame, std::uint64_t now_ms);

    PairingKeys keys_;
    std::array<std::uint8_t, kPairingCodeBytes> code8_{};
    std::array<std::uint8_t, 32> j_ed_{};
    std::array<std::uint8_t, 32> j_x_{};
    std::array<std::uint8_t, 32> h_ed_{};
    std::array<std::uint8_t, 32> h_x_{};
    std::array<std::uint8_t, 32> commit_{};
    std::array<std::uint8_t, 32> nj_{};
    std::array<std::uint8_t, 32> nh_{};

    PairingState state_ = PairingState::None;
    bool committed_ = false;
    bool sas_shown_ = false;
    bool confirmed_ = false;
    bool invite_received_ = false;
    bool invite_applied_ = false;
    bool wants_adopt_ = false;
    bool rejected_ = false;
    bool done_ = false;
    bool completion_reported_ = false;
    std::uint32_t done_resends_ = 0;
    std::uint64_t started_ms_ = 0;
    std::uint64_t last_challenge_ms_ = 0;
    bool challenge_seen_ = false;

    std::string sas_text_;
    std::string failure_message_;
    std::vector<std::uint8_t> pending_invite_;

    std::vector<std::uint8_t> last_outbound_;
    std::uint64_t last_outbound_ms_ = 0;
    bool has_last_outbound_ = false;

    PairingRandomFn random_fn_;
};

}  // namespace kindesk
