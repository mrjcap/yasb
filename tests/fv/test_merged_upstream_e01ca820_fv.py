# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

from __future__ import annotations

import subprocess
import threading
import weakref
from collections.abc import Generator
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QObject, Qt
from PyQt6.QtGui import QGuiApplication, QWindow
from PyQt6.QtQuick import QQuickItem, QQuickWindow

from core.bar import backdrop as backdrop_mod
from core.bar.backdrop import Backdrop
from core.bar.window import BarWindow
from core.services.apps.watcher import AppChanges, _is_framework
from core.services.battery import battery_api as battery_api_mod
from core.services.battery.battery_api import BatteryWorker
from core.services.brightness import service as brightness_mod
from core.services.brightness.service import BrightnessService
from core.services.cpu.cpu_api import CpuAPI, CpuData, CpuFreq, CpuWorker
from core.services.gpu import gpu_api as gpu_api_mod
from core.services.gpu.gpu_api import GpuWorker
from core.services.komorebi import event_listener as komo_listener_mod
from core.services.komorebi.event_listener import KomorebiEventListener
from core.services.media.media import MediaService
from core.services.memory.memory_api import MemoryAPI, MemoryData, MemoryWorker, SwapMemory, VirtualMemory
from core.services.network.connections import ConnectionWatcher
from core.services.network_traffic.monitor import TrafficSampler
from core.services.process.process import Process
from core.services.systray.systray import SystrayIcons
from core.services.windows_desktops.service import WindowsDesktopService
from core.utils.win32.constants import WM_QUIT


@pytest.fixture(autouse=True)
def _reset_hw_workers(qapp: QGuiApplication) -> Generator[None]:
    def _cleanup() -> None:
        for worker_cls in (CpuWorker, GpuWorker, MemoryWorker, BatteryWorker):
            inst = worker_cls._instance
            if inst is not None:
                inst.stop(2000)
            for retiring in list(worker_cls._retiring):
                retiring.stop(2000)
            worker_cls._retiring.clear()
            worker_cls._instance = None
            worker_cls._quitting = False

    _cleanup()
    yield
    _cleanup()


# ---------------------------------------------------------------------------
# WM-005 & WM-006: KomorebiEventListener query_state() None & stop() guards
# ---------------------------------------------------------------------------


def test_wm005_query_state_none_while_paused_does_not_subscribe_or_emit_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listener = KomorebiEventListener()
    emitted: list[object] = []
    listener.state_changed.connect(emitted.append, Qt.ConnectionType.DirectConnection)

    states: list[dict[str, Any] | None] = [
        {"monitors": {"elements": [], "focused": 0}, "is_paused": True},
        None,
        {"monitors": {"elements": [], "focused": 0}, "is_paused": False},
    ]
    subscribe_calls = 0

    def fake_running(_name: str) -> bool:
        return True

    def fake_query_state() -> dict[str, Any] | None:
        return states.pop(0) if states else {"monitors": {"elements": [], "focused": 0}, "is_paused": False}

    def fake_subscribe(_pipe_name: str) -> tuple[bytes, subprocess.CompletedProcess[bytes]]:
        nonlocal subscribe_calls
        subscribe_calls += 1
        return b"", subprocess.CompletedProcess([], 0, b"", b"")

    def fake_wait(_timeout: float) -> bool:
        return False

    monkeypatch.setattr(komo_listener_mod, "is_process_running", fake_running)
    monkeypatch.setattr(listener._komorebic, "query_state", fake_query_state)
    monkeypatch.setattr(listener._komorebic, "wait_until_subscribed_to_pipe", fake_subscribe)
    monkeypatch.setattr(listener._stop_event, "wait", fake_wait)
    monkeypatch.setattr(listener, "_connect_pipe", lambda _pipe: True)
    listener.pipe = 123

    assert listener._wait_until_komorebi_online() is True
    assert subscribe_calls == 1
    assert None not in emitted
    assert emitted[0] == {"monitors": {"elements": [], "focused": 0}, "is_paused": True}
    assert emitted[-1] == {"monitors": {"elements": [], "focused": 0}, "is_paused": False}


def test_wm005_query_state_none_before_pause_does_not_subscribe_blindly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listener = KomorebiEventListener()
    states: list[dict[str, Any] | None] = [None]
    subscribe_calls = 0

    def fake_running(_name: str) -> bool:
        return True

    def fake_query_state() -> dict[str, Any] | None:
        return states.pop(0) if states else None

    def fake_subscribe(_pipe_name: str) -> tuple[bytes, subprocess.CompletedProcess[bytes]]:
        nonlocal subscribe_calls
        subscribe_calls += 1
        return b"", subprocess.CompletedProcess([], 0, b"", b"")

    waits = 0

    def fake_wait(_timeout: float) -> bool:
        nonlocal waits
        waits += 1
        return True  # stop after first backoff

    monkeypatch.setattr(komo_listener_mod, "is_process_running", fake_running)
    monkeypatch.setattr(listener._komorebic, "query_state", fake_query_state)
    monkeypatch.setattr(listener._komorebic, "wait_until_subscribed_to_pipe", fake_subscribe)
    monkeypatch.setattr(listener._stop_event, "wait", fake_wait)
    listener.pipe = 123

    assert listener._wait_until_komorebi_online() is False
    assert subscribe_calls == 0
    assert waits == 1


def test_wm006_stop_during_blocking_query_state_prevents_emit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Case 1: stop() triggered during pre-subscribe query_state() returning paused state
    listener1 = KomorebiEventListener()
    emitted1: list[object] = []
    listener1.state_changed.connect(emitted1.append, Qt.ConnectionType.DirectConnection)

    def query_then_stop_paused() -> dict[str, Any]:
        listener1.stop()
        return {"monitors": {"elements": [], "focused": 0}, "is_paused": True}

    monkeypatch.setattr(komo_listener_mod, "is_process_running", lambda _name: True)
    monkeypatch.setattr(listener1._komorebic, "query_state", query_then_stop_paused)
    listener1.pipe = 123

    assert listener1._wait_until_komorebi_online() is False
    assert emitted1 == []

    # Case 2: stop() triggered during post-connect query_state()
    listener2 = KomorebiEventListener()
    emitted2: list[object] = []
    listener2.state_changed.connect(emitted2.append, Qt.ConnectionType.DirectConnection)
    calls = 0

    def query_then_stop_post_connect() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 2:
            listener2.stop()
        return {"monitors": {"elements": [], "focused": 0}, "is_paused": False}

    monkeypatch.setattr(listener2._komorebic, "query_state", query_then_stop_post_connect)
    monkeypatch.setattr(
        listener2._komorebic,
        "wait_until_subscribed_to_pipe",
        lambda _pipe_name: (b"", subprocess.CompletedProcess([], 0, b"", b"")),
    )
    monkeypatch.setattr(listener2, "_connect_pipe", lambda _pipe: True)
    listener2.pipe = 456

    assert listener2._wait_until_komorebi_online() is False
    assert calls == 2
    assert emitted2 == []


# ---------------------------------------------------------------------------
# WIN32-BAR-002: Backdrop signal hygiene, sender guard, failed attach reset
# ---------------------------------------------------------------------------


def test_win32_bar002_backdrop_disconnects_old_window_guards_sender_and_resets_on_oserror(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[Any] = []
    fail_once = [True]

    class FakeBackdropWindow(QObject):
        def __init__(self, win: QWindow) -> None:
            super().__init__(win)
            if fail_once[0]:
                fail_once[0] = False
                self.setParent(None)
                raise OSError("boom")
            self.closed = False
            self.opacities: list[float] = []
            created.append(self)

        def set_shapes(self, _area: Any, _shapes: Any) -> None:
            pass

        def set_opacity(self, opacity: float) -> None:
            self.opacities.append(opacity)

        def close(self) -> None:
            self.closed = True

    class FakeBar(BarWindow):
        def __init__(self) -> None:
            QQuickWindow.__init__(self)
            self.name = "fv-bar"
            self.config = cast(Any, SimpleNamespace(backdrop=True))

    monkeypatch.setattr(backdrop_mod, "BackdropWindow", FakeBackdropWindow)
    monkeypatch.setattr(backdrop_mod, "host_backdrop_supported", lambda: True)

    bar = FakeBar()
    win1 = QQuickWindow()
    win2 = QQuickWindow()
    item = QQuickItem(win1.contentItem())
    item.setWidth(80)
    item.setHeight(40)
    bd = Backdrop()
    try:
        bd.bar = bar
        bd.item = item  # fails with OSError; _window must remain None
        assert bd._window is None
        assert bd._backdrop_window is None

        # Retry succeeds on win1
        bd._attach()
        assert bd._window is win1
        bw1 = created[0]
        assert not bw1.closed

        # Move item to win2; win1 signals must be disconnected and bw1 closed
        item.setParentItem(win2.contentItem())
        assert bw1.closed is True
        assert bd._window is win2
        bw2 = created[1]
        bw2.opacities.clear()

        # Signals from old window must not hide or touch bw2
        win1.visibleChanged.emit(False)
        win1.afterAnimating.emit()
        assert bw2.opacities == []

        # Direct call on _visible_changed without matching sender is ignored
        bd._visible_changed(False)
        assert bw2.opacities == []

        # Destroying win2 closes bw2 and detaches cleanly
        win2.destroyed.emit(win2)
        assert bw2.closed is True
        assert bd._window is None
        assert bd._backdrop_window is None
    finally:
        bd._detach()
        win1.deleteLater()
        win2.deleteLater()
        bar.deleteLater()


# ---------------------------------------------------------------------------
# HWMON-004 & HWMON-005: Singleton identity, _users clamp, watch guard, disconnect
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("worker_cls", [CpuWorker, GpuWorker, MemoryWorker])
def test_hwmon004_and_hwmon005_worker_identity_underflow_and_about_to_quit_disconnect(
    qapp: QGuiApplication, worker_cls: type[CpuWorker | GpuWorker | MemoryWorker]
) -> None:
    w1 = worker_cls.get_instance(60000)
    assert w1 is not None
    assert w1._users == 1

    # Replace singleton with a newer worker; stopping/releasing w1 must NOT clear w2
    w2 = worker_cls(60000)
    worker_cls._instance = cast(Any, w2)
    w1.release()
    assert w1._users == 0
    assert worker_cls._instance is w2

    # Extra release() must not underflow _users below 0
    w1.release()
    assert w1._users == 0
    # Second stop() must not raise even though aboutToQuit is already disconnected
    assert w1.stop(1000) is True
    assert worker_cls._instance is w2

    # Verify HWMON-005: aboutToQuit signal no longer routes to w1._on_about_to_quit
    baseline_receivers = qapp.receivers(qapp.aboutToQuit)
    w3 = worker_cls(60000)
    assert qapp.receivers(qapp.aboutToQuit) == baseline_receivers + 1
    assert w3.stop(1000) is True
    assert qapp.receivers(qapp.aboutToQuit) == baseline_receivers

    # Clean up w2
    assert w2.stop(1000) is True
    assert worker_cls._instance is None


def test_hwmon004_gpu_worker_watch_after_stop_does_not_restart(qapp: QGuiApplication) -> None:
    worker = GpuWorker.get_instance(60000)
    assert worker is not None
    assert worker.stop(1000) is True
    worker.watch(0)
    assert worker.isRunning() is False
    assert worker._manual_indices == set()


# ---------------------------------------------------------------------------
# TDE-002: apps/watcher.py _is_framework catches OSError/AttributeError on args
# ---------------------------------------------------------------------------


def test_tde002_is_framework_catches_oserror_and_attribute_error_on_args_lookup() -> None:
    class TargetRaisesOSError:
        @property
        def target_package(self) -> Any:
            raise OSError("RO_E_CLOSED")

    class PackageRaisesOSError:
        @property
        def package(self) -> Any:
            raise OSError("package lookup failed")

    class MissingPackage:
        pass

    class FrameworkFlagRaises:
        @property
        def package(self) -> Any:
            class BadPkg:
                @property
                def is_framework(self) -> bool:
                    raise OSError("flag failed")

            return BadPkg()

    assert _is_framework(TargetRaisesOSError()) is False
    assert _is_framework(PackageRaisesOSError()) is False
    assert _is_framework(MissingPackage()) is False
    assert _is_framework(FrameworkFlagRaises()) is False
    assert _is_framework(SimpleNamespace(target_package=SimpleNamespace(is_framework=True))) is True
    assert _is_framework(SimpleNamespace(package=SimpleNamespace(is_framework=False))) is False


# ---------------------------------------------------------------------------
# Fresh-Eyes Review 3 & Check C regression tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("worker_cls", [CpuWorker, GpuWorker, MemoryWorker, BatteryWorker])
def test_r3_1_retired_worker_never_returned_after_stop_timeout(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
    worker_cls: type[CpuWorker | GpuWorker | MemoryWorker | BatteryWorker],
) -> None:
    entered = threading.Event()
    release = threading.Event()

    if worker_cls is CpuWorker:
        monkeypatch.setattr(
            CpuAPI,
            "get_data",
            staticmethod(
                lambda: (entered.set(), release.wait(2.0), CpuData(CpuFreq(1.0, 0.0, 1.0), 0.0, [0.0], 1, 1))[2]
            ),
        )
        monkeypatch.setattr(CpuAPI, "cleanup", staticmethod(lambda: None))
    elif worker_cls is MemoryWorker:
        monkeypatch.setattr(
            MemoryAPI,
            "get_data",
            staticmethod(
                lambda: (
                    entered.set(),
                    release.wait(2.0),
                    MemoryData(VirtualMemory(1, 1, 0.0, 0, 1), SwapMemory(0, 0, 0, 0.0), 0),
                )[2]
            ),
        )
        monkeypatch.setattr(MemoryAPI, "cleanup", staticmethod(lambda: None))
    elif worker_cls is BatteryWorker:

        class FakeBatApi:
            def get_status(self) -> None:
                entered.set()
                release.wait(2.0)

        monkeypatch.setattr(battery_api_mod.BatteryAPI, "instance", staticmethod(lambda: FakeBatApi()))
    else:

        class FakeGpuApi:
            def __init__(self, _indices: frozenset[int]) -> None:
                pass

            def prime(self) -> None:
                entered.set()
                release.wait(2.0)

            def available_indices(self) -> set[int]:
                return {0}

            def collect(self) -> list[Any]:
                return []

            def close(self) -> None:
                pass

        monkeypatch.setattr(gpu_api_mod, "GpuApi", FakeGpuApi)

    w1 = worker_cls.get_instance(60000)
    assert w1 is not None
    if isinstance(w1, GpuWorker):
        w1.subscribe(1, 0, 60000)
    else:
        w1.subscribe(1, 60000)
    assert entered.wait(2.0)

    assert w1.stop(timeout_ms=30) is False
    assert w1 in worker_cls._retiring
    assert worker_cls._instance is None

    w2 = worker_cls.get_instance(60000)
    assert w2 is not None
    assert w2 is not w1
    assert w2._released is False

    release.set()
    assert w1.wait(2000)
    qapp.processEvents()
    assert w1 not in worker_cls._retiring
    assert w2.stop(1000) is True


def test_r3_3_backdrop_destroyed_closes_backdrop_window_and_disconnects_signals(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[Any] = []

    class FakeBackdropWindow(QObject):
        def __init__(self, win: QWindow) -> None:
            super().__init__(win)
            self.closed = False
            self.opacities: list[float] = []
            created.append(self)

        def set_shapes(self, _area: Any, _shapes: Any) -> None:
            pass

        def set_opacity(self, opacity: float) -> None:
            self.opacities.append(opacity)

        def close(self) -> None:
            self.closed = True

    class FakeBar(BarWindow):
        def __init__(self) -> None:
            QQuickWindow.__init__(self)
            self.name = "r3-bar"
            self.config = cast(Any, SimpleNamespace(backdrop=True))

    monkeypatch.setattr(backdrop_mod, "BackdropWindow", FakeBackdropWindow)
    monkeypatch.setattr(backdrop_mod, "host_backdrop_supported", lambda: True)

    bar = FakeBar()
    win = QQuickWindow()
    item = QQuickItem(win.contentItem())
    item.setWidth(80)
    item.setHeight(40)
    bd = Backdrop()
    bd_ref = weakref.ref(bd)
    try:
        bd.bar = bar
        bd.item = item
        bw = created[0]
        assert not bw.closed
        assert win.receivers(win.afterAnimating) >= 1
        assert win.receivers(win.visibleChanged) >= 1
        before_after_anim = win.receivers(win.afterAnimating)
        before_visible = win.receivers(win.visibleChanged)
        before_destroyed = win.receivers(win.destroyed)

        sip.delete(bd)
        del bd
        assert bd_ref() is None
        assert bw.closed is True
        assert win.receivers(win.afterAnimating) == before_after_anim - 1
        assert win.receivers(win.visibleChanged) == before_visible - 1
        assert win.receivers(win.destroyed) == before_destroyed - 1

        # Emitting window signals after Backdrop destruction must not error or touch bw
        bw.opacities.clear()
        win.visibleChanged.emit(False)
        win.afterAnimating.emit()
        assert bw.opacities == []
    finally:
        win.deleteLater()
        bar.deleteLater()


def test_r3_4_brightness_stop_posts_wm_quit_under_lock(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = BrightnessService()
    svc._running = True
    svc._policy_thread_id = 424242
    observed: list[tuple[int, int, int, int, bool]] = []

    def fake_post(tid: int, msg: int, wparam: int, lparam: int) -> int:
        observed.append((tid, msg, wparam, lparam, svc._lock.locked()))
        return 1

    monkeypatch.setattr(brightness_mod.user32, "PostThreadMessageW", fake_post)
    svc._stop()
    assert observed == [(424242, WM_QUIT, 0, 0, True)]


def test_r3_7_apps_watcher_on_package_guards_is_complete_errors() -> None:
    emitted: list[bool] = []
    fake_self = SimpleNamespace(_stopped=False, _package_changed=SimpleNamespace(emit=lambda: emitted.append(True)))

    class IsCompleteRaisesOSError:
        @property
        def is_complete(self) -> bool:
            raise OSError("RO_E_CLOSED")

    class MissingIsComplete:
        pass

    AppChanges._on_package(cast(Any, fake_self), None, IsCompleteRaisesOSError())
    AppChanges._on_package(cast(Any, fake_self), None, MissingIsComplete())
    assert emitted == []


def test_check_c_about_to_quit_slots_disconnect_on_sip_delete(qapp: QGuiApplication) -> None:
    # Verify all recreated/service aboutToQuit handlers are registered as Qt slots so sip.delete disconnects them.
    baseline = qapp.receivers(qapp.aboutToQuit)
    for _ in range(5):
        proc = Process()
        assert qapp.receivers(qapp.aboutToQuit) == baseline + 1
        sip.delete(proc)
        assert qapp.receivers(qapp.aboutToQuit) == baseline

    # Verify the remaining aboutToQuit target methods expose Qt slot metadata via pyqtSlot().
    for cls, slot_name in (
        (ConnectionWatcher, "stop"),
        (TrafficSampler, "stop"),
        (Process, "_halt"),
        (SystrayIcons, "_stop"),
        (MediaService, "stop"),
        (WindowsDesktopService, "_stop_thread"),
    ):
        probe = QObject.__new__(cls)
        QObject.__init__(probe)
        try:
            before = qapp.receivers(qapp.aboutToQuit)
            qapp.aboutToQuit.connect(getattr(probe, slot_name))
            assert qapp.receivers(qapp.aboutToQuit) == before + 1
            sip.delete(probe)
            assert qapp.receivers(qapp.aboutToQuit) == before
        except Exception:
            if not sip.isdeleted(probe):
                sip.delete(probe)
            raise
