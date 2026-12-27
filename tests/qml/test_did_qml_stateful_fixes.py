# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportUnknownVariableType=false

from __future__ import annotations

import copy
import os
import re
import subprocess
import sys
import textwrap
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from datetime import date, datetime, time
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6 import sip
from PyQt6.QtCore import (
    Q_ARG,
    QByteArray,
    QCoreApplication,
    QEvent,
    QMessageLogContext,
    QMetaObject,
    QObject,
    QPointF,
    Qt,
    QTimer,
    QtMsgType,
    QUrl,
    pyqtSignal,
    pyqtSlot,
    qInstallMessageHandler,
)
from PyQt6.QtGui import QColor, QGuiApplication, QImage, QWindow
from PyQt6.QtQml import QQmlComponent, QQmlEngine, QQmlError, QQmlProperty
from PyQt6.QtQuick import QQuickItem, QQuickWindow
from winrt.windows.devices.radios import RadioAccessStatus, RadioKind, RadioState

from core.addons import operations as addon_operations
from core.addons.window import Addons
from core.bar.appbar import AppBarManager
from core.bar.autohide import AutoHideManager
from core.bar.hotkeys import widget_items
from core.bar.window import BarWindow
from core.qml_types import register_qml_types
from core.services.apps.reader import StartApp
from core.services.apps.service import StartApps
from core.services.launchpad import apps as launchpad_apps_mod
from core.services.launchpad.apps import LaunchpadApps, LaunchpadLayout
from core.services.media.art import MEDIA_ART_PROVIDER, MediaArtProvider
from core.services.media.media import MediaInfo, MediaService
from core.services.network import wifi as wifi_mod
from core.services.network.connections import ConnectionWatcher
from core.services.network.wlan import ScanStatus, WifiNetwork
from core.services.network_traffic.monitor import EMPTY_DATA, EMPTY_HISTORY, TrafficSampler
from core.services.quick_launch.base_provider import ProviderResult
from core.services.quick_launch.search import QuickLaunchSearch
from core.services.quick_launch.service import QuickLaunchService
from core.services.server_monitor import service as server_monitor_service
from core.services.systray import model as systray_model_mod
from core.services.systray.model import SystrayModel
from core.services.volume import output as volume_output_mod
from core.services.wallpapers import images as wp_images_mod
from core.services.wallpapers import manager as wp_manager_mod
from core.services.wallpapers.library import WallpaperLibrary
from core.services.wallpapers.manager import WallpaperManager
from core.services.weather import forecast as weather_forecast_mod
from core.services.weather.api import CURRENT_FIELDS, DAILY_FIELDS, HOURLY_FIELDS
from core.services.weather.forecast import ForecastFeed
from core.services.weather.location import LOCATION_FILE
from core.services.windows_desktops import desktops as desktops_mod
from core.services.windows_desktops.com import DesktopInfo
from core.utils.icons.image_provider import ICON_PROVIDER, IconImageProvider
from core.utils.system import app_data_path
from core.utils.win32 import app_bar as win32_app_bar
from core.validation.bar import BarConfig
from core.widget_files import BUILTIN_WIDGETS_DIR
from settings import QML_IMPORT_PATH
from tests.support.audio import FakeAudioService
from tests.support.bar import create_with_bar
from tests.support.network import FakeWatcher, connection
from tests.support.qt import find_item, register_addons_type, wait

MODIFIED_QML_FILES = [
    BUILTIN_WIDGETS_DIR / "Media" / "Media.qml",
    BUILTIN_WIDGETS_DIR / "QuickLaunch" / "QuickLaunch.qml",
    BUILTIN_WIDGETS_DIR / "Launchpad" / "Launchpad.qml",
    BUILTIN_WIDGETS_DIR / "NetworkTraffic" / "NetworkTraffic.qml",
    BUILTIN_WIDGETS_DIR / "Network" / "Network.qml",
    BUILTIN_WIDGETS_DIR / "WindowsDesktops" / "WindowsDesktops.qml",
    BUILTIN_WIDGETS_DIR / "Systray" / "Systray.qml",
    Path(QML_IMPORT_PATH) / "Yasb" / "Addons" / "AddonCell.qml",
    BUILTIN_WIDGETS_DIR / "Wallpapers" / "Wallpapers.qml",
    BUILTIN_WIDGETS_DIR / "Weather" / "Weather.qml",
    BUILTIN_WIDGETS_DIR / "PowerPlan" / "PowerPlan.qml",
    BUILTIN_WIDGETS_DIR / "ServerMonitor" / "ServerMonitor.qml",
]

QML_RUNTIME_ERROR_RE = re.compile(
    r"TypeError|ReferenceError|SyntaxError|Unable to assign|Cannot assign|Cannot read property|is not a function"
)


@cache
def _register_addons_type() -> None:
    register_addons_type()


def _class_name(obj: QObject) -> str:
    meta = obj.metaObject()
    return (meta.className() if meta is not None else "") or ""


def _until(condition: Callable[[], Any], timeout_ms: int = 2000) -> None:
    for _ in range(max(1, timeout_ms // 10)):
        if condition():
            return
        wait(10)
    assert condition()


def _open_windows() -> set[QWindow]:
    return {w for w in QGuiApplication.topLevelWindows() if w.isVisible()}


def _flush_deletes() -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    QCoreApplication.processEvents()


def _find_backdrop_popup(widget: QObject, name: str | None = None) -> QObject:
    if name is not None:
        found = widget.findChild(QObject, name)
        assert found is not None, f"BackdropPopup {name!r} not found"
        return found
    for child in widget.findChildren(QObject):
        if _class_name(child).startswith("BackdropPopup"):
            return child
    raise AssertionError("BackdropPopup not found")


def _find_menus(root: QObject) -> list[QObject]:
    return [
        obj
        for obj in root.findChildren(QObject)
        if "Menu" in _class_name(obj)
        and "MenuItem" not in _class_name(obj)
        and "MenuSeparator" not in _class_name(obj)
        and (mo := obj.metaObject()) is not None
        and mo.indexOfProperty("popupType") >= 0
    ]


def _find_menu_items(menu: QObject) -> list[QObject]:
    items: list[QObject] = []
    count = menu.property("count")
    if isinstance(count, int):
        for idx in range(count):
            item = QMetaObject.invokeMethod(
                menu,
                "itemAt",
                Qt.ConnectionType.DirectConnection,
                Q_ARG(int, idx),
            )
            if (
                isinstance(item, QObject)
                and (mo := item.metaObject()) is not None
                and mo.indexOfSignal("triggered()") >= 0
            ):
                items.append(item)
    if not items:
        items = [
            obj
            for obj in menu.findChildren(QObject)
            if "MenuItem" in _class_name(obj)
            and (mo := obj.metaObject()) is not None
            and mo.indexOfSignal("triggered()") >= 0
        ]
    return items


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
# 1. Compilation check for every modified QML file
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("qml_path", MODIFIED_QML_FILES, ids=lambda p: p.name)
def test_all_modified_qml_files_compile_cleanly(qapp: QGuiApplication, qml_path: Path):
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
# A3-1: Media.qml null media.app volume popover & slider guard
# ---------------------------------------------------------------------------


def test_media_volume_popover_and_slider_guard_null_app(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(MediaService, "_run", lambda _self: None)
    monkeypatch.setattr(MediaService, "_instance", None)
    service = MediaService.instance()
    service._players["unknown"] = MediaInfo("unknown", "Unknown", "unknown.exe", title="Song", artist="Band")
    service._current = "unknown"
    service._publish()

    audio = FakeAudioService()
    monkeypatch.setattr(volume_output_mod, "AudioOutputService", lambda: audio)
    monkeypatch.setattr(volume_output_mod, "get_aumid_for_process", lambda _pid: "")

    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    engine.addImageProvider(MEDIA_ART_PROVIDER, MediaArtProvider())
    engine.addImageProvider(ICON_PROVIDER, IconImageProvider())
    host = QQuickWindow()
    widget: QQuickItem | None = None
    try:
        with _capture_qml_errors(engine) as errors:
            component = QQmlComponent(engine, QUrl.fromLocalFile(str(BUILTIN_WIDGETS_DIR / "Media" / "Media.qml")))
            widget = create_with_bar(component)
            assert isinstance(widget, QQuickItem), [e.toString() for e in component.errors()]
            widget.setParentItem(host.contentItem())
            host.show()
            wait(20)

            assert widget.property("app") is None
            popup = _find_backdrop_popup(widget)
            popup_window = QQmlProperty.read(popup, "window")
            assert isinstance(popup_window, QQuickWindow)
            content = popup_window.contentItem()
            assert content is not None

            sliders = [obj for obj in widget.findChildren(QQuickItem) if "Slider" in _class_name(obj)]
            volume_slider = next(
                s
                for s in sliders
                if s.property("orientation") in (Qt.Orientation.Vertical, Qt.Orientation.Vertical.value)
            )
            volume_popover = volume_slider.parentItem()
            assert volume_popover is not None

            # With media.app === null, setting volumeShown = true must keep popover hidden and slider safe.
            QQmlProperty.write(popup, "volumeShown", True)
            wait(10)
            assert volume_popover.property("visible") is False

            before_level = audio.app_volume.level
            volume_slider.setProperty("value", 25)
            QMetaObject.invokeMethod(volume_slider, "moved", Qt.ConnectionType.DirectConnection)
            wait(10)
            assert audio.app_volume.level == before_level

            # Switch to Spotify where media.app resolves: popover shows and slider updates volume.
            service._players["spotify"] = MediaInfo("spotify", "Spotify", "spotify.exe", title="Track", artist="Artist")
            service._current = "spotify"
            service._publish()
            [audio_output] = [child for child in widget.children() if isinstance(child, volume_output_mod.AudioOutput)]
            audio_output.refreshApps()
            wait(20)
            assert widget.property("app") is not None
            assert volume_popover.property("visible") is True

            volume_slider.setProperty("value", 42)
            QMetaObject.invokeMethod(volume_slider, "moved", Qt.ConnectionType.DirectConnection)
            wait(10)
            assert abs(audio.app_volume.level - 0.42) < 0.02
            assert errors == []
    finally:
        if widget is not None:
            widget.setParentItem(None)
            sip.delete(widget)
        host.close()
        sip.delete(host)
        _flush_deletes()
        sip.delete(engine)


# ---------------------------------------------------------------------------
# A3-2: QuickLaunch.qml resultMenu/fieldMenu close on !visible & modelReset,
#       and resultMenu.currentIndex reset before replacing actions
# ---------------------------------------------------------------------------


def test_quick_launch_closes_menus_and_resets_current_index(qapp: QGuiApplication):
    service = QuickLaunchService.instance()
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    host = QQuickWindow()
    widget: QQuickItem | None = None
    try:
        with _capture_qml_errors(engine) as errors:
            component = QQmlComponent(engine)
            component.setData(
                b"import Yasb.Widgets\nQuickLaunch { settings { homePage: true; calculator.enabled: true } }",
                QUrl.fromLocalFile(str(BUILTIN_WIDGETS_DIR / "QuickLaunch" / "User.qml")),
            )
            widget = create_with_bar(component)
            assert isinstance(widget, QQuickItem), [e.toString() for e in component.errors()]
            widget.setParentItem(host.contentItem())
            host.show()

            search = widget.findChild(QuickLaunchSearch)
            assert search is not None
            _until(lambda: bool(search.property("prefixes")))

            QMetaObject.invokeMethod(widget, "open", Qt.ConnectionType.DirectConnection)
            popup = _find_backdrop_popup(widget)
            popup_window = QQmlProperty.read(popup, "window")
            assert isinstance(popup_window, QQuickWindow)
            _until(popup_window.isVisible)

            content = popup_window.contentItem()
            assert content is not None
            menus = _find_menus(widget)
            result_menu = next(m for m in menus if m.property("actions") is not None)
            field_menu = next(m for m in menus if m is not result_menu)

            # Inject a result and stub contextActions on its provider so showMenu populates resultMenu.
            results_model = search.property("results")
            results_model.set_results([ProviderResult(title="42", provider="calculator")])
            calc_provider = next(p for p in service.providers if p.name == "calculator")
            orig_get_actions = calc_provider.get_context_menu_actions
            calc_provider.get_context_menu_actions = lambda _res: [  # type: ignore[method-assign]
                SimpleNamespace(id="copy", label="Copy", enabled=True, separator_before=False),
                SimpleNamespace(id="pin", label="Pin", enabled=True, separator_before=False),
            ]
            try:
                wait(20)
                # Prime currentIndex to a stale value before calling showMenu
                QQmlProperty.write(result_menu, "currentIndex", 1)
                QMetaObject.invokeMethod(
                    widget,
                    "showMenu",
                    Qt.ConnectionType.DirectConnection,
                    Q_ARG(int, 0),
                    Q_ARG(QQuickItem, content),
                )
                wait(20)
                assert result_menu.property("visible") is True
                assert result_menu.property("currentIndex") == -1

                # Resetting search.results must close resultMenu immediately
                results_model.set_results([ProviderResult(title="99", provider="calculator")])
                wait(20)
                assert result_menu.property("visible") is False

                # Hiding popup closes resultMenu
                QMetaObject.invokeMethod(
                    widget,
                    "showMenu",
                    Qt.ConnectionType.DirectConnection,
                    Q_ARG(int, 0),
                    Q_ARG(QQuickItem, content),
                )
                wait(20)
                assert result_menu.property("visible") is True

                QMetaObject.invokeMethod(popup, "hide", Qt.ConnectionType.DirectConnection)
                wait(20)
                assert result_menu.property("visible") is False

                # Re-open popup and open fieldMenu, then hide popup -> fieldMenu must close
                QMetaObject.invokeMethod(widget, "open", Qt.ConnectionType.DirectConnection)
                _until(popup_window.isVisible)
                wait(20)
                QMetaObject.invokeMethod(field_menu, "open", Qt.ConnectionType.DirectConnection)
                wait(20)
                assert field_menu.property("visible") is True

                QMetaObject.invokeMethod(popup, "hide", Qt.ConnectionType.DirectConnection)
                wait(20)
                assert field_menu.property("visible") is False
            finally:
                calc_provider.get_context_menu_actions = orig_get_actions  # type: ignore[method-assign]

            assert errors == []
    finally:
        if widget is not None:
            widget.setParentItem(None)
            widget.deleteLater()
        host.close()
        sip.delete(host)
        _flush_deletes()
        sip.delete(engine)
        service._stop_workers()
        QuickLaunchService._instance = None


# ---------------------------------------------------------------------------
# A3-3: Launchpad.qml cancelDrag() on layout.onModelReset and !popup.visible
# ---------------------------------------------------------------------------


def test_launchpad_cancel_drag_clears_state_on_model_reset_and_popup_hide(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    class FakeStart(QObject):
        changed = pyqtSignal()

        def __init__(self) -> None:
            super().__init__()
            self.apps = [
                StartApp("app.calc", "Calculator", "", ""),
                StartApp("app.code", "Code", "", ""),
                StartApp("app.term", "Terminal", "", ""),
            ]
            self.loaded = True

    fake_start = FakeStart()
    monkeypatch.setattr(StartApps, "instance", classmethod(lambda _cls: fake_start))
    monkeypatch.setattr(launchpad_apps_mod, "app_data_path", lambda name: tmp_path / name)
    monkeypatch.setattr(launchpad_apps_mod, "shell_open", lambda *args, **kwargs: None)
    monkeypatch.setattr(LaunchpadLayout, "_instance", None)

    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    engine.addImageProvider(ICON_PROVIDER, IconImageProvider())
    host = QQuickWindow()
    widget: QQuickItem | None = None
    try:
        with _capture_qml_errors(engine) as errors:
            component = QQmlComponent(
                engine, QUrl.fromLocalFile(str(BUILTIN_WIDGETS_DIR / "Launchpad" / "Launchpad.qml"))
            )
            widget = create_with_bar(component)
            assert isinstance(widget, QQuickItem), [e.toString() for e in component.errors()]
            widget.setParentItem(host.contentItem())
            host.show()

            library = widget.findChild(LaunchpadApps)
            assert library is not None
            layout = library.property("layout")
            popup = _find_backdrop_popup(widget)

            QMetaObject.invokeMethod(widget, "toggle", Qt.ConnectionType.DirectConnection)
            wait(20)
            assert QQmlProperty.read(popup, "visible") is True

            # Seed drag state, then reset layout model -> cancelDrag() must clear all 5 fields
            QQmlProperty.write(widget, "dragging", {"appId": "app.calc", "group": False, "from": "grid", "tile": None})
            QQmlProperty.write(widget, "leftGroup", True)
            QQmlProperty.write(widget, "mergeRow", 1)
            QQmlProperty.write(widget, "groupDrop", 2)
            QQmlProperty.write(widget, "dragPoint", QPointF(42.0, 24.0))

            layout.beginResetModel()
            layout.endResetModel()
            wait(10)

            assert QQmlProperty.read(widget, "dragging") is None
            assert QQmlProperty.read(widget, "leftGroup") is False
            assert QQmlProperty.read(widget, "mergeRow") == -1
            assert QQmlProperty.read(widget, "groupDrop") == -1
            assert QQmlProperty.read(widget, "dragPoint") == QPointF(-1.0, -1.0)

            # Seed drag state again, then hide popup -> cancelDrag() must clear all 5 fields
            QQmlProperty.write(widget, "dragging", {"appId": "app.code", "group": False, "from": "grid", "tile": None})
            QQmlProperty.write(widget, "leftGroup", True)
            QQmlProperty.write(widget, "mergeRow", 0)
            QQmlProperty.write(widget, "groupDrop", 1)
            QQmlProperty.write(widget, "dragPoint", QPointF(10.0, 20.0))

            QMetaObject.invokeMethod(popup, "hide", Qt.ConnectionType.DirectConnection)
            wait(20)

            assert QQmlProperty.read(widget, "dragging") is None
            assert QQmlProperty.read(widget, "leftGroup") is False
            assert QQmlProperty.read(widget, "mergeRow") == -1
            assert QQmlProperty.read(widget, "groupDrop") == -1
            assert QQmlProperty.read(widget, "dragPoint") == QPointF(-1.0, -1.0)
            assert errors == []
    finally:
        if widget is not None:
            widget.setParentItem(None)
            sip.delete(widget)
        host.close()
        sip.delete(host)
        _flush_deletes()
        sip.delete(engine)


# ---------------------------------------------------------------------------
# A3-4: NetworkTraffic.qml clears hoveredIndex on points change, hide, & bar destroy
# ---------------------------------------------------------------------------


def test_network_traffic_clears_hovered_index_on_points_change_hide_and_bar_destroy(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    stamp = int(datetime.combine(date.today(), time.min).timestamp() * 1000)
    point1 = {"stamp": stamp, "downloaded": 10**9, "uploaded": 10**6}
    point2 = {"stamp": stamp - 86400 * 1000, "downloaded": 5 * 10**8, "uploaded": 2 * 10**6}
    sample_data = {
        **EMPTY_DATA,
        "downloadRate": 100000.0,
        "uploadRate": 50000.0,
        "available": True,
        "connected": True,
        "internetAvailable": True,
        "profileName": "Home",
        "adapterName": "Ethernet",
        "ipAddress": "192.0.2.10",
    }

    class FakeSampler(TrafficSampler):
        def __init__(self) -> None:
            QObject.__init__(self)
            self.interface = "auto"
            self.subscribers: dict[int, int] = {}
            self.history = {**EMPTY_HISTORY, "daily": [point2, point1], "hourly": [point1], "updatedAt": stamp}

        def subscribe(self, key: int, interval: int) -> None:
            self.subscribers[key] = interval

        def unsubscribe(self, key: int) -> None:
            self.subscribers.pop(key, None)

        def reset(self) -> None:
            pass

        def refresh(self) -> None:
            pass

    fake_watcher = FakeWatcher()
    fake_sampler = FakeSampler()
    monkeypatch.setattr(ConnectionWatcher, "instance", lambda: fake_watcher)
    monkeypatch.setattr(TrafficSampler, "instance", classmethod(lambda _cls, interface="auto": fake_sampler))

    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    host = QQuickWindow()
    widget: QQuickItem | None = None
    try:
        with _capture_qml_errors(engine) as errors:
            component = QQmlComponent(
                engine, QUrl.fromLocalFile(str(BUILTIN_WIDGETS_DIR / "NetworkTraffic" / "NetworkTraffic.qml"))
            )
            widget = create_with_bar(component)
            assert isinstance(widget, QQuickItem), [e.toString() for e in component.errors()]
            host.setGeometry(0, 0, 400, 40)
            widget.setParentItem(host.contentItem())
            host.show()
            wait(10)
            fake_sampler.changed.emit(sample_data, "")

            popup = _find_backdrop_popup(widget, "menu")
            QMetaObject.invokeMethod(widget, "togglePopup", Qt.ConnectionType.DirectConnection)
            popup_window = QQmlProperty.read(popup, "window")
            assert isinstance(popup_window, QQuickWindow)
            _until(popup_window.isVisible)

            panel = find_item(popup_window.contentItem(), "trafficContent")  # type: ignore[arg-type]
            assert panel is not None and panel.property("hasHistory")

            # 1. Swapping points without changing period clears hoveredIndex via onPointsChanged
            panel.setProperty("hoveredIndex", 1)
            assert panel.property("hoveredIndex") == 1
            fake_sampler.history = {**EMPTY_HISTORY, "daily": [point1], "hourly": [point1], "updatedAt": stamp}
            fake_sampler.historyChanged.emit()
            wait(10)
            assert panel.property("hoveredIndex") == -1

            # 2. Hiding popup clears hoveredIndex
            panel.setProperty("hoveredIndex", 0)
            assert panel.property("hoveredIndex") == 0
            QMetaObject.invokeMethod(popup, "hide", Qt.ConnectionType.DirectConnection)
            wait(20)
            assert panel.property("hoveredIndex") == -1

            # 3. Destroying a bar delegate whose index matches hoveredIndex clears hoveredIndex
            QMetaObject.invokeMethod(widget, "togglePopup", Qt.ConnectionType.DirectConnection)
            _until(popup_window.isVisible)
            panel.setProperty("hoveredIndex", 0)
            assert panel.property("hoveredIndex") == 0
            fake_sampler.history = EMPTY_HISTORY
            fake_sampler.historyChanged.emit()
            wait(20)
            assert panel.property("hoveredIndex") == -1
            assert errors == []
    finally:
        if widget is not None:
            widget.setParentItem(None)
            sip.delete(widget)
        host.close()
        sip.delete(host)
        fake_sampler.deleteLater()
        _flush_deletes()
        sip.delete(engine)


# ---------------------------------------------------------------------------
# A3-5 & A3-9: Network.qml closes menus on !visible, guards fieldMenu.editor,
#              and uses bound wifiNetwork.focusInput for Qt.callLater
# ---------------------------------------------------------------------------


def test_network_closes_menus_guards_null_editor_and_cancels_focus_on_destroy(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    class FakeWlan:
        def __init__(self) -> None:
            self.found = [
                WifiNetwork("SecretNet", 80, True, False),
                WifiNetwork("Home", 70, True, True, profile="Home", auto_connect=True),
            ]
            self.notify: Any = None

        def __call__(self, on_notification: Any = None) -> FakeWlan:
            self.notify = on_notification
            return self

        def scan(self) -> ScanStatus:
            return ScanStatus.SUCCESS

        def networks(self, profiles: bool = True) -> list[WifiNetwork]:
            return list(self.found)

        def close(self) -> None:
            pass

        def forget(self, profile: str) -> None:
            pass

    class FakeRadio:
        def __init__(self) -> None:
            self.kind = RadioKind.WI_FI
            self.state = RadioState.ON
            self.handlers: list[Any] = []

        def add_state_changed(self, handler: Any) -> int:
            self.handlers.append(handler)
            return len(self.handlers)

        def remove_state_changed(self, _token: int) -> None:
            if self.handlers:
                self.handlers.pop()

        def set_state_async(self, _state: RadioState) -> SimpleNamespace:
            return SimpleNamespace(get=lambda: RadioAccessStatus.ALLOWED)

    fake_watcher = FakeWatcher()
    fake_watcher.connection = connection("wifi", "Home", signal=75, ipAddress="192.0.2.10")
    fake_wlan = FakeWlan()
    fake_radio = FakeRadio()
    monkeypatch.setattr(ConnectionWatcher, "instance", lambda: fake_watcher)
    monkeypatch.setattr(wifi_mod, "WlanClient", fake_wlan)
    monkeypatch.setattr(wifi_mod, "wifi_radio", lambda: fake_radio)
    monkeypatch.setattr(
        wifi_mod,
        "Radio",
        SimpleNamespace(request_access_async=lambda: SimpleNamespace(get=lambda: RadioAccessStatus.ALLOWED)),
    )

    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    host = QQuickWindow()
    widget: QQuickItem | None = None
    try:
        with _capture_qml_errors(engine) as errors:
            component = QQmlComponent(engine, QUrl.fromLocalFile(str(BUILTIN_WIDGETS_DIR / "Network" / "Network.qml")))
            widget = create_with_bar(component)
            assert isinstance(widget, QQuickItem), [e.toString() for e in component.errors()]
            widget.setParentItem(host.contentItem())
            host.show()
            wait(10)

            popup = _find_backdrop_popup(widget, "popup")
            QMetaObject.invokeMethod(widget, "togglePopup", Qt.ConnectionType.DirectConnection)
            popup_window = QQmlProperty.read(popup, "window")
            assert isinstance(popup_window, QQuickWindow)
            _until(popup_window.isVisible)

            content = popup_window.contentItem()
            assert content is not None
            menus = _find_menus(widget)
            field_menu = next(m for m in menus if m.property("editable") is not None)
            network_menu = next(m for m in menus if m.property("ssid") is not None)

            # 1. Null-editor guard on fieldMenu: Select All disabled and triggering all items throws no TypeError
            assert field_menu.property("editor") is None
            menu_items = _find_menu_items(field_menu)
            assert len(menu_items) >= 7
            select_all = next(item for item in menu_items if item.property("text") == "Select All")
            assert select_all.property("enabled") is False
            for menu_item in menu_items:
                QMetaObject.invokeMethod(menu_item, "triggered", Qt.ConnectionType.DirectConnection)
            wait(10)

            # 2. A3-9: Expanding a secured network queues Qt.callLater(wifiNetwork.focusInput);
            #    immediately clearing the list destroys the delegate before Qt.callLater runs -> zero errors.
            wifi = widget.findChild(wifi_mod.WifiNetworks)
            assert wifi is not None
            networks_model = wifi.property("networks")
            _until(lambda: networks_model.property("count") >= 2)
            QQmlProperty.write(popup, "expanded", "SecretNet")
            networks_model.update([])
            wait(30)

            # 3. Hiding popup closes fieldMenu and networkMenu
            QMetaObject.invokeMethod(field_menu, "open", Qt.ConnectionType.DirectConnection)
            wait(20)
            assert field_menu.property("visible") is True
            QMetaObject.invokeMethod(popup, "hide", Qt.ConnectionType.DirectConnection)
            wait(20)
            assert field_menu.property("visible") is False

            QMetaObject.invokeMethod(widget, "togglePopup", Qt.ConnectionType.DirectConnection)
            _until(popup_window.isVisible)
            wait(20)
            QMetaObject.invokeMethod(network_menu, "open", Qt.ConnectionType.DirectConnection)
            wait(20)
            assert network_menu.property("visible") is True
            QMetaObject.invokeMethod(popup, "hide", Qt.ConnectionType.DirectConnection)
            wait(20)
            assert network_menu.property("visible") is False
            assert errors == []
    finally:
        if widget is not None:
            widget.setParentItem(None)
            sip.delete(widget)
        host.close()
        sip.delete(host)
        _flush_deletes()
        sip.delete(engine)


# ---------------------------------------------------------------------------
# A3-6 & A3-8: WindowsDesktops.qml ownerBar, bar-hide/move Connections,
#              renamePopup hide on destruction, fieldMenu close/guard, screen.height
# ---------------------------------------------------------------------------


def test_windows_desktops_owner_bar_bar_hide_destruction_field_menu_and_area(
    make_real_bar: Callable[..., BarWindow], monkeypatch: pytest.MonkeyPatch
):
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

    monkeypatch.setattr(desktops_mod, "WindowsDesktopService", lambda: FakeDesktopSvc())

    bar = make_real_bar(widgets={"left": ["WindowsDesktops"]}, animation={"type": "none"})
    wait(30)
    assert bar.item is not None
    widget = next(item for name, item in widget_items(bar.item) if name == "WindowsDesktops")

    with _capture_qml_errors(bar.engine) as errors:
        # 1. openMenu sets ownerBar === bar and uses full screen.height
        before = _open_windows()
        QMetaObject.invokeMethod(widget, "openMenu", Qt.ConnectionType.DirectConnection, Q_ARG(int, 1))
        wait(20)
        opened = _open_windows() - before
        assert len(opened) == 1
        menu_win = next(iter(opened))
        assert menu_win.property("ownerBar") is bar
        assert AutoHideManager(bar)._belongs_to_bar(menu_win) is True
        screen = bar.screen()
        assert screen is not None
        assert menu_win.property("area").height() == screen.geometry().height()

        # 2. Bar hide closes openedMenu via Connections
        bar.hide()
        wait(30)
        assert sip.isdeleted(menu_win) or not menu_win.isVisible()

        # 3. Show bar, open renamePopup & fieldMenu, test null-editor guard, bar move, and bar hide
        bar.show()
        wait(20)
        QMetaObject.invokeMethod(widget, "openRename", Qt.ConnectionType.DirectConnection, Q_ARG(int, 1))
        rename_popup = _find_backdrop_popup(widget, "rename")
        rename_win = QQmlProperty.read(rename_popup, "window")
        assert isinstance(rename_win, QQuickWindow)
        _until(rename_win.isVisible)

        rename_content = rename_win.contentItem()
        assert rename_content is not None
        field_menu = next(m for m in _find_menus(widget) if m.property("editable") is not None)
        assert field_menu.property("editor") is None
        for menu_item in _find_menu_items(field_menu):
            QMetaObject.invokeMethod(menu_item, "triggered", Qt.ConnectionType.DirectConnection)
        wait(10)

        # Move bar -> renamePopup stays positioned cleanly
        old_x = bar.x()
        bar.setX(old_x + 20)
        wait(20)
        assert rename_win.isVisible()

        # Open fieldMenu, then hide bar -> both renamePopup and fieldMenu close
        QMetaObject.invokeMethod(field_menu, "open", Qt.ConnectionType.DirectConnection)
        wait(20)
        assert field_menu.property("visible") is True
        bar.hide()
        wait(30)
        assert not rename_win.isVisible()
        assert field_menu.property("visible") is False

        # 4. Component.onDestruction hides renamePopup when bar closes
        bar.show()
        wait(20)
        QMetaObject.invokeMethod(widget, "openRename", Qt.ConnectionType.DirectConnection, Q_ARG(int, 1))
        _until(rename_win.isVisible)
        bar.close()
        bar.deleteLater()
        _flush_deletes()
        wait(20)
        assert sip.isdeleted(rename_win) or not rename_win.isVisible()
        assert errors == []


# ---------------------------------------------------------------------------
# A3-7 & C1-1: Systray.qml ownerBar, bar-hide closes openedMenu,
#              and Component.onDestruction invokes tray.saveState() if present
# ---------------------------------------------------------------------------


def test_systray_owner_bar_bar_hide_and_save_state_on_destruction(
    make_real_bar: Callable[..., BarWindow], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    class FakeTraySvc(QObject):
        iconChanged = pyqtSignal(object)
        iconRemoved = pyqtSignal(object)

        def __init__(self) -> None:
            super().__init__()
            self.icons: list[Any] = []

    monkeypatch.setattr(systray_model_mod.SystrayIcons, "instance", lambda use_hook=True: FakeTraySvc())
    monkeypatch.setattr(systray_model_mod, "app_data_path", lambda name: tmp_path / name)
    monkeypatch.setattr(systray_model_mod, "screen_id", lambda _name: "SCREEN")

    save_calls: list[str] = []
    has_save_state = hasattr(SystrayModel, "saveState")
    if has_save_state:
        orig_save = SystrayModel._save_state

        def spy_save_state(self: SystrayModel) -> None:
            save_calls.append("saved")
            orig_save(self)

        monkeypatch.setattr(SystrayModel, "_save_state", spy_save_state)

    bar = make_real_bar(widgets={"left": ["Systray"]}, animation={"type": "none"})
    wait(30)
    assert bar.item is not None
    widget = next(item for name, item in widget_items(bar.item) if name == "Systray")

    with _capture_qml_errors(bar.engine) as errors:
        # 1. openMenu sets ownerBar === bar so AutoHideManager recognizes it
        before = _open_windows()
        QMetaObject.invokeMethod(
            widget, "openMenu", Qt.ConnectionType.DirectConnection, Q_ARG(QPointF, QPointF(100, 40))
        )
        wait(20)
        opened = _open_windows() - before
        assert len(opened) == 1
        menu_win = next(iter(opened))
        assert menu_win.property("ownerBar") is bar
        assert AutoHideManager(bar)._belongs_to_bar(menu_win) is True

        # 2. Hiding bar closes openedMenu (in addition to popup)
        bar.hide()
        wait(30)
        assert sip.isdeleted(menu_win) or not menu_win.isVisible()

        # 3. Destruction invokes tray.saveState() when available and never throws when absent
        bar.close()
        bar.deleteLater()
        _flush_deletes()
        wait(20)
        if has_save_state:
            assert save_calls == ["saved"]
        assert errors == []

    # Verify the C1-1 typeof guard invokes a @pyqtSlot() saveState() cleanly in QML
    class DummyTray(QObject):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        @pyqtSlot()
        def saveState(self) -> None:
            self.calls += 1

    engine = QQmlEngine()
    try:
        dummy = DummyTray()
        with _capture_qml_errors(engine) as errors2:
            comp = QQmlComponent(engine)
            comp.setData(
                QByteArray(
                    b"import QtQuick\nQtObject {\n"
                    b"    required property QtObject tray\n"
                    b'    Component.onDestruction: { if (typeof tray.saveState === "function") tray.saveState() }\n'
                    b"}\n"
                ),
                QUrl("c1_1_guard.qml"),
            )
            obj = comp.createWithInitialProperties({"tray": dummy})
            assert obj is not None, [e.toString() for e in comp.errors()]
            sip.delete(obj)
            assert dummy.calls == 1
            assert errors2 == []
    finally:
        sip.delete(engine)


# ---------------------------------------------------------------------------
# A3-10: AddonCell.qml immediate destroy cancels finishBirth without TypeError
# ---------------------------------------------------------------------------


def test_addon_cell_immediate_destroy_cancels_finish_birth_without_type_error(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(addon_operations, "download", lambda _url: b"")
    register_qml_types()
    _register_addons_type()

    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    try:
        with _capture_qml_errors(engine) as errors:
            state_comp = QQmlComponent(
                engine, QUrl.fromLocalFile(str(Path(QML_IMPORT_PATH) / "Yasb" / "Addons" / "AddonsState.qml"))
            )
            addons = Addons()
            state = state_comp.createWithInitialProperties({"addons": addons})
            assert state is not None, [e.toString() for e in state_comp.errors()]
            addons.setParent(state)

            cell_comp = QQmlComponent(
                engine, QUrl.fromLocalFile(str(Path(QML_IMPORT_PATH) / "Yasb" / "Addons" / "AddonCell.qml"))
            )
            entry = {
                "id": "john.widget",
                "type": "widget",
                "title": "Widget",
                "author": "john",
                "version": 1,
                "first": 1,
                "released": "2026-12-01",
                "broken": False,
                "cover": "",
                "previews": [],
                "authorUrl": "",
                "pageUrl": "",
                "description": "Test",
            }
            props: dict[str | None, Any] = {
                "modelData": entry,
                "index": 0,
                "host": state,
                "arriving": False,
                "columns": 2,
                "rowWidth": 400.0,
            }

            # 1. Immediately destroy before Qt.callLater(cell.finishBirth) runs -> zero TypeErrors
            doomed = cell_comp.createWithInitialProperties(props)
            assert doomed is not None, [e.toString() for e in cell_comp.errors()]
            assert doomed.property("born") is True
            sip.delete(doomed)
            wait(30)
            assert errors == []

            # 2. Living cell transitions born -> False on next event-loop pass
            alive = cell_comp.createWithInitialProperties(props)
            assert alive is not None, [e.toString() for e in cell_comp.errors()]
            assert alive.property("born") is True
            wait(30)
            assert alive.property("born") is False
            assert errors == []

            sip.delete(alive)
            sip.delete(state)
            _flush_deletes()
    finally:
        sip.delete(engine)


# ---------------------------------------------------------------------------
# A3-11: Wallpapers.qml bound enableSliding, menu?.close() on Gallery hide,
#        and opened?.close() on widget destruction
# ---------------------------------------------------------------------------


def test_wallpapers_enable_sliding_cancel_and_sync_close_on_destruction(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    for number, colour in ((1, "#ff0000"), (2, "#00ff00")):
        image = QImage(64, 36, QImage.Format.Format_RGB32)
        image.fill(QColor(colour))
        image.save(str(tmp_path / f"wallpaper {number}.png"))

    shown_path = str(tmp_path / "wallpaper 1.png")

    class FakeDesktop:
        def GetMonitorDevicePathCount(self) -> int:
            return 2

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

    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    host = QQuickWindow()
    widget: QQuickItem | None = None
    try:
        with _capture_qml_errors(engine) as errors:
            component = QQmlComponent(
                engine, QUrl.fromLocalFile(str(BUILTIN_WIDGETS_DIR / "Wallpapers" / "Wallpapers.qml"))
            )
            widget = create_with_bar(component)
            assert isinstance(widget, QQuickItem), [e.toString() for e in component.errors()]
            settings = widget.property("settings")
            settings.setProperty("folders", [str(tmp_path)])
            settings.setProperty("animationDuration", 10)
            widget.setParentItem(host.contentItem())
            host.show()

            QMetaObject.invokeMethod(widget, "toggleGallery", Qt.ConnectionType.DirectConnection)
            gallery = QQmlProperty.read(widget, "opened")
            assert isinstance(gallery, QQuickWindow)
            view = find_item(gallery.contentItem(), "wallpapers")  # type: ignore[arg-type]
            assert view is not None
            _until(lambda: QQmlProperty.read(view, "count") == 2)

            # Open the gallery's context menu window
            QMetaObject.invokeMethod(
                gallery,
                "openMenu",
                Qt.ConnectionType.DirectConnection,
                Q_ARG(str, shown_path),
                Q_ARG(QPointF, QPointF(100, 100)),
            )
            menu_win = QQmlProperty.read(gallery, "menu")
            assert isinstance(menu_win, QQuickWindow) and menu_win.isVisible()

            # Queue Qt.callLater(window.enableSliding) right before destroying widget!
            QMetaObject.invokeMethod(gallery, "showCurrent", Qt.ConnectionType.DirectConnection)
            widget.setParentItem(None)
            sip.delete(widget)
            widget = None

            # opened?.close() hides gallery synchronously and Gallery.onVisibleChanged closes menu
            assert sip.isdeleted(gallery) or not gallery.isVisible()
            assert sip.isdeleted(menu_win) or not menu_win.isVisible()

            # Drain pending Qt.callLater(window.enableSliding) and deferred deletes -> zero TypeErrors
            _flush_deletes()
            wait(30)
            assert errors == []
    finally:
        if widget is not None:
            widget.setParentItem(None)
            sip.delete(widget)
        host.close()
        sip.delete(host)
        _flush_deletes()
        sip.delete(engine)


# ---------------------------------------------------------------------------
# A3-12: Weather.qml closes fieldMenu, guards editor, cancels focus on destroy,
#        and clamps height with Math.min(Screen.height, Screen.desktopAvailableHeight) - 40
# ---------------------------------------------------------------------------


def test_weather_closes_field_menu_guards_editor_cancels_focus_and_clamps_height(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    current: dict[str, Any] = dict.fromkeys(CURRENT_FIELDS.values(), 0)
    current.update(time="2026-11-03T14:15", temperature_2m=12.4, is_day=1, weather_code=0)
    daily: dict[str, Any] = {field: [0, 0] for field in DAILY_FIELDS.values()}
    daily.update(
        time=["2026-11-03", "2026-11-04"],
        sunrise=["2026-11-03T07:00", "2026-11-04T07:01"],
        sunset=["2026-11-03T17:00", "2026-11-04T17:01"],
    )
    times = [f"2026-11-0{d}T{h:02d}:00" for d in (3, 4) for h in range(24)]
    hourly: dict[str, Any] = {field: [0] * len(times) for field in HOURLY_FIELDS.values()}
    hourly.update(time=times)
    units = {"temperature_2m": "°C", "wind_speed_10m": "km/h", "precipitation": "mm", "pressure_msl": "hPa"}
    sample_forecast = {
        "current": current,
        "current_units": units,
        "daily": daily,
        "daily_units": {"temperature_2m_max": "°C", "precipitation_sum": "mm"},
        "hourly": hourly,
        "hourly_units": units,
    }

    def fake_get_json(_net: Any, url: QUrl, done: Callable[[Any, str], None]) -> None:
        data = {"results": []} if url.host().startswith("geocoding") else copy.deepcopy(sample_forecast)
        QTimer.singleShot(0, lambda: done(data, ""))

    monkeypatch.setattr(weather_forecast_mod, "get_json", fake_get_json)
    monkeypatch.setattr(ForecastFeed, "_feeds", {})
    app_data_path(LOCATION_FILE).unlink(missing_ok=True)

    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    host = QQuickWindow()
    widget: QQuickItem | None = None
    try:
        with _capture_qml_errors(engine) as errors:
            component = QQmlComponent(engine, QUrl.fromLocalFile(str(BUILTIN_WIDGETS_DIR / "Weather" / "Weather.qml")))
            widget = create_with_bar(component)
            assert isinstance(widget, QQuickItem), [e.toString() for e in component.errors()]
            host.resize(200, 36)
            widget.setParentItem(host.contentItem())
            host.show()
            wait(20)

            popup = _find_backdrop_popup(widget, "popup")
            QMetaObject.invokeMethod(widget, "togglePopup", Qt.ConnectionType.DirectConnection)
            popup_window = QQmlProperty.read(popup, "window")
            assert isinstance(popup_window, QQuickWindow)
            _until(popup_window.isVisible)

            screen = QGuiApplication.primaryScreen()
            assert screen is not None
            max_h = min(screen.geometry().height(), screen.availableGeometry().height()) - 40
            assert QQmlProperty.read(popup, "height") <= max_h

            content = popup_window.contentItem()
            assert content is not None
            field_menu = next(m for m in _find_menus(widget) if m.property("editable") is not None)

            # 1. Null-editor guard on fieldMenu
            assert field_menu.property("editor") is None
            for menu_item in _find_menu_items(field_menu):
                QMetaObject.invokeMethod(menu_item, "triggered", Qt.ConnectionType.DirectConnection)
            wait(10)

            # 2. Hiding popup closes fieldMenu
            QMetaObject.invokeMethod(field_menu, "open", Qt.ConnectionType.DirectConnection)
            wait(20)
            assert field_menu.property("visible") is True
            QMetaObject.invokeMethod(popup, "hide", Qt.ConnectionType.DirectConnection)
            wait(20)
            assert field_menu.property("visible") is False

            # 3. chooseLocation queues Qt.callLater(field.forceActiveFocus);
            #    destroying widget immediately must not raise TypeError
            QMetaObject.invokeMethod(widget, "chooseLocation", Qt.ConnectionType.DirectConnection)
            widget.setParentItem(None)
            sip.delete(widget)
            widget = None
            _flush_deletes()
            wait(30)
            assert errors == []
    finally:
        if widget is not None:
            widget.setParentItem(None)
            sip.delete(widget)
        host.close()
        sip.delete(host)
        _flush_deletes()
        sip.delete(engine)


# ---------------------------------------------------------------------------
# A3-13 & A3-14: PowerPlan.qml & ServerMonitor.qml height clamping
# ---------------------------------------------------------------------------


def test_power_plan_and_server_monitor_clamp_height_to_screen_height(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(server_monitor_service, "check_server", lambda *_a, **_kw: {})

    # Verify exact clamping bindings exist in Weather, PowerPlan, and ServerMonitor
    assert "Math.min(weather.Screen.height, weather.Screen.desktopAvailableHeight) - 40" in (
        BUILTIN_WIDGETS_DIR / "Weather" / "Weather.qml"
    ).read_text(encoding="utf-8")
    assert "Math.min(powerPlan.Screen.height, powerPlan.Screen.desktopAvailableHeight) - 40" in (
        BUILTIN_WIDGETS_DIR / "PowerPlan" / "PowerPlan.qml"
    ).read_text(encoding="utf-8")
    sm_source = (BUILTIN_WIDGETS_DIR / "ServerMonitor" / "ServerMonitor.qml").read_text(encoding="utf-8")
    assert "Math.min(serverMonitor.Screen.height, serverMonitor.Screen.desktopAvailableHeight) - 40" in sm_source
    assert "Math.min(serverMonitor.Screen.height, serverMonitor.Screen.desktopAvailableHeight) - 124" in sm_source

    # Instantiating PowerPlan.qml exercises the QML singleton PowerPlans; run its live popup check in a
    # subprocess so deleting its QQmlEngine does not poison the in-process PyQt6 singleton for other tests.
    probe = textwrap.dedent(
        """
        from unittest.mock import Mock
        from PyQt6 import sip
        from PyQt6.QtCore import QMetaObject, QObject, Qt, QUrl
        from PyQt6.QtGui import QGuiApplication
        from PyQt6.QtQml import QQmlComponent, QQmlEngine, QQmlProperty
        from PyQt6.QtQuick import QQuickItem, QQuickWindow
        from core.qml_types import register_qml_types
        from core.services.power_plan import power_plan_api
        from core.widget_files import BUILTIN_WIDGETS_DIR
        from settings import QML_IMPORT_PATH
        from tests.support.bar import create_with_bar
        from tests.support.qt import wait

        app = QGuiApplication([])
        plans = [{"id": f"plan-{i}", "name": f"Plan {i}"} for i in range(40)]
        power_plan_api._read_plans = lambda: power_plan_api.Snapshot(plans, "plan-0")
        power_plan_api.winreg.OpenKey = Mock(return_value=Mock(handle=1))
        power_plan_api.RegNotifyChangeKeyValue = lambda *_a, **_kw: 0

        register_qml_types()
        engine = QQmlEngine()
        engine.addImportPath(QML_IMPORT_PATH)
        warnings = []
        engine.warnings.connect(lambda errs: warnings.extend(e.toString() for e in errs))
        comp = QQmlComponent(engine, QUrl.fromLocalFile(str(BUILTIN_WIDGETS_DIR / "PowerPlan" / "PowerPlan.qml")))
        widget = create_with_bar(comp)
        assert isinstance(widget, QQuickItem), [e.toString() for e in comp.errors()]
        host = QQuickWindow()
        widget.setParentItem(host.contentItem())
        host.show()
        wait(30)
        QMetaObject.invokeMethod(widget, "togglePopup", Qt.ConnectionType.DirectConnection)
        popup = widget.findChild(QObject, "popup")
        assert popup is not None
        wait(20)
        screen = QGuiApplication.primaryScreen()
        assert screen is not None
        max_h = min(screen.geometry().height(), screen.availableGeometry().height()) - 40
        assert QQmlProperty.read(popup, "height") <= max_h
        QMetaObject.invokeMethod(popup, "hide", Qt.ConnectionType.DirectConnection)
        assert warnings == [], warnings
        widget.setParentItem(None)
        sip.delete(widget)
        host.close()
        sip.delete(host)
        sip.delete(engine)
        """
    )
    repo_root = Path(__file__).resolve().parents[2]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(repo_root / "src"), str(repo_root)]),
        "QT_QPA_PLATFORM": "offscreen",
        "QT_QUICK_BACKEND": "software",
        "QT_QUICK_CONTROLS_STYLE": "Basic",
    }
    proc = subprocess.run([sys.executable, "-c", probe], env=env, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"PowerPlan runtime check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"

    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    host = QQuickWindow()
    sm_widget: QQuickItem | None = None
    try:
        with _capture_qml_errors(engine) as errors:
            screen = QGuiApplication.primaryScreen()
            assert screen is not None
            max_h = min(screen.geometry().height(), screen.availableGeometry().height()) - 40

            sm_comp = QQmlComponent(
                engine, QUrl.fromLocalFile(str(BUILTIN_WIDGETS_DIR / "ServerMonitor" / "ServerMonitor.qml"))
            )
            sm_widget = create_with_bar(sm_comp)
            assert isinstance(sm_widget, QQuickItem), [e.toString() for e in sm_comp.errors()]
            sm_widget.setParentItem(host.contentItem())
            host.show()
            wait(20)
            QMetaObject.invokeMethod(sm_widget, "togglePopup", Qt.ConnectionType.DirectConnection)
            sm_popup = _find_backdrop_popup(sm_widget, "menu")
            wait(20)
            assert QQmlProperty.read(sm_popup, "height") <= max_h
            QMetaObject.invokeMethod(sm_popup, "hide", Qt.ConnectionType.DirectConnection)
            assert errors == []
    finally:
        if sm_widget is not None:
            sm_widget.setParentItem(None)
            sip.delete(sm_widget)
        host.close()
        sip.delete(host)
        _flush_deletes()
        sip.delete(engine)
