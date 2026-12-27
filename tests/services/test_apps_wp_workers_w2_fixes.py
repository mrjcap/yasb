# pyright: reportPrivateUsage=false

"""Regression tests for Wave-2 bucket 20-apps-wallpapers-workers fixes."""

from __future__ import annotations

import ctypes
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6.QtCore import QCoreApplication, QObject, QSize, pyqtSignal
from PyQt6.QtGui import QColor, QGuiApplication, QImage

from core.services.apps import reader as apps_reader
from core.services.apps import service as apps_service_mod
from core.services.apps.reader import StartApp
from core.services.apps.service import StartApps
from core.services.launchpad import apps as launchpad_mod
from core.services.launchpad.apps import LaunchpadLayout
from core.services.theme import service as theme_service_mod
from core.services.theme.service import ThemeService
from core.services.vscode import get_vscode_state_db_path as vscode_path_mod
from core.services.vscode import history as vscode_history_mod
from core.services.wallpapers import images as wp_images_mod
from core.services.wallpapers import library as wp_library_mod
from core.services.wallpapers import thumbnails as wp_thumbs_mod
from core.services.wallpapers.library import WallpaperLibrary
from core.services.wallpapers.manager import WallpaperManager
from core.services.wallpapers.thumbnails import WallpaperThumbnail
from core.utils.win32.constants import HWND_BROADCAST, SMTO_ABORTIFHUNG, WM_SETTINGCHANGE
from tests.support.qt import wait


def _until(condition: Any, steps: int = 250) -> None:
    for _ in range(steps):
        if condition():
            return
        wait(10)
    assert condition()


def _make_png(path: Path, color: str = "#336699", width: int = 64, height: int = 36) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = QImage(width, height, QImage.Format.Format_RGB32)
    img.fill(QColor(color))
    assert img.save(str(path), "PNG")
    return path


# ---------------------------------------------------------------------------
# WP-01A / WP-01B / WP-01C / WP-02 / WP-03: WallpaperLibrary & global pools
# ---------------------------------------------------------------------------


def test_wp01a_stale_fifo_scan_ignored_and_random_picks_from_latest_folder(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder_a = tmp_path / "folder_a"
    folder_b = tmp_path / "folder_b"
    _make_png(folder_a / "a1.png", "#ff0000")
    _make_png(folder_a / "a2.png", "#cc0000")
    b1 = _make_png(folder_b / "b1.png", "#00ff00")
    b2 = _make_png(folder_b / "b2.png", "#00cc00")

    scan1_entered = threading.Event()
    release_scan1 = threading.Event()
    real_collect = wp_images_mod.collect_image_files

    def gated_collect(image_paths: str | list[str], stop_event: threading.Event | None = None) -> list[str]:
        paths = [image_paths] if isinstance(image_paths, str) else list(image_paths)
        if str(folder_a) in paths:
            scan1_entered.set()
            release_scan1.wait(timeout=5.0)
        return real_collect(image_paths, stop_event=stop_event)

    chosen: list[str] = []

    def empty_current(screens: dict[str, tuple[int, int, int, int]]) -> dict[str, str]:
        return dict.fromkeys(screens, "")

    def no_transition(_cls: type[WallpaperManager]) -> bool:
        return False

    def record_set(_cls: type[WallpaperManager], path: str, *_a: Any, **_k: Any) -> bool:
        chosen.append(path)
        return True

    monkeypatch.setattr(wp_images_mod, "collect_image_files", gated_collect)
    monkeypatch.setattr(wp_images_mod, "current_wallpapers", empty_current)
    monkeypatch.setattr(wp_thumbs_mod, "prune", lambda: None)
    monkeypatch.setattr(WallpaperLibrary, "_last_random", None)
    monkeypatch.setattr(WallpaperManager, "transition_playing", classmethod(no_transition))
    monkeypatch.setattr(WallpaperManager, "set_wallpaper", classmethod(record_set))

    library = WallpaperLibrary()
    library.setProperty("folders", [str(folder_a)])
    library.refresh()
    assert scan1_entered.wait(timeout=5.0)

    # Switch folders to B and ask for a random wallpaper while scan 1 (folder A) is in flight
    library.setProperty("folders", [str(folder_b)])
    library.setRandomWallpaper()
    release_scan1.set()

    _until(lambda: not library.property("scanning"))
    assert [img["name"] for img in library.property("images")] == ["b1", "b2"]
    assert len(chosen) == 1
    assert Path(chosen[0]) in {b1, b2}


def test_wp01b_stale_scan_after_set_wallpaper_does_not_clobber_current(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w1 = _make_png(tmp_path / "w1.png", "#ff0000")
    w2 = _make_png(tmp_path / "w2.png", "#00ff00")
    w3 = _make_png(tmp_path / "w3.png", "#0000ff")
    screen = QGuiApplication.primaryScreen()
    assert screen is not None
    screen_name = screen.name()

    shown = [str(w1)]
    scan2_snapshotted = threading.Event()
    release_scan2 = threading.Event()
    call_count = [0]

    def fake_current_wallpapers(screens: dict[str, tuple[int, int, int, int]]) -> dict[str, str]:
        call_count[0] += 1
        snap = dict.fromkeys(screens, shown[0])
        if call_count[0] == 2:
            scan2_snapshotted.set()
            release_scan2.wait(timeout=5.0)
        return snap

    def no_transition(_cls: type[WallpaperManager]) -> bool:
        return False

    def apply_shown(_cls: type[WallpaperManager], path: str, *_a: Any, **_k: Any) -> bool:
        shown[0] = path
        return True

    monkeypatch.setattr(wp_images_mod, "current_wallpapers", fake_current_wallpapers)
    monkeypatch.setattr(wp_thumbs_mod, "prune", lambda: None)
    monkeypatch.setattr(WallpaperManager, "transition_playing", classmethod(no_transition))
    monkeypatch.setattr(WallpaperManager, "set_wallpaper", classmethod(apply_shown))

    library = WallpaperLibrary()
    library.setProperty("folders", [str(tmp_path)])
    library.refresh()
    _until(lambda: not library.property("scanning"))
    assert library.currentIndex(screen_name) == 0

    # Start scan 2 which snapshots w1 (index 0) on the background thread
    library.refresh()
    assert scan2_snapshotted.wait(timeout=5.0)

    # User picks w3 (index 2) and transition is already finished before scan 2 delivers
    current_changes: list[int] = []
    library.currentChanged.connect(lambda: current_changes.append(library.currentIndex(screen_name)))
    assert library.setWallpaper(str(w3)) is True
    assert library.currentIndex(screen_name) == 2
    assert current_changes == [2]

    # Release stale scan 2; it must NOT revert _current back to index 0 (w1)
    release_scan2.set()
    _until(lambda: not library.property("scanning"))
    assert library.currentIndex(screen_name) == 2
    assert current_changes == [2]
    assert [img["name"] for img in library.property("images")] == ["w1", "w2", "w3"]
    assert w2.exists()


def test_wp01c_scan_with_changed_images_during_transition_preserves_and_remaps_current(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w1 = _make_png(tmp_path / "w1.png", "#ff0000")
    w2 = _make_png(tmp_path / "w2.png", "#00ff00")
    screen = QGuiApplication.primaryScreen()
    assert screen is not None
    screen_name = screen.name()

    transition_active = [False]

    def current_w1(screens: dict[str, tuple[int, int, int, int]]) -> dict[str, str]:
        return dict.fromkeys(screens, str(w1))

    def is_playing(_cls: type[WallpaperManager]) -> bool:
        return transition_active[0]

    def accept_set(_cls: type[WallpaperManager], *_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(wp_images_mod, "current_wallpapers", current_w1)
    monkeypatch.setattr(wp_thumbs_mod, "prune", lambda: None)
    monkeypatch.setattr(WallpaperManager, "transition_playing", classmethod(is_playing))
    monkeypatch.setattr(WallpaperManager, "set_wallpaper", classmethod(accept_set))

    library = WallpaperLibrary()
    library.setProperty("folders", [str(tmp_path)])
    library.refresh()
    _until(lambda: not library.property("scanning"))
    assert library.currentIndex(screen_name) == 0

    # User sets w2 (index 1); transition is now playing while Windows still reports w1
    transition_active[0] = True
    assert library.setWallpaper(str(w2)) is True
    assert library.currentIndex(screen_name) == 1

    # A new image w0.png appears so w2 shifts from index 1 -> index 2 while transition is playing
    _make_png(tmp_path / "w0.png", "#0000ff")
    library.refresh()
    _until(lambda: not library.property("scanning"))
    assert [img["name"] for img in library.property("images")] == ["w0", "w1", "w2"]
    assert library.currentIndex(screen_name) == 2

    # Also verify a scan started DURING a transition that delivers AFTER the transition ends
    # cannot clobber _current with Windows' stale pre-transition snapshot
    scan_snapshotted = threading.Event()
    release_scan = threading.Event()

    def gated_current(screens: dict[str, tuple[int, int, int, int]]) -> dict[str, str]:
        snap = dict.fromkeys(screens, str(w1))
        scan_snapshotted.set()
        release_scan.wait(timeout=5.0)
        return snap

    monkeypatch.setattr(wp_images_mod, "current_wallpapers", gated_current)
    library.refresh()
    assert scan_snapshotted.wait(timeout=5.0)
    # Transition ends BEFORE the scan delivers its stale w1 snapshot
    transition_active[0] = False
    release_scan.set()
    _until(lambda: not library.property("scanning"))
    assert library.currentIndex(screen_name) == 2


def test_wp02_set_wallpaper_on_updates_current_index_for_matching_monitor(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    w1 = _make_png(tmp_path / "w1.png", "#ff0000")
    w2 = _make_png(tmp_path / "w2.png", "#00ff00")
    screen = QGuiApplication.primaryScreen()
    assert screen is not None
    screen_name = screen.name()

    mon0 = r"\\?\DISPLAY#MON0"
    mon1 = r"\\?\DISPLAY#MON1"

    def current_w1(screens: dict[str, tuple[int, int, int, int]]) -> dict[str, str]:
        return dict.fromkeys(screens, str(w1))

    def fake_monitor_from_rect(_rect: tuple[int, int, int, int]) -> int:
        return 42

    def fake_monitor_info(_hmon: int) -> SimpleNamespace:
        return SimpleNamespace(szDevice=r"\\.\DISPLAY1")

    # Return lowercase DeviceID to verify case-insensitive matching
    def fake_enum_devices(_dev: str | None, _num: int, _flags: int) -> SimpleNamespace:
        return SimpleNamespace(DeviceID=mon1.lower())

    def fake_monitors(_cls: type[WallpaperManager]) -> list[str]:
        return [mon0, mon1]

    def accept_set(_cls: type[WallpaperManager], *_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(wp_images_mod, "current_wallpapers", current_w1)
    monkeypatch.setattr(wp_thumbs_mod, "prune", lambda: None)
    monkeypatch.setattr(wp_images_mod, "MonitorFromRect", fake_monitor_from_rect)
    monkeypatch.setattr(wp_images_mod, "GetMonitorInfo", fake_monitor_info)
    monkeypatch.setattr(wp_images_mod, "EnumDisplayDevices", fake_enum_devices)
    monkeypatch.setattr(WallpaperManager, "monitor_ids", classmethod(fake_monitors))
    monkeypatch.setattr(WallpaperManager, "set_wallpaper", classmethod(accept_set))

    library = WallpaperLibrary()
    library.setProperty("folders", [str(tmp_path)])
    library.refresh()
    _until(lambda: not library.property("scanning"))
    assert library.currentIndex(screen_name) == 0

    changes: list[int] = []
    library.currentChanged.connect(lambda: changes.append(library.currentIndex(screen_name)))

    assert library.setWallpaperOn(str(w2), 5) is False
    assert changes == []

    assert library.setWallpaperOn(str(w2), 1) is True
    assert library.currentIndex(screen_name) == 1
    assert changes == [1]


def test_wp03_global_pools_connect_about_to_quit_and_drain_cleanly(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeApp(QObject):
        aboutToQuit = pyqtSignal()

    fake_app = FakeApp()
    monkeypatch.setattr(QCoreApplication, "instance", staticmethod(lambda: fake_app))
    monkeypatch.setattr(wp_library_mod, "_scan_pool", None)
    monkeypatch.setattr(wp_library_mod, "_scan_stop", None)
    monkeypatch.setattr(wp_thumbs_mod, "_pool", None)
    monkeypatch.setattr(wp_thumbs_mod, "_pool_stop", None)

    scan_pool, scan_stop = wp_library_mod._scan_jobs()
    thumb_pool, thumb_stop = wp_thumbs_mod._jobs()

    # Submit a FolderScanner that blocks inside collect_image_files until stop_event fires
    scan_started = threading.Event()
    scan_exited = threading.Event()
    prune_called: list[int] = []

    def blocking_collect(_paths: Any, stop_event: threading.Event | None = None) -> list[str]:
        scan_started.set()
        if stop_event is not None:
            stop_event.wait(timeout=5.0)
        scan_exited.set()
        return [str(tmp_path / "a.png")]

    monkeypatch.setattr(wp_images_mod, "collect_image_files", blocking_collect)
    monkeypatch.setattr(wp_thumbs_mod, "prune", lambda: prune_called.append(1))

    scanner = wp_images_mod.FolderScanner([str(tmp_path)], {}, generation=1, stop_event=scan_stop)
    scan_pool.start(scanner)
    assert scan_started.wait(timeout=5.0)

    # Submit a thumbnail job that blocks until pool stop_event fires
    thumb_started = threading.Event()
    thumb_exited = threading.Event()

    def blocking_thumb(_p: str, _w: int, _h: int) -> str:
        thumb_started.set()
        thumb_stop.wait(timeout=5.0)
        thumb_exited.set()
        return ""

    monkeypatch.setattr(wp_thumbs_mod, "thumbnail_file", blocking_thumb)
    job = wp_thumbs_mod._Job(1, str(tmp_path / "a.png"), 32, 18, thumb_pool, thumb_stop)
    with wp_thumbs_mod._jobs_lock:
        wp_thumbs_mod._live_jobs.add(job)
    thumb_pool.start(job)
    assert thumb_started.wait(timeout=5.0)

    # Emitting aboutToQuit must trigger both drain helpers, set stop events, and wait for exit
    fake_app.aboutToQuit.emit()

    assert scan_stop.is_set()
    assert thumb_stop.is_set()
    assert scan_exited.is_set()
    assert thumb_exited.is_set()
    assert prune_called == []
    assert wp_library_mod._scan_pool is None
    assert wp_thumbs_mod._pool is None


# ---------------------------------------------------------------------------
# WP-04 / WP-05: Thumbnail pruning, ABA rejection, single-flight & queue bound
# ---------------------------------------------------------------------------


def test_wp04_prune_skips_tmp_files_and_survives_vanished_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "thumbs"
    cache_dir.mkdir()
    expired_png = cache_dir / "expired.png"
    fresh_png = cache_dir / "fresh.png"
    active_tmp = cache_dir / "active.png.9999.tmp"

    expired_png.write_bytes(b"x" * 64)
    fresh_png.write_bytes(b"y" * 64)
    active_tmp.write_bytes(b"z" * 4096)  # Larger than MAX_BYTES

    old_ts = time.time() - 600
    os.utime(expired_png, (old_ts, old_ts))

    class VanishedEntry:
        name = "vanished.png"
        path = str(cache_dir / "vanished.png")

        def stat(self) -> os.stat_result:
            raise FileNotFoundError(self.path)

    real_scandir = os.scandir

    class WrappedScan:
        def __init__(self, target: Any) -> None:
            self._inner = real_scandir(target)

        def __enter__(self) -> Any:
            entries = list(self._inner.__enter__())
            return iter([VanishedEntry(), *entries])

        def __exit__(self, *exc: object) -> None:
            self._inner.__exit__(*exc)

    def open_wrapped_scan(path: Any) -> WrappedScan:
        return WrappedScan(path)

    monkeypatch.setattr(wp_thumbs_mod, "FOLDER", cache_dir)
    monkeypatch.setattr(wp_thumbs_mod, "MAX_BYTES", 512)
    monkeypatch.setattr(wp_thumbs_mod, "MAX_AGE_SECONDS", 60)
    monkeypatch.setattr(os, "scandir", open_wrapped_scan)

    wp_thumbs_mod.prune()

    assert not expired_png.exists(), "prune() aborted before deleting expired thumbnail"
    assert fresh_png.exists(), "fresh thumbnail was wrongly evicted (active .tmp counted toward MAX_BYTES)"
    assert active_tmp.exists(), "prune() deleted an active .tmp file"


def test_wp05_thumbnail_aba_dedup_toctou_and_queue_eviction(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "thumb_cache"
    img_a = _make_png(tmp_path / "a.png", "#ff0000")
    img_b = _make_png(tmp_path / "b.png", "#00ff00")
    monkeypatch.setattr(wp_thumbs_mod, "FOLDER", cache_dir)

    # 1. Single-flight deduplication + TOCTOU immunity if source mtime changes during save()
    render_calls = 0
    render_entered = threading.Event()
    release_render = threading.Event()
    real_render = wp_thumbs_mod._render
    real_save = wp_thumbs_mod.save

    def slow_render(path: str, w: int, h: int) -> QImage:
        nonlocal render_calls
        render_calls += 1
        render_entered.set()
        release_render.wait(timeout=5.0)
        return real_render(path, w, h)

    def mutating_save(name: str, image: QImage) -> None:
        real_save(name, image)
        # Bump source file mtime after save so a second key() would compute a different hash
        new_ts = time.time() + 120
        os.utime(img_a, (new_ts, new_ts))

    monkeypatch.setattr(wp_thumbs_mod, "_render", slow_render)
    monkeypatch.setattr(wp_thumbs_mod, "save", mutating_save)

    results: list[str] = []
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            results.append(wp_thumbs_mod.thumbnail_file(str(img_a), 32, 18))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    assert render_entered.wait(timeout=5.0)
    t2.start()
    time.sleep(0.05)
    release_render.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert errors == []
    assert render_calls == 1, "concurrent workers rendered the same key twice"
    assert len(results) == 2 and results[0] == results[1] and os.path.isfile(results[0])

    # 2. GUI-thread _update() never calls blocking cached_file(), and ABA stale job cannot clobber newer result
    def fail_cached_file(*_a: Any, **_k: Any) -> str:
        raise AssertionError("cached_file called on GUI thread")

    monkeypatch.setattr(wp_thumbs_mod, "_render", real_render)
    monkeypatch.setattr(wp_thumbs_mod, "save", real_save)
    monkeypatch.setattr(wp_thumbs_mod, "cached_file", fail_cached_file)

    thumb = WallpaperThumbnail()
    thumb.setProperty("path", str(img_a))
    thumb.setProperty("size", QSize(32, 18))
    _until(lambda: not thumb.property("source").isEmpty())
    valid_source = thumb.property("source").toLocalFile()
    assert os.path.isfile(valid_source)

    # Simulate an older ABA job (req_id = current - 1) delivering "" after the current request succeeded
    stale_req_id = thumb._req_id - 1
    thumb._on_made(stale_req_id, "")
    assert thumb.property("source").toLocalFile() == valid_source

    # 3. Queued job is evicted via tryTake() when delegate switches path before execution
    pool, _stop = wp_thumbs_mod._jobs()
    blockers_running = [threading.Event(), threading.Event()]
    release_blockers = threading.Event()

    class Blocker(wp_thumbs_mod.QRunnable):
        def __init__(self, started: threading.Event) -> None:
            super().__init__()
            self._started = started

        def run(self) -> None:
            self._started.set()
            release_blockers.wait(timeout=5.0)

    for evt in blockers_running:
        pool.start(Blocker(evt))
    for evt in blockers_running:
        assert evt.wait(timeout=5.0)

    ran_paths: list[str] = []
    real_thumb_file = wp_thumbs_mod.thumbnail_file

    def tracking_thumb_file(path: str, w: int, h: int) -> str:
        ran_paths.append(path)
        return real_thumb_file(path, w, h)

    monkeypatch.setattr(wp_thumbs_mod, "thumbnail_file", tracking_thumb_file)
    try:
        recycled = WallpaperThumbnail()
        recycled.setProperty("path", str(img_a))
        recycled.setProperty("size", QSize(24, 14))
        wait(20)  # _update() queues job for img_a while both pool threads are occupied
        recycled.setProperty("path", str(img_b))
        wait(20)  # _update() cancels & tryTakes queued img_a job, queues img_b job
    finally:
        release_blockers.set()

    _until(lambda: not recycled.property("source").isEmpty())
    assert str(img_a) not in ran_paths, "superseded queued thumbnail job was not evicted via tryTake()"
    assert str(img_b) in ran_paths


# ---------------------------------------------------------------------------
# THEME-01: WM_SETTINGCHANGE uses SendMessageTimeoutW with live buffer
# ---------------------------------------------------------------------------


def test_theme01_broadcast_uses_send_message_timeout_with_live_buffer(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int, int, str, int, int]] = []

    def fake_send_timeout(
        hwnd: int,
        msg: int,
        wparam: int,
        lparam: int,
        flags: int,
        timeout: int,
        _result_ptr: Any,
    ) -> int:
        calls.append((hwnd, msg, wparam, ctypes.wstring_at(lparam), flags, timeout))
        return 1

    assert not hasattr(theme_service_mod, "SendNotifyMessage")
    monkeypatch.setattr(theme_service_mod, "SendMessageTimeoutW", fake_send_timeout)
    assert ThemeService._broadcast_setting_change() is True
    assert calls == [(HWND_BROADCAST, WM_SETTINGCHANGE, 0, "ImmersiveColorSet", SMTO_ABORTIFHUNG, 1000)]

    def fail_send_timeout(*_a: Any) -> int:
        return 0

    monkeypatch.setattr(theme_service_mod, "SendMessageTimeoutW", fail_send_timeout)
    assert ThemeService._broadcast_setting_change() is False


# ---------------------------------------------------------------------------
# APPS-01 / LP-01 / LP-02 / LP-03: StartApps & LaunchpadLayout hardening
# ---------------------------------------------------------------------------


def test_apps01_failed_or_transient_empty_start_apps_read_preserves_saved_layout(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. _read_snapshot distinguishes _read_all_apps() exceptions via None
    def fail_all_apps() -> list[StartApp]:
        raise OSError("COMError")

    def empty_shortcuts() -> list[Any]:
        return []

    def empty_cp() -> list[Any]:
        return []

    monkeypatch.setattr(apps_reader, "_read_all_apps", fail_all_apps)
    monkeypatch.setattr(apps_reader, "_read_shortcuts", empty_shortcuts)
    monkeypatch.setattr(apps_reader, "_read_control_panel", empty_cp)
    snap_apps, snap_shortcuts, snap_cp = apps_service_mod._read_snapshot()
    assert snap_apps is None and snap_shortcuts == [] and snap_cp == []

    class StubReader(QObject):
        read = pyqtSignal(object)
        finished = pyqtSignal()

        def start(self) -> None:
            pass

        def wait(self) -> bool:
            return True

    class StubChanges(QObject):
        changed = pyqtSignal()

        def __init__(self, parent: QObject | None = None) -> None:
            super().__init__(parent)

        def stop(self) -> None:
            pass

    monkeypatch.setattr(apps_service_mod, "_Reader", StubReader)
    monkeypatch.setattr(apps_service_mod, "AppChanges", StubChanges)

    sa = StartApps()
    changed_events: list[int] = []
    sa.changed.connect(lambda: changed_events.append(1))

    # Initial failure must NOT set loaded=True or emit changed
    sa._store((None, [], []))
    assert sa.loaded is False
    assert sa.apps == []
    assert changed_events == []

    # Valid load populates StartApps
    entries = [StartApp("App.A", "Alpha", "", ""), StartApp("App.B", "Beta", "", "")]
    sa._store((entries, [], []))
    assert sa.loaded is True
    assert sa.apps == entries
    assert changed_events == [1]

    # Subsequent failure (None) or transient empty ([]) preserves prior apps and emits nothing
    sa._store((None, [], []))
    sa._store(([], [], []))
    assert sa.apps == entries
    assert changed_events == [1]
    sa.stop()

    # 2. LaunchpadLayout.sync([]) refuses to wipe non-empty saved layouts (pre-sync and post-sync)
    layout_path = tmp_path / "services" / "launchpad" / "layout.json"
    layout_path.parent.mkdir(parents=True, exist_ok=True)
    saved_data = {"order": [{"name": "Dev", "apps": ["App.A", "App.B"]}, "App.C"], "hidden": ["App.H"]}
    layout_path.write_text(json.dumps(saved_data), encoding="utf-8")

    def get_layout_path(_rel: str) -> Path:
        return layout_path

    monkeypatch.setattr(launchpad_mod, "app_data_path", get_layout_path)

    layout = LaunchpadLayout()
    layout.sync([])
    assert layout._synced is False
    assert layout.items == saved_data["order"]
    assert json.loads(layout_path.read_text(encoding="utf-8")) == saved_data

    layout.sync(["App.A", "App.B", "App.C"])
    assert layout._synced is True
    layout.sync([])
    assert layout.items == saved_data["order"]
    assert json.loads(layout_path.read_text(encoding="utf-8")) == saved_data


def test_lp01_layout_save_is_atomic_and_preserves_existing_file_on_error(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout_path = tmp_path / "services" / "launchpad" / "layout.json"

    def get_layout_path(_rel: str) -> Path:
        return layout_path

    monkeypatch.setattr(launchpad_mod, "app_data_path", get_layout_path)

    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        replace_calls.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    layout = LaunchpadLayout()
    layout.sync(["App.A", "App.B"])

    assert len(replace_calls) == 1
    assert replace_calls[0][1] == layout_path
    assert replace_calls[0][0] != layout_path
    assert [p.name for p in layout_path.parent.iterdir()] == ["layout.json"]
    original = layout_path.read_text(encoding="utf-8")

    def fail_replace(_src: Any, _dst: Any) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    layout.move(1, 0)
    layout.commit()

    assert layout_path.read_text(encoding="utf-8") == original
    assert [p.name for p in layout_path.parent.iterdir()] == ["layout.json"]


def test_lp02_sync_deduplicates_installed_and_saved_group_apps(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout_path = tmp_path / "services" / "launchpad" / "layout.json"
    layout_path.parent.mkdir(parents=True, exist_ok=True)
    layout_path.write_text(
        json.dumps({"order": [{"name": "DupGroup", "apps": ["App.X", "App.X"]}], "hidden": []}),
        encoding="utf-8",
    )

    def get_layout_path(_rel: str) -> Path:
        return layout_path

    monkeypatch.setattr(launchpad_mod, "app_data_path", get_layout_path)

    layout = LaunchpadLayout()
    layout.sync(["App.X", "App.X", "App.Y", "App.Y", "App.X"])

    assert layout.items == ["App.X", "App.Y"]
    assert layout.rowOf("App.X") == 0
    assert layout.rowOf("App.Y") == 1


def test_lp03_unsynced_layout_guards_mutators_accessors_and_empty_groups(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout_path = tmp_path / "services" / "launchpad" / "layout.json"
    layout_path.parent.mkdir(parents=True, exist_ok=True)
    initial_payload: dict[str, Any] = {
        "order": [
            {"name": "Empty", "apps": []},
            {"name": "Group1", "apps": ["App.A", "App.B"]},
            "App.C",
        ],
        "hidden": ["App.H"],
    }
    layout_path.write_text(json.dumps(initial_payload), encoding="utf-8")

    def get_layout_path(_rel: str) -> Path:
        return layout_path

    monkeypatch.setattr(launchpad_mod, "app_data_path", get_layout_path)

    layout = LaunchpadLayout()
    # Empty saved group is dropped by _read()
    assert all(not (isinstance(item, dict) and not item["apps"]) for item in layout.items)
    assert layout.rowCount() == 0

    signals_fired: list[str] = []
    layout.rowsInserted.connect(lambda *_a: signals_fired.append("rowsInserted"))
    layout.rowsRemoved.connect(lambda *_a: signals_fired.append("rowsRemoved"))
    layout.rowsMoved.connect(lambda *_a: signals_fired.append("rowsMoved"))
    layout.countChanged.connect(lambda: signals_fired.append("countChanged"))
    layout.hiddenChanged.connect(lambda: signals_fired.append("hiddenChanged"))

    # Accessors must reflect 0 visible rows pre-sync
    assert layout.rowOf("App.C") == -1
    assert layout.appAt(0) == ""
    assert layout.appAt(1) == ""
    assert layout.isGroup(0) is False
    assert layout.nameOf(0) == ""
    assert layout.appsOf(0) == []

    # Mutators must be no-ops pre-sync and emit no model signals or disk writes
    layout.move(1, 0)
    layout.commit()
    assert layout.group(1, 0) == -1
    assert layout.takeOut(0, "App.A", 1) == -1
    layout.hide(["App.C"])
    layout.unhide(["App.H"])
    assert layout.groupApps(["App.A", "App.C"]) == -1
    layout.ungroup(0)
    layout.moveInGroup(0, "App.B", 0)
    layout.renameGroup(0, "Renamed")

    assert signals_fired == []
    assert json.loads(layout_path.read_text(encoding="utf-8")) == initial_payload

    # Defense-in-depth: ungroup() on an empty group dict after sync never emits beginInsertRows(row, row - 1)
    layout.sync(["App.A", "App.B", "App.C"])
    signals_fired.clear()
    layout.items.insert(0, {"name": "InjectedEmpty", "apps": []})
    layout.ungroup(0)
    assert "rowsInserted" not in signals_fired
    assert "rowsRemoved" in signals_fired


# ---------------------------------------------------------------------------
# VSC-01 / VSC-02 / VSC-03 / VSC-04: VS Code history & product.json discovery
# ---------------------------------------------------------------------------


def _write_vscode_state_db(db_path: Path, entries: list[dict[str, Any]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute(
            "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
            ("history.recentlyOpenedPathsList", json.dumps({"entries": entries})),
        )
        conn.commit()
    finally:
        conn.close()


def test_vsc01_missing_db_not_created_and_connection_opened_ro_and_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "does_not_exist.vscdb"
    assert vscode_history_mod.load_recent_workspaces(str(missing)) == []
    assert not missing.exists(), "load_recent_workspaces created an empty file for missing DB"

    # Path containing '#' and spaces tests proper URI percent-encoding
    db_path = tmp_path / "dir #1" / "state.vscdb"
    repo_dir = tmp_path / "my_repo"
    repo_dir.mkdir()
    _write_vscode_state_db(db_path, [{"folderUri": repo_dir.as_uri()}])

    connect_calls: list[tuple[str, dict[str, Any]]] = []
    closed_count = 0
    real_connect = sqlite3.connect

    class TrackedConn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def cursor(self) -> sqlite3.Cursor:
            return self._inner.cursor()

        def close(self) -> None:
            nonlocal closed_count
            closed_count += 1
            self._inner.close()

    def spy_connect(target: str, *args: Any, **kwargs: Any) -> Any:
        connect_calls.append((target, dict(kwargs)))
        return TrackedConn(real_connect(target, *args, **kwargs))

    monkeypatch.setattr(vscode_history_mod.sqlite3, "connect", spy_connect)

    workspaces = vscode_history_mod.load_recent_workspaces(str(db_path))
    assert len(workspaces) == 1
    assert workspaces[0]["type"] == "folder"
    assert len(connect_calls) == 1
    uri_arg, kw = connect_calls[0]
    assert uri_arg.startswith("file:///") and uri_arg.endswith("?mode=ro")
    assert "%23" in uri_arg  # '#' properly percent-encoded
    assert kw.get("uri") is True
    assert closed_count == 1


def test_vsc02_uri_parsing_preserves_unc_rejects_non_file_and_loads_code_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert vscode_history_mod._uri_to_windows_path("file://fileserver/projects/my%20app") == (
        r"\\fileserver\projects\my app"
    )
    assert vscode_history_mod._uri_to_windows_path("file:////fileserver/projects/app") == r"\\fileserver\projects\app"
    assert vscode_history_mod._uri_to_windows_path("file://localhost/c%3A/repo") == "C:/repo"
    assert vscode_history_mod._uri_to_windows_path("file:///c%3A/Users/dev/app") == "C:/Users/dev/app"
    assert vscode_history_mod._uri_to_windows_path("untitled:Untitled-1") == ""
    assert vscode_history_mod._uri_to_windows_path("https://example.com/repo") == ""

    ws_file = tmp_path / "multi.code-workspace"
    ws_file.write_text("{}", encoding="utf-8")
    db_path = tmp_path / "state.vscdb"
    _write_vscode_state_db(
        db_path,
        [
            {"folderUri": "file://fileserver/projects/app"},
            {"workspace": {"id": "1", "configPath": ws_file.as_uri()}},
            {
                "workspace": {
                    "id": "2",
                    "configPath": "vscode-remote://wsl+Ubuntu/home/dev/proj.code-workspace",
                },
                "remoteAuthority": "wsl+Ubuntu",
            },
            {"fileUri": "untitled:Untitled-1"},
        ],
    )

    real_exists = os.path.exists

    def fake_exists(path: Any) -> bool:
        if path == r"\\fileserver\projects\app":
            return True
        return real_exists(path)

    monkeypatch.setattr(os.path, "exists", fake_exists)
    items = vscode_history_mod.load_recent_workspaces(str(db_path))

    assert [(item["type"], item["path"], item["is_remote"]) for item in items] == [
        ("folder", r"\\fileserver\projects\app", False),
        ("workspace", vscode_history_mod._uri_to_windows_path(ws_file.as_uri()), False),
        ("workspace", "vscode-remote://wsl+Ubuntu/home/dev/proj.code-workspace", True),
    ]


def test_vsc03_vanished_wal_during_getmtime_preserves_db_mtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "state.vscdb"
    wal_path = tmp_path / "state.vscdb-wal"
    db_path.write_bytes(b"db")

    real_getmtime = os.path.getmtime
    expected_mtime = real_getmtime(db_path)

    # Simulate WAL disappearing right when os.path.getmtime(wal_path) runs
    def racy_getmtime(path: Any) -> float:
        if str(path) == str(wal_path):
            raise FileNotFoundError(path)
        return real_getmtime(path)

    monkeypatch.setattr(os.path, "getmtime", racy_getmtime)
    assert vscode_history_mod.get_history_modified_time(str(db_path)) == expected_mtime

    # When WAL exists with a newer mtime, max(db, wal) is returned
    monkeypatch.setattr(os.path, "getmtime", real_getmtime)
    wal_path.write_bytes(b"wal")
    newer_ts = expected_mtime + 100
    os.utime(wal_path, (newer_ts, newer_ts))
    assert vscode_history_mod.get_history_modified_time(str(db_path)) == pytest.approx(newer_ts, abs=1.0)

    # Missing DB still returns 0
    assert vscode_history_mod.get_history_modified_time(str(tmp_path / "missing.vscdb")) == 0


def test_vsc04_find_product_json_covers_direct_user_system_and_versioned_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_app = tmp_path / "local"
    prog_files = tmp_path / "progfiles"
    home_dir = tmp_path / "home"
    appdata = tmp_path / "roaming"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.setenv("ProgramFiles", str(prog_files))
    monkeypatch.setenv("APPDATA", str(appdata))

    def fake_expanduser(path: str) -> str:
        return path.replace("~", str(home_dir))

    monkeypatch.setattr(os.path, "expanduser", fake_expanduser)

    # 1. System Installer direct layout (%ProgramFiles%\Microsoft VS Code\resources\app\product.json)
    sys_product = prog_files / "Microsoft VS Code" / "resources" / "app" / "product.json"
    sys_product.parent.mkdir(parents=True)
    sys_product.write_text(json.dumps({"sharedDataFolderName": ".vscode-shared"}), encoding="utf-8")
    shared_db = home_dir / ".vscode-shared" / "sharedStorage" / "state.vscdb"
    shared_db.parent.mkdir(parents=True)
    shared_db.write_bytes(b"")

    assert vscode_path_mod.find_vscode_product_json() == str(sys_product)
    assert vscode_path_mod.get_state_db_path() == str(shared_db)

    # 2. Standard User direct layout newer than System Installer
    user_product = local_app / "Programs" / "Microsoft VS Code" / "resources" / "app" / "product.json"
    user_product.parent.mkdir(parents=True)
    user_product.write_text(json.dumps({"sharedDataFolderName": ".vscode-user"}), encoding="utf-8")
    os.utime(sys_product, (1000, 1000))
    os.utime(user_product, (2000, 2000))
    assert vscode_path_mod.find_vscode_product_json() == str(user_product)

    # 3. Versioned subdir layout newer than direct installs
    ver_product = local_app / "Programs" / "Microsoft VS Code" / "1.99.0" / "resources" / "app" / "product.json"
    ver_product.parent.mkdir(parents=True)
    ver_product.write_text(json.dumps({"sharedDataFolderName": ".vscode-ver"}), encoding="utf-8")
    os.utime(ver_product, (3000, 3000))
    assert vscode_path_mod.find_vscode_product_json() == str(ver_product)
