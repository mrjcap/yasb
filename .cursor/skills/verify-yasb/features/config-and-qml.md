# Config schema, FileStore, and QML compilation

YASB validates `config.yaml` with Pydantic (`YasbConfig`), exports `schema.json`
for editor autocompletion, isolates addon file I/O through `FileStore.dataPath`,
and compiles all 100 QML components through PyQt6 `QQmlEngine`.

## Sub-features

- `config-validate-env` expands `$env:VAR` and validates valid vs invalid
  `config.yaml` payloads via `read_config()` / `load_config()`.
- `schema-json-parity` confirms `schema.json` matches
  `YasbConfig.model_json_schema()` with zero drift.
- `filestore-datapath-guard` rejects `..`, drive anchors, NTFS alternate data
  streams (`:`), control chars, trailing dots/spaces, and Windows reserved
  device names (`CON`, `NUL`, `AUX`, `PRN`, `COM1`, `LPT1`).
- `qml-compile-all` compiles QML components with real PyQt6 `QQmlComponent`
  while staying within PyQt6's 60-type registration ceiling.

## How to get to it (user POV)

- Edit `config.yaml` in `%USERPROFILE%\.config\yasb` with `schema.json`, or
  author a widget using `DataFolder` / `FileStore`.

## Driving it with spec/verify.py

Preconditions:

- `.venv\Scripts\python.exe` has PyQt6 and Pydantic installed.
- `YASB_CONFIG_HOME` points to a temp directory containing a valid
  `config.yaml`.

- **Config load & env expansion.** Write a temp `config.yaml` using
  `$env:YASB_TEST_EDGE`, set the env var, and call `load_config()`. Verify
  parsed `BarConfig` matches and invalid YAML raises `ConfigError`.
- **Schema parity.** Compare `schema.json` against
  `YasbConfig.model_json_schema()` and assert exact equality.
- **FileStore guard.** Call `FileStore.dataPath` with valid paths and unsafe
  names (`foo:ads`, `CON.txt`, `"trail "`, `../x`) and assert only safe names
  resolve.
- **Automated drive.** Run `.\.venv\Scripts\python.exe spec/verify.py --e2e` and
  `.\.venv\Scripts\python.exe -m pytest tests/qml tests/smoke tests/utils/test_file_store.py`.

## Gotchas

- PyQt6 allows at most 60 `qmlRegisterType` / `qmlRegisterUncreatableType`
  calls per Python process; always use shared cached registration helpers in
  tests so repeated calls do not exhaust the process-global slot table.
