// Phase-3a PHI-free sealed-event index and Range-Based Set Reconciliation.
//
// §3.2: `kindesk_core` never opens `kindesk.db`; it keeps its own index of
// (event id, HLC, sealed bytes) for `loam-sync`'s `allEvents()` / `append()` and
// for RBSR. This file is that index.
//
// Two properties are structural, not conventional:
//
//  * **No plaintext ever lands here.** A `SignedSealedEvent` holds a KDL1
//    ciphertext envelope; the on-disk file is the sealed `KDS1` wire frame and
//    its name is `SHA-256(event_id)`, so neither the bytes nor the directory
//    listing disclose an event. Invariant-10 compaction therefore works by
//    event id alone, without the core ever decrypting anything.
//  * **Reconciliation never touches the events.** RBSR compares 128-bit XOR
//    fingerprints of `(hlc, event_id)` pairs, so the wire traffic of a catch-up
//    reveals set membership and nothing else.
#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <map>
#include <span>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include "device_identity.hpp"

namespace kindesk {

/// The RBSR sort key: strict total order on `(hlc, event_id)`.
///
/// Ordering by HLC first means a range split follows causal time, so a peer
/// that is behind in one half of the timeline does not force the other half to
/// be re-examined.
struct RbsrKey {
    std::string hlc;
    std::string event_id;

    friend bool operator<(const RbsrKey& lhs, const RbsrKey& rhs) {
        if (lhs.hlc != rhs.hlc) {
            return lhs.hlc < rhs.hlc;
        }
        return lhs.event_id < rhs.event_id;
    }
    friend bool operator==(const RbsrKey& lhs, const RbsrKey& rhs) {
        return lhs.hlc == rhs.hlc && lhs.event_id == rhs.event_id;
    }
};

/// 128-bit XOR-sum fingerprint of a range.
using RbsrFingerprint = std::array<std::uint8_t, 16>;

/// One range summary: a half-open `[lower, upper)` window where a null bound
/// means unbounded on that side.
struct RbsrRangeSummary {
    RbsrKey lower;
    bool has_lower = false;
    RbsrKey upper;
    bool has_upper = false;
    std::uint64_t count = 0;
    RbsrFingerprint fp{};
};

/// The per-item fingerprint: the first 16 bytes of
/// `SHA-256("kindesk:rbsr:v1:" || hlc || 0x1f || event_id)`.
RbsrFingerprint rbsrItemFingerprint(const RbsrKey& key);

class SealedEventStore {
public:
    /// Ranges at or below this size are exchanged as leaf key lists instead of
    /// being bisected further.
    static constexpr std::size_t kRbsrLeafThreshold = 16;

    SealedEventStore() = default;

    /// Adopts `dir_path` as a private 0700 directory and loads whatever is
    /// already there. Every file is re-parsed and re-bound to its hashed
    /// filename; anything that fails validation is refused, not half-loaded.
    bool open(const std::string& dir_path, std::string* error_out);

    /// Adds `ev`. Idempotent by `event_id`: a duplicate is a no-op that still
    /// returns true, which is what `POST /sync/apply` retries rely on.
    ///
    /// A purged event id is ignored cleanly — the frame is neither indexed nor
    /// written to disk — so a stale peer replaying a pre-hard-delete frame can
    /// never resurrect it into this device's index or back onto the wire.
    bool put(const SignedSealedEvent& ev, std::string* error_out);

    /// Records `event_id` as purged and persists `state.bin`. Returns false
    /// (leaving the in-memory set unchanged) when the id is unusable or the
    /// state file cannot be written.
    bool markPurged(const std::string& event_id, std::string* error_out);
    bool isPurged(const std::string& event_id) const;
    std::size_t purgedCount() const { return purged_event_ids_.size(); }

    bool hasEventId(const std::string& event_id) const;
    /// Pointer into the store; invalidated by `put()` of a new event and by
    /// `compactRetainingEventIds()`.
    const SignedSealedEvent* findByEventId(const std::string& event_id) const;
    std::size_t size() const { return by_key_.size(); }

    std::int64_t lastPulledSeq() const { return last_pulled_seq_; }
    bool setLastPulledSeq(std::int64_t seq, std::string* error_out);
    std::uint32_t minAllowedEpoch() const { return min_allowed_epoch_; }
    bool setMinAllowedEpoch(std::uint32_t epoch, std::string* error_out);

    /// Persisted outbound `KDK1` key-update frames, one per recipient device.
    ///
    /// Each frame is sealed ciphertext addressed to a single device and stored
    /// in `<dir_path_>/kdk_<recipient_device_id>.kdk1` (0600, atomic). Keeping
    /// it across restarts is what lets an offline peer receive an epoch
    /// rotation when it reconnects.
    bool putKeyUpdate(const std::string& recipient_device_id,
                      std::span<const std::uint8_t> wire, std::string* error_out);
    /// Pointer into the store; invalidated by `putKeyUpdate()` / `removeKeyUpdate()`.
    const std::vector<std::uint8_t>* findKeyUpdate(const std::string& recipient_device_id) const;
    bool removeKeyUpdate(const std::string& recipient_device_id, std::string* error_out);
    std::size_t keyUpdateCount() const { return key_updates_.size(); }

    /// Invariant 10: drops every event whose id is not in `live_ids`, together
    /// with its sealed file. Never decrypts. Returns the number removed.
    ///
    /// Every dropped id is recorded in the persisted purged set, so a later
    /// `put()` of the same id is a no-op rather than a resurrection.
    std::size_t compactRetainingEventIds(const std::unordered_set<std::string>& live_ids,
                                         std::string* error_out);

    /// Count and XOR fingerprint of `[lower, upper)`; null bounds are infinite.
    RbsrRangeSummary summarizeRange(const RbsrKey* lower, const RbsrKey* upper) const;
    /// Every key in `[lower, upper)`, ascending.
    std::vector<RbsrKey> keysInRange(const RbsrKey* lower, const RbsrKey* upper) const;
    /// The deterministic median key of `[lower, upper)`, for bisection.
    /// Returns false when the range holds `kRbsrLeafThreshold` keys or fewer.
    bool splitRange(const RbsrKey* lower, const RbsrKey* upper, RbsrKey& midpoint_out) const;

    /// The exact symmetric difference between two stores, plus the traffic it
    /// cost — the number the RLN budget is actually spent against.
    struct RbsrDiff {
        std::vector<std::string> missing_on_a;  // present in `b`, absent from `a`
        std::vector<std::string> missing_on_b;  // present in `a`, absent from `b`
        std::size_t round_trips = 0;            // ranges examined
        std::size_t messages_exchanged = 0;     // summaries + leaf key lists sent
    };

    /// Pure RBSR driver over `summarizeRange` / `splitRange` / `keysInRange`.
    ///
    /// It reads nothing but key material, so the same code path is used by the
    /// unit tests and by `SyncEngine`, and the message count asserted in a test
    /// is the message count a real catch-up would spend.
    static RbsrDiff reconcileStores(const SealedEventStore& a, const SealedEventStore& b);

private:
    using EntryMap = std::map<RbsrKey, SignedSealedEvent>;

    EntryMap::const_iterator rangeBegin(const RbsrKey* lower) const;
    EntryMap::const_iterator rangeEnd(const RbsrKey* upper) const;
    std::string framePathFor(const std::string& event_id) const;
    std::string keyUpdatePathFor(const std::string& recipient_device_id) const;
    bool persistFrame(const SignedSealedEvent& ev, std::string* error_out);
    bool persistState(std::string* error_out) const;
    bool loadState(std::string* error_out);
    bool loadFrames(std::string* error_out);
    bool loadKeyUpdates(std::string* error_out);

    EntryMap by_key_;
    std::unordered_map<std::string, RbsrKey> key_by_event_id_;
    /// Event ids this device has hard-deleted out of its index. Persisted in
    /// `state.bin`, because a frame replayed after a compaction must stay dead
    /// across a restart too.
    std::unordered_set<std::string> purged_event_ids_;
    std::int64_t last_pulled_seq_ = 0;
    std::uint32_t min_allowed_epoch_ = 1;
    std::map<std::string, std::vector<std::uint8_t>> key_updates_;
    std::string dir_path_;
};

}  // namespace kindesk
