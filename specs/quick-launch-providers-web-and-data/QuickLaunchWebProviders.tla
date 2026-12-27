---------------------- MODULE QuickLaunchWebProviders ----------------------
(*
  Formal specification for quick-launch-providers-web-and-data:
    - GithubNotificationsProvider._fetch_in_background (unlock/relock generation fence)
    - HackerNewsProvider._save_disk_cache (timestamp monotonicity under _disk_lock)
    - BinanceProvider._set_error (shutdown fence during in-flight _fetch_prices)
    - SnippetsProvider / EmojiProvider / WorldClockProvider (serialized lock-held atomic write)

  Covers both pre-fix counterexamples (guard CONSTANT = FALSE) and post-fix
  exhaustive verification (all guard CONSTANTs = TRUE).

  REFINEMENT MAPPING:
    Variables -> Source state (verified against repo HEAD):
      - gen                : GithubNotificationsProvider._fetch_generation
                             (src/core/services/quick_launch/providers/github_notifications.py:99,129,467,542)
      - shutdown           : _shutdown flag across GithubNotificationsProvider (github_notifications.py:93,125),
                             HackerNewsProvider (hacker_news.py:99,119), BinanceProvider (binance.py:241)
      - activeGen          : GithubNotificationsProvider._active_fetch_gen (github_notifications.py:100,131,190,241)
      - memTs, wTs, nextTs : Abstract monotonic fetch timestamp for in-memory cache commits
                             (hacker_news.py:299-307; github_notifications.py:198-200)
      - diskTs             : Persisted entry timestamp guarded in HackerNewsProvider._save_disk_cache
                             (hacker_news.py:445-447)
      - errAfterShutdown   : BinanceProvider error-state write suppression under self._shutdown
                             (binance.py:241-251)
      - lockOwner          : Persist mutex across SnippetsProvider._lock (snippets.py:118,195),
                             EmojiProvider._pinned_lock (emoji.py:58,78,102,110),
                             WorldClockProvider._pinned_lock (world_clock.py:282,298,400)
      - memVer             : Abstract version of in-memory snippets/pinned collections
      - persistedVer       : Abstract version of atomically replaced disk file
                             (snippets.py:168-198; emoji.py:76-98; world_clock.py:296-318)
      - wPhase, wGen, mPhase, mSnapVer, mutDoneCount : Worker/mutator control-state program counters
      - staleSpawned, clobberedActiveGen, staleDiskWrite, stalePersistWrite :
                             Historical transition-witness flags recording forbidden interleavings
    Atomic actions -> Source ranges (protected by listed lock or single-step check):
      - WorkerCaptureGen   : get_results() under self._lock (github_notifications.py:271-292)
      - BumpGeneration     : on_deactivate / action / sign-in finish under self._lock
                             (github_notifications.py:119,466-467,533-542)
      - WorkerSpawnFetch   : _fetch_in_background() re-acquiring self._lock (github_notifications.py:181-190)
      - WorkerFetchCommitMem : _do_fetch() result commit under self._lock (github_notifications.py:198-200,238-241)
      - WorkerFetchError   : Binance fetch_and_notify() finally block under self._lock (binance.py:239-251)
      - WorkerWriteDisk    : HackerNewsProvider._save_disk_cache() under self._disk_lock (hacker_news.py:438-468)
      - MutatorUpdateMem / MutatorFlushDisk : Lock-held mutate+snapshot+replace
                             (snippets.py:194-198; emoji.py:76-115; world_clock.py:296-318,400-406)
      - ShutdownProvider   : shutdown() under self._lock (github_notifications.py:123-131;
                             hacker_news.py:117-125; snippets.py:144-150)
    External boundary assumptions (verified empirically by tests/fv/test_ql_providers_web_fv.py):
      - HTTPS requests (GitHub/HN/Binance) and timeouts are modeled as nondeterministic success/error.
      - os.replace() temp-file atomic rename and filesystem durability semantics are assumed atomic.
      - Wall-clock time.time() / time.monotonic() ordering is abstracted to integer timestamps (MaxTs=2).
      - Refresh callbacks execute outside locks; Qt signal delivery to UI is outside this module.
*)
EXTENDS Naturals, Locks

CONSTANTS
    Workers,
    Mutators,
    MaxGen,
    GUARD_GEN_CHECK,
    GUARD_DISK_TS,
    GUARD_SERIAL_SAVE,
    GUARD_SHUTDOWN_ERR

None == "none"
NoGen == MaxGen + 1

VARIABLES
    (* Generation-fenced fetch state (GitHub / HackerNews / Binance) *)
    gen,
    shutdown,
    activeGen,
    memTs,
    diskTs,
    nextTs,
    errAfterShutdown,
    wPhase,
    wGen,
    wTs,

    (* Serialized snapshot persistence state (Snippets / Emoji / WorldClock) *)
    lockOwner,
    memVer,
    persistedVer,
    mPhase,
    mSnapVer,
    mutDoneCount,

    (* Termination / liveness helper *)
    staleSpawned,
    clobberedActiveGen,
    staleDiskWrite,
    stalePersistWrite

vars == <<
    gen, shutdown, activeGen, memTs, diskTs, nextTs, errAfterShutdown,
    wPhase, wGen, wTs,
    lockOwner, memVer, persistedVer, mPhase, mSnapVer, mutDoneCount,
    staleSpawned, clobberedActiveGen, staleDiskWrite, stalePersistWrite
>>

WorkerPhases == {"Idle", "PendingSpawn", "Running", "WaitDisk", "Done"}
MutatorPhases == {"Idle", "Snap", "Done"}
OptGen == (0..MaxGen) \cup {NoGen}
MaxTs == 2
MaxVer == 2
PersistLockSet == {"state"}

Init ==
    /\ gen = 0
    /\ shutdown = FALSE
    /\ activeGen = NoGen
    /\ memTs = 0
    /\ diskTs = 0
    /\ nextTs = 1
    /\ errAfterShutdown = FALSE
    /\ wPhase = [w \in Workers |-> "Idle"]
    /\ wGen = [w \in Workers |-> 0]
    /\ wTs = [w \in Workers |-> 0]
    /\ lockOwner = MutexInit(PersistLockSet, None)
    /\ memVer = 0
    /\ persistedVer = 0
    /\ mPhase = [m \in Mutators |-> "Idle"]
    /\ mSnapVer = [m \in Mutators |-> 0]
    /\ mutDoneCount = 0
    /\ staleSpawned = FALSE
    /\ clobberedActiveGen = FALSE
    /\ staleDiskWrite = FALSE
    /\ stalePersistWrite = FALSE

TypeOK ==
    /\ gen \in 0..MaxGen
    /\ shutdown \in BOOLEAN
    /\ activeGen \in OptGen
    /\ memTs \in 0..MaxTs
    /\ diskTs \in 0..MaxTs
    /\ nextTs \in 1..(MaxTs + 1)
    /\ errAfterShutdown \in BOOLEAN
    /\ wPhase \in [Workers -> WorkerPhases]
    /\ wGen \in [Workers -> 0..MaxGen]
    /\ wTs \in [Workers -> 0..MaxTs]
    /\ MutexTypeOK(lockOwner, PersistLockSet, Mutators, None)
    /\ memVer \in 0..MaxVer
    /\ persistedVer \in 0..MaxVer
    /\ mPhase \in [Mutators -> MutatorPhases]
    /\ mSnapVer \in [Mutators -> 0..MaxVer]
    /\ mutDoneCount \in 0..MaxVer
    /\ staleSpawned \in BOOLEAN
    /\ clobberedActiveGen \in BOOLEAN
    /\ staleDiskWrite \in BOOLEAN
    /\ stalePersistWrite \in BOOLEAN

(* -------------------------------------------------------------------------
   1. Generation-Fenced Background Fetch (GitHub / HackerNews / Binance)
   ------------------------------------------------------------------------- *)

(* get_results() reads need_fetch_gen = _fetch_generation under _lock, then releases _lock. *)
WorkerCaptureGen(w) ==
    /\ wPhase[w] = "Idle"
    /\ ~shutdown
    /\ activeGen /= gen
    /\ wPhase' = [wPhase EXCEPT ![w] = "PendingSpawn"]
    /\ wGen' = [wGen EXCEPT ![w] = gen]
    /\ UNCHANGED <<gen, shutdown, activeGen, memTs, diskTs, nextTs, errAfterShutdown,
                   wTs, lockOwner, memVer, persistedVer, mPhase, mSnapVer, mutDoneCount,
                   staleSpawned, clobberedActiveGen, staleDiskWrite, stalePersistWrite>>

(* Refresh / on_deactivate bumps _fetch_generation (modeled up to MaxGen). *)
BumpGeneration ==
    /\ ~shutdown
    /\ gen < MaxGen
    /\ gen' = gen + 1
    /\ UNCHANGED <<shutdown, activeGen, memTs, diskTs, nextTs, errAfterShutdown,
                   wPhase, wGen, wTs, lockOwner, memVer, persistedVer, mPhase, mSnapVer,
                   mutDoneCount, staleSpawned, clobberedActiveGen, staleDiskWrite, stalePersistWrite>>

(* _fetch_in_background(gen=wGen[w]) re-acquires _lock and decides whether to spawn. *)
WorkerSpawnFetch(w) ==
    /\ wPhase[w] = "PendingSpawn"
    /\ IF shutdown
       THEN
         /\ wPhase' = [wPhase EXCEPT ![w] = "Done"]
         /\ UNCHANGED <<activeGen, staleSpawned, clobberedActiveGen>>
       ELSE IF GUARD_GEN_CHECK /\ wGen[w] /= gen
       THEN
         (* Fixed: discard stale target_gen instead of clobbering _active_fetch_gen. *)
         /\ wPhase' = [wPhase EXCEPT ![w] = "Done"]
         /\ UNCHANGED <<activeGen, staleSpawned, clobberedActiveGen>>
       ELSE IF activeGen = wGen[w]
       THEN
         (* Deduplicated against an already-active fetch of the same generation. *)
         /\ wPhase' = [wPhase EXCEPT ![w] = "Done"]
         /\ UNCHANGED <<activeGen, staleSpawned, clobberedActiveGen>>
       ELSE
         (* Spawns fetch and sets _active_fetch_gen := wGen[w]. *)
         /\ wPhase' = [wPhase EXCEPT ![w] = "Running"]
         /\ staleSpawned' = (staleSpawned \/ (wGen[w] < gen))
         /\ clobberedActiveGen' = (clobberedActiveGen \/ (activeGen /= NoGen /\ activeGen > wGen[w]))
         /\ activeGen' = wGen[w]
    /\ UNCHANGED <<gen, shutdown, memTs, diskTs, nextTs, errAfterShutdown,
                   wGen, wTs, lockOwner, memVer, persistedVer, mPhase, mSnapVer,
                   mutDoneCount, staleDiskWrite, stalePersistWrite>>

(* Background fetch completes successfully: checks gen == _generation && ~shutdown,
   updates memory cache, releases _lock, then proceeds to disk write. *)
WorkerFetchCommitMem(w) ==
    /\ wPhase[w] = "Running"
    /\ IF ~shutdown /\ wGen[w] = gen /\ nextTs <= MaxTs
       THEN
         /\ memTs' = IF nextTs >= memTs THEN nextTs ELSE memTs
         /\ wTs' = [wTs EXCEPT ![w] = nextTs]
         /\ nextTs' = nextTs + 1
         /\ wPhase' = [wPhase EXCEPT ![w] = "WaitDisk"]
       ELSE
         (* Stale generation or shutdown: discard result and clear activeGen if owner. *)
         /\ wPhase' = [wPhase EXCEPT ![w] = "Done"]
         /\ UNCHANGED <<memTs, wTs, nextTs>>
    /\ activeGen' = IF activeGen = wGen[w] THEN NoGen ELSE activeGen
    /\ UNCHANGED <<gen, shutdown, diskTs, errAfterShutdown, wGen,
                   lockOwner, memVer, persistedVer, mPhase, mSnapVer, mutDoneCount,
                   staleSpawned, clobberedActiveGen, staleDiskWrite, stalePersistWrite>>

(* Background fetch encounters an error and calls _set_error() (BinanceProvider). *)
WorkerFetchError(w) ==
    /\ wPhase[w] = "Running"
    /\ wPhase' = [wPhase EXCEPT ![w] = "Done"]
    /\ activeGen' = IF activeGen = wGen[w] THEN NoGen ELSE activeGen
    /\ errAfterShutdown' =
         IF shutdown /\ ~GUARD_SHUTDOWN_ERR THEN TRUE ELSE errAfterShutdown
    /\ UNCHANGED <<gen, shutdown, memTs, diskTs, nextTs, wGen, wTs,
                   lockOwner, memVer, persistedVer, mPhase, mSnapVer, mutDoneCount,
                   staleSpawned, clobberedActiveGen, staleDiskWrite, stalePersistWrite>>

(* HackerNewsProvider._save_disk_cache acquires _disk_lock after releasing _lock. *)
WorkerWriteDisk(w) ==
    /\ wPhase[w] = "WaitDisk"
    /\ wPhase' = [wPhase EXCEPT ![w] = "Done"]
    /\ IF GUARD_DISK_TS /\ wTs[w] < diskTs
       THEN
         /\ UNCHANGED <<diskTs, staleDiskWrite>>
       ELSE
         /\ staleDiskWrite' = (staleDiskWrite \/ (wTs[w] < diskTs))
         /\ diskTs' = wTs[w]
    /\ UNCHANGED <<gen, shutdown, activeGen, memTs, nextTs, errAfterShutdown,
                   wGen, wTs, lockOwner, memVer, persistedVer, mPhase, mSnapVer,
                   mutDoneCount, staleSpawned, clobberedActiveGen, stalePersistWrite>>

(* -------------------------------------------------------------------------
   2. Serialized Snapshot Persistence (Snippets / Emoji / WorldClock)
   ------------------------------------------------------------------------- *)

(* Mutator acquires state lock, increments memVer, takes snapshot.
   With GUARD_SERIAL_SAVE = TRUE, it retains lockOwner until disk write completes. *)
MutatorUpdateMem(m) ==
    /\ mPhase[m] = "Idle"
    /\ ~shutdown
    /\ memVer < MaxVer
    /\ MutexCanAcquire(lockOwner, "state", None)
    /\ memVer' = memVer + 1
    /\ mSnapVer' = [mSnapVer EXCEPT ![m] = memVer + 1]
    /\ mPhase' = [mPhase EXCEPT ![m] = "Snap"]
    /\ lockOwner' =
         IF GUARD_SERIAL_SAVE
         THEN MutexAcquire(lockOwner, "state", m)
         ELSE lockOwner
    /\ UNCHANGED <<gen, shutdown, activeGen, memTs, diskTs, nextTs, errAfterShutdown,
                   wPhase, wGen, wTs, persistedVer, mutDoneCount,
                   staleSpawned, clobberedActiveGen, staleDiskWrite, stalePersistWrite>>

(* Mutator persists snapshot to disk (releasing state lock if held). *)
MutatorFlushDisk(m) ==
    /\ mPhase[m] = "Snap"
    /\ (~GUARD_SERIAL_SAVE \/ MutexHolds(lockOwner, "state", m))
    /\ stalePersistWrite' = (stalePersistWrite \/ (mSnapVer[m] < persistedVer))
    /\ persistedVer' = mSnapVer[m]
    /\ mPhase' = [mPhase EXCEPT ![m] = "Done"]
    /\ mutDoneCount' = mutDoneCount + 1
    /\ lockOwner' =
         IF MutexHolds(lockOwner, "state", m)
         THEN MutexRelease(lockOwner, "state", None)
         ELSE lockOwner
    /\ UNCHANGED <<gen, shutdown, activeGen, memTs, diskTs, nextTs, errAfterShutdown,
                   wPhase, wGen, wTs, memVer, mSnapVer,
                   staleSpawned, clobberedActiveGen, staleDiskWrite>>

(* -------------------------------------------------------------------------
   3. Shutdown & Terminal Stuttering
   ------------------------------------------------------------------------- *)

ShutdownProvider ==
    /\ ~shutdown
    /\ shutdown' = TRUE
    /\ gen' = IF gen < MaxGen THEN gen + 1 ELSE gen
    /\ activeGen' = NoGen
    /\ UNCHANGED <<memTs, diskTs, nextTs, errAfterShutdown, wPhase, wGen, wTs,
                   lockOwner, memVer, persistedVer, mPhase, mSnapVer, mutDoneCount,
                   staleSpawned, clobberedActiveGen, staleDiskWrite, stalePersistWrite>>

AllWorkersSettled ==
    \A w \in Workers : wPhase[w] \in {"Idle", "Done"}

AllMutatorsSettled ==
    \A m \in Mutators : mPhase[m] \in {"Idle", "Done"}

SystemTerminated ==
    /\ shutdown
    /\ AllWorkersSettled
    /\ AllMutatorsSettled
    /\ \A m \in Mutators : MutexNoLockHeld(lockOwner, m)

(* If shutdown occurred while a mutator was still Idle, let it retire cleanly to Done. *)
MutatorRetireOnShutdown(m) ==
    /\ shutdown
    /\ mPhase[m] = "Idle"
    /\ mPhase' = [mPhase EXCEPT ![m] = "Done"]
    /\ UNCHANGED <<gen, shutdown, activeGen, memTs, diskTs, nextTs, errAfterShutdown,
                   wPhase, wGen, wTs, lockOwner, memVer, persistedVer, mSnapVer,
                   mutDoneCount, staleSpawned, clobberedActiveGen, staleDiskWrite, stalePersistWrite>>

(* If shutdown occurred while a worker was still Idle, let it retire cleanly to Done. *)
WorkerRetireOnShutdown(w) ==
    /\ shutdown
    /\ wPhase[w] = "Idle"
    /\ wPhase' = [wPhase EXCEPT ![w] = "Done"]
    /\ UNCHANGED <<gen, shutdown, activeGen, memTs, diskTs, nextTs, errAfterShutdown,
                   wGen, wTs, lockOwner, memVer, persistedVer, mPhase, mSnapVer,
                   mutDoneCount, staleSpawned, clobberedActiveGen, staleDiskWrite, stalePersistWrite>>

DoneStutter ==
    /\ SystemTerminated
    /\ UNCHANGED vars

Next ==
    \/ \E w \in Workers : WorkerCaptureGen(w)
    \/ BumpGeneration
    \/ \E w \in Workers : WorkerSpawnFetch(w)
    \/ \E w \in Workers : WorkerFetchCommitMem(w)
    \/ \E w \in Workers : WorkerFetchError(w)
    \/ \E w \in Workers : WorkerWriteDisk(w)
    \/ \E m \in Mutators : MutatorUpdateMem(m)
    \/ \E m \in Mutators : MutatorFlushDisk(m)
    \/ ShutdownProvider
    \/ \E w \in Workers : WorkerRetireOnShutdown(w)
    \/ \E m \in Mutators : MutatorRetireOnShutdown(m)
    \/ DoneStutter

Fairness ==
    /\ WF_vars(ShutdownProvider)
    /\ \A w \in Workers : WF_vars(WorkerSpawnFetch(w))
    /\ \A w \in Workers : WF_vars(WorkerFetchCommitMem(w))
    /\ \A w \in Workers : WF_vars(WorkerWriteDisk(w))
    /\ \A w \in Workers : WF_vars(WorkerRetireOnShutdown(w))
    /\ \A m \in Mutators : WF_vars(MutatorFlushDisk(m))
    /\ \A m \in Mutators : WF_vars(MutatorRetireOnShutdown(m))

Spec == Init /\ [][Next]_vars /\ Fairness

(* -------------------------------------------------------------------------
   4. Safety Invariants & Liveness Properties
   ------------------------------------------------------------------------- *)

NoActiveGenClobberInv ==
    ~staleSpawned /\ ~clobberedActiveGen

DiskCacheMonotonicInv ==
    ~staleDiskWrite

PersistedMatchesLatestMemInv ==
    ~stalePersistWrite /\ (AllMutatorsSettled => persistedVer = memVer)

NoErrorWriteAfterShutdownInv ==
    ~errAfterShutdown

NoHeldLockWhenSettledInv ==
    AllMutatorsSettled => lockOwner["state"] = None

EventuallyShutdownAndDrained ==
    <>SystemTerminated

=============================================================================
