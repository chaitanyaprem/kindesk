#include "kindesk_ui_backend.h"

#include <QMetaObject>
#include <algorithm>
#include <cstddef>
#include <memory>
#include <mutex>

#include "logos_sdk.h"

namespace {

int clampTimeoutMs(int timeout_ms) {
    if (timeout_ms <= 0) {
        return 30000;
    }
    return std::clamp(timeout_ms, 1000, 1800000);
}

QString relayFailed() {
    return QStringLiteral("{\"ok\":false,\"error\":\"kindesk_core did not answer\"}");
}

}  // namespace

struct KindeskUiBackend::RelayState {
    std::mutex mu;
    KindeskUiBackend* owner = nullptr;
    std::size_t in_flight = 0;
    bool unloading = false;
};

KindeskUiBackend::KindeskUiBackend() : state_(std::make_shared<RelayState>()) {
    state_->owner = this;
}

KindeskUiBackend::~KindeskUiBackend() {
    std::lock_guard<std::mutex> lock(state_->mu);
    state_->owner = nullptr;
}

template <typename Fn>
void KindeskUiBackend::postToOwnerLocked(const std::shared_ptr<RelayState>& state, Fn fn) {
    QMetaObject::invokeMethod(state->owner, fn, Qt::QueuedConnection);
}

template <typename Call>
void KindeskUiBackend::dispatchAsync(const QString& request_id, int timeout_ms, Call&& call) {
    {
        std::lock_guard<std::mutex> lock(state_->mu);
        if (state_->unloading || !isContextReady()) {
            if (state_->owner != nullptr && !state_->unloading) {
                postToOwnerLocked(state_, [state = state_, request_id]() {
                    KindeskUiBackend* owner = nullptr;
                    {
                        std::lock_guard<std::mutex> g(state->mu);
                        owner = state->owner;
                        if (state->unloading) {
                            owner = nullptr;
                        }
                    }
                    if (owner != nullptr) {
                        emit owner->callFinished(request_id, relayFailed());
                    }
                });
            }
            return;
        }
        ++state_->in_flight;
    }
    const Timeout timeout(clampTimeoutMs(timeout_ms));
    try {
        call([state = state_, request_id](logos::AsyncResult<QString> reply) {
                 const QString value =
                     (reply.ok() && !reply.value.isEmpty()) ? reply.value : relayFailed();
                 std::lock_guard<std::mutex> lock(state->mu);
                 if (state->in_flight > 0) {
                     --state->in_flight;
                 }
                 const bool finish_unload = state->unloading && state->in_flight == 0;
                 const bool should_emit = !state->unloading;
                 if (state->owner == nullptr) {
                     return;
                 }
                 postToOwnerLocked(state, [state, request_id, value, should_emit,
                                           finish_unload]() {
                     KindeskUiBackend* owner = nullptr;
                     bool emit_reply = false;
                     {
                         std::lock_guard<std::mutex> g(state->mu);
                         owner = state->owner;
                         emit_reply = should_emit && !state->unloading;
                     }
                     if (owner != nullptr) {
                         if (emit_reply) {
                             emit owner->callFinished(request_id, value);
                         }
                         if (finish_unload) {
                             owner->unloadFinished();
                         }
                     }
                 });
             },
             timeout);
    } catch (...) {
        std::lock_guard<std::mutex> lock(state_->mu);
        if (state_->in_flight > 0) {
            --state_->in_flight;
        }
        const bool finish_unload = state_->unloading && state_->in_flight == 0;
        const bool should_emit = !state_->unloading;
        if (state_->owner == nullptr) {
            return;
        }
        postToOwnerLocked(state_, [state = state_, request_id, should_emit, finish_unload]() {
            KindeskUiBackend* owner = nullptr;
            bool emit_reply = false;
            {
                std::lock_guard<std::mutex> g(state->mu);
                owner = state->owner;
                emit_reply = should_emit && !state->unloading;
            }
            if (owner != nullptr) {
                if (emit_reply) {
                    emit owner->callFinished(request_id, relayFailed());
                }
                if (finish_unload) {
                    owner->unloadFinished();
                }
            }
        });
    }
}

void KindeskUiBackend::onContextReady() {}

LogosShutdown KindeskUiBackend::aboutToUnload() {
    std::lock_guard<std::mutex> lock(state_->mu);
    state_->unloading = true;
    return state_->in_flight == 0 ? LogosShutdown::Synchronous : LogosShutdown::Asynchronous;
}

void KindeskUiBackend::statusJson(QString request_id, QString request, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, request](auto&& callback, Timeout timeout) {
        modules().kindesk_core.statusJsonAsyncResult(request, callback, timeout);
    });
}

void KindeskUiBackend::isRunning(QString request_id, QString request, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, request](auto&& callback, Timeout timeout) {
        modules().kindesk_core.isRunningAsyncResult(request, callback, timeout);
    });
}

void KindeskUiBackend::pid(QString request_id, QString request, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, request](auto&& callback, Timeout timeout) {
        modules().kindesk_core.pidAsyncResult(request, callback, timeout);
    });
}

void KindeskUiBackend::authStatusJson(QString request_id, QString request, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, request](auto&& callback, Timeout timeout) {
        modules().kindesk_core.authStatusJsonAsyncResult(request, callback, timeout);
    });
}

void KindeskUiBackend::syncStatusJson(QString request_id, QString request, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, request](auto&& callback, Timeout timeout) {
        modules().kindesk_core.syncStatusJsonAsyncResult(request, callback, timeout);
    });
}

void KindeskUiBackend::initializeHousehold(QString request_id, QString passphrase,
                                           int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, passphrase](auto&& callback, Timeout timeout) {
        modules().kindesk_core.initializeHouseholdAsyncResult(passphrase, callback, timeout);
    });
}

void KindeskUiBackend::prepareJoinerIdentity(QString request_id, QString passphrase,
                                             int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, passphrase](auto&& callback, Timeout timeout) {
        modules().kindesk_core.prepareJoinerIdentityAsyncResult(passphrase, callback, timeout);
    });
}

void KindeskUiBackend::unlockSession(QString request_id, QString passphrase, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, passphrase](auto&& callback, Timeout timeout) {
        modules().kindesk_core.unlockSessionAsyncResult(passphrase, callback, timeout);
    });
}

void KindeskUiBackend::lockSession(QString request_id, QString session_token, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, session_token](auto&& callback, Timeout timeout) {
        modules().kindesk_core.lockSessionAsyncResult(session_token, callback, timeout);
    });
}

void KindeskUiBackend::startEngine(QString request_id, QString session_token, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, session_token](auto&& callback, Timeout timeout) {
        modules().kindesk_core.startEngineAsyncResult(session_token, callback, timeout);
    });
}

void KindeskUiBackend::stopEngine(QString request_id, QString session_token, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, session_token](auto&& callback, Timeout timeout) {
        modules().kindesk_core.stopEngineAsyncResult(session_token, callback, timeout);
    });
}

void KindeskUiBackend::openKinDeskInBrowser(QString request_id, QString session_token,
                                            int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, session_token](auto&& callback, Timeout timeout) {
        modules().kindesk_core.openKinDeskInBrowserAsyncResult(session_token, callback, timeout);
    });
}

void KindeskUiBackend::createBackup(QString request_id, QString session_token, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, session_token](auto&& callback, Timeout timeout) {
        modules().kindesk_core.createBackupAsyncResult(session_token, callback, timeout);
    });
}

void KindeskUiBackend::saveBackupFile(QString request_id, QString session_token, QString folder,
                                      QString recovery_phrase, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms,
                  [this, session_token, folder, recovery_phrase](auto&& callback, Timeout timeout) {
                      modules().kindesk_core.saveBackupFileAsyncResult(
                          session_token, folder, recovery_phrase, callback, timeout);
                  });
}

void KindeskUiBackend::restoreBackup(QString request_id, QString session_token,
                                     QString manifest_cid, QString recovery_wrap_cids_csv,
                                     QString recovery_phrase, QString target_dir, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms,
                  [this, session_token, manifest_cid, recovery_wrap_cids_csv, recovery_phrase,
                   target_dir](auto&& callback, Timeout timeout) {
                      modules().kindesk_core.restoreBackupAsyncResult(
                          session_token, manifest_cid, recovery_wrap_cids_csv, recovery_phrase,
                          target_dir, callback, timeout);
                  });
}

void KindeskUiBackend::wipeAndRestoreTest(QString request_id, QString session_token,
                                          QString manifest_cid, QString recovery_wrap_cids_csv,
                                          QString recovery_phrase, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms,
                  [this, session_token, manifest_cid, recovery_wrap_cids_csv,
                   recovery_phrase](auto&& callback, Timeout timeout) {
                      modules().kindesk_core.wipeAndRestoreTestAsyncResult(
                          session_token, manifest_cid, recovery_wrap_cids_csv, recovery_phrase,
                          callback, timeout);
                  });
}

void KindeskUiBackend::restoreFromFile(QString request_id, QString session_token, QString path,
                                       QString recovery_phrase, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms,
                  [this, session_token, path, recovery_phrase](auto&& callback,
                                                               Timeout timeout) {
                      modules().kindesk_core.restoreFromFileAsyncResult(
                          session_token, path, recovery_phrase, callback, timeout);
                  });
}

void KindeskUiBackend::devicePublicIdentity(QString request_id, QString session_token,
                                            int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, session_token](auto&& callback, Timeout timeout) {
        modules().kindesk_core.devicePublicIdentityAsyncResult(session_token, callback, timeout);
    });
}

void KindeskUiBackend::addTrustedPeer(QString request_id, QString session_token,
                                      QString ed25519_pub_hex, QString x25519_pub_hex,
                                      int timeout_ms) {
    dispatchAsync(request_id, timeout_ms,
                  [this, session_token, ed25519_pub_hex,
                   x25519_pub_hex](auto&& callback, Timeout timeout) {
                      modules().kindesk_core.addTrustedPeerAsyncResult(
                          session_token, ed25519_pub_hex, x25519_pub_hex, callback, timeout);
                  });
}

void KindeskUiBackend::createPairingInvite(QString request_id, QString session_token,
                                           QString invitee_x25519_pub_hex, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms,
                  [this, session_token, invitee_x25519_pub_hex](auto&& callback, Timeout timeout) {
                      modules().kindesk_core.createPairingInviteAsyncResult(
                          session_token, invitee_x25519_pub_hex, callback, timeout);
                  });
}

void KindeskUiBackend::acceptPairingInvite(QString request_id, QString session_token,
                                           QString sender_ed25519_pub_hex, QString invite_hex,
                                           int timeout_ms) {
    dispatchAsync(request_id, timeout_ms,
                  [this, session_token, sender_ed25519_pub_hex,
                   invite_hex](auto&& callback, Timeout timeout) {
                      modules().kindesk_core.acceptPairingInviteAsyncResult(
                          session_token, sender_ed25519_pub_hex, invite_hex, callback, timeout);
                  });
}

void KindeskUiBackend::startPairingHost(QString request_id, QString session_token,
                                        int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, session_token](auto&& callback, Timeout timeout) {
        modules().kindesk_core.startPairingHostAsyncResult(session_token, callback, timeout);
    });
}

void KindeskUiBackend::joinPairingByCode(QString request_id, QString session_token, QString code,
                                         int timeout_ms) {
    dispatchAsync(request_id, timeout_ms,
                  [this, session_token, code](auto&& callback, Timeout timeout) {
                      modules().kindesk_core.joinPairingByCodeAsyncResult(session_token, code,
                                                                          callback, timeout);
                  });
}

void KindeskUiBackend::pairingStatus(QString request_id, QString session_token, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, session_token](auto&& callback, Timeout timeout) {
        modules().kindesk_core.pairingStatusAsyncResult(session_token, callback, timeout);
    });
}

void KindeskUiBackend::confirmPairingSas(QString request_id, QString session_token,
                                         QString match, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms,
                  [this, session_token, match](auto&& callback, Timeout timeout) {
                      modules().kindesk_core.confirmPairingSasAsyncResult(session_token, match,
                                                                          callback, timeout);
                  });
}

void KindeskUiBackend::cancelPairing(QString request_id, QString session_token,
                                     int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, session_token](auto&& callback, Timeout timeout) {
        modules().kindesk_core.cancelPairingAsyncResult(session_token, callback, timeout);
    });
}

// Spec A3: relays the authenticated latest-backup pointer that Main.qml reads.
void KindeskUiBackend::latestBackupJson(QString request_id, QString session_token,
                                        int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, session_token](auto&& callback, Timeout timeout) {
        modules().kindesk_core.latestBackupJsonAsyncResult(session_token, callback, timeout);
    });
}

void KindeskUiBackend::rotateEpoch(QString request_id, QString session_token,
                                   QString recovery_phrase, QString revoked_ed25519_pub_hex,
                                   int timeout_ms) {
    dispatchAsync(request_id, timeout_ms,
                  [this, session_token, recovery_phrase,
                   revoked_ed25519_pub_hex](auto&& callback, Timeout timeout) {
                      modules().kindesk_core.rotateEpochAsyncResult(
                          session_token, recovery_phrase, revoked_ed25519_pub_hex, callback,
                          timeout);
                  });
}

void KindeskUiBackend::syncNow(QString request_id, QString session_token, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, session_token](auto&& callback, Timeout timeout) {
        modules().kindesk_core.syncNowAsyncResult(session_token, callback, timeout);
    });
}

void KindeskUiBackend::reconcileNow(QString request_id, QString session_token, int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, session_token](auto&& callback, Timeout timeout) {
        modules().kindesk_core.reconcileNowAsyncResult(session_token, callback, timeout);
    });
}

void KindeskUiBackend::compactSyncStore(QString request_id, QString session_token,
                                        int timeout_ms) {
    dispatchAsync(request_id, timeout_ms, [this, session_token](auto&& callback, Timeout timeout) {
        modules().kindesk_core.compactSyncStoreAsyncResult(session_token, callback, timeout);
    });
}
