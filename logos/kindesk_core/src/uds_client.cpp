#include "uds_client.hpp"

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <climits>
#include <cstdint>
#include <cstring>
#include <string>
#include <thread>
#include <utility>

#include <fcntl.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

#include "secret_wipe.hpp"

namespace kindesk {
namespace {

// The response cap applies to the decoded body; headers get a fixed slack so a
// large header block can never be used to blow past the memory budget.
constexpr std::size_t kHeaderSlackBytes = 64 * 1024;
constexpr std::size_t kMaxChunkLineBytes = 1024;
constexpr std::size_t kMaxTrailerBytes = 8 * 1024;
constexpr std::size_t kReadChunkBytes = 8192;
// A full AF_UNIX accept backlog answers `connect()` with EAGAIN; retrying on a
// short cadence (bounded by the request deadline) is cheaper than a busy loop.
constexpr int kConnectRetryDelayMs = 5;

bool isValidFileSyncKey(const std::string& key) {
    std::size_t prefix = 0;
    if (key.compare(0, 9, "original:") == 0) {
        prefix = 9;
    } else if (key.compare(0, 5, "page:") == 0) {
        prefix = 5;
    } else if (key.compare(0, 6, "dicom:") == 0) {
        prefix = 6;
    } else {
        return false;
    }
    if (key.size() != prefix + 36) {
        return false;
    }
    for (std::size_t i = prefix; i < key.size(); ++i) {
        const char c = key[i];
        const bool ok = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') ||
                        (c >= 'A' && c <= 'F') || c == '-';
        if (!ok) {
            return false;
        }
    }
    return true;
}

bool isLowerHex64Text(const std::string& value) {
    if (value.size() != 64) {
        return false;
    }
    for (const char c : value) {
        if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) {
            return false;
        }
    }
    return true;
}

using Clock = std::chrono::steady_clock;

static_assert(UdsControlClient::kMaxSocketPathBytes < sizeof(sockaddr_un::sun_path),
              "kMaxSocketPathBytes must leave room for the NUL terminator in sun_path");
static_assert(UdsControlClient::kMaxResponseBytesHardCap <=
                  (static_cast<std::size_t>(-1) - kHeaderSlackBytes),
              "the response cap plus header slack must never overflow size_t");

std::string errnoText(const std::string& what) {
    return what + ": " + std::strerror(errno);
}

std::string toLowerAscii(std::string value) {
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

/// Milliseconds left before `deadline`; 0 once it has passed.
int remainingMs(Clock::time_point deadline) {
    const Clock::time_point now = Clock::now();
    if (now >= deadline) {
        return 0;
    }
    const auto left = std::chrono::duration_cast<std::chrono::milliseconds>(deadline - now).count();
    if (left <= 0) {
        return 1;  // sub-millisecond remainder: poll once instead of spinning
    }
    return left > INT_MAX ? INT_MAX : static_cast<int>(left);
}

/// Case-insensitive header lookup over a raw CRLF-separated header block.
bool headerValue(const std::string& headers, const std::string& name, std::string* out) {
    const std::string wanted = toLowerAscii(name);
    std::size_t pos = 0;
    while (pos < headers.size()) {
        std::size_t eol = headers.find("\r\n", pos);
        if (eol == std::string::npos) {
            eol = headers.size();
        }
        const std::string line = headers.substr(pos, eol - pos);
        pos = eol + 2;
        const std::size_t colon = line.find(':');
        if (colon == std::string::npos) {
            continue;
        }
        if (toLowerAscii(trimAscii(line.substr(0, colon))) != wanted) {
            continue;
        }
        *out = trimAscii(line.substr(colon + 1));
        return true;
    }
    return false;
}

/// True only when `value` carries the exact `chunked` transfer-coding token.
///
/// A substring match would accept `chunkedx`, `x-chunked`, or `gzipchunked` and
/// then frame the body with the wrong decoder.
bool hasChunkedToken(const std::string& value) {
    std::size_t pos = 0;
    while (true) {
        const std::size_t comma = value.find(',', pos);
        const std::string token =
            trimAscii(value.substr(pos, comma == std::string::npos ? std::string::npos
                                                                   : comma - pos));
        if (toLowerAscii(token) == "chunked") {
            return true;
        }
        if (comma == std::string::npos) {
            return false;
        }
        pos = comma + 1;
    }
}

bool parseDecimal(const std::string& text, std::size_t* out) {
    if (text.empty()) {
        return false;
    }
    std::size_t value = 0;
    for (const char c : text) {
        if (c < '0' || c > '9') {
            return false;
        }
        const std::size_t digit = static_cast<std::size_t>(c - '0');
        if (value > (static_cast<std::size_t>(-1) - digit) / 10) {
            return false;
        }
        value = value * 10 + digit;
    }
    *out = value;
    return true;
}

/// Incremental `Transfer-Encoding: chunked` decoder.
///
/// The cursor (`pos_`) only ever moves forward, so feeding N bytes costs O(N)
/// in total instead of re-decoding the whole buffer on every `recv()`.
class ChunkedDecoder {
public:
    enum class Status { kNeedMore, kComplete, kError };

    void reset(std::size_t body_start) {
        pos_ = body_start;
        chunk_remaining_ = 0;
        phase_ = Phase::kSizeLine;
    }

    Status feed(const std::string& raw, std::size_t max_body, std::string* body_out,
                std::string* error_out) {
        while (true) {
            switch (phase_) {
                case Phase::kSizeLine: {
                    const std::size_t eol = raw.find("\r\n", pos_);
                    if (eol == std::string::npos) {
                        if (raw.size() - pos_ > kMaxChunkLineBytes) {
                            *error_out =
                                "malformed chunked control response (oversized chunk size line)";
                            return Status::kError;
                        }
                        return Status::kNeedMore;
                    }
                    if (!parseSizeLine(raw.substr(pos_, eol - pos_), max_body, body_out->size(),
                                       error_out)) {
                        return Status::kError;
                    }
                    pos_ = eol + 2;
                    if (chunk_remaining_ == 0) {
                        phase_ = Phase::kTrailer;
                        continue;
                    }
                    phase_ = Phase::kPayload;
                    continue;
                }
                case Phase::kPayload: {
                    const std::size_t available = raw.size() - pos_;
                    const std::size_t take = std::min(available, chunk_remaining_);
                    body_out->append(raw, pos_, take);
                    pos_ += take;
                    chunk_remaining_ -= take;
                    if (chunk_remaining_ > 0) {
                        return Status::kNeedMore;
                    }
                    phase_ = Phase::kPayloadTerminator;
                    continue;
                }
                case Phase::kPayloadTerminator: {
                    if (raw.size() - pos_ < 2) {
                        return Status::kNeedMore;
                    }
                    if (raw.compare(pos_, 2, "\r\n") != 0) {
                        *error_out =
                            "malformed chunked control response (missing chunk terminator)";
                        return Status::kError;
                    }
                    pos_ += 2;
                    phase_ = Phase::kSizeLine;
                    continue;
                }
                case Phase::kTrailer: {
                    if (raw.size() - pos_ < 2) {
                        return Status::kNeedMore;
                    }
                    if (raw.compare(pos_, 2, "\r\n") == 0) {
                        pos_ += 2;
                        return Status::kComplete;
                    }
                    const std::size_t end = raw.find("\r\n\r\n", pos_);
                    if (end == std::string::npos) {
                        if (raw.size() - pos_ > kMaxTrailerBytes) {
                            *error_out =
                                "malformed chunked control response (oversized trailer section)";
                            return Status::kError;
                        }
                        return Status::kNeedMore;
                    }
                    pos_ = end + 4;
                    return Status::kComplete;
                }
            }
        }
    }

private:
    enum class Phase { kSizeLine, kPayload, kPayloadTerminator, kTrailer };

    bool parseSizeLine(std::string size_line, std::size_t max_body, std::size_t body_size,
                       std::string* error_out) {
        const std::size_t extension = size_line.find(';');
        if (extension != std::string::npos) {
            size_line.resize(extension);
        }
        size_line = trimAscii(size_line);
        if (size_line.empty()) {
            *error_out = "malformed chunked control response (empty chunk size)";
            return false;
        }
        std::size_t chunk_size = 0;
        for (const char c : size_line) {
            std::size_t digit = 0;
            if (c >= '0' && c <= '9') {
                digit = static_cast<std::size_t>(c - '0');
            } else if (c >= 'a' && c <= 'f') {
                digit = static_cast<std::size_t>(c - 'a' + 10);
            } else if (c >= 'A' && c <= 'F') {
                digit = static_cast<std::size_t>(c - 'A' + 10);
            } else {
                *error_out = "malformed chunked control response (bad chunk size)";
                return false;
            }
            // Reject before the multiply can overflow: chunk_size * 16 + digit must
            // stay within max_body, and max_body is far below SIZE_MAX.
            if (chunk_size > max_body / 16 ||
                (chunk_size == max_body / 16 && digit > max_body % 16)) {
                *error_out = "control response body exceeds the configured cap";
                return false;
            }
            chunk_size = chunk_size * 16 + digit;
        }
        if (chunk_size == 0) {
            chunk_remaining_ = 0;
            return true;
        }
        if (chunk_size > max_body || body_size + chunk_size > max_body) {
            *error_out = "control response body exceeds the configured cap";
            return false;
        }
        chunk_remaining_ = chunk_size;
        return true;
    }

    std::size_t pos_ = 0;
    std::size_t chunk_remaining_ = 0;
    Phase phase_ = Phase::kSizeLine;
};

/// Frames one HTTP response out of a growing receive buffer.
///
/// Headers are parsed exactly once — when the terminating CRLFCRLF arrives —
/// and the body is then framed by `Content-Length`, by the incremental chunk
/// decoder, or by read-until-EOF. Nothing re-scans the buffer per `recv()`.
class ResponseAssembler {
public:
    enum class Status { kNeedMore, kComplete, kError };

    explicit ResponseAssembler(std::size_t max_body)
        : max_body_(max_body), raw_cap_(max_body + kHeaderSlackBytes) {}

    ~ResponseAssembler() { wipeString(raw_); }

    ResponseAssembler(const ResponseAssembler&) = delete;
    ResponseAssembler& operator=(const ResponseAssembler&) = delete;

    Status feed(const char* data, std::size_t length, HttpResponse* out) {
        if (raw_.size() + length > raw_cap_) {
            out->error = "control response exceeds the " + std::to_string(max_body_) +
                         " byte cap";
            return Status::kError;
        }
        raw_.append(data, length);
        return advance(out, false);
    }

    /// Finalises framing at a clean EOF; a truncated message becomes an error.
    Status finish(HttpResponse* out) { return advance(out, true); }

private:
    enum class Mode { kContentLength, kChunked, kUntilEof };

    Status advance(HttpResponse* out, bool at_eof) {
        if (!headers_parsed_) {
            const std::size_t header_end = raw_.find("\r\n\r\n");
            if (header_end == std::string::npos) {
                if (!at_eof) {
                    if (raw_.size() > kHeaderSlackBytes) {
                        out->error = "control response headers exceed the " +
                                     std::to_string(kHeaderSlackBytes) + " byte limit";
                        return Status::kError;
                    }
                    return Status::kNeedMore;
                }
                out->error = raw_.empty() ? "empty control response"
                                          : "incomplete control response headers";
                return Status::kError;
            }
            if (!parseHeaders(header_end, out)) {
                return Status::kError;
            }
            headers_parsed_ = true;
            body_start_ = header_end + 4;
            decoder_.reset(body_start_);
        }

        switch (mode_) {
            case Mode::kContentLength: {
                if (raw_.size() - body_start_ < content_length_) {
                    if (!at_eof) {
                        return Status::kNeedMore;
                    }
                    out->error = "truncated control response body";
                    return Status::kError;
                }
                out->body = raw_.substr(body_start_, content_length_);
                out->error.clear();
                return Status::kComplete;
            }
            case Mode::kChunked: {
                std::string error;
                const ChunkedDecoder::Status status =
                    decoder_.feed(raw_, max_body_, &chunked_body_, &error);
                if (status == ChunkedDecoder::Status::kError) {
                    out->error = error;
                    return Status::kError;
                }
                if (status == ChunkedDecoder::Status::kComplete) {
                    out->body = std::move(chunked_body_);
                    out->error.clear();
                    return Status::kComplete;
                }
                if (!at_eof) {
                    return Status::kNeedMore;
                }
                out->error = "truncated chunked control response";
                return Status::kError;
            }
            case Mode::kUntilEof: {
                if (!at_eof) {
                    return Status::kNeedMore;
                }
                if (raw_.size() - body_start_ > max_body_) {
                    out->error = "control response body exceeds the configured cap";
                    return Status::kError;
                }
                out->body = raw_.substr(body_start_);
                out->error.clear();
                return Status::kComplete;
            }
        }
        return Status::kError;  // unreachable; keeps -Werror happy about returns
    }

    bool parseHeaders(std::size_t header_end, HttpResponse* out) {
        const std::size_t first_eol = raw_.find("\r\n");
        const std::string status_line = raw_.substr(0, first_eol);
        const std::size_t first_space = status_line.find(' ');
        if (first_space == std::string::npos || status_line.compare(0, 5, "HTTP/") != 0) {
            out->error = "malformed control response status line";
            return false;
        }
        std::size_t pos = first_space + 1;
        while (pos < status_line.size() && status_line[pos] == ' ') {
            ++pos;
        }
        std::string digits;
        while (pos < status_line.size() && status_line[pos] >= '0' && status_line[pos] <= '9') {
            digits.push_back(status_line[pos]);
            ++pos;
        }
        if (digits.size() != 3) {
            out->error = "malformed control response status code";
            return false;
        }
        out->status_code =
            (digits[0] - '0') * 100 + (digits[1] - '0') * 10 + (digits[2] - '0');

        const std::size_t header_begin = first_eol + 2;
        const std::size_t header_len =
            header_end > header_begin ? header_end - header_begin : 0;
        const std::string headers = raw_.substr(header_begin, header_len);

        std::string transfer_encoding;
        if (headerValue(headers, "transfer-encoding", &transfer_encoding) &&
            hasChunkedToken(transfer_encoding)) {
            mode_ = Mode::kChunked;
            return true;
        }

        std::string length_value;
        if (headerValue(headers, "content-length", &length_value)) {
            if (!parseDecimal(trimAscii(length_value), &content_length_)) {
                out->error = "malformed control response Content-Length";
                return false;
            }
            if (content_length_ > max_body_) {
                out->error = "control response body exceeds the configured cap";
                return false;
            }
            mode_ = Mode::kContentLength;
            return true;
        }

        mode_ = Mode::kUntilEof;
        return true;
    }

    std::size_t max_body_;
    std::size_t raw_cap_;
    std::string raw_;
    std::string chunked_body_;
    ChunkedDecoder decoder_;
    bool headers_parsed_ = false;
    std::size_t body_start_ = 0;
    std::size_t content_length_ = 0;
    Mode mode_ = Mode::kUntilEof;
};

/// Owns a descriptor for the duration of one request.
class FdGuard {
public:
    explicit FdGuard(int descriptor) : fd_(descriptor) {}
    ~FdGuard() {
        if (fd_ >= 0) {
            ::close(fd_);
        }
    }
    FdGuard(const FdGuard&) = delete;
    FdGuard& operator=(const FdGuard&) = delete;

private:
    int fd_;
};

/// Non-blocking `connect()` bounded by `deadline`.
///
/// A full AF_UNIX accept backlog answers with EAGAIN (never blocks), and an
/// in-progress connect is completed with `poll(POLLOUT)` + `getsockopt(SO_ERROR)`.
/// Either way the call returns by `deadline` at the latest.
bool connectWithDeadline(int fd, const sockaddr_un& addr, Clock::time_point deadline,
                         std::string* error_out) {
    while (true) {
        const int rc = ::connect(fd, reinterpret_cast<const sockaddr*>(&addr), sizeof(addr));
        if (rc == 0) {
            return true;
        }
        if (errno == EINTR) {
            continue;
        }
        if (errno == EINPROGRESS || errno == EALREADY) {
            break;
        }
        if (errno != EAGAIN) {
            *error_out = errnoText("connect(control socket)");
            return false;
        }
        const int left = remainingMs(deadline);
        if (left <= 0) {
            *error_out = "timed out connecting to the control socket";
            return false;
        }
        std::this_thread::sleep_for(
            std::chrono::milliseconds(std::min(left, kConnectRetryDelayMs)));
    }

    while (true) {
        const int left = remainingMs(deadline);
        if (left <= 0) {
            *error_out = "timed out connecting to the control socket";
            return false;
        }
        pollfd pfd{};
        pfd.fd = fd;
        pfd.events = POLLOUT;
        const int rc = ::poll(&pfd, 1, left);
        if (rc < 0) {
            if (errno == EINTR) {
                continue;
            }
            *error_out = errnoText("poll(connect)");
            return false;
        }
        if (rc == 0) {
            *error_out = "timed out connecting to the control socket";
            return false;
        }
        int so_error = 0;
        socklen_t len = sizeof(so_error);
        if (::getsockopt(fd, SOL_SOCKET, SO_ERROR, &so_error, &len) != 0) {
            *error_out = errnoText("getsockopt(SO_ERROR)");
            return false;
        }
        if (so_error == 0) {
            return true;
        }
        errno = so_error;
        *error_out = errnoText("connect(control socket)");
        return false;
    }
}

/// `MSG_NOSIGNAL` is Linux-only. On Apple the socket is marked `SO_NOSIGPIPE`
/// and `send()` is called with `flags = 0`, which is the same contract: a
/// peer reset must not raise SIGPIPE in the Logos host.
int sendFlagsForPlatform() {
#if defined(__APPLE__)
    return 0;
#elif defined(MSG_NOSIGNAL)
    return MSG_NOSIGNAL;
#else
    return 0;
#endif
}

/// Non-blocking, close-on-exec `AF_UNIX` stream socket.
///
/// `SOCK_NONBLOCK` and `SOCK_CLOEXEC` are not visible to Apple Clang when the
/// C++ standard library sets a strict feature-test macro, so Darwin uses
/// `fcntl` after `socket()`.
int openNonblockingUnixSocket(std::string* error_out) {
#if defined(__APPLE__)
    const int fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        *error_out = errnoText("socket(AF_UNIX)");
        return -1;
    }
    if (::fcntl(fd, F_SETFD, FD_CLOEXEC) != 0) {
        *error_out = errnoText("fcntl(FD_CLOEXEC)");
        ::close(fd);
        return -1;
    }
    const int status = ::fcntl(fd, F_GETFL);
    if (status < 0 || ::fcntl(fd, F_SETFL, status | O_NONBLOCK) != 0) {
        *error_out = errnoText("fcntl(O_NONBLOCK)");
        ::close(fd);
        return -1;
    }
    return fd;
#else
    const int fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (fd < 0) {
        *error_out = errnoText("socket(AF_UNIX)");
        return -1;
    }
    return fd;
#endif
}

bool sendAllWithDeadline(int fd, const std::string& text, Clock::time_point deadline,
                         std::string* error_out) {
    const int send_flags = sendFlagsForPlatform();
    std::size_t sent = 0;
    while (sent < text.size()) {
        const ssize_t n = ::send(fd, text.data() + sent, text.size() - sent, send_flags);
        if (n > 0) {
            sent += static_cast<std::size_t>(n);
            continue;
        }
        if (n == 0) {
            // Never report a stale errno here: a zero-length send says nothing
            // about why the peer stopped accepting bytes.
            *error_out = "send(control socket) wrote 0 bytes";
            return false;
        }
        if (errno == EINTR) {
            continue;
        }
        if (errno != EAGAIN && errno != EWOULDBLOCK) {
            *error_out = errnoText("send(control socket)");
            return false;
        }
        const int left = remainingMs(deadline);
        if (left <= 0) {
            *error_out = "timed out sending the control request";
            return false;
        }
        pollfd pfd{};
        pfd.fd = fd;
        pfd.events = POLLOUT;
        const int rc = ::poll(&pfd, 1, left);
        if (rc < 0) {
            if (errno == EINTR) {
                continue;
            }
            *error_out = errnoText("poll(send)");
            return false;
        }
        if (rc == 0) {
            *error_out = "timed out sending the control request";
            return false;
        }
    }
    return true;
}

}  // namespace

UdsControlClient::UdsControlClient(std::string socket_path, std::string bearer_token)
    : socket_path_(std::move(socket_path)),
      bearer_token_(std::move(bearer_token)),
      timeout_ms_(kDefaultTimeoutMs),
      max_response_bytes_(kDefaultMaxResponseBytes) {}

UdsControlClient::~UdsControlClient() { wipeString(bearer_token_); }

bool UdsControlClient::validateSocketPath(const std::string& path, std::string* error_out) {
    const auto fail = [error_out](const std::string& message) {
        if (error_out != nullptr) {
            *error_out = message;
        }
        return false;
    };
    if (path.empty()) {
        return fail("control socket path is empty");
    }
    if (path.find('\0') != std::string::npos) {
        return fail("control socket path contains a NUL byte");
    }
    if (path.size() > kMaxSocketPathBytes) {
        return fail("control socket path is " + std::to_string(path.size()) +
                    " bytes, the AF_UNIX limit is " + std::to_string(kMaxSocketPathBytes));
    }
    sockaddr_un addr{};
    if (path.size() + 1 > sizeof(addr.sun_path)) {
        return fail("control socket path does not fit in sockaddr_un::sun_path");
    }
    return true;
}

void UdsControlClient::setTimeoutMs(int timeout_ms) {
    timeout_ms_ = timeout_ms > 0 ? timeout_ms : kDefaultTimeoutMs;
}

void UdsControlClient::setMaxResponseBytes(std::size_t max_bytes) {
    if (max_bytes == 0) {
        max_response_bytes_ = kDefaultMaxResponseBytes;
        return;
    }
    max_response_bytes_ = std::min(max_bytes, kMaxResponseBytesHardCap);
}

HttpResponse UdsControlClient::get(const std::string& path) { return request("GET", path); }

HttpResponse UdsControlClient::post(const std::string& path) { return request("POST", path); }

HttpResponse UdsControlClient::del(const std::string& path) { return request("DELETE", path); }

HttpResponse UdsControlClient::health() { return request("GET", "/control/health"); }

HttpResponse UdsControlClient::requestLoginHandoff() {
    return request("POST", "/control/login-handoff");
}

HttpResponse UdsControlClient::shutdown() { return request("POST", "/control/shutdown"); }

bool UdsControlClient::isValidSnapshotId(const std::string& snapshot_id) {
    if (snapshot_id.size() != 32) {
        return false;
    }
    for (const char c : snapshot_id) {
        const bool hex = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
        if (!hex) {
            return false;
        }
    }
    return true;
}

HttpResponse UdsControlClient::createSnapshot() {
    // The engine copies the whole database, so this exchange always gets at
    // least the snapshot headroom; a caller that raised either limit keeps it.
    return requestWith("POST", "/control/snapshot", std::max(timeout_ms_, kSnapshotTimeoutMs),
                       std::max(max_response_bytes_, kSnapshotMaxResponseBytes));
}

HttpResponse UdsControlClient::deleteSnapshot(const std::string& snapshot_id) {
    if (!isValidSnapshotId(snapshot_id)) {
        HttpResponse response;
        response.error = "invalid snapshot id";
        return response;
    }
    return requestWith("DELETE", "/control/snapshot/" + snapshot_id,
                       std::max(timeout_ms_, kSnapshotTimeoutMs), max_response_bytes_);
}

HttpResponse UdsControlClient::request(const char* method, const std::string& path) {
    return requestWith(method, path, timeout_ms_, max_response_bytes_);
}

HttpResponse UdsControlClient::requestWith(const char* method, const std::string& path,
                                           int timeout_ms, std::size_t max_response_bytes) {
    return requestWithBody(method, path, std::string(), false, timeout_ms, max_response_bytes);
}

HttpResponse UdsControlClient::postJson(const std::string& path, const std::string& json_body) {
    return requestWithBody("POST", path, json_body, true, timeout_ms_, max_response_bytes_);
}

HttpResponse UdsControlClient::pullSyncEvents(std::int64_t after_seq, int limit) {
    HttpResponse response;
    // Validated before the request is built, so an out-of-range cursor or page
    // size never reaches the engine at all.
    if (after_seq < 0) {
        response.error = "sync cursor must not be negative";
        return response;
    }
    if (limit < 1 || limit > kSyncMaxPageLimit) {
        response.error = "sync page limit must be between 1 and " +
                         std::to_string(kSyncMaxPageLimit);
        return response;
    }
    // `max_bytes` is sent explicitly rather than relying on the engine default,
    // so the page budget this client relies on is pinned in the request itself.
    const std::string path = "/sync/events?after_seq=" + std::to_string(after_seq) +
                             "&limit=" + std::to_string(limit) + "&max_bytes=8388608";
    return requestWithBody("GET", path, std::string(), false,
                           std::max(timeout_ms_, kSyncTimeoutMs),
                           std::max(max_response_bytes_, kSyncMaxResponseBytes));
}

HttpResponse UdsControlClient::pullSyncEventIds(std::int64_t after_seq, int limit) {
    HttpResponse response;
    if (after_seq < 0) {
        response.error = "sync cursor must not be negative";
        return response;
    }
    if (limit < 1 || limit > kSyncMaxEventIdsLimit) {
        response.error = "sync event-id page limit must be between 1 and " +
                         std::to_string(kSyncMaxEventIdsLimit);
        return response;
    }
    const std::string path = "/sync/event-ids?after_seq=" + std::to_string(after_seq) +
                             "&limit=" + std::to_string(limit);
    return requestWithBody("GET", path, std::string(), false,
                           std::max(timeout_ms_, kSyncTimeoutMs),
                           std::max(max_response_bytes_, kSyncMaxResponseBytes));
}

HttpResponse UdsControlClient::applySyncEvents(const std::string& json_body) {
    return requestWithBody("POST", "/sync/apply", json_body, true,
                           std::max(timeout_ms_, kSyncTimeoutMs),
                           std::max(max_response_bytes_, kSyncMaxResponseBytes));
}

HttpResponse UdsControlClient::triggerSyncGenesis() {
    return requestWithBody("POST", "/sync/genesis", std::string(), false,
                           std::max(timeout_ms_, kSyncGenesisTimeoutMs),
                           std::max(max_response_bytes_, kSyncMaxResponseBytes));
}

HttpResponse UdsControlClient::listMissingFiles(const std::string& after, int limit) {
    HttpResponse response;
    if (!after.empty() && !isValidFileSyncKey(after)) {
        response.error = "invalid file key";
        return response;
    }
    if (limit < 1 || limit > kFileMissingMaxLimit) {
        response.error = "file missing limit must be between 1 and " +
                         std::to_string(kFileMissingMaxLimit);
        return response;
    }
    std::string path = "/sync/files/missing?limit=" + std::to_string(limit);
    if (!after.empty()) {
        path += "&after=" + after;
    }
    return requestWithBody("GET", path, std::string(), false,
                           std::max(timeout_ms_, kSyncTimeoutMs),
                           std::max(max_response_bytes_, kSyncMaxResponseBytes));
}

HttpResponse UdsControlClient::describeFiles(const std::vector<std::string>& keys) {
    HttpResponse response;
    if (keys.empty() || keys.size() > kFileDescribeMaxKeys) {
        response.error = "describe requires between 1 and " +
                         std::to_string(kFileDescribeMaxKeys) + " keys";
        return response;
    }
    std::string body = "{\"keys\":[";
    for (std::size_t i = 0; i < keys.size(); ++i) {
        if (!isValidFileSyncKey(keys[i])) {
            response.error = "invalid file key";
            return response;
        }
        if (i != 0) {
            body += ",";
        }
        body += "\"" + keys[i] + "\"";
    }
    body += "]}";
    return requestWithBody("POST", "/sync/files/describe", body, true,
                           std::max(timeout_ms_, kSyncTimeoutMs),
                           std::max(max_response_bytes_, kSyncMaxResponseBytes));
}

HttpResponse UdsControlClient::readFilePiece(const std::string& key, std::uint64_t offset,
                                             std::uint32_t length) {
    HttpResponse response;
    if (!isValidFileSyncKey(key)) {
        response.error = "invalid file key";
        return response;
    }
    if (length < 1 || length > kFilePieceMaxBytes) {
        response.error = "file piece length is out of range";
        return response;
    }
    const std::string path = "/sync/files/piece?key=" + key +
                             "&offset=" + std::to_string(offset) +
                             "&length=" + std::to_string(length);
    return requestWithBody("GET", path, std::string(), false,
                           std::max(timeout_ms_, kSyncTimeoutMs), kFilePieceMaxBytes);
}

HttpResponse UdsControlClient::submitFilePiece(const std::string& key,
                                               const std::string& sha256,
                                               std::uint64_t total, std::uint64_t offset,
                                               std::span<const std::uint8_t> body) {
    const std::string bytes(body.begin(), body.end());
    return submitFilePiece(key, sha256, total, offset, bytes);
}

HttpResponse UdsControlClient::submitFilePiece(const std::string& key,
                                               const std::string& sha256,
                                               std::uint64_t total, std::uint64_t offset,
                                               const std::string& body) {
    HttpResponse response;
    if (!isValidFileSyncKey(key)) {
        response.error = "invalid file key";
        return response;
    }
    if (!isLowerHex64Text(sha256)) {
        response.error = "invalid file sha256";
        return response;
    }
    if (total == 0) {
        response.error = "file total must be positive";
        return response;
    }
    if (body.size() > kFilePieceMaxBytes) {
        response.error = "file piece body exceeds the 1 MiB cap";
        return response;
    }
    const std::string path = "/sync/files/piece?key=" + key + "&sha256=" + sha256 +
                             "&total=" + std::to_string(total) +
                             "&offset=" + std::to_string(offset);
    return requestWithBodyContentType("POST", path, body, "application/octet-stream",
                                      std::max(timeout_ms_, kSyncTimeoutMs),
                                      std::max(max_response_bytes_, kSyncMaxResponseBytes));
}

HttpResponse UdsControlClient::requestWithBody(const char* method, const std::string& path,
                                               const std::string& body, bool json_content_type,
                                               int timeout_ms, std::size_t max_response_bytes) {
    return requestWithBodyContentType(method, path, body,
                                      json_content_type ? "application/json" : nullptr,
                                      timeout_ms, max_response_bytes);
}

HttpResponse UdsControlClient::requestWithBodyContentType(const char* method,
                                                          const std::string& path,
                                                          const std::string& body,
                                                          const char* content_type,
                                                          int timeout_ms,
                                                          std::size_t max_response_bytes) {
    HttpResponse response;

    std::string error;
    if (!validateSocketPath(socket_path_, &error)) {
        response.error = error;
        return response;
    }
    if (path.empty() || path.front() != '/' ||
        path.find_first_of("\r\n ") != std::string::npos) {
        response.error = "control request path must be absolute without spaces or newlines";
        return response;
    }
    if (bearer_token_.empty()) {
        response.error = "control bearer token is empty";
        return response;
    }
    for (const char c : bearer_token_) {
        const unsigned char byte = static_cast<unsigned char>(c);
        if (byte < 0x21 || byte > 0x7e) {
            response.error =
                "control bearer token contains characters that are invalid in an HTTP header";
            return response;
        }
    }

    // One deadline for connect + send + the whole response: a slow-drip server
    // can never stretch the exchange beyond timeout_ms.
    const Clock::time_point deadline = Clock::now() + std::chrono::milliseconds(timeout_ms);

    const int fd = openNonblockingUnixSocket(&response.error);
    if (fd < 0) {
        return response;
    }
    FdGuard guard(fd);
#if defined(__APPLE__)
    // Apple has no MSG_NOSIGNAL. SO_NOSIGPIPE on the socket is what keeps
    // send(..., flags=0) from killing the host with SIGPIPE.
    const int one = 1;
    if (::setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one)) != 0) {
        response.error = errnoText("setsockopt(SO_NOSIGPIPE)");
        return response;
    }
#elif defined(SO_NOSIGPIPE)
    const int one = 1;
    ::setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
#endif

    sockaddr_un addr{};
    addr.sun_family = AF_UNIX;
    // validateSocketPath() guarantees size() + 1 <= sizeof(sun_path), and the
    // zero-initialised struct supplies the NUL terminator: no truncation.
    std::memcpy(addr.sun_path, socket_path_.data(), socket_path_.size());

    if (!connectWithDeadline(fd, addr, deadline, &response.error)) {
        return response;
    }

    const bool has_body = !body.empty() || std::strcmp(method, "POST") == 0 ||
                          std::strcmp(method, "DELETE") == 0;
    std::string request_text;
    request_text.reserve(192 + path.size() + bearer_token_.size() + body.size());
    request_text += method;
    request_text += ' ';
    request_text += path;
    request_text += " HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer ";
    request_text += bearer_token_;
    request_text += "\r\nConnection: close\r\n";
    if (has_body) {
        if (content_type != nullptr && content_type[0] != '\0') {
            request_text += "Content-Type: ";
            request_text += content_type;
            request_text += "\r\n";
        }
        request_text += "Content-Length: " + std::to_string(body.size()) + "\r\n";
    }
    request_text += "\r\n";
    request_text += body;

    const bool sent_ok = sendAllWithDeadline(fd, request_text, deadline, &response.error);
    wipeString(request_text);  // the request line carries the bearer token
    if (!sent_ok) {
        return response;
    }

    ResponseAssembler assembler(max_response_bytes);
    char buffer[kReadChunkBytes];
    while (true) {
        const int left = remainingMs(deadline);
        if (left <= 0) {
            response.error = "timed out reading the control response";
            break;
        }
        pollfd pfd{};
        pfd.fd = fd;
        pfd.events = POLLIN;
        const int rc = ::poll(&pfd, 1, left);
        if (rc < 0) {
            if (errno == EINTR) {
                continue;
            }
            response.error = errnoText("poll(recv)");
            break;
        }
        if (rc == 0) {
            response.error = "timed out reading the control response";
            break;
        }

        const ssize_t n = ::recv(fd, buffer, sizeof(buffer), 0);
        if (n > 0) {
            const ResponseAssembler::Status status =
                assembler.feed(buffer, static_cast<std::size_t>(n), &response);
            if (status == ResponseAssembler::Status::kComplete) {
                break;
            }
            if (status == ResponseAssembler::Status::kError) {
                break;  // response.error already set by the assembler
            }
            continue;
        }
        if (n == 0) {
            const ResponseAssembler::Status status = assembler.finish(&response);
            if (status == ResponseAssembler::Status::kNeedMore) {
                response.error = "incomplete control response";
            }
            break;
        }
        if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) {
            continue;
        }
        response.error = errnoText("recv(control socket)");
        break;
    }

    if (!response.error.empty()) {
        response.status_code = 0;
        wipeString(response.body);
    }
    return response;
}

}  // namespace kindesk
