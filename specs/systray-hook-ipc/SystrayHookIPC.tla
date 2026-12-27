-------------------------- MODULE SystrayHookIPC --------------------------
(*
  Formal TLA+ model of YASB Systray Hook cross-process lifecycle:
    - src/core/services/systray/hook/trayhook.cpp
    - src/core/services/systray/systray_hook.py

  Models 4 concurrent actors:
    1. Host Python SystrayHook (bounded restarts/reattaches)
    2. Explorer UI thread (ManualSubclassProc: WM_COPYDATA, WM_YASB_UNHOOK
       split into token-claim vs SetEvent, WM_YASB_REATTACH, WM_NCDESTROY)
    3. DLL InitThread (pipe connect, subclass, reattach, failure unload)
    4. DLL WatchdogThread (mutex wait, detaching flag, tokenized unhook,
       pipe close, ActiveCallGuard drain, FreeLibraryAndExitThread)

  Three parameterized guards correspond to SYSTRAY-001..SYSTRAY-003:
    - GuardUnhookTokenCAS      : SYSTRAY-001 (atomic g_ActiveUnhookToken CAS)
    - GuardPipeDetachingUnderCS: SYSTRAY-002 (check g_Detaching under g_PipeCS)
    - GuardInitDrainActiveCalls: SYSTRAY-003 (drain g_ActiveCalls in InitThread)

  REFINEMENT MAPPING (verified against current workspace source & regression tests)

  1. State variables -> source locations:
     - hostState, hostRestarts -> src/core/services/systray/systray_hook.py:153-161,188-223,290-320 (SystrayHook._running/_worker_active retry loop)
     - mutexAlive              -> src/core/services/systray/systray_hook.py:164-168,239-240 & trayhook.cpp:414 (Global\YASBTrayHookAlive)
     - dllLoaded               -> src/core/services/systray/hook/trayhook.cpp:521-526,614,492 (self LoadLibraryW / FreeLibraryAndExitThread)
     - subclassed              -> src/core/services/systray/hook/trayhook.cpp:342-343,372-373,574-580 (GWLP_WNDPROC == ManualSubclassProc)
     - gDetaching              -> src/core/services/systray/hook/trayhook.cpp:10 (volatile LONG g_Detaching)
     - gOldWndProcSet          -> src/core/services/systray/hook/trayhook.cpp:6 (WNDPROC g_OldWndProc != NULL)
     - pipeOpen, pipeCS        -> src/core/services/systray/hook/trayhook.cpp:7,9 (g_hPipe, CRITICAL_SECTION g_PipeCS)
     - unhookSeq               -> src/core/services/systray/hook/trayhook.cpp:15 (static volatile LONG g_UnhookSeq)
     - activeUnhookToken       -> src/core/services/systray/hook/trayhook.cpp:16 (static volatile LONG g_ActiveUnhookToken)
     - unhookQ, uiUnhookClaimed -> src/core/services/systray/hook/trayhook.cpp:454,339-341 (Explorer posted WM_YASB_UNHOOK queue & CAS claim)
     - unhookDoneEvent         -> src/core/services/systray/hook/trayhook.cpp:11,347-349,452-468 (g_hUnhookDoneEvent)
     - reattachPending         -> src/core/services/systray/systray_hook.py:276-288 & trayhook.cpp:17,355-367 (WM_YASB_REATTACH)
     - ncDestroyDone           -> src/core/services/systray/hook/trayhook.cpp:371-390 (WM_NCDESTROY teardown)
     - activeCalls             -> src/core/services/systray/hook/trayhook.cpp:12,35-38,331 (g_ActiveCalls via ActiveCallGuard)
     - uiInCopyData            -> src/core/services/systray/hook/trayhook.cpp:393-398,88-95 (WM_COPYDATA -> ConnectToPipe)
     - uiInNcDestroy           -> src/core/services/systray/hook/trayhook.cpp:371-390 (CallWindowProc before clearing g_OldWndProc)
     - initPc, reattachMode    -> src/core/services/systray/hook/trayhook.cpp:515-651 (InitThread pc & lpParam!=NULL)
     - wdPc, wdToken, wdSafeToUnload -> src/core/services/systray/hook/trayhook.cpp:413-513 (WatchdogThread pc, token, safeToUnload)
     - uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted -> invariant witnesses over FreeLibraryAndExitThread/unhook/pipe/drain

  2. Actions -> source line ranges & atomicity justification:
     - InitConnectSuccess/Fail -> src/core/services/systray/hook/trayhook.cpp:538-562 (pipe connect loop under g_PipeCS)
     - InitSubclass            -> src/core/services/systray/hook/trayhook.cpp:564-590 (publish g_OldWndProc before SetWindowLongPtrW)
     - InitSpawnWatchdog       -> src/core/services/systray/hook/trayhook.cpp:620-635 (CreateThread WatchdogThread)
     - InitFailResolve         -> src/core/services/systray/hook/trayhook.cpp:592-618 (close pipe, DrainActiveCallsAndGrace, unload or passthrough)
     - HostStop/ConnectTimeout/Restart -> src/core/services/systray/systray_hook.py:188-241,276-320 (host mutex/pipe/reattach lifecycle)
     - WDHostGone/SetDetaching -> src/core/services/systray/hook/trayhook.cpp:414-436 (WaitForSingleObject mutex, InterlockedExchange g_Detaching)
     - WDFindTrayAndPostUnhook -> src/core/services/systray/hook/trayhook.cpp:443-456 (FindRealSystray, token inc, ResetEvent, PostMessageW)
     - WDUnhookSignaled/Timeout/WaitClaimedDone -> src/core/services/systray/hook/trayhook.cpp:457-474 (WaitForSingleObject + CAS cancel)
     - WDClosePipe             -> src/core/services/systray/hook/trayhook.cpp:477-482 (close g_hPipe under g_PipeCS)
     - WDDrainAndUnload        -> src/core/services/systray/hook/trayhook.cpp:484-511,19-33 (DrainActiveCallsAndGrace + FreeLibraryAndExitThread)
     - UICopyDataCheck/ConnectPipe -> src/core/services/systray/hook/trayhook.cpp:393-398,88-95 (split g_Detaching check vs ConnectToPipe under g_PipeCS)
     - UIDequeueUnhookClaim/FinishUnhook -> src/core/services/systray/hook/trayhook.cpp:339-351 (split CAS claim vs restore/SetEvent)
     - UIDequeueReattach       -> src/core/services/systray/hook/trayhook.cpp:355-367 (WM_YASB_REATTACH spawns InitThread)
     - UINcDestroyEnter/Return -> src/core/services/systray/hook/trayhook.cpp:371-390 (split close/CallWindowProc vs frame exit)
     Win32 Interlocked* and CRITICAL_SECTION g_PipeCS serialize cross-thread steps; split actions expose TOCTOU windows.

  3. External boundary assumptions & paired regression tests:
     - Win32 PostMessageW FIFO delivery after nested SendMessage unwind & token CAS -> tests/services/test_systray_fixes.py (test_trayhook_cpp_formal_verification_guards)
     - Named mutex OS release on host exit/crash & overlapped pipe cancel/drain -> tests/services/test_systray_hook.py (test_shutdown_drains_pending_io_and_closes_handles, test_reconnects_after_client_disconnects)
     - Reattach message wake-up on connect timeout with DLL resident -> tests/services/test_systray_fixes.py (test_run_pipe_session_requests_reattach_on_timeout_then_connects)
     - Shell_TrayWnd lifetime / WM_NCDESTROY race vs InitThread/WatchdogThread drain -> tests/services/test_systray_fixes.py (test_trayhook_cpp_formal_verification_guards)
*)
EXTENDS Naturals, Sequences, Locks

CONSTANTS
    GuardUnhookTokenCAS,
    GuardPipeDetachingUnderCS,
    GuardInitDrainActiveCalls,
    MaxGen,
    MaxRestarts

NoActor == "None"
LockSet == {"PipeCS"}
Actors  == {"UI", "Init", "Watchdog"}

VARIABLES
    (* Host state *)
    hostState,      \* "Starting" | "Connected" | "TimedOut" | "Stopped"
    hostRestarts,   \* 0..MaxRestarts
    mutexAlive,     \* BOOLEAN: Global\YASBTrayHookAlive held by host

    (* DLL lifecycle state *)
    dllLoaded,      \* BOOLEAN
    subclassed,     \* BOOLEAN: GWLP_WNDPROC points to ManualSubclassProc
    gDetaching,     \* BOOLEAN: g_Detaching
    gOldWndProcSet, \* BOOLEAN: g_OldWndProc != NULL
    pipeOpen,       \* BOOLEAN: g_hPipe != INVALID_HANDLE_VALUE
    pipeCS,         \* [LockSet -> Actors \cup {NoActor}]

    (* Unhook token handshake & async window message queue *)
    unhookSeq,          \* 0..MaxGen
    activeUnhookToken,  \* 0..MaxGen
    unhookQ,            \* Seq(0..MaxGen) of posted WM_YASB_UNHOOK tokens
    uiUnhookClaimed,    \* BOOLEAN: UI claimed token, unhook + SetEvent pending
    unhookDoneEvent,    \* BOOLEAN: g_hUnhookDoneEvent signaled
    reattachPending,    \* BOOLEAN: WM_YASB_REATTACH posted
    ncDestroyDone,      \* BOOLEAN: Explorer destroyed Shell_TrayWnd

    (* Active call tracking & thread PCs *)
    activeCalls,    \* 0..2: ManualSubclassProc frames on Explorer UI stack
    uiInCopyData,   \* BOOLEAN: UI passed g_Detaching==0 check before ConnectToPipe
    uiInNcDestroy,  \* BOOLEAN: UI nulled g_OldWndProc before returning from frame
    initPc,         \* "Idle" | "Connecting" | "Subclassing" | "FailedCheckDrain" | "SpawningWD"
    wdPc,           \* "Idle" | "WaitingMutex" | "SettingDetach" | "FindingTray" | "WaitingUnhook" | "WaitClaimed" | "ClosingPipe" | "Draining"
    wdToken,        \* 0..MaxGen: token owned by active WatchdogThread
    wdSafeToUnload, \* BOOLEAN
    reattachMode,   \* BOOLEAN: InitThread launched via WM_YASB_REATTACH

    (* Fault flags captured as safety invariants *)
    uafUnload,
    staleUnhookedLiveSession,
    pipeLeakedOnUnload,
    drainAborted

vars == <<
    hostState, hostRestarts, mutexAlive,
    dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeOpen, pipeCS,
    unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
    activeCalls, uiInCopyData, uiInNcDestroy, initPc, wdPc, wdToken, wdSafeToUnload, reattachMode,
    uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
>>

TypeOK ==
    /\ hostState \in {"Starting", "Connected", "TimedOut", "Stopped"}
    /\ hostRestarts \in 0..MaxRestarts
    /\ mutexAlive \in BOOLEAN
    /\ dllLoaded \in BOOLEAN
    /\ subclassed \in BOOLEAN
    /\ gDetaching \in BOOLEAN
    /\ gOldWndProcSet \in BOOLEAN
    /\ pipeOpen \in BOOLEAN
    /\ MutexTypeOK(pipeCS, LockSet, Actors, NoActor)
    /\ unhookSeq \in 0..MaxGen
    /\ activeUnhookToken \in 0..MaxGen
    /\ Len(unhookQ) <= MaxGen
    /\ uiUnhookClaimed \in BOOLEAN
    /\ unhookDoneEvent \in BOOLEAN
    /\ reattachPending \in BOOLEAN
    /\ ncDestroyDone \in BOOLEAN
    /\ activeCalls \in 0..2
    /\ uiInCopyData \in BOOLEAN
    /\ uiInNcDestroy \in BOOLEAN
    /\ initPc \in {"Idle", "Connecting", "Subclassing", "FailedCheckDrain", "SpawningWD"}
    /\ wdPc \in {"Idle", "WaitingMutex", "SettingDetach", "FindingTray", "WaitingUnhook", "WaitClaimed", "ClosingPipe", "Draining"}
    /\ wdToken \in 0..MaxGen
    /\ wdSafeToUnload \in BOOLEAN
    /\ reattachMode \in BOOLEAN
    /\ uafUnload \in BOOLEAN
    /\ staleUnhookedLiveSession \in BOOLEAN
    /\ pipeLeakedOnUnload \in BOOLEAN
    /\ drainAborted \in BOOLEAN

Init ==
    /\ hostState = "Starting"
    /\ hostRestarts = 0
    /\ mutexAlive = TRUE
    /\ dllLoaded = TRUE
    /\ subclassed = FALSE
    /\ gDetaching = FALSE
    /\ gOldWndProcSet = FALSE
    /\ pipeOpen = FALSE
    /\ pipeCS = MutexInit(LockSet, NoActor)
    /\ unhookSeq = 0
    /\ activeUnhookToken = 0
    /\ unhookQ = <<>>
    /\ uiUnhookClaimed = FALSE
    /\ unhookDoneEvent = FALSE
    /\ reattachPending = FALSE
    /\ ncDestroyDone = FALSE
    /\ activeCalls = 0
    /\ uiInCopyData = FALSE
    /\ uiInNcDestroy = FALSE
    /\ initPc = "Connecting"
    /\ wdPc = "Idle"
    /\ wdToken = 0
    /\ wdSafeToUnload = FALSE
    /\ reattachMode = FALSE
    /\ uafUnload = FALSE
    /\ staleUnhookedLiveSession = FALSE
    /\ pipeLeakedOnUnload = FALSE
    /\ drainAborted = FALSE

(* -------------------------------------------------------------------------
   InitThread actions
   ------------------------------------------------------------------------- *)

InitConnectSuccess ==
    /\ dllLoaded
    /\ initPc = "Connecting"
    /\ hostState \in {"Starting", "TimedOut"}
    /\ MutexCanAcquire(pipeCS, "PipeCS", NoActor)
    /\ ~ncDestroyDone
    /\ pipeOpen' = TRUE
    /\ initPc' = "Subclassing"
    /\ hostState' = "Connected"
    /\ UNCHANGED <<
        hostRestarts, mutexAlive, dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, wdPc, wdToken, wdSafeToUnload, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

InitConnectFail ==
    /\ dllLoaded
    /\ initPc = "Connecting"
    /\ initPc' = "FailedCheckDrain"
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, wdPc, wdToken, wdSafeToUnload, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

InitSubclass ==
    /\ dllLoaded
    /\ initPc = "Subclassing"
    /\ IF gOldWndProcSet
       THEN /\ initPc' = "SpawningWD"
            /\ UNCHANGED <<subclassed, gOldWndProcSet, ncDestroyDone>>
       ELSE IF ~ncDestroyDone
            THEN /\ subclassed' = TRUE
                 /\ gOldWndProcSet' = TRUE
                 /\ initPc' = "SpawningWD"
                 /\ UNCHANGED ncDestroyDone
            ELSE /\ initPc' = "FailedCheckDrain"
                 /\ UNCHANGED <<subclassed, gOldWndProcSet, ncDestroyDone>>
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive, dllLoaded, gDetaching, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending,
        activeCalls, uiInCopyData, uiInNcDestroy, wdPc, wdToken, wdSafeToUnload, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

InitSpawnWatchdog ==
    /\ dllLoaded
    /\ initPc = "SpawningWD"
    /\ wdPc = "Idle"
    /\ initPc' = "Idle"
    /\ wdPc' = "WaitingMutex"
    /\ reattachMode' = FALSE
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, wdToken, wdSafeToUnload,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

InitFailResolve ==
    /\ dllLoaded
    /\ initPc = "FailedCheckDrain"
    /\ MutexCanAcquire(pipeCS, "PipeCS", NoActor)
    /\ pipeOpen' = FALSE
    /\ IF gOldWndProcSet
       THEN (* Remain loaded safely in passive passthrough mode *)
            /\ gDetaching' = TRUE
            /\ initPc' = "Idle"
            /\ reattachMode' = FALSE
            /\ UNCHANGED <<dllLoaded, uafUnload, pipeLeakedOnUnload, drainAborted>>
       ELSE IF GuardInitDrainActiveCalls /\ activeCalls > 0
            THEN (* Patched: DrainActiveCallsAndGrace fails, keep DLL loaded safely *)
                 /\ gDetaching' = TRUE
                 /\ drainAborted' = TRUE
                 /\ initPc' = "Idle"
                 /\ reattachMode' = FALSE
                 /\ UNCHANGED <<dllLoaded, uafUnload, pipeLeakedOnUnload>>
            ELSE (* Unload DLL; if activeCalls > 0 or subclassed, Explorer suffers UAF *)
                 /\ dllLoaded' = FALSE
                 /\ drainAborted' = FALSE
                 /\ initPc' = "Idle"
                 /\ reattachMode' = FALSE
                 /\ uafUnload' = (uafUnload \/ activeCalls > 0 \/ subclassed)
                 /\ pipeLeakedOnUnload' = pipeLeakedOnUnload
                 /\ UNCHANGED gDetaching
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive, subclassed, gOldWndProcSet, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, wdPc, wdToken, wdSafeToUnload,
        staleUnhookedLiveSession
       >>

(* -------------------------------------------------------------------------
   Host SystrayHook actions
   ------------------------------------------------------------------------- *)

HostStop ==
    /\ hostState \in {"Starting", "Connected", "TimedOut"}
    /\ hostState' = "Stopped"
    /\ mutexAlive' = FALSE
    /\ UNCHANGED <<
        hostRestarts, dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, initPc, wdPc, wdToken, wdSafeToUnload, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

HostConnectTimeout ==
    /\ hostState = "Starting"
    /\ hostState' = "TimedOut"
    /\ reattachPending' = (dllLoaded /\ subclassed /\ ~ncDestroyDone)
    /\ UNCHANGED <<
        hostRestarts, mutexAlive, dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, initPc, wdPc, wdToken, wdSafeToUnload, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

HostRestart ==
    /\ hostState \in {"Stopped", "TimedOut"}
    /\ hostRestarts < MaxRestarts
    /\ ~ncDestroyDone
    /\ hostState' = "Starting"
    /\ hostRestarts' = hostRestarts + 1
    /\ mutexAlive' = TRUE
    /\ IF dllLoaded
       THEN /\ reattachPending' = TRUE
            /\ UNCHANGED <<dllLoaded, initPc, wdPc>>
       ELSE /\ dllLoaded' = TRUE
            /\ initPc' = "Connecting"
            /\ wdPc' = "Idle"
            /\ reattachPending' = FALSE
    /\ UNCHANGED <<
        subclassed, gDetaching, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, wdToken, wdSafeToUnload, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

(* -------------------------------------------------------------------------
   WatchdogThread actions
   ------------------------------------------------------------------------- *)

WDHostGone ==
    /\ dllLoaded
    /\ wdPc = "WaitingMutex"
    /\ ~mutexAlive
    /\ wdPc' = "SettingDetach"
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, initPc, wdToken, wdSafeToUnload, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

WDSetDetaching ==
    /\ dllLoaded
    /\ wdPc = "SettingDetach"
    /\ gDetaching' = TRUE
    /\ wdPc' = "FindingTray"
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, subclassed, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, initPc, wdToken, wdSafeToUnload, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

(* FindRealSystray + DebugOutput (when unpatched, DebugOutput reopens pipe while g_Detaching=1) *)
WDFindTrayAndPostUnhook ==
    /\ dllLoaded
    /\ wdPc = "FindingTray"
    /\ IF ~GuardPipeDetachingUnderCS
       THEN pipeOpen' = TRUE
       ELSE UNCHANGED pipeOpen
    /\ IF ~gOldWndProcSet
       THEN /\ wdSafeToUnload' = TRUE
            /\ wdPc' = "ClosingPipe"
            /\ UNCHANGED <<unhookSeq, activeUnhookToken, unhookQ, unhookDoneEvent, wdToken>>
       ELSE IF ~ncDestroyDone /\ unhookSeq < MaxGen /\ Len(unhookQ) < MaxGen
            THEN LET tok == unhookSeq + 1
                 IN /\ unhookSeq' = tok
                    /\ activeUnhookToken' = tok
                    /\ unhookDoneEvent' = FALSE
                    /\ unhookQ' = Append(unhookQ, tok)
                    /\ wdToken' = tok
                    /\ wdSafeToUnload' = FALSE
                    /\ wdPc' = "WaitingUnhook"
            ELSE /\ wdSafeToUnload' = FALSE
                 /\ wdPc' = "ClosingPipe"
                 /\ UNCHANGED <<unhookSeq, activeUnhookToken, unhookQ, unhookDoneEvent, wdToken>>
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeCS,
        uiUnhookClaimed, reattachPending, ncDestroyDone, activeCalls, uiInCopyData, uiInNcDestroy,
        initPc, reattachMode, uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

WDUnhookSignaled ==
    /\ dllLoaded
    /\ wdPc = "WaitingUnhook"
    /\ unhookDoneEvent
    /\ wdSafeToUnload' = ~gOldWndProcSet
    /\ wdPc' = "ClosingPipe"
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, initPc, wdToken, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

WDUnhookTimeout ==
    /\ dllLoaded
    /\ wdPc = "WaitingUnhook"
    /\ ~unhookDoneEvent
    /\ IF GuardUnhookTokenCAS
       THEN IF activeUnhookToken = wdToken
            THEN (* CAS succeeds: stale WM_YASB_UNHOOK neutralized, stay passive passthrough *)
                 /\ activeUnhookToken' = 0
                 /\ wdSafeToUnload' = FALSE
                 /\ wdPc' = "ClosingPipe"
            ELSE (* UI already claimed token; wait for UI to finish unhooking *)
                 /\ wdPc' = "WaitClaimed"
                 /\ UNCHANGED <<activeUnhookToken, wdSafeToUnload>>
       ELSE (* Unpatched: leave posted WM_YASB_UNHOOK armed and abandon it *)
            /\ wdSafeToUnload' = FALSE
            /\ wdPc' = "ClosingPipe"
            /\ UNCHANGED activeUnhookToken
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, initPc, wdToken, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

WDWaitClaimedDone ==
    /\ dllLoaded
    /\ wdPc = "WaitClaimed"
    /\ unhookDoneEvent
    /\ wdSafeToUnload' = ~gOldWndProcSet
    /\ wdPc' = "ClosingPipe"
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, initPc, wdToken, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

WDClosePipe ==
    /\ dllLoaded
    /\ wdPc = "ClosingPipe"
    /\ MutexCanAcquire(pipeCS, "PipeCS", NoActor)
    /\ pipeOpen' = FALSE
    /\ IF wdSafeToUnload
       THEN /\ wdPc' = "Draining"
            /\ UNCHANGED wdToken
       ELSE /\ wdPc' = "Idle"
            /\ wdToken' = 0
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, initPc, wdSafeToUnload, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

WDDrainAndUnload ==
    /\ dllLoaded
    /\ wdPc = "Draining"
    /\ IF activeCalls = 0
       THEN /\ dllLoaded' = FALSE
            /\ wdPc' = "Idle"
            /\ wdToken' = 0
            /\ wdSafeToUnload' = FALSE
            /\ uafUnload' = (uafUnload \/ subclassed)
            /\ pipeLeakedOnUnload' = (pipeLeakedOnUnload \/ pipeOpen)
            /\ UNCHANGED drainAborted
       ELSE (* Timed out draining active calls -> remain loaded safely *)
            /\ wdPc' = "Idle"
            /\ wdToken' = 0
            /\ wdSafeToUnload' = FALSE
            /\ drainAborted' = TRUE
            /\ UNCHANGED <<dllLoaded, uafUnload, pipeLeakedOnUnload>>
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive, subclassed, gDetaching, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, initPc, reattachMode,
        staleUnhookedLiveSession
       >>

(* -------------------------------------------------------------------------
   Explorer UI Thread (ManualSubclassProc) actions
   ------------------------------------------------------------------------- *)

UICopyDataCheck ==
    /\ dllLoaded
    /\ subclassed
    /\ ~ncDestroyDone
    /\ ~gDetaching
    /\ ~uiInCopyData
    /\ activeCalls < 2
    /\ uiInCopyData' = TRUE
    /\ activeCalls' = activeCalls + 1
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        uiInNcDestroy, initPc, wdPc, wdToken, wdSafeToUnload, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

(* ConnectToPipe called after g_Detaching check passed *)
UICopyDataConnectPipe ==
    /\ dllLoaded
    /\ uiInCopyData
    /\ activeCalls > 0
    /\ MutexCanAcquire(pipeCS, "PipeCS", NoActor)
    /\ uiInCopyData' = FALSE
    /\ activeCalls' = activeCalls - 1
    /\ IF GuardPipeDetachingUnderCS
       THEN (* Patched: re-check g_Detaching under g_PipeCS *)
            IF ~gDetaching
            THEN pipeOpen' = TRUE
            ELSE UNCHANGED pipeOpen
       ELSE (* Unpatched: opens pipe even if g_Detaching is now TRUE! *)
            pipeOpen' = TRUE
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        uiInNcDestroy, initPc, wdPc, wdToken, wdSafeToUnload, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

(* Step 1 of WM_YASB_UNHOOK: dequeue and claim token via InterlockedCompareExchange *)
UIDequeueUnhookClaim ==
    /\ dllLoaded
    /\ ~uiUnhookClaimed
    /\ Len(unhookQ) > 0
    /\ LET tok == Head(unhookQ)
       IN /\ unhookQ' = Tail(unhookQ)
          /\ IF GuardUnhookTokenCAS
             THEN IF tok /= 0 /\ activeUnhookToken = tok
                  THEN /\ activeUnhookToken' = 0
                       /\ uiUnhookClaimed' = TRUE
                       /\ UNCHANGED staleUnhookedLiveSession
                  ELSE (* Stale token ignored safely *)
                       UNCHANGED <<activeUnhookToken, uiUnhookClaimed, staleUnhookedLiveSession>>
             ELSE (* Unpatched: blindly accept WM_YASB_UNHOOK regardless of watchdog state *)
                  /\ uiUnhookClaimed' = TRUE
                  /\ UNCHANGED <<activeUnhookToken, staleUnhookedLiveSession>>
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, unhookDoneEvent, reattachPending, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, initPc, wdPc, wdToken, wdSafeToUnload, reattachMode,
        uafUnload, pipeLeakedOnUnload, drainAborted
       >>

(* Step 2 of WM_YASB_UNHOOK: restore old WNDPROC, clear g_OldWndProc, SetEvent *)
UIFinishUnhook ==
    /\ dllLoaded
    /\ uiUnhookClaimed
    /\ uiUnhookClaimed' = FALSE
    /\ IF subclassed /\ gOldWndProcSet
       THEN /\ subclassed' = FALSE
            /\ gOldWndProcSet' = FALSE
            /\ unhookDoneEvent' = TRUE
            /\ staleUnhookedLiveSession' = (staleUnhookedLiveSession \/ (wdPc = "Idle") \/ ~gDetaching)
       ELSE /\ unhookDoneEvent' = TRUE
            /\ UNCHANGED <<subclassed, gOldWndProcSet, staleUnhookedLiveSession>>
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, gDetaching, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, reattachPending, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, initPc, wdPc, wdToken, wdSafeToUnload, reattachMode,
        uafUnload, pipeLeakedOnUnload, drainAborted
       >>

UIDequeueReattach ==
    /\ dllLoaded
    /\ reattachPending
    /\ reattachPending' = FALSE
    /\ IF subclassed /\ gDetaching /\ wdPc = "Idle" /\ initPc = "Idle" /\ ~ncDestroyDone
       THEN /\ gDetaching' = FALSE
            /\ initPc' = "Connecting"
            /\ reattachMode' = TRUE
       ELSE UNCHANGED <<gDetaching, initPc, reattachMode>>
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, subclassed, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, ncDestroyDone,
        activeCalls, uiInCopyData, uiInNcDestroy, wdPc, wdToken, wdSafeToUnload,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

(* WM_NCDESTROY nulls g_OldWndProc BEFORE ActiveCallGuard destructor exits! *)
UINcDestroyEnter ==
    /\ dllLoaded
    /\ subclassed
    /\ ~ncDestroyDone
    /\ ~uiInNcDestroy
    /\ activeCalls < 2
    /\ MutexCanAcquire(pipeCS, "PipeCS", NoActor)
    /\ subclassed' = FALSE
    /\ gOldWndProcSet' = FALSE
    /\ pipeOpen' = FALSE
    /\ ncDestroyDone' = TRUE
    /\ uiInNcDestroy' = TRUE
    /\ activeCalls' = activeCalls + 1
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, gDetaching, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending,
        uiInCopyData, initPc, wdPc, wdToken, wdSafeToUnload, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

UINcDestroyReturn ==
    /\ uiInNcDestroy
    /\ activeCalls > 0
    /\ uiInNcDestroy' = FALSE
    /\ activeCalls' = activeCalls - 1
    /\ UNCHANGED <<
        hostState, hostRestarts, mutexAlive,
        dllLoaded, subclassed, gDetaching, gOldWndProcSet, pipeOpen, pipeCS,
        unhookSeq, activeUnhookToken, unhookQ, uiUnhookClaimed, unhookDoneEvent, reattachPending, ncDestroyDone,
        uiInCopyData, initPc, wdPc, wdToken, wdSafeToUnload, reattachMode,
        uafUnload, staleUnhookedLiveSession, pipeLeakedOnUnload, drainAborted
       >>

(* Bounded terminal stuttering: shutdown complete, Explorer destroyed Shell_TrayWnd,
   or host reached MaxRestarts while stopped with DLL safely parked in passive passthrough. *)
DoneStutter ==
    /\ activeCalls = 0
    /\ ~uiInCopyData
    /\ ~uiInNcDestroy
    /\ ~uiUnhookClaimed
    /\ initPc = "Idle"
    /\ wdPc = "Idle"
    /\ ( \/ (hostState = "Stopped" /\ ~dllLoaded)
         \/ (hostState = "Stopped" /\ hostRestarts = MaxRestarts /\ dllLoaded /\ gDetaching /\ (subclassed \/ drainAborted))
         \/ (ncDestroyDone /\ (~dllLoaded \/ (dllLoaded /\ gDetaching))) )
    /\ UNCHANGED vars

Next ==
    \/ InitConnectSuccess
    \/ InitConnectFail
    \/ InitSubclass
    \/ InitSpawnWatchdog
    \/ InitFailResolve
    \/ HostStop
    \/ HostConnectTimeout
    \/ HostRestart
    \/ WDHostGone
    \/ WDSetDetaching
    \/ WDFindTrayAndPostUnhook
    \/ WDUnhookSignaled
    \/ WDUnhookTimeout
    \/ WDWaitClaimedDone
    \/ WDDrainAndUnload
    \/ WDClosePipe
    \/ UICopyDataCheck
    \/ UICopyDataConnectPipe
    \/ UIDequeueUnhookClaim
    \/ UIFinishUnhook
    \/ UIDequeueReattach
    \/ UINcDestroyEnter
    \/ UINcDestroyReturn
    \/ DoneStutter

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(HostConnectTimeout)
    /\ WF_vars(InitConnectSuccess)
    /\ WF_vars(InitSubclass)
    /\ WF_vars(InitSpawnWatchdog)
    /\ WF_vars(InitFailResolve)
    /\ WF_vars(WDHostGone)
    /\ WF_vars(WDSetDetaching)
    /\ WF_vars(WDFindTrayAndPostUnhook)
    /\ WF_vars(WDUnhookSignaled)
    /\ WF_vars(WDUnhookTimeout)
    /\ WF_vars(WDWaitClaimedDone)
    /\ WF_vars(WDClosePipe)
    /\ WF_vars(WDDrainAndUnload)
    /\ WF_vars(UICopyDataConnectPipe)
    /\ WF_vars(UIFinishUnhook)
    /\ WF_vars(UINcDestroyReturn)

(* -------------------------------------------------------------------------
   Safety Invariants & Temporal Liveness Properties
   ------------------------------------------------------------------------- *)

MutexSafety ==
    \A l \in LockSet : pipeCS[l] \in Actors \cup {NoActor}

NoUAFUnload == ~uafUnload

NoStaleUnhookLiveSession == ~staleUnhookedLiveSession

NoPipeLeakOnUnload == ~pipeLeakedOnUnload

NoPipeOpenWhileDetachingAfterClose ==
    ~(dllLoaded /\ gDetaching /\ wdPc = "Idle" /\ initPc = "Idle" /\ pipeOpen)

NoOrphanedUnhookedDLL ==
    ~(dllLoaded /\ ~subclassed /\ ~drainAborted /\ initPc = "Idle" /\ wdPc = "Idle" /\ ~ncDestroyDone)

HostRecoveryLiveness ==
    []<>((hostState /= "Starting") \/ ncDestroyDone)

WatchdogEventuallyFinishes ==
    [](wdPc \in {"SettingDetach", "FindingTray", "WaitingUnhook", "WaitClaimed", "ClosingPipe", "Draining"} => <> (wdPc = "Idle"))

ActiveCallsEventuallyDrain ==
    [](activeCalls > 0 => <> (activeCalls = 0))

=============================================================================
