import ctypes
import weakref
from ctypes import byref
from typing import override

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QObject, QRect, QSettings, QTimer
from PyQt6.QtGui import QWindow

from core.utils.win32.bindings.user32 import GetMonitorInfo, GetWindowPlacement, MonitorFromRect, SetWindowPlacement
from core.utils.win32.constants import MONITOR_DEFAULTTONEAREST, SIZE_MAXIMIZED, SW_HIDE, SW_MAXIMIZE, WM_SIZE
from core.utils.win32.structs import RECT, WINDOWPLACEMENT
from core.utils.win32.window_messages import remove_window_message, window_message

# SW_SHOWMINIMIZED (2) and WPF_RESTORETOMAXIMIZED (0x0002)
_MINIMIZED_SHOW_CMD = 2
_RESTORE_TO_MAXIMIZED_FLAG = 0x0002


def show_in_place(window: QWindow, name: str) -> None:
    hwnd = int(window.winId())
    settings = QSettings("YASB", name)
    saved = settings.value("window/placement")
    if isinstance(saved, QRect) and not saved.isEmpty():
        placement = WINDOWPLACEMENT(length=ctypes.sizeof(WINDOWPLACEMENT), showCmd=SW_HIDE)
        placement.rcNormalPosition = RECT(saved.x(), saved.y(), saved.x() + saved.width(), saved.y() + saved.height())
        # SW_HIDE leaves showing the window to Qt
        SetWindowPlacement(hwnd, byref(placement))
        # Read back with the minimum size the window has at this screen's scale, which can push it past the edge
        if GetWindowPlacement(hwnd, byref(placement)):
            _fit(placement.rcNormalPosition)
            placement.showCmd = SW_HIDE
            SetWindowPlacement(hwnd, byref(placement))
    window.installEventFilter(_SaveOnClose(window, hwnd, name))
    _keep_normal_position(window, hwnd)
    if settings.value("window/maximized", False, bool):
        window.showMaximized()
    else:
        window.show()


def _fit(rect: RECT) -> None:
    # WINDOWPLACEMENT.rcNormalPosition is in workspace coordinates (offset by monitor work-area origin);
    # convert to screen coordinates before querying MonitorFromRect so top/left AppBars don't skew selection.
    primary = MonitorFromRect((0, 0, 1, 1), MONITOR_DEFAULTTONEAREST)
    primary_info = GetMonitorInfo(primary) if primary else None
    dx = primary_info.rcWork.left - primary_info.rcMonitor.left if primary_info is not None else 0
    dy = primary_info.rcWork.top - primary_info.rcMonitor.top if primary_info is not None else 0
    monitor = MonitorFromRect(
        (rect.left + dx, rect.top + dy, rect.right + dx, rect.bottom + dy),
        MONITOR_DEFAULTTONEAREST,
    )
    info = GetMonitorInfo(monitor) if monitor else None
    if info is None:
        return
    m_dx = info.rcWork.left - info.rcMonitor.left
    m_dy = info.rcWork.top - info.rcMonitor.top
    if (m_dx, m_dy) != (dx, dy):
        refined = MonitorFromRect(
            (rect.left + m_dx, rect.top + m_dy, rect.right + m_dx, rect.bottom + m_dy),
            MONITOR_DEFAULTTONEAREST,
        )
        refined_info = GetMonitorInfo(refined) if refined else None
        if refined_info is not None:
            info = refined_info
    left, top = info.rcMonitor.left, info.rcMonitor.top
    right, bottom = left + info.rcWork.right - info.rcWork.left, top + info.rcWork.bottom - info.rcWork.top
    width, height = min(rect.right - rect.left, right - left), min(rect.bottom - rect.top, bottom - top)
    rect.left, rect.top = max(left, min(rect.left, right - width)), max(top, min(rect.top, bottom - height))
    rect.right, rect.bottom = rect.left + width, rect.top + height


class _NormalPositionKeeper(QObject):
    def __init__(self, window: QWindow, hwnd: int) -> None:
        super().__init__(window)
        self._window = window
        self._hwnd = hwnd
        self._pending_normal: RECT | None = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._restore)
        window.installEventFilter(self)

    def handle_size(self, target: int, kind: int, _size: int) -> None:
        if target != self._hwnd:
            return
        if sip.isdeleted(self._window):
            self.cancel()
            return
        if kind != SIZE_MAXIMIZED:
            self.cancel()
            return
        placement = WINDOWPLACEMENT(length=ctypes.sizeof(WINDOWPLACEMENT))
        if GetWindowPlacement(self._hwnd, byref(placement)):
            rect = placement.rcNormalPosition
            self._pending_normal = RECT(rect.left, rect.top, rect.right, rect.bottom)
            self._timer.start(0)

    def cancel(self) -> None:
        self._timer.stop()
        self._pending_normal = None

    def _restore(self) -> None:
        normal = self._pending_normal
        self._pending_normal = None
        if normal is None or sip.isdeleted(self._window):
            return
        _restore_normal_position(self._window, self._hwnd, normal)

    @override
    def eventFilter(self, watched: QObject | None, event: QEvent | None) -> bool:
        if watched is self._window and event is not None and event.type() in (QEvent.Type.Close, QEvent.Type.Hide):
            self.cancel()
        return False


def _keep_normal_position(window: QWindow, hwnd: int) -> None:
    keeper = _NormalPositionKeeper(window, hwnd)
    keeper_ref = weakref.ref(keeper)

    def on_size(target: int, kind: int, size: int) -> None:
        current = keeper_ref()
        if current is None or sip.isdeleted(current):
            remove_window_message(WM_SIZE, on_size)
            return
        current.handle_size(target, kind, size)

    def cleanup(*_: object) -> None:
        remove_window_message(WM_SIZE, on_size)

    window_message(WM_SIZE, on_size)
    window.destroyed.connect(cleanup)


def _restore_normal_position(window: QWindow, hwnd: int, normal: RECT) -> None:
    if sip.isdeleted(window):
        return
    placement = WINDOWPLACEMENT(length=ctypes.sizeof(WINDOWPLACEMENT))
    if (
        GetWindowPlacement(hwnd, byref(placement))
        and placement.showCmd == SW_MAXIMIZE
        and bytes(placement.rcNormalPosition) != bytes(normal)
    ):
        placement.rcNormalPosition = normal
        SetWindowPlacement(hwnd, byref(placement))


class _SaveOnClose(QObject):
    def __init__(self, window: QWindow, hwnd: int, name: str) -> None:
        super().__init__(window)
        self._window = window
        self._hwnd = hwnd
        self._name = name

    @override
    def eventFilter(self, watched: QObject | None, event: QEvent | None) -> bool:
        if watched is self._window and event is not None and event.type() == QEvent.Type.Close:
            placement = WINDOWPLACEMENT(length=ctypes.sizeof(WINDOWPLACEMENT))
            if GetWindowPlacement(self._hwnd, byref(placement)):
                rect = placement.rcNormalPosition
                settings = QSettings("YASB", self._name)
                settings.setValue(
                    "window/placement", QRect(rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)
                )
                maximized = placement.showCmd == SW_MAXIMIZE or (
                    placement.showCmd == _MINIMIZED_SHOW_CMD and bool(placement.flags & _RESTORE_TO_MAXIMIZED_FLAG)
                )
                settings.setValue("window/maximized", maximized)
        return False
