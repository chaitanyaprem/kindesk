#pragma once

#include <functional>
#include <memory>
#include <string>

#include "logos_module_context.h"

namespace kindesk {
struct RestoreResult;
}

// Basecamp host for the KinDesk engine and the Phase-4 household controller.
//
// Public methods are the whole Logos surface. They return JSON and never return
// vault contents, a control token, or a login URL. The only secret a method ever
// returns is the session token minted by an auth call (the caller's own
// credential, held in RAM by the controller) and the one-time recovery phrase
// returned exactly once by initializeHousehold(). Neither is ever persisted.
//
// Every authenticated method fails closed: it validates the session token
// through the controller before touching the engine, the vault, or the store.
class KinDeskCoreImpl : public LogosModuleContext {
public:
    // The constructor and destructor are split so the contract parser, which
    // reads one semicolon-terminated line, does not publish them as methods.
    KinDeskCoreImpl()
        ;
    ~KinDeskCoreImpl() override
        ;

    // Unauthenticated, PHI-free and secret-free.
    std::string statusJson(const std::string& request);
    std::string isRunning(const std::string& request);
    std::string pid(const std::string& request);
    std::string authStatusJson(const std::string& request);
    std::string syncStatusJson(const std::string& request);

    // Auth and session lifecycle.
    std::string initializeHousehold(const std::string& passphrase);
    std::string prepareJoinerIdentity(const std::string& passphrase);
    std::string unlockSession(const std::string& passphrase);
    std::string lockSession(const std::string& session_token);

    // Authenticated operations.
    std::string startEngine(const std::string& session_token);
    std::string stopEngine(const std::string& session_token);
    std::string openKinDeskInBrowser(const std::string& session_token);
    std::string createBackup(const std::string& session_token);
    std::string saveBackupFile(const std::string& session_token, const std::string& folder, const std::string& recovery_phrase);
    std::string restoreBackup(const std::string& session_token, const std::string& manifest_cid, const std::string& recovery_wrap_cids_csv, const std::string& recovery_phrase, const std::string& target_dir);
    std::string latestBackupJson(const std::string& session_token);
    std::string wipeAndRestoreTest(const std::string& session_token, const std::string& manifest_cid, const std::string& recovery_wrap_cids_csv, const std::string& recovery_phrase);
    std::string restoreFromFile(const std::string& session_token, const std::string& path, const std::string& recovery_phrase);
    std::string devicePublicIdentity(const std::string& session_token);
    std::string addTrustedPeer(const std::string& session_token, const std::string& ed25519_pub_hex, const std::string& x25519_pub_hex);
    std::string createPairingInvite(const std::string& session_token, const std::string& invitee_x25519_pub_hex);
    std::string acceptPairingInvite(const std::string& session_token, const std::string& sender_ed25519_pub_hex, const std::string& invite_hex);
    // Spec A4: one-step pairing. The code and SAS are only ever returned by
    // these session-authenticated calls, never by a status document.
    std::string startPairingHost(const std::string& session_token);
    std::string joinPairingByCode(const std::string& session_token, const std::string& code);
    std::string pairingStatus(const std::string& session_token);
    std::string confirmPairingSas(const std::string& session_token, const std::string& match);
    std::string cancelPairing(const std::string& session_token);
    std::string rotateEpoch(const std::string& session_token, const std::string& recovery_phrase, const std::string& revoked_ed25519_pub_hex);
    std::string syncNow(const std::string& session_token);
    std::string reconcileNow(const std::string& session_token);
    std::string compactSyncStore(const std::string& session_token);

protected:
    void onContextReady() override;

private:
    struct Host;
    std::unique_ptr<Host> host_;

    bool ensureConfiguredLocked(std::string& error);
    bool authorizeLocked(const std::string& session_token, std::string& error);
    bool configureEngineLocked(const std::string& passphrase, std::string& error);
    void clearEnginePassphraseLocked();
    /// Stops the engine and drops the supervisor's copy of the passphrase as
    /// soon as the controller reports a locked session, so a locked controller
    /// and a running engine can never disagree.
    void reconcileLockStateLocked();
    /// Checks every engine input (interpreter, repo root, control socket path,
    /// vault directory, passphrase length) before any household state is
    /// created.
    bool validateEngineInputsLocked(const std::string& passphrase, std::string& error) const;
    bool targetAllowedLocked(const std::string& target, std::string& error) const;
    /// Shared destructive restore path: stages beside the live vault, stops
    /// the engine only after verification, atomically exchanges the vault, and
    /// removes the previous vault only after success.
    std::string restoreLiveVaultLocked(
        const std::string& session_token, const std::string& recovery_phrase,
        bool allow_retry,
        const std::function<bool(const std::string& staged_dir,
                                 kindesk::RestoreResult& result, bool& retryable,
                                 std::string& error)>& restore_staged);
};
