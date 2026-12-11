#pragma once

#include <string>

#include "logos_module_context.h"

// Forwards the status screen to kindesk_core. It holds no keys, no session
// token and no passphrase: every call is a stateless relay, so a compromised
// or restarted relay can never unlock, sign, or decrypt anything.
class KinDeskUiBackendImpl : public LogosModuleContext {
public:
    std::string statusJson(const std::string& request);
    std::string isRunning(const std::string& request);
    std::string pid(const std::string& request);
    std::string authStatusJson(const std::string& request);
    std::string syncStatusJson(const std::string& request);

    std::string initializeHousehold(const std::string& passphrase);
    std::string prepareJoinerIdentity(const std::string& passphrase);
    std::string unlockSession(const std::string& passphrase);
    std::string lockSession(const std::string& session_token);

    std::string startEngine(const std::string& session_token);
    std::string stopEngine(const std::string& session_token);
    std::string openKinDeskInBrowser(const std::string& session_token);
    std::string createBackup(const std::string& session_token);
    std::string restoreBackup(const std::string& session_token, const std::string& manifest_cid, const std::string& recovery_wrap_cids_csv, const std::string& recovery_phrase, const std::string& target_dir);
    std::string wipeAndRestoreTest(const std::string& session_token, const std::string& manifest_cid, const std::string& recovery_wrap_cids_csv, const std::string& recovery_phrase);
    std::string devicePublicIdentity(const std::string& session_token);
    std::string addTrustedPeer(const std::string& session_token, const std::string& ed25519_pub_hex, const std::string& x25519_pub_hex);
    std::string createPairingInvite(const std::string& session_token, const std::string& invitee_x25519_pub_hex);
    std::string acceptPairingInvite(const std::string& session_token, const std::string& sender_ed25519_pub_hex, const std::string& invite_hex);
    std::string rotateEpoch(const std::string& session_token, const std::string& recovery_phrase, const std::string& revoked_ed25519_pub_hex);
    std::string syncNow(const std::string& session_token);
    std::string reconcileNow(const std::string& session_token);
    std::string compactSyncStore(const std::string& session_token);

protected:
    void onContextReady() override;
};
