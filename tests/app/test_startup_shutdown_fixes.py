# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

from __future__ import annotations

import contextlib
import os
from collections.abc import Generator, Iterator
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEventLoop, QMetaObject, Qt, QTimer
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlEngine
from winrt.windows.foundation import AsyncStatus

import main as main_mod
from core.app import application as app_mod
from core.app import controller as ctrl_mod
from core.app import single_instance as si_mod
from core.app.windows import alert_dialog
from core.utils.win32 import composition as comp_mod


@pytest.fixture(autouse=True)
def _reset_controller_and_alerts(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(ctrl_mod, "_shutting_down", False)
    monkeypatch.setattr(ctrl_mod, "_reload_on_abort", None)
    monkeypatch.setattr(ctrl_mod, "_cli_pipe_handler", None)
    monkeypatch.setattr(alert_dialog, "user32", SimpleNamespace(MessageBeep=lambda _flag: None))
    monkeypatch.setattr(alert_dialog, "enable_mica", lambda _hwnd: False)
    if ctrl_mod._reload_lock.locked():
        ctrl_mod._reload_lock.release()
    yield
    if ctrl_mod._reload_lock.locked():
        ctrl_mod._reload_lock.release()
    alert_dialog.close_alerts()


def _pump(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def _make_bare_app(engine: QQmlEngine) -> app_mod.YASBApplication:
    """Create a YASBApplication shell without constructing a second QGuiApplication."""
    app = app_mod.YASBApplication.__new__(app_mod.YASBApplication)
    app._engine = engine
    app._bars = None
    app._tray = None
    app._setup = None
    app._watcher = None
    app._addon_updates = None
    return app


def test_t01_1_main_starts_cli_after_app_init_and_shuts_down_cli_and_event_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    @contextlib.contextmanager
    def fake_lock() -> Generator[None]:
        events.append("lock_enter")
        try:
            yield
        finally:
            events.append("lock_exit")

    class FakeApp:
        def __init__(self, args: list[str]) -> None:
            events.append(f"app_init:{args}")

        def run(self) -> int:
            events.append("app_run")
            return 0

    class FakeEventService:
        def shutdown(self) -> None:
            events.append("event_service_shutdown")

    monkeypatch.setattr(main_mod, "single_instance_lock", fake_lock)
    monkeypatch.setattr(main_mod, "YASBApplication", FakeApp)
    monkeypatch.setattr(main_mod, "start_cli_server", lambda: events.append("start_cli"))
    monkeypatch.setattr(main_mod, "stop_cli_server", lambda: events.append("stop_cli"))
    monkeypatch.setattr(main_mod, "EventService", lambda: FakeEventService())

    assert main_mod.run_app(["yasb.exe"]) == 0
    assert events == [
        "lock_enter",
        "app_init:['yasb.exe']",
        "start_cli",
        "app_run",
        "stop_cli",
        "event_service_shutdown",
        "lock_exit",
    ]


def test_t01_1_reload_and_exit_handle_missing_qapp_without_leaking_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopped: list[bool] = []
    spawned: list[tuple[str, list[str]]] = []

    class FakeHandler:
        def stop_cli_pipe_server(self) -> None:
            stopped.append(True)

    monkeypatch.setattr(ctrl_mod, "_cli_pipe_handler", FakeHandler())
    monkeypatch.setattr(ctrl_mod.QCoreApplication, "instance", staticmethod(lambda: None))
    monkeypatch.setattr(
        ctrl_mod.QProcess,
        "startDetached",
        staticmethod(lambda exe, args: (spawned.append((exe, list(args))), True)[1]),
    )
    monkeypatch.setattr(os, "_exit", lambda _code: pytest.fail("os._exit must not be called"))

    assert ctrl_mod.reload_application("early reload") is False
    assert spawned == []
    assert not ctrl_mod._reload_lock.locked()

    ctrl_mod.exit_application("early exit")
    assert stopped == [True]
    assert ctrl_mod._cli_pipe_handler is None


def test_t01_2_and_t02_6_partial_start_bars_failure_cleans_up_before_engine_delete(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    engine = QQmlEngine()
    app = _make_bare_app(engine)

    class FakeBars:
        def __init__(self, _config: Any, _engine: QQmlEngine) -> None:
            order.append("bars_init")

        def initialize_bars(self) -> None:
            order.append("bars_initialize")

        def shutdown(self) -> None:
            order.append("bars_shutdown")

    class FakeWatcher:
        def __init__(self, _bars: Any) -> None:
            order.append("watcher_init")

        def stop(self) -> None:
            order.append("watcher_stop")

    class FakeTray:
        def __init__(self, _bars: Any) -> None:
            order.append("tray_init")

        def show(self) -> None:
            order.append("tray_show_fail")
            raise RuntimeError("tray failed")

        def close(self) -> None:
            order.append("tray_close")

    @contextlib.contextmanager
    def fake_ctrl_c() -> Generator[None]:
        order.append("ctrl_c_enter")
        try:
            yield
        finally:
            order.append("ctrl_c_exit")

    real_sip_delete = sip.delete

    def tracked_delete(obj: Any) -> None:
        if obj is engine:
            order.append("sip_delete_engine")
        real_sip_delete(obj)

    monkeypatch.setattr(app_mod, "_exit_on_ctrl_c", fake_ctrl_c)
    monkeypatch.setattr(app_mod, "load_config", lambda: SimpleNamespace(update_check=False))
    monkeypatch.setattr(app_mod, "BarManager", FakeBars)
    monkeypatch.setattr(app_mod, "ConfigWatcher", FakeWatcher)
    monkeypatch.setattr(app_mod, "SystemTrayManager", FakeTray)
    monkeypatch.setattr(app_mod, "_report_startup_error", lambda *a: order.append("report_alert"))
    monkeypatch.setattr(app_mod, "close_windows", lambda: order.append("close_windows"))
    monkeypatch.setattr(app_mod, "close_alerts", lambda: order.append("close_alerts"))
    monkeypatch.setattr(app_mod, "stop_cli_server", lambda: order.append("stop_cli"))
    monkeypatch.setattr(app_mod, "mark_shutting_down", lambda: order.append("mark_shutting_down"))
    monkeypatch.setattr(
        app_mod, "EventService", lambda: SimpleNamespace(shutdown=lambda: order.append("event_service_shutdown"))
    )
    monkeypatch.setattr(app_mod, "shutdown_composition", lambda: order.append("shutdown_composition"))
    monkeypatch.setattr(app_mod.sip, "delete", tracked_delete)

    assert app.run() == 1
    assert sip.isdeleted(engine)

    # All partially initialized subsystems and CLI server cleaned up before engine deletion and composition shutdown,
    # and _exit_on_ctrl_c exited BEFORE finally teardown.
    delete_idx = order.index("sip_delete_engine")
    assert order.index("watcher_stop") < delete_idx
    assert order.index("tray_close") < delete_idx
    assert order.index("bars_shutdown") < delete_idx
    assert order.index("ctrl_c_exit") < order.index("mark_shutting_down") < order.index("stop_cli") < delete_idx
    assert delete_idx < order.index("shutdown_composition")


def test_t01_3_alert_qml_failure_invokes_on_closed_and_disposes_engine(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        alert_dialog.QQmlComponent,
        "createWithInitialProperties",
        lambda _self, _props: None,
    )

    # Must not deadlock in closed.exec() when AlertDialog.qml fails to produce a QWindow
    app_mod._report_startup_error("Broken Alert", "Message", "Details")

    assert alert_dialog._alerts == {}
    assert alert_dialog._closing == set()


def test_t01_3_show_alert_without_qapp_invokes_on_closed_and_does_not_hang(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[bool] = []
    monkeypatch.setattr(alert_dialog.QCoreApplication, "instance", staticmethod(lambda: None))

    alert_dialog.show_alert("No App", "msg", "", lambda: called.append(True))
    assert called == [True]

    # _report_startup_error must not enter closed.exec() when show_alert invoked on_closed synchronously
    monkeypatch.setattr(app_mod, "close_alerts", lambda: None)
    app_mod._report_startup_error("No App", "msg", "details")


def test_t01_4_cli_server_stopped_on_init_failure_and_stop_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    @contextlib.contextmanager
    def fake_lock() -> Generator[None]:
        yield

    class BoomApp:
        def __init__(self, _args: list[str]) -> None:
            events.append("app_init_boom")
            raise RuntimeError("init failed")

    class FakeEventService:
        def shutdown(self) -> None:
            events.append("event_service_shutdown")

    monkeypatch.setattr(main_mod, "single_instance_lock", fake_lock)
    monkeypatch.setattr(main_mod, "YASBApplication", BoomApp)
    monkeypatch.setattr(main_mod, "start_cli_server", lambda: events.append("start_cli"))
    monkeypatch.setattr(main_mod, "stop_cli_server", lambda: events.append("stop_cli"))
    monkeypatch.setattr(main_mod, "EventService", lambda: FakeEventService())

    with pytest.raises(RuntimeError, match="init failed"):
        main_mod.run_app(["yasb.exe"])

    assert events == ["app_init_boom", "stop_cli", "event_service_shutdown"]

    # Real stop_cli_server idempotency
    stop_calls: list[int] = []

    class FakeHandler:
        def stop_cli_pipe_server(self) -> None:
            stop_calls.append(1)

    ctrl_mod._cli_pipe_handler = cast(Any, FakeHandler())
    ctrl_mod.stop_cli_server()
    ctrl_mod.stop_cli_server()
    assert stop_calls == [1]
    assert ctrl_mod._cli_pipe_handler is None


def test_t01_5_finish_setup_catches_unexpected_exception_and_exits(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = QQmlEngine()
    try:
        app = _make_bare_app(engine)
        reported: list[tuple[str, str]] = []
        exit_codes: list[int] = []

        def broken_load() -> Any:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        monkeypatch.setattr(app_mod, "load_config", broken_load)
        monkeypatch.setattr(app_mod, "_report_startup_error", lambda t, m, _d: reported.append((t, m)))
        monkeypatch.setattr(app, "exit", exit_codes.append)

        app._finish_setup()

        assert len(reported) == 1
        assert reported[0][0] == "YASB stopped while starting"
        assert exit_codes == [1]
    finally:
        sip.delete(engine)


def test_t01_6_mark_shutting_down_suppresses_late_exit_and_reload(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    invoked: list[tuple[Any, ...]] = []
    monkeypatch.setattr(ctrl_mod.QMetaObject, "invokeMethod", lambda *a: invoked.append(a))

    ctrl_mod.mark_shutting_down()
    ctrl_mod.exit_application("late ctrl+c")
    assert invoked == []
    assert ctrl_mod.reload_application("late reload") is False


def test_t01_6_stale_queued_exit_does_not_abort_composition_shutdown(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeOperation:
        def __init__(self) -> None:
            self.status = AsyncStatus.STARTED
            self.completed: Any = None
            self.results_called = False

        def finish(self) -> None:
            self.status = AsyncStatus.COMPLETED
            if self.completed is not None:
                self.completed(self, AsyncStatus.COMPLETED)

        def get_results(self) -> None:
            if self.status == AsyncStatus.STARTED:
                raise OSError("operation still STARTED")
            self.results_called = True

    op = FakeOperation()

    class FakeDispatcherQueue:
        def shutdown_queue_async(self) -> FakeOperation:
            QTimer.singleShot(40, op.finish)
            return op

    monkeypatch.setattr(comp_mod, "_shutting_down", False)
    monkeypatch.setattr(comp_mod, "_compositor", None)
    monkeypatch.setattr(comp_mod, "_graphics", None)
    monkeypatch.setattr(comp_mod, "_direct3d", None)
    monkeypatch.setattr(comp_mod, "_dispatcher_queue", FakeDispatcherQueue())
    monkeypatch.setattr(comp_mod, "_SHUTDOWN_TIMEOUT_MS", 500)

    # Queue a stale app.exit() before shutdown_composition() runs
    QMetaObject.invokeMethod(qapp, "exit", Qt.ConnectionType.QueuedConnection)
    try:
        comp_mod.shutdown_composition()
        assert op.status == AsyncStatus.COMPLETED
        assert op.results_called is True
        assert comp_mod._dispatcher_queue is None
    finally:
        # Reset Qt's internal threadData->quitNow flag left by the pre-exec app.exit()
        # so subsequent tests' QEventLoops work normally.
        QTimer.singleShot(0, qapp.quit)
        qapp.exec()


def test_t03_3_reload_application_bool_return_and_on_abort_contract(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QCoreApplication.instance()
    assert app is not None
    exited: list[int] = []
    monkeypatch.setattr(app, "exit", lambda code=0: exited.append(code))

    # 1) startDetached fails -> returns False, releases lock
    aborted: list[str] = []
    monkeypatch.setattr(ctrl_mod.QProcess, "startDetached", staticmethod(lambda _exe, _args: False))
    assert ctrl_mod.reload_application("spawn fail", on_abort=lambda: aborted.append("fail")) is False
    assert not ctrl_mod._reload_lock.locked()
    assert ctrl_mod._reload_on_abort is None

    # 2) startDetached succeeds -> returns True; concurrent call returns False; timeout invokes on_abort
    monkeypatch.setattr(ctrl_mod.QProcess, "startDetached", staticmethod(lambda _exe, _args: True))
    assert ctrl_mod.reload_application("modal reload", on_abort=lambda: aborted.append("timeout")) is True
    assert ctrl_mod.reload_application("duplicate", on_abort=lambda: aborted.append("dup")) is False

    si_mod.signal_named_event(si_mod.reload_timeout_event_name(si_mod.BAR_MUTEX_NAME))
    _pump(50)

    assert aborted == ["timeout"]
    assert exited == []
    assert not ctrl_mod._reload_lock.locked()
    assert ctrl_mod._reload_on_abort is None

    # 3) Exception inside on_abort is caught cleanly without wedging _reload_lock
    def bad_abort() -> None:
        raise RuntimeError("callback boom")

    assert ctrl_mod.reload_application("modal reload 2", on_abort=bad_abort) is True
    si_mod.signal_named_event(si_mod.reload_timeout_event_name(si_mod.BAR_MUTEX_NAME))
    _pump(50)
    assert not ctrl_mod._reload_lock.locked()
    assert ctrl_mod._reload_on_abort is None

    # 4) Normal reload exit (no timeout) exits app and does NOT invoke on_abort
    assert ctrl_mod.reload_application("normal reload", on_abort=lambda: aborted.append("unexpected")) is True
    _pump(50)
    assert aborted == ["timeout"]
    assert len(exited) == 1
    assert ctrl_mod._reload_on_abort is None
