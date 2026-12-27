# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportUnknownMemberType=false

import ctypes
import gc
import io
import json
import os
import tempfile
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from ctypes import COMError
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QGuiApplication, QImage, QPixmap

from core.utils import worker
from core.utils.icons import convert, extract, web_icon
from core.utils.icons import service as icon_service
from core.utils.icons.service import IconService, _Icon, _Key, _Priority
from core.utils.icons.sources import IconSource, WindowIcon
from core.utils.win32 import aumid
from tests.support.qt import wait

RPC_E_CHANGED_MODE = -2147417850


def _solid_qimage(color: tuple[int, int, int, int], size: int = 16) -> QImage:
    img = QImage(size, size, QImage.Format.Format_RGBA8888)
    img.fill(QColor(*color))
    return img


def _wait_until(predicate: Callable[[], object], timeout_ms: int = 3000) -> bool:
    steps = max(1, timeout_ms // 10)
    for _ in range(steps):
        if predicate():
            return True
        wait(10)
    return bool(predicate())


def _is_transparent(pixmap: QPixmap) -> bool:
    image = pixmap.toImage()
    for y in range(image.height()):
        for x in range(image.width()):
            if image.pixelColor(x, y).alpha() != 0:
                return False
    return True


def _make_service(monkeypatch: pytest.MonkeyPatch) -> IconService:
    monkeypatch.setattr(icon_service, "CoInitialize", lambda: 0)
    monkeypatch.setattr(icon_service, "CoUninitialize", lambda: None)
    return IconService()


# --- T06-1: HWND/PID reuse with identical image still emits icons_changed ---


def test_hwnd_reuse_with_identical_image_triggers_icons_changed(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hwnd = 1001
    current_owner = 101
    red = (220, 30, 30, 255)

    monkeypatch.setattr(icon_service, "_owner_and_title", lambda _src: (current_owner, None))
    monkeypatch.setattr(
        icon_service,
        "_load",
        lambda _key: _Icon(_solid_qimage(red), current_owner, None, True),
    )

    svc = _make_service(monkeypatch)
    try:
        revisions: list[int] = []
        svc.icons_changed.connect(lambda: revisions.append(svc.revision))

        first = svc.get_icon(WindowIcon(hwnd), 16, 1.0)
        assert first is not None and _is_transparent(first)
        assert _wait_until(lambda: len(revisions) == 1)
        assert svc.revision == 1

        loaded = svc.get_icon(WindowIcon(hwnd), 16, 1.0)
        assert loaded is not None and not _is_transparent(loaded)

        # OS reuses the HWND for a different process whose icon has identical pixel bytes
        current_owner = 202
        blank_again = svc.get_icon(WindowIcon(hwnd), 16, 1.0)
        assert blank_again is not None and _is_transparent(blank_again)

        assert _wait_until(lambda: len(revisions) == 2)
        assert svc.revision == 2

        reloaded = svc.get_icon(WindowIcon(hwnd), 16, 1.0)
        assert reloaded is not None and not _is_transparent(reloaded)
    finally:
        svc._stop()


# --- T06-2: _enforce_cache_limit re-checks owner and never breaks active waiters ---


def test_enforce_cache_limit_preserves_shown_and_skips_active_waiter(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hwnd = 2001
    key = _Key(WindowIcon(hwnd), 16, False)
    current_owner = 101
    green = (30, 200, 60, 255)

    svc = _make_service(monkeypatch)
    try:
        # Stop the background thread so we can drive the unlock-scan-relock interleaving deterministically
        svc._stop()
        svc._stopped = False

        # Populate stale entry for owner=101
        stale = _Icon(_solid_qimage((200, 20, 20, 255)), 101, None, True)
        with svc._lock:
            svc._cache[key] = stale
            svc._cache_bytes = icon_service._image_bytes(stale)
            svc._shown.add(key)

        raced = False

        def racing_owner_and_title(_src: IconSource) -> tuple[object, str | None]:
            nonlocal raced, current_owner
            if not raced:
                raced = True
                # Simulate HWND reuse + GUI get_icon() arriving during the unlocked scan window
                current_owner = 202
                pixmap = svc.get_icon(WindowIcon(hwnd), 16, 1.0)
                assert pixmap is not None and _is_transparent(pixmap)
            return current_owner, None

        monkeypatch.setattr(icon_service, "_owner_and_title", racing_owner_and_title)
        svc._enforce_cache_limit()

        with svc._lock:
            assert key in svc._waiting
            assert key in svc._shown
            assert key in svc._cache

        # Direct _evict while waiting must also preserve _shown
        with svc._lock:
            svc._evict(key)
            assert key not in svc._cache
            assert key in svc._shown
            assert svc._cache_bytes == 0

        # Also verify _enforce_cache_limit re-checks current.owner == owner before evicting
        reloaded_icon = _Icon(_solid_qimage(green), 202, None, True)
        with svc._lock:
            svc._waiting.clear()
            svc._cache[key] = stale
            svc._cache_bytes = icon_service._image_bytes(stale)

        def swap_owner_mid_scan(_src: IconSource) -> tuple[object, str | None]:
            with svc._lock:
                svc._cache[key] = reloaded_icon
                svc._cache_bytes = icon_service._image_bytes(reloaded_icon)
            return 202, None

        monkeypatch.setattr(icon_service, "_owner_and_title", swap_owner_mid_scan)
        svc._enforce_cache_limit()

        with svc._lock:
            assert svc._cache.get(key) is reloaded_icon
    finally:
        svc._stop()


# --- T06-3: popping _waiting before _load allows concurrent SHOWN re-enqueue ---


def test_concurrent_shown_request_during_inflight_load_requeues_and_preserves_shown(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hwnd = 3001
    key = _Key(WindowIcon(hwnd), 16, False)
    current_owner = 101
    blue = (40, 100, 230, 255)

    first_load_started = threading.Event()
    allow_first_load_finish = threading.Event()
    load_calls = 0

    def fake_load(_key: _Key) -> _Icon | None:
        nonlocal load_calls
        load_calls += 1
        if load_calls == 1:
            first_load_started.set()
            assert allow_first_load_finish.wait(timeout=3.0)
            # First window closed during _load()
            return None
        return _Icon(_solid_qimage(blue), current_owner, None, True)

    monkeypatch.setattr(icon_service, "_owner_and_title", lambda _src: (current_owner, None))
    monkeypatch.setattr(icon_service, "_load", fake_load)

    svc = _make_service(monkeypatch)
    try:
        revisions: list[int] = []
        svc.icons_changed.connect(lambda: revisions.append(svc.revision))

        blank1 = svc.get_icon(WindowIcon(hwnd), 16, 1.0)
        assert blank1 is not None and _is_transparent(blank1)
        assert first_load_started.wait(timeout=3.0)

        # Key must already be popped from _waiting before unlocked _load() runs
        with svc._lock:
            assert key not in svc._waiting

        # OS reuses HWND while first _load() is still in flight; GUI requests it
        current_owner = 202
        blank2 = svc.get_icon(WindowIcon(hwnd), 16, 1.0)
        assert blank2 is not None and _is_transparent(blank2)
        with svc._lock:
            assert svc._waiting.get(key) == _Priority.SHOWN

        # Let first _load() return None; _shown must stay intact and second _load() must run
        allow_first_load_finish.set()

        assert _wait_until(lambda: len(revisions) == 1)
        assert load_calls == 2
        with svc._lock:
            assert key in svc._shown

        final_pixmap = svc.get_icon(WindowIcon(hwnd), 16, 1.0)
        assert final_pixmap is not None and not _is_transparent(final_pixmap)
    finally:
        allow_first_load_finish.set()
        svc._stop()


# --- T06-4: QPixmaps live only on the GUI thread and are never destroyed off-GUI ---


def test_qpixmaps_are_created_and_destroyed_strictly_on_gui_thread(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not hasattr(_Icon, "pixmaps")

    gui_tid = threading.get_ident()
    destroy_threads: list[int] = []
    real_qpixmap = QPixmap

    class TrackedPixmap(QPixmap):
        @staticmethod
        def fromImage(
            image: QImage,
            flags: Qt.ImageConversionFlag = Qt.ImageConversionFlag.AutoColor,
        ) -> TrackedPixmap:
            return TrackedPixmap(real_qpixmap.fromImage(image, flags))

        def __del__(self) -> None:
            destroy_threads.append(threading.get_ident())

    monkeypatch.setattr(icon_service, "QPixmap", TrackedPixmap)

    hwnd = 4001
    current_owner = 101
    current_color = (220, 40, 40, 255)
    monkeypatch.setattr(icon_service, "_owner_and_title", lambda _src: (current_owner, None))
    monkeypatch.setattr(
        icon_service,
        "_load",
        lambda _key: _Icon(_solid_qimage(current_color), current_owner, None, True),
    )

    svc = _make_service(monkeypatch)
    try:
        revisions: list[int] = []
        svc.icons_changed.connect(lambda: revisions.append(svc.revision))

        svc.get_icon(WindowIcon(hwnd), 16, 1.0)
        assert _wait_until(lambda: len(revisions) == 1)

        # Populate GUI-thread QPixmap cache and immediately drop local reference
        pm1 = svc.get_icon(WindowIcon(hwnd), 16, 1.0)
        assert isinstance(pm1, TrackedPixmap)
        assert len(svc._pixmaps) == 1
        del pm1

        # Trigger replacement on the background worker thread
        current_owner = 202
        current_color = (40, 80, 220, 255)
        svc.get_icon(WindowIcon(hwnd), 16, 1.0)
        assert _wait_until(lambda: len(revisions) == 2)

        # Evict on a non-GUI thread and run GC there to ensure no QPixmap is held by _cache
        current_owner = 0
        worker_gc_done = threading.Event()

        def evict_on_bg_thread() -> None:
            svc._enforce_cache_limit()
            gc.collect()
            worker_gc_done.set()

        bg = threading.Thread(target=evict_on_bg_thread)
        bg.start()
        assert worker_gc_done.wait(timeout=3.0)
        bg.join(timeout=3.0)

        # Trigger GUI pruning via _on_icon_loaded
        svc._on_icon_loaded()
        gc.collect()

        assert svc._pixmaps == {}
        assert destroy_threads, "expected tracked QPixmap instances to be destroyed"
        assert all(tid == gui_tid for tid in destroy_threads)
    finally:
        svc._stop()


def test_grayscale_fallback_uses_gui_pixmap_cache_and_updates_when_loaded(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hwnd = 4002
    red = (220, 30, 30, 255)
    gray = (90, 90, 90, 255)

    monkeypatch.setattr(icon_service, "_owner_and_title", lambda _src: (101, None))
    monkeypatch.setattr(
        icon_service,
        "_load",
        lambda key: _Icon(_solid_qimage(gray if key.grayscale else red), 101, None, True),
    )

    svc = _make_service(monkeypatch)
    try:
        revisions: list[int] = []
        svc.icons_changed.connect(lambda: revisions.append(svc.revision))

        svc.get_icon(WindowIcon(hwnd), 16, 1.0)
        assert _wait_until(lambda: len(revisions) == 1)

        # Request grayscale while only colored is cached: immediately falls back to colored pixmap
        fallback = svc.get_icon(WindowIcon(hwnd), 16, 1.0, grayscale=True)
        assert fallback is not None
        assert fallback.toImage().pixelColor(0, 0).red() == 220

        # Once grayscale finishes loading, get_icon returns the grayscale pixmap
        assert _wait_until(lambda: len(revisions) == 2)
        gray_pm = svc.get_icon(WindowIcon(hwnd), 16, 1.0, grayscale=True)
        assert gray_pm is not None
        assert gray_pm.toImage().pixelColor(0, 0).red() == 90
    finally:
        svc._stop()


# --- T06-5 (service.py): COM balance, clean thread join, shutdown emit guard ---


@pytest.mark.parametrize(
    ("coinit_hr", "expected_uninit_calls"),
    [
        (0, 1),
        (1, 1),
        (RPC_E_CHANGED_MODE, 0),
    ],
)
def test_icon_service_balances_com_and_joins_on_stop(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
    coinit_hr: int,
    expected_uninit_calls: int,
) -> None:
    events: list[str] = []
    coinit_called = threading.Event()

    def fake_coinit() -> int:
        events.append("init")
        coinit_called.set()
        return coinit_hr

    def fake_couninit() -> None:
        events.append("uninit")

    monkeypatch.setattr(icon_service, "CoInitialize", fake_coinit)
    monkeypatch.setattr(icon_service, "CoUninitialize", fake_couninit)

    svc = IconService()
    assert coinit_called.wait(timeout=3.0)
    svc._stop()

    assert not svc._thread.is_alive()
    assert events.count("init") == 1
    assert events.count("uninit") == expected_uninit_calls


def test_icon_service_guards_emit_on_shutdown_and_runtime_error(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hwnd = 5001
    load_started = threading.Event()
    allow_finish = threading.Event()
    uninit_count = 0

    def fake_coinit() -> int:
        return 0

    def fake_couninit() -> None:
        nonlocal uninit_count
        uninit_count += 1

    def fake_load(_key: _Key) -> _Icon:
        load_started.set()
        assert allow_finish.wait(timeout=3.0)
        return _Icon(_solid_qimage((10, 20, 30, 255)), 111, None, True)

    monkeypatch.setattr(icon_service, "CoInitialize", fake_coinit)
    monkeypatch.setattr(icon_service, "CoUninitialize", fake_couninit)
    monkeypatch.setattr(icon_service, "_owner_and_title", lambda _src: (111, None))
    monkeypatch.setattr(icon_service, "_load", fake_load)

    svc = IconService()
    emitted: list[int] = []
    svc.icons_changed.connect(lambda: emitted.append(1))

    svc.get_icon(WindowIcon(hwnd), 16, 1.0)
    assert load_started.wait(timeout=3.0)

    # Stop concurrently while _load is running; worker must not emit after _stopped
    stop_thread = threading.Thread(target=svc._stop)
    stop_thread.start()
    assert _wait_until(lambda: svc._stopped)
    allow_finish.set()
    stop_thread.join(timeout=3.0)

    wait(50)
    assert not svc._thread.is_alive()
    assert emitted == []
    assert uninit_count == 1


def test_icon_service_catches_runtime_error_from_deleted_signal_emit(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uninit_count = 0
    emit_attempted = threading.Event()

    monkeypatch.setattr(icon_service, "CoInitialize", lambda: 0)
    monkeypatch.setattr(icon_service, "CoUninitialize", lambda: None)

    def count_uninit() -> None:
        nonlocal uninit_count
        uninit_count += 1

    monkeypatch.setattr(icon_service, "CoUninitialize", count_uninit)
    monkeypatch.setattr(icon_service, "_owner_and_title", lambda _src: (111, None))
    monkeypatch.setattr(
        icon_service,
        "_load",
        lambda _key: _Icon(_solid_qimage((10, 20, 30, 255)), 111, None, True),
    )

    class DeadSignal:
        def emit(self) -> None:
            emit_attempted.set()
            raise RuntimeError("wrapped C/C++ object has been deleted")

    svc = IconService()
    try:
        monkeypatch.setattr(svc, "_icon_loaded", DeadSignal())
        svc.get_icon(WindowIcon(5002), 16, 1.0)
        assert emit_attempted.wait(timeout=3.0)
    finally:
        svc._stop()

    assert not svc._thread.is_alive()
    assert uninit_count == 1


# --- T06-5 (extract.py) & T05-7 (aumid.py): COM init/uninit balance & release order ---


@pytest.mark.parametrize(
    ("coinit_hr", "expected_uninit"),
    [
        (0, True),
        (1, True),
        (RPC_E_CHANGED_MODE, False),
    ],
)
def test_get_shell_icon_balances_com_and_releases_factory_before_uninit(
    monkeypatch: pytest.MonkeyPatch,
    coinit_hr: int,
    expected_uninit: bool,
) -> None:
    events: list[str] = []

    class FakeFactory:
        def GetImage(self, _size: Any, _flags: int) -> int:
            events.append("get_image")
            return 1234

        def __del__(self) -> None:
            events.append("factory_released")

    monkeypatch.setattr(extract, "CoInitialize", lambda: (events.append("init"), coinit_hr)[1])
    monkeypatch.setattr(extract, "CoUninitialize", lambda: events.append("uninit"))
    monkeypatch.setattr(extract, "SHCreateItemFromParsingName", lambda _p: FakeFactory())
    expected_img = Image.new("RGBA", (16, 16))
    monkeypatch.setattr(extract, "hbitmap_to_image", lambda _h: expected_img)

    result = extract.get_shell_icon("shell:AppsFolder\\Test!App", 16)
    assert result is expected_img
    assert events.count("init") == 1
    assert ("uninit" in events) is expected_uninit
    if expected_uninit:
        assert events.index("factory_released") < events.index("uninit")


def test_get_shell_icon_balances_com_on_none_factory_and_com_error(monkeypatch: pytest.MonkeyPatch) -> None:
    uninit_calls = 0

    def fake_uninit() -> None:
        nonlocal uninit_calls
        uninit_calls += 1

    monkeypatch.setattr(extract, "CoInitialize", lambda: 0)
    monkeypatch.setattr(extract, "CoUninitialize", fake_uninit)
    monkeypatch.setattr(extract, "SHCreateItemFromParsingName", lambda _p: None)
    assert extract.get_shell_icon("shell:AppsFolder\\Missing!App", 16) is None
    assert uninit_calls == 1

    class FailingFactory:
        def GetImage(self, _size: Any, _flags: int) -> int:
            raise COMError(-2147467259, "E_FAIL", (None, None, None, 0, None))

    monkeypatch.setattr(extract, "SHCreateItemFromParsingName", lambda _p: FailingFactory())
    assert extract.get_shell_icon("shell:AppsFolder\\Fail!App", 16) is None
    assert uninit_calls == 2


@pytest.mark.parametrize(
    ("coinit_hr", "expected_uninit"),
    [
        (0, True),
        (1, True),
        (RPC_E_CHANGED_MODE, False),
    ],
)
def test_aumid_window_and_shortcut_balance_com_and_release_store_before_uninit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    coinit_hr: int,
    expected_uninit: bool,
) -> None:
    events: list[str] = []

    class FakeStore:
        def __del__(self) -> None:
            events.append("store_released")

    monkeypatch.setattr(aumid, "CoInitialize", lambda: (events.append("init"), coinit_hr)[1])
    monkeypatch.setattr(aumid, "CoUninitialize", lambda: events.append("uninit"))
    monkeypatch.setattr(aumid, "SHGetPropertyStoreForWindow", lambda _hwnd: FakeStore())
    monkeypatch.setattr(aumid, "get_string_property", lambda _store, _key: "Contoso.App!Id")

    assert aumid.get_aumid_for_window(1234) == "Contoso.App!Id"
    assert events.count("init") == 1
    assert ("uninit" in events) is expected_uninit
    if expected_uninit:
        assert events.index("store_released") < events.index("uninit")

    # Fallback path when store is None still balances COM before calling process fallback
    events.clear()
    monkeypatch.setattr(aumid, "SHGetPropertyStoreForWindow", lambda _hwnd: None)
    monkeypatch.setattr(aumid, "_window_pid", lambda _hwnd: 77)
    monkeypatch.setattr(aumid, "get_aumid_for_process", lambda _pid: "Fallback.App!Id")
    assert aumid.get_aumid_for_window(1234) == "Fallback.App!Id"
    assert events.count("init") == 1
    assert ("uninit" in events) is expected_uninit

    # Shortcut missing on disk does not call CoInitialize at all
    events.clear()
    missing = str(tmp_path / "does-not-exist.lnk")
    assert aumid.get_aumid_from_shortcut(missing) is None
    assert events == []

    # Existing shortcut balances COM and releases store before CoUninitialize
    shortcut = tmp_path / "app.lnk"
    shortcut.write_bytes(b"lnk")
    monkeypatch.setattr(aumid, "SHGetPropertyStoreFromParsingName", lambda _p: FakeStore())
    monkeypatch.setattr(aumid, "get_string_property", lambda _store, _key: "Shortcut.App!Id")
    assert aumid.get_aumid_from_shortcut(str(shortcut)) == "Shortcut.App!Id"
    assert events.count("init") == 1
    assert ("uninit" in events) is expected_uninit
    if expected_uninit:
        assert events.index("store_released") < events.index("uninit")


# --- T06-6: hbitmap_to_image deletes HBITMAP on all paths and checks GetDC ---


def test_hbitmap_to_image_always_deletes_hbitmap_and_checks_getdc(monkeypatch: pytest.MonkeyPatch) -> None:
    deleted: list[int] = []
    released_dcs: list[int] = []
    getdibits_calls = 0

    monkeypatch.setattr(convert, "DeleteObject", lambda h: (deleted.append(h), True)[1])
    monkeypatch.setattr(convert, "ReleaseDC", lambda _hwnd, hdc: (released_dcs.append(hdc), 1)[1])

    # Null handle returns None without calling DeleteObject
    assert convert.hbitmap_to_image(0) is None
    assert deleted == []

    # GetObject() == 0 early return still deletes hbitmap
    monkeypatch.setattr(convert, "GetObject", lambda _h, _sz, _ptr: 0)
    assert convert.hbitmap_to_image(42) is None
    assert deleted == [42]

    # Zero dimension bitmap still deletes hbitmap
    def fake_getobject_zero(_h: int, _sz: int, ptr: Any) -> int:
        bmp = ctypes.cast(ptr, ctypes.POINTER(convert.BITMAP)).contents
        bmp.bmWidth = 0
        bmp.bmHeight = 16
        return ctypes.sizeof(convert.BITMAP)

    monkeypatch.setattr(convert, "GetObject", fake_getobject_zero)
    assert convert.hbitmap_to_image(43) is None
    assert deleted == [42, 43]

    # GetDC(None) == 0 returns None without calling GetDIBits or ReleaseDC, and deletes hbitmap
    def fake_getobject_valid(_h: int, _sz: int, ptr: Any) -> int:
        bmp = ctypes.cast(ptr, ctypes.POINTER(convert.BITMAP)).contents
        bmp.bmWidth = 2
        bmp.bmHeight = -2  # top-down DIB height
        return ctypes.sizeof(convert.BITMAP)

    def fake_getdibits(*_args: Any) -> int:
        nonlocal getdibits_calls
        getdibits_calls += 1
        return 2

    monkeypatch.setattr(convert, "GetObject", fake_getobject_valid)
    monkeypatch.setattr(convert, "GetDC", lambda _hwnd: 0)
    monkeypatch.setattr(convert, "GetDIBits", fake_getdibits)
    assert convert.hbitmap_to_image(44) is None
    assert getdibits_calls == 0
    assert released_dcs == []
    assert deleted == [42, 43, 44]

    # Valid top-down DIB succeeds, releases DC, and deletes hbitmap
    monkeypatch.setattr(convert, "GetDC", lambda _hwnd: 999)
    img = convert.hbitmap_to_image(45)
    assert img is not None and img.size == (2, 2)
    assert getdibits_calls == 1
    assert released_dcs == [999]
    assert deleted == [42, 43, 44, 45]

    # Exception before GetDC (e.g. allocation error) still deletes hbitmap
    def fake_getobject_huge(_h: int, _sz: int, ptr: Any) -> int:
        bmp = ctypes.cast(ptr, ctypes.POINTER(convert.BITMAP)).contents
        bmp.bmWidth = 10**9
        bmp.bmHeight = 10**9
        return ctypes.sizeof(convert.BITMAP)

    monkeypatch.setattr(convert, "GetObject", fake_getobject_huge)
    with pytest.raises((MemoryError, OverflowError, ValueError)):
        convert.hbitmap_to_image(46)
    assert deleted == [42, 43, 44, 45, 46]


# --- T06-7: web_icon.py unique atomic temp files ---


def test_get_web_icon_concurrent_downloads_do_not_collide(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeResponse(io.BytesIO):
        status = 200

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            self.close()

    def fake_open(url: str, _timeout: float) -> Any:
        if url.endswith("/manifest.webmanifest"):
            return FakeResponse(json.dumps({"icons": [{"src": "icon.png", "sizes": "192x192"}]}).encode())
        if url.endswith("/icon.png"):
            site = url.split("://", 1)[1].split("/", 1)[0]
            return FakeResponse(f"PNG-{site}".encode())
        site = url.split("://", 1)[1].split("/", 1)[0]
        html_doc = f'<html><head><title>{site}</title><link rel="manifest" href="/manifest.webmanifest"></head></html>'
        return FakeResponse(html_doc.encode())

    monkeypatch.setattr(web_icon, "_open", fake_open)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))

    urls = [f"https://site-{i}.example.test" for i in range(12)]
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(web_icon.get_web_icon, urls))

    paths = [path for path, _title in results]
    assert all(path is not None for path in paths)
    assert len(set(paths)) == len(urls)

    for i, (path, title) in enumerate(results):
        assert path is not None
        assert title == f"site-{i}.example.test"
        assert Path(path).read_bytes() == f"PNG-site-{i}.example.test".encode()

    # No leftover staging .tmp files
    assert list(tmp_path.glob("*.tmp")) == []


def test_get_web_icon_cleans_up_staging_file_on_replace_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FakeResponse(io.BytesIO):
        status = 200

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            self.close()

    def fake_open(url: str, _timeout: float) -> Any:
        if url.endswith("/manifest.webmanifest"):
            return FakeResponse(json.dumps({"icons": [{"src": "icon.png", "sizes": "192x192"}]}).encode())
        if url.endswith("/icon.png"):
            return FakeResponse(b"PNG-DATA")
        return FakeResponse(
            b'<html><head><title>Fail</title><link rel="manifest" href="/manifest.webmanifest"></head></html>'
        )

    def fail_replace(_src: str, _dst: str) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(web_icon, "_open", fake_open)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(os, "replace", fail_replace)

    path, title = web_icon.get_web_icon("https://fail.example.test")
    assert (path, title) == (None, None)
    assert list(tmp_path.iterdir()) == []


# --- T06-8: worker.py discards signals if Thread.start() fails ---


def test_run_in_worker_rolls_back_running_set_on_thread_start_failure(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_start(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    before = set(worker._running)

    with pytest.raises(RuntimeError, match="can't start new thread"):
        worker.run_in_worker(lambda: 1, lambda _r, _e: None, "failed")

    assert worker._running == before
