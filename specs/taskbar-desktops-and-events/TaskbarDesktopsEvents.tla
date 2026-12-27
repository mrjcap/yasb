----------------------- MODULE TaskbarDesktopsEvents -----------------------
(*
  Formal specification for YASB subsystem: taskbar-desktops-and-events (main @ e01ca820).
  Models five interacting production components:
    1. EventService (src/core/events/service.py:23-126)
       - RLock-free snapshot emit with per-signal recheck & shutdown fencing (existing_f35ba8f2)
    2. WindowsDesktopService (src/core/services/windows_desktops/service.py:370-413)
       - Explorer restart (WM_TASKBARCREATED) reconnect & old listener stop() (existing_f35ba8f2)
    3. TaskbarWindowManager (src/core/services/taskbar/window_manager.py:118-137,230-234,269,371-465,547-558)
       - Per-hwnd pending cloak/uncloak/update timers across window removal
         and handle reuse/recreation — TDE-001 (existing_f35ba8f2)
    4. WindowList (src/core/services/window_switcher/windows.py:64-124)
       - Generation-fenced deferred switchTo() / _switch() refocus (existing_f35ba8f2)
    5. AppChanges (src/core/services/apps/watcher.py:81-114,164-169, commit 0647ca81)
       - Post-stop package callback fencing (existing_f35ba8f2)
       - _is_framework(args) attribute lookup inside try/except — TDE-002 (new_e01ca820)

  REFINEMENT MAPPING
    Variables:
      registered          <-> EventService._registered_event_signals (events/service.py:29,59-80)
      emitSnap            <-> Snapshot list copied under _mutex (events/service.py:86)
      emitIdx             <-> Loop index across emit_event() snapshot (events/service.py:88)
      esLifecycle         <-> EventService active/shutdown/invalid-emit state (events/service.py:31,82-126)
      shellState          <-> Explorer virtual desktop COM availability (windows_desktops/service.py:384-413)
      listenerState       <-> DesktopNotificationListener Active/Polling/StaleCall (windows_desktops/service.py:370-413)
      shellCheckQueued    <-> WindowsDesktopService._shell_check_queued (windows_desktops/service.py:386-394)
      wmObj               <-> Per-hwnd ApplicationWindow lifecycle & epoch (window_manager.py:269,400-444,547-558)
      wmTrackerState      <-> Window entry state: Tracked/Removed/StaleCloaked/StaleUncloaked (window_manager.py:118-126,547-558)
      pendingKind         <-> Pending _pending_cloak_events timer kind (window_manager.py:118-126,230-234)
      pendingEpoch        <-> Window epoch captured when timer was scheduled (window_manager.py:400-444)
      switchGen           <-> Module global _switch_gen (window_switcher/windows.py:67,98-103)
      wsStatus            <-> WindowList deferred switch status: Idle/Switching/StaleSwitch (window_switcher/windows.py:64-124)
      pendingSwitch       <-> Latest queued _run/_refocus (gen, target) (window_switcher/windows.py:70-76,118-124)
      stalePendingActive  <-> Earlier superseded QTimer callback still queued
      stalePendingGen     <-> Captured _switch_gen of superseded callback
      acState             <-> AppChanges lifecycle: Running/Stopped/PostStopEmit (apps/watcher.py:49,81-114)
      acEventStatus       <-> _on_package()/_is_framework() outcome: Unseen/Handled/AttrEscaped (apps/watcher.py:105-114,164-169)

    Atomic Actions:
      EsStartEmit              <-> EventService.emit_event() snapshot copy (events/service.py:82-86)
      EsStepEmit               <-> EventService.emit_event() recheck & emit (events/service.py:88-113)
      EsUnregister             <-> EventService.unregister_event() (events/service.py:59-80)
      EsShutdown               <-> EventService.shutdown() (events/service.py:119-126)
      WdExplorerRestart        <-> _on_taskbar_created() queues shell check (windows_desktops/service.py:384-390)
      WdCheckShellSucceed      <-> _check_shell() stops old listener & reconnects (windows_desktops/service.py:392-411)
      WdCheckShellFallbackPoll <-> _check_shell() falls back to polling (windows_desktops/service.py:412-413)
      WdPollRecover            <-> Polling timer restores active listener (windows_desktops/service.py:370-382)
      WmScheduleCloak          <-> _on_win_event(EventObjectCloaked) schedules timer (window_manager.py:234)
      WmScheduleUncloak        <-> _on_win_event(EventObjectUncloaked) schedules timer (window_manager.py:232)
      WmRemoveWindow           <-> _remove_window() calls _cancel_pending_for() (window_manager.py:118-126,547-558)
      WmOpenRecycledWindow     <-> OS reuses HWND for new ApplicationWindow
      WmFireCloakTimer         <-> Pending cloak timer callback executes (window_manager.py:400-430)
      WmFireUncloakTimer       <-> Pending uncloak timer callback executes (window_manager.py:432-444)
      WsSwitchTo               <-> WindowList.switchTo() increments _switch_gen (window_switcher/windows.py:64-76)
      WsRunSwitch              <-> Deferred _run()/_refocus() checks gen == _switch_gen (window_switcher/windows.py:70-73,118-121)
      WsFireStaleSwitch        <-> Superseded QTimer callback fires and checks gen (window_switcher/windows.py:118-121)
      AcPackageEvent           <-> AppChanges._on_package() -> _is_framework(args) (apps/watcher.py:105-114,164-169)
      AcStop                   <-> AppChanges.stop() sets _stopped and removes handlers (apps/watcher.py:81-103)

    External Boundary Assumptions:
      - EventService._mutex (RLock) is released before invoking signal.emit() to prevent
        re-entrant deadlocks with slots that call unregister_event().
      - Qt QTimer.singleShot(0, ...) delivers deferred callbacks asynchronously on the GUI thread;
        cancelling a timer via stop()/deleteLater() prevents queued execution across HWND reuse.
      - WinRT PackageCatalog delivers package callbacks on OS worker threads where target_package
        or package attribute lookup may raise OSError/AttributeError.
      - Explorer restarts broadcast WM_TASKBARCREATED to each bar window; _state_lock coalesces checks.
      - Regression tests: tests/fv/test_taskbar_events_fv.py:41-120,
        tests/fv/test_merged_upstream_e01ca820_fv.py:328-357,530-544,
        tests/services/test_events_apps_cloud_fixes.py:435-499,645-720,
        tests/services/test_windows_desktops_fixes.py:220-399.
*)
EXTENDS Naturals, Sequences, AsyncAwait

CONSTANTS
    Subscribers,
    MaxGen,
    MaxSwitchGen,
    EmitRecheckGuard,
    CheckShellReconnectGuard,
    CancelPendingOnRemove,
    SwitchGenGuard,
    AppWatcherStopAndAttrGuard

VARIABLES
    \* --- EventService ---
    registered,
    emitSnap,
    emitIdx,
    esLifecycle,         \* "Active" | "Shutdown" | "InvalidEmit"
    \* --- WindowsDesktopService ---
    shellState,
    listenerState,       \* "Active" | "Polling" | "StaleCall"
    shellCheckQueued,
    \* --- TaskbarWindowManager ---
    wmObj,
    wmTrackerState,      \* "Tracked" | "Removed" | "StaleCloaked" | "StaleUncloaked"
    pendingKind,
    pendingEpoch,
    \* --- WindowList ---
    switchGen,
    wsStatus,            \* "Idle" | "Switching" | "StaleSwitch"
    pendingSwitch,       \* [gen: 0..MaxSwitchGen, target: {1, 2}]
    stalePendingActive,
    stalePendingGen,
    \* --- AppChanges (watcher.py, 0647ca81) ---
    acState,             \* "Running" | "Stopped" | "PostStopEmit"
    acEventStatus        \* "Unseen" | "Handled" | "AttrEscaped"

esVars == <<registered, emitSnap, emitIdx, esLifecycle>>
wdVars == <<shellState, listenerState, shellCheckQueued>>
wmVars == <<wmObj, wmTrackerState, pendingKind, pendingEpoch>>
wsVars == <<switchGen, wsStatus, pendingSwitch, stalePendingActive, stalePendingGen>>
acVars == <<acState, acEventStatus>>

vars == <<
    registered, emitSnap, emitIdx, esLifecycle,
    shellState, listenerState, shellCheckQueued,
    wmObj, wmTrackerState, pendingKind, pendingEpoch,
    switchGen, wsStatus, pendingSwitch, stalePendingActive, stalePendingGen,
    acState, acEventStatus
>>

NoPendingSwitch == [gen |-> 0, target |-> 1]

TypeOK ==
    /\ registered \subseteq Subscribers
    /\ emitSnap \in { <<>>, <<1>>, <<2>>, <<1, 2>> }
    /\ emitIdx \in 1..3
    /\ esLifecycle \in {"Active", "Shutdown", "InvalidEmit"}
    /\ shellState \in {"Up", "Restarted"}
    /\ listenerState \in {"Active", "Polling", "StaleCall"}
    /\ shellCheckQueued \in BOOLEAN
    /\ ObjTypeOK(wmObj, MaxGen)
    /\ wmTrackerState \in {"Tracked", "Removed", "StaleCloaked", "StaleUncloaked"}
    /\ pendingKind \in {"none", "cloak", "uncloak"}
    /\ pendingEpoch \in 0..MaxGen
    /\ switchGen \in 0..MaxSwitchGen
    /\ wsStatus \in {"Idle", "Switching", "StaleSwitch"}
    /\ pendingSwitch.gen \in 0..MaxSwitchGen
    /\ pendingSwitch.target \in {1, 2}
    /\ stalePendingActive \in BOOLEAN
    /\ stalePendingGen \in 0..MaxSwitchGen
    /\ acState \in {"Running", "Stopped", "PostStopEmit"}
    /\ acEventStatus \in {"Unseen", "Handled", "AttrEscaped"}

Init ==
    /\ registered = Subscribers
    /\ emitSnap = <<>>
    /\ emitIdx = 1
    /\ esLifecycle = "Active"
    /\ shellState = "Up"
    /\ listenerState = "Active"
    /\ shellCheckQueued = FALSE
    /\ wmObj = [state |-> "Alive", epoch |-> 1]
    /\ wmTrackerState = "Tracked"
    /\ pendingKind = "none"
    /\ pendingEpoch = 0
    /\ switchGen = 0
    /\ wsStatus = "Idle"
    /\ pendingSwitch = NoPendingSwitch
    /\ stalePendingActive = FALSE
    /\ stalePendingGen = 0
    /\ acState = "Running"
    /\ acEventStatus = "Unseen"

\* -------------------------------------------------------------------------
\* 1. EventService actions (src/core/events/service.py)
\* -------------------------------------------------------------------------

EsStartEmit ==
    /\ esLifecycle = "Active"
    /\ emitIdx > Len(emitSnap)
    /\ registered # {}
    /\ emitSnap' = IF registered = {1, 2} THEN <<1, 2>>
                   ELSE IF 1 \in registered THEN <<1>>
                   ELSE <<2>>
    /\ emitIdx' = 1
    /\ UNCHANGED <<registered, esLifecycle, wdVars, wmVars, wsVars, acVars>>

EsStepEmit ==
    /\ emitIdx <= Len(emitSnap)
    /\ LET sub == emitSnap[emitIdx]
       IN
       IF EmitRecheckGuard
       THEN IF esLifecycle = "Shutdown"
            THEN /\ emitSnap' = <<>>
                 /\ emitIdx' = 1
                 /\ UNCHANGED esLifecycle
            ELSE /\ emitIdx' = emitIdx + 1
                 /\ UNCHANGED <<emitSnap, esLifecycle>>
       ELSE /\ IF esLifecycle = "Shutdown" \/ sub \notin registered
               THEN esLifecycle' = "InvalidEmit"
               ELSE UNCHANGED esLifecycle
            /\ emitIdx' = emitIdx + 1
            /\ UNCHANGED emitSnap
    /\ UNCHANGED <<registered, wdVars, wmVars, wsVars, acVars>>

EsUnregister(s) ==
    /\ esLifecycle = "Active"
    /\ s \in registered
    /\ registered' = registered \ {s}
    /\ UNCHANGED <<emitSnap, emitIdx, esLifecycle, wdVars, wmVars, wsVars, acVars>>

EsShutdown ==
    /\ esLifecycle = "Active"
    /\ esLifecycle' = "Shutdown"
    /\ registered' = {}
    /\ UNCHANGED <<emitSnap, emitIdx, wdVars, wmVars, wsVars, acVars>>

\* -------------------------------------------------------------------------
\* 2. WindowsDesktopService Explorer-restart recovery actions
\* -------------------------------------------------------------------------

WdExplorerRestart ==
    /\ esLifecycle = "Active"
    /\ shellState = "Up"
    /\ shellState' = "Restarted"
    /\ shellCheckQueued' = TRUE
    /\ UNCHANGED <<esVars, listenerState, wmVars, wsVars, acVars>>

WdCheckShellSucceed ==
    /\ shellState = "Restarted"
    /\ shellCheckQueued
    /\ shellCheckQueued' = FALSE
    /\ IF CheckShellReconnectGuard
       THEN /\ shellState' = "Up"
            /\ listenerState' = "Active"
       ELSE /\ listenerState' = "StaleCall"
            /\ UNCHANGED shellState
    /\ UNCHANGED <<esVars, wmVars, wsVars, acVars>>

WdCheckShellFallbackPoll ==
    /\ shellState = "Restarted"
    /\ shellCheckQueued
    /\ CheckShellReconnectGuard
    /\ shellCheckQueued' = FALSE
    /\ shellState' = "Up"
    /\ listenerState' = "Polling"
    /\ UNCHANGED <<esVars, wmVars, wsVars, acVars>>

WdPollRecover ==
    /\ shellState = "Up"
    /\ listenerState = "Polling"
    /\ listenerState' = "Active"
    /\ UNCHANGED <<esVars, shellState, shellCheckQueued, wmVars, wsVars, acVars>>

\* -------------------------------------------------------------------------
\* 3. TaskbarWindowManager pending timer lifecycle (TDE-001)
\* -------------------------------------------------------------------------

WmScheduleCloak ==
    /\ esLifecycle = "Active"
    /\ wmTrackerState = "Tracked"
    /\ pendingKind = "none"
    /\ pendingKind' = "cloak"
    /\ pendingEpoch' = wmObj.epoch
    /\ UNCHANGED <<esVars, wdVars, wmObj, wmTrackerState, wsVars, acVars>>

WmScheduleUncloak ==
    /\ esLifecycle = "Active"
    /\ wmTrackerState = "Tracked"
    /\ pendingKind = "none"
    /\ pendingKind' = "uncloak"
    /\ pendingEpoch' = wmObj.epoch
    /\ UNCHANGED <<esVars, wdVars, wmObj, wmTrackerState, wsVars, acVars>>

WmRemoveWindow ==
    /\ wmTrackerState = "Tracked"
    /\ wmObj.epoch < MaxGen
    /\ wmTrackerState' = "Removed"
    /\ wmObj' = ObjDestroy(wmObj)
    /\ IF CancelPendingOnRemove
       THEN /\ pendingKind' = "none"
            /\ pendingEpoch' = 0
       ELSE UNCHANGED <<pendingKind, pendingEpoch>>
    /\ UNCHANGED <<esVars, wdVars, wsVars, acVars>>

WmOpenRecycledWindow ==
    /\ esLifecycle = "Active"
    /\ wmTrackerState = "Removed"
    /\ wmObj.epoch + 1 < MaxGen
    /\ wmTrackerState' = "Tracked"
    /\ wmObj' = [state |-> "Alive", epoch |-> wmObj.epoch + 1]
    /\ UNCHANGED <<esVars, wdVars, pendingKind, pendingEpoch, wsVars, acVars>>

WmFireCloakTimer ==
    /\ pendingKind = "cloak"
    /\ pendingKind' = "none"
    /\ pendingEpoch' = 0
    /\ IF wmTrackerState = "Tracked"
       THEN wmTrackerState' = IF ~EpochValid(pendingEpoch, wmObj)
                              THEN "StaleCloaked"
                              ELSE "Removed"
       ELSE UNCHANGED wmTrackerState
    /\ UNCHANGED <<esVars, wdVars, wmObj, wsVars, acVars>>

WmFireUncloakTimer ==
    /\ pendingKind = "uncloak"
    /\ pendingKind' = "none"
    /\ pendingEpoch' = 0
    /\ IF wmTrackerState = "Removed"
       THEN wmTrackerState' = "StaleUncloaked"
       ELSE UNCHANGED wmTrackerState
    /\ UNCHANGED <<esVars, wdVars, wmObj, wsVars, acVars>>

\* -------------------------------------------------------------------------
\* 4. WindowList switchTo() generation fence
\* -------------------------------------------------------------------------

WsSwitchTo(target) ==
    /\ esLifecycle = "Active"
    /\ switchGen < MaxSwitchGen
    /\ switchGen' = switchGen + 1
    /\ IF wsStatus = "Switching"
       THEN /\ stalePendingActive' = TRUE
            /\ stalePendingGen' = pendingSwitch.gen
       ELSE UNCHANGED <<stalePendingActive, stalePendingGen>>
    /\ wsStatus' = IF wsStatus = "StaleSwitch" THEN "StaleSwitch" ELSE "Switching"
    /\ pendingSwitch' = [gen |-> switchGen + 1, target |-> target]
    /\ UNCHANGED <<esVars, wdVars, wmVars, acVars>>

WsRunSwitch ==
    /\ wsStatus = "Switching"
    /\ IF SwitchGenGuard
       THEN /\ pendingSwitch.gen = switchGen
            /\ wsStatus' = "Idle"
       ELSE /\ wsStatus' = IF pendingSwitch.gen # switchGen THEN "StaleSwitch" ELSE "Idle"
    /\ pendingSwitch' = NoPendingSwitch
    /\ UNCHANGED <<esVars, wdVars, wmVars, switchGen, stalePendingActive, stalePendingGen, acVars>>

WsFireStaleSwitch ==
    /\ stalePendingActive
    /\ stalePendingActive' = FALSE
    /\ stalePendingGen' = 0
    /\ IF ~SwitchGenGuard /\ stalePendingGen # switchGen
       THEN wsStatus' = "StaleSwitch"
       ELSE UNCHANGED wsStatus
    /\ UNCHANGED <<esVars, wdVars, wmVars, switchGen, pendingSwitch, acVars>>

\* -------------------------------------------------------------------------
\* 5. AppChanges (src/core/services/apps/watcher.py:81-114,164-169, commit 0647ca81)
\* -------------------------------------------------------------------------

AcPackageEvent ==
    /\ acEventStatus = "Unseen"
    /\ IF AppWatcherStopAndAttrGuard
       THEN /\ acEventStatus' = "Handled"
            /\ UNCHANGED acState
       ELSE /\ acEventStatus' = "AttrEscaped"
            /\ acState' = IF acState = "Stopped" THEN "PostStopEmit" ELSE acState
    /\ UNCHANGED <<esVars, wdVars, wmVars, wsVars>>

AcStop ==
    /\ acState = "Running"
    /\ acState' = "Stopped"
    /\ UNCHANGED <<esVars, wdVars, wmVars, wsVars, acEventStatus>>

\* Terminal stutter once shutdown completed and all pending work drained
DoneStutter ==
    /\ esLifecycle = "Shutdown"
    /\ emitIdx > Len(emitSnap)
    /\ shellState = "Up"
    /\ listenerState = "Active"
    /\ pendingKind = "none"
    /\ wsStatus = "Idle"
    /\ ~stalePendingActive
    /\ acState = "Stopped"
    /\ UNCHANGED vars

Next ==
    \/ EsStartEmit
    \/ EsStepEmit
    \/ \E s \in Subscribers : EsUnregister(s)
    \/ EsShutdown
    \/ WdExplorerRestart
    \/ WdCheckShellSucceed
    \/ WdCheckShellFallbackPoll
    \/ WdPollRecover
    \/ WmScheduleCloak
    \/ WmScheduleUncloak
    \/ WmRemoveWindow
    \/ WmOpenRecycledWindow
    \/ WmFireCloakTimer
    \/ WmFireUncloakTimer
    \/ \E t \in {1, 2} : WsSwitchTo(t)
    \/ WsRunSwitch
    \/ WsFireStaleSwitch
    \/ AcPackageEvent
    \/ AcStop
    \/ DoneStutter

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(EsStepEmit)
    /\ WF_vars(WdCheckShellSucceed)
    /\ WF_vars(WdPollRecover)
    /\ WF_vars(WmFireCloakTimer)
    /\ WF_vars(WmFireUncloakTimer)
    /\ WF_vars(WsRunSwitch)
    /\ WF_vars(WsFireStaleSwitch)
    /\ WF_vars(AcStop)
    /\ WF_vars(EsShutdown)

\* -------------------------------------------------------------------------
\* Safety Invariants
\* -------------------------------------------------------------------------

NoEmitAfterUnregisterOrShutdown == esLifecycle /= "InvalidEmit"

NoStaleDesktopListener == listenerState /= "StaleCall"

NoStaleTimerAcrossLifecycle == wmTrackerState \notin {"StaleCloaked", "StaleUncloaked"}

NoStaleSwitchFocus == wsStatus /= "StaleSwitch"

NoFrameworkAttrEscape == acEventStatus /= "AttrEscaped"

NoAppWatcherEmitAfterStop == acState /= "PostStopEmit"

SafetyInv ==
    /\ NoEmitAfterUnregisterOrShutdown
    /\ NoStaleDesktopListener
    /\ NoStaleTimerAcrossLifecycle
    /\ NoStaleSwitchFocus
    /\ NoFrameworkAttrEscape
    /\ NoAppWatcherEmitAfterStop

\* -------------------------------------------------------------------------
\* Temporal Liveness Properties
\* -------------------------------------------------------------------------

ShellEventuallyRecovers ==
    [] (shellState = "Restarted" => <> (shellState = "Up" /\ listenerState = "Active"))

EmitEventuallyCompletes ==
    [] (emitIdx <= Len(emitSnap) => <> (emitIdx > Len(emitSnap)))

EventualCleanShutdown ==
    <> (esLifecycle = "Shutdown" /\ emitIdx > Len(emitSnap) /\ shellState = "Up" /\ listenerState = "Active" /\ pendingKind = "none" /\ wsStatus = "Idle" /\ ~stalePendingActive /\ acState = "Stopped")

PendingTimerEventuallyClears ==
    [] (pendingKind /= "none" => <> (pendingKind = "none"))

WindowSwitchEventuallyResolves ==
    [] (wsStatus = "Switching" => <> (wsStatus /= "Switching"))

=============================================================================
