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
#include <cstdint>
#include <span>
#include <string>
#include <vector>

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

    /// A catch-up pulls a whole page of sealed events and an apply folds them
    /// on the engine side, so both need far more headroom than a status probe.
    static constexpr int kSyncTimeoutMs = 30000;
    static constexpr std::size_t kSyncMaxResponseBytes = 16u << 20;  // 16 MiB
    /// Genesis emits one event per existing row, so it is the slowest exchange
    /// in the control plane.
    static constexpr int kSyncGenesisTimeoutMs = 60000;
    /// Mirrors the engine's own page bounds for `GET /sync/events`.
    static constexpr int kSyncMaxPageLimit = 1000;
    /// Mirrors the engine's own page bounds for `GET /sync/event-ids`.
    static constexpr int kSyncMaxEventIdsLimit = 10000;
    /// Spec B1b/B1c bounds for the file-sync endpoints.
    static constexpr std::size_t kFilePieceMaxBytes = 1u << 20;  // 1 MiB
    static constexpr int kFileMissingMaxLimit = 500;
    static constexpr std::size_t kFileDescribeMaxKeys = 16;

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

    /// `POST <path>` with a JSON request body. The body is sent under the same
    /// single `steady_clock` deadline as every other exchange, and the request
    /// buffer (which carries the bearer token) is wiped on every exit path.
    HttpResponse postJson(const std::string& path, const std::string& json_body);

    /// `GET /sync/events?after_seq=<n>&limit=<m>`.
    ///
    /// `after_seq` and `limit` are validated before a request is built, so an
    /// out-of-range cursor never reaches the engine.
    HttpResponse pullSyncEvents(std::int64_t after_seq, int limit = 500);
    /// `GET /sync/event-ids?after_seq=<n>&limit=<m>`.
    ///
    /// IDs only: a compaction pass needs nothing but the live event ids, and a
    /// page of ids is orders of magnitude smaller than a page of payloads — so
    /// it can never approach the 16 MiB response cap.
    HttpResponse pullSyncEventIds(std::int64_t after_seq, int limit = 5000);
    /// `POST /sync/apply` with a JSON body of sealed events to fold.
    HttpResponse applySyncEvents(const std::string& json_body);
    /// `POST /sync/genesis` — emits one event per pre-existing row.
    HttpResponse triggerSyncGenesis();

    /// `GET /sync/files/missing?limit=N[&after=KEY]`.
    HttpResponse listMissingFiles(const std::string& after, int limit = 100);
    /// `POST /sync/files/describe` with `{"keys":[...]}`.
    HttpResponse describeFiles(const std::vector<std::string>& keys);
    /// `GET /sync/files/piece?key=&offset=&length=` (binary-safe response).
    HttpResponse readFilePiece(const std::string& key, std::uint64_t offset,
                               std::uint32_t length);
    /// `POST /sync/files/piece?...` with an `application/octet-stream` body.
    HttpResponse submitFilePiece(const std::string& key, const std::string& sha256,
                                 std::uint64_t total, std::uint64_t offset,
                                 std::span<const std::uint8_t> body);
    HttpResponse submitFilePiece(const std::string& key, const std::string& sha256,
                                 std::uint64_t total, std::uint64_t offset,
                                 const std::string& body);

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
    HttpResponse requestWithBody(const char* method, const std::string& path,
                                 const std::string& body, bool json_content_type, int timeout_ms,
                                 std::size_t max_response_bytes);
    HttpResponse requestWithBodyContentType(const char* method, const std::string& path,
                                            const std::string& body,
                                            const char* content_type, int timeout_ms,
                                            std::size_t max_response_bytes);

    std::string socket_path_;
    std::string bearer_token_;  // in-memory only, never logged or persisted
    int timeout_ms_;
    std::size_t max_response_bytes_;
};

}  // namespace kindesk
