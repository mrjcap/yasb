# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

import ctypes
import threading
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, QObject
from PyQt6.QtGui import QGuiApplication

from core.services.github import auth
from core.services.github.api import GitHubDataManager
from core.services.github.notifications import GitHubNotifications
from core.services.server_monitor import service as sm_service
from core.services.server_monitor.servers import Server
from core.services.server_monitor.service import ServerCheckFeed, ServerSettings
from core.services.updates import monitor as updates_monitor
from core.services.updates import scoop, winget
from core.services.updates.monitor import SourceFeed
from core.utils.win32.constants import WAIT_OBJECT_0
from tests.support.qt import wait


def _until(condition: Callable[[], Any], steps: int = 300) -> None:
    for _ in range(steps):
        if condition():
            return
        wait(10)
    assert condition()


def _reset_source_feed(monkeypatch: pytest.MonkeyPatch) -> None:
    empty_installing: set[str] = set()
    monkeypatch.setattr(SourceFeed, "_feeds", {})
    monkeypatch.setattr(SourceFeed, "_installing_sources", empty_installing)
    monkeypatch.setattr(SourceFeed, "_active_check_gen", {})
    monkeypatch.setattr(SourceFeed, "_check_waiters", {})
    monkeypatch.setattr(SourceFeed, "_check_gen_counter", 0)


@pytest.fixture
def clean_github(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    fresh: dict[str, Any] = {
        "_shared_data": [],
        "_callbacks": [],
        "_timer": None,
        "_timer_interval": 300000,
        "_token": None,
        "_only_unread": True,
        "_max_notification": 50,
        "_reason_filters": None,
        "_show_comment_count": False,
        "_fetch_running": False,
        "_request": 0,
        "_error": "",
        "_rejected": False,
        "_token_session": 0,
        "_in_flight_read_ids": set(),
        "_in_flight_mark_all_read": False,
        "_syncing_read_counts": {},
        "_syncing_mark_all_count": 0,
    }
    for name, value in fresh.items():
        monkeypatch.setattr(GitHubDataManager, name, value)
    yield
    GitHubDataManager.stop()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


# ---------------------------------------------------------------------------
# UGS-001: SourceFeed._user_destroyed() must not clear _active_check_gen
#          while an in-flight check worker is still executing
# ---------------------------------------------------------------------------


def test_ugs001_evicting_last_waiter_keeps_check_gen_and_coalesces_new_feed(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_source_feed(monkeypatch)
    first_started = threading.Event()
    release_first = threading.Event()
    in_flight = 0
    max_in_flight = 0
    calls = 0

    def fake_check() -> dict[str, Any]:
        nonlocal in_flight, max_in_flight, calls
        calls += 1
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            first_started.set()
            release_first.wait(timeout=5)
            return {
                "updates": [{"id": "ffmpeg", "name": "ffmpeg", "installedVersion": "7.0", "availableVersion": "7.1"}]
            }
        finally:
            in_flight -= 1

    mod = SimpleNamespace(NAME="Scoop", installed=lambda: True, check=fake_check)
    monkeypatch.setattr(updates_monitor, "SOURCES", {"scoop": mod})
    monkeypatch.setattr(updates_monitor, "FIRST_CHECK_MS", {"scoop": 600_000})

    u1, u2 = QObject(), QObject()
    feed1 = SourceFeed.join(("scoop", 600_000), u1)
    feed2: SourceFeed | None = None
    try:
        feed1.fetch()
        assert first_started.wait(timeout=2)
        assert "scoop" in SourceFeed._active_check_gen

        # Evict feed1 while worker #1 is still running (e.g. packageInterval changed)
        feed1.leave(u1)
        assert feed1._evicted is True
        assert "scoop" in SourceFeed._active_check_gen
        assert "scoop" not in SourceFeed._check_waiters

        # New feed with different interval must coalesce onto worker #1 instead of spawning a 2nd check
        feed2 = SourceFeed.join(("scoop", 1_200_000), u2)
        feed2.fetch()
        assert calls == 1
        assert max_in_flight == 1
        assert feed2.loading is True

        release_first.set()
        _until(lambda: not feed2.loading)
        assert calls == 1
        assert max_in_flight == 1
        assert [u["id"] for u in feed2.updates] == ["ffmpeg"]
        assert "scoop" not in SourceFeed._active_check_gen
    finally:
        release_first.set()
        if feed2 is not None:
            feed2.leave(u2)


# ---------------------------------------------------------------------------
# UGS-002: scoop._run_process_tree() closes Job Object if Popen raises
# ---------------------------------------------------------------------------


def test_ugs002_scoop_closes_job_object_when_popen_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[int] = []
    monkeypatch.setattr(scoop, "_create_kill_on_close_job", lambda: 0xBEEF)
    monkeypatch.setattr(scoop, "CloseHandle", lambda h: closed.append(int(h)) or 1)

    def fail_popen(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("cannot execute cmd")

    monkeypatch.setattr(scoop.subprocess, "Popen", fail_popen)

    with pytest.raises(OSError, match="cannot execute cmd"):
        scoop._run_process_tree(["scoop", "status"], timeout_s=5)

    assert closed == [0xBEEF]


# ---------------------------------------------------------------------------
# UGS-003: winget._capture() cleans up handles & terminates child if
#          reader.start() or WaitForSingleObject() raises
# ---------------------------------------------------------------------------


def test_ugs003_winget_capture_cleans_up_handles_on_reader_start_error(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []

    class _FakeKernel32:
        def __init__(self) -> None:
            self._pipe = 0

        def CreatePipe(self, r_ptr: Any, w_ptr: Any, _sa: Any, _sz: int) -> int:
            self._pipe += 1
            r_ptr._obj.value = 0x1001 if self._pipe == 1 else 0x1003
            w_ptr._obj.value = 0x1002 if self._pipe == 1 else 0x1004
            return 1

        def CreatePseudoConsole(self, _sz: Any, _i: Any, _o: Any, _f: int, con_ptr: Any) -> int:
            con_ptr._obj.value = 0x2001
            return 0

        def InitializeProcThreadAttributeList(self, buf: Any, _c: int, _f: int, sz_ptr: Any) -> int:
            if buf is None:
                sz_ptr._obj.value = 64
                return 0
            return 1

        def UpdateProcThreadAttribute(self, *_args: Any) -> int:
            return 1

        def DeleteProcThreadAttributeList(self, _buf: Any) -> None:
            events.append("DeleteAttr")

        def CreateProcessW(self, *_args: Any) -> int:
            proc_ptr = _args[-1]
            proc_ptr._obj.hProcess = 0x3001
            proc_ptr._obj.hThread = 0x3002
            return 1

        def TerminateProcess(self, h: Any, _code: int) -> int:
            events.append(f"Terminate:{hex(h)}")
            return 1

        def WaitForSingleObject(self, _h: Any, _ms: int) -> int:
            return WAIT_OBJECT_0

        def ClosePseudoConsole(self, _h: Any) -> None:
            events.append("CloseConPTY")

        def CloseHandle(self, h: Any) -> int:
            val = h.value if hasattr(h, "value") else h
            events.append(f"Close:{hex(val)}")
            return 1

    monkeypatch.setattr(winget, "kernel32", _FakeKernel32())

    def fail_start(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", fail_start)

    with pytest.raises(RuntimeError, match="can't start new thread"):
        winget._capture("winget upgrade", timeout_s=1)

    assert "Terminate:0x3001" in events
    assert "Close:0x3001" in events
    assert "Close:0x3002" in events
    assert "CloseConPTY" in events
    assert "Close:0x1002" in events
    assert "Close:0x1003" in events
    assert "DeleteAttr" in events
    assert ctypes.sizeof(ctypes.c_void_p) > 0


# ---------------------------------------------------------------------------
# UGS-004: GitHubDataManager rolls back state if Thread.start() fails
# ---------------------------------------------------------------------------


def test_ugs004_github_thread_start_failure_rolls_back_all_in_flight_flags(
    clean_github: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_start(self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    with GitHubDataManager._lock:
        GitHubDataManager._token = "tok-1"
        GitHubDataManager._shared_data = [{"id": "n1", "unread": True}]

    with pytest.raises(RuntimeError, match="can't start new thread"):
        GitHubDataManager.fetch_notifications("tok-1")
    assert GitHubDataManager._fetch_running is False
    assert GitHubDataManager._in_flight_read_ids == set()
    assert GitHubDataManager._in_flight_mark_all_read is False

    with pytest.raises(RuntimeError, match="can't start new thread"):
        GitHubDataManager.mark_as_read("n1", token="tok-1")
    assert GitHubDataManager._syncing_read_counts == {}

    with pytest.raises(RuntimeError, match="can't start new thread"):
        GitHubDataManager.mark_all_as_read("tok-1")
    assert GitHubDataManager._syncing_mark_all_count == 0


# ---------------------------------------------------------------------------
# UGS-005: GitHubNotifications._receive_auth() aborts save/refresh if
#          authChanged listener cancels, restarts signIn, or sets a PAT
# ---------------------------------------------------------------------------


def test_ugs005_receive_auth_skips_save_when_auth_changed_cancels_or_sets_pat(
    clean_github: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved: list[str] = []
    monkeypatch.setattr(auth, "get_saved_token", lambda: "")
    monkeypatch.setattr(auth, "save_token", lambda tok: saved.append(tok) or True)

    svc = GitHubNotifications()
    try:
        _until(lambda: not svc._fetch_timer.isActive())
        svc._auth_busy = True
        svc._auth_session = 5

        fired = False

        def on_auth_changed() -> None:
            nonlocal fired
            if not fired and not svc._auth_busy:
                fired = True
                svc.cancelSignIn()

        svc.authChanged.connect(on_auth_changed)
        svc._receive_auth(5, "success", "gho_stale")
        assert fired is True
        assert saved == []
    finally:
        svc.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)

    svc2 = GitHubNotifications()
    try:
        _until(lambda: not svc2._fetch_timer.isActive())
        svc2._auth_busy = True
        svc2._auth_session = 7

        def set_pat_on_auth_changed() -> None:
            if not svc2._auth_busy:
                svc2._settings["token"] = "ghp_user_pat"

        svc2.authChanged.connect(set_pat_on_auth_changed)
        svc2._receive_auth(7, "success", "gho_should_not_overwrite")
        assert saved == []
    finally:
        svc2.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


# ---------------------------------------------------------------------------
# UGS-006: ServerCheckFeed.fetch() re-checks _stopped after changed.emit()
#          and rolls back loading/timer if run_in_worker raises
# ---------------------------------------------------------------------------


def test_ugs006_server_check_feed_stops_after_emit_and_rolls_back_worker_error(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ServerCheckFeed, "_feeds", {})
    worker_calls = 0

    def counting_worker(*_args: Any, **_kwargs: Any) -> None:
        nonlocal worker_calls
        worker_calls += 1

    monkeypatch.setattr(sm_service, "run_in_worker", counting_worker)
    key = ServerSettings(
        servers=(Server("Local", "http://127.0.0.1:8080"),),
        ssl_verify=True,
        ssl_check=False,
        timeout=2,
        interval=60,
        ssl_warning=14,
        notify_offline=False,
        notify_ssl=False,
    )

    user = QObject()
    feed = ServerCheckFeed.join(key, user)
    feed._timer.stop()
    feed.changed.connect(lambda: feed.leave(user))
    feed.fetch()
    assert feed._stopped.is_set()
    assert feed.loading is False
    assert worker_calls == 0

    def failing_worker(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("worker start failed")

    monkeypatch.setattr(sm_service, "run_in_worker", failing_worker)
    user2 = QObject()
    feed2 = ServerCheckFeed.join(key, user2)
    try:
        feed2._timer.stop()
        with pytest.raises(RuntimeError, match="worker start failed"):
            feed2.fetch()
        assert feed2.loading is False
        assert feed2._timer.isActive()
    finally:
        feed2.leave(user2)


# ---------------------------------------------------------------------------
# UGS-007: GitHubDataManager.fetch_profile() session/rejected fence & retry rollback
# ---------------------------------------------------------------------------


def test_ugs007_github_fetch_profile_fenced_on_reject_switch_and_recovers_after_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core.services.github.api import GitHubDataManager

    # Save & restore manager class state
    saved = (
        GitHubDataManager._token,
        GitHubDataManager._token_session,
        GitHubDataManager._request,
        GitHubDataManager._rejected,
        GitHubDataManager._profile,
        GitHubDataManager._profile_request,
    )
    try:
        GitHubDataManager._token = "tok_a"
        GitHubDataManager._token_session = 10
        GitHubDataManager._request = 5
        GitHubDataManager._rejected = False
        GitHubDataManager._profile = {}
        GitHubDataManager._profile_request = 0

        # 1. Transient _get_profile error unlocks _profile_request so retry succeeds
        calls = 0

        def flaky_get_profile(token: str) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("temporary network glitch")
            return {"login": f"user_{token}"}

        monkeypatch.setattr(GitHubDataManager, "_get_profile", classmethod(lambda cls, tok: flaky_get_profile(tok)))
        GitHubDataManager._fetch_profile("tok_a", session=10, req=5)
        assert GitHubDataManager._profile_request == 0
        assert GitHubDataManager.get_profile() == {}

        # 2. Rejected token prevents stale in-flight _fetch_profile from resurrecting _profile
        GitHubDataManager._rejected = True
        GitHubDataManager._fetch_profile("tok_a", session=10, req=5)
        assert GitHubDataManager.get_profile() == {}

        # 3. ABA token switch (tok_a session 10 -> tok_b -> tok_a session 12) drops stale session 10 response
        GitHubDataManager._rejected = False
        GitHubDataManager._token_session = 12
        GitHubDataManager._fetch_profile("tok_a", session=10, req=5)
        assert GitHubDataManager.get_profile() == {}

        # 4. Matching session & non-rejected commits profile and get_profile returns a shallow copy
        GitHubDataManager._fetch_profile("tok_a", session=12, req=5)
        prof = GitHubDataManager.get_profile()
        assert prof == {"login": "user_tok_a"}
        prof["login"] = "mutated_locally"
        assert GitHubDataManager.get_profile() == {"login": "user_tok_a"}

        # 5. Thread.start failure rolls back _profile_request so retries are not wedged
        class _FailThread:
            def __init__(self, *_a: Any, **_kw: Any) -> None:
                pass

            def start(self) -> None:
                raise RuntimeError("cannot spawn thread")

        monkeypatch.setattr("core.services.github.api.threading.Thread", _FailThread)
        GitHubDataManager._profile_request = 0
        with pytest.raises(RuntimeError, match="cannot spawn thread"):
            GitHubDataManager.fetch_profile()
        assert GitHubDataManager._profile_request == 0
    finally:
        (
            GitHubDataManager._token,
            GitHubDataManager._token_session,
            GitHubDataManager._request,
            GitHubDataManager._rejected,
            GitHubDataManager._profile,
            GitHubDataManager._profile_request,
        ) = saved
