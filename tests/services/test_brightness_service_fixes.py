# pyright: reportPrivateUsage=false

import ctypes
import threading
import time
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QGuiApplication

from core.services.brightness import service as brightness_service_module
from core.services.brightness.service import BrightnessService, _MonitorInfo
from core.utils.win32.constants import PBT_POWERSETTINGCHANGE, WM_POWERBROADCAST
from core.utils.win32.structs import POWERBROADCAST_SETTING


def _make_policy_payload(value: int) -> ctypes.Array[ctypes.c_char]:
    buf = ctypes.create_string_buffer(POWERBROADCAST_SETTING.Data.offset + 4)
    setting = POWERBROADCAST_SETTING.from_buffer(buf)
    setting.DataLength = 4
    buf[POWERBROADCAST_SETTING.Data.offset : POWERBROADCAST_SETTING.Data.offset + 4] = int(value).to_bytes(4, "little")
    return buf


def _make_service(qapp: QGuiApplication) -> tuple[BrightnessService, list[tuple[int, object]]]:
    svc = BrightnessService()
    svc._running = True
    events: list[tuple[int, object]] = []

    def on_changed(hmon: int, val: object) -> None:
        events.append((hmon, val))

    svc.brightness_changed.connect(on_changed, Qt.ConnectionType.DirectConnection)
    return svc, events


def _wait_writer_idle(svc: BrightnessService, timeout: float = 2.0) -> None:
    waiter = threading.Event()
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with svc._lock:
            if not svc._writing and not svc._in_flight_writes:
                return
        waiter.wait(0.005)
    raise AssertionError("Timed out waiting for BrightnessService writer to become idle")


def test_bright1_ddc_detect_does_not_overwrite_concurrent_set_brightness_after_write_completes(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BRIGHT-1: stale DDC detect read racing with set_brightness must not clobber brightness even after write completes."""
    svc, events = _make_service(qapp)
    hmon = 101
    mon = _MonitorInfo(hmon)
    mon.device = r"\\.\DISPLAY1"
    svc._monitors[hmon] = mon

    def fake_query(_dev: str) -> SimpleNamespace:
        return SimpleNamespace(monitor_name="ExtMon", connection_type="DP", is_internal=False)

    monkeypatch.setattr(brightness_service_module, "query_display", fake_query)

    detect_read_entered = threading.Event()
    release_detect_read = threading.Event()
    vcp_calls = 0

    def fake_vcp_read(h: int, code: int) -> int | None:
        nonlocal vcp_calls
        if code == brightness_service_module.VCP_BRIGHTNESS:
            vcp_calls += 1
            if vcp_calls == 1:
                return 20  # _test_ddc probe
            detect_read_entered.set()
            assert release_detect_read.wait(2.0)
            return 20  # stale pre-write hardware read
        return None

    applied: list[tuple[int, int]] = []

    def fake_apply(h: int, v: int) -> bool:
        applied.append((h, v))
        return True

    monkeypatch.setattr(svc, "_vcp_read", fake_vcp_read)
    monkeypatch.setattr(svc, "_apply_brightness", fake_apply)

    detect_thread = threading.Thread(target=svc._detect_capabilities_parallel, daemon=True)
    detect_thread.start()
    assert detect_read_entered.wait(2.0)

    # User sets brightness while detection's VCP brightness read is in flight,
    # and the write finishes completely before detection tries to commit.
    svc.set_brightness(hmon, 80)
    _wait_writer_idle(svc)
    assert applied == [(hmon, 80)]
    assert hmon not in svc._want_brightness
    assert hmon not in svc._in_flight_writes

    release_detect_read.set()
    detect_thread.join(timeout=2.0)
    assert not detect_thread.is_alive()

    assert svc.get_brightness(hmon) == 80
    assert events == [(hmon, 80)]


def test_bright1_set_brightness_before_ddc_detect_finishes_is_preserved_and_applied(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BRIGHT-1: set_brightness called before DDC detection completes is preserved and applied once tested."""
    svc, events = _make_service(qapp)
    hmon = 102
    mon = _MonitorInfo(hmon)
    mon.device = r"\\.\DISPLAY1"
    svc._monitors[hmon] = mon

    def fake_query(_dev: str) -> SimpleNamespace:
        return SimpleNamespace(monitor_name="ExtMon", connection_type="HDMI", is_internal=False)

    monkeypatch.setattr(brightness_service_module, "query_display", fake_query)

    applied: list[tuple[int, int]] = []
    applied_event = threading.Event()

    def fake_apply(h: int, v: int) -> bool:
        applied.append((h, v))
        applied_event.set()
        return True

    def fake_vcp_read(_h: int, code: int) -> int | None:
        return 25 if code == brightness_service_module.VCP_BRIGHTNESS else None

    monkeypatch.setattr(svc, "_vcp_read", fake_vcp_read)
    monkeypatch.setattr(svc, "_apply_brightness", fake_apply)

    svc.set_brightness(hmon, 75)
    assert svc.get_brightness(hmon) == 75
    assert events == [(hmon, 75)]

    svc._detect_capabilities_parallel()
    assert applied_event.wait(2.0)
    _wait_writer_idle(svc)

    assert applied == [(hmon, 75)]
    assert svc.get_brightness(hmon) == 75
    assert events == [(hmon, 75)]


def test_bright1_set_brightness_before_scheme_detect_finishes_is_preserved_and_applied(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BRIGHT-1: set_brightness called before scheme detection completes is preserved and applied once tested."""
    svc, events = _make_service(qapp)
    hmon = 104
    mon = _MonitorInfo(hmon)
    mon.device = r"\\.\DISPLAY1"
    svc._monitors[hmon] = mon

    def fake_query(_dev: str) -> SimpleNamespace:
        return SimpleNamespace(monitor_name="Built-in display", connection_type="INTERNAL", is_internal=True)

    def fake_test_ddc(_h: int) -> bool:
        return False

    def fake_get_scheme() -> int | None:
        return 30

    applied: list[tuple[int, int]] = []
    applied_event = threading.Event()

    def fake_apply(h: int, v: int) -> bool:
        applied.append((h, v))
        applied_event.set()
        return True

    monkeypatch.setattr(brightness_service_module, "query_display", fake_query)
    monkeypatch.setattr(svc, "_test_ddc", fake_test_ddc)
    monkeypatch.setattr(brightness_service_module, "get_scheme_brightness", fake_get_scheme)
    monkeypatch.setattr(svc, "_apply_brightness", fake_apply)

    svc.set_brightness(hmon, 82)
    assert svc.get_brightness(hmon) == 82
    assert events == [(hmon, 82)]

    svc._detect_capabilities_parallel()
    assert applied_event.wait(2.0)
    _wait_writer_idle(svc)

    assert applied == [(hmon, 82)]
    assert svc.get_brightness(hmon) == 82
    assert events == [(hmon, 82)]


def test_bright1_scheme_detect_does_not_overwrite_concurrent_set_brightness(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BRIGHT-1: stale scheme detect read racing with set_brightness must not clobber brightness."""
    svc, events = _make_service(qapp)
    hmon = 103
    mon = _MonitorInfo(hmon)
    mon.device = r"\\.\DISPLAY1"
    svc._monitors[hmon] = mon

    def fake_query(_dev: str) -> SimpleNamespace:
        return SimpleNamespace(monitor_name="Built-in display", connection_type="INTERNAL", is_internal=True)

    def fake_test_ddc(_h: int) -> bool:
        return False

    monkeypatch.setattr(brightness_service_module, "query_display", fake_query)
    monkeypatch.setattr(svc, "_test_ddc", fake_test_ddc)

    detect_read_entered = threading.Event()
    release_detect_read = threading.Event()
    scheme_calls = 0

    def fake_get_scheme() -> int | None:
        nonlocal scheme_calls
        scheme_calls += 1
        if scheme_calls == 1:
            return 30  # _claim_scheme_owner probe
        detect_read_entered.set()
        assert release_detect_read.wait(2.0)
        return 30  # stale pre-write read

    applied: list[tuple[int, int]] = []

    def fake_apply(h: int, v: int) -> bool:
        applied.append((h, v))
        return True

    monkeypatch.setattr(brightness_service_module, "get_scheme_brightness", fake_get_scheme)
    monkeypatch.setattr(svc, "_apply_brightness", fake_apply)

    detect_thread = threading.Thread(target=svc._detect_capabilities_parallel, daemon=True)
    detect_thread.start()
    assert detect_read_entered.wait(2.0)

    svc.set_brightness(hmon, 85)
    _wait_writer_idle(svc)
    assert applied == [(hmon, 85)]

    release_detect_read.set()
    detect_thread.join(timeout=2.0)
    assert not detect_thread.is_alive()

    assert svc.get_brightness(hmon) == 85
    assert events == [(hmon, 85)]


def test_bright2_refresh_does_not_overwrite_while_apply_brightness_is_in_flight(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BRIGHT-2: _refresh_monitor racing while _apply_brightness is in flight (after popping _want_brightness)."""
    svc, events = _make_service(qapp)
    hmon = 201
    mon = _MonitorInfo(hmon)
    mon.tested = True
    mon.supports_ddc = True
    mon.brightness = 40
    mon.reported = True
    svc._monitors[hmon] = mon

    apply_entered = threading.Event()
    release_apply = threading.Event()
    read_called = False

    def fake_apply(h: int, v: int) -> bool:
        assert h == hmon and v == 90
        apply_entered.set()
        assert release_apply.wait(2.0)
        return True

    def fake_read(_h: int) -> int | None:
        nonlocal read_called
        read_called = True
        return 40

    monkeypatch.setattr(svc, "_apply_brightness", fake_apply)
    monkeypatch.setattr(svc, "_read_brightness", fake_read)

    svc.set_brightness(hmon, 90)
    assert apply_entered.wait(2.0)

    # _drain_writes has popped _want_brightness; only _in_flight_writes protects the monitor now.
    with svc._lock:
        assert hmon not in svc._want_brightness
        assert hmon in svc._in_flight_writes

    svc._refresh_monitor(hmon)
    assert not read_called
    assert svc.get_brightness(hmon) == 90
    assert events == [(hmon, 90)]

    release_apply.set()
    _wait_writer_idle(svc)
    assert hmon not in svc._in_flight_writes


def test_bright2_refresh_started_before_write_dropped_by_write_gen_after_write_completes(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BRIGHT-2: _refresh_monitor that began reading before set_brightness must not commit stale value after write finishes."""
    svc, events = _make_service(qapp)
    hmon = 202
    mon = _MonitorInfo(hmon)
    mon.tested = True
    mon.supports_ddc = True
    mon.brightness = 40
    mon.reported = True
    svc._monitors[hmon] = mon

    read_entered = threading.Event()
    release_read = threading.Event()

    def fake_read(_h: int) -> int | None:
        read_entered.set()
        assert release_read.wait(2.0)
        return 40  # stale pre-write value

    applied: list[tuple[int, int]] = []

    def fake_apply(h: int, v: int) -> bool:
        applied.append((h, v))
        return True

    monkeypatch.setattr(svc, "_read_brightness", fake_read)
    monkeypatch.setattr(svc, "_apply_brightness", fake_apply)

    refresh_thread = threading.Thread(target=svc._refresh_monitor, args=(hmon,), daemon=True)
    refresh_thread.start()
    assert read_entered.wait(2.0)

    svc.set_brightness(hmon, 90)
    _wait_writer_idle(svc)
    assert applied == [(hmon, 90)]
    assert hmon not in svc._want_brightness
    assert hmon not in svc._in_flight_writes

    release_read.set()
    refresh_thread.join(timeout=2.0)
    assert not refresh_thread.is_alive()

    assert svc.get_brightness(hmon) == 90
    assert events == [(hmon, 90)]


def test_bright2_policy_wnd_proc_does_not_overwrite_while_apply_brightness_is_in_flight(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BRIGHT-2: _policy_wnd_proc racing while _apply_brightness is in flight must not clobber brightness."""
    svc, events = _make_service(qapp)
    hmon = 203
    mon = _MonitorInfo(hmon)
    mon.tested = True
    mon.supports_scheme = True
    mon.is_internal = True
    mon.brightness = 35
    mon.reported = True
    svc._monitors[hmon] = mon
    svc._scheme_owner = hmon
    svc._ignore_policy_until = 0.0

    apply_entered = threading.Event()
    release_apply = threading.Event()

    def fake_apply(h: int, v: int) -> bool:
        assert h == hmon and v == 70
        # Intentionally do NOT touch _ignore_policy_until so _in_flight_writes is tested directly.
        apply_entered.set()
        assert release_apply.wait(2.0)
        return True

    monkeypatch.setattr(svc, "_apply_brightness", fake_apply)

    svc.set_brightness(hmon, 70)
    assert apply_entered.wait(2.0)

    with svc._lock:
        assert hmon not in svc._want_brightness
        assert hmon in svc._in_flight_writes

    payload = _make_policy_payload(35)
    result = svc._policy_wnd_proc(0, WM_POWERBROADCAST, PBT_POWERSETTINGCHANGE, ctypes.addressof(payload))
    assert result == 1
    assert svc.get_brightness(hmon) == 70
    assert events == [(hmon, 70)]

    release_apply.set()
    _wait_writer_idle(svc)
    assert hmon not in svc._in_flight_writes


def test_bright2_scheme_apply_updates_policy_ignore_window_under_lock(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BRIGHT-2: real _apply_brightness sets _ignore_policy_until so stale policy events right after write are ignored."""
    svc, events = _make_service(qapp)
    hmon = 205
    mon = _MonitorInfo(hmon)
    mon.tested = True
    mon.supports_scheme = True
    mon.is_internal = True
    mon.brightness = 35
    mon.reported = True
    svc._monitors[hmon] = mon
    svc._scheme_owner = hmon
    svc._ignore_policy_until = 0.0

    applied: list[int] = []

    def fake_set_scheme(value: int) -> bool:
        applied.append(value)
        return True

    monkeypatch.setattr(brightness_service_module, "set_scheme_brightness", fake_set_scheme)

    svc.set_brightness(hmon, 72)
    _wait_writer_idle(svc)
    assert applied == [72]

    payload = _make_policy_payload(35)
    result = svc._policy_wnd_proc(0, WM_POWERBROADCAST, PBT_POWERSETTINGCHANGE, ctypes.addressof(payload))
    assert result == 1
    assert svc.get_brightness(hmon) == 72
    assert events == [(hmon, 72)]


def test_drain_writes_clears_in_flight_on_apply_exception(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If _apply_brightness raises, _in_flight_writes and _writing are still cleaned up."""
    svc, _events = _make_service(qapp)
    hmon = 204
    mon = _MonitorInfo(hmon)
    mon.tested = True
    mon.supports_ddc = True
    svc._monitors[hmon] = mon

    def failing_apply(_h: int, _v: int) -> bool:
        raise RuntimeError("boom")

    monkeypatch.setattr(svc, "_apply_brightness", failing_apply)

    with svc._lock:
        svc._want_brightness[hmon] = 50
        svc._writing = True

    with pytest.raises(RuntimeError, match="boom"):
        svc._drain_writes()

    with svc._lock:
        assert hmon not in svc._in_flight_writes
        assert not svc._writing


def test_normal_detect_refresh_and_policy_updates_work_when_no_write_active(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Normal DDC detect, scheme detect, refresh, and policy notifications still update and emit."""
    svc, events = _make_service(qapp)
    ddc_hmon = 301
    scheme_hmon = 302

    ddc_mon = _MonitorInfo(ddc_hmon)
    ddc_mon.device = r"\\.\DISPLAY1"
    scheme_mon = _MonitorInfo(scheme_hmon)
    scheme_mon.device = r"\\.\DISPLAY2"
    svc._monitors[ddc_hmon] = ddc_mon
    svc._monitors[scheme_hmon] = scheme_mon

    def fake_query(dev: str) -> SimpleNamespace:
        if dev == r"\\.\DISPLAY1":
            return SimpleNamespace(monitor_name="ExtMon", connection_type="DP", is_internal=False)
        return SimpleNamespace(monitor_name="Built-in display", connection_type="INTERNAL", is_internal=True)

    monkeypatch.setattr(brightness_service_module, "query_display", fake_query)

    ddc_hw = [45]
    scheme_hw = [55]

    def fake_vcp_read(h: int, code: int) -> int | None:
        if h == ddc_hmon and code == brightness_service_module.VCP_BRIGHTNESS:
            return ddc_hw[0]
        return None

    def fake_get_scheme() -> int | None:
        return scheme_hw[0]

    monkeypatch.setattr(svc, "_vcp_read", fake_vcp_read)
    monkeypatch.setattr(brightness_service_module, "get_scheme_brightness", fake_get_scheme)

    svc._detect_capabilities_parallel()
    assert svc.get_brightness(ddc_hmon) == 45
    assert svc.get_brightness(scheme_hmon) == 55
    assert (ddc_hmon, 45) in events
    assert (scheme_hmon, 55) in events

    events.clear()
    ddc_hw[0] = 65
    svc._refresh_monitor(ddc_hmon)
    assert svc.get_brightness(ddc_hmon) == 65
    assert events == [(ddc_hmon, 65)]

    events.clear()
    svc._ignore_policy_until = 0.0
    payload = _make_policy_payload(60)
    result = svc._policy_wnd_proc(0, WM_POWERBROADCAST, PBT_POWERSETTINGCHANGE, ctypes.addressof(payload))
    assert result == 1
    assert svc.get_brightness(scheme_hmon) == 60
    assert events == [(scheme_hmon, 60)]
