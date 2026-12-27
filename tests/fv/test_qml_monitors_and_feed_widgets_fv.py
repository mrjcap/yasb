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


def test_qmlmon_001_weather_resets_choosing_and_guards_focus(qapp: QGuiApplication) -> None:
    src = _compile(BUILTIN_WIDGETS_DIR / "Weather" / "Weather.qml")
    assert "if (popup.visible && popup.choosing)" in src
    assert "choosing = false" in src


def test_qmlmon_002_server_monitor_guards_configure_after_destruction(qapp: QGuiApplication) -> None:
    src = _compile(BUILTIN_WIDGETS_DIR / "ServerMonitor" / "ServerMonitor.qml")
    assert "property bool _destroyed: false" in src
    assert "if (_destroyed)" in src
