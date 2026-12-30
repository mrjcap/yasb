"""OBS Studio through its WebSocket server (obs-websocket 5).

Qt's WebSocket runs on the GUI thread's event loop, so there is no thread: nothing to stop, and nothing for YASB to wait
for when it quits. A connection is shared by every widget with the same host, port and password, and tries again every
few seconds while OBS is not running.
"""

import base64
import hashlib
import json
import logging
import uuid
from typing import Any, ClassVar, cast

from PyQt6.QtCore import QObject, QTimer, QUrl, pyqtProperty, pyqtSignal, pyqtSlot
from PyQt6.QtNetwork import QAbstractSocket
from PyQt6.QtWebSockets import QWebSocket

from core.utils.feed import Feed
from core.utils.qml import qml_property

RPC_VERSION = 1
# Events about scenes, inputs, outputs and the studio mode switch
EVENTS = (1 << 2) | (1 << 3) | (1 << 6) | (1 << 10)
RETRY_MS = 5000
# How long a WebSocket connect + obs-websocket 5 handshake may take before aborting and retrying
HANDSHAKE_TIMEOUT_MS = 10000
# How often the recording and stream times are asked for while one runs
POLL_MS = 1000
OP_HELLO, OP_IDENTIFY, OP_IDENTIFIED, OP_EVENT, OP_REQUEST, OP_RESPONSE = 0, 1, 2, 5, 6, 7
# The close code OBS sends for a wrong password
AUTHENTICATION_FAILED = 4009
WRONG_PASSWORD = "OBS refused the password."

PAUSED = "OBS_WEBSOCKET_OUTPUT_PAUSED"
RECONNECTING = "OBS_WEBSOCKET_OUTPUT_RECONNECTING"
SPECIAL_INPUTS = {"microphone": ("mic1", "mic2", "mic3", "mic4"), "desktopAudio": ("desktop1", "desktop2")}


def authentication(password: str, salt: str, challenge: str) -> str:
    """The answer to OBS's challenge, as obs-websocket 5 defines it."""
    secret = base64.b64encode(hashlib.sha256((password + salt).encode()).digest()).decode()
    return base64.b64encode(hashlib.sha256((secret + challenge).encode()).digest()).decode()


def idle_state() -> dict[str, Any]:
    return {
        "recording": {"active": False, "paused": False, "duration": 0},
        "streaming": {
            "active": False,
            "reconnecting": False,
            "duration": 0,
            "congestion": 0.0,
            "skippedFrames": 0,
            "totalFrames": 0,
        },
        "replayBuffer": {"available": False, "active": False},
        "virtualCam": False,
        "studioMode": False,
        "scene": "",
        "scenes": [],
        "microphone": {"name": "", "muted": False},
        "desktopAudio": {"name": "", "muted": False},
    }


class ObsConnection(Feed[tuple[str, int, str]]):
    """One connection to OBS and what it reports, keyed by host, port and password."""

    replay_saved = pyqtSignal(str)

    _feeds: ClassVar[dict[Any, Any]] = {}
    error: str

    def __init__(self, key: tuple[str, int, str]) -> None:
        super().__init__(key)
        self.host, self.port, self.password = key
        self.connected = False
        self.state = idle_state()
        self._closed = False
        self._in_lost = False
        self._awaiting_identify = False
        self._socket = QWebSocket(parent=self)
        self._socket.textMessageReceived.connect(self._message)
        self._socket.disconnected.connect(self._lost)
        self._socket.errorOccurred.connect(self._lost)
        self._poll = QTimer(self)
        self._poll.setInterval(POLL_MS)
        self._poll.timeout.connect(self._ask_times)
        self._handshake_timer = QTimer(self)
        self._handshake_timer.setSingleShot(True)
        self._handshake_timer.timeout.connect(self._handshake_timeout)
        self._timer.start(0)

    def _user_destroyed(self) -> None:
        if self._users <= 1:
            self._close()
        super()._user_destroyed()

    def _close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._timer.stop()
        self._poll.stop()
        self._handshake_timer.stop()
        self.connected = False
        self.error = ""
        self.state = idle_state()
        self._socket.blockSignals(True)
        for disconnect in (
            lambda: self._socket.textMessageReceived.disconnect(self._message),
            lambda: self._socket.disconnected.disconnect(self._lost),
            lambda: self._socket.errorOccurred.disconnect(self._lost),
        ):
            try:
                disconnect()
            except TypeError:
                pass
        if self._socket.state() != QAbstractSocket.SocketState.UnconnectedState:
            self._socket.abort()

    # Connects, unless a connection is open or opening
    @pyqtSlot()
    def fetch(self) -> None:
        if self._closed:
            return
        self._timer.stop()
        if self._socket.state() == QAbstractSocket.SocketState.UnconnectedState:
            self._awaiting_identify = False
            host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
            self._handshake_timer.start(HANDSHAKE_TIMEOUT_MS)
            self._socket.open(QUrl(f"ws://{host}:{self.port}"))

    def request(self, kind: str, data: dict[str, Any] | None = None, request_id: str = "") -> None:
        if self._closed or not self.connected or self._socket.state() != QAbstractSocket.SocketState.ConnectedState:
            return
        message: dict[str, Any] = {"requestType": kind, "requestId": request_id or uuid.uuid4().hex}
        if data is not None:
            message["requestData"] = data
        self._send(OP_REQUEST, message)

    def ask_available(self) -> None:
        self.request("GetReplayBufferStatus")
        self.request("GetSpecialInputs")

    def _send(self, op: int, data: dict[str, Any]) -> None:
        self._socket.sendTextMessage(json.dumps({"op": op, "d": data}))

    def _handshake_timeout(self) -> None:
        if self._closed or self.connected:
            return
        logging.warning("OBS WebSocket handshake timed out for %s:%s", self.host, self.port)
        self._lost()

    def _lost(self, *_args: object) -> None:
        if self._closed or self._in_lost:
            return
        self._in_lost = True
        try:
            # Capture close code only while awaiting OP_IDENTIFIED; Qt6 keeps stale closeCode() across abort()/open()
            is_auth_fail = self._awaiting_identify and self._socket.closeCode().value == AUTHENTICATION_FAILED
            error = WRONG_PASSWORD if is_auth_fail else ""
            self._awaiting_identify = False
            self._handshake_timer.stop()
            self._poll.stop()
            previously_blocked = self._socket.blockSignals(True)
            try:
                if self._socket.state() != QAbstractSocket.SocketState.UnconnectedState:
                    self._socket.abort()
            finally:
                self._socket.blockSignals(previously_blocked)
            idle = idle_state()
            if self.connected or error != self.error or self.state != idle:
                self.connected, self.error = False, error
                self.state = idle
                self.changed.emit()
            if not self._closed and not self._timer.isActive():
                self._timer.start(RETRY_MS)
        finally:
            self._in_lost = False

    def _message(self, text: str) -> None:
        if self._closed:
            return
        try:
            raw_message = json.loads(text)
            if not isinstance(raw_message, dict):
                raise TypeError("Expected JSON object")
            message = cast(dict[str, Any], raw_message)
            raw_op = message["op"]
            if isinstance(raw_op, bool):
                raise TypeError("Expected integer opcode")
            op = int(raw_op)
            raw_data = message.get("d")
            if raw_data is None:
                data: dict[str, Any] = {}
            elif isinstance(raw_data, dict):
                data = cast(dict[str, Any], raw_data)
            else:
                raise TypeError("Expected JSON object for message data")
        except ValueError, KeyError, TypeError:
            logging.warning("OBS sent a message YASB could not read: %s", text[:200])
            return
        if op == OP_HELLO:
            if self.connected:
                return
            identify: dict[str, Any] = {"rpcVersion": RPC_VERSION, "eventSubscriptions": EVENTS}
            challenge = data.get("authentication")
            if isinstance(challenge, dict):
                challenge = cast(dict[str, Any], challenge)
                identify["authentication"] = authentication(
                    self.password, str(challenge.get("salt", "")), str(challenge.get("challenge", ""))
                )
            self._awaiting_identify = True
            self._send(OP_IDENTIFY, identify)
        elif op == OP_IDENTIFIED:
            if self.connected:
                return
            self._awaiting_identify = False
            self._handshake_timer.stop()
            self.connected, self.error = True, ""
            self.changed.emit()
            if self._closed or not self.connected:
                return
            for kind in (
                "GetRecordStatus",
                "GetStreamStatus",
                "GetVirtualCamStatus",
                "GetStudioModeEnabled",
                "GetSceneList",
            ):
                self.request(kind)
            self.ask_available()
        elif op == OP_EVENT:
            if not self.connected:
                return
            event_data = data.get("eventData")
            if not isinstance(event_data, dict):
                return
            self._apply(str(data.get("eventType", "")), cast(dict[str, Any], event_data))
        elif op == OP_RESPONSE:
            if not self.connected:
                return
            status = data.get("requestStatus")
            if not isinstance(status, dict):
                return
            status_dict = cast(dict[str, Any], status)
            request_type = str(data.get("requestType", ""))
            if status_dict.get("result") is not True:
                if request_type == "GetReplayBufferStatus":
                    self._apply(request_type, {})
                return
            response_data = data.get("responseData")
            if not isinstance(response_data, dict):
                return
            answer = dict(cast(dict[str, Any], response_data))
            if request_type == "GetInputMute":
                answer["inputName"] = data.get("requestId")
            self._apply(request_type, answer)

    def _apply(self, kind: str, data: dict[str, Any]) -> None:
        recording, streaming = self.state["recording"], self.state["streaming"]
        state = {**self.state, "recording": dict(recording), "streaming": dict(streaming)}
        if kind == "RecordStateChanged":
            state["recording"]["active"] = bool(data.get("outputActive"))
            state["recording"]["paused"] = data.get("outputState") == PAUSED
            # Its time starts and stops with it
            self.request("GetRecordStatus")
        elif kind == "GetRecordStatus":
            state["recording"] = {
                "active": bool(data.get("outputActive")),
                "paused": bool(data.get("outputPaused")),
                "duration": int(data.get("outputDuration") or 0),
            }
        elif kind == "StreamStateChanged":
            state["streaming"]["active"] = bool(data.get("outputActive"))
            state["streaming"]["reconnecting"] = data.get("outputState") == RECONNECTING
            self.request("GetStreamStatus")
        elif kind == "GetStreamStatus":
            state["streaming"] = {
                "active": bool(data.get("outputActive")),
                "reconnecting": bool(data.get("outputReconnecting")),
                "duration": int(data.get("outputDuration") or 0),
                "congestion": float(data.get("outputCongestion") or 0.0),
                "skippedFrames": int(data.get("outputSkippedFrames") or 0),
                "totalFrames": int(data.get("outputTotalFrames") or 0),
            }
        elif kind in ("VirtualcamStateChanged", "GetVirtualCamStatus"):
            state["virtualCam"] = bool(data.get("outputActive"))
        elif kind in ("StudioModeStateChanged", "GetStudioModeEnabled"):
            state["studioMode"] = bool(data.get("studioModeEnabled"))
        elif kind == "ReplayBufferStateChanged":
            state["replayBuffer"] = {"available": True, "active": bool(data.get("outputActive"))}
        elif kind == "GetReplayBufferStatus":
            state["replayBuffer"] = {"available": "outputActive" in data, "active": bool(data.get("outputActive"))}
        elif kind == "ReplayBufferSaved":
            self.replay_saved.emit(str(data.get("savedReplayPath") or ""))
        elif kind == "CurrentProgramSceneChanged":
            state["scene"] = str(data.get("sceneName") or "")
        elif kind == "SceneListChanged":
            self.request("GetSceneList")
        elif kind == "GetSceneList":
            raw_scenes = data.get("scenes")
            if isinstance(raw_scenes, list):
                scene_names: list[str] = []
                for entry in reversed(cast(list[Any], raw_scenes)):
                    if isinstance(entry, dict):
                        scene_dict = cast(dict[str, Any], entry)
                        if scene_dict.get("sceneName") is not None:
                            scene_names.append(str(scene_dict["sceneName"]))
                state["scenes"] = scene_names
            state["scene"] = str(data.get("currentProgramSceneName") or "")
        elif kind == "GetSpecialInputs":
            for name, inputs in SPECIAL_INPUTS.items():
                source = next((str(data[key]) for key in inputs if data.get(key)), "")
                if source != state[name]["name"]:
                    state[name] = {"name": source, "muted": False}
                else:
                    state[name] = {**state[name], "name": source}
                if source:
                    self.request("GetInputMute", {"inputName": source}, source)
        elif kind in ("GetInputMute", "InputMuteStateChanged"):
            for name in SPECIAL_INPUTS:
                if state[name]["name"] == data.get("inputName"):
                    state[name] = {**state[name], "muted": bool(data.get("inputMuted"))}
        else:
            return
        running = state["recording"]["active"] or state["streaming"]["active"]
        if running and not self._poll.isActive():
            self._poll.start()
        elif not running:
            self._poll.stop()
        if state != self.state:
            self.state = state
            self.changed.emit()

    def _ask_times(self) -> None:
        if self._closed or not self.connected:
            self._poll.stop()
            return
        if self.state["recording"]["active"]:
            self.request("GetRecordStatus")
        if self.state["streaming"]["active"]:
            self.request("GetStreamStatus")


def _setting(kind: type | str, name: str, notify: pyqtSignal) -> pyqtProperty[Any]:
    def get(studio: ObsStudio) -> Any:
        return studio.setting(name)

    def set_value(studio: ObsStudio, value: Any) -> None:
        studio.change_setting(name, value)

    return pyqtProperty(kind, get, set_value, notify=notify)


class ObsStudio(QObject):
    """What OBS Studio is doing, for one widget, and controlling it. Durations are in milliseconds."""

    settingsChanged = pyqtSignal()
    obsChanged = pyqtSignal()
    replaySaved = pyqtSignal(str, arguments=["path"])

    host = _setting(str, "host", settingsChanged)
    port = _setting(int, "port", settingsChanged)
    # obs-websocket's server password; empty when its authentication is off
    password = _setting(str, "password", settingsChanged)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._settings: dict[str, Any] = {"host": "localhost", "port": 4455, "password": ""}
        self._connection: ObsConnection | None = None
        # QML sets the settings after creating the object, so the connection is joined once they are in
        self._join_timer = QTimer(self)
        self._join_timer.setSingleShot(True)
        self._join_timer.timeout.connect(self._join)
        self._join_timer.start(0)

    def setting(self, name: str) -> Any:
        return self._settings[name]

    def change_setting(self, name: str, value: Any) -> None:
        if value != self._settings[name]:
            self._settings[name] = value
            self.settingsChanged.emit()
            self._join_timer.start(0)

    def _join(self) -> None:
        key = (str(self._settings["host"]), int(self._settings["port"]), str(self._settings["password"]))
        if self._connection is not None:
            if self._connection.key == key:
                return
            self._connection.changed.disconnect(self.obsChanged)
            self._connection.replay_saved.disconnect(self.replaySaved)
            self._connection.leave(self)
        self._connection = ObsConnection.join(key, self)
        self._connection.changed.connect(self.obsChanged)
        self._connection.replay_saved.connect(self.replaySaved)
        self.obsChanged.emit()

    def _state(self, name: str) -> Any:
        return (self._connection.state if self._connection is not None else idle_state())[name]

    @qml_property(bool, notify=obsChanged)
    def connected(self) -> bool:
        return self._connection is not None and self._connection.connected

    # Why OBS is not connected, when there is more to it than OBS not running, such as a wrong password
    @qml_property(str, notify=obsChanged)
    def error(self) -> str:
        return self._connection.error if self._connection is not None else ""

    # {active, paused, duration}
    @qml_property("QVariantMap", notify=obsChanged)
    def recording(self) -> dict[str, Any]:
        return self._state("recording")

    # {active, reconnecting, duration, congestion, skippedFrames, totalFrames}, congestion from 0 to 1
    @qml_property("QVariantMap", notify=obsChanged)
    def streaming(self) -> dict[str, Any]:
        return self._state("streaming")

    @qml_property("QVariantMap", notify=obsChanged)
    def replayBuffer(self) -> dict[str, Any]:
        return self._state("replayBuffer")

    @qml_property(bool, notify=obsChanged)
    def virtualCam(self) -> bool:
        return self._state("virtualCam")

    @qml_property(bool, notify=obsChanged)
    def studioMode(self) -> bool:
        return self._state("studioMode")

    # The program scene's name
    @qml_property(str, notify=obsChanged)
    def scene(self) -> str:
        return self._state("scene")

    @qml_property("QStringList", notify=obsChanged)
    def scenes(self) -> list[str]:
        return self._state("scenes")

    @qml_property("QVariantMap", notify=obsChanged)
    def microphone(self) -> dict[str, Any]:
        return self._state("microphone")

    @qml_property("QVariantMap", notify=obsChanged)
    def desktopAudio(self) -> dict[str, Any]:
        return self._state("desktopAudio")

    def _request(self, kind: str, data: dict[str, Any] | None = None) -> None:
        if self._connection is not None:
            self._connection.request(kind, data)

    @pyqtSlot()
    def toggleRecord(self) -> None:
        self._request("ToggleRecord")

    @pyqtSlot()
    def toggleRecordPause(self) -> None:
        self._request("ToggleRecordPause")

    @pyqtSlot()
    def toggleStream(self) -> None:
        self._request("ToggleStream")

    @pyqtSlot()
    def toggleVirtualCam(self) -> None:
        self._request("ToggleVirtualCam")

    @pyqtSlot()
    def toggleStudioMode(self) -> None:
        self._request("SetStudioModeEnabled", {"studioModeEnabled": not self.studioMode})

    @pyqtSlot()
    def toggleReplayBuffer(self) -> None:
        self._request("ToggleReplayBuffer")

    @pyqtSlot()
    def saveReplay(self) -> None:
        self._request("SaveReplayBuffer")

    @pyqtSlot(str)
    def showScene(self, name: str) -> None:
        self._request("SetCurrentProgramScene", {"sceneName": name})

    @pyqtSlot()
    def toggleMicrophone(self) -> None:
        self._toggle_mute("microphone")

    @pyqtSlot()
    def toggleDesktopAudio(self) -> None:
        self._toggle_mute("desktopAudio")

    def _toggle_mute(self, name: str) -> None:
        if source := self._state(name)["name"]:
            self._request("ToggleInputMute", {"inputName": source})

    @pyqtSlot()
    def refresh(self) -> None:
        if self._connection is not None:
            self._connection.ask_available()
