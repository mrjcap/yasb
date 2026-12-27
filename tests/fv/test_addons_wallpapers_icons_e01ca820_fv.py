# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportUnknownMemberType=false

"""Regression tests for e01ca820 merges and new defects (ADDONS-006..008, ICON-03)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import threading
import zipfile
from ctypes.wintypes import RECT
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from PyQt6.QtCore import QMessageLogContext, QObject, QtMsgType, pyqtSignal, qInstallMessageHandler
from PyQt6.QtGui import QColor, QGuiApplication, QImage

from core import widget_files
from core.addons import app as addons_app
from core.addons import operations
from core.addons import settings as addon_settings
from core.addons.window import Addons
from core.cli.addons import CLIAddonsHandler
from core.services.wallpapers import engine as engine_mod
from core.services.wallpapers import manager as manager_mod
from core.services.wallpapers.engine import WallpaperEngine
from core.services.wallpapers.manager import WallpaperManager
from core.utils.icons import service as icon_service
from core.utils.icons.service import IconService, _Icon, _Key, _Priority
from core.utils.icons.sources import WindowIcon
from tests.support.qt import wait


def _zip_bytes(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for rel, body in files.items():
            archive.writestr(rel, body)
    return buf.getvalue()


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


# ---------------------------------------------------------------------------
# ADDONS-006: atomic write_files_list() and fail-closed changed()
# ---------------------------------------------------------------------------


def test_addons_006_write_files_list_atomic_and_cleans_up_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "author.note"
    folder.mkdir()
    (folder / "Note.qml").write_text("Item { id: v1 }\n", encoding="utf-8")
    operations.write_files_list(folder)
    original = (folder / operations.FILES_LIST).read_text(encoding="utf-8")
    assert not list(folder.glob(f"{operations._FILES_LIST_TMP_PREFIX}*"))
    assert json.loads(original) == {"Note.qml": hashlib.sha256((folder / "Note.qml").read_bytes()).hexdigest()}

    (folder / "Note.qml").write_text("Item { id: v2 }\n", encoding="utf-8")

    def fail_replace(_src: Any, _dst: Any) -> None:
        raise OSError("replace denied")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace denied"):
        operations.write_files_list(folder)

    assert (folder / operations.FILES_LIST).read_text(encoding="utf-8") == original
    assert not list(folder.glob(f"{operations._FILES_LIST_TMP_PREFIX}*"))


@pytest.mark.parametrize("payload", ["{truncated", "[]", "null", '"str"', "123"])
def test_addons_006_changed_fails_closed_on_corrupt_or_non_dict_install_json(tmp_path: Path, payload: str) -> None:
    folder = tmp_path / "author.note"
    folder.mkdir()
    (folder / "Note.qml").write_text("Item {}\n", encoding="utf-8")
    (folder / operations.FILES_LIST).write_text(payload, encoding="utf-8")

    assert operations.changed(folder) is True


def test_addons_006_changed_handles_missing_unreadable_and_fingerprint_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "author.note"
    folder.mkdir()
    (folder / "Note.qml").write_text("Item {}\n", encoding="utf-8")

    # Missing .install.json returns False (legacy install / builtin copy)
    assert operations.changed(folder) is False

    operations.write_files_list(folder)
    assert operations.changed(folder) is False

    # Unreadable .install.json fails closed
    orig_read_text = Path.read_text

    def fail_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == operations.FILES_LIST:
            raise PermissionError("locked")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_read)
    assert operations.changed(folder) is True

    # OSError during _fingerprints fails closed instead of crashing GUI thread
    monkeypatch.setattr(Path, "read_text", orig_read_text)
    monkeypatch.setattr(
        operations,
        "_fingerprints",
        lambda _f: (_ for _ in ()).throw(OSError("file vanished mid-scan")),
    )
    assert operations.changed(folder) is True


# ---------------------------------------------------------------------------
# ADDONS-007: TOCTOU re-check before destructive swap
# ---------------------------------------------------------------------------


def test_addons_007_install_release_refuses_to_overwrite_edits_made_during_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "author.note"
    folder.mkdir()
    (folder / "Note.qml").write_text("// v1\n", encoding="utf-8")
    (folder / "manifest.json").write_text(json.dumps({"id": "author.note", "version": 1}), encoding="utf-8")
    operations.write_files_list(folder)

    payload = _zip_bytes(
        {
            "Note.qml": "// v2\n",
            "manifest.json": json.dumps({"id": "author.note", "version": 2}),
        }
    )

    def racing_download(_path: str) -> bytes:
        # User saves an edit while the update archive is downloading
        (folder / "Note.qml").write_text("// user edit\n", encoding="utf-8")
        return payload

    monkeypatch.setattr(operations, "addons_file", racing_download)
    monkeypatch.setattr(operations, "report_install", lambda *_args: None)

    entry = {"id": "author.note", "type": "widget", "title": "Note"}
    chosen = {"version": 2, "sha256": hashlib.sha256(payload).hexdigest()}

    with pytest.raises(operations.AddonChangedError):
        operations.install_release(entry, chosen, folder, replace_changed=False)

    assert (folder / "Note.qml").read_text(encoding="utf-8") == "// user edit\n"

    # Explicit consent proceeds and refreshes .install.json
    operations.install_release(entry, chosen, folder, replace_changed=True)
    assert (folder / "Note.qml").read_text(encoding="utf-8") == "// v2\n"
    assert operations.changed(folder) is False


def test_addons_007_install_repository_refuses_to_overwrite_edits_made_during_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = "https://github.com/author/note"
    folder = tmp_path / "author.note"
    folder.mkdir()
    (folder / "Note.qml").write_text("// v1\n", encoding="utf-8")
    (folder / "manifest.json").write_text(json.dumps({"id": "author.note", "version": 1}), encoding="utf-8")
    operations.write_files_list(folder)

    manifest_v2 = {"id": "author.note", "type": "widget", "title": "Note", "description": "N", "version": 2}
    payload = _zip_bytes(
        {
            "repo-main/Note.qml": "// v2\n",
            "repo-main/manifest.json": json.dumps(manifest_v2),
        }
    )

    def racing_download(_url: str) -> bytes:
        (folder / "Note.qml").write_text("// user edit\n", encoding="utf-8")
        return payload

    monkeypatch.setattr(operations, "download", racing_download)

    with pytest.raises(operations.AddonChangedError):
        operations.install_repository(repo, manifest_v2, folder, replace_changed=False)

    assert (folder / "Note.qml").read_text(encoding="utf-8") == "// user edit\n"


def test_addons_007_window_update_emits_confirm_on_toctou_edit_and_allows_consent(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "author.note"
    folder.mkdir()
    (folder / "Note.qml").write_text("// v1\n", encoding="utf-8")
    (folder / "manifest.json").write_text(json.dumps({"id": "author.note", "version": 1}), encoding="utf-8")
    operations.write_files_list(folder)

    payload = _zip_bytes(
        {
            "Note.qml": "// v2\n",
            "manifest.json": json.dumps({"id": "author.note", "version": 2}),
        }
    )
    index = {
        "author.note": {
            "id": "author.note",
            "type": "widget",
            "title": "Note",
            "versions": [{"version": 2, "sha256": hashlib.sha256(payload).hexdigest()}],
        }
    }
    monkeypatch.setattr(operations, "addons_index", lambda: index)
    monkeypatch.setattr(operations, "installed", list)
    monkeypatch.setattr(operations, "report_install", lambda *_args: None)

    edit_once = [True]

    def racing_download(_path: str) -> bytes:
        if edit_once[0]:
            edit_once[0] = False
            (folder / "Note.qml").write_text("// saved mid-update\n", encoding="utf-8")
        return payload

    monkeypatch.setattr(operations, "addons_file", racing_download)

    addons = Addons()
    addons._installed = [
        {
            "id": "author.note",
            "type": "widget",
            "title": "Note",
            "version": 1,
            "source": "yasb-addons",
            "external": False,
            "update": 2,
            "note": "",
            "problem": "",
            "folder": str(folder),
        }
    ]
    confirms: list[tuple[str, str]] = []
    addons.updateNeedsConfirm.connect(lambda aid, title: confirms.append((aid, title)))

    assert addons.changed("author.note") is False
    addons.update("author.note")
    assert _wait_until(lambda: confirms == [("author.note", "Note")] and addons.busy == [])
    assert (folder / "Note.qml").read_text(encoding="utf-8") == "// saved mid-update\n"

    addons.update("author.note", True)
    assert _wait_until(lambda: addons.busy == [])
    assert (folder / "Note.qml").read_text(encoding="utf-8") == "// v2\n"
    assert operations.changed(folder) is False


def test_addons_007_cli_update_handles_toctou_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert addon_settings.save(addon_settings.Settings(notice_seen=True))
    monkeypatch.setattr(widget_files, "USER_WIDGETS_DIR", tmp_path)
    monkeypatch.setattr(operations, "DEFAULT_CONFIG_DIRECTORY", str(tmp_path))

    folder = tmp_path / "author.note"
    folder.mkdir()
    (folder / "Note.qml").write_text("// v1\n", encoding="utf-8")
    (folder / "manifest.json").write_text(json.dumps({"id": "author.note", "version": 1}), encoding="utf-8")
    operations.write_files_list(folder)

    payload = _zip_bytes(
        {
            "Note.qml": "// v2\n",
            "manifest.json": json.dumps({"id": "author.note", "version": 2}),
        }
    )
    index = {
        "author.note": {
            "id": "author.note",
            "type": "widget",
            "author": "author",
            "title": "Note",
            "description": "N",
            "versions": [{"version": 2, "released": "2026-01-02", "sha256": hashlib.sha256(payload).hexdigest()}],
        }
    }
    monkeypatch.setattr(operations, "addons_index", lambda: index)
    monkeypatch.setattr(operations, "report_install", lambda *_args: None)

    def racing_download(_path: str) -> bytes:
        (folder / "Note.qml").write_text("// cli race edit\n", encoding="utf-8")
        return payload

    monkeypatch.setattr(operations, "addons_file", racing_download)

    rc = CLIAddonsHandler().update("author.note")
    out = capsys.readouterr().out
    assert rc == 1
    assert "you changed files" in out
    assert (folder / "Note.qml").read_text(encoding="utf-8") == "// cli race edit\n"


# ---------------------------------------------------------------------------
# ADDONS-008: reopen() validation, unfrozen args, and detached spawn helper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_id", ["", "../evil", "author.note --flag", "not_an_id", "a.1bad", "a.b/c"])
def test_addons_008_reopen_and_relaunch_args_reject_invalid_ids(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    quits: list[int] = []
    spawned: list[Any] = []
    monkeypatch.setattr(QGuiApplication, "quit", lambda: quits.append(1))
    monkeypatch.setattr(addons_app.QProcess, "startDetached", lambda *args: (spawned.append(args), (True, 123))[1])

    addons = Addons()
    addons.reopen(bad_id)
    assert addons.reopening is None
    assert quits == []
    assert addons_app._relaunch_args(bad_id) is None
    assert addons_app._start_reopen(bad_id) is False
    assert spawned == []


def test_addons_008_reopen_normalizes_valid_id_and_builds_frozen_and_unfrozen_args(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    quits: list[int] = []
    spawned: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(QGuiApplication, "quit", lambda: quits.append(1))
    monkeypatch.setattr(
        addons_app.QProcess, "startDetached", lambda exe, args: (spawned.append((exe, args)), (True, 42))[1]
    )

    addons = Addons()
    addons.reopen("Author.Clock")
    assert addons.reopening == "author.clock"
    assert quits == [1]

    with patch.object(sys, "frozen", True, create=True):
        assert addons_app._relaunch_args("Author.Clock") == ["yasb-addons://author.clock", "--restart-wait"]

    script_path = str(Path("src/core/addons/app.py"))
    with patch.object(sys, "frozen", False, create=True), patch.object(sys, "argv", [script_path]):
        args = addons_app._relaunch_args("Author.Clock")
        assert args == [os.path.abspath(script_path), "yasb-addons://author.clock", "--restart-wait"]
        assert addons_app._start_reopen("Author.Clock") is True
        assert spawned == [(sys.executable, args)]


def test_addons_008_start_reopen_logs_warning_when_start_detached_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(addons_app.QProcess, "startDetached", lambda *_args: (False, 0))
    with caplog.at_level("WARNING"):
        assert addons_app._start_reopen("author.clock") is False
    assert any("Failed to relaunch Addons window" in rec.message for rec in caplog.records)


def test_addons_008_main_with_reopen_closes_link_server_before_addons_wait(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class FakeWindow:
        def winId(self) -> int:
            return 123

        def setProperty(self, _name: str, _value: Any) -> None:
            pass

    class FakeLinkServer:
        def __init__(self, _parent: Any = None) -> None:
            pass

        def attach(self, _window: Any) -> None:
            events.append("attach")

        def close(self) -> None:
            events.append("close")

    class FakeAddons:
        reopening = None

        def setParent(self, _parent: Any) -> None:
            pass

        def refresh(self) -> None:
            pass

        def wait(self) -> None:
            events.append("wait")

    class FakeComponent:
        def __init__(self, _engine: Any, _url: Any) -> None:
            pass

        def createWithInitialProperties(self, _props: dict[str, Any]) -> FakeWindow:
            return FakeWindow()

    class FakeEngine:
        def addImportPath(self, _path: str) -> None:
            pass

    monkeypatch.setattr(addons_app, "init_logger", lambda **_k: None)
    monkeypatch.setattr(addons_app, "set_defaults", lambda: None)
    monkeypatch.setattr(addons_app, "QGuiApplication", lambda _argv: qapp)
    monkeypatch.setattr(addons_app, "qmlRegisterUncreatableType", lambda *_a: None)
    monkeypatch.setattr(addons_app, "qmlRegisterSingletonType", lambda *_a: None)
    monkeypatch.setattr(addons_app, "_LinkServer", FakeLinkServer)
    monkeypatch.setattr(addons_app, "Addons", FakeAddons)
    monkeypatch.setattr(addons_app, "QQmlEngine", FakeEngine)
    monkeypatch.setattr(addons_app, "QQmlComponent", FakeComponent)
    monkeypatch.setattr(addons_app, "QWindow", FakeWindow)
    monkeypatch.setattr(addons_app, "enable_mica", lambda _hwnd: False)
    monkeypatch.setattr(addons_app, "extend_into_title_bar", lambda _w: None)
    monkeypatch.setattr(addons_app, "show_in_place", lambda _w, _name: None)
    monkeypatch.setattr(addons_app.QTimer, "singleShot", lambda _ms, _fn: None)
    monkeypatch.setattr(qapp, "exec", lambda: (events.append("exec"), 0)[1])
    monkeypatch.setattr(addons_app.sip, "delete", lambda _obj: None)

    result, reopening = addons_app._main_with_reopen()
    assert (result, reopening) == (0, None)
    assert events == ["attach", "exec", "close", "wait"]


def test_addons_008_send_to_open_window_default_timeout_is_10s() -> None:
    import inspect

    assert inspect.signature(addons_app._send_to_open_window).parameters["timeout"].default == 10.0


# ---------------------------------------------------------------------------
# ADDONS-002 merge check: stale _went_offline dropped after refresh()
# ---------------------------------------------------------------------------


def test_addons_went_offline_ignores_stale_epoch(qapp: QGuiApplication) -> None:
    addons = Addons()
    addons._state = "ready"
    addons._readme_epoch = 2

    addons._went_offline("old timeout", epoch=1)
    assert addons.state == "ready"

    addons._went_offline("current timeout", epoch=2)
    assert addons.state == "failed"
    assert addons.error == "current timeout"


# ---------------------------------------------------------------------------
# ICON-03: stale pre-reload loads discarded on theme switch
# ---------------------------------------------------------------------------


def test_icon_03_stale_inflight_load_after_reload_all_is_discarded_and_requeues(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(icon_service, "CoInitialize", lambda: 0)
    monkeypatch.setattr(icon_service, "CoUninitialize", lambda: None)

    light_color = (240, 240, 240, 255)
    dark_color = (20, 20, 20, 255)
    first_started = threading.Event()
    release_first = threading.Event()
    load_count = 0
    hwnd = 9101
    key = _Key(WindowIcon(hwnd), 16, False)

    monkeypatch.setattr(icon_service, "_owner_and_title", lambda _src: (333, None))

    def fake_load(_key: _Key) -> _Icon:
        nonlocal load_count
        load_count += 1
        if load_count == 1:
            first_started.set()
            assert release_first.wait(timeout=3.0)
            return _Icon(_solid_qimage(light_color), 333, None, True)
        return _Icon(_solid_qimage(dark_color), 333, None, True)

    monkeypatch.setattr(icon_service, "_load", fake_load)

    svc = IconService()
    try:
        revisions: list[int] = []
        svc.icons_changed.connect(lambda: revisions.append(svc.revision))

        # Request light-mode icon; block inside _load
        blank = svc.get_icon(WindowIcon(hwnd), 16, 1.0)
        assert blank is not None
        assert first_started.wait(timeout=3.0)

        # Simulate Windows dark/light switch while first _load is still in flight
        svc._reload_all()
        assert svc._epoch == 1
        assert len(revisions) == 1
        with svc._lock:
            assert svc._cache == {}
            assert key not in svc._waiting

        # Post-reload get_icon must immediately re-enqueue SHOWN (not blocked by pre-reload _waiting)
        blank_after = svc.get_icon(WindowIcon(hwnd), 16, 1.0)
        assert blank_after is not None
        with svc._lock:
            assert svc._waiting.get(key) == _Priority.SHOWN

        # Release stale light-mode load; it must be discarded and followed by fresh dark-mode load
        release_first.set()
        assert _wait_until(lambda: load_count == 2 and len(revisions) >= 2)

        final = svc.get_icon(WindowIcon(hwnd), 16, 1.0)
        assert final is not None
        pixel = final.toImage().pixelColor(8, 8)
        assert (pixel.red(), pixel.green(), pixel.blue()) == dark_color[:3]
        assert svc._change_pending is False
    finally:
        release_first.set()
        svc._stop()


def test_icon_03_same_epoch_deduplicates_inflight_load_and_reload_stays_isolated(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(icon_service, "CoInitialize", lambda: 0)
    monkeypatch.setattr(icon_service, "CoUninitialize", lambda: None)

    first_started = threading.Event()
    release_first = threading.Event()
    load_calls = 0
    hwnd = 9102
    key = _Key(WindowIcon(hwnd), 16, False)

    monkeypatch.setattr(icon_service, "_owner_and_title", lambda _src: (444, None))

    def fake_load(_key: _Key) -> _Icon:
        nonlocal load_calls
        load_calls += 1
        if load_calls == 1:
            first_started.set()
            assert release_first.wait(timeout=3.0)
            return _Icon(_solid_qimage((240, 240, 240, 255)), 444, None, True)
        return _Icon(_solid_qimage((20, 20, 20, 255)), 444, None, True)

    monkeypatch.setattr(icon_service, "_load", fake_load)

    svc = IconService()
    try:
        revisions: list[int] = []
        svc.icons_changed.connect(lambda: revisions.append(svc.revision))

        assert svc.get_icon(WindowIcon(hwnd), 16, 1.0) is not None
        assert first_started.wait(timeout=3.0)

        # Repeated same-epoch get_icon calls during a slow load must NOT re-enqueue duplicates
        for _ in range(5):
            assert svc.get_icon(WindowIcon(hwnd), 16, 1.0) is not None
        with svc._lock:
            assert key not in svc._waiting
            assert svc._inflight.get(key) == (0, 444, None)
            assert svc._load_queue.empty()

        # Reload clears _waiting/_inflight; stale epoch-0 completion must not pop new epoch-1 waiter
        svc._reload_all()
        assert svc.get_icon(WindowIcon(hwnd), 16, 1.0) is not None
        with svc._lock:
            assert svc._waiting.get(key) == _Priority.SHOWN or svc._inflight.get(key) == (1, 444, None)

        release_first.set()
        assert _wait_until(lambda: load_calls == 2 and len(revisions) >= 2)
        wait(40)
        assert load_calls == 2
        with svc._lock:
            assert key not in svc._waiting
            assert key not in svc._inflight
    finally:
        release_first.set()
        svc._stop()


# ---------------------------------------------------------------------------
# Merged wallpapers check: per-monitor transition + WALL-03 _engines guard
# ---------------------------------------------------------------------------


def test_wallpapers_merged_per_monitor_transition_and_engine_registry_guard(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "wall.png"
    img = QImage(32, 18, QImage.Format.Format_RGB32)
    img.fill(QColor("#112233"))
    assert img.save(str(path))

    class FakeDesktop:
        def __init__(self) -> None:
            self.set: list[tuple[str | None, str]] = []

        def GetMonitorRECT(self, _monitor_id: str) -> RECT:
            return RECT(1920, 0, 3840, 1080)

        def GetWallpaper(self, _monitor_id: str | None) -> str:
            return str(path)

        def SetWallpaper(self, monitor_id: str | None, wall_path: str) -> None:
            self.set.append((monitor_id, Path(wall_path).name))

    class FakeEngine(QObject):
        finished = pyqtSignal(str)
        wallpaperSet = pyqtSignal(str)
        closed = pyqtSignal()

        def __init__(
            self,
            image_path: str,
            transition: str,
            duration_ms: int,
            shown_path: str,
            screen: tuple[int, int, int, int] | None = None,
            own_wallpapers: dict[tuple[int, int, int, int], str] | None = None,
        ) -> None:
            super().__init__()
            self.image_path = image_path
            self.screen = screen
            self.own_wallpapers = own_wallpapers
            self.playing = True
            self.closed_called = False

        def start(self) -> None:
            pass

        def close(self) -> None:
            self.playing = False
            self.closed_called = True
            self.closed.emit()

    desktop = FakeDesktop()
    created: list[FakeEngine] = []
    monkeypatch.setattr(manager_mod, "_desktop_wallpaper", lambda: desktop)
    monkeypatch.setattr(WallpaperManager, "_engine", None)
    monkeypatch.setattr(
        manager_mod,
        "WallpaperEngine",
        lambda *args, **kwargs: (eng := FakeEngine(*args, **kwargs), created.append(eng), eng)[2],
    )

    assert WallpaperManager.set_wallpaper(str(path), "monitor-1", transition="circle", duration_ms=100)
    [eng] = created
    assert eng.screen == (1920, 0, 3840, 1080)
    eng.finished.emit(str(path))
    assert desktop.set == [("monitor-1", "wall.png")]
    eng.close()
    assert WallpaperManager._engine is None

    # WALL-03: _on_images_loaded ignores callback if hwnd is no longer mapped to self in _engines
    show_calls: list[int] = []
    monkeypatch.setattr(engine_mod, "_engines", {})
    monkeypatch.setattr(engine_mod, "_window_class", lambda: "FakeTransitionClass")
    monkeypatch.setattr(engine_mod, "CreateWindowEx", lambda *_a, **_k: 7777)
    monkeypatch.setattr(engine_mod, "DestroyWindow", lambda _h: True)
    monkeypatch.setattr(WallpaperEngine, "_show", lambda self, _o, _n: show_calls.append(self.hwnd))

    real_engine = WallpaperEngine(str(path), "circle", 50, str(path))
    engine_mod._engines.pop(real_engine.hwnd, None)
    real_engine._on_images_loaded([img], [img])
    assert show_calls == []
    real_engine.close()


def test_icon_service_init_off_gui_thread_moves_theme_child_without_warning(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []

    def handler(_kind: QtMsgType, _ctx: QMessageLogContext, msg: str | None) -> None:
        if msg and "Cannot create children for a parent that is in a different thread" in msg:
            warnings.append(msg)

    class _FakeTheme(QObject):
        darkChanged = pyqtSignal(bool)

        def __init__(self, parent: QObject | None = None) -> None:
            super().__init__(parent)

    monkeypatch.setattr(icon_service, "WindowsTheme", _FakeTheme)
    prev = qInstallMessageHandler(handler)
    holder: dict[str, IconService] = {}
    errors: list[BaseException] = []

    def create_worker() -> None:
        try:
            holder["svc"] = IconService()
        except BaseException as exc:
            errors.append(exc)

    try:
        t = threading.Thread(target=create_worker)
        t.start()
        t.join(timeout=3.0)
        assert not t.is_alive()
        assert errors == []
        svc = holder["svc"]
        try:
            assert svc.thread() == qapp.thread()
            assert svc._theme.parent() is svc
            assert svc._theme.thread() == qapp.thread()
            assert warnings == []
        finally:
            svc._stop()
    finally:
        qInstallMessageHandler(prev)
