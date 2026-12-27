# pyright: reportPrivateUsage=false, reportUnknownLambdaType=false

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtNetwork import QAbstractSocket

from core.events.win32 import WinEvent
from core.services.glazewm.connection import _SharedClient
from core.services.komorebi import event_listener as komo_mod
from core.services.taskbar import window_manager as tb_mod
from core.utils.file_store import FileStore
from tests.support.qt import wait


def test_glazewm_reacquire_during_closing_clears_closed_and_arms_reconnect(qapp: QGuiApplication) -> None:
    _SharedClient._shared.clear()
    uri = "ws://127.0.0.1:61991"
    shared = _SharedClient.acquire(uri, ["query monitors"])
    client = shared.client
    try:
        with patch.object(client._websocket, "state", return_value=QAbstractSocket.SocketState.ClosingState):
            client.close()
            assert client._closed is True

            shared2 = _SharedClient.acquire(uri, ["query monitors"])
            assert shared2 is shared
            assert client._closed is False

        client._on_state_changed(QAbstractSocket.SocketState.UnconnectedState)
        assert client._reconnect_timer.isActive() is True
    finally:
        client.close()
        _SharedClient._shared.clear()


def test_glazewm_abandoned_uri_evicted_from_shared_pool(qapp: QGuiApplication) -> None:
    _SharedClient._shared.clear()
    uri = "ws://127.0.0.1:61992"
    key = (uri, ("query monitors",))
    shared = _SharedClient.acquire(uri, ["query monitors"])
    assert key in _SharedClient._shared
    shared.release()
    wait(50)
    assert shared._users == 0
    assert shared.client._closed is True
    assert key not in _SharedClient._shared

    # Re-acquiring after eviction creates a fresh shared client
    fresh = _SharedClient.acquire(uri, ["query monitors"])
    try:
        assert fresh is not shared
        assert key in _SharedClient._shared
    finally:
        fresh.release()
        wait(50)
        _SharedClient._shared.clear()


def test_komorebi_connect_pipe_times_out_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(komo_mod, "KOMOREBI_CONNECT_TIMEOUT_MS", 80)
    listener = komo_mod.KomorebiEventListener(pipe_name="yasb_test_timeout")
    connect_results: list[bool] = []
    done = threading.Event()
    orig_connect = listener._connect_pipe

    def hooked_connect(pipe: int, timeout_ms: int | None = None) -> bool:
        result = orig_connect(pipe, timeout_ms)
        connect_results.append(result)
        done.set()
        listener.stop()
        return result

    fake_proc = SimpleNamespace(returncode=0)
    with (
        patch.object(komo_mod, "is_process_running", return_value=True),
        patch.object(listener._komorebic, "query_state", return_value={"is_paused": False}),
        patch.object(listener._komorebic, "wait_until_subscribed_to_pipe", return_value=(b"", fake_proc)),
        patch.object(listener, "_connect_pipe", side_effect=hooked_connect),
    ):
        listener.start()
        assert done.wait(timeout=2.0), "_connect_pipe did not time out"
        assert listener.wait(2000)

    assert connect_results == [False]


def test_komorebi_query_state_failure_returns_false_to_resubscribe() -> None:
    listener = komo_mod.KomorebiEventListener(pipe_name="yasb_test_qstate")
    subscribe_calls = 0
    query_calls = 0

    def fake_subscribe(_name: str):
        nonlocal subscribe_calls
        subscribe_calls += 1
        return (b"", SimpleNamespace(returncode=0))

    def fake_query_state():
        nonlocal query_calls
        query_calls += 1
        # Call 1 (pre-subscribe check added in e01ca820) reports running/unpaused;
        # call 2 (post-connect check) fails and must return False to resubscribe.
        return {"is_paused": False} if query_calls == 1 else None

    with (
        patch.object(komo_mod, "is_process_running", return_value=True),
        patch.object(listener._komorebic, "wait_until_subscribed_to_pipe", side_effect=fake_subscribe),
        patch.object(listener, "_connect_pipe", return_value=True),
        patch.object(listener._komorebic, "query_state", side_effect=fake_query_state),
    ):
        listener.pipe = 12345
        online = listener._wait_until_komorebi_online()

    assert online is False
    assert subscribe_calls == 1
    assert query_calls == 2


def test_taskbar_uncloak_before_cloak_preserves_event_order(qapp: QGuiApplication) -> None:
    events_executed: list[str] = []
    with patch.object(tb_mod, "ole32", MagicMock()):
        mgr = tb_mod.TaskbarWindowManager()
        with (
            patch.object(mgr, "_on_window_uncloaked", side_effect=lambda h: events_executed.append(f"uncloaked:{h}")),
            patch.object(mgr, "_on_window_cloaked", side_effect=lambda h: events_executed.append(f"cloaked:{h}")),
        ):
            mgr._on_win_event(42, WinEvent.EventObjectUncloaked)
            wait(15)
            mgr._on_win_event(42, WinEvent.EventObjectCloaked)
            wait(160)
        mgr.stop()

    assert events_executed == ["cloaked:42"]


def test_taskbar_start_failure_cleans_up_hooks_and_com(qapp: QGuiApplication) -> None:
    fake_ole32 = MagicMock()
    with patch.object(tb_mod, "ole32", fake_ole32):
        mgr = tb_mod.TaskbarWindowManager()
        fake_sig = MagicMock()

        def fake_connect_shell() -> None:
            mgr._shell_connections.append((fake_sig, mgr._on_window_created))

        with (
            patch.object(mgr, "_connect_shell_messages", side_effect=fake_connect_shell),
            patch.object(mgr, "_connect_win_events", side_effect=RuntimeError("WinEvent hook install failed")),
        ):
            with pytest.raises(RuntimeError, match="WinEvent hook install failed"):
                mgr.start()

        assert len(mgr._shell_connections) == 0
        assert fake_sig.disconnect.call_count == 1
        assert mgr._com_initialized is False
        assert fake_ole32.CoUninitialize.call_count == 1


def test_filestore_concurrent_writes_isolated(tmp_path: Path) -> None:
    store = FileStore()
    target = tmp_path / "state.json"
    barrier = threading.Barrier(2)
    results: dict[str, bool] = {}

    def writer(name: str, payload: str) -> None:
        barrier.wait(timeout=3.0)
        results[name] = store.write(str(target), payload)

    t1 = threading.Thread(target=writer, args=("w1", '{"v": 1}'))
    t2 = threading.Thread(target=writer, args=("w2", '{"v": 2}'))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert results == {"w1": True, "w2": True}
    assert target.read_text(encoding="utf-8") in ('{"v": 1}', '{"v": 2}')
    assert list(tmp_path.glob("*.tmp")) == []


def test_filestore_drive_root_write_returns_false_without_raising() -> None:
    store = FileStore()
    assert store.write("C:\\", "hello") is False
