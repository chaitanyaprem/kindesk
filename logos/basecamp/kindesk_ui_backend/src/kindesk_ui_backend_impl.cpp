#include "kindesk_ui_backend_impl.h"

#include "logos_sdk.h"

namespace {

std::string relayFailed() {
    return "{\"ok\":false,\"error\":\"kindesk_core did not answer\"}";
}

template <typename Call>
std::string forward(Call&& call) {
    try {
        return call();
    } catch (...) {
        return relayFailed();
    }
}

}  // namespace

void KinDeskUiBackendImpl::onContextReady() {}

std::string KinDeskUiBackendImpl::statusJson(const std::string& request) {
    return forward([&] { return modules().kindesk_core.statusJson(request); });
}

std::string KinDeskUiBackendImpl::isRunning(const std::string& request) {
    return forward([&] { return modules().kindesk_core.isRunning(request); });
}

std::string KinDeskUiBackendImpl::pid(const std::string& request) {
    return forward([&] { return modules().kindesk_core.pid(request); });
}

std::string KinDeskUiBackendImpl::authStatusJson(const std::string& request) {
    return forward([&] { return modules().kindesk_core.authStatusJson(request); });
}

std::string KinDeskUiBackendImpl::syncStatusJson(const std::string& request) {
    return forward([&] { return modules().kindesk_core.syncStatusJson(request); });
}

std::string KinDeskUiBackendImpl::initializeHousehold(const std::string& passphrase) {
    return forward([&] { return modules().kindesk_core.initializeHousehold(passphrase); });
}

std::string KinDeskUiBackendImpl::prepareJoinerIdentity(const std::string& passphrase) {
    return forward([&] { return modules().kindesk_core.prepareJoinerIdentity(passphrase); });
}

std::string KinDeskUiBackendImpl::unlockSession(const std::string& passphrase) {
    return forward([&] { return modules().kindesk_core.unlockSession(passphrase); });
}

std::string KinDeskUiBackendImpl::lockSession(const std::string& session_token) {
    return forward([&] { return modules().kindesk_core.lockSession(session_token); });
}

std::string KinDeskUiBackendImpl::startEngine(const std::string& session_token) {
    return forward([&] { return modules().kindesk_core.startEngine(session_token); });
}

std::string KinDeskUiBackendImpl::stopEngine(const std::string& session_token) {
    return forward([&] { return modules().kindesk_core.stopEngine(session_token); });
}

std::string KinDeskUiBackendImpl::openKinDeskInBrowser(const std::string& session_token) {
    return forward([&] { return modules().kindesk_core.openKinDeskInBrowser(session_token); });
}

std::string KinDeskUiBackendImpl::createBackup(const std::string& session_token) {
    return forward([&] { return modules().kindesk_core.createBackup(session_token); });
}

std::string KinDeskUiBackendImpl::restoreBackup(const std::string& session_token,
                                                const std::string& manifest_cid,
                                                const std::string& recovery_wrap_cids_csv,
                                                const std::string& recovery_phrase,
                                                const std::string& target_dir) {
    return forward([&] {
        return modules().kindesk_core.restoreBackup(session_token, manifest_cid,
                                                    recovery_wrap_cids_csv, recovery_phrase,
                                                    target_dir);
    });
}

std::string KinDeskUiBackendImpl::wipeAndRestoreTest(const std::string& session_token,
                                                     const std::string& manifest_cid,
                                                     const std::string& recovery_wrap_cids_csv,
                                                     const std::string& recovery_phrase) {
    return forward([&] {
        return modules().kindesk_core.wipeAndRestoreTest(session_token, manifest_cid,
                                                         recovery_wrap_cids_csv, recovery_phrase);
    });
}

std::string KinDeskUiBackendImpl::devicePublicIdentity(const std::string& session_token) {
    return forward([&] { return modules().kindesk_core.devicePublicIdentity(session_token); });
}

std::string KinDeskUiBackendImpl::addTrustedPeer(const std::string& session_token,
                                                 const std::string& ed25519_pub_hex,
                                                 const std::string& x25519_pub_hex) {
    return forward([&] {
        return modules().kindesk_core.addTrustedPeer(session_token, ed25519_pub_hex,
                                                     x25519_pub_hex);
    });
}

std::string KinDeskUiBackendImpl::createPairingInvite(const std::string& session_token,
                                                      const std::string& invitee_x25519_pub_hex) {
    return forward([&] {
        return modules().kindesk_core.createPairingInvite(session_token, invitee_x25519_pub_hex);
    });
}

std::string KinDeskUiBackendImpl::acceptPairingInvite(const std::string& session_token,
                                                      const std::string& sender_ed25519_pub_hex,
                                                      const std::string& invite_hex) {
    return forward([&] {
        return modules().kindesk_core.acceptPairingInvite(session_token, sender_ed25519_pub_hex,
                                                          invite_hex);
    });
}

std::string KinDeskUiBackendImpl::rotateEpoch(const std::string& session_token,
                                              const std::string& recovery_phrase,
                                              const std::string& revoked_ed25519_pub_hex) {
    return forward([&] {
        return modules().kindesk_core.rotateEpoch(session_token, recovery_phrase,
                                                  revoked_ed25519_pub_hex);
    });
}

std::string KinDeskUiBackendImpl::syncNow(const std::string& session_token) {
    return forward([&] { return modules().kindesk_core.syncNow(session_token); });
}

std::string KinDeskUiBackendImpl::reconcileNow(const std::string& session_token) {
    return forward([&] { return modules().kindesk_core.reconcileNow(session_token); });
}

std::string KinDeskUiBackendImpl::compactSyncStore(const std::string& session_token) {
    return forward([&] { return modules().kindesk_core.compactSyncStore(session_token); });
}
