# Named-pipe IPC server and log stream

YASB exposes two overlapped Win32 named pipes for `yasbc` command dispatch and
live log tailing (`yasbc log`), handling concurrent clients, malformed payloads,
and clean shutdown without leaking kernel handles.

## Sub-features

- `ipc-command-ack` dispatches `show-bar`, `hide-bar`, and `toggle-bar` from a
  real `src/cli.py` subprocess to a real `CliPipeHandler` and receives `ACK`.
- `ipc-invalid-payload` replies `CLI Unknown Command` for unknown commands and
  `CLI Invalid Encoding` for non-UTF-8 bytes without crashing the server.
- `ipc-log-ping-pong` streams `DATA` log frames and replies `PONG` to `PING` on
  `LogPipeServer`.
- `ipc-stop-handle-cleanup` closes `_stop_win32_event` handles on teardown.

## How to get to it (user POV)

- Run `yasbc show-bar --screen DP-1`, `yasbc hide-bar`, `yasbc toggle-bar`, or
  `yasbc log` while YASB is running.

## Driving it with spec/verify.py

Preconditions:

- `YASB_CLI_PIPE_NAME` and `YASB_LOG_PIPE_NAME` are set to unique
  `\\.\pipe\yasb_e2e_*` names.

- **Real command round trip.** Start `CliPipeHandler` in-process on the isolated
  pipe name, then run `.\.venv\Scripts\python.exe src/cli.py show-bar --screen
  DP-1`. Subprocess exits `0` and the server callback receives `show-bar
  --screen DP-1`.
- **Malformed input resilience.** Send raw `\xff\xfe` bytes and `bogus-cmd` over
  `CreateFile`/`WriteFile`/`ReadFile`; server replies `CLI Invalid Encoding` and
  `CLI Unknown Command`, and subsequent valid commands still receive `ACK`.
- **Log stream round trip.** Connect to `LogPipeServer`, send `{"type":"PING"}`,
  emit a log record, and verify both `PONG` and `DATA` frames decode cleanly.
- **Automated drive.** Run `.\.venv\Scripts\python.exe spec/verify.py --e2e` and
  `--contract`.

## Gotchas

- Always stop `CliPipeHandler` in a `finally` block so no background pipe thread
  remains listening after a test fails.
- Pipe names must begin with `\\.\pipe\`.
