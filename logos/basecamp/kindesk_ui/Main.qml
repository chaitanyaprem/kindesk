import QtQuick
import QtQml

Item {
    id: root
    anchors.fill: parent

    property int callTimeoutMs: 30000
    property bool busy: false
    property bool refreshBusy: false
    property string lastNote: "Idle"
    property string manifestCid: ""
    property bool running: false
    property int enginePid: -1
    property string engineHost: "127.0.0.1"
    property int enginePort: 8770
    property bool healthOk: false
    property string lastExit: "none"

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

    function refresh() {
        if (root.refreshBusy) return
        root.refreshBusy = true
        root.callVia("statusJson", ["{}"], function (raw) {
            root.refreshBusy = false
            var obj = root.asObject(raw)
            if (!obj || obj.ok !== true) return
            root.applyStatus(obj)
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

    function copyPhrase(phrase) {
        clip.text = phrase
        clip.selectAll()
        clip.copy()
        clip.text = ""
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
                text: "Phase 0 starts and stops the loopback engine. Phase 1 seals a backup and restores it. This screen does not show vault contents."
                color: "#b7c4bc"
                wrapMode: Text.WordWrap
                textFormat: Text.PlainText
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
                                opacity: root.busy ? 0.45 : 1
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
                                    enabled: !root.busy
                                    onClicked: {
                                        var label = parent.modelData.label
                                        root.act(parent.modelData.method, ["{}"], parent.modelData.ms, function () {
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
                    Text {
                        width: parent.width
                        text: root.manifestCid.length === 0 ? "No backup yet" : root.manifestCid
                        color: "#d5e2da"
                        wrapMode: Text.WrapAnywhere
                        textFormat: Text.PlainText
                    }
                    Rectangle {
                        width: labelBackup.implicitWidth + 22
                        height: 34
                        radius: 6
                        color: backupArea.pressed ? "#1f6f4a" : "#2f9e6b"
                        opacity: root.busy ? 0.45 : 1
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
                            enabled: !root.busy
                            onClicked: root.act("createBackup", ["{}"], 120000, function (obj) {
                                root.manifestCid = String(obj.manifest_cid || "")
                                cidInput.text = root.manifestCid
                                root.lastNote = "Backup stored. files " + obj.files_count
                                        + ", uploaded " + obj.chunks_uploaded
                                        + ", reused " + obj.chunks_reused
                                        + ", epoch " + obj.epoch
                            })
                        }
                    }
                    Rectangle {
                        width: labelPhrase.implicitWidth + 22
                        height: 34
                        radius: 6
                        color: phraseArea.pressed ? "#1f6f4a" : "#2f9e6b"
                        opacity: root.busy ? 0.45 : 1
                        Text {
                            id: labelPhrase
                            anchors.centerIn: parent
                            text: "Copy Synthetic 24-Word Phrase"
                            color: "#f4f7f5"
                            textFormat: Text.PlainText
                        }
                        MouseArea {
                            id: phraseArea
                            anchors.fill: parent
                            enabled: !root.busy
                            onClicked: root.act("testingRecoveryPhrase", ["{}"], 20000, function (obj) {
                                var phrase = String(obj.recovery_phrase || "")
                                phraseInput.text = phrase
                                root.copyPhrase(phrase)
                                root.lastNote = "Synthetic 24-word phrase copied. It is also in the restore field."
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
                        text: "Synthetic recovery phrase"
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
                        color: restoreArea.pressed ? "#1f6f4a" : "#2f9e6b"
                        opacity: root.busy ? 0.45 : 1
                        Text {
                            id: labelRestore
                            anchors.centerIn: parent
                            text: "Wipe and Restore Test"
                            color: "#f4f7f5"
                            textFormat: Text.PlainText
                        }
                        MouseArea {
                            id: restoreArea
                            anchors.fill: parent
                            enabled: !root.busy
                            onClicked: root.act("wipeAndRestoreTest", [cidInput.text, phraseInput.text], 180000, function (obj) {
                                root.lastNote = "Restore finished. epoch " + obj.epoch
                                        + ", database bytes " + obj.db_size
                                        + ", files " + obj.files_restored
                            })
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
