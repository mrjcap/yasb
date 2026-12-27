"""Work that runs off the GUI thread and answers on it."""

import logging
import threading
from collections.abc import Callable

from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QObject, Qt, QThread, pyqtSignal, pyqtSlot


class WorkerSignals(QObject):
    finished = pyqtSignal(object, str)

    def __init__(self, done: Callable[[object, str], None] | None = None) -> None:
        super().__init__()
        self._done = done
        if done is not None:
            self.finished.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    @pyqtSlot(object, str)
    def _deliver(self, result: object, error: str) -> None:
        cb = self._done
        self._done = None
        with _running_lock:
            _running.discard(self)
        if not sip.isdeleted(self):
            self.deleteLater()
        if cb is not None:
            cb(result, error)


# Kept until their answer reaches the GUI thread, or it would be lost with them
_running: set[WorkerSignals] = set()
_running_lock = threading.Lock()


def run_in_worker(work: Callable[[], object], done: Callable[[object, str], None], failure: str) -> None:
    """Runs work on its own thread and gives done its result, or what went wrong, on the GUI thread."""

    signals = WorkerSignals(done)
    app = QCoreApplication.instance()
    if app is not None and QThread.currentThread() != app.thread():
        signals.moveToThread(app.thread())
    with _running_lock:
        _running.add(signals)

    def run() -> None:
        try:
            result, error = work(), ""
        except RuntimeError as problem:
            result, error = None, str(problem)
        except Exception:
            logging.exception(failure)
            result, error = None, failure
        try:
            signals.finished.emit(result, error)
        except RuntimeError:
            # YASB is exiting, and the signals are gone with it
            signals._done = None  # pyright: ignore[reportPrivateUsage]
            with _running_lock:
                _running.discard(signals)

    try:
        threading.Thread(target=run, daemon=True).start()
    except BaseException:
        signals._done = None  # pyright: ignore[reportPrivateUsage]
        with _running_lock:
            _running.discard(signals)
        if not sip.isdeleted(signals):
            signals.deleteLater()
        raise
