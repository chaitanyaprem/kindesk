// Hardened minimal HTTP/1.1 client for the KinDesk 0600 control socket.
//
// The control plane (`backend/control.py`) is served by uvicorn on an AF_UNIX
// SOCK_STREAM socket that only the owning user can open. This client speaks just
// enough HTTP/1.1 to drive it: one request per connection, `Connection: close`,
// no keep-alive, no redirects, no chunked request bodies.
//
// Every exchange — connect, send, and the whole response — runs against ONE
// `std::chrono::steady_clock` deadline on a non-blocking socket, so a full accept
// backlog, a slow-drip server, or a truncated body can never block a caller such
// as `EngineSupervisor::stop()` or `~EngineSupervisor()` for longer than
// `timeoutMs()`.
#pragma once

#include <cstddef>
#include <string>

namespace kindesk {

/// Result of one control-plane round trip.
///
/// Invariant: `error` is non-empty exactly when no complete HTTP response was
/// parsed, and `status_code` is then 0. Error strings never contain the bearer
/// token, a response body, or any request URL.
struct HttpResponse {
    int status_code = 0;
    std::string body;
    std::string error;
};

class UdsControlClient {
public:
    /// Longest accepted socket path in bytes, NUL terminator excluded.
    /// Matches `backend.launcher.MAX_UDS_PATH_BYTES` so a path validated here
    /// also binds on macOS (104-byte `sun_path`) as well as Linux (108).
    static constexpr std::size_t kMaxSocketPathBytes = 103;
    static constexpr int kDefaultTimeoutMs = 5000;
    static constexpr std::size_t kDefaultMaxResponseBytes = 1u << 20;  // 1 MiB
    /// Hard ceiling for `setMaxResponseBytes()`. Keeps the internal
    /// `cap + header slack` arithmetic far away from `size_t` overflow.
    static constexpr std::size_t kMaxResponseBytesHardCap = 64u << 20;  // 64 MiB
    /// An online snapshot copies the whole vault database, so the exchange needs
    /// far more headroom than a status probe. A caller that already raised the
    /// timeout (or the response cap) keeps its own value.
    static constexpr int kSnapshotTimeoutMs = 60000;
    static constexpr std::size_t kSnapshotMaxResponseBytes = 16u << 20;  // 16 MiB

    UdsControlClient(std::string socket_path, std::string bearer_token);
    /// Wipes the in-memory bearer token.
    ~UdsControlClient();

    UdsControlClient(const UdsControlClient&) = delete;
    UdsControlClient& operator=(const UdsControlClient&) = delete;

    /// True when `path` can be used with `sockaddr_un` without truncation.
    static bool validateSocketPath(const std::string& path, std::string* error_out);

    void setTimeoutMs(int timeout_ms);
    /// Values above `kMaxResponseBytesHardCap` are clamped; 0 restores the default.
    void setMaxResponseBytes(std::size_t max_bytes);
    int timeoutMs() const { return timeout_ms_; }
    std::size_t maxResponseBytes() const { return max_response_bytes_; }
    const std::string& socketPath() const { return socket_path_; }

    HttpResponse get(const std::string& path);
    HttpResponse post(const std::string& path);
    HttpResponse del(const std::string& path);

    HttpResponse health();               // GET  /control/health
    HttpResponse requestLoginHandoff();  // POST /control/login-handoff
    HttpResponse shutdown();             // POST /control/shutdown
    HttpResponse createSnapshot();       // POST /control/snapshot
    HttpResponse deleteSnapshot(const std::string& snapshot_id);  // DELETE /control/snapshot/<id>

    /// True only for exactly 32 lowercase hex characters — the shape
    /// `backend.backup.validate_snapshot_id` accepts. Checked before the request
    /// is built so a traversal-shaped id never reaches the engine at all.
    static bool isValidSnapshotId(const std::string& snapshot_id);

private:
    HttpResponse request(const char* method, const std::string& path);
    HttpResponse requestWith(const char* method, const std::string& path, int timeout_ms,
                             std::size_t max_response_bytes);

    std::string socket_path_;
    std::string bearer_token_;  // in-memory only, never logged or persisted
    int timeout_ms_;
    std::size_t max_response_bytes_;
};

}  // namespace kindesk
