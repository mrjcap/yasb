# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import ctypes
import threading
from ctypes import COMError
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import winrt.windows.ui.notifications.management as management
from PyQt6 import sip
from PyQt6.QtGui import QGuiApplication

from core.services.dnd import dnd_api as dnd_api_module
from core.services.dnd import status as status_module
from core.services.dnd.dnd_api import DndService
from core.services.dnd.status import DoNotDisturb
from core.services.notifications import center as center_module
from core.services.notifications import windows_notification as wn_module
from core.services.notifications.center import NotificationCenter
from core.services.notifications.windows_notification import WindowsNotificationEventListener
from tests.support.qt import wait


def _u32_buffer(value: int) -> tuple[ctypes.c_uint32, int]:
    buf = ctypes.c_uint32(value)
    return buf, ctypes.addressof(buf)


def _co_init_ok(_reserved: None = None) -> int:
    return 0


def _co_uninit_noop() -> None:
    pass


def _make_com_factory(result: Any) -> Any:
    def _factory(*_args: Any) -> Any:
        return result

    return _factory


def _noop_init_wnf() -> None:
    pass


def _disabled_status() -> str:
    return "disabled"


class _DummyEvents:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, tuple[Any, ...]]] = []

    def register_event(self, _event: str, _signal: Any) -> None:
        pass

    def unregister_event(self, _event: str, _signal: Any) -> None:
        pass

    def emit_event(self, event: str, *args: Any) -> None:
        self.emitted.append((event, args))


# ---- NOTIF-01: stop() wakeup safety ----


def test_stop_between_run_check_and_run_until_complete_exits_without_hanging(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calling stop() after run()'s initial check but before loop.is_running() must not hang."""
    events = _DummyEvents()
    monkeypatch.setattr(wn_module, "EventService", lambda: events)
    listener = WindowsNotificationEventListener()
    subscribed = False

    def fake_subscribe() -> None:
        nonlocal subscribed
        subscribed = True

    monkeypatch.setattr(listener, "_subscribe_wnf", fake_subscribe)
    monkeypatch.setattr(listener, "_unsubscribe_wnf", lambda: None)

    async def fake_request_access() -> Any:
        return management.UserNotificationListenerAccessStatus.ALLOWED

    class _FakeListenerType:
        @property
        def current(self) -> Any:
            # At this exact point in run(), _loop/_async_stop_event are set,
            # _stopped was already checked once, and loop.is_running() is still False.
            assert listener._loop is not None
            assert not listener._loop.is_running()
            listener.stop()
            return SimpleNamespace(request_access_async=fake_request_access)

    fake_management = SimpleNamespace(
        UserNotificationListener=_FakeListenerType(),
        UserNotificationListenerAccessStatus=management.UserNotificationListenerAccessStatus,
    )
    monkeypatch.setattr(wn_module, "management", fake_management)

    listener.start()
    assert listener.wait(2000), "Listener hung after stop() before run_until_complete()"
    assert listener._stopped is True
    assert listener._loop is None
    assert subscribed is False


def test_stop_during_request_access_exits_without_hanging(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calling stop() while request_access_async() is awaiting wakes/aborts before waiting."""
    events = _DummyEvents()
    monkeypatch.setattr(wn_module, "EventService", lambda: events)
    listener = WindowsNotificationEventListener()
    in_request = threading.Event()
    release_request = threading.Event()
    subscribed = False

    def fake_subscribe() -> None:
        nonlocal subscribed
        subscribed = True

    monkeypatch.setattr(listener, "_subscribe_wnf", fake_subscribe)
    monkeypatch.setattr(listener, "_unsubscribe_wnf", lambda: None)

    async def fake_request_access() -> Any:
        in_request.set()
        while not release_request.is_set():
            await asyncio.sleep(0.005)
        return management.UserNotificationListenerAccessStatus.ALLOWED

    fake_management = SimpleNamespace(
        UserNotificationListener=SimpleNamespace(current=SimpleNamespace(request_access_async=fake_request_access)),
        UserNotificationListenerAccessStatus=management.UserNotificationListenerAccessStatus,
    )
    monkeypatch.setattr(wn_module, "management", fake_management)

    listener.start()
    assert in_request.wait(timeout=2.0)
    listener.stop()
    release_request.set()
    assert listener.wait(2000), "Listener hung after stop() during request_access_async()"
    assert listener._loop is None
    assert subscribed is False


def test_stop_while_watching_wakes_and_exits(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    """Calling stop() while actively watching wakes _wait_for_stop() promptly."""
    events = _DummyEvents()
    monkeypatch.setattr(wn_module, "EventService", lambda: events)
    listener = WindowsNotificationEventListener()
    watching = threading.Event()

    def fake_subscribe() -> None:
        listener._wnf_active = True
        watching.set()

    def fake_unsubscribe() -> None:
        listener._wnf_active = False

    monkeypatch.setattr(listener, "_subscribe_wnf", fake_subscribe)
    monkeypatch.setattr(listener, "_unsubscribe_wnf", fake_unsubscribe)

    async def fake_request_access() -> Any:
        return management.UserNotificationListenerAccessStatus.ALLOWED

    fake_management = SimpleNamespace(
        UserNotificationListener=SimpleNamespace(current=SimpleNamespace(request_access_async=fake_request_access)),
        UserNotificationListenerAccessStatus=management.UserNotificationListenerAccessStatus,
    )
    monkeypatch.setattr(wn_module, "management", fake_management)

    listener.start()
    assert watching.wait(timeout=2.0)
    listener.stop()
    assert listener.wait(2000), "Listener did not wake from _wait_for_stop()"
    assert listener._wnf_active is False
    assert listener._loop is None


def test_stop_before_start_exits_immediately(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    """Calling stop() before run() starts exits immediately during cleanup without touching WinRT."""
    events = _DummyEvents()
    monkeypatch.setattr(wn_module, "EventService", lambda: events)
    listener = WindowsNotificationEventListener()
    monkeypatch.setattr(listener, "_unsubscribe_wnf", lambda: None)

    listener.stop()
    listener.start()
    assert listener.wait(2000)
    assert listener._loop is None


# ---- DND-01: DndService write result & UI divergence guard ----


def test_dnd_service_set_status_returns_false_when_com_object_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    co_init = MagicMock()
    co_uninit = MagicMock()
    monkeypatch.setattr(dnd_api_module, "CoInitialize", co_init)
    monkeypatch.setattr(dnd_api_module, "CoUninitialize", co_uninit)
    monkeypatch.setattr(dnd_api_module, "create_com_object", _make_com_factory(None))

    assert DndService.set_status("priority") is False
    co_init.assert_called_once_with(None)
    co_uninit.assert_called_once_with()


def test_dnd_service_set_status_returns_false_on_com_error(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_settings = MagicMock()
    fake_settings.put_UserSelectedProfile.side_effect = COMError(-2147467259, "E_FAIL", (None, None, None, 0, None))
    monkeypatch.setattr(dnd_api_module, "CoInitialize", _co_init_ok)
    monkeypatch.setattr(dnd_api_module, "CoUninitialize", _co_uninit_noop)
    monkeypatch.setattr(dnd_api_module, "create_com_object", _make_com_factory(fake_settings))

    assert DndService.set_status("alarms") is False
    fake_settings.put_UserSelectedProfile.assert_called_once_with(DndService.MODES["alarms"])


def test_dnd_service_set_status_returns_true_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_settings = MagicMock()
    monkeypatch.setattr(dnd_api_module, "CoInitialize", _co_init_ok)
    monkeypatch.setattr(dnd_api_module, "CoUninitialize", _co_uninit_noop)
    monkeypatch.setattr(dnd_api_module, "create_com_object", _make_com_factory(fake_settings))

    assert DndService.set_status("priority") is True
    fake_settings.put_UserSelectedProfile.assert_called_once_with(DndService.MODES["priority"])


def test_notification_center_keeps_ui_in_sync_when_dnd_write_fails(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _DummyEvents()
    monkeypatch.setattr(center_module, "EventService", lambda: events)
    monkeypatch.setattr(center_module, "_listener", SimpleNamespace(total_notifications=0))
    monkeypatch.setattr(DndService, "initialize_wnf_listener", _noop_init_wnf)
    monkeypatch.setattr(DndService, "get_status", _disabled_status)
    monkeypatch.setattr(dnd_api_module, "CoInitialize", _co_init_ok)
    monkeypatch.setattr(dnd_api_module, "CoUninitialize", _co_uninit_noop)

    center = NotificationCenter()
    try:
        wait(10)
        assert center.property("doNotDisturbAvailable") is True
        assert center.property("doNotDisturb") is False

        changed_count = 0

        def on_changed() -> None:
            nonlocal changed_count
            changed_count += 1

        center.doNotDisturbChanged.connect(on_changed)

        # COM creation returns None -> UI must stay disabled
        monkeypatch.setattr(dnd_api_module, "create_com_object", _make_com_factory(None))
        center.setDoNotDisturb(True)
        assert center.property("doNotDisturb") is False
        assert changed_count == 0

        # COMError on write -> UI must stay disabled
        failing = MagicMock()
        failing.put_UserSelectedProfile.side_effect = COMError(-2147467259, "E_FAIL", (None, None, None, 0, None))
        monkeypatch.setattr(dnd_api_module, "create_com_object", _make_com_factory(failing))
        center.setDoNotDisturb(True)
        assert center.property("doNotDisturb") is False
        assert changed_count == 0

        # Succeeding COM write -> UI updates to priority
        succeeding = MagicMock()
        monkeypatch.setattr(dnd_api_module, "create_com_object", _make_com_factory(succeeding))
        center.setDoNotDisturb(True)
        assert center.property("doNotDisturb") is True
        assert changed_count == 1
    finally:
        sip.delete(center)


def test_do_not_disturb_keeps_ui_in_sync_when_write_fails(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _DummyEvents()
    monkeypatch.setattr(status_module, "EventService", lambda: events)
    monkeypatch.setattr(DndService, "initialize_wnf_listener", _noop_init_wnf)
    monkeypatch.setattr(DndService, "get_status", _disabled_status)
    monkeypatch.setattr(dnd_api_module, "CoInitialize", _co_init_ok)
    monkeypatch.setattr(dnd_api_module, "CoUninitialize", _co_uninit_noop)

    dnd = DoNotDisturb()
    try:
        wait(10)
        assert dnd.property("available") is True
        assert dnd.property("status") == "disabled"

        changed_count = 0

        def on_changed() -> None:
            nonlocal changed_count
            changed_count += 1

        dnd.statusChanged.connect(on_changed)

        # COM write failure via COMError -> setStatus / toggle / cycle must not mutate UI state
        failing = MagicMock()
        failing.put_UserSelectedProfile.side_effect = COMError(-2147467259, "E_FAIL", (None, None, None, 0, None))
        monkeypatch.setattr(dnd_api_module, "create_com_object", _make_com_factory(failing))
        dnd.setStatus("priority")
        dnd.toggle("alarms")
        dnd.cycle()
        assert dnd.property("status") == "disabled"
        assert dnd.property("active") is False
        assert changed_count == 0

        # Succeeding COM write -> updates UI state
        succeeding = MagicMock()
        monkeypatch.setattr(dnd_api_module, "create_com_object", _make_com_factory(succeeding))
        dnd.setStatus("alarms")
        assert dnd.property("status") == "alarms"
        assert dnd.property("active") is True
        assert changed_count == 1
    finally:
        sip.delete(dnd)


# ---- NOTIF-02: WNF callback lock & change_stamp monotonic ordering ----


def test_wnf_callback_rejects_stale_change_stamp(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    events = _DummyEvents()
    monkeypatch.setattr(wn_module, "EventService", lambda: events)
    listener = WindowsNotificationEventListener()
    monkeypatch.setattr(listener, "_schedule_refresh", lambda: None)

    _b1, p1 = _u32_buffer(3)
    _b2, p2 = _u32_buffer(1)
    _b3, p3 = _u32_buffer(5)

    listener._wnf_toast_callback(0, 10, None, None, p1, 4)
    # Out-of-order older stamp must be ignored
    listener._wnf_toast_callback(0, 9, None, None, p2, 4)
    assert listener.total_notifications == 3
    assert events.emitted == [("WindowsNotificationUpdate", (3,))]

    # Newer stamp is accepted
    listener._wnf_toast_callback(0, 11, None, None, p3, 4)
    assert listener.total_notifications == 5
    assert events.emitted == [
        ("WindowsNotificationUpdate", (3,)),
        ("WindowsNotificationUpdate", (5,)),
    ]


def test_wnf_callback_rejects_stale_aba_update_when_newer_count_matches_current(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0 -> 4 (stamp 1) -> 0 (stamp 2) delivered as stamp 2 then stamp 1 must keep count at 0."""
    events = _DummyEvents()
    monkeypatch.setattr(wn_module, "EventService", lambda: events)
    listener = WindowsNotificationEventListener()
    monkeypatch.setattr(listener, "_schedule_refresh", lambda: None)

    _b_new, p_new = _u32_buffer(0)
    _b_stale, p_stale = _u32_buffer(4)

    listener._wnf_toast_callback(0, 2, None, None, p_new, 4)
    listener._wnf_toast_callback(0, 1, None, None, p_stale, 4)

    assert listener.total_notifications == 0
    assert listener._last_wnf_change_stamp == 2
    assert events.emitted == []


def test_wnf_callback_handles_uint32_change_stamp_wraparound(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events = _DummyEvents()
    monkeypatch.setattr(wn_module, "EventService", lambda: events)
    listener = WindowsNotificationEventListener()
    monkeypatch.setattr(listener, "_schedule_refresh", lambda: None)

    _b1, p1 = _u32_buffer(2)
    _b2, p2 = _u32_buffer(7)
    _b3, p3 = _u32_buffer(1)

    listener._wnf_toast_callback(0, 0xFFFFFFFF, None, None, p1, 4)
    listener._wnf_toast_callback(0, 0, None, None, p2, 4)
    # 0xFFFFFFFF is now behind 0 in unsigned 32-bit serial space
    listener._wnf_toast_callback(0, 0xFFFFFFFF, None, None, p3, 4)

    assert listener.total_notifications == 7
    assert listener._last_wnf_change_stamp == 0
    assert events.emitted == [
        ("WindowsNotificationUpdate", (2,)),
        ("WindowsNotificationUpdate", (7,)),
    ]


def test_wnf_callbacks_concurrent_threads_and_refresh_pending_serialized(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    emitted_lock = threading.Lock()
    emitted_counts: list[int] = []

    class _ThreadSafeEvents(_DummyEvents):
        def emit_event(self, event: str, *args: Any) -> None:
            if event == "WindowsNotificationUpdate":
                with emitted_lock:
                    emitted_counts.append(int(args[0]))

    monkeypatch.setattr(wn_module, "EventService", _ThreadSafeEvents)
    listener = WindowsNotificationEventListener()

    submit_calls = 0
    submit_entered = threading.Event()
    allow_submit_return = threading.Event()

    def slow_submit(_fn: Any, *_args: Any) -> bool:
        nonlocal submit_calls
        submit_calls += 1
        submit_entered.set()
        allow_submit_return.wait(timeout=1.0)
        return True

    monkeypatch.setattr(listener, "_submit", slow_submit)

    # Concurrent _schedule_refresh calls must serialize via _refresh_lock and submit once
    refresh_barrier = threading.Barrier(4)

    def call_refresh() -> None:
        refresh_barrier.wait(timeout=2.0)
        listener._schedule_refresh()

    refresh_threads = [threading.Thread(target=call_refresh) for _ in range(4)]
    for t in refresh_threads:
        t.start()
    assert submit_entered.wait(timeout=2.0)
    allow_submit_return.set()
    for t in refresh_threads:
        t.join(timeout=2.0)
    assert submit_calls == 1
    assert listener._refresh_pending is True

    # Concurrent out-of-order WNF callbacks across 12 threads: stamp == count
    monkeypatch.setattr(listener, "_schedule_refresh", lambda: None)
    stamps = [12, 3, 11, 1, 9, 5, 10, 2, 8, 4, 7, 6]
    buffers = [_u32_buffer(s) for s in stamps]
    cb_barrier = threading.Barrier(len(stamps))

    def invoke(stamp: int, ptr: int) -> None:
        cb_barrier.wait(timeout=2.0)
        listener._wnf_toast_callback(0, stamp, None, None, ptr, 4)

    threads = [threading.Thread(target=invoke, args=(s, ptr)) for s, (_buf, ptr) in zip(stamps, buffers, strict=True)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=2.0)

    assert listener.total_notifications == 12
    assert listener._last_wnf_change_stamp == 12
    assert emitted_counts[-1] == 12
    assert emitted_counts == sorted(emitted_counts)
