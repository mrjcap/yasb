# pyright: reportPrivateUsage=false

"""Regression tests for Wave-2 bucket 21 (B21-01 .. B21-16)."""

from __future__ import annotations

import copy
import ctypes
import gc
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, call

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QObject, QThread, pyqtSignal
from PyQt6.QtGui import QGuiApplication

from core.bar import graphics_memory as gm_mod
from core.bar import maximized as max_mod
from core.bar.graphics_memory import GraphicsMemory
from core.bar.maximized import MaximizedWindows
from core.events.service import EventService
from core.events.win32 import WinEvent
from core.services.active_window import tracker as tracker_mod
from core.services.active_window.tracker import ActiveWindowTracker
from core.services.komorebi import client as komo_client_mod
from core.services.komorebi import workspaces as komo_ws_mod
from core.services.komorebi.client import KomorebiClient
from core.services.komorebi.workspaces import KomorebiWorkspacesModel
from core.services.language import keyboard as kbd_mod
from core.services.language.keyboard import KeyboardLanguage
from core.services.taskbar import apps as apps_mod
from core.services.taskbar import pin_context as pin_ctx_mod
from core.services.taskbar import pin_manager as pin_mgr_mod
from core.services.taskbar.apps import OpenWindows, TaskbarApps
from core.services.taskbar.pin_context import WindowContext
from core.services.taskbar.pin_manager import PinManager
from core.services.window_switcher import windows as switcher_mod
from core.services.window_switcher.windows import WindowList
from core.utils.win32 import event_listener
from core.utils.win32.constants import (
    HSHELL_WINDOWACTIVATED,
    HSHELL_WINDOWDESTROYED,
    WM_INPUTLANGCHANGEREQUEST,
    WS_CHILD,
    WS_POPUP,
)
from core.utils.win32.shell_hook import shell_event
from core.utils.win32.structs import UNICODE_STRING
from tests.support.qt import wait

# ---------------------------------------------------------------------------
# Helpers for ActiveWindowTracker tests (B21-01 .. B21-03)
# ---------------------------------------------------------------------------


def _win_info(
    hwnd: int,
    title: str,
    *,
    process: str = "notes.exe",
    pid: int | None = None,
    path: str = "",
    class_name: str = "AppWindow",
    monitor_hwnd: int = 1,
) -> dict[str, Any]:
    return {
        "hwnd": hwnd,
        "title": title,
        "class_name": class_name,
        "process": {"name": process, "pid": 1000 + hwnd if pid is None else pid, "path": path},
        "monitor_hwnd": monitor_hwnd,
        "monitor_info": {"device": "\\\\.\\DISPLAY1"},
        "rect": {},
    }


class _FakeDesktop:
    def __init__(self) -> None:
        self.windows: dict[int, dict[str, Any]] = {}
        self.foreground = 0

    def focus(self, info: dict[str, Any]) -> None:
        self.windows[info["hwnd"]] = info
        self.foreground = info["hwnd"]
        shell_event(HSHELL_WINDOWACTIVATED).emit(info["hwnd"])


@pytest.fixture
def active_desktop(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> _FakeDesktop:
    desktop = _FakeDesktop()

    def fake_hwnd_info(hwnd: int) -> dict[str, Any] | None:
        return copy.deepcopy(desktop.windows.get(hwnd))

    def fake_app_name(pid: int) -> str:
        return f"App {pid}"

    def zero_style(_hwnd: int, _idx: int) -> int:
        return 0

    monkeypatch.setattr(event_listener, "ensure_system_event_listener", lambda: None)
    monkeypatch.setattr(tracker_mod, "GetForegroundWindow", lambda: desktop.foreground)
    monkeypatch.setattr(tracker_mod, "get_hwnd_info", fake_hwnd_info)
    monkeypatch.setattr(tracker_mod, "get_app_name_from_pid", fake_app_name)
    monkeypatch.setattr(tracker_mod, "GetWindowLong", zero_style)
    return desktop


# ---------------------------------------------------------------------------
# B21-01: GoneWindowNeverStuckDisplayed
# ---------------------------------------------------------------------------


def test_b21_01_window_gone_to_ignored_process_clears_displayed_window(active_desktop: _FakeDesktop) -> None:
    tracker = ActiveWindowTracker()
    try:
        active_desktop.focus(_win_info(10, "Notes"))
        assert tracker.property("hasWindow") is True
        assert tracker.property("text") == "Notes"

        # W1 closes while OS shifts foreground to ignored process Flow.Launcher.exe
        active_desktop.windows[20] = _win_info(20, "Flow Launcher", process="Flow.Launcher.exe")
        active_desktop.foreground = 20
        shell_event(HSHELL_WINDOWDESTROYED).emit(10)
        assert tracker.property("hasWindow") is False
        assert tracker.property("text") == ""

        # User-configured ignoreProcesses also clears W1 when W1 is cloaked
        tracker.setProperty("ignoreProcesses", ["overlay.exe"])
        active_desktop.focus(_win_info(11, "Editor"))
        assert tracker.property("text") == "Editor"
        active_desktop.windows[21] = _win_info(21, "Overlay", process="overlay.exe")
        active_desktop.foreground = 21
        EventService().emit_event(WinEvent.EventObjectCloaked, 11, WinEvent.EventObjectCloaked)
        assert tracker.property("hasWindow") is False
    finally:
        sip.delete(tracker)


def test_b21_01_owned_top_level_popup_clears_while_ws_child_ignored(
    active_desktop: _FakeDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    styles = {30: WS_POPUP, 31: WS_CHILD}

    def get_style(hwnd: int, _idx: int) -> int:
        return styles.get(hwnd, 0)

    monkeypatch.setattr(tracker_mod, "GetWindowLong", get_style)
    tracker = ActiveWindowTracker()
    try:
        # Owned WS_POPUP top-level window MUST clear when destroyed/minimized
        active_desktop.focus(_win_info(30, "Owned Dialog"))
        assert tracker.property("text") == "Owned Dialog"
        active_desktop.foreground = 0
        shell_event(HSHELL_WINDOWDESTROYED).emit(30)
        assert tracker.property("hasWindow") is False

        # Genuine WS_CHILD window still returns early
        active_desktop.focus(_win_info(31, "Child Pane"))
        assert tracker.property("text") == "Child Pane"
        active_desktop.foreground = 0
        shell_event(HSHELL_WINDOWDESTROYED).emit(31)
        assert tracker.property("hasWindow") is True
    finally:
        sip.delete(tracker)


# ---------------------------------------------------------------------------
# B21-02: BackgroundEventNeverBlanksForeground
# ---------------------------------------------------------------------------


def test_b21_02_background_events_and_rewritten_titles_never_blank_foreground(
    active_desktop: _FakeDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    def lookup_screen(name: str) -> int:
        return 1 if name == "DISPLAY1" else 2

    monkeypatch.setattr(tracker_mod, "screen_monitor", lookup_screen)
    tracker = ActiveWindowTracker()
    try:
        tracker.setProperty("screenName", "DISPLAY1")
        tracker.setProperty("monitorExclusive", True)
        wait(10)

        active_desktop.focus(_win_info(40, "Editor", monitor_hwnd=1))
        assert tracker.property("text") == "Editor"

        # Non-foreground window on monitor 2 triggers _on_focus_change (e.g. MoveSizeEnd) -> must NOT blank W1
        active_desktop.windows[41] = _win_info(41, "Background", monitor_hwnd=2)
        EventService().emit_event(WinEvent.EventSystemMoveSizeEnd, 41, WinEvent.EventSystemMoveSizeEnd)
        assert tracker.property("hasWindow") is True
        assert tracker.property("text") == "Editor"

        # Non-foreground window with ignored title ("Search") -> must NOT blank W1
        active_desktop.windows[42] = _win_info(42, "Search", monitor_hwnd=1)
        EventService().emit_event(WinEvent.EventSystemMinimizeEnd, 42, WinEvent.EventSystemMinimizeEnd)
        assert tracker.property("hasWindow") is True
        assert tracker.property("text") == "Editor"

        # Real foreground window whose rewritten title equals an IGNORED_TITLES string ("Search") must NOT be blanked
        tracker.setProperty("rewrite", [{"pattern": "My Search Tool", "replacement": "Search"}])
        wait(10)
        active_desktop.focus(_win_info(43, "My Search Tool", monitor_hwnd=1))
        assert tracker.property("hasWindow") is True
        assert tracker.property("text") == "Search"

        # Genuine foreground window with raw IGNORED_TITLES still clears
        active_desktop.focus(_win_info(44, "Program Manager", monitor_hwnd=1))
        assert tracker.property("hasWindow") is False
    finally:
        sip.delete(tracker)


def test_b21_02_throttled_redraw_cancelled_on_focus_change_and_window_gone(active_desktop: _FakeDesktop) -> None:
    tracker = ActiveWindowTracker()
    try:
        op = _win_info(50, "Copying 10%", class_name="OperationStatusWindow")
        active_desktop.focus(op)
        # Immediate second redraw arms _throttle_timer for hwnd 50
        active_desktop.windows[50]["title"] = "Copying 20%"
        tracker._on_name_change(50)
        assert tracker._throttled_hwnd == 50
        assert tracker._throttle_timer.isActive() is True

        # Focus moves to another window -> pending throttle for 50 is cancelled
        active_desktop.focus(_win_info(51, "Terminal"))
        assert tracker._throttled_hwnd == 0
        assert tracker._throttle_timer.isActive() is False
        assert tracker.property("text") == "Terminal"

        # Re-focus op, arm throttle, then close op -> pending throttle cancelled
        active_desktop.focus(op)
        tracker._on_name_change(50)
        assert tracker._throttle_timer.isActive() is True
        active_desktop.foreground = 0
        shell_event(HSHELL_WINDOWDESTROYED).emit(50)
        assert tracker._throttled_hwnd == 0
        assert tracker._throttle_timer.isActive() is False
    finally:
        sip.delete(tracker)


# ---------------------------------------------------------------------------
# B21-03: AppNameCacheReflectsLiveProcess
# ---------------------------------------------------------------------------


def test_b21_03_app_name_cache_handles_pid_reuse_zero_pid_and_lru_bound(
    active_desktop: _FakeDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    current_name = {"value": "Notepad"}
    calls: list[int] = []

    def fake_app_name(pid: int) -> str:
        calls.append(pid)
        return current_name["value"]

    monkeypatch.setattr(tracker_mod, "get_app_name_from_pid", fake_app_name)
    monkeypatch.setattr(tracker_mod, "_APP_NAME_CACHE_MAX", 2)
    tracker = ActiveWindowTracker()
    try:
        # Process A at PID 4200
        active_desktop.focus(_win_info(60, "Doc", process="notepad.exe", pid=4200, path="C:\\Windows\\notepad.exe"))
        assert tracker.property("window")["app_name"] == "Notepad"

        # Process B reuses PID 4200 with a different executable -> must NOT return stale "Notepad"
        current_name["value"] = "Chrome"
        active_desktop.focus(
            _win_info(61, "Tab", process="chrome.exe", pid=4200, path="C:\\Program Files\\Chrome\\chrome.exe")
        )
        assert tracker.property("window")["app_name"] == "Chrome"
        assert calls == [4200, 4200]

        # PID 0 must never be cached or call get_app_name_from_pid(0)
        active_desktop.focus(_win_info(62, "First Unknown", process="", pid=0, path=""))
        assert tracker.property("window")["app_name"] == "First Unknown"
        active_desktop.focus(_win_info(63, "Second Unknown", process="", pid=0, path=""))
        assert tracker.property("window")["app_name"] == "Second Unknown"
        assert 0 not in calls

        # LRU cache remains bounded at _APP_NAME_CACHE_MAX = 2
        current_name["value"] = "Code"
        active_desktop.focus(_win_info(64, "Workspace", process="code.exe", pid=5000, path="C:\\code.exe"))
        assert len(tracker._app_names) == 2
        assert (4200, "c:\\windows\\notepad.exe") not in tracker._app_names
    finally:
        sip.delete(tracker)


# ---------------------------------------------------------------------------
# B21-04: StoppedTrackerNeverRunsTimer
# ---------------------------------------------------------------------------


def test_b21_04_reentrant_unfollow_during_start_never_leaves_timer_running(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    def is_zoomed(hwnd: int) -> bool:
        return hwnd == 101

    def monitor_for(_hwnd: int, _flags: int = 0) -> int:
        return 7

    monkeypatch.setattr(max_mod, "IsZoomed", is_zoomed)
    monkeypatch.setattr(max_mod, "_counts", is_zoomed)
    monkeypatch.setattr(max_mod, "enum_windows", lambda: [101])
    monkeypatch.setattr(max_mod, "GetForegroundWindow", lambda: 101)
    monkeypatch.setattr(max_mod, "MonitorFromWindow", monitor_for)

    # Case 1: explicit unfollow() inside changed slot emitted synchronously from _start()
    tracker = MaximizedWindows()
    follower = QObject()
    tracker.changed.connect(lambda: tracker.unfollow(follower))
    tracker.follow(follower)
    assert len(tracker._followers) == 0
    assert tracker._timer.isActive() is False
    assert tracker._windows == {}

    # Case 2: sole follower destroyed inside changed slot during _start()
    tracker2 = MaximizedWindows()
    ephemeral = QObject()

    def delete_ephemeral() -> None:
        if not sip.isdeleted(ephemeral):
            sip.delete(ephemeral)

    tracker2.changed.connect(delete_ephemeral)
    tracker2.follow(ephemeral)
    assert len(tracker2._followers) == 0
    assert tracker2._timer.isActive() is False


# ---------------------------------------------------------------------------
# Helpers for TaskbarApps tests (B21-05 .. B21-07)
# ---------------------------------------------------------------------------


class _FakeWindowSource(QObject):
    window_added = pyqtSignal(int, dict)
    window_removed = pyqtSignal(int, dict)
    window_updated = pyqtSignal(int, dict)
    window_monitor_changed = pyqtSignal(int, dict)
    window_minimize_changed = pyqtSignal(int, bool)

    def __init__(self) -> None:
        super().__init__()
        self.windows: dict[int, dict[str, Any]] = {}

    def get_windows(self) -> dict[int, Any]:
        return {h: SimpleNamespace(as_dict=self._make_dict_fn(data)) for h, data in self.windows.items()}

    @staticmethod
    def _make_dict_fn(data: dict[str, Any]) -> Any:
        def _as_dict() -> dict[str, Any]:
            return data

        return _as_dict

    def open(self, hwnd: int, title: str, app: str, **extra: Any) -> None:
        data: dict[str, Any] = {
            "hwnd": hwnd,
            "title": title,
            "app": app,
            "class_name": "Window",
            "is_active": extra.get("is_active", False),
            "is_flashing": False,
            "is_cloaked": False,
            "monitor_handle": extra.get("monitor_handle", 1),
            "process_name": f"{app}.exe",
            "process_pid": extra.get("process_pid", 1000 + hwnd),
            "process_path": f"C:\\{app}.exe",
            "can_minimize": True,
        }
        self.windows[hwnd] = data
        self.window_added.emit(hwnd, data)


class _StubPins(PinManager):
    def __init__(self, pinned: dict[str, str] | None = None) -> None:
        super().__init__()
        self._init_pinned = pinned or {}

    def load_pinned_apps(self) -> None:
        self.pinned_apps = {uid: {"title": title} for uid, title in self._init_pinned.items()}
        self.pinned_order = list(self._init_pinned)

    @staticmethod
    def get_app_unique_id(hwnd: int, window_data: dict[str, Any]) -> str | None:
        return window_data.get("app")

    def icon_source(self, unique_id: str, metadata: dict[str, str] | None = None) -> None:
        return None


# ---------------------------------------------------------------------------
# B21-05: TaskbarScreenFilterNeverLeaksAllMonitors
# ---------------------------------------------------------------------------


def test_b21_05_unresolved_screen_name_never_leaks_other_monitor_windows(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    def lookup_monitor(name: str) -> int | None:
        return 1 if name == "DISPLAY1" else None

    src = _FakeWindowSource()
    pins = _StubPins({"terminal": "Terminal"})
    monkeypatch.setattr(OpenWindows, "_instance", OpenWindows(src, pins))
    monkeypatch.setattr(apps_mod, "screen_monitor", lookup_monitor)

    src.open(101, "Main Win", "editor", monitor_handle=1)
    src.open(102, "Second Win", "browser", monitor_handle=2)

    bar_missing = TaskbarApps()
    bar_all = TaskbarApps()
    try:
        bar_missing.setProperty("screenName", "DISPLAY2")
        # Configured screen unresolved -> pinned apps stay, NO open windows from other monitors leak
        published = [(a["id"], a["pinned"], [w["hwnd"] for w in a["windows"]]) for a in bar_missing.property("apps")]
        assert published == [("terminal", True, [])]

        # Empty screenName still shows all monitors
        all_hwnds = [w["hwnd"] for a in bar_all.property("apps") for w in a["windows"]]
        assert all_hwnds == [101, 102]
    finally:
        sip.delete(bar_missing)
        sip.delete(bar_all)


# ---------------------------------------------------------------------------
# B21-06: NoOrphanedPeekOnOwnerDestroy
# ---------------------------------------------------------------------------


def test_b21_06_destroying_peek_owner_releases_dwm_live_preview(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    def one_monitor(_name: str) -> int:
        return 1

    def pid_for(hwnd: int) -> tuple[int, int]:
        return 1, 1000 + hwnd

    src = _FakeWindowSource()
    ow = OpenWindows(src, _StubPins())
    monkeypatch.setattr(OpenWindows, "_instance", ow)
    monkeypatch.setattr(apps_mod, "screen_monitor", one_monitor)
    monkeypatch.setattr(apps_mod, "get_window_thread_process_id", pid_for)
    activate = Mock(return_value=True)
    monkeypatch.setattr(apps_mod, "activate_live_preview", activate)
    monkeypatch.setattr(apps_mod, "exclude_from_peek", Mock(return_value=True))

    src.open(201, "Win A", "appA", process_pid=1201)
    src.open(202, "Win B", "appB", process_pid=1202)

    # Case 1: QObject TaskbarApps owner destroyed while peek is active -> DWM preview deactivated
    bar_a = TaskbarApps()
    assert bar_a.peek(201, []) is True
    assert ow._peek_hwnd == 201
    activate.reset_mock()
    sip.delete(bar_a)
    assert activate.call_args_list == [call(False, 0, 0)]
    assert ow.peek_owner() is None
    assert ow._peek_hwnd == 0

    # Case 2: Ownership moves to bar_b before bar_a is destroyed -> bar_b's peek stays active
    bar_a2 = TaskbarApps()
    bar_b = TaskbarApps()
    assert bar_a2.peek(201, []) is True
    assert bar_b.peek(202, []) is True
    activate.reset_mock()
    sip.delete(bar_a2)
    assert activate.call_args_list == []
    assert ow.peek_owner() is bar_b
    assert ow._peek_hwnd == 202
    sip.delete(bar_b)
    assert activate.call_args_list == [call(False, 0, 0)]

    # Case 3: Plain Python object owner GC'd -> weakref.finalize cleans up
    activate.reset_mock()

    class _Owner:
        pass

    owner: _Owner | None = _Owner()
    ow.claim_peek(owner, 201)
    owner = None
    gc.collect()
    assert activate.call_args_list == [call(False, 0, 0)]
    assert ow._peek_hwnd == 0


# ---------------------------------------------------------------------------
# B21-07: DelayedRestoreNeverStealsNewerFocus
# ---------------------------------------------------------------------------


def test_b21_07_delayed_restore_aborts_when_newer_activate_or_focus_occurs(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    iconic = {301}
    focused: list[int] = []

    def one_monitor(_name: str) -> int:
        return 1

    def always_window(_hwnd: int) -> bool:
        return True

    def identity_resolve(hwnd: int) -> tuple[int, int]:
        return hwnd, hwnd

    def never_active(_hwnd: int) -> bool:
        return False

    def pid_for(hwnd: int) -> tuple[int, int]:
        return 1, 1000 + hwnd

    def is_iconic(hwnd: int) -> bool:
        return hwnd in iconic

    def noop(_hwnd: int) -> None:
        return None

    src = _FakeWindowSource()
    monkeypatch.setattr(OpenWindows, "_instance", OpenWindows(src, _StubPins()))
    monkeypatch.setattr(apps_mod, "screen_monitor", one_monitor)
    monkeypatch.setattr(apps_mod, "IsWindow", always_window)
    monkeypatch.setattr(apps_mod, "resolve_base_and_focus", identity_resolve)
    monkeypatch.setattr(apps_mod, "is_owner_root_active", never_active)
    monkeypatch.setattr(apps_mod, "get_window_thread_process_id", pid_for)
    monkeypatch.setattr(apps_mod, "IsIconic", is_iconic)
    monkeypatch.setattr(apps_mod, "restore_window", noop)
    monkeypatch.setattr(apps_mod, "show_window", noop)
    monkeypatch.setattr(apps_mod, "set_foreground", focused.append)

    src.open(301, "Minimized A", "appA", process_pid=1301)
    src.open(302, "Normal B", "appB", process_pid=1302)

    apps = TaskbarApps()
    try:
        # Click minimized A (queues 0ms _refocus(301)), then synchronously click B before tick fires
        apps.activate(301)
        apps.activate(302)
        assert focused == [301, 302]
        wait(20)
        # Queued _refocus(301) must NOT steal focus back from 302
        assert focused == [301, 302]

        # Same fence when focus(302) supersedes activate(301)
        focused.clear()
        apps.activate(301)
        apps.focus(302)
        wait(20)
        assert focused == [301, 302]
    finally:
        sip.delete(apps)


# ---------------------------------------------------------------------------
# B21-08: HostProcessesNeverShareShortcutCache
# ---------------------------------------------------------------------------


def test_b21_08_host_executables_never_share_shortcut_cache_and_missing_pins_clears_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    devmgmt_lnk = tmp_path / "Device Manager.lnk"
    services_lnk = tmp_path / "Services.lnk"
    devmgmt_lnk.write_bytes(b"lnk")
    services_lnk.write_bytes(b"lnk")

    monkeypatch.setattr(PinManager, "_shortcut_cache", {})
    monkeypatch.setattr(PinManager, "_shortcut_name_cache", {})
    monkeypatch.setattr(PinManager, "_apps_global_cache", {"data": None, "file_path": None, "mtime": None})

    def fake_find_app_shortcut(
        exe_path: str,
        *,
        candidate_names: list[str],
        shortcut_cache: dict[str, str],
    ) -> tuple[str, str] | None:
        # Simulate real find_app_shortcut writing into the passed shortcut_cache dict
        for key in pin_mgr_mod.normalized_targets(exe_path):
            if key in shortcut_cache:
                return shortcut_cache[key], Path(shortcut_cache[key]).stem
        if "Device Manager" in candidate_names:
            for key in pin_mgr_mod.normalized_targets(exe_path):
                shortcut_cache[key] = str(devmgmt_lnk)
            return str(devmgmt_lnk), "Device Manager"
        if "Services" in candidate_names:
            for key in pin_mgr_mod.normalized_targets(exe_path):
                shortcut_cache[key] = str(services_lnk)
            return str(services_lnk), "Services"
        return None

    def no_name_shortcut(*_a: Any, **_k: Any) -> None:
        return None

    def no_cmdline(_ctx: WindowContext) -> None:
        return None

    monkeypatch.setattr(pin_mgr_mod, "find_app_shortcut", fake_find_app_shortcut)
    monkeypatch.setattr(pin_mgr_mod, "find_shortcut_by_name", no_name_shortcut)
    monkeypatch.setattr(pin_mgr_mod, "ensure_command_line", no_cmdline)

    ctx1 = WindowContext(
        hwnd=1,
        exe_path="C:\\Windows\\System32\\mmc.exe",
        aumid=None,
        base_pid=100,
        process_name="mmc.exe",
        window_title="Device Manager",
        is_explorer=False,
    )
    ctx2 = WindowContext(
        hwnd=2,
        exe_path="C:\\Windows\\System32\\mmc.exe",
        aumid=None,
        base_pid=101,
        process_name="mmc.exe",
        window_title="Services",
        is_explorer=False,
    )

    meta1 = PinManager._resolve_pin_metadata(ctx1)
    assert meta1["shortcut_path"] == str(devmgmt_lnk)
    assert meta1["title"] == "Device Manager"
    assert PinManager._shortcut_cache == {}

    meta2 = PinManager._resolve_pin_metadata(ctx2)
    assert meta2["shortcut_path"] == str(services_lnk)
    assert meta2["title"] == "Services"
    assert PinManager._shortcut_cache == {}

    # Missing pins.json clears stale _shortcut_cache
    PinManager._shortcut_cache["c:\\stale.exe"] = str(devmgmt_lnk)
    monkeypatch.setattr(PinManager, "get_pinned_apps_file", staticmethod(lambda: tmp_path / "missing_pins.json"))
    pm = PinManager()
    pm.load_pinned_apps()
    assert PinManager._shortcut_cache == {}


# ---------------------------------------------------------------------------
# B21-09: AumidLaunchFallsBackToAppsFolder
# ---------------------------------------------------------------------------


def test_b21_09_aumid_launch_falls_back_to_apps_folder_and_parses_embedded_quotes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[tuple[str, str | None]] = []

    def fake_startfile(path: str, *args: Any, **kwargs: Any) -> None:
        started.append((path, kwargs.get("arguments")))

    def empty_shortcut(_path: str) -> SimpleNamespace:
        return SimpleNamespace(target="", arguments="", working_directory="")

    monkeypatch.setattr(os, "startfile", fake_startfile)

    # Case 1: MSIX .lnk exists, has empty target, launched with extra_arguments
    msix_lnk = tmp_path / "Windows Terminal.lnk"
    msix_lnk.write_bytes(b"lnk")
    monkeypatch.setattr(pin_mgr_mod, "read_shortcut", empty_shortcut)

    pm = PinManager()
    uid = "aumid:Microsoft.WindowsTerminal_8wekyb3d8bbwe!App"
    pm.pinned_apps[uid] = {"title": "Windows Terminal", "shortcut_path": str(msix_lnk)}
    pm.launch_pinned_app(uid, "-p {guid}")
    assert started == [("shell:AppsFolder\\Microsoft.WindowsTerminal_8wekyb3d8bbwe!App", "-p {guid}")]

    # Case 2: Deleted/moved .lnk with no extra_arguments also falls back to shell:AppsFolder
    started.clear()
    pm.pinned_apps[uid] = {"title": "Windows Terminal", "shortcut_path": str(tmp_path / "deleted.lnk")}
    pm.launch_pinned_app(uid)
    assert started == [("shell:AppsFolder\\Microsoft.WindowsTerminal_8wekyb3d8bbwe!App", None)]

    # Case 3: _launch_exe handles embedded-quote flags and quoted paths via Windows quoting rules
    popens: list[list[str]] = []

    def fake_popen(cmd: list[str], **_kwargs: Any) -> Mock:
        popens.append(cmd)
        return Mock()

    monkeypatch.setattr(pin_mgr_mod.subprocess, "Popen", fake_popen)
    PinManager._launch_exe("C:\\chrome.exe", '--profile-directory="Profile 1" "C:\\My Docs\\page.html"')
    assert popens == [["C:\\chrome.exe", "--profile-directory=Profile 1", "C:\\My Docs\\page.html"]]


# ---------------------------------------------------------------------------
# B21-10: ExplorerUncPathAndUnicodeStringBounds
# ---------------------------------------------------------------------------


def test_b21_10_explorer_unc_url_and_unicode_string_length_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_ctx_mod._get_shell_application.cache_clear()
    try:
        fake_shell = Mock()
        fake_shell.Windows.return_value = [
            SimpleNamespace(HWND=1, LocationURL="file://nas/media/My%20Videos"),
            SimpleNamespace(HWND=2, LocationURL="file:///C:/Users/Test%20User"),
            SimpleNamespace(HWND=3, LocationURL="shell:RecycleBinFolder"),
        ]

        def fake_dispatch(_name: str) -> Mock:
            return fake_shell

        monkeypatch.setattr(pin_ctx_mod, "create_dispatch", fake_dispatch)

        assert pin_ctx_mod._resolve_explorer_path(1) == "\\\\nas\\media\\My Videos"
        assert pin_ctx_mod._resolve_explorer_path(2) == "C:\\Users\\Test User"
        assert pin_ctx_mod._resolve_explorer_path(3) == "shell:RecycleBinFolder"
    finally:
        pin_ctx_mod._get_shell_application.cache_clear()

    # Non-NUL-terminated UNICODE_STRING with trailing non-NUL garbage past Length
    raw_text = "mmc.exe services.mscTRAILING_GARBAGE"
    valid_text = "mmc.exe services.msc"
    text_buf = ctypes.create_unicode_buffer(raw_text)
    struct_size = ctypes.sizeof(UNICODE_STRING)

    def fake_nt_query(_hproc: Any, _cls: int, out_buf: Any, out_len: int, ret_len_ptr: Any) -> int:
        ret_len_ptr._obj.value = struct_size
        if out_buf is None:
            return -1073741789  # STATUS_BUFFER_TOO_SMALL
        us = ctypes.cast(out_buf, ctypes.POINTER(UNICODE_STRING)).contents
        us.Length = len(valid_text) * 2
        us.MaximumLength = len(raw_text) * 2
        ctypes.c_void_p.from_buffer(us, UNICODE_STRING.Buffer.offset).value = ctypes.addressof(text_buf)
        return 0

    fake_k32 = Mock()
    fake_k32.OpenProcess.return_value = 999
    fake_ntdll = Mock()
    fake_ntdll.NtQueryInformationProcess.side_effect = fake_nt_query
    monkeypatch.setattr(pin_ctx_mod, "kernel32", fake_k32)
    monkeypatch.setattr(pin_ctx_mod, "ntdll", fake_ntdll)

    assert pin_ctx_mod._get_process_command_line(1234) == valid_text
    fake_k32.CloseHandle.assert_called_once_with(999)


# ---------------------------------------------------------------------------
# B21-11: WindowSwitcherOwnerRootAndHwndValidity
# ---------------------------------------------------------------------------


def test_b21_11_window_switcher_resolves_owner_root_and_guards_switch(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Tracked(QObject):
        changed = pyqtSignal()

        def __init__(self) -> None:
            super().__init__()
            self.windows: dict[int, dict[str, Any]] = {}

    tracked = _Tracked()

    def get_tracked(_cls: type[OpenWindows]) -> _Tracked:
        return tracked

    def no_windows() -> list[int]:
        return []

    def resolve_owned(hwnd: int) -> tuple[int, int]:
        return (500, 502) if hwnd == 502 else (hwnd, hwnd)

    def root_is_500(base: int) -> bool:
        return base == 500

    monkeypatch.setattr(OpenWindows, "instance", classmethod(get_tracked))
    monkeypatch.setattr(switcher_mod, "enum_windows", no_windows)
    monkeypatch.setattr(switcher_mod, "resolve_base_and_focus", resolve_owned)
    monkeypatch.setattr(switcher_mod, "is_owner_root_active", root_is_500)

    wl = WindowList()
    try:
        assert wl.inFront(502) is True
        assert wl.inFront(600) is False

        # Rapid switchTo(A) then switchTo(B) cancels A before first timer fires
        alive = {701, 702}
        shown: list[int] = []
        fg: list[int] = []

        def is_alive(hwnd: int) -> bool:
            return hwnd in alive

        def not_iconic(_hwnd: int) -> bool:
            return False

        monkeypatch.setattr(switcher_mod, "IsWindow", is_alive)
        monkeypatch.setattr(switcher_mod, "IsIconic", not_iconic)
        monkeypatch.setattr(switcher_mod, "show_window", shown.append)
        monkeypatch.setattr(switcher_mod, "set_foreground", fg.append)

        wl.switchTo(701)
        wl.switchTo(702)
        wait(30)
        assert shown == [702]
        assert fg == [702, 702]

        # Window closing between switchTo and timer tick is skipped
        shown.clear()
        fg.clear()
        wl.switchTo(701)
        alive.discard(701)
        wait(30)
        assert shown == []
        assert fg == []

        # Window closing between _switch and nested _refocus tick skips second set_foreground
        alive.add(703)
        shown.clear()
        fg.clear()
        switcher_mod._switch(703)
        assert fg == [703]
        alive.discard(703)
        wait(30)
        assert fg == [703]
    finally:
        sip.delete(wl)


# ---------------------------------------------------------------------------
# B21-12: LanguageTargetExcludesYasbAndHandlesUipi
# ---------------------------------------------------------------------------


def test_b21_12_language_excludes_yasb_handles_zero_fg_and_uipi_failure(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    en = 0x04090409
    de = 0x04070407

    class _FakeUser32:
        def __init__(self) -> None:
            self.fg = 0
            self.pid = os.getpid()
            self.post_ok = 1
            self.get_kbd_calls: list[int] = []
            self.focused: list[int] = []
            self.posted: list[tuple[int, int, int]] = []

        def GetForegroundWindow(self) -> int:
            return self.fg

        def GetWindowThreadProcessId(self, hwnd: int, pid_ptr: Any) -> int:
            pid_ptr._obj.value = self.pid
            return 77

        def GetKeyboardLayout(self, tid: int) -> int:
            self.get_kbd_calls.append(tid)
            return en

        def IsWindow(self, hwnd: int) -> bool:
            return hwnd in (100, 200)

        def GetClassNameW(self, hwnd: int, buf: Any, _size: int) -> int:
            buf.value = "Notepad"
            return 7

        def SetForegroundWindow(self, hwnd: int) -> bool:
            self.focused.append(hwnd)
            return True

        def PostMessageW(self, hwnd: int, msg: int, _wparam: int, lparam: int) -> int:
            self.posted.append((hwnd, msg, lparam))
            return self.post_ok

        def ActivateKeyboardLayout(self, _hkl: Any, _flags: int) -> int:
            return 0

        def LoadKeyboardLayoutW(self, _klid: str, _flags: int) -> int:
            return 0

    fake_u32 = _FakeUser32()
    monkeypatch.setattr(kbd_mod, "user32", fake_u32)
    monkeypatch.setattr(kbd_mod, "installed_layouts", lambda: [en, de])
    monkeypatch.setattr(kbd_mod, "caps_lock_on", lambda: False)
    monkeypatch.setattr(kbd_mod, "layout_text", {"00000409": "US", "00000407": "German"}.get)

    # GetForegroundWindow == 0 returns (0, 0) without querying GetKeyboardLayout(0)
    fake_u32.fg = 0
    assert kbd_mod.foreground_layout() == (0, 0)
    assert fake_u32.get_kbd_calls == []

    # YASB's own HWND returns (0, 0) rather than (yasb_hwnd, 0)
    fake_u32.fg = 200
    fake_u32.pid = os.getpid()
    assert kbd_mod.foreground_layout() == (0, 0)

    # Real external window returns (100, en)
    fake_u32.fg = 100
    fake_u32.pid = os.getpid() + 100
    assert kbd_mod.foreground_layout() == (100, en)

    kbd = KeyboardLanguage()
    try:
        kbd.rememberWindow()
        assert kbd._target_window == 100

        # YASB popup gains focus -> rememberWindow() must NOT overwrite _target_window with 0 or YASB HWND
        fake_u32.fg = 200
        fake_u32.pid = os.getpid()
        kbd.rememberWindow()
        assert kbd._target_window == 100

        # UIPI rejection (PostMessageW returns 0) must NOT falsely update displayed layout to German
        fake_u32.post_ok = 0
        kbd.activate(f"{de:x}")
        assert fake_u32.posted == [(100, WM_INPUTLANGCHANGEREQUEST, de)]
        assert kbd._hkl == en

        # Succeeding PostMessageW updates layout
        fake_u32.post_ok = 1
        kbd.activate(f"{de:x}")
        assert kbd._hkl == de
    finally:
        sip.delete(kbd)


# ---------------------------------------------------------------------------
# B21-13: KomorebiFeedBoundedRestartAndCloseCheck
# ---------------------------------------------------------------------------


def test_b21_13_komorebi_feed_bounds_unexpected_restarts_and_logs_close_timeout(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    made: list[Any] = []
    wait_result = {"value": False}

    class _FakeListener(QObject):
        state_changed = pyqtSignal(object)
        finished = pyqtSignal()

        def __init__(self) -> None:
            super().__init__()
            self.started = False
            self.stopped = False
            made.append(self)

        def start(self) -> None:
            self.started = True

        def stop(self) -> None:
            self.stopped = True

        def wait(self, _timeout: int = 0) -> bool:
            return wait_result["value"]

    def fixed_monitor(_name: str) -> int:
        return 101

    monkeypatch.setattr(komo_ws_mod, "_feed", None)
    monkeypatch.setattr(komo_ws_mod, "KomorebiEventListener", _FakeListener)
    monkeypatch.setattr(komo_ws_mod, "screen_monitor", fixed_monitor)
    monkeypatch.setattr(komo_ws_mod, "_MAX_LISTENER_RESTARTS", 2)
    monkeypatch.setattr(komo_ws_mod, "_RESTART_BACKOFF_BASE_MS", 50)

    model = KomorebiWorkspacesModel()
    feed = komo_ws_mod.workspace_feed()
    try:
        assert len(made) == 1

        # Unexpected exit #1 -> schedules backoff timer instead of tight synchronous spawn
        made[0].finished.emit()
        assert len(made) == 1
        assert feed._restart_timer.isActive() is True
        assert feed._restart_timer.interval() == 50

        # Manually fire timer -> attempt 1 spawns listener #2
        feed._restart_timer.stop()
        feed._start()
        assert len(made) == 2

        # Unexpected exit #2 -> backoff doubles (100ms)
        made[1].finished.emit()
        assert feed._restart_timer.isActive() is True
        assert feed._restart_timer.interval() == 100
        feed._restart_timer.stop()
        feed._start()
        assert len(made) == 3

        # Unexpected exit #3 exceeds _MAX_LISTENER_RESTARTS=2 -> stops restarting
        made[2].finished.emit()
        assert feed._restart_timer.isActive() is False
        assert len(made) == 3

        # Simulate hung listener on close(): wait(2000) returns False -> warning logged & signals disconnected
        feed._restart_attempts = 0
        feed._start()
        assert len(made) == 4
        with caplog.at_level("WARNING", logger="komorebi_workspaces"):
            feed.close()
        assert "did not stop within 2000ms" in caplog.text
        # Late emissions from hung thread must not mutate closed feed
        made[3].state_changed.emit({"monitors": {"elements": []}})
        made[3].finished.emit()
        assert feed.state is None
        assert len(made) == 4
    finally:
        sip.delete(model)


# ---------------------------------------------------------------------------
# B21-14: KomorebiNegativeIndexNeverCorruptsSharedState
# ---------------------------------------------------------------------------


def test_b21_14_komorebi_client_rejects_negative_index_preserves_state_and_catches_oserror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = KomorebiClient()
    ws0: dict[str, Any] = {"name": "One"}
    ws1: dict[str, Any] = {"name": "Two"}
    workspaces_node: dict[str, Any] = {"elements": [ws0, ws1], "focused": -1}
    screen: dict[str, Any] = {"id": 1, "workspaces": workspaces_node}

    assert client.get_workspace_by_index(screen, -1) is None
    assert client.get_focused_workspace(screen) is None
    # Shared dicts must NOT be mutated in-place
    assert "index" not in ws0
    assert "index" not in ws1

    # Valid focused index returns indexed copy without mutating shared ws1
    workspaces_node["focused"] = 1
    focused = client.get_focused_workspace(screen)
    assert focused is not None and focused["name"] == "Two" and focused["index"] == 1
    assert "index" not in ws1

    # OSError (e.g. PermissionError) handled cleanly by query_state and wait_until_subscribed_to_pipe
    def raise_perm(*_a: Any, **_k: Any) -> Any:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(komo_client_mod.subprocess, "check_output", raise_perm)
    monkeypatch.setattr(komo_client_mod.subprocess, "run", raise_perm)
    assert client.query_state() is None
    stderr, proc = client.wait_until_subscribed_to_pipe("yasb-test")
    assert proc.returncode == 1
    assert b"Access is denied" in stderr


# ---------------------------------------------------------------------------
# B21-15: GraphicsMemoryReleaseScopedToWindowAndIdempotent
# ---------------------------------------------------------------------------


def test_b21_15_graphics_memory_cancels_on_rebind_and_is_idempotent(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    def noop_redraw(_item: Any) -> None:
        return None

    monkeypatch.setattr(gm_mod, "_redraw_shapes", noop_redraw)

    class _FakeQuickWindow(QObject):
        visibleChanged = pyqtSignal(bool)

        def __init__(self, visible: bool = False) -> None:
            super().__init__()
            self._visible = visible
            self.releases = 0

        def isVisible(self) -> bool:
            return self._visible

        def setPersistentGraphics(self, _v: bool) -> None:
            pass

        def setPersistentSceneGraph(self, _v: bool) -> None:
            pass

        def releaseResources(self) -> None:
            self.releases += 1

        def contentItem(self) -> None:
            return None

    gm = GraphicsMemory()
    w1 = _FakeQuickWindow(visible=False)
    w2 = _FakeQuickWindow(visible=False)
    wm1 = gm_mod.WindowMemory(w1, gm)  # type: ignore[arg-type]
    wm2 = gm_mod.WindowMemory(w2, gm)  # type: ignore[arg-type]
    gm._windows[w1] = wm1  # type: ignore[index]
    gm._windows[w2] = wm2  # type: ignore[index]
    try:
        # W1 hides -> arms member timer, then wm1.stop() cancels pending release before tick fires
        w1.visibleChanged.emit(False)
        assert wm1._release_timer.isActive() is True
        wm1.stop()
        assert wm1._release_timer.isActive() is False
        wait(20)
        assert w1.releases == 0
        assert wm1._released is False

        # Rapid hide -> show -> hide executes releaseResources() exactly once
        w2.visibleChanged.emit(False)
        w2.visibleChanged.emit(True)
        w2.visibleChanged.emit(False)
        wait(20)
        assert w2.releases == 1
        assert wm2._released is True

        # Second _release() while already released is a no-op
        wm2._release()
        assert w2.releases == 1

        # GraphicsMemory.stop() cancels pending timers, disconnects, unhooks, and clears tracked windows
        w2.visibleChanged.emit(True)
        w2.visibleChanged.emit(False)
        assert wm2._release_timer.isActive() is True
        gm.stop()
        assert wm2._release_timer.isActive() is False
        assert gm._hook == 0
        assert gm._windows == {}
        wait(20)
        assert w2.releases == 1
    finally:
        gm.stop()
        sip.delete(gm)


# ---------------------------------------------------------------------------
# B21-16: SingleRegisterAtMostOneDelivery
# ---------------------------------------------------------------------------


def test_b21_16_event_service_deduplicates_signals_and_moves_to_main_thread(qapp: QGuiApplication) -> None:
    bus = EventService.__wrapped__()

    class _Receiver(QObject):
        sig = pyqtSignal(str)

    class _DeletedSignalStub:
        def __eq__(self, _other: object) -> bool:
            raise RuntimeError("wrapped C/C++ object has been deleted")

    r1, r2 = _Receiver(), _Receiver()
    received: list[tuple[str, str]] = []

    def on_r1(value: str) -> None:
        received.append(("r1", value))

    def on_r2(value: str) -> None:
        received.append(("r2", value))

    r1.sig.connect(on_r1)
    r2.sig.connect(on_r2)

    # Register r1 twice -> must deliver once per emit
    bus.register_event("dup_ev", r1.sig)
    bus.register_event("dup_ev", r1.sig)
    # Stale deleted signal raising RuntimeError on equality is pruned safely when r2 registers
    bus._registered_event_signals["dup_ev"].append(_DeletedSignalStub())  # type: ignore[arg-type]
    bus.register_event("dup_ev", r2.sig)
    bus.register_event("dup_ev", r2.sig)

    assert len(bus._registered_event_signals["dup_ev"]) == 2
    bus.emit_event("dup_ev", "ping")
    assert received == [("r1", "ping"), ("r2", "ping")]

    # Constructing EventService on a worker thread migrates its QObject affinity to the Qt main thread
    created_thread: list[QThread | None] = []

    def create_on_worker() -> None:
        worker_bus = EventService.__wrapped__()
        created_thread.append(worker_bus.thread())

    t = threading.Thread(target=create_on_worker)
    t.start()
    t.join(timeout=2.0)
    app = QCoreApplication.instance()
    assert app is not None
    assert created_thread == [app.thread()]
