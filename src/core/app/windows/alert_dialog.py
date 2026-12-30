import contextlib
import logging
import os
import sys
import threading
from collections.abc import Callable

from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, QObject, Qt, QThread, QUrl, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QWindow
from PyQt6.QtQml import QQmlComponent, QQmlEngine
from PyQt6.QtQuick import QQuickWindow

from core.utils.win32.bindings.user32 import user32
from core.utils.win32.constants import MB_ICONERROR
from settings import QML_IMPORT_PATH

# Each alert has an engine of its own, so it shows even when the bars' QML fails to load or no bar exists yet
_alerts: dict[QWindow, QQmlEngine] = {}
_on_closed_callbacks: dict[QWindow, Callable[[], None]] = {}
# Engines waiting for their deferred delete, kept so Python doesn't delete them first
_closing: set[QQmlEngine] = set()
_lock = threading.Lock()
_generation: int = 0
_closes_on_quit = False
_dispatcher: _AlertDispatcher | None = None


class _AlertDispatcher(QObject):
    """Marshals alert creation from any thread onto the Qt application thread."""

    _requested = pyqtSignal(object)

    def __init__(self) -> None:
        super().__init__()
        self._requested.connect(self._dispatch, Qt.ConnectionType.QueuedConnection)

    @pyqtSlot(object)
    def _dispatch(self, request: object) -> None:
        if callable(request):
            request()

    @pyqtSlot()
    def _on_about_to_quit(self) -> None:
        close_alerts()


def _is_shutting_down(app: QCoreApplication) -> bool:
    controller = sys.modules.get("core.app.controller")
    return app.closingDown() or bool(getattr(controller, "_shutting_down", False))


def _get_dispatcher(app: QCoreApplication) -> _AlertDispatcher:
    global _dispatcher, _closes_on_quit
    with _lock:
        if _dispatcher is None or sip.isdeleted(_dispatcher) or _dispatcher.thread() is not app.thread():
            dispatcher = _AlertDispatcher()
            if QThread.currentThread() != app.thread():
                dispatcher.moveToThread(app.thread())
            app.aboutToQuit.connect(dispatcher._on_about_to_quit)  # pyright: ignore[reportPrivateUsage]
            _dispatcher = dispatcher
            _closes_on_quit = True
        elif not _closes_on_quit:
            app.aboutToQuit.connect(_dispatcher._on_about_to_quit)  # pyright: ignore[reportPrivateUsage]
            _closes_on_quit = True
        return _dispatcher


def _dispose_engine(engine: QQmlEngine) -> None:
    if sip.isdeleted(engine):
        return
    _closing.add(engine)
    engine.destroyed.connect(lambda: _closing.discard(engine))
    engine.deleteLater()


def show_alert(title: str, message: str, details: str = "", on_closed: Callable[[], None] | None = None) -> None:
    app = QCoreApplication.instance()
    if app is None:
        logging.error("Could not show the alert %r, the application is not running", title)
        if on_closed is not None:
            on_closed()
        return

    shutting_down = False
    generation = 0
    with _lock:
        if _is_shutting_down(app):
            shutting_down = True
        else:
            generation = _generation

    if shutting_down:
        if on_closed is not None:
            on_closed()
        return

    dispatcher = _get_dispatcher(app)
    try:
        dispatcher._requested.emit(lambda: _show(app, title, message, details, on_closed, generation))  # pyright: ignore[reportPrivateUsage]
    except RuntimeError:
        if on_closed is not None:
            on_closed()


def _show(
    app: QCoreApplication,
    title: str,
    message: str,
    details: str,
    on_closed: Callable[[], None] | None,
    generation: int | None = None,
) -> None:
    notified = False

    def notify_closed() -> None:
        nonlocal notified
        if not notified:
            notified = True
            if on_closed is not None:
                on_closed()

    stale_or_closing = False
    with _lock:
        if _is_shutting_down(app) or (generation is not None and generation != _generation):
            stale_or_closing = True
    if stale_or_closing:
        notify_closed()
        return

    # A newer alert about the same thing replaces the open one, e.g. while a file is saved again and again
    for open_dialog in list(_alerts):
        if sip.isdeleted(open_dialog):
            stale_engine = _alerts.pop(open_dialog, None)
            stale_notify = _on_closed_callbacks.pop(open_dialog, None)
            if stale_engine is not None:
                _dispose_engine(stale_engine)
            if stale_notify is not None:
                stale_notify()
            continue
        if open_dialog.property("heading") == title:
            with contextlib.suppress(RuntimeError):
                open_dialog.close()

    engine = QQmlEngine()
    dialog: QObject | None = None
    try:
        # Not loadFromModule: PyQt keeps the GIL while it waits for Qt's loader thread, which can log through Python
        component = QQmlComponent(
            engine, QUrl.fromLocalFile(os.path.join(QML_IMPORT_PATH, "Yasb", "Common", "AlertDialog.qml"))
        )
        dialog = component.createWithInitialProperties({"heading": title, "message": message, "details": details})
        if not isinstance(dialog, QWindow):
            logging.error("Could not show the alert %r: %s", title, [error.toString() for error in component.errors()])
            if dialog is not None and not sip.isdeleted(dialog):
                dialog.deleteLater()
            _dispose_engine(engine)
            notify_closed()
            return

        window = dialog

        def _cleanup_window(close_window: bool = False) -> None:
            if window not in _alerts:
                return
            del _alerts[window]
            _on_closed_callbacks.pop(window, None)
            with contextlib.suppress(TypeError, RuntimeError):
                window.visibleChanged.disconnect(closed)
            if isinstance(window, QQuickWindow):
                with contextlib.suppress(TypeError, RuntimeError):
                    window.sceneGraphError.disconnect(on_scene_graph_error)
            if close_window and not sip.isdeleted(window):
                with contextlib.suppress(RuntimeError):
                    window.close()
            if not sip.isdeleted(window):
                window.deleteLater()
            _dispose_engine(engine)
            notify_closed()

        def closed(visible: bool) -> None:
            if visible or window not in _alerts:
                return
            _cleanup_window(close_window=False)

        def on_scene_graph_error(error: QQuickWindow.SceneGraphError, err_message: str) -> None:
            if window not in _alerts:
                return
            logging.error(
                "Alert dialog %r scene graph error (%s): %s (alert message: %s)",
                title,
                error.name,
                err_message,
                message,
            )
            _cleanup_window(close_window=True)

        _alerts[window] = engine
        _on_closed_callbacks[window] = notify_closed
        window.visibleChanged.connect(closed)
        if isinstance(window, QQuickWindow):
            window.sceneGraphError.connect(on_scene_graph_error)
        window.show()
        window.requestActivate()
        user32.MessageBeep(MB_ICONERROR)
    except Exception:
        logging.exception("Could not show the alert %r", title)
        if isinstance(dialog, QWindow):
            _alerts.pop(dialog, None)
            _on_closed_callbacks.pop(dialog, None)
        if dialog is not None and not sip.isdeleted(dialog):
            dialog.deleteLater()
        _dispose_engine(engine)
        notify_closed()


def close_alerts() -> None:
    """Closes every alert and deletes its engine now, which has to happen while Python still runs."""
    global _generation
    with _lock:
        _generation += 1
    for dialog, engine in list(_alerts.items()):
        if not sip.isdeleted(dialog):
            with contextlib.suppress(RuntimeError):
                dialog.close()
        if dialog in _alerts:
            _alerts.pop(dialog, None)
            notify = _on_closed_callbacks.pop(dialog, None)
            if not sip.isdeleted(dialog):
                dialog.deleteLater()
            _dispose_engine(engine)
            if notify is not None:
                notify()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
