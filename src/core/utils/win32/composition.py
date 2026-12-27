import contextlib
import ctypes
import logging
import sys
import threading
import time
import uuid
import weakref
from ctypes import COMError, wintypes
from functools import cache
from typing import cast, override

import comtypes
from PyQt6 import sip
from PyQt6.QtCore import (
    QCoreApplication,
    QEvent,
    QEventLoop,
    QMetaObject,
    QObject,
    QRectF,
    Qt,
    QThread,
    QTimer,
)
from PyQt6.QtGui import QImage, QWindow
from winrt.runtime.interop import InterfaceCapsule, as_interface, wrap_interface
from winrt.system import Object
from winrt.windows.foundation import AsyncStatus, IAsyncAction, Size
from winrt.windows.system import DispatcherQueue, DispatcherQueueController
from winrt.windows.system.interop import create_dispatcher_queue_controller
from winrt.windows.ui.composition import (
    CompositionBackdropBrush,
    CompositionDrawingSurface,
    CompositionGraphicsDevice,
    CompositionRoundedRectangleGeometry,
    Compositor,
    ContainerVisual,
    SpriteVisual,
)
from winrt.windows.ui.composition.desktop import DesktopWindowTarget
from winrt.windows.ui.composition.interop import create_desktop_window_target

from core.utils.win32.bindings.d3d11 import (
    D3D11CreateDevice,
    ICompositionDrawingSurfaceInterop,
    ICompositionGraphicsDeviceInterop,
    ICompositorInterop,
    IID_ID3D11Texture2D,
    UpdateSubresource,
)
from core.utils.win32.bindings.dwmapi import DwmSetWindowAttribute
from core.utils.win32.bindings.gdi32 import DeleteObject
from core.utils.win32.bindings.kernel32 import GetLastError, GetModuleHandle
from core.utils.win32.bindings.user32 import (
    CreateWindowEx,
    DestroyWindow,
    GetWindow,
    GetWindowLongPtr,
    GetWindowRect,
    IsWindowVisible,
    SetWindowPos,
    user32,
)
from core.utils.win32.composition_region import svg_region
from core.utils.win32.constants import (
    DWMWA_USE_HOSTBACKDROPBRUSH,
    GW_HWNDPREV,
    GWL_EXSTYLE,
    HWND_NOTOPMOST,
    HWND_TOPMOST,
    LWA_ALPHA,
    SWP_HIDEWINDOW,
    SWP_NOACTIVATE,
    SWP_NOMOVE,
    SWP_NOSIZE,
    SWP_SHOWWINDOW,
    WM_WINDOWPOSCHANGED,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_NOREDIRECTIONBITMAP,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    WS_POPUP,
)
from core.utils.win32.structs import D3D11_BOX, WNDCLASS, WNDPROC
from core.utils.win32.window_messages import remove_window_message, window_message

BACKDROP_WINDOW_CLASS = "YasbBackdrop"
# DXGI_FORMAT_B8G8R8A8_UNORM and DXGI_ALPHA_MODE_IGNORE; PyWinRT takes them as numbers, without its
# Windows.Graphics.DirectX projection
_BGRA_PIXELS = 87
_ALPHA_IGNORED = 3
# PyWinRT passes COM interfaces in and out as capsules of this name (winrt.runtime.interop.InterfaceCapsule)
_CAPSULE_NAME = b"winrt.interface"
_capsule_pointer = ctypes.PYFUNCTYPE(ctypes.c_void_p, ctypes.py_object, ctypes.c_char_p)(
    ("PyCapsule_GetPointer", ctypes.pythonapi)
)
_new_capsule = ctypes.PYFUNCTYPE(ctypes.py_object, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_void_p)(
    ("PyCapsule_New", ctypes.pythonapi)
)

_dispatcher_queue: DispatcherQueueController | None = None
_compositor: Compositor | None = None
# The graphics device drawing surfaces are made on, and the Direct3D device it draws with, with its immediate context
_graphics: CompositionGraphicsDevice | None = None
_direct3d: tuple[comtypes.IUnknown, comtypes.IUnknown] | None = None
_shutting_down = False
_backdrops: weakref.WeakSet[BackdropWindow] = weakref.WeakSet()


def compositor() -> Compositor:
    global _compositor, _dispatcher_queue
    app = QCoreApplication.instance()
    if app is None or QThread.currentThread() != app.thread():
        raise RuntimeError("The bar compositor must run on the Qt application thread")
    if _shutting_down:
        raise RuntimeError("The bar compositor is shutting down")
    if _compositor is not None:
        return _compositor
    # GetForCurrentThread returns null when absent; its projection stub omits that.
    queue = cast(DispatcherQueue | None, DispatcherQueue.get_for_current_thread())
    if queue is None and _dispatcher_queue is None:
        _dispatcher_queue = create_dispatcher_queue_controller()
    _compositor = Compositor()
    return _compositor


_SHUTDOWN_TIMEOUT_MS = 2000
# DXGI_ERROR_DEVICE_REMOVED, DXGI_ERROR_DEVICE_HUNG, DXGI_ERROR_DEVICE_RESET, D2DERR_RECREATE_TARGET
_DEVICE_LOST_HRESULTS: frozenset[int] = frozenset({0x887A0005, 0x887A0006, 0x887A0007, 0x8899000C})
_SUPPORTED_SURFACE_FORMATS: frozenset[QImage.Format] = frozenset(
    {
        QImage.Format.Format_RGB32,
        QImage.Format.Format_ARGB32,
        QImage.Format.Format_ARGB32_Premultiplied,
    }
)


def drawing_surface(image: QImage) -> CompositionDrawingSurface:
    """A surface of the shared compositor holding image, which has 32 bits per pixel with blue first in memory,
    such as Format_RGB32, for a surface brush."""
    global _direct3d
    width, height = image.width(), image.height()
    if image.isNull() or width <= 0 or height <= 0:
        raise ValueError("Drawing surface image must have positive dimensions")
    if image.format() not in _SUPPORTED_SURFACE_FORMATS:
        raise ValueError(f"Drawing surface requires a 32bpp BGRA QImage format, got {image.format()}")
    # Typed with the DirectX enums of a projection YASB does not install
    surface = _graphics_device().create_drawing_surface(  # pyright: ignore[reportUnknownMemberType]
        Size(width, height),
        _BGRA_PIXELS,
        _ALPHA_IGNORED,
    )
    try:
        interop = _com_interface(surface, ICompositionDrawingSurfaceInterop)
        try:
            texture, offset = interop.BeginDraw(None, IID_ID3D11Texture2D)
        except COMError as error:
            if (error.hresult & 0xFFFFFFFF) not in _DEVICE_LOST_HRESULTS:
                raise
            # The Direct3D device is lost, as after a GPU reset or a driver update: Microsoft's composition interop
            # docs have the app give the graphics device a new one and draw again
            logging.warning("Composition lost its Direct3D device, drawing with a new one", exc_info=True)
            pair = _new_direct3d()
            _com_interface(_graphics_device(), ICompositionGraphicsDeviceInterop).SetRenderingDevice(pair[0])
            _direct3d = pair
            texture, offset = interop.BeginDraw(None, IID_ID3D11Texture2D)
        try:
            bits = image.constBits()
            assert bits is not None and _direct3d is not None
            box = D3D11_BOX(offset.x, offset.y, 0, offset.x + width, offset.y + height, 1)
            UpdateSubresource(_direct3d[1], texture, box, int(bits), image.bytesPerLine())
        finally:
            interop.EndDraw()
    except Exception:
        with contextlib.suppress(OSError):
            surface.close()
        raise
    return surface


def _graphics_device() -> CompositionGraphicsDevice:
    global _graphics, _direct3d
    shared = compositor()
    if _graphics is None:
        interop = _com_interface(shared, ICompositorInterop)
        pair = _new_direct3d()
        _graphics = _winrt_object(interop.CreateGraphicsDevice(pair[0]), CompositionGraphicsDevice)
        _direct3d = pair
    return _graphics


def _new_direct3d() -> tuple[comtypes.IUnknown, comtypes.IUnknown]:
    """A new Direct3D device and its immediate context, which uploads pixels to drawing surfaces."""
    return D3D11CreateDevice()


def _com_interface[T: comtypes.IUnknown](obj: Object, interface: type[T]) -> T:
    """The COM interface *interface* of the PyWinRT object *obj*."""
    capsule = as_interface(obj, uuid.UUID(str(interface._iid_)))  # pyright: ignore[reportPrivateUsage]
    pointer = cast(T, ctypes.cast(_capsule_pointer(capsule, _CAPSULE_NAME), ctypes.POINTER(interface)))
    # A reference of its own, which comtypes releases, as the capsule releases the one it holds
    pointer.AddRef()
    return pointer


def _winrt_object[T: Object](interface: comtypes.IUnknown, kind: type[T]) -> T:
    """The PyWinRT object for a COM interface, handed over in a capsule that holds no reference: wrap_interface
    takes one of its own."""
    pointer = ctypes.cast(interface, ctypes.c_void_p).value
    return wrap_interface(cast(InterfaceCapsule, _new_capsule(pointer, _CAPSULE_NAME, None)), kind)


def shutdown_composition() -> None:
    """After all bars close, finish the shared runtime; safe when never initialized."""
    global _compositor, _dispatcher_queue, _graphics, _direct3d, _shutting_down
    if _shutting_down or (
        _compositor is None and _dispatcher_queue is None and _graphics is None and _direct3d is None and not _backdrops
    ):
        return
    app = QCoreApplication.instance()
    if app is None or QThread.currentThread() != app.thread():
        raise RuntimeError("The bar compositor must shut down on the Qt application thread")
    _shutting_down = True
    for backdrop in list(_backdrops):
        try:
            backdrop.close()
        except OSError:
            logging.exception("Could not close a backdrop window during shutdown")
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    if _graphics is not None:
        try:
            _graphics.close()
        except OSError:
            logging.exception("Could not close the composition graphics device")
        finally:
            _graphics = None
    _direct3d = None
    if _compositor is not None:
        try:
            _compositor.close()
        except OSError:
            logging.exception("Could not close the shared bar compositor")
        finally:
            _compositor = None
    if _dispatcher_queue is not None:
        loop: QEventLoop | None = None
        callback_lock = threading.Lock()
        done_waiting = False
        try:
            # A current-thread queue cannot finish shutdown if we block its message
            # pump. A short nested Qt loop also works from aboutToQuit.
            operation = _dispatcher_queue.shutdown_queue_async()
            loop = QEventLoop()
            timed_out = False

            def completed(_operation: IAsyncAction, _status: AsyncStatus) -> None:
                # Completion can arrive before exec(), after timeout, or on a WinRT
                # threadpool thread concurrently with main-thread exit. Guard loop
                # access so a late callback never touches a dead or out-of-scope loop.
                with callback_lock:
                    if done_waiting or loop is None or sip.isdeleted(loop):
                        return
                    try:
                        QMetaObject.invokeMethod(loop, "quit", Qt.ConnectionType.QueuedConnection)
                    except RuntimeError:
                        pass

            def on_timeout() -> None:
                nonlocal timed_out
                timed_out = True
                if loop is not None and not sip.isdeleted(loop):
                    loop.quit()

            operation.completed = completed
            if operation.status == AsyncStatus.STARTED:
                flags = QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents
                deadline = time.monotonic() + _SHUTDOWN_TIMEOUT_MS / 1000.0
                timeout = QTimer()
                timeout.setSingleShot(True)
                timeout.timeout.connect(on_timeout)
                timeout.start(_SHUTDOWN_TIMEOUT_MS)
                try:
                    # Re-enter while still STARTED so a stale queued app.exit() cannot abort wait early.
                    # If Qt's quitNow flag is set, loop.exec() returns -1 without pumping, so fall back to processEvents.
                    while operation.status == AsyncStatus.STARTED and not timed_out:
                        remaining_ms = int((deadline - time.monotonic()) * 1000)
                        if remaining_ms <= 0:
                            timed_out = True
                            break
                        if loop.exec(flags) == -1:
                            while operation.status == AsyncStatus.STARTED and not timed_out:
                                remaining_ms = int((deadline - time.monotonic()) * 1000)
                                if remaining_ms <= 0:
                                    timed_out = True
                                    break
                                QCoreApplication.processEvents(flags, min(remaining_ms, 50))
                                if operation.status == AsyncStatus.STARTED and not timed_out:
                                    time.sleep(0.005)
                finally:
                    timeout.stop()
            if operation.status != AsyncStatus.STARTED:
                operation.get_results()
            else:
                logging.warning("Timed out waiting for bar dispatcher queue shutdown")
        except OSError:
            logging.exception("Could not shut down the bar dispatcher queue")
        finally:
            with callback_lock:
                done_waiting = True
                dead_loop = loop
                loop = None
            if dead_loop is not None and not sip.isdeleted(dead_loop):
                sip.delete(dead_loop)
            _dispatcher_queue = None


# DWMWA_USE_HOSTBACKDROPBRUSH, which the blur behind bars and popups needs, is there from Windows 11 (build 22000) on
HOST_BACKDROP_BUILD = 22000


def host_backdrop_supported() -> bool:
    """Whether this Windows gives windows the host backdrop brushes the blur behind bars and popups is drawn with."""
    return sys.getwindowsversion().build >= HOST_BACKDROP_BUILD


class BackdropWindow(QObject):
    """A click-through composition surface kept immediately behind its Qt window."""

    def __init__(self, window: QWindow) -> None:
        super().__init__(window)
        self._window = window
        self.bar_hwnd = int(window.winId())
        self.closed = False
        self._syncing = False
        self._area = QRectF()
        self._shapes: list[tuple[QRectF, float]] = []
        self._path = ""
        self._last_render: tuple[object, ...] | None = None
        self._has_region = False
        self._visuals: list[tuple[SpriteVisual, CompositionRoundedRectangleGeometry]] = []
        self._update_timer = QTimer(self)
        self._update_timer.setSingleShot(True)
        self._update_timer.timeout.connect(self._update)
        self.hwnd = 0
        brush: CompositionBackdropBrush | None = None
        root: ContainerVisual | None = None
        target: DesktopWindowTarget | None = None
        try:
            self.hwnd = CreateWindowEx(
                WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_NOREDIRECTIONBITMAP | WS_EX_LAYERED | WS_EX_TRANSPARENT,
                _window_class(),
                None,
                WS_POPUP,
                0,
                0,
                0,
                0,
                None,
                None,
                GetModuleHandle(None),
                None,
            )
            if not self.hwnd:
                raise ctypes.WinError(GetLastError())
            # A layered, transparent window passes mouse input through even in its visual gaps.
            if not user32.SetLayeredWindowAttributes(self.hwnd, 0, 255, LWA_ALPHA):
                raise ctypes.WinError(GetLastError())
            enabled = wintypes.BOOL(True)
            result = DwmSetWindowAttribute(
                self.hwnd, DWMWA_USE_HOSTBACKDROPBRUSH, ctypes.byref(enabled), ctypes.sizeof(enabled)
            )
            if result:
                raise OSError(f"Enabling host backdrop brushes failed: {result & 0xFFFFFFFF:#010x}")
            shared = compositor()
            brush = shared.create_host_backdrop_brush()
            root = shared.create_container_visual()
            root.clip = shared.create_inset_clip()
            root.opacity = window.opacity()
            target = create_desktop_window_target(shared, self.hwnd)
            target.root = root
            self._brush = brush
            self._root = root
            self._target = target
        except Exception:
            self.closed = True
            if target is not None:
                with contextlib.suppress(OSError):
                    target.root = None  # pyright: ignore[reportAttributeAccessIssue]
                with contextlib.suppress(OSError):
                    target.close()
            if root is not None:
                with contextlib.suppress(OSError):
                    root.close()
            if brush is not None:
                with contextlib.suppress(OSError):
                    brush.close()
            if self.hwnd:
                DestroyWindow(self.hwnd)
                self.hwnd = 0
            self.setParent(None)
            self.deleteLater()
            raise
        window_message(WM_WINDOWPOSCHANGED, self._window_pos_changed)
        window.installEventFilter(self)
        window.opacityChanged.connect(self.set_opacity)
        window.destroyed.connect(self.close)
        _backdrops.add(self)
        self.follow()

    def set_shapes(self, area: QRectF, shapes: list[tuple[QRectF, float]], path: str = "") -> None:
        if self.closed:
            return
        self._area = QRectF(area)
        self._shapes = [(QRectF(rect), radius) for rect, radius in shapes]
        self._path = path
        self._update_timer.start()

    @override
    def eventFilter(self, watched: QObject | None, event: QEvent | None) -> bool:
        if watched is self._window and event is not None and event.type() == QEvent.Type.DevicePixelRatioChange:
            self.follow()
        return False

    def _update(self) -> None:
        if self.closed:
            return
        self._sync_geometry()
        try:
            self._render_shapes()
        except OSError, ValueError, RuntimeError:
            logging.exception("Could not update the bar backdrop")

    def _render_shapes(self) -> None:
        area = self._area
        scale = self._window.devicePixelRatio()
        bounds = wintypes.RECT()
        if not GetWindowRect(self.bar_hwnd, ctypes.byref(bounds)):
            return
        width, height = bounds.right - bounds.left, bounds.bottom - bounds.top
        key = (
            area.getRect(),
            tuple((rect.getRect(), radius) for rect, radius in self._shapes),
            self._path,
            scale,
            width,
            height,
        )
        if key == self._last_render:
            return
        if self._path:
            region = svg_region(self._path, area, width, height, scale)
            if not user32.SetWindowRgn(self.hwnd, region, True):
                error = ctypes.WinError(GetLastError())
                DeleteObject(region)
                raise error
            self._has_region = True
            self._root.offset = (0, 0, 0)
            self._root.size = (width, height)
            shapes = [(QRectF(0, 0, width / scale, height / scale), 0.0)]
        else:
            if self._has_region:
                user32.SetWindowRgn(self.hwnd, None, True)
                self._has_region = False
            self._root.offset = (area.x() * scale, area.y() * scale, 0)
            self._root.size = (area.width() * scale, area.height() * scale)
            shapes = self._shapes
        while len(self._visuals) > len(shapes):
            sprite, geometry = self._visuals.pop()
            self._root.children.remove(sprite)
            self._close_visual(sprite, geometry)
        for index, (rect, radius) in enumerate(shapes):
            if index == len(self._visuals):
                sprite = compositor().create_sprite_visual()
                sprite.brush = self._brush
                geometry = compositor().create_rounded_rectangle_geometry()
                sprite.clip = compositor().create_geometric_clip(geometry)
                self._visuals.append((sprite, geometry))
                self._root.children.insert_at_top(sprite)
            sprite, geometry = self._visuals[index]
            sprite.offset = (rect.x() * scale, rect.y() * scale, 0)
            sprite.size = (rect.width() * scale, rect.height() * scale)
            geometry.size = sprite.size
            # Capped like a Qt Quick Rectangle's radius
            corner = max(0.0, min(radius, rect.width() / 2, rect.height() / 2)) * scale
            geometry.corner_radius = (corner, corner)
        self._last_render = key

    @staticmethod
    def _close_visual(sprite: SpriteVisual, geometry: CompositionRoundedRectangleGeometry) -> None:
        clip = None
        with contextlib.suppress(OSError, AttributeError):
            clip = sprite.clip
            sprite.clip = None  # pyright: ignore[reportAttributeAccessIssue]
        if clip is not None:
            with contextlib.suppress(OSError):
                clip.close()
        with contextlib.suppress(OSError):
            geometry.close()
        with contextlib.suppress(OSError):
            sprite.close()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        _backdrops.discard(self)
        self._update_timer.stop()
        if not sip.isdeleted(self._window):
            self._window.removeEventFilter(self)
        remove_window_message(WM_WINDOWPOSCHANGED, self._window_pos_changed)
        try:
            try:
                # The WinRT setter accepts null, although the projection's stub does not.
                self._target.root = None  # pyright: ignore[reportAttributeAccessIssue]
            except OSError:
                logging.exception("Could not detach the backdrop target root")
            try:
                self._target.close()
            except OSError:
                logging.exception("Could not close the backdrop window target")
            try:
                self._root.children.remove_all()
            except OSError:
                logging.exception("Could not clear backdrop visuals")
            for sprite, geometry in self._visuals:
                self._close_visual(sprite, geometry)
            self._visuals.clear()
            try:
                self._root.close()
            except OSError:
                logging.exception("Could not close the backdrop root visual")
            try:
                self._brush.close()
            except OSError:
                logging.exception("Could not close the backdrop brush")
        finally:
            DestroyWindow(self.hwnd)
            self.deleteLater()

    def _window_pos_changed(self, hwnd: int, *_: int) -> None:
        if hwnd == self.bar_hwnd:
            self.follow()

    def follow(self) -> None:
        if self.closed:
            return
        self._sync_geometry()
        self._update_timer.start()

    def _sync_geometry(self) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            rect = wintypes.RECT()
            if not GetWindowRect(self.bar_hwnd, ctypes.byref(rect)):
                return
            topmost = bool(GetWindowLongPtr(self.bar_hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST)
            if topmost != bool(GetWindowLongPtr(self.hwnd, GWL_EXSTYLE) & WS_EX_TOPMOST):
                SetWindowPos(
                    self.hwnd,
                    HWND_TOPMOST if topmost else HWND_NOTOPMOST,
                    0,
                    0,
                    0,
                    0,
                    SWP_NOACTIVATE | SWP_NOMOVE | SWP_NOSIZE,
                )
            visible = IsWindowVisible(self.bar_hwnd)
            current = wintypes.RECT()
            GetWindowRect(self.hwnd, ctypes.byref(current))
            if (
                bytes(rect) == bytes(current)
                and visible == IsWindowVisible(self.hwnd)
                and GetWindow(self.hwnd, GW_HWNDPREV) == self.bar_hwnd
            ):
                return
            flags = SWP_NOACTIVATE | (SWP_SHOWWINDOW if visible else SWP_HIDEWINDOW)
            if not SetWindowPos(
                self.hwnd, self.bar_hwnd, rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top, flags
            ):
                logging.warning("Could not position the backdrop window: %d", GetLastError())
        finally:
            self._syncing = False

    def set_opacity(self, opacity: float) -> None:
        if not self.closed:
            try:
                self._root.opacity = opacity
            except OSError:
                logging.exception("Could not update the backdrop opacity")


@cache
def _window_class() -> str:
    procedure = ctypes.cast(user32.DefWindowProcW, ctypes.c_void_p).value
    assert procedure is not None
    window_class = WNDCLASS(
        lpfnWndProc=WNDPROC(procedure),
        hInstance=GetModuleHandle(None),
        lpszClassName=BACKDROP_WINDOW_CLASS,
    )
    if not user32.RegisterClassW(ctypes.byref(window_class)):
        raise ctypes.WinError(GetLastError())
    return BACKDROP_WINDOW_CLASS
