#include "file_frames.hpp"

#include <algorithm>
#include <cstring>
#include <string>
#include <utility>

#include "json_min.hpp"

namespace kindesk {
namespace {

constexpr char kFileFrameMagic[4] = {'K', 'D', 'F', '1'};
constexpr std::uint8_t kFileFrameVersion = 1;
constexpr char kFileSignatureDomain[] = "KDF1-SIG";
constexpr std::size_t kPlaintextPrefixBytes = 1 + 8 + 32 + 4;

bool failFile(std::string* error_out, const std::string& message) {
    if (error_out != nullptr) {
        *error_out = message;
    }
    return false;
}

bool isLowerHexN(std::string_view value, std::size_t n) {
    if (value.size() != n) {
        return false;
    }
    for (const char c : value) {
        if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) {
            return false;
        }
    }
    return true;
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

bool parseJsonU64(const JsonValue& object, const char* name, std::uint64_t& out) {
    const JsonValue* value = findMember(object, name);
    if (value == nullptr || value->type != JsonValue::Type::Number || value->text.empty()) {
        return false;
    }
    std::uint64_t parsed = 0;
    for (const char c : value->text) {
        if (c < '0' || c > '9') {
            return false;
        }
        const std::uint64_t digit = static_cast<std::uint64_t>(c - '0');
        if (parsed > (UINT64_MAX - digit) / 10) {
            return false;
        }
        parsed = parsed * 10 + digit;
    }
    out = parsed;
    return true;
}

bool validDuplicateFreeKeys(const std::vector<std::string>& keys) {
    for (std::size_t i = 0; i < keys.size(); ++i) {
        if (!isValidFileKey(keys[i])) {
            return false;
        }
        for (std::size_t j = 0; j < i; ++j) {
            if (keys[j] == keys[i]) {
                return false;
            }
        }
    }
    return true;
}

std::array<std::uint8_t, 32> fileSignatureDigest(const std::string& topic_id_hex,
                                                  std::span<const std::uint8_t> body) {
    Sha256Hasher hasher;
    hasher.update(std::span<const std::uint8_t>(
        reinterpret_cast<const std::uint8_t*>(kFileSignatureDomain),
        sizeof(kFileSignatureDomain) - 1));
    hasher.update(std::span<const std::uint8_t>(
        reinterpret_cast<const std::uint8_t*>(topic_id_hex.data()), topic_id_hex.size()));
    hasher.update(body);
    std::array<std::uint8_t, 32> digest{};
    hasher.final(digest);
    return digest;
}

}  // namespace

bool isValidFileKey(std::string_view key) {
    static constexpr std::size_t kPrefixAndColon = 9;  // "original:"
    static constexpr std::size_t kUuidChars = 36;
    // Spec B3: offloaded sync blobs ride the file worker as
    // `blob:<64 lowercase hex sha256>`; their local CID is `kdc1_<hex>`.
    if (key.size() == 5 + 64 && key.substr(0, 5) == "blob:") {
        return isLowerHexN(key.substr(5), 64);
    }
    if (key.size() < kPrefixAndColon + 1) {
        return false;
    }
    std::size_t prefix_len = 0;
    if (key.substr(0, 9) == "original:") {
        prefix_len = 9;
    } else if (key.substr(0, 5) == "page:") {
        prefix_len = 5;
    } else if (key.substr(0, 6) == "dicom:") {
        prefix_len = 6;
    } else {
        return false;
    }
    if (key.size() != prefix_len + kUuidChars) {
        return false;
    }
    for (std::size_t i = prefix_len; i < key.size(); ++i) {
        const char c = key[i];
        const bool ok = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') ||
                        (c >= 'A' && c <= 'F') || c == '-';
        if (!ok) {
            return false;
        }
    }
    return true;
}

bool isValidFileSha256(std::string_view hex) { return isLowerHexN(hex, 64); }

std::string formatFileSyncLanTopic(const std::string& topic_id_hex) {
    if (!isLowerHexN(topic_id_hex, 64)) {
        return std::string();
    }
    const std::string input = "kindesk:files:topic:" + topic_id_hex;
    const std::string digest = sha256Hex(std::span<const std::uint8_t>(
        reinterpret_cast<const std::uint8_t*>(input.data()), input.size()));
    return "/kindesk-files/1/" + digest + "/proto";
}

bool encodeFilePlaintext(const OpenedFileFrame& frame, std::vector<std::uint8_t>& plaintext_out,
                         std::string* error_out) {
    plaintext_out.clear();
    std::string header;
    switch (frame.type) {
        case FileFrameType::Want: {
            if (frame.want_keys.empty() || frame.want_keys.size() > kFileMaxKeysPerWant ||
                !validDuplicateFreeKeys(frame.want_keys)) {
                return failFile(error_out, "Want must carry 1..16 distinct valid keys");
            }
            header = "{\"keys\":[";
            for (std::size_t i = 0; i < frame.want_keys.size(); ++i) {
                if (i != 0) {
                    header += ",";
                }
                header += "\"";
                header += frame.want_keys[i];
                header += "\"";
            }
            header += "]}";
            break;
        }
        case FileFrameType::Have: {
            if (frame.have_files.size() > kFileMaxHaveFiles) {
                return failFile(error_out, "Have carries too many files");
            }
            header = "{\"files\":[";
            for (std::size_t i = 0; i < frame.have_files.size(); ++i) {
                const FileHaveFile& file = frame.have_files[i];
                if (!isValidFileKey(file.key) || file.size == 0 ||
                    !isValidFileSha256(file.sha256)) {
                    return failFile(error_out, "Have entry is malformed");
                }
                for (std::size_t j = 0; j < i; ++j) {
                    if (frame.have_files[j].key == file.key) {
                        return failFile(error_out, "Have repeats a key");
                    }
                }
                if (i != 0) {
                    header += ",";
                }
                header += "{\"key\":\"";
                header += file.key;
                header += "\",\"size\":";
                header += std::to_string(file.size);
                header += ",\"sha256\":\"";
                header += file.sha256;
                header += "\"}";
            }
            header += "]}";
            break;
        }
        case FileFrameType::Get: {
            if (!isValidFileKey(frame.get.key) || !isValidFileSha256(frame.get.sha256) ||
                frame.get.length < 1 || frame.get.length > kFilePieceBytes) {
                return failFile(error_out, "Get fields are out of range");
            }
            header = "{\"key\":\"";
            header += frame.get.key;
            header += "\",\"sha256\":\"";
            header += frame.get.sha256;
            header += "\",\"offset\":";
            header += std::to_string(frame.get.offset);
            header += ",\"length\":";
            header += std::to_string(frame.get.length);
            header += "}";
            break;
        }
        case FileFrameType::Piece: {
            if (!isValidFileKey(frame.piece_key) || !isValidFileSha256(frame.piece_sha256) ||
                frame.piece_total == 0 || frame.piece_offset > frame.piece_total ||
                frame.piece_data.empty() || frame.piece_data.size() > kFilePieceBytes ||
                frame.piece_data.size() > frame.piece_total - frame.piece_offset) {
                return failFile(error_out, "Piece fields are out of range");
            }
            header = "{\"key\":\"";
            header += frame.piece_key;
            header += "\",\"sha256\":\"";
            header += frame.piece_sha256;
            header += "\",\"total\":";
            header += std::to_string(frame.piece_total);
            header += ",\"offset\":";
            header += std::to_string(frame.piece_offset);
            header += "}";
            break;
        }
    }
    if (header.size() > 0xffffffffu) {
        return failFile(error_out, "frame header is too large");
    }
    const bool is_piece = frame.type == FileFrameType::Piece;
    const std::size_t raw_size = is_piece ? frame.piece_data.size() : 0;
    const std::size_t total = kPlaintextPrefixBytes + header.size() + raw_size;
    std::size_t padded = 0;
    if (!filePaddedPlaintextSize(total, frame.type, padded)) {
        return failFile(error_out, "frame exceeds the maximum KDF1 wire size");
    }
    plaintext_out.reserve(total);
    plaintext_out.push_back(static_cast<std::uint8_t>(frame.type));
    appendBe64(plaintext_out, frame.timestamp_ms);
    plaintext_out.insert(plaintext_out.end(), frame.to_ed25519.begin(), frame.to_ed25519.end());
    appendBe32(plaintext_out, static_cast<std::uint32_t>(header.size()));
    plaintext_out.insert(plaintext_out.end(), header.begin(), header.end());
    if (is_piece) {
        plaintext_out.insert(plaintext_out.end(), frame.piece_data.begin(),
                             frame.piece_data.end());
    }
    return true;
}

bool decodeFilePlaintext(std::span<const std::uint8_t> plaintext, OpenedFileFrame& out,
                         std::string* error_out) {
    out = OpenedFileFrame{};
    if (plaintext.size() < kPlaintextPrefixBytes) {
        return failFile(error_out, "file frame plaintext is truncated");
    }
    const std::uint8_t raw_type = plaintext[0];
    if (raw_type < static_cast<std::uint8_t>(FileFrameType::Want) ||
        raw_type > static_cast<std::uint8_t>(FileFrameType::Piece)) {
        return failFile(error_out, "file frame has an unknown type");
    }
    out.type = static_cast<FileFrameType>(raw_type);
    out.timestamp_ms = readBe64(plaintext, 1);
    std::copy_n(plaintext.data() + 9, out.to_ed25519.size(), out.to_ed25519.begin());
    const std::uint32_t header_len = readBe32(plaintext, 41);
    const std::size_t remaining = plaintext.size() - kPlaintextPrefixBytes;
    if (static_cast<std::size_t>(header_len) > remaining || header_len == 0) {
        return failFile(error_out, "file frame header length is out of range");
    }
    const std::size_t raw_offset = kPlaintextPrefixBytes + header_len;
    const std::size_t raw_size = plaintext.size() - raw_offset;
    if (out.type != FileFrameType::Piece) {
        if (raw_size != 0) {
            return failFile(error_out, "control frame carries trailing bytes");
        }
    } else if (raw_size == 0 || raw_size > kFilePieceBytes) {
        return failFile(error_out, "Piece payload length is out of range");
    }

    const std::string header(reinterpret_cast<const char*>(plaintext.data() + kPlaintextPrefixBytes),
                             header_len);
    JsonValue root;
    {
        JsonParser parser(header);
        std::string parse_error;
        if (!parser.parse(root, parse_error) || root.type != JsonValue::Type::Object) {
            return failFile(error_out, "file frame header is not a JSON object");
        }
    }

    switch (out.type) {
        case FileFrameType::Want: {
            const JsonValue* keys = findMember(root, "keys");
            if (keys == nullptr || keys->type != JsonValue::Type::Array || keys->items.empty() ||
                keys->items.size() > kFileMaxKeysPerWant) {
                return failFile(error_out, "Want key list is malformed");
            }
            for (const JsonValue& item : keys->items) {
                if (item.type != JsonValue::Type::String) {
                    return failFile(error_out, "Want key is not a string");
                }
                out.want_keys.push_back(item.text);
            }
            if (!validDuplicateFreeKeys(out.want_keys)) {
                return failFile(error_out, "Want carries an invalid or repeated key");
            }
            break;
        }
        case FileFrameType::Have: {
            const JsonValue* files = findMember(root, "files");
            if (files == nullptr || files->type != JsonValue::Type::Array ||
                files->items.size() > kFileMaxHaveFiles) {
                return failFile(error_out, "Have file list is malformed");
            }
            for (const JsonValue& item : files->items) {
                if (item.type != JsonValue::Type::Object) {
                    return failFile(error_out, "Have entry is not an object");
                }
                FileHaveFile entry;
                std::uint64_t size = 0;
                if (!jsonString(item, "key", &entry.key) || !isValidFileKey(entry.key) ||
                    !parseJsonU64(item, "size", size) || size == 0 ||
                    !jsonString(item, "sha256", &entry.sha256) ||
                    !isValidFileSha256(entry.sha256)) {
                    return failFile(error_out, "Have entry is malformed");
                }
                entry.size = size;
                for (const FileHaveFile& previous : out.have_files) {
                    if (previous.key == entry.key) {
                        return failFile(error_out, "Have repeats a key");
                    }
                }
                out.have_files.push_back(std::move(entry));
            }
            break;
        }
        case FileFrameType::Get: {
            std::uint64_t offset = 0;
            std::uint64_t length = 0;
            if (!jsonString(root, "key", &out.get.key) || !isValidFileKey(out.get.key) ||
                !jsonString(root, "sha256", &out.get.sha256) ||
                !isValidFileSha256(out.get.sha256) || !parseJsonU64(root, "offset", offset) ||
                !parseJsonU64(root, "length", length) || length < 1 ||
                length > kFilePieceBytes) {
                return failFile(error_out, "Get header is malformed");
            }
            out.get.offset = offset;
            out.get.length = static_cast<std::uint32_t>(length);
            break;
        }
        case FileFrameType::Piece: {
            if (!jsonString(root, "key", &out.piece_key) || !isValidFileKey(out.piece_key) ||
                !jsonString(root, "sha256", &out.piece_sha256) ||
                !isValidFileSha256(out.piece_sha256) ||
                !parseJsonU64(root, "total", out.piece_total) || out.piece_total == 0 ||
                !parseJsonU64(root, "offset", out.piece_offset) ||
                out.piece_offset > out.piece_total) {
                return failFile(error_out, "Piece header is malformed");
            }
            if (raw_size > out.piece_total - out.piece_offset) {
                return failFile(error_out, "Piece payload runs past the declared total");
            }
            out.piece_data.assign(plaintext.begin() + static_cast<std::ptrdiff_t>(raw_offset),
                                  plaintext.end());
            break;
        }
    }
    return true;
}

bool filePaddedPlaintextSize(std::size_t plaintext_size, FileFrameType type,
                             std::size_t& padded_size_out) {
    padded_size_out = 0;
    if (plaintext_size == 0) {
        return false;
    }
    const std::size_t quantum =
        type == FileFrameType::Piece ? kFilePiecePadQuantum : kFileControlPadQuantum;
    if (plaintext_size > static_cast<std::size_t>(-1) - (quantum - 1)) {
        return false;
    }
    const std::size_t padded = ((plaintext_size + quantum - 1) / quantum) * quantum;
    if (padded > kMaxPaddedPlaintextBytes) {
        return false;
    }
    const std::size_t envelope_size = sealedEnvelopeSize(padded);
    if (envelope_size > kMaxFileFrameBytes - kFileFrameOverheadBytes) {
        return false;
    }
    padded_size_out = padded;
    return true;
}

bool encodeFileWireFrame(const DeviceIdentity& signer, const std::string& topic_id_hex,
                         const std::array<std::uint8_t, kFileRequestIdBytes>& request_id,
                         std::uint32_t epoch, std::span<const std::uint8_t> sealed_envelope,
                         std::vector<std::uint8_t>& wire_out, std::string* error_out) {
    wire_out.clear();
    if (!isLowerHexN(topic_id_hex, 64)) {
        return failFile(error_out, "file frame topic id must be 64 lowercase hex characters");
    }
    if (epoch == 0) {
        return failFile(error_out, "file frame epoch must be at least 1");
    }
    if (sealed_envelope.size() < sealedEnvelopeSize(0) ||
        sealed_envelope.size() > kMaxFileFrameBytes - kFileFrameOverheadBytes) {
        return failFile(error_out, "sealed envelope size is out of range");
    }
    std::vector<std::uint8_t> frame;
    frame.reserve(kFileFrameOverheadBytes + sealed_envelope.size());
    frame.insert(frame.end(), kFileFrameMagic, kFileFrameMagic + sizeof(kFileFrameMagic));
    frame.push_back(kFileFrameVersion);
    frame.insert(frame.end(), request_id.begin(), request_id.end());
    const auto& sender = signer.ed25519PublicKey();
    frame.insert(frame.end(), sender.begin(), sender.end());
    appendBe32(frame, epoch);
    appendBe32(frame, static_cast<std::uint32_t>(sealed_envelope.size()));
    frame.insert(frame.end(), sealed_envelope.begin(), sealed_envelope.end());
    if (frame.size() + kFileSignatureBytes > kMaxFileFrameBytes) {
        return failFile(error_out, "file frame exceeds the 1 MiB wire cap");
    }
    const std::array<std::uint8_t, 32> digest =
        fileSignatureDigest(topic_id_hex, std::span<const std::uint8_t>(frame.data(), frame.size()));
    std::array<std::uint8_t, kFileSignatureBytes> signature{};
    std::string sign_error;
    if (!signer.signEd25519(digest, signature, &sign_error)) {
        return failFile(error_out, sign_error);
    }
    frame.insert(frame.end(), signature.begin(), signature.end());
    wire_out = std::move(frame);
    return true;
}

bool parseFileWireFrame(std::span<const std::uint8_t> wire, FileWireFrame& out,
                        std::string* error_out) {
    out = FileWireFrame{};
    if (wire.size() < kFileFrameOverheadBytes || wire.size() > kMaxFileFrameBytes) {
        return failFile(error_out, "file frame has the wrong length");
    }
    if (std::memcmp(wire.data(), kFileFrameMagic, sizeof(kFileFrameMagic)) != 0) {
        return failFile(error_out, "file frame has the wrong magic");
    }
    if (wire[4] != kFileFrameVersion) {
        return failFile(error_out, "unsupported file frame version");
    }
    std::copy_n(wire.data() + 5, out.request_id.size(), out.request_id.begin());
    std::copy_n(wire.data() + 21, out.sender_ed25519.size(), out.sender_ed25519.begin());
    out.epoch = readBe32(wire, 53);
    out.sealed_len = readBe32(wire, 57);
    if (out.sealed_len < sealedEnvelopeSize(0)) {
        return failFile(error_out, "file frame sealed length is too small");
    }
    const std::size_t expected =
        static_cast<std::size_t>(61) + static_cast<std::size_t>(out.sealed_len) +
        kFileSignatureBytes;
    if (expected != wire.size()) {
        return failFile(error_out, "file frame sealed length does not match the wire size");
    }
    out.sealed_envelope = wire.subspan(61, out.sealed_len);
    out.signature = wire.subspan(wire.size() - kFileSignatureBytes, kFileSignatureBytes);
    return true;
}

bool verifyFileWireFrameSignature(const std::string& topic_id_hex,
                                  std::span<const std::uint8_t> wire,
                                  const FileWireFrame& frame, std::string* error_out) {
    if (!isLowerHexN(topic_id_hex, 64)) {
        return failFile(error_out, "file frame topic id must be 64 lowercase hex characters");
    }
    if (wire.size() < kFileFrameOverheadBytes || frame.signature.size() != kFileSignatureBytes) {
        return failFile(error_out, "file frame is truncated");
    }
    const std::size_t signed_bytes = wire.size() - kFileSignatureBytes;
    const std::array<std::uint8_t, 32> digest =
        fileSignatureDigest(topic_id_hex, wire.subspan(0, signed_bytes));
    std::array<std::uint8_t, kFileSignatureBytes> signature{};
    std::copy_n(frame.signature.data(), signature.size(), signature.begin());
    if (!DeviceIdentity::verifyEd25519(frame.sender_ed25519, digest, signature)) {
        return failFile(error_out, "file frame signature does not verify");
    }
    return true;
}

}  // namespace kindesk
