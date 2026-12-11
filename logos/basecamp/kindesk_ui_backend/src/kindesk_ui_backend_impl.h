#pragma once

#include <string>

#include "logos_module_context.h"

// Forwards the status screen to kindesk_core. Holds no keys and does not
// start the engine on its own.
class KinDeskUiBackendImpl : public LogosModuleContext {
public:
    std::string startEngine(const std::string& request);
    std::string stopEngine(const std::string& request);
    std::string statusJson(const std::string& request);
    std::string isRunning(const std::string& request);
    std::string pid(const std::string& request);
    std::string openKinDeskInBrowser(const std::string& request);
    std::string createBackup(const std::string& request);
    std::string testingRecoveryPhrase(const std::string& request);
    std::string restoreBackup(const std::string& manifest_cid, const std::string& recovery_phrase, const std::string& target_dir);
    std::string wipeAndRestoreTest(const std::string& manifest_cid, const std::string& recovery_phrase);

protected:
    void onContextReady() override;
};
