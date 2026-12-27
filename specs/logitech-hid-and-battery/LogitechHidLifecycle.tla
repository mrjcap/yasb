------------------------ MODULE LogitechHidLifecycle ------------------------
(*
  Formal lifecycle and concurrency model for YASB's logitech-hid-and-battery
  subsystem (baseline commit e01ca820).

  Parameterized with 5 boolean fix guards:
    - FixWakeCloseRace          (LOGI-001)
    - FixSingletonQuitLifecycle (LOGI-002)
    - FixRefreshLiveness        (LOGI-003)
    - FixRescanCollectionCap    (LOGI-004)
    - FixCreateEventNullCheck   (LOGI-005)

  When all constants are FALSE, the model represents clean main @ e01ca820.
  When all constants are TRUE, the model represents the guarded design.

  REFINEMENT MAPPING
    Source modules & tests:
      - src/core/services/logitech/manager.py
      - src/core/services/logitech/monitor.py
      - src/core/services/logitech/hid_io.py
      - tests/services/test_logitech.py
      - tests/fv/test_logitech_hid_fv.py
    State variables:
      - gen, instance, users          -> LogitechManager._instance, _users (manager.py:80-81,100-120)
      - quitConns, appQuit            -> _quit_connected & QCoreApplication.aboutToQuit (manager.py:94,139-154)
      - mgrStopping, stopPc           -> _stopping & stop() preemption before SetEvent (manager.py:89,93,165-184)
      - mgrThread                     -> _thread lifecycle in _run() (manager.py:97,194-240)
      - wakeHandle                    -> _wake Win32 event handle state (manager.py:90,156-163,171-180)
      - arrivals                      -> HidArrivals notification handle (hid_io.py:242-268, manager.py:203,218-219)
      - refreshing, pendingBattery    -> _refreshing & queued battery/probe tasks (manager.py:96,228-238,248-257)
      - refreshSignalQueued           -> refresh_finished Qt signal queue (manager.py:78,237-238,257)
      - monitorAlive, monitorLoading  -> LogitechMonitor lifetime & _loading (monitor.py:84-123)
      - openCollections, rescanPhase,
        newEpOpened                   -> _endpoints collection count vs MAX_COLLECTIONS (manager.py:27,300-325)
      - colEvent, colWriteEvent,
        colReadPending                -> Collection.event, write_event, pending (hid_io.py:149-239)
    Atomic actions:
      - Acquire                       -> LogitechManager.acquire() / start() (manager.py:100-111,129-142)
      - WorkerStart                   -> _run() starts & creates HidArrivals (manager.py:194-203)
      - MonitorRelease                -> release() / _disconnect_about_to_quit() / stop() (manager.py:113-120,144-184)
      - AppAboutToQuit                -> aboutToQuit slot invoking stop() (manager.py:141,165-184)
      - StopSignalWake                -> resumed SetEvent(self._wake) in stop() (manager.py:177-178)
      - WorkerExitLoop                -> _run() exits while loop when _stopping (manager.py:204)
      - WorkerException               -> _run() except Exception path (manager.py:215-216)
      - ArrivalCallbackFire           -> HidArrivals._notify -> _command("rescan") (hid_io.py:258-263, manager.py:186-192)
      - WorkerFinallyCloseArrivals    -> finally: arrivals.close() (manager.py:218-219, hid_io.py:265-268)
      - WorkerFinallyCloseWake        -> finally: close collections, _close_wake(), emit refresh_finished (manager.py:220-238)
      - MonitorRefresh                -> LogitechMonitor.refresh() -> _command("refresh") (monitor.py:107-115, manager.py:186-192)
      - WorkerCompleteBatteryTask     -> _run_task("battery") completes (manager.py:350-360)
      - WorkerFinishRefresh           -> _finish_refresh() emits refresh_finished (manager.py:254-257)
      - MonitorReceiveRefreshFinished -> LogitechMonitor._on_refresh_finished() (monitor.py:117-120)
      - Rescan*                       -> _rescan() endpoint/collection loop (manager.py:300-325)
      - CollectionOpen / Write        -> Collection.open() / write() (hid_io.py:159-189,207-222)
    External boundary assumptions:
      - Win32 CM_Unregister_Notification synchronously drains in-flight HidArrivals callbacks
        before returning (hid_io.py:265-268).
      - MaxCollections = 2 abstracts MAX_COLLECTIONS = 63 (manager.py:27) to expose the
        off-by-one new-endpoint cap bug while keeping TLC state space finite.
      - Qt QueuedConnection delivers refresh_finished asynchronously after emit.
*)
EXTENDS Naturals

CONSTANTS
    FixWakeCloseRace,
    FixSingletonQuitLifecycle,
    FixRefreshLiveness,
    FixRescanCollectionCap,
    FixCreateEventNullCheck,
    MaxCollections

ASSUME MaxCollections = 2

MaxGen == 2

VARIABLES
    (* Singleton & QCoreApplication.aboutToQuit state *)
    gen,
    instance,
    users,
    quitConns,
    appQuit,

    (* Active LogitechManager worker thread & _wake event *)
    mgrStopping,
    stopPc,
    mgrThread,
    wakeHandle,
    arrivals,

    (* Refresh pipeline & LogitechMonitor state *)
    refreshing,
    pendingBattery,
    refreshSignalQueued,
    monitorAlive,
    monitorLoading,

    (* _rescan() endpoint/collection cap state *)
    openCollections,
    rescanPhase,
    newEpOpened,

    (* Collection CreateEvent NULL-handle state *)
    colEvent,
    colWriteEvent,
    colReadPending

vars == <<
    gen, instance, users, quitConns, appQuit,
    mgrStopping, stopPc, mgrThread, wakeHandle, arrivals,
    refreshing, pendingBattery, refreshSignalQueued, monitorAlive, monitorLoading,
    openCollections, rescanPhase, newEpOpened,
    colEvent, colWriteEvent, colReadPending
>>

TypeOK ==
    /\ gen \in 0..MaxGen
    /\ instance \in 0..MaxGen
    /\ users \in 0..1
    /\ quitConns \in 0..MaxGen
    /\ appQuit \in BOOLEAN
    /\ mgrStopping \in BOOLEAN
    /\ stopPc \in {"Idle", "NeedSignal"}
    /\ mgrThread \in {"Init", "Running", "Exiting", "Exited"}
    /\ wakeHandle \in {"None", "NULL", "Open", "Closed", "UseAfterClose"}
    /\ arrivals \in {"Off", "Registered", "Closed"}
    /\ refreshing \in BOOLEAN
    /\ pendingBattery \in BOOLEAN
    /\ refreshSignalQueued \in BOOLEAN
    /\ monitorAlive \in BOOLEAN
    /\ monitorLoading \in BOOLEAN
    /\ openCollections \in 0..(MaxCollections + 1)
    /\ rescanPhase \in {"Idle", "NewEpOpening"}
    /\ newEpOpened \in 0..2
    /\ colEvent \in {"None", "NULL", "Open", "Closed"}
    /\ colWriteEvent \in {"None", "NULL", "Open", "Closed"}
    /\ colReadPending \in BOOLEAN

Init ==
    /\ gen = 0
    /\ instance = 0
    /\ users = 0
    /\ quitConns = 0
    /\ appQuit = FALSE
    /\ mgrStopping = FALSE
    /\ stopPc = "Idle"
    /\ mgrThread = "Init"
    /\ wakeHandle = "None"
    /\ arrivals = "Off"
    /\ refreshing = FALSE
    /\ pendingBattery = FALSE
    /\ refreshSignalQueued = FALSE
    /\ monitorAlive = FALSE
    /\ monitorLoading = FALSE
    /\ openCollections = 0
    /\ rescanPhase = "Idle"
    /\ newEpOpened = 0
    /\ colEvent = "None"
    /\ colWriteEvent = "None"
    /\ colReadPending = FALSE

(* --- 1. Singleton acquire / release / aboutToQuit --- *)

(* Acquire a new LogitechManager when instance = 0, or (when unfixed) reuse stale dead instance. *)
Acquire(wakeOk) ==
    /\ ~monitorAlive
    /\ IF instance = 0
       THEN /\ ~appQuit
            /\ gen < MaxGen
            /\ (gen = 0 \/ mgrThread = "Exited")
            /\ gen' = gen + 1
            /\ users' = 1
            /\ monitorAlive' = TRUE
            /\ monitorLoading' = FALSE
            /\ refreshSignalQueued' = FALSE
            /\ refreshing' = FALSE
            /\ pendingBattery' = FALSE
            /\ stopPc' = "Idle"
            /\ openCollections' = 0
            /\ rescanPhase' = "Idle"
            /\ newEpOpened' = 0
            /\ colEvent' = "None"
            /\ colWriteEvent' = "None"
            /\ colReadPending' = FALSE
            /\ IF wakeOk
               THEN /\ instance' = gen + 1
                    /\ wakeHandle' = "Open"
                    /\ mgrStopping' = FALSE
                    /\ mgrThread' = "Init"
                    /\ arrivals' = "Off"
                    /\ quitConns' = quitConns + 1
               ELSE IF FixCreateEventNullCheck
                    THEN /\ instance' = 0
                         /\ wakeHandle' = "None"
                         /\ mgrStopping' = TRUE
                         /\ mgrThread' = "Exited"
                         /\ arrivals' = "Closed"
                         /\ users' = 0
                         /\ monitorAlive' = FALSE
                         /\ UNCHANGED quitConns
                    ELSE /\ instance' = gen + 1
                         /\ wakeHandle' = "NULL"
                         /\ mgrStopping' = FALSE
                         /\ mgrThread' = "Init"
                         /\ arrivals' = "Off"
                         /\ quitConns' = quitConns + 1
            /\ UNCHANGED appQuit
       ELSE /\ ~FixSingletonQuitLifecycle
            /\ mgrStopping
            /\ wakeOk
            /\ users' = 1
            /\ monitorAlive' = TRUE
            /\ monitorLoading' = FALSE
            /\ UNCHANGED <<gen, instance, quitConns, appQuit, mgrStopping, stopPc,
                           mgrThread, wakeHandle, arrivals, refreshing, pendingBattery,
                           refreshSignalQueued, openCollections, rescanPhase, newEpOpened,
                           colEvent, colWriteEvent, colReadPending>>

(* Worker starts _run() and registers HidArrivals notification. *)
WorkerStart ==
    /\ instance /= 0
    /\ mgrThread = "Init"
    /\ ~mgrStopping
    /\ mgrThread' = "Running"
    /\ arrivals' = "Registered"
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   wakeHandle, refreshing, pendingBattery, refreshSignalQueued,
                   monitorAlive, monitorLoading, openCollections, rescanPhase,
                   newEpOpened, colEvent, colWriteEvent, colReadPending>>

(* Monitor destroyed -> manager.release(). *)
MonitorRelease ==
    /\ monitorAlive
    /\ users = 1
    /\ users' = 0
    /\ monitorAlive' = FALSE
    /\ monitorLoading' = FALSE
    /\ instance' = 0
    /\ IF FixSingletonQuitLifecycle
       THEN quitConns' = IF quitConns > 0 THEN quitConns - 1 ELSE 0
       ELSE UNCHANGED quitConns
    /\ IF ~mgrStopping
       THEN /\ mgrStopping' = TRUE
            /\ IF mgrThread = "Init"
               THEN /\ stopPc' = "Idle"
                    /\ mgrThread' = "Exited"
                    /\ arrivals' = "Closed"
                    /\ wakeHandle' = IF wakeHandle = "UseAfterClose" THEN "UseAfterClose" ELSE "Closed"
               ELSE /\ stopPc' = "NeedSignal"
                    /\ UNCHANGED <<mgrThread, arrivals, wakeHandle>>
       ELSE UNCHANGED <<mgrStopping, stopPc, mgrThread, arrivals, wakeHandle>>
    /\ UNCHANGED <<gen, appQuit, refreshing, pendingBattery, refreshSignalQueued,
                   openCollections, rescanPhase, newEpOpened, colEvent,
                   colWriteEvent, colReadPending>>

(* QCoreApplication.aboutToQuit fires -> calls self.stop() directly. *)
AppAboutToQuit ==
    /\ ~appQuit
    /\ instance /= 0
    /\ appQuit' = TRUE
    /\ IF FixSingletonQuitLifecycle
       THEN /\ instance' = 0
            /\ users' = 0
            /\ quitConns' = 0
       ELSE UNCHANGED <<instance, users, quitConns>>
    /\ IF ~mgrStopping
       THEN /\ mgrStopping' = TRUE
            /\ IF mgrThread = "Init"
               THEN /\ stopPc' = "Idle"
                    /\ mgrThread' = "Exited"
                    /\ arrivals' = "Closed"
                    /\ wakeHandle' = IF wakeHandle = "UseAfterClose" THEN "UseAfterClose" ELSE "Closed"
               ELSE /\ stopPc' = "NeedSignal"
                    /\ UNCHANGED <<mgrThread, arrivals, wakeHandle>>
       ELSE UNCHANGED <<mgrStopping, stopPc, mgrThread, arrivals, wakeHandle>>
    /\ UNCHANGED <<gen, refreshing, pendingBattery, refreshSignalQueued,
                   monitorAlive, monitorLoading, openCollections, rescanPhase,
                   newEpOpened, colEvent, colWriteEvent, colReadPending>>

(* Preempted stop() resumes line 178: SetEvent(self._wake). *)
StopSignalWake ==
    /\ stopPc = "NeedSignal"
    /\ stopPc' = "Idle"
    /\ IF ~FixWakeCloseRace /\ wakeHandle = "Closed"
       THEN wakeHandle' = "UseAfterClose"
       ELSE UNCHANGED wakeHandle
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping,
                   mgrThread, arrivals, refreshing, pendingBattery,
                   refreshSignalQueued, monitorAlive, monitorLoading,
                   openCollections, rescanPhase, newEpOpened, colEvent,
                   colWriteEvent, colReadPending>>

(* --- 2. Worker exit & HidArrivals drain --- *)

(* Normal loop exit when _stopping = TRUE. *)
WorkerExitLoop ==
    /\ mgrThread = "Running"
    /\ mgrStopping
    /\ mgrThread' = "Exiting"
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   wakeHandle, arrivals, refreshing, pendingBattery,
                   refreshSignalQueued, monitorAlive, monitorLoading,
                   openCollections, rescanPhase, newEpOpened, colEvent,
                   colWriteEvent, colReadPending>>

(* Unexpected exception in _run() (manager.py:215): leaves _stopping = FALSE unless closed in finally. *)
WorkerException ==
    /\ mgrThread = "Running"
    /\ ~mgrStopping
    /\ mgrThread' = "Exiting"
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   wakeHandle, arrivals, refreshing, pendingBattery,
                   refreshSignalQueued, monitorAlive, monitorLoading,
                   openCollections, rescanPhase, newEpOpened, colEvent,
                   colWriteEvent, colReadPending>>

(* HidArrivals callback fires on Windows thread pool while registered.
   CM_Unregister_Notification synchronously drains callbacks before CloseHandle(_wake). *)
ArrivalCallbackFire ==
    /\ arrivals = "Registered"
    /\ IF ~FixWakeCloseRace /\ wakeHandle = "Closed"
       THEN wakeHandle' = "UseAfterClose"
       ELSE UNCHANGED wakeHandle
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   mgrThread, arrivals, refreshing, pendingBattery,
                   refreshSignalQueued, monitorAlive, monitorLoading,
                   openCollections, rescanPhase, newEpOpened, colEvent,
                   colWriteEvent, colReadPending>>

(* finally step 1: arrivals.close() (CM_Unregister_Notification drains callbacks). *)
WorkerFinallyCloseArrivals ==
    /\ mgrThread = "Exiting"
    /\ arrivals = "Registered"
    /\ arrivals' = "Closed"
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   mgrThread, wakeHandle, refreshing, pendingBattery,
                   refreshSignalQueued, monitorAlive, monitorLoading,
                   openCollections, rescanPhase, newEpOpened, colEvent,
                   colWriteEvent, colReadPending>>

(* finally step 2: close collections & CloseHandle(_wake); optionally emit refresh_finished. *)
WorkerFinallyCloseWake ==
    /\ mgrThread = "Exiting"
    /\ arrivals = "Closed"
    /\ mgrThread' = "Exited"
    /\ openCollections' = 0
    /\ rescanPhase' = "Idle"
    /\ newEpOpened' = 0
    /\ colReadPending' = FALSE
    /\ colEvent' = IF colEvent \in {"None", "NULL"} THEN colEvent ELSE "Closed"
    /\ colWriteEvent' = IF colWriteEvent \in {"None", "NULL"} THEN colWriteEvent ELSE "Closed"
    /\ mgrStopping' = IF FixWakeCloseRace THEN TRUE ELSE mgrStopping
    /\ wakeHandle' = IF wakeHandle \in {"NULL", "UseAfterClose"} THEN wakeHandle ELSE "Closed"
    /\ IF FixRefreshLiveness /\ refreshing
       THEN /\ refreshing' = FALSE
            /\ pendingBattery' = FALSE
            /\ refreshSignalQueued' = TRUE
       ELSE UNCHANGED <<refreshing, pendingBattery, refreshSignalQueued>>
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, stopPc, arrivals,
                   monitorAlive, monitorLoading>>

(* --- 3. LogitechMonitor.refresh() & refresh pipeline (LOGI-003) --- *)

MonitorRefresh ==
    /\ monitorAlive
    /\ ~monitorLoading
    /\ IF FixRefreshLiveness
       THEN IF mgrThread = "Running" /\ ~mgrStopping /\ wakeHandle = "Open"
            THEN /\ monitorLoading' = TRUE
                 /\ refreshing' = TRUE
                 /\ pendingBattery' = TRUE
                 /\ UNCHANGED wakeHandle
            ELSE UNCHANGED <<monitorLoading, refreshing, pendingBattery, wakeHandle>>
       ELSE /\ monitorLoading' = TRUE
            /\ IF mgrThread = "Running" /\ ~mgrStopping
               THEN /\ refreshing' = TRUE
                    /\ pendingBattery' = TRUE
                    /\ UNCHANGED wakeHandle
               ELSE /\ UNCHANGED <<refreshing, pendingBattery>>
                    /\ IF ~FixWakeCloseRace /\ wakeHandle = "Closed"
                       THEN wakeHandle' = "UseAfterClose"
                       ELSE UNCHANGED wakeHandle
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   mgrThread, arrivals, refreshSignalQueued,
                   monitorAlive, openCollections, rescanPhase, newEpOpened,
                   colEvent, colWriteEvent, colReadPending>>

WorkerCompleteBatteryTask ==
    /\ mgrThread = "Running"
    /\ ~mgrStopping
    /\ refreshing
    /\ pendingBattery
    /\ pendingBattery' = FALSE
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   mgrThread, wakeHandle, arrivals, refreshing,
                   refreshSignalQueued, monitorAlive, monitorLoading,
                   openCollections, rescanPhase, newEpOpened, colEvent,
                   colWriteEvent, colReadPending>>

WorkerFinishRefresh ==
    /\ mgrThread = "Running"
    /\ ~mgrStopping
    /\ refreshing
    /\ ~pendingBattery
    /\ refreshing' = FALSE
    /\ refreshSignalQueued' = TRUE
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   mgrThread, wakeHandle, arrivals, pendingBattery,
                   monitorAlive, monitorLoading, openCollections, rescanPhase,
                   newEpOpened, colEvent, colWriteEvent, colReadPending>>

MonitorReceiveRefreshFinished ==
    /\ refreshSignalQueued
    /\ refreshSignalQueued' = FALSE
    /\ IF monitorAlive /\ monitorLoading
       THEN monitorLoading' = FALSE
       ELSE UNCHANGED monitorLoading
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   mgrThread, wakeHandle, arrivals, refreshing, pendingBattery,
                   monitorAlive, openCollections, rescanPhase, newEpOpened,
                   colEvent, colWriteEvent, colReadPending>>

(* --- 4. _rescan() MAX_COLLECTIONS cap (LOGI-004) --- *)

(* First endpoint already registered with MaxCollections - 1 = 1 open collection. *)
RescanSeedExistingEndpoint ==
    /\ mgrThread = "Running"
    /\ ~mgrStopping
    /\ rescanPhase = "Idle"
    /\ openCollections = 0
    /\ openCollections' = MaxCollections - 1
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   mgrThread, wakeHandle, arrivals, refreshing, pendingBattery,
                   refreshSignalQueued, monitorAlive, monitorLoading,
                   rescanPhase, newEpOpened, colEvent, colWriteEvent,
                   colReadPending>>

RescanBeginNewEndpoint ==
    /\ mgrThread = "Running"
    /\ ~mgrStopping
    /\ rescanPhase = "Idle"
    /\ openCollections = MaxCollections - 1
    /\ rescanPhase' = "NewEpOpening"
    /\ newEpOpened' = 0
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   mgrThread, wakeHandle, arrivals, refreshing, pendingBattery,
                   refreshSignalQueued, monitorAlive, monitorLoading,
                   openCollections, colEvent, colWriteEvent, colReadPending>>

(* Inner loop opens up to 2 collections on the new endpoint not yet in self._endpoints. *)
RescanOpenNewEpCollection ==
    /\ mgrThread = "Running"
    /\ ~mgrStopping
    /\ rescanPhase = "NewEpOpening"
    /\ newEpOpened < 2
    /\ IF FixRescanCollectionCap
       THEN (openCollections + newEpOpened) < MaxCollections
       ELSE openCollections < MaxCollections
    /\ newEpOpened' = newEpOpened + 1
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   mgrThread, wakeHandle, arrivals, refreshing, pendingBattery,
                   refreshSignalQueued, monitorAlive, monitorLoading,
                   openCollections, rescanPhase, colEvent, colWriteEvent,
                   colReadPending>>

(* Inserts new endpoint into self._endpoints once loop finishes. *)
RescanCommitNewEndpoint ==
    /\ mgrThread = "Running"
    /\ ~mgrStopping
    /\ rescanPhase = "NewEpOpening"
    /\ newEpOpened > 0
    /\ (IF FixRescanCollectionCap
        THEN (openCollections + newEpOpened) >= MaxCollections
        ELSE newEpOpened = 2)
    /\ openCollections' = openCollections + newEpOpened
    /\ rescanPhase' = "Idle"
    /\ newEpOpened' = 0
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   mgrThread, wakeHandle, arrivals, refreshing, pendingBattery,
                   refreshSignalQueued, monitorAlive, monitorLoading,
                   colEvent, colWriteEvent, colReadPending>>

(* --- 5. Collection.open() CreateEvent NULL check & write() (LOGI-005) --- *)

CollectionOpen(readEvtOk, writeEvtOk) ==
    /\ mgrThread = "Running"
    /\ ~mgrStopping
    /\ colEvent \in {"None", "Closed"}
    /\ IF readEvtOk /\ writeEvtOk
       THEN /\ colEvent' = "Open"
            /\ colWriteEvent' = "Open"
            /\ colReadPending' = TRUE
       ELSE IF FixCreateEventNullCheck
            THEN /\ colEvent' = "Closed"
                 /\ colWriteEvent' = "Closed"
                 /\ colReadPending' = FALSE
            ELSE /\ colEvent' = IF readEvtOk THEN "Open" ELSE "NULL"
                 /\ colWriteEvent' = IF writeEvtOk THEN "Open" ELSE "NULL"
                 /\ colReadPending' = TRUE
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   mgrThread, wakeHandle, arrivals, refreshing, pendingBattery,
                   refreshSignalQueued, monitorAlive, monitorLoading,
                   openCollections, rescanPhase, newEpOpened>>

CollectionWrite ==
    /\ mgrThread = "Running"
    /\ ~mgrStopping
    /\ colEvent /= "None"
    /\ colEvent /= "Closed"
    /\ UNCHANGED <<gen, instance, users, quitConns, appQuit, mgrStopping, stopPc,
                   mgrThread, wakeHandle, arrivals, refreshing, pendingBattery,
                   refreshSignalQueued, monitorAlive, monitorLoading,
                   openCollections, rescanPhase, newEpOpened, colEvent,
                   colWriteEvent, colReadPending>>

(* Terminal quiescent stutter so TLC does not report normal shutdown as deadlock. *)
Quiescent ==
    /\ (appQuit \/ gen = MaxGen)
    /\ mgrThread = "Exited"
    /\ ~refreshSignalQueued
    /\ ~monitorLoading
    /\ stopPc = "Idle"
    /\ UNCHANGED vars

Next ==
    \/ \E ok \in BOOLEAN : Acquire(ok)
    \/ WorkerStart
    \/ MonitorRelease
    \/ AppAboutToQuit
    \/ StopSignalWake
    \/ WorkerExitLoop
    \/ WorkerException
    \/ ArrivalCallbackFire
    \/ WorkerFinallyCloseArrivals
    \/ WorkerFinallyCloseWake
    \/ MonitorRefresh
    \/ WorkerCompleteBatteryTask
    \/ WorkerFinishRefresh
    \/ MonitorReceiveRefreshFinished
    \/ RescanSeedExistingEndpoint
    \/ RescanBeginNewEndpoint
    \/ RescanOpenNewEpCollection
    \/ RescanCommitNewEndpoint
    \/ \E r \in BOOLEAN, w \in BOOLEAN : CollectionOpen(r, w)
    \/ CollectionWrite
    \/ Quiescent

Fairness ==
    /\ WF_vars(WorkerExitLoop)
    /\ WF_vars(WorkerFinallyCloseArrivals)
    /\ WF_vars(WorkerFinallyCloseWake)
    /\ WF_vars(WorkerCompleteBatteryTask)
    /\ WF_vars(WorkerFinishRefresh)
    /\ WF_vars(MonitorReceiveRefreshFinished)

Spec == Init /\ [][Next]_vars /\ Fairness

(* --- Safety Invariants (over real domain state) --- *)

InvNoWakeUseAfterClose == wakeHandle /= "UseAfterClose"
InvNoStaleInstanceAfterQuit == appQuit => instance = 0
InvNoQuitSignalLeak == quitConns = IF instance = 0 THEN 0 ELSE 1
InvWithinCollectionCap == openCollections <= MaxCollections
InvNoNullEventHazard ==
    /\ wakeHandle /= "NULL"
    /\ colEvent /= "NULL"
    /\ colWriteEvent /= "NULL"

(* --- Liveness Property --- *)

PropRefreshTerminates == [](monitorLoading => <> ~monitorLoading)

=============================================================================
