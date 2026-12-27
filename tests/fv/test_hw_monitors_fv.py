# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

from __future__ import annotations

import threading
import time
from collections.abc import Generator
from ctypes import c_void_p
from typing import Any

import pytest
from PyQt6.QtGui import QGuiApplication

from core.services.battery.battery_api import BatteryAPI, BatteryData, BatteryWorker
from core.services.cpu.cpu_api import CpuAPI, CpuData, CpuFreq, CpuWorker
from core.services.dnd import dnd_api as dnd_api_module
from core.services.dnd.dnd_api import DndService
from core.services.gpu import gpu_api as gpu_api_module
from core.services.gpu.gpu_api import GpuData, GpuWorker
from core.services.memory.memory_api import MemoryAPI, MemoryData, MemoryWorker, SwapMemory, VirtualMemory


def _noop() -> None:
    return None


@pytest.fixture
def reset_dnd() -> Generator[None]:
    def _clear() -> None:
        DndService._wnf_subscription_handle = c_void_p()
        DndService._wnf_callback_reference = None
        DndService._wnf_is_active = False
        DndService._wnf_generation = 0

    _clear()
    yield
    _clear()


@pytest.fixture
def reset_workers(qapp: QGuiApplication) -> Generator[None]:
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
# HWMON-001: DndService WNF callback-after-stop & lifecycle race
# ---------------------------------------------------------------------------


def test_hwmon001_wnf_callback_noop_when_inactive(monkeypatch: pytest.MonkeyPatch, reset_dnd: None) -> None:
    """HWMON-001: Callback invoked when WNF listener is stopped must not query COM or emit."""
    status_calls = 0
    emitted: list[tuple[str, str]] = []

    class FakeEvents:
        def emit_event(self, event: str, payload: str) -> None:
            emitted.append((event, payload))

    def fake_get_status() -> str:
        nonlocal status_calls
        status_calls += 1
        return "priority"

    monkeypatch.setattr(DndService, "get_status", classmethod(lambda cls: fake_get_status()))
    monkeypatch.setattr(dnd_api_module, "EventService", FakeEvents)

    assert DndService._wnf_callback(0, 1, None, None, None, 0) == 0
    assert status_calls == 0
    assert emitted == []


def test_hwmon001_wnf_callback_aborts_emit_when_stopped_mid_flight(
    monkeypatch: pytest.MonkeyPatch, reset_dnd: None
) -> None:
    """HWMON-001: If shutdown_wnf_listener() runs while get_status() is in flight, emit is dropped."""
    entered = threading.Event()
    release = threading.Event()
    emitted: list[tuple[str, str]] = []
    unsub_saw_callback_alive: list[bool] = []

    class FakeEvents:
        def emit_event(self, event: str, payload: str) -> None:
            emitted.append((event, payload))

    def fake_subscribe(handle_ptr: Any, *_args: Any) -> int:
        handle_ptr._obj.value = 0x1234
        return 0

    def fake_unsubscribe(handle: Any) -> int:
        unsub_saw_callback_alive.append(DndService._wnf_callback_reference is not None and handle.value == 0x1234)
        return 0

    def slow_get_status() -> str:
        entered.set()
        release.wait(2.0)
        return "alarms"

    monkeypatch.setattr(dnd_api_module, "RtlSubscribeWnfStateChangeNotification", fake_subscribe)
    monkeypatch.setattr(dnd_api_module, "RtlUnsubscribeWnfStateChangeNotification", fake_unsubscribe)
    monkeypatch.setattr(DndService, "get_status", classmethod(lambda cls: slow_get_status()))
    monkeypatch.setattr(dnd_api_module, "EventService", FakeEvents)

    DndService.initialize_wnf_listener()
    assert DndService._wnf_is_active is True

    cb_thread = threading.Thread(target=lambda: DndService._wnf_callback(0, 2, None, None, None, 0))
    cb_thread.start()
    assert entered.wait(2.0)

    DndService.shutdown_wnf_listener()
    assert DndService._wnf_is_active is False
    assert unsub_saw_callback_alive == [True]
    assert DndService._wnf_callback_reference is None

    release.set()
    cb_thread.join(2.0)
    assert emitted == []


def test_hwmon001_concurrent_initialize_subscribes_once_and_clears_ref_on_failure(
    monkeypatch: pytest.MonkeyPatch, reset_dnd: None
) -> None:
    """HWMON-001: Concurrent initialize_wnf_listener() calls register at most one WNF handle."""
    sub_calls = 0
    sub_lock = threading.Lock()
    barrier = threading.Barrier(4)

    def fake_subscribe(handle_ptr: Any, *_args: Any) -> int:
        nonlocal sub_calls
        time.sleep(0.02)
        with sub_lock:
            sub_calls += 1
            handle_ptr._obj.value = 0x5000 + sub_calls
        return 0

    monkeypatch.setattr(dnd_api_module, "RtlSubscribeWnfStateChangeNotification", fake_subscribe)
    monkeypatch.setattr(dnd_api_module, "RtlUnsubscribeWnfStateChangeNotification", lambda _h: 0)

    def caller() -> None:
        barrier.wait(2.0)
        DndService.initialize_wnf_listener()

    threads = [threading.Thread(target=caller) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(2.0)

    assert sub_calls == 1
    assert DndService._wnf_is_active is True
    assert DndService._wnf_callback_reference is not None

    DndService.shutdown_wnf_listener()
    assert DndService._wnf_is_active is False
    assert DndService._wnf_callback_reference is None

    # Failed subscription clears _wnf_callback_reference
    monkeypatch.setattr(dnd_api_module, "RtlSubscribeWnfStateChangeNotification", lambda *_args: -1)
    DndService.initialize_wnf_listener()
    assert DndService._wnf_is_active is False
    assert DndService._wnf_callback_reference is None


def test_hwmon001_reinit_during_unsubscribe_keeps_new_callback_reference(
    monkeypatch: pytest.MonkeyPatch, reset_dnd: None
) -> None:
    """HWMON-001: Re-initializing while an older unsubscribe is in flight must not clear the new callback ref."""
    in_unsub = threading.Event()
    release_unsub = threading.Event()
    next_handle = 0x2000

    def fake_subscribe(handle_ptr: Any, *_args: Any) -> int:
        nonlocal next_handle
        next_handle += 1
        handle_ptr._obj.value = next_handle
        return 0

    def slow_unsubscribe(_handle: Any) -> int:
        in_unsub.set()
        release_unsub.wait(2.0)
        return 0

    monkeypatch.setattr(dnd_api_module, "RtlSubscribeWnfStateChangeNotification", fake_subscribe)
    monkeypatch.setattr(dnd_api_module, "RtlUnsubscribeWnfStateChangeNotification", slow_unsubscribe)

    DndService.initialize_wnf_listener()
    stop_thread = threading.Thread(target=DndService.shutdown_wnf_listener)
    stop_thread.start()
    assert in_unsub.wait(2.0)

    DndService.initialize_wnf_listener()
    new_ref = DndService._wnf_callback_reference
    assert new_ref is not None
    assert DndService._wnf_is_active is True

    release_unsub.set()
    stop_thread.join(2.0)
    assert DndService._wnf_is_active is True
    assert DndService._wnf_callback_reference is new_ref


# ---------------------------------------------------------------------------
# HWMON-002: Worker subscribe()/watch() after stop() or quitting
# ---------------------------------------------------------------------------


def test_hwmon002_stopped_workers_never_restart_on_subscribe_or_watch(
    monkeypatch: pytest.MonkeyPatch, reset_workers: None
) -> None:
    """HWMON-002: subscribe()/watch() on a stopped/released worker must not clear _stop_event or restart it."""
    cpu_calls = 0
    mem_calls = 0
    bat_calls = 0
    gpu_calls = 0

    def fake_cpu() -> CpuData:
        nonlocal cpu_calls
        cpu_calls += 1
        return CpuData(CpuFreq(3000.0, 0.0, 4000.0), 10.0, [10.0], 1, 1)

    def fake_mem() -> MemoryData:
        nonlocal mem_calls
        mem_calls += 1
        return MemoryData(VirtualMemory(1, 1, 0.0, 0, 1), SwapMemory(0, 0, 0, 0.0), 0)

    class FakeBatApi:
        def get_status(self) -> BatteryData | None:
            nonlocal bat_calls
            bat_calls += 1
            return None

    class FakeGpuApi:
        def __init__(self, _indices: frozenset[int]) -> None:
            pass

        def prime(self) -> None:
            nonlocal gpu_calls
            gpu_calls += 1

        def available_indices(self) -> set[int]:
            return {0}

        def collect(self) -> list[GpuData]:
            return []

        def close(self) -> None:
            pass

    fake_bat = FakeBatApi()
    monkeypatch.setattr(CpuAPI, "get_data", staticmethod(fake_cpu))
    monkeypatch.setattr(CpuAPI, "cleanup", staticmethod(_noop))
    monkeypatch.setattr(MemoryAPI, "get_data", staticmethod(fake_mem))
    monkeypatch.setattr(MemoryAPI, "cleanup", staticmethod(_noop))
    monkeypatch.setattr(BatteryAPI, "instance", staticmethod(lambda: fake_bat))
    monkeypatch.setattr(gpu_api_module, "GpuApi", FakeGpuApi)

    cpu_w = CpuWorker.get_instance(60000)
    mem_w = MemoryWorker.get_instance(60000)
    bat_w = BatteryWorker.get_instance(60000)
    gpu_w = GpuWorker.get_instance(60000)
    assert cpu_w is not None and mem_w is not None and bat_w is not None and gpu_w is not None

    assert cpu_w.stop(2000) is True
    assert mem_w.stop(2000) is True
    assert bat_w.stop(2000) is True
    assert gpu_w.stop(2000) is True

    cpu_w.subscribe(1, 1000)
    mem_w.subscribe(1, 1000)
    bat_w.subscribe(1, 1000)
    gpu_w.subscribe(1, 0, 2000)
    gpu_w.watch(0)

    for w in (cpu_w, mem_w, bat_w, gpu_w):
        assert w._released is True
        assert w._stop_event.is_set()
        assert not w.isRunning()

    assert cpu_calls == 0
    assert mem_calls == 0
    assert bat_calls == 0
    assert gpu_calls == 0


def test_hwmon002_live_worker_still_restarts_after_zero_subscriber_idle(
    monkeypatch: pytest.MonkeyPatch, reset_workers: None
) -> None:
    """HWMON-002: Normal unsubscribe-to-0 does not set _released, so re-subscribe reuses the live singleton."""
    polled = threading.Event()
    calls = 0

    def fake_cpu() -> CpuData:
        nonlocal calls
        calls += 1
        polled.set()
        return CpuData(CpuFreq(3000.0, 0.0, 4000.0), 5.0, [5.0], 1, 1)

    monkeypatch.setattr(CpuAPI, "get_data", staticmethod(fake_cpu))
    monkeypatch.setattr(CpuAPI, "cleanup", staticmethod(_noop))

    worker = CpuWorker.get_instance(60000)
    assert worker is not None
    worker.subscribe(1, 60000)
    assert polled.wait(2.0)

    worker.unsubscribe(1)
    assert worker.wait(2000)
    assert worker._released is False
    assert CpuWorker._instance is worker

    polled.clear()
    worker.subscribe(2, 60000)
    assert polled.wait(2.0)
    assert calls >= 2
    assert worker.stop(2000) is True


# ---------------------------------------------------------------------------
# HWMON-003: BatteryAPI singleton initialization atomicity
# ---------------------------------------------------------------------------


def test_hwmon003_battery_api_concurrent_instance_never_half_initialized(monkeypatch: pytest.MonkeyPatch) -> None:
    """HWMON-003: Concurrent BatteryAPI.instance() calls wait until _path_lock and fields are initialized."""
    orig_instance = BatteryAPI._instance
    orig_initialized = BatteryAPI._initialized
    orig_init = BatteryAPI.__init__
    entered_init = threading.Event()
    release_init = threading.Event()

    def slow_init(self: BatteryAPI) -> None:
        entered_init.set()
        release_init.wait(2.0)
        orig_init(self)

    try:
        BatteryAPI._instance = None
        BatteryAPI._initialized = False
        monkeypatch.setattr(BatteryAPI, "__init__", slow_init)

        results: list[BatteryAPI] = []
        errors: list[BaseException] = []
        res_lock = threading.Lock()

        def worker() -> None:
            try:
                inst = BatteryAPI.instance()
                # Access _path_lock immediately; half-initialized instance would raise AttributeError
                with inst._path_lock:
                    pass
                with res_lock:
                    results.append(inst)
            except BaseException as exc:
                with res_lock:
                    errors.append(exc)

        t1 = threading.Thread(target=worker)
        t1.start()
        assert entered_init.wait(2.0)

        t2 = threading.Thread(target=worker)
        t2.start()
        # Give t2 a moment to contend on _instance_lock before releasing t1
        time.sleep(0.03)
        assert results == []

        release_init.set()
        t1.join(2.0)
        t2.join(2.0)

        assert errors == []
        assert len(results) == 2
        assert results[0] is results[1]
        assert BatteryAPI._initialized is True
    finally:
        BatteryAPI._instance = orig_instance
        BatteryAPI._initialized = orig_initialized
