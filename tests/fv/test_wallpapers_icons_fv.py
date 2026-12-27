# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

"""Formal verification regression tests for wallpapers-and-icon-services."""

from __future__ import annotations

import ctypes
import threading
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QColor, QGuiApplication, QImage

from core.services.wallpapers import engine as engine_mod
from core.services.wallpapers import manager as manager_mod
from core.services.wallpapers.engine import WallpaperEngine, _window_procedure
from core.services.wallpapers.manager import WallpaperManager
from core.utils.icons import convert
from core.utils.icons import service as icon_service
from core.utils.icons.service import IconService, _Icon, _Key
from core.utils.icons.sources import WindowIcon
from core.utils.win32.constants import WM_DESTROY
from tests.support.qt import wait


class _FakeDesktop:
    def __init__(self, shown: str) -> None:
        self.shown = shown
        self.set: list[tuple[str | None, str]] = []

    def GetWallpaper(self, _monitor: str | None) -> str:
        return self.shown

    def SetWallpaper(self, monitor: str | None, path: str) -> None:
        self.set.append((monitor, Path(path).name))
        if monitor is None:
            self.shown = path


class _FakeLoader(QObject):
    loaded = pyqtSignal(object, object)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__()
        self.started = False
        self.waited = False

    def start(self) -> None:
        self.started = True

    def wait(self) -> bool:
        self.waited = True
        return True


def _sample_frame() -> list[QImage]:
    img = QImage(32, 18, QImage.Format.Format_RGB32)
    img.fill(QColor("#123456"))
    return [img]


def _solid_qimage(color: tuple[int, int, int, int], size: int = 16) -> QImage:
    img = QImage(size, size, QImage.Format.Format_RGBA8888)
    img.fill(QColor(*color))
    return img


def _wait_until(predicate: Any, timeout_ms: int = 3000) -> bool:
    for _ in range(max(1, timeout_ms // 10)):
        if predicate():
            return True
        wait(10)
    return bool(predicate())


@pytest.fixture
def wp_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, qapp: QGuiApplication) -> dict[str, Any]:
    path = tmp_path / "wall.png"
    img = QImage(32, 18, QImage.Format.Format_RGB32)
    img.fill(QColor("#ff0000"))
    assert img.save(str(path))

    desktop = _FakeDesktop(str(path))
    show_calls: list[WallpaperEngine] = []
    destroyed_hwnds: list[int] = []
    loaders: list[_FakeLoader] = []

    def make_loader(*args: Any, **kwargs: Any) -> _FakeLoader:
        loader = _FakeLoader(*args, **kwargs)
        loaders.append(loader)
        return loader

    def fake_show(self: WallpaperEngine, _old: list[QImage], _new: list[QImage]) -> None:
        show_calls.append(self)

    monkeypatch.setattr(manager_mod, "_desktop_wallpaper", lambda: desktop)
    monkeypatch.setattr(WallpaperManager, "_engine", None)
    monkeypatch.setattr(engine_mod, "_engines", {})
    monkeypatch.setattr(engine_mod, "_window_class", lambda: "FakeTransitionClass")
    monkeypatch.setattr(engine_mod, "CreateWindowEx", lambda *_a, **_k: 5555)
    monkeypatch.setattr(engine_mod, "DestroyWindow", lambda h: (destroyed_hwnds.append(h), True)[1])
    monkeypatch.setattr(engine_mod, "DefWindowProc", lambda *_a: 0)
    monkeypatch.setattr(engine_mod, "_attach_to_workerw", lambda _h: [(0, 0, 32, 18, 1.0)])
    monkeypatch.setattr(engine_mod, "_ImageLoader", make_loader)
    monkeypatch.setattr(WallpaperEngine, "_show", fake_show)

    return {
        "desktop": desktop,
        "path": str(path),
        "show_calls": show_calls,
        "destroyed_hwnds": destroyed_hwnds,
        "loaders": loaders,
    }


def test_wall03_images_loaded_after_wm_destroy_skips_show_and_still_commits(wp_env: dict[str, Any]) -> None:
    """WALL-03: _on_images_loaded racing ahead of 0ms _destroy_timer must never call _show() on destroyed HWND."""
    desktop: _FakeDesktop = wp_env["desktop"]
    show_calls: list[WallpaperEngine] = wp_env["show_calls"]
    path: str = wp_env["path"]

    assert WallpaperManager.set_wallpaper(path, transition="circle", duration_ms=100)
    engine = WallpaperManager._engine
    assert isinstance(engine, WallpaperEngine)

    # Explorer destroys the transition HWND; 0ms _destroy_timer has not fired yet.
    _window_procedure(engine.hwnd, WM_DESTROY, 0, 0)
    assert engine._window_destroyed is True
    assert engine._destroy_timer.isActive()

    # _ImageLoader.loaded arrives before _destroy_timer fires.
    engine._on_images_loaded(_sample_frame(), _sample_frame())
    assert show_calls == []
    assert not engine._finish_timer.isActive()

    # Once the 0ms destroy timer runs, the wallpaper still commits and engine closes cleanly.
    wait(40)
    assert desktop.set == [(None, "wall.png")]
    assert WallpaperManager._engine is None


def test_wall03_wm_destroy_during_attach_skips_spawning_loader(
    wp_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """WALL-03: synchronous WM_DESTROY during _attach_to_workerw prevents spawning _ImageLoader."""
    desktop: _FakeDesktop = wp_env["desktop"]
    loaders: list[_FakeLoader] = wp_env["loaders"]
    path: str = wp_env["path"]

    def destroying_attach(hwnd: int) -> list[tuple[int, int, int, int, float]]:
        _window_procedure(hwnd, WM_DESTROY, 0, 0)
        return [(0, 0, 32, 18, 1.0)]

    monkeypatch.setattr(engine_mod, "_attach_to_workerw", destroying_attach)

    assert WallpaperManager.set_wallpaper(path, transition="circle", duration_ms=100)
    assert loaders == []

    wait(40)
    assert desktop.set == [(None, "wall.png")]
    assert WallpaperManager._engine is None


def test_icon02_emit_runtime_error_resets_change_and_prune_pending(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ICON-02: RuntimeError from signal emit resets _change_pending / _prune_pending so service never wedges."""
    monkeypatch.setattr(icon_service, "CoInitialize", lambda: 0)
    monkeypatch.setattr(icon_service, "CoUninitialize", lambda: None)

    color = [(220, 20, 20, 255)]
    return_none = [False]
    monkeypatch.setattr(icon_service, "_owner_and_title", lambda _src: (111, None))

    def fake_load(_key: _Key) -> _Icon | None:
        if return_none[0]:
            return None
        return _Icon(_solid_qimage(color[0]), 111, None, True)

    monkeypatch.setattr(icon_service, "_load", fake_load)

    svc = IconService()
    try:
        real_icon_loaded = svc._icon_loaded
        real_prune_requested = svc._prune_requested
        first_icon_emit = threading.Event()
        first_prune_emit = threading.Event()

        class FlakyIconSignal:
            def emit(self) -> None:
                first_icon_emit.set()
                setattr(svc, "_icon_loaded", real_icon_loaded)
                raise RuntimeError("transient deleted signal")

        class FlakyPruneSignal:
            def emit(self) -> None:
                first_prune_emit.set()
                setattr(svc, "_prune_requested", real_prune_requested)
                raise RuntimeError("transient deleted prune signal")

        # 1. Flaky _icon_loaded.emit() must reset _change_pending to False.
        setattr(svc, "_icon_loaded", FlakyIconSignal())
        svc.get_icon(WindowIcon(8001), 16, 1.0)
        assert first_icon_emit.wait(timeout=3.0)
        assert _wait_until(lambda: not svc._change_pending)

        # Next load with a different color must still emit icons_changed and bump revision.
        revisions: list[int] = []
        svc.icons_changed.connect(lambda: revisions.append(svc.revision))
        color[0] = (20, 180, 20, 255)
        svc.get_icon(WindowIcon(8001), 16, 1.0)
        with svc._lock:
            svc._enqueue(_Key(WindowIcon(8001), 16, False), icon_service._Priority.SHOWN)
        assert _wait_until(lambda: len(revisions) == 1)

        # 2. Flaky _prune_requested.emit() on null-load eviction must reset _prune_pending to False.
        svc._prune_requested = FlakyPruneSignal()  # type: ignore[assignment]
        return_none[0] = True
        with svc._lock:
            svc._enqueue(_Key(WindowIcon(8001), 16, False), icon_service._Priority.SHOWN)
        assert first_prune_emit.wait(timeout=3.0)
        assert _wait_until(lambda: not svc._prune_pending)
    finally:
        svc._stop()


def test_icon01_hicon_to_image_handles_top_down_dib_and_null_handles(monkeypatch: pytest.MonkeyPatch) -> None:
    """ICON-01: hicon_to_image normalizes negative bmHeight, rejects invalid sizes, and checks hbmColor/hbmMask."""
    deleted: list[int] = []
    released_dcs: list[int] = []
    getdibits_calls: list[int] = []

    monkeypatch.setattr(convert, "DeleteObject", lambda h: (deleted.append(h), True)[1])
    monkeypatch.setattr(convert, "ReleaseDC", lambda _hwnd, hdc: (released_dcs.append(hdc), 1)[1])
    monkeypatch.setattr(convert, "GetDC", lambda _hwnd: 777)

    def make_get_icon_info(hcolor: int, hmask: int) -> Any:
        def _fn(_hicon: int, ptr: Any) -> int:
            info = ctypes.cast(ptr, ctypes.POINTER(convert.ICONINFO)).contents
            info.hbmColor = hcolor
            info.hbmMask = hmask
            return 1

        return _fn

    # 1. Missing hbmColor (monochrome icon) returns None cleanly.
    monkeypatch.setattr(convert, "GetIconInfo", make_get_icon_info(0, 12))
    assert convert.hicon_to_image(101) is None
    assert deleted == [None, 12]

    # 2. Zero width returns None cleanly.
    deleted.clear()
    monkeypatch.setattr(convert, "GetIconInfo", make_get_icon_info(11, 12))

    def get_obj_zero(_h: int, _sz: int, ptr: Any) -> int:
        bmp = ctypes.cast(ptr, ctypes.POINTER(convert.BITMAP)).contents
        bmp.bmWidth = 0
        bmp.bmHeight = 16
        return ctypes.sizeof(convert.BITMAP)

    monkeypatch.setattr(convert, "GetObject", get_obj_zero)
    assert convert.hicon_to_image(102) is None
    assert deleted == [11, 12]

    # 3. Top-down DIB (negative bmHeight) with zero-alpha pixels and NULL hbmMask succeeds in color pass
    #    then returns None without calling GetDIBits on NULL hbmMask.
    deleted.clear()
    monkeypatch.setattr(convert, "GetIconInfo", make_get_icon_info(21, 0))

    def get_obj_topdown(_h: int, _sz: int, ptr: Any) -> int:
        bmp = ctypes.cast(ptr, ctypes.POINTER(convert.BITMAP)).contents
        bmp.bmWidth = 2
        bmp.bmHeight = -2
        return ctypes.sizeof(convert.BITMAP)

    def fake_getdibits(_hdc: int, hbmp: int, _start: int, lines: int, _buf: Any, _bi: Any, _usage: int) -> int:
        getdibits_calls.append(lines)
        assert hbmp == 21
        assert lines == 2
        return 2

    monkeypatch.setattr(convert, "GetObject", get_obj_topdown)
    monkeypatch.setattr(convert, "GetDIBits", fake_getdibits)
    assert convert.hicon_to_image(103) is None
    assert getdibits_calls == [2]
    assert released_dcs == [777]
    assert deleted == [21, None]
