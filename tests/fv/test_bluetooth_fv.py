# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

import asyncio
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6.QtCore import QObject
from PyQt6.QtGui import QGuiApplication

from core.services.bluetooth import bluetooth_api, bluetooth_managers
from core.services.bluetooth.bluetooth_managers import BluetoothManager
from core.services.bluetooth.bluetooth_types import (
    BT_ADAPTER_IFACE,
    BluetoothStatus,
    DeviceInfo,
    DeviceType,
    ScanResultStatus,
)

HEADPHONES = DeviceInfo(
    "WH-1000XM4",
    "00:11:22:33:44:01",
    address_int=0x001122334401,
    connected=True,
    paired=True,
    device_type=DeviceType.HEADPHONES,
)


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
    mgr._radio_gen = 0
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
# BT-WINRT-001: open_adapter_watch rollback & close_adapter_watch callback fence
# ---------------------------------------------------------------------------


class _FakeWatcher:
    def __init__(self, *, fail_on: str | None = None) -> None:
        self.fail_on = fail_on
        self.status = 1  # STARTED
        self.added_tokens: list[tuple[str, int]] = []
        self.removed_tokens: list[tuple[str, int]] = []
        self.handlers: dict[str, Any] = {}
        self.stopped = False
        self.on_remove_hook: Any | None = None
        self._next_token = 1

    def _add(self, name: str, handler: Any) -> int:
        if self.fail_on == name:
            raise RuntimeError(f"boom on {name}")
        token = self._next_token
        self._next_token += 1
        self.added_tokens.append((name, token))
        self.handlers[name] = handler
        return token

    def _remove(self, name: str, token: int) -> None:
        self.removed_tokens.append((name, token))
        if self.on_remove_hook is not None:
            hook = self.on_remove_hook
            self.on_remove_hook = None
            hook(self)

    def add_added(self, h: Any) -> int:
        return self._add("added", h)

    def add_removed(self, h: Any) -> int:
        return self._add("removed", h)

    def add_updated(self, h: Any) -> int:
        return self._add("updated", h)

    def add_enumeration_completed(self, h: Any) -> int:
        return self._add("enum", h)

    def remove_added(self, token: int) -> None:
        self._remove("added", token)

    def remove_removed(self, token: int) -> None:
        self._remove("removed", token)

    def remove_updated(self, token: int) -> None:
        self._remove("updated", token)

    def remove_enumeration_completed(self, token: int) -> None:
        self._remove("enum", token)

    def start(self) -> None:
        if self.fail_on == "start":
            raise RuntimeError("boom on start")

    def stop(self) -> None:
        self.stopped = True
        self.status = 4  # STOPPED


@pytest.mark.parametrize("fail_on,expected_removed", [("removed", 1), ("start", 4)])
def test_bt_winrt_001_open_adapter_watch_rolls_back_partial_tokens(
    monkeypatch: pytest.MonkeyPatch, fail_on: str, expected_removed: int
) -> None:
    watcher = _FakeWatcher(fail_on=fail_on)
    monkeypatch.setattr(bluetooth_api.BluetoothAdapter, "get_device_selector", lambda: "")
    monkeypatch.setattr(bluetooth_api.DeviceInformation, "create_watcher", lambda: watcher)

    events: list[str] = []
    state = bluetooth_api.open_adapter_watch(events.append)
    assert state is None
    assert len(watcher.removed_tokens) == expected_removed
    assert watcher.stopped is True


def test_bt_winrt_001_close_adapter_watch_fences_callbacks_and_enum_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watcher = _FakeWatcher()
    monkeypatch.setattr(bluetooth_api.BluetoothAdapter, "get_device_selector", lambda: "")
    monkeypatch.setattr(bluetooth_api.DeviceInformation, "create_watcher", lambda: watcher)

    events: list[str] = []
    state = bluetooth_api.open_adapter_watch(events.append)
    assert state is not None

    # Mark ready via enumeration completed.
    enum_handler = watcher.handlers["enum"]
    added_handler = watcher.handlers["added"]
    updated_handler = watcher.handlers["updated"]
    enum_handler(watcher, None)
    assert state["ready"] is True

    # Simulate WinRT threadpool callback firing *during* token removal inside close_adapter_watch.
    adapter_info = SimpleNamespace(id=f"\\\\?\\SWD#{BT_ADAPTER_IFACE}#0")
    watcher.on_remove_hook = lambda _w: added_handler(watcher, adapter_info)

    bluetooth_api.close_adapter_watch(state)
    assert state["closed"] is True
    assert state["ready"] is False
    assert state["watcher"] is None
    assert state["tokens"] == []
    assert state["handlers"] == []
    assert events == []

    # Late enumeration_completed and updated callbacks after close must not resurrect ready or fire.
    enum_handler(watcher, None)
    assert state["ready"] is False
    updated_handler(watcher, adapter_info)
    assert events == []


# ---------------------------------------------------------------------------
# BT-WINRT-002: _read_battery must not write stale battery after disconnect/reset
# ---------------------------------------------------------------------------


def test_bt_winrt_002_read_battery_drops_stale_result_after_disconnect(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)
        dev = DeviceInfo(
            HEADPHONES.name,
            HEADPHONES.address,
            address_int=HEADPHONES.address_int,
            connected=True,
            paired=True,
            device_type=DeviceType.HEADPHONES,
        )
        mgr._devices[dev.address] = dev

        read_entered = threading.Event()
        release_read = threading.Event()

        def fake_read_battery(_addr: int) -> int:
            read_entered.set()
            release_read.wait(timeout=5)
            return 85

        monkeypatch.setattr(bluetooth_managers, "read_battery", fake_read_battery)

        async def scenario() -> None:
            task = asyncio.create_task(mgr._read_battery(dev))
            while not read_entered.is_set():
                await asyncio.sleep(0.005)

            # Device disconnects before executor returns 85.
            mgr._set_connected(dev, False)
            assert dev.battery is None

            release_read.set()
            await task

        loop.run_until_complete(scenario())
        assert dev.connected is False
        assert dev.battery is None
    finally:
        loop.close()


def test_bt_winrt_002_read_battery_drops_stale_result_after_adapter_reset(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)
        dev = DeviceInfo(
            HEADPHONES.name,
            HEADPHONES.address,
            address_int=HEADPHONES.address_int,
            connected=True,
            paired=True,
            device_type=DeviceType.HEADPHONES,
        )
        mgr._devices[dev.address] = dev

        read_entered = threading.Event()
        release_read = threading.Event()

        def fake_read_battery(_addr: int) -> int:
            read_entered.set()
            release_read.wait(timeout=5)
            return 72

        monkeypatch.setattr(bluetooth_managers, "read_battery", fake_read_battery)

        async def scenario() -> None:
            task = asyncio.create_task(mgr._read_battery(dev))
            while not read_entered.is_set():
                await asyncio.sleep(0.005)

            # Simulate adapter reset bumping _adapter_gen while read_battery is in flight.
            mgr._adapter_gen += 1

            release_read.set()
            await task

        loop.run_until_complete(scenario())
        assert dev.battery is None
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# BT-WINRT-003: radio_gen fence prevents stale refresh/scan overturning set_radio
# ---------------------------------------------------------------------------


def test_bt_winrt_003_stale_refresh_does_not_overwrite_radio_off(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)
        mgr._radio_on = True

        list_entered = asyncio.Event()
        release_list = asyncio.Event()
        scheduled: list[str] = []
        statuses: list[BluetoothStatus] = []
        mgr.status_updated.connect(statuses.append)

        async def fake_radio_is_on() -> bool:
            return True

        async def fake_list_devices(*_a: Any, **_k: Any) -> tuple[list[DeviceInfo], dict[str, DeviceInfo]]:
            list_entered.set()
            await release_list.wait()
            return ([HEADPHONES], {})

        async def fake_set_radio_power(on: bool) -> bool:
            assert on is False
            return True

        async def fake_bind_radio(_cb: Any) -> None:
            return None

        async def fake_open_watch(_d: Any, _cb: Any) -> None:
            raise AssertionError("stale refresh must not open device watchers after radio off")

        def fake_schedule(coro: Any) -> bool:
            scheduled.append(coro.__name__)
            coro.close()
            return True

        monkeypatch.setattr(bluetooth_managers, "radio_is_on", fake_radio_is_on)
        monkeypatch.setattr(bluetooth_managers, "list_devices", fake_list_devices)
        monkeypatch.setattr(bluetooth_managers, "set_radio_power", fake_set_radio_power)
        monkeypatch.setattr(bluetooth_managers, "bind_radio", fake_bind_radio)
        monkeypatch.setattr(bluetooth_managers, "open_device_watch", fake_open_watch)
        monkeypatch.setattr(mgr, "_schedule", fake_schedule)

        async def scenario() -> None:
            refresh_task = asyncio.create_task(mgr._refresh_async())
            await list_entered.wait()

            # Complete set_radio(False) while refresh is suspended inside list_devices().
            await mgr._set_radio_async(False)
            assert mgr._radio_on is False
            assert mgr._devices == {}
            assert mgr._radio_gen == 1

            # Resuming the pre-toggle refresh must NOT flip radio_on back to True.
            release_list.set()
            await refresh_task

        loop.run_until_complete(scenario())
        assert mgr._radio_on is False
        assert mgr._devices == {}
        assert statuses and statuses[-1].radio_on is False
        assert scheduled == ["_refresh_async"]
    finally:
        loop.close()


def test_bt_winrt_003_stale_scan_emits_radio_off_instead_of_overwriting_radio_off(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)
        mgr._native = object()  # type: ignore[assignment]
        mgr._radio_on = True

        list_entered = asyncio.Event()
        release_list = asyncio.Event()
        scheduled: list[str] = []
        completed: list[ScanResultStatus] = []
        mgr.scan_completed.connect(lambda st, _devs: completed.append(st))

        async def fake_radio_is_on() -> bool:
            return True

        async def fake_list_devices(*_a: Any, **_k: Any) -> tuple[list[DeviceInfo], dict[str, DeviceInfo]]:
            list_entered.set()
            await release_list.wait()
            return ([HEADPHONES], {})

        async def fake_set_radio_power(on: bool) -> bool:
            assert on is False
            return True

        def fake_schedule(coro: Any) -> bool:
            scheduled.append(coro.__name__)
            coro.close()
            return True

        monkeypatch.setattr(bluetooth_managers, "radio_is_on", fake_radio_is_on)
        monkeypatch.setattr(bluetooth_managers, "list_devices", fake_list_devices)
        monkeypatch.setattr(bluetooth_managers, "set_radio_power", fake_set_radio_power)
        monkeypatch.setattr(mgr, "_schedule", fake_schedule)

        async def scenario() -> None:
            scan_task = asyncio.create_task(mgr._scan_async())
            await list_entered.wait()

            await mgr._set_radio_async(False)
            assert mgr._radio_on is False
            assert mgr._radio_gen == 1

            release_list.set()
            await scan_task

        loop.run_until_complete(scenario())
        assert mgr._radio_on is False
        assert mgr._devices == {}
        assert completed == [ScanResultStatus.RADIO_OFF]
        assert scheduled == ["_refresh_async"]
    finally:
        loop.close()


def test_bt_winrt_003_stale_refresh_disposes_radio_watch_when_radio_gen_advances(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.new_event_loop()
    try:
        mgr = _make_bare_manager(loop)
        removed_tokens: list[int] = []

        class _FakeRadio:
            def remove_state_changed(self, token: int) -> None:
                removed_tokens.append(token)

        bind_entered = asyncio.Event()
        release_bind = asyncio.Event()
        scheduled: list[str] = []

        async def fake_radio_is_on() -> bool:
            return False

        async def fake_bind_radio(_cb: Any) -> tuple[Any, int]:
            bind_entered.set()
            await release_bind.wait()
            return (_FakeRadio(), 42)

        async def fake_set_radio_power(on: bool) -> bool:
            assert on is True
            return True

        def fake_schedule(coro: Any) -> bool:
            scheduled.append(coro.__name__)
            coro.close()
            return True

        monkeypatch.setattr(bluetooth_managers, "radio_is_on", fake_radio_is_on)
        monkeypatch.setattr(bluetooth_managers, "bind_radio", fake_bind_radio)
        monkeypatch.setattr(bluetooth_managers, "set_radio_power", fake_set_radio_power)
        monkeypatch.setattr(mgr, "_schedule", fake_schedule)

        async def scenario() -> None:
            refresh_task = asyncio.create_task(mgr._refresh_async())
            await bind_entered.wait()

            await mgr._set_radio_async(True)
            assert mgr._radio_gen == 1

            release_bind.set()
            await refresh_task

        loop.run_until_complete(scenario())
        assert removed_tokens == [42]
        assert mgr._radio_subscribed is False
        assert scheduled == ["_refresh_async"]
    finally:
        loop.close()
