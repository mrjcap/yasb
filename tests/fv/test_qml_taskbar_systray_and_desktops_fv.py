from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine

from core.qml_types import register_qml_types
from core.widget_files import BUILTIN_WIDGETS_DIR
from settings import QML_IMPORT_PATH


def _compile_qml(path: Path) -> None:
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(str(QML_IMPORT_PATH))
    comp = QQmlComponent(engine, QUrl.fromLocalFile(str(path)))
    assert comp.status() == QQmlComponent.Status.Ready, [e.toString() for e in comp.errors()]


def test_qmltask_001_002_taskbar_preview_compiles_and_guards(qapp: QGuiApplication) -> None:
    path = BUILTIN_WIDGETS_DIR / "Taskbar" / "TaskbarPreview.qml"
    _compile_qml(path)
    src = path.read_text(encoding="utf-8")
    assert "property bool _destroyed: false" in src
    assert "Component.onDestruction:" in src
    assert "hideFallback.stop()" in src
    assert "if (hwnd === peeking && !hiding && !_destroyed)" in src


def test_qmltask_003_window_switcher_guards_switch_while_closing(qapp: QGuiApplication) -> None:
    path = BUILTIN_WIDGETS_DIR / "WindowSwitcher" / "WindowSwitcher.qml"
    _compile_qml(path)
    src = path.read_text(encoding="utf-8")
    assert "if (!popup.visible || popup.closing || !holdModifiers" in src


def test_qmltask_004_taskbar_and_komorebi_stop_timers_on_destruction(qapp: QGuiApplication) -> None:
    tb = BUILTIN_WIDGETS_DIR / "Taskbar" / "Taskbar.qml"
    kw = BUILTIN_WIDGETS_DIR / "KomorebiWorkspaces" / "KomorebiWorkspaces.qml"
    _compile_qml(tb)
    _compile_qml(kw)
    tb_src = tb.read_text(encoding="utf-8")
    kw_src = kw.read_text(encoding="utf-8")
    assert "leaveTimer.stop()" in tb_src
    assert "fileTimer.stop()" in tb_src
    assert "Component.onDestruction: switchTimeout.stop()" in kw_src
