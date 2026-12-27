"""YASB Icon Service

    icons = IconService.instance()
    icons.icons_changed.connect(self._refresh_icons)
    pixmap = icons.get_icon(WindowIcon(hwnd), size, dpr)

How it works: docs/Writing-Widget.md, section 10.
"""

import itertools
import logging
import queue
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable
from ctypes import byref
from ctypes.wintypes import DWORD
from dataclasses import dataclass
from enum import IntEnum
from typing import ClassVar, NamedTuple

from PIL import Image
from PyQt6.QtCore import QCoreApplication, QObject, Qt, QThread, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QImage, QPixmap

from core.services.theme.mode import WindowsTheme
from core.utils.icons.sources import (
    AppIcon,
    FileIcon,
    IconSource,
    ProcessIcon,
    WindowIcon,
    clear_fallback_icon_cache,
    load_icon,
)
from core.utils.win32.bindings.kernel32 import snapshot_processes
from core.utils.win32.bindings.ole32 import CoInitialize, CoUninitialize
from core.utils.win32.bindings.user32 import GetClassName, GetWindowThreadProcessId, InternalGetWindowText, IsWindow
from core.utils.win32.utils import get_process_path

logger = logging.getLogger("icon_service")

CACHE_LIMIT_BYTES = 16 * 1024 * 1024
PROCESS_SNAPSHOT_TTL_S = 0.5

EXPLORER_WINDOW_CLASS = "CabinetWClass"

_snapshot_lock = threading.Lock()
_snapshot_time = 0.0
_snapshot_fn: object = None
_snapshot_map: dict[int, tuple[str, int, str]] | None = None
_snapshot_refreshing = False


class _Priority(IntEnum):
    # a widget is showing a blank for it
    SHOWN = 0
    # preloads, and windows that didn't answer in time
    LATER = 1


class _Key(NamedTuple):
    source: IconSource
    # size * dpr
    physical: int
    grayscale: bool


@dataclass
class _Icon:
    # None if there's no icon at all
    image: QImage | None
    # window pid / process exe at load time, to catch reused handles and pids
    owner: object
    # Explorer windows show their folder's icon
    title: str | None
    # False if the window didn't answer in time
    complete: bool


class IconService(QObject):
    icons_changed = pyqtSignal()
    # emitted on the icon thread
    _icon_loaded = pyqtSignal()
    _prune_requested = pyqtSignal()

    _instance: ClassVar[IconService | None] = None
    _instance_lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self) -> None:
        super().__init__()
        app = QCoreApplication.instance()
        # apps change their icons with the mode; create child before moveToThread so Qt moves both atomically
        self._theme = WindowsTheme(self)
        self._theme.darkChanged.connect(self._reload_all)
        if app is not None and QThread.currentThread() != app.thread():
            self.moveToThread(app.thread())
        self._lock = threading.Lock()
        # LRU order
        self._cache: OrderedDict[_Key, _Icon] = OrderedDict()
        self._cache_bytes = 0
        # key -> priority it's queued at
        self._waiting: dict[_Key, _Priority] = {}
        # key -> (owner, title) passed by get_icon() for queued keys
        self._waiting_meta: dict[_Key, tuple[object, str | None]] = {}
        # key -> (epoch, owner, title) while _load(key) is executing off-lock
        self._inflight: dict[_Key, tuple[int, object, str | None] | tuple[int]] = {}
        # (priority, request number, key); a None key stops the thread
        self._load_queue: queue.PriorityQueue[tuple[int, int, _Key | None]] = queue.PriorityQueue()
        # keeps the asked order within a priority
        self._request_numbers = itertools.count()
        # keys widgets asked for (not just preloaded); evicted last if cache overflows
        self._shown: set[_Key] = set()
        # monotonic generation bumped on theme reload so in-flight loads cannot repopulate stale icons
        self._epoch = 0
        # an icons_changed is already on its way, don't send another
        self._change_pending = False
        self._prune_pending = False
        self._eviction_version = 0
        self._pruned_version = 0
        # transparent placeholders by (size, dpr)
        self._blank_pixmaps: dict[tuple[int, float], QPixmap] = {}
        # GUI-thread-only QPixmap cache by (_Key, dpr) -> (source QImage, QPixmap)
        self._pixmaps: dict[tuple[_Key, float], tuple[QImage, QPixmap]] = {}
        self._stopped = False
        # Goes up with every icons_changed, before anyone else hears of it. Icon URLs carry it, so QML asks again
        # instead of reusing a placeholder it cached before the icon loaded. It is the same for every widget,
        # so widgets QML makes again, as on a bar reload, never go back to an old URL.
        self.revision = 0
        self.icons_changed.connect(self._next_revision)
        self._icon_loaded.connect(self._on_icon_loaded)
        self._prune_requested.connect(self._prune_pixmaps, Qt.ConnectionType.QueuedConnection)

        self._thread = threading.Thread(target=self._run_icon_thread, daemon=True, name="IconService")
        self._thread.start()

        if app is not None:
            app.aboutToQuit.connect(self._stop)

    @classmethod
    def instance(cls) -> IconService:
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def get_icon(self, source: IconSource, size: int, dpr: float, *, grayscale: bool = False) -> QPixmap | None:
        """Icon of source at size px. Blank while it loads, None if there is none."""
        physical = int(size * dpr)
        if physical <= 0 or _is_empty(source):
            return None
        key = _Key(source, physical, grayscale)
        pixmap_key = key
        owner, title = _owner_and_title_nonblocking(source)
        if isinstance(source, ProcessIcon) and owner is None:
            return None
        with self._lock:
            self._shown.add(key)
            icon = self._cache.get(key)
            if icon is not None and icon.owner != owner:
                icon = None
            if icon is not None:
                self._cache.move_to_end(key)
            if icon is None and grayscale:
                colored_key = _Key(source, physical, False)
                colored = self._cache.get(colored_key)
                if colored is not None and colored.owner == owner:
                    if _load is _DEFAULT_LOAD and colored.complete and colored.title == title:
                        gray_image = _qimage_to_grayscale(colored.image) if colored.image is not None else None
                        icon = _Icon(gray_image, owner, title, True)
                        self._cache[key] = icon
                        self._cache.move_to_end(key)
                        self._cache_bytes += _image_bytes(icon)
                    else:
                        icon = colored
                        pixmap_key = colored_key
                        self._enqueue(key, _Priority.SHOWN, (owner, title))
            if icon is None or (pixmap_key == key and icon.title != title):
                self._enqueue(key, _Priority.SHOWN, (owner, title))
            elif pixmap_key == key and not icon.complete:
                self._enqueue(key, _Priority.LATER, (owner, title))
            eviction_version = self._eviction_version

        if self._pruned_version != eviction_version:
            self._prune_pixmaps()
        if icon is None:
            return self._blank_pixmap(physical, dpr)
        if icon.image is None:
            return None
        cached = self._pixmaps.get((pixmap_key, dpr))
        if cached is not None and cached[0] is icon.image:
            return cached[1]
        pixmap = QPixmap.fromImage(icon.image)
        pixmap.setDevicePixelRatio(dpr)
        self._pixmaps[(pixmap_key, dpr)] = (icon.image, pixmap)
        return pixmap

    def _blank_pixmap(self, physical: int, dpr: float) -> QPixmap:
        pixmap = self._blank_pixmaps.get((physical, dpr))
        if pixmap is None:
            image = QImage(physical, physical, QImage.Format.Format_ARGB32_Premultiplied)
            image.fill(0)
            pixmap = QPixmap.fromImage(image)
            pixmap.setDevicePixelRatio(dpr)
            self._blank_pixmaps[(physical, dpr)] = pixmap
        return pixmap

    def preload(self, sources: Iterable[IconSource], size: int, dpr: float) -> None:
        physical = int(size * dpr)
        if physical <= 0:
            return
        with self._lock:
            for source in sources:
                key = _Key(source, physical, False)
                if not _is_empty(source) and key not in self._cache:
                    self._enqueue(key, _Priority.LATER)

    def _enqueue(self, key: _Key, priority: _Priority, meta: tuple[object, str | None] | None = None) -> None:
        if self._stopped:
            return
        inflight = self._inflight.get(key)
        if inflight is not None and inflight[0] == self._epoch:
            # Skip duplicate enqueues while the same (epoch, owner, title) is already loading;
            # still allow re-enqueue when owner/title changed (e.g. HWND reuse, T06-3).
            if meta is None or (len(inflight) == 3 and inflight[1:] == meta):
                return
        waiting = self._waiting.get(key)
        if waiting is None or priority < waiting:
            self._waiting[key] = priority
            if meta is not None:
                self._waiting_meta[key] = meta
            self._load_queue.put((priority, next(self._request_numbers), key))
        elif meta is not None:
            self._waiting_meta[key] = meta

    @pyqtSlot()
    def _next_revision(self) -> None:
        self.revision += 1

    @pyqtSlot()
    def _prune_pixmaps(self) -> None:
        with self._lock:
            self._prune_pending = False
            eviction_version = self._eviction_version
            live_images = {k: icon.image for k, icon in self._cache.items() if icon.image is not None}
        for cache_key in [k for k, (image, _) in self._pixmaps.items() if live_images.get(k[0]) is not image]:
            del self._pixmaps[cache_key]
        self._pruned_version = eviction_version

    @pyqtSlot()
    def _on_icon_loaded(self) -> None:
        live_images: dict[_Key, QImage] | None = None
        with self._lock:
            self._change_pending = False
            self._prune_pending = False
            stopped = self._stopped
            eviction_version = self._eviction_version
            if self._pruned_version != eviction_version:
                live_images = {k: icon.image for k, icon in self._cache.items() if icon.image is not None}
        if live_images is not None:
            for cache_key in [k for k, (image, _) in self._pixmaps.items() if live_images.get(k[0]) is not image]:
                del self._pixmaps[cache_key]
            self._pruned_version = eviction_version
        if not stopped:
            self.icons_changed.emit()

    @pyqtSlot()
    def _reload_all(self) -> None:
        request_prune = False
        clear_fallback_icon_cache()
        with self._lock:
            if self._stopped:
                return
            self._epoch += 1
            self._cache.clear()
            self._cache_bytes = 0
            self._waiting.clear()
            self._waiting_meta.clear()
            self._inflight.clear()
            self._eviction_version += 1
            eviction_version = self._eviction_version
            stopped = self._stopped
            if QThread.currentThread() != self.thread() and not self._prune_pending:
                self._prune_pending = True
                request_prune = True
        if QThread.currentThread() == self.thread():
            self._pixmaps.clear()
            self._pruned_version = eviction_version
        elif request_prune:
            try:
                self._prune_requested.emit()
            except RuntimeError:
                with self._lock:
                    self._prune_pending = False
        if not stopped:
            self.icons_changed.emit()

    def _run_icon_thread(self) -> None:
        com_hr = CoInitialize()
        try:
            while (key := self._load_queue.get()[2]) is not None:
                with self._lock:
                    if self._stopped:
                        break
                    if key not in self._waiting:
                        continue  # already loaded at a higher priority or cleared by reload
                    self._waiting.pop(key)
                    meta = self._waiting_meta.pop(key, None)
                    epoch = self._epoch
                    self._inflight[key] = (epoch, *meta) if meta is not None else (epoch,)
                try:
                    icon = _load(key)
                except Exception:
                    logger.warning("Failed to load the icon of %s", key.source, exc_info=True)
                    icon = None

                prune = False
                with self._lock:
                    if self._stopped:
                        break
                    if epoch != self._epoch:
                        continue  # stale result from before a theme reload
                    self._inflight.pop(key, None)
                    previous = self._cache.get(key)
                    changed = icon is not None and (
                        previous is None
                        or previous.owner != icon.owner
                        or not _images_equal(previous.image, icon.image)
                    )
                    if icon is None:
                        if key not in self._waiting:
                            if previous is not None:
                                self._evict(key)
                                if not self._prune_pending and not self._stopped:
                                    self._prune_pending = True
                                    prune = True
                            else:
                                self._shown.discard(key)
                    else:
                        if previous is not None:
                            self._cache_bytes -= _image_bytes(previous)
                            if not changed:
                                icon.image = previous.image
                        self._cache[key] = icon
                        self._cache.move_to_end(key)
                        self._cache_bytes += _image_bytes(icon)
                    full = self._cache_bytes > CACHE_LIMIT_BYTES and not self._stopped
                    notify = changed and key in self._shown and not self._change_pending and not self._stopped
                    if notify:
                        self._change_pending = True

                if full:
                    try:
                        self._enforce_cache_limit()
                    except Exception:
                        logger.warning("Failed to enforce icon cache limit", exc_info=True)
                if notify:
                    try:
                        self._icon_loaded.emit()
                    except RuntimeError:
                        with self._lock:
                            self._change_pending = False
                elif prune:
                    try:
                        self._prune_requested.emit()
                    except RuntimeError:
                        with self._lock:
                            self._prune_pending = False
        finally:
            if com_hr >= 0:
                CoUninitialize()

    def _enforce_cache_limit(self) -> None:
        # Owners are checked without the lock, the cache may be cleared meanwhile.
        with self._lock:
            owners = [
                (k, icon.owner) for k, icon in self._cache.items() if isinstance(k.source, WindowIcon | ProcessIcon)
            ]
        closed = [(key, owner) for key, owner in owners if _owner_and_title(key.source)[0] != owner]
        request_prune = False
        with self._lock:
            evicted = False
            for key, owner in closed:
                current = self._cache.get(key)
                if current is not None and current.owner == owner and key not in self._waiting:
                    self._evict(key)
                    evicted = True
            preloads = [k for k in self._cache if k not in self._shown and k not in self._waiting]
            while self._cache_bytes > CACHE_LIMIT_BYTES and preloads:
                self._evict(preloads.pop(0))
                evicted = True
            if self._cache_bytes > CACHE_LIMIT_BYTES:
                # Fall back to LRU eviction of non-waiting entries (non-window first) so cache stays bounded
                lru_non_window = [
                    k
                    for k in self._cache
                    if k not in self._waiting and not isinstance(k.source, WindowIcon | ProcessIcon)
                ]
                while self._cache_bytes > CACHE_LIMIT_BYTES and lru_non_window:
                    self._evict(lru_non_window.pop(0))
                    evicted = True
                if self._cache_bytes > CACHE_LIMIT_BYTES:
                    lru_remaining = [k for k in self._cache if k not in self._waiting]
                    while self._cache_bytes > CACHE_LIMIT_BYTES and lru_remaining:
                        self._evict(lru_remaining.pop(0))
                        evicted = True
            if evicted and not self._prune_pending and not self._stopped:
                self._prune_pending = True
                request_prune = True
        if request_prune:
            try:
                self._prune_requested.emit()
            except RuntimeError:
                with self._lock:
                    self._prune_pending = False

    def _evict(self, key: _Key) -> None:
        # caller holds the lock
        self._cache_bytes -= _image_bytes(self._cache.pop(key))
        self._eviction_version += 1
        if key not in self._waiting:
            self._shown.discard(key)

    @pyqtSlot()
    def _stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            seq = next(self._request_numbers)
        self._load_queue.put((-1, seq, None))
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=2.0)


def _load(key: _Key) -> _Icon | None:
    if isinstance(key.source, WindowIcon) and not IsWindow(key.source.hwnd):
        return None
    owner, title = _owner_and_title(key.source)
    if isinstance(key.source, ProcessIcon) and owner is None:
        return None
    loaded = load_icon(key.source, key.physical)
    return _Icon(_to_qimage(loaded.image, key.physical, key.grayscale), owner, title, loaded.complete)


_DEFAULT_LOAD = _load


def _trigger_async_snapshot_refresh(fn: object) -> None:
    global _snapshot_refreshing
    with _snapshot_lock:
        if _snapshot_refreshing:
            return
        _snapshot_refreshing = True

    def _worker() -> None:
        global _snapshot_time, _snapshot_fn, _snapshot_map, _snapshot_refreshing
        try:
            current_fn = snapshot_processes
            if current_fn is not fn:
                return
            entries = {entry.pid: ("proc", entry.parent_pid, entry.exe) for entry in current_fn()}
            with _snapshot_lock:
                if snapshot_processes is current_fn:
                    _snapshot_map = entries
                    _snapshot_fn = current_fn
                    _snapshot_time = time.monotonic()
        except Exception:
            logger.debug("Async process snapshot refresh failed", exc_info=True)
        finally:
            with _snapshot_lock:
                _snapshot_refreshing = False

    threading.Thread(target=_worker, name="yasb-icon-proc-snap", daemon=True).start()


def _cached_process_snapshot(*, blocking: bool = True) -> dict[int, tuple[str, int, str]]:
    global _snapshot_time, _snapshot_fn, _snapshot_map
    fn = snapshot_processes
    now = time.monotonic()
    with _snapshot_lock:
        if _snapshot_map is not None and _snapshot_fn is fn:
            if now - _snapshot_time < PROCESS_SNAPSHOT_TTL_S:
                return _snapshot_map
            if not blocking:
                cached = _snapshot_map
                need_async = True
            else:
                cached = None
                need_async = False
        else:
            cached = None
            need_async = False
    if cached is not None:
        if need_async:
            _trigger_async_snapshot_refresh(fn)
        return cached
    entries = {entry.pid: ("proc", entry.parent_pid, entry.exe) for entry in fn()}
    with _snapshot_lock:
        _snapshot_map = entries
        _snapshot_fn = fn
        _snapshot_time = time.monotonic()
        return _snapshot_map


def _process_owner(pid: int, *, blocking: bool = True) -> object:
    path = get_process_path(pid)
    if path is not None:
        return path
    return _cached_process_snapshot(blocking=blocking).get(pid)


def _owner_and_title(source: IconSource) -> tuple[object, str | None]:
    match source:
        case WindowIcon(hwnd):
            pid = DWORD(0)
            GetWindowThreadProcessId(hwnd, byref(pid))
            title = InternalGetWindowText(hwnd) if GetClassName(hwnd) == EXPLORER_WINDOW_CLASS else None
            return pid.value, title
        case ProcessIcon(pid):
            return _process_owner(pid), None
        case _:
            return None, None


_DEFAULT_OWNER_AND_TITLE = _owner_and_title


def _owner_and_title_nonblocking(source: IconSource) -> tuple[object, str | None]:
    if _owner_and_title is not _DEFAULT_OWNER_AND_TITLE:
        return _owner_and_title(source)
    if isinstance(source, ProcessIcon):
        return _process_owner(source.pid, blocking=False), None
    return _owner_and_title(source)


def _qimage_to_grayscale(image: QImage) -> QImage:
    rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
    ptr = rgba.constBits()
    if ptr is None:
        return rgba.convertToFormat(QImage.Format.Format_Grayscale8).convertToFormat(QImage.Format.Format_RGBA8888)
    raw = ptr.asstring(rgba.sizeInBytes())
    pil_img = Image.frombytes(  # pyright: ignore[reportUnknownMemberType]
        "RGBA", (rgba.width(), rgba.height()), raw, "raw", "RGBA", rgba.bytesPerLine()
    )
    gray_rgba = pil_img.convert("LA").convert("RGBA")
    out_data = gray_rgba.tobytes("raw", "RGBA")  # pyright: ignore[reportUnknownMemberType]
    return QImage(out_data, rgba.width(), rgba.height(), QImage.Format.Format_RGBA8888).copy()


def _is_empty(source: IconSource) -> bool:
    match source:
        case WindowIcon(0) | ProcessIcon(0) | AppIcon("") | FileIcon(""):
            return True
        case _:
            return False


def _to_qimage(image: Image.Image | None, physical: int, grayscale: bool) -> QImage | None:
    if image is None:
        return None
    image = image.convert("RGBA").resize((physical, physical), Image.Resampling.LANCZOS)  # pyright: ignore[reportUnknownMemberType]
    if grayscale:
        image.paste(image.convert("L"), (0, 0), image)
    data = image.tobytes("raw", "RGBA")  # pyright: ignore[reportUnknownMemberType]
    return QImage(data, physical, physical, QImage.Format.Format_RGBA8888).copy()


def _image_bytes(icon: _Icon) -> int:
    return icon.image.sizeInBytes() if icon.image is not None else 0


def _images_equal(a: QImage | None, b: QImage | None) -> bool:
    if a is None or b is None:
        return a is b
    return a == b
