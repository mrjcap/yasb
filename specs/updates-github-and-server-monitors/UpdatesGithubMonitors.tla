----------------------- MODULE UpdatesGithubMonitors -----------------------
(*
  Formal specification of concurrency, lifecycle, resource-cleanup, and
  shutdown invariants for:
    1. src/core/services/updates/{monitor.py, scoop.py, winget.py}
    2. src/core/services/github/{api.py, auth.py, notifications.py}
    3. src/core/services/server_monitor/service.py

  Reuses specs/_lib/AsyncAwait.tla for lifecycle state vocabulary.

  Parameterized code-guard constants (all TRUE in post-fix .cfg):
    - KeepCheckGenOnEvict         (UGS-001: monitor.py:106)
    - CleanupResourcesOnError     (UGS-002: scoop.py:76, UGS-003: winget.py:110)
    - RollbackOnThreadStartError  (UGS-004: github/api.py:260,313,389)
    - ReCheckAuthSessionAfterEmit (UGS-005: github/notifications.py:363)
    - ServerCheckStopAndRollback  (UGS-006: server_monitor/service.py:85)
    - GuardProfileSessionFence    (UGS-007: github/api.py:290-335 fetch_profile/_fetch_profile session+rejected fence & retry rollback)

  REFINEMENT MAPPING:
    Variables -> Source state (verified against repo HEAD):
      - updPhase, updAlive, updActiveCheckGen, updWorkers, updWaiters, updInstalling :
                                   SourceFeed._evicted, _active_check_gen, _check_waiters, _installing_sources
                                   (src/core/services/updates/monitor.py:75-153,177-246)
      - updLeakedResource, updErrInjected :
                                   Win32 Job Object / ConPTY handle cleanup witness & fault budget
                                   (scoop.py:41-120; winget.py:50-165)
      - ghTokenGen, ghFetchRunning, ghFetchWorker, ghFetchReqGen, ghSyncActive, ghSyncWorker, ghSyncGen,
        ghRejected, ghProfileOwner, ghProfileWorker, ghProfileReqGen, ghProfileReqLocked :
                                   GitHubDataManager._token_session, _fetch_running, _request,
                                   _syncing_read_counts, _syncing_mark_all_count, _rejected,
                                   _profile, _profile_request (src/core/services/github/api.py:55-345)
      - ghReadPreserved, ghErrInjected :
                                   Optimistic-read preservation flag & thread-start fault budget
      - oauthState, oauthStaleSave :
                                   GitHubNotifications._auth_session & authChanged re-entrancy witness
                                   (src/core/services/github/notifications.py:293-295,363-399)
      - smState, smLoading, smWorkerRunning, smPostStopSpawn, smErrInjected :
                                   ServerCheckFeed._stopped, loading, worker lifecycle
                                   (src/core/services/server_monitor/service.py:71-109)
    Atomic actions -> Source ranges:
      - UpdStartCheck / UpdCoalesceCheck / UpdEvictLastWaiter / UpdFinishCheck / UpdStartInstall / UpdFinishInstall :
                                   GUI-thread SourceFeed methods (monitor.py:94-153,177-246)
      - UpdSubprocessError       : Job Object / ConPTY failure finally-path (scoop.py:78-119; winget.py:123-163)
      - GhStartFetch / GhFinishFetch / GhFetchStartError / GhStartSync / GhFinishSync / GhSyncStartError / GhSwitchToken :
                                   GitHubDataManager methods under cls._lock (api.py:140-412)
      - OAuthStart / OAuthReceiveSuccessNormal / OAuthReceiveSuccessReentrant :
                                   signIn() & _receive_auth() (notifications.py:298-399)
      - SmStartFetch / SmFinishFetch / SmFetchEmitStops / SmFetchWorkerError / SmStop :
                                   ServerCheckFeed.fetch() / _receive() / _user_destroyed() (service.py:74-109)
    External boundary assumptions (verified empirically by tests/fv/test_updates_github_fv.py):
      - HTTPS API calls, OAuth device polling, and subprocess stdout/stderr are nondeterministic.
      - Win32 CreateJobObject/AssignProcessToJobObject/CloseHandle and ConPTY ClosePseudoConsole/CancelIoEx
        are abstracted to leak witness boolean updLeakedResource.
      - Thread.start() failure injection is bounded to 1 occurrence per subsystem slice.
*)

EXTENDS Naturals, FiniteSets, AsyncAwait

CONSTANTS
    KeepCheckGenOnEvict,
    CleanupResourcesOnError,
    RollbackOnThreadStartError,
    ReCheckAuthSessionAfterEmit,
    ServerCheckStopAndRollback,
    GuardProfileSessionFence

Feeds == {"f1", "f2"}
CheckGens == {1, 2}

VARIABLES
    (* --- Updates: SourceFeed + subprocess/Job/ConPTY --- *)
    updPhase,             \* "Alive" | "Done"
    updAlive,             \* [Feeds -> {"Alive", "Evicted"}]
    updActiveCheckGen,    \* 0 (none) or 1..2
    updWorkers,           \* SUBSET CheckGens (actually running check() threads)
    updWaiters,           \* SUBSET Feeds (feeds waiting for updActiveCheckGen)
    updInstalling,        \* BOOLEAN (cross-interval _installing_sources lock)
    updLeakedResource,    \* BOOLEAN (Job Object / ConPTY handle leak on error)
    updErrInjected,       \* BOOLEAN (bounds fault injection to keep state space finite)

    (* --- GitHub: GitHubDataManager + OAuth Device Flow --- *)
    ghTokenGen,           \* 1..2 (monotonic _token_session)
    ghFetchRunning,       \* BOOLEAN (_fetch_running)
    ghFetchWorker,        \* BOOLEAN (active fetch thread exists)
    ghFetchReqGen,        \* 0 (none) or 1..2 (token gen of in-flight fetch)
    ghSyncActive,         \* BOOLEAN (_syncing_read_counts / _syncing_mark_all_count > 0)
    ghSyncWorker,         \* BOOLEAN (active sync thread exists)
    ghSyncGen,            \* 0 (none) or 1..2 (token gen of in-flight sync)
    ghReadPreserved,      \* BOOLEAN (TRUE unless stale fetch overwrites optimistic read)
    ghErrInjected,        \* BOOLEAN (bounds thread-start fault injection)
    ghRejected,           \* BOOLEAN (GitHubDataManager._rejected after HTTP 401)
    ghProfileOwner,       \* 0 (empty) or 1..2 (token_session whose profile is cached in _profile)
    ghProfileWorker,      \* BOOLEAN (_fetch_profile daemon thread in flight)
    ghProfileReqGen,      \* 0 (none) or 1..2 (token_session captured by in-flight _fetch_profile)
    ghProfileReqLocked,   \* BOOLEAN (_profile_request == _request, gating retries)
    oauthState,           \* "Idle" | "Polling" | "Done"
    oauthStaleSave,       \* BOOLEAN (re-entrant authChanged saved stale token)

    (* --- Server Monitor: ServerCheckFeed --- *)
    smState,              \* "Idle" | "Checking" | "Stopped"
    smLoading,            \* BOOLEAN
    smWorkerRunning,      \* BOOLEAN
    smPostStopSpawn,      \* BOOLEAN (spawned worker after _stopped was set)
    smErrInjected         \* BOOLEAN (bounds fault injection)

vars == <<
    updPhase, updAlive, updActiveCheckGen, updWorkers, updWaiters,
    updInstalling, updLeakedResource, updErrInjected,
    ghTokenGen, ghFetchRunning, ghFetchWorker, ghFetchReqGen,
    ghSyncActive, ghSyncWorker, ghSyncGen, ghReadPreserved, ghErrInjected,
    ghRejected, ghProfileOwner, ghProfileWorker, ghProfileReqGen, ghProfileReqLocked,
    oauthState, oauthStaleSave,
    smState, smLoading, smWorkerRunning, smPostStopSpawn, smErrInjected
>>

updVars == <<updPhase, updAlive, updActiveCheckGen, updWorkers, updWaiters, updInstalling, updLeakedResource, updErrInjected>>
ghVars == <<ghTokenGen, ghFetchRunning, ghFetchWorker, ghFetchReqGen, ghSyncActive, ghSyncWorker, ghSyncGen, ghReadPreserved, ghErrInjected, ghRejected, ghProfileOwner, ghProfileWorker, ghProfileReqGen, ghProfileReqLocked, oauthState, oauthStaleSave>>
ghProfVars == <<ghRejected, ghProfileOwner, ghProfileWorker, ghProfileReqGen, ghProfileReqLocked>>
smVars == <<smState, smLoading, smWorkerRunning, smPostStopSpawn, smErrInjected>>

(* -------------------------------------------------------------------------
   Initial State
   ------------------------------------------------------------------------- *)

Init ==
    /\ updPhase = "Alive"
    /\ updAlive = [f \in Feeds |-> "Alive"]
    /\ updActiveCheckGen = 0
    /\ updWorkers = {}
    /\ updWaiters = {}
    /\ updInstalling = FALSE
    /\ updLeakedResource = FALSE
    /\ updErrInjected = FALSE
    /\ ghTokenGen = 1
    /\ ghFetchRunning = FALSE
    /\ ghFetchWorker = FALSE
    /\ ghFetchReqGen = 0
    /\ ghSyncActive = FALSE
    /\ ghSyncWorker = FALSE
    /\ ghSyncGen = 0
    /\ ghReadPreserved = TRUE
    /\ ghErrInjected = FALSE
    /\ ghRejected = FALSE
    /\ ghProfileOwner = 0
    /\ ghProfileWorker = FALSE
    /\ ghProfileReqGen = 0
    /\ ghProfileReqLocked = FALSE
    /\ oauthState = "Idle"
    /\ oauthStaleSave = FALSE
    /\ smState = "Idle"
    /\ smLoading = FALSE
    /\ smWorkerRunning = FALSE
    /\ smPostStopSpawn = FALSE
    /\ smErrInjected = FALSE

(* -------------------------------------------------------------------------
   1. Updates Subsystem Actions (SourceFeed, scoop.py, winget.py)
   ------------------------------------------------------------------------- *)

(* Start a check for an alive feed when no check gen is active and not installing. *)
UpdStartCheck(f) ==
    /\ updPhase = "Alive"
    /\ updAlive[f] = "Alive"
    /\ ~updInstalling
    /\ updActiveCheckGen = 0
    /\ LET nextGen == IF updWorkers = {} THEN 1 ELSE 2
       IN  /\ nextGen \notin updWorkers
           /\ updActiveCheckGen' = nextGen
           /\ updWorkers' = updWorkers \cup {nextGen}
           /\ updWaiters' = {f}
    /\ UNCHANGED <<updPhase, updAlive, updInstalling, updLeakedResource, updErrInjected, ghVars, smVars>>

(* Second feed coalesces onto an already active check generation (no extra worker). *)
UpdCoalesceCheck(f) ==
    /\ updPhase = "Alive"
    /\ updAlive[f] = "Alive"
    /\ ~updInstalling
    /\ updActiveCheckGen /= 0
    /\ f \notin updWaiters
    /\ updWaiters' = updWaiters \cup {f}
    /\ UNCHANGED <<updPhase, updAlive, updActiveCheckGen, updWorkers, updInstalling, updLeakedResource, updErrInjected, ghVars, smVars>>

(* Last waiter for active check is evicted (e.g., interval change / widget destroy). *)
UpdEvictLastWaiter(f) ==
    /\ updPhase = "Alive"
    /\ updAlive[f] = "Alive"
    /\ updWaiters = {f}
    /\ updAlive' = [updAlive EXCEPT ![f] = "Evicted"]
    /\ updWaiters' = {}
    /\ updActiveCheckGen' =
         IF KeepCheckGenOnEvict
         THEN updActiveCheckGen     \* FIX (UGS-001): keep tracking live worker
         ELSE 0                     \* BUG: allows next feed to spawn overlapping check
    /\ UNCHANGED <<updPhase, updWorkers, updInstalling, updLeakedResource, updErrInjected, ghVars, smVars>>

(* Worker thread finishes check(g); only active gen delivers and clears active gen. *)
UpdFinishCheck(g) ==
    /\ g \in updWorkers
    /\ updWorkers' = updWorkers \ {g}
    /\ IF updActiveCheckGen = g
       THEN /\ updActiveCheckGen' = 0
            /\ updWaiters' = {}
       ELSE UNCHANGED <<updActiveCheckGen, updWaiters>>
    /\ UNCHANGED <<updPhase, updAlive, updInstalling, updLeakedResource, updErrInjected, ghVars, smVars>>

(* Simulate Popen / reader.start / WaitForSingleObject error in scoop.py or winget.py. *)
UpdSubprocessError ==
    /\ updPhase = "Alive"
    /\ ~updErrInjected
    /\ updWorkers /= {}
    /\ updErrInjected' = TRUE
    /\ updLeakedResource' = IF CleanupResourcesOnError THEN updLeakedResource ELSE TRUE
    /\ UNCHANGED <<updPhase, updAlive, updActiveCheckGen, updWorkers, updWaiters, updInstalling, ghVars, smVars>>

(* Start and finish an install when no worker is running (models install exclusion). *)
UpdStartInstall(f) ==
    /\ updPhase = "Alive"
    /\ updAlive[f] = "Alive"
    /\ ~updInstalling
    /\ updWorkers = {}
    /\ updInstalling' = TRUE
    /\ UNCHANGED <<updPhase, updAlive, updActiveCheckGen, updWorkers, updWaiters, updLeakedResource, updErrInjected, ghVars, smVars>>

UpdFinishInstall ==
    /\ updInstalling
    /\ updInstalling' = FALSE
    /\ UNCHANGED <<updPhase, updAlive, updActiveCheckGen, updWorkers, updWaiters, updLeakedResource, updErrInjected, ghVars, smVars>>

UpdShutdown ==
    /\ updPhase = "Alive"
    /\ ~updInstalling
    /\ updWorkers = {}
    /\ updPhase' = "Done"
    /\ updAlive' = [f \in Feeds |-> "Evicted"]
    /\ updWaiters' = {}
    /\ updActiveCheckGen' = 0
    /\ UNCHANGED <<updWorkers, updInstalling, updLeakedResource, updErrInjected, ghVars, smVars>>

(* -------------------------------------------------------------------------
   2. GitHub Subsystem Actions (GitHubDataManager + OAuth)
   ------------------------------------------------------------------------- *)

GhStartFetch ==
    /\ ~ghFetchRunning
    /\ ghFetchRunning' = TRUE
    /\ ghFetchWorker' = TRUE
    /\ ghFetchReqGen' = ghTokenGen
    /\ UNCHANGED <<updVars, ghTokenGen, ghSyncActive, ghSyncWorker, ghSyncGen, ghReadPreserved, ghErrInjected, ghProfVars, oauthState, oauthStaleSave, smVars>>

GhFinishFetch ==
    /\ ghFetchWorker
    /\ ghFetchWorker' = FALSE
    /\ IF ghFetchReqGen = ghTokenGen
       THEN /\ ghFetchRunning' = FALSE
            /\ ghFetchReqGen' = 0
       ELSE UNCHANGED <<ghFetchRunning, ghFetchReqGen>>
    /\ UNCHANGED <<updVars, ghTokenGen, ghSyncActive, ghSyncWorker, ghSyncGen, ghReadPreserved, ghErrInjected, ghProfVars, oauthState, oauthStaleSave, smVars>>

(* Notification fetch gets HTTP 401: sets _rejected and clears _profile + _profile_request. *)
GhRejectToken ==
    /\ updPhase = "Done"
    /\ smState = "Stopped"
    /\ ghFetchWorker
    /\ ghFetchReqGen = ghTokenGen
    /\ ~ghRejected
    /\ ghFetchWorker' = FALSE
    /\ ghFetchRunning' = FALSE
    /\ ghFetchReqGen' = 0
    /\ ghRejected' = TRUE
    /\ ghProfileOwner' = 0
    /\ ghProfileReqLocked' = FALSE
    /\ UNCHANGED <<updVars, ghTokenGen, ghSyncActive, ghSyncWorker, ghSyncGen, ghReadPreserved, ghErrInjected, ghProfileWorker, ghProfileReqGen, oauthState, oauthStaleSave, smVars>>

(* Thread.start() failure during fetch_notifications(). *)
GhFetchStartError ==
    /\ ~ghFetchRunning
    /\ ~ghErrInjected
    /\ ghErrInjected' = TRUE
    /\ ghFetchRunning' = IF RollbackOnThreadStartError THEN FALSE ELSE TRUE
    /\ ghFetchWorker' = FALSE
    /\ ghFetchReqGen' = 0
    /\ UNCHANGED <<updVars, ghTokenGen, ghSyncActive, ghSyncWorker, ghSyncGen, ghReadPreserved, ghProfVars, oauthState, oauthStaleSave, smVars>>

(* Profile fetch lifecycle (upstream 7c51cbc2 + UGS-007 session/rejected fence & retry rollback).
   Phased after unrelated updates/server_monitor slices finish so BFS stays compact while
   preserving full interleaving with GitHub notification fetch, 401 reject, and token switch. *)
GhStartProfile ==
    /\ updPhase = "Done"
    /\ smState = "Stopped"
    /\ ~ghProfileWorker
    /\ ~ghProfileReqLocked
    /\ (GuardProfileSessionFence => ~ghRejected)
    /\ ghProfileWorker' = TRUE
    /\ ghProfileReqGen' = ghTokenGen
    /\ ghProfileReqLocked' = TRUE
    /\ UNCHANGED <<updVars, ghTokenGen, ghFetchRunning, ghFetchWorker, ghFetchReqGen, ghSyncActive, ghSyncWorker, ghSyncGen, ghReadPreserved, ghErrInjected, ghRejected, ghProfileOwner, oauthState, oauthStaleSave, smVars>>

GhProfileFinish ==
    /\ ghProfileWorker
    /\ ghProfileWorker' = FALSE
    /\ ghProfileReqGen' = 0
    /\ IF (~GuardProfileSessionFence \/ (ghProfileReqGen = ghTokenGen /\ ~ghRejected))
       THEN ghProfileOwner' = ghProfileReqGen
       ELSE UNCHANGED ghProfileOwner
    /\ UNCHANGED <<updVars, ghTokenGen, ghFetchRunning, ghFetchWorker, ghFetchReqGen, ghSyncActive, ghSyncWorker, ghSyncGen, ghReadPreserved, ghErrInjected, ghRejected, ghProfileReqLocked, oauthState, oauthStaleSave, smVars>>

GhProfileFail ==
    /\ ghProfileWorker
    /\ ghProfileWorker' = FALSE
    /\ ghProfileReqGen' = 0
    /\ ghProfileReqLocked' = IF GuardProfileSessionFence THEN FALSE ELSE ghProfileReqLocked
    /\ UNCHANGED <<updVars, ghTokenGen, ghFetchRunning, ghFetchWorker, ghFetchReqGen, ghSyncActive, ghSyncWorker, ghSyncGen, ghReadPreserved, ghErrInjected, ghRejected, ghProfileOwner, oauthState, oauthStaleSave, smVars>>

GhStartSync ==
    /\ ~ghSyncActive
    /\ ghSyncActive' = TRUE
    /\ ghSyncWorker' = TRUE
    /\ ghSyncGen' = ghTokenGen
    /\ UNCHANGED <<updVars, ghTokenGen, ghFetchRunning, ghFetchWorker, ghFetchReqGen, ghReadPreserved, ghErrInjected, ghProfVars, oauthState, oauthStaleSave, smVars>>

GhFinishSync ==
    /\ ghSyncWorker
    /\ ghSyncWorker' = FALSE
    /\ IF ghSyncGen = ghTokenGen
       THEN /\ ghSyncActive' = FALSE
            /\ ghSyncGen' = 0
       ELSE UNCHANGED <<ghSyncActive, ghSyncGen>>
    /\ UNCHANGED <<updVars, ghTokenGen, ghFetchRunning, ghFetchWorker, ghFetchReqGen, ghReadPreserved, ghErrInjected, ghProfVars, oauthState, oauthStaleSave, smVars>>

(* Thread.start() failure during mark_as_read() / mark_all_as_read(). *)
GhSyncStartError ==
    /\ ~ghSyncActive
    /\ ~ghErrInjected
    /\ ghErrInjected' = TRUE
    /\ ghSyncActive' = IF RollbackOnThreadStartError THEN FALSE ELSE TRUE
    /\ ghSyncWorker' = FALSE
    /\ ghSyncGen' = 0
    /\ UNCHANGED <<updVars, ghTokenGen, ghFetchRunning, ghFetchWorker, ghFetchReqGen, ghReadPreserved, ghProfVars, oauthState, oauthStaleSave, smVars>>

(* Token switch resets state and bumps monotonic session generation (ABA-safe). *)
GhSwitchToken ==
    /\ ghTokenGen = 1
    /\ ghTokenGen' = 2
    /\ ghFetchRunning' = FALSE
    /\ ghFetchReqGen' = 0
    /\ ghSyncActive' = FALSE
    /\ ghSyncGen' = 0
    /\ ghRejected' = FALSE
    /\ ghProfileOwner' = 0
    /\ ghProfileReqLocked' = FALSE
    /\ UNCHANGED <<updVars, ghFetchWorker, ghSyncWorker, ghReadPreserved, ghErrInjected, ghProfileWorker, ghProfileReqGen, oauthState, oauthStaleSave, smVars>>

(* OAuth Device Flow: signIn -> _receive_auth(success) with re-entrant authChanged. *)
OAuthStart ==
    /\ oauthState = "Idle"
    /\ oauthState' = "Polling"
    /\ UNCHANGED <<updVars, ghTokenGen, ghFetchRunning, ghFetchWorker, ghFetchReqGen, ghSyncActive, ghSyncWorker, ghSyncGen, ghReadPreserved, ghErrInjected, ghProfVars, oauthStaleSave, smVars>>

OAuthReceiveSuccessNormal ==
    /\ oauthState = "Polling"
    /\ oauthState' = "Done"
    /\ UNCHANGED <<updVars, ghTokenGen, ghFetchRunning, ghFetchWorker, ghFetchReqGen, ghSyncActive, ghSyncWorker, ghSyncGen, ghReadPreserved, ghErrInjected, ghProfVars, oauthStaleSave, smVars>>

(* Re-entrant cancelSignIn / token change / destroy during authChanged emit. *)
OAuthReceiveSuccessReentrant ==
    /\ oauthState = "Polling"
    /\ oauthState' = "Done"
    /\ oauthStaleSave' = IF ReCheckAuthSessionAfterEmit THEN oauthStaleSave ELSE TRUE
    /\ UNCHANGED <<updVars, ghTokenGen, ghFetchRunning, ghFetchWorker, ghFetchReqGen, ghSyncActive, ghSyncWorker, ghSyncGen, ghReadPreserved, ghErrInjected, ghProfVars, smVars>>

(* -------------------------------------------------------------------------
   3. Server Monitor Subsystem Actions (ServerCheckFeed)
   ------------------------------------------------------------------------- *)

SmStartFetch ==
    /\ smState = "Idle"
    /\ ~smLoading
    /\ smState' = "Checking"
    /\ smLoading' = TRUE
    /\ smWorkerRunning' = TRUE
    /\ UNCHANGED <<updVars, ghVars, smPostStopSpawn, smErrInjected>>

SmFinishFetch ==
    /\ smWorkerRunning
    /\ smWorkerRunning' = FALSE
    /\ smLoading' = FALSE
    /\ IF smState = "Checking" THEN smState' = "Idle" ELSE smState' = smState
    /\ UNCHANGED <<updVars, ghVars, smPostStopSpawn, smErrInjected>>

(* Listener on changed.emit() stops feed before run_in_worker is invoked. *)
SmFetchEmitStops ==
    /\ smState = "Idle"
    /\ ~smLoading
    /\ smState' = "Stopped"
    /\ smLoading' = IF ServerCheckStopAndRollback THEN FALSE ELSE TRUE
    /\ smWorkerRunning' = FALSE
    /\ smPostStopSpawn' = IF ServerCheckStopAndRollback THEN smPostStopSpawn ELSE TRUE
    /\ UNCHANGED <<updVars, ghVars, smErrInjected>>

(* run_in_worker raises in ServerCheckFeed.fetch(). *)
SmFetchWorkerError ==
    /\ smState = "Idle"
    /\ ~smLoading
    /\ ~smErrInjected
    /\ smErrInjected' = TRUE
    /\ smLoading' = IF ServerCheckStopAndRollback THEN FALSE ELSE TRUE
    /\ smState' = IF ServerCheckStopAndRollback THEN "Idle" ELSE "Checking"
    /\ smWorkerRunning' = FALSE
    /\ UNCHANGED <<updVars, ghVars, smPostStopSpawn>>

SmStop ==
    /\ smState /= "Stopped"
    /\ smState' = "Stopped"
    /\ smLoading' = FALSE
    /\ UNCHANGED <<updVars, ghVars, smWorkerRunning, smPostStopSpawn, smErrInjected>>

(* -------------------------------------------------------------------------
   Terminal Stutter (prevents false deadlock at legitimate completed state)
   ------------------------------------------------------------------------- *)

AllDone ==
    /\ updPhase = "Done"
    /\ updWorkers = {}
    /\ ~updInstalling
    /\ ~ghFetchWorker
    /\ ~ghSyncWorker
    /\ ~ghProfileWorker
    /\ oauthState = "Done"
    /\ smState = "Stopped"
    /\ ~smWorkerRunning

ResetCycle ==
    /\ AllDone
    /\ updPhase' = "Alive"
    /\ updAlive' = [f \in Feeds |-> "Alive"]
    /\ updActiveCheckGen' = 0
    /\ updWorkers' = {}
    /\ updWaiters' = {}
    /\ updInstalling' = FALSE
    /\ updLeakedResource' = FALSE
    /\ updErrInjected' = FALSE
    /\ ghTokenGen' = 1
    /\ ghFetchRunning' = FALSE
    /\ ghFetchWorker' = FALSE
    /\ ghFetchReqGen' = 0
    /\ ghSyncActive' = FALSE
    /\ ghSyncWorker' = FALSE
    /\ ghSyncGen' = 0
    /\ ghReadPreserved' = TRUE
    /\ ghErrInjected' = FALSE
    /\ ghRejected' = FALSE
    /\ ghProfileOwner' = 0
    /\ ghProfileWorker' = FALSE
    /\ ghProfileReqGen' = 0
    /\ ghProfileReqLocked' = FALSE
    /\ oauthState' = "Idle"
    /\ oauthStaleSave' = FALSE
    /\ smState' = "Idle"
    /\ smLoading' = FALSE
    /\ smWorkerRunning' = FALSE
    /\ smPostStopSpawn' = FALSE
    /\ smErrInjected' = FALSE

(* -------------------------------------------------------------------------
   Next-State Relation & Fairness
   ------------------------------------------------------------------------- *)

Next ==
    \/ (\E f \in Feeds : UpdStartCheck(f))
    \/ (\E f \in Feeds : UpdCoalesceCheck(f))
    \/ (\E f \in Feeds : UpdEvictLastWaiter(f))
    \/ (\E g \in CheckGens : UpdFinishCheck(g))
    \/ UpdSubprocessError
    \/ (\E f \in Feeds : UpdStartInstall(f))
    \/ UpdFinishInstall
    \/ UpdShutdown
    \/ GhStartFetch
    \/ GhFinishFetch
    \/ GhRejectToken
    \/ GhFetchStartError
    \/ GhStartProfile
    \/ GhProfileFinish
    \/ GhProfileFail
    \/ GhStartSync
    \/ GhFinishSync
    \/ GhSyncStartError
    \/ GhSwitchToken
    \/ OAuthStart
    \/ OAuthReceiveSuccessNormal
    \/ OAuthReceiveSuccessReentrant
    \/ SmStartFetch
    \/ SmFinishFetch
    \/ SmFetchEmitStops
    \/ SmFetchWorkerError
    \/ SmStop
    \/ ResetCycle

Fairness ==
    /\ (\A g \in CheckGens : WF_vars(UpdFinishCheck(g)))
    /\ WF_vars(UpdFinishInstall)
    /\ WF_vars(GhFinishFetch)
    /\ WF_vars(GhProfileFinish)
    /\ WF_vars(GhFinishSync)
    /\ WF_vars(SmFinishFetch)

Spec == Init /\ [][Next]_vars /\ Fairness

(* -------------------------------------------------------------------------
   Invariants & Temporal Properties
   ------------------------------------------------------------------------- *)

TypeOK ==
    /\ updPhase \in {"Alive", "Done"}
    /\ updAlive \in [Feeds -> {"Alive", "Evicted"}]
    /\ updActiveCheckGen \in 0..2
    /\ updWorkers \subseteq CheckGens
    /\ updWaiters \subseteq Feeds
    /\ updInstalling \in BOOLEAN
    /\ updLeakedResource \in BOOLEAN
    /\ updErrInjected \in BOOLEAN
    /\ ghTokenGen \in 1..2
    /\ ghFetchRunning \in BOOLEAN
    /\ ghFetchWorker \in BOOLEAN
    /\ ghFetchReqGen \in 0..2
    /\ ghSyncActive \in BOOLEAN
    /\ ghSyncWorker \in BOOLEAN
    /\ ghSyncGen \in 0..2
    /\ ghReadPreserved \in BOOLEAN
    /\ ghErrInjected \in BOOLEAN
    /\ ghRejected \in BOOLEAN
    /\ ghProfileOwner \in 0..2
    /\ ghProfileWorker \in BOOLEAN
    /\ ghProfileReqGen \in 0..2
    /\ ghProfileReqLocked \in BOOLEAN
    /\ oauthState \in {"Idle", "Polling", "Done"}
    /\ oauthStaleSave \in BOOLEAN
    /\ smState \in {"Idle", "Checking", "Stopped"}
    /\ smLoading \in BOOLEAN
    /\ smWorkerRunning \in BOOLEAN
    /\ smPostStopSpawn \in BOOLEAN
    /\ smErrInjected \in BOOLEAN

(* UGS-001: At most one per-source check() worker thread runs at any time. *)
NoOverlappingChecksInv ==
    Cardinality(updWorkers) <= 1

(* UGS-002 / UGS-003: Error paths never leak Job Object / ConPTY handles. *)
NoResourceLeakInv ==
    ~updLeakedResource

(* UGS-004: GitHub _fetch_running and _syncing_* are never wedged without a worker. *)
NoWedgedGitHubStateInv ==
    /\ (ghFetchRunning => ghFetchWorker)
    /\ (ghSyncActive => ghSyncWorker)

(* UGS-005: Re-entrant authChanged cannot persist a stale OAuth token. *)
NoStaleOAuthSaveInv ==
    ~oauthStaleSave

(* UGS-006: ServerCheckFeed never spawns post-stop or wedges loading without a worker. *)
NoPostStopSpawnInv ==
    ~smPostStopSpawn

NoWedgedServerMonitorInv ==
    smLoading => smWorkerRunning

(* UGS-007: Rejected or switched token never keeps/resurrects stale profile, and failed fetch unlocks retries. *)
NoStaleOrRejectedProfileInv ==
    (ghProfileOwner /= 0) => (~ghRejected /\ ghProfileOwner = ghTokenGen)

NoWedgedProfileRetryInv ==
    (ghProfileReqLocked /\ ~ghProfileWorker) => (ghProfileOwner = ghTokenGen /\ ~ghRejected)

(* Every started worker/install eventually finishes and drains cleanly. *)
WorkersEventuallyDrain ==
    /\ (updWorkers /= {} ~> updWorkers = {})
    /\ (updInstalling ~> ~updInstalling)
    /\ (ghFetchWorker ~> ~ghFetchWorker)
    /\ (ghProfileWorker ~> ~ghProfileWorker)
    /\ (ghSyncWorker ~> ~ghSyncWorker)
    /\ (smWorkerRunning ~> ~smWorkerRunning)

=============================================================================
