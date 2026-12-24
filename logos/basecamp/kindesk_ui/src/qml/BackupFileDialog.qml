import QtQuick
import QtQuick.Dialogs

FileDialog {
    id: dialog
    title: "Choose a KinDesk backup file"
    fileMode: FileDialog.OpenFile
    options: FileDialog.DontUseNativeDialog
    nameFilters: ["KinDesk backups (*.kindesk-backup)", "All files (*)"]
    signal fileChosen(string path)
    onAccepted: dialog.fileChosen(String(dialog.selectedFile))
    function openDialog() {
        dialog.open()
    }
}
