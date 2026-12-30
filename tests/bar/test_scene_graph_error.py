# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlEngine
from PyQt6.QtQuick import QQuickWindow, QSGRendererInterface

import env as env_mod
from core.app import controller as ctrl_mod
from core.bar import window as window_mod
from core.bar.window import BarWindow
from core.qml_types import register_qml_types
from core.validation.bar import BarConfig
from settings import QML_IMPORT_PATH

type MakeBar = Callable[..., BarWindow]


@pytest.fixture(autouse=True)
def _reset_scene_graph_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(window_mod, "_scene_graph_fallback_requested", False)
    monkeypatch.setattr(window_mod, "_scene_graph_alert_shown", False)
    monkeypatch.setattr(ctrl_mod, "_shutting_down", False)
    if ctrl_mod._reload_lock.locked():
        ctrl_mod._reload_lock.release()
    yield
    if ctrl_mod._reload_lock.locked():
        ctrl_mod._reload_lock.release()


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


def test_env_set_defaults_hardware_vs_software(monkeypatch: pytest.MonkeyPatch) -> None:
    apis: list[QSGRendererInterface.GraphicsApi] = []
    monkeypatch.setattr(env_mod.QQuickStyle, "setStyle", lambda _style: None)
    monkeypatch.setattr(env_mod.QQuickWindow, "setGraphicsApi", staticmethod(apis.append))
    monkeypatch.setattr(env_mod, "SetEnvironmentVariable", lambda _name, _val: True)

    # Default mode -> Direct3D11 + D3D env vars
    monkeypatch.setattr(sys, "argv", ["yasb.exe"])
    monkeypatch.delenv(env_mod.SOFTWARE_RENDERING_ENV, raising=False)
    monkeypatch.delenv("QT_QPA_DISABLE_REDIRECTION_SURFACE", raising=False)
    monkeypatch.delenv("QT_D3D_NO_VBLANK_THREAD", raising=False)
    env_mod.set_defaults()
    assert apis[-1] == QSGRendererInterface.GraphicsApi.Direct3D11
    assert os.environ.get("QT_QPA_DISABLE_REDIRECTION_SURFACE") == "1"
    assert os.environ.get("QT_D3D_NO_VBLANK_THREAD") == "1"

    # CLI flag -> Software, no D3D env vars
    monkeypatch.setattr(sys, "argv", ["yasb.exe", env_mod.SOFTWARE_RENDERING_FLAG])
    monkeypatch.delenv("QT_QPA_DISABLE_REDIRECTION_SURFACE", raising=False)
    monkeypatch.delenv("QT_D3D_NO_VBLANK_THREAD", raising=False)
    env_mod.set_defaults()
    assert apis[-1] == QSGRendererInterface.GraphicsApi.Software
    assert "QT_QPA_DISABLE_REDIRECTION_SURFACE" not in os.environ
    assert "QT_D3D_NO_VBLANK_THREAD" not in os.environ

    # Env var -> Software, no D3D env vars
    monkeypatch.setattr(sys, "argv", ["yasb.exe"])
    monkeypatch.setenv(env_mod.SOFTWARE_RENDERING_ENV, "1")
    monkeypatch.delenv("QT_QPA_DISABLE_REDIRECTION_SURFACE", raising=False)
    monkeypatch.delenv("QT_D3D_NO_VBLANK_THREAD", raising=False)
    env_mod.set_defaults()
    assert apis[-1] == QSGRendererInterface.GraphicsApi.Software
    assert "QT_QPA_DISABLE_REDIRECTION_SURFACE" not in os.environ
    assert "QT_D3D_NO_VBLANK_THREAD" not in os.environ


def test_controller_build_reload_args_and_extra_args_dedup(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["yasb.exe", "--config", "custom"])
    args = ctrl_mod._build_reload_args((env_mod.SOFTWARE_RENDERING_FLAG, env_mod.SOFTWARE_RENDERING_FLAG))
    assert args == ["--config", "custom", env_mod.SOFTWARE_RENDERING_FLAG, "--restart-wait"]

    spawned: list[list[str]] = []
    monkeypatch.setattr(
        ctrl_mod.QProcess,
        "startDetached",
        staticmethod(lambda _exe, cmd_args: (spawned.append(list(cmd_args)), True)[1]),
    )
    monkeypatch.setattr(ctrl_mod.QMetaObject, "invokeMethod", lambda *a: True)

    assert ctrl_mod.reload_application("fallback", extra_args=(env_mod.SOFTWARE_RENDERING_FLAG,)) is True
    assert spawned == [["--config", "custom", env_mod.SOFTWARE_RENDERING_FLAG, "--restart-wait"]]
    assert ctrl_mod._reload_lock.locked()
    ctrl_mod._reload_lock.release()


def test_hardware_scene_graph_error_reloads_once_across_bars(
    make_bar: MakeBar, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    reloads: list[tuple[str, tuple[str, ...]]] = []
    alerts: list[dict[str, str]] = []

    monkeypatch.setattr(window_mod, "_is_software_renderer", lambda _win: False)
    monkeypatch.setattr(
        window_mod,
        "reload_application",
        lambda msg="", on_abort=None, extra_args=(): (reloads.append((msg, tuple(extra_args))), True)[1],
    )
    monkeypatch.setattr(window_mod, "show_alert", lambda **kwargs: alerts.append(kwargs))

    bar1 = make_bar()
    bar2 = make_bar()
    with caplog.at_level(logging.ERROR):
        bar1.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "D3D11 init failed")
        bar2.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "D3D11 init failed on bar 2")

    assert len(reloads) == 1
    assert reloads[0][1] == (env_mod.SOFTWARE_RENDERING_FLAG,)
    assert alerts == []
    assert "D3D11 init failed" in caplog.text


def test_software_scene_graph_error_alerts_once_without_reload(
    make_bar: MakeBar, monkeypatch: pytest.MonkeyPatch
) -> None:
    reloads: list[int] = []
    alerts: list[dict[str, str]] = []

    monkeypatch.setattr(window_mod, "_is_software_renderer", lambda _win: True)
    monkeypatch.setattr(window_mod, "reload_application", lambda *a, **kw: (reloads.append(1), True)[1])
    monkeypatch.setattr(window_mod, "show_alert", lambda **kwargs: alerts.append(kwargs))

    bar1 = make_bar()
    bar2 = make_bar()
    bar1.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "Software init failed")
    bar2.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "Software init failed again")

    assert reloads == []
    assert len(alerts) == 1
    assert alerts[0]["details"] == "Software init failed"


def test_scene_graph_reload_failure_and_abort_fall_back_to_alert_once(
    make_bar: MakeBar, monkeypatch: pytest.MonkeyPatch
) -> None:
    alerts: list[dict[str, str]] = []
    monkeypatch.setattr(window_mod, "_is_software_renderer", lambda _win: False)
    monkeypatch.setattr(window_mod, "show_alert", lambda **kwargs: alerts.append(kwargs))

    # Case 1: reload_application returns False
    monkeypatch.setattr(window_mod, "reload_application", lambda *a, **kw: False)
    bar1 = make_bar()
    bar1.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "reload refused")
    assert len(alerts) == 1
    assert alerts[0]["details"] == "reload refused"

    # Reset for Case 2: reload_application returns True, then on_abort fires
    alerts.clear()
    monkeypatch.setattr(window_mod, "_scene_graph_fallback_requested", False)
    monkeypatch.setattr(window_mod, "_scene_graph_alert_shown", False)
    captured_abort: list[Callable[[], None] | None] = []

    def fake_reload(
        _msg: str = "", on_abort: Callable[[], None] | None = None, extra_args: tuple[str, ...] = ()
    ) -> bool:
        captured_abort.append(on_abort)
        return True

    monkeypatch.setattr(window_mod, "reload_application", fake_reload)
    bar2 = make_bar()
    bar2.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "reload timed out")
    assert alerts == []
    assert len(captured_abort) == 1 and captured_abort[0] is not None
    captured_abort[0]()
    assert len(alerts) == 1
    assert alerts[0]["details"] == "reload timed out"


def test_scene_graph_error_ignored_after_cleanup_or_shutdown(
    make_bar: MakeBar, monkeypatch: pytest.MonkeyPatch
) -> None:
    reloads: list[int] = []
    alerts: list[int] = []
    monkeypatch.setattr(window_mod, "_is_software_renderer", lambda _win: False)
    monkeypatch.setattr(window_mod, "reload_application", lambda *a, **kw: (reloads.append(1), True)[1])
    monkeypatch.setattr(window_mod, "show_alert", lambda **_kwargs: alerts.append(1))

    # Closed bar disconnects signal and guards direct invocation
    bar_closed = make_bar()
    bar_closed.cleanup()
    bar_closed.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "after close")
    bar_closed._on_scene_graph_error(QQuickWindow.SceneGraphError.ContextNotAvailable, "direct after close")
    assert reloads == []
    assert alerts == []

    # Shutting down suppresses reload and alert
    bar_live = make_bar()
    ctrl_mod.mark_shutting_down()
    bar_live.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "during shutdown")
    assert reloads == []
    assert alerts == []


def test_alert_dialog_handles_scene_graph_error_and_cleans_up_once(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from core.app.windows import alert_dialog as alert_mod

    alert_mod.close_alerts()
    closed_calls: list[int] = []
    disposed: list[Any] = []
    orig_dispose = alert_mod._dispose_engine

    def track_dispose(engine: Any) -> None:
        disposed.append(engine)
        orig_dispose(engine)

    monkeypatch.setattr(alert_mod, "_dispose_engine", track_dispose)
    alert_mod._show(qapp, "SG Alert Error", "Renderer failed", "details", lambda: closed_calls.append(1))
    win = next((w for w in list(alert_mod._alerts) if w.property("heading") == "SG Alert Error"), None)
    assert isinstance(win, QQuickWindow)

    with caplog.at_level(logging.ERROR):
        win.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "D3D11 alert failure")
        win.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "duplicate alert failure")
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)

    assert win not in alert_mod._alerts
    assert win not in alert_mod._on_closed_callbacks
    assert len(disposed) == 1
    assert closed_calls == [1]
    assert "D3D11 alert failure" in caplog.text
    assert "duplicate alert failure" not in caplog.text


def test_alert_dialog_close_disconnects_scene_graph_error(
    qapp: QGuiApplication, caplog: pytest.LogCaptureFixture
) -> None:
    from core.app.windows import alert_dialog as alert_mod

    alert_mod.close_alerts()
    closed_calls: list[int] = []
    alert_mod._show(qapp, "SG Alert Close", "Renderer failed", "details", lambda: closed_calls.append(1))
    win = next((w for w in list(alert_mod._alerts) if w.property("heading") == "SG Alert Close"), None)
    assert isinstance(win, QQuickWindow)

    win.close()
    assert win not in alert_mod._alerts
    with caplog.at_level(logging.ERROR):
        win.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "after normal close")
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)

    assert win not in alert_mod._alerts
    assert win not in alert_mod._on_closed_callbacks
    assert closed_calls == [1]
    assert "after normal close" not in caplog.text


def test_bar_scene_graph_abort_does_not_capture_self(make_bar: MakeBar, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[Callable[[], None] | None] = []
    alerts: list[dict[str, str]] = []
    monkeypatch.setattr(window_mod, "_is_software_renderer", lambda _win: False)
    monkeypatch.setattr(window_mod, "show_alert", lambda **kwargs: alerts.append(kwargs))

    def fake_reload(
        _msg: str = "", on_abort: Callable[[], None] | None = None, extra_args: tuple[str, ...] = ()
    ) -> bool:
        captured.append(on_abort)
        return True

    monkeypatch.setattr(window_mod, "reload_application", fake_reload)
    bar = make_bar()
    bar.sceneGraphError.emit(QQuickWindow.SceneGraphError.ContextNotAvailable, "abort test")
    assert len(captured) == 1 and captured[0] is not None
    # Verify abort callback does not retain a closure cell pointing to the BarWindow instance
    closure_vals = [cell.cell_contents for cell in (captured[0].__closure__ or ())]
    assert bar not in closure_vals
    captured[0]()
    assert len(alerts) == 1
    assert alerts[0]["details"] == "abort test"
