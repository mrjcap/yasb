# pyright: reportPrivateUsage=false

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import pytest
from PyQt6 import sip
from PyQt6.QtCore import QObject, QRect, QUrl, pyqtSignal
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtNetwork import QAbstractSocket
from PyQt6.QtQml import QQmlComponent, QQmlEngine, QQmlError
from PyQt6.QtQuick import QQuickItem

from core.qml_types import register_qml_types
from core.services.glazewm import workspaces as glaze_ws_mod
from core.services.glazewm.binding_mode import GlazewmBindingModes
from core.services.glazewm.client import BindingMode, GlazewmClient, Monitor, TilingDirection, Workspace
from core.services.glazewm.tiling_direction import GlazewmTiling
from core.services.glazewm.workspaces import GlazewmWorkspaceList
from core.services.komorebi import workspaces as komo_ws_mod
from core.services.komorebi.client import KomorebiClient
from core.services.komorebi.workspaces import KomorebiWorkspacesModel
from core.utils.icons.service import IconService
from core.widget_files import BUILTIN_WIDGETS_DIR
from settings import QML_IMPORT_PATH
from tests.support.bar import make_bar
from tests.support.qt import wait

OLD_HANDLE = 101
NEW_HANDLE = 202
OTHER_HANDLE = 303


class FakeListener(QObject):
    state_changed = pyqtSignal(object)
    finished = pyqtSignal()

    def __init__(self, made: list[FakeListener]) -> None:
        super().__init__()
        self.started = False
        self.stopped = False
        made.append(self)

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def wait(self, _timeout: int = 0) -> bool:
        return True


def make_window(hwnd: int, title: str = "") -> dict[str, Any]:
    return {"hwnd": hwnd, "title": title, "exe": f"app{hwnd}.exe"}


def make_workspace(name: str, *windows: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name,
        "containers": {"elements": [{"windows": {"elements": [w], "focused": 0}} for w in windows], "focused": 0},
        "monocle_container": None,
        "maximized_window": None,
        "floating_windows": {"elements": [], "focused": 0},
        "layout": {"Default": "BSP"},
        "layer": "Tiling",
        "tile": True,
    }


def make_monitor(handle: int, workspaces: list[dict[str, Any]], focused: int = 0) -> dict[str, Any]:
    return {"id": handle, "workspaces": {"elements": workspaces, "focused": focused}}


def make_komorebi_state(*monitors: dict[str, Any], focused: int = 0) -> dict[str, Any]:
    return {
        "monitors": {"elements": list(monitors), "focused": focused},
        "float_override": False,
        "is_paused": False,
    }


def send(listener: FakeListener, state: dict[str, Any] | None) -> None:
    listener.state_changed.emit(state)
    wait(5)


@pytest.fixture
def komorebi_listeners(qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch) -> list[FakeListener]:
    made: list[FakeListener] = []
    monkeypatch.setattr(komo_ws_mod, "_feed", None)
    monkeypatch.setattr(komo_ws_mod, "KomorebiEventListener", lambda: FakeListener(made))
    return made


def make_komorebi_widget(engine: QQmlEngine) -> tuple[QQuickItem, list[str]]:
    register_qml_types()
    engine.addImportPath(QML_IMPORT_PATH)
    warnings: list[str] = []

    def collect(errors: list[QQmlError]) -> None:
        warnings.extend(error.toString() for error in errors)

    engine.warnings.connect(collect)
    path = BUILTIN_WIDGETS_DIR / "KomorebiWorkspaces" / "KomorebiWorkspaces.qml"
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(path)))
    bar = make_bar(engine)
    widget = component.beginCreate(engine.rootContext())
    assert isinstance(widget, QQuickItem), [error.toString() for error in component.errors()]
    component.setInitialProperties(widget, {"bar": bar})
    component.completeCreate()
    bar.setParent(widget)
    return widget, warnings


def _fixed_monitor(handle: int) -> Callable[[str], int]:
    def lookup(_name: str) -> int:
        return handle

    return lookup


def _noop_activate(_client: KomorebiClient, _monitor: int, _ws: int, wait: bool = False) -> None:
    return None


def _queue_worker(
    pending: list[tuple[Callable[[], object], Callable[[object, str], None]]],
) -> Callable[[Callable[[], object], Callable[[object, str], None], str], None]:
    def enqueue(work: Callable[[], object], done: Callable[[object, str], None], _msg: str) -> None:
        pending.append((work, done))

    return enqueue


# ---------------------------------------------------------------------------
# T04-1: Screen topology reconciliation after DPMS wake / HMONITOR changes
# ---------------------------------------------------------------------------


def test_komorebi_reconciles_on_screen_geometry_changed_after_dpms_wake(
    qapp: QGuiApplication, komorebi_listeners: list[FakeListener], monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = QGuiApplication.primaryScreen()
    assert primary is not None
    current_handle = OLD_HANDLE

    def lookup_monitor(_name: str) -> int:
        return current_handle

    monkeypatch.setattr(komo_ws_mod, "screen_monitor", lookup_monitor)

    model = KomorebiWorkspacesModel()
    try:
        send(komorebi_listeners[0], make_komorebi_state(make_monitor(OLD_HANDLE, [make_workspace("One")])))
        assert model.property("connected") is True
        assert model.property("monitorIndex") == 0
        assert [w["name"] for w in model.property("workspaces")] == ["One"]

        # WM reports updated HMONITOR ahead of Qt screen geometry after DPMS wake
        send(
            komorebi_listeners[0],
            make_komorebi_state(make_monitor(NEW_HANDLE, [make_workspace("One"), make_workspace("Two")])),
        )
        assert model.property("connected") is True
        assert model.property("monitorIndex") == -1
        assert model.property("workspaces") == []

        # Qt updates QScreen geometry -> model reconciles against cached WM state
        current_handle = NEW_HANDLE
        primary.geometryChanged.emit(QRect(0, 0, 1920, 1080))
        assert model.property("monitorIndex") == 0
        assert [w["name"] for w in model.property("workspaces")] == ["One", "Two"]
    finally:
        sip.delete(model)

    # Emitting screen signals after destruction must not raise
    primary.geometryChanged.emit(QRect(0, 0, 1280, 720))


def test_komorebi_reconciles_on_primary_and_added_screen_signals(
    qapp: QGuiApplication, komorebi_listeners: list[FakeListener], monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = QGuiApplication.primaryScreen()
    assert primary is not None
    handles = {primary.name(): OLD_HANDLE}

    def lookup_handle(name: str) -> int | None:
        return handles.get(name)

    monkeypatch.setattr(komo_ws_mod, "screen_monitor", lookup_handle)

    model = KomorebiWorkspacesModel()
    try:
        send(komorebi_listeners[0], make_komorebi_state(make_monitor(NEW_HANDLE, [make_workspace("Main")])))
        assert model.property("workspaces") == []

        # Primary screen changes to point at NEW_HANDLE
        handles[primary.name()] = NEW_HANDLE
        qapp.primaryScreenChanged.emit(primary)
        assert [w["name"] for w in model.property("workspaces")] == ["Main"]

        # Removing the watched screen drops the geometry binding safely
        handles[primary.name()] = OTHER_HANDLE
        qapp.screenRemoved.emit(primary)
        assert model.property("workspaces") == []

        # Re-adding the screen re-binds and reconciles
        handles[primary.name()] = NEW_HANDLE
        qapp.screenAdded.emit(primary)
        assert [w["name"] for w in model.property("workspaces")] == ["Main"]

        # Switching screenName rebinds geometryChanged to the target named screen
        class FakeScreen(QObject):
            geometryChanged = pyqtSignal(QRect)

            def name(self) -> str:
                return "DISPLAY2"

        second = FakeScreen()
        monkeypatch.setattr(QGuiApplication, "screens", staticmethod(lambda: [primary, second]))
        handles["DISPLAY2"] = OLD_HANDLE
        model.setProperty("screenName", "DISPLAY2")
        assert model._watched_screen is second
        assert model.property("workspaces") == []
        # Old primary geometry changes no longer drive this named-screen model
        handles["DISPLAY2"] = NEW_HANDLE
        primary.geometryChanged.emit(QRect(0, 0, 1920, 1080))
        assert model.property("workspaces") == []
        # Target screen geometry change reconciles immediately
        second.geometryChanged.emit(QRect(1920, 0, 1920, 1080))
        assert [w["name"] for w in model.property("workspaces")] == ["Main"]
    finally:
        sip.delete(model)

    qapp.primaryScreenChanged.emit(primary)
    qapp.screenAdded.emit(primary)
    qapp.screenRemoved.emit(primary)


def test_glazewm_reconciles_on_screen_geometry_and_topology_changes(
    qapp: QGuiApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = QGuiApplication.primaryScreen()
    assert primary is not None
    current_handle = OLD_HANDLE

    def lookup_monitor(_name: str) -> int:
        return current_handle

    monkeypatch.setattr(glaze_ws_mod, "screen_monitor", lookup_monitor)

    model = GlazewmWorkspaceList()
    model._start_timer.stop()
    try:
        model.setProperty("monitorExclusive", True)
        monitors = [
            Monitor(
                name="M1",
                hwnd=NEW_HANDLE,
                workspaces=[Workspace(name="1", display_name="One", focus=True, is_displayed=True)],
            ),
            Monitor(
                name="M2",
                hwnd=OTHER_HANDLE,
                workspaces=[Workspace(name="2", display_name="Two", focus=False, is_displayed=True)],
            ),
        ]
        # WM update arrives with NEW_HANDLE before Qt updates geometry (still OLD_HANDLE)
        model._on_data(monitors)
        assert model.property("workspaces") == []

        announced: list[bool] = []
        model.dataChanged.connect(lambda: announced.append(True))

        # Qt geometry settles -> reconciles immediately
        current_handle = NEW_HANDLE
        primary.geometryChanged.emit(QRect(0, 0, 1920, 1080))
        assert [w["name"] for w in model.property("workspaces")] == ["1"]
        assert len(announced) == 1

        # Primary screen changes to OTHER_HANDLE -> reconciles immediately
        current_handle = OTHER_HANDLE
        qapp.primaryScreenChanged.emit(primary)
        assert [w["name"] for w in model.property("workspaces")] == ["2"]

        # Screen removed then added -> cleanly re-binds and reconciles
        current_handle = NEW_HANDLE
        qapp.screenRemoved.emit(primary)
        qapp.screenAdded.emit(primary)
        assert [w["name"] for w in model.property("workspaces")] == ["1"]
    finally:
        sip.delete(model)

    primary.geometryChanged.emit(QRect(0, 0, 1280, 720))
    qapp.primaryScreenChanged.emit(primary)


# ---------------------------------------------------------------------------
# T04-2: KomorebiWorkspaces.qml optimistic switchingTo safety
# ---------------------------------------------------------------------------


def test_komorebi_qml_shrink_clears_switching_to_and_keeps_active_workspace(
    komorebi_listeners: list[FakeListener], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(komo_ws_mod, "screen_monitor", _fixed_monitor(OLD_HANDLE))
    pending: list[tuple[Callable[[], object], Callable[[object, str], None]]] = []
    monkeypatch.setattr(KomorebiClient, "activate_workspace", _noop_activate)
    monkeypatch.setattr(komo_ws_mod, "run_in_worker", _queue_worker(pending))

    engine = QQmlEngine()
    widget, warnings = make_komorebi_widget(engine)
    try:
        send(
            komorebi_listeners[0],
            make_komorebi_state(
                make_monitor(OLD_HANDLE, [make_workspace("A"), make_workspace("B"), make_workspace("C")], focused=0)
            ),
        )
        assert widget.property("activeIndex") == 0

        # Click workspace 2 while worker is still running
        widget.switchTo(2)  # type: ignore[attr-defined]
        assert widget.property("switchingTo") == 2
        assert widget.property("activeIndex") == 2
        assert widget.property("activeWorkspace") is not None

        # Komorebi shrinks workspaces to [0, 1] before switch completes
        send(
            komorebi_listeners[0],
            make_komorebi_state(make_monitor(OLD_HANDLE, [make_workspace("A"), make_workspace("B")], focused=0)),
        )
        assert widget.property("switchingTo") == -1
        assert widget.property("activeWorkspace") is not None
        assert widget.property("activeIndex") == 0
        assert not warnings
    finally:
        sip.delete(widget)


def test_komorebi_qml_a_b_a_switch_back_survives_unrelated_data_changed(
    komorebi_listeners: list[FakeListener], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(komo_ws_mod, "screen_monitor", _fixed_monitor(OLD_HANDLE))
    calls: list[tuple[int, int]] = []
    pending: list[tuple[Callable[[], object], Callable[[object, str], None]]] = []

    def fake_activate(_client: KomorebiClient, monitor: int, ws: int, wait: bool = False) -> None:
        calls.append((monitor, ws))

    monkeypatch.setattr(KomorebiClient, "activate_workspace", fake_activate)
    monkeypatch.setattr(komo_ws_mod, "run_in_worker", _queue_worker(pending))

    engine = QQmlEngine()
    widget, warnings = make_komorebi_widget(engine)
    try:
        model = widget.property("model")
        send(
            komorebi_listeners[0],
            make_komorebi_state(
                make_monitor(
                    OLD_HANDLE,
                    [make_workspace("A", make_window(1, "Title1")), make_workspace("B")],
                    focused=0,
                )
            ),
        )
        assert widget.property("activeIndex") == 0

        # Rapid A -> B -> A while komorebic(0, 1) is in flight
        widget.switchTo(1)  # type: ignore[attr-defined]
        assert widget.property("switchingTo") == 1
        assert model.property("focusBusy") is True

        widget.switchTo(0)  # type: ignore[attr-defined]
        assert widget.property("switchingTo") == 0
        assert widget.property("activeIndex") == 0
        assert model.property("focusBusy") is True

        # Unrelated dataChanged while Komorebi is still on workspace 0 must NOT prematurely clear switchingTo
        send(
            komorebi_listeners[0],
            make_komorebi_state(
                make_monitor(
                    OLD_HANDLE,
                    [make_workspace("A", make_window(1, "Title2")), make_workspace("B")],
                    focused=0,
                )
            ),
        )
        IconService.instance().icons_changed.emit()
        assert widget.property("switchingTo") == 0
        assert widget.property("activeIndex") == 0

        # Superseded komorebic(0, 1) takes effect on Komorebi -> UI must NOT regress to B (1)
        send(
            komorebi_listeners[0],
            make_komorebi_state(
                make_monitor(
                    OLD_HANDLE,
                    [make_workspace("A", make_window(1, "Title2")), make_workspace("B")],
                    focused=1,
                )
            ),
        )
        assert widget.property("switchingTo") == 0
        assert widget.property("activeIndex") == 0

        # Worker 1 exits and immediately starts queued komorebic(0, 0)
        work1, done1 = pending.pop(0)
        done1(work1(), "")
        assert calls == [(0, 1)]
        assert model.property("focusBusy") is True
        assert widget.property("switchingTo") == 0
        assert widget.property("activeIndex") == 0

        # Komorebi confirms A (0) and worker 2 finishes -> switchingTo settles to -1
        send(
            komorebi_listeners[0],
            make_komorebi_state(
                make_monitor(
                    OLD_HANDLE,
                    [make_workspace("A", make_window(1, "Title2")), make_workspace("B")],
                    focused=0,
                )
            ),
        )
        assert widget.property("switchingTo") == 0  # still busy until worker 2 completes
        work2, done2 = pending.pop(0)
        done2(work2(), "")
        assert calls == [(0, 1), (0, 0)]
        assert model.property("focusBusy") is False
        assert widget.property("switchingTo") == -1
        assert widget.property("activeIndex") == 0

        # External switch now takes effect immediately without waiting for timeout
        send(
            komorebi_listeners[0],
            make_komorebi_state(
                make_monitor(
                    OLD_HANDLE,
                    [make_workspace("A", make_window(1, "Title2")), make_workspace("B")],
                    focused=1,
                )
            ),
        )
        assert widget.property("activeIndex") == 1
        assert not warnings
    finally:
        sip.delete(widget)


# ---------------------------------------------------------------------------
# T04-3: _WorkspaceFeed offline/stopping/closed focus gate and close() reset
# ---------------------------------------------------------------------------


def test_komorebi_feed_blocks_focus_during_disconnect_window_and_on_close(
    komorebi_listeners: list[FakeListener], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(komo_ws_mod, "screen_monitor", _fixed_monitor(OLD_HANDLE))
    pending: list[tuple[Callable[[], object], Callable[[object, str], None]]] = []
    monkeypatch.setattr(KomorebiClient, "activate_workspace", _noop_activate)
    monkeypatch.setattr(komo_ws_mod, "run_in_worker", _queue_worker(pending))

    model = KomorebiWorkspacesModel()
    feed = komo_ws_mod.workspace_feed()
    try:
        send(
            komorebi_listeners[0],
            make_komorebi_state(make_monitor(OLD_HANDLE, [make_workspace("A"), make_workspace("B")], focused=0)),
        )
        assert model.property("connected") is True
        assert model.property("monitorIndex") == 0

        # Disconnect received, but 0ms _publish timer has not flushed yet
        komorebi_listeners[0].state_changed.emit(None)
        assert feed.state is None
        assert model.property("connected") is True

        # Clicking in the 0ms stale window must NOT spawn komorebic or queue _focus_pending
        model.activateWorkspace(1)
        feed.focus(0, 1)
        assert pending == []
        assert feed._focus_pending is None

        # Flushing the timer transitions the model offline
        wait(10)
        assert model.property("connected") is False

        # Reconnect, then simulate aboutToQuit -> close()
        send(
            komorebi_listeners[0],
            make_komorebi_state(make_monitor(OLD_HANDLE, [make_workspace("A"), make_workspace("B")], focused=0)),
        )
        assert model.property("connected") is True
        assert len(model.property("workspaces")) == 2

        feed.close()
        # Live model must immediately reflect offline rather than staying stuck at connected=True
        assert model.property("connected") is False
        assert model.property("monitorIndex") == -1
        assert model.property("workspaces") == []

        # Focus attempts after close() or while stopping must be ignored
        feed.focus(0, 1)
        feed._focus_pending = (0, 1)
        feed._send_focus()
        assert pending == []
        assert feed._focus_pending is None
    finally:
        sip.delete(model)


def test_komorebi_feed_close_flushes_pending_disconnect_to_models(
    komorebi_listeners: list[FakeListener], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(komo_ws_mod, "screen_monitor", _fixed_monitor(OLD_HANDLE))
    model = KomorebiWorkspacesModel()
    feed = komo_ws_mod.workspace_feed()
    try:
        send(komorebi_listeners[0], make_komorebi_state(make_monitor(OLD_HANDLE, [make_workspace("A")])))
        assert model.property("connected") is True

        # Disconnect arms 0ms _publish; close() arrives before _publish fires
        komorebi_listeners[0].state_changed.emit(None)
        assert feed._publish.isActive() is True
        feed.close()
        assert feed._publish.isActive() is False
        assert model.property("connected") is False
        assert model.property("workspaces") == []
    finally:
        sip.delete(model)


# ---------------------------------------------------------------------------
# T04-4: GlazeWM ClosingState buffered frames & _bind() connected guard
# ---------------------------------------------------------------------------


def test_glazewm_closing_state_ignores_buffered_messages_and_query(qapp: QGuiApplication) -> None:
    client = GlazewmClient(
        "ws://127.0.0.1:61995",
        ["query monitors", "query tiling-direction", "query binding-modes"],
    )
    received: list[str] = []

    def on_monitors(_monitors: list[Monitor]) -> None:
        received.append("monitors")

    def on_tiling(_direction: TilingDirection) -> None:
        received.append("tiling")

    def on_binding(_mode: BindingMode) -> None:
        received.append("binding")

    client.workspaces_data_processed.connect(on_monitors)
    client.tiling_direction_processed.connect(on_tiling)
    client.binding_mode_changed.connect(on_binding)

    try:
        with (
            patch.object(client._websocket, "state", return_value=QAbstractSocket.SocketState.ClosingState),
            patch.object(client._websocket, "sendTextMessage") as send_mock,
        ):
            client._on_state_changed(QAbstractSocket.SocketState.ClosingState)

            # Buffered CLIENT_RESPONSE frames during ClosingState must be dropped
            client._handle_message(
                json.dumps(
                    {
                        "messageType": "client_response",
                        "clientMessage": "query monitors",
                        "success": True,
                        "data": {
                            "monitors": [
                                {
                                    "hardwareId": "M1",
                                    "handle": 1,
                                    "children": [{"type": "workspace", "name": "1", "hasFocus": True, "children": []}],
                                }
                            ]
                        },
                    }
                )
            )
            client._handle_message(
                json.dumps(
                    {
                        "messageType": "client_response",
                        "clientMessage": "query tiling-direction",
                        "success": True,
                        "data": {"tilingDirection": "vertical"},
                    }
                )
            )
            client._handle_message(
                json.dumps(
                    {
                        "messageType": "client_response",
                        "clientMessage": "query binding-modes",
                        "success": True,
                        "data": {"bindingModes": [{"name": "resize", "displayName": "Resize"}]},
                    }
                )
            )
            # Buffered EVENT_SUBSCRIPTION frame must not re-arm _query_timer
            client._handle_message(json.dumps({"messageType": "event_subscription", "data": {}}))
            # Direct _query() call while not connected must not send messages
            client._query()

            assert client.monitors is None
            assert client.tiling_direction is None
            assert client.binding_mode is None
            assert client._query_timer.isActive() is False
            assert received == []
            assert send_mock.call_count == 0

        # Also guard when _closed is True even if socket state still reports ConnectedState
        client._closed = True
        with (
            patch.object(client._websocket, "state", return_value=QAbstractSocket.SocketState.ConnectedState),
            patch.object(client._websocket, "sendTextMessage") as send_mock,
        ):
            client._handle_message(json.dumps({"messageType": "event_subscription", "data": {}}))
            client._query()
            assert client._query_timer.isActive() is False
            assert send_mock.call_count == 0
    finally:
        client.close()


def test_glazewm_bind_does_not_hydrate_when_client_disconnected(qapp: QGuiApplication) -> None:
    client = GlazewmClient("ws://127.0.0.1:61996")
    client.monitors = [
        Monitor(name="M1", hwnd=1, workspaces=[Workspace(name="1", display_name="One", focus=True, is_displayed=True)])
    ]
    client.binding_mode = BindingMode(name="resize", display_name="Resize")
    client.tiling_direction = TilingDirection.VERTICAL

    ws_model = GlazewmWorkspaceList()
    bm_model = GlazewmBindingModes()
    td_model = GlazewmTiling()
    for m in (ws_model, bm_model, td_model):
        m._start_timer.stop()
    ws_model.setProperty("monitorExclusive", False)

    try:
        with patch.object(client._websocket, "state", return_value=QAbstractSocket.SocketState.ClosingState):
            assert client.connected is False
            ws_model._bind(client)
            bm_model._bind(client)
            td_model._bind(client)

            assert ws_model.property("workspaces") == []
            assert bm_model.property("name") == ""
            assert bm_model.property("active") is False
            assert td_model.property("direction") == ""

            ws_model._unbind(client)
            bm_model._unbind(client)
            td_model._unbind(client)
    finally:
        for m in (ws_model, bm_model, td_model):
            sip.delete(m)
        client.close()


# ---------------------------------------------------------------------------
# T04-5: Partially malformed Komorebi state preserves last valid workspaces
# ---------------------------------------------------------------------------


def test_komorebi_malformed_monitor_and_workspace_payloads_preserve_last_valid_workspaces(
    komorebi_listeners: list[FakeListener], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(komo_ws_mod, "screen_monitor", _fixed_monitor(OLD_HANDLE))
    model = KomorebiWorkspacesModel()
    try:
        send(
            komorebi_listeners[0],
            make_komorebi_state(make_monitor(OLD_HANDLE, [make_workspace("Code"), make_workspace("Web")], focused=1)),
        )
        assert model.property("connected") is True
        assert model.property("monitorIndex") == 0
        assert [w["name"] for w in model.property("workspaces")] == ["Code", "Web"]

        # Non-dict monitor element -> _monitor() raises AttributeError inside try/except, preserved
        send(komorebi_listeners[0], {"monitors": {"elements": ["bad-monitor"], "focused": 0}})
        assert model.property("connected") is True
        assert model.property("monitorIndex") == 0
        assert [w["name"] for w in model.property("workspaces")] == ["Code", "Web"]

        # Monitor dict missing "workspaces" -> _read_workspaces() raises KeyError, preserved
        send(komorebi_listeners[0], {"monitors": {"elements": [{"id": OLD_HANDLE}], "focused": 0}})
        assert [w["name"] for w in model.property("workspaces")] == ["Code", "Web"]

        # Monitor dict with workspaces=None -> _read_workspaces() raises TypeError, preserved
        send(komorebi_listeners[0], {"monitors": {"elements": [{"id": OLD_HANDLE, "workspaces": None}], "focused": 0}})
        assert [w["name"] for w in model.property("workspaces")] == ["Code", "Web"]

        # Non-dict workspace element -> raises AttributeError/TypeError, preserved
        send(
            komorebi_listeners[0],
            {
                "monitors": {
                    "elements": [{"id": OLD_HANDLE, "workspaces": {"elements": [None], "focused": 0}}],
                    "focused": 0,
                }
            },
        )
        assert [w["name"] for w in model.property("workspaces")] == ["Code", "Web"]

        # Legitimate disconnect still clears state cleanly
        send(komorebi_listeners[0], None)
        assert model.property("connected") is False
        assert model.property("monitorIndex") == -1
        assert model.property("workspaces") == []
    finally:
        sip.delete(model)
