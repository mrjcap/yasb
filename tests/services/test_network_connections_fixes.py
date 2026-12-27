# pyright: reportPrivateUsage=false

from __future__ import annotations

import ctypes
import threading
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6 import sip
from PyQt6.QtGui import QGuiApplication
from winrt.windows.security.authorization.appcapabilityaccess import AppCapabilityAccessStatus

from core.services.network import connections as connections_module
from core.services.network.connections import ConnectionWatcher
from core.utils.win32.constants import WlanNotificationMsm
from core.utils.win32.structs import GUID
from tests.support.network import connection
from tests.support.qt import wait

ADAPTER_A = "9f2c1e5a-0b6d-4c3e-8a71-5d4f6e7a8b9c"
ADAPTER_B = "b14d2f6c-1c7e-4d5f-9b82-6e5a7f8b9c0d"
ADAPTER_C = "c25e3a7d-2d8f-4e6a-ac93-7f6b8a9c0d1e"

WIFI_A = connection("wifi", "Home", adapterId=ADAPTER_A, signal=75, ipAddress="192.168.0.10")
ETHERNET = connection("ethernet", "Ethernet", ipAddress="10.0.0.5")


def until(condition: Callable[[], bool], timeout: int = 1500) -> bool:
    for _ in range(timeout // 10):
        if condition():
            return True
        wait(10)
    return condition()


def make_wlan_notification(adapter_id: str, quality: int) -> tuple[ctypes.c_ulong, SimpleNamespace]:
    value = ctypes.c_ulong(quality)
    data = SimpleNamespace(
        NotificationCode=WlanNotificationMsm.SIGNAL_QUALITY_CHANGE,
        pData=ctypes.addressof(value),
        InterfaceGuid=GUID.from_string(adapter_id),
    )
    return value, data


class ControllableWindows:
    """Fake Windows network/WLAN backend with optional synchronization hooks."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.connection: dict[str, Any] | None = dict(WIFI_A)
        self.location = True
        self.opened = False
        self.notifying = False
        self.qualities: dict[str, int] = {ADAPTER_A: 60}
        self.on_wlan: Callable[[Any], None] | None = None
        self.read_hook: Callable[[], dict[str, Any] | None] | None = None
        self.qualities_hook: Callable[[], dict[str, int]] | None = None
        self.close_hook: Callable[[], None] | None = None
        self.reads = 0
        self.wlan_creates = 0
        self.handlers: list[Callable[[object], None]] = []
        self.location_handlers: list[Callable[[Any, Any], None]] = []
        monkeypatch.setattr(connections_module, "read_connection", self.read)
        monkeypatch.setattr(connections_module, "NetworkInformation", self)
        monkeypatch.setattr(connections_module, "WlanClient", self.wlan)
        monkeypatch.setattr(connections_module, "AppCapability", self)

    def read(self) -> dict[str, Any] | None:
        self.reads += 1
        if self.read_hook is not None:
            return self.read_hook()
        return dict(self.connection) if self.connection is not None else None

    def add_network_status_changed(self, handler: Callable[[object], None]) -> int:
        self.handlers.append(handler)
        return len(self.handlers)

    def remove_network_status_changed(self, _token: int) -> None:
        if self.handlers:
            self.handlers.pop()

    def network_changed(self) -> None:
        for handler in list(self.handlers):
            handler(None)

    def create(self, _capability: str) -> ControllableWindows:
        return self

    def check_access(self) -> AppCapabilityAccessStatus:
        return AppCapabilityAccessStatus.ALLOWED if self.location else AppCapabilityAccessStatus.DENIED_BY_USER

    def add_access_changed(self, handler: Callable[[Any, Any], None]) -> int:
        self.location_handlers.append(handler)
        return len(self.location_handlers)

    def remove_access_changed(self, _token: int) -> None:
        if self.location_handlers:
            self.location_handlers.pop()

    def location_changed(self, location: bool) -> None:
        self.location = location
        for handler in list(self.location_handlers):
            handler(self, None)

    def wlan(self, on_notification: Callable[[Any], None], _source: int) -> ControllableWindows:
        self.wlan_creates += 1
        self.on_wlan = on_notification
        return self

    def open(self) -> bool:
        if not self.opened:
            self.opened = True
            self.notifying = self.location
        return True

    def connected_qualities(self) -> dict[str, int]:
        if self.qualities_hook is not None:
            return self.qualities_hook()
        return dict(self.qualities)

    def close(self) -> None:
        if self.close_hook is not None:
            self.close_hook()
        self.opened = False
        self.notifying = False

    def emit_wlan(self, adapter_id: str, quality: int) -> None:
        _keepalive, data = make_wlan_notification(adapter_id, quality)
        assert self.on_wlan is not None
        self.on_wlan(data)


@pytest.fixture
def windows(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> ControllableWindows:
    return ControllableWindows(monkeypatch)


@pytest.fixture
def watcher(windows: ControllableWindows) -> Iterator[ConnectionWatcher]:
    instance = ConnectionWatcher()
    yield instance
    instance.stop()
    sip.delete(instance)


@pytest.mark.parametrize(("snapshot_quality", "callback_quality"), [(60, 92), (80, 35)])
def test_concurrent_on_wlan_during_read_is_not_clobbered(
    windows: ControllableWindows,
    watcher: ConnectionWatcher,
    snapshot_quality: int,
    callback_quality: int,
) -> None:
    """CW-1: A newer _on_wlan() signal arriving while connected_qualities() runs must survive _read() commit."""
    entered_qualities = threading.Event()
    allow_qualities_return = threading.Event()

    def blocking_qualities() -> dict[str, int]:
        entered_qualities.set()
        assert allow_qualities_return.wait(timeout=2.0)
        return {ADAPTER_A: snapshot_quality}

    windows.qualities_hook = blocking_qualities
    watcher.subscribe(1, 500)

    assert entered_qualities.wait(timeout=2.0), "worker did not reach connected_qualities()"
    # Deliver a newer WLAN signal callback concurrently from another thread before connected_qualities() returns.
    cb_thread = threading.Thread(target=windows.emit_wlan, args=(ADAPTER_A, callback_quality))
    cb_thread.start()
    cb_thread.join(timeout=2.0)
    assert not cb_thread.is_alive()

    allow_qualities_return.set()
    assert until(lambda: watcher.connection["signal"] == callback_quality)
    assert watcher._qualities[ADAPTER_A] == callback_quality


def test_read_merges_newer_wlan_updates_and_removes_stale_adapters(
    windows: ControllableWindows,
    watcher: ConnectionWatcher,
) -> None:
    """CW-1: _read() preserves adapters updated after snapshot_gen and safely drops disconnected stale adapters."""
    watcher._location_allowed = True
    windows.on_wlan = watcher._on_wlan

    # Seed two older callback values before _read() snapshots _quality_gen.
    windows.emit_wlan(ADAPTER_A, 50)
    windows.emit_wlan(ADAPTER_B, 40)

    def hooked_qualities() -> dict[str, int]:
        # While connected_qualities() is in flight, ADAPTER_A gets a newer event and ADAPTER_C appears.
        # ADAPTER_B is absent from the snapshot and received no newer event, so it must be removed.
        windows.emit_wlan(ADAPTER_A, 88)
        windows.emit_wlan(ADAPTER_C, 77)
        return {ADAPTER_A: 55}

    windows.qualities_hook = hooked_qualities
    watcher._read(windows, showing_signal=True)  # type: ignore[arg-type]

    assert watcher._qualities == {ADAPTER_A: 88, ADAPTER_C: 77}
    assert set(watcher._quality_gens) == {ADAPTER_A, ADAPTER_C}


def test_read_clears_qualities_when_closing_wlan_even_if_callback_fires_before_close(
    windows: ControllableWindows,
    watcher: ConnectionWatcher,
) -> None:
    """CW-1 edge case: Disabling WLAN tracking clears _qualities even if an event fired during wlan.close()."""
    watcher._location_allowed = False
    windows.on_wlan = watcher._on_wlan
    windows.close_hook = lambda: windows.emit_wlan(ADAPTER_A, 99)

    watcher._read(windows, showing_signal=True)  # type: ignore[arg-type]

    assert watcher._qualities == {}
    assert watcher._quality_gens == {}


def test_subscribe_stop_subscribe_restarts_worker_cleanly(
    windows: ControllableWindows,
    watcher: ConnectionWatcher,
) -> None:
    """CW-2: stop() resets _thread once exited, and a subsequent subscribe() resets _stopping and restarts."""
    windows.connection = WIFI_A
    windows.qualities = {ADAPTER_A: 64}
    watcher.subscribe(1, 500)
    assert until(lambda: watcher.connection["signal"] == 64)
    first_thread = watcher._thread
    assert first_thread is not None and first_thread.is_alive()

    watcher.stop()
    assert not first_thread.is_alive()
    assert watcher._thread is None
    assert watcher._stopping is True

    # Change connection while stopped and restart via subscribe().
    windows.connection = ETHERNET
    watcher.subscribe(2, 500)
    assert until(lambda: watcher.connection == ETHERNET)
    second_thread = watcher._thread
    assert second_thread is not None and second_thread is not first_thread and second_thread.is_alive()
    assert watcher._stopping is False


def test_concurrent_subscribe_starts_single_worker_thread(
    windows: ControllableWindows,
    watcher: ConnectionWatcher,
) -> None:
    """CW-2: Concurrent subscribe() calls are serialized under _lock and spawn only one worker thread."""
    barrier = threading.Barrier(6)
    seen_threads: list[threading.Thread | None] = []
    seen_lock = threading.Lock()

    def caller(idx: int) -> None:
        barrier.wait(timeout=2.0)
        watcher.subscribe(idx, 500)
        with seen_lock:
            seen_threads.append(watcher._thread)

    callers = [threading.Thread(target=caller, args=(i,)) for i in range(6)]
    for t in callers:
        t.start()
    for t in callers:
        t.join(timeout=3.0)
        assert not t.is_alive()

    assert until(lambda: watcher.connection["signal"] == 60)
    unique_threads = {t for t in seen_threads if t is not None}
    assert len(unique_threads) == 1
    assert windows.wlan_creates == 1


def test_stop_join_timeout_keeps_thread_tracked_and_prevents_double_thread(
    windows: ControllableWindows,
    watcher: ConnectionWatcher,
) -> None:
    """CW-2: If join(2) times out while the worker is still alive, _thread stays tracked and blocks a second thread."""
    entered_read = threading.Event()
    release_read = threading.Event()

    def slow_read() -> dict[str, Any] | None:
        entered_read.set()
        release_read.wait(timeout=5.0)
        return dict(windows.connection) if windows.connection is not None else None

    windows.read_hook = slow_read
    watcher.subscribe(1, 500)
    assert entered_read.wait(timeout=2.0)
    first_thread = watcher._thread
    assert first_thread is not None and first_thread.is_alive()

    # stop() will hit its 2s join timeout because slow_read is still blocked.
    watcher.stop()
    assert first_thread.is_alive()
    assert watcher._thread is first_thread
    assert watcher._stopping is True

    # Calling subscribe() while the timed-out thread is still alive must NOT spawn a second thread or clear _stopping.
    watcher.subscribe(2, 500)
    assert watcher._thread is first_thread
    assert watcher._stopping is True

    # Let the stuck worker exit cleanly; once dead, subscribe() can safely restart a fresh worker.
    windows.read_hook = None
    windows.connection = ETHERNET
    release_read.set()
    first_thread.join(timeout=2.0)
    assert not first_thread.is_alive()

    watcher.subscribe(2, 500)
    assert until(lambda: watcher.connection == ETHERNET)
    restarted_thread = watcher._thread
    assert restarted_thread is not None and restarted_thread is not first_thread and restarted_thread.is_alive()
    assert watcher._stopping is False

    watcher.stop()
    assert watcher._thread is None
