"""
Windows Battery API
"""

import ctypes
import logging
import threading
import time
from contextlib import suppress
from ctypes import byref, c_long, c_void_p, create_string_buffer, sizeof, wstring_at
from ctypes.wintypes import DWORD, ULONG
from dataclasses import dataclass
from typing import ClassVar

from PyQt6.QtCore import QCoreApplication, QObject, QThread, pyqtSignal, pyqtSlot

from core.utils.win32.bindings.kernel32 import (
    CloseHandle,
    CreateFile,
    DeviceIoControl,
    GetSystemPowerStatus,
    kernel32,  # noqa: F401  # pyright: ignore[reportUnusedImport] - kept for tests monkeypatching battery_api.kernel32
)
from core.utils.win32.bindings.setupapi import (
    SetupDiDestroyDeviceInfoList,
    SetupDiEnumDeviceInterfaces,
    SetupDiGetClassDevs,
    SetupDiGetDeviceInterfaceDetail,
)
from core.utils.win32.constants import (
    AC_LINE_ONLINE,
    BATTERY_CHARGING,
    BATTERY_FLAG_CHARGING,
    BATTERY_FLAG_NO_BATTERY,
    BATTERY_INFO_LEVEL_INFORMATION,
    BATTERY_INFO_LEVEL_TEMPERATURE,
    BATTERY_LIFE_UNKNOWN,
    BATTERY_PERCENTAGE_UNKNOWN,
    BATTERY_UNKNOWN_CAPACITY,
    BATTERY_UNKNOWN_RATE,
    BATTERY_UNKNOWN_VOLTAGE,
    DIGCF_DEVICEINTERFACE,
    DIGCF_PRESENT,
    FILE_ATTRIBUTE_NORMAL,
    FILE_SHARE_READ,
    FILE_SHARE_WRITE,
    GENERIC_READ,
    GENERIC_WRITE,
    GUID_DEVCLASS_BATTERY,
    INVALID_HANDLE_VALUE,
    IOCTL_BATTERY_QUERY_INFORMATION,
    IOCTL_BATTERY_QUERY_STATUS,
    IOCTL_BATTERY_QUERY_TAG,
    OPEN_EXISTING,
)
from core.utils.win32.structs import (
    BATTERY_INFORMATION,
    BATTERY_QUERY_INFORMATION,
    BATTERY_STATUS,
    BATTERY_WAIT_STATUS,
    GUID,
    SP_DEVICE_INTERFACE_DATA,
    SP_DEVICE_INTERFACE_DETAIL_DATA_W,
    SYSTEM_POWER_STATUS,
)

# BatteryData.time_remaining when there is no estimate in seconds
POWER_TIME_UNKNOWN = -1
POWER_TIME_UNLIMITED = -2


@dataclass
class BatteryExtendedInfo:
    """Extended battery information from IOCTL queries."""

    rate: float | None = None
    voltage: float | None = None
    capacity: int | None = None
    full_capacity: int | None = None
    designed_capacity: int | None = None
    temperature: float | None = None
    cycle_count: int | None = None
    chemistry: str | None = None
    is_charging: bool | None = None


@dataclass
class BatteryData:
    """Complete battery information."""

    percent: int
    is_charging: bool
    power_plugged: bool
    time_remaining: int
    rate: float | None
    voltage: float | None
    capacity: int | None
    full_capacity: int | None
    designed_capacity: int | None
    temperature: float | None
    cycle_count: int | None
    chemistry: str | None
    health_percent: float | None


class BatteryAPI:
    """
    Singleton class to access battery information
    """

    _instance_lock: ClassVar[threading.RLock] = threading.RLock()
    _instance: BatteryAPI | None = None
    _initialized: bool = False

    def __new__(cls) -> BatteryAPI:
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
            return cls._instance

    def __init__(self):
        with type(self)._instance_lock:
            if BatteryAPI._initialized:
                return

            self._battery_guid = GUID()
            self._battery_guid.Data1 = GUID_DEVCLASS_BATTERY[0]
            self._battery_guid.Data2 = GUID_DEVCLASS_BATTERY[1]
            self._battery_guid.Data3 = GUID_DEVCLASS_BATTERY[2]
            for i, b in enumerate(GUID_DEVCLASS_BATTERY[3]):
                self._battery_guid.Data4[i] = b

            self._path_lock = threading.Lock()
            self._device_path: str | None = None
            self._last_error_logged: bool = False
            BatteryAPI._initialized = True

    @classmethod
    def instance(cls) -> BatteryAPI:
        """Get the singleton instance."""
        with cls._instance_lock:
            if cls._instance is None or not cls._initialized:
                cls._instance = cls()
            return cls._instance

    def _invalidate_device_path(self, device_path: str) -> None:
        with self._path_lock:
            if self._device_path == device_path:
                self._device_path = None

    def _get_battery_device_path(self) -> str | None:
        """Get the device path for the first battery."""
        with self._path_lock:
            if self._device_path:
                return self._device_path

        h_dev_info = SetupDiGetClassDevs(byref(self._battery_guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)

        if h_dev_info == INVALID_HANDLE_VALUE:
            return None

        try:
            interface_data = SP_DEVICE_INTERFACE_DATA()
            interface_data.cbSize = sizeof(SP_DEVICE_INTERFACE_DATA)

            if not SetupDiEnumDeviceInterfaces(h_dev_info, None, byref(self._battery_guid), 0, byref(interface_data)):
                return None

            required_size = DWORD(0)
            SetupDiGetDeviceInterfaceDetail(h_dev_info, byref(interface_data), None, 0, byref(required_size), None)

            if required_size.value == 0:
                return None

            buffer_size = required_size.value
            buffer = create_string_buffer(buffer_size)

            detail_data = ctypes.cast(buffer, ctypes.POINTER(SP_DEVICE_INTERFACE_DETAIL_DATA_W))
            detail_data.contents.cbSize = 8 if sizeof(c_void_p) == 8 else 6

            if not SetupDiGetDeviceInterfaceDetail(h_dev_info, byref(interface_data), buffer, buffer_size, None, None):
                return None

            path_offset = 4
            device_path = wstring_at(ctypes.addressof(buffer) + path_offset)
            with self._path_lock:
                self._device_path = device_path
            return device_path

        finally:
            SetupDiDestroyDeviceInfoList(h_dev_info)

    def _get_basic_status(self) -> tuple[int, bool, bool, int] | None:
        """Get basic battery status from GetSystemPowerStatus."""
        status = SYSTEM_POWER_STATUS()
        if not GetSystemPowerStatus(byref(status)):
            return None

        if (status.BatteryFlag & BATTERY_FLAG_NO_BATTERY) or status.BatteryLifePercent == BATTERY_PERCENTAGE_UNKNOWN:
            return None

        percent = int(status.BatteryLifePercent)
        power_plugged = status.ACLineStatus == AC_LINE_ONLINE
        is_charging = bool(status.BatteryFlag & BATTERY_FLAG_CHARGING)

        if status.BatteryLifeTime == BATTERY_LIFE_UNKNOWN:
            time_remaining = POWER_TIME_UNLIMITED if power_plugged else POWER_TIME_UNKNOWN
        else:
            time_remaining = int(status.BatteryLifeTime)

        return percent, is_charging, power_plugged, time_remaining

    def _get_extended_info(self, device_path: str) -> BatteryExtendedInfo:
        """Get extended battery info via IOCTL."""
        result = BatteryExtendedInfo()

        h_battery = CreateFile(
            device_path,
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            None,
        )

        if h_battery == INVALID_HANDLE_VALUE:
            self._invalidate_device_path(device_path)
            return result

        try:
            bytes_returned = DWORD(0)
            wait_timeout = ULONG(0)
            battery_tag = ULONG(0)

            if not DeviceIoControl(
                h_battery,
                IOCTL_BATTERY_QUERY_TAG,
                byref(wait_timeout),
                sizeof(wait_timeout),
                byref(battery_tag),
                sizeof(battery_tag),
                byref(bytes_returned),
                None,
            ):
                self._invalidate_device_path(device_path)
                return result

            if battery_tag.value == 0:
                self._invalidate_device_path(device_path)
                return result

            query_info = BATTERY_QUERY_INFORMATION()
            query_info.BatteryTag = battery_tag.value
            query_info.InformationLevel = BATTERY_INFO_LEVEL_INFORMATION
            query_info.AtRate = 0

            battery_info = BATTERY_INFORMATION()
            if DeviceIoControl(
                h_battery,
                IOCTL_BATTERY_QUERY_INFORMATION,
                byref(query_info),
                sizeof(query_info),
                byref(battery_info),
                sizeof(battery_info),
                byref(bytes_returned),
                None,
            ):
                if battery_info.DesignedCapacity != BATTERY_UNKNOWN_CAPACITY:
                    result.designed_capacity = battery_info.DesignedCapacity
                if battery_info.FullChargedCapacity != BATTERY_UNKNOWN_CAPACITY:
                    result.full_capacity = battery_info.FullChargedCapacity
                if battery_info.CycleCount > 0:
                    result.cycle_count = battery_info.CycleCount

                chemistry = battery_info.Chemistry.decode("ascii", errors="ignore").strip("\x00")
                if chemistry:
                    result.chemistry = chemistry

            # Query battery status (rate, voltage, current capacity)
            wait_status = BATTERY_WAIT_STATUS()
            wait_status.BatteryTag = battery_tag.value
            wait_status.Timeout = 0
            wait_status.PowerState = 0
            wait_status.LowCapacity = 0
            wait_status.HighCapacity = 0xFFFFFFFF

            battery_status = BATTERY_STATUS()
            if DeviceIoControl(
                h_battery,
                IOCTL_BATTERY_QUERY_STATUS,
                byref(wait_status),
                sizeof(wait_status),
                byref(battery_status),
                sizeof(battery_status),
                byref(bytes_returned),
                None,
            ):
                result.is_charging = bool(battery_status.PowerState & BATTERY_CHARGING)

                if (battery_status.Rate & 0xFFFFFFFF) != BATTERY_UNKNOWN_RATE:
                    rate_mw = c_long(battery_status.Rate).value
                    result.rate = rate_mw / 1000.0  # mW to W

                if battery_status.Voltage != BATTERY_UNKNOWN_VOLTAGE:
                    result.voltage = battery_status.Voltage / 1000.0  # mV to V

                if battery_status.Capacity != BATTERY_UNKNOWN_CAPACITY:
                    result.capacity = battery_status.Capacity

            # Query temperature if supported
            query_info.InformationLevel = BATTERY_INFO_LEVEL_TEMPERATURE
            temperature = ULONG(0)
            if DeviceIoControl(
                h_battery,
                IOCTL_BATTERY_QUERY_INFORMATION,
                byref(query_info),
                sizeof(query_info),
                byref(temperature),
                sizeof(temperature),
                byref(bytes_returned),
                None,
            ):
                if temperature.value > 0:
                    # Temperature is in tenths of Kelvin
                    kelvin = temperature.value / 10.0
                    celsius = kelvin - 273.15
                    if -40 <= celsius <= 100:  # Sanity check
                        result.temperature = round(celsius, 1)

        except Exception as e:
            if not self._last_error_logged:
                logging.warning("Error getting extended battery info: %s", e)
                self._last_error_logged = True
        finally:
            CloseHandle(h_battery)

        return result

    def get_status(self) -> BatteryData | None:
        """
        Get comprehensive battery status.

        Returns:
            BatteryData with all available information, or None if no battery.
        """
        basic = self._get_basic_status()
        if basic is None:
            return None

        percent, is_charging, power_plugged, time_remaining = basic

        device_path = self._get_battery_device_path()
        if device_path:
            extended = self._get_extended_info(device_path)
        else:
            extended = BatteryExtendedInfo()

        if extended.is_charging is not None:
            is_charging = extended.is_charging

        health_percent = None
        if extended.full_capacity and extended.designed_capacity:
            if extended.designed_capacity > 0:
                health_percent = round((extended.full_capacity / extended.designed_capacity) * 100, 1)

        return BatteryData(
            percent=percent,
            is_charging=is_charging,
            power_plugged=power_plugged,
            time_remaining=time_remaining,
            rate=extended.rate,
            voltage=extended.voltage,
            capacity=extended.capacity,
            full_capacity=extended.full_capacity,
            designed_capacity=extended.designed_capacity,
            temperature=extended.temperature,
            cycle_count=extended.cycle_count,
            chemistry=extended.chemistry,
            health_percent=health_percent,
        )

    def is_available(self) -> bool:
        """Check if a battery is present in the system."""
        status = SYSTEM_POWER_STATUS()
        if not GetSystemPowerStatus(byref(status)):
            return False
        return not (
            (status.BatteryFlag & BATTERY_FLAG_NO_BATTERY) or status.BatteryLifePercent == BATTERY_PERCENTAGE_UNKNOWN
        )


class BatteryWorker(QThread):
    """Background thread for non-blocking battery status polling."""

    _class_lock: ClassVar[threading.Lock] = threading.Lock()
    _instance: ClassVar[BatteryWorker | None] = None
    _quitting: ClassVar[bool] = False
    _retiring: ClassVar[set[BatteryWorker]] = set()
    data_ready = pyqtSignal(object)

    @classmethod
    def is_quitting(cls) -> bool:
        return cls._quitting or QCoreApplication.closingDown()

    @classmethod
    def get_instance(cls, update_interval: int) -> BatteryWorker | None:
        """Get or create the singleton worker instance."""
        with cls._class_lock:
            if cls.is_quitting():
                return None
            if cls._instance is None:
                cls._instance = cls(update_interval)
            return cls._instance

    def __init__(self, update_interval: int, parent: QObject | None = None):
        super().__init__(parent)
        self._lock = threading.Lock()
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
                logging.warning("BatteryWorker still running at quit after 2000ms; keeping tracked until exit.")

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
        stopped = self.wait(timeout_ms) if running else True
        if stopped:
            self._release_singleton()
        else:
            logging.warning("BatteryWorker did not stop within %dms; keeping tracked until exit.", timeout_ms)
        return stopped

    def run(self) -> None:
        """Poll battery status in a loop until stopped or all subscribers unsubscribe."""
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
                data = BatteryAPI.instance().get_status()
                with self._lock:
                    should_emit = not self._stop_event.is_set() and (
                        not self._subscribers_managed or bool(self._subscribers)
                    )
                if should_emit:
                    self.data_ready.emit(data)
            except Exception as e:
                logging.error("Battery worker error: %s", e)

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
