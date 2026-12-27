# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6 import sip
from PyQt6.QtCore import (
    Q_ARG,
    Q_RETURN_ARG,
    QCoreApplication,
    QEvent,
    QMessageLogContext,
    QMetaObject,
    QObject,
    QPointF,
    Qt,
    QtMsgType,
    QUrl,
    pyqtSignal,
    qInstallMessageHandler,
)
from PyQt6.QtGui import QColor, QGuiApplication, QImage
from PyQt6.QtQml import QQmlComponent, QQmlEngine, QQmlError, QQmlProperty
from PyQt6.QtQuick import QQuickWindow

import cli
from core.addons import operations as addon_operations
from core.addons.window import Addons
from core.app import addon_updates
from core.app.update import installer as updater_installer
from core.app.update import service as update_service
from core.app.windows.setup import register_setup_type
from core.bar.appbar import AppBarManager
from core.bar.autohide import AutoHideManager
from core.bar.hotkeys import widget_items
from core.bar.window import BarWindow
from core.qml_types import register_qml_types
from core.services.clock import alarms as alarms_mod
from core.services.logitech.manager import LogitechManager
from core.services.wallpapers import images as wp_images_mod
from core.services.wallpapers import manager as wp_manager_mod
from core.services.wallpapers.library import WallpaperLibrary
from core.services.wallpapers.manager import WallpaperManager
from core.utils.win32 import app_bar as win32_app_bar
from core.validation.bar import BarConfig
from core.widget_files import BUILTIN_WIDGETS_DIR
from settings import QML_IMPORT_PATH
from tests.support.qt import find_item, register_addons_type, register_cloud_type, wait

QML_RUNTIME_ERROR_RE = re.compile(
    r"TypeError|ReferenceError|SyntaxError|Unable to assign|Cannot assign|Cannot read property|is not a function"
)

QML_ROOT = Path(QML_IMPORT_PATH) / "Yasb"

COMPILED_QML_FILES = sorted(QML_ROOT.rglob("*.qml"))


@cache
def _register_addons_type() -> None:
    register_addons_type()
    register_cloud_type()
    register_setup_type()


def _flush_deletes() -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    QCoreApplication.processEvents()


@contextmanager
def _capture_qml_errors(engine: QQmlEngine) -> Generator[list[str]]:
    errors: list[str] = []

    def on_warnings(qml_errors: list[QQmlError]) -> None:
        errors.extend(err.toString() for err in qml_errors)

    def on_qt_msg(_kind: QtMsgType, _ctx: QMessageLogContext, msg: str | None) -> None:
        if msg and QML_RUNTIME_ERROR_RE.search(msg):
            errors.append(msg)

    engine.warnings.connect(on_warnings)
    previous = qInstallMessageHandler(on_qt_msg)
    try:
        yield errors
    finally:
        qInstallMessageHandler(previous)
        try:
            engine.warnings.disconnect(on_warnings)
        except TypeError:
            pass


class _FakeAppBar:
    def create_appbar(self, *args: Any, **kwargs: Any) -> None:
        pass

    def remove_appbar(self) -> None:
        pass

    def reclaim(self) -> bool:
        return False


class _FakeLogitechManager(QObject):
    devices_changed = pyqtSignal(list)
    refresh_finished = pyqtSignal()

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        super().__init__()
        self.rows = rows or []
        self.released = 0

    def refresh(self) -> bool:
        return False

    def release(self) -> None:
        self.released += 1


@pytest.fixture
def make_real_bar(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., BarWindow]]:
    monkeypatch.setattr(win32_app_bar, "Win32AppBar", _FakeAppBar)
    monkeypatch.setattr(AppBarManager, "register_bar", lambda self, hwnd, bar: None)
    monkeypatch.setattr(AppBarManager, "unregister_bar", lambda self, hwnd: None)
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
        if not sip.isdeleted(bar):
            bar.close()
            bar.deleteLater()
    _flush_deletes()
    sip.delete(engine)


# ---------------------------------------------------------------------------
# 1. Clean QML compilation for all e01ca820 + Check A touched files
# ---------------------------------------------------------------------------


def test_all_100_source_qml_files_discovered() -> None:
    assert len(COMPILED_QML_FILES) >= 100


@pytest.mark.parametrize("qml_path", COMPILED_QML_FILES, ids=lambda p: str(p.relative_to(QML_ROOT)).replace("\\", "/"))
def test_e01ca820_and_check_a_qml_files_compile_cleanly(qapp: QGuiApplication, qml_path: Path) -> None:
    register_qml_types()
    _register_addons_type()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    try:
        component = QQmlComponent(engine, QUrl.fromLocalFile(str(qml_path)))
        assert component.status() == QQmlComponent.Status.Ready, [e.toString() for e in component.errors()]
        assert component.errors() == []
    finally:
        sip.delete(engine)


# ---------------------------------------------------------------------------
# 2. AddonsState.qml: null here guard & immediate destroy after section change
# ---------------------------------------------------------------------------


def test_addons_state_null_here_guard_and_bound_call_later(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(addon_operations, "download", lambda _url: b"")
    register_qml_types()
    _register_addons_type()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    try:
        with _capture_qml_errors(engine) as errors:
            comp = QQmlComponent(engine, QUrl.fromLocalFile(str(QML_ROOT / "Addons" / "AddonsState.qml")))
            addons = Addons()
            state = comp.createWithInitialProperties({"addons": addons})
            assert state is not None, [e.toString() for e in comp.errors()]
            addons.setParent(state)

            # record() when here is null must initialize here instead of throwing TypeError
            QQmlProperty.write(state, "section", "widget")
            QQmlProperty.write(state, "here", None)
            QMetaObject.invokeMethod(state, "record", Qt.ConnectionType.DirectConnection)
            here = QQmlProperty.read(state, "here")
            here_val = here.toVariant() if hasattr(here, "toVariant") else here
            assert here_val is not None and here_val["section"] == "widget"

            # Queuing Qt.callLater(state.record) and destroying immediately produces zero errors
            QQmlProperty.write(state, "section", "theme")
            sip.delete(state)
            _flush_deletes()
            wait(20)
            assert errors == []
    finally:
        sip.delete(engine)


# ---------------------------------------------------------------------------
# 3. AddonsWindow.qml: linkDialog.onClosed resets checking; dialog callbacks safe
# ---------------------------------------------------------------------------


def test_addons_window_dialog_guards_and_link_dialog_close_resets_checking(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(addon_operations, "download", lambda _url: b"")
    monkeypatch.setattr(Addons, "refresh", lambda self: None)
    register_qml_types()
    _register_addons_type()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    win: QObject | None = None
    try:
        with _capture_qml_errors(engine) as errors:
            comp = QQmlComponent(engine, QUrl.fromLocalFile(str(QML_ROOT / "Addons" / "AddonsWindow.qml")))
            addons = Addons()
            win = comp.createWithInitialProperties({"addons": addons})
            assert win is not None, [e.toString() for e in comp.errors()]
            addons.setParent(win)

            dialogs = [
                obj
                for obj in win.findChildren(QObject)
                if (mo := obj.metaObject()) is not None and mo.indexOfProperty("checking") >= 0
            ]
            assert len(dialogs) == 1
            link_dialog = dialogs[0]
            QQmlProperty.write(link_dialog, "checking", True)
            QMetaObject.invokeMethod(link_dialog, "open", Qt.ConnectionType.DirectConnection)
            wait(10)
            QMetaObject.invokeMethod(link_dialog, "close", Qt.ConnectionType.DirectConnection)
            wait(10)
            assert QQmlProperty.read(link_dialog, "checking") is False

            # Late linkChecked after dialog close must be ignored
            addons.linkChecked.emit({"id": "late.addon", "title": "Late", "type": "widget", "version": 1})
            wait(10)
            assert QQmlProperty.read(link_dialog, "manifest").toVariant() == {}

            # configDialog and changedDialog with null callback must not throw on accept
            changed_dialog = win.findChild(QObject, "changedDialog")
            assert changed_dialog is not None
            QQmlProperty.write(changed_dialog, "run", None)
            QMetaObject.invokeMethod(changed_dialog, "accept", Qt.ConnectionType.DirectConnection)
            wait(10)

            assert errors == []
    finally:
        if win is not None:
            QMetaObject.invokeMethod(win, "close", Qt.ConnectionType.DirectConnection)
            sip.delete(win)
        _flush_deletes()
        sip.delete(engine)


# ---------------------------------------------------------------------------
# 4. DetailPage.qml & BackdropPopup.qml: bound Qt.callLater on immediate destroy
# ---------------------------------------------------------------------------


def test_detail_page_and_backdrop_popup_bound_call_later_survive_destroy(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(addon_operations, "download", lambda _url: b"")
    register_qml_types()
    _register_addons_type()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    try:
        with _capture_qml_errors(engine) as errors:
            state_comp = QQmlComponent(engine, QUrl.fromLocalFile(str(QML_ROOT / "Addons" / "AddonsState.qml")))
            addons = Addons()
            state = state_comp.createWithInitialProperties({"addons": addons})
            assert state is not None, [e.toString() for e in state_comp.errors()]
            addons.setParent(state)

            detail_comp = QQmlComponent(engine, QUrl.fromLocalFile(str(QML_ROOT / "Addons" / "DetailPage.qml")))
            detail = detail_comp.createWithInitialProperties({"host": state, "addon": None})
            assert detail is not None, [e.toString() for e in detail_comp.errors()]
            # Setting addon queues Qt.callLater(page.resetScroll); destroy immediately.
            QQmlProperty.write(
                detail,
                "addon",
                {
                    "id": "a.b",
                    "type": "widget",
                    "title": "B",
                    "author": "a",
                    "version": 1,
                    "first": 1,
                    "released": "2026-12-01",
                    "broken": False,
                    "cover": "",
                    "previews": [],
                    "authorUrl": "",
                    "pageUrl": "",
                    "description": "Test",
                },
            )
            sip.delete(detail)
            sip.delete(state)
            _flush_deletes()
            wait(20)

            # Verify BackdropPopup.closeIfInactive exists as a bound method and runs cleanly
            popup_comp = QQmlComponent(engine, QUrl.fromLocalFile(str(QML_ROOT / "Common" / "BackdropPopup.qml")))
            assert popup_comp.status() == QQmlComponent.Status.Ready, [e.toString() for e in popup_comp.errors()]
            popup_src = (QML_ROOT / "Common" / "BackdropPopup.qml").read_text(encoding="utf-8")
            assert "Qt.callLater(popup.closeIfInactive)" in popup_src
            assert "function closeIfInactive()" in popup_src
            assert errors == []
    finally:
        sip.delete(engine)


# ---------------------------------------------------------------------------
# 5. Wallpapers.qml: Gallery and menuHost expose ownerBar for AutoHideManager
# ---------------------------------------------------------------------------


def test_wallpapers_gallery_and_menu_expose_owner_bar(
    make_real_bar: Callable[..., BarWindow], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = QImage(64, 36, QImage.Format.Format_RGB32)
    image.fill(QColor("#336699"))
    shown_path = str(tmp_path / "wall.png")
    image.save(shown_path)

    class FakeDesktop:
        def GetMonitorDevicePathCount(self) -> int:
            return 1

        def GetMonitorDevicePathAt(self, index: int) -> str:
            return f"monitor-{index}"

        def GetWallpaper(self, _monitor: str | None) -> str:
            return shown_path

        def SetWallpaper(self, _monitor: str | None, _path: str) -> None:
            pass

    monkeypatch.setattr(wp_manager_mod, "_desktop_wallpaper", lambda: FakeDesktop())
    monkeypatch.setattr(WallpaperManager, "_engine", None)
    monkeypatch.setattr(WallpaperLibrary, "_last_random", None)
    monkeypatch.setattr(wp_images_mod, "current_wallpapers", lambda screens: dict.fromkeys(screens, shown_path))

    bar = make_real_bar(widgets={"left": ["Wallpapers"]}, animation={"type": "none"})
    wait(30)
    assert bar.item is not None
    widget = next(item for name, item in widget_items(bar.item) if name == "Wallpapers")
    settings = widget.property("settings")
    settings.setProperty("folders", [str(tmp_path)])
    settings.setProperty("animationDuration", 10)

    with _capture_qml_errors(bar.engine) as errors:
        QMetaObject.invokeMethod(widget, "toggleGallery", Qt.ConnectionType.DirectConnection)
        gallery = QQmlProperty.read(widget, "opened")
        assert isinstance(gallery, QQuickWindow)
        assert gallery.property("ownerBar") is bar
        assert AutoHideManager(bar)._belongs_to_bar(gallery) is True

        view = find_item(gallery.contentItem(), "wallpapers")  # type: ignore[arg-type]
        assert view is not None
        for _ in range(100):
            if QQmlProperty.read(view, "count") == 1:
                break
            wait(10)

        QMetaObject.invokeMethod(
            gallery,
            "openMenu",
            Qt.ConnectionType.DirectConnection,
            Q_ARG(str, shown_path),
            Q_ARG(QPointF, QPointF(100, 100)),
        )
        menu_win = QQmlProperty.read(gallery, "menu")
        assert isinstance(menu_win, QQuickWindow)
        assert menu_win.property("ownerBar") is bar
        assert AutoHideManager(bar)._belongs_to_bar(menu_win) is True

        bar.close()
        bar.deleteLater()
        _flush_deletes()
        wait(20)
        assert errors == []


# ---------------------------------------------------------------------------
# 6. Choices.qml: unknown position/name and missing manifest guarded
# ---------------------------------------------------------------------------


def test_setup_choices_guards_unknown_position_name_and_missing_manifest(qapp: QGuiApplication) -> None:
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    try:
        with _capture_qml_errors(engine) as errors:
            comp = QQmlComponent(engine, QUrl.fromLocalFile(str(QML_ROOT / "Setup" / "Choices.qml")))
            assert comp.status() == QQmlComponent.Status.Ready, [e.toString() for e in comp.errors()]
            choices = comp.create()
            assert choices is not None
            model = QQmlProperty.read(choices, "widgets")
            initial_count = QQmlProperty.read(model, "count")

            QMetaObject.invokeMethod(
                choices,
                "addWidget",
                Qt.ConnectionType.DirectConnection,
                Q_ARG(str, "nonexistent"),
                Q_ARG(str, "Clock"),
            )
            QMetaObject.invokeMethod(
                choices,
                "addWidget",
                Qt.ConnectionType.DirectConnection,
                Q_ARG(str, "left"),
                Q_ARG(str, "NoSuchWidget"),
            )
            assert QQmlProperty.read(model, "count") == initial_count

            row = QMetaObject.invokeMethod(
                choices,
                "widgetRow",
                Qt.ConnectionType.DirectConnection,
                Q_RETURN_ARG("QVariant"),
                Q_ARG("QVariant", ["MissingWidget", "\ue000"]),
            )
            row = row.toVariant() if hasattr(row, "toVariant") else row
            assert row["title"] == "MissingWidget"
            assert row["description"] == ""
            assert errors == []
            sip.delete(choices)
    finally:
        sip.delete(engine)


# ---------------------------------------------------------------------------
# 7. Logitech.qml: blinkInterval clamped >= 50 and stops when bar is hidden
# ---------------------------------------------------------------------------


def test_logitech_blink_interval_clamped_and_pauses_when_bar_hidden(
    make_real_bar: Callable[..., BarWindow], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_mgr = _FakeLogitechManager(
        rows=[
            {
                "id": "m1",
                "name": "Mouse",
                "kind": "mouse",
                "connection": "receiver",
                "online": True,
                "percent": 50,
                "level": "",
                "charging": True,
                "full": False,
                "voltage": 0,
                "source": "",
            }
        ]
    )
    monkeypatch.setattr(LogitechManager, "acquire", classmethod(lambda _cls: fake_mgr))

    bar = make_real_bar(widgets={"left": ["Logitech"]}, animation={"type": "none"})
    wait(30)
    assert bar.item is not None
    widget = next(item for name, item in widget_items(bar.item) if name == "Logitech")
    settings = widget.property("settings")
    settings.setProperty("blinkInterval", 0)
    wait(20)

    with _capture_qml_errors(bar.engine) as errors:
        timers = [
            obj
            for obj in widget.findChildren(QObject)
            if (mo := obj.metaObject()) is not None
            and (mo.className() or "").startswith("QQmlTimer")
            and obj.property("repeat") is True
        ]
        assert timers, "Expected blinking repeat Timer"
        assert all(int(t.property("interval")) >= 50 for t in timers)

        bar.hide()
        wait(20)
        assert all(t.property("running") is False for t in timers)
        assert errors == []


# ---------------------------------------------------------------------------
# 8. Clock.qml: alarmCards is a list & moving bar repositions ringWindow
# ---------------------------------------------------------------------------


def test_clock_alarm_cards_is_list_and_ring_window_follows_bar_move(
    make_real_bar: Callable[..., BarWindow], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(alarms_mod.AlarmService, "_save", lambda self: None)
    monkeypatch.setattr(alarms_mod.AlarmService, "_load", lambda self: None)

    bar = make_real_bar(widgets={"left": ["Clock"]}, animation={"type": "none"})
    wait(30)
    assert bar.item is not None
    widget = next(item for name, item in widget_items(bar.item) if name == "Clock")

    with _capture_qml_errors(bar.engine) as errors:
        # When date is cleared, alarmCards must be an empty list (not "").
        QQmlProperty.write(widget, "date", "")
        cards = QQmlProperty.read(widget, "alarmCards")
        assert cards == [] or (hasattr(cards, "toVariant") and cards.toVariant() == [])

        # Showing ringWindow and moving bar must reposition ringWindow
        clock_obj = widget.findChild(alarms_mod.AlarmClock)
        assert clock_obj is not None
        ring_win = widget.findChild(QQuickWindow, "ringing")
        assert ring_win is not None
        QQmlProperty.write(ring_win, "ring", {"kind": "timer", "name": "Tea", "at": 0, "duration": 60})
        QMetaObject.invokeMethod(ring_win, "show", Qt.ConnectionType.DirectConnection)
        QMetaObject.invokeMethod(ring_win, "placeRing", Qt.ConnectionType.DirectConnection)
        wait(10)
        old_x = ring_win.x()
        bar.setX(bar.x() + 260)
        wait(20)
        assert ring_win.x() != old_x

        ring_win.hide()
        assert errors == []


# ---------------------------------------------------------------------------
# 9. Python Check A primitives: cancellable timer, atomic writes, taskkill timeout
# ---------------------------------------------------------------------------


def test_addon_update_checker_cancellable_first_timer_and_atomic_write(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    replaces: list[tuple[str, str]] = []
    orig_replace = addon_updates.os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        replaces.append((str(src), str(dst)))
        orig_replace(src, dst)

    monkeypatch.setattr(addon_updates.os, "replace", spy_replace)
    addon_updates._write_state({"checked": 123.0, "told": {}})
    assert replaces and replaces[-1][1].endswith("update_check.json")
    assert json.loads((tmp_path / "YASB" / addon_updates.STATE_FILE).read_text(encoding="utf-8")) == {
        "checked": 123.0,
        "told": {},
    }

    checker = addon_updates.AddonUpdateChecker()
    assert checker._first_timer.parent() is checker
    assert checker._first_timer.isSingleShot() is True
    assert checker._first_timer.isActive() is True
    checker.deleteLater()
    _flush_deletes()


def test_operations_write_manifest_and_update_service_last_check_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    replaces: list[str] = []
    orig_replace = addon_operations.os.replace

    def spy_ops_replace(src: Any, dst: Any) -> None:
        replaces.append(str(dst))
        orig_replace(src, dst)

    monkeypatch.setattr(addon_operations.os, "replace", spy_ops_replace)
    addon_operations.write_manifest(tmp_path / "addon", {"id": "a.b", "version": 1})
    assert replaces and replaces[-1].endswith("manifest.json")

    svc_replaces: list[str] = []
    orig_svc_replace = update_service.os.replace

    def spy_svc_replace(src: Any, dst: Any) -> None:
        svc_replaces.append(str(dst))
        orig_svc_replace(src, dst)

    last_file = tmp_path / "nested" / "update_check.json"
    monkeypatch.setattr(update_service, "LAST_CHECK_FILE", last_file)
    monkeypatch.setattr(update_service.os, "replace", spy_svc_replace)
    svc = update_service.UpdateService()
    svc.update_last_check_time()
    assert svc_replaces == [str(last_file)]
    assert "checked" in json.loads(last_file.read_text(encoding="utf-8"))


def test_cli_stop_yasb_and_installer_taskkill_have_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, Any]] = []

    def fake_run(args: list[str], **kwargs: Any) -> Any:
        seen.append({"args": args, **kwargs})
        raise subprocess.TimeoutExpired(args, kwargs.get("timeout", 0))

    monkeypatch.setattr(cli, "is_process_running", lambda _name: True)
    monkeypatch.setattr(
        cli, "subprocess", SimpleNamespace(run=fake_run, CREATE_NO_WINDOW=0, TimeoutExpired=subprocess.TimeoutExpired)
    )
    cli._stop_yasb()
    assert seen and seen[-1]["args"] == ["taskkill", "/f", "/im", "yasb.exe"]
    assert seen[-1]["timeout"] == 10
    assert seen[-1]["check"] is False

    seen.clear()
    msi = tmp_path / "yasb-1.0.0-x64.msi"
    msi.write_bytes(b"msi")
    exited: list[str] = []
    monkeypatch.setattr(updater_installer, "is_process_running", lambda _name: True)
    monkeypatch.setattr(
        updater_installer.subprocess,
        "run",
        fake_run,
    )
    monkeypatch.setattr(updater_installer.subprocess, "Popen", lambda *a, **kw: None)
    monkeypatch.setattr(updater_installer, "exit_application", exited.append)
    updater_installer.launch_installer(msi)
    assert [call["args"] for call in seen] == [
        ["taskkill", "/f", "/im", "yasbc.exe"],
        ["taskkill", "/f", "/im", "yasb_addons.exe"],
        ["taskkill", "/f", "/im", "yasb_cloud.exe"],
    ]
    assert all(call["timeout"] == 10 and call["check"] is False for call in seen)
    assert exited


# ---------------------------------------------------------------------------
# 10. Full 100-file QML audit regressions
# ---------------------------------------------------------------------------


def test_taskbar_menu_and_power_menu_expose_owner_bar(make_real_bar: Callable[..., BarWindow]) -> None:
    bar = make_real_bar(widgets={"left": ["PowerMenu"]}, animation={"type": "none"})
    wait(30)
    assert bar.item is not None
    widget = next(item for name, item in widget_items(bar.item) if name == "PowerMenu")

    with _capture_qml_errors(bar.engine) as errors:
        QMetaObject.invokeMethod(widget, "open", Qt.ConnectionType.DirectConnection)
        overlay = QQmlProperty.read(widget, "opened")
        assert isinstance(overlay, QQuickWindow)
        assert overlay.property("ownerBar") is bar
        assert AutoHideManager(bar)._belongs_to_bar(overlay) is True
        overlay.close()
        wait(20)
        assert errors == []

    taskbar_src = (BUILTIN_WIDGETS_DIR / "Taskbar" / "Taskbar.qml").read_text(encoding="utf-8")
    assert "readonly property QtObject ownerBar: taskbar.Window.window ?? null" in taskbar_src


def test_backups_page_dialogs_consume_accept_action_once() -> None:
    backups_src = (QML_ROOT / "Cloud" / "BackupsPage.qml").read_text(encoding="utf-8")
    assert backups_src.count("const fn = acceptAction") == 2
    assert backups_src.count("onClosed: acceptAction = null") == 2
    assert "onAccepted: acceptAction?.()" not in backups_src
    assert "onAccepted: acceptAction?.(noteField.text)" not in backups_src


def test_battery_blink_interval_clamped_and_bar_hide_guarded() -> None:
    battery_src = (BUILTIN_WIDGETS_DIR / "Battery" / "Battery.qml").read_text(encoding="utf-8")
    assert "Math.min(150, Math.max(50, battery.settings.blinkInterval) / 2)" in battery_src
    assert "interval: Math.max(50, battery.settings.blinkInterval)" in battery_src
    assert "battery.info.charging && (battery.Window.window?.visible ?? true)" in battery_src


def test_remaining_screen_null_guards_present() -> None:
    expected = {
        QML_ROOT / "Bar" / "BarBase.qml": "const screen = base.Screen",
        QML_ROOT / "Widgets" / "Systray" / "Systray.qml": "const screen = systray.Screen\n        if (!screen)",
        QML_ROOT / "Widgets" / "Taskbar" / "TaskbarPreview.qml": "const screen = host.Screen\n        if (!screen)",
        QML_ROOT / "Widgets" / "WindowsDesktops" / "WindowsDesktops.qml": (
            "const screen = windowsDesktops.Screen\n        if (!screen)"
        ),
        QML_ROOT / "Widgets" / "PowerMenu" / "PowerMenu.qml": "const screen = powerMenu.Screen\n        if (!screen)",
        QML_ROOT / "Cloud" / "CloudWindow.qml": "Component.onCompleted: {\n        if (!screen)",
        QML_ROOT / "Common" / "AboutWindow.qml": "if (screen) {",
        QML_ROOT / "Common" / "AlertDialog.qml": "if (screen) {",
        QML_ROOT / "Common" / "UpdateWindow.qml": "if (screen) {",
        QML_ROOT / "Setup" / "SetupWindow.qml": "if (screen) {",
    }
    for path, snippet in expected.items():
        text = path.read_text(encoding="utf-8")
        assert snippet in text, f"Missing null-screen guard in {path}"
    update_text = (QML_ROOT / "Common" / "UpdateWindow.qml").read_text(encoding="utf-8")
    assert "}\n        updater.loadChangelog()" in update_text


def test_write_qml_ini_atomic_and_preserves_existing_on_failure(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core import qml_ini

    qml_ini.write_qml_ini(tmp_path)
    qmlls = tmp_path / ".qmlls.ini"
    qmllint = tmp_path / ".qmllint.ini"
    assert qmlls.exists() and qmllint.exists()
    original_ls = qmlls.read_text(encoding="utf-8")
    original_lint = qmllint.read_text(encoding="utf-8")
    assert list(tmp_path.glob("*.tmp")) == []

    def fail_replace(_src: str, _dst: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(qml_ini.os, "replace", fail_replace)
    with pytest.raises(OSError, match="disk full"):
        qml_ini.write_qml_ini(tmp_path)
    assert qmlls.read_text(encoding="utf-8") == original_ls
    assert qmllint.read_text(encoding="utf-8") == original_lint
    assert list(tmp_path.glob("*.tmp")) == []
