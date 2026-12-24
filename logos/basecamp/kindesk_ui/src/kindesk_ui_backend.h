#pragma once

#include <memory>

#include "logos_module_context.h"
#include "rep_kindesk_ui_source.h"

// Stateless async relay from the KinDesk console view to kindesk_core. It
// stores zero keys, passphrases, recovery phrases, session tokens and PHI:
// every call is forwarded and completed on an asynchronous callback so the
// backend event loop stays free while a backup/restore/sync runs.
class KindeskUiBackend : public KindeskUiSimpleSource, public LogosModuleContext {
public:
    KindeskUiBackend();
    ~KindeskUiBackend() override;

    void statusJson(QString request_id, QString request, int timeout_ms) override;
    void isRunning(QString request_id, QString request, int timeout_ms) override;
    void pid(QString request_id, QString request, int timeout_ms) override;
    void authStatusJson(QString request_id, QString request, int timeout_ms) override;
    void syncStatusJson(QString request_id, QString request, int timeout_ms) override;

    void initializeHousehold(QString request_id, QString passphrase, int timeout_ms) override;
    void prepareJoinerIdentity(QString request_id, QString passphrase, int timeout_ms) override;
    void unlockSession(QString request_id, QString passphrase, int timeout_ms) override;
    void lockSession(QString request_id, QString session_token, int timeout_ms) override;

    void startEngine(QString request_id, QString session_token, int timeout_ms) override;
    void stopEngine(QString request_id, QString session_token, int timeout_ms) override;
    void openKinDeskInBrowser(QString request_id, QString session_token, int timeout_ms) override;
    void createBackup(QString request_id, QString session_token, int timeout_ms) override;
    void saveBackupFile(QString request_id, QString session_token, QString folder, QString recovery_phrase,
                        int timeout_ms) override;
    void restoreBackup(QString request_id, QString session_token, QString manifest_cid,
                       QString recovery_wrap_cids_csv, QString recovery_phrase, QString target_dir,
                       int timeout_ms) override;
    void wipeAndRestoreTest(QString request_id, QString session_token, QString manifest_cid,
                            QString recovery_wrap_cids_csv, QString recovery_phrase,
                            int timeout_ms) override;
    void restoreFromFile(QString request_id, QString session_token, QString path,
                         QString recovery_phrase, int timeout_ms) override;
    void devicePublicIdentity(QString request_id, QString session_token, int timeout_ms) override;
    void addTrustedPeer(QString request_id, QString session_token, QString ed25519_pub_hex,
                        QString x25519_pub_hex, int timeout_ms) override;
    void createPairingInvite(QString request_id, QString session_token,
                             QString invitee_x25519_pub_hex, int timeout_ms) override;
    void acceptPairingInvite(QString request_id, QString session_token,
                             QString sender_ed25519_pub_hex, QString invite_hex,
                             int timeout_ms) override;
    void startPairingHost(QString request_id, QString session_token, int timeout_ms) override;
    void joinPairingByCode(QString request_id, QString session_token, QString code,
                           int timeout_ms) override;
    void pairingStatus(QString request_id, QString session_token, int timeout_ms) override;
    void confirmPairingSas(QString request_id, QString session_token, QString match,
                           int timeout_ms) override;
    void cancelPairing(QString request_id, QString session_token, int timeout_ms) override;
    void latestBackupJson(QString request_id, QString session_token, int timeout_ms) override;
    void rotateEpoch(QString request_id, QString session_token, QString recovery_phrase,
                     QString revoked_ed25519_pub_hex, int timeout_ms) override;
    void syncNow(QString request_id, QString session_token, int timeout_ms) override;
    void reconcileNow(QString request_id, QString session_token, int timeout_ms) override;
    void compactSyncStore(QString request_id, QString session_token, int timeout_ms) override;

protected:
    void onContextReady() override;
    LogosShutdown aboutToUnload() override;

private:
    struct RelayState;

    template <typename Fn>
    static void postToOwnerLocked(const std::shared_ptr<RelayState>& state, Fn fn);

    template <typename Call>
    void dispatchAsync(const QString& request_id, int timeout_ms, Call&& call);

    std::shared_ptr<RelayState> state_;
};
