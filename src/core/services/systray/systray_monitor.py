"""Systray tray monitor client that intercepts systray messages"""

import atexit
import logging
import threading
import weakref
from collections.abc import Callable
from ctypes import (
    POINTER,
    cast,
    sizeof,
)
from ctypes.wintypes import HANDLE, HWND, LPCWSTR

from PyQt6.QtCore import QObject, pyqtSignal

from core.services.systray.utils import (
    IconData,
    NativeWindowEx,
    find_real_tray_hwnd,
    pack_i32,
    validate_icon_data,
)
from core.utils.win32.bindings.user32 import (
    DefWindowProc,
    DestroyWindow,
    GetCursorPos,
    IsWindow,
    KillTimer,
    PostMessage,
    PostQuitMessage,
    RegisterWindowMessage,
    SendMessage,
    SetProp,
    SetTimer,
    SetWindowPos,
    user32,
)
from core.utils.win32.constants import (
    HWND_TOPMOST,
    NIF_GUID,
    NIM_ADD,
    NIM_DELETE,
    NIM_MODIFY,
    NIM_SETVERSION,
    SWP_NOACTIVATE,
    SWP_NOMOVE,
    SWP_NOSIZE,
    WM_ACTIVATEAPP,
    WM_CLOSE,
    WM_COMMAND,
    WM_COPYDATA,
    WM_DESTROY,
    WM_TIMER,
    WM_USER,
)
from core.utils.win32.structs import (
    COPYDATASTRUCT,
    NOTIFYICONDATA,
    SHELLTRAYDATA,
    WINNOTIFYICONIDENTIFIER,
)

logger = logging.getLogger("systray_widget")

WM_TASKBARCREATED = RegisterWindowMessage("TaskbarCreated")

user32.RemovePropW.argtypes = [HWND, LPCWSTR]
user32.RemovePropW.restype = HANDLE


def RemoveProp(hwnd: int, lpString: str) -> int | None:
    return user32.RemovePropW(hwnd, lpString)


class SystrayMonitor(QObject):
    """Main class to handle systray message interception and forwarding"""

    update_icons = pyqtSignal()
    icon_modified = pyqtSignal(IconData)
    icon_deleted = pyqtSignal(IconData)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self.hwnd: int = 0
        self.real_tray_hwnd: int = 0
        self.tray_monitor_window: NativeWindowEx | None = None
        self._is_destroyed: bool = False
        self._lifecycle_lock = threading.Lock()
        self._atexit_callback: Callable[[], None] | None = None

        monitor_ref = weakref.ref(self)

        def _cleanup_from_ref() -> None:
            monitor = monitor_ref()
            if monitor is not None:
                monitor.destroy()

        try:
            self.destroyed.connect(_cleanup_from_ref)
        except Exception:
            pass
        self._atexit_callback = _cleanup_from_ref
        atexit.register(_cleanup_from_ref)

    def run(self):
        with self._lifecycle_lock:
            if self._is_destroyed:
                return
        # Create native win32 window
        window = NativeWindowEx(self._window_proc, "Shell_TrayWnd")
        hwnd = window.hwnd
        if not hwnd:
            window.unregister_class()
            return
        aborted = False
        with self._lifecycle_lock:
            if self._is_destroyed:
                aborted = True
            else:
                self.tray_monitor_window = window
                self.hwnd = hwnd
        if aborted:
            window.hwnd = 0
            DestroyWindow(hwnd)
            window.unregister_class()
            return

        try:
            # Set the window as the foreground window
            SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)

            # Set a timer to keep the window as a foreground window to keep receiving messages
            SetTimer(hwnd, 1, 100, None)

            if self._is_destroyed:
                return

            self.update_icons.emit()

            if self._is_destroyed:
                return

            window.start_message_loop()
        finally:
            with self._lifecycle_lock:
                self.tray_monitor_window = None
                self.hwnd = 0
                window.hwnd = 0
            if IsWindow(hwnd):
                DestroyWindow(hwnd)
            window.unregister_class()

    def __del__(self):
        """Ensure proper cleanup"""
        if hasattr(self, "_lifecycle_lock"):
            self.destroy()

    def destroy(self):
        """Clean up window and unregister class"""
        with self._lifecycle_lock:
            self._is_destroyed = True
            window = self.tray_monitor_window
            callback, self._atexit_callback = self._atexit_callback, None
        if callback is not None:
            atexit.unregister(callback)
        if window is not None:
            try:
                window.destroy()
            except Exception:
                pass

    def set_taskbar_list_hwnd(self):
        """Set the TaskbandHWND prop to the Yasb systray window on TaskbarCreated message"""
        if self.hwnd == 0:
            logger.error("YASB systray hwnd is invalid")
            return
        SetProp(self.hwnd, "TaskbandHWND", self.hwnd)

    def _window_proc(self, hwnd: int, uMsg: int, wParam: int, lParam: int) -> int:
        """Main window procedure for handling window messages"""
        if uMsg == WM_CLOSE:
            DestroyWindow(hwnd)
            return 0
        elif uMsg == WM_DESTROY:
            KillTimer(hwnd, 1)
            RemoveProp(hwnd, "TaskbandHWND")
            PostQuitMessage(0)
            return 0
        if self._is_destroyed:
            if uMsg == WM_COPYDATA:
                return self.forward_message(hwnd, uMsg, wParam, lParam)
            return DefWindowProc(hwnd, uMsg, wParam, lParam)
        if uMsg == WM_TASKBARCREATED:
            self.set_taskbar_list_hwnd()
            return 0
        elif uMsg == WM_TIMER:
            # We need to set our window topmost to have the priority over the native system tray
            SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
            return 0
        elif uMsg == WM_COPYDATA:
            return self.handle_copy_data(hwnd, uMsg, wParam, lParam)
        else:
            if uMsg in {WM_COPYDATA, WM_ACTIVATEAPP, WM_COMMAND} or uMsg >= WM_USER:
                return self.forward_message(hwnd, uMsg, wParam, lParam)
            else:
                return DefWindowProc(hwnd, uMsg, wParam, lParam)

    def handle_copy_data(self, hwnd: int, uMsg: int, wParam: int, lParam: int) -> int:
        """Handles the WM_COPYDATA message"""
        if not lParam:
            return 0
        copy_data = cast(lParam, POINTER(COPYDATASTRUCT)).contents
        if copy_data.cbData == 0:
            return 0
        if copy_data.dwData == 1:
            if not copy_data.lpData or copy_data.cbData < sizeof(SHELLTRAYDATA):
                return self.forward_message(hwnd, uMsg, wParam, lParam)
            tray_message = cast(copy_data.lpData, POINTER(SHELLTRAYDATA)).contents
            icon_data: NOTIFYICONDATA = tray_message.icon_data
            if tray_message.message_type in {NIM_ADD, NIM_MODIFY, NIM_SETVERSION}:
                validated_data = validate_icon_data(icon_data)
                validated_data.message_type = tray_message.message_type
                if not self._is_destroyed:
                    try:
                        self.icon_modified.emit(validated_data)
                    except RuntimeError:
                        return self.forward_message(hwnd, uMsg, wParam, lParam)
            elif tray_message.message_type == NIM_DELETE:
                if not self._is_destroyed:
                    try:
                        self.icon_deleted.emit(
                            IconData(
                                hWnd=icon_data.hWnd,
                                uID=icon_data.uID,
                                guid=icon_data.guidItem.to_uuid() if icon_data.uFlags & NIF_GUID else None,
                            )
                        )
                    except RuntimeError:
                        return self.forward_message(hwnd, uMsg, wParam, lParam)
            return self.forward_message(hwnd, uMsg, wParam, lParam)
        elif copy_data.dwData == 3:
            if not copy_data.lpData or copy_data.cbData < sizeof(WINNOTIFYICONIDENTIFIER):
                return 0
            icon_identifier = cast(copy_data.lpData, POINTER(WINNOTIFYICONIDENTIFIER)).contents
            cursor_pos = GetCursorPos()
            left = cursor_pos[0]
            top = cursor_pos[1] + 1
            right = cursor_pos[0] + 1
            bottom = cursor_pos[1] - 1
            if icon_identifier.message == 1:
                return pack_i32(left, top)
            elif icon_identifier.message == 2:
                return pack_i32(right, bottom)
            else:
                return 0
        else:
            return self.forward_message(hwnd, uMsg, wParam, lParam)

    def forward_message(self, hwnd: int, msg: int, wParam: int, lParam: int):
        """Forward messages to the real tray window"""
        if not self.real_tray_hwnd or not IsWindow(self.real_tray_hwnd):
            self.real_tray_hwnd = find_real_tray_hwnd(hwnd)
        if self.real_tray_hwnd:
            if msg in {WM_USER + 372}:  # Specific async tray messages
                PostMessage(self.real_tray_hwnd, msg, wParam, lParam)
                return DefWindowProc(hwnd, msg, wParam, lParam)
            return SendMessage(self.real_tray_hwnd, msg, wParam, lParam)
        return DefWindowProc(hwnd, msg, wParam, lParam)
