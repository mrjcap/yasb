# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

import gc
import threading
import weakref
from collections.abc import Iterator
from ctypes import create_string_buffer
from typing import Any

import pytest
from PyQt6.QtCore import QCoreApplication, QObject, pyqtSignal
from PyQt6.QtGui import QGuiApplication

from core.services.logitech import hid_io, hidpp
from core.services.logitech import manager as manager_module
from core.services.logitech import monitor as monitor_module
from core.services.logitech.hid_io import Collection, CollectionInfo
from core.services.logitech.manager import MAX_COLLECTIONS, Endpoint, LogitechManager
from core.services.logitech.monitor import LogitechMonitor


class _DummyArrivals:
    def __init__(self, _on_arrival: Any) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def reset_singleton() -> Iterator[None]:
    LogitechManager._instance = None
    LogitechManager._users = 0
    yield
    inst = LogitechManager._instance
    LogitechManager._instance = None
    LogitechManager._users = 0
    if inst is not None:
        inst.stop()


# ---------------------------------------------------------------------------
# LOGI-001: Wake handle SetEvent vs CloseHandle synchronization
# ---------------------------------------------------------------------------


def test_logi001_no_set_event_after_close_on_worker_exception(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, int]] = []
    closed: set[int] = set()
    next_handle = 0x100

    def fake_create_event(*_args: Any) -> int:
        nonlocal next_handle
        next_handle += 1
        return next_handle

    def fake_set_event(handle: int) -> bool:
        assert handle not in closed, f"SetEvent called on closed handle {handle}"
        events.append(("set", handle))
        return True

    def fake_close_handle(handle: int) -> int:
        assert handle not in closed, f"Double CloseHandle on {handle}"
        closed.add(handle)
        events.append(("close", handle))
        return 1

    monkeypatch.setattr(manager_module, "CreateEvent", fake_create_event)
    monkeypatch.setattr(manager_module, "SetEvent", fake_set_event)
    monkeypatch.setattr(manager_module, "CloseHandle", fake_close_handle)
    monkeypatch.setattr(manager_module, "HidArrivals", _DummyArrivals)

    mgr = LogitechManager()
    wake = mgr._wake

    def boom() -> None:
        raise RuntimeError("simulated worker crash")

    monkeypatch.setattr(mgr, "_take_commands", boom)
    mgr.start()
    mgr._thread.join(timeout=2)
    assert not mgr._thread.is_alive()
    assert wake in closed
    assert mgr._stopping is True
    assert mgr._wake == 0

    # Subsequent calls must not signal or double-close the dead handle.
    assert mgr._command("rescan") is False
    assert mgr.refresh() is False
    mgr.stop()
    assert events.count(("close", wake)) == 1


def test_logi001_concurrent_command_and_close_wake_never_uses_closed_handle(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_lock = threading.Lock()
    closed_handles: set[int] = set()
    violations: list[str] = []

    def fake_create_event(*_args: Any) -> int:
        return 0x555

    def fake_set_event(handle: int) -> bool:
        with state_lock:
            if handle in closed_handles:
                violations.append(f"SetEvent after CloseHandle on {handle}")
        return True

    def fake_close_handle(handle: int) -> int:
        with state_lock:
            closed_handles.add(handle)
        return 1

    monkeypatch.setattr(manager_module, "CreateEvent", fake_create_event)
    monkeypatch.setattr(manager_module, "SetEvent", fake_set_event)
    monkeypatch.setattr(manager_module, "CloseHandle", fake_close_handle)

    for _ in range(50):
        mgr = LogitechManager()
        barrier = threading.Barrier(3)

        def sender(m: LogitechManager = mgr, b: threading.Barrier = barrier) -> None:
            b.wait()
            for _ in range(20):
                m._command("rescan")

        def closer(m: LogitechManager = mgr, b: threading.Barrier = barrier) -> None:
            b.wait()
            m._close_wake()

        t1 = threading.Thread(target=sender)
        t2 = threading.Thread(target=sender)
        t1.start()
        t2.start()
        closer()
        t1.join(timeout=2)
        t2.join(timeout=2)
        with state_lock:
            closed_handles.clear()

    assert not violations


def test_logi001_never_started_stop_closes_once(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(manager_module, "CreateEvent", lambda *_args: 0x222)
    monkeypatch.setattr(manager_module, "SetEvent", lambda h: (calls.append(("set", h)), True)[1])
    monkeypatch.setattr(manager_module, "CloseHandle", lambda h: (calls.append(("close", h)), 1)[1])

    mgr = LogitechManager()
    mgr.stop()
    mgr.stop()
    assert mgr._command("refresh") is False
    assert calls == [("close", 0x222)]


# ---------------------------------------------------------------------------
# LOGI-002: aboutToQuit signal leak and stale singleton _instance
# ---------------------------------------------------------------------------


def test_logi002_release_disconnects_about_to_quit_and_allows_gc(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, reset_singleton: None
) -> None:
    monkeypatch.setattr(manager_module, "HidArrivals", _DummyArrivals)
    monkeypatch.setattr(manager_module, "find_collections", lambda: [])

    mgr = LogitechManager.acquire()
    ref = weakref.ref(mgr)
    assert mgr._quit_connected is True

    thread = mgr._thread
    mgr.release()
    assert mgr._quit_connected is False
    assert LogitechManager._instance is None
    assert LogitechManager._users == 0

    del mgr
    thread.join(timeout=2)
    del thread
    gc.collect()
    assert ref() is None


def test_logi002_about_to_quit_clears_singleton_and_stale_release_is_safe(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, reset_singleton: None
) -> None:
    class _FakeApp(QObject):
        aboutToQuit = pyqtSignal()

    fake_app = _FakeApp()
    monkeypatch.setattr(manager_module.QCoreApplication, "instance", staticmethod(lambda: fake_app))
    monkeypatch.setattr(manager_module, "HidArrivals", _DummyArrivals)
    monkeypatch.setattr(manager_module, "find_collections", lambda: [])

    first = LogitechManager.acquire()
    assert LogitechManager._instance is first
    assert LogitechManager._users == 1

    # Simulate application shutdown on an isolated FakeApp so session qapp stays intact.
    fake_app.aboutToQuit.emit()
    assert LogitechManager._instance is None
    assert LogitechManager._users == 0
    assert first._stopping is True
    assert first._quit_connected is False
    assert fake_app.receivers(fake_app.aboutToQuit) == 0

    # Re-acquiring after quit yields a fresh, running manager.
    second = LogitechManager.acquire()
    assert second is not first
    assert second._stopping is False
    assert LogitechManager._users == 1

    # Stopping an unrelated manager must not clear the current singleton.
    other = LogitechManager()
    other.start()
    other.stop()
    assert LogitechManager._instance is second
    assert LogitechManager._users == 1

    # Late release of the stale first manager must not decrement second's refcount.
    first.release()
    assert LogitechManager._instance is second
    assert LogitechManager._users == 1

    second.release()
    assert LogitechManager._instance is None
    assert LogitechManager._users == 0


def test_logi002_disconnect_ignores_runtime_and_type_errors(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _BrokenSignal:
        def disconnect(self, _slot: Any) -> None:
            raise RuntimeError("wrapped C/C++ object deleted")

    class _FakeApp:
        aboutToQuit = _BrokenSignal()

    monkeypatch.setattr(QCoreApplication, "instance", staticmethod(lambda: _FakeApp()))
    mgr = LogitechManager()
    mgr._quit_connected = True
    mgr._disconnect_about_to_quit()
    assert mgr._quit_connected is False


# ---------------------------------------------------------------------------
# LOGI-003: Refresh termination / no permanent _loading = True hang
# ---------------------------------------------------------------------------


def test_logi003_monitor_does_not_hang_when_manager_refresh_returns_false(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = LogitechManager()
    mgr.stop()
    assert mgr.refresh() is False

    monkeypatch.setattr(monitor_module.LogitechManager, "acquire", lambda: mgr)
    mon = LogitechMonitor()
    changes: list[bool] = []
    mon.loadingChanged.connect(lambda: changes.append(mon.loading))

    mon.refresh()
    assert mon.loading is False
    assert changes == []


def test_logi003_refresh_returns_false_for_dead_started_thread(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module, "HidArrivals", _DummyArrivals)
    mgr = LogitechManager()
    monkeypatch.setattr(mgr, "_take_commands", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    mgr.start()
    mgr._thread.join(timeout=2)
    assert not mgr._thread.is_alive()
    assert mgr.refresh() is False

    # Also verify the explicit is_alive() guard even if _stopping/_wake were still set.
    mgr._stopping = False
    mgr._wake = 0x123
    try:
        assert mgr.refresh() is False
    finally:
        mgr._wake = 0
        mgr._stopping = True


def test_logi003_run_finally_emits_refresh_finished_when_refreshing(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module, "HidArrivals", _DummyArrivals)
    mgr = LogitechManager()
    finished: list[bool] = []
    mgr.refresh_finished.connect(lambda: finished.append(True))

    def fail_after_refresh() -> None:
        mgr._refreshing = True
        raise RuntimeError("crash mid-refresh")

    monkeypatch.setattr(mgr, "_take_commands", fail_after_refresh)
    mgr.start()
    mgr._thread.join(timeout=2)
    qapp.processEvents()

    assert mgr._refreshing is False
    assert finished == [True]


def test_logi003_run_finally_emits_refresh_finished_for_queued_refresh(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module, "HidArrivals", _DummyArrivals)
    mgr = LogitechManager()
    finished: list[bool] = []
    mgr.refresh_finished.connect(lambda: finished.append(True))

    def crash_before_take() -> None:
        mgr._commands.put("refresh")
        raise RuntimeError("crash with queued refresh")

    monkeypatch.setattr(mgr, "_take_commands", crash_before_take)
    mgr.start()
    mgr._thread.join(timeout=2)
    qapp.processEvents()

    assert mgr._refreshing is False
    assert finished == [True]


# ---------------------------------------------------------------------------
# LOGI-004: _rescan() MAX_COLLECTIONS cap includes new endpoint collections
# ---------------------------------------------------------------------------


def test_logi004_rescan_never_exceeds_max_collections_for_new_endpoint(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = LogitechManager()
    try:
        # Seed 62 already-open collections on an existing endpoint.
        existing = Endpoint("existing", hidpp.USAGE_PAGE_RECEIVER)
        for i in range(MAX_COLLECTIONS - 1):
            info = CollectionInfo(f"existing-{i}", hidpp.USAGE_PAGE_RECEIVER, 20, 20)
            existing.collections.append(Collection(info, 100 + i, 200 + i, 300 + i, create_string_buffer(20)))
        mgr._endpoints[existing.key] = existing

        # A new endpoint offers 3 collections (SHORT, LONG, extra).
        # Only 1 slot remains before hitting MAX_COLLECTIONS (63).
        base = r"\\?\HID#VID_046D&PID_C52B&MI_02&Col0{col}#7&aaaa1111&0&000{col}#{{4d1e}}"
        new_infos = [
            CollectionInfo(base.format(col=1), hidpp.USAGE_PAGE_RECEIVER, 7, 7),
            CollectionInfo(base.format(col=2), hidpp.USAGE_PAGE_RECEIVER, 20, 20),
            CollectionInfo(base.format(col=3), hidpp.USAGE_PAGE_RECEIVER, 20, 20),
        ]

        live_new: list[Collection] = []
        peak_total = len(existing.collections)
        closed_new: list[str] = []

        def fake_open(info: CollectionInfo) -> Collection:
            nonlocal peak_total
            col = Collection(info, 1000, 2000, 3000, create_string_buffer(20))

            def fake_close() -> None:
                closed_new.append(info.path)
                if col in live_new:
                    live_new.remove(col)

            col.close = fake_close  # type: ignore[method-assign]
            live_new.append(col)
            current_total = sum(len(e.collections) for e in mgr._endpoints.values()) + len(live_new)
            peak_total = max(peak_total, current_total)
            return col

        monkeypatch.setattr(manager_module, "find_collections", lambda: new_infos)
        monkeypatch.setattr(Collection, "open", staticmethod(fake_open))

        mgr._rescan()

        assert peak_total <= MAX_COLLECTIONS
        # SHORT alone cannot form a usable endpoint, so it must be closed and not registered.
        assert new_infos[0].group not in mgr._endpoints
        assert closed_new == [new_infos[0].path]
        assert live_new == []
    finally:
        # Clear dummy integer handles without calling Win32 CloseHandle.
        mgr._endpoints.clear()
        mgr.stop()


# ---------------------------------------------------------------------------
# LOGI-005: Null CreateEvent handle guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("event_returns", [(None, 0x20), (0x10, None), (None, None), (0, 0x20), (0x10, 0)])
def test_logi005_collection_open_cleans_up_on_null_create_event(
    monkeypatch: pytest.MonkeyPatch, event_returns: tuple[int | None, int | None]
) -> None:
    file_handle = 0x99
    returns = iter(event_returns)
    closed: list[int | None] = []

    monkeypatch.setattr(hid_io.kernel32, "CreateFileW", lambda *_args: file_handle)
    monkeypatch.setattr(hid_io, "CreateEvent", lambda *_args: next(returns))
    monkeypatch.setattr(hid_io, "CloseHandle", lambda h: (closed.append(h), 1)[1])

    info = CollectionInfo("test-path", hidpp.USAGE_PAGE_RECEIVER, 20, 20)
    assert Collection.open(info) is None

    # No NULL/0 handle may be passed to CloseHandle, and the file handle plus any non-null event must be closed.
    assert None not in closed
    assert 0 not in closed
    expected = {file_handle} | {h for h in event_returns if h}
    assert set(closed) == expected


def test_logi005_collection_guards_null_event_handles(monkeypatch: pytest.MonkeyPatch) -> None:
    write_called = False
    read_called = False
    wait_called = False
    closed: list[int] = []

    def fail_write(*_args: Any) -> int:
        nonlocal write_called
        write_called = True
        return 0

    def fail_read(*_args: Any) -> bool:
        nonlocal read_called
        read_called = True
        return False

    def fail_wait(*_args: Any) -> int:
        nonlocal wait_called
        wait_called = True
        return 0

    monkeypatch.setattr(hid_io.kernel32, "WriteFile", fail_write)
    monkeypatch.setattr(hid_io, "ReadFileOverlapped", fail_read)
    monkeypatch.setattr(hid_io, "WaitForSingleObject", fail_wait)
    monkeypatch.setattr(hid_io, "CloseHandle", lambda h: (closed.append(h), 1)[1])

    col = Collection(CollectionInfo("test", hidpp.USAGE_PAGE_RECEIVER, 20, 20), 0, 0, 0, create_string_buffer(20))
    assert col.write(b"\x11" * 20) is False
    assert col.start_read() is False
    col.close()
    assert not write_called
    assert not read_called
    assert not wait_called
    assert closed == []


def test_logi005_manager_handles_null_wake_event(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(manager_module, "CreateEvent", lambda *_args: None)
    monkeypatch.setattr(manager_module, "SetEvent", lambda _h: (calls.append("set"), True)[1])
    monkeypatch.setattr(manager_module, "CloseHandle", lambda _h: (calls.append("close"), 1)[1])
    monkeypatch.setattr(manager_module, "WaitForMultipleObjects", lambda *_args: (calls.append("wait"), 0)[1])

    mgr = LogitechManager()
    assert mgr._wake == 0
    mgr.start()
    assert mgr._stopping is True
    assert mgr._thread.ident is None
    assert mgr._quit_connected is False
    assert mgr.refresh() is False
    assert mgr._wait(10) is None
    mgr.stop()
    assert calls == []


# ---------------------------------------------------------------------------
# Fresh-Eyes Review 1 regression tests (F-04, F-05, F-06, F-08, F-09)
# ---------------------------------------------------------------------------


def test_f04_release_does_not_block_on_thread_join(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, reset_singleton: None
) -> None:
    monkeypatch.setattr(manager_module, "HidArrivals", _DummyArrivals)
    monkeypatch.setattr(manager_module, "find_collections", lambda: [])

    mgr = LogitechManager.acquire()
    join_calls: list[float | None] = []
    real_join = mgr._thread.join

    def spy_join(timeout: float | None = None) -> None:
        join_calls.append(timeout)
        real_join(timeout)

    monkeypatch.setattr(mgr._thread, "join", spy_join)
    mgr.release()
    assert join_calls == []
    assert mgr._stopping is True
    assert mgr._quit_connected is False
    assert LogitechManager._instance is None
    assert LogitechManager._users == 0
    real_join(timeout=2)


def test_f05_acquire_does_not_cache_dead_instance_on_create_event_failure(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, reset_singleton: None
) -> None:
    monkeypatch.setattr(manager_module, "CreateEvent", lambda *_args: None)

    mgr = LogitechManager.acquire()
    assert mgr._wake == 0
    assert mgr._stopping is True
    assert LogitechManager._instance is None
    assert LogitechManager._users == 0


def test_f06_run_finally_clears_singleton_on_unexpected_exception(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, reset_singleton: None
) -> None:
    monkeypatch.setattr(manager_module, "HidArrivals", _DummyArrivals)

    mgr = LogitechManager()
    LogitechManager._instance = mgr
    LogitechManager._users = 1
    monkeypatch.setattr(mgr, "_take_commands", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    mgr.start()
    mgr._thread.join(timeout=2)

    assert LogitechManager._instance is None
    assert LogitechManager._users == 0
    mgr.stop()


def test_f08_finish_refresh_waits_for_queued_probe_task(qapp: QGuiApplication) -> None:
    mgr = LogitechManager()
    finished: list[bool] = []
    mgr.refresh_finished.connect(lambda: finished.append(True))
    mgr._refreshing = True
    mgr._tasks.append(("probe", "ep", 1))

    mgr._finish_refresh()
    assert mgr._refreshing is True
    assert finished == []

    mgr._tasks.clear()
    mgr._finish_refresh()
    assert mgr._refreshing is False
    assert finished == [True]
    mgr.stop()


def test_f09_no_battery_is_pruned_on_link_down_and_endpoint_loss(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = LogitechManager()
    try:
        info1 = CollectionInfo("c1", hidpp.USAGE_PAGE_RECEIVER, 20, 20)
        col1 = Collection(info1, 0, 0, 0, create_string_buffer(20))
        ep1 = Endpoint("ep1", hidpp.USAGE_PAGE_RECEIVER, [col1], "receiver")
        mgr._endpoints["ep1"] = ep1
        mgr._no_battery = {("ep1", 1), ("ep1", 2), ("ep2", 1)}

        # Link-down notification for slot 1 prunes only ("ep1", 1).
        mgr._on_report(ep1, bytes([0x10, 1, 0x41, 0x04, 0x62, 0, 0]))
        assert mgr._no_battery == {("ep1", 2), ("ep2", 1)}

        # Losing the last collection on ep1 prunes remaining ("ep1", *) entries only.
        monkeypatch.setattr(col1, "close", lambda: None)
        mgr._lose(ep1, col1)
        assert mgr._no_battery == {("ep2", 1)}
    finally:
        mgr._endpoints.clear()
        mgr.stop()
