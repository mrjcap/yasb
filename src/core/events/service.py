import functools
import logging
from threading import RLock
from typing import Any

from PyQt6.QtCore import QCoreApplication, QObject, pyqtBoundSignal

from core.events.base import Event


def _is_signal_alive(signal: pyqtBoundSignal) -> bool:
    try:
        _ = signal == signal
        return True
    except RuntimeError:
        return False


@functools.lru_cache()
class EventService(QObject):
    """Singleton event bus. Must live on the Qt main thread when QCoreApplication is active."""

    def __init__(self) -> None:
        super().__init__()
        app = QCoreApplication.instance()
        app_thread = app.thread() if app is not None else None
        if app_thread is not None and self.thread() != app_thread:
            self.moveToThread(app_thread)
        self._registered_event_signals: dict[Event | str, list[pyqtBoundSignal]] = {}
        self._mutex = RLock()
        self._is_shutdown: bool = False

    def register_event(self, event_type: Event | str, event_signal: pyqtBoundSignal) -> None:
        with self._mutex:
            if self._is_shutdown:
                return
            signals = self._registered_event_signals.get(event_type)
            if not signals:
                self._registered_event_signals[event_type] = [event_signal]
                return
            kept: list[pyqtBoundSignal] = []
            already_registered = False
            for existing in signals:
                if existing is event_signal:
                    already_registered = True
                    kept.append(existing)
                    continue
                try:
                    if existing == event_signal:
                        already_registered = True
                except RuntimeError:
                    if not _is_signal_alive(existing):
                        continue
                kept.append(existing)
            if not already_registered:
                kept.append(event_signal)
            self._registered_event_signals[event_type] = kept

    def unregister_event(self, event_type: Event | str, event_signal: pyqtBoundSignal) -> None:
        """
        Remove a previously registered signal for an event type.
        Safe to call multiple times; ignores missing entries.
        """
        with self._mutex:
            signals = self._registered_event_signals.get(event_type)
            if not signals:
                return
            kept: list[pyqtBoundSignal] = []
            for existing in signals:
                if existing is event_signal:
                    continue
                try:
                    if existing == event_signal:
                        continue
                except RuntimeError:
                    if not _is_signal_alive(existing):
                        continue
                kept.append(existing)
            if kept:
                self._registered_event_signals[event_type] = kept
            else:
                self._registered_event_signals.pop(event_type, None)

    def emit_event(self, event_type: Event | str, *args: Any) -> None:
        with self._mutex:
            if self._is_shutdown:
                return
            snapshot = list(self._registered_event_signals.get(event_type, ()))

        for event_signal in snapshot:
            with self._mutex:
                if self._is_shutdown:
                    return
                current = self._registered_event_signals.get(event_type)
                if not current:
                    continue
                still_registered = False
                for existing in current:
                    if existing is event_signal:
                        still_registered = True
                        break
                    try:
                        if existing == event_signal:
                            still_registered = True
                            break
                    except RuntimeError:
                        continue
                if not still_registered:
                    continue
            try:
                event_signal.emit(*args)
            except Exception:
                logging.warning("Failed to emit signal %s. Removing link to %s.", event_signal, event_type)
                self.unregister_event(event_type, event_signal)

    def clear(self) -> None:
        with self._mutex:
            self._registered_event_signals.clear()

    def shutdown(self) -> None:
        """Suppress future emits and clear registry during application shutdown."""
        with self._mutex:
            if self._is_shutdown:
                return
            self._is_shutdown = True
            self._registered_event_signals.clear()
