# YASB verification map

This directory is the maintained feature map for verifying YASB Reborn from a
user's point of view. Read this index before running drives, then use the
matching feature file as the recipe.

## Baseline preconditions

- Python 3.15+ virtual environment at `.venv\Scripts\python.exe` with `.[dev]`.
- Run `.\.venv\Scripts\python.exe spec/verify.py --doctor` and confirm exit `0`.
- Every drive sets isolated `YASB_CONFIG_HOME`, `LOCALAPPDATA`, and unique
  `YASB_CLI_PIPE_NAME` / `YASB_LOG_PIPE_NAME` values so a live desktop
  `yasb.exe` instance is never touched.
- Never kill or restart the user's running `yasb.exe` process.

## Driving conventions

- Execute real CLI entry points via `.\.venv\Scripts\python.exe src/cli.py ...`
  in isolated subprocesses with captured stdout, stderr, and exit codes.
- Execute Cloud HTTP/auth/backup/restore drives against a real loopback HTTP
  server using real PyQt6 `QNetworkAccessManager`, Windows DPAPI, and CNG.
- Execute Named-Pipe IPC drives against a real `CliPipeHandler` and
  `LogPipeServer` bound to an isolated `\\.\pipe\yasb_e2e_*` name.
- Tear down every temp server, pipe server, and temp directory in `finally`,
  preserving `--evidence-dir`.

## Proof and skip reporting

- Record command/action, exit code or HTTP trace, and post-action filesystem or
  state checks in the JSON evidence report.
- Report any desktop-bound GUI interaction (such as live `explorer.exe` tray
  hook injection or global `RegisterHotKey` on `WinSta0\Default`) as
  `verified-unreachable` with the concrete OS/desktop-safety prerequisite rather
  than silently skipping it.

## Feature entry contract

Each feature file uses one intro paragraph followed by four H2 headings in
order: `Sub-features`, `How to get to it (user POV)`,
`Driving it with spec/verify.py`, and `Gotchas`.

## Features

- [CLI commands and fail-stop semantics](./cli.md) covers `yasbc` help, version,
  config path, QML INI generation, and fail-stop non-zero exit codes.
- [Named-pipe IPC server and log stream](./ipc-named-pipes.md) covers real Win32
  command/log named pipes, ACK/error replies, malformed UTF-8 handling, and
  handle cleanup.
- [YASB Cloud HTTP, DPAPI, crypto, and restore](./cloud-sync.md) covers
  authenticated loopback API calls, cross-origin redirect confinement, session
  persistence, and encrypted backup/restore round trips.
- [Addons CLI, cache fencing, and ZIP swap](./addons.md) covers built-in widget
  copying, index cache epoch fencing, ZIP security validation, and rollback.
- [Config schema, FileStore, and QML compilation](./config-and-qml.md) covers
  YAML validation, `schema.json` parity, `FileStore.dataPath` guards, and
  compiling all 101 QML files.
- [Upstream widgets, hot-reload, and persistence](./upstream-widgets-and-reload.md)
  covers Clock cities, ServerMonitor CRUD and shared feed handoff, OBS Studio
  WebSocket 5, BarManager widget-only hot reload, and AlertDialog.
