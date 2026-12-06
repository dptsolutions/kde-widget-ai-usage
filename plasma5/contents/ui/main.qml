import QtQuick 2.15
import QtQuick.Layouts 1.15
import org.kde.quickcharts 1.0 as Charts
import org.kde.kirigami 2.15 as Kirigami
import org.kde.plasma.core 2.0 as PlasmaCore
import org.kde.plasma.plasmoid 2.0

Item {
    id: root
    Charts.ColorGradientSource { id: defaultColors; baseColor: Kirigami.Theme.highlightColor; itemCount: 2 }
    property string status: "loading"
    property var fiveHour: null
    property var weekly: null
    property bool stale: false
    property bool fetchPending: false
    property bool refreshAfterPending: false
    property int nowSeconds: Math.floor(Date.now() / 1000)
    readonly property string helperPath: decodeURIComponent(Qt.resolvedUrl("../code/usage_bridge.py").toString().replace(/^file:\/\//, ""))

    Plasmoid.preferredRepresentation: Plasmoid.compactRepresentation
    readonly property string provider: Plasmoid.configuration.provider === "claude" ? "claude" : "codex"
    readonly property string providerName: provider === "claude" ? "Claude" : "Codex"
    Plasmoid.toolTipMainText: providerName + " usage"

    function quote(value) { return "'" + value.replace(/'/g, "'\"'\"'") + "'" }
    function encoded(value) { return encodeURIComponent(value).replace(/[!'()*]/g, function(c) { return "%" + c.charCodeAt(0).toString(16).toUpperCase() }) }
    function command(action, path, interval) {
        return "/usr/bin/python3 " + quote(helperPath) + " " + action + " --path-uri " + quote(encoded(path)) + " --interval-ms " + interval + " --provider " + provider
    }
    function fetchUsage() {
        if (fetchPending) return
        fetchPending = true
        executable.connectSource(command("fetch", (provider === "claude" ? Plasmoid.configuration.claudePath : Plasmoid.configuration.codexPath) || "", Plasmoid.configuration.refreshInterval || 60000))
    }
    function openSettings() { Plasmoid.action("configure").trigger() }

    PlasmaCore.DataSource {
        id: executable
        engine: "executable"
        connectedSources: []
        onNewData: function(sourceName, data) {
            disconnectSource(sourceName)
            var answer = null
            try { answer = JSON.parse(data["stdout"] || "") } catch (error) {}
            root.fetchPending = false
            if (root.refreshAfterPending) {
                root.refreshAfterPending = false
                root.fetchUsage()
                return
            }
            if (!answer) {
                if (root.status === "ok") root.stale = true
                else root.status = "error"
                return
            }
            if (answer.status === "ok") {
                root.status = "ok"
                root.fiveHour = answer.five_hour
                root.weekly = answer.weekly
                root.stale = false
            } else if (answer.status === "error" && root.status === "ok") {
                root.stale = true
            } else {
                root.status = answer.status || "error"
                root.fiveHour = null
                root.weekly = null
                root.stale = false
            }
        }
    }

    Connections {
        target: Plasmoid.configuration
        function onCodexPathChanged() { root.configurationChanged() }
        function onClaudePathChanged() { root.configurationChanged() }
        function onProviderChanged() { root.configurationChanged() }
        function onRefreshIntervalChanged() { root.configurationChanged() }
    }
    function configurationChanged() {
        status = "loading"
        fiveHour = null
        weekly = null
        stale = false
        if (fetchPending) refreshAfterPending = true
        else fetchUsage()
    }

    Timer { interval: Plasmoid.configuration.refreshInterval || 60000; repeat: true; running: true; onTriggered: root.fetchUsage() }
    Timer { interval: 30000; repeat: true; running: true; onTriggered: root.nowSeconds = Math.floor(Date.now() / 1000) }
    Component.onCompleted: fetchUsage()

    Plasmoid.compactRepresentation: Item {
        Layout.preferredWidth: root.status === "ok" ? height * 2 + Math.round(height * 0.25) : 190
        Layout.preferredHeight: 44
        UsageDashboard {
            anchors.centerIn: parent
            compact: true
            compactSize: parent.height
            status: root.status
            providerName: root.providerName
            fiveHourColor: Plasmoid.configuration.fiveHourColor.a > 0 ? Plasmoid.configuration.fiveHourColor : defaultColors.colors[0]
            weeklyColor: Plasmoid.configuration.weeklyColor.a > 0 ? Plasmoid.configuration.weeklyColor : defaultColors.colors[1]
            fiveHour: root.fiveHour
            weekly: root.weekly
            nowSeconds: root.nowSeconds
        }
        MouseArea { anchors.fill: parent; acceptedButtons: Qt.LeftButton; onClicked: Plasmoid.expanded = !Plasmoid.expanded }
    }
    Plasmoid.fullRepresentation: Item {
        Layout.preferredWidth: 340
        Layout.preferredHeight: expandedDashboard.implicitHeight + 2 * Kirigami.Units.smallSpacing
        Layout.minimumWidth: 290
        Layout.minimumHeight: expandedDashboard.implicitHeight + 2 * Kirigami.Units.smallSpacing
        UsageDashboard {
            id: expandedDashboard
            anchors.fill: parent
            anchors.margins: Kirigami.Units.smallSpacing
            status: root.status
            providerName: root.providerName
            fiveHourColor: Plasmoid.configuration.fiveHourColor.a > 0 ? Plasmoid.configuration.fiveHourColor : defaultColors.colors[0]
            weeklyColor: Plasmoid.configuration.weeklyColor.a > 0 ? Plasmoid.configuration.weeklyColor : defaultColors.colors[1]
            fiveHour: root.fiveHour
            weekly: root.weekly
            nowSeconds: root.nowSeconds
            stale: root.stale
            onSettingsRequested: root.openSettings()
        }

    }
}
