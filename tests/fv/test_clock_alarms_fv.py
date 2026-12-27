# pyright: reportUnknownArgumentType=false
import json
import logging
import os
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6.QtCore import Q_ARG, Q_RETURN_ARG, QEventLoop, QMetaObject, QObject, QTimer, QUrl
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine, QQmlError
from PyQt6.QtQuick import QQuickItem, QQuickWindow

from core.qml_types import register_qml_types
from core.services.clock import alarms
from core.services.clock.alarms import Alarm, AlarmClock, AlarmService, CountdownTimer, Ring
from core.utils.notifier import Notifier
from core.utils.system import app_data_path
from core.widget_files import BUILTIN_WIDGETS_DIR
from settings import QML_IMPORT_PATH
from tests.support.bar import create_with_bar

CLOCK = BUILTIN_WIDGETS_DIR / "Clock" / "Clock.qml"
NOW = datetime(2026, 12, 16, 7, 30, 5)
type MakeClock = Callable[..., QQuickItem]


class Sounds:
    def __init__(self) -> None:
        self.played: list[str | None] = []

    def play(self, path: str | None, _flags: int) -> None:
        self.played.append(path)


@pytest.fixture(autouse=True)
def isolated_service(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    sounds = Sounds()
    monkeypatch.setattr("core.utils.notifier.winsound.PlaySound", sounds.play)
    monkeypatch.setattr(AlarmService, "_instance", None)
    app_data_path(alarms.ALARMS_FILE).unlink(missing_ok=True)
    return sounds.played


@pytest.fixture
def now(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    clock = SimpleNamespace(value=NOW)
    monkeypatch.setattr(alarms, "time", SimpleNamespace(time=lambda: clock.value.timestamp()))
    return clock


@pytest.fixture
def engine(qapp: QGuiApplication) -> QQmlEngine:
    register_qml_types()
    qml_engine = QQmlEngine()
    qml_engine.addImportPath(QML_IMPORT_PATH)
    return qml_engine


@pytest.fixture
def make_clock(engine: QQmlEngine) -> Iterator[MakeClock]:
    windows: list[QQuickWindow] = []

    def make(**settings: Any) -> QQuickItem:
        window = QQuickWindow()
        window.setGeometry(0, 0, 400, 32)
        windows.append(window)
        component = QQmlComponent(engine, QUrl.fromLocalFile(str(CLOCK)))
        clock = create_with_bar(component, edge="top")
        assert isinstance(clock, QQuickItem), [error.toString() for error in component.errors()]
        group = clock.property("settings")
        for name, value in settings.items():
            group.setProperty(name, value)
        clock.setParentItem(window.contentItem())
        clock.setHeight(32)
        window.show()
        _wait(30)
        return clock

    yield make
    for window in windows:
        window.close()


def _wait(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


# CLK-001: Empty widgets / ringing guards
def test_clk001_check_stop_sound_and_ringing_with_no_widgets(now: SimpleNamespace) -> None:
    service = AlarmService.instance()
    service.alarms = [Alarm(1, 7, 30, [], "Gym", True, (NOW - timedelta(hours=8)).timestamp())]
    service.ringing = [Ring(2, "timer", "Tea", NOW.timestamp(), 60)]

    # check() without widgets must not raise or mark service ready
    service.check()
    assert service.ready is False
    assert [ring.kind for ring in service.ringing] == ["timer", "alarm"]

    # _start_sound() and _repeat_sound() guard empty widgets and empty ringing
    service._start_sound()  # pyright: ignore[reportPrivateUsage]
    service._repeat_sound()  # pyright: ignore[reportPrivateUsage]

    # stop() advances queue and saves without IndexError even with no widgets
    service.stop()
    assert len(service.ringing) == 1
    assert service.ringing[0].kind == "alarm"
    saved = json.loads(app_data_path(alarms.ALARMS_FILE).read_text(encoding="utf-8"))
    assert len(saved["ringing"]) == 1

    # AlarmClock.ringing property handles empty service.widgets
    clock = AlarmClock()
    service.widgets.clear()
    service.ready = True
    assert clock.property("ringing") is None

    # Empty ringing guard on _start_sound / _repeat_sound with widget present
    service.widgets.append(clock)
    service.ringing.clear()
    service._start_sound()  # pyright: ignore[reportPrivateUsage]
    service._repeat_sound()  # pyright: ignore[reportPrivateUsage]


# CLK-002: _play() guards empty ringing and stops timer
def test_clk002_play_stops_timer_when_ringing_is_empty(isolated_service: list[str | None]) -> None:
    service = AlarmService.instance()
    service.ringing = []
    service._sound.start(500)  # pyright: ignore[reportPrivateUsage]

    service._play()  # pyright: ignore[reportPrivateUsage]
    assert not service._sound.isActive()  # pyright: ignore[reportPrivateUsage]
    assert isolated_service == []


# CLK-003: register_widget deduplicates; unregister_widget ignores missing
def test_clk003_register_and_unregister_are_idempotent() -> None:
    clock = AlarmClock()
    other = AlarmClock()
    service = AlarmService.instance()

    service.register_widget(clock)
    assert service.widgets.count(clock) == 1

    service.unregister_widget(clock)
    service.unregister_widget(clock)  # second call must not raise ValueError
    assert clock not in service.widgets

    service.unregister_widget(other)
    service.unregister_widget(other)
    assert service.widgets == []


# CLK-004: _new_id() accounts for self.ringing
def test_clk004_new_id_avoids_ringing_ids(now: SimpleNamespace) -> None:
    service = AlarmService.instance()
    service.ringing = [Ring(5, "alarm", "Orphan", NOW.timestamp())]
    assert service._new_id() == 6  # pyright: ignore[reportPrivateUsage]

    service.alarms = []
    service.timers = []
    service.ringing = [Ring(10, "timer", "Tea", NOW.timestamp(), 60)]
    service.snooze(5)
    assert len(service.timers) == 1
    assert service.timers[0].id > 10


# CLK-005: _stop_alarm() removes all matching rings, emits ringing_changed, and saves
def test_clk005_stop_alarm_removes_all_non_head_matches_and_notifies(
    now: SimpleNamespace, isolated_service: list[str | None]
) -> None:
    service = AlarmService.instance()
    service.ringing = [
        Ring(1, "timer", "Tea", NOW.timestamp(), 60),
        Ring(7, "alarm", "Dup1", NOW.timestamp()),
        Ring(8, "alarm", "Other", NOW.timestamp()),
        Ring(7, "alarm", "Dup2", NOW.timestamp()),
    ]
    emitted: list[bool] = []
    service.ringing_changed.connect(lambda: emitted.append(True))

    service._stop_alarm(7)  # pyright: ignore[reportPrivateUsage]
    assert [(r.kind, r.id) for r in service.ringing] == [("timer", 1), ("alarm", 8)]
    assert emitted == [True]
    assert None not in isolated_service
    saved = json.loads(app_data_path(alarms.ALARMS_FILE).read_text(encoding="utf-8"))
    assert [(r["kind"], r["id"]) for r in saved["ringing"]] == [("timer", 1), ("alarm", 8)]

    # No-op when nothing matches
    emitted.clear()
    service._stop_alarm(999)  # pyright: ignore[reportPrivateUsage]
    assert emitted == []


def test_clk005_stop_alarm_removes_head_and_trailing_duplicates(
    now: SimpleNamespace, isolated_service: list[str | None]
) -> None:
    service = AlarmService.instance()
    service.ringing = [
        Ring(7, "alarm", "Head", NOW.timestamp()),
        Ring(1, "timer", "Tea", NOW.timestamp(), 60),
        Ring(7, "alarm", "Tail", NOW.timestamp()),
    ]
    service._stop_alarm(7)  # pyright: ignore[reportPrivateUsage]
    assert [(r.kind, r.id) for r in service.ringing] == [("timer", 1)]
    assert None in isolated_service


# CLK-006: Atomic _save() and app_data_path() inside try/except OSError
def test_clk006_save_is_atomic_and_cleans_up_on_replace_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = AlarmService.instance()
    path = app_data_path(alarms.ALARMS_FILE)
    service.alarms = [Alarm(1, 8, 0, [0], "Initial", True, 100.0)]
    service._save()  # pyright: ignore[reportPrivateUsage]
    original_content = path.read_text(encoding="utf-8")
    assert list(path.parent.glob(f".{path.name}.*.tmp")) == []

    def fail_replace(_src: str | os.PathLike[str], _dst: str | os.PathLike[str]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(alarms.os, "replace", fail_replace)
    service.alarms = [Alarm(2, 9, 0, [], "Updated", True, 200.0)]
    with caplog.at_level(logging.ERROR):
        service._save()  # pyright: ignore[reportPrivateUsage]

    assert path.read_text(encoding="utf-8") == original_content
    assert list(path.parent.glob(f".{path.name}.*.tmp")) == []
    assert "Could not write" in caplog.text


def test_clk006_app_data_path_oserror_is_handled_in_load_and_save(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail_path(_filename: str | None = None) -> Path:
        raise OSError("no appdata")

    monkeypatch.setattr(alarms, "app_data_path", fail_path)
    with caplog.at_level(logging.WARNING):
        service = AlarmService()
        service._save()  # pyright: ignore[reportPrivateUsage]
    assert "Could not read" in caplog.text
    assert "Could not write" in caplog.text


# CLK-007: _load() validation and atomic state commit
@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"alarms": "not-a-list", "timers": [], "ringing": []},
        {"alarms": ["not-a-dict"], "timers": [], "ringing": []},
        {
            "alarms": [{"id": True, "hour": 7, "minute": 30, "days": [], "name": "", "on": True, "after": 0}],
            "timers": [],
            "ringing": [],
        },
        {
            "alarms": [{"id": 1, "hour": 24, "minute": 0, "days": [], "name": "", "on": True, "after": 0}],
            "timers": [],
            "ringing": [],
        },
        {
            "alarms": [{"id": 1, "hour": 7, "minute": 60, "days": [], "name": "", "on": True, "after": 0}],
            "timers": [],
            "ringing": [],
        },
        {
            "alarms": [{"id": 1, "hour": 7, "minute": 0, "days": [7], "name": "", "on": True, "after": 0}],
            "timers": [],
            "ringing": [],
        },
        {
            "alarms": [],
            "timers": [{"id": 1, "name": "Bad", "duration": 0, "ends_at": 100.0}],
            "ringing": [],
        },
        {
            "alarms": [],
            "timers": [],
            "ringing": [{"id": 1, "kind": "unknown", "name": "", "at": 100.0}],
        },
        '{"alarms": [], "timers": [], "ringing": [{"id": 1, "kind": "alarm", "name": "", "at": NaN}]}',
    ],
)
def test_clk007_load_rejects_invalid_data_atomically(payload: Any, caplog: pytest.LogCaptureFixture) -> None:
    service = AlarmService.instance()
    existing_alarm = Alarm(99, 6, 15, [0], "Keep", True, 10.0)
    existing_timer = CountdownTimer(98, "KeepTimer", 60, 0, 30)
    existing_ring = Ring(97, "alarm", "KeepRing", 20.0)
    service.alarms = [existing_alarm]
    service.timers = [existing_timer]
    service.ringing = [existing_ring]

    path = app_data_path(alarms.ALARMS_FILE)
    text = payload if isinstance(payload, str) else json.dumps(payload)
    path.write_text(text, encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        service._load()  # pyright: ignore[reportPrivateUsage]

    assert service.alarms == [existing_alarm]
    assert service.timers == [existing_timer]
    assert service.ringing == [existing_ring]
    assert "Could not read" in caplog.text


# CLK-008: Notifier.stopSound() handles RuntimeError
def test_clk008_stop_sound_catches_runtime_error(
    now: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail_on_stop(path: str | None, _flags: int) -> None:
        if path is None:
            raise RuntimeError("audio device busy")

    monkeypatch.setattr("core.utils.notifier.winsound.PlaySound", fail_on_stop)
    notifier = Notifier()
    with caplog.at_level(logging.WARNING):
        notifier.stopSound()
    assert "Could not stop the sound" in caplog.text

    # AlarmService.stop() must complete queue advance, emit, and save
    clock = AlarmClock()
    service = AlarmService.instance()
    service.ringing = [
        Ring(1, "alarm", "First", NOW.timestamp()),
        Ring(2, "timer", "Second", NOW.timestamp(), 60),
    ]
    emitted: list[bool] = []
    service.ringing_changed.connect(lambda: emitted.append(True))
    service.stop()
    assert [(r.kind, r.id) for r in service.ringing] == [("timer", 2)]
    assert emitted == [True]
    saved = json.loads(app_data_path(alarms.ALARMS_FILE).read_text(encoding="utf-8"))
    assert len(saved["ringing"]) == 1
    assert clock.property("alarms") == []


# CLK-009: Clock.qml null/zero guards
def test_clk009_qml_guards_null_ring_missing_alarm_and_zero_duration(engine: QQmlEngine, make_clock: MakeClock) -> None:
    warnings: list[QQmlError] = []
    engine.warnings.connect(warnings.extend)

    clock = make_clock()
    assert QMetaObject.invokeMethod(clock, "ringTitle", Q_RETURN_ARG(str), Q_ARG("QVariant", None)) == ""
    assert QMetaObject.invokeMethod(clock, "ringText", Q_RETURN_ARG(str), Q_ARG("QVariant", None)) == ""

    # Missing alarm ID must not raise TypeError
    QMetaObject.invokeMethod(clock, "editAlarm", Q_ARG(int, 999))
    assert clock.property("editor") == ""

    # Calling appear() while alarms.ringing is null must keep ringWindow.ring non-null
    ring_window = clock.findChild(QObject, "ringing")
    assert ring_window is not None
    QMetaObject.invokeMethod(ring_window, "appear")
    assert ring_window.property("ring") is not None

    # Emitting ringingChanged while ringing is null must keep ringWindow.ring non-null
    AlarmService.instance().ringing_changed.emit()
    _wait(30)
    assert ring_window.property("ring") is not None

    # Zero-duration timer entry must not emit QML errors or NaN width
    AlarmService.instance().timers = [CountdownTimer(1, "Zero", 0, NOW.timestamp() + 10)]
    AlarmService.instance().timers_changed.emit()
    QMetaObject.invokeMethod(clock, "toggleCalendar")
    tabs = clock.findChild(QObject, "tabs")
    assert tabs is not None
    tabs.setProperty("currentIndex", 2)
    _wait(50)

    error_texts = [w.toString() for w in warnings if "TypeError" in w.toString() or "NaN" in w.toString()]
    assert error_texts == []


# ---------------------------------------------------------------------------
# Fresh-Eyes Review 1 regression tests (F-01, F-11, F-12, F-14)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("minutes", [0, -5])
def test_f01_snooze_rejects_non_positive_minutes(now: SimpleNamespace, minutes: int) -> None:
    clock = AlarmClock()
    service = AlarmService.instance()
    ring = Ring(1, "timer", "Egg", NOW.timestamp(), 60)
    service.ringing = [ring]
    service.timers = []

    clock.snooze(minutes)
    assert service.ringing == [ring]
    assert service.timers == []

    service.snooze(minutes)
    assert service.ringing == [ring]
    assert service.timers == []


def test_f11_queued_ring_without_widgets_sounds_when_widget_registers(
    now: SimpleNamespace, isolated_service: list[str | None]
) -> None:
    service = AlarmService.instance()
    service.alarms = [Alarm(1, 7, 30, [], "Gym", True, (NOW - timedelta(hours=8)).timestamp())]

    # Due while no widgets exist -> queued silently with sound_until == 0.
    service.check()
    assert len(service.ringing) == 1
    assert service.ringing[0].sound_until == 0
    assert isolated_service == []

    # When a widget registers and check() runs, the silent queued ring must sound.
    clock = AlarmClock()
    service.check()
    assert service.ringing[0].sound_until > NOW.timestamp()
    assert len(isolated_service) == 1
    service.unregister_widget(clock)


def test_f12_appending_ring_does_not_reset_head_sound_until(
    now: SimpleNamespace, isolated_service: list[str | None]
) -> None:
    clock = AlarmClock()
    service = AlarmService.instance()
    service.ringing = [Ring(1, "timer", "Tea", NOW.timestamp(), 60)]
    service.ready = True
    service._start_sound()  # pyright: ignore[reportPrivateUsage]
    original_until = service.ringing[0].sound_until
    plays_before = len(isolated_service)

    now.value += timedelta(seconds=15)
    service.alarms = [Alarm(2, 7, 30, [], "Gym", True, (NOW - timedelta(hours=8)).timestamp())]
    service.check()

    assert [r.id for r in service.ringing] == [1, 2]
    assert service.ringing[0].sound_until == original_until
    assert len(isolated_service) == plays_before
    service.unregister_widget(clock)


def test_f14_notifier_play_sound_exposes_bool_return_type_to_qt_metaobject() -> None:
    meta = Notifier.staticMetaObject
    signatures: dict[str, str] = {}
    for index in range(meta.methodCount()):
        method = meta.method(index)
        sig = bytes(method.methodSignature()).decode("ascii")
        if sig.startswith("playSound("):
            signatures[sig] = method.typeName() or ""
    assert signatures == {"playSound()": "bool", "playSound(QString)": "bool"}
