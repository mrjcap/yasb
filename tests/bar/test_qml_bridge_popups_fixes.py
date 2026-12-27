# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportUnknownVariableType=false

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from PyQt6 import sip
from PyQt6.QtCore import (
    Q_ARG,
    Q_RETURN_ARG,
    QCoreApplication,
    QEvent,
    QMetaObject,
    QObject,
    QPoint,
    QPointF,
    Qt,
    QUrl,
    pyqtSignal,
)
from PyQt6.QtGui import QCursor, QGuiApplication, QWindow
from PyQt6.QtQml import QQmlComponent, QQmlEngine
from PyQt6.QtQuick import QQuickWindow

from core import widget_files
from core.app.windows import qml_window
from core.bar import manager as manager_mod
from core.bar import window as window_mod
from core.bar.hotkeys import widget_items
from core.bar.manager import BarManager
from core.bar.window import BarWindow
from core.qml_types import register_qml_types
from core.services.glazewm import connection as glazewm_conn_mod
from core.services.glazewm.connection import _SharedClient
from core.services.power_menu import session as power_session_mod
from core.services.systray import model as systray_model_mod
from core.services.user import account as user_account_mod
from core.services.windows_desktops import desktops as desktops_mod
from core.services.windows_desktops.com import DesktopInfo
from core.validation.bar import BarConfig
from core.validation.config import YasbConfig
from settings import QML_IMPORT_PATH
from tests.support.qt import wait
from tests.support.widgets import write_widget

type MakeBar = Callable[..., BarWindow]


@pytest.fixture
def make_bar(qapp: QGuiApplication, fake_app_bar: None) -> Iterator[MakeBar]:
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    bars: list[BarWindow] = []

    def make(**config: Any) -> BarWindow:
        screen = QGuiApplication.primaryScreen()
        assert screen is not None
        bar = BarWindow(engine, "test-bar", screen, BarConfig.model_validate({"thickness": 30, **config}))
        bars.append(bar)
        return bar

    yield make
    for bar in bars:
        bar.close()
        bar.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    sip.delete(engine)


@pytest.fixture
def clean_qml_windows(qapp: QGuiApplication) -> Iterator[QQmlEngine]:
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    yield engine
    qml_window.close_windows()
    qml_window._windows.clear()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    sip.delete(engine)


def _write_bar(folder: Path, body: str, name: str = "bar.qml") -> Path:
    path = folder / name
    path.write_text(body, encoding="utf-8")
    return path


def _open_windows() -> set[QWindow]:
    return {w for w in QGuiApplication.topLevelWindows() if w.isVisible()}


# ---------------------------------------------------------------------------
# T07-1: Orphaned BarMenu & widget createObject(null) menu cleanup
# ---------------------------------------------------------------------------


def test_bar_menu_closes_on_reload_hide_and_bar_close(make_bar: MakeBar, tmp_path: Path):
    layout = _write_bar(tmp_path, 'import Yasb.Bar\n\nBar {\n    color: "#112233"\n}\n')
    bar = make_bar(layout=str(layout), animation={"type": "none"})
    wait(30)
    assert bar.item is not None

    # 1. Open BarMenu then live-reload QML: menu must close immediately
    before = _open_windows()
    QMetaObject.invokeMethod(
        bar.item, "openContextMenu", Qt.ConnectionType.DirectConnection, Q_ARG(QPointF, QPointF(200, 10))
    )
    menus = _open_windows() - before
    assert len(menus) == 1
    menu = next(iter(menus))
    assert menu.isVisible()

    layout.write_text('import Yasb.Bar\n\nBar {\n    color: "#445566"\n}\n', encoding="utf-8")
    assert bar.reload_qml({str(layout).lower()})
    wait(20)
    assert sip.isdeleted(menu) or not menu.isVisible()

    # 2. Open BarMenu then hide the BarWindow: menu must close via onVisibleChanged
    assert bar.item is not None
    before2 = _open_windows()
    QMetaObject.invokeMethod(
        bar.item, "openContextMenu", Qt.ConnectionType.DirectConnection, Q_ARG(QPointF, QPointF(200, 10))
    )
    menus2 = _open_windows() - before2
    assert len(menus2) == 1
    menu2 = next(iter(menus2))
    assert menu2.isVisible()

    bar.hide()
    wait(20)
    assert sip.isdeleted(menu2) or not menu2.isVisible()

    # 3. Open BarMenu then close the BarWindow: menu must close via Component.onDestruction
    bar.show()
    wait(20)
    before3 = _open_windows()
    QMetaObject.invokeMethod(
        bar.item, "openContextMenu", Qt.ConnectionType.DirectConnection, Q_ARG(QPointF, QPointF(200, 10))
    )
    menus3 = _open_windows() - before3
    assert len(menus3) == 1
    menu3 = next(iter(menus3))
    assert menu3.isVisible()

    bar.close()
    wait(20)
    assert sip.isdeleted(menu3) or not menu3.isVisible()


def test_widget_orphan_menus_close_on_destruction(make_bar: MakeBar, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Stub heavy OS backends so widget instantiation never spawns hooks/COM threads
    class FakeDesktopSvc(QObject):
        desktop_changed = pyqtSignal(dict)
        desktops_updated = pyqtSignal(dict, dict)
        populated_changed = pyqtSignal()

        def __init__(self) -> None:
            super().__init__()
            self.desktops = [DesktopInfo(1, "a", "One"), DesktopInfo(2, "b", "Two")]
            self.widgets: list[QObject] = []

        def get_desktops(self) -> list[DesktopInfo]:
            return self.desktops

        def get_populated_desktops(self) -> set[int]:
            return {1}

        def get_current_desktop(self) -> DesktopInfo:
            return self.desktops[0]

        def get_foreground_app_view(self) -> None:
            return None

        def register_widget(self, w: QObject) -> None:
            self.widgets.append(w)

        def unregister_widget(self, w: QObject) -> None:
            if w in self.widgets:
                self.widgets.remove(w)

        def is_wallpaper_supported(self) -> bool:
            return False

    class FakeTraySvc(QObject):
        iconChanged = pyqtSignal(object)
        iconRemoved = pyqtSignal(object)

        def __init__(self) -> None:
            super().__init__()
            self.icons: list[Any] = []

    fake_desktops = FakeDesktopSvc()
    fake_tray = FakeTraySvc()
    monkeypatch.setattr(desktops_mod, "WindowsDesktopService", lambda: fake_desktops)
    monkeypatch.setattr(systray_model_mod.SystrayIcons, "instance", lambda use_hook=True: fake_tray)
    monkeypatch.setattr(systray_model_mod, "app_data_path", lambda name: tmp_path / name)
    monkeypatch.setattr(systray_model_mod, "screen_id", lambda _name: "SCREEN")
    monkeypatch.setattr(power_session_mod, "GetTickCount64", lambda: 60_000)
    monkeypatch.setattr(user_account_mod, "get_windows_username", lambda: "Tester")
    monkeypatch.setattr(user_account_mod, "get_user_email", lambda: "")
    monkeypatch.setattr(user_account_mod, "get_account_type", lambda: "Local")
    monkeypatch.setattr(user_account_mod, "get_user_avatar_path", lambda: None)

    for widget_name, invoke_fn in (
        (
            "WindowsDesktops",
            lambda w: QMetaObject.invokeMethod(w, "openMenu", Qt.ConnectionType.DirectConnection, Q_ARG(int, 1)),
        ),
        ("PowerMenu", lambda w: QMetaObject.invokeMethod(w, "open", Qt.ConnectionType.DirectConnection)),
        (
            "Systray",
            lambda w: QMetaObject.invokeMethod(
                w, "openMenu", Qt.ConnectionType.DirectConnection, Q_ARG(QPointF, QPointF(100, 40))
            ),
        ),
    ):
        bar = make_bar(widgets={"left": [widget_name]}, animation={"type": "none"})
        wait(30)
        assert bar.item is not None
        widget = next(item for name, item in widget_items(bar.item) if name == widget_name)

        before = _open_windows()
        invoke_fn(widget)
        wait(20)
        opened = _open_windows() - before
        assert len(opened) == 1, f"{widget_name} did not open a menu window"
        menu_win = next(iter(opened))

        bar.close()
        wait(30)
        assert sip.isdeleted(menu_win) or not menu_win.isVisible(), f"{widget_name} leaked open menu after destruction"


def test_bar_menu_guards_null_bar_without_qml_warnings(make_bar: MakeBar, tmp_path: Path):
    from PyQt6.QtCore import QtMsgType, qInstallMessageHandler

    qml_warnings: list[str] = []
    previous_handler = qInstallMessageHandler(
        lambda mode, _ctx, msg: (
            qml_warnings.append(msg)
            if msg and mode in (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg) and "BarMenu.qml" in msg
            else None
        )
    )
    try:
        layout = _write_bar(tmp_path, 'import Yasb.Bar\n\nBar {\n    color: "#112233"\n}\n')
        bar = make_bar(layout=str(layout), animation={"type": "none"})
        wait(30)
        assert bar.item is not None
        before = _open_windows()
        QMetaObject.invokeMethod(
            bar.item, "openContextMenu", Qt.ConnectionType.DirectConnection, Q_ARG(QPointF, QPointF(200, 10))
        )
        menus = _open_windows() - before
        assert len(menus) == 1
        menu = next(iter(menus))
        # Destroy bar item while BarMenu exists: must close cleanly with zero BarMenu TypeErrors
        bar.close()
        wait(30)
        assert sip.isdeleted(menu) or not menu.isVisible()
        assert qml_warnings == []
    finally:
        qInstallMessageHandler(previous_handler)


# ---------------------------------------------------------------------------
# T07-2: AutoHideManager._belongs_to_bar() logical owner across popups & menus
# ---------------------------------------------------------------------------


def test_autohide_belongs_to_bar_recognizes_backdrop_popup_bar_menu_and_popup_window(
    make_bar: MakeBar, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    layout = _write_bar(
        tmp_path,
        "import QtQuick\nimport Yasb.Bar\nimport Yasb.Common\n\n"
        "Bar {\n"
        "    id: root\n"
        "    property alias bpopup: bpopup\n"
        "    property QtObject pwin: pwin\n"
        "    BackdropPopup {\n"
        "        id: bpopup\n"
        "        width: 200\n"
        "        height: 120\n"
        "        anchor: root\n"
        "        theme: root.theme\n"
        "        pinned: true\n"
        "        Rectangle { anchors.fill: parent }\n"
        "    }\n"
        "    PopupWindow {\n"
        "        id: pwin\n"
        "        width: 120\n"
        "        height: 80\n"
        "    }\n"
        "}\n",
    )
    bar = make_bar(layout=str(layout), auto_hide="always", reserve_space=False, animation={"type": "none"})
    other_bar = make_bar(layout=str(layout), auto_hide="always", reserve_space=False, animation={"type": "none"})
    wait(40)
    assert bar.autohide_manager is not None
    assert other_bar.autohide_manager is not None
    assert bar.item is not None

    # Move simulated cursor far away from all popups so only _belongs_to_bar() can keep the bar visible
    monkeypatch.setattr(QCursor, "pos", staticmethod(lambda: QPoint(-9999, -9999)))

    # 1. BackdropPopup keeps transientParent == None but owns logical ownerBar == bar
    bpopup = bar.item.property("bpopup")
    bwin = bpopup.findChild(QQuickWindow)
    assert isinstance(bwin, QWindow)
    assert bwin.transientParent() is None
    assert bwin.property("ownerBar") is bar
    QMetaObject.invokeMethod(bpopup, "open")
    wait(30)
    assert bar.autohide_manager._belongs_to_bar(bwin) is True
    assert other_bar.autohide_manager._belongs_to_bar(bwin) is False
    bar.autohide_manager.hide_bar()
    assert bar.isVisible()
    QMetaObject.invokeMethod(bpopup, "hide")

    # 2. PopupWindow declared inside Bar keeps transientParent == None and belongs to bar
    pwin = bar.item.property("pwin")
    assert isinstance(pwin, QWindow)
    assert pwin.transientParent() is None
    pwin.show()
    assert bar.autohide_manager._belongs_to_bar(pwin) is True
    assert other_bar.autohide_manager._belongs_to_bar(pwin) is False
    bar.autohide_manager.hide_bar()
    assert bar.isVisible()
    pwin.hide()

    # 3. BarMenu created with parent=null keeps transientParent == None and exposes ownerBar
    before_menu = _open_windows()
    QMetaObject.invokeMethod(
        bar.item, "openContextMenu", Qt.ConnectionType.DirectConnection, Q_ARG(QPointF, QPointF(200, 10))
    )
    menus = _open_windows() - before_menu
    assert len(menus) == 1
    menu = next(iter(menus))
    assert menu.transientParent() is None
    assert menu.property("ownerBar") is bar
    assert bar.autohide_manager._belongs_to_bar(menu) is True
    assert other_bar.autohide_manager._belongs_to_bar(menu) is False
    bar.autohide_manager.hide_bar()
    assert bar.isVisible()
    menu.close()


# ---------------------------------------------------------------------------
# T07-3 & T02-2 / T02-3: BarWindow._show() flush, cleanup isolation, PopupWindow
# ---------------------------------------------------------------------------


def test_bar_window_show_flushes_old_item_and_context_synchronously(make_bar: MakeBar, tmp_path: Path):
    layout = _write_bar(
        tmp_path,
        "import QtQuick\nimport Yasb.Bar\nimport Yasb.Common\n\n"
        "Bar {\n"
        "    property QtObject popup: popup\n"
        "    PopupWindow { id: popup; width: 100; height: 60 }\n"
        "}\n",
    )
    bar = make_bar(layout=str(layout), animation={"type": "none"})
    old_item = bar.item
    old_context = bar.context
    assert old_item is not None and old_context is not None
    old_popup = old_item.property("popup")
    assert isinstance(old_popup, QWindow)
    old_popup.show()
    assert old_popup.isVisible()

    # Without waiting for another event-loop tick, reload_qml must flush old_item & old_context synchronously
    assert bar.reload_qml({str(layout).lower()})
    assert sip.isdeleted(old_item)
    assert sip.isdeleted(old_context)
    assert sip.isdeleted(old_popup) or not old_popup.isVisible()


def test_bar_window_cleanup_deletes_trim_timer_and_isolates_backdrop_oserror(make_bar: MakeBar):
    bar = make_bar(animation={"type": "none"})
    old_item = bar.item
    assert old_item is not None

    class BrokenBackdrop:
        def close(self) -> None:
            raise OSError("RO_E_CLOSED")

    bar._backdrop_window = BrokenBackdrop()  # type: ignore[assignment]
    bar._trim_timer.start(1000)

    bar.cleanup()
    assert bar._backdrop_window is None
    assert bar.item is None
    assert bar.context is None
    assert sip.isdeleted(old_item)
    assert not bar._trim_timer.isActive()


def test_bar_window_init_catches_runtime_error_from_backdrop(
    qapp: QGuiApplication, fake_app_bar: None, monkeypatch: pytest.MonkeyPatch
):
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    monkeypatch.setattr(window_mod, "host_backdrop_supported", lambda: True)
    monkeypatch.setattr(window_mod, "BackdropWindow", MagicMock(side_effect=RuntimeError("compositor shut down")))

    screen = QGuiApplication.primaryScreen()
    assert screen is not None
    bar = BarWindow(engine, "backdrop-bar", screen, BarConfig.model_validate({"thickness": 30, "backdrop": True}))
    try:
        assert bar._backdrop_window is None
        assert bar.item is not None
    finally:
        bar.close()
        bar.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        sip.delete(engine)


def test_popup_window_place_guards_null_screen_and_uses_screen_height(qapp: QGuiApplication):
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    component = QQmlComponent(engine)
    component.setData(
        b"import QtQuick\nimport Yasb.Common\n\n"
        b"Item {\n"
        b"    id: root\n"
        b"    Item { id: detached; width: 20; height: 20 }\n"
        b"    PopupWindow { id: popup; width: 100; height: 80 }\n"
        b"    function callPlaceDetached() { popup.place(detached, 'top', 4, 'center'); return true }\n"
        b"}\n",
        QUrl("test_popup_place.qml"),
    )
    obj = component.create()
    assert obj is not None, [e.toString() for e in component.errors()]
    try:
        # Calling place() on an unattached Item (item.Screen == null) must return cleanly without TypeError
        result = QMetaObject.invokeMethod(
            obj,
            "callPlaceDetached",
            Qt.ConnectionType.DirectConnection,
            Q_RETURN_ARG("QVariant"),
        )
        assert result is True
        source = (Path(QML_IMPORT_PATH) / "Yasb" / "Common" / "PopupWindow.qml").read_text(encoding="utf-8")
        assert "desktopAvailableHeight" not in source
        assert "screen.virtualY + screen.height - height - 8" in source
    finally:
        obj.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        sip.delete(engine)


# ---------------------------------------------------------------------------
# T07-4: qml_window.py error cleanup, post-show registration, reopen & close
# ---------------------------------------------------------------------------


def test_qml_window_error_and_non_window_clean_up_unparented_properties(
    clean_qml_windows: QQmlEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    common = tmp_path / "Yasb" / "Common"
    common.mkdir(parents=True)
    (common / "Broken.qml").write_text("import QtQuick\nWindow {\n", encoding="utf-8")
    (common / "NotAWindow.qml").write_text("import QtQuick\nItem {}\n", encoding="utf-8")
    monkeypatch.setattr(qml_window, "QML_IMPORT_PATH", str(tmp_path))

    prop_err = QObject()
    assert qml_window.show_window(clean_qml_windows, "Broken", {"p": prop_err}) is None
    assert "Broken" not in qml_window._windows
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    assert sip.isdeleted(prop_err)

    prop_non_win = QObject()
    assert qml_window.show_window(clean_qml_windows, "NotAWindow", {"p": prop_non_win}) is None
    assert "NotAWindow" not in qml_window._windows
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    assert sip.isdeleted(prop_non_win)


def test_qml_window_pre_show_failure_does_not_poison_registry(
    clean_qml_windows: QQmlEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    common = tmp_path / "Yasb" / "Common"
    common.mkdir(parents=True)
    (common / "GoodWin.qml").write_text("import QtQuick\nWindow { property bool mica: false }\n", encoding="utf-8")
    monkeypatch.setattr(qml_window, "QML_IMPORT_PATH", str(tmp_path))
    monkeypatch.setattr(qml_window, "enable_mica", MagicMock(side_effect=OSError("DWM failure")))

    prop = QObject()
    with pytest.raises(OSError, match="DWM failure"):
        qml_window.show_window(clean_qml_windows, "GoodWin", {"p": prop})
    assert "GoodWin" not in qml_window._windows
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    assert sip.isdeleted(prop)

    # Once mica succeeds, GoodWin can open normally
    monkeypatch.setattr(qml_window, "enable_mica", lambda _hwnd: True)
    win = qml_window.show_window(clean_qml_windows, "GoodWin", {"p": QObject()})
    assert win is not None
    assert qml_window._windows.get("GoodWin") is win


def test_qml_window_reopen_restores_minimized_evicts_on_destroyed_and_forces_close(
    clean_qml_windows: QQmlEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    common = tmp_path / "Yasb" / "Common"
    common.mkdir(parents=True)
    # A window that rejects close() (never fires visibleChanged(False)) to test forced close_windows()
    (common / "StickyWin.qml").write_text(
        "import QtQuick\nWindow {\n    property bool mica: false\n    onClosing: e => { e.accepted = false }\n}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(qml_window, "QML_IMPORT_PATH", str(tmp_path))
    monkeypatch.setattr(qml_window, "enable_mica", lambda _hwnd: True)

    win = qml_window.show_window(clean_qml_windows, "StickyWin", {"p": QObject()})
    assert win is not None

    # Reopening while minimized restores normal state and cleans up unused unparented property
    normal_calls: list[None] = []
    monkeypatch.setattr(win, "windowStates", lambda: Qt.WindowState.WindowMinimized)
    monkeypatch.setattr(win, "showNormal", lambda: normal_calls.append(None))
    unused_prop = QObject()
    reopened = qml_window.show_window(clean_qml_windows, "StickyWin", {"p": unused_prop})
    assert reopened is win
    assert len(normal_calls) == 1
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    assert sip.isdeleted(unused_prop)

    # External destruction evicts _windows via destroyed signal
    sip.delete(win)
    assert "StickyWin" not in qml_window._windows

    # Reopen and test close_windows() forces eviction & deletion even when onClosing rejects close
    win2 = qml_window.show_window(clean_qml_windows, "StickyWin", {})
    assert win2 is not None
    assert "StickyWin" in qml_window._windows
    qml_window.close_windows()
    assert qml_window._windows == {}
    assert sip.isdeleted(win2)


# ---------------------------------------------------------------------------
# T07-5 & T02-6: BackdropPopup focus-loss after opening & hide() animation stop
# ---------------------------------------------------------------------------


def test_backdrop_popup_finish_opening_closes_when_unfocused_and_hide_stops_animations(
    make_bar: MakeBar, tmp_path: Path
):
    layout = _write_bar(
        tmp_path,
        "import QtQuick\nimport Yasb.Bar\nimport Yasb.Common\n\n"
        "Bar {\n"
        "    id: root\n"
        "    property alias popup: popup\n"
        "    property QtObject enterAnim: enterAnim\n"
        "    property QtObject exitAnim: exitAnim\n"
        "    BackdropPopup {\n"
        "        id: popup\n"
        "        property real reveal: 0\n"
        "        width: 200\n"
        "        height: 120\n"
        "        anchor: root\n"
        "        theme: root.theme\n"
        "        enter: NumberAnimation { id: enterAnim; target: popup; property: 'reveal'; to: 1; duration: 500 }\n"
        "        exit: NumberAnimation { id: exitAnim; target: popup; property: 'reveal'; to: 0; duration: 500 }\n"
        "        Rectangle { anchors.fill: parent }\n"
        "    }\n"
        "}\n",
    )
    bar = make_bar(layout=str(layout), animation={"type": "none"})
    assert bar.item is not None
    popup = bar.item.property("popup")
    enter_anim = bar.item.property("enterAnim")
    exit_anim = bar.item.property("exitAnim")

    # 1. hide() must stop running enter/exit animations and reset closing/opening flags (T02-6)
    QMetaObject.invokeMethod(popup, "open")
    assert enter_anim.property("running") is True
    QMetaObject.invokeMethod(popup, "hide")
    assert enter_anim.property("running") is False
    assert exit_anim.property("running") is False
    assert popup.property("closing") is False
    assert popup.property("opening") is False

    # 2. If activation is lost while opening == true, finishOpening() / activationCheck closes an unpinned popup
    other = QWindow()
    other.show()
    other.requestActivate()
    QMetaObject.invokeMethod(popup, "open")
    # Steal focus back to `other` before finishOpening() runs on the next tick
    other.requestActivate()
    wait(120)
    assert popup.property("closing") is True or not popup.property("visible")

    # 3. A pinned popup stays open even when unfocused
    popup.setProperty("pinned", True)
    QMetaObject.invokeMethod(popup, "hide")
    QMetaObject.invokeMethod(popup, "open")
    other.requestActivate()
    wait(120)
    assert popup.property("visible") is True
    assert popup.property("closing") is False

    QMetaObject.invokeMethod(popup, "hide")
    other.close()
    other.deleteLater()

    source = (Path(QML_IMPORT_PATH) / "Yasb" / "Common" / "BackdropPopup.qml").read_text(encoding="utf-8")
    assert "desktopAvailableHeight" not in source
    assert "screen.virtualY + screen.height - height - 8" in source


# ---------------------------------------------------------------------------
# T04-6: BarManager.on_config_modified() preserves _SharedClient handoff
# ---------------------------------------------------------------------------


def test_config_modified_preserves_glazewm_shared_client_across_bar_rebuild(
    qapp: QGuiApplication, fake_app_bar: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    widgets_dir = tmp_path / "widgets"
    widgets_dir.mkdir()
    monkeypatch.setattr(widget_files, "USER_WIDGETS_DIR", widgets_dir)
    monkeypatch.setattr(widget_files, "BUILTIN_WIDGETS_DIR", tmp_path / "builtin")
    for mod in (widget_files, window_mod, manager_mod):
        monkeypatch.setattr(mod, "show_alert", lambda *a, **k: None)
    monkeypatch.setattr(manager_mod, "display_monitors", lambda: {})
    monkeypatch.setattr(manager_mod, "WidgetHotkeys", lambda *_a, **_k: MagicMock())

    write_widget(
        widgets_dir,
        "glaze_probe",
        "import QtQuick\nimport Yasb\n\nItem {\n    property Item bar: null\n    GlazewmWorkspaceList { id: gw }\n}\n",
    )

    # Stub GlazewmClient without instantiating QWebSocket so we track connection lifecycle cleanly
    close_calls: list[None] = []
    _SharedClient._shared.clear()

    class FakeGlazewmClient(QObject):
        glazewm_connection_status = pyqtSignal(bool)
        workspaces_data_processed = pyqtSignal(list)
        tiling_direction_processed = pyqtSignal(object)
        binding_mode_processed = pyqtSignal(object)

        def __init__(self, uri: str, messages: list[str], parent: QObject | None = None) -> None:
            super().__init__(parent)
            self.uri = uri
            self.messages = messages
            self.connected = False
            self.monitors: list[Any] = []

        def connect(self) -> None:
            self.connected = True

        def close(self) -> None:
            close_calls.append(None)
            self.connected = False

    monkeypatch.setattr(glazewm_conn_mod, "GlazewmClient", FakeGlazewmClient)

    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    cfg1 = YasbConfig.model_validate(
        {"bars": {"main": {"thickness": 30, "widgets": {"left": ["glaze_probe"]}, "animation": {"type": "none"}}}}
    )
    cfg2 = YasbConfig.model_validate(
        {"bars": {"main": {"thickness": 34, "widgets": {"left": ["glaze_probe"]}, "animation": {"type": "none"}}}}
    )
    mgr = BarManager(cfg1, engine)
    try:
        mgr.initialize_bars()
        wait(40)
        assert len(_SharedClient._shared) == 1
        shared_before = next(iter(_SharedClient._shared.values()))
        assert shared_before._users == 1
        assert close_calls == []

        # Config modification rebuilds the bar: new widget must acquire before old _close_timer fires
        monkeypatch.setattr(manager_mod, "get_config", lambda **_k: cfg2)
        mgr.on_config_modified()
        wait(60)

        assert len(_SharedClient._shared) == 1
        shared_after = next(iter(_SharedClient._shared.values()))
        assert shared_after is shared_before
        assert shared_after._users == 1
        assert close_calls == []
    finally:
        mgr.shutdown()
        wait(20)
        _SharedClient._shared.clear()
        sip.delete(engine)
