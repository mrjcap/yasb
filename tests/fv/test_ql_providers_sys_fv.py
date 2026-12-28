# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

import gc
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, QObject, pyqtSignal
from PyQt6.QtGui import QGuiApplication

import core.services.quick_launch.providers.apps as apps_mod
import core.services.quick_launch.providers.clipboard_history as clipboard_mod
import core.services.quick_launch.providers.port_viewer as port_viewer_mod
import core.services.quick_launch.providers.window_switcher as ws_mod
import core.services.quick_launch.providers.wsl as wsl_mod
from core.services.quick_launch.base_provider import ProviderResult


def _wait_until(predicate: Any, timeout_s: float = 3.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        QCoreApplication.processEvents()
        time.sleep(0.01)
    assert predicate()


def test_qlsys001_wsl_cmd_survives_deactivate_and_reload_killed_on_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cmd_started = threading.Event()
    cmd_release = threading.Event()
    cmd_killed = threading.Event()
    cmd_args_seen: list[tuple[str, ...]] = []

    class _FakePopen:
        returncode = 0

        def __init__(self, args: list[str], **_kwargs: Any) -> None:
            self._is_cmd = "--set-default" in args or "--unregister" in args
            if self._is_cmd:
                cmd_args_seen.append(tuple(args))
                cmd_started.set()

        def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
            if self._is_cmd:
                cmd_release.wait(3.0)
            return b"", b""

        def kill(self) -> None:
            if self._is_cmd:
                cmd_killed.set()
                cmd_release.set()

    monkeypatch.setattr(wsl_mod.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(wsl_mod, "_is_wsl_installed", lambda **_kw: "ok")
    monkeypatch.setattr(wsl_mod, "_list_installed", lambda **_kw: ("ok", []))
    monkeypatch.setattr(wsl_mod, "_list_online", lambda **_kw: [])

    provider = wsl_mod.WslProvider({"prefix": "wsl", "show_online": False})
    try:
        provider._run_cmd_then_reload("--set-default", "Ubuntu")
        assert cmd_started.wait(2.0)

        # Deactivating popup or queueing another management command must NOT kill the active cmd process.
        provider.on_deactivate()
        provider._run_cmd_then_reload("--unregister", "Debian")
        assert not cmd_killed.is_set(), "Management cmd subprocess was killed by deactivate/reload"

        # Completion proceeds cleanly; second queued cmd also runs.
        cmd_release.set()
        _wait_until(lambda: not provider._fetching and len(provider._pending_cmds) == 0)
        assert not cmd_killed.is_set()
        assert len(cmd_args_seen) == 2

        # Shutdown MUST kill an active management cmd process.
        cmd_started.clear()
        cmd_release.clear()
        cmd_killed.clear()
        provider._run_cmd_then_reload("--set-default", "Alpine")
        assert cmd_started.wait(2.0)
        provider.shutdown()
        assert cmd_killed.is_set(), "shutdown() must kill active management cmd subprocess"
    finally:
        cmd_release.set()
        provider.shutdown()


def test_qlsys002_clipboard_stale_generation_returns_cancelled_not_stale_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetch_entered = threading.Event()
    fetch_release = threading.Event()

    class _FakeStatus:
        SUCCESS = 0
        ACCESS_DENIED = 1
        CLIPBOARD_HISTORY_DISABLED = 2

    class _FakeAsync:
        def __init__(self, val: Any) -> None:
            self._val = val

        def get(self) -> Any:
            return self._val

    class _FakeItem:
        def __init__(self, item_id: str, text: str) -> None:
            self.id = item_id
            self.timestamp = None
            self.content = SimpleNamespace(
                available_formats=["Text"],
                get_text_async=lambda: _FakeAsync(text),
            )

    def fake_mta() -> Any:
        fetch_entered.set()
        fetch_release.wait(3.0)
        return SimpleNamespace(status=_FakeStatus.SUCCESS, items=[_FakeItem("1", "secret pre-clear")])

    monkeypatch.setattr(clipboard_mod, "Clipboard", object())
    monkeypatch.setattr(clipboard_mod, "ClipboardHistoryItemsResultStatus", _FakeStatus)

    provider = clipboard_mod.ClipboardHistoryProvider({"prefix": "cb"})
    monkeypatch.setattr(provider, "_get_history_items_mta", fake_mta)

    result_box: dict[str, Any] = {}

    def worker() -> None:
        result_box["results"] = provider.get_results("cb ")

    t = threading.Thread(target=worker)
    t.start()
    assert fetch_entered.wait(2.0)

    # Invalidate generation while WinRT fetch is in flight (simulates delete / clear_history / deactivate).
    provider.on_deactivate()
    fetch_release.set()
    t.join(2.0)

    assert result_box["results"] == []
    assert provider._cached_entries is None
    assert provider._history_items == {}


def test_qlsys002_clipboard_timeout_uses_daemon_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    created_daemon_flags: list[bool] = []
    orig_thread = threading.Thread

    class _SpyThread(orig_thread):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            created_daemon_flags.append(bool(kwargs.get("daemon", False)))
            super().__init__(*args, **kwargs)

    class _FakeStatus:
        SUCCESS = 0
        ACCESS_DENIED = 1
        CLIPBOARD_HISTORY_DISABLED = 2

    def stuck_mta() -> Any:
        started.set()
        release.wait(10.0)
        return SimpleNamespace(status=_FakeStatus.SUCCESS, items=[])

    monkeypatch.setattr(clipboard_mod, "Clipboard", object())
    monkeypatch.setattr(clipboard_mod, "ClipboardHistoryItemsResultStatus", _FakeStatus)
    monkeypatch.setattr(clipboard_mod, "_HISTORY_TIMEOUT", 0.08)
    monkeypatch.setattr(clipboard_mod.threading, "Thread", _SpyThread)

    provider = clipboard_mod.ClipboardHistoryProvider({"prefix": "cb"})
    monkeypatch.setattr(provider, "_get_history_items_mta", stuck_mta)
    try:
        status, entries = provider._load_history()
        assert started.is_set()
        assert status == "error"
        assert entries == []
        assert created_daemon_flags == [True]
    finally:
        release.set()


def test_qlsys003_window_switcher_shutdown_bridge_race_no_attribute_error(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _FakeTM:
        keep_cloaked_tasks = False

        def is_initialized(self) -> bool:
            return False

        def rescan_windows(self) -> None:
            pass

        def get_windows(self) -> dict[int, Any]:
            return {}

        def get_window(self, _hwnd: int) -> Any:
            return None

    fake_tm = _FakeTM()
    monkeypatch.setattr(ws_mod.TaskbarWindowManager, "instance", classmethod(lambda _cls: fake_tm))
    monkeypatch.setattr(ws_mod, "enum_windows", lambda: [])

    for _ in range(25):
        provider = ws_mod.WindowSwitcherProvider({"prefix": "w"})
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def worker() -> None:
            try:
                barrier.wait(timeout=2.0)
                provider.get_results("w ")
            except BaseException as exc:
                errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        barrier.wait(timeout=2.0)
        provider.shutdown()
        t.join(2.0)
        assert errors == [], f"WindowSwitcher worker raised during shutdown: {errors}"


def test_qlsys004_port_viewer_stale_generation_returns_empty_not_stale_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    netstat_entered = threading.Event()
    netstat_release = threading.Event()

    def fake_read_netstat() -> list[port_viewer_mod._NetstatEntry]:
        netstat_entered.set()
        netstat_release.wait(3.0)
        return [port_viewer_mod._NetstatEntry("tcp", "0.0.0.0:8080", 8080, "0.0.0.0:0", 0, "LISTENING", 4242)]

    monkeypatch.setattr(port_viewer_mod, "_read_netstat", fake_read_netstat)
    monkeypatch.setattr(port_viewer_mod, "snapshot_processes", lambda: [SimpleNamespace(pid=4242, exe="srv.exe")])
    monkeypatch.setattr(port_viewer_mod, "terminate_process", lambda _pid: True)

    provider = port_viewer_mod.PortViewerProvider({"prefix": "pv"})
    result_box: dict[str, Any] = {}

    def worker() -> None:
        result_box["results"] = provider.get_results("pv 8080")

    t = threading.Thread(target=worker)
    t.start()
    assert netstat_entered.wait(2.0)

    # Simulate killing the process while netstat scan is in flight (invalidates generation).
    provider.execute(ProviderResult(title="Kill", provider="port_viewer", action_data={"mode": "kill", "pid": 4242}))
    netstat_release.set()
    t.join(2.0)

    assert result_box["results"] == []
    assert provider._cached_entries is None


def test_qlsys005_launch_history_concurrent_record_remove_persists_consistent_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = apps_mod.LaunchHistory()
    history._recent_file = str(tmp_path / "recent.json")
    history._history = {}

    orig_write = history._write_atomic
    first_entered = threading.Event()
    allow_first_write = threading.Event()

    def slow_first_write(payload: dict[str, dict[str, Any]]) -> None:
        if "AppA::a.exe" in payload and not first_entered.is_set():
            first_entered.set()
            # Without holding _lock across _write_atomic, remove() would overtake and get clobbered.
            allow_first_write.wait(0.2)
        orig_write(payload)

    monkeypatch.setattr(history, "_write_atomic", slow_first_write)

    t_record = threading.Thread(target=history.record, args=("AppA", "a.exe"))
    t_remove = threading.Thread(target=history.remove, args=("AppA::a.exe",))
    t_record.start()
    assert first_entered.wait(2.0)
    t_remove.start()
    allow_first_write.set()
    t_record.join(2.0)
    t_remove.join(2.0)

    on_disk = json.loads(Path(history._recent_file).read_text(encoding="utf-8"))
    assert on_disk == history.data


def test_qlsys006_apps_provider_gc_while_desc_worker_running_no_crash(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow_run(self: apps_mod.DescriptionResolverWorker) -> None:
        time.sleep(0.02)

    monkeypatch.setattr(apps_mod.DescriptionResolverWorker, "run", slow_run)
    monkeypatch.setattr(apps_mod.AppDescriptions, "_instance", None)

    for _ in range(15):
        provider = apps_mod.AppsProvider({})
        provider.start_description_resolution([("App", "CPL::id::name", "Desc")])
        del provider
        gc.collect()
        for _ in range(10):
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
            QCoreApplication.processEvents()
            time.sleep(0.005)

    _wait_until(lambda: len(apps_mod._active_desc_workers) == 0, timeout_s=5.0)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    QCoreApplication.processEvents()
    assert len(apps_mod._active_desc_workers) == 0


def test_qlsys006_apps_provider_shutdown_timeout_pins_worker_until_finished(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _StubWorker(QObject):
        descriptions_ready = pyqtSignal(dict)
        finished = pyqtSignal()

        def __init__(self) -> None:
            super().__init__()
            self.interrupted = False
            self.running = True
            self.deleted_later = False
            self.wait_calls: list[int] = []

        def requestInterruption(self) -> None:
            self.interrupted = True

        def isRunning(self) -> bool:
            return self.running

        def wait(self, msecs: int = 0) -> bool:
            self.wait_calls.append(msecs)
            return False

        def deleteLater(self) -> None:
            assert not self.running, "deleteLater() must not be called while worker is still running"
            self.deleted_later = True

    descriptions = apps_mod.AppDescriptions()
    monkeypatch.setattr(apps_mod.AppDescriptions, "_instance", descriptions)
    provider = apps_mod.AppsProvider({})
    worker = _StubWorker()
    descriptions._worker = worker  # type: ignore[assignment]

    provider.shutdown()
    # Provider shutdown disconnects its listener without stopping the shared AppDescriptions worker
    assert worker.interrupted is False
    descriptions.shutdown()
    assert worker.interrupted is True
    assert worker.wait_calls == [2000]
    assert worker.deleted_later is False
    assert worker in apps_mod._active_desc_workers

    # Once the worker exits and emits finished, it is unpinned and scheduled for deletion.
    worker.running = False
    worker.finished.emit()
    assert worker not in apps_mod._active_desc_workers
    assert worker.deleted_later is True


def test_qlsys007_apps_provider_shutdown_disconnects_from_shared_descriptions(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """QLSYS-007: Replaced AppsProvider disconnects from singleton AppDescriptions.changed on shutdown."""
    descriptions = apps_mod.AppDescriptions()
    monkeypatch.setattr(apps_mod.AppDescriptions, "_instance", descriptions)

    p1 = apps_mod.AppsProvider({})
    p2 = apps_mod.AppsProvider({})
    refreshes: list[str] = []
    p1.request_refresh = lambda: refreshes.append("p1")
    p2.request_refresh = lambda: refreshes.append("p2")

    p1.shutdown()
    descriptions.changed.emit()
    assert refreshes == ["p2"]
    p2.shutdown()
    descriptions.changed.emit()
    assert refreshes == ["p2"]
