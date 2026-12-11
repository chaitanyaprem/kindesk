#include "backup_manager.hpp"

#include <algorithm>
#include <array>
#include <cerrno>
#include <cstring>
#include <filesystem>
#include <functional>
#include <string>
#include <system_error>
#include <utility>
#include <vector>

#include <fcntl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <unistd.h>

#include "engine_supervisor.hpp"
#include "secret_wipe.hpp"
#include "uds_client.hpp"

#ifndef RENAME_NOREPLACE
#define RENAME_NOREPLACE (1u << 0)
#endif

namespace kindesk {
namespace {

constexpr std::size_t kMaxJsonDepth = 32;
constexpr std::size_t kSha256HexLength = 64;
constexpr const char* kDbChunkAadPrefix = "kindesk:backup:db:";
constexpr const char* kFileChunkAadPrefix = "kindesk:backup:file:";
constexpr const char* kManifestAad = "kindesk:backup:manifest";

std::string errnoText(const std::string& what) {
    return what + ": " + std::strerror(errno);
}

bool fail(std::string& error_out, const std::string& message) {
    error_out = message;
    return false;
}

// -------------------------------------------------------------- JSON value --

struct JsonValue {
    enum class Type { Null, Bool, Number, String, Array, Object };

    Type type = Type::Null;
    bool boolean = false;
    std::string text;  // string value, or the raw number token
    std::vector<JsonValue> items;
    std::vector<std::pair<std::string, JsonValue>> members;
};

const JsonValue* findMember(const JsonValue& object, std::string_view key) {
    if (object.type != JsonValue::Type::Object) {
        return nullptr;
    }
    for (const auto& member : object.members) {
        if (member.first == key) {
            return &member.second;
        }
    }
    return nullptr;
}

bool jsonString(const JsonValue& object, std::string_view key, std::string* out) {
    const JsonValue* value = findMember(object, key);
    if (value == nullptr || value->type != JsonValue::Type::String) {
        return false;
    }
    *out = value->text;
    return true;
}

bool jsonSize(const JsonValue& object, std::string_view key, std::size_t* out) {
    const JsonValue* value = findMember(object, key);
    if (value == nullptr || value->type != JsonValue::Type::Number || value->text.empty() ||
        value->text.size() > 18) {
        return false;
    }
    std::size_t parsed = 0;
    for (const char c : value->text) {
        if (c < '0' || c > '9') {
            return false;
        }
        parsed = parsed * 10 + static_cast<std::size_t>(c - '0');
    }
    *out = parsed;
    return true;
}

/// Minimal recursive-descent JSON reader — enough for the engine's snapshot
/// document and for the manifests this module writes. No dependency, no
/// ambiguity, and a hard depth cap.
class JsonParser {
public:
    explicit JsonParser(const std::string& text) : text_(text) {}

    bool parse(JsonValue& out, std::string& error_out) {
        skipWhitespace();
        if (!parseValue(out, 0)) {
            return fail(error_out, "malformed JSON: " + error_);
        }
        skipWhitespace();
        if (pos_ != text_.size()) {
            return fail(error_out, "malformed JSON: trailing data");
        }
        return true;
    }

private:
    void skipWhitespace() {
        while (pos_ < text_.size()) {
            const char c = text_[pos_];
            if (c == ' ' || c == '\t' || c == '\n' || c == '\r') {
                ++pos_;
                continue;
            }
            break;
        }
    }

    bool consume(char expected) {
        if (pos_ < text_.size() && text_[pos_] == expected) {
            ++pos_;
            return true;
        }
        error_ = std::string("expected '") + expected + "'";
        return false;
    }

    bool parseLiteral(const char* literal) {
        const std::size_t length = std::strlen(literal);
        if (text_.compare(pos_, length, literal) != 0) {
            error_ = "invalid literal";
            return false;
        }
        pos_ += length;
        return true;
    }

    bool parseValue(JsonValue& out, std::size_t depth) {
        if (depth > kMaxJsonDepth) {
            error_ = "nesting is too deep";
            return false;
        }
        skipWhitespace();
        if (pos_ >= text_.size()) {
            error_ = "unexpected end of input";
            return false;
        }
        const char c = text_[pos_];
        if (c == '{') {
            return parseObject(out, depth);
        }
        if (c == '[') {
            return parseArray(out, depth);
        }
        if (c == '"') {
            out.type = JsonValue::Type::String;
            return parseString(out.text);
        }
        if (c == 't') {
            out.type = JsonValue::Type::Bool;
            out.boolean = true;
            return parseLiteral("true");
        }
        if (c == 'f') {
            out.type = JsonValue::Type::Bool;
            out.boolean = false;
            return parseLiteral("false");
        }
        if (c == 'n') {
            out.type = JsonValue::Type::Null;
            return parseLiteral("null");
        }
        return parseNumber(out);
    }

    /// RFC 8259 number: `-? (0 | [1-9][0-9]*) ( "." [0-9]+ )? ( [eE] [+-]? [0-9]+ )?`
    bool parseNumber(JsonValue& out) {
        const std::size_t start = pos_;
        if (pos_ < text_.size() && text_[pos_] == '-') {
            ++pos_;
        }
        if (pos_ >= text_.size()) {
            error_ = "invalid number";
            return false;
        }
        if (text_[pos_] == '0') {
            ++pos_;
        } else if (text_[pos_] >= '1' && text_[pos_] <= '9') {
            while (pos_ < text_.size() && text_[pos_] >= '0' && text_[pos_] <= '9') {
                ++pos_;
            }
        } else {
            error_ = "invalid number";
            return false;
        }
        if (pos_ < text_.size() && text_[pos_] == '.') {
            ++pos_;
            if (!consumeDigits()) {
                error_ = "invalid number";
                return false;
            }
        }
        if (pos_ < text_.size() && (text_[pos_] == 'e' || text_[pos_] == 'E')) {
            ++pos_;
            if (pos_ < text_.size() && (text_[pos_] == '+' || text_[pos_] == '-')) {
                ++pos_;
            }
            if (!consumeDigits()) {
                error_ = "invalid number";
                return false;
            }
        }
        out.type = JsonValue::Type::Number;
        out.text = text_.substr(start, pos_ - start);
        return true;
    }

    bool consumeDigits() {
        const std::size_t start = pos_;
        while (pos_ < text_.size() && text_[pos_] >= '0' && text_[pos_] <= '9') {
            ++pos_;
        }
        return pos_ > start;
    }

    bool parseString(std::string& out) {
        if (!consume('"')) {
            return false;
        }
        out.clear();
        while (pos_ < text_.size()) {
            const char c = text_[pos_++];
            if (c == '"') {
                return true;
            }
            if (c != '\\') {
                // RFC 8259: control characters must be escaped inside a string.
                if (static_cast<unsigned char>(c) < 0x20) {
                    error_ = "unescaped control character in a string";
                    return false;
                }
                out.push_back(c);
                continue;
            }
            if (pos_ >= text_.size()) {
                break;
            }
            const char escape = text_[pos_++];
            switch (escape) {
                case '"': out.push_back('"'); break;
                case '\\': out.push_back('\\'); break;
                case '/': out.push_back('/'); break;
                case 'b': out.push_back('\b'); break;
                case 'f': out.push_back('\f'); break;
                case 'n': out.push_back('\n'); break;
                case 'r': out.push_back('\r'); break;
                case 't': out.push_back('\t'); break;
                case 'u': {
                    unsigned int code = 0;
                    if (!parseHex4(&code)) {
                        return false;
                    }
                    if (code >= 0xd800 && code <= 0xdbff) {
                        // A high surrogate MUST be followed by \u + low surrogate.
                        if (pos_ + 1 >= text_.size() || text_[pos_] != '\\' ||
                            text_[pos_ + 1] != 'u') {
                            error_ = "unpaired high surrogate";
                            return false;
                        }
                        pos_ += 2;
                        unsigned int low = 0;
                        if (!parseHex4(&low)) {
                            return false;
                        }
                        if (low < 0xdc00 || low > 0xdfff) {
                            error_ = "high surrogate is not followed by a low surrogate";
                            return false;
                        }
                        code = 0x10000 + ((code - 0xd800) << 10) + (low - 0xdc00);
                    } else if (code >= 0xdc00 && code <= 0xdfff) {
                        error_ = "bare low surrogate";
                        return false;
                    }
                    appendUtf8(out, code);
                    break;
                }
                default:
                    error_ = "invalid string escape";
                    return false;
            }
        }
        error_ = "unterminated string";
        return false;
    }

    bool parseHex4(unsigned int* out) {
        if (pos_ + 4 > text_.size()) {
            error_ = "truncated \\u escape";
            return false;
        }
        unsigned int value = 0;
        for (std::size_t i = 0; i < 4; ++i) {
            const char digit = text_[pos_ + i];
            unsigned int nibble = 0;
            if (digit >= '0' && digit <= '9') {
                nibble = static_cast<unsigned int>(digit - '0');
            } else if (digit >= 'a' && digit <= 'f') {
                nibble = static_cast<unsigned int>(digit - 'a' + 10);
            } else if (digit >= 'A' && digit <= 'F') {
                nibble = static_cast<unsigned int>(digit - 'A' + 10);
            } else {
                error_ = "invalid \\u escape";
                return false;
            }
            value = value * 16 + nibble;
        }
        pos_ += 4;
        *out = value;
        return true;
    }

    static void appendUtf8(std::string& out, unsigned int code) {
        if (code < 0x80) {
            out.push_back(static_cast<char>(code));
        } else if (code < 0x800) {
            out.push_back(static_cast<char>(0xc0 | (code >> 6)));
            out.push_back(static_cast<char>(0x80 | (code & 0x3f)));
        } else if (code < 0x10000) {
            out.push_back(static_cast<char>(0xe0 | (code >> 12)));
            out.push_back(static_cast<char>(0x80 | ((code >> 6) & 0x3f)));
            out.push_back(static_cast<char>(0x80 | (code & 0x3f)));
        } else {
            out.push_back(static_cast<char>(0xf0 | (code >> 18)));
            out.push_back(static_cast<char>(0x80 | ((code >> 12) & 0x3f)));
            out.push_back(static_cast<char>(0x80 | ((code >> 6) & 0x3f)));
            out.push_back(static_cast<char>(0x80 | (code & 0x3f)));
        }
    }

    bool parseArray(JsonValue& out, std::size_t depth) {
        out.type = JsonValue::Type::Array;
        if (!consume('[')) {
            return false;
        }
        skipWhitespace();
        if (pos_ < text_.size() && text_[pos_] == ']') {
            ++pos_;
            return true;
        }
        while (true) {
            JsonValue item;
            if (!parseValue(item, depth + 1)) {
                return false;
            }
            out.items.push_back(std::move(item));
            skipWhitespace();
            if (pos_ < text_.size() && text_[pos_] == ',') {
                ++pos_;
                continue;
            }
            return consume(']');
        }
    }

    bool parseObject(JsonValue& out, std::size_t depth) {
        out.type = JsonValue::Type::Object;
        if (!consume('{')) {
            return false;
        }
        skipWhitespace();
        if (pos_ < text_.size() && text_[pos_] == '}') {
            ++pos_;
            return true;
        }
        while (true) {
            skipWhitespace();
            std::string key;
            if (!parseString(key)) {
                return false;
            }
            skipWhitespace();
            if (!consume(':')) {
                return false;
            }
            JsonValue value;
            if (!parseValue(value, depth + 1)) {
                return false;
            }
            out.members.emplace_back(std::move(key), std::move(value));
            skipWhitespace();
            if (pos_ < text_.size() && text_[pos_] == ',') {
                ++pos_;
                continue;
            }
            return consume('}');
        }
    }

    const std::string& text_;
    std::size_t pos_ = 0;
    std::string error_;
};

std::string jsonEscape(const std::string& value) {
    static const char kHexDigits[] = "0123456789abcdef";
    std::string out;
    out.reserve(value.size() + 8);
    for (const char raw : value) {
        const unsigned char c = static_cast<unsigned char>(raw);
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) {
                    out += "\\u00";
                    out.push_back(kHexDigits[c >> 4]);
                    out.push_back(kHexDigits[c & 0x0f]);
                } else {
                    out.push_back(raw);
                }
                break;
        }
    }
    return out;
}

// ------------------------------------------------------------- path safety --

bool isHexOfLength(const std::string& value, std::size_t length) {
    if (value.size() != length) {
        return false;
    }
    for (const char c : value) {
        const bool hex = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
        if (!hex) {
            return false;
        }
    }
    return true;
}

/// No leading `/`, no `..` component, no NUL, no empty component.
bool validateRelpath(const std::string& relpath, std::string& error_out) {
    if (relpath.empty()) {
        return fail(error_out, "empty relative path");
    }
    if (relpath.front() == '/') {
        return fail(error_out, "absolute path in a vault manifest");
    }
    if (relpath.find('\0') != std::string::npos) {
        return fail(error_out, "NUL byte in a vault manifest path");
    }
    std::size_t pos = 0;
    while (pos <= relpath.size()) {
        const std::size_t slash = relpath.find('/', pos);
        const std::string component =
            relpath.substr(pos, slash == std::string::npos ? std::string::npos : slash - pos);
        if (component.empty()) {
            return fail(error_out, "empty path component in a vault manifest");
        }
        if (component == ".." || component == ".") {
            return fail(error_out, "unsafe path component in a vault manifest");
        }
        if (slash == std::string::npos) {
            break;
        }
        pos = slash + 1;
    }
    return true;
}

/// `tmp/snapshots/<32 hex>/kindesk.db` and nothing else.
bool validateSnapshotDbRelpath(const std::string& relpath, std::string& error_out) {
    const std::string prefix = "tmp/snapshots/";
    const std::string suffix = "/kindesk.db";
    if (relpath.size() != prefix.size() + 32 + suffix.size() ||
        relpath.compare(0, prefix.size(), prefix) != 0 ||
        relpath.compare(relpath.size() - suffix.size(), suffix.size(), suffix) != 0 ||
        !isHexOfLength(relpath.substr(prefix.size(), 32), 32)) {
        return fail(error_out, "snapshot database path is not a staged snapshot");
    }
    return true;
}

bool isAbsolutePath(const std::string& value) {
    return !value.empty() && value.front() == '/';
}

bool hasDotDotComponent(const std::string& value) {
    std::size_t pos = 0;
    while (pos <= value.size()) {
        const std::size_t slash = value.find('/', pos);
        const std::string component =
            value.substr(pos, slash == std::string::npos ? std::string::npos : slash - pos);
        if (component == "..") {
            return true;
        }
        if (slash == std::string::npos) {
            break;
        }
        pos = slash + 1;
    }
    return false;
}

/// Creates `path` as a 0700 directory or accepts an existing private one.
bool ensurePrivateDir(const std::string& path, std::string& error_out) {
    const int existing = ::open(path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (existing >= 0) {
        struct stat st {};
        const bool stat_ok = ::fstat(existing, &st) == 0;
        ::close(existing);
        if (!stat_ok) {
            return fail(error_out, errnoText("fstat " + path));
        }
        if (st.st_uid != ::geteuid()) {
            return fail(error_out, "refusing to use a directory owned by another user: " + path);
        }
        if ((st.st_mode & 0777) & 0077) {
            return fail(error_out,
                        "refusing to use a group/world-accessible directory: " + path);
        }
        return true;
    }
    if (errno == ELOOP || errno == ENOTDIR) {
        struct stat link_st {};
        if (::lstat(path.c_str(), &link_st) == 0 && S_ISLNK(link_st.st_mode)) {
            return fail(error_out, "refusing to follow a symlink: " + path);
        }
        return fail(error_out, errnoText("open " + path));
    }
    if (errno != ENOENT) {
        return fail(error_out, errnoText("open " + path));
    }
    if (::mkdir(path.c_str(), 0700) != 0) {
        return fail(error_out, errnoText("mkdir(0700) " + path));
    }
    const int created = ::open(path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (created < 0) {
        return fail(error_out, errnoText("open " + path));
    }
    struct stat created_st {};
    const bool stat_ok = ::fstat(created, &created_st) == 0;
    const bool chmod_ok = ::fchmod(created, 0700) == 0;
    ::close(created);
    if (!stat_ok || !chmod_ok) {
        return fail(error_out, errnoText("fchmod(0700) " + path));
    }
    if (created_st.st_uid != ::geteuid()) {
        return fail(error_out, "refusing to use a directory owned by another user: " + path);
    }
    return true;
}

/// Walks `relpath` below `base` one component at a time with `O_NOFOLLOW`, so a
/// symlink anywhere on the way fails closed. When `create_dirs` is set the
/// intermediate directories are created 0700. Returns an fd for the parent
/// directory of the final component.
bool openParentDir(const std::string& base, const std::string& relpath, bool create_dirs,
                   int* dir_fd_out, std::string& final_name_out, std::string& error_out) {
    *dir_fd_out = -1;
    int fd = ::open(base.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return fail(error_out, errnoText("open " + base));
    }
    std::size_t pos = 0;
    while (true) {
        const std::size_t slash = relpath.find('/', pos);
        if (slash == std::string::npos) {
            final_name_out = relpath.substr(pos);
            break;
        }
        const std::string component = relpath.substr(pos, slash - pos);
        if (create_dirs && ::mkdirat(fd, component.c_str(), 0700) != 0 && errno != EEXIST) {
            const std::string reason = errnoText("mkdirat " + component);
            ::close(fd);
            return fail(error_out, reason);
        }
        const int next = ::openat(fd, component.c_str(),
                                  O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        if (next < 0) {
            const std::string reason = errnoText("openat " + component);
            ::close(fd);
            return fail(error_out, reason);
        }
        ::close(fd);
        fd = next;
        pos = slash + 1;
    }
    if (final_name_out.empty()) {
        ::close(fd);
        return fail(error_out, "empty final path component");
    }
    *dir_fd_out = fd;
    return true;
}

bool openRegularFile(const std::string& base, const std::string& relpath, int* fd_out,
                     std::string& error_out) {
    *fd_out = -1;
    int dir_fd = -1;
    std::string name;
    if (!openParentDir(base, relpath, false, &dir_fd, name, error_out)) {
        return false;
    }
    const int fd = ::openat(dir_fd, name.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    ::close(dir_fd);
    if (fd < 0) {
        return fail(error_out, errnoText("openat " + relpath));
    }
    struct stat st {};
    if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode)) {
        ::close(fd);
        return fail(error_out, "refusing to read a path that is not a regular file: " + relpath);
    }
    *fd_out = fd;
    return true;
}

bool readUpTo(int fd, std::uint8_t* buffer, std::size_t want, std::size_t* got_out,
              std::string& error_out) {
    *got_out = 0;
    while (*got_out < want) {
        const ssize_t n = ::read(fd, buffer + *got_out, want - *got_out);
        if (n > 0) {
            *got_out += static_cast<std::size_t>(n);
            continue;
        }
        if (n == 0) {
            return true;  // clean EOF
        }
        if (errno == EINTR) {
            continue;
        }
        return fail(error_out, errnoText("read"));
    }
    return true;
}

bool writeAll(int fd, const std::uint8_t* data, std::size_t size) {
    std::size_t written = 0;
    while (written < size) {
        const ssize_t n = ::write(fd, data + written, size - written);
        if (n > 0) {
            written += static_cast<std::size_t>(n);
            continue;
        }
        if (n < 0 && errno == EINTR) {
            continue;
        }
        return false;
    }
    return true;
}

/// 16 hex characters of CSPRNG entropy for a private staging directory name.
bool randomHex16(std::string& out, std::string& error_out) {
    std::array<std::uint8_t, 8> suffix{};
    std::string error;
    if (!randomBytes(suffix.data(), suffix.size(), &error)) {
        return fail(error_out, "failed to generate a staging directory name: " + error);
    }
    out = toHex(suffix);
    return true;
}

std::string parentDirOf(const std::string& path) {
    const std::size_t slash = path.find_last_of('/');
    if (slash == std::string::npos) {
        return std::string();
    }
    if (slash == 0) {
        return std::string("/");
    }
    return path.substr(0, slash);
}

/// `renameat2(..., RENAME_NOREPLACE)` with a fail-closed fallback for kernels
/// or filesystems that do not implement the flag: the destination must not
/// exist, and a destination that appeared concurrently aborts the move.
bool renameNoReplace(int old_dfd, const std::string& old_name, int new_dfd,
                     const std::string& new_name, std::string& error_out) {
#if defined(SYS_renameat2)
    const long rc = ::syscall(SYS_renameat2, old_dfd, old_name.c_str(), new_dfd,
                              new_name.c_str(), static_cast<unsigned int>(RENAME_NOREPLACE));
    if (rc == 0) {
        return true;
    }
    if (errno != ENOSYS && errno != EINVAL) {
        return fail(error_out, errnoText("renameat2 " + new_name));
    }
#endif
    struct stat st {};
    if (::fstatat(new_dfd, new_name.c_str(), &st, AT_SYMLINK_NOFOLLOW) == 0) {
        return fail(error_out, "refusing to replace an existing path: " + new_name);
    }
    if (errno != ENOENT) {
        return fail(error_out, errnoText("fstatat " + new_name));
    }
    if (::renameat(old_dfd, old_name.c_str(), new_dfd, new_name.c_str()) != 0) {
        return fail(error_out, errnoText("renameat " + new_name));
    }
    return true;
}

bool fsyncDirPath(const std::string& path) {
    const int fd = ::open(path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return false;
    }
    const bool ok = ::fsync(fd) == 0;
    ::close(fd);
    return ok;
}

/// `fsync`s `root` and every directory below it, so a crash after the final
/// rename cannot leave an empty-but-valid-looking vault directory.
bool fsyncTree(const std::string& root, std::string& error_out) {
    std::error_code ec;
    std::vector<std::string> directories{root};
    for (std::filesystem::recursive_directory_iterator it(root, ec), end; it != end;
         it.increment(ec)) {
        if (ec) {
            return fail(error_out, "failed to walk the staging directory");
        }
        std::error_code type_ec;
        if (it->is_directory(type_ec) && !type_ec) {
            directories.push_back(it->path().string());
        }
    }
    if (ec) {
        return fail(error_out, "failed to walk the staging directory");
    }
    for (const std::string& directory : directories) {
        if (!fsyncDirPath(directory)) {
            return fail(error_out, errnoText("fsync " + directory));
        }
    }
    return true;
}

/// Recursively removes the staging directory on EVERY exit path unless the
/// restore committed. Nothing may survive a failed restore.
class StagingGuard {
public:
    explicit StagingGuard(std::string path) : path_(std::move(path)) {}
    ~StagingGuard() {
        if (!armed_ || path_.empty()) {
            return;
        }
        std::error_code ec;
        std::filesystem::remove_all(path_, ec);
    }
    StagingGuard(const StagingGuard&) = delete;
    StagingGuard& operator=(const StagingGuard&) = delete;

    void commit() { armed_ = false; }

private:
    std::string path_;
    bool armed_ = true;
};

/// Wipes a plaintext string on every exit path.
class WipeGuard {
public:
    explicit WipeGuard(std::string& value) : value_(value) {}
    ~WipeGuard() { wipeString(value_); }
    WipeGuard(const WipeGuard&) = delete;
    WipeGuard& operator=(const WipeGuard&) = delete;

private:
    std::string& value_;
};

/// Unlinks a partially restored temporary file unless the restore committed it.
class TempFileGuard {
public:
    TempFileGuard(int dir_fd, std::string temp_name)
        : dir_fd_(dir_fd), temp_name_(std::move(temp_name)) {}
    ~TempFileGuard() {
        if (!committed_ && dir_fd_ >= 0 && !temp_name_.empty()) {
            ::unlinkat(dir_fd_, temp_name_.c_str(), 0);
        }
    }
    TempFileGuard(const TempFileGuard&) = delete;
    TempFileGuard& operator=(const TempFileGuard&) = delete;

    void commit() { committed_ = true; }

private:
    int dir_fd_;
    std::string temp_name_;
    bool committed_ = false;
};

/// Owns a directory descriptor for the duration of one restore step.
class DirFdGuard {
public:
    explicit DirFdGuard(int fd) : fd_(fd) {}
    ~DirFdGuard() {
        if (fd_ >= 0) {
            ::close(fd_);
        }
    }
    DirFdGuard(const DirFdGuard&) = delete;
    DirFdGuard& operator=(const DirFdGuard&) = delete;

private:
    int fd_;
};

std::string dbChunkAad(const std::string& sha256, std::size_t index) {
    return std::string(kDbChunkAadPrefix) + sha256 + ":" + std::to_string(index);
}

/// Last-resort scan for `"snapshot_id":"<32 hex>"` in a response the strict
/// parser rejected. The staging directory must still be deleted, so a malformed
/// document can never leave a full database copy behind.
std::string extractSnapshotIdLoose(const std::string& json) {
    const std::string needle = "\"snapshot_id\"";
    std::size_t pos = json.find(needle);
    while (pos != std::string::npos) {
        std::size_t cursor = pos + needle.size();
        while (cursor < json.size() && (json[cursor] == ' ' || json[cursor] == '\t' ||
                                        json[cursor] == '\n' || json[cursor] == '\r')) {
            ++cursor;
        }
        if (cursor < json.size() && json[cursor] == ':') {
            ++cursor;
            while (cursor < json.size() && (json[cursor] == ' ' || json[cursor] == '\t' ||
                                            json[cursor] == '\n' || json[cursor] == '\r')) {
                ++cursor;
            }
            if (cursor < json.size() && json[cursor] == '"' &&
                cursor + 33 <= json.size() &&
                isHexOfLength(json.substr(cursor + 1, 32), 32)) {
                return json.substr(cursor + 1, 32);
            }
        }
        pos = json.find(needle, pos + needle.size());
    }
    return std::string();
}

std::string fileChunkAad(const std::string& sha256, std::size_t index) {
    return std::string(kFileChunkAadPrefix) + sha256 + ":" + std::to_string(index);
}

struct ManifestFile {
    std::string relpath;
    std::size_t size = 0;
    std::string sha256;
    std::vector<std::string> chunks;
};

struct Manifest {
    std::uint32_t epoch = 0;
    std::size_t db_size = 0;
    std::string db_sha256;
    std::vector<std::string> db_chunks;
    std::vector<ManifestFile> files;
};

bool readChunkList(const JsonValue& object, std::string_view key,
                   std::vector<std::string>* out) {
    const JsonValue* value = findMember(object, key);
    if (value == nullptr || value->type != JsonValue::Type::Array) {
        return false;
    }
    out->clear();
    for (const JsonValue& item : value->items) {
        if (item.type != JsonValue::Type::String || !isValidCid(item.text)) {
            return false;
        }
        out->push_back(item.text);
    }
    return true;
}

bool parseManifest(const std::string& json, Manifest& manifest, std::string& error_out) {
    JsonValue root;
    JsonParser parser(json);
    if (!parser.parse(root, error_out)) {
        return false;
    }
    if (root.type != JsonValue::Type::Object) {
        return fail(error_out, "manifest is not a JSON object");
    }
    std::size_t version = 0;
    if (!jsonSize(root, "version", &version) || version != 1) {
        return fail(error_out, "unsupported manifest version");
    }
    std::size_t epoch = 0;
    if (!jsonSize(root, "epoch", &epoch) || epoch == 0 || epoch > 0xffffffffu) {
        return fail(error_out, "manifest has no usable epoch");
    }
    manifest.epoch = static_cast<std::uint32_t>(epoch);

    const JsonValue* db = findMember(root, "db");
    if (db == nullptr || db->type != JsonValue::Type::Object) {
        return fail(error_out, "manifest has no database section");
    }
    if (!jsonSize(*db, "size", &manifest.db_size) ||
        !jsonString(*db, "sha256", &manifest.db_sha256) ||
        !isHexOfLength(manifest.db_sha256, kSha256HexLength) ||
        !readChunkList(*db, "chunks", &manifest.db_chunks)) {
        return fail(error_out, "manifest database section is malformed");
    }

    const JsonValue* files = findMember(root, "files");
    if (files == nullptr || files->type != JsonValue::Type::Array) {
        return fail(error_out, "manifest has no file list");
    }
    manifest.files.clear();
    for (const JsonValue& item : files->items) {
        if (item.type != JsonValue::Type::Object) {
            return fail(error_out, "manifest file entry is not an object");
        }
        ManifestFile file;
        if (!jsonString(item, "relpath", &file.relpath) || !jsonSize(item, "size", &file.size) ||
            !jsonString(item, "sha256", &file.sha256) ||
            !isHexOfLength(file.sha256, kSha256HexLength) ||
            !readChunkList(item, "chunks", &file.chunks)) {
            return fail(error_out, "manifest file entry is malformed");
        }
        if (!validateRelpath(file.relpath, error_out)) {
            return false;
        }
        manifest.files.push_back(std::move(file));
    }
    return true;
}

std::string buildManifestJson(std::uint32_t epoch, const std::string& snapshot_id,
                              const std::string& created_at, std::size_t chunk_size,
                              const Manifest& manifest) {
    std::string json;
    json.reserve(512 + manifest.files.size() * 256);
    json += "{\"version\":1,\"epoch\":";
    json += std::to_string(epoch);
    json += ",\"snapshot_id\":\"";
    json += jsonEscape(snapshot_id);
    json += "\",\"created_at\":\"";
    json += jsonEscape(created_at);
    json += "\",\"chunk_size\":";
    json += std::to_string(chunk_size);
    json += ",\"db\":{\"size\":";
    json += std::to_string(manifest.db_size);
    json += ",\"sha256\":\"";
    json += manifest.db_sha256;
    json += "\",\"chunks\":[";
    for (std::size_t i = 0; i < manifest.db_chunks.size(); ++i) {
        if (i > 0) {
            json += ',';
        }
        json += '"';
        json += manifest.db_chunks[i];
        json += '"';
    }
    json += "]},\"files\":[";
    for (std::size_t i = 0; i < manifest.files.size(); ++i) {
        const ManifestFile& file = manifest.files[i];
        if (i > 0) {
            json += ',';
        }
        json += "{\"relpath\":\"";
        json += jsonEscape(file.relpath);
        json += "\",\"size\":";
        json += std::to_string(file.size);
        json += ",\"sha256\":\"";
        json += file.sha256;
        json += "\",\"chunks\":[";
        for (std::size_t j = 0; j < file.chunks.size(); ++j) {
            if (j > 0) {
                json += ',';
            }
            json += '"';
            json += file.chunks[j];
            json += '"';
        }
        json += "]}";
    }
    json += "]}";
    return json;
}

}  // namespace

// ----------------------------------------------------------------- backup --

BackupManager::BackupManager(StorageAdapter& storage, const HouseholdRootKey& root_key,
                             std::uint32_t epoch, std::size_t chunk_size)
    : storage_(storage),
      root_key_(&root_key),
      epoch_(epoch),
      chunk_size_(chunk_size == 0 ? kDefaultChunkPlaintextBytes : chunk_size) {}

BackupManager::BackupManager(StorageAdapter& storage, const EpochKeyring& keyring,
                             std::uint32_t epoch, std::size_t chunk_size)
    : storage_(storage),
      keyring_(&keyring),
      epoch_(epoch),
      chunk_size_(chunk_size == 0 ? kDefaultChunkPlaintextBytes : chunk_size) {}

bool BackupManager::backupSubKey(std::uint32_t epoch, SubKey& out,
                                 std::string* error_out) const {
    if (keyring_ != nullptr) {
        const EpochKey* key = keyring_->find(epoch);
        if (key == nullptr) {
            if (error_out != nullptr) {
                *error_out = "no epoch key for epoch " + std::to_string(epoch) +
                             " in this device's keyring";
            }
            return false;
        }
        return deriveBackupSubKey(*key, out, error_out);
    }
    if (root_key_ == nullptr) {
        if (error_out != nullptr) {
            *error_out = "backup manager has neither a root key nor a keyring";
        }
        return false;
    }
    return deriveBackupKey(*root_key_, epoch, out, error_out);
}

std::string BackupManager::dedupKey(std::uint32_t epoch, const std::string& sha256,
                                    std::size_t size) const {
    return std::to_string(epoch) + ":" + sha256 + ":" + std::to_string(size);
}

bool BackupManager::loadDedupFromManifest(const std::string& manifest_cid,
                                          std::string& error_out) {
    error_out.clear();
    if (!isValidCid(manifest_cid)) {
        return fail(error_out, "malformed manifest CID");
    }
    std::vector<std::uint8_t> blob;
    if (!storage_.getBlob(manifest_cid, blob, error_out)) {
        return false;
    }
    EnvelopeHeader header;
    if (!inspectEnvelopeHeader(blob, header, &error_out)) {
        return false;
    }
    SubKey kek;
    if (!backupSubKey(header.epoch, kek, &error_out)) {
        return false;
    }
    SecretBytes plaintext;
    if (!unsealEnvelope(kek, EnvelopeKind::BackupManifest, blob, kManifestAad, plaintext,
                        &error_out)) {
        return false;
    }
    std::string json(reinterpret_cast<const char*>(plaintext.data()), plaintext.size());
    const WipeGuard json_guard(json);
    Manifest manifest;
    if (!parseManifest(json, manifest, error_out)) {
        return false;
    }
    for (const ManifestFile& file : manifest.files) {
        dedup_[dedupKey(manifest.epoch, file.sha256, file.size)] = file.chunks;
    }
    return true;
}

bool BackupManager::createBackupFromSnapshotJson(const std::string& snapshot_json,
                                                 const std::string& data_dir,
                                                 BackupResult& result_out,
                                                 std::string& error_out) {
    error_out.clear();
    result_out = BackupResult();
    if (!isAbsolutePath(data_dir) || hasDotDotComponent(data_dir)) {
        return fail(error_out, "data_dir must be an absolute path without \"..\"");
    }
    if (epoch_ == 0) {
        return fail(error_out, "backup epoch must be at least 1");
    }

    JsonValue root;
    JsonParser parser(snapshot_json);
    if (!parser.parse(root, error_out)) {
        return false;
    }
    if (root.type != JsonValue::Type::Object) {
        return fail(error_out, "snapshot document is not a JSON object");
    }

    std::string snapshot_id;
    std::string created_at;
    std::string db_relpath;
    std::size_t db_size = 0;
    std::string db_sha256;
    if (!jsonString(root, "snapshot_id", &snapshot_id) ||
        !isHexOfLength(snapshot_id, 32) ||
        !jsonString(root, "created_at", &created_at) ||
        !jsonString(root, "db_relpath", &db_relpath) ||
        !jsonSize(root, "db_size", &db_size) ||
        !jsonString(root, "db_sha256", &db_sha256) ||
        !isHexOfLength(db_sha256, kSha256HexLength)) {
        return fail(error_out, "snapshot document is missing required fields");
    }
    if (!validateSnapshotDbRelpath(db_relpath, error_out)) {
        return false;
    }
    const JsonValue* files = findMember(root, "files");
    if (files == nullptr || files->type != JsonValue::Type::Array) {
        return fail(error_out, "snapshot document has no file list");
    }

    SubKey kek;
    if (!backupSubKey(epoch_, kek, &error_out)) {
        return false;
    }

    Manifest manifest;
    manifest.epoch = epoch_;

    // ---- database ----
    {
        int fd = -1;
        if (!openRegularFile(data_dir, db_relpath, &fd, error_out)) {
            return false;
        }
        DirFdGuard guard(fd);

        SecretBytes buffer(chunk_size_);
        Sha256Hasher hasher;
        std::size_t total = 0;
        std::size_t index = 0;
        while (true) {
            std::size_t got = 0;
            if (!readUpTo(fd, buffer.data(), buffer.size(), &got, error_out)) {
                return false;
            }
            if (got == 0) {
                break;
            }
            hasher.update(std::span<const std::uint8_t>(buffer.data(), got));
            total += got;

            std::vector<std::uint8_t> sealed;
            if (!sealEnvelope(kek, EnvelopeKind::BackupChunk,
                              std::span<const std::uint8_t>(buffer.data(), got), chunk_size_,
                              dbChunkAad(db_sha256, index), sealed, &error_out)) {
                return false;
            }
            std::string cid;
            if (!storage_.putBlob(sealed, cid, error_out)) {
                return false;
            }
            ++result_out.chunks_uploaded;
            manifest.db_chunks.push_back(cid);
            ++index;
        }
        std::string digest;
        if (!hasher.finalHex(digest)) {
            return fail(error_out, "failed to hash the snapshot database");
        }
        if (total != db_size || digest != db_sha256) {
            return fail(error_out, "snapshot database does not match the snapshot manifest");
        }
        manifest.db_size = db_size;
        manifest.db_sha256 = db_sha256;
        result_out.db_chunks = manifest.db_chunks.size();
    }

    // ---- vault files ----
    const std::string files_root = data_dir + "/files";
    for (const JsonValue& item : files->items) {
        if (item.type != JsonValue::Type::Object) {
            return fail(error_out, "snapshot file entry is not an object");
        }
        ManifestFile file;
        if (!jsonString(item, "relpath", &file.relpath) || !jsonSize(item, "size", &file.size) ||
            !jsonString(item, "sha256", &file.sha256) ||
            !isHexOfLength(file.sha256, kSha256HexLength)) {
            return fail(error_out, "snapshot file entry is malformed");
        }
        if (!validateRelpath(file.relpath, error_out)) {
            return false;
        }

        const std::string key = dedupKey(epoch_, file.sha256, file.size);
        const auto cached = dedup_.find(key);
        if (cached != dedup_.end() && !cached->second.empty()) {
            bool all_present = true;
            for (const std::string& cid : cached->second) {
                // A corrupted stored chunk must never be reused: verify the
                // bytes still hash back to the CID before trusting the cache.
                if (!storage_.verifyBlob(cid)) {
                    all_present = false;
                    break;
                }
            }
            if (all_present) {
                file.chunks = cached->second;
                result_out.chunks_reused += file.chunks.size();
                manifest.files.push_back(file);
                ++result_out.files_count;
                continue;
            }
        }

        int fd = -1;
        if (!openRegularFile(files_root, file.relpath, &fd, error_out)) {
            return false;
        }
        DirFdGuard guard(fd);

        SecretBytes buffer(chunk_size_);
        Sha256Hasher hasher;
        std::size_t total = 0;
        std::size_t index = 0;
        while (true) {
            std::size_t got = 0;
            if (!readUpTo(fd, buffer.data(), buffer.size(), &got, error_out)) {
                return false;
            }
            if (got == 0) {
                break;
            }
            hasher.update(std::span<const std::uint8_t>(buffer.data(), got));
            total += got;

            std::vector<std::uint8_t> sealed;
            if (!sealEnvelope(kek, EnvelopeKind::BackupChunk,
                              std::span<const std::uint8_t>(buffer.data(), got), chunk_size_,
                              fileChunkAad(file.sha256, index), sealed, &error_out)) {
                return false;
            }
            std::string cid;
            if (!storage_.putBlob(sealed, cid, error_out)) {
                return false;
            }
            ++result_out.chunks_uploaded;
            file.chunks.push_back(cid);
            ++index;
        }
        std::string digest;
        if (!hasher.finalHex(digest)) {
            return fail(error_out, "failed to hash a vault file");
        }
        if (total != file.size || digest != file.sha256) {
            return fail(error_out, "vault file changed while the backup was running");
        }
        dedup_[key] = file.chunks;
        manifest.files.push_back(file);
        ++result_out.files_count;
    }

    // ---- manifest ----
    std::string manifest_json =
        buildManifestJson(epoch_, snapshot_id, created_at, chunk_size_, manifest);
    const WipeGuard manifest_guard(manifest_json);
    const std::size_t padded =
        ((manifest_json.size() / kManifestBlockBytes) + 1) * kManifestBlockBytes;
    if (padded > kMaxPaddedPlaintextBytes) {
        return fail(error_out, "manifest is too large to seal");
    }
    std::vector<std::uint8_t> sealed_manifest;
    if (!sealEnvelope(kek, EnvelopeKind::BackupManifest,
                      std::span<const std::uint8_t>(
                          reinterpret_cast<const std::uint8_t*>(manifest_json.data()),
                          manifest_json.size()),
                      padded, kManifestAad, sealed_manifest, &error_out)) {
        return false;
    }
    std::string manifest_cid;
    if (!storage_.putBlob(sealed_manifest, manifest_cid, error_out)) {
        return false;
    }

    result_out.manifest_cid = manifest_cid;
    result_out.epoch = epoch_;
    return true;
}

bool BackupManager::createBackupFromEngine(const EngineSupervisor& supervisor,
                                           BackupResult& result_out, std::string& error_out) {
    error_out.clear();
    result_out = BackupResult();

    std::string snapshot_json;
    if (!supervisor.requestSnapshotJson(snapshot_json, error_out)) {
        return false;
    }

    std::string snapshot_id;
    bool document_usable = false;
    {
        JsonValue root;
        std::string parse_error;
        JsonParser parser(snapshot_json);
        document_usable = parser.parse(root, parse_error) &&
                          jsonString(root, "snapshot_id", &snapshot_id) &&
                          isHexOfLength(snapshot_id, 32);
        if (!document_usable) {
            // Still try to identify the staging directory so the guard below can
            // delete it.
            snapshot_id = extractSnapshotIdLoose(snapshot_json);
        }
    }

    // The staging directory holds a full copy of the database: it must never
    // survive this call, whatever happens next.
    struct SnapshotGuard {
        const EngineSupervisor& supervisor;
        std::string snapshot_id;
        ~SnapshotGuard() {
            if (snapshot_id.empty()) {
                return;
            }
            std::string ignored;
            supervisor.deleteSnapshot(snapshot_id, ignored);
        }
    } guard{supervisor, snapshot_id};

    if (!document_usable) {
        wipeString(snapshot_json);
        return fail(error_out, "engine snapshot response has no usable snapshot id");
    }

    const bool ok = createBackupFromSnapshotJson(snapshot_json, supervisor.config().data_dir,
                                                 result_out, error_out);
    wipeString(snapshot_json);
    return ok;
}

// ---------------------------------------------------------------- restore --

bool BackupManager::restoreBackupToDir(const std::string& manifest_cid,
                                       const std::string& target_data_dir,
                                       std::uint32_t min_allowed_epoch,
                                       RestoreResult& result_out, std::string& error_out) {
    error_out.clear();
    result_out = RestoreResult();

    if (!isValidCid(manifest_cid)) {
        return fail(error_out, "malformed manifest CID");
    }
    if (!isAbsolutePath(target_data_dir) || hasDotDotComponent(target_data_dir) ||
        target_data_dir.find('\0') != std::string::npos ||
        target_data_dir.back() == '/') {
        return fail(error_out, "target_data_dir must be an absolute path without \"..\"");
    }

    std::vector<std::uint8_t> blob;
    if (!storage_.getBlob(manifest_cid, blob, error_out)) {
        return false;
    }
    EnvelopeHeader header;
    if (!inspectEnvelopeHeader(blob, header, &error_out)) {
        return false;
    }
    if (header.kind != EnvelopeKind::BackupManifest) {
        return fail(error_out, "the supplied CID is not a backup manifest");
    }
    if (header.epoch < min_allowed_epoch) {
        return fail(error_out, "manifest epoch is below the minimum allowed epoch");
    }
    SubKey kek;
    if (!backupSubKey(header.epoch, kek, &error_out)) {
        return false;
    }
    SecretBytes plaintext;
    if (!unsealEnvelope(kek, EnvelopeKind::BackupManifest, blob, kManifestAad, plaintext,
                        &error_out)) {
        return false;
    }
    std::string manifest_json(reinterpret_cast<const char*>(plaintext.data()),
                              plaintext.size());
    const WipeGuard manifest_guard(manifest_json);
    Manifest manifest;
    if (!parseManifest(manifest_json, manifest, error_out)) {
        return false;
    }
    if (manifest.epoch != header.epoch) {
        return fail(error_out, "manifest epoch does not match its envelope");
    }

    // ---- staging directory ----
    //
    // Nothing is ever written straight into `target_data_dir`: the whole vault
    // is materialised and verified inside a private staging directory, and only
    // a 100% verified staging directory is moved into place. Any failure at any
    // step removes the staging directory, so `target_data_dir` never holds a
    // half-restored vault and a retry after repairing storage succeeds.
    const int existing_target =
        ::open(target_data_dir.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    const bool target_exists = existing_target >= 0;
    if (!target_exists && errno != ENOENT) {
        return fail(error_out, errnoText("open " + target_data_dir));
    }
    DirFdGuard target_guard(target_exists ? existing_target : -1);

    std::string suffix;
    if (!randomHex16(suffix, error_out)) {
        return false;
    }
    std::string staging_path;
    std::string staging_name;
    if (target_exists) {
        // Case B: an existing (typically empty) vault directory.
        struct stat target_st {};
        if (::fstat(existing_target, &target_st) != 0) {
            return fail(error_out, errnoText("fstat " + target_data_dir));
        }
        if (target_st.st_uid != ::geteuid()) {
            return fail(error_out,
                        "refusing to use a directory owned by another user: " + target_data_dir);
        }
        if ((target_st.st_mode & 0777) != 0700) {
            return fail(error_out,
                        "refusing to restore into a directory that is not 0700: " +
                            target_data_dir);
        }
        struct stat child {};
        if (::fstatat(existing_target, "kindesk.db", &child, AT_SYMLINK_NOFOLLOW) == 0) {
            return fail(error_out, "refusing to overwrite an existing kindesk.db");
        }
        if (::fstatat(existing_target, "files", &child, AT_SYMLINK_NOFOLLOW) == 0) {
            return fail(error_out, "refusing to overwrite an existing files directory");
        }
        staging_name = ".restore-staging-" + suffix;
        staging_path = target_data_dir + "/" + staging_name;
        if (::mkdirat(existing_target, staging_name.c_str(), 0700) != 0) {
            return fail(error_out, errnoText("mkdirat(0700) " + staging_name));
        }
    } else {
        // Case A: the target does not exist yet — stage beside it and rename.
        const std::string parent = parentDirOf(target_data_dir);
        if (parent.empty()) {
            return fail(error_out, "target_data_dir has no parent directory");
        }
        const int parent_fd =
            ::open(parent.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        if (parent_fd < 0) {
            return fail(error_out, errnoText("open " + parent));
        }
        struct stat parent_st {};
        const bool parent_stat_ok = ::fstat(parent_fd, &parent_st) == 0;
        ::close(parent_fd);
        if (!parent_stat_ok) {
            return fail(error_out, errnoText("fstat " + parent));
        }
        if (parent_st.st_uid != ::geteuid()) {
            return fail(error_out,
                        "refusing to use a parent directory owned by another user: " + parent);
        }
        staging_name = ".kindesk-restore-" + suffix;
        staging_path = parent + "/" + staging_name;
        if (::mkdir(staging_path.c_str(), 0700) != 0) {
            return fail(error_out, errnoText("mkdir(0700) " + staging_path));
        }
    }
    StagingGuard staging_guard(staging_path);

    {
        const int staging_check =
            ::open(staging_path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        if (staging_check < 0) {
            return fail(error_out, errnoText("open " + staging_path));
        }
        struct stat staging_st {};
        const bool staging_ok = ::fstat(staging_check, &staging_st) == 0 &&
                                staging_st.st_uid == ::geteuid() &&
                                (staging_st.st_mode & 0777) == 0700;
        ::close(staging_check);
        if (!staging_ok) {
            return fail(error_out, "refusing to use an unsafe staging directory: " +
                                       staging_path);
        }
    }

    const auto restoreStream = [&](int dir_fd, const std::string& final_name,
                                   const std::vector<std::string>& chunks,
                                   const std::string& expected_sha256, std::size_t expected_size,
                                   bool db_aad, std::size_t* written_out) -> bool {
        struct stat existing {};
        if (::fstatat(dir_fd, final_name.c_str(), &existing, AT_SYMLINK_NOFOLLOW) == 0) {
            return fail(error_out, "refusing to overwrite an existing restored file: " +
                                       final_name);
        }
        std::array<std::uint8_t, 8> temp_suffix{};
        std::string random_error;
        if (!randomBytes(temp_suffix.data(), temp_suffix.size(), &random_error)) {
            return fail(error_out, "failed to generate a temporary restore name: " +
                                       random_error);
        }
        const std::string temp_name = ".restore-" + toHex(temp_suffix);
        const int fd = ::openat(dir_fd, temp_name.c_str(),
                                O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
        if (fd < 0) {
            return fail(error_out, errnoText("openat " + temp_name));
        }
        TempFileGuard temp_guard(dir_fd, temp_name);

        Sha256Hasher hasher;
        std::size_t total = 0;
        for (std::size_t index = 0; index < chunks.size(); ++index) {
            std::vector<std::uint8_t> chunk_blob;
            if (!storage_.getBlob(chunks[index], chunk_blob, error_out)) {
                ::close(fd);
                return false;
            }
            SecretBytes chunk;
            const std::string aad = db_aad ? dbChunkAad(expected_sha256, index)
                                           : fileChunkAad(expected_sha256, index);
            if (!unsealEnvelope(kek, EnvelopeKind::BackupChunk, chunk_blob, aad, chunk,
                                &error_out)) {
                ::close(fd);
                return false;
            }
            hasher.update(chunk.view());
            total += chunk.size();
            if (!writeAll(fd, chunk.data(), chunk.size())) {
                const std::string reason = errnoText("write " + temp_name);
                ::close(fd);
                return fail(error_out, reason);
            }
        }

        std::string digest;
        if (!hasher.finalHex(digest)) {
            ::close(fd);
            return fail(error_out, "failed to hash a restored object");
        }
        if (total != expected_size || digest != expected_sha256) {
            ::close(fd);
            return fail(error_out, "restored object does not match the manifest digest");
        }
        const bool synced = ::fchmod(fd, 0600) == 0 && ::fsync(fd) == 0;
        ::close(fd);
        if (!synced) {
            return fail(error_out, errnoText("fsync " + temp_name));
        }
        if (::renameat(dir_fd, temp_name.c_str(), dir_fd, final_name.c_str()) != 0) {
            return fail(error_out, errnoText("renameat " + final_name));
        }
        temp_guard.commit();
        *written_out = total;
        return true;
    };

    // ---- database (into staging) ----
    const int staging_fd =
        ::open(staging_path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (staging_fd < 0) {
        return fail(error_out, errnoText("open " + staging_path));
    }
    DirFdGuard staging_fd_guard(staging_fd);
    {
        std::size_t written = 0;
        if (!restoreStream(staging_fd, "kindesk.db", manifest.db_chunks, manifest.db_sha256,
                           manifest.db_size, true, &written)) {
            return false;
        }
        result_out.db_size = written;
    }

    // ---- vault files (into staging) ----
    const std::string files_root = staging_path + "/files";
    if (!ensurePrivateDir(files_root, error_out)) {
        return false;
    }
    for (const ManifestFile& file : manifest.files) {
        int dir_fd = -1;
        std::string final_name;
        if (!openParentDir(files_root, file.relpath, true, &dir_fd, final_name, error_out)) {
            return false;
        }
        DirFdGuard guard(dir_fd);
        std::size_t written = 0;
        if (!restoreStream(dir_fd, final_name, file.chunks, file.sha256, file.size, false,
                           &written)) {
            return false;
        }
        ++result_out.files_restored;
    }

    if (!fsyncTree(staging_path, error_out)) {
        return false;
    }

    // ---- commit ----
    if (!target_exists) {
        // Case A: one atomic, no-clobber rename of the whole staging directory.
        if (!renameNoReplace(AT_FDCWD, staging_path, AT_FDCWD, target_data_dir, error_out)) {
            return false;
        }
        staging_guard.commit();
        if (!fsyncDirPath(parentDirOf(target_data_dir))) {
            return fail(error_out, errnoText("fsync " + parentDirOf(target_data_dir)));
        }
    } else {
        if (!renameNoReplace(staging_fd, "files", existing_target, "files", error_out)) {
            return false;
        }
        if (!renameNoReplace(staging_fd, "kindesk.db", existing_target, "kindesk.db",
                             error_out)) {
            // Put the files directory back so the guard can remove everything.
            ::renameat(existing_target, "files", staging_fd, "files");
            return false;
        }
        if (::fsync(existing_target) != 0) {
            return fail(error_out, errnoText("fsync " + target_data_dir));
        }
        if (::unlinkat(existing_target, staging_name.c_str(), AT_REMOVEDIR) != 0) {
            return fail(error_out, errnoText("unlinkat " + staging_name));
        }
        staging_guard.commit();
    }

    result_out.epoch = header.epoch;
    return true;
}

}  // namespace kindesk
