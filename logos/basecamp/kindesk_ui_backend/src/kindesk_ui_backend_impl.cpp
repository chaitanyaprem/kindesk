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

std::string KinDeskUiBackendImpl::startEngine(const std::string& request) {
    return forward([&] { return modules().kindesk_core.startEngine(request); });
}

std::string KinDeskUiBackendImpl::stopEngine(const std::string& request) {
    return forward([&] { return modules().kindesk_core.stopEngine(request); });
}

std::string KinDeskUiBackendImpl::statusJson(const std::string& request) {
    return forward([&] { return modules().kindesk_core.statusJson(request); });
}

std::string KinDeskUiBackendImpl::isRunning(const std::string& request) {
    return forward([&] { return modules().kindesk_core.isRunning(request); });
}

std::string KinDeskUiBackendImpl::pid(const std::string& request) {
    return forward([&] { return modules().kindesk_core.pid(request); });
}

std::string KinDeskUiBackendImpl::openKinDeskInBrowser(const std::string& request) {
    return forward([&] { return modules().kindesk_core.openKinDeskInBrowser(request); });
}

std::string KinDeskUiBackendImpl::createBackup(const std::string& request) {
    return forward([&] { return modules().kindesk_core.createBackup(request); });
}

std::string KinDeskUiBackendImpl::testingRecoveryPhrase(const std::string& request) {
    return forward([&] { return modules().kindesk_core.testingRecoveryPhrase(request); });
}

std::string KinDeskUiBackendImpl::restoreBackup(const std::string& manifest_cid,
                                                const std::string& recovery_phrase,
                                                const std::string& target_dir) {
    return forward([&] {
        return modules().kindesk_core.restoreBackup(manifest_cid, recovery_phrase, target_dir);
    });
}

std::string KinDeskUiBackendImpl::wipeAndRestoreTest(const std::string& manifest_cid,
                                                     const std::string& recovery_phrase) {
    return forward([&] {
        return modules().kindesk_core.wipeAndRestoreTest(manifest_cid, recovery_phrase);
    });
}
