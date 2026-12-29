// Spec A4 tests: the pairing code, the KDQ1 frame codec, the derivation, the
// commit-then-reveal SAS and both rendezvous state machines — plus the
// controller-level end-to-end pairing on a shared in-process transport.
//
// No test framework: the same CHECK/REQUIRE macros as the other kindesk_core
// test binaries keep the standalone build dependency-free. Every value here is
// 100% synthetic (throwaway mkdtemp directories, opaque keys); no PHI and no
// real secret is ever printed.
#include <algorithm>
#include <array>
#include <cctype>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <memory>
#include <span>
#include <string>
#include <thread>
#include <vector>

#include "crypto.hpp"
#include "device_identity.hpp"
#include "household_controller.hpp"
#include "pairing_rendezvous.hpp"
#include "secret_wipe.hpp"
#include "storage_adapter.hpp"
#include "sync_engine.hpp"

namespace {

using kindesk::DeviceIdentity;
using kindesk::HouseholdController;
using kindesk::HouseholdControllerConfig;
using kindesk::LocalDirStorageAdapter;
using kindesk::PairingFrame;
using kindesk::PairingHostSession;
using kindesk::PairingJoinerSession;
using kindesk::PairingOutFrames;
using kindesk::PairingState;
using kindesk::PairingStatus;

const char kPassphrase[] = "synthetic-a4-pairing-passphrase";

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

std::array<std::uint8_t, kindesk::kPairingCodeBytes> codeOf(std::uint8_t fill) {
    std::array<std::uint8_t, kindesk::kPairingCodeBytes> code{};
    code.fill(fill);
    code[0] = static_cast<std::uint8_t>(fill & 0x0F);
    return code;
}

/// Returns the first produced frame and clears the buffer. Copying before the
/// caller's next `handleInbound` avoids a span into a vector that may reallocate.
std::vector<std::uint8_t> takeFront(PairingOutFrames& frames) {
    std::vector<std::uint8_t> front =
        frames.empty() ? std::vector<std::uint8_t>{} : frames.front();
    frames.clear();
    return front;
}

std::unique_ptr<PairingHostSession> makeHost(
    const std::array<std::uint8_t, kindesk::kPairingCodeBytes>& code,
    const DeviceIdentity& identity, std::uint64_t now) {
    auto session = std::make_unique<PairingHostSession>();
    std::string error;
    if (!session->init(code, identity, now, &error)) {
        return nullptr;
    }
    return session;
}

std::unique_ptr<PairingJoinerSession> makeJoiner(
    const std::array<std::uint8_t, kindesk::kPairingCodeBytes>& code,
    const DeviceIdentity& identity, std::uint64_t now, PairingOutFrames& out) {
    auto session = std::make_unique<PairingJoinerSession>();
    std::string error;
    if (!session->init(code, identity, now, out, &error)) {
        return nullptr;
    }
    return session;
}

bool isType(const std::vector<std::uint8_t>& wire, kindesk::PairingFrameType type) {
    PairingFrame frame;
    std::string error;
    return kindesk::parsePairingFrameWire(wire, frame, &error) &&
           frame.type == static_cast<std::uint8_t>(type);
}

// ---------------------------------------------------------------- 1. code --

void test_pairing_code_round_trip_and_parse() {
    std::array<std::uint8_t, kindesk::kPairingCodeBytes> code{};
    std::string display;
    std::string link;
    std::string error;
    REQUIRE(kindesk::generatePairingCode(code, display, link, &error));
    CHECK(display.size() == 18);  // KDP-XXXX-XXXX-XXXX
    CHECK(display.rfind("KDP-", 0) == 0);
    CHECK(display[3] == '-' && display[8] == '-' && display[13] == '-');
    CHECK(link == "kindesk://pair?c=" + display);
    CHECK((code[0] & 0xF0) == 0);

    std::array<std::uint8_t, kindesk::kPairingCodeBytes> parsed{};
    REQUIRE(kindesk::parsePairingCode(display, parsed, &error));
    CHECK(parsed == code);
    REQUIRE(kindesk::parsePairingCode(link, parsed, &error));
    CHECK(parsed == code);

    std::string lower = display;
    for (char& c : lower) {
        c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
    }
    REQUIRE(kindesk::parsePairingCode(lower, parsed, &error));
    CHECK(parsed == code);

    std::string bare = display.substr(4);
    bare.erase(std::remove(bare.begin(), bare.end(), '-'), bare.end());
    REQUIRE(kindesk::parsePairingCode(bare, parsed, &error));
    CHECK(parsed == code);

    std::string spaced = display;
    for (char& c : spaced) {
        if (c == '-') {
            c = ' ';
        }
    }
    REQUIRE(kindesk::parsePairingCode(spaced, parsed, &error));
    CHECK(parsed == code);

    std::string confusable = display;
    for (char& c : confusable) {
        if (c == '0') {
            c = 'O';
        } else if (c == '1') {
            c = 'I';
        }
    }
    REQUIRE(kindesk::parsePairingCode(confusable, parsed, &error));
    CHECK(parsed == code);

    CHECK(!kindesk::parsePairingCode("KDP-ABCD-EFGH-IJK", parsed, &error));
    CHECK(!kindesk::parsePairingCode("KDP-ABCD-EFGH-JKLM-N", parsed, &error));
    CHECK(!kindesk::parsePairingCode("KDP-UUUU-UUUU-UUUU", parsed, &error));
    CHECK(!kindesk::parsePairingCode("not a code", parsed, &error));
    CHECK(!kindesk::parsePairingCode("", parsed, &error));
    CHECK(!error.empty());
}

// -------------------------------------------------------------- 2. happy ----

void test_happy_path_same_sas_and_invite_order() {
    DeviceIdentity host_id;
    DeviceIdentity joiner_id;
    std::string error;
    REQUIRE(DeviceIdentity::generate(host_id, &error));
    REQUIRE(DeviceIdentity::generate(joiner_id, &error));

    const auto code = codeOf(0x12);
    auto host = makeHost(code, host_id, 0);
    REQUIRE(host != nullptr);
    PairingOutFrames out;
    auto joiner = makeJoiner(code, joiner_id, 0, out);
    REQUIRE(joiner != nullptr);

    auto hello = takeFront(out);
    REQUIRE(isType(hello, kindesk::PairingFrameType::Hello));
    host->handleInbound(hello, 0, out, error);
    auto challenge = takeFront(out);
    REQUIRE(isType(challenge, kindesk::PairingFrameType::Challenge));

    joiner->handleInbound(challenge, 0, out, error);
    auto reveal = takeFront(out);
    REQUIRE(isType(reveal, kindesk::PairingFrameType::Reveal));

    host->handleInbound(reveal, 0, out, error);
    CHECK(out.empty());
    CHECK(host->state() == PairingState::SasShown);
    CHECK(joiner->state() == PairingState::SasShown);
    CHECK(host->sasText() == joiner->sasText());
    CHECK(host->sasText().size() == 7);
    CHECK(host->sasText()[3] == '-');
    CHECK(host->peerDeviceId() == joiner_id.deviceIdHex());

    host->confirmUser(true, 0, out, error);
    CHECK(!host->wantsInvite());
    CHECK(out.empty());

    joiner->confirmUser(true, 0, out, error);
    auto confirm = takeFront(out);
    REQUIRE(isType(confirm, kindesk::PairingFrameType::Confirm));

    host->handleInbound(confirm, 0, out, error);
    CHECK(host->wantsInvite());
    CHECK(out.empty());

    const std::vector<std::uint8_t> kdp2(300, 0x5a);
    REQUIRE(host->provideInvite(kdp2, out, error));
    auto invite = takeFront(out);
    REQUIRE(isType(invite, kindesk::PairingFrameType::Invite));

    joiner->handleInbound(invite, 0, out, error);
    CHECK(joiner->wantsAdopt());
    REQUIRE(joiner->inviteAdopted(out, error));
    auto done = takeFront(out);
    REQUIRE(isType(done, kindesk::PairingFrameType::Done));

    host->handleInbound(done, 0, out, error);
    CHECK(host->state() == PairingState::Done);
    CHECK(joiner->state() == PairingState::Done);
}

// ---------------------------------------------------------------- 3. MITM --

void test_mitm_sas_never_matches() {
    DeviceIdentity host_id;
    std::string error;
    REQUIRE(DeviceIdentity::generate(host_id, &error));
    const auto code = codeOf(0x33);
    for (int run = 0; run < 50; ++run) {
        DeviceIdentity real_joiner;
        DeviceIdentity mitm_joiner;
        DeviceIdentity mitm_host;
        REQUIRE(DeviceIdentity::generate(real_joiner, &error));
        REQUIRE(DeviceIdentity::generate(mitm_joiner, &error));
        REQUIRE(DeviceIdentity::generate(mitm_host, &error));

        auto host = makeHost(code, host_id, 0);
        REQUIRE(host != nullptr);
        PairingOutFrames out;
        auto mj = makeJoiner(code, mitm_joiner, 0, out);
        REQUIRE(mj != nullptr);
        host->handleInbound(takeFront(out), 0, out, error);  // H <- HELLO_Mj
        mj->handleInbound(takeFront(out), 0, out, error);    // Mj <- CHALLENGE_H
        host->handleInbound(takeFront(out), 0, out, error);  // H <- REVEAL_Mj

        auto mh = makeHost(code, mitm_host, 0);
        REQUIRE(mh != nullptr);
        auto real = makeJoiner(code, real_joiner, 0, out);
        REQUIRE(real != nullptr);
        mh->handleInbound(takeFront(out), 0, out, error);    // Mh <- HELLO_J
        real->handleInbound(takeFront(out), 0, out, error);  // J <- CHALLENGE_Mh
        mh->handleInbound(takeFront(out), 0, out, error);    // Mh <- REVEAL_J

        REQUIRE(host->state() == PairingState::SasShown);
        REQUIRE(real->state() == PairingState::SasShown);
        CHECK(host->sasText() == mj->sasText());
        CHECK(real->sasText() == mh->sasText());
        CHECK(host->sasText() != real->sasText());
    }
}

// ------------------------------------------------------ 4. confirm ordering --

void test_either_confirm_order_and_single_sided_no_invite() {
    DeviceIdentity host_id;
    DeviceIdentity joiner_id;
    std::string error;
    REQUIRE(DeviceIdentity::generate(host_id, &error));
    REQUIRE(DeviceIdentity::generate(joiner_id, &error));
    const auto code = codeOf(0x44);

    PairingOutFrames out;
    auto host = makeHost(code, host_id, 0);
    REQUIRE(host != nullptr);
    auto joiner = makeJoiner(code, joiner_id, 0, out);
    REQUIRE(joiner != nullptr);
    host->handleInbound(takeFront(out), 0, out, error);
    joiner->handleInbound(takeFront(out), 0, out, error);
    host->handleInbound(takeFront(out), 0, out, error);
    REQUIRE(host->state() == PairingState::SasShown);

    host->confirmUser(true, 0, out, error);
    CHECK(!host->wantsInvite());
    CHECK(out.empty());
    joiner->confirmUser(true, 0, out, error);
    host->handleInbound(takeFront(out), 0, out, error);
    CHECK(host->wantsInvite());

    PairingOutFrames out2;
    auto host2 = makeHost(code, host_id, 0);
    REQUIRE(host2 != nullptr);
    auto joiner2 = makeJoiner(code, joiner_id, 0, out2);
    REQUIRE(joiner2 != nullptr);
    host2->handleInbound(takeFront(out2), 0, out2, error);
    joiner2->handleInbound(takeFront(out2), 0, out2, error);
    host2->handleInbound(takeFront(out2), 0, out2, error);
    joiner2->confirmUser(true, 0, out2, error);
    auto confirm2 = takeFront(out2);
    CHECK(!host2->wantsInvite());
    host2->handleInbound(confirm2, 0, out2, error);
    CHECK(!host2->wantsInvite());  // only the joiner has confirmed
    host2->confirmUser(true, 0, out2, error);
    CHECK(host2->wantsInvite());

    // Host answers "No": an ABORT goes out and no INVITE is ever produced.
    PairingOutFrames out3;
    auto host3 = makeHost(code, host_id, 0);
    REQUIRE(host3 != nullptr);
    auto joiner3 = makeJoiner(code, joiner_id, 0, out3);
    REQUIRE(joiner3 != nullptr);
    host3->handleInbound(takeFront(out3), 0, out3, error);
    joiner3->handleInbound(takeFront(out3), 0, out3, error);
    host3->handleInbound(takeFront(out3), 0, out3, error);
    REQUIRE(host3->state() == PairingState::SasShown);
    host3->confirmUser(false, 0, out3, error);
    CHECK(host3->state() == PairingState::Failed);
    CHECK(!host3->wantsInvite());
    auto abort3 = takeFront(out3);
    CHECK(isType(abort3, kindesk::PairingFrameType::AbortHost));
}

// --------------------------------------------------------- 5. commit check --

void test_commit_mismatch_fails_without_sas() {
    DeviceIdentity host_id;
    DeviceIdentity joiner_id;
    std::string error;
    REQUIRE(DeviceIdentity::generate(host_id, &error));
    REQUIRE(DeviceIdentity::generate(joiner_id, &error));
    const auto code = codeOf(0x55);

    PairingOutFrames out;
    auto host = makeHost(code, host_id, 0);
    REQUIRE(host != nullptr);
    auto joiner = makeJoiner(code, joiner_id, 0, out);
    REQUIRE(joiner != nullptr);
    host->handleInbound(takeFront(out), 0, out, error);  // bind + CHALLENGE
    out.clear();

    kindesk::PairingKeys keys;
    REQUIRE(kindesk::derivePairingKeys(code, keys, &error));
    std::array<std::uint8_t, 32> bogus_nj{};
    bogus_nj.fill(0xAB);
    std::vector<std::uint8_t> bogus_reveal;
    REQUIRE(kindesk::sealPairingFrame(
        keys.j2h, static_cast<std::uint8_t>(kindesk::PairingFrameType::Reveal), keys.sid, bogus_nj,
        bogus_reveal, &error));
    host->handleInbound(bogus_reveal, 0, out, error);
    CHECK(host->state() == PairingState::Failed);
    CHECK(!host->sasShown());
    CHECK(host->sasText().empty());
    auto abort = takeFront(out);
    REQUIRE(isType(abort, kindesk::PairingFrameType::AbortHost));
}

// ------------------------------------------------------------ 6. wrong code --

void test_wrong_code_frames_rejected() {
    DeviceIdentity host_id;
    DeviceIdentity joiner_id;
    std::string error;
    REQUIRE(DeviceIdentity::generate(host_id, &error));
    REQUIRE(DeviceIdentity::generate(joiner_id, &error));

    auto host = makeHost(codeOf(0x66), host_id, 0);
    REQUIRE(host != nullptr);
    PairingOutFrames out;
    auto joiner = makeJoiner(codeOf(0x77), joiner_id, 0, out);
    REQUIRE(joiner != nullptr);
    auto hello = takeFront(out);
    CHECK(!host->handleInbound(hello, 0, out, error));
    CHECK(host->state() == PairingState::WaitingForJoiner);
    CHECK(!host->sasShown());
}

// --------------------------------------------------------------- 7. expiry --

void test_expiry_and_no_answer() {
    DeviceIdentity host_id;
    DeviceIdentity joiner_id;
    std::string error;
    REQUIRE(DeviceIdentity::generate(host_id, &error));
    REQUIRE(DeviceIdentity::generate(joiner_id, &error));
    const auto code = codeOf(0x88);

    auto host = makeHost(code, host_id, 1000);
    REQUIRE(host != nullptr);
    PairingOutFrames out;
    host->tick(1000 + kindesk::kPairingHostTtlMs + 1, out, error);
    CHECK(host->state() == PairingState::Failed);
    CHECK(host->failureMessage() == "The code expired. Start again.");
    auto abort = takeFront(out);
    REQUIRE(isType(abort, kindesk::PairingFrameType::AbortHost));

    PairingOutFrames hello_out;
    auto joiner = makeJoiner(code, joiner_id, 1000, hello_out);
    REQUIRE(joiner != nullptr);
    auto hello = takeFront(hello_out);
    PairingOutFrames late;
    host->handleInbound(hello, 1000 + kindesk::kPairingHostTtlMs + 1, late, error);
    CHECK(late.empty());
    CHECK(host->state() == PairingState::Failed);

    PairingOutFrames jout;
    auto lonely = makeJoiner(code, joiner_id, 0, jout);
    REQUIRE(lonely != nullptr);
    jout.clear();
    lonely->tick(kindesk::kPairingJoinerNoAnswerMs + 1, jout, error);
    CHECK(lonely->state() == PairingState::Failed);
    CHECK(lonely->failureMessage().find("No device answered") != std::string::npos);
}

// --------------------------------------------------------------- 8. replay --

void test_replay_and_duplicates() {
    DeviceIdentity host_id;
    DeviceIdentity joiner_id;
    std::string error;
    REQUIRE(DeviceIdentity::generate(host_id, &error));
    REQUIRE(DeviceIdentity::generate(joiner_id, &error));

    PairingOutFrames out;
    auto host1 = makeHost(codeOf(0x91), host_id, 0);
    REQUIRE(host1 != nullptr);
    auto joiner1 = makeJoiner(codeOf(0x91), joiner_id, 0, out);
    REQUIRE(joiner1 != nullptr);
    const std::vector<std::uint8_t> hello1 = takeFront(out);
    host1->handleInbound(hello1, 0, out, error);
    const std::vector<std::uint8_t> challenge1 = takeFront(out);
    joiner1->handleInbound(challenge1, 0, out, error);
    const std::vector<std::uint8_t> reveal1 = takeFront(out);

    auto host2 = makeHost(codeOf(0x92), host_id, 0);
    REQUIRE(host2 != nullptr);
    PairingOutFrames noop;
    CHECK(!host2->handleInbound(hello1, 0, noop, error));
    CHECK(!host2->handleInbound(reveal1, 0, noop, error));
    CHECK(host2->state() == PairingState::WaitingForJoiner);

    PairingOutFrames dup;
    host1->handleInbound(hello1, 0, dup, error);
    auto challenge_again = takeFront(dup);
    REQUIRE(isType(challenge_again, kindesk::PairingFrameType::Challenge));
    CHECK(host1->state() == PairingState::WaitingForJoiner);
    host1->handleInbound(reveal1, 0, dup, error);
    CHECK(host1->state() == PairingState::SasShown);
    const std::string sas_before = host1->sasText();
    host1->handleInbound(reveal1, 0, dup, error);
    CHECK(host1->sasText() == sas_before);
    CHECK(host1->state() == PairingState::SasShown);
    CHECK(dup.empty());

    // A duplicate CONFIRM does not advance either.
    {
        PairingOutFrames confirm_out;
        joiner1->confirmUser(true, 0, confirm_out, error);
        auto confirm_frame = takeFront(confirm_out);
        host1->handleInbound(confirm_frame, 0, dup, error);
        host1->handleInbound(confirm_frame, 0, dup, error);
        // The joiner answering first must not take the question away here.
        CHECK(host1->state() == PairingState::SasShown);
        CHECK(!host1->wantsInvite());
        host1->confirmUser(true, 0, dup, error);
        CHECK(host1->wantsInvite());
        host1->handleInbound(confirm_frame, 0, dup, error);
        CHECK(host1->wantsInvite());
    }

    DeviceIdentity impostor;
    REQUIRE(DeviceIdentity::generate(impostor, &error));
    PairingOutFrames imp_out;
    auto imp = makeJoiner(codeOf(0x91), impostor, 0, imp_out);
    REQUIRE(imp != nullptr);
    host1->handleInbound(takeFront(imp_out), 0, dup, error);
    CHECK(host1->sasShown());
    CHECK(host1->state() == PairingState::JoinerConfirmed);
    CHECK(dup.empty());

    REQUIRE(host1->wantsInvite());
    const std::vector<std::uint8_t> kdp2(64, 0x01);
    host1->provideInvite(kdp2, out, error);
    auto invite = takeFront(out);
    joiner1->handleInbound(invite, 0, out, error);
    REQUIRE(joiner1->inviteAdopted(out, error));
    auto done = takeFront(out);
    host1->handleInbound(done, 0, out, error);
    CHECK(host1->state() == PairingState::Done);

    // After Done, a repeated INVITE makes the joiner resend DONE.
    PairingOutFrames resend;
    joiner1->handleInbound(invite, 0, resend, error);
    auto done_again = takeFront(resend);
    CHECK(isType(done_again, kindesk::PairingFrameType::Done));
}

// ------------------------------------------------------- 9. revoked joiner --

void test_revoked_joiner_refused() {
    DeviceIdentity host_id;
    DeviceIdentity joiner_id;
    std::string error;
    REQUIRE(DeviceIdentity::generate(host_id, &error));
    REQUIRE(DeviceIdentity::generate(joiner_id, &error));
    const auto code = codeOf(0xa1);

    auto host = makeHost(code, host_id, 0);
    REQUIRE(host != nullptr);
    host->setIsRevokedFn(
        [&](const std::array<std::uint8_t, 32>& pub) { return pub == joiner_id.ed25519PublicKey(); });
    PairingOutFrames out;
    auto joiner = makeJoiner(code, joiner_id, 0, out);
    REQUIRE(joiner != nullptr);
    host->handleInbound(takeFront(out), 0, out, error);
    CHECK(host->state() == PairingState::Failed);
    CHECK(!host->sasShown());

    auto self = makeHost(code, host_id, 0);
    REQUIRE(self != nullptr);
    PairingOutFrames self_out;
    auto self_joiner = makeJoiner(code, host_id, 0, self_out);
    REQUIRE(self_joiner != nullptr);
    self->handleInbound(takeFront(self_out), 0, self_out, error);
    CHECK(self->state() == PairingState::Failed);
}

// -------------------------------------------------------------- 10. parser --

void test_parser_rejects_without_crash() {
    DeviceIdentity id;
    std::string error;
    REQUIRE(DeviceIdentity::generate(id, &error));
    const auto code = codeOf(0xb1);
    kindesk::PairingKeys keys;
    REQUIRE(kindesk::derivePairingKeys(code, keys, &error));
    const std::array<std::uint8_t, 32> plaintext{};
    std::vector<std::uint8_t> wire;
    REQUIRE(kindesk::sealPairingFrame(
        keys.j2h, static_cast<std::uint8_t>(kindesk::PairingFrameType::Reveal), keys.sid, plaintext,
        wire, &error));
    PairingFrame frame;

    std::vector<std::uint8_t> truncated(wire.begin(), wire.begin() + 10);
    CHECK(!kindesk::parsePairingFrameWire(truncated, frame, &error));
    std::vector<std::uint8_t> extra = wire;
    extra.push_back(0x00);
    CHECK(!kindesk::parsePairingFrameWire(extra, frame, &error));
    std::vector<std::uint8_t> bad_version = wire;
    bad_version[4] = 2;
    CHECK(!kindesk::parsePairingFrameWire(bad_version, frame, &error));
    std::vector<std::uint8_t> bad_magic = wire;
    bad_magic[0] = 'X';
    CHECK(!kindesk::parsePairingFrameWire(bad_magic, frame, &error));
    std::vector<std::uint8_t> oversize(22 + 16, 0);
    std::memcpy(oversize.data(), "KDQ1", 4);
    oversize[4] = 1;
    oversize[5] = 1;
    oversize[18] = 0xff;
    oversize[19] = 0xff;
    oversize[20] = 0xff;
    oversize[21] = 0xff;
    CHECK(!kindesk::parsePairingFrameWire(oversize, frame, &error));

    REQUIRE(kindesk::parsePairingFrameWire(wire, frame, &error));
    frame.ciphertext.back() ^= 0x01;
    kindesk::SecretBytes opened;
    CHECK(!kindesk::openPairingFramePayload(keys.j2h, keys.sid, frame, opened, &error));

    // An unknown frame type is rejected by the session, not crashed on.
    std::vector<std::uint8_t> unknown;
    REQUIRE(kindesk::sealPairingFrame(keys.j2h, 0xEE, keys.sid, plaintext, unknown, &error));
    auto host = makeHost(code, id, 0);
    REQUIRE(host != nullptr);
    PairingOutFrames out;
    CHECK(!host->handleInbound(unknown, 0, out, error));
    CHECK(host->state() == PairingState::WaitingForJoiner);
}

// ------------------------------------------------- 11. controller end-to-end --

std::string jsonBoolField(const std::string& document, const std::string& key) {
    const std::string needle = "\"" + key + "\":";
    const std::size_t start = document.find(needle);
    if (start == std::string::npos) {
        return {};
    }
    const std::string rest = document.substr(start + needle.size());
    if (rest.rfind("true", 0) == 0) {
        return "true";
    }
    if (rest.rfind("false", 0) == 0) {
        return "false";
    }
    return {};
}

std::string jsonStringField(const std::string& document, const std::string& key) {
    const std::string needle = "\"" + key + "\":\"";
    const std::size_t start = document.find(needle);
    if (start == std::string::npos) {
        return {};
    }
    const std::size_t value_start = start + needle.size();
    const std::size_t end = document.find('"', value_start);
    if (end == std::string::npos) {
        return {};
    }
    return document.substr(value_start, end - value_start);
}

void test_controller_end_to_end_and_sync() {
    TempDir scratch("/tmp/kd-a4-pairing-e2e-XXXXXX");
    REQUIRE(!scratch.path().empty());

    kindesk::InMemoryMessagingBus bus;
    auto transport_a = bus.attachPeer("peer-a");
    auto transport_b = bus.attachPeer("peer-b");
    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    const auto make_config = [&](const std::string& name) {
        HouseholdControllerConfig config;
        config.state_dir = scratch.path() + "/state-" + name;
        config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
        config.session_idle_timeout_ms = 3'600'000;
        return config;
    };
    HouseholdController controller_a(make_config("a"), nullptr, &storage, transport_a.get());
    HouseholdController controller_b(make_config("b"), nullptr, &storage, transport_b.get());

    std::string token_a;
    std::string recovery_phrase;
    std::string wrap_a;
    std::string error;
    REQUIRE(controller_a.initializeHousehold(kPassphrase, token_a, recovery_phrase, wrap_a, error));
    std::string token_b;
    REQUIRE(controller_b.prepareJoinerIdentity(kPassphrase, token_b, error));

    std::string code;
    std::string link;
    std::uint64_t expires_in = 0;
    REQUIRE(controller_a.startPairingHost(token_a, code, link, expires_in, error));
    CHECK(code.rfind("KDP-", 0) == 0);
    CHECK(expires_in <= 300 && expires_in > 0);

    PairingStatus pre;
    REQUIRE(controller_a.pairingStatus(token_a, pre, error));
    CHECK(pre.role == "host");
    CHECK(pre.state == "waiting_for_joiner");
    CHECK(pre.code == code);

    REQUIRE(controller_b.joinPairingByCode(token_b, code, error));

    PairingStatus status_a;
    PairingStatus status_b;
    bool sas_seen = false;
    for (int i = 0; i < 50 && !sas_seen; ++i) {
        REQUIRE(controller_a.pairingStatus(token_a, status_a, error));
        REQUIRE(controller_b.pairingStatus(token_b, status_b, error));
        if (status_a.state == "sas_shown" && status_b.state == "sas_shown") {
            sas_seen = true;
        }
    }
    REQUIRE(sas_seen);
    CHECK(status_a.role == "host");
    CHECK(status_b.role == "joiner");
    CHECK(status_a.sas == status_b.sas);
    CHECK(!status_a.sas.empty());

    REQUIRE(controller_a.confirmPairingSas(token_a, true, error));
    REQUIRE(controller_b.confirmPairingSas(token_b, true, error));

    bool done = false;
    for (int i = 0; i < 50 && !done; ++i) {
        REQUIRE(controller_a.pairingStatus(token_a, status_a, error));
        REQUIRE(controller_b.pairingStatus(token_b, status_b, error));
        if (status_a.state == "done" && status_b.state == "done") {
            done = true;
        }
    }
    REQUIRE(done);
    const std::string auth_b = controller_b.authStatusJson();
    CHECK(jsonBoolField(auth_b, "joined") == "true");

    const std::string sync_a = controller_a.syncStatusJson();
    CHECK(sync_a.find("\"pairings_completed\":1") != std::string::npos);
    CHECK(sync_a.find("\"pair_frames_rejected\":") != std::string::npos);

    const std::string manifest = std::string(kindesk::kCidPrefix) + std::string(64, 'a');
    const std::string wrap = std::string(kindesk::kCidPrefix) + std::string(64, 'b');
    kindesk::SyncEngine* engine_a = controller_a.syncEngineForTesting();
    REQUIRE(engine_a != nullptr);
    REQUIRE(engine_a->publishBackupPointer(1, manifest, wrap, 1'700'000'000'000ULL, error));
    std::string json_b;
    REQUIRE(controller_b.latestBackupJson(token_b, json_b, error));
    CHECK(jsonStringField(json_b, "manifest_cid") == manifest);
    CHECK(jsonStringField(json_b, "recovery_wrap_cid") == wrap);

    kindesk::wipeString(recovery_phrase);
    kindesk::wipeString(token_a);
    kindesk::wipeString(token_b);
}

// --------------------------------------------------- 12. lock wipes session --

/// The new device's screen stops polling once it says "Paired", so a lost DONE
/// must be answered again by its background sync worker, not by `pairingStatus`.
void test_lost_done_is_resent_without_the_screen() {
    TempDir scratch("/tmp/kd-a4-lost-done-XXXXXX");
    REQUIRE(!scratch.path().empty());
    kindesk::InMemoryMessagingBus bus;
    auto transport_a = bus.attachPeer("peer-a");
    auto transport_b = bus.attachPeer("peer-b");
    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    const auto make_config = [&](const std::string& name) {
        HouseholdControllerConfig config;
        config.state_dir = scratch.path() + "/state-" + name;
        config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
        config.session_idle_timeout_ms = 3'600'000;
        return config;
    };
    HouseholdController controller_a(make_config("a"), nullptr, &storage, transport_a.get());
    HouseholdController controller_b(make_config("b"), nullptr, &storage, transport_b.get());
    std::string token_a;
    std::string token_b;
    std::string recovery_phrase;
    std::string wrap_a;
    std::string error;
    REQUIRE(controller_a.initializeHousehold(kPassphrase, token_a, recovery_phrase, wrap_a, error));
    kindesk::wipeString(recovery_phrase);
    REQUIRE(controller_b.prepareJoinerIdentity(kPassphrase, token_b, error));
    std::string code;
    std::string link;
    std::uint64_t expires_in = 0;
    REQUIRE(controller_a.startPairingHost(token_a, code, link, expires_in, error));
    REQUIRE(controller_b.joinPairingByCode(token_b, code, error));
    PairingStatus status_a;
    PairingStatus status_b;
    for (int i = 0; i < 50 && !(status_a.state == "sas_shown" && status_b.state == "sas_shown");
         ++i) {
        REQUIRE(controller_a.pairingStatus(token_a, status_a, error));
        REQUIRE(controller_b.pairingStatus(token_b, status_b, error));
    }
    REQUIRE(controller_b.confirmPairingSas(token_b, true, error));
    REQUIRE(controller_a.confirmPairingSas(token_a, true, error));
    REQUIRE(controller_a.pairingStatus(token_a, status_a, error));
    REQUIRE(status_a.state == "invite_sent");

    bus.setPeerOnline("peer-a", false);  // the DONE goes nowhere
    REQUIRE(controller_b.pairingStatus(token_b, status_b, error));
    REQUIRE(status_b.state == "done");
    bus.setPeerOnline("peer-a", true);
    REQUIRE(controller_a.pairingStatus(token_a, status_a, error));
    CHECK(status_a.state == "invite_sent");

    std::this_thread::sleep_for(std::chrono::milliseconds(kindesk::kPairingRetransmitMs + 100));
    REQUIRE(controller_a.pairingStatus(token_a, status_a, error));  // repeats the invite
    kindesk::SyncStats stats;
    bool online = false;
    (void)controller_b.autoSyncTick(stats, online, error);
    REQUIRE(controller_a.pairingStatus(token_a, status_a, error));
    CHECK(status_a.state == "done");
}

void test_lock_mid_pairing_wipes_session() {
    TempDir scratch("/tmp/kd-a4-pairing-lock-XXXXXX");
    REQUIRE(!scratch.path().empty());

    kindesk::InMemoryMessagingBus bus;
    auto transport_a = bus.attachPeer("peer-a");
    auto transport_b = bus.attachPeer("peer-b");
    LocalDirStorageAdapter storage(scratch.path() + "/storage");
    const auto make_config = [&](const std::string& name) {
        HouseholdControllerConfig config;
        config.state_dir = scratch.path() + "/state-" + name;
        config.kdf_iterations = kindesk::kMinPassphraseKdfIterations;
        config.session_idle_timeout_ms = 3'600'000;
        return config;
    };
    HouseholdController controller_a(make_config("a"), nullptr, &storage, transport_a.get());
    HouseholdController controller_b(make_config("b"), nullptr, &storage, transport_b.get());

    std::string token_a;
    std::string recovery_phrase;
    std::string wrap_a;
    std::string error;
    REQUIRE(controller_a.initializeHousehold(kPassphrase, token_a, recovery_phrase, wrap_a, error));
    std::string token_b;
    REQUIRE(controller_b.prepareJoinerIdentity(kPassphrase, token_b, error));

    std::string code;
    std::string link;
    std::uint64_t expires_in = 0;
    REQUIRE(controller_a.startPairingHost(token_a, code, link, expires_in, error));
    REQUIRE(controller_b.joinPairingByCode(token_b, code, error));
    PairingStatus status_a;
    PairingStatus status_b;
    for (int i = 0; i < 20; ++i) {
        REQUIRE(controller_a.pairingStatus(token_a, status_a, error));
        REQUIRE(controller_b.pairingStatus(token_b, status_b, error));
        if (status_b.state == "sas_shown") {
            break;
        }
    }
    REQUIRE(status_b.state == "sas_shown");

    REQUIRE(controller_b.lockSession(token_b, error));
    std::string token_b2;
    REQUIRE(controller_b.unlockSession(kPassphrase, token_b2, error));
    PairingStatus after;
    REQUIRE(controller_b.pairingStatus(token_b2, after, error));
    CHECK(after.role == "none");
    CHECK(after.state == "none");
    CHECK(after.sas.empty());

    REQUIRE(controller_a.pairingStatus(token_a, status_a, error));
    CHECK(status_a.role == "host");

    kindesk::wipeString(recovery_phrase);
    kindesk::wipeString(token_a);
    kindesk::wipeString(token_b);
    kindesk::wipeString(token_b2);
}

// ------------------------------------------------------ review regressions --

/// A bare 12-symbol code that itself starts with "KDP" must not lose its first
/// three symbols to prefix stripping.
void test_code_starting_with_kdp_parses_bare() {
    std::array<std::uint8_t, kindesk::kPairingCodeBytes> parsed{};
    std::string error;
    REQUIRE(kindesk::parsePairingCode("KDPA-BCDE-FGH0", parsed, &error));
    CHECK(kindesk::formatPairingCode(parsed) == "KDP-KDPA-BCDE-FGH0");
    REQUIRE(kindesk::parsePairingCode("kdpabcdefgh0", parsed, &error));
    CHECK(kindesk::formatPairingCode(parsed) == "KDP-KDPA-BCDE-FGH0");
    REQUIRE(kindesk::parsePairingCode("KDP-KDPA-BCDE-FGH0", parsed, &error));
    CHECK(kindesk::formatPairingCode(parsed) == "KDP-KDPA-BCDE-FGH0");
    CHECK(!kindesk::parsePairingCode("KDP-KDPA-BCDE-FGH", parsed, &error));
}

/// A host "yes" given before any SAS exists is refused and never counts later.
void test_host_confirm_before_sas_refused() {
    DeviceIdentity host_id;
    DeviceIdentity joiner_id;
    std::string error;
    REQUIRE(DeviceIdentity::generate(host_id, &error));
    REQUIRE(DeviceIdentity::generate(joiner_id, &error));
    const auto code = codeOf(0x2c);
    auto host = makeHost(code, host_id, 0);
    REQUIRE(host != nullptr);
    PairingOutFrames out;
    CHECK(!host->confirmUser(true, 0, out, error));  // nothing shown yet

    auto joiner = makeJoiner(code, joiner_id, 0, out);
    REQUIRE(joiner != nullptr);
    host->handleInbound(takeFront(out), 0, out, error);
    joiner->handleInbound(takeFront(out), 0, out, error);
    host->handleInbound(takeFront(out), 0, out, error);
    REQUIRE(host->state() == PairingState::SasShown);
    joiner->confirmUser(true, 0, out, error);
    host->handleInbound(takeFront(out), 0, out, error);
    CHECK(!host->wantsInvite());  // the early "yes" did not stick
    REQUIRE(host->confirmUser(true, 0, out, error));
    CHECK(host->wantsInvite());
}

/// Every retransmit carries fresh bytes, so receive-side dedup (loam,
/// lan_mesh, the bridge) cannot swallow it. A lost DONE is recovered: the
/// host's repeated INVITE gets through and the joiner answers with a new DONE.
void test_retransmits_survive_byte_dedup() {
    DeviceIdentity host_id;
    DeviceIdentity joiner_id;
    std::string error;
    REQUIRE(DeviceIdentity::generate(host_id, &error));
    REQUIRE(DeviceIdentity::generate(joiner_id, &error));
    const auto code = codeOf(0x4e);
    auto host = makeHost(code, host_id, 0);
    REQUIRE(host != nullptr);
    PairingOutFrames out;
    auto joiner = makeJoiner(code, joiner_id, 0, out);
    REQUIRE(joiner != nullptr);

    std::vector<std::vector<std::uint8_t>> seen_by_joiner;
    const auto deliverToJoiner = [&](const std::vector<std::uint8_t>& wire, std::uint64_t now) {
        if (std::find(seen_by_joiner.begin(), seen_by_joiner.end(), wire) !=
            seen_by_joiner.end()) {
            return;  // byte-identical: dropped, like MultiBearer::ingest
        }
        seen_by_joiner.push_back(wire);
        joiner->handleInbound(wire, now, out, error);
    };

    host->handleInbound(takeFront(out), 0, out, error);
    deliverToJoiner(takeFront(out), 0);
    host->handleInbound(takeFront(out), 0, out, error);
    host->confirmUser(true, 0, out, error);
    joiner->confirmUser(true, 0, out, error);
    host->handleInbound(takeFront(out), 0, out, error);
    REQUIRE(host->wantsInvite());
    const std::vector<std::uint8_t> kdp2(64, 0x11);
    REQUIRE(host->provideInvite(kdp2, out, error));
    const auto invite = takeFront(out);
    deliverToJoiner(invite, 0);
    REQUIRE(joiner->wantsAdopt());
    REQUIRE(joiner->inviteAdopted(out, error));
    (void)takeFront(out);  // this DONE is lost
    REQUIRE(joiner->state() == PairingState::Done);

    host->tick(kindesk::kPairingRetransmitMs, out, error);
    REQUIRE(out.size() == 1);
    const auto resent = takeFront(out);
    CHECK(resent != invite);
    deliverToJoiner(resent, kindesk::kPairingRetransmitMs);
    REQUIRE(out.size() == 1);
    host->handleInbound(takeFront(out), kindesk::kPairingRetransmitMs, out, error);
    CHECK(host->state() == PairingState::Done);
}

struct TestCase {
    const char* name;
    void (*fn)();
};

const TestCase kTests[] = {
    {"test_pairing_code_round_trip_and_parse", &test_pairing_code_round_trip_and_parse},
    {"test_happy_path_same_sas_and_invite_order", &test_happy_path_same_sas_and_invite_order},
    {"test_mitm_sas_never_matches", &test_mitm_sas_never_matches},
    {"test_either_confirm_order_and_single_sided_no_invite",
     &test_either_confirm_order_and_single_sided_no_invite},
    {"test_commit_mismatch_fails_without_sas", &test_commit_mismatch_fails_without_sas},
    {"test_wrong_code_frames_rejected", &test_wrong_code_frames_rejected},
    {"test_expiry_and_no_answer", &test_expiry_and_no_answer},
    {"test_replay_and_duplicates", &test_replay_and_duplicates},
    {"test_revoked_joiner_refused", &test_revoked_joiner_refused},
    {"test_parser_rejects_without_crash", &test_parser_rejects_without_crash},
    {"test_controller_end_to_end_and_sync", &test_controller_end_to_end_and_sync},
    {"test_lost_done_is_resent_without_the_screen",
     &test_lost_done_is_resent_without_the_screen},
    {"test_lock_mid_pairing_wipes_session", &test_lock_mid_pairing_wipes_session},
    {"test_code_starting_with_kdp_parses_bare", &test_code_starting_with_kdp_parses_bare},
    {"test_host_confirm_before_sas_refused", &test_host_confirm_before_sas_refused},
    {"test_retransmits_survive_byte_dedup", &test_retransmits_survive_byte_dedup},
};

}  // namespace

int main(int argc, char** argv) {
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
        const bool known =
            std::any_of(std::begin(kTests), std::end(kTests),
                        [&name](const TestCase& test) { return name == test.name; });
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
        const int before = g_failures;
        test.fn();
        std::printf("%s %s\n", g_failures == before ? "ok  " : "FAIL", test.name);
    }
    if (ran == 0) {
        std::printf("no test selected\n");
        return 2;
    }
    if (g_failures != 0) {
        std::printf("%d check(s) failed\n", g_failures);
        return 1;
    }
    std::printf("all %d check(s) passed in %d test(s)\n", g_checks, ran);
    return 0;
}
