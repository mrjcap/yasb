# pyright: reportPrivateUsage=false

import ctypes
import threading
import time
from collections.abc import Callable, Generator
from ctypes import c_long, c_void_p, wintypes
from typing import Any

import pytest
from PyQt6.QtGui import QGuiApplication

from core.services.battery import battery_api as battery_api_module
from core.services.battery.battery_api import BatteryAPI, BatteryData, BatteryWorker
from core.services.battery.monitor import BatteryMonitor
from core.services.cpu import cpu_api as cpu_api_module
from core.services.cpu.cpu_api import CpuAPI, CpuData, CpuFreq, CpuWorker
from core.services.cpu.monitor import CpuMonitor
from core.services.gpu import gpu_api as gpu_api_module
from core.services.gpu.gpu_api import (
    _VENDOR_AMD,
    _VENDOR_NVIDIA,
    GpuApi,
    GpuData,
    GpuWorker,
    _AdlState,
    _DxgiGpu,
    _NvmlState,
)
from core.services.gpu.monitor import GpuMonitor
from core.services.memory import memory_api as memory_api_module
from core.services.memory.memory_api import MemoryAPI, MemoryData, MemoryWorker, SwapMemory, VirtualMemory
from core.services.memory.monitor import MemoryMonitor
from core.utils.win32.bindings.adl import ADLAdapterInfo
from core.utils.win32.constants import (
    BATTERY_UNKNOWN_RATE,
    INVALID_HANDLE_VALUE,
    IOCTL_BATTERY_QUERY_INFORMATION,
    IOCTL_BATTERY_QUERY_STATUS,
    IOCTL_BATTERY_QUERY_TAG,
)
from core.utils.win32.structs import (
    BATTERY_STATUS,
    PDH_FMT_COUNTERVALUE_ITEM_W,
    PERFORMANCE_INFORMATION,
)
from tests.support.qt import wait


def _wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        wait(10)
    return predicate()


def _noop() -> None:
    return None


def _return_one(*_args: Any) -> int:
    return 1


def _return_zero(*_args: Any) -> int:
    return 0


def _return_invalid_handle(*_args: Any) -> int:
    return INVALID_HANDLE_VALUE if INVALID_HANDLE_VALUE is not None else -1


@pytest.fixture(autouse=True)
def _reset_singletons(qapp: QGuiApplication) -> Generator[None]:
    """Ensure every test starts and finishes with clean worker & API singleton state."""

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

        CpuAPI._query = None
        CpuAPI._counter_total = None
        CpuAPI._counter_perf = None
        CpuAPI._counters_per_core = []
        CpuAPI._init_failed = False
        CpuAPI._error_logged = False

        MemoryAPI._swap_query = None
        MemoryAPI._swap_counter = None
        MemoryAPI._swap_init_failed = False

        bat = BatteryAPI.instance()
        bat._device_path = None
        bat._last_error_logged = False

    _cleanup()
    yield
    _cleanup()


# ---------------------------------------------------------------------------
# CGMB-1: NoLostStopSignal
# ---------------------------------------------------------------------------


def test_cgmb1_cpu_worker_run_preserves_pre_entry_stop_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-1: stop() arriving before OS thread enters run() must not be cleared by run()."""
    calls = 0

    def fake_get_data() -> CpuData:
        nonlocal calls
        calls += 1
        return CpuData(CpuFreq(3000.0, 0.0, 4000.0), 10.0, [10.0], 1, 1)

    monkeypatch.setattr(CpuAPI, "get_data", staticmethod(fake_get_data))
    monkeypatch.setattr(CpuAPI, "cleanup", staticmethod(_noop))

    worker = CpuWorker(1000)
    emitted: list[object] = []
    worker.data_ready.connect(emitted.append)

    worker._stop_event.set()
    worker.run()

    assert worker._stop_event.is_set()
    assert calls == 0
    assert emitted == []


def test_cgmb1_gpu_worker_run_preserves_pre_entry_stop_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-1: GpuWorker.run() must not wipe a pre-entry _stop_event."""
    primed = 0

    class FakeGpuApi:
        def __init__(self, indices: frozenset[int]) -> None:
            self.indices = indices

        def prime(self) -> None:
            nonlocal primed
            primed += 1

        def available_indices(self) -> set[int]:
            return {0}

        def collect(self) -> list[GpuData]:
            return []

        def close(self) -> None:
            pass

    monkeypatch.setattr(gpu_api_module, "GpuApi", FakeGpuApi)

    worker = GpuWorker(2000)
    worker._manual_indices.add(0)
    worker._stop_event.set()
    worker.run()

    assert worker._stop_event.is_set()
    assert primed == 0


def test_cgmb1_memory_and_battery_workers_preserve_pre_entry_stop_signal(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-1: MemoryWorker.run() and BatteryWorker.run() must not clear _stop_event."""
    mem_calls = 0
    bat_calls = 0

    def fake_mem_data() -> MemoryData:
        nonlocal mem_calls
        mem_calls += 1
        return MemoryData(VirtualMemory(1, 1, 0.0, 0, 1), SwapMemory(0, 0, 0, 0.0), 0)

    class FakeBatApi:
        def get_status(self) -> BatteryData | None:
            nonlocal bat_calls
            bat_calls += 1
            return None

    fake_bat = FakeBatApi()

    def get_fake_bat() -> FakeBatApi:
        return fake_bat

    monkeypatch.setattr(MemoryAPI, "get_data", staticmethod(fake_mem_data))
    monkeypatch.setattr(MemoryAPI, "cleanup", staticmethod(_noop))
    monkeypatch.setattr(BatteryAPI, "instance", staticmethod(get_fake_bat))

    mem_worker = MemoryWorker(1000)
    mem_worker._stop_event.set()
    mem_worker.run()
    assert mem_worker._stop_event.is_set()
    assert mem_calls == 0

    bat_worker = BatteryWorker(1000)
    bat_worker._stop_event.set()
    bat_worker.run()
    assert bat_worker._stop_event.is_set()
    assert bat_calls == 0


# ---------------------------------------------------------------------------
# CGMB-2: AtMostOneRunningWorker / NoAliveThreadAtAppExit
# ---------------------------------------------------------------------------


def test_cgmb2_stop_timeout_keeps_singleton_tracked_until_thread_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-2 + R3-1: If wait(timeout_ms) times out, keep worker in _retiring until finished,
    but clear _instance so get_instance() never hands back a dead _released=True worker."""
    entered = threading.Event()
    release = threading.Event()

    def slow_get_data() -> CpuData:
        entered.set()
        release.wait(2.0)
        return CpuData(CpuFreq(3000.0, 0.0, 4000.0), 15.0, [15.0], 1, 1)

    monkeypatch.setattr(CpuAPI, "get_data", staticmethod(slow_get_data))
    monkeypatch.setattr(CpuAPI, "cleanup", staticmethod(_noop))

    worker = CpuWorker.get_instance(1000)
    assert worker is not None
    worker.subscribe(1, 1000)
    assert entered.wait(2.0)

    stopped = worker.stop(timeout_ms=30)
    assert stopped is False
    assert CpuWorker._instance is None
    assert worker in CpuWorker._retiring
    assert worker._released is True
    # Subsequent get_instance() must NOT return the dead retiring worker.
    fresh = CpuWorker.get_instance(1000)
    assert fresh is not None and fresh is not worker and fresh._released is False

    release.set()
    assert worker.wait(2000)
    assert _wait_until(lambda: worker not in CpuWorker._retiring)
    assert fresh.stop(timeout_ms=2000) is True


def test_cgmb2_quitting_guard_blocks_monitors_and_get_instance() -> None:
    """CGMB-2: Pending 0ms _start_timer and get_instance() must refuse to start workers when quitting."""
    cpu_mon = CpuMonitor()
    gpu_mon = GpuMonitor()
    mem_mon = MemoryMonitor()
    bat_mon = BatteryMonitor()

    cpu_mon._on_about_to_quit()
    gpu_mon._on_about_to_quit()
    mem_mon._on_about_to_quit()
    bat_mon._on_about_to_quit()

    CpuWorker._quitting = True
    GpuWorker._quitting = True
    MemoryWorker._quitting = True
    BatteryWorker._quitting = True

    wait(20)
    cpu_mon._start()
    gpu_mon._start()
    mem_mon._start()
    bat_mon._start()

    assert CpuWorker.get_instance(1000) is None
    assert GpuWorker.get_instance(2000) is None
    assert MemoryWorker.get_instance(5000) is None
    assert BatteryWorker.get_instance(5000) is None
    assert CpuWorker._instance is None
    assert GpuWorker._instance is None
    assert MemoryWorker._instance is None
    assert BatteryWorker._instance is None


def test_cgmb2_about_to_quit_waits_for_running_worker_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-2: _on_about_to_quit must join an in-flight worker so no QThread remains alive at exit."""
    entered = threading.Event()
    release = threading.Event()

    def slow_get_data() -> MemoryData:
        entered.set()
        release.wait(2.0)
        return MemoryData(VirtualMemory(1, 1, 0.0, 0, 1), SwapMemory(0, 0, 0, 0.0), 0)

    monkeypatch.setattr(MemoryAPI, "get_data", staticmethod(slow_get_data))
    monkeypatch.setattr(MemoryAPI, "cleanup", staticmethod(_noop))

    worker = MemoryWorker.get_instance(5000)
    assert worker is not None
    worker.subscribe(1, 5000)
    assert entered.wait(2.0)

    releaser = threading.Timer(0.08, release.set)
    releaser.start()
    try:
        worker._on_about_to_quit()
    finally:
        releaser.cancel()

    assert MemoryWorker._quitting is True
    assert not worker.isRunning()
    assert MemoryWorker._instance is None


# ---------------------------------------------------------------------------
# CGMB-3: NoLostWatchRestart & CGMB-5: NoSharedMutableSetRace
# ---------------------------------------------------------------------------


def test_cgmb3_and_cgmb5_gpu_watch_reloads_without_blocking_or_mutating_in_flight_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CGMB-3 & CGMB-5: watch()/subscribe() during slow prime/collect never blocks GUI, never leaks aliased set, and re-primes."""
    prime_started = threading.Event()
    release_first_prime = threading.Event()
    collect_started = threading.Event()
    release_first_collect = threading.Event()
    third_collect_done = threading.Event()

    created_snapshots: list[frozenset[int]] = []
    closed_count = 0
    in_flight_seen_during_collect: list[frozenset[int]] = []

    class FakeGpuApi:
        def __init__(self, gpu_indices: frozenset[int]) -> None:
            assert isinstance(gpu_indices, frozenset)
            self._gpu_indices: frozenset[int] = gpu_indices
            self._run_no = len(created_snapshots)
            created_snapshots.append(gpu_indices)

        def prime(self) -> None:
            if self._run_no == 0:
                prime_started.set()
                release_first_prime.wait(2.0)

        def available_indices(self) -> set[int]:
            return {0, 1, 2}

        def collect(self) -> list[GpuData]:
            if self._run_no == 1:
                collect_started.set()
                release_first_collect.wait(2.0)
                in_flight_seen_during_collect.append(self._gpu_indices)
            if self._gpu_indices == frozenset({0, 1, 2}):
                third_collect_done.set()
            return [
                GpuData(i, f"GPU {i}", 10.0, 1024, 256, 768, 0, 0, 50, 30, 100.0) for i in sorted(self._gpu_indices)
            ]

        def close(self) -> None:
            nonlocal closed_count
            closed_count += 1

    monkeypatch.setattr(gpu_api_module, "GpuApi", FakeGpuApi)

    worker = GpuWorker.get_instance(60000)
    assert worker is not None
    emitted: list[list[GpuData]] = []
    worker.data_ready.connect(emitted.append)

    worker.subscribe(10, 0, 60000)
    assert prime_started.wait(2.0)

    # Watching GPU 1 while GPU 0 prime() is stalled must return immediately (non-blocking)
    t0 = time.perf_counter()
    worker.subscribe(20, 1, 60000)
    assert (time.perf_counter() - t0) < 0.25

    release_first_prime.set()
    assert collect_started.wait(2.0)

    # Calling watch(2) while collect() is in flight must not mutate the in-flight GpuApi snapshot
    t1 = time.perf_counter()
    worker.watch(2)
    assert (time.perf_counter() - t1) < 0.25

    release_first_collect.set()
    assert third_collect_done.wait(2.0)

    assert _wait_until(lambda: any({g.gpu_index for g in batch} == {0, 1, 2} for batch in emitted))
    assert created_snapshots[0] == frozenset({0})
    assert created_snapshots[1] == frozenset({0, 1})
    assert created_snapshots[2] == frozenset({0, 1, 2})
    assert in_flight_seen_during_collect == [frozenset({0, 1})]
    assert worker.isRunning()
    assert closed_count >= 2

    assert worker.stop(2000) is True
    assert closed_count == len(created_snapshots)


def test_cgmb5_gpu_api_init_copies_mutable_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-5: GpuApi.__init__ must store an immutable snapshot, isolated from caller set mutations."""
    monkeypatch.setattr(gpu_api_module.pdh, "PdhOpenQueryW", _return_one)

    caller_set = {0}
    api = GpuApi(caller_set)
    caller_set.add(1)

    assert api._gpu_indices == frozenset({0})
    assert 1 not in api._gpu_indices


# ---------------------------------------------------------------------------
# CGMB-4: ValidUnknownRateSentinel
# ---------------------------------------------------------------------------


def test_cgmb4_battery_unknown_rate_sentinel_signed_long_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-4: BATTERY_UNKNOWN_RATE (0x80000000 as signed LONG -2147483648) must map to rate=None."""
    api = BatteryAPI.instance()
    close_calls: list[object] = []

    def run_with_rate(raw_rate: int) -> float | None:
        def fake_create_file(*_args: Any) -> int:
            return 0x42

        def fake_close_handle(h: Any) -> int:
            close_calls.append(h)
            return 1

        def fake_ioctl(
            _h: Any,
            code: int,
            _in_buf: Any,
            _in_size: int,
            out_buf: Any,
            _out_size: int,
            _bytes_ret: Any,
            _overlapped: Any,
        ) -> int:
            if code == IOCTL_BATTERY_QUERY_TAG:
                tag = ctypes.cast(out_buf, ctypes.POINTER(wintypes.ULONG))
                tag.contents.value = 1
                return 1
            if code == IOCTL_BATTERY_QUERY_STATUS:
                st = ctypes.cast(out_buf, ctypes.POINTER(BATTERY_STATUS))
                st.contents.PowerState = 0
                st.contents.Capacity = 50000
                st.contents.Voltage = 12000
                st.contents.Rate = raw_rate
                return 1
            if code == IOCTL_BATTERY_QUERY_INFORMATION:
                return 0
            return 0

        monkeypatch.setattr(battery_api_module.kernel32, "CreateFileW", fake_create_file)
        monkeypatch.setattr(battery_api_module.kernel32, "DeviceIoControl", fake_ioctl)
        monkeypatch.setattr(battery_api_module.kernel32, "CloseHandle", fake_close_handle)
        return api._get_extended_info(r"\\?\battery0").rate

    assert run_with_rate(c_long(BATTERY_UNKNOWN_RATE).value) is None
    assert run_with_rate(-12345) == pytest.approx(-12.345)
    assert run_with_rate(25000) == pytest.approx(25.0)
    assert len(close_calls) == 3


# ---------------------------------------------------------------------------
# CGMB-6: PdhHandleClosedAtAppExit / SwapPdhInitAtomicity
# ---------------------------------------------------------------------------


def test_cgmb6_cpu_worker_closes_pdh_query_on_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-6: CpuWorker.run() finally block must close CpuAPI._query via PdhCloseQuery."""
    closed_handles: list[int] = []
    polled = threading.Event()

    def fake_open_query(_src: Any, _ud: Any, out_ptr: Any) -> int:
        ctypes.cast(out_ptr, ctypes.POINTER(wintypes.HANDLE)).contents.value = 0x1111
        return 0

    def fake_add_counter(_q: Any, _path: Any, _ud: Any, out_ptr: Any) -> int:
        ctypes.cast(out_ptr, ctypes.POINTER(wintypes.HANDLE)).contents.value = 0x2222
        return 0

    def fake_collect(_q: Any) -> int:
        polled.set()
        return 0

    def fake_get_fmt(_c: Any, _fmt: Any, _type: Any, _out: Any) -> int:
        return 1

    def fake_close_query(h: Any) -> int:
        closed_handles.append(h.value if hasattr(h, "value") else int(h))
        return 0

    def fake_core_counts() -> tuple[int, int]:
        return 2, 1

    monkeypatch.setattr(cpu_api_module.pdh, "PdhOpenQueryW", fake_open_query)
    monkeypatch.setattr(cpu_api_module.pdh, "PdhAddEnglishCounterW", fake_add_counter)
    monkeypatch.setattr(cpu_api_module.pdh, "PdhCollectQueryData", fake_collect)
    monkeypatch.setattr(cpu_api_module.pdh, "PdhGetFormattedCounterValue", fake_get_fmt)
    monkeypatch.setattr(cpu_api_module.pdh, "PdhCloseQuery", fake_close_query)
    monkeypatch.setattr(CpuAPI, "_get_core_counts", staticmethod(fake_core_counts))

    worker = CpuWorker.get_instance(60000)
    assert worker is not None
    worker.subscribe(1, 60000)
    assert polled.wait(2.0)

    assert worker.stop(2000) is True
    assert closed_handles == [0x1111]
    assert CpuAPI._query is None


def test_cgmb6_memory_swap_init_exception_atomicity_and_worker_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-6: Exception after PdhOpenQueryW must close/reset _swap_query, and worker exit must close swap query."""
    closed_handles: list[int] = []

    def fake_open_query(_src: Any, _ud: Any, out_ptr: Any) -> int:
        ctypes.cast(out_ptr, ctypes.POINTER(wintypes.HANDLE)).contents.value = 0x3333
        return 0

    def exploding_add_counter(*_args: Any) -> int:
        raise RuntimeError("pdh counter boom")

    def fake_close_query(h: Any) -> int:
        closed_handles.append(h.value if hasattr(h, "value") else int(h))
        return 0

    monkeypatch.setattr(memory_api_module.pdh, "PdhOpenQueryW", fake_open_query)
    monkeypatch.setattr(memory_api_module.pdh, "PdhAddEnglishCounterW", exploding_add_counter)
    monkeypatch.setattr(memory_api_module.pdh, "PdhCloseQuery", fake_close_query)

    assert MemoryAPI._init_swap_query() is False
    assert MemoryAPI._swap_query is None
    assert MemoryAPI._swap_counter is None
    assert MemoryAPI._swap_init_failed is True
    assert closed_handles == [0x3333]
    assert MemoryAPI._init_swap_query() is False

    closed_handles.clear()
    MemoryAPI._swap_init_failed = False

    def ok_add_counter(_q: Any, _path: Any, _ud: Any, out_ptr: Any) -> int:
        ctypes.cast(out_ptr, ctypes.POINTER(wintypes.HANDLE)).contents.value = 0x4444
        return 0

    polled = threading.Event()
    monkeypatch.setattr(memory_api_module.pdh, "PdhAddEnglishCounterW", ok_add_counter)

    def fake_get_data() -> MemoryData:
        assert MemoryAPI._init_swap_query() is True
        polled.set()
        return MemoryData(VirtualMemory(1, 1, 0.0, 0, 1), SwapMemory(0, 0, 0, 0.0), 0)

    monkeypatch.setattr(MemoryAPI, "get_data", staticmethod(fake_get_data))

    worker = MemoryWorker.get_instance(60000)
    assert worker is not None
    worker.subscribe(1, 60000)
    assert polled.wait(2.0)

    assert worker.stop(2000) is True
    assert closed_handles == [0x3333]
    assert MemoryAPI._swap_query is None
    assert MemoryAPI._swap_counter is None


def test_cgmb6_gpu_api_null_pdh_handle_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-6: Failed PdhOpenQueryW must prevent PdhCollectQueryData/PdhCloseQuery on null handle."""
    collect_calls = 0
    close_calls = 0

    def fake_collect(*_args: Any) -> int:
        nonlocal collect_calls
        collect_calls += 1
        return 0

    def fake_close(*_args: Any) -> int:
        nonlocal close_calls
        close_calls += 1
        return 0

    monkeypatch.setattr(gpu_api_module.pdh, "PdhOpenQueryW", _return_one)
    monkeypatch.setattr(gpu_api_module.pdh, "PdhCollectQueryData", fake_collect)
    monkeypatch.setattr(gpu_api_module.pdh, "PdhCloseQuery", fake_close)

    api = GpuApi({0})
    api.prime()
    assert api.collect() == []
    api.close()
    assert collect_calls == 0
    assert close_calls == 0

    def fake_open_ok(_src: Any, _ud: Any, out_ptr: Any) -> int:
        ctypes.cast(out_ptr, ctypes.POINTER(wintypes.HANDLE)).contents.value = 0x5555
        return 0

    monkeypatch.setattr(gpu_api_module.pdh, "PdhOpenQueryW", fake_open_ok)
    monkeypatch.setattr(gpu_api_module.pdh, "PdhAddEnglishCounterW", _return_one)

    api2 = GpuApi({0})
    api2.close()
    api2.close()
    assert close_calls == 1
    assert api2._query is None


# ---------------------------------------------------------------------------
# CGMB-7: NoPollingWithZeroSubscribers / ConsistentSubscriberInterval
# ---------------------------------------------------------------------------


def test_cgmb7_cpu_subscriber_refcount_min_interval_and_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-7: CpuWorker uses min(intervals), wakes immediately on shrink, and stops at 0 subscribers."""
    poll_times: list[float] = []
    first_poll = threading.Event()
    second_poll = threading.Event()
    third_poll = threading.Event()

    def fake_get_data() -> CpuData:
        poll_times.append(time.monotonic())
        if len(poll_times) == 1:
            first_poll.set()
        elif len(poll_times) == 2:
            second_poll.set()
        elif len(poll_times) >= 3:
            third_poll.set()
        return CpuData(CpuFreq(3000.0, 0.0, 4000.0), 25.0, [25.0], 1, 1)

    monkeypatch.setattr(CpuAPI, "get_data", staticmethod(fake_get_data))
    monkeypatch.setattr(CpuAPI, "cleanup", staticmethod(_noop))

    worker = CpuWorker.get_instance(60000)
    assert worker is not None

    worker.subscribe(101, 60000)
    assert first_poll.wait(2.0)

    worker.subscribe(102, 60000)
    assert second_poll.wait(2.0)

    t_shrink = time.monotonic()
    worker.subscribe(101, 50)
    assert worker._update_interval == 50
    assert third_poll.wait(1.0)
    assert (time.monotonic() - t_shrink) < 0.8

    worker.unsubscribe(101)
    assert worker._update_interval == 60000
    assert worker.isRunning()

    worker.unsubscribe(102)
    assert worker.wait(2000)
    assert not worker.isRunning()


def test_cgmb7_monitors_unsubscribe_on_destroyed_and_stop_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-7: Destroying CpuMonitor, MemoryMonitor, and GpuMonitor stops their singleton workers."""
    cpu_polled = threading.Event()
    mem_polled = threading.Event()
    gpu_primed_sets: list[frozenset[int]] = []
    gpu_reprimed_without_1 = threading.Event()

    def fake_cpu_data() -> CpuData:
        cpu_polled.set()
        return CpuData(CpuFreq(3000.0, 0.0, 4000.0), 5.0, [5.0], 1, 1)

    def fake_mem_data() -> MemoryData:
        mem_polled.set()
        return MemoryData(VirtualMemory(1, 1, 0.0, 0, 1), SwapMemory(0, 0, 0, 0.0), 0)

    monkeypatch.setattr(CpuAPI, "get_data", staticmethod(fake_cpu_data))
    monkeypatch.setattr(CpuAPI, "cleanup", staticmethod(_noop))
    monkeypatch.setattr(MemoryAPI, "get_data", staticmethod(fake_mem_data))
    monkeypatch.setattr(MemoryAPI, "cleanup", staticmethod(_noop))

    class FakeGpuApi:
        def __init__(self, indices: frozenset[int]) -> None:
            self._indices = indices

        def prime(self) -> None:
            gpu_primed_sets.append(self._indices)
            if len(gpu_primed_sets) >= 2 and self._indices == frozenset({0}):
                gpu_reprimed_without_1.set()

        def available_indices(self) -> set[int]:
            return {0, 1}

        def collect(self) -> list[GpuData]:
            return [GpuData(i, f"GPU {i}", 1.0, 1024, 1, 1023, 0, 0, 0, 0, 0.0) for i in sorted(self._indices)]

        def close(self) -> None:
            pass

    monkeypatch.setattr(gpu_api_module, "GpuApi", FakeGpuApi)

    cpu_mon = CpuMonitor()
    mem_mon = MemoryMonitor()
    gpu_mon0 = GpuMonitor()
    gpu_mon1 = GpuMonitor()
    gpu_mon1.setProperty("gpuIndex", 1)

    wait(20)
    assert cpu_polled.wait(2.0)
    assert mem_polled.wait(2.0)
    assert _wait_until(lambda: frozenset({0, 1}) in gpu_primed_sets)

    gpu_mon1.deleteLater()
    wait(20)
    assert gpu_reprimed_without_1.wait(2.0)
    assert GpuWorker._instance is not None and GpuWorker._instance.isRunning()

    cpu_mon.deleteLater()
    mem_mon.deleteLater()
    gpu_mon0.deleteLater()
    wait(30)

    assert _wait_until(lambda: CpuWorker._instance is not None and not CpuWorker._instance.isRunning())
    assert _wait_until(lambda: MemoryWorker._instance is not None and not MemoryWorker._instance.isRunning())
    assert _wait_until(lambda: GpuWorker._instance is not None and not GpuWorker._instance.isRunning())


# ---------------------------------------------------------------------------
# CGMB-8: ValidPdhCounterItemStatus
# ---------------------------------------------------------------------------


def test_cgmb8_gpu_pdh_read_array_filters_invalid_cstatus_nonfinite_and_retries_more_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CGMB-8: _pdh_read_array retries once on PDH_MORE_DATA and skips bad CStatus / NaN / Inf values."""
    monkeypatch.setattr(gpu_api_module.pdh, "PdhOpenQueryW", _return_one)
    api = GpuApi({0})

    item_size = ctypes.sizeof(PDH_FMT_COUNTERVALUE_ITEM_W)
    call_no = 0
    names = [
        ctypes.create_unicode_buffer("pid_1_luid_0x00000000_0x00000001_phys_0_eng_0_engtype_3D"),
        ctypes.create_unicode_buffer("pid_2_luid_0x00000000_0x00000001_phys_0_eng_0_engtype_3D"),
        ctypes.create_unicode_buffer("pid_3_luid_0x00000000_0x00000001_phys_0_eng_0_engtype_3D"),
        ctypes.create_unicode_buffer("pid_4_luid_0x00000000_0x00000001_phys_0_eng_0_engtype_3D"),
    ]

    def fake_get_array(
        _counter: Any,
        _fmt: int,
        buf_size_ptr: Any,
        count_ptr: Any,
        buf: Any,
    ) -> int:
        nonlocal call_no
        call_no += 1
        sz = ctypes.cast(buf_size_ptr, ctypes.POINTER(wintypes.DWORD)).contents
        cnt = ctypes.cast(count_ptr, ctypes.POINTER(wintypes.DWORD)).contents

        if call_no == 1:
            sz.value = 2 * item_size
            cnt.value = 2
            return c_long(0x800007D2).value
        if call_no == 2:
            sz.value = 4 * item_size
            cnt.value = 4
            return c_long(0x800007D2).value
        assert sz.value >= 4 * item_size
        arr = ctypes.cast(buf, ctypes.POINTER(PDH_FMT_COUNTERVALUE_ITEM_W))
        cnt.value = 4
        arr[0].szName = ctypes.cast(names[0], wintypes.LPWSTR)
        arr[0].FmtValue.CStatus = 0
        arr[0].FmtValue.doubleValue = 42.5
        arr[1].szName = ctypes.cast(names[1], wintypes.LPWSTR)
        arr[1].FmtValue.CStatus = 0x800007D6
        arr[1].FmtValue.doubleValue = float("nan")
        arr[2].szName = ctypes.cast(names[2], wintypes.LPWSTR)
        arr[2].FmtValue.CStatus = 0
        arr[2].FmtValue.doubleValue = float("inf")
        arr[3].szName = ctypes.cast(names[3], wintypes.LPWSTR)
        arr[3].FmtValue.CStatus = 0
        arr[3].FmtValue.doubleValue = -5.0
        return 0

    monkeypatch.setattr(gpu_api_module.pdh, "PdhGetFormattedCounterArrayW", fake_get_array)

    rows = api._pdh_read_array(wintypes.HANDLE(0x999))
    assert call_no == 3
    assert rows == [
        ("pid_1_luid_0x00000000_0x00000001_phys_0_eng_0_engtype_3D", 42.5),
        ("pid_4_luid_0x00000000_0x00000001_phys_0_eng_0_engtype_3D", 0.0),
    ]


# ---------------------------------------------------------------------------
# CGMB-9: NonBlockingGuiThread (BatteryMonitor -> BatteryWorker)
# ---------------------------------------------------------------------------


def test_cgmb9_battery_monitor_polls_off_gui_thread_and_shares_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-9: BatteryMonitor polls on shared background BatteryWorker thread, never blocking GUI thread."""
    main_tid = threading.get_ident()
    poll_tids: list[int] = []
    polled = threading.Event()
    sample = BatteryData(75, False, False, 3600, -10.0, 12.1, 40000, 50000, 55000, 31.2, 50, "LiP", 90.9)

    class FakeBatApi:
        def get_status(self) -> BatteryData | None:
            poll_tids.append(threading.get_ident())
            polled.set()
            return sample

    fake_bat = FakeBatApi()

    def get_fake_bat() -> FakeBatApi:
        return fake_bat

    monkeypatch.setattr(BatteryAPI, "instance", staticmethod(get_fake_bat))

    mon1 = BatteryMonitor()
    mon2 = BatteryMonitor()
    wait(20)
    assert polled.wait(2.0)
    assert _wait_until(lambda: mon1.property("available") is True and mon2.property("available") is True)

    assert poll_tids and all(tid != main_tid for tid in poll_tids)
    assert mon1._worker is mon2._worker
    assert mon1.property("data")["percent"] == 75
    assert mon2.property("data")["percent"] == 75

    mon1.deleteLater()
    mon2.deleteLater()
    wait(30)
    assert _wait_until(lambda: BatteryWorker._instance is not None and not BatteryWorker._instance.isRunning())


# ---------------------------------------------------------------------------
# CGMB-10: ValidCachedBatteryDevicePath
# ---------------------------------------------------------------------------


def test_cgmb10_battery_stale_device_path_invalidated_and_reenumerated(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-10: CreateFileW failure or IOCTL_BATTERY_QUERY_TAG failure clears _device_path for re-enumeration."""
    api = BatteryAPI.instance()

    # Case 1: CreateFileW returns INVALID_HANDLE_VALUE
    api._device_path = r"\\?\stale-1"
    monkeypatch.setattr(battery_api_module.kernel32, "CreateFileW", _return_invalid_handle)
    api._get_extended_info(r"\\?\stale-1")
    assert api._device_path is None

    # Case 2: IOCTL_BATTERY_QUERY_TAG fails
    api._device_path = r"\\?\stale-2"
    closed: list[object] = []

    def fake_create_ok(*_args: Any) -> int:
        return 0x77

    def fake_close(h: Any) -> int:
        closed.append(h)
        return 1

    monkeypatch.setattr(battery_api_module.kernel32, "CreateFileW", fake_create_ok)
    monkeypatch.setattr(battery_api_module.kernel32, "DeviceIoControl", _return_zero)
    monkeypatch.setattr(battery_api_module.kernel32, "CloseHandle", fake_close)
    api._get_extended_info(r"\\?\stale-2")
    assert api._device_path is None
    assert closed == [0x77]

    # Case 3: IOCTL_BATTERY_QUERY_TAG succeeds but returns battery_tag == 0
    api._device_path = r"\\?\stale-3"

    def zero_tag_ioctl(_h: Any, code: int, _ib: Any, _is: int, ob: Any, _os: int, _br: Any, _ov: Any) -> int:
        if code == IOCTL_BATTERY_QUERY_TAG:
            ctypes.cast(ob, ctypes.POINTER(wintypes.ULONG)).contents.value = 0
            return 1
        return 0

    monkeypatch.setattr(battery_api_module.kernel32, "DeviceIoControl", zero_tag_ioctl)
    api._get_extended_info(r"\\?\stale-3")
    assert api._device_path is None

    # Case 4: Next get_status() re-enumerates after invalidation and recovers extended telemetry
    enum_calls = 0

    def fake_basic() -> tuple[int, bool, bool, int]:
        return 80, False, False, 3600

    def fake_enum_path() -> str | None:
        nonlocal enum_calls
        if api._device_path:
            return api._device_path
        enum_calls += 1
        api._device_path = r"\\?\fresh-battery"
        return api._device_path

    def fake_create_only_fresh(path: str, *_args: Any) -> int:
        return 0x88 if path == r"\\?\fresh-battery" else _return_invalid_handle()

    def good_ioctl(_h: Any, code: int, _ib: Any, _is: int, ob: Any, _os: int, _br: Any, _ov: Any) -> int:
        if code == IOCTL_BATTERY_QUERY_TAG:
            ctypes.cast(ob, ctypes.POINTER(wintypes.ULONG)).contents.value = 1
            return 1
        if code == IOCTL_BATTERY_QUERY_STATUS:
            st = ctypes.cast(ob, ctypes.POINTER(BATTERY_STATUS))
            st.contents.PowerState = 0
            st.contents.Capacity = 42000
            st.contents.Voltage = 12300
            st.contents.Rate = -10000
            return 1
        return 0

    api._device_path = r"\\?\stale-old"
    monkeypatch.setattr(api, "_get_basic_status", fake_basic)
    monkeypatch.setattr(api, "_get_battery_device_path", fake_enum_path)
    monkeypatch.setattr(battery_api_module.kernel32, "CreateFileW", fake_create_only_fresh)
    monkeypatch.setattr(battery_api_module.kernel32, "DeviceIoControl", good_ioctl)

    first = api.get_status()
    assert first is not None and first.voltage is None
    assert api._device_path is None

    second = api.get_status()
    assert second is not None
    assert enum_calls == 1
    assert second.voltage == pytest.approx(12.3)
    assert second.rate == pytest.approx(-10.0)


# ---------------------------------------------------------------------------
# CGMB-11: NonNegativeSwapTotal
# ---------------------------------------------------------------------------


def test_cgmb11_memory_swap_total_clamped_non_negative(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-11: CommitLimit < PhysicalTotal (no pagefile) must clamp SwapMemory.total to 0."""

    def fake_get_perf(perf_ptr: Any, _cb: int) -> int:
        perf = ctypes.cast(perf_ptr, ctypes.POINTER(PERFORMANCE_INFORMATION)).contents
        perf.PageSize = 4096
        perf.CommitLimit = 1000
        perf.PhysicalTotal = 2000
        return 1

    monkeypatch.setattr(memory_api_module.psapi, "GetPerformanceInfo", fake_get_perf)

    swap = MemoryAPI.swap_memory()
    assert swap == SwapMemory(total=0, used=0, free=0, percent=0.0)


# ---------------------------------------------------------------------------
# CGMB-12: DistinctMultiGpuVendorBinding / VendorLibCleanupOnLoadError
# ---------------------------------------------------------------------------


def test_cgmb12_nvml_distinct_identical_gpu_handles_and_load_error_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-12: Two identical NVIDIA GPUs bind distinct NVML handles; load error calls nvmlShutdown."""
    handles = [0xA001, 0xA002]

    class FakeNvmlDual:
        def nvmlInit_v2(self) -> int:
            return 0

        def nvmlShutdown(self) -> int:
            return 0

        def nvmlDeviceGetCount_v2(self, count_ptr: Any) -> int:
            ctypes.cast(count_ptr, ctypes.POINTER(ctypes.c_uint)).contents.value = 2
            return 0

        def nvmlDeviceGetHandleByIndex_v2(self, idx: int, out_ptr: Any) -> int:
            ctypes.cast(out_ptr, ctypes.POINTER(c_void_p)).contents.value = handles[idx]
            return 0

        def nvmlDeviceGetName(self, _h: Any, buf: Any, _length: int) -> int:
            buf.value = b"NVIDIA GeForce RTX 4090"
            return 0

        def nvmlDeviceGetMemoryInfo(self, _h: Any, _mem: Any) -> int:
            return 1

    monkeypatch.setattr(gpu_api_module, "NvmlLibrary", FakeNvmlDual)
    monkeypatch.setattr(gpu_api_module.pdh, "PdhOpenQueryW", _return_one)

    api = GpuApi({0, 1})
    dxgi_gpus: list[_DxgiGpu] = [
        {
            "name": "NVIDIA GeForce RTX 4090",
            "vram_total": 100,
            "shared_total": 50,
            "luid_str": "luid_0x0_0x1",
            "vendor_id": _VENDOR_NVIDIA,
        },
        {
            "name": "NVIDIA GeForce RTX 4090",
            "vram_total": 100,
            "shared_total": 50,
            "luid_str": "luid_0x0_0x2",
            "vendor_id": _VENDOR_NVIDIA,
        },
    ]
    api._dxgi_gpus = dxgi_gpus
    api._luid_info = api._build_luid_info(["luid_0x0_0x1", "luid_0x0_0x2"])
    api._nvml.load()
    api._bind_nvml()

    h0 = api._luid_info["luid_0x0_0x1"].get("nvml_handle")
    h1 = api._luid_info["luid_0x0_0x2"].get("nvml_handle")
    assert h0 is not None and h1 is not None
    assert h0.value == 0xA001
    assert h1.value == 0xA002

    shutdown_called = 0

    class FakeNvmlCrash:
        def nvmlInit_v2(self) -> int:
            return 0

        def nvmlDeviceGetCount_v2(self, _count_ptr: Any) -> int:
            raise RuntimeError("nvml fault")

        def nvmlShutdown(self) -> int:
            nonlocal shutdown_called
            shutdown_called += 1
            return 0

    monkeypatch.setattr(gpu_api_module, "NvmlLibrary", FakeNvmlCrash)
    nvml = _NvmlState()
    nvml.load()
    assert shutdown_called == 1
    assert nvml.dll is None
    assert nvml.name_map == {}


def test_cgmb12_adl_pci_and_id_dedup_and_load_error_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """CGMB-12: ADL deduplicates logical display outputs per physical GPU and cleans up on init/load errors."""

    class FakeAdlMultiDisplay:
        has_overdrive_n_temperature = True
        has_overdrive_n_fan_control = True
        has_overdrive5_temperature = False
        has_overdrive5_fan_speed = False

        def ADL2_Main_Control_Create(self, cb: Any, _enum_connected: int, ctx_ptr: Any) -> int:
            cb(32)
            ctypes.cast(ctx_ptr, ctypes.POINTER(c_void_p)).contents.value = 0xBEEF
            return 0

        def ADL2_Main_Control_Destroy(self, _ctx: Any) -> int:
            return 0

        def ADL2_Adapter_NumberOfAdapters_Get(self, _ctx: Any, count_ptr: Any) -> int:
            ctypes.cast(count_ptr, ctypes.POINTER(ctypes.c_int)).contents.value = 4
            return 0

        def ADL2_Adapter_Active_Get(self, _ctx: Any, _idx: int, active_ptr: Any) -> int:
            ctypes.cast(active_ptr, ctypes.POINTER(ctypes.c_int)).contents.value = 1
            return 0

        def ADL2_Adapter_AdapterInfo_Get(self, _ctx: Any, infos: Any, _size: int) -> int:
            pci = [(1, 0, 0), (1, 0, 0), (1, 0, 0), (2, 0, 0)]
            for idx, (bus, dev, fn) in enumerate(pci):
                infos[idx].iSize = ctypes.sizeof(ADLAdapterInfo)
                infos[idx].iAdapterIndex = idx
                infos[idx].iBusNumber = bus
                infos[idx].iDeviceNumber = dev
                infos[idx].iFunctionNumber = fn
            return 0

    monkeypatch.setattr(gpu_api_module, "AdlLibrary", FakeAdlMultiDisplay)
    monkeypatch.setattr(gpu_api_module.pdh, "PdhOpenQueryW", _return_one)

    api = GpuApi({0, 1})
    api._dxgi_gpus = [
        {
            "name": "AMD RX 7900",
            "vram_total": 100,
            "shared_total": 50,
            "luid_str": "luid_0x0_0x10",
            "vendor_id": _VENDOR_AMD,
        },
        {
            "name": "AMD iGPU",
            "vram_total": 50,
            "shared_total": 50,
            "luid_str": "luid_0x0_0x20",
            "vendor_id": _VENDOR_AMD,
        },
    ]
    api._luid_info = api._build_luid_info(["luid_0x0_0x10", "luid_0x0_0x20"])
    api._adl.load()
    api._bind_adl()

    assert api._adl.active_indices == [0, 3]
    assert api._luid_info["luid_0x0_0x10"].get("adl_index") == 0
    assert api._luid_info["luid_0x0_0x20"].get("adl_index") == 3
    api._adl.shutdown()
    assert api._adl._malloc_blocks == {}

    # Fallback deduplication via ADL2_Adapter_ID_Get when AdapterInfo_Get is unavailable
    class FakeAdlIdFallback:
        has_overdrive_n_temperature = False
        has_overdrive_n_fan_control = False
        has_overdrive5_temperature = False
        has_overdrive5_fan_speed = False

        def ADL2_Main_Control_Create(self, cb: Any, _enum_connected: int, ctx_ptr: Any) -> int:
            cb(16)
            ctypes.cast(ctx_ptr, ctypes.POINTER(c_void_p)).contents.value = 0x1234
            return 0

        def ADL2_Main_Control_Destroy(self, _ctx: Any) -> int:
            return 0

        def ADL2_Adapter_NumberOfAdapters_Get(self, _ctx: Any, count_ptr: Any) -> int:
            ctypes.cast(count_ptr, ctypes.POINTER(ctypes.c_int)).contents.value = 3
            return 0

        def ADL2_Adapter_Active_Get(self, _ctx: Any, _idx: int, active_ptr: Any) -> int:
            ctypes.cast(active_ptr, ctypes.POINTER(ctypes.c_int)).contents.value = 1
            return 0

        def ADL2_Adapter_ID_Get(self, _ctx: Any, idx: int, id_ptr: Any) -> int:
            ids = [700, 700, 800]
            ctypes.cast(id_ptr, ctypes.POINTER(ctypes.c_int)).contents.value = ids[idx]
            return 0

    monkeypatch.setattr(gpu_api_module, "AdlLibrary", FakeAdlIdFallback)
    adl_id = _AdlState()
    adl_id.load()
    assert adl_id.active_indices == [0, 2]
    adl_id.shutdown()

    # Failed ADL2_Main_Control_Create must clear _malloc_blocks
    class FakeAdlCreateFail:
        has_overdrive_n_temperature = False
        has_overdrive_n_fan_control = False
        has_overdrive5_temperature = False
        has_overdrive5_fan_speed = False

        def ADL2_Main_Control_Create(self, cb: Any, _enum_connected: int, _ctx_ptr: Any) -> int:
            cb(64)
            return -1

    monkeypatch.setattr(gpu_api_module, "AdlLibrary", FakeAdlCreateFail)
    adl_fail = _AdlState()
    adl_fail.load()
    assert adl_fail.dll is None
    assert adl_fail._malloc_blocks == {}

    # Exception after ADL2_Main_Control_Create must call Destroy and clear _malloc_blocks
    destroyed = 0

    class FakeAdlMidCrash:
        has_overdrive_n_temperature = False
        has_overdrive_n_fan_control = False
        has_overdrive5_temperature = False
        has_overdrive5_fan_speed = False

        def ADL2_Main_Control_Create(self, cb: Any, _enum_connected: int, ctx_ptr: Any) -> int:
            cb(64)
            ctypes.cast(ctx_ptr, ctypes.POINTER(c_void_p)).contents.value = 0xCAFE
            return 0

        def ADL2_Adapter_NumberOfAdapters_Get(self, _ctx: Any, _count_ptr: Any) -> int:
            raise RuntimeError("adl enum boom")

        def ADL2_Main_Control_Destroy(self, _ctx: Any) -> int:
            nonlocal destroyed
            destroyed += 1
            return 0

    monkeypatch.setattr(gpu_api_module, "AdlLibrary", FakeAdlMidCrash)
    adl_crash = _AdlState()
    adl_crash.load()
    assert destroyed == 1
    assert adl_crash.dll is None
    assert adl_crash._malloc_blocks == {}
