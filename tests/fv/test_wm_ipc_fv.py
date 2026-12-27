# pyright: reportPrivateUsage=false

from __future__ import annotations

from unittest.mock import patch

from PyQt6.QtGui import QGuiApplication
from PyQt6.QtNetwork import QAbstractSocket, QHostAddress
from PyQt6.QtWebSockets import QWebSocketServer

from core.services.glazewm.client import GlazewmClient
from tests.support.qt import wait


def test_wm_001_close_during_connected_status_callback_prevents_initial_send(qapp: QGuiApplication) -> None:
    """Reproduce WM-001 against a real QWebSocketServer handshake.

    Qt emits stateChanged(ConnectedState) before connected(). When a
    glazewm_connection_status(True) subscriber calls client.close() synchronously,
    QWebSocket still emits connected() afterward with _closed=True and
    SocketState.UnconnectedState. _on_connected() must not send initial_messages.
    """
    server = QWebSocketServer("wm-001", QWebSocketServer.SslMode.NonSecureMode)
    assert server.listen(QHostAddress(QHostAddress.SpecialAddress.LocalHost), 0)
    uri = f"ws://127.0.0.1:{server.serverPort()}"
    server.newConnection.connect(lambda: server.nextPendingConnection())

    client = GlazewmClient(uri, ["sub -e focus_changed", "query monitors"])
    sent: list[str] = []
    connected_called = False
    statuses: list[bool] = []

    orig_on_connected = client._on_connected

    def spy_on_connected() -> None:
        nonlocal connected_called
        connected_called = True
        orig_on_connected()

    client._websocket.connected.disconnect(client._on_connected)
    client._websocket.connected.connect(spy_on_connected)

    def on_status(is_connected: bool) -> None:
        statuses.append(is_connected)
        if is_connected:
            client.close()

    client.glazewm_connection_status.connect(on_status)

    try:
        with patch.object(client._websocket, "sendTextMessage", side_effect=sent.append):
            client.connect()
            for _ in range(100):
                if connected_called:
                    break
                wait(10)
            assert connected_called is True
            assert client._closed is True
            assert sent == []
            assert statuses[-1] is False
    finally:
        client.close()
        server.close()


def test_wm_001_on_connected_and_state_changed_ignore_closed_client(qapp: QGuiApplication) -> None:
    """Direct guard test for _on_connected() and _on_state_changed(ConnectedState) when _closed is True."""
    client = GlazewmClient("ws://127.0.0.1:61997", ["sub -e focus_changed", "query monitors"])
    statuses: list[bool] = []
    client.glazewm_connection_status.connect(statuses.append)

    try:
        client._closed = True
        with (
            patch.object(client._websocket, "state", return_value=QAbstractSocket.SocketState.ConnectedState),
            patch.object(client._websocket, "sendTextMessage") as send_mock,
        ):
            client._on_state_changed(QAbstractSocket.SocketState.ConnectedState)
            client._on_connected()

            assert statuses == []
            assert send_mock.call_count == 0
    finally:
        client.close()


def test_wm_001_on_connected_ignores_unconnected_socket_even_when_open(qapp: QGuiApplication) -> None:
    """_on_connected() must not send if the socket is no longer in ConnectedState."""
    client = GlazewmClient("ws://127.0.0.1:61998", ["query monitors"])
    try:
        client._closed = False
        with (
            patch.object(client._websocket, "state", return_value=QAbstractSocket.SocketState.UnconnectedState),
            patch.object(client._websocket, "sendTextMessage") as send_mock,
        ):
            client._on_connected()
            assert send_mock.call_count == 0
    finally:
        client.close()
