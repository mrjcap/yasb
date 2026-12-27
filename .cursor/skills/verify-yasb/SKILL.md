---
name: verify-yasb
description: >-
  Drive YASB Reborn's real user entry points end-to-end in an isolated sandbox
  (yasbc CLI, Win32 named-pipe IPC server/client, YASB Cloud HTTP/CNG/DPAPI
  backup and restore, Addons cache/install/swap, and QML/config validation)
  without disturbing a live desktop yasb.exe instance.
---

# Verify YASB Reborn

This project-local verification skill exercises YASB Reborn through its real
production entry points without mocking internal module boundaries or touching
the user's live desktop `yasb.exe` process, `%USERPROFILE%\.config\yasb`, or
`%LOCALAPPDATA%\YASB`.

## Surface and isolation

YASB is a Windows 11 PyQt6/QML desktop status bar with five primary operational
surfaces:

1. **CLI (`yasbc` / `src/cli.py`):** Subprocess commands, help output, argument
   parsing, and fail-stop exit codes.
2. **Win32 Named-Pipe IPC (`src/core/cli/server.py`, `src/core/cli/pipe.py`):**
   Overlapped command and log streaming pipes plus single-instance mutex
   coordination.
3. **YASB Cloud (`src/core/cloud/`):** Device-flow auth, DPAPI session/vault
   persistence, AES-256-GCM/STREAM encryption, atomic backup/restore, and
   `QNetworkAccessManager` REST transport.
4. **Addons (`src/core/addons/`, `src/core/cli/addons.py`):** Built-in widget
   copies, index caching, GitHub/release ZIP validation, staged atomic swaps,
   and `FileStore.dataPath` isolation.
5. **Configuration & QML (`src/core/config.py`, `src/core/qml/`):** YAML/env
   validation, `schema.json` parity, and real PyQt6 `QQmlEngine` compilation.

Because YASB enforces a single-instance named mutex (`yasb_reborn`) and binds
global Win32 hotkeys/AppBar regions on `WinSta0\Default`, never kill, restart,
or double-drive a live `yasb.exe` instance during verification. All harnesses
isolate state via:

- `YASB_CONFIG_HOME=<temp-dir>\config`
- `LOCALAPPDATA=<temp-dir>\localappdata`
- `YASB_CLI_PIPE_NAME=\\.\pipe\yasb_e2e_cli_<pid>_<seq>`
- `YASB_LOG_PIPE_NAME=\\.\pipe\yasb_e2e_log_<pid>_<seq>`
- Ephemeral `127.0.0.1:0` loopback HTTP servers for Cloud/Addons protocol runs.

## Launch

Install dependencies once into the repo virtual environment:

```powershell
uv pip install --python .\.venv\Scripts\python.exe -e ".[dev]"
```

Run the full isolated operational E2E harness (each drive creates its own
disposable temp dirs, isolated named pipes, and loopback servers, then tears
them down in `finally`):

```powershell
.\.venv\Scripts\python.exe spec/verify.py --e2e --evidence-dir <artifact-dir>
```

Run the real-protocol contract-parity harness (real Win32 named pipes, real Qt6
`QNetworkAccessManager` against real loopback HTTP servers, real Windows CNG
`bcrypt.dll` / DPAPI `crypt32.dll`, real `yasbc` subprocesses):

```powershell
.\.venv\Scripts\python.exe spec/verify.py --contract --evidence-dir <artifact-dir>
```

## Doctor

Run the read-only environment and isolation check before any drive or after any
unexpected failure:

```powershell
.\.venv\Scripts\python.exe spec/verify.py --doctor
```

Doctor verifies:

- Active Python interpreter (`>= 3.15`) and installed `PyQt6`, `pydantic`,
  `yaml`, `pytest`, `ruff`, `pyright`.
- Pinned Java + `tla2tools.jar` availability (`~/.tla/tla2tools.jar`).
- Whether a live `yasb.exe` is running on the desktop (informational; drives
  must remain strictly isolated from its mutex, pipe names, and config folder).
- Writable temp directory and `GetThreadDesktop` status.

## Drive

Read [`features/README.md`](./features/README.md) first, then follow the
individual feature recipes:

- [CLI commands and fail-stop semantics](./features/cli.md)
- [Named-pipe IPC server and log stream](./features/ipc-named-pipes.md)
- [YASB Cloud HTTP, DPAPI, crypto, and restore](./features/cloud-sync.md)
- [Addons CLI, cache fencing, and ZIP swap](./features/addons.md)
- [Config schema, FileStore, and QML compilation](./features/config-and-qml.md)

## Evidence

Every run writes a structured JSON proof manifest plus captured stdout/stderr,
exit codes, HTTP request traces, and state assertions to the directory passed
via `--evidence-dir` (default: `%TEMP%\yasb-verify-evidence-<timestamp>`).

Proof standards:

- Exercise real entry points (`src/cli.py` subprocesses, real Win32 named pipes,
  real `QNetworkAccessManager` over TCP loopback, real Windows CNG/DPAPI, real
  `QQmlEngine`), never internal setters or mocked network stacks.
- Verify observable side effects (files written/rolled back, exit codes, header
  confinement on cross-origin redirects, kernel handle cleanup).
- Evidence must survive cleanup; verify the evidence JSON exists after teardown.

## Cleanup

`spec/verify.py` uses `tempfile.TemporaryDirectory`, `server.shutdown()` +
`server.server_close()`, `handler.stop_cli_pipe_server()`, and explicit
`CloseHandle` / `QCoreApplication.processEvents()` inside `finally` blocks.

Never kill `yasb.exe` by process name. Only terminate child subprocesses spawned
by the verification script itself, and confirm zero leftover child `python.exe`
processes or temp directories remain after exit while leaving `--evidence-dir`
intact.

## Helpers

- `spec/verify.py`: Unified operational, formal, conformance, replay, drift,
  and contract-parity CLI:
  - `--doctor`: Read-only environment and isolation check.
  - `--e2e`: Live isolated end-to-end operational drives.
  - `--contract`: Real OS/HTTP/Win32/CNG/DPAPI contract-parity drives.
  - `--tla`: Pinned TLC verification across all `spec/` models and mutations.
  - `--statechart`: Renders `/pstack:statechart` Mermaid + Pele SVG views.
  - `--verify-code`: Real-code AST/source conformance guard checks.
  - `--replay-bug`: Deterministic replays of every counterexample caught.
  - `--drift`: Checks `spec/SYNC_COMMIT` against `HEAD`.
  - `--all`: Runs every gate in sequence.
