---------------------- MODULE CrossBoundaryLifecycle ----------------------
(*
  REFINEMENT MAPPING
  ==================
  Subsystem: CROSS_MODULE_AND_ESCALATION
  Composed cross-boundary seams (7 seams across Python, Win32, and QML):
    1. App Lifecycle <-> CLI Named-Pipe Server:
         src/main.py:17-24                    (single_instance_lock, start_cli_server, stop_cli_server, EventService().shutdown)
         src/core/app/application.py:60-62,87-96 (aboutToQuit -> mark_shutting_down, _stop_watching, stop_cli_server, EventService.shutdown)
         src/core/app/controller.py:25-30,107-110,141-195 (_shutting_down, mark_shutting_down, reload_application, stop_cli_server)
         src/core/cli/server.py:255-267,398-413,480 (CliPipeHandler start/stop/_handle_client_connection)
    2. ConfigWatcher <-> App Shutdown Fence:
         src/core/app/watcher.py:199-209,232-233 (_stopped fence on reload callback, stop())
         src/core/app/application.py:62,206      (aboutToQuit -> _stop_watching -> watcher.stop())
    3. Systray Hook / broadcast_taskbar_created <-> AppBarManager suppress/unsuppress:
         src/core/services/systray/systray.py:234-243,303 (broadcast_taskbar_created -> suppress(), QTimer.singleShot(0, unsuppress))
         src/core/bar/appbar.py:48,81-96                  (_suppressed, suppress(), unsuppress(), QTimer.singleShot(0, _reregister))
    4. Background Async Services <-> aboutToQuit & EventService.shutdown():
         src/core/events/service.py:20,120    (EventService.shutdown())
         src/core/app/application.py:90,103   (EventService().shutdown(), shutdown_composition())
    5. e01ca820 Singletons <-> aboutToQuit Shutdown DAG:
         src/core/services/logitech/manager.py:146-169 (aboutToQuit.connect/disconnect(self.stop), stop())
         src/core/services/disk/disk_api.py:430-444    (aboutToQuit.connect/disconnect(self.stop), stop())
         src/core/services/clock/alarms.py:362,553     (stop())
         src/core/services/energy_saver/energy_saver.py (teardown via app lifecycle)
    6. IconService._reload_all() <-> BatteryHistory icon revision refresh:
         src/core/utils/icons/service.py:87,107,207,250-255,290-302 (_epoch bump on _reload_all, in-flight & commit epoch fence)
         src/core/services/battery/history.py:182,201,246-248       (icons_changed -> iconsChanged -> iconRevision)
    7. BarWindow / App.shutdown <-> QML popups, overlays & timers:
         src/core/app/application.py:177,188                        (bars.shutdown(), timer.stop())
         src/core/qml/Yasb/Common/BackdropPopup.qml:234-236         (Component.onDestruction sets _destroyed, bumps openEpoch)
         src/core/qml/Yasb/Widgets/Taskbar/TaskbarPreview.qml:68-83 (Component.onDestruction stops peekOff/peekRetry/hideFallback)
         src/core/qml/Yasb/Widgets/PowerMenu/PowerMenu.qml:221-224  (Component.onDestruction stops fadeIn/fadeOut, clears pending)
         src/core/qml/Yasb/Widgets/QuickLaunch/ColorPicker.qml:29-33 (stop() & Component.onDestruction)
         src/core/qml/Yasb/Cloud/CloudWindow.qml:48-53              (onClosing stops searchDelay, calls cloud.shutdown())
    8. YASBApplication Shutdown <-> Upstream GraphicsMemory & AppDescriptions Singletons (2e5cf2dd):
         src/core/app/application.py:67-68,167-212                  (_graphics_memory.stop() before bars.shutdown()/close_windows())
         src/core/bar/graphics_memory.py:18-115                     (SetWinEventHook + WindowMemory._release_timer stop())
         src/core/services/quick_launch/providers/apps.py:290-370   (AppDescriptions aboutToQuit -> shutdown() & worker pin)

  Variables -> implementation state:
    appPhase          -> controller._shutting_down / QCoreApplication.aboutToQuit phase
    watcherState      -> ConfigWatcher._stopped ("Active"|"Stopped"|"ReloadedAfterQuit")
    cliState          -> CliPipeHandler lifecycle ("Running"|"Stopping"|"Stopped"|"Resurrected")
    cliCmdInFlight    -> active _handle_client_connection dispatch
    appBarSuppressed  -> nested AppBarManager suppress count (0..2)
    appBarUnsupQueued -> pending QTimer.singleShot(0, manager.unsuppress)
    systrayState      -> Systray refresh timer / hook lifecycle
    bgState, bgEpoch, bgStartEpoch -> background async worker generation fencing
    eventBusState     -> EventService active vs shutdown()
    mutexHeld         -> single_instance_lock held
    newSingletonState -> e01ca820 singletons lifecycle ("Active"|"Drained"|"StaleFault")
    iconThemeEpoch, batIconLoadEpoch, batIconInFlight -> IconService._epoch vs BatteryHistory load epoch
    qmlOverlayState   -> QML popup/overlay/timer teardown state ("Closed"|"Open"|"Drained")
    lockOwner         -> Locks.tla mutex ownership map for AppLock and CliLock

  Tests verifying modeled invariants:
    - tests/app/test_did_shutdown_cli_fixes.py
    - tests/app/test_startup_shutdown_fixes.py
    - tests/bar/test_qml_bridge_popups_fixes.py
    - tests/qml/test_check_a_e01ca820_fixes.py
    - tests/utils/test_icon_service_fixes.py
    - tests/services/test_battery_history.py

  Boundary assumptions:
    - Qt main thread serializes aboutToQuit slot delivery; Win32 named-pipe client thread interleaves freely.
    - MaxGen = 3 bounds repeated theme reloads, suppress bursts, and background worker generations.
    - Shared state across all 7 seams models cross-boundary shutdown ordering without synthetic *Broken stubs.
*)
EXTENDS Naturals, Sequences, Locks, AsyncAwait

CONSTANTS
    GuardShutdownBeforeCliStop,
    GuardWatcherStopFence,
    GuardAppBarSuppressBalance,
    GuardBackgroundTeardownFence,
    GuardNewSingletonsTeardown,
    GuardIconThemeEpochFence,
    GuardQmlPopupOverlayTeardown,
    GuardUpstreamSingletonsTeardown,
    MaxGen

LockSet == {"AppLock", "CliLock"}
Actors  == {"Main", "Cli", "BgWorker"}
NoActor == "None"

VARIABLES
    appPhase,           \* "Running" | "ShuttingDown" | "Stopped"
    watcherState,       \* "Active" | "Stopped" | "ReloadedAfterQuit"
    cliState,           \* "Running" | "Stopping" | "Stopped" | "Resurrected"
    cliCmdInFlight,     \* BOOLEAN
    cliStoppedAfterApp, \* BOOLEAN
    appBarSuppressed,   \* 0..2: nested suppress count
    appBarUnsupQueued,  \* BOOLEAN: QTimer.singleShot(0, unsuppress) queued
    systraySuppressCount, \* 0..MaxGen: bounds taskbar-restart suppress bursts
    systrayState,       \* "Active" | "Stopped"
    bgState,            \* "Idle" | "Running" | "Drained"
    bgEpoch,            \* 0..MaxGen
    bgStartEpoch,       \* 0..MaxGen
    eventBusState,      \* "Active" | "Stopped"
    mutexHeld,          \* BOOLEAN: single_instance_lock held
    lateAsyncCommit,    \* BOOLEAN
    eventAfterBusStop,  \* BOOLEAN
    appBarLeaked,       \* BOOLEAN
    lockOwner,          \* [LockSet -> Actors \cup {NoActor}]
    newSingletonState,  \* "Active" | "Drained" | "StaleFault"
    iconThemeEpoch,     \* 0..MaxGen
    batIconLoadEpoch,   \* 0..MaxGen
    batIconInFlight,    \* BOOLEAN
    staleIconPoisonBug, \* BOOLEAN
    qmlOverlayState,    \* "Closed" | "Open" | "Drained"
    qmlOverlayTeardownFault, \* BOOLEAN
    upstreamHookState   \* "Active" | "Stopped" | "HookOpenAfterShutdown"

vars == <<
    appPhase, watcherState, cliState, cliCmdInFlight, cliStoppedAfterApp,
    appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgState, bgEpoch, bgStartEpoch,
    eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
    appBarLeaked, lockOwner,
    newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
    staleIconPoisonBug,
    qmlOverlayState, qmlOverlayTeardownFault,
    upstreamHookState
>>

TypeOK ==
    /\ appPhase \in {"Running", "ShuttingDown", "Stopped"}
    /\ watcherState \in {"Active", "Stopped", "ReloadedAfterQuit"}
    /\ cliState \in {"Running", "Stopping", "Stopped", "Resurrected"}
    /\ cliCmdInFlight \in BOOLEAN
    /\ cliStoppedAfterApp \in BOOLEAN
    /\ appBarSuppressed \in 0..2
    /\ appBarUnsupQueued \in BOOLEAN
    /\ systraySuppressCount \in 0..MaxGen
    /\ systrayState \in {"Active", "Stopped"}
    /\ bgState \in {"Idle", "Running", "Drained"}
    /\ bgEpoch \in 0..MaxGen
    /\ bgStartEpoch \in 0..MaxGen
    /\ eventBusState \in {"Active", "Stopped"}
    /\ mutexHeld \in BOOLEAN
    /\ lateAsyncCommit \in BOOLEAN
    /\ eventAfterBusStop \in BOOLEAN
    /\ appBarLeaked \in BOOLEAN
    /\ MutexTypeOK(lockOwner, LockSet, Actors, NoActor)
    /\ newSingletonState \in {"Active", "Drained", "StaleFault"}
    /\ iconThemeEpoch \in 0..MaxGen
    /\ batIconLoadEpoch \in 0..MaxGen
    /\ batIconInFlight \in BOOLEAN
    /\ staleIconPoisonBug \in BOOLEAN
    /\ qmlOverlayState \in {"Closed", "Open", "Drained"}
    /\ qmlOverlayTeardownFault \in BOOLEAN
    /\ upstreamHookState \in {"Active", "Stopped", "HookOpenAfterShutdown"}

Init ==
    /\ appPhase = "Running"
    /\ watcherState = "Active"
    /\ cliState = "Running"
    /\ cliCmdInFlight = FALSE
    /\ cliStoppedAfterApp = FALSE
    /\ appBarSuppressed = 0
    /\ appBarUnsupQueued = FALSE
    /\ systraySuppressCount = 0
    /\ systrayState = "Active"
    /\ bgState = "Idle"
    /\ bgEpoch = 0
    /\ bgStartEpoch = 0
    /\ eventBusState = "Active"
    /\ mutexHeld = TRUE
    /\ lateAsyncCommit = FALSE
    /\ eventAfterBusStop = FALSE
    /\ appBarLeaked = FALSE
    /\ lockOwner = MutexInit(LockSet, NoActor)
    /\ newSingletonState = "Active"
    /\ iconThemeEpoch = 0
    /\ batIconLoadEpoch = 0
    /\ batIconInFlight = FALSE
    /\ staleIconPoisonBug = FALSE
    /\ qmlOverlayState = "Closed"
    /\ qmlOverlayTeardownFault = FALSE
    /\ upstreamHookState = "Active"

(* CLI command dispatch & reload racing shutdown *)
CliRecvCmd ==
    /\ cliState = "Running"
    /\ (appPhase = "Running" \/ ~GuardShutdownBeforeCliStop)
    /\ ~cliCmdInFlight
    /\ cliCmdInFlight' = TRUE
    /\ UNCHANGED <<
        appPhase, watcherState, cliState, cliStoppedAfterApp,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgState, bgEpoch, bgStartEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
        staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>

CliFinishCmd ==
    /\ cliCmdInFlight
    /\ cliCmdInFlight' = FALSE
    /\ IF GuardShutdownBeforeCliStop
       THEN UNCHANGED cliState
       ELSE IF appPhase /= "Running"
            THEN cliState' = "Resurrected"
            ELSE UNCHANGED cliState
    /\ UNCHANGED <<
        appPhase, watcherState, cliStoppedAfterApp,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgState, bgEpoch, bgStartEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
        staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>

(* ConfigWatcher reload event racing Watcher.stop() *)
WatcherConfigModified ==
    /\ watcherState = "Active" \/ ~GuardWatcherStopFence
    /\ appPhase = "Running" \/ ~GuardWatcherStopFence
    /\ IF appPhase /= "Running"
       THEN watcherState' = "ReloadedAfterQuit"
       ELSE UNCHANGED watcherState
    /\ UNCHANGED <<
        appPhase, cliState, cliCmdInFlight, cliStoppedAfterApp,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgState, bgEpoch, bgStartEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
        staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>

(* Systray broadcast_taskbar_created -> AppBarManager.suppress() / QTimer(0) unsuppress() *)
SystraySuppressAppBar ==
    /\ systrayState = "Active"
    /\ appPhase = "Running"
    /\ systraySuppressCount < MaxGen
    /\ appBarSuppressed < 2
    /\ appBarSuppressed' = appBarSuppressed + 1
    /\ appBarUnsupQueued' = TRUE
    /\ systraySuppressCount' = systraySuppressCount + 1
    /\ UNCHANGED <<
        appPhase, watcherState, cliState, cliCmdInFlight, cliStoppedAfterApp,
        systrayState, bgState, bgEpoch, bgStartEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
        staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>

AppBarUnsuppressTimer ==
    /\ appBarUnsupQueued
    /\ appBarSuppressed > 0
    /\ appBarSuppressed' = appBarSuppressed - 1
    /\ appBarUnsupQueued' = (appBarSuppressed - 1 > 0)
    /\ UNCHANGED <<
        appPhase, watcherState, cliState, cliCmdInFlight, cliStoppedAfterApp,
        systraySuppressCount, systrayState, bgState, bgEpoch, bgStartEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
        staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>

(* Background WinRT / Hardware / Worker / DND async cycle *)
BgStartWork ==
    /\ appPhase = "Running"
    /\ bgState = "Idle"
    /\ bgEpoch < MaxGen
    /\ bgState' = "Running"
    /\ bgStartEpoch' = bgEpoch
    /\ UNCHANGED <<
        appPhase, watcherState, cliState, cliCmdInFlight, cliStoppedAfterApp,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
        staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>

BgFinishCommit ==
    /\ bgState = "Running"
    /\ IF GuardBackgroundTeardownFence
       THEN IF appPhase = "Running" /\ bgStartEpoch = bgEpoch /\ eventBusState = "Active"
            THEN /\ bgState' = "Idle"
                 /\ UNCHANGED <<lateAsyncCommit, eventAfterBusStop>>
            ELSE /\ bgState' = "Drained"
                 /\ UNCHANGED <<lateAsyncCommit, eventAfterBusStop>>
       ELSE /\ bgState' = "Idle"
            /\ lateAsyncCommit' = (lateAsyncCommit \/ appPhase /= "Running")
            /\ eventAfterBusStop' = (eventAfterBusStop \/ eventBusState /= "Active")
    /\ UNCHANGED <<
        appPhase, watcherState, cliState, cliCmdInFlight, cliStoppedAfterApp,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgEpoch, bgStartEpoch,
        eventBusState, mutexHeld, appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
        staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>

(* Ordered global shutdown sequence *)
BeginShutdown ==
    /\ appPhase = "Running"
    /\ MutexCanAcquire(lockOwner, "AppLock", NoActor)
    /\ appPhase' = "ShuttingDown"
    /\ watcherState' = "Stopped"
    /\ IF bgEpoch < MaxGen THEN bgEpoch' = bgEpoch + 1 ELSE UNCHANGED bgEpoch
    /\ UNCHANGED <<
        cliState, cliCmdInFlight, cliStoppedAfterApp,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgState, bgStartEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
        staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>

StopCliServer ==
    /\ appPhase = "ShuttingDown"
    /\ cliState = "Running"
    /\ ~cliCmdInFlight
    /\ MutexCanAcquire(lockOwner, "CliLock", NoActor)
    /\ cliState' = "Stopped"
    /\ cliStoppedAfterApp' = TRUE
    /\ UNCHANGED <<
        appPhase, watcherState, cliCmdInFlight,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgState, bgEpoch, bgStartEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
        staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>

StopSystrayAndFlushAppBar ==
    /\ appPhase = "ShuttingDown"
    /\ systrayState = "Active"
    /\ systrayState' = "Stopped"
    /\ IF GuardAppBarSuppressBalance
       THEN /\ appBarSuppressed' = 0
            /\ appBarUnsupQueued' = FALSE
            /\ UNCHANGED appBarLeaked
       ELSE /\ appBarLeaked' = (appBarLeaked \/ appBarSuppressed > 0)
            /\ UNCHANGED <<appBarSuppressed, appBarUnsupQueued>>
    /\ UNCHANGED <<
        appPhase, watcherState, cliState, cliCmdInFlight, cliStoppedAfterApp,
        systraySuppressCount, bgState, bgEpoch, bgStartEpoch, eventBusState, mutexHeld,
        lateAsyncCommit, eventAfterBusStop, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
        staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>

(* New e01ca820 singletons teardown (LogitechManager, DiskWorker, AlarmService, EnergySaver) *)
DrainNewSingletons ==
    /\ appPhase = "ShuttingDown"
    /\ newSingletonState = "Active"
    /\ newSingletonState' = IF GuardNewSingletonsTeardown THEN "Drained" ELSE "StaleFault"
    /\ UNCHANGED <<
        appPhase, watcherState, cliState, cliCmdInFlight, cliStoppedAfterApp,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgState, bgEpoch, bgStartEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        iconThemeEpoch, batIconLoadEpoch, batIconInFlight, staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>

(* Seam: IconService._reload_all() theme switch racing BatteryHistory icon load *)
BatHistoryStartIconLoad ==
    /\ appPhase = "Running"
    /\ ~batIconInFlight
    /\ batIconInFlight' = TRUE
    /\ batIconLoadEpoch' = iconThemeEpoch
    /\ UNCHANGED <<
        appPhase, watcherState, cliState, cliCmdInFlight, cliStoppedAfterApp,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgState, bgEpoch, bgStartEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>

IconThemeReload ==
    /\ appPhase = "Running"
    /\ iconThemeEpoch < MaxGen
    /\ iconThemeEpoch' = iconThemeEpoch + 1
    /\ UNCHANGED <<
        appPhase, watcherState, cliState, cliCmdInFlight, cliStoppedAfterApp,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgState, bgEpoch, bgStartEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, batIconLoadEpoch, batIconInFlight, staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>

BatHistoryCommitIcon ==
    /\ batIconInFlight
    /\ batIconInFlight' = FALSE
    /\ IF GuardIconThemeEpochFence
       THEN UNCHANGED staleIconPoisonBug
       ELSE staleIconPoisonBug' = (staleIconPoisonBug \/ batIconLoadEpoch < iconThemeEpoch)
    /\ UNCHANGED <<
        appPhase, watcherState, cliState, cliCmdInFlight, cliStoppedAfterApp,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgState, bgEpoch, bgStartEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>


(* Seam 7: QML popups/overlays/timers racing BarWindow & App.shutdown teardown *)
QmlOverlayOpen ==
    /\ appPhase = "Running"
    /\ qmlOverlayState = "Closed"
    /\ qmlOverlayState' = "Open"
    /\ UNCHANGED <<
        appPhase, watcherState, cliState, cliCmdInFlight, cliStoppedAfterApp,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgState, bgEpoch, bgStartEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
        staleIconPoisonBug, qmlOverlayTeardownFault,
        upstreamHookState
       >>

DrainQmlOverlays ==
    /\ appPhase = "ShuttingDown"
    /\ qmlOverlayState /= "Drained"
    /\ qmlOverlayState' = "Drained"
    /\ IF GuardQmlPopupOverlayTeardown
       THEN UNCHANGED qmlOverlayTeardownFault
       ELSE qmlOverlayTeardownFault' = (qmlOverlayTeardownFault \/ qmlOverlayState = "Open")
    /\ UNCHANGED <<
        appPhase, watcherState, cliState, cliCmdInFlight, cliStoppedAfterApp,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgState, bgEpoch, bgStartEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
        staleIconPoisonBug,
        upstreamHookState
       >>

(* Seam 8: GraphicsMemory WinEventHook & AppDescriptions singleton teardown before window close *)
StopUpstreamSingletons ==
    /\ appPhase = "ShuttingDown"
    /\ upstreamHookState = "Active"
    /\ upstreamHookState' = IF GuardUpstreamSingletonsTeardown THEN "Stopped" ELSE "HookOpenAfterShutdown"
    /\ UNCHANGED <<
        appPhase, watcherState, cliState, cliCmdInFlight, cliStoppedAfterApp,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgState, bgEpoch, bgStartEpoch,
        eventBusState, mutexHeld, lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
        staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault
       >>

CompleteShutdown ==
    /\ qmlOverlayState = "Drained"
    /\ appPhase = "ShuttingDown"
    /\ cliState = "Stopped"
    /\ systrayState = "Stopped"
    /\ newSingletonState = "Drained"
    /\ upstreamHookState /= "Active"
    /\ bgState \in {"Idle", "Drained"}
    /\ appBarSuppressed = 0 \/ ~GuardAppBarSuppressBalance
    /\ eventBusState' = "Stopped"
    /\ appPhase' = "Stopped"
    /\ mutexHeld' = FALSE
    /\ UNCHANGED <<
        watcherState, cliState, cliCmdInFlight, cliStoppedAfterApp,
        appBarSuppressed, appBarUnsupQueued, systraySuppressCount, systrayState, bgState, bgEpoch, bgStartEpoch,
        lateAsyncCommit, eventAfterBusStop,
        appBarLeaked, lockOwner,
        newSingletonState, iconThemeEpoch, batIconLoadEpoch, batIconInFlight,
        staleIconPoisonBug,
        qmlOverlayState, qmlOverlayTeardownFault,
        upstreamHookState
       >>

ResetCycle ==
    /\ appPhase = "Stopped"
    /\ cliState = "Stopped"
    /\ systrayState = "Stopped"
    /\ newSingletonState = "Drained"
    /\ upstreamHookState = "Stopped"
    /\ eventBusState = "Stopped"
    /\ ~mutexHeld
    /\ appPhase' = "Running"
    /\ watcherState' = "Active"
    /\ cliState' = "Running"
    /\ cliCmdInFlight' = FALSE
    /\ cliStoppedAfterApp' = FALSE
    /\ appBarSuppressed' = 0
    /\ appBarUnsupQueued' = FALSE
    /\ systraySuppressCount' = 0
    /\ systrayState' = "Active"
    /\ bgState' = "Idle"
    /\ bgEpoch' = 0
    /\ bgStartEpoch' = 0
    /\ eventBusState' = "Active"
    /\ mutexHeld' = TRUE
    /\ lateAsyncCommit' = FALSE
    /\ eventAfterBusStop' = FALSE
    /\ appBarLeaked' = FALSE
    /\ lockOwner' = MutexInit(LockSet, NoActor)
    /\ newSingletonState' = "Active"
    /\ iconThemeEpoch' = 0
    /\ batIconLoadEpoch' = 0
    /\ batIconInFlight' = FALSE
    /\ staleIconPoisonBug' = FALSE
    /\ qmlOverlayState' = "Closed"
    /\ qmlOverlayTeardownFault' = FALSE
    /\ upstreamHookState' = "Active"

Next ==
    \/ CliRecvCmd
    \/ CliFinishCmd
    \/ WatcherConfigModified
    \/ SystraySuppressAppBar
    \/ AppBarUnsuppressTimer
    \/ BgStartWork
    \/ BgFinishCommit
    \/ BeginShutdown
    \/ StopCliServer
    \/ StopSystrayAndFlushAppBar
    \/ DrainNewSingletons
    \/ StopUpstreamSingletons
    \/ BatHistoryStartIconLoad
    \/ IconThemeReload
    \/ BatHistoryCommitIcon
    \/ QmlOverlayOpen
    \/ DrainQmlOverlays
    \/ CompleteShutdown
    \/ ResetCycle

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(StopCliServer)
    /\ WF_vars(StopSystrayAndFlushAppBar)
    /\ WF_vars(DrainNewSingletons)
    /\ WF_vars(StopUpstreamSingletons)
    /\ WF_vars(DrainQmlOverlays)
    /\ WF_vars(CompleteShutdown)
    /\ WF_vars(CliFinishCmd)
    /\ WF_vars(BgFinishCommit)
    /\ WF_vars(AppBarUnsuppressTimer)
    /\ WF_vars(BatHistoryCommitIcon)

(* Safety Invariants *)
NoPostShutdownResurrection == watcherState /= "ReloadedAfterQuit" /\ cliState /= "Resurrected"
NoCliResurrectionAfterQuit == cliState /= "Resurrected"
NoLateAsyncCommitAfterQuit == ~lateAsyncCommit
NoEventBusEmitAfterShutdown == ~eventAfterBusStop
NoOrphanAppBarOrHook == ~appBarLeaked
OrderedTeardownInv == (eventBusState = "Stopped") => (cliState = "Stopped" /\ systrayState = "Stopped" /\ newSingletonState = "Drained" /\ upstreamHookState = "Stopped")
NoStoppedCliWithInFlightCmd == (cliState = "Stopped") => ~cliCmdInFlight
NoNewSingletonTeardownFault == newSingletonState /= "StaleFault"
NoStaleIconThemePoison == ~staleIconPoisonBug
NoQmlOverlayTeardownFault == ~qmlOverlayTeardownFault
NoUpstreamHookLeakAfterShutdown == upstreamHookState /= "HookOpenAfterShutdown"

(* Convergence Liveness *)
EventualGlobalShutdown ==
    (appPhase = "ShuttingDown") ~> (appPhase = "Stopped" /\ eventBusState = "Stopped" /\ ~mutexHeld)

AppBarSuppressEventuallyBalances ==
    [](appBarSuppressed > 0 => <> (appBarSuppressed = 0))

CliCmdEventuallyCompletes ==
    [](cliCmdInFlight => <> ~cliCmdInFlight)

BgWorkEventuallyCompletes ==
    [](bgState = "Running" => <> (bgState \in {"Idle", "Drained"}))

BatIconLoadEventuallyCompletes ==
    [](batIconInFlight => <> ~batIconInFlight)

QmlOverlayEventuallyDrains ==
    []((appPhase = "ShuttingDown" /\ qmlOverlayState = "Open") => <> (qmlOverlayState = "Drained"))

=============================================================================
