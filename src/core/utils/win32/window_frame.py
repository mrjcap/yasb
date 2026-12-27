import contextlib
import ctypes
import logging
import weakref
from collections.abc import Callable
from ctypes import wintypes
from functools import partial
from typing import override

from PyQt6 import sip
from PyQt6.QtCore import Q_ARG, Q_RETURN_ARG, QEvent, QMetaObject, QObject
from PyQt6.QtGui import QWindow

from core.utils.win32.bindings.user32 import (
    ClientToScreen,
    DefWindowProc,
    EnableMenuItem,
    GetDpiForWindow,
    GetSystemMenu,
    GetSystemMetricsForDpi,
    GetWindowLongPtr,
    GetWindowRect,
    IsZoomed,
    PostMessage,
    SendMessage,
    SetWindowLongPtr,
    SetWindowPos,
    TrackMouseEvent,
    TrackPopupMenu,
)
from core.utils.win32.bindings.uxtheme import AllowDarkModeForWindow, FlushMenuThemes, SetPreferredAppMode
from core.utils.win32.constants import (
    GWL_STYLE,
    HTCAPTION,
    HTCLIENT,
    HTMAXBUTTON,
    HTTOP,
    MF_BYCOMMAND,
    MF_ENABLED,
    MF_GRAYED,
    SC_KEYMENU,
    SC_MAXIMIZE,
    SC_MOVE,
    SC_RESTORE,
    SC_SIZE,
    SM_CXPADDEDBORDER,
    SM_CYSIZEFRAME,
    SWP_FRAMECHANGED,
    SWP_NOACTIVATE,
    SWP_NOMOVE,
    SWP_NOSIZE,
    SWP_NOZORDER,
    TME_LEAVE,
    TME_NONCLIENT,
    TPM_NONOTIFY,
    TPM_RETURNCMD,
    WM_MOUSEMOVE,
    WM_NCCALCSIZE,
    WM_NCHITTEST,
    WM_NCLBUTTONDBLCLK,
    WM_NCLBUTTONDOWN,
    WM_NCLBUTTONUP,
    WM_NCMOUSELEAVE,
    WM_NCMOUSEMOVE,
    WM_NCRBUTTONUP,
    WM_SYSCOMMAND,
    WS_SYSMENU,
)
from core.utils.win32.structs import NCCALCSIZE_PARAMS, TRACKMOUSEEVENT
from core.utils.win32.undocumented import PREFERRED_APP_MODE_ALLOW_DARK
from core.utils.win32.window_messages import MessageHandler, remove_window_message, window_message

# WM_CANCELMODE (0x001F) and WM_NCDESTROY (0x0082)
_CANCEL_MODE_MESSAGE = 0x001F
_NC_DESTROY_MESSAGE = 0x0082

_extended: dict[int, Callable[[], None]] = {}
_open_menus: set[int] = set()


class _CleanupOnClose(QObject):
    def __init__(self, window: QWindow, cleanup: Callable[[], None]) -> None:
        super().__init__(window)
        self._window = window
        self._cleanup = cleanup

    @override
    def eventFilter(self, watched: QObject | None, event: QEvent | None) -> bool:
        if watched is self._window and event is not None and event.type() == QEvent.Type.Close:
            self._cleanup()
        return False


def extend_into_title_bar(window: QWindow) -> None:
    hwnd = int(window.winId())
    if hwnd in _extended:
        return

    window_ref = weakref.ref(window)
    registered: list[tuple[int, MessageHandler]] = []
    cleaned = False

    def cleanup(*_: object) -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        _extended.pop(hwnd, None)
        if hwnd in _open_menus:
            SendMessage(hwnd, _CANCEL_MODE_MESSAGE, 0, 0)
        for message, proc in registered:
            remove_window_message(message, proc)
        registered.clear()

    def on_nc_destroy(target: int, _wparam: int, _lparam: int) -> None:
        if target == hwnd:
            cleanup()
        return None

    handlers = {
        WM_NCCALCSIZE: _nc_calc_size,
        WM_NCHITTEST: _nc_hit_test,
        WM_NCRBUTTONUP: _nc_right_button_up,
        WM_SYSCOMMAND: _sys_command,
        WM_NCMOUSEMOVE: _nc_mouse_move,
        WM_NCMOUSELEAVE: _nc_mouse_leave,
        WM_MOUSEMOVE: _nc_mouse_leave,
        WM_NCLBUTTONDOWN: _nc_left_button_down,
        WM_NCLBUTTONDBLCLK: _nc_left_button_down,
        WM_NCLBUTTONUP: _nc_left_button_up,
    }
    _extended[hwnd] = cleanup
    for message, handler in handlers.items():
        window_proc: MessageHandler = partial(_window_proc, handler, window_ref, hwnd, cleanup)
        window_message(message, window_proc)
        registered.append((message, window_proc))
    window_message(_NC_DESTROY_MESSAGE, on_nc_destroy)
    registered.append((_NC_DESTROY_MESSAGE, on_nc_destroy))
    window.installEventFilter(_CleanupOnClose(window, cleanup))
    window.destroyed.connect(cleanup)

    SetWindowLongPtr(hwnd, GWL_STYLE, GetWindowLongPtr(hwnd, GWL_STYLE) & ~WS_SYSMENU)
    SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
    try:
        SetPreferredAppMode(PREFERRED_APP_MODE_ALLOW_DARK)
        AllowDarkModeForWindow(hwnd, True)
        FlushMenuThemes()
    except OSError as e:
        logging.warning("Dark window menu is unavailable, the menu stays light: %s", e)


def _window_proc(
    handler: Callable[[QWindow, int, int, int], int | None],
    window_ref: weakref.ReferenceType[QWindow],
    hwnd: int,
    cleanup: Callable[[], None],
    target: int,
    wparam: int,
    lparam: int,
) -> int | None:
    if target != hwnd:
        return None
    window = window_ref()
    if window is None or sip.isdeleted(window):
        cleanup()
        return None
    return handler(window, hwnd, wparam, lparam)


def _nc_calc_size(_window: QWindow, hwnd: int, wparam: int, lparam: int) -> int | None:
    if not wparam:
        return None
    params = ctypes.cast(lparam, ctypes.POINTER(NCCALCSIZE_PARAMS)).contents
    top = params.rgrc[0].top
    DefWindowProc(hwnd, WM_NCCALCSIZE, wparam, lparam)
    params.rgrc[0].top = top + (_resize_border(hwnd) if IsZoomed(hwnd) else 0)
    return 0


def _nc_hit_test(window: QWindow, hwnd: int, wparam: int, lparam: int) -> int:
    hit = DefWindowProc(hwnd, WM_NCHITTEST, wparam, lparam)
    if hit != HTCLIENT:
        return hit
    x, y = _screen_point(lparam)
    rect = wintypes.RECT()
    GetWindowRect(hwnd, ctypes.byref(rect))
    if not IsZoomed(hwnd) and y < rect.top + _resize_border(hwnd):
        return HTTOP
    return {"maximize": HTMAXBUTTON, "caption": HTCAPTION}.get(_title_bar_part(window, hwnd, x, y), HTCLIENT)


def _nc_right_button_up(_window: QWindow, hwnd: int, wparam: int, lparam: int) -> int | None:
    if wparam != HTCAPTION:
        return None
    _show_window_menu(hwnd, *_screen_point(lparam))
    return 0


def _sys_command(window: QWindow, hwnd: int, wparam: int, lparam: int) -> int | None:
    if wparam & 0xFFF0 != SC_KEYMENU or lparam != ord(" "):
        return None
    origin = wintypes.POINT(0, 0)
    ClientToScreen(hwnd, ctypes.byref(origin))
    title_height = float(window.property("titleBarHeight") or 0)
    _show_window_menu(hwnd, origin.x, origin.y + round(title_height * window.devicePixelRatio()))
    return 0


def _nc_mouse_move(window: QWindow, hwnd: int, wparam: int, _lparam: int) -> None:
    hovered = wparam == HTMAXBUTTON
    _set_maximize_state(window, hovered, hovered and bool(window.property("maximizePressed")))
    track = TRACKMOUSEEVENT(ctypes.sizeof(TRACKMOUSEEVENT), TME_LEAVE | TME_NONCLIENT, hwnd, 0)
    TrackMouseEvent(ctypes.byref(track))


def _nc_mouse_leave(window: QWindow, *_: int) -> None:
    _set_maximize_state(window, False, False)


def _nc_left_button_down(window: QWindow, _hwnd: int, wparam: int, _lparam: int) -> int | None:
    if wparam != HTMAXBUTTON:
        return None
    _set_maximize_state(window, True, True)
    return 0


def _nc_left_button_up(window: QWindow, hwnd: int, wparam: int, _lparam: int) -> int | None:
    if wparam != HTMAXBUTTON:
        return None
    if window.property("maximizePressed"):
        _set_maximize_state(window, True, False)
        PostMessage(hwnd, WM_SYSCOMMAND, SC_RESTORE if IsZoomed(hwnd) else SC_MAXIMIZE, 0)
    return 0


def _resize_border(hwnd: int) -> int:
    dpi = GetDpiForWindow(hwnd)
    return GetSystemMetricsForDpi(SM_CYSIZEFRAME, dpi) + GetSystemMetricsForDpi(SM_CXPADDEDBORDER, dpi)


def _screen_point(lparam: int) -> tuple[int, int]:
    return ctypes.c_short(lparam & 0xFFFF).value, ctypes.c_short((lparam >> 16) & 0xFFFF).value


def _title_bar_part(window: QWindow, hwnd: int, x: int, y: int) -> str:
    origin = wintypes.POINT(0, 0)
    ClientToScreen(hwnd, ctypes.byref(origin))
    pixel_ratio = window.devicePixelRatio()
    left, top = (x - origin.x) / pixel_ratio, (y - origin.y) / pixel_ratio
    title_height = float(window.property("titleBarHeight") or 0)
    if top >= title_height:
        return "client"
    return QMetaObject.invokeMethod(window, "titleBarPart", Q_RETURN_ARG(str), Q_ARG(float, left), Q_ARG(float, top))


def _show_window_menu(hwnd: int, x: int, y: int) -> None:
    if hwnd in _open_menus:
        return
    menu = GetSystemMenu(hwnd, False)
    if not menu:
        return
    _open_menus.add(hwnd)
    try:
        zoomed = IsZoomed(hwnd)
        for command, on in (
            (SC_RESTORE, zoomed),
            (SC_MOVE, not zoomed),
            (SC_SIZE, not zoomed),
            (SC_MAXIMIZE, not zoomed),
        ):
            EnableMenuItem(menu, command, MF_BYCOMMAND | (MF_ENABLED if on else MF_GRAYED))
        with contextlib.suppress(OSError):
            FlushMenuThemes()
        if command := TrackPopupMenu(menu, TPM_RETURNCMD | TPM_NONOTIFY, x, y, hwnd):
            PostMessage(hwnd, WM_SYSCOMMAND, command, 0)
    finally:
        _open_menus.discard(hwnd)


def _set_maximize_state(window: QWindow, hovered: bool, pressed: bool) -> None:
    window.setProperty("maximizeHovered", hovered)
    window.setProperty("maximizePressed", pressed)
