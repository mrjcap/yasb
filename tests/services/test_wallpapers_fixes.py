# pyright: reportPrivateUsage=false

from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QColor, QGuiApplication, QImage

from core.services.wallpapers import engine as engine_mod
from core.services.wallpapers import manager as manager_mod
from core.services.wallpapers.engine import WallpaperEngine, _window_procedure
from core.services.wallpapers.manager import WallpaperManager
from core.utils.win32.constants import WM_DESTROY
from tests.support.qt import wait


class _FakeDesktop:
    def __init__(self, shown: str) -> None:
        self.shown = shown
        self.set: list[tuple[str | None, str]] = []
        self.failing = False

    def GetWallpaper(self, monitor: str | None) -> str:
        return self.shown

    def SetWallpaper(self, monitor: str | None, path: str) -> None:
        if self.failing:
            raise OSError("SetWallpaper failed")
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


class _Announcer(QObject):
    announced = pyqtSignal(str)


class _StubEngine(QObject):
    finished = pyqtSignal(str)
    wallpaperSet = pyqtSignal(str)
    closed = pyqtSignal()

    def __init__(self, image_path: str, transition: str, duration_ms: int, shown_path: str) -> None:
        super().__init__()
        self.image_path = image_path
        self.transition = transition
        self.duration_ms = duration_ms
        self.shown_path = shown_path
        self.playing = True
        self.is_closed = False

    def start(self) -> None:
        pass

    def close(self) -> None:
        self.playing = False
        self.is_closed = True
        self.closed.emit()


@pytest.fixture
def wallpaper_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, qapp: QGuiApplication) -> dict[str, Any]:
    images: list[str] = []
    for idx, color in ((1, "#ff0000"), (2, "#00ff00"), (3, "#0000ff")):
        path = tmp_path / f"wallpaper_{idx}.png"
        img = QImage(32, 18, QImage.Format.Format_RGB32)
        img.fill(QColor(color))
        assert img.save(str(path))
        images.append(str(path))

    desktop = _FakeDesktop(images[0])
    next_hwnd = [1000]
    destroyed_hwnds: list[int] = []
    show_calls: list[WallpaperEngine] = []

    def fake_create_window(*_args: Any, **_kwargs: Any) -> int:
        next_hwnd[0] += 1
        return next_hwnd[0]

    def fake_destroy_window(hwnd: int) -> bool:
        destroyed_hwnds.append(hwnd)
        return True

    def fake_show(self: WallpaperEngine, _old: list[QImage], _new: list[QImage]) -> None:
        show_calls.append(self)

    def fake_def_window_proc(_hwnd: int, _msg: int, _wparam: int, _lparam: int) -> int:
        return 0

    def fake_attach_to_workerw(_hwnd: int) -> list[tuple[int, int, int, int, float]]:
        return [(0, 0, 32, 18, 1.0)]

    monkeypatch.setattr(manager_mod, "_desktop_wallpaper", lambda: desktop)
    monkeypatch.setattr(WallpaperManager, "_engine", None)
    monkeypatch.setattr(engine_mod, "_engines", {})
    monkeypatch.setattr(engine_mod, "_window_class", lambda: "FakeTransitionClass")
    monkeypatch.setattr(engine_mod, "CreateWindowEx", fake_create_window)
    monkeypatch.setattr(engine_mod, "DestroyWindow", fake_destroy_window)
    monkeypatch.setattr(engine_mod, "DefWindowProc", fake_def_window_proc)
    monkeypatch.setattr(engine_mod, "_attach_to_workerw", fake_attach_to_workerw)
    monkeypatch.setattr(engine_mod, "_ImageLoader", _FakeLoader)
    monkeypatch.setattr(WallpaperEngine, "_show", fake_show)

    return {
        "desktop": desktop,
        "images": images,
        "destroyed_hwnds": destroyed_hwnds,
        "show_calls": show_calls,
    }


def _sample_frame() -> list[QImage]:
    img = QImage(32, 18, QImage.Format.Format_RGB32)
    img.fill(QColor("#123456"))
    return [img]


def test_wall_01_close_before_finish_timer_cancels_timer_and_avoids_assert(wallpaper_env: dict[str, Any]) -> None:
    """WALL-01: closing an engine before duration_ms elapses cancels the finish timer and never hits AssertionError."""
    desktop: _FakeDesktop = wallpaper_env["desktop"]
    img1 = wallpaper_env["images"][1]
    announcer = _Announcer()
    announced: list[str] = []
    announcer.announced.connect(announced.append)

    assert WallpaperManager.set_wallpaper(img1, transition="fade", duration_ms=30, announce=announcer.announced)
    engine = WallpaperManager._engine
    assert isinstance(engine, WallpaperEngine)

    engine._on_images_loaded(_sample_frame(), _sample_frame())
    assert engine._finish_timer.isActive()

    # Close before the finish timer fires (e.g., app.aboutToQuit)
    engine.close()

    assert not engine._finish_timer.isActive()
    assert not engine.playing
    assert WallpaperManager._engine is None

    # Even a direct late call on the closed engine is ignored
    engine._on_finished()
    assert not engine._committed
    assert desktop.set == []
    assert announced == []

    # Let the event loop run past duration_ms; no AssertionError or commit occurs
    wait(60)
    assert desktop.set == []
    assert announced == []
    assert WallpaperManager._engine is None


def test_wall_01_close_before_destroy_timer_cancels_timer_and_avoids_assert(wallpaper_env: dict[str, Any]) -> None:
    """WALL-01: closing an engine after WM_DESTROY queues destroy timer cancels it and never hits AssertionError."""
    desktop: _FakeDesktop = wallpaper_env["desktop"]
    img1 = wallpaper_env["images"][1]

    assert WallpaperManager.set_wallpaper(img1, transition="fade", duration_ms=50)
    engine = WallpaperManager._engine
    assert isinstance(engine, WallpaperEngine)

    # Simulate Explorer sending WM_DESTROY before the transition finishes
    _window_procedure(engine.hwnd, WM_DESTROY, 0, 0)
    assert engine.hwnd not in engine_mod._engines
    assert engine._destroy_timer.isActive()

    # Close before the 0ms destroy timer runs on the Qt event loop
    engine.close()

    assert not engine._destroy_timer.isActive()
    assert WallpaperManager._engine is None

    # Direct late call on the closed engine is ignored
    engine.on_window_destroyed()
    assert not engine._committed
    assert desktop.set == []

    wait(40)
    assert desktop.set == []
    assert WallpaperManager._engine is None


def test_wall_01_manager_ignores_late_finished_when_no_active_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, qapp: QGuiApplication
) -> None:
    """WALL-01 defense-in-depth: _after_transition does not assert when _engine is None."""
    desktop = _FakeDesktop(str(tmp_path / "old.png"))
    created: list[_StubEngine] = []

    def make_engine(image_path: str, transition: str, duration_ms: int, shown_path: str) -> _StubEngine:
        eng = _StubEngine(image_path, transition, duration_ms, shown_path)
        created.append(eng)
        return eng

    monkeypatch.setattr(manager_mod, "_desktop_wallpaper", lambda: desktop)
    monkeypatch.setattr(manager_mod, "WallpaperEngine", make_engine)
    monkeypatch.setattr(WallpaperManager, "_engine", None)

    path1 = str(tmp_path / "w1.png")
    assert WallpaperManager.set_wallpaper(path1, transition="fade", duration_ms=50)
    [engine1] = created
    engine1.close()
    assert WallpaperManager._engine is None

    # Late signal emission and direct manager callback must both be no-ops (no AssertionError)
    engine1.finished.emit(path1)
    WallpaperManager._after_transition(engine1, path1)  # type: ignore[arg-type]
    assert desktop.set == []


def test_wall_02_stale_engine1_callbacks_do_not_commit_against_engine2(wallpaper_env: dict[str, Any]) -> None:
    """WALL-02: after engine 1 closes and engine 2 starts, stale engine 1 timers/callbacks leave engine 2 untouched."""
    desktop: _FakeDesktop = wallpaper_env["desktop"]
    img1 = wallpaper_env["images"][1]
    img2 = wallpaper_env["images"][2]
    announcer1 = _Announcer()
    announcer2 = _Announcer()
    announced1: list[str] = []
    announced2: list[str] = []
    announcer1.announced.connect(announced1.append)
    announcer2.announced.connect(announced2.append)

    # Start engine 1 and arm both timers
    assert WallpaperManager.set_wallpaper(img1, transition="fade", duration_ms=30, announce=announcer1.announced)
    engine1 = WallpaperManager._engine
    assert isinstance(engine1, WallpaperEngine)
    engine1._on_images_loaded(_sample_frame(), _sample_frame())
    _window_procedure(engine1.hwnd, WM_DESTROY, 0, 0)
    assert engine1._finish_timer.isActive()
    assert engine1._destroy_timer.isActive()

    # Close engine 1, then immediately start engine 2
    engine1.close()
    assert WallpaperManager._engine is None
    assert WallpaperManager.set_wallpaper(img2, transition="fade", duration_ms=40, announce=announcer2.announced)
    engine2 = WallpaperManager._engine
    assert isinstance(engine2, WallpaperEngine)
    assert engine2 is not engine1

    # Fire stale callbacks from engine 1 while engine 2 is active
    engine1._on_finished()
    engine1.on_window_destroyed()
    engine1.finished.emit(img1)
    WallpaperManager._after_transition(engine1, img1)
    WallpaperManager._on_closed(engine1)

    assert WallpaperManager._engine is engine2
    assert engine2.playing
    assert desktop.set == []
    assert announced1 == []
    assert announced2 == []

    # Let engine 2 finish normally and confirm only engine 2 commits
    engine2._on_images_loaded(_sample_frame(), _sample_frame())
    wait(80)
    assert desktop.set == [(None, Path(img2).name)]
    assert announced1 == []
    assert announced2 == [img2]
    engine2.close()
    assert WallpaperManager._engine is None


def test_wall_02_manager_identity_guard_with_misbehaving_engine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, qapp: QGuiApplication
) -> None:
    """WALL-02 defense-in-depth: manager ignores stale finished/closed from engine 1 once engine 2 is active."""
    desktop = _FakeDesktop(str(tmp_path / "old.png"))
    created: list[_StubEngine] = []

    def make_engine(image_path: str, transition: str, duration_ms: int, shown_path: str) -> _StubEngine:
        eng = _StubEngine(image_path, transition, duration_ms, shown_path)
        created.append(eng)
        return eng

    monkeypatch.setattr(manager_mod, "_desktop_wallpaper", lambda: desktop)
    monkeypatch.setattr(manager_mod, "WallpaperEngine", make_engine)
    monkeypatch.setattr(WallpaperManager, "_engine", None)

    announcer = _Announcer()
    announced: list[str] = []
    announcer.announced.connect(announced.append)

    path1 = str(tmp_path / "w1.png")
    path2 = str(tmp_path / "w2.png")
    assert WallpaperManager.set_wallpaper(path1, transition="fade", duration_ms=50, announce=announcer.announced)
    engine1 = created[0]
    engine1.close()

    assert WallpaperManager.set_wallpaper(path2, transition="fade", duration_ms=50, announce=announcer.announced)
    engine2 = created[1]
    assert WallpaperManager._engine is engine2

    # Engine 1 misbehaves and emits both finished and closed again while engine 2 owns the slot
    engine1.finished.emit(path1)
    WallpaperManager._after_transition(engine1, path1)  # type: ignore[arg-type]
    engine1.closed.emit()
    WallpaperManager._on_closed(engine1)  # type: ignore[arg-type]

    assert WallpaperManager._engine is engine2
    assert desktop.set == []
    assert announced == []

    # Engine 2 commits normally
    engine2.playing = False
    engine2.finished.emit(path2)
    assert desktop.set == [(None, "w2.png")]
    assert announced == [path2]
    engine2.close()
    assert WallpaperManager._engine is None


def test_queued_images_loaded_after_close_is_ignored(wallpaper_env: dict[str, Any]) -> None:
    """A late _on_images_loaded callback after close() must not show visuals or start the finish timer."""
    desktop: _FakeDesktop = wallpaper_env["desktop"]
    show_calls: list[WallpaperEngine] = wallpaper_env["show_calls"]
    img1 = wallpaper_env["images"][1]

    assert WallpaperManager.set_wallpaper(img1, transition="fade", duration_ms=30)
    engine = WallpaperManager._engine
    assert isinstance(engine, WallpaperEngine)

    engine.close()
    engine._on_images_loaded(_sample_frame(), _sample_frame())

    assert show_calls == []
    assert not engine._finish_timer.isActive()
    assert desktop.set == []


def test_premature_wm_destroy_without_close_still_commits_wallpaper(wallpaper_env: dict[str, Any]) -> None:
    """Regression check: legitimate premature WM_DESTROY still commits the wallpaper and closes cleanly."""
    desktop: _FakeDesktop = wallpaper_env["desktop"]
    img1 = wallpaper_env["images"][1]
    announcer = _Announcer()
    announced: list[str] = []
    announcer.announced.connect(announced.append)

    assert WallpaperManager.set_wallpaper(img1, transition="fade", duration_ms=200, announce=announcer.announced)
    engine = WallpaperManager._engine
    assert isinstance(engine, WallpaperEngine)
    engine._on_images_loaded(_sample_frame(), _sample_frame())

    _window_procedure(engine.hwnd, WM_DESTROY, 0, 0)
    wait(40)

    assert desktop.set == [(None, Path(img1).name)]
    assert announced == [img1]
    assert WallpaperManager._engine is None
