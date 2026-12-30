import logging
import os
import sys
import threading
from collections.abc import Callable, Sequence

from PyQt6.QtCore import QCoreApplication, QMetaObject, QObject, QProcess, Qt, pyqtSlot

from core.app.single_instance import (
    BAR_MUTEX_NAME,
    reload_exiting_event_name,
    reload_timeout_event_name,
)
from core.cli.server import CliPipeHandler
from core.events.service import EventService
from core.utils.win32.bindings.kernel32 import CreateEvent, ResetEvent, SetEvent, WaitForSingleObject
from core.utils.win32.constants import WAIT_OBJECT_0

_reload_lock = threading.Lock()
_cli_pipe_handler: CliPipeHandler | None = None
_reload_timeout_event: int | None = None
_reload_exiting_event: int | None = None
_reload_dispatcher: _ReloadDispatcher | None = None
_reload_on_abort: Callable[[], None] | None = None
_shutting_down = False


def mark_shutting_down() -> None:
    global _shutting_down
    _shutting_down = True


def is_shutting_down() -> bool:
    return _shutting_down


class _ReloadDispatcher(QObject):
    @pyqtSlot()
    def finishReload(self) -> None:
        _finish_reload_exit()


def _get_reload_dispatcher(app: QCoreApplication) -> _ReloadDispatcher:
    global _reload_dispatcher
    if _reload_dispatcher is None or _reload_dispatcher.thread() is not app.thread():
        dispatcher = _ReloadDispatcher()
        dispatcher.moveToThread(app.thread())
        _reload_dispatcher = dispatcher
    return _reload_dispatcher


def _reset_reload_events() -> None:
    global _reload_timeout_event, _reload_exiting_event
    if not _reload_timeout_event:
        _reload_timeout_event = CreateEvent(None, True, False, reload_timeout_event_name(BAR_MUTEX_NAME))
    if _reload_timeout_event:
        ResetEvent(_reload_timeout_event)
    if not _reload_exiting_event:
        _reload_exiting_event = CreateEvent(None, True, False, reload_exiting_event_name(BAR_MUTEX_NAME))
    if _reload_exiting_event:
        ResetEvent(_reload_exiting_event)


def _build_reload_args(extra_args: Sequence[str] = ()) -> list[str]:
    if getattr(sys, "frozen", False) or (sys.argv and sys.argv[0].lower().endswith(".exe")):
        args = list(sys.argv[1:])
    else:
        args = list(sys.argv)
    for arg in extra_args:
        if arg not in args:
            args.append(arg)
    if "--restart-wait" not in args:
        args.append("--restart-wait")
    return args


def _finish_reload_exit() -> None:
    global _reload_on_abort
    on_abort = _reload_on_abort
    _reload_on_abort = None
    if _reload_exiting_event:
        SetEvent(_reload_exiting_event)
    if _reload_timeout_event and WaitForSingleObject(_reload_timeout_event, 0) == WAIT_OBJECT_0:
        if _reload_exiting_event:
            ResetEvent(_reload_exiting_event)
        logging.warning("Replacement YASB instance timed out waiting for exit; keeping current instance running.")
        if _reload_lock.locked():
            _reload_lock.release()
        if on_abort is not None:
            try:
                on_abort()
            except Exception:
                logging.exception("Error in reload abort callback")
        return

    stop_cli_server()

    if not _shutting_down:
        app = QCoreApplication.instance()
        if app is not None:
            app.exit()


def reload_application(
    msg: str = "Reloading Application...",
    on_abort: Callable[[], None] | None = None,
    extra_args: Sequence[str] = (),
) -> bool:
    """Spawn a replacement YASB process and queue exit.

    Returns True when a replacement process was spawned and finishReload was queued (in which case
    *on_abort* is invoked if _finish_reload_exit later aborts on timeout); returns False if reload
    did not start (shutdown in progress, lock already held, no QCoreApplication, spawn failure, or error).
    """
    if _shutting_down:
        logging.warning("Application is shutting down, ignoring reload request.")
        return False
    if not _reload_lock.acquire(blocking=False):
        logging.warning("Reload already in progress, ignoring additional reload request.")
        return False
    global _reload_on_abort
    try:
        app = QCoreApplication.instance()
        if app is None:
            logging.warning("Cannot reload application before QCoreApplication is initialized.")
            _reload_lock.release()
            return False
        logging.info(msg)
        _reset_reload_events()
        args = _build_reload_args(extra_args)
        if not QProcess.startDetached(sys.executable, args):
            logging.error("Failed to spawn replacement YASB process; keeping current instance running.")
            _reload_lock.release()
            return False

        _reload_on_abort = on_abort
        dispatcher = _get_reload_dispatcher(app)
        QMetaObject.invokeMethod(dispatcher, "finishReload", Qt.ConnectionType.QueuedConnection)
        return True
    except Exception as e:
        logging.error("Error during reload: %s", e)
        _reload_on_abort = None
        if _reload_lock.locked():
            _reload_lock.release()
        return False


def exit_application(msg: str = "Exiting Application...") -> None:
    if _shutting_down:
        return
    logging.info(msg)
    try:
        stop_cli_server()

        app = QCoreApplication.instance()
        if app is not None:
            QMetaObject.invokeMethod(app, "exit", Qt.ConnectionType.QueuedConnection)
    except Exception:
        os._exit(0)


def process_cli_command(command: str):
    """
    Process CLI commands received from the Named Pipe server.
    Args:
        command (str): The command received from the CLI.
    """
    # Parse the command and options

    parts = command.strip().split()
    base_command = parts[0] if parts else ""

    # Extract screen parameter if present
    screen_name = None
    if "--screen" in command:
        screen_name = command.split("--screen", 1)[1].strip()
    elif "-s" in command:
        screen_name = command.split("-s", 1)[1].strip()

    if base_command == "reload":
        reload_application("Reloading Application from CLI...")

    elif base_command == "stop":
        exit_application("Exiting Application from CLI...")

    elif base_command in ["show-bar", "hide-bar", "toggle-bar"]:
        action = base_command.split("-")[0]
        EventService().emit_event("handle_bar_cli", action, screen_name)


def start_cli_server() -> None:
    handler = CliPipeHandler(process_cli_command)
    handler.start_cli_pipe_server()
    global _cli_pipe_handler
    _cli_pipe_handler = handler


def stop_cli_server() -> None:
    global _cli_pipe_handler
    handler = _cli_pipe_handler
    _cli_pipe_handler = None
    if handler is not None:
        handler.stop_cli_pipe_server()
