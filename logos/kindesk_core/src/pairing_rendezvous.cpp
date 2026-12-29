// Spec A4: pairing rendezvous codec, derivation and both state machines.
//
// Everything here is pure: no controller, no transport, no engine. The code and
// SAS never leave memory except through the caller that already holds the
// session token. See the header for the model and the invariants.
#include "pairing_rendezvous.hpp"

#include <algorithm>
#include <cctype>
#include <cstring>
#include <utility>

#include <openssl/crypto.h>

#include "secret_wipe.hpp"

namespace kindesk {
namespace {

constexpr char kPairingMagic[4] = {'K', 'D', 'Q', '1'};
constexpr std::uint8_t kPairingVersion = 1;
constexpr char kPairingSalt[] = "kindesk/pair/v1";
constexpr char kCodeAlphabet[] = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";

bool fail(std::string* error_out, const char* message) {
    if (error_out != nullptr) {
        *error_out = message;
    }
    return false;
}

bool failStr(std::string& error_out, const std::string& message) {
    error_out = message;
    return false;
}

bool defaultRandom(std::uint8_t* out, std::size_t len, std::string* error_out) {
    return randomBytes(out, len, error_out);
}

PairingRandomFn resolveRandom(const PairingRandomFn& random_fn) {
    if (random_fn) {
        return random_fn;
    }
    return PairingRandomFn(defaultRandom);
}

void appendBe32(std::vector<std::uint8_t>& out, std::uint32_t value) {
    out.push_back(static_cast<std::uint8_t>((value >> 24) & 0xff));
    out.push_back(static_cast<std::uint8_t>((value >> 16) & 0xff));
    out.push_back(static_cast<std::uint8_t>((value >> 8) & 0xff));
    out.push_back(static_cast<std::uint8_t>(value & 0xff));
}

std::uint32_t readBe32(const std::uint8_t* data) {
    return (static_cast<std::uint32_t>(data[0]) << 24) |
           (static_cast<std::uint32_t>(data[1]) << 16) |
           (static_cast<std::uint32_t>(data[2]) << 8) | static_cast<std::uint32_t>(data[3]);
}

void appendBytes(std::vector<std::uint8_t>& out, std::span<const std::uint8_t> bytes) {
    out.insert(out.end(), bytes.begin(), bytes.end());
}

/// The AAD binds the magic, the version, the frame type and the session id, so
/// a frame cannot be replayed across a different session or with a changed type.
std::vector<std::uint8_t> pairingAad(std::uint8_t type,
                                     std::span<const std::uint8_t, kPairingSidBytes> sid) {
    std::vector<std::uint8_t> aad;
    aad.reserve(4 + 1 + 1 + kPairingSidBytes);
    aad.insert(aad.end(), kPairingMagic, kPairingMagic + 4);
    aad.push_back(kPairingVersion);
    aad.push_back(type);
    aad.insert(aad.end(), sid.begin(), sid.end());
    return aad;
}

std::array<std::uint8_t, 32> computeCommit(std::span<const std::uint8_t, kPairingSidBytes> sid,
                                           std::span<const std::uint8_t, 32> nj,
                                           const std::array<std::uint8_t, 32>& j_ed,
                                           const std::array<std::uint8_t, 32>& j_x) {
    std::vector<std::uint8_t> buffer;
    buffer.reserve(32 + kPairingSidBytes + 32 + 64);
    appendBytes(buffer, std::span<const std::uint8_t>(
                           reinterpret_cast<const std::uint8_t*>("kindesk/pair/v1/commit"), 22));
    appendBytes(buffer, sid);
    appendBytes(buffer, nj);
    appendBytes(buffer, j_ed);
    appendBytes(buffer, j_x);
    const std::array<std::uint8_t, 32> digest = sha256(buffer);
    OPENSSL_cleanse(buffer.data(), buffer.size());
    return digest;
}

std::string deviceIdHexFor(const std::array<std::uint8_t, 32>& ed25519_pub) {
    const std::array<std::uint8_t, 32> digest = sha256(ed25519_pub);
    return toHex(std::span<const std::uint8_t>(digest.data(), 8));
}

bool sealDirectional(const SecretKey32& key, std::uint8_t type,
                     std::span<const std::uint8_t, kPairingSidBytes> sid,
                     std::span<const std::uint8_t> plaintext, std::vector<std::uint8_t>& wire_out,
                     std::string* error_out) {
    if (plaintext.empty()) {
        return fail(error_out, "pairing frame plaintext is empty");
    }
    const std::size_t total = kPairingFramePrefixBytes + plaintext.size() + kPairingTagBytes;
    if (total > kMaxPairingFrameBytes) {
        return fail(error_out, "pairing frame exceeds the size cap");
    }
    std::array<std::uint8_t, kPairingNonceBytes> nonce{};
    std::string error;
    if (!randomBytes(nonce.data(), nonce.size(), &error)) {
        return fail(error_out, "failed to read a pairing frame nonce");
    }
    const std::vector<std::uint8_t> aad = pairingAad(type, sid);
    std::vector<std::uint8_t> sealed;
    if (!sealAead(key, nonce, aad, plaintext, sealed, &error)) {
        OPENSSL_cleanse(nonce.data(), nonce.size());
        return fail(error_out, error.c_str());
    }
    wire_out.clear();
    wire_out.reserve(total);
    wire_out.insert(wire_out.end(), kPairingMagic, kPairingMagic + 4);
    wire_out.push_back(kPairingVersion);
    wire_out.push_back(type);
    wire_out.insert(wire_out.end(), nonce.begin(), nonce.end());
    appendBe32(wire_out, static_cast<std::uint32_t>(sealed.size()));
    appendBytes(wire_out, sealed);
    OPENSSL_cleanse(nonce.data(), nonce.size());
    return true;
}

/// Re-seals one of our own frames under a fresh nonce, then appends it to `out`.
///
/// Every receive path (loam's MultiBearer, lan_mesh, the bridge) drops a frame
/// whose bytes it has already seen. A retransmit with byte-identical bytes is
/// therefore swallowed whenever the peer got the original. The peer then never
/// answers again, which matters when *our* earlier reply was the frame that got
/// lost, for example a repeated INVITE that should trigger a fresh DONE.
/// Falls back to the original bytes if re-sealing fails.
void pushResealed(const SecretKey32& key, std::span<const std::uint8_t, kPairingSidBytes> sid,
                  const std::vector<std::uint8_t>& wire, PairingOutFrames& out) {
    PairingFrame frame;
    SecretBytes plaintext;
    std::vector<std::uint8_t> fresh;
    if (parsePairingFrameWire(wire, frame, nullptr) &&
        openPairingFramePayload(key, sid, frame, plaintext, nullptr) &&
        sealDirectional(key, frame.type, sid,
                        std::span<const std::uint8_t>(plaintext.data(), plaintext.size()), fresh,
                        nullptr)) {
        out.push_back(std::move(fresh));
        return;
    }
    out.push_back(wire);
}

}  // namespace

// ------------------------------------------------------------------- names --

const char* pairingStateName(PairingState state) {
    switch (state) {
        case PairingState::None:
            return "none";
        case PairingState::SentHello:
            return "sent_hello";
        case PairingState::WaitingForJoiner:
            return "waiting_for_joiner";
        case PairingState::SasShown:
            return "sas_shown";
        case PairingState::HostConfirmed:
            return "host_confirmed";
        case PairingState::JoinerConfirmed:
            return "joiner_confirmed";
        case PairingState::InviteSent:
            return "invite_sent";
        case PairingState::Confirmed:
            return "confirmed";
        case PairingState::Done:
            return "done";
        case PairingState::Failed:
            return "failed";
    }
    return "none";
}

std::string pairingAbortMessage(std::uint8_t reason) {
    switch (static_cast<PairingAbortReason>(reason)) {
        case PairingAbortReason::SasMismatch:
            return "The numbers didn't match. Pairing was cancelled. Start again.";
        case PairingAbortReason::Cancelled:
            return "Pairing was cancelled on the other device.";
        case PairingAbortReason::Expired:
            return "The code expired. Start again.";
        case PairingAbortReason::Rejected:
            return "The other device rejected the pairing. Start again.";
    }
    return "Pairing failed. Start again.";
}

const char* pairingExpiredMessage() { return "The code expired. Start again."; }

// -------------------------------------------------------------------- code --

std::string formatPairingCode(std::span<const std::uint8_t, kPairingCodeBytes> code8) {
    std::uint64_t value = 0;
    for (const std::uint8_t byte : code8) {
        value = (value << 8) | byte;
    }
    std::string symbols;
    symbols.reserve(kPairingCodeSymbols);
    for (std::size_t i = 0; i < kPairingCodeSymbols; ++i) {
        const std::size_t shift = 55 - i * 5;
        symbols.push_back(kCodeAlphabet[(value >> shift) & 0x1Fu]);
    }
    std::string out = "KDP-";
    out.append(symbols, 0, 4);
    out.push_back('-');
    out.append(symbols, 4, 4);
    out.push_back('-');
    out.append(symbols, 8, 4);
    return out;
}

std::string pairingLinkForCode(std::span<const std::uint8_t, kPairingCodeBytes> code8) {
    return "kindesk://pair?c=" + formatPairingCode(code8);
}

bool generatePairingCode(std::array<std::uint8_t, kPairingCodeBytes>& code8_out,
                         std::string& display_out, std::string& link_out, std::string* error_out,
                         const PairingRandomFn& random_fn) {
    code8_out.fill(0);
    display_out.clear();
    link_out.clear();
    std::string error;
    if (!resolveRandom(random_fn)(code8_out.data(), code8_out.size(), &error)) {
        return fail(error_out, "failed to read a pairing code");
    }
    // 60 bits: the top four bits of the big-endian value are always zero.
    code8_out[0] = static_cast<std::uint8_t>(code8_out[0] & 0x0Fu);
    display_out = formatPairingCode(code8_out);
    link_out = pairingLinkForCode(code8_out);
    return true;
}

bool parsePairingCode(std::string_view input,
                      std::array<std::uint8_t, kPairingCodeBytes>& code8_out,
                      std::string* error_out) {
    code8_out.fill(0);
    std::string text(input);
    // Trim surrounding whitespace.
    const std::size_t first = text.find_first_not_of(" \t\r\n");
    if (first == std::string::npos) {
        return fail(error_out, "That code doesn't look right. It has 12 letters and digits after KDP-.");
    }
    const std::size_t last = text.find_last_not_of(" \t\r\n");
    text = text.substr(first, last - first + 1);

    // Accept the link form; the code is everything after `c=` up to `&`.
    const std::string lowered = [&text]() {
        std::string value = text;
        for (char& c : value) {
            c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
        }
        return value;
    }();
    const std::string link_prefix = "kindesk://pair?c=";
    if (lowered.rfind(link_prefix, 0) == 0) {
        text = text.substr(link_prefix.size());
        const std::size_t amp = text.find('&');
        if (amp != std::string::npos) {
            text = text.substr(0, amp);
        }
    }
    std::string symbols;
    symbols.reserve(kPairingCodeSymbols);
    for (const char raw : text) {
        if (raw == '-' || raw == ' ' || raw == '\t') {
            continue;
        }
        char c = static_cast<char>(std::toupper(static_cast<unsigned char>(raw)));
        if (c == 'O') {
            c = '0';
        } else if (c == 'I' || c == 'L') {
            c = '1';
        }
        if (std::strchr(kCodeAlphabet, c) == nullptr || c == '\0') {
            return fail(error_out,
                        "That code doesn't look right. It has 12 letters and digits after KDP-.");
        }
        symbols.push_back(c);
    }
    // `K`, `D` and `P` are all code symbols, so the prefix is only stripped when
    // it is really extra: a bare 12-symbol code may itself start with "KDP".
    if (symbols.size() == kPairingCodeSymbols + 3 && symbols.compare(0, 3, "KDP") == 0) {
        symbols.erase(0, 3);
    }
    if (symbols.size() != kPairingCodeSymbols) {
        return fail(error_out, "That code doesn't look right. It has 12 letters and digits after KDP-.");
    }

    std::uint64_t value = 0;
    for (const char symbol : symbols) {
        const char* found = std::strchr(kCodeAlphabet, symbol);
        if (found == nullptr) {
            return fail(error_out,
                        "That code doesn't look right. It has 12 letters and digits after KDP-.");
        }
        value = (value << 5) | static_cast<std::uint64_t>(found - kCodeAlphabet);
    }
    for (std::size_t i = 0; i < kPairingCodeBytes; ++i) {
        code8_out[kPairingCodeBytes - 1 - i] = static_cast<std::uint8_t>((value >> (i * 8)) & 0xff);
    }
    return true;
}

// -------------------------------------------------------------- derivation --

bool derivePairingKeys(std::span<const std::uint8_t, kPairingCodeBytes> code8, PairingKeys& out,
                       std::string* error_out) {
    const std::string_view salt(kPairingSalt, sizeof(kPairingSalt) - 1);
    std::array<std::uint8_t, 32> topic{};
    std::array<std::uint8_t, kPairingSidBytes> sid{};
    std::array<std::uint8_t, 32> j2h{};
    std::array<std::uint8_t, 32> h2j{};
    std::string error;
    const auto derive = [&](std::string_view info, std::uint8_t* buffer, std::size_t len) {
        return hkdfSha256WithSalt(code8, salt, info, buffer, len, &error);
    };
    bool ok = derive("kindesk/pair/v1/topic", topic.data(), topic.size()) &&
              derive("kindesk/pair/v1/sid", sid.data(), sid.size()) &&
              derive("kindesk/pair/v1/j2h", j2h.data(), j2h.size()) &&
              derive("kindesk/pair/v1/h2j", h2j.data(), h2j.size());
    if (ok &&
        !(out.j2h.assign(j2h) && out.h2j.assign(h2j))) {
        ok = false;
        error = "derived pairing key has the wrong length";
    }
    if (ok) {
        out.topic_hex = toHex(topic);
        out.sid = sid;
    }
    OPENSSL_cleanse(topic.data(), topic.size());
    OPENSSL_cleanse(sid.data(), sid.size());
    OPENSSL_cleanse(j2h.data(), j2h.size());
    OPENSSL_cleanse(h2j.data(), h2j.size());
    if (!ok) {
        return failStr(*error_out, error.empty() ? "pairing key derivation failed" : error);
    }
    return true;
}

// -------------------------------------------------------------- frame codec --

bool parsePairingFrameWire(std::span<const std::uint8_t> wire, PairingFrame& out,
                           std::string* error_out) {
    out = PairingFrame{};
    if (wire.size() < kPairingFramePrefixBytes + kPairingTagBytes) {
        return fail(error_out, "pairing frame is too short");
    }
    if (std::memcmp(wire.data(), kPairingMagic, 4) != 0) {
        return fail(error_out, "pairing frame has the wrong magic");
    }
    if (wire[4] != kPairingVersion) {
        return fail(error_out, "pairing frame has the wrong version");
    }
    out.type = wire[5];
    std::memcpy(out.nonce.data(), wire.data() + 6, out.nonce.size());
    const std::uint32_t ct_len = readBe32(wire.data() + 18);
    if (ct_len < kPairingTagBytes) {
        return fail(error_out, "pairing frame ciphertext is shorter than its tag");
    }
    const std::size_t total = kPairingFramePrefixBytes + ct_len;
    if (total > kMaxPairingFrameBytes) {
        return fail(error_out, "pairing frame exceeds the size cap");
    }
    if (wire.size() != total) {
        return fail(error_out, "pairing frame length does not match its header");
    }
    out.ciphertext.assign(wire.begin() + kPairingFramePrefixBytes, wire.end());
    return true;
}

bool sealPairingFrame(const SecretKey32& key, std::uint8_t type,
                      std::span<const std::uint8_t, kPairingSidBytes> sid,
                      std::span<const std::uint8_t> plaintext, std::vector<std::uint8_t>& wire_out,
                      std::string* error_out) {
    return sealDirectional(key, type, sid, plaintext, wire_out, error_out);
}

bool openPairingFramePayload(const SecretKey32& key,
                             std::span<const std::uint8_t, kPairingSidBytes> sid,
                             const PairingFrame& frame, SecretBytes& plaintext_out,
                             std::string* error_out) {
    const std::vector<std::uint8_t> aad = pairingAad(frame.type, sid);
    std::string error;
    if (!openAead(key, frame.nonce, aad, frame.ciphertext, plaintext_out, &error)) {
        return fail(error_out, "pairing frame failed authentication");
    }
    return true;
}

// --------------------------------------------------------------------- SAS --

std::uint32_t computePairingSas(std::span<const std::uint8_t, kPairingSidBytes> sid,
                                const std::array<std::uint8_t, 32>& j_ed,
                                const std::array<std::uint8_t, 32>& j_x,
                                const std::array<std::uint8_t, 32>& h_ed,
                                const std::array<std::uint8_t, 32>& h_x,
                                std::span<const std::uint8_t, 32> nj,
                                std::span<const std::uint8_t, 32> nh) {
    std::vector<std::uint8_t> buffer;
    buffer.reserve(22 + kPairingSidBytes + 32 * 6);
    appendBytes(buffer, std::span<const std::uint8_t>(
                           reinterpret_cast<const std::uint8_t*>("kindesk/pair/v1/sas"), 19));
    appendBytes(buffer, sid);
    appendBytes(buffer, j_ed);
    appendBytes(buffer, j_x);
    appendBytes(buffer, h_ed);
    appendBytes(buffer, h_x);
    appendBytes(buffer, nj);
    appendBytes(buffer, nh);
    const std::array<std::uint8_t, 32> digest = sha256(buffer);
    OPENSSL_cleanse(buffer.data(), buffer.size());
    const std::uint32_t value = readBe32(digest.data());
    return value % 1'000'000u;
}

std::string formatPairingSas(std::uint32_t sas) {
    const std::uint32_t bounded = sas % 1'000'000u;
    std::string digits = std::to_string(bounded);
    while (digits.size() < 6) {
        digits.insert(digits.begin(), '0');
    }
    return digits.substr(0, 3) + "-" + digits.substr(3, 3);
}

// ------------------------------------------------------------- host session --

PairingHostSession::~PairingHostSession() { wipe(); }

void PairingHostSession::wipe() {
    keys_.j2h.wipe();
    keys_.h2j.wipe();
    wipeString(keys_.topic_hex);
    OPENSSL_cleanse(code8_.data(), code8_.size());
    OPENSSL_cleanse(h_ed_.data(), h_ed_.size());
    OPENSSL_cleanse(h_x_.data(), h_x_.size());
    OPENSSL_cleanse(j_ed_.data(), j_ed_.size());
    OPENSSL_cleanse(j_x_.data(), j_x_.size());
    OPENSSL_cleanse(commit_.data(), commit_.size());
    OPENSSL_cleanse(nj_.data(), nj_.size());
    OPENSSL_cleanse(nh_.data(), nh_.size());
    OPENSSL_cleanse(commit_echo_.data(), commit_echo_.size());
    if (!challenge_wire_.empty()) {
        OPENSSL_cleanse(challenge_wire_.data(), challenge_wire_.size());
    }
    if (!last_outbound_.empty()) {
        OPENSSL_cleanse(last_outbound_.data(), last_outbound_.size());
    }
    challenge_wire_.clear();
    last_outbound_.clear();
    has_last_outbound_ = false;
    sas_text_.clear();
    peer_device_id_.clear();
    failure_message_.clear();
}

bool PairingHostSession::randomFill(std::uint8_t* out, std::size_t len, std::string& error_out) {
    std::string error;
    if (!resolveRandom(random_fn_)(out, len, &error)) {
        return failStr(error_out, "failed to read randomness");
    }
    return true;
}

bool PairingHostSession::init(const std::array<std::uint8_t, kPairingCodeBytes>& code8,
                              const DeviceIdentity& identity, std::uint64_t now_ms,
                              std::string* error_out, const PairingRandomFn& random_fn) {
    wipe();
    random_fn_ = random_fn;
    code8_ = code8;
    h_ed_ = identity.ed25519PublicKey();
    h_x_ = identity.x25519PublicKey();
    std::string error;
    if (!derivePairingKeys(code8_, keys_, &error)) {
        return failStr(*error_out, error);
    }
    if (!randomFill(nh_.data(), nh_.size(), *error_out)) {
        return false;
    }
    state_ = PairingState::WaitingForJoiner;
    started_ms_ = now_ms;
    return true;
}

void PairingHostSession::setFailed(std::string message) {
    state_ = PairingState::Failed;
    failure_message_ = std::move(message);
    has_last_outbound_ = false;
    wants_invite_ = false;
}

void PairingHostSession::setLastOutbound(std::vector<std::uint8_t> frame, std::uint64_t now_ms) {
    if (!last_outbound_.empty()) {
        OPENSSL_cleanse(last_outbound_.data(), last_outbound_.size());
    }
    last_outbound_ = std::move(frame);
    last_outbound_ms_ = now_ms;
    has_last_outbound_ = !last_outbound_.empty();
}

bool PairingHostSession::sendChallenge(PairingOutFrames& out, std::string& error_out) {
    std::vector<std::uint8_t> plaintext;
    plaintext.reserve(128);
    appendBytes(plaintext, commit_echo_);
    appendBytes(plaintext, h_ed_);
    appendBytes(plaintext, h_x_);
    appendBytes(plaintext, nh_);
    std::vector<std::uint8_t> wire;
    if (!sealDirectional(keys_.h2j, static_cast<std::uint8_t>(PairingFrameType::Challenge),
                         keys_.sid, plaintext, wire, &error_out)) {
        OPENSSL_cleanse(plaintext.data(), plaintext.size());
        return false;
    }
    OPENSSL_cleanse(plaintext.data(), plaintext.size());
    challenge_wire_ = wire;
    out.push_back(std::move(wire));
    return true;
}

bool PairingHostSession::handleInbound(std::span<const std::uint8_t> wire, std::uint64_t now_ms,
                                       PairingOutFrames& out, std::string& error_out) {
    if (state_ == PairingState::Done || state_ == PairingState::Failed) {
        return true;
    }
    if (now_ms >= started_ms_ + kPairingHostTtlMs) {
        std::vector<std::uint8_t> abort_wire;
        const std::uint8_t reason = static_cast<std::uint8_t>(PairingAbortReason::Expired);
        (void)sealDirectional(keys_.h2j, static_cast<std::uint8_t>(PairingFrameType::AbortHost),
                              keys_.sid, std::span<const std::uint8_t>(&reason, 1), abort_wire,
                              &error_out);
        if (!abort_wire.empty()) {
            out.push_back(std::move(abort_wire));
        }
        setFailed(pairingExpiredMessage());
        return true;
    }

    PairingFrame frame;
    if (!parsePairingFrameWire(wire, frame, &error_out)) {
        return false;
    }
    switch (static_cast<PairingFrameType>(frame.type)) {
        case PairingFrameType::Hello:
        case PairingFrameType::Reveal:
        case PairingFrameType::Confirm:
        case PairingFrameType::Done:
        case PairingFrameType::AbortJoiner:
            break;
        default:
            return false;  // wrong direction / unknown type
    }
    SecretBytes plaintext;
    if (!openPairingFramePayload(keys_.j2h, keys_.sid, frame, plaintext, &error_out)) {
        return false;
    }

    switch (static_cast<PairingFrameType>(frame.type)) {
        case PairingFrameType::Hello: {
            if (plaintext.size() != 96) {
                return false;
            }
            std::array<std::uint8_t, 32> j_ed{};
            std::array<std::uint8_t, 32> j_x{};
            std::array<std::uint8_t, 32> commit{};
            std::memcpy(j_ed.data(), plaintext.data(), 32);
            std::memcpy(j_x.data(), plaintext.data() + 32, 32);
            std::memcpy(commit.data(), plaintext.data() + 64, 32);
            if (!bound_) {
                if (CRYPTO_memcmp(j_ed.data(), h_ed_.data(), h_ed_.size()) == 0) {
                    const std::uint8_t reason = static_cast<std::uint8_t>(PairingAbortReason::Rejected);
                    std::vector<std::uint8_t> abort_wire;
                    (void)sealDirectional(keys_.h2j,
                                          static_cast<std::uint8_t>(PairingFrameType::AbortHost),
                                          keys_.sid, std::span<const std::uint8_t>(&reason, 1),
                                          abort_wire, &error_out);
                    if (!abort_wire.empty()) {
                        out.push_back(std::move(abort_wire));
                    }
                    setFailed("A device cannot pair with itself. Start again.");
                    return true;
                }
                if (is_revoked_fn_ && is_revoked_fn_(j_ed)) {
                    const std::uint8_t reason = static_cast<std::uint8_t>(PairingAbortReason::Rejected);
                    std::vector<std::uint8_t> abort_wire;
                    (void)sealDirectional(keys_.h2j,
                                          static_cast<std::uint8_t>(PairingFrameType::AbortHost),
                                          keys_.sid, std::span<const std::uint8_t>(&reason, 1),
                                          abort_wire, &error_out);
                    if (!abort_wire.empty()) {
                        out.push_back(std::move(abort_wire));
                    }
                    setFailed("That device was removed from this household. Start again.");
                    return true;
                }
                j_ed_ = j_ed;
                j_x_ = j_x;
                commit_ = commit;
                commit_echo_ = commit;
                bound_ = true;
                peer_device_id_ = deviceIdHexFor(j_ed_);
                if (!sendChallenge(out, error_out)) {
                    return false;
                }
                if (!out.empty()) {
                    setLastOutbound(out.back(), now_ms);
                }
                return true;
            }
            if (CRYPTO_memcmp(commit.data(), commit_.data(), commit_.size()) != 0) {
                return true;  // the code is bound to the first joiner
            }
            if (!challenge_wire_.empty()) {
                pushResealed(keys_.h2j, keys_.sid, challenge_wire_, out);
                setLastOutbound(challenge_wire_, now_ms);
            }
            return true;
        }
        case PairingFrameType::Reveal: {
            if (!bound_ || plaintext.size() != 32) {
                return true;
            }
            std::array<std::uint8_t, 32> nj{};
            std::memcpy(nj.data(), plaintext.data(), 32);
            if (sas_shown_) {
                if (CRYPTO_memcmp(nj.data(), nj_.data(), nj_.size()) == 0) {
                    return true;  // idempotent duplicate
                }
                return true;
            }
            const std::array<std::uint8_t, 32> expected =
                computeCommit(keys_.sid, nj, j_ed_, j_x_);
            if (CRYPTO_memcmp(expected.data(), commit_.data(), commit_.size()) != 0) {
                const std::uint8_t reason = static_cast<std::uint8_t>(PairingAbortReason::Rejected);
                std::vector<std::uint8_t> abort_wire;
                (void)sealDirectional(keys_.h2j,
                                      static_cast<std::uint8_t>(PairingFrameType::AbortHost),
                                      keys_.sid, std::span<const std::uint8_t>(&reason, 1),
                                      abort_wire, &error_out);
                if (!abort_wire.empty()) {
                    out.push_back(std::move(abort_wire));
                }
                setFailed("Pairing failed. Start again.");
                return true;
            }
            nj_ = nj;
            const std::uint32_t sas =
                computePairingSas(keys_.sid, j_ed_, j_x_, h_ed_, h_x_, nj_, nh_);
            sas_text_ = formatPairingSas(sas);
            sas_shown_ = true;
            state_ = PairingState::SasShown;
            has_last_outbound_ = false;
            return true;
        }
        case PairingFrameType::Confirm: {
            if (!sas_shown_ || plaintext.size() != 1 || plaintext.data()[0] != 0x01) {
                return true;
            }
            joiner_confirmed_ = true;
            if (host_confirmed_) {
                wants_invite_ = true;
                state_ = PairingState::JoinerConfirmed;
            }
            // Otherwise stay on SasShown: this user has not answered yet, and
            // the screen only offers "Yes, they match" in that state.
            return true;
        }
        case PairingFrameType::Done: {
            if (plaintext.size() != 1 || plaintext.data()[0] != 0x01) {
                return true;
            }
            state_ = PairingState::Done;
            done_ = true;
            has_last_outbound_ = false;
            return true;
        }
        case PairingFrameType::AbortJoiner: {
            if (plaintext.size() != 1) {
                return true;
            }
            setFailed(pairingAbortMessage(plaintext.data()[0]));
            return true;
        }
        default:
            return true;
    }
}

bool PairingHostSession::confirmUser(bool match, std::uint64_t /*now_ms*/, PairingOutFrames& out,
                                     std::string& error_out) {
    if (state_ == PairingState::Done || state_ == PairingState::Failed) {
        return true;
    }
    if (!match) {
        const std::uint8_t reason = static_cast<std::uint8_t>(PairingAbortReason::SasMismatch);
        std::vector<std::uint8_t> abort_wire;
        (void)sealDirectional(keys_.h2j, static_cast<std::uint8_t>(PairingFrameType::AbortHost),
                              keys_.sid, std::span<const std::uint8_t>(&reason, 1), abort_wire,
                              &error_out);
        if (!abort_wire.empty()) {
            out.push_back(std::move(abort_wire));
        }
        setFailed("The numbers didn't match. Pairing was cancelled. Start again.");
        return true;
    }
    // A "yes" only means something once the user has seen the numbers.
    if (!sas_shown_) {
        return failStr(error_out, "The numbers are not shown yet.");
    }
    host_confirmed_ = true;
    wants_invite_ = joiner_confirmed_;
    state_ = PairingState::HostConfirmed;
    return true;
}

bool PairingHostSession::tick(std::uint64_t now_ms, PairingOutFrames& out, std::string& error_out) {
    if (state_ == PairingState::Done || state_ == PairingState::Failed ||
        state_ == PairingState::None) {
        return true;
    }
    if (now_ms >= started_ms_ + kPairingHostTtlMs) {
        const std::uint8_t reason = static_cast<std::uint8_t>(PairingAbortReason::Expired);
        std::vector<std::uint8_t> abort_wire;
        (void)sealDirectional(keys_.h2j, static_cast<std::uint8_t>(PairingFrameType::AbortHost),
                              keys_.sid, std::span<const std::uint8_t>(&reason, 1), abort_wire,
                              &error_out);
        if (!abort_wire.empty()) {
            out.push_back(std::move(abort_wire));
        }
        setFailed(pairingExpiredMessage());
        return true;
    }
    if (has_last_outbound_ && now_ms >= last_outbound_ms_ + kPairingRetransmitMs) {
        pushResealed(keys_.h2j, keys_.sid, last_outbound_, out);
        last_outbound_ms_ = now_ms;
    }
    return true;
}

bool PairingHostSession::provideInvite(std::span<const std::uint8_t> kdp2,
                                       PairingOutFrames& out, std::string& error_out) {
    if (!wants_invite_) {
        return failStr(error_out, "no pairing invite is pending");
    }
    const std::size_t plaintext_size = 4 + kdp2.size();
    if (kPairingFramePrefixBytes + plaintext_size + kPairingTagBytes > kMaxPairingFrameBytes) {
        return failStr(error_out, "This household is too large for quick pairing. Use Manual pairing.");
    }
    std::vector<std::uint8_t> plaintext;
    plaintext.reserve(plaintext_size);
    appendBe32(plaintext, static_cast<std::uint32_t>(kdp2.size()));
    appendBytes(plaintext, kdp2);
    std::vector<std::uint8_t> wire;
    if (!sealDirectional(keys_.h2j, static_cast<std::uint8_t>(PairingFrameType::Invite), keys_.sid,
                         plaintext, wire, &error_out)) {
        OPENSSL_cleanse(plaintext.data(), plaintext.size());
        return false;
    }
    OPENSSL_cleanse(plaintext.data(), plaintext.size());
    out.push_back(std::move(wire));
    setLastOutbound(out.back(), last_outbound_ms_);
    invite_sent_ = true;
    wants_invite_ = false;
    state_ = PairingState::InviteSent;
    return true;
}

bool PairingHostSession::failInvite(const std::string& message, PairingOutFrames& out,
                                    std::string& error_out) {
    const std::uint8_t reason = static_cast<std::uint8_t>(PairingAbortReason::Rejected);
    std::vector<std::uint8_t> abort_wire;
    (void)sealDirectional(keys_.h2j, static_cast<std::uint8_t>(PairingFrameType::AbortHost),
                          keys_.sid, std::span<const std::uint8_t>(&reason, 1), abort_wire,
                          &error_out);
    if (!abort_wire.empty()) {
        out.push_back(std::move(abort_wire));
    }
    setFailed(message);
    return true;
}

bool PairingHostSession::buildAbort(std::uint8_t reason, std::vector<std::uint8_t>& wire_out,
                                    std::string& error_out) {
    return sealDirectional(keys_.h2j, static_cast<std::uint8_t>(PairingFrameType::AbortHost),
                           keys_.sid, std::span<const std::uint8_t>(&reason, 1), wire_out,
                           &error_out);
}

std::uint64_t PairingHostSession::expiresInS(std::uint64_t now_ms) const {
    if (state_ == PairingState::None || state_ == PairingState::Done ||
        state_ == PairingState::Failed) {
        return 0;
    }
    if (now_ms >= started_ms_ + kPairingHostTtlMs) {
        return 0;
    }
    return (started_ms_ + kPairingHostTtlMs - now_ms + 999) / 1000;
}

bool PairingHostSession::takeCompletionFlag() {
    if (state_ == PairingState::Done && !completion_reported_) {
        completion_reported_ = true;
        return true;
    }
    return false;
}

// ----------------------------------------------------------- joiner session --

PairingJoinerSession::~PairingJoinerSession() { wipe(); }

void PairingJoinerSession::wipe() {
    keys_.j2h.wipe();
    keys_.h2j.wipe();
    wipeString(keys_.topic_hex);
    OPENSSL_cleanse(code8_.data(), code8_.size());
    OPENSSL_cleanse(j_ed_.data(), j_ed_.size());
    OPENSSL_cleanse(j_x_.data(), j_x_.size());
    OPENSSL_cleanse(h_ed_.data(), h_ed_.size());
    OPENSSL_cleanse(h_x_.data(), h_x_.size());
    OPENSSL_cleanse(commit_.data(), commit_.size());
    OPENSSL_cleanse(nj_.data(), nj_.size());
    OPENSSL_cleanse(nh_.data(), nh_.size());
    if (!pending_invite_.empty()) {
        OPENSSL_cleanse(pending_invite_.data(), pending_invite_.size());
    }
    if (!last_outbound_.empty()) {
        OPENSSL_cleanse(last_outbound_.data(), last_outbound_.size());
    }
    pending_invite_.clear();
    last_outbound_.clear();
    has_last_outbound_ = false;
    sas_text_.clear();
    failure_message_.clear();
}

bool PairingJoinerSession::randomFill(std::uint8_t* out, std::size_t len, std::string& error_out) {
    std::string error;
    if (!resolveRandom(random_fn_)(out, len, &error)) {
        return failStr(error_out, "failed to read randomness");
    }
    return true;
}

bool PairingJoinerSession::init(const std::array<std::uint8_t, kPairingCodeBytes>& code8,
                                const DeviceIdentity& identity, std::uint64_t now_ms,
                                PairingOutFrames& out, std::string* error_out,
                                const PairingRandomFn& random_fn) {
    wipe();
    random_fn_ = random_fn;
    code8_ = code8;
    j_ed_ = identity.ed25519PublicKey();
    j_x_ = identity.x25519PublicKey();
    std::string error;
    if (!derivePairingKeys(code8_, keys_, &error)) {
        return failStr(*error_out, error);
    }
    if (!randomFill(nj_.data(), nj_.size(), *error_out)) {
        return false;
    }
    commit_ = computeCommit(keys_.sid, nj_, j_ed_, j_x_);
    started_ms_ = now_ms;
    state_ = PairingState::SentHello;
    if (!sendHello(out, *error_out)) {
        return false;
    }
    setLastOutbound(out.back(), now_ms);
    return true;
}

void PairingJoinerSession::setFailed(std::string message) {
    state_ = PairingState::Failed;
    failure_message_ = std::move(message);
    has_last_outbound_ = false;
    wants_adopt_ = false;
}

void PairingJoinerSession::setLastOutbound(std::vector<std::uint8_t> frame, std::uint64_t now_ms) {
    if (!last_outbound_.empty()) {
        OPENSSL_cleanse(last_outbound_.data(), last_outbound_.size());
    }
    last_outbound_ = std::move(frame);
    last_outbound_ms_ = now_ms;
    has_last_outbound_ = !last_outbound_.empty();
}

bool PairingJoinerSession::sendHello(PairingOutFrames& out, std::string& error_out) {
    std::vector<std::uint8_t> plaintext;
    plaintext.reserve(96);
    appendBytes(plaintext, j_ed_);
    appendBytes(plaintext, j_x_);
    appendBytes(plaintext, commit_);
    std::vector<std::uint8_t> wire;
    if (!sealDirectional(keys_.j2h, static_cast<std::uint8_t>(PairingFrameType::Hello), keys_.sid,
                         plaintext, wire, &error_out)) {
        OPENSSL_cleanse(plaintext.data(), plaintext.size());
        return false;
    }
    OPENSSL_cleanse(plaintext.data(), plaintext.size());
    out.push_back(std::move(wire));
    return true;
}

bool PairingJoinerSession::sendReveal(PairingOutFrames& out, std::string& error_out) {
    std::vector<std::uint8_t> wire;
    if (!sealDirectional(keys_.j2h, static_cast<std::uint8_t>(PairingFrameType::Reveal), keys_.sid,
                         nj_, wire, &error_out)) {
        return false;
    }
    out.push_back(std::move(wire));
    return true;
}

bool PairingJoinerSession::sendConfirm(PairingOutFrames& out, std::string& error_out) {
    const std::uint8_t marker = 0x01;
    std::vector<std::uint8_t> wire;
    if (!sealDirectional(keys_.j2h, static_cast<std::uint8_t>(PairingFrameType::Confirm), keys_.sid,
                         std::span<const std::uint8_t>(&marker, 1), wire, &error_out)) {
        return false;
    }
    out.push_back(std::move(wire));
    return true;
}

bool PairingJoinerSession::sendAbort(std::uint8_t reason, PairingOutFrames& out,
                                     std::string& error_out) {
    std::vector<std::uint8_t> wire;
    if (!sealDirectional(keys_.j2h, static_cast<std::uint8_t>(PairingFrameType::AbortJoiner),
                         keys_.sid, std::span<const std::uint8_t>(&reason, 1), wire, &error_out)) {
        return false;
    }
    out.push_back(std::move(wire));
    return true;
}

bool PairingJoinerSession::handleInbound(std::span<const std::uint8_t> wire, std::uint64_t now_ms,
                                         PairingOutFrames& out, std::string& error_out) {
    if (state_ == PairingState::Failed) {
        return true;
    }
    if (state_ == PairingState::Done) {
        // After Done the only thing worth answering is a repeated INVITE: the
        // host missed our DONE. Resend it at most `kPairingMaxDoneResends`
        // times; everything else is a silent no-op.
        PairingFrame frame;
        if (!parsePairingFrameWire(wire, frame, &error_out)) {
            return false;
        }
        if (static_cast<PairingFrameType>(frame.type) == PairingFrameType::Invite &&
            done_resends_ < kPairingMaxDoneResends && has_last_outbound_) {
            pushResealed(keys_.j2h, keys_.sid, last_outbound_, out);
            ++done_resends_;
        }
        return true;
    }
    if (!challenge_seen_ && now_ms >= started_ms_ + kPairingJoinerNoAnswerMs) {
        const std::uint8_t reason = static_cast<std::uint8_t>(PairingAbortReason::Expired);
        (void)sendAbort(reason, out, error_out);
        setFailed("No device answered. Check the code, and that both devices are on the same network.");
        return true;
    }
    if (now_ms >= started_ms_ + kPairingHostTtlMs) {
        const std::uint8_t reason = static_cast<std::uint8_t>(PairingAbortReason::Expired);
        (void)sendAbort(reason, out, error_out);
        setFailed(pairingExpiredMessage());
        return true;
    }

    PairingFrame frame;
    if (!parsePairingFrameWire(wire, frame, &error_out)) {
        return false;
    }
    switch (static_cast<PairingFrameType>(frame.type)) {
        case PairingFrameType::Challenge:
        case PairingFrameType::Invite:
        case PairingFrameType::AbortHost:
            break;
        default:
            return false;
    }
    SecretBytes plaintext;
    if (!openPairingFramePayload(keys_.h2j, keys_.sid, frame, plaintext, &error_out)) {
        return false;
    }

    switch (static_cast<PairingFrameType>(frame.type)) {
        case PairingFrameType::Challenge: {
            if (plaintext.size() != 128) {
                return false;
            }
            std::array<std::uint8_t, 32> commit_echo{};
            std::array<std::uint8_t, 32> h_ed{};
            std::array<std::uint8_t, 32> h_x{};
            std::array<std::uint8_t, 32> nh{};
            std::memcpy(commit_echo.data(), plaintext.data(), 32);
            std::memcpy(h_ed.data(), plaintext.data() + 32, 32);
            std::memcpy(h_x.data(), plaintext.data() + 64, 32);
            std::memcpy(nh.data(), plaintext.data() + 96, 32);
            if (!committed_) {
                if (CRYPTO_memcmp(commit_echo.data(), commit_.data(), commit_.size()) != 0) {
                    const std::uint8_t reason =
                        static_cast<std::uint8_t>(PairingAbortReason::Rejected);
                    (void)sendAbort(reason, out, error_out);
                    setFailed("Another device answered this code first. Start again with a new code.");
                    return true;
                }
                h_ed_ = h_ed;
                h_x_ = h_x;
                nh_ = nh;
                committed_ = true;
                challenge_seen_ = true;
                has_last_outbound_ = false;
                if (!sendReveal(out, error_out)) {
                    return false;
                }
                setLastOutbound(out.back(), now_ms);
                const std::uint32_t sas =
                    computePairingSas(keys_.sid, j_ed_, j_x_, h_ed_, h_x_, nj_, nh_);
                sas_text_ = formatPairingSas(sas);
                sas_shown_ = true;
                state_ = PairingState::SasShown;
                return true;
            }
            if (CRYPTO_memcmp(commit_echo.data(), commit_.data(), commit_.size()) != 0) {
                return true;
            }
            challenge_seen_ = true;
            if (has_last_outbound_) {
                pushResealed(keys_.j2h, keys_.sid, last_outbound_, out);
            }
            return true;
        }
        case PairingFrameType::Invite: {
            if (plaintext.size() < 4) {
                return false;
            }
            const std::uint32_t kdp2_len = readBe32(plaintext.data());
            if (static_cast<std::size_t>(kdp2_len) != plaintext.size() - 4) {
                return false;
            }
            pending_invite_.assign(plaintext.data() + 4, plaintext.data() + plaintext.size());
            invite_received_ = true;
            if (confirmed_ && !invite_applied_) {
                wants_adopt_ = true;
            }
            return true;
        }
        case PairingFrameType::AbortHost: {
            if (plaintext.size() != 1) {
                return true;
            }
            setFailed(pairingAbortMessage(plaintext.data()[0]));
            return true;
        }
        default:
            return true;
    }
}

bool PairingJoinerSession::confirmUser(bool match, std::uint64_t now_ms, PairingOutFrames& out,
                                       std::string& error_out) {
    if (state_ == PairingState::Done || state_ == PairingState::Failed) {
        return true;
    }
    if (!match) {
        const std::uint8_t reason = static_cast<std::uint8_t>(PairingAbortReason::SasMismatch);
        (void)sendAbort(reason, out, error_out);
        setFailed("The numbers didn't match. Pairing was cancelled. Start again.");
        return true;
    }
    if (!committed_) {
        return true;
    }
    if (!confirmed_) {
        confirmed_ = true;
        if (!sendConfirm(out, error_out)) {
            return false;
        }
        setLastOutbound(out.back(), now_ms);
        state_ = PairingState::Confirmed;
    }
    if (invite_received_ && !invite_applied_) {
        wants_adopt_ = true;
    }
    return true;
}

bool PairingJoinerSession::tick(std::uint64_t now_ms, PairingOutFrames& out, std::string& error_out) {
    if (state_ == PairingState::Done || state_ == PairingState::Failed ||
        state_ == PairingState::None) {
        return true;
    }
    if (!challenge_seen_ && now_ms >= started_ms_ + kPairingJoinerNoAnswerMs) {
        const std::uint8_t reason = static_cast<std::uint8_t>(PairingAbortReason::Expired);
        (void)sendAbort(reason, out, error_out);
        setFailed("No device answered. Check the code, and that both devices are on the same network.");
        return true;
    }
    if (now_ms >= started_ms_ + kPairingHostTtlMs) {
        const std::uint8_t reason = static_cast<std::uint8_t>(PairingAbortReason::Expired);
        (void)sendAbort(reason, out, error_out);
        setFailed(pairingExpiredMessage());
        return true;
    }
    if (has_last_outbound_ && now_ms >= last_outbound_ms_ + kPairingRetransmitMs) {
        pushResealed(keys_.j2h, keys_.sid, last_outbound_, out);
        last_outbound_ms_ = now_ms;
    }
    return true;
}

std::string PairingJoinerSession::expectedSenderEd25519Hex() const { return toHex(h_ed_); }

std::string PairingJoinerSession::pendingInviteHex() const { return toHex(pending_invite_); }

bool PairingJoinerSession::inviteAdopted(PairingOutFrames& out, std::string& error_out) {
    if (!wants_adopt_) {
        return failStr(error_out, "no pairing invite is pending");
    }
    invite_applied_ = true;
    wants_adopt_ = false;
    const std::uint8_t marker = 0x01;
    std::vector<std::uint8_t> wire;
    if (!sealDirectional(keys_.j2h, static_cast<std::uint8_t>(PairingFrameType::Done), keys_.sid,
                         std::span<const std::uint8_t>(&marker, 1), wire, &error_out)) {
        return false;
    }
    out.push_back(std::move(wire));
    setLastOutbound(out.back(), last_outbound_ms_);
    state_ = PairingState::Done;
    done_ = true;
    return true;
}

bool PairingJoinerSession::inviteFailed(const std::string& message, PairingOutFrames& out,
                                        std::string& error_out) {
    const std::uint8_t reason = static_cast<std::uint8_t>(PairingAbortReason::Rejected);
    (void)sendAbort(reason, out, error_out);
    setFailed(message);
    return true;
}

bool PairingJoinerSession::buildAbort(std::uint8_t reason, std::vector<std::uint8_t>& wire_out,
                                      std::string& error_out) {
    return sealDirectional(keys_.j2h, static_cast<std::uint8_t>(PairingFrameType::AbortJoiner),
                           keys_.sid, std::span<const std::uint8_t>(&reason, 1), wire_out,
                           &error_out);
}

std::uint64_t PairingJoinerSession::expiresInS(std::uint64_t now_ms) const {
    if (state_ == PairingState::None || state_ == PairingState::Done ||
        state_ == PairingState::Failed) {
        return 0;
    }
    if (now_ms >= started_ms_ + kPairingHostTtlMs) {
        return 0;
    }
    return (started_ms_ + kPairingHostTtlMs - now_ms + 999) / 1000;
}

bool PairingJoinerSession::takeCompletionFlag() {
    if (state_ == PairingState::Done && !completion_reported_) {
        completion_reported_ = true;
        return true;
    }
    return false;
}

}  // namespace kindesk
