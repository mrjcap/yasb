# pyright: reportPrivateUsage=false

import io
import logging
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from typing import Any
from unittest.mock import Mock

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QGuiApplication

from core.services.power_menu import power_commands
from core.services.power_menu.power_commands import PowerOperations
from core.services.power_menu.session import PowerSession
from core.services.power_mode import power_mode_api as mode_api
from core.services.power_plan import power_plan_api as plan_api
from core.services.process import process as process_module
from core.services.process.process import Outcome, Process, _Handle
from core.utils.win32.bindings.kernel32 import SetEvent
from tests.support.qt import wait

PYTHON = sys.executable
BALANCED = "381b4222-f694-41f0-9685-ff5bb260df2e"
CUSTOM = "b60d10e3-b6df-4b8c-ac73-cc64ed772441"
HIGH_PERF = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"


def _python(code: str) -> list[str]:
    return [PYTHON, "-c", code]


def _until(condition: Callable[[], Any], timeout_ms: int = 5000) -> None:
    for _ in range(timeout_ms // 10):
        if condition():
            return
        wait(10)
    assert condition()


def _noop_line(_value: Any) -> None:
    return None


@pytest.fixture
def make_process(qapp: QGuiApplication) -> Iterator[Callable[..., Process]]:
    made: list[Process] = []

    def create(**settings: Any) -> Process:
        proc = Process()
        for name, value in settings.items():
            proc.setProperty(name, value)
        made.append(proc)
        return proc

    yield create
    for proc in made:
        if not sip.isdeleted(proc):
            sip.delete(proc)


@pytest.fixture
def reset_exit_command_guard() -> Iterator[None]:
    power_commands._pending_exit_cmd = None
    power_commands._exit_dispatched = False
    yield
    power_commands._pending_exit_cmd = None
    power_commands._exit_dispatched = False


# --- BUG-18-01: _Handle.attach() kill OSError & _start() pipe/reap cleanup ---


def test_bug_18_01_attach_kill_oserror_does_not_leak_or_abort_start(monkeypatch: pytest.MonkeyPatch) -> None:
    stdout = io.BytesIO(b"")
    stderr = io.BytesIO(b"")
    waited: list[float | None] = []
    poll_state = {"done": False}

    class FakePopen:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.stdout = stdout
            self.stderr = stderr

        def kill(self) -> None:
            raise PermissionError("Access is denied during process teardown")

        def wait(self, timeout: float | None = None) -> int:
            waited.append(timeout)
            poll_state["done"] = True
            return 0

        def poll(self) -> int | None:
            return 0 if poll_state["done"] else None

    monkeypatch.setattr(process_module.subprocess, "Popen", FakePopen)
    handle = _Handle()
    handle.stop("Stopped")
    settings: dict[str, Any] = {
        "command": ["fake"],
        "shell": False,
        "workingDirectory": "",
        "format": "text",
        "encoding": "",
        "timeout": 0,
    }
    outcome = process_module._start(settings, handle, _noop_line)

    assert outcome.exit_code == 0
    assert outcome.error == "Stopped"
    assert waited == [None]
    assert stdout.closed
    assert stderr.closed


def test_bug_18_01_reader_start_failure_reaps_process_and_closes_pipes(monkeypatch: pytest.MonkeyPatch) -> None:
    stdout = io.BytesIO(b"")
    stderr = io.BytesIO(b"")
    killed = False
    waited = False

    class FakePopen:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.stdout = stdout
            self.stderr = stderr

        def kill(self) -> None:
            nonlocal killed
            killed = True

        def poll(self) -> int | None:
            return 0 if waited else None

        def wait(self, timeout: float | None = None) -> int:
            nonlocal waited
            waited = True
            return 1

    class FailingThread:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

        def is_alive(self) -> bool:
            return False

    monkeypatch.setattr(process_module.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(process_module.threading, "Thread", FailingThread)
    handle = _Handle()
    settings: dict[str, Any] = {
        "command": ["fake"],
        "shell": False,
        "workingDirectory": "",
        "format": "text",
        "encoding": "",
        "timeout": 0,
    }
    with pytest.raises(RuntimeError, match="can't start new thread"):
        process_module._start(settings, handle, _noop_line)

    assert killed
    assert waited
    assert stdout.closed
    assert stderr.closed


# --- BUG-18-02: No post-done line delivery & grandchild pipe cancellation/closing ---


def test_bug_18_02_on_line_after_on_done_is_dropped(make_process: Callable[..., Process]) -> None:
    proc = make_process(command=["echo"], format="jsonLines")
    received: list[Any] = []
    proc.received.connect(received.append)

    proc._run_number = 1
    proc._handle = _Handle()
    proc._on_done(1, "jsonLines", Outcome(2, "Exited with code 2", "", "boom"))
    assert not proc.property("running")
    assert proc.property("error") == "Exited with code 2"

    # Late queued line arriving after _on_done must not mutate state, clear error, or emit received
    proc._on_line(1, "jsonLines", {"late": True})
    assert received == []
    assert proc.property("data") is None
    assert proc.property("error") == "Exited with code 2"
    assert not proc.property("running")


def test_bug_18_02_grandchild_holding_pipes_cancels_readers_and_closes_pipes(
    make_process: Callable[..., Process], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(process_module, "DRAIN_SECONDS", 0.1)
    created_pipes: list[Any] = []
    real_popen = subprocess.Popen

    def spy_popen(*args: Any, **kwargs: Any) -> Any:
        p = real_popen(*args, **kwargs)
        created_pipes.extend([p.stdout, p.stderr])
        return p

    monkeypatch.setattr(process_module.subprocess, "Popen", spy_popen)

    grandchild_code = "import time; time.sleep(2.0); print('late-grandchild', flush=True)"
    parent_code = (
        "import subprocess, sys\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild_code!r}], stdout=sys.stdout, stderr=sys.stderr)\n"
        "print('parent-line', flush=True)\n"
    )
    proc = make_process(command=_python(parent_code), format="lines")
    received: list[Any] = []
    finished: list[int] = []
    proc.received.connect(received.append)
    proc.finished.connect(finished.append)

    started = time.monotonic()
    proc.run()
    _until(lambda: bool(finished), timeout_ms=4000)
    elapsed = time.monotonic() - started

    assert elapsed < 1.8
    assert not proc.property("running")
    assert "parent-line" in received
    assert len(created_pipes) == 2
    assert all(pipe is not None and pipe.closed for pipe in created_pipes)


# --- BUG-18-03: Re-entrant run() inside _on_done does not arm timer while running ---


def test_bug_18_03_reentrant_run_in_on_done_does_not_arm_timer(
    make_process: Callable[..., Process], monkeypatch: pytest.MonkeyPatch
) -> None:
    started_threads: list[Any] = []

    class DummyThread:
        def __init__(self, target: Any, args: tuple[Any, ...], daemon: bool = True) -> None:
            self.target = target
            self.args = args

        def start(self) -> None:
            started_threads.append(self.args)

    monkeypatch.setattr(process_module.threading, "Thread", DummyThread)
    before_signals = set(process_module._running)
    try:
        proc = make_process(command=["echo", "hi"], interval=60000, active=True)
        proc.run()
        assert len(started_threads) == 1
        assert proc._run_number == 1

        proc.finished.connect(proc.run)
        proc._on_done(1, "text", Outcome(0, "", "hi"))

        assert len(started_threads) == 2
        assert proc._run_number == 2
        assert proc.property("running")
        assert not proc._timer.isActive()
    finally:
        for sig in list(process_module._running - before_signals):
            process_module._running.discard(sig)
            sig.deleteLater()
        wait(20)


def test_bug_18_03_change_interval_in_on_done_slot_not_clobbered(make_process: Callable[..., Process]) -> None:
    proc = make_process(command=["echo", "hi"], interval=60000, active=True)
    proc._timer.stop()
    proc._run_number = 1
    proc._handle = _Handle()

    def on_finished(_code: int) -> None:
        proc.setProperty("interval", 5000)

    proc.finished.connect(on_finished)
    proc._on_done(1, "text", Outcome(0, "", "hi"))
    assert proc._timer.isActive()
    # change_setting armed an immediate 0ms timer; _on_done must not overwrite it with 5000ms
    assert proc._timer.interval() == 0
    proc._timer.stop()


# --- BUG-18-04: Re-entrant deletion during synchronous signal emits ---


def test_bug_18_04_reentrant_delete_during_signals_raises_no_runtime_error(qapp: QGuiApplication) -> None:
    # 1. Delete inside _on_done -> changed
    proc1 = Process()
    proc1.setProperty("interval", 5000)
    proc1.setProperty("active", True)
    proc1._run_number = 1
    proc1._handle = _Handle()
    finished_called: list[int] = []
    proc1.finished.connect(finished_called.append)
    proc1.changed.connect(lambda: sip.delete(proc1))
    proc1._on_done(1, "text", Outcome(0, "", "ok"))
    assert sip.isdeleted(proc1)
    assert finished_called == []

    # 2. Delete inside _on_done -> finished (before timer.start)
    proc2 = Process()
    proc2.setProperty("interval", 5000)
    proc2.setProperty("active", True)
    proc2._run_number = 1
    proc2._handle = _Handle()

    def delete_proc2(_code: int) -> None:
        sip.delete(proc2)

    proc2.finished.connect(delete_proc2)
    proc2._on_done(1, "text", Outcome(0, "", "ok"))
    assert sip.isdeleted(proc2)

    # 3. Delete inside _on_line -> changed (before received.emit)
    proc3 = Process()
    proc3.setProperty("format", "lines")
    proc3._run_number = 1
    proc3._handle = _Handle()
    received_called: list[Any] = []
    proc3.received.connect(received_called.append)
    proc3.changed.connect(lambda: sip.delete(proc3))
    proc3._on_line(1, "lines", "hello")
    assert sip.isdeleted(proc3)
    assert received_called == []

    # 4. Delete inside change_setting -> settingsChanged (before _timer.start)
    proc4 = Process()
    proc4.settingsChanged.connect(lambda: sip.delete(proc4))
    proc4.setProperty("interval", 5000)
    assert sip.isdeleted(proc4)


# --- BUG-18-05: Format snapshot consistency across mid-run setting changes ---


def test_bug_18_05_format_mutation_mid_run_uses_snapshotted_format(make_process: Callable[..., Process]) -> None:
    # text run mutated to json mid-run must not clobber previous _data with None
    proc = make_process(command=["echo"], format="text")
    proc._data = {"kept": 1}
    proc._run_number = 1
    proc._handle = _Handle()
    proc.setProperty("format", "json")
    proc._on_done(1, "text", Outcome(0, "", "plain text", "", None))
    assert proc.property("output") == "plain text"
    assert proc.property("data") == {"kept": 1}

    # lines run mutated to jsonLines then text mid-run must write line to _output and preserve it on done
    proc2 = make_process(command=["echo"], format="lines")
    proc2._data = {"kept": 2}
    proc2._run_number = 1
    proc2._handle = _Handle()
    proc2.setProperty("format", "jsonLines")
    proc2._on_line(1, "lines", "streamed-line")
    assert proc2.property("output") == "streamed-line"
    assert proc2.property("data") == {"kept": 2}

    proc2.setProperty("format", "text")
    proc2._on_done(1, "lines", Outcome(0, "", ""))
    assert proc2.property("output") == "streamed-line"


# --- BUG-18-06: Non-text codecs, deeply nested JSON RecursionError, and reader exception never deadlock ---


@pytest.mark.parametrize("encoding", ["hex", "base64", "zlib", "rot_13"])
def test_bug_18_06_non_text_codecs_rejected_upfront(make_process: Callable[..., Process], encoding: str) -> None:
    proc = make_process(command=_python("print('x' * 16384)"), encoding=encoding, timeout=0)
    failed: list[str] = []
    proc.failed.connect(failed.append)
    proc.run()
    _until(lambda: bool(failed))
    assert failed == [f"Unknown encoding {encoding}"]
    assert not proc.property("running")


@pytest.mark.parametrize("depth", [2500, 60000])
def test_bug_18_06_deeply_nested_json_lines_does_not_deadlock(make_process: Callable[..., Process], depth: int) -> None:
    # Emits deeply nested JSON (> 12 KB) that triggers depth cap or RecursionError in json.loads() with timeout=0
    code = f"print('[' * {depth} + ']' * {depth}, flush=True); print('{{\"ok\": 1}}', flush=True)"
    proc = make_process(command=_python(code), format="jsonLines", timeout=0)
    finished: list[int] = []
    received: list[Any] = []
    proc.finished.connect(finished.append)
    proc.received.connect(received.append)
    proc.run()
    _until(lambda: bool(finished), timeout_ms=5000)
    assert finished == [0]
    assert received == [{"ok": 1}]
    assert not proc.property("running")


def test_bug_18_06_deeply_nested_json_whole_output_reports_error(make_process: Callable[..., Process]) -> None:
    code = "print('[' * 2500 + ']' * 2500)"
    proc = make_process(command=_python(code), format="json", timeout=0)
    failed: list[str] = []
    proc.failed.connect(failed.append)
    proc.run()
    _until(lambda: bool(failed), timeout_ms=5000)
    assert failed[0].startswith("The output is not JSON:")
    assert not proc.property("running")


def test_bug_18_06_reader_exception_stops_child_without_deadlock(
    make_process: Callable[..., Process], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_decode(data: bytes, _encoding: str) -> str:
        if data:
            raise RuntimeError("reader decode boom")
        return ""

    monkeypatch.setattr(process_module, "decode", broken_decode)
    # Writes far more than the 4 KB Windows pipe buffer with timeout=0
    proc = make_process(
        command=_python("import sys; sys.stdout.write('x\\n' * 10000); sys.stdout.flush()"),
        format="lines",
        timeout=0,
    )
    failed: list[str] = []
    proc.failed.connect(failed.append)
    proc.run()
    _until(lambda: bool(failed), timeout_ms=5000)
    assert failed == ["reader decode boom"]
    assert not proc.property("running")


# --- BUG-18-07: kill()-then-run() restart queueing & _halt() shutdown timer safety ---


def test_bug_18_07_kill_then_run_starts_replacement_command(make_process: Callable[..., Process]) -> None:
    proc = make_process(command=_python("import time; time.sleep(30)"))
    failed: list[str] = []
    finished: list[int] = []
    proc.failed.connect(failed.append)
    proc.finished.connect(finished.append)

    proc.run()
    _until(lambda: proc._handle is not None and proc._handle.process is not None)

    proc.kill()
    proc.setProperty("command", _python("print('restarted-ok')"))
    proc.run()

    _until(lambda: bool(finished), timeout_ms=5000)
    assert failed == ["Stopped"]
    assert finished == [0]
    assert proc.property("output") == "restarted-ok"
    assert not proc.property("running")


def test_bug_18_07_second_kill_cancels_pending_restart(make_process: Callable[..., Process]) -> None:
    proc = make_process(command=_python("import time; time.sleep(30)"))
    failed: list[str] = []
    finished: list[int] = []
    proc.failed.connect(failed.append)
    proc.finished.connect(finished.append)

    proc.run()
    _until(lambda: proc._handle is not None and proc._handle.process is not None)

    proc.kill()
    proc.setProperty("command", _python("print('should-not-run')"))
    proc.run()
    proc.kill()

    _until(lambda: bool(failed), timeout_ms=5000)
    wait(100)
    assert failed == ["Stopped"]
    assert finished == []
    assert proc.property("output") == ""
    assert not proc.property("running")


def test_bug_18_07_halt_stops_timer_and_blocks_post_shutdown_runs(
    make_process: Callable[..., Process], monkeypatch: pytest.MonkeyPatch
) -> None:
    spawned: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def record_thread(*args: Any, **kwargs: Any) -> Any:
        spawned.append((args, kwargs))
        return Mock()

    monkeypatch.setattr(process_module.threading, "Thread", record_thread)
    proc = make_process(command=["echo", "hi"], interval=50, active=True)
    proc._timer.start(50)
    assert proc._timer.isActive()

    proc._halt()
    assert not proc._timer.isActive()
    assert proc._halted

    proc.run()
    proc._tick()
    proc.setProperty("interval", 25)
    wait(80)
    assert spawned == []
    assert not proc._timer.isActive()


# --- BUG-18-08: Self-induced registry watch does not erase selectPlan error or trigger redundant refresh ---


def test_bug_18_08_self_watch_during_and_after_select_preserves_error(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs: list[tuple[Callable[[], object], Callable[[object, str], None]]] = []
    events: list[int] = []

    def schedule(work: Callable[[], object], done: Callable[[object, str], None], _failure: str) -> None:
        jobs.append((work, done))

    key = Mock(handle=1)

    def watch(_key: int, _subtree: bool, _flags: int, event: int, _async: bool) -> int:
        events.append(event)
        return 0

    plans: list[plan_api.Plan] = [{"id": BALANCED, "name": "Balanced"}, {"id": CUSTOM, "name": "Quiet Studio"}]
    monkeypatch.setattr(plan_api.winreg, "OpenKey", Mock(return_value=key))
    monkeypatch.setattr(plan_api, "RegNotifyChangeKeyValue", watch)
    monkeypatch.setattr(plan_api, "run_in_worker", schedule)

    power = plan_api.PowerPlans()
    try:
        # Complete initial refresh
        assert len(jobs) == 1
        jobs[0][1](plan_api.Snapshot(plans, BALANCED), "")
        assert power.property("activeId") == BALANCED

        # Select CUSTOM; while selectPlan is in flight, registry watcher fires from PowerSetActiveScheme
        power.selectPlan(CUSTOM)
        assert len(jobs) == 2
        assert len(events) == 1 and SetEvent(events[0])
        wait(30)

        # Policy snapped active plan back to BALANCED; _select_plan returned fresh Snapshot(plans, BALANCED)
        jobs[1][1](plan_api.Snapshot(plans, BALANCED), "")
        assert power.property("error") == "Windows did not activate the selected power plan."
        assert not power.property("loading")
        # No redundant third _read_plans worker launched
        assert len(jobs) == 2

        # Even if a delayed watch notification arrives after _receive with the same active plan, error persists
        assert SetEvent(events[0])
        wait(30)
        assert len(jobs) == 3
        assert power.property("error") == "Windows did not activate the selected power plan."
        jobs[2][1](plan_api.Snapshot(plans, BALANCED), "")
        assert power.property("error") == "Windows did not activate the selected power plan."

        # Genuine external plan change clears the stale error
        assert SetEvent(events[0])
        wait(30)
        assert len(jobs) == 4
        jobs[3][1](plan_api.Snapshot(plans, CUSTOM), "")
        assert power.property("activeId") == CUSTOM
        assert power.property("error") == ""
    finally:
        sip.delete(power)


# --- BUG-18-09: PowerPlans._receive() re-entrant selectPlan ordering & deletion safety ---


def test_bug_18_09_reentrant_select_in_changed_not_overwritten_by_stale_chosen(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs: list[tuple[Callable[[], object], Callable[[object, str], None]]] = []
    selected: list[str] = []

    def schedule(work: Callable[[], object], done: Callable[[object, str], None], _failure: str) -> None:
        jobs.append((work, done))

    plans: list[plan_api.Plan] = [
        {"id": BALANCED, "name": "Balanced"},
        {"id": CUSTOM, "name": "Quiet Studio"},
        {"id": HIGH_PERF, "name": "High Performance"},
    ]

    def fake_select(plan_id: str) -> plan_api.Snapshot:
        selected.append(plan_id)
        return plan_api.Snapshot(plans, plan_id)

    monkeypatch.setattr(plan_api, "run_in_worker", schedule)
    monkeypatch.setattr(plan_api, "_select_plan", fake_select)
    monkeypatch.setattr(plan_api.winreg, "OpenKey", Mock(side_effect=OSError))

    power = plan_api.PowerPlans()
    try:
        # Buffer stale PLAN_B while initial refresh is in flight
        power.selectPlan(CUSTOM)
        triggered = False

        def on_changed() -> None:
            nonlocal triggered
            if not triggered and not power.property("loading"):
                triggered = True
                power.selectPlan(HIGH_PERF)

        power.changed.connect(on_changed)
        jobs[0][1](plan_api.Snapshot(plans, BALANCED), "")

        assert len(jobs) == 2
        assert power._chosen_id == ""
        work, done = jobs[1]
        done(work(), "")
        assert selected == [HIGH_PERF]
        assert power.property("activeId") == HIGH_PERF
        assert len(jobs) == 2
    finally:
        sip.delete(power)


def test_bug_18_09_reentrant_delete_during_receive_signals_safe(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs: list[tuple[Callable[[], object], Callable[[object, str], None]]] = []

    def schedule(work: Callable[[], object], done: Callable[[object, str], None], _failure: str) -> None:
        jobs.append((work, done))

    monkeypatch.setattr(plan_api, "run_in_worker", schedule)
    monkeypatch.setattr(plan_api.winreg, "OpenKey", Mock(side_effect=OSError))
    plans: list[plan_api.Plan] = [{"id": BALANCED, "name": "Balanced"}, {"id": CUSTOM, "name": "Quiet Studio"}]

    # Delete inside plansChanged
    p1 = plan_api.PowerPlans()
    changed_fired: list[bool] = []
    p1.changed.connect(lambda: changed_fired.append(True))
    p1.plansChanged.connect(lambda: sip.delete(p1))
    jobs[-1][1](plan_api.Snapshot(plans, BALANCED), "")
    assert sip.isdeleted(p1)
    assert changed_fired == []

    # Delete inside changed (with buffered chosen plan)
    p2 = plan_api.PowerPlans()
    p2.selectPlan(CUSTOM)
    p2.changed.connect(lambda: sip.delete(p2))
    jobs[-1][1](plan_api.Snapshot(plans, BALANCED), "")
    assert sip.isdeleted(p2)


# --- BUG-18-10: PowerPlans loading never wedges when Thread.start() raises RuntimeError ---


def test_bug_18_10_power_plans_recovers_from_thread_start_failure(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(plan_api.winreg, "OpenKey", Mock(side_effect=OSError))
    fail = True
    jobs: list[tuple[Callable[[], object], Callable[[object, str], None]]] = []

    def flaky_worker(work: Callable[[], object], done: Callable[[object, str], None], _failure: str) -> None:
        if fail:
            raise RuntimeError("can't start new thread")
        jobs.append((work, done))

    monkeypatch.setattr(plan_api, "run_in_worker", flaky_worker)
    plans: list[plan_api.Plan] = [{"id": BALANCED, "name": "Balanced"}, {"id": CUSTOM, "name": "Quiet Studio"}]

    power = plan_api.PowerPlans()
    try:
        assert not power.property("loading")
        assert power.property("error") == "Could not read Windows power plans."

        # Recovers on next refresh
        fail = False
        power.refresh()
        assert len(jobs) == 1
        jobs[0][1](plan_api.Snapshot(plans, BALANCED), "")
        assert power.property("activeId") == BALANCED

        # Thread start failure during selectPlan also rolls back cleanly
        fail = True
        power.selectPlan(CUSTOM)
        assert not power.property("loading")
        assert power.property("error") == "Could not change the power plan."

        fail = False
        power.selectPlan(CUSTOM)
        assert len(jobs) == 2
        jobs[1][1](plan_api.Snapshot(plans, CUSTOM), "")
        assert power.property("activeId") == CUSTOM
        assert power.property("error") == ""
    finally:
        sip.delete(power)


# --- BUG-18-11: PowerModes buffers concurrent setMode() and refresh() calls ---


def test_bug_18_11_power_modes_buffers_early_and_rapid_ac_dc_changes(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs: list[tuple[Callable[[], object], Callable[[object, str], None]]] = []
    applied: list[tuple[str, str]] = []
    state = {"ac": "balanced", "dc": "balanced"}

    def schedule(work: Callable[[], object], done: Callable[[object, str], None], _failure: str) -> None:
        jobs.append((work, done))

    def fake_set(mode_id: str, source: str) -> mode_api._Modes:
        applied.append((source, mode_id))
        state[source] = mode_id
        return mode_api._Modes(supported=True, ac_id=state["ac"], dc_id=state["dc"])

    monkeypatch.setattr(mode_api, "run_in_worker", schedule)
    monkeypatch.setattr(mode_api, "_set_mode", fake_set)

    modes = mode_api.PowerModes()
    try:
        # Startup refresh in flight (_state.supported is still False): queue AC and DC modes
        assert modes.property("loading")
        modes.setMode("performance", "ac")
        modes.setMode("efficiency", "dc")
        modes.setMode("balanced", "dc")  # latest DC choice wins
        assert len(jobs) == 1

        # Complete startup refresh -> drains AC first
        jobs[0][1](mode_api._Modes(supported=True, ac_id="balanced", dc_id="performance"), "")
        assert len(jobs) == 2
        work, done = jobs[1]
        done(work(), "")

        # Drains DC next
        assert len(jobs) == 3
        work, done = jobs[2]
        done(work(), "")

        assert applied == [("ac", "performance"), ("dc", "balanced")]
        assert modes.property("acModeId") == "performance"
        assert modes.property("dcModeId") == "balanced"
        assert not modes.property("loading")

        # Refresh queued while another refresh is in flight is not dropped
        modes.refresh()
        modes.refresh()
        assert len(jobs) == 4
        jobs[3][1](mode_api._Modes(supported=True, ac_id="performance", dc_id="balanced"), "")
        assert len(jobs) == 5
        jobs[4][1](mode_api._Modes(supported=True, ac_id="efficiency", dc_id="balanced"), "")
        assert modes.property("acModeId") == "efficiency"
    finally:
        sip.delete(modes)


def test_bug_18_11_power_modes_reentrant_changed_slot_and_delete(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs: list[tuple[Callable[[], object], Callable[[object, str], None]]] = []
    applied: list[tuple[str, str]] = []

    def schedule(work: Callable[[], object], done: Callable[[object, str], None], _failure: str) -> None:
        jobs.append((work, done))

    def fake_set(mode_id: str, source: str) -> mode_api._Modes:
        applied.append((source, mode_id))
        return mode_api._Modes(supported=True, ac_id=mode_id if source == "ac" else "balanced", dc_id=mode_id)

    monkeypatch.setattr(mode_api, "run_in_worker", schedule)
    monkeypatch.setattr(mode_api, "_set_mode", fake_set)

    # Re-entrant slot overrides DC with newer choice while keeping buffered AC
    modes = mode_api.PowerModes()
    try:
        modes.setMode("performance", "ac")
        modes.setMode("efficiency", "dc")
        fired = False

        def on_changed() -> None:
            nonlocal fired
            if not fired and not modes.property("loading"):
                fired = True
                modes.setMode("balanced", "dc")

        modes.changed.connect(on_changed)
        jobs[0][1](mode_api._Modes(supported=True, ac_id="balanced", dc_id="performance"), "")
        assert len(jobs) == 2
        w1, d1 = jobs[1]
        d1(w1(), "")
        assert len(jobs) == 3
        w2, d2 = jobs[2]
        d2(w2(), "")
        assert applied == [("dc", "balanced"), ("ac", "performance")]
    finally:
        sip.delete(modes)

    # Re-entrant delete during changed does not raise
    modes2 = mode_api.PowerModes()
    modes2.setMode("performance", "ac")
    modes2.changed.connect(lambda: sip.delete(modes2))
    jobs[-1][1](mode_api._Modes(supported=True, ac_id="balanced", dc_id="balanced"), "")
    assert sip.isdeleted(modes2)


# --- BUG-18-12: PowerModes loading never wedges when Thread.start() raises RuntimeError ---


def test_bug_18_12_power_modes_recovers_from_thread_start_failure(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    fail = True
    jobs: list[tuple[Callable[[], object], Callable[[object, str], None]]] = []

    def flaky_worker(work: Callable[[], object], done: Callable[[object, str], None], _failure: str) -> None:
        if fail:
            raise RuntimeError("can't start new thread")
        jobs.append((work, done))

    monkeypatch.setattr(mode_api, "run_in_worker", flaky_worker)
    modes = mode_api.PowerModes()
    try:
        assert not modes.property("loading")
        assert modes.property("error") == "Could not read Windows power modes."

        fail = False
        modes.refresh()
        assert len(jobs) == 1
        jobs[0][1](mode_api._Modes(supported=True, ac_id="balanced", dc_id="balanced"), "")
        assert modes.property("supported")

        fail = True
        modes.setMode("performance", "ac")
        assert not modes.property("loading")
        assert modes.property("error") == "Could not change the power mode."

        fail = False
        modes.setMode("performance", "ac")
        assert len(jobs) == 2
        jobs[1][1](mode_api._Modes(supported=True, ac_id="performance", dc_id="balanced"), "")
        assert modes.property("acModeId") == "performance"
        assert modes.property("error") == ""
    finally:
        sip.delete(modes)


# --- BUG-18-13: PowerOperations.sleep() privilege verification & removal of broken rundll32 fallback ---


def test_bug_18_13_sleep_rejects_not_all_assigned_and_never_calls_rundll32(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    closed: list[int] = []
    suspend_calls: list[tuple[bool, bool, bool]] = []
    popen_calls: list[Any] = []

    def fake_open(_proc: int, _access: int) -> int:
        return 42

    def fake_enable(_token: int, _name: str) -> bool:
        return True

    def fake_suspend(hibernate: bool, force: bool, wakeup_disabled: bool) -> int:
        suspend_calls.append((hibernate, force, wakeup_disabled))
        return 1

    def fake_popen(*args: Any, **_kwargs: Any) -> Any:
        popen_calls.append(args)
        return Mock()

    monkeypatch.setattr(power_commands, "GetCurrentProcess", lambda: 11)
    monkeypatch.setattr(power_commands, "OpenProcessToken", fake_open)
    monkeypatch.setattr(power_commands, "enable_token_privilege", fake_enable)
    monkeypatch.setattr(power_commands, "GetLastError", lambda: 1300)  # ERROR_NOT_ALL_ASSIGNED
    monkeypatch.setattr(power_commands, "CloseHandle", closed.append)
    monkeypatch.setattr(power_commands, "SetSuspendState", fake_suspend)
    monkeypatch.setattr(power_commands.subprocess, "Popen", fake_popen)

    with caplog.at_level(logging.ERROR):
        PowerOperations().sleep()

    assert closed == [42]
    assert suspend_calls == []
    assert popen_calls == []
    assert "SeShutdownPrivilege" in caplog.text


def test_bug_18_13_sleep_calls_set_suspend_state_false_false_false_and_logs_failures(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    closed: list[int] = []
    suspend_calls: list[tuple[bool, bool, bool]] = []
    popen_calls: list[Any] = []
    errors = iter([0, 5])  # ERROR_SUCCESS for AdjustTokenPrivileges, ACCESS_DENIED for SetSuspendState

    def fake_open(_proc: int, _access: int) -> int:
        return 99

    def fake_enable(_token: int, _name: str) -> bool:
        return True

    def fake_suspend(hibernate: bool, force: bool, wakeup_disabled: bool) -> int:
        suspend_calls.append((hibernate, force, wakeup_disabled))
        return 0

    def fake_popen(*args: Any, **_kwargs: Any) -> Any:
        popen_calls.append(args)
        return Mock()

    monkeypatch.setattr(power_commands, "GetCurrentProcess", lambda: 11)
    monkeypatch.setattr(power_commands, "OpenProcessToken", fake_open)
    monkeypatch.setattr(power_commands, "enable_token_privilege", fake_enable)
    monkeypatch.setattr(power_commands, "GetLastError", lambda: next(errors))
    monkeypatch.setattr(power_commands, "CloseHandle", closed.append)
    monkeypatch.setattr(power_commands, "SetSuspendState", fake_suspend)
    monkeypatch.setattr(power_commands.subprocess, "Popen", fake_popen)

    with caplog.at_level(logging.ERROR):
        PowerOperations().sleep()

    assert suspend_calls == [(False, False, False)]
    assert closed == [99]
    assert popen_calls == []
    assert "Sleep operation failed" in caplog.text


def test_bug_18_13_sleep_open_token_failure_logs_without_rundll32(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    popen_calls: list[Any] = []

    def fake_open(_proc: int, _access: int) -> int | None:
        return None

    def fake_popen(*args: Any, **_kwargs: Any) -> Any:
        popen_calls.append(args)
        return Mock()

    monkeypatch.setattr(power_commands, "GetCurrentProcess", lambda: 11)
    monkeypatch.setattr(power_commands, "OpenProcessToken", fake_open)
    monkeypatch.setattr(power_commands, "GetLastError", lambda: 5)
    monkeypatch.setattr(power_commands.subprocess, "Popen", fake_popen)

    with caplog.at_level(logging.ERROR):
        PowerOperations().sleep()

    assert popen_calls == []
    assert "open process token" in caplog.text


# --- BUG-18-14: Single exit power action guard, fallback dispatch, direct LockWorkStation, hibernate OSError ---


class _FakeApp(QObject):
    aboutToQuit = pyqtSignal()


def test_bug_18_14_deduplicates_exit_actions_across_sessions(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, reset_exit_command_guard: None
) -> None:
    fake_app = _FakeApp()
    popen_calls: list[list[str]] = []
    exits: list[bool] = []

    def fake_popen(cmd: Sequence[str], **_kwargs: Any) -> Any:
        popen_calls.append(list(cmd))
        return Mock()

    monkeypatch.setattr(power_commands.QCoreApplication, "instance", staticmethod(lambda: fake_app))
    monkeypatch.setattr(power_commands.QCoreApplication, "closingDown", staticmethod(lambda: False))
    monkeypatch.setattr(power_commands, "stop_cli_server", lambda: None)
    monkeypatch.setattr(power_commands, "exit_application", lambda: exits.append(True))
    monkeypatch.setattr(power_commands.subprocess, "Popen", fake_popen)

    bar1 = PowerSession()
    bar2 = PowerSession()
    bar1.run("restart")
    bar2.run("shutdown")
    bar1.run("force_shutdown")

    # Only the first exit command armed exit_application
    assert exits == [True]
    assert popen_calls == []

    # DID-02 (C1-3): aboutToQuit does NOT spawn shutdown prematurely; run_pending_exit_command() dispatches once post-teardown
    fake_app.aboutToQuit.emit()
    assert popen_calls == []
    power_commands.run_pending_exit_command()
    assert popen_calls == [["shutdown", "/r", "/t", "0"]]
    # Calling again never double-dispatches
    power_commands.run_pending_exit_command()
    assert popen_calls == [["shutdown", "/r", "/t", "0"]]
    sip.delete(bar1)
    sip.delete(bar2)
    sip.delete(fake_app)


def test_bug_18_14_runs_exit_command_on_fallback_when_no_app_or_cli_stop_fails(
    monkeypatch: pytest.MonkeyPatch, reset_exit_command_guard: None
) -> None:
    popen_calls: list[list[str]] = []
    exits: list[bool] = []

    def fake_popen(cmd: Sequence[str], **_kwargs: Any) -> Any:
        popen_calls.append(list(cmd))
        return Mock()

    monkeypatch.setattr(power_commands.QCoreApplication, "instance", staticmethod(lambda: None))
    monkeypatch.setattr(power_commands, "stop_cli_server", Mock(side_effect=RuntimeError("pipe error")))
    monkeypatch.setattr(power_commands, "exit_application", lambda: exits.append(True))
    monkeypatch.setattr(power_commands.subprocess, "Popen", fake_popen)

    PowerOperations().signout()

    assert popen_calls == [["shutdown", "/l"]]
    assert exits == [True]


def test_bug_18_14_exit_application_exception_dispatches_fallback_once(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch, reset_exit_command_guard: None
) -> None:
    fake_app = _FakeApp()
    popen_calls: list[list[str]] = []

    def fake_popen(cmd: Sequence[str], **_kwargs: Any) -> Any:
        popen_calls.append(list(cmd))
        return Mock()

    monkeypatch.setattr(power_commands.QCoreApplication, "instance", staticmethod(lambda: fake_app))
    monkeypatch.setattr(power_commands.QCoreApplication, "closingDown", staticmethod(lambda: False))
    monkeypatch.setattr(power_commands, "stop_cli_server", lambda: None)
    monkeypatch.setattr(power_commands, "exit_application", Mock(side_effect=RuntimeError("exit failed")))
    monkeypatch.setattr(power_commands.subprocess, "Popen", fake_popen)

    PowerOperations().force_restart()
    assert popen_calls == [["shutdown", "/r", "/f", "/t", "0"]]
    # Even if aboutToQuit still fires later, command is not executed twice
    fake_app.aboutToQuit.emit()
    assert popen_calls == [["shutdown", "/r", "/f", "/t", "0"]]
    sip.delete(fake_app)


def test_bug_18_14_lock_uses_user32_and_hibernate_handles_oserror(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    popen_calls: list[Any] = []
    lock_mock = Mock(side_effect=[1, 0])
    fake_user32 = Mock(LockWorkStation=lock_mock)

    def fake_popen(*args: Any, **_kwargs: Any) -> Any:
        popen_calls.append(args)
        return Mock()

    monkeypatch.setattr(power_commands, "user32", fake_user32)
    monkeypatch.setattr(power_commands, "GetLastError", lambda: 5)
    monkeypatch.setattr(power_commands.subprocess, "Popen", fake_popen)

    ops = PowerOperations()
    ops.lock()
    assert lock_mock.call_count == 1
    assert popen_calls == []

    with caplog.at_level(logging.ERROR):
        ops.lock()
    assert lock_mock.call_count == 2
    assert "Lock workstation failed" in caplog.text

    monkeypatch.setattr(power_commands.subprocess, "Popen", Mock(side_effect=OSError("no shutdown.exe")))
    with caplog.at_level(logging.ERROR):
        ops.hibernate()
    assert "Failed to hibernate" in caplog.text
