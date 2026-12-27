import functools
import hashlib
import os
import threading
import time
from collections.abc import Callable
from contextlib import suppress

from PyQt6.QtCore import (
    QCoreApplication,
    QObject,
    QRunnable,
    QSize,
    Qt,
    QThreadPool,
    QTimer,
    QUrl,
    pyqtProperty,
    pyqtSignal,
)
from PyQt6.QtGui import QImage, QImageIOHandler, QImageReader

from core.utils.qml import qml_property
from core.utils.system import app_data_path

FOLDER = app_data_path("services/wallpapers/thumbnails")
MAX_BYTES = 100 * 1024 * 1024
MAX_AGE_SECONDS = 30 * 24 * 60 * 60
CACHE_VERSION = 1
_DRAIN_TIMEOUT_MS = 3000

_inflight_lock = threading.Lock()
_inflight: dict[str, threading.Event] = {}


def key(image_path: str, width: int, height: int) -> str | None:
    """The cache file name for *image_path* drawn at *width* x *height* pixels, or None if the image is gone."""
    try:
        stat = os.stat(image_path)
    except OSError:
        return None
    source = os.path.normcase(os.path.normpath(image_path))
    identity = f"{CACHE_VERSION}|{source}|{stat.st_mtime_ns}|{stat.st_size}|{width}x{height}"
    return hashlib.blake2b(identity.encode(), digest_size=16).hexdigest() + ".png"


def save(name: str, image: QImage) -> None:
    path = os.path.join(FOLDER, name)
    partial = f"{path}.{threading.get_ident()}.tmp"
    try:
        os.makedirs(FOLDER, exist_ok=True)
        if image.save(partial, "PNG"):
            # Fails when another thread already made it, where replacing it could stop QML from opening it
            os.rename(partial, path)
            return
    except OSError:
        pass
    with suppress(OSError):
        os.remove(partial)


def prune() -> None:
    """Deletes thumbnails older than MAX_AGE_SECONDS, then the oldest ones until the rest fit in MAX_BYTES."""
    entries: list[tuple[float, int, str]] = []
    try:
        with os.scandir(FOLDER) as scan:
            for entry in scan:
                if not entry.name.endswith(".png"):
                    continue
                try:
                    stat = entry.stat()
                except OSError:
                    continue
                entries.append((stat.st_mtime, stat.st_size, entry.path))
    except OSError:
        return

    entries.sort()
    total = sum(size for _, size, _ in entries)
    expired = time.time() - MAX_AGE_SECONDS
    for modified, size, path in entries:
        if modified >= expired and total <= MAX_BYTES:
            break
        with suppress(OSError):
            os.remove(path)
            total -= size


def _render(image_path: str, width: int, height: int) -> QImage:
    """*image_path* scaled to cover *width* x *height* and cropped to it around the centre."""
    reader = QImageReader(image_path)
    reader.setAutoTransform(True)
    # size() and setScaledSize() are in the stored orientation, before the EXIF rotation
    sideways = bool(reader.transformation() & QImageIOHandler.Transformation.TransformationRotate90)
    size = reader.size()
    if sideways:
        size.transpose()
    if size.isValid():
        cover = size.scaled(width, height, Qt.AspectRatioMode.KeepAspectRatioByExpanding)
        reader.setScaledSize(cover.transposed() if sideways else cover)
    image = reader.read()
    if image.isNull():
        return image
    if image.width() < width or image.height() < height or not size.isValid():
        image = image.scaled(
            width, height, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation
        )
    return image.copy((image.width() - width) // 2, (image.height() - height) // 2, width, height)


def cached_file(image_path: str, width: int, height: int) -> str:
    """The cached thumbnail of *image_path* at *width* x *height*, or "" when there is none yet."""
    name = key(image_path, width, height)
    path = os.path.join(FOLDER, name) if name else ""
    return path if path and os.path.exists(path) else ""


def thumbnail_file(image_path: str, width: int, height: int) -> str:
    """The cached thumbnail of *image_path* at *width* x *height*, made now when missing; "" when it can't be read."""
    name = key(image_path, width, height)
    if name is None:
        return ""
    path = os.path.join(FOLDER, name)
    if os.path.exists(path):
        return path

    with _inflight_lock:
        event = _inflight.get(name)
        if event is None:
            event = threading.Event()
            _inflight[name] = event
            owner = True
        else:
            owner = False

    if not owner:
        event.wait()
        return path if os.path.exists(path) else ""

    try:
        if os.path.exists(path):
            return path
        image = _render(image_path, width, height)
        if image.isNull():
            return ""
        save(name, image)
        return path if os.path.exists(path) else ""
    finally:
        with _inflight_lock:
            _inflight.pop(name, None)
            event.set()


class _Made(QObject):
    finished = pyqtSignal(int, str)


class _Job(QRunnable):
    def __init__(
        self,
        req_id: int,
        image_path: str,
        width: int,
        height: int,
        pool: QThreadPool,
        stop_event: threading.Event | None = None,
    ):
        super().__init__()
        self.setAutoDelete(False)
        self._req_id = req_id
        self._request = (image_path, width, height)
        self._pool = pool
        self._cancel_event = threading.Event()
        self._stop_event = stop_event
        self.signals = _Made()

    def cancel(self) -> None:
        self._cancel_event.set()

    def _cancelled(self) -> bool:
        return self._cancel_event.is_set() or (self._stop_event is not None and self._stop_event.is_set())

    def run(self) -> None:
        try:
            if self._cancelled():
                return
            file = thumbnail_file(*self._request)
            if self._cancelled():
                return
            self.signals.finished.emit(self._req_id, file)
        finally:
            with _jobs_lock:
                _live_jobs.discard(self)


_pool: QThreadPool | None = None
_pool_stop: threading.Event | None = None
_jobs_lock = threading.Lock()
_live_jobs: set[_Job] = set()


def _drain_jobs() -> None:
    global _pool, _pool_stop
    pool, _pool = _pool, None
    stop, _pool_stop = _pool_stop, None
    if app := QCoreApplication.instance():
        with suppress(TypeError, RuntimeError):
            app.aboutToQuit.disconnect(_drain_jobs)
    if stop is not None:
        stop.set()
    if pool is not None:
        pool.clear()
        if pool.waitForDone(_DRAIN_TIMEOUT_MS):
            with _jobs_lock:
                _live_jobs.clear()


def _jobs() -> tuple[QThreadPool, threading.Event]:
    global _pool, _pool_stop
    if _pool is None or _pool_stop is None:
        _pool = QThreadPool()
        _pool.setMaxThreadCount(2)
        _pool_stop = threading.Event()
        if app := QCoreApplication.instance():
            app.aboutToQuit.connect(_drain_jobs)
    return _pool, _pool_stop


def _cancel_job(job: _Job, slot: Callable[[int, str], None] | None = None) -> None:
    job.cancel()
    if slot is not None:
        with suppress(TypeError, RuntimeError):
            job.signals.finished.disconnect(slot)
    if job._pool.tryTake(job):  # pyright: ignore[reportPrivateUsage]
        with _jobs_lock:
            _live_jobs.discard(job)


def _cancel_job_ref(job_ref: list[_Job | None]) -> None:
    job = job_ref[0]
    if job is not None:
        job_ref[0] = None
        _cancel_job(job)


class WallpaperThumbnail(QObject):
    """A wallpaper's thumbnail at a size in pixels, as a file QML loads. It is made off the GUI thread and cached."""

    pathChanged = pyqtSignal()
    sizeChanged = pyqtSignal()
    sourceChanged = pyqtSignal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._path = ""
        self._size = QSize()
        self._source = QUrl()
        self._req_id = 0
        self._job_ref: list[_Job | None] = [None]
        self.destroyed.connect(functools.partial(_cancel_job_ref, self._job_ref))
        # QML sets path and size one after the other, so the thumbnail is looked up once both are in
        self._update_timer = QTimer(self)
        self._update_timer.setSingleShot(True)
        self._update_timer.setInterval(0)
        self._update_timer.timeout.connect(self._update)

    def _get_path(self) -> str:
        return self._path

    def _set_path(self, value: str) -> None:
        if value != self._path:
            self._path = value
            self.pathChanged.emit()
            self._update_timer.start()

    path = pyqtProperty(str, _get_path, _set_path, notify=pathChanged)

    def _get_size(self) -> QSize:
        return self._size

    def _set_size(self, value: QSize) -> None:
        if value != self._size:
            self._size = value
            self.sizeChanged.emit()
            self._update_timer.start()

    size = pyqtProperty(QSize, _get_size, _set_size, notify=sizeChanged)

    @qml_property(QUrl, notify=sourceChanged)
    def source(self) -> QUrl:
        return self._source

    def _show(self, file: str) -> None:
        source = QUrl.fromLocalFile(file) if file else QUrl()
        if source != self._source:
            self._source = source
            self.sourceChanged.emit()

    def _cancel_current_job(self) -> None:
        job = self._job_ref[0]
        if job is not None:
            self._job_ref[0] = None
            _cancel_job(job, self._on_made)

    def _update(self) -> None:
        self._req_id += 1
        req_id = self._req_id
        self._cancel_current_job()
        width, height = self._size.width(), self._size.height()
        if not self._path or width <= 0 or height <= 0:
            self._show("")
            return
        self._show("")
        pool, stop_event = _jobs()
        job = _Job(req_id, self._path, width, height, pool, stop_event)
        job.signals.finished.connect(self._on_made)
        self._job_ref[0] = job
        with _jobs_lock:
            _live_jobs.add(job)
        pool.start(job)

    def _on_made(self, req_id: int, file: str) -> None:
        if req_id != self._req_id:
            return
        self._job_ref[0] = None
        self._show(file)
