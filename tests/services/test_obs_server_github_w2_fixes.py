# pyright: reportPrivateUsage=false

import http.client
import io
import json
import os
import ssl
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, QObject
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtNetwork import QAbstractSocket, QHostAddress
from PyQt6.QtWebSockets import QWebSocket, QWebSocketServer

from core.services.github import auth
from core.services.github.api import GitHubDataManager
from core.services.github.notifications import GitHubNotifications
from core.services.obs import studio as studio_module
from core.services.obs.studio import ObsConnection, ObsStudio
from core.services.server_monitor import worker as sm_worker
from core.services.server_monitor.worker import _cert_not_after, _check_ssl_expiry, _ssl_context, check_server
from tests.services.test_server_monitor import (
    CERT_UTC_TIME,
    CERT_UTC_TIME_EXPIRY,
    CERT_UTC_TIME_KEY,
)
from tests.support.qt import wait


def _until(condition: Callable[[], Any], timeout_ms: int = 3000) -> None:
    for _ in range(timeout_ms // 10):
        if condition():
            return
        wait(10)
    assert condition()


def _studio(port: int, password: str = "") -> ObsStudio:
    obs_studio = ObsStudio()
    obs_studio.setProperty("host", "127.0.0.1")
    obs_studio.setProperty("port", port)
    obs_studio.setProperty("password", password)
    return obs_studio


class _ControllableObsServer(QObject):
    """Local WebSocket server with explicit control over handshake stages and failed responses."""

    def __init__(self, *, auto_hello: bool = True, auto_identify: bool = True) -> None:
        super().__init__()
        self.auto_hello = auto_hello
        self.auto_identify = auto_identify
        self.server = QWebSocketServer("obs-test", QWebSocketServer.SslMode.NonSecureMode, self)
        assert self.server.listen(QHostAddress(QHostAddress.SpecialAddress.LocalHost), 0)
        self.port = self.server.serverPort()
        self.server.newConnection.connect(self._accept)
        self.clients: list[QWebSocket] = []
        self.received_ops: list[tuple[int, dict[str, Any]]] = []
        self.fail_next_get_record = False
        self.answers: dict[str, dict[str, Any]] = {}

    def _accept(self) -> None:
        client = self.server.nextPendingConnection()
        assert client is not None
        self.clients.append(client)

        def on_text(text: str) -> None:
            msg = json.loads(text)
            op = int(msg["op"])
            data = dict(msg.get("d") or {})
            self.received_ops.append((op, data))
            if op == 1 and self.auto_identify:
                self.send_identified(client)
            elif op == 6:
                kind = str(data["requestType"])
                if kind == "GetRecordStatus" and self.fail_next_get_record:
                    self.fail_next_get_record = False
                    self.send(
                        client,
                        7,
                        {
                            "requestType": kind,
                            "requestId": data["requestId"],
                            "requestStatus": {"result": False, "code": 207, "comment": "Not ready"},
                        },
                    )
                else:
                    self.send(
                        client,
                        7,
                        {
                            "requestType": kind,
                            "requestId": data["requestId"],
                            "requestStatus": {"result": True, "code": 100},
                            "responseData": self.answers.get(kind, {}),
                        },
                    )

        client.textMessageReceived.connect(on_text)
        if self.auto_hello:
            self.send_hello(client)

    def send_hello(self, client: QWebSocket) -> None:
        self.send(client, 0, {"obsWebSocketVersion": "5.5.0", "rpcVersion": 1})

    def send_identified(self, client: QWebSocket) -> None:
        self.send(client, 2, {"negotiatedRpcVersion": 1})

    def send(self, client: QWebSocket, op: int, data: dict[str, Any]) -> None:
        client.sendTextMessage(json.dumps({"op": op, "d": data}))

    def stop(self) -> None:
        for client in self.clients:
            client.close()
        self.server.close()


@pytest.fixture
def clean_obs(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(ObsConnection, "_feeds", {})
    monkeypatch.setattr(studio_module, "RETRY_MS", 40)
    monkeypatch.setattr(studio_module, "HANDSHAKE_TIMEOUT_MS", 2000)
    yield
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


# ---- OBS-1: No OP_REQUEST before OP_IDENTIFIED, and ignore pre-identified events/responses ----


def test_obs1_request_and_messages_gated_on_identified(clean_obs: None) -> None:
    server = _ControllableObsServer(auto_hello=True, auto_identify=False)
    watched = _studio(server.port)
    try:
        _until(lambda: len(server.clients) == 1 and any(op == 1 for op, _ in server.received_ops))
        conn = watched._connection
        assert conn is not None
        assert conn._socket.state() == QAbstractSocket.SocketState.ConnectedState
        assert not conn.connected

        # Hotkey request before OP_IDENTIFIED must be dropped instead of triggering close code 4007
        watched.toggleRecord()
        conn.request("ToggleStream")

        # Pre-identified OP_EVENT and OP_RESPONSE must be ignored without mutating state or starting _poll
        server.send(
            server.clients[0],
            5,
            {
                "eventType": "RecordStateChanged",
                "eventData": {"outputActive": True, "outputState": "OBS_WEBSOCKET_OUTPUT_STARTED"},
            },
        )
        server.send(
            server.clients[0],
            7,
            {
                "requestType": "GetRecordStatus",
                "requestId": "pre",
                "requestStatus": {"result": True, "code": 100},
                "responseData": {"outputActive": True, "outputPaused": False, "outputDuration": 9000},
            },
        )
        wait(40)

        assert not any(op == 6 for op, _ in server.received_ops)
        assert not watched.property("connected")
        assert watched.property("recording")["active"] is False
        assert not conn._poll.isActive()

        # Once OP_IDENTIFIED arrives, requests are allowed
        server.send_identified(server.clients[0])
        _until(lambda: watched.property("connected"))
        watched.toggleRecord()
        _until(lambda: any(op == 6 and data.get("requestType") == "ToggleRecord" for op, data in server.received_ops))
    finally:
        watched.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        server.stop()


# ---- OBS-2: Failed OP_RESPONSE must not wipe active recording or stop _poll ----


def test_obs2_failed_response_preserves_recording_and_poll(clean_obs: None) -> None:
    server = _ControllableObsServer()
    server.answers["GetRecordStatus"] = {"outputActive": True, "outputPaused": False, "outputDuration": 4200}
    watched = _studio(server.port)
    try:
        _until(lambda: watched.property("connected") and watched.property("recording")["active"])
        conn = watched._connection
        assert conn is not None
        assert conn._poll.isActive()

        # Failed OP_RESPONSE with missing responseData, failed with empty dict, and malformed non-dict payloads
        server.send(
            server.clients[0],
            7,
            {
                "requestType": "GetRecordStatus",
                "requestId": "fail-1",
                "requestStatus": {"result": False, "code": 207},
            },
        )
        server.send(
            server.clients[0],
            7,
            {
                "requestType": "GetRecordStatus",
                "requestId": "fail-2",
                "requestStatus": {"result": False, "code": 500},
                "responseData": {},
            },
        )
        server.clients[0].sendTextMessage("[1, 2, 3]")
        server.clients[0].sendTextMessage('{"op": 7, "d": []}')
        wait(40)

        assert watched.property("recording") == {"active": True, "paused": False, "duration": 4200}
        assert conn._poll.isActive()
    finally:
        watched.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        server.stop()


# ---- OBS-3: Last user leaving closes socket, stops _poll/_handshake_timer/_timer in PendingDelete ----


def test_obs3_last_user_leave_stops_orphan_activity_before_deferred_delete(clean_obs: None) -> None:
    server = _ControllableObsServer()
    server.answers["GetRecordStatus"] = {"outputActive": True, "outputPaused": False, "outputDuration": 1500}
    watched = _studio(server.port)
    try:
        _until(lambda: watched.property("connected") and watched.property("recording")["active"])
        conn = watched._connection
        assert conn is not None
        assert conn._poll.isActive()
        assert conn._socket.state() == QAbstractSocket.SocketState.ConnectedState

        # Switch port so watched leaves conn -> conn enters PendingDelete (before DeferredDelete runs)
        conn.changed.disconnect(watched.obsChanged)
        conn.leave(watched)
        watched._connection = None

        assert conn._closed is True
        assert not conn._poll.isActive()
        assert not conn._timer.isActive()
        assert not conn._handshake_timer.isActive()
        assert conn._socket.state() == QAbstractSocket.SocketState.UnconnectedState

        # Late calls during PendingDelete must remain no-ops and never re-arm retry or reopen socket
        conn._lost()
        conn.fetch()
        conn._ask_times()
        conn._message(json.dumps({"op": 0, "d": {"obsWebSocketVersion": "5.5.0"}}))
        assert not conn._timer.isActive()
        assert not conn._poll.isActive()
        assert not conn._handshake_timer.isActive()
        assert conn._socket.state() == QAbstractSocket.SocketState.UnconnectedState
    finally:
        watched.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        server.stop()


# ---- OBS-4: Non-reentrant _lost() and handshake timeout recovery ----


def test_obs4_lost_non_reentrant_and_eviction_in_changed_does_not_rearm(
    clean_obs: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    depth = 0
    max_depth = 0
    orig_lost = ObsConnection._lost

    def tracked_lost(self_conn: ObsConnection, *args: object) -> None:
        nonlocal depth, max_depth
        depth += 1
        max_depth = max(max_depth, depth)
        try:
            orig_lost(self_conn, *args)
        finally:
            depth -= 1

    monkeypatch.setattr(ObsConnection, "_lost", tracked_lost)

    server = _ControllableObsServer()
    watched = _studio(server.port)
    try:
        _until(lambda: watched.property("connected"))
        conn = watched._connection
        assert conn is not None

        # Trigger _lost while Connected (simulating errorOccurred(RemoteHostClosedError) -> abort())
        conn._socket.errorOccurred.emit(QAbstractSocket.SocketError.RemoteHostClosedError)
        assert max_depth == 1
        assert conn._socket.state() == QAbstractSocket.SocketState.UnconnectedState
        assert not conn.connected
        assert conn._timer.isActive()

        # Reconnect, then evict the connection from inside a changed-signal listener during _lost()
        _until(lambda: watched.property("connected"))
        evicted = False

        def on_changed() -> None:
            nonlocal evicted
            if not evicted and not conn.connected:
                evicted = True
                conn.changed.disconnect(watched.obsChanged)
                conn.leave(watched)
                watched._connection = None

        conn.changed.connect(on_changed)
        conn._socket.errorOccurred.emit(QAbstractSocket.SocketError.RemoteHostClosedError)
        assert max_depth == 1
        assert evicted is True
        assert conn._closed is True
        assert not conn._timer.isActive()
    finally:
        watched.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        server.stop()


def test_obs4_handshake_timeout_aborts_stalled_peer_and_retries(
    clean_obs: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(studio_module, "HANDSHAKE_TIMEOUT_MS", 80)
    monkeypatch.setattr(studio_module, "RETRY_MS", 40)

    class _FirstStallsServer(_ControllableObsServer):
        def _accept(self) -> None:
            self.auto_hello = len(self.clients) >= 1
            super()._accept()

    server = _FirstStallsServer(auto_hello=False, auto_identify=True)
    watched = _studio(server.port)
    try:
        _until(lambda: watched.property("connected") and len(server.clients) >= 2)
        conn = watched._connection
        assert conn is not None
        assert not conn._handshake_timer.isActive()
    finally:
        watched.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        server.stop()


# ---- GitHub fixtures ----


@pytest.fixture
def clean_github(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(auth, "get_saved_token", lambda: "")
    fresh: dict[str, Any] = {
        "_shared_data": [],
        "_callbacks": [],
        "_timer": None,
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


class _FakeHttpResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


# ---- GHN-1: request_device_code wraps all read/parse errors; signIn always terminates ----


def _raise_error(exc: BaseException) -> Callable[..., Any]:
    def _fn(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    return _fn


def _return_response(body: bytes) -> Callable[..., Any]:
    def _fn(*_args: Any, **_kwargs: Any) -> _FakeHttpResponse:
        return _FakeHttpResponse(body)

    return _fn


@pytest.mark.parametrize(
    "factory",
    [
        _raise_error(TimeoutError("read timed out")),
        _raise_error(http.client.RemoteDisconnected("peer closed")),
        _raise_error(OSError("connection reset")),
        _return_response(b"<html>captive portal</html>"),
        _return_response(b"[1, 2, 3]"),
    ],
    ids=["timeout", "http_exception", "os_error", "html_body", "json_list"],
)
def test_ghn1_request_device_code_always_raises_runtime_error(
    monkeypatch: pytest.MonkeyPatch, factory: Callable[..., Any]
) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", factory)
    with pytest.raises(RuntimeError):
        auth.request_device_code()


@pytest.mark.parametrize(
    "request_fn",
    [
        _raise_error(ValueError("unexpected parse bug")),
        lambda: {"device_code": "dev", "user_code": "U", "verification_uri": "https://github.com", "interval": True},
    ],
    ids=["non_runtime_exception", "bool_interval"],
)
def test_ghn1_signin_always_terminates_and_clears_auth_busy(
    clean_github: None, monkeypatch: pytest.MonkeyPatch, request_fn: Callable[[], Any]
) -> None:
    monkeypatch.setattr(auth, "request_device_code", request_fn)
    svc = GitHubNotifications()
    try:
        _until(lambda: not svc._fetch_timer.isActive())
        svc.signIn()
        _until(lambda: not svc.property("authBusy") and bool(svc.property("error")))
        assert not svc.property("authBusy")
        assert svc.property("error")
    finally:
        svc.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


# ---- GHN-2: Destroying GitHubNotifications cancels active OAuth polling ----


def test_ghn2_destroy_cancels_oauth_polling(clean_github: None, monkeypatch: pytest.MonkeyPatch) -> None:
    poll_entered = threading.Event()
    stop_observed = threading.Event()
    captured_stop: list[Callable[[], bool]] = []

    monkeypatch.setattr(
        auth,
        "request_device_code",
        lambda: {"device_code": "dev", "user_code": "ABCD-1234", "verification_uri": "https://github.com/login/device"},
    )

    def fake_poll(
        _device_code: str,
        _interval: int,
        _on_success: Callable[[str], None],
        _on_error: Callable[[str], None],
        stop_flag: Callable[[], bool],
        **_kwargs: Any,
    ) -> None:
        captured_stop.append(stop_flag)
        poll_entered.set()
        for _ in range(300):
            if stop_flag():
                stop_observed.set()
                return
            threading.Event().wait(0.01)

    monkeypatch.setattr(auth, "poll_for_token", fake_poll)
    svc = GitHubNotifications()
    _until(lambda: not svc._fetch_timer.isActive())
    svc.signIn()
    assert poll_entered.wait(2.0)
    assert captured_stop and captured_stop[0]() is False

    # Destroying the widget must flip stop_flag() to True immediately
    svc.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)

    assert stop_observed.wait(2.0)
    assert captured_stop[0]() is True


# ---- GHN-3: poll_for_token cancel TOCTOU, missing token, slow_down interval, HTTPError, expires_in ----


def _noop_sleep(_seconds: float) -> None:
    return None


def test_ghn3_poll_cancel_toctou_prevents_save_and_callbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    cancelled = False
    saved: list[str] = []
    successes: list[str] = []
    errors: list[str] = []

    def fake_save(tok: str) -> bool:
        saved.append(tok)
        return True

    monkeypatch.setattr(auth.time, "sleep", _noop_sleep)
    monkeypatch.setattr(auth, "save_token", fake_save)

    def fake_urlopen(_req: urllib.request.Request, timeout: float = 15) -> _FakeHttpResponse:
        nonlocal cancelled
        cancelled = True
        return _FakeHttpResponse(b'{"access_token": "gho_after_cancel"}')

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    auth.poll_for_token("dev", 5, successes.append, errors.append, lambda: cancelled)

    assert saved == []
    assert successes == []
    assert errors == []


def test_ghn3_poll_missing_token_fails_without_infinite_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    errors: list[str] = []
    monkeypatch.setattr(auth.time, "sleep", _noop_sleep)

    def fake_urlopen(_req: urllib.request.Request, timeout: float = 15) -> _FakeHttpResponse:
        nonlocal calls
        calls += 1
        return _FakeHttpResponse(b"{}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    auth.poll_for_token("dev", 5, lambda _t: None, errors.append, lambda: False)

    assert calls == 1
    assert len(errors) == 1


def test_ghn3_poll_slow_down_honors_server_interval_and_http_error_distinguished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    responses = iter(
        [
            _FakeHttpResponse(b'{"error": "slow_down", "interval": 20}'),
            _FakeHttpResponse(b'{"access_token": "gho_ok"}'),
        ]
    )
    successes: list[str] = []

    def fake_urlopen(_req: urllib.request.Request, timeout: float = 15) -> _FakeHttpResponse:
        return next(responses)

    monkeypatch.setattr(auth.time, "sleep", sleeps.append)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    auth.poll_for_token("dev", 5, successes.append, lambda _e: None, lambda: False, save_fn=lambda _t: None)
    assert sleeps == [5, 20]
    assert successes == ["gho_ok"]

    # HTTPError (subclass of URLError) must report HTTP status rather than generic network error
    http_errors: list[str] = []

    def raise_429(_req: urllib.request.Request, timeout: float = 15) -> Any:
        raise urllib.error.HTTPError(
            "https://github.com/login/oauth/access_token",
            429,
            "Too Many Requests",
            Message(),
            io.BytesIO(b"rate limited"),
        )

    monkeypatch.setattr(urllib.request, "urlopen", raise_429)
    auth.poll_for_token("dev", 5, lambda _t: None, http_errors.append, lambda: False, save_fn=lambda _t: None)
    assert http_errors == ["GitHub returned HTTP 429."]


def test_ghn3_poll_enforces_client_side_expires_in_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    polls = 0
    errors: list[str] = []

    def fake_monotonic() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    def fake_urlopen(_req: urllib.request.Request, timeout: float = 15) -> _FakeHttpResponse:
        nonlocal polls
        polls += 1
        return _FakeHttpResponse(b'{"error": "authorization_pending"}')

    monkeypatch.setattr(auth.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(auth.time, "sleep", fake_sleep)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    auth.poll_for_token("dev", 5, lambda _t: None, errors.append, lambda: False, save_fn=lambda _t: None, expires_in=12)

    assert polls == 2
    assert errors == ["Device code expired.\nPlease try again."]


# ---- GHN-4: Atomic save_token with parent mkdir and visible save-failure reporting ----


def test_ghn4_save_token_atomic_and_preserves_existing_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_file = tmp_path / "missing" / "nested" / "token"
    monkeypatch.setattr(auth, "_TOKEN_FILE", token_file)

    assert auth.save_token("gho_first") is True
    assert auth.get_saved_token() == "gho_first"
    assert [p.name for p in token_file.parent.iterdir()] == ["token"]

    # Failing os.replace must leave previous token intact and clean up temp file
    monkeypatch.setattr(os, "replace", _raise_error(OSError("disk full")))
    assert auth.save_token("gho_second") is False
    assert auth.get_saved_token() == "gho_first"
    assert [p.name for p in token_file.parent.iterdir()] == ["token"]


def test_ghn4_receive_auth_reports_save_token_failure(clean_github: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_poll(*args: Any, **_kwargs: Any) -> None:
        args[2]("gho_new")

    def fail_save(_token: str) -> bool:
        return False

    monkeypatch.setattr(
        auth,
        "request_device_code",
        lambda: {"device_code": "dev", "user_code": "ABCD", "verification_uri": "https://github.com/login/device"},
    )
    monkeypatch.setattr(auth, "poll_for_token", fake_poll)
    monkeypatch.setattr(auth, "save_token", fail_save)

    svc = GitHubNotifications()
    try:
        _until(lambda: not svc._fetch_timer.isActive())
        svc.signIn()
        _until(lambda: not svc.property("authBusy") and bool(svc.property("error")))
        assert svc.property("error") == "Could not save GitHub sign-in token."
        assert svc.property("needsSignIn") is True
    finally:
        svc.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


# ---- GHN-5: OAuth error persistence/retry clear, PAT cancels signIn, destroyed callback safety, sibling clear ----


def test_ghn5_oauth_error_preserved_cleared_on_retry_and_pat_cancels_signin(
    clean_github: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    attempt = 0
    captured_stop: list[Callable[[], bool]] = []

    def fake_request_device_code() -> dict[str, Any]:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise RuntimeError("Device code expired.")
        gate.wait(2.0)
        return {"device_code": "dev", "user_code": "CODE", "verification_uri": "https://github.com/login/device"}

    def fake_poll(*args: Any, **_kwargs: Any) -> None:
        captured_stop.append(args[4])

    monkeypatch.setattr(auth, "request_device_code", fake_request_device_code)
    monkeypatch.setattr(auth, "poll_for_token", fake_poll)
    monkeypatch.setattr(GitHubDataManager, "_get_all_notifications", staticmethod(lambda *_args: []))

    svc = GitHubNotifications()
    try:
        _until(lambda: not svc._fetch_timer.isActive())

        # Attempt 1 fails -> OAuth error survives _publish() from filter toggles
        svc.signIn()
        _until(lambda: not svc.property("authBusy") and svc.property("error") == "Device code expired.")
        svc.setProperty("onlyUnread", True)
        svc.setProperty("reasonFilters", ["mention"])
        assert svc.property("error") == "Device code expired."

        # Attempt 2 clears stale error immediately under "Connecting to GitHub..."
        svc.signIn()
        assert svc.property("authBusy") is True
        assert svc.property("error") == ""

        # Configuring a non-empty PAT while signIn is active cancels signIn immediately
        svc.setProperty("token", "ghp_configured_pat")
        assert svc.property("authBusy") is False
        gate.set()
        _until(lambda: not svc._fetch_timer.isActive() and not svc.property("loading"))
        assert not svc.property("needsSignIn")
    finally:
        gate.set()
        svc.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


def test_ghn5_manager_callback_after_destroy_and_clearing_token_notifies_siblings(
    clean_github: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = [
        {
            "id": "1",
            "type": "Issue",
            "title": "Bug",
            "repository": "owner/repo",
            "url": "https://github.com/owner/repo/issues/1",
            "unread": True,
            "reason": "mention",
            "updated_at": "2026-10-29T08:00:00Z",
            "comment_count": None,
            "issue_state": "open",
        }
    ]
    monkeypatch.setattr(GitHubDataManager, "_get_all_notifications", staticmethod(lambda *_args: [dict(sample[0])]))

    first = GitHubNotifications()
    second = GitHubNotifications()
    first.setProperty("token", "ghp_shared")
    second.setProperty("token", "ghp_shared")
    try:
        _until(lambda: len(first.property("notifications")) == 1 and len(second.property("notifications")) == 1)

        # Clearing token to "" on first must notify sibling second so stale notifications disappear
        first.setProperty("token", "")
        _until(lambda: not first._fetch_timer.isActive())
        _until(lambda: second.property("notifications") == [] and second.property("needsSignIn"))
        assert first.property("notifications") == []
        assert second.property("unreadCount") == 0

        # Snapshot callback, destroy first, then invoke stale callback (worker-thread race) -> must not raise
        callback_copy = GitHubDataManager._callbacks[0]
        first.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        callback_copy([])
    finally:
        second.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


# ---- SMW-1: SSL expiry checks configured HTTPS target, rejects port 0, RFC 5280 UTCTime pivot 50 ----


def _der_tlv(tag: int, body: bytes) -> bytes:
    if len(body) < 0x80:
        return bytes([tag, len(body)]) + body
    len_bytes = len(body).to_bytes((len(body).bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(len_bytes)]) + len_bytes + body


def _synthetic_cert_der(not_after_tag: int, not_after_ascii: str) -> bytes:
    validity = _der_tlv(
        0x30, _der_tlv(0x17, b"260101000000Z") + _der_tlv(not_after_tag, not_after_ascii.encode("ascii"))
    )
    tbs = _der_tlv(
        0x30,
        _der_tlv(0xA0, _der_tlv(0x02, b"\x02"))
        + _der_tlv(0x02, b"\x01")
        + _der_tlv(0x30, b"")
        + _der_tlv(0x30, b"")
        + validity,
    )
    return _der_tlv(0x30, tbs)


def test_smw1_https_redirect_checks_configured_endpoint_cert(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _RedirectHandler(BaseHTTPRequestHandler):
        redirect_to = ""

        def do_GET(self) -> None:
            if self.path == "/redirect":
                self.send_response(301)
                self.send_header("Location", self.redirect_to)
            else:
                self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    def _start_server(use_tls: bool) -> tuple[ThreadingHTTPServer, int]:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
        if use_tls:
            cert_file = tmp_path / f"cert_{id(server)}.pem"
            cert_file.write_text(CERT_UTC_TIME + CERT_UTC_TIME_KEY)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(cert_file)
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        return server, int(server.server_address[1])

    checked_urls: list[str] = []
    orig_check_ssl = sm_worker._check_ssl_expiry

    def spy_check_ssl(url: str, context: ssl.SSLContext, timeout: int) -> int | None:
        checked_urls.append(url)
        return orig_check_ssl(url, context, timeout)

    monkeypatch.setattr(sm_worker, "_check_ssl_expiry", spy_check_ssl)

    https_a, port_a = _start_server(True)
    https_b, port_b = _start_server(True)
    http_c, port_c = _start_server(False)
    try:
        expected_a_days = (CERT_UTC_TIME_EXPIRY - datetime.now(UTC)).days
        configured_url = f"https://127.0.0.1:{port_a}/redirect"

        # HTTPS A -> 301 redirect to HTTPS B: must check A's cert, not B's
        _RedirectHandler.redirect_to = f"https://127.0.0.1:{port_b}/"
        status_https = check_server("Frontend", configured_url, False, True, 5)
        assert status_https["status"] == "Online"
        assert status_https["ssl"] == expected_a_days
        assert checked_urls == [configured_url]

        # HTTPS A -> 301 downgrade to HTTP C: must still check A's cert, not return None
        checked_urls.clear()
        _RedirectHandler.redirect_to = f"http://127.0.0.1:{port_c}/"
        status_downgrade = check_server("Frontend", configured_url, False, True, 5)
        assert status_downgrade["status"] == "Online"
        assert status_downgrade["ssl"] == expected_a_days
        assert checked_urls == [configured_url]
    finally:
        for srv in (https_a, https_b, http_c):
            srv.shutdown()
            srv.server_close()


def test_smw1_port_zero_rejected_and_rfc5280_utctime_pivot(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_connect(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("socket.create_connection must not be called for port 0")

    monkeypatch.setattr(sm_worker.socket, "create_connection", fail_connect)
    assert _check_ssl_expiry("https://127.0.0.1:0", _ssl_context(False), 2) is None

    # RFC 5280 UTCTime pivot: 00..49 -> 2000..2049, 50..99 -> 1950..1999
    assert _cert_not_after(_synthetic_cert_der(0x17, "000101000000Z")) == datetime(2000, 1, 1, 0, 0, 0, tzinfo=UTC)
    assert _cert_not_after(_synthetic_cert_der(0x17, "491231235959Z")) == datetime(2049, 12, 31, 23, 59, 59, tzinfo=UTC)
    assert _cert_not_after(_synthetic_cert_der(0x17, "500101000000Z")) == datetime(1950, 1, 1, 0, 0, 0, tzinfo=UTC)
    assert _cert_not_after(_synthetic_cert_der(0x17, "680615120000Z")) == datetime(1968, 6, 15, 12, 0, 0, tzinfo=UTC)
    assert _cert_not_after(_synthetic_cert_der(0x17, "690101000000Z")) == datetime(1969, 1, 1, 0, 0, 0, tzinfo=UTC)
    assert _cert_not_after(_synthetic_cert_der(0x18, "20521024170700Z")) == datetime(2052, 10, 24, 17, 7, 0, tzinfo=UTC)
