# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

import math
import threading
import time
from collections.abc import Callable
from ctypes import POINTER, wintypes
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QEventLoop, QObject, QTimer, QUrl
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine, QQmlError
from PyQt6.QtQuick import QQuickItem

from core.services.battery import history
from core.services.disk import disk_api
from core.services.disk.disk_api import DiskWorker, DriveSpeeds
from core.services.energy_saver import energy_saver as es_service
from core.services.energy_saver.energy_saver import EnergySaver
from core.utils.win32.constants import (
    AC_LINE_OFFLINE,
    AC_LINE_ONLINE,
    BATTERY_PERCENTAGE_UNKNOWN,
    ERROR_SUCCESS,
    RPC_E_CHANGED_MODE,
    S_OK,
)
from core.utils.win32.structs import SRU_STATS_FIELD, SRU_STATS_RECORD, SRU_STATS_RECORD_SET
from core.utils.win32.undocumented import (
    ENERGY_SAVER_OVERRIDE_AUTOMATIC,
    ENERGY_SAVER_OVERRIDE_OFF,
    ENERGY_SAVER_OVERRIDE_ON,
    SRU_CHARGE_CAPACITY,
    SRU_CHARGE_FULL_CAPACITY,
    SRU_CHARGE_STATE,
    SRU_CHARGE_TIME,
    SRU_ENERGY_ON_BATTERY,
)
from core.widget_files import BUILTIN_WIDGETS_DIR
from settings import QML_IMPORT_PATH
from tests.support.bar import create_with_bar


def wait(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def _until(predicate: Callable[[], bool]) -> None:
    for _ in range(200):
        if predicate():
            return
        wait(5)
    assert predicate()


# ---------------------------------------------------------------------------
# DBE-001: DiskWorker singleton identity guard in stop() and release()
# ---------------------------------------------------------------------------


def test_dbe_001_stale_worker_stop_and_release_do_not_clobber_active_singleton(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(DiskWorker, "_instance", None)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    monkeypatch.setattr(threading.Thread, "join", lambda self, timeout=None: None)

    w1 = DiskWorker.get_instance(5000)
    assert DiskWorker._instance is w1

    # Simulate replacement singleton w2 becoming active
    w2 = DiskWorker(5000)
    w2._users = 1
    DiskWorker._instance = w2

    # Stopping or releasing stale w1 must NOT clear _instance pointing to w2
    w1.release()
    assert DiskWorker._instance is w2
    w1.stop()
    assert DiskWorker._instance is w2

    # Stopping active w2 DOES clear _instance
    w2.stop()
    assert DiskWorker._instance is None


# ---------------------------------------------------------------------------
# DBE-002: DiskWorker.release() refcount underflow guard
# ---------------------------------------------------------------------------


def test_dbe_002_release_never_underflows_refcount(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(DiskWorker, "_instance", None)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    w = DiskWorker.get_instance(5000)
    assert w._users == 1

    # Release at 1 drops to 0 and clears _instance
    w.release()
    assert w._users == 0
    assert DiskWorker._instance is None

    # Extra releases must be no-ops (never go negative)
    w.release()
    w.release()
    assert w._users == 0

    # A brand new worker at 0 released directly stays at 0
    w2 = DiskWorker(5000)
    w2.release()
    assert w2._users == 0
    w2._disconnect_quit()


# ---------------------------------------------------------------------------
# DBE-002b: DiskWorker disconnects aboutToQuit slot on release() and stop()
# ---------------------------------------------------------------------------


def test_dbe_002b_release_and_stop_disconnect_about_to_quit(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(DiskWorker, "_instance", None)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    monkeypatch.setattr(threading.Thread, "join", lambda self, timeout=None: None)

    disconnected: list[Any] = []
    connected: list[Any] = []

    class FakeSignal:
        def connect(self, slot: Any) -> None:
            connected.append(slot)

        def disconnect(self, slot: Any) -> None:
            if slot not in connected:
                raise TypeError("not connected")
            connected.remove(slot)
            disconnected.append(slot)

    fake_app = SimpleNamespace(aboutToQuit=FakeSignal())
    monkeypatch.setattr(disk_api.QCoreApplication, "instance", staticmethod(lambda: fake_app))

    w1 = DiskWorker.get_instance(5000)
    assert len(connected) == 1
    w1.release()
    assert connected == []
    assert len(disconnected) == 1

    w2 = DiskWorker.get_instance(5000)
    assert len(connected) == 1
    w2.stop()
    assert connected == []
    assert len(disconnected) == 2

    # Repeated disconnect is safe and idempotent
    w2.stop()
    w2.release()


# ---------------------------------------------------------------------------
# DBE-003: DriveSpeeds checks PdhAddEnglishCounterW and guards null handles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("statuses", [(1, 0), (0, 1), (1, 1)])
def test_dbe_003_drive_speeds_closes_query_if_either_counter_fails(
    monkeypatch: pytest.MonkeyPatch, statuses: tuple[int, int]
) -> None:
    closed: list[int] = []
    calls = {"idx": 0}
    array_calls = 0

    class FakePdh:
        def PdhOpenQueryW(self, _src: Any, _user: Any, query: Any) -> int:
            query._obj.value = 0x1234
            return 0

        def PdhAddEnglishCounterW(self, _query: Any, _path: str, _user: Any, counter: Any) -> int:
            status = statuses[calls["idx"]]
            calls["idx"] += 1
            if status == 0:
                counter._obj.value = 0x5678 + calls["idx"]
            return status

        def PdhCloseQuery(self, query: Any) -> int:
            closed.append(query.value)
            return 0

        def PdhCollectQueryData(self, _query: Any) -> int:
            raise AssertionError("Should not collect on closed query")

        def PdhGetFormattedCounterArrayW(self, *_args: Any) -> int:
            nonlocal array_calls
            array_calls += 1
            return 0

    monkeypatch.setattr(disk_api, "pdh", FakePdh())
    speeds = DriveSpeeds()
    assert closed == [0x1234]
    assert not speeds._query.value
    assert not speeds._reads.value
    assert not speeds._writes.value
    assert speeds.read() == ({}, {})
    assert speeds._values(wintypes.HANDLE()) == {}
    assert array_calls == 0


# ---------------------------------------------------------------------------
# DBE-004: BatteryHistory._query() COM apartment balance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hr", "expect_uninit", "expect_raise"),
    [
        (S_OK, True, False),
        (1, True, False),  # S_FALSE
        (RPC_E_CHANGED_MODE, False, False),
        (-2147024891, False, True),  # E_ACCESSDENIED
    ],
)
def test_dbe_004_query_balances_com_initialize_and_uninitialize(
    monkeypatch: pytest.MonkeyPatch, hr: int, expect_uninit: bool, expect_raise: bool
) -> None:
    uninit_calls = 0

    monkeypatch.setattr(history, "CoInitialize", lambda: hr)

    def fake_uninit() -> None:
        nonlocal uninit_calls
        uninit_calls += 1

    monkeypatch.setattr(history, "CoUninitialize", fake_uninit)
    monkeypatch.setattr(history, "SruQueryStats", lambda *_args: ERROR_SUCCESS)
    monkeypatch.setattr(history, "SruFreeRecordSet", lambda _found: None)

    if expect_raise:
        with pytest.raises(OSError):
            with history._query(0, 0, 24):
                pass
    else:
        with history._query(0, 0, 24) as records:
            assert list(records) == []

    assert uninit_calls == int(expect_uninit)


# ---------------------------------------------------------------------------
# DBE-005: SRUM null pointers, missing keys, and NULL energies slice
# ---------------------------------------------------------------------------


def test_dbe_005_query_skips_free_on_null_found_and_handles_null_records(monkeypatch: pytest.MonkeyPatch) -> None:
    freed = 0
    monkeypatch.setattr(history, "CoInitialize", lambda: S_OK)
    monkeypatch.setattr(history, "CoUninitialize", lambda: None)

    def fake_free(_found: Any) -> None:
        nonlocal freed
        freed += 1

    monkeypatch.setattr(history, "SruFreeRecordSet", fake_free)

    # Case 1: found remains NULL
    monkeypatch.setattr(history, "SruQueryStats", lambda *_args: ERROR_SUCCESS)
    with history._query(0, 0, 24) as records:
        assert list(records) == []
    assert freed == 0

    # Case 2: found is non-null, Count > 0, Records is NULL
    empty_set = SRU_STATS_RECORD_SET(Count=3, Records=POINTER(SRU_STATS_RECORD)())

    def return_null_records(_p: int, _s: Any, _e: Any, _f: int, found: Any) -> int:
        found._obj.contents = empty_set
        return ERROR_SUCCESS

    monkeypatch.setattr(history, "SruQueryStats", return_null_records)
    with history._query(0, 0, 24) as records:
        assert list(records) == []
    assert freed == 1


def test_dbe_005_read_levels_skips_malformed_records(monkeypatch: pytest.MonkeyPatch) -> None:
    now_ft = int(time.time()) * 10_000_000 + history.UNIX_EPOCH
    valid_fields = (SRU_STATS_FIELD * 4)(
        SRU_STATS_FIELD(SRU_CHARGE_TIME, 1, now_ft, None),
        SRU_STATS_FIELD(SRU_CHARGE_STATE, 0, 0x0201, None),
        SRU_STATS_FIELD(SRU_CHARGE_FULL_CAPACITY, 0, 50000, None),
        SRU_STATS_FIELD(SRU_CHARGE_CAPACITY, 0, 25000, None),
    )
    missing_key_fields = (SRU_STATS_FIELD * 1)(SRU_STATS_FIELD(SRU_CHARGE_TIME, 1, now_ft, None))
    zero_full_fields = (SRU_STATS_FIELD * 4)(
        SRU_STATS_FIELD(SRU_CHARGE_TIME, 1, now_ft, None),
        SRU_STATS_FIELD(SRU_CHARGE_STATE, 0, 0x0201, None),
        SRU_STATS_FIELD(SRU_CHARGE_FULL_CAPACITY, 0, 0, None),
        SRU_STATS_FIELD(SRU_CHARGE_CAPACITY, 0, 25000, None),
    )
    records = (SRU_STATS_RECORD * 4)(
        SRU_STATS_RECORD(FieldCount=2, Fields=POINTER(SRU_STATS_FIELD)()),
        SRU_STATS_RECORD(FieldCount=1, Fields=missing_key_fields),
        SRU_STATS_RECORD(FieldCount=4, Fields=zero_full_fields),
        SRU_STATS_RECORD(FieldCount=4, Fields=valid_fields),
    )
    record_set = SRU_STATS_RECORD_SET(Count=len(records), Records=records)

    monkeypatch.setattr(history, "CoInitialize", lambda: S_OK)
    monkeypatch.setattr(history, "CoUninitialize", lambda: None)
    monkeypatch.setattr(history, "SruFreeRecordSet", lambda _found: None)

    def query_stats(_p: int, _s: Any, _e: Any, _f: int, found: Any) -> int:
        found._obj.contents = record_set
        return ERROR_SUCCESS

    monkeypatch.setattr(history, "SruQueryStats", query_stats)
    levels = history.read_levels(24)
    assert len(levels) == 1
    assert levels[0]["percent"] == 50


def test_dbe_005_read_apps_guards_null_energies_with_nonzero_count(monkeypatch: pytest.MonkeyPatch) -> None:
    records = (SRU_STATS_RECORD * 1)(SRU_STATS_RECORD(AppId="test.exe"))
    record_set = SRU_STATS_RECORD_SET(Count=1, Records=records)

    monkeypatch.setattr(history, "CoInitialize", lambda: S_OK)
    monkeypatch.setattr(history, "CoUninitialize", lambda: None)
    monkeypatch.setattr(history, "SruFreeRecordSet", lambda _found: None)

    def query_stats(_p: int, _s: Any, _e: Any, _f: int, found: Any) -> int:
        found._obj.contents = record_set
        return ERROR_SUCCESS

    def retrieve_null_energies(_rec: Any, state: Any, _comp: Any, count: Any, _energies: Any) -> int:
        state._obj.value = SRU_ENERGY_ON_BATTERY
        count._obj.value = 2
        return ERROR_SUCCESS

    monkeypatch.setattr(history, "SruQueryStats", query_stats)
    monkeypatch.setattr(history, "SruRetrieveEnergyRecord", retrieve_null_energies)
    assert history.read_apps(24, False) == []


# ---------------------------------------------------------------------------
# DBE-006: BatteryHistory._ask() monotonic generation guard across reopen
# ---------------------------------------------------------------------------


def test_dbe_006_stale_worker_from_closed_popup_does_not_overwrite_newer_cache(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(history.BatteryHistory, "_cached_levels", {})
    monkeypatch.setattr(history.BatteryHistory, "_cached_apps", {})
    monkeypatch.setattr(history.BatteryHistory, "_latest_seq", {})
    monkeypatch.setattr(history.BatteryHistory, "_cached_seq", {})

    first_started = threading.Event()
    release_first = threading.Event()
    calls = {"levels": 0}

    def fake_read_levels(hours: int) -> list[dict[str, Any]]:
        calls["levels"] += 1
        call_num = calls["levels"]
        if call_num == 1:
            first_started.set()
            release_first.wait(5)
            return [{"percent": 11, "hours": hours}]
        return [{"percent": 99, "hours": hours}]

    monkeypatch.setattr(history, "read_levels", fake_read_levels)
    monkeypatch.setattr(history, "read_apps", lambda _h, _i: [])

    first = history.BatteryHistory()
    wait(10)
    assert first_started.wait(5)
    # Popup closes while first worker is still blocked
    sip.delete(first)

    # Popup reopens and completes immediately with fresh data (99%)
    second = history.BatteryHistory()
    _until(lambda: not second.property("loading"))
    assert second.property("levels") == [{"percent": 99, "hours": 24}]
    assert history.BatteryHistory._cached_levels[(24,)] == [{"percent": 99, "hours": 24}]

    # Now let the slow first worker finish with stale data (11%)
    release_first.set()
    wait(50)
    assert history.BatteryHistory._cached_levels[(24,)] == [{"percent": 99, "hours": 24}]
    assert second.property("levels") == [{"percent": 99, "hours": 24}]
    sip.delete(second)


# ---------------------------------------------------------------------------
# DBE-007: EnergySaver._switch() handles unknown ACLineStatus / BatteryLifePercent
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("on", "ac_status", "percent", "expected_override"),
    [
        # Unknown AC line status -> explicit override, never AUTOMATIC, never calls _threshold()
        (True, 255, 10, ENERGY_SAVER_OVERRIDE_ON),
        (False, 255, 10, ENERGY_SAVER_OVERRIDE_OFF),
        # Offline with unknown battery percent -> explicit override, never calls _threshold()
        (True, AC_LINE_OFFLINE, BATTERY_PERCENTAGE_UNKNOWN, ENERGY_SAVER_OVERRIDE_ON),
        (False, AC_LINE_OFFLINE, BATTERY_PERCENTAGE_UNKNOWN, ENERGY_SAVER_OVERRIDE_OFF),
        # Online with no battery (255) -> existing desktop behavior preserved
        (False, AC_LINE_ONLINE, BATTERY_PERCENTAGE_UNKNOWN, ENERGY_SAVER_OVERRIDE_AUTOMATIC),
    ],
)
def test_dbe_007_switch_handles_unknown_power_status(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
    on: bool,
    ac_status: int,
    percent: int,
    expected_override: int,
) -> None:
    writes: list[int] = []

    def power_status(reference: Any) -> bool:
        status = reference._obj
        status.ACLineStatus = ac_status
        status.BatteryLifePercent = percent
        return True

    def publish(_state: int, _type: None, buffer: Any, _length: int, _scope: None) -> int:
        writes.append(buffer._obj.value)
        return 0

    def fail_threshold() -> int:
        raise AssertionError("_threshold() must not be called for unknown power status or AC online")

    monkeypatch.setattr(es_service, "GetSystemPowerStatus", power_status)
    monkeypatch.setattr(es_service, "RtlPublishWnfStateData", publish)
    monkeypatch.setattr(EnergySaver, "_threshold", staticmethod(fail_threshold))

    EnergySaver()._switch(on)
    assert writes == [expected_override]


# ---------------------------------------------------------------------------
# DBE-007b: EnergySaver._threshold() null-checks PowerGetActiveScheme pointer
# ---------------------------------------------------------------------------


def test_dbe_007b_threshold_raises_oserror_on_null_scheme(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    freed = 0

    def fake_get_scheme(_user: Any, _scheme: Any) -> int:
        return ERROR_SUCCESS

    def fake_local_free(_ptr: Any) -> None:
        nonlocal freed
        freed += 1

    monkeypatch.setattr(es_service, "PowerGetActiveScheme", fake_get_scheme)
    monkeypatch.setattr(es_service, "LocalFree", fake_local_free)

    with pytest.raises(OSError, match="null scheme"):
        EnergySaver._threshold()
    assert freed == 0


# ---------------------------------------------------------------------------
# DBE-008: Battery.qml guards chart onTime division-by-zero and Screen access
# ---------------------------------------------------------------------------


def test_dbe_008_battery_qml_chart_handles_future_stamps_without_nan_or_warnings(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.qml_types import register_qml_types

    future_ms = int((time.time() + 3600) * 1000)
    monkeypatch.setattr(history.BatteryHistory, "_cached_levels", {})
    monkeypatch.setattr(history.BatteryHistory, "_cached_apps", {})
    monkeypatch.setattr(history.BatteryHistory, "_latest_seq", {})
    monkeypatch.setattr(
        history,
        "read_levels",
        lambda _hours: [{"stamp": future_ms, "percent": 75, "pluggedIn": False, "state": "active"}],
    )
    monkeypatch.setattr(history, "read_apps", lambda _hours, _inc: [])

    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    warnings: list[str] = []

    def collect(errors: list[QQmlError]) -> None:
        warnings.extend(error.toString() for error in errors)

    engine.warnings.connect(collect)
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(BUILTIN_WIDGETS_DIR / "Battery" / "Battery.qml")))
    item = create_with_bar(component)
    assert isinstance(item, QQuickItem), [error.toString() for error in component.errors()]
    wait(10)

    popup = item.findChild(QObject, "popup")
    assert popup is not None
    assert math.isfinite(float(popup.property("height")))

    # Verify history chart clamps future stamps and never divides by zero
    chart_on_time_text = (BUILTIN_WIDGETS_DIR / "Battery" / "Battery.qml").read_text(encoding="utf-8")
    assert "battery.Screen?.desktopAvailableHeight" in chart_on_time_text
    assert "Math.max(1, last.before + last.to - last.from)" in chart_on_time_text
    assert "Math.min(end, level.stamp)" in chart_on_time_text

    # Open the popup so the Loader activates historyPart and evaluates chart bindings
    popup.setProperty("visible", True)
    wait(150)
    assert not any("NaN" in w or "Infinity" in w or "TypeError" in w for w in warnings), warnings
    popup.setProperty("visible", False)
    item.deleteLater()
    wait(10)


# ---------------------------------------------------------------------------
# Fresh-Eyes Review 1 regression tests (F-02, F-03, F-15)
# ---------------------------------------------------------------------------


def test_f02_older_successful_read_is_cached_when_newer_read_fails(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(history.BatteryHistory, "_cached_levels", {})
    monkeypatch.setattr(history.BatteryHistory, "_cached_apps", {})
    monkeypatch.setattr(history.BatteryHistory, "_latest_seq", {})
    monkeypatch.setattr(history.BatteryHistory, "_cached_seq", {})

    seq1_started = threading.Event()
    seq2_failed = threading.Event()
    calls = {"levels": 0}

    def fake_read_levels(hours: int) -> list[dict[str, Any]]:
        calls["levels"] += 1
        if calls["levels"] == 1:
            seq1_started.set()
            seq2_failed.wait(5)
            return [{"percent": 42, "hours": hours}]
        raise OSError("transient failure")

    monkeypatch.setattr(history, "read_levels", fake_read_levels)
    monkeypatch.setattr(history, "read_apps", lambda _h, _i: [])

    first = history.BatteryHistory()
    wait(10)
    assert seq1_started.wait(5)
    sip.delete(first)

    # Second request (seq=2) runs and fails without populating the cache.
    second = history.BatteryHistory()
    _until(lambda: not second.property("loading"))
    assert second.property("error") == "Could not read the battery history."
    assert history.BatteryHistory._cached_levels == {}
    seq2_failed.set()

    # Now seq=1 succeeds; since nothing newer was cached, it must be stored in cache.
    _until(lambda: history.BatteryHistory._cached_levels.get((24,)) == [{"percent": 42, "hours": 24}])
    sip.delete(second)


def test_f03_disk_worker_stop_clears_instance_before_stop_event_and_join(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(DiskWorker, "_instance", None)
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)

    w = DiskWorker.get_instance(5000)
    events: list[tuple[str, bool]] = []
    real_set = w._stop_event.set

    def spy_set() -> None:
        events.append(("set", DiskWorker._instance is None))
        real_set()

    def spy_join(timeout: float | None = None) -> None:
        events.append(("join", DiskWorker._instance is None))

    monkeypatch.setattr(w._stop_event, "set", spy_set)
    monkeypatch.setattr(w, "_thread", SimpleNamespace(ident=12345, join=spy_join))

    w.stop()
    assert events == [("set", True), ("join", True)]


def test_f15_disk_worker_stop_skips_join_on_unstarted_thread(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(DiskWorker, "_instance", None)
    w = DiskWorker(5000)
    assert w._thread.ident is None
    w.stop()
    assert w._stop_event.is_set()
