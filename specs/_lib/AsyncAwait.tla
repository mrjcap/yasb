----------------------------- MODULE AsyncAwait -----------------------------
(*
  Reusable pure TLA+ async, cancellation, lifecycle, and fencing helpers for
  formal-verify-repo.
  Covers:
    1. Explicit object/resource lifecycle (Alive -> Closing -> Destroyed) and
       monotonic epoch/generation fencing
    2. Async suspension frames (.await / co_await / await / suspend) with
       weak-reference upgrade checks and cancellation injection in body or
       finally cleanup
    3. Rust tokio::select! mid-flight future drop and JS Promise.race orphaned
       background task modeling
*)
EXTENDS Naturals

(* -------------------------------------------------------------------------
   1. Object Lifecycle & Generation / Epoch Fencing
   State record: [state: {"Alive", "Closing", "Destroyed"}, epoch: Nat]
   ------------------------------------------------------------------------- *)

ObjStates ==
    {"Alive", "Closing", "Destroyed"}

ObjInit ==
    [state |-> "Alive", epoch |-> 0]

ObjTypeOK(obj, MaxEpoch) ==
    /\ obj.state \in ObjStates
    /\ obj.epoch \in 0..MaxEpoch

ObjIsAlive(obj) ==
    obj.state = "Alive"

ObjIsUsable(obj) ==
    obj.state /= "Destroyed"

ObjBeginClose(obj) ==
    [obj EXCEPT !.state = "Closing", !.epoch = @ + 1]

ObjDestroy(obj) ==
    [obj EXCEPT !.state = "Destroyed", !.epoch = @ + 1]

ObjBumpEpoch(obj) ==
    [obj EXCEPT !.epoch = @ + 1]

EpochValid(capturedEpoch, obj) ==
    capturedEpoch = obj.epoch

(* -------------------------------------------------------------------------
   2. Async Task Frames, Weak Upgrade, Cancellation, and Resource Ownership
   Task record:
     [pc: STRING, epoch: Nat, cancelled: BOOLEAN, strongRef: BOOLEAN,
      holdsResource: BOOLEAN, orphaned: BOOLEAN]
   ------------------------------------------------------------------------- *)

TaskInit ==
    [pc |-> "Idle",
     epoch |-> 0,
     cancelled |-> FALSE,
     strongRef |-> FALSE,
     holdsResource |-> FALSE,
     orphaned |-> FALSE]

TasksInit(Actors) ==
    [a \in Actors |-> TaskInit]

TaskStart(task, nextPc, obj, takeStrongRef, takeResource) ==
    [task EXCEPT
        !.pc = nextPc,
        !.epoch = obj.epoch,
        !.cancelled = FALSE,
        !.strongRef = takeStrongRef,
        !.holdsResource = takeResource,
        !.orphaned = FALSE]

(* Yield at await / co_await / suspend: optionally release strong ref (e.g. weak capture). *)
TaskSuspend(task, awaitPc, dropStrongRef) ==
    [task EXCEPT
        !.pc = awaitPc,
        !.strongRef = IF dropStrongRef THEN FALSE ELSE @]

(* Inject external cancellation (AbortSignal, CancellationToken, task.cancel(), Job.cancel). *)
TaskCancel(task) ==
    [task EXCEPT !.cancelled = TRUE]

(* Resume after await by upgrading weak_ptr / Weak::upgrade / get_weak(). *)
TaskResumeWeakUpgrade(task, resumePc, abortPc, obj) ==
    IF ObjIsAlive(obj)
    THEN [task EXCEPT !.pc = resumePc, !.strongRef = TRUE]
    ELSE [task EXCEPT !.pc = abortPc, !.strongRef = FALSE]

(* Resume after await with epoch fencing check (re-validates generation before mutating). *)
TaskResumeFenced(task, resumePc, stalePc, obj) ==
    IF ObjIsAlive(obj) /\ EpochValid(task.epoch, obj)
    THEN [task EXCEPT !.pc = resumePc]
    ELSE [task EXCEPT !.pc = stalePc, !.strongRef = FALSE]

(* Abort immediately on CancelledError / CancellationException without running trailing cleanup. *)
TaskAbortOnCancel(task, exitPc) ==
    [task EXCEPT !.pc = exitPc, !.strongRef = FALSE]

TaskReleaseResource(task) ==
    [task EXCEPT !.holdsResource = FALSE]

(* Models Rust tokio::select! dropping an unpinned losing future mid-flight. *)
TaskDropSelectBranch(task, resetPc) ==
    [task EXCEPT !.pc = resetPc, !.strongRef = FALSE]

(* Models JS Promise.race timeout where caller moves on while losing promise keeps running. *)
TaskMarkOrphaned(task) ==
    [task EXCEPT !.orphaned = TRUE]

TaskFinish(task, donePc) ==
    [task EXCEPT !.pc = donePc, !.strongRef = FALSE, !.orphaned = FALSE]

(* -------------------------------------------------------------------------
   3. Safety Invariants
   ------------------------------------------------------------------------- *)

(* No actor touches object state while in an active-access pc once object is Destroyed. *)
NoUseAfterDestroyInv(tasks, Actors, activeAccessPcs, obj) ==
    \A a \in Actors :
        (tasks[a].pc \in activeAccessPcs) => (obj.state /= "Destroyed")

(* Every actor holding a strong reference prevents destruction (models Arc/shared_ptr). *)
CanDestroyObject(tasks, Actors, obj) ==
    /\ obj.state /= "Destroyed"
    /\ \A a \in Actors : ~tasks[a].strongRef

(* Every terminated or cancelled task must have released owned pool/lock resources. *)
NoResourceLeakOnExitInv(tasks, Actors, exitPcs) ==
    \A a \in Actors :
        (tasks[a].pc \in exitPcs) => ~tasks[a].holdsResource

(* No orphaned Promise.race branch commits state after parent transitioned past its epoch. *)
NoOrphanCommitInv(tasks, Actors, commitPcs, obj) ==
    \A a \in Actors :
        (tasks[a].orphaned /\ tasks[a].pc \in commitPcs) => EpochValid(tasks[a].epoch, obj)

=============================================================================
