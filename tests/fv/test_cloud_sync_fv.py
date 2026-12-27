# pyright: reportPrivateUsage=false, reportUnknownVariableType=false

"""Formal-verification regression tests for core.cloud (CLOUD-001 .. CLOUD-004)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtGui import QGuiApplication

from core.cloud.api import ApiError
from core.cloud.constants import SESSION_FILE, VAULT_FILE
from core.cloud.operations import BackupOperation, Operations, RestoreOperation, SaveCopyOperation
from core.cloud.session import Session, Tokens
from core.cloud.ui import cloud as cloud_mod
from core.cloud.ui.cloud import Cloud
from core.cloud.workers import config_lock
from tests.support.qt import wait


class _StubCall(QObject):
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(object)
    finished = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        self.aborted = False

    def abort(self) -> None:
        self.aborted = True


# ---------------------------------------------------------------------------
# CLOUD-001: Uncancelled _settle timer & uncleared account across auth transitions
# ---------------------------------------------------------------------------


def test_startup_401_does_not_schedule_stale_settle_cancelling_sign_in(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(cloud_mod, "MIN_SPINNER_MS", 80)

    cloud = Cloud()
    cloud._session.tokens = Tokens(access_token="expired", email="a@example.com", user_id="u-a")
    cloud._session.master_key = b"a" * 32
    cloud._session.save()

    me_call = _StubCall()
    code_call = _StubCall()

    def fake_me() -> _StubCall:
        return me_call

    def fake_device_code(_label: str) -> _StubCall:
        return code_call

    monkeypatch.setattr(cloud._api, "me", fake_me)
    monkeypatch.setattr(cloud._api, "request_device_code", fake_device_code)

    cloud.start()
    assert cloud.page == "loading"

    # Simulate ApiClient._on_auth_failure firing first, then Cloud._on_account_failed.
    err = ApiError("Session expired", code="session_expired", status=401)
    cloud._api._on_auth_failure(err)
    me_call.failed.emit(err)

    assert cloud.page == "connect"
    assert cloud.signInState == "idle"
    assert cloud._account is None
    assert cloud._ops._account is None
    assert not cloud._settle_timer.isActive()

    # User immediately clicks Sign In within MIN_SPINNER_MS window.
    cloud.signIn()
    assert cloud.signInState == "connecting"

    # After MIN_SPINNER_MS elapses, no stale _show_connect timer may cancel sign-in.
    wait(120)
    assert cloud.signInState == "connecting"
    assert code_call.aborted is False
    cloud.shutdown()


def test_sign_out_cancels_pending_show_backups_settle_and_clears_account(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(cloud_mod, "MIN_SPINNER_MS", 80)

    cloud = Cloud()
    cloud._session.tokens = Tokens(access_token="tok-a", email="a@example.com", user_id="u-a")
    cloud._session.master_key = b"a" * 32
    cloud._session.save()

    me_call = _StubCall()
    list_calls: list[tuple[int, str]] = []

    def fake_me() -> _StubCall:
        return me_call

    def fake_logout() -> _StubCall:
        return _StubCall()

    def fake_list(offset: int = 0, search: str = "") -> _StubCall:
        list_calls.append((offset, search))
        return _StubCall()

    monkeypatch.setattr(cloud._api, "me", fake_me)
    monkeypatch.setattr(cloud._api, "logout", fake_logout)
    monkeypatch.setattr(cloud._api, "list_backups", fake_list)

    cloud.start()
    me_call.succeeded.emit(
        {
            "user": {"id": "u-a", "email": "a@example.com"},
            "access": {"can_read": True, "can_write": True},
        }
    )
    assert cloud._settle_timer.isActive()
    assert cloud._account is not None

    cloud.signOut()
    assert cloud.page == "connect"
    assert cloud._account is None
    assert cloud._ops._account is None
    assert not cloud._settle_timer.isActive()

    wait(120)
    assert cloud.page == "connect"
    assert list_calls == []


# ---------------------------------------------------------------------------
# CLOUD-002: Session.save() rolls back vault.bin when session.bin replace fails
# ---------------------------------------------------------------------------


def test_session_save_rolls_back_vault_when_session_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    user_a = Session()
    user_a.tokens = Tokens(access_token="tok-a", device_token="dev-a", email="a@example.com", user_id="u-a")
    user_a.master_key = b"a" * 32
    user_a.save()

    real_replace = os.replace

    def fail_session_replace(src: Any, dst: Any) -> None:
        if Path(dst).name == SESSION_FILE:
            raise OSError("session locked")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_session_replace)

    user_b = Session()
    user_b.tokens = Tokens(access_token="tok-b", device_token="dev-b", email="b@example.com", user_id="u-b")
    user_b.master_key = b"b" * 32
    user_b.save()

    monkeypatch.setattr(os, "replace", real_replace)

    reloaded = Session()
    assert reloaded.load() is True
    assert reloaded.tokens.user_id == "u-a"
    assert reloaded.master_key == b"a" * 32


def test_session_save_unlinks_new_vault_when_no_prior_vault_and_session_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    real_replace = os.replace

    def fail_session_replace(src: Any, dst: Any) -> None:
        if Path(dst).name == SESSION_FILE:
            raise OSError("disk error")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_session_replace)

    fresh = Session()
    fresh.tokens = Tokens(access_token="tok-b", email="b@example.com", user_id="u-b")
    fresh.master_key = b"b" * 32
    fresh.save()

    assert not (fresh.directory / VAULT_FILE).exists()
    assert not (fresh.directory / SESSION_FILE).exists()


# ---------------------------------------------------------------------------
# CLOUD-003: Session.load() clears stale tokens on missing/locked files
# ---------------------------------------------------------------------------


def test_session_load_clears_stale_tokens_when_file_missing_or_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    # 1. Missing session.bin must clear both master_key and tokens.
    session = Session()
    session.tokens = Tokens(access_token="stale", device_token="dev-a", email="a@example.com", user_id="u-a")
    session.master_key = b"a" * 32
    assert session.load() is False
    assert session.master_key is None
    assert session.tokens == Tokens()

    # 2. Transient PermissionError must clear in-memory tokens while keeping files on disk.
    saved = Session()
    saved.tokens = Tokens(access_token="tok-a", device_token="dev-a", email="a@example.com", user_id="u-a")
    saved.master_key = b"a" * 32
    saved.save()

    real_read_bytes = Path.read_bytes

    def raise_perm(self: Path) -> bytes:
        if self.name == SESSION_FILE:
            raise PermissionError("locked")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", raise_perm)
    locked = Session()
    locked.tokens = Tokens(access_token="stale-2", device_token="dev-old", email="old@example.com", user_id="u-old")
    locked.master_key = b"z" * 32
    assert locked.load() is False
    assert locked.master_key is None
    assert locked.tokens == Tokens()
    assert (saved.directory / SESSION_FILE).is_file()
    assert (saved.directory / VAULT_FILE).is_file()


# ---------------------------------------------------------------------------
# CLOUD-004: Re-entrant cancel during busy.emit(True) must not start or leak lock
# ---------------------------------------------------------------------------


def test_reentrant_cancel_during_busy_prevents_operation_start_and_lock_leak(
    qapp: QGuiApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    session = Session()
    session.master_key = b"k" * 32
    from core.cloud.api import ApiClient

    api = ApiClient(session)
    ops = Operations(api, session)

    def cancel_on_busy(running: bool) -> None:
        if running:
            ops.cancel_active()

    ops.busy.connect(cancel_on_busy)
    ops.restore("snap-reentrant")

    assert ops._active is None
    probe = config_lock()
    assert probe.tryLock(0), "cloud.lock leaked after re-entrant cancel"
    probe.unlock()

    # Direct start() after cancel() must also be a no-op for all Operation subclasses.
    backup_op = BackupOperation(api, session, note="n", max_total_bytes=1024)
    backup_op.cancel()
    backup_op.start()
    assert backup_op.worker_thread() is None

    restore_op = RestoreOperation(api, session, "snap-direct")
    restore_op.cancel()
    restore_op.start()
    assert restore_op._reply is None

    save_op = SaveCopyOperation(api, session, "snap-direct", tmp_path / "out")
    save_op.cancel()
    save_op.start()
    assert save_op._reply is None

    probe2 = config_lock()
    assert probe2.tryLock(0), "cloud.lock claimed by cancelled operation"
    probe2.unlock()
