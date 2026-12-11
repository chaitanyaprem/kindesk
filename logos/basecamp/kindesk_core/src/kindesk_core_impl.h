#pragma once

#include <memory>
#include <string>

#include "logos_module_context.h"

// Basecamp host for the KinDesk engine.
//
// Public methods are the whole Logos surface. They return JSON and never
// return vault contents, the household passphrase, a control token, or a
// login URL. The one exception is testingRecoveryPhrase(), which returns the
// synthetic 24-word phrase this test install generated.
class KinDeskCoreImpl : public LogosModuleContext {
public:
    // The constructor and destructor are split so the contract parser, which
    // reads one semicolon-terminated line, does not publish them as methods.
    KinDeskCoreImpl()
        ;
    ~KinDeskCoreImpl() override
        ;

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

private:
    struct Host;
    std::unique_ptr<Host> host_;

    bool ensureConfiguredLocked(std::string& error);
    bool loadRootLocked(std::string& error);
    bool targetAllowedLocked(const std::string& target, std::string& error) const;
    std::string restoreIntoLocked(const std::string& manifest_cid, const std::string& recovery_phrase,
                                  const std::string& target, std::string& error);
};
