# Addons CLI, cache fencing, and ZIP swap

YASB Addons searches, installs, updates, and lists built-in widget copies and
community addons while protecting the index cache from stale repopulation and
blocking unsafe ZIP payloads.

## Sub-features

- `addons-builtin-install-list` runs `yasbc addons install Clock` and
  `yasbc addons list` against an isolated `YASB_CONFIG_HOME`.
- `addons-index-epoch-fencing` ensures `forget_index()` prevents an older
  in-flight `_index()` call from repopulating the cache or overwriting
  `index_source`, and never caches transient network errors.
- `addons-zip-sanitization` rejects traversal paths, NTFS ADS colons, reserved
  device names, and `.exe`/`.dll` entries including trailing-space/dot tricks
  (`"payload.dll "`, `"payload.exe."`) in both `install_release` and
  `install_repository`.
- `addons-atomic-swap-rollback` stages `copy_builtin` and addon installs beside
  the target folder and rolls back intact if swap fails.

## How to get to it (user POV)

- Run `yasbc addons search|show|install|update|list` in a terminal or open the
  YASB Addons window from the tray menu.

## Driving it with spec/verify.py

Preconditions:

- `YASB_CONFIG_HOME` and `LOCALAPPDATA` point to fresh temp directories.

- **Built-in widget install & list.** Run
  `.\.venv\Scripts\python.exe src/cli.py addons install Clock` and
  `src/cli.py addons list`. Both exit `0`, `widgets\Clock\Clock.qml` and
  `manifest.json` exist, and `list` displays `Clock`.
- **Unsafe ZIP rejection.** Feed crafted ZIPs containing `"payload.dll "`,
  `"payload.exe."`, and `sub\..\..\escape.txt` to `install_repository` and
  `install_release`; both raise `ValueError` and leave zero files in target.
- **Cache epoch fencing.** Run a slow epoch-1 fetch racing `forget_index()` and
  verify epoch-1 cannot overwrite epoch-2 state.
- **Automated drive.** Run `.\.venv\Scripts\python.exe spec/verify.py --e2e` and
  `--replay-bug`.

## Gotchas

- Offline `yasbc addons search` exits `1` when GitHub and `api.yasb.dev` are
  unreachable; test offline search/install error handling explicitly rather than
  relying on live GitHub rate limits.
