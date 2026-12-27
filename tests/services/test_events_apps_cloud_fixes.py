# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

"""Regression tests for Track 10 formal-verification fixes (T10-1 .. T10-7)."""

from __future__ import annotations

import json
import os
import threading
import winreg
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, QObject, pyqtSignal
from PyQt6.QtGui import QGuiApplication

import cli as cli_mod
from core.bar import hotkeys as hotkeys_mod
from core.bar.hotkeys import WidgetHotkeys
from core.cloud import autobackup, state
from core.cloud import cli as cloud_cli
from core.cloud import operations as ops_mod
from core.cloud import restore as restore_mod
from core.cloud import run_auto_backup as auto_runner
from core.cloud.api import ApiClient
from core.cloud.constants import BUSY_MESSAGE
from core.cloud.errors import RestoreError
from core.cloud.models import Snapshot
from core.cloud.operations import Operations, RestoreOperation
from core.cloud.restore import BarController, RestoreOutcome, RestoreResult, restore_archive, restore_with_restart
from core.cloud.session import Session
from core.cloud.settings import Settings
from core.cloud.workers import config_lock
from core.events.service import EventService
from core.services.apps import service as apps_service_mod
from core.services.apps import watcher as apps_watcher_mod
from core.services.apps.service import StartApps
from core.services.apps.watcher import AppChanges
from core.services.dnd import status as dnd_status_mod
from core.services.dnd.dnd_api import DndService
from core.services.dnd.status import DoNotDisturb
from core.services.notifications import center as notif_center_mod
from core.services.notifications.center import NotificationCenter
from core.services.theme import service as theme_service_mod
from core.services.theme.service import ThemeService
from core.services.weather import forecast as weather_forecast_mod
from core.services.weather import location as weather_location_mod
from core.services.weather.forecast import RETRY_MS, ForecastFeed
from core.utils.system import app_data_path
from tests.support.qt import wait


def _make_tree(root: Path, files: dict[str, bytes]) -> Path:
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return root


def _make_zip(path: Path, files: dict[str, str | bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return path


# ---------------------------------------------------------------------------
# T10-1: BarController.stop(), restore_with_restart(), and yasbc stop exit code
# ---------------------------------------------------------------------------


def test_bar_controller_stop_verifies_process_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    controller = BarController()
    controller._executable = "yasbc.exe"
    monkeypatch.setattr(restore_mod, "BAR_STOP_TIMEOUT_S", 0.0)
    monkeypatch.setattr(restore_mod.time, "sleep", lambda _s: None)

    # _run succeeded, but yasb.exe is still running past deadline -> False
    monkeypatch.setattr(controller, "_run", lambda *args: True)
    monkeypatch.setattr(restore_mod, "is_process_running", lambda _name: True)
    assert controller.stop() is False

    # _run succeeded and yasb.exe actually exited -> True
    monkeypatch.setattr(restore_mod, "is_process_running", lambda _name: False)
    assert controller.stop() is True

    # _run failed and yasb.exe is still running -> False without sleeping
    slept: list[float] = []
    monkeypatch.setattr(controller, "_run", lambda *args: False)
    monkeypatch.setattr(restore_mod, "is_process_running", lambda _name: True)
    monkeypatch.setattr(restore_mod.time, "sleep", slept.append)
    assert controller.stop() is False
    assert slept == []


def test_restore_with_restart_aborts_when_bar_cannot_be_stopped(tmp_path: Path) -> None:
    archive = _make_zip(tmp_path / "snap.zip", {"config.yaml": "new-config"})
    target = _make_tree(tmp_path / "config", {"config.yaml": b"original-config"})

    class StubbornBarController(BarController):
        def __init__(self) -> None:
            self.calls: list[str] = []

        def is_running(self) -> bool:
            self.calls.append("is_running")
            return True

        def stop(self) -> bool:
            self.calls.append("stop")
            return False

        def start(self) -> bool:
            self.calls.append("start")
            return True

    controller = StubbornBarController()
    with pytest.raises(RestoreError, match="Could not stop YASB"):
        restore_with_restart(archive, target, controller=controller)

    assert controller.calls == ["is_running", "stop"]
    assert (target / "config.yaml").read_bytes() == b"original-config"


def test_cli_stop_returns_nonzero_when_pipe_fails_and_zero_on_ack(monkeypatch: pytest.MonkeyPatch) -> None:
    handler = cli_mod.CLIHandler()

    # Pipe missing -> send_command_to_application returns False and `stop` exits 1
    monkeypatch.setattr(cli_mod, "CreateFile", lambda *a, **k: cli_mod.INVALID_HANDLE_VALUE)
    assert handler.send_command_to_application("stop") is False

    monkeypatch.setattr(cli_mod.sys, "argv", ["yasbc", "stop", "--silent"])
    with pytest.raises(SystemExit) as exit_fail:
        handler.parse_arguments()
    assert exit_fail.value.code == 1

    # Pipe returns ACK -> send_command_to_application returns True and `stop` exits 0
    closed: list[int] = []
    monkeypatch.setattr(cli_mod, "CreateFile", lambda *a, **k: 42)
    monkeypatch.setattr(cli_mod, "WriteFile", lambda *a, **k: True)
    monkeypatch.setattr(cli_mod, "ReadFile", lambda *a, **k: (True, b"ACK"))
    monkeypatch.setattr(cli_mod, "CloseHandle", closed.append)
    assert handler.send_command_to_application("stop") is True
    assert closed == [42]

    with pytest.raises(SystemExit) as exit_ok:
        handler.parse_arguments()
    assert exit_ok.value.code == 0

    # Non-ACK response returns False
    monkeypatch.setattr(cli_mod, "ReadFile", lambda *a, **k: (True, b"CLI Unknown Command"))
    assert handler.send_command_to_application("stop") is False


# ---------------------------------------------------------------------------
# T10-2: Operation._release() defers cloud.lock and _active until worker exits
# ---------------------------------------------------------------------------


def test_operation_defers_lock_and_active_release_until_worker_exits(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(ops_mod, "SHUTDOWN_WAIT_MS", 20)

    session = Session()
    session.master_key = bytes(32)
    api = ApiClient(session)
    ops = Operations(api, session)

    busy_states: list[bool] = []
    refusals: list[str] = []
    ops.busy.connect(busy_states.append)
    ops.failed.connect(refusals.append)

    worker_started = threading.Event()
    allow_worker_exit = threading.Event()

    class BlockingWorker(QObject):
        done = pyqtSignal(object)
        failed = pyqtSignal(str)

        def __init__(self) -> None:
            super().__init__()
            self.cancelled = False

        def cancel(self) -> None:
            self.cancelled = True

        def run(self) -> None:
            worker_started.set()
            allow_worker_exit.wait(timeout=5.0)
            self.done.emit(None)

    temp_blob = tmp_path / "restore-blob.ysb"
    temp_blob.write_bytes(b"encrypted")

    class StubRestoreOp(RestoreOperation):
        def start(self) -> None:
            assert self._claim()
            self._keep(temp_blob)
            worker = BlockingWorker()
            worker.done.connect(self._succeed)
            worker.failed.connect(self._fail)
            self._start_worker(worker)  # type: ignore[arg-type]

    op = StubRestoreOp(api, session, "snap-1", parent=ops)
    ops._begin(op, lambda _res: None)
    assert worker_started.wait(timeout=2.0)

    # Cancel while the worker is still blocked past SHUTDOWN_WAIT_MS
    ops.cancel_active()

    # Worker is still active: lock, _active, busy, and temp blob MUST remain protected
    assert not config_lock().tryLock(0), "cloud.lock was unlocked while worker thread was still running"
    assert ops._active is op
    assert busy_states == [True]
    assert temp_blob.exists()

    # Starting a second operation while worker winds down must be refused
    ops.restore("snap-2")
    assert refusals == [BUSY_MESSAGE]

    # Now let the worker finish and drain the Qt event loop
    allow_worker_exit.set()
    for _ in range(200):
        if ops._active is None:
            break
        wait(10)

    assert ops._active is None
    assert busy_states == [True, False]
    assert not temp_blob.exists()
    probe = config_lock()
    assert probe.tryLock(0), "cloud.lock was not released after worker thread exited"
    probe.unlock()


# ---------------------------------------------------------------------------
# T10-3: _replace_files() directory <-> file collisions on forward & rollback
# ---------------------------------------------------------------------------


def test_replace_files_handles_dir_to_file_collision_on_forward_pass(tmp_path: Path) -> None:
    target = _make_tree(
        tmp_path / "config",
        {"config.yaml": b"old", "widgets/a.qml": b"old widget"},
    )
    archive = _make_zip(
        tmp_path / "snap.zip",
        {"config.yaml": "new", "widgets": "now-a-file"},
    )

    restore_archive(archive, target)

    assert (target / "config.yaml").read_bytes() == b"new"
    assert (target / "widgets").is_file()
    assert (target / "widgets").read_bytes() == b"now-a-file"


def test_replace_files_rollback_survives_file_to_dir_collision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = _make_tree(
        tmp_path / "config",
        {"config.yaml": b"precious", "widgets": b"original-file"},
    )
    archive = _make_zip(
        tmp_path / "snap.zip",
        {"config.yaml": "new", "widgets/a.qml": "child-a", "widgets/zzz_fail.qml": "child-z"},
    )
    safety = tmp_path / "safety"

    real_rename = os.rename

    def fail_on_zzz(src: Any, dst: Any) -> None:
        if Path(dst).name == "zzz_fail.qml":
            raise OSError(32, "simulated lock", str(dst))
        real_rename(src, dst)

    monkeypatch.setattr(os, "rename", fail_on_zzz)
    with pytest.raises(RestoreError) as exc_info:
        restore_archive(archive, target, safety_dir=safety)

    assert "could not be put back" not in str(exc_info.value)
    assert (target / "config.yaml").read_bytes() == b"precious"
    assert (target / "widgets").is_file()
    assert (target / "widgets").read_bytes() == b"original-file"
    assert not list(tmp_path.glob(".config.restore-*"))


def test_replace_files_rollback_survives_dir_to_file_collision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = _make_tree(
        tmp_path / "config",
        {"config.yaml": b"precious", "widgets/a.qml": b"original-child"},
    )
    archive = _make_zip(
        tmp_path / "snap.zip",
        {"config.yaml": "new", "widgets": "file-replacing-dir", "zzz_fail.qml": "boom"},
    )
    safety = tmp_path / "safety"

    real_rename = os.rename

    def fail_on_zzz(src: Any, dst: Any) -> None:
        if Path(dst).name == "zzz_fail.qml":
            raise OSError(32, "simulated lock", str(dst))
        real_rename(src, dst)

    monkeypatch.setattr(os, "rename", fail_on_zzz)
    with pytest.raises(RestoreError) as exc_info:
        restore_archive(archive, target, safety_dir=safety)

    assert "could not be put back" not in str(exc_info.value)
    assert (target / "config.yaml").read_bytes() == b"precious"
    assert (target / "widgets").is_dir()
    assert (target / "widgets" / "a.qml").read_bytes() == b"original-child"
    assert not list(tmp_path.glob(".config.restore-*"))


# ---------------------------------------------------------------------------
# T10-4: AutoBackup locking, atomic state writes, stale guard, CLI mark_in_sync
# ---------------------------------------------------------------------------


def test_run_auto_backup_skips_when_config_lock_is_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(state, "state_path", lambda: tmp_path / "autobackup.json")
    monkeypatch.setattr(auto_runner, "load_settings", lambda: Settings(auto_backup=True))

    walked: list[int] = []
    monkeypatch.setattr(auto_runner, "entries", lambda _exclude=(): walked.append(1) or {})

    held = config_lock()
    assert held.tryLock(0)
    try:
        assert auto_runner.run_auto_backup() == 0
    finally:
        held.unlock()

    assert walked == []
    assert not (tmp_path / "autobackup.json").exists()


def test_cloud_state_write_is_atomic_and_preserves_file_on_replace_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "autobackup.json"
    monkeypatch.setattr(state, "state_path", lambda: path)

    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        replace_calls.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    assert state.write_state("seen1", "backed1", {"config.yaml": "1:1"}) is True
    assert len(replace_calls) == 1
    assert replace_calls[0][1] == path
    assert replace_calls[0][0] != path
    assert [p.name for p in tmp_path.iterdir()] == ["autobackup.json"]

    def failing_replace(_src: Any, _dst: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", failing_replace)
    assert state.write_state("seen2", "backed2", {"config.yaml": "2:2"}) is False
    assert state.read_state() == state.State("seen1", "backed1", {"config.yaml": "1:1"})
    assert [p.name for p in tmp_path.iterdir()] == ["autobackup.json"]


def test_mark_backed_up_does_not_clobber_newer_mark_in_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(state, "state_path", lambda: tmp_path / "autobackup.json")
    state.write_state(last_seen="newer-sig", last_backed_up="newer-sig", files={"config.yaml": "2:2"})

    autobackup.mark_backed_up("stale-sig")
    assert state.read_state().last_backed_up == "newer-sig"


def test_cloud_cli_backup_and_restore_call_mark_in_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    synced: list[tuple[str, ...]] = []
    fake_session = Session()
    fake_session.master_key = bytes(32)

    monkeypatch.setattr(cloud_cli, "_session", lambda: fake_session)
    monkeypatch.setattr(cloud_cli, "ApiClient", lambda _s: MagicMock())
    monkeypatch.setattr(cloud_cli, "load_settings", lambda: Settings(exclude=("*.secret",)))
    monkeypatch.setattr(cloud_cli, "mark_in_sync", synced.append)
    monkeypatch.setattr(
        cloud_cli,
        "_wait",
        lambda _call: {
            "user": {"id": "u", "email": "e@example.com"},
            "access": {"can_write": True},
            "limits": {"max_snapshot_bytes": 1024},
        },
    )
    monkeypatch.setattr(cloud_cli, "BackupOperation", lambda *a, **k: SimpleNamespace())
    monkeypatch.setattr(cloud_cli, "RestoreOperation", lambda *a, **k: SimpleNamespace())

    monkeypatch.setattr(cloud_cli, "_run_operation", lambda _op: "snap-123")
    assert cloud_cli.cmd_backup("my note") == 0
    assert synced == [("*.secret",)]

    snapshot = Snapshot(
        id="abcdef123456",
        created_at="2026-11-03T10:00:00Z",
        size_bytes=100,
        file_count=1,
        note="test",
        device_name="PC",
        app_version="1.0",
        share_url="",
    )
    monkeypatch.setattr(cloud_cli, "_find", lambda _c, _w: snapshot)
    monkeypatch.setattr(
        cloud_cli,
        "_run_operation",
        lambda _op: RestoreOutcome(RestoreResult(("config.yaml",), None), False, False),
    )
    assert cloud_cli.cmd_restore("latest", assume_yes=True) == 0
    assert synced == [("*.secret",), ("*.secret",)]


# ---------------------------------------------------------------------------
# T10-5: EventService lock-free emit/recheck/shutdown + DND/Notif/Hotkeys cleanup
# ---------------------------------------------------------------------------


def test_event_service_releases_lock_skips_unregistered_and_honors_shutdown(qapp: QGuiApplication) -> None:
    bus = EventService.__wrapped__()

    class Receiver(QObject):
        sig = pyqtSignal(str)

    r1, r2, r3 = Receiver(), Receiver(), Receiver()
    seen: list[tuple[str, str]] = []
    lock_free_during_slot: list[bool] = []

    def on_r1(val: str) -> None:
        seen.append(("r1", val))
        # Probe from a worker thread to prove RLock is NOT held by the emitting thread
        acquired: list[bool] = []

        def probe() -> None:
            got = bus._mutex.acquire(blocking=False)
            acquired.append(got)
            if got:
                bus._mutex.release()

        t = threading.Thread(target=probe)
        t.start()
        t.join(timeout=2.0)
        lock_free_during_slot.extend(acquired)
        bus.unregister_event("ev", r2.sig)

    r1.sig.connect(on_r1)
    r2.sig.connect(lambda val: seen.append(("r2", val)))
    r3.sig.connect(lambda val: seen.append(("r3", val)))

    bus.register_event("ev", r1.sig)
    bus.register_event("ev", r2.sig)
    bus.register_event("ev", r3.sig)

    bus.emit_event("ev", "hello")
    assert lock_free_during_slot == [True], "EventService held _mutex during emit_event()"
    assert seen == [("r1", "hello"), ("r3", "hello")], f"unregistered r2 still fired: {seen}"

    # A failing/dead signal is removed cleanly along with its empty dict key
    # (Avoid calling pyqtBoundSignal.emit after sip.delete: PyQt6 6.12.2 UAFs on Windows ARM64.)
    class DeadSignal:
        def emit(self, *_args: Any) -> None:
            raise RuntimeError("wrapped C/C++ object of type Receiver has been deleted")

    dead_sig: Any = DeadSignal()
    bus.register_event("dead_ev", dead_sig)
    bus.emit_event("dead_ev", "x")
    assert "dead_ev" not in bus._registered_event_signals

    # Shutdown during emit stops remaining callbacks and is idempotent
    seen.clear()
    r4, r5 = Receiver(), Receiver()
    r4.sig.connect(lambda val: (seen.append(("r4", val)), bus.shutdown()))
    r5.sig.connect(lambda val: seen.append(("r5", val)))
    bus.register_event("shut", r4.sig)
    bus.register_event("shut", r5.sig)

    bus.emit_event("shut", "go")
    assert seen == [("r4", "go")]

    # Idempotent shutdown and suppressed post-shutdown register/emit
    bus.shutdown()
    bus.register_event("after", r3.sig)
    assert bus._registered_event_signals == {}
    bus.emit_event("ev", "ignored")
    assert seen == [("r4", "go")]


def test_dnd_and_notification_center_cleanup_and_relay_teardown(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus = EventService.__wrapped__()

    class FakeDnd:
        MODES = DndService.MODES

        @classmethod
        def initialize_wnf_listener(cls) -> None:
            pass

        @classmethod
        def get_status(cls) -> str:
            return "disabled"

        @classmethod
        def set_status(cls, _mode: str) -> bool:
            return False

    monkeypatch.setattr(dnd_status_mod, "EventService", lambda: bus)
    monkeypatch.setattr(dnd_status_mod, "DndService", FakeDnd)
    monkeypatch.setattr(notif_center_mod, "EventService", lambda: bus)
    monkeypatch.setattr(notif_center_mod, "DndService", FakeDnd)
    monkeypatch.setattr(notif_center_mod, "_listener", SimpleNamespace(total_notifications=0))

    dnd = DoNotDisturb()
    wait(10)
    # Audit10 fix preserved: False from set_status must not mutate UI state
    dnd.setStatus("priority")
    assert dnd.property("status") == "disabled"
    # Captured relay signal remains safe to emit even after widget deletion
    dnd_signal = bus._registered_event_signals["dnd_status_changed"][0]
    dnd.cleanup()
    assert "dnd_status_changed" not in bus._registered_event_signals
    sip.delete(dnd)
    dnd_signal.emit("alarms")  # must not raise RuntimeError

    center = NotificationCenter()
    wait(10)
    center.setDoNotDisturb(True)
    assert center.property("doNotDisturb") is False
    notif_signals = [sigs[0] for sigs in bus._registered_event_signals.values()]
    assert len(notif_signals) == 3
    center.cleanup()
    assert bus._registered_event_signals == {}
    sip.delete(center)
    # Emitting on captured relay signals before DeferredDelete must not raise
    notif_signals[0].emit(9)
    notif_signals[1].emit([])
    notif_signals[2].emit("priority")
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


def test_widget_hotkeys_unregisters_on_stop_and_reregisters_on_restart(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus = EventService.__wrapped__()
    monkeypatch.setattr(hotkeys_mod, "EventService", lambda: bus)

    started: list[int] = []

    class FakeListener:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        def start(self) -> None:
            started.append(1)

        def stop(self) -> None:
            pass

        def wait(self, _ms: int = 0) -> bool:
            return True

    monkeypatch.setattr(hotkeys_mod, "HotkeyListener", FakeListener)

    hotkeys = WidgetHotkeys()
    assert len(bus._registered_event_signals.get("handle_widget_hotkey", [])) == 1

    hotkeys.stop()
    assert "handle_widget_hotkey" not in bus._registered_event_signals

    fake_binding = hotkeys_mod.HotkeyBinding("win+alt+k", 0x4B, 9, "active")
    monkeypatch.setattr(hotkeys, "bindings", lambda _bars: [fake_binding])
    fake_bar = SimpleNamespace(target_screen=SimpleNamespace(name=lambda: "DISPLAY1"))
    hotkeys.restart([fake_bar])  # type: ignore[list-item]
    assert len(bus._registered_event_signals.get("handle_widget_hotkey", [])) == 1
    assert started == [1]

    # Deleting without stop() also unregisters cleanly
    sip.delete(hotkeys)
    assert "handle_widget_hotkey" not in bus._registered_event_signals


# ---------------------------------------------------------------------------
# T10-6: StartApps.stop() & AppChanges.stop() never spawn QThreads post-stop
# ---------------------------------------------------------------------------


def test_start_apps_stop_prevents_post_stop_reader_spawn(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    starts = 0

    class FakeReader(QObject):
        read = pyqtSignal(object)
        finished = pyqtSignal()

        def start(self) -> None:
            nonlocal starts
            starts += 1

        def wait(self) -> bool:
            return True

    class FakeAppChanges(QObject):
        changed = pyqtSignal()

        def __init__(self, parent: QObject | None = None) -> None:
            super().__init__(parent)
            self.stopped = False

        def stop(self) -> None:
            self.stopped = True

    monkeypatch.setattr(apps_service_mod, "_Reader", FakeReader)
    monkeypatch.setattr(apps_service_mod, "AppChanges", FakeAppChanges)

    sa = StartApps()
    assert starts == 1
    sa._on_apps_changed()
    assert sa._read_again is True

    sa.stop()
    assert sa._stopped is True
    assert sa._read_again is False

    # Simulate queued signals draining during aboutToQuit after stop() returned
    sa._finished()
    sa._store(([], [], []))
    sa._on_apps_changed()
    assert starts == 1, "StartApps spawned a new _Reader after stop()"


def test_app_changes_stop_clears_watcher_and_blocks_queued_callbacks(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    collector_starts = 0

    class FakeCollector(QObject):
        collected = pyqtSignal(list)
        finished = pyqtSignal()

        def start(self) -> None:
            nonlocal collector_starts
            collector_starts += 1

        def wait(self) -> bool:
            return True

    removed_tokens: list[int] = []

    class PartialFailCatalog:
        def add_package_installing(self, _cb: Any) -> int:
            return 101

        def remove_package_installing(self, token: int) -> None:
            removed_tokens.append(token)

        def add_package_uninstalling(self, _cb: Any) -> int:
            raise RuntimeError("winrt failure")

        def remove_package_uninstalling(self, token: int) -> None:
            removed_tokens.append(token)

        def add_package_updating(self, _cb: Any) -> int:
            return 103

        def remove_package_updating(self, token: int) -> None:
            removed_tokens.append(token)

    monkeypatch.setattr(apps_watcher_mod, "_FolderCollector", FakeCollector)
    monkeypatch.setattr(
        apps_watcher_mod,
        "PackageCatalog",
        SimpleNamespace(open_for_current_user=lambda: PartialFailCatalog()),
    )

    watched_dir = tmp_path / "Programs"
    watched_dir.mkdir()
    changes = AppChanges()
    # Partial PackageCatalog failure cleaned up the first token rather than leaking it
    assert removed_tokens == [101]
    assert collector_starts == 1

    changes._watch([str(watched_dir)])
    assert changes._watcher.directories() == [str(watched_dir)]
    changes._collect()  # sets _collect_again = True
    assert changes._collect_again is True

    changes.stop()
    assert changes._stopped is True
    assert changes._collect_again is False
    assert changes._watcher.directories() == []
    assert not changes._settle.isActive()

    # Queued callbacks arriving after stop() must not restart _settle or spawn a collector
    changes._on_package(None, SimpleNamespace(is_complete=True))
    changes._on_package_changed()
    changes._on_folder_changed(str(watched_dir))
    changes._settled()
    changes._collected()
    assert not changes._settle.isActive()
    assert collector_starts == 1


# ---------------------------------------------------------------------------
# T10-7: ForecastFeed.move() dead-feed guard, incomplete payload retry, atomic
#        locations.json, and ThemeService registry rollback
# ---------------------------------------------------------------------------


def test_forecast_feed_move_skips_fetch_when_last_user_leaves(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ForecastFeed, "_feeds", {})
    app_data_path(weather_location_mod.LOCATION_FILE).unlink(missing_ok=True)
    fetches: list[Any] = []
    monkeypatch.setattr(weather_forecast_mod, "get_json", lambda _n, url, _done: fetches.append(url))

    user = QObject()
    feed = ForecastFeed.join(("weather", "metric", 7, 3600000), user)
    feed.changed.connect(lambda: feed.leave(user))

    ForecastFeed.move("weather", {"name": "Berlin", "latitude": 52.52, "longitude": 13.41})

    assert feed._users == 0
    assert ForecastFeed._feeds == {}
    assert fetches == [], "ForecastFeed.move() fetched on a zero-user detached feed"


def test_forecast_feed_does_not_cache_incomplete_payload_and_retries_short(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ForecastFeed, "_feeds", {})
    app_data_path(weather_location_mod.LOCATION_FILE).unlink(missing_ok=True)
    weather_location_mod.save_location("weather", {"name": "Berlin", "latitude": 52.52, "longitude": 13.41})

    user = QObject()
    feed = ForecastFeed.join(("weather", "metric", 7, 3600000), user)
    try:
        feed._request = 5
        # All three top-level dicts present, yet missing required fields and daily.time
        feed._receive(5, {"current": {}, "daily": {}, "hourly": {}}, "")

        assert feed.error != ""
        assert feed.data is None
        assert feed._timer.isActive()
        assert feed._timer.interval() == RETRY_MS
        assert weather_location_mod.load_weather_cache("weather") == (None, 0, "")
    finally:
        feed.leave(user)


def test_weather_location_write_is_atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loc_path = tmp_path / "services" / "weather" / "locations.json"
    monkeypatch.setattr(weather_location_mod, "app_data_path", lambda _rel: loc_path)

    weather_location_mod._write({"weather": {"name": "Berlin", "latitude": 52.52, "longitude": 13.41}})
    assert json.loads(loc_path.read_text(encoding="utf-8"))["weather"]["name"] == "Berlin"
    assert [p.name for p in loc_path.parent.iterdir()] == ["locations.json"]

    def fail_replace(_src: Any, _dst: Any) -> None:
        raise OSError("simulated replace error")

    monkeypatch.setattr(os, "replace", fail_replace)
    weather_location_mod._write({"weather": {"name": "Corrupted"}})
    assert json.loads(loc_path.read_text(encoding="utf-8"))["weather"]["name"] == "Berlin"
    assert [p.name for p in loc_path.parent.iterdir()] == ["locations.json"]


def test_theme_service_rolls_back_first_registry_value_on_second_write_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Case 1: AppsUseLightTheme previously existed (0 = dark); second write fails -> restored to 0
    store: dict[str, tuple[Any, int]] = {"AppsUseLightTheme": (0, winreg.REG_DWORD)}
    broadcasts: list[int] = []

    class FakeKey:
        def __enter__(self) -> FakeKey:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

    def fake_open(_root: Any, _subkey: str, *, access: int = 0) -> FakeKey:
        assert access == (winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE)
        return FakeKey()

    def fake_query(_key: Any, name: str) -> tuple[Any, int]:
        if name not in store:
            raise FileNotFoundError(name)
        return store[name]

    def fake_set(_key: Any, name: str, _res: int, reg_type: int, value: Any) -> None:
        if name == "SystemUsesLightTheme":
            raise PermissionError("access denied on SystemUsesLightTheme")
        store[name] = (value, reg_type)

    def fake_delete(_key: Any, name: str) -> None:
        store.pop(name, None)

    monkeypatch.setattr(theme_service_mod.winreg, "OpenKey", fake_open)
    monkeypatch.setattr(theme_service_mod.winreg, "QueryValueEx", fake_query)
    monkeypatch.setattr(theme_service_mod.winreg, "SetValueEx", fake_set)
    monkeypatch.setattr(theme_service_mod.winreg, "DeleteValue", fake_delete)
    monkeypatch.setattr(ThemeService, "_broadcast_setting_change", lambda: broadcasts.append(1) or True)

    assert ThemeService.set_theme_mode("light") is False
    assert store["AppsUseLightTheme"] == (0, winreg.REG_DWORD)
    assert broadcasts == []

    # Case 2: AppsUseLightTheme did not exist before; second write fails -> deleted cleanly
    store.clear()
    assert ThemeService.set_theme_mode("light") is False
    assert "AppsUseLightTheme" not in store
    assert broadcasts == []
