# pyright: reportPrivateUsage=false

import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from PyQt6 import sip
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QGuiApplication

from core.services.windows_desktops import service as service_module
from core.services.windows_desktops.com import DesktopInfo, VirtualDesktopError
from core.services.windows_desktops.notification import DesktopEvent
from core.services.windows_desktops.service import WindowsDesktopService


class FakeApi:
    """In-memory stand-in for VirtualDesktopApi."""

    def __init__(self) -> None:
        self.desktops: list[DesktopInfo] = [
            DesktopInfo(1, "guid-1", "One"),
            DesktopInfo(2, "guid-2", "Two"),
        ]
        self.current: str = "guid-1"
        self.populated: frozenset[str] = frozenset({"guid-1"})
        self.fail_current_guid = False
        self.events: list[str] = []
        self.removed_guids: list[str] = []

    def list_desktops(self) -> list[DesktopInfo]:
        return list(self.desktops)

    def current_guid(self) -> str:
        if self.fail_current_guid:
            raise VirtualDesktopError("Explorer unavailable")
        return self.current

    def populated_guids(self) -> frozenset[str]:
        return self.populated

    def reset(self) -> None:
        self.events.append("api.reset")

    def remove(self, guid: str) -> None:
        self.removed_guids.append(guid)


class FakeListener:
    """Tracks COM notification sink start/stop lifecycle without real COM calls."""

    instances: list[FakeListener] = []
    start_results: list[bool] = []
    events: list[str] = []

    def __init__(self, on_event: Callable[[DesktopEvent], None], api: Any = None) -> None:
        self.id = len(FakeListener.instances) + 1
        self.on_event = on_event
        self.api = api
        self._active = False
        self.start_calls = 0
        self.stop_calls = 0
        FakeListener.instances.append(self)

    @property
    def active(self) -> bool:
        return self._active

    def start(self) -> bool:
        self.start_calls += 1
        result = FakeListener.start_results.pop(0) if FakeListener.start_results else True
        FakeListener.events.append(f"listener{self.id}.start:{result}")
        self._active = result
        return result

    def stop(self) -> None:
        self.stop_calls += 1
        FakeListener.events.append(f"listener{self.id}.stop")
        self._active = False


@pytest.fixture
def desktop_service(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[WindowsDesktopService, FakeApi]]:
    FakeListener.instances = []
    FakeListener.start_results = []
    FakeListener.events = []

    api = FakeApi()
    FakeListener.events = api.events

    WindowsDesktopService._instance = None
    WindowsDesktopService._init_done = False

    def noop_window_message(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(service_module, "get_api", lambda: api)
    monkeypatch.setattr(service_module, "window_message", noop_window_message)
    monkeypatch.setattr(service_module, "DesktopNotificationListener", FakeListener)

    svc = WindowsDesktopService()
    try:
        yield svc, api
    finally:
        try:
            qapp.aboutToQuit.disconnect(svc._stop_thread)
        except TypeError:
            pass
        svc._stop_thread()
        sip.delete(svc)
        WindowsDesktopService._instance = None
        WindowsDesktopService._init_done = False


def _connect_updated(
    svc: WindowsDesktopService,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    updated: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def record(info: dict[str, Any], flags: dict[str, Any]) -> None:
        updated.append((info, flags))

    svc.desktops_updated.connect(record, Qt.ConnectionType.DirectConnection)
    return updated


# ---------------------------------------------------------------------------
# WD-01: _apply_pending() must not suppress desktops_updated on desktop switch
# ---------------------------------------------------------------------------


def test_wd01_apply_pending_emits_desktops_updated_on_normal_switch(
    desktop_service: tuple[WindowsDesktopService, FakeApi],
) -> None:
    svc, api = desktop_service
    changed: list[dict[str, Any]] = []
    svc.desktop_changed.connect(changed.append, Qt.ConnectionType.DirectConnection)
    updated = _connect_updated(svc)

    api.current = "guid-2"

    def trigger_switch() -> None:
        svc._pending_current_changed = True
        svc._pending_set_changed = False
        svc._pending_buttons = False
        svc._pending_populated = False
        svc._apply_pending()

    svc._call_in_thread(trigger_switch, 2.0)

    assert changed == [{"index": 2}]
    assert updated == [({"index": 2}, {"update_buttons": False})]
    assert svc._last_number == 2
    assert svc._last_count == 2

    # A repeat notification with no net change should still suppress a no-op desktops_updated.
    changed.clear()
    updated.clear()
    svc._call_in_thread(trigger_switch, 2.0)

    assert changed == [{"index": 2}]
    assert updated == []


def test_wd01_apply_pending_does_not_double_emit_on_combined_switch_and_set_change(
    desktop_service: tuple[WindowsDesktopService, FakeApi],
) -> None:
    svc, api = desktop_service
    changed: list[dict[str, Any]] = []
    svc.desktop_changed.connect(changed.append, Qt.ConnectionType.DirectConnection)
    updated = _connect_updated(svc)

    api.desktops.append(DesktopInfo(3, "guid-3", "Three"))
    api.current = "guid-3"

    def trigger_combined() -> None:
        svc._pending_current_changed = True
        svc._pending_set_changed = True
        svc._pending_buttons = False
        svc._pending_populated = False
        svc._apply_pending()

    svc._call_in_thread(trigger_combined, 2.0)

    assert changed == [{"index": 3}]
    assert updated == [({"index": 3}, {"update_buttons": False})]


def test_wd01_apply_pending_rename_emits_only_desktops_updated(
    desktop_service: tuple[WindowsDesktopService, FakeApi],
) -> None:
    svc, api = desktop_service
    changed: list[dict[str, Any]] = []
    svc.desktop_changed.connect(changed.append, Qt.ConnectionType.DirectConnection)
    updated = _connect_updated(svc)

    api.desktops[0] = DesktopInfo(1, "guid-1", "Renamed")

    def trigger_rename() -> None:
        svc._pending_current_changed = False
        svc._pending_set_changed = True
        svc._pending_buttons = True
        svc._pending_populated = False
        svc._apply_pending()

    svc._call_in_thread(trigger_rename, 2.0)

    assert changed == []
    assert updated == [({"index": 1}, {"update_buttons": True})]


# ---------------------------------------------------------------------------
# WD-02: _check_shell() must stop old listener & re-register even while polling
# ---------------------------------------------------------------------------


def test_wd02_check_shell_stops_old_active_listener_before_replacing(
    desktop_service: tuple[WindowsDesktopService, FakeApi],
) -> None:
    svc, api = desktop_service
    updated = _connect_updated(svc)

    svc._call_in_thread(svc._start_listening, 2.0)
    assert len(FakeListener.instances) == 1
    old_listener = FakeListener.instances[0]
    assert old_listener.active is True

    api.events.clear()
    api.fail_current_guid = True
    svc._call_in_thread(svc._check_shell, 2.0)

    # Allow the queued _force_refresh job emitted by notify_desktops_updated to drain.
    api.fail_current_guid = False
    svc._call_in_thread(lambda: None, 2.0)

    assert len(FakeListener.instances) == 2
    new_listener = FakeListener.instances[1]
    assert old_listener.stop_calls == 1
    assert old_listener.active is False
    assert svc._listener is new_listener
    assert new_listener.start_calls == 1
    assert new_listener.active is True
    assert svc._timer is None
    assert api.events == ["listener1.stop", "api.reset", "listener2.start:True"]
    assert updated == [({"index": 1}, {"update_buttons": True})]


def test_wd02_check_shell_stops_old_listener_and_starts_polling_when_restart_fails(
    desktop_service: tuple[WindowsDesktopService, FakeApi],
) -> None:
    svc, api = desktop_service
    svc._call_in_thread(svc._start_listening, 2.0)
    old_listener = FakeListener.instances[0]
    assert old_listener.active is True

    FakeListener.start_results = [False]
    api.fail_current_guid = True
    svc._call_in_thread(svc._check_shell, 2.0)

    new_listener = FakeListener.instances[1]
    assert old_listener.stop_calls == 1
    assert old_listener.active is False
    assert svc._listener is new_listener
    assert new_listener.start_calls == 1
    assert new_listener.active is False
    assert svc._timer is not None
    assert svc._call_in_thread(lambda: svc._timer is not None and svc._timer.isActive(), 2.0)


def test_wd02_check_shell_reregisters_and_stops_polling_timer_when_already_polling(
    desktop_service: tuple[WindowsDesktopService, FakeApi],
) -> None:
    svc, api = desktop_service
    updated = _connect_updated(svc)

    # First start fails -> polling fallback timer starts.
    FakeListener.start_results = [False, True]
    svc._call_in_thread(svc._start_listening, 2.0)
    old_listener = FakeListener.instances[0]
    old_timer = svc._timer
    assert old_listener.active is False
    assert old_timer is not None
    assert svc._call_in_thread(old_timer.isActive, 2.0)

    # Explorer restarts while polling is active; new listener succeeds and must stop polling.
    api.fail_current_guid = True
    svc._call_in_thread(svc._check_shell, 2.0)
    api.fail_current_guid = False
    svc._call_in_thread(lambda: None, 2.0)

    assert len(FakeListener.instances) == 2
    new_listener = FakeListener.instances[1]
    assert old_listener.stop_calls == 1
    assert new_listener.start_calls == 1
    assert new_listener.active is True
    assert svc._timer is None
    assert not svc._call_in_thread(old_timer.isActive, 2.0)
    assert updated == [({"index": 1}, {"update_buttons": True})]


def test_wd02_start_listening_stops_polling_when_sink_registers(
    desktop_service: tuple[WindowsDesktopService, FakeApi],
) -> None:
    svc, _api = desktop_service
    FakeListener.start_results = [False, True]

    svc._call_in_thread(svc._start_listening, 2.0)
    old_timer = svc._timer
    assert old_timer is not None
    assert svc._listener is not None and not svc._listener.active

    # A second widget registers after the shell starts accepting sinks.
    svc._call_in_thread(svc._start_listening, 2.0)
    assert svc._listener.active is True
    assert svc._timer is None
    assert not svc._call_in_thread(old_timer.isActive, 2.0)


# ---------------------------------------------------------------------------
# WD-03: Thread safety of _shell_check_queued and cross-thread snapshot state
# ---------------------------------------------------------------------------


def test_wd03_lock_never_held_while_emitting_signals(
    desktop_service: tuple[WindowsDesktopService, FakeApi],
) -> None:
    svc, api = desktop_service
    lock_states: list[tuple[str, bool]] = []

    def probe(name: str) -> None:
        acquired = svc._state_lock.acquire(blocking=False)
        if acquired:
            svc._state_lock.release()
        lock_states.append((name, acquired))

    svc.desktop_changed.connect(lambda *_: probe("desktop_changed"), Qt.ConnectionType.DirectConnection)
    svc.desktops_updated.connect(lambda *_: probe("desktops_updated"), Qt.ConnectionType.DirectConnection)
    svc.populated_changed.connect(lambda *_: probe("populated_changed"), Qt.ConnectionType.DirectConnection)
    svc._job_queued.connect(lambda *_: probe("_job_queued"), Qt.ConnectionType.DirectConnection)

    api.current = "guid-2"
    api.populated = frozenset({"guid-2"})

    def run_pending() -> None:
        svc._pending_current_changed = True
        svc._pending_populated = True
        svc._apply_pending()

    svc._call_in_thread(run_pending, 2.0)
    svc._on_taskbar_created()
    svc._call_in_thread(lambda: None, 2.0)

    emitted_names = {name for name, _ in lock_states}
    assert {"desktop_changed", "desktops_updated", "populated_changed", "_job_queued"} <= emitted_names
    assert all(acquired for _, acquired in lock_states), f"Lock held during signal emit: {lock_states}"


def test_wd03_taskbar_created_coalesces_under_lock_and_allows_requeue_after_check(
    desktop_service: tuple[WindowsDesktopService, FakeApi], monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, _api = desktop_service
    queued: list[Callable[[], object]] = []

    with monkeypatch.context() as mp:
        mp.setattr(svc, "_run_in_thread", queued.append)
        barrier = threading.Barrier(8)
        errors: list[BaseException] = []

        def fire_taskbar_created() -> None:
            try:
                barrier.wait(timeout=2.0)
                for _ in range(25):
                    svc._on_taskbar_created()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=fire_taskbar_created) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        assert errors == []
        assert len(queued) == 1
        assert svc._shell_check_queued is True

    # Running _check_shell clears the flag under lock so another restart can queue again.
    svc._call_in_thread(svc._check_shell, 2.0)
    assert svc._shell_check_queued is False

    with monkeypatch.context() as mp:
        mp.setattr(svc, "_run_in_thread", queued.append)
        svc._on_taskbar_created()
    assert len(queued) == 2


def test_wd03_concurrent_reload_and_snapshot_getters_prevent_torn_reads(
    desktop_service: tuple[WindowsDesktopService, FakeApi], monkeypatch: pytest.MonkeyPatch
) -> None:
    svc, api = desktop_service
    gen_a = ([DesktopInfo(1, "A1", "Alpha1"), DesktopInfo(2, "A2", "Alpha2")], "A2", frozenset({"A2"}))
    gen_b = ([DesktopInfo(1, "B1", "Beta1")], "B1", frozenset({"B1"}))

    # Initialize with gen_a before starting concurrent readers.
    api.desktops, api.current, api.populated = list(gen_a[0]), gen_a[1], gen_a[2]
    svc._call_in_thread(svc._reload_desktops, 2.0)
    svc._call_in_thread(svc._refresh_populated, 2.0)

    queued_jobs: list[Callable[[], object]] = []
    stop_event = threading.Event()
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            for i in range(400):
                desktops, current, populated = gen_a if i % 2 == 0 else gen_b
                api.desktops = list(desktops)
                api.current = current
                api.populated = populated
                svc._reload_desktops()
                svc._refresh_populated()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            stop_event.set()

    def reader() -> None:
        try:
            while not stop_event.is_set():
                current = WindowsDesktopService.get_current_desktop()
                assert current.guid in {"A2", "B1"}, f"Torn current desktop: {current}"
                assert current.number in {1, 2}

                desktops = WindowsDesktopService.get_desktops()
                assert desktops in (gen_a[0], gen_b[0]), f"Unexpected snapshot: {desktops}"
                # Mutating the returned copy must not corrupt internal state.
                desktops.clear()

                populated = WindowsDesktopService.get_populated_desktops()
                assert populated <= {1, 2}

                WindowsDesktopService.remove_desktop(1)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    with monkeypatch.context() as mp:
        mp.setattr(svc, "_run_in_thread", queued_jobs.append)
        writer_thread = threading.Thread(target=writer)
        reader_threads = [threading.Thread(target=reader) for _ in range(4)]
        for t in reader_threads:
            t.start()
        writer_thread.start()
        writer_thread.join(timeout=10.0)
        for t in reader_threads:
            t.join(timeout=10.0)

    assert errors == []
    # Internal snapshot was never cleared by reader mutations.
    assert WindowsDesktopService.get_desktops() in (gen_a[0], gen_b[0])
