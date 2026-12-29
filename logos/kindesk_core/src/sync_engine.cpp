#include "sync_engine.hpp"

#include <algorithm>
#include <chrono>
#include <cstring>
#include <set>
#include <string>
#include <unordered_set>
#include <utility>
#include <vector>

#include "engine_supervisor.hpp"
#include "json_min.hpp"
#include "secret_wipe.hpp"

namespace kindesk {

class InMemoryPeerTransport final : public MessagingTransport {
public:
    InMemoryPeerTransport(InMemoryMessagingBus& bus, std::string peer_id)
        : bus_(bus), peer_id_(std::move(peer_id)) {}

    bool publish(const std::string& topic_hex, std::span<const std::uint8_t> wire_bytes,
                 std::string& error_out) override {
        return bus_.publishFrom(peer_id_, topic_hex, wire_bytes, error_out);
    }

    void subscribe(const std::string& topic_hex, MessageCallback cb) override {
        bus_.subscribeFrom(peer_id_, topic_hex, std::move(cb));
    }

private:
    InMemoryMessagingBus& bus_;
    std::string peer_id_;
};

namespace {

bool failWith(std::string& error_out, const std::string& message) {
    error_out = message;
    return false;
}

bool failPtr(std::string* error_out, const std::string& message) {
    if (error_out != nullptr) {
        *error_out = message;
    }
    return false;
}

/// Unix milliseconds from the wall clock — the value a `KDR1` timestamp is
/// compared against.
std::uint64_t nowMs() {
    return static_cast<std::uint64_t>(std::chrono::duration_cast<std::chrono::milliseconds>(
                                         std::chrono::system_clock::now().time_since_epoch())
                                         .count());
}

/// Monotonic milliseconds for pending-apply retry pacing, so a wall-clock jump
/// cannot make a retry wait (or run) at the wrong time.
std::uint64_t steadyClockMs() {
    return static_cast<std::uint64_t>(std::chrono::duration_cast<std::chrono::milliseconds>(
                                         std::chrono::steady_clock::now().time_since_epoch())
                                         .count());
}

std::span<const std::uint8_t> asBytes(const std::string& text) {
    return std::span<const std::uint8_t>(reinterpret_cast<const std::uint8_t*>(text.data()),
                                         text.size());
}

bool isLowerHex64(const std::string& value) {
    if (value.size() != 64) {
        return false;
    }
    return std::all_of(value.begin(), value.end(), [](char c) {
        return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
    });
}

/// Wipes a plaintext `std::string` on every exit path of its scope.
class WipedString {
public:
    explicit WipedString(std::string& value) : value_(value) {}
    ~WipedString() { wipeString(value_); }

    WipedString(const WipedString&) = delete;
    WipedString& operator=(const WipedString&) = delete;

private:
    std::string& value_;
};

/// Wipes every string a parsed document is holding — values, keys and nested
/// members alike — so a parsed event never survives the call that opened it.
void wipeJsonValue(JsonValue& value) {
    wipeString(value.text);
    for (JsonValue& item : value.items) {
        wipeJsonValue(item);
    }
    for (auto& member : value.members) {
        wipeString(member.first);
        wipeJsonValue(member.second);
    }
    value.items.clear();
    value.members.clear();
}

class WipedJson {
public:
    explicit WipedJson(JsonValue& value) : value_(value) {}
    ~WipedJson() { wipeJsonValue(value_); }

    WipedJson(const WipedJson&) = delete;
    WipedJson& operator=(const WipedJson&) = delete;

private:
    JsonValue& value_;
};

/// Appends `value` JSON-escaped to `out`.
///
/// The escape happens in place — `appendJsonEscapedTo` writes straight into
/// `out` — so no second plaintext copy is ever created and nothing has to be
/// wiped afterwards. Every caller reserves `jsonEscapedLength(value)` first.
void appendJsonEscaped(std::string& out, std::string_view value) {
    appendJsonEscapedTo(out, value);
}

/// The literal scaffolding of the canonical event document assembled in
/// `pullAndBroadcastLocalChanges`.
///
/// The same constants are used to pre-size the buffer and to append, so the
/// reserved capacity is exact by construction and no reallocation can move a
/// partially escaped plaintext event to a second heap block.
constexpr std::string_view kCanonicalEventPrefix = "{\"event_id\":\"";
constexpr std::string_view kCanonicalHlcInfix = "\",\"hlc\":\"";
constexpr std::string_view kCanonicalKindInfix = "\",\"kind\":\"";
constexpr std::string_view kCanonicalOriginInfix = "\",\"origin_device\":\"";
constexpr std::string_view kCanonicalPayloadInfix = "\",\"payload\":\"";
constexpr std::string_view kCanonicalCreatedInfix = "\",\"created_at\":\"";
constexpr std::string_view kCanonicalEventSuffix = "\"}";

/// The exact byte length of the canonical event document for these fields.
std::size_t canonicalEventBytes(const std::string& event_id, const std::string& hlc,
                                const std::string& kind, const std::string& origin_device,
                                const std::string& payload_text, const std::string& created_at) {
    return kCanonicalEventPrefix.size() + jsonEscapedLength(event_id) + kCanonicalHlcInfix.size() +
           jsonEscapedLength(hlc) + kCanonicalKindInfix.size() + jsonEscapedLength(kind) +
           kCanonicalOriginInfix.size() + jsonEscapedLength(origin_device) +
           kCanonicalPayloadInfix.size() + jsonEscapedLength(payload_text) +
           kCanonicalCreatedInfix.size() + jsonEscapedLength(created_at) +
           kCanonicalEventSuffix.size();
}

/// The literal scaffolding of the `POST /sync/apply` body.
constexpr std::string_view kApplyBodyPrefix = "{\"events\":[";
constexpr std::string_view kApplyBodySuffix = "]}";

std::size_t paddedBucket(std::size_t size) {
    const std::size_t buckets = (size + kSyncEnvelopePadQuantum - 1) / kSyncEnvelopePadQuantum;
    return std::max(kSyncEnvelopePadQuantum, buckets * kSyncEnvelopePadQuantum);
}

bool isTrueMember(const JsonValue& object, std::string_view key) {
    const JsonValue* value = findMember(object, key);
    return value != nullptr && value->type == JsonValue::Type::Bool && value->boolean;
}

/// The opened event's own metadata must agree with the signed frame, otherwise
/// a peer could re-point a validly signed envelope at another event.
bool verifyEventMetadata(const JsonValue& root, const SignedSealedEvent& ev,
                         std::string& error_out) {
    if (root.type != JsonValue::Type::Object) {
        return failWith(error_out, "event JSON is not an object");
    }
    std::string event_id;
    std::string hlc;
    if (!jsonString(root, "event_id", &event_id) || !jsonString(root, "hlc", &hlc)) {
        return failWith(error_out, "event JSON is missing event_id or hlc");
    }
    if (event_id != ev.event_id) {
        return failWith(error_out, "event JSON event_id does not match the signed frame");
    }
    if (hlc != ev.hlc) {
        return failWith(error_out, "event JSON hlc does not match the signed frame");
    }
    return true;
}

// ------------------------------------------------------------------- KDR1 ----

constexpr char kRbsrMagic[4] = {'K', 'D', 'R', '1'};
constexpr char kResendMagic[4] = {'K', 'D', 'W', '1'};
constexpr std::uint8_t kRbsrWireVersion = 0x01;
constexpr char kRbsrSignatureDomain[] = "KDR1-SIG";
constexpr std::size_t kRbsrSignatureBytes = 64;
/// `magic(4) + version(1) + subtype(1) + sender_pub(32) + session_id(16) +
/// timestamp_ms(8) + seq(4)`. All of it is covered by the signature.
constexpr std::size_t kRbsrFixedPrefixBytes = 4 + 1 + 1 + 32 + 16 + 8 + 4;
/// A `NeedIds` message is chunked so one reply can never approach the budget.
constexpr std::size_t kRbsrNeedIdsPerMessage = 128;

void appendBe16Vec(std::vector<std::uint8_t>& out, std::uint16_t value) {
    out.push_back(static_cast<std::uint8_t>((value >> 8) & 0xff));
    out.push_back(static_cast<std::uint8_t>(value & 0xff));
}

void appendBe32Vec(std::vector<std::uint8_t>& out, std::uint32_t value) {
    out.push_back(static_cast<std::uint8_t>((value >> 24) & 0xff));
    out.push_back(static_cast<std::uint8_t>((value >> 16) & 0xff));
    out.push_back(static_cast<std::uint8_t>((value >> 8) & 0xff));
    out.push_back(static_cast<std::uint8_t>(value & 0xff));
}

void appendBe64Vec(std::vector<std::uint8_t>& out, std::uint64_t value) {
    for (int shift = 56; shift >= 0; shift -= 8) {
        out.push_back(static_cast<std::uint8_t>((value >> shift) & 0xff));
    }
}

std::uint16_t readBe16Span(std::span<const std::uint8_t> data, std::size_t offset) {
    return static_cast<std::uint16_t>((static_cast<std::uint16_t>(data[offset]) << 8) |
                                      static_cast<std::uint16_t>(data[offset + 1]));
}

std::uint32_t readBe32Span(std::span<const std::uint8_t> data, std::size_t offset) {
    return (static_cast<std::uint32_t>(data[offset]) << 24) |
           (static_cast<std::uint32_t>(data[offset + 1]) << 16) |
           (static_cast<std::uint32_t>(data[offset + 2]) << 8) |
           static_cast<std::uint32_t>(data[offset + 3]);
}

std::uint64_t readBe64Span(std::span<const std::uint8_t> data, std::size_t offset) {
    std::uint64_t value = 0;
    for (std::size_t i = 0; i < 8; ++i) {
        value = (value << 8) | static_cast<std::uint64_t>(data[offset + i]);
    }
    return value;
}

bool appendBoundedString(std::vector<std::uint8_t>& out, const std::string& value,
                         std::size_t max_bytes, std::string* error_out) {
    if (value.empty() || value.size() > max_bytes) {
        return failWith(*error_out, "reconciliation field has an out-of-range length");
    }
    appendBe16Vec(out, static_cast<std::uint16_t>(value.size()));
    out.insert(out.end(), value.begin(), value.end());
    return true;
}

bool appendBound(std::vector<std::uint8_t>& out, const RbsrKey& key, bool has,
                 std::string* error_out) {
    out.push_back(has ? 1 : 0);
    if (!has) {
        return true;
    }
    return appendBoundedString(out, key.hlc, kMaxHlcBytes, error_out) &&
           appendBoundedString(out, key.event_id, kMaxEventIdBytes, error_out);
}

bool takeBoundedString(std::span<const std::uint8_t> data, std::size_t& offset,
                       std::size_t max_bytes, std::string& out, std::string* error_out) {
    if (data.size() - offset < 2) {
        return failWith(*error_out, "reconciliation frame is truncated");
    }
    const std::uint16_t length = readBe16Span(data, offset);
    offset += 2;
    if (length == 0 || length > max_bytes || data.size() - offset < length) {
        return failWith(*error_out, "reconciliation frame declares an out-of-range length");
    }
    out.assign(reinterpret_cast<const char*>(data.data() + offset), length);
    offset += length;
    return true;
}

bool takeBound(std::span<const std::uint8_t> data, std::size_t& offset, RbsrKey& key, bool& has,
               std::string* error_out) {
    if (data.size() - offset < 1) {
        return failWith(*error_out, "reconciliation frame is truncated");
    }
    const std::uint8_t flag = data[offset];
    offset += 1;
    if (flag > 1) {
        return failWith(*error_out, "reconciliation frame carries an invalid bound flag");
    }
    has = flag == 1;
    if (!has) {
        return true;
    }
    return takeBoundedString(data, offset, kMaxHlcBytes, key.hlc, error_out) &&
           takeBoundedString(data, offset, kMaxEventIdBytes, key.event_id, error_out);
}

/// `SHA-256("KDR1-SIG" || topic_id_hex || frame-without-signature)`.
std::array<std::uint8_t, 32> rbsrDigest(const std::string& topic_id_hex,
                                        std::span<const std::uint8_t> body) {
    Sha256Hasher hasher;
    hasher.update(std::span<const std::uint8_t>(
        reinterpret_cast<const std::uint8_t*>(kRbsrSignatureDomain),
        sizeof(kRbsrSignatureDomain) - 1));
    hasher.update(std::span<const std::uint8_t>(
        reinterpret_cast<const std::uint8_t*>(topic_id_hex.data()), topic_id_hex.size()));
    hasher.update(body);
    std::array<std::uint8_t, 32> digest{};
    hasher.final(digest);
    return digest;
}

}  // namespace

// ------------------------------------------------------------- transport ----

std::unique_ptr<MessagingTransport> InMemoryMessagingBus::attachPeer(const std::string& peer_id) {
    if (online_.find(peer_id) == online_.end()) {
        online_.emplace(peer_id, true);
    }
    return std::make_unique<InMemoryPeerTransport>(*this, peer_id);
}

void InMemoryMessagingBus::setPeerOnline(const std::string& peer_id, bool online) {
    online_[peer_id] = online;
}

bool InMemoryMessagingBus::isPeerOnline(const std::string& peer_id) const {
    const auto found = online_.find(peer_id);
    return found != online_.end() && found->second;
}

bool InMemoryMessagingBus::publishFrom(const std::string& peer_id, const std::string& topic_hex,
                                       std::span<const std::uint8_t> wire_bytes,
                                       std::string& error_out) {
    if (!isPeerOnline(peer_id)) {
        return failWith(error_out, "peer " + peer_id + " is offline");
    }
    if (wire_bytes.size() > kMaxDeliveryMessageBytes) {
        return failWith(error_out, "wire message exceeds the 150 KiB Delivery budget");
    }
    captured_.push_back(CapturedWireMessage{peer_id, topic_hex,
                                            std::vector<std::uint8_t>(wire_bytes.begin(),
                                                                      wire_bytes.end())});
    pending_.push_back(PendingMessage{peer_id, topic_hex, captured_.back().wire_bytes});
    drain();
    return true;
}

void InMemoryMessagingBus::subscribeFrom(const std::string& peer_id, const std::string& topic_hex,
                                         MessagingTransport::MessageCallback callback) {
    subscriptions_.push_back(Subscription{peer_id, topic_hex, std::move(callback)});
}

void InMemoryMessagingBus::drain() {
    if (draining_) {
        return;
    }
    draining_ = true;
    while (!pending_.empty()) {
        PendingMessage message = std::move(pending_.front());
        pending_.pop_front();

        std::vector<Subscription> targets;
        for (const Subscription& subscription : subscriptions_) {
            if (subscription.peer_id == message.sender_peer_id) {
                continue;
            }
            if (subscription.topic_hex != message.topic_hex) {
                continue;
            }
            if (!isPeerOnline(subscription.peer_id)) {
                continue;
            }
            targets.push_back(subscription);
        }
        for (Subscription& subscription : targets) {
            subscription.callback(std::span<const std::uint8_t>(message.wire_bytes.data(),
                                                                message.wire_bytes.size()));
        }
    }
    draining_ = false;
}

// -------------------------------------------------------------- KDR1 codec --

bool encodeRbsrMessage(const DeviceIdentity& signer, const std::string& topic_id_hex,
                       const RbsrMessage& message, std::vector<std::uint8_t>& wire_out,
                       std::string* error_out) {
    wire_out.clear();
    std::string error;
    if (!isLowerHex64(topic_id_hex)) {
        return failPtr(error_out, "topic id must be 64 lowercase hex characters");
    }

    std::vector<std::uint8_t> frame;
    frame.reserve(kRbsrFixedPrefixBytes + 256);
    frame.insert(frame.end(), kRbsrMagic, kRbsrMagic + sizeof(kRbsrMagic));
    frame.push_back(kRbsrWireVersion);
    frame.push_back(static_cast<std::uint8_t>(message.type));
    const auto& sender = signer.ed25519PublicKey();
    frame.insert(frame.end(), sender.begin(), sender.end());
    // Replay protection fields, inside the signed bytes: a captured frame is
    // bound to one catch-up session, one wall-clock instant and one position in
    // this engine's outbound sequence.
    frame.insert(frame.end(), message.session_id.begin(), message.session_id.end());
    appendBe64Vec(frame, message.timestamp_ms);
    appendBe32Vec(frame, message.seq);

    switch (message.type) {
        case RbsrMessageType::RangeReq:
            if (!appendBound(frame, message.lower, message.has_lower, &error) ||
                !appendBound(frame, message.upper, message.has_upper, &error)) {
                return failPtr(error_out, error);
            }
            appendBe64Vec(frame, message.count);
            frame.insert(frame.end(), message.fp.begin(), message.fp.end());
            break;
        case RbsrMessageType::HaveKeys:
            if (!appendBound(frame, message.lower, message.has_lower, &error) ||
                !appendBound(frame, message.upper, message.has_upper, &error)) {
                return failPtr(error_out, error);
            }
            if (message.keys.size() > SealedEventStore::kRbsrLeafThreshold) {
                return failPtr(error_out, "reconciliation leaf key list is too long");
            }
            appendBe32Vec(frame, static_cast<std::uint32_t>(message.keys.size()));
            for (const RbsrKey& key : message.keys) {
                if (!appendBoundedString(frame, key.hlc, kMaxHlcBytes, &error) ||
                    !appendBoundedString(frame, key.event_id, kMaxEventIdBytes, &error)) {
                    return failPtr(error_out, error);
                }
            }
            break;
        case RbsrMessageType::NeedIds:
            if (message.event_ids.size() > kRbsrNeedIdsPerMessage) {
                return failPtr(error_out, "reconciliation id request is too long");
            }
            appendBe32Vec(frame, static_cast<std::uint32_t>(message.event_ids.size()));
            for (const std::string& event_id : message.event_ids) {
                if (!appendBoundedString(frame, event_id, kMaxEventIdBytes, &error)) {
                    return failPtr(error_out, error);
                }
            }
            break;
    }

    if (frame.size() + kRbsrSignatureBytes > kMaxDeliveryMessageBytes) {
        return failPtr(error_out, "reconciliation frame exceeds the 150 KiB Delivery budget");
    }

    const std::array<std::uint8_t, 32> digest =
        rbsrDigest(topic_id_hex, std::span<const std::uint8_t>(frame.data(), frame.size()));
    std::array<std::uint8_t, kRbsrSignatureBytes> signature{};
    if (!signer.signEd25519(digest, signature, &error)) {
        return failPtr(error_out, error);
    }
    frame.insert(frame.end(), signature.begin(), signature.end());

    wire_out = std::move(frame);
    return true;
}

bool decodeAndVerifyRbsrMessage(const std::string& expected_topic_id_hex,
                                const TrustedPeerSet& trusted_peers,
                                std::span<const std::uint8_t> wire, RbsrMessage& out,
                                std::string* error_out) {
    out = RbsrMessage{};
    std::string error;
    if (!isLowerHex64(expected_topic_id_hex)) {
        return failPtr(error_out, "expected topic id must be 64 lowercase hex characters");
    }
    if (wire.size() < kRbsrFixedPrefixBytes + kRbsrSignatureBytes ||
        wire.size() > kMaxDeliveryMessageBytes) {
        return failPtr(error_out, "reconciliation frame has the wrong length");
    }
    if (std::memcmp(wire.data(), kRbsrMagic, sizeof(kRbsrMagic)) != 0) {
        return failPtr(error_out, "reconciliation frame has the wrong magic");
    }
    if (wire[sizeof(kRbsrMagic)] != kRbsrWireVersion) {
        return failPtr(error_out, "unsupported reconciliation frame version");
    }
    const std::uint8_t subtype = wire[sizeof(kRbsrMagic) + 1];
    if (subtype < static_cast<std::uint8_t>(RbsrMessageType::RangeReq) ||
        subtype > static_cast<std::uint8_t>(RbsrMessageType::NeedIds)) {
        return failPtr(error_out, "reconciliation frame carries an unknown subtype");
    }
    out.type = static_cast<RbsrMessageType>(subtype);
    std::size_t header_offset = sizeof(kRbsrMagic) + 2;
    std::copy_n(wire.data() + header_offset, out.sender_ed25519_pub.size(),
                out.sender_ed25519_pub.begin());
    header_offset += out.sender_ed25519_pub.size();
    std::copy_n(wire.data() + header_offset, out.session_id.size(), out.session_id.begin());
    header_offset += out.session_id.size();
    out.timestamp_ms = readBe64Span(wire, header_offset);
    header_offset += 8;
    out.seq = readBe32Span(wire, header_offset);

    // A revoked device must not be able to steer reconciliation, so the check
    // is "currently active", not merely "in the roster".
    if (!trusted_peers.isCurrentlyActive(out.sender_ed25519_pub)) {
        return failPtr(error_out,
                       "reconciliation frame signer is not a currently active trusted peer");
    }

    const std::size_t signed_bytes = wire.size() - kRbsrSignatureBytes;
    std::array<std::uint8_t, kRbsrSignatureBytes> signature{};
    std::copy_n(wire.data() + signed_bytes, signature.size(), signature.begin());
    const std::array<std::uint8_t, 32> digest =
        rbsrDigest(expected_topic_id_hex, wire.subspan(0, signed_bytes));
    if (!DeviceIdentity::verifyEd25519(out.sender_ed25519_pub, digest, signature)) {
        return failPtr(error_out, "reconciliation frame signature does not verify");
    }

    const std::span<const std::uint8_t> body =
        wire.subspan(kRbsrFixedPrefixBytes, signed_bytes - kRbsrFixedPrefixBytes);
    std::size_t offset = 0;
    switch (out.type) {
        case RbsrMessageType::RangeReq:
            if (!takeBound(body, offset, out.lower, out.has_lower, &error) ||
                !takeBound(body, offset, out.upper, out.has_upper, &error)) {
                return failPtr(error_out, error);
            }
            if (body.size() - offset < 8 + out.fp.size()) {
                return failPtr(error_out, "reconciliation range request is truncated");
            }
            out.count = readBe64Span(body, offset);
            offset += 8;
            std::copy_n(body.data() + offset, out.fp.size(), out.fp.begin());
            offset += out.fp.size();
            break;
        case RbsrMessageType::HaveKeys: {
            if (!takeBound(body, offset, out.lower, out.has_lower, &error) ||
                !takeBound(body, offset, out.upper, out.has_upper, &error)) {
                return failPtr(error_out, error);
            }
            if (body.size() - offset < 4) {
                return failPtr(error_out, "reconciliation key list is truncated");
            }
            const std::uint32_t key_count = readBe32Span(body, offset);
            offset += 4;
            if (key_count > SealedEventStore::kRbsrLeafThreshold) {
                return failPtr(error_out, "reconciliation leaf key list is too long");
            }
            out.keys.reserve(key_count);
            for (std::uint32_t i = 0; i < key_count; ++i) {
                RbsrKey key;
                if (!takeBoundedString(body, offset, kMaxHlcBytes, key.hlc, &error) ||
                    !takeBoundedString(body, offset, kMaxEventIdBytes, key.event_id, &error)) {
                    return failPtr(error_out, error);
                }
                out.keys.push_back(std::move(key));
            }
            break;
        }
        case RbsrMessageType::NeedIds: {
            if (body.size() - offset < 4) {
                return failPtr(error_out, "reconciliation id request is truncated");
            }
            const std::uint32_t id_count = readBe32Span(body, offset);
            offset += 4;
            if (id_count > kRbsrNeedIdsPerMessage) {
                return failPtr(error_out, "reconciliation id request is too long");
            }
            out.event_ids.reserve(id_count);
            for (std::uint32_t i = 0; i < id_count; ++i) {
                std::string event_id;
                if (!takeBoundedString(body, offset, kMaxEventIdBytes, event_id, &error)) {
                    return failPtr(error_out, error);
                }
                out.event_ids.push_back(std::move(event_id));
            }
            break;
        }
    }
    if (offset != body.size()) {
        return failPtr(error_out, "reconciliation frame has trailing bytes");
    }
    return true;
}

// ------------------------------------------------------------ sync engine ----

SyncEngine::SyncEngine(const EngineSupervisor* supervisor, const DeviceIdentity& identity,
                       TrustedPeerSet& trusted_peers, EpochKeyring& keyring,
                       std::uint32_t active_epoch, std::string topic_id_hex,
                       SealedEventStore& store, StorageAdapter& storage,
                       MessagingTransport& transport)
    : supervisor_(supervisor),
      identity_(identity),
      trusted_peers_(trusted_peers),
      keyring_(keyring),
      active_epoch_(active_epoch),
      topic_id_hex_(std::move(topic_id_hex)),
      store_(store),
      storage_(storage),
      transport_(transport),
      alive_(std::make_shared<bool>(true)) {
    configured_ = isLowerHex64(topic_id_hex_);
    if (configured_) {
        attachSubscription();
    }
}

SyncEngine::~SyncEngine() {
    // Frames held for a retry are sealed wire bytes; wipe them rather than
    // leaving them in freed heap, then drop the only strong reference the
    // subscription guard can observe, so a frame still in flight for this
    // engine is ignored instead of dangling.
    for (PendingApply& entry : pending_apply_) {
        if (!entry.wire.empty()) {
            wipeBytes(entry.wire.data(), entry.wire.size());
        }
    }
    pending_apply_.clear();
    pending_apply_ids_.clear();
    pending_apply_bytes_ = 0;
    alive_.reset();
}

void SyncEngine::attachSubscription() {
    if (!configured_ || subscribed_) {
        return;
    }
    std::weak_ptr<bool> guard = alive_;
    SyncEngine* self = this;
    transport_.subscribe(topic_id_hex_, [guard, self](std::span<const std::uint8_t> wire) {
        if (guard.lock() == nullptr) {
            return;
        }
        if (wire.size() < kRbsrMagicBytes) {
            return;
        }
        SyncStats stats;
        std::string error;
        if (std::memcmp(wire.data(), kResendMagic, sizeof(kResendMagic)) == 0) {
            // Only the two stored frame types are ever re-sent this way.
            if (wire.size() < kResendHeaderBytes + kRbsrMagicBytes) {
                return;
            }
            wire = wire.subspan(kResendHeaderBytes);
            if (std::memcmp(wire.data(), "KDS1", 4) != 0 &&
                std::memcmp(wire.data(), "KDK1", 4) != 0) {
                return;
            }
        }
        const std::span<const std::uint8_t> magic = wire.subspan(0, kRbsrMagicBytes);
        if (std::memcmp(magic.data(), "KDS1", 4) == 0) {
            bool transient = false;
            if (!self->handleIncomingWireFrame(wire, &stats, error, &transient) && transient) {
                // The frame fully verified but the local engine could not apply
                // it. Keep the exact bytes for a retry: every peer re-send is
                // byte-identical and would be dropped by the receive-side dedup
                // caches for as long as the processes live.
                SignedSealedEvent signed_ev;
                std::string parse_error;
                if (parseSignedEventWire(wire, signed_ev, &parse_error)) {
                    self->enqueuePendingApply(signed_ev.event_id, wire);
                }
            }
            return;
        }
        if (std::memcmp(magic.data(), "KDR1", 4) == 0) {
            self->handleIncomingRbsrFrame(wire, &stats, error);
            return;
        }
        if (std::memcmp(magic.data(), "KDK1", 4) == 0) {
            self->handleIncomingKeyUpdateFrame(wire, &stats, error);
            return;
        }
        if (std::memcmp(magic.data(), "KDB1", 4) == 0) {
            self->handleIncomingBackupPointerFrame(wire, &stats, error);
        }
        // Anything else on this topic is not ours; it is dropped silently
        // rather than mistaken for a frame we failed to verify.
    });
    subscribed_ = true;
}

bool SyncEngine::sealAndSignEventJson(const std::string& event_id, const std::string& hlc,
                                      const std::string& event_json,
                                      SignedSealedEvent& signed_out,
                                      std::vector<std::uint8_t>& wire_out, bool* offloaded_out,
                                      std::string& error_out) {
    if (offloaded_out != nullptr) {
        *offloaded_out = false;
    }
    signed_out = SignedSealedEvent{};
    wire_out.clear();
    if (!configured_) {
        return failWith(error_out, "sync engine topic id must be 64 lowercase hex characters");
    }
    if (event_id.empty() || event_id.size() > kMaxEventIdBytes) {
        return failWith(error_out, "event id must be 1..128 bytes");
    }
    if (hlc.empty() || hlc.size() > kMaxHlcBytes) {
        return failWith(error_out, "hlc must be 1..128 bytes");
    }
    if (event_json.empty()) {
        return failWith(error_out, "event JSON must not be empty");
    }
    if (event_json.size() > kMaxEventPlaintextBytes) {
        return failWith(error_out, "event JSON exceeds the maximum sync payload size");
    }

    const EpochKey* epoch_key = keyring_.find(active_epoch_);
    if (epoch_key == nullptr) {
        return failWith(error_out, "this device does not hold the active epoch key");
    }
    SubKey sync_subkey;
    if (!deriveSyncSubKey(*epoch_key, sync_subkey, &error_out)) {
        return false;
    }

    // `inner_json` is the plaintext that actually goes on the wire; it is
    // wiped by its guard on every exit path below.
    std::string inner_json;
    WipedString inner_guard(inner_json);
    bool offloaded = false;

    if (event_json.size() > kInlinePlaintextThresholdBytes) {
        std::vector<std::string> chunk_cids;
        const std::size_t total = event_json.size();
        std::size_t index = 0;
        for (std::size_t offset = 0; offset < total;
             offset += kOffloadChunkPlaintextBytes, ++index) {
            if (index >= kMaxOffloadChunks) {
                return failWith(error_out, "offloaded event needs too many Storage chunks");
            }
            const std::size_t length = std::min(kOffloadChunkPlaintextBytes, total - offset);
            const std::span<const std::uint8_t> chunk(
                reinterpret_cast<const std::uint8_t*>(event_json.data()) + offset, length);
            const std::string aad = "kindesk:sync:blob:" + topic_id_hex_ + ":" + event_id + ":" +
                                    std::to_string(index);
            std::vector<std::uint8_t> sealed_chunk;
            if (!sealEnvelope(sync_subkey, EnvelopeKind::BackupChunk, chunk,
                              kOffloadChunkPlaintextBytes, aad, sealed_chunk, &error_out)) {
                return false;
            }
            std::string cid;
            if (!storage_.putBlob(sealed_chunk, cid, error_out)) {
                return false;
            }
            chunk_cids.push_back(std::move(cid));
        }

        inner_json.reserve(256 + chunk_cids.size() * 220);
        inner_json += "{\"__kds_blob_pointer__\":true,\"event_id\":\"";
        appendJsonEscaped(inner_json, event_id);
        inner_json += "\",\"hlc\":\"";
        appendJsonEscaped(inner_json, hlc);
        inner_json += "\",\"sha256\":\"";
        inner_json += sha256Hex(asBytes(event_json));
        inner_json += "\",\"size\":" + std::to_string(total) + ",\"chunk_cids\":[";
        for (std::size_t i = 0; i < chunk_cids.size(); ++i) {
            if (i > 0) {
                inner_json += ',';
            }
            inner_json += '"';
            inner_json += chunk_cids[i];
            inner_json += '"';
        }
        inner_json += "]}";
        offloaded = true;
    } else {
        inner_json = event_json;
    }

    std::vector<std::uint8_t> sealed;
    const std::string event_aad =
        "kindesk:sync:event:" + topic_id_hex_ + ":" + event_id + ":" + hlc;
    if (!sealEnvelope(sync_subkey, EnvelopeKind::SyncEvent, asBytes(inner_json),
                      paddedBucket(inner_json.size()), event_aad, sealed, &error_out)) {
        return false;
    }
    if (!encodeSignedEvent(identity_, topic_id_hex_, event_id, hlc, sealed, wire_out,
                           &error_out)) {
        wire_out.clear();
        return false;
    }
    if (wire_out.size() > kMaxDeliveryMessageBytes) {
        wire_out.clear();
        return failWith(error_out, "sealed sync frame exceeds the 150 KiB Delivery budget");
    }
    if (!parseSignedEventWire(wire_out, signed_out, &error_out)) {
        wire_out.clear();
        return false;
    }
    if (offloaded_out != nullptr) {
        *offloaded_out = offloaded;
    }
    return true;
}

bool SyncEngine::verifyAndOpenWireFrame(std::span<const std::uint8_t> wire,
                                        SignedSealedEvent& signed_out,
                                        SecretBytes& event_json_out, std::string& error_out) {
    signed_out = SignedSealedEvent{};
    event_json_out.clear();
    if (!configured_) {
        return failWith(error_out, "sync engine topic id must be 64 lowercase hex characters");
    }
    if (!decodeAndVerifySignedEvent(topic_id_hex_, trusted_peers_, wire, signed_out,
                                    &error_out)) {
        return false;
    }
    return openVerifiedFrame(signed_out, event_json_out, error_out);
}

bool SyncEngine::openVerifiedFrame(const SignedSealedEvent& signed_out,
                                   SecretBytes& event_json_out, std::string& error_out,
                                   bool* transient_out) const {
    event_json_out.clear();
    if (transient_out != nullptr) {
        *transient_out = false;
    }
    if (signed_out.epoch < store_.minAllowedEpoch()) {
        return failWith(error_out, "frame epoch is below this device's minimum allowed epoch");
    }
    const EpochKey* epoch_key = keyring_.find(signed_out.epoch);
    if (epoch_key == nullptr) {
        return failWith(error_out, "this device does not hold the epoch key for this frame");
    }
    SubKey sync_subkey;
    if (!deriveSyncSubKey(*epoch_key, sync_subkey, &error_out)) {
        return false;
    }

    const std::string event_aad = "kindesk:sync:event:" + topic_id_hex_ + ":" +
                                  signed_out.event_id + ":" + signed_out.hlc;
    SecretBytes inner;
    if (!unsealEnvelope(sync_subkey, EnvelopeKind::SyncEvent, signed_out.sealed_envelope,
                        event_aad, inner, &error_out)) {
        return false;
    }

    std::string inner_text;
    WipedString inner_guard(inner_text);
    inner_text.assign(reinterpret_cast<const char*>(inner.data()), inner.size());
    inner.clear();

    JsonValue root;
    WipedJson root_guard(root);
    {
        JsonParser parser(inner_text);
        if (!parser.parse(root, error_out)) {
            return false;
        }
    }

    if (!isTrueMember(root, "__kds_blob_pointer__")) {
        if (!verifyEventMetadata(root, signed_out, error_out)) {
            return false;
        }
        event_json_out.assign(asBytes(inner_text));
        return true;
    }

    std::string pointer_event_id;
    std::string pointer_hlc;
    std::string pointer_sha256;
    std::size_t pointer_size = 0;
    if (!jsonString(root, "event_id", &pointer_event_id) ||
        !jsonString(root, "hlc", &pointer_hlc) ||
        !jsonString(root, "sha256", &pointer_sha256) ||
        !jsonSize(root, "size", &pointer_size)) {
        return failWith(error_out, "blob pointer event is malformed");
    }
    if (pointer_event_id != signed_out.event_id || pointer_hlc != signed_out.hlc) {
        return failWith(error_out, "blob pointer metadata does not match the signed frame");
    }
    if (pointer_size == 0 || pointer_size > kMaxEventPlaintextBytes) {
        return failWith(error_out, "blob pointer declares an unusable payload size");
    }
    const JsonValue* chunk_cids = findMember(root, "chunk_cids");
    if (chunk_cids == nullptr || chunk_cids->type != JsonValue::Type::Array ||
        chunk_cids->items.empty() || chunk_cids->items.size() > kMaxOffloadChunks) {
        return failWith(error_out, "blob pointer chunk list is malformed");
    }
    const std::size_t expected_chunks =
        (pointer_size + kOffloadChunkPlaintextBytes - 1) / kOffloadChunkPlaintextBytes;
    if (chunk_cids->items.size() != expected_chunks) {
        return failWith(error_out, "blob pointer chunk count does not match its size");
    }

    // Fetch EVERY chunk before failing: when the first chunk misses, the
    // exchange records its CID as wanted so the LAN worker can ask for it; if
    // we stopped at chunk 0 an N-chunk event would need N retries, one chunk
    // each. Every getBlob attempt happens outside any lock the engine holds.
    std::vector<std::vector<std::uint8_t>> chunks(chunk_cids->items.size());
    const auto wipe_chunks = [&chunks]() {
        for (std::vector<std::uint8_t>& chunk : chunks) {
            if (!chunk.empty()) {
                wipeBytes(chunk.data(), chunk.size());
                chunk.clear();
            }
        }
    };
    bool any_failed = false;
    bool any_transient = false;
    bool any_permanent = false;
    std::string first_chunk_error;
    for (std::size_t index = 0; index < chunk_cids->items.size(); ++index) {
        const JsonValue& item = chunk_cids->items[index];
        if (item.type != JsonValue::Type::String || !isValidStorageLocator(item.text)) {
            wipe_chunks();
            return failWith(error_out, "blob pointer names an invalid chunk CID");
        }
        std::string chunk_error;
        if (!storage_.getBlob(item.text, chunks[index], chunk_error)) {
            any_failed = true;
            if (isBlobPendingError(chunk_error)) {
                any_transient = true;
            } else {
                any_permanent = true;
            }
            if (first_chunk_error.empty()) {
                first_chunk_error = chunk_error;
            }
            chunks[index].clear();
        }
    }
    if (any_failed) {
        wipe_chunks();
        error_out = first_chunk_error.empty() ? std::string("offloaded chunk fetch failed")
                                              : first_chunk_error;
        if (transient_out != nullptr) {
            *transient_out = any_transient && !any_permanent;
        }
        return false;
    }

    std::vector<std::uint8_t> assembled;
    assembled.reserve(pointer_size);
    for (std::size_t index = 0; index < chunk_cids->items.size(); ++index) {
        const std::vector<std::uint8_t>& blob = chunks[index];
        const std::string chunk_aad = "kindesk:sync:blob:" + topic_id_hex_ + ":" +
                                      signed_out.event_id + ":" + std::to_string(index);
        SecretBytes chunk_plaintext;
        if (!unsealEnvelope(sync_subkey, EnvelopeKind::BackupChunk, blob, chunk_aad,
                            chunk_plaintext, &error_out)) {
            wipe_chunks();
            wipeBytes(assembled.data(), assembled.size());
            return false;
        }
        if (assembled.size() + chunk_plaintext.size() > pointer_size) {
            wipe_chunks();
            wipeBytes(assembled.data(), assembled.size());
            return failWith(error_out, "offloaded chunks exceed the declared payload size");
        }
        assembled.insert(assembled.end(), chunk_plaintext.data(),
                         chunk_plaintext.data() + chunk_plaintext.size());
    }
    wipe_chunks();
    if (assembled.size() != pointer_size) {
        wipeBytes(assembled.data(), assembled.size());
        return failWith(error_out, "offloaded chunks are shorter than the declared payload size");
    }
    const std::string digest =
        sha256Hex(std::span<const std::uint8_t>(assembled.data(), assembled.size()));
    if (digest != pointer_sha256) {
        wipeBytes(assembled.data(), assembled.size());
        return failWith(error_out, "offloaded payload digest does not match the pointer");
    }

    std::string reassembled;
    WipedString reassembled_guard(reassembled);
    reassembled.assign(reinterpret_cast<const char*>(assembled.data()), assembled.size());
    wipeBytes(assembled.data(), assembled.size());

    JsonValue event_root;
    WipedJson event_root_guard(event_root);
    {
        JsonParser parser(reassembled);
        if (!parser.parse(event_root, error_out)) {
            return false;
        }
    }
    if (!verifyEventMetadata(event_root, signed_out, error_out)) {
        return false;
    }
    event_json_out.assign(asBytes(reassembled));
    return true;
}

bool SyncEngine::pullAndBroadcastLocalChanges(SyncStats& stats_out, std::string& error_out) {
    last_error_.clear();
    if (!configured_) {
        return failWith(error_out, "sync engine topic id must be 64 lowercase hex characters");
    }
    if (supervisor_ == nullptr) {
        return failWith(error_out, "sync engine has no engine supervisor");
    }

    bool saw_hard_delete = false;
    std::int64_t cursor = store_.lastPulledSeq();

    while (true) {
        std::string page;
        WipedString page_guard(page);
        JsonValue root;
        WipedJson root_guard(root);
        if (!supervisor_->pullSyncEventsJson(cursor, 500, page, error_out)) {
            return false;
        }
        {
            JsonParser parser(page);
            if (!parser.parse(root, error_out)) {
                return false;
            }
        }
        const JsonValue* events = findMember(root, "events");
        if (events == nullptr || events->type != JsonValue::Type::Array) {
            return failWith(error_out, "sync page has no events array");
        }

        for (const JsonValue& item : events->items) {
            std::string event_id;
            std::string hlc;
            std::string kind;
            std::string origin_device;
            std::string created_at;
            const JsonValue* payload = nullptr;
            // A structurally invalid row is a permanent error: it can never be
            // sealed, so the cursor advances past it and the pass continues
            // instead of stalling the outgoing queue forever.
            if (item.type != JsonValue::Type::Object || !jsonString(item, "event_id", &event_id) ||
                !jsonString(item, "hlc", &hlc) || !jsonString(item, "kind", &kind) ||
                !jsonString(item, "origin_device", &origin_device) ||
                !jsonString(item, "created_at", &created_at)) {
                ++stats_out.rejected;
                last_error_ = "sync page holds a structurally invalid event";
                continue;
            }
            // `payload` arrives as the engine's canonical JSON text; it is
            // embedded verbatim so the bytes the engine wrote are the bytes the
            // peer folds.
            payload = findMember(item, "payload");
            if (payload == nullptr || payload->type != JsonValue::Type::String) {
                ++stats_out.rejected;
                last_error_ = "sync page event " + event_id +
                              " payload must be canonical JSON text";
                continue;
            }

            ++stats_out.pulled;
            if (kind == "hard_delete") {
                saw_hard_delete = true;
            }
            if (store_.hasEventId(event_id)) {
                ++stats_out.skipped;
                continue;
            }

            std::string canonical;
            WipedString canonical_guard(canonical);
            canonical.reserve(canonicalEventBytes(event_id, hlc, kind, origin_device,
                                                 payload->text, created_at));
            canonical.append(kCanonicalEventPrefix);
            appendJsonEscaped(canonical, event_id);
            canonical.append(kCanonicalHlcInfix);
            appendJsonEscaped(canonical, hlc);
            canonical.append(kCanonicalKindInfix);
            appendJsonEscaped(canonical, kind);
            canonical.append(kCanonicalOriginInfix);
            appendJsonEscaped(canonical, origin_device);
            canonical.append(kCanonicalPayloadInfix);
            appendJsonEscaped(canonical, payload->text);
            canonical.append(kCanonicalCreatedInfix);
            appendJsonEscaped(canonical, created_at);
            canonical.append(kCanonicalEventSuffix);

            SignedSealedEvent signed_ev;
            std::vector<std::uint8_t> wire;
            bool offloaded = false;
            std::string seal_error;
            if (!sealAndSignEventJson(event_id, hlc, canonical, signed_ev, wire, &offloaded,
                                      seal_error)) {
                // One unsealable event (for example one over the 7 MiB cap) must
                // never stall the outgoing queue: the cursor still advances past
                // it, and the failure is recorded for the caller.
                ++stats_out.rejected;
                last_error_ = "event " + event_id + " could not be sealed: " + seal_error;
                continue;
            }
            if (offloaded) {
                ++stats_out.offloaded_blobs;
            }
            std::string put_error;
            if (!store_.put(signed_ev, &put_error)) {
                // A failed index write is transient (disk, I/O, permissions):
                // the cursor must NOT advance, so this event is pulled again on
                // the next pass instead of being silently dropped.
                error_out = "event " + event_id + " could not be indexed: " + put_error;
                last_error_ = error_out;
                return false;
            }
            std::string publish_error;
            if (transport_.publish(topic_id_hex_, wire, publish_error)) {
                ++stats_out.broadcast;
            }
            // A publish that fails (an offline peer, a transient Delivery error)
            // is not an error: the sealed frame stays in the index and RBSR
            // catch-up delivers it on reconnect.
        }

        const std::int64_t previous_cursor = cursor;
        std::size_t last_seq = 0;
        jsonSize(root, "last_seq", &last_seq);
        const std::int64_t next_cursor = static_cast<std::int64_t>(last_seq);
        if (next_cursor > cursor) {
            cursor = next_cursor;
        }
        if (!isTrueMember(root, "has_more") || cursor <= previous_cursor) {
            break;
        }
    }

    if (!store_.setLastPulledSeq(cursor, &error_out)) {
        return false;
    }
    if (saw_hard_delete) {
        std::size_t removed = 0;
        if (!compactStoreWithEngine(&removed, error_out)) {
            return false;
        }
        stats_out.compacted += removed;
    }
    return true;
}

bool SyncEngine::handleIncomingWireFrame(std::span<const std::uint8_t> wire, SyncStats* stats_out,
                                         std::string& error_out, bool* transient_out) {
    if (transient_out != nullptr) {
        *transient_out = false;
    }
    if (!configured_) {
        return failWith(error_out, "sync engine topic id must be 64 lowercase hex characters");
    }
    // Trust first, payload second: a duplicate or purged frame must cost one
    // signature verification and nothing else — no AES-GCM work, and above all
    // no Storage blob fetch.
    SignedSealedEvent signed_ev;
    if (!decodeAndVerifySignedEvent(topic_id_hex_, trusted_peers_, wire, signed_ev, &error_out)) {
        if (stats_out != nullptr) {
            ++stats_out->rejected;
        }
        return false;
    }
    // A valid signed frame at an epoch at or above the target of a stored
    // outbound `KDK1` proves the peer adopted the rotation, so the persisted
    // catch-up frame can be retired.
    {
        const std::string sender_device_id =
            sha256Hex(std::span<const std::uint8_t>(signed_ev.signer_ed25519_pub.data(),
                                                     signed_ev.signer_ed25519_pub.size()))
                .substr(0, 16);
        if (const std::vector<std::uint8_t>* stored_kdk =
                store_.findKeyUpdate(sender_device_id)) {
            KeyUpdateFrame parsed;
            std::string parse_error;
            if (parseKeyUpdateFrameWire(*stored_kdk, parsed, &parse_error) &&
                signed_ev.epoch >= parsed.target_epoch) {
                store_.removeKeyUpdate(sender_device_id, nullptr);
            }
        }
    }
    if (stats_out != nullptr) {
        ++stats_out->received;
    }
    if (store_.hasEventId(signed_ev.event_id) || store_.isPurged(signed_ev.event_id)) {
        if (stats_out != nullptr) {
            ++stats_out->skipped;
        }
        return true;
    }

    SecretBytes opened;
    bool open_transient = false;
    if (!openVerifiedFrame(signed_ev, opened, error_out, &open_transient)) {
        if (stats_out != nullptr) {
            ++stats_out->rejected;
        }
        if (open_transient && transient_out != nullptr) {
            *transient_out = true;
        }
        return false;
    }

    bool hard_delete = false;
    {
        std::string opened_text;
        WipedString opened_guard(opened_text);
        opened_text.assign(reinterpret_cast<const char*>(opened.data()), opened.size());
        JsonValue root;
        WipedJson root_guard(root);
        JsonParser parser(opened_text);
        std::string parse_error;
        if (parser.parse(root, parse_error)) {
            std::string kind;
            hard_delete = jsonString(root, "kind", &kind) && kind == "hard_delete";
        }
    }

    if (apply_hook_ || supervisor_ != nullptr) {
        std::string body;
        WipedString body_guard(body);
        body.reserve(kApplyBodyPrefix.size() + opened.size() + kApplyBodySuffix.size());
        body.append(kApplyBodyPrefix);
        body.append(reinterpret_cast<const char*>(opened.data()), opened.size());
        body.append(kApplyBodySuffix);
        std::string response;
        const bool delivered = applyEventJson(body, response, error_out);
        WipedString response_guard(response);
        if (!delivered) {
            // The engine never answered: transient, so a later pass may retry.
            if (transient_out != nullptr) {
                *transient_out = true;
            }
            if (stats_out != nullptr) {
                ++stats_out->rejected;
            }
            return false;
        }

        JsonValue reply;
        WipedJson reply_guard(reply);
        std::string parse_error;
        if (!JsonParser(response).parse(reply, parse_error)) {
            error_out = "sync apply response is not valid JSON";
            if (transient_out != nullptr) {
                *transient_out = true;
            }
            if (stats_out != nullptr) {
                ++stats_out->rejected;
            }
            return false;
        }

        // The engine reports a per-event outcome map. The batch counters alone
        // are not enough: an unrelated deferred orphan sitting in the engine's
        // queue would otherwise make this frame look "deferred" and get indexed,
        // so a hard-deleted event could be resurrected and re-broadcast.
        const JsonValue* outcomes = findMember(reply, "outcomes");
        if (outcomes == nullptr || outcomes->type != JsonValue::Type::Object) {
            error_out = "sync apply response carries no per-event outcomes";
            if (transient_out != nullptr) {
                *transient_out = true;
            }
            if (stats_out != nullptr) {
                ++stats_out->rejected;
            }
            return false;
        }
        const JsonValue* entry = findMember(*outcomes, signed_ev.event_id);
        if (entry == nullptr || entry->type != JsonValue::Type::String) {
            error_out = "engine reported no outcome for the event";
            if (transient_out != nullptr) {
                *transient_out = true;
            }
            if (stats_out != nullptr) {
                ++stats_out->rejected;
            }
            return false;
        }
        const std::string& outcome = entry->text;

        if (outcome == "applied" || outcome == "deferred") {
            if (stats_out != nullptr) {
                ++stats_out->applied;
            }
        } else if (outcome == "rejected") {
            // A transient rejection (a full deferred queue, say) must stay
            // retryable, so the frame is deliberately NOT indexed here.
            error_out = "engine rejected the event";
            if (transient_out != nullptr) {
                *transient_out = true;
            }
            if (stats_out != nullptr) {
                ++stats_out->rejected;
            }
            return false;
        } else if (outcome == "skipped") {
            // The engine already holds — or has hard-deleted — this event and
            // nothing changed. Indexing it would let a stale peer resurrect a
            // hard-deleted frame and spread it again through RBSR.
            std::string purge_error;
            if (!store_.markPurged(signed_ev.event_id, &purge_error)) {
                error_out = purge_error;
                return false;
            }
            if (stats_out != nullptr) {
                ++stats_out->skipped;
            }
            return true;
        } else {
            error_out = "engine reported an unknown outcome for the event";
            if (stats_out != nullptr) {
                ++stats_out->rejected;
            }
            return false;
        }
    }

    if (!store_.put(signed_ev, &error_out)) {
        return false;
    }
    if (hard_delete) {
        std::size_t removed = 0;
        if (!compactStoreWithEngine(&removed, error_out)) {
            return false;
        }
        if (stats_out != nullptr) {
            stats_out->compacted += removed;
        }
    }
    return true;
}

void SyncEngine::enqueuePendingApply(const std::string& event_id,
                                     std::span<const std::uint8_t> wire) {
    if (event_id.empty() || wire.empty()) {
        return;
    }
    if (pending_apply_ids_.count(event_id) != 0) {
        // The same event is held once; a later duplicate replaces nothing.
        return;
    }
    if (wire.size() > pending_apply_max_bytes_) {
        // A single frame larger than the byte cap can never be held.
        return;
    }
    // Make room for the new frame by wiping the oldest entries first.
    while (!pending_apply_.empty() &&
           (pending_apply_.size() >= pending_apply_max_frames_ ||
            pending_apply_bytes_ + wire.size() > pending_apply_max_bytes_)) {
        dropOldestPendingApply();
    }
    PendingApply entry;
    entry.event_id = event_id;
    entry.wire.assign(wire.begin(), wire.end());
    pending_apply_bytes_ += entry.wire.size();
    pending_apply_ids_.insert(event_id);
    pending_apply_.push_back(std::move(entry));
    // A fresh frame makes the next retry pass eligible immediately, so a frame
    // that arrived while the engine was down is retried on the next tick rather
    // than waiting out the pacing interval.
    pending_apply_ready_ = true;
}

void SyncEngine::removeOldestPendingApply() {
    if (pending_apply_.empty()) {
        return;
    }
    PendingApply entry = std::move(pending_apply_.front());
    pending_apply_.pop_front();
    pending_apply_ids_.erase(entry.event_id);
    pending_apply_bytes_ = entry.wire.size() <= pending_apply_bytes_
                               ? pending_apply_bytes_ - entry.wire.size()
                               : 0;
    if (!entry.wire.empty()) {
        wipeBytes(entry.wire.data(), entry.wire.size());
    }
}

void SyncEngine::dropOldestPendingApply() {
    removeOldestPendingApply();
    ++pending_apply_dropped_;
}

std::uint64_t SyncEngine::currentSteadyMs() const {
    if (steady_now_ms_fn_) {
        return steady_now_ms_fn_();
    }
    return steadyClockMs();
}

bool SyncEngine::applyEventJson(const std::string& body, std::string& response_out,
                                std::string& error_out) {
    if (apply_hook_) {
        return apply_hook_(body, response_out, error_out);
    }
    return supervisor_->applySyncEventsJson(body, response_out, error_out);
}

std::vector<std::vector<std::uint8_t>> SyncEngine::takePendingApplyFrames() {
    std::vector<std::vector<std::uint8_t>> frames;
    frames.reserve(pending_apply_.size());
    for (PendingApply& entry : pending_apply_) {
        frames.push_back(std::move(entry.wire));
    }
    pending_apply_.clear();
    pending_apply_ids_.clear();
    pending_apply_bytes_ = 0;
    return frames;
}

void SyncEngine::restorePendingApplyFrames(std::vector<std::vector<std::uint8_t>> frames) {
    for (std::vector<std::uint8_t>& wire : frames) {
        SignedSealedEvent signed_ev;
        std::string parse_error;
        if (parseSignedEventWire(wire, signed_ev, &parse_error)) {
            enqueuePendingApply(signed_ev.event_id, wire);
        }
        if (!wire.empty()) {
            wipeBytes(wire.data(), wire.size());
        }
    }
}

std::size_t SyncEngine::retryPendingApplies(SyncStats& stats_out, std::string& error_out) {
    error_out.clear();
    if (pending_apply_.empty()) {
        return 0;
    }
    const std::uint64_t now = currentSteadyMs();
    bool any_blob_waiting = false;
    for (const PendingApply& entry : pending_apply_) {
        if (entry.waiting_for_blobs) {
            any_blob_waiting = true;
            break;
        }
    }
    if (!pending_apply_ready_ && !any_blob_waiting &&
        now < last_pending_apply_ms_ + kPendingApplyRetryIntervalMs) {
        return 0;
    }
    pending_apply_ready_ = false;
    last_pending_apply_ms_ = now;

    std::size_t applied = 0;
    std::deque<PendingApply> kept;
    bool stop_pass = false;
    while (!pending_apply_.empty()) {
        PendingApply entry = std::move(pending_apply_.front());
        pending_apply_.pop_front();
        if (stop_pass) {
            kept.push_back(std::move(entry));
            continue;
        }
        bool transient = false;
        std::string frame_error;
        const bool handled =
            handleIncomingWireFrame(entry.wire, &stats_out, frame_error, &transient);
        if (handled) {
            ++applied;
            pending_apply_ids_.erase(entry.event_id);
            pending_apply_bytes_ = entry.wire.size() <= pending_apply_bytes_
                                       ? pending_apply_bytes_ - entry.wire.size()
                                       : 0;
            if (!entry.wire.empty()) {
                wipeBytes(entry.wire.data(), entry.wire.size());
            }
            continue;
        }
        if (transient) {
            if (isBlobPendingError(frame_error)) {
                // Blobs are still arriving over the LAN. Keep this event and
                // keep walking so a large record waiting for chunks never
                // holds up a later event behind it.
                entry.waiting_for_blobs = true;
                kept.push_back(std::move(entry));
                continue;
            }
            // The engine is still down: keep this frame and stop the pass so a
            // whole queue is not hammered against a failing engine.
            entry.waiting_for_blobs = false;
            error_out = frame_error;
            kept.push_back(std::move(entry));
            stop_pass = true;
            continue;
        }
        // Permanent failure (revoked sender, tampered frame): the frame can
        // never apply, so drop it and keep walking.
        pending_apply_ids_.erase(entry.event_id);
        pending_apply_bytes_ = entry.wire.size() <= pending_apply_bytes_
                                   ? pending_apply_bytes_ - entry.wire.size()
                                   : 0;
        if (!entry.wire.empty()) {
            wipeBytes(entry.wire.data(), entry.wire.size());
        }
    }
    pending_apply_ = std::move(kept);
    return applied;
}

bool SyncEngine::compactStoreWithEngine(std::size_t* removed_out, std::string& error_out) {
    if (removed_out != nullptr) {
        *removed_out = 0;
    }
    if (supervisor_ == nullptr) {
        return failWith(error_out, "sync engine has no engine supervisor");
    }

    std::unordered_set<std::string> live_ids;
    std::int64_t cursor = 0;
    while (true) {
        std::string page;
        WipedString page_guard(page);
        JsonValue root;
        WipedJson root_guard(root);
        // IDs only: a compaction pass never needs a payload, and a page of ids
        // can never approach the 16 MiB response cap.
        if (!supervisor_->pullSyncEventIdsJson(cursor, 5000, page, error_out)) {
            return false;
        }
        {
            JsonParser parser(page);
            if (!parser.parse(root, error_out)) {
                return false;
            }
        }
        const JsonValue* event_ids = findMember(root, "event_ids");
        if (event_ids == nullptr || event_ids->type != JsonValue::Type::Array) {
            return failWith(error_out, "sync event-id page has no event_ids array");
        }
        for (const JsonValue& item : event_ids->items) {
            if (item.type == JsonValue::Type::String && !item.text.empty() &&
                item.text.size() <= kMaxEventIdBytes) {
                live_ids.insert(item.text);
            }
        }
        std::size_t last_seq = 0;
        jsonSize(root, "last_seq", &last_seq);
        const std::int64_t next_cursor = static_cast<std::int64_t>(last_seq);
        if (!isTrueMember(root, "has_more")) {
            break;
        }
        if (next_cursor <= cursor) {
            // A page that claims more rows but cannot advance its cursor would
            // loop forever — and compacting on a truncated live-id set would
            // purge events the engine still holds. Fail closed instead.
            return failWith(error_out, "sync event-id page did not advance its cursor");
        }
        cursor = next_cursor;
    }

    std::string compact_error;
    const std::size_t removed = store_.compactRetainingEventIds(live_ids, &compact_error);
    if (!compact_error.empty()) {
        error_out = compact_error;
        return false;
    }
    if (removed_out != nullptr) {
        *removed_out = removed;
    }
    return true;
}

bool SyncEngine::reconcileWithPeer(SyncEngine& peer, SyncStats& local_stats,
                                   SyncStats& peer_stats, std::string& error_out) {
    if (!configured_ || !peer.configured_) {
        return failWith(error_out, "both sync engines must be configured to reconcile");
    }
    const SealedEventStore::RbsrDiff diff = SealedEventStore::reconcileStores(store_, peer.store_);

    const auto byCausalOrder = [](const SignedSealedEvent& lhs, const SignedSealedEvent& rhs) {
        if (lhs.hlc != rhs.hlc) {
            return lhs.hlc < rhs.hlc;
        }
        return lhs.event_id < rhs.event_id;
    };

    // Copy the frames out before applying anything: `handleIncomingWireFrame`
    // mutates the very index these pointers refer into.
    std::vector<SignedSealedEvent> inbound;
    inbound.reserve(diff.missing_on_a.size());
    for (const std::string& event_id : diff.missing_on_a) {
        const SignedSealedEvent* ev = peer.store_.findByEventId(event_id);
        if (ev != nullptr) {
            inbound.push_back(*ev);
        }
    }
    std::sort(inbound.begin(), inbound.end(), byCausalOrder);

    std::vector<SignedSealedEvent> outbound;
    outbound.reserve(diff.missing_on_b.size());
    for (const std::string& event_id : diff.missing_on_b) {
        const SignedSealedEvent* ev = store_.findByEventId(event_id);
        if (ev != nullptr) {
            outbound.push_back(*ev);
        }
    }
    std::sort(outbound.begin(), outbound.end(), byCausalOrder);

    // A single frame that fails verification, decryption or apply must never
    // abort the batch: it is counted and the remaining frames still move.
    for (const SignedSealedEvent& ev : inbound) {
        std::vector<std::uint8_t> wire;
        std::string frame_error;
        if (!buildSignedEventWire(ev, wire, &frame_error)) {
            ++local_stats.rejected;
            last_error_ = frame_error;
            continue;
        }
        if (!handleIncomingWireFrame(wire, &local_stats, frame_error)) {
            last_error_ = frame_error;
        }
    }
    for (const SignedSealedEvent& ev : outbound) {
        std::vector<std::uint8_t> wire;
        std::string frame_error;
        if (!buildSignedEventWire(ev, wire, &frame_error)) {
            ++peer_stats.rejected;
            last_error_ = frame_error;
            continue;
        }
        if (!peer.handleIncomingWireFrame(wire, &peer_stats, frame_error)) {
            last_error_ = frame_error;
        }
    }
    return true;
}

bool SyncEngine::rotateActiveEpoch(EpochKey new_key,
                                   const std::array<std::uint8_t, 32>* revoked_ed25519_pub,
                                   std::string& error_out) {
    // All-or-nothing: every precondition is checked before the keyring, the
    // active epoch or the trusted set is touched, so a rejected rotation can
    // never leave this device at the new epoch with a revocation it never
    // attested (or vice versa).
    if (new_key.epoch == 0) {
        return failWith(error_out, "epoch 0 is never a real epoch");
    }
    if (new_key.epoch <= active_epoch_) {
        return failWith(error_out, "an epoch rotation must move strictly forward");
    }
    if (keyring_.find(new_key.epoch) != nullptr) {
        return failWith(error_out, "this device already holds the new epoch key");
    }
    const std::uint32_t new_epoch = new_key.epoch;

    // Epoch-scoped revocation, not a hard erase: the removed device's frames
    // at epochs `< new_key.epoch` stay verifiable so no remaining or
    // late-joining peer loses the history it wrote, while anything it signs
    // at `>= new_key.epoch` is refused.
    //
    // The allowlist is the *exact* set of frames this device already holds
    // from that signer below the new epoch. Freezing digests rather than
    // merely the epoch is what stops the removed device from sealing and
    // signing a brand-new epoch-`(N-1)` frame after removal and having every
    // peer accept it as history.
    std::vector<std::array<std::uint8_t, 32>> frozen_digests;
    if (revoked_ed25519_pub != nullptr) {
        if (*revoked_ed25519_pub == identity_.ed25519PublicKey()) {
            return failWith(error_out, "this device cannot revoke itself");
        }
        if (!trusted_peers_.contains(*revoked_ed25519_pub)) {
            return failWith(error_out, "the revoked device is not in this device's trusted set");
        }
        for (const kindesk::RbsrKey& key : store_.keysInRange(nullptr, nullptr)) {
            const SignedSealedEvent* ev = store_.findByEventId(key.event_id);
            if (ev == nullptr || ev->signer_ed25519_pub != *revoked_ed25519_pub ||
                ev->epoch >= new_epoch) {
                continue;
            }
            if (frozen_digests.size() >= kMaxFrozenFrameDigests) {
                return failWith(error_out,
                                "the revoked device authored more frames than the frozen "
                                "allowlist can hold");
            }
            frozen_digests.push_back(computeSignedFrameDigest(*ev));
        }
    }

    // ---- commit: every precondition above has passed ----------------------
    if (!keyring_.addEpochKey(std::move(new_key))) {
        return failWith(error_out, "this device already holds the new epoch key");
    }
    if (revoked_ed25519_pub != nullptr &&
        !trusted_peers_.revokePeer(*revoked_ed25519_pub, new_epoch,
                                   std::move(frozen_digests))) {
        return failWith(error_out, "the revoked device is not in this device's trusted set");
    }
    active_epoch_ = new_epoch;
    return true;
}

// --------------------------------------------------------- KDK1 key updates --

void SyncEngine::setKeyUpdateCallback(KeyUpdateCallback cb) {
    key_update_callback_ = std::move(cb);
}

bool SyncEngine::adoptActiveEpoch(std::uint32_t epoch, std::string& error_out) {
    if (epoch <= active_epoch_) {
        return failWith(error_out, "an adopted epoch must move strictly forward");
    }
    if (keyring_.find(epoch) == nullptr) {
        return failWith(error_out, "this device does not hold the adopted epoch key");
    }
    active_epoch_ = epoch;
    return true;
}

bool SyncEngine::handleIncomingKeyUpdateFrame(std::span<const std::uint8_t> wire,
                                              SyncStats* stats_out, std::string& error_out) {
    if (!configured_) {
        return failWith(error_out, "sync engine topic id must be 64 lowercase hex characters");
    }
    KeyUpdateFrame frame;
    if (!decodeAndVerifyKeyUpdateFrame(topic_id_hex_, authority_pub_, trusted_peers_, wire, frame,
                                       &error_out)) {
        if (stats_out != nullptr) {
            ++stats_out->rejected;
        }
        return false;
    }
    if (frame.recipient_device_id != identity_.deviceIdHex() ||
        frame.sender_ed25519_pub == identity_.ed25519PublicKey()) {
        return true;
    }
    // A rotation update that does not advance the active epoch is stale, not
    // hostile: skip it quietly instead of recording rejection noise.
    if (frame.target_epoch <= active_epoch_) {
        if (stats_out != nullptr) {
            ++stats_out->skipped;
        }
        return true;
    }
    const std::array<std::uint8_t, 32> digest = sha256(wire);
    if (kdk_replay_seen_.find(digest) != kdk_replay_seen_.end()) {
        if (stats_out != nullptr) {
            ++stats_out->skipped;
        }
        return true;
    }
    if (frame.kdp2_invite.empty() && !frame.kdp2_blob_cid.empty()) {
        std::vector<std::uint8_t> fetched;
        std::string fetch_error;
        if (!storage_.getBlob(frame.kdp2_blob_cid, fetched, fetch_error)) {
            error_out = "failed to fetch offloaded KDP2 blob: " + fetch_error;
            if (stats_out != nullptr) {
                ++stats_out->rejected;
            }
            return false;
        }
        if (fetched.empty() || fetched.size() > kMaxKeyringInviteBytes ||
            fetched.size() < 4 || std::memcmp(fetched.data(), "KDP2", 4) != 0) {
            error_out = "offloaded KDP2 blob is invalid";
            if (stats_out != nullptr) {
                ++stats_out->rejected;
            }
            return false;
        }
        frame.kdp2_invite = std::move(fetched);
    }
    if (key_update_callback_) {
        if (!key_update_callback_(frame, error_out)) {
            if (stats_out != nullptr) {
                ++stats_out->rejected;
            }
            return false;
        }
    }
    kdk_replay_seen_.insert(digest);
    kdk_replay_order_.push_back(digest);
    constexpr std::size_t kMaxKdkReplayCache = 256;
    while (kdk_replay_order_.size() > kMaxKdkReplayCache) {
        kdk_replay_seen_.erase(kdk_replay_order_.front());
        kdk_replay_order_.pop_front();
    }
    if (stats_out != nullptr) {
        ++stats_out->received;
        ++stats_out->applied;
    }
    return true;
}

bool SyncEngine::distributeEpochKeyUpdates(const SecretKey32& authority_seed,
                                           const std::string& recovery_wrap_cid,
                                           std::span<const std::uint8_t> recovery_wrap_bytes,
                                           std::size_t& peers_pushed_out,
                                           std::size_t& peers_pending_out,
                                           std::size_t& peers_failed_out,
                                           std::string& error_out) {
    error_out.clear();
    peers_pushed_out = 0;
    peers_pending_out = 0;
    peers_failed_out = 0;
    std::array<std::uint8_t, 32> authority_pub{};
    std::string derive_error;
    if (!deriveEd25519PublicKeyFromSeed(authority_seed.view(), authority_pub,
                                        &derive_error)) {
        last_error_ = "failed to derive the household authority public key: " + derive_error;
        error_out = last_error_;
        for (const DeviceIdentity::PublicPeer& peer : trusted_peers_.list()) {
            if (peer.ed25519_pub != identity_.ed25519PublicKey() && peer.revoked_at_epoch == 0) {
                ++peers_failed_out;
            }
        }
        return false;
    }
    bool fatal_error = false;
    for (const DeviceIdentity::PublicPeer& peer : trusted_peers_.list()) {
        if (peer.ed25519_pub == identity_.ed25519PublicKey()) {
            continue;
        }
        if (peer.revoked_at_epoch != 0) {
            std::string remove_error;
            if (!store_.removeKeyUpdate(peer.device_id_hex, &remove_error) &&
                last_error_.empty()) {
                last_error_ = remove_error;
            }
            continue;
        }
        std::vector<std::uint8_t> kdp2;
        std::string seal_error;
        if (!sealKeyringInvite(identity_, peer.x25519_pub, keyring_, topic_id_hex_,
                               trusted_peers_, kdp2, &seal_error, &authority_pub)) {
            last_error_ =
                "failed to seal epoch key update for " + peer.device_id_hex + ": " + seal_error;
            error_out = last_error_;
            fatal_error = true;
            ++peers_failed_out;
            continue;
        }
        std::vector<std::uint8_t> wire;
        std::string encode_error;
        const std::uint64_t timestamp_ms = nowMs();
        if (keyUpdateFrameFitsInline(recovery_wrap_cid.size(), recovery_wrap_bytes.size(),
                                     kdp2.size())) {
            if (!encodeKeyUpdateFrame(identity_, authority_seed.view(), topic_id_hex_,
                                      peer.device_id_hex, active_epoch_, timestamp_ms,
                                      recovery_wrap_cid, recovery_wrap_bytes,
                                      /*kdp2_blob_cid=*/"", kdp2, wire, &encode_error)) {
                last_error_ = "failed to encode epoch key update for " + peer.device_id_hex +
                              ": " + encode_error;
                error_out = last_error_;
                fatal_error = true;
                ++peers_failed_out;
                continue;
            }
        } else {
            // The already-sealed KDP2 invite is too large for the inline KDK1
            // frame (a very large revocation roster): offload it to Storage and
            // carry its content-addressed locator instead.
            std::string kdp2_cid;
            std::string offload_error;
            if (!storage_.putBlob(std::span<const std::uint8_t>(kdp2.data(), kdp2.size()),
                                  kdp2_cid, offload_error) ||
                !isValidStorageLocator(kdp2_cid)) {
                last_error_ = "failed to offload epoch key update for " +
                              peer.device_id_hex + ": " +
                              (offload_error.empty() ? std::string("malformed storage locator")
                                                     : offload_error);
                error_out = last_error_;
                fatal_error = true;
                ++peers_failed_out;
                continue;
            }
            if (!storage_.isRemotelyFetchableLocator(kdp2_cid)) {
                last_error_ =
                    "offloaded epoch key update is local-only and cannot be fetched by remote "
                    "peers; re-pair via KDP2 invite or retry when Logos Storage is online";
                error_out = last_error_;
                fatal_error = true;
                ++peers_failed_out;
                continue;
            }
            encode_error.clear();
            if (!encodeKeyUpdateFrame(identity_, authority_seed.view(), topic_id_hex_,
                                      peer.device_id_hex, active_epoch_, timestamp_ms,
                                      recovery_wrap_cid, recovery_wrap_bytes, kdp2_cid,
                                      /*kdp2_invite=*/{}, wire, &encode_error)) {
                last_error_ = "failed to encode offloaded epoch key update for " +
                              peer.device_id_hex + ": " + encode_error;
                error_out = last_error_;
                fatal_error = true;
                ++peers_failed_out;
                continue;
            }
        }
        std::string put_error;
        if (!store_.putKeyUpdate(peer.device_id_hex, wire, &put_error)) {
            last_error_ = "failed to persist epoch key update for " + peer.device_id_hex + ": " +
                          put_error;
            error_out = last_error_;
            fatal_error = true;
            ++peers_failed_out;
            continue;
        }
        std::string publish_error;
        if (transport_.publish(topic_id_hex_, wire, publish_error)) {
            ++peers_pushed_out;
        } else {
            ++peers_pending_out;
        }
    }
    return !fatal_error;
}

// --------------------------------------------------------- KDB1 backup pointers --

void SyncEngine::setBackupPointerCallback(BackupPointerCallback cb) {
    backup_pointer_callback_ = std::move(cb);
}

bool SyncEngine::publishBackupPointer(std::uint32_t epoch, const std::string& manifest_cid,
                                      const std::string& recovery_wrap_cid,
                                      std::uint64_t timestamp_ms, std::string& error_out) {
    if (!configured_) {
        return failWith(error_out, "sync engine topic id must be 64 lowercase hex characters");
    }
    const EpochKey* epoch_key = keyring_.find(epoch);
    if (epoch_key == nullptr) {
        return failWith(error_out, "this device does not hold the backup pointer's epoch key");
    }
    std::vector<std::uint8_t> wire;
    if (!encodeBackupPointerFrame(identity_, *epoch_key, topic_id_hex_, timestamp_ms,
                                  manifest_cid, recovery_wrap_cid, wire, &error_out)) {
        return false;
    }
    return transport_.publish(topic_id_hex_, wire, error_out);
}

bool SyncEngine::handleIncomingBackupPointerFrame(std::span<const std::uint8_t> wire,
                                                  SyncStats* stats_out, std::string& error_out) {
    if (!configured_) {
        return failWith(error_out, "sync engine topic id must be 64 lowercase hex characters");
    }
    BackupPointerFrame frame;
    if (!decodeAndVerifyBackupPointerFrame(topic_id_hex_, trusted_peers_, wire, frame,
                                           &error_out)) {
        ++kdb1_rejected_;
        if (stats_out != nullptr) {
            ++stats_out->rejected;
        }
        return false;
    }
    // Never re-adopt this device's own published pointer.
    if (frame.sender_ed25519_pub == identity_.ed25519PublicKey()) {
        return true;
    }
    if (backup_pointer_callback_ && !backup_pointer_callback_(frame, error_out)) {
        ++kdb1_rejected_;
        if (stats_out != nullptr) {
            ++stats_out->rejected;
        }
        return false;
    }
    if (stats_out != nullptr) {
        ++stats_out->received;
        ++stats_out->applied;
    }
    return true;
}

// ------------------------------------------------------- KDR1 reconciliation --

bool SyncEngine::chargeRbsrReplyBudget(const std::array<std::uint8_t, 32>& signer) {
    if (max_rbsr_replies_per_window_ == 0) {
        return true;
    }
    const std::uint64_t now = nowMs();
    RateWindow& window = rbsr_rate_[signer];
    if (window.window_start_ms == 0 || now - window.window_start_ms >= kRbsrRateWindowMs) {
        window.window_start_ms = now;
        window.charged = 0;
    }
    if (window.charged >= max_rbsr_replies_per_window_) {
        if (active_stats_ != nullptr) {
            ++active_stats_->rejected;
        }
        return false;
    }
    ++window.charged;
    return true;
}

bool SyncEngine::rememberRbsrFrame(const std::array<std::uint8_t, 32>& digest) {
    if (rbsr_replay_seen_.find(digest) != rbsr_replay_seen_.end()) {
        return false;
    }
    rbsr_replay_seen_.insert(digest);
    rbsr_replay_order_.push_back(digest);
    while (rbsr_replay_order_.size() > kMaxRbsrReplayCache) {
        rbsr_replay_seen_.erase(rbsr_replay_order_.front());
        rbsr_replay_order_.pop_front();
    }
    return true;
}

bool SyncEngine::publishRbsr(const RbsrMessage& message, std::string& error_out) {
    if (rbsr_reply_signer_ != nullptr && !chargeRbsrReplyBudget(*rbsr_reply_signer_)) {
        return failWith(error_out, "reconciliation reply rate limit exceeded");
    }
    RbsrMessage filled = message;
    // A responder echoes the session the initiator minted; an initiator uses its
    // own. Either way the timestamp and the sequence number are this engine's.
    filled.session_id = has_response_session_ ? response_session_id_ : initiated_session_id_;
    filled.timestamp_ms = nowMs();
    filled.seq = ++rbsr_seq_ | kRbsrFreshResendFlag;
    std::vector<std::uint8_t> wire;
    std::string encode_error;
    if (!encodeRbsrMessage(identity_, topic_id_hex_, filled, wire, &encode_error)) {
        return failWith(error_out, encode_error);
    }
    return transport_.publish(topic_id_hex_, wire, error_out);
}

bool SyncEngine::publishStoredEvent(const std::string& event_id, std::string& error_out) {
    if (rbsr_reply_signer_ != nullptr && !chargeRbsrReplyBudget(*rbsr_reply_signer_)) {
        return failWith(error_out, "reconciliation reply rate limit exceeded");
    }
    const SignedSealedEvent* ev = store_.findByEventId(event_id);
    if (ev == nullptr) {
        return failWith(error_out, "event is not in this device's sealed index");
    }
    std::vector<std::uint8_t> wire;
    std::string build_error;
    if (!buildSignedEventWire(*ev, wire, &build_error)) {
        return failWith(error_out, build_error);
    }
    return publishResend(wire, error_out);
}

bool SyncEngine::publishResend(std::span<const std::uint8_t> wire, std::string& error_out) {
    std::array<std::uint8_t, kResendHeaderBytes> header{};
    std::copy_n(kResendMagic, sizeof(kResendMagic), header.begin());
    if (!reply_fresh_ || wire.size() + header.size() > kMaxDeliveryMessageBytes ||
        !randomBytes(header.data() + sizeof(kResendMagic), header.size() - sizeof(kResendMagic),
                     nullptr)) {
        return transport_.publish(topic_id_hex_, wire, error_out);
    }
    std::vector<std::uint8_t> framed(header.begin(), header.end());
    framed.insert(framed.end(), wire.begin(), wire.end());
    return transport_.publish(topic_id_hex_, framed, error_out);
}

bool SyncEngine::onRbsrRangeReq(const RbsrMessage& message, std::string& error_out) {
    const RbsrKey* lower = message.has_lower ? &message.lower : nullptr;
    const RbsrKey* upper = message.has_upper ? &message.upper : nullptr;
    const RbsrRangeSummary local = store_.summarizeRange(lower, upper);

    // Offline reconnect catch-up: a root RangeReq from a peer we hold a
    // persisted epoch update for gets that update first. Only the unbounded
    // root request triggers it, so bisection sub-ranges cost nothing extra.
    if (!message.has_lower && !message.has_upper) {
        const std::string sender_device_id =
            sha256Hex(std::span<const std::uint8_t>(message.sender_ed25519_pub.data(),
                                                     message.sender_ed25519_pub.size()))
                .substr(0, 16);
        const std::vector<std::uint8_t>* kdk_wire = store_.findKeyUpdate(sender_device_id);
        if (kdk_wire != nullptr &&
            trusted_peers_.isCurrentlyActive(message.sender_ed25519_pub) &&
            chargeRbsrReplyBudget(message.sender_ed25519_pub)) {
            std::string publish_error;
            if (!publishResend(*kdk_wire, publish_error)) {
                last_error_ = publish_error;
            }
        }
    }

    // An identical range costs exactly one fingerprint comparison and zero
    // replies — which is the whole point of RBSR.
    if (local.count == message.count && local.fp == message.fp) {
        return true;
    }

    const auto send_have_keys = [&]() {
        RbsrMessage reply;
        reply.type = RbsrMessageType::HaveKeys;
        reply.lower = message.lower;
        reply.has_lower = message.has_lower;
        reply.upper = message.upper;
        reply.has_upper = message.has_upper;
        reply.keys = store_.keysInRange(lower, upper);
        return publishRbsr(reply, error_out);
    };

    if (local.count <= SealedEventStore::kRbsrLeafThreshold &&
        message.count <= SealedEventStore::kRbsrLeafThreshold) {
        return send_have_keys();
    }

    RbsrKey midpoint{};
    if (!store_.splitRange(lower, upper, midpoint)) {
        // This side is already a leaf while the remote is not. Exchanging our
        // keys anyway terminates the round: the peer names what it lacks and we
        // publish exactly those frames.
        return send_have_keys();
    }

    const auto probe_half = [&](const RbsrKey* lo, const RbsrKey* hi) {
        RbsrMessage probe;
        probe.type = RbsrMessageType::RangeReq;
        if (lo != nullptr) {
            probe.lower = *lo;
            probe.has_lower = true;
        }
        if (hi != nullptr) {
            probe.upper = *hi;
            probe.has_upper = true;
        }
        const RbsrRangeSummary summary = store_.summarizeRange(lo, hi);
        probe.count = summary.count;
        probe.fp = summary.fp;
        return publishRbsr(probe, error_out);
    };
    // Both halves hold strictly fewer of our keys than the parent, so the
    // descent terminates.
    return probe_half(lower, &midpoint) && probe_half(&midpoint, upper);
}

bool SyncEngine::onRbsrHaveKeys(const RbsrMessage& message, std::string& error_out) {
    const RbsrKey* lower = message.has_lower ? &message.lower : nullptr;
    const RbsrKey* upper = message.has_upper ? &message.upper : nullptr;
    const std::vector<RbsrKey> local_keys = store_.keysInRange(lower, upper);

    const std::set<RbsrKey> remote(message.keys.begin(), message.keys.end());
    const std::set<RbsrKey> local(local_keys.begin(), local_keys.end());

    // Everything we hold that the peer lacks goes out as sealed frames.
    bool ok = true;
    for (const RbsrKey& key : local_keys) {
        if (remote.find(key) != remote.end()) {
            continue;
        }
        std::string publish_error;
        if (!publishStoredEvent(key.event_id, publish_error)) {
            // An offline peer or a transient Delivery error is not fatal for
            // the round: the frame stays indexed and a later round can retry
            // it. The remaining keys are still processed.
            last_error_ = publish_error;
            error_out = publish_error;
            ok = false;
        }
    }

    // Everything the peer holds that we lack is requested by id — except what
    // this device has purged, which must never be pulled back in.
    std::vector<std::string> missing;
    for (const RbsrKey& key : message.keys) {
        if (local.find(key) != local.end() || store_.isPurged(key.event_id)) {
            continue;
        }
        missing.push_back(key.event_id);
    }
    for (std::size_t offset = 0; offset < missing.size(); offset += kRbsrNeedIdsPerMessage) {
        RbsrMessage request;
        request.type = RbsrMessageType::NeedIds;
        const std::size_t end = std::min(missing.size(), offset + kRbsrNeedIdsPerMessage);
        request.event_ids.assign(missing.begin() + static_cast<std::ptrdiff_t>(offset),
                                 missing.begin() + static_cast<std::ptrdiff_t>(end));
        std::string publish_error;
        if (!publishRbsr(request, publish_error)) {
            last_error_ = publish_error;
            error_out = publish_error;
            ok = false;
        }
    }
    return ok;
}

bool SyncEngine::onRbsrNeedIds(const RbsrMessage& message, std::string& error_out) {
    bool ok = true;
    for (const std::string& event_id : message.event_ids) {
        if (store_.findByEventId(event_id) == nullptr) {
            continue;
        }
        std::string publish_error;
        if (!publishStoredEvent(event_id, publish_error)) {
            last_error_ = publish_error;
            error_out = publish_error;
            ok = false;
        }
    }
    return ok;
}

bool SyncEngine::handleIncomingRbsrFrame(std::span<const std::uint8_t> wire,
                                         SyncStats* stats_out, std::string& error_out) {
    if (!configured_) {
        return failWith(error_out, "sync engine topic id must be 64 lowercase hex characters");
    }
    RbsrMessage message;
    if (!decodeAndVerifyRbsrMessage(topic_id_hex_, trusted_peers_, wire, message, &error_out)) {
        if (stats_out != nullptr) {
            ++stats_out->rejected;
        }
        return false;
    }

    // 1. Clock skew: a captured frame is only good for the minute it was signed
    //    in, so an attacker cannot bank a valid frame and replay it later.
    const std::uint64_t now = nowMs();
    const std::uint64_t skew =
        message.timestamp_ms > now ? message.timestamp_ms - now : now - message.timestamp_ms;
    if (skew > kRbsrMaxClockSkewMs) {
        if (stats_out != nullptr) {
            ++stats_out->rejected;
        }
        return failWith(error_out, "reconciliation frame timestamp is outside the skew window");
    }

    // 2. Replay cache: a frame already answered produces zero replies, so
    //    replaying a captured catch-up cannot amplify traffic.
    if (!rememberRbsrFrame(sha256(wire))) {
        if (stats_out != nullptr) {
            ++stats_out->skipped;
        }
        return true;
    }

    // 3. Every reply this frame triggers is charged against the signer's
    //    budget, so a flood from one device cannot turn this engine into an
    //    amplifier.
    rbsr_reply_signer_ = &message.sender_ed25519_pub;
    response_session_id_ = message.session_id;
    has_response_session_ = true;
    reply_fresh_ = (message.seq & kRbsrFreshResendFlag) != 0;
    active_stats_ = stats_out;

    bool handled = false;
    switch (message.type) {
        case RbsrMessageType::RangeReq:
            handled = onRbsrRangeReq(message, error_out);
            break;
        case RbsrMessageType::HaveKeys:
            handled = onRbsrHaveKeys(message, error_out);
            break;
        case RbsrMessageType::NeedIds:
            handled = onRbsrNeedIds(message, error_out);
            break;
    }

    rbsr_reply_signer_ = nullptr;
    has_response_session_ = false;
    reply_fresh_ = false;
    active_stats_ = nullptr;
    return handled;
}

bool SyncEngine::initiateCatchup(std::string& error_out) {
    if (!configured_) {
        return failWith(error_out, "sync engine topic id must be 64 lowercase hex characters");
    }
    // A fresh session id per catch-up: responders echo it, so a frame from an
    // older session is never mistaken for part of this one.
    if (!randomBytes(initiated_session_id_.data(), initiated_session_id_.size(), &error_out)) {
        return false;
    }
    has_response_session_ = false;
    rbsr_reply_signer_ = nullptr;
    RbsrMessage root;
    root.type = RbsrMessageType::RangeReq;
    const RbsrRangeSummary summary = store_.summarizeRange(nullptr, nullptr);
    root.count = summary.count;
    root.fp = summary.fp;
    return publishRbsr(root, error_out);
}

}  // namespace kindesk
