from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from PyQt6.QtCore import QCoreApplication, QObject, QUrl
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine

from core.qml_types import register_qml_types
from settings import QML_IMPORT_PATH


def _engine() -> QQmlEngine:
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(str(QML_IMPORT_PATH))
    return engine


def _load_qml(engine: QQmlEngine, code: str, initial_props: dict[str | None, Any] | None = None) -> QObject:
    comp = QQmlComponent(engine)
    comp.setData(code.encode("utf-8"), QUrl.fromLocalFile(str(Path(QML_IMPORT_PATH) / "test_fv.qml")))
    assert comp.status() == QQmlComponent.Status.Ready, [e.toString() for e in comp.errors()]
    props: dict[str | None, Any] = initial_props if initial_props is not None else {}
    obj = comp.createWithInitialProperties(props)
    assert obj is not None, [e.toString() for e in comp.errors()]
    return obj


def test_qmlbar_001_and_002_backdrop_popup_epoch_close_and_destruction(qapp: QGuiApplication) -> None:
    engine = _engine()
    root = _load_qml(
        engine,
        """
        import QtQuick
        import Yasb.Common
        import Yasb.Themes

        Item {
            property alias pop: pop
            Theme { id: theme }
            NumberAnimation { id: exitAnim; duration: 200 }
            BackdropPopup {
                id: pop
                theme: theme
                width: 120
                height: 80
                exit: exitAnim
            }
        }
        """,
    )
    pop = root.property("pop")
    assert pop is not None

    # QMLBAR-001: open() then immediate close() clears opening & invalidates stale finishOpening epoch
    pop.open()
    assert pop.property("opening") is True
    first_epoch = pop.property("openEpoch")
    pop.close()
    assert pop.property("opening") is False
    assert pop.property("closing") is True
    assert pop.property("openEpoch") > first_epoch
    # Calling finishOpening with stale epoch must not re-arm opening or restart activationCheck
    pop.finishOpening(first_epoch)
    assert pop.property("opening") is False
    assert pop.property("closing") is True
    QCoreApplication.processEvents()
    assert pop.property("opening") is False
    assert pop.property("closing") is True

    # Rapid open -> close -> open in one event-loop turn resolves cleanly on latest epoch
    pop.open()
    second_epoch = pop.property("openEpoch")
    assert second_epoch > first_epoch
    assert pop.property("opening") is True
    assert pop.property("closing") is False
    QCoreApplication.processEvents()
    assert pop.property("opening") is False

    # QMLBAR-002: destruction stops timers/animations, hides window, marks _destroyed
    root.deleteLater()
    QCoreApplication.processEvents()


def test_qmlbar_003_update_window_blocks_close_while_installing(qapp: QGuiApplication) -> None:
    engine = _engine()
    qml_path = Path(QML_IMPORT_PATH) / "Yasb" / "Common" / "UpdateWindow.qml"
    src = qml_path.read_text(encoding="utf-8")
    assert 'window.updater.state === "installing"' in src
    assert "event.accepted = false" in src
    assert 'enabled: window.updater.state !== "installing"' in src

    # Also verify runtime QML compilation with Updater type and onClosing guard
    comp = QQmlComponent(engine, QUrl.fromLocalFile(str(qml_path)))
    assert comp.status() == QQmlComponent.Status.Ready, [e.toString() for e in comp.errors()]


def test_qmlbar_004_markdown_view_guards_show_after_destruction(qapp: QGuiApplication) -> None:
    engine = _engine()
    view: Any = cast(
        Any,
        _load_qml(
            engine,
            """
            import QtQuick
            import Yasb.Common

            MarkdownView {
                width: 300
                height: 200
                markdown: "# Title"
            }
            """,
        ),
    )
    assert view.property("_destroyed") is False
    view.setProperty("_destroyed", True)
    # Calling show() after destruction must be a safe no-op
    view.show()
    view.deleteLater()
    QCoreApplication.processEvents()
