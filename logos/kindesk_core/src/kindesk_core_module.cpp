#include "kindesk_core_module.hpp"

#include <string>
#include <utility>
#include <vector>

namespace kindesk {

KinDeskCoreModule::KinDeskCoreModule()
    : allowed_handoff_callers_(defaultAllowedHandoffCallers()) {}

const char* KinDeskCoreModule::moduleName() { return "kindesk_core"; }

const char* KinDeskCoreModule::moduleVersion() { return "0.1.0"; }

const std::vector<std::string>& KinDeskCoreModule::defaultAllowedHandoffCallers() {
    static const std::vector<std::string> kCallers = {
        "kindesk_ui",
        "kindesk_ui_backend",
        "basecamp_shell",
    };
    return kCallers;
}

bool KinDeskCoreModule::configure(const EngineConfig& config, std::string& error_out) {
    return supervisor_.configure(config, error_out);
}

void KinDeskCoreModule::setAllowedHandoffCallers(std::vector<std::string> callers) {
    std::lock_guard<std::mutex> lock(mu_);
    allowed_handoff_callers_ = std::move(callers);
}

std::vector<std::string> KinDeskCoreModule::allowedHandoffCallers() const {
    std::lock_guard<std::mutex> lock(mu_);
    return allowed_handoff_callers_;
}

bool KinDeskCoreModule::isAllowedHandoffCallerLocked(const std::string& caller_id) const {
    if (caller_id.empty()) {
        return false;
    }
    for (const std::string& allowed : allowed_handoff_callers_) {
        if (allowed == caller_id) {
            return true;
        }
    }
    return false;
}

bool KinDeskCoreModule::startEngine(std::string& error_out) {
    return supervisor_.start(error_out);
}

bool KinDeskCoreModule::stopEngine() { return supervisor_.stop(); }

bool KinDeskCoreModule::isRunning() const { return supervisor_.isRunning(); }

pid_t KinDeskCoreModule::pid() const { return supervisor_.pid(); }

std::string KinDeskCoreModule::statusJson() const { return supervisor_.statusJson(); }

bool KinDeskCoreModule::requestLoginHandoffUrl(const std::string& caller_id,
                                               std::string& url_out,
                                               std::string& error_out) const {
    url_out.clear();
    error_out.clear();
    {
        std::lock_guard<std::mutex> lock(mu_);
        if (!isAllowedHandoffCallerLocked(caller_id)) {
            // The caller id is deliberately not echoed back.
            error_out = "unauthorized caller";
            return false;
        }
    }
    return supervisor_.requestLoginHandoffUrl(url_out, error_out);
}

#ifdef KINDESK_WITH_LOGOS_SDK

LogosSdkAdapter LogosSdkAdapter::bind(KinDeskCoreModule& module) {
    LogosSdkAdapter adapter;
    adapter.startEngine = [&module](std::string& error_out) {
        return module.startEngine(error_out);
    };
    adapter.stopEngine = [&module]() { return module.stopEngine(); };
    adapter.isRunning = [&module]() { return module.isRunning(); };
    adapter.statusJson = [&module]() { return module.statusJson(); };
    adapter.requestLoginHandoffUrl = [&module](const std::string& caller_id,
                                               std::string& url_out, std::string& error_out) {
        return module.requestLoginHandoffUrl(caller_id, url_out, error_out);
    };
    return adapter;
}

#endif  // KINDESK_WITH_LOGOS_SDK

}  // namespace kindesk
