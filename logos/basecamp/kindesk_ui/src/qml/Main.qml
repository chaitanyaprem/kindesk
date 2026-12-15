import QtQuick
import QtQml

Item {
    id: root
    anchors.fill: parent

    property int callTimeoutMs: 30000
    property bool busy: false
    property bool refreshBusy: false
    property string lastNote: "Idle"

    readonly property var backend: (typeof logos !== "undefined" && logos !== null
                                    && typeof logos.module === "function")
                                   ? logos.module("kindesk_ui") : null
    property bool backendReady: false
    readonly property string viewInstanceId: Math.floor(Math.random() * 4294967296).toString(16) + "_" + Date.now().toString(16)
    property int nextRequestId: 0
    property var pendingCalls: ({})
    property int sessionGen: 0
    property bool lockBusy: false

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

    property string transportMode: "offline"
    property bool deliveryAvailable: false
    property string storageMode: "local_only"
    property bool storageAvailable: false
    property int storageUploadsOk: 0
    property int storageDownloadsOk: 0
    property int storageUploadsFallback: 0

    property string rotationNotice: ""
    property bool rotationHasWarning: false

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
        if (!root.backendReady || !root.backend || typeof root.backend[method] !== "function") {
            Qt.callLater(function () { done("") })
            return
        }
        var reqId = root.viewInstanceId + "_" + (++root.nextRequestId)
        var ms = timeoutMs || root.callTimeoutMs
        root.pendingCalls[reqId] = { cb: done, deadlineMs: Date.now() + ms + 5000 }
        try {
            root.backend[method].apply(root.backend, [reqId].concat(args || []).concat([ms]))
        } catch (e) {
            delete root.pendingCalls[reqId]
            Qt.callLater(function () { done("") })
        }
    }

    function failPendingCalls() {
        var ids = Object.keys(root.pendingCalls)
        var i
        for (i = 0; i < ids.length; i++) {
            var id = ids[i]
            var entry = root.pendingCalls[id]
            if (!entry) continue
            delete root.pendingCalls[id]
            if (entry.cb) {
                try { entry.cb("") } catch (e) { root.lastNote = "The view could not read the reply" }
            }
        }
    }

    function sweepPendingCalls() {
        var now = Date.now()
        var ids = Object.keys(root.pendingCalls)
        var i
        for (i = 0; i < ids.length; i++) {
            var id = ids[i]
            var entry = root.pendingCalls[id]
            if (entry && now > entry.deadlineMs) {
                delete root.pendingCalls[id]
                if (entry.cb) {
                    try { entry.cb("") } catch (e) { root.lastNote = "The view could not read the reply" }
                }
            }
        }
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
        root.enginePid = obj.pid === undefined ? -1 : (Number(obj.pid) || -1)
        root.engineHost = obj.host ? String(obj.host) : "127.0.0.1"
        root.enginePort = obj.port === undefined ? 8770 : (Number(obj.port) || 0)
        root.healthOk = obj.health_ok === true
        root.lastExit = root.formatExit(obj.last_exit)
    }

    function applyAuth(obj) {
        var wasUnlocked = root.unlocked
        root.initialized = obj.initialized === true
        root.joined = obj.joined === true
        root.unlocked = obj.unlocked === true
        root.lockedOut = obj.locked_out === true
        root.failedAttempts = obj.failed_attempts === undefined ? 0 : (Number(obj.failed_attempts) || 0)
        // Drop secrets only when a session ends. This runs on every 2 s poll,
        // and while the view is locked the passphrase field holds what the
        // user is typing to unlock it.
        if (!root.unlocked && (wasUnlocked || root.sessionToken.length > 0)) {
            root.dropSession()
            if (root.lastNote.indexOf("Lock failed") === 0 || root.lastNote === "Locking session") {
                root.lastNote = "Session locked"
            }
        }
    }

    function applySync(obj) {
        // `device_id` is never read from the unauthenticated sync status: it is
        // only ever fetched through the authenticated devicePublicIdentity.
        root.syncEpoch = obj.active_epoch === undefined ? 0 : (Number(obj.active_epoch) || 0)
        root.peersActive = obj.trusted_peers_active === undefined ? 0 : (Number(obj.trusted_peers_active) || 0)
        root.peersRevoked = obj.trusted_peers_revoked === undefined ? 0 : (Number(obj.trusted_peers_revoked) || 0)
        root.storedFrames = obj.stored_frames === undefined ? 0 : (Number(obj.stored_frames) || 0)
        root.purgedIds = obj.purged_ids === undefined ? 0 : (Number(obj.purged_ids) || 0)
        root.lastPulledSeq = obj.last_pulled_seq === undefined ? 0 : (Number(obj.last_pulled_seq) || 0)
        root.transportMode = obj.transport_mode ? String(obj.transport_mode) : "offline"
        root.deliveryAvailable = obj.delivery_available === true
        root.storageMode = obj.storage_mode ? String(obj.storage_mode) : "local_only"
        root.storageAvailable = obj.storage_available === true
        root.storageUploadsOk = obj.storage_uploads_ok === undefined ? 0 : (Number(obj.storage_uploads_ok) || 0)
        root.storageDownloadsOk = obj.storage_downloads_ok === undefined ? 0 : (Number(obj.storage_downloads_ok) || 0)
        root.storageUploadsFallback = obj.storage_uploads_fallback === undefined ? 0 : (Number(obj.storage_uploads_fallback) || 0)
    }

    // Forgets every secret this view holds. Called on lock, on a controller
    // that reports a locked session, and when the recovery phrase is copied.
    function dropSession() {
        root.sessionGen = root.sessionGen + 1
        root.sessionToken = ""
        root.unlocked = false
        root.oneTimeRecoveryPhrase = ""
        root.publicKeysText = ""
        root.inviteOutText = ""
        root.syncDeviceId = ""
        root.rotationNotice = ""
        root.rotationHasWarning = false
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
        var gen = root.sessionGen
        root.callVia("devicePublicIdentity", [token], function (raw) {
            if (root.lockBusy || root.sessionGen !== gen || root.sessionToken !== token) return
            var obj = root.asObject(raw)
            root.syncDeviceId = obj && obj.ok === true && obj.device_id ? String(obj.device_id) : ""
        }, 20000)
    }

    function refresh() {
        if (!root.backendReady || root.refreshBusy) return
        root.refreshBusy = true
        root.callVia("statusJson", ["{}"], function (raw) {
            try {
                var status = root.asObject(raw)
                if (status && status.ok === true) root.applyStatus(status)
            } catch (e) {
                root.refreshBusy = false
                return
            }
            root.callVia("authStatusJson", ["{}"], function (rawAuth) {
                try {
                    var auth = root.asObject(rawAuth)
                    if (auth && auth.ok === true) root.applyAuth(auth)
                } catch (e) {
                    root.refreshBusy = false
                    return
                }
                root.callVia("syncStatusJson", ["{}"], function (rawSync) {
                    try {
                        var sync = root.asObject(rawSync)
                        if (sync && sync.ok === true) root.applySync(sync)
                    } catch (e) {
                        root.refreshBusy = false
                        return
                    }
                    root.refreshBusy = false
                }, 10000)
            }, 10000)
        }, 10000)
    }

    function act(method, args, timeoutMs, onOk) {
        if (root.busy || root.lockBusy) return
        root.busy = true
        root.lastNote = "Working"
        var gen = root.sessionGen
        root.callVia(method, args, function (raw) {
            root.busy = false
            if (root.sessionGen !== gen) return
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
        if (root.lockBusy) {
            root.lastNote = "Lock in progress"
            return
        }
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

    function openAfterUnlock(gen) {
        if (root.lockBusy || root.sessionGen !== gen || root.sessionToken.length === 0) return
        var launchBrowser = function () {
            if (root.lockBusy || root.sessionGen !== gen || root.sessionToken.length === 0) return
            root.busy = true
            root.lastNote = "Opening KinDesk in browser"
            var token = root.sessionToken
            root.callVia("openKinDeskInBrowser", [token], function (raw) {
                root.busy = false
                if (root.lockBusy || root.sessionGen !== gen) return
                var obj = root.asObject(raw)
                if (!obj || obj.ok !== true) {
                    root.lastNote = obj && obj.error ? String(obj.error) : "Could not open KinDesk in the browser"
                } else {
                    root.lastNote = "Session unlocked and KinDesk opened in browser"
                }
                root.refresh()
            }, 20000)
        }
        if (root.running) {
            launchBrowser()
            return
        }
        root.busy = true
        root.lastNote = "Starting engine"
        var token = root.sessionToken
        root.callVia("startEngine", [token], function (raw) {
            root.busy = false
            if (root.lockBusy || root.sessionGen !== gen) return
            var obj = root.asObject(raw)
            if (!obj || obj.ok !== true) {
                root.lastNote = obj && obj.error ? String(obj.error) : "Could not start the engine"
                root.refresh()
                return
            }
            if (obj.running !== undefined) root.applyStatus(obj)
            launchBrowser()
        }, 30000)
    }

    function submitAuth(method, autoOpen) {
        var passphrase = passphraseInput.text
        passphraseInput.text = ""
        if (passphrase.length === 0) {
            root.lastNote = "Enter a passphrase"
            return
        }
        root.act(method, [passphrase], 120000, function (obj) {
            root.sessionGen = root.sessionGen + 1
            var gen = root.sessionGen
            root.sessionToken = String(obj.session_token || "")
            root.unlocked = root.sessionToken.length > 0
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
            } else if (autoOpen === true && method === "unlockSession") {
                root.openAfterUnlock(gen)
            } else {
                root.lastNote = method === "unlockSession" ? "Session unlocked" : "Household ready"
            }
        })
    }

    function lockSessionNow() {
        if (root.lockBusy || !root.unlocked || !root.backendReady) return
        if (root.sessionToken.length === 0) {
            root.lastNote = "No session token held by this view; refreshing status"
            root.refresh()
            return
        }
        var token = root.sessionToken
        root.sessionGen = root.sessionGen + 1
        root.lockBusy = true
        root.oneTimeRecoveryPhrase = ""
        root.publicKeysText = ""
        root.inviteOutText = ""
        root.confirmWipeArmed = false
        passphraseInput.text = ""
        phraseInput.text = ""
        inviteInput.text = ""
        rotatePhraseInput.text = ""
        root.lastNote = "Locking session"
        root.callVia("lockSession", [token], function (raw) {
            root.lockBusy = false
            var obj = root.asObject(raw)
            if (obj && obj.ok === true) {
                root.dropSession()
                root.lastNote = "Session locked"
            } else if (!root.unlocked && root.sessionToken.length === 0) {
                root.lastNote = "Session locked"
            } else {
                root.lastNote = "Lock failed: " + (obj && obj.error ? String(obj.error) : "kindesk_core did not confirm lock — click Lock Session again")
            }
            root.refresh()
        }, 60000)
    }

    Connections {
        target: (typeof logos !== "undefined" ? logos : null)
        function onViewModuleReadyChanged(moduleName, isReady) {
            if (moduleName !== "kindesk_ui") return
            root.backendReady = isReady === true && root.backend !== null
            if (root.backendReady) {
                root.refresh()
            } else {
                root.failPendingCalls()
            }
        }
    }

    Connections {
        target: root.backend
        function onCallFinished(requestId, jsonReply) {
            var entry = root.pendingCalls[requestId]
            if (!entry) return
            delete root.pendingCalls[requestId]
            if (entry.cb) {
                try { entry.cb(jsonReply === undefined || jsonReply === null ? "" : jsonReply) } catch (e) { root.lastNote = "The view could not read the reply" }
            }
        }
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
                text: "Household vault console: unlock your session, launch KinDesk in your browser, manage encrypted backups, pair devices, and monitor Logos sync. Vault medical records never appear on this screen."
                color: "#b7c4bc"
                wrapMode: Text.WordWrap
                textFormat: Text.PlainText
            }
            Text {
                width: parent.width
                visible: !root.backendReady
                text: "Connecting to kindesk_ui_backend..."
                color: "#e0b15a"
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
                            width: unlockOpenLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: unlockOpenArea.pressed ? "#1f6f4a" : "#2f9e6b"
                            opacity: (!root.backendReady || root.busy || root.lockBusy || !root.initialized || root.unlocked) ? 0.45 : 1
                            Text {
                                id: unlockOpenLabel
                                anchors.centerIn: parent
                                text: "Unlock & Open"
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                id: unlockOpenArea
                                anchors.fill: parent
                                enabled: root.backendReady && !root.busy && !root.lockBusy && root.initialized && !root.unlocked
                                onClicked: root.submitAuth("unlockSession", true)
                            }
                        }
                        Rectangle {
                            width: unlockLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: unlockArea.pressed ? "#1f6f4a" : "#2f9e6b"
                            opacity: !root.backendReady || root.busy || root.lockBusy || !root.initialized || root.unlocked ? 0.45 : 1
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
                                enabled: root.backendReady && !root.busy && !root.lockBusy && root.initialized && !root.unlocked
                                onClicked: root.submitAuth("unlockSession")
                            }
                        }
                        Rectangle {
                            width: lockLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: lockArea.pressed ? "#7a3b34" : "#a4503f"
                            opacity: (!root.backendReady || !root.unlocked || root.lockBusy) ? 0.45 : 1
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
                                enabled: root.backendReady && root.unlocked && !root.lockBusy
                                onClicked: root.lockSessionNow()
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
                                opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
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
                                    enabled: !root.busy && !root.lockBusy && root.unlocked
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
                        opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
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
                            enabled: !root.busy && !root.lockBusy && root.unlocked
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
                        opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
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
                            enabled: !root.busy && !root.lockBusy && root.unlocked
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
                    Text {
                        width: parent.width
                        text: "transport " + root.transportMode
                              + " (delivery " + (root.deliveryAvailable ? "online" : "offline") + ")"
                              + "  storage " + root.storageMode
                              + " (" + (root.storageAvailable ? "online" : "offline")
                              + ", " + root.storageUploadsOk + " up / "
                              + root.storageDownloadsOk + " down / "
                              + root.storageUploadsFallback + " local fallback)"
                        color: "#d5e2da"
                        wrapMode: Text.WordWrap
                        textFormat: Text.PlainText
                    }
                    Text {
                        width: parent.width
                        visible: root.storageUploadsFallback > 0
                        text: "Some encrypted blobs fell back to local-only storage while Logos Storage was offline. Create a fresh backup once Storage is online so another device can restore."
                        color: "#e0b15a"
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
                                opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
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
                                    enabled: !root.busy && !root.lockBusy && root.unlocked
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
                            opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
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
                                enabled: !root.busy && !root.lockBusy && root.unlocked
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
                        opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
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
                            enabled: !root.busy && !root.lockBusy && root.unlocked
                            onClicked: {
                                // The invitee must be on this device's roster too,
                                // or every frame it publishes is refused here.
                                var ed = root.labeledHex(inviteeInput.text, "ed25519", 64)
                                var x = root.labeledHex(inviteeInput.text, "x25519", 64)
                                if (ed.length === 0 || x.length === 0) {
                                    root.lastNote = "Paste both public keys from the other device's Copy Public Keys"
                                    return
                                }
                                var gen = root.sessionGen
                                root.actAuthed("addTrustedPeer", [ed, x], 30000, function () {
                                    if (root.lockBusy || root.sessionGen !== gen) return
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
                        opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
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
                            enabled: !root.busy && !root.lockBusy && root.unlocked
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
                        opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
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
                            enabled: !root.busy && !root.lockBusy && root.unlocked
                            onClicked: {
                                var phrase = rotatePhraseInput.text
                                rotatePhraseInput.text = ""
                                root.actAuthed("rotateEpoch", [phrase, revokedInput.text], 60000, function (obj) {
                                    wrapCidInput.text = String(obj.recovery_wrap_cid || wrapCidInput.text)
                                    var pushed = obj.peers_pushed === undefined ? 0 : obj.peers_pushed
                                    var pending = obj.peers_pending === undefined ? 0 : obj.peers_pending
                                    var failed = obj.peers_failed === undefined ? 0 : obj.peers_failed
                                    root.lastNote = "Epoch rotated to " + obj.epoch + " (pushed " + pushed + ", pending " + pending + ", failed " + failed + ")"
                                    if (failed > 0) {
                                        root.rotationHasWarning = true
                                        root.rotationNotice = "Epoch " + obj.epoch + ": pushed to " + pushed + " peer(s), pending " + pending + ", failed " + failed + ". Re-pair failed peers using Create KDP2 Invite -> Accept KDP2 Invite."
                                    } else if (pending > 0) {
                                        root.rotationHasWarning = false
                                        root.rotationNotice = "Epoch " + obj.epoch + ": pushed to " + pushed + " peer(s); " + pending + " offline peer(s) queued for automatic catch-up on Reconcile (or re-pair via KDP2 Invite)."
                                    } else {
                                        root.rotationHasWarning = false
                                        root.rotationNotice = "Epoch " + obj.epoch + ": encrypted key update pushed to " + pushed + " active peer(s)."
                                    }
                                })
                            }
                        }
                    }
                    Text {
                        width: parent.width
                        visible: root.rotationNotice.length > 0
                        text: root.rotationNotice
                        color: root.rotationHasWarning ? "#e0b15a" : "#d5e2da"
                        wrapMode: Text.WordWrap
                        textFormat: Text.PlainText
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
        onTriggered: {
            root.sweepPendingCalls()
            if (!root.busy) root.refresh()
        }
    }

    Component.onCompleted: {
        root.backendReady = root.backend !== null
                && typeof logos !== "undefined" && logos !== null
                && typeof logos.isViewModuleReady === "function"
                && logos.isViewModuleReady("kindesk_ui")
        if (root.backendReady) root.refresh()
    }
}
