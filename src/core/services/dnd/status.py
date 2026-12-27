from contextlib import suppress

from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QObject, QTimer, pyqtSignal, pyqtSlot

from core.events.service import EventService
from core.services.dnd.dnd_api import DndService
from core.utils.qml import qml_property

# What each mode turns to on a cycle
NEXT_MODE = {"disabled": "priority", "priority": "alarms", "alarms": "disabled"}


class _DndRelay(QObject):
    """Outlives DoNotDisturb via deleteLater() so background WNF emits never hit a dying QObject."""

    status_event = pyqtSignal(str)


# Kept alive until destroyed, so the event is always unregistered
_instances: set[DoNotDisturb] = set()
_relays: set[_DndRelay] = set()


class DoNotDisturb(QObject):
    """Windows' do not disturb: "disabled", "priority" or "alarms", and "unknown" where Windows has none."""

    statusChanged = pyqtSignal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._status = "unknown"
        relay = _DndRelay()
        relays = _relays
        relays.add(relay)
        relay.destroyed.connect(lambda *_: relays.discard(relay))
        relay.status_event.connect(self._on_status)

        events = EventService()
        signal = relay.status_event
        events.register_event("dnd_status_changed", signal)
        instances = _instances
        instances.add(self)

        unregistered = False

        def unregister(*_: object, disconnect_slots: bool = False) -> None:
            nonlocal unregistered
            if unregistered:
                return
            unregistered = True
            instances.discard(self)
            events.unregister_event("dnd_status_changed", signal)
            if disconnect_slots and not sip.isdeleted(relay) and not sip.isdeleted(self):
                with suppress(TypeError, RuntimeError):
                    signal.disconnect(self._on_status)
            if QCoreApplication.instance() is not None and not sip.isdeleted(relay):
                relay.deleteLater()

        self._unregister = unregister
        self.destroyed.connect(unregister)
        DndService.initialize_wnf_listener()
        # Reading do not disturb asks another process, so it waits until the bar is up
        self._read_timer = QTimer(self)
        self._read_timer.setSingleShot(True)
        self._read_timer.setInterval(0)
        self._read_timer.timeout.connect(self._read_status)
        self._read_timer.start()

    def cleanup(self) -> None:
        """Unregister from EventService cleanly before C++ teardown."""
        if not sip.isdeleted(self) and not sip.isdeleted(self._read_timer):
            self._read_timer.stop()
        self._unregister(disconnect_slots=True)

    @qml_property(str, notify=statusChanged)
    def status(self) -> str:
        return self._status

    @qml_property(bool, notify=statusChanged)
    def available(self) -> bool:
        return self._status != "unknown"

    @qml_property(bool, notify=statusChanged)
    def active(self) -> bool:
        return self._status in ("priority", "alarms")

    def _read_status(self) -> None:
        if sip.isdeleted(self):
            return
        self._on_status(DndService.get_status())

    def _on_status(self, status: str) -> None:
        if sip.isdeleted(self):
            return
        if status != self._status:
            self._status = status
            self.statusChanged.emit()

    @pyqtSlot(str)
    def setStatus(self, mode: str) -> None:
        if not self.available or mode not in DndService.MODES:
            return
        if DndService.set_status(mode) is not False:
            self._on_status(mode)

    # Off turns to mode, priority or alarms; on turns off
    @pyqtSlot(str)
    def toggle(self, mode: str) -> None:
        self.setStatus(mode if self._status == "disabled" else "disabled")

    @pyqtSlot()
    def cycle(self) -> None:
        if self.available:
            self.setStatus(NEXT_MODE[self._status])
