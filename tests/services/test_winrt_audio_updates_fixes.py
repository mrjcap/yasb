# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportUnknownMemberType=false, reportUnknownVariableType=false

import asyncio
import ctypes
import gc
import subprocess
import threading
import time
import weakref
from collections.abc import Callable
from ctypes import COMError
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6.QtCore import QCoreApplication, QObject
from PyQt6.QtGui import QGuiApplication

from core.services.audio_visualizer import loopback as loopback_module
from core.services.audio_visualizer.loopback import AudioVisualizerCaptureService, UnsupportedFormatError
from core.services.bluetooth import bluetooth_managers
from core.services.bluetooth.bluetooth_managers import BluetoothManager
from core.services.bluetooth.bluetooth_types import BluetoothStatus, DeviceInfo, DeviceType
from core.services.bluetooth.monitor import BluetoothMonitor
from core.services.systray import systray_monitor as systray_monitor_module
from core.services.systray import utils as systray_utils_module
from core.services.systray.systray_monitor import SystrayMonitor
from core.services.systray.utils import ERROR_CLASS_ALREADY_EXISTS, NativeWindowEx
from core.services.updates import monitor as updates_monitor_module
from core.services.updates import scoop, windows, winget
from core.services.updates.monitor import SourceFeed
from core.utils.win32.constants import (
    DISP_E_EXCEPTION,
    WAIT_OBJECT_0,
    WAIT_TIMEOUT,
    WM_COPYDATA,
    WM_DESTROY,
)
from core.utils.win32.structs import COPYDATASTRUCT, SHELLTRAYDATA, WINNOTIFYICONIDENTIFIER
from tests.support.qt import wait


def _until(condition: Callable[[], Any], steps: int = 200) -> None:
    for _ in range(steps):
        if condition():
            return
        wait(10)
    assert condition()


class _FakeRadio:
    def __init__(self) -> None:
        self.removed_tokens: list[Any] = []

    def remove_state_changed(self, token: Any) -> None:
        self.removed_tokens.append(token)


class _FakeBtDevice:
    def __init__(self) -> None:
        self.removed_tokens: list[Any] = []
        self.closed = False

    def remove_connection_status_changed(self, token: Any) -> None:
        self.removed_tokens.append(token)

    def close(self) -> None:
        self.closed = True


def _make_bare_bluetooth_manager(loop: asyncio.AbstractEventLoop) -> BluetoothManager:
    mgr = BluetoothManager.__new__(BluetoothManager)
    QObject.__init__(mgr)
    mgr._loop = loop
    mgr._tasks = set()
    mgr._stopping = False
    mgr._native = None
    mgr._pending_scan = False
    mgr._refresh_pending = False
    mgr._refresh_le_pending = False
    mgr._refresh_running = False
    mgr._scan_running = False
    mgr._connect_running = False
    mgr._radio_running = False
    mgr._started = True
    mgr._radio_subscribed = False
    mgr._devices = {}
    mgr._le_cache = {}
    mgr._radio_on = False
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
    return mgr


# ---------------------------------------------------------------------------
# T09-1: Post-shutdown WinRT Radio & Device watcher leaks, apartment uninit,
#        and _connect_async post-await liveness guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("radio_state", [False, True])
def test_t09_1_bind_radio_disposes_watch_on_shutdown(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, radio_state: bool
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_bluetooth_manager(loop)
        fake_radio = _FakeRadio()
        device = DeviceInfo("Headphones", "00:11:22:33:44:55", address_int=1, paired=True)

        async def fake_radio_is_on() -> bool:
            return radio_state

        async def fake_list_devices(*_args: Any, **_kwargs: Any) -> tuple[list[DeviceInfo], dict[str, DeviceInfo]]:
            return ([device], {})

        async def fake_bind_radio(_cb: Any) -> tuple[_FakeRadio, int]:
            mgr.shutdown()
            return (fake_radio, 99)

        monkeypatch.setattr(bluetooth_managers, "radio_is_on", fake_radio_is_on)
        monkeypatch.setattr(bluetooth_managers, "list_devices", fake_list_devices)
        monkeypatch.setattr(bluetooth_managers, "bind_radio", fake_bind_radio)

        loop.run_until_complete(mgr._refresh_async())

        assert fake_radio.removed_tokens == [99]
        assert mgr._radio is None
        assert mgr._radio_token is None
        assert mgr._radio_subscribed is False
    finally:
        loop.close()


def test_t09_1_sync_device_watchers_disposes_watch_on_shutdown(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_bluetooth_manager(loop)
        fake_bt = _FakeBtDevice()
        device = DeviceInfo("Headphones", "00:11:22:33:44:55", address_int=1, paired=True)

        async def fake_open_watch(_dev: DeviceInfo, _cb: Any) -> tuple[_FakeBtDevice, int]:
            mgr.shutdown()
            return (fake_bt, 42)

        monkeypatch.setattr(bluetooth_managers, "open_device_watch", fake_open_watch)

        loop.run_until_complete(mgr._sync_device_watchers([device]))

        assert fake_bt.removed_tokens == [42]
        assert fake_bt.closed is True
        assert mgr._watches == {}
    finally:
        loop.close()


def test_t09_1_run_calls_uninit_apartment_in_finally(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_init(apt: Any) -> None:
        calls.append("init")

    def fake_uninit() -> None:
        calls.append("uninit")

    async def fake_radio_is_on() -> bool:
        return False

    async def fake_bind_radio(_cb: Any) -> None:
        return None

    monkeypatch.setattr(bluetooth_managers, "init_apartment", fake_init)
    monkeypatch.setattr(bluetooth_managers, "uninit_apartment", fake_uninit)
    monkeypatch.setattr(bluetooth_managers, "radio_is_on", fake_radio_is_on)
    monkeypatch.setattr(bluetooth_managers, "bind_radio", fake_bind_radio)
    monkeypatch.setattr(bluetooth_managers, "open_adapter_watch", lambda _cb: None)
    monkeypatch.setattr(bluetooth_managers, "BluetoothNativeApi", lambda: (_ for _ in ()).throw(RuntimeError("no api")))
    monkeypatch.setattr(BluetoothManager, "_instance", None)
    monkeypatch.setattr(BluetoothManager, "_users", 0)

    mgr = BluetoothManager.acquire()
    mgr.start()
    mgr.release()
    _until(lambda: not mgr._thread.is_alive())
    assert calls == ["init", "uninit"]


def test_t09_1_connect_async_aborts_after_read_battery_when_shutdown(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_bluetooth_manager(loop)
        device = DeviceInfo(
            "Headphones",
            "00:11:22:33:44:55",
            address_int=1,
            connected=False,
            paired=True,
            device_type=DeviceType.HEADPHONES,
        )
        mgr._devices[device.address] = device

        emitted: list[str] = []
        mgr.connection_finished.connect(lambda *_a: emitted.append("conn"))
        mgr.status_updated.connect(lambda *_a: emitted.append("status"))

        audio_calls = iter([False, True])
        monkeypatch.setattr(bluetooth_managers, "audio_is_connected", lambda _name: next(audio_calls))
        monkeypatch.setattr(bluetooth_managers, "set_audio_connection", lambda *_a, **_k: None)

        def fake_read_battery(_addr: int) -> int:
            mgr.shutdown()
            return 85

        monkeypatch.setattr(bluetooth_managers, "read_battery", fake_read_battery)

        loop.run_until_complete(mgr._connect_async(device.address, True))

        assert emitted == []
        assert device.battery is None
        assert mgr._connect_running is False
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# T09-2: Unlocked _on_adapter_changed -> _reset_backend() vs _refresh_async()
# ---------------------------------------------------------------------------


def test_t09_2_adapter_removal_during_refresh_prevents_stale_resurrection(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_bluetooth_manager(loop)
        fake_radio = _FakeRadio()
        fake_bt = _FakeBtDevice()
        device = DeviceInfo("Headphones", "00:11:22:33:44:55", address_int=1, paired=True, connected=True)

        statuses: list[BluetoothStatus] = []
        mgr.status_updated.connect(statuses.append)

        async def fake_radio_is_on() -> bool:
            return True

        async def fake_list_devices(*_args: Any, **_kwargs: Any) -> tuple[list[DeviceInfo], dict[str, DeviceInfo]]:
            return ([device], {device.address: device})

        async def fake_bind_radio(_cb: Any) -> tuple[_FakeRadio, int]:
            return (fake_radio, 7)

        async def fake_open_watch(_dev: DeviceInfo, _cb: Any) -> tuple[_FakeBtDevice, int]:
            # Adapter removed while open_device_watch is in flight
            await mgr._on_adapter_changed("Removed")
            return (fake_bt, 11)

        monkeypatch.setattr(bluetooth_managers, "radio_is_on", fake_radio_is_on)
        monkeypatch.setattr(bluetooth_managers, "list_devices", fake_list_devices)
        monkeypatch.setattr(bluetooth_managers, "bind_radio", fake_bind_radio)
        monkeypatch.setattr(bluetooth_managers, "open_device_watch", fake_open_watch)
        # Prevent the scheduled follow-up refresh from running before assertions
        scheduled: list[Any] = []

        def capture_schedule(coro: Any) -> bool:
            scheduled.append(coro)
            coro.close()
            return True

        monkeypatch.setattr(mgr, "_schedule", capture_schedule)

        loop.run_until_complete(mgr._refresh_async())

        # Stale device watch must have been disposed immediately; radio_on must remain False
        assert fake_bt.removed_tokens == [11]
        assert fake_bt.closed is True
        assert fake_radio.removed_tokens == [7]
        assert mgr._watches == {}
        assert mgr._devices == {}
        assert mgr._radio_on is False
        assert statuses and statuses[-1].radio_on is False
        assert len(scheduled) == 1  # pending refresh queued for the new generation
    finally:
        loop.close()


def test_t09_2_adapter_removal_during_list_devices_does_not_repopulate_le_cache(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_bluetooth_manager(loop)
        device = DeviceInfo("Mouse", "00:11:22:33:44:66", address_int=2, paired=True, is_le=True)

        async def fake_radio_is_on() -> bool:
            return True

        async def fake_list_devices(*_args: Any, **_kwargs: Any) -> tuple[list[DeviceInfo], dict[str, DeviceInfo]]:
            await mgr._on_adapter_changed("Removed")
            return ([device], {device.address: device})

        monkeypatch.setattr(bluetooth_managers, "radio_is_on", fake_radio_is_on)
        monkeypatch.setattr(bluetooth_managers, "list_devices", fake_list_devices)
        monkeypatch.setattr(mgr, "_schedule", lambda coro: (coro.close(), True)[1])

        loop.run_until_complete(mgr._refresh_async())

        assert mgr._le_cache == {}
        assert mgr._devices == {}
        assert mgr._radio_on is False
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# T09-3: Re-entrant _start replay, aboutToQuit disconnect, set_radio lock,
#        coalesced connection changed, popup pending preservation, wake retry
# ---------------------------------------------------------------------------


def test_t09_3_second_monitor_gets_replayed_status_and_release_disconnects_about_to_quit(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    device = DeviceInfo(
        "Headphones",
        "00:11:22:33:44:55",
        address_int=1,
        connected=True,
        paired=True,
        device_type=DeviceType.HEADPHONES,
    )

    async def fake_radio_is_on() -> bool:
        return True

    async def fake_list_devices(*_args: Any, **_kwargs: Any) -> tuple[list[DeviceInfo], dict[str, DeviceInfo]]:
        return ([device], {})

    async def fake_bind_radio(_cb: Any) -> None:
        return None

    async def fake_open_watch(_dev: DeviceInfo, _cb: Any) -> None:
        return None

    monkeypatch.setattr(bluetooth_managers, "radio_is_on", fake_radio_is_on)
    monkeypatch.setattr(bluetooth_managers, "list_devices", fake_list_devices)
    monkeypatch.setattr(bluetooth_managers, "bind_radio", fake_bind_radio)
    monkeypatch.setattr(bluetooth_managers, "open_device_watch", fake_open_watch)
    monkeypatch.setattr(bluetooth_managers, "open_adapter_watch", lambda _cb: None)
    monkeypatch.setattr(bluetooth_managers, "BluetoothNativeApi", lambda: (_ for _ in ()).throw(RuntimeError("no api")))
    monkeypatch.setattr(BluetoothManager, "_instance", None)
    monkeypatch.setattr(BluetoothManager, "_users", 0)

    app = QCoreApplication.instance()
    assert app is not None
    baseline_receivers = app.receivers(app.aboutToQuit)

    mon1 = BluetoothMonitor()
    _until(lambda: mon1.property("radioOn") is True)
    assert mon1.property("connected") == ["Headphones"]
    assert app.receivers(app.aboutToQuit) == baseline_receivers + 1

    # Second monitor attaches to the already-started manager
    mon2 = BluetoothMonitor()
    _until(lambda: mon2.property("radioOn") is True)
    assert mon2.property("connected") == ["Headphones"]

    mgr = mon1._manager
    mon1.deleteLater()
    mon2.deleteLater()
    _until(lambda: not mgr._thread.is_alive())
    assert app.receivers(app.aboutToQuit) == baseline_receivers


def test_t09_3_set_radio_serialized_on_ui_and_asyncio_loop(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_bluetooth_manager(loop)
        scheduled: list[Any] = []

        def fake_schedule(coro: Any) -> bool:
            scheduled.append(coro)
            return True

        monkeypatch.setattr(mgr, "_schedule", fake_schedule)

        # Two rapid UI-thread calls before the asyncio loop runs: second must be rejected immediately
        assert mgr.set_radio(True) is True
        assert mgr.set_radio(False) is False
        assert len(scheduled) == 1
        scheduled[0].close()

        # Reset flag and test direct concurrent _set_radio_async calls serialize on asyncio lock
        mgr._radio_running = False
        in_flight = 0
        max_in_flight = 0

        async def fake_set_power(_on: bool) -> bool:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            return True

        async def fake_refresh() -> None:
            return None

        monkeypatch.setattr(bluetooth_managers, "set_radio_power", fake_set_power)
        monkeypatch.setattr(mgr, "_refresh_async", fake_refresh)

        async def run_both() -> None:
            await asyncio.gather(mgr._set_radio_async(True), mgr._set_radio_async(False))

        loop.run_until_complete(run_both())
        assert max_in_flight == 1
        assert mgr._radio_running is False
    finally:
        loop.close()


def test_t09_3_connection_changed_coalesces_and_popup_close_keeps_pending(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_bluetooth_manager(loop)
        mgr._connect_running = True
        mgr._refresh_pending = False

        loop.run_until_complete(mgr._on_device_connection_changed(object()))
        assert mgr._refresh_pending is True
    finally:
        loop.close()

    # Popup closing while a connect is still pending must not wipe pending
    class _FakeMgr(QObject):
        scan_started = bluetooth_managers.BluetoothManager.scan_started
        scan_completed = bluetooth_managers.BluetoothManager.scan_completed
        status_updated = bluetooth_managers.BluetoothManager.status_updated
        refresh_failed = bluetooth_managers.BluetoothManager.refresh_failed
        connection_finished = bluetooth_managers.BluetoothManager.connection_finished
        has_pending_scan = False

        def start(self) -> None:
            pass

        def release(self) -> None:
            pass

        def refresh(self) -> None:
            pass

        def connect_device(self, _addr: str) -> None:
            pass

    fake = _FakeMgr()
    monkeypatch.setattr(BluetoothManager, "acquire", classmethod(lambda cls: fake))
    monitor = BluetoothMonitor()
    monitor.setProperty("watching", True)
    monitor.connectDevice("AA:BB:CC:DD:EE:FF")
    assert monitor.property("pending") == "AA:BB:CC:DD:EE:FF"
    monitor.setProperty("watching", False)
    assert monitor.property("pending") == "AA:BB:CC:DD:EE:FF"
    fake.connection_finished.emit(True, "Connected", DeviceInfo("Dev", "AA:BB:CC:DD:EE:FF"))
    assert monitor.property("pending") == ""


def test_t09_3_transient_radio_none_schedules_bounded_retry(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        monkeypatch.setattr(bluetooth_managers, "_RADIO_RETRY_DELAYS_S", (0.01, 0.01))
        mgr = _make_bare_bluetooth_manager(loop)
        calls = 0

        async def fake_radio_is_on() -> bool | None:
            nonlocal calls
            calls += 1
            return None

        async def fake_list_devices(*_args: Any, **_kwargs: Any) -> tuple[list[DeviceInfo], dict[str, DeviceInfo]]:
            return ([], {})

        monkeypatch.setattr(bluetooth_managers, "radio_is_on", fake_radio_is_on)
        monkeypatch.setattr(bluetooth_managers, "list_devices", fake_list_devices)

        async def run_case() -> None:
            await mgr._refresh_async()
            await asyncio.sleep(0.08)

        loop.run_until_complete(run_case())
        # Initial attempt + 2 bounded retries = 3 calls, then stops
        assert calls == 3
        assert mgr._radio_retry_handle is None

        # Now verify wake recovery resets retry count and restores radio_on
        calls = 0
        mgr._radio_retry_count = 0
        dev = DeviceInfo("Buds", "11:22:33:44:55:66", address_int=9, paired=True)

        async def recovering_radio() -> bool | None:
            nonlocal calls
            calls += 1
            return None if calls == 1 else True

        async def recovering_devices(*_args: Any, **_kwargs: Any) -> tuple[list[DeviceInfo], dict[str, DeviceInfo]]:
            return ([], {}) if calls == 1 else ([dev], {})

        async def fake_bind_radio(_cb: Any) -> None:
            return None

        async def fake_open_watch(_d: Any, _cb: Any) -> None:
            return None

        monkeypatch.setattr(bluetooth_managers, "radio_is_on", recovering_radio)
        monkeypatch.setattr(bluetooth_managers, "list_devices", recovering_devices)
        monkeypatch.setattr(bluetooth_managers, "bind_radio", fake_bind_radio)
        monkeypatch.setattr(bluetooth_managers, "open_device_watch", fake_open_watch)

        async def run_recovery() -> None:
            await mgr._refresh_async()
            await asyncio.sleep(0.05)

        loop.run_until_complete(run_recovery())
        assert calls == 2
        assert mgr._radio_on is True
        assert mgr._radio_retry_count == 0
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# T09-4: AudioVisualizer WASAPI _format_rejected race & handle/instance cleanup
# ---------------------------------------------------------------------------


def test_t09_4_format_rejected_does_not_overwrite_concurrent_reopen(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = AudioVisualizerCaptureService(source="test-t09-4-race")
    try:

        def fake_pick_device(_enumerator: Any) -> object:
            return object()

        def fake_wasapi_client(_device: Any, _event: int) -> Any:
            # Default device changes while opening Device A (which fails with UnsupportedFormatError)
            svc.request_reopen()
            raise UnsupportedFormatError("unsupported mix format")

        monkeypatch.setattr(loopback_module.AudioUtilities, "GetDeviceEnumerator", lambda: object())
        monkeypatch.setattr(svc, "_pick_device", fake_pick_device)
        monkeypatch.setattr(loopback_module, "_WasapiLoopbackClient", fake_wasapi_client)

        assert svc._open() is None
        # Concurrent reopen incremented _device_gen / set _device_dirty, so _format_rejected MUST stay False
        assert svc._format_rejected is False
        assert svc._take_device_dirty() is True
        assert svc._format_rejected is False

        # Even if _format_rejected was already True, a subsequent device change + _take_device_dirty clears it
        svc._format_rejected = True
        svc.request_reopen()
        assert svc._format_rejected is False
        svc._format_rejected = True
        assert svc._take_device_dirty() is True
        assert svc._format_rejected is False
    finally:
        svc.shutdown()


def test_t09_4_shutdown_closes_event_handles_and_evicts_instance(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QCoreApplication.instance()
    assert app is not None
    baseline_receivers = app.receivers(app.aboutToQuit)

    source_name = "test-t09-4-evict"
    closed_handles: list[int] = []
    real_close = loopback_module.CloseHandle

    def tracking_close(handle: int) -> Any:
        closed_handles.append(handle)
        return real_close(handle)

    monkeypatch.setattr(loopback_module, "CloseHandle", tracking_close)

    svc = AudioVisualizerCaptureService.instance(source_name)
    original_handles = [svc._audio_event, svc._wake_event, svc._stop_event]
    assert all(original_handles)
    assert AudioVisualizerCaptureService._instances.get(source_name) is svc
    assert app.receivers(app.aboutToQuit) == baseline_receivers + 1

    svc.shutdown()

    assert set(closed_handles) == set(original_handles)
    assert len(closed_handles) == 3
    assert (svc._audio_event, svc._wake_event, svc._stop_event) == (0, 0, 0)
    assert source_name not in AudioVisualizerCaptureService._instances
    assert app.receivers(app.aboutToQuit) == baseline_receivers

    # Calling shutdown a second time must not double-close handles
    svc.shutdown()
    assert len(closed_handles) == 3

    # A new instance() call creates a fresh service
    svc2 = AudioVisualizerCaptureService.instance(source_name)
    assert svc2 is not svc
    svc2.shutdown()


# ---------------------------------------------------------------------------
# T09-5: SourceFeed.install() vs in-flight fetch() race & atomic skipped.json
# ---------------------------------------------------------------------------


def test_t09_5_install_invalidates_inflight_fetch_and_forces_post_install_recheck(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    pre_install_started = threading.Event()
    release_pre_install = threading.Event()
    terminal_done = threading.Event()
    check_calls = 0

    class _FakeProc:
        def wait(self) -> int:
            terminal_done.wait(timeout=5)
            return 0

    def fake_check() -> dict[str, Any]:
        nonlocal check_calls
        check_calls += 1
        call_no = check_calls
        if call_no == 1:
            pre_install_started.set()
            release_pre_install.wait(timeout=5)
            return {
                "updates": [
                    {"id": "Git.Git", "name": "Git", "installedVersion": "2.47.0", "availableVersion": "2.47.1"}
                ]
            }
        return {"updates": []}

    fake_mod = SimpleNamespace(
        NAME="winget",
        installed=lambda: True,
        check=fake_check,
        install=lambda _ids: _FakeProc(),
    )
    monkeypatch.setattr(updates_monitor_module, "SOURCES", {"winget": fake_mod})
    monkeypatch.setattr(updates_monitor_module, "FIRST_CHECK_MS", {"winget": 600_000})
    monkeypatch.setattr(SourceFeed, "_feeds", {})

    feed = SourceFeed(("winget", 600_000))
    feed.updates = [{"id": "Git.Git", "name": "Git", "installedVersion": "2.47.0", "availableVersion": "2.47.1"}]
    feed.fetch()
    assert pre_install_started.wait(timeout=2)
    assert feed.loading is True
    pre_req = feed._request

    # Start install while pre-install check #1 is still in flight
    feed.install(["Git.Git"])
    assert feed.installing is True
    assert feed.loading is False
    assert feed._request > pre_req
    assert not feed._timer.isActive()

    # Close terminal BEFORE slow pre-install check #1 returns
    terminal_done.set()
    _until(lambda: check_calls == 2 and not feed.installing and not feed.loading)
    assert feed.updates == []

    # Now let the stale pre-install check #1 complete — it must be dropped and must NOT restore stale updates
    release_pre_install.set()
    wait(50)
    assert feed.updates == []
    assert feed.loading is False


def test_t09_5_write_json_is_atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "services" / "updates" / "skipped.json"
    monkeypatch.setattr(updates_monitor_module, "app_data_path", lambda _name: target)
    updates_monitor_module._write_json("skipped.json", {"winget": {"Git.Git": {"name": "Git", "version": "2.47.1"}}})
    assert target.exists()
    assert list(target.parent.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# T09-6: winget ConPTY timeout & reader drain safety, scoop non-zero exit code
# ---------------------------------------------------------------------------


def test_t09_6_winget_capture_timeout_terminates_cancels_io_and_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    read_blocked = threading.Event()
    read_cancelled = threading.Event()
    read_exited = threading.Event()
    out_read_handle = 0x1003

    class _FakeKernel32:
        def __init__(self) -> None:
            self._pipe_call = 0

        def CreatePipe(self, r_ptr: Any, w_ptr: Any, _sa: Any, _sz: int) -> int:
            self._pipe_call += 1
            if self._pipe_call == 1:
                r_ptr._obj.value = 0x1001
                w_ptr._obj.value = 0x1002
            else:
                r_ptr._obj.value = out_read_handle
                w_ptr._obj.value = 0x1004
            return 1

        def CreatePseudoConsole(self, _sz: Any, _in: Any, _out: Any, _fl: int, con_ptr: Any) -> int:
            con_ptr._obj.value = 0x2001
            return 0

        def InitializeProcThreadAttributeList(self, buf: Any, _cnt: int, _fl: int, sz_ptr: Any) -> int:
            if buf is None:
                sz_ptr._obj.value = 64
                return 0
            return 1

        def UpdateProcThreadAttribute(self, *_args: Any) -> int:
            return 1

        def DeleteProcThreadAttributeList(self, _buf: Any) -> None:
            events.append("DeleteAttr")

        def CreateProcessW(self, *_args: Any) -> int:
            proc_ptr = _args[-1]
            proc_ptr._obj.hProcess = 0x3001
            proc_ptr._obj.hThread = 0x3002
            return 1

        def ReadFile(self, h: Any, _buf: Any, _n: int, _cnt: Any, _ov: Any) -> int:
            read_blocked.set()
            read_cancelled.wait(timeout=5)
            read_exited.set()
            return 0

        def WaitForSingleObject(self, h: Any, ms: int) -> int:
            if ms == 1000:  # main wait (timeout_s=1)
                read_blocked.wait(timeout=2)
                events.append("WaitTimeout")
                return WAIT_TIMEOUT
            events.append("WaitAfterTerminate")
            return WAIT_OBJECT_0

        def TerminateProcess(self, h: Any, code: int) -> int:
            events.append(f"Terminate:{h}:{code}")
            return 1

        def ClosePseudoConsole(self, h: Any) -> None:
            events.append("ClosePseudoConsole")

        def CancelIoEx(self, h: Any, _ov: Any) -> int:
            events.append(f"CancelIoEx:{h.value}")
            read_cancelled.set()
            return 1

        def CloseHandle(self, h: Any) -> int:
            val = h.value if hasattr(h, "value") else h
            if val == out_read_handle:
                assert read_exited.is_set(), "out_read closed while ReadFile was still active!"
                events.append("CloseOutRead")
            return 1

    fake_k32 = _FakeKernel32()
    monkeypatch.setattr(winget, "kernel32", fake_k32)

    # Speed up the first join(timeout=5) so the test runs immediately while still exercising CancelIoEx
    real_join = threading.Thread.join
    join_calls = 0

    def fast_first_join(self: threading.Thread, timeout: float | None = None) -> None:
        nonlocal join_calls
        join_calls += 1
        if join_calls == 1 and timeout == 5:
            real_join(self, timeout=0.05)
        else:
            real_join(self, timeout=timeout)

    monkeypatch.setattr(threading.Thread, "join", fast_first_join)

    with pytest.raises(RuntimeError, match="winget timed out"):
        winget._capture("winget upgrade", timeout_s=1)

    assert "WaitTimeout" in events
    assert "Terminate:12289:1" in events
    assert f"CancelIoEx:{out_read_handle}" in events
    assert "CloseOutRead" in events
    assert events.index(f"CancelIoEx:{out_read_handle}") < events.index("CloseOutRead")


def test_t09_6_scoop_nonzero_exit_code_raises_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_subproc_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=["scoop", "update"], returncode=1, stdout="", stderr="fatal: offline\n")

    monkeypatch.setattr(scoop.subprocess, "run", fake_subproc_run)
    monkeypatch.setattr(scoop, "executable", lambda: "scoop")

    with pytest.raises(RuntimeError, match="scoop update failed"):
        scoop.check()


# ---------------------------------------------------------------------------
# T09-7: Windows Update STA COM proxy lifetime on COMError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("hresult", [DISP_E_EXCEPTION, -2147024891])
def test_t09_7_windows_check_releases_com_proxies_before_co_uninitialize(
    monkeypatch: pytest.MonkeyPatch, hresult: int
) -> None:
    state: dict[str, Any] = {"uninitialized": False, "released_after_uninit": [], "released_count": 0}

    class _TrackedProxy:
        def __init__(self, name: str) -> None:
            self._name = name

        def CreateUpdateSearcher(self) -> _TrackedProxy:
            return _TrackedProxy("searcher")

        def Search(self, _query: str) -> Any:
            raise COMError(hresult, "boom", (None, None, None, 0, None))

        def __del__(self) -> None:
            state["released_count"] += 1
            if state["uninitialized"]:
                state["released_after_uninit"].append(self._name)

    def fake_co_uninit() -> None:
        state["uninitialized"] = True

    monkeypatch.setattr(windows, "CoInitialize", lambda: 0)
    monkeypatch.setattr(windows, "CoUninitialize", fake_co_uninit)
    monkeypatch.setattr(windows, "create_dispatch", lambda prog_id: _TrackedProxy(prog_id))

    with pytest.raises(RuntimeError) as exc_info:
        windows.check()

    gc.collect()
    assert state["uninitialized"] is True
    assert state["released_count"] == 2  # session + searcher
    assert state["released_after_uninit"] == []
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


# ---------------------------------------------------------------------------
# T09-8: Legacy SystrayMonitor & NativeWindowEx lifecycle, class cleanup,
#        atexit leak, WM_COPYDATA bounds validation, timer/prop cleanup
# ---------------------------------------------------------------------------


def test_t09_8_atexit_does_not_leak_monitor_ref(qapp: QGuiApplication) -> None:
    monitor = SystrayMonitor()
    ref = weakref.ref(monitor)
    monitor.destroy()
    del monitor
    gc.collect()
    assert ref() is None

    # Even without explicit destroy(), atexit must not keep a strong reference to monitor
    monitor2 = SystrayMonitor()
    ref2 = weakref.ref(monitor2)
    del monitor2
    gc.collect()
    assert ref2() is None


def test_t09_8_destroy_before_run_and_mid_startup_never_blocks(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[str] = []

    class _FailIfCalledWindow:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            created.append("created")
            self.hwnd = 999

    monkeypatch.setattr(systray_monitor_module, "NativeWindowEx", _FailIfCalledWindow)

    # Case 1: destroy() called before run()
    monitor = SystrayMonitor()
    monitor.destroy()
    t0 = time.monotonic()
    monitor.run()
    assert time.monotonic() - t0 < 1.0
    assert created == []

    # Case 2: destroy() called while NativeWindowEx(...) is executing
    events: list[str] = []

    class _MidDestroyWindow:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            self.hwnd = 12345
            monitor2.destroy()

        def start_message_loop(self) -> None:
            events.append("entered_loop")

        def unregister_class(self) -> None:
            events.append("unregistered")

        def destroy(self) -> None:
            events.append("window_destroy")

    monkeypatch.setattr(systray_monitor_module, "NativeWindowEx", _MidDestroyWindow)
    monkeypatch.setattr(systray_monitor_module, "DestroyWindow", lambda h: events.append(f"DestroyWindow:{h}") or 1)

    monitor2 = SystrayMonitor()
    monitor2.run()
    assert "entered_loop" not in events
    assert "DestroyWindow:12345" in events
    assert "unregistered" in events


def test_t09_8_native_window_handles_registration_failures_and_unregisters(monkeypatch: pytest.MonkeyPatch) -> None:
    unregistered: list[str] = []

    class _FakeUser32:
        def __init__(self, results: list[int]) -> None:
            self._results = list(results)

        def RegisterClassW(self, _wc_ptr: Any) -> int:
            return self._results.pop(0)

        def UnregisterClassW(self, class_name: str, _hinst: Any) -> int:
            unregistered.append(class_name)
            return 1

    # RegisterClassW fails with a generic error: hwnd is cleanly 0 (no AttributeError)
    monkeypatch.setattr(systray_utils_module, "user32", _FakeUser32([0]))
    monkeypatch.setattr(systray_utils_module, "GetLastError", lambda: 5)
    win = NativeWindowEx(lambda *_a: 0, "TestClassFail")
    assert win.hwnd == 0
    win.destroy()  # must not raise
    win.start_message_loop()  # must return immediately

    # RegisterClassW fails with ERROR_CLASS_ALREADY_EXISTS -> unregisters and retries once
    unregistered.clear()
    monkeypatch.setattr(systray_utils_module, "user32", _FakeUser32([0, 1]))
    monkeypatch.setattr(systray_utils_module, "GetLastError", lambda: ERROR_CLASS_ALREADY_EXISTS)
    monkeypatch.setattr(systray_utils_module, "CreateWindowEx", lambda *_a: 0)
    win2 = NativeWindowEx(lambda *_a: 0, "TestClassRetry")
    assert win2.hwnd == 0
    # Unregistered once to recover from ERROR_CLASS_ALREADY_EXISTS, and once after CreateWindowEx failed
    assert unregistered == ["TestClassRetry", "TestClassRetry"]


def test_t09_8_wm_copydata_bounds_and_wm_destroy_cleanup(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monitor = SystrayMonitor()
    forwarded: list[tuple[int, int, int, int]] = []
    monkeypatch.setattr(
        monitor, "forward_message", lambda hwnd, msg, wp, lp: (forwarded.append((hwnd, msg, wp, lp)), 77)[1]
    )

    # Null lParam
    assert monitor.handle_copy_data(10, WM_COPYDATA, 0, 0) == 0

    # dwData == 1 with null lpData or truncated cbData must NOT dereference, and should forward
    cds_null = COPYDATASTRUCT(dwData=1, cbData=ctypes.sizeof(SHELLTRAYDATA), lpData=0)
    assert monitor.handle_copy_data(10, WM_COPYDATA, 0, ctypes.addressof(cds_null)) == 77

    short_buf = (ctypes.c_byte * 8)()
    cds_short = COPYDATASTRUCT(dwData=1, cbData=8, lpData=ctypes.addressof(short_buf))
    assert monitor.handle_copy_data(10, WM_COPYDATA, 0, ctypes.addressof(cds_short)) == 77

    # dwData == 3 with null lpData or truncated cbData must return 0 safely
    cds3_null = COPYDATASTRUCT(dwData=3, cbData=ctypes.sizeof(WINNOTIFYICONIDENTIFIER), lpData=0)
    assert monitor.handle_copy_data(10, WM_COPYDATA, 0, ctypes.addressof(cds3_null)) == 0

    cds3_short = COPYDATASTRUCT(dwData=3, cbData=4, lpData=ctypes.addressof(short_buf))
    assert monitor.handle_copy_data(10, WM_COPYDATA, 0, ctypes.addressof(cds3_short)) == 0

    # Forwarding WM_COPYDATA still works while _is_destroyed is True
    forwarded.clear()
    monitor._is_destroyed = True
    assert monitor._window_proc(10, WM_COPYDATA, 0, ctypes.addressof(cds_short)) == 77
    assert len(forwarded) == 1

    # WM_DESTROY cleans up timer 1 and TaskbandHWND prop before PostQuitMessage(0)
    cleanup: list[Any] = []
    monkeypatch.setattr(systray_monitor_module, "KillTimer", lambda h, tid: cleanup.append(("KillTimer", h, tid)) or 1)
    monkeypatch.setattr(
        systray_monitor_module, "RemoveProp", lambda h, name: cleanup.append(("RemoveProp", h, name)) or 0
    )
    monkeypatch.setattr(
        systray_monitor_module, "PostQuitMessage", lambda code: cleanup.append(("PostQuitMessage", code))
    )

    assert monitor._window_proc(10, WM_DESTROY, 0, 0) == 0
    assert cleanup == [
        ("KillTimer", 10, 1),
        ("RemoveProp", 10, "TaskbandHWND"),
        ("PostQuitMessage", 0),
    ]
    monitor.destroy()
