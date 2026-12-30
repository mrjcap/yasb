"""Regression tests for bar autohide safe-zone bounds and OBS closeCode 4009 / IPv6 handling."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from PyQt6.QtCore import QEvent, QPoint, QRect, QUrl
from PyQt6.QtNetwork import QAbstractSocket
from PyQt6.QtWebSockets import QWebSocketProtocol

from core.bar import autohide as autohide_mod
from core.bar.autohide import AutoHideManager
from core.services.obs.studio import WRONG_PASSWORD, ObsConnection, idle_state


def test_safe_zone_span_strict_bounds_and_leave_timer(monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = AutoHideManager.__new__(AutoHideManager)
    screen = SimpleNamespace(geometry=lambda: QRect(0, 0, 1920, 1080))
    timer_state = {"active": False}

    def start_timer(_ms: int) -> None:
        timer_state["active"] = True

    def stop_timer() -> None:
        timer_state["active"] = False

    mgr._enabled = True  # pyright: ignore[reportPrivateUsage]
    mgr._hide_timer = cast(  # pyright: ignore[reportPrivateUsage]
        Any,
        SimpleNamespace(isActive=lambda: timer_state["active"], start=start_timer, stop=stop_timer),
    )
    mgr.bar = cast(
        Any,
        SimpleNamespace(
            screen=lambda: screen,
            config=SimpleNamespace(vertical=False, edge="top"),
            geometry=lambda: QRect(400, 10, 800, 32),
        ),
    )
    assert mgr.is_mouse_in_safe_zone(QPoint(500, 5), QRect(400, 10, 800, 32)) is True
    assert mgr.is_mouse_in_safe_zone(QPoint(100, 5), QRect(400, 10, 800, 32)) is False
    assert mgr.is_mouse_in_safe_zone(QPoint(500, 10), QRect(400, 10, 800, 32)) is False

    monkeypatch.setattr(autohide_mod.QCursor, "pos", lambda: QPoint(500, 5))
    mgr.eventFilter(mgr.bar, QEvent(QEvent.Type.Leave))
    assert timer_state["active"] is True


def test_obs_stale_4009_and_ipv6_url() -> None:
    opened: list[QUrl] = []

    class _FakeSocket:
        def __init__(self) -> None:
            self.code = QWebSocketProtocol.CloseCode.CloseCodeNormal

        def state(self) -> QAbstractSocket.SocketState:
            return QAbstractSocket.SocketState.UnconnectedState

        def open(self, url: QUrl) -> None:
            opened.append(url)

        def closeCode(self) -> QWebSocketProtocol.CloseCode:
            return self.code

        def blockSignals(self, _flag: bool) -> bool:
            return False

        def abort(self) -> None:
            pass

    def noop_ms(_ms: int) -> None:
        pass

    conn = ObsConnection.__new__(ObsConnection)
    conn.host = "::1"
    conn.port = 4455
    conn.password = "secret"
    conn.connected = False
    conn.error = ""
    conn.state = idle_state()
    conn._closed = False  # pyright: ignore[reportPrivateUsage]
    conn._in_lost = False  # pyright: ignore[reportPrivateUsage]
    conn._awaiting_identify = False  # pyright: ignore[reportPrivateUsage]
    sock = _FakeSocket()
    conn._socket = cast(Any, sock)  # pyright: ignore[reportPrivateUsage]
    conn._timer = cast(Any, SimpleNamespace(stop=lambda: None, start=noop_ms, isActive=lambda: False))  # pyright: ignore[reportPrivateUsage]
    conn._poll = cast(Any, SimpleNamespace(stop=lambda: None))  # pyright: ignore[reportPrivateUsage]
    conn._handshake_timer = cast(Any, SimpleNamespace(stop=lambda: None, start=noop_ms))  # pyright: ignore[reportPrivateUsage]
    conn.changed = cast(Any, SimpleNamespace(emit=lambda: None))

    conn.fetch()
    assert opened[-1].toString() == "ws://[::1]:4455"

    conn._awaiting_identify = True  # pyright: ignore[reportPrivateUsage]
    sock.code = QWebSocketProtocol.CloseCode(4009)
    conn._lost()  # pyright: ignore[reportPrivateUsage]
    assert conn.error == WRONG_PASSWORD

    conn.fetch()
    conn._lost()  # pyright: ignore[reportPrivateUsage]
    assert conn.error == ""
