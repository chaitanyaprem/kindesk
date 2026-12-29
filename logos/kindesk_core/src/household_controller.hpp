// Phase-4 stateful household controller for kindesk_core.
//
// `HouseholdController` is the single object a Logos host holds to drive a
// household: local passphrase auth, the encrypted local device state, pairing,
// epoch rotation, encrypted backup/restore and the encrypted sync engine. It
// owns the pieces Phase 3 built and enforces the rules Phase 3 left to a
// caller:
//
//  * **The passphrase is the only thing that opens local state.**
//    `household_auth.json` stores a random salt and a 32-byte verifier — never
//    the passphrase and never a key. `keyring_state.kdl1` is a
//    `EnvelopeKind::LocalKeyringState` KDL1 envelope sealed under a wrap SubKey
//    derived from the passphrase with PBKDF2-HMAC-SHA256 + HKDF-SHA256.
//  * **The `HouseholdRootKey` is never persisted.** It exists only inside
//    `initializeHousehold()` (long enough to mint epoch 1 and the recovery
//    wrap) and inside `rotateEpoch()` / `restoreFromRecoveryPhrase()` (long
//    enough to seal or open a recovery wrap), and is wiped before the call
//    returns. A device that is removed at epoch N therefore holds no material
//    from which epoch N+1 could be derived.
//  * **Every authenticated operation needs a live session token.** The token is
//    32 CSPRNG bytes rendered as 64 lowercase hex characters, lives in RAM
//    only, is compared in constant time, and expires after
//    `session_idle_timeout_ms` of inactivity — at which point the controller
//    locks itself and wipes every key it holds.
//  * **Unauthenticated status is PHI-free and secret-free.** When locked, the
//    device id is absent and every count is zero; `joined` reports `false`
//    because a locked controller cannot know it without decrypting local state.
#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <functional>
#include <map>
#include <memory>
#include <mutex>
#include <span>
#include <string>
#include <vector>

#include "backup_manager.hpp"
#include "crypto.hpp"
#include "device_identity.hpp"
#include "engine_supervisor.hpp"
#include "file_frames.hpp"
#include "logos_adapters.hpp"
#include "pairing_rendezvous.hpp"
#include "storage_adapter.hpp"
#include "sync_engine.hpp"
#include "sync_store.hpp"

namespace kindesk {

/// Result of one token-free background auto-sync entry point.
///
///  * `Ran`         — the work completed (at least the poll/pull pass).
///  * `Locked`      — no live session (locked or idle-expired); nothing touched.
///  * `NotJoined`   — unlocked but this device is not in a household yet.
///  * `Unavailable` — no sync engine or transport is attached.
///  * `EngineStopped` — unlocked and joined, but the local engine process is not
///                     running. Inbound frames are still polled (and queued for
///                     retry); only the local pull pass was skipped.
///  * `Error`       — the work started but failed; see `error_out`.
enum class AutoSyncOutcome { Ran, Locked, NotJoined, Unavailable, EngineStopped, Error };

/// Spec A4: the read-only, session-authenticated view of the active pairing
/// session. Never carries a code, a SAS or a key outside the session that is
/// authenticated to the caller that started it.
struct PairingStatus {
    /// "none" | "host" | "joiner".
    std::string role = "none";
    /// Machine name: none | sent_hello | waiting_for_joiner | sas_shown |
    /// host_confirmed | joiner_confirmed | invite_sent | confirmed | done | failed.
    std::string state = "none";
    std::string sas;
    std::string code;
    std::uint64_t expires_in_s = 0;
    std::string peer_device_id;
    std::string message;
};

struct HouseholdControllerConfig {
    /// Private 0700 directory holding `household_auth.json`,
    /// `keyring_state.kdl1` and `sync_store/`.
    std::string state_dir;
    /// Private 0700 directory used by the built-in `LocalDirStorageAdapter`
    /// when no external `StorageAdapter*` is injected.
    std::string storage_dir;
    /// Spool directory for the built-in `SharedDirMessagingTransport` when no
    /// external `MessagingTransport*` is injected. Empty means no transport,
    /// and every sync call then fails closed.
    std::string transport_dir;
    /// PBKDF2-HMAC-SHA256 iterations for the local passphrase KDF. Must be at
    /// least `kMinPassphraseKdfIterations`.
    std::uint32_t kdf_iterations = kDefaultPassphraseKdfIterations;
    /// Idle session lifetime in milliseconds (15 minutes).
    std::uint64_t session_idle_timeout_ms = 900'000;
    /// Consecutive failed unlocks before the controller locks itself out.
    std::uint32_t max_auth_failures = 5;
    /// Lockout duration in milliseconds once `max_auth_failures` is reached.
    std::uint64_t lockout_window_ms = 300'000;
    /// Injectable clock (milliseconds). Defaults to the system clock; tests
    /// inject a deterministic one so idle expiry and lockout windows are exact.
    std::function<std::uint64_t()> now_ms_fn;
};

class HouseholdController {
public:
    /// `supervisor` may be null; backup and every sync path then fails closed.
    /// `external_storage` / `external_transport` must outlive this controller
    /// when non-null; the controller never owns them. `external_sync_storage`
    /// (Spec B3) is used ONLY to build `SyncEngine`; backup, restore and
    /// pairing keep `external_storage`. Null means the normal adapter.
    explicit HouseholdController(HouseholdControllerConfig config,
                                 const EngineSupervisor* supervisor = nullptr,
                                 StorageAdapter* external_storage = nullptr,
                                 MessagingTransport* external_transport = nullptr,
                                 StorageAdapter* external_sync_storage = nullptr);
    /// Locks the session and wipes every key, token and plaintext buffer.
    ~HouseholdController();

    HouseholdController(const HouseholdController&) = delete;
    HouseholdController& operator=(const HouseholdController&) = delete;
    HouseholdController(HouseholdController&&) = delete;
    HouseholdController& operator=(HouseholdController&&) = delete;

    // ------------------------------------------------ unauthenticated ------

    /// True once `household_auth.json` exists. Never decrypts anything.
    bool isInitialized() const;
    /// True while a session token is live in RAM. An idle session is expired
    /// (and every key wiped) by this call, so it is deliberately not `const`.
    bool isUnlocked();
    /// `{"initialized":…,"joined":…,"unlocked":…,"locked_out":…,"failed_attempts":…}`
    std::string authStatusJson();
    /// `{"initialized":…,"joined":…,"unlocked":…,"active_epoch":…,
    ///   "trusted_peers_active":…,"trusted_peers_revoked":…,"stored_frames":…,
    ///   "purged_ids":…,"last_pulled_seq":…,"has_latest_backup":…,
    ///   "latest_backup_available":…,"latest_backup_age_ms":…,
    ///   "latest_backup_epoch":…,"kdb1_rejected":…}`
    ///
    /// `device_id` is never emitted here: this document is unauthenticated, and
    /// the device id is only ever handed out through the authenticated
    /// `getDevicePublicIdentity()`. The backup-pointer fields are PHI-free and
    /// CID-free: they carry only availability, age, epoch and rejection count.
    std::string syncStatusJson();

    // ------------------------------------------- lifecycle / init / auth --

    /// Creates a brand-new household on this device.
    ///
    /// Generates a `HouseholdRootKey`, a random `EpochKey(1)` and a
    /// `DeviceIdentity`, seals epoch 1 for recovery and uploads the wrap to
    /// Storage (`recovery_wrap_cid_out`), writes `household_auth.json` and the
    /// encrypted `keyring_state.kdl1`, and starts an unlocked session.
    ///
    /// `recovery_phrase_out` is the only time the 24 words are ever produced;
    /// the caller MUST `wipeString()` it after displaying it. The
    /// `HouseholdRootKey` is wiped before this call returns.
    ///
    /// Fails closed when a household already exists or the passphrase is
    /// shorter than `EngineSupervisor::kMinPassphraseLength`.
    bool initializeHousehold(const std::string& passphrase, std::string& session_token_out,
                             std::string& recovery_phrase_out, std::string& recovery_wrap_cid_out,
                             std::string& error_out);

    /// Creates a not-yet-joined device: a `DeviceIdentity` and local auth, with
    /// `joined = false` and no epoch key. Pairing later fills the household
    /// state in through `acceptPairingInvite()`.
    bool prepareJoinerIdentity(const std::string& passphrase, std::string& session_token_out,
                               std::string& error_out);

    /// Verifies `passphrase` in constant time and opens an unlocked session.
    ///
    /// A mismatch increments the consecutive-failure counter; reaching
    /// `max_auth_failures` locks the controller out for `lockout_window_ms`.
    /// Success resets the counter, decrypts local state, and — when the device
    /// is joined — opens the `SealedEventStore` and wires the `SyncEngine`.
    bool unlockSession(const std::string& passphrase, std::string& session_token_out,
                       std::string& error_out);

    /// Ends the session identified by `session_token`, wiping every key.
    bool lockSession(const std::string& session_token, std::string& error_out);

    /// Locks without a token: the internal shutdown / host-stop path.
    void forceLock();

    // ------------------------------------------ authenticated operations ---

    bool getDevicePublicIdentity(const std::string& session_token, std::string& device_id_out,
                                 std::string& ed25519_pub_hex_out,
                                 std::string& x25519_pub_hex_out, std::string& error_out);

    /// Adds (or replaces) a trusted peer by its two public keys.
    bool addTrustedPeer(const std::string& session_token, const std::string& ed25519_pub_hex,
                        const std::string& x25519_pub_hex, std::string& error_out);

    /// Seals the full keyring, topic id and roster to one invitee (`KDP2`).
    /// `invite_hex_out` is lowercase hex, so it survives any transport without
    /// base64 ambiguity.
    bool createPairingInvite(const std::string& session_token,
                             const std::string& invitee_x25519_pub_hex,
                             std::string& invite_hex_out, std::string& sender_ed25519_pub_hex_out,
                             std::string& error_out);

    /// Opens a `KDP2` invite and adopts the household state it carries.
    ///
    /// Also accepts a `KDP2` update on an already-joined device (a new epoch and
    /// a revocation propagated by a currently-active trusted sender); the
    /// sender gate lives in `unsealKeyringInvite()`.
    bool acceptPairingInvite(const std::string& session_token,
                             const std::string& sender_ed25519_pub_hex,
                             const std::string& invite_hex, std::string& error_out);

    /// Mints `active_epoch + 1`, optionally revoking a device in the same step.
    ///
    /// The recovery phrase is required: it is parsed into a transient
    /// `HouseholdRootKey`, checked against the local topic id in constant time
    /// (so another household's phrase is refused), used to seal the new epoch
    /// key for recovery, and wiped before returning.
    bool rotateEpoch(const std::string& session_token, const std::string& recovery_phrase,
                     const std::string& revoked_ed25519_pub_hex_or_empty,
                     std::uint32_t& new_epoch_out, std::string& recovery_wrap_cid_out,
                     std::string& error_out);
    /// Same as above, also reporting how many active peers received the `KDK1`
    /// rotation update immediately and how many remain pending for reconnect.
    bool rotateEpoch(const std::string& session_token, const std::string& recovery_phrase,
                     const std::string& revoked_ed25519_pub_hex_or_empty,
                     std::uint32_t& new_epoch_out, std::string& recovery_wrap_cid_out,
                     std::size_t& peers_pushed_out, std::size_t& peers_pending_out,
                     std::string& error_out);
    /// Same as above, also reporting peers whose rotation update could not be
    /// sealed, offloaded or persisted.
    bool rotateEpoch(const std::string& session_token, const std::string& recovery_phrase,
                     const std::string& revoked_ed25519_pub_hex_or_empty,
                     std::uint32_t& new_epoch_out, std::string& recovery_wrap_cid_out,
                     std::size_t& peers_pushed_out, std::size_t& peers_pending_out,
                     std::size_t& peers_failed_out, std::string& error_out);

    /// Backs the running engine up under the *device* keyring (never a
    /// root-derived key), seeding dedup from the previous manifest.
    bool createBackup(const std::string& session_token, BackupResult& result_out,
                      std::string& recovery_wrap_cid_out, std::string& error_out);

    /// Restores `manifest_cid` into `target_dir` using only the 24-word phrase
    /// and the recovery wraps.
    ///
    /// Fails closed when `recovery_wrap_cids` is empty or does not carry the
    /// manifest's epoch: epoch isolation is enforced, never bypassed by a
    /// deterministic root-derived fallback.
    bool restoreFromRecoveryPhrase(const std::string& session_token,
                                   const std::string& manifest_cid,
                                   const std::vector<std::string>& recovery_wrap_cids,
                                   const std::string& recovery_phrase,
                                   std::uint32_t min_allowed_epoch, const std::string& target_dir,
                                   RestoreResult& result_out, std::string& error_out);

    /// Saves the running engine's vault as one encrypted file that opens with
    /// the recovery phrase alone. `staging_dir` is a private scratch folder on
    /// this device; the caller removes it afterwards, also on failure.
    ///
    /// Sets `needs_phrase_out` when this device does not hold the recovery wrap
    /// (a paired device often doesn't); call again with the phrase.
    bool saveBackupFile(const std::string& session_token, const std::string& dest_path,
                        const std::string& staging_dir, const std::string& recovery_phrase,
                        bool& needs_phrase_out, BackupResult& result_out,
                        std::uint64_t& bytes_out, std::string& error_out);

    /// Restores directly from a `.kindesk-backup` file using only the file and
    /// the 24-word recovery phrase.
    bool restoreFromBackupFile(const std::string& session_token, const std::string& file_path,
                               const std::string& recovery_phrase, std::uint32_t min_allowed_epoch,
                               const std::string& target_dir, RestoreResult& result_out,
                               std::string& error_out);

    /// Call with the engine stopped, just before a restored vault replaces the
    /// live one. Without it, edits made after the restore are never sent.
    bool prepareForVaultReplacement(std::string& error_out);

    /// Pulls local changes from the engine and broadcasts them.
    bool syncPullAndBroadcast(const std::string& session_token, SyncStats& stats_out,
                              std::string& error_out);
    /// Publishes one root `KDR1` range request to start a catch-up.
    bool syncInitiateCatchup(const std::string& session_token, std::string& error_out);
    /// Polls the built-in `SharedDirMessagingTransport`; delivers 0 frames when
    /// an external transport is injected (the host owns delivery there).
    bool syncPollIncoming(const std::string& session_token, std::size_t& frames_delivered_out,
                          std::string& error_out);
    /// Invariant 10: drops sealed frames the engine no longer holds.
    bool syncCompact(const std::string& session_token, std::size_t& removed_out,
                     std::string& error_out);
    bool getRecoveryWrapCids(const std::string& session_token,
                             std::map<std::uint32_t, std::string>& out, std::string& error_out);
    /// Online/offline switch for the built-in shared-dir transport.
    bool setTransportOnline(const std::string& session_token, bool online,
                            std::string& error_out);

    /// Session-authenticated latest-backup pointer. Returns
    /// `{"ok":true,"available":true,"manifest_cid":…,"recovery_wrap_cid":…,
    ///   "epoch":N,"age_ms":N,"from_this_device":bool}` or
    /// `{"ok":true,"available":false}`. The CIDs are only ever returned by
    /// this session-authenticated call.
    bool latestBackupJson(const std::string& session_token, std::string& json_out,
                          std::string& error_out);

    // ------------------------------------------- one-step pairing (A4) ------

    /// Starts the host half of a pairing rendezvous. Requires a joined,
    /// currently active device. `code_out` is `KDP-XXXX-XXXX-XXXX`, `link_out`
    /// is the `kindesk://pair?c=…` form.
    bool startPairingHost(const std::string& session_token, std::string& code_out,
                          std::string& link_out, std::uint64_t& expires_in_s_out,
                          std::string& error_out);
    /// Starts the joiner half from a code or link. Requires an unlocked device
    /// that is not joined.
    bool joinPairingByCode(const std::string& session_token, const std::string& code_input,
                           std::string& error_out);
    /// Answers the SAS prompt on whichever role is active.
    bool confirmPairingSas(const std::string& session_token, bool match, std::string& error_out);
    /// Cancels any active pairing session and wipes it.
    bool cancelPairing(const std::string& session_token, std::string& error_out);
    /// Drains the transport, runs retransmits/TTL and reports the session.
    bool pairingStatus(const std::string& session_token, PairingStatus& out, std::string& error_out);

    /// The live sync engine, or null when locked. For tests and host wiring.
    SyncEngine* syncEngineForTesting();

    /// Test-only seam (mirrors `syncEngineForTesting`): seeds the in-memory
    /// latest-backup pointer without a running engine, so the inbound,
    /// persistence and re-publish paths can be exercised without starting the
    /// Python engine. It does not persist and the host never calls it.
    void seedLatestBackupForTesting(const std::string& manifest_cid,
                                    const std::string& recovery_wrap_cid, std::uint32_t epoch,
                                    std::uint64_t timestamp_ms,
                                    const std::string& from_device_id);

    // ------------------------------------------ background auto-sync --------

    /// Token-free background tick: polls inbound frames, pulls and broadcasts
    /// local changes, then polls again — the host's manual `syncNow` pass, under
    /// one lock. Takes `mu_`, but **never refreshes the idle timer**, so a host
    /// polling on a timer can never keep an idle session (and its keys) alive.
    ///
    /// `transport_available_out` reports whether the transport currently has an
    /// online path. Polled-frame counts are folded into `stats_out.received`.
    AutoSyncOutcome autoSyncTick(SyncStats& stats_out, bool& transport_available_out,
                                 std::string& error_out);

    /// Token-free background catch-up: publishes one root `KDR1` range request
    /// for frames missed while a peer slept. Same lock and idle gating as
    /// `autoSyncTick`.
    AutoSyncOutcome autoSyncCatchup(std::string& error_out);

    /// Someone used the browser app `idle_ms` ago: that counts as using KinDesk,
    /// so the session lives on from then. Never revives an expired session and
    /// never moves the last activity backwards.
    void noteBrowserUse(std::uint64_t idle_ms);

    /// Spec B1c: token-free file-sync readiness. `Ran` only while the session
    /// is live (never refreshed), the device is joined, and the engine runs.
    AutoSyncOutcome fileSyncReady(std::string& lan_topic_out, std::string& own_pub_hex_out,
                                  std::uint64_t& session_gen_out);

    /// Seal one KDF1 plaintext under the current session's file subkey. Fails
    /// when locked or when `session_gen` is not the current generation.
    bool sealFileFrame(std::uint64_t session_gen,
                       const std::array<std::uint8_t, kFileRequestIdBytes>& request_id,
                       std::span<const std::uint8_t> plaintext,
                       std::vector<std::uint8_t>& wire_out, std::string& error_out);

    /// Verify, unseal and decode one KDF1 frame under the current session.
    bool openFileFrame(std::uint64_t session_gen, std::span<const std::uint8_t> wire,
                       OpenedFileFrame& out, std::string& error_out);

    /// Fast, lock-free-of-`mu_` session checks for the host's cancellation path.
    /// All touch ONLY `token_mu_` and never do I/O or KDF work.
    /// `gen_out` receives the minted-session generation when the token matches.
    bool verifySessionTokenFast(const std::string& session_token,
                                std::uint64_t* gen_out = nullptr) const;
    std::uint64_t currentSessionGenerationFast() const;
    std::uint64_t remainingSessionIdleMsFast() const;

private:
    struct AuthFile {
        std::uint32_t version = 1;
        std::vector<std::uint8_t> salt;
        std::array<std::uint8_t, 32> verifier{};
        std::uint32_t iterations = 0;
    };

    /// The latest encrypted-backup locator this device knows about, whether it
    /// created it (usual case) or learned it from a trusted peer's `KDB1`.
    struct LatestBackup {
        std::string manifest_cid;
        std::string recovery_wrap_cid;
        std::uint32_t epoch = 0;
        std::uint64_t timestamp_ms = 0;
        /// The device id that authored the pointer; empty for names learned
        /// before this field existed on disk.
        std::string from_device_id;
    };

    std::uint64_t nowMsLocked() const;
    std::string authFilePathLocked() const;
    std::string stateFilePathLocked() const;
    std::string syncStoreDirLocked() const;

    bool readAuthFileLocked(AuthFile& auth_out, std::string& error_out) const;
    bool writeAuthFileLocked(const AuthFile& auth, std::string& error_out) const;
    /// Derives the wrap key and verifier from `passphrase` + `auth`, and
    /// compares the verifier in constant time.
    bool deriveAndVerifyLocked(const AuthFile& auth, const std::string& passphrase,
                               SubKey& wrap_key_out, std::string& error_out) const;
    bool sealStateLocked(std::string& error_out) const;
    bool openStateLocked(const SubKey& wrap_key, std::string& error_out);
    bool mintSessionLocked(std::string& session_token_out, std::string& error_out);
    /// Locks and wipes the session when it has been idle for longer than
    /// `session_idle_timeout_ms`. Overflow-safe: a clock that jumped backwards
    /// never expires anything. Returns true when it wiped a session.
    ///
    /// Called before any token comparison — and by every status call — so an
    /// expired session can never be observed as unlocked, nor be refreshed into
    /// a live one by a call that merely happens to hold the right token.
    bool expireIfIdleLocked();
    /// `refresh_activity` is false for background polling, so a host that polls
    /// the transport on a timer cannot keep an idle session — and the keys it
    /// holds — alive indefinitely.
    bool validateSessionLocked(const std::string& session_token, std::string& error_out,
                               bool refresh_activity = true);
    bool openStoreAndEngineLocked(std::string& error_out);
    void closeStoreAndEngineLocked();
    void wipeSecretsLocked();
    bool requireJoinedLocked(std::string& error_out) const;

    // Token-free bodies, so the pairing driver can call them while `mu_` is held.
    bool addTrustedPeerLocked(const std::string& ed25519_pub_hex,
                              const std::string& x25519_pub_hex, std::string& error_out);
    bool createPairingInviteLocked(const std::string& invitee_x25519_pub_hex,
                                   std::string& invite_hex_out,
                                   std::string& sender_ed25519_pub_hex_out,
                                   std::string& error_out);
    bool acceptPairingInviteLocked(const std::string& sender_ed25519_pub_hex,
                                   const std::string& invite_hex, std::string& error_out);
    /// Cancels and wipes the active pairing session. `abort_reason` (if non-zero)
    /// is sent to the peer, best effort.
    void cancelPairingLocked(std::uint8_t abort_reason);
    /// Processes the pairing inbox, runs retransmits/TTL and performs the
    /// trust/invite/adopt handshake. Appends frames to publish to `out_frames`.
    /// Never throws; returns false only on an internal failure.
    bool drivePairingLocked(std::uint64_t now_ms,
                            std::vector<std::vector<std::uint8_t>>& out_frames);
    void publishPairingFramesLocked(const std::vector<std::vector<std::uint8_t>>& frames);
    void pairingInboxPush(const std::string& topic_hex, std::span<const std::uint8_t> frame);
    /// Registers the pairing inbox callback for `topic_hex` on `transport_`.
    void subscribePairingLocked(const std::string& topic_hex);
    /// Applies an authenticated inbound `KDK1` keyring update while `mu_` is
    /// already held by the calling sync entry point.
    bool handleInboundKeyUpdateLocked(const KeyUpdateFrame& frame, std::string& error_out);
    /// Validates, opens and adopts an inbound `KDB1` backup pointer while `mu_`
    /// is already held by the calling sync entry point.
    bool handleInboundBackupPointerLocked(const BackupPointerFrame& frame,
                                          std::string& error_out);
    /// Re-publishes this device's own latest backup pointer on a catch-up.
    /// Never relays another device's frame. A missing pointer or a pointer this
    /// device did not author is a quiet no-op.
    bool republishOwnBackupPointerLocked(std::string& error_out);
    /// Shared restore body: unwraps the recovery wraps from `source`, opens
    /// the manifest and materialises the vault into `target_dir`.
    bool restoreFromStorageLocked(StorageAdapter& source, const std::string& manifest_cid,
                                  const std::vector<std::string>& recovery_wrap_cids,
                                  const std::string& recovery_phrase,
                                  std::uint32_t min_allowed_epoch, const std::string& target_dir,
                                  RestoreResult& result_out, std::string& error_out);

    mutable std::mutex mu_;
    /// Guards only the fast session token mirror; lock order is always
    /// `mu_ -> token_mu_` (fast getters lock only `token_mu_`).
    mutable std::mutex token_mu_;
    HouseholdControllerConfig config_;
    const EngineSupervisor* supervisor_ = nullptr;
    StorageAdapter* storage_ = nullptr;
    StorageAdapter* sync_storage_ = nullptr;
    MessagingTransport* transport_ = nullptr;
    /// True when the host injected its own transport; the built-in shared-dir
    /// spool is then never created.
    bool has_external_transport_ = false;
    std::unique_ptr<LocalDirStorageAdapter> local_storage_;
    std::unique_ptr<SharedDirMessagingTransport> shared_transport_;

    DeviceIdentity identity_;
    EpochKeyring keyring_;
    TrustedPeerSet trusted_peers_;
    std::unique_ptr<SealedEventStore> store_;
    std::unique_ptr<SyncEngine> sync_engine_;
    /// Spec A2c: frames the engine still had queued for an apply retry when it
    /// was destroyed (a lock). Sealed wire bytes only; handed back to the next
    /// engine, because peer re-sends stay dropped by the dedup caches.
    std::vector<std::vector<std::uint8_t>> held_pending_apply_;

    SecretKey32 wrap_key_;
    std::string session_token_;  ///< 64 lowercase hex characters; wiped on lock
    std::uint64_t last_activity_ms_ = 0;
    /// Mirrors of `session_token_` / `last_activity_ms_` for `token_mu_`.
    std::string fast_session_token_;
    std::uint64_t fast_last_activity_ms_ = 0;
    /// Monotonic session generation, incremented on every mint. Lets the host
    /// scope storage cancellation to the exact session being locked.
    std::uint64_t fast_session_gen_ = 0;
    std::uint32_t failed_attempts_ = 0;
    std::uint64_t locked_until_ms_ = 0;

    bool joined_ = false;
    std::string topic_id_hex_;
    std::array<std::uint8_t, 32> authority_pub_{};
    std::uint32_t active_epoch_ = 0;
    std::map<std::uint32_t, std::string> recovery_wrap_cids_;
    LatestBackup latest_backup_;
    // Older or repeated KDB1 pointers (normal catch-up re-publishes), kept apart
    // from real rejections (bad signature, untrusted, undecryptable).
    std::uint64_t kdb1_stale_ = 0;

    // ---- one-step pairing (A4). At most one session, either role. ----
    std::unique_ptr<PairingHostSession> pairing_host_;
    std::unique_ptr<PairingJoinerSession> pairing_joiner_;
    /// Guards the pairing inbox and the current rendezvous topic. Lock order is
    /// always `mu_ -> pairing_inbox_mu_`; the transport callback locks only this
    /// one, so it can never deadlock against a synchronous publish.
    mutable std::mutex pairing_inbox_mu_;
    std::string pairing_topic_hex_;
    std::deque<std::vector<std::uint8_t>> pairing_inbox_;
    /// Host-only display code; wiped when the session ends. Never emitted by an
    /// unauthenticated status document.
    std::string pairing_code_;
    /// Kept alive by the controller; the transport callback holds a weak_ptr so
    /// a frame delivered after destruction is a no-op.
    std::shared_ptr<bool> pairing_alive_;
    std::uint64_t pair_frames_rejected_ = 0;
    std::uint64_t pairings_completed_ = 0;
};

}  // namespace kindesk
