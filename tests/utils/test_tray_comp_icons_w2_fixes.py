# pyright: reportPrivateUsage=false

from __future__ import annotations

import ctypes
import gc
import io
import json
import logging
import signal
import sys
import tempfile
import threading
import time
import urllib.request
import weakref
from collections.abc import Callable
from ctypes import COMError
from http.client import HTTPMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PIL import Image
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, QEventLoop, QObject, QRect, QTimer
from PyQt6.QtGui import QColor, QGuiApplication, QImage, QWindow
from PyQt6.QtQml import QQmlEngine
from winrt.windows.foundation import AsyncStatus

from core.app import application as app_mod
from core.app import controller as ctrl_mod
from core.app import log as log_mod
from core.app import tray as tray_mod
from core.app.update import service as update_service_mod
from core.app.windows import about as about_mod
from core.app.windows import alert_dialog as alert_mod
from core.app.windows import toast as toast_mod
from core.utils import feed as feed_mod
from core.utils import shell_utils as shell_mod
from core.utils import worker as worker_mod
from core.utils.icons import service as icon_service_mod
from core.utils.icons import web_icon as web_icon_mod
from core.utils.icons.sources import FileIcon, IconSource, ProcessIcon, WindowIcon
from core.utils.win32 import composition as comp_mod
from core.utils.win32 import window_frame as frame_mod
from core.utils.win32 import window_messages as winmsg_mod
from core.utils.win32 import window_place as place_mod
from core.utils.win32.bindings.kernel32 import ProcessEntry
from core.utils.win32.constants import (
    E_INVALIDARG,
    SIZE_MAXIMIZED,
    SW_MAXIMIZE,
    TPM_NONOTIFY,
    TPM_RETURNCMD,
    WM_NULL,
    WM_SIZE,
)
from core.utils.win32.structs import MONITORINFOEXW, RECT, WINDOWPLACEMENT
from tests.support.qt import wait


def _const[T](value: T) -> Callable[..., T]:
    def _fn(*_args: object, **_kwargs: object) -> T:
        return value

    return _fn


def _raise(exc: BaseException) -> Callable[..., Any]:
    def _fn(*_args: object, **_kwargs: object) -> Any:
        raise exc

    return _fn


def _wait_until(predicate: Callable[[], object], timeout_ms: int = 3000) -> bool:
    steps = max(1, timeout_ms // 10)
    for _ in range(steps):
        if predicate():
            return True
        wait(10)
    return bool(predicate())


def _solid_qimage(color: tuple[int, int, int, int], size: int = 16) -> QImage:
    img = QImage(size, size, QImage.Format.Format_RGBA8888)
    img.fill(QColor(*color))
    return img


# --- TCI-1: Tray menu non-reentrancy, null-menu check, post-close guard, exit dismissal ---


def test_tci_1_tray_menu_blocks_reentry_null_menu_and_post_close_action(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tray_mod, "shell32", SimpleNamespace(Shell_NotifyIconW=_const(True)))
    monkeypatch.setattr(tray_mod, "register_activator", _const(None))
    monkeypatch.setattr(tray_mod, "revoke_activator", _const(None))
    monkeypatch.setattr(tray_mod, "FlushMenuThemes", _const(None))
    monkeypatch.setattr(tray_mod, "SetForegroundWindow", _const(True))
    monkeypatch.setattr(tray_mod, "GetCursorPos", _const((0, 0)))

    tray = tray_mod.SystemTrayManager(cast(Any, SimpleNamespace(engine=None)))
    try:
        # 1) CreatePopupMenu() == 0 returns cleanly without calling TrackPopupMenu
        track_calls: list[int] = []

        def record_track(*_args: object) -> int:
            track_calls.append(1)
            return 0

        monkeypatch.setattr(tray_mod, "CreatePopupMenu", _const(0))
        monkeypatch.setattr(tray_mod, "TrackPopupMenu", record_track)
        tray._show_context_menu()
        assert track_calls == []

        # 2) Re-entry during modal TrackPopupMenu is blocked; close() cancels menu and blocks chosen action
        sent_messages: list[tuple[int, int]] = []
        posted_messages: list[tuple[int, int]] = []
        shell_opens: list[object] = []

        def record_send(hwnd: int, msg: int, _w: int, _l: int) -> int:
            sent_messages.append((hwnd, msg))
            return 0

        def record_post(hwnd: int, msg: int, _w: int, _l: int) -> int:
            posted_messages.append((hwnd, msg))
            return 1

        def record_shell_open(*args: object, **kwargs: object) -> None:
            shell_opens.append((args, kwargs))

        monkeypatch.setattr(tray_mod, "CreatePopupMenu", _const(999))
        monkeypatch.setattr(tray_mod, "AppendMenu", _const(True))
        monkeypatch.setattr(tray_mod, "DestroyMenu", _const(True))
        monkeypatch.setattr(tray_mod, "SendMessage", record_send)
        monkeypatch.setattr(tray_mod, "PostMessage", record_post)
        monkeypatch.setattr(tray_mod, "shell_open", record_shell_open)

        def modal_track(*_args: object) -> int:
            track_calls.append(1)
            # Second right-click while menu is already open must be ignored
            tray._show_context_menu()
            # Closing while TrackPopupMenu is active must send WM_CANCELMODE and invalidate action
            tray.close()
            return 1

        monkeypatch.setattr(tray_mod, "TrackPopupMenu", modal_track)
        orig_hwnd = tray._hwnd
        tray._show_context_menu()

        assert len(track_calls) == 1
        assert (orig_hwnd, tray_mod._CANCEL_MODE_MESSAGE) in sent_messages
        assert posted_messages == []
        assert shell_opens == []
        assert tray._menu_open is False
    finally:
        tray.close()


def test_tci_1_yasb_application_exit_and_quit_dismiss_open_tray_menu(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    dismissed: list[str] = []
    super_calls: list[tuple[str, int]] = []

    app = app_mod.YASBApplication.__new__(app_mod.YASBApplication)
    app._tray = cast(Any, SimpleNamespace(dismiss_menu=lambda: dismissed.append("dismiss")))

    def fake_exit(code: int = 0) -> None:
        super_calls.append(("exit", code))

    def fake_quit() -> None:
        super_calls.append(("quit", 0))

    monkeypatch.setattr(app_mod.QGuiApplication, "exit", staticmethod(fake_exit))
    monkeypatch.setattr(app_mod.QGuiApplication, "quit", staticmethod(fake_quit))

    app.exit(7)
    app.quit()

    assert dismissed == ["dismiss", "dismiss"]
    assert super_calls == [("exit", 7), ("quit", 0)]


# --- TCI-2: Tray callback cleanup, post-close HICON/UAF guards, __init__ rollback, TaskbarCreated != 0 ---


def test_tci_2_closed_tray_unregisters_callbacks_and_blocks_late_badge_and_engine_uaf(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tray_mod, "shell32", SimpleNamespace(Shell_NotifyIconW=_const(True)))
    monkeypatch.setattr(tray_mod, "register_activator", _const(None))
    monkeypatch.setattr(tray_mod, "revoke_activator", _const(None))
    monkeypatch.setattr(update_service_mod, "_update_callbacks", [])
    monkeypatch.setattr(toast_mod, "_actions", {})

    show_update_calls: list[object] = []

    def record_show_update(*args: object) -> None:
        show_update_calls.append(args)

    monkeypatch.setattr(tray_mod, "show_update", record_show_update)

    engine = QQmlEngine()
    release = update_service_mod.ReleaseInfo("2.0.0", "notes", "https://example.test/a.msi", "a.msi", 10, "x64")
    tray = tray_mod.SystemTrayManager(cast(Any, SimpleNamespace(engine=engine)))
    try:
        assert len(update_service_mod._update_callbacks) == 1
        assert update_service_mod.UPDATE_TOAST_ACTION in toast_mod._actions

        # Even while open, deleted engine must block show_update
        sip.delete(engine)
        tray._open_update_dialog(release)
        assert show_update_calls == []

        tray.close()
        assert update_service_mod._update_callbacks == []
        assert update_service_mod.UPDATE_TOAST_ACTION not in toast_mod._actions
        assert tray._icon == 0
        assert tray._hwnd == 0

        # Late queued update/toast callbacks after close must NOT allocate HICON or call show_update
        icon_allocs: list[bool] = []

        def fake_app_icon(badge: bool = False) -> int:
            icon_allocs.append(badge)
            return 12345

        monkeypatch.setattr(tray_mod, "_app_icon", fake_app_icon)
        tray._set_update_badge(release)
        tray._open_checked(release)
        tray._open_update_from_toast()
        assert icon_allocs == []
        assert tray._icon == 0
        assert show_update_calls == []
    finally:
        tray.close()


def test_tci_2_tray_init_rolls_back_on_failure_and_ignores_zero_taskbar_created(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    destroyed_hwnds: list[int] = []
    destroyed_icons: list[int] = []

    def record_destroy_window(hwnd: int) -> int:
        destroyed_hwnds.append(hwnd)
        return 1

    def record_destroy_icon(icon: int) -> bool:
        destroyed_icons.append(icon)
        return True

    monkeypatch.setattr(tray_mod, "CreateWindowEx", _const(77777))
    monkeypatch.setattr(tray_mod, "_app_icon", _const(88888))
    monkeypatch.setattr(tray_mod, "DestroyWindow", record_destroy_window)
    monkeypatch.setattr(tray_mod, "DestroyIcon", record_destroy_icon)
    monkeypatch.setattr(tray_mod, "revoke_activator", _const(None))
    monkeypatch.setattr(tray_mod, "register_activator", _raise(RuntimeError("activator boom")))

    with pytest.raises(RuntimeError, match="activator boom"):
        tray_mod.SystemTrayManager(cast(Any, SimpleNamespace(engine=None)))

    assert 77777 not in tray_mod._trays
    assert destroyed_hwnds == [77777]
    assert destroyed_icons == [88888]

    # RegisterWindowMessage returning 0 must NOT match WM_NULL (0)
    notify_calls: list[int] = []

    def record_notify(action: int, _data: object) -> bool:
        notify_calls.append(action)
        return True

    monkeypatch.setattr(tray_mod, "RegisterWindowMessage", _const(0))
    monkeypatch.setattr(tray_mod, "register_activator", _const(None))
    monkeypatch.setattr(tray_mod, "shell32", SimpleNamespace(Shell_NotifyIconW=record_notify))
    tray = tray_mod.SystemTrayManager(cast(Any, SimpleNamespace(engine=None)))
    try:
        tray.show()
        notify_calls.clear()
        tray.handle_message(WM_NULL, 0)
        assert notify_calls == []
    finally:
        tray.close()


# --- TCI-3: AlertDialog cancellation before comp_wait, off-GUI dispatch, single aboutToQuit hook, hidden/deleted close ---


def test_tci_3_pending_alert_cancelled_before_comp_wait_and_off_thread_dispatch_works(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(alert_mod, "user32", SimpleNamespace(MessageBeep=_const(None)))
    monkeypatch.setattr(alert_mod, "enable_mica", _const(False))
    monkeypatch.setattr(ctrl_mod, "_shutting_down", False)

    # 1) Pending alert queued right before close_alerts() is cancelled even when ExcludeUserInputEvents loop pumps
    closed_cb: list[bool] = []
    alert_mod.show_alert("Late Alert", "Should not appear", "", lambda: closed_cb.append(True))
    alert_mod.close_alerts()

    loop = QEventLoop()
    QTimer.singleShot(30, loop.quit)
    loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)

    assert alert_mod._alerts == {}
    assert closed_cb == [True]

    # 2) Off-GUI thread show_alert marshals cleanly onto GUI thread and delivers on_closed
    gui_tid = threading.get_ident()
    show_threads: list[int] = []
    bg_closed: list[bool] = []
    real_show = alert_mod._show

    def spy_show(*args: Any, **kwargs: Any) -> None:
        show_threads.append(threading.get_ident())
        real_show(*args, **kwargs)

    monkeypatch.setattr(alert_mod, "_show", spy_show)
    monkeypatch.setattr(alert_mod.QQmlComponent, "createWithInitialProperties", _const(None))

    t = threading.Thread(
        target=lambda: alert_mod.show_alert("BG Alert", "from worker", "", lambda: bg_closed.append(True))
    )
    t.start()
    t.join(timeout=3.0)

    assert _wait_until(lambda: bg_closed == [True])
    assert show_threads == [gui_tid]

    # 3) Repeated alert cycles do NOT add duplicate aboutToQuit connections
    receivers_before = qapp.receivers(qapp.aboutToQuit)
    for idx in range(3):
        done: list[bool] = []

        def mark_done(target: list[bool] = done) -> None:
            target.append(True)

        alert_mod.show_alert(f"Cycle {idx}", "msg", "", mark_done)
        assert _wait_until(lambda: done == [True])
    assert qapp.receivers(qapp.aboutToQuit) == receivers_before

    # 4) close_alerts() cleans up hidden dialogs (where close() emits no visibleChanged) and deleted dialogs
    hidden_win = QWindow()
    hidden_engine = QQmlEngine()
    deleted_win = QWindow()
    deleted_engine = QQmlEngine()
    hidden_cb: list[bool] = []
    deleted_cb: list[bool] = []
    alert_mod._alerts[hidden_win] = hidden_engine
    alert_mod._on_closed_callbacks[hidden_win] = lambda: hidden_cb.append(True)
    alert_mod._alerts[deleted_win] = deleted_engine
    alert_mod._on_closed_callbacks[deleted_win] = lambda: deleted_cb.append(True)
    sip.delete(deleted_win)

    alert_mod.close_alerts()
    assert alert_mod._alerts == {}
    assert alert_mod._on_closed_callbacks == {}
    assert hidden_cb == [True]
    assert deleted_cb == [True]
    assert sip.isdeleted(hidden_engine)
    assert sip.isdeleted(deleted_engine)


# --- TCI-4: shutdown_composition WinRT completed callback lifetime safety ---


def test_tci_4_shutdown_composition_ignores_late_winrt_completed_after_timeout_and_early_complete(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    invoked: list[tuple[Any, ...]] = []
    real_invoke = comp_mod.QMetaObject.invokeMethod

    def spy_invoke(*args: Any, **kwargs: Any) -> Any:
        invoked.append(args)
        return real_invoke(*args, **kwargs)

    monkeypatch.setattr(comp_mod.QMetaObject, "invokeMethod", staticmethod(spy_invoke))

    # Case A: timeout -> late WinRT completed callback from threadpool thread must NOT touch loop
    saved_cb_timeout: list[Callable[[Any, Any], None]] = []

    class StalledOp:
        status = AsyncStatus.STARTED

        @property
        def completed(self) -> Any:
            return saved_cb_timeout[0] if saved_cb_timeout else None

        @completed.setter
        def completed(self, fn: Callable[[Any, Any], None]) -> None:
            saved_cb_timeout.append(fn)

        def get_results(self) -> None:
            pass

    monkeypatch.setattr(comp_mod, "_shutting_down", False)
    monkeypatch.setattr(comp_mod, "_compositor", None)
    monkeypatch.setattr(comp_mod, "_graphics", None)
    monkeypatch.setattr(comp_mod, "_direct3d", None)
    monkeypatch.setattr(comp_mod, "_backdrops", weakref.WeakSet[comp_mod.BackdropWindow]())
    monkeypatch.setattr(comp_mod, "_SHUTDOWN_TIMEOUT_MS", 40)
    monkeypatch.setattr(comp_mod, "_dispatcher_queue", SimpleNamespace(shutdown_queue_async=StalledOp))

    comp_mod.shutdown_composition()
    assert len(saved_cb_timeout) == 1

    errors: list[BaseException] = []

    def invoke_late(fn: Callable[[Any, Any], None]) -> None:
        try:
            fn(None, AsyncStatus.COMPLETED)
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=invoke_late, args=(saved_cb_timeout[0],))
    t1.start()
    t1.join(timeout=3.0)
    assert errors == []
    assert invoked == []

    # Case B: early COMPLETED before loop.exec() -> late WinRT callback must NOT touch loop
    saved_cb_early: list[Callable[[Any, Any], None]] = []

    class AlreadyDoneOp:
        status = AsyncStatus.COMPLETED

        @property
        def completed(self) -> Any:
            return saved_cb_early[0] if saved_cb_early else None

        @completed.setter
        def completed(self, fn: Callable[[Any, Any], None]) -> None:
            saved_cb_early.append(fn)

        def get_results(self) -> None:
            pass

    monkeypatch.setattr(comp_mod, "_shutting_down", False)
    monkeypatch.setattr(comp_mod, "_dispatcher_queue", SimpleNamespace(shutdown_queue_async=AlreadyDoneOp))

    comp_mod.shutdown_composition()
    assert len(saved_cb_early) == 1

    t2 = threading.Thread(target=invoke_late, args=(saved_cb_early[0],))
    t2.start()
    t2.join(timeout=3.0)
    assert errors == []
    assert invoked == []


# --- TCI-5: worker.py zero cycle leak and background-thread caller support ---


def test_tci_5_run_in_worker_releases_signals_without_cycle_leak_and_supports_bg_caller(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    created_refs: list[weakref.ReferenceType[worker_mod.WorkerSignals]] = []
    payload_refs: list[weakref.ReferenceType[object]] = []
    orig_cls = worker_mod.WorkerSignals

    class TrackedSignals(orig_cls):
        def __init__(self, done: Callable[[object, str], None] | None = None) -> None:
            super().__init__(done)
            created_refs.append(weakref.ref(self))

    monkeypatch.setattr(worker_mod, "WorkerSignals", TrackedSignals)

    class Payload:
        pass

    done_count = 0
    for i in range(5):
        payload = Payload()
        payload_refs.append(weakref.ref(payload))

        def make_work(val: int) -> Callable[[], object]:
            return lambda: val * 2

        def make_done(held: Payload) -> Callable[[object, str], None]:
            def on_done(result: object, error: str) -> None:
                nonlocal done_count
                assert held is not None
                assert error == ""
                assert isinstance(result, int)
                done_count += 1

            return on_done

        worker_mod.run_in_worker(make_work(i), make_done(payload), "boom")
        del payload

    assert _wait_until(lambda: done_count == 5)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    gc.collect()
    gc.collect()

    assert [r() for r in created_refs] == [None] * 5
    assert [r() for r in payload_refs] == [None] * 5

    # Off-GUI thread calling run_in_worker() must deliver done() on GUI thread
    gui_tid = threading.get_ident()
    bg_seen: dict[str, object] = {}

    def bg_done(res: object, err: str) -> None:
        bg_seen.update(tid=threading.get_ident(), res=res, err=err)

    def call_from_bg() -> None:
        worker_mod.run_in_worker(lambda: "from-bg", bg_done, "bg failed")

    bg = threading.Thread(target=call_from_bg)
    bg.start()
    bg.join(timeout=3.0)

    assert _wait_until(lambda: "tid" in bg_seen)
    assert bg_seen == {"tid": gui_tid, "res": "from-bg", "err": ""}


# --- TCI-6 & TCI-18: log.py faulthandler safe rollover and init_logger stderr/force ---


def test_tci_6_log_rollover_disables_faulthandler_before_rename_and_skips_reenable_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    def record_disable() -> None:
        events.append("disable")

    def record_enable(**_kwargs: object) -> None:
        events.append("enable")

    monkeypatch.setattr(log_mod.faulthandler, "disable", record_disable)
    monkeypatch.setattr(log_mod.faulthandler, "enable", record_enable)

    log_file = tmp_path / "yasb.log"
    handler = log_mod._LogFile(log_file, maxBytes=10, backupCount=2, encoding="utf-8")
    try:
        # 1) Normal rollover disables before super() and re-enables after
        handler.doRollover()
        assert events == ["disable", "enable"]

        # 2) PermissionError during rotate leaves stream closed -> faulthandler stays disabled, NOT re-enabled
        events.clear()

        def fail_rotate(_src: str, _dst: str) -> None:
            raise PermissionError("WinError 32: file in use")

        monkeypatch.setattr(handler, "rotate", fail_rotate)
        with pytest.raises(PermissionError):
            handler.doRollover()
        assert events == ["disable"]
        assert handler.stream is None or handler.stream.closed
    finally:
        handler.close()


def test_tci_18_init_logger_skips_stream_handler_when_stderr_none_and_uses_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    try:
        # Pre-populate a handler to ensure basicConfig(force=True) replaces it
        sentinel = logging.NullHandler()
        root.handlers = [sentinel]

        monkeypatch.setattr(sys, "stderr", None)
        monkeypatch.setattr(log_mod, "_install_qt_message_filter", _const(None))
        monkeypatch.setattr(log_mod.faulthandler, "enable", _const(None))

        log_path = str(tmp_path / "frozen.log")
        log_mod.init_logger(path=log_path, app="YASB")

        assert sentinel not in root.handlers
        assert len(root.handlers) == 1
        assert isinstance(root.handlers[0], log_mod._LogFile)
    finally:
        for h in list(root.handlers):
            if h not in saved_handlers:
                h.close()
        root.handlers = saved_handlers
        root.setLevel(saved_level)


# --- TCI-7 & TCI-11: IconService bounded LRU cache, resilient eviction, null load eviction, off-GUI init, elevated PID ---


def test_tci_7_icon_cache_bounds_shown_entries_via_lru_and_survives_eviction_error(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_load(_key: icon_service_mod._Key) -> icon_service_mod._Icon:
        return icon_service_mod._Icon(_solid_qimage((10, 120, 220, 255), size=16), None, None, True)

    monkeypatch.setattr(icon_service_mod, "CoInitialize", _const(0))
    monkeypatch.setattr(icon_service_mod, "CoUninitialize", _const(None))
    monkeypatch.setattr(icon_service_mod, "CACHE_LIMIT_BYTES", 2048)
    monkeypatch.setattr(icon_service_mod, "_owner_and_title", _const((None, None)))
    monkeypatch.setattr(icon_service_mod, "_load", fake_load)

    svc = icon_service_mod.IconService()
    try:
        # Each 16x16 RGBA image is 1024 bytes; requesting 5 shown FileIcons must keep cache <= 2048 bytes
        for i in range(5):
            svc.get_icon(FileIcon(f"C:\\app_{i}.exe"), 16, 1.0)
        assert _wait_until(lambda: not svc._waiting and len(svc._cache) > 0)
        wait(30)
        with svc._lock:
            assert svc._cache_bytes <= 2048
            assert len(svc._cache) <= 2

        # Unexpected exception in _enforce_cache_limit() must NOT kill worker thread or wedge _change_pending
        fail_once = {"raised": False}
        real_enforce = svc._enforce_cache_limit

        def flaky_enforce() -> None:
            if not fail_once["raised"]:
                fail_once["raised"] = True
                raise OSError("transient Win32 failure")
            real_enforce()

        monkeypatch.setattr(svc, "_enforce_cache_limit", flaky_enforce)
        rev_before = svc.revision
        svc.get_icon(FileIcon("C:\\trigger_error.exe"), 16, 1.0)
        assert _wait_until(lambda: fail_once["raised"] and svc.revision > rev_before)
        assert svc._thread.is_alive()

        rev_after = svc.revision
        svc.get_icon(FileIcon("C:\\after_error.exe"), 16, 1.0)
        assert _wait_until(lambda: svc.revision > rev_after)
    finally:
        svc._stop()


def test_tci_11_null_load_evicts_stale_cache_off_gui_init_moves_thread_and_elevated_pid_owner(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(icon_service_mod, "CoInitialize", _const(0))
    monkeypatch.setattr(icon_service_mod, "CoUninitialize", _const(None))

    # 1) Elevated ProcessIcon(pid) owner distinguishes alive snapshot entries from exited PID (None)
    #    without invoking z-order-dependent EnumWindows (DID-22 / B2-6).
    monkeypatch.setattr(icon_service_mod, "get_process_path", _const(None))
    monkeypatch.setattr(
        icon_service_mod,
        "snapshot_processes",
        _const([ProcessEntry(4200, 99, "admin.exe"), ProcessEntry(4201, 100, "elevated.exe")]),
    )

    owner_admin, _ = icon_service_mod._owner_and_title(ProcessIcon(4200))
    owner_snap, _ = icon_service_mod._owner_and_title(ProcessIcon(4201))
    owner_dead, _ = icon_service_mod._owner_and_title(ProcessIcon(4202))
    assert owner_admin == ("proc", 99, "admin.exe")
    assert owner_snap == ("proc", 100, "elevated.exe")
    assert owner_dead is None
    assert owner_admin != owner_dead and owner_snap != owner_dead

    # 2) Off-GUI instantiation moves IconService onto app.thread() and emits icons_changed on GUI thread
    gui_tid = threading.get_ident()
    current_title: list[str | None] = ["Folder A"]
    return_none = {"flag": False}

    def fake_owner_and_title(_src: IconSource) -> tuple[object, str | None]:
        return 777, current_title[0]

    def fake_load(_key: icon_service_mod._Key) -> icon_service_mod._Icon | None:
        if return_none["flag"]:
            return None
        return icon_service_mod._Icon(_solid_qimage((200, 100, 50, 255), size=16), 777, current_title[0], True)

    monkeypatch.setattr(icon_service_mod, "_owner_and_title", fake_owner_and_title)
    monkeypatch.setattr(icon_service_mod, "_load", fake_load)

    created: list[icon_service_mod.IconService] = []
    bg = threading.Thread(target=lambda: created.append(icon_service_mod.IconService()))
    bg.start()
    bg.join(timeout=3.0)
    svc = created[0]
    try:
        assert svc.thread() is qapp.thread()
        signal_threads: list[int] = []
        svc.icons_changed.connect(lambda: signal_threads.append(threading.get_ident()))

        svc.get_icon(WindowIcon(9001), 16, 1.0)
        assert _wait_until(lambda: len(signal_threads) == 1)
        assert signal_threads == [gui_tid]

        # Populate GUI _pixmaps cache
        pm = svc.get_icon(WindowIcon(9001), 16, 1.0)
        assert pm is not None and len(svc._pixmaps) == 1

        # 3) Window closes before title-change refresh -> _load returns None -> stale entry evicted & _pixmaps pruned
        current_title[0] = "Folder B"
        return_none["flag"] = True
        svc.get_icon(WindowIcon(9001), 16, 1.0)
        assert _wait_until(lambda: svc._cache == {} and svc._cache_bytes == 0 and svc._pixmaps == {})
    finally:
        svc._stop()


# --- TCI-8: web_icon.py scheme allowlist, redirect guard, byte caps, subpath manifest, Pillow PNG ---


def test_tci_8_web_icon_enforces_http_only_redirects_byte_caps_subpath_manifest_and_pillow_png(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # 1) Non-http(s) scheme rejected in _open() and get_web_icon()
    with pytest.raises(ValueError, match="Unsupported web icon URL scheme"):
        web_icon_mod._open("file:///C:/Windows/win.ini", 1.0)
    assert web_icon_mod.get_web_icon("file:///C:/Windows/win.ini") == (None, None)

    # 2) Redirect to non-http(s) scheme rejected by _SafeRedirectHandler
    handler = web_icon_mod._SafeRedirectHandler()
    req = urllib.request.Request("https://example.test/start")
    with pytest.raises(ValueError, match="Unsupported web icon URL scheme"):
        handler.redirect_request(req, io.BytesIO(), 302, "Found", HTTPMessage(), "file:///C:/secret.txt")

    # 3) Order-independent <link href=... rel="manifest">, subpath urljoin, and JPEG -> PNG conversion
    jpeg_buf = io.BytesIO()
    Image.new("RGB", (32, 32), (20, 140, 220)).save(jpeg_buf, format="JPEG")
    jpeg_bytes = jpeg_buf.getvalue()

    class HeaderResponse(io.BytesIO):
        def __init__(self, data: bytes, status: int = 200) -> None:
            super().__init__(data)
            self.status = status
            self.headers = HTTPMessage()

        def __enter__(self) -> HeaderResponse:
            return self

        def __exit__(self, *_a: object) -> None:
            self.close()

    requested_urls: list[str] = []

    def fake_open(url: str, _timeout: float) -> Any:
        requested_urls.append(url)
        if url == "https://sub.example.test/app/page.html":
            return HeaderResponse(
                b'<html><head><link href="custom.webmanifest" rel="manifest"><title>My App</title></head></html>'
            )
        if url == "https://sub.example.test/app/custom.webmanifest":
            return HeaderResponse(json.dumps({"icons": [{"src": "icon.jpg", "sizes": "192x192"}]}).encode())
        if url == "https://sub.example.test/app/icon.jpg":
            return HeaderResponse(jpeg_bytes)
        return HeaderResponse(b"", status=404)

    monkeypatch.setattr(web_icon_mod, "_open", fake_open)
    monkeypatch.setattr(tempfile, "gettempdir", _const(str(tmp_path)))

    path, title = web_icon_mod.get_web_icon("https://sub.example.test/app/page.html")
    assert title == "My App"
    assert path is not None
    assert "https://sub.example.test/app/custom.webmanifest" in requested_urls
    saved_bytes = Path(path).read_bytes()
    assert saved_bytes.startswith(b"\x89PNG\r\n\x1a\n")

    # 4) SVG / non-image payload rejected
    def svg_open(url: str, _timeout: float) -> Any:
        if url.endswith("manifest.webmanifest"):
            return HeaderResponse(json.dumps({"icons": [{"src": "logo.svg", "sizes": "192x192"}]}).encode())
        if url.endswith("logo.svg"):
            return HeaderResponse(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")
        return HeaderResponse(b"<html><head><title>SvgSite</title></head></html>")

    monkeypatch.setattr(web_icon_mod, "_open", svg_open)
    assert web_icon_mod.get_web_icon("https://svg.example.test/") == (None, "SvgSite")

    # 5) Oversized icon payload exceeding _MAX_ICON_BYTES rejected
    monkeypatch.setattr(web_icon_mod, "_MAX_ICON_BYTES", 64)

    def huge_open(url: str, _timeout: float) -> Any:
        if url.endswith("manifest.webmanifest"):
            return HeaderResponse(json.dumps({"icons": [{"src": "big.png", "sizes": "192x192"}]}).encode())
        if url.endswith("big.png"):
            return HeaderResponse(b"X" * 200)
        return HeaderResponse(b"<html><head><title>Huge</title></head></html>")

    monkeypatch.setattr(web_icon_mod, "_open", huge_open)
    assert web_icon_mod.get_web_icon("https://huge.example.test/") == (None, "Huge")


# --- TCI-9 & TCI-17 (window_frame): weakref lifetime, Close/WM_NCDESTROY cleanup, dedup, non-reentrant menu ---


def test_tci_9_and_tci_17_window_frame_lifetime_dedup_and_nonreentrant_themed_menu(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(frame_mod, "SetWindowLongPtr", _const(0))
    monkeypatch.setattr(frame_mod, "GetWindowLongPtr", _const(0))
    monkeypatch.setattr(frame_mod, "SetWindowPos", _const(1))
    monkeypatch.setattr(frame_mod, "SetPreferredAppMode", _const(0))
    monkeypatch.setattr(frame_mod, "AllowDarkModeForWindow", _const(True))

    flush_calls: list[int] = []
    monkeypatch.setattr(frame_mod, "FlushMenuThemes", lambda: flush_calls.append(1))

    win = QWindow()
    hwnd = int(win.winId())
    win_ref = weakref.ref(win)

    frame_mod.extend_into_title_bar(win)
    count_first = sum(len(hs) for hs in (winmsg_mod._filter.handlers.values() if winmsg_mod._filter else ()))
    # Calling twice must deduplicate
    frame_mod.extend_into_title_bar(win)
    count_second = sum(len(hs) for hs in (winmsg_mod._filter.handlers.values() if winmsg_mod._filter else ()))
    assert count_first == count_second
    assert hwnd in frame_mod._extended

    # Sending Close event cleans up all registered native handlers
    QCoreApplication.sendEvent(win, QEvent(QEvent.Type.Close))
    assert hwnd not in frame_mod._extended

    # Re-attach and verify WM_NCDESTROY cleans up and post-sip.delete dispatch is safe
    frame_mod.extend_into_title_bar(win)
    hwnd = int(win.winId())
    assert hwnd in frame_mod._extended
    nc_handlers = list(winmsg_mod._filter.handlers.get(frame_mod._NC_DESTROY_MESSAGE, [])) if winmsg_mod._filter else []
    assert nc_handlers
    for h in nc_handlers:
        h(hwnd, 0, 0)
    assert hwnd not in frame_mod._extended

    # Weakref + sip.isdeleted guard inside _window_proc
    cleaned_flag: list[bool] = []
    handler_called: list[bool] = []
    sip.delete(win)
    del win
    gc.collect()
    assert win_ref() is None

    def dummy_handler(_w: QWindow, _h: int, _wp: int, _lp: int) -> int:
        handler_called.append(True)
        return 0

    res = frame_mod._window_proc(
        dummy_handler,
        win_ref,
        hwnd,
        lambda: cleaned_flag.append(True),
        hwnd,
        0,
        0,
    )
    assert res is None
    assert handler_called == []
    assert cleaned_flag == [True]

    # Non-reentrant themed window menu with menu == 0 guard and TPM_NONOTIFY
    track_flags: list[int] = []

    def track_record(_m: int, flags: int, *_a: int) -> int:
        track_flags.append(flags)
        return 0

    monkeypatch.setattr(frame_mod, "GetSystemMenu", _const(0))
    monkeypatch.setattr(frame_mod, "TrackPopupMenu", track_record)
    frame_mod._show_window_menu(5050, 10, 10)
    assert track_flags == []

    flush_calls.clear()
    monkeypatch.setattr(frame_mod, "GetSystemMenu", _const(42))
    monkeypatch.setattr(frame_mod, "IsZoomed", _const(False))
    monkeypatch.setattr(frame_mod, "EnableMenuItem", _const(0))

    def reentrant_track(_m: int, flags: int, *_a: int) -> int:
        track_flags.append(flags)
        frame_mod._show_window_menu(5050, 10, 10)  # must be ignored
        return 0

    monkeypatch.setattr(frame_mod, "TrackPopupMenu", reentrant_track)
    frame_mod._show_window_menu(5050, 10, 10)
    assert track_flags == [TPM_RETURNCMD | TPM_NONOTIFY]
    assert len(flush_calls) == 1
    assert 5050 not in frame_mod._open_menus


# --- TCI-10 & TCI-17 (window_place): safe normal position restore, workspace->screen coords, minimized-maximized ---


def test_tci_10_and_tci_17_window_place_safe_restore_fit_coords_and_minimized_maximized(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) _restore_normal_position skips when showCmd != SW_MAXIMIZE or window deleted
    set_calls: list[RECT] = []
    current_show_cmd = {"cmd": 1}  # SW_SHOWNORMAL

    def fake_get_wp(_hwnd: int, ptr: Any) -> bool:
        wp = ctypes.cast(ptr, ctypes.POINTER(WINDOWPLACEMENT)).contents
        wp.showCmd = current_show_cmd["cmd"]
        wp.rcNormalPosition = RECT(200, 200, 600, 600)
        return True

    def fake_set_wp(_hwnd: int, ptr: Any) -> bool:
        wp = ctypes.cast(ptr, ctypes.POINTER(WINDOWPLACEMENT)).contents
        r = wp.rcNormalPosition
        set_calls.append(RECT(r.left, r.top, r.right, r.bottom))
        return True

    monkeypatch.setattr(place_mod, "GetWindowPlacement", fake_get_wp)
    monkeypatch.setattr(place_mod, "SetWindowPlacement", fake_set_wp)

    win = QWindow()
    hwnd = int(win.winId())
    place_mod._restore_normal_position(win, hwnd, RECT(10, 10, 410, 410))
    assert set_calls == []

    # Cancel timer when unmaximized (non-SIZE_MAXIMIZED) or closed before timer fires
    place_mod._keep_normal_position(win, hwnd)
    handlers = list(winmsg_mod._filter.handlers.get(WM_SIZE, [])) if winmsg_mod._filter else []
    assert handlers
    current_show_cmd["cmd"] = SW_MAXIMIZE
    handlers[-1](hwnd, SIZE_MAXIMIZED, 0)
    handlers[-1](hwnd, 0, 0)  # SIZE_RESTORED cancels pending timer
    wait(20)
    assert set_calls == []

    # Re-trigger maximize, then close window before 0ms timer runs -> cancelled
    handlers[-1](hwnd, SIZE_MAXIMIZED, 0)
    QCoreApplication.sendEvent(win, QEvent(QEvent.Type.Close))
    wait(20)
    assert set_calls == []

    # Deleted window guard
    sip.delete(win)
    place_mod._restore_normal_position(win, hwnd, RECT(10, 10, 410, 410))
    assert set_calls == []

    # 2) _fit() offsets workspace coordinates by top AppBar origin before MonitorFromRect
    primary_info = MONITORINFOEXW(
        cbSize=ctypes.sizeof(MONITORINFOEXW),
        rcMonitor=RECT(0, 0, 1920, 1080),
        rcWork=RECT(0, 40, 1920, 1080),
    )
    upper_info = MONITORINFOEXW(
        cbSize=ctypes.sizeof(MONITORINFOEXW),
        rcMonitor=RECT(0, -1080, 1920, 0),
        rcWork=RECT(0, -1080, 1920, 0),
    )

    def fake_monitor_from_rect(rect: tuple[int, int, int, int], _flags: int) -> int:
        _l, t, _r, b = rect
        # Monitor 1 is y in [0, 1080), Monitor 2 is y in [-1080, 0)
        return 1 if (t + b) >= 0 else 2

    def fake_get_monitor_info(mon: int) -> MONITORINFOEXW:
        return primary_info if mon == 1 else upper_info

    monkeypatch.setattr(place_mod, "MonitorFromRect", fake_monitor_from_rect)
    monkeypatch.setattr(place_mod, "GetMonitorInfo", fake_get_monitor_info)

    # Workspace rect y=(-30..5) corresponds to screen y=(10..45) on Monitor 1 (top AppBar 40px)
    r = RECT(100, -30, 500, 5)
    place_mod._fit(r)
    # Must clamp to Monitor 1's workspace (top=0), NOT jump onto Monitor 2 (top=-1080)!
    assert r.top == 0
    assert r.bottom == 35

    # 3) _SaveOnClose preserves maximized when minimized from maximized (SW_SHOWMINIMIZED + WPF_RESTORETOMAXIMIZED)
    win2 = QWindow()
    try:
        saved_settings: dict[str, object] = {}

        class FakeSettings:
            def __init__(self, *_a: object) -> None:
                pass

            def setValue(self, key: str, value: object) -> None:
                saved_settings[key] = value

        def fake_get_minimized_max(_hwnd: int, ptr: Any) -> bool:
            wp = ctypes.cast(ptr, ctypes.POINTER(WINDOWPLACEMENT)).contents
            wp.showCmd = place_mod._MINIMIZED_SHOW_CMD
            wp.flags = place_mod._RESTORE_TO_MAXIMIZED_FLAG
            wp.rcNormalPosition = RECT(50, 60, 450, 360)
            return True

        monkeypatch.setattr(place_mod, "QSettings", FakeSettings)
        monkeypatch.setattr(place_mod, "GetWindowPlacement", fake_get_minimized_max)

        saver = place_mod._SaveOnClose(win2, int(win2.winId()), "TestWin")
        saver.eventFilter(win2, QEvent(QEvent.Type.Close))
        assert saved_settings["window/maximized"] is True
        assert saved_settings["window/placement"] == QRect(50, 60, 400, 300)
    finally:
        win2.deleteLater()

    # 4) show_in_place skips _fit/second SetWindowPlacement if GetWindowPlacement returns False
    fit_calls: list[RECT] = []
    wp_sets: list[int] = []

    class FakeReadSettings:
        def __init__(self, *_a: object) -> None:
            pass

        def value(self, key: str, default: object = None, _type: object = None) -> object:
            return QRect(10, 10, 300, 200) if key == "window/placement" else default

    def record_set_wp(*_args: object) -> bool:
        wp_sets.append(1)
        return True

    def record_fit(rect: RECT) -> None:
        fit_calls.append(rect)

    monkeypatch.setattr(place_mod, "QSettings", FakeReadSettings)
    monkeypatch.setattr(place_mod, "SetWindowPlacement", record_set_wp)
    monkeypatch.setattr(place_mod, "GetWindowPlacement", _const(False))
    monkeypatch.setattr(place_mod, "_fit", record_fit)

    win3 = QWindow()
    monkeypatch.setattr(win3, "show", _const(None))
    try:
        place_mod.show_in_place(win3, "TestWin3")
        assert fit_calls == []
        assert len(wp_sets) == 1
    finally:
        win3.deleteLater()


# --- TCI-12: drawing_surface validation & targeted device-loss recovery, BackdropWindow opacity & visual cleanup ---


def test_tci_12_drawing_surface_validates_image_limits_device_loss_recovery_and_backdrop_closes_visuals(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(comp_mod, "_shutting_down", False)
    monkeypatch.setattr(comp_mod, "_compositor", object())

    # 1) Empty / non-32bpp images raise ValueError before touching D3D
    with pytest.raises(ValueError, match="positive dimensions"):
        comp_mod.drawing_surface(QImage())
    with pytest.raises(ValueError, match="32bpp BGRA"):
        comp_mod.drawing_surface(QImage(4, 4, QImage.Format.Format_Grayscale8))

    # 2) Non-device-loss COMError (E_INVALIDARG) must NOT recreate D3D device or call SetRenderingDevice
    pair1 = ("DEV1", "CTX1")
    d3d_creations: list[int] = []
    set_dev_calls: list[object] = []
    closed_surfaces: list[bool] = []

    class FakeSurface:
        def close(self) -> None:
            closed_surfaces.append(True)

    class FakeGraphics:
        def create_drawing_surface(self, *_a: object) -> FakeSurface:
            return FakeSurface()

    class InvalidArgDrawInterop:
        def BeginDraw(self, *_a: object) -> Any:
            raise COMError(E_INVALIDARG, "E_INVALIDARG", (None, None, None, 0, None))

    class TrackingGfxInterop:
        def SetRenderingDevice(self, dev: object) -> None:
            set_dev_calls.append(dev)

    def create_d3d() -> tuple[str, str]:
        d3d_creations.append(1)
        return ("DEV2", "CTX2")

    def fake_com_interface(_obj: object, iface: object) -> Any:
        if iface is comp_mod.ICompositionDrawingSurfaceInterop:
            return InvalidArgDrawInterop()
        return TrackingGfxInterop()

    monkeypatch.setattr(comp_mod, "_graphics", FakeGraphics())
    monkeypatch.setattr(comp_mod, "_direct3d", pair1)
    monkeypatch.setattr(comp_mod, "D3D11CreateDevice", create_d3d)
    monkeypatch.setattr(comp_mod, "_com_interface", fake_com_interface)

    valid_img = QImage(4, 4, QImage.Format.Format_RGB32)
    valid_img.fill(QColor("#224466"))
    with pytest.raises(COMError):
        comp_mod.drawing_surface(valid_img)

    assert d3d_creations == []
    assert set_dev_calls == []
    assert comp_mod._direct3d == pair1
    assert closed_surfaces == [True]

    # 3) BackdropWindow.set_opacity catches OSError and close() closes sprite/clip/geometry
    closed_items: list[str] = []

    class FakeClip:
        def close(self) -> None:
            closed_items.append("clip")

    class FakeSprite:
        def __init__(self) -> None:
            self.clip: Any = FakeClip()

        def close(self) -> None:
            closed_items.append("sprite")

    class FakeGeometry:
        def close(self) -> None:
            closed_items.append("geometry")

    class FailingOpacityRoot:
        children = SimpleNamespace(remove_all=_const(None))

        @property
        def opacity(self) -> float:
            return 1.0

        @opacity.setter
        def opacity(self, _v: float) -> None:
            raise OSError("RO_E_CLOSED")

        def close(self) -> None:
            closed_items.append("root")

    bw = comp_mod.BackdropWindow.__new__(comp_mod.BackdropWindow)
    QObject.__init__(bw)
    bw.closed = False
    bw.hwnd = 0
    bw._window = QWindow()
    bw._update_timer = QTimer(bw)
    bw._root = cast(Any, FailingOpacityRoot())
    bw._target = cast(Any, SimpleNamespace(root=None, close=lambda: closed_items.append("target")))
    bw._brush = cast(Any, SimpleNamespace(close=lambda: closed_items.append("brush")))
    bw._visuals = [(cast(Any, FakeSprite()), cast(Any, FakeGeometry()))]
    monkeypatch.setattr(comp_mod, "DestroyWindow", _const(1))
    monkeypatch.setattr(comp_mod, "remove_window_message", _const(None))

    try:
        # Must not raise OSError
        bw.set_opacity(0.5)
        bw.close()
        assert "clip" in closed_items
        assert "geometry" in closed_items
        assert "sprite" in closed_items
    finally:
        bw._window.deleteLater()


# --- TCI-13: application.py non-blocking Ctrl+C socket cleanup & AddonUpdateChecker teardown ---


def test_tci_13_ctrl_c_nonblocking_socket_cleanup_and_addon_updates_teardown(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) _exit_on_ctrl_c sets receiver non-blocking and cleans up if set_wakeup_fd fails
    prev_handler = signal.getsignal(signal.SIGINT)
    created_sockets: list[Any] = []
    orig_socketpair = app_mod.socket.socketpair

    def spy_socketpair() -> tuple[Any, Any]:
        r, s = orig_socketpair()
        created_sockets.extend([r, s])
        return r, s

    monkeypatch.setattr(app_mod.socket, "socketpair", spy_socketpair)
    monkeypatch.setattr(app_mod.signal, "set_wakeup_fd", _raise(ValueError("wakeup fd unavailable")))

    with pytest.raises(ValueError, match="wakeup fd unavailable"):
        with app_mod._exit_on_ctrl_c():
            pass

    assert signal.getsignal(signal.SIGINT) == prev_handler
    assert len(created_sockets) == 2
    assert all(sock._closed for sock in created_sockets)
    assert created_sockets[0].gettimeout() == 0.0

    # 2) _cleanup_subsystems stops and deletes AddonUpdateChecker
    app = app_mod.YASBApplication.__new__(app_mod.YASBApplication)
    app._bars = None
    app._tray = None
    app._setup = None
    app._watcher = None

    class DummyAddonChecker(QObject):
        def __init__(self) -> None:
            super().__init__()
            self._timer = QTimer(self)
            self._timer.start(60_000)

    checker = DummyAddonChecker()
    timer = checker._timer
    app._addon_updates = cast(Any, checker)
    monkeypatch.setattr(app_mod, "close_windows", _const(None))
    monkeypatch.setattr(app_mod, "close_alerts", _const(None))

    app._cleanup_subsystems()
    assert app._addon_updates is None
    assert sip.isdeleted(checker)
    assert sip.isdeleted(timer)


# --- TCI-14: About.checkForUpdates catches RuntimeError after QObject deletion ---


def test_tci_14_about_check_for_updates_catches_runtime_error_after_delete(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = threading.Event()
    proceed = threading.Event()
    thread_errors: list[threading.ExceptHookArgs] = []

    class SlowUpdateService:
        def is_update_supported(self) -> bool:
            return True

        def check_for_updates(self, timeout: int = 15) -> None:
            started.set()
            proceed.wait(timeout=3.0)
            return None

    monkeypatch.setattr(about_mod, "get_update_service", SlowUpdateService)
    orig_hook = threading.excepthook
    threading.excepthook = thread_errors.append
    try:
        about = about_mod.About()
        about.checkForUpdates()
        assert started.wait(timeout=3.0)

        # Destroy About C++ QObject while background thread is still in flight
        sip.delete(about)
        proceed.set()

        # Wait briefly for daemon thread to finish emit attempt
        deadline = time.monotonic() + 2.0
        while any(t.name == "AboutUpdateCheck" and t.is_alive() for t in threading.enumerate()):
            if time.monotonic() > deadline:
                break
            time.sleep(0.01)

        assert thread_errors == []
    finally:
        proceed.set()
        threading.excepthook = orig_hook


# --- TCI-15: Feed isolated subclass registries, safe leave(), underflow guard ---


def test_tci_15_feed_isolates_subclass_registries_and_guards_leave_and_underflow(qapp: QGuiApplication) -> None:
    class SubFeedA(feed_mod.Feed[str]):
        def fetch(self) -> None:
            pass

    class SubFeedB(feed_mod.Feed[str]):
        def fetch(self) -> None:
            pass

    assert SubFeedA._feeds is not feed_mod.Feed._feeds
    assert SubFeedB._feeds is not feed_mod.Feed._feeds
    assert SubFeedA._feeds is not SubFeedB._feeds

    user_a = QObject()
    user_b = QObject()
    outsider = QObject()
    try:
        fa = SubFeedA.join("shared-key", user_a)
        fb = SubFeedB.join("shared-key", user_b)
        assert isinstance(fa, SubFeedA)
        assert isinstance(fb, SubFeedB)
        assert fa is not fb

        # leave() on a non-member must not raise or decrement _users
        fa.leave(outsider)
        assert fa._users == 1

        # First leave removes cleanly; duplicate leave and extra _user_destroyed must not underflow
        fa.leave(user_a)
        assert fa._users == 0
        assert "shared-key" not in SubFeedA._feeds
        fa.leave(user_a)
        fa._user_destroyed()
        assert fa._users == 0

        fb.leave(user_b)
        assert SubFeedB._feeds == {}
    finally:
        user_a.deleteLater()
        user_b.deleteLater()
        outsider.deleteLater()


# --- TCI-16: shell_open STA COM initialization/cleanup and failure logging ---


def test_tci_16_shell_open_initializes_sta_com_and_logs_warning_on_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[tuple[str, object]] = []
    done = threading.Event()

    def fake_coinit_ex(_reserved: object, flags: int) -> int:
        events.append(("coinit", flags))
        return 0

    def fake_couninit() -> None:
        events.append(("couninit", None))
        done.set()

    def fake_shell_execute(*args: object) -> int:
        events.append(("exec", args))
        return 2  # ERROR_FILE_NOT_FOUND (<= 32)

    monkeypatch.setattr(shell_mod, "ole32", SimpleNamespace(CoInitializeEx=fake_coinit_ex))
    monkeypatch.setattr(shell_mod, "CoUninitialize", fake_couninit)
    monkeypatch.setattr(shell_mod, "shell_execute", fake_shell_execute)

    with caplog.at_level(logging.WARNING):
        shell_mod.shell_open("C:\\missing.exe", parameters="--flag")
        assert done.wait(timeout=3.0)

    assert events[0] == ("coinit", shell_mod._SHELL_COM_INIT_FLAGS)
    assert events[1][0] == "exec"
    assert events[2] == ("couninit", None)
    assert any("ShellExecuteW failed" in rec.getMessage() for rec in caplog.records)

    # When CoInitializeEx returns RPC_E_CHANGED_MODE (< 0), CoUninitialize must NOT be called
    events.clear()
    done_fail = threading.Event()

    def fake_coinit_fail(_reserved: object, flags: int) -> int:
        events.append(("coinit_fail", flags))
        return -2147417850

    def fake_exec_ok(*_a: object) -> int:
        events.append(("exec_ok", 42))
        done_fail.set()
        return 42

    def unexpected_couninit() -> None:
        events.append(("unexpected_couninit", None))

    monkeypatch.setattr(shell_mod, "ole32", SimpleNamespace(CoInitializeEx=fake_coinit_fail))
    monkeypatch.setattr(shell_mod, "CoUninitialize", unexpected_couninit)
    monkeypatch.setattr(shell_mod, "shell_execute", fake_exec_ok)

    shell_mod.shell_open("https://example.test")
    assert done_fail.wait(timeout=3.0)
    time.sleep(0.02)
    assert events == [("coinit_fail", shell_mod._SHELL_COM_INIT_FLAGS), ("exec_ok", 42)]
