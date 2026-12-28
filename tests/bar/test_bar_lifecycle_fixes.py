# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

from collections.abc import Callable, Iterator
from typing import Any

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, QRect
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlEngine

from core.bar import appbar as appbar_mod
from core.bar.appbar import AppBarManager
from core.bar.window import BarWindow
from core.qml_types import register_qml_types
from core.services.systray import systray as systray_mod
from core.utils.win32.constants import HWND_BOTTOM
from core.validation.bar import BarConfig
from settings import QML_IMPORT_PATH
from tests.bar.conftest import FakeAppBar
from tests.support.qt import wait

type MakeBar = Callable[..., BarWindow]


@pytest.fixture
def make_bar(qapp: QGuiApplication, fake_app_bar: None) -> Iterator[MakeBar]:
    register_qml_types()
    engine = QQmlEngine()
    engine.addImportPath(QML_IMPORT_PATH)
    bars: list[BarWindow] = []

    def make(**config: Any) -> BarWindow:
        screen = QGuiApplication.primaryScreen()
        assert screen is not None
        bar = BarWindow(engine, "test-bar", screen, BarConfig.model_validate({"thickness": 30, **config}))
        bars.append(bar)
        return bar

    yield make
    for bar in bars:
        bar.close()
        bar.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    sip.delete(engine)


def test_disable_autohide_mid_hide_keeps_bar_visible(make_bar: MakeBar):
    bar = make_bar(auto_hide="always", reserve_space=False, animation={"type": "fade", "duration": 100})
    wait(150)
    assert bar.autohide_manager is not None
    bar.autohide_manager.hide_bar()
    wait(25)
    assert bar._animation.is_hiding()

    bar.disable_autohide()
    assert bar.autohide_manager is None
    wait(250)
    assert bar.isVisible()


def test_hover_zone_mid_hide_reopens_bar(make_bar: MakeBar):
    bar = make_bar(auto_hide="always", reserve_space=False, animation={"type": "fade", "duration": 100})
    wait(150)
    assert bar.autohide_manager is not None
    bar.autohide_manager.hide_bar()
    wait(25)
    zone = bar.autohide_manager._zone
    assert zone is not None
    assert zone.isVisible()

    QCoreApplication.sendEvent(zone, QEvent(QEvent.Type.Enter))
    assert bar._animation._pending == "show"
    assert not zone.isVisible()
    wait(250)
    assert bar.isVisible()
    assert not zone.isVisible()


def test_zone_hidden_after_bar_shown(make_bar: MakeBar):
    bar = make_bar(auto_hide="always", reserve_space=False, animation={"type": "fade", "duration": 50})
    wait(100)
    assert bar.autohide_manager is not None
    bar.autohide_manager.hide_bar()
    wait(120)
    assert not bar.isVisible()

    zone = bar.autohide_manager._zone
    assert zone is not None
    QCoreApplication.sendEvent(zone, QEvent(QEvent.Type.Enter))
    wait(120)
    assert bar.isVisible()
    assert not zone.isVisible()


def test_instant_show_arms_hide_timer(make_bar: MakeBar):
    # Use bottom edge so offscreen's fixed cursor (10, 10) does not synthesize an Enter on the bar
    bar = make_bar(edge="bottom", auto_hide="always", reserve_space=False, animation={"type": "none", "duration": 0})
    wait(40)
    assert bar.autohide_manager is not None
    bar.autohide_manager.hide_bar()
    assert not bar.isVisible()
    assert bar.autohide_manager._hide_timer is not None
    bar.autohide_manager._hide_timer.stop()

    zone = bar.autohide_manager._zone
    assert zone is not None
    QCoreApplication.sendEvent(zone, QEvent(QEvent.Type.Enter))
    wait(30)
    assert bar.isVisible()
    assert not zone.isVisible()
    assert bar.autohide_manager._hide_timer.isActive()


def test_screen_changed_while_cli_hidden_does_not_reserve_space(make_bar: MakeBar):
    bar = make_bar(reserve_space=True, animation={"type": "none"})
    spy = bar._app_bar
    assert isinstance(spy, FakeAppBar)
    bar.handle_cli("hide", "")
    calls_after_hide = list(spy.calls)
    assert calls_after_hide[-1] == "remove"

    bar._on_screen_changed()
    assert spy.calls == calls_after_hide


def test_screen_changed_after_close_does_not_register_appbar(make_bar: MakeBar):
    bar = make_bar(reserve_space=True, animation={"type": "none"})
    spy = bar._app_bar
    assert isinstance(spy, FakeAppBar)
    bar.close()
    calls_at_close = list(spy.calls)
    assert calls_at_close[-1] == "remove"

    bar.target_screen.geometryChanged.emit(bar.target_screen.geometry())
    wait(40)
    assert spy.calls == calls_at_close


def test_cleanup_on_autohide_bar_does_not_flash_appbar(make_bar: MakeBar):
    bar = make_bar(reserve_space=True, auto_hide="always", animation={"type": "none"})
    spy = bar._app_bar
    assert isinstance(spy, FakeAppBar)
    before = len(spy.calls)
    bar.close()
    assert spy.calls[before:] == ["remove"]


def test_disable_autohide_restores_fullscreen_appbar_registration(make_bar: MakeBar):
    bar = make_bar(
        auto_hide="maximized",
        reserve_space=False,
        hide_on_fullscreen=True,
        always_on_top=True,
        animation={"type": "none"},
    )
    spy = bar._app_bar
    assert isinstance(spy, FakeAppBar)
    bar.enable_autohide()
    assert spy.calls[-1] == "remove"
    bar.disable_autohide()
    assert spy.calls[-1] == "create"


def test_explorer_restart_resets_intended_visible_for_fullscreen(make_bar: MakeBar, monkeypatch: pytest.MonkeyPatch):
    mgr = AppBarManager()
    z_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        appbar_mod, "SetWindowPos", lambda hwnd, insert_after, *a: z_calls.append((hwnd, insert_after)) or True
    )
    monkeypatch.setattr(mgr, "_foreground_is_excluded", lambda: False)

    bar = make_bar(hide_on_fullscreen=True, always_on_top=True, reserve_space=True, animation={"type": "none"})
    mgr._bars[bar.hwnd] = bar
    mgr._intended_visible[bar.hwnd] = True
    try:
        mgr._handle_fullscreen(bar.hwnd, True)
        assert (bar.hwnd, HWND_BOTTOM) in z_calls
        assert mgr._intended_visible[bar.hwnd] is False

        mgr._reregister()
        assert mgr._intended_visible[bar.hwnd] is True

        z_before = len(z_calls)
        mgr._handle_fullscreen(bar.hwnd, True)
        assert len(z_calls) == z_before + 1
        assert z_calls[-1] == (bar.hwnd, HWND_BOTTOM)
    finally:
        mgr._bars.pop(bar.hwnd, None)
        mgr._intended_visible.pop(bar.hwnd, None)


def test_self_broadcast_taskbar_created_never_reregisters(make_bar: MakeBar, monkeypatch: pytest.MonkeyPatch):
    mgr = AppBarManager()
    rereg_calls: list[int] = []
    monkeypatch.setattr(systray_mod, "RegisterWindowMessage", lambda _name: 0xC123)
    monkeypatch.setattr(systray_mod, "SendNotifyMessage", lambda *_a: True)
    monkeypatch.setattr(mgr, "_reregister", lambda: rereg_calls.append(1))

    bar = make_bar(reserve_space=True, animation={"type": "none"})
    mgr._bars[bar.hwnd] = bar
    mgr._reregister_pending = False
    mgr._suppressed = False
    try:
        systray_mod.broadcast_taskbar_created()
        wait(20)  # QTimer.singleShot(0, manager.unsuppress) runs before async broadcast
        mgr._taskbar_created()
        wait(20)
        assert rereg_calls == []
    finally:
        mgr._unsuppress_timer.stop()
        mgr._suppressed = False
        mgr._bars.pop(bar.hwnd, None)


def test_reposition_mid_slide_animation_is_preserved(make_bar: MakeBar):
    bar = make_bar(reserve_space=False, animation={"type": "slide", "duration": 100})
    wait(150)
    bar.hide()
    bar._animation.show_bar()
    wait(20)
    assert bar._animation._target is not None
    old_target = QRect(bar._animation._target)
    new_rect = QRect(old_target.x(), old_target.y() + 40, old_target.width() - 100, old_target.height())
    bar.setGeometry(new_rect)
    wait(200)
    assert bar.geometry() == new_rect
