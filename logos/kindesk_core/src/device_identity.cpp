#include "device_identity.hpp"

#include <algorithm>
#include <climits>
#include <cstring>
#include <limits>
#include <memory>
#include <utility>

#include <openssl/core_names.h>
#include <openssl/evp.h>
#include <openssl/kdf.h>
#include <openssl/params.h>

#include "secret_wipe.hpp"
#include "storage_adapter.hpp"

namespace kindesk {
namespace {

constexpr char kPairHkdfSalt[] = "kindesk-pair-v1";
constexpr char kInviteHkdfInfoPrefix[] = "kindesk:v1:epoch-invite:";
constexpr char kKeyringInviteHkdfInfoPrefix[] = "kindesk:v1:keyring-invite:";
constexpr char kFrameSignatureDomain[] = "KDS1-SIG";
/// Domain separator for `computeSignedFrameDigest()` — the frozen historical
/// allowlist's key.
constexpr char kFrameDigestDomain[] = "KDS1-FRAME";
constexpr char kInviteSignatureDomain[] = "KDP1-SIG";
constexpr char kKeyringInviteSignatureDomain[] = "KDP2-SIG";
constexpr char kKeyUpdateSignatureDomain[] = "KDK1-SIG";
constexpr char kKeyUpdateAuthorityDomain[] = "KDK1-AUTH";
constexpr char kBackupPointerSignatureDomain[] = "KDB1-SIG";
constexpr std::size_t kNonceBytes = 12;
constexpr std::size_t kTagBytes = 16;
constexpr std::size_t kAesKeyBytes = 32;
constexpr std::size_t kEd25519PrivateKeyBytes = 32;
constexpr std::size_t kSignatureBytes = 64;
/// `deviceIdHex()` is the first 8 bytes of the digest, rendered as 16 hex chars.
constexpr std::size_t kDeviceIdBytes = 8;

constexpr char kInviteMagic[4] = {'K', 'D', 'P', '1'};
constexpr char kKeyringInviteMagic[4] = {'K', 'D', 'P', '2'};
constexpr char kFrameMagic[4] = {'K', 'D', 'S', '1'};
constexpr char kKeyUpdateMagic[4] = {'K', 'D', 'K', '1'};
constexpr char kBackupPointerMagic[4] = {'K', 'D', 'B', '1'};
/// The 16-hex-character device id every `PublicPeer` carries.
constexpr std::size_t kDeviceIdHexBytes = 16;
constexpr std::uint8_t kWireVersion = 0x01;
constexpr std::uint8_t kWireVersionV2 = 0x02;

bool failWith(std::string* error_out, const char* message) {
    if (error_out != nullptr) {
        *error_out = message;
    }
    return false;
}

using PkeyPtr = std::unique_ptr<EVP_PKEY, decltype(&EVP_PKEY_free)>;
using MdCtxPtr = std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)>;
using CipherCtxPtr = std::unique_ptr<EVP_CIPHER_CTX, decltype(&EVP_CIPHER_CTX_free)>;

void appendBytes(std::vector<std::uint8_t>& out, std::span<const std::uint8_t> data) {
    out.insert(out.end(), data.begin(), data.end());
}

void appendAscii(std::vector<std::uint8_t>& out, std::string_view text) {
    out.insert(out.end(), text.begin(), text.end());
}

void appendBe16(std::vector<std::uint8_t>& out, std::uint16_t value) {
    out.push_back(static_cast<std::uint8_t>((value >> 8) & 0xff));
    out.push_back(static_cast<std::uint8_t>(value & 0xff));
}

void appendBe32(std::vector<std::uint8_t>& out, std::uint32_t value) {
    out.push_back(static_cast<std::uint8_t>((value >> 24) & 0xff));
    out.push_back(static_cast<std::uint8_t>((value >> 16) & 0xff));
    out.push_back(static_cast<std::uint8_t>((value >> 8) & 0xff));
    out.push_back(static_cast<std::uint8_t>(value & 0xff));
}

void appendBe64(std::vector<std::uint8_t>& out, std::uint64_t value) {
    for (int shift = 56; shift >= 0; shift -= 8) {
        out.push_back(static_cast<std::uint8_t>((value >> shift) & 0xff));
    }
}

std::uint16_t readBe16(std::span<const std::uint8_t> data, std::size_t offset) {
    return static_cast<std::uint16_t>((static_cast<std::uint16_t>(data[offset]) << 8) |
                                      static_cast<std::uint16_t>(data[offset + 1]));
}

std::uint32_t readBe32(std::span<const std::uint8_t> data, std::size_t offset) {
    return (static_cast<std::uint32_t>(data[offset]) << 24) |
           (static_cast<std::uint32_t>(data[offset + 1]) << 16) |
           (static_cast<std::uint32_t>(data[offset + 2]) << 8) |
           static_cast<std::uint32_t>(data[offset + 3]);
}

std::uint64_t readBe64(std::span<const std::uint8_t> data, std::size_t offset) {
    std::uint64_t value = 0;
    for (std::size_t i = 0; i < 8; ++i) {
        value = (value << 8) | static_cast<std::uint64_t>(data[offset + i]);
    }
    return value;
}

/// True only for exactly 64 lowercase hex characters — the opaque topic id
/// shape `deriveTopicIdHex()` produces.
bool isTopicIdHex(const std::string& value) {
    if (value.size() != kTopicIdHexBytes) {
        return false;
    }
    return std::all_of(value.begin(), value.end(), [](char c) {
        return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
    });
}

bool isLowerHexFixed(const std::string& value, std::size_t expected_size) {
    if (value.size() != expected_size) {
        return false;
    }
    return std::all_of(value.begin(), value.end(), [](char c) {
        return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
    });
}

/// Reads `count` bytes at `offset`, refusing to run past the end of `data`.
bool takeBytes(std::span<const std::uint8_t> data, std::size_t& offset, std::size_t count,
               std::span<const std::uint8_t>& out) {
    if (count > data.size() || offset > data.size() - count) {
        return false;
    }
    out = data.subspan(offset, count);
    offset += count;
    return true;
}

/// HKDF-SHA256 with an explicit salt. `out_len` must fit in `int`.
bool hkdfWithSalt(std::span<const std::uint8_t> ikm, std::string_view salt,
                  std::span<const std::uint8_t> info, std::uint8_t* out, std::size_t out_len,
                  std::string* error_out) {
    if (out == nullptr || out_len == 0 || out_len > static_cast<std::size_t>(INT_MAX)) {
        return failWith(error_out, "invalid HKDF output length");
    }
    EVP_KDF* kdf = EVP_KDF_fetch(nullptr, "HKDF", nullptr);
    if (kdf == nullptr) {
        return failWith(error_out, "EVP_KDF_fetch(HKDF) failed");
    }
    EVP_KDF_CTX* ctx = EVP_KDF_CTX_new(kdf);
    EVP_KDF_free(kdf);
    if (ctx == nullptr) {
        return failWith(error_out, "EVP_KDF_CTX_new failed");
    }

    char digest_name[] = "SHA256";
    OSSL_PARAM params[5];
    params[0] = OSSL_PARAM_construct_utf8_string(OSSL_KDF_PARAM_DIGEST, digest_name, 0);
    params[1] = OSSL_PARAM_construct_octet_string(
        OSSL_KDF_PARAM_KEY, const_cast<std::uint8_t*>(ikm.data()), ikm.size());
    params[2] = OSSL_PARAM_construct_octet_string(
        OSSL_KDF_PARAM_SALT, const_cast<char*>(salt.data()), salt.size());
    params[3] = OSSL_PARAM_construct_octet_string(
        OSSL_KDF_PARAM_INFO, const_cast<std::uint8_t*>(info.data()), info.size());
    params[4] = OSSL_PARAM_construct_end();

    const int rc = EVP_KDF_derive(ctx, out, out_len, params);
    EVP_KDF_CTX_free(ctx);
    if (rc != 1) {
        OPENSSL_cleanse(out, out_len);
        return failWith(error_out, "EVP_KDF_derive(HKDF) failed");
    }
    return true;
}

bool gcmSealBytes(std::span<const std::uint8_t, kAesKeyBytes> key, const std::uint8_t* nonce,
                  std::span<const std::uint8_t> aad, std::span<const std::uint8_t> plaintext,
                  std::uint8_t* ciphertext_out, std::uint8_t* tag_out, std::string* error_out) {
    if (plaintext.size() > static_cast<std::size_t>(INT_MAX) ||
        aad.size() > static_cast<std::size_t>(INT_MAX)) {
        return failWith(error_out, "AES-256-GCM input is too large");
    }
    CipherCtxPtr ctx(EVP_CIPHER_CTX_new(), &EVP_CIPHER_CTX_free);
    if (ctx == nullptr) {
        return failWith(error_out, "EVP_CIPHER_CTX_new failed");
    }
    int produced = 0;
    int final_len = 0;
    const bool ok =
        EVP_EncryptInit_ex(ctx.get(), EVP_aes_256_gcm(), nullptr, nullptr, nullptr) == 1 &&
        EVP_CIPHER_CTX_ctrl(ctx.get(), EVP_CTRL_GCM_SET_IVLEN,
                            static_cast<int>(kNonceBytes), nullptr) == 1 &&
        EVP_EncryptInit_ex(ctx.get(), nullptr, nullptr, key.data(), nonce) == 1 &&
        (aad.empty() ||
         EVP_EncryptUpdate(ctx.get(), nullptr, &produced, aad.data(),
                           static_cast<int>(aad.size())) == 1) &&
        (plaintext.empty() ||
         EVP_EncryptUpdate(ctx.get(), ciphertext_out, &produced, plaintext.data(),
                           static_cast<int>(plaintext.size())) == 1) &&
        EVP_EncryptFinal_ex(ctx.get(), ciphertext_out + produced, &final_len) == 1 &&
        EVP_CIPHER_CTX_ctrl(ctx.get(), EVP_CTRL_GCM_GET_TAG, static_cast<int>(kTagBytes),
                            tag_out) == 1;
    if (!ok) {
        return failWith(error_out, "AES-256-GCM encryption failed");
    }
    return true;
}

bool gcmOpenBytes(std::span<const std::uint8_t, kAesKeyBytes> key, const std::uint8_t* nonce,
                  std::span<const std::uint8_t> aad, std::span<const std::uint8_t> ciphertext,
                  const std::uint8_t* tag, std::uint8_t* plaintext_out, std::string* error_out) {
    if (ciphertext.size() > static_cast<std::size_t>(INT_MAX) ||
        aad.size() > static_cast<std::size_t>(INT_MAX)) {
        return failWith(error_out, "AES-256-GCM input is too large");
    }
    CipherCtxPtr ctx(EVP_CIPHER_CTX_new(), &EVP_CIPHER_CTX_free);
    if (ctx == nullptr) {
        return failWith(error_out, "EVP_CIPHER_CTX_new failed");
    }
    int produced = 0;
    int final_len = 0;
    const bool ok =
        EVP_DecryptInit_ex(ctx.get(), EVP_aes_256_gcm(), nullptr, nullptr, nullptr) == 1 &&
        EVP_CIPHER_CTX_ctrl(ctx.get(), EVP_CTRL_GCM_SET_IVLEN,
                            static_cast<int>(kNonceBytes), nullptr) == 1 &&
        EVP_DecryptInit_ex(ctx.get(), nullptr, nullptr, key.data(), nonce) == 1 &&
        (aad.empty() ||
         EVP_DecryptUpdate(ctx.get(), nullptr, &produced, aad.data(),
                           static_cast<int>(aad.size())) == 1) &&
        (ciphertext.empty() ||
         EVP_DecryptUpdate(ctx.get(), plaintext_out, &produced, ciphertext.data(),
                           static_cast<int>(ciphertext.size())) == 1) &&
        EVP_CIPHER_CTX_ctrl(ctx.get(), EVP_CTRL_GCM_SET_TAG, static_cast<int>(kTagBytes),
                            const_cast<std::uint8_t*>(tag)) == 1 &&
        EVP_DecryptFinal_ex(ctx.get(), plaintext_out + produced, &final_len) == 1;
    if (!ok) {
        return failWith(error_out, "AES-256-GCM authentication failed");
    }
    return true;
}

/// `SHA-256(domain || context || body)` — the one shape both frame types sign.
std::array<std::uint8_t, 32> domainDigest(std::string_view domain, std::string_view context,
                                          std::span<const std::uint8_t> body) {
    Sha256Hasher hasher;
    std::vector<std::uint8_t> prefix;
    prefix.reserve(domain.size() + context.size());
    appendAscii(prefix, domain);
    appendAscii(prefix, context);
    hasher.update(prefix);
    hasher.update(body);
    std::array<std::uint8_t, 32> digest{};
    hasher.final(digest);
    return digest;
}

/// X25519 ECDH between `private_key` and `peer_public`, wiped on every exit.
bool deriveSharedSecret(const SecretKey32& private_key,
                        const std::array<std::uint8_t, 32>& peer_public, SecretKey32& shared_out,
                        std::string* error_out) {
    PkeyPtr priv(EVP_PKEY_new_raw_private_key(EVP_PKEY_X25519, nullptr, private_key.view().data(),
                                              private_key.view().size()),
                 &EVP_PKEY_free);
    if (priv == nullptr) {
        return failWith(error_out, "EVP_PKEY_new_raw_private_key(X25519) failed");
    }
    PkeyPtr peer(
        EVP_PKEY_new_raw_public_key(EVP_PKEY_X25519, nullptr, peer_public.data(), peer_public.size()),
        &EVP_PKEY_free);
    if (peer == nullptr) {
        return failWith(error_out, "EVP_PKEY_new_raw_public_key(X25519) failed");
    }
    std::unique_ptr<EVP_PKEY_CTX, decltype(&EVP_PKEY_CTX_free)> ctx(
        EVP_PKEY_CTX_new(priv.get(), nullptr), &EVP_PKEY_CTX_free);
    if (ctx == nullptr) {
        return failWith(error_out, "EVP_PKEY_CTX_new(X25519) failed");
    }
    std::size_t shared_len = 0;
    if (EVP_PKEY_derive_init(ctx.get()) != 1 ||
        EVP_PKEY_derive_set_peer(ctx.get(), peer.get()) != 1 ||
        EVP_PKEY_derive(ctx.get(), nullptr, &shared_len) != 1) {
        return failWith(error_out, "EVP_PKEY_derive(X25519) length query failed");
    }
    if (shared_len != SecretKey32::kSize) {
        return failWith(error_out, "unexpected X25519 shared secret length");
    }
    SecretBytes buffer(shared_len);
    if (EVP_PKEY_derive(ctx.get(), buffer.data(), &shared_len) != 1) {
        return failWith(error_out, "EVP_PKEY_derive(X25519) failed");
    }
    if (!shared_out.assign(buffer.view())) {
        return failWith(error_out, "unexpected X25519 shared secret length");
    }
    return true;
}

/// `HKDF(ECDH, info_prefix || ephem || peer || sender)` as a GCM key.
///
/// Binding the recipient's X25519 public key into the info is what makes an
/// invite non-transferable: a frame replayed at another device derives a
/// different key and fails the GCM tag check.
bool deriveInviteKey(const SecretKey32& shared,
                     const std::array<std::uint8_t, 32>& ephem_pub,
                     const std::array<std::uint8_t, 32>& peer_pub,
                     const std::array<std::uint8_t, 32>& sender_ed25519_pub,
                     std::string_view info_prefix, SecretKey32& key_out,
                     std::string* error_out) {
    std::vector<std::uint8_t> info;
    info.reserve(info_prefix.size() + 3 * 32);
    appendAscii(info, info_prefix);
    appendBytes(info, ephem_pub);
    appendBytes(info, peer_pub);
    appendBytes(info, sender_ed25519_pub);

    SecretBytes derived(kAesKeyBytes);
    if (!hkdfWithSalt(shared.view(), std::string_view(kPairHkdfSalt, sizeof(kPairHkdfSalt) - 1),
                      info, derived.data(), derived.size(), error_out)) {
        return false;
    }
    if (!key_out.assign(derived.view())) {
        return failWith(error_out, "derived pairing key has the wrong length");
    }
    return true;
}

bool rawKeypairFromAlg(const char* algorithm, SecretKey32& private_out,
                       std::array<std::uint8_t, 32>& public_out, std::string* error_out) {
    PkeyPtr pkey(EVP_PKEY_Q_keygen(nullptr, nullptr, algorithm), &EVP_PKEY_free);
    if (pkey == nullptr) {
        return failWith(error_out, "EVP_PKEY_Q_keygen failed");
    }
    std::array<std::uint8_t, kEd25519PrivateKeyBytes> raw_private{};
    std::size_t private_len = raw_private.size();
    if (EVP_PKEY_get_raw_private_key(pkey.get(), raw_private.data(), &private_len) != 1 ||
        private_len != raw_private.size()) {
        wipeBytes(raw_private.data(), raw_private.size());
        return failWith(error_out, "EVP_PKEY_get_raw_private_key failed");
    }
    std::size_t public_len = public_out.size();
    const bool public_ok =
        EVP_PKEY_get_raw_public_key(pkey.get(), public_out.data(), &public_len) == 1 &&
        public_len == public_out.size();
    const bool assigned = public_ok && private_out.assign(raw_private);
    wipeBytes(raw_private.data(), raw_private.size());
    if (!public_ok) {
        return failWith(error_out, "EVP_PKEY_get_raw_public_key failed");
    }
    if (!assigned) {
        return failWith(error_out, "raw private key has an unexpected length");
    }
    return true;
}

/// Renders the first `kDeviceIdBytes` of `SHA-256(ed25519_pub)` as 16 hex chars.
std::string deviceIdForPublicKey(const std::array<std::uint8_t, 32>& ed25519_pub) {
    const std::array<std::uint8_t, 32> digest = sha256(ed25519_pub);
    return toHex(std::span<const std::uint8_t>(digest.data(), kDeviceIdBytes));
}

/// What distinguishes the two invite frame families. Everything else — the
/// ephemeral X25519 agreement, the HKDF, the AES-256-GCM AAD and the Ed25519
/// signature — is shared, so a hardening fix lands in both at once.
struct InviteShape {
    std::span<const std::uint8_t> magic;
    std::string_view signature_domain;
    std::string_view hkdf_info_prefix;
    bool has_epoch;
    std::uint8_t max_version;
};

const InviteShape kEpochInviteShape{
    std::span<const std::uint8_t>(reinterpret_cast<const std::uint8_t*>(kInviteMagic),
                                  sizeof(kInviteMagic)),
    std::string_view(kInviteSignatureDomain, sizeof(kInviteSignatureDomain) - 1),
    std::string_view(kInviteHkdfInfoPrefix, sizeof(kInviteHkdfInfoPrefix) - 1),
    true,
    kWireVersion};

const InviteShape kKeyringInviteShape{
    std::span<const std::uint8_t>(reinterpret_cast<const std::uint8_t*>(kKeyringInviteMagic),
                                  sizeof(kKeyringInviteMagic)),
    std::string_view(kKeyringInviteSignatureDomain, sizeof(kKeyringInviteSignatureDomain) - 1),
    std::string_view(kKeyringInviteHkdfInfoPrefix, sizeof(kKeyringInviteHkdfInfoPrefix) - 1),
    false,
    kWireVersionV2};

constexpr std::size_t invitePrefixBytes(const InviteShape& shape) {
    return 4 + 1 + (shape.has_epoch ? 4u : 0u) + 32 + 32 + kNonceBytes + 4;
}

/// Seals `plaintext` to exactly one recipient and signs the whole frame.
bool sealInviteFrame(const DeviceIdentity& sender,
                     const std::array<std::uint8_t, 32>& recipient_x25519_pub,
                     const InviteShape& shape, std::uint32_t epoch,
                     std::span<const std::uint8_t> plaintext,
                     std::vector<std::uint8_t>& invite_out, std::string* error_out,
                     std::uint8_t wire_version = kWireVersion) {
    invite_out.clear();
    if (wire_version == 0 || wire_version > shape.max_version) {
        return failWith(error_out, "unsupported pairing invite version");
    }
    if (shape.has_epoch && epoch == 0) {
        return failWith(error_out, "epoch 0 is never a real epoch");
    }
    if (plaintext.empty() || plaintext.size() > static_cast<std::size_t>(INT_MAX)) {
        return failWith(error_out, "pairing invite payload has an unusable length");
    }

    // Fresh ephemeral X25519 keypair: the invite is sealed to exactly one
    // recipient and reveals nothing to a later reader of the same frame.
    SecretKey32 ephem_private;
    std::array<std::uint8_t, 32> ephem_pub{};
    if (!rawKeypairFromAlg("X25519", ephem_private, ephem_pub, error_out)) {
        return false;
    }

    SecretKey32 shared;
    if (!deriveSharedSecret(ephem_private, recipient_x25519_pub, shared, error_out)) {
        return false;
    }

    SecretKey32 content_key;
    if (!deriveInviteKey(shared, ephem_pub, recipient_x25519_pub, sender.ed25519PublicKey(),
                         shape.hkdf_info_prefix, content_key, error_out)) {
        return false;
    }

    std::array<std::uint8_t, kNonceBytes> nonce{};
    if (!randomBytes(nonce.data(), nonce.size(), error_out)) {
        return false;
    }

    // Everything up to (and including) the ciphertext length is authenticated
    // as AAD, so a rewritten epoch or sender key fails the GCM tag check before
    // the signature is even considered.
    std::vector<std::uint8_t> frame;
    frame.reserve(invitePrefixBytes(shape) + plaintext.size() + kTagBytes +
                  kInviteSignatureBytes);
    appendBytes(frame, shape.magic);
    frame.push_back(wire_version);
    if (shape.has_epoch) {
        appendBe32(frame, epoch);
    }
    appendBytes(frame, sender.ed25519PublicKey());
    appendBytes(frame, ephem_pub);
    appendBytes(frame, nonce);
    appendBe32(frame, static_cast<std::uint32_t>(plaintext.size()));

    const std::span<const std::uint8_t> aad(frame.data(), frame.size());
    std::vector<std::uint8_t> ciphertext(plaintext.size());
    std::array<std::uint8_t, kTagBytes> tag{};
    if (!gcmSealBytes(content_key.view(), nonce.data(), aad, plaintext, ciphertext.data(),
                      tag.data(), error_out)) {
        return false;
    }
    appendBytes(frame, ciphertext);
    appendBytes(frame, tag);

    const std::array<std::uint8_t, 32> digest =
        domainDigest(shape.signature_domain, std::string_view(),
                     std::span<const std::uint8_t>(frame.data(), frame.size()));
    std::array<std::uint8_t, kSignatureBytes> signature{};
    if (!sender.signEd25519(digest, signature, error_out)) {
        return false;
    }
    appendBytes(frame, signature);

    invite_out = std::move(frame);
    return true;
}

/// Verifies and opens one invite frame. The signature is checked before any key
/// agreement, so a forged frame never drives an ECDH with attacker-chosen keys.
bool openInviteFrame(const DeviceIdentity& recipient,
                     const std::array<std::uint8_t, 32>& expected_sender_ed25519_pub,
                     const InviteShape& shape, std::span<const std::uint8_t> invite,
                     std::uint32_t& epoch_out, SecretBytes& plaintext_out,
                     std::string* error_out, std::uint8_t* version_out = nullptr) {
    plaintext_out.clear();
    epoch_out = 0;
    if (version_out != nullptr) {
        *version_out = 0;
    }
    const std::size_t prefix_bytes = invitePrefixBytes(shape);
    if (invite.size() < prefix_bytes + kTagBytes + kInviteSignatureBytes) {
        return failWith(error_out, "pairing invite is too short");
    }
    if (invite.size() > kMaxKeyringInviteBytes) {
        return failWith(error_out, "pairing invite exceeds the maximum frame size");
    }
    if (std::memcmp(invite.data(), shape.magic.data(), shape.magic.size()) != 0) {
        return failWith(error_out, "pairing invite has the wrong magic");
    }
    const std::uint8_t wire_version = invite[shape.magic.size()];
    if (wire_version == 0 || wire_version > shape.max_version) {
        return failWith(error_out, "unsupported pairing invite version");
    }
    if (version_out != nullptr) {
        *version_out = wire_version;
    }

    std::size_t offset = shape.magic.size() + 1;
    if (shape.has_epoch) {
        epoch_out = readBe32(invite, offset);
        offset += 4;
        if (epoch_out == 0) {
            return failWith(error_out, "pairing invite carries epoch 0");
        }
    }

    std::span<const std::uint8_t> sender_pub;
    std::span<const std::uint8_t> ephem_pub;
    std::span<const std::uint8_t> nonce;
    std::span<const std::uint8_t> ciphertext;
    std::span<const std::uint8_t> tag;
    std::span<const std::uint8_t> signature;
    if (!takeBytes(invite, offset, 32, sender_pub) || !takeBytes(invite, offset, 32, ephem_pub) ||
        !takeBytes(invite, offset, kNonceBytes, nonce)) {
        return failWith(error_out, "pairing invite header is truncated");
    }
    const std::uint32_t ciphertext_len = readBe32(invite, offset);
    offset += 4;
    if (ciphertext_len == 0) {
        return failWith(error_out, "pairing invite declares an empty payload");
    }
    if (invite.size() - offset !=
        static_cast<std::size_t>(ciphertext_len) + kTagBytes + kInviteSignatureBytes) {
        return failWith(error_out, "pairing invite has the wrong length");
    }
    if (!takeBytes(invite, offset, ciphertext_len, ciphertext) ||
        !takeBytes(invite, offset, kTagBytes, tag) ||
        !takeBytes(invite, offset, kInviteSignatureBytes, signature)) {
        return failWith(error_out, "pairing invite body is truncated");
    }

    std::array<std::uint8_t, 32> sender_key{};
    std::copy(sender_pub.begin(), sender_pub.end(), sender_key.begin());
    if (sender_key != expected_sender_ed25519_pub) {
        return failWith(error_out, "pairing invite was not signed by the expected device");
    }

    const std::array<std::uint8_t, 32> digest =
        domainDigest(shape.signature_domain, std::string_view(),
                     invite.subspan(0, invite.size() - kInviteSignatureBytes));
    std::array<std::uint8_t, kSignatureBytes> signature_bytes{};
    std::copy(signature.begin(), signature.end(), signature_bytes.begin());
    if (!DeviceIdentity::verifyEd25519(sender_key, digest, signature_bytes)) {
        return failWith(error_out, "pairing invite signature does not verify");
    }

    std::array<std::uint8_t, 32> ephem_key{};
    std::copy(ephem_pub.begin(), ephem_pub.end(), ephem_key.begin());

    SecretKey32 shared;
    if (!recipient.deriveX25519Shared(ephem_key, shared, error_out)) {
        return false;
    }
    SecretKey32 content_key;
    if (!deriveInviteKey(shared, ephem_key, recipient.x25519PublicKey(), sender_key,
                         shape.hkdf_info_prefix, content_key, error_out)) {
        return false;
    }

    const std::span<const std::uint8_t> aad = invite.subspan(0, prefix_bytes);
    SecretBytes plaintext(ciphertext_len);
    if (!gcmOpenBytes(content_key.view(), nonce.data(), aad, ciphertext, tag.data(),
                      plaintext.data(), error_out)) {
        return false;
    }
    plaintext_out = std::move(plaintext);
    return true;
}

}  // namespace

// --------------------------------------------------- raw Ed25519 seed helpers --

bool deriveEd25519PublicKeyFromSeed(std::span<const std::uint8_t> seed32,
                                    std::array<std::uint8_t, 32>& pub_out,
                                    std::string* error_out) {
    pub_out.fill(0);
    if (seed32.size() != kEd25519PrivateKeyBytes) {
        return failWith(error_out, "Ed25519 seed must be exactly 32 bytes");
    }
    PkeyPtr pkey(EVP_PKEY_new_raw_private_key(EVP_PKEY_ED25519, nullptr, seed32.data(),
                                              seed32.size()),
                 &EVP_PKEY_free);
    if (pkey == nullptr) {
        return failWith(error_out, "EVP_PKEY_new_raw_private_key(ED25519) failed");
    }
    std::size_t public_len = pub_out.size();
    if (EVP_PKEY_get_raw_public_key(pkey.get(), pub_out.data(), &public_len) != 1 ||
        public_len != pub_out.size()) {
        pub_out.fill(0);
        return failWith(error_out, "EVP_PKEY_get_raw_public_key(ED25519) failed");
    }
    return true;
}

bool signEd25519WithSeed(std::span<const std::uint8_t> seed32,
                         std::span<const std::uint8_t> message,
                         std::array<std::uint8_t, 64>& sig_out, std::string* error_out) {
    sig_out.fill(0);
    if (seed32.size() != kEd25519PrivateKeyBytes) {
        return failWith(error_out, "Ed25519 seed must be exactly 32 bytes");
    }
    if (message.size() > static_cast<std::size_t>(INT_MAX)) {
        return failWith(error_out, "message is too large to sign");
    }
    PkeyPtr pkey(EVP_PKEY_new_raw_private_key(EVP_PKEY_ED25519, nullptr, seed32.data(),
                                              seed32.size()),
                 &EVP_PKEY_free);
    if (pkey == nullptr) {
        return failWith(error_out, "EVP_PKEY_new_raw_private_key(ED25519) failed");
    }
    MdCtxPtr ctx(EVP_MD_CTX_new(), &EVP_MD_CTX_free);
    if (ctx == nullptr) {
        return failWith(error_out, "EVP_MD_CTX_new failed");
    }
    if (EVP_DigestSignInit(ctx.get(), nullptr, nullptr, nullptr, pkey.get()) != 1) {
        return failWith(error_out, "EVP_DigestSignInit(ED25519) failed");
    }
    std::size_t sig_len = sig_out.size();
    if (EVP_DigestSign(ctx.get(), sig_out.data(), &sig_len, message.data(), message.size()) != 1 ||
        sig_len != sig_out.size()) {
        sig_out.fill(0);
        return failWith(error_out, "EVP_DigestSign(ED25519) failed");
    }
    return true;
}

// ------------------------------------------------------------ DeviceIdentity --

DeviceIdentity::DeviceIdentity() = default;

DeviceIdentity::~DeviceIdentity() {
    ed25519_priv_.wipe();
    x25519_priv_.wipe();
}

bool DeviceIdentity::generate(DeviceIdentity& out, std::string* error_out) {
    out.ed25519_priv_.wipe();
    out.x25519_priv_.wipe();
    out.ed25519_pub_.fill(0);
    out.x25519_pub_.fill(0);
    if (!rawKeypairFromAlg("ED25519", out.ed25519_priv_, out.ed25519_pub_, error_out)) {
        return false;
    }
    if (!rawKeypairFromAlg("X25519", out.x25519_priv_, out.x25519_pub_, error_out)) {
        out.ed25519_priv_.wipe();
        out.ed25519_pub_.fill(0);
        return false;
    }
    return true;
}

bool DeviceIdentity::fromPrivateSeeds(std::span<const std::uint8_t> ed25519_seed,
                                      std::span<const std::uint8_t> x25519_seed,
                                      DeviceIdentity& out, std::string* error_out) {
    // Any failure leaves `out` fully wiped: no caller can observe a half-adopted
    // identity (a private seed without its public half, or the reverse).
    const auto wipe_out = [&out]() {
        out.ed25519_priv_.wipe();
        out.x25519_priv_.wipe();
        out.ed25519_pub_.fill(0);
        out.x25519_pub_.fill(0);
    };
    wipe_out();

    if (ed25519_seed.size() != kEd25519PrivateKeyBytes ||
        x25519_seed.size() != kEd25519PrivateKeyBytes) {
        return failWith(error_out, "device private seeds must be exactly 32 bytes");
    }
    static const std::array<std::uint8_t, kEd25519PrivateKeyBytes> kZeroSeed{};
    const bool ed_zero =
        CRYPTO_memcmp(ed25519_seed.data(), kZeroSeed.data(), kZeroSeed.size()) == 0;
    const bool x_zero =
        CRYPTO_memcmp(x25519_seed.data(), kZeroSeed.data(), kZeroSeed.size()) == 0;
    if (ed_zero || x_zero) {
        return failWith(error_out, "device private seeds must not be all zero");
    }

    const auto derive_public = [](int key_type, std::span<const std::uint8_t> seed,
                                  std::array<std::uint8_t, 32>& public_out) -> bool {
        PkeyPtr pkey(
            EVP_PKEY_new_raw_private_key(key_type, nullptr, seed.data(), seed.size()),
            &EVP_PKEY_free);
        if (pkey == nullptr) {
            return false;
        }
        std::size_t public_len = public_out.size();
        return EVP_PKEY_get_raw_public_key(pkey.get(), public_out.data(), &public_len) == 1 &&
               public_len == public_out.size();
    };

    std::array<std::uint8_t, 32> ed25519_pub{};
    std::array<std::uint8_t, 32> x25519_pub{};
    if (!derive_public(EVP_PKEY_ED25519, ed25519_seed, ed25519_pub) ||
        !derive_public(EVP_PKEY_X25519, x25519_seed, x25519_pub)) {
        wipe_out();
        return failWith(error_out, "failed to derive a device public key from the seeds");
    }

    const bool ed_assigned = out.ed25519_priv_.assign(ed25519_seed);
    const bool x_assigned = out.x25519_priv_.assign(x25519_seed);
    if (!ed_assigned || !x_assigned) {
        wipe_out();
        return failWith(error_out, "device private seeds must be exactly 32 bytes");
    }
    out.ed25519_pub_ = ed25519_pub;
    out.x25519_pub_ = x25519_pub;
    return true;
}

bool DeviceIdentity::exportPrivateSeeds(SecretKey32& ed25519_seed_out,
                                        SecretKey32& x25519_seed_out) const {
    ed25519_seed_out.wipe();
    x25519_seed_out.wipe();
    static const std::array<std::uint8_t, 32> kZeroPublic{};
    const bool ed_uninitialized =
        CRYPTO_memcmp(ed25519_pub_.data(), kZeroPublic.data(), kZeroPublic.size()) == 0;
    const bool x_uninitialized =
        CRYPTO_memcmp(x25519_pub_.data(), kZeroPublic.data(), kZeroPublic.size()) == 0;
    if (ed_uninitialized || x_uninitialized) {
        ed25519_seed_out.wipe();
        x25519_seed_out.wipe();
        return false;
    }
    const bool ed_copied = ed25519_seed_out.assign(
        std::span<const std::uint8_t>(ed25519_priv_.view().data(), SecretKey32::kSize));
    const bool x_copied = x25519_seed_out.assign(
        std::span<const std::uint8_t>(x25519_priv_.view().data(), SecretKey32::kSize));
    if (!ed_copied || !x_copied) {
        ed25519_seed_out.wipe();
        x25519_seed_out.wipe();
        return false;
    }
    return true;
}

void DeviceIdentity::clear() {
    ed25519_priv_.wipe();
    x25519_priv_.wipe();
    ed25519_pub_.fill(0);
    x25519_pub_.fill(0);
}

std::string DeviceIdentity::deviceIdHex() const {
    return deviceIdForPublicKey(ed25519_pub_);
}

bool DeviceIdentity::deriveX25519Shared(const PublicKey32& peer_x25519_pub,
                                        SecretKey32& shared_out, std::string* error_out) const {
    return deriveSharedSecret(x25519_priv_, peer_x25519_pub, shared_out, error_out);
}

bool DeviceIdentity::signEd25519(std::span<const std::uint8_t> message, Signature64& sig_out,
                                 std::string* error_out) const {
    sig_out.fill(0);
    if (message.size() > static_cast<std::size_t>(INT_MAX)) {
        return failWith(error_out, "message is too large to sign");
    }
    PkeyPtr pkey(EVP_PKEY_new_raw_private_key(EVP_PKEY_ED25519, nullptr,
                                              ed25519_priv_.view().data(),
                                              ed25519_priv_.view().size()),
                 &EVP_PKEY_free);
    if (pkey == nullptr) {
        return failWith(error_out, "EVP_PKEY_new_raw_private_key(ED25519) failed");
    }
    MdCtxPtr ctx(EVP_MD_CTX_new(), &EVP_MD_CTX_free);
    if (ctx == nullptr) {
        return failWith(error_out, "EVP_MD_CTX_new failed");
    }
    if (EVP_DigestSignInit(ctx.get(), nullptr, nullptr, nullptr, pkey.get()) != 1) {
        return failWith(error_out, "EVP_DigestSignInit(ED25519) failed");
    }
    std::size_t sig_len = sig_out.size();
    if (EVP_DigestSign(ctx.get(), sig_out.data(), &sig_len, message.data(), message.size()) != 1 ||
        sig_len != sig_out.size()) {
        sig_out.fill(0);
        return failWith(error_out, "EVP_DigestSign(ED25519) failed");
    }
    return true;
}

bool DeviceIdentity::verifyEd25519(const PublicKey32& pubkey,
                                   std::span<const std::uint8_t> message,
                                   const Signature64& sig) {
    if (message.size() > static_cast<std::size_t>(INT_MAX)) {
        return false;
    }
    PkeyPtr pkey(EVP_PKEY_new_raw_public_key(EVP_PKEY_ED25519, nullptr, pubkey.data(),
                                             pubkey.size()),
                 &EVP_PKEY_free);
    if (pkey == nullptr) {
        return false;
    }
    MdCtxPtr ctx(EVP_MD_CTX_new(), &EVP_MD_CTX_free);
    if (ctx == nullptr) {
        return false;
    }
    if (EVP_DigestVerifyInit(ctx.get(), nullptr, nullptr, nullptr, pkey.get()) != 1) {
        return false;
    }
    return EVP_DigestVerify(ctx.get(), sig.data(), sig.size(), message.data(), message.size()) == 1;
}

DeviceIdentity::PublicPeer DeviceIdentity::publicPeer() const {
    PublicPeer peer;
    peer.ed25519_pub = ed25519_pub_;
    peer.x25519_pub = x25519_pub_;
    peer.device_id_hex = deviceIdHex();
    return peer;
}

// ----------------------------------------------------------- TrustedPeerSet --

namespace {

/// Sorted + de-duplicated frozen digest set, capped at `kMaxFrozenFrameDigests`.
///
/// The sorted order is part of the invariant `isTrustedForFrame` relies on (a
/// binary search), and the cap bounds what a hostile `KDP2` frame can make a
/// recipient allocate.
void normalizeFrozenDigests(std::vector<std::array<std::uint8_t, 32>>& digests) {
    std::sort(digests.begin(), digests.end());
    digests.erase(std::unique(digests.begin(), digests.end()), digests.end());
    if (digests.size() > kMaxFrozenFrameDigests) {
        digests.resize(kMaxFrozenFrameDigests);
    }
}

}  // namespace

bool TrustedPeerSet::add(const DeviceIdentity::PublicPeer& peer, std::string* error_out) {
    if (peer.device_id_hex != deviceIdForPublicKey(peer.ed25519_pub)) {
        return failWith(error_out, "trusted peer device id does not match its Ed25519 public key");
    }
    DeviceIdentity::PublicPeer stored = peer;
    normalizeFrozenDigests(stored.frozen_frame_digests);
    if (stored.revoked_at_epoch == 0) {
        // An active peer has no frozen history: keeping a digest list for a
        // device that is not revoked would only be dead state.
        stored.frozen_frame_digests.clear();
    }
    peers_[peer.ed25519_pub] = std::move(stored);
    return true;
}

bool TrustedPeerSet::remove(const std::array<std::uint8_t, 32>& ed25519_pub) {
    return peers_.erase(ed25519_pub) != 0;
}

bool TrustedPeerSet::revokePeer(const std::array<std::uint8_t, 32>& ed25519_pub,
                                std::uint32_t revoked_at_epoch,
                                std::vector<std::array<std::uint8_t, 32>> frozen_frame_digests) {
    if (revoked_at_epoch == 0) {
        return false;
    }
    const auto found = peers_.find(ed25519_pub);
    if (found == peers_.end()) {
        return false;
    }
    DeviceIdentity::PublicPeer& peer = found->second;
    // Monotonic: the earliest revocation epoch wins, so a device that hears
    // about the same removal twice (once from its own rotation, once from a
    // peer's KDP2) can never have the removal moved later.
    if (peer.revoked_at_epoch == 0 || revoked_at_epoch < peer.revoked_at_epoch) {
        peer.revoked_at_epoch = revoked_at_epoch;
    }
    // The allowlist is only ever *preserved*, never narrowed: a peer that was
    // offline during the rotation may legitimately attest to frames this device
    // never held. Every digest in it still had to be authored before removal,
    // and the epoch gate above still bounds it.
    peer.frozen_frame_digests.insert(peer.frozen_frame_digests.end(),
                                     frozen_frame_digests.begin(), frozen_frame_digests.end());
    normalizeFrozenDigests(peer.frozen_frame_digests);
    return true;
}

bool TrustedPeerSet::contains(const std::array<std::uint8_t, 32>& ed25519_pub) const {
    return peers_.find(ed25519_pub) != peers_.end();
}

bool TrustedPeerSet::isTrustedForEpoch(const std::array<std::uint8_t, 32>& ed25519_pub,
                                       std::uint32_t epoch) const {
    const auto found = peers_.find(ed25519_pub);
    if (found == peers_.end()) {
        return false;
    }
    return found->second.revoked_at_epoch == 0 || epoch < found->second.revoked_at_epoch;
}

bool TrustedPeerSet::isTrustedForFrame(const std::array<std::uint8_t, 32>& ed25519_pub,
                                       std::uint32_t epoch,
                                       const std::array<std::uint8_t, 32>& frame_digest) const {
    const auto found = peers_.find(ed25519_pub);
    if (found == peers_.end()) {
        return false;
    }
    const DeviceIdentity::PublicPeer& peer = found->second;
    if (peer.revoked_at_epoch == 0) {
        return true;
    }
    if (epoch >= peer.revoked_at_epoch) {
        return false;
    }
    // The frozen allowlist: only the exact frames this device authored before
    // removal still verify. A brand-new frame sealed and signed at an earlier
    // epoch after the removal is not in the set and is refused.
    return std::binary_search(peer.frozen_frame_digests.begin(),
                              peer.frozen_frame_digests.end(), frame_digest);
}

bool TrustedPeerSet::isCurrentlyActive(const std::array<std::uint8_t, 32>& ed25519_pub) const {
    const auto found = peers_.find(ed25519_pub);
    return found != peers_.end() && found->second.revoked_at_epoch == 0;
}

std::vector<DeviceIdentity::PublicPeer> TrustedPeerSet::list() const {
    std::vector<DeviceIdentity::PublicPeer> out;
    out.reserve(peers_.size());
    for (const auto& entry : peers_) {
        out.push_back(entry.second);
    }
    return out;
}

// ------------------------------------------------------------- KDP1 invites --

bool sealEpochInvite(const DeviceIdentity& sender,
                     const std::array<std::uint8_t, 32>& recipient_x25519_pub,
                     const EpochKey& epoch_key, const std::string& topic_id_hex,
                     std::vector<std::uint8_t>& invite_out, std::string* error_out) {
    invite_out.clear();
    if (epoch_key.epoch == 0) {
        return failWith(error_out, "epoch 0 is never a real epoch");
    }
    if (!isTopicIdHex(topic_id_hex)) {
        return failWith(error_out, "topic id must be 64 lowercase hex characters");
    }
    SecretBytes plaintext(kInvitePlaintextBytes);
    std::memcpy(plaintext.data(), topic_id_hex.data(), kTopicIdHexBytes);
    std::memcpy(plaintext.data() + kTopicIdHexBytes, epoch_key.secret.view().data(),
                SecretKey32::kSize);
    return sealInviteFrame(sender, recipient_x25519_pub, kEpochInviteShape, epoch_key.epoch,
                           plaintext.view(), invite_out, error_out);
}

bool unsealEpochInvite(const DeviceIdentity& recipient,
                       const std::array<std::uint8_t, 32>& expected_sender_ed25519_pub,
                       std::span<const std::uint8_t> invite, EpochKey& epoch_key_out,
                       std::string& topic_id_hex_out, std::string* error_out) {
    topic_id_hex_out.clear();
    SecretBytes plaintext;
    std::uint32_t epoch = 0;
    if (!openInviteFrame(recipient, expected_sender_ed25519_pub, kEpochInviteShape, invite, epoch,
                         plaintext, error_out)) {
        return false;
    }
    if (plaintext.size() != kInvitePlaintextBytes) {
        return failWith(error_out, "pairing invite declares an unexpected payload length");
    }
    std::string topic(reinterpret_cast<const char*>(plaintext.data()), kTopicIdHexBytes);
    if (!isTopicIdHex(topic)) {
        wipeString(topic);
        return failWith(error_out, "pairing invite carries a malformed topic id");
    }
    if (!epoch_key_out.secret.assign(
            std::span<const std::uint8_t>(plaintext.data() + kTopicIdHexBytes,
                                          SecretKey32::kSize))) {
        wipeString(topic);
        return failWith(error_out, "pairing invite carries a malformed epoch key");
    }
    epoch_key_out.epoch = epoch;
    topic_id_hex_out = std::move(topic);
    return true;
}

// ------------------------------------------------------------- KDP2 invites --

namespace {

constexpr std::size_t kKeyringEpochEntryBytes = 4 + SecretKey32::kSize;
constexpr std::size_t kKeyringPeerEntryBytes = 32 + 32 + kDeviceIdHexBytes + 4;
/// One frozen frame digest as it appears in a `KDP2` roster entry.
constexpr std::size_t kFrozenDigestBytes = 32;

void writeBe16At(std::uint8_t* out, std::uint16_t value) {
    out[0] = static_cast<std::uint8_t>((value >> 8) & 0xff);
    out[1] = static_cast<std::uint8_t>(value & 0xff);
}

void writeBe32At(std::uint8_t* out, std::uint32_t value) {
    out[0] = static_cast<std::uint8_t>((value >> 24) & 0xff);
    out[1] = static_cast<std::uint8_t>((value >> 16) & 0xff);
    out[2] = static_cast<std::uint8_t>((value >> 8) & 0xff);
    out[3] = static_cast<std::uint8_t>(value & 0xff);
}

}  // namespace

bool sealKeyringInvite(const DeviceIdentity& sender,
                       const std::array<std::uint8_t, 32>& recipient_x25519_pub,
                       const EpochKeyring& keyring, const std::string& topic_id_hex,
                       const TrustedPeerSet& roster, std::vector<std::uint8_t>& invite_out,
                       std::string* error_out,
                       const std::array<std::uint8_t, 32>* authority_ed25519_pub) {
    invite_out.clear();
    if (!isTopicIdHex(topic_id_hex)) {
        return failWith(error_out, "topic id must be 64 lowercase hex characters");
    }
    const bool carries_authority =
        authority_ed25519_pub != nullptr &&
        !std::all_of(authority_ed25519_pub->begin(), authority_ed25519_pub->end(),
                     [](std::uint8_t byte) { return byte == 0; });
    const std::vector<std::uint32_t> epochs = keyring.epochs();
    std::vector<DeviceIdentity::PublicPeer> peers = roster.list();
    if (epochs.empty() || epochs.size() > kMaxInviteEpochKeys) {
        return failWith(error_out, "keyring invite needs between 1 and 1024 epoch keys");
    }
    // The inviter always lists itself: a joiner that cannot verify the very
    // device that invited it could never accept a single frame.
    const bool sender_listed =
        std::any_of(peers.begin(), peers.end(), [&](const DeviceIdentity::PublicPeer& peer) {
            return peer.ed25519_pub == sender.ed25519PublicKey();
        });
    if (!sender_listed) {
        peers.push_back(sender.publicPeer());
    }
    if (peers.size() > kMaxInvitePeers) {
        return failWith(error_out, "keyring invite carries too many peers");
    }

    const std::size_t payload_bytes = kTopicIdHexBytes + 2 + epochs.size() * kKeyringEpochEntryBytes +
                                      4 + peers.size() * kKeyringPeerEntryBytes +
                                      (carries_authority ? 32 : 0);
    std::size_t digest_bytes = 0;
    for (const DeviceIdentity::PublicPeer& peer : peers) {
        if (peer.frozen_frame_digests.size() > kMaxFrozenFrameDigests) {
            return failWith(error_out, "keyring invite peer carries too many frozen digests");
        }
        digest_bytes += 4 + peer.frozen_frame_digests.size() * kFrozenDigestBytes;
    }
    SecretBytes plaintext(payload_bytes + digest_bytes);
    std::uint8_t* cursor = plaintext.data();
    std::memcpy(cursor, topic_id_hex.data(), kTopicIdHexBytes);
    cursor += kTopicIdHexBytes;
    writeBe16At(cursor, static_cast<std::uint16_t>(epochs.size()));
    cursor += 2;
    for (const std::uint32_t epoch : epochs) {
        const EpochKey* key = keyring.find(epoch);
        if (key == nullptr) {
            return failWith(error_out, "keyring invite found a missing epoch key");
        }
        writeBe32At(cursor, epoch);
        cursor += 4;
        std::memcpy(cursor, key->secret.view().data(), SecretKey32::kSize);
        cursor += SecretKey32::kSize;
    }
    writeBe32At(cursor, static_cast<std::uint32_t>(peers.size()));
    cursor += 4;
    for (const DeviceIdentity::PublicPeer& peer : peers) {
        if (peer.device_id_hex.size() != kDeviceIdHexBytes) {
            return failWith(error_out, "keyring invite peer has a malformed device id");
        }
        std::memcpy(cursor, peer.ed25519_pub.data(), peer.ed25519_pub.size());
        cursor += peer.ed25519_pub.size();
        std::memcpy(cursor, peer.x25519_pub.data(), peer.x25519_pub.size());
        cursor += peer.x25519_pub.size();
        std::memcpy(cursor, peer.device_id_hex.data(), kDeviceIdHexBytes);
        cursor += kDeviceIdHexBytes;
        writeBe32At(cursor, peer.revoked_at_epoch);
        cursor += 4;
        // The frozen allowlist travels with the roster entry: a peer that was
        // offline during the rotation must learn the removal *and* exactly which
        // historical frames stay verifiable.
        writeBe32At(cursor, static_cast<std::uint32_t>(peer.frozen_frame_digests.size()));
        cursor += 4;
        for (const std::array<std::uint8_t, 32>& digest : peer.frozen_frame_digests) {
            std::memcpy(cursor, digest.data(), digest.size());
            cursor += digest.size();
        }
    }
    if (carries_authority) {
        std::memcpy(cursor, authority_ed25519_pub->data(), authority_ed25519_pub->size());
        cursor += authority_ed25519_pub->size();
    }
    if (!sealInviteFrame(sender, recipient_x25519_pub, kKeyringInviteShape, 0, plaintext.view(),
                         invite_out, error_out,
                         carries_authority ? kWireVersionV2 : kWireVersion)) {
        return false;
    }
    if (invite_out.size() > kMaxKeyringInviteBytes) {
        invite_out.clear();
        return failWith(error_out, "keyring invite exceeds the maximum frame size");
    }
    return true;
}

bool unsealKeyringInvite(const DeviceIdentity& recipient,
                         const std::array<std::uint8_t, 32>& expected_sender_ed25519_pub,
                         std::span<const std::uint8_t> invite, EpochKeyring& keyring_out,
                         std::string& topic_id_hex_out, TrustedPeerSet& roster_out,
                         std::string* error_out,
                         std::array<std::uint8_t, 32>* authority_ed25519_pub_out) {
    // A `KDP2` frame carries the whole household roster, so a device that
    // already has one must never adopt one from a sender it does not currently
    // trust: a revoked (or simply unknown) device could otherwise re-admit
    // itself, widen its own frozen allowlist with a forged digest and inject
    // sybil peers. A brand-new joiner (`roster_out` empty) has nothing to
    // protect and pins the inviter's key out of band (the QR code).
    //
    // `topic_id_hex_out` is deliberately NOT cleared before this gate: a
    // refused call must leave the caller's topic id strictly untouched.
    if (roster_out.size() > 0 &&
        !roster_out.isCurrentlyActive(expected_sender_ed25519_pub)) {
        return failWith(error_out, "refusing keyring invite from a revoked or unknown sender");
    }
    // `topic_id_hex_out` stays untouched until the final commit below: every
    // parse and validation failure must leave the caller's topic id, keyring
    // and roster exactly as they were.
    SecretBytes plaintext;
    std::uint32_t unused_epoch = 0;
    std::uint8_t wire_version = 0;
    if (!openInviteFrame(recipient, expected_sender_ed25519_pub, kKeyringInviteShape, invite,
                         unused_epoch, plaintext, error_out, &wire_version)) {
        return false;
    }
    const std::span<const std::uint8_t> body = plaintext.view();
    if (body.size() < kTopicIdHexBytes + 2 + 4) {
        return failWith(error_out, "keyring invite payload is truncated");
    }

    // ---- parse + validate 100% into locals; nothing below mutates the caller's
    // keyring or roster until every byte has been accepted -------------------
    std::string topic(reinterpret_cast<const char*>(body.data()), kTopicIdHexBytes);
    if (!isTopicIdHex(topic)) {
        wipeString(topic);
        return failWith(error_out, "keyring invite carries a malformed topic id");
    }

    std::size_t offset = kTopicIdHexBytes;
    const std::size_t epoch_count = readBe16(body, offset);
    offset += 2;
    if (epoch_count == 0 || epoch_count > kMaxInviteEpochKeys ||
        body.size() - offset < epoch_count * kKeyringEpochEntryBytes + 4) {
        wipeString(topic);
        return failWith(error_out, "keyring invite declares an unusable epoch count");
    }
    std::vector<EpochKey> parsed_keys;
    parsed_keys.reserve(epoch_count);
    for (std::size_t i = 0; i < epoch_count; ++i) {
        EpochKey key;
        key.epoch = readBe32(body, offset);
        offset += 4;
        if (key.epoch == 0 || !key.secret.assign(body.subspan(offset, SecretKey32::kSize))) {
            wipeString(topic);
            return failWith(error_out, "keyring invite carries a malformed epoch key");
        }
        offset += SecretKey32::kSize;
        for (const EpochKey& earlier : parsed_keys) {
            if (earlier.epoch == key.epoch) {
                wipeString(topic);
                return failWith(error_out, "keyring invite repeats an epoch");
            }
        }
        parsed_keys.push_back(std::move(key));
    }

    if (body.size() - offset < 4) {
        wipeString(topic);
        return failWith(error_out, "keyring invite payload is truncated");
    }
    const std::size_t peer_count = readBe32(body, offset);
    offset += 4;
    if (peer_count > kMaxInvitePeers ||
        body.size() - offset < peer_count * kKeyringPeerEntryBytes) {
        wipeString(topic);
        return failWith(error_out, "keyring invite declares an unusable peer count");
    }

    std::vector<DeviceIdentity::PublicPeer> parsed_peers;
    parsed_peers.reserve(peer_count);
    for (std::size_t i = 0; i < peer_count; ++i) {
        DeviceIdentity::PublicPeer peer;
        std::copy_n(body.data() + offset, peer.ed25519_pub.size(), peer.ed25519_pub.begin());
        offset += peer.ed25519_pub.size();
        std::copy_n(body.data() + offset, peer.x25519_pub.size(), peer.x25519_pub.begin());
        offset += peer.x25519_pub.size();
        peer.device_id_hex.assign(reinterpret_cast<const char*>(body.data() + offset),
                                  kDeviceIdHexBytes);
        offset += kDeviceIdHexBytes;
        peer.revoked_at_epoch = readBe32(body, offset);
        offset += 4;
        if (body.size() - offset < 4) {
            wipeString(topic);
            return failWith(error_out, "keyring invite peer entry is truncated");
        }
        const std::size_t digest_count = readBe32(body, offset);
        offset += 4;
        if (digest_count > kMaxFrozenFrameDigests ||
            body.size() - offset < digest_count * kFrozenDigestBytes) {
            wipeString(topic);
            return failWith(error_out, "keyring invite peer declares an unusable digest count");
        }
        peer.frozen_frame_digests.resize(digest_count);
        for (std::size_t d = 0; d < digest_count; ++d) {
            std::copy_n(body.data() + offset, kFrozenDigestBytes,
                        peer.frozen_frame_digests[d].begin());
            offset += kFrozenDigestBytes;
        }
        if (peer.device_id_hex != deviceIdForPublicKey(peer.ed25519_pub)) {
            wipeString(topic);
            return failWith(error_out,
                            "keyring invite peer device id does not match its Ed25519 public key");
        }
        parsed_peers.push_back(std::move(peer));
    }
    std::array<std::uint8_t, 32> parsed_authority{};
    if (wire_version == kWireVersionV2) {
        if (body.size() - offset != 32) {
            wipeString(topic);
            return failWith(error_out,
                            body.size() - offset < 32
                                ? "keyring invite v2 authority key is truncated"
                                : "keyring invite payload has trailing bytes");
        }
        std::copy_n(body.data() + offset, parsed_authority.size(), parsed_authority.begin());
        offset += parsed_authority.size();
        if (std::all_of(parsed_authority.begin(), parsed_authority.end(),
                        [](std::uint8_t byte) { return byte == 0; })) {
            wipeString(topic);
            return failWith(error_out, "keyring invite v2 carries an all-zero authority key");
        }
        if (authority_ed25519_pub_out != nullptr) {
            const bool already_set =
                !std::all_of(authority_ed25519_pub_out->begin(), authority_ed25519_pub_out->end(),
                             [](std::uint8_t byte) { return byte == 0; });
            if (already_set &&
                CRYPTO_memcmp(authority_ed25519_pub_out->data(), parsed_authority.data(),
                              parsed_authority.size()) != 0) {
                wipeString(topic);
                return failWith(error_out,
                                "keyring invite authority key contradicts the local key");
            }
        }
    }
    if (offset != body.size()) {
        wipeString(topic);
        return failWith(error_out, "keyring invite payload has trailing bytes");
    }

    // An epoch this device already holds must match byte for byte: two devices
    // that disagree about an epoch secret would silently fork the household.
    for (const EpochKey& key : parsed_keys) {
        const EpochKey* held = keyring_out.find(key.epoch);
        if (held != nullptr &&
            CRYPTO_memcmp(held->secret.view().data(), key.secret.view().data(),
                          SecretKey32::kSize) != 0) {
            wipeString(topic);
            return failWith(error_out, "keyring invite contradicts an epoch key already held");
        }
    }

    // ---- commit --------------------------------------------------------------
    for (EpochKey& key : parsed_keys) {
        if (keyring_out.find(key.epoch) != nullptr) {
            continue;
        }
        if (!keyring_out.addEpochKey(std::move(key))) {
            wipeString(topic);
            return failWith(error_out, "keyring invite epoch could not be adopted");
        }
    }
    for (DeviceIdentity::PublicPeer& peer : parsed_peers) {
        if (roster_out.contains(peer.ed25519_pub)) {
            // A peer already in the roster is never re-added (its pinned keys
            // stay), but a revocation must still propagate: a device that was
            // offline during the rotation learns the removal — and the exact
            // historical frames that stay verifiable — from here.
            if (peer.revoked_at_epoch > 0) {
                if (!roster_out.revokePeer(peer.ed25519_pub, peer.revoked_at_epoch,
                                           std::move(peer.frozen_frame_digests))) {
                    wipeString(topic);
                    return failWith(error_out, "keyring invite revocation could not be applied");
                }
            }
            continue;
        }
        if (!roster_out.add(peer, error_out)) {
            wipeString(topic);
            return false;
        }
    }

    topic_id_hex_out = std::move(topic);
    if (authority_ed25519_pub_out != nullptr) {
        if (wire_version == kWireVersionV2) {
            *authority_ed25519_pub_out = parsed_authority;
        } else {
            authority_ed25519_pub_out->fill(0);
        }
    }
    return true;
}

// ------------------------------------------------------------- KDK1 frames --

namespace {

constexpr std::size_t kKeyUpdateFixedPrefixBytes =
    4 + 1 + 4 + kDeviceIdHexBytes + 32 + 8;
constexpr std::size_t kKeyUpdateMaxCidBytes = 256;

bool recoveryWrapMatchesCid(const std::string& cid, std::span<const std::uint8_t> wrap_bytes) {
    std::string local_cid;
    std::string remote_cid;
    if (!splitStorageLocator(cid, local_cid, remote_cid)) {
        return false;
    }
    return std::string(kCidPrefix) + sha256Hex(wrap_bytes) == local_cid;
}

}  // namespace

std::size_t keyUpdateFrameWireBytes(std::size_t recovery_wrap_cid_len,
                                    std::size_t recovery_wrap_bytes_len,
                                    std::size_t kdp2_blob_cid_len,
                                    std::size_t kdp2_invite_len) {
    constexpr std::size_t kFixedWireBytes =
        kKeyUpdateFixedPrefixBytes + 2 + 2 + 2 + 4 + 2 * kSignatureBytes;
    constexpr std::size_t kMax = std::numeric_limits<std::size_t>::max();
    std::size_t total = kFixedWireBytes;
    const std::size_t parts[] = {recovery_wrap_cid_len, recovery_wrap_bytes_len,
                                 kdp2_blob_cid_len, kdp2_invite_len};
    for (const std::size_t part : parts) {
        if (part > kMax - total) {
            return kMax;
        }
        total += part;
    }
    return total;
}

bool keyUpdateFrameFitsInline(std::size_t recovery_wrap_cid_len,
                              std::size_t recovery_wrap_bytes_len,
                              std::size_t kdp2_invite_len) {
    return keyUpdateFrameWireBytes(recovery_wrap_cid_len, recovery_wrap_bytes_len, 0,
                                   kdp2_invite_len) <= kMaxKeyUpdateFrameBytes;
}

bool parseKeyUpdateFrameWire(std::span<const std::uint8_t> wire, KeyUpdateFrame& out,
                             std::string* error_out) {
    out = KeyUpdateFrame{};
    if (wire.size() < kKeyUpdateFixedPrefixBytes + 2 + 2 + 2 + 4 + 2 * kSignatureBytes) {
        return failWith(error_out, "key update frame is too short");
    }
    if (wire.size() > kMaxKeyUpdateFrameBytes) {
        return failWith(error_out, "key update frame exceeds the maximum frame size");
    }
    if (std::memcmp(wire.data(), kKeyUpdateMagic, sizeof(kKeyUpdateMagic)) != 0) {
        return failWith(error_out, "key update frame has the wrong magic");
    }
    if (wire[sizeof(kKeyUpdateMagic)] != kWireVersionV2) {
        return failWith(error_out, "unsupported key update frame version");
    }

    std::size_t offset = sizeof(kKeyUpdateMagic) + 1;
    out.target_epoch = readBe32(wire, offset);
    offset += 4;
    if (out.target_epoch == 0) {
        return failWith(error_out, "key update frame carries epoch 0");
    }

    out.recipient_device_id.assign(reinterpret_cast<const char*>(wire.data() + offset),
                                   kDeviceIdHexBytes);
    offset += kDeviceIdHexBytes;
    if (!isLowerHexFixed(out.recipient_device_id, kDeviceIdHexBytes)) {
        return failWith(error_out, "key update frame carries a malformed recipient device id");
    }

    std::copy_n(wire.data() + offset, out.sender_ed25519_pub.size(),
                out.sender_ed25519_pub.begin());
    offset += out.sender_ed25519_pub.size();

    out.timestamp_ms = readBe64(wire, offset);
    offset += 8;

    if (wire.size() - offset < 2) {
        return failWith(error_out, "key update frame recovery wrap CID length is truncated");
    }
    const std::size_t wrap_cid_len = readBe16(wire, offset);
    offset += 2;
    if (wrap_cid_len == 0 || wrap_cid_len > kKeyUpdateMaxCidBytes) {
        return failWith(error_out, "key update frame recovery wrap CID is malformed");
    }
    if (wire.size() - offset < wrap_cid_len) {
        return failWith(error_out, "key update frame recovery wrap CID is truncated");
    }
    out.recovery_wrap_cid.assign(reinterpret_cast<const char*>(wire.data() + offset),
                                 wrap_cid_len);
    offset += wrap_cid_len;
    if (!isValidStorageLocator(out.recovery_wrap_cid)) {
        return failWith(error_out, "key update frame carries a malformed recovery wrap CID");
    }

    if (wire.size() - offset < 2) {
        return failWith(error_out, "key update frame recovery wrap length is truncated");
    }
    const std::size_t wrap_bytes_len = readBe16(wire, offset);
    offset += 2;
    if (wrap_bytes_len == 0 || wrap_bytes_len > kMaxRecoveryWrapInlineBytes) {
        return failWith(error_out, "key update frame recovery wrap bytes are unusable");
    }
    if (wire.size() - offset < wrap_bytes_len) {
        return failWith(error_out, "key update frame recovery wrap bytes are truncated");
    }
    out.recovery_wrap_bytes.assign(wire.data() + offset, wire.data() + offset + wrap_bytes_len);
    offset += wrap_bytes_len;
    if (!recoveryWrapMatchesCid(out.recovery_wrap_cid, out.recovery_wrap_bytes)) {
        return failWith(error_out, "key update frame recovery wrap does not match its CID");
    }

    if (wire.size() - offset < 2) {
        return failWith(error_out, "key update frame KDP2 blob CID length is truncated");
    }
    const std::size_t kdp2_cid_len = readBe16(wire, offset);
    offset += 2;
    if (kdp2_cid_len > kKeyUpdateMaxCidBytes) {
        return failWith(error_out, "key update frame KDP2 blob CID is too long");
    }
    if (wire.size() - offset < kdp2_cid_len) {
        return failWith(error_out, "key update frame KDP2 blob CID is truncated");
    }
    out.kdp2_blob_cid.assign(reinterpret_cast<const char*>(wire.data() + offset), kdp2_cid_len);
    offset += kdp2_cid_len;
    if (!out.kdp2_blob_cid.empty() && !isValidStorageLocator(out.kdp2_blob_cid)) {
        return failWith(error_out, "key update frame carries a malformed KDP2 blob CID");
    }

    if (wire.size() - offset < 4) {
        return failWith(error_out, "key update frame KDP2 length is truncated");
    }
    const std::uint32_t kdp2_len = readBe32(wire, offset);
    offset += 4;
    if (kdp2_len > kMaxKeyringInviteBytes) {
        return failWith(error_out, "key update frame declares an unusable KDP2 length");
    }
    if (wire.size() - offset < kdp2_len) {
        return failWith(error_out, "key update frame KDP2 invite is truncated");
    }
    const std::size_t after_kdp2 = offset + kdp2_len;
    const std::size_t trailing = wire.size() - after_kdp2;
    if (trailing != 2 * kSignatureBytes) {
        return failWith(error_out,
                        trailing < 2 * kSignatureBytes
                            ? "key update frame signatures are truncated"
                            : "key update frame has trailing bytes");
    }
    if (kdp2_len > 0) {
        if (kdp2_len < sizeof(kKeyringInviteMagic) ||
            std::memcmp(wire.data() + offset, kKeyringInviteMagic,
                        sizeof(kKeyringInviteMagic)) != 0) {
            return failWith(error_out, "key update frame does not carry a KDP2 invite");
        }
        out.kdp2_invite.assign(wire.data() + offset, wire.data() + after_kdp2);
    }
    const bool has_blob_cid = !out.kdp2_blob_cid.empty();
    const bool has_inline_invite = !out.kdp2_invite.empty();
    if (has_blob_cid == has_inline_invite) {
        return failWith(
            error_out,
            "key update frame must carry exactly one of KDP2 blob CID or inline invite");
    }
    std::copy_n(wire.data() + after_kdp2, out.authority_signature.size(),
                out.authority_signature.begin());
    std::copy_n(wire.data() + after_kdp2 + kSignatureBytes, out.signature.size(),
                out.signature.begin());
    return true;
}

bool encodeKeyUpdateFrame(const DeviceIdentity& sender,
                          std::span<const std::uint8_t> authority_seed32,
                          const std::string& topic_id_hex,
                          const std::string& recipient_device_id, std::uint32_t target_epoch,
                          std::uint64_t timestamp_ms, const std::string& recovery_wrap_cid,
                          std::span<const std::uint8_t> recovery_wrap_bytes,
                          const std::string& kdp2_blob_cid,
                          std::span<const std::uint8_t> kdp2_invite,
                          std::vector<std::uint8_t>& wire_out, std::string* error_out) {
    wire_out.clear();
    if (!isTopicIdHex(topic_id_hex)) {
        return failWith(error_out, "topic id must be 64 lowercase hex characters");
    }
    if (authority_seed32.size() != kEd25519PrivateKeyBytes) {
        return failWith(error_out, "household authority seed must be exactly 32 bytes");
    }
    if (!isLowerHexFixed(recipient_device_id, kDeviceIdHexBytes)) {
        return failWith(error_out, "recipient device id must be 16 lowercase hex characters");
    }
    if (target_epoch == 0) {
        return failWith(error_out, "key update frame target epoch must be at least 1");
    }
    if (recovery_wrap_cid.empty() || recovery_wrap_cid.size() > kKeyUpdateMaxCidBytes) {
        return failWith(error_out, "key update frame recovery wrap CID is malformed");
    }
    if (!isValidStorageLocator(recovery_wrap_cid)) {
        return failWith(error_out, "key update frame carries a malformed recovery wrap CID");
    }
    if (recovery_wrap_bytes.empty() ||
        recovery_wrap_bytes.size() > kMaxRecoveryWrapInlineBytes) {
        return failWith(error_out, "key update frame recovery wrap bytes are unusable");
    }
    if (!recoveryWrapMatchesCid(recovery_wrap_cid, recovery_wrap_bytes)) {
        return failWith(error_out, "key update frame recovery wrap does not match its CID");
    }
    if (kdp2_blob_cid.size() > kKeyUpdateMaxCidBytes) {
        return failWith(error_out, "key update frame KDP2 blob CID is too long");
    }
    if (!kdp2_blob_cid.empty() && !isValidStorageLocator(kdp2_blob_cid)) {
        return failWith(error_out, "key update frame carries a malformed KDP2 blob CID");
    }
    if (kdp2_invite.size() > kMaxKeyringInviteBytes) {
        return failWith(error_out, "key update frame needs a bounded KDP2 invite");
    }
    const bool has_blob_cid = !kdp2_blob_cid.empty();
    const bool has_inline_invite = !kdp2_invite.empty();
    if (has_blob_cid == has_inline_invite) {
        return failWith(
            error_out,
            "key update frame must carry exactly one of KDP2 blob CID or inline invite");
    }
    if (has_inline_invite &&
        (kdp2_invite.size() < sizeof(kKeyringInviteMagic) ||
         std::memcmp(kdp2_invite.data(), kKeyringInviteMagic,
                     sizeof(kKeyringInviteMagic)) != 0)) {
        return failWith(error_out, "key update frame invite does not start with KDP2");
    }
    const std::size_t total_bytes =
        keyUpdateFrameWireBytes(recovery_wrap_cid.size(), recovery_wrap_bytes.size(),
                                kdp2_blob_cid.size(), kdp2_invite.size());
    if (total_bytes > kMaxKeyUpdateFrameBytes) {
        return failWith(error_out, "key update frame exceeds the maximum frame size");
    }

    std::vector<std::uint8_t> frame;
    frame.reserve(total_bytes);
    appendBytes(frame, std::span<const std::uint8_t>(
                           reinterpret_cast<const std::uint8_t*>(kKeyUpdateMagic),
                           sizeof(kKeyUpdateMagic)));
    frame.push_back(kWireVersionV2);
    appendBe32(frame, target_epoch);
    appendAscii(frame, recipient_device_id);
    appendBytes(frame, sender.ed25519PublicKey());
    appendBe64(frame, timestamp_ms);
    appendBe16(frame, static_cast<std::uint16_t>(recovery_wrap_cid.size()));
    appendAscii(frame, recovery_wrap_cid);
    appendBe16(frame, static_cast<std::uint16_t>(recovery_wrap_bytes.size()));
    appendBytes(frame, recovery_wrap_bytes);
    appendBe16(frame, static_cast<std::uint16_t>(kdp2_blob_cid.size()));
    appendAscii(frame, kdp2_blob_cid);
    appendBe32(frame, static_cast<std::uint32_t>(kdp2_invite.size()));
    if (!kdp2_invite.empty()) {
        appendBytes(frame, kdp2_invite);
    }

    const std::array<std::uint8_t, 32> authority_digest = domainDigest(
        std::string_view(kKeyUpdateAuthorityDomain, sizeof(kKeyUpdateAuthorityDomain) - 1),
        topic_id_hex, std::span<const std::uint8_t>(frame.data(), frame.size()));
    std::array<std::uint8_t, kSignatureBytes> authority_signature{};
    if (!signEd25519WithSeed(authority_seed32, authority_digest, authority_signature,
                             error_out)) {
        return false;
    }
    appendBytes(frame, authority_signature);

    const std::array<std::uint8_t, 32> digest = domainDigest(
        std::string_view(kKeyUpdateSignatureDomain, sizeof(kKeyUpdateSignatureDomain) - 1),
        topic_id_hex, std::span<const std::uint8_t>(frame.data(), frame.size()));
    std::array<std::uint8_t, kSignatureBytes> signature{};
    if (!sender.signEd25519(digest, signature, error_out)) {
        return false;
    }
    appendBytes(frame, signature);
    wire_out = std::move(frame);
    return true;
}

bool decodeAndVerifyKeyUpdateFrame(const std::string& expected_topic_id_hex,
                                   const std::array<std::uint8_t, 32>& expected_authority_pub,
                                   const TrustedPeerSet& trusted_peers,
                                   std::span<const std::uint8_t> wire, KeyUpdateFrame& out,
                                   std::string* error_out) {
    out = KeyUpdateFrame{};
    if (!isTopicIdHex(expected_topic_id_hex)) {
        return failWith(error_out, "expected topic id must be 64 lowercase hex characters");
    }
    if (std::all_of(expected_authority_pub.begin(), expected_authority_pub.end(),
                    [](std::uint8_t byte) { return byte == 0; })) {
        return failWith(error_out, "household authority public key is not configured");
    }
    if (!parseKeyUpdateFrameWire(wire, out, error_out)) {
        return false;
    }
    if (!recoveryWrapMatchesCid(out.recovery_wrap_cid, out.recovery_wrap_bytes)) {
        return failWith(error_out, "key update frame recovery wrap does not match its CID");
    }
    if (!trusted_peers.isCurrentlyActive(out.sender_ed25519_pub)) {
        return failWith(error_out, "key update sender is not a currently active trusted peer");
    }
    const std::span<const std::uint8_t> signed_prefix(wire.data(),
                                                      wire.size() - kSignatureBytes);
    const std::array<std::uint8_t, 32> digest = domainDigest(
        std::string_view(kKeyUpdateSignatureDomain, sizeof(kKeyUpdateSignatureDomain) - 1),
        expected_topic_id_hex, signed_prefix);
    if (!DeviceIdentity::verifyEd25519(out.sender_ed25519_pub, digest, out.signature)) {
        return failWith(error_out, "key update frame signature does not verify");
    }
    const std::span<const std::uint8_t> authority_prefix(
        wire.data(), wire.size() - 2 * kSignatureBytes);
    const std::array<std::uint8_t, 32> authority_digest = domainDigest(
        std::string_view(kKeyUpdateAuthorityDomain, sizeof(kKeyUpdateAuthorityDomain) - 1),
        expected_topic_id_hex, authority_prefix);
    if (!DeviceIdentity::verifyEd25519(expected_authority_pub, authority_digest,
                                       out.authority_signature)) {
        return failWith(error_out, "key update frame authority signature does not verify");
    }
    return true;
}

// ------------------------------------------------------------- KDB1 frames --

namespace {

constexpr std::size_t kBackupPointerFixedPrefixBytes =
    4 + 1 + 4 + 32 + 8 + kBackupPointerNonceBytes + 2;

/// A CID is 1..256 graphic printable ASCII bytes. The AEAD is what actually
/// keeps them secret; this only stops a malformed plaintext from surviving a
/// successful open.
bool isPrintableCid(const std::string& cid) {
    if (cid.empty() || cid.size() > kMaxBackupPointerCidBytes) {
        return false;
    }
    return std::all_of(cid.begin(), cid.end(), [](char c) {
        const unsigned char byte = static_cast<unsigned char>(c);
        return byte >= 0x21 && byte <= 0x7e;
    });
}

std::vector<std::uint8_t> buildBackupPointerAad(
    std::string_view topic_id_hex, std::uint32_t epoch,
    const std::array<std::uint8_t, 32>& sender_ed25519_pub, std::uint64_t timestamp_ms) {
    std::vector<std::uint8_t> aad;
    aad.reserve(4 + topic_id_hex.size() + 4 + sender_ed25519_pub.size() + 8);
    appendBytes(aad, std::span<const std::uint8_t>(
                         reinterpret_cast<const std::uint8_t*>(kBackupPointerMagic),
                         sizeof(kBackupPointerMagic)));
    appendAscii(aad, topic_id_hex);
    appendBe32(aad, epoch);
    appendBytes(aad, sender_ed25519_pub);
    appendBe64(aad, timestamp_ms);
    return aad;
}

}  // namespace

bool parseBackupPointerFrameWire(std::span<const std::uint8_t> wire, BackupPointerFrame& out,
                                 std::string* error_out) {
    out = BackupPointerFrame{};
    if (wire.size() < kBackupPointerFixedPrefixBytes + kSignatureBytes) {
        return failWith(error_out, "backup pointer frame is too short");
    }
    if (wire.size() > kMaxBackupPointerFrameBytes) {
        return failWith(error_out, "backup pointer frame exceeds the maximum frame size");
    }
    if (std::memcmp(wire.data(), kBackupPointerMagic, sizeof(kBackupPointerMagic)) != 0) {
        return failWith(error_out, "backup pointer frame has the wrong magic");
    }
    if (wire[sizeof(kBackupPointerMagic)] != kWireVersion) {
        return failWith(error_out, "unsupported backup pointer frame version");
    }

    std::size_t offset = sizeof(kBackupPointerMagic) + 1;
    out.epoch = readBe32(wire, offset);
    offset += 4;
    if (out.epoch == 0) {
        return failWith(error_out, "backup pointer frame carries epoch 0");
    }
    std::copy_n(wire.data() + offset, out.sender_ed25519_pub.size(),
                out.sender_ed25519_pub.begin());
    offset += out.sender_ed25519_pub.size();
    out.timestamp_ms = readBe64(wire, offset);
    offset += 8;
    std::copy_n(wire.data() + offset, out.nonce.size(), out.nonce.begin());
    offset += out.nonce.size();

    const std::size_t sealed_len = readBe16(wire, offset);
    offset += 2;
    if (sealed_len < kTagBytes || sealed_len > kMaxBackupPointerSealedBytes) {
        return failWith(error_out, "backup pointer frame declares an unusable sealed payload");
    }
    const std::size_t trailing = wire.size() - offset;
    if (trailing != sealed_len + kSignatureBytes) {
        return failWith(error_out, trailing < sealed_len + kSignatureBytes
                                        ? "backup pointer frame is truncated"
                                        : "backup pointer frame has trailing bytes");
    }
    out.sealed_payload.assign(wire.data() + offset, wire.data() + offset + sealed_len);
    offset += sealed_len;
    std::copy_n(wire.data() + offset, out.signature.size(), out.signature.begin());
    return true;
}

bool encodeBackupPointerFrame(const DeviceIdentity& sender, const EpochKey& epoch_key,
                              const std::string& topic_id_hex, std::uint64_t timestamp_ms,
                              const std::string& manifest_cid,
                              const std::string& recovery_wrap_cid,
                              std::vector<std::uint8_t>& wire_out, std::string* error_out) {
    wire_out.clear();
    if (!isTopicIdHex(topic_id_hex)) {
        return failWith(error_out, "topic id must be 64 lowercase hex characters");
    }
    if (epoch_key.epoch == 0) {
        return failWith(error_out, "backup pointer frame epoch must be at least 1");
    }
    if (!isPrintableCid(manifest_cid)) {
        return failWith(error_out, "backup pointer manifest CID is malformed");
    }
    if (!isPrintableCid(recovery_wrap_cid)) {
        return failWith(error_out, "backup pointer recovery wrap CID is malformed");
    }

    std::vector<std::uint8_t> plaintext;
    plaintext.reserve(2 + manifest_cid.size() + 2 + recovery_wrap_cid.size());
    appendBe16(plaintext, static_cast<std::uint16_t>(manifest_cid.size()));
    appendAscii(plaintext, manifest_cid);
    appendBe16(plaintext, static_cast<std::uint16_t>(recovery_wrap_cid.size()));
    appendAscii(plaintext, recovery_wrap_cid);

    SecretKey32 pointer_key;
    if (!deriveBackupPointerKey(epoch_key, pointer_key, error_out)) {
        return false;
    }
    std::array<std::uint8_t, kBackupPointerNonceBytes> nonce{};
    std::string error;
    if (!randomBytes(nonce.data(), nonce.size(), &error)) {
        pointer_key.wipe();
        return failWith(error_out, "backup pointer nonce generation failed");
    }
    const std::vector<std::uint8_t> aad =
        buildBackupPointerAad(topic_id_hex, epoch_key.epoch, sender.ed25519PublicKey(),
                              timestamp_ms);
    std::vector<std::uint8_t> sealed;
    const bool sealed_ok = sealAead(pointer_key, nonce, aad, plaintext, sealed, &error);
    pointer_key.wipe();
    if (!sealed_ok) {
        return failWith(error_out, error.c_str());
    }
    if (sealed.size() > kMaxBackupPointerSealedBytes) {
        return failWith(error_out, "backup pointer sealed payload is too long");
    }

    std::vector<std::uint8_t> frame;
    frame.reserve(kBackupPointerFixedPrefixBytes + sealed.size() + kSignatureBytes);
    appendBytes(frame, std::span<const std::uint8_t>(
                           reinterpret_cast<const std::uint8_t*>(kBackupPointerMagic),
                           sizeof(kBackupPointerMagic)));
    frame.push_back(kWireVersion);
    appendBe32(frame, epoch_key.epoch);
    appendBytes(frame, sender.ed25519PublicKey());
    appendBe64(frame, timestamp_ms);
    appendBytes(frame, nonce);
    appendBe16(frame, static_cast<std::uint16_t>(sealed.size()));
    appendBytes(frame, sealed);
    if (frame.size() + kSignatureBytes > kMaxBackupPointerFrameBytes) {
        return failWith(error_out, "backup pointer frame exceeds the maximum frame size");
    }

    const std::array<std::uint8_t, 32> digest = domainDigest(
        std::string_view(kBackupPointerSignatureDomain,
                         sizeof(kBackupPointerSignatureDomain) - 1),
        topic_id_hex, std::span<const std::uint8_t>(frame.data(), frame.size()));
    std::array<std::uint8_t, kSignatureBytes> signature{};
    if (!sender.signEd25519(digest, signature, error_out)) {
        return false;
    }
    appendBytes(frame, signature);
    wire_out = std::move(frame);
    return true;
}

bool decodeAndVerifyBackupPointerFrame(const std::string& expected_topic_id_hex,
                                       const TrustedPeerSet& trusted_peers,
                                       std::span<const std::uint8_t> wire,
                                       BackupPointerFrame& out, std::string* error_out) {
    out = BackupPointerFrame{};
    if (!isTopicIdHex(expected_topic_id_hex)) {
        return failWith(error_out, "expected topic id must be 64 lowercase hex characters");
    }
    if (!parseBackupPointerFrameWire(wire, out, error_out)) {
        return false;
    }
    // Only a currently active (never revoked) device may announce a backup. A
    // revoked device still holds its old epoch keys, so it could seal and sign
    // a valid-looking pointer under a pre-revocation epoch and steer everyone's
    // restore form to a backup it built; KDS1 has a frozen-digest allowlist
    // for that case, and a pointer has no reason to come from a revoked peer.
    if (!trusted_peers.isCurrentlyActive(out.sender_ed25519_pub)) {
        return failWith(error_out, "backup pointer sender is not an active trusted device");
    }
    const std::span<const std::uint8_t> signed_prefix(wire.data(),
                                                      wire.size() - kSignatureBytes);
    const std::array<std::uint8_t, 32> digest = domainDigest(
        std::string_view(kBackupPointerSignatureDomain,
                         sizeof(kBackupPointerSignatureDomain) - 1),
        expected_topic_id_hex, signed_prefix);
    if (!DeviceIdentity::verifyEd25519(out.sender_ed25519_pub, digest, out.signature)) {
        return failWith(error_out, "backup pointer frame signature does not verify");
    }
    return true;
}

bool openBackupPointerFramePayload(const EpochKey& epoch_key, const std::string& topic_id_hex,
                                   BackupPointerFrame& frame, std::string* error_out) {
    frame.manifest_cid.clear();
    frame.recovery_wrap_cid.clear();
    if (!isTopicIdHex(topic_id_hex)) {
        return failWith(error_out, "topic id must be 64 lowercase hex characters");
    }
    if (epoch_key.epoch == 0 || epoch_key.epoch != frame.epoch) {
        return failWith(error_out, "backup pointer frame belongs to a different epoch");
    }
    SecretKey32 pointer_key;
    if (!deriveBackupPointerKey(epoch_key, pointer_key, error_out)) {
        return false;
    }
    const std::vector<std::uint8_t> aad = buildBackupPointerAad(
        topic_id_hex, frame.epoch, frame.sender_ed25519_pub, frame.timestamp_ms);
    SecretBytes plaintext;
    std::string error;
    const bool opened = openAead(pointer_key, frame.nonce, aad, frame.sealed_payload, plaintext,
                                 &error);
    pointer_key.wipe();
    if (!opened) {
        return failWith(error_out, error.c_str());
    }

    const std::size_t total = plaintext.size();
    if (total < 2) {
        return failWith(error_out, "backup pointer payload is truncated");
    }
    const std::size_t manifest_len = readBe16(plaintext.view(), 0);
    if (manifest_len < 1 || manifest_len > kMaxBackupPointerCidBytes || total < 2 + manifest_len) {
        return failWith(error_out, "backup pointer payload has a malformed manifest CID");
    }
    std::string manifest(reinterpret_cast<const char*>(plaintext.data() + 2), manifest_len);
    if (!isPrintableCid(manifest)) {
        return failWith(error_out, "backup pointer payload has a malformed manifest CID");
    }
    std::size_t offset = 2 + manifest_len;
    if (total - offset < 2) {
        return failWith(error_out, "backup pointer payload is truncated");
    }
    const std::size_t recovery_len = readBe16(plaintext.view(), offset);
    offset += 2;
    if (recovery_len < 1 || recovery_len > kMaxBackupPointerCidBytes ||
        total - offset < recovery_len) {
        return failWith(error_out, "backup pointer payload has a malformed recovery wrap CID");
    }
    std::string recovery(reinterpret_cast<const char*>(plaintext.data() + offset), recovery_len);
    if (!isPrintableCid(recovery)) {
        return failWith(error_out, "backup pointer payload has a malformed recovery wrap CID");
    }
    offset += recovery_len;
    if (offset != total) {
        return failWith(error_out, "backup pointer payload has trailing bytes");
    }
    frame.manifest_cid = std::move(manifest);
    frame.recovery_wrap_cid = std::move(recovery);
    return true;
}

// -------------------------------------------------------------- KDS1 frames --

bool buildSignedEventWire(const SignedSealedEvent& ev, std::vector<std::uint8_t>& wire_out,
                          std::string* error_out) {
    wire_out.clear();
    if (ev.event_id.empty() || ev.event_id.size() > kMaxEventIdBytes) {
        return failWith(error_out, "event id must be 1..128 bytes");
    }
    if (ev.hlc.empty() || ev.hlc.size() > kMaxHlcBytes) {
        return failWith(error_out, "hlc must be 1..128 bytes");
    }
    if (ev.sealed_envelope.empty() || ev.sealed_envelope.size() > kMaxSealedEnvelopeBytes) {
        return failWith(error_out, "sealed envelope must be 1..153600 bytes");
    }

    std::vector<std::uint8_t> wire;
    wire.reserve(4 + 1 + 4 + 32 + 2 + ev.event_id.size() + 2 + ev.hlc.size() + 4 +
                 ev.sealed_envelope.size() + kSignatureBytes);
    appendBytes(wire, std::span<const std::uint8_t>(
                          reinterpret_cast<const std::uint8_t*>(kFrameMagic), sizeof(kFrameMagic)));
    wire.push_back(kWireVersion);
    appendBe32(wire, ev.epoch);
    appendBytes(wire, ev.signer_ed25519_pub);
    appendBe16(wire, static_cast<std::uint16_t>(ev.event_id.size()));
    appendAscii(wire, ev.event_id);
    appendBe16(wire, static_cast<std::uint16_t>(ev.hlc.size()));
    appendAscii(wire, ev.hlc);
    appendBe32(wire, static_cast<std::uint32_t>(ev.sealed_envelope.size()));
    appendBytes(wire, ev.sealed_envelope);
    appendBytes(wire, ev.signature);

    wire_out = std::move(wire);
    return true;
}

bool parseSignedEventWire(std::span<const std::uint8_t> wire, SignedSealedEvent& out,
                          std::string* error_out) {
    out = SignedSealedEvent{};
    constexpr std::size_t kFixedPrefix = 4 + 1 + 4 + 32;
    if (wire.size() < kFixedPrefix + 2 + 2 + 4 + kSignatureBytes) {
        return failWith(error_out, "signed event frame is too short");
    }
    if (std::memcmp(wire.data(), kFrameMagic, sizeof(kFrameMagic)) != 0) {
        return failWith(error_out, "signed event frame has the wrong magic");
    }
    if (wire[sizeof(kFrameMagic)] != kWireVersion) {
        return failWith(error_out, "unsupported signed event frame version");
    }

    std::size_t offset = sizeof(kFrameMagic) + 1;
    out.epoch = readBe32(wire, offset);
    offset += 4;

    std::span<const std::uint8_t> signer;
    if (!takeBytes(wire, offset, 32, signer)) {
        return failWith(error_out, "signed event frame is truncated");
    }
    std::copy(signer.begin(), signer.end(), out.signer_ed25519_pub.begin());

    if (offset + 2 > wire.size()) {
        return failWith(error_out, "signed event frame is truncated");
    }
    const std::uint16_t event_id_len = readBe16(wire, offset);
    offset += 2;
    if (event_id_len == 0 || event_id_len > kMaxEventIdBytes) {
        return failWith(error_out, "signed event frame declares an out-of-range event id length");
    }
    std::span<const std::uint8_t> event_id;
    if (!takeBytes(wire, offset, event_id_len, event_id)) {
        return failWith(error_out, "signed event frame event id is truncated");
    }
    out.event_id.assign(event_id.begin(), event_id.end());

    if (offset + 2 > wire.size()) {
        return failWith(error_out, "signed event frame is truncated");
    }
    const std::uint16_t hlc_len = readBe16(wire, offset);
    offset += 2;
    if (hlc_len == 0 || hlc_len > kMaxHlcBytes) {
        return failWith(error_out, "signed event frame declares an out-of-range hlc length");
    }
    std::span<const std::uint8_t> hlc;
    if (!takeBytes(wire, offset, hlc_len, hlc)) {
        return failWith(error_out, "signed event frame hlc is truncated");
    }
    out.hlc.assign(hlc.begin(), hlc.end());

    if (offset + 4 > wire.size()) {
        return failWith(error_out, "signed event frame is truncated");
    }
    const std::uint32_t envelope_len = readBe32(wire, offset);
    offset += 4;
    if (envelope_len == 0 || envelope_len > kMaxSealedEnvelopeBytes) {
        return failWith(error_out,
                        "signed event frame declares an out-of-range sealed envelope length");
    }
    std::span<const std::uint8_t> envelope;
    if (!takeBytes(wire, offset, envelope_len, envelope)) {
        return failWith(error_out, "signed event frame sealed envelope is truncated");
    }
    out.sealed_envelope.assign(envelope.begin(), envelope.end());

    std::span<const std::uint8_t> signature;
    if (!takeBytes(wire, offset, kSignatureBytes, signature)) {
        return failWith(error_out, "signed event frame signature is truncated");
    }
    std::copy(signature.begin(), signature.end(), out.signature.begin());

    if (offset != wire.size()) {
        return failWith(error_out, "signed event frame has trailing bytes");
    }
    return true;
}

bool encodeSignedEvent(const DeviceIdentity& signer, const std::string& topic_id_hex,
                       const std::string& event_id, const std::string& hlc,
                       std::span<const std::uint8_t> sealed_envelope,
                       std::vector<std::uint8_t>& wire_out, std::string* error_out) {
    wire_out.clear();
    if (!isTopicIdHex(topic_id_hex)) {
        return failWith(error_out, "topic id must be 64 lowercase hex characters");
    }
    EnvelopeHeader header;
    if (!inspectEnvelopeHeader(sealed_envelope, header, error_out)) {
        return false;
    }

    SignedSealedEvent ev;
    ev.event_id = event_id;
    ev.hlc = hlc;
    ev.epoch = header.epoch;
    ev.signer_ed25519_pub = signer.ed25519PublicKey();
    ev.sealed_envelope.assign(sealed_envelope.begin(), sealed_envelope.end());

    // Build with a zeroed signature to obtain the exact signed prefix, then
    // sign that prefix and re-serialise with the real signature.
    std::vector<std::uint8_t> unsigned_wire;
    if (!buildSignedEventWire(ev, unsigned_wire, error_out)) {
        return false;
    }
    const std::span<const std::uint8_t> signed_prefix(
        unsigned_wire.data(), unsigned_wire.size() - kSignatureBytes);
    const std::array<std::uint8_t, 32> digest = domainDigest(
        std::string_view(kFrameSignatureDomain, sizeof(kFrameSignatureDomain) - 1), topic_id_hex,
        signed_prefix);
    if (!signer.signEd25519(digest, ev.signature, error_out)) {
        return false;
    }
    return buildSignedEventWire(ev, wire_out, error_out);
}

std::array<std::uint8_t, 32> computeSignedFrameDigest(const SignedSealedEvent& ev) {
    Sha256Hasher hasher;
    hasher.update(std::span<const std::uint8_t>(
        reinterpret_cast<const std::uint8_t*>(kFrameDigestDomain),
        sizeof(kFrameDigestDomain) - 1));
    std::vector<std::uint8_t> buffer;
    buffer.reserve(4 + 32 + 2 + ev.event_id.size() + 2 + ev.hlc.size() + 4 +
                   ev.sealed_envelope.size());
    appendBe32(buffer, ev.epoch);
    appendBytes(buffer, ev.signer_ed25519_pub);
    appendBe16(buffer, static_cast<std::uint16_t>(ev.event_id.size()));
    appendAscii(buffer, ev.event_id);
    appendBe16(buffer, static_cast<std::uint16_t>(ev.hlc.size()));
    appendAscii(buffer, ev.hlc);
    appendBe32(buffer, static_cast<std::uint32_t>(ev.sealed_envelope.size()));
    appendBytes(buffer, ev.sealed_envelope);
    hasher.update(buffer);
    std::array<std::uint8_t, 32> digest{};
    hasher.final(digest);
    return digest;
}

bool decodeAndVerifySignedEvent(const std::string& expected_topic_id_hex,
                                const TrustedPeerSet& trusted_peers,
                                std::span<const std::uint8_t> wire, SignedSealedEvent& out,
                                std::string* error_out) {
    out = SignedSealedEvent{};
    if (!isTopicIdHex(expected_topic_id_hex)) {
        return failWith(error_out, "expected topic id must be 64 lowercase hex characters");
    }
    if (!parseSignedEventWire(wire, out, error_out)) {
        return false;
    }
    // Trust is decided on the *exact* frame, not on the epoch alone: a revoked
    // device keeps only the frames frozen at removal time.
    if (!trusted_peers.isTrustedForFrame(out.signer_ed25519_pub, out.epoch,
                                         computeSignedFrameDigest(out))) {
        return failWith(error_out,
                        "signed event frame signer is not trusted for this exact frame");
    }

    const std::span<const std::uint8_t> signed_prefix(wire.data(),
                                                      wire.size() - kSignatureBytes);
    const std::array<std::uint8_t, 32> digest = domainDigest(
        std::string_view(kFrameSignatureDomain, sizeof(kFrameSignatureDomain) - 1),
        expected_topic_id_hex, signed_prefix);
    if (!DeviceIdentity::verifyEd25519(out.signer_ed25519_pub, digest, out.signature)) {
        return failWith(error_out, "signed event frame signature does not verify");
    }

    EnvelopeHeader header;
    if (!inspectEnvelopeHeader(out.sealed_envelope, header, error_out)) {
        return false;
    }
    if (header.kind != EnvelopeKind::SyncEvent) {
        return failWith(error_out, "signed event frame does not carry a SyncEvent envelope");
    }
    if (header.epoch != out.epoch) {
        return failWith(error_out, "signed event frame epoch does not match its sealed envelope");
    }
    return true;
}

}  // namespace kindesk
