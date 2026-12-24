// Spec B1c: the KDF1 file-transfer frame codec.
//
// Every control message (Want/Have/Get) and every file piece travels as a
// signed, sealed `KDF1` frame on the LAN file topic. The wire format is:
//
//   magic "KDF1" | version 1 | request_id(16) | sender_ed25519(32) |
//   epoch(4 BE) | sealed_len(4 BE) | sealed envelope | signature(64)
//
// The sealed envelope is a KDL1 `EnvelopeKind::FilePiece` under the epoch's
// independent file subkey. Its plaintext starts with a fixed prefix
// (type, timestamp, recipient, header length), then header JSON, then — only
// for Piece — raw file bytes. All decoders bound every length before
// allocating and reject trailing bytes.
#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <span>
#include <string>
#include <string_view>
#include <vector>

#include "crypto.hpp"
#include "device_identity.hpp"

namespace kindesk {

/// Largest raw file payload carried by one Piece frame.
constexpr std::size_t kFilePieceBytes = 512u * 1024u;
/// Hard ceiling on a single KDF1 wire frame.
constexpr std::size_t kMaxFileFrameBytes = 1u << 20;  // 1 MiB
/// Padding quantum for control frames and Piece frames respectively.
constexpr std::size_t kFileControlPadQuantum = 4096u;
constexpr std::size_t kFilePiecePadQuantum = 64u * 1024u;
/// A small frame whose request id we do not recognise may still be a Want/Get.
constexpr std::size_t kFileControlMaxWireBytes = 16u * 1024u;
constexpr std::size_t kFileRequestIdBytes = 16;
constexpr std::size_t kFileSignatureBytes = 64;
constexpr std::size_t kFileMaxKeysPerWant = 16;
constexpr std::size_t kFileMaxHaveFiles = 16;

/// `4 magic + 1 version + 16 request_id + 32 sender + 4 epoch + 4 sealed_len + 64 sig`.
constexpr std::size_t kFileFrameOverheadBytes =
    4 + 1 + kFileRequestIdBytes + 32 + 4 + 4 + kFileSignatureBytes;

enum class FileFrameType : std::uint8_t {
    Want = 1,
    Have = 2,
    Get = 3,
    Piece = 4,
};

struct FileHaveFile {
    std::string key;
    std::uint64_t size = 0;
    std::string sha256;
};

struct FileGet {
    std::string key;
    std::string sha256;
    std::uint64_t offset = 0;
    std::uint32_t length = 0;
};

/// One decoded plaintext frame. Also used by the sender to describe a frame
/// before encoding it; `sender_ed25519` and `epoch` are filled by open/decode.
struct OpenedFileFrame {
    FileFrameType type = FileFrameType::Want;
    std::array<std::uint8_t, kFileRequestIdBytes> request_id{};
    std::array<std::uint8_t, 32> sender_ed25519{};
    std::uint32_t epoch = 0;
    std::uint64_t timestamp_ms = 0;
    /// All-zero means "every household device"; otherwise one Ed25519 key.
    std::array<std::uint8_t, 32> to_ed25519{};

    // Want
    std::vector<std::string> want_keys;
    // Have
    std::vector<FileHaveFile> have_files;
    // Get
    FileGet get;
    // Piece (the header key/sha are kept in `get`-style fields below)
    std::string piece_key;
    std::string piece_sha256;
    std::uint64_t piece_total = 0;
    std::uint64_t piece_offset = 0;
    std::vector<std::uint8_t> piece_data;

    bool addressedToAll() const {
        for (std::uint8_t b : to_ed25519) {
            if (b != 0) {
                return false;
            }
        }
        return true;
    }
    bool addressedTo(const std::array<std::uint8_t, 32>& pub) const {
        return addressedToAll() || to_ed25519 == pub;
    }
};

/// File keys look like `original:<uuid>`, `page:<uuid>`, `dicom:<uuid>`, where
/// the suffix is exactly 36 characters from `[0-9a-fA-F-]`, or `blob:<64 hex>`
/// for an offloaded sync blob (`kdc1_<64 hex>` local CID).
bool isValidFileKey(std::string_view key);

/// True for exactly 64 lowercase hex characters.
bool isValidFileSha256(std::string_view hex);

/// `/kindesk-files/1/<sha256("kindesk:files:topic:" || topic_id_hex)>/proto`,
/// or an empty string when `topic_id_hex` is not 64 lowercase hex characters.
std::string formatFileSyncLanTopic(const std::string& topic_id_hex);

/// Encodes one frame's plaintext (`type | timestamp | to | header_len | JSON | raw`).
bool encodeFilePlaintext(const OpenedFileFrame& frame, std::vector<std::uint8_t>& plaintext_out,
                         std::string* error_out);

/// Strictly decodes one plaintext frame, rejecting trailing bytes on control
/// frames and every out-of-range field.
bool decodeFilePlaintext(std::span<const std::uint8_t> plaintext, OpenedFileFrame& out,
                         std::string* error_out);

/// Smallest padded plaintext bucket for `type` that holds `plaintext_size`,
/// checked against the 1 MiB wire ceiling.
bool filePaddedPlaintextSize(std::size_t plaintext_size, FileFrameType type,
                             std::size_t& padded_size_out);

struct FileWireFrame {
    std::array<std::uint8_t, kFileRequestIdBytes> request_id{};
    std::array<std::uint8_t, 32> sender_ed25519{};
    std::uint32_t epoch = 0;
    std::uint32_t sealed_len = 0;
    std::span<const std::uint8_t> sealed_envelope;
    std::span<const std::uint8_t> signature;
};

/// Serialises and signs one KDF1 frame. `sealed_envelope` is produced by
/// `sealEnvelope(..., EnvelopeKind::FilePiece, ...)`.
bool encodeFileWireFrame(const DeviceIdentity& signer, const std::string& topic_id_hex,
                         const std::array<std::uint8_t, kFileRequestIdBytes>& request_id,
                         std::uint32_t epoch, std::span<const std::uint8_t> sealed_envelope,
                         std::vector<std::uint8_t>& wire_out, std::string* error_out);

/// Structural parse and bounds check only: magic, version, sizes, sealed_len.
/// Performs no trust, signature or decryption check.
bool parseFileWireFrame(std::span<const std::uint8_t> wire, FileWireFrame& out,
                        std::string* error_out);

/// `SHA-256("KDF1-SIG" || topic_id_hex || wire-without-signature)`.
bool verifyFileWireFrameSignature(const std::string& topic_id_hex,
                                  std::span<const std::uint8_t> wire,
                                  const FileWireFrame& frame, std::string* error_out);

}  // namespace kindesk
