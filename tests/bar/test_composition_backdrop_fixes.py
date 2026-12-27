# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

from __future__ import annotations

import time
import weakref
from collections.abc import Iterator
from ctypes import COMError
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PyQt6.QtCore import QEvent, QObject
from PyQt6.QtGui import QColor, QGuiApplication, QImage, QWindow
from PyQt6.QtQuick import QQuickItem, QQuickWindow
from winrt.windows.foundation import AsyncStatus

from core.bar import backdrop as backdrop_mod
from core.bar.backdrop import Backdrop
from core.bar.window import BarWindow
from core.services.wallpapers import engine as wp_engine_mod
from core.services.wallpapers.engine import WallpaperEngine
from core.utils.win32 import composition as comp_mod
from core.utils.win32.composition import BackdropWindow


@pytest.fixture(autouse=True)
def _isolate_composition_globals(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(comp_mod, "_compositor", None)
    monkeypatch.setattr(comp_mod, "_dispatcher_queue", None)
    monkeypatch.setattr(comp_mod, "_graphics", None)
    monkeypatch.setattr(comp_mod, "_direct3d", None)
    monkeypatch.setattr(comp_mod, "_shutting_down", False)
    monkeypatch.setattr(comp_mod, "_backdrops", weakref.WeakSet())
    yield


def test_t02_1_create_graphics_device_failure_does_not_publish_direct3d(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_pair = (object(), object())
    monkeypatch.setattr(comp_mod, "_compositor", object())
    monkeypatch.setattr(comp_mod, "D3D11CreateDevice", lambda: fake_pair)

    class FailingInterop:
        def CreateGraphicsDevice(self, _dev: Any) -> Any:
            raise COMError(-2005270523, "DXGI_ERROR_DEVICE_REMOVED", (None, None, None, 0, None))

    monkeypatch.setattr(comp_mod, "_com_interface", lambda _obj, _iface: FailingInterop())

    with pytest.raises(COMError):
        comp_mod._graphics_device()

    assert comp_mod._graphics is None
    assert comp_mod._direct3d is None


def test_t02_1_set_rendering_device_failure_keeps_direct3d_synced_and_closes_surface(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    pair1 = ("DEV1", "CTX1")
    pair2 = ("DEV2", "CTX2")
    closed_surfaces: list[bool] = []

    class FakeSurface:
        def close(self) -> None:
            closed_surfaces.append(True)

    class FakeGraphics:
        def create_drawing_surface(self, *_args: Any) -> FakeSurface:
            return FakeSurface()

    class FailingDrawInterop:
        def BeginDraw(self, *_args: Any) -> Any:
            raise COMError(-2005270523, "DXGI_ERROR_DEVICE_REMOVED", (None, None, None, 0, None))

    class FailingGfxInterop:
        def SetRenderingDevice(self, _dev: Any) -> None:
            raise COMError(-2005270523, "SetRenderingDevice failed", (None, None, None, 0, None))

    monkeypatch.setattr(comp_mod, "_compositor", object())
    monkeypatch.setattr(comp_mod, "_graphics", FakeGraphics())
    monkeypatch.setattr(comp_mod, "_direct3d", pair1)
    monkeypatch.setattr(comp_mod, "D3D11CreateDevice", lambda: pair2)

    def fake_com_interface(obj: Any, iface: Any) -> Any:
        if iface is comp_mod.ICompositionDrawingSurfaceInterop:
            return FailingDrawInterop()
        return FailingGfxInterop()

    monkeypatch.setattr(comp_mod, "_com_interface", fake_com_interface)

    image = QImage(4, 4, QImage.Format.Format_RGB32)
    image.fill(QColor("#112233"))

    with pytest.raises(COMError):
        comp_mod.drawing_surface(image)

    assert comp_mod._direct3d == pair1
    assert closed_surfaces == [True]


def test_t02_1_shutdown_clears_direct3d_even_when_graphics_is_none(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(comp_mod, "_direct3d", ("DEV1", "CTX1"))
    comp_mod.shutdown_composition()
    assert comp_mod._direct3d is None
    assert comp_mod._shutting_down is True


def test_t02_2_shutdown_sets_flag_before_backdrops_and_isolates_oserror(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class FirstBackdrop:
        def close(self) -> None:
            events.append(f"bd1_shutting_down={comp_mod._shutting_down}")
            raise OSError("RO_E_CLOSED")

    class SecondBackdrop:
        def close(self) -> None:
            events.append(f"bd2_shutting_down={comp_mod._shutting_down}")

    class FakeClosable:
        def __init__(self, name: str) -> None:
            self.name = name

        def close(self) -> None:
            events.append(f"{self.name}_closed")

    class FakeOp:
        status = AsyncStatus.COMPLETED
        completed: Any = None

        def get_results(self) -> None:
            events.append("dq_results")

    class FakeDq:
        def shutdown_queue_async(self) -> FakeOp:
            events.append("dq_shutdown")
            return FakeOp()

    bd1 = FirstBackdrop()
    bd2 = SecondBackdrop()
    comp_mod._backdrops.add(cast(Any, bd1))
    comp_mod._backdrops.add(cast(Any, bd2))
    monkeypatch.setattr(comp_mod, "_graphics", FakeClosable("graphics"))
    monkeypatch.setattr(comp_mod, "_direct3d", ("DEV", "CTX"))
    monkeypatch.setattr(comp_mod, "_compositor", FakeClosable("compositor"))
    monkeypatch.setattr(comp_mod, "_dispatcher_queue", FakeDq())

    comp_mod.shutdown_composition()

    assert "bd1_shutting_down=True" in events
    assert "bd2_shutting_down=True" in events
    assert "graphics_closed" in events
    assert "compositor_closed" in events
    assert "dq_shutdown" in events
    assert "dq_results" in events
    assert comp_mod._graphics is None
    assert comp_mod._direct3d is None
    assert comp_mod._compositor is None
    assert comp_mod._dispatcher_queue is None


def test_t02_2_backdrop_window_close_isolates_winrt_oserrors_and_destroys_hwnd(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    class FakeChildren:
        def remove_all(self) -> None:
            calls.append("remove_all")
            raise OSError("remove_all failed")

    class FakeTarget:
        @property
        def root(self) -> Any:
            return None

        @root.setter
        def root(self, value: Any) -> None:
            if value is None:
                calls.append("target_detach_root")
                raise OSError("RO_E_CLOSED")

        def close(self) -> None:
            calls.append("target_close")
            raise OSError("RO_E_CLOSED")

    class FakeRoot:
        children = FakeChildren()
        clip: Any = None
        opacity: float = 1.0

        def close(self) -> None:
            calls.append("root_close")
            raise OSError("RO_E_CLOSED")

    class FakeBrush:
        def close(self) -> None:
            calls.append("brush_close")
            raise OSError("RO_E_CLOSED")

    class FakeCompositor:
        def create_host_backdrop_brush(self) -> FakeBrush:
            return FakeBrush()

        def create_container_visual(self) -> FakeRoot:
            return FakeRoot()

        def create_inset_clip(self) -> object:
            return object()

    monkeypatch.setattr(comp_mod, "CreateWindowEx", lambda *_a: 4242)
    monkeypatch.setattr(comp_mod, "_window_class", lambda: "FakeClass")
    monkeypatch.setattr(comp_mod, "user32", SimpleNamespace(SetLayeredWindowAttributes=lambda *_a: 1))
    monkeypatch.setattr(comp_mod, "DwmSetWindowAttribute", lambda *_a: 0)
    monkeypatch.setattr(comp_mod, "compositor", lambda: FakeCompositor())
    monkeypatch.setattr(comp_mod, "create_desktop_window_target", lambda _c, _h: FakeTarget())
    monkeypatch.setattr(comp_mod, "window_message", lambda *_a: None)
    monkeypatch.setattr(comp_mod, "remove_window_message", lambda *_a: None)
    monkeypatch.setattr(comp_mod, "DestroyWindow", lambda hwnd: calls.append(f"destroy:{hwnd}"))
    monkeypatch.setattr(BackdropWindow, "follow", lambda _self: None)

    parent = QWindow()
    try:
        bw = BackdropWindow(parent)
        bw.close()
        assert bw.closed is True
        assert calls == [
            "target_detach_root",
            "target_close",
            "remove_all",
            "root_close",
            "brush_close",
            "destroy:4242",
        ]
    finally:
        parent.deleteLater()


def test_t02_3_stalled_dispatcher_queue_times_out_and_clears_global(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    get_results_called: list[bool] = []

    class StalledOp:
        status = AsyncStatus.STARTED
        completed: Any = None

        def get_results(self) -> None:
            get_results_called.append(True)

    class StalledDq:
        def shutdown_queue_async(self) -> StalledOp:
            return StalledOp()

    monkeypatch.setattr(comp_mod, "_dispatcher_queue", StalledDq())
    monkeypatch.setattr(comp_mod, "_SHUTDOWN_TIMEOUT_MS", 80)

    start = time.monotonic()
    comp_mod.shutdown_composition()
    elapsed = time.monotonic() - start

    assert elapsed < 1.0
    assert get_results_called == []
    assert comp_mod._dispatcher_queue is None


def test_t02_3_dispatcher_queue_oserror_still_clears_global(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FailingDq:
        def shutdown_queue_async(self) -> Any:
            raise OSError("queue shutdown failed")

    monkeypatch.setattr(comp_mod, "_dispatcher_queue", FailingDq())
    comp_mod.shutdown_composition()
    assert comp_mod._dispatcher_queue is None


def test_t02_3_wallpaper_engine_catches_compositor_runtime_error_during_shutdown(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    destroyed: list[int] = []
    finished: list[str] = []
    closed: list[bool] = []

    monkeypatch.setattr(wp_engine_mod, "_engines", {})
    monkeypatch.setattr(wp_engine_mod, "_window_class", lambda: "FakeWPClass")
    monkeypatch.setattr(wp_engine_mod, "CreateWindowEx", lambda *_a: 7777)
    monkeypatch.setattr(wp_engine_mod, "DestroyWindow", lambda hwnd: destroyed.append(hwnd) or True)
    monkeypatch.setattr(
        wp_engine_mod,
        "compositor",
        lambda: (_ for _ in ()).throw(RuntimeError("The bar compositor is shutting down")),
    )

    eng = WallpaperEngine("next.png", "fade", 100)
    eng.finished.connect(finished.append)
    eng.closed.connect(lambda: closed.append(True))

    img = QImage(8, 8, QImage.Format.Format_RGB32)
    img.fill(QColor("#000000"))
    eng._on_images_loaded([img], [img])

    assert eng._closed is True
    assert finished == ["next.png"]
    assert closed == [True]
    assert destroyed == [7777]


def test_t02_4_create_window_failure_leaves_no_zombie_child(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(comp_mod, "_window_class", lambda: "FakeClass")
    monkeypatch.setattr(comp_mod, "CreateWindowEx", lambda *_a: 0)
    monkeypatch.setattr(comp_mod, "GetLastError", lambda: 1400)

    parent = QWindow()
    try:
        with pytest.raises(OSError):
            BackdropWindow(parent)
        assert parent.findChildren(BackdropWindow) == []
    finally:
        parent.deleteLater()


def test_t02_4_winrt_init_failure_closes_partial_objects_before_destroy_window(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    class FakeBrush:
        def close(self) -> None:
            order.append("brush_close")

    class FakeRoot:
        clip: Any = None
        opacity: float = 1.0

        def close(self) -> None:
            order.append("root_close")

    class FakeTarget:
        @property
        def root(self) -> Any:
            return None

        @root.setter
        def root(self, _value: Any) -> None:
            raise OSError("set root failed")

        def close(self) -> None:
            order.append("target_close")

    class FakeCompositor:
        def create_host_backdrop_brush(self) -> FakeBrush:
            return FakeBrush()

        def create_container_visual(self) -> FakeRoot:
            return FakeRoot()

        def create_inset_clip(self) -> object:
            return object()

    monkeypatch.setattr(comp_mod, "_window_class", lambda: "FakeClass")
    monkeypatch.setattr(comp_mod, "CreateWindowEx", lambda *_a: 5555)
    monkeypatch.setattr(comp_mod, "user32", SimpleNamespace(SetLayeredWindowAttributes=lambda *_a: 1))
    monkeypatch.setattr(comp_mod, "DwmSetWindowAttribute", lambda *_a: 0)
    monkeypatch.setattr(comp_mod, "compositor", lambda: FakeCompositor())
    monkeypatch.setattr(comp_mod, "create_desktop_window_target", lambda _c, _h: FakeTarget())
    monkeypatch.setattr(comp_mod, "DestroyWindow", lambda hwnd: order.append(f"destroy:{hwnd}"))

    parent = QWindow()
    try:
        with pytest.raises(OSError, match="set root failed"):
            BackdropWindow(parent)
        assert parent.findChildren(BackdropWindow) == []
        assert order == ["target_close", "root_close", "brush_close", "destroy:5555"]
    finally:
        parent.deleteLater()


def test_t02_5_backdrop_retries_after_errors_and_detaches_on_none_window(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[Any] = []
    attempt = 0

    class FakeBackdropWindow(QObject):
        def __init__(self, win: QWindow) -> None:
            nonlocal attempt
            super().__init__(win)
            attempt += 1
            if attempt == 1:
                self.setParent(None)
                raise OSError("transient DWM error")
            if attempt == 2:
                self.setParent(None)
                raise RuntimeError("The bar compositor is shutting down")
            self.closed = False
            self.shapes: list[Any] = []
            created.append(self)

        def set_shapes(self, area: Any, shapes: Any) -> None:
            self.shapes.append((area, shapes))

        def set_opacity(self, _opacity: float) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    class FakeBar(BarWindow):
        def __init__(self) -> None:
            QQuickWindow.__init__(self)
            self.name = "test-bar"
            self.config = cast(Any, SimpleNamespace(backdrop=True))

    monkeypatch.setattr(backdrop_mod, "BackdropWindow", FakeBackdropWindow)
    monkeypatch.setattr(backdrop_mod, "host_backdrop_supported", lambda: True)

    bar = FakeBar()
    popup = QQuickWindow()
    item = QQuickItem(popup.contentItem())
    item.setWidth(100)
    item.setHeight(50)
    bd = Backdrop()
    try:
        bd.bar = bar
        bd.item = item  # attempt 1 -> OSError; must NOT latch _window
        assert bd._window is None
        assert bd._backdrop_window is None

        bd._attach()  # attempt 2 -> RuntimeError; must NOT latch _window
        assert bd._window is None
        assert bd._backdrop_window is None

        bd._attach()  # attempt 3 -> succeeds
        assert bd._window is popup
        assert len(created) == 1
        assert bd._backdrop_window is created[0]
        assert not created[0].closed

        # Detaching item from window must close _backdrop_window and clear _window
        item.setParentItem(None)
        assert created[0].closed is True
        assert bd._window is None
        assert bd._backdrop_window is None

        # Replacing item disconnects prior item's windowChanged
        item2 = QQuickItem(popup.contentItem())
        bd.item = item2
        assert len(created) == 2
        old_bw = created[1]
        # Re-parenting old item must not re-trigger attach on bd
        item.setParentItem(popup.contentItem())
        assert bd._backdrop_window is old_bw
        assert not old_bw.closed
        item2.setParentItem(None)
        assert old_bw.closed is True
    finally:
        bd._detach()
        popup.deleteLater()
        bar.deleteLater()


def test_t02_6_shutdown_composition_flushes_deferred_delete_after_closing_backdrops(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class FakeBackdrop:
        def close(self) -> None:
            events.append("backdrop_close")

    real_send = comp_mod.QCoreApplication.sendPostedEvents

    def tracked_send(receiver: Any, event_type: int = 0) -> None:
        if event_type == QEvent.Type.DeferredDelete.value:
            events.append("flush_deferred_delete")
        real_send(receiver, event_type)

    bd = FakeBackdrop()
    comp_mod._backdrops.add(cast(Any, bd))
    monkeypatch.setattr(comp_mod.QCoreApplication, "sendPostedEvents", staticmethod(tracked_send))

    comp_mod.shutdown_composition()
    assert events == ["backdrop_close", "flush_deferred_delete"]
