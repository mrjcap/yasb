# Upstream widgets, hot-reload, and persistence

Covers the five upstream subsystems merged in `e01ca820..b6b34fb6`: Clock
cities, ServerMonitor popup CRUD and shared feed handoff, OBS Studio replay
buffer and audio mute, BarManager widget-only hot reload, and AlertDialog.

## Sub-features

- `clock-cities-and-upstream-qml` exercises `SavedCities` and `TimeZones`
  search/add/show/reload/remove under isolated `LOCALAPPDATA` and compiles
  `AlertDialog.qml`, `MenuBackground.qml`, `Clock.qml`, `ServerMonitor.qml`,
  and `Obs.qml` through real `QQmlEngine`.
- `bar-widget-only-hot-reload` exercises `_same_except_widgets` diffing,
  single-bar widget rebuild, and `bar.config` rollback when `bar.rebuild()`
  returns `False`.
- `server-monitor-feed-handoff` verifies `ServerCheckFeed.continue_from()`
  filters removed server URLs, never clobbers fresh results on a shared feed,
  and persists `servers.json` atomically.
- `obs-ws5-audio-and-replay` verifies real loopback `QWebSocketServer`
  obs-websocket 5 handshake, replay buffer status, scene list, `GetInputMute`
  correlation, and mute reset when special audio inputs change or disappear.

## How to get to it (user POV)

- Open the Clock popup to search/add/pin cities, open Server Monitor to add or
  edit servers, edit only `widgets:` in `config.yaml` for instant bar reload,
  or connect the OBS widget to `obs-websocket 5`.

## Driving it with spec/verify.py

Preconditions:

- `.venv\Scripts\python.exe` has `PyQt6==6.12.2` and `pytest` installed.
- `LOCALAPPDATA` is redirected to a temp folder by `spec/verify.py`.

- **Automated formal & bug-replay drive.** Run
  `.\.venv\Scripts\python.exe spec/verify.py --tla --verify-code --replay-bug`
  to check `ServerMonitorFeedHandoff` and `BarReloadObsLifecycle` plus all 6
  deterministic upstream bug replays.
- **Automated E2E & real-protocol drive.** Run
  `.\.venv\Scripts\python.exe spec/verify.py --e2e --contract` to drive real
  loopback `QWebSocketServer`, real HTTP ServerMonitor checks, `SavedCities`,
  and `BarManager` hot reload.

## Gotchas

- `PyQt6==6.12.2` is required for `PyQt6.QtQuickControls2.QQuickStyle` and
  `pyqtSignal(..., arguments=...)` used by `ObsStudio.replaySaved`.
