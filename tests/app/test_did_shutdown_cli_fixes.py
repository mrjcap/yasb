# pyright: reportPrivateUsage=false

"""Regression tests for Defense-in-Depth Group 1 fixes (DID-01 .. DID-10)."""

from __future__ import annotations

import contextlib
import io
import logging
import os
import runpy
import ssl
import subprocess
import sys
from collections.abc import Generator, Iterator, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QObject, QUrl, pyqtSignal
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlComponent, QQmlEngine, QQmlError

import cli as cli_mod
import main as main_mod
from core import setup as setup_mod
from core.addons import operations as addons_ops
from core.app import application as app_mod
from core.app import controller as ctrl_mod
from core.app import single_instance as si_mod
from core.app.update.service import ReleaseInfo
from core.app.windows import alert_dialog, toast
from core.events.service import EventService
from core.services.power_menu import power_commands
from core.services.power_menu.power_commands import PowerOperations, run_pending_exit_command
from settings import QML_IMPORT_PATH


def _noop_flag(_flag: object) -> None:
    pass


def _no_mica(_hwnd: int) -> bool:
    return False


def _noop_sleep(_seconds: float) -> None:
    pass


def _close_handle_ok(_handle: int) -> bool:
    return True


@pytest.fixture(autouse=True)
def _reset_shared_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(ctrl_mod, "_shutting_down", False)
    monkeypatch.setattr(ctrl_mod, "_reload_on_abort", None)
    monkeypatch.setattr(ctrl_mod, "_cli_pipe_handler", None)
    monkeypatch.setattr(power_commands, "_pending_exit_cmd", None)
    monkeypatch.setattr(power_commands, "_exit_dispatched", False)
    monkeypatch.setattr(alert_dialog, "user32", SimpleNamespace(MessageBeep=_noop_flag))
    monkeypatch.setattr(alert_dialog, "enable_mica", _no_mica)
    if ctrl_mod._reload_lock.locked():
        ctrl_mod._reload_lock.release()
    yield
    if ctrl_mod._reload_lock.locked():
        ctrl_mod._reload_lock.release()
    alert_dialog.close_alerts()


class _TestableApp(app_mod.YASBApplication):
    """Shadows QCoreApplication.aboutToQuit so bare-instance tests can observe emit()."""

    aboutToQuit: Any = None


def _make_bare_app(engine: QQmlEngine, about_to_quit: Any) -> _TestableApp:
    app = _TestableApp.__new__(_TestableApp)
    app._engine = engine
    app._bars = None
    app._tray = None
    app._setup = None
    app._watcher = None
    app._addon_updates = None
    app._about_to_quit_emitted = False
    app.aboutToQuit = about_to_quit
    return app


@contextlib.contextmanager
def _noop_ctrl_c() -> Generator[None]:
    yield


# ---------------------------------------------------------------------------
# DID-01: EventService().shutdown() & aboutToQuit fallback in YASBApplication.run()
# ---------------------------------------------------------------------------


def test_did_01_early_startup_abort_shuts_down_event_service_and_emits_about_to_quit(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    engine = QQmlEngine()

    class FakeSignal:
        def emit(self) -> None:
            order.append("about_to_quit")

    class FakeEventService:
        def shutdown(self) -> None:
            order.append("event_service_shutdown")

    app = _make_bare_app(engine, FakeSignal())
    real_sip_delete = sip.delete

    def tracked_delete(obj: Any) -> None:
        if obj is engine:
            order.append("sip_delete_engine")
        real_sip_delete(obj)

    monkeypatch.setattr(app, "_start", lambda: False)
    monkeypatch.setattr(app_mod, "_exit_on_ctrl_c", _noop_ctrl_c)
    monkeypatch.setattr(app_mod, "mark_shutting_down", lambda: order.append("mark_shutting_down"))
    monkeypatch.setattr(app_mod, "stop_cli_server", lambda: order.append("stop_cli"))
    monkeypatch.setattr(app_mod, "EventService", lambda: FakeEventService())
    monkeypatch.setattr(app_mod, "close_windows", lambda: order.append("close_windows"))
    monkeypatch.setattr(app_mod, "close_alerts", lambda: order.append("close_alerts"))
    monkeypatch.setattr(app_mod, "shutdown_composition", lambda: order.append("shutdown_composition"))
    monkeypatch.setattr(app_mod.sip, "delete", tracked_delete)

    assert app.run() == 1
    assert app._about_to_quit_emitted is True
    assert order.count("about_to_quit") == 1
    assert (
        order.index("mark_shutting_down")
        < order.index("stop_cli")
        < order.index("event_service_shutdown")
        < order.index("about_to_quit")
        < order.index("sip_delete_engine")
        < order.index("shutdown_composition")
    )


def test_did_01_normal_exec_does_not_double_emit_about_to_quit(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    engine = QQmlEngine()

    class FakeSignal:
        def emit(self) -> None:
            order.append("fallback_about_to_quit")

    class FakeEventService:
        def shutdown(self) -> None:
            order.append("event_service_shutdown")

    app = _make_bare_app(engine, FakeSignal())

    def fake_exec() -> int:
        app._mark_about_to_quit_emitted()
        order.append("qt_about_to_quit")
        return 0

    real_sip_delete = sip.delete

    def tracked_delete(obj: Any) -> None:
        if obj is engine:
            order.append("sip_delete_engine")
        real_sip_delete(obj)

    monkeypatch.setattr(app, "_start", lambda: True)
    monkeypatch.setattr(app, "exec", fake_exec)
    monkeypatch.setattr(app_mod, "_exit_on_ctrl_c", _noop_ctrl_c)
    monkeypatch.setattr(app_mod, "mark_shutting_down", lambda: order.append("mark_shutting_down"))
    monkeypatch.setattr(app_mod, "stop_cli_server", lambda: order.append("stop_cli"))
    monkeypatch.setattr(app_mod, "EventService", lambda: FakeEventService())
    monkeypatch.setattr(app_mod, "close_windows", lambda: None)
    monkeypatch.setattr(app_mod, "close_alerts", lambda: None)
    monkeypatch.setattr(app_mod, "shutdown_composition", lambda: order.append("shutdown_composition"))
    monkeypatch.setattr(app_mod.sip, "delete", tracked_delete)

    assert app.run() == 0
    assert "fallback_about_to_quit" not in order
    assert (
        order.index("event_service_shutdown") < order.index("sip_delete_engine") < order.index("shutdown_composition")
    )


def test_did_01_about_to_quit_emit_exception_still_deletes_engine_and_composition(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    engine = QQmlEngine()

    class BoomSignal:
        def emit(self) -> None:
            raise RuntimeError("broken slot")

    class FakeEventService:
        def shutdown(self) -> None:
            order.append("event_service_shutdown")

    app = _make_bare_app(engine, BoomSignal())

    monkeypatch.setattr(app, "_start", lambda: False)
    monkeypatch.setattr(app_mod, "_exit_on_ctrl_c", _noop_ctrl_c)
    monkeypatch.setattr(app_mod, "mark_shutting_down", lambda: None)
    monkeypatch.setattr(app_mod, "stop_cli_server", lambda: None)
    monkeypatch.setattr(app_mod, "EventService", lambda: FakeEventService())
    monkeypatch.setattr(app_mod, "close_windows", lambda: None)
    monkeypatch.setattr(app_mod, "close_alerts", lambda: None)
    monkeypatch.setattr(app_mod, "shutdown_composition", lambda: order.append("shutdown_composition"))

    assert app.run() == 1
    assert sip.isdeleted(engine)
    assert order == ["event_service_shutdown", "shutdown_composition"]


# ---------------------------------------------------------------------------
# DID-02: Power exit commands run after run_app() returns, never in aboutToQuit
# ---------------------------------------------------------------------------


def test_did_02_power_command_defers_past_about_to_quit_and_runs_once(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeApp(QObject):
        aboutToQuit = pyqtSignal()

    fake_app = FakeApp()
    popen_calls: list[list[str]] = []
    exits: list[bool] = []

    def fake_popen(cmd: Sequence[str], **_kw: Any) -> Mock:
        popen_calls.append(list(cmd))
        return Mock()

    monkeypatch.setattr(power_commands.QCoreApplication, "instance", staticmethod(lambda: fake_app))
    monkeypatch.setattr(power_commands.QCoreApplication, "closingDown", staticmethod(lambda: False))
    monkeypatch.setattr(power_commands, "stop_cli_server", lambda: None)
    monkeypatch.setattr(power_commands, "exit_application", lambda: exits.append(True))
    monkeypatch.setattr(power_commands.subprocess, "Popen", fake_popen)

    ops = PowerOperations()
    ops.restart()
    ops.shutdown()  # deduplicated

    assert exits == [True]
    assert popen_calls == []

    # Emitting aboutToQuit MUST NOT spawn shutdown before engine/composition teardown
    fake_app.aboutToQuit.emit()
    assert popen_calls == []

    run_pending_exit_command()
    assert popen_calls == [["shutdown", "/r", "/t", "0"]]

    # Idempotent on repeated calls
    run_pending_exit_command()
    assert popen_calls == [["shutdown", "/r", "/t", "0"]]
    sip.delete(fake_app)


def test_did_02_controller_shutting_down_triggers_immediate_fallback_once(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    popen_calls: list[list[str]] = []

    def fake_popen(cmd: Sequence[str], **_kw: Any) -> Mock:
        popen_calls.append(list(cmd))
        return Mock()

    monkeypatch.setattr(ctrl_mod, "_shutting_down", True)
    monkeypatch.setattr(power_commands.QCoreApplication, "closingDown", staticmethod(lambda: False))
    monkeypatch.setattr(power_commands, "stop_cli_server", lambda: None)
    monkeypatch.setattr(power_commands, "exit_application", lambda: None)
    monkeypatch.setattr(power_commands.subprocess, "Popen", fake_popen)

    PowerOperations().signout()
    assert popen_calls == [["shutdown", "/l"]]

    run_pending_exit_command()
    assert popen_calls == [["shutdown", "/l"]]


def test_did_02_main_entrypoint_invokes_run_pending_exit_command_after_run_app(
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
        def __init__(self, _args: list[str]) -> None:
            events.append("app_init")

        def run(self) -> int:
            events.append("app_run")
            return 0

    class FakeEventService:
        def shutdown(self) -> None:
            events.append("event_shutdown")

    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr("core.app.log.init_logger", lambda: None)
    monkeypatch.setattr("env.load_env", lambda: None)
    monkeypatch.setattr("env.set_defaults", lambda: None)
    monkeypatch.setattr("core.app.single_instance.single_instance_lock", fake_lock)
    monkeypatch.setattr("core.app.application.YASBApplication", FakeApp)
    monkeypatch.setattr("core.app.controller.start_cli_server", lambda: events.append("start_cli"))
    monkeypatch.setattr("core.app.controller.stop_cli_server", lambda: events.append("stop_cli"))
    monkeypatch.setattr("core.events.service.EventService", lambda: FakeEventService())
    monkeypatch.setattr(
        "core.services.power_menu.power_commands.run_pending_exit_command",
        lambda: events.append("run_pending_exit_command"),
    )

    main_file = main_mod.__file__
    assert main_file is not None
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(main_file, run_name="__main__")

    assert exit_info.value.code == 0
    assert events == [
        "lock_enter",
        "app_init",
        "start_cli",
        "app_run",
        "stop_cli",
        "event_shutdown",
        "lock_exit",
        "run_pending_exit_command",
    ]


# ---------------------------------------------------------------------------
# DID-03: alert_dialog callbacks never run while holding _lock
# ---------------------------------------------------------------------------


def test_did_03_alert_dialog_callbacks_do_not_deadlock_on_lock(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_free: list[bool] = []

    def reentrant_callback() -> None:
        acquired = alert_dialog._lock.acquire(blocking=False)
        lock_free.append(acquired)
        if acquired:
            alert_dialog._lock.release()
        alert_dialog.close_alerts()

    # 1) show_alert() when shutting down
    monkeypatch.setattr(ctrl_mod, "_shutting_down", True)
    alert_dialog.show_alert("Shutdown alert", "msg", on_closed=reentrant_callback)
    assert lock_free == [True]

    # 2) _show() when generation is stale (not shutting down)
    monkeypatch.setattr(ctrl_mod, "_shutting_down", False)
    stale_gen = alert_dialog._generation - 1
    app = QCoreApplication.instance()
    assert app is not None
    alert_dialog._show(app, "Stale alert", "msg", "", reentrant_callback, generation=stale_gen)
    assert lock_free == [True, True]


# ---------------------------------------------------------------------------
# DID-04: AlertDialog.qml null-safe OK button highlight
# ---------------------------------------------------------------------------


def test_did_04_alert_dialog_qml_loads_without_warnings_and_guards_ok_button(qapp: QGuiApplication) -> None:
    qml_path = Path(QML_IMPORT_PATH, "Yasb", "Common", "AlertDialog.qml")
    source = qml_path.read_text(encoding="utf-8")
    assert "(standardButton(DialogButtonBox.Ok) as Button).highlighted = true" not in source
    assert "if (ok)" in source

    engine = QQmlEngine()
    warnings: list[str] = []

    def on_warnings(errors: list[QQmlError]) -> None:
        warnings.extend(err.toString() for err in errors)

    engine.warnings.connect(on_warnings)
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(qml_path)))
    dialog = component.createWithInitialProperties({"heading": "Test", "message": "Hello", "details": ""})
    assert dialog is not None, [e.toString() for e in component.errors()]
    assert not warnings
    sip.delete(dialog)
    sip.delete(engine)


# ---------------------------------------------------------------------------
# DID-05: Dekker handshake between _finish_reload_exit() and single_instance_lock()
# ---------------------------------------------------------------------------


def test_did_05_controller_sets_exiting_before_checking_timeout_and_resets_on_abort(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = QCoreApplication.instance()
    assert app is not None
    exited: list[int] = []
    aborted: list[bool] = []
    calls: list[tuple[str, int]] = []

    timeout_signaled = {"value": True}

    def fake_set(handle: int) -> bool:
        calls.append(("SetEvent", handle))
        return True

    def fake_reset(handle: int) -> bool:
        calls.append(("ResetEvent", handle))
        return True

    def fake_wait(handle: int, _ms: int) -> int:
        calls.append(("WaitForSingleObject", handle))
        return ctrl_mod.WAIT_OBJECT_0 if timeout_signaled["value"] else 0x102

    def fake_exit(code: int = 0) -> None:
        exited.append(code)

    monkeypatch.setattr(app, "exit", fake_exit)
    monkeypatch.setattr(ctrl_mod, "_reload_exiting_event", 101)
    monkeypatch.setattr(ctrl_mod, "_reload_timeout_event", 202)
    monkeypatch.setattr(ctrl_mod, "SetEvent", fake_set)
    monkeypatch.setattr(ctrl_mod, "ResetEvent", fake_reset)
    monkeypatch.setattr(ctrl_mod, "WaitForSingleObject", fake_wait)

    # 1) Timeout already set -> SetEvent(exiting) BEFORE Wait(timeout), then ResetEvent(exiting) and stay alive
    ctrl_mod._reload_lock.acquire()
    ctrl_mod._reload_on_abort = lambda: aborted.append(True)
    ctrl_mod._finish_reload_exit()

    assert calls == [("SetEvent", 101), ("WaitForSingleObject", 202), ("ResetEvent", 101)]
    assert aborted == [True]
    assert exited == []
    assert not ctrl_mod._reload_lock.locked()

    # 2) Timeout NOT set -> SetEvent(exiting) BEFORE Wait(timeout), no ResetEvent, app exits
    calls.clear()
    timeout_signaled["value"] = False
    ctrl_mod._reload_lock.acquire()
    ctrl_mod._finish_reload_exit()

    assert calls == [("SetEvent", 101), ("WaitForSingleObject", 202)]
    assert len(exited) == 1
    ctrl_mod._reload_lock.release()


def test_did_05_single_instance_signals_timeout_before_rechecking_exiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    exiting = False
    mutex_calls = 0

    def fake_create_mutex(_attrs: Any, _owner: bool, _name: str) -> int:
        nonlocal mutex_calls
        mutex_calls += 1
        return 77

    def fake_get_last_error() -> int:
        # First attempt sees mutex held (at deadline); second attempt after Dekker extension acquires it
        return si_mod.ERROR_ALREADY_EXISTS if mutex_calls == 1 else 0

    def fake_is_set(event_name: str) -> bool:
        events.append(f"check:{event_name}:{exiting}")
        return exiting

    def fake_signal(event_name: str) -> None:
        nonlocal exiting
        events.append(f"signal:{event_name}")
        # Simulate old process setting exiting concurrently right as replacement signals timeout
        exiting = True

    ticks = iter([0.0, 10.5, 10.5, 11.0])
    monkeypatch.setattr(si_mod.sys, "argv", ["yasb.exe", "--restart-wait"])
    monkeypatch.setattr(si_mod.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(si_mod.time, "sleep", _noop_sleep)
    monkeypatch.setattr(si_mod, "CreateMutex", fake_create_mutex)
    monkeypatch.setattr(si_mod, "CloseHandle", _close_handle_ok)
    monkeypatch.setattr(si_mod, "GetLastError", fake_get_last_error)
    monkeypatch.setattr(si_mod, "is_named_event_set", fake_is_set)
    monkeypatch.setattr(si_mod, "signal_named_event", fake_signal)

    with si_mod.single_instance_lock("test_dekker") as handle:
        assert handle == 77

    assert events == [
        "check:test_dekker_reload_exiting:False",
        "signal:test_dekker_reload_timeout",
        "check:test_dekker_reload_exiting:True",
    ]


def test_did_05_single_instance_exits_when_exiting_still_false_after_signaling_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    ticks = iter([0.0, 10.5])

    def fake_create_mutex(*_args: Any) -> int:
        return 88

    def fake_is_set(name: str) -> bool:
        events.append(f"check:{name}")
        return False

    def fake_signal(name: str) -> None:
        events.append(f"signal:{name}")

    monkeypatch.setattr(si_mod.sys, "argv", ["yasb.exe", "--restart-wait"])
    monkeypatch.setattr(si_mod.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(si_mod, "CreateMutex", fake_create_mutex)
    monkeypatch.setattr(si_mod, "CloseHandle", _close_handle_ok)
    monkeypatch.setattr(si_mod, "GetLastError", lambda: si_mod.ERROR_ALREADY_EXISTS)
    monkeypatch.setattr(si_mod, "is_named_event_set", fake_is_set)
    monkeypatch.setattr(si_mod, "signal_named_event", fake_signal)

    with pytest.raises(SystemExit) as exit_info:
        with si_mod.single_instance_lock("test_timeout"):
            pass

    assert exit_info.value.code == 1
    assert events == [
        "check:test_timeout_reload_exiting",
        "signal:test_timeout_reload_timeout",
        "check:test_timeout_reload_exiting",
    ]


# ---------------------------------------------------------------------------
# DID-06: EventService broken signal never wipes healthy subscribers
# ---------------------------------------------------------------------------


def test_did_06_broken_event_signal_does_not_wipe_healthy_subscribers(qapp: QGuiApplication) -> None:
    bus = EventService.__wrapped__()

    class Receiver(QObject):
        sig = pyqtSignal(str)

    class BrokenSignal:
        def __eq__(self, other: object) -> bool:
            raise RuntimeError("wrapped C/C++ object has been deleted")

        def emit(self, *_args: object) -> None:
            raise RuntimeError("wrapped C/C++ object has been deleted")

    r1, r2, r3 = Receiver(), Receiver(), Receiver()
    seen: list[tuple[str, str]] = []

    def on_r1(val: str) -> None:
        seen.append(("r1", val))

    def on_r2(val: str) -> None:
        seen.append(("r2", val))

    s1, s2 = r1.sig, r2.sig
    s1.connect(on_r1)
    s2.connect(on_r2)

    broken = cast(Any, BrokenSignal())
    stale_broken = cast(Any, BrokenSignal())

    bus.register_event("ev", s1)
    bus.register_event("ev", s2)

    # Registering a broken signal must NOT drop healthy subscribers r1 and r2
    bus.register_event("ev", broken)
    registered = bus._registered_event_signals["ev"]
    assert any(s is s1 for s in registered)
    assert any(s is s2 for s in registered)
    assert any(s is broken for s in registered)

    # Unregistering the broken signal removes it by identity (`is`) and preserves r1 and r2
    bus.unregister_event("ev", broken)
    assert bus._registered_event_signals["ev"] == [s1, s2]

    # A stale broken entry in the list IS pruned when compared against a healthy signal
    bus._registered_event_signals["ev"].append(stale_broken)
    bus.unregister_event("ev", r3.sig)
    assert bus._registered_event_signals["ev"] == [s1, s2]

    # Emitting when a broken signal is in the list removes only the broken one and delivers to r1 and r2
    bus._registered_event_signals["ev"].insert(1, broken)
    bus.emit_event("ev", "ok")
    assert seen == [("r1", "ok"), ("r2", "ok")]
    assert bus._registered_event_signals["ev"] == [s1, s2]


# ---------------------------------------------------------------------------
# DID-07: Toast XML attribute escaping and revoke_activator OSError resilience
# ---------------------------------------------------------------------------


def test_did_07_toast_escapes_xml_attributes_and_default_launch_label(monkeypatch: pytest.MonkeyPatch) -> None:
    shown_xml: list[str] = []

    class FakeToaster:
        def show(self, notification: Any) -> None:
            shown_xml.append(notification.content.get_xml())

    class FakeManager:
        def create_toast_notifier(self, _app_id: str) -> FakeToaster:
            return FakeToaster()

    monkeypatch.setattr(toast.ToastNotificationManager, "get_default", staticmethod(lambda: FakeManager()))
    monkeypatch.setattr(toast, "get_app_identifier", lambda: "YASB")

    notifier = toast.ToastNotifier()
    notifier.show(
        icon_path=r'C:\Users\A&B\icons\"logo" <1>.png',
        title='Title & "Quotes" <tag>',
        message="Msg & <ok>",
        duration='short"&x',
        launch_url='https://example.com/?a=1&b="2"',
    )
    assert len(shown_xml) == 1
    xml_out = shown_xml[0]
    assert 'content="Download &amp; Install"' in xml_out
    assert "&amp;amp;" not in xml_out
    assert "a=1&amp;b=&quot;2&quot;" in xml_out
    assert "A&amp;B" in xml_out

    notifier.show(
        icon_path="icon.png",
        title="Action",
        message="Body",
        action='open&id="42"',
        launch_label='Open & "View"',
    )
    assert len(shown_xml) == 2
    assert 'launch="open&amp;id=&quot;42&quot;"' in shown_xml[1]
    assert 'arguments="open&amp;id=&quot;42&quot;"' in shown_xml[1]
    assert 'content="Open &amp; &quot;View&quot;"' in shown_xml[1]


def test_did_07_revoke_activator_clears_factory_first_and_logs_oserror(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    factory_during_revoke: list[Any] = []

    class FailingFactory:
        def _revoke_class(self) -> None:
            factory_during_revoke.append(toast._factory)
            raise OSError("COM revoke failed")

    monkeypatch.setattr(toast, "_factory", FailingFactory())
    with caplog.at_level(logging.WARNING):
        toast.revoke_activator()

    assert factory_during_revoke == [None]
    assert toast._factory is None
    assert "Failed to revoke toast notification activator" in caplog.text
    # Second call is a no-op
    toast.revoke_activator()


# ---------------------------------------------------------------------------
# DID-08: Atomic _write_template() in core/setup.py
# ---------------------------------------------------------------------------


def test_did_08_write_template_is_atomic_and_cleans_up_temp_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "layouts" / "bar.qml"
    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        replace_calls.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(setup_mod.os, "replace", spy_replace)
    setup_mod._write_template("Item {}\n", target)
    assert target.read_text(encoding="utf-8") == "Item {}\n"
    assert len(replace_calls) == 1
    assert replace_calls[0][1] == target and replace_calls[0][0] != target
    assert [p.name for p in target.parent.iterdir()] == ["bar.qml"]

    # On os.replace failure, target is NOT left truncated and temp file is removed
    failed_target = tmp_path / "themes" / "yasb.qml"

    def boom_replace(_src: Any, _dst: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(setup_mod.os, "replace", boom_replace)
    with pytest.raises(OSError, match="disk full"):
        setup_mod._write_template("Theme {}\n", failed_target)

    assert not failed_target.exists()
    assert list(failed_target.parent.iterdir()) == []


# ---------------------------------------------------------------------------
# DID-09: CLIUpdateHandler asset validation, timeout+certifi SSL, shell=False launch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_name",
    [
        'yasb-9.9.9" & calc & "-x64.msi',
        r"..\..\evil-x64.msi",
        "yasb-9.9.9|calc-x64.msi",
    ],
)
def test_did_09_cli_install_rejects_unsafe_asset_names(monkeypatch: pytest.MonkeyPatch, bad_name: str) -> None:
    handler = cli_mod.CLIUpdateHandler()

    def fail_download(*_args: Any) -> None:
        pytest.fail("download_yasb must not be called")

    def fail_popen(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("Popen must not be called")

    monkeypatch.setattr(handler, "download_yasb", fail_download)
    monkeypatch.setattr(cli_mod.subprocess, "Popen", fail_popen)

    rel = ReleaseInfo(
        version="9.9.9",
        changelog="",
        download_url="https://github.com/amnweb/yasb/releases/download/v9.9.9/yasb-9.9.9-x64.msi",
        asset_name=bad_name,
        asset_size=100,
        architecture="x64",
    )
    with pytest.raises(ValueError, match="Invalid installer filename"):
        handler.install(rel)


def test_did_09_cli_install_uses_shell_false_and_download_uses_timeout_and_certifi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handler = cli_mod.CLIUpdateHandler()
    popen_calls: list[tuple[Any, dict[str, Any]]] = []
    urlopen_kwargs: list[dict[str, Any]] = []
    payload = b"MSI-BYTES"

    class FakeResponse(io.BytesIO):
        def getheader(self, name: str) -> str | None:
            return str(len(payload)) if name == "Content-Length" else None

        def __enter__(self) -> FakeResponse:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

    def fake_urlopen(_url: str, **kwargs: Any) -> FakeResponse:
        urlopen_kwargs.append(kwargs)
        return FakeResponse(payload)

    def fake_popen(cmd: Any, **kw: Any) -> Mock:
        popen_calls.append((cmd, kw))
        return Mock()

    monkeypatch.setattr(cli_mod.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(cli_mod, "urlopen", fake_urlopen)
    monkeypatch.setattr(cli_mod, "_stop_yasb", lambda: None)
    monkeypatch.setattr(cli_mod.subprocess, "Popen", fake_popen)

    rel = ReleaseInfo(
        version="9.9.9",
        changelog="",
        download_url="https://github.com/amnweb/yasb/releases/download/v9.9.9/yasb-9.9.9-x64.msi",
        asset_name="yasb-9.9.9-x64.msi",
        asset_size=len(payload),
        architecture="x64",
    )
    with pytest.raises(SystemExit) as exit_info:
        handler.install(rel)

    assert exit_info.value.code == 0
    assert len(urlopen_kwargs) == 1
    assert urlopen_kwargs[0]["timeout"] == 30
    assert isinstance(urlopen_kwargs[0]["context"], ssl.SSLContext)

    assert len(popen_calls) == 1
    cmd, kw = popen_calls[0]
    assert not kw.get("shell", False)
    assert isinstance(cmd, list) and cmd[0] == "powershell.exe"
    assert kw["env"]["YASB_MSI_PATH"] == os.path.abspath(tmp_path / "yasb-9.9.9-x64.msi")
    assert kw["env"]["YASB_EXE_PATH"] == cli_mod.EXE_PATH
    assert kw["env"]["YASB_PID"] == str(os.getpid())
    assert kw["creationflags"] == (subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS)


# ---------------------------------------------------------------------------
# DID-10: addons/operations._stop_yasb_and_wait() bounds yasbc stop with timeout=10
# ---------------------------------------------------------------------------


def test_did_10_stop_yasb_and_wait_bounds_subprocess_and_handles_timeout_expired(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    run_calls: list[dict[str, Any]] = []

    def hanging_run(cmd: list[str], **kwargs: Any) -> Any:
        run_calls.append({"cmd": cmd, **kwargs})
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 0))

    def always_running(_name: str) -> bool:
        return True

    def already_stopped(_name: str) -> bool:
        return False

    ticks = iter([0.0, 16.0])
    monkeypatch.setattr(addons_ops.subprocess, "run", hanging_run)
    monkeypatch.setattr(addons_ops.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(addons_ops.time, "sleep", _noop_sleep)
    monkeypatch.setattr(addons_ops, "is_process_running", always_running)

    with caplog.at_level(logging.WARNING):
        with pytest.raises(OSError, match="YASB did not stop"):
            addons_ops._stop_yasb_and_wait()

    assert len(run_calls) == 1
    assert run_calls[0]["cmd"] == ["yasbc", "stop", "--silent"]
    assert run_calls[0]["timeout"] == 10
    assert "Timed out waiting for 'yasbc stop --silent'" in caplog.text

    # When TimeoutExpired occurs but yasb.exe has already exited, returns cleanly
    monkeypatch.setattr(addons_ops.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(addons_ops, "is_process_running", already_stopped)
    addons_ops._stop_yasb_and_wait()
