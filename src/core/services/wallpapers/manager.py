import logging
import os
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from typing import Any, cast

import comtypes.client
from PyQt6.QtCore import QMetaObject, QObject, pyqtBoundSignal

from core.services.wallpapers.engine import WallpaperEngine
from core.utils.win32.bindings.ole32 import CoInitialize, CoUninitialize
from core.utils.win32.bindings.shell32 import (
    CLSID_DesktopWallpaper,
    IDesktopWallpaper,
    get_desktop_wallpaper,
    get_monitor_device_path_at,
)


@contextmanager
def _desktop_wallpaper() -> Generator[Any]:
    hr = CoInitialize()
    desktop: Any = None
    try:
        desktop = comtypes.client.CreateObject(CLSID_DesktopWallpaper, interface=IDesktopWallpaper)
        yield desktop
    finally:
        desktop = None
        if hr >= 0:
            CoUninitialize()


def _use_desktop_wallpaper() -> AbstractContextManager[Any]:
    result: Any = _desktop_wallpaper()
    if isinstance(result, AbstractContextManager):
        return cast(AbstractContextManager[Any], result)
    return nullcontext(result)


class WallpaperManager:
    """Sets the desktop wallpaper, after the YASB transition when one is asked for. One transition at a time."""

    # The transition on the desktop, until its window is gone
    _engine: WallpaperEngine | None = None

    @classmethod
    def monitor_ids(cls) -> list[str]:
        """The monitor IDs Windows takes for a wallpaper on one screen, in its own order."""
        try:
            with _use_desktop_wallpaper() as desktop:
                try:
                    return [
                        get_monitor_device_path_at(desktop, index)
                        for index in range(desktop.GetMonitorDevicePathCount())
                    ]
                finally:
                    desktop = None
        except Exception:
            logging.exception("Failed to list the monitors for wallpapers")
            return []

    @classmethod
    def transition_playing(cls) -> bool:
        return cls._engine is not None and cls._engine.playing

    @classmethod
    def set_wallpaper(
        cls,
        image_path: str,
        monitor_id: str | None = None,
        transition: str = "",
        duration_ms: int = 0,
        announce: pyqtBoundSignal | None = None,
    ) -> bool:
        """Sets *image_path* on *monitor_id*, or on every screen, after the *transition* when there is one,
        then, once Windows took it, emits *announce* with the path. A transition of no length is none.

        False while a transition still plays, and nothing is set.
        """
        if cls._engine is not None:
            if cls._engine.playing:
                return False
            cls._engine.close()
        if transition and duration_ms > 0:
            try:
                screen = None if monitor_id is None else cls._monitor_rect(monitor_id)
                shown_path = cls._shown_wallpaper(monitor_id)
                own = cls._own_wallpapers() if monitor_id is None and not shown_path else None
                if screen is not None or own is not None:
                    engine = WallpaperEngine(image_path, transition, duration_ms, shown_path, screen, own)
                else:
                    engine = WallpaperEngine(image_path, transition, duration_ms, shown_path)
            except Exception:
                logging.exception("Wallpaper engine failed, setting the wallpaper without it")
            else:
                cls._engine = engine
                finished_conn: QMetaObject.Connection | None = None
                closed_conn: QMetaObject.Connection | None = None

                def _on_finished(path: str) -> None:
                    cls._after_transition(engine, path, monitor_id)

                def _on_closed() -> None:
                    if finished_conn is not None:
                        QObject.disconnect(finished_conn)
                    if closed_conn is not None:
                        QObject.disconnect(closed_conn)
                    cls._on_closed(engine)

                finished_conn = engine.finished.connect(_on_finished)
                if announce is not None:
                    # Connected, so Qt drops it if the one asking is gone before the transition ends
                    engine.wallpaperSet.connect(announce)
                closed_conn = engine.closed.connect(_on_closed)
                engine.start()
                return True
        if cls._apply(image_path, monitor_id) and announce is not None:
            announce.emit(image_path)
        return True

    @classmethod
    def _monitor_rect(cls, monitor_id: str) -> tuple[int, int, int, int]:
        with _use_desktop_wallpaper() as desktop:
            try:
                rect = desktop.GetMonitorRECT(monitor_id)
                return rect.left, rect.top, rect.right, rect.bottom
            finally:
                desktop = None

    @classmethod
    def _shown_wallpaper(cls, monitor_id: str | None = None) -> str:
        """The wallpaper Windows was last given for *monitor_id*, or for every screen, "" when those differ."""
        try:
            with _use_desktop_wallpaper() as desktop:
                try:
                    return get_desktop_wallpaper(desktop, monitor_id)
                finally:
                    desktop = None
        except Exception:
            logging.warning("Could not read the wallpaper Windows shows", exc_info=True)
            return ""

    @classmethod
    def _own_wallpapers(cls) -> dict[tuple[int, int, int, int], str]:
        """The wallpaper of each screen, by its physical rect."""
        return {cls._monitor_rect(monitor_id): cls._shown_wallpaper(monitor_id) for monitor_id in cls.monitor_ids()}

    @classmethod
    def _after_transition(
        cls,
        engine: WallpaperEngine,
        image_path: str,
        monitor_id: str | None = None,
    ) -> None:
        if cls._engine is not engine:
            return
        if cls._apply(image_path, monitor_id):
            engine.wallpaperSet.emit(image_path)
        else:
            # Windows has no new wallpaper to put up, so it would never destroy the window
            engine.close()

    @classmethod
    def _on_closed(cls, engine: WallpaperEngine) -> None:
        if cls._engine is engine:
            cls._engine = None

    @classmethod
    def _apply(cls, image_path: str, monitor_id: str | None) -> bool:
        try:
            with _use_desktop_wallpaper() as desktop:
                try:
                    desktop.SetWallpaper(monitor_id, os.path.abspath(image_path))
                finally:
                    desktop = None
        except Exception:
            logging.exception("Failed to set the wallpaper %s", image_path)
            return False
        return True
