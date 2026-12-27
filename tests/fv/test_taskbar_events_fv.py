# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

"""Formal verification regression tests for taskbar-desktops-and-events (TDE-001)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from PyQt6.QtGui import QGuiApplication

from core.events.win32 import WinEvent
from core.services.taskbar import window_manager as tb_mod
from tests.support.qt import wait


def _fake_app_window(hwnd: int) -> MagicMock:
    win = MagicMock()
    win.hwnd = hwnd
    win.class_name = "Notepad"
    win.process_name = "notepad.exe"
    win.is_active = False
    win.is_flashing = False
    win.is_taskbar_window.return_value = True
    win.is_cloaked.return_value = False
    win.as_dict.return_value = {
        "hwnd": hwnd,
        "title": f"Win {hwnd}",
        "class_name": "Notepad",
        "is_active": False,
        "is_flashing": False,
        "is_cloaked": False,
        "monitor_handle": 1,
        "process_name": "notepad.exe",
        "process_pid": 1000 + hwnd,
        "process_path": "C:\\Windows\\notepad.exe",
        "can_minimize": True,
    }
    return win


def test_tde001_remove_window_cancels_pending_uncloak_timer(qapp: QGuiApplication) -> None:
    """Matches TDE-001-trace.txt: Uncloak -> Remove -> timer must NOT re-add removed window."""
    added: list[int] = []
    with patch.object(tb_mod, "ole32", MagicMock()):
        mgr = tb_mod.TaskbarWindowManager()
        mgr._initialized = True
        mgr.keep_cloaked_tasks = False
        old_win = _fake_app_window(42)
        mgr._windows[42] = old_win
        try:
            with patch.object(mgr, "_add_window", side_effect=lambda h, **_k: added.append(h)):
                mgr._on_win_event(42, WinEvent.EventObjectUncloaked)
                assert 42 in mgr._pending_cloak_events

                mgr._remove_window(42)
                assert 42 not in mgr._windows
                assert 42 not in mgr._pending_cloak_events

                wait(150)
                assert added == []
        finally:
            mgr.stop()


def test_tde001_remove_window_cancels_pending_cloak_before_handle_reuse(qapp: QGuiApplication) -> None:
    """Cloak -> Destroy/Remove -> Reopen recycled hwnd -> stale cloak timer must NOT evict new window."""
    removed: list[int] = []
    with patch.object(tb_mod, "ole32", MagicMock()):
        mgr = tb_mod.TaskbarWindowManager()
        mgr._initialized = True
        mgr.keep_cloaked_tasks = False
        mgr._windows[77] = _fake_app_window(77)
        mgr.window_removed.connect(lambda h, _d: removed.append(h))
        try:
            mgr._on_win_event(77, WinEvent.EventObjectCloaked)
            assert 77 in mgr._pending_cloak_events

            # First window lifecycle destroyed, cancelling pending cloak timer
            mgr._on_window_destroyed(77)
            assert removed == [77]
            assert 77 not in mgr._pending_cloak_events

            # OS recycles HWND 77 to a brand-new live uncloaked window
            new_win = _fake_app_window(77)
            mgr._windows[77] = new_win

            wait(120)
            assert mgr._windows.get(77) is new_win
            assert removed == [77]
        finally:
            mgr.stop()


def test_tde001_remove_window_and_rescan_cancel_pending_updates_and_orphans(qapp: QGuiApplication) -> None:
    """Pending debounce updates and orphaned timers are cleared on remove, destroy, replace, hide, and rescan."""
    updated: list[int] = []
    with patch.object(tb_mod, "ole32", MagicMock()):
        mgr = tb_mod.TaskbarWindowManager()
        mgr._initialized = True
        mgr._windows[10] = _fake_app_window(10)
        try:
            with patch.object(mgr, "_update_window", side_effect=updated.append):
                mgr._debounce_update(10, delay=40)
                assert 10 in mgr._pending_updates
                mgr._remove_window(10)
                assert 10 not in mgr._pending_updates

                # Orphan timers for untracked handles are also cleared by destroy/replace/hide
                mgr._debounce_update(20, delay=40)
                mgr._on_window_destroyed(20)
                assert 20 not in mgr._pending_updates

                mgr._debounce_update(21, delay=40)
                mgr._on_window_replaced(21)
                assert 21 not in mgr._pending_updates

                mgr._on_win_event(22, WinEvent.EventObjectCloaked)
                mgr._on_window_hide(22)
                assert 22 not in mgr._pending_cloak_events

                # rescan_windows() clears all pending timers before re-enumerating
                mgr._debounce_update(30, delay=40)
                mgr._on_win_event(31, WinEvent.EventObjectUncloaked)
                with patch.object(mgr, "_enumerate_existing_windows"):
                    mgr.rescan_windows()
                assert mgr._pending_updates == {}
                assert mgr._pending_cloak_events == {}

                wait(150)
                assert updated == []
        finally:
            mgr.stop()
