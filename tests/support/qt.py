from functools import cache

from PyQt6.QtCore import QEventLoop, QObject, QTimer
from PyQt6.QtQml import qmlRegisterSingletonType, qmlRegisterUncreatableType
from PyQt6.QtQuick import QQuickItem

from core.addons.window import Addons
from core.cloud.ui.cloud import Cloud
from core.qml_types import QML_URI, QML_VERSION


@cache
def register_addons_type() -> None:
    """Register Addons once per pytest process so PyQt6's 60-type QML table never overflows."""
    qmlRegisterUncreatableType(Addons, QML_URI, *QML_VERSION, "Addons is created by the Addons window", "Addons")


@cache
def register_cloud_type() -> None:
    """Register Cloud once per pytest process so PyQt6's 60-type QML table never overflows."""
    qmlRegisterUncreatableType(Cloud, QML_URI, *QML_VERSION, "Cloud is created by YASB Cloud", "Cloud")


def wait(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def renew_singleton(typ: type[QObject]) -> None:
    """Gives the next engine that uses the QML singleton its own one, where it would be null after an earlier test used
    it. PyQt allows 30 registrations in all, so only for tests of the singleton itself."""
    qmlRegisterSingletonType(typ, QML_URI, *QML_VERSION, lambda _engine, _script_engine: typ(), typ.__name__)


def find_item(parent: QQuickItem, name: str) -> QQuickItem | None:
    for child in parent.childItems():
        if child.objectName() == name:
            return child
        if (found := find_item(child, name)) is not None:
            return found
    return None
