pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls
import Yasb

// The bar's right-click menu. Qt keeps its popup windows inside the screen's work area, under the bar's
// always-on-top window and resizes them while they animate, so the menu sits in a window of its own.
Window {
    id: barMenu

    required property BarBase bar
    required property point position
    required property rect area
    readonly property QtObject ownerBar: bar?.Window.window ?? null

    // At the click, opening away from the bar's edge, and inside the screen
    readonly property real menuX: Math.max(area.x, Math.min(bar?.edge === "right" ? position.x - menu.width : position.x,
        area.x + area.width - menu.width))
    readonly property real menuY: Math.max(area.y, Math.min(bar?.edge === "bottom" ? position.y - menu.implicitHeight : position.y,
        area.y + area.height - menu.implicitHeight))

    flags: Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.NoDropShadowWindowHint
    color: "transparent"
    x: menuX + menu.leftInset
    y: menuY + menu.topInset
    width: menu.width - menu.leftInset - menu.rightInset
    height: menu.implicitHeight - menu.topInset - menu.bottomInset

    Component.onCompleted: {
        show()
        requestActivate()
        menu.open()
    }

    onBarChanged: {
        if (!bar)
            close()
    }

    onActiveChanged: {
        if (!active)
            close()
    }

    onVisibleChanged: {
        if (!visible)
            destroy()
    }

    Process {
        id: taskManager
        command: "taskmgr"
    }

    component ActionItem: MenuItem {
        id: actionItem

        required property string glyph
        property int iconSize: 14
        leftPadding: mirrored ? 12 : Math.max(34, iconSize + 18)
        rightPadding: mirrored ? Math.max(34, iconSize + 18) : 12

        Text {
            x: actionItem.mirrored ? actionItem.width - width - 10 : 10
            anchors.verticalCenter: parent.verticalCenter
            text: actionItem.glyph
            font.family: barMenu.bar ? barMenu.bar.theme.bar.iconFont.family : ""
            font.weight: barMenu.bar ? barMenu.bar.theme.bar.iconFont.weight : Font.Normal
            font.variableAxes: barMenu.bar ? barMenu.bar.theme.bar.iconFont.variableAxes : ({})
            font.pixelSize: actionItem.iconSize
            color: actionItem.palette.text
            Accessible.ignored: true
        }
    }

    Menu {
        id: menu

        font: barMenu.bar ? barMenu.bar.theme.menu.font : Qt.font({})
        palette.text: barMenu.bar ? barMenu.bar.theme.colors.text : "transparent"
        topInset: 0
        leftInset: 0
        rightInset: 0
        bottomInset: 0

        background: Rectangle {
            implicitWidth: 200
            radius: barMenu.bar ? barMenu.bar.theme.menu.radius : 0
            color: barMenu.bar ? barMenu.bar.theme.menu.background : "transparent"
            border.color: barMenu.bar ? barMenu.bar.theme.menu.border : "transparent"
        }

        popupType: Popup.Item
        // Fades in when it opens, in place of the style's growing from a third of its height
        enter: Transition {
            NumberAnimation { property: "opacity"; from: 0; to: 1; duration: barMenu.bar ? barMenu.bar.theme.menu.openDuration : 0; easing.type: Easing.OutCubic }
        }
        x: -leftInset
        y: -topInset
        onClosed: barMenu.close()

        ActionItem {
            glyph: "\uf120"
            text: "Task Manager"
            onTriggered: taskManager.start()
        }

        ActionItem {
            glyph: "\ue722"
            text: "Take Screenshot"
            onTriggered: barMenu.bar?.context?.screenshot()
        }

        MenuSeparator {}

        ActionItem {
            glyph: barMenu.bar?.context?.autoHide ? "\ue718" : "\ue77a"
            text: barMenu.bar?.context?.autoHide ? "Disable Auto Hide" : "Enable Auto Hide"
            onTriggered: {
                if (barMenu.bar?.context)
                    barMenu.bar.context.autoHide = !barMenu.bar.context.autoHide
            }
        }

        ActionItem {
            glyph: "\ue72c"
            text: "Reload Bar"
            onTriggered: barMenu.bar?.context?.reload()
        }

        ActionItem {
            glyph: "\ue8bb"
            iconSize: 11
            text: "Exit"
            onTriggered: barMenu.bar?.context?.exit()
        }
    }
}
