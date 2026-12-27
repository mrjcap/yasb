import logging
import os
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, QObject, Qt, QUrl
from PyQt6.QtGui import QWindow
from PyQt6.QtQml import QQmlComponent, QQmlEngine

from core.utils.win32.dwm import enable_mica
from settings import QML_IMPORT_PATH

_windows: dict[str, QWindow] = {}
_closes_on_quit = False


def _delete_unparented_properties(properties: Mapping[str | None, Any]) -> None:
    for value in properties.values():
        if isinstance(value, QObject) and not sip.isdeleted(value) and value.parent() is None:
            value.deleteLater()


def show_window(
    engine: QQmlEngine, type_name: str, properties: dict[str | None, Any], module: str = "Common"
) -> QWindow | None:
    """Shows the window type from the Yasb module (Yasb.Common unless named), or brings it forward when it's
    already open.

    The window owns the objects in properties that have no parent.
    """
    global _closes_on_quit
    existing = _windows.get(type_name)
    if existing is not None:
        if sip.isdeleted(existing):
            _windows.pop(type_name, None)
        else:
            _delete_unparented_properties(properties)
            if existing.windowStates() & Qt.WindowState.WindowMinimized:
                existing.showNormal()
            elif not existing.isVisible():
                existing.show()
            existing.raise_()
            existing.requestActivate()
            return existing
    app = QCoreApplication.instance()
    if app is not None and not _closes_on_quit:
        app.aboutToQuit.connect(close_windows)
        _closes_on_quit = True
    # Not loadFromModule: PyQt keeps the GIL while it waits for Qt's loader thread, which can log through Python
    component = QQmlComponent(
        engine, QUrl.fromLocalFile(os.path.join(QML_IMPORT_PATH, "Yasb", module, f"{type_name}.qml"))
    )
    created = None if component.isError() else component.createWithInitialProperties(properties)
    if component.isError() or not isinstance(created, QWindow):
        logging.error("Could not show %s: %s", type_name, [error.toString() for error in component.errors()])
        if isinstance(created, QObject) and not sip.isdeleted(created):
            created.deleteLater()
        _delete_unparented_properties(properties)
        return None
    window = created
    for value in properties.values():
        if isinstance(value, QObject) and not sip.isdeleted(value) and value.parent() is None:
            value.setParent(window)

    try:
        window.setProperty("mica", enable_mica(int(window.winId())))
        window.show()
    except Exception:
        if not sip.isdeleted(window):
            with suppress(RuntimeError):
                window.close()
            window.deleteLater()
        raise

    if sip.isdeleted(window):
        return None

    def evict(*_: Any) -> None:
        if _windows.get(type_name) is window:
            del _windows[type_name]

    def closed(visible: bool) -> None:
        if not visible and _windows.get(type_name) is window:
            del _windows[type_name]
            if not sip.isdeleted(window):
                window.deleteLater()

    _windows[type_name] = window
    window.visibleChanged.connect(closed)
    window.destroyed.connect(evict)
    window.requestActivate()
    return window


def close_windows() -> None:
    """Closes every window while its engine still exists, which main deletes after the app quits."""
    windows = list(_windows.values())
    _windows.clear()
    for window in windows:
        if sip.isdeleted(window):
            continue
        with suppress(RuntimeError):
            window.close()
        if not sip.isdeleted(window):
            window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
