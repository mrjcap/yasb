------------------------ MODULE AudioLoopbackWasapi ------------------------
(*
  Formal specification of the YASB audio-loopback-and-wasapi subsystem:
    1. src/core/services/audio_visualizer/loopback.py (AudioVisualizerCaptureService)
       - attach() / _ensure_thread() / _register_device_watcher() racing shutdown()
       - Capture thread lifecycle: CoInitializeEx -> _open -> _drain -> _publish_frame
         -> _close -> _mark_stopped -> CoUninitialize -> _on_capture_thread_exit
       - Event handle lifetime (no use-after-close, no double-close)
       - Default device switch / request_reopen() / _device_dirty handling
    2. src/core/services/volume/service.py & src/core/services/microphone/service.py
       - Prefetch worker (_initialize_audio) generation-fenced cache commit & COM cleanup
       - _SharedDeviceCallback._last_device_id concurrent default-change vs removal

  Defect-parameterized guards (all TRUE in post-fix .cfg):
    - GUARD_SHUTDOWN_FENCE: AUD-WASAPI-001 (loopback.py attach/_ensure_thread/shutdown)
    - GUARD_PUBLISH_RUNNING: AUD-WASAPI-002 (loopback.py _publish_frame/_publish_silence)
    - GUARD_DEV_CB_LOCK: AUD-WASAPI-003 (volume/service.py & microphone/service.py _SharedDeviceCallback)
    - GUARD_CACHE_GEN: verified existing guard (volume/service.py:180-185, microphone/service.py:108-113)
    - GUARD_COM_UNINIT_AFTER_DRAIN: verified existing guard (loopback.py:725-731)
    - GUARD_HANDLE_CLOSE_AFTER_EXIT: verified existing guard (loopback.py:378-402, 677-695)

  REFINEMENT MAPPING
    Source modules & tests:
      - src/core/services/audio_visualizer/loopback.py
      - src/core/services/volume/service.py
      - src/core/services/microphone/service.py
      - tests/services/test_audio_loopback_w2_fixes.py
      - tests/services/test_volume_microphone_w2_fixes.py
      - tests/fv/test_audio_wasapi_fv.py
    State variables:
      - running, hasReader, attachPc,
        attachGen, shutdownGen,
        shutdownPc, watcherReg          -> AudioVisualizerCaptureService._running, _readers,
                                           _shutdown_gen, _shutdown_waiters, _watcher (loopback.py:331-342,443-478,598-695)
      - handleState, doubleClose        -> _audio_event / _wake_event / _stop_event lifecycle
                                           (loopback.py:346-402,684-695)
      - workerPc, comLive, comError,
        clientOpen, activeFlag,
        publishedAfterStop, devDirty,
        device, boundDevice             -> _capture_thread() / _capture_loop() / _publish_frame()
                                           (loopback.py:718-825,965-975)
      - prefetchPc, prefetchGen,
        cacheGen, cacheVal              -> AudioOutputService / AudioInputService _initialize_audio()
                                           & _cache_generation (volume/service.py:152-203, microphone/service.py:80-131)
      - cbLock, cbPc, cbLastDev,
        cbRemovedD1, cbReplugged,
        cbDroppedReplug                 -> _SharedDeviceCallback._state_lock & _last_device_id
                                           (volume/service.py:455-501, microphone/service.py:312-360)
    Atomic actions:
      - AttachBegin / AttachFinish      -> attach() / _ensure_thread() (loopback.py:443-478,598-641)
      - ShutdownBegin / ShutdownFinish  -> shutdown() & handle teardown (loopback.py:643-695)
      - WorkerCoInit / WorkerOpen /
        WorkerDrainPacket /
        WorkerPublishFrame /
        WorkerReopen / WorkerBeginStop /
        WorkerCloseClient /
        WorkerCoUninit / WorkerExit     -> _capture_thread(), _capture_loop(), _publish_frame(),
                                           _on_capture_thread_exit() (loopback.py:391-402,718-825,965-975)
      - DeviceSwitch                    -> request_reopen() (loopback.py:589-596)
      - PrefetchStart / CacheInvalidate /
        PrefetchCommit                  -> _initialize_audio() & _invalidate_cache()
                                           (volume/service.py:152-203, microphone/service.py:80-131)
      - CbDefaultCheck / CbDefaultStore /
        CbRemoveD1 / CbReplugDefaultD1  -> _SharedDeviceCallback on_default_device_changed() &
                                           on_device_removed() (volume/service.py:463-501, microphone/service.py:320-360)
    External boundary assumptions:
      - COM apartment lifetime is per-thread: CoUninitialize() must follow client.close()
        (loopback.py:725-731).
      - Win32 WaitForMultipleObjects requires all event handles to remain open until the
        capture thread exits.
      - UnregisterEndpointNotificationCallback completes before shutdown() returns.
*)
EXTENDS Naturals, Locks

CONSTANTS
    GUARD_SHUTDOWN_FENCE,
    GUARD_PUBLISH_RUNNING,
    GUARD_DEV_CB_LOCK,
    GUARD_CACHE_GEN,
    GUARD_COM_UNINIT_AFTER_DRAIN,
    GUARD_HANDLE_CLOSE_AFTER_EXIT

VARIABLES
    (* Loopback service lifecycle *)
    running,
    hasReader,
    attachPc,
    attachGen,
    shutdownGen,
    shutdownPc,
    watcherReg,
    handleState,        \* "None" | "Open" | "Closed" | "UseAfterClose"
    doubleClose,
    zombieSpawned,

    (* Capture thread state *)
    workerPc,
    comLive,
    comError,
    clientOpen,
    activeFlag,
    publishedAfterStop,
    devDirty,
    device,
    boundDevice,

    (* Volume/Mic prefetch & generation-fenced cache *)
    prefetchPc,
    prefetchGen,
    cacheGen,
    cacheVal,

    (* Volume/Mic _SharedDeviceCallback concurrency *)
    cbLock,
    cbPc,
    cbLastDev,
    cbRemovedD1,
    cbReplugged,
    cbDroppedReplug

vars == <<
    running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
    watcherReg, handleState, doubleClose, zombieSpawned,
    workerPc, comLive, comError, clientOpen, activeFlag, publishedAfterStop,
    devDirty, device, boundDevice,
    prefetchPc, prefetchGen, cacheGen, cacheVal,
    cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
>>

Devices == {"D1", "D2"}
None == "None"
CbActors == {"DefCb", "RemCb"}
CbLocks == {"StateLock"}

Init ==
    /\ running = FALSE
    /\ hasReader = FALSE
    /\ attachPc = "Idle"
    /\ attachGen = 0
    /\ shutdownGen = 0
    /\ shutdownPc = "Idle"
    /\ watcherReg = FALSE
    /\ handleState = "Open"
    /\ doubleClose = FALSE
    /\ zombieSpawned = FALSE
    /\ workerPc = "Off"
    /\ comLive = FALSE
    /\ comError = FALSE
    /\ clientOpen = FALSE
    /\ activeFlag = FALSE
    /\ publishedAfterStop = FALSE
    /\ devDirty = FALSE
    /\ device = "D1"
    /\ boundDevice = "None"
    /\ prefetchPc = "Off"
    /\ prefetchGen = 0
    /\ cacheGen = 0
    /\ cacheVal = "Empty"
    /\ cbLock = MutexInit(CbLocks, None)
    /\ cbPc = "Idle"
    /\ cbLastDev = "Unset"
    /\ cbRemovedD1 = FALSE
    /\ cbReplugged = FALSE
    /\ cbDroppedReplug = FALSE

(* -------------------------------------------------------------------------
   1. AudioVisualizerCaptureService: attach(), _ensure_thread(), shutdown()
   ------------------------------------------------------------------------- *)

AttachBegin ==
    /\ attachPc = "Idle"
    /\ ~running
    /\ workerPc = "Off"
    /\ shutdownGen = 0
    /\ IF GUARD_SHUTDOWN_FENCE
       THEN shutdownPc = "Idle"
       ELSE TRUE
    /\ hasReader' = TRUE
    /\ attachPc' = "AfterRegister"
    /\ attachGen' = shutdownGen
    /\ watcherReg' = TRUE
    /\ UNCHANGED <<
        running, shutdownGen, shutdownPc, handleState, doubleClose,
        zombieSpawned, workerPc, comLive, comError, clientOpen, activeFlag,
        publishedAfterStop, devDirty, device, boundDevice,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

AttachFinish ==
    /\ attachPc = "AfterRegister"
    /\ IF GUARD_SHUTDOWN_FENCE /\ (shutdownPc = "Active" \/ attachGen /= shutdownGen)
       THEN (* Fence blocks spawning a zombie thread; finally unregisters watcher *)
            /\ attachPc' = "Idle"
            /\ watcherReg' = FALSE
            /\ UNCHANGED <<
                running, hasReader, attachGen, shutdownGen, shutdownPc,
                handleState, doubleClose, zombieSpawned,
                workerPc, comLive, comError, clientOpen, activeFlag,
                publishedAfterStop, devDirty, device, boundDevice
               >>
       ELSE (* Spawn capture thread, recreating event handles if closed *)
            /\ attachPc' = "Idle"
            /\ running' = TRUE
            /\ handleState' = IF handleState = "UseAfterClose" THEN "UseAfterClose" ELSE "Open"
            /\ workerPc' = "CoInit"
            /\ zombieSpawned' = (zombieSpawned \/ shutdownGen > attachGen \/ shutdownPc = "Active")
            /\ UNCHANGED <<
                hasReader, attachGen, shutdownGen, shutdownPc, watcherReg,
                doubleClose, comLive, comError, clientOpen,
                activeFlag, publishedAfterStop, devDirty, device, boundDevice
               >>
    /\ UNCHANGED <<
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

ShutdownBegin ==
    /\ shutdownPc = "Idle"
    /\ shutdownGen = 0
    /\ (running \/ attachPc = "AfterRegister")
    /\ shutdownPc' = "Active"
    /\ shutdownGen' = shutdownGen + 1
    /\ running' = FALSE
    /\ hasReader' = FALSE
    /\ watcherReg' = FALSE
    /\ handleState' = IF handleState = "Closed" THEN "UseAfterClose" ELSE handleState
    /\ UNCHANGED <<
        attachPc, attachGen, doubleClose, zombieSpawned,
        workerPc, comLive, comError, clientOpen, activeFlag,
        publishedAfterStop, devDirty, device, boundDevice,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

(* Models shutdown() finally block closing handles when safe (or prematurely if guard disabled) *)
ShutdownFinish ==
    /\ shutdownPc = "Active"
    /\ shutdownPc' = "Idle"
    /\ IF workerPc = "Off"
       THEN /\ doubleClose' = (doubleClose \/ handleState \in {"None", "Closed"})
            /\ handleState' = IF handleState = "UseAfterClose" THEN "UseAfterClose" ELSE "Closed"
       ELSE IF ~GUARD_HANDLE_CLOSE_AFTER_EXIT
            THEN /\ handleState' = "Closed"
                 /\ doubleClose' = doubleClose
            ELSE UNCHANGED <<handleState, doubleClose>>
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, watcherReg,
        zombieSpawned, workerPc, comLive, comError, clientOpen, activeFlag,
        publishedAfterStop, devDirty, device, boundDevice,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

(* -------------------------------------------------------------------------
   2. Capture thread lifecycle & default device switch
   ------------------------------------------------------------------------- *)

WorkerCoInit ==
    /\ workerPc = "CoInit"
    /\ comLive' = TRUE
    /\ workerPc' = "Loop"
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        comError, clientOpen, activeFlag, publishedAfterStop, devDirty,
        device, boundDevice,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

WorkerOpen ==
    /\ workerPc = "Loop"
    /\ running
    /\ hasReader
    /\ ~clientOpen
    /\ ~devDirty
    /\ clientOpen' = TRUE
    /\ boundDevice' = device
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        workerPc, comLive, comError, activeFlag, publishedAfterStop,
        devDirty, device,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

(* _drain() read a packet while running; thread moves to Drained to call _publish_frame() *)
WorkerDrainPacket ==
    /\ workerPc = "Loop"
    /\ running
    /\ clientOpen
    /\ ~devDirty
    /\ workerPc' = "Drained"
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        comLive, comError, clientOpen, activeFlag, publishedAfterStop,
        devDirty, device, boundDevice,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

WorkerPublishFrame ==
    /\ workerPc = "Drained"
    /\ IF GUARD_PUBLISH_RUNNING /\ ~running
       THEN (* Guarded: drop stale publish after shutdown cleared _running *)
            /\ workerPc' = "Loop"
            /\ UNCHANGED <<activeFlag, publishedAfterStop>>
       ELSE /\ workerPc' = "Loop"
            /\ activeFlag' = TRUE
            /\ publishedAfterStop' = (publishedAfterStop \/ ~running)
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        comLive, comError, clientOpen, devDirty, device, boundDevice,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

DeviceSwitch ==
    /\ watcherReg
    /\ running
    /\ device = "D1"
    /\ device' = "D2"
    /\ devDirty' = TRUE
    /\ handleState' = IF handleState = "Closed" THEN "UseAfterClose" ELSE handleState
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, doubleClose, zombieSpawned,
        workerPc, comLive, comError, clientOpen, activeFlag,
        publishedAfterStop, boundDevice,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

WorkerReopen ==
    /\ workerPc = "Loop"
    /\ devDirty
    /\ devDirty' = FALSE
    /\ clientOpen' = FALSE
    /\ boundDevice' = "None"
    /\ activeFlag' = FALSE
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        workerPc, comLive, comError, publishedAfterStop, device,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

WorkerBeginStop ==
    /\ workerPc = "Loop"
    /\ ~running
    /\ workerPc' = "Closing"
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        comLive, comError, clientOpen, activeFlag, publishedAfterStop,
        devDirty, device, boundDevice,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

WorkerCloseClient ==
    /\ workerPc = "Closing"
    /\ clientOpen' = FALSE
    /\ boundDevice' = "None"
    /\ activeFlag' = FALSE
    /\ devDirty' = FALSE
    /\ workerPc' = "Stopped"
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        comLive, comError, publishedAfterStop, device,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

WorkerCoUninit ==
    /\ workerPc \in (IF GUARD_COM_UNINIT_AFTER_DRAIN THEN {"Stopped"} ELSE {"Closing", "Stopped"})
    /\ comError' = (comError \/ clientOpen)
    /\ comLive' = FALSE
    /\ workerPc' = "Exit"
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        clientOpen, activeFlag, publishedAfterStop, devDirty, device, boundDevice,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

WorkerExit ==
    /\ workerPc = "Exit"
    /\ workerPc' = "Off"
    /\ IF ~running /\ shutdownPc = "Idle" /\ handleState = "Open"
       THEN handleState' = "Closed"
       ELSE UNCHANGED handleState
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, doubleClose, zombieSpawned,
        comLive, comError, clientOpen, activeFlag, publishedAfterStop,
        devDirty, device, boundDevice,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

(* -------------------------------------------------------------------------
   3. AudioOutputService / AudioInputService prefetch cache generation fence
   ------------------------------------------------------------------------- *)

PrefetchStart ==
    /\ prefetchPc = "Off"
    /\ prefetchPc' = "Fetching"
    /\ prefetchGen' = cacheGen
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        workerPc, comLive, comError, clientOpen, activeFlag, publishedAfterStop,
        devDirty, device, boundDevice,
        cacheGen, cacheVal,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

CacheInvalidate ==
    /\ cacheGen = 0
    /\ cacheGen' = 1
    /\ cacheVal' = "Empty"
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        workerPc, comLive, comError, clientOpen, activeFlag, publishedAfterStop,
        devDirty, device, boundDevice,
        prefetchPc, prefetchGen,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

PrefetchCommit ==
    /\ prefetchPc = "Fetching"
    /\ prefetchPc' = "Done"
    /\ IF GUARD_CACHE_GEN
       THEN IF cacheGen = prefetchGen
            THEN cacheVal' = "Fresh"
            ELSE cacheVal' = cacheVal
       ELSE cacheVal' = IF cacheGen /= prefetchGen THEN "Stale" ELSE "Fresh"
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        workerPc, comLive, comError, clientOpen, activeFlag, publishedAfterStop,
        devDirty, device, boundDevice,
        prefetchGen, cacheGen,
        cbLock, cbPc, cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

(* -------------------------------------------------------------------------
   4. _SharedDeviceCallback concurrent default change vs removal
   ------------------------------------------------------------------------- *)

CbDefaultCheck ==
    /\ cbPc = "Idle"
    /\ ~cbRemovedD1
    /\ cbLastDev = "Unset"
    /\ MutexCanAcquire(cbLock, "StateLock", None)
    /\ cbPc' = "CheckedDefault"
    /\ IF GUARD_DEV_CB_LOCK
       THEN cbLock' = MutexAcquire(cbLock, "StateLock", "DefCb")
       ELSE cbLock' = cbLock
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        workerPc, comLive, comError, clientOpen, activeFlag, publishedAfterStop,
        devDirty, device, boundDevice,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLastDev, cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

CbDefaultStore ==
    /\ cbPc = "CheckedDefault"
    /\ cbPc' = "Idle"
    /\ cbLastDev' = "D1"
    /\ cbLock' = IF MutexHolds(cbLock, "StateLock", "DefCb")
                 THEN MutexRelease(cbLock, "StateLock", None)
                 ELSE cbLock
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        workerPc, comLive, comError, clientOpen, activeFlag, publishedAfterStop,
        devDirty, device, boundDevice,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbRemovedD1, cbReplugged, cbDroppedReplug
       >>

CbRemoveD1 ==
    /\ ~cbRemovedD1
    /\ MutexCanAcquire(cbLock, "StateLock", None)
    /\ cbRemovedD1' = TRUE
    /\ cbLastDev' = IF cbLastDev = "D1" THEN "Unset" ELSE cbLastDev
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        workerPc, comLive, comError, clientOpen, activeFlag, publishedAfterStop,
        devDirty, device, boundDevice,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbReplugged, cbDroppedReplug
       >>

CbReplugDefaultD1 ==
    /\ cbRemovedD1
    /\ ~cbReplugged
    /\ cbPc = "Idle"
    /\ ~cbDroppedReplug
    /\ cbReplugged' = TRUE
    /\ cbDroppedReplug' = (cbLastDev = "D1")
    /\ cbLastDev' = "D1"
    /\ UNCHANGED <<
        running, hasReader, attachPc, attachGen, shutdownGen, shutdownPc,
        watcherReg, handleState, doubleClose, zombieSpawned,
        workerPc, comLive, comError, clientOpen, activeFlag, publishedAfterStop,
        devDirty, device, boundDevice,
        prefetchPc, prefetchGen, cacheGen, cacheVal,
        cbLock, cbPc, cbRemovedD1
       >>

(* -------------------------------------------------------------------------
   Terminal stutter & Next
   ------------------------------------------------------------------------- *)

DoneStutter ==
    /\ shutdownGen = 1
    /\ shutdownPc = "Idle"
    /\ attachPc = "Idle"
    /\ workerPc = "Off"
    /\ prefetchPc = "Done"
    /\ cbPc = "Idle"
    /\ cbRemovedD1
    /\ cbReplugged
    /\ UNCHANGED vars

Next ==
    \/ AttachBegin
    \/ AttachFinish
    \/ ShutdownBegin
    \/ ShutdownFinish
    \/ WorkerCoInit
    \/ WorkerOpen
    \/ WorkerDrainPacket
    \/ WorkerPublishFrame
    \/ DeviceSwitch
    \/ WorkerReopen
    \/ WorkerBeginStop
    \/ WorkerCloseClient
    \/ WorkerCoUninit
    \/ WorkerExit
    \/ PrefetchStart
    \/ CacheInvalidate
    \/ PrefetchCommit
    \/ CbDefaultCheck
    \/ CbDefaultStore
    \/ CbRemoveD1
    \/ CbReplugDefaultD1
    \/ DoneStutter

Fairness ==
    /\ WF_vars(AttachFinish)
    /\ WF_vars(ShutdownFinish)
    /\ WF_vars(WorkerCoInit)
    /\ WF_vars(WorkerPublishFrame)
    /\ WF_vars(WorkerReopen)
    /\ WF_vars(WorkerBeginStop)
    /\ WF_vars(WorkerCloseClient)
    /\ WF_vars(WorkerCoUninit)
    /\ WF_vars(WorkerExit)
    /\ WF_vars(PrefetchCommit)
    /\ WF_vars(CbDefaultStore)

Spec == Init /\ [][Next]_vars /\ Fairness

(* -------------------------------------------------------------------------
   TypeOK, Safety Invariants, and Temporal Liveness Properties
   ------------------------------------------------------------------------- *)

TypeOK ==
    /\ running \in BOOLEAN
    /\ hasReader \in BOOLEAN
    /\ attachPc \in {"Idle", "AfterRegister"}
    /\ attachGen \in 0..1
    /\ shutdownGen \in 0..1
    /\ shutdownPc \in {"Idle", "Active"}
    /\ watcherReg \in BOOLEAN
    /\ handleState \in {"None", "Open", "Closed", "UseAfterClose"}
    /\ doubleClose \in BOOLEAN
    /\ zombieSpawned \in BOOLEAN
    /\ workerPc \in {"Off", "CoInit", "Loop", "Drained", "Closing", "Stopped", "Exit"}
    /\ comLive \in BOOLEAN
    /\ comError \in BOOLEAN
    /\ clientOpen \in BOOLEAN
    /\ activeFlag \in BOOLEAN
    /\ publishedAfterStop \in BOOLEAN
    /\ devDirty \in BOOLEAN
    /\ device \in Devices
    /\ boundDevice \in {"None", "D1", "D2"}
    /\ prefetchPc \in {"Off", "Fetching", "Done"}
    /\ prefetchGen \in 0..1
    /\ cacheGen \in 0..1
    /\ cacheVal \in {"Empty", "Fresh", "Stale"}
    /\ MutexTypeOK(cbLock, CbLocks, CbActors, None)
    /\ cbPc \in {"Idle", "CheckedDefault"}
    /\ cbLastDev \in {"Unset", "D1"}
    /\ cbRemovedD1 \in BOOLEAN
    /\ cbReplugged \in BOOLEAN
    /\ cbDroppedReplug \in BOOLEAN

NoZombieThreadAfterShutdown == ~zombieSpawned
NoPublishAfterShutdown == ~publishedAfterStop
NoDroppedReplugCallback == ~cbDroppedReplug
NoStaleCacheOverwrite == cacheVal /= "Stale"
NoComUninitBeforeDrain == ~comError
NoHandleUseAfterClose ==
    /\ handleState /= "UseAfterClose"
    /\ (workerPc \in {"CoInit", "Loop", "Drained", "Closing", "Stopped", "Exit"} => handleState = "Open")
    /\ ~doubleClose

EventualTeardown ==
    (shutdownPc = "Active") ~>
        (shutdownPc = "Idle" /\ workerPc = "Off" /\ ~clientOpen /\ ~comLive /\ ~activeFlag /\ handleState \in {"None", "Closed"} /\ ~watcherReg)

EventualReopen ==
    devDirty ~> (~devDirty \/ shutdownGen = 1)

EventualPrefetchFinish ==
    (prefetchPc = "Fetching") ~> (prefetchPc = "Done")

=============================================================================
