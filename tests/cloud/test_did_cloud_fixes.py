# pyright: reportPrivateUsage=false

"""Regression tests for Defense-in-Depth fixes in core.cloud (DID-11 .. DID-17)."""

from __future__ import annotations

import json
import os
import socket
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QCoreApplication, QEvent, QFile, QIODevice, QObject, QUrl, pyqtSignal
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtNetwork import QNetworkReply, QNetworkRequest

from core.cloud import api as api_mod
from core.cloud import app as cloud_app
from core.cloud import cli as cloud_cli
from core.cloud import operations as ops_mod
from core.cloud import run_auto_backup as auto_runner
from core.cloud import session as session_mod
from core.cloud import settings as settings_mod
from core.cloud import state
from core.cloud.api import ApiClient, ApiError, Call, reply_error
from core.cloud.constants import BAD_SIGN_IN, BASE_URL, SESSION_FILE, VAULT_FILE
from core.cloud.encryption import cng
from core.cloud.errors import CryptoError
from core.cloud.operations import BackupOperation, Operation, Operations, RestoreOperation, wait_for_winding_down
from core.cloud.session import Session
from core.cloud.settings import Settings
from core.cloud.ui import sign_in as sign_in_mod
from core.cloud.ui.sign_in import SignInFlow
from core.cloud.workers import config_lock
from core.utils.win32.bindings.crypt32 import CryptProtectData
from tests.support.qt import wait


def _drain_deletes() -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
    QCoreApplication.processEvents()


# ---------------------------------------------------------------------------
# DID-11 (A1-1): Download silence timeout sets timed_out and settles cleanly
# ---------------------------------------------------------------------------


class _PropertyReply(QObject):
    def __init__(self, error: QNetworkReply.NetworkError, *, timed_out: bool = False) -> None:
        super().__init__()
        self._error = error
        if timed_out:
            self.setProperty("timed_out", True)

    def error(self) -> QNetworkReply.NetworkError:
        return self._error

    def attribute(self, _which: QNetworkRequest.Attribute) -> int | None:
        return None

    def readAll(self) -> bytes:
        return b""


def test_reply_error_distinguishes_download_timeout_from_user_cancel(qapp: QGuiApplication) -> None:
    timed_out = _PropertyReply(QNetworkReply.NetworkError.OperationCanceledError, timed_out=True)
    err = reply_error(cast(QNetworkReply, timed_out))
    assert err.code == "timeout"
    assert "did not respond in time" in str(err)

    cancelled = _PropertyReply(QNetworkReply.NetworkError.OperationCanceledError, timed_out=False)
    assert reply_error(cast(QNetworkReply, cancelled)).code == "cancelled"


def test_download_timeout_fails_operation_and_unlocks_config_lock(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(api_mod, "CONTROL_TIMEOUT_MS", 50)

    # Local TCP listener that accepts a connection and stays silent.
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    server.settimeout(3.0)
    port = server.getsockname()[1]
    accepted: list[socket.socket] = []

    def accept_silent() -> None:
        try:
            conn, _ = server.accept()
            accepted.append(conn)
        except OSError:
            pass

    listener = threading.Thread(target=accept_silent, daemon=True)
    listener.start()

    monkeypatch.setattr(api_mod, "API_BASE_URL", f"http://127.0.0.1:{port}")

    session = Session()
    session.master_key = bytes(32)
    api = ApiClient(session)
    op = RestoreOperation(api, session, "snap-timeout")

    failures: list[str] = []
    finished: list[object] = []
    op.failed.connect(failures.append)
    op.finished.connect(finished.append)

    try:
        op.start()
        assert not config_lock().tryLock(0), "restore should hold cloud.lock while downloading"

        for _ in range(100):
            if finished:
                break
            wait(20)

        assert finished == [None], "timed-out download never settled"
        assert failures == ["The server did not respond in time"]
        probe = config_lock()
        assert probe.tryLock(0), "cloud.lock remained locked after download timeout"
        probe.unlock()
    finally:
        for conn in accepted:
            conn.close()
        server.close()
        listener.join(timeout=1.0)


# ---------------------------------------------------------------------------
# DID-12 (A1-6): Call schedules deleteLater() and clears _device on cleanup
# ---------------------------------------------------------------------------


class _FakeReply(QObject):
    uploadProgress = pyqtSignal(int, int)
    downloadProgress = pyqtSignal(int, int)
    finished = pyqtSignal()

    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = b"{}",
        error: QNetworkReply.NetworkError = QNetworkReply.NetworkError.NoError,
    ) -> None:
        super().__init__()
        self._status = status
        self._body = body
        self._error = error
        self.aborted = False

    def request(self) -> QNetworkRequest:
        return QNetworkRequest(QUrl("https://cloud-api.yasb.dev/v1/test"))

    def attribute(self, _which: QNetworkRequest.Attribute) -> int | None:
        return self._status or None

    def readAll(self) -> bytes:
        return self._body

    def error(self) -> QNetworkReply.NetworkError:
        return self._error

    def abort(self) -> None:
        self.aborted = True
        self._error = QNetworkReply.NetworkError.OperationCanceledError
        self.finished.emit()


def test_call_deletes_later_on_finish_cancel_and_abort_and_clears_device(qapp: QGuiApplication, tmp_path: Path) -> None:
    session = Session()
    api = ApiClient(session)

    # 1. Normal completion path
    r1 = _FakeReply(status=200, body=b'{"ok": true}')
    c1 = api._track(Call(cast(QNetworkReply, r1), api))
    r1.finished.emit()
    _drain_deletes()
    assert sip.isdeleted(c1)
    assert api._calls == []

    # 2. OperationCanceledError directly in _on_finished
    r2 = _FakeReply(status=0, body=b"", error=QNetworkReply.NetworkError.OperationCanceledError)
    c2 = api._track(Call(cast(QNetworkReply, r2), api))
    r2.finished.emit()
    _drain_deletes()
    assert sip.isdeleted(c2)

    # 3. Abort -> _cleanup path clears _device and schedules deleteLater
    blob = tmp_path / "upload.ysb"
    blob.write_bytes(b"payload")
    qfile = QFile(str(blob))
    assert qfile.open(QIODevice.OpenModeFlag.ReadOnly)
    r3 = _FakeReply()
    c3 = api._track(Call(cast(QNetworkReply, r3), api, device=qfile))
    c3.abort()
    assert c3._device is None
    _drain_deletes()
    assert sip.isdeleted(c3)
    qfile.close()

    # 4. Slot deleting Call during succeeded does not raise
    r4 = _FakeReply(status=200, body=b"{}")
    c4 = Call(cast(QNetworkReply, r4), api)

    def delete_call(_payload: object) -> None:
        sip.delete(c4)

    c4.succeeded.connect(delete_call)
    r4.finished.emit()
    assert sip.isdeleted(c4)


# ---------------------------------------------------------------------------
# DID-13 (A1-2 / A2-2): Session atomic save ordering & resilient load
# ---------------------------------------------------------------------------


def test_session_save_writes_vault_before_session_atomically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    replace_order: list[tuple[str, str]] = []
    real_replace = os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        replace_order.append((Path(src).name, Path(dst).name))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)

    session = Session()
    session.tokens.access_token = "tok-1"
    session.master_key = b"k" * 32
    session.save()

    assert [dst for _, dst in replace_order] == [VAULT_FILE, SESSION_FILE]
    assert all(src.endswith(f".{os.getpid()}.partial") for src, _ in replace_order)
    assert list(session.directory.glob("*.partial")) == []

    # Vault write failure must prevent writing session.bin and clean up partial file.
    fresh_dir = tmp_path / "fail-vault"
    fresh_dir.mkdir()
    failing = Session(_directory=fresh_dir)
    failing.tokens.access_token = "tok-2"
    failing.master_key = b"m" * 32

    def fail_vault_replace(src: Any, dst: Any) -> None:
        if Path(dst).name == VAULT_FILE:
            raise OSError("disk full")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_vault_replace)
    failing.save()

    assert not (fresh_dir / VAULT_FILE).exists()
    assert not (fresh_dir / SESSION_FILE).exists()
    assert list(fresh_dir.glob("*.partial")) == []


def test_session_load_resets_master_key_validates_payload_and_preserves_files_on_sharing_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    session = Session()
    session.tokens.access_token = "tok-valid"
    session.master_key = b"v" * 32
    session.save()

    # 1. Transient PermissionError during read must NOT wipe disk credentials
    real_read_bytes = Path.read_bytes

    def raise_perm(self: Path) -> bytes:
        if self.name == SESSION_FILE:
            raise PermissionError("locked by another process")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", raise_perm)
    probe = Session()
    assert probe.load() is False
    assert (session.directory / SESSION_FILE).is_file()
    assert (session.directory / VAULT_FILE).is_file()

    # 2. Transient OSError with winerror == 32 during vault read must NOT wipe disk credentials
    def raise_sharing(self: Path) -> bytes:
        if self.name == VAULT_FILE:
            err = OSError("sharing violation")
            err.winerror = 32
            raise err
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", raise_sharing)
    probe2 = Session()
    probe2.master_key = b"stale" * 6 + b"xx"
    assert probe2.load() is False
    assert probe2.master_key is None
    assert (session.directory / SESSION_FILE).is_file()
    assert (session.directory / VAULT_FILE).is_file()

    # Restore normal read -> cached credentials still load cleanly
    monkeypatch.setattr(Path, "read_bytes", real_read_bytes)
    recovered = Session()
    assert recovered.load() is True
    assert recovered.tokens.access_token == "tok-valid"
    assert recovered.master_key == b"v" * 32

    # 3. Non-dict JSON in session.bin clears credentials without raising AttributeError
    (session.directory / SESSION_FILE).write_bytes(
        CryptProtectData(json.dumps(["not", "a", "dict"]).encode("utf-8"), session_mod.DPAPI_SESSION_ENTROPY)
    )
    bad_json = Session()
    assert bad_json.load() is False
    assert not (session.directory / SESSION_FILE).exists()

    # 4. Short master_key in vault.bin is rejected and cleared
    session.save()
    (session.directory / VAULT_FILE).write_bytes(CryptProtectData(b"short-key", session_mod.DPAPI_VAULT_ENTROPY))
    bad_key = Session()
    assert bad_key.load() is False
    assert bad_key.master_key is None
    assert not (session.directory / VAULT_FILE).exists()

    # 5. Missing vault.bin with pre-existing in-memory master_key must NOT succeed
    session.save()
    (session.directory / VAULT_FILE).unlink()
    stale = Session()
    stale.master_key = b"z" * 32
    assert stale.load() is False
    assert stale.master_key is None


# ---------------------------------------------------------------------------
# DID-14 (B1-2): Detached winding-down op survives parent delete & drains
# ---------------------------------------------------------------------------


def test_winding_down_operation_detaches_parent_and_drains_via_wait_for_winding_down(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(ops_mod, "SHUTDOWN_WAIT_MS", 20)

    session = Session()
    session.master_key = bytes(32)
    api = ApiClient(session)
    ops = Operations(api, session)

    worker_started = threading.Event()
    allow_worker_exit = threading.Event()

    class BlockingWorker(QObject):
        done = pyqtSignal(object)
        failed = pyqtSignal(str)

        def cancel(self) -> None:
            pass

        def run(self) -> None:
            worker_started.set()
            allow_worker_exit.wait(timeout=5.0)
            self.done.emit(None)

    temp_blob = tmp_path / "winding-down.ysb"
    temp_blob.write_bytes(b"data")

    class StubRestore(RestoreOperation):
        def start(self) -> None:
            assert self._claim()
            self._keep(temp_blob)
            worker = BlockingWorker()
            worker.done.connect(self._succeed)
            worker.failed.connect(self._fail)
            self._start_worker(worker)  # type: ignore[arg-type]

    op = StubRestore(api, session, "snap-1", parent=ops)
    ops._begin(op, lambda _r: None)
    assert worker_started.wait(timeout=2.0)

    ops.cancel_active()

    # Op detached from Operations so deleting Operations/Cloud cannot C++-delete it.
    assert op.parent() is None
    assert op in ops_mod._winding_down_ops
    assert not config_lock().tryLock(0)

    sip.delete(ops)
    assert not sip.isdeleted(op)

    # Release worker shortly after, then drain purely via wait_for_winding_down() (no app.exec()).
    threading.Timer(0.05, allow_worker_exit.set).start()
    assert wait_for_winding_down(timeout_ms=3000) is True
    assert not ops_mod._winding_down_ops
    assert not ops_mod._winding_down
    assert not temp_blob.exists()

    probe = config_lock()
    assert probe.tryLock(0), "cloud.lock was not unlocked by wait_for_winding_down()"
    probe.unlock()


def test_cli_run_operation_calls_wait_for_winding_down_in_finally(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class FakeOp(QObject):
        status = pyqtSignal(str)
        failed = pyqtSignal(str)
        finished = pyqtSignal(object)

        def start(self) -> None:
            self.finished.emit("ok")

        def cancel(self) -> None:
            events.append("cancel")

    monkeypatch.setattr(cloud_cli, "wait_for_winding_down", lambda: events.append("wait") or True)
    result = cloud_cli._run_operation(cast(Operation, FakeOp()))
    assert result == "ok"
    assert events == ["cancel", "wait"]


def test_app_main_drains_winding_down_before_deleting_window_and_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []

    class FakeApp:
        def __init__(self, _argv: list[str]) -> None:
            pass

        def setApplicationName(self, _name: str) -> None:
            pass

        def setWindowIcon(self, _icon: object) -> None:
            pass

        def exec(self) -> int:
            events.append("exec")
            return 0

    class FakeWindow:
        def winId(self) -> int:
            return 1

        def setProperty(self, _name: str, _value: object) -> bool:
            return True

    fake_window = FakeWindow()

    class FakeEngine:
        def addImportPath(self, _path: str) -> None:
            pass

    class FakeComponent:
        def __init__(self, _engine: object, _url: object) -> None:
            pass

        def createWithInitialProperties(self, _props: dict[str, Any]) -> Any:
            return fake_window

    class FakeCloud:
        def start(self) -> None:
            pass

        def shutdown(self) -> None:
            events.append("shutdown")

    def noop(*_args: object, **_kwargs: object) -> None:
        return None

    def false_fn(*_args: object, **_kwargs: object) -> bool:
        return False

    def make_icon(_path: object) -> object:
        return object()

    def record_delete(obj: object) -> None:
        events.append(f"delete:{type(obj).__name__}")

    def record_wait() -> bool:
        events.append("wait_for_winding_down")
        return True

    monkeypatch.setattr(cloud_app.sys, "argv", ["yasb-cloud"])
    monkeypatch.setattr(cloud_app.logs, "setup", noop)
    monkeypatch.setattr(cloud_app, "_single_instance", lambda: True)
    monkeypatch.setattr(cloud_app, "set_defaults", noop)
    monkeypatch.setattr(cloud_app, "_warm_tls", noop)
    monkeypatch.setattr(cloud_app, "QGuiApplication", FakeApp)
    monkeypatch.setattr(cloud_app, "QWindow", FakeWindow)
    monkeypatch.setattr(cloud_app, "QIcon", make_icon)
    monkeypatch.setattr(cloud_app, "QQmlEngine", FakeEngine)
    monkeypatch.setattr(cloud_app, "QQmlComponent", FakeComponent)
    monkeypatch.setattr(cloud_app, "qmlRegisterUncreatableType", noop)
    monkeypatch.setattr(cloud_app, "qmlRegisterType", noop)
    monkeypatch.setattr(cloud_app, "enable_mica", false_fn)
    monkeypatch.setattr(cloud_app, "extend_into_title_bar", noop)
    monkeypatch.setattr(cloud_app, "show_in_place", noop)
    monkeypatch.setattr(cloud_app.QTimer, "singleShot", noop)
    monkeypatch.setattr(cloud_app.sip, "delete", record_delete)

    import core.cloud.ui.cloud as cloud_ui_mod

    monkeypatch.setattr(cloud_ui_mod, "Cloud", FakeCloud)
    monkeypatch.setattr(ops_mod, "wait_for_winding_down", record_wait)

    assert cloud_app.main() == 0
    assert events == [
        "exec",
        "shutdown",
        "wait_for_winding_down",
        "delete:FakeWindow",
        "delete:FakeEngine",
    ]


# ---------------------------------------------------------------------------
# DID-15 (B1-4): run_auto_backup holds cloud.lock across mark_backed_up
# ---------------------------------------------------------------------------


def test_operation_owns_lock_false_does_not_unlock_external_lock(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    external = config_lock()
    assert external.tryLock(0)
    try:
        session = Session()
        op = BackupOperation(
            ApiClient(session), session, note="auto", max_total_bytes=1024, lock=external, owns_lock=False
        )
        op._succeed("snap-id")
        assert not config_lock().tryLock(0), "Operation unlocked a lock it did not own"
    finally:
        external.unlock()

    probe = config_lock()
    assert probe.tryLock(0)
    probe.unlock()


def test_run_auto_backup_keeps_lock_held_across_mark_backed_up_and_cancels_on_early_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_entries(_ex: tuple[str, ...] = ()) -> dict[str, str]:
        return {"config.yaml": "1:1"}

    def fake_decide(_now: dict[str, str]) -> tuple[bool, str]:
        return True, "sig-1"

    def fake_client(_session: object) -> object:
        return object()

    def fake_get_account(_client: object, _app: object) -> SimpleNamespace:
        return fake_account

    def ignore_cb(_cb: object) -> None:
        return None

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(state, "state_path", lambda: tmp_path / "autobackup.json")
    monkeypatch.setattr(auto_runner, "load_settings", lambda: Settings(auto_backup=True))
    monkeypatch.setattr(auto_runner, "read_state", lambda: state.State("", "", {}))
    monkeypatch.setattr(auto_runner, "entries", fake_entries)
    monkeypatch.setattr(auto_runner, "decide", fake_decide)

    class FakeSession:
        master_key = b"k" * 32

        def load(self) -> bool:
            return True

    class FakeApp:
        def __init__(self, _argv: list[str]) -> None:
            pass

        def exec(self) -> int:
            return 0

        def quit(self) -> None:
            pass

    fake_account = SimpleNamespace(
        access=SimpleNamespace(can_write=True),
        limits=SimpleNamespace(max_snapshot_bytes=1024),
    )
    monkeypatch.setattr(auto_runner, "Session", FakeSession)
    monkeypatch.setattr(auto_runner, "QCoreApplication", FakeApp)
    monkeypatch.setattr(auto_runner, "ApiClient", fake_client)
    monkeypatch.setattr(auto_runner, "_account", fake_get_account)

    lock_held_during_mark: list[bool] = []
    created_owns_lock: list[bool] = []

    class ImmediateBackupOp:
        def __init__(self, *_a: Any, lock: Any = None, owns_lock: bool = True, **_k: Any) -> None:
            created_owns_lock.append(owns_lock)
            self._lock = lock
            self._owns_lock = owns_lock
            self._finished_cb: Callable[[object], None] | None = None
            self.cancelled = False
            self.failed = SimpleNamespace(connect=ignore_cb)
            self.finished = SimpleNamespace(connect=self._connect_finished)

        def _connect_finished(self, cb: Callable[[object], None]) -> None:
            self._finished_cb = cb

        def start(self) -> None:
            assert self._finished_cb is not None
            self._finished_cb("snap-99")

        def cancel(self) -> None:
            self.cancelled = True

    def spy_mark(expected: str) -> None:
        assert expected == "sig-1"
        lock_held_during_mark.append(not config_lock().tryLock(0))

    monkeypatch.setattr(auto_runner, "BackupOperation", ImmediateBackupOp)
    monkeypatch.setattr(auto_runner, "mark_backed_up", spy_mark)

    assert auto_runner.run_auto_backup() == 0
    assert created_owns_lock == [False]
    assert lock_held_during_mark == [True], "cloud.lock was released before mark_backed_up() ran"

    probe = config_lock()
    assert probe.tryLock(0), "cloud.lock was not released after run_auto_backup() returned"
    probe.unlock()

    # Early exit (exception during app.exec) must cancel operation and unlock lock
    cancelled_ops: list[bool] = []

    class HangingOp(ImmediateBackupOp):
        def start(self) -> None:
            pass  # does not finish immediately so app.exec() runs

        def cancel(self) -> None:
            self.cancelled = True
            cancelled_ops.append(True)

    class InterruptingApp(FakeApp):
        def exec(self) -> int:
            raise KeyboardInterrupt

    monkeypatch.setattr(auto_runner, "BackupOperation", HangingOp)
    monkeypatch.setattr(auto_runner, "QCoreApplication", InterruptingApp)

    with pytest.raises(KeyboardInterrupt):
        auto_runner.run_auto_backup()

    assert cancelled_ops == [True], "operation.cancel() was not called on early exit"
    probe2 = config_lock()
    assert probe2.tryLock(0), "cloud.lock leaked after early exit"
    probe2.unlock()


# ---------------------------------------------------------------------------
# DID-16 (A1-7): SignInFlow generation guard, call abort, bad URI, poll dedup
# ---------------------------------------------------------------------------


class _StubSignal:
    def __init__(self) -> None:
        self._handlers: list[Callable[..., Any]] = []

    def connect(self, handler: Callable[..., Any]) -> None:
        self._handlers.append(handler)

    def emit(self, *args: Any) -> None:
        for handler in list(self._handlers):
            handler(*args)


class _StubCall:
    def __init__(self) -> None:
        self.succeeded = _StubSignal()
        self.failed = _StubSignal()
        self.finished = _StubSignal()
        self.aborted = False

    def abort(self) -> None:
        self.aborted = True


class _StubApi:
    def __init__(self) -> None:
        self.code_calls: list[_StubCall] = []
        self.poll_calls: list[tuple[str, _StubCall]] = []

    def request_device_code(self, _label: str) -> _StubCall:
        call = _StubCall()
        self.code_calls.append(call)
        return call

    def poll_device_token(self, code: str) -> _StubCall:
        call = _StubCall()
        self.poll_calls.append((code, call))
        return call


def test_sign_in_flow_guards_stale_attempts_bad_uri_and_overlapping_polls(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened_urls: list[str] = []
    monkeypatch.setattr(sign_in_mod, "shell_open", opened_urls.append)

    api = _StubApi()
    flow = SignInFlow(cast(ApiClient, api))

    codes: list[str] = []
    signed_in: list[dict[str, Any]] = []
    failures: list[tuple[str, str]] = []

    def record_failure(msg: str, title: str) -> None:
        failures.append((msg, title))

    flow.code_ready.connect(codes.append)
    flow.signed_in.connect(signed_in.append)
    flow.failed.connect(record_failure)

    # 1. Starting a second attempt aborts the first call and ignores its late callbacks
    flow.start()
    call1 = api.code_calls[0]
    flow.start()
    call2 = api.code_calls[1]
    assert call1.aborted is True

    call1.succeeded.emit({"device_code": "stale-dev", "user_code": "OLD", "verification_uri": f"{BASE_URL}/device"})
    call1.failed.emit(ApiError("stale failure", code="network_error"))
    assert codes == []
    assert failures == []
    assert flow._device_code == ""

    # 2. Untrusted verification_uri clears _device_code before emitting failed
    call2.succeeded.emit(
        {"device_code": "bad-uri-dev", "user_code": "BAD", "verification_uri": "https://evil.example/phish"}
    )
    assert flow._device_code == ""
    assert not flow._poll.isActive()
    assert failures == [(BAD_SIGN_IN, "Could Not Sign In")]
    failures.clear()

    # 3. Valid code starts polling; overlapping ticks skip while a poll call is in flight
    flow.start()
    call3 = api.code_calls[2]
    call3.succeeded.emit({"device_code": "good-dev", "user_code": "GOOD-123", "verification_uri": f"{BASE_URL}/device"})
    assert codes == ["GOOD-123"]
    assert opened_urls == [f"{BASE_URL}/device"]

    flow._tick()
    assert len(api.poll_calls) == 1
    flow._tick()  # previous poll still in flight -> must skip
    assert len(api.poll_calls) == 1

    # Pending error clears _active_call so the next tick sends a fresh poll
    _, poll1 = api.poll_calls[0]
    poll1.failed.emit(ApiError("pending", code="authorization_pending"))
    poll1.finished.emit()
    flow._tick()
    assert len(api.poll_calls) == 2

    # Cancelling aborts the active poll and ignores its late token delivery
    _, poll2 = api.poll_calls[1]
    flow.cancel()
    assert poll2.aborted is True
    poll2.succeeded.emit({"access_token": "late-tok"})
    assert signed_in == []
    assert failures == []


# ---------------------------------------------------------------------------
# DID-17 (A1-13, A1-14): CNG handle cleanup & settings.save() OSError safety
# ---------------------------------------------------------------------------


def test_cng_provider_closes_algorithm_handle_on_property_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    for fail_on in ("set", "get"):
        closed_handles: list[int] = []
        opened_handle_value = 0x123456

        class FakeBcrypt:
            def BCryptOpenAlgorithmProvider(self, out_ptr: Any, *_args: Any) -> int:
                out_ptr._obj.value = opened_handle_value
                return 0

            def BCryptSetProperty(self, *_args: Any) -> int:
                return 0xC0000001 if fail_on == "set" else 0

            def BCryptGetProperty(self, *_args: Any) -> int:
                return 0xC0000001 if fail_on == "get" else 0

            def BCryptCloseAlgorithmProvider(self, handle: Any, _flags: int) -> int:
                closed_handles.append(handle.value)
                return 0

        monkeypatch.setattr(cng, "_bcrypt", FakeBcrypt())
        provider = cng._Provider()
        with pytest.raises(CryptoError):
            provider.acquire()

        assert closed_handles == [opened_handle_value], f"handle leaked when {fail_on} property failed"
        assert provider._handle is None


def test_settings_save_returns_false_when_settings_path_raises_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_path() -> Path:
        raise OSError("cannot create directory")

    monkeypatch.setattr(settings_mod, "settings_path", broken_path)
    assert settings_mod.save(Settings(auto_backup=True)) is False


def test_save_reply_writes_atomically_and_preserves_target_on_replace_failure(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _DownloadReply(QObject):
        def __init__(self, payload: bytes) -> None:
            super().__init__()
            self._payload = payload
            self.deleted = False

        def error(self) -> QNetworkReply.NetworkError:
            return QNetworkReply.NetworkError.NoError

        def readAll(self) -> bytes:
            return self._payload

        def deleteLater(self) -> None:
            self.deleted = True

    target = tmp_path / "nested" / "backup.zip"
    ok_reply = _DownloadReply(b"initial-zip")
    assert api_mod.save_reply(cast(QNetworkReply, ok_reply), target) is None
    assert target.read_bytes() == b"initial-zip"
    assert ok_reply.deleted is True
    assert list(target.parent.glob("*.tmp")) == []

    def fail_replace(_src: str | os.PathLike[str], _dst: str | os.PathLike[str]) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(api_mod.os, "replace", fail_replace)
    fail_reply = _DownloadReply(b"new-zip")
    err = api_mod.save_reply(cast(QNetworkReply, fail_reply), target)
    assert err is not None and err.code == "write_failed"
    assert target.read_bytes() == b"initial-zip"
    assert fail_reply.deleted is True
    assert list(target.parent.glob("*.tmp")) == []
