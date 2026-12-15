import QtQuick
import QtQml

Item {
    id: root
    anchors.fill: parent

    property int callTimeoutMs: 30000
    property bool busy: false
    property bool refreshBusy: false
    property string lastNote: "Idle"

    // Session credential for this view only. It is never written to disk and is
    // dropped the moment the controller reports a locked session.
    property string sessionToken: ""
    // Returned exactly once by initializeHousehold(); cleared after the copy.
    property string oneTimeRecoveryPhrase: ""

    property bool running: false
    property int enginePid: -1
    property string engineHost: "127.0.0.1"
    property int enginePort: 8770
    property bool healthOk: false
    property string lastExit: "none"

    property bool initialized: false
    property bool joined: false
    property bool unlocked: false
    property bool lockedOut: false
    property int failedAttempts: 0

    property string syncDeviceId: ""
    property int syncEpoch: 0
    property int peersActive: 0
    property int peersRevoked: 0
    property int storedFrames: 0
    property int purgedIds: 0
    property int lastPulledSeq: 0

    // The wipe-and-restore button needs a second click: one stray click must
    // never destroy the synthetic vault.
    property bool confirmWipeArmed: false

    property string publicKeysText: ""
    property string inviteOutText: ""

    function callVia(method, args, cb, timeoutMs) {
        var done = function (raw) {
            if (cb) {
                try { cb(raw === undefined || raw === null ? "" : raw) } catch (e) { root.lastNote = "The view could not read the reply" }
            }
        }
        if (typeof logos === "undefined" || logos === null) {
            Qt.callLater(function () { done("") })
            return
        }
        if (typeof logos.callModuleAsync === "function") {
            try {
                logos.callModuleAsync("kindesk_ui_backend", method, args || [], done, timeoutMs || root.callTimeoutMs)
            } catch (e) {
                Qt.callLater(function () { done("") })
            }
            return
        }
        Qt.callLater(function () {
            var reply = ""
            try { reply = logos.callModule("kindesk_ui_backend", method, args || []) } catch (e) {}
            done(reply)
        })
    }

    function asObject(raw) {
        var value = raw
        var i
        for (i = 0; i < 2 && typeof value === "string"; i++) {
            var text = String(value).trim()
            if (text.length === 0) return null
            try { value = JSON.parse(text) } catch (e) { return null }
        }
        if (!value || typeof value !== "object") return null
        return value
    }

    function formatExit(exit) {
        if (!exit) return "none"
        return "code " + exit.code + " signal " + exit.signal
    }

    function applyStatus(obj) {
        root.running = obj.running === true
        root.enginePid = obj.pid === undefined ? -1 : obj.pid
        root.engineHost = obj.host ? String(obj.host) : "127.0.0.1"
        root.enginePort = obj.port === undefined ? 8770 : obj.port
        root.healthOk = obj.health_ok === true
        root.lastExit = root.formatExit(obj.last_exit)
    }

    function applyAuth(obj) {
        var wasUnlocked = root.unlocked
        root.initialized = obj.initialized === true
        root.joined = obj.joined === true
        root.unlocked = obj.unlocked === true
        root.lockedOut = obj.locked_out === true
        root.failedAttempts = obj.failed_attempts === undefined ? 0 : obj.failed_attempts
        // Drop secrets only when a session ends. This runs on every 2 s poll,
        // and while the view is locked the passphrase field holds what the
        // user is typing to unlock it.
        if (!root.unlocked && (wasUnlocked || root.sessionToken.length > 0)) {
            root.dropSession()
        }
    }

    function applySync(obj) {
        // `device_id` is never read from the unauthenticated sync status: it is
        // only ever fetched through the authenticated devicePublicIdentity.
        root.syncEpoch = obj.active_epoch === undefined ? 0 : obj.active_epoch
        root.peersActive = obj.trusted_peers_active === undefined ? 0 : obj.trusted_peers_active
        root.peersRevoked = obj.trusted_peers_revoked === undefined ? 0 : obj.trusted_peers_revoked
        root.storedFrames = obj.stored_frames === undefined ? 0 : obj.stored_frames
        root.purgedIds = obj.purged_ids === undefined ? 0 : obj.purged_ids
        root.lastPulledSeq = obj.last_pulled_seq === undefined ? 0 : obj.last_pulled_seq
    }

    // Forgets every secret this view holds. Called on lock, on a controller
    // that reports a locked session, and when the recovery phrase is copied.
    function dropSession() {
        root.sessionToken = ""
        root.oneTimeRecoveryPhrase = ""
        root.publicKeysText = ""
        root.inviteOutText = ""
        root.syncDeviceId = ""
        root.confirmWipeArmed = false
        passphraseInput.text = ""
        phraseInput.text = ""
        inviteInput.text = ""
        rotatePhraseInput.text = ""
    }

    // The device id is authenticated data: it is fetched with the session token
    // right after an unlock and dropped the moment the session is locked.
    function refreshDeviceId() {
        if (root.sessionToken.length === 0) {
            root.syncDeviceId = ""
            return
        }
        var token = root.sessionToken
        root.callVia("devicePublicIdentity", [token], function (raw) {
            if (root.sessionToken !== token) return
            var obj = root.asObject(raw)
            root.syncDeviceId = obj && obj.ok === true && obj.device_id ? String(obj.device_id) : ""
        }, 20000)
    }

    function refresh() {
        if (root.refreshBusy) return
        root.refreshBusy = true
        root.callVia("statusJson", ["{}"], function (raw) {
            var status = root.asObject(raw)
            if (status && status.ok === true) root.applyStatus(status)
            root.callVia("authStatusJson", ["{}"], function (rawAuth) {
                var auth = root.asObject(rawAuth)
                if (auth && auth.ok === true) root.applyAuth(auth)
                root.callVia("syncStatusJson", ["{}"], function (rawSync) {
                    root.refreshBusy = false
                    var sync = root.asObject(rawSync)
                    if (sync && sync.ok === true) root.applySync(sync)
                }, 10000)
            }, 10000)
        }, 10000)
    }

    function act(method, args, timeoutMs, onOk) {
        if (root.busy) return
        root.busy = true
        root.lastNote = "Working"
        root.callVia(method, args, function (raw) {
            root.busy = false
            var obj = root.asObject(raw)
            if (!obj || obj.ok !== true) {
                root.lastNote = obj && obj.error ? String(obj.error) : "Request failed. Is kindesk_ui_backend loaded?"
            } else if (onOk) {
                onOk(obj)
            }
            root.refresh()
        }, timeoutMs)
    }

    // Every authenticated call goes through here, so a locked view can never
    // send an empty or stale token.
    function actAuthed(method, args, timeoutMs, onOk) {
        if (root.sessionToken.length === 0) {
            root.lastNote = "Unlock the session first"
            return
        }
        var full = [root.sessionToken]
        var i
        for (i = 0; i < args.length; i++) full.push(args[i])
        root.act(method, full, timeoutMs, onOk)
    }

    // Pulls "<label> <hex>" out of a pasted "Copy Public Keys" or "Copy Invite"
    // block. A single-line field may have dropped the line breaks, so the label
    // is matched anywhere it is not part of a longer label ("sender_ed25519").
    function labeledHex(text, label, length) {
        var size = length > 0 ? "{" + length + "}" : "+"
        var re = new RegExp("(?:^|[^_a-z])" + label + "\\s*([0-9a-fA-F]" + size + ")")
        var m = re.exec(String(text))
        return m ? m[1].toLowerCase() : ""
    }

    function copyText(value) {
        clip.text = value
        clip.selectAll()
        clip.copy()
        clip.text = ""
    }

    function submitAuth(method) {
        var passphrase = passphraseInput.text
        passphraseInput.text = ""
        if (passphrase.length === 0) {
            root.lastNote = "Enter a passphrase"
            return
        }
        root.act(method, [passphrase], 120000, function (obj) {
            root.sessionToken = String(obj.session_token || "")
            if (obj.recovery_phrase) {
                root.oneTimeRecoveryPhrase = String(obj.recovery_phrase)
            }
            if (obj.recovery_wrap_cid) {
                wrapCidInput.text = String(obj.recovery_wrap_cid)
            }
            root.refreshDeviceId()
            if (obj.engine_configured === false) {
                root.lastNote = "Session open, but the engine could not be configured: "
                        + String(obj.engine_error || "unknown error")
            } else {
                root.lastNote = method === "unlockSession" ? "Session unlocked" : "Household ready"
            }
        })
    }

    Rectangle {
        anchors.fill: parent
        color: "#121816"
    }

    Flickable {
        anchors.fill: parent
        anchors.margins: 20
        contentWidth: width
        contentHeight: column.height
        clip: true

        Column {
            id: column
            width: parent.width
            spacing: 14

            Text {
                width: parent.width
                text: "KinDesk"
                color: "#f4f7f5"
                font.pixelSize: 22
                font.bold: true
                textFormat: Text.PlainText
            }
            Text {
                width: parent.width
                text: "Phase 0 starts and stops the loopback engine. Phase 1 seals a backup and restores it. Phase 3 and 4 pair devices, rotate epochs and sync. This screen never shows vault contents."
                color: "#b7c4bc"
                wrapMode: Text.WordWrap
                textFormat: Text.PlainText
            }

            Rectangle {
                width: parent.width
                height: authCard.height + 28
                radius: 8
                color: "#1b2420"
                Column {
                    id: authCard
                    x: 14
                    y: 14
                    width: parent.width - 28
                    spacing: 8
                    Text {
                        text: "Session"
                        color: "#f4f7f5"
                        font.pixelSize: 16
                        font.bold: true
                        textFormat: Text.PlainText
                    }
                    Text {
                        width: parent.width
                        text: "initialized " + root.initialized
                              + "  joined " + root.joined
                              + "  unlocked " + root.unlocked
                              + "  locked out " + root.lockedOut
                              + "  failed attempts " + root.failedAttempts
                        color: "#d5e2da"
                        wrapMode: Text.WordWrap
                        textFormat: Text.PlainText
                    }
                    Text {
                        text: "Passphrase"
                        color: "#b7c4bc"
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: parent.width
                        height: 32
                        radius: 4
                        color: "#0e1411"
                        border.color: "#3d4a44"
                        TextInput {
                            id: passphraseInput
                            anchors.fill: parent
                            anchors.margins: 6
                            color: "#f4f7f5"
                            echoMode: TextInput.Password
                            clip: true
                            selectByMouse: true
                            font.pixelSize: 13
                        }
                    }
                    Row {
                        spacing: 8
                        Rectangle {
                            width: initLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: initArea.pressed ? "#1f6f4a" : "#2f9e6b"
                            opacity: root.busy || root.initialized ? 0.45 : 1
                            Text {
                                id: initLabel
                                anchors.centerIn: parent
                                text: "Initialize Household"
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                id: initArea
                                anchors.fill: parent
                                enabled: !root.busy && !root.initialized
                                onClicked: root.submitAuth("initializeHousehold")
                            }
                        }
                        Rectangle {
                            width: joinLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: joinArea.pressed ? "#1f6f4a" : "#2f9e6b"
                            opacity: root.busy || root.initialized ? 0.45 : 1
                            Text {
                                id: joinLabel
                                anchors.centerIn: parent
                                text: "Prepare Joiner Identity"
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                id: joinArea
                                anchors.fill: parent
                                enabled: !root.busy && !root.initialized
                                onClicked: root.submitAuth("prepareJoinerIdentity")
                            }
                        }
                        Rectangle {
                            width: unlockLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: unlockArea.pressed ? "#1f6f4a" : "#2f9e6b"
                            opacity: root.busy || !root.initialized || root.unlocked ? 0.45 : 1
                            Text {
                                id: unlockLabel
                                anchors.centerIn: parent
                                text: "Unlock Session"
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                id: unlockArea
                                anchors.fill: parent
                                enabled: !root.busy && root.initialized && !root.unlocked
                                onClicked: root.submitAuth("unlockSession")
                            }
                        }
                        Rectangle {
                            width: lockLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: lockArea.pressed ? "#7a3b34" : "#a4503f"
                            opacity: root.busy || !root.unlocked ? 0.45 : 1
                            Text {
                                id: lockLabel
                                anchors.centerIn: parent
                                text: "Lock Session"
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                id: lockArea
                                anchors.fill: parent
                                enabled: !root.busy && root.unlocked
                                onClicked: {
                                    var token = root.sessionToken
                                    root.act("lockSession", [token], 30000, function () {
                                        root.dropSession()
                                        root.lastNote = "Session locked"
                                    })
                                }
                            }
                        }
                    }
                    Text {
                        width: parent.width
                        visible: root.oneTimeRecoveryPhrase.length > 0
                        text: "Recovery phrase (shown once, never stored): " + root.oneTimeRecoveryPhrase
                        color: "#e0b15a"
                        wrapMode: Text.WrapAnywhere
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: copyPhraseLabel.implicitWidth + 22
                        height: 34
                        radius: 6
                        visible: root.oneTimeRecoveryPhrase.length > 0
                        color: copyPhraseArea.pressed ? "#1f6f4a" : "#2f9e6b"
                        Text {
                            id: copyPhraseLabel
                            anchors.centerIn: parent
                            text: "Copy & Clear Recovery Phrase"
                            color: "#f4f7f5"
                            textFormat: Text.PlainText
                        }
                        MouseArea {
                            id: copyPhraseArea
                            anchors.fill: parent
                            onClicked: {
                                root.copyText(root.oneTimeRecoveryPhrase)
                                root.oneTimeRecoveryPhrase = ""
                                root.lastNote = "Recovery phrase copied and cleared from this screen"
                            }
                        }
                    }
                }
            }

            Rectangle {
                width: parent.width
                height: phase0.height + 28
                radius: 8
                color: "#1b2420"
                Column {
                    id: phase0
                    x: 14
                    y: 14
                    width: parent.width - 28
                    spacing: 8
                    Text {
                        text: "Phase 0"
                        color: "#f4f7f5"
                        font.pixelSize: 16
                        font.bold: true
                        textFormat: Text.PlainText
                    }
                    Row {
                        spacing: 8
                        Rectangle {
                            width: 12
                            height: 12
                            radius: 6
                            anchors.verticalCenter: parent.verticalCenter
                            color: root.running && root.healthOk ? "#3ddc97" : (root.running ? "#e0b15a" : "#6d7a74")
                        }
                        Text {
                            text: (root.running ? "running" : "stopped")
                                  + "  pid " + root.enginePid
                                  + "  " + root.engineHost + ":" + root.enginePort
                                  + "  health " + (root.healthOk ? "ok" : "down")
                                  + "  last exit " + root.lastExit
                            color: "#d5e2da"
                            textFormat: Text.PlainText
                        }
                    }
                    Row {
                        spacing: 8
                        Repeater {
                            model: [
                                { label: "Start Engine", method: "startEngine", ms: 30000 },
                                { label: "Stop Engine", method: "stopEngine", ms: 20000 },
                                { label: "Open KinDesk in Browser", method: "openKinDeskInBrowser", ms: 20000 }
                            ]
                            delegate: Rectangle {
                                required property var modelData
                                width: labelText.implicitWidth + 22
                                height: 34
                                radius: 6
                                color: area.pressed ? "#1f6f4a" : "#2f9e6b"
                                opacity: root.busy || !root.unlocked ? 0.45 : 1
                                Text {
                                    id: labelText
                                    anchors.centerIn: parent
                                    text: parent.modelData.label
                                    color: "#f4f7f5"
                                    textFormat: Text.PlainText
                                }
                                MouseArea {
                                    id: area
                                    anchors.fill: parent
                                    enabled: !root.busy && root.unlocked
                                    onClicked: {
                                        var label = parent.modelData.label
                                        root.actAuthed(parent.modelData.method, [], parent.modelData.ms, function () {
                                            root.lastNote = label + " finished"
                                        })
                                    }
                                }
                            }
                        }
                    }
                }
            }

            Rectangle {
                width: parent.width
                height: phase1.height + 28
                radius: 8
                color: "#1b2420"
                Column {
                    id: phase1
                    x: 14
                    y: 14
                    width: parent.width - 28
                    spacing: 8
                    Text {
                        text: "Phase 1"
                        color: "#f4f7f5"
                        font.pixelSize: 16
                        font.bold: true
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: labelBackup.implicitWidth + 22
                        height: 34
                        radius: 6
                        color: backupArea.pressed ? "#1f6f4a" : "#2f9e6b"
                        opacity: root.busy || !root.unlocked ? 0.45 : 1
                        Text {
                            id: labelBackup
                            anchors.centerIn: parent
                            text: "Create Encrypted Backup"
                            color: "#f4f7f5"
                            textFormat: Text.PlainText
                        }
                        MouseArea {
                            id: backupArea
                            anchors.fill: parent
                            enabled: !root.busy && root.unlocked
                            onClicked: root.actAuthed("createBackup", [], 120000, function (obj) {
                                cidInput.text = String(obj.manifest_cid || "")
                                wrapCidInput.text = String(obj.recovery_wrap_cid || "")
                                root.lastNote = "Backup stored. files " + obj.files_count
                                        + ", uploaded " + obj.chunks_uploaded
                                        + ", reused " + obj.chunks_reused
                                        + ", epoch " + obj.epoch
                            })
                        }
                    }
                    Text {
                        text: "Manifest CID"
                        color: "#b7c4bc"
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: parent.width
                        height: 32
                        radius: 4
                        color: "#0e1411"
                        border.color: "#3d4a44"
                        TextInput {
                            id: cidInput
                            anchors.fill: parent
                            anchors.margins: 6
                            color: "#f4f7f5"
                            clip: true
                            selectByMouse: true
                            font.pixelSize: 13
                        }
                    }
                    Text {
                        text: "Recovery Wrap CIDs (comma separated)"
                        color: "#b7c4bc"
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: parent.width
                        height: 32
                        radius: 4
                        color: "#0e1411"
                        border.color: "#3d4a44"
                        TextInput {
                            id: wrapCidInput
                            anchors.fill: parent
                            anchors.margins: 6
                            color: "#f4f7f5"
                            clip: true
                            selectByMouse: true
                            font.pixelSize: 13
                        }
                    }
                    Text {
                        text: "Recovery phrase"
                        color: "#b7c4bc"
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: parent.width
                        height: 64
                        radius: 4
                        color: "#0e1411"
                        border.color: "#3d4a44"
                        TextInput {
                            id: phraseInput
                            anchors.fill: parent
                            anchors.margins: 6
                            color: "#f4f7f5"
                            echoMode: TextInput.Password
                            wrapMode: TextInput.WordWrap
                            clip: true
                            selectByMouse: true
                            font.pixelSize: 13
                        }
                    }
                    Rectangle {
                        width: labelRestore.implicitWidth + 22
                        height: 34
                        radius: 6
                        color: restoreArea.pressed ? "#7a3b34" : "#a4503f"
                        opacity: root.busy || !root.unlocked ? 0.45 : 1
                        Text {
                            id: labelRestore
                            anchors.centerIn: parent
                            text: root.confirmWipeArmed ? "Click again to confirm wipe" : "Wipe & Restore Test"
                            color: "#f4f7f5"
                            textFormat: Text.PlainText
                        }
                        MouseArea {
                            id: restoreArea
                            anchors.fill: parent
                            enabled: !root.busy && root.unlocked
                            onClicked: {
                                if (!root.confirmWipeArmed) {
                                    root.confirmWipeArmed = true
                                    root.lastNote = "Click again to wipe the synthetic vault and restore it"
                                    return
                                }
                                root.confirmWipeArmed = false
                                var phrase = phraseInput.text
                                phraseInput.text = ""
                                root.actAuthed("wipeAndRestoreTest", [cidInput.text, wrapCidInput.text, phrase], 180000, function (obj) {
                                    root.lastNote = "Restore finished. epoch " + obj.epoch
                                            + ", database bytes " + obj.db_size
                                            + ", files " + obj.files_restored
                                })
                            }
                        }
                    }
                }
            }

            Rectangle {
                width: parent.width
                height: syncCard.height + 28
                radius: 8
                color: "#1b2420"
                Column {
                    id: syncCard
                    x: 14
                    y: 14
                    width: parent.width - 28
                    spacing: 8
                    Text {
                        text: "Phase 3 / 4 Sync & Pairing"
                        color: "#f4f7f5"
                        font.pixelSize: 16
                        font.bold: true
                        textFormat: Text.PlainText
                    }
                    Text {
                        width: parent.width
                        text: "device " + (root.syncDeviceId.length === 0 ? "(locked)" : root.syncDeviceId)
                              + "  epoch " + root.syncEpoch
                              + "  peers " + root.peersActive + " active / " + root.peersRevoked + " revoked"
                              + "  frames " + root.storedFrames
                              + "  purged " + root.purgedIds
                              + "  last pulled seq " + root.lastPulledSeq
                        color: "#d5e2da"
                        wrapMode: Text.WordWrap
                        textFormat: Text.PlainText
                    }
                    Row {
                        spacing: 8
                        Repeater {
                            model: [
                                { label: "Sync Now", method: "syncNow", ms: 120000 },
                                { label: "Reconcile Catch-Up", method: "reconcileNow", ms: 60000 },
                                { label: "Compact Store", method: "compactSyncStore", ms: 60000 }
                            ]
                            delegate: Rectangle {
                                required property var modelData
                                width: syncLabel.implicitWidth + 22
                                height: 34
                                radius: 6
                                color: syncArea.pressed ? "#1f6f4a" : "#2f9e6b"
                                opacity: root.busy || !root.unlocked ? 0.45 : 1
                                Text {
                                    id: syncLabel
                                    anchors.centerIn: parent
                                    text: parent.modelData.label
                                    color: "#f4f7f5"
                                    textFormat: Text.PlainText
                                }
                                MouseArea {
                                    id: syncArea
                                    anchors.fill: parent
                                    enabled: !root.busy && root.unlocked
                                    onClicked: {
                                        var label = parent.modelData.label
                                        root.actAuthed(parent.modelData.method, [], parent.modelData.ms, function (obj) {
                                            root.lastNote = label + " finished"
                                        })
                                    }
                                }
                            }
                        }
                        Rectangle {
                            width: keysLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: keysArea.pressed ? "#1f6f4a" : "#2f9e6b"
                            opacity: root.busy || !root.unlocked ? 0.45 : 1
                            Text {
                                id: keysLabel
                                anchors.centerIn: parent
                                text: "Show Public Keys"
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                id: keysArea
                                anchors.fill: parent
                                enabled: !root.busy && root.unlocked
                                onClicked: root.actAuthed("devicePublicIdentity", [], 20000, function (obj) {
                                    root.publicKeysText = "device_id " + String(obj.device_id || "")
                                            + "\ned25519 " + String(obj.ed25519_pub_hex || "")
                                            + "\nx25519 " + String(obj.x25519_pub_hex || "")
                                    root.lastNote = "Public keys shown"
                                })
                            }
                        }
                    }
                    Text {
                        width: parent.width
                        visible: root.publicKeysText.length > 0
                        text: root.publicKeysText
                        color: "#d5e2da"
                        wrapMode: Text.WrapAnywhere
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: copyKeysLabel.implicitWidth + 22
                        height: 34
                        radius: 6
                        visible: root.publicKeysText.length > 0
                        color: copyKeysArea.pressed ? "#1f6f4a" : "#2f9e6b"
                        Text {
                            id: copyKeysLabel
                            anchors.centerIn: parent
                            text: "Copy Public Keys"
                            color: "#f4f7f5"
                            textFormat: Text.PlainText
                        }
                        MouseArea {
                            id: copyKeysArea
                            anchors.fill: parent
                            onClicked: {
                                root.copyText(root.publicKeysText)
                                root.lastNote = "Public keys copied"
                            }
                        }
                    }

                    Text {
                        text: "Invitee public keys (paste from the other device's Copy Public Keys)"
                        color: "#b7c4bc"
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: parent.width
                        height: 32
                        radius: 4
                        color: "#0e1411"
                        border.color: "#3d4a44"
                        TextInput {
                            id: inviteeInput
                            anchors.fill: parent
                            anchors.margins: 6
                            color: "#f4f7f5"
                            clip: true
                            selectByMouse: true
                            font.pixelSize: 13
                        }
                    }
                    Rectangle {
                        width: labelInvite.implicitWidth + 22
                        height: 34
                        radius: 6
                        color: inviteArea.pressed ? "#1f6f4a" : "#2f9e6b"
                        opacity: root.busy || !root.unlocked ? 0.45 : 1
                        Text {
                            id: labelInvite
                            anchors.centerIn: parent
                            text: "Create KDP2 Invite"
                            color: "#f4f7f5"
                            textFormat: Text.PlainText
                        }
                        MouseArea {
                            id: inviteArea
                            anchors.fill: parent
                            enabled: !root.busy && root.unlocked
                            onClicked: {
                                // The invitee must be on this device's roster too,
                                // or every frame it publishes is refused here.
                                var ed = root.labeledHex(inviteeInput.text, "ed25519", 64)
                                var x = root.labeledHex(inviteeInput.text, "x25519", 64)
                                if (ed.length === 0 || x.length === 0) {
                                    root.lastNote = "Paste both public keys from the other device's Copy Public Keys"
                                    return
                                }
                                root.actAuthed("addTrustedPeer", [ed, x], 30000, function () {
                                    root.actAuthed("createPairingInvite", [x], 30000, function (obj) {
                                        root.inviteOutText = "sender_ed25519 " + String(obj.sender_ed25519_pub_hex || "")
                                                + "\ninvite_hex " + String(obj.invite_hex || "")
                                        root.lastNote = "Device trusted and invite created"
                                    })
                                })
                            }
                        }
                    }
                    Text {
                        width: parent.width
                        visible: root.inviteOutText.length > 0
                        text: root.inviteOutText
                        color: "#d5e2da"
                        wrapMode: Text.WrapAnywhere
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: copyInviteLabel.implicitWidth + 22
                        height: 34
                        radius: 6
                        visible: root.inviteOutText.length > 0
                        color: copyInviteArea.pressed ? "#1f6f4a" : "#2f9e6b"
                        Text {
                            id: copyInviteLabel
                            anchors.centerIn: parent
                            text: "Copy Invite"
                            color: "#f4f7f5"
                            textFormat: Text.PlainText
                        }
                        MouseArea {
                            id: copyInviteArea
                            anchors.fill: parent
                            onClicked: {
                                root.copyText(root.inviteOutText)
                                root.lastNote = "Invite copied. Paste it into Invite on the other device"
                            }
                        }
                    }
                    Text {
                        text: "Sender Ed25519 public key (hex, not needed when the whole invite is pasted below)"
                        color: "#b7c4bc"
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: parent.width
                        height: 32
                        radius: 4
                        color: "#0e1411"
                        border.color: "#3d4a44"
                        TextInput {
                            id: senderInput
                            anchors.fill: parent
                            anchors.margins: 6
                            color: "#f4f7f5"
                            clip: true
                            selectByMouse: true
                            font.pixelSize: 13
                        }
                    }
                    Text {
                        text: "Invite (paste from Copy Invite)"
                        color: "#b7c4bc"
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: parent.width
                        height: 64
                        radius: 4
                        color: "#0e1411"
                        border.color: "#3d4a44"
                        TextInput {
                            id: inviteInput
                            anchors.fill: parent
                            anchors.margins: 6
                            color: "#f4f7f5"
                            wrapMode: TextInput.WordWrap
                            clip: true
                            selectByMouse: true
                            font.pixelSize: 13
                        }
                    }
                    Rectangle {
                        width: labelAccept.implicitWidth + 22
                        height: 34
                        radius: 6
                        color: acceptArea.pressed ? "#1f6f4a" : "#2f9e6b"
                        opacity: root.busy || !root.unlocked ? 0.45 : 1
                        Text {
                            id: labelAccept
                            anchors.centerIn: parent
                            text: "Accept KDP2 Invite"
                            color: "#f4f7f5"
                            textFormat: Text.PlainText
                        }
                        MouseArea {
                            id: acceptArea
                            anchors.fill: parent
                            enabled: !root.busy && root.unlocked
                            onClicked: {
                                // Accept either the pasted "Copy Invite" block or
                                // the two values typed into their own fields.
                                var sender = root.labeledHex(inviteInput.text, "sender_ed25519", 64)
                                var invite = root.labeledHex(inviteInput.text, "invite_hex", 0)
                                if (sender.length === 0) sender = senderInput.text.trim()
                                if (invite.length === 0) invite = inviteInput.text.trim()
                                root.actAuthed("acceptPairingInvite", [sender, invite], 30000, function () {
                                    inviteInput.text = ""
                                    root.lastNote = "Invite accepted"
                                })
                            }
                        }
                    }

                    Text {
                        text: "Epoch rotation"
                        color: "#f4f7f5"
                        font.pixelSize: 14
                        font.bold: true
                        textFormat: Text.PlainText
                    }
                    Text {
                        text: "Recovery phrase"
                        color: "#b7c4bc"
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: parent.width
                        height: 64
                        radius: 4
                        color: "#0e1411"
                        border.color: "#3d4a44"
                        TextInput {
                            id: rotatePhraseInput
                            anchors.fill: parent
                            anchors.margins: 6
                            color: "#f4f7f5"
                            echoMode: TextInput.Password
                            wrapMode: TextInput.WordWrap
                            clip: true
                            selectByMouse: true
                            font.pixelSize: 13
                        }
                    }
                    Text {
                        text: "Revoked peer Ed25519 public key (hex, optional)"
                        color: "#b7c4bc"
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: parent.width
                        height: 32
                        radius: 4
                        color: "#0e1411"
                        border.color: "#3d4a44"
                        TextInput {
                            id: revokedInput
                            anchors.fill: parent
                            anchors.margins: 6
                            color: "#f4f7f5"
                            clip: true
                            selectByMouse: true
                            font.pixelSize: 13
                        }
                    }
                    Rectangle {
                        width: labelRotate.implicitWidth + 22
                        height: 34
                        radius: 6
                        color: rotateArea.pressed ? "#7a3b34" : "#a4503f"
                        opacity: root.busy || !root.unlocked ? 0.45 : 1
                        Text {
                            id: labelRotate
                            anchors.centerIn: parent
                            text: "Rotate Epoch"
                            color: "#f4f7f5"
                            textFormat: Text.PlainText
                        }
                        MouseArea {
                            id: rotateArea
                            anchors.fill: parent
                            enabled: !root.busy && root.unlocked
                            onClicked: {
                                var phrase = rotatePhraseInput.text
                                rotatePhraseInput.text = ""
                                root.actAuthed("rotateEpoch", [phrase, revokedInput.text], 60000, function (obj) {
                                    wrapCidInput.text = String(obj.recovery_wrap_cid || wrapCidInput.text)
                                    root.lastNote = "Epoch rotated to " + obj.epoch
                                })
                            }
                        }
                    }
                }
            }

            Text {
                id: note
                width: parent.width
                text: root.lastNote
                color: "#f4f7f5"
                wrapMode: Text.WordWrap
                textFormat: Text.PlainText
            }
        }
    }

    TextEdit {
        id: clip
        width: 1
        height: 1
        opacity: 0
        visible: false
        textFormat: Text.PlainText
    }

    Timer {
        interval: 2000
        running: true
        repeat: true
        onTriggered: if (!root.busy) root.refresh()
    }

    Component.onCompleted: root.refresh()
}
