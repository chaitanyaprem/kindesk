#include "sync_blob_exchange.hpp"

#include <algorithm>
#include <array>
#include <chrono>
#include <cstdint>
#include <deque>
#include <map>
#include <mutex>
#include <set>
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

#include <fcntl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#include "crypto.hpp"
#include "file_frames.hpp"
#include "json_min.hpp"
#include "secret_wipe.hpp"

namespace kindesk {
namespace {

bool failWith(std::string& error_out, const std::string& message) {
    error_out = message;
    return false;
}

std::uint64_t defaultNowMs() {
    const auto now = std::chrono::system_clock::now().time_since_epoch();
    return static_cast<std::uint64_t>(
        std::chrono::duration_cast<std::chrono::milliseconds>(now).count());
}

bool isLowerHex64(std::string_view value) {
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

bool startsWith(std::string_view value, std::string_view prefix) {
    return value.size() >= prefix.size() && value.compare(0, prefix.size(), prefix) == 0;
}

bool parseBlobKey(std::string_view key, std::string& hash_out) {
    hash_out.clear();
    if (!startsWith(key, "blob:")) {
        return false;
    }
    const std::string_view hash = key.substr(5);
    if (!isLowerHex64(hash)) {
        return false;
    }
    hash_out.assign(hash);
    return true;
}

std::string pendingError(const std::string& detail) {
    std::string out(kBlobPendingErrorPrefix);
    if (!detail.empty()) {
        out += ": ";
        out += detail;
    }
    return out;
}

bool writeAll(int fd, const std::string& data) {
    std::size_t written = 0;
    while (written < data.size()) {
        const ssize_t n = ::write(fd, data.data() + written, data.size() - written);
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

bool writePrivateAtomic(const std::string& path, const std::string& payload) {
    std::array<std::uint8_t, 8> suffix{};
    std::string random_error;
    if (!randomBytes(suffix.data(), suffix.size(), &random_error)) {
        return false;
    }
    const std::string temp_path = path + ".tmp-" + toHex(suffix);
    const int fd = ::open(temp_path.c_str(),
                          O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) {
        return false;
    }
    bool ok = writeAll(fd, payload);
    ok = (::fchmod(fd, 0600) == 0) && ok;
    ok = (::fsync(fd) == 0) && ok;
    ok = (::close(fd) == 0) && ok;
    if (!ok) {
        ::unlink(temp_path.c_str());
        return false;
    }
    if (::rename(temp_path.c_str(), path.c_str()) != 0) {
        ::unlink(temp_path.c_str());
        return false;
    }
    return true;
}

bool readIndexFile(const std::string& path, std::deque<std::string>& order,
                   std::set<std::string>& membership) {
    order.clear();
    membership.clear();
    const int fd = ::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) {
        return false;
    }
    struct stat st {};
    if (::fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size < 0 ||
        static_cast<std::uint64_t>(st.st_size) > 2u * 1024u * 1024u) {
        ::close(fd);
        return false;
    }
    std::string raw;
    raw.resize(static_cast<std::size_t>(st.st_size));
    std::size_t filled = 0;
    while (filled < raw.size()) {
        const ssize_t n = ::read(fd, raw.data() + filled, raw.size() - filled);
        if (n > 0) {
            filled += static_cast<std::size_t>(n);
            continue;
        }
        if (n < 0 && errno == EINTR) {
            continue;
        }
        ::close(fd);
        return false;
    }
    ::close(fd);

    std::size_t pos = 0;
    while (pos < raw.size()) {
        std::size_t eol = raw.find('\n', pos);
        if (eol == std::string::npos) {
            eol = raw.size();
        }
        std::string line = raw.substr(pos, eol - pos);
        pos = eol + 1;
        while (!line.empty() && (line.back() == '\r' || line.back() == ' ' || line.back() == '\t')) {
            line.pop_back();
        }
        while (!line.empty() && (line.front() == ' ' || line.front() == '\t')) {
            line.erase(line.begin());
        }
        if (!isValidCid(line)) {
            continue;
        }
        if (membership.find(line) != membership.end()) {
            auto found = std::find(order.begin(), order.end(), line);
            if (found != order.end()) {
                order.erase(found);
            }
        }
        order.push_back(line);
        membership.insert(line);
    }
    while (order.size() > kSyncBlobIndexCap) {
        membership.erase(order.front());
        order.pop_front();
    }
    return true;
}

void appendJsonString(std::string& out, const std::string& value) {
    out += '"';
    appendJsonEscapedTo(out, value);
    out += '"';
}

void appendJsonValue(std::string& out, const JsonValue& value) {
    switch (value.type) {
        case JsonValue::Type::Null:
            out += "null";
            break;
        case JsonValue::Type::Bool:
            out += value.boolean ? "true" : "false";
            break;
        case JsonValue::Type::Number:
            out += value.text.empty() ? "0" : value.text;
            break;
        case JsonValue::Type::String:
            appendJsonString(out, value.text);
            break;
        case JsonValue::Type::Array: {
            out += '[';
            for (std::size_t i = 0; i < value.items.size(); ++i) {
                if (i != 0) {
                    out += ',';
                }
                appendJsonValue(out, value.items[i]);
            }
            out += ']';
            break;
        }
        case JsonValue::Type::Object: {
            out += '{';
            for (std::size_t i = 0; i < value.members.size(); ++i) {
                if (i != 0) {
                    out += ',';
                }
                appendJsonString(out, value.members[i].first);
                out += ':';
                appendJsonValue(out, value.members[i].second);
            }
            out += '}';
            break;
        }
    }
}

JsonValue makeWantedItem(const std::string& local_cid) {
    JsonValue item;
    item.type = JsonValue::Type::Object;
    const std::string hash = local_cid.substr(kCidPrefixLength);
    auto add = [&item](const char* name, JsonValue value) {
        item.members.emplace_back(name, std::move(value));
    };
    JsonValue key;
    key.type = JsonValue::Type::String;
    key.text = "blob:" + hash;
    add("key", std::move(key));
    JsonValue sha;
    sha.type = JsonValue::Type::String;
    sha.text = hash;
    add("sha256", std::move(sha));
    add("size", JsonValue{});
    add("partial", JsonValue{});
    return item;
}

std::string fallbackMissingDoc(const std::vector<JsonValue>& wanted_items, bool first_page) {
    JsonValue root;
    root.type = JsonValue::Type::Object;
    JsonValue items;
    items.type = JsonValue::Type::Array;
    if (first_page) {
        items.items = wanted_items;
    }
    JsonValue next;
    next.type = JsonValue::Type::Null;
    JsonValue zero;
    zero.type = JsonValue::Type::Number;
    zero.text = "0";
    root.members.emplace_back("items", std::move(items));
    root.members.emplace_back("next", std::move(next));
    root.members.emplace_back("missing_total", zero);
    root.members.emplace_back("held_back_total", zero);
    std::string out;
    appendJsonValue(out, root);
    return out;
}

bool parseMissingRoot(const std::string& json, JsonValue& root) {
    std::string error;
    JsonParser parser(json);
    if (!parser.parse(root, error) || root.type != JsonValue::Type::Object) {
        return false;
    }
    const JsonValue* items = findMember(root, "items");
    if (items == nullptr || items->type != JsonValue::Type::Array) {
        return false;
    }
    const JsonValue* missing_total = findMember(root, "missing_total");
    if (missing_total == nullptr || missing_total->type != JsonValue::Type::Number) {
        return false;
    }
    const JsonValue* held_back = findMember(root, "held_back_total");
    if (held_back == nullptr || held_back->type != JsonValue::Type::Number) {
        return false;
    }
    return true;
}

bool parseEngineDescribeFiles(const std::string& json, JsonValue& files_out) {
    JsonValue root;
    std::string error;
    JsonParser parser(json);
    if (!parser.parse(root, error) || root.type != JsonValue::Type::Object) {
        return false;
    }
    const JsonValue* files = findMember(root, "files");
    if (files == nullptr || files->type != JsonValue::Type::Array) {
        return false;
    }
    files_out = *files;
    return true;
}

}  // namespace

struct SyncBlobExchange::Impl {
    struct Wanted {
        std::string locator;
        std::uint64_t first_ms = 0;
        std::uint64_t last_asked_ms = 0;
        std::size_t storage_tries = 0;
        std::uint64_t next_storage_ms = 0;
    };
    struct Assembly {
        std::string sha256;
        std::uint64_t total = 0;
        std::vector<std::uint8_t> data;
        std::uint64_t last_ms = 0;
    };

    class ExchangeAdapter final : public StorageAdapter {
    public:
        explicit ExchangeAdapter(Impl& owner) : owner_(owner) {}
        bool putBlob(std::span<const std::uint8_t> sealed_bytes, std::string& cid_out,
                     std::string& error_out) override {
            return owner_.putBlob(sealed_bytes, cid_out, error_out);
        }
        bool getBlob(const std::string& cid, std::vector<std::uint8_t>& bytes_out,
                     std::string& error_out) override {
            return owner_.getBlob(cid, bytes_out, error_out);
        }
        bool hasBlob(const std::string& cid) const override { return owner_.hasBlob(cid); }
        bool verifyBlob(const std::string& cid) const override { return owner_.verifyBlob(cid); }
        bool isRemotelyFetchableLocator(const std::string& locator) const override {
            return owner_.isRemotelyFetchableLocator(locator);
        }

    private:
        Impl& owner_;
    };

    Impl(StorageAdapter& in_storage, StorageAdapter& in_cache, std::string in_index_path,
         SyncBlobEngineFunctions in_engine, SyncBlobExchangeCallbacks in_callbacks)
        : storage(in_storage),
          cache(in_cache),
          index_path(std::move(in_index_path)),
          engine(std::move(in_engine)),
          callbacks(std::move(in_callbacks)),
          adapter_object(*this) {
        if (!callbacks.now_ms) {
            callbacks.now_ms = &defaultNowMs;
        }
        readIndexFile(index_path, index_order, index_set);
    }

    StorageAdapter& storage;
    StorageAdapter& cache;
    std::string index_path;
    SyncBlobEngineFunctions engine;
    SyncBlobExchangeCallbacks callbacks;
    mutable std::mutex mu;
    std::mutex persist_mu;
    std::map<std::string, Wanted> wanted;
    std::map<std::string, Assembly> assemblies;
    std::deque<std::string> index_order;
    std::set<std::string> index_set;
    bool index_dirty = false;
    std::uint64_t storage_pause_until_ms = 0;
    ExchangeAdapter adapter_object;

    std::uint64_t nowMs() const {
        if (!callbacks.now_ms) {
            return defaultNowMs();
        }
        try {
            return callbacks.now_ms();
        } catch (...) {
            return defaultNowMs();
        }
    }

    std::uint64_t lanPeerCount() const {
        if (!callbacks.lan_peers) {
            return 0;
        }
        try {
            return callbacks.lan_peers();
        } catch (...) {
            return 0;
        }
    }

    void notifyWanted() const {
        if (!callbacks.on_blob_wanted) {
            return;
        }
        try {
            callbacks.on_blob_wanted();
        } catch (...) {
        }
    }

    void notifyComplete() const {
        if (!callbacks.on_blob_complete) {
            return;
        }
        try {
            callbacks.on_blob_complete();
        } catch (...) {
        }
    }

    void pruneWantedLocked(std::uint64_t now) {
        for (auto it = wanted.begin(); it != wanted.end();) {
            if (now >= it->second.last_asked_ms &&
                now - it->second.last_asked_ms >= kSyncBlobWantedExpiryMs) {
                it = wanted.erase(it);
            } else {
                ++it;
            }
        }
    }

    void dropOldestWantedLocked() {
        auto oldest = wanted.begin();
        for (auto it = wanted.begin(); it != wanted.end(); ++it) {
            if (it->second.last_asked_ms < oldest->second.last_asked_ms) {
                oldest = it;
            }
        }
        if (oldest != wanted.end()) {
            wanted.erase(oldest);
        }
    }

    void expireAssembliesLocked(std::uint64_t now) {
        for (auto it = assemblies.begin(); it != assemblies.end();) {
            if (now >= it->second.last_ms &&
                now - it->second.last_ms >= kSyncBlobAssemblyIdleMs) {
                if (!it->second.data.empty()) {
                    wipeBytes(it->second.data.data(), it->second.data.size());
                }
                it = assemblies.erase(it);
            } else {
                ++it;
            }
        }
    }

    void dropOldestAssemblyLocked() {
        if (assemblies.empty()) {
            return;
        }
        auto oldest = assemblies.begin();
        for (auto it = assemblies.begin(); it != assemblies.end(); ++it) {
            if (it->second.last_ms < oldest->second.last_ms) {
                oldest = it;
            }
        }
        if (!oldest->second.data.empty()) {
            wipeBytes(oldest->second.data.data(), oldest->second.data.size());
        }
        assemblies.erase(oldest);
    }

    bool indexContains(const std::string& local_cid) const {
        std::lock_guard<std::mutex> lock(mu);
        return index_set.find(local_cid) != index_set.end();
    }

    void persistIndex() {
        std::lock_guard<std::mutex> persist_lock(persist_mu);
        std::string payload;
        {
            std::lock_guard<std::mutex> lock(mu);
            if (!index_dirty) {
                return;
            }
            payload.reserve(index_order.size() * (kCidLength + 1));
            for (const std::string& cid : index_order) {
                payload += cid;
                payload += '\n';
            }
            index_dirty = false;
        }
        if (!writePrivateAtomic(index_path, payload)) {
            std::lock_guard<std::mutex> lock(mu);
            index_dirty = true;
        }
    }

    void recordIndexed(const std::string& local_cid) {
        if (!isValidCid(local_cid)) {
            return;
        }
        {
            std::lock_guard<std::mutex> lock(mu);
            if (index_set.find(local_cid) != index_set.end()) {
                auto found = std::find(index_order.begin(), index_order.end(), local_cid);
                if (found != index_order.end()) {
                    index_order.erase(found);
                }
            }
            index_order.push_back(local_cid);
            index_set.insert(local_cid);
            while (index_order.size() > kSyncBlobIndexCap) {
                index_set.erase(index_order.front());
                index_order.pop_front();
            }
            index_dirty = true;
        }
        persistIndex();
    }

    bool readLocalCache(const std::string& local_cid, std::vector<std::uint8_t>& bytes_out,
                        std::string& error_out) const {
        bytes_out.clear();
        error_out.clear();
        return cache.getBlob(local_cid, bytes_out, error_out);
    }

    bool storeLocalCache(const std::string& local_cid, std::span<const std::uint8_t> bytes,
                         std::string& error_out) const {
        if (&cache == &storage) {
            // The pass-through/fetch already wrote this adapter; a plain local
            // cache write would only duplicate the atomic replace.
            return true;
        }
        if (cache.hasBlob(local_cid)) {
            return true;
        }
        std::string stored_cid;
        std::string cache_error;
        if (!cache.putBlob(bytes, stored_cid, cache_error) || stored_cid != local_cid) {
            error_out = cache_error.empty() ? std::string("local blob cache write failed")
                                            : cache_error;
            return false;
        }
        return true;
    }

    bool putBlob(std::span<const std::uint8_t> sealed_bytes, std::string& cid_out,
                 std::string& error_out) {
        cid_out.clear();
        error_out.clear();
        if (!storage.putBlob(sealed_bytes, cid_out, error_out)) {
            return false;
        }
        std::string local_cid;
        std::string remote_cid;
        if (!splitStorageLocator(cid_out, local_cid, remote_cid)) {
            cid_out.clear();
            return failWith(error_out, "storage returned a malformed blob locator");
        }
        std::string cache_error;
        (void)storeLocalCache(local_cid, sealed_bytes, cache_error);
        recordIndexed(local_cid);
        return true;
    }

    bool hasBlob(const std::string& cid) const {
        std::string local_cid;
        std::string remote_cid;
        if (!splitStorageLocator(cid, local_cid, remote_cid)) {
            return false;
        }
        if (cache.hasBlob(local_cid)) {
            return true;
        }
        return false;
    }

    bool verifyBlob(const std::string& cid) const {
        std::string local_cid;
        std::string remote_cid;
        if (!splitStorageLocator(cid, local_cid, remote_cid)) {
            return false;
        }
        return cache.verifyBlob(local_cid);
    }

    bool isRemotelyFetchableLocator(const std::string& locator) const {
        return storage.isRemotelyFetchableLocator(locator);
    }

    bool getBlob(const std::string& cid, std::vector<std::uint8_t>& bytes_out,
                 std::string& error_out) {
        bytes_out.clear();
        error_out.clear();
        std::string local_cid;
        std::string remote_cid;
        if (!splitStorageLocator(cid, local_cid, remote_cid)) {
            return failWith(error_out, "malformed CID");
        }

        std::string cache_error;
        if (readLocalCache(local_cid, bytes_out, cache_error)) {
            return true;
        }
        bytes_out.clear();

        const std::uint64_t now = nowMs();
        bool new_wanted = false;
        {
            std::lock_guard<std::mutex> lock(mu);
            pruneWantedLocked(now);
            auto found = wanted.find(local_cid);
            if (found == wanted.end()) {
                while (wanted.size() >= kSyncBlobMaxWanted) {
                    dropOldestWantedLocked();
                }
                Wanted entry;
                entry.locator = cid;
                entry.first_ms = now;
                entry.last_asked_ms = now;
                wanted.emplace(local_cid, std::move(entry));
                new_wanted = true;
            } else {
                found->second.last_asked_ms = now;
                if (!remote_cid.empty()) {
                    found->second.locator = cid;
                }
            }
        }
        if (new_wanted) {
            notifyWanted();
        }
        // Never a Storage lookup here: the caller holds the controller's lock,
        // and a miss takes up to a minute.
        error_out = pendingError("waiting for a household device or Storage");
        return false;
    }

    /// Storage is the fallback for a blob no household device has sent within a
    /// minute, or at once when there is none on this network. Runs on the file
    /// worker's thread, one lookup per call, with growing pauses between tries.
    void fetchOneFromStorage() {
        const std::uint64_t now = nowMs();
        std::string local_cid;
        std::string locator;
        {
            std::lock_guard<std::mutex> lock(mu);
            pruneWantedLocked(now);
            if (wanted.empty() || now < storage_pause_until_ms) {
                return;
            }
        }
        const bool lan_reachable = lanPeerCount() > 0;
        {
            std::lock_guard<std::mutex> lock(mu);
            std::uint64_t oldest = UINT64_MAX;
            for (const auto& entry : wanted) {
                const Wanted& item = entry.second;
                const bool lan_had_its_chance =
                    !lan_reachable || now >= item.first_ms + kSyncBlobLanFirstMs;
                if (lan_had_its_chance && now >= item.next_storage_ms &&
                    item.next_storage_ms < oldest) {
                    oldest = item.next_storage_ms;
                    local_cid = entry.first;
                    locator = item.locator;
                }
            }
        }
        if (local_cid.empty()) {
            return;
        }
        std::vector<std::uint8_t> fetched;
        std::string error;
        bool ok = false;
        try {
            ok = storage.getBlob(locator, fetched, error) &&
                 storeLocalCache(local_cid, fetched, error);
        } catch (...) {
            ok = false;
        }
        if (ok) {
            recordIndexed(local_cid);
        }
        {
            std::lock_guard<std::mutex> lock(mu);
            if (ok) {
                wanted.erase(local_cid);
            } else {
                static constexpr std::uint64_t kBackoffMs[] = {60'000, 300'000, 900'000,
                                                               3'600'000};
                const std::uint64_t after = nowMs();
                storage_pause_until_ms = after + kSyncBlobStoragePauseMs;
                const auto found = wanted.find(local_cid);
                if (found != wanted.end()) {
                    found->second.next_storage_ms =
                        after + kBackoffMs[std::min<std::size_t>(found->second.storage_tries, 3)];
                    ++found->second.storage_tries;
                }
            }
        }
        if (ok) {
            notifyComplete();
        }
    }

    std::string listMissingFromEngineJson(const std::string& engine_json,
                                          const std::string& after, int limit) {
        (void)limit;
        const bool first_page = after.empty();
        const std::uint64_t now = nowMs();
        std::vector<std::string> wanted_cids;
        {
            std::lock_guard<std::mutex> lock(mu);
            pruneWantedLocked(now);
            wanted_cids.reserve(wanted.size());
            std::vector<std::pair<std::uint64_t, std::string>> ordered;
            ordered.reserve(wanted.size());
            for (const auto& entry : wanted) {
                ordered.emplace_back(entry.second.first_ms, entry.first);
            }
            std::sort(ordered.begin(), ordered.end(),
                      [](const auto& a, const auto& b) {
                          if (a.first != b.first) {
                              return a.first < b.first;
                          }
                          return a.second < b.second;
                      });
            for (const auto& entry : ordered) {
                wanted_cids.push_back(entry.second);
            }
        }
        std::vector<JsonValue> wanted_items;
        if (first_page) {
            for (const std::string& local_cid : wanted_cids) {
                wanted_items.push_back(makeWantedItem(local_cid));
            }
        }
        if (!first_page) {
            JsonValue root;
            if (!parseMissingRoot(engine_json, root)) {
                return fallbackMissingDoc(wanted_items, false);
            }
            return engine_json;
        }

        JsonValue root;
        if (!parseMissingRoot(engine_json, root)) {
            return fallbackMissingDoc(wanted_items, true);
        }
        JsonValue merged_items;
        merged_items.type = JsonValue::Type::Array;
        merged_items.items = wanted_items;
        const JsonValue* engine_items = findMember(root, "items");
        if (engine_items != nullptr) {
            for (const JsonValue& item : engine_items->items) {
                merged_items.items.push_back(item);
            }
        }
        JsonValue out;
        out.type = JsonValue::Type::Object;
        bool replaced_items = false;
        bool has_next = false;
        for (const auto& member : root.members) {
            if (member.first == "items") {
                out.members.emplace_back("items", merged_items);
                replaced_items = true;
            } else {
                if (member.first == "next") {
                    has_next = true;
                }
                out.members.push_back(member);
            }
        }
        if (!replaced_items) {
            out.members.emplace_back("items", merged_items);
        }
        if (!has_next) {
            JsonValue next;
            next.type = JsonValue::Type::Null;
            out.members.emplace_back("next", std::move(next));
        }
        std::string serialized;
        appendJsonValue(serialized, out);
        return serialized;
    }

    std::string listMissing(const std::string& after, int limit) {
        if (after.empty()) {
            fetchOneFromStorage();
        }
        std::string engine_json;
        bool engine_ok = false;
        if (engine.list_missing) {
            try {
                engine_json = engine.list_missing(after, limit);
                engine_ok = true;
            } catch (...) {
                engine_ok = false;
            }
        }
        if (!engine_ok) {
            return listMissingFromEngineJson(std::string(), after, limit);
        }
        return listMissingFromEngineJson(engine_json, after, limit);
    }

    bool loadServedBlob(const std::string& hash, std::vector<std::uint8_t>& bytes_out) const {
        if (!isLowerHex64(hash)) {
            return false;
        }
        const std::string local_cid = std::string(kCidPrefix) + hash;
        if (!indexContains(local_cid)) {
            return false;
        }
        std::vector<std::uint8_t> bytes;
        std::string cache_error;
        if (!readLocalCache(local_cid, bytes, cache_error)) {
            return false;
        }
        if (bytes.empty() || bytes.size() > kSyncBlobMaxServeBytes) {
            wipeBytes(bytes.data(), bytes.size());
            return false;
        }
        bytes_out = std::move(bytes);
        return true;
    }

    std::string describe(const std::vector<std::string>& keys) {
        std::vector<std::string> blob_keys;
        std::vector<std::string> engine_keys;
        for (const std::string& key : keys) {
            if (startsWith(key, "blob:")) {
                blob_keys.push_back(key);
            } else {
                engine_keys.push_back(key);
            }
        }

        std::vector<JsonValue> blob_files;
        for (const std::string& key : blob_keys) {
            std::string hash;
            if (!parseBlobKey(key, hash)) {
                continue;
            }
            std::vector<std::uint8_t> bytes;
            if (!loadServedBlob(hash, bytes)) {
                continue;
            }
            JsonValue entry;
            entry.type = JsonValue::Type::Object;
            JsonValue key_value;
            key_value.type = JsonValue::Type::String;
            key_value.text = key;
            JsonValue size_value;
            size_value.type = JsonValue::Type::Number;
            size_value.text = std::to_string(bytes.size());
            JsonValue sha_value;
            sha_value.type = JsonValue::Type::String;
            sha_value.text = hash;
            entry.members.emplace_back("key", std::move(key_value));
            entry.members.emplace_back("size", std::move(size_value));
            entry.members.emplace_back("sha256", std::move(sha_value));
            blob_files.push_back(std::move(entry));
            wipeBytes(bytes.data(), bytes.size());
        }

        JsonValue engine_files;
        engine_files.type = JsonValue::Type::Array;
        bool engine_ok = true;
        if (!engine_keys.empty()) {
            if (!engine.describe) {
                engine_ok = false;
            } else {
                std::string error;
                try {
                    const std::string json = engine.describe(engine_keys);
                    if (!parseEngineDescribeFiles(json, engine_files)) {
                        engine_ok = false;
                    }
                } catch (...) {
                    engine_ok = false;
                }
            }
            if (!engine_ok && blob_files.empty()) {
                throw std::runtime_error("engine describe failed");
            }
        }

        std::string out = "{\"files\":[";
        bool first = true;
        for (const JsonValue& item : blob_files) {
            if (!first) {
                out += ',';
            }
            first = false;
            appendJsonValue(out, item);
        }
        if (engine_ok) {
            for (const JsonValue& item : engine_files.items) {
                if (!first) {
                    out += ',';
                }
                first = false;
                appendJsonValue(out, item);
            }
        }
        out += "]}";
        return out;
    }

    std::optional<std::vector<std::uint8_t>> readPiece(const std::string& key,
                                                       std::uint64_t offset,
                                                       std::uint32_t length) {
        if (startsWith(key, "blob:")) {
            std::string hash;
            if (!parseBlobKey(key, hash) || length == 0) {
                return std::nullopt;
            }
            std::vector<std::uint8_t> bytes;
            if (!loadServedBlob(hash, bytes)) {
                return std::nullopt;
            }
            if (offset >= bytes.size()) {
                return std::nullopt;
            }
            const std::size_t remaining = bytes.size() - static_cast<std::size_t>(offset);
            const std::size_t count = std::min<std::size_t>(length, remaining);
            std::vector<std::uint8_t> piece(
                bytes.begin() + static_cast<std::ptrdiff_t>(offset),
                bytes.begin() + static_cast<std::ptrdiff_t>(offset + count));
            wipeBytes(bytes.data(), bytes.size());
            return piece;
        }
        if (!engine.read_piece) {
            return std::nullopt;
        }
        return engine.read_piece(key, offset, length);
    }

    std::string rejectedJson() const { return "{\"state\":\"rejected\",\"received\":0}"; }

    std::string submitBlob(const std::string& key, const std::string& sha256,
                           std::uint64_t total, std::uint64_t offset,
                           std::span<const std::uint8_t> data) {
        std::string hash;
        if (!parseBlobKey(key, hash) || !isLowerHex64(sha256) || sha256 != hash) {
            return rejectedJson();
        }
        if (total == 0 || total > kSyncBlobMaxServeBytes || data.empty() || offset > total ||
            data.size() > total - offset) {
            return rejectedJson();
        }
        const std::string local_cid = std::string(kCidPrefix) + hash;
        const std::uint64_t now = nowMs();

        std::vector<std::uint8_t> completed;
        bool complete_ready = false;
        std::string early_response;
        {
            std::lock_guard<std::mutex> lock(mu);
            pruneWantedLocked(now);
            expireAssembliesLocked(now);
            if (wanted.find(local_cid) == wanted.end()) {
                auto existing = assemblies.find(local_cid);
                if (existing != assemblies.end()) {
                    if (!existing->second.data.empty()) {
                        wipeBytes(existing->second.data.data(), existing->second.data.size());
                    }
                    assemblies.erase(existing);
                }
                early_response = "{\"state\":\"not_wanted\",\"received\":0}";
            } else {
                auto found = assemblies.find(local_cid);
                if (found != assemblies.end() &&
                    (found->second.sha256 != sha256 || found->second.total != total)) {
                    if (!found->second.data.empty()) {
                        wipeBytes(found->second.data.data(), found->second.data.size());
                    }
                    assemblies.erase(found);
                    found = assemblies.end();
                }
                const std::uint64_t received =
                    found == assemblies.end() ? 0u : found->second.data.size();
                if (offset != received) {
                    // Engine offset semantics: report the true received cursor
                    // without allocating an empty assembly for a stray offset.
                    early_response = "{\"state\":\"partial\",\"received\":" +
                                     std::to_string(received) + "}";
                } else {
                    if (found == assemblies.end()) {
                        while (assemblies.size() >= kSyncBlobMaxAssemblies) {
                            dropOldestAssemblyLocked();
                        }
                        Assembly fresh;
                        fresh.sha256 = sha256;
                        fresh.total = total;
                        fresh.last_ms = now;
                        found = assemblies.emplace(local_cid, std::move(fresh)).first;
                    } else {
                        found->second.last_ms = now;
                    }
                    Assembly& assembly = found->second;
                    assembly.data.insert(assembly.data.end(), data.begin(), data.end());
                    const std::uint64_t new_received = assembly.data.size();
                    if (new_received < total) {
                        early_response = "{\"state\":\"partial\",\"received\":" +
                                         std::to_string(new_received) + "}";
                    } else if (new_received > total) {
                        if (!assembly.data.empty()) {
                            wipeBytes(assembly.data.data(), assembly.data.size());
                        }
                        assemblies.erase(found);
                        early_response = rejectedJson();
                    } else {
                        completed = std::move(assembly.data);
                        assembly.data.clear();
                        assemblies.erase(found);
                        complete_ready = true;
                    }
                }
            }
        }
        if (!early_response.empty()) {
            return early_response;
        }
        if (!complete_ready) {
            return rejectedJson();
        }

        const std::string digest =
            sha256Hex(std::span<const std::uint8_t>(completed.data(), completed.size()));
        if (digest != hash) {
            wipeBytes(completed.data(), completed.size());
            return rejectedJson();
        }

        std::string stored_cid;
        std::string cache_error;
        // Store into the local cache only; a LAN receive never uploads through
        // the normal Storage path.
        const bool stored = cache.putBlob(completed, stored_cid, cache_error) &&
                            stored_cid == local_cid;
        if (!stored) {
            wipeBytes(completed.data(), completed.size());
            return rejectedJson();
        }
        wipeBytes(completed.data(), completed.size());
        recordIndexed(local_cid);
        {
            std::lock_guard<std::mutex> lock(mu);
            wanted.erase(local_cid);
        }
        notifyComplete();
        return "{\"state\":\"complete\",\"received\":" + std::to_string(total) + "}";
    }

    std::string submitPiece(const std::string& key, const std::string& sha256,
                            std::uint64_t total, std::uint64_t offset,
                            std::span<const std::uint8_t> data) {
        if (startsWith(key, "blob:")) {
            return submitBlob(key, sha256, total, offset, data);
        }
        if (!engine.submit_piece) {
            return rejectedJson();
        }
        return engine.submit_piece(key, sha256, total, offset, data);
    }
};

SyncBlobExchange::SyncBlobExchange(StorageAdapter& storage, StorageAdapter& local_cache,
                                   std::string index_path, SyncBlobEngineFunctions engine,
                                   SyncBlobExchangeCallbacks callbacks)
    : impl_(std::make_unique<Impl>(storage, local_cache, std::move(index_path),
                                   std::move(engine), std::move(callbacks))) {}

SyncBlobExchange::SyncBlobExchange(StorageAdapter& storage, std::string index_path,
                                   SyncBlobEngineFunctions engine,
                                   SyncBlobExchangeCallbacks callbacks)
    : SyncBlobExchange(storage, storage, std::move(index_path), std::move(engine),
                       std::move(callbacks)) {}

SyncBlobExchange::~SyncBlobExchange() = default;

StorageAdapter& SyncBlobExchange::adapter() { return impl_->adapter_object; }

std::string SyncBlobExchange::listMissing(const std::string& after, int limit) {
    return impl_->listMissing(after, limit);
}

std::string SyncBlobExchange::listMissingFromEngineJson(const std::string& engine_json,
                                                        const std::string& after, int limit) {
    return impl_->listMissingFromEngineJson(engine_json, after, limit);
}

std::string SyncBlobExchange::describe(const std::vector<std::string>& keys) {
    return impl_->describe(keys);
}

std::optional<std::vector<std::uint8_t>> SyncBlobExchange::readPiece(const std::string& key,
                                                                     std::uint64_t offset,
                                                                     std::uint32_t length) {
    return impl_->readPiece(key, offset, length);
}

std::string SyncBlobExchange::submitPiece(const std::string& key, const std::string& sha256,
                                          std::uint64_t total, std::uint64_t offset,
                                          std::span<const std::uint8_t> data) {
    return impl_->submitPiece(key, sha256, total, offset, data);
}

}  // namespace kindesk
