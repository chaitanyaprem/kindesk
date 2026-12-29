#include "file_sync_worker.hpp"

#include <algorithm>
#include <chrono>
#include <condition_variable>
#include <deque>
#include <map>
#include <mutex>
#include <set>
#include <string>
#include <thread>
#include <utility>

#include "crypto.hpp"
#include "json_min.hpp"
#include "secret_wipe.hpp"

namespace kindesk {
namespace {

constexpr std::size_t kMaxInboxFrames = 64;
constexpr std::size_t kMaxInboxBytes = 48u * 1024u * 1024u;
constexpr std::size_t kMaxFramesPerStep = 8;
constexpr std::size_t kMaxServesPerStep = 16;
constexpr std::size_t kMaxGetsInFlight = 4;
constexpr std::size_t kMaxGetsPerPeer = 16;
constexpr std::size_t kMaxAnsweredIds = 16384;
/// Files being asked for or fetched at once. A scan study can have thousands of
/// slices; asking for all of them would bury the device that has to hash them.
constexpr std::size_t kMaxFilesUnderway = 32;
constexpr std::size_t kMaxRetiredWants = 256;
constexpr std::size_t kMaxServedInfo = 4096;
constexpr int kMissingListLimit = 200;
constexpr std::uint64_t kPeerCacheMs = 2000;
constexpr std::uint64_t kReadyRetryMs = 2000;
constexpr std::uint64_t kHaveWindowMs = 3000;
constexpr std::uint64_t kGetTimeoutMs = 5000;
constexpr std::uint64_t kNoSpacePauseMs = 300000;
constexpr std::uint64_t kIdleListingMs = 30000;
/// While a large scan waits for the user to choose Download.
constexpr std::uint64_t kHeldBackListingMs = 5000;
constexpr std::uint64_t kWakeListingGapMs = 2000;
constexpr std::uint64_t kBusyWakeListingGapMs = 10000;
constexpr int kMaxGetMisses = 3;

using ReqId = std::array<std::uint8_t, kFileRequestIdBytes>;
using PubKey = std::array<std::uint8_t, 32>;

std::uint64_t defaultNowMs() {
    return static_cast<std::uint64_t>(std::chrono::duration_cast<std::chrono::milliseconds>(
                                          std::chrono::system_clock::now().time_since_epoch())
                                          .count());
}

bool parseJsonU64(const JsonValue& object, const char* name, bool& present, std::uint64_t& out) {
    present = false;
    const JsonValue* value = findMember(object, name);
    if (value == nullptr || value->type == JsonValue::Type::Null) {
        return true;
    }
    if (value->type != JsonValue::Type::Number || value->text.empty()) {
        return false;
    }
    std::uint64_t parsed = 0;
    for (const char c : value->text) {
        if (c < '0' || c > '9') {
            return false;
        }
        const std::uint64_t digit = static_cast<std::uint64_t>(c - '0');
        if (parsed > (UINT64_MAX - digit) / 10) {
            return false;
        }
        parsed = parsed * 10 + digit;
    }
    present = true;
    out = parsed;
    return true;
}

std::string pubHex(const PubKey& pub) { return toHex(std::span<const std::uint8_t>(pub.data(), pub.size())); }

struct ParsedMissingItem {
    std::string key;
    bool has_sha = false;
    std::string sha256;
    bool has_size = false;
    std::uint64_t size = 0;
    bool has_partial = false;
    std::string partial_sha256;
    std::uint64_t partial_total = 0;
    std::uint64_t partial_received = 0;
};

struct ParsedMissingPage {
    std::vector<ParsedMissingItem> items;
    std::string next;
    std::uint64_t missing_total = 0;
    std::uint64_t held_back_total = 0;
};

bool parseMissingPage(const std::string& json, ParsedMissingPage& out, std::string& error_out) {
    out = ParsedMissingPage{};
    JsonValue root;
    JsonParser parser(json);
    if (!parser.parse(root, error_out) || root.type != JsonValue::Type::Object) {
        return false;
    }
    bool present = false;
    if (!parseJsonU64(root, "missing_total", present, out.missing_total) || !present ||
        !parseJsonU64(root, "held_back_total", present, out.held_back_total) || !present) {
        return false;
    }
    const JsonValue* next = findMember(root, "next");
    if (next != nullptr && next->type == JsonValue::Type::String) {
        out.next = next->text;
    } else if (next != nullptr && next->type != JsonValue::Type::Null) {
        return false;
    }
    const JsonValue* items = findMember(root, "items");
    if (items == nullptr || items->type != JsonValue::Type::Array) {
        return false;
    }
    for (const JsonValue& entry : items->items) {
        if (entry.type != JsonValue::Type::Object) {
            return false;
        }
        ParsedMissingItem item;
        if (!jsonString(entry, "key", &item.key) || !isValidFileKey(item.key)) {
            return false;
        }
        const JsonValue* sha = findMember(entry, "sha256");
        if (sha != nullptr && sha->type == JsonValue::Type::String) {
            if (!isValidFileSha256(sha->text)) {
                return false;
            }
            item.has_sha = true;
            item.sha256 = sha->text;
        } else if (sha != nullptr && sha->type != JsonValue::Type::Null) {
            return false;
        }
        bool has_size = false;
        if (!parseJsonU64(entry, "size", has_size, item.size)) {
            return false;
        }
        item.has_size = has_size;
        const JsonValue* partial = findMember(entry, "partial");
        if (partial != nullptr && partial->type == JsonValue::Type::Object) {
            std::string partial_sha;
            std::uint64_t total = 0;
            std::uint64_t received = 0;
            bool has_total = false;
            bool has_received = false;
            if (!jsonString(*partial, "sha256", &partial_sha) ||
                !isValidFileSha256(partial_sha) ||
                !parseJsonU64(*partial, "total", has_total, total) || !has_total ||
                !parseJsonU64(*partial, "received", has_received, received) || !has_received ||
                total == 0 || received > total) {
                return false;
            }
            item.has_partial = true;
            item.partial_sha256 = partial_sha;
            item.partial_total = total;
            item.partial_received = received;
        } else if (partial != nullptr && partial->type != JsonValue::Type::Null) {
            return false;
        }
        out.items.push_back(std::move(item));
    }
    return true;
}

bool parseDescribeFiles(const std::string& json, const std::vector<std::string>& requested,
                        std::vector<FileHaveFile>& out, std::string& error_out) {
    out.clear();
    JsonValue root;
    JsonParser parser(json);
    if (!parser.parse(root, error_out) || root.type != JsonValue::Type::Object) {
        return false;
    }
    const JsonValue* files = findMember(root, "files");
    if (files == nullptr || files->type != JsonValue::Type::Array ||
        files->items.size() > kFileMaxHaveFiles) {
        return false;
    }
    for (const JsonValue& entry : files->items) {
        if (entry.type != JsonValue::Type::Object) {
            return false;
        }
        FileHaveFile file;
        std::uint64_t size = 0;
        bool has_size = false;
        if (!jsonString(entry, "key", &file.key) || !isValidFileKey(file.key) ||
            !jsonString(entry, "sha256", &file.sha256) || !isValidFileSha256(file.sha256) ||
            !parseJsonU64(entry, "size", has_size, size) || !has_size) {
            return false;
        }
        if (size == 0) {
            continue;  // a damaged empty file must not hide the others
        }
        file.size = size;
        if (std::find(requested.begin(), requested.end(), file.key) == requested.end()) {
            continue;
        }
        bool duplicate = false;
        for (const FileHaveFile& previous : out) {
            if (previous.key == file.key) {
                duplicate = true;
                break;
            }
        }
        if (!duplicate) {
            out.push_back(std::move(file));
        }
    }
    return true;
}

bool parseSubmitResponse(const std::string& json, std::string& state, std::uint64_t& received,
                         std::string& error_out) {
    state.clear();
    received = 0;
    JsonValue root;
    JsonParser parser(json);
    if (!parser.parse(root, error_out) || root.type != JsonValue::Type::Object) {
        return false;
    }
    if (!jsonString(root, "state", &state) || state.empty()) {
        return false;
    }
    bool present = false;
    if (!parseJsonU64(root, "received", present, received)) {
        return false;
    }
    if (!present) {
        received = 0;
    }
    return true;
}

}  // namespace

struct FileSyncWorker::Impl {
    struct Source {
        PubKey pub{};
        std::string pub_hex;
        std::uint64_t size = 0;
        std::string sha256;
    };
    struct BufferedPiece {
        std::vector<std::uint8_t> data;
        int attempts = 0;
    };
    struct FileItem {
        std::string key;
        /// Position in the engine's listing: small reports come before scans.
        std::size_t order = 0;
        bool has_sha = false;
        std::string sha256;
        bool has_size = false;
        std::uint64_t size = 0;
        bool has_partial = false;
        std::string partial_sha256;
        std::uint64_t partial_total = 0;
        std::uint64_t partial_received = 0;

        std::vector<Source> sources;
        bool want_needed = true;
        bool in_want = false;
        std::uint64_t next_want_at = 0;
        bool has_chosen = false;
        Source chosen;
        bool fetching = false;
        bool has_target = false;
        std::string target_sha256;
        std::uint64_t target_total = 0;
        std::uint64_t engine_received = 0;
        std::uint64_t next_request_offset = 0;
        int pending_attempts = 0;
        int hold_round = 0;
        std::uint64_t hold_until = 0;
        std::set<PubKey> given_up_sources;
        std::map<std::uint64_t, BufferedPiece> buffered;
    };
    struct WantBatch {
        std::vector<std::string> keys;
        std::set<std::string> answered;
        std::uint64_t sent_ms = 0;
    };
    struct OutstandingGet {
        std::string key;
        PubKey peer{};
        std::string peer_hex;
        std::string sha256;
        std::uint64_t total = 0;
        std::uint64_t offset = 0;
        std::uint32_t length = 0;
        std::uint64_t sent_ms = 0;
        int attempts = 0;
    };
    struct ServeJob {
        ReqId request_id{};
        std::string key;
        std::string sha256;
        std::uint64_t offset = 0;
        std::uint32_t length = 0;
    };
    struct ServedInfo {
        std::uint64_t size = 0;
        std::string sha256;
    };
    struct InboxFrame {
        std::vector<std::uint8_t> wire;
    };

    Impl(FileSyncHooks in_hooks, FileSyncConfig in_cfg)
        : hooks(std::move(in_hooks)), cfg(std::move(in_cfg)) {}

    ~Impl() { stop(); }

    // ---------------------------------------------------------- shared ----
    FileSyncHooks hooks;
    FileSyncConfig cfg;
    mutable std::mutex mu;
    std::condition_variable cv;
    bool running = false;
    bool stop_requested = false;
    bool wake_requested = false;
    std::thread thread;
    std::deque<InboxFrame> inbox;
    std::size_t inbox_bytes = 0;
    std::string visible_lan_topic;
    std::uint64_t visible_files_missing = 0;
    std::uint64_t visible_files_held_back = 0;
    std::uint64_t visible_lan_peers = 0;
    bool visible_no_space = false;
    bool visible_active = false;
    std::uint64_t inbox_dropped = 0;
    std::uint64_t frames_rejected = 0;
    std::uint64_t errors = 0;
    std::uint64_t files_received = 0;
    std::uint64_t files_sent = 0;
    std::uint64_t bytes_received = 0;
    std::uint64_t bytes_sent = 0;

    // ---------------------------------------------- step-thread state -----
    std::mutex step_mu;
    bool ready = false;
    std::string lan_topic;
    std::string own_pub_hex;
    std::uint64_t session_gen = 0;
    std::uint64_t next_ready_check = 0;
    std::uint64_t last_step_ms = 0;
    bool have_listed = false;
    bool need_listing = true;
    bool wake_list = false;
    std::uint64_t last_list_ms = 0;
    std::uint64_t next_list_due = 0;
    std::uint64_t completed_since_listing = 0;
    std::uint64_t cached_peers = 0;
    bool peers_valid = false;
    std::uint64_t next_peers_ms = 0;
    bool no_space = false;
    std::uint64_t no_space_until = 0;

    std::map<std::string, FileItem> items;
    std::map<ReqId, WantBatch> want_batches;
    std::map<ReqId, std::vector<std::string>> retired_wants;
    std::deque<ReqId> retired_want_order;
    std::map<ReqId, OutstandingGet> gets;
    std::map<PubKey, std::deque<ServeJob>> serve_queues;
    std::deque<PubKey> serve_peer_order;
    std::map<std::string, ServedInfo> served_info;
    std::deque<ReqId> answered_order;
    std::set<ReqId> answered_set;

    // ---------------------------------------------------------- helpers ---
    void bumpError() {
        std::lock_guard<std::mutex> lock(mu);
        ++errors;
    }
    void bumpBytesReceived(std::uint64_t n) {
        std::lock_guard<std::mutex> lock(mu);
        bytes_received += n;
    }
    void bumpBytesSent(std::uint64_t n) {
        std::lock_guard<std::mutex> lock(mu);
        bytes_sent += n;
    }
    void bumpFilesSent() {
        std::lock_guard<std::mutex> lock(mu);
        ++files_sent;
    }
    void rejectFrame() {
        std::lock_guard<std::mutex> lock(mu);
        ++frames_rejected;
    }
    void setActive(bool value) {
        std::lock_guard<std::mutex> lock(mu);
        visible_active = value;
    }
    void setNoSpace(bool value) {
        std::lock_guard<std::mutex> lock(mu);
        visible_no_space = value;
    }
    void setListingCounts(std::uint64_t missing, std::uint64_t held_back) {
        std::lock_guard<std::mutex> lock(mu);
        visible_files_missing = missing;
        visible_files_held_back = held_back;
    }
    void setLanPeers(std::uint64_t peers) {
        std::lock_guard<std::mutex> lock(mu);
        visible_lan_peers = peers;
    }
    void setVisibleTopic(const std::string& topic) {
        std::lock_guard<std::mutex> lock(mu);
        visible_lan_topic = topic;
    }

    void wipeInboxLocked() {
        for (InboxFrame& frame : inbox) {
            wipeBytes(frame.wire.data(), frame.wire.size());
        }
        inbox.clear();
        inbox_bytes = 0;
    }

    void wipeItemBuffers(FileItem& item) {
        for (auto& entry : item.buffered) {
            wipeBytes(entry.second.data.data(), entry.second.data.size());
        }
        item.buffered.clear();
    }

    void cancelGetsForKey(const std::string& key) {
        for (auto it = gets.begin(); it != gets.end();) {
            if (it->second.key == key) {
                it = gets.erase(it);
            } else {
                ++it;
            }
        }
    }

    void cancelAllGets() { gets.clear(); }

    void dropTransferState() {
        cancelAllGets();
        for (auto& entry : items) {
            wipeItemBuffers(entry.second);
        }
        items.clear();
        want_batches.clear();
        retired_wants.clear();
        retired_want_order.clear();
        serve_queues.clear();
        serve_peer_order.clear();
        served_info.clear();
        answered_set.clear();
        answered_order.clear();
        no_space = false;
        no_space_until = 0;
        have_listed = false;
        need_listing = true;
        wake_list = false;
        completed_since_listing = 0;
        last_list_ms = 0;
        next_list_due = 0;
    }

    void clearSharedReadyState() {
        {
            std::lock_guard<std::mutex> lock(mu);
            visible_lan_topic.clear();
            visible_files_missing = 0;
            visible_files_held_back = 0;
            visible_no_space = false;
            visible_active = false;
            wipeInboxLocked();
        }
    }

    bool addAnswered(const ReqId& id) {
        if (answered_set.find(id) != answered_set.end()) {
            return false;
        }
        answered_set.insert(id);
        answered_order.push_back(id);
        while (answered_order.size() > kMaxAnsweredIds) {
            answered_set.erase(answered_order.front());
            answered_order.pop_front();
        }
        return true;
    }

    bool makeRequestId(ReqId& out) {
        std::string error;
        if (!randomBytes(out.data(), out.size(), &error)) {
            bumpError();
            return false;
        }
        return true;
    }

    bool sendFrame(const OpenedFileFrame& frame, std::uint64_t now) {
        (void)now;
        if (!hooks.seal || !hooks.flood) {
            bumpError();
            return false;
        }
        std::vector<std::uint8_t> plaintext;
        std::string error;
        if (!encodeFilePlaintext(frame, plaintext, &error)) {
            bumpError();
            return false;
        }
        std::vector<std::uint8_t> wire;
        bool sealed = false;
        try {
            sealed = hooks.seal(session_gen, frame.request_id, plaintext, wire, error);
        } catch (...) {
            sealed = false;
        }
        wipeBytes(plaintext.data(), plaintext.size());
        if (!sealed || wire.empty()) {
            bumpError();
            return false;
        }
        bool ok = false;
        try {
            hooks.flood(lan_topic, wire);
            ok = true;
        } catch (...) {
            ok = false;
        }
        if (!ok) {
            bumpError();
        }
        return ok;
    }

    // ----------------------------------------------------------- listing --
    void mergeListing(const ParsedMissingPage& page) {
        std::map<std::string, ParsedMissingItem> fresh;
        std::map<std::string, std::size_t> order;
        for (const ParsedMissingItem& item : page.items) {
            fresh[item.key] = item;
            order.emplace(item.key, order.size());
        }
        for (auto it = items.begin(); it != items.end();) {
            if (fresh.find(it->first) == fresh.end()) {
                cancelGetsForKey(it->first);
                wipeItemBuffers(it->second);
                it = items.erase(it);
            } else {
                ++it;
            }
        }
        for (const auto& entry : fresh) {
            const auto known = items.find(entry.first);
            if (known != items.end()) {
                known->second.order = order[entry.first];
                continue;
            }
            const ParsedMissingItem& parsed = entry.second;
            FileItem item;
            item.key = parsed.key;
            item.order = order[entry.first];
            item.has_sha = parsed.has_sha;
            item.sha256 = parsed.sha256;
            item.has_size = parsed.has_size;
            item.size = parsed.size;
            item.has_partial = parsed.has_partial;
            item.partial_sha256 = parsed.partial_sha256;
            item.partial_total = parsed.partial_total;
            item.partial_received = parsed.partial_received;
            items.emplace(entry.first, std::move(item));
        }
    }

    bool doListing(std::uint64_t now) {
        next_list_due = now + kReadyRetryMs;  // a failing engine is not asked every step
        if (!hooks.list_missing) {
            bumpError();
            return false;
        }
        ParsedMissingPage combined;
        std::string after;
        bool first_page = true;
        std::uint64_t missing_total = 0;
        std::uint64_t held_back_total = 0;
        for (int page_count = 0; page_count < 1000; ++page_count) {
            std::string json;
            try {
                json = hooks.list_missing(after, kMissingListLimit);
            } catch (...) {
                bumpError();
                return false;
            }
            ParsedMissingPage page;
            std::string parse_error;
            if (!parseMissingPage(json, page, parse_error)) {
                bumpError();
                return false;
            }
            if (first_page) {
                missing_total = page.missing_total;
                held_back_total = page.held_back_total;
                first_page = false;
            }
            combined.items.insert(combined.items.end(), page.items.begin(), page.items.end());
            if (page.next.empty() || page.next == after) {
                break;
            }
            after = page.next;
        }
        mergeListing(combined);
        setListingCounts(missing_total, held_back_total);
        have_listed = true;
        need_listing = false;
        wake_list = false;
        completed_since_listing = 0;
        last_list_ms = now;
        next_list_due = now + (held_back_total > 0 ? kHeldBackListingMs : kIdleListingMs);
        return true;
    }

    // ------------------------------------------------------- hold / retry --
    void holdItem(FileItem& item, std::uint64_t now) {
        cancelGetsForKey(item.key);
        wipeItemBuffers(item);
        item.fetching = false;
        item.has_chosen = false;
        item.chosen = Source{};
        item.want_needed = false;
        item.in_want = false;
        static constexpr std::uint64_t kBackoffMs[] = {10000, 20000, 40000, 80000,
                                                       160000, 300000};
        const std::size_t index =
            static_cast<std::size_t>(std::min(item.hold_round, 5));
        item.hold_until = now + kBackoffMs[index];
        if (item.hold_round < 5) {
            ++item.hold_round;
        }
    }

    void expireHolds(std::uint64_t now) {
        for (auto& entry : items) {
            FileItem& item = entry.second;
            if (item.hold_until != 0 && now >= item.hold_until && !item.fetching) {
                item.hold_until = 0;
                item.given_up_sources.clear();
                item.sources.clear();
                item.has_chosen = false;
                item.chosen = Source{};
                item.want_needed = true;
                item.in_want = false;
                item.next_want_at = 0;
            }
        }
    }

    void clearAllHolds(std::uint64_t now) {
        (void)now;
        for (auto& entry : items) {
            FileItem& item = entry.second;
            if (item.hold_until == 0) {
                continue;
            }
            cancelGetsForKey(item.key);
            wipeItemBuffers(item);
            item.hold_until = 0;
            item.hold_round = 0;
            item.given_up_sources.clear();
            item.sources.clear();
            item.has_chosen = false;
            item.chosen = Source{};
            item.fetching = false;
            item.want_needed = true;
            item.in_want = false;
            item.next_want_at = 0;
        }
    }

    // -------------------------------------------------------- source pick --
    void chooseSource(FileItem& item, std::uint64_t now) {
        if (item.has_chosen || item.fetching) {
            return;
        }
        const Source* selected = nullptr;
        // Prefer the source matching the in-progress partial, then the source
        // matching the item's known hash, then the first valid answer.
        if (item.has_partial) {
            for (const Source& source : item.sources) {
                if (item.given_up_sources.count(source.pub) != 0) {
                    continue;
                }
                if (source.sha256 == item.partial_sha256) {
                    selected = &source;
                    break;
                }
            }
        }
        if (selected == nullptr && item.has_sha) {
            for (const Source& source : item.sources) {
                if (item.given_up_sources.count(source.pub) != 0) {
                    continue;
                }
                if (source.sha256 == item.sha256) {
                    selected = &source;
                    break;
                }
            }
        }
        if (selected == nullptr) {
            for (const Source& source : item.sources) {
                if (item.given_up_sources.count(source.pub) == 0) {
                    selected = &source;
                    break;
                }
            }
        }
        if (selected == nullptr) {
            holdItem(item, now);
            return;
        }
        const Source chosen = *selected;
        std::uint64_t start = 0;
        if (item.has_target) {
            if (item.target_sha256 == chosen.sha256 && item.target_total == chosen.size) {
                start = item.engine_received;
            }
        } else if (item.has_partial && item.partial_sha256 == chosen.sha256 &&
                   item.partial_total == chosen.size) {
            start = item.partial_received;
        }
        if (start >= chosen.size) {
            start = 0;
        }
        item.chosen = chosen;
        item.has_chosen = true;
        item.fetching = true;
        item.has_target = true;
        item.target_sha256 = chosen.sha256;
        item.target_total = chosen.size;
        item.engine_received = start;
        item.next_request_offset = start;
        item.pending_attempts = 0;
        wipeItemBuffers(item);
    }

    void giveUpSource(FileItem& item, std::uint64_t now) {
        cancelGetsForKey(item.key);
        wipeItemBuffers(item);
        if (item.has_chosen) {
            item.given_up_sources.insert(item.chosen.pub);
        }
        item.has_chosen = false;
        item.chosen = Source{};
        item.fetching = false;
        bool remaining = false;
        for (const Source& source : item.sources) {
            if (item.given_up_sources.count(source.pub) == 0) {
                remaining = true;
                break;
            }
        }
        if (remaining) {
            chooseSource(item, now);
        } else {
            holdItem(item, now);
        }
    }

    std::vector<FileItem*> itemsInOrder() {
        std::vector<FileItem*> out;
        out.reserve(items.size());
        for (auto& entry : items) {
            out.push_back(&entry.second);
        }
        std::sort(out.begin(), out.end(),
                  [](const FileItem* a, const FileItem* b) { return a->order < b->order; });
        return out;
    }

    // ----------------------------------------------------------- wants ----
    void retireWantBatches(std::uint64_t now) {
        std::vector<ReqId> due;
        for (const auto& entry : want_batches) {
            const WantBatch& batch = entry.second;
            bool all_answered = true;
            for (const std::string& key : batch.keys) {
                if (batch.answered.find(key) == batch.answered.end()) {
                    all_answered = false;
                    break;
                }
            }
            if (all_answered || now >= batch.sent_ms + kHaveWindowMs) {
                due.push_back(entry.first);
            }
        }
        for (const ReqId& id : due) {
            auto found = want_batches.find(id);
            if (found == want_batches.end()) {
                continue;
            }
            WantBatch batch = std::move(found->second);
            want_batches.erase(found);
            retired_wants[id] = batch.keys;
            retired_want_order.push_back(id);
            while (retired_want_order.size() > kMaxRetiredWants) {
                retired_wants.erase(retired_want_order.front());
                retired_want_order.pop_front();
            }
            for (const std::string& key : batch.keys) {
                auto item_it = items.find(key);
                if (item_it == items.end()) {
                    continue;
                }
                FileItem& item = item_it->second;
                item.in_want = false;
                if (item.has_chosen || item.fetching) {
                    continue;
                }
                if (item.sources.empty()) {
                    holdItem(item, now);
                } else {
                    chooseSource(item, now);
                }
            }
        }
    }

    void issueWants(std::uint64_t now) {
        if (!hooks.seal || !hooks.flood) {
            return;
        }
        std::size_t underway = 0;
        for (const FileItem* item : itemsInOrder()) {
            if (item->in_want || item->fetching) {
                ++underway;
            }
        }
        std::vector<std::string> pending;
        for (const FileItem* item : itemsInOrder()) {
            if (underway + pending.size() >= kMaxFilesUnderway) {
                break;
            }
            if (item->want_needed && !item->in_want && !item->has_chosen && !item->fetching &&
                item->hold_until == 0 && item->next_want_at <= now) {
                pending.push_back(item->key);
            }
        }
        // Whole batches while more is coming; a single key per round trip is slow.
        if (underway > 0 && pending.size() < kFileMaxKeysPerWant &&
            underway + pending.size() >= kMaxFilesUnderway) {
            return;
        }
        for (std::size_t begin = 0; begin < pending.size(); begin += kFileMaxKeysPerWant) {
            const std::size_t end =
                std::min(pending.size(), begin + kFileMaxKeysPerWant);
            OpenedFileFrame frame;
            frame.type = FileFrameType::Want;
            frame.timestamp_ms = now;
            frame.to_ed25519.fill(0);
            if (!makeRequestId(frame.request_id)) {
                return;
            }
            frame.want_keys.assign(pending.begin() + static_cast<std::ptrdiff_t>(begin),
                                   pending.begin() + static_cast<std::ptrdiff_t>(end));
            if (!sendFrame(frame, now)) {
                continue;
            }
            WantBatch batch;
            batch.keys = frame.want_keys;
            batch.sent_ms = now;
            want_batches.emplace(frame.request_id, std::move(batch));
            for (const std::string& key : frame.want_keys) {
                auto item_it = items.find(key);
                if (item_it != items.end()) {
                    item_it->second.want_needed = false;
                    item_it->second.in_want = true;
                }
            }
        }
    }

    // ----------------------------------------------------------- gets -----
    std::size_t creditsInUse() const {
        std::size_t credits = gets.size();
        for (const auto& entry : items) {
            credits += entry.second.buffered.size();
        }
        return credits;
    }

    bool issueGetFrame(FileItem& item, std::uint64_t offset, std::uint32_t length,
                       int attempts, std::uint64_t now, bool advance_cursor) {
        if (!item.has_chosen) {
            return false;
        }
        OpenedFileFrame frame;
        frame.type = FileFrameType::Get;
        frame.timestamp_ms = now;
        frame.to_ed25519 = item.chosen.pub;
        if (!makeRequestId(frame.request_id)) {
            return false;
        }
        frame.get.key = item.key;
        frame.get.sha256 = item.target_sha256;
        frame.get.offset = offset;
        frame.get.length = length;
        if (!sendFrame(frame, now)) {
            return false;
        }
        OutstandingGet pending;
        pending.key = item.key;
        pending.peer = item.chosen.pub;
        pending.peer_hex = item.chosen.pub_hex;
        pending.sha256 = item.target_sha256;
        pending.total = item.target_total;
        pending.offset = offset;
        pending.length = length;
        pending.sent_ms = now;
        pending.attempts = attempts;
        gets.emplace(frame.request_id, std::move(pending));
        if (advance_cursor) {
            item.next_request_offset = offset + length;
            item.pending_attempts = 0;
        }
        return true;
    }

    void issueGets(std::uint64_t now) {
        if (!hooks.seal || !hooks.flood) {
            return;
        }
        if (creditsInUse() >= kMaxGetsInFlight) {
            return;
        }
        const std::vector<FileItem*> ordered = itemsInOrder();
        while (creditsInUse() < kMaxGetsInFlight) {
            bool issued_any = false;
            for (FileItem* candidate : ordered) {
                if (creditsInUse() >= kMaxGetsInFlight) {
                    break;
                }
                FileItem& item = *candidate;
                if (!item.fetching || !item.has_chosen || item.hold_until > now) {
                    continue;
                }
                if (item.next_request_offset >= item.target_total) {
                    continue;
                }
                const std::uint64_t remaining = item.target_total - item.next_request_offset;
                const std::uint32_t length = static_cast<std::uint32_t>(
                    std::min<std::uint64_t>(kFilePieceBytes, remaining));
                if (length == 0) {
                    continue;
                }
                const int attempts = item.pending_attempts;
                if (issueGetFrame(item, item.next_request_offset, length, attempts, now, true)) {
                    issued_any = true;
                } else {
                    item.pending_attempts = 0;
                    return;
                }
            }
            if (!issued_any) {
                break;
            }
        }
    }

    void resetItemToOffset(FileItem& item, std::uint64_t offset, int pending_attempts) {
        cancelGetsForKey(item.key);
        wipeItemBuffers(item);
        item.engine_received = offset;
        item.next_request_offset = offset;
        item.pending_attempts = pending_attempts;
    }

    void finishItem(const std::string& key) {
        auto it = items.find(key);
        if (it == items.end()) {
            return;
        }
        cancelGetsForKey(key);
        wipeItemBuffers(it->second);
        items.erase(it);
        ++completed_since_listing;
        std::lock_guard<std::mutex> lock(mu);
        ++files_received;
        if (visible_files_missing > 0) {
            --visible_files_missing;
        }
    }

    void forgetItem(const std::string& key) {
        auto it = items.find(key);
        if (it == items.end()) {
            return;
        }
        cancelGetsForKey(key);
        wipeItemBuffers(it->second);
        items.erase(it);
    }

    void pauseAllForNoSpace(std::uint64_t now) {
        no_space = true;
        no_space_until = now + kNoSpacePauseMs;
        setNoSpace(true);
        cancelAllGets();
        for (auto& entry : items) {
            FileItem& item = entry.second;
            wipeItemBuffers(item);
            if (item.fetching || item.has_chosen) {
                item.fetching = false;
                item.has_chosen = false;
                item.chosen = Source{};
                item.want_needed = true;
                item.in_want = false;
                item.pending_attempts = 0;
            }
        }
    }

    void handleRejected(FileItem& item, std::uint64_t received, int attempts,
                        std::uint64_t now) {
        cancelGetsForKey(item.key);
        wipeItemBuffers(item);
        if (attempts + 1 >= kMaxGetMisses) {
            giveUpSource(item, now);
            return;
        }
        resetItemToOffset(item, received, attempts + 1);
    }

    /// The local engine failed to take a piece. That is not the source's fault, so
    /// a file that keeps failing waits instead of being fetched again at once.
    void retryOrHold(FileItem& item, std::uint64_t offset, int attempts, std::uint64_t now) {
        if (attempts + 1 >= kMaxGetMisses) {
            holdItem(item, now);
            return;
        }
        resetItemToOffset(item, offset, attempts + 1);
    }

    void driveSubmission(FileItem& item, std::uint64_t first_offset,
                         std::vector<std::uint8_t> first_data, int first_attempts,
                         std::uint64_t now) {
        std::uint64_t offset = first_offset;
        std::vector<std::uint8_t> data = std::move(first_data);
        int attempts = first_attempts;
        while (true) {
            if (!hooks.submit_piece) {
                bumpError();
                wipeBytes(data.data(), data.size());
                retryOrHold(item, offset, attempts, now);
                return;
            }
            std::string json;
            bool ok = false;
            try {
                json = hooks.submit_piece(
                    item.key, item.target_sha256, item.target_total, offset,
                    std::span<const std::uint8_t>(data.data(), data.size()));
                ok = true;
            } catch (...) {
                ok = false;
            }
            const std::size_t data_size = data.size();
            wipeBytes(data.data(), data.size());
            if (!ok) {
                bumpError();
                retryOrHold(item, offset, attempts, now);
                return;
            }
            std::string state;
            std::uint64_t received = 0;
            std::string parse_error;
            if (!parseSubmitResponse(json, state, received, parse_error)) {
                bumpError();
                retryOrHold(item, offset, attempts, now);
                return;
            }
            if (state == "no_space") {
                pauseAllForNoSpace(now);
                return;
            }
            if (state == "not_wanted") {
                forgetItem(item.key);
                return;
            }
            if (state == "rejected") {
                handleRejected(item, received, attempts, now);
                return;
            }
            if (state == "complete") {
                finishItem(item.key);
                return;
            }
            if (state != "partial") {
                bumpError();
                retryOrHold(item, offset, attempts, now);
                return;
            }
            if (received != offset + data_size) {
                resetItemToOffset(item, received, 0);
                return;
            }
            item.engine_received = received;
            if (item.next_request_offset < received) {
                item.next_request_offset = received;
            }
            // Flush the earliest buffered piece if it now lines up.
            auto next = item.buffered.begin();
            while (next != item.buffered.end() && next->first < item.engine_received) {
                wipeBytes(next->second.data.data(), next->second.data.size());
                next = item.buffered.erase(next);
            }
            if (next == item.buffered.end() || next->first != item.engine_received) {
                return;
            }
            offset = next->first;
            data = std::move(next->second.data);
            attempts = next->second.attempts;
            item.buffered.erase(next);
        }
    }

    void processTimeouts(std::uint64_t now) {
        std::vector<ReqId> timed_out;
        for (const auto& entry : gets) {
            if (now >= entry.second.sent_ms + kGetTimeoutMs) {
                timed_out.push_back(entry.first);
            }
        }
        for (const ReqId& id : timed_out) {
            auto found = gets.find(id);
            if (found == gets.end()) {
                continue;
            }
            OutstandingGet get = std::move(found->second);
            gets.erase(found);
            auto item_it = items.find(get.key);
            if (item_it == items.end()) {
                continue;
            }
            FileItem& item = item_it->second;
            if (!item.fetching || !item.has_chosen || item.chosen.pub != get.peer) {
                continue;
            }
            if (get.attempts + 1 >= kMaxGetMisses) {
                giveUpSource(item, now);
                continue;
            }
            if (!issueGetFrame(item, get.offset, get.length, get.attempts + 1, now, false)) {
                // Could not send the retry now; put the cursor back so the
                // normal issue path retries this offset later.
                if (get.offset < item.next_request_offset) {
                    item.next_request_offset = get.offset;
                }
                item.pending_attempts = get.attempts + 1;
            }
        }
    }

    // --------------------------------------------------------- serving ----
    bool ensureServedInfo(const std::string& key, std::uint64_t& size_out,
                          std::string& sha_out) {
        auto found = served_info.find(key);
        if (found != served_info.end()) {
            size_out = found->second.size;
            sha_out = found->second.sha256;
            return true;
        }
        if (!hooks.describe) {
            bumpError();
            return false;
        }
        std::string json;
        try {
            json = hooks.describe({key});
        } catch (...) {
            bumpError();
            return false;
        }
        std::vector<FileHaveFile> files;
        std::string error;
        if (!parseDescribeFiles(json, {key}, files, error)) {
            bumpError();
            return false;
        }
        if (files.empty()) {
            return false;
        }
        if (served_info.size() >= kMaxServedInfo) {
            served_info.clear();
        }
        served_info[key] = ServedInfo{files[0].size, files[0].sha256};
        size_out = files[0].size;
        sha_out = files[0].sha256;
        return true;
    }

    bool processServeJob(const PubKey& peer, const ServeJob& job, std::uint64_t now) {
        std::uint64_t total = 0;
        std::string held_sha;
        if (!ensureServedInfo(job.key, total, held_sha)) {
            return false;
        }
        if (held_sha != job.sha256 || job.offset >= total) {
            return false;
        }
        const std::uint64_t remaining = total - job.offset;
        const std::uint64_t expected_len =
            std::min<std::uint64_t>(job.length, remaining);
        if (expected_len == 0 || expected_len > kFilePieceBytes) {
            return false;
        }
        if (!hooks.read_piece) {
            bumpError();
            return false;
        }
        std::optional<std::vector<std::uint8_t>> maybe_bytes;
        try {
            maybe_bytes = hooks.read_piece(job.key, job.offset,
                                           static_cast<std::uint32_t>(expected_len));
        } catch (...) {
            bumpError();
            return false;
        }
        if (!maybe_bytes.has_value()) {
            return false;
        }
        std::vector<std::uint8_t> bytes = std::move(*maybe_bytes);
        if (bytes.size() != expected_len || bytes.size() > kFilePieceBytes) {
            wipeBytes(bytes.data(), bytes.size());
            return false;
        }
        OpenedFileFrame frame;
        frame.type = FileFrameType::Piece;
        frame.request_id = job.request_id;
        frame.timestamp_ms = now;
        frame.to_ed25519 = peer;
        frame.piece_key = job.key;
        frame.piece_sha256 = job.sha256;
        frame.piece_total = total;
        frame.piece_offset = job.offset;
        frame.piece_data = bytes;
        wipeBytes(bytes.data(), bytes.size());
        const std::size_t sent_bytes = frame.piece_data.size();
        const bool sent = sendFrame(frame, now);
        wipeBytes(frame.piece_data.data(), frame.piece_data.size());
        if (sent) {
            bumpBytesSent(sent_bytes);
            if (job.offset + expected_len >= total) {
                bumpFilesSent();
            }
        }
        return sent;
    }

    void serveQueued(std::uint64_t now) {
        std::size_t served = 0;
        while (served < kMaxServesPerStep && !serve_peer_order.empty()) {
            const PubKey peer = serve_peer_order.front();
            serve_peer_order.pop_front();
            auto queue_it = serve_queues.find(peer);
            if (queue_it == serve_queues.end() || queue_it->second.empty()) {
                serve_queues.erase(peer);
                continue;
            }
            ServeJob job = std::move(queue_it->second.front());
            queue_it->second.pop_front();
            if (!queue_it->second.empty()) {
                serve_peer_order.push_back(peer);
            } else {
                serve_queues.erase(queue_it);
            }
            (void)processServeJob(peer, job, now);
            ++served;
        }
    }

    // --------------------------------------------------- inbound frames ---
    void handleWant(const OpenedFileFrame& frame, std::uint64_t now) {
        if (!addAnswered(frame.request_id)) {
            rejectFrame();
            return;
        }
        if (!hooks.describe) {
            bumpError();
            return;
        }
        std::string json;
        try {
            json = hooks.describe(frame.want_keys);
        } catch (...) {
            bumpError();
            return;
        }
        std::vector<FileHaveFile> files;
        std::string parse_error;
        if (!parseDescribeFiles(json, frame.want_keys, files, parse_error)) {
            bumpError();
            return;
        }
        if (served_info.size() + files.size() > kMaxServedInfo) {
            served_info.clear();
        }
        for (const FileHaveFile& file : files) {
            served_info[file.key] = ServedInfo{file.size, file.sha256};
        }
        if (files.empty()) {
            return;
        }
        OpenedFileFrame reply;
        reply.type = FileFrameType::Have;
        reply.request_id = frame.request_id;
        reply.timestamp_ms = now;
        reply.to_ed25519 = frame.sender_ed25519;
        reply.have_files = files;
        (void)sendFrame(reply, now);
    }

    void handleGet(const OpenedFileFrame& frame, std::uint64_t now) {
        (void)now;
        if (!addAnswered(frame.request_id)) {
            rejectFrame();
            return;
        }
        if (frame.get.length > kFilePieceBytes || frame.get.length == 0) {
            rejectFrame();
            return;
        }
        const PubKey peer = frame.sender_ed25519;
        auto queue_it = serve_queues.find(peer);
        const std::size_t queued =
            queue_it == serve_queues.end() ? 0 : queue_it->second.size();
        if (queued >= kMaxGetsPerPeer) {
            rejectFrame();
            return;
        }
        bool was_empty = queue_it == serve_queues.end() || queue_it->second.empty();
        ServeJob job;
        job.request_id = frame.request_id;
        job.key = frame.get.key;
        job.sha256 = frame.get.sha256;
        job.offset = frame.get.offset;
        job.length = frame.get.length;
        serve_queues[peer].push_back(std::move(job));
        if (was_empty) {
            serve_peer_order.push_back(peer);
        }
    }

    void addOrUpdateSource(FileItem& item, const PubKey& peer, const FileHaveFile& file) {
        if (item.has_sha && file.sha256 != item.sha256) {
            return;
        }
        if (item.has_size && file.size != item.size) {
            return;
        }
        for (Source& source : item.sources) {
            if (source.pub == peer) {
                source.size = file.size;
                source.sha256 = file.sha256;
                return;
            }
        }
        Source source;
        source.pub = peer;
        source.pub_hex = pubHex(peer);
        source.size = file.size;
        source.sha256 = file.sha256;
        item.sources.push_back(std::move(source));
    }

    void handleHave(const OpenedFileFrame& frame, std::uint64_t now) {
        std::vector<std::string> allowed;
        auto active = want_batches.find(frame.request_id);
        if (active != want_batches.end()) {
            allowed = active->second.keys;
        } else {
            auto retired = retired_wants.find(frame.request_id);
            if (retired == retired_wants.end()) {
                rejectFrame();
                return;
            }
            allowed = retired->second;
        }
        for (const FileHaveFile& file : frame.have_files) {
            if (std::find(allowed.begin(), allowed.end(), file.key) == allowed.end()) {
                continue;
            }
            if (active != want_batches.end()) {
                active->second.answered.insert(file.key);
            }
            auto item_it = items.find(file.key);
            if (item_it == items.end()) {
                continue;
            }
            FileItem& item = item_it->second;
            addOrUpdateSource(item, frame.sender_ed25519, file);
            if (!item.fetching && !item.has_chosen && !item.in_want &&
                item.sources.size() != 0) {
                bool has_live = false;
                for (const Source& source : item.sources) {
                    if (item.given_up_sources.count(source.pub) == 0) {
                        has_live = true;
                        break;
                    }
                }
                if (has_live && item.hold_until != 0) {
                    item.hold_until = 0;
                }
                if (has_live && item.hold_until == 0 && !item.want_needed) {
                    item.hold_until = 0;
                    // A late answer can start a file whose batch already timed out.
                    if (!item.in_want) {
                        chooseSource(item, now);
                    }
                }
            }
        }
    }

    void handlePiece(OpenedFileFrame& frame, std::uint64_t now) {
        auto found = gets.find(frame.request_id);
        if (found == gets.end()) {
            rejectFrame();
            wipeBytes(frame.piece_data.data(), frame.piece_data.size());
            return;
        }
        const OutstandingGet get = found->second;
        const std::uint64_t expected_len =
            get.total > get.offset
                ? std::min<std::uint64_t>(get.length, get.total - get.offset)
                : 0;
        const bool matches = frame.sender_ed25519 == get.peer &&
                             frame.piece_key == get.key &&
                             frame.piece_sha256 == get.sha256 &&
                             frame.piece_total == get.total &&
                             frame.piece_offset == get.offset &&
                             frame.piece_data.size() == expected_len && expected_len > 0;
        if (!matches) {
            rejectFrame();
            wipeBytes(frame.piece_data.data(), frame.piece_data.size());
            return;
        }
        gets.erase(found);
        auto item_it = items.find(get.key);
        if (item_it == items.end()) {
            wipeBytes(frame.piece_data.data(), frame.piece_data.size());
            return;
        }
        FileItem& item = item_it->second;
        bumpBytesReceived(frame.piece_data.size());
        if (frame.piece_offset < item.engine_received) {
            wipeBytes(frame.piece_data.data(), frame.piece_data.size());
            return;
        }
        if (frame.piece_offset == item.engine_received) {
            driveSubmission(item, frame.piece_offset, std::move(frame.piece_data), get.attempts,
                            now);
            return;
        }
        BufferedPiece buffered;
        buffered.data = std::move(frame.piece_data);
        buffered.attempts = get.attempts;
        auto existing = item.buffered.find(frame.piece_offset);
        if (existing != item.buffered.end()) {
            wipeBytes(existing->second.data.data(), existing->second.data.size());
        }
        item.buffered[frame.piece_offset] = std::move(buffered);
    }

    void processInboundFrame(InboxFrame& inbox_frame, std::uint64_t now) {
        const std::span<const std::uint8_t> wire(inbox_frame.wire.data(),
                                                 inbox_frame.wire.size());
        FileWireFrame structural;
        std::string error;
        if (!parseFileWireFrame(wire, structural, &error)) {
            rejectFrame();
            wipeBytes(inbox_frame.wire.data(), inbox_frame.wire.size());
            return;
        }
        const bool known_ours =
            want_batches.find(structural.request_id) != want_batches.end() ||
            gets.find(structural.request_id) != gets.end() ||
            retired_wants.find(structural.request_id) != retired_wants.end();
        if (!known_ours && wire.size() > kFileControlMaxWireBytes) {
            rejectFrame();
            wipeBytes(inbox_frame.wire.data(), inbox_frame.wire.size());
            return;
        }
        OpenedFileFrame opened;
        bool ok = false;
        if (hooks.open) {
            try {
                ok = hooks.open(session_gen, wire, opened, error);
            } catch (...) {
                bumpError();
                ok = false;
            }
        }
        if (!ok) {
            rejectFrame();
            wipeBytes(inbox_frame.wire.data(), inbox_frame.wire.size());
            return;
        }
        switch (opened.type) {
            case FileFrameType::Want:
                handleWant(opened, now);
                break;
            case FileFrameType::Have:
                handleHave(opened, now);
                break;
            case FileFrameType::Get:
                handleGet(opened, now);
                break;
            case FileFrameType::Piece:
                handlePiece(opened, now);
                break;
        }
        wipeBytes(opened.piece_data.data(), opened.piece_data.size());
        wipeBytes(inbox_frame.wire.data(), inbox_frame.wire.size());
    }

    // ------------------------------------------------------------ loop ----
    bool fetchActive() const {
        if (!want_batches.empty() || !gets.empty()) {
            return true;
        }
        for (const auto& entry : items) {
            const FileItem& item = entry.second;
            if (item.want_needed || item.in_want || item.fetching || item.has_chosen) {
                return true;
            }
        }
        return false;
    }

    bool computeActive() const {
        if (fetchActive() || !serve_peer_order.empty()) {
            return true;
        }
        for (const auto& entry : items) {
            if (!entry.second.buffered.empty()) {
                return true;
            }
        }
        return false;
    }

    bool listDue(std::uint64_t now) const {
        if (!have_listed || need_listing) {
            return now >= next_list_due;
        }
        // While busy, a new report may still arrive and should not wait behind a
        // large scan; without a peer nothing is really in progress.
        if (cached_peers > 0 && fetchActive()) {
            return wake_list && now >= last_list_ms + kBusyWakeListingGapMs;
        }
        if (completed_since_listing > 0) {
            return true;
        }
        if (wake_list && now >= last_list_ms + kWakeListingGapMs) {
            return true;
        }
        return now >= next_list_due;
    }

    void refreshPeers(std::uint64_t now) {
        if (!hooks.lan_peers) {
            cached_peers = 0;
            peers_valid = true;
            next_peers_ms = now + kPeerCacheMs;
            setLanPeers(0);
            return;
        }
        if (peers_valid && now < next_peers_ms) {
            return;
        }
        std::uint64_t next = 0;
        bool ok = false;
        try {
            next = hooks.lan_peers();
            ok = true;
        } catch (...) {
            bumpError();
        }
        if (!ok) {
            next = 0;
        }
        const bool rose = peers_valid && cached_peers == 0 && next > 0;
        cached_peers = next;
        peers_valid = true;
        next_peers_ms = now + kPeerCacheMs;
        setLanPeers(cached_peers);
        if (rose) {
            clearAllHolds(now);
        }
    }

    void step(std::uint64_t now) {
        std::lock_guard<std::mutex> step_lock(step_mu);
        if (now < last_step_ms) {
            // The wall clock was set back: every pending deadline is meaningless.
            dropTransferState();
            next_ready_check = 0;
            peers_valid = false;
        }
        last_step_ms = now;
        bool woken = false;
        {
            std::lock_guard<std::mutex> lock(mu);
            woken = wake_requested;
            wake_requested = false;
        }

        if (!ready && !woken && now < next_ready_check) {
            setActive(false);
            return;
        }

        std::string new_topic;
        std::string new_pub;
        std::uint64_t new_gen = 0;
        AutoSyncOutcome outcome = AutoSyncOutcome::Error;
        if (hooks.ready) {
            try {
                outcome = hooks.ready(new_topic, new_pub, new_gen);
            } catch (...) {
                bumpError();
                outcome = AutoSyncOutcome::Error;
            }
        } else {
            bumpError();
            outcome = AutoSyncOutcome::Error;
        }

        if (outcome == AutoSyncOutcome::Ran &&
            (new_topic.empty() || new_pub.empty() || new_gen == 0)) {
            bumpError();
            outcome = AutoSyncOutcome::Error;
        }

        if (outcome != AutoSyncOutcome::Ran) {
            dropTransferState();
            ready = false;
            session_gen = 0;
            lan_topic.clear();
            own_pub_hex.clear();
            clearSharedReadyState();
            next_ready_check = now + kReadyRetryMs;
            return;
        }

        const bool session_changed = !ready || new_gen != session_gen;
        if (session_changed) {
            dropTransferState();
            ready = true;
            session_gen = new_gen;
            lan_topic = new_topic;
            own_pub_hex = new_pub;
            need_listing = true;
            have_listed = false;
            next_list_due = now;
            setVisibleTopic(lan_topic);
            setListingCounts(0, 0);
        } else {
            lan_topic = new_topic;
            own_pub_hex = new_pub;
            setVisibleTopic(lan_topic);
        }

        if (woken) {
            clearAllHolds(now);
            wake_list = true;
        }

        refreshPeers(now);

        std::vector<InboxFrame> batch;
        {
            std::lock_guard<std::mutex> lock(mu);
            while (!inbox.empty() && batch.size() < kMaxFramesPerStep) {
                inbox_bytes -= inbox.front().wire.size();
                batch.push_back(std::move(inbox.front()));
                inbox.pop_front();
            }
        }
        for (InboxFrame& frame : batch) {
            processInboundFrame(frame, now);
        }

        retireWantBatches(now);
        expireHolds(now);
        processTimeouts(now);

        if (no_space && now >= no_space_until) {
            no_space = false;
            no_space_until = 0;
            setNoSpace(false);
        }

        if (listDue(now)) {
            (void)doListing(now);
        }
        if (cached_peers > 0 && !no_space) {
            issueWants(now);
            issueGets(now);
        }
        if (cached_peers > 0) {
            serveQueued(now);
        }
        setActive(computeActive());
    }

    void run() {
        while (true) {
            {
                std::unique_lock<std::mutex> lock(mu);
                cv.wait_for(lock, std::chrono::milliseconds(cfg.tick_interval_ms),
                            [this] {
                                return stop_requested || wake_requested || !inbox.empty();
                            });
                if (stop_requested) {
                    return;
                }
            }
            std::uint64_t now = 0;
            if (hooks.now_ms) {
                try {
                    now = hooks.now_ms();
                } catch (...) {
                    bumpError();
                    now = defaultNowMs();
                }
            } else {
                now = defaultNowMs();
            }
            try {
                step(now);
            } catch (...) {
                bumpError();
            }
        }
    }

    void start() {
        std::lock_guard<std::mutex> lock(mu);
        if (running) {
            return;
        }
        stop_requested = false;
        wake_requested = false;
        running = true;
        thread = std::thread([this] { run(); });
    }

    void stop() {
        std::thread to_join;
        {
            std::lock_guard<std::mutex> lock(mu);
            if (!running) {
                return;
            }
            stop_requested = true;
            cv.notify_all();
            to_join = std::move(thread);
        }
        if (to_join.joinable()) {
            to_join.join();
        }
        std::lock_guard<std::mutex> lock(mu);
        running = false;
        stop_requested = false;
        wake_requested = false;
    }

    void wake() {
        {
            std::lock_guard<std::mutex> lock(mu);
            wake_requested = true;
        }
        cv.notify_all();
    }

    void onFrame(const std::string& topic, std::span<const std::uint8_t> wire) {
        std::lock_guard<std::mutex> lock(mu);
        if (visible_lan_topic.empty() || topic != visible_lan_topic) {
            ++frames_rejected;
            return;
        }
        if (inbox.size() >= kMaxInboxFrames ||
            wire.size() > kMaxInboxBytes - inbox_bytes) {
            ++inbox_dropped;
            return;
        }
        InboxFrame frame;
        frame.wire.assign(wire.begin(), wire.end());
        inbox_bytes += frame.wire.size();
        inbox.push_back(std::move(frame));
        cv.notify_all();
    }

    FileSyncSnapshot snapshot() const {
        std::lock_guard<std::mutex> lock(mu);
        FileSyncSnapshot out;
        out.running = running;
        out.lan_peers = visible_lan_peers;
        out.files_missing = visible_files_missing;
        out.files_held_back = visible_files_held_back;
        out.files_received = files_received;
        out.files_sent = files_sent;
        out.bytes_received = bytes_received;
        out.bytes_sent = bytes_sent;
        out.active = visible_active;
        out.no_space = visible_no_space;
        out.inbox_dropped = inbox_dropped;
        out.frames_rejected = frames_rejected;
        out.errors = errors;
        return out;
    }

    void stepForTesting(std::uint64_t now_ms) { step(now_ms); }
};

FileSyncWorker::FileSyncWorker(FileSyncHooks hooks, FileSyncConfig cfg)
    : impl_(std::make_unique<Impl>(std::move(hooks), std::move(cfg))) {}

FileSyncWorker::~FileSyncWorker() { stop(); }

void FileSyncWorker::start() { impl_->start(); }
void FileSyncWorker::stop() { impl_->stop(); }
void FileSyncWorker::wake() { impl_->wake(); }
void FileSyncWorker::onFrame(const std::string& topic, std::span<const std::uint8_t> wire) {
    impl_->onFrame(topic, wire);
}
FileSyncSnapshot FileSyncWorker::snapshot() const { return impl_->snapshot(); }
void FileSyncWorker::stepForTesting(std::uint64_t now_ms) { impl_->stepForTesting(now_ms); }

}  // namespace kindesk
