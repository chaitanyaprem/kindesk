#include "crypto.hpp"

#include <algorithm>
#include <climits>
#include <cstring>
#include <unordered_map>
#include <utility>

#include <openssl/core_names.h>
#include <openssl/evp.h>
#include <openssl/kdf.h>
#include <openssl/params.h>
#include <openssl/rand.h>

#include "secret_wipe.hpp"

namespace kindesk {
namespace {

constexpr char kHkdfSalt[] = "kindesk-logos-v1";
constexpr std::size_t kNonceBytes = 12;
constexpr std::size_t kTagBytes = 16;
constexpr std::size_t kDekBytes = 32;
constexpr std::size_t kKeyIdBytes = 8;

constexpr char kEnvelopeMagic[4] = {'K', 'D', 'L', '1'};
constexpr std::uint8_t kEnvelopeVersion = 0x01;

bool fail(std::string* error_out, const char* message) {
    if (error_out != nullptr) {
        *error_out = message;
    }
    return false;
}

void appendBe32(std::string& out, std::uint32_t value) {
    out.push_back(static_cast<char>((value >> 24) & 0xff));
    out.push_back(static_cast<char>((value >> 16) & 0xff));
    out.push_back(static_cast<char>((value >> 8) & 0xff));
    out.push_back(static_cast<char>(value & 0xff));
}

void writeBe32(std::uint8_t* out, std::uint32_t value) {
    out[0] = static_cast<std::uint8_t>((value >> 24) & 0xff);
    out[1] = static_cast<std::uint8_t>((value >> 16) & 0xff);
    out[2] = static_cast<std::uint8_t>((value >> 8) & 0xff);
    out[3] = static_cast<std::uint8_t>(value & 0xff);
}

std::uint32_t readBe32(const std::uint8_t* data) {
    return (static_cast<std::uint32_t>(data[0]) << 24) |
           (static_cast<std::uint32_t>(data[1]) << 16) |
           (static_cast<std::uint32_t>(data[2]) << 8) | static_cast<std::uint32_t>(data[3]);
}

/// MSB-first bit reader, matching BIP-39's bit packing.
std::uint16_t getBits(const std::uint8_t* buffer, std::size_t bit_offset, std::size_t count) {
    std::uint16_t value = 0;
    for (std::size_t i = 0; i < count; ++i) {
        const std::size_t position = bit_offset + i;
        const std::uint8_t bit =
            static_cast<std::uint8_t>((buffer[position / 8] >> (7 - (position % 8))) & 1u);
        value = static_cast<std::uint16_t>((value << 1) | bit);
    }
    return value;
}

void setBits(std::uint8_t* buffer, std::size_t bit_offset, std::size_t count,
             std::uint16_t value) {
    for (std::size_t i = 0; i < count; ++i) {
        const std::size_t position = bit_offset + i;
        const std::uint8_t mask = static_cast<std::uint8_t>(1u << (7 - (position % 8)));
        const bool bit = ((value >> (count - 1 - i)) & 1u) != 0;
        if (bit) {
            buffer[position / 8] = static_cast<std::uint8_t>(buffer[position / 8] | mask);
        } else {
            buffer[position / 8] = static_cast<std::uint8_t>(buffer[position / 8] & ~mask);
        }
    }
}

// 32 distinct two-letter first syllables × 64 distinct second syllables = 2048
// words. Every first syllable is exactly two characters, so the prefix alone
// identifies the first index: the 2048 concatenations cannot collide.
constexpr std::array<std::string_view, 32> kFirstSyllables = {
    "ba", "be", "bi", "bo", "bu", "da", "de", "di", "do", "du",
    "fa", "fe", "fi", "fo", "fu", "ga", "ge", "gi", "go", "gu",
    "ka", "ke", "ki", "ko", "ku", "la", "le", "li", "lo", "lu",
    "ma", "me",
};

constexpr std::array<std::string_view, 64> kSecondSyllables = {
    "na", "ne", "ni", "no", "nu", "pa", "pe", "pi", "po", "pu",
    "ra", "re", "ri", "ro", "ru", "sa", "se", "si", "so", "su",
    "ta", "te", "ti", "to", "tu", "va", "ve", "vi", "vo", "vu",
    "wa", "we", "bal", "bel", "bil", "bol", "bul", "dal", "del", "dil",
    "dol", "dul", "fal", "fel", "fil", "fol", "ful", "gal", "gel", "gil",
    "gol", "gul", "kal", "kel", "kil", "kol", "kul", "lal", "lel", "lil",
    "lol", "lul", "mal", "mel",
};

const std::unordered_map<std::string, std::uint16_t>& wordIndex() {
    static const std::unordered_map<std::string, std::uint16_t> index = [] {
        std::unordered_map<std::string, std::uint16_t> map;
        const std::vector<std::string>& words = recoveryWordlist();
        map.reserve(words.size());
        for (std::size_t i = 0; i < words.size(); ++i) {
            map.emplace(words[i], static_cast<std::uint16_t>(i));
        }
        return map;
    }();
    return index;
}

/// HKDF-SHA256 with the fixed domain salt. `out_len` must fit in `int`.
bool hkdfSha256(std::span<const std::uint8_t> ikm, std::string_view info, std::uint8_t* out,
                std::size_t out_len, std::string* error_out) {
    return hkdfSha256WithSalt(ikm, std::string_view(kHkdfSalt, sizeof(kHkdfSalt) - 1), info, out,
                              out_len, error_out);
}

bool gcmSeal(std::span<const std::uint8_t, 32> key, const std::uint8_t* nonce,
             std::span<const std::uint8_t> aad, std::span<const std::uint8_t> plaintext,
             std::uint8_t* ciphertext_out, std::uint8_t* tag_out, std::string* error_out) {
    if (plaintext.size() > static_cast<std::size_t>(INT_MAX) ||
        aad.size() > static_cast<std::size_t>(INT_MAX)) {
        return fail(error_out, "AES-256-GCM input is too large");
    }
    EVP_CIPHER_CTX* ctx = EVP_CIPHER_CTX_new();
    if (ctx == nullptr) {
        return fail(error_out, "EVP_CIPHER_CTX_new failed");
    }
    bool ok = false;
    int produced = 0;
    do {
        if (EVP_EncryptInit_ex(ctx, EVP_aes_256_gcm(), nullptr, nullptr, nullptr) != 1) {
            break;
        }
        if (EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_IVLEN,
                                static_cast<int>(kNonceBytes), nullptr) != 1) {
            break;
        }
        if (EVP_EncryptInit_ex(ctx, nullptr, nullptr, key.data(), nonce) != 1) {
            break;
        }
        int aad_len = 0;
        if (!aad.empty() &&
            EVP_EncryptUpdate(ctx, nullptr, &aad_len, aad.data(),
                              static_cast<int>(aad.size())) != 1) {
            break;
        }
        if (!plaintext.empty() &&
            EVP_EncryptUpdate(ctx, ciphertext_out, &produced, plaintext.data(),
                              static_cast<int>(plaintext.size())) != 1) {
            break;
        }
        int final_len = 0;
        if (EVP_EncryptFinal_ex(ctx, ciphertext_out + produced, &final_len) != 1) {
            break;
        }
        if (EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_GET_TAG, static_cast<int>(kTagBytes),
                                tag_out) != 1) {
            break;
        }
        ok = true;
    } while (false);
    EVP_CIPHER_CTX_free(ctx);
    if (!ok) {
        return fail(error_out, "AES-256-GCM encryption failed");
    }
    return true;
}

bool gcmOpen(std::span<const std::uint8_t, 32> key, const std::uint8_t* nonce,
             std::span<const std::uint8_t> aad, std::span<const std::uint8_t> ciphertext,
             const std::uint8_t* tag, std::uint8_t* plaintext_out, std::string* error_out) {
    if (ciphertext.size() > static_cast<std::size_t>(INT_MAX) ||
        aad.size() > static_cast<std::size_t>(INT_MAX)) {
        return fail(error_out, "AES-256-GCM input is too large");
    }
    EVP_CIPHER_CTX* ctx = EVP_CIPHER_CTX_new();
    if (ctx == nullptr) {
        return fail(error_out, "EVP_CIPHER_CTX_new failed");
    }
    bool ok = false;
    do {
        if (EVP_DecryptInit_ex(ctx, EVP_aes_256_gcm(), nullptr, nullptr, nullptr) != 1) {
            break;
        }
        if (EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_IVLEN,
                                static_cast<int>(kNonceBytes), nullptr) != 1) {
            break;
        }
        if (EVP_DecryptInit_ex(ctx, nullptr, nullptr, key.data(), nonce) != 1) {
            break;
        }
        int aad_len = 0;
        if (!aad.empty() &&
            EVP_DecryptUpdate(ctx, nullptr, &aad_len, aad.data(),
                              static_cast<int>(aad.size())) != 1) {
            break;
        }
        int produced = 0;
        if (!ciphertext.empty() &&
            EVP_DecryptUpdate(ctx, plaintext_out, &produced, ciphertext.data(),
                              static_cast<int>(ciphertext.size())) != 1) {
            break;
        }
        if (EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_TAG, static_cast<int>(kTagBytes),
                                const_cast<std::uint8_t*>(tag)) != 1) {
            break;
        }
        int final_len = 0;
        if (EVP_DecryptFinal_ex(ctx, plaintext_out + produced, &final_len) != 1) {
            break;
        }
        ok = true;
    } while (false);
    EVP_CIPHER_CTX_free(ctx);
    if (!ok) {
        return fail(error_out, "AES-256-GCM authentication failed");
    }
    return true;
}

std::vector<std::uint8_t> buildAad(std::span<const std::uint8_t> header,
                                   std::string_view aad_context) {
    std::vector<std::uint8_t> aad;
    aad.reserve(header.size() + aad_context.size());
    aad.insert(aad.end(), header.begin(), header.end());
    aad.insert(aad.end(), aad_context.begin(), aad_context.end());
    return aad;
}

bool isKnownKind(std::uint8_t raw) {
    return raw == static_cast<std::uint8_t>(EnvelopeKind::BackupChunk) ||
           raw == static_cast<std::uint8_t>(EnvelopeKind::BackupManifest) ||
           raw == static_cast<std::uint8_t>(EnvelopeKind::SyncEvent) ||
           raw == static_cast<std::uint8_t>(EnvelopeKind::EpochKeyRecovery) ||
           raw == static_cast<std::uint8_t>(EnvelopeKind::LocalKeyringState) ||
           raw == static_cast<std::uint8_t>(EnvelopeKind::FilePiece);
}

}  // namespace

// ------------------------------------------------------------ HKDF --------

bool hkdfSha256WithSalt(std::span<const std::uint8_t> ikm, std::string_view salt,
                        std::string_view info, std::uint8_t* out, std::size_t out_len,
                        std::string* error_out) {
    if (out == nullptr || out_len == 0 || out_len > static_cast<std::size_t>(INT_MAX)) {
        return fail(error_out, "invalid HKDF output length");
    }
    EVP_KDF* kdf = EVP_KDF_fetch(nullptr, "HKDF", nullptr);
    if (kdf == nullptr) {
        return fail(error_out, "EVP_KDF_fetch(HKDF) failed");
    }
    EVP_KDF_CTX* ctx = EVP_KDF_CTX_new(kdf);
    EVP_KDF_free(kdf);
    if (ctx == nullptr) {
        return fail(error_out, "EVP_KDF_CTX_new failed");
    }

    char digest_name[] = "SHA256";
    char info_buffer[128];
    if (info.size() >= sizeof(info_buffer)) {
        EVP_KDF_CTX_free(ctx);
        return fail(error_out, "HKDF info string is too long");
    }
    std::memcpy(info_buffer, info.data(), info.size());

    OSSL_PARAM params[5];
    params[0] = OSSL_PARAM_construct_utf8_string(OSSL_KDF_PARAM_DIGEST, digest_name, 0);
    params[1] = OSSL_PARAM_construct_octet_string(
        OSSL_KDF_PARAM_KEY, const_cast<std::uint8_t*>(ikm.data()), ikm.size());
    params[2] = OSSL_PARAM_construct_octet_string(
        OSSL_KDF_PARAM_SALT, const_cast<char*>(salt.data()), salt.size());
    params[3] = OSSL_PARAM_construct_octet_string(OSSL_KDF_PARAM_INFO, info_buffer, info.size());
    params[4] = OSSL_PARAM_construct_end();

    const int rc = EVP_KDF_derive(ctx, out, out_len, params);
    EVP_KDF_CTX_free(ctx);
    OPENSSL_cleanse(info_buffer, sizeof(info_buffer));
    if (rc != 1) {
        OPENSSL_cleanse(out, out_len);
        return fail(error_out, "EVP_KDF_derive(HKDF) failed");
    }
    return true;
}

// ---------------------------------------------------------------- secrets --

void wipeBytes(std::uint8_t* data, std::size_t len) {
    if (data != nullptr && len > 0) {
        OPENSSL_cleanse(data, len);
    }
}

SecretBytes::SecretBytes(std::size_t size) : bytes_(size, 0) {}

SecretBytes::~SecretBytes() { wipe(); }

SecretBytes::SecretBytes(SecretBytes&& other) noexcept : bytes_(std::move(other.bytes_)) {
    other.bytes_.clear();
}

SecretBytes& SecretBytes::operator=(SecretBytes&& other) noexcept {
    if (this != &other) {
        wipe();
        bytes_ = std::move(other.bytes_);
        other.bytes_.clear();
    }
    return *this;
}

SecretBytes SecretBytes::clone() const {
    SecretBytes copy;
    copy.bytes_ = bytes_;
    return copy;
}

void SecretBytes::assign(std::span<const std::uint8_t> data) {
    wipe();
    bytes_.assign(data.begin(), data.end());
}

void SecretBytes::resize(std::size_t size) {
    wipe();
    bytes_.assign(size, 0);
}

void SecretBytes::clear() { wipe(); }

void SecretBytes::wipe() {
    if (!bytes_.empty()) {
        OPENSSL_cleanse(bytes_.data(), bytes_.size());
    }
    bytes_.clear();
}

SecretKey32::SecretKey32() { key_.fill(0); }

SecretKey32::~SecretKey32() { OPENSSL_cleanse(key_.data(), key_.size()); }

SecretKey32::SecretKey32(SecretKey32&& other) noexcept : key_(other.key_) { other.wipe(); }

SecretKey32& SecretKey32::operator=(SecretKey32&& other) noexcept {
    if (this != &other) {
        wipe();
        key_ = other.key_;
        other.wipe();
    }
    return *this;
}

SecretKey32 SecretKey32::clone() const {
    SecretKey32 copy;
    copy.key_ = key_;
    return copy;
}

bool SecretKey32::assign(std::span<const std::uint8_t> bytes) {
    if (bytes.size() != kSize) {
        return false;
    }
    std::memcpy(key_.data(), bytes.data(), kSize);
    return true;
}

void SecretKey32::wipe() { OPENSSL_cleanse(key_.data(), key_.size()); }

// ------------------------------------------------------- CSPRNG and hashes --

bool randomBytes(std::uint8_t* out, std::size_t len, std::string* error_out) {
    if (len == 0) {
        return true;
    }
    if (out == nullptr) {
        return fail(error_out, "randomBytes output buffer is null");
    }
    if (len > static_cast<std::size_t>(INT_MAX)) {
        return fail(error_out, "randomBytes length is too large");
    }
    if (RAND_bytes(out, static_cast<int>(len)) != 1) {
        return fail(error_out, "RAND_bytes failed");
    }
    return true;
}

std::string toHex(std::span<const std::uint8_t> data) {
    static const char kDigits[] = "0123456789abcdef";
    std::string hex;
    hex.reserve(data.size() * 2);
    for (const std::uint8_t byte : data) {
        hex.push_back(kDigits[byte >> 4]);
        hex.push_back(kDigits[byte & 0x0f]);
    }
    return hex;
}

bool fromHex(std::string_view hex, std::vector<std::uint8_t>& out) {
    out.clear();
    if ((hex.size() % 2) != 0) {
        return false;
    }
    // Strict nibble decode: upper- and lowercase hex digits only. Anything
    // else (whitespace, `0x`, separators, non-ASCII) fails closed and leaves
    // `out` empty.
    const auto nibble = [](char c, unsigned int& value) -> bool {
        if (c >= '0' && c <= '9') {
            value = static_cast<unsigned int>(c - '0');
            return true;
        }
        if (c >= 'a' && c <= 'f') {
            value = static_cast<unsigned int>(c - 'a') + 10u;
            return true;
        }
        if (c >= 'A' && c <= 'F') {
            value = static_cast<unsigned int>(c - 'A') + 10u;
            return true;
        }
        return false;
    };
    out.reserve(hex.size() / 2);
    for (std::size_t i = 0; i < hex.size(); i += 2) {
        unsigned int high = 0;
        unsigned int low = 0;
        if (!nibble(hex[i], high) || !nibble(hex[i + 1], low)) {
            out.clear();
            return false;
        }
        out.push_back(static_cast<std::uint8_t>((high << 4) | low));
    }
    return true;
}

Sha256Hasher::Sha256Hasher() {
    ctx_ = EVP_MD_CTX_new();
    if (ctx_ != nullptr && EVP_DigestInit_ex(ctx_, EVP_sha256(), nullptr) != 1) {
        EVP_MD_CTX_free(ctx_);
        ctx_ = nullptr;
    }
}

Sha256Hasher::~Sha256Hasher() {
    if (ctx_ != nullptr) {
        EVP_MD_CTX_free(ctx_);
        ctx_ = nullptr;
    }
}

Sha256Hasher::Sha256Hasher(Sha256Hasher&& other) noexcept : ctx_(other.ctx_) {
    other.ctx_ = nullptr;
}

Sha256Hasher& Sha256Hasher::operator=(Sha256Hasher&& other) noexcept {
    if (this != &other) {
        if (ctx_ != nullptr) {
            EVP_MD_CTX_free(ctx_);
        }
        ctx_ = other.ctx_;
        other.ctx_ = nullptr;
    }
    return *this;
}

bool Sha256Hasher::update(std::span<const std::uint8_t> data) {
    if (ctx_ == nullptr) {
        return false;
    }
    if (data.empty()) {
        return true;
    }
    if (data.size() > static_cast<std::size_t>(INT_MAX)) {
        return false;
    }
    return EVP_DigestUpdate(ctx_, data.data(), data.size()) == 1;
}

bool Sha256Hasher::final(std::array<std::uint8_t, 32>& out) {
    out.fill(0);
    if (ctx_ == nullptr) {
        return false;
    }
    unsigned int produced = 0;
    const bool ok = EVP_DigestFinal_ex(ctx_, out.data(), &produced) == 1 && produced == 32;
    EVP_MD_CTX_free(ctx_);
    ctx_ = nullptr;
    if (!ok) {
        OPENSSL_cleanse(out.data(), out.size());
    }
    return ok;
}

bool Sha256Hasher::finalHex(std::string& hex_out) {
    std::array<std::uint8_t, 32> digest{};
    if (!final(digest)) {
        hex_out.clear();
        return false;
    }
    hex_out = toHex(digest);
    return true;
}

std::array<std::uint8_t, 32> sha256(std::span<const std::uint8_t> data) {
    std::array<std::uint8_t, 32> digest{};
    Sha256Hasher hasher;
    if (!hasher.update(data) || !hasher.final(digest)) {
        digest.fill(0);
    }
    return digest;
}

std::string sha256Hex(std::span<const std::uint8_t> data) { return toHex(sha256(data)); }

// ------------------------------------------- household root key + recovery --

const std::vector<std::string>& recoveryWordlist() {
    static const std::vector<std::string> words = [] {
        std::vector<std::string> table;
        table.reserve(kFirstSyllables.size() * kSecondSyllables.size());
        for (const std::string_view first : kFirstSyllables) {
            for (const std::string_view second : kSecondSyllables) {
                table.emplace_back(std::string(first) + std::string(second));
            }
        }
        return table;
    }();
    return words;
}

bool recoveryWordIndex(std::string_view word, std::uint16_t* index_out) {
    if (index_out == nullptr) {
        return false;
    }
    const std::unordered_map<std::string, std::uint16_t>& index = wordIndex();
    const auto found = index.find(std::string(word));
    if (found == index.end()) {
        return false;
    }
    *index_out = found->second;
    return true;
}

bool HouseholdRootKey::generate(HouseholdRootKey& out, std::string* error_out) {
    std::array<std::uint8_t, 32> material{};
    if (!randomBytes(material.data(), material.size(), error_out)) {
        OPENSSL_cleanse(material.data(), material.size());
        return false;
    }
    const bool assigned = out.key_.assign(material);
    OPENSSL_cleanse(material.data(), material.size());
    if (!assigned) {
        return fail(error_out, "root key material has the wrong length");
    }
    return true;
}

bool HouseholdRootKey::fromBytes(std::span<const std::uint8_t> bytes, HouseholdRootKey& out,
                                 std::string* error_out) {
    if (bytes.size() != SecretKey32::kSize) {
        return fail(error_out, "household root key must be exactly 32 bytes");
    }
    if (!out.key_.assign(bytes)) {
        return fail(error_out, "household root key must be exactly 32 bytes");
    }
    return true;
}

std::string HouseholdRootKey::toRecoveryPhrase() const {
    const std::vector<std::string>& words = recoveryWordlist();
    std::array<std::uint8_t, 33> bits{};
    const std::span<const std::uint8_t, 32> key = key_.view();
    std::memcpy(bits.data(), key.data(), key.size());
    const std::array<std::uint8_t, 32> digest = sha256(key);
    bits[32] = digest[0];

    std::string phrase;
    phrase.reserve(kRecoveryWordCount * 8);
    for (std::size_t i = 0; i < kRecoveryWordCount; ++i) {
        if (i > 0) {
            phrase.push_back(' ');
        }
        phrase += words[getBits(bits.data(), i * 11, 11)];
    }
    OPENSSL_cleanse(bits.data(), bits.size());
    return phrase;
}

bool HouseholdRootKey::fromRecoveryPhrase(const std::string& phrase, HouseholdRootKey& out,
                                          std::string* error_out) {
    std::vector<std::string> words;
    words.reserve(kRecoveryWordCount);
    std::string current;
    current.reserve(16);
    // Every intermediate buffer below is key material: the word vector and the
    // token being assembled are wiped on EVERY exit path, success or failure.
    struct WipeGuard {
        std::vector<std::string>& words;
        std::string& current;
        ~WipeGuard() {
            for (std::string& word : words) {
                wipeString(word);
            }
            words.clear();
            wipeString(current);
        }
    } wipe_guard{words, current};

    for (const char raw : phrase) {
        char c = raw;
        if (c >= 'A' && c <= 'Z') {
            c = static_cast<char>(c - 'A' + 'a');
        }
        if (c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '\f' || c == '\v') {
            if (!current.empty()) {
                if (words.size() >= kRecoveryWordCount) {
                    return fail(error_out, "recovery phrase must be exactly 24 words");
                }
                words.push_back(current);
                wipeString(current);
            }
            continue;
        }
        current.push_back(c);
    }
    if (!current.empty()) {
        if (words.size() >= kRecoveryWordCount) {
            return fail(error_out, "recovery phrase must be exactly 24 words");
        }
        words.push_back(current);
        wipeString(current);
    }
    if (words.size() != kRecoveryWordCount) {
        return fail(error_out, "recovery phrase must be exactly 24 words");
    }

    std::array<std::uint8_t, 33> bits{};
    bool ok = true;
    for (std::size_t i = 0; i < kRecoveryWordCount && ok; ++i) {
        std::uint16_t index = 0;
        if (!recoveryWordIndex(words[i], &index)) {
            ok = false;
            break;
        }
        setBits(bits.data(), i * 11, 11, index);
    }
    if (!ok) {
        OPENSSL_cleanse(bits.data(), bits.size());
        return fail(error_out, "recovery phrase contains a word outside the wordlist");
    }

    SecretKey32 candidate;
    if (!candidate.assign(std::span<const std::uint8_t>(bits.data(), SecretKey32::kSize))) {
        OPENSSL_cleanse(bits.data(), bits.size());
        return fail(error_out, "recovery phrase does not carry a 32-byte key");
    }
    const std::array<std::uint8_t, 32> digest = sha256(candidate.view());
    const bool checksum_ok = CRYPTO_memcmp(digest.data(), bits.data() + 32, 1) == 0;
    OPENSSL_cleanse(bits.data(), bits.size());
    if (!checksum_ok) {
        return fail(error_out, "recovery phrase checksum mismatch");
    }
    out.key_ = std::move(candidate);
    return true;
}

// ------------------------------------------------------- subkey hierarchy --

namespace {

bool deriveSubKeyFromIkm(std::span<const std::uint8_t> ikm, const std::string& info,
                         std::string_view key_id_prefix, std::uint32_t epoch, SubKey& out,
                         std::string* error_out) {
    if (epoch == 0) {
        return fail(error_out, "epoch must be at least 1");
    }

    std::array<std::uint8_t, 32> material{};
    if (!hkdfSha256(ikm, info, material.data(), material.size(), error_out)) {
        OPENSSL_cleanse(material.data(), material.size());
        return false;
    }
    SecretKey32 key;
    if (!key.assign(material)) {
        OPENSSL_cleanse(material.data(), material.size());
        return fail(error_out, "derived subkey has the wrong length");
    }

    std::string key_id_input(key_id_prefix);
    appendBe32(key_id_input, epoch);
    key_id_input.append(reinterpret_cast<const char*>(material.data()), material.size());
    OPENSSL_cleanse(material.data(), material.size());
    const std::array<std::uint8_t, 32> key_id_digest = sha256(std::span<const std::uint8_t>(
        reinterpret_cast<const std::uint8_t*>(key_id_input.data()), key_id_input.size()));
    OPENSSL_cleanse(key_id_input.data(), key_id_input.size());

    out.key = std::move(key);
    std::memcpy(out.key_id.data(), key_id_digest.data(), kKeyIdBytes);
    out.epoch = epoch;
    return true;
}

bool deriveOpaqueHex(const HouseholdRootKey& root, std::string_view info, std::string& hex_out,
                     std::string* error_out) {
    std::array<std::uint8_t, 32> material{};
    if (!hkdfSha256(root.key().view(), info, material.data(), material.size(), error_out)) {
        OPENSSL_cleanse(material.data(), material.size());
        return false;
    }
    hex_out = toHex(material);
    OPENSSL_cleanse(material.data(), material.size());
    return true;
}

/// The KEK that wraps a random `EpochKey` for offline paper recovery. The epoch
/// is bound by the envelope header and the AAD, not by the info string.
bool deriveRecoveryWrapKey(const HouseholdRootKey& root, std::uint32_t epoch, SubKey& out,
                           std::string* error_out) {
    return deriveSubKeyFromIkm(root.key().view(), "kindesk:v1:epoch-recovery-wrap",
                               "kindesk:v1:key-id:epoch-recovery:", epoch, out, error_out);
}

std::string recoveryWrapAad(std::uint32_t epoch) {
    std::string aad = "kindesk:v1:epoch-recovery:";
    appendBe32(aad, epoch);
    return aad;
}

}  // namespace

// ------------------------------------------------- per-epoch key isolation --

bool generateEpochKey(std::uint32_t epoch, EpochKey& out, std::string* error_out) {
    if (epoch == 0) {
        return fail(error_out, "epoch must be at least 1");
    }
    std::array<std::uint8_t, 32> material{};
    if (!randomBytes(material.data(), material.size(), error_out)) {
        OPENSSL_cleanse(material.data(), material.size());
        return false;
    }
    SecretKey32 secret;
    const bool assigned = secret.assign(material);
    OPENSSL_cleanse(material.data(), material.size());
    if (!assigned) {
        return fail(error_out, "generated epoch key has the wrong length");
    }
    out.epoch = epoch;
    out.secret = std::move(secret);
    return true;
}

bool deriveDeterministicEpochKey(const HouseholdRootKey& root, std::uint32_t epoch,
                                 EpochKey& out, std::string* error_out) {
    if (epoch == 0) {
        return fail(error_out, "epoch must be at least 1");
    }
    std::string info = "kindesk:v1:epoch-key:";
    appendBe32(info, epoch);
    std::array<std::uint8_t, 32> material{};
    if (!hkdfSha256(root.key().view(), info, material.data(), material.size(), error_out)) {
        OPENSSL_cleanse(material.data(), material.size());
        return false;
    }
    SecretKey32 secret;
    const bool assigned = secret.assign(material);
    OPENSSL_cleanse(material.data(), material.size());
    if (!assigned) {
        return fail(error_out, "derived epoch key has the wrong length");
    }
    out.epoch = epoch;
    out.secret = std::move(secret);
    return true;
}

bool deriveBackupSubKey(const EpochKey& epoch_key, SubKey& out, std::string* error_out) {
    if (epoch_key.epoch == 0) {
        return fail(error_out, "epoch must be at least 1");
    }
    std::string info = "kindesk:v1:backup:epoch:";
    appendBe32(info, epoch_key.epoch);
    return deriveSubKeyFromIkm(epoch_key.secret.view(), info, "kindesk:v1:key-id:backup:",
                               epoch_key.epoch, out, error_out);
}

bool deriveSyncSubKey(const EpochKey& epoch_key, SubKey& out, std::string* error_out) {
    if (epoch_key.epoch == 0) {
        return fail(error_out, "epoch must be at least 1");
    }
    std::string info = "kindesk:v1:sync:epoch:";
    appendBe32(info, epoch_key.epoch);
    return deriveSubKeyFromIkm(epoch_key.secret.view(), info, "kindesk:v1:key-id:sync:",
                               epoch_key.epoch, out, error_out);
}

bool deriveFileSubKey(const EpochKey& epoch_key, SubKey& out, std::string* error_out) {
    if (epoch_key.epoch == 0) {
        return fail(error_out, "epoch must be at least 1");
    }
    std::string info = "kindesk:v1:files:epoch:";
    appendBe32(info, epoch_key.epoch);
    return deriveSubKeyFromIkm(epoch_key.secret.view(), info, "kindesk:v1:key-id:files:",
                               epoch_key.epoch, out, error_out);
}

bool deriveBackupPointerKey(const EpochKey& epoch_key, SecretKey32& key_out,
                           std::string* error_out) {
    if (epoch_key.epoch == 0) {
        return fail(error_out, "epoch must be at least 1");
    }
    std::array<std::uint8_t, 32> material{};
    if (!hkdfSha256(epoch_key.secret.view(), "kindesk/backup-pointer/v1", material.data(),
                    material.size(), error_out)) {
        OPENSSL_cleanse(material.data(), material.size());
        return false;
    }
    const bool assigned = key_out.assign(material);
    OPENSSL_cleanse(material.data(), material.size());
    if (!assigned) {
        return fail(error_out, "derived backup pointer key has the wrong length");
    }
    return true;
}

bool sealAead(const SecretKey32& key, std::span<const std::uint8_t> nonce,
              std::span<const std::uint8_t> aad, std::span<const std::uint8_t> plaintext,
              std::vector<std::uint8_t>& sealed_out, std::string* error_out) {
    sealed_out.clear();
    if (nonce.size() != kNonceBytes) {
        return fail(error_out, "AEAD nonce must be exactly 12 bytes");
    }
    if (plaintext.size() > 0xffffffffu) {
        return fail(error_out, "AEAD plaintext is too large");
    }
    std::vector<std::uint8_t> sealed(plaintext.size() + kTagBytes, 0);
    std::string error;
    if (!gcmSeal(key.view(), nonce.data(), aad, plaintext, sealed.data(),
                 sealed.data() + plaintext.size(), &error)) {
        return fail(error_out, error.c_str());
    }
    sealed_out = std::move(sealed);
    return true;
}

bool openAead(const SecretKey32& key, std::span<const std::uint8_t> nonce,
              std::span<const std::uint8_t> aad, std::span<const std::uint8_t> sealed,
              SecretBytes& plaintext_out, std::string* error_out) {
    plaintext_out.clear();
    if (nonce.size() != kNonceBytes) {
        return fail(error_out, "AEAD nonce must be exactly 12 bytes");
    }
    if (sealed.size() < kTagBytes) {
        return fail(error_out, "AEAD ciphertext is shorter than its tag");
    }
    const std::size_t cipher_len = sealed.size() - kTagBytes;
    SecretBytes plaintext(cipher_len);
    std::string error;
    if (!gcmOpen(key.view(), nonce.data(), aad, sealed.first(cipher_len),
                 sealed.data() + cipher_len, plaintext.data(), &error)) {
        return fail(error_out, error.c_str());
    }
    plaintext_out = std::move(plaintext);
    return true;
}

bool deriveBackupKey(const HouseholdRootKey& root, std::uint32_t epoch, SubKey& out,
                     std::string* error_out) {
    EpochKey epoch_key;
    if (!deriveDeterministicEpochKey(root, epoch, epoch_key, error_out)) {
        return false;
    }
    return deriveBackupSubKey(epoch_key, out, error_out);
}

bool deriveSyncEpochKey(const HouseholdRootKey& root, std::uint32_t epoch, SubKey& out,
                        std::string* error_out) {
    EpochKey epoch_key;
    if (!deriveDeterministicEpochKey(root, epoch, epoch_key, error_out)) {
        return false;
    }
    return deriveSyncSubKey(epoch_key, out, error_out);
}

bool sealEpochKeyForRecovery(const HouseholdRootKey& root, const EpochKey& epoch_key,
                             std::vector<std::uint8_t>& sealed_out, std::string* error_out) {
    sealed_out.clear();
    if (epoch_key.epoch == 0) {
        return fail(error_out, "epoch must be at least 1");
    }
    SubKey kek;
    if (!deriveRecoveryWrapKey(root, epoch_key.epoch, kek, error_out)) {
        return false;
    }
    const std::span<const std::uint8_t> secret(epoch_key.secret.view().data(),
                                               SecretKey32::kSize);
    return sealEnvelope(kek, EnvelopeKind::EpochKeyRecovery, secret, SecretKey32::kSize,
                        recoveryWrapAad(epoch_key.epoch), sealed_out, error_out);
}

bool unsealEpochKeyForRecovery(const HouseholdRootKey& root,
                               std::span<const std::uint8_t> sealed, EpochKey& out,
                               std::string* error_out) {
    EnvelopeHeader header;
    if (!inspectEnvelopeHeader(sealed, header, error_out)) {
        return false;
    }
    if (header.kind != EnvelopeKind::EpochKeyRecovery) {
        return fail(error_out, "sealed object is not an epoch-key recovery envelope");
    }
    if (header.epoch == 0) {
        return fail(error_out, "epoch must be at least 1");
    }
    SubKey kek;
    if (!deriveRecoveryWrapKey(root, header.epoch, kek, error_out)) {
        return false;
    }
    SecretBytes plaintext;
    if (!unsealEnvelope(kek, EnvelopeKind::EpochKeyRecovery, sealed,
                        recoveryWrapAad(header.epoch), plaintext, error_out)) {
        return false;
    }
    if (plaintext.size() != SecretKey32::kSize) {
        return fail(error_out, "recovered epoch key has the wrong length");
    }
    SecretKey32 secret;
    if (!secret.assign(plaintext.view())) {
        return fail(error_out, "recovered epoch key has the wrong length");
    }
    out.epoch = header.epoch;
    out.secret = std::move(secret);
    return true;
}

EpochKeyring::~EpochKeyring() { clear(); }

bool EpochKeyring::addEpochKey(EpochKey key) {
    if (key.epoch == 0) {
        return false;
    }
    if (keys_.find(key.epoch) != keys_.end()) {
        return false;
    }
    const std::uint32_t epoch = key.epoch;
    keys_.emplace(epoch, std::move(key));
    return true;
}

const EpochKey* EpochKeyring::find(std::uint32_t epoch) const {
    const auto found = keys_.find(epoch);
    return found == keys_.end() ? nullptr : &found->second;
}

std::uint32_t EpochKeyring::latestEpoch() const {
    return keys_.empty() ? 0 : keys_.rbegin()->first;
}

std::vector<std::uint32_t> EpochKeyring::epochs() const {
    std::vector<std::uint32_t> out;
    out.reserve(keys_.size());
    for (const auto& entry : keys_) {
        out.push_back(entry.first);
    }
    return out;
}

void EpochKeyring::clear() { keys_.clear(); }

bool deriveHouseholdAuthoritySeed(const HouseholdRootKey& root, SecretKey32& seed_out,
                                  std::string* error_out) {
    seed_out.wipe();
    std::array<std::uint8_t, 32> material{};
    if (!hkdfSha256WithSalt(root.key().view(), "kindesk-v1-authority",
                            "kindesk:v1:household-authority-ed25519", material.data(),
                            material.size(), error_out)) {
        OPENSSL_cleanse(material.data(), material.size());
        return false;
    }
    const bool assigned = seed_out.assign(material);
    OPENSSL_cleanse(material.data(), material.size());
    if (!assigned) {
        return fail(error_out, "derived household authority seed has the wrong length");
    }
    return true;
}

bool deriveTopicIdHex(const HouseholdRootKey& root, std::string& hex_out,
                      std::string* error_out) {
    return deriveOpaqueHex(root, "kindesk:v1:messaging:topic", hex_out, error_out);
}

bool deriveLocalAuthTokenHex(const HouseholdRootKey& root, std::string& hex_out,
                             std::string* error_out) {
    return deriveOpaqueHex(root, "kindesk:v1:local-auth", hex_out, error_out);
}

// ------------------------------------------------ local passphrase auth ----

bool deriveLocalAuthAndWrapKeys(std::string_view passphrase,
                                std::span<const std::uint8_t> salt, std::uint32_t iterations,
                                SubKey& wrap_key_out, std::array<std::uint8_t, 32>& verifier_out,
                                std::string* error_out) {
    // Every failure path leaves both outputs wiped: no caller can ever observe
    // a partially derived key or verifier.
    const auto wipe_outputs = [&]() {
        wrap_key_out.key.wipe();
        wrap_key_out.key_id.fill(0);
        wrap_key_out.epoch = 0;
        verifier_out.fill(0);
    };
    wipe_outputs();

    if (passphrase.empty()) {
        return fail(error_out, "passphrase must not be empty");
    }
    if (salt.size() < 16) {
        return fail(error_out, "passphrase KDF salt must be at least 16 bytes");
    }
    if (iterations < kMinPassphraseKdfIterations) {
        return fail(error_out, "passphrase KDF iteration count is below the minimum");
    }
    if (iterations > kMaxPassphraseKdfIterations) {
        return fail(error_out, "passphrase KDF iteration count is above the maximum");
    }
    if (passphrase.size() > static_cast<std::size_t>(INT_MAX) ||
        salt.size() > static_cast<std::size_t>(INT_MAX) ||
        iterations > static_cast<std::uint32_t>(INT_MAX)) {
        return fail(error_out, "passphrase KDF input is too large");
    }

    // The intermediate PBKDF2 output is key material: it is wiped on every
    // exit path below, and by `SecretKey32`'s destructor regardless.
    std::array<std::uint8_t, 32> prk_material{};
    const bool stretched =
        PKCS5_PBKDF2_HMAC(passphrase.data(), static_cast<int>(passphrase.size()), salt.data(),
                          static_cast<int>(salt.size()), static_cast<int>(iterations),
                          EVP_sha256(), static_cast<int>(prk_material.size()),
                          prk_material.data()) == 1;
    SecretKey32 prk;
    const bool prk_assigned = stretched && prk.assign(prk_material);
    OPENSSL_cleanse(prk_material.data(), prk_material.size());
    if (!prk_assigned) {
        prk.wipe();
        wipe_outputs();
        return fail(error_out, "PKCS5_PBKDF2_HMAC(SHA256) failed");
    }

    // Domain-separated HKDF over the PBKDF2 output: the wrap key and the auth
    // verifier are independent, so leaking one never yields the other.
    SubKey wrap;
    if (!deriveSubKeyFromIkm(prk.view(), "kindesk:v1:local-state-wrap",
                             "kindesk:v1:key-id:local-state-wrap:", 1, wrap, error_out)) {
        prk.wipe();
        wipe_outputs();
        return false;
    }
    std::array<std::uint8_t, 32> verifier{};
    if (!hkdfSha256(prk.view(), "kindesk:v1:local-auth-verifier", verifier.data(),
                    verifier.size(), error_out)) {
        OPENSSL_cleanse(verifier.data(), verifier.size());
        prk.wipe();
        wipe_outputs();
        return false;
    }
    prk.wipe();

    wrap_key_out = std::move(wrap);
    verifier_out = verifier;
    OPENSSL_cleanse(verifier.data(), verifier.size());
    return true;
}

// ------------------------------------------------------------ KDL1 envelope --

bool sealEnvelope(const SubKey& kek, EnvelopeKind kind, std::span<const std::uint8_t> plaintext,
                  std::size_t padded_plaintext_size, std::string_view aad_context,
                  std::vector<std::uint8_t>& sealed_out, std::string* error_out) {
    sealed_out.clear();
    if (padded_plaintext_size < plaintext.size()) {
        return fail(error_out, "padded size is smaller than the plaintext");
    }
    if (padded_plaintext_size > kMaxPaddedPlaintextBytes) {
        return fail(error_out, "padded size exceeds the sealed-object cap");
    }
    if (plaintext.size() > 0xffffffffu) {
        return fail(error_out, "plaintext is too large for the 32-bit length prefix");
    }

    const std::size_t total = sealedEnvelopeSize(padded_plaintext_size);
    sealed_out.assign(total, 0);
    std::uint8_t* base = sealed_out.data();

    std::memcpy(base, kEnvelopeMagic, sizeof(kEnvelopeMagic));
    base[4] = kEnvelopeVersion;
    base[5] = static_cast<std::uint8_t>(kind);
    writeBe32(base + 6, kek.epoch);
    std::memcpy(base + 10, kek.key_id.data(), kKeyIdBytes);

    std::string error;
    if (!randomBytes(base + 18, kNonceBytes, &error) ||
        !randomBytes(base + 78, kNonceBytes, &error)) {
        sealed_out.clear();
        return fail(error_out, "failed to generate envelope nonces");
    }

    // Wrap a fresh per-object DEK under the KEK, bound to the 30-byte header.
    SecretKey32 dek;
    std::array<std::uint8_t, kDekBytes> dek_material{};
    if (!randomBytes(dek_material.data(), dek_material.size(), &error) ||
        !dek.assign(dek_material)) {
        OPENSSL_cleanse(dek_material.data(), dek_material.size());
        sealed_out.clear();
        return fail(error_out, "failed to generate a per-object DEK");
    }
    OPENSSL_cleanse(dek_material.data(), dek_material.size());

    const std::vector<std::uint8_t> wrap_aad =
        buildAad(std::span<const std::uint8_t>(base, 30), aad_context);
    const bool wrapped =
        gcmSeal(kek.key.view(), base + 18, wrap_aad,
                std::span<const std::uint8_t>(dek.view().data(), kDekBytes), base + 30,
                base + 62, &error);
    if (!wrapped) {
        sealed_out.clear();
        return fail(error_out, "failed to wrap the per-object DEK");
    }

    // Padded inner buffer: be32(plaintext.size()) || plaintext || zero padding.
    SecretBytes inner(kEnvelopeLengthPrefixBytes + padded_plaintext_size);
    writeBe32(inner.data(), static_cast<std::uint32_t>(plaintext.size()));
    if (!plaintext.empty()) {
        std::memcpy(inner.data() + kEnvelopeLengthPrefixBytes, plaintext.data(),
                    plaintext.size());
    }

    const std::vector<std::uint8_t> payload_aad =
        buildAad(std::span<const std::uint8_t>(base, kEnvelopeHeaderBytes), aad_context);
    const std::size_t payload_offset = kEnvelopeHeaderBytes;
    const std::size_t payload_bytes = kEnvelopeLengthPrefixBytes + padded_plaintext_size;
    const bool sealed = gcmSeal(dek.view(), base + 78, payload_aad, inner.view(),
                                base + payload_offset, base + payload_offset + payload_bytes,
                                &error);
    if (!sealed) {
        sealed_out.clear();
        return fail(error_out, "failed to seal the envelope payload");
    }
    return true;
}

bool inspectEnvelopeHeader(std::span<const std::uint8_t> sealed, EnvelopeHeader& header_out,
                           std::string* error_out) {
    if (sealed.size() < sealedEnvelopeSize(0)) {
        return fail(error_out, "sealed object is shorter than the KDL1 minimum");
    }
    if (std::memcmp(sealed.data(), kEnvelopeMagic, sizeof(kEnvelopeMagic)) != 0) {
        return fail(error_out, "sealed object is not a KDL1 envelope");
    }
    if (sealed[4] != kEnvelopeVersion) {
        return fail(error_out, "unsupported KDL1 envelope version");
    }
    if (!isKnownKind(sealed[5])) {
        return fail(error_out, "unknown KDL1 envelope kind");
    }
    header_out.version = sealed[4];
    header_out.kind = static_cast<EnvelopeKind>(sealed[5]);
    header_out.epoch = readBe32(sealed.data() + 6);
    std::memcpy(header_out.key_id.data(), sealed.data() + 10, kKeyIdBytes);
    return true;
}

bool unsealEnvelope(const SubKey& kek, EnvelopeKind expected_kind,
                    std::span<const std::uint8_t> sealed, std::string_view aad_context,
                    SecretBytes& plaintext_out, std::string* error_out) {
    plaintext_out.clear();
    EnvelopeHeader header;
    if (!inspectEnvelopeHeader(sealed, header, error_out)) {
        return false;
    }
    if (header.kind != expected_kind) {
        return fail(error_out, "sealed object has an unexpected kind");
    }
    if (header.epoch != kek.epoch) {
        return fail(error_out, "sealed object belongs to a different epoch");
    }
    if (CRYPTO_memcmp(header.key_id.data(), kek.key_id.data(), kKeyIdBytes) != 0) {
        return fail(error_out, "sealed object was sealed under a different key id");
    }
    if (sealed.size() > sealedEnvelopeSize(kMaxPaddedPlaintextBytes)) {
        return fail(error_out, "sealed object exceeds the padded-plaintext cap");
    }

    const std::uint8_t* base = sealed.data();
    const std::size_t padded_size =
        sealed.size() - kEnvelopeHeaderBytes - kEnvelopeLengthPrefixBytes - kEnvelopeTagBytes;
    const std::size_t payload_offset = kEnvelopeHeaderBytes;
    const std::size_t payload_bytes = kEnvelopeLengthPrefixBytes + padded_size;
    const std::uint8_t* tag = base + payload_offset + payload_bytes;

    SecretKey32 dek;
    const std::vector<std::uint8_t> wrap_aad =
        buildAad(std::span<const std::uint8_t>(base, 30), aad_context);
    std::array<std::uint8_t, kDekBytes> dek_material{};
    std::string error;
    const bool unwrapped =
        gcmOpen(kek.key.view(), base + 18, wrap_aad,
                std::span<const std::uint8_t>(base + 30, kDekBytes), base + 62,
                dek_material.data(), &error);
    if (!unwrapped || !dek.assign(dek_material)) {
        OPENSSL_cleanse(dek_material.data(), dek_material.size());
        return fail(error_out, "failed to unwrap the per-object DEK");
    }
    OPENSSL_cleanse(dek_material.data(), dek_material.size());

    SecretBytes inner(payload_bytes);
    const std::vector<std::uint8_t> payload_aad =
        buildAad(std::span<const std::uint8_t>(base, kEnvelopeHeaderBytes), aad_context);
    const bool opened =
        gcmOpen(dek.view(), base + 78, payload_aad,
                std::span<const std::uint8_t>(base + payload_offset, payload_bytes), tag,
                inner.data(), &error);
    if (!opened) {
        return fail(error_out, "failed to authenticate the envelope payload");
    }

    const std::uint32_t declared = readBe32(inner.data());
    if (declared > padded_size) {
        return fail(error_out, "sealed object declares a plaintext longer than its padding");
    }
    // Every padding byte must be zero; the accumulator never short-circuits.
    std::uint8_t padding_accumulator = 0;
    for (std::size_t i = kEnvelopeLengthPrefixBytes + declared; i < payload_bytes; ++i) {
        padding_accumulator = static_cast<std::uint8_t>(padding_accumulator | inner.data()[i]);
    }
    if (padding_accumulator != 0) {
        return fail(error_out, "sealed object has non-zero padding");
    }

    plaintext_out.assign(std::span<const std::uint8_t>(
        inner.data() + kEnvelopeLengthPrefixBytes, declared));
    return true;
}

}  // namespace kindesk
