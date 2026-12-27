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


def test_qmlnha_001_power_menu_stops_fadeout_and_guards_script_action(qapp: QGuiApplication) -> None:
    src = _compile(BUILTIN_WIDGETS_DIR / "PowerMenu" / "PowerMenu.qml")
    assert "if (!window.visible)" in src
    assert "fadeOut.stop()" in src
    assert 'opened.pending = ""' in src


def test_qmlnha_002_network_clears_expanded_and_passwords_on_hide(qapp: QGuiApplication) -> None:
    src = _compile(BUILTIN_WIDGETS_DIR / "Network" / "Network.qml")
    assert "popup.expanded = undefined" in src
    assert "if (popup.visible && expanded" in src
    assert "passwordField.clear()" in src


def test_qmlnha_003_brightness_stops_auto_light_timer_on_destruction(qapp: QGuiApplication) -> None:
    src = _compile(BUILTIN_WIDGETS_DIR / "Brightness" / "Brightness.qml")
    assert "autoLightTimer.stop()" in src
