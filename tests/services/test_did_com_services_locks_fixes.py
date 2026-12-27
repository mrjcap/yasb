# pyright: reportPrivateUsage=false

"""Regression tests for Defense-in-Depth Group 4 (DID-23 through DID-29)."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import threading
import time
from ctypes import HRESULT, POINTER, COMError, c_void_p
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, override
from unittest.mock import MagicMock

import comtypes
import pytest
from comtypes import COMMETHOD, GUID, IUnknown
from PyQt6 import sip
from PyQt6.QtCore import QObject, Qt
from PyQt6.QtGui import QGuiApplication
from winrt.windows.devices.radios import RadioState

from core.services.apps import reader as apps_reader_mod
from core.services.audio_visualizer import loopback as loopback_mod
from core.services.audio_visualizer.levels import _Reader
from core.services.audio_visualizer.loopback import AudioVisualizerCaptureService, UnsupportedFormatError
from core.services.bluetooth import bluetooth_managers
from core.services.bluetooth import monitor as bt_monitor_mod
from core.services.bluetooth.bluetooth_managers import BluetoothManager
from core.services.bluetooth.bluetooth_types import DeviceInfo, DeviceType
from core.services.bluetooth.monitor import BluetoothMonitor
from core.services.brightness import service as brightness_mod
from core.services.brightness.service import BrightnessService, _MonitorInfo
from core.services.dnd import dnd_api as dnd_api_mod
from core.services.dnd.dnd_api import DndService
from core.services.network import wifi as wifi_mod
from core.services.network.connections import ConnectionWatcher
from core.services.network.wifi import RadioWatch
from core.services.network_traffic.monitor import EMPTY_DATA, TrafficSampler
from core.services.notifications import windows_notification as wn_mod
from core.services.notifications.windows_notification import WindowsNotificationEventListener
from core.services.quick_launch import service as ql_service_mod
from core.services.quick_launch.base_provider import BaseProvider, ProviderResult
from core.services.quick_launch.providers import emoji as emoji_mod
from core.services.quick_launch.providers import world_clock as wc_mod
from core.services.quick_launch.service import QuickLaunchService
from core.services.wallpapers import images as wp_images_mod
from core.services.wallpapers import manager as wp_manager_mod
from core.services.wallpapers import thumbnails as wp_thumbs_mod
from core.services.windows_desktops import com as wd_com_mod
from core.services.windows_desktops import service as wd_service_mod
from core.services.windows_desktops.com import DesktopInfo, VirtualDesktopApi
from core.services.windows_desktops.service import WM_TASKBARCREATED, WindowsDesktopService
from core.utils.win32.bindings import combase as combase_mod
from core.utils.win32.bindings import shell32 as shell32_mod
from core.utils.win32.bindings.combase import HSTRING
from core.utils.win32.constants import RPC_E_CHANGED_MODE
from tests.support.network import FakeWatcher

# ---------------------------------------------------------------------------
# DID-23: BrightnessService lock ordering, contrast tracking & policy thread
# ---------------------------------------------------------------------------


def _wait_brightness_writer_idle(svc: BrightnessService, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    waiter = threading.Event()
    while time.monotonic() < deadline:
        with svc._lock:
            if not svc._writing and not svc._in_flight_writes and not svc._in_flight_contrast_writes:
                return
        waiter.wait(0.005)
    raise AssertionError("Timed out waiting for BrightnessService writer to drain")


def test_did23_contrast_emit_releases_lock_and_ignores_transient_none(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = BrightnessService()
    svc._running = True
    hmon = 701
    mon = _MonitorInfo(hmon)
    mon.tested = True
    mon.supports_ddc = True
    mon.brightness = 50
    mon.reported = True
    mon.contrast_tested = True
    mon.supports_contrast = True
    mon.contrast = 60
    svc._monitors[hmon] = mon

    emitted: list[tuple[int, object, bool]] = []

    def on_contrast(h: int, val: object) -> None:
        lock_free = svc._lock.acquire(blocking=False)
        if lock_free:
            svc._lock.release()
        emitted.append((h, val, lock_free))

    svc.contrast_changed.connect(on_contrast, Qt.ConnectionType.DirectConnection)

    contrast_reads = iter([75, None])

    def fake_read_brightness(_h: int) -> int:
        return 50

    def fake_vcp_read(_h: int, code: int) -> int | None:
        if code == brightness_mod.VCP_CONTRAST:
            return next(contrast_reads)
        return 50

    monkeypatch.setattr(svc, "_read_brightness", fake_read_brightness)
    monkeypatch.setattr(svc, "_vcp_read", fake_vcp_read)

    # First refresh updates contrast to 75 and emits outside _lock.
    svc._refresh_monitor(hmon)
    assert svc.get_contrast(hmon) == 75
    assert emitted == [(hmon, 75, True)]

    # Transient None from DDC must NOT overwrite contrast with None or emit.
    svc._refresh_monitor(hmon)
    assert svc.get_contrast(hmon) == 75
    assert svc.supports_contrast(hmon) is True
    assert emitted == [(hmon, 75, True)]


def test_did23_contrast_write_gen_and_in_flight_prevent_poll_clobber(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = BrightnessService()
    svc._running = True
    hmon = 702
    mon = _MonitorInfo(hmon)
    mon.tested = True
    mon.supports_ddc = True
    mon.brightness = 50
    mon.reported = True
    mon.contrast_tested = True
    mon.supports_contrast = True
    mon.contrast = 40
    svc._monitors[hmon] = mon

    read_entered = threading.Event()
    release_read = threading.Event()
    written: list[tuple[int, int, int]] = []

    def fake_read_brightness(_h: int) -> int:
        return 50

    def fake_vcp_read(_h: int, code: int) -> int | None:
        if code == brightness_mod.VCP_CONTRAST:
            read_entered.set()
            assert release_read.wait(2.0)
            return 40  # stale pre-write value
        return 50

    def fake_vcp_write(h: int, code: int, val: int) -> bool:
        written.append((h, code, val))
        return True

    monkeypatch.setattr(svc, "_read_brightness", fake_read_brightness)
    monkeypatch.setattr(svc, "_vcp_read", fake_vcp_read)
    monkeypatch.setattr(svc, "_vcp_write", fake_vcp_write)

    poll_thread = threading.Thread(target=svc._refresh_monitor, args=(hmon,), daemon=True)
    poll_thread.start()
    assert read_entered.wait(2.0)

    # User changes contrast while poll read is in flight, and write finishes completely.
    svc.set_contrast(hmon, 85)
    _wait_brightness_writer_idle(svc)
    assert written == [(hmon, brightness_mod.VCP_CONTRAST, 85)]

    release_read.set()
    poll_thread.join(timeout=2.0)
    assert not poll_thread.is_alive()
    assert svc.get_contrast(hmon) == 85

    # Also verify _refresh_monitor skips contrast read while _vcp_write is in flight.
    write_entered = threading.Event()
    release_write = threading.Event()
    contrast_read_called = False

    def blocking_write(_h: int, _code: int, _val: int) -> bool:
        write_entered.set()
        assert release_write.wait(2.0)
        return True

    def failing_read(_h: int, code: int) -> int | None:
        nonlocal contrast_read_called
        if code == brightness_mod.VCP_CONTRAST:
            contrast_read_called = True
        return 20

    monkeypatch.setattr(svc, "_vcp_write", blocking_write)
    monkeypatch.setattr(svc, "_vcp_read", failing_read)

    svc.set_contrast(hmon, 92)
    assert write_entered.wait(2.0)
    with svc._lock:
        assert hmon in svc._in_flight_contrast_writes
    svc._refresh_monitor(hmon)
    assert not contrast_read_called
    assert svc.get_contrast(hmon) == 92

    release_write.set()
    _wait_brightness_writer_idle(svc)
    with svc._lock:
        assert hmon not in svc._in_flight_contrast_writes


def test_did23_claim_scheme_owner_probes_outside_lock_and_detect_guards_stop(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = BrightnessService()
    svc._running = True
    hmon = 703
    mon = _MonitorInfo(hmon)
    mon.device = r"\\.\DISPLAY1"
    svc._monitors[hmon] = mon

    lock_free_during_probe: list[bool] = []
    emitted: list[tuple[int, object]] = []

    def on_brightness(h: int, v: object) -> None:
        emitted.append((h, v))

    svc.brightness_changed.connect(on_brightness, Qt.ConnectionType.DirectConnection)

    def fake_query(_dev: str) -> SimpleNamespace:
        return SimpleNamespace(monitor_name="Panel", connection_type="INTERNAL", is_internal=True)

    def fake_test_ddc(_h: int) -> bool:
        return False

    probe_calls = 0

    def fake_get_scheme() -> int | None:
        nonlocal probe_calls
        probe_calls += 1
        free = svc._lock.acquire(blocking=False)
        if free:
            svc._lock.release()
        lock_free_during_probe.append(free)
        if probe_calls == 2:
            # Stop the service before the second read finishes -> emit must be skipped.
            svc._running = False
        return 66

    monkeypatch.setattr(brightness_mod, "query_display", fake_query)
    monkeypatch.setattr(svc, "_test_ddc", fake_test_ddc)
    monkeypatch.setattr(brightness_mod, "get_scheme_brightness", fake_get_scheme)

    svc._detect_capabilities_parallel()
    assert lock_free_during_probe == [True, True]
    assert svc._scheme_owner == hmon
    assert emitted == []


def test_did23_policy_loop_exits_cleanly_when_stopped_before_get_message(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = BrightnessService()
    svc._running = True

    in_register = threading.Event()
    release_register = threading.Event()
    get_message_called = False
    unregistered: list[int] = []
    destroyed: list[int] = []

    def fake_register_class(_wc: Any) -> int:
        return 1

    def fake_create_window(*_a: Any) -> int:
        return 4242

    def fake_register_notify(_h: Any, _g: Any, _f: Any) -> int:
        in_register.set()
        release_register.wait(2.0)
        return 9999

    def fake_get_message(*_a: Any) -> int:
        nonlocal get_message_called
        get_message_called = True
        return 0

    def fake_translate(*_a: Any) -> int:
        return 1

    def fake_dispatch(*_a: Any) -> int:
        return 0

    def fake_unregister(h: int) -> None:
        unregistered.append(h)

    def fake_destroy(h: int) -> None:
        destroyed.append(h)

    def fake_post_thread(*_a: Any) -> int:
        return 1

    fake_user32 = SimpleNamespace(
        RegisterClassW=fake_register_class,
        CreateWindowExW=fake_create_window,
        RegisterPowerSettingNotification=fake_register_notify,
        GetMessageW=fake_get_message,
        TranslateMessage=fake_translate,
        DispatchMessageW=fake_dispatch,
        UnregisterPowerSettingNotification=fake_unregister,
        DestroyWindow=fake_destroy,
        PostThreadMessageW=fake_post_thread,
    )
    monkeypatch.setattr(brightness_mod, "user32", fake_user32)

    policy_thread = threading.Thread(target=svc._policy_message_loop, daemon=True)
    with svc._lock:
        svc._policy_thread = policy_thread
    policy_thread.start()
    assert in_register.wait(2.0)

    # _policy_thread_id must NOT be published yet while still registering.
    with svc._lock:
        assert svc._policy_thread_id == 0

    stop_thread = threading.Thread(target=svc._stop, daemon=True)
    stop_thread.start()
    time.sleep(0.05)
    release_register.set()

    stop_thread.join(timeout=2.0)
    policy_thread.join(timeout=2.0)
    assert not stop_thread.is_alive()
    assert not policy_thread.is_alive()
    assert not get_message_called
    assert unregistered == [9999]
    assert destroyed == [4242]
    assert svc._policy_thread_id == 0


# ---------------------------------------------------------------------------
# DID-24: WindowsNotification WNF lock release & DndService CoInitialize balance
# ---------------------------------------------------------------------------


def test_did24_wnf_callback_releases_lock_before_emit_and_handles_reentrant_callback(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    emitted: list[tuple[int, bool]] = []
    reentered = False
    buf_reenter = ctypes.c_uint32(9)
    listener_holder: list[WindowsNotificationEventListener] = []

    class _ProbingEvents:
        def register_event(self, _event: str, _signal: Any) -> None:
            pass

        def unregister_event(self, _event: str, _signal: Any) -> None:
            pass

        def emit_event(self, event: str, count: int) -> None:
            nonlocal reentered
            if event != "WindowsNotificationUpdate":
                return
            listener = listener_holder[0]
            lock_free = listener._wnf_lock.acquire(blocking=False)
            if lock_free:
                listener._wnf_lock.release()
            emitted.append((count, lock_free))
            if not reentered:
                reentered = True
                # Re-entrant callback on the same thread must NOT deadlock.
                listener._wnf_toast_callback(0, 2, None, None, ctypes.addressof(buf_reenter), 4)

    monkeypatch.setattr(wn_mod, "EventService", _ProbingEvents)
    listener = WindowsNotificationEventListener()
    listener_holder.append(listener)
    monkeypatch.setattr(listener, "_schedule_refresh", lambda: None)

    buf1 = ctypes.c_uint32(4)
    listener._wnf_toast_callback(0, 1, None, None, ctypes.addressof(buf1), 4)

    assert emitted == [(4, True), (9, True)]
    assert listener.total_notifications == 9


@pytest.mark.parametrize(("hr", "expected_uninit"), [(0, 1), (1, 1), (RPC_E_CHANGED_MODE, 0)])
def test_did24_dnd_balances_couninitialize_with_coinitialize_hr(
    monkeypatch: pytest.MonkeyPatch, hr: int, expected_uninit: int
) -> None:
    uninit_calls = 0

    def fake_coinit(_reserved: None = None) -> int:
        return hr

    def fake_couninit() -> None:
        nonlocal uninit_calls
        uninit_calls += 1

    fake_settings = MagicMock()

    def fake_create_com(*_a: Any) -> MagicMock:
        return fake_settings

    def fake_get_profile(_s: Any) -> str:
        return "Microsoft.QuietHoursProfile.PriorityOnly"

    monkeypatch.setattr(dnd_api_mod, "CoInitialize", fake_coinit)
    monkeypatch.setattr(dnd_api_mod, "CoUninitialize", fake_couninit)
    monkeypatch.setattr(dnd_api_mod, "create_com_object", fake_create_com)
    monkeypatch.setattr(dnd_api_mod, "get_user_selected_profile", fake_get_profile)

    assert DndService.get_status() == "priority"
    assert uninit_calls == expected_uninit

    uninit_calls = 0
    assert DndService.set_status("alarms") is True
    assert uninit_calls == expected_uninit


# ---------------------------------------------------------------------------
# DID-25: RadioWatch lock discipline & TrafficSampler.stop() join
# ---------------------------------------------------------------------------


def test_did25_radio_watch_start_does_not_hold_lock_across_winrt_or_notify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_states: list[tuple[str, bool]] = []
    notified: list[tuple[str, bool]] = []
    watch_holder: list[RadioWatch] = []

    def check_lock(tag: str) -> None:
        w = watch_holder[0]
        free = w._lock.acquire(blocking=False)
        if free:
            w._lock.release()
        lock_states.append((tag, free))

    class _ProbingRadio:
        def __init__(self, *, fire_sync: bool = False) -> None:
            self._state = RadioState.ON
            self._fire_sync = fire_sync
            self.removed: list[int] = []

        @property
        def state(self) -> RadioState:
            check_lock("state")
            return self._state

        def add_state_changed(self, handler: Any) -> int:
            check_lock("add_state_changed")
            if self._fire_sync:
                self._state = RadioState.OFF
                handler(self, None)
            return 77

        def remove_state_changed(self, token: int) -> None:
            self.removed.append(token)

    def on_state(on: bool) -> None:
        check_lock("on_state")
        notified.append(("state", on))

    def on_initial(on: bool) -> None:
        check_lock("on_initial")
        notified.append(("initial", on))

    # Case 1: Normal start never holds _lock across add_state_changed, state, or on_initial.
    radio1 = _ProbingRadio(fire_sync=False)
    monkeypatch.setattr(wifi_mod, "wifi_radio", lambda: radio1)
    watch1 = RadioWatch(on_state, on_initial=on_initial)
    watch_holder[:] = [watch1]
    watch1.start()
    assert all(free for _, free in lock_states), f"Lock held during WinRT/notify: {lock_states}"
    assert notified == [("initial", True)]
    watch1.stop()
    assert radio1.removed == [77]

    # Case 2: Synchronous callback during add_state_changed does not deadlock and skips stale on_initial.
    lock_states.clear()
    notified.clear()
    radio2 = _ProbingRadio(fire_sync=True)
    monkeypatch.setattr(wifi_mod, "wifi_radio", lambda: radio2)
    watch2 = RadioWatch(on_state, on_initial=on_initial)
    watch_holder[:] = [watch2]
    watch2.start()
    assert all(free for _, free in lock_states), f"Lock held during sync callback: {lock_states}"
    assert notified == [("state", False)]
    watch2.stop()
    assert radio2.removed == [77]


def test_did25_traffic_sampler_stop_joins_worker_during_stop(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ConnectionWatcher, "instance", lambda: FakeWatcher())
    sampled = threading.Event()

    def fast_sample(_reset: bool) -> tuple[None, dict[str, Any]]:
        sampled.set()
        return None, EMPTY_DATA

    sampler = TrafficSampler()
    monkeypatch.setattr(sampler, "_sample", fast_sample)
    try:
        sampler.subscribe(1, 5000)
        assert sampled.wait(2.0)
        worker = sampler._thread
        assert worker is not None and worker.is_alive()

        sampler.stop()
        assert not worker.is_alive(), "TrafficSampler.stop() did not join worker thread"
    finally:
        sip.delete(sampler)


# ---------------------------------------------------------------------------
# DID-26: WindowsDesktops COM balance, PWSTR free, HSTRING outparam & msg cleanup
# ---------------------------------------------------------------------------


def test_did26_service_thread_balances_com_once_and_unregisters_taskbar_message(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    def fake_coinit_ex(_reserved: Any, _flags: int) -> int:
        events.append("coinit")
        return 0

    def fake_couninit() -> None:
        events.append("couninit")

    class _TrackingApi:
        def list_desktops(self) -> list[DesktopInfo]:
            # Call _init_com repeatedly like ensure() after reset() -> must NOT call CoInitializeEx again!
            wd_com_mod._init_com()
            wd_com_mod._init_com()
            return [DesktopInfo(1, "g1", "One")]

        def current_guid(self) -> str:
            return "g1"

        def populated_guids(self) -> frozenset[str]:
            return frozenset()

        def reset(self) -> None:
            events.append("api.reset")

    registered_msgs: list[tuple[int, Any]] = []
    removed_msgs: list[tuple[int, Any]] = []

    def fake_reg_msg(m: int, h: Any) -> None:
        registered_msgs.append((m, h))

    def fake_rem_msg(m: int, h: Any) -> None:
        removed_msgs.append((m, h))

    monkeypatch.setattr(wd_service_mod, "ole32", SimpleNamespace(CoInitializeEx=fake_coinit_ex))
    monkeypatch.setattr(wd_com_mod, "ole32", SimpleNamespace(CoInitializeEx=fake_coinit_ex))
    monkeypatch.setattr(wd_service_mod, "CoUninitialize", fake_couninit)
    monkeypatch.setattr(wd_service_mod, "get_api", lambda: _TrackingApi())
    monkeypatch.setattr(wd_service_mod, "window_message", fake_reg_msg)
    monkeypatch.setattr(wd_service_mod, "remove_window_message", fake_rem_msg)

    WindowsDesktopService._instance = None
    WindowsDesktopService._init_done = False
    svc = WindowsDesktopService()
    try:
        assert registered_msgs == [(WM_TASKBARCREATED, svc._on_taskbar_created)]

        # Calling reset + _init_com again on the service thread must still never re-call CoInitializeEx.
        def reset_and_reinit() -> None:
            svc._api.reset()
            wd_com_mod._init_com()

        svc._call_in_thread(reset_and_reinit, 2.0)
    finally:
        try:
            qapp.aboutToQuit.disconnect(svc._stop_thread)
        except TypeError:
            pass
        svc._stop_thread()
        sip.delete(svc)
        WindowsDesktopService._instance = None
        WindowsDesktopService._init_done = False

    assert removed_msgs == [(WM_TASKBARCREATED, svc._on_taskbar_created)]
    assert events.count("coinit") == 1
    assert events.count("couninit") == 1
    assert events[-2:] == ["api.reset", "couninit"]


def test_did26_app_id_frees_cotaskmem_pwstr_and_handles_null(monkeypatch: pytest.MonkeyPatch) -> None:
    freed: list[int] = []

    def spy_free(addr: Any) -> None:
        freed.append(int(addr))

    monkeypatch.setattr(wd_com_mod, "CoTaskMemFree", spy_free)

    buf = ctypes.create_unicode_buffer("Microsoft.WindowsTerminal_8wekyb3d8bbwe!App")
    addr = ctypes.addressof(buf)
    api = VirtualDesktopApi()

    view = SimpleNamespace(GetAppUserModelId=lambda: addr)
    assert api._app_id(view) == "Microsoft.WindowsTerminal_8wekyb3d8bbwe!App"
    assert freed == [addr]

    # Null pointer returns None without calling CoTaskMemFree.
    freed.clear()
    null_view = SimpleNamespace(GetAppUserModelId=lambda: 0)
    assert api._app_id(null_view) is None
    assert freed == []


def test_did26_hstring_outparam_frees_handle_via_windows_delete_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted: list[int | None] = []
    real_delete = combase_mod.WindowsDeleteString

    def spy_delete(raw: int | None) -> int:
        deleted.append(raw)
        return real_delete(raw)

    monkeypatch.setattr(combase_mod, "WindowsDeleteString", spy_delete)

    class _IFakeDesktop(IUnknown):
        _iid_ = GUID("{99999999-1111-2222-3333-444444444444}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetName", (["out"], POINTER(HSTRING), "pName")),
            COMMETHOD([], HRESULT, "GetEmpty", (["out"], POINTER(HSTRING), "pEmpty")),
        ]

        if TYPE_CHECKING:

            def GetName(self) -> str: ...
            def GetEmpty(self) -> str: ...

    allocated: list[int] = []

    class _FakeDesktopImpl(comtypes.COMObject):
        _com_interfaces_ = [_IFakeDesktop]

        def _IFakeDesktop_GetName(self, this: Any, pName: Any) -> int:
            raw = c_void_p()
            text = "Work Desktop"
            encoded = text.encode("utf-16-le") + b"\x00\x00"
            combase_mod.WindowsCreateString(encoded, len(text), ctypes.byref(raw))
            assert raw.value is not None
            allocated.append(raw.value)
            ctypes.cast(pName, POINTER(c_void_p))[0] = raw.value
            return 0

        def _IFakeDesktop_GetEmpty(self, this: Any, pEmpty: Any) -> int:
            ctypes.cast(pEmpty, POINTER(c_void_p))[0] = 0
            return 0

    proxy: Any = _FakeDesktopImpl().QueryInterface(_IFakeDesktop)
    name: str = proxy.GetName()
    assert name == "Work Desktop"
    assert len(allocated) == 1
    assert deleted == allocated

    deleted.clear()
    assert proxy.GetEmpty() == ""
    assert deleted == []

    # Input HSTRING round-trip still works and frees when collected.
    inp = HSTRING("RoundTrip")
    assert str(inp) == "RoundTrip"
    raw_in = inp.value
    assert raw_in is not None
    del inp
    assert raw_in in deleted


# ---------------------------------------------------------------------------
# DID-27: Wallpapers IDesktopWallpaper PWSTR free, COM balance & ScanSignals
# ---------------------------------------------------------------------------


def test_did27_wallpaper_helpers_free_cotaskmem_and_handle_null(monkeypatch: pytest.MonkeyPatch) -> None:
    freed: list[int] = []

    def spy_free(addr: Any) -> None:
        freed.append(int(addr))

    monkeypatch.setattr(shell32_mod, "CoTaskMemFree", spy_free)

    wp_buf = ctypes.create_unicode_buffer(r"C:\Walls\sky.png")
    mon_buf = ctypes.create_unicode_buffer(r"\\?\DISPLAY#MON0")
    wp_addr = ctypes.addressof(wp_buf)
    mon_addr = ctypes.addressof(mon_buf)

    class _PtrDesktop:
        def GetWallpaper(self, _m: str | None) -> int | None:
            return wp_addr

        def GetMonitorDevicePathAt(self, _i: int) -> int | None:
            return mon_addr

    class _NullDesktop:
        def GetWallpaper(self, _m: str | None) -> int | None:
            return None

        def GetMonitorDevicePathAt(self, _i: int) -> int | None:
            return 0

    fake_desktop: Any = _PtrDesktop()
    assert shell32_mod.get_desktop_wallpaper(fake_desktop, None) == r"C:\Walls\sky.png"
    assert shell32_mod.get_monitor_device_path_at(fake_desktop, 0) == r"\\?\DISPLAY#MON0"
    assert freed == [wp_addr, mon_addr]

    freed.clear()
    null_desktop: Any = _NullDesktop()
    assert shell32_mod.get_desktop_wallpaper(null_desktop, None) == ""
    assert shell32_mod.get_monitor_device_path_at(null_desktop, 0) == ""
    assert freed == []


@pytest.mark.parametrize(("hr", "expect_uninit"), [(0, True), (RPC_E_CHANGED_MODE, False)])
def test_did27_wallpaper_com_releases_desktop_before_couninit(
    monkeypatch: pytest.MonkeyPatch, hr: int, expect_uninit: bool
) -> None:
    events: list[str] = []

    class _TrackedDesktop:
        def GetWallpaper(self, _monitor: str | None) -> str:
            return r"C:\wall.png"

        def GetMonitorDevicePathCount(self) -> int:
            return 1

        def GetMonitorDevicePathAt(self, _index: int) -> str:
            return "mon-0"

        def __del__(self) -> None:
            events.append("desktop_del")

    def fake_coinit() -> int:
        events.append("coinit")
        return hr

    def fake_couninit() -> None:
        events.append("couninit")

    def fake_create_object(*_a: Any, **_k: Any) -> _TrackedDesktop:
        return _TrackedDesktop()

    def fake_monitor_from_rect(_r: Any) -> int:
        return 1

    def fake_get_monitor_info(_h: Any) -> SimpleNamespace:
        return SimpleNamespace(szDevice=r"\\.\DISPLAY1")

    def fake_enum_devices(*_a: Any) -> SimpleNamespace:
        return SimpleNamespace(DeviceID="mon-0")

    monkeypatch.setattr(wp_images_mod, "CoInitialize", fake_coinit)
    monkeypatch.setattr(wp_images_mod, "CoUninitialize", fake_couninit)
    monkeypatch.setattr(wp_images_mod.comtypes.client, "CreateObject", fake_create_object)
    monkeypatch.setattr(wp_images_mod, "MonitorFromRect", fake_monitor_from_rect)
    monkeypatch.setattr(wp_images_mod, "GetMonitorInfo", fake_get_monitor_info)
    monkeypatch.setattr(wp_images_mod, "EnumDisplayDevices", fake_enum_devices)

    res = wp_images_mod.current_wallpapers({"Screen1": (0, 0, 100, 100)})
    assert res == {"Screen1": r"C:\wall.png"}
    if expect_uninit:
        assert events == ["coinit", "desktop_del", "couninit"]
    else:
        assert events == ["coinit", "desktop_del"]

    # Manager contextmanager path
    events.clear()
    monkeypatch.setattr(wp_manager_mod, "CoInitialize", fake_coinit)
    monkeypatch.setattr(wp_manager_mod, "CoUninitialize", fake_couninit)
    monkeypatch.setattr(wp_manager_mod.comtypes.client, "CreateObject", fake_create_object)

    assert wp_manager_mod.WallpaperManager.monitor_ids() == ["mon-0"]
    if expect_uninit:
        assert events == ["coinit", "desktop_del", "couninit"]
    else:
        assert events == ["coinit", "desktop_del"]


def test_did27_folder_scanner_deletes_signals_later_on_early_and_normal_exit(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(wp_thumbs_mod, "prune", lambda: None)

    # Early exit via stop_event
    stop_early = threading.Event()
    stop_early.set()
    scanner_early = wp_images_mod.FolderScanner([str(tmp_path)], {}, stop_event=stop_early)
    assert sip.ispyowned(scanner_early.signals) is True
    scanner_early.run()
    # Calling deleteLater() transfers ownership to C++ (sip.ispyowned becomes False).
    assert sip.ispyowned(scanner_early.signals) is False

    # Normal exit
    scanner_normal = wp_images_mod.FolderScanner([str(tmp_path)], {})
    assert sip.ispyowned(scanner_normal.signals) is True
    scanner_normal.run()
    assert sip.ispyowned(scanner_normal.signals) is False


# ---------------------------------------------------------------------------
# DID-28: Apps reader COM proxy release, QL provider shutdown & atomic pins
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raise_mid_iter", [False, True])
def test_did28_read_all_apps_releases_dispatch_proxies_before_couninit(
    monkeypatch: pytest.MonkeyPatch, raise_mid_iter: bool
) -> None:
    events: list[str] = []

    class _TrackedItem:
        Path = "App.Test!Id"
        Name = "TestApp"

        def __del__(self) -> None:
            events.append("item_del")

    class _TrackedCollection:
        def __iter__(self) -> Any:
            yield _TrackedItem()
            if raise_mid_iter:
                raise RuntimeError("simulated shell failure")

        def __del__(self) -> None:
            events.append("collection_del")

    class _TrackedShell:
        def NameSpace(self, _folder: str) -> Any:
            return SimpleNamespace(Items=lambda: _TrackedCollection())

        def __del__(self) -> None:
            events.append("shell_del")

    def fake_coinit() -> int:
        events.append("coinit")
        return 0

    def fake_couninit() -> None:
        events.append("couninit")

    def fake_dispatch(_progid: str) -> _TrackedShell:
        return _TrackedShell()

    monkeypatch.setattr(apps_reader_mod, "CoInitialize", fake_coinit)
    monkeypatch.setattr(apps_reader_mod, "CoUninitialize", fake_couninit)
    monkeypatch.setattr(apps_reader_mod, "create_dispatch", fake_dispatch)

    if raise_mid_iter:
        with pytest.raises(RuntimeError, match="simulated shell failure"):
            apps_reader_mod._read_all_apps()
    else:
        apps = apps_reader_mod._read_all_apps()
        assert len(apps) == 1 and apps[0].name == "TestApp"

    assert "couninit" in events
    uninit_idx = events.index("couninit")
    assert events.index("item_del") < uninit_idx
    assert events.index("collection_del") < uninit_idx
    assert events.index("shell_del") < uninit_idx


def test_did28_quick_launch_configure_providers_shuts_down_replaced_providers(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutdown_log: list[str] = []
    created_count = 0

    class _ProviderA(BaseProvider):
        name = "alpha"

        def __init__(self, config: dict[str, Any] | None = None) -> None:
            super().__init__(config)
            nonlocal created_count
            created_count += 1
            self._id = created_count

        @override
        def get_results(self, text: str, **kwargs: Any) -> list[ProviderResult]:
            return []

        @override
        def execute(self, result: ProviderResult) -> bool | None:
            return True

        @override
        def shutdown(self) -> None:
            shutdown_log.append(f"alpha-{self._id}")
            super().shutdown()

    class _ProviderB(_ProviderA):
        name = "beta"

        @override
        def shutdown(self) -> None:
            shutdown_log.append(f"beta-{self._id}")
            raise RuntimeError("boom during shutdown")

    monkeypatch.setattr(ql_service_mod, "PROVIDER_REGISTRY", {"alpha": _ProviderA, "beta": _ProviderB})
    prev = QuickLaunchService._instance
    QuickLaunchService._instance = None
    svc = QuickLaunchService()
    try:
        svc.configure_providers({"alpha": {"enabled": True}, "beta": {"enabled": True}})
        assert len(svc.providers) == 2
        assert shutdown_log == []

        # Reconfiguring shuts down every replaced provider before instantiating new ones.
        svc.configure_providers({"alpha": {"enabled": True, "priority": 5}, "beta": {"enabled": False}})
        assert shutdown_log == ["alpha-1", "beta-2"]
        assert len(svc.providers) == 1
        assert svc.providers[0].name == "alpha"
    finally:
        svc._stop_workers()
        QuickLaunchService._instance = prev


def test_did28_emoji_and_world_clock_pins_atomic_and_thread_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    emoji_file = tmp_path / "emoji_pins.json"
    wc_file = tmp_path / "world_clock_pins.json"
    emoji_entries: list[dict[str, Any]] = [
        {"emoji": f"E{i}", "name": f"emoji_{i}", "group": "Test", "aliases": [], "tags": []} for i in range(40)
    ]
    monkeypatch.setattr(emoji_mod, "_PINNED_FILE", str(emoji_file))
    monkeypatch.setattr(wc_mod, "_PINNED_FILE", str(wc_file))
    monkeypatch.setattr(emoji_mod, "_emoji_data", emoji_entries)

    replace_targets: list[Path] = []
    real_replace = os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        replace_targets.append(Path(dst))
        real_replace(src, dst)

    def fail_replace(_src: Any, _dst: Any) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", spy_replace)

    ep = emoji_mod.EmojiProvider({"prefix": ":"})
    ep.pin_emoji("E1", "emoji_1")
    assert emoji_file in replace_targets
    assert json.loads(emoji_file.read_text(encoding="utf-8")) == {"E1": "emoji_1"}
    assert not list(tmp_path.glob("*.tmp"))

    wp = wc_mod.WorldClockProvider({"prefix": "tz"})
    wp.execute_context_menu_action(
        "toggle_pin",
        ProviderResult(title="Tokyo", provider="world_clock", action_data={"city": "Tokyo"}),
    )
    assert wc_file in replace_targets
    assert json.loads(wc_file.read_text(encoding="utf-8")) == ["Tokyo"]
    assert not list(tmp_path.glob("*.tmp"))

    # Atomic preservation on os.replace failure: existing JSON intact and no leftover .tmp files.
    monkeypatch.setattr(os, "replace", fail_replace)
    ep.pin_emoji("E2", "emoji_2")
    wp.execute_context_menu_action(
        "toggle_pin",
        ProviderResult(title="London", provider="world_clock", action_data={"city": "London"}),
    )
    assert json.loads(emoji_file.read_text(encoding="utf-8")) == {"E1": "emoji_1"}
    assert json.loads(wc_file.read_text(encoding="utf-8")) == ["Tokyo"]
    assert not list(tmp_path.glob("*.tmp"))

    # Concurrent mutations + get_results must never raise dictionary/list changed size errors.
    monkeypatch.setattr(os, "replace", real_replace)
    errors: list[BaseException] = []
    stop = threading.Event()

    def mutate_pins() -> None:
        try:
            for i in range(50):
                ep.pin_emoji(f"E{i % 10}", f"emoji_{i % 10}")
                ep.unpin_emoji(f"E{(i + 5) % 10}")
                wp.execute_context_menu_action(
                    "toggle_pin",
                    ProviderResult(title="Paris", provider="world_clock", action_data={"city": "Paris"}),
                )
        except BaseException as exc:
            errors.append(exc)
        finally:
            stop.set()

    def read_results() -> None:
        try:
            while not stop.is_set():
                ep.get_results(":")
                ep.get_results(": emoji")
                wp.get_results("tz")
                wp.get_results("tz par")
        except BaseException as exc:
            errors.append(exc)

    writer = threading.Thread(target=mutate_pins)
    readers = [threading.Thread(target=read_results) for _ in range(2)]
    for t in readers:
        t.start()
    writer.start()
    writer.join(timeout=10.0)
    for t in readers:
        t.join(timeout=10.0)
    assert errors == []


# ---------------------------------------------------------------------------
# DID-29: AudioVisualizer loopback/levels & Bluetooth multi-bar pending direction
# ---------------------------------------------------------------------------


def test_did29_loopback_pick_device_and_open_endpoint_commit_semantics(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeDev:
        def __init__(self, dev_id: str) -> None:
            self._id = dev_id

        def GetId(self) -> str:
            return self._id

    class _FakeCollection:
        def __init__(self, dev: _FakeDev) -> None:
            self._dev = dev

        def GetCount(self) -> int:
            return 1

        def Item(self, _index: int) -> _FakeDev:
            return self._dev

    class _FakeEnum:
        def __init__(self, dev: _FakeDev) -> None:
            self._dev = dev

        def EnumAudioEndpoints(self, _flow: int, _state: int) -> _FakeCollection:
            return _FakeCollection(self._dev)

        def GetDefaultAudioEndpoint(self, _flow: int, _role: int) -> _FakeDev:
            return self._dev

    def fake_friendly(_dev: Any) -> str:
        return "Studio Monitor"

    svc = AudioVisualizerCaptureService(source="Studio Monitor")
    try:
        dev = _FakeDev("DEV-STUDIO")
        enum = _FakeEnum(dev)
        monkeypatch.setattr(loopback_mod, "_friendly_name", fake_friendly)

        # _pick_device returns (device, endpoint) WITHOUT mutating self._endpoint.
        svc._endpoint = (None, True)
        picked_dev, picked_ep = svc._pick_device(enum)  # type: ignore[arg-type]
        assert picked_dev is dev
        assert picked_ep == ("DEV-STUDIO", False)
        assert svc.endpoint == (None, True)

        # COMError during _WasapiLoopbackClient keeps endpoint at (None, True) and waiting_for_source True.
        monkeypatch.setattr(loopback_mod.AudioUtilities, "GetDeviceEnumerator", lambda: enum)

        def fail_com(_d: Any, _ev: int) -> Any:
            raise COMError(-2004287484, "AUDCLNT_E_DEVICE_INVALIDATED", (None, None, None, 0, None))

        monkeypatch.setattr(loopback_mod, "_WasapiLoopbackClient", fail_com)
        assert svc._open() is None
        assert svc.endpoint == (None, True)
        assert svc.waiting_for_source is True

        # UnsupportedFormatError commits the rejected endpoint so watcher tracks that device.
        def fail_format(_d: Any, _ev: int) -> Any:
            raise UnsupportedFormatError("bad format")

        monkeypatch.setattr(loopback_mod, "_WasapiLoopbackClient", fail_format)
        assert svc._open() is None
        assert svc.endpoint == ("DEV-STUDIO", False)
        assert svc._format_rejected is True

        # Successful open commits endpoint.
        svc._format_rejected = False
        fake_client = SimpleNamespace(sample_rate=48000, format_summary="48k float")

        def make_client(_d: Any, _e: int) -> SimpleNamespace:
            return fake_client

        monkeypatch.setattr(loopback_mod, "_WasapiLoopbackClient", make_client)
        assert svc._open() is fake_client
        assert svc.endpoint == ("DEV-STUDIO", False)
    finally:
        svc.shutdown()


def test_did29_attach_bool_reader_guard_and_ensure_thread_watcher_cleanup(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = AudioVisualizerCaptureService(source="test-did29-attach")
    try:
        # 1. attach() returns False when prior thread is still exiting -> _Reader stays detached.
        release_old = threading.Event()
        old_thread = threading.Thread(target=release_old.wait, args=(5.0,), daemon=True)
        old_thread.start()
        try:
            with svc._lock:
                svc._running = False
                svc._thread = old_thread

            detach_calls: list[tuple[Any, ...]] = []

            def spy_detach(*args: Any) -> None:
                detach_calls.append(args)

            monkeypatch.setattr(svc, "detach", spy_detach)
            reader = _Reader(svc, 60, frozenset({"average"}))
            reader.attach(True)
            assert reader.attached is False
            reader.detach()
            assert detach_calls == []
        finally:
            release_old.set()
            old_thread.join(timeout=2.0)
            with svc._lock:
                svc._thread = None

        # 2. _ensure_thread() unregisters watcher if second lock check aborts or start() raises.
        watcher_ops: list[str] = []
        racer_holder: list[tuple[threading.Thread, threading.Event]] = []

        def reg_watcher_and_race() -> None:
            watcher_ops.append("register")
            release_racer = threading.Event()
            t = threading.Thread(target=release_racer.wait, args=(0.2,), daemon=True)
            t.start()
            with svc._lock:
                svc._running = False
                svc._thread = t
            racer_holder.append((t, release_racer))

        def unreg_watcher() -> None:
            watcher_ops.append("unregister")

        monkeypatch.setattr(svc, "_register_device_watcher", reg_watcher_and_race)
        monkeypatch.setattr(svc, "_unregister_device_watcher", unreg_watcher)

        assert svc._ensure_thread() is False
        assert watcher_ops == ["register", "unregister"]
        racer_t, racer_ev = racer_holder[0]
        racer_ev.set()
        racer_t.join(timeout=2.0)
        with svc._lock:
            svc._thread = None

        # 3. _ensure_thread() also unregisters watcher if Thread.start() raises.
        watcher_ops.clear()

        def reg_only() -> None:
            watcher_ops.append("register")

        def fail_start(_self: threading.Thread) -> None:
            raise RuntimeError("cannot start thread")

        monkeypatch.setattr(svc, "_register_device_watcher", reg_only)
        monkeypatch.setattr(threading.Thread, "start", fail_start)
        with pytest.raises(RuntimeError, match="cannot start thread"):
            svc._ensure_thread()
        assert watcher_ops == ["register", "unregister"]
        assert svc._thread is None
        assert svc._running is False
    finally:
        svc.shutdown()


def test_did29_bluetooth_opposite_direction_busy_rejection_keeps_bar1_pending(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = BluetoothManager.__new__(BluetoothManager)
        QObject.__init__(mgr)
        mgr._loop = loop
        mgr._tasks = set()
        mgr._stopping = False
        mgr._native = None
        mgr._pending_scan = False
        mgr._scan_seq = 0
        mgr._refresh_pending = False
        mgr._refresh_le_pending = False
        mgr._refresh_running = False
        mgr._scan_running = False
        mgr._connect_running = False
        mgr._connect_address = ""
        mgr._connect_target = False
        mgr._connect_gen = 0
        mgr._radio_running = False
        mgr._started = True
        mgr._radio_subscribed = False
        dev = DeviceInfo(
            "WH-1000XM4",
            "AA:BB:CC:DD:EE:01",
            address_int=0xAABBCCDDEE01,
            connected=False,
            paired=True,
            device_type=DeviceType.HEADPHONES,
        )
        mgr._devices = {dev.address: dev}
        mgr._le_cache = {}
        mgr._radio_on = True
        mgr._radio = None
        mgr._radio_token = None
        mgr._watches = {}
        mgr._adapter_watch = None
        mgr._adapter_gen = 0
        mgr._enum_lock = None
        mgr._radio_op_lock = None
        mgr._radio_state_lock = threading.Lock()
        mgr._radio_retry_count = 0
        mgr._radio_retry_handle = None
        mgr._connect_cancel = threading.Event()

        def fake_acquire(_cls: type[BluetoothManager]) -> BluetoothManager:
            return mgr

        def noop() -> None:
            return None

        monkeypatch.setattr(bt_monitor_mod.BluetoothManager, "acquire", classmethod(fake_acquire))
        monkeypatch.setattr(mgr, "start", noop)
        monkeypatch.setattr(mgr, "release", noop)
        monkeypatch.setattr(mgr, "refresh", noop)

        bar1 = BluetoothMonitor()
        bar2 = BluetoothMonitor()
        bar1.setProperty("watching", True)
        bar2.setProperty("watching", True)

        connect_entered = threading.Event()
        release_connect = threading.Event()
        audio_states = iter([False, True])

        def fake_audio_connected(_name: str) -> bool:
            return next(audio_states)

        def fake_set_audio(*_args: Any, **_kwargs: Any) -> None:
            connect_entered.set()
            release_connect.wait(5.0)

        def fake_read_battery(_addr: int) -> int:
            return 80

        monkeypatch.setattr(bluetooth_managers, "audio_is_connected", fake_audio_connected)
        monkeypatch.setattr(bluetooth_managers, "set_audio_connection", fake_set_audio)
        monkeypatch.setattr(bluetooth_managers, "read_battery", fake_read_battery)

        async def scenario() -> None:
            # Bar 1 initiates connect on dev.address.
            assert bar1._start_pending(dev.address, True) is True
            task1 = asyncio.create_task(mgr._connect_async(dev.address, True))
            while not connect_entered.is_set():
                await asyncio.sleep(0.005)

            # Bar 2 clicks opposite-direction disconnect for the SAME address while Bar 1 is in flight.
            assert bar2._start_pending(dev.address, False) is True
            await mgr._connect_async(dev.address, False)

            # Bar 2 sees busy rejection and clears its spinner; Bar 1 MUST retain its active pending spinner!
            assert bar2.property("pending") == ""
            assert bar2.property("error") == "Another connection is in progress"
            assert bar1.property("pending") == dev.address
            assert bar1.property("error") == ""

            # When Bar 1's connect finishes, Bar 1 clears its pending spinner cleanly.
            release_connect.set()
            await task1
            assert bar1.property("pending") == ""
            assert bar1.property("error") == ""

        loop.run_until_complete(scenario())
        sip.delete(bar1)
        sip.delete(bar2)
    finally:
        loop.close()
