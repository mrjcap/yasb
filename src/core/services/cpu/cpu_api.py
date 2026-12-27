"""
Windows CPU API using PDH

Note: If PDH counters are broken/corrupted, this module will return
safe default values instead of crashing. Users can repair PDH counters
by running: lodctr /r (as Administrator) or rebuilding performance counters.
"""

import ctypes
import logging
import threading
import time
from contextlib import suppress
from ctypes import POINTER, byref, wintypes
from typing import ClassVar, NamedTuple

from PyQt6.QtCore import QCoreApplication, QObject, QThread, pyqtSignal, pyqtSlot

from core.utils.system import get_build_and_ubr
from core.utils.win32.bindings.kernel32 import kernel32
from core.utils.win32.bindings.pdh import pdh
from core.utils.win32.constants import PDH_FMT_DOUBLE, PDH_FMT_LARGE
from core.utils.win32.structs import PDH_FMT_COUNTERVALUE_DOUBLE, PDH_FMT_COUNTERVALUE_LARGE, SYSTEM_INFO


class CpuFreq(NamedTuple):
    """CPU frequency in MHz."""

    current: float
    min: float
    max: float


class CpuData(NamedTuple):
    """CPU data snapshot."""

    freq: CpuFreq
    percent: float
    percent_per_core: list[float]
    cores_physical: int
    cores_logical: int


class CpuAPI:
    """Windows CPU API using PDH performance counters.

    All PDH state is held as class attributes and accessed via classmethods.
    If PDH counters are corrupted, safe defaults are returned instead of
    crashing. Repair with: lodctr /r (as Administrator).
    """

    CpuData = CpuData
    CpuFreq = CpuFreq

    _lock: ClassVar[threading.RLock] = threading.RLock()

    _cores_logical: int | None = None
    _cores_physical: int | None = None

    _query: wintypes.HANDLE | None = None
    _counter_total: wintypes.HANDLE | None = None
    _counter_perf: wintypes.HANDLE | None = None
    _counters_per_core: list[wintypes.HANDLE] = []
    _base_freq: float = 0.0

    _init_failed: bool = False
    _error_logged: bool = False

    # Windows build 26100+ (Win11 24H2) on '% Processor Time'.
    # Older builds (Win10, Win11 pre-24H2) use '% Processor Utility'.
    _WIN11_24H2_BUILD = 26100

    @classmethod
    def _get_core_counts(cls) -> tuple[int, int]:
        """Get and cache logical and physical core counts."""
        if cls._cores_logical is None:
            cls._cores_logical = cls._get_logical_cores()
        if cls._cores_physical is None:
            cls._cores_physical = cls._get_physical_cores()
        return cls._cores_logical, cls._cores_physical

    @classmethod
    def _get_logical_cores(cls) -> int:
        """Get logical core count via GetSystemInfo."""
        try:
            sysinfo = SYSTEM_INFO()
            kernel32.GetSystemInfo(byref(sysinfo))
            return max(1, sysinfo.dwNumberOfProcessors)
        except Exception:
            return 1

    @classmethod
    def _get_physical_cores(cls) -> int:
        """Get physical core count via GetLogicalProcessorInformationEx."""
        logical = cls._cores_logical or 1
        try:
            RelationProcessorCore = 0
            length = wintypes.DWORD(0)

            kernel32.GetLogicalProcessorInformationEx(RelationProcessorCore, None, byref(length))
            if length.value == 0:
                return max(1, logical // 2)

            buffer = (ctypes.c_byte * length.value)()
            if not kernel32.GetLogicalProcessorInformationEx(RelationProcessorCore, buffer, byref(length)):
                return max(1, logical // 2)

            physical = 0
            offset = 0
            while offset < length.value:
                relationship = ctypes.cast(ctypes.addressof(buffer) + offset, POINTER(wintypes.DWORD)).contents.value
                size = ctypes.cast(ctypes.addressof(buffer) + offset + 4, POINTER(wintypes.DWORD)).contents.value
                if relationship == RelationProcessorCore:
                    physical += 1
                offset += size

            return physical if physical > 0 else max(1, logical // 2)
        except Exception:
            return max(1, logical // 2)

    @classmethod
    def _init_query(cls) -> bool:
        """Initialize the PDH query with all counters."""
        with cls._lock:
            if cls._query is not None:
                return True
            if cls._init_failed:
                return False

            logical, _ = cls._get_core_counts()

            try:
                query = wintypes.HANDLE()
                status = pdh.PdhOpenQueryW(None, None, byref(query))
                if status != 0:
                    cls._init_failed = True
                    if not cls._error_logged:
                        logging.warning(
                            "Failed to open PDH query (status=%s). CPU widget will show default values.", status
                        )
                        cls._error_logged = True
                    return False
                cls._query = query

                # Win11 24H2+ (build >= 26100) uses '% Processor Time', older Windows uses '% Processor Utility'.
                build, _ = get_build_and_ubr()
                if build >= cls._WIN11_24H2_BUILD:
                    total_counter = r"\Processor Information(_Total)\% Processor Time"
                    core_counter = "\\Processor Information(0,{i})\\% Processor Time"
                else:
                    total_counter = r"\Processor Information(_Total)\% Processor Utility"
                    core_counter = "\\Processor Information(0,{i})\\% Processor Utility"

                # Total CPU percent
                cls._counter_total = wintypes.HANDLE()
                status = pdh.PdhAddEnglishCounterW(cls._query, total_counter, None, byref(cls._counter_total))
                if status != 0:
                    # Fallback to % Processor Time if % Processor Utility is unavailable
                    if build < cls._WIN11_24H2_BUILD:
                        logging.info("'%% Processor Utility' unavailable, falling back to '%% Processor Time'.")
                        status = pdh.PdhAddEnglishCounterW(
                            cls._query,
                            r"\Processor Information(_Total)\% Processor Time",
                            None,
                            byref(cls._counter_total),
                        )
                    if status != 0:
                        cls._cleanup_query()
                        cls._init_failed = True
                        if not cls._error_logged:
                            logging.warning(
                                "Failed to add CPU percent counter (status=%s). PDH counters may be corrupted. Try running 'lodctr /r' as Administrator.",
                                status,
                            )
                            cls._error_logged = True
                        return False

                # Processor performance (for frequency calculation)
                cls._counter_perf = wintypes.HANDLE()
                pdh.PdhAddEnglishCounterW(
                    cls._query,
                    r"\Processor Information(_Total)\% Processor Performance",
                    None,
                    byref(cls._counter_perf),
                )

                # Per-core CPU percent
                cls._counters_per_core = []
                for i in range(logical):
                    counter = wintypes.HANDLE()
                    status = pdh.PdhAddEnglishCounterW(cls._query, core_counter.format(i=i), None, byref(counter))
                    if status != 0 and build < cls._WIN11_24H2_BUILD:
                        # Fallback per-core counter
                        pdh.PdhAddEnglishCounterW(
                            cls._query, f"\\Processor Information(0,{i})\\% Processor Time", None, byref(counter)
                        )
                    cls._counters_per_core.append(counter)

                # Initial data collection
                pdh.PdhCollectQueryData(cls._query)

                # Cache base frequency
                freq_counter = wintypes.HANDLE()
                if (
                    pdh.PdhAddEnglishCounterW(
                        cls._query, r"\Processor Information(_Total)\Processor Frequency", None, byref(freq_counter)
                    )
                    == 0
                ):
                    pdh.PdhCollectQueryData(cls._query)
                    val = PDH_FMT_COUNTERVALUE_LARGE()
                    if pdh.PdhGetFormattedCounterValue(freq_counter, PDH_FMT_LARGE, None, byref(val)) == 0:
                        cls._base_freq = float(val.largeValue)

                return True

            except Exception as e:
                cls._cleanup_query()
                cls._init_failed = True
                if not cls._error_logged:
                    logging.error("PDH initialization error: %s", e)
                    cls._error_logged = True
                return False

    @classmethod
    def cleanup(cls) -> None:
        """Release cached PDH query resources."""
        cls._cleanup_query()

    @classmethod
    def _cleanup_query(cls):
        """Release PDH query resources."""
        with cls._lock:
            if cls._query is not None:
                try:
                    pdh.PdhCloseQuery(cls._query)
                except Exception:
                    pass
            cls._query = None
            cls._counter_total = None
            cls._counter_perf = None
            cls._counters_per_core = []

    @classmethod
    def _get_counter_double(cls, counter: wintypes.HANDLE | None) -> float:
        """Read a double value from a PDH counter."""
        if counter is None:
            return 0.0
        try:
            val = PDH_FMT_COUNTERVALUE_DOUBLE()
            status = pdh.PdhGetFormattedCounterValue(counter, PDH_FMT_DOUBLE, None, byref(val))
            if status == 0 and val.CStatus == 0:
                return val.doubleValue
        except Exception:
            pass
        return 0.0

    @classmethod
    def get_data(cls) -> CpuData:
        """Collect all CPU data in a single call.

        Returns safe defaults if PDH is unavailable or corrupted.
        """
        with cls._lock:
            logical, physical = cls._get_core_counts()

            if not cls._init_query():
                return CpuData(
                    freq=CpuFreq(0.0, 0.0, cls._base_freq),
                    percent=0.0,
                    percent_per_core=[0.0] * logical,
                    cores_physical=physical,
                    cores_logical=logical,
                )

            try:
                status = pdh.PdhCollectQueryData(cls._query)
                if status != 0:
                    return CpuData(
                        freq=CpuFreq(cls._base_freq, 0.0, cls._base_freq),
                        percent=0.0,
                        percent_per_core=[0.0] * logical,
                        cores_physical=physical,
                        cores_logical=logical,
                    )

                # Total CPU percent
                percent = min(100.0, max(0.0, round(cls._get_counter_double(cls._counter_total), 1)))

                # Current frequency from performance percentage
                perf_pct = cls._get_counter_double(cls._counter_perf)
                current_freq = round(cls._base_freq * perf_pct / 100.0, 1) if perf_pct > 0 else cls._base_freq
                freq = CpuFreq(current=current_freq, min=0.0, max=cls._base_freq)

                # Per-core percentages
                per_core = [min(100.0, max(0.0, round(cls._get_counter_double(c), 1))) for c in cls._counters_per_core]

                return CpuData(
                    freq=freq,
                    percent=percent,
                    percent_per_core=per_core,
                    cores_physical=physical,
                    cores_logical=logical,
                )

            except Exception as e:
                if not cls._error_logged:
                    logging.warning("CPU data collection error: %s", e)
                    cls._error_logged = True
                return CpuData(
                    freq=CpuFreq(cls._base_freq, 0.0, cls._base_freq),
                    percent=0.0,
                    percent_per_core=[0.0] * logical,
                    cores_physical=physical,
                    cores_logical=logical,
                )


class CpuWorker(QThread):
    """Background thread for non-blocking CPU data collection."""

    _class_lock: ClassVar[threading.Lock] = threading.Lock()
    _instance: ClassVar[CpuWorker | None] = None
    _quitting: ClassVar[bool] = False
    _retiring: ClassVar[set[CpuWorker]] = set()
    data_ready = pyqtSignal(object)

    @classmethod
    def is_quitting(cls) -> bool:
        return cls._quitting or QCoreApplication.closingDown()

    @classmethod
    def get_instance(cls, update_interval: int) -> CpuWorker | None:
        """Get or create the singleton worker instance."""
        with cls._class_lock:
            if cls.is_quitting():
                return None
            if cls._instance is None:
                cls._instance = cls(update_interval)
            with cls._instance._lock:
                cls._instance._users += 1
            return cls._instance

    def release_user(self) -> None:
        """Decrement the caller reference count without stopping an idle reusable singleton."""
        with self._lock:
            if self._users > 0:
                self._users -= 1

    def release(self) -> None:
        """Decrement the reference count and stop the worker when no users or subscribers remain."""
        cls = type(self)
        should_stop = False
        running = False
        with cls._class_lock:
            with self._lock:
                if self._users > 0:
                    self._users -= 1
                if self._users == 0 and not self._subscribers:
                    should_stop = True
                    self._stop_event.set()
                    self._released = True
                    self._wake_event.set()
                    running = self.isRunning()
            if should_stop:
                if cls._instance is self:
                    cls._instance = None
                if running:
                    cls._retiring.add(self)
        if should_stop:
            self._finish_stop(running)

    def __init__(self, update_interval: int, parent: QObject | None = None):
        super().__init__(parent)
        self._lock = threading.Lock()
        self._users = 0
        self.last: CpuData | None = None
        self._update_interval = update_interval
        self._subscribers: dict[int, int] = {}
        self._subscribers_managed = False
        self._force_poll = False
        self._restart_if_active = False
        self._released = False
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self.finished.connect(self._on_thread_finished)
        app_inst = QCoreApplication.instance()
        if app_inst is not None:
            app_inst.aboutToQuit.connect(self._on_about_to_quit)

    def _effective_interval_locked(self) -> int:
        if self._subscribers:
            return min(self._subscribers.values())
        return self._update_interval

    def subscribe(self, subscriber_id: int, update_interval: int) -> None:
        """Register or update a subscriber and ensure the worker is polling at the minimum interval."""
        with self._lock:
            if self._released or type(self).is_quitting():
                return
            is_new = subscriber_id not in self._subscribers
            self._subscribers_managed = True
            self._subscribers[subscriber_id] = update_interval
            self._update_interval = self._effective_interval_locked()
            if not self.isRunning():
                self._stop_event.clear()
                self._wake_event.clear()
                self._force_poll = False
                self._restart_if_active = False
                self.start()
            else:
                if is_new:
                    self._force_poll = True
                    self._restart_if_active = True
                self._wake_event.set()

    def unsubscribe(self, subscriber_id: int) -> None:
        """Remove a subscriber and stop polling when none remain."""
        should_wait = False
        with self._lock:
            self._subscribers.pop(subscriber_id, None)
            if self._subscribers:
                self._update_interval = min(self._subscribers.values())
            else:
                should_wait = self._subscribers_managed and self.isRunning()
            self._wake_event.set()
        if should_wait and QThread.currentThread() is not self:
            self.wait(2000)

    def set_update_interval(self, update_interval: int) -> None:
        with self._lock:
            self._update_interval = update_interval
            self._wake_event.set()

    def _release_singleton(self) -> None:
        app_inst = QCoreApplication.instance()
        if app_inst is not None:
            with suppress(TypeError, RuntimeError):
                app_inst.aboutToQuit.disconnect(self._on_about_to_quit)
        with type(self)._class_lock:
            if type(self)._instance is self:
                type(self)._instance = None
            type(self)._retiring.discard(self)

    @pyqtSlot()
    def _on_about_to_quit(self) -> None:
        type(self)._quitting = True
        if not self.stop():
            if self.wait(2000):
                self._release_singleton()
            else:
                logging.warning("CpuWorker still running at quit after 2000ms; keeping tracked until exit.")

    @pyqtSlot()
    def _on_thread_finished(self) -> None:
        release = False
        with self._lock:
            if type(self).is_quitting():
                release = True
                self._released = True
            elif (
                self._restart_if_active
                and self._subscribers_managed
                and self._subscribers
                and not self._stop_event.is_set()
                and not self._released
                and not self.isRunning()
            ):
                self._restart_if_active = False
                self._stop_event.clear()
                self._wake_event.clear()
                self._force_poll = False
                self.start()
            elif self._stop_event.is_set():
                release = True
                self._released = True
        if release:
            self._release_singleton()
        else:
            with type(self)._class_lock:
                type(self)._retiring.discard(self)

    def _finish_stop(self, running: bool, timeout_ms: int = 2000) -> bool:
        stopped = self.wait(timeout_ms) if running else True
        if stopped:
            self._release_singleton()
        else:
            logging.warning("CpuWorker did not stop within %dms; keeping tracked until exit.", timeout_ms)
        return stopped

    def stop(self, timeout_ms: int = 2000) -> bool:
        """Signal the worker to stop and wait up to timeout_ms for it to exit."""
        cls = type(self)
        with cls._class_lock:
            with self._lock:
                self._stop_event.set()
                self._released = True
                self._wake_event.set()
                running = self.isRunning()
            if cls._instance is self:
                cls._instance = None
            if running:
                cls._retiring.add(self)
        return self._finish_stop(running, timeout_ms)

    def run(self) -> None:
        """Collect CPU data in a loop until stopped or all subscribers unsubscribe."""
        try:
            while True:
                with self._lock:
                    if self._stop_event.is_set():
                        return
                    if self._subscribers_managed and not self._subscribers:
                        self._restart_if_active = True
                        return
                    self._force_poll = False
                    self._restart_if_active = False
                    self._wake_event.clear()

                started = time.perf_counter()
                try:
                    data = CpuAPI.get_data()
                    with self._lock:
                        should_emit = not self._stop_event.is_set() and (
                            not self._subscribers_managed or bool(self._subscribers)
                        )
                    if should_emit:
                        self.last = data
                        self.data_ready.emit(data)
                except Exception as e:
                    logging.error("CPU worker error: %s", e)

                while True:
                    with self._lock:
                        if self._stop_event.is_set():
                            return
                        if self._subscribers_managed and not self._subscribers:
                            self._restart_if_active = True
                            return
                        if self._force_poll:
                            self._force_poll = False
                            break
                        interval_ms = self._effective_interval_locked()
                        elapsed_ms = (time.perf_counter() - started) * 1000.0
                        remaining_s = (interval_ms - elapsed_ms) / 1000.0
                        if remaining_s <= 0:
                            break
                        self._wake_event.clear()
                    self._wake_event.wait(remaining_s)
        finally:
            CpuAPI.cleanup()
