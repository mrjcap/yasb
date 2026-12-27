# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportUnknownMemberType=false

"""Regression tests for all 8 Addons Lifecycle invariants."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from PyQt6.QtCore import pyqtSlot
from PyQt6.QtGui import QGuiApplication, QWindow

from core.addons import app as addons_app
from core.addons import operations
from core.addons.window import Addons, _installed_row
from core.app import addon_updates
from core.app.single_instance import single_instance_lock
from tests.support.qt import wait


def test_config_swap_restores_user_config_on_keyboard_interrupt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text("bars:\n  primary:\n    enabled: true\n", encoding="utf-8")

    def unpack_new(dest: Path) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "config.yaml").write_text("bars: {}\n", encoding="utf-8")

    monkeypatch.setattr(operations, "is_process_running", lambda _name: False)
    monkeypatch.setattr(operations, "_backup_config", lambda *_args: (_ for _ in ()).throw(KeyboardInterrupt("ctrl-c")))

    with pytest.raises(KeyboardInterrupt):
        operations.install_config(cfg, unpack_new)

    assert (cfg / "config.yaml").read_text(encoding="utf-8") == "bars:\n  primary:\n    enabled: true\n"
    assert list(tmp_path.iterdir()) == [cfg]


def test_config_swap_preserves_remaining_files_when_rollback_rename_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "config.yaml").write_text("bars: primary\n", encoding="utf-8")
    (cfg / "styles.css").write_text("body { color: white; }\n", encoding="utf-8")

    def unpack_new(dest: Path) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "config.yaml").write_text("bars: new\n", encoding="utf-8")

    orig_rename = Path.rename
    failed_once = False

    def flaky_rename(self: Path, target: Path) -> Path:
        nonlocal failed_once
        if self.parent.name == "old" and target.parent == cfg and not failed_once:
            failed_once = True
            raise PermissionError(13, "locked during rollback", str(self))
        return orig_rename(self, target)

    monkeypatch.setattr(operations, "is_process_running", lambda _name: False)
    monkeypatch.setattr(operations, "_backup_config", lambda *_args: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(Path, "rename", flaky_rename)

    with pytest.raises(PermissionError):
        operations.install_config(cfg, unpack_new)

    restored_names = {p.name for p in cfg.iterdir()}
    preserved_dirs = [p / "old" for p in tmp_path.iterdir() if p != cfg and (p / "old").is_dir()]
    assert len(preserved_dirs) == 1
    preserved_names = {p.name for p in preserved_dirs[0].iterdir()}
    # Between config/ and preserved old/, zero user files are lost
    assert restored_names | preserved_names == {"config.yaml", "styles.css"}
    assert not (preserved_dirs[0].parent / "new").exists()


def test_install_release_preserves_existing_addon_on_bad_zip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    folder = tmp_path / "author.clock"
    folder.mkdir()
    (folder / "Clock.qml").write_text("Item { id: v1 }\n", encoding="utf-8")
    (folder / "manifest.json").write_text(
        json.dumps({"id": "author.clock", "type": "widget", "version": 1, "title": "Clock"}),
        encoding="utf-8",
    )

    corrupt = b"NOT_A_VALID_ZIP"
    entry = {"id": "author.clock", "type": "widget"}
    chosen = {"version": 2, "sha256": hashlib.sha256(corrupt).hexdigest()}

    monkeypatch.setattr(operations, "addons_file", lambda _path: corrupt)
    monkeypatch.setattr(operations, "report_install", lambda *_args: None)

    with pytest.raises(zipfile.BadZipFile):
        operations.install_release(entry, chosen, folder)

    assert (folder / "Clock.qml").read_text(encoding="utf-8") == "Item { id: v1 }\n"


def test_install_release_replaces_existing_addon_on_valid_zip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    folder = tmp_path / "author.clock"
    folder.mkdir()
    (folder / "Clock.qml").write_text("Item { id: v1 }\n", encoding="utf-8")
    (folder / "manifest.json").write_text(
        json.dumps({"id": "author.clock", "type": "widget", "version": 1, "title": "Clock"}),
        encoding="utf-8",
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("Clock.qml", "Item { id: v2 }\n")
        zf.writestr("manifest.json", json.dumps({"id": "author.clock", "type": "widget", "version": 2}))
    payload = buf.getvalue()

    reported: list[tuple[Any, ...]] = []
    monkeypatch.setattr(operations, "addons_file", lambda _path: payload)
    monkeypatch.setattr(operations, "report_install", lambda *args: reported.append(args))

    operations.install_release(
        {"id": "author.clock", "type": "widget"},
        {"version": 2, "sha256": hashlib.sha256(payload).hexdigest()},
        folder,
    )

    assert (folder / "Clock.qml").read_text(encoding="utf-8") == "Item { id: v2 }\n"
    assert reported == [("author.clock", 2, "update")]


def test_concurrent_popularity_writes_do_not_clobber_shared_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    saved = tmp_path / "summary.json"
    p1 = json.dumps({"addons": {"a.one": {"last_7_days": 10, "last_30_days": 40}}}).encode()
    p2 = json.dumps({"addons": {"a.one": {"last_7_days": 99, "last_30_days": 120}}}).encode()

    barrier = threading.Barrier(2)
    errors: list[Exception] = []
    call_idx = 0
    lock = threading.Lock()

    def fake_download(_url: str) -> bytes:
        nonlocal call_idx
        with lock:
            call_idx += 1
            data = p1 if call_idx == 1 else p2
        barrier.wait(timeout=3.0)
        return data

    monkeypatch.setattr(operations, "app_data_path", lambda _name: saved)
    monkeypatch.setattr(operations, "download", fake_download)

    def worker() -> None:
        try:
            operations.popularity()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert errors == []
    assert saved.is_file()
    assert json.loads(saved.read_text(encoding="utf-8")) in (json.loads(p1), json.loads(p2))
    assert not list(tmp_path.glob("*.partial"))


def test_stale_refresh_does_not_overwrite_newer_installed_snapshot(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    disk_version = {"v": 1}
    refresh_scanned = threading.Event()
    allow_refresh_finish = threading.Event()
    addon_dir = tmp_path / "author.clock"
    addon_dir.mkdir()

    def fake_index() -> dict[str, Any]:
        return {
            "author.clock": {
                "id": "author.clock",
                "type": "widget",
                "author": "author",
                "title": "Clock",
                "description": "Clock",
                "versions": [{"version": 1, "released": "2026-01-01"}, {"version": 2, "released": "2026-02-01"}],
            }
        }

    fake_index.cache_clear = lambda: None  # type: ignore[attr-defined]

    def hooked_installed_row(addon_id: str, kind: str, folder: Path) -> dict[str, Any]:
        row = _installed_row(addon_id, kind, folder)
        if row["version"] == 1 and not refresh_scanned.is_set():
            refresh_scanned.set()
            allow_refresh_finish.wait(timeout=5.0)
        return row

    monkeypatch.setattr(operations, "installed", lambda: [("author.clock", "widget", addon_dir)])
    monkeypatch.setattr(
        operations,
        "read_manifest",
        lambda _f: {"id": "author.clock", "type": "widget", "title": "Clock", "version": disk_version["v"]},
    )
    monkeypatch.setattr(operations, "newer", lambda _f, d: 2 if d["version"] == 1 else "up to date")
    monkeypatch.setattr(operations, "known_problems", lambda _d: False)
    monkeypatch.setattr(operations, "addons_index", fake_index)
    monkeypatch.setattr(operations, "popularity", dict)
    monkeypatch.setattr(operations, "update", lambda _f, _d: disk_version.__setitem__("v", 2) or "updated to v2")
    monkeypatch.setattr("core.addons.window._installed_row", hooked_installed_row)
    monkeypatch.setattr("core.addons.window.manifest_problem", lambda _id: None)

    win = Addons()
    win._installed = [
        {
            "id": "author.clock",
            "type": "widget",
            "title": "Clock",
            "version": 1,
            "source": "yasb-addons",
            "external": False,
            "update": 2,
            "note": "",
            "problem": "",
            "folder": str(addon_dir),
        }
    ]
    win.refresh()
    assert refresh_scanned.wait(timeout=3.0)

    win.update("author.clock")
    for _ in range(50):
        if win.installed[0]["version"] == 2:
            break
        wait(20)
    assert win.installed[0]["version"] == 2

    allow_refresh_finish.set()
    for _ in range(50):
        if win.state == "ready":
            break
        wait(20)
    win.wait()

    assert win.state == "ready"
    assert win.installed[0]["version"] == 2


def test_config_install_enforces_mutual_exclusion_when_addons_list_empty(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    widget_entered = threading.Event()
    config_entered = threading.Event()
    release_workers = threading.Event()

    def fake_index() -> dict[str, Any]:
        return {
            "author.clock": {
                "id": "author.clock",
                "type": "widget",
                "title": "Clock",
                "versions": [{"version": 1, "sha256": "0" * 64}],
            },
            "author.themeconf": {
                "id": "author.themeconf",
                "type": "config",
                "title": "ThemeConf",
                "versions": [{"version": 1, "sha256": "0" * 64}],
            },
        }

    def fake_install(_addon_id: str, kind: str, _unpack: Any) -> Path | None:
        if kind == "widget":
            widget_entered.set()
            release_workers.wait(timeout=3.0)
            return None
        config_entered.set()
        return Path("backup.zip")

    monkeypatch.setattr(operations, "addons_index", fake_index)
    monkeypatch.setattr(operations, "install", fake_install)
    monkeypatch.setattr(operations, "installed", list)

    win = Addons()
    refused: list[tuple[str, str]] = []
    win.messageRequested.connect(lambda title, msg: refused.append((title, msg)))

    win.install("author.clock")
    assert widget_entered.wait(timeout=2.0)

    win.install("author.themeconf")
    assert not config_entered.is_set()
    assert win.busy == ["author.clock"]
    assert len(refused) == 1 and refused[0][0] == "Please wait"

    release_workers.set()
    win.wait()
    wait(50)


def test_deep_link_delivered_during_startup_window_and_buffered_until_attach(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    unique_name = f"yasb_addons_test_{os.getpid()}_{time.monotonic_ns()}"
    monkeypatch.setattr(addons_app, "PIPE_NAME", unique_name)

    class DummyWindow(QWindow):
        def __init__(self) -> None:
            super().__init__()
            self.opened: list[str] = []

        @pyqtSlot(str)
        def openAddon(self, addon_id: str) -> None:
            self.opened.append(addon_id)

    sent_result: list[bool] = []

    def instance_2() -> None:
        with patch.object(sys, "argv", ["yasb_addons.py", "yasb-addons://author.clock"]):
            sent_result.append(addons_app._send_to_open_window(timeout=3.0))

    with single_instance_lock(unique_name):
        # Instance 2 starts while Instance 1 holds the mutex, before _LinkServer is listening
        t2 = threading.Thread(target=instance_2)
        t2.start()
        time.sleep(0.15)

        # Instance 1 starts _LinkServer before QML window is created
        server = addons_app._LinkServer(qapp)
        for _ in range(150):
            if not t2.is_alive():
                break
            wait(20)
        t2.join(timeout=1.0)
        assert sent_result == [True]

        # Process incoming connection before window is attached (buffered in _pending)
        for _ in range(50):
            if server._pending:
                break
            wait(20)
        assert server._pending == ["author.clock"]

        window = DummyWindow()
        server.attach(window)
        wait(20)
        assert window.opened == ["author.clock"]
        assert server._pending == []
        server.close()
        window.deleteLater()
        wait(0)


def test_failed_toast_does_not_suppress_future_update_notifications(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    state_file = tmp_path / "update_check.json"
    shown: list[dict[str, Any]] = []

    class FailingToast:
        def show(self, **_kwargs: Any) -> None:
            raise RuntimeError("toast service unavailable")

    class RecordingToast:
        def show(self, **kwargs: Any) -> None:
            shown.append(kwargs)

    monkeypatch.setattr(addon_updates, "app_data_path", lambda _name: state_file)
    checker = addon_updates.AddonUpdateChecker()
    checker._timer.stop()

    with patch.object(addon_updates, "ToastNotifier", FailingToast):
        checker._tell([("author.clock", "Clock", 2)])

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert persisted.get("told") == {}

    with patch.object(addon_updates, "ToastNotifier", RecordingToast):
        checker._tell([("author.clock", "Clock", 2)])

    assert len(shown) == 1
    persisted_after = json.loads(state_file.read_text(encoding="utf-8"))
    assert persisted_after.get("told") == {"author.clock": 2}
    checker.deleteLater()
