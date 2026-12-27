from typing import Any

from PyQt6.QtCore import QCoreApplication, QMetaObject, QObject, QTimer, pyqtProperty, pyqtSignal, pyqtSlot

from core.services.cpu.cpu_api import CpuData, CpuFreq, CpuWorker
from core.utils.qml import qml_property

MIN_INTERVAL_MS = 1000
MAX_INTERVAL_MS = 60000


def cpu_info(data: CpuData) -> dict[str, Any]:
    return {
        "cores": {"physical": data.cores_physical, "total": data.cores_logical},
        "freq": {"current": data.freq.current, "min": data.freq.min, "max": data.freq.max},
        "percent": {"total": data.percent, "core": list(data.percent_per_core)},
    }


class CpuMonitor(QObject):
    dataChanged = pyqtSignal()
    updateIntervalChanged = pyqtSignal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._update_interval = MIN_INTERVAL_MS
        self._data = cpu_info(CpuData(CpuFreq(0, 0, 0), 0, [0], 1, 1))
        self._worker: CpuWorker | None = None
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

    @qml_property("QVariantMap", notify=dataChanged)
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
        if self._quitting or CpuWorker.is_quitting():
            return
        worker = CpuWorker.get_instance(self._update_interval)
        if worker is None:
            return
        self._worker = worker
        worker.data_ready.connect(self._on_data)
        if (last := worker.last) is not None:
            self._on_data(last)
        if hasattr(worker, "subscribe"):
            sub_id = id(self)
            worker.subscribe(sub_id, self._update_interval)
            if self._leave is None:

                def _leave() -> None:
                    worker.unsubscribe(sub_id)
                    worker.release_user()

                self._leave = self.destroyed.connect(_leave)
        else:
            worker.set_update_interval(self._update_interval)
            if not worker.isRunning():
                worker.start()
            if self._leave is None:
                self._leave = self.destroyed.connect(lambda: worker.release())

    @pyqtSlot(object)
    def _on_data(self, data: CpuData) -> None:
        self._data = cpu_info(data)
        self.dataChanged.emit()
