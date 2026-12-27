# CLI commands and fail-stop semantics

`yasbc` (`src/cli.py`) controls YASB from a terminal, reports version and config
paths, writes QML language-server configs, and must exit non-zero whenever a
command fails.

## Sub-features

- `cli-help-version` prints top-level help, subcommand help, version, and config
  directory path matching `docs/CLI.md`.
- `cli-write-qml-ini` writes `.qmlls.ini` and `.qmllint.ini` inside
  `YASB_CONFIG_HOME`.
- `cli-failstop-pipe` exits non-zero when `reload`, `stop`, `show-bar`,
  `hide-bar`, or `toggle-bar` cannot reach the YASB named pipe.
- `cli-failstop-admin` exits non-zero when an admin-only command runs without
  elevation or fails its OS call.

## How to get to it (user POV)

- Run `yasbc <command> [options]` in PowerShell or cmd.exe (or
  `.\.venv\Scripts\python.exe src/cli.py <command>` from source).

## Driving it with spec/verify.py

Preconditions:

- `spec/verify.py --doctor` exits `0`.
- `YASB_CONFIG_HOME` points to a fresh temp directory and `YASB_CLI_PIPE_NAME`
  points to an unused `\\.\pipe\yasb_e2e_cli_*` path.

- **Version and config path.** Run `.\.venv\Scripts\python.exe src/cli.py -v`
  and `src/cli.py -c`. Both exit `0`; `-c` prints `YASB_CONFIG_HOME`.
- **Write QML INI.** Run `.\.venv\Scripts\python.exe src/cli.py write-qml-ini`.
  Exit code is `0` and both `.qmlls.ini` and `.qmllint.ini` exist in
  `YASB_CONFIG_HOME`.
- **Fail-stop on missing pipe.** Run `src/cli.py show-bar`, `hide-bar`,
  `toggle-bar`, and `stop` against the unused pipe name. Every command exits `1`
  and prints a connection error.
- **Automated drive.** Run `.\.venv\Scripts\python.exe spec/verify.py --e2e` and
  inspect the `cli_e2e` section of the evidence JSON.

## Gotchas

- Never run `yasbc stop`, `yasbc reload`, or `yasbc reset` without setting
  `YASB_CLI_PIPE_NAME` and `YASB_CONFIG_HOME`, or you will affect the live
  desktop bar.
- `yasbc enable-autostart --task` and `enable-crash-dumps` require elevation on
  Windows; in a standard shell they must exit `1` cleanly without mutating
  registry or Task Scheduler state.
