import ctypes
import logging
import subprocess
import threading
from ctypes import WinError
from ctypes.wintypes import BOOL

from PyQt6.QtCore import QCoreApplication

from core.app import controller
from core.app.controller import exit_application, stop_cli_server
from core.utils.win32.bindings.advapi32 import OpenProcessToken, enable_token_privilege
from core.utils.win32.bindings.kernel32 import CloseHandle, GetCurrentProcess, GetLastError
from core.utils.win32.bindings.powrprof import SetSuspendState
from core.utils.win32.bindings.user32 import user32
from core.utils.win32.constants import ERROR_SUCCESS, SE_SHUTDOWN_NAME, TOKEN_ADJUST_PRIVILEGES, TOKEN_QUERY

user32.LockWorkStation.argtypes = []
user32.LockWorkStation.restype = BOOL

_exit_lock = threading.Lock()
_pending_exit_cmd: list[str] | None = None
_exit_dispatched = False


def run_pending_exit_command() -> None:
    global _exit_dispatched
    with _exit_lock:
        if _exit_dispatched or _pending_exit_cmd is None:
            return
        cmd_args = _pending_exit_cmd
        _exit_dispatched = True
    try:
        subprocess.Popen(
            cmd_args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except OSError:
        logging.exception("Failed to run power command %r", cmd_args)


class PowerOperations:
    def _exit_with_command(self, cmd_args: list[str]) -> None:
        """Arm a single process-wide exit power command and exit YASB, with fallback if app teardown cannot run it."""
        global _pending_exit_cmd, _exit_dispatched
        with _exit_lock:
            if _pending_exit_cmd is not None:
                logging.warning("Ignoring power command %r; %r is already pending", cmd_args, _pending_exit_cmd)
                return
            _pending_exit_cmd = list(cmd_args)
            _exit_dispatched = False

        app = QCoreApplication.instance()
        if app is None or QCoreApplication.closingDown() or bool(getattr(controller, "_shutting_down", False)):
            run_pending_exit_command()

        try:
            stop_cli_server()
        except Exception:
            logging.exception("Failed to stop CLI server before power action")

        try:
            exit_application()
        except Exception:
            logging.exception("Failed to exit application for power command %r", cmd_args)
            run_pending_exit_command()

    def signout(self) -> None:
        self._exit_with_command(["shutdown", "/l"])

    def lock(self) -> None:
        if not user32.LockWorkStation():
            logging.error("Lock workstation failed: %s", WinError(GetLastError()))

    def sleep(self) -> None:
        try:
            htoken = OpenProcessToken(GetCurrentProcess(), TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY)
            if not htoken:
                logging.error("Sleep operation failed to open process token: %s", WinError(GetLastError()))
                return
            try:
                ctypes.set_last_error(0)
                enabled = enable_token_privilege(htoken, SE_SHUTDOWN_NAME)
                err = GetLastError()
                if not enabled or err != ERROR_SUCCESS:
                    logging.error("Sleep operation failed to enable %s: %s", SE_SHUTDOWN_NAME, WinError(err))
                    return
                if not SetSuspendState(False, False, False):
                    logging.error("Sleep operation failed: %s", WinError(GetLastError()))
            finally:
                CloseHandle(htoken)
        except Exception:
            logging.exception("Sleep operation failed")

    def restart(self) -> None:
        self._exit_with_command(["shutdown", "/r", "/t", "0"])

    def shutdown(self) -> None:
        self._exit_with_command(["shutdown", "/s", "/hybrid", "/t", "0"])

    def force_shutdown(self) -> None:
        self._exit_with_command(["shutdown", "/s", "/f", "/t", "0"])

    def force_restart(self) -> None:
        self._exit_with_command(["shutdown", "/r", "/f", "/t", "0"])

    def hibernate(self) -> None:
        try:
            subprocess.Popen(
                [
                    "shutdown",
                    "/h",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except OSError:
            logging.exception("Failed to hibernate")
