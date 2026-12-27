# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

"""Regression tests for local Addons fixes from Audit Track 08 (T08-1, T08-2, T08-5, T08-6, T08-7)."""

from __future__ import annotations

import io
import json
import os
import re
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from PyQt6 import sip
from PyQt6.QtCore import Q_ARG, QMessageLogContext, QMetaObject, QObject, QtMsgType, QUrl, qInstallMessageHandler
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine

from core import widget_files
from core.addons import app as addons_app
from core.addons import operations
from core.addons import settings as addon_settings
from core.addons.settings_copy import is_settings_copy, refresh_copy, settings_copy
from core.addons.window import Addons
from core.app.single_instance import single_instance_lock
from core.qml_types import register_qml_types
from settings import QML_IMPORT_PATH
from tests.support.qt import register_addons_type as _register_addons_type
from tests.support.qt import wait


def _repo_zip(
    manifest: dict[str, Any],
    qml_name: str,
    qml_body: str,
    extra_files: dict[str, str] | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(f"repo-main/{qml_name}", qml_body)
        archive.writestr("repo-main/manifest.json", json.dumps(manifest))
        for rel_path, content in (extra_files or {}).items():
            archive.writestr(f"repo-main/{rel_path}", content)
    return buf.getvalue()


def _class_name(item: QObject) -> str:
    meta = item.metaObject()
    return (meta.className() if meta is not None else "") or ""


# ---------------------------------------------------------------------------
# T08-5: install_repository() staged atomic swap & rollback
# ---------------------------------------------------------------------------


def test_install_repository_preserves_existing_addon_on_extract_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = "https://github.com/someone/my-clock"
    folder = tmp_path / "someone.clock"
    folder.mkdir()
    (folder / "Clock.qml").write_text("Item { id: v1 }\n", encoding="utf-8")
    (folder / "manifest.json").write_text(
        json.dumps({"id": "someone.clock", "type": "widget", "title": "Clock", "description": "C", "version": 1}),
        encoding="utf-8",
    )

    manifest_v2 = {"id": "someone.clock", "type": "widget", "title": "Clock", "description": "C", "version": 2}
    payload = _repo_zip(manifest_v2, "Clock.qml", "Item { id: v2 }\n", {"extra.qml": "Item {}\n"})
    monkeypatch.setattr(operations, "download", lambda _url: payload)

    orig_extract = zipfile.ZipFile.extract
    extracted_count = 0

    def flaky_extract(self: zipfile.ZipFile, member: Any, path: Any = None, pwd: Any = None) -> str:
        nonlocal extracted_count
        extracted_count += 1
        if extracted_count == 2:
            raise zipfile.BadZipFile("corrupt member mid-extract")
        return orig_extract(self, member, path, pwd)

    monkeypatch.setattr(zipfile.ZipFile, "extract", flaky_extract)

    with pytest.raises(zipfile.BadZipFile):
        operations.install_repository(repo, manifest_v2, folder)

    assert (folder / "Clock.qml").read_text(encoding="utf-8") == "Item { id: v1 }\n"
    assert json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["version"] == 1
    assert list(tmp_path.iterdir()) == [folder]


def test_install_repository_preserves_existing_addon_on_write_manifest_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = "https://github.com/someone/my-clock"
    folder = tmp_path / "someone.clock"
    folder.mkdir()
    (folder / "Clock.qml").write_text("Item { id: v1 }\n", encoding="utf-8")
    (folder / "manifest.json").write_text(
        json.dumps({"id": "someone.clock", "type": "widget", "title": "Clock", "description": "C", "version": 1}),
        encoding="utf-8",
    )

    manifest_v2 = {"id": "someone.clock", "type": "widget", "title": "Clock", "description": "C", "version": 2}
    payload = _repo_zip(manifest_v2, "Clock.qml", "Item { id: v2 }\n")
    monkeypatch.setattr(operations, "download", lambda _url: payload)
    monkeypatch.setattr(
        operations,
        "write_manifest",
        lambda *_args: (_ for _ in ()).throw(OSError("disk full writing manifest")),
    )

    with pytest.raises(OSError, match="disk full"):
        operations.install_repository(repo, manifest_v2, folder)

    assert (folder / "Clock.qml").read_text(encoding="utf-8") == "Item { id: v1 }\n"
    assert json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["version"] == 1
    assert list(tmp_path.iterdir()) == [folder]


def test_install_repository_rolls_back_when_final_swap_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = "https://github.com/someone/my-clock"
    folder = tmp_path / "someone.clock"
    folder.mkdir()
    (folder / "Clock.qml").write_text("Item { id: v1 }\n", encoding="utf-8")
    (folder / "manifest.json").write_text(
        json.dumps({"id": "someone.clock", "type": "widget", "title": "Clock", "description": "C", "version": 1}),
        encoding="utf-8",
    )

    manifest_v2 = {"id": "someone.clock", "type": "widget", "title": "Clock", "description": "C", "version": 2}
    payload = _repo_zip(manifest_v2, "Clock.qml", "Item { id: v2 }\n")
    monkeypatch.setattr(operations, "download", lambda _url: payload)

    orig_rename = Path.rename

    def flaky_rename(self: Path, target: Path) -> Path:
        if self.name == "extracted" and target == folder:
            raise PermissionError(13, "swap denied", str(target))
        return orig_rename(self, target)

    monkeypatch.setattr(Path, "rename", flaky_rename)

    with pytest.raises(PermissionError):
        operations.install_repository(repo, manifest_v2, folder)

    assert (folder / "Clock.qml").read_text(encoding="utf-8") == "Item { id: v1 }\n"
    assert json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["version"] == 1
    assert list(tmp_path.iterdir()) == [folder]


def test_install_repository_replaces_existing_addon_atomically_on_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = "https://github.com/someone/my-clock"
    folder = tmp_path / "someone.clock"
    folder.mkdir()
    (folder / "Clock.qml").write_text("Item { id: v1 }\n", encoding="utf-8")
    (folder / "stale.qml").write_text("Item {}\n", encoding="utf-8")

    manifest_v2 = {"id": "someone.clock", "type": "widget", "title": "Clock", "description": "C", "version": 2}
    payload = _repo_zip(manifest_v2, "Clock.qml", "Item { id: v2 }\n")
    monkeypatch.setattr(operations, "download", lambda _url: payload)

    operations.install_repository(repo, manifest_v2, folder)

    assert (folder / "Clock.qml").read_text(encoding="utf-8") == "Item { id: v2 }\n"
    assert not (folder / "stale.qml").exists()
    assert json.loads((folder / "manifest.json").read_text(encoding="utf-8")) == {**manifest_v2, "source": repo}
    assert list(tmp_path.iterdir()) == [folder]


# ---------------------------------------------------------------------------
# T08-6: settings.save() unique staging file for concurrent writers
# ---------------------------------------------------------------------------


def test_settings_save_concurrent_writers_do_not_collide_on_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    variants = [
        addon_settings.Settings(count_installs=True, check_updates=True, notice_seen=False),
        addon_settings.Settings(count_installs=False, check_updates=True, notice_seen=True),
        addon_settings.Settings(count_installs=True, check_updates=False, notice_seen=True),
        addon_settings.Settings(count_installs=False, check_updates=False, notice_seen=False),
    ]
    barrier = threading.Barrier(len(variants))
    results: list[bool] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker(setting: addon_settings.Settings) -> None:
        try:
            barrier.wait(timeout=3.0)
            for _ in range(5):
                ok = addon_settings.save(setting)
                with lock:
                    results.append(ok)
        except Exception as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(s,)) for s in variants]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert errors == []
    assert results and all(results)
    assert addon_settings.load() in variants
    addons_dir = tmp_path / "YASB" / "addons"
    assert not list(addons_dir.glob("*.partial"))


def test_settings_save_cleans_up_unique_partial_on_replace_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    initial = addon_settings.Settings(count_installs=False, check_updates=True, notice_seen=True)
    assert addon_settings.save(initial)

    def fail_replace(_src: Any, _dst: Any) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    assert addon_settings.save(addon_settings.Settings(count_installs=True)) is False
    assert addon_settings.load() == initial
    addons_dir = tmp_path / "YASB" / "addons"
    assert not list(addons_dir.glob("*.partial"))


# ---------------------------------------------------------------------------
# T08-7: settings_copy.refresh_copy() / closing-brace & operations.update() alignment
# ---------------------------------------------------------------------------


def test_refresh_copy_and_update_handle_commented_headers_and_closing_braces_on_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(widget_files, "USER_WIDGETS_DIR", tmp_path)
    monkeypatch.setattr(operations, "DEFAULT_CONFIG_DIRECTORY", str(tmp_path))

    builtin_clock = (widget_files.BUILTIN_WIDGETS_DIR / "Clock" / "Clock.qml").read_text(encoding="utf-8")
    generated = settings_copy("Clock", builtin_clock)
    assert generated is not None

    edited = (
        generated.replace("Clock {\n", "Clock { // my clock\n", 1)
        .replace("    settings {\n", "    settings { // custom settings\n        gone: 1\n", 1)
        .replace('        format: "HH:mm"', '        format: "HH"', 1)
        .replace("    }\n}\n", "    } // end settings\n    visible: false\n} // end clock\n", 1)
    )
    assert is_settings_copy("Clock", edited)

    folder = tmp_path / "Clock"
    folder.mkdir()
    (folder / "Clock.qml").write_text(edited, encoding="utf-8")
    old_manifest = {**widget_files.builtin_manifests()["Clock"], "version": 0}
    operations.write_manifest(folder, old_manifest)

    msg = operations.update(folder, old_manifest)
    expected_version = widget_files.builtin_manifests()["Clock"]["version"]
    assert msg == f"updated to v{expected_version}. Removed settings: gone"

    updated = (folder / "Clock.qml").read_text(encoding="utf-8").splitlines()
    assert '        format: "HH"' in updated
    assert "    visible: false" in updated
    assert not any("gone" in line for line in updated)
    assert json.loads((folder / "manifest.json").read_text(encoding="utf-8"))["version"] == expected_version


@pytest.mark.parametrize(
    "unmatched",
    [
        "import QtQuick\n\nLabel {\n    text: 'full copy'\n}\n",
        "import Yasb.Widgets\n\nClock { visible: false }\n",
        "import Yasb.Widgets\n\nClock {\n    settings {\n        format: 'HH'\n",
        "import Yasb.Widgets\n\nClock {\n    settings {\n        format: 'HH'\n}\n",
        "import Yasb.Widgets\n\nClock {\n    settings { format: 'HH' }\n}\n",
    ],
)
def test_refresh_copy_and_update_do_not_crash_on_unmatched_layouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unmatched: str
):
    monkeypatch.setattr(widget_files, "USER_WIDGETS_DIR", tmp_path)
    monkeypatch.setattr(operations, "DEFAULT_CONFIG_DIRECTORY", str(tmp_path))

    builtin_clock = (widget_files.BUILTIN_WIDGETS_DIR / "Clock" / "Clock.qml").read_text(encoding="utf-8")

    # Direct refresh_copy returns gracefully without StopIteration or ValueError
    refreshed, dropped = refresh_copy("Clock", unmatched, builtin_clock)
    assert refreshed == unmatched
    assert dropped == []

    # operations.update preserves the file cleanly instead of crashing
    folder = tmp_path / "Clock"
    folder.mkdir()
    (folder / "Clock.qml").write_text(unmatched, encoding="utf-8")
    old_manifest = {**widget_files.builtin_manifests()["Clock"], "version": 0}
    operations.write_manifest(folder, old_manifest)

    msg = operations.update(folder, old_manifest)
    assert msg
    assert (folder / "Clock.qml").read_text(encoding="utf-8") == unmatched


# ---------------------------------------------------------------------------
# T08-2: AddonsWindow.qml startAddon / openAddon & window.py loadReadme epoch
# ---------------------------------------------------------------------------


def _sample_addon(addon_id: str = "john.widget") -> dict[str, Any]:
    return {
        "id": addon_id,
        "type": "widget",
        "title": "Widget",
        "author": "john",
        "version": 1,
        "first": 1,
        "released": "2026-12-01",
        "broken": False,
        "cover": "",
        "previews": [],
        "authorUrl": "",
        "pageUrl": "",
        "description": "An addon",
    }


def test_addons_window_preserves_start_addon_across_failed_and_empty_lists_changed(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    register_qml_types()
    _register_addons_type()
    monkeypatch.setattr(operations, "download", lambda _url: (_ for _ in ()).throw(OSError("offline")))

    errors: list[str] = []

    def collect(_kind: QtMsgType, _context: QMessageLogContext, message: str | None) -> None:
        if message and re.search(
            r"TypeError|ReferenceError|SyntaxError|Unable to assign|Cannot assign|is not a function", message
        ):
            errors.append(message)

    previous = qInstallMessageHandler(collect)
    try:
        engine = QQmlEngine()
        engine.addImportPath(QML_IMPORT_PATH)
        path = Path(QML_IMPORT_PATH, "Yasb", "Addons", "AddonsWindow.qml")
        component = QQmlComponent(engine, QUrl.fromLocalFile(str(path)))
        addons = Addons()
        window = component.createWithInitialProperties({"addons": addons, "startAddon": "john.widget"})
        assert window is not None, [error.toString() for error in component.errors()]
        addons.setParent(window)
        state = next(child for child in window.findChildren(QObject) if _class_name(child).startswith("AddonsState"))

        # Failed refresh emits listsChanged with empty addons — startAddon MUST survive
        addons._loaded([], [], "offline", 1)
        wait(20)
        assert window.property("startAddon") == "john.widget"
        assert state.property("shown") is None

        # Empty focus-only openAddon("") MUST NOT wipe pending startAddon
        QMetaObject.invokeMethod(window, "openAddon", Q_ARG(str, ""))
        wait(20)
        assert window.property("startAddon") == "john.widget"

        # Interleaved rescan while loading MUST NOT wipe startAddon
        addons._state = "loading"
        addons.stateChanged.emit()
        addons._rescanned([], 2)
        wait(20)
        assert window.property("startAddon") == "john.widget"

        # Recovery refresh populates addons and consumes startAddon
        addons._loaded([_sample_addon("john.widget")], [], "", 3)
        wait(30)
        shown = state.property("shown")
        assert shown is not None and shown["id"] == "john.widget"
        assert window.property("startAddon") == ""
    finally:
        qInstallMessageHandler(previous)
    window.deleteLater()
    wait(0)
    sip.delete(engine)
    assert errors == []


def test_addons_window_open_addon_recovers_from_failed_state(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch):
    register_qml_types()
    _register_addons_type()

    index_payload = json.dumps(
        {
            "addons": [
                {
                    "id": "john.widget",
                    "type": "widget",
                    "author": "john",
                    "title": "Widget",
                    "description": "An addon",
                    "versions": [{"version": 1, "released": "2026-12-01", "sha256": "0" * 64}],
                }
            ]
        }
    ).encode()

    def fake_download(url: str) -> bytes:
        if url.endswith("/index.json"):
            return index_payload
        raise OSError("no readme")

    monkeypatch.setattr(operations, "download", fake_download)
    monkeypatch.setattr(operations, "installed", list)
    monkeypatch.setattr(operations, "popularity", dict)
    operations.forget_index()

    errors: list[str] = []

    def collect(_kind: QtMsgType, _context: QMessageLogContext, message: str | None) -> None:
        if message and re.search(
            r"TypeError|ReferenceError|SyntaxError|Unable to assign|Cannot assign|is not a function", message
        ):
            errors.append(message)

    previous = qInstallMessageHandler(collect)
    try:
        engine = QQmlEngine()
        engine.addImportPath(QML_IMPORT_PATH)
        path = Path(QML_IMPORT_PATH, "Yasb", "Addons", "AddonsWindow.qml")
        component = QQmlComponent(engine, QUrl.fromLocalFile(str(path)))
        addons = Addons()
        addons._state = "failed"
        addons._error = "offline"
        window = component.createWithInitialProperties({"addons": addons})
        assert window is not None, [error.toString() for error in component.errors()]
        addons.setParent(window)
        state = next(child for child in window.findChildren(QObject) if _class_name(child).startswith("AddonsState"))

        QMetaObject.invokeMethod(window, "openAddon", Q_ARG(str, "john.widget"))
        for _ in range(100):
            if addons.state == "ready" and state.property("shown") is not None:
                break
            wait(20)
        addons.wait()

        shown = state.property("shown")
        assert addons.state == "ready"
        assert shown is not None and shown["id"] == "john.widget"
        assert window.property("startAddon") == ""
    finally:
        qInstallMessageHandler(previous)
        operations.forget_index()
    window.deleteLater()
    wait(0)
    sip.delete(engine)
    assert errors == []


def test_load_readme_drops_stale_same_addon_and_pre_refresh_replies(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    first_entered = threading.Event()
    release_first = threading.Event()
    third_entered = threading.Event()
    release_third = threading.Event()
    call_num = 0
    lock = threading.Lock()

    def fake_addons_file(path: str) -> bytes:
        nonlocal call_num
        if not path.endswith("/README.md"):
            raise OSError("no changes")
        with lock:
            call_num += 1
            n = call_num
        if n == 1:
            first_entered.set()
            release_first.wait(timeout=3.0)
            return b"STALE_README_1"
        if n == 2:
            return b"FRESH_README_2"
        third_entered.set()
        release_third.wait(timeout=3.0)
        return b"PRE_REFRESH_STALE_3"

    monkeypatch.setattr(operations, "addons_file", fake_addons_file)
    monkeypatch.setattr(operations, "installed", list)
    monkeypatch.setattr(operations, "popularity", dict)
    monkeypatch.setattr(
        operations,
        "download",
        lambda _url: json.dumps({"addons": []}).encode(),
    )

    addons = Addons()
    addons._addons = [_sample_addon("john.weather")]
    loaded: list[tuple[str, str, str]] = []
    addons.readmeLoaded.connect(lambda *args: loaded.append(args))

    # Req 1 (slow) superseded by Req 2 (fast) for the same addon
    addons.loadReadme("john.weather")
    assert first_entered.wait(timeout=2.0)

    addons.loadReadme("john.weather")
    for _ in range(100):
        if loaded:
            break
        wait(20)
    assert loaded == [("john.weather", "FRESH_README_2", "")]

    # Release stale Req 1 — must be dropped, never overwriting FRESH_README_2
    release_first.set()
    wait(80)
    assert loaded == [("john.weather", "FRESH_README_2", "")]

    # Req 3 started before refresh() must be dropped once refresh() bumps _readme_epoch
    addons.loadReadme("john.weather")
    assert third_entered.wait(timeout=2.0)
    addons.refresh()
    for _ in range(100):
        if addons.state == "ready":
            break
        wait(20)
    release_third.set()
    wait(80)
    assert loaded == [("john.weather", "FRESH_README_2", "")]
    addons.wait()
    operations.forget_index()


# ---------------------------------------------------------------------------
# T08-1 (local): AddonsInstallCount daemon thread & --restart-wait handoff skip
# ---------------------------------------------------------------------------


def test_report_install_spawns_daemon_thread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert addon_settings.save(addon_settings.Settings(count_installs=True))

    entered = threading.Event()
    release = threading.Event()

    def slow_post(_url: str, _body: bytes) -> None:
        entered.set()
        release.wait(timeout=3.0)

    monkeypatch.setattr(operations, "post", slow_post)
    operations.report_install("someone.clock", 1, "install")
    assert entered.wait(timeout=2.0)

    threads = [t for t in threading.enumerate() if t.name == "AddonsInstallCount"]
    assert threads and all(t.daemon for t in threads)

    release.set()
    for t in threads:
        t.join(timeout=2.0)


def test_send_to_open_window_skips_handoff_when_restart_wait_present(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    unique_name = f"yasb_addons_restart_wait_{os.getpid()}_{time.monotonic_ns()}"
    monkeypatch.setattr(addons_app, "PIPE_NAME", unique_name)

    with single_instance_lock(unique_name):
        server = addons_app._LinkServer(qapp)
        try:
            with patch.object(sys, "argv", ["yasb_addons.py", "yasb-addons://author.clock", "--restart-wait"]):
                assert addons_app._send_to_open_window(timeout=1.0) is False
            wait(40)
            assert server._pending == []

            with patch.object(sys, "argv", ["yasb_addons.py", "yasb-addons://author.clock"]):
                sent: list[bool] = []
                sender = threading.Thread(target=lambda: sent.append(addons_app._send_to_open_window(timeout=1.0)))
                sender.start()
                for _ in range(50):
                    if server._pending and not sender.is_alive():
                        break
                    wait(20)
                sender.join(timeout=2.0)
                assert sent == [True]
            assert server._pending == ["author.clock"]
        finally:
            server.close()


# ---------------------------------------------------------------------------
# Local updateAll() concurrency guard
# ---------------------------------------------------------------------------


def test_update_all_skips_busy_addons_and_emits_single_notice_when_config_busy(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    addons = Addons()
    addons._installed = [
        {"id": "a.one", "type": "widget", "title": "One", "update": 2, "folder": "f1"},
        {"id": "a.two", "type": "widget", "title": "Two", "update": 2, "folder": "f2"},
        {"id": "a.cfg", "type": "config", "title": "Cfg", "update": 2, "folder": "f3"},
    ]
    notices: list[tuple[str, str]] = []
    addons.messageRequested.connect(lambda title, msg: notices.append((title, msg)))

    started: list[str] = []
    monkeypatch.setattr(addons, "update", started.append)

    addons._config_busy = True
    addons.updateAll()
    assert started == []
    assert len(notices) == 1 and notices[0][0] == "Please wait"

    addons._config_busy = False
    addons._busy = ["a.one"]
    addons.updateAll()
    assert started == ["a.two"]
