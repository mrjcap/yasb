"""
Utilities for launching files, URLs, and shortcuts via the Windows shell.
"""

import logging
import threading

from core.utils.win32.bindings.ole32 import CoUninitialize, ole32
from core.utils.win32.bindings.shell32 import shell_execute
from core.utils.win32.constants import SW_SHOWNORMAL

# COINIT_APARTMENTTHREADED (0x2) | COINIT_DISABLE_OLE1DDE (0x4), required by ShellExecuteW
_SHELL_COM_INIT_FLAGS = 0x2 | 0x4


def _run_shell_execute(
    file: str,
    verb: str,
    parameters: str | None,
    directory: str | None,
    show_cmd: int,
) -> None:
    hr = int(ole32.CoInitializeEx(None, _SHELL_COM_INIT_FLAGS))
    try:
        result = shell_execute(file, verb, parameters, directory, show_cmd)
        if (result or 0) <= 32:
            logging.warning("ShellExecuteW failed for %r (verb=%r, result=%s)", file, verb, result)
    finally:
        if hr >= 0:
            CoUninitialize()


def shell_open(
    file: str,
    verb: str = "open",
    parameters: str | None = None,
    directory: str | None = None,
    show_cmd: int = SW_SHOWNORMAL,
) -> None:
    """Launch a file, URL, or shortcut without blocking the UI thread.

    This is a thin wrapper around :func:`shell_execute` that dispatches the
    call on a STA COM-initialized daemon thread. ShellExecuteW is synchronous
    and can block the UI if the launched process takes time to start.

    Args:
        file: Path to the file, URL, or shortcut to open.
        verb: Shell verb - ``"open"``, ``"runas"``, ``"edit"``, ``"print"``, etc.
        parameters: Optional command-line arguments.
        directory: Optional working directory.
        show_cmd: Window show state (``SW_SHOWNORMAL=1``, ``SW_HIDE=0``, etc).
    """
    threading.Thread(
        target=_run_shell_execute,
        args=(file, verb, parameters, directory, show_cmd),
        daemon=True,
        name="ShellOpen",
    ).start()
