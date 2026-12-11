// Phase-0 Logos core module facade.
//
// Two surfaces live here, and they are deliberately different:
//
// 1. **Universal Logos interface** — what an arbitrary Logos caller may invoke
//    over the module's universal interface:
//      * `startEngine()`, `stopEngine()`
//      * `statusJson()` (plus the `isRunning()` / `pid()` status helpers)
//      * `requestLoginHandoffUrl(caller_id, …)`
//    Nothing here reads, returns, or caches vault contents: there is no member,
//    document, lab, chat, or vault accessor by design.
//
// 2. **Host-only, install-time operations** — never part of the universal
//    interface and never forwarded by `LogosSdkAdapter`:
//      * `configure()` — the install-time engine configuration (interpreter,
//        repo root, vault directory, passphrase). It is handed to the module by
//        the host at construction/setup time, not by an arbitrary caller.
//      * `setAllowedHandoffCallers()` — the caller allowlist for handoff URLs.
//
// `requestLoginHandoffUrl()` is **not** PHI-free in the "safe to broadcast"
// sense: it returns a URL carrying a single-use login token. It is therefore
// gated on an explicit caller allowlist; an empty or unlisted `caller_id` is
// rejected with `unauthorized caller`.
#pragma once

#include <mutex>
#include <string>
#include <vector>

#include <sys/types.h>

#include "engine_supervisor.hpp"

#ifdef KINDESK_WITH_LOGOS_SDK
#include <functional>
#endif

namespace kindesk {

class KinDeskCoreModule {
public:
    KinDeskCoreModule();
    ~KinDeskCoreModule() = default;

    KinDeskCoreModule(const KinDeskCoreModule&) = delete;
    KinDeskCoreModule& operator=(const KinDeskCoreModule&) = delete;

    static const char* moduleName();
    static const char* moduleVersion();

    /// Default allowlist of Logos callers permitted to mint a handoff URL.
    static const std::vector<std::string>& defaultAllowedHandoffCallers();

    // ------------------------------------------------ host-only / install time --

    /// Stores the engine configuration. Spawns nothing. Host-only: never
    /// exposed over the universal Logos interface.
    bool configure(const EngineConfig& config, std::string& error_out);

    /// Replaces the handoff caller allowlist. Host-only; an empty list disables
    /// handoff URL minting entirely.
    void setAllowedHandoffCallers(std::vector<std::string> callers);
    std::vector<std::string> allowedHandoffCallers() const;

    // ------------------------------------------------- universal Logos API ---

    bool startEngine(std::string& error_out);
    bool stopEngine();

    bool isRunning() const;
    pid_t pid() const;

    /// `{"running":…,"pid":…,"host":"127.0.0.1","port":…,"health_ok":…,"last_exit":…}`
    std::string statusJson() const;

    /// One-time handoff URL for the browser, for an allowlisted `caller_id`.
    ///
    /// The URL carries a single-use login token: it is a secret, never logged
    /// and never persisted. Returns false with `error_out == "unauthorized
    /// caller"` when `caller_id` is empty or not on the allowlist.
    bool requestLoginHandoffUrl(const std::string& caller_id, std::string& url_out,
                                std::string& error_out) const;

    /// Host-only handle for the Basecamp plugin. Backup and restore run here,
    /// in-process, and never become their own Logos methods: the plugin is what
    /// turns them into the PHI-free JSON actions. Not safe to use from a caller
    /// that does not already own this module.
    EngineSupervisor& hostEngine() { return supervisor_; }
    const EngineSupervisor& hostEngine() const { return supervisor_; }

private:
    bool isAllowedHandoffCallerLocked(const std::string& caller_id) const;

    EngineSupervisor supervisor_;
    mutable std::mutex mu_;
    std::vector<std::string> allowed_handoff_callers_;
};

#ifdef KINDESK_WITH_LOGOS_SDK

/// Adapter surface for `logos-cpp-sdk` / `logos-module-builder` glue.
///
/// The generated Logos module glue (an SDK `ModuleBase` subclass, or the
/// universal-interface wrapper emitted by `logos-module-builder`) owns one
/// `KinDeskCoreModule` and forwards the SDK's methods to these slots. Keeping
/// the adapter free of SDK headers means this translation unit builds with or
/// without the SDK present: the glue file is the only place that includes SDK
/// headers, so SDK API drift never breaks the core build.
///
/// `configure` is intentionally absent: install-time configuration is applied by
/// the host before the glue is published, never through the universal interface.
struct LogosSdkAdapter {
    std::function<bool(std::string&)> startEngine;
    std::function<bool()> stopEngine;
    std::function<bool()> isRunning;
    std::function<std::string()> statusJson;
    std::function<bool(const std::string&, std::string&, std::string&)> requestLoginHandoffUrl;

    /// Binds every slot to `module`. The caller keeps `module` alive.
    static LogosSdkAdapter bind(KinDeskCoreModule& module);
};

#endif  // KINDESK_WITH_LOGOS_SDK

}  // namespace kindesk
