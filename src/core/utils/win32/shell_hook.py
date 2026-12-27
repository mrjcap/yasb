import logging

from PyQt6.QtCore import QCoreApplication, QObject, pyqtBoundSignal, pyqtSignal
from PyQt6.QtGui import QGuiApplication, QWindow

from core.utils.win32.bindings.user32 import DeregisterShellHookWindow, RegisterShellHookWindow, RegisterWindowMessage
from core.utils.win32.window_messages import remove_window_message, window_message


class _ShellSignal(QObject):
    triggered = pyqtSignal(int)


class _ShellHook:
    def __init__(self, signals: dict[int, _ShellSignal] | None = None) -> None:
        self.signals: dict[int, _ShellSignal] = {} if signals is None else signals
        self.hwnd = 0
        self._msg = 0
        self._window: QWindow | None = None
        # Only a real window gets the messages, not the offscreen one the tests use
        if QGuiApplication.platformName() != "windows":
            return
        self._window = QWindow()
        hwnd = int(self._window.winId())
        message = RegisterWindowMessage("SHELLHOOK")
        if message and RegisterShellHookWindow(hwnd):
            self.hwnd = hwnd
            self._msg = message
            # The shell posts it, so it would come twice without stop
            window_message(message, self.receive, stop=True)
        else:
            logging.error("Could not register for the shell's messages")

    def receive(self, hwnd: int, code: int, window: int) -> None:
        if self.hwnd and hwnd == self.hwnd and (signal := self.signals.get(code)) is not None:
            signal.triggered.emit(window)

    def stop(self) -> None:
        if self._msg:
            remove_window_message(self._msg, self.receive)
            self._msg = 0
        if self.hwnd:
            hwnd = self.hwnd
            self.hwnd = 0
            DeregisterShellHookWindow(hwnd)


_hook: _ShellHook | None = None
_signals: dict[int, _ShellSignal] = {}
# Set on quit, so a service stopping after the hook cannot register it again
_quitting = False


def _stop_shell_hook() -> None:
    global _hook, _quitting
    _quitting = True
    if _hook is None:
        return
    _hook.stop()
    _hook = None


def shell_event(code: int) -> pyqtBoundSignal:
    """The signal for one HSHELL_* message, with the window it is about. Its object lives as long as the app, and Qt
    drops a connection when its receiver is destroyed."""
    global _hook
    if code not in _signals:
        _signals[code] = _ShellSignal()
    if _hook is None and not _quitting and not QCoreApplication.closingDown():
        _hook = _ShellHook(_signals)
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(_stop_shell_hook)
    return _signals[code].triggered
