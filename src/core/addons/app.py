"""The Addons window's entry point."""

import logging
import os
import sys
import time
from functools import partial
from typing import cast

from PyQt6 import sip
from PyQt6.QtCore import Q_ARG, QMetaObject, QObject, QProcess, Qt, QTimer, QUrl
from PyQt6.QtGui import QGuiApplication, QIcon, QWindow
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonType, qmlRegisterUncreatableType

from core.addons import operations
from core.addons.window import Addons
from core.app.log import init_logger
from core.app.single_instance import single_instance_lock
from core.utils.markdown import Markdown
from core.utils.system import app_data_path
from core.utils.win32.bindings.kernel32 import CloseHandle, OpenMutex
from core.utils.win32.bindings.user32 import AllowSetForegroundWindow
from core.utils.win32.constants import ASFW_ANY, SYNCHRONIZE
from core.utils.win32.dwm import enable_mica
from core.utils.win32.window_frame import extend_into_title_bar
from core.utils.win32.window_place import show_in_place
from env import set_defaults
from settings import APP_ICON, QML_IMPORT_PATH

PIPE_NAME = "yasb_addons"
LINK = "yasb-addons://"


def _linked_addon() -> str:
    link = next((arg for arg in sys.argv[1:] if arg.casefold().startswith(LINK)), "")
    return link[len(LINK) :].strip("/").casefold()


def _relaunch_args(addon_id: str) -> list[str] | None:
    normalized = addon_id.strip().casefold()
    if not operations.is_valid_addon_id(normalized):
        logging.warning("Ignoring invalid addon id for reopen: %r", addon_id)
        return None
    args = [f"{LINK}{normalized}", "--restart-wait"]
    if not getattr(sys, "frozen", False) and sys.argv:
        return [os.path.abspath(sys.argv[0]), *args]
    return args


def _start_reopen(reopening: str | None) -> bool:
    if reopening is None:
        return False
    args = _relaunch_args(reopening)
    if args is None:
        return False
    result = cast(object, QProcess.startDetached(sys.executable, args))
    if isinstance(result, tuple):
        items = cast(tuple[object, ...], result)
        started = bool(items[0]) if items else False
    else:
        started = bool(result)
    if not started:
        logging.warning("Failed to relaunch Addons window for %r", reopening)
    return started


def _mutex_held(name: str) -> bool:
    handle = OpenMutex(SYNCHRONIZE, False, name)
    if not handle:
        return False
    CloseHandle(handle)
    return True


def _send_to_open_window(timeout: float = 10.0) -> bool:
    if "--restart-wait" in sys.argv:
        return False
    deadline = time.monotonic() + timeout
    while True:
        try:
            with open(rf"\\.\pipe\{PIPE_NAME}", "wb") as pipe:
                AllowSetForegroundWindow(ASFW_ANY)
                pipe.write(_linked_addon().encode() + b"\n")
            return True
        except OSError:
            if not _mutex_held(PIPE_NAME) or time.monotonic() >= deadline:
                return False
            time.sleep(0.05)


class _LinkServer(QLocalServer):
    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._window: QWindow | None = None
        self._pending: list[str] = []
        self.newConnection.connect(self._accept)
        if not self.listen(PIPE_NAME):
            logging.warning("Could not listen for addon links: %s", self.errorString())

    def attach(self, window: QWindow) -> None:
        self._window = window
        self.setParent(window)
        for addon_id in self._pending:
            self._open(addon_id)
        self._pending.clear()

    def _accept(self) -> None:
        if socket := self.nextPendingConnection():
            socket.readyRead.connect(partial(self._read, socket))
            socket.disconnected.connect(socket.deleteLater)

    def _read(self, socket: QLocalSocket) -> None:
        addon_id = bytes(socket.readAll()).decode(errors="replace").strip()
        if self._window is None:
            self._pending.append(addon_id)
            return
        self._open(addon_id)

    def _open(self, addon_id: str) -> None:
        assert self._window is not None
        self._window.setWindowStates(self._window.windowStates() & ~Qt.WindowState.WindowMinimized)
        self._window.raise_()
        self._window.requestActivate()
        QMetaObject.invokeMethod(self._window, "openAddon", Q_ARG(str, addon_id))


def _main_with_reopen() -> tuple[int, str | None]:
    init_logger(path=str(app_data_path("addons/addons.log")), app="YASB Addons")
    set_defaults()
    app = QGuiApplication([*sys.argv, "-style", "FluentWinUI3"])
    app.setApplicationName("YASB Addons")
    app.setWindowIcon(QIcon(APP_ICON))
    # Start listening before QML loads so links arriving during startup are buffered and delivered
    link_server = _LinkServer(app)

    qmlRegisterUncreatableType(Addons, "Yasb", 1, 0, "Addons is created by the Addons window", "Addons")
    qmlRegisterSingletonType(Markdown, "Yasb", 1, 0, lambda _engine, _script_engine: Markdown(), "Markdown")

    addons = Addons()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    component = QQmlComponent(
        engine, QUrl.fromLocalFile(os.path.join(QML_IMPORT_PATH, "Yasb", "Addons", "AddonsWindow.qml"))
    )
    section = "installed" if "--installed" in sys.argv else "all"
    window = component.createWithInitialProperties(
        {
            "addons": addons,
            "startSection": section,
            "startAddon": _linked_addon(),
            "iconSource": QUrl.fromLocalFile(APP_ICON),
        }
    )
    if not isinstance(window, QWindow):
        logging.error("Could not open the Addons window: %s", [error.toString() for error in component.errors()])
        link_server.close()
        return 1, None
    addons.setParent(window)
    window.setProperty("mica", enable_mica(int(window.winId())))
    extend_into_title_bar(window)
    show_in_place(window, "Addons")
    link_server.attach(window)
    QTimer.singleShot(0, addons.refresh)
    result = app.exec()
    link_server.close()
    addons.wait()
    reopening = addons.reopening
    # Deleted before Python shuts down
    sip.delete(window)
    sip.delete(engine)
    return result, reopening


def main() -> int:
    result, reopening = _main_with_reopen()
    _start_reopen(reopening)
    return result


if __name__ == "__main__":
    if _send_to_open_window():
        sys.exit(0)
    waited_for_mutex = _mutex_held(PIPE_NAME)
    reopening: str | None = None
    try:
        with single_instance_lock(PIPE_NAME):
            result, reopening = _main_with_reopen()
    except SystemExit as exc:
        if exc.code != 0 and not waited_for_mutex and _send_to_open_window():
            sys.exit(0)
        raise
    # single_instance_lock retains the mutex until OS process exit; --restart-wait polls until this process exits.
    _start_reopen(reopening)
    sys.exit(result)
