import os
import random
import threading
from contextlib import suppress
from typing import Any

from PyQt6.QtCore import QCoreApplication, QObject, QStandardPaths, QThreadPool, pyqtProperty, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QGuiApplication

from core.services.wallpapers.images import FolderScanner, screen_for_monitor
from core.services.wallpapers.manager import WallpaperManager
from core.utils.qml import qml_property

_scan_pool: QThreadPool | None = None
_scan_stop: threading.Event | None = None
_DRAIN_TIMEOUT_MS = 3000


def _drain_scan_pool() -> None:
    global _scan_pool, _scan_stop
    pool, _scan_pool = _scan_pool, None
    stop, _scan_stop = _scan_stop, None
    if app := QCoreApplication.instance():
        with suppress(TypeError, RuntimeError):
            app.aboutToQuit.disconnect(_drain_scan_pool)
    if stop is not None:
        stop.set()
    if pool is not None:
        pool.clear()
        pool.waitForDone(_DRAIN_TIMEOUT_MS)


def _scan_jobs() -> tuple[QThreadPool, threading.Event]:
    global _scan_pool, _scan_stop
    if _scan_pool is None or _scan_stop is None:
        # A widget can close before its scan finishes. Destroying a pool it owns would wait on the GUI thread.
        _scan_pool = QThreadPool()
        _scan_pool.setMaxThreadCount(1)
        _scan_stop = threading.Event()
        if app := QCoreApplication.instance():
            app.aboutToQuit.connect(_drain_scan_pool)
    return _scan_pool, _scan_stop


def _screens() -> dict[str, tuple[int, int, int, int]]:
    return {
        screen.name(): (area.left(), area.top(), area.right(), area.bottom())
        for screen in QGuiApplication.screens()
        for area in [screen.geometry()]
    }


class WallpaperLibrary(QObject):
    """The wallpapers in the folders QML gives, and setting one of them."""

    foldersChanged = pyqtSignal()
    transitionChanged = pyqtSignal()
    transitionDurationChanged = pyqtSignal()
    imagesChanged = pyqtSignal()
    currentChanged = pyqtSignal()
    scanningChanged = pyqtSignal()
    wallpaperSet = pyqtSignal(str)

    _last_random: str | None = None

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._folders: list[str] = []
        self._transition = ""
        self._transition_duration = 800
        self._images: list[dict[str, Any]] = []
        self._current: dict[str, int] = {}
        self._current_paths: dict[str, str] = {}
        self._scans = 0
        self._scan_gen = 0
        self._current_gen = 0
        self._scan_meta: dict[int, tuple[int, bool]] = {}
        self._pick_random = False

    def _get_folders(self) -> list[str]:
        return self._folders

    def _set_folders(self, value: list[str]) -> None:
        if value != self._folders:
            self._folders = list(value)
            self.foldersChanged.emit()

    folders = pyqtProperty("QStringList", _get_folders, _set_folders, notify=foldersChanged)

    def _get_transition(self) -> str:
        return self._transition

    def _set_transition(self, value: str) -> None:
        if value != self._transition:
            self._transition = value
            self.transitionChanged.emit()

    # The transition played before a wallpaper is set, a name in transitions.TRANSITIONS, or "" for none
    transition = pyqtProperty(str, _get_transition, _set_transition, notify=transitionChanged)

    def _get_transition_duration(self) -> int:
        return self._transition_duration

    def _set_transition_duration(self, value: int) -> None:
        if value != self._transition_duration:
            self._transition_duration = value
            self.transitionDurationChanged.emit()

    # How long that transition plays, in milliseconds; 0 sets the wallpaper without one
    transitionDuration = pyqtProperty(
        int, _get_transition_duration, _set_transition_duration, notify=transitionDurationChanged
    )

    @qml_property("QVariantList", notify=imagesChanged)
    def images(self) -> list[dict[str, Any]]:
        return self._images

    @qml_property(bool, notify=scanningChanged)
    def scanning(self) -> bool:
        return self._scans > 0

    def _index_of(self, path: str) -> int:
        norm = os.path.normcase(os.path.normpath(path))
        for index, image in enumerate(self._images):
            if image["path"] == path or os.path.normcase(os.path.normpath(image["path"])) == norm:
                return index
        return -1

    @pyqtSlot()
    def refresh(self) -> None:
        screens = _screens()
        # No folders means the Pictures folder
        folders = self._folders or [QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation)]
        self._scan_gen += 1
        scan_gen = self._scan_gen
        self._scan_meta[scan_gen] = (self._current_gen, WallpaperManager.transition_playing())
        pool, stop_event = _scan_jobs()
        scanner = FolderScanner(folders, screens, generation=scan_gen, stop_event=stop_event)
        scanner.signals.finished.connect(self._on_scanned)
        self._scans += 1
        if self._scans == 1:
            self.scanningChanged.emit()
        pool.start(scanner)

    def _on_scanned(self, scan_gen: int, files: list[str], current: dict[str, int]) -> None:
        self._scans = max(0, self._scans - 1)
        meta = self._scan_meta.pop(scan_gen, None)
        is_latest = scan_gen == self._scan_gen

        if is_latest:
            images = [{"path": path, "name": os.path.splitext(os.path.basename(path))[0]} for path in files]
            # Windows still shows the old wallpaper while a transition plays or after an intervening setWallpaper
            can_update_current = (
                meta is not None
                and meta[0] == self._current_gen
                and not meta[1]
                and not WallpaperManager.transition_playing()
            )
            if images != self._images:
                self._images = images
                if can_update_current:
                    self._current = current
                    self._current_paths = {
                        screen: images[idx]["path"] for screen, idx in current.items() if 0 <= idx < len(images)
                    }
                else:
                    remapped: dict[str, int] = {}
                    for screen, path in self._current_paths.items():
                        idx = self._index_of(path)
                        if idx >= 0:
                            remapped[screen] = idx
                    self._current = remapped
                self.imagesChanged.emit()
            elif can_update_current and current != self._current:
                self._current = current
                self._current_paths = {
                    screen: self._images[idx]["path"] for screen, idx in current.items() if 0 <= idx < len(self._images)
                }
                self.currentChanged.emit()

        if not self._scans:
            self.scanningChanged.emit()
        if self._pick_random and scan_gen == self._scan_gen and not self._scans:
            self._pick_random = False
            self._set_random()

    @pyqtSlot(str, result="int")
    def currentIndex(self, screenName: str) -> int:
        return self._current.get(screenName, -1)

    @pyqtSlot(result="int")
    def screenCount(self) -> int:
        return len(WallpaperManager.monitor_ids())

    # The set methods are false when the wallpaper is not set, as while a transition still plays
    @pyqtSlot(str, result="bool")
    def setWallpaper(self, path: str) -> bool:
        if not WallpaperManager.set_wallpaper(
            path, transition=self._transition, duration_ms=self._transition_duration, announce=self.wallpaperSet
        ):
            return False
        self._current_gen += 1
        index = self._index_of(path)
        if index >= 0:
            resolved = self._images[index]["path"]
            self._current = {screen.name(): index for screen in QGuiApplication.screens()}
            self._current_paths = {screen.name(): resolved for screen in QGuiApplication.screens()}
            self.currentChanged.emit()
        else:
            self._current_paths = {screen.name(): path for screen in QGuiApplication.screens()}
        return True

    @pyqtSlot(str, int, result="bool")
    def setWallpaperOn(self, path: str, screen: int) -> bool:
        monitors = WallpaperManager.monitor_ids()
        if not (0 <= screen < len(monitors)):
            return False
        monitor_id = monitors[screen]
        if not WallpaperManager.set_wallpaper(
            path, monitor_id, self._transition, self._transition_duration, self.wallpaperSet
        ):
            return False
        self._current_gen += 1
        index = self._index_of(path)
        screen_name = screen_for_monitor(monitor_id, _screens())
        if screen_name is not None:
            if index >= 0:
                self._current[screen_name] = index
                self._current_paths[screen_name] = self._images[index]["path"]
                self.currentChanged.emit()
            else:
                self._current_paths[screen_name] = path
        return True

    @pyqtSlot()
    def setRandomWallpaper(self) -> None:
        self._pick_random = True
        self.refresh()

    def _set_random(self) -> None:
        paths = [image["path"] for image in self._images]
        choices = [path for path in paths if path != WallpaperLibrary._last_random] or paths
        if not choices:
            return
        pick = random.choice(choices)
        if self.setWallpaper(pick):
            WallpaperLibrary._last_random = pick
