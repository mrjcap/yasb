--------------------------- MODULE QuickLaunchCore ---------------------------
(*
  Formal specification for Quick Launch core service, worker, and search UI:
    - src/core/services/quick_launch/service.py   (QuickLaunchService)
    - src/core/services/quick_launch/workers.py   (QueryWorker)
    - src/core/services/quick_launch/search.py    (QuickLaunchSearch, ResultModel)
    - src/core/services/quick_launch/base_provider.py (BaseProvider lifecycle hooks)

  Models:
    - Multiple QuickLaunchSearch instances (multi-monitor bars) sharing the
      singleton QuickLaunchService.
    - Provider configuration reload (configure_providers) retiring generation g
      and installing generation g+1.
    - Persistent single-thread QueryWorker with per-query cancellation Events,
      pending slot replacement, sequential provider iteration, and the TOCTOU
      window between `if not cancel_event.is_set():` and `finished.emit(...)`.
    - Qt QueuedConnection delivery from QueryWorker.finished to
      QuickLaunchService._on_query_finished and down to QuickLaunchSearch._receive.
    - Service shutdown (_stop_workers) and worker drain.

  Parameterized code guards (all TRUE in post-fix QuickLaunchCore.cfg):
    - GuardCancelOnReconfigure: service.py configure_providers() cancels the
      worker query before shutting down old providers.
    - GuardNotifyCancel: service.py tracks _active_query_id and emits
      query_cancelled(qid) so superseded/cancelled/stopped searches exit loading.
    - GuardScopedCancel: search.py deactivate() / empty home-page search pass
      self._pending to service.cancel(query_id) so one popup never cancels
      another search instance's active query.
    - GuardSuppressAfterStop: service.py _on_query_finished() drops emissions
      after _stop_workers() sets _stopped = TRUE.
    - GuardQueryIdFilter: existing guard in search.py _receive() ignoring
      query_id != self._pending.
    - GuardSnapshotProviders: existing guard in service.py async_query()
      passing list(self._providers) snapshot to QueryWorker.submit().
    - GuardStopProvidersOnStop: service.py _stop_workers() shuts down providers.
    - GuardPinRetiringQueryWorker: service.py _stop_workers() retains retiring
      worker in _retiring_query_workers until worker.finished fires.

  REFINEMENT MAPPING:
    Variables -> Source state (verified against repo HEAD):
      - svcStopped        : QuickLaunchService._stopped (src/core/services/quick_launch/service.py:121,129,216,236)
      - providersStopped  : Provider shutdown completion in _stop_workers() (service.py:150-156)
      - svcGen, retiredGens : Logical generation across configure_providers() (service.py:172-200)
      - nextQid, activeQid : QuickLaunchService._active_query_id & monotonic query_id (service.py:120,130-131,218-239)
      - wShutdown         : QueryWorker._shutdown (src/core/services/quick_launch/workers.py:26,49,66-68)
      - wExited           : QueryWorker thread exit after _process_queue() returns (workers.py:56-77)
      - wThreadState      : QueryWorker OS/QThread lifecycle ("Running" | "Exited" | "DestroyedWhileRunning")
                            modeling QThread GC/destruction vs _retiring_query_workers pinning (service.py:45,52-55,144-149)
      - wRetiringPinned   : Membership in module-level _retiring_query_workers (service.py:45,52-55,144-149)
      - wPending          : QueryWorker._pending tuple & cancel_event (workers.py:24,28-40,70-75)
      - wActive           : QueryWorker._run_query() state, _active_cancel, provider index, cancel check
                            (workers.py:74-119)
      - finishedQueue     : Qt QueuedConnection delivery queue from worker.finished to _on_query_finished
                            (workers.py:101,114,118; service.py:235-240)
      - searches          : QuickLaunchSearch._pending & last delivered query_id
                            (src/core/services/quick_launch/search.py:121,207-214,237-249,341-348)
      - retiredCallFault, retiredResultFault, staleOverwriteFault, emitAfterStopFault,
        crossCancelFault, tornIterFault : Transition-witness flags for cross-actor protocol faults
    Atomic actions -> Source ranges:
      - SearchSubmit      : search() -> async_query() -> QueryWorker.submit() under worker lock
                            (search.py:201-210; service.py:212-223; workers.py:35-42)
      - SearchDeactivate  : deactivate() / empty search() -> service.cancel()
                            (search.py:211-216,341-348; service.py:225-234)
      - Reconfigure       : configure_providers() retiring old providers (service.py:172-200)
      - WorkerDequeue     : _process_queue() under worker condition lock (workers.py:61-77)
      - WorkerStepProvider / WorkerEmit : _run_query() iteration & finished.emit() (workers.py:82-119)
      - DeliverFinished   : _on_query_finished() -> _receive() on GUI thread (service.py:235-240; search.py:244-255)
      - ServiceStop       : _stop_workers() on aboutToQuit (service.py:128-160)
      - RetireQueryWorker : _retire_query_worker() on worker.finished (service.py:52-56,147-149)
    External boundary assumptions (verified empirically by tests/fv/test_ql_core_fv.py):
      - Individual provider get_results() implementations are abstracted to bounded steps (idx 1..2).
      - Qt QueuedConnection delivers messages asynchronously; ordering/drop across stop is modeled via finishedQueue.
      - QThread.wait(2000) timeout outcome is modeled nondeterministically by interleaving ServiceStop before WorkerDequeue exit.
*)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Searches,
    MaxQueries,
    MaxGenerations,
    GuardCancelOnReconfigure,
    GuardNotifyCancel,
    GuardScopedCancel,
    GuardSuppressAfterStop,
    GuardQueryIdFilter,
    GuardSnapshotProviders,
    GuardStopProvidersOnStop,
    GuardPinRetiringQueryWorker

VARIABLES
    svcStopped,
    providersStopped,
    svcGen,
    retiredGens,
    nextQid,
    activeQid,
    wShutdown,
    wExited,
    wThreadState,
    wRetiringPinned,
    wPending,
    wActive,
    finishedQueue,
    searches,
    retiredCallFault,
    retiredResultFault,
    staleOverwriteFault,
    emitAfterStopFault,
    crossCancelFault,
    tornIterFault

vars == <<
    svcStopped, providersStopped, svcGen, retiredGens, nextQid, activeQid,
    wShutdown, wExited, wThreadState, wRetiringPinned, wPending, wActive, finishedQueue, searches,
    retiredCallFault, retiredResultFault, staleOverwriteFault,
    emitAfterStopFault, crossCancelFault, tornIterFault
>>

Qids == 0..MaxQueries
NonZeroQids == 1..MaxQueries
Gens == 1..MaxGenerations
Msgs == [qid: NonZeroQids, gen: Gens]

NonePending == [qid |-> 0, gen |-> 1, cancelled |-> FALSE]
IdleActive == [qid |-> 0, gen |-> 1, cancelled |-> FALSE, idx |-> 0, phase |-> "Idle"]
EmptySearch == [pending |-> 0, lastQid |-> 0]

ClearMatchingPending(srchs, qid) ==
    [s \in Searches |->
        IF qid /= 0 /\ srchs[s].pending = qid
        THEN [srchs[s] EXCEPT !.pending = 0]
        ELSE srchs[s]]

ClearOtherMatchingPending(srchs, owner, qid) ==
    [s \in Searches |->
        IF s /= owner /\ qid /= 0 /\ srchs[s].pending = qid
        THEN [srchs[s] EXCEPT !.pending = 0]
        ELSE srchs[s]]

TypeOK ==
    /\ svcStopped \in BOOLEAN
    /\ providersStopped \in BOOLEAN
    /\ svcGen \in Gens
    /\ retiredGens \subseteq Gens
    /\ nextQid \in 1..(MaxQueries + 1)
    /\ activeQid \in Qids
    /\ wShutdown \in BOOLEAN
    /\ wExited \in BOOLEAN
    /\ wThreadState \in {"Running", "Exited", "DestroyedWhileRunning"}
    /\ wRetiringPinned \in BOOLEAN
    /\ wPending \in [qid: Qids, gen: Gens, cancelled: BOOLEAN]
    /\ wActive \in [qid: Qids, gen: Gens, cancelled: BOOLEAN, idx: 0..2,
                    phase: {"Idle", "Running", "PassedCancelCheck"}]
    /\ finishedQueue \subseteq Msgs
    /\ searches \in [Searches -> [pending: Qids, lastQid: Qids]]
    /\ retiredCallFault \in BOOLEAN
    /\ retiredResultFault \in BOOLEAN
    /\ staleOverwriteFault \in BOOLEAN
    /\ emitAfterStopFault \in BOOLEAN
    /\ crossCancelFault \in BOOLEAN
    /\ tornIterFault \in BOOLEAN

Init ==
    /\ svcStopped = FALSE
    /\ providersStopped = FALSE
    /\ svcGen = 1
    /\ retiredGens = {}
    /\ nextQid = 1
    /\ activeQid = 0
    /\ wShutdown = FALSE
    /\ wExited = FALSE
    /\ wThreadState = "Running"
    /\ wRetiringPinned = FALSE
    /\ wPending = NonePending
    /\ wActive = IdleActive
    /\ finishedQueue = {}
    /\ searches = [s \in Searches |-> EmptySearch]
    /\ retiredCallFault = FALSE
    /\ retiredResultFault = FALSE
    /\ staleOverwriteFault = FALSE
    /\ emitAfterStopFault = FALSE
    /\ crossCancelFault = FALSE
    /\ tornIterFault = FALSE

(* QuickLaunchSearch.search(text) -> QuickLaunchService.async_query(text) *)
SearchSubmit(s) ==
    /\ ~svcStopped
    /\ nextQid <= MaxQueries
    /\ LET qid == nextQid
           prevActive == activeQid
       IN
        /\ nextQid' = nextQid + 1
        /\ activeQid' = qid
        /\ searches' =
            IF GuardNotifyCancel
            THEN [ClearOtherMatchingPending(searches, s, prevActive) EXCEPT ![s].pending = qid]
            ELSE [searches EXCEPT ![s].pending = qid]
        /\ IF wShutdown
           THEN UNCHANGED <<wActive, wPending>>
           ELSE
            /\ wActive' = IF wActive.qid /= 0
                          THEN [wActive EXCEPT !.cancelled = TRUE]
                          ELSE wActive
            /\ wPending' = [qid |-> qid, gen |-> svcGen, cancelled |-> FALSE]
        /\ UNCHANGED <<
               svcStopped, providersStopped, svcGen, retiredGens, wShutdown, wExited, wThreadState, wRetiringPinned, finishedQueue,
               retiredCallFault, retiredResultFault, staleOverwriteFault,
               emitAfterStopFault, crossCancelFault, tornIterFault
           >>

(* QuickLaunchSearch.deactivate() or empty home-page search() -> service.cancel(...) *)
SearchDeactivate(s) ==
    /\ ~svcStopped
    /\ (searches[s].pending /= 0 \/ activeQid /= 0)
    /\ LET myPending == searches[s].pending
           cancelsWorker == IF GuardScopedCancel
                            THEN myPending /= 0 /\ myPending = activeQid
                            ELSE TRUE
           wrongCancel == (~GuardScopedCancel) /\ activeQid /= 0 /\ activeQid /= myPending
       IN
        /\ crossCancelFault' = (crossCancelFault \/ wrongCancel)
        /\ IF cancelsWorker
           THEN
            /\ LET prevActive == activeQid
               IN
                /\ activeQid' = 0
                /\ searches' =
                    IF GuardNotifyCancel
                    THEN [ClearMatchingPending(searches, prevActive) EXCEPT ![s].pending = 0]
                    ELSE [searches EXCEPT ![s].pending = 0]
            /\ wActive' = IF wActive.qid /= 0
                          THEN [wActive EXCEPT !.cancelled = TRUE]
                          ELSE wActive
            /\ wPending' = NonePending
           ELSE
            /\ searches' = [searches EXCEPT ![s].pending = 0]
            /\ UNCHANGED <<activeQid, wActive, wPending>>
        /\ UNCHANGED <<
               svcStopped, providersStopped, svcGen, retiredGens, nextQid, wShutdown, wExited, wThreadState, wRetiringPinned,
               finishedQueue, retiredCallFault, retiredResultFault,
               staleOverwriteFault, emitAfterStopFault, tornIterFault
           >>

(* QuickLaunchService.configure_providers(new_config) *)
Reconfigure ==
    /\ ~svcStopped
    /\ svcGen < MaxGenerations
    /\ retiredGens' = retiredGens \cup {svcGen}
    /\ svcGen' = svcGen + 1
    /\ tornIterFault' =
        (tornIterFault \/ ((~GuardSnapshotProviders) /\ (wActive.qid /= 0 \/ wPending.qid /= 0)))
    /\ IF GuardCancelOnReconfigure
       THEN
        /\ LET prevActive == activeQid
           IN
            /\ activeQid' = 0
            /\ searches' =
                IF GuardNotifyCancel
                THEN ClearMatchingPending(searches, prevActive)
                ELSE searches
        /\ wActive' = IF wActive.qid /= 0
                      THEN [wActive EXCEPT !.cancelled = TRUE]
                      ELSE wActive
        /\ wPending' = NonePending
       ELSE
        /\ UNCHANGED <<activeQid, searches, wActive, wPending>>
    /\ UNCHANGED <<
           svcStopped, providersStopped, nextQid, wShutdown, wExited, wThreadState, wRetiringPinned, finishedQueue,
           retiredCallFault, retiredResultFault, staleOverwriteFault,
           emitAfterStopFault, crossCancelFault
       >>

(* QueryWorker._process_queue() waiting loop wakes up *)
WorkerDequeue ==
    /\ ~wExited
    /\ wActive.qid = 0
    /\ (wShutdown \/ wPending.qid /= 0)
    /\ IF wShutdown
       THEN
        /\ wExited' = TRUE
        /\ wThreadState' = IF wThreadState = "Running" THEN "Exited" ELSE wThreadState
        /\ wPending' = NonePending
        /\ UNCHANGED wActive
       ELSE
        /\ wActive' = [
               qid |-> wPending.qid,
               gen |-> wPending.gen,
               cancelled |-> wPending.cancelled,
               idx |-> 1,
               phase |-> "Running"
           ]
        /\ wPending' = NonePending
        /\ UNCHANGED <<wExited, wThreadState>>
    /\ UNCHANGED <<
           svcStopped, providersStopped, svcGen, retiredGens, nextQid, activeQid,
           wShutdown, wRetiringPinned, finishedQueue, searches,
           retiredCallFault, retiredResultFault, staleOverwriteFault,
           emitAfterStopFault, crossCancelFault, tornIterFault
       >>

(* QueryWorker._run_query() executing provider 1, provider 2, and cancel_event check *)
WorkerStepProvider ==
    /\ ~wExited
    /\ wActive.qid /= 0
    /\ wActive.phase = "Running"
    /\ IF wActive.cancelled
       THEN
        /\ wActive' = IdleActive
        /\ UNCHANGED retiredCallFault
       ELSE
        /\ retiredCallFault' = (retiredCallFault \/ (wActive.gen \in retiredGens))
        /\ IF wActive.idx = 1
           THEN wActive' = [wActive EXCEPT !.idx = 2]
           ELSE wActive' = [wActive EXCEPT !.phase = "PassedCancelCheck"]
    /\ UNCHANGED <<
           svcStopped, providersStopped, svcGen, retiredGens, nextQid, activeQid,
           wShutdown, wExited, wThreadState, wRetiringPinned, wPending, finishedQueue, searches,
           retiredResultFault, staleOverwriteFault, emitAfterStopFault,
           crossCancelFault, tornIterFault
       >>

(* QueryWorker._run_query() finished.emit(query_id, results) after cancel check *)
WorkerEmit ==
    /\ ~wExited
    /\ wActive.qid /= 0
    /\ wActive.phase = "PassedCancelCheck"
    /\ finishedQueue' = finishedQueue \cup {[qid |-> wActive.qid, gen |-> wActive.gen]}
    /\ wActive' = IdleActive
    /\ UNCHANGED <<
           svcStopped, providersStopped, svcGen, retiredGens, nextQid, activeQid,
           wShutdown, wExited, wThreadState, wRetiringPinned, wPending, searches,
           retiredCallFault, retiredResultFault, staleOverwriteFault,
           emitAfterStopFault, crossCancelFault, tornIterFault
       >>

(* QuickLaunchService._on_query_finished -> QuickLaunchSearch._receive *)
DeliverFinished(msg) ==
    /\ msg \in finishedQueue
    /\ finishedQueue' = finishedQueue \ {msg}
    /\ IF svcStopped
       THEN
        /\ emitAfterStopFault' = (emitAfterStopFault \/ (~GuardSuppressAfterStop))
        /\ UNCHANGED <<
               activeQid, searches, retiredResultFault, staleOverwriteFault
           >>
       ELSE
        /\ emitAfterStopFault' = emitAfterStopFault
        /\ activeQid' = IF activeQid = msg.qid THEN 0 ELSE activeQid
        /\ LET Accepts(s) == IF GuardQueryIdFilter
                             THEN searches[s].pending = msg.qid
                             ELSE TRUE
               BadStale == \E s \in Searches : Accepts(s) /\ msg.qid < searches[s].lastQid
               BadRetired == \E s \in Searches : Accepts(s) /\ msg.gen \in retiredGens
           IN
            /\ staleOverwriteFault' = (staleOverwriteFault \/ BadStale)
            /\ retiredResultFault' = (retiredResultFault \/ BadRetired)
            /\ searches' = [s \in Searches |->
                IF Accepts(s)
                THEN [pending |-> IF searches[s].pending = msg.qid THEN 0 ELSE searches[s].pending,
                      lastQid |-> IF msg.qid > searches[s].lastQid THEN msg.qid ELSE searches[s].lastQid]
                ELSE searches[s]]
    /\ UNCHANGED <<
           svcStopped, providersStopped, svcGen, retiredGens, nextQid, wShutdown, wExited, wThreadState, wRetiringPinned,
           wPending, wActive, retiredCallFault, crossCancelFault, tornIterFault
       >>

(* QuickLaunchService._stop_workers() on QGuiApplication.aboutToQuit *)
ServiceStop ==
    /\ ~svcStopped
    /\ svcStopped' = TRUE
    /\ providersStopped' = GuardStopProvidersOnStop
    /\ wShutdown' = TRUE
    /\ wActive' = IF wActive.qid /= 0
                  THEN [wActive EXCEPT !.cancelled = TRUE]
                  ELSE wActive
    /\ wPending' = NonePending
    /\ IF ~wExited
       THEN IF GuardPinRetiringQueryWorker
            THEN /\ wRetiringPinned' = TRUE
                 /\ UNCHANGED wThreadState
            ELSE /\ wRetiringPinned' = FALSE
                 /\ wThreadState' = "DestroyedWhileRunning"
       ELSE /\ wRetiringPinned' = FALSE
            /\ UNCHANGED wThreadState
    /\ IF GuardNotifyCancel
       THEN
        /\ activeQid' = 0
        /\ searches' = ClearMatchingPending(searches, activeQid)
       ELSE
        /\ UNCHANGED <<activeQid, searches>>
    /\ UNCHANGED <<
           svcGen, retiredGens, nextQid, wExited, finishedQueue,
           retiredCallFault, retiredResultFault, staleOverwriteFault,
           emitAfterStopFault, crossCancelFault, tornIterFault
       >>

(* _retire_query_worker() connected to worker.finished after wait(2000) timed out *)
RetireQueryWorker ==
    /\ wRetiringPinned
    /\ wExited
    /\ wRetiringPinned' = FALSE
    /\ UNCHANGED <<
           svcStopped, providersStopped, svcGen, retiredGens, nextQid, activeQid,
           wShutdown, wExited, wThreadState, wPending, wActive, finishedQueue, searches,
           retiredCallFault, retiredResultFault, staleOverwriteFault,
           emitAfterStopFault, crossCancelFault, tornIterFault
       >>

(* Genuine terminal stutter once service has stopped, worker exited, retiring cleared, and emits drained *)
DoneStutter ==
    /\ svcStopped
    /\ wExited
    /\ ~wRetiringPinned
    /\ finishedQueue = {}
    /\ UNCHANGED vars

Next ==
    \/ \E s \in Searches : SearchSubmit(s)
    \/ \E s \in Searches : SearchDeactivate(s)
    \/ Reconfigure
    \/ WorkerDequeue
    \/ WorkerStepProvider
    \/ WorkerEmit
    \/ \E m \in finishedQueue : DeliverFinished(m)
    \/ ServiceStop
    \/ RetireQueryWorker
    \/ DoneStutter

Fairness ==
    /\ WF_vars(WorkerDequeue)
    /\ WF_vars(WorkerStepProvider)
    /\ WF_vars(WorkerEmit)
    /\ WF_vars(\E m \in finishedQueue : DeliverFinished(m))
    /\ WF_vars(RetireQueryWorker)

Spec == Init /\ [][Next]_vars /\ Fairness

(* Safety invariants *)
NoRetiredProviderCallInv == ~retiredCallFault
NoRetiredResultAcceptedInv == ~retiredResultFault
NoStaleOverwriteInv == ~staleOverwriteFault
NoEmitAfterStopInv == ~emitAfterStopFault
NoCrossInstanceCancelInv == ~crossCancelFault
NoTornIterationInv == ~tornIterFault
NoDestroyRunningWorkerInv == wThreadState /= "DestroyedWhileRunning"
ProvidersShutdownOnStopInv == svcStopped => providersStopped

(* Temporal liveness properties *)
EventualLoadingClears ==
    \A s \in Searches : [](searches[s].pending /= 0 => <>(searches[s].pending = 0))

EventualWorkerExit ==
    [](wShutdown => <> wExited)

EventualDrain ==
    [](svcStopped => <> (wExited /\ ~wRetiringPinned /\ finishedQueue = {}))

EventualRetiringDrained ==
    [](wRetiringPinned => <> ~wRetiringPinned)

=============================================================================
