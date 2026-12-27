# pyright: reportMissingParameterType=false, reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false, reportUnknownMemberType=false, reportUnknownParameterType=false, reportUnknownVariableType=false

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, QObject, QRect
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlEngine

from core.bar import manager as manager_mod
from core.bar import maximized as maximized_mod
from core.bar import window as window_mod
from core.bar.geometry import bar_geometry, bar_length
from core.bar.manager import MONITOR_CHECK_DELAY_MS, BarManager
from core.bar.maximized import MaximizedWindows
from core.bar.window import BarWindow
from core.qml_types import register_qml_types
from core.utils.win32 import utils as win32_utils
from core.utils.win32.constants import MONITOR_DEFAULTTONEAREST
from core.validation.bar import BarConfig
from core.validation.config import YasbConfig
from settings import QML_IMPORT_PATH
from tests.support.qt import wait

LAPTOP = r"\\?\DISPLAY#BOE0B69#5&1&0&UID4357"
EXTERNAL = r"\\?\DISPLAY#AUSAA46#5&1&0&UID4352"
DUP_ID = r"\\?\DISPLAY#PNP09FF#5&0&0&UID0"


def _make_manager(
    qapp: QGuiApplication,
    monkeypatch: pytest.MonkeyPatch,
    initial_monitors: dict[str, str],
) -> tuple[BarManager, QQmlEngine, dict[str, str]]:
    current = dict(initial_monitors)
    monkeypatch.setattr(manager_mod, "display_monitors", lambda: dict(current))
    monkeypatch.setattr(manager_mod, "WidgetHotkeys", lambda *_a, **_k: MagicMock())
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    mgr = BarManager(YasbConfig.model_validate({"bars": {}}), engine)
    return mgr, engine, current


# ---------------------------------------------------------------------------
# T03-1: Duplicate DeviceID handling in BarManager._moved_monitors()
# ---------------------------------------------------------------------------


def test_moved_monitors_duplicate_device_id_unchanged_and_disconnect():
    dup_both = {r"\\.\DISPLAY1": DUP_ID, r"\\.\DISPLAY2": DUP_ID}
    dup_one = {r"\\.\DISPLAY1": DUP_ID}
    dup_moved = {r"\\.\DISPLAY1": DUP_ID, r"\\.\DISPLAY3": DUP_ID}

    assert BarManager._moved_monitors(dup_both, dict(dup_both)) == set()
    assert BarManager._moved_monitors(dup_both, dup_one) == set()
    assert BarManager._moved_monitors(dup_one, dup_both) == set()
    assert BarManager._moved_monitors(dup_both, dup_moved) == {DUP_ID}
    assert BarManager._moved_monitors({r"\\.\DISPLAY1": LAPTOP}, {r"\\.\DISPLAY2": LAPTOP}) == {LAPTOP}
    assert BarManager._moved_monitors(
        {r"\\.\DISPLAY1": LAPTOP, r"\\.\DISPLAY2": EXTERNAL},
        {r"\\.\DISPLAY1": EXTERNAL, r"\\.\DISPLAY2": LAPTOP},
    ) == {LAPTOP, EXTERNAL}


def test_check_monitors_duplicate_device_id_never_triggers_spurious_reload(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    reloads: list[str] = []
    monkeypatch.setattr(manager_mod, "reload_application", lambda msg, **_k: reloads.append(msg) or True)
    mgr, engine, current = _make_manager(qapp, monkeypatch, {r"\\.\DISPLAY1": DUP_ID, r"\\.\DISPLAY2": DUP_ID})
    try:
        mgr._check_monitors()
        assert reloads == []
        # Disconnecting one duplicated display must not look like a move
        del current[r"\\.\DISPLAY2"]
        mgr._check_monitors()
        assert reloads == []
    finally:
        mgr.shutdown()
        sip.delete(engine)


# ---------------------------------------------------------------------------
# T03-2: Refresh _monitors baseline after DPMS wake-empty startup
# ---------------------------------------------------------------------------


def test_check_monitors_refreshes_baseline_after_dpms_wake_empty(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    reloads: list[str] = []
    monkeypatch.setattr(manager_mod, "reload_application", lambda msg, **_k: reloads.append(msg) or True)
    mgr, engine, current = _make_manager(qapp, monkeypatch, {})
    try:
        assert mgr._monitors == {}
        # Monitors wake up from DPMS
        current.update({r"\\.\DISPLAY1": LAPTOP, r"\\.\DISPLAY2": EXTERNAL})
        mgr._check_monitors()
        assert reloads == []
        assert mgr._monitors == {r"\\.\DISPLAY1": LAPTOP, r"\\.\DISPLAY2": EXTERNAL}

        # Transient sleep of one display must not forget its baseline mapping
        del current[r"\\.\DISPLAY2"]
        mgr._check_monitors()
        assert reloads == []
        assert mgr._monitors == {r"\\.\DISPLAY1": LAPTOP, r"\\.\DISPLAY2": EXTERNAL}

        # Subsequent swap is now detected cleanly
        current[r"\\.\DISPLAY1"] = EXTERNAL
        current[r"\\.\DISPLAY2"] = LAPTOP
        mgr._check_monitors()
        assert len(reloads) == 1
    finally:
        mgr.shutdown()
        sip.delete(engine)


def test_initialize_bars_refreshes_monitors_baseline(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(manager_mod.widget_files, "report_undefined_widgets", lambda *_a, **_k: None)
    monkeypatch.setattr(manager_mod.widget_files, "report_outdated_widgets", lambda *_a, **_k: None)
    reloads: list[str] = []
    monkeypatch.setattr(manager_mod, "reload_application", lambda msg, **_k: reloads.append(msg) or True)
    mgr, engine, current = _make_manager(qapp, monkeypatch, {})
    try:
        assert mgr._monitors == {}
        current.update({r"\\.\DISPLAY1": LAPTOP, r"\\.\DISPLAY2": EXTERNAL})
        mgr.initialize_bars()
        assert mgr._monitors == {r"\\.\DISPLAY1": LAPTOP, r"\\.\DISPLAY2": EXTERNAL}

        current[r"\\.\DISPLAY1"], current[r"\\.\DISPLAY2"] = EXTERNAL, LAPTOP
        mgr._check_monitors()
        assert len(reloads) == 1
    finally:
        mgr.shutdown()
        sip.delete(engine)


# ---------------------------------------------------------------------------
# T03-3: Reconnect reload signals when reload_application fails or aborts
# ---------------------------------------------------------------------------


def test_reload_signals_reconnect_when_reload_returns_false(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch):
    calls: list[str] = []

    def failing_reload(msg: str, on_abort: Callable[[], None] | None = None) -> bool:
        calls.append(msg)
        return False

    monkeypatch.setattr(manager_mod, "reload_application", failing_reload)
    mgr, engine, current = _make_manager(qapp, monkeypatch, {r"\\.\DISPLAY1": LAPTOP, r"\\.\DISPLAY2": EXTERNAL})
    try:
        screen = qapp.primaryScreen()
        assert screen is not None
        qapp.screenAdded.emit(screen)
        assert len(calls) == 1
        assert mgr._reload_signals_connected

        # Surviving manager must still react to a subsequent screenAdded and monitor swap
        qapp.screenAdded.emit(screen)
        assert len(calls) == 2

        current[r"\\.\DISPLAY1"], current[r"\\.\DISPLAY2"] = EXTERNAL, LAPTOP
        screen.geometryChanged.emit(screen.geometry())
        wait(MONITOR_CHECK_DELAY_MS + 150)
        assert len(calls) == 3
        assert mgr._reload_signals_connected
    finally:
        mgr.shutdown()
        sip.delete(engine)


def test_reload_signals_reconnect_on_async_abort_callback_unless_shutting_down(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    callbacks: list[Callable[[], None]] = []
    calls: list[str] = []

    def deferring_reload(msg: str, on_abort: Callable[[], None] | None = None) -> bool:
        calls.append(msg)
        if on_abort is not None:
            callbacks.append(on_abort)
        return True

    monkeypatch.setattr(manager_mod, "reload_application", deferring_reload)
    mgr, engine, _current = _make_manager(qapp, monkeypatch, {r"\\.\DISPLAY1": LAPTOP})
    try:
        screen = qapp.primaryScreen()
        assert screen is not None
        qapp.screenAdded.emit(screen)
        assert len(calls) == 1
        assert len(callbacks) == 1
        assert not mgr._reload_signals_connected

        # While reload is in flight, additional screen signals stay deduplicated
        qapp.screenAdded.emit(screen)
        assert len(calls) == 1

        # Timeout abort invokes on_abort(), reconnecting signals
        callbacks[-1]()
        assert mgr._reload_signals_connected
        qapp.screenAdded.emit(screen)
        assert len(calls) == 2

        # If shutdown runs before on_abort fires, signals stay disconnected
        mgr.shutdown()
        callbacks[-1]()
        assert not mgr._reload_signals_connected
        qapp.screenAdded.emit(screen)
        assert len(calls) == 2
    finally:
        mgr.shutdown()
        sip.delete(engine)


# ---------------------------------------------------------------------------
# T03-4: MaximizedWindows._poll() discovers unfocused and post-cloak windows
# ---------------------------------------------------------------------------


def test_maximized_poll_discovers_unfocused_and_post_cloak_uncloaked_windows(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    focused, background = 101, 202
    zoomed: set[int] = set()
    cloaked: set[int] = set()
    monitors = {focused: 7, background: 8}

    monkeypatch.setattr(maximized_mod, "IsZoomed", lambda hwnd: hwnd in zoomed)
    monkeypatch.setattr(maximized_mod, "_counts", lambda hwnd: hwnd in zoomed and hwnd not in cloaked)
    monkeypatch.setattr(maximized_mod, "enum_windows", lambda: [focused, background])
    monkeypatch.setattr(maximized_mod, "GetForegroundWindow", lambda: focused)
    monkeypatch.setattr(maximized_mod, "MonitorFromWindow", lambda hwnd, _flags=0: monitors.get(hwnd, 0))

    tracker = MaximizedWindows()
    follower = QObject()
    changes: list[None] = []
    tracker.changed.connect(lambda: changes.append(None))
    tracker.follow(follower)
    try:
        # 1. Background window maximizes without stealing focus
        zoomed.add(background)
        tracker._poll()
        assert tracker.maximized_on(8)
        assert len(changes) == 1

        # 2. Tracked window is transiently cloaked during a poll tick, then uncloaked without focus change
        cloaked.add(background)
        tracker._poll()
        assert not tracker.maximized_on(8)
        assert len(changes) == 2

        cloaked.discard(background)
        tracker._poll()
        assert tracker.maximized_on(8)
        assert len(changes) == 3
    finally:
        tracker.unfollow(follower)


# ---------------------------------------------------------------------------
# T03-5: MaximizedWindows follow rollback / destroyed cleanup & BarWindow init
# ---------------------------------------------------------------------------


def test_maximized_follow_rolls_back_on_start_failure_and_unfollows_on_destroyed(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
):
    tracker = MaximizedWindows()

    def broken_start() -> None:
        raise RuntimeError("shell hook failed")

    monkeypatch.setattr(tracker, "_start", broken_start)
    follower = QObject()
    with pytest.raises(RuntimeError, match="shell hook failed"):
        tracker.follow(follower)
    assert follower not in tracker._followers
    assert not tracker._timer.isActive()

    # Normal follow then Qt destruction of follower cleans up automatically
    monkeypatch.undo()
    monkeypatch.setattr(maximized_mod, "enum_windows", lambda: [])
    monkeypatch.setattr(maximized_mod, "GetForegroundWindow", lambda: 0)
    tracker2 = MaximizedWindows()
    ephemeral = QObject()
    tracker2.follow(ephemeral)
    assert ephemeral in tracker2._followers
    assert tracker2._timer.isActive()
    sip.delete(ephemeral)
    assert len(tracker2._followers) == 0
    assert not tracker2._timer.isActive()


def test_bar_window_init_failure_leaks_no_maximized_follower_or_timer(
    qapp: QGuiApplication, fake_app_bar: None, monkeypatch: pytest.MonkeyPatch
):
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    tracker = MaximizedWindows.instance()
    before_followers = set(tracker._followers)

    def fail_app_bar(self: BarWindow) -> None:
        raise RuntimeError("boom during init")

    monkeypatch.setattr(BarWindow, "update_app_bar", fail_app_bar)
    screen = QGuiApplication.primaryScreen()
    assert screen is not None
    try:
        with pytest.raises(RuntimeError, match="boom during init"):
            BarWindow(
                engine,
                "broken-bar",
                screen,
                BarConfig.model_validate({"thickness": 30, "auto_hide": "maximized", "reserve_space": False}),
            )
        assert set(tracker._followers) == before_followers
        if not before_followers:
            assert not tracker._timer.isActive()
    finally:
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        sip.delete(engine)


# ---------------------------------------------------------------------------
# T03-6: Stale HMONITOR wake refresh & falsy 0/None sentinel rejection
# ---------------------------------------------------------------------------


def test_maximized_on_rejects_falsy_zero_and_none_handles(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(maximized_mod, "IsZoomed", lambda _hwnd: True)
    monkeypatch.setattr(maximized_mod, "_counts", lambda _hwnd: True)
    monkeypatch.setattr(maximized_mod, "enum_windows", lambda: [111, 222])
    monkeypatch.setattr(maximized_mod, "GetForegroundWindow", lambda: 111)
    monkeypatch.setattr(maximized_mod, "MonitorFromWindow", lambda hwnd, _flags=0: 0 if hwnd == 111 else None)

    tracker = MaximizedWindows()
    follower = QObject()
    tracker.follow(follower)
    try:
        assert tracker._windows == {}
        assert not tracker.maximized_on(0)
        assert not tracker.maximized_on(None)
    finally:
        tracker.unfollow(follower)


def test_screen_changed_refreshes_stale_hmonitor_without_dropping_maximized(
    qapp: QGuiApplication, fake_app_bar: None, monkeypatch: pytest.MonkeyPatch
):
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    current_hmon = {"value": 100}
    app_hwnd = 555

    monkeypatch.setattr(maximized_mod, "IsZoomed", lambda hwnd: hwnd == app_hwnd)
    monkeypatch.setattr(maximized_mod, "_counts", lambda hwnd: hwnd == app_hwnd)
    monkeypatch.setattr(maximized_mod, "enum_windows", lambda: [app_hwnd])
    monkeypatch.setattr(maximized_mod, "GetForegroundWindow", lambda: app_hwnd)
    monkeypatch.setattr(maximized_mod, "MonitorFromWindow", lambda _hwnd, _flags=0: current_hmon["value"])
    monkeypatch.setattr(window_mod, "MonitorFromWindow", lambda _hwnd, _flags=0: current_hmon["value"])

    screen = QGuiApplication.primaryScreen()
    assert screen is not None
    bar = BarWindow(
        engine,
        "max-bar",
        screen,
        BarConfig.model_validate({"thickness": 30, "auto_hide": "maximized", "reserve_space": False}),
    )
    disable_calls: list[None] = []
    orig_disable = bar.disable_autohide
    monkeypatch.setattr(bar, "disable_autohide", lambda: (disable_calls.append(None), orig_disable())[1])
    try:
        assert bar.has_maximized_window is True
        assert bar.autohide_enabled is True

        # Display wake reassigns HMONITOR from 100 -> 200 before the 500ms poll runs
        current_hmon["value"] = 200
        bar._on_screen_changed()

        assert bar.has_maximized_window is True
        assert bar.autohide_enabled is True
        assert disable_calls == []
    finally:
        bar.close()
        bar.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        sip.delete(engine)


# ---------------------------------------------------------------------------
# T03-7: Collapsed screen geometry, overhang/mask & MonitorFromRect semantics
# ---------------------------------------------------------------------------


def test_aligned_and_bar_geometry_collapsed_screen_never_shifts_off_screen():
    collapsed = QRect(1920, 100, 0, 0)
    margin = {"top": 4, "left": 8, "bottom": 4, "right": 8}

    for align in ("left", "center", "right"):
        cfg = BarConfig.model_validate({"edge": "top", "align": align, "margin": margin, "thickness": 30})
        length = bar_length(cfg, collapsed, 0)
        assert length == 0
        rect = bar_geometry(cfg, collapsed, length)
        assert rect.x() >= collapsed.x()

    for align in ("top", "center", "bottom"):
        cfg = BarConfig.model_validate({"edge": "left", "align": align, "margin": margin, "thickness": 30})
        length = bar_length(cfg, collapsed, 0)
        assert length == 0
        rect = bar_geometry(cfg, collapsed, length)
        assert rect.y() >= collapsed.y()

    # Oversized margins on a non-empty screen must also never shift left of screen.x()
    normal = QRect(1920, 0, 1920, 1080)
    huge_margin = {"top": 0, "left": 1000, "bottom": 0, "right": 1000}
    cfg = BarConfig.model_validate({"edge": "top", "align": "left", "margin": huge_margin, "thickness": 30})
    length = bar_length(cfg, normal, 0)
    assert length == 0
    assert bar_geometry(cfg, normal, length).x() >= normal.x()


def test_edge_overhang_and_mask_safe_on_collapsed_screen(qapp: QGuiApplication, fake_app_bar: None, tmp_path: Path):
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    layout = tmp_path / "island.qml"
    layout.write_text("import Yasb.Bar\n\nIslandBar {\n    edgeRadius: 14\n}\n", encoding="utf-8")
    screen = QGuiApplication.primaryScreen()
    assert screen is not None
    bar = BarWindow(
        engine,
        "island-bar",
        screen,
        BarConfig.model_validate({"thickness": 30, "layout": str(layout)}),
    )
    try:
        assert bar._edge_overhang(QRect(0, 0, 0, 30), QRect(0, 0, 0, 0)) == 0
        assert bar._edge_overhang(QRect(0, 0, 0, 30), QRect(0, 0, 1920, 1080)) == 0
        bar.overhang = 14
        bar.resize(0, 0)
        bar._update_mask()
        assert bar.mask().isEmpty()
    finally:
        bar.close()
        bar.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        sip.delete(engine)


def test_screen_monitor_and_find_focused_screen_use_exclusive_physical_rect(monkeypatch: pytest.MonkeyPatch):
    captured: list[tuple[tuple[int, int, int, int], int]] = []

    def fake_monitor_from_rect(rect: tuple[int, int, int, int], flags: int = 0) -> int:
        captured.append((rect, flags))
        return 42 if rect[0] == 1920 else 99

    fake_screens = [
        SimpleNamespace(
            name=lambda: "DP-1",
            geometry=lambda: QRect(1920, 0, 1, 1),
            devicePixelRatio=lambda: 2.0,
        ),
        SimpleNamespace(
            name=lambda: "DP-2",
            geometry=lambda: QRect(0, 0, 0, 0),
            devicePixelRatio=lambda: 1.0,
        ),
    ]
    monkeypatch.setattr(win32_utils.QGuiApplication, "screens", lambda: fake_screens)
    monkeypatch.setattr(win32_utils.QGuiApplication, "primaryScreen", lambda: fake_screens[0])
    monkeypatch.setattr(win32_utils, "MonitorFromRect", fake_monitor_from_rect)
    monkeypatch.setattr(win32_utils, "GetForegroundWindow", lambda: 777)
    monkeypatch.setattr(win32_utils, "MonitorFromWindow", lambda _hwnd, _flags=0: 42)
    monkeypatch.setattr(win32_utils, "_monitor_device", lambda mon: r"\\.\DISPLAY2" if mon == 42 else None)

    assert win32_utils.screen_monitor("DP-1") == 42
    assert captured[-1] == ((1920, 0, 1922, 2), MONITOR_DEFAULTTONEAREST)

    # Collapsed 0x0 screen still constructs a valid non-empty exclusive rect and None devices don't collide
    assert win32_utils.screen_monitor("DP-2") == 99
    assert captured[-1] == ((0, 0, 1, 1), MONITOR_DEFAULTTONEAREST)

    assert win32_utils.find_focused_screen(follow_mouse=False, follow_window=True) == "DP-1"
