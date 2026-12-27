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
         (src/core/app/windows/alert_dialog.py:24,69-121,182-206)
    - bdPhase/bdOldConn/bdWinAlive/bdOpShown/bdOldHidden/bdLeaked
      -> Backdrop attach/detach/destroy signal lifecycle & BackdropWindow opacity
         (src/core/bar/backdrop.py:12-135)
  Actions -> Source:
    - HkPublishQueue / HkRegister / HkBeginUnregister / HkFinishExit / HkStopBegin / HkPostQuit
      -> HotkeyListener.run() / stop() (src/core/utils/win32/hotkeys.py:224-272)
    - EvStart / EvStop / EvExit -> SystemEventListener.run() / stop() (event_listener.py:80-107)
    - CompBeginShutdown / CompCloseBackdrop / CompCloseGraphics / CompCloseCompositor / CompCloseDQ
      -> shutdown_composition() (src/core/utils/win32/composition.py:209-299)
    - BarHide / BarClose -> BarWindow.hide_bar() / cleanup() (src/core/bar/window.py:569,640-678)
    - AlertQueue / AlertShow / AlertCloseAll -> show_alert() / _show() / close_alerts()
      (src/core/app/windows/alert_dialog.py:69-206)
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
    BACKDROP_DISCONNECT_GUARD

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
    alertState,       \* "Idle" | "Queued" | "Shown" | "Dropped" | "Closed"
    alertCapturedGen, \* 0..1

    \* --- Backdrop (src/core/bar/backdrop.py) ---
    bdPhase,          \* "Detached" | "AttachedW1" | "AttachedW2" | "Destroyed"
    bdOldConn,        \* BOOLEAN: W1 visibleChanged/afterAnimating still connected
    bdWinAlive,       \* BOOLEAN: self._backdrop_window still open
    bdOpShown,        \* BOOLEAN: active W2 backdrop opacity > 0
    bdOldHidden,      \* BOOLEAN: W1 emitted visibleChanged(False) after reattach
    bdLeaked          \* BOOLEAN: Backdrop destroyed with _backdrop_window still open

hkVars == <<hkState, hkStopReq, hkQueueReady, hkTidLive, hkTidRecycled,
            hkRegistered, hkOwnerOk, hkQuitPending, hkMainPhase, hkMainSawTid, hkBadQuit>>
evVars == <<evState, evStopReq, evTidLive, evHooked, evQuitPending>>
compVars == <<compState, backdropAlive, graphicsAlive, compositorAlive, dqAlive, compOrderViolated>>
barVars == <<barState, appBarReg, appBarReserved>>
alertVars == <<alertGen, alertState, alertCapturedGen>>
bdVars == <<bdPhase, bdOldConn, bdWinAlive, bdOpShown, bdOldHidden, bdLeaked>>

vars == <<
    hkState, hkStopReq, hkQueueReady, hkTidLive, hkTidRecycled,
    hkRegistered, hkOwnerOk, hkQuitPending, hkMainPhase, hkMainSawTid, hkBadQuit,
    evState, evStopReq, evTidLive, evHooked, evQuitPending,
    compState, backdropAlive, graphicsAlive, compositorAlive, dqAlive, compOrderViolated,
    barState, appBarReg, appBarReserved,
    alertGen, alertState, alertCapturedGen,
    bdPhase, bdOldConn, bdWinAlive, bdOpShown, bdOldHidden, bdLeaked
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
    /\ alertGen = 0
    /\ alertState = "Idle"
    /\ alertCapturedGen = 0
    /\ bdPhase = "Detached"
    /\ bdOldConn = FALSE
    /\ bdWinAlive = FALSE
    /\ bdOpShown = FALSE
    /\ bdOldHidden = FALSE
    /\ bdLeaked = FALSE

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
    /\ alertGen \in 0..1
    /\ alertState \in {"Idle", "Queued", "Shown", "Dropped", "Closed"}
    /\ alertCapturedGen \in 0..1
    /\ bdPhase \in {"Detached", "AttachedW1", "AttachedW2", "Destroyed"}
    /\ bdOldConn \in BOOLEAN
    /\ bdWinAlive \in BOOLEAN
    /\ bdOpShown \in BOOLEAN
    /\ bdOldHidden \in BOOLEAN
    /\ bdLeaked \in BOOLEAN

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
    /\ UNCHANGED <<hkVars, evVars, compVars, appBarReg, appBarReserved, alertVars, bdVars>>

BarClose ==
    /\ barState \in {"Active", "Hidden"}
    /\ barState' = "Closed"
    /\ IF APPBAR_CLEANUP_GUARD
       THEN /\ appBarReg' = FALSE
            /\ appBarReserved' = FALSE
       ELSE UNCHANGED <<appBarReg, appBarReserved>>
    /\ UNCHANGED <<hkVars, evVars, compVars, alertVars, bdVars>>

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

AlertCloseAll ==
    /\ alertGen = 0
    /\ alertGen' = 1
    /\ alertState' = IF alertState = "Shown" THEN "Closed" ELSE alertState
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertCapturedGen, bdVars>>

(* -------------------------------------------------------------------------
   6. Backdrop Popup Signal Lifecycle (src/core/bar/backdrop.py:25-73, 1710116b)
   ------------------------------------------------------------------------- *)

BdAttachW1 ==
    /\ bdPhase = "Detached"
    /\ bdPhase' = "AttachedW1"
    /\ bdWinAlive' = TRUE
    /\ bdOpShown' = TRUE
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertVars, bdOldConn, bdOldHidden, bdLeaked>>

BdAttachW2 ==
    /\ bdPhase = "AttachedW1"
    /\ bdPhase' = "AttachedW2"
    /\ bdWinAlive' = TRUE
    /\ bdOpShown' = TRUE
    /\ bdOldConn' = ~BACKDROP_DISCONNECT_GUARD
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertVars, bdOldHidden, bdLeaked>>

BdOldWindowHide ==
    \* Old popup window W1 emits visibleChanged(False) after Backdrop reattached to W2
    /\ bdPhase = "AttachedW2"
    /\ ~bdOldHidden
    /\ bdOldHidden' = TRUE
    /\ IF bdOldConn /\ bdWinAlive /\ bdOpShown
       THEN bdOpShown' = FALSE
       ELSE UNCHANGED bdOpShown
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertVars, bdPhase, bdOldConn, bdWinAlive, bdLeaked>>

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
    /\ UNCHANGED <<hkVars, evVars, compVars, barVars, alertVars, bdOldHidden>>

AllTerminal ==
    /\ hkState = "Exited"
    /\ hkMainPhase = "Idle"
    /\ evState = "Exited"
    /\ compState = "ShutDown"
    /\ barState = "Closed"
    /\ alertGen = 1
    /\ alertState \in {"Idle", "Dropped", "Closed"}
    /\ bdPhase = "Destroyed"

DoneStutter ==
    /\ AllTerminal
    /\ UNCHANGED vars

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
    \/ BarClose
    \/ AlertQueue
    \/ AlertShow
    \/ AlertCloseAll
    \/ BdAttachW1
    \/ BdAttachW2
    \/ BdOldWindowHide
    \/ BdDestroy
    \/ DoneStutter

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

NoBackdropCrossWindowClobber ==
    (bdPhase = "AttachedW2" /\ bdWinAlive) => bdOpShown

NoBackdropLeakOnDestroy ==
    ~bdLeaked

(* -------------------------------------------------------------------------
   Temporal Liveness Property
   ------------------------------------------------------------------------- *)

EventualCleanShutdown ==
    <>AllTerminal

=============================================================================
