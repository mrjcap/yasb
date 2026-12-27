----------------------- MODULE SystemHardwareMonitors -----------------------
(*
  Formal verification model for YASB system-hardware-monitors subsystem (main @ e01ca820):
    1. DndService WNF listener lifecycle and callback-after-stop fencing
       (src/core/services/dnd/dnd_api.py:86-129) — HWMON-001 (existing_f35ba8f2)
    2. Cpu/Gpu/Memory singleton worker lifecycle, _users refcount, stop() _instance clobber,
       aboutToQuit leak, and GpuWorker.watch() zombie restart
       (src/core/services/{cpu,gpu,memory}/*_api.py & monitor.py, commit cea0d2f5)
       — HWMON-002 (existing_f35ba8f2), HWMON-004/005 (new_e01ca820)
    3. BatteryAPI singleton initialization atomicity
       (src/core/services/battery/battery_api.py:98-124) — HWMON-003 (existing_f35ba8f2)
    4. PowerOperations single-exit command deduplication guard
       (src/core/services/power_menu/power_commands.py:14-103) — PWR-001 (existing_f35ba8f2)

  Guard Constants (all FALSE in clean e01ca820; TRUE in verified post-fix configuration):
    - DndCallbackStopGuard:      _wnf_lock + _wnf_is_active + _wnf_generation checks
    - WorkerReleasedGuard:       _released flag + locked is_quitting() re-check +
                                 cls._instance is self + aboutToQuit disconnect + safe refcount
    - BatterySingletonLockGuard: _instance_lock around __new__ / __init__
    - PowerExitDedupGuard:       _exit_lock + _pending_exit_cmd + _exit_dispatched

  REFINEMENT MAPPING:
    Variables -> Source state (verified against repo HEAD):
      - locks                    : Abstract mutex map for DndService._wnf_lock
                                   (src/core/services/dnd/dnd_api.py:25),
                                   BatteryAPI._instance_lock (src/core/services/battery/battery_api.py:111),
                                   power_commands._exit_lock (src/core/services/power_menu/power_commands.py:21)
      - dndState, dndGen, dndSubs, dndStopReq :
                                   DndService._wnf_is_active, _wnf_generation, active subscription count
                                   (dnd_api.py:28-29,86-167)
      - dndInitPc, dndCbPc, dndCbGen, dndEmitAfterStop :
                                   WNF listener init/callback PCs and callback-after-stop witness
      - wState, wUsers, wInst, wQuitting, wStopSet, wReleased, wApiOpen, wCallerPc, wAboutToQuitConn :
                                   CpuWorker / GpuWorker / MemoryWorker singleton fields
                                   (cpu_api.py:323-506; gpu_api.py:555-730; memory_api.py:245-424)
      - wZombieStart, wInstClobbered, wAboutToQuitLeak :
                                   Witnesses for zombie restart, _instance clobber, and aboutToQuit leak
      - batPhase, batPc, batHalfInitError :
                                   BatteryAPI._instance / _initialized under _instance_lock
                                   (battery_api.py:111-144)
      - pwrState, pwrDispatches  : _pending_exit_cmd and _exit_dispatched (power_commands.py:22-53)
    Atomic actions -> Source ranges:
      - DndInitCheck / DndInitSubscribe / DndStopBegin / DndStopFinish :
                                   initialize_wnf_listener() / shutdown_wnf_listener() under _wnf_lock
                                   (dnd_api.py:107-167)
      - DndCbEnter / DndCbFinish : _wnf_callback() checking _wnf_is_active & _wnf_generation (dnd_api.py:86-105)
      - WorkerSubCheck / WorkerSubApply / WorkerQuit / WorkerStopFinish / WorkerReplaceWithW2 / WorkerLateReleaseW1 :
                                   get_instance(), subscribe(), release(), stop(), _release_singleton()
                                   (cpu_api.py:333-505; gpu_api.py:568-730; memory_api.py:250-423)
      - BatCreateBegin / BatFinishFields / BatJoinExisting / BatUseLock :
                                   BatteryAPI.__new__ / __init__ / instance (battery_api.py:115-144)
      - PwrArm / PwrDispatch     : _exit_with_command() / run_pending_exit_command() under _exit_lock
                                   (power_commands.py:26-53)
    External boundary assumptions (verified empirically by tests/fv/test_hw_monitors_fv.py
    and tests/fv/test_disk_battery_energy_fv.py):
      - Windows WNF subscription/unsubscription APIs, PDH/DXGI/NVML/ADL probes, and IOCTL battery reads
        are abstracted to state transitions.
      - Single representative singleton hardware worker models shared Cpu/Gpu/Memory lifecycle pattern.
      - Power-command OS subprocess execution is abstracted to dispatch count (pwrDispatches).
*)
EXTENDS Naturals, Locks

CONSTANTS
    DndActors,
    BatActors,
    None,
    DndCallbackStopGuard,
    WorkerReleasedGuard,
    BatterySingletonLockGuard,
    PowerExitDedupGuard

VARIABLES
    locks,
    \* Slice 1: DndService WNF listener & callback
    dndState,
    dndGen,
    dndSubs,
    dndInitPc,
    dndCbPc,
    dndCbGen,
    dndStopReq,
    dndEmitAfterStop,
    \* Slice 2: Singleton HardwareWorker (Cpu/Gpu/Memory) — cea0d2f5
    wState,
    wUsers,
    wInst,
    wQuitting,
    wStopSet,
    wReleased,
    wApiOpen,
    wCallerPc,
    wAboutToQuitConn,
    wZombieStart,
    wInstClobbered,
    wAboutToQuitLeak,
    \* Slice 3: BatteryAPI singleton initialization
    batPhase,
    batPc,
    batHalfInitError,
    \* Slice 4: PowerOperations single-exit command guard
    pwrState,
    pwrDispatches

dndVars == <<dndState, dndGen, dndSubs, dndInitPc, dndCbPc, dndCbGen, dndStopReq, dndEmitAfterStop>>
wVars == <<wState, wUsers, wInst, wQuitting, wStopSet, wReleased, wApiOpen, wCallerPc, wAboutToQuitConn, wZombieStart, wInstClobbered, wAboutToQuitLeak>>
batVars == <<batPhase, batPc, batHalfInitError>>
pwrVars == <<pwrState, pwrDispatches>>

vars == <<
    locks,
    dndState, dndGen, dndSubs, dndInitPc, dndCbPc, dndCbGen, dndStopReq, dndEmitAfterStop,
    wState, wUsers, wInst, wQuitting, wStopSet, wReleased, wApiOpen, wCallerPc, wAboutToQuitConn, wZombieStart, wInstClobbered, wAboutToQuitLeak,
    batPhase, batPc, batHalfInitError,
    pwrState, pwrDispatches
>>

LockNames == {"dnd", "bat", "pwr"}
AllActors == DndActors \cup BatActors

Init ==
    /\ locks = MutexInit(LockNames, None)
    \* DndService starts stopped, unsubscribed
    /\ dndState = "Stopped"
    /\ dndGen = 0
    /\ dndSubs = 0
    /\ dndInitPc = [a \in DndActors |-> "Idle"]
    /\ dndCbPc = "Idle"
    /\ dndCbGen = 0
    /\ dndStopReq = FALSE
    /\ dndEmitAfterStop = FALSE
    \* HardwareWorker W1 starts with 1 active user (Monitor 1) or Idle
    /\ wState = "Idle"
    /\ wUsers = 1
    /\ wInst = "W1"
    /\ wQuitting = FALSE
    /\ wStopSet = FALSE
    /\ wReleased = FALSE
    /\ wApiOpen = FALSE
    /\ wCallerPc = "Idle"
    /\ wAboutToQuitConn = TRUE
    /\ wZombieStart = FALSE
    /\ wInstClobbered = FALSE
    /\ wAboutToQuitLeak = FALSE
    \* BatteryAPI starts uninitialized
    /\ batPhase = "Uninit"
    /\ batPc = [a \in BatActors |-> "Idle"]
    /\ batHalfInitError = FALSE
    \* PowerOperations starts ready
    /\ pwrState = "Ready"
    /\ pwrDispatches = 0

TypeOK ==
    /\ MutexTypeOK(locks, LockNames, AllActors, None)
    /\ dndState \in {"Stopped", "Active", "Stopping"}
    /\ dndGen \in 0..2
    /\ dndSubs \in 0..2
    /\ dndInitPc \in [DndActors -> {"Idle", "PassedCheck", "Done"}]
    /\ dndCbPc \in {"Idle", "Reading", "Emitted", "Aborted"}
    /\ dndCbGen \in 0..2
    /\ dndStopReq \in BOOLEAN
    /\ dndEmitAfterStop \in BOOLEAN
    /\ wState \in {"Idle", "Running", "Stopping", "Released"}
    /\ wUsers \in 0..1
    /\ wInst \in {"None", "W1", "W2"}
    /\ wQuitting \in BOOLEAN
    /\ wStopSet \in BOOLEAN
    /\ wReleased \in BOOLEAN
    /\ wApiOpen \in BOOLEAN
    /\ wCallerPc \in {"Idle", "CheckedNotQuit", "Subscribed", "Rejected"}
    /\ wAboutToQuitConn \in BOOLEAN
    /\ wZombieStart \in BOOLEAN
    /\ wInstClobbered \in BOOLEAN
    /\ wAboutToQuitLeak \in BOOLEAN
    /\ batPhase \in {"Uninit", "Allocating", "Initialized"}
    /\ batPc \in [BatActors -> {"Idle", "GotInstance", "UsingLock", "Done"}]
    /\ batHalfInitError \in BOOLEAN
    /\ pwrState \in {"Ready", "Armed", "Dispatched"}
    /\ pwrDispatches \in 0..2

(* -------------------------------------------------------------------------
   Slice 1: DndService WNF Listener & Callback (dnd_api.py)
   ------------------------------------------------------------------------- *)

DndInitCheck(a) ==
    /\ dndInitPc[a] = "Idle"
    /\ dndState = "Stopped"
    /\ ~dndStopReq
    /\ IF DndCallbackStopGuard
       THEN /\ MutexCanAcquire(locks, "dnd", None)
            /\ locks' = MutexAcquire(locks, "dnd", a)
       ELSE UNCHANGED locks
    /\ dndInitPc' = [dndInitPc EXCEPT ![a] = "PassedCheck"]
    /\ UNCHANGED <<dndState, dndGen, dndSubs, dndCbPc, dndCbGen, dndStopReq, dndEmitAfterStop, wVars, batVars, pwrVars>>

DndInitSubscribe(a) ==
    /\ dndInitPc[a] = "PassedCheck"
    /\ IF DndCallbackStopGuard
       THEN /\ MutexHolds(locks, "dnd", a)
            /\ locks' = MutexRelease(locks, "dnd", None)
       ELSE UNCHANGED locks
    /\ dndSubs < 2
    /\ dndSubs' = dndSubs + 1
    /\ dndState' = "Active"
    /\ dndGen' = IF dndGen < 2 THEN dndGen + 1 ELSE dndGen
    /\ dndInitPc' = [dndInitPc EXCEPT ![a] = "Done"]
    /\ UNCHANGED <<dndCbPc, dndCbGen, dndStopReq, dndEmitAfterStop, wVars, batVars, pwrVars>>

DndCbEnter ==
    /\ dndCbPc = "Idle"
    /\ dndSubs > 0
    /\ IF DndCallbackStopGuard
       THEN dndState = "Active" /\ ~dndStopReq
       ELSE TRUE
    /\ dndCbPc' = "Reading"
    /\ dndCbGen' = dndGen
    /\ UNCHANGED <<locks, dndState, dndGen, dndSubs, dndInitPc, dndStopReq, dndEmitAfterStop, wVars, batVars, pwrVars>>

DndCbFinish ==
    /\ dndCbPc = "Reading"
    /\ IF DndCallbackStopGuard
       THEN IF dndState = "Active" /\ dndCbGen = dndGen
            THEN /\ dndCbPc' = "Emitted"
                 /\ UNCHANGED dndEmitAfterStop
            ELSE /\ dndCbPc' = "Aborted"
                 /\ UNCHANGED dndEmitAfterStop
       ELSE /\ dndCbPc' = "Emitted"
            /\ dndEmitAfterStop' = (dndEmitAfterStop \/ dndStopReq \/ dndState /= "Active")
    /\ UNCHANGED <<locks, dndState, dndGen, dndSubs, dndInitPc, dndCbGen, dndStopReq, wVars, batVars, pwrVars>>

DndStopBegin ==
    /\ dndState = "Active"
    /\ ~dndStopReq
    /\ IF DndCallbackStopGuard
       THEN /\ MutexCanAcquire(locks, "dnd", None)
            /\ dndState' = "Stopping"
            /\ dndGen' = IF dndGen < 2 THEN dndGen + 1 ELSE dndGen
       ELSE UNCHANGED <<dndState, dndGen>>
    /\ dndStopReq' = TRUE
    /\ UNCHANGED <<locks, dndSubs, dndInitPc, dndCbPc, dndCbGen, dndEmitAfterStop, wVars, batVars, pwrVars>>

DndStopFinish ==
    /\ dndStopReq
    /\ dndState \in {"Active", "Stopping"}
    /\ dndState' = "Stopped"
    /\ dndSubs' = 0
    /\ UNCHANGED <<locks, dndGen, dndInitPc, dndCbPc, dndCbGen, dndStopReq, dndEmitAfterStop, wVars, batVars, pwrVars>>

(* -------------------------------------------------------------------------
   Slice 2: Singleton HardwareWorker (Cpu/Gpu/Memory) — cea0d2f5
   Models:
     - GpuWorker.watch() / subscribe() racing stop() / aboutToQuit (HWMON-002)
     - stop() unconditionally setting cls._instance = None after W2 replaced W1 (HWMON-004)
     - release() / stop() leaving aboutToQuit connected (HWMON-005)
   ------------------------------------------------------------------------- *)

WorkerSubCheck ==
    /\ wCallerPc = "Idle"
    /\ ~wQuitting
    /\ wCallerPc' = "CheckedNotQuit"
    /\ UNCHANGED <<locks, dndVars, wState, wUsers, wInst, wQuitting, wStopSet, wReleased, wApiOpen, wAboutToQuitConn, wZombieStart, wInstClobbered, wAboutToQuitLeak, batVars, pwrVars>>

WorkerSubApply ==
    /\ wCallerPc = "CheckedNotQuit"
    /\ IF WorkerReleasedGuard
       THEN IF wQuitting \/ wReleased \/ wState = "Released"
            THEN /\ wCallerPc' = "Rejected"
                 /\ UNCHANGED <<wState, wStopSet, wApiOpen, wZombieStart>>
            ELSE /\ wCallerPc' = "Subscribed"
                 /\ IF wState = "Idle"
                    THEN /\ wState' = "Running"
                         /\ wStopSet' = FALSE
                         /\ wApiOpen' = TRUE
                    ELSE UNCHANGED <<wState, wStopSet, wApiOpen>>
                 /\ UNCHANGED wZombieStart
       ELSE /\ wCallerPc' = "Subscribed"
            /\ IF wState \in {"Idle", "Released"}
               THEN /\ wState' = "Running"
                    /\ wStopSet' = FALSE
                    /\ wApiOpen' = TRUE
                    /\ wZombieStart' = (wZombieStart \/ wState = "Released" \/ wQuitting)
               ELSE UNCHANGED <<wState, wStopSet, wApiOpen, wZombieStart>>
    /\ UNCHANGED <<locks, dndVars, wUsers, wInst, wQuitting, wReleased, wAboutToQuitConn, wInstClobbered, wAboutToQuitLeak, batVars, pwrVars>>

WorkerQuit ==
    /\ ~wQuitting
    /\ wState \in {"Idle", "Running"}
    /\ wQuitting' = TRUE
    /\ wStopSet' = TRUE
    /\ wReleased' = IF WorkerReleasedGuard THEN TRUE ELSE wReleased
    /\ wState' = IF wState = "Running" THEN "Stopping" ELSE "Released"
    /\ IF WorkerReleasedGuard
       THEN /\ wAboutToQuitConn' = FALSE
            /\ wInst' = IF wInst = "W1" THEN "None" ELSE wInst
            /\ UNCHANGED wAboutToQuitLeak
       ELSE /\ wAboutToQuitLeak' = (wAboutToQuitLeak \/ (wState = "Idle" /\ wAboutToQuitConn))
            /\ UNCHANGED <<wAboutToQuitConn, wInst>>
    /\ UNCHANGED <<locks, dndVars, wUsers, wApiOpen, wCallerPc, wZombieStart, wInstClobbered, batVars, pwrVars>>

WorkerStopFinish ==
    /\ wState = "Stopping"
    /\ wState' = "Released"
    /\ wApiOpen' = FALSE
    /\ wReleased' = TRUE
    /\ IF WorkerReleasedGuard
       THEN /\ wInst' = IF wInst = "W1" THEN "None" ELSE wInst
            /\ wAboutToQuitConn' = FALSE
            /\ UNCHANGED wAboutToQuitLeak
       ELSE /\ wInst' = "None"
            /\ wAboutToQuitLeak' = (wAboutToQuitLeak \/ wAboutToQuitConn)
            /\ UNCHANGED wAboutToQuitConn
    /\ UNCHANGED <<locks, dndVars, wUsers, wQuitting, wStopSet, wCallerPc, wZombieStart, wInstClobbered, batVars, pwrVars>>

WorkerReplaceWithW2 ==
    \* A new monitor calls get_instance() after W1.stop() cleared _instance = None
    /\ wState = "Released"
    /\ wInst = "None"
    /\ wInst' = "W2"
    /\ UNCHANGED <<locks, dndVars, wState, wUsers, wQuitting, wStopSet, wReleased, wApiOpen, wCallerPc, wAboutToQuitConn, wZombieStart, wInstClobbered, wAboutToQuitLeak, batVars, pwrVars>>

WorkerLateReleaseW1 ==
    \* Monitor 1's destroyed signal fires W1.release() after stop() left wUsers = 1 (cea0d2f5)
    /\ wState = "Released"
    /\ wUsers = 1
    /\ wUsers' = 0
    /\ IF WorkerReleasedGuard
       THEN /\ IF wInst = "W1" THEN wInst' = "None" ELSE UNCHANGED wInst
            /\ UNCHANGED wInstClobbered
       ELSE /\ wInstClobbered' = (wInstClobbered \/ wInst = "W2")
            /\ wInst' = "None"
    /\ UNCHANGED <<locks, dndVars, wState, wQuitting, wStopSet, wReleased, wApiOpen, wCallerPc, wAboutToQuitConn, wZombieStart, wAboutToQuitLeak, batVars, pwrVars>>

(* -------------------------------------------------------------------------
   Slice 3: BatteryAPI Singleton Initialization (battery_api.py)
   ------------------------------------------------------------------------- *)

BatCreateBegin(a) ==
    /\ batPc[a] = "Idle"
    /\ batPhase = "Uninit"
    /\ IF BatterySingletonLockGuard
       THEN /\ MutexCanAcquire(locks, "bat", None)
            /\ locks' = MutexAcquire(locks, "bat", a)
       ELSE UNCHANGED locks
    /\ batPhase' = "Allocating"
    /\ batPc' = [batPc EXCEPT ![a] = "GotInstance"]
    /\ UNCHANGED <<dndVars, wVars, batHalfInitError, pwrVars>>

BatFinishFields(a) ==
    /\ batPc[a] = "GotInstance"
    /\ batPhase = "Allocating"
    /\ IF BatterySingletonLockGuard
       THEN /\ MutexHolds(locks, "bat", a)
            /\ locks' = MutexRelease(locks, "bat", None)
       ELSE UNCHANGED locks
    /\ batPhase' = "Initialized"
    /\ batPc' = [batPc EXCEPT ![a] = "UsingLock"]
    /\ UNCHANGED <<dndVars, wVars, batHalfInitError, pwrVars>>

BatJoinExisting(a) ==
    /\ batPc[a] = "Idle"
    /\ batPhase \in {"Allocating", "Initialized"}
    /\ IF BatterySingletonLockGuard
       THEN /\ MutexCanAcquire(locks, "bat", None)
            /\ batPhase = "Initialized"
       ELSE TRUE
    /\ batPc' = [batPc EXCEPT ![a] = "UsingLock"]
    /\ UNCHANGED <<locks, dndVars, wVars, batPhase, batHalfInitError, pwrVars>>

BatUseLock(a) ==
    /\ batPc[a] = "UsingLock"
    /\ batHalfInitError' = (batHalfInitError \/ batPhase = "Allocating")
    /\ batPc' = [batPc EXCEPT ![a] = "Done"]
    /\ UNCHANGED <<locks, dndVars, wVars, batPhase, pwrVars>>

(* -------------------------------------------------------------------------
   Slice 4: PowerOperations Exit Command Guard (power_commands.py)
   ------------------------------------------------------------------------- *)

PwrArm ==
    /\ pwrState = "Ready"
    /\ pwrState' = "Armed"
    /\ UNCHANGED <<locks, dndVars, wVars, batVars, pwrDispatches>>

PwrDispatch ==
    /\ pwrState \in {"Armed", "Dispatched"}
    /\ IF PowerExitDedupGuard
       THEN /\ pwrState = "Armed"
            /\ pwrDispatches' = pwrDispatches + 1
       ELSE /\ pwrDispatches < 2
            /\ pwrDispatches' = pwrDispatches + 1
    /\ pwrState' = "Dispatched"
    /\ UNCHANGED <<locks, dndVars, wVars, batVars>>

AllDone ==
    /\ dndStopReq /\ dndState = "Stopped" /\ dndCbPc \in {"Idle", "Emitted", "Aborted"}
    /\ wQuitting /\ wState = "Released" /\ ~wApiOpen /\ wCallerPc \in {"Idle", "Subscribed", "Rejected"}
    /\ \A a \in BatActors : batPc[a] = "Done"
    /\ pwrState = "Dispatched"

DoneStutter ==
    /\ AllDone
    /\ UNCHANGED vars

Next ==
    \/ \E a \in DndActors : DndInitCheck(a) \/ DndInitSubscribe(a)
    \/ DndCbEnter
    \/ DndCbFinish
    \/ DndStopBegin
    \/ DndStopFinish
    \/ WorkerSubCheck
    \/ WorkerSubApply
    \/ WorkerQuit
    \/ WorkerStopFinish
    \/ WorkerReplaceWithW2
    \/ WorkerLateReleaseW1
    \/ \E a \in BatActors : BatCreateBegin(a) \/ BatFinishFields(a) \/ BatJoinExisting(a) \/ BatUseLock(a)
    \/ PwrArm
    \/ PwrDispatch
    \/ DoneStutter

Fairness ==
    /\ \A a \in DndActors : WF_vars(DndInitSubscribe(a))
    /\ WF_vars(DndCbFinish)
    /\ WF_vars(DndStopFinish)
    /\ WF_vars(WorkerSubApply)
    /\ WF_vars(WorkerStopFinish)
    /\ \A a \in BatActors : WF_vars(BatFinishFields(a)) /\ WF_vars(BatUseLock(a))

Spec == Init /\ [][Next]_vars /\ Fairness

(* -------------------------------------------------------------------------
   Safety Invariants
   ------------------------------------------------------------------------- *)

NoDndDuplicateSubscription == dndSubs <= 1

NoDndEmitAfterStop == ~dndEmitAfterStop

NoZombieWorker == ~wZombieStart

NoInstanceClobber == ~wInstClobbered

NoAboutToQuitLeak == ~wAboutToQuitLeak

NoApiOpenWhenReleased == (wState = "Released") => ~wApiOpen

NoHalfInitializedBatteryApi == ~batHalfInitError

AtMostOneExitDispatch == pwrDispatches <= 1

(* -------------------------------------------------------------------------
   Temporal Liveness Property
   ------------------------------------------------------------------------- *)

ShutdownEventuallyCompletes ==
    /\ [](dndStopReq => <> (dndState = "Stopped" /\ dndCbPc \in {"Idle", "Emitted", "Aborted"}))
    /\ [](wQuitting => <> (wState = "Released" /\ ~wApiOpen))
    /\ \A a \in BatActors : [](batPc[a] /= "Idle" => <> (batPc[a] = "Done"))

DndInitEventuallyCompletes ==
    \A a \in DndActors : [](dndInitPc[a] = "PassedCheck" => <> (dndInitPc[a] = "Done"))

DndCallbackEventuallyCompletes ==
    [](dndCbPc = "Reading" => <> (dndCbPc \in {"Emitted", "Aborted"}))

WorkerSubEventuallyResolves ==
    [](wCallerPc = "CheckedNotQuit" => <> (wCallerPc \in {"Subscribed", "Rejected"}))

=============================================================================
