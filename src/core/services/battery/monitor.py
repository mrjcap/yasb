from datetime import timedelta
from typing import Any

import humanize
from PyQt6.QtCore import QCoreApplication, QMetaObject, QObject, QTimer, pyqtProperty, pyqtSignal, pyqtSlot

from core.services.battery.battery_api import (
    POWER_TIME_UNKNOWN,
    POWER_TIME_UNLIMITED,
    BatteryAPI,
    BatteryData,
    BatteryWorker,
)

MIN_INTERVAL_MS = 1000
MAX_INTERVAL_MS = 60000


def time_left(seconds: int) -> tuple[str, str]:
    """The time left as H:MM:SS and in words, or "" when there is no estimate."""
    if seconds < 0:
        return "", ""
    delta = timedelta(seconds=seconds)
    return str(delta), humanize.naturaldelta(delta)


def battery_info(data: BatteryData) -> dict[str, Any]:
    clock, natural = time_left(data.time_remaining)
    return {
        "percent": data.percent,
        "charging": data.is_charging,
        "pluggedIn": data.power_plugged,
        "timeRemaining": data.time_remaining,
        "timeUnlimited": data.time_remaining == POWER_TIME_UNLIMITED,
        "timeUnknown": data.time_remaining == POWER_TIME_UNKNOWN,
        "timeText": clock,
        "timeNatural": natural,
        # The extended values are null when the battery does not report them
        "rate": data.rate,
        "voltage": data.voltage,
        "capacity": data.capacity,
        "fullCapacity": data.full_capacity,
        "designedCapacity": data.designed_capacity,
        "temperature": data.temperature,
        "cycleCount": data.cycle_count,
        "health": data.health_percent,
        "chemistry": data.chemistry,
    }


EMPTY = battery_info(BatteryData(0, False, False, POWER_TIME_UNKNOWN, *([None] * 9)))


class BatteryMonitor(QObject):
    dataChanged = pyqtSignal()
    updateIntervalChanged = pyqtSignal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._update_interval = 5000
        self._available = False
        self._data = EMPTY
        self._worker: BatteryWorker | None = None
        self._leave: QMetaObject.Connection | None = None
        self._quitting = False

        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._on_about_to_quit)

        # QML sets updateInterval after creating the object, so the worker is joined once that is done
        self._start_timer = QTimer(self)
        self._start_timer.setSingleShot(True)
        self._start_timer.setInterval(0)
        self._start_timer.timeout.connect(self._start)
        self._start_timer.start()

    @pyqtProperty(bool, notify=dataChanged)
    def available(self) -> bool:
        return self._available

    @pyqtProperty("QVariantMap", notify=dataChanged)
    def data(self) -> dict[str, Any]:
        return self._data

    def _get_update_interval(self) -> int:
        return self._update_interval

    def _set_update_interval(self, value: int) -> None:
        value = max(MIN_INTERVAL_MS, min(value, MAX_INTERVAL_MS))
        if value == self._update_interval:
            return
        self._update_interval = value
        self.updateIntervalChanged.emit()
        if self._worker is not None:
            if hasattr(self._worker, "subscribe"):
                self._worker.subscribe(id(self), value)
            else:
                self._worker.set_update_interval(value)

    updateInterval = pyqtProperty(int, _get_update_interval, _set_update_interval, notify=updateIntervalChanged)

    @pyqtSlot()
    def _on_about_to_quit(self) -> None:
        self._quitting = True
        self._start_timer.stop()

    def _start(self) -> None:
        if self._quitting or BatteryWorker.is_quitting():
            return
        worker = BatteryWorker.get_instance(self._update_interval)
        if worker is None:
            return
        self._worker = worker
        worker.data_ready.connect(self._on_data)
        if hasattr(worker, "subscribe"):
            sub_id = id(self)
            worker.subscribe(sub_id, self._update_interval)
            if self._leave is None:
                self._leave = self.destroyed.connect(lambda: worker.unsubscribe(sub_id))
        else:
            worker.set_update_interval(self._update_interval)
            if not worker.isRunning():
                worker.start()

    def _apply_status(self, status: BatteryData | None) -> None:
        available = status is not None
        data = battery_info(status) if status is not None else EMPTY
        if available == self._available and data == self._data:
            return
        self._available = available
        self._data = data
        self.dataChanged.emit()

    @pyqtSlot(object)
    def _on_data(self, status: BatteryData | None) -> None:
        self._apply_status(status)

    @pyqtSlot()
    def refresh(self) -> None:
        self._apply_status(BatteryAPI.instance().get_status())
