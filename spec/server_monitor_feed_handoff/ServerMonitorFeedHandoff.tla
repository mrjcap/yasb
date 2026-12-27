------------------------ MODULE ServerMonitorFeedHandoff ------------------------
(*
 * Formal model of ServerMonitor multi-widget CRUD, shared ServerCheckFeed
 * handoff via continue_from(), worker-dispatch rollback, and atomic JSON
 * persistence for SavedServers and SavedCities.
 *
 * REFINEMENT MAPPING:
 *   savedSet      <-> ServerCheckFeed.key.servers (subset of {1, 2})
 *   oldStatuses   <-> previous ServerCheckFeed.statuses keys captured by caller
 *   feedStatuses  <-> active ServerCheckFeed.statuses keys (subset of {1, 2})
 *   feedFreshS2   <-> TRUE once new feed populated fresh status for server 2
 *   feedLoading   <-> ServerCheckFeed.loading
 *   workerAlive   <-> worker thread actually scheduled by run_in_worker
 *   w2Pending     <-> second ServerChecks widget awaiting SavedServers.changed
 *   diskState     <-> "clean" | "corrupt" (on-disk servers.json / cities.json)
 *   lastEvent     <-> observable transition event
 *)

EXTENDS FiniteSets

CONSTANTS
    FilterRemovedStatuses,
    GuardSecondWidgetHandoff,
    WorkerErrorRollback,
    AtomicPersistence

VARIABLES
    savedSet,
    oldStatuses,
    feedStatuses,
    feedFreshS2,
    feedLoading,
    workerAlive,
    w2Pending,
    diskState,
    lastEvent

vars == <<
    savedSet, oldStatuses, feedStatuses, feedFreshS2, feedLoading,
    workerAlive, w2Pending, diskState, lastEvent
>>

Servers == {1, 2}

TypeOK ==
    /\ savedSet \subseteq Servers
    /\ oldStatuses \subseteq Servers
    /\ feedStatuses \subseteq Servers
    /\ feedFreshS2 \in BOOLEAN
    /\ feedLoading \in BOOLEAN
    /\ workerAlive \in BOOLEAN
    /\ w2Pending \in BOOLEAN
    /\ diskState \in {"clean", "corrupt"}
    /\ lastEvent \in {
        "INIT", "POPULATE_S1", "ADD_S2_W1_HANDOFF", "REMOVE_S1_W1_HANDOFF",
        "W2_SKIPPED_HANDOFF", "W2_OVERWROTE_INFLIGHT", "W2_CLOBBERED_FRESH",
        "WORKER_FINISH", "WORKER_DISPATCH_CRASH", "SAVE_DISK_CRASH", "RESET"
       }

Init ==
    /\ savedSet = {1}
    /\ oldStatuses = {}
    /\ feedStatuses = {}
    /\ feedFreshS2 = FALSE
    /\ feedLoading = FALSE
    /\ workerAlive = FALSE
    /\ w2Pending = FALSE
    /\ diskState = "clean"
    /\ lastEvent = "INIT"

(* Initial feed finishes checking server 1 *)
PopulateS1 ==
    /\ savedSet = {1}
    /\ feedStatuses = {}
    /\ ~feedLoading
    /\ ~w2Pending
    /\ diskState = "clean"
    /\ feedStatuses' = {1}
    /\ lastEvent' = "POPULATE_S1"
    /\ UNCHANGED <<savedSet, oldStatuses, feedFreshS2, feedLoading, workerAlive, w2Pending, diskState>>

(* User adds server 2 in popup: Widget 1 transitions to new feed {1, 2} and queues Widget 2 *)
AddS2Widget1Handoff ==
    /\ savedSet = {1}
    /\ feedStatuses = {1}
    /\ ~feedLoading
    /\ ~w2Pending
    /\ diskState = "clean"
    /\ savedSet' = {1, 2}
    /\ oldStatuses' = feedStatuses
    /\ feedStatuses' = {1}
    /\ feedFreshS2' = FALSE
    /\ feedLoading' = TRUE
    /\ workerAlive' = TRUE
    /\ w2Pending' = TRUE
    /\ lastEvent' = "ADD_S2_W1_HANDOFF"
    /\ UNCHANGED <<diskState>>

(* User removes server 1 while {1, 2} has statuses: Widget 1 creates new feed {2} *)
RemoveS1Widget1Handoff ==
    /\ savedSet = {1, 2}
    /\ feedStatuses = {1, 2}
    /\ ~feedLoading
    /\ ~w2Pending
    /\ diskState = "clean"
    /\ savedSet' = {2}
    /\ oldStatuses' = feedStatuses
    /\ feedStatuses' = IF FilterRemovedStatuses THEN (feedStatuses \cap {2}) ELSE feedStatuses
    /\ feedFreshS2' = FALSE
    /\ feedLoading' = FALSE
    /\ workerAlive' = FALSE
    /\ w2Pending' = FALSE
    /\ lastEvent' = "REMOVE_S1_W1_HANDOFF"
    /\ UNCHANGED <<diskState>>

(* Worker completes check of server 2 on the shared feed *)
WorkerFinish ==
    /\ feedLoading
    /\ workerAlive
    /\ savedSet = {1, 2}
    /\ feedStatuses' = {1, 2}
    /\ feedFreshS2' = TRUE
    /\ feedLoading' = FALSE
    /\ workerAlive' = FALSE
    /\ lastEvent' = "WORKER_FINISH"
    /\ UNCHANGED <<savedSet, oldStatuses, w2Pending, diskState>>

(* run_in_worker raises while starting the check *)
WorkerDispatchCrash ==
    /\ feedLoading
    /\ workerAlive
    /\ workerAlive' = FALSE
    /\ feedLoading' = IF WorkerErrorRollback THEN FALSE ELSE TRUE
    /\ lastEvent' = "WORKER_DISPATCH_CRASH"
    /\ UNCHANGED <<savedSet, oldStatuses, feedStatuses, feedFreshS2, w2Pending, diskState>>

(* Widget 2 receives SavedServers.changed and joins the already-running/populated shared feed *)
Widget2LateHandoff ==
    /\ w2Pending
    /\ savedSet = {1, 2}
    /\ w2Pending' = FALSE
    /\ IF GuardSecondWidgetHandoff
       THEN (/\ UNCHANGED <<feedStatuses, feedFreshS2>>
             /\ lastEvent' = "W2_SKIPPED_HANDOFF")
       ELSE (/\ feedStatuses' = oldStatuses
             /\ lastEvent' = IF feedFreshS2 THEN "W2_CLOBBERED_FRESH" ELSE "W2_OVERWROTE_INFLIGHT"
             /\ feedFreshS2' = FALSE)
    /\ UNCHANGED <<savedSet, oldStatuses, feedLoading, workerAlive, diskState>>

(* Crash mid-save of servers.json / cities.json *)
SaveDiskCrash ==
    /\ ~feedLoading
    /\ ~w2Pending
    /\ diskState = "clean"
    /\ savedSet = {1}
    /\ feedStatuses = {1}
    /\ diskState' = IF AtomicPersistence THEN "clean" ELSE "corrupt"
    /\ lastEvent' = "SAVE_DISK_CRASH"
    /\ UNCHANGED <<savedSet, oldStatuses, feedStatuses, feedFreshS2, feedLoading, workerAlive, w2Pending>>

(* Clean cyclic reset from any quiescent non-initial state (no Stutter self-loop) *)
ResetCycle ==
    /\ ~feedLoading
    /\ ~w2Pending
    /\ ~(savedSet = {1} /\ feedStatuses = {} /\ diskState = "clean")
    /\ savedSet' = {1}
    /\ oldStatuses' = {}
    /\ feedStatuses' = {}
    /\ feedFreshS2' = FALSE
    /\ feedLoading' = FALSE
    /\ workerAlive' = FALSE
    /\ w2Pending' = FALSE
    /\ diskState' = "clean"
    /\ lastEvent' = "RESET"

Next ==
    \/ PopulateS1
    \/ AddS2Widget1Handoff
    \/ RemoveS1Widget1Handoff
    \/ WorkerFinish
    \/ WorkerDispatchCrash
    \/ Widget2LateHandoff
    \/ SaveDiskCrash
    \/ ResetCycle

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(PopulateS1)
    /\ WF_vars(WorkerFinish)
    /\ WF_vars(Widget2LateHandoff)
    /\ WF_vars(ResetCycle)

(* --- Safety Invariants --- *)

(* No feed retains status entries for servers outside its own key *)
NoStaleRemovedStatus ==
    feedStatuses \subseteq savedSet

(* Second widget joining an already-populated shared feed never wipes fresh results *)
NoFreshResultClobbered ==
    lastEvent /= "W2_CLOBBERED_FRESH"

(* A worker dispatch crash never leaves loading stuck TRUE with no live worker *)
NoLoadingStuckAfterWorkerCrash ==
    feedLoading => workerAlive

(* Mid-save crash never leaves corrupt JSON on disk *)
DiskAlwaysValidJson ==
    diskState = "clean"

(* --- Temporal Liveness --- *)

EventuallyChecksSettled ==
    [](feedLoading => <>~feedLoading)

=============================================================================
