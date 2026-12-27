------------------------------- MODULE Locks -------------------------------
(*
  Reusable pure TLA+ lock helpers for formal-verify-repo.
  Covers:
    1. Non-reentrant exclusive mutexes (std::sync::Mutex, tokio::sync::Mutex,
       Go sync.Mutex, Kotlin kotlinx.coroutines.sync.Mutex, std::mutex)
    2. Reentrant depth-counted mutexes (Java synchronized/ReentrantLock,
       C++ std::recursive_mutex)
    3. Writer-priority RwLocks (Rust parking_lot::RwLock, Go sync.RWMutex),
       faithfully reproducing recursive-read self-deadlocks when a writer waits
    4. Lock-order rank tracking for AB-BA inversion detection and callback
       boundary checks (NoLocksHeldBy)
*)
EXTENDS Naturals, Sequences

(* -------------------------------------------------------------------------
   1. Exclusive Non-Reentrant Mutexes
   State representation: owner \in [Locks -> Actors \cup {None}]
   ------------------------------------------------------------------------- *)

MutexInit(Locks, None) ==
    [l \in Locks |-> None]

MutexTypeOK(owner, Locks, Actors, None) ==
    owner \in [Locks -> Actors \cup {None}]

MutexCanAcquire(owner, lock, None) ==
    owner[lock] = None

MutexAcquire(owner, lock, actor) ==
    [owner EXCEPT ![lock] = actor]

MutexCanRelease(owner, lock, actor) ==
    owner[lock] = actor

MutexRelease(owner, lock, None) ==
    [owner EXCEPT ![lock] = None]

MutexHolds(owner, lock, actor) ==
    owner[lock] = actor

MutexNoLockHeld(owner, actor) ==
    \A l \in DOMAIN owner : owner[l] /= actor

(* -------------------------------------------------------------------------
   2. Reentrant Depth-Counted Mutexes
   State representation: rm \in [Locks -> [owner: Actors \cup {None}, depth: Nat]]
   ------------------------------------------------------------------------- *)

RMutexInit(Locks, None) ==
    [l \in Locks |-> [owner |-> None, depth |-> 0]]

RMutexCanAcquire(rm, lock, actor, None, MaxDepth) ==
    \/ rm[lock].owner = None
    \/ (rm[lock].owner = actor /\ rm[lock].depth < MaxDepth)

RMutexAcquire(rm, lock, actor) ==
    [rm EXCEPT ![lock] = [owner |-> actor, depth |-> @.depth + 1]]

RMutexCanRelease(rm, lock, actor) ==
    rm[lock].owner = actor /\ rm[lock].depth > 0

RMutexRelease(rm, lock, None) ==
    [rm EXCEPT ![lock] =
        IF @.depth = 1
        THEN [owner |-> None, depth |-> 0]
        ELSE [owner |-> @.owner, depth |-> @.depth - 1]]

RMutexWellFormedInv(rm, Locks, None) ==
    \A l \in Locks :
        (rm[l].owner = None) <=> (rm[l].depth = 0)

(* -------------------------------------------------------------------------
   3. Writer-Priority RwLocks (parking_lot::RwLock, Go sync.RWMutex)
   State representation per lock:
     [readers: [Actors -> Nat], writer: Actors \cup {None}, pendingWriters: SUBSET Actors]
   ------------------------------------------------------------------------- *)

RWInit(Locks, Actors, None) ==
    [l \in Locks |->
        [readers |-> [a \in Actors |-> 0],
         writer |-> None,
         pendingWriters |-> {}]]

RWHasNoReaders(rw, lock) ==
    \A a \in DOMAIN rw[lock].readers : rw[lock].readers[a] = 0

(* Strict writer-priority read: blocks even same-actor recursive read if a writer waits. *)
RWCanAcquireRead(rw, lock, actor, None, MaxReadDepth) ==
    /\ rw[lock].writer = None
    /\ rw[lock].pendingWriters = {}
    /\ rw[lock].readers[actor] < MaxReadDepth

(* Explicit recursive read (e.g. parking_lot::RwLock::read_recursive): bypasses pendingWriters if already reading. *)
RWCanAcquireReadRecursive(rw, lock, actor, None, MaxReadDepth) ==
    /\ rw[lock].writer = None
    /\ (rw[lock].pendingWriters = {} \/ rw[lock].readers[actor] > 0)
    /\ rw[lock].readers[actor] < MaxReadDepth

RWAcquireRead(rw, lock, actor) ==
    [rw EXCEPT ![lock].readers[actor] = @ + 1]

RWCanReleaseRead(rw, lock, actor) ==
    rw[lock].readers[actor] > 0

RWReleaseRead(rw, lock, actor) ==
    [rw EXCEPT ![lock].readers[actor] = @ - 1]

RWRequestWrite(rw, lock, actor) ==
    [rw EXCEPT ![lock].pendingWriters = @ \cup {actor}]

RWCancelWriteRequest(rw, lock, actor) ==
    [rw EXCEPT ![lock].pendingWriters = @ \ {actor}]

RWCanAcquireWrite(rw, lock, actor, None) ==
    /\ rw[lock].writer = None
    /\ RWHasNoReaders(rw, lock)
    /\ actor \in rw[lock].pendingWriters

RWAcquireWrite(rw, lock, actor) ==
    [rw EXCEPT
        ![lock].writer = actor,
        ![lock].pendingWriters = @ \ {actor}]

RWCanReleaseWrite(rw, lock, actor) ==
    rw[lock].writer = actor

RWReleaseWrite(rw, lock, None) ==
    [rw EXCEPT ![lock].writer = None]

RWExclusivityInv(rw, Locks, None) ==
    \A l \in Locks :
        rw[l].writer /= None => RWHasNoReaders(rw, l)

(* -------------------------------------------------------------------------
   4. Lock-Order Tracking (AB-BA Inversion & Callback Boundary Checks)
   State representation: held \in [Actors -> Seq(Locks)]
   ------------------------------------------------------------------------- *)

HeldOrderInit(Actors) ==
    [a \in Actors |-> <<>>]

HeldOrderContains(held, actor, lock) ==
    \E i \in 1..Len(held[actor]) : held[actor][i] = lock

HeldOrderPush(held, actor, lock) ==
    [held EXCEPT ![actor] = Append(@, lock)]

HeldOrderRemove(held, actor, lock) ==
    LET Keep(x) == x /= lock
    IN [held EXCEPT ![actor] = SelectSeq(@, Keep)]

NoLocksHeldBy(held, actor) ==
    Len(held[actor]) = 0

(* Rank \in [Locks -> Nat]: every nested acquisition must strictly increase rank. *)
RespectsLockRankInv(held, Actors, Rank) ==
    \A a \in Actors :
        \A i \in 1..Len(held[a]) :
            \A j \in 1..Len(held[a]) :
                (i < j) => (Rank[held[a][i]] < Rank[held[a][j]])

=============================================================================
