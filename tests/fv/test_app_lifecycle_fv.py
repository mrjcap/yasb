# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

from __future__ import annotations

import ctypes
import struct
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QGuiApplication

from core.app import watcher
from core.app.update import service as update_service
from core.app.update.service import ReleaseInfo


class _FakeBarManager(QObject):
    config_modified = pyqtSignal()
    qml_changed = pyqtSignal(str)

    def __init__(self, folders: set[Path]) -> None:
        super().__init__()
        self._folders = folders

    def uses_file(self, _path: str) -> bool:
        return True

    def qml_folders(self) -> set[Path]:
        return set(self._folders)


def _encode_notify_entry(name: str, *, action: int = 3, next_offset: int | None = None) -> bytes:
    encoded = name.encode("utf-16-le")
    raw = struct.pack("<III", 0, action, len(encoded)) + encoded
    # Align to 4 bytes just like Win32 FILE_NOTIFY_INFORMATION
    pad = (-len(raw)) % 4
    raw += b"\x00" * pad
    if next_offset is None:
        return raw
    return struct.pack("<I", len(raw)) + raw[4:]


def test_life_001_config_watcher_stop_disconnects_and_ignores_late_config_modified(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_dir = tmp_path / "config"
    outside_dir = tmp_path / "outside"
    cfg_dir.mkdir()
    outside_dir.mkdir()
    monkeypatch.setattr(watcher, "get_config_dir", lambda: str(cfg_dir))
    monkeypatch.setattr(watcher, "get_config_path", lambda: str(cfg_dir / "config.yaml"))

    created_watches: list[Any] = []

    class FakeFolderWatch:
        def __init__(self, folder: Path, *, recursive: bool, on_change: Any) -> None:
            self.folder = folder
            self.recursive = recursive
            self.on_change = on_change
            self.closed = False
            created_watches.append(self)

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(watcher, "FolderWatch", FakeFolderWatch)
    mgr = _FakeBarManager(set())
    cw = watcher.ConfigWatcher(cast(Any, mgr))
    assert len(created_watches) == 1

    cw.stop()
    assert cw._stopped is True
    assert cw._watches == []
    assert all(w.closed for w in created_watches)

    # Late config_modified with a brand-new outside folder must NOT allocate new FolderWatch handles
    mgr._folders.add(outside_dir)
    mgr.config_modified.emit()
    assert len(created_watches) == 1
    assert cw._watches == []

    # Direct invocation of _watch_outside must also be a no-op once stopped
    cw._watch_outside()
    assert len(created_watches) == 1
    assert cw._watches == []


def test_life_002_folder_watch_read_stops_dispatching_batch_after_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _encode_notify_entry("first.qml", next_offset=1) + _encode_notify_entry("second.qml")
    seen: list[str] = []

    watch = watcher.FolderWatch.__new__(watcher.FolderWatch)
    watch.folder = tmp_path
    watch._recursive = False
    watch._closed = False
    watch._pending = False
    watch._handle = 1
    watch._event = 2
    watch._overlapped = watcher.OVERLAPPED()
    cast(Any, watch)._buffer = (ctypes.c_char * len(payload)).from_buffer_copy(payload)
    watch._notifier = cast(Any, SimpleNamespace(setEnabled=lambda _enabled: None))

    def on_change(path: str) -> None:
        seen.append(Path(path).name)
        watch.close()

    watch._on_change = on_change

    monkeypatch.setattr(watcher, "GetOverlappedResult", lambda *_a: (True, len(payload)))
    monkeypatch.setattr(watcher, "GetLastError", lambda: 0)
    monkeypatch.setattr(watcher, "CancelIoEx", lambda *_a: True)
    monkeypatch.setattr(watcher, "CloseHandle", lambda *_a: True)
    monkeypatch.setattr(watch, "_listen", lambda: True)

    watch._read()
    assert watch._closed is True
    assert seen == ["first.qml"]


def test_life_003_update_checker_callback_snapshot_prevents_skip_on_concurrent_remove(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = ReleaseInfo(
        version="9.9.9",
        changelog="notes",
        download_url="https://github.com/amnweb/yasb/releases/download/v9.9.9/yasb-9.9.9-x64.msi",
        asset_name="yasb-9.9.9-x64.msi",
        asset_size=123,
        architecture="x64",
    )
    called: list[str] = []

    class FakeService:
        current_channel = "stable"

        def should_check_for_updates(self) -> bool:
            return True

        def check_for_updates(self, timeout: int = 10) -> ReleaseInfo:
            return release

        def update_last_check_time(self) -> None:
            pass

    class FakeNotifier:
        def show(self, **_kwargs: Any) -> None:
            pass

    monkeypatch.setattr(update_service, "_update_checker_started", False)
    monkeypatch.setattr(update_service, "get_update_service", lambda: FakeService())
    monkeypatch.setattr(update_service, "ToastNotifier", FakeNotifier)
    callbacks: list[Any] = []
    monkeypatch.setattr(update_service, "_update_callbacks", callbacks)

    def cb1(_info: ReleaseInfo) -> None:
        called.append("cb1")
        callbacks.remove(cb1)

    def cb2(_info: ReleaseInfo) -> None:
        called.append("cb2")

    update_service.register_update_callback(cb1)
    update_service.register_update_callback(cb2)

    update_service.start_update_checker()
    for t in threading.enumerate():
        if t.name == "UpdateChecker":
            t.join(timeout=2.0)

    assert called == ["cb1", "cb2"]
    assert callbacks == [cb2]


def test_life_004_cleanup_subsystems_stops_graphics_memory_before_closing_bars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LIFE-004: YASBApplication._cleanup_subsystems stops GraphicsMemory before bars/windows close."""
    from types import SimpleNamespace

    from core.app import application as app_mod

    order: list[str] = []
    monkeypatch.setattr(app_mod, "close_windows", lambda: order.append("close_windows"))
    monkeypatch.setattr(app_mod, "close_alerts", lambda: order.append("close_alerts"))

    fake_app = SimpleNamespace(
        _watcher=SimpleNamespace(stop=lambda: order.append("watcher")),
        _graphics_memory=SimpleNamespace(stop=lambda: order.append("graphics_memory")),
        _tray=SimpleNamespace(close=lambda: order.append("tray")),
        _bars=SimpleNamespace(shutdown=lambda: order.append("bars")),
        _setup=None,
        _addon_updates=None,
    )
    fake_app._stop_watching = lambda: app_mod.YASBApplication._stop_watching(fake_app)  # type: ignore[arg-type]
    app_mod.YASBApplication._cleanup_subsystems(fake_app)  # type: ignore[arg-type]

    assert order.index("graphics_memory") < order.index("bars")
    assert order.index("graphics_memory") < order.index("close_windows")
