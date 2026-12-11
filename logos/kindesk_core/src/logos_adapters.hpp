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

#include <cstddef>
#include <cstdint>
#include <functional>
#include <map>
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

    /// Every callback must be non-empty; a missing callback fails closed at
    /// call time rather than throwing.
    CallbackStorageAdapter(PutFn put_fn, GetFn get_fn, HasFn has_fn);

    bool putBlob(std::span<const std::uint8_t> sealed_bytes, std::string& cid_out,
                 std::string& error_out) override;
    bool getBlob(const std::string& cid, std::vector<std::uint8_t>& bytes_out,
                 std::string& error_out) override;
    bool hasBlob(const std::string& cid) const override;
    /// Implemented by fetching through `getBlob()`, so digest verification is
    /// enforced here too.
    bool verifyBlob(const std::string& cid) const override;

private:
    PutFn put_fn_;
    GetFn get_fn_;
    HasFn has_fn_;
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
    std::size_t pollIncoming(std::string* error_out = nullptr);

    void setOnline(bool online);
    bool isOnline() const;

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

}  // namespace kindesk
