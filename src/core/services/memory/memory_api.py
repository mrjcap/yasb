"""Windows native API for memory statistics."""

import ctypes
import logging
import threading
import time
from contextlib import suppress
from ctypes import wintypes
from typing import ClassVar, NamedTuple

from PyQt6.QtCore import QCoreApplication, QObject, QThread, pyqtSignal, pyqtSlot

from core.utils.win32.bindings.kernel32 import kernel32
from core.utils.win32.bindings.ntdll import SystemMemoryListInformation, ntdll
from core.utils.win32.bindings.pdh import pdh
from core.utils.win32.bindings.psapi import psapi
from core.utils.win32.constants import PDH_FMT_DOUBLE
from core.utils.win32.structs import (
    MEMORYSTATUSEX,
    PDH_FMT_COUNTERVALUE_DOUBLE,
    PERFORMANCE_INFORMATION,
    SYSTEM_MEMORY_LIST_INFORMATION,
)


class VirtualMemory(NamedTuple):
    """Virtual memory statistics."""

    total: int
    available: int
    percent: float
    used: int
    free: int


class SwapMemory(NamedTuple):
    """Swap memory statistics."""

    total: int
    used: int
    free: int
    percent: float


class MemoryData(NamedTuple):
    """Combined memory data snapshot."""

    virtual: VirtualMemory
    swap: SwapMemory
    cached_bytes: int = 0


class MemoryAPI:
    """Windows native memory API using GlobalMemoryStatusEx and GetPerformanceInfo."""

    # Cached PDH query for swap percent (avoids open/close every call)
    _lock: ClassVar[threading.RLock] = threading.RLock()
    _swap_query: wintypes.HANDLE | None = None
    _swap_counter: wintypes.HANDLE | None = None
    _swap_init_failed: bool = False

    @classmethod
    def _init_swap_query(cls) -> bool:
        """Initialize and cache the PDH query for swap usage."""
        with cls._lock:
            if cls._swap_query is not None:
                return True
            if cls._swap_init_failed:
                return False

            query = wintypes.HANDLE()
            query_opened = False
            try:
                if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
                    cls._swap_init_failed = True
                    return False
                query_opened = True

                counter = wintypes.HANDLE()
                status = pdh.PdhAddEnglishCounterW(query, "\\Paging File(_Total)\\% Usage", 0, ctypes.byref(counter))
                if status != 0:
                    pdh.PdhCloseQuery(query)
                    cls._swap_init_failed = True
                    return False

                cls._swap_query = query
                cls._swap_counter = counter
                return True
            except Exception:
                if query_opened:
                    try:
                        pdh.PdhCloseQuery(query)
                    except Exception:
                        pass
                cls._swap_query = None
                cls._swap_counter = None
                cls._swap_init_failed = True
                return False

    @classmethod
    def cleanup(cls) -> None:
        """Release cached PDH swap query resources."""
        cls._cleanup_swap_query()

    @classmethod
    def _cleanup_swap_query(cls) -> None:
        """Release cached PDH swap query resources."""
        with cls._lock:
            if cls._swap_query is not None:
                try:
                    pdh.PdhCloseQuery(cls._swap_query)
                except Exception:
                    pass
            cls._swap_query = None
            cls._swap_counter = None

    @classmethod
    def _get_swap_percent(cls) -> float:
        """Get swap usage percentage using cached PDH counter."""
        with cls._lock:
            if not cls._init_swap_query():
                return 0.0
            try:
                if pdh.PdhCollectQueryData(cls._swap_query) != 0:
                    return 0.0

                counter_value = PDH_FMT_COUNTERVALUE_DOUBLE()
                status = pdh.PdhGetFormattedCounterValue(
                    cls._swap_counter, PDH_FMT_DOUBLE, None, ctypes.byref(counter_value)
                )
                if status == 0 and counter_value.CStatus == 0:
                    return counter_value.doubleValue
                return 0.0
            except Exception:
                return 0.0

    @classmethod
    def _get_cached_bytes(cls) -> int:
        """Get cached RAM bytes (standby + modified pages), matching Task Manager."""
        try:
            info = SYSTEM_MEMORY_LIST_INFORMATION()
            ret_len = wintypes.ULONG(0)
            status = ntdll.NtQuerySystemInformation(
                SystemMemoryListInformation, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(ret_len)
            )
            if status != 0:
                return cls._get_cached_bytes_fallback()
            perf = PERFORMANCE_INFORMATION()
            perf.cb = ctypes.sizeof(PERFORMANCE_INFORMATION)
            if not psapi.GetPerformanceInfo(ctypes.byref(perf), perf.cb):
                return 0
            standby_pages = sum(info.PageCountByPriority[i] for i in range(8))
            return (standby_pages + info.ModifiedPageCount) * perf.PageSize
        except Exception:
            return cls._get_cached_bytes_fallback()

    @classmethod
    def _get_cached_bytes_fallback(cls) -> int:
        """Fallback: SystemCache working set (less accurate than standby+modified)."""
        try:
            perf = PERFORMANCE_INFORMATION()
            perf.cb = ctypes.sizeof(PERFORMANCE_INFORMATION)
            if not psapi.GetPerformanceInfo(ctypes.byref(perf), perf.cb):
                return 0
            return perf.SystemCache * perf.PageSize
        except Exception:
            return 0

    @classmethod
    def virtual_memory(cls) -> VirtualMemory:
        """Get virtual (physical) memory statistics."""
        try:
            mem_status = MEMORYSTATUSEX()
            mem_status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if not kernel32.GlobalMemoryStatusEx(ctypes.byref(mem_status)):
                return VirtualMemory(total=0, available=0, percent=0.0, used=0, free=0)

            total = mem_status.ullTotalPhys
            available = mem_status.ullAvailPhys
            used = total - available
            percent = round((used / total) * 100, 1) if total > 0 else 0.0

            return VirtualMemory(
                total=total,
                available=available,
                percent=percent,
                used=used,
                free=available,
            )
        except Exception:
            return VirtualMemory(total=0, available=0, percent=0.0, used=0, free=0)

    @classmethod
    def swap_memory(cls) -> SwapMemory:
        """Get swap (page file) memory statistics."""
        try:
            perf = PERFORMANCE_INFORMATION()
            perf.cb = ctypes.sizeof(PERFORMANCE_INFORMATION)
            if not psapi.GetPerformanceInfo(ctypes.byref(perf), perf.cb):
                return SwapMemory(total=0, used=0, free=0, percent=0.0)

            page_size = perf.PageSize
            if page_size == 0:
                return SwapMemory(total=0, used=0, free=0, percent=0.0)

            total = max(0, (perf.CommitLimit - perf.PhysicalTotal) * page_size)

            if total > 0:
                percent_swap = cls._get_swap_percent()
                used = int(0.01 * percent_swap * total)
            else:
                percent_swap = 0.0
                used = 0

            free = max(0, total - used)
            percent = round(percent_swap, 1)

            return SwapMemory(
                total=total,
                used=used,
                free=free,
                percent=percent,
            )
        except Exception:
            return SwapMemory(total=0, used=0, free=0, percent=0.0)

    @classmethod
    def get_data(cls) -> MemoryData:
        """Collect all memory data in a single call."""
        return MemoryData(
            virtual=cls.virtual_memory(),
            swap=cls.swap_memory(),
            cached_bytes=cls._get_cached_bytes(),
        )


class MemoryWorker(QThread):
    """Background thread for non-blocking memory data collection."""

    _class_lock: ClassVar[threading.Lock] = threading.Lock()
    _instance: ClassVar[MemoryWorker | None] = None
    _quitting: ClassVar[bool] = False
    _retiring: ClassVar[set[MemoryWorker]] = set()
    data_ready = pyqtSignal(object)

    @classmethod
    def is_quitting(cls) -> bool:
        return cls._quitting or QCoreApplication.closingDown()

    @classmethod
    def get_instance(cls, update_interval: int) -> MemoryWorker | None:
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
        self.last: MemoryData | None = None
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
                logging.warning("MemoryWorker still running at quit after 2000ms; keeping tracked until exit.")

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
            logging.warning("MemoryWorker did not stop within %dms; keeping tracked until exit.", timeout_ms)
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
        """Collect memory data in a loop until stopped or all subscribers unsubscribe."""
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
                    data = MemoryAPI.get_data()
                    with self._lock:
                        should_emit = not self._stop_event.is_set() and (
                            not self._subscribers_managed or bool(self._subscribers)
                        )
                    if should_emit:
                        self.last = data
                        self.data_ready.emit(data)
                except Exception as e:
                    logging.error("Memory worker error: %s", e)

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
            MemoryAPI.cleanup()
