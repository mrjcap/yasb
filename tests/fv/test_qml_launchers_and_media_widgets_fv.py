from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine

from core.qml_types import register_qml_types
from core.widget_files import BUILTIN_WIDGETS_DIR
from settings import QML_IMPORT_PATH


def _compile(path: Path) -> str:
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(str(QML_IMPORT_PATH))
    comp = QQmlComponent(engine, QUrl.fromLocalFile(str(path)))
    assert comp.status() == QQmlComponent.Status.Ready, [e.toString() for e in comp.errors()]
    return path.read_text(encoding="utf-8")


def test_qmllm_001_media_stops_volume_timer_on_hide_and_destroy(qapp: QGuiApplication) -> None:
    src = _compile(BUILTIN_WIDGETS_DIR / "Media" / "Media.qml")
    assert "volumeTimer.stop()" in src
    assert "popup.visible && popup.volumeHovered && media.app !== null" in src


def test_qmllm_002_color_picker_and_quicklaunch_stop_on_destruction(qapp: QGuiApplication) -> None:
    cp = _compile(BUILTIN_WIDGETS_DIR / "QuickLaunch" / "ColorPicker.qml")
    ql = _compile(BUILTIN_WIDGETS_DIR / "QuickLaunch" / "QuickLaunch.qml")
    assert "Component.onDestruction: stop()" in cp
    assert "colorPicker.stop()" in ql


def test_qmllm_003_wallpapers_gallery_guards_show_current_during_dismiss(qapp: QGuiApplication) -> None:
    src = _compile(BUILTIN_WIDGETS_DIR / "Wallpapers" / "Wallpapers.qml")
    assert "if (!visible || fadeOut.running)" in src
    assert "fadeOut.stop()" in src
