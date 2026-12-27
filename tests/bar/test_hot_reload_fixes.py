# pyright: reportMissingParameterType=false, reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportUnknownParameterType=false
"""Regression tests for hot-reload watcher, QML revisions, hotkey thread, and reload signal isolation fixes."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PyQt6 import sip
from PyQt6.QtGui import QColor, QGuiApplication
from PyQt6.QtQml import QQmlEngine

from core import config as config_mod
from core import widget_files
from core.app import watcher
from core.bar import manager as manager_mod
from core.bar import window as window_mod
from core.bar.manager import QML_RELOAD_DELAY_MS, BarManager
from core.bar.revisions import path_key
from core.qml_types import register_qml_types
from core.utils.win32 import hotkeys as hotkeys_mod
from core.utils.win32.bindings.kernel32 import GetCurrentThreadId
from core.utils.win32.constants import MOD_ALT, MOD_CONTROL, WM_QUIT
from core.validation.config import YasbConfig
from settings import QML_IMPORT_PATH
from tests.support.qt import find_item, wait
from tests.support.widgets import write_widget


def test_empty_and_non_mapping_config_rejected_by_read_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = tmp_path / "config.yaml"
    monkeypatch.setattr(config_mod, "get_config_path", lambda: str(cfg))

    cfg.write_text("", encoding="utf-8")
    with pytest.raises(config_mod.ConfigError, match="empty"):
        config_mod.read_config()

    cfg.write_text("bars", encoding="utf-8")
    with pytest.raises(config_mod.ConfigError, match="YAML mapping"):
        config_mod.read_config()


def test_truncate_then_write_config_preserves_bars_and_outside_watches(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    outside_dir = tmp_path / "outside_layouts"
    outside_dir.mkdir()
    custom_bar = outside_dir / "custom.qml"
    custom_bar.write_text("import QtQuick\nItem {}\n", encoding="utf-8")

    cfg_path = cfg_dir / "config.yaml"
    cfg_path.write_text("bars:\n  primary-bar:\n    enabled: true\n    screens: ['*']\n", encoding="utf-8")
    monkeypatch.setattr(watcher, "get_config_dir", lambda: str(cfg_dir))
    monkeypatch.setattr(watcher, "get_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(config_mod, "get_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(manager_mod, "show_alert", lambda *a, **k: None)
    monkeypatch.setattr(manager_mod.widget_files, "report_undefined_widgets", lambda *a, **k: None)
    monkeypatch.setattr(manager_mod.widget_files, "report_outdated_widgets", lambda *a, **k: None)

    initial_cfg = config_mod.read_config()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    with (
        patch.object(manager_mod, "display_monitors", return_value={}),
        patch.object(manager_mod, "WidgetHotkeys", return_value=MagicMock()),
    ):
        mgr = BarManager(initial_cfg, engine)

    orig_bar = MagicMock()
    orig_bar.bar_file = custom_bar
    orig_bar.config = SimpleNamespace(theme=None, widgets={})
    mgr.bars = [orig_bar]

    cw = watcher.ConfigWatcher(mgr)
    try:
        assert len(cw._watches) == 2

        # Step 1 of truncate-then-write: 0-byte file must be ignored
        cfg_path.write_text("", encoding="utf-8")
        cw._handler.file_changed(str(cfg_path))
        qapp.processEvents()

        assert list(mgr.config.bars.keys()) == ["primary-bar"]
        assert not orig_bar.close.called
        assert len(cw._watches) == 2

        # Step 2: full new config is written -> reloads cleanly
        cfg_path.write_text("bars:\n  secondary-bar:\n    enabled: false\n    screens: ['*']\n", encoding="utf-8")
        cw._handler.file_changed(str(cfg_path))
        qapp.processEvents()

        assert list(mgr.config.bars.keys()) == ["secondary-bar"]
        assert orig_bar.close.called
    finally:
        cw.stop()
        mgr.shutdown()
        sip.delete(engine)


def test_widget_edits_still_apply_after_non_bar_layout_rejection(
    qapp: QGuiApplication, fake_app_bar: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "widgets").mkdir()
    (tmp_path / "bars").mkdir()
    monkeypatch.setattr(widget_files, "USER_WIDGETS_DIR", tmp_path / "widgets")
    monkeypatch.setattr(widget_files, "BUILTIN_WIDGETS_DIR", tmp_path / "builtin")
    for mod in (widget_files, window_mod, manager_mod):
        monkeypatch.setattr(mod, "show_alert", lambda *a, **k: None)

    bar_path = tmp_path / "bars" / "top.qml"
    bar_path.write_text('import Yasb.Bar\n\nBar {\n    color: "#ff0000"\n}\n', encoding="utf-8")
    widget_path = write_widget(
        tmp_path / "widgets",
        "a",
        'import QtQuick\n\nText {\n    objectName: "a"\n    property Item bar: null\n    text: "one"\n}\n',
    )

    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    mgr = BarManager(
        YasbConfig.model_validate({"bars": {"top": {"layout": str(bar_path), "widgets": {"left": ["a"]}}}}), engine
    )
    try:
        mgr.initialize_bars()
        bar = mgr.bars[0]
        assert mgr.revisions.accepted(bar_path) == 0

        # Overwrite bar layout with syntactically valid non-Bar Item {}
        bar_path.write_text("import QtQuick\n\nItem {}\n", encoding="utf-8")
        mgr.qml_changed.emit(str(bar_path))
        wait(QML_RELOAD_DELAY_MS + 200)

        # Revision must be rolled back (not poisoned)
        assert mgr.revisions.accepted(bar_path) == 0

        # Subsequent widget edit must still reload cleanly using the cached good bar revision
        write_widget(
            tmp_path / "widgets",
            "a",
            'import QtQuick\n\nText {\n    objectName: "a"\n    property Item bar: null\n    text: "two"\n}\n',
        )
        mgr.qml_changed.emit(str(widget_path))
        wait(QML_RELOAD_DELAY_MS + 200)

        assert bar.item is not None
        item = find_item(bar.item, "a")
        assert item is not None
        assert item.property("text") == "two"
        assert bar.item.property("color") == QColor("#ff0000")
    finally:
        mgr.shutdown()
        sip.delete(engine)


def test_transient_qml_read_lock_does_not_emit_spurious_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("bars: {}\n", encoding="utf-8")
    qml_path = tmp_path / "clock.qml"
    qml_path.write_text("import QtQuick\nItem {}\n", encoding="utf-8")
    monkeypatch.setattr(watcher, "get_config_path", lambda: str(cfg_path))

    emitted: list[str] = []
    mgr = SimpleNamespace(
        qml_changed=SimpleNamespace(emit=emitted.append),
        config_modified=SimpleNamespace(emit=lambda: None),
        uses_file=lambda _p: True,
        named_files=lambda: set(),
    )
    handler = watcher.FileModifiedEventHandler(mgr)  # type: ignore[arg-type]

    handler.file_changed(str(qml_path))
    assert len(emitted) == 1
    baseline_hash = handler._qml_hashes[path_key(qml_path)]

    # Transient read lock on existing file: _file_hash returns None -> ignored, hash preserved
    with patch.object(handler, "_file_hash", return_value=None):
        handler.file_changed(str(qml_path))
    assert len(emitted) == 1
    assert handler._qml_hashes[path_key(qml_path)] == baseline_hash

    # Deleting the file still emits qml_changed so BarManager can react
    qml_path.unlink()
    handler.file_changed(str(qml_path))
    assert len(emitted) == 2


def test_hotkey_listener_unregisters_only_on_owning_worker_thread(qapp: QGuiApplication):
    main_tid = GetCurrentThreadId()
    reg_tids: list[int] = []
    unreg_tids: list[int] = []
    worker_ready = threading.Event()
    stop_signal = threading.Event()

    class FakeUser32:
        def PeekMessageW(self, *_args):
            return 0

        def RegisterHotKey(self, _hwnd, _hid, _mods, _vk):
            reg_tids.append(GetCurrentThreadId())
            worker_ready.set()
            return 1

        def UnregisterHotKey(self, _hwnd, _hid):
            unreg_tids.append(GetCurrentThreadId())
            return 1 if GetCurrentThreadId() in reg_tids else 0

        def GetMessageW(self, *_args):
            stop_signal.wait(timeout=3.0)
            return 0

        def PostThreadMessageW(self, _tid, msg, _w, _l):
            if msg == WM_QUIT:
                stop_signal.set()
            return 1

    dispatcher = hotkeys_mod.HotkeyDispatcher()
    binding = hotkeys_mod.HotkeyBinding("ctrl+alt+f12", 0x7B, MOD_CONTROL | MOD_ALT)
    with patch.object(hotkeys_mod, "user32", FakeUser32()):
        listener = hotkeys_mod.HotkeyListener([binding], dispatcher, {"DISPLAY1"})
        listener.start()
        assert worker_ready.wait(timeout=3.0)
        listener.stop()
        assert listener.wait(2000)

    assert len(reg_tids) == 1
    assert reg_tids[0] != main_tid
    assert unreg_tids == [reg_tids[0]]


def test_hotkey_listener_rapid_stop_before_queue_ready_exits_cleanly(qapp: QGuiApplication):
    entered_peek = threading.Event()
    allow_peek = threading.Event()
    post_calls: list[int] = []

    class FakeUser32:
        def __init__(self) -> None:
            self.queue_created = False
            self.quit_posted = threading.Event()

        def PeekMessageW(self, *_args):
            entered_peek.set()
            allow_peek.wait(timeout=3.0)
            self.queue_created = True
            return 0

        def RegisterHotKey(self, *_args):
            return 1

        def UnregisterHotKey(self, *_args):
            return 1

        def PostThreadMessageW(self, _tid, msg, _w, _l):
            if not self.queue_created:
                post_calls.append(0)
                return 0
            post_calls.append(1)
            if msg == WM_QUIT:
                self.quit_posted.set()
            return 1

        def GetMessageW(self, *_args):
            self.quit_posted.wait(timeout=3.0)
            return 0

    fake = FakeUser32()
    dispatcher = hotkeys_mod.HotkeyDispatcher()
    binding = hotkeys_mod.HotkeyBinding("ctrl+alt+f12", 0x7B, MOD_CONTROL | MOD_ALT)
    with patch.object(hotkeys_mod, "user32", fake):
        listener = hotkeys_mod.HotkeyListener([binding], dispatcher, {"DISPLAY1"})
        listener.start()
        assert entered_peek.wait(timeout=3.0)
        listener.stop()
        allow_peek.set()
        assert listener.wait(1000)

    assert post_calls == []


def test_screen_update_and_config_reload_clear_pending_qml_queue(qapp: QGuiApplication):
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    with (
        patch.object(manager_mod, "display_monitors", return_value={}),
        patch.object(manager_mod, "WidgetHotkeys", return_value=MagicMock()),
    ):
        mgr = BarManager(YasbConfig(), engine)

    try:
        # 1. Config reload clears pending QML timer & queue
        updated_cfg = YasbConfig.model_validate({"bars": {"b1": {"enabled": False, "screens": ["*"]}}})
        with (
            patch.object(mgr, "uses_file", return_value=True),
            patch.object(manager_mod, "get_config", return_value=updated_cfg),
            patch.object(manager_mod.widget_files, "report_undefined_widgets"),
            patch.object(manager_mod.widget_files, "report_outdated_widgets"),
        ):
            mgr._on_qml_changed("C:/fake/clock.qml")
            assert mgr._qml_timer.isActive()
            assert len(mgr._changed_qml) == 1

            mgr.on_config_modified()
            assert not mgr._qml_timer.isActive()
            assert len(mgr._changed_qml) == 0

        # 2. Screen update stops pending QML timer, clears queue, and disconnects qml_changed
        with (
            patch.object(mgr, "uses_file", return_value=True),
            patch.object(manager_mod, "reload_application") as mock_reload,
        ):
            mgr._on_qml_changed("C:/fake/clock.qml")
            assert mgr._qml_timer.isActive()
            assert len(mgr._changed_qml) == 1

            screen = qapp.primaryScreen()
            assert screen is not None
            mgr.on_screens_update(screen)
            assert mock_reload.called
            assert not mgr._qml_timer.isActive()
            assert len(mgr._changed_qml) == 0
    finally:
        mgr.shutdown()
        sip.delete(engine)
