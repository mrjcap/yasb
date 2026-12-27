# pyright: reportPrivateUsage=false, reportUnknownLambdaType=false

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6 import sip
from PyQt6.QtGui import QGuiApplication
from winrt.windows.devices.radios import RadioAccessStatus, RadioKind, RadioState
from winrt.windows.security.authorization.appcapabilityaccess import AppCapabilityAccessStatus

from core.services.network import connections as connections_module
from core.services.network import wifi as wifi_module
from core.services.network.connections import ConnectionWatcher
from core.services.network.wifi import RadioWatch, WifiNetworks
from core.services.network_traffic.monitor import TrafficSampler
from tests.support.network import FakeWatcher
from tests.support.qt import wait


def test_nb001_radio_watch_initial_vs_live_cannot_invert_ui_state(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NB-001: A delayed initial snapshot must receive a lower seq than a subsequent live event."""

    class _ControllableRadio:
        def __init__(self) -> None:
            self.kind = RadioKind.WI_FI
            self.state = RadioState.OFF
            self.handlers: list[Any] = []

        def add_state_changed(self, handler: Any) -> int:
            self.handlers.append(handler)
            return len(self.handlers)

        def remove_state_changed(self, _token: int) -> None:
            if self.handlers:
                self.handlers.pop()

    radio = _ControllableRadio()
    events: list[tuple[int, bool, bool]] = []
    initial_entered = threading.Event()
    release_initial = threading.Event()

    def on_event(seq: int, on: bool, changed: bool) -> None:
        events.append((seq, on, changed))
        if not changed:
            initial_entered.set()
            assert release_initial.wait(timeout=2.0)

    monkeypatch.setattr(wifi_module, "wifi_radio", lambda: radio)
    watch = RadioWatch(lambda _on: None, on_event=on_event)
    starter = threading.Thread(target=watch.start, daemon=True)
    starter.start()
    assert initial_entered.wait(timeout=2.0)

    # Radio turns ON and live callback runs while initial delivery is paused.
    radio.state = RadioState.ON
    radio.handlers[0](radio, None)
    release_initial.set()
    starter.join(timeout=2.0)
    assert not starter.is_alive()

    # Live event must have a strictly higher seq than the earlier initial read.
    assert len(events) == 2
    initial_evt = next(e for e in events if not e[2])
    live_evt = next(e for e in events if e[2])
    assert live_evt[0] > initial_evt[0]
    assert live_evt[1] is True

    # Delivering live first, then delayed initial, must keep WifiNetworks enabled=True.
    wifi = WifiNetworks()
    try:
        wifi._on_radio(*live_evt)
        wifi._on_radio(*initial_evt)
        assert wifi.property("enabled") is True
        assert wifi._applied_radio_seq == live_evt[0]
    finally:
        sip.delete(wifi)
        wait(10)


def test_nb001_radio_watch_stale_live_callback_superseded_by_newer_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NB-001: A live callback reading a stale OFF state is dropped once a newer callback enters."""
    cb1_in_state = threading.Event()
    release_cb1 = threading.Event()
    read_count = 0

    class _RacingRadio:
        def __init__(self) -> None:
            self.kind = RadioKind.WI_FI
            self._state = RadioState.OFF
            self.handler: Any = None

        @property
        def state(self) -> RadioState:
            nonlocal read_count
            read_count += 1
            if read_count == 2:
                # First callback read (read_count=1 is initial_on): pause before returning OFF.
                cb1_in_state.set()
                assert release_cb1.wait(timeout=2.0)
                return RadioState.OFF
            return self._state

        def add_state_changed(self, handler: Any) -> int:
            self.handler = handler
            return 1

        def remove_state_changed(self, _token: int) -> None:
            pass

    radio = _RacingRadio()
    events: list[tuple[int, bool, bool]] = []
    monkeypatch.setattr(wifi_module, "wifi_radio", lambda: radio)

    watch = RadioWatch(lambda _on: None, on_event=lambda seq, on, changed: events.append((seq, on, changed)))
    watch.start()
    events.clear()

    cb1 = threading.Thread(target=radio.handler, args=(radio, None), daemon=True)
    cb1.start()
    assert cb1_in_state.wait(timeout=2.0)

    # Radio turns ON and a second callback completes while cb1 is stalled inside state read.
    radio._state = RadioState.ON
    radio.handler(radio, None)
    release_cb1.set()
    cb1.join(timeout=2.0)
    assert not cb1.is_alive()

    # Only the newer ON event may be emitted; stale OFF read from cb1 must be dropped.
    assert len(events) == 1
    assert events[0][1] is True
    assert events[0][2] is True


def test_nb002_connection_watcher_location_change_reads_under_lock(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NB-002: _on_location_changed holds _lock across check_access() so stale ALLOWED cannot beat DENIED."""
    monkeypatch.setattr(
        connections_module,
        "NetworkInformation",
        SimpleNamespace(
            add_network_status_changed=lambda _h: 1,
            remove_network_status_changed=lambda _t: None,
        ),
    )
    watcher = ConnectionWatcher()
    try:
        lock_held_during_check: list[bool] = []
        access_state = [AppCapabilityAccessStatus.ALLOWED]

        class _ProbingLocation:
            def check_access(self) -> AppCapabilityAccessStatus:
                acquired = watcher._lock.acquire(blocking=False)
                if acquired:
                    watcher._lock.release()
                lock_held_during_check.append(not acquired)
                return access_state[0]

        loc = _ProbingLocation()
        watcher._on_location_changed(loc)  # type: ignore[arg-type]
        assert lock_held_during_check == [True]
        assert watcher._location_allowed is True

        # Revoking access updates atomically under _lock.
        access_state[0] = AppCapabilityAccessStatus.DENIED_BY_USER
        watcher._on_location_changed(loc)  # type: ignore[arg-type]
        assert lock_held_during_check == [True, True]
        assert watcher._location_allowed is False
    finally:
        watcher.stop()
        sip.delete(watcher)


def test_nb003_traffic_sampler_start_worker_aborts_after_stop_and_blocks_duplicate(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NB-003: _start_worker re-checks _stopping and live _thread under _lock before starting a thread."""
    monkeypatch.setattr(ConnectionWatcher, "instance", lambda: FakeWatcher())
    sampler = TrafficSampler()
    try:
        # Case 1: stop() completes before _start_worker() acquires _lock -> no thread spawned.
        sampler.stop()
        sampler._start_worker()
        assert sampler._thread is None
    finally:
        sip.delete(sampler)

    # Case 2: Duplicate _start_worker() while a live worker exists must not replace or duplicate _thread.
    sampler2 = TrafficSampler()
    release = threading.Event()
    alive = threading.Thread(target=release.wait, args=(2.0,), daemon=True)
    alive.start()
    try:
        with sampler2._lock:
            sampler2._thread = alive
        sampler2._start_worker()
        assert sampler2._thread is alive
    finally:
        release.set()
        alive.join(timeout=2.0)
        sampler2.stop()
        sip.delete(sampler2)


def test_nb001_wifi_networks_uses_sequenced_radio_watch(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    """NB-001: WifiNetworks rejects duplicate or older radio sequence numbers."""
    monkeypatch.setattr(
        wifi_module,
        "Radio",
        SimpleNamespace(request_access_async=lambda: SimpleNamespace(get=lambda: RadioAccessStatus.ALLOWED)),
    )
    wifi = WifiNetworks()
    try:
        wifi._on_radio(5, True, True)
        assert wifi.property("enabled") is True
        assert wifi._applied_radio_seq == 5

        # Duplicate and stale seq numbers are both rejected.
        wifi._on_radio(5, False, True)
        wifi._on_radio(4, False, True)
        assert wifi.property("enabled") is True
        assert wifi._applied_radio_seq == 5

        # Strictly newer seq updates state.
        wifi._on_radio(6, False, True)
        assert wifi.property("enabled") is False
        assert wifi._applied_radio_seq == 6
    finally:
        sip.delete(wifi)
        wait(10)
