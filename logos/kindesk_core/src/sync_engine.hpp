// Phase-3b encrypted sync coordinator for kindesk_core.
//
// `SyncEngine` is the only component that sits between the engine's event log,
// the sealed-event index, Storage and Logos Delivery. It holds three
// invariants that the rest of the module deliberately never re-checks:
//
//  * **Invariant 1 — only sealed bytes leave.** Everything published to
//    `MessagingTransport`, uploaded to `StorageAdapter` or persisted in
//    `SealedEventStore` is a `KDL1` ciphertext envelope. Plaintext event JSON
//    lives in `SecretBytes` / wiped `std::string`s and never outlives the call
//    that produced it.
//  * **Invariant 8 — the core never opens `kindesk.db`.** The engine is reached
//    exclusively over the UDS control plane (`pullSyncEventsJson` /
//    `applySyncEventsJson`); the core holds no SQLite handle at all.
//  * **§3.4 / §7 — the 150 KiB Delivery budget.** Every wire message published
//    is at most `kMaxDeliveryMessageBytes`. A payload over
//    `kInlinePlaintextThresholdBytes` is offloaded to Storage as padded `KDL1`
//    chunks and replaced on the wire by a compact sealed pointer event.
//
// Catch-up runs **on change and on reconnect only** — there is deliberately no
// timer anywhere in this file.
#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <functional>
#include <map>
#include <memory>
#include <set>
#include <span>
#include <string>
#include <vector>

#include "crypto.hpp"
#include "device_identity.hpp"
#include "storage_adapter.hpp"
#include "sync_store.hpp"

namespace kindesk {

class EngineSupervisor;
class SyncEngine;

/// §3.4 / §7: the hard Delivery ceiling for a single wire message.
constexpr std::size_t kMaxDeliveryMessageBytes = 150u * 1024u;
/// Above this plaintext size an event is offloaded to Storage as a pointer.
constexpr std::size_t kInlinePlaintextThresholdBytes = 96u * 1024u;
/// Fixed-bucket padding quantum for an inline sync envelope.
constexpr std::size_t kSyncEnvelopePadQuantum = 4096u;
/// Padded plaintext size of one offloaded Storage chunk.
constexpr std::size_t kOffloadChunkPlaintextBytes = 64u * 1024u;
/// Structural ceiling on the number of chunks a pointer event may name, so a
/// hostile pointer cannot make a peer allocate without bound.
constexpr std::size_t kMaxOffloadChunks = 512;
/// The largest plaintext event this core will seal or accept.
///
/// The engine caps a `POST /sync/apply` body at 8 MiB, so a single event must
/// stay strictly below that: otherwise a device would seal and broadcast an
/// event that every peer — itself included — rejects with HTTP 413.
constexpr std::size_t kMaxEventPlaintextBytes = 7u * 1024u * 1024u;

/// Caps on the bounded in-memory pending-apply queue. A frame whose apply
/// stage failed transiently is held here — never on disk — and retried through
/// the normal handler. On overflow the oldest entry is wiped and dropped.
constexpr std::size_t kMaxPendingApplyFrames = 1024;
constexpr std::size_t kMaxPendingApplyBytes = 16u * 1024u * 1024u;
/// Minimum steady-clock spacing between two pending-apply retry passes.
constexpr std::uint64_t kPendingApplyRetryIntervalMs = 5000;

// ------------------------------------------------------------- transport ----

/// The Logos Delivery surface, narrowed to exactly what the sync engine needs.
///
/// Implementations must deliver a published message to every *other* online
/// subscriber of `topic_hex` and must fail closed on anything they cannot
/// deliver, so a caller never mistakes a dropped message for a sent one.
class MessagingTransport {
public:
    using MessageCallback = std::function<void(std::span<const std::uint8_t>)>;

    virtual ~MessagingTransport() = default;

    virtual bool publish(const std::string& topic_hex, std::span<const std::uint8_t> wire_bytes,
                         std::string& error_out) = 0;
    virtual void subscribe(const std::string& topic_hex, MessageCallback cb) = 0;
    /// Drains any transport-internal inbound queue. The built-in spool and the
    /// live Delivery bridge override this; callback-only transports inherit a
    /// no-op.
    virtual std::size_t pollIncoming(std::string* error_out = nullptr) {
        (void)error_out;
        return 0;
    }
    /// True when this transport currently has an online path a caller may
    /// publish on. Callback-only transports inherit `true`; the shared-dir
    /// spool overrides it with its online switch and the live Delivery bridge
    /// with its availability probe.
    virtual bool isOnline() const { return true; }
};

/// One published wire message, kept verbatim for egress audits.
struct CapturedWireMessage {
    std::string sender_peer_id;
    std::string topic_hex;
    std::vector<std::uint8_t> wire_bytes;
};

/// A deterministic, in-process Delivery stand-in.
///
/// It exists so the no-plaintext-egress audit and the RLN message-count budget
/// are asserted against **real** wire bytes rather than a mock. An offline peer
/// neither sends nor receives until it is reconnected, which is what makes the
/// offline-partition half of the E2E meaningful.
///
/// Single-threaded on purpose: delivery is synchronous, so a callback that
/// publishes re-enters the bus through a queue instead of recursing.
class InMemoryMessagingBus {
public:
    InMemoryMessagingBus() = default;
    ~InMemoryMessagingBus() = default;

    InMemoryMessagingBus(const InMemoryMessagingBus&) = delete;
    InMemoryMessagingBus& operator=(const InMemoryMessagingBus&) = delete;

    /// Registers `peer_id` as online and returns its transport. The bus keeps
    /// the transport alive only through the caller's `unique_ptr`.
    std::unique_ptr<MessagingTransport> attachPeer(const std::string& peer_id);

    void setPeerOnline(const std::string& peer_id, bool online);
    bool isPeerOnline(const std::string& peer_id) const;

    /// Every message published by an online peer, in publication order.
    const std::vector<CapturedWireMessage>& capturedMessages() const { return captured_; }

private:
    friend class InMemoryPeerTransport;

    struct Subscription {
        std::string peer_id;
        std::string topic_hex;
        MessagingTransport::MessageCallback callback;
    };
    struct PendingMessage {
        std::string sender_peer_id;
        std::string topic_hex;
        std::vector<std::uint8_t> wire_bytes;
    };

    bool publishFrom(const std::string& peer_id, const std::string& topic_hex,
                     std::span<const std::uint8_t> wire_bytes, std::string& error_out);
    void subscribeFrom(const std::string& peer_id, const std::string& topic_hex,
                       MessagingTransport::MessageCallback callback);
    void drain();

    std::map<std::string, bool> online_;
    std::vector<Subscription> subscriptions_;
    std::vector<CapturedWireMessage> captured_;
    std::deque<PendingMessage> pending_;
    bool draining_ = false;
};

// ------------------------------------------------------------------- KDR1 ----

/// The wire-level Range-Based Set Reconciliation protocol.
///
/// A `KDR1` frame carries **no PHI**: only `(hlc, event_id)` sort keys and
/// 128-bit XOR range fingerprints. Every frame is signed by the sender's
/// Ed25519 key over `topic_id_hex`, and a peer whose key has been revoked
/// cannot drive reconciliation at all.
enum class RbsrMessageType : std::uint8_t {
    /// "What do you hold in `[lower, upper)`?" — plus our own `(count, fp128)`
    /// so an identical range costs exactly one round trip and zero replies.
    RangeReq = 0x01,
    /// The leaf exchange: the sorted keys this device holds in `[lower, upper)`.
    HaveKeys = 0x02,
    /// "Send me these event ids."
    NeedIds = 0x03,
};

struct RbsrMessage {
    RbsrMessageType type = RbsrMessageType::RangeReq;
    std::array<std::uint8_t, 32> sender_ed25519_pub{};
    /// 16 CSPRNG bytes minted once per catch-up session by the initiator and
    /// echoed by every responder for that session.
    std::array<std::uint8_t, 16> session_id{};
    /// Unix milliseconds at signing time. A frame whose timestamp is further
    /// than `kRbsrMaxClockSkewMs` from local wall time is refused, so a captured
    /// frame cannot be replayed days later.
    std::uint64_t timestamp_ms = 0;
    /// Monotonic per-engine outbound `KDR1` sequence number.
    std::uint32_t seq = 0;
    RbsrKey lower;
    bool has_lower = false;
    RbsrKey upper;
    bool has_upper = false;
    std::uint64_t count = 0;
    RbsrFingerprint fp{};
    std::vector<RbsrKey> keys;           ///< `HaveKeys`
    std::vector<std::string> event_ids;  ///< `NeedIds`
};

/// `KDR1` magic, as it appears in the first four bytes of a wire message.
constexpr std::size_t kRbsrMagicBytes = 4;
/// Set in every `KDR1` sequence number this version sends: "you may answer me
/// with `KDW1` frames". Earlier versions never read `seq`, so they ignore it.
constexpr std::uint32_t kRbsrFreshResendFlag = 0x80000000u;
/// `KDW1` = magic(4) + random(16) + an unchanged `KDS1` or `KDK1` frame.
///
/// A stored frame is byte-identical every time it is sent, and each bearer (and
/// KinDesk's own inbox) drops bytes it has seen before. A device that was on the
/// network before it was paired has already seen, and could not use, the whole
/// history, so a plain re-send would never reach it. The random prefix makes each
/// catch-up answer new; the inner frame is verified exactly as before.
constexpr std::size_t kResendHeaderBytes = 20;
/// Largest wall-clock difference a `KDR1` timestamp may have from local time.
constexpr std::uint64_t kRbsrMaxClockSkewMs = 60'000;
/// Bounded FIFO replay cache: the number of distinct `KDR1` frames remembered.
constexpr std::size_t kMaxRbsrReplayCache = 4096;
/// Default cap on replies (KDR1 or KDS1) one signer may trigger per window.
constexpr std::size_t kDefaultMaxRbsrRepliesPerWindow = 512;
/// Length of the tumbling rate-limit window, in milliseconds.
constexpr std::uint64_t kRbsrRateWindowMs = 10'000;

/// Serialises and signs one `KDR1` message. Refuses anything that would exceed
/// the Delivery budget, so an over-long frame never reaches the transport.
bool encodeRbsrMessage(const DeviceIdentity& signer, const std::string& topic_id_hex,
                       const RbsrMessage& message, std::vector<std::uint8_t>& wire_out,
                       std::string* error_out);

/// Parses, trust-checks and verifies one `KDR1` message.
///
/// Fails closed when the signer is not a *currently active* trusted peer — a
/// revoked device must not be able to steer reconciliation — or when the
/// signature does not verify under `expected_topic_id_hex`.
bool decodeAndVerifyRbsrMessage(const std::string& expected_topic_id_hex,
                                const TrustedPeerSet& trusted_peers,
                                std::span<const std::uint8_t> wire, RbsrMessage& out,
                                std::string* error_out);

// ------------------------------------------------------------ sync engine ----

/// Counters for one sync pass. Purely observational — no behaviour keys off
/// them, so a caller may accumulate across several passes.
struct SyncStats {
    std::size_t pulled = 0;
    std::size_t broadcast = 0;
    std::size_t received = 0;
    std::size_t applied = 0;
    std::size_t skipped = 0;
    std::size_t rejected = 0;
    std::size_t offloaded_blobs = 0;
    std::size_t compacted = 0;
};

class SyncEngine {
public:
    static constexpr std::size_t kMaxDeliveryMessageBytes = kindesk::kMaxDeliveryMessageBytes;
    static constexpr std::size_t kInlinePlaintextThresholdBytes =
        kindesk::kInlinePlaintextThresholdBytes;
    static constexpr std::size_t kSyncEnvelopePadQuantum = kindesk::kSyncEnvelopePadQuantum;
    static constexpr std::size_t kOffloadChunkPlaintextBytes =
        kindesk::kOffloadChunkPlaintextBytes;

    /// `supervisor` may be null only in pure seal/unseal unit tests; every
    /// method that needs the engine fails closed without one.
    SyncEngine(const EngineSupervisor* supervisor, const DeviceIdentity& identity,
               TrustedPeerSet& trusted_peers, EpochKeyring& keyring, std::uint32_t active_epoch,
               std::string topic_id_hex, SealedEventStore& store, StorageAdapter& storage,
               MessagingTransport& transport);
    ~SyncEngine();

    SyncEngine(const SyncEngine&) = delete;
    SyncEngine& operator=(const SyncEngine&) = delete;

    /// (Re)subscribes this engine to its topic. The constructor already does
    /// this; it is public so a caller that swaps transports can re-attach.
    void attachSubscription();

    /// Seals `event_json` under the active epoch's sync subkey and signs it
    /// into a `KDS1` frame. Oversize payloads are offloaded to Storage and
    /// replaced by a compact sealed pointer event; `*offloaded_out` reports it.
    bool sealAndSignEventJson(const std::string& event_id, const std::string& hlc,
                              const std::string& event_json, SignedSealedEvent& signed_out,
                              std::vector<std::uint8_t>& wire_out, bool* offloaded_out,
                              std::string& error_out);

    /// Verifies, opens and (for pointer events) re-fetches one wire frame.
    ///
    /// Fails closed on an untrusted signer, a bad signature, an epoch this
    /// device does not hold, a missing/corrupt Storage chunk, a size or digest
    /// mismatch, or event metadata that disagrees with the signed frame.
    bool verifyAndOpenWireFrame(std::span<const std::uint8_t> wire, SignedSealedEvent& signed_out,
                                SecretBytes& event_json_out, std::string& error_out);

    /// Pulls the engine's log from `store.lastPulledSeq()` and broadcasts every
    /// event this device has not already sealed.
    bool pullAndBroadcastLocalChanges(SyncStats& stats_out, std::string& error_out);

    /// Handles one inbound frame: verify, open, fold into the engine, index.
    ///
    /// A frame that fails verification, decryption or apply is counted in
    /// `stats_out->rejected` and reported through `false`; it never aborts a
    /// batch, so one hostile or corrupt frame cannot stall a whole catch-up.
    ///
    /// When `transient_out` is non-null it is set `true` only for a failure at
    /// the **apply stage** — after the frame fully verified and opened — such
    /// as the engine being unreachable, an invalid apply response, a missing
    /// per-event outcome, or an engine `"rejected"` outcome. Those may be
    /// retried. Every other failure (bad frame, untrusted or revoked sender,
    /// decrypt failure, indexing failure) is permanent and leaves it `false`.
    bool handleIncomingWireFrame(std::span<const std::uint8_t> wire, SyncStats* stats_out,
                                 std::string& error_out, bool* transient_out = nullptr);

    /// Handles one inbound `KDR1` reconciliation frame.
    bool handleIncomingRbsrFrame(std::span<const std::uint8_t> wire, SyncStats* stats_out,
                                 std::string& error_out);

    /// Retries frames whose apply stage failed transiently (the local engine
    /// was stopped or rejected the event) while the peer's re-sends were being
    /// dropped by the receive-side dedup caches.
    ///
    /// A no-op when the queue is empty, and otherwise at most once every
    /// `kPendingApplyRetryIntervalMs` on the steady clock; a fresh enqueue makes
    /// the next pass eligible immediately. Walks the queue oldest first through
    /// `handleIncomingWireFrame`, so trust and `hasEventId` are re-checked. A
    /// success or a permanent failure removes (and wipes) the entry; a transient
    /// failure keeps it and stops the pass. Returns how many entries applied.
    std::size_t retryPendingApplies(SyncStats& stats_out, std::string& error_out);

    /// Number of frames currently held for a retry. PHI-free.
    std::size_t pendingApplyCount() const { return pending_apply_.size(); }
    /// Number of frames dropped because the queue caps were exceeded. PHI-free.
    std::size_t pendingApplyDropped() const { return pending_apply_dropped_; }

    /// Moves every held frame out, oldest first, leaving the queue empty. The
    /// controller keeps them across a lock, which destroys this engine: the
    /// peer's re-sends would still be dropped by the dedup caches.
    std::vector<std::vector<std::uint8_t>> takePendingApplyFrames();
    /// Re-queues frames from `takePendingApplyFrames()` (sealed wire bytes, so
    /// every one is re-verified on retry). Frames that no longer parse are
    /// dropped.
    void restorePendingApplyFrames(std::vector<std::vector<std::uint8_t>> frames);

    /// Test-only seam: route the apply stage through `hook` instead of
    /// `EngineSupervisor::applySyncEventsJson`. Leaves production untouched
    /// when unset.
    void setApplyHookForTesting(
        std::function<bool(const std::string&, std::string&, std::string&)> hook) {
        apply_hook_ = std::move(hook);
    }
    /// Test-only seam: replace the steady clock used by the retry pacing.
    void setSteadyClockForTesting(std::function<std::uint64_t()> fn) {
        steady_now_ms_fn_ = std::move(fn);
    }
    /// Test-only seam: shrink the queue caps so overflow is exercised without
    /// minting a thousand frames.
    void setPendingApplyCapsForTesting(std::size_t max_frames, std::size_t max_bytes) {
        pending_apply_max_frames_ = max_frames;
        pending_apply_max_bytes_ = max_bytes;
    }

    /// Publishes a single root `KDR1` range request for `[-inf, +inf)`.
    ///
    /// That one message drives the whole catch-up: the replies bisect until both
    /// sides reach a leaf, the leaf key lists name the difference, and the
    /// missing `KDS1` frames are then published over the same transport. Nothing
    /// here ever peeks into another engine's memory.
    bool initiateCatchup(std::string& error_out);

    /// Invariant 10: drops sealed frames whose event id the engine no longer
    /// holds. Never decrypts anything.
    bool compactStoreWithEngine(std::size_t* removed_out, std::string& error_out);

    /// Range-Based Set Reconciliation against `peer`, in both directions.
    bool reconcileWithPeer(SyncEngine& peer, SyncStats& local_stats, SyncStats& peer_stats,
                           std::string& error_out);

    /// Moves to `new_key.epoch`, optionally revoking a device in the same step.
    ///
    /// When `revoked_ed25519_pub` is set, every frame this device already holds
    /// from that signer at an epoch below `new_key.epoch` has its
    /// `computeSignedFrameDigest` frozen into the roster entry: the removed
    /// device's genuine history stays verifiable, and nothing it seals after
    /// this point — at any epoch — is.
    bool rotateActiveEpoch(EpochKey new_key,
                           const std::array<std::uint8_t, 32>* revoked_ed25519_pub,
                           std::string& error_out);

    /// Caps how many replies (KDR1 or KDS1) a single signer may trigger within
    /// one `kRbsrRateWindowMs` window. `0` disables the limiter.
    void setMaxRbsrRepliesPerWindow(std::size_t max_replies) {
        max_rbsr_replies_per_window_ = max_replies;
    }

    /// Callback invoked for an authenticated `KDK1` frame addressed to this
    /// device. Returns false to reject the frame without recording it in the
    /// replay cache.
    using KeyUpdateCallback = std::function<bool(const KeyUpdateFrame&, std::string& error_out)>;
    void setKeyUpdateCallback(KeyUpdateCallback cb);

    /// Callback invoked for one authenticated `KDB1` backup pointer. Returns
    /// false to reject it (the controller owns the epoch/timestamp checks).
    using BackupPointerCallback =
        std::function<bool(const BackupPointerFrame&, std::string& error_out)>;
    void setBackupPointerCallback(BackupPointerCallback cb);

    /// Handles one inbound `KDB1` frame: verifies the outer signature and trust,
    /// drops this device's own echo, then hands the frame to the controller.
    bool handleIncomingBackupPointerFrame(std::span<const std::uint8_t> wire,
                                          SyncStats* stats_out, std::string& error_out);

    /// Seals and publishes this device's own `KDB1` pointer at `epoch` with the
    /// supplied wall-clock `timestamp_ms`.
    ///
    /// Only a frame this device signs is ever emitted, so a received pointer is
    /// never relayed. Fails closed when this device does not hold `epoch`.
    bool publishBackupPointer(std::uint32_t epoch, const std::string& manifest_cid,
                              const std::string& recovery_wrap_cid,
                              std::uint64_t timestamp_ms, std::string& error_out);

    /// PHI-free count of inbound `KDB1` frames this engine rejected. Purely
    /// observational; exposed for the unauthenticated status document.
    std::uint64_t kdb1RejectedCount() const { return kdb1_rejected_; }

    /// Moves this engine to `epoch` after a validated keyring update made the
    /// key available. Requires `epoch > active_epoch_`.
    bool adoptActiveEpoch(std::uint32_t epoch, std::string& error_out);

    /// Installs the household's offline-authority public key used to verify
    /// `KDK1` rotation attestations.
    void setHouseholdAuthorityPublicKey(const std::array<std::uint8_t, 32>& authority_pub) {
        authority_pub_ = authority_pub;
    }

    /// Handles one inbound `KDK1` frame: verifies the outer and authority
    /// signatures, drops frames for other devices, drops revoked/non-active
    /// senders, de-duplicates and hands the payload to the key-update callback.
    bool handleIncomingKeyUpdateFrame(std::span<const std::uint8_t> wire, SyncStats* stats_out,
                                      std::string& error_out);

    /// Seals and publishes a `KDK1` update for every currently-active peer
    /// (never a revoked one), persisting each frame for offline catch-up.
    ///
    /// An over-size `KDP2` (large revocation roster) is offloaded to Storage
    /// as an already-sealed blob and referenced from the frame instead of
    /// failing the rotation. `peers_pushed_out` counts immediate publishes,
    /// `peers_pending_out` frames persisted for offline catch-up, and
    /// `peers_failed_out` peers that could not be sealed/offloaded/persisted.
    bool distributeEpochKeyUpdates(const SecretKey32& authority_seed,
                                   const std::string& recovery_wrap_cid,
                                   std::span<const std::uint8_t> recovery_wrap_bytes,
                                   std::size_t& peers_pushed_out,
                                   std::size_t& peers_pending_out,
                                   std::size_t& peers_failed_out, std::string& error_out);

    std::uint32_t activeEpoch() const { return active_epoch_; }
    const std::string& topicIdHex() const { return topic_id_hex_; }
    const SealedEventStore& store() const { return store_; }
    bool isConfigured() const { return configured_; }
    /// The last non-fatal error a sync pass recorded (for example an event that
    /// could not be sealed). A pass that skipped work still returns `true`.
    const std::string& lastError() const { return last_error_; }

private:
    bool openVerifiedFrame(const SignedSealedEvent& signed_ev, SecretBytes& event_json_out,
                           std::string& error_out, bool* transient_out = nullptr) const;
    /// Re-sends stored wire bytes, wrapped in `KDW1` when the peer accepts it.
    bool publishResend(std::span<const std::uint8_t> wire, std::string& error_out);
    bool publishStoredEvent(const std::string& event_id, std::string& error_out);
    bool publishRbsr(const RbsrMessage& message, std::string& error_out);
    bool onRbsrRangeReq(const RbsrMessage& message, std::string& error_out);
    bool onRbsrHaveKeys(const RbsrMessage& message, std::string& error_out);
    bool onRbsrNeedIds(const RbsrMessage& message, std::string& error_out);
    /// Charges one reply against `signer`'s rate-limit budget. False when the
    /// budget is exhausted, in which case the caller must not publish.
    bool chargeRbsrReplyBudget(const std::array<std::uint8_t, 32>& signer);
    /// Records `digest` in the bounded replay cache; false when already seen.
    bool rememberRbsrFrame(const std::array<std::uint8_t, 32>& digest);
    /// Holds one verified frame whose apply stage failed transiently, keyed by
    /// event id so the same event is only ever held once.
    struct PendingApply {
        std::string event_id;
        std::vector<std::uint8_t> wire;
        /// True after a retry found one or more chunks still missing: this
        /// entry must not hold up others and is retried as soon as a blob
        /// completes rather than waiting out the generic pacing interval.
        bool waiting_for_blobs = false;
    };
    /// Adds (or refreshes) one pending retry, dropping the oldest entries when
    /// the frame or byte cap would be exceeded. Never logs frame contents.
    void enqueuePendingApply(const std::string& event_id, std::span<const std::uint8_t> wire);
    /// Wipes and removes the oldest queued frame (no dropped counter change).
    void removeOldestPendingApply();
    /// Overflow variant of `removeOldestPendingApply()` that also counts the
    /// drop in `pending_apply_dropped_`.
    void dropOldestPendingApply();
    /// Steady-clock milliseconds, from the injected test clock when set.
    std::uint64_t currentSteadyMs() const;
    /// The apply stage: the injected test hook when set, else the supervisor.
    bool applyEventJson(const std::string& body, std::string& response_out,
                        std::string& error_out);

    const EngineSupervisor* supervisor_;
    const DeviceIdentity& identity_;
    TrustedPeerSet& trusted_peers_;
    EpochKeyring& keyring_;
    std::uint32_t active_epoch_;
    std::string topic_id_hex_;
    SealedEventStore& store_;
    StorageAdapter& storage_;
    MessagingTransport& transport_;
    /// Held only by this engine; the subscription callback keeps a weak
    /// reference, so a frame delivered after destruction is a no-op.
    std::shared_ptr<bool> alive_;
    std::string last_error_;
    bool configured_ = false;
    bool subscribed_ = false;

    /// Monotonic outbound `KDR1` sequence number.
    std::uint32_t rbsr_seq_ = 0;
    /// The peer being answered understands `KDW1`; only set during a reply.
    bool reply_fresh_ = false;
    /// The session id this engine minted for the catch-up it initiated.
    std::array<std::uint8_t, 16> initiated_session_id_{};
    /// The session id of the inbound frame currently being answered, so a
    /// responder echoes the initiator's session instead of minting its own.
    std::array<std::uint8_t, 16> response_session_id_{};
    bool has_response_session_ = false;
    /// Bounded FIFO replay cache over `SHA-256(raw KDR1 wire)`.
    std::deque<std::array<std::uint8_t, 32>> rbsr_replay_order_;
    std::set<std::array<std::uint8_t, 32>> rbsr_replay_seen_;
    /// Per-signer reply budgets: window start (ms) and replies charged in it.
    struct RateWindow {
        std::uint64_t window_start_ms = 0;
        std::size_t charged = 0;
    };
    std::map<std::array<std::uint8_t, 32>, RateWindow> rbsr_rate_;
    std::size_t max_rbsr_replies_per_window_ = kDefaultMaxRbsrRepliesPerWindow;
    /// The signer whose inbound frame is currently driving replies, or null.
    const std::array<std::uint8_t, 32>* rbsr_reply_signer_ = nullptr;
    /// Stats sink for the inbound frame currently being handled.
    SyncStats* active_stats_ = nullptr;
    /// Key-update adoption sink, installed by the household controller.
    KeyUpdateCallback key_update_callback_;
    /// Household rotation-authority Ed25519 public key (`KDP2` v2 / `KDK1` v2).
    std::array<std::uint8_t, 32> authority_pub_{};
    /// Bounded FIFO replay cache over `SHA-256(raw KDK1 wire)`.
    std::deque<std::array<std::uint8_t, 32>> kdk_replay_order_;
    std::set<std::array<std::uint8_t, 32>> kdk_replay_seen_;
    /// Backup-pointer adoption sink, installed by the household controller.
    BackupPointerCallback backup_pointer_callback_;
    /// PHI-free count of rejected `KDB1` frames (decode, trust or callback).
    std::uint64_t kdb1_rejected_ = 0;

    /// Bounded in-memory pending-apply queue, oldest first. Holds only sealed
    /// wire bytes, keyed by event id; every byte is wiped as it leaves. Lives
    /// and dies with the engine, so a lock (which destroys the engine) also
    /// clears it — the peer's later catch-up repairs the gap by then.
    std::deque<PendingApply> pending_apply_;
    std::set<std::string> pending_apply_ids_;
    std::size_t pending_apply_bytes_ = 0;
    std::size_t pending_apply_dropped_ = 0;
    /// Effective caps; production defaults, shrinkable in tests.
    std::size_t pending_apply_max_frames_ = kMaxPendingApplyFrames;
    std::size_t pending_apply_max_bytes_ = kMaxPendingApplyBytes;
    /// Steady-clock pacing: the last retry pass and whether a fresh enqueue
    /// has made the next pass immediately eligible.
    std::uint64_t last_pending_apply_ms_ = 0;
    bool pending_apply_ready_ = true;
    /// Test-only overrides; empty in production.
    std::function<bool(const std::string&, std::string&, std::string&)> apply_hook_;
    std::function<std::uint64_t()> steady_now_ms_fn_;
};

}  // namespace kindesk
