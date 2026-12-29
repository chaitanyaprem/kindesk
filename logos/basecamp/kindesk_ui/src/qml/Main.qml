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
    property string activeBearer: "offline"
    property var loamBearers: []
    property bool deliveryAvailable: false
    property string storageMode: "local_only"
    property bool storageAvailable: false
    property int storageUploadsOk: 0
    property int storageDownloadsOk: 0
    property int storageUploadsFallback: 0

    // Background auto-sync (spec A2). PHI-free status only.
    property bool autoSync: false
    property string autoSyncOutcome: "locked"
    property int lastSyncAgeMs: -1
    property int filesWaiting: 0
    property int filesHeldBack: 0
    property bool filesNoSpace: false
    property int lanPeers: 0
    property int lastCatchupAgeMs: -1

    property string rotationNotice: ""
    property bool rotationHasWarning: false

    // The wipe-and-restore button needs a second click: one stray click must
    // never destroy the synthetic vault.
    property bool confirmWipeArmed: false

    // Collapsible UI-only sections for infrequent / advanced forms.
    property bool showPairing: false
    property bool showRotation: false
    property bool showRestore: false
    property string latestBackupManifestCid: ""
    property string latestBackupWrapCid: ""
    // Spec A3: the latest-backup pointer advertised by every paired device.
    property bool latestBackupAvailable: false
    property int latestBackupEpoch: 0
    // Not an int: milliseconds overflow 32 bits after about 25 days.
    property double latestBackupAgeMs: -1
    property bool latestBackupFromThisDevice: false
    // One authenticated fetch per new latest backup, so the 2 s
    // unauthenticated status poll never turns into an authenticated poll.
    property bool latestBackupFetched: false
    property bool restoreInFlight: false
    property bool restoreRetryable: false
    property string restoreRetryMessage: ""
    property bool restoreFromFileMode: true
    property string backupSavedPath: ""
    property bool saveNeedsPhrase: false

    property string publicKeysText: ""
    property string inviteOutText: ""

    // Spec A4: one-step pairing. The code and SAS are only ever read from the
    // session-authenticated pairingStatus call, never from shared status.
    property bool showManualPairing: false
    property bool pairingActive: false
    property string pairingRole: "none"
    property string pairingState: "none"
    property string pairingSas: ""
    property string pairingCode: ""
    property int pairingExpiresS: 0
    property string pairingPeerId: ""
    property string pairingMessage: ""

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
        root.activeBearer = obj.active_bearer ? String(obj.active_bearer) : "offline"
        root.loamBearers = Array.isArray(obj.loam_bearers) ? obj.loam_bearers : []
        root.deliveryAvailable = obj.delivery_available === true
        root.storageMode = obj.storage_mode ? String(obj.storage_mode) : "local_only"
        root.storageAvailable = obj.storage_available === true
        root.storageUploadsOk = obj.storage_uploads_ok === undefined ? 0 : (Number(obj.storage_uploads_ok) || 0)
        root.storageDownloadsOk = obj.storage_downloads_ok === undefined ? 0 : (Number(obj.storage_downloads_ok) || 0)
        root.storageUploadsFallback = obj.storage_uploads_fallback === undefined ? 0 : (Number(obj.storage_uploads_fallback) || 0)
        root.autoSync = obj.auto_sync === true
        root.autoSyncOutcome = obj.auto_sync_last_outcome ? String(obj.auto_sync_last_outcome) : "locked"
        root.lastSyncAgeMs = obj.last_sync_age_ms === undefined ? -1 : Number(obj.last_sync_age_ms)
        // Report and scan files: the host leaves this out on older cores.
        var files = obj.files || ({})
        root.filesHeldBack = Number(files.files_held_back) || 0
        root.filesWaiting = Math.max(0, (Number(files.files_missing) || 0) - root.filesHeldBack)
        root.filesNoSpace = files.no_space === true
        root.lanPeers = Number(files.lan_peers) || 0
        root.lastCatchupAgeMs = obj.last_catchup_age_ms === undefined ? -1 : Number(obj.last_catchup_age_ms)
        var wasLatestBackupAvailable = root.latestBackupAvailable
        var previousBackupAgeMs = root.latestBackupAgeMs
        root.latestBackupAvailable = obj.latest_backup_available === true
        root.latestBackupEpoch = obj.latest_backup_epoch === undefined ? 0 : (Number(obj.latest_backup_epoch) || 0)
        root.latestBackupAgeMs = obj.latest_backup_age_ms === undefined ? -1 : Number(obj.latest_backup_age_ms)
        if (!root.latestBackupAvailable) {
            root.latestBackupFetched = false
        } else if (!wasLatestBackupAvailable || !root.latestBackupFetched
                   || root.latestBackupAgeMs < previousBackupAgeMs - 1000) {
            // A backup only gets older, so a smaller age means a newer backup.
            // The second of slack covers replies that arrive out of order.
            root.latestBackupFetched = true
            root.refreshLatestBackup()
        }
    }

    // Compact, human-friendly age for the auto-sync status line.
    function formatAge(ms) {
        if (ms < 1000) return "just now"
        var s = Math.floor(ms / 1000)
        if (s < 60) return s + " s ago"
        var m = Math.floor(s / 60)
        if (m < 60) return m + " min ago"
        return Math.floor(m / 60) + " h ago"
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
        root.latestBackupManifestCid = ""
        root.latestBackupWrapCid = ""
        root.latestBackupAvailable = false
        root.latestBackupEpoch = 0
        root.latestBackupAgeMs = -1
        root.latestBackupFromThisDevice = false
        root.latestBackupFetched = false
        root.restoreInFlight = false
        root.restoreRetryable = false
        root.restoreRetryMessage = ""
        root.backupSavedPath = ""
        root.saveNeedsPhrase = false
        savePhraseInput.text = ""
        root.resetPairingState()
        passphraseInput.text = ""
        phraseInput.text = ""
        filePathInput.text = ""
        inviteInput.text = ""
        rotatePhraseInput.text = ""
    }

    // ---------------- Spec A4: one-step pairing ----------------

    function stopPairingPoll() {
        root.pairingActive = false
        pairingTimer.stop()
    }

    function resetPairingState() {
        root.pairingRole = "none"
        root.pairingState = "none"
        root.pairingSas = ""
        root.pairingCode = ""
        root.pairingExpiresS = 0
        root.pairingPeerId = ""
        root.pairingMessage = ""
        root.stopPairingPoll()
    }

    function applyPairing(obj) {
        var wasDone = root.pairingState === "done"
        root.pairingRole = obj.role ? String(obj.role) : "none"
        root.pairingState = obj.state ? String(obj.state) : "none"
        // A freshly joined device only syncs once its engine runs, so start it
        // the moment pairing completes instead of waiting for a manual click.
        if (!wasDone && root.pairingRole === "joiner" && root.pairingState === "done" && !root.running) {
            var gen = root.sessionGen
            root.callVia("startEngine", [root.sessionToken], function (raw) {
                if (root.lockBusy || root.sessionGen !== gen) return
                var started = root.asObject(raw)
                if (started && started.ok === true && started.running !== undefined) root.applyStatus(started)
                root.refresh()
            }, 30000)
        }
        root.pairingSas = obj.sas ? String(obj.sas) : ""
        // The code is spent as soon as a device answers it.
        if (root.pairingState !== "waiting_for_joiner") root.pairingCode = ""
        if (obj.code !== undefined && String(obj.code).length > 0) root.pairingCode = String(obj.code)
        if (obj.expires_in_s !== undefined) root.pairingExpiresS = Number(obj.expires_in_s) || 0
        if (obj.peer_device_id !== undefined) root.pairingPeerId = String(obj.peer_device_id)
        root.pairingMessage = obj.message ? String(obj.message) : ""
        if (root.pairingState === "done" || root.pairingState === "failed" || root.pairingState === "none") {
            root.stopPairingPoll()
        }
    }

    function pollPairing() {
        if (root.sessionToken.length === 0) {
            root.stopPairingPoll()
            return
        }
        var token = root.sessionToken
        var gen = root.sessionGen
        root.callVia("pairingStatus", [token], function (raw) {
            if (root.lockBusy || root.sessionGen !== gen || root.sessionToken !== token) return
            var obj = root.asObject(raw)
            if (!obj || obj.ok !== true) {
                root.stopPairingPoll()
                return
            }
            root.applyPairing(obj)
        }, 5000)
    }

    function beginAddDevice() {
        if (root.lockBusy || root.busy) return
        if (root.sessionToken.length === 0) { root.lastNote = "Unlock the session first"; return }
        root.resetPairingState()
        var gen = root.sessionGen
        root.actAuthed("startPairingHost", [], 20000, function (obj) {
            if (root.lockBusy || root.sessionGen !== gen) return
            root.pairingCode = String(obj.code || "")
            root.pairingExpiresS = Number(obj.expires_in_s) || 0
            root.pairingRole = "host"
            root.pairingState = "waiting_for_joiner"
            root.pairingActive = true
            pairingTimer.start()
            root.lastNote = "Type this code on the new device"
        })
    }

    function beginJoinWithCode() {
        if (root.lockBusy || root.busy) return
        if (root.sessionToken.length === 0) { root.lastNote = "Unlock the session first"; return }
        var text = joinCodeInput.text.trim()
        if (text.length === 0) { root.lastNote = "Enter the code from the other device"; return }
        joinCodeInput.text = ""
        root.resetPairingState()
        var gen = root.sessionGen
        root.actAuthed("joinPairingByCode", [text], 20000, function () {
            if (root.lockBusy || root.sessionGen !== gen) return
            root.pairingRole = "joiner"
            root.pairingState = "sent_hello"
            root.pairingActive = true
            pairingTimer.start()
            root.lastNote = "Looking for the other device"
        })
    }

    function confirmPairingNow(match) {
        if (root.lockBusy || root.busy) return
        if (root.sessionToken.length === 0) return
        var gen = root.sessionGen
        root.actAuthed("confirmPairingSas", [match ? "true" : "false"], 20000, function () {
            if (root.lockBusy || root.sessionGen !== gen) return
            root.lastNote = match ? "Confirmed" : "Cancelled: the numbers did not match"
            if (!pairingTimer.running) pairingTimer.start()
        })
    }

    function cancelPairingNow() {
        if (root.lockBusy || root.busy) return
        if (root.sessionToken.length === 0) { root.resetPairingState(); return }
        var gen = root.sessionGen
        var note = root.pairingState === "done" ? "Device paired"
                : (root.pairingState === "failed" ? "Ready to pair again" : "Pairing cancelled")
        root.actAuthed("cancelPairing", [], 20000, function () {
            if (root.lockBusy || root.sessionGen !== gen) return
            root.resetPairingState()
            root.lastNote = note
        })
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

    // Fetches the authenticated latest-backup pointer when a backup becomes
    // available and when a newer one replaces it. It never runs on a timer, so
    // the 2 s unauthenticated status poll stays unauthenticated. Carries no
    // secret; the phrase is still typed by the user at restore time.
    function refreshLatestBackup() {
        if (root.sessionToken.length === 0) return
        var token = root.sessionToken
        var gen = root.sessionGen
        root.callVia("latestBackupJson", [token], function (raw) {
            if (root.lockBusy || root.sessionGen !== gen || root.sessionToken !== token) return
            var obj = root.asObject(raw)
            if (!obj || obj.ok !== true || obj.available !== true) return
            if (obj.epoch !== undefined) root.latestBackupEpoch = Number(obj.epoch) || 0
            if (obj.age_ms !== undefined) root.latestBackupAgeMs = Number(obj.age_ms)
            root.latestBackupFromThisDevice = obj.from_this_device === true
            root.latestBackupManifestCid = String(obj.manifest_cid || "")
            root.latestBackupWrapCid = String(obj.recovery_wrap_cid || "")
        }, 20000)
    }

    // Restores from the fields, showing the friendly retry guidance both for a
    // structured `retryable:true` reply and for a null/undefined reply (the
    // UI-side remote-call timeout).
    function restoreNow() {
        if (root.lockBusy || root.busy) return
        if (root.sessionToken.length === 0) {
            root.lastNote = "Unlock the session first"
            return
        }
        if (root.restoreFromFileMode) {
            var filePath = filePathInput.text.trim()
            if (filePath.length === 0) {
                root.lastNote = "Choose a backup file first"
                return
            }
            var filePhrase = phraseInput.text
            phraseInput.text = ""
            var fileToken = root.sessionToken
            var fileGen = root.sessionGen
            root.restoreInFlight = true
            root.restoreRetryable = false
            root.restoreRetryMessage = ""
            root.busy = true
            root.lastNote = "Restoring from backup file\u2026"
            root.callVia("restoreFromFile", [fileToken, filePath, filePhrase], function (raw) {
                root.restoreInFlight = false
                root.busy = false
                if (root.lockBusy || root.sessionGen !== fileGen) return
                var obj = root.asObject(raw)
                if (obj && obj.ok === true) {
                    root.restoreRetryable = false
                    root.lastNote = "Restore finished. epoch " + obj.epoch
                            + ", database bytes " + obj.db_size
                            + ", files " + obj.files_restored
                    root.refresh()
                    return
                }
                root.lastNote = obj && obj.error ? String(obj.error) : "Restore failed"
                root.refresh()
            }, 1800000)
            return
        }
        var phrase = phraseInput.text
        phraseInput.text = ""
        var token = root.sessionToken
        var gen = root.sessionGen
        root.restoreInFlight = true
        root.restoreRetryable = false
        root.restoreRetryMessage = ""
        root.busy = true
        root.lastNote = "Downloading encrypted backup from Logos Storage\u2026"
        root.callVia("wipeAndRestoreTest", [token, cidInput.text, wrapCidInput.text, phrase], function (raw) {
            root.restoreInFlight = false
            root.busy = false
            if (root.lockBusy || root.sessionGen !== gen) return
            var obj = root.asObject(raw)
            if (obj && obj.ok === true) {
                root.restoreRetryable = false
                root.lastNote = "Restore finished. epoch " + obj.epoch
                        + ", database bytes " + obj.db_size
                        + ", files " + obj.files_restored
                root.refresh()
                return
            }
            if ((obj && obj.retryable === true) || !obj) {
                root.restoreRetryable = true
                root.restoreRetryMessage = obj && obj.error
                        ? String(obj.error)
                        : "The backup is still propagating on Logos Storage \u2014 try again in about 15 seconds."
                root.lastNote = root.restoreRetryMessage
                root.refresh()
                return
            }
            root.lastNote = obj && obj.error ? String(obj.error) : "Restore failed"
            root.refresh()
        }, 180000)
    }

    // Saves one encrypted file. A paired device may not hold the recovery key, and
    // then asks for the phrase once.
    function saveBackupFile() {
        if (root.busy || root.lockBusy) return
        if (!root.sessionToken) {
            root.lastNote = "Unlock the session first"
            return
        }
        if (root.saveNeedsPhrase && savePhraseInput.text.trim().length === 0) {
            root.lastNote = "Enter your 24-word recovery phrase first"
            return
        }
        var phrase = root.saveNeedsPhrase ? savePhraseInput.text : ""
        savePhraseInput.text = ""
        var gen = root.sessionGen
        root.busy = true
        root.lastNote = "Saving backup file\u2026"
        root.callVia("saveBackupFile", [root.sessionToken, "", phrase], function (raw) {
            root.busy = false
            if (root.lockBusy || root.sessionGen !== gen) return
            var obj = root.asObject(raw)
            if (obj && obj.ok === true) {
                root.saveNeedsPhrase = false
                root.backupSavedPath = String(obj.path || "")
                root.lastNote = "Backup file saved"
            } else {
                if (obj && obj.needs_phrase === true) root.saveNeedsPhrase = true
                root.lastNote = obj && obj.error ? String(obj.error) : "Saving the backup file failed"
            }
            root.refresh()
        }, 1800000)
    }

    function fileUrlToPath(url) {
        var text = String(url || "")
        if (text.indexOf("file://") === 0) {
            text = text.substring(7)
            if (text.indexOf("localhost/") === 0) text = text.substring(9)
            try { text = decodeURIComponent(text) } catch (e) { }
        }
        return text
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
            if (method === "prepareJoinerIdentity") {
                root.showPairing = true
            }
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
        savePhraseInput.text = ""
        filePathInput.text = ""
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
                root.lastNote = "Lock failed: " + (obj && obj.error ? String(obj.error) : "kindesk_core did not confirm lock — click Lock Vault again")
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

    // Spec A4: poll pairingStatus once a second while a session is active.
    Timer {
        id: pairingTimer
        interval: 1000
        repeat: true
        running: false
        onTriggered: root.pollPairing()
    }

    Rectangle {
        anchors.fill: parent
        color: "#121816"
    }

    Flickable {
        anchors.top: parent.top
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: statusBar.top
        anchors.margins: 20
        anchors.bottomMargin: 10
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
                text: "Household vault console — unlock your vault, open KinDesk in your browser, sync across devices, and manage encrypted backups. Medical records never appear on this screen."
                color: "#b7c4bc"
                wrapMode: Text.WordWrap
                textFormat: Text.PlainText
            }
            Text {
                width: parent.width
                visible: !root.backendReady
                text: "Connecting to KinDesk background service..."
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
                        text: "Household Vault"
                        color: "#f4f7f5"
                        font.pixelSize: 16
                        font.bold: true
                        textFormat: Text.PlainText
                    }
                    Row {
                        width: parent.width
                        spacing: 8
                        Rectangle {
                            width: 10
                            height: 10
                            radius: 5
                            anchors.verticalCenter: parent.verticalCenter
                            color: root.lockedOut ? "#e05a5a" : (root.unlocked ? "#3ddc97" : "#6d7a74")
                        }
                        Text {
                            width: parent.width - 18
                            text: root.lockedOut
                                  ? "Locked out (" + root.failedAttempts + " failed attempts) — wait 5 minutes before retrying"
                                  : (!root.initialized
                                     ? "Not set up yet — create a new household or join an existing one"
                                     : (root.unlocked
                                        ? "Unlocked" + (root.joined ? " · Household active" : " · Waiting to accept device invite")
                                        : "Locked" + (root.failedAttempts > 0 ? " · " + root.failedAttempts + " failed attempt" + (root.failedAttempts === 1 ? "" : "s") : "")))
                            color: "#d5e2da"
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                    }
                    Text {
                        text: root.initialized ? "Passphrase" : "Passphrase (at least 8 characters)"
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
                            onAccepted: {
                                if (root.backendReady && !root.busy && !root.lockBusy && root.initialized && !root.unlocked) {
                                    root.submitAuth("unlockSession", true)
                                }
                            }
                        }
                    }
                    Row {
                        spacing: 8
                        visible: !root.initialized
                        Rectangle {
                            width: initLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: initArea.pressed ? "#1f6f4a" : "#2f9e6b"
                            opacity: !root.backendReady || root.busy || root.lockBusy ? 0.45 : 1
                            Text {
                                id: initLabel
                                anchors.centerIn: parent
                                text: "Create Household"
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                id: initArea
                                anchors.fill: parent
                                enabled: root.backendReady && !root.busy && !root.lockBusy && !root.initialized
                                onClicked: root.submitAuth("initializeHousehold")
                            }
                        }
                        Rectangle {
                            width: joinLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: joinArea.pressed ? "#1f6f4a" : "#244235"
                            opacity: !root.backendReady || root.busy || root.lockBusy ? 0.45 : 1
                            Text {
                                id: joinLabel
                                anchors.centerIn: parent
                                text: "Join Existing Household"
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                id: joinArea
                                anchors.fill: parent
                                enabled: root.backendReady && !root.busy && !root.lockBusy && !root.initialized
                                onClicked: root.submitAuth("prepareJoinerIdentity")
                            }
                        }
                    }
                    Row {
                        spacing: 8
                        visible: root.initialized
                        Rectangle {
                            width: unlockOpenLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: unlockOpenArea.pressed ? "#1f6f4a" : "#2f9e6b"
                            opacity: (!root.backendReady || root.busy || root.lockBusy || root.unlocked) ? 0.45 : 1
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
                            color: unlockArea.pressed ? "#1f6f4a" : "#244235"
                            opacity: (!root.backendReady || root.busy || root.lockBusy || root.unlocked) ? 0.45 : 1
                            Text {
                                id: unlockLabel
                                anchors.centerIn: parent
                                text: "Unlock Only"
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
                                text: "Lock Vault"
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
                height: localAppCard.height + 28
                radius: 8
                color: "#1b2420"
                Column {
                    id: localAppCard
                    x: 14
                    y: 14
                    width: parent.width - 28
                    spacing: 8
                    Text {
                        text: "Local App"
                        color: "#f4f7f5"
                        font.pixelSize: 16
                        font.bold: true
                        textFormat: Text.PlainText
                    }
                    Row {
                        width: parent.width
                        spacing: 8
                        Rectangle {
                            width: 10
                            height: 10
                            radius: 5
                            anchors.verticalCenter: parent.verticalCenter
                            color: root.running && root.healthOk ? "#3ddc97" : (root.running ? "#e0b15a" : "#6d7a74")
                        }
                        Text {
                            width: parent.width - 18
                            text: root.running && root.healthOk
                                  ? "Running · http://" + root.engineHost + ":" + root.enginePort + " · Ready (PID " + root.enginePid + ")"
                                  : (root.running
                                     ? "Starting · http://" + root.engineHost + ":" + root.enginePort + " (PID " + root.enginePid + ")"
                                     : "Stopped" + (root.lastExit !== "none" && root.lastExit.length > 0 ? " · Last exit: " + root.lastExit : ""))
                            color: "#d5e2da"
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                    }
                    Row {
                        spacing: 8
                        Repeater {
                            model: [
                                { label: "Open KinDesk in Browser", method: "openKinDeskInBrowser", ms: 20000, primary: true },
                                { label: "Start Engine", method: "startEngine", ms: 30000, primary: false },
                                { label: "Stop Engine", method: "stopEngine", ms: 20000, primary: false }
                            ]
                            delegate: Rectangle {
                                required property var modelData
                                width: labelText.implicitWidth + 22
                                height: 34
                                radius: 6
                                color: area.pressed ? "#1f6f4a" : (modelData.primary ? "#2f9e6b" : "#244235")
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
                        text: "Sync & Devices"
                        color: "#f4f7f5"
                        font.pixelSize: 16
                        font.bold: true
                        textFormat: Text.PlainText
                    }
                    Text {
                        width: parent.width
                        text: "Epoch " + root.syncEpoch
                              + " · " + root.peersActive + " active device" + (root.peersActive === 1 ? "" : "s")
                              + (root.peersRevoked > 0 ? " (" + root.peersRevoked + " revoked)" : "")
                              + " · " + root.storedFrames + " synced frame" + (root.storedFrames === 1 ? "" : "s")
                              + (root.syncDeviceId.length > 0 ? " · Device " + root.syncDeviceId : " · Vault locked")
                        color: "#d5e2da"
                        wrapMode: Text.WordWrap
                        textFormat: Text.PlainText
                    }
                    Text {
                        width: parent.width
                        text: "Transport: " + (root.activeBearer === "loam_core"
                              ? ("Loam" + (root.loamBearers.length > 0 ? " (" + root.loamBearers.join(", ") + ")" : ""))
                              : (root.deliveryAvailable ? "Logos Delivery (online)" : root.transportMode + " (Delivery offline)"))
                              + "  ·  Storage: " + (root.storageAvailable ? "Logos Storage (online" : root.storageMode + " (offline")
                              + ", " + root.storageUploadsOk + " up / "
                              + root.storageDownloadsOk + " down / "
                              + root.storageUploadsFallback + " local fallback)"
                        color: "#d5e2da"
                        wrapMode: Text.WordWrap
                        textFormat: Text.PlainText
                    }
                    Text {
                        width: parent.width
                        text: root.autoSyncOutcome === "locked"
                              ? "Auto-sync paused (locked)"
                              : root.autoSyncOutcome === "engine_stopped"
                              ? "Auto-sync waiting (engine stopped)"
                              : (root.autoSync
                                 ? ("Auto-sync on"
                                    + (root.lastSyncAgeMs >= 0
                                       ? " · last synced " + root.formatAge(root.lastSyncAgeMs)
                                       : " · waiting for first pass"))
                                 : "Auto-sync unavailable")
                        color: "#93a89c"
                        font.pixelSize: 12
                        wrapMode: Text.WordWrap
                        textFormat: Text.PlainText
                    }
                    Text {
                        objectName: "filesStatus"
                        width: parent.width
                        visible: root.filesWaiting > 0 || root.filesHeldBack > 0 || root.filesNoSpace
                        text: root.filesNoSpace
                              ? "Files: not enough free disk space to fetch report files"
                              : (root.filesWaiting > 0
                                 ? "Files: " + root.filesWaiting + " waiting"
                                   + (root.lanPeers === 0 ? " for another device on this network" : "")
                                 : "")
                                + (root.filesHeldBack > 0
                                   ? (root.filesWaiting > 0 ? " · " : "Files: ")
                                     + root.filesHeldBack + " in large scans (open the scan to download)"
                                   : "")
                        color: root.filesNoSpace ? "#e0b15a" : "#93a89c"
                        font.pixelSize: 12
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
                    }
                    Text {
                        width: parent.width
                        visible: root.rotationNotice.length > 0
                        text: root.rotationNotice
                        color: root.rotationHasWarning ? "#e0b15a" : "#d5e2da"
                        wrapMode: Text.WordWrap
                        textFormat: Text.PlainText
                    }

                    Rectangle {
                        width: parent.width
                        height: pairToggle.implicitHeight + 10
                        color: "transparent"
                        Text {
                            id: pairToggle
                            anchors.verticalCenter: parent.verticalCenter
                            text: (root.showPairing ? "− " : "+ ") + "Add Device"
                            color: "#f4f7f5"
                            font.pixelSize: 14
                            font.bold: true
                            textFormat: Text.PlainText
                        }
                        MouseArea {
                            anchors.fill: parent
                            onClicked: {
                                if (root.showPairing) inviteInput.text = ""
                                root.showPairing = !root.showPairing
                            }
                        }
                    }
                    Column {
                        visible: root.showPairing
                        width: parent.width
                        spacing: 8

                        // -------- Spec A4: one-step pairing --------
                        Text {
                            width: parent.width
                            visible: root.joined
                            text: "Type this code on the new device. Both screens should show the same number."
                            color: "#b7c4bc"
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                        Rectangle {
                            width: addDeviceLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            visible: root.joined && !root.pairingActive
                            opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
                            color: addDeviceArea.pressed ? "#1f6f4a" : "#2f9e6b"
                            Text {
                                id: addDeviceLabel
                                anchors.centerIn: parent
                                text: "Add Device"
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                id: addDeviceArea
                                anchors.fill: parent
                                enabled: !root.busy && !root.lockBusy && root.unlocked
                                onClicked: root.beginAddDevice()
                            }
                        }
                        Text {
                            width: parent.width
                            visible: root.pairingRole === "host" && root.pairingCode.length > 0
                            text: root.pairingCode
                            color: "#f4f7f5"
                            font.pixelSize: 26
                            font.bold: true
                            textFormat: Text.PlainText
                        }
                        Text {
                            width: parent.width
                            visible: root.pairingRole === "host" && root.pairingCode.length > 0
                            text: "Valid for " + root.pairingExpiresS + " s, single use"
                            color: "#b7c4bc"
                            textFormat: Text.PlainText
                        }

                        Text {
                            width: parent.width
                            visible: !root.joined
                            text: "Type the code shown on the other device."
                            color: "#b7c4bc"
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                        Rectangle {
                            width: parent.width
                            height: 32
                            radius: 4
                            visible: !root.joined && !root.pairingActive
                            color: "#0e1411"
                            border.color: "#3d4a44"
                            TextInput {
                                id: joinCodeInput
                                anchors.fill: parent
                                anchors.margins: 6
                                color: "#f4f7f5"
                                clip: true
                                selectByMouse: true
                                font.pixelSize: 15
                            }
                        }
                        Rectangle {
                            width: joinCodeLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            visible: !root.joined && !root.pairingActive
                            color: joinCodeArea.pressed ? "#1f6f4a" : "#2f9e6b"
                            opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
                            Text {
                                id: joinCodeLabel
                                anchors.centerIn: parent
                                text: "Join"
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                id: joinCodeArea
                                anchors.fill: parent
                                enabled: !root.busy && !root.lockBusy && root.unlocked
                                onClicked: root.beginJoinWithCode()
                            }
                        }

                        Text {
                            width: parent.width
                            visible: root.pairingState === "sas_shown"
                            text: "Do the numbers match on both devices?"
                            color: "#f4f7f5"
                            font.bold: true
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                        Text {
                            width: parent.width
                            visible: root.pairingSas.length > 0 && root.pairingState !== "done"
                            text: root.pairingSas
                            color: "#f4f7f5"
                            font.pixelSize: 34
                            font.bold: true
                            textFormat: Text.PlainText
                        }
                        Row {
                            spacing: 8
                            visible: root.pairingState === "sas_shown"
                            Rectangle {
                                width: yesLabel.implicitWidth + 22
                                height: 34
                                radius: 6
                                color: yesArea.pressed ? "#1f6f4a" : "#2f9e6b"
                                Text { id: yesLabel; anchors.centerIn: parent; text: "Yes, they match"; color: "#f4f7f5"; textFormat: Text.PlainText }
                                MouseArea { id: yesArea; anchors.fill: parent; onClicked: root.confirmPairingNow(true) }
                            }
                            Rectangle {
                                width: noLabel.implicitWidth + 22
                                height: 34
                                radius: 6
                                color: noArea.pressed ? "#7a2f2f" : "#a24b4b"
                                Text { id: noLabel; anchors.centerIn: parent; text: "No"; color: "#f4f7f5"; textFormat: Text.PlainText }
                                MouseArea { id: noArea; anchors.fill: parent; onClicked: root.confirmPairingNow(false) }
                            }
                        }
                        Text {
                            width: parent.width
                            visible: root.pairingState === "waiting_for_joiner" && root.pairingRole === "host"
                            text: "Waiting for the new device\u2026"
                            color: "#b7c4bc"
                            textFormat: Text.PlainText
                        }
                        Text {
                            width: parent.width
                            visible: root.pairingState === "sent_hello"
                            text: "Looking for the other device\u2026"
                            color: "#b7c4bc"
                            textFormat: Text.PlainText
                        }
                        Text {
                            width: parent.width
                            visible: root.pairingState === "host_confirmed" || root.pairingState === "joiner_confirmed" || root.pairingState === "invite_sent" || root.pairingState === "confirmed"
                            text: "Waiting for the other device\u2026"
                            color: "#b7c4bc"
                            textFormat: Text.PlainText
                        }
                        Text {
                            width: parent.width
                            visible: root.pairingState === "done"
                            text: root.pairingRole === "joiner" ? "Paired. Syncing your household\u2026" : ("Paired with " + root.pairingPeerId)
                            color: "#9fd8b8"
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                        Text {
                            width: parent.width
                            visible: root.pairingState === "failed"
                            text: root.pairingMessage
                            color: "#e0b15a"
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                        Rectangle {
                            width: cancelLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            visible: root.pairingActive || root.pairingState === "done" || root.pairingState === "failed"
                            color: cancelArea.pressed ? "#1f6f4a" : "#244235"
                            Text {
                                id: cancelLabel
                                anchors.centerIn: parent
                                text: root.pairingState === "done" ? "Close" : (root.pairingState === "failed" ? "Start again" : "Cancel")
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea { id: cancelArea; anchors.fill: parent; onClicked: root.cancelPairingNow() }
                        }

                        // -------- Manual pairing (offline), unchanged --------
                        Rectangle {
                            width: parent.width
                            height: manualToggle.implicitHeight + 8
                            color: "transparent"
                            Text {
                                id: manualToggle
                                anchors.verticalCenter: parent.verticalCenter
                                text: (root.showManualPairing ? "− " : "+ ") + "Manual pairing (offline)"
                                color: "#d5e2da"
                                font.pixelSize: 13
                                font.bold: true
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                anchors.fill: parent
                                onClicked: root.showManualPairing = !root.showManualPairing
                            }
                        }
                        Column {
                            visible: root.showManualPairing
                            width: parent.width
                            spacing: 8

                        Text {
                            width: parent.width
                            text: "1. Share this device's keys (new device)"
                            color: "#b7c4bc"
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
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
                            color: copyKeysArea.pressed ? "#1f6f4a" : "#244235"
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
                            width: parent.width
                            text: "2. Invite a new device (existing household device)"
                            color: "#b7c4bc"
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                        Text {
                            width: parent.width
                            text: "New device's public keys (from Copy Public Keys)"
                            color: "#b7c4bc"
                            wrapMode: Text.WordWrap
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
                                text: "Create Device Invite"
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
                            color: copyInviteArea.pressed ? "#1f6f4a" : "#244235"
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
                                    root.lastNote = "Invite copied. Paste it into Invite block on the other device"
                                }
                            }
                        }

                        Text {
                            width: parent.width
                            text: "3. Accept an invite (new device)"
                            color: "#b7c4bc"
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                        Text {
                            width: parent.width
                            text: "Invite block (from Copy Invite)"
                            color: "#b7c4bc"
                            wrapMode: Text.WordWrap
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
                        Text {
                            width: parent.width
                            text: "Sender Ed25519 key (optional — only needed if pasting raw invite hex)"
                            color: "#b7c4bc"
                            wrapMode: Text.WordWrap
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
                        Rectangle {
                            width: labelAccept.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: acceptArea.pressed ? "#1f6f4a" : "#2f9e6b"
                            opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
                            Text {
                                id: labelAccept
                                anchors.centerIn: parent
                                text: "Accept Invite"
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
                        }  // Column (manual pairing)
                    }

                    Rectangle {
                        width: parent.width
                        height: rotateToggle.implicitHeight + 10
                        color: "transparent"
                        Text {
                            id: rotateToggle
                            anchors.verticalCenter: parent.verticalCenter
                            text: (root.showRotation ? "− " : "+ ") + "Rotate Encryption Key (Advanced)"
                            color: "#f4f7f5"
                            font.pixelSize: 14
                            font.bold: true
                            textFormat: Text.PlainText
                        }
                        MouseArea {
                            anchors.fill: parent
                            onClicked: {
                                if (root.showRotation) rotatePhraseInput.text = ""
                                root.showRotation = !root.showRotation
                            }
                        }
                    }
                    Column {
                        visible: root.showRotation
                        width: parent.width
                        spacing: 8
                        Text {
                            width: parent.width
                            text: "Generates a new household encryption key (next epoch) and pushes encrypted updates to active devices. Optionally revoke a lost or compromised device."
                            color: "#b7c4bc"
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                        Text {
                            width: parent.width
                            text: "24-word recovery phrase"
                            color: "#b7c4bc"
                            wrapMode: Text.WordWrap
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
                            width: parent.width
                            text: "Revoked device Ed25519 key (hex, optional)"
                            color: "#b7c4bc"
                            wrapMode: Text.WordWrap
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
                                text: "Rotate Encryption Key"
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
                                            root.rotationNotice = "Epoch " + obj.epoch + ": pushed to " + pushed + " peer(s), pending " + pending + ", failed " + failed + ". Re-pair failed peers using Create Device Invite -> Accept Invite."
                                        } else if (pending > 0) {
                                            root.rotationHasWarning = false
                                            root.rotationNotice = "Epoch " + obj.epoch + ": pushed to " + pushed + " peer(s); " + pending + " offline peer(s) queued for automatic catch-up on Reconcile (or re-pair via Create Device Invite -> Accept Invite)."
                                        } else {
                                            root.rotationHasWarning = false
                                            root.rotationNotice = "Epoch " + obj.epoch + ": encrypted key update pushed to " + pushed + " active peer(s)."
                                        }
                                    })
                                }
                            }
                        }
                    }
                }
            }

            Rectangle {
                width: parent.width
                height: backupCard.height + 28
                radius: 8
                color: "#1b2420"
                Column {
                    id: backupCard
                    x: 14
                    y: 14
                    width: parent.width - 28
                    spacing: 8
                    Text {
                        text: "Encrypted Backup & Restore"
                        color: "#f4f7f5"
                        font.pixelSize: 16
                        font.bold: true
                        textFormat: Text.PlainText
                    }
                    Row {
                        spacing: 8
                        Rectangle {
                            width: labelSaveBackupFile.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: saveBackupFileArea.pressed ? "#1f6f4a" : "#2f9e6b"
                            opacity: root.busy || root.lockBusy || !root.unlocked || root.saveNeedsPhrase ? 0.45 : 1
                            Text {
                                id: labelSaveBackupFile
                                anchors.centerIn: parent
                                text: "Save Backup File"
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                id: saveBackupFileArea
                                anchors.fill: parent
                                enabled: !root.busy && !root.lockBusy && root.unlocked && !root.saveNeedsPhrase
                                onClicked: root.saveBackupFile()
                            }
                        }
                        Rectangle {
                            width: labelBackup.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: backupArea.pressed ? "#1f6f4a" : "#244235"
                            opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
                            Text {
                                id: labelBackup
                                anchors.centerIn: parent
                                text: "Back up to Logos Storage"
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
                                    root.latestBackupManifestCid = cidInput.text
                                    root.latestBackupWrapCid = wrapCidInput.text
                                    root.lastNote = "Backup stored. files " + obj.files_count
                                            + ", uploaded " + obj.chunks_uploaded
                                            + ", reused " + obj.chunks_reused
                                            + ", epoch " + obj.epoch
                                })
                            }
                        }
                        Rectangle {
                            width: copyCidsLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            visible: root.latestBackupManifestCid.length > 0
                            color: copyCidsArea.pressed ? "#1f6f4a" : "#244235"
                            Text {
                                id: copyCidsLabel
                                anchors.centerIn: parent
                                text: "Copy Latest Backup CIDs"
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                id: copyCidsArea
                                anchors.fill: parent
                                onClicked: {
                                    root.copyText("manifest_cid " + root.latestBackupManifestCid
                                            + "\nrecovery_wrap_cid " + root.latestBackupWrapCid)
                                    root.lastNote = "Backup CIDs copied"
                                }
                            }
                        }
                    }
                    Text {
                        width: parent.width
                        visible: root.saveNeedsPhrase
                        text: "This device needs your 24-word recovery phrase once, because it joined the household instead of creating it."
                        color: "#e0b15a"
                        wrapMode: Text.WordWrap
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: parent.width
                        height: 32
                        radius: 4
                        visible: root.saveNeedsPhrase
                        color: "#0e1411"
                        border.color: "#3d4a44"
                        TextInput {
                            id: savePhraseInput
                            anchors.fill: parent
                            anchors.margins: 6
                            color: "#f4f7f5"
                            clip: true
                            selectByMouse: true
                            echoMode: TextInput.Password
                            font.pixelSize: 13
                        }
                    }
                    Row {
                        visible: root.saveNeedsPhrase
                        spacing: 8
                        Rectangle {
                            width: saveWithPhraseLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: saveWithPhraseArea.pressed ? "#1f6f4a" : "#2f9e6b"
                            opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
                            Text {
                                id: saveWithPhraseLabel
                                anchors.centerIn: parent
                                text: "Save with phrase"
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                id: saveWithPhraseArea
                                anchors.fill: parent
                                enabled: !root.busy && !root.lockBusy && root.unlocked
                                onClicked: {
                                    root.saveBackupFile()
                                }
                            }
                        }
                        Rectangle {
                            width: cancelSaveLabel.implicitWidth + 22
                            height: 34
                            radius: 6
                            color: cancelSaveArea.pressed ? "#1f6f4a" : "#244235"
                            Text {
                                id: cancelSaveLabel
                                anchors.centerIn: parent
                                text: "Cancel"
                                color: "#f4f7f5"
                                textFormat: Text.PlainText
                            }
                            MouseArea {
                                id: cancelSaveArea
                                anchors.fill: parent
                                enabled: !root.busy && !root.lockBusy
                                onClicked: {
                                    savePhraseInput.text = ""
                                    root.saveNeedsPhrase = false
                                    root.lastNote = "Backup cancelled"
                                }
                            }
                        }
                    }
                    Text {
                        width: parent.width
                        visible: root.backupSavedPath.length > 0
                        text: "Backup saved to " + root.backupSavedPath
                                + ". Keep a copy on another computer or a USB drive. You need your recovery phrase to open it."
                        color: "#d5e2da"
                        wrapMode: Text.WrapAnywhere
                        textFormat: Text.PlainText
                    }
                    Text {
                        width: parent.width
                        visible: root.latestBackupManifestCid.length > 0
                        text: "Latest Manifest CID: " + root.latestBackupManifestCid
                        color: "#d5e2da"
                        wrapMode: Text.WrapAnywhere
                        textFormat: Text.PlainText
                    }
                    Text {
                        width: parent.width
                        visible: root.latestBackupWrapCid.length > 0
                        text: "Latest Recovery Wrap CID: " + root.latestBackupWrapCid
                        color: "#d5e2da"
                        wrapMode: Text.WrapAnywhere
                        textFormat: Text.PlainText
                    }
                    Text {
                        width: parent.width
                        visible: root.unlocked && root.latestBackupAvailable
                        text: "Latest backup: epoch " + root.latestBackupEpoch + " \u00b7 "
                                + root.formatAge(root.latestBackupAgeMs) + " \u00b7 from "
                                + (root.latestBackupFromThisDevice ? "this device" : "another device")
                        color: "#d5e2da"
                        wrapMode: Text.WordWrap
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: useLatestLabel.implicitWidth + 22
                        height: 34
                        radius: 6
                        visible: root.unlocked && root.latestBackupAvailable
                        color: useLatestArea.pressed ? "#1f6f4a" : "#244235"
                        Text {
                            id: useLatestLabel
                            anchors.centerIn: parent
                            text: "Use latest backup"
                            color: "#f4f7f5"
                            textFormat: Text.PlainText
                        }
                        MouseArea {
                            id: useLatestArea
                            anchors.fill: parent
                            enabled: !root.busy && !root.lockBusy && root.unlocked
                            onClicked: root.actAuthed("latestBackupJson", [], 20000, function (obj) {
                                if (!obj || obj.available !== true) {
                                    root.lastNote = "No latest backup is available yet"
                                    return
                                }
                                cidInput.text = String(obj.manifest_cid || "")
                                wrapCidInput.text = String(obj.recovery_wrap_cid || "")
                                root.latestBackupManifestCid = cidInput.text
                                root.latestBackupWrapCid = wrapCidInput.text
                                root.latestBackupFromThisDevice = obj.from_this_device === true
                                root.restoreRetryable = false
                                root.restoreRetryMessage = ""
                                root.showRestore = true
                                root.lastNote = "Filled the latest backup CIDs \u2014 enter the 24-word recovery phrase"
                            })
                        }
                    }

                    Rectangle {
                        width: parent.width
                        height: restoreToggle.implicitHeight + 10
                        color: "transparent"
                        Text {
                            id: restoreToggle
                            anchors.verticalCenter: parent.verticalCenter
                            text: (root.showRestore ? "− " : "+ ") + "Restore from Backup"
                            color: "#f4f7f5"
                            font.pixelSize: 14
                            font.bold: true
                            textFormat: Text.PlainText
                        }
                        MouseArea {
                            anchors.fill: parent
                            onClicked: {
                                if (root.showRestore) {
                                    root.confirmWipeArmed = false
                                    phraseInput.text = ""
                                }
                                root.showRestore = !root.showRestore
                            }
                        }
                    }
                    Column {
                        visible: root.showRestore
                        width: parent.width
                        spacing: 8
                        Text {
                            width: parent.width
                            text: "Restoring replaces the local vault on this device with the selected encrypted backup."
                            color: "#e0b15a"
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                        Row {
                            spacing: 8
                            Rectangle {
                                width: fromFileLabel.implicitWidth + 22
                                height: 30
                                radius: 6
                                color: root.restoreFromFileMode ? "#2f9e6b" : "#244235"
                                Text {
                                    id: fromFileLabel
                                    anchors.centerIn: parent
                                    text: "From a file"
                                    color: "#f4f7f5"
                                    textFormat: Text.PlainText
                                }
                                MouseArea {
                                    anchors.fill: parent
                                    enabled: !root.busy && !root.lockBusy
                                    onClicked: {
                                        root.restoreFromFileMode = true
                                        root.restoreRetryable = false
                                        root.restoreRetryMessage = ""
                                        root.confirmWipeArmed = false
                                    }
                                }
                            }
                            Rectangle {
                                width: fromStorageLabel.implicitWidth + 22
                                height: 30
                                radius: 6
                                color: root.restoreFromFileMode ? "#244235" : "#2f9e6b"
                                Text {
                                    id: fromStorageLabel
                                    anchors.centerIn: parent
                                    text: "From Logos Storage"
                                    color: "#f4f7f5"
                                    textFormat: Text.PlainText
                                }
                                MouseArea {
                                    anchors.fill: parent
                                    enabled: !root.busy && !root.lockBusy
                                    onClicked: {
                                        root.restoreFromFileMode = false
                                        root.restoreRetryable = false
                                        root.restoreRetryMessage = ""
                                        root.confirmWipeArmed = false
                                    }
                                }
                            }
                        }
                        Row {
                            visible: root.restoreFromFileMode
                            width: parent.width
                            spacing: 8
                            Rectangle {
                                width: parent.width - chooseFileButton.width - 8
                                height: 32
                                radius: 4
                                color: "#0e1411"
                                border.color: "#3d4a44"
                                TextInput {
                                    id: filePathInput
                                    anchors.fill: parent
                                    anchors.margins: 6
                                    color: "#f4f7f5"
                                    clip: true
                                    selectByMouse: true
                                    font.pixelSize: 13
                                }
                            }
                            Rectangle {
                                id: chooseFileButton
                                width: chooseFileLabel.implicitWidth + 22
                                height: 32
                                radius: 6
                                color: chooseFileArea.pressed ? "#1f6f4a" : "#244235"
                                Text {
                                    id: chooseFileLabel
                                    anchors.centerIn: parent
                                    text: "Choose\u2026"
                                    color: "#f4f7f5"
                                    textFormat: Text.PlainText
                                }
                                MouseArea {
                                    id: chooseFileArea
                                    anchors.fill: parent
                                    enabled: !root.busy && !root.lockBusy
                                    onClicked: {
                                        if (fileDialogLoader.item) {
                                            fileDialogLoader.item.openDialog()
                                        }
                                    }
                                }
                            }
                        }
                        Text {
                            width: parent.width
                            visible: !root.restoreFromFileMode
                            text: "Manifest CID"
                            color: "#b7c4bc"
                            textFormat: Text.PlainText
                        }
                        Rectangle {
                            width: parent.width
                            height: 32
                            radius: 4
                            visible: !root.restoreFromFileMode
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
                            width: parent.width
                            visible: !root.restoreFromFileMode
                            text: "Recovery Wrap CIDs (comma separated)"
                            color: "#b7c4bc"
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                        Rectangle {
                            width: parent.width
                            height: 32
                            radius: 4
                            visible: !root.restoreFromFileMode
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
                            width: parent.width
                            visible: !root.restoreFromFileMode
                            text: "Slow on another device. For reports and scans, use a backup file."
                            color: "#b7c4bc"
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                        Text {
                            width: parent.width
                            text: "24-word recovery phrase"
                            color: "#b7c4bc"
                            wrapMode: Text.WordWrap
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
                        Text {
                            width: parent.width
                            visible: root.restoreRetryable
                            text: root.restoreRetryMessage
                            color: "#e0b15a"
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                        Text {
                            width: parent.width
                            visible: root.confirmWipeArmed
                            text: "Replace everything in KinDesk on this device with this backup? Changes made since the backup will be gone from this device. Your other devices keep their own records and may show different ones."
                            color: "#f4f7f5"
                            font.bold: true
                            wrapMode: Text.WordWrap
                            textFormat: Text.PlainText
                        }
                        Row {
                            visible: root.confirmWipeArmed
                            spacing: 8
                            Rectangle {
                                width: confirmRestoreLabel.implicitWidth + 22
                                height: 34
                                radius: 6
                                color: confirmRestoreArea.pressed ? "#7a3b34" : "#a4503f"
                                opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
                                Text {
                                    id: confirmRestoreLabel
                                    anchors.centerIn: parent
                                    text: "Replace everything"
                                    color: "#f4f7f5"
                                    textFormat: Text.PlainText
                                }
                                MouseArea {
                                    id: confirmRestoreArea
                                    anchors.fill: parent
                                    enabled: !root.busy && !root.lockBusy && root.unlocked
                                    onClicked: {
                                        root.confirmWipeArmed = false
                                        root.restoreNow()
                                    }
                                }
                            }
                            Rectangle {
                                width: cancelRestoreLabel.implicitWidth + 22
                                height: 34
                                radius: 6
                                color: cancelRestoreArea.pressed ? "#1f6f4a" : "#244235"
                                Text {
                                    id: cancelRestoreLabel
                                    anchors.centerIn: parent
                                    text: "Cancel"
                                    color: "#f4f7f5"
                                    textFormat: Text.PlainText
                                }
                                MouseArea {
                                    id: cancelRestoreArea
                                    anchors.fill: parent
                                    enabled: !root.busy && !root.lockBusy
                                    onClicked: {
                                        root.confirmWipeArmed = false
                                        root.lastNote = "Restore cancelled. Nothing was changed."
                                    }
                                }
                            }
                        }
                        Row {
                            visible: !root.confirmWipeArmed
                            spacing: 8
                            Rectangle {
                                width: labelRestore.implicitWidth + 22
                                height: 34
                                radius: 6
                                color: restoreArea.pressed ? "#7a3b34" : "#a4503f"
                                opacity: root.busy || root.lockBusy || !root.unlocked ? 0.45 : 1
                                Text {
                                    id: labelRestore
                                    anchors.centerIn: parent
                                    text: root.restoreInFlight ? "Restoring encrypted backup\u2026" : "Restore from Backup"
                                    color: "#f4f7f5"
                                    textFormat: Text.PlainText
                                }
                                MouseArea {
                                    id: restoreArea
                                    anchors.fill: parent
                                    enabled: !root.busy && !root.lockBusy && root.unlocked
                                    onClicked: {
                                        if (root.restoreInFlight) return
                                        if (root.restoreFromFileMode && filePathInput.text.trim().length === 0) {
                                            root.lastNote = "Choose a backup file first"
                                            return
                                        }
                                        if (phraseInput.text.trim().length === 0) {
                                            root.lastNote = "Enter your 24-word recovery phrase first"
                                            return
                                        }
                                        root.confirmWipeArmed = true
                                        root.lastNote = "Confirm the restore, or cancel"
                                    }
                                }
                            }
                            Rectangle {
                                width: retryRestoreLabel.implicitWidth + 22
                                height: 34
                                radius: 6
                                visible: root.restoreRetryable
                                color: retryRestoreArea.pressed ? "#1f6f4a" : "#2f9e6b"
                                Text {
                                    id: retryRestoreLabel
                                    anchors.centerIn: parent
                                    text: "Retry"
                                    color: "#f4f7f5"
                                    textFormat: Text.PlainText
                                }
                                MouseArea {
                                    id: retryRestoreArea
                                    anchors.fill: parent
                                    enabled: !root.busy && !root.lockBusy && root.unlocked
                                    onClicked: root.restoreNow()
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    Loader {
        id: fileDialogLoader
        source: "BackupFileDialog.qml"
        active: true
        onLoaded: {
            if (item) {
                item.fileChosen.connect(function (path) {
                    filePathInput.text = fileUrlToPath(path)
                })
            }
        }
    }

    Rectangle {
        id: statusBar
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        height: Math.max(40, note.implicitHeight + 18)
        color: "#17201c"
        border.color: "#2a3630"
        border.width: 1
        Text {
            id: note
            anchors.verticalCenter: parent.verticalCenter
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.leftMargin: 16
            anchors.rightMargin: 16
            text: root.lastNote
            color: "#f4f7f5"
            wrapMode: Text.WordWrap
            maximumLineCount: 3
            elide: Text.ElideRight
            textFormat: Text.PlainText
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
