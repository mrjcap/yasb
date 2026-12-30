"""Regression tests for taskbar pin/ghost UWP handling, active window ordering, and GlazeWM natural sort."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PyQt6.QtGui import QGuiApplication

from core.services.active_window import tracker as tracker_mod
from core.services.active_window.tracker import ActiveWindowTracker
from core.services.glazewm.workspaces import natural_sort_key
from core.services.taskbar import application_window as app_win_mod
from core.services.taskbar import pin_manager as pin_mod
from core.services.taskbar import window_manager as wm_mod
from core.services.taskbar.pin_context import WindowContext
from core.services.taskbar.pin_manager import PinManager
from core.services.taskbar.shortcut_resolver import normalized_targets
from core.utils.win32.constants import HSHELL_WINDOWACTIVATED, MONITOR_DEFAULTTONEAREST
from core.utils.win32.shell_hook import shell_event


def test_host_exe_launch_and_scoop(monkeypatch: pytest.MonkeyPatch) -> None:
    assert PinManager._is_host_executable(r"C:\Windows\System32\ApplicationFrameHost.exe") is True  # pyright: ignore[reportPrivateUsage]

    targets = normalized_targets(r"C:\scoop\apps\ripgrep\14.1.1\rg.exe")
    assert len(targets) == 2 and targets[1].endswith(r"\scoop\apps\ripgrep\current\rg.exe")

    ctx = WindowContext(
        hwnd=1,
        exe_path=r"C:\scoop\apps\ripgrep\14.1.1\rg.exe",
        aumid=None,
        base_pid=100,
        process_name="rg.exe",
        window_title="rg",
        is_explorer=False,
    )

    def never_exists(_p: object) -> bool:
        return False

    monkeypatch.setattr(pin_mod.os.path, "exists", never_exists)
    assert PinManager._unique_id(ctx) == r"path:C:\scoop\apps\ripgrep\14.1.1\rg.exe"  # pyright: ignore[reportPrivateUsage]

    captured: dict[str, Any] = {}

    def fake_popen(cmd: list[str], **kw: Any) -> object:
        captured.update(cmd=cmd, **kw)
        return object()

    def always_exists(_p: object) -> bool:
        return True

    monkeypatch.setattr(pin_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(pin_mod.os.path, "exists", always_exists)
    PinManager._launch_exe(r"C:\Windows\System32\cmd.exe")  # pyright: ignore[reportPrivateUsage]
    assert captured["creationflags"] == (subprocess.CREATE_NEW_CONSOLE | subprocess.CREATE_NEW_PROCESS_GROUP)
    assert "stdout" not in captured and "stderr" not in captured


def test_evict_ghost_uwp_on_cloak_and_update(monkeypatch: pytest.MonkeyPatch) -> None:
    removed: list[int] = []
    mgr = wm_mod.TaskbarWindowManager.__new__(wm_mod.TaskbarWindowManager)
    mgr.keep_cloaked_tasks = False

    def fake_remove(hwnd: int) -> None:
        removed.append(hwnd)

    def fake_emit(*_args: object) -> None:
        pass

    mgr._remove_window = fake_remove  # pyright: ignore[reportPrivateUsage]
    mgr.window_updated = cast(Any, SimpleNamespace(emit=fake_emit))

    ghost = SimpleNamespace(
        hwnd=42,
        class_name="ApplicationFrameWindow",
        process_name="ApplicationFrameHost.exe",
        update=lambda: None,
        as_dict=lambda: {"hwnd": 42},
        is_taskbar_window=lambda: False,
        is_cloaked=lambda: True,
        _is_ghost_uwp_app=lambda: True,
    )
    mgr._windows = cast(Any, {42: ghost})  # pyright: ignore[reportPrivateUsage]

    def always_window(_h: int) -> bool:
        return True

    monkeypatch.setattr(wm_mod, "IsWindow", always_window)

    mgr._on_window_cloaked(42)  # pyright: ignore[reportPrivateUsage]
    mgr._update_window(42)  # pyright: ignore[reportPrivateUsage]
    assert removed == [42, 42]


def test_monitor_from_window_nearest(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[int, int]] = []

    def fake_mfw(h: int, f: int = 0) -> int:
        seen.append((h, f))
        return 99

    monkeypatch.setattr(app_win_mod, "MonitorFromWindow", fake_mfw)
    win = app_win_mod.ApplicationWindow.__new__(app_win_mod.ApplicationWindow)
    win.hwnd = 77
    win.title = "Offscreen"
    win.class_name = "App"
    win.is_active = False
    win.is_flashing = False
    win.process_name = "app.exe"
    win.process_pid = 123
    win.process_path = ""
    win.is_cloaked = lambda: False
    win.can_minimize = lambda: True

    assert win.as_dict()["monitor_handle"] == 99
    assert seen == [(77, MONITOR_DEFAULTTONEAREST)]


def test_active_window_zero_hwnd_and_ignore_order(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    windows: dict[int, dict[str, Any]] = {
        1: {
            "hwnd": 1,
            "title": "Notes",
            "class_name": "App",
            "process": {"name": "notes.exe", "pid": 1001, "path": ""},
            "monitor_hwnd": 1,
            "monitor_info": {"device": "MON1"},
            "rect": {},
        },
        2: {
            "hwnd": 2,
            "title": "Overlay",
            "class_name": "App",
            "process": {"name": "skip.exe", "pid": 1002, "path": ""},
            "monitor_hwnd": 2,
            "monitor_info": {"device": "MON2"},
            "rect": {},
        },
    }
    fg_state = {"fg": 1}

    def get_fg() -> int:
        return fg_state["fg"]

    def get_info(h: int) -> dict[str, Any] | None:
        return windows.get(h)

    def get_app(_p: int) -> str:
        return "App"

    def get_mon(_n: str) -> int:
        return 1

    monkeypatch.setattr(tracker_mod, "GetForegroundWindow", get_fg)
    monkeypatch.setattr(tracker_mod, "get_hwnd_info", get_info)
    monkeypatch.setattr(tracker_mod, "get_app_name_from_pid", get_app)
    monkeypatch.setattr(tracker_mod, "screen_monitor", get_mon)

    aw = ActiveWindowTracker()
    aw.setProperty("screenName", "MON1")
    aw.setProperty("monitorExclusive", True)
    aw.setProperty("ignoreProcesses", ["skip.exe"])

    shell_event(HSHELL_WINDOWACTIVATED).emit(1)
    assert aw.property("text") == "Notes"

    fg_state["fg"] = 2
    shell_event(HSHELL_WINDOWACTIVATED).emit(2)
    assert aw.property("text") == "Notes"

    fg_state["fg"] = 0
    shell_event(HSHELL_WINDOWACTIVATED).emit(0)
    assert aw.property("hasWindow") is False


def test_natural_sort_key_handles_superscript() -> None:
    assert natural_sort_key("ws²") == ["ws²"]
    assert sorted(["ws10", "ws2", "ws²"], key=natural_sort_key) == ["ws2", "ws10", "ws²"]
