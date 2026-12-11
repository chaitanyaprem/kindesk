// Minimal, dependency-free JSON reader shared by the backup and sync engines.
//
// It exists so `kindesk_core` never links a JSON library: the documents it
// parses are the engine's own control-plane replies and the manifests this
// module writes. Strict RFC 8259 (no trailing commas, no unescaped control
// characters, surrogate pairs validated) with a hard nesting cap.
#pragma once

#include <cstddef>
#include <cstdint>
#include <cstring>
#include <string>
#include <string_view>
#include <unordered_set>
#include <utility>
#include <vector>

namespace kindesk {

/// Deepest object/array nesting accepted before a document is refused.
constexpr std::size_t kMaxJsonDepth = 32;

// -------------------------------------------------------------- JSON value --

struct JsonValue {
    enum class Type { Null, Bool, Number, String, Array, Object };

    Type type = Type::Null;
    bool boolean = false;
    std::string text;  // string value, or the raw number token
    std::vector<JsonValue> items;
    std::vector<std::pair<std::string, JsonValue>> members;
};

inline const JsonValue* findMember(const JsonValue& object, std::string_view key) {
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

inline bool jsonString(const JsonValue& object, std::string_view key, std::string* out) {
    const JsonValue* value = findMember(object, key);
    if (value == nullptr || value->type != JsonValue::Type::String) {
        return false;
    }
    *out = value->text;
    return true;
}

inline bool jsonSize(const JsonValue& object, std::string_view key, std::size_t* out) {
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
            error_out = "malformed JSON: " + error_;
            return false;
        }
        skipWhitespace();
        if (pos_ != text_.size()) {
            error_out = "malformed JSON: trailing data";
            return false;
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
        // Linear duplicate detection would be quadratic on a hostile document,
        // so member names are tracked in a hash set as they are accepted.
        std::unordered_set<std::string> seen;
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
            // RFC 8259 leaves duplicate member names undefined, and Python's
            // `json` keeps the *last* one while a first-match reader keeps the
            // first. Refusing duplicates outright means the C++ core and the
            // Python engine can never disagree about what a document says.
            if (!seen.insert(key).second) {
                error_ = "duplicate object key";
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

/// The exact number of bytes `jsonEscape()` produces for `value`.
///
/// Callers that assemble a JSON document escape-by-escape use this to reserve
/// the whole output buffer once, so no reallocation ever moves a partially
/// escaped plaintext copy to a second heap block that would then have to be
/// wiped.
inline std::size_t jsonEscapedLength(std::string_view value) {
    std::size_t length = 0;
    for (const char raw : value) {
        const unsigned char c = static_cast<unsigned char>(raw);
        switch (c) {
            case '"':
            case '\\':
            case '\b':
            case '\f':
            case '\n':
            case '\r':
            case '\t':
                length += 2;
                break;
            default:
                length += c < 0x20 ? 6 : 1;
                break;
        }
    }
    return length;
}

/// Appends `value` JSON-escaped straight into `out` — no intermediate copy, so
/// nothing has to be wiped afterwards.
///
/// `out` must already have room for `jsonEscapedLength(value)` more bytes; every
/// caller reserves exactly that first.
inline void appendJsonEscapedTo(std::string& out, std::string_view value) {
    static const char kHexDigits[] = "0123456789abcdef";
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
}

inline std::string jsonEscape(const std::string& value) {
    std::string out;
    out.reserve(jsonEscapedLength(value));
    appendJsonEscapedTo(out, value);
    return out;
}

}  // namespace kindesk
