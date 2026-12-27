# pyright: reportPrivateUsage=false

import ctypes
from collections.abc import Callable

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QGuiApplication

from core.utils.win32 import shell_hook, window_messages
from core.utils.win32.constants import HSHELL_MONITORCHANGED, HSHELL_WINDOWCREATED
from core.utils.win32.shell_hook import _ShellHook, shell_event
from core.utils.win32.structs import MSG
from core.utils.win32.window_messages import _MessageFilter, remove_window_message, window_message

SHELLHOOK_MSG = 0xC201
TEST_STOP_MSG = 0xC202


class FakeApp(QObject):
    aboutToQuit = pyqtSignal()


class FakeWindow:
    def __init__(self, hwnd: int = 0x1234) -> None:
        self._hwnd = hwnd

    def winId(self) -> int:
        return self._hwnd


def _dispatch(msg_filter: _MessageFilter, message: int, hwnd: int = 77, wparam: int = 0, lparam: int = 0) -> bool:
    raw = MSG(hwnd, message, wparam, lparam, 0, 0, 0)
    taken, _ = msg_filter.nativeEventFilter(b"windows_generic_MSG", sip.voidptr(ctypes.addressof(raw)))
    return taken


@pytest.fixture
def isolated_hooks(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> _MessageFilter:
    msg_filter = _MessageFilter()
    monkeypatch.setattr(window_messages, "_filter", msg_filter)
    monkeypatch.setattr(shell_hook, "_hook", None)
    monkeypatch.setattr(shell_hook, "_signals", {})
    monkeypatch.setattr(shell_hook, "_quitting", False)
    return msg_filter


def _mock_windows_shell_api(
    monkeypatch: pytest.MonkeyPatch,
    *,
    hwnd: int = 0x1234,
    msg: int = SHELLHOOK_MSG,
) -> tuple[list[int], list[int]]:
    registered: list[int] = []
    deregistered: list[int] = []

    def fake_register_window_message(_name: str) -> int:
        return msg

    def fake_register_shell_hook(handle: int) -> bool:
        registered.append(handle)
        return True

    def fake_deregister_shell_hook(handle: int) -> bool:
        deregistered.append(handle)
        return True

    monkeypatch.setattr(shell_hook.QGuiApplication, "platformName", staticmethod(lambda: "windows"))
    monkeypatch.setattr(shell_hook, "QWindow", lambda: FakeWindow(hwnd))
    monkeypatch.setattr(shell_hook, "RegisterWindowMessage", fake_register_window_message)
    monkeypatch.setattr(shell_hook, "RegisterShellHookWindow", fake_register_shell_hook)
    monkeypatch.setattr(shell_hook, "DeregisterShellHookWindow", fake_deregister_shell_hook)
    return registered, deregistered


def test_shell_event_does_not_register_after_about_to_quit(
    isolated_hooks: _MessageFilter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_app = FakeApp()
    monkeypatch.setattr(shell_hook.QCoreApplication, "instance", staticmethod(lambda: fake_app))
    registered, deregistered = _mock_windows_shell_api(monkeypatch)

    seen: list[int] = []
    sig_created = shell_event(HSHELL_WINDOWCREATED)
    sig_created.connect(seen.append)

    assert shell_hook._hook is not None
    assert registered == [0x1234]
    assert SHELLHOOK_MSG in isolated_hooks.handlers
    assert SHELLHOOK_MSG in isolated_hooks.stopped

    fake_app.aboutToQuit.emit()

    assert shell_hook._quitting is True
    assert shell_hook._hook is None
    assert deregistered == [0x1234]
    assert SHELLHOOK_MSG not in isolated_hooks.handlers
    assert SHELLHOOK_MSG not in isolated_hooks.stopped

    # Teardown callers disconnecting or requesting a new code after quit must not re-register the hook
    shell_event(HSHELL_WINDOWCREATED).disconnect(seen.append)
    sig_monitor = shell_event(HSHELL_MONITORCHANGED)
    assert shell_hook._hook is None
    assert registered == [0x1234]

    late: list[int] = []
    sig_monitor.connect(late.append)
    sig_monitor.disconnect(late.append)


def test_shell_event_first_call_after_stop_skips_registration(
    isolated_hooks: _MessageFilter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registered, _ = _mock_windows_shell_api(monkeypatch)

    shell_hook._stop_shell_hook()
    assert shell_hook._quitting is True
    assert shell_hook._hook is None

    sig = shell_event(HSHELL_WINDOWCREATED)
    assert shell_hook._hook is None
    assert registered == []
    assert SHELLHOOK_MSG not in isolated_hooks.handlers

    received: list[int] = []
    sig.connect(received.append)
    sig.disconnect(received.append)


def test_shell_event_skips_registration_when_app_closing_down(
    isolated_hooks: _MessageFilter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registered, _ = _mock_windows_shell_api(monkeypatch)
    monkeypatch.setattr(shell_hook.QCoreApplication, "closingDown", staticmethod(lambda: True))

    sig = shell_event(HSHELL_WINDOWCREATED)
    assert shell_hook._hook is None
    assert registered == []
    assert SHELLHOOK_MSG not in isolated_hooks.handlers

    received: list[int] = []
    sig.connect(received.append)
    sig.disconnect(received.append)


def test_shell_hook_stop_unregisters_window_message_and_is_idempotent(
    isolated_hooks: _MessageFilter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registered, deregistered = _mock_windows_shell_api(monkeypatch, hwnd=0x5678, msg=SHELLHOOK_MSG)

    hook = _ShellHook()
    hook.signals[HSHELL_WINDOWCREATED] = shell_hook._ShellSignal()
    received: list[int] = []
    hook.signals[HSHELL_WINDOWCREATED].triggered.connect(received.append)

    assert registered == [0x5678]
    assert hook.hwnd == 0x5678
    assert hook._msg == SHELLHOOK_MSG
    assert hook.receive in isolated_hooks.handlers[SHELLHOOK_MSG]
    assert SHELLHOOK_MSG in isolated_hooks.stopped

    assert _dispatch(isolated_hooks, SHELLHOOK_MSG, hwnd=0x5678, wparam=HSHELL_WINDOWCREATED, lparam=99)
    assert received == [99]

    hook.stop()
    assert deregistered == [0x5678]
    assert hook.hwnd == 0
    assert hook._msg == 0
    assert SHELLHOOK_MSG not in isolated_hooks.handlers
    assert SHELLHOOK_MSG not in isolated_hooks.stopped

    # Neither native dispatch nor direct receive(0, ...) emits after stop
    assert not _dispatch(isolated_hooks, SHELLHOOK_MSG, hwnd=0x5678, wparam=HSHELL_WINDOWCREATED, lparam=100)
    hook.receive(0, HSHELL_WINDOWCREATED, 101)
    assert received == [99]

    # Repeated stop is a safe no-op
    hook.stop()
    assert deregistered == [0x5678]


def test_remove_window_message_cleans_empty_handlers_and_stopped_set(isolated_hooks: _MessageFilter) -> None:
    calls: list[int] = []

    def handler(hwnd: int, _wparam: int, _lparam: int) -> None:
        calls.append(hwnd)

    window_message(TEST_STOP_MSG, handler, stop=True)
    assert TEST_STOP_MSG in isolated_hooks.handlers
    assert TEST_STOP_MSG in isolated_hooks.stopped
    assert _dispatch(isolated_hooks, TEST_STOP_MSG, hwnd=11)
    assert calls == [11]

    remove_window_message(TEST_STOP_MSG, handler)
    assert TEST_STOP_MSG not in isolated_hooks.handlers
    assert TEST_STOP_MSG not in isolated_hooks.stopped

    # A subsequent non-stop handler for the same message must not inherit a stale stopped flag
    next_calls: list[int] = []

    def next_handler(hwnd: int, _wparam: int, _lparam: int) -> None:
        next_calls.append(hwnd)

    window_message(TEST_STOP_MSG, next_handler, stop=False)
    assert TEST_STOP_MSG not in isolated_hooks.stopped
    assert not _dispatch(isolated_hooks, TEST_STOP_MSG, hwnd=22)
    assert next_calls == [22]


def test_remove_window_message_preserves_stopped_while_other_handler_remains(
    isolated_hooks: _MessageFilter,
) -> None:
    seen: list[str] = []

    def first(*_: int) -> None:
        seen.append("first")

    def second(*_: int) -> None:
        seen.append("second")

    handlers: tuple[Callable[[int, int, int], None], Callable[[int, int, int], None]] = (first, second)
    window_message(TEST_STOP_MSG, handlers[0], stop=True)
    window_message(TEST_STOP_MSG, handlers[1], stop=False)

    remove_window_message(TEST_STOP_MSG, handlers[0])
    assert isolated_hooks.handlers[TEST_STOP_MSG] == [handlers[1]]
    assert TEST_STOP_MSG in isolated_hooks.stopped
    assert _dispatch(isolated_hooks, TEST_STOP_MSG)
    assert seen == ["second"]

    remove_window_message(TEST_STOP_MSG, handlers[1])
    assert TEST_STOP_MSG not in isolated_hooks.handlers
    assert TEST_STOP_MSG not in isolated_hooks.stopped

    # Removing an already-removed handler is a safe no-op
    remove_window_message(TEST_STOP_MSG, handlers[1])
