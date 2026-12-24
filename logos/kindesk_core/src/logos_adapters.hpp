// Phase-4 Logos adapter seams for kindesk_core.
//
// `StorageAdapter` and `MessagingTransport` are the two narrow ports the sync
// engine talks to. This file supplies the production implementations that bind
// those ports to a Logos host:
//
//  * `CallbackStorageAdapter` — binds `storage_module` (or any remote/gateway
//    storage) through three plain callbacks.
//  * `CallbackMessagingTransport` — binds `loam_core` / `delivery_module`
//    through two plain callbacks.
//  * `SharedDirMessagingTransport` — a cross-process / cross-instance wire-frame
//    spool over a private 0700 directory, for hosts that have no in-process
//    delivery bus (two KinDesk instances on one machine, tests, air-gapped
//    setups).
//
// Every implementation holds the same two invariants as the rest of the core:
//
//  * **Invariant 1 — only sealed bytes cross the seam.** These adapters never
//    inspect a payload; they move opaque `KDL1` / `KDS1` / `KDR1` frames.
//  * **Invariant 2 — a CID is `"kdc1_" + hex(sha256(sealed_bytes))`.** A blob
//    fetched through `CallbackStorageAdapter` is re-hashed and a mismatch fails
//    closed, so a gateway that returns substituted bytes cannot inject content.
#pragma once

#include <algorithm>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <set>
#include <span>
#include <string>
#include <vector>

#include "storage_adapter.hpp"
#include "sync_engine.hpp"

namespace kindesk {

// ------------------------------------------------------- storage seam ------

/// `StorageAdapter` over three host-supplied callbacks.
///
/// The CID is always computed here, never accepted from the host: `putBlob`
/// hands the host the exact `"kdc1_" + sha256Hex(sealed_bytes)` name it must
/// store under, and `getBlob` re-derives the digest and refuses bytes that do
/// not hash back to the requested CID (wiping the returned buffer first).
class CallbackStorageAdapter : public StorageAdapter {
public:
    using PutFn = std::function<bool(const std::string& cid,
                                     std::span<const std::uint8_t> sealed_bytes,
                                     std::string& error_out)>;
    using GetFn = std::function<bool(const std::string& cid,
                                     std::vector<std::uint8_t>& bytes_out,
                                     std::string& error_out)>;
    using HasFn = std::function<bool(const std::string& cid)>;
    using PutWithRemoteCidFn = std::function<bool(const std::string& local_cid,
                                                  std::span<const std::uint8_t> sealed_bytes,
                                                  std::string& remote_cid_out,
                                                  std::string& error_out)>;
    using VerifyFn = std::function<bool(const std::string& cid)>;

    /// Every callback must be non-empty; a missing callback fails closed at
    /// call time rather than throwing.
    CallbackStorageAdapter(PutFn put_fn, GetFn get_fn, HasFn has_fn, VerifyFn verify_fn = {});
    CallbackStorageAdapter(PutWithRemoteCidFn put_fn, GetFn get_fn, HasFn has_fn,
                           VerifyFn verify_fn = {});

    bool putBlob(std::span<const std::uint8_t> sealed_bytes, std::string& cid_out,
                 std::string& error_out) override;
    bool getBlob(const std::string& cid, std::vector<std::uint8_t>& bytes_out,
                 std::string& error_out) override;
    bool hasBlob(const std::string& cid) const override;
    /// Implemented by fetching through `getBlob()`, so digest verification is
    /// enforced here too.
    bool verifyBlob(const std::string& cid) const override;
    /// A dual-CID (remote-capable) adapter only treats a locator as remotely
    /// fetchable when it carries `@<remote_cid>`; a single-CID adapter keeps
    /// the default `isValidStorageLocator` answer.
    bool isRemotelyFetchableLocator(const std::string& locator) const override;

private:
    PutFn put_fn_;
    PutWithRemoteCidFn put_with_remote_fn_;
    GetFn get_fn_;
    HasFn has_fn_;
    VerifyFn verify_fn_;
};

// ------------------------------------------------------ messaging seam -----

/// True for exactly 64 lowercase hex characters.
bool isValidTopicIdHex(const std::string& topic_hex);

/// `MessagingTransport` over two host-supplied callbacks.
///
/// **Threading contract:** the callback handed to `subscribe_fn` is the sync
/// engine's ingest path, which mutates the engine's store, replay cache and rate
/// budgets and takes no lock of its own. A host must therefore invoke it on the
/// same thread that drives the `HouseholdController`, or serialise every
/// delivery against the controller's own calls. Delivering from a background
/// delivery thread races with `syncPullAndBroadcast` / `syncCompact` and
/// corrupts the sealed-event index. `SharedDirMessagingTransport` is the safe
/// choice when delivery cannot be serialised: its `pollIncoming()` runs on the
/// caller's thread.
class CallbackMessagingTransport : public MessagingTransport {
public:
    using PublishFn = std::function<bool(const std::string& topic_hex,
                                         std::span<const std::uint8_t> wire_bytes,
                                         std::string& error_out)>;
    using SubscribeFn = std::function<void(const std::string& topic_hex, MessageCallback cb)>;

    CallbackMessagingTransport(PublishFn publish_fn, SubscribeFn subscribe_fn);

    /// Refuses a frame above `kMaxDeliveryMessageBytes` or a malformed topic
    /// before the host callback is reached.
    bool publish(const std::string& topic_hex, std::span<const std::uint8_t> wire_bytes,
                 std::string& error_out) override;
    /// Refuses a malformed topic; a valid one is forwarded to the host with the
    /// callback that delivers frames into this process.
    void subscribe(const std::string& topic_hex, MessageCallback cb) override;

private:
    PublishFn publish_fn_;
    SubscribeFn subscribe_fn_;
};

/// Cross-process wire-frame spool: `<spool_dir>/<topic_hex>/<frame>.wire`.
///
/// Frames are written atomically (temp file + `fsync` + `rename`) as `0600`
/// regular files inside a `0700` topic directory. A frame's filename carries
/// only a millisecond timestamp, a per-instance sequence number, the publisher's
/// opaque peer id and 16 hex characters of the frame digest — never an event id,
/// a name or a date.
///
/// `pollIncoming()` is the only delivery path: it scans the subscribed topic
/// directories in sorted filename order, skips frames it has already delivered
/// and frames this instance published itself, refuses symlinks, non-regular
/// files and anything above `kMaxDeliveryMessageBytes`, and invokes the
/// subscribed callback once per new frame.
///
/// Delivery is at-least-once per file and idempotent at the sync-engine layer
/// (frames are re-verified and de-duplicated by event id), so a crash between
/// read and callback costs a redelivery, never a silent loss.
///
/// Retention is the host's job: a delivered frame is never unlinked by the
/// transport, because another instance sharing the spool may still need it. The
/// spool therefore grows for the life of the instance, and a long-lived host
/// should prune frames older than every peer's catch-up horizon.
class SharedDirMessagingTransport : public MessagingTransport {
public:
    /// `peer_id` must be 1–64 characters of `[0-9a-fA-F_-]`; it is the only
    /// part of a filename that identifies the publisher, so it is validated
    /// before it can ever reach a path.
    SharedDirMessagingTransport(std::string spool_dir, std::string peer_id);
    ~SharedDirMessagingTransport() override;

    SharedDirMessagingTransport(const SharedDirMessagingTransport&) = delete;
    SharedDirMessagingTransport& operator=(const SharedDirMessagingTransport&) = delete;

    /// Refuses an invalid topic, a frame above `kMaxDeliveryMessageBytes`, or a
    /// transport that is currently offline.
    bool publish(const std::string& topic_hex, std::span<const std::uint8_t> wire_bytes,
                 std::string& error_out) override;
    /// Stores `cb` for `topic_hex`; an invalid topic is ignored.
    void subscribe(const std::string& topic_hex, MessageCallback cb) override;

    /// Delivers every not-yet-seen foreign frame in the subscribed topics.
    /// Returns the number of frames handed to a callback; returns 0 when
    /// offline. A frame that cannot be read safely is skipped and reported
    /// through `*error_out` without aborting the scan.
    std::size_t pollIncoming(std::string* error_out = nullptr) override;

    void setOnline(bool online);
    bool isOnline() const override;

    const std::string& spoolDir() const { return spool_dir_; }
    const std::string& peerId() const { return peer_id_; }

    /// True for 1–64 characters of `[0-9a-fA-Z_-]`.
    static bool isValidPeerId(const std::string& peer_id);

private:
    std::string topicDir(const std::string& topic_hex) const;

    std::string spool_dir_;
    std::string peer_id_;
    bool online_ = true;
    std::uint64_t seq_ = 0;
    std::map<std::string, MessagingTransport::MessageCallback> subscriptions_;
    /// Topic -> filenames already delivered (or published by this instance).
    std::map<std::string, std::set<std::string>> seen_;
};

// ------------------------------------------- live Logos bridge seams ------

/// Fixed prefix / suffix of a Delivery content topic carrying one KinDesk
/// household topic: `"/kindesk/1/<64 lowercase hex>/proto"`.
constexpr const char* kDeliveryTopicPrefix = "/kindesk/1/";
constexpr const char* kDeliveryTopicSuffix = "/proto";

/// Formats a valid 64-lowercase-hex topic id into its Delivery content topic,
/// or returns an empty string when `topic_hex` is invalid.
std::string formatDeliveryContentTopic(const std::string& topic_hex);

/// Strictly parses `"/kindesk/1/<64 lowercase hex>/proto"`. Fails closed
/// (clearing `topic_hex_out`) on anything else.
bool parseDeliveryContentTopic(const std::string& content_topic, std::string& topic_hex_out);

enum class DeliveryTransportMode { Auto, DeliveryOnly, SpoolOnly };
enum class StorageBridgeMode { Auto, LogosOnly, LocalOnly };

/// The bearer that currently carries KinDesk sync frames.
///
/// `Loam` is the preferred in-process `loam_core` facade (Delivery + LAN + …),
/// `Delivery` is the direct `delivery_module` path, and `Spool` is the
/// shared-directory fallback. Chosen at runtime by `chooseActiveBearer`.
enum class ActiveBearer { Loam, Delivery, Spool };

/// SDK-free probe scheduler with exponential backoff.
///
/// A fresh instance is due immediately (the first probe happens now).
/// `failure()` schedules the next probe with the current interval and then
/// doubles the interval up to `kMaxIntervalMs` (5s, 10s, 20s, 40s, 60s, 60s).
/// `success()` resets the interval to `kInitialIntervalMs` and schedules the
/// next probe one short interval out.
class ProbeBackoff {
public:
    static constexpr std::uint64_t kInitialIntervalMs = 5000;
    static constexpr std::uint64_t kMaxIntervalMs = 60000;

    /// `max_interval_ms` is the interval cap; it defaults to the historical
    /// 60 s. The `loam_core` probe uses a shorter 15 s cap so a module that
    /// came back after a restart is noticed quickly.
    explicit ProbeBackoff(std::uint64_t max_interval_ms = kMaxIntervalMs)
        : max_interval_ms_(max_interval_ms) {}

    bool due(std::uint64_t now_ms) const { return now_ms >= next_due_ms_; }

    void success(std::uint64_t now_ms) {
        interval_ms_ = kInitialIntervalMs;
        next_due_ms_ = now_ms + kInitialIntervalMs;
    }

    void failure(std::uint64_t now_ms) {
        next_due_ms_ = now_ms + interval_ms_;
        interval_ms_ = std::min(interval_ms_ * 2, max_interval_ms_);
    }

private:
    std::uint64_t max_interval_ms_ = kMaxIntervalMs;
    std::uint64_t next_due_ms_ = 0;
    std::uint64_t interval_ms_ = kInitialIntervalMs;
};

/// Largest base64 payload `decodeLoamPayload` will even look at (12 MiB),
/// checked before any decoding so a hostile frame cannot make us allocate.
constexpr std::size_t kMaxLoamPayloadB64 = 12u * 1024u * 1024u;

/// Standard base64 (RFC 4648) of a byte span. Used to hand sealed bytes to
/// `loam_core.sendSealed`, which moves them as base64 text.
std::string base64Encode(std::span<const std::uint8_t> bytes);

/// Decodes a `loam_core.received` payload into opaque sealed bytes.
///
/// Accepts standard and URL-safe base64, padded or not. A payload that is
/// already a KinDesk wire frame (`KDS1` / `KDR1` / `KDK1` / `KDB1` / `KDQ1`) is returned
/// as-is;
/// otherwise, when the decoded bytes are themselves valid base64 text, a
/// second layer is peeled (peers may double-base64). At most two layers are
/// peeled. Anything else fails closed with `error_out`, including an input
/// over `kMaxLoamPayloadB64` and a decoded frame over
/// `kMaxDeliveryMessageBytes`.
bool decodeLoamPayload(const std::string& payload_b64, std::vector<std::uint8_t>& out,
                       std::string& error_out);

/// Generic base64 decode used by the `lan_mesh` file-frame path. Unlike
/// `decodeLoamPayload`, it accepts any opaque payload (KDF1 is up to 1 MiB) and
/// only enforces `max_bytes`; it does not inspect wire magic or double-peel.
bool decodeLanMeshPayload(const std::string& payload_b64, std::vector<std::uint8_t>& out,
                          std::size_t max_bytes, std::string& error_out);

/// The same `frameId` `loam_core` dedups by: lowercase hex of the first 16
/// bytes of `sha256(content_topic ‖ 0x00 ‖ bytes)`. Used as the Delivery
/// bridge's dedup key so a frame seen on two loam bearers folds once.
std::string loamFrameHash(const std::string& content_topic,
                          std::span<const std::uint8_t> bytes);

/// Picks the bearer for `mode` from the current module availability.
///
/// `SpoolOnly` always yields `Spool`. `DeliveryOnly` never yields `Spool`.
/// In `Auto`, while `loam_core` is present but not connected the answer is
/// `Spool` (never `Delivery`), so the host does not fight loam for the node.
ActiveBearer chooseActiveBearer(bool loam_present, bool loam_connected,
                                bool delivery_connected, DeliveryTransportMode mode);

/// PHI-free operational counters for the Delivery bridge.
struct DeliveryBridgeStatus {
    std::string effective_mode;  // "delivery", "shared_dir_fallback", or "offline"; the host reports "loam"
    bool delivery_available = false;
    std::size_t queued_inbound = 0;
    std::uint64_t rx_frames = 0;
    std::uint64_t tx_frames = 0;
    std::uint64_t dedup_dropped = 0;
    std::uint64_t overflow_dropped = 0;
    // Filled by the host, not the bridge: which bearer is currently active, the
    // ready bearer names reported by `loam_core.metricsJson()`, and how many
    // malformed loam payloads were dropped before reaching the bridge.
    std::string active_bearer;  // "loam_core", "delivery", "shared_dir_fallback", "offline"
    std::vector<std::string> loam_bearers;
    std::uint64_t loam_rx_dropped = 0;
};

/// PHI-free operational counters for the Storage bridge.
struct StorageBridgeStatus {
    std::string effective_mode;  // "logos_storage" or "local_only"
    bool storage_available = false;
    std::uint64_t uploads_ok = 0;
    std::uint64_t uploads_fallback = 0;
    std::uint64_t downloads_ok = 0;
};

/// `MessagingTransport` that publishes/subscribes on the live Logos Delivery
/// module and falls back to the shared-directory spool when configured.
///
/// A Delivery `messageReceived` callback runs on a foreign thread. It MUST NOT
/// invoke the sync engine directly: `onIncomingDeliveryMessage` only validates,
/// de-duplicates and enqueues raw opaque bytes under `inbox_mu_`. The host
/// drains the queue on its serialized controller thread through
/// `drainIncoming()`.
class LogosDeliveryTransportBridge : public MessagingTransport {
public:
    using DeliverySendFn = std::function<bool(const std::string& content_topic,
                                              std::span<const std::uint8_t> payload,
                                              std::string& error_out)>;
    using DeliverySubscribeFn = std::function<bool(const std::string& content_topic,
                                                   std::string& error_out)>;
    using DeliveryAvailableFn = std::function<bool()>;

    static constexpr std::size_t kMaxQueuedInboundFrames = 512;
    static constexpr std::size_t kMaxQueuedInboundBytes = 8u << 20;
    static constexpr std::size_t kMaxDedupEntries = 4096;

    LogosDeliveryTransportBridge(DeliverySendFn send_fn,
                                 DeliverySubscribeFn subscribe_fn,
                                 DeliveryAvailableFn is_available_fn,
                                 std::unique_ptr<SharedDirMessagingTransport> fallback_spool,
                                 DeliveryTransportMode mode = DeliveryTransportMode::Auto);
    ~LogosDeliveryTransportBridge() override = default;

    LogosDeliveryTransportBridge(const LogosDeliveryTransportBridge&) = delete;
    LogosDeliveryTransportBridge& operator=(const LogosDeliveryTransportBridge&) = delete;

    /// True when the live Delivery bearer currently has an online path.
    bool isOnline() const override { return isDeliveryAvailable(); }

    /// Installs a cheap callback invoked once per *accepted* inbound frame,
    /// outside `inbox_mu_` and after the frame is queued. It is never called
    /// for a dedup drop, an overflow drop or a rejected frame, and it must not
    /// call back into this bridge. Safe to set from any thread; intended to be
    /// set once before traffic (the host wires `AutoSyncWorker::wake()`).
    void setIncomingNotifier(std::function<void()> notifier);

    /// Safe to call from any foreign thread. Acquires only `inbox_mu_` and
    /// never invokes a sync callback.
    void onIncomingDeliveryMessage(const std::string& message_hash,
                                   const std::string& content_topic,
                                   std::span<const std::uint8_t> payload);

    bool publish(const std::string& topic_hex, std::span<const std::uint8_t> wire_bytes,
                 std::string& error_out) override;
    void subscribe(const std::string& topic_hex, MessageCallback cb) override;

    /// Delivers queued inbound frames and polls the fallback spool. Call only
    /// on the serialized controller thread.
    std::size_t drainIncoming(std::string* error_out = nullptr);
    std::size_t pollIncoming(std::string* error_out = nullptr) override {
        return drainIncoming(error_out);
    }

    DeliveryBridgeStatus status() const;
    bool isDeliveryAvailable() const;

    /// Marks the Delivery module as restarted so every subscribed topic is
    /// re-subscribed before the next publish or drain. Lock-free and safe to
    /// call from any thread.
    void markDeliveryResubscribeNeeded() {
        delivery_resubscribe_needed_.store(true, std::memory_order_release);
    }

private:
    struct InboundFrame {
        std::string topic_hex;
        std::vector<std::uint8_t> payload;
    };

    bool ensureDeliverySubscribedFor(const std::string& topic_hex);
    void consumeDeliveryResubscribeNeeded();
    void ensureDeliverySubscribedBestEffort();

    DeliverySendFn send_fn_;
    DeliverySubscribeFn subscribe_fn_;
    DeliveryAvailableFn is_available_fn_;
    std::unique_ptr<SharedDirMessagingTransport> fallback_spool_;
    DeliveryTransportMode mode_;

    mutable std::mutex inbox_mu_;
    mutable std::mutex notifier_mu_;
    std::function<void()> incoming_notifier_;
    std::deque<InboundFrame> inbox_;
    std::size_t queued_bytes_ = 0;
    std::deque<std::string> dedup_order_;
    std::set<std::string> dedup_seen_;

    mutable std::mutex subs_mu_;
    std::map<std::string, MessageCallback> subscriptions_;
    std::set<std::string> delivery_subscribed_topics_;
    std::atomic<bool> delivery_resubscribe_needed_{false};

    std::atomic<std::uint64_t> rx_frames_{0};
    std::atomic<std::uint64_t> tx_frames_{0};
    std::atomic<std::uint64_t> dedup_dropped_{0};
    std::atomic<std::uint64_t> overflow_dropped_{0};
};

/// `StorageAdapter` that writes sealed ciphertext to a local cache and, when
/// the live Logos Storage module is available, uploads/downloads the same
/// content-addressed blob through it.
class LogosStorageBridge {
public:
    using StorageUploadFileFn = std::function<bool(const std::string& file_path,
                                                   std::string& remote_cid_out,
                                                   std::string& error_out)>;
    using StorageDownloadFileFn = std::function<bool(const std::string& remote_cid,
                                                     const std::string& dest_file_path,
                                                     std::string& error_out)>;
    using StorageAvailableFn = std::function<bool()>;

    LogosStorageBridge(std::string local_cache_dir, StorageUploadFileFn upload_fn,
                       StorageDownloadFileFn download_fn,
                       StorageAvailableFn is_available_fn,
                       StorageBridgeMode mode = StorageBridgeMode::Auto);
    ~LogosStorageBridge() = default;

    LogosStorageBridge(const LogosStorageBridge&) = delete;
    LogosStorageBridge& operator=(const LogosStorageBridge&) = delete;

    StorageAdapter& adapter() { return adapter_; }
    LocalDirStorageAdapter& localCache() { return local_cache_; }
    StorageBridgeStatus status() const;
    bool isStorageAvailable() const;

private:
    bool putBlobImpl(const std::string& local_cid, std::span<const std::uint8_t> sealed_bytes,
                     std::string& remote_cid_out, std::string& error_out);
    bool getBlobImpl(const std::string& locator, std::vector<std::uint8_t>& bytes_out,
                     std::string& error_out);
    bool hasBlobImpl(const std::string& locator) const;
    bool verifyBlobImpl(const std::string& cid) const;

    LocalDirStorageAdapter local_cache_;
    CallbackStorageAdapter adapter_;
    StorageUploadFileFn upload_fn_;
    StorageDownloadFileFn download_fn_;
    StorageAvailableFn is_available_fn_;
    StorageBridgeMode mode_;

    std::atomic<std::uint64_t> uploads_ok_{0};
    std::atomic<std::uint64_t> uploads_fallback_{0};
    std::atomic<std::uint64_t> downloads_ok_{0};
};

}  // namespace kindesk
