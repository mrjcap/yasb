from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine

from core.qml_types import register_qml_types
from settings import QML_IMPORT_PATH
from tests.support.qt import register_addons_type, register_cloud_type


def _engine() -> QQmlEngine:
    register_qml_types()
    register_addons_type()
    register_cloud_type()
    engine = QQmlEngine()
    engine.addImportPath(str(QML_IMPORT_PATH))
    return engine


def _compile_qml(engine: QQmlEngine, rel_path: str) -> str:
    path = Path(QML_IMPORT_PATH) / rel_path
    comp = QQmlComponent(engine, QUrl.fromLocalFile(str(path)))
    assert comp.status() == QQmlComponent.Status.Ready, [e.toString() for e in comp.errors()]
    return path.read_text(encoding="utf-8")


def test_qmlacs_001_cloud_window_stops_search_delay_on_close_and_signout(qapp: QGuiApplication) -> None:
    engine = _engine()
    src = _compile_qml(engine, "Yasb/Cloud/CloudWindow.qml")
    assert "if (window.signedIn)" in src
    assert "searchDelay.stop()" in src
    assert "Component.onDestruction: searchDelay.stop()" in src


def test_qmlacs_002_addon_preview_stops_rest_timer_on_reset_and_destruction(qapp: QGuiApplication) -> None:
    engine = _engine()
    src = _compile_qml(engine, "Yasb/Addons/AddonPreview.qml")
    assert "rest.stop()" in src
    assert "Component.onDestruction: reset()" in src


def test_qmlacs_003_detail_page_stops_copied_timer_on_addon_change_and_destruction(qapp: QGuiApplication) -> None:
    engine = _engine()
    src = _compile_qml(engine, "Yasb/Addons/DetailPage.qml")
    assert "copied.stop()" in src
    assert "Component.onDestruction: copied.stop()" in src
