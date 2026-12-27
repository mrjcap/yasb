# YASB Cloud HTTP, DPAPI, crypto, and restore

YASB Cloud authenticates sessions via DPAPI-protected `session.bin` and
`vault.bin`, talks to the REST API over PyQt6 `QNetworkAccessManager`, encrypts
config snapshots with Windows CNG AES-256-GCM/STREAM, and restores configs
atomically with safety backups.

## Sub-features

- `cloud-http-roundtrip` exercises `ApiClient` against a real local loopback
  HTTP server for `/me`, `/backups`, upload, and download.
- `cloud-redirect-confinement` blocks cross-origin 302 redirects so
  `Authorization: Bearer` tokens never leave the API origin.
- `cloud-auth-epoch-fencing` ignores stale 401 failures from a superseded
  session generation and signs out cleanly on current-session 401s (including
  transfers).
- `cloud-corrupt-2xx-failstop` emits `failed` (never silent `{}`) when a 2xx
  response carries non-empty invalid JSON.
- `cloud-dpapi-crypto-restore` persists and reloads `Session` via Windows DPAPI,
  encrypts/decrypts `.ysb` via Windows CNG `bcrypt.dll`, rejects tampered bytes,
  and restores a temp config directory with a safety ZIP.

## How to get to it (user POV)

- Run `yasbc cloud status|list|backup|restore|save|share|unshare|delete|logout`
  or open the YASB Cloud window from the tray menu.

## Driving it with spec/verify.py

Preconditions:

- `LOCALAPPDATA` and `YASB_CONFIG_HOME` point to disposable temp directories.
- Real loopback HTTP servers bind to `127.0.0.1:0` (origin A and external
  origin B).

- **Authenticated API & redirect check.** Drive `ApiClient` against origin A;
  trigger a 302 to origin B and assert origin B receives zero `Authorization`
  headers and the call fails closed.
- **Corrupt 2xx & stale 401 check.** Serve `200 OK` with `<html>login</html>`
  and assert `Call.failed` fires; trigger a delayed `401` after login switch and
  assert the active session survives.
- **Backup, encrypt, tamper, restore.** Run `create_archive` ->
  `encrypt_snapshot` -> `decrypt_snapshot` -> `restore_archive` on temp dirs and
  verify byte-for-byte parity plus `IntegrityError` on 1-byte tamper.
- **Automated drive.** Run `.\.venv\Scripts\python.exe spec/verify.py
  --contract`.

## Gotchas

- Never point `ApiClient` at `cloud-api.yasb.dev` or touch real
  `%LOCALAPPDATA%\YASB\cloud` during automated verification.
- `BackupOperation` / `RestoreOperation` use `QLockFile`; always drain
  `wait_for_winding_down()` before deleting temp directories.
