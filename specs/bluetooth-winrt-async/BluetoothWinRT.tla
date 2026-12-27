-------------------------- MODULE BluetoothWinRT --------------------------
(*
  Formal specification of YASB Bluetooth WinRT async subsystem.

  REFINEMENT MAPPING
  Variables -> Source / State:
    - stopping / shutDown   -> BluetoothManager._stopping & _run() finally cleanup
                               (src/core/services/bluetooth/bluetooth_managers.py:72,140-169)
    - adapterGen            -> BluetoothManager._adapter_gen
                               (src/core/services/bluetooth/bluetooth_managers.py:97,233,381)
    - radioGen              -> BluetoothManager._radio_gen
                               (src/core/services/bluetooth/bluetooth_managers.py:98,427,594,656)
    - actualRadioOn/radioOn -> physical WinRT RadioState vs BluetoothManager._radio_on
                               (src/core/services/bluetooth/bluetooth_managers.py:92,450,492,658)
    - enumOp/AdapterGen/RadioGen/ObservedRadio -> _refresh_async() / _scan_async() in-flight state
                               (src/core/services/bluetooth/bluetooth_managers.py:412-621)
    - radioOpPc/Target      -> _set_radio_async() (bluetooth_managers.py:623-668)
    - refreshPending        -> _refresh_pending (bluetooth_managers.py:80,443,663)
    - devConnected/Battery  -> DeviceInfo.connected / battery (bluetooth_managers.py:345-363)
    - batPc / batGen        -> _read_battery() executor call & captured _adapter_gen
                               (bluetooth_managers.py:354-363)
    - watcherState          -> DeviceWatcher lifecycle in open_adapter_watch / close_adapter_watch
                               (src/core/services/bluetooth/bluetooth_api.py:194-281)
    - watcherTokens         -> len(state["tokens"]) registered handler tokens (0..2 abstracting 0..4)
                               (src/core/services/bluetooth/bluetooth_api.py:203,240-244,264-272)
    - watcherReady/Closed   -> state["ready"] / state["closed"] callback fence
                               (src/core/services/bluetooth/bluetooth_api.py:203,212-235,253-254)
    - watcherCbState        -> outcome of WinRT threadpool callback delivery
                               (src/core/services/bluetooth/bluetooth_api.py:211-235)
    - connRunning/Cancel/Gen -> _connect_running / _connect_cancel / _connect_gen
                               (bluetooth_managers.py:84-87,104,670-795; bluetooth_audio.py:165-198)
  Actions -> Source:
    - WatcherOpenStart / WatcherOpenFailPartial / WatcherOpenComplete
      -> open_adapter_watch() (src/core/services/bluetooth/bluetooth_api.py:194-248)
    - WatcherBeginClose / WatcherLateCallback
      -> close_adapter_watch() & on_added/on_removed/on_updated (bluetooth_api.py:211-281)
    - StartRefreshOrScan / CompleteEnum -> _refresh_async() / _scan_async() (bluetooth_managers.py:412-621)
    - StartSetRadio / CompleteSetRadio  -> _set_radio_async() (bluetooth_managers.py:623-668)
    - AdapterReset -> _reset_backend() (bluetooth_managers.py:379-389)
    - ConnectStart / ConnectFireKs / ConnectAbortOnCancel
      -> _connect_async() + set_audio_connection() (bluetooth_managers.py:670-795; bluetooth_audio.py:165-198)
    - BatteryReadStart / BatteryReadComplete -> _read_battery() (bluetooth_managers.py:354-363)
    - BeginShutdown / FinishShutdown -> shutdown() & _run() finally (bluetooth_managers.py:140-169,231-249)
  Boundary Assumptions:
    - WinRT threadpool DeviceWatcher callbacks may arrive concurrently after close_adapter_watch() begins.
    - asyncio event loop tasks run cooperatively on the BluetoothManager thread; executor calls
      (read_battery, set_audio_connection) run concurrently off-loop.
    - External Radio/DeviceWatcher/KS driver state transitions are abstracted to booleans and bounded generations (MaxGen=2).
  Regression Tests:
    - tests/services/test_bluetooth.py
    - tests/services/test_bluetooth_manager_w2_fixes.py (BT-01 .. BT-06)
*)
EXTENDS Naturals, AsyncAwait

CONSTANTS
    MaxGen,
    GUARD_WATCHER_SAFE_CLOSE,
    GUARD_BATTERY_CHECK_CONNECTED,
    GUARD_RADIO_GEN_FENCE,
    GUARD_CONNECT_CANCEL

VARIABLES
    (* Lifecycle *)
    stopping,
    shutDown,
    adapterGen,
    radioGen,

    (* Radio & enumeration *)
    actualRadioOn,
    radioOn,
    enumOp,              \* "None" | "Refresh" | "Scan"
    enumAdapterGen,
    enumRadioGen,
    enumObservedRadio,
    radioOpPc,           \* "Idle" | "InFlight"
    radioOpTarget,
    refreshPending,
    staleRadioOverwrite,

    (* Device & battery read *)
    devConnected,
    devBattery,          \* "None" | "Level"
    batPc,               \* "Idle" | "Reading"
    batGen,

    (* DeviceWatcher (open_adapter_watch / close_adapter_watch) *)
    watcherState,        \* "Absent" | "Opening" | "Active" | "Closed"
    watcherTokens,       \* 0..2 (models partial registration of 4 handlers)
    watcherReady,
    watcherClosed,
    watcherCbState,      \* "Idle" | "WhileActive" | "AfterClose"

    (* Connect & cancel *)
    connRunning,
    connCancel,
    connGen,
    ksSentAfterCancel

vars == <<
    stopping, shutDown, adapterGen, radioGen,
    actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
    enumObservedRadio, radioOpPc, radioOpTarget, refreshPending,
    staleRadioOverwrite,
    devConnected, devBattery, batPc, batGen,
    watcherState, watcherTokens, watcherReady, watcherClosed,
    watcherCbState,
    connRunning, connCancel, connGen, ksSentAfterCancel
>>

TypeOK ==
    /\ stopping \in BOOLEAN
    /\ shutDown \in BOOLEAN
    /\ adapterGen \in 0..MaxGen
    /\ radioGen \in 0..MaxGen
    /\ actualRadioOn \in BOOLEAN
    /\ radioOn \in BOOLEAN
    /\ enumOp \in {"None", "Refresh", "Scan"}
    /\ enumAdapterGen \in 0..MaxGen
    /\ enumRadioGen \in 0..MaxGen
    /\ enumObservedRadio \in BOOLEAN
    /\ radioOpPc \in {"Idle", "InFlight"}
    /\ radioOpTarget \in BOOLEAN
    /\ refreshPending \in BOOLEAN
    /\ staleRadioOverwrite \in BOOLEAN
    /\ devConnected \in BOOLEAN
    /\ devBattery \in {"None", "Level"}
    /\ batPc \in {"Idle", "Reading"}
    /\ batGen \in 0..MaxGen
    /\ watcherState \in {"Absent", "Opening", "Active", "Closed"}
    /\ watcherTokens \in 0..2
    /\ watcherReady \in BOOLEAN
    /\ watcherClosed \in BOOLEAN
    /\ watcherCbState \in {"Idle", "WhileActive", "AfterClose"}
    /\ connRunning \in BOOLEAN
    /\ connCancel \in BOOLEAN
    /\ connGen \in 0..MaxGen
    /\ ksSentAfterCancel \in BOOLEAN

Init ==
    /\ stopping = FALSE
    /\ shutDown = FALSE
    /\ adapterGen = 0
    /\ radioGen = 0
    /\ actualRadioOn = TRUE
    /\ radioOn = TRUE
    /\ enumOp = "None"
    /\ enumAdapterGen = 0
    /\ enumRadioGen = 0
    /\ enumObservedRadio = TRUE
    /\ radioOpPc = "Idle"
    /\ radioOpTarget = FALSE
    /\ refreshPending = FALSE
    /\ staleRadioOverwrite = FALSE
    /\ devConnected = FALSE
    /\ devBattery = "None"
    /\ batPc = "Idle"
    /\ batGen = 0
    /\ watcherState = "Absent"
    /\ watcherTokens = 0
    /\ watcherReady = FALSE
    /\ watcherClosed = FALSE
    /\ watcherCbState = "Idle"
    /\ connRunning = FALSE
    /\ connCancel = FALSE
    /\ connGen = 0
    /\ ksSentAfterCancel = FALSE

(* -------------------------------------------------------------------------
   1. DeviceWatcher actions (open_adapter_watch / close_adapter_watch)
   ------------------------------------------------------------------------- *)

WatcherOpenStart ==
    /\ ~stopping
    /\ watcherState = "Absent"
    /\ watcherState' = "Opening"
    /\ watcherTokens' = 1   \* first handler registered
    /\ watcherClosed' = FALSE
    /\ watcherReady' = FALSE
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
        enumObservedRadio, radioOpPc, radioOpTarget, refreshPending,
        staleRadioOverwrite, devConnected, devBattery, batPc, batGen,
        watcherCbState,
        connRunning, connCancel, connGen, ksSentAfterCancel>>

WatcherOpenFailPartial ==
    /\ ~stopping
    /\ watcherState = "Opening"
    /\ watcherTokens = 1
    /\ watcherState' = "Closed"
    /\ IF GUARD_WATCHER_SAFE_CLOSE
       THEN /\ watcherTokens' = 0
            /\ watcherClosed' = TRUE
            /\ watcherReady' = FALSE
       ELSE /\ watcherTokens' = 1
            /\ watcherClosed' = watcherClosed
            /\ watcherReady' = watcherReady
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
        enumObservedRadio, radioOpPc, radioOpTarget, refreshPending,
        staleRadioOverwrite, devConnected, devBattery, batPc, batGen,
        watcherCbState,
        connRunning, connCancel, connGen, ksSentAfterCancel>>

WatcherOpenComplete ==
    /\ ~stopping
    /\ watcherState = "Opening"
    /\ watcherTokens = 1
    /\ watcherTokens' = 2
    /\ watcherState' = "Active"
    /\ watcherReady' = TRUE
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
        enumObservedRadio, radioOpPc, radioOpTarget, refreshPending,
        staleRadioOverwrite, devConnected, devBattery, batPc, batGen,
        watcherClosed, watcherCbState,
        connRunning, connCancel, connGen, ksSentAfterCancel>>

WatcherBeginClose ==
    /\ watcherState = "Active"
    /\ watcherState' = "Closed"
    /\ IF GUARD_WATCHER_SAFE_CLOSE
       THEN /\ watcherClosed' = TRUE
            /\ watcherReady' = FALSE
       ELSE /\ watcherClosed' = FALSE
            /\ watcherReady' = watcherReady  \* cleared only in finally after stop()
    /\ watcherTokens' = 0
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
        enumObservedRadio, radioOpPc, radioOpTarget, refreshPending,
        staleRadioOverwrite, devConnected, devBattery, batPc, batGen,
        watcherCbState,
        connRunning, connCancel, connGen, ksSentAfterCancel>>

(* WinRT threadpool callback while Active vs racing after close_adapter_watch begins *)
WatcherActiveCallback ==
    /\ watcherState = "Active"
    /\ ~watcherClosed
    /\ watcherReady
    /\ watcherCbState' = "WhileActive"
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
        enumObservedRadio, radioOpPc, radioOpTarget, refreshPending,
        staleRadioOverwrite, devConnected, devBattery, batPc, batGen,
        watcherState, watcherTokens, watcherReady, watcherClosed,
        connRunning, connCancel, connGen, ksSentAfterCancel>>

WatcherLateCallback ==
    /\ watcherState = "Closed"
    /\ watcherTokens = 0
    /\ IF ~watcherClosed /\ watcherReady
       THEN watcherCbState' = "AfterClose"
       ELSE UNCHANGED watcherCbState
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
        enumObservedRadio, radioOpPc, radioOpTarget, refreshPending,
        staleRadioOverwrite, devConnected, devBattery, batPc, batGen,
        watcherState, watcherTokens, watcherReady, watcherClosed,
        connRunning, connCancel, connGen, ksSentAfterCancel>>

(* -------------------------------------------------------------------------
   2. Radio power & enumeration (refresh / scan) with radioGen fencing
   ------------------------------------------------------------------------- *)

StartRefreshOrScan(op) ==
    /\ ~stopping
    /\ enumOp = "None"
    /\ ~connRunning
    /\ enumOp' = op
    /\ enumAdapterGen' = adapterGen
    /\ enumRadioGen' = radioGen
    /\ enumObservedRadio' = actualRadioOn
    /\ refreshPending' = FALSE
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, radioOpPc, radioOpTarget,
        staleRadioOverwrite, devConnected, devBattery, batPc, batGen,
        watcherState, watcherTokens, watcherReady, watcherClosed,
        watcherCbState,
        connRunning, connCancel, connGen, ksSentAfterCancel>>

StartSetRadio(target) ==
    /\ ~stopping
    /\ radioOpPc = "Idle"
    /\ ~connRunning
    /\ target /= actualRadioOn
    /\ radioGen < MaxGen
    /\ radioOpPc' = "InFlight"
    /\ radioOpTarget' = target
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
        enumObservedRadio, refreshPending, staleRadioOverwrite,
        devConnected, devBattery, batPc, batGen,
        watcherState, watcherTokens, watcherReady, watcherClosed,
        watcherCbState,
        connRunning, connCancel, connGen, ksSentAfterCancel>>

CompleteSetRadio ==
    /\ radioOpPc = "InFlight"
    /\ ~stopping
    /\ radioOpPc' = "Idle"
    /\ actualRadioOn' = radioOpTarget
    /\ IF GUARD_RADIO_GEN_FENCE
       THEN /\ radioGen' = radioGen + 1
            /\ radioOn' = IF ~radioOpTarget THEN FALSE ELSE radioOn
            /\ devConnected' = IF ~radioOpTarget THEN FALSE ELSE devConnected
            /\ devBattery' = IF ~radioOpTarget THEN "None" ELSE devBattery
       ELSE /\ radioGen' = radioGen
            /\ radioOn' = radioOn
            /\ devConnected' = devConnected
            /\ devBattery' = devBattery
    /\ refreshPending' = TRUE
    /\ UNCHANGED <<stopping, shutDown, adapterGen,
        enumOp, enumAdapterGen, enumRadioGen, enumObservedRadio,
        radioOpTarget, staleRadioOverwrite, batPc, batGen,
        watcherState, watcherTokens, watcherReady, watcherClosed,
        watcherCbState,
        connRunning, connCancel, connGen, ksSentAfterCancel>>

CompleteEnum ==
    /\ enumOp /= "None"
    /\ ~stopping
    /\ enumOp' = "None"
    /\ IF enumAdapterGen /= adapterGen
       THEN /\ UNCHANGED <<radioOn, refreshPending, staleRadioOverwrite>>
       ELSE IF GUARD_RADIO_GEN_FENCE /\ enumRadioGen /= radioGen
       THEN /\ refreshPending' = TRUE
            /\ UNCHANGED <<radioOn, staleRadioOverwrite>>
       ELSE /\ radioOn' = enumObservedRadio
            /\ staleRadioOverwrite' =
                (staleRadioOverwrite \/ (enumObservedRadio /\ ~actualRadioOn))
            /\ UNCHANGED refreshPending
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, enumAdapterGen, enumRadioGen, enumObservedRadio,
        radioOpPc, radioOpTarget, devConnected, devBattery, batPc, batGen,
        watcherState, watcherTokens, watcherReady, watcherClosed,
        watcherCbState,
        connRunning, connCancel, connGen, ksSentAfterCancel>>

(* -------------------------------------------------------------------------
   3. Adapter reset (bumping adapterGen and setting connect_cancel)
   ------------------------------------------------------------------------- *)

AdapterReset ==
    /\ ~stopping
    /\ adapterGen < MaxGen
    /\ adapterGen' = adapterGen + 1
    /\ connCancel' = TRUE
    /\ radioOn' = FALSE
    /\ devConnected' = FALSE
    /\ devBattery' = "None"
    /\ refreshPending' = TRUE
    /\ UNCHANGED <<stopping, shutDown, radioGen, actualRadioOn,
        enumOp, enumAdapterGen, enumRadioGen, enumObservedRadio,
        radioOpPc, radioOpTarget, staleRadioOverwrite, batPc, batGen,
        watcherState, watcherTokens, watcherReady, watcherClosed,
        watcherCbState,
        connRunning, connGen, ksSentAfterCancel>>

(* -------------------------------------------------------------------------
   4. Device connection & KS oneshot cancel guard (BT-03)
   ------------------------------------------------------------------------- *)

ConnectStart ==
    /\ ~stopping
    /\ ~connRunning
    /\ radioOpPc = "Idle"
    /\ actualRadioOn
    /\ connRunning' = TRUE
    /\ connCancel' = FALSE
    /\ connGen' = adapterGen
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
        enumObservedRadio, radioOpPc, radioOpTarget, refreshPending,
        staleRadioOverwrite, devConnected, devBattery, batPc, batGen,
        watcherState, watcherTokens, watcherReady, watcherClosed,
        watcherCbState, ksSentAfterCancel>>

ConnectFireKs ==
    /\ connRunning
    /\ ~stopping
    /\ IF GUARD_CONNECT_CANCEL
       THEN /\ ~connCancel
            /\ connRunning' = FALSE
            /\ devConnected' = (connGen = adapterGen)
            /\ devBattery' = devBattery
            /\ ksSentAfterCancel' = ksSentAfterCancel
       ELSE /\ connRunning' = FALSE
            /\ devConnected' = (connGen = adapterGen)
            /\ devBattery' = devBattery
            /\ ksSentAfterCancel' = (ksSentAfterCancel \/ connCancel)
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
        enumObservedRadio, radioOpPc, radioOpTarget, refreshPending,
        staleRadioOverwrite, batPc, batGen,
        watcherState, watcherTokens, watcherReady, watcherClosed,
        watcherCbState, connCancel, connGen>>

ConnectAbortOnCancel ==
    /\ connRunning
    /\ (connCancel \/ stopping)
    /\ connRunning' = FALSE
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
        enumObservedRadio, radioOpPc, radioOpTarget, refreshPending,
        staleRadioOverwrite, devConnected, devBattery, batPc, batGen,
        watcherState, watcherTokens, watcherReady, watcherClosed,
        watcherCbState, connCancel, connGen,
        ksSentAfterCancel>>

(* -------------------------------------------------------------------------
   5. Device battery async read (BT-WINRT-002)
   ------------------------------------------------------------------------- *)

DeviceToggleConnected ==
    /\ ~stopping
    /\ ~connRunning
    /\ actualRadioOn
    /\ IF ~devConnected
       THEN /\ devConnected' = TRUE
            /\ devBattery' = devBattery
       ELSE /\ devConnected' = FALSE
            /\ devBattery' = "None"
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
        enumObservedRadio, radioOpPc, radioOpTarget, refreshPending,
        staleRadioOverwrite, batPc, batGen,
        watcherState, watcherTokens, watcherReady, watcherClosed,
        watcherCbState,
        connRunning, connCancel, connGen, ksSentAfterCancel>>

BatteryReadStart ==
    /\ ~stopping
    /\ devConnected
    /\ batPc = "Idle"
    /\ batPc' = "Reading"
    /\ batGen' = adapterGen
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
        enumObservedRadio, radioOpPc, radioOpTarget, refreshPending,
        staleRadioOverwrite, devConnected, devBattery,
        watcherState, watcherTokens, watcherReady, watcherClosed,
        watcherCbState,
        connRunning, connCancel, connGen, ksSentAfterCancel>>

BatteryReadComplete ==
    /\ batPc = "Reading"
    /\ batPc' = "Idle"
    /\ IF ~GUARD_BATTERY_CHECK_CONNECTED
       THEN devBattery' = "Level"
       ELSE IF ~stopping /\ devConnected /\ batGen = adapterGen
            THEN devBattery' = "Level"
            ELSE devBattery' = devBattery
    /\ UNCHANGED <<stopping, shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
        enumObservedRadio, radioOpPc, radioOpTarget, refreshPending,
        staleRadioOverwrite, devConnected, batGen,
        watcherState, watcherTokens, watcherReady, watcherClosed,
        watcherCbState,
        connRunning, connCancel, connGen, ksSentAfterCancel>>

(* -------------------------------------------------------------------------
   6. Shutdown & terminal stutter
   ------------------------------------------------------------------------- *)

BeginShutdown ==
    /\ ~stopping
    /\ stopping' = TRUE
    /\ connCancel' = TRUE
    /\ watcherClosed' = IF GUARD_WATCHER_SAFE_CLOSE THEN TRUE ELSE watcherClosed
    /\ watcherReady' = IF GUARD_WATCHER_SAFE_CLOSE THEN FALSE ELSE watcherReady
    /\ watcherState' = IF watcherState \in {"Opening", "Active"} THEN "Closed" ELSE watcherState
    /\ watcherTokens' = IF watcherState \in {"Opening", "Active"} THEN 0 ELSE watcherTokens
    /\ enumOp' = "None"
    /\ radioOpPc' = "Idle"
    /\ refreshPending' = FALSE
    /\ UNCHANGED <<shutDown, adapterGen, radioGen,
        actualRadioOn, radioOn, enumAdapterGen, enumRadioGen,
        enumObservedRadio, radioOpTarget, staleRadioOverwrite,
        devConnected, devBattery, batPc, batGen,
        watcherCbState,
        connRunning, connGen, ksSentAfterCancel>>

FinishShutdown ==
    /\ stopping
    /\ ~shutDown
    /\ ~connRunning
    /\ batPc = "Idle"
    /\ enumOp = "None"
    /\ watcherState \in {"Absent", "Closed"}
    /\ shutDown' = TRUE
    /\ UNCHANGED <<stopping, adapterGen, radioGen,
        actualRadioOn, radioOn, enumOp, enumAdapterGen, enumRadioGen,
        enumObservedRadio, radioOpPc, radioOpTarget, refreshPending,
        staleRadioOverwrite, devConnected, devBattery, batPc, batGen,
        watcherState, watcherTokens, watcherReady, watcherClosed,
        watcherCbState,
        connRunning, connCancel, connGen, ksSentAfterCancel>>

DoneStutter ==
    /\ shutDown
    /\ UNCHANGED vars

Next ==
    \/ WatcherOpenStart
    \/ WatcherOpenFailPartial
    \/ WatcherOpenComplete
    \/ WatcherBeginClose
    \/ WatcherActiveCallback
    \/ WatcherLateCallback
    \/ StartRefreshOrScan("Refresh")
    \/ StartRefreshOrScan("Scan")
    \/ StartSetRadio(FALSE)
    \/ StartSetRadio(TRUE)
    \/ CompleteSetRadio
    \/ CompleteEnum
    \/ AdapterReset
    \/ ConnectStart
    \/ ConnectFireKs
    \/ ConnectAbortOnCancel
    \/ DeviceToggleConnected
    \/ BatteryReadStart
    \/ BatteryReadComplete
    \/ BeginShutdown
    \/ FinishShutdown
    \/ DoneStutter

Spec ==
    Init
    /\ [][Next]_vars
    /\ WF_vars(ConnectAbortOnCancel)
    /\ WF_vars(BatteryReadComplete)
    /\ WF_vars(FinishShutdown)

(* -------------------------------------------------------------------------
   Invariants & Liveness
   ------------------------------------------------------------------------- *)

NoWatcherLeakOrPostCloseInv ==
    /\ (watcherState = "Closed") => (watcherTokens = 0 /\ ~watcherReady)
    /\ watcherCbState /= "AfterClose"

DisconnectedHasNoBatteryInv ==
    (~devConnected) => (devBattery = "None")

NoStaleRadioOverwriteInv ==
    ~staleRadioOverwrite

NoKsAfterCancelInv ==
    ~ksSentAfterCancel

RadioConnectMutexInv ==
    ~(radioOpPc = "InFlight" /\ connRunning)

ShutdownDrainsLiveness ==
    stopping ~> (shutDown /\ ~connRunning /\ enumOp = "None"
        /\ watcherState \in {"Absent", "Closed"} /\ batPc = "Idle")

=============================================================================
