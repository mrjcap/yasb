# pyright: reportPrivateUsage=false

from __future__ import annotations

import ctypes
import threading
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date, datetime, time
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from PyQt6 import sip
from PyQt6.QtGui import QGuiApplication
from winrt.windows.devices.radios import RadioAccessStatus, RadioKind, RadioState
from winrt.windows.devices.wifi import WiFiConnectionStatus

from core.services.network import adapters as adapters_module
from core.services.network import wifi as wifi_module
from core.services.network.adapters import (
    Adapter,
    adapter_key,
    read_adapter,
    read_counters,
)
from core.services.network.connections import ConnectionWatcher
from core.services.network.wifi import WifiNetworks, WlanWorker
from core.services.network.wlan import ScanStatus, WifiNetwork
from core.services.network_traffic import monitor as monitor_module
from core.services.network_traffic.monitor import EMPTY_DATA, EMPTY_HISTORY, TrafficSampler
from core.utils.win32.constants import ERROR_SUCCESS, WlanNotificationAcm
from core.utils.win32.structs import IP_ADAPTER_ADDRESSES, MIB_IF_ROW2
from tests.support.network import FakeWatcher, connection
from tests.support.qt import wait

KEY = ("wired", "Home")
OTHER = ("wireless", "Office")
SAMPLE: dict[str, Any] = {
    **EMPTY_DATA,
    "downloadRate": 1000.0,
    "uploadRate": 500.0,
    "available": True,
    "connected": True,
    "internetAvailable": True,
    "profileName": "Home",
    "adapterName": "Ethernet",
    "ipAddress": "192.0.2.10",
    "interfaces": ["Ethernet"],
}
STAMP = int(datetime.combine(date.today(), time.min).timestamp() * 1000)
POINT = {"stamp": STAMP, "downloaded": 10**6, "uploaded": 10**5}
HISTORY = {**EMPTY_HISTORY, "daily": [POINT], "hourly": [POINT], "updatedAt": STAMP}
NETWORKS = [
    WifiNetwork("Home", 80, True, True, profile="Home", auto_connect=True),
    WifiNetwork("Office", 65, True, False, profile="Office", auto_connect=False),
]


def until(condition: Callable[[], bool], timeout: int = 1500) -> bool:
    for _ in range(timeout // 10):
        if condition():
            return True
        wait(10)
    return condition()


class ControllableWlan:
    def __init__(self) -> None:
        self.scan_result = ScanStatus.SUCCESS
        self.found = list(NETWORKS)
        self.opened = False
        self.scans = 0
        self.closes = 0
        self.forgotten: list[str] = []
        self.auto_connect_changes: list[tuple[str, bool]] = []
        self.notify: Callable[[Any], None] | None = None
        self.scan_hook: Callable[[], ScanStatus] | None = None
        self.forget_hook: Callable[[str], None] | None = None
        self.auto_connect_hook: Callable[[str, bool], None] | None = None

    def __call__(self, on_notification: Callable[[Any], None] | None = None) -> ControllableWlan:
        self.notify = on_notification
        return self

    def notification(self, code: int) -> None:
        assert self.notify is not None
        self.notify(SimpleNamespace(NotificationCode=code))

    def scan(self) -> ScanStatus:
        self.opened = True
        self.scans += 1
        if self.scan_hook is not None:
            return self.scan_hook()
        return self.scan_result

    def networks(self, profiles: bool = True) -> list[WifiNetwork]:
        self.opened = True
        return list(self.found)

    def close(self) -> None:
        self.opened = False
        self.closes += 1

    def forget(self, profile: str) -> None:
        self.opened = True
        if self.forget_hook is not None:
            self.forget_hook(profile)
        self.forgotten.append(profile)

    def set_auto_connect(self, profile: str, auto_connect: bool) -> None:
        self.opened = True
        if self.auto_connect_hook is not None:
            self.auto_connect_hook(profile, auto_connect)
        self.auto_connect_changes.append((profile, auto_connect))


class ControllableRadio:
    def __init__(self, state: RadioState = RadioState.ON) -> None:
        self.kind = RadioKind.WI_FI
        self.state = state
        self.handlers: list[Callable[[Any, Any], None]] = []

    def add_state_changed(self, handler: Callable[[Any, Any], None]) -> int:
        self.handlers.append(handler)
        return len(self.handlers)

    def remove_state_changed(self, _token: int) -> None:
        if self.handlers:
            self.handlers.pop()

    def set_state_async(self, state: RadioState) -> SimpleNamespace:
        self.state = state
        return SimpleNamespace(get=lambda: RadioAccessStatus.ALLOWED)

    def turn(self, state: RadioState) -> None:
        self.state = state
        for handler in list(self.handlers):
            handler(self, None)


@pytest.fixture
def fake_watcher(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> FakeWatcher:
    fake = FakeWatcher()
    monkeypatch.setattr(ConnectionWatcher, "instance", lambda: fake)
    return fake


@pytest.fixture
def wifi_env(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[ControllableWlan, ControllableRadio, WifiNetworks]]:
    client = ControllableWlan()
    radio = ControllableRadio()
    access = SimpleNamespace(get=lambda: RadioAccessStatus.ALLOWED)
    monkeypatch.setattr(wifi_module, "WlanClient", client)
    monkeypatch.setattr(wifi_module, "wifi_radio", lambda: radio)
    monkeypatch.setattr(wifi_module, "Radio", SimpleNamespace(request_access_async=lambda: access))
    wifi = WifiNetworks()
    yield client, radio, wifi
    if not sip.isdeleted(wifi):
        sip.delete(wifi)
        wait(20)


def test_wifi1_stale_scan_after_radio_off_does_not_invert_state(
    wifi_env: tuple[ControllableWlan, ControllableRadio, WifiNetworks],
) -> None:
    client, radio, wifi = wifi_env
    entered_scan = threading.Event()
    release_scan = threading.Event()

    def slow_scan() -> ScanStatus:
        entered_scan.set()
        assert release_scan.wait(2.0)
        return ScanStatus.SUCCESS

    client.scan_hook = slow_scan
    wifi.setProperty("watching", True)
    assert entered_scan.wait(2.0)
    stale_epoch = wifi._scan_epoch

    radio.turn(RadioState.OFF)
    assert until(lambda: wifi.property("enabled") is False)
    release_scan.set()
    wait(50)

    # Even if a stale _on_scanned arrives after _on_radio(False), it must not flip enabled or repopulate networks.
    wifi._on_scanned(stale_epoch, str(ScanStatus.SUCCESS), list(NETWORKS))
    assert wifi.property("enabled") is False
    assert wifi.property("networks").property("count") == 0
    assert wifi.property("scanning") is False


def test_wifi1_stale_adapter_off_after_radio_on_does_not_cancel_new_scan(
    wifi_env: tuple[ControllableWlan, ControllableRadio, WifiNetworks],
) -> None:
    client, radio, wifi = wifi_env
    wifi.setProperty("watching", True)
    assert until(lambda: wifi.property("available") is True)
    radio.turn(RadioState.OFF)
    assert until(lambda: wifi.property("enabled") is False)

    stale_epoch = wifi._scan_epoch
    entered = threading.Event()
    release = threading.Event()

    def blocking_scan() -> ScanStatus:
        entered.set()
        assert release.wait(2.0)
        return ScanStatus.SUCCESS

    client.scan_hook = blocking_scan
    radio.turn(RadioState.ON)
    assert until(lambda: wifi.property("enabled") is True and wifi.property("scanning") is True)
    assert entered.wait(2.0)

    wifi._on_scanned(stale_epoch, str(ScanStatus.ADAPTER_OFF), [])
    assert wifi.property("enabled") is True
    assert wifi.property("scanning") is True
    assert wifi._scan_timer.isActive() is True

    release.set()
    wait(50)


def test_wifi1_stale_scan_after_unwatch_does_not_mutate_state(
    wifi_env: tuple[ControllableWlan, ControllableRadio, WifiNetworks],
) -> None:
    _client, _radio, wifi = wifi_env
    wifi.setProperty("watching", True)
    stale_epoch = wifi._scan_epoch
    wifi.setProperty("watching", False)
    wait(50)
    before = (wifi.property("available"), wifi.property("enabled"), wifi.property("error"))

    wifi._on_scanned(stale_epoch, str(ScanStatus.ACCESS_DENIED), [])
    assert (wifi.property("available"), wifi.property("enabled"), wifi.property("error")) == before


def test_wifi2_stale_scan_complete_from_previous_session_does_not_cancel_new_scan(
    wifi_env: tuple[ControllableWlan, ControllableRadio, WifiNetworks],
) -> None:
    client, _radio, wifi = wifi_env
    wifi.setProperty("watching", True)
    assert until(lambda: client.scans == 1 and wifi.property("available") is True)
    epoch1 = wifi._scan_epoch

    # Close popup, then reopen with scan 2 blocked on WlanWorker so scan 2 is still in flight/queued.
    wifi.setProperty("watching", False)
    assert until(lambda: client.closes >= 1)

    entered_scan2 = threading.Event()
    release_scan2 = threading.Event()

    def blocking_scan2() -> ScanStatus:
        entered_scan2.set()
        assert release_scan2.wait(2.0)
        return ScanStatus.SUCCESS

    client.scan_hook = blocking_scan2
    wifi.setProperty("watching", True)
    assert wifi.property("scanning") is True
    assert wifi._scan_timer.isActive() is True

    # Stale SCAN_COMPLETE stamped with cycle 1's epoch arrives during cycle 2.
    wifi._on_notification(WlanNotificationAcm.SCAN_COMPLETE, epoch1)
    assert wifi.property("scanning") is True
    assert wifi._scan_timer.isActive() is True

    assert entered_scan2.wait(2.0)
    release_scan2.set()
    assert until(lambda: wifi._active_scan_epoch == wifi._scan_epoch)
    client.notification(WlanNotificationAcm.SCAN_COMPLETE)
    assert until(lambda: wifi.property("scanning") is False)
    assert not wifi._scan_timer.isActive()


def test_wifi3_os_callbacks_after_destroy_do_not_raise_runtime_error(
    wifi_env: tuple[ControllableWlan, ControllableRadio, WifiNetworks],
) -> None:
    client, radio, wifi = wifi_env
    wifi.setProperty("watching", True)
    assert until(lambda: len(radio.handlers) == 1 and client.scans == 1)

    # Keep references to OS callbacks, destroy QObject before worker finishes draining, and fire callbacks off-thread.
    block_worker = threading.Event()
    worker_blocked = threading.Event()

    def hold_worker() -> None:
        worker_blocked.set()
        block_worker.wait(2.0)

    wifi._worker.submit(hold_worker)
    assert worker_blocked.wait(2.0)

    radio_handler = radio.handlers[0]
    wlan_callback = client.notify
    assert wlan_callback is not None

    sip.delete(wifi)

    errors: list[BaseException] = []

    def fire_os_callbacks() -> None:
        try:
            radio_handler(radio, None)
            wlan_callback(SimpleNamespace(NotificationCode=WlanNotificationAcm.SCAN_COMPLETE))
        except BaseException as exc:
            errors.append(exc)

    cb_thread = threading.Thread(target=fire_os_callbacks)
    cb_thread.start()
    cb_thread.join(2.0)
    block_worker.set()
    wait(50)

    assert not cb_thread.is_alive()
    assert errors == []


def test_wifi4_unwatched_forget_set_auto_connect_and_scan_never_leak_wlan_handle(
    wifi_env: tuple[ControllableWlan, ControllableRadio, WifiNetworks],
) -> None:
    client, _radio, wifi = wifi_env

    # Calling scan() while not watching must be a no-op and never open the handle.
    wifi.scan()
    wait(50)
    assert client.scans == 0
    assert client.opened is False
    assert wifi.property("scanning") is False
    assert not wifi._scan_timer.isActive()

    # Profile miss in forget() must close the handle reopened by _profile().
    wifi.forget("NotSaved")
    assert until(lambda: client.closes == 1)
    assert client.opened is False

    # Exception in client.forget() must still close the handle in finally.
    def boom_forget(_profile: str) -> None:
        raise ValueError("simulated forget failure")

    client.forget_hook = boom_forget
    wifi.forget("Home")
    assert until(lambda: client.closes == 2)
    assert client.opened is False
    client.forget_hook = None

    # Profile miss and exception in setAutoConnect() while not watching must both close the handle.
    wifi.setAutoConnect("NotSaved", False)
    assert until(lambda: client.closes == 3)
    assert client.opened is False

    def boom_auto(_profile: str, _auto: bool) -> None:
        raise ValueError("simulated profile update failure")

    client.auto_connect_hook = boom_auto
    wifi.setAutoConnect("Home", False)
    assert until(lambda: client.closes == 4)
    assert client.opened is False


def test_wifi5_connection_operations_are_serialized_and_stale_reconnect_is_cancelled(
    wifi_env: tuple[ControllableWlan, ControllableRadio, WifiNetworks],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _radio, wifi = wifi_env
    wifi.setProperty("watching", True)
    assert until(lambda: wifi.property("networks").property("count") == 2)

    connect_entered = threading.Event()
    connect_release = threading.Event()
    connect_calls: list[tuple[str, str, bool, bool]] = []
    disconnect_calls = 0

    def fake_connect(ssid: str, password: str, auto: bool, hidden: bool = False) -> WiFiConnectionStatus:
        connect_calls.append((ssid, password, auto, hidden))
        connect_entered.set()
        assert connect_release.wait(2.0)
        return WiFiConnectionStatus.SUCCESS

    def fake_disconnect() -> None:
        nonlocal disconnect_calls
        disconnect_calls += 1

    monkeypatch.setattr(wifi_module.wlan, "connect", fake_connect)
    monkeypatch.setattr(wifi_module.wlan, "disconnect", fake_disconnect)

    # Disconnect must be rejected while connectTo is active.
    wifi.connectTo("Office", "secret", True)
    assert connect_entered.wait(2.0)
    wifi.disconnectNetwork()
    wait(30)
    assert disconnect_calls == 0
    connect_release.set()
    assert until(lambda: wifi.property("connecting") is False)

    # Stale reconnect from setAutoConnect must be skipped if user disconnects while change() is queued.
    connect_calls.clear()
    connect_release.set()
    gate = threading.Event()
    gate_entered = threading.Event()

    def hold_worker() -> None:
        gate_entered.set()
        gate.wait(2.0)

    wifi._worker.submit(hold_worker)
    assert gate_entered.wait(2.0)
    wifi.setAutoConnect("Home", False)
    wifi.disconnectNetwork()
    gate.set()
    assert until(lambda: disconnect_calls == 1 and len(client.auto_connect_changes) == 1)
    wait(50)
    assert connect_calls == []

    # Rapid auto-connect toggles on a connected SSID must coalesce so only the latest reconnect executes.
    def instant_connect(ssid: str, password: str, auto: bool, hidden: bool = False) -> WiFiConnectionStatus:
        connect_calls.append((ssid, password, auto, hidden))
        return WiFiConnectionStatus.SUCCESS

    monkeypatch.setattr(wifi_module.wlan, "connect", instant_connect)
    gate2 = threading.Event()
    gate2_entered = threading.Event()

    def hold_worker2() -> None:
        gate2_entered.set()
        gate2.wait(2.0)

    wifi._worker.submit(hold_worker2)
    assert gate2_entered.wait(2.0)
    wifi.setAutoConnect("Home", False)
    wifi.setAutoConnect("Home", True)
    gate2.set()
    assert until(lambda: len(connect_calls) == 1 and wifi.property("connecting") is False)
    wait(50)
    assert connect_calls == [("Home", "", True, False)]

    # Failing disconnectNetwork() must still clear _disconnecting via finally.
    def failing_disconnect() -> None:
        raise OSError("disconnect failed")

    monkeypatch.setattr(wifi_module.wlan, "disconnect", failing_disconnect)
    wifi.disconnectNetwork()
    assert until(lambda: wifi._disconnecting is False)


def test_wifi6_wlan_worker_start_failure_does_not_wedge_subsequent_submits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = WlanWorker()
    real_start = threading.Thread.start
    attempts = 0

    def flaky_start(self: threading.Thread) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("simulated thread start failure")
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", flaky_start)

    ran: list[str] = []
    done = threading.Event()

    with pytest.raises(RuntimeError, match="simulated thread start failure"):
        worker.submit(lambda: ran.append("first"))
    assert worker._thread is None

    def final() -> None:
        ran.append("final")
        done.set()

    worker.submit(lambda: ran.append("second"))
    worker.stop(final)
    assert done.wait(2.0)
    assert ran == ["second", "final"]


def test_wifi7_adapter_removal_while_radio_off_updates_available_and_handles_reinsertion(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = ControllableWlan()
    current_radio: list[ControllableRadio | None] = [ControllableRadio(RadioState.ON)]
    access = SimpleNamespace(get=lambda: RadioAccessStatus.ALLOWED)
    monkeypatch.setattr(wifi_module, "WlanClient", client)
    monkeypatch.setattr(wifi_module, "wifi_radio", lambda: current_radio[0])
    monkeypatch.setattr(wifi_module, "Radio", SimpleNamespace(request_access_async=lambda: access))

    wifi = WifiNetworks()
    try:
        wifi.setProperty("watching", True)
        assert until(lambda: wifi.property("available") is True and wifi.property("enabled") is True)

        assert current_radio[0] is not None
        current_radio[0].turn(RadioState.OFF)
        assert until(lambda: wifi.property("enabled") is False)

        wifi.setProperty("watching", False)
        assert until(lambda: client.closes == 1)

        # Unplug USB Wi-Fi adapter while popup is closed and radio was OFF.
        current_radio[0] = None
        client.scan_result = ScanStatus.UNAVAILABLE

        wifi.setProperty("watching", True)
        assert until(lambda: wifi.property("available") is False)
        assert client.opened is True

        # Plug adapter back in -> INTERFACE_ARRIVAL rebinds RadioWatch and probes adapter.
        new_radio = ControllableRadio(RadioState.ON)
        current_radio[0] = new_radio
        client.scan_result = ScanStatus.SUCCESS
        client.notification(WlanNotificationAcm.INTERFACE_ARRIVAL)
        assert until(
            lambda: (
                wifi.property("available") is True and wifi.property("enabled") is True and len(new_radio.handlers) == 1
            )
        )
    finally:
        sip.delete(wifi)
        wait(20)


def test_adapt1_ipv6_only_adapter_with_zero_ifindex_is_enumerated_and_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guid_luid = UUID("11111111-2222-3333-4444-555555555555")
    guid_v6idx = UUID("66666666-7777-8888-9999-aaaaaaaaaaaa")
    luid_val = 0x0006000001000001
    friendly_a = ctypes.create_unicode_buffer("IPv6 LUID")
    friendly_b = ctypes.create_unicode_buffer("IPv6 IndexOnly")

    def fake_gaa(_family: int, _flags: int, _reserved: object, head_ptr: Any, size_ptr: Any) -> int:
        # Pack two IP_ADAPTER_ADDRESSES nodes into the caller-supplied buffer.
        struct_size = ctypes.sizeof(IP_ADAPTER_ADDRESSES)
        base_addr = ctypes.cast(head_ptr, ctypes.c_void_p).value
        assert base_addr is not None
        first = IP_ADAPTER_ADDRESSES.from_address(base_addr)
        second = IP_ADAPTER_ADDRESSES.from_address(base_addr + struct_size)

        first.Length = struct_size
        first.IfIndex = 0
        first.Ipv6IfIndex = 23
        first.Luid = luid_val
        first.IfType = 6
        ctypes.c_void_p.from_address(base_addr + IP_ADAPTER_ADDRESSES.FriendlyName.offset).value = ctypes.addressof(
            friendly_a
        )
        ctypes.c_void_p.from_address(base_addr + IP_ADAPTER_ADDRESSES.Next.offset).value = base_addr + struct_size

        second.Length = struct_size
        second.IfIndex = 0
        second.Ipv6IfIndex = 29
        second.Luid = 0
        second.IfType = 6
        ctypes.c_void_p.from_address(
            base_addr + struct_size + IP_ADAPTER_ADDRESSES.FriendlyName.offset
        ).value = ctypes.addressof(friendly_b)
        ctypes.c_void_p.from_address(base_addr + struct_size + IP_ADAPTER_ADDRESSES.Next.offset).value = 0
        return ERROR_SUCCESS

    def fake_get_if_entry2(row_ptr: Any) -> int:
        row = ctypes.cast(row_ptr, ctypes.POINTER(MIB_IF_ROW2)).contents
        if row.InterfaceLuid == luid_val:
            row.InterfaceIndex = 23
            row.InterfaceGuid[:] = guid_luid.bytes_le
            row.OutOctets = 1234
            row.InOctets = 5678
            row.OperStatus = 1
            return ERROR_SUCCESS
        if row.InterfaceLuid == 0 and row.InterfaceIndex == 29:
            row.InterfaceLuid = 0x0006000002000002
            row.InterfaceGuid[:] = guid_v6idx.bytes_le
            row.OutOctets = 100
            row.InOctets = 200
            row.OperStatus = 1
            return ERROR_SUCCESS
        return 87  # ERROR_INVALID_PARAMETER

    fake_iphlpapi = SimpleNamespace(GetAdaptersAddresses=fake_gaa, GetIfEntry2=fake_get_if_entry2)
    monkeypatch.setattr(adapters_module, "iphlpapi", fake_iphlpapi)

    assert adapter_key("IPv6 LUID") == str(guid_luid)
    adapter_a = read_adapter(str(guid_luid))
    assert adapter_a == Adapter(str(guid_luid), "IPv6 LUID", 1234, 5678, True, "", 23, luid_val)

    assert adapter_key("IPv6 IndexOnly") == str(guid_v6idx)
    adapter_b = read_adapter(str(guid_v6idx))
    assert adapter_b == Adapter(str(guid_v6idx), "IPv6 IndexOnly", 100, 200, True, "", 29, 0x0006000002000002)


def test_adapt2_read_counters_uses_luid_and_rejects_mismatched_guid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guid_a = UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    guid_b = UUID("12345678-1234-5678-1234-567812345678")
    luid_a = 0x0006000009000001
    seen_queries: list[tuple[int, int]] = []

    def fake_get_if_entry2(row_ptr: Any) -> int:
        row = ctypes.cast(row_ptr, ctypes.POINTER(MIB_IF_ROW2)).contents
        seen_queries.append((row.InterfaceLuid, row.InterfaceIndex))
        if row.InterfaceLuid == luid_a:
            row.InterfaceGuid[:] = guid_a.bytes_le
            row.OutOctets = 400
            row.InOctets = 900
            row.OperStatus = 1
            return ERROR_SUCCESS
        if row.InterfaceIndex == 17:
            # Windows reused InterfaceIndex=17 for a completely different adapter B.
            row.InterfaceGuid[:] = guid_b.bytes_le
            row.OutOctets = 99999
            row.InOctets = 88888
            row.OperStatus = 1
            return ERROR_SUCCESS
        return 87

    monkeypatch.setattr(adapters_module, "iphlpapi", SimpleNamespace(GetIfEntry2=fake_get_if_entry2))

    # LUID lookup succeeds and does not rely on mutable InterfaceIndex.
    adapter_with_luid = Adapter(str(guid_a), "VPN A", 0, 0, False, "", index=17, luid=luid_a)
    updated = read_counters(adapter_with_luid)
    assert updated is not None and (updated.uploaded, updated.downloaded, updated.connected) == (400, 900, True)
    assert seen_queries == [(luid_a, 0)]

    # Index-only lookup whose returned InterfaceGuid belongs to adapter B must return None.
    adapter_index_only = Adapter(str(guid_a), "VPN A", 0, 0, True, "", index=17, luid=0)
    assert read_counters(adapter_index_only) is None


def test_traffic1_stale_worker_failure_does_not_clobber_live_worker_or_spin_timer(
    fake_watcher: FakeWatcher,
) -> None:
    source = TrafficSampler()
    try:
        release = threading.Event()
        alive_thread = threading.Thread(target=release.wait, args=(2.0,), daemon=True)
        alive_thread.start()
        try:
            source._subscribers = {1: 1000}
            source._thread = alive_thread
            source._worker_gen = 2
            source.history = HISTORY
            emitted: list[tuple[dict[str, Any], str]] = []

            def on_changed(data: dict[str, Any], err: str) -> None:
                emitted.append((data, err))

            source.changed.connect(on_changed)

            # Stale failure from superseded worker generation 1 must be ignored.
            source._worker_failed(1)
            assert emitted == []
            assert source.history == HISTORY
            assert not source._restart.isActive()

            # Firing _restart_worker() while a healthy newer worker is alive must not spin the timer.
            source._restart_worker()
            assert not source._restart.isActive()

            # Genuine failure of the current generation still publishes error and starts restart timer.
            source._worker_failed(2)
            assert len(emitted) == 1 and emitted[0][1] == "Network statistics are unavailable."
            assert source._restart.isActive()
        finally:
            release.set()
            alive_thread.join(2.0)
    finally:
        source.stop()
        sip.delete(source)


def test_traffic2_missing_adapter_or_counter_miss_triggers_relookup(
    fake_watcher: FakeWatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connection("ethernet", "Home", adapterId="wired")
    adapter_obj = Adapter("wired", "Ethernet", 100, 200, True, "192.0.2.5", index=4, luid=10)
    conn_lookups = 0
    adapter_returns: list[Adapter | None] = [None, adapter_obj, adapter_obj]
    counter_returns: list[Adapter | None] = [
        replace(adapter_obj, downloaded=500),
        None,
        replace(adapter_obj, downloaded=900),
    ]

    def fake_read_connection(_interface: str) -> dict[str, Any]:
        nonlocal conn_lookups
        conn_lookups += 1
        return conn

    def fake_read_adapter(_key: str) -> Adapter | None:
        return adapter_returns.pop(0)

    def fake_read_counters(_adapter: Adapter) -> Adapter | None:
        return counter_returns.pop(0)

    monkeypatch.setattr(monitor_module, "read_connection", fake_read_connection)
    monkeypatch.setattr(monitor_module, "read_adapter", fake_read_adapter)
    monkeypatch.setattr(monitor_module, "read_counters", fake_read_counters)

    source = TrafficSampler()
    try:
        source._network_changed.set()
        # Tick 1: read_adapter returns None -> must set _network_changed for re-lookup.
        _key, data1 = source._sample(False)
        assert data1["ipAddress"] == ""
        assert source._network_changed.is_set()

        # Tick 2: re-looks up connection + adapter and recovers.
        _key, data2 = source._sample(False)
        assert conn_lookups == 2
        assert data2["ipAddress"] == "192.0.2.5"
        assert not source._network_changed.is_set()

        # Tick 3: read_counters returns None -> clears _adapter and sets _network_changed.
        _key, data3 = source._sample(False)
        assert data3["ipAddress"] == ""
        assert source._adapter is None
        assert source._network_changed.is_set()

        # Tick 4: re-looks up connection + adapter and recovers again.
        _key, data4 = source._sample(False)
        assert conn_lookups == 3
        assert data4["ipAddress"] == "192.0.2.5"
        assert not source._network_changed.is_set()
    finally:
        sip.delete(source)


def test_traffic3_pending_reset_is_not_dropped_when_idle(
    fake_watcher: FakeWatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = Adapter("wired", "Ethernet", 1000, 2000, True, "192.0.2.10")
    conn = connection("ethernet", "Home", adapterId="wired")
    step = 0

    def fake_read_connection(_interface: str) -> dict[str, Any]:
        return conn

    def fake_read_adapter(_key: str) -> Adapter:
        return adapter

    def fake_read_counters(current: Adapter) -> Adapter:
        nonlocal step
        step += 1
        return replace(current, uploaded=1000 + step * 500, downloaded=2000 + step * 1000)

    monkeypatch.setattr(monitor_module, "read_connection", fake_read_connection)
    monkeypatch.setattr(monitor_module, "read_adapter", fake_read_adapter)
    monkeypatch.setattr(monitor_module, "read_counters", fake_read_counters)

    source = TrafficSampler()
    try:
        # Accumulate non-zero session bytes, then call reset() and run idle loop pass with 0 subscribers.
        source._network_changed.set()
        source._sample(False)
        _, accumulated = source._sample(False)
        assert accumulated["sessionUploaded"] > 0 and accumulated["sessionDownloaded"] > 0

        source.reset()
        source._run()
        assert source._session.uploaded == 0
        assert source._session.downloaded == 0
        assert source._session.key is None
    finally:
        source.stop()
        sip.delete(source)


def test_traffic4_manual_refresh_and_idle_loading_cleanup(
    fake_watcher: FakeWatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs: list[tuple[Callable[[], object], Callable[[object, str], None]]] = []

    def schedule(work: Callable[[], object], done: Callable[[object, str], None], _failure: str) -> None:
        jobs.append((work, done))

    def fake_read_history(_key: tuple[str, str], _day: date) -> dict[str, Any]:
        return HISTORY

    monkeypatch.setattr(monitor_module, "run_in_worker", schedule)
    monkeypatch.setattr(monitor_module, "read_history", fake_read_history)

    source = TrafficSampler()
    try:
        source._subscribers = {1: 1000}
        # Part A: Manual refresh during an in-flight history request immediately kicks off a refetch on completion.
        source._publish(KEY, SAMPLE, "")
        assert len(jobs) == 1
        source.refresh()
        source._publish(KEY, SAMPLE, "")
        assert len(jobs) == 1
        jobs[0][1](HISTORY, "")
        assert len(jobs) == 2

        # Part B: Profile switch A -> B followed by last unsubscribe must clear loading and emit no idle signals.
        source._publish(OTHER, SAMPLE, "")
        assert source.history["loading"] is True
        source._subscribers.clear()
        emissions: list[None] = []
        source.historyChanged.connect(lambda: emissions.append(None))
        jobs[1][1](HISTORY, "")
        assert source.history["loading"] is False
        assert emissions == []
        assert len(jobs) == 2

        # Part C: Same-key completion with 0 subscribers must neither mutate history nor emit historyChanged.
        source._subscribers = {1: 1000}
        source._publish(OTHER, SAMPLE, "")
        assert len(jobs) == 3
        emissions.clear()
        source._subscribers.clear()
        jobs[2][1](HISTORY, "")
        assert source.history["daily"] == []
        assert source.history["loading"] is False
        assert emissions == []
    finally:
        source.stop()
        sip.delete(source)


def test_traffic5_deleted_sampler_evicted_and_idle_worker_exits_and_refreshes_on_resubscribe(
    fake_watcher: FakeWatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(TrafficSampler, "_instances", {})
    s1 = TrafficSampler.instance("Ethernet")
    sip.delete(s1)

    # Immediate instance() after deletion must never return the dangling C++ wrapper.
    s2 = TrafficSampler.instance("Ethernet")
    assert s2 is not s1 and not sip.isdeleted(s2)

    sip.delete(s2)
    assert until(lambda: "ethernet" not in TrafficSampler._instances)

    # Idle worker thread must exit when last subscriber leaves, and re-subscribing must re-set _network_changed.
    sampled = threading.Event()
    lookups = 0

    def fake_read_connection(_interface: str) -> dict[str, Any]:
        nonlocal lookups
        lookups += 1
        return connection("ethernet", "Home", adapterId="wired")

    def fake_read_adapter(_key: str) -> Adapter:
        return Adapter("wired", "Ethernet", 0, 0, True, "192.0.2.10")

    def fake_read_counters(current: Adapter) -> Adapter:
        sampled.set()
        return current

    monkeypatch.setattr(monitor_module, "read_connection", fake_read_connection)
    monkeypatch.setattr(monitor_module, "read_adapter", fake_read_adapter)
    monkeypatch.setattr(monitor_module, "read_counters", fake_read_counters)

    source = TrafficSampler("Ethernet")
    try:
        source.subscribe(1, 5000)
        assert sampled.wait(2.0)
        t1 = source._thread
        assert t1 is not None and t1.is_alive()

        source.unsubscribe(1)
        t1.join(2.0)
        assert not t1.is_alive()
        assert source._thread is None

        # Re-subscribing after being idle must force a fresh network/adapter lookup on a new worker thread.
        source._network_changed.clear()
        sampled.clear()
        source.subscribe(2, 5000)
        assert sampled.wait(2.0)
        t2 = source._thread
        assert t2 is not None and t2 is not t1 and t2.is_alive()
        assert lookups >= 2
    finally:
        source.stop()
        source._finish()
        sip.delete(source)
