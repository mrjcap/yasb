# pyright: reportPrivateUsage=false

import asyncio
import threading
import warnings
from collections.abc import Callable
from typing import Any

import pytest
from PyQt6.QtCore import QObject
from PyQt6.QtGui import QGuiApplication

from core.services.bluetooth import bluetooth_audio, bluetooth_managers
from core.services.bluetooth import monitor as monitor_module
from core.services.bluetooth.bluetooth_managers import BluetoothManager
from core.services.bluetooth.bluetooth_types import BluetoothStatus, DeviceInfo, DeviceType, ScanResultStatus
from core.services.bluetooth.monitor import BluetoothMonitor
from tests.support.qt import wait

HEADPHONES = DeviceInfo(
    "WH-1000XM4",
    "00:11:22:33:44:01",
    address_int=0x001122334401,
    connected=False,
    paired=True,
    device_type=DeviceType.HEADPHONES,
)
SPEAKER = DeviceInfo(
    "JBL Flip",
    "00:11:22:33:44:02",
    address_int=0x001122334402,
    connected=False,
    paired=True,
    device_type=DeviceType.SPEAKER,
)
NEARBY_1 = DeviceInfo("Pixel 1", "00:11:22:33:44:03", address_int=0x001122334403, device_type=DeviceType.PHONE)
NEARBY_2 = DeviceInfo("Pixel 2", "00:11:22:33:44:04", address_int=0x001122334404, device_type=DeviceType.PHONE)


def _until(condition: Callable[[], Any], steps: int = 300) -> None:
    for _ in range(steps):
        if condition():
            return
        wait(10)
    assert condition()


def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


def _return_true(*_args: Any, **_kwargs: Any) -> bool:
    return True


def _close_coro(coro: Any) -> bool:
    coro.close()
    return True


def _raise_no_api() -> Any:
    raise RuntimeError("no api")


def _make_bare_manager(loop: asyncio.AbstractEventLoop) -> BluetoothManager:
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
    mgr._devices = {}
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
    return mgr


# ---------------------------------------------------------------------------
# BT-01: RadioConnectMutualExclusion
# ---------------------------------------------------------------------------


def test_bt01_connect_rejected_while_radio_power_change_in_flight(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)
        dev = DeviceInfo(
            HEADPHONES.name,
            HEADPHONES.address,
            address_int=HEADPHONES.address_int,
            paired=True,
            device_type=DeviceType.HEADPHONES,
        )
        mgr._devices[dev.address] = dev

        radio_entered = asyncio.Event()
        release_radio = asyncio.Event()
        audio_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        finished: list[tuple[bool, str, DeviceInfo]] = []

        def on_finished(ok: bool, msg: str, d: DeviceInfo) -> None:
            finished.append((ok, msg, d))

        mgr.connection_finished.connect(on_finished)

        async def fake_set_radio_power(_on: bool) -> bool:
            radio_entered.set()
            await release_radio.wait()
            return True

        async def fake_refresh() -> None:
            return None

        def fake_set_audio(*args: Any, **kwargs: Any) -> None:
            audio_calls.append((args, kwargs))

        monkeypatch.setattr(bluetooth_managers, "set_radio_power", fake_set_radio_power)
        monkeypatch.setattr(mgr, "_refresh_async", fake_refresh)
        monkeypatch.setattr(bluetooth_managers, "set_audio_connection", fake_set_audio)

        async def scenario() -> None:
            radio_task = asyncio.create_task(mgr._set_radio_async(False))
            await radio_entered.wait()
            assert mgr._radio_running is True

            await mgr._connect_async(dev.address, True)
            assert mgr._connect_running is False
            assert audio_calls == []
            assert len(finished) == 1
            assert finished[0][0] is False
            assert finished[0][2].address == dev.address

            release_radio.set()
            await radio_task
            assert mgr._radio_running is False

        loop.run_until_complete(scenario())
    finally:
        loop.close()


def test_bt01_set_radio_blocked_during_connect_and_abort_restores_monitor_radio_on(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)
        dev = DeviceInfo(
            HEADPHONES.name,
            HEADPHONES.address,
            address_int=HEADPHONES.address_int,
            paired=True,
            device_type=DeviceType.HEADPHONES,
        )
        mgr._devices[dev.address] = dev
        mgr._radio_on = True

        def fake_acquire() -> BluetoothManager:
            return mgr

        monkeypatch.setattr(monitor_module.BluetoothManager, "acquire", fake_acquire)
        monkeypatch.setattr(mgr, "start", _noop)
        monkeypatch.setattr(mgr, "release", _noop)

        mon = BluetoothMonitor()
        mon._set_radio(True, [])
        mon._watching = True

        events: list[str] = []

        def on_status(_status: BluetoothStatus) -> None:
            events.append("status")

        def on_failed(_msg: str) -> None:
            events.append("failed")

        mgr.status_updated.connect(on_status)
        mgr.refresh_failed.connect(on_failed)

        connect_entered = threading.Event()
        release_connect = threading.Event()
        power_calls: list[bool] = []

        def fake_set_audio(*_a: Any, **_k: Any) -> None:
            connect_entered.set()
            release_connect.wait(timeout=5)

        audio_results = iter([False, True])

        def fake_audio_connected(_name: str) -> bool:
            return next(audio_results)

        monkeypatch.setattr(bluetooth_managers, "audio_is_connected", fake_audio_connected)
        monkeypatch.setattr(bluetooth_managers, "set_audio_connection", fake_set_audio)
        monkeypatch.setattr(bluetooth_managers, "read_battery", _noop)

        async def fake_set_power(on: bool) -> bool:
            power_calls.append(on)
            return True

        monkeypatch.setattr(bluetooth_managers, "set_radio_power", fake_set_power)

        async def scenario() -> None:
            conn_task = asyncio.create_task(mgr._connect_async(dev.address, True))
            while not connect_entered.is_set():
                await asyncio.sleep(0.005)

            # UI-thread set_radio() rejects immediately while _connect_running is True.
            assert mgr.set_radio(False) is False

            # Even if _set_radio_async runs after optimistic monitor flip, abort resyncs radioOn via _emit_status.
            mon._set_radio(False, [])
            assert mon.property("radioOn") is False

            await mgr._set_radio_async(False)
            assert power_calls == []
            assert mgr._radio_running is False
            assert events == ["status", "failed"]
            assert mon.property("radioOn") is True

            release_connect.set()
            await conn_task

        loop.run_until_complete(scenario())
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# BT-02: ConnectUpdatesLiveDevice
# ---------------------------------------------------------------------------


def test_bt02_refresh_and_scan_defer_during_connect_and_drain_after(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)
        dev = DeviceInfo(
            HEADPHONES.name,
            HEADPHONES.address,
            address_int=HEADPHONES.address_int,
            paired=True,
            device_type=DeviceType.HEADPHONES,
        )
        mgr._devices[dev.address] = dev

        connect_entered = threading.Event()
        release_connect = threading.Event()
        list_calls = 0
        scheduled_names: list[str] = []

        def fake_schedule(coro: Any) -> bool:
            scheduled_names.append(coro.__name__)
            coro.close()
            return True

        async def fake_list_devices(*_a: Any, **_k: Any) -> tuple[list[DeviceInfo], dict[str, DeviceInfo]]:
            nonlocal list_calls
            list_calls += 1
            return ([], {})

        def fake_set_audio(*_a: Any, **_k: Any) -> None:
            connect_entered.set()
            release_connect.wait(timeout=5)

        audio_results = iter([False, True])

        def fake_audio_connected(_name: str) -> bool:
            return next(audio_results)

        def fake_read_battery(_addr: int) -> int:
            return 70

        monkeypatch.setattr(bluetooth_managers, "audio_is_connected", fake_audio_connected)
        monkeypatch.setattr(bluetooth_managers, "set_audio_connection", fake_set_audio)
        monkeypatch.setattr(bluetooth_managers, "read_battery", fake_read_battery)
        monkeypatch.setattr(bluetooth_managers, "list_devices", fake_list_devices)
        monkeypatch.setattr(mgr, "_schedule", fake_schedule)

        statuses: list[BluetoothStatus] = []
        mgr.status_updated.connect(statuses.append)

        async def scenario() -> None:
            conn_task = asyncio.create_task(mgr._connect_async(dev.address, True))
            while not connect_entered.is_set():
                await asyncio.sleep(0.005)

            await mgr._refresh_async()
            await mgr._scan_async()
            assert list_calls == 0
            assert mgr._refresh_pending is True
            assert mgr._pending_scan is True

            release_connect.set()
            await conn_task

        loop.run_until_complete(scenario())

        assert mgr._devices[dev.address].connected is True
        assert mgr._devices[dev.address].battery == 70
        assert statuses and statuses[-1].devices[0].connected is True
        assert scheduled_names == ["_refresh_async"]
        assert mgr._pending_scan is True  # preserved to drain after refresh completes
    finally:
        loop.close()


def test_bt02_inflight_refresh_does_not_clobber_live_device_and_connect_updates_replaced_entry(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)
        dev_v1 = DeviceInfo(
            HEADPHONES.name,
            HEADPHONES.address,
            address_int=HEADPHONES.address_int,
            connected=False,
            paired=True,
            device_type=DeviceType.HEADPHONES,
        )
        mgr._devices[dev_v1.address] = dev_v1

        refresh_in_list = asyncio.Event()
        release_refresh = asyncio.Event()
        connect_in_audio = threading.Event()
        release_connect = threading.Event()
        scheduled: list[str] = []

        async def fake_radio_is_on() -> bool:
            return True

        async def fake_list_devices(*_a: Any, **_k: Any) -> tuple[list[DeviceInfo], dict[str, DeviceInfo]]:
            refresh_in_list.set()
            await release_refresh.wait()
            stale_v2 = DeviceInfo(
                HEADPHONES.name,
                HEADPHONES.address,
                address_int=HEADPHONES.address_int,
                connected=False,
                paired=True,
                device_type=DeviceType.HEADPHONES,
            )
            return ([stale_v2], {})

        def fake_set_audio(*_a: Any, **_k: Any) -> None:
            connect_in_audio.set()
            release_connect.wait(timeout=5)

        def fake_schedule(coro: Any) -> bool:
            scheduled.append(coro.__name__)
            coro.close()
            return True

        audio_results = iter([False, True])

        def fake_audio_connected(_name: str) -> bool:
            return next(audio_results)

        def fake_read_battery(_addr: int) -> int:
            return 90

        monkeypatch.setattr(bluetooth_managers, "radio_is_on", fake_radio_is_on)
        monkeypatch.setattr(bluetooth_managers, "list_devices", fake_list_devices)
        monkeypatch.setattr(bluetooth_managers, "audio_is_connected", fake_audio_connected)
        monkeypatch.setattr(bluetooth_managers, "set_audio_connection", fake_set_audio)
        monkeypatch.setattr(bluetooth_managers, "read_battery", fake_read_battery)
        monkeypatch.setattr(mgr, "_schedule", fake_schedule)

        statuses: list[BluetoothStatus] = []
        mgr.status_updated.connect(statuses.append)

        async def scenario() -> None:
            # 1) Refresh starts first and suspends inside list_devices().
            refresh_task = asyncio.create_task(mgr._refresh_async())
            await refresh_in_list.wait()

            # 2) Connect starts while refresh is in list_devices().
            conn_task = asyncio.create_task(mgr._connect_async(dev_v1.address, True))
            while not connect_in_audio.is_set():
                await asyncio.sleep(0.005)

            # 3) Pre-connect refresh completes while connect is still running -> must NOT clobber _devices.
            release_refresh.set()
            await refresh_task
            assert mgr._devices[dev_v1.address] is dev_v1
            assert mgr._refresh_pending is True

            # 4) Even if _devices[addr] is replaced by a fresh object before connect finishes,
            #    connect re-looks up live entry and updates it.
            dev_v3 = DeviceInfo(
                HEADPHONES.name,
                HEADPHONES.address,
                address_int=HEADPHONES.address_int,
                connected=False,
                paired=True,
                device_type=DeviceType.HEADPHONES,
            )
            mgr._devices[dev_v1.address] = dev_v3

            release_connect.set()
            await conn_task

        loop.run_until_complete(scenario())

        assert mgr._devices[dev_v1.address].connected is True
        assert mgr._devices[dev_v1.address].battery == 90
        assert statuses and statuses[-1].devices[0].connected is True
        assert statuses[-1].devices[0].battery == 90
        assert scheduled == ["_refresh_async"]
    finally:
        loop.close()


def test_bt02_connect_fenced_against_adapter_reset(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)
        dev = DeviceInfo(
            HEADPHONES.name,
            HEADPHONES.address,
            address_int=HEADPHONES.address_int,
            paired=True,
            device_type=DeviceType.HEADPHONES,
        )
        mgr._devices[dev.address] = dev

        connect_entered = threading.Event()
        release_connect = threading.Event()
        finished: list[tuple[bool, str, DeviceInfo]] = []
        scheduled: list[str] = []

        def on_finished(ok: bool, msg: str, d: DeviceInfo) -> None:
            finished.append((ok, msg, d))

        mgr.connection_finished.connect(on_finished)

        def fake_set_audio(*_a: Any, cancel: threading.Event | None = None, **_k: Any) -> str | None:
            connect_entered.set()
            release_connect.wait(timeout=5)
            return "cancelled" if cancel is not None and cancel.is_set() else None

        def fake_schedule(coro: Any) -> bool:
            scheduled.append(coro.__name__)
            coro.close()
            return True

        audio_results = iter([False, True])

        def fake_audio_connected(_name: str) -> bool:
            return next(audio_results)

        monkeypatch.setattr(bluetooth_managers, "audio_is_connected", fake_audio_connected)
        monkeypatch.setattr(bluetooth_managers, "set_audio_connection", fake_set_audio)
        monkeypatch.setattr(mgr, "_schedule", fake_schedule)

        async def scenario() -> None:
            conn_task = asyncio.create_task(mgr._connect_async(dev.address, True))
            while not connect_entered.is_set():
                await asyncio.sleep(0.005)

            await mgr._on_adapter_changed("Removed")
            assert mgr._connect_cancel.is_set() is True
            assert mgr._devices == {}

            release_connect.set()
            await conn_task

        loop.run_until_complete(scenario())

        assert mgr._connect_running is False
        assert mgr._devices == {}
        assert finished == [(False, "Connect cancelled", dev)]
        assert scheduled == ["_refresh_async"]
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# BT-03: NoKsOneshotAfterCancel
# ---------------------------------------------------------------------------


def test_bt03_set_audio_connection_honors_cancel_before_and_during_ks_oneshots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    cancel = threading.Event()

    def fake_audio_connected(_name: str) -> bool:
        calls.append("audio")
        return False

    def fake_ks_controls(_addr: Any, _name: str) -> list[str]:
        calls.append("ks")
        return ["c1", "c2"]

    def fake_oneshot(ks: Any, _prop: int) -> bool:
        calls.append(f"oneshot:{ks}")
        return True

    def fake_wait(*_args: Any) -> None:
        calls.append("wait")

    # 1) Already cancelled on entry -> never touches audio_is_connected, _ks_controls, or _oneshot.
    cancel.set()
    monkeypatch.setattr(bluetooth_audio, "audio_is_connected", fake_audio_connected)
    monkeypatch.setattr(bluetooth_audio, "_ks_controls", fake_ks_controls)
    monkeypatch.setattr(bluetooth_audio, "_oneshot", fake_oneshot)
    monkeypatch.setattr(bluetooth_audio, "_wait_audio_state", fake_wait)

    assert bluetooth_audio.set_audio_connection("00:11:22:33:44:01", connect=True, device_name="HP", cancel=cancel) == (
        "cancelled"
    )
    assert calls == []

    # 2) Cancelled during _ks_controls() -> never fires any _oneshot.
    cancel.clear()

    def ks_cancels(_addr: Any, _name: str) -> list[str]:
        calls.append("ks")
        cancel.set()
        return ["c1", "c2"]

    monkeypatch.setattr(bluetooth_audio, "_ks_controls", ks_cancels)
    assert bluetooth_audio.set_audio_connection("00:11:22:33:44:01", connect=True, device_name="HP", cancel=cancel) == (
        "cancelled"
    )
    assert calls == ["audio", "ks"]

    # 3) Cancelled mid-loop between KS controls -> skips remaining controls and _wait_audio_state.
    calls.clear()
    cancel.clear()
    monkeypatch.setattr(bluetooth_audio, "_ks_controls", fake_ks_controls)

    def oneshot_cancels(ks: Any, _prop: int) -> bool:
        calls.append(f"oneshot:{ks}")
        cancel.set()
        return True

    monkeypatch.setattr(bluetooth_audio, "_oneshot", oneshot_cancels)
    assert bluetooth_audio.set_audio_connection("00:11:22:33:44:01", connect=True, device_name="HP", cancel=cancel) == (
        "cancelled"
    )
    assert calls == ["audio", "ks", "oneshot:c1"]


# ---------------------------------------------------------------------------
# BT-04: NoTaskSpawnedAfterCancelTasks
# ---------------------------------------------------------------------------


def test_bt04_schedule_and_start_task_reject_coroutines_when_stopping(qapp: QGuiApplication) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)
        mgr._stopping = True

        async def dummy() -> None:
            return None

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            coro1 = dummy()
            assert mgr._schedule(coro1) is False
            assert coro1.cr_frame is None

            coro2 = dummy()
            mgr._start_task(coro2)
            assert coro2.cr_frame is None

        assert mgr._tasks == set()
        assert not [w for w in caught if "was never awaited" in str(w.message)]
    finally:
        loop.close()


def test_bt04_late_schedule_during_executor_drain_spawns_no_task(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    exec_started = threading.Event()
    release_exec = threading.Event()

    async def fake_radio_is_on() -> bool:
        return True

    async def fake_list_devices(*_a: Any, **_k: Any) -> tuple[list[DeviceInfo], dict[str, DeviceInfo]]:
        loop = asyncio.get_running_loop()

        def blocking_work() -> None:
            exec_started.set()
            release_exec.wait(timeout=5)

        await loop.run_in_executor(None, blocking_work)
        return ([], {})

    async def fake_bind_radio(_cb: Any) -> None:
        return None

    monkeypatch.setattr(bluetooth_managers, "radio_is_on", fake_radio_is_on)
    monkeypatch.setattr(bluetooth_managers, "list_devices", fake_list_devices)
    monkeypatch.setattr(bluetooth_managers, "bind_radio", fake_bind_radio)
    monkeypatch.setattr(bluetooth_managers, "open_adapter_watch", _noop)
    monkeypatch.setattr(bluetooth_managers, "BluetoothNativeApi", _raise_no_api)
    monkeypatch.setattr(BluetoothManager, "_instance", None)
    monkeypatch.setattr(BluetoothManager, "_users", 0)

    mgr = BluetoothManager.acquire()
    mgr.start()
    assert exec_started.wait(timeout=3)

    # Trigger shutdown while executor thread is blocked so _run enters shutdown_default_executor().
    mgr.release()
    _until(lambda: mgr._stopping is True)

    async def late_coro() -> None:
        await asyncio.sleep(10)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        # Exercise both _schedule and direct call_soon_threadsafe(_start_task, ...) during drain.
        coro_a = late_coro()
        assert mgr._schedule(coro_a) is False
        coro_b = late_coro()
        mgr._call(mgr._start_task, coro_b)
        release_exec.set()
        _until(lambda: not mgr._thread.is_alive())

    assert mgr._tasks == set()
    assert not [w for w in caught if "was never awaited" in str(w.message)]


# ---------------------------------------------------------------------------
# BT-05: NoStuckBusyAfterRadioOn
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "terminal_status",
    [ScanResultStatus.ERROR, ScanResultStatus.API_UNAVAILABLE, ScanResultStatus.RADIO_OFF],
)
def test_bt05_scan_error_and_radio_off_clear_inquiry_so_radio_on_clears_busy(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, terminal_status: ScanResultStatus
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)

        def fake_acquire() -> BluetoothManager:
            return mgr

        monkeypatch.setattr(monitor_module.BluetoothManager, "acquire", fake_acquire)
        monkeypatch.setattr(mgr, "start", _noop)
        monkeypatch.setattr(mgr, "release", _noop)
        monkeypatch.setattr(mgr, "refresh", _noop)
        monkeypatch.setattr(mgr, "scan", _noop)
        monkeypatch.setattr(mgr, "set_radio", _return_true)

        mon = BluetoothMonitor()
        mon.setProperty("watching", True)
        mon.scan()
        assert mon.property("busy") is True
        assert mon._inquiry is True

        mgr._emit_scan_completed(terminal_status, [])
        assert mon.property("busy") is False
        assert mon._inquiry is False

        mon.setRadio(True)
        assert mon.property("busy") is True

        mgr.status_updated.emit(BluetoothStatus(radio_on=True, devices=[HEADPHONES]))
        assert mon.property("busy") is False
    finally:
        loop.close()


def test_bt05_adapter_reset_during_scan_emits_scan_completed_and_never_sticks_busy(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)
        mgr._native = object()  # type: ignore[assignment]

        def fake_acquire() -> BluetoothManager:
            return mgr

        monkeypatch.setattr(monitor_module.BluetoothManager, "acquire", fake_acquire)
        monkeypatch.setattr(mgr, "start", _noop)
        monkeypatch.setattr(mgr, "release", _noop)
        monkeypatch.setattr(mgr, "refresh", _noop)
        monkeypatch.setattr(mgr, "scan", _noop)
        monkeypatch.setattr(mgr, "set_radio", _return_true)
        monkeypatch.setattr(mgr, "_schedule", _close_coro)

        mon = BluetoothMonitor()
        mon.setProperty("watching", True)
        mon.scan()

        completed: list[ScanResultStatus] = []

        def on_completed(st: ScanResultStatus, _devs: list[DeviceInfo]) -> None:
            completed.append(st)

        mgr.scan_completed.connect(on_completed)

        async def fake_radio_is_on() -> bool:
            return True

        async def fake_list_devices(*_a: Any, **_k: Any) -> tuple[list[DeviceInfo], dict[str, DeviceInfo]]:
            await mgr._on_adapter_changed("Removed")
            return ([], {})

        monkeypatch.setattr(bluetooth_managers, "radio_is_on", fake_radio_is_on)
        monkeypatch.setattr(bluetooth_managers, "list_devices", fake_list_devices)

        loop.run_until_complete(mgr._scan_async())

        assert completed == [ScanResultStatus.RADIO_OFF]
        assert mon._inquiry is False
        assert mon.property("busy") is False

        mon.setRadio(True)
        assert mon.property("busy") is True
        mgr.status_updated.emit(BluetoothStatus(radio_on=True, devices=[HEADPHONES]))
        assert mon.property("busy") is False
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# BT-06: PendingScanPreservesInquiry
# ---------------------------------------------------------------------------


def test_bt06_queued_scan_completed_preserves_inquiry_across_threads(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    scan1_entered = threading.Event()
    release_scan1 = threading.Event()
    scan2_done = threading.Event()
    scan_calls = 0

    async def fake_radio_is_on() -> bool:
        return True

    async def fake_list_devices(
        _native: Any, *, inquiry: bool = False, **_kwargs: Any
    ) -> tuple[list[DeviceInfo], dict[str, DeviceInfo]]:
        nonlocal scan_calls
        if not inquiry:
            return ([HEADPHONES], {})
        scan_calls += 1
        call_no = scan_calls
        if call_no == 1:
            scan1_entered.set()
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, release_scan1.wait, 5)
            return ([HEADPHONES, NEARBY_1], {})
        return ([HEADPHONES, NEARBY_2], {})

    async def fake_bind_radio(_cb: Any) -> None:
        return None

    async def fake_open_watch(_d: Any, _cb: Any) -> None:
        return None

    def fake_native() -> object:
        return object()

    monkeypatch.setattr(bluetooth_managers, "radio_is_on", fake_radio_is_on)
    monkeypatch.setattr(bluetooth_managers, "list_devices", fake_list_devices)
    monkeypatch.setattr(bluetooth_managers, "bind_radio", fake_bind_radio)
    monkeypatch.setattr(bluetooth_managers, "open_device_watch", fake_open_watch)
    monkeypatch.setattr(bluetooth_managers, "open_adapter_watch", _noop)
    monkeypatch.setattr(bluetooth_managers, "BluetoothNativeApi", fake_native)
    monkeypatch.setattr(BluetoothManager, "_instance", None)
    monkeypatch.setattr(BluetoothManager, "_users", 0)

    mon1 = BluetoothMonitor()
    mon2 = BluetoothMonitor()
    mgr = mon1._manager

    orig_emit = mgr._emit_scan_completed

    def tracking_emit(status: ScanResultStatus, devices: list[DeviceInfo], scan_seq: int | None = None) -> None:
        orig_emit(status, devices, scan_seq)
        if scan_calls >= 2:
            scan2_done.set()

    monkeypatch.setattr(mgr, "_emit_scan_completed", tracking_emit)

    try:
        _until(lambda: mon1.property("radioOn") is True and mon2.property("radioOn") is True)
        mon1.setProperty("watching", True)
        mon2.setProperty("watching", True)
        _until(lambda: mon1.property("busy") is False and mon2.property("busy") is False)

        # Start Scan 1 on both monitors, wait until Scan 1 is inside inquiry list_devices.
        mon1.scan()
        mon2._inquiry = True
        mon2._set_busy(True)
        assert scan1_entered.wait(timeout=3)

        # Queue Scan 2 while Scan 1 is still running.
        mgr.scan()
        _until(lambda: mgr._pending_scan is True)

        # Release Scan 1 and wait on a non-Qt wait until Scan 2 ALSO finishes on the asyncio thread,
        # guaranteeing mgr._pending_scan is already False before Qt delivers Scan 1's queued signal!
        release_scan1.set()
        assert scan2_done.wait(timeout=5)
        while mgr._scan_running or mgr._pending_scan:
            threading.Event().wait(0.005)

        # Now let Qt main thread deliver Scan 1 then Scan 2 queued signals.
        _until(lambda: mon1.property("busy") is False and mon2.property("busy") is False)

        assert [r["name"] for r in mon1._nearby_list.rows] == ["Pixel 2"]
        assert [r["name"] for r in mon2._nearby_list.rows] == ["Pixel 2"]
        assert mon1._inquiry is False
        assert mon2._inquiry is False
    finally:
        mon1.deleteLater()
        mon2.deleteLater()
        _until(lambda: not mgr._thread.is_alive())


# ---------------------------------------------------------------------------
# BT-07: ConnectionFinishedScopedToPending
# ---------------------------------------------------------------------------


def test_bt07_second_bar_rejected_connect_does_not_clobber_first_bar_pending(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)
        dev_a = DeviceInfo(
            HEADPHONES.name,
            HEADPHONES.address,
            address_int=HEADPHONES.address_int,
            paired=True,
            device_type=DeviceType.HEADPHONES,
        )
        dev_b = DeviceInfo(
            SPEAKER.name,
            SPEAKER.address,
            address_int=SPEAKER.address_int,
            paired=True,
            device_type=DeviceType.SPEAKER,
        )
        mgr._devices[dev_a.address] = dev_a
        mgr._devices[dev_b.address] = dev_b

        def fake_acquire() -> BluetoothManager:
            return mgr

        monkeypatch.setattr(monitor_module.BluetoothManager, "acquire", fake_acquire)
        monkeypatch.setattr(mgr, "start", _noop)
        monkeypatch.setattr(mgr, "release", _noop)
        monkeypatch.setattr(mgr, "refresh", _noop)
        monkeypatch.setattr(mgr, "connect_device", _noop)

        mon1 = BluetoothMonitor()
        mon2 = BluetoothMonitor()
        mon1.setProperty("watching", True)
        mon2.setProperty("watching", True)

        mon1.connectDevice(dev_a.address)
        mon2.connectDevice(dev_b.address)
        assert mon1.property("pending") == dev_a.address
        assert mon2.property("pending") == dev_b.address

        connect_entered = threading.Event()
        release_connect = threading.Event()

        def fake_set_audio(*_a: Any, **_k: Any) -> None:
            connect_entered.set()
            release_connect.wait(timeout=5)

        audio_results = iter([False, True])

        def fake_audio_connected(_name: str) -> bool:
            return next(audio_results)

        monkeypatch.setattr(bluetooth_managers, "audio_is_connected", fake_audio_connected)
        monkeypatch.setattr(bluetooth_managers, "set_audio_connection", fake_set_audio)
        monkeypatch.setattr(bluetooth_managers, "read_battery", _noop)

        async def scenario() -> None:
            task_a = asyncio.create_task(mgr._connect_async(dev_a.address, True))
            while not connect_entered.is_set():
                await asyncio.sleep(0.005)

            # Bar 2 attempts to connect Device B while Device A is in progress -> rejected for Device B only.
            await mgr._connect_async(dev_b.address, True)
            assert mon1.property("pending") == dev_a.address
            assert mon1.property("error") == ""
            assert mon2.property("pending") == ""
            assert mon2.property("error") == "Another connection is in progress"

            # Same-device duplicate connect coalesces without clobbering Bar 1 either.
            await mgr._connect_async(dev_a.address, True)
            assert mon1.property("pending") == dev_a.address
            assert mon1.property("error") == ""

            release_connect.set()
            await task_a

        loop.run_until_complete(scenario())

        assert mon1.property("pending") == ""
        assert mon1.property("error") == ""
        assert mon2.property("pending") == ""
    finally:
        loop.close()


def test_bt06_stale_scan_seq_does_not_clear_newer_scan_inquiry(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)

        def fake_acquire() -> BluetoothManager:
            return mgr

        monkeypatch.setattr(monitor_module.BluetoothManager, "acquire", fake_acquire)
        monkeypatch.setattr(mgr, "start", _noop)
        monkeypatch.setattr(mgr, "release", _noop)
        monkeypatch.setattr(mgr, "refresh", _noop)
        monkeypatch.setattr(mgr, "_schedule", _close_coro)

        mon = BluetoothMonitor()
        mon.setProperty("watching", True)

        # Scan 1 starts (scan_seq=1), then completes with has_more=False, then Scan 2 starts (scan_seq=2)
        # before Qt delivers Scan 1's queued _scan_finished(SUCCESS, [], has_more=False, scan_seq=1).
        mon.scan()
        seq1 = mgr.scan_seq
        mon.scan()
        assert mgr.scan_seq == seq1 + 1

        mon._on_scan_completed(ScanResultStatus.SUCCESS, [], has_more=False, scan_seq=seq1)
        assert mon._inquiry is True
        assert mon.property("busy") is True

        mon._on_scan_completed(ScanResultStatus.SUCCESS, [NEARBY_1], has_more=False, scan_seq=mgr.scan_seq)
        assert mon._inquiry is False
        assert mon.property("busy") is False
        assert NEARBY_1.address in mon._nearby
    finally:
        loop.close()
