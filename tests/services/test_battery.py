import time
from collections.abc import Callable, Generator

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, QUrl
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine
from PyQt6.QtQuick import QQuickItem

from core.qml_types import register_qml_types
from core.services.battery import monitor as monitor_module
from core.services.battery.battery_api import POWER_TIME_UNLIMITED, BatteryData, BatteryWorker
from core.services.battery.monitor import BatteryMonitor
from core.widget_files import BUILTIN_WIDGETS_DIR
from settings import QML_IMPORT_PATH
from tests.support.bar import create_with_bar
from tests.support.qt import find_item, wait

ON_BATTERY = BatteryData(
    percent=60,
    is_charging=False,
    power_plugged=False,
    time_remaining=9000,
    rate=-12.345,
    voltage=12.4567,
    capacity=30000,
    full_capacity=50000,
    designed_capacity=60000,
    temperature=None,
    cycle_count=120,
    chemistry="LiP",
    health_percent=83.3,
)
CHARGING = BatteryData(8, True, True, POWER_TIME_UNLIMITED, None, None, None, None, None, None, None, None, None)


class FakeApi:
    def __init__(self) -> None:
        self.status: BatteryData | None = ON_BATTERY
        self.calls: int = 0

    def get_status(self) -> BatteryData | None:
        self.calls += 1
        return self.status


def _wait_until(predicate: Callable[[], bool], timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return True
        wait(5)
    QCoreApplication.processEvents()
    return predicate()


def _reset_battery_worker() -> None:
    inst = BatteryWorker._instance  # pyright: ignore[reportPrivateUsage]
    if inst is not None:
        inst.stop(2000)
    for retiring in list(BatteryWorker._retiring):  # pyright: ignore[reportPrivateUsage]
        retiring.stop(2000)
    BatteryWorker._retiring.clear()  # pyright: ignore[reportPrivateUsage]
    BatteryWorker._instance = None  # pyright: ignore[reportPrivateUsage]
    BatteryWorker._quitting = False  # pyright: ignore[reportPrivateUsage]


@pytest.fixture
def api(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> Generator[FakeApi]:
    _reset_battery_worker()
    api = FakeApi()
    monkeypatch.setattr(monitor_module.BatteryAPI, "instance", lambda: api)
    try:
        yield api
    finally:
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        _reset_battery_worker()


def create_widget(api: FakeApi) -> tuple[QQmlEngine, QQuickItem, QQuickItem]:
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(BUILTIN_WIDGETS_DIR / "Battery" / "Battery.qml")))
    widget = create_with_bar(component)
    assert isinstance(widget, QQuickItem), [error.toString() for error in component.errors()]
    monitor = widget.findChild(BatteryMonitor)
    assert monitor is not None
    expected_available = api.status is not None
    assert _wait_until(lambda: api.calls > 0 and monitor.property("available") is expected_available)
    # Qt only counts an item visible inside a visible parent
    root = QQuickItem()
    widget.setParentItem(root)
    return engine, root, widget


def item(widget: QQuickItem, name: str) -> QQuickItem:
    found = find_item(widget, name)
    assert found is not None, name
    return found


def test_the_monitor_publishes_the_battery_status(api: FakeApi):
    monitor = BatteryMonitor()
    assert _wait_until(lambda: monitor.property("available") is True)
    data = monitor.property("data")
    assert (data["percent"], data["charging"], data["timeText"], data["timeNatural"]) == (
        60,
        False,
        "2:30:00",
        "2 hours",
    )
    assert data["temperature"] is None

    api.status = None
    monitor.refresh()
    assert monitor.property("available") is False


def test_the_widget_fills_the_label_placeholders(api: FakeApi):
    _engine, _root, widget = create_widget(api)
    settings = widget.property("settings")
    settings.setProperty("label", "{percent}% {power}W {voltage}V {temperature} {health}% {chemistry} {nope}")
    label = find_item(widget, "label")
    assert label is not None
    assert label.property("text") == "60% 12.3W 12.46V N/A 83.3% LiP {nope}"
    assert widget.property("level") == "medium"
    assert item(widget, "icon").property("text") == ""

    widget.setProperty("showAlternate", True)
    assert label.property("text") == "60% | remaining: 2:30:00"
    settings.setProperty("timeRemainingNatural", True)
    assert label.property("text") == "60% | remaining: 2 hours"


def test_the_widget_shows_charging(api: FakeApi):
    api.status = CHARGING
    _engine, _root, widget = create_widget(api)
    widget.setProperty("showAlternate", True)
    assert widget.property("status") == "charging"
    assert widget.property("level") == "critical"
    assert item(widget, "icon").property("text") == ""
    assert item(widget, "label").property("text") == "8% | remaining: unlimited"


def test_the_widget_hides_without_a_battery(api: FakeApi):
    api.status = None
    _engine, _root, widget = create_widget(api)
    assert widget.property("visible") is False and widget.property("implicitWidth") == 0

    widget.property("settings").setProperty("hideUnsupported", False)
    assert widget.property("visible") is True
    assert item(widget, "label").property("text") == "Battery info not available"
