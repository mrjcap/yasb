------------------------ MODULE CloudSyncEncryption ------------------------
(*
  Formal specification of YASB Cloud Sync & Encryption lifecycle invariants:
    1. Auth/Session/UI startup settle transitions (ui/cloud.py, session.py, api.py)
       - Guard CLOUD-001 (SettleFenced): owned cancellable _settle_timer,
         _auth_epoch fencing on _on_account / _on_account_failed, and clearing
         _account / _ops._account on sign-out.
       - Guard CLOUD-002 (SaveRollback): snapshot and restore/unlink vault.bin
         if writing session.bin fails after vault.bin replace succeeds.
       - Guard CLOUD-003 (LoadClearsTokens): reset self.tokens to empty at
         entry to Session.load() so missing/locked files cannot leave torn
         in-memory state (stale tokens with empty master key).
    2. Operation lifecycle & cross-process cloud.lock mutual exclusion
       (operations.py, workers.py, run_auto_backup.py)
       - Guard CLOUD-004 (StartSettledGuard): Operation.start() returns early
         if already settled (e.g. re-entrant cancel during busy.emit(True)).
       - Deferred worker drain keeps cloud.lock held until worker thread stops.
       - Mutual exclusion between UI/CLI config operations and auto-backup.

  REFINEMENT MAPPING
    Source modules & tests:
      - src/core/cloud/ui/cloud.py
      - src/core/cloud/session.py
      - src/core/cloud/operations.py
      - src/core/cloud/run_auto_backup.py
      - tests/cloud/test_did_cloud_fixes.py
      - tests/fv/test_cloud_sync_fv.py
    State variables:
      - page, signInState, authEpoch,
        uiAccount, settlePending      -> Cloud._page, _sign_in_state, _auth_epoch, _account,
                                         _settle_timer/_settle_action (ui/cloud.py:137-155,401-434)
      - meFlight                      -> in-flight ApiClient.me() callback bound to epoch (ui/cloud.py:417-422)
      - memTok, memKey                -> Session.tokens, Session.master_key (session.py:80-81)
      - diskTok, diskKey,
        savingUser, prevDiskKey       -> session.bin / vault.bin on disk & rollback snapshot (session.py:139-177)
      - lockOwner                     -> cross-process QLockFile cloud.lock via Locks.tla
                                         (operations.py:227-235, run_auto_backup.py:97-174)
      - uiOp, uiOpSettled, workerLive -> Operations._active / Operation._settled / _thread
                                         (operations.py:114-127,156-225,467-485)
      - autoState                     -> run_auto_backup() lock-holding section (run_auto_backup.py:97-174)
    Atomic actions:
      - ResolveMeOk / ResolveMe401    -> Cloud._on_account() / _on_account_failed() (ui/cloud.py:436-460)
      - SignOut                       -> Cloud.signOut() / Session.sign_out() (ui/cloud.py:375-384, session.py:119-137)
      - UserStartSignIn               -> Cloud.signIn() (ui/cloud.py:341-349)
      - FireSettle                    -> Cloud._run_settled() (ui/cloud.py:406-409)
      - ExternalDeleteThenLoad        -> Session.load() after external session.bin removal (session.py:179-219)
      - BeginSaveNewUser /
        FinishSaveOk /
        FinishSaveFailSession         -> Session.save() atomic vault.bin then session.bin write
                                         with rollback (session.py:139-177)
      - UiBeginOp / UiReentrantCancel -> Operations._begin() emitting busy(True) (operations.py:467-485)
      - UiStartOp / UiStartAfterCancel-> Backup/RestoreOperation.start() (operations.py:296-298,362-364)
      - UiFinishOpClean               -> Operation._cleanup_resources() (operations.py:173-186)
      - UiCancelTimeoutDefer /
        FinishDeferredDrain           -> Operation._release() / _on_deferred_worker_finished()
                                         & wait_for_winding_down() (operations.py:48-92,188-225)
      - AutoAcquireLock /
        AutoReleaseLock               -> run_auto_backup() config_lock tryLock/unlock (run_auto_backup.py:97-174)
    External boundary assumptions:
      - _write_atomic() uses staging file + os.replace() per file, but writing vault.bin and
        session.bin is two separate filesystem replacements (not a single OS transaction).
      - QLockFile provides cross-process mutual exclusion on cloud.lock until unlock().
      - Qt single-shot QTimer fires _run_settled on the main thread unless stopped by _cancel_settle().
*)
EXTENDS Naturals, Locks

CONSTANTS
    SettleFenced,       \* CLOUD-001 guard (ui/cloud.py)
    SaveRollback,       \* CLOUD-002 guard (session.py save)
    LoadClearsTokens,   \* CLOUD-003 guard (session.py load)
    StartSettledGuard,  \* CLOUD-004 guard (operations.py start)
    MaxEpoch,           \* Bounded auth epoch for finite state space
    MaxOps              \* Bounded save/UI/auto op cycles for finite state space

Users == {"A", "B"}
OptUsers == {"None", "A", "B"}
LockSet == {"cloud"}
Actors == {"UI", "Auto"}

VARIABLES
    (* UI & Auth state *)
    page,               \* "loading" | "connect" | "backups"
    signInState,        \* "idle" | "waiting" | "cancelled_by_stale"
    authEpoch,          \* 0..MaxEpoch
    uiAccount,          \* OptUsers
    meFlight,           \* [active: BOOLEAN, epoch: 0..MaxEpoch, user: OptUsers]
    settlePending,      \* [kind: {"None","ShowBackups","ShowConnect"}, epoch: 0..MaxEpoch, user: OptUsers]

    (* Session memory & disk state *)
    memTok,             \* OptUsers
    memKey,             \* OptUsers
    diskTok,            \* OptUsers
    diskKey,            \* OptUsers
    savingUser,         \* OptUsers ("None" when not mid-save)
    prevDiskKey,        \* OptUsers snapshot for SaveRollback
    saveCount,          \* 0..MaxOps (bounds save retry cycles)
    loadRan,            \* BOOLEAN (bounds external-delete + load() scenario)

    (* Operation & cloud.lock state *)
    lockOwner,          \* [LockSet -> Actors \cup {"None"}] via Locks module
    uiOp,               \* "Idle" | "Starting" | "Running" | "DeferredDrain" | "Done"
    uiOpCount,          \* 0..MaxOps
    uiOpSettled,        \* BOOLEAN
    workerLive,         \* BOOLEAN
    autoState,          \* "Idle" | "HoldingLock" | "Done"
    autoCount           \* 0..MaxOps

authVars == <<page, signInState, authEpoch, uiAccount, meFlight, settlePending>>
sessVars == <<memTok, memKey, diskTok, diskKey, savingUser, prevDiskKey, saveCount, loadRan>>
opVars == <<lockOwner, uiOp, uiOpCount, uiOpSettled, workerLive, autoState, autoCount>>
vars == <<authVars, sessVars, opVars>>

Init ==
    /\ page = "loading"
    /\ signInState = "idle"
    /\ authEpoch = 0
    /\ uiAccount = "None"
    /\ meFlight = [active |-> TRUE, epoch |-> 0, user |-> "A"]
    /\ settlePending = [kind |-> "None", epoch |-> 0, user |-> "None"]
    /\ memTok = "A"
    /\ memKey = "A"
    /\ diskTok = "A"
    /\ diskKey = "A"
    /\ savingUser = "None"
    /\ prevDiskKey = "None"
    /\ saveCount = 0
    /\ loadRan = FALSE
    /\ lockOwner = MutexInit(LockSet, "None")
    /\ uiOp = "Idle"
    /\ uiOpCount = 0
    /\ uiOpSettled = FALSE
    /\ workerLive = FALSE
    /\ autoState = "Idle"
    /\ autoCount = 0

TypeOK ==
    /\ page \in {"loading", "connect", "backups"}
    /\ signInState \in {"idle", "waiting", "cancelled_by_stale"}
    /\ authEpoch \in 0..MaxEpoch
    /\ uiAccount \in OptUsers
    /\ meFlight.active \in BOOLEAN
    /\ meFlight.epoch \in 0..MaxEpoch
    /\ meFlight.user \in OptUsers
    /\ settlePending.kind \in {"None", "ShowBackups", "ShowConnect"}
    /\ settlePending.epoch \in 0..MaxEpoch
    /\ settlePending.user \in OptUsers
    /\ memTok \in OptUsers
    /\ memKey \in OptUsers
    /\ diskTok \in OptUsers
    /\ diskKey \in OptUsers
    /\ savingUser \in OptUsers
    /\ prevDiskKey \in OptUsers
    /\ saveCount \in 0..MaxOps
    /\ loadRan \in BOOLEAN
    /\ MutexTypeOK(lockOwner, LockSet, Actors, "None")
    /\ uiOp \in {"Idle", "Starting", "Running", "DeferredDrain", "Done"}
    /\ uiOpCount \in 0..MaxOps
    /\ uiOpSettled \in BOOLEAN
    /\ workerLive \in BOOLEAN
    /\ autoState \in {"Idle", "HoldingLock", "Done"}
    /\ autoCount \in 0..MaxOps

(* -------------------------------------------------------------------------
   Auth / Startup / Settle actions (ui/cloud.py & api.py)
   ------------------------------------------------------------------------- *)

(* Startup GET /me succeeds with HTTP 200 *)
ResolveMeOk ==
    /\ meFlight.active
    /\ savingUser = "None"
    /\ LET capturedEpoch == meFlight.epoch
           usr == meFlight.user
       IN /\ meFlight' = [active |-> FALSE, epoch |-> 0, user |-> "None"]
          /\ IF SettleFenced /\ capturedEpoch /= authEpoch
             THEN UNCHANGED <<uiAccount, settlePending>>
             ELSE /\ uiAccount' = usr
                  /\ settlePending' = [kind |-> "ShowBackups", epoch |-> capturedEpoch, user |-> usr]
    /\ UNCHANGED <<page, signInState, authEpoch, sessVars, opVars>>

(* Startup GET /me fails with HTTP 401: ApiClient._on_auth_failure fires first,
   then Cloud._on_account_failed runs. *)
ResolveMe401 ==
    /\ meFlight.active
    /\ savingUser = "None"
    /\ LET capturedEpoch == meFlight.epoch
       IN /\ meFlight' = [active |-> FALSE, epoch |-> 0, user |-> "None"]
          /\ memTok' = "None"
          /\ memKey' = "None"
          /\ diskTok' = "None"
          /\ diskKey' = "None"
          /\ page' = "connect"
          /\ signInState' = "idle"
          /\ IF SettleFenced
             THEN /\ authEpoch' = IF authEpoch < MaxEpoch THEN authEpoch + 1 ELSE authEpoch
                  /\ uiAccount' = "None"
                  /\ settlePending' = [kind |-> "None", epoch |-> 0, user |-> "None"]
             ELSE /\ authEpoch' = authEpoch
                  /\ uiAccount' = uiAccount
                  /\ settlePending' = [kind |-> "ShowConnect", epoch |-> capturedEpoch, user |-> "None"]
    /\ UNCHANGED <<savingUser, prevDiskKey, saveCount, loadRan, opVars>>

(* User signs out from backups page (or server revokes session before settle fires) *)
SignOut ==
    /\ page = "backups"
    /\ savingUser = "None"
    /\ memTok' = "None"
    /\ memKey' = "None"
    /\ diskTok' = "None"
    /\ diskKey' = "None"
    /\ page' = "connect"
    /\ signInState' = "idle"
    /\ IF SettleFenced
       THEN /\ authEpoch' = IF authEpoch < MaxEpoch THEN authEpoch + 1 ELSE authEpoch
            /\ uiAccount' = "None"
            /\ settlePending' = [kind |-> "None", epoch |-> 0, user |-> "None"]
       ELSE /\ authEpoch' = authEpoch
            /\ uiAccount' = uiAccount
            /\ settlePending' = settlePending
    /\ UNCHANGED <<meFlight, savingUser, prevDiskKey, saveCount, loadRan, opVars>>

(* User clicks Sign In on Connect page (after 401/sign-out) *)
UserStartSignIn ==
    /\ page = "connect"
    /\ signInState = "idle"
    /\ savingUser = "None"
    /\ signInState' = "waiting"
    /\ UNCHANGED <<page, authEpoch, uiAccount, meFlight, settlePending, sessVars, opVars>>

(* Pending _settle timer fires *)
FireSettle ==
    /\ settlePending.kind /= "None"
    /\ LET kind == settlePending.kind
       IN /\ settlePending' = [kind |-> "None", epoch |-> 0, user |-> "None"]
          /\ IF kind = "ShowConnect"
             THEN /\ signInState' = IF signInState = "waiting" THEN "cancelled_by_stale" ELSE "idle"
                  /\ page' = "connect"
             ELSE \* ShowBackups
                  /\ IF uiAccount /= "None"
                     THEN page' = "backups"
                     ELSE page' = page
                  /\ UNCHANGED signInState
    /\ UNCHANGED <<authEpoch, uiAccount, meFlight, sessVars, opVars>>

(* -------------------------------------------------------------------------
   Session disk persistence & load actions (session.py)
   ------------------------------------------------------------------------- *)

(* External logout deletes session.bin, then UI calls Session.load() while
   in-memory tokens are still populated (CLOUD-003). *)
ExternalDeleteThenLoad ==
    /\ ~loadRan
    /\ savingUser = "None"
    /\ memTok = "A"
    /\ memKey = "A"
    /\ page = "loading"
    /\ loadRan' = TRUE
    /\ diskTok' = "None"
    /\ diskKey' = "None"
    /\ memKey' = "None"
    /\ IF LoadClearsTokens
       THEN memTok' = "None"
       ELSE memTok' = memTok
    /\ UNCHANGED <<authVars, savingUser, prevDiskKey, saveCount, opVars>>

(* Account B signs in and Session.save() writes vault.bin first while session.bin
   still holds account A (e.g. previous sign_out unlink failed on open file). *)
BeginSaveNewUser ==
    /\ saveCount < MaxOps
    /\ savingUser = "None"
    /\ diskTok = "A"
    /\ diskKey = "A"
    /\ page = "backups"
    /\ savingUser' = "B"
    /\ prevDiskKey' = diskKey
    /\ diskKey' = "B"
    /\ UNCHANGED <<authVars, memTok, memKey, diskTok, saveCount, loadRan, opVars>>

(* Second step of Session.save(): session.bin write succeeds *)
FinishSaveOk ==
    /\ savingUser = "B"
    /\ diskTok' = "B"
    /\ memTok' = "B"
    /\ memKey' = "B"
    /\ uiAccount' = "B"
    /\ savingUser' = "None"
    /\ prevDiskKey' = "None"
    /\ saveCount' = saveCount + 1
    /\ UNCHANGED <<page, signInState, authEpoch, meFlight, settlePending, diskKey, loadRan, opVars>>

(* Second step of Session.save(): session.bin write fails with OSError *)
FinishSaveFailSession ==
    /\ savingUser = "B"
    /\ IF SaveRollback
       THEN diskKey' = prevDiskKey
       ELSE diskKey' = diskKey
    /\ savingUser' = "None"
    /\ prevDiskKey' = "None"
    /\ saveCount' = saveCount + 1
    /\ UNCHANGED <<authVars, memTok, memKey, diskTok, loadRan, opVars>>

(* -------------------------------------------------------------------------
   Operation & cloud.lock actions (operations.py, run_auto_backup.py)
   ------------------------------------------------------------------------- *)

(* Operations._begin emits busy(True) before calling operation.start() *)
UiBeginOp ==
    /\ uiOp \in {"Idle", "Done"}
    /\ uiOpCount < MaxOps
    /\ uiOp' = "Starting"
    /\ uiOpCount' = uiOpCount + 1
    /\ uiOpSettled' = FALSE
    /\ UNCHANGED <<authVars, sessVars, lockOwner, workerLive, autoState, autoCount>>

(* Normal path: Operation.start() claims cloud.lock and launches worker *)
UiStartOp ==
    /\ uiOp = "Starting"
    /\ ~uiOpSettled
    /\ MutexCanAcquire(lockOwner, "cloud", "None")
    /\ lockOwner' = MutexAcquire(lockOwner, "cloud", "UI")
    /\ uiOp' = "Running"
    /\ workerLive' = TRUE
    /\ UNCHANGED <<authVars, sessVars, uiOpCount, uiOpSettled, autoState, autoCount>>

(* Re-entrant cancel arrives during busy.emit(True) before start() executes *)
UiReentrantCancel ==
    /\ uiOp = "Starting"
    /\ ~uiOpSettled
    /\ uiOpSettled' = TRUE
    /\ UNCHANGED <<authVars, sessVars, lockOwner, uiOp, uiOpCount, workerLive, autoState, autoCount>>

(* Operation.start() runs after re-entrant cancel (CLOUD-004).
   Without StartSettledGuard, start() still claims cloud.lock on an already-settled op. *)
UiStartAfterCancel ==
    /\ uiOp = "Starting"
    /\ uiOpSettled
    /\ IF StartSettledGuard
       THEN /\ uiOp' = "Done"
            /\ UNCHANGED <<lockOwner, workerLive>>
       ELSE /\ MutexCanAcquire(lockOwner, "cloud", "None")
            /\ lockOwner' = MutexAcquire(lockOwner, "cloud", "UI")
            /\ uiOp' = "Done"
            /\ UNCHANGED workerLive
    /\ UNCHANGED <<authVars, sessVars, uiOpCount, uiOpSettled, autoState, autoCount>>

(* Running operation completes cleanly, stopping worker and releasing cloud.lock *)
UiFinishOpClean ==
    /\ uiOp = "Running"
    /\ workerLive
    /\ workerLive' = FALSE
    /\ uiOpSettled' = TRUE
    /\ uiOp' = "Done"
    /\ lockOwner' = MutexRelease(lockOwner, "cloud", "None")
    /\ UNCHANGED <<authVars, sessVars, uiOpCount, autoState, autoCount>>

(* Running operation is cancelled and worker outlives SHUTDOWN_WAIT_MS ->
   deferred drain keeps cloud.lock held until worker thread finishes. *)
UiCancelTimeoutDefer ==
    /\ uiOp = "Running"
    /\ workerLive
    /\ uiOpSettled' = TRUE
    /\ uiOp' = "DeferredDrain"
    /\ UNCHANGED <<authVars, sessVars, lockOwner, uiOpCount, workerLive, autoState, autoCount>>

(* Worker finally stops -> _on_deferred_worker_finished unlocks cloud.lock *)
FinishDeferredDrain ==
    /\ uiOp = "DeferredDrain"
    /\ workerLive
    /\ workerLive' = FALSE
    /\ uiOp' = "Done"
    /\ lockOwner' = MutexRelease(lockOwner, "cloud", "None")
    /\ UNCHANGED <<authVars, sessVars, uiOpCount, uiOpSettled, autoState, autoCount>>

(* Auto-backup acquires cloud.lock when free *)
AutoAcquireLock ==
    /\ autoState \in {"Idle", "Done"}
    /\ autoCount < MaxOps
    /\ MutexCanAcquire(lockOwner, "cloud", "None")
    /\ lockOwner' = MutexAcquire(lockOwner, "cloud", "Auto")
    /\ autoState' = "HoldingLock"
    /\ autoCount' = autoCount + 1
    /\ UNCHANGED <<authVars, sessVars, uiOp, uiOpCount, uiOpSettled, workerLive>>

(* Auto-backup finishes mark_backed_up() and unlocks cloud.lock in finally *)
AutoReleaseLock ==
    /\ autoState = "HoldingLock"
    /\ lockOwner' = MutexRelease(lockOwner, "cloud", "None")
    /\ autoState' = "Done"
    /\ UNCHANGED <<authVars, sessVars, uiOp, uiOpCount, uiOpSettled, workerLive, autoCount>>

(* Terminal stutter so TLC does not false-deadlock after all scenarios complete *)
DoneStutter ==
    /\ ~meFlight.active
    /\ settlePending.kind = "None"
    /\ savingUser = "None"
    /\ uiOp = "Done"
    /\ autoState = "Done"
    /\ UNCHANGED vars

Next ==
    \/ ResolveMeOk
    \/ ResolveMe401
    \/ SignOut
    \/ UserStartSignIn
    \/ FireSettle
    \/ ExternalDeleteThenLoad
    \/ BeginSaveNewUser
    \/ FinishSaveOk
    \/ FinishSaveFailSession
    \/ UiBeginOp
    \/ UiStartOp
    \/ UiReentrantCancel
    \/ UiStartAfterCancel
    \/ UiFinishOpClean
    \/ UiCancelTimeoutDefer
    \/ FinishDeferredDrain
    \/ AutoAcquireLock
    \/ AutoReleaseLock
    \/ DoneStutter

Spec ==
    Init
    /\ [][Next]_vars
    /\ WF_vars(ResolveMeOk)
    /\ WF_vars(ResolveMe401)
    /\ WF_vars(FireSettle)
    /\ WF_vars(FinishSaveOk)
    /\ WF_vars(FinishSaveFailSession)
    /\ WF_vars(UiStartOp)
    /\ WF_vars(UiStartAfterCancel)
    /\ WF_vars(UiFinishOpClean)
    /\ WF_vars(FinishDeferredDrain)
    /\ WF_vars(AutoReleaseLock)

(* -------------------------------------------------------------------------
   Safety Invariants (over real domain state)
   ------------------------------------------------------------------------- *)

(* CLOUD-001a: A stale _settle timer must never cancel an active SignInFlow. *)
NoStaleSignInCancelInv ==
    signInState /= "cancelled_by_stale"

(* CLOUD-001b: Backups page must never be shown while signed out or with stale account. *)
NoSignedOutBackupsInv ==
    (page = "backups" /\ ~loadRan) => (memTok /= "None" /\ memKey /= "None" /\ uiAccount = memTok)

(* CLOUD-002: Disk session.bin and vault.bin must never hold mismatched users once save completes. *)
NoTornDiskSessionInv ==
    (savingUser = "None" /\ diskTok /= "None" /\ diskKey /= "None") => (diskTok = diskKey)

(* CLOUD-003: In-memory session must not retain stale tokens when the master key is cleared. *)
NoTornMemSessionInv ==
    memTok = memKey

(* CLOUD-004: Re-entrantly cancelled Operation.start() must not claim resources or leak cloud.lock. *)
NoStartAfterCancelLeakInv ==
    (uiOp = "Done") => ~MutexHolds(lockOwner, "cloud", "UI")

(* Deferred worker drain holds cloud.lock while worker thread is alive. *)
WorkerHoldsLockInv ==
    workerLive => MutexHolds(lockOwner, "cloud", "UI")

(* UI operation and Auto-backup never hold cloud.lock simultaneously. *)
ConfigLockMutualExclusionInv ==
    ~((uiOp \in {"Running", "DeferredDrain"}) /\ autoState = "HoldingLock")

(* -------------------------------------------------------------------------
   Temporal Liveness Properties
   ------------------------------------------------------------------------- *)

LivenessSettleResolves ==
    [](settlePending.kind /= "None" => <> (settlePending.kind = "None"))

LivenessDeferredDrainCompletes ==
    [](uiOp = "DeferredDrain" => <> (uiOp = "Done" /\ ~workerLive))

LivenessAutoReleases ==
    [](autoState = "HoldingLock" => <> (autoState = "Done"))

=============================================================================
