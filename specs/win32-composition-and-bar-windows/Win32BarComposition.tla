------------------------ MODULE Win32BarComposition ------------------------
(*
  Formal verification model for YASB subsystem:
    win32-composition-and-bar-windows

  REFINEMENT MAPPING
  Variables -> Source / State:
    - hkState/StopReq/QueueReady/TidLive/Registered/MainPhase
      -> HotkeyListener thread lifecycle & _state_lock guarding PostThreadMessageW
         (src/core/utils/win32/hotkeys.py:165-272)
    - hkTidRecycled/QuitPending/BadQuit -> Win32 kernel thread ID recycling on exit
    - evState/StopReq/TidLive/Hooked/QuitPending
      -> SystemEventListener thread lifecycle, _lock, _thread_id, _hooks, WM_QUIT
         (src/core/utils/win32/event_listener.py:29-107)
    - compState/backdropAlive/graphicsAlive/compositorAlive/dqAlive/compOrderViolated
      -> shutdown_composition() teardown order: backdrops -> _graphics -> _compositor -> _dispatcher_queue
         (src/core/utils/win32/composition.py:209-299)
    - barState/appBarReg/appBarReserved
      -> BarWindow.cleanup() unregister_bar + remove_app_bar
         (src/core/bar/window.py:640-678)
    - alertGen/alertState/alertCapturedGen
      -> alert_dialog _generation fencing between show_alert() and close_alerts()
         and QQuickWindow.sceneGraphError recovery ("SgRecovered" vs "SgFatal")
         (src/core/app/windows/alert_dialog.py:24,69-121,158-235)
    - bdPhase/bdOldConn/bdWinAlive/bdOpShown/bdOldHidden/bdLeaked
      -> Backdrop attach/detach/destroy signal lifecycle & BackdropWindow opacity
         (src/core/bar/backdrop.py:12-135)
    - gmHookState/gmPhase/gmTimerPending/gmLastReleasePhase/gmReleaseCount
      -> GraphicsMemory SetWinEventHook + WindowMemory coalescing _release_timer & stop()
         (src/core/bar/graphics_memory.py:18-115)
    - barCfgVer/barRenderedVer/barRebuildOutcome
      -> BarWindow.apply_config() rollback on failed rebuild() & _disconnect_item_signals
         (src/core/bar/window.py:264-276,369-377)
    - sgPhase/sgApi/sgReloadCount/sgSecondErrSeen/sgLateErrSeen/sgReloadAfterClose
      -> BarWindow._on_scene_graph_error() one-shot software-renderer reload fallback,
         deduplication across bars, alert fallback, and close/shutdown fence
         (src/core/bar/window.py, src/env.py, src/core/app/controller.py)
  Actions -> Source:
    - HkPublishQueue / HkRegister / HkBeginUnregister / HkFinishExit / HkStopBegin / HkPostQuit
      -> HotkeyListener.run() / stop() (src/core/utils/win32/hotkeys.py:224-272)
    - EvStart / EvStop / EvExit -> SystemEventListener.run() / stop() (event_listener.py:80-107)
    - CompBeginShutdown / CompCloseBackdrop / CompCloseGraphics / CompCloseCompositor / CompCloseDQ
      -> shutdown_composition() (src/core/utils/win32/composition.py:209-299)
    - BarHide / BarClose -> BarWindow.hide_bar() / cleanup() (src/core/bar/window.py:569,640-678)
    - AlertQueue / AlertShow / AlertSceneGraphError / AlertCloseAll
      -> show_alert() / _show() / on_scene_graph_error() / close_alerts()
      (src/core/app/windows/alert_dialog.py:69-235)
    - BdAttachW1 / BdAttachW2 / BdOldWindowHide / BdDestroy
      -> Backdrop._attach() / _detach() / _visible_changed() / _cleanup_on_destroy()
         (src/core/bar/backdrop.py:53-135)
  Boundary Assumptions:
    - Win32 PostThreadMessageW targets numeric TIDs that Windows may recycle immediately after thread exit.
    - Qt signal connections run on the main thread; Win32 DispatcherQueue shutdown runs inside a nested QEventLoop.
    - All 6 guard constants are TRUE on current main; mutating any guard to FALSE demonstrates the corresponding race.
  Regression Tests:
    - tests/bar/test_composition_backdrop_fixes.py (T02-1 .. T02-6)
    - tests/app/test_alert_dialog.py
    - tests/app/test_did_shutdown_cli_fixes.py (DID-03)
    - tests/utils/test_win32_hooks_fixes.py
*)
EXTENDS Naturals

CONSTANTS
    \* FALSE in clean e01ca820; TRUE in patched fix
    FIX_HOTKEY_LOCKED_POST,
    \* Existing guards verified present in clean e01ca820
    EV_LOCK_GUARD,
    COMP_ORDER_GUARD,
    APPBAR_CLEANUP_GUARD,
    \* FALSE in clean e01ca820; TRUE in patched fix
    ALERT_GEN_GUARD,
    BACKDROP_DISCONNECT_GUARD,
    \* FALSE in upstream 2c154a74/ef741693; TRUE in patched merge
    FIX_GRAPHICS_MEM_TIMER_STOP,
    FIX_APPLY_CONFIG_ROLLBACK,
    \* Guards BarWindow.sceneGraphError one-shot software fallback & close fence
    FIX_SCENE_GRAPH_FALLBACK_GUARD,
    \* Guards AlertDialog QQuickWindow.sceneGraphError cleanup & non-fatal recovery
    FIX_ALERT_SCENE_GRAPH_GUARD

VARIABLES
    \* --- HotkeyListener (src/core/utils/win32/hotkeys.py) ---
    hkState,          \* "Init" | "QueueReady" | "Registered" | "Unregistering" | "Exited"
    hkStopReq,        \* BOOLEAN: _stop_requested
    hkQueueReady,     \* BOOLEAN: _queue_ready
    hkTidLive,        \* BOOLEAN: _thread_id published & not cleared
    hkTidRecycled,    \* BOOLEAN: OS exited thread and recycled TID
    hkRegistered,     \* BOOLEAN: RegisterHotKey succeeded on worker thread
    hkOwnerOk,        \* BOOLEAN: UnregisterHotKey ran only on owning thread
    hkQuitPending,    \* BOOLEAN: WM_QUIT posted to live worker queue
    hkMainPhase,      \* "Idle" | "Posting" (holding _state_lock iff FIX_HOTKEY_LOCKED_POST)
    hkMainSawTid,     \* BOOLEAN: stop() observed _queue_ready /\ _thread_id != None
    hkBadQuit,        \* BOOLEAN: WM_QUIT posted to a dead/recycled thread ID

    \* --- SystemEventListener (src/core/utils/win32/event_listener.py) ---
    evState,          \* "Init" | "Running" | "Exited"
    evStopReq,        \* BOOLEAN: _stopping
    evTidLive,        \* BOOLEAN: _thread_id != 0
    evHooked,         \* BOOLEAN: SetWinEventHook active
    evQuitPending,    \* BOOLEAN: WM_QUIT posted to listener

    \* --- Composition & BackdropWindow (src/core/utils/win32/composition.py) ---
    compState,        \* "Active" | "ClosingBackdrops" | "ClosingGraphics" | "ClosingCompositor" | "ClosingDQ" | "ShutDown"
    backdropAlive,    \* BOOLEAN
    graphicsAlive,    \* BOOLEAN
    compositorAlive,  \* BOOLEAN
    dqAlive,          \* BOOLEAN
    compOrderViolated,\* BOOLEAN

    \* --- Bar / AppBar (src/core/bar/window.py, appbar.py) ---
    barState,         \* "Active" | "Hidden" | "Closed"
    appBarReg,        \* BOOLEAN: AppBarManager registered
    appBarReserved,   \* BOOLEAN: ABM_SETPOS active

    \* --- AlertDialog (src/core/app/windows/alert_dialog.py) ---
    alertGen,         \* 0..1 (bumped on close_alerts)
    alertState,       \* "Idle" | "Queued" | "Shown" | "SgRecovered" | "SgFatal" | "Dropped" | "Closed"
    alertCapturedGen, \* 0..1

    \* --- Backdrop (src/core/bar/backdrop.py) ---
    bdPhase,          \* "Detached" | "AttachedW1" | "AttachedW2" | "Destroyed"
    bdOldConn,        \* BOOLEAN: W1 visibleChanged/afterAnimating still connected
    bdWinAlive,       \* BOOLEAN: self._backdrop_window still open
    bdOpShown,        \* BOOLEAN: active W2 backdrop opacity > 0
    bdOldHidden,      \* BOOLEAN: W1 emitted visibleChanged(False) after reattach
    bdLeaked,         \* BOOLEAN: Backdrop destroyed with _backdrop_window still open

    \* --- GraphicsMemory & WindowMemory (src/core/bar/graphics_memory.py) ---
    gmHookState,      \* "Active" | "Stopped"
    gmPhase,          \* "Shown" | "Hidden" | "Stopped"
    gmTimerPending,   \* BOOLEAN: WindowMemory._release_timer pending
    gmLastReleasePhase, \* "None" | "Hidden" | "Shown" | "Stopped"
    gmReleaseCount,   \* 0..2: releaseResources() calls during current hide/stop window

    \* --- BarWindow.apply_config (src/core/bar/window.py) ---
    barCfgVer,        \* 1..2: bar.config version
    barRenderedVer,   \* 1..2: rendered QML item config version
    barRebuildOutcome,\* "Idle" | "Failed"

    \* --- BarWindow.sceneGraphError fallback (src/core/bar/window.py, src/env.py) ---
    sgPhase,          \* "Idle" | "FallbackReloading" | "SoftwareActive" | "Alerted" | "Closed"
    sgApi,            \* "D3D11" | "Software"
    sgReloadCount,    \* 0..2: software-rendering fallback reload requests
    sgSecondErrSeen,  \* BOOLEAN: second bar emitted sceneGraphError during fallback reload
    sgLateErrSeen,    \* BOOLEAN: late sceneGraphError emitted after bar close
    sgReloadAfterClose \* BOOLEAN: reload_application invoked after bar close

hkVars == <<hkState, hkStopReq, hkQueueReady, hkTidLive, hkTidRecycled,
            hkRegistered, hkOwnerOk, hkQuitPending, hkMainPhase, hkMainSawTid, hkBadQuit>>
evVars == <<evState, evStopReq, evTidLive, evHooked, evQuitPending>>
compVars == <<compState, backdropAlive, graphicsAlive, compositorAlive, dqAlive, compOrderViolated>>
barVars == <<barState, appBarReg, appBarReserved, barCfgVer, barRenderedVer, barRebuildOutcome,
             sgPhase, sgApi, sgReloadCount, sgSecondErrSeen, sgLateErrSeen, sgReloadAfterClose>>
alertVars == <<alertGen, alertState, alertCapturedGen>>
bdVars == <<bdPhase, bdOldConn, bdWinAlive, bdOpShown, bdOldHidden, bdLeaked,
            gmHookState, gmPhase, gmTimerPending, gmLastReleasePhase, gmReleaseCount>>

vars == <<
    hkState, hkStopReq, hkQueueReady, hkTidLive, hkTidRecycled,
    hkRegistered, hkOwnerOk, hkQuitPending, hkMainPhase, hkMainSawTid, hkBadQuit,
    evState, evStopReq, evTidLive, evHooked, evQuitPending,
    compState, backdropAlive, graphicsAlive, compositorAlive, dqAlive, compOrderViolated,
    barState, appBarReg, appBarReserved, barCfgVer, barRenderedVer, barRebuildOutcome,
    sgPhase, sgApi, sgReloadCount, sgSecondErrSeen, sgLateErrSeen, sgReloadAfterClose,
    alertGen, alertState, alertCapturedGen,
    bdPhase, bdOldConn, bdWinAlive, bdOpShown, bdOldHidden, bdLeaked,
    gmHookState, gmPhase, gmTimerPending, gmLastReleasePhase, gmReleaseCount
>>

Init ==
    /\ hkState = "Init"
    /\ hkStopReq = FALSE
    /\ hkQueueReady = FALSE
    /\ hkTidLive = FALSE
    /\ hkTidRecycled = FALSE
    /\ hkRegistered = FALSE
    /\ hkOwnerOk = TRUE
    /\ hkQuitPending = FALSE
    /\ hkMainPhase = "Idle"
    /\ hkMainSawTid = FALSE
    /\ hkBadQuit = FALSE
    /\ evState = "Init"
    /\ evStopReq = FALSE
    /\ evTidLive = FALSE
    /\ evHooked = FALSE
    /\ evQuitPending = FALSE
    /\ compState = "Active"
    /\ backdropAlive = TRUE
    /\ graphicsAlive = TRUE
    /\ compositorAlive = TRUE
    /\ dqAlive = TRUE
    /\ compOrderViolated = FALSE
    /\ barState = "Active"
    /\ appBarReg = TRUE
    /\ appBarReserved = TRUE
    /\ barCfgVer = 1
    /\ barRenderedVer = 1
    /\ barRebuildOutcome = "Idle"
    /\ sgPhase = "Idle"
    /\ sgApi = "D3D11"
    /\ sgReloadCount = 0
    /\ sgSecondErrSeen = FALSE
    /\ sgLateErrSeen = FALSE
    /\ sgReloadAfterClose = FALSE
    /\ alertGen = 0
    /\ alertState = "Idle"
    /\ alertCapturedGen = 0
    /\ bdPhase = "Detached"
    /\ bdOldConn = FALSE
    /\ bdWinAlive = FALSE
    /\ bdOpShown = FALSE
    /\ bdOldHidden = FALSE
    /\ bdLeaked = FALSE
    /\ gmHookState = "Active"
    /\ gmPhase = "Shown"
    /\ gmTimerPending = FALSE
    /\ gmLastReleasePhase = "None"
    /\ gmReleaseCount = 0

TypeOK ==
    /\ hkState \in {"Init", "QueueReady", "Registered", "Unregistering", "Exited"}
    /\ hkStopReq \in BOOLEAN
    /\ hkQueueReady \in BOOLEAN
    /\ hkTidLive \in BOOLEAN
    /\ hkTidRecycled \in BOOLEAN
    /\ hkRegistered \in BOOLEAN
    /\ hkOwnerOk \in BOOLEAN
    /\ hkQuitPending \in BOOLEAN
    /\ hkMainPhase \in {"Idle", "Posting"}
    /\ hkMainSawTid \in BOOLEAN
    /\ hkBadQuit \in BOOLEAN
    /\ evState \in {"Init", "Running", "Exited"}
    /\ evStopReq \in BOOLEAN
    /\ evTidLive \in BOOLEAN
    /\ evHooked \in BOOLEAN
    /\ evQuitPending \in BOOLEAN
    /\ compState \in {"Active", "ClosingBackdrops", "ClosingGraphics", "ClosingCompositor", "ClosingDQ", "ShutDown"}
    /\ backdropAlive \in BOOLEAN
    /\ graphicsAlive \in BOOLEAN
    /\ compositorAlive \in BOOLEAN
    /\ dqAlive \in BOOLEAN
    /\ compOrderViolated \in BOOLEAN
    /\ barState \in {"Active", "Hidden", "Closed"}
    /\ appBarReg \in BOOLEAN
    /\ appBarReserved \in BOOLEAN
    /\ barCfgVer \in 1..2
    /\ barRenderedVer \in 1..2
    /\ barRebuildOutcome \in {"Idle", "Failed"}
    /\ sgPhase \in {"Idle", "FallbackReloading", "SoftwareActive", "Alerted", "Closed"}
    /\ sgApi \in {"D3D11", "Software"}
    /\ sgReloadCount \in 0..2
    /\ sgSecondErrSeen \in BOOLEAN
    /\ sgLateErrSeen \in BOOLEAN
    /\ sgReloadAfterClose \in BOOLEAN
    /\ alertGen \in 0..1
    /\ alertState \in {"Idle", "Queued", "Shown", "SgRecovered", "SgFatal", "Dropped", "Closed"}
    /\ alertCapturedGen \in 0..1
    /\ bdPhase \in {"Detached", "AttachedW1", "AttachedW2", "Destroyed"}
    /\ bdOldConn \in BOOLEAN
    /\ bdWinAlive \in BOOLEAN
    /\ bdOpShown \in BOOLEAN
    /\ bdOldHidden \in BOOLEAN
    /\ bdLeaked \in BOOLEAN
    /\ gmHookState \in {"Active", "Stopped"}
    /\ gmPhase \in {"Shown", "Hidden", "Stopped"}
    /\ gmTimerPending \in BOOLEAN
    /\ gmLastReleasePhase \in {"None", "Hidden", "Shown", "Stopped"}
    /\ gmReleaseCount \in 0..2

\* True while main thread holds _state_lock during PostThreadMessageW (only when patched)
HkLockHeldByMain == FIX_HOTKEY_LOCKED_POST /\ hkMainPhase = "Posting"

(* -------------------------------------------------------------------------
   1. HotkeyListener Actions (src/core/utils/win32/hotkeys.py:224-259)
   ------------------------------------------------------------------------- *)

HkPublishQueue ==
    /\ hkState = "Init"
    /\ ~HkLockHeldByMain
    /\ IF FIX_HOTKEY_LOCKED_POST
       THEN IF hkStopReq
            THEN /\ hkState' = "Exited"
                 /\ hkQueueReady' = FALSE
                 /\ hkTidLive' = FALSE
            ELSE /\ hkState' = "QueueReady"
                 /\ hkQueueReady' = TRUE
                 /\ hkTidLive' = TRUE
       ELSE \* Unpatched lines 224-237: publishes _thread_id BEFORE checking stop/bindings
            IF hkStopReq
            THEN /\ hkState' = "Exited"
                 /\ hkQueueReady' = TRUE
                 /\ hkTidLive' = TRUE
            ELSE /\ hkState' = "QueueReady"
                 /\ hkQueueReady' = TRUE
                 /\ hkTidLive' = TRUE
    /\ UNCHANGED <<hkStopReq, hkTidRecycled, hkRegistered, hkOwnerOk, hkQuitPending, hkMainPhase, hkMainSawTid, hkBadQuit,
                   evVars, compVars, barVars, alertVars, bdVars>>

HkRegister ==
    /\ hkState = "QueueReady"
    /\ hkState' = "Registered"
    /\ hkRegistered' = TRUE
    /\ UNCHANGED <<hkStopReq, hkQueueReady, hkTidLive, hkTidRecycled, hkOwnerOk, hkQuitPending, hkMainPhase, hkMainSawTid, hkBadQuit,
                   evVars, compVars, barVars, alertVars, bdVars>>

HkBeginUnregister ==
    /\ \/ (hkState = "Registered" /\ hkQuitPending)
       \/ (hkState = "QueueReady" /\ ~hkRegistered)
    /\ hkState' = "Unregistering"
    /\ hkQuitPending' = FALSE
    /\ UNCHANGED <<hkStopReq, hkQueueReady, hkTidLive, hkTidRecycled, hkRegistered, hkOwnerOk, hkMainPhase, hkMainSawTid, hkBadQuit,
                   evVars, compVars, barVars, alertVars, bdVars>>

HkFinishExit ==
    /\ hkState = "Unregistering"
    /\ ~HkLockHeldByMain
    /\ hkState' = "Exited"
    /\ hkQueueReady' = FALSE
    /\ hkTidLive' = IF FIX_HOTKEY_LOCKED_POST THEN FALSE ELSE hkTidLive
    /\ hkRegistered' = FALSE
    /\ hkOwnerOk' = hkOwnerOk
    /\ UNCHANGED <<hkStopReq, hkTidRecycled, hkQuitPending, hkMainPhase, hkMainSawTid, hkBadQuit,
                   evVars, compVars, barVars, alertVars, bdVars>>

HkOsRecycleTid ==
    /\ hkState = "Exited"
    /\ ~hkTidRecycled
    /\ hkTidRecycled' = TRUE
    /\ UNCHANGED <<hkState, hkStopReq, hkQueueReady, hkTidLive, hkRegistered, hkOwnerOk, hkQuitPending, hkMainPhase, hkMainSawTid, hkBadQuit,
                   evVars, compVars, barVars, alertVars, bdVars>>

HkStopBegin ==
    /\ hkMainPhase = "Idle"
    /\ \/ ~hkStopReq
       \/ (hkStopReq /\ hkState = "Exited" /\ hkQueueReady /\ hkTidLive /\ ~hkBadQuit)
    /\ hkStopReq' = TRUE
    /\ IF hkQueueReady /\ hkTidLive
       THEN /\ hkMainPhase' = "Posting"
            /\ hkMainSawTid' = TRUE
       ELSE /\ hkMainPhase' = "Idle"
            /\ hkMainSawTid' = FALSE
    /\ UNCHANGED <<hkState, hkQueueReady, hkTidLive, hkTidRecycled, hkRegistered, hkOwnerOk, hkQuitPending, hkBadQuit,
                   evVars, compVars, barVars, alertVars, bdVars>>

HkPostQuit ==
    /\ hkMainPhase = "Posting"
    /\ hkMainSawTid
    /\ hkMainPhase' = "Idle"
    /\ hkMainSawTid' = FALSE
    /\ IF hkState = "Exited" \/ hkTidRecycled
       THEN /\ hkBadQuit' = TRUE
            /\ hkQuitPending' = hkQuitPending
       ELSE /\ hkQuitPending' = TRUE
            /\ hkBadQuit' = hkBadQuit
    /\ UNCHANGED <<hkState, hkStopReq, hkQueueReady, hkTidLive, hkTidRecycled, hkRegistered, hkOwnerOk,
                   evVars, compVars, barVars, alertVars, bdVars>>

(* -------------------------------------------------------------------------
   2. SystemEventListener Actions (src/core/utils/win32/event_listener.py)
   ------------------------------------------------------------------------- *)

EvStart ==
    /\ evState = "Init"
    /\ IF evStopReq
       THEN /\ evState' = "Exited"
            /\ evTidLive' = FALSE
            /\ evHooked' = FALSE
       ELSE /\ evState' = "Running"
            /\ evTidLive' = TRUE
            /\ evHooked' = TRUE
    /\ UNCHANGED <<hkVars, evStopReq, evQuitPending, compVars, barVars, alertVars, bdVars>>

EvStop ==
    /\ ~evStopReq
    /\ evStopReq' = TRUE
    /\ IF EV_LOCK_GUARD
       THEN IF evTidLive
            THEN evQuitPending' = TRUE
            ELSE UNCHANGED evQuitPending
       ELSE evQuitPending' = TRUE
    /\ UNCHANGED <<hkVars, evState, evTidLive, evHooked, compVars, barVars, alertVars, bdVars>>

EvExit ==
    /\ evState = "Running"
    /\ evQuitPending
    /\ evState' = "Exited"
    /\ evTidLive' = FALSE
    /\ evHooked' = FALSE
    /\ evQuitPending' = FALSE
    /\ UNCHANGED <<hkVars, evStopReq, compVars, barVars, alertVars, bdVars>>

(* -------------------------------------------------------------------------
   3. Composition & BackdropWindow Actions (src/core/utils/win32/composition.py)
   ------------------------------------------------------------------------- *)

CompBeginShutdown ==
    /\ compState = "Active"
    /\ compState' = "ClosingBackdrops"
    /\ UNCHANGED <<hkVars, evVars, backdropAlive, graphicsAlive, compositorAlive, dqAlive, compOrderViolated, barVars, alertVars, bdVars>>

CompCloseBackdrop ==
    /\ compState = "ClosingBackdrops"
    /\ IF COMP_ORDER_GUARD
       THEN /\ backdropAlive' = FALSE
            /\ compState' = "ClosingGraphics"
            /\ compOrderViolated' = compOrderViolated
            /\ UNCHANGED <<graphicsAlive, compositorAlive, dqAlive>>
       ELSE /\ graphicsAlive' = FALSE
            /\ compOrderViolated' = backdropAlive
            /\ compState' = "ClosingCompositor"
            /\ UNCHANGED <<backdropAlive, compositorAlive, dqAlive>>
    /\ UNCHANGED <<hkVars, evVars, barVars, alertVars, bdVars>>

CompCloseGraphics ==
    /\ compState = "ClosingGraphics"
    /\ graphicsAlive' = FALSE
    /\ compState' = "ClosingCompositor"
    /\ UNCHANGED <<hkVars, evVars, backdropAlive, compositorAlive, dqAlive, compOrderViolated, barVars, alertVars, bdVars>>

CompCloseCompositor ==
    /\ compState = "ClosingCompositor"
    /\ compositorAlive' = FALSE
    /\ compState' = "ClosingDQ"
    /\ UNCHANGED <<hkVars, evVars, backdropAlive, graphicsAlive, dqAlive, compOrderViolated, barVars, alertVars, bdVars>>

CompCloseDQ ==
    /\ compState = "ClosingDQ"
    /\ dqAlive' = FALSE
    /\ compState' = "ShutDown"
    /\ UNCHANGED <<hkVars, evVars, backdropAlive, graphicsAlive, compositorAlive, compOrderViolated, barVars, alertVars, bdVars>>

(* -------------------------------------------------------------------------
   4. BarWindow / AppBar Actions (src/core/bar/window.py:577-594)
   ------------------------------------------------------------------------- *)

BarHide ==
    /\ barState = "Active"
    /\ barState' = "Hidden"
    /\ UNCHANGED <<hkVars, evVars, compVars, appBarReg, appBarReserved, barCfgVer, barRenderedVer, barRebuildOutcome,
                   sgPhase, sgApi, sgReloadCount, sgSecondErrSeen, sgLateErrSeen, sgReloadAfterClose, alertVars, bdVars>>

BarApplyConfigFail ==
    /\ hkState = "Exited" /\ evState = "Exited" /\ compState = "ShutDown" /\ alertGen = 1
    /\ barState = "Active"
    /\ barRebuildOutcome = "Idle"
    /\ barRebuildOutcome' = "Failed"
    /\ barCfgVer' = IF FIX_APPLY_CONFIG_ROLLBACK THEN barRenderedVer ELSE 2
    /\ UNCHANGED <<hkVars, evVars, compVars, barState, appBarReg, appBarReserved, barRenderedVer,
                   sgPhase, sgApi, sgReloadCount, sgSecondErrSeen, sgLateErrSeen, sgReloadAfterClose, alertVars, bdVars>>

BarClose ==
    /\ barState \in {"Active", "Hidden"}
    /\ barState' = "Closed"
    /\ IF APPBAR_CLEANUP_GUARD
       THEN /\ appBarReg' = FALSE
            /\ appBarReserved' = FALSE
       ELSE UNCHANGED <<appBarReg, appBarReserved>>
    /\ UNCHANGED <<hkVars, evVars, compVars, barCfgVer, barRenderedVer, barRebuildOutcome,
                   sgPhase, sgApi, sgReloadCount, sgSecondErrSeen, sgLateErrSeen, sgReloadAfterClose, alertVars, bdVars>>

(* -------------------------------------------------------------------------
   5. AlertDialog Generation Fencing (src/core/app/windows/alert_dialog.py:20-68)
   ------------------------------------------------------------------------- *)

AlertQueue ==
    /\ alertState = "Idle"
    /\ alertGen = 0
    /\ alertState' = "Queued"
    /\ alertCapturedGen' = alertGen
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertGen, bdVars>>

AlertShow ==
    /\ alertState = "Queued"
    /\ IF ALERT_GEN_GUARD /\ alertCapturedGen /= alertGen
       THEN alertState' = "Dropped"
       ELSE alertState' = "Shown"
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertGen, alertCapturedGen, bdVars>>

AlertSceneGraphError ==
    /\ alertState = "Shown"
    /\ alertState' = IF FIX_ALERT_SCENE_GRAPH_GUARD THEN "SgRecovered" ELSE "SgFatal"
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertGen, alertCapturedGen, bdVars>>

AlertCloseAll ==
    /\ alertGen = 0
    /\ alertGen' = 1
    /\ alertState' = IF alertState \in {"Shown", "SgRecovered"} THEN "Closed" ELSE alertState
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertCapturedGen, bdVars>>

(* -------------------------------------------------------------------------
   6. Backdrop Popup Signal Lifecycle (src/core/bar/backdrop.py:25-73, 1710116b)
   ------------------------------------------------------------------------- *)

BdAttachW1 ==
    /\ bdPhase = "Detached"
    /\ bdPhase' = "AttachedW1"
    /\ bdWinAlive' = TRUE
    /\ bdOpShown' = TRUE
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertVars, bdOldConn, bdOldHidden, bdLeaked,
                   gmHookState, gmPhase, gmTimerPending, gmLastReleasePhase, gmReleaseCount>>

BdAttachW2 ==
    /\ bdPhase = "AttachedW1"
    /\ bdPhase' = "AttachedW2"
    /\ bdWinAlive' = TRUE
    /\ bdOpShown' = TRUE
    /\ bdOldConn' = ~BACKDROP_DISCONNECT_GUARD
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertVars, bdOldHidden, bdLeaked,
                   gmHookState, gmPhase, gmTimerPending, gmLastReleasePhase, gmReleaseCount>>

BdOldWindowHide ==
    \* Old popup window W1 emits visibleChanged(False) after Backdrop reattached to W2
    /\ bdPhase = "AttachedW2"
    /\ ~bdOldHidden
    /\ bdOldHidden' = TRUE
    /\ IF bdOldConn /\ bdWinAlive /\ bdOpShown
       THEN bdOpShown' = FALSE
       ELSE UNCHANGED bdOpShown
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertVars, bdPhase, bdOldConn, bdWinAlive, bdLeaked,
                   gmHookState, gmPhase, gmTimerPending, gmLastReleasePhase, gmReleaseCount>>

BdDestroy ==
    /\ bdPhase \in {"AttachedW1", "AttachedW2"}
    /\ bdPhase' = "Destroyed"
    /\ IF BACKDROP_DISCONNECT_GUARD
       THEN /\ bdWinAlive' = FALSE
            /\ bdOldConn' = FALSE
            /\ bdOpShown' = FALSE
            /\ UNCHANGED bdLeaked
       ELSE /\ bdLeaked' = (bdLeaked \/ bdWinAlive)
            /\ UNCHANGED <<bdWinAlive, bdOldConn, bdOpShown>>
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertVars, bdOldHidden,
                   gmHookState, gmPhase, gmTimerPending, gmLastReleasePhase, gmReleaseCount>>

(* -------------------------------------------------------------------------
   7. GraphicsMemory & WindowMemory Release Lifecycle (graphics_memory.py)
   Phased after unrelated Win32 hotkey/event/composition slices settle so
   BFS explores full hide/reshow/stop/timer interleavings without Cartesian blowup.
   ------------------------------------------------------------------------- *)

GmSliceReady ==
    /\ hkState = "Exited"
    /\ hkMainPhase = "Idle"
    /\ evState = "Exited"
    /\ compState = "ShutDown"
    /\ alertGen = 1
    /\ alertState \in {"Idle", "Dropped", "Closed"}
    /\ bdPhase = "Destroyed"

GmPopupHide ==
    /\ GmSliceReady
    /\ gmHookState = "Active"
    /\ gmPhase = "Shown"
    /\ gmPhase' = "Hidden"
    /\ gmTimerPending' = (gmReleaseCount = 0 \/ ~FIX_GRAPHICS_MEM_TIMER_STOP)
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertVars,
                   bdPhase, bdOldConn, bdWinAlive, bdOpShown, bdOldHidden, bdLeaked,
                   gmHookState, gmLastReleasePhase, gmReleaseCount>>

GmPopupReshow ==
    /\ GmSliceReady
    /\ gmHookState = "Active"
    /\ gmPhase = "Hidden"
    /\ gmPhase' = "Shown"
    /\ gmTimerPending' = IF FIX_GRAPHICS_MEM_TIMER_STOP THEN FALSE ELSE gmTimerPending
    /\ gmReleaseCount' = IF gmReleaseCount > 0 THEN 0 ELSE gmReleaseCount
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertVars,
                   bdPhase, bdOldConn, bdWinAlive, bdOpShown, bdOldHidden, bdLeaked,
                   gmHookState, gmLastReleasePhase>>

GmStop ==
    /\ GmSliceReady
    /\ gmHookState = "Active"
    /\ gmHookState' = "Stopped"
    /\ gmPhase' = "Stopped"
    /\ gmTimerPending' = IF FIX_GRAPHICS_MEM_TIMER_STOP THEN FALSE ELSE gmTimerPending
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertVars,
                   bdPhase, bdOldConn, bdWinAlive, bdOpShown, bdOldHidden, bdLeaked,
                   gmLastReleasePhase, gmReleaseCount>>

GmTimerFire ==
    /\ gmTimerPending
    /\ gmTimerPending' = FALSE
    /\ IF gmPhase = "Hidden" /\ gmReleaseCount = 0
       THEN /\ gmLastReleasePhase' = "Hidden"
            /\ gmReleaseCount' = 1
       ELSE IF ~FIX_GRAPHICS_MEM_TIMER_STOP
            THEN /\ gmLastReleasePhase' = gmPhase
                 /\ gmReleaseCount' = IF gmReleaseCount < 2 THEN gmReleaseCount + 1 ELSE gmReleaseCount
            ELSE UNCHANGED <<gmLastReleasePhase, gmReleaseCount>>
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertVars,
                   bdPhase, bdOldConn, bdWinAlive, bdOpShown, bdOldHidden, bdLeaked,
                   gmHookState, gmPhase>>

(* -------------------------------------------------------------------------
   8. BarWindow.sceneGraphError Software-Renderer Fallback (window.py, env.py)
   Phased after GraphicsMemory settles so BFS explores every fallback,
   second-bar dedup, software re-error, and post-close late error path.
   ------------------------------------------------------------------------- *)

SgSliceReady ==
    /\ GmSliceReady
    /\ gmHookState = "Stopped"
    /\ ~gmTimerPending

SgErrorHardware ==
    /\ SgSliceReady
    /\ sgPhase = "Idle"
    /\ sgApi = "D3D11"
    /\ sgPhase' = "FallbackReloading"
    /\ sgReloadCount' = IF sgReloadCount < 2 THEN sgReloadCount + 1 ELSE sgReloadCount
    /\ UNCHANGED <<hkVars, evVars, compVars, barState, appBarReg, appBarReserved, barCfgVer, barRenderedVer, barRebuildOutcome,
                   sgApi, sgSecondErrSeen, sgLateErrSeen, sgReloadAfterClose, alertVars, bdVars>>

SgSecondBarError ==
    /\ SgSliceReady
    /\ sgPhase = "FallbackReloading"
    /\ ~sgSecondErrSeen
    /\ sgSecondErrSeen' = TRUE
    /\ sgReloadCount' = IF FIX_SCENE_GRAPH_FALLBACK_GUARD
                        THEN sgReloadCount
                        ELSE (IF sgReloadCount < 2 THEN sgReloadCount + 1 ELSE sgReloadCount)
    /\ UNCHANGED <<hkVars, evVars, compVars, barState, appBarReg, appBarReserved, barCfgVer, barRenderedVer, barRebuildOutcome,
                   sgPhase, sgApi, sgLateErrSeen, sgReloadAfterClose, alertVars, bdVars>>

SgReloadSucceed ==
    /\ sgPhase = "FallbackReloading"
    /\ sgPhase' = "SoftwareActive"
    /\ sgApi' = "Software"
    /\ UNCHANGED <<hkVars, evVars, compVars, barState, appBarReg, appBarReserved, barCfgVer, barRenderedVer, barRebuildOutcome,
                   sgReloadCount, sgSecondErrSeen, sgLateErrSeen, sgReloadAfterClose, alertVars, bdVars>>

SgReloadAbortOrFail ==
    /\ sgPhase = "FallbackReloading"
    /\ sgPhase' = "Alerted"
    /\ UNCHANGED <<hkVars, evVars, compVars, barState, appBarReg, appBarReserved, barCfgVer, barRenderedVer, barRebuildOutcome,
                   sgApi, sgReloadCount, sgSecondErrSeen, sgLateErrSeen, sgReloadAfterClose, alertVars, bdVars>>

SgErrorSoftware ==
    /\ sgPhase = "SoftwareActive"
    /\ sgApi = "Software"
    /\ IF FIX_SCENE_GRAPH_FALLBACK_GUARD
       THEN /\ sgPhase' = "Alerted"
            /\ UNCHANGED sgReloadCount
       ELSE /\ sgPhase' = "FallbackReloading"
            /\ sgReloadCount' = IF sgReloadCount < 2 THEN sgReloadCount + 1 ELSE sgReloadCount
    /\ UNCHANGED <<hkVars, evVars, compVars, barState, appBarReg, appBarReserved, barCfgVer, barRenderedVer, barRebuildOutcome,
                   sgApi, sgSecondErrSeen, sgLateErrSeen, sgReloadAfterClose, alertVars, bdVars>>

SgClose ==
    /\ SgSliceReady
    /\ sgPhase \in {"Idle", "SoftwareActive", "Alerted"}
    /\ sgPhase' = "Closed"
    /\ UNCHANGED <<hkVars, evVars, compVars, barState, appBarReg, appBarReserved, barCfgVer, barRenderedVer, barRebuildOutcome,
                   sgApi, sgReloadCount, sgSecondErrSeen, sgLateErrSeen, sgReloadAfterClose, alertVars, bdVars>>

SgLateErrorAfterClose ==
    /\ sgPhase = "Closed"
    /\ ~sgLateErrSeen
    /\ sgLateErrSeen' = TRUE
    /\ sgReloadAfterClose' = IF FIX_SCENE_GRAPH_FALLBACK_GUARD THEN sgReloadAfterClose ELSE TRUE
    /\ UNCHANGED <<hkVars, evVars, compVars, barState, appBarReg, appBarReserved, barCfgVer, barRenderedVer, barRebuildOutcome,
                   sgPhase, sgApi, sgReloadCount, sgSecondErrSeen, alertVars, bdVars>>

AllTerminal ==
    /\ hkState = "Exited"
    /\ hkMainPhase = "Idle"
    /\ evState = "Exited"
    /\ compState = "ShutDown"
    /\ barState = "Closed"
    /\ alertGen = 1
    /\ alertState \in {"Idle", "Dropped", "Closed"}
    /\ bdPhase = "Destroyed"
    /\ gmHookState = "Stopped"
    /\ ~gmTimerPending
    /\ sgPhase = "Closed"

ResetCycle ==
    /\ AllTerminal
    /\ hkState' = "Init"
    /\ hkStopReq' = FALSE
    /\ hkQueueReady' = FALSE
    /\ hkTidLive' = FALSE
    /\ hkTidRecycled' = FALSE
    /\ hkRegistered' = FALSE
    /\ hkOwnerOk' = TRUE
    /\ hkQuitPending' = FALSE
    /\ hkMainPhase' = "Idle"
    /\ hkMainSawTid' = FALSE
    /\ hkBadQuit' = FALSE
    /\ evState' = "Init"
    /\ evStopReq' = FALSE
    /\ evTidLive' = FALSE
    /\ evHooked' = FALSE
    /\ evQuitPending' = FALSE
    /\ compState' = "Active"
    /\ backdropAlive' = TRUE
    /\ graphicsAlive' = TRUE
    /\ compositorAlive' = TRUE
    /\ dqAlive' = TRUE
    /\ compOrderViolated' = FALSE
    /\ barState' = "Active"
    /\ appBarReg' = TRUE
    /\ appBarReserved' = TRUE
    /\ barCfgVer' = 1
    /\ barRenderedVer' = 1
    /\ barRebuildOutcome' = "Idle"
    /\ sgPhase' = "Idle"
    /\ sgApi' = "D3D11"
    /\ sgReloadCount' = 0
    /\ sgSecondErrSeen' = FALSE
    /\ sgLateErrSeen' = FALSE
    /\ sgReloadAfterClose' = FALSE
    /\ alertGen' = 0
    /\ alertState' = "Idle"
    /\ alertCapturedGen' = 0
    /\ bdPhase' = "Detached"
    /\ bdOldConn' = FALSE
    /\ bdWinAlive' = FALSE
    /\ bdOpShown' = FALSE
    /\ bdOldHidden' = FALSE
    /\ bdLeaked' = FALSE
    /\ gmHookState' = "Active"
    /\ gmPhase' = "Shown"
    /\ gmTimerPending' = FALSE
    /\ gmLastReleasePhase' = "None"
    /\ gmReleaseCount' = 0

Next ==
    \/ HkPublishQueue
    \/ HkRegister
    \/ HkBeginUnregister
    \/ HkFinishExit
    \/ HkOsRecycleTid
    \/ HkStopBegin
    \/ HkPostQuit
    \/ EvStart
    \/ EvStop
    \/ EvExit
    \/ CompBeginShutdown
    \/ CompCloseBackdrop
    \/ CompCloseGraphics
    \/ CompCloseCompositor
    \/ CompCloseDQ
    \/ BarHide
    \/ BarApplyConfigFail
    \/ BarClose
    \/ AlertQueue
    \/ AlertShow
    \/ AlertSceneGraphError
    \/ AlertCloseAll
    \/ BdAttachW1
    \/ BdAttachW2
    \/ BdOldWindowHide
    \/ BdDestroy
    \/ GmPopupHide
    \/ GmPopupReshow
    \/ GmStop
    \/ GmTimerFire
    \/ SgErrorHardware
    \/ SgSecondBarError
    \/ SgReloadSucceed
    \/ SgReloadAbortOrFail
    \/ SgErrorSoftware
    \/ SgClose
    \/ SgLateErrorAfterClose
    \/ ResetCycle

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(HkPublishQueue)
    /\ WF_vars(HkRegister)
    /\ WF_vars(HkStopBegin)
    /\ WF_vars(HkPostQuit)
    /\ WF_vars(HkBeginUnregister)
    /\ WF_vars(HkFinishExit)
    /\ WF_vars(EvStart)
    /\ WF_vars(EvStop)
    /\ WF_vars(EvExit)
    /\ WF_vars(CompBeginShutdown)
    /\ WF_vars(CompCloseBackdrop)
    /\ WF_vars(CompCloseGraphics)
    /\ WF_vars(CompCloseCompositor)
    /\ WF_vars(CompCloseDQ)
    /\ WF_vars(BarClose)
    /\ WF_vars(AlertShow)
    /\ WF_vars(AlertCloseAll)
    /\ WF_vars(BdAttachW1)
    /\ WF_vars(BdAttachW2)
    /\ WF_vars(BdOldWindowHide)
    /\ WF_vars(BdDestroy)
    /\ WF_vars(GmStop)
    /\ WF_vars(GmTimerFire)
    /\ WF_vars(SgReloadSucceed)
    /\ WF_vars(SgReloadAbortOrFail)
    /\ WF_vars(SgClose)

(* -------------------------------------------------------------------------
   Safety Invariants
   ------------------------------------------------------------------------- *)

NoQuitToRecycledTid == ~hkBadQuit

UnregisterOnOwnerThread == hkOwnerOk

NoStaleHotkeysAfterExit ==
    (hkState = "Exited") => ~hkRegistered

NoEvQuitToRecycledTid == (evState = "Exited") => ~evQuitPending

NoHooksAfterExit ==
    (evState = "Exited") => ~evHooked

CompTeardownOrderInv ==
    /\ ~compOrderViolated
    /\ ((~graphicsAlive \/ ~compositorAlive \/ ~dqAlive) => ~backdropAlive)

NoAppBarLeakAfterClose ==
    (barState = "Closed") => (~appBarReg /\ ~appBarReserved)

NoStaleAlertShownAfterClose ==
    ~(alertGen = 1 /\ alertState = "Shown")

NoAlertSceneGraphFatal ==
    alertState /= "SgFatal"

NoBackdropCrossWindowClobber ==
    (bdPhase = "AttachedW2" /\ bdWinAlive) => bdOpShown

NoBackdropLeakOnDestroy ==
    ~bdLeaked

NoGraphicsReleaseAfterStopOrReshow ==
    /\ gmLastReleasePhase \in {"None", "Hidden"}
    /\ gmReleaseCount <= 1

BarConfigMatchesRendered ==
    barCfgVer = barRenderedVer

NoDuplicateOrInfiniteSgReload ==
    sgReloadCount <= 1

NoSceneGraphReloadAfterClose ==
    ~sgReloadAfterClose

(* -------------------------------------------------------------------------
   Temporal Liveness Property
   ------------------------------------------------------------------------- *)

EventualCleanShutdown ==
    <>AllTerminal

=============================================================================
