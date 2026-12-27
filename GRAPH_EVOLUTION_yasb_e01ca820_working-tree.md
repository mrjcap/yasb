# Graph evolution report

**Project:** `yasb` (`C:/code/yasb/src`)
**Before:** `e01ca820` (`2026-12-23 01:59:09 +0100`, clean git worktree)
**After:** `working-tree` (`2026-12-23`, 233 files changed, `+16,270 / -4,232` lines across `src/`)
**Language:** `auto` (`python`, `cpp` via Trailmark `0.10.0`)

## Summary

| Metric | Before | After | Delta |
| --- | --- | --- | --- |
| Source files parsed | 303 (302 py, 1 cpp) | 304 (303 py, 1 cpp) | +1 |
| Total nodes | 11,678 | 12,967 | +1,289 |
| Functions | 4,000 | 4,430 | +430 |
| Classes | 558 | 577 | +19 |
| Proxies | 6,813 | 7,651 | +838 |
| Total edges | 30,389 | 35,039 | +4,650 |
| Call edges | 22,546 | 26,505 | +3,959 |
| Entrypoints | 5 | 5 | 0 |
| Entrypoint-reachable nodes | 448 | 510 | +62 (+64 / -2) |
| High-blast-radius nodes | 1,251 | 1,462 | +211 (+218 / -7) |
| Tainted nodes | 2 | 2 | 0 |
| Privilege boundary crossings | 0 | 0 | 0 |

## Critical structural changes

Zero new tainted paths, zero new entrypoints, and zero removed privilege boundaries appeared between `e01ca820` and
`working-tree`. The highest-priority structural shifts are complexity growth in the injected C++ systray hook DLL
and newly added high-complexity code reachable from the Cloud app entrypoint.

### [HIGH] Complexity jump in explorer-injected C++ hook thread (`InitThread`)

- **What changed:** `core.services.systray.hook.trayhook\.cpp:InitThread` cyclomatic complexity increased from `6`
  to `22` (`+16`) while remaining in `high_blast_radius` inside `src/core/services/systray/hook/trayhook.cpp` (the
  only file containing an `untrusted_external` entrypoint, `GetMsgProc`).
- **Evidence:**
  - Modified node: `core.services.systray.hook.trayhook\.cpp:InitThread`
    (`src/core/services/systray/hook/trayhook.cpp:515`), CC `6 -> 22` (`+16`).
  - `untrusted_external` entrypoint in same translation unit: `GetMsgProc`
    (`src/core/services/systray/hook/trayhook.cpp:652`).
  - Source diff adds atomic detach/reattach fencing (`g_ActiveCalls`, `g_InitRunning`, `g_WatchdogRunning`,
    `g_UnhookSeq`, `DrainActiveCallsAndGrace`, `ActiveCallGuard`) and `InterlockedCompareExchange(&g_Detaching,
    ...)` guards in `ConnectToPipe` and `InternalWriteToPipe`.
- **Security impact:** `YASBTrayHook.dll` executes inside `explorer.exe`. Higher branching complexity increases
  risk of shutdown deadlocks or handle leaks under shell restart if any detach path skips decrements.
- **Recommendation:** Review every early-return path in `InitThread` for balanced `g_InitRunning`/`ActiveCallGuard`
  teardown, and rebuild + smoke-test `YASBTrayHook.dll` / `YASBTrayHook_arm64.dll` across `explorer.exe` restarts.

### [HIGH] Newly added entrypoint-reachable high-complexity function (`wait_for_winding_down`)

- **What changed:** `core.cloud.operations:wait_for_winding_down` was added with cyclomatic complexity `29` and
  entered both `entrypoint_reachable` (reachable from `core.cloud.app:main`) and `high_blast_radius`.
- **Evidence:**
  - Added node: `core.cloud.operations:wait_for_winding_down` (`src/core/cloud/operations.py:47`), kind `function`,
    CC `29`.
  - Subgraph additions: entered `entrypoint_reachable` and `high_blast_radius`.
- **Security impact:** High branching complexity (`CC = 29`, well above the `CC > 10` testing threshold) on a cloud
  shutdown/synchronization path reachable from the Cloud app entrypoint can hide unhandled wait/timeout or
  partial-backup races.
- **Recommendation:** Review timeout/error branches in `wait_for_winding_down` and target it with dedicated
  concurrency/fuzz tests covering cancellation during backup/restore wind-down.

### [MEDIUM] Major complexity growth across high-blast-radius concurrent services

- **What changed:** 455 modified nodes in `high_blast_radius` or `entrypoint_reachable` saw cyclomatic complexity
  increases, with 20 functions increasing by `+14` to `+29` CC (driven by lock guards, cancellation checks, epoch
  fencing, and teardown paths added during formal verification).
- **Evidence:**
  - `BrightnessService._detect_capabilities_parallel` (`src/core/services/brightness/service.py:419`): CC `27 ->
    56` (`+29`, `high_blast_radius`).
  - `GpuWorker.run` (`src/core/services/gpu/gpu_api.py:785`): CC `7 -> 34` (`+27`, `high_blast_radius`).
  - `BluetoothManager._connect_async` (`src/core/services/bluetooth/bluetooth_managers.py:690`): CC `20 -> 44`
    (`+24`, `high_blast_radius`).
  - `poll_for_token` (`src/core/services/github/auth.py:105`): CC `13 -> 37` (`+24`, `high_blast_radius`).
  - `PortViewerProvider.get_results` (`src/core/services/quick_launch/providers/port_viewer.py:149`): CC `59 -> 79`
    (`+20`, `high_blast_radius`).
  - `WindowSwitcherProvider.get_results` (`src/core/services/quick_launch/providers/window_switcher.py:165`): CC
    `17 -> 39` (`+22`, `high_blast_radius`).
  - `ClipboardHistoryProvider._load_history` (`src/core/services/quick_launch/providers/clipboard_history.py:140`):
    CC `20 -> 40` (`+20`, `high_blast_radius`).
- **Security impact:** Functions above `CC = 30` in `high_blast_radius` (especially OAuth polling in
  `poll_for_token`, WinRT Bluetooth connection handling, and system process/port parsing) have large branch counts
  where regression bugs easily hide.
- **Recommendation:** Prioritize unit/mutation coverage (e.g. `genotoxic`) on `poll_for_token`,
  `BluetoothManager._connect_async`, and `PortViewerProvider.get_results`, and decompose helper routines where
  readability suffers.

### [LOW] Expansion of `entrypoint_reachable` by 14 defined symbols

- **What changed:** 14 newly defined Python functions/classes entered `entrypoint_reachable` (plus 50 proxy
  references), mainly for Addons single-instance reopen (`_main_with_reopen`, `_start_reopen`, `_relaunch_args`),
  Cloud config locking (`config_lock`, `_forget`), addon ID validation (`is_valid_addon_id`), and Win32
  window-frame cleanup (`_CleanupOnClose`, `remove_window_message`, `_NormalPositionKeeper`).
- **Evidence:** `subgraph_diff.json` `entrypoint_reachable`: `+64 / -2` total (`+14` non-proxy defined nodes).
- **Security impact:** Mostly defensive additions (`is_valid_addon_id` adds explicit ID validation;
  `_CleanupOnClose` removes Win32 message hooks cleanly). `_relaunch_args` / `_start_reopen` construct relaunch
  arguments from CLI invocation and should preserve strict argument quoting.
- **Recommendation:** Spot-check `core.addons.app:_relaunch_args` and `_start_reopen` for argument-splitting edge
  cases with spaces in paths.

### [INFO] Removed functions verified replaced without dropping security checks

- **What changed:** 11 defined functions/methods were removed (`_restart_pipe_server`, `wifi.scan`,
  `wifi.reconnect`, `power_commands._connect_about_to_quit`/`_handler`, `binance.fetch_and_notify`,
  `github_notifications.refresh`, `wsl._do_load`/`_do`, `winget._wide_shift`, `worker.answered`).
- **Evidence:** None of the 11 removed nodes belonged to `tainted` or `privilege_boundary`; 7 left `high_blast_radius`.
- **Security impact:** Positive or neutral. Each was superseded by guarded/fenced equivalents (for example,
  `CliPipeHandler` lifecycle locking replaced `_restart_pipe_server`).

## Attack surface evolution

### New entrypoints

None (`0` added). Existing 5 entrypoints remain unchanged:

| Node | Kind | Trust level | File |
| --- | --- | --- | --- |
| `core.services.systray.hook.trayhook\.cpp:GetMsgProc` | function | `untrusted_external` | `src/core/services/systray/hook/trayhook.cpp:652` |
| `core.addons.app:main` | function | `trusted_internal` | `src/core/addons/app.py:175` |
| `core.cloud.app:main` | function | `trusted_internal` | `src/core/cloud/app.py:56` |
| `core.qml_typegen:main` | function | `trusted_internal` | `src/core/qml_typegen.py:308` |
| `core.services.windows_desktops.selfcheck:main` | function | `trusted_internal` | `src/core/services/windows_desktops/selfcheck.py:67` |

### Removed entrypoints

None (`0` removed).

## Complexity evolution

### Increased complexity (top 15 by CC delta out of 723 modified nodes)

| Node | Before CC | After CC | Delta | File |
| --- | --- | --- | --- | --- |
| `BrightnessService._detect_capabilities_parallel` | 27 | 56 | +29 | `src/core/services/brightness/service.py:419` |
| `GpuWorker.run` | 7 | 34 | +27 | `src/core/services/gpu/gpu_api.py:785` |
| `BluetoothManager._connect_async` | 20 | 44 | +24 | `src/core/services/bluetooth/bluetooth_managers.py:690` |
| `poll_for_token` | 13 | 37 | +24 | `src/core/services/github/auth.py:105` |
| `WindowSwitcherProvider.get_results` | 17 | 39 | +22 | `src/core/services/quick_launch/providers/window_switcher.py:165` |
| `PortViewerProvider.get_results` | 59 | 79 | +20 | `src/core/services/quick_launch/providers/port_viewer.py:149` |
| `ClipboardHistoryProvider._load_history` | 20 | 40 | +20 | `src/core/services/quick_launch/providers/clipboard_history.py:140` |
| `AudioVisualizerCaptureService.shutdown` | 8 | 27 | +19 | `src/core/services/audio_visualizer/loopback.py:643` |
| `BluetoothManager._refresh_async` | 26 | 44 | +18 | `src/core/services/bluetooth/bluetooth_managers.py:421` |
| `IconService._run_icon_thread` | 16 | 34 | +18 | `src/core/utils/icons/service.py:279` |
| `RadioWatch.start` | 3 | 21 | +18 | `src/core/services/network/wifi.py:213` |
| `BluetoothManager._scan_async` | 18 | 35 | +17 | `src/core/services/bluetooth/bluetooth_managers.py:539` |
| `shutdown_composition` | 14 | 31 | +17 | `src/core/utils/win32/composition.py:217` |
| `IconService._enforce_cache_limit` | 7 | 23 | +16 | `src/core/utils/icons/service.py:354` |
| `trayhook.cpp:InitThread` | 6 | 22 | +16 | `src/core/services/systray/hook/trayhook.cpp:515` |

### Decreased complexity (top 10 out of 38 modified nodes)

| Node | Before CC | After CC | Delta | File |
| --- | --- | --- | --- | --- |
| `collect_window_context` | 18 | 3 | -15 | `src/core/services/taskbar/pin_context.py` |
| `explorer_pinned_folders` | 12 | 2 | -10 | `src/core/services/taskbar/jump_list.py` |
| `AudioInputService._on_device_change` | 12 | 4 | -8 | `src/core/services/microphone/service.py` |
| `CurrencyProvider._get_rates` | 8 | 1 | -7 | `src/core/services/quick_launch/providers/currency.py` |
| `BinanceProvider._get_prices` | 7 | 1 | -6 | `src/core/services/quick_launch/providers/binance.py` |
| `HackerNewsProvider._load_disk_cache` | 7 | 2 | -5 | `src/core/services/quick_launch/providers/hacker_news.py` |
| `_read_all_apps` | 9 | 4 | -5 | `src/core/services/apps/reader.py` |
| `PinManager.launch_pinned_app` | 26 | 22 | -4 | `src/core/services/taskbar/pin_manager.py` |
| `core.addons.app:main` | 4 | 1 | -3 | `src/core/addons/app.py` |
| `core.cli.pipe:read_message` | 7 | 4 | -3 | `src/core/cli/pipe.py` |

## Taint propagation changes

### Newly tainted nodes

None (`0` added). Tainted set stayed constant at 2 nodes: `GetMsgProc` and `CallNextHookEx` in
`src/core/services/systray/hook/trayhook.cpp`.

### De-tainted nodes

None (`0` removed).

## Blast radius shifts

### Nodes entering `high_blast_radius` (top 15 by CC out of 218 non-proxy additions)

| Node | Kind | CC | Reachable | File |
| --- | --- | --- | --- | --- |
| `WslProvider._start_load_locked._do_load` | function | 32 | no | `src/core/services/quick_launch/providers/wsl.py:245` |
| `wait_for_winding_down` | function | 29 | yes | `src/core/cloud/operations.py:47` |
| `IpInfoProvider._fetch_public_ip` | method | 26 | no | `src/core/services/quick_launch/providers/ip_info.py:366` |
| `_resolve_explorer_path` | function | 26 | no | `src/core/services/taskbar/pin_context.py:68` |
| `CurrencyProvider._get_rates_snapshot` | method | 25 | no | `src/core/services/quick_launch/providers/currency.py:306` |
| `RadioWatch.start` | method | 21 | no | `src/core/services/network/wifi.py:213` |
| `HackerNewsProvider._fetch_topic._do_fetch` | function | 19 | no | `src/core/services/quick_launch/providers/hacker_news.py:291` |
| `_run_wsl` | function | 19 | no | `src/core/services/quick_launch/providers/wsl.py:36` |
| `BatteryWorker.run` | method | 18 | no | `src/core/services/battery/battery_api.py:539` |
| `CpuWorker.run` | method | 18 | no | `src/core/services/cpu/cpu_api.py:506` |
| `MemoryWorker.run` | method | 18 | no | `src/core/services/memory/memory_api.py:424` |
| `GpuApi._pdh_read_array` | method | 16 | no | `src/core/services/gpu/gpu_api.py:472` |
| `Process._on_done` | method | 16 | no | `src/core/services/process/process.py:551` |
| `VSCodeProvider._get_recents` | method | 15 | no | `src/core/services/quick_launch/providers/vscode.py:113` |
| `YASBApplication._cleanup_subsystems` | method | 12 | no | `src/core/app/application.py:164` |

### Nodes leaving `high_blast_radius` (all 7)

| Node | Kind | File |
| --- | --- | --- |
| `CliPipeHandler._restart_pipe_server` | method | `src/core/cli/server.py` |
| `WifiNetworks.setAutoConnect.change` | function | `src/core/services/network/wifi.py` |
| `WifiNetworks.setAutoConnect.reconnect` | function | `src/core/services/network/wifi.py` |
| `BinanceProvider._get_prices.fetch_and_notify` | function | `src/core/services/quick_launch/providers/binance.py` |
| `ClipboardHistoryProvider.execute` | method | `src/core/services/quick_launch/providers/clipboard_history.py` |
| `ClipboardHistoryProvider.execute_context_menu_action` | method | `src/core/services/quick_launch/providers/clipboard_history.py` |
| `WslProvider._fetch_in_background._do_load` | function | `src/core/services/quick_launch/providers/wsl.py` |

## Privilege boundary changes

### New boundary crossings

None (`0` added).

### Removed boundary crossings

None (`0` removed).

## New code (top 10 added defined nodes by CC out of 460)

| Node | Kind | CC | File |
| --- | --- | --- | --- |
| `_do_load` | function | 32 | `src/core/services/quick_launch/providers/wsl.py:245` |
| `wait_for_winding_down` | function | 29 | `src/core/cloud/operations.py:47` |
| `_fetch_public_ip` | method | 26 | `src/core/services/quick_launch/providers/ip_info.py:366` |
| `_resolve_explorer_path` | function | 26 | `src/core/services/taskbar/pin_context.py:68` |
| `_get_rates_snapshot` | method | 25 | `src/core/services/quick_launch/providers/currency.py:306` |
| `_do_fetch` | function | 19 | `src/core/services/quick_launch/providers/hacker_news.py:291` |
| `BatteryWorker.run` | method | 18 | `src/core/services/battery/battery_api.py:539` |
| `_split_windows_args` | method | 18 | `src/core/services/taskbar/pin_manager.py:1` |
| `_validate_alarm` | function | 14 | `src/core/services/clock/alarms.py` |
| `_refresh_mirror_on_gui_thread` | method | 14 | `src/core/services/quick_launch/providers/window_switcher.py` |

## Removed code (all 11 deleted defined nodes)

| Node | Kind | CC | File |
| --- | --- | --- | --- |
| `_restart_pipe_server` | method | 4 | `src/core/cli/server.py` |
| `scan` | function | 2 | `src/core/services/network/wifi.py` |
| `reconnect` | function | 1 | `src/core/services/network/wifi.py` |
| `_connect_about_to_quit` | method | 3 | `src/core/services/power_menu/power_commands.py` |
| `_handler` | function | 2 | `src/core/services/power_menu/power_commands.py` |
| `fetch_and_notify` | function | 4 | `src/core/services/quick_launch/providers/binance.py` |
| `refresh` | function | 2 | `src/core/services/quick_launch/providers/github_notifications.py` |
| `_do_load` | function | 4 | `src/core/services/quick_launch/providers/wsl.py` |
| `_do` | function | 1 | `src/core/services/quick_launch/providers/wsl.py` |
| `_wide_shift` | function | 6 | `src/core/services/updates/winget.py` |
| `answered` | function | 1 | `src/core/utils/worker.py` |

## Edge evolution summary

- **Added edges:** `4,352` (`3,959` net new call edges, including `+564` edges from `entrypoint_reachable` or
  targeting OS/Win32/IPC/subprocess operations such as `_main_with_reopen` -> `_LinkServer`,
  `extend_into_title_bar`, `show_in_place`, and `enable_mica`).
- **Removed edges:** `773` (primarily replaced lockless helper calls and old pipe/worker restart edges).

## Methodology

- **Tool:** Trailmark `0.10.0` (`QueryEngine.from_directory(..., language="auto")` + `engine.preanalysis()`,
  `trailmark diff --json --language auto`, and `graph_diff.py`).
- **Before snapshot:** Detached git worktree at `e01ca820` (`src/`).
- **After snapshot:** Current working tree `C:/code/yasb/src`.
- **Pre-analysis:** `entrypoints`, `entrypoint_reachable`, `tainted`, `high_blast_radius`, and `privilege_boundary`.
- **Limitations:**
  - Trailmark parses Python (`303` files) and C++ (`1` file); it does not parse `.qml` files (`100` QML files were
    verified separately via Statecharts + TLA+/TLC + 191 live PyQt6 tests).
  - Tree-sitter emitted minor parse diagnostics on Python 3.15 PEP 810 `lazy import` statements and several Win32
    C++ macro lines in `trayhook.cpp`; node/edge counts remained healthy across both snapshots (`11,678` ->
    `12,967` nodes).
  - Remember to exclude `GRAPH_EVOLUTION_yasb_e01ca820_working-tree.md` (evaluation artifact) from any PR diff.
