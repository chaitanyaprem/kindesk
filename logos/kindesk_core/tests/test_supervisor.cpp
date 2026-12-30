// Real C++ tests for the Phase-0 kindesk_core launcher and supervisor.
//
// No test framework: a handful of CHECK/REQUIRE macros keep the standalone build
// dependency-free. Every test uses 100% synthetic data in a throwaway mkdtemp
// directory; no PHI, no real vault, and no secret is ever printed.
#include <algorithm>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iterator>
#include <mutex>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

#include <arpa/inet.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <poll.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <unistd.h>

#include "engine_supervisor.hpp"
#include "kindesk_core_module.hpp"
#include "uds_client.hpp"

#ifndef KINDESK_PYTHON_BIN
#define KINDESK_PYTHON_BIN ""
#endif
#ifndef KINDESK_REPO_ROOT
#define KINDESK_REPO_ROOT ""
#endif

namespace {

using kindesk::EngineConfig;
using kindesk::EngineSupervisor;
using kindesk::HttpResponse;
using kindesk::KinDeskCoreModule;
using kindesk::UdsControlClient;

// Synthetic, never a real household passphrase or token.
const char kSyntheticPassphrase[] = "synthetic-phase0-passphrase";
const char kSyntheticToken[] = "synthetic-control-token-0123456789abcdef";

// ---------------------------------------------------------------- framework --

int g_checks = 0;
int g_failures = 0;
const char* g_current_test = "";

void reportFailure(const char* file, int line, const std::string& message) {
    ++g_failures;
    std::printf("  FAIL %s:%d [%s] %s\n", file, line, g_current_test, message.c_str());
}

#define CHECK(condition)                                                          \
    do {                                                                          \
        ++g_checks;                                                               \
        if (!(condition)) {                                                       \
            reportFailure(__FILE__, __LINE__, "CHECK(" #condition ")");           \
        }                                                                         \
    } while (false)

#define REQUIRE(condition)                                                        \
    do {                                                                          \
        ++g_checks;                                                               \
        if (!(condition)) {                                                       \
            reportFailure(__FILE__, __LINE__, "REQUIRE(" #condition ")");         \
            return;                                                               \
        }                                                                         \
    } while (false)

// ------------------------------------------------------------------ helpers --

std::string lowerAscii(std::string value) {
    for (char& c : value) {
        if (c >= 'A' && c <= 'Z') {
            c = static_cast<char>(c - 'A' + 'a');
        }
    }
    return value;
}

std::string trimAscii(const std::string& value) {
    const std::size_t begin = value.find_first_not_of(" \t");
    if (begin == std::string::npos) {
        return std::string();
    }
    const std::size_t end = value.find_last_not_of(" \t");
    return value.substr(begin, end - begin + 1);
}

bool containsHexRun(const std::string& text, std::size_t length) {
    std::size_t run = 0;
    for (const char c : text) {
        const bool hex = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') ||
                         (c >= 'A' && c <= 'F');
        run = hex ? run + 1 : 0;
        if (run >= length) {
            return true;
        }
    }
    return false;
}

bool readFileBytes(const std::string& path, std::string* out) {
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        return false;
    }
    std::ostringstream buffer;
    buffer << in.rdbuf();
    *out = buffer.str();
    return true;
}

std::vector<std::string> splitNul(const std::string& data) {
    std::vector<std::string> entries;
    std::size_t start = 0;
    while (start < data.size()) {
        std::size_t end = data.find('\0', start);
        if (end == std::string::npos) {
            end = data.size();
        }
        if (end > start) {
            entries.push_back(data.substr(start, end - start));
        }
        start = end + 1;
    }
    return entries;
}

bool envValue(const std::vector<std::string>& entries, const std::string& name,
              std::string* value) {
    const std::string prefix = name + "=";
    for (const std::string& entry : entries) {
        if (entry.size() >= prefix.size() && entry.compare(0, prefix.size(), prefix) == 0) {
            *value = entry.substr(prefix.size());
            return true;
        }
    }
    return false;
}

/// Throwaway directory removed on scope exit.
class TempDir {
public:
    explicit TempDir(const char* pattern) {
        std::vector<char> buffer(pattern, pattern + std::strlen(pattern) + 1);
        if (::mkdtemp(buffer.data()) != nullptr) {
            path_ = buffer.data();
        }
    }
    ~TempDir() {
        if (!path_.empty()) {
            std::error_code ec;
            std::filesystem::remove_all(path_, ec);
        }
    }
    TempDir(const TempDir&) = delete;
    TempDir& operator=(const TempDir&) = delete;

    const std::string& path() const { return path_; }

private:
    std::string path_;
};

struct PathFacts {
    bool exists = false;
    bool is_dir = false;
    bool is_socket = false;
    bool is_symlink = false;
    mode_t mode = 0;
};

PathFacts statPath(const std::string& path) {
    PathFacts facts;
    struct stat st {};
    if (::lstat(path.c_str(), &st) != 0) {
        return facts;
    }
    facts.exists = true;
    facts.is_dir = S_ISDIR(st.st_mode);
    facts.is_socket = S_ISSOCK(st.st_mode);
    facts.is_symlink = S_ISLNK(st.st_mode);
    facts.mode = st.st_mode & 0777;
    return facts;
}

bool pickFreeLoopbackPort(std::uint16_t* port_out) {
    const int fd = ::socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        return false;
    }
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = 0;
    if (::bind(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
        ::close(fd);
        return false;
    }
    socklen_t len = sizeof(addr);
    if (::getsockname(fd, reinterpret_cast<sockaddr*>(&addr), &len) != 0) {
        ::close(fd);
        return false;
    }
    *port_out = ntohs(addr.sin_port);
    ::close(fd);
    return *port_out != 0;
}

bool canConnectLoopback(std::uint16_t port) {
    const int fd = ::socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        return false;
    }
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = htons(port);
    const bool connected =
        ::connect(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0;
    ::close(fd);
    return connected;
}

std::string resolveConfigured(const char* env_name, const char* compiled) {
    const char* from_env = ::getenv(env_name);
    if (from_env != nullptr && from_env[0] != '\0') {
        return std::string(from_env);
    }
    return std::string(compiled);
}

// ------------------------------------------------------- fake control server --

struct ObservedRequest {
    std::string method;
    std::string path;
    std::string authorization;
    std::string host;
    std::string connection;
    std::string content_length;
    bool has_content_length = false;
};

bool parseRequest(const std::string& raw, ObservedRequest* out) {
    const std::size_t first_eol = raw.find("\r\n");
    if (first_eol == std::string::npos) {
        return false;
    }
    std::istringstream request_line(raw.substr(0, first_eol));
    std::string version;
    if (!(request_line >> out->method >> out->path >> version)) {
        return false;
    }
    std::size_t pos = first_eol + 2;
    while (pos < raw.size()) {
        std::size_t eol = raw.find("\r\n", pos);
        if (eol == std::string::npos) {
            eol = raw.size();
        }
        const std::string line = raw.substr(pos, eol - pos);
        pos = eol + 2;
        if (line.empty()) {
            break;
        }
        const std::size_t colon = line.find(':');
        if (colon == std::string::npos) {
            continue;
        }
        const std::string key = lowerAscii(trimAscii(line.substr(0, colon)));
        const std::string value = trimAscii(line.substr(colon + 1));
        if (key == "authorization") {
            out->authorization = value;
        } else if (key == "host") {
            out->host = value;
        } else if (key == "connection") {
            out->connection = value;
        } else if (key == "content-length") {
            out->content_length = value;
            out->has_content_length = true;
        }
    }
    return true;
}

std::string contentLengthResponse(int status, const std::string& body) {
    const char* reason = status == 200 ? "OK" : (status == 401 ? "Unauthorized" : "Not Found");
    std::string response = "HTTP/1.1 " + std::to_string(status) + " " + reason +
                           "\r\nContent-Type: application/json\r\nContent-Length: " +
                           std::to_string(body.size()) + "\r\nConnection: close\r\n\r\n";
    response += body;
    return response;
}

std::string chunkedResponse(const std::string& body) {
    char size_buffer[32];
    std::string response =
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
        "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n";
    // Two chunks so the decoder's multi-chunk path is exercised.
    const std::size_t split = body.size() / 2;
    std::snprintf(size_buffer, sizeof(size_buffer), "%zx", split);
    response += std::string(size_buffer) + "\r\n" + body.substr(0, split) + "\r\n";
    std::snprintf(size_buffer, sizeof(size_buffer), "%zx", body.size() - split);
    response += std::string(size_buffer) + "\r\n" + body.substr(split) + "\r\n";
    response += "0\r\n\r\n";
    return response;
}

void sendAll(int fd, const std::string& data) {
#ifdef MSG_NOSIGNAL
    const int flags = MSG_NOSIGNAL;
#else
    const int flags = 0;
#endif
    std::size_t sent = 0;
    while (sent < data.size()) {
        const ssize_t n = ::send(fd, data.data() + sent, data.size() - sent, flags);
        if (n > 0) {
            sent += static_cast<std::size_t>(n);
            continue;
        }
        if (n < 0 && errno == EINTR) {
            continue;
        }
        return;  // peer went away (for example after enforcing its response cap)
    }
}

/// Stand-in for `backend/control.py` so the client can be tested without the
/// engine: bearer auth, chunked and Content-Length framing, and an oversize
/// response mode for the cap.
class FakeControlServer {
public:
    FakeControlServer(std::string socket_path, std::string expected_token)
        : socket_path_(std::move(socket_path)), expected_token_(std::move(expected_token)) {}
    ~FakeControlServer() { stop(); }
    FakeControlServer(const FakeControlServer&) = delete;
    FakeControlServer& operator=(const FakeControlServer&) = delete;

    bool start(std::string* error) {
        listen_fd_ = ::socket(AF_UNIX, SOCK_STREAM, 0);
        if (listen_fd_ < 0) {
            *error = std::string("socket(AF_UNIX): ") + std::strerror(errno);
            return false;
        }
        sockaddr_un addr{};
        addr.sun_family = AF_UNIX;
        if (socket_path_.size() + 1 > sizeof(addr.sun_path)) {
            *error = "test socket path does not fit in sun_path";
            ::close(listen_fd_);
            listen_fd_ = -1;
            return false;
        }
        std::memcpy(addr.sun_path, socket_path_.data(), socket_path_.size());
        if (::bind(listen_fd_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
            *error = std::string("bind: ") + std::strerror(errno);
            ::close(listen_fd_);
            listen_fd_ = -1;
            return false;
        }
        if (::listen(listen_fd_, 16) != 0) {
            *error = std::string("listen: ") + std::strerror(errno);
            ::close(listen_fd_);
            listen_fd_ = -1;
            ::unlink(socket_path_.c_str());
            return false;
        }
        thread_ = std::thread([this]() { serve(); });
        return true;
    }

    void stop() {
        stop_.store(true);
        if (thread_.joinable()) {
            thread_.join();
        }
        if (listen_fd_ >= 0) {
            ::close(listen_fd_);
            listen_fd_ = -1;
        }
        ::unlink(socket_path_.c_str());
    }

    void setOversizeResponse(bool enabled) { oversize_.store(enabled); }

    std::vector<ObservedRequest> requests() {
        std::lock_guard<std::mutex> lock(mutex_);
        return requests_;
    }

private:
    void serve() {
        while (!stop_.load()) {
            pollfd pfd{};
            pfd.fd = listen_fd_;
            pfd.events = POLLIN;
            const int rc = ::poll(&pfd, 1, 50);
            if (rc < 0) {
                if (errno == EINTR) {
                    continue;
                }
                break;
            }
            if (rc == 0) {
                continue;
            }
            const int fd = ::accept(listen_fd_, nullptr, nullptr);
            if (fd < 0) {
                if (errno == EINTR || errno == EAGAIN) {
                    continue;
                }
                break;
            }
            handleConnection(fd);
            ::close(fd);
        }
    }

    void handleConnection(int fd) {
        timeval tv{};
        tv.tv_sec = 2;
        ::setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        ::setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
#ifdef SO_NOSIGPIPE
        const int one = 1;
        ::setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
#endif
        std::string raw;
        char buffer[4096];
        while (raw.find("\r\n\r\n") == std::string::npos && raw.size() < 65536) {
            const ssize_t n = ::recv(fd, buffer, sizeof(buffer), 0);
            if (n > 0) {
                raw.append(buffer, static_cast<std::size_t>(n));
                continue;
            }
            if (n < 0 && errno == EINTR) {
                continue;
            }
            break;
        }
        ObservedRequest observed;
        if (!parseRequest(raw, &observed)) {
            return;
        }
        {
            std::lock_guard<std::mutex> lock(mutex_);
            requests_.push_back(observed);
        }
        sendAll(fd, buildResponse(observed));
    }

    std::string buildResponse(const ObservedRequest& request) const {
        if (oversize_.load()) {
            const std::size_t body_size = 2u * 1024u * 1024u;
            std::string response =
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " +
                std::to_string(body_size) + "\r\nConnection: close\r\n\r\n";
            response.append(body_size, 'x');
            return response;
        }
        if (request.authorization != "Bearer " + expected_token_) {
            return contentLengthResponse(401,
                                         "{\"detail\":\"control authentication required\"}");
        }
        if (request.method == "GET" && request.path == "/control/health") {
            return chunkedResponse("{\"status\":\"ok\",\"logos_mode\":true,\"port\":8770}");
        }
        if (request.method == "POST" && request.path == "/control/login-handoff") {
            return contentLengthResponse(
                200,
                "{\"token\":\"synthetic-handoff-token\","
                "\"url\":\"http://127.0.0.1:8770/api/auth/handoff?token=synthetic-handoff-token\","
                "\"expires_in_seconds\":60}");
        }
        if (request.method == "POST" && request.path == "/control/shutdown") {
            return contentLengthResponse(200, "{\"status\":\"shutting_down\"}");
        }
        return contentLengthResponse(404, "{\"detail\":\"not found\"}");
    }

    std::string socket_path_;
    std::string expected_token_;
    int listen_fd_ = -1;
    std::thread thread_;
    std::atomic<bool> stop_{false};
    std::atomic<bool> oversize_{false};
    std::mutex mutex_;
    std::vector<ObservedRequest> requests_;
};

// ---------------------------------------------------- fake engine (script) --

/// Absolute interpreter used to run the fake-engine scripts. Empty when no
/// usable Python is available (the script-based tests then print a NOTE).
std::string fakeEngineInterpreter() {
    const std::string configured = resolveConfigured("KINDESK_PYTHON_BIN", KINDESK_PYTHON_BIN);
    if (!configured.empty() && ::access(configured.c_str(), X_OK) == 0) {
        return configured;
    }
    if (::access("/usr/bin/python3", X_OK) == 0) {
        return "/usr/bin/python3";
    }
    return std::string();
}

bool writeExecutableFile(const std::string& path, const std::string& contents) {
    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    if (!out) {
        return false;
    }
    out << contents;
    out.close();
    return ::chmod(path.c_str(), 0700) == 0;
}

/// Stand-in for `python -m backend.launcher`.
///
/// The supervisor builds argv and envp itself, so the script learns everything
/// it needs from the environment the supervisor is required to provide
/// (`KINDESK_UDS_PATH`, `KINDESK_PORT`, `KINDESK_CONTROL_TOKEN`) and from the
/// `__MODE__` token baked in at write time. Synthetic data only.
const char kFakeEngineBody[] = R"PY(import json, os, signal, socket, sys

MODE = "__MODE__"
uds = os.environ["KINDESK_UDS_PATH"]
port = int(os.environ["KINDESK_PORT"])
token = os.environ["KINDESK_CONTROL_TOKEN"]

if MODE == "exit":
    sys.exit(3)

if MODE == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
try:
    os.unlink(uds)
except FileNotFoundError:
    pass
sock.bind(uds)
os.chmod(uds, 0o600)
sock.listen(8)


def reply(conn, status, body):
    payload = json.dumps(body, separators=(",", ":")).encode()
    reason = {200: "OK", 401: "Unauthorized", 404: "Not Found"}.get(status, "Status")
    head = (
        "HTTP/1.1 %d %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
        "Connection: close\r\n\r\n" % (status, reason, len(payload))
    ).encode()
    conn.sendall(head + payload)


while True:
    conn, _ = sock.accept()
    try:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        lines = data.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        method = parts[0] if parts else ""
        path = parts[1] if len(parts) > 1 else ""
        auth = ""
        for line in lines[1:]:
            if line.lower().startswith("authorization:"):
                auth = line.split(":", 1)[1].strip()
        if MODE == "unauthorized" or auth != "Bearer " + token:
            reply(conn, 401, {"detail": "control authentication required"})
        elif method == "GET" and path == "/control/health":
            if MODE == "badhealth":
                reply(conn, 200, {"status": "ok", "logos_mode": False, "port": port})
            else:
                reply(conn, 200, {"status": "ok", "logos_mode": True, "port": port})
        elif method == "POST" and path == "/control/login-handoff":
            if MODE == "badurl":
                url = "http://evil.example.com/api/auth/handoff?token=abcdefghijklmnopqrstuv"
            else:
                url = "http://127.0.0.1:%d/api/auth/handoff?token=%s" % (
                    port,
                    "syntheticHandoffToken0123456789abcdef_-",
                )
            reply(conn, 200, {"token": "synthetic", "url": url, "expires_in_seconds": 15})
        elif method == "POST" and path == "/control/shutdown":
            reply(conn, 200, {"status": "shutting_down"})
            # "stubborn" ignores SIGTERM; "linger" answers the graceful request
            # but keeps running, so only the signal ladder can stop it.
            if MODE not in ("stubborn", "linger"):
                conn.close()
                sys.exit(0)
        else:
            reply(conn, 404, {"detail": "not found"})
    finally:
        try:
            conn.close()
        except OSError:
            pass
)PY";

std::string buildFakeEngineScript(const std::string& interpreter, const std::string& mode) {
    std::string body = kFakeEngineBody;
    const std::string token = "__MODE__";
    std::size_t pos = 0;
    while ((pos = body.find(token, pos)) != std::string::npos) {
        body.replace(pos, token.size(), mode);
        pos += mode.size();
    }
    return "#!" + interpreter + "\n" + body;
}

/// Temporarily sets an environment variable in the *parent* process and puts
/// the previous state back on destruction.
class EnvOverride {
public:
    EnvOverride(const char* name, const char* value) : name_(name) {
        const char* previous = ::getenv(name);
        had_previous_ = previous != nullptr;
        if (had_previous_) {
            previous_ = previous;
        }
        ::setenv(name, value, 1);
    }
    ~EnvOverride() {
        if (had_previous_) {
            ::setenv(name_.c_str(), previous_.c_str(), 1);
        } else {
            ::unsetenv(name_.c_str());
        }
    }
    EnvOverride(const EnvOverride&) = delete;
    EnvOverride& operator=(const EnvOverride&) = delete;

    bool hadPrevious() const { return had_previous_; }
    const std::string& previous() const { return previous_; }

private:
    std::string name_;
    bool had_previous_ = false;
    std::string previous_;
};

std::string readRequestHead(int fd) {
    timeval tv{};
    tv.tv_sec = 2;
    ::setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    std::string raw;
    char buffer[4096];
    while (raw.find("\r\n\r\n") == std::string::npos && raw.size() < 65536) {
        const ssize_t n = ::recv(fd, buffer, sizeof(buffer), 0);
        if (n > 0) {
            raw.append(buffer, static_cast<std::size_t>(n));
            continue;
        }
        if (n < 0 && errno == EINTR) {
            continue;
        }
        break;
    }
    return raw;
}

/// One-connection-at-a-time control socket whose response is scripted by the
/// test, used to drive the client's timeout and framing paths.
class ScriptedServer {
public:
    using Responder = std::function<void(int fd, const std::atomic<bool>& stopping)>;

    ScriptedServer(std::string socket_path, Responder responder)
        : socket_path_(std::move(socket_path)), responder_(std::move(responder)) {}
    ~ScriptedServer() { stop(); }
    ScriptedServer(const ScriptedServer&) = delete;
    ScriptedServer& operator=(const ScriptedServer&) = delete;

    bool start(std::string* error) {
        listen_fd_ = ::socket(AF_UNIX, SOCK_STREAM, 0);
        if (listen_fd_ < 0) {
            *error = std::string("socket(AF_UNIX): ") + std::strerror(errno);
            return false;
        }
        sockaddr_un addr{};
        addr.sun_family = AF_UNIX;
        if (socket_path_.size() + 1 > sizeof(addr.sun_path)) {
            *error = "scripted socket path does not fit in sun_path";
            ::close(listen_fd_);
            listen_fd_ = -1;
            return false;
        }
        std::memcpy(addr.sun_path, socket_path_.data(), socket_path_.size());
        if (::bind(listen_fd_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
            *error = std::string("bind: ") + std::strerror(errno);
            ::close(listen_fd_);
            listen_fd_ = -1;
            return false;
        }
        if (::listen(listen_fd_, 16) != 0) {
            *error = std::string("listen: ") + std::strerror(errno);
            ::close(listen_fd_);
            listen_fd_ = -1;
            ::unlink(socket_path_.c_str());
            return false;
        }
        thread_ = std::thread([this]() { serve(); });
        return true;
    }

    void stop() {
        stop_.store(true);
        if (thread_.joinable()) {
            thread_.join();
        }
        if (listen_fd_ >= 0) {
            ::close(listen_fd_);
            listen_fd_ = -1;
        }
        ::unlink(socket_path_.c_str());
    }

private:
    void serve() {
        while (!stop_.load()) {
            pollfd pfd{};
            pfd.fd = listen_fd_;
            pfd.events = POLLIN;
            const int rc = ::poll(&pfd, 1, 25);
            if (rc <= 0) {
                continue;
            }
            const int fd = ::accept(listen_fd_, nullptr, nullptr);
            if (fd < 0) {
                continue;
            }
            responder_(fd, stop_);
            ::close(fd);
        }
    }

    std::string socket_path_;
    Responder responder_;
    int listen_fd_ = -1;
    std::thread thread_;
    std::atomic<bool> stop_{false};
};

long long elapsedMsSince(std::chrono::steady_clock::time_point started) {
    return std::chrono::duration_cast<std::chrono::milliseconds>(
               std::chrono::steady_clock::now() - started)
        .count();
}

// -------------------------------------------------------------------- tests --

void test_config_validation() {
    TempDir scratch("/tmp/kd-core-cfg-XXXXXX");
    REQUIRE(!scratch.path().empty());

    const auto base_config = [&scratch]() {
        EngineConfig config;
        // /bin/sh exists and is executable, so only the field under test can
        // make start() fail — and nothing real is ever spawned.
        config.python_executable = "/bin/sh";
        config.working_dir = scratch.path();
        config.data_dir = scratch.path() + "/vault";
        config.port = 8770;
        config.auth_passphrase = kSyntheticPassphrase;
        return config;
    };

    {
        EngineConfig config = base_config();
        config.auth_passphrase = "short77";  // 7 characters
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        CHECK(error.find("auth_passphrase") != std::string::npos);
        CHECK(supervisor.pid() == -1);
        CHECK(!supervisor.isRunning());
    }
    {
        EngineConfig config = base_config();
        config.python_executable = "/nonexistent/kindesk-python";
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        CHECK(error.find("python_executable") != std::string::npos);
        CHECK(supervisor.pid() == -1);
    }
    {
        EngineConfig config = base_config();
        config.python_executable = "";
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        CHECK(!error.empty());
    }
    {
        EngineConfig config = base_config();
        config.python_executable = "relative/python";  // no PATH lookups, ever
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        CHECK(error.find("absolute") != std::string::npos);
    }
    {
        EngineConfig config = base_config();
        config.auth_passphrase = "change-me-household-passphrase";
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        CHECK(error.find("placeholder") != std::string::npos);
    }
    {
        EngineConfig config = base_config();
        config.data_dir = "";
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        CHECK(error.find("data_dir") != std::string::npos);
    }
    {
        EngineConfig config = base_config();
        config.working_dir = scratch.path() + "/missing";
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        CHECK(error.find("working_dir") != std::string::npos);
    }
    {
        EngineConfig config = base_config();
        config.port = 0;
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        CHECK(error.find("port") != std::string::npos);
    }
    {
        // An over-long AF_UNIX path must fail closed before anything is spawned.
        EngineConfig config = base_config();
        config.uds_path = scratch.path() + "/" + std::string(200, 'a');
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        CHECK(error.find("AF_UNIX") != std::string::npos);
        CHECK(supervisor.pid() == -1);
    }
    {
        // No engine running: status is PHI-free and reports the stopped state.
        EngineConfig config = base_config();
        EngineSupervisor supervisor(config);
        const std::string status = supervisor.statusJson();
        CHECK(status.find("\"running\":false") != std::string::npos);
        CHECK(status.find("\"health_ok\":false") != std::string::npos);
        CHECK(status.find(kSyntheticPassphrase) == std::string::npos);
        CHECK(lowerAscii(status).find("passphrase") == std::string::npos);
        CHECK(lowerAscii(status).find("token") == std::string::npos);

        std::string url;
        std::string url_error;
        CHECK(!supervisor.requestLoginHandoffUrl(url, url_error));
        CHECK(url.empty());
        CHECK(!url_error.empty());
        CHECK(supervisor.stop());  // stopping an engine that never ran is a no-op
    }
    {
        // Facade: the only Phase-0 surface, and it must not start a bad engine.
        KinDeskCoreModule module;
        CHECK(std::string(KinDeskCoreModule::moduleName()) == "kindesk_core");
        CHECK(std::string(KinDeskCoreModule::moduleVersion()) == "0.1.0");
        EngineConfig config = base_config();
        config.auth_passphrase = "tiny";
        std::string error;
        CHECK(module.configure(config, error));
        CHECK(!module.startEngine(error));
        CHECK(!error.empty());
        CHECK(!module.isRunning());
        CHECK(module.pid() == -1);
    }
}

void test_uds_client_auth_and_health() {
    // Static path validation.
    std::string error;
    CHECK(!UdsControlClient::validateSocketPath("", &error));
    CHECK(!error.empty());
    CHECK(UdsControlClient::validateSocketPath(std::string(103, 'a'), &error));
    CHECK(!UdsControlClient::validateSocketPath(std::string(104, 'a'), &error));
    CHECK(!UdsControlClient::validateSocketPath(std::string("bad\0path", 8), &error));

    // Nonexistent socket: a clean error, and no token in it.
    {
        UdsControlClient client("/tmp/kd-core-absent-XXXXXX/control.sock", kSyntheticToken);
        client.setTimeoutMs(500);
        const HttpResponse response = client.health();
        CHECK(response.status_code == 0);
        CHECK(!response.error.empty());
        CHECK(response.body.empty());
        CHECK(response.error.find(kSyntheticToken) == std::string::npos);
    }

    // Over-long path: rejected before any syscall touches the filesystem.
    {
        UdsControlClient client(std::string(200, 'a'), kSyntheticToken);
        const HttpResponse response = client.health();
        CHECK(response.status_code == 0);
        CHECK(!response.error.empty());
    }

    TempDir scratch("/tmp/kd-uds-XXXXXX");
    REQUIRE(!scratch.path().empty());
    const std::string socket_path = scratch.path() + "/control.sock";

    FakeControlServer server(socket_path, kSyntheticToken);
    std::string server_error;
    REQUIRE(server.start(&server_error));

    {
        UdsControlClient client(socket_path, kSyntheticToken);
        client.setTimeoutMs(2000);

        const HttpResponse health = client.health();
        CHECK(health.error.empty());
        CHECK(health.status_code == 200);
        CHECK(health.body.find("\"status\":\"ok\"") != std::string::npos);
        CHECK(health.body.find("\"logos_mode\":true") != std::string::npos);

        const HttpResponse handoff = client.requestLoginHandoff();
        CHECK(handoff.error.empty());
        CHECK(handoff.status_code == 200);
        CHECK(handoff.body.find("\"url\":\"http://127.0.0.1:8770/api/auth/handoff?token=") !=
              std::string::npos);

        const HttpResponse shutdown = client.shutdown();
        CHECK(shutdown.error.empty());
        CHECK(shutdown.status_code == 200);
        CHECK(shutdown.body.find("shutting_down") != std::string::npos);
    }

    {
        // Wrong bearer token must be rejected by the control plane.
        UdsControlClient client(socket_path, "wrong-token-0123456789abcdef");
        client.setTimeoutMs(2000);
        const HttpResponse response = client.health();
        CHECK(response.error.empty());
        CHECK(response.status_code == 401);
        CHECK(response.body.find("control authentication required") != std::string::npos);
    }

    {
        // Response cap: a 2 MiB body must be refused without buffering it all.
        server.setOversizeResponse(true);
        UdsControlClient client(socket_path, kSyntheticToken);
        client.setTimeoutMs(2000);
        const HttpResponse response = client.health();
        CHECK(response.status_code == 0);
        CHECK(!response.error.empty());
        CHECK(response.error.find(kSyntheticToken) == std::string::npos);
        server.setOversizeResponse(false);
    }

    const std::vector<ObservedRequest> observed = server.requests();
    REQUIRE(observed.size() >= 4);
    if (observed.size() >= 4) {
        CHECK(observed[0].method == "GET");
        CHECK(observed[0].path == "/control/health");
        CHECK(observed[0].authorization == "Bearer " + std::string(kSyntheticToken));
        CHECK(observed[0].host == "localhost");
        CHECK(observed[0].connection == "close");
        CHECK(!observed[0].has_content_length);

        CHECK(observed[1].method == "POST");
        CHECK(observed[1].path == "/control/login-handoff");
        CHECK(observed[1].has_content_length);
        CHECK(observed[1].content_length == "0");

        CHECK(observed[2].method == "POST");
        CHECK(observed[2].path == "/control/shutdown");
        CHECK(observed[2].content_length == "0");

        CHECK(observed[3].authorization == "Bearer wrong-token-0123456789abcdef");
    }

    server.stop();
    CHECK(!statPath(socket_path).exists);
}

void test_real_engine_lifecycle_e2e() {
    const std::string python = resolveConfigured("KINDESK_PYTHON_BIN", KINDESK_PYTHON_BIN);
    const std::string repo = resolveConfigured("KINDESK_REPO_ROOT", KINDESK_REPO_ROOT);
    if (python.empty() || repo.empty()) {
        reportFailure(__FILE__, __LINE__,
                      "KINDESK_PYTHON_BIN / KINDESK_REPO_ROOT are unset; configure them with "
                      "-DKINDESK_PYTHON_BIN=... -DKINDESK_REPO_ROOT=... or the matching "
                      "environment variables");
        return;
    }

    // Fixed /tmp template keeps <vault>/run/control.sock far below the 103-byte
    // AF_UNIX limit no matter what TMPDIR the host uses.
    TempDir vault("/tmp/kd-core-XXXXXX");
    REQUIRE(!vault.path().empty());

    std::uint16_t port = 0;
    REQUIRE(pickFreeLoopbackPort(&port));

    EngineConfig config;
    config.python_executable = python;
    config.working_dir = repo;
    config.data_dir = vault.path();
    config.uds_path = vault.path() + "/run/control.sock";
    config.port = port;
    config.auth_passphrase = kSyntheticPassphrase;
    config.startup_timeout_ms = 60000;
    config.shutdown_timeout_ms = 20000;

    EngineSupervisor supervisor(config);
    std::string error;
    if (!supervisor.start(error)) {
        reportFailure(__FILE__, __LINE__, "engine failed to start: " + error);
        return;
    }

    const pid_t pid = supervisor.pid();
    CHECK(supervisor.isRunning());
    CHECK(pid > 0);

    const PathFacts tmp_facts = statPath(vault.path() + "/tmp");
    CHECK(tmp_facts.exists);
    CHECK(tmp_facts.is_dir);
    CHECK(tmp_facts.mode == 0700);

    const PathFacts socket_facts = statPath(config.uds_path);
    CHECK(socket_facts.exists);
    CHECK(socket_facts.is_socket);
    CHECK(socket_facts.mode == 0600);

    CHECK(canConnectLoopback(port));

    // The passphrase and control token must reach the child through its
    // environment only — never argv, never the status surface.
    std::string control_token;
    std::string environ_raw;
    if (readFileBytes("/proc/" + std::to_string(static_cast<long long>(pid)) + "/environ",
                      &environ_raw)) {
        const std::vector<std::string> entries = splitNul(environ_raw);
        std::string value;
        CHECK(envValue(entries, "KINDESK_CONTROL_TOKEN", &value));
        CHECK(value.size() == 64);
        control_token = value;
        CHECK(envValue(entries, "KINDESK_AUTH_PASSPHRASE", &value));
        CHECK(value == kSyntheticPassphrase);
        CHECK(envValue(entries, "KINDESK_LOGOS_MODE", &value));
        CHECK(value == "1");
        CHECK(envValue(entries, "KINDESK_DISABLE_DOTENV", &value));
        CHECK(value == "1");
        CHECK(envValue(entries, "KINDESK_DATA_DIR", &value));
        CHECK(value == vault.path());
        CHECK(envValue(entries, "KINDESK_UDS_PATH", &value));
        CHECK(value == config.uds_path);
        CHECK(envValue(entries, "KINDESK_PORT", &value));
        CHECK(value == std::to_string(port));
        CHECK(envValue(entries, "TMPDIR", &value));
        CHECK(value == vault.path() + "/tmp");
        CHECK(!envValue(entries, "KINDESK_AUTH_DISABLED", &value));
    } else {
        std::printf("  NOTE: /proc/%ld/environ is unreadable; skipping child env assertions\n",
                    static_cast<long>(pid));
    }

    std::string cmdline_raw;
    if (readFileBytes("/proc/" + std::to_string(static_cast<long long>(pid)) + "/cmdline",
                      &cmdline_raw)) {
        CHECK(cmdline_raw.find(kSyntheticPassphrase) == std::string::npos);
        CHECK(cmdline_raw.find("KINDESK_AUTH_PASSPHRASE") == std::string::npos);
        CHECK(cmdline_raw.find("backend.launcher") != std::string::npos);
        if (!control_token.empty()) {
            CHECK(cmdline_raw.find(control_token) == std::string::npos);
        }
    } else {
        std::printf("  NOTE: /proc/%ld/cmdline is unreadable; skipping argv assertions\n",
                    static_cast<long>(pid));
    }

    const std::string status = supervisor.statusJson();
    CHECK(status.find("\"running\":true") != std::string::npos);
    CHECK(status.find("\"health_ok\":true") != std::string::npos);
    CHECK(status.find("\"host\":\"127.0.0.1\"") != std::string::npos);
    CHECK(status.find("\"pid\":" + std::to_string(static_cast<long long>(pid))) !=
          std::string::npos);
    CHECK(status.find("\"port\":" + std::to_string(port)) != std::string::npos);
    CHECK(status.find(kSyntheticPassphrase) == std::string::npos);
    CHECK(lowerAscii(status).find("passphrase") == std::string::npos);
    CHECK(lowerAscii(status).find("token") == std::string::npos);
    CHECK(!containsHexRun(status, 64));
    if (!control_token.empty()) {
        CHECK(status.find(control_token) == std::string::npos);
    }

    std::string url;
    std::string url_error;
    const bool handoff_ok = supervisor.requestLoginHandoffUrl(url, url_error);
    CHECK(handoff_ok);
    if (handoff_ok) {
        const std::string prefix =
            "http://127.0.0.1:" + std::to_string(port) + "/api/auth/handoff?token=";
        CHECK(url.size() > prefix.size());
        CHECK(url.compare(0, prefix.size(), prefix) == 0);
        const std::string handoff_token = url.substr(prefix.size());
        CHECK(!handoff_token.empty());
        // The single-use handoff token must never surface in the status document.
        const std::string status_after = supervisor.statusJson();
        CHECK(status_after.find(handoff_token) == std::string::npos);
    } else {
        reportFailure(__FILE__, __LINE__, "requestLoginHandoffUrl failed: " + url_error);
    }

    // Fail closed: a second start must not spawn a second engine.
    std::string second_error;
    CHECK(!supervisor.start(second_error));
    CHECK(!second_error.empty());
    CHECK(supervisor.pid() == pid);
    CHECK(supervisor.isRunning());

    CHECK(supervisor.stop());
    CHECK(!supervisor.isRunning());
    CHECK(supervisor.pid() == -1);

    errno = 0;
    CHECK(::kill(pid, 0) == -1 && errno == ESRCH);
    CHECK(!statPath(config.uds_path).exists);
    CHECK(!canConnectLoopback(port));

    const std::string stopped = supervisor.statusJson();
    CHECK(stopped.find("\"running\":false") != std::string::npos);
    CHECK(stopped.find("\"health_ok\":false") != std::string::npos);
    CHECK(stopped.find(kSyntheticPassphrase) == std::string::npos);
    if (!control_token.empty()) {
        CHECK(stopped.find(control_token) == std::string::npos);
    }
}

// ------------------------------------------------- fake-engine test harness --

/// Writes the fake engine script for `mode` into `dir`. Returns false when no
/// usable interpreter exists (the caller then prints a NOTE and skips).
bool writeFakeEngine(const std::string& dir, const std::string& mode, std::string* script_out) {
    const std::string interpreter = fakeEngineInterpreter();
    if (interpreter.empty()) {
        return false;
    }
    const std::string script = dir + "/fake_engine_" + mode;
    if (!writeExecutableFile(script, buildFakeEngineScript(interpreter, mode))) {
        return false;
    }
    *script_out = script;
    return true;
}

EngineConfig fakeEngineConfig(const std::string& script, const std::string& dir,
                              std::uint16_t port) {
    EngineConfig config;
    config.python_executable = script;
    config.working_dir = dir;
    config.data_dir = dir + "/vault";
    config.uds_path = dir + "/vault/run/control.sock";
    config.port = port;
    config.auth_passphrase = kSyntheticPassphrase;
    config.startup_timeout_ms = 10000;
    config.shutdown_timeout_ms = 2000;
    return config;
}

/// One scripted control-socket exchange: the responder owns the accepted fd.
HttpResponse scriptedExchange(const std::string& socket_path,
                              ScriptedServer::Responder responder, int timeout_ms,
                              std::size_t max_response_bytes = 0) {
    HttpResponse response;
    ScriptedServer server(socket_path, std::move(responder));
    std::string server_error;
    if (!server.start(&server_error)) {
        response.error = "scripted server failed to start: " + server_error;
        return response;
    }
    UdsControlClient client(socket_path, kSyntheticToken);
    client.setTimeoutMs(timeout_ms);
    client.setMaxResponseBytes(max_response_bytes);
    response = client.health();
    server.stop();
    return response;
}

// ---- gap 1: the child environment is an allowlist, never the host's env -----

void test_env_allowlist_ignores_poisoned_parent() {
    TempDir scratch("/tmp/kd-env-XXXXXX");
    REQUIRE(!scratch.path().empty());
    std::string script;
    if (!writeFakeEngine(scratch.path(), "normal", &script)) {
        std::printf("  NOTE: no usable python interpreter; skipping\n");
        return;
    }

    // Poison the *parent* environment: none of these may reach the child.
    EnvOverride poison_auth_disabled("KINDESK_AUTH_DISABLED", "1");
    EnvOverride poison_pythonpath("PYTHONPATH", "/tmp/kindesk-poison");
    EnvOverride poison_data_dir("KINDESK_DATA_DIR", "/tmp/kindesk-poison");
    EnvOverride poison_uds("KINDESK_UDS_PATH", "/tmp/kindesk-poison.sock");
    EnvOverride poison_port("KINDESK_PORT", "1");
    EnvOverride poison_token("KINDESK_CONTROL_TOKEN", "poisoned-control-token");
    EnvOverride poison_passphrase("KINDESK_AUTH_PASSPHRASE", "poisoned-passphrase-value");
    // Reach a source checkout, but never the packaged app with its own libraries.
    EnvOverride host_libraries("LD_LIBRARY_PATH", "/tmp/kindesk-host-libraries");
    EnvOverride host_venv("VIRTUAL_ENV", "/tmp/kindesk-host-venv");

    std::uint16_t port = 0;
    REQUIRE(pickFreeLoopbackPort(&port));
    EngineConfig config = fakeEngineConfig(script, scratch.path(), port);
    config.bundled_python = true;

    EngineSupervisor supervisor(config);
    std::string error;
    if (!supervisor.start(error)) {
        reportFailure(__FILE__, __LINE__, "fake engine failed to start: " + error);
        return;
    }
    const pid_t pid = supervisor.pid();
    REQUIRE(pid > 0);

    std::string environ_raw;
    if (!readFileBytes("/proc/" + std::to_string(static_cast<long long>(pid)) + "/environ",
                       &environ_raw)) {
        std::printf("  NOTE: /proc/%ld/environ is unreadable; skipping child env assertions\n",
                    static_cast<long>(pid));
    } else {
        const std::vector<std::string> entries = splitNul(environ_raw);
        std::string value;
        CHECK(!envValue(entries, "KINDESK_AUTH_DISABLED", &value));
        CHECK(!envValue(entries, "PYTHONPATH", &value));
        CHECK(!envValue(entries, "LD_LIBRARY_PATH", &value));
        CHECK(!envValue(entries, "VIRTUAL_ENV", &value));

        CHECK(envValue(entries, "KINDESK_DATA_DIR", &value));
        CHECK(value == config.data_dir);
        CHECK(envValue(entries, "KINDESK_UDS_PATH", &value));
        CHECK(value == config.uds_path);
        CHECK(envValue(entries, "KINDESK_PORT", &value));
        CHECK(value == std::to_string(port));
        CHECK(envValue(entries, "KINDESK_AUTH_PASSPHRASE", &value));
        CHECK(value == kSyntheticPassphrase);
        CHECK(envValue(entries, "KINDESK_CONTROL_TOKEN", &value));
        CHECK(value.size() == 64);
        CHECK(value != "poisoned-control-token");
        CHECK(envValue(entries, "KINDESK_LOGOS_MODE", &value));
        CHECK(value == "1");
        CHECK(envValue(entries, "KINDESK_DISABLE_DOTENV", &value));
        CHECK(value == "1");
        CHECK(envValue(entries, "PYTHONNOUSERSITE", &value));
        CHECK(value == "1");
        CHECK(envValue(entries, "TMPDIR", &value));
        CHECK(value == config.data_dir + "/tmp");

        // No KINDESK_* variable other than the ones the supervisor sets itself.
        const std::vector<std::string> expected = {
            "KINDESK_LOGOS_MODE",   "KINDESK_DISABLE_DOTENV", "KINDESK_DATA_DIR",
            "KINDESK_UDS_PATH",     "KINDESK_CONTROL_TOKEN",   "KINDESK_PORT",
            "KINDESK_AUTH_PASSPHRASE"};
        for (const std::string& entry : entries) {
            const std::size_t equals = entry.find('=');
            if (equals == std::string::npos || entry.compare(0, 8, "KINDESK_") != 0) {
                continue;
            }
            const std::string name = entry.substr(0, equals);
            CHECK(std::find(expected.begin(), expected.end(), name) != expected.end());
        }
    }

    std::string cmdline_raw;
    if (readFileBytes("/proc/" + std::to_string(static_cast<long long>(pid)) + "/cmdline",
                      &cmdline_raw)) {
        CHECK(cmdline_raw.find(kSyntheticPassphrase) == std::string::npos);
        CHECK(cmdline_raw.find("KINDESK_AUTH_PASSPHRASE") == std::string::npos);
        CHECK(cmdline_raw.find("KINDESK_CONTROL_TOKEN") == std::string::npos);
    }

    CHECK(supervisor.stop());
    CHECK(!supervisor.isRunning());
}

// ---- gap 2 (M1): a full backlog and hostile framing never hang the client ---

void test_backlog_timeout_and_framing() {
    TempDir scratch("/tmp/kd-m1-XXXXXX");
    REQUIRE(!scratch.path().empty());

    // A listening socket that never accepts: once its backlog is full, connect()
    // answers EAGAIN and the client must still return on its own deadline.
    {
        const std::string backlog_path = scratch.path() + "/backlog.sock";
        const int listen_fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
        REQUIRE(listen_fd >= 0);
        sockaddr_un addr{};
        addr.sun_family = AF_UNIX;
        std::memcpy(addr.sun_path, backlog_path.data(), backlog_path.size());
        REQUIRE(::bind(listen_fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0);
        REQUIRE(::listen(listen_fd, 1) == 0);

        std::vector<int> fillers;
        bool saturated = false;
        for (int i = 0; i < 256 && !saturated; ++i) {
#if defined(__APPLE__)
            const int fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
            if (fd < 0 || ::fcntl(fd, F_SETFL, O_NONBLOCK) != 0) {
                if (fd >= 0) {
                    ::close(fd);
                }
                break;
            }
#else
            const int fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0);
            if (fd < 0) {
                break;
            }
#endif
            if (::connect(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0) {
                fillers.push_back(fd);
                continue;
            }
            saturated = (errno == EAGAIN || errno == EINPROGRESS);
            ::close(fd);
        }
        if (!saturated) {
            std::printf("  NOTE: accept backlog not saturated after %zu connections\n",
                        fillers.size());
        }

        UdsControlClient client(backlog_path, kSyntheticToken);
        client.setTimeoutMs(300);
        const auto started = std::chrono::steady_clock::now();
        const HttpResponse response = client.shutdown();
        const long long elapsed = elapsedMsSince(started);
        CHECK(response.status_code == 0);
        CHECK(!response.error.empty());
        CHECK(response.body.empty());
        CHECK(response.error.find(kSyntheticToken) == std::string::npos);
        CHECK(elapsed < 1500);
        if (saturated) {
            CHECK(response.error.find("timed out") != std::string::npos);
        }

        for (const int fd : fillers) {
            ::close(fd);
        }
        ::close(listen_fd);
        ::unlink(backlog_path.c_str());
    }

    // Slow drip: headers and a partial body, then nothing.
    {
        const auto started = std::chrono::steady_clock::now();
        const HttpResponse response = scriptedExchange(
            scratch.path() + "/slow.sock",
            [](int fd, const std::atomic<bool>& stopping) {
                readRequestHead(fd);
                sendAll(fd, "HTTP/1.1 200 OK\r\nContent-Length: 32\r\n\r\n{\"st");
                for (int i = 0; i < 80 && !stopping.load(); ++i) {
                    std::this_thread::sleep_for(std::chrono::milliseconds(25));
                }
            },
            300);
        CHECK(response.status_code == 0);
        CHECK(!response.error.empty());
        CHECK(response.error.find("timed out") != std::string::npos);
        CHECK(elapsedMsSince(started) < 1500);
    }

    // Truncated Content-Length body: EOF before the promised length.
    {
        const HttpResponse response = scriptedExchange(
            scratch.path() + "/truncated.sock",
            [](int fd, const std::atomic<bool>&) {
                readRequestHead(fd);
                sendAll(fd, "HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nshort");
            },
            2000);
        CHECK(response.status_code == 0);
        CHECK(response.error.find("truncated") != std::string::npos);
    }

    // Malformed chunk size line.
    {
        const HttpResponse response = scriptedExchange(
            scratch.path() + "/badchunk.sock",
            [](int fd, const std::atomic<bool>&) {
                readRequestHead(fd);
                sendAll(fd,
                        "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\nabc\r\n");
            },
            2000);
        CHECK(response.status_code == 0);
        CHECK(response.error.find("chunk") != std::string::npos);
    }

    // Chunked payload without its terminator.
    {
        const HttpResponse response = scriptedExchange(
            scratch.path() + "/openchunk.sock",
            [](int fd, const std::atomic<bool>&) {
                readRequestHead(fd);
                sendAll(fd, "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n");
            },
            2000);
        CHECK(response.status_code == 0);
        CHECK(response.error.find("truncated") != std::string::npos);
    }

    // `chunkedx` is not the `chunked` token: the body must be framed until EOF.
    {
        const HttpResponse response = scriptedExchange(
            scratch.path() + "/notchunked.sock",
            [](int fd, const std::atomic<bool>&) {
                readRequestHead(fd);
                sendAll(fd, "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunkedx\r\n\r\nplain-body");
            },
            2000);
        CHECK(response.error.empty());
        CHECK(response.status_code == 200);
        CHECK(response.body == "plain-body");
    }

    // Well-formed chunked response with a chunk extension and a trailer.
    {
        const HttpResponse response = scriptedExchange(
            scratch.path() + "/goodchunk.sock",
            [](int fd, const std::atomic<bool>&) {
                readRequestHead(fd);
                sendAll(fd, "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                            "5;ext=1\r\nhello\r\n0\r\nX-Trailer: 1\r\n\r\n");
            },
            2000);
        CHECK(response.error.empty());
        CHECK(response.status_code == 200);
        CHECK(response.body == "hello");
    }

    // Empty response, and a status line that is not HTTP at all.
    {
        const HttpResponse empty = scriptedExchange(
            scratch.path() + "/empty.sock",
            [](int fd, const std::atomic<bool>&) { readRequestHead(fd); }, 2000);
        CHECK(empty.status_code == 0);
        CHECK(!empty.error.empty());

        const HttpResponse garbage = scriptedExchange(
            scratch.path() + "/garbage.sock",
            [](int fd, const std::atomic<bool>&) {
                readRequestHead(fd);
                sendAll(fd, "NOT-HTTP\r\n\r\n");
            },
            2000);
        CHECK(garbage.status_code == 0);
        CHECK(garbage.error.find("status line") != std::string::npos);
    }

    // The response cap is enforced from the Content-Length header alone.
    {
        const HttpResponse response = scriptedExchange(
            scratch.path() + "/cap.sock",
            [](int fd, const std::atomic<bool>&) {
                readRequestHead(fd);
                sendAll(fd, "HTTP/1.1 200 OK\r\nContent-Length: 64\r\n\r\n" +
                                std::string(64, 'x'));
            },
            2000, 16);
        CHECK(response.status_code == 0);
        CHECK(response.error.find("cap") != std::string::npos);
    }
}

// ---- gap 3: the shutdown ladder escalates graceful -> SIGTERM -> SIGKILL ----

void test_shutdown_ladder_escalation() {
    TempDir scratch("/tmp/kd-ladder-XXXXXX");
    REQUIRE(!scratch.path().empty());

    std::string linger_script;
    std::string stubborn_script;
    if (!writeFakeEngine(scratch.path(), "linger", &linger_script) ||
        !writeFakeEngine(scratch.path(), "stubborn", &stubborn_script)) {
        std::printf("  NOTE: no usable python interpreter; skipping\n");
        return;
    }

    std::uint16_t port = 0;
    REQUIRE(pickFreeLoopbackPort(&port));

    // Answers the graceful shutdown but keeps running: SIGTERM must finish it.
    {
        EngineConfig config = fakeEngineConfig(linger_script, scratch.path(), port);
        config.shutdown_timeout_ms = 2000;
        EngineSupervisor supervisor(config);
        std::string error;
        if (!supervisor.start(error)) {
            reportFailure(__FILE__, __LINE__, "linger engine failed to start: " + error);
            return;
        }
        const pid_t pid = supervisor.pid();
        REQUIRE(pid > 0);
        const auto started = std::chrono::steady_clock::now();
        CHECK(supervisor.stop());
        const long long elapsed = elapsedMsSince(started);
        CHECK(!supervisor.isRunning());
        CHECK(supervisor.pid() == -1);
        errno = 0;
        CHECK(::kill(pid, 0) == -1 && errno == ESRCH);
        CHECK(elapsed < 5000);
        const std::string status = supervisor.statusJson();
        CHECK(status.find("\"last_exit\":{\"code\":-1,\"signal\":15}") != std::string::npos);
        CHECK(!statPath(config.uds_path).exists);
    }

    // Ignores SIGTERM as well: only SIGKILL can end it, and stop() still reaps.
    {
        EngineConfig config = fakeEngineConfig(stubborn_script, scratch.path(), port);
        config.shutdown_timeout_ms = 2000;
        EngineSupervisor supervisor(config);
        std::string error;
        if (!supervisor.start(error)) {
            reportFailure(__FILE__, __LINE__, "stubborn engine failed to start: " + error);
            return;
        }
        const pid_t pid = supervisor.pid();
        REQUIRE(pid > 0);
        const auto started = std::chrono::steady_clock::now();
        CHECK(supervisor.stop());
        const long long elapsed = elapsedMsSince(started);
        CHECK(!supervisor.isRunning());
        CHECK(supervisor.pid() == -1);
        errno = 0;
        CHECK(::kill(pid, 0) == -1 && errno == ESRCH);
        CHECK(elapsed >= 1500);  // it waited out the grace window and SIGTERM
        CHECK(elapsed < 15000);
        const std::string status = supervisor.statusJson();
        CHECK(status.find("\"last_exit\":{\"code\":-1,\"signal\":9}") != std::string::npos);
        CHECK(!statPath(config.uds_path).exists);
        CHECK(supervisor.stop());  // idempotent
    }
}

// ---- gap 4: a broken engine fails fast instead of burning the timeout -------

void test_startup_failure_fast_fail() {
    TempDir scratch("/tmp/kd-fast-XXXXXX");
    REQUIRE(!scratch.path().empty());

    std::string script;
    if (!writeFakeEngine(scratch.path(), "exit", &script)) {
        std::printf("  NOTE: no usable python interpreter; skipping\n");
        return;
    }

    std::uint16_t port = 0;
    REQUIRE(pickFreeLoopbackPort(&port));
    const EngineConfig config = fakeEngineConfig(script, scratch.path(), port);

    {
        EngineSupervisor supervisor(config);
        std::string error;
        const auto started = std::chrono::steady_clock::now();
        CHECK(!supervisor.start(error));
        CHECK(error.find("exited during startup") != std::string::npos);
        CHECK(elapsedMsSince(started) < 5000);
        CHECK(supervisor.pid() == -1);
        CHECK(!supervisor.isRunning());
    }

    std::string unauthorized_script;
    REQUIRE(writeFakeEngine(scratch.path(), "unauthorized", &unauthorized_script));
    {
        EngineConfig bad_auth = config;
        bad_auth.python_executable = unauthorized_script;
        EngineSupervisor supervisor(bad_auth);
        std::string error;
        const auto started = std::chrono::steady_clock::now();
        CHECK(!supervisor.start(error));
        CHECK(error.find("401") != std::string::npos);
        CHECK(elapsedMsSince(started) < 5000);
        CHECK(supervisor.pid() == -1);
    }

    std::string badhealth_script;
    REQUIRE(writeFakeEngine(scratch.path(), "badhealth", &badhealth_script));
    {
        EngineConfig bad_health = config;
        bad_health.python_executable = badhealth_script;
        EngineSupervisor supervisor(bad_health);
        std::string error;
        const auto started = std::chrono::steady_clock::now();
        CHECK(!supervisor.start(error));
        CHECK(error.find("logos_mode") != std::string::npos);
        CHECK(elapsedMsSince(started) < 5000);
        CHECK(supervisor.pid() == -1);
    }

    // Every failed start must have released supervisor.lock and left no engine.
    std::string healthy_script;
    REQUIRE(writeFakeEngine(scratch.path(), "normal", &healthy_script));
    EngineConfig healthy = config;
    healthy.python_executable = healthy_script;
    EngineSupervisor supervisor(healthy);
    std::string error;
    if (!supervisor.start(error)) {
        reportFailure(__FILE__, __LINE__, "engine failed to start after earlier failures: " +
                                              error);
        return;
    }
    CHECK(supervisor.isRunning());
    CHECK(supervisor.stop());
}

// ---- gap 5: only this engine's loopback handoff URL is ever accepted --------

void test_handoff_url_validation() {
    const std::uint16_t port = 8770;
    const std::string prefix = "http://127.0.0.1:8770/api/auth/handoff?token=";
    const std::string token = "syntheticHandoffToken0123456789abcdef_-";

    CHECK(EngineSupervisor::validateHandoffUrl(prefix + token, port));
    CHECK(EngineSupervisor::validateHandoffUrl(prefix + std::string(16, 'a'), port));
    CHECK(!EngineSupervisor::validateHandoffUrl(prefix + std::string(15, 'a'), port));

    CHECK(!EngineSupervisor::validateHandoffUrl("", port));
    CHECK(!EngineSupervisor::validateHandoffUrl("http://127.0.0.1:8770/api/auth/handoff?token=",
                                                port));
    CHECK(!EngineSupervisor::validateHandoffUrl(
        "http://evil.example.com/api/auth/handoff?token=" + token, port));
    CHECK(!EngineSupervisor::validateHandoffUrl("http://localhost:8770/api/auth/handoff?token=" +
                                                    token,
                                                port));
    CHECK(!EngineSupervisor::validateHandoffUrl("http://[::1]:8770/api/auth/handoff?token=" +
                                                    token,
                                                port));
    CHECK(!EngineSupervisor::validateHandoffUrl("http://[::1]evil.com/api/auth/handoff?token=" +
                                                    token,
                                                port));
    CHECK(!EngineSupervisor::validateHandoffUrl("http://user@127.0.0.1:8770/api/auth/handoff?token=" +
                                                    token,
                                                port));
    CHECK(!EngineSupervisor::validateHandoffUrl("https://127.0.0.1:8770/api/auth/handoff?token=" +
                                                    token,
                                                port));
    CHECK(!EngineSupervisor::validateHandoffUrl("http://127.0.0.1:8771/api/auth/handoff?token=" +
                                                    token,
                                                port));
    CHECK(!EngineSupervisor::validateHandoffUrl("http://127.0.0.1/api/auth/handoff?token=" +
                                                    token,
                                                port));
    CHECK(!EngineSupervisor::validateHandoffUrl("http://127.0.0.1:8770/api/auth/login?token=" +
                                                    token,
                                                port));
    CHECK(!EngineSupervisor::validateHandoffUrl("http://127.0.0.1:8770//api/auth/handoff?token=" +
                                                    token,
                                                port));
    CHECK(!EngineSupervisor::validateHandoffUrl(prefix + token + "&next=/", port));
    CHECK(!EngineSupervisor::validateHandoffUrl(prefix + token + "/", port));
    CHECK(!EngineSupervisor::validateHandoffUrl(prefix + token + " ", port));
    CHECK(!EngineSupervisor::validateHandoffUrl(prefix + token + "\r\nX-Injected: 1", port));
    CHECK(!EngineSupervisor::validateHandoffUrl(prefix + "tok\x01" "en0123456789abcdef", port));
    CHECK(!EngineSupervisor::validateHandoffUrl(prefix + "tok\xc3\xa9" "en0123456789abcdef",
                                                port));
    CHECK(!EngineSupervisor::validateHandoffUrl(prefix + "abcdefghijklmnop.qr", port));

    // End to end: an engine that answers with an off-box URL is refused.
    TempDir scratch("/tmp/kd-handoff-XXXXXX");
    REQUIRE(!scratch.path().empty());
    std::string script;
    if (!writeFakeEngine(scratch.path(), "badurl", &script)) {
        std::printf("  NOTE: no usable python interpreter; skipping live handoff check\n");
        return;
    }
    std::uint16_t live_port = 0;
    REQUIRE(pickFreeLoopbackPort(&live_port));
    const EngineConfig config = fakeEngineConfig(script, scratch.path(), live_port);
    EngineSupervisor supervisor(config);
    std::string error;
    if (!supervisor.start(error)) {
        reportFailure(__FILE__, __LINE__, "badurl engine failed to start: " + error);
        return;
    }
    std::string url;
    std::string url_error;
    CHECK(!supervisor.requestLoginHandoffUrl(url, url_error));
    CHECK(url.empty());
    CHECK(url_error.find("refusing") != std::string::npos);
    CHECK(url_error.find("evil.example.com") == std::string::npos);
    CHECK(supervisor.stop());
}

// ---- gap 6 (M2/M3): path hardening, lock safety, socket ownership ----------

void test_filesystem_and_lock_safety() {
    TempDir scratch("/tmp/kd-fs-XXXXXX");
    REQUIRE(!scratch.path().empty());

    const auto base_config = [&scratch]() {
        EngineConfig config;
        // /bin/sh is a valid, executable regular file: every case below fails
        // before anything is spawned.
        config.python_executable = "/bin/sh";
        config.working_dir = scratch.path();
        config.data_dir = scratch.path() + "/vault";
        config.uds_path = scratch.path() + "/vault/run/control.sock";
        config.port = 8770;
        config.auth_passphrase = kSyntheticPassphrase;
        return config;
    };

    {
        EngineConfig config = base_config();
        config.data_dir = "relative/vault";
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        CHECK(error.find("absolute") != std::string::npos);
    }
    {
        EngineConfig config = base_config();
        config.data_dir = scratch.path() + "/vault/../vault";
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        CHECK(error.find("..") != std::string::npos);
    }
    {
        EngineConfig config = base_config();
        config.uds_path = "run/control.sock";
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        CHECK(error.find("absolute") != std::string::npos);
    }
    {
        EngineConfig config = base_config();
        config.uds_path = scratch.path() + "/vault/../control.sock";
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        CHECK(error.find("..") != std::string::npos);
    }
    {
        // A symlinked vault root must never be followed.
        const std::string real_vault = scratch.path() + "/real_vault";
        const std::string link_vault = scratch.path() + "/link_vault";
        REQUIRE(::mkdir(real_vault.c_str(), 0700) == 0);
        REQUIRE(::symlink(real_vault.c_str(), link_vault.c_str()) == 0);
        EngineConfig config = base_config();
        config.data_dir = link_vault;
        config.uds_path = link_vault + "/run/control.sock";
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        if (error.find("symlink") == std::string::npos) {
            reportFailure(__FILE__, __LINE__, "unexpected symlink rejection: " + error);
        }
        CHECK(error.find("symlink") != std::string::npos);
        CHECK(!statPath(real_vault + "/run").exists);
    }
    {
        // A pre-existing group/world-accessible directory is refused, never
        // silently chmodded.
        const std::string open_vault = scratch.path() + "/open_vault";
        REQUIRE(::mkdir(open_vault.c_str(), 0755) == 0);
        REQUIRE(::chmod(open_vault.c_str(), 0755) == 0);
        EngineConfig config = base_config();
        config.data_dir = open_vault;
        config.uds_path = open_vault + "/run/control.sock";
        EngineSupervisor supervisor(config);
        std::string error;
        CHECK(!supervisor.start(error));
        CHECK(error.find("group/world-accessible") != std::string::npos);
        CHECK(statPath(open_vault).mode == 0755);
    }

    std::string script;
    if (!writeFakeEngine(scratch.path(), "normal", &script)) {
        std::printf("  NOTE: no usable python interpreter; skipping lock/socket checks\n");
        return;
    }
    std::uint16_t port = 0;
    REQUIRE(pickFreeLoopbackPort(&port));
    const EngineConfig config = fakeEngineConfig(script, scratch.path(), port);

    {
        EngineSupervisor first(config);
        std::string error;
        if (!first.start(error)) {
            reportFailure(__FILE__, __LINE__, "fake engine failed to start: " + error);
            return;
        }

        // A second supervisor on the same vault is refused by supervisor.lock.
        EngineConfig second_config = config;
        second_config.uds_path = config.data_dir + "/run/second.sock";
        EngineSupervisor second(second_config);
        std::string second_error;
        CHECK(!second.start(second_error));
        CHECK(second_error.find("supervisor.lock") != std::string::npos);
        CHECK(second.pid() == -1);
        CHECK(first.isRunning());

        const PathFacts lock_facts = statPath(config.data_dir + "/supervisor.lock");
        CHECK(lock_facts.exists);
        CHECK(lock_facts.mode == 0600);

        CHECK(first.stop());
        // The lock file is never unlinked: a second supervisor must never be
        // able to lock a different inode.
        CHECK(statPath(config.data_dir + "/supervisor.lock").exists);
    }

    {
        // A regular file that replaced the socket must survive stop().
        EngineSupervisor supervisor(config);
        std::string error;
        REQUIRE(supervisor.start(error));
        REQUIRE(statPath(config.uds_path).is_socket);
        ::unlink(config.uds_path.c_str());
        {
            std::ofstream out(config.uds_path, std::ios::binary | std::ios::trunc);
            out << "not a socket";
        }
        CHECK(supervisor.stop());
        const PathFacts facts = statPath(config.uds_path);
        CHECK(facts.exists);
        CHECK(!facts.is_socket);
        ::unlink(config.uds_path.c_str());
    }

    {
        // A *different* socket now living at the same path must survive too.
        EngineSupervisor supervisor(config);
        std::string error;
        REQUIRE(supervisor.start(error));
        ::unlink(config.uds_path.c_str());
        const int fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
        REQUIRE(fd >= 0);
        sockaddr_un addr{};
        addr.sun_family = AF_UNIX;
        std::memcpy(addr.sun_path, config.uds_path.data(), config.uds_path.size());
        REQUIRE(::bind(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0);
        REQUIRE(::listen(fd, 1) == 0);
        struct stat before {};
        REQUIRE(::lstat(config.uds_path.c_str(), &before) == 0);
        CHECK(supervisor.stop());
        struct stat after {};
        CHECK(::lstat(config.uds_path.c_str(), &after) == 0);
        CHECK(S_ISSOCK(after.st_mode));
        CHECK(after.st_dev == before.st_dev);
        CHECK(after.st_ino == before.st_ino);
        ::close(fd);
        ::unlink(config.uds_path.c_str());
    }
}

// ---- gap 6: the handoff URL is gated on an explicit caller allowlist -------

void test_handoff_caller_allowlist() {
    KinDeskCoreModule module;
    const std::vector<std::string>& defaults = KinDeskCoreModule::defaultAllowedHandoffCallers();
    CHECK(std::find(defaults.begin(), defaults.end(), "kindesk_ui") != defaults.end());
    CHECK(std::find(defaults.begin(), defaults.end(), "kindesk_ui_backend") != defaults.end());
    CHECK(std::find(defaults.begin(), defaults.end(), "basecamp_shell") != defaults.end());

    std::string url;
    std::string error;
    CHECK(!module.requestLoginHandoffUrl("", url, error));
    CHECK(error == "unauthorized caller");
    CHECK(url.empty());

    CHECK(!module.requestLoginHandoffUrl("evil_caller", url, error));
    CHECK(error == "unauthorized caller");
    CHECK(error.find("evil_caller") == std::string::npos);
    CHECK(url.empty());

    module.setAllowedHandoffCallers({"kindesk_ui"});
    CHECK(!module.requestLoginHandoffUrl("basecamp_shell", url, error));
    CHECK(error == "unauthorized caller");

    // An allowlisted caller reaches the supervisor; no engine is running here.
    CHECK(!module.requestLoginHandoffUrl("kindesk_ui", url, error));
    CHECK(error != "unauthorized caller");
    CHECK(error.find("not running") != std::string::npos);

    // An empty allowlist disables handoff minting entirely.
    module.setAllowedHandoffCallers({});
    CHECK(!module.requestLoginHandoffUrl("kindesk_ui", url, error));
    CHECK(error == "unauthorized caller");
}

struct TestCase {
    const char* name;
    void (*fn)();
};

const TestCase kTests[] = {
    {"test_config_validation", &test_config_validation},
    {"test_uds_client_auth_and_health", &test_uds_client_auth_and_health},
    {"test_env_allowlist_ignores_poisoned_parent", &test_env_allowlist_ignores_poisoned_parent},
    {"test_backlog_timeout_and_framing", &test_backlog_timeout_and_framing},
    {"test_shutdown_ladder_escalation", &test_shutdown_ladder_escalation},
    {"test_startup_failure_fast_fail", &test_startup_failure_fast_fail},
    {"test_handoff_url_validation", &test_handoff_url_validation},
    {"test_filesystem_and_lock_safety", &test_filesystem_and_lock_safety},
    {"test_handoff_caller_allowlist", &test_handoff_caller_allowlist},
    {"test_real_engine_lifecycle_e2e", &test_real_engine_lifecycle_e2e},
};

}  // namespace

int main(int argc, char** argv) {
    ::signal(SIGPIPE, SIG_IGN);

    std::vector<std::string> selected;
    for (int i = 1; i < argc; ++i) {
        selected.emplace_back(argv[i]);
    }
    if (selected.size() == 1 && selected[0] == "--list") {
        for (const TestCase& test : kTests) {
            std::printf("%s\n", test.name);
        }
        return 0;
    }
    for (const std::string& name : selected) {
        const bool known = std::any_of(std::begin(kTests), std::end(kTests),
                                       [&name](const TestCase& test) {
                                           return name == test.name;
                                       });
        if (!known) {
            std::printf("unknown test: %s\n", name.c_str());
            return 2;
        }
    }

    int ran = 0;
    for (const TestCase& test : kTests) {
        if (!selected.empty() &&
            std::find(selected.begin(), selected.end(), test.name) == selected.end()) {
            continue;
        }
        ++ran;
        g_current_test = test.name;
        const int failures_before = g_failures;
        std::printf("[ RUN  ] %s\n", test.name);
        std::fflush(stdout);
        test.fn();
        std::printf("[ %s ] %s\n", g_failures == failures_before ? " OK " : "FAIL", test.name);
        std::fflush(stdout);
    }

    if (g_failures != 0) {
        std::printf("%d of %d check(s) failed\n", g_failures, g_checks);
        return 1;
    }
    std::printf("all %d check(s) passed in %d test(s)\n", g_checks, ran);
    return 0;
}
