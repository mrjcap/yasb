# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterator
from ctypes import COMError
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock, call

import pytest
from PyQt6 import sip
from PyQt6.QtCore import Q_ARG, QMetaObject, QObject, QRectF, QUrl, pyqtSignal
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine, QQmlError, QQmlProperty
from PyQt6.QtQuick import QQuickItem, QQuickWindow

from core.qml_types import register_qml_types
from core.services.taskbar import application_window as app_win_mod
from core.services.taskbar import apps as apps_mod
from core.services.taskbar import peek as peek_mod
from core.services.taskbar import pin_context as pin_ctx_mod
from core.services.taskbar import pin_manager as pin_mgr_mod
from core.services.taskbar import thumbnail as thumb_mod
from core.services.taskbar.application_window import ApplicationWindow
from core.services.taskbar.apps import OpenWindows, TaskbarApps
from core.services.taskbar.pin_manager import PinManager
from core.services.taskbar.thumbnail import WindowThumbnail
from core.utils.icons.image_provider import ICON_PROVIDER, IconImageProvider
from core.utils.win32 import window_actions as wa_mod
from core.utils.win32.constants import SC_CLOSE, WM_CLOSE, WM_SYSCOMMAND
from core.widget_files import BUILTIN_WIDGETS_DIR
from settings import QML_IMPORT_PATH
from tests.support.bar import create_with_bar
from tests.support.qt import find_item, wait


def _window_data(hwnd: int, title: str, app: str, **state: Any) -> dict[str, Any]:
    return {
        "hwnd": hwnd,
        "title": title,
        "app": app,
        "class_name": state.get("class_name", "Window"),
        "is_active": state.get("is_active", False),
        "is_flashing": state.get("is_flashing", False),
        "is_cloaked": state.get("is_cloaked", False),
        "monitor_handle": state.get("monitor_handle", 1),
        "process_name": state.get("process_name", f"{app}.exe"),
        "process_pid": state.get("process_pid", 1000 + hwnd),
        "process_path": state.get("process_path", f"C:\\{app}.exe"),
        "can_minimize": state.get("can_minimize", True),
    }


class _Tracked:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data

    def as_dict(self) -> dict[str, Any]:
        return self.data


class _FakeManager(QObject):
    window_added = pyqtSignal(int, dict)
    window_removed = pyqtSignal(int, dict)
    window_updated = pyqtSignal(int, dict)
    window_monitor_changed = pyqtSignal(int, dict)
    window_minimize_changed = pyqtSignal(int, bool)

    def __init__(self) -> None:
        super().__init__()
        self.windows: dict[int, dict[str, Any]] = {}

    def get_windows(self) -> dict[int, Any]:
        return {hwnd: _Tracked(data) for hwnd, data in self.windows.items()}

    def open(self, hwnd: int, title: str, app: str, **state: Any) -> None:
        self.windows[hwnd] = _window_data(hwnd, title, app, **state)
        self.window_added.emit(hwnd, self.windows[hwnd])

    def update(self, hwnd: int, **state: Any) -> None:
        base = dict(self.windows[hwnd])
        title = state.pop("title", base["title"])
        app = state.pop("app", base["app"])
        merged = {
            "class_name": base["class_name"],
            "is_active": base["is_active"],
            "is_flashing": base["is_flashing"],
            "is_cloaked": base["is_cloaked"],
            "monitor_handle": base["monitor_handle"],
            "process_name": base["process_name"],
            "process_pid": base["process_pid"],
            "process_path": base["process_path"],
            "can_minimize": base["can_minimize"],
            **state,
        }
        self.windows[hwnd] = _window_data(hwnd, title, app, **merged)
        self.window_updated.emit(hwnd, self.windows[hwnd])

    def close(self, hwnd: int) -> None:
        self.window_removed.emit(hwnd, self.windows.pop(hwnd))


class _MemoryPins(PinManager):
    def __init__(self, pinned: dict[str, str] | None = None) -> None:
        super().__init__()
        self.initial = pinned or {}
        self.pin_override: str | None = None

    def load_pinned_apps(self) -> None:
        self.pinned_apps = {uid: {"title": title} for uid, title in self.initial.items()}
        self.pinned_order = list(self.initial)

    def save_pinned_apps(self) -> bool | None:
        return True

    @staticmethod
    def get_app_unique_id(hwnd: int, window_data: dict[str, Any]) -> str | None:
        return window_data.get("app")

    def icon_source(self, unique_id: str, metadata: dict[str, str] | None = None) -> None:
        return None

    def pin_app(self, hwnd: int, window_data: dict[str, Any], position: int = -1) -> str | None:
        uid = self.pin_override or window_data.get("app")
        if not uid:
            return None
        self.pinned_apps[uid] = {"title": window_data.get("title", "")}
        if uid not in self.pinned_order:
            self.pinned_order.insert(position if position >= 0 else len(self.pinned_order), uid)
        return uid


@pytest.fixture
def fake_open_windows(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> tuple[_FakeManager, _MemoryPins]:
    mgr = _FakeManager()
    pins = _MemoryPins()
    monkeypatch.setattr(OpenWindows, "_instance", OpenWindows(mgr, pins))
    monkeypatch.setattr(apps_mod, "screen_monitor", lambda _name: 1)
    return mgr, pins


@pytest.fixture
def taskbar_widget(
    fake_open_windows: tuple[_FakeManager, _MemoryPins],
) -> Iterator[tuple[QQuickItem, QQuickWindow, list[str]]]:
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    engine.addImageProvider(ICON_PROVIDER, IconImageProvider())
    warnings: list[str] = []

    def collect_warnings(errors: list[QQmlError]) -> None:
        warnings.extend(error.toString() for error in errors)

    engine.warnings.connect(collect_warnings)
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(BUILTIN_WIDGETS_DIR / "Taskbar" / "Taskbar.qml")))
    item = create_with_bar(component)
    assert isinstance(item, QQuickItem), [error.toString() for error in component.errors()]
    host = QQuickWindow()
    item.setParentItem(host.contentItem())
    item.setHeight(32)
    QQmlProperty.write(item.property("settings"), "animationDuration", 50)
    host.show()
    wait(20)
    yield item, host, warnings
    if not sip.isdeleted(item):
        item.setParentItem(None)
        item.deleteLater()
    if not sip.isdeleted(host):
        host.close()
    wait(20)


# ---------------------------------------------------------------------------
# T05-1 + T02-4: Aero Peek lifecycle, card destruction, DWM failure, multi-bar
# ---------------------------------------------------------------------------


def test_t05_1_closing_hovered_card_cancels_pending_and_active_peek(
    taskbar_widget: tuple[QQuickItem, QQuickWindow, list[str]],
    fake_open_windows: tuple[_FakeManager, _MemoryPins],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item, _host, warnings = taskbar_widget
    mgr, _ = fake_open_windows
    mgr.open(11, "Tab 1", "browser", process_pid=2001)
    mgr.open(12, "Tab 2", "browser", process_pid=2001)
    wait(20)

    activate = Mock(return_value=True)
    exclude = Mock(return_value=True)
    monkeypatch.setattr(apps_mod, "activate_live_preview", activate)
    monkeypatch.setattr(apps_mod, "exclude_from_peek", exclude)
    monkeypatch.setattr(apps_mod, "get_window_thread_process_id", lambda _h: (1, 2001))

    preview = item.findChild(QQuickWindow, "previewWindow")
    assert preview is not None
    preview.setProperty("previewArea", QRectF(0, 0, 800, 600))
    QMetaObject.invokeMethod(preview, "setCards", Q_ARG("QString", "browser"))
    QMetaObject.invokeMethod(preview, "revealCards")
    wait(20)

    # Case 1: active peek on window 11, then window 11 closes while window 12 stays open
    QMetaObject.invokeMethod(preview, "setPeek", Q_ARG("int", 11))
    assert preview.property("peeking") == 11
    mgr.close(11)
    wait(20)
    assert preview.property("peeking") == 0
    assert preview.property("peekPending") == 0
    assert activate.call_args_list[-1].args[:2] == (False, 0)

    # Case 2: pending peek on window 12, then window 12 closes before peekOn triggers
    activate.reset_mock()
    QMetaObject.invokeMethod(preview, "peekCard", Q_ARG("int", 12), Q_ARG("bool", True))
    assert preview.property("peekPending") == 12
    mgr.close(12)
    wait(20)
    assert preview.property("peekPending") == 0
    assert preview.property("peeking") == 0
    assert not activate.called
    assert not warnings, warnings


def test_t05_1_disabling_peek_setting_ends_active_peek_and_allows_leave(
    taskbar_widget: tuple[QQuickItem, QQuickWindow, list[str]],
    fake_open_windows: tuple[_FakeManager, _MemoryPins],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item, _host, warnings = taskbar_widget
    mgr, _ = fake_open_windows
    mgr.open(21, "Doc", "editor", process_pid=2021)
    wait(20)

    activate = Mock(return_value=True)
    monkeypatch.setattr(apps_mod, "activate_live_preview", activate)
    monkeypatch.setattr(apps_mod, "exclude_from_peek", Mock(return_value=True))
    monkeypatch.setattr(apps_mod, "get_window_thread_process_id", lambda _h: (1, 2021))

    preview = item.findChild(QQuickWindow, "previewWindow")
    assert preview is not None
    QMetaObject.invokeMethod(preview, "setPeek", Q_ARG("int", 21))
    assert preview.property("peeking") == 21

    # Turning off settings.peek must immediately stop active peek via onPeekChanged
    QQmlProperty.write(item.property("settings"), "peek", False)
    wait(20)
    assert preview.property("peeking") == 0
    assert activate.call_args_list[-1].args[:2] == (False, 0)

    # peekCard(hwnd, false) must still clear pending even while peek setting is False
    preview.setProperty("peekPending", 21)
    QMetaObject.invokeMethod(preview, "peekCard", Q_ARG("int", 21), Q_ARG("bool", False))
    assert preview.property("peekPending") == 0
    assert not warnings, warnings


def test_t05_1_failed_dwm_deactivation_keeps_tracking_and_retries(
    taskbar_widget: tuple[QQuickItem, QQuickWindow, list[str]],
    fake_open_windows: tuple[_FakeManager, _MemoryPins],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item, _host, warnings = taskbar_widget
    mgr, _ = fake_open_windows
    mgr.open(31, "App", "app", process_pid=2031)
    wait(20)

    # First activate succeeds, first deactivate fails transiently, retry deactivate succeeds
    activate = Mock(side_effect=[True, False, True])
    monkeypatch.setattr(apps_mod, "activate_live_preview", activate)
    monkeypatch.setattr(apps_mod, "exclude_from_peek", Mock(return_value=True))
    monkeypatch.setattr(apps_mod, "get_window_thread_process_id", lambda _h: (1, 2031))

    preview = item.findChild(QQuickWindow, "previewWindow")
    assert preview is not None
    QMetaObject.invokeMethod(preview, "setPeek", Q_ARG("int", 31))
    assert preview.property("peeking") == 31

    QMetaObject.invokeMethod(preview, "stopPeek")
    # Failed deactivation must NOT silently zero peeking
    assert preview.property("peeking") == 31
    assert OpenWindows.instance().peek_owner() is not None

    # Bounded retry timer fires at 100ms and clears DWM peek cleanly
    wait(180)
    assert preview.property("peeking") == 0
    assert OpenWindows.instance().peek_owner() is None
    assert activate.call_count == 3
    assert not warnings, warnings


def test_t05_1_multibar_peek_ownership_isolates_delayed_teardown(
    fake_open_windows: tuple[_FakeManager, _MemoryPins],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, _ = fake_open_windows
    mgr.open(41, "Win A", "appA", process_pid=3001)
    mgr.open(42, "Win B", "appB", process_pid=3002)

    activate = Mock(return_value=True)
    monkeypatch.setattr(apps_mod, "activate_live_preview", activate)
    monkeypatch.setattr(apps_mod, "exclude_from_peek", Mock(return_value=True))
    monkeypatch.setattr(
        apps_mod,
        "get_window_thread_process_id",
        lambda h: (1, 3001 if h == 41 else 3002),
    )

    bar_a = TaskbarApps()
    bar_b = TaskbarApps()
    interrupted_a: list[bool] = []
    bar_a.peekInterrupted.connect(lambda: interrupted_a.append(True))

    assert bar_a.peek(41, []) is True
    assert bar_b.peek(42, []) is True
    assert interrupted_a == [True]

    # Delayed teardown from Bar A must NOT tear down Bar B's active peek
    activate.reset_mock()
    assert bar_a.peek(0, []) is True
    assert not activate.called

    # Teardown from owning Bar B DOES deactivate DWM peek
    assert bar_b.peek(0, []) is True
    assert activate.call_args_list == [call(False, 0, 0)]


def test_t05_1_and_t02_4_peek_rejects_dead_or_recycled_hwnd_and_zero_handles(
    fake_open_windows: tuple[_FakeManager, _MemoryPins],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, _ = fake_open_windows
    mgr.open(51, "Editor", "editor", process_pid=4051)

    # peek.exclude_from_peek(0) must return False without calling DwmSetWindowAttribute
    dwm_set = Mock(return_value=0)
    monkeypatch.setattr(peek_mod, "DwmSetWindowAttribute", dwm_set)
    assert peek_mod.exclude_from_peek(0) is False
    assert not dwm_set.called

    # peek.activate_live_preview(True, dead_hwnd) must reject when IsWindow is False
    dwm_peek = Mock(return_value=0)
    monkeypatch.setattr(peek_mod, "live_preview_exported", lambda: True)
    monkeypatch.setattr(peek_mod, "IsWindow", lambda h: h == 51)
    monkeypatch.setattr(peek_mod, "DwmpActivateLivePreview", dwm_peek)
    assert peek_mod.activate_live_preview(True, 999, 51) is False
    assert not dwm_peek.called

    # TaskbarApps.peek rejects untracked HWND and PID-mismatched (recycled) HWND
    activate = Mock(return_value=True)
    exclude = Mock(return_value=True)
    monkeypatch.setattr(apps_mod, "activate_live_preview", activate)
    monkeypatch.setattr(apps_mod, "exclude_from_peek", exclude)

    apps = TaskbarApps()
    assert apps.peek(999, []) is False

    monkeypatch.setattr(apps_mod, "get_window_thread_process_id", lambda _h: (1, 9999))
    assert apps.peek(51, []) is False
    assert not activate.called

    # T02-4: zombie BackdropWindow(closed=False, hwnd=0) must be skipped for top_window and exclude_from_peek
    class _ZombieBackdrop(QObject):
        def __init__(self, window: QQuickWindow, hwnd: int, closed: bool = False) -> None:
            super().__init__(window)
            self.hwnd = hwnd
            self.closed = closed

    win = QQuickWindow()
    _ZombieBackdrop(win, 0, closed=False)
    monkeypatch.setattr(apps_mod, "BackdropWindow", _ZombieBackdrop)
    monkeypatch.setattr(apps_mod, "get_window_thread_process_id", lambda _h: (1, 4051))
    win_hwnd = int(win.winId())
    assert apps.peek(51, [win]) is True
    assert exclude.call_args_list == [call(win_hwnd)]
    assert activate.call_args_list == [call(True, 51, win_hwnd)]
    win.close()


# ---------------------------------------------------------------------------
# T05-2: TaskbarPreview hiding ghost-popup revival & allowed=false teardown
# ---------------------------------------------------------------------------


def test_t05_2_hiding_preview_blocks_ghost_revival_and_empty_crossfade(
    taskbar_widget: tuple[QQuickItem, QQuickWindow, list[str]],
    fake_open_windows: tuple[_FakeManager, _MemoryPins],
) -> None:
    item, _host, warnings = taskbar_widget
    mgr, _ = fake_open_windows
    mgr.open(61, "Mail", "mail", process_pid=5061)
    mgr.open(62, "Notes", "notes", process_pid=5062)
    wait(20)

    preview = item.findChild(QQuickWindow, "previewWindow")
    assert preview is not None
    preview.setProperty("previewArea", QRectF(0, 0, 800, 600))
    QMetaObject.invokeMethod(preview, "setCards", Q_ARG("QString", "mail"))
    QMetaObject.invokeMethod(preview, "revealCards")
    wait(20)
    assert preview.isVisible()

    # dismiss() clears previewKey and enters hiding=True while visible briefly remains True
    QMetaObject.invokeMethod(preview, "dismiss")
    assert preview.property("previewKey") == ""
    assert preview.property("hiding") is True

    # Calling revealCards() while previewKey == "" must NOT revive a ghost popup
    QMetaObject.invokeMethod(preview, "revealCards")
    assert preview.property("hiding") is True
    assert preview.property("previewKey") == ""

    # Calling setCards("notes") while hiding must NOT crossfade from outgoingKey=""
    QMetaObject.invokeMethod(preview, "setCards", Q_ARG("QString", "notes"))
    assert preview.property("outgoingKey") == ""
    assert preview.property("blend") == 1

    # Turning off settings.preview (allowed=False) must dismiss open preview
    QMetaObject.invokeMethod(preview, "revealCards")
    QQmlProperty.write(item.property("settings"), "preview", False)
    wait(150)
    assert preview.property("previewKey") == ""
    assert not preview.isVisible()
    assert not warnings, warnings


# ---------------------------------------------------------------------------
# T05-3: WindowThumbnail safe teardown & source size reset
# ---------------------------------------------------------------------------


def test_t05_3_window_thumbnail_host_deleted_first_releases_handle_cleanly(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered: list[int] = []
    unregistered: list[int] = []

    def fake_register(_dst: int, _src: int, handle_ptr: Any) -> int:
        handle_ptr._obj.value = 777
        registered.append(777)
        return 0

    def fake_unregister(handle: Any) -> int:
        unregistered.append(int(handle.value))
        return 0

    def fake_query(_handle: Any, size_ptr: Any) -> int:
        size_ptr._obj.cx = 320
        size_ptr._obj.cy = 200
        return 0

    monkeypatch.setattr(thumb_mod, "IsWindow", lambda _h: True)
    monkeypatch.setattr(thumb_mod, "DwmRegisterThumbnail", fake_register)
    monkeypatch.setattr(thumb_mod, "DwmUnregisterThumbnail", fake_unregister)
    monkeypatch.setattr(thumb_mod, "DwmQueryThumbnailSourceSize", fake_query)
    monkeypatch.setattr(thumb_mod, "DwmUpdateThumbnailProperties", lambda *_a: 0)

    win = QQuickWindow()
    thumb = WindowThumbnail()
    thumb.setParentItem(win.contentItem())
    thumb.setProperty("hwnd", 42)
    assert registered == [777]
    assert thumb.property("sourceWidth") == 320
    assert thumb.property("sourceHeight") == 200

    # Delete the host QQuickWindow BEFORE the thumbnail item — must not raise RuntimeError or leak DWM handle
    win.deleteLater()
    wait(30)
    assert unregistered == [777]
    assert thumb._handle.value.value in (0, None)
    assert thumb.property("sourceWidth") == 0
    assert thumb.property("sourceHeight") == 0
    thumb.deleteLater()
    wait(20)


def test_t05_3_window_thumbnail_preattached_parent_and_failed_query_resets_source(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    query_ok = [True]

    def fake_register(_dst: int, src: int, handle_ptr: Any) -> int:
        handle_ptr._obj.value = src
        return 0

    def fake_query(_handle: Any, size_ptr: Any) -> int:
        if not query_ok[0]:
            return 1
        size_ptr._obj.cx = 640
        size_ptr._obj.cy = 360
        return 0

    monkeypatch.setattr(thumb_mod, "IsWindow", lambda _h: True)
    monkeypatch.setattr(thumb_mod, "DwmRegisterThumbnail", fake_register)
    monkeypatch.setattr(thumb_mod, "DwmUnregisterThumbnail", lambda _h: 0)
    monkeypatch.setattr(thumb_mod, "DwmQueryThumbnailSourceSize", fake_query)
    monkeypatch.setattr(thumb_mod, "DwmUpdateThumbnailProperties", lambda *_a: 0)

    win = QQuickWindow()
    # Constructed with parent already attached to a QQuickWindow
    thumb = WindowThumbnail(win.contentItem())
    assert thumb._window is win
    thumb.setProperty("hwnd", 101)
    assert (thumb.property("sourceWidth"), thumb.property("sourceHeight")) == (640, 360)

    # Switching to another hwnd where DwmQueryThumbnailSourceSize fails must reset _source to (0, 0)
    query_ok[0] = False
    thumb.setProperty("hwnd", 102)
    assert (thumb.property("sourceWidth"), thumb.property("sourceHeight")) == (0, 0)

    thumb.setParentItem(None)
    thumb.deleteLater()
    win.close()
    wait(20)


# ---------------------------------------------------------------------------
# T05-4: PinManager atomic save, cache isolation, and rollback on failure
# ---------------------------------------------------------------------------


def test_t05_4_atomic_save_preserves_pins_json_and_rolls_back_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pins_file = tmp_path / "pins.json"
    initial = {
        "pinned_apps": {"path:C:\\app1.exe": {"title": "App 1"}},
        "pinned_order": ["path:C:\\app1.exe"],
    }
    pins_file.write_text(json.dumps(initial), encoding="utf-8")

    monkeypatch.setattr(PinManager, "get_pinned_apps_file", staticmethod(lambda: pins_file))
    monkeypatch.setattr(PinManager, "_apps_global_cache", {"data": None, "file_path": None, "mtime": None})

    pm = PinManager()
    pm.load_pinned_apps()
    assert pm.pinned_apps == initial["pinned_apps"]
    assert pm.pinned_order == initial["pinned_order"]

    # Cache isolation: mutating pm must not mutate a second loaded instance or global cache
    pm2 = PinManager()
    pm2.load_pinned_apps()
    assert pm.pinned_apps is not pm2.pinned_apps
    assert pm.pinned_order is not pm2.pinned_order

    # Simulate mid-commit I/O failure on os.replace — pins.json must NOT be truncated and memory must roll back
    real_replace = os.replace

    def fail_replace(_src: Any, _dst: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(pin_mgr_mod.os, "replace", fail_replace)
    monkeypatch.setattr(
        PinManager,
        "get_app_identifier",
        staticmethod(lambda _h, _d, resolve_shortcut=False: ("path:C:\\app2.exe", {"title": "App 2"})),
    )

    assert pm.pin_app(10, {"title": "App 2"}) is None
    assert pm.pinned_apps == initial["pinned_apps"]
    assert pm.pinned_order == initial["pinned_order"]
    assert json.loads(pins_file.read_text(encoding="utf-8")) == initial
    assert list(tmp_path.glob("*.tmp")) == []

    # Rollback on unpin failure
    pm.unpin("path:C:\\app1.exe")
    assert pm.pinned_apps == initial["pinned_apps"]
    assert pm.pinned_order == initial["pinned_order"]

    # Rollback on update_pinned_order failure
    pm.update_pinned_order(["path:C:\\other.exe"])
    assert pm.pinned_order == initial["pinned_order"]

    # Real atomic save succeeds when os.replace is restored
    monkeypatch.setattr(pin_mgr_mod.os, "replace", real_replace)
    assert pm.pin_app(10, {"title": "App 2"}) == "path:C:\\app2.exe"
    persisted = json.loads(pins_file.read_text(encoding="utf-8"))
    assert persisted["pinned_order"] == ["path:C:\\app1.exe", "path:C:\\app2.exe"]
    assert list(tmp_path.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# T05-5: Stale OpenWindows._app_ids refresh on navigation, pin, fallback, reuse
# ---------------------------------------------------------------------------


def test_t05_5_explorer_navigation_and_pin_avoid_duplicate_button(
    fake_open_windows: tuple[_FakeManager, _MemoryPins],
) -> None:
    mgr, pins = fake_open_windows
    apps = TaskbarApps()

    # Explorer opens FolderA
    mgr.open(
        71,
        "FolderA",
        "explorer:C:\\FolderA",
        process_name="explorer.exe",
        process_path="C:\\Windows\\explorer.exe",
        process_pid=6001,
    )
    assert [(a["id"], [w["hwnd"] for w in a["windows"]]) for a in apps.property("apps")] == [
        ("explorer:C:\\FolderA", [71])
    ]

    # Explorer navigates to FolderB (title changes -> _app_ids refreshes)
    mgr.update(71, title="FolderB", app="explorer:C:\\FolderB")
    assert [(a["id"], [w["hwnd"] for w in a["windows"]]) for a in apps.property("apps")] == [
        ("explorer:C:\\FolderB", [71])
    ]

    # Even if folder changed with the same title before pin, pin() syncs _app_ids[hwnd] to pinned_id
    pins.pin_override = "explorer:C:\\Other\\FolderB"
    apps.pin("explorer:C:\\FolderB")
    published = [(a["id"], a["pinned"], [w["hwnd"] for w in a["windows"]]) for a in apps.property("apps")]
    assert published == [("explorer:C:\\Other\\FolderB", True, [71])]


def test_t05_5_transient_window_fallback_and_hwnd_recycle_re_resolve(
    fake_open_windows: tuple[_FakeManager, _MemoryPins],
) -> None:
    mgr, _ = fake_open_windows
    ow = OpenWindows.instance()

    # Initial lookup returns None -> temporary window:81 fallback
    mgr.open(81, "Loading", "", process_name="StoreApp.exe", process_path="C:\\StoreApp.exe", process_pid=7001)
    assert ow.windows[81]["appId"] == "window:81"

    # Later update resolves real AUMID -> upgrades out of window:81
    mgr.update(81, title="Calculator", app="aumid:Microsoft.Calculator!App")
    assert ow.windows[81]["appId"] == "aumid:Microsoft.Calculator!App"

    # HWND 81 recycled to a new process without intervening _remove -> re-resolves appId
    mgr.update(
        81,
        title="Notepad",
        app="path:C:\\Windows\\notepad.exe",
        process_name="notepad.exe",
        process_path="C:\\Windows\\notepad.exe",
        process_pid=7002,
    )
    assert ow.windows[81]["appId"] == "path:C:\\Windows\\notepad.exe"
    assert ow.windows[81]["pid"] == 7002


# ---------------------------------------------------------------------------
# T05-6: Recycled-HWND window actions & non-blocking close_application
# ---------------------------------------------------------------------------


def test_t05_6_actions_and_deferred_activate_reject_recycled_or_removed_hwnd(
    fake_open_windows: tuple[_FakeManager, _MemoryPins],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr, _ = fake_open_windows
    mgr.open(91, "Target", "app", process_pid=8001)

    closed: list[tuple[int, int]] = []
    focused: list[int] = []
    restored: list[int] = []
    live_pid = [8001]

    monkeypatch.setattr(apps_mod, "IsWindow", lambda _h: True)
    monkeypatch.setattr(apps_mod, "IsIconic", lambda _h: True)
    monkeypatch.setattr(apps_mod, "resolve_base_and_focus", lambda h: (h, h))
    monkeypatch.setattr(apps_mod, "get_window_thread_process_id", lambda _h: (1, live_pid[0]))
    monkeypatch.setattr(apps_mod, "close_application", lambda h, *, expected_pid=0: closed.append((h, expected_pid)))
    monkeypatch.setattr(apps_mod, "set_foreground", focused.append)
    monkeypatch.setattr(apps_mod, "restore_window", restored.append)

    apps = TaskbarApps()

    # Mismatched snapshot PID (window closed & re-tracked under new process) -> rejected
    apps.close(91, 9999)
    apps.focus(91, 9999)
    assert closed == [] and focused == []

    # OS recycled HWND 91 to PID 8002 before WinEvent removed it -> rejected
    live_pid[0] = 8002
    apps.close(91, 8001)
    apps.focus(91, 8001)
    assert closed == [] and focused == []

    # Deferred activate() refocus: restore fires for PID 8001, then HWND recycles to PID 8002 before timer runs
    live_pid[0] = 8001
    apps.activate(91, 8001)
    assert restored == [91]
    assert focused == [91]
    focused.clear()
    live_pid[0] = 8002
    wait(30)
    # Deferred QTimer.singleShot(0) must NOT call set_foreground on recycled HWND
    assert focused == []

    # Matching PID passes through with expected_pid forwarded to close_application
    live_pid[0] = 8001
    apps.close(91, 8001)
    assert closed == [(91, 8001)]
    closed.clear()

    # Removed HWND (even if IsWindow is True because OS recycled it) -> rejected
    mgr.close(91)
    apps.close(91)
    apps.focus(91)
    assert closed == [] and focused == []


def test_t05_6_close_application_nonblocking_and_resource_finally_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted: list[tuple[int, int, int, int]] = []
    fake_u32 = MagicMock()
    fake_u32.GetAncestor.side_effect = lambda h, _flags: h
    fake_u32.SendMessageTimeoutW.side_effect = AssertionError("SendMessageTimeoutW must not block UI thread")
    monkeypatch.setattr(wa_mod, "u32", fake_u32)
    monkeypatch.setattr(wa_mod, "IsWindow", lambda _h: True)
    monkeypatch.setattr(wa_mod, "IsHungAppWindow", lambda _h: False)
    monkeypatch.setattr(wa_mod, "get_window_thread_process_id", lambda _h: (1, 1234))

    def record_post(hwnd: int, msg: int, wparam: int, lparam: int) -> bool:
        posted.append((hwnd, msg, wparam, lparam))
        return True

    monkeypatch.setattr(wa_mod, "PostMessage", record_post)

    # Responsive window uses non-blocking PostMessage(WM_SYSCOMMAND, SC_CLOSE) and never double-closes
    wa_mod.close_application(500, force=False, expected_pid=1234)
    assert posted == [(500, WM_SYSCOMMAND, SC_CLOSE, 0)]

    # Recycled PID rejected inside close_application
    posted.clear()
    wa_mod.close_application(500, force=False, expected_pid=9999)
    assert posted == []

    # Hung window posts non-blocking WM_CLOSE first when PostMessage succeeds
    posted.clear()
    monkeypatch.setattr(wa_mod, "IsHungAppWindow", lambda _h: True)
    wa_mod.close_application(501, force=False, expected_pid=1234)
    assert posted == [(501, WM_CLOSE, 0, 0)]

    # Hung window where PostMessage(WM_CLOSE) fails runs EndTask in background thread with PID check
    end_task_done = threading.Event()
    end_task_threads: list[int] = []

    def fake_end_task(hwnd: int, shutdown: bool, force: bool) -> bool:
        end_task_threads.append(threading.get_ident())
        end_task_done.set()
        return True

    fake_u32.EndTask.side_effect = fake_end_task
    monkeypatch.setattr(wa_mod, "PostMessage", lambda *_a: False)
    wa_mod.close_application(501, force=False, expected_pid=1234)
    assert end_task_done.wait(timeout=2.0)
    assert end_task_threads == [end_task_threads[0]] and end_task_threads[0] != threading.get_ident()

    # force=True closes process_handle in finally even if TerminateProcess raises
    fake_u32.EndTask.side_effect = lambda *_a: False
    fake_k32 = MagicMock()
    fake_k32.OpenProcess.return_value = 4444
    fake_k32.TerminateProcess.side_effect = RuntimeError("terminate boom")
    monkeypatch.setattr(wa_mod, "k32", fake_k32)
    wa_mod.close_application(502, force=True, expected_pid=1234)
    fake_k32.CloseHandle.assert_called_once_with(4444)

    # force_foreground_focus detaches AttachThreadInput in finally even if SetForegroundWindow raises
    fake_u32.GetForegroundWindow.return_value = 600
    fake_u32.AttachThreadInput.return_value = 1
    fake_u32.SetForegroundWindow.side_effect = RuntimeError("focus boom")
    fake_k32.GetCurrentThreadId.return_value = 77
    monkeypatch.setattr(wa_mod, "get_window_thread_process_id", lambda _h: (88, 1234))
    wa_mod.force_foreground_focus(503)
    assert fake_u32.AttachThreadInput.call_args_list == [call(77, 88, True), call(77, 88, False)]


# ---------------------------------------------------------------------------
# T05-7: Stale explorer.exe COM proxy recovery (IVirtualDesktopManager & Shell)
# ---------------------------------------------------------------------------


def test_t05_7_vdm_invalidates_and_retries_after_explorer_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    stale_vdm = Mock()
    stale_vdm.GetWindowDesktopId.side_effect = COMError(
        -2147023174,  # 0x800706BA RPC_S_SERVER_UNAVAILABLE
        "RPC server unavailable",
        (None, None, None, 0, None),
    )
    fresh_vdm = Mock()
    fresh_vdm.GetWindowDesktopId.return_value = b"\x01" * 16

    created = Mock(return_value=fresh_vdm)
    monkeypatch.setattr(app_win_mod, "create_com_object", created)
    monkeypatch.setattr(ApplicationWindow, "_vdm", stale_vdm)

    win = ApplicationWindow.__new__(ApplicationWindow)
    win.hwnd = 700
    win.process_name = "ApplicationFrameHost.exe"
    monkeypatch.setattr(win, "is_cloaked", lambda: True)

    assert win._is_ghost_uwp_app() is False
    assert created.call_count == 1
    assert ApplicationWindow._vdm is fresh_vdm

    # Per-window TYPE_E_ELEMENTNOTFOUND must NOT discard healthy cached _vdm
    fresh_vdm.GetWindowDesktopId.side_effect = COMError(
        -2147319765,  # 0x8002802B TYPE_E_ELEMENTNOTFOUND
        "Element not found",
        (None, None, None, 0, None),
    )
    assert win._is_ghost_uwp_app() is True
    assert created.call_count == 1
    assert ApplicationWindow._vdm is fresh_vdm


def test_t05_7_shell_application_cache_recovers_after_explorer_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_ctx_mod._get_shell_application.cache_clear()
    try:
        stale_shell = Mock()
        stale_shell.Windows.side_effect = COMError(
            -2147417848,  # 0x80010108 RPC_E_DISCONNECTED
            "The object invoked has disconnected from its clients.",
            (None, None, None, 0, None),
        )
        fresh_shell = Mock()
        fresh_shell.Windows.return_value = [SimpleNamespace(HWND=808, LocationURL="file:///C:/Users/Test%20User/Docs")]

        create_dispatch = Mock(side_effect=[stale_shell, fresh_shell])
        monkeypatch.setattr(pin_ctx_mod, "create_dispatch", create_dispatch)
        monkeypatch.setattr(pin_ctx_mod, "get_aumid_for_window", lambda _h: None)

        ctx = pin_ctx_mod.collect_window_context(
            808,
            {
                "process_name": "explorer.exe",
                "title": "Docs",
                "process_path": "C:\\Windows\\explorer.exe",
                "process_pid": 9001,
            },
        )
        assert ctx is not None
        assert ctx.explorer_path == "C:\\Users\\Test User\\Docs"
        assert create_dispatch.call_count == 2
    finally:
        pin_ctx_mod._get_shell_application.cache_clear()


# ---------------------------------------------------------------------------
# T07-1: Context menu closes cleanly when Taskbar is destroyed
# ---------------------------------------------------------------------------


def test_t07_1_context_menu_closes_on_taskbar_destruction(
    taskbar_widget: tuple[QQuickItem, QQuickWindow, list[str]],
    fake_open_windows: tuple[_FakeManager, _MemoryPins],
) -> None:
    item, _host, warnings = taskbar_widget
    mgr, _ = fake_open_windows
    mgr.open(909, "Notes", "notes", process_pid=9090)
    wait(20)

    buttons = find_item(item, "buttons")
    assert buttons is not None
    button = next(child for child in buttons.childItems() if child.property("key") == "notes")

    existing = set(QGuiApplication.topLevelWindows())
    QMetaObject.invokeMethod(item, "openMenu", Q_ARG("QQuickItem*", button))
    menu = next(w for w in QGuiApplication.topLevelWindows() if w not in existing)
    assert menu.isVisible()

    # Destroying the taskbar must close its unparented createObject(null, ...) context menu
    item.setParentItem(None)
    sip.delete(item)
    wait(30)
    assert sip.isdeleted(menu) or not menu.isVisible()
    assert not warnings, warnings
