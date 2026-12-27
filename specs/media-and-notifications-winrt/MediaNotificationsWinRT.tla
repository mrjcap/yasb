---------------------- MODULE MediaNotificationsWinRT ----------------------
(*
  Formal specification of MediaService (src/core/services/media/media.py) and
  WindowsNotificationEventListener (src/core/services/notifications/windows_notification.py).

  Models four core concurrency / lifecycle hazards:
    1. SMTC session switch (forget/retrack) racing async property + artwork fetch
       (guarded by GuardMediaGenFence: _session_gens + _property_reads + identity).
    2. MediaService post-stop task spawn during _cancel_tasks() / shutdown and
       stop arriving during SessionManager.request_async()
       (guarded by GuardMediaStopTaskFence — MNR-001).
    3. WNF callback out-of-order change_stamp arriving after newer stamp
       (guarded by GuardNotifWnfStampFence: uint32 modular comparison under _wnf_lock).
    4. WindowsNotificationEventListener _submit() / _activate() / _wnf_toast_callback()
       racing stop() and _cleanup() loop close
       (guarded by GuardNotifStopSubmitFence — MNR-002).

  REFINEMENT MAPPING
    Variables:
      mediaState           <-> MediaService thread/loop lifecycle (media.py:217-294)
      mediaStopSet         <-> MediaService._stop.is_set() (media.py:218,242,280,308)
      mediaObj             <-> MediaSession handle & monotonic _session_gens (media.py:224,344-379)
      mediaReadSeq         <-> MediaService._property_read_seq (media.py:229,487)
      mediaActiveRead      <-> MediaService._property_reads[app_id] (media.py:228,378,489)
      mediaArtCommitStatus <-> _sync_properties() artwork write outcome (media.py:501-521)
      mediaActiveTasks     <-> Cardinality of MediaService._tasks (media.py:219,296-312)
      mediaWatchStatus     <-> _watch() post-request_async subscription outcome (media.py:278-286)
      mediaPropTask        <-> In-flight _sync_properties() coroutine & art stream (media.py:184-194,479-522)
      mediaPostTask        <-> _start_task() outcome during Stopping (media.py:307-312)
      notifState           <-> WindowsNotificationEventListener run/cleanup state (windows_notification.py:104-153)
      notifStopped         <-> WindowsNotificationEventListener._stopped (windows_notification.py:72,126,309)
      notifStopLock        <-> WindowsNotificationEventListener._stop_lock (windows_notification.py:73,109,125,146,307)
      notifWnfStamp        <-> WindowsNotificationEventListener._last_wnf_change_stamp (windows_notification.py:79,256-261)
      notifWnfStatus       <-> _wnf_toast_callback() emit/drop outcome (windows_notification.py:247-285)
      notifSubmitStatus    <-> _submit() post-stop scheduling outcome (windows_notification.py:306-320)
      notifActiveCoros     <-> Count of unclosed/leaked coroutines submitted after stop (windows_notification.py:311-317)
      notifActivateTask    <-> _activate() queued/aborted/executed lifecycle (windows_notification.py:354-363)

    Atomic Actions:
      MediaRequestStop     <-> MediaService.stop() (media.py:241-245)
      MediaInitFinish      <-> MediaService._watch() after await request_async() (media.py:278-286)
      MediaStartSync       <-> MediaService._sync_properties() entry (media.py:479-490)
      MediaPropsReady      <-> try_get_media_properties_async() resume (media.py:491-505)
      MediaForgetRetrack   <-> MediaService._forget() + _track() (media.py:343-379)
      MediaArtCommit       <-> _read_art() finally close + commit check (media.py:184-194,506-521)
      MediaBeginCancel     <-> _watch() finally + _cancel_tasks() snapshot (media.py:287-300)
      MediaSpawnPostStop   <-> _spawn() -> _start_task() during shutdown (media.py:302-312)
      MediaClose           <-> _run() finally _loop.close() (media.py:273-276)
      NotifWnfNewer        <-> _wnf_toast_callback() newer change_stamp (windows_notification.py:255-266)
      NotifWnfStale        <-> _wnf_toast_callback() out-of-order change_stamp (windows_notification.py:248-261)
      NotifQueueActivate   <-> _activate_notification() -> _submit(_activate) (windows_notification.py:303-320)
      NotifRunActivate     <-> _activate() check _stopped before COM call (windows_notification.py:354-363)
      NotifStop            <-> WindowsNotificationEventListener.stop() (windows_notification.py:124-133)
      NotifSubmitPostStop  <-> _submit() racing stop()/_cleanup() (windows_notification.py:306-320)
      NotifClose           <-> _cleanup() unsubscribe + loop close (windows_notification.py:135-153)

    External Boundary Assumptions:
      - WinRT COM runs in an MTA apartment initialized on MediaService's dedicated thread;
        SMTC/COM property reads are serialized under _smtc_lock (media.py:222,269).
      - WNF callbacks arrive on OS worker threads with uint32 modular change_stamp values;
        monotonic wraparound is handled with 32-bit unsigned difference (windows_notification.py:257-260).
      - asyncio.AbstractEventLoop.call_soon_threadsafe and run_coroutine_threadsafe synchronize
        cross-thread wakeups with RuntimeError raised once the loop is closed.
      - Regression tests: tests/fv/test_media_notifications_fv.py:62-282,
        tests/services/test_media_service_fixes.py:112-410,
        tests/services/test_notifications_dnd_fixes.py:74-420.
*)
EXTENDS Naturals, AsyncAwait, Locks

CONSTANTS
    GuardMediaGenFence,         \* TRUE: existing _is_current_property_read() & gen fence
    GuardMediaStopTaskFence,    \* TRUE (post-fix MNR-001): _start_task & _watch check _stop.is_set()
    GuardNotifWnfStampFence,    \* TRUE: existing modular change_stamp check under _wnf_lock
    GuardNotifStopSubmitFence   \* TRUE (post-fix MNR-002): _submit checks _stopped under _stop_lock & closes coro

MaxEpoch == 2

VARIABLES
    (* --- MediaService state --- *)
    mediaState,             \* {"Starting", "Running", "Stopping", "Closed"}
    mediaStopSet,           \* BOOLEAN: self._stop.is_set()
    mediaObj,               \* AsyncAwait Obj record: [state, epoch] for app_id="app1"
    mediaReadSeq,           \* 0..1: monotonic _property_read_seq
    mediaActiveRead,        \* 0..1: _property_reads["app1"] (0 when forgotten)
    mediaArtCommitStatus,   \* {"None", "CommittedFresh", "DroppedStale", "CommittedStale"}
    mediaActiveTasks,       \* 0..2: number of active tasks registered in self._tasks
    mediaWatchStatus,       \* {"Pending", "Subscribed", "AbortedOnStop", "SubscribedAfterStop"}
    mediaPropTask,          \* AsyncAwait Task record for an in-flight _sync_properties(epoch=1, read=1)
    mediaPostTask,          \* {"Idle", "Rejected", "LeakedPending"}

    (* --- WindowsNotificationEventListener state --- *)
    notifState,             \* {"Running", "Stopping", "Closed"}
    notifStopped,           \* BOOLEAN: self._stopped
    notifStopLock,          \* Mutex owner for _stop_lock
    notifWnfStamp,          \* {0, 2}: _last_wnf_change_stamp
    notifWnfStatus,         \* {"Idle", "UpdatedNewer", "DroppedStale", "EmittedStale"}
    notifSubmitStatus,      \* {"Idle", "RejectedStopped", "ScheduledAfterStop"}
    notifActiveCoros,       \* 0..1: unclosed/leaked coroutines submitted after stop
    notifActivateTask       \* {"Idle", "Queued", "Aborted", "Activated", "ActivatedAfterStop"}

vars == <<
    mediaState, mediaStopSet, mediaObj, mediaReadSeq, mediaActiveRead,
    mediaArtCommitStatus, mediaActiveTasks, mediaWatchStatus, mediaPropTask, mediaPostTask,
    notifState, notifStopped, notifStopLock, notifWnfStamp, notifWnfStatus,
    notifSubmitStatus, notifActiveCoros, notifActivateTask
>>

MediaStates == {"Starting", "Running", "Stopping", "Closed"}
NotifStates == {"Running", "Stopping", "Closed"}
MediaTaskPcs == {"Idle", "FetchProps", "FetchArt", "Done"}
ArtCommitStates == {"None", "CommittedFresh", "DroppedStale", "CommittedStale"}
WatchStates == {"Pending", "Subscribed", "AbortedOnStop", "SubscribedAfterStop"}
PostTaskStates == {"Idle", "Rejected", "LeakedPending"}
WnfStates == {"Idle", "UpdatedNewer", "DroppedStale", "EmittedStale"}
SubmitStates == {"Idle", "RejectedStopped", "ScheduledAfterStop"}
ActivateStates == {"Idle", "Queued", "Aborted", "Activated", "ActivatedAfterStop"}
NotifActors == {"Loop", "Caller"}

Init ==
    /\ mediaState = "Starting"
    /\ mediaStopSet = FALSE
    /\ mediaObj = [state |-> "Alive", epoch |-> 1]
    /\ mediaReadSeq = 0
    /\ mediaActiveRead = 0
    /\ mediaArtCommitStatus = "None"
    /\ mediaActiveTasks = 0
    /\ mediaWatchStatus = "Pending"
    /\ mediaPropTask = TaskInit
    /\ mediaPostTask = "Idle"
    /\ notifState = "Running"
    /\ notifStopped = FALSE
    /\ notifStopLock = MutexInit({"stop"}, "None")
    /\ notifWnfStamp = 0
    /\ notifWnfStatus = "Idle"
    /\ notifSubmitStatus = "Idle"
    /\ notifActiveCoros = 0
    /\ notifActivateTask = "Idle"

(* -------------------------------------------------------------------------
   MediaService Actions (src/core/services/media/media.py)
   ------------------------------------------------------------------------- *)

\* Caller requests MediaService.stop() (sets self._stop)
MediaRequestStop ==
    /\ mediaState \in {"Starting", "Running"}
    /\ ~mediaStopSet
    /\ mediaStopSet' = TRUE
    /\ UNCHANGED <<mediaState, mediaObj, mediaReadSeq, mediaActiveRead,
                   mediaArtCommitStatus, mediaActiveTasks, mediaWatchStatus,
                   mediaPropTask, mediaPostTask,
                   notifState, notifStopped, notifStopLock, notifWnfStamp,
                   notifWnfStatus, notifSubmitStatus, notifActiveCoros, notifActivateTask>>

\* SessionManager.request_async() finishes in _watch()
MediaInitFinish ==
    /\ mediaState = "Starting"
    /\ IF mediaStopSet
       THEN IF GuardMediaStopTaskFence
            THEN /\ mediaState' = "Stopping"
                 /\ mediaObj' = ObjBeginClose(mediaObj)
                 /\ mediaWatchStatus' = "AbortedOnStop"
            ELSE /\ mediaState' = "Running"
                 /\ mediaWatchStatus' = "SubscribedAfterStop"
                 /\ UNCHANGED mediaObj
       ELSE /\ mediaState' = "Running"
            /\ mediaWatchStatus' = "Subscribed"
            /\ UNCHANGED mediaObj
    /\ UNCHANGED <<mediaStopSet, mediaReadSeq, mediaActiveRead,
                   mediaArtCommitStatus, mediaActiveTasks, mediaPropTask, mediaPostTask,
                   notifState, notifStopped, notifStopLock, notifWnfStamp,
                   notifWnfStatus, notifSubmitStatus, notifActiveCoros, notifActivateTask>>

\* _sync_properties(app_id) starts reading properties for current session epoch
MediaStartSync ==
    /\ mediaState = "Running"
    /\ ~mediaStopSet
    /\ mediaPropTask.pc = "Idle"
    /\ mediaReadSeq = 0
    /\ mediaReadSeq' = 1
    /\ mediaActiveRead' = 1
    /\ mediaActiveTasks' = mediaActiveTasks + 1
    /\ mediaPropTask' = TaskStart(mediaPropTask, "FetchProps", mediaObj, TRUE, FALSE)
    /\ UNCHANGED <<mediaState, mediaStopSet, mediaObj, mediaArtCommitStatus,
                   mediaWatchStatus, mediaPostTask,
                   notifState, notifStopped, notifStopLock, notifWnfStamp,
                   notifWnfStatus, notifSubmitStatus, notifActiveCoros, notifActivateTask>>

\* try_get_media_properties_async() resolves; opens thumbnail stream (_read_art)
MediaPropsReady ==
    /\ mediaState = "Running"
    /\ mediaPropTask.pc = "FetchProps"
    /\ IF ~GuardMediaGenFence \/ (EpochValid(mediaPropTask.epoch, mediaObj) /\ mediaActiveRead = 1)
       THEN /\ mediaPropTask' = [mediaPropTask EXCEPT !.pc = "FetchArt", !.holdsResource = TRUE]
            /\ UNCHANGED mediaActiveTasks
       ELSE /\ mediaPropTask' = TaskFinish(mediaPropTask, "Done")
            /\ mediaActiveTasks' = IF mediaActiveTasks > 0 THEN mediaActiveTasks - 1 ELSE 0
    /\ UNCHANGED <<mediaState, mediaStopSet, mediaObj, mediaReadSeq, mediaActiveRead,
                   mediaArtCommitStatus, mediaWatchStatus, mediaPostTask,
                   notifState, notifStopped, notifStopLock, notifWnfStamp,
                   notifWnfStatus, notifSubmitStatus, notifActiveCoros, notifActivateTask>>

\* _forget(app_id) + _track(app_id, new_session) bumps monotonic generation (epoch: 1 -> 2)
MediaForgetRetrack ==
    /\ mediaState = "Running"
    /\ mediaObj.epoch = 1
    /\ mediaReadSeq >= 1
    /\ mediaObj' = ObjBumpEpoch(mediaObj)
    /\ mediaActiveRead' = 0
    /\ UNCHANGED <<mediaState, mediaStopSet, mediaReadSeq, mediaArtCommitStatus,
                   mediaActiveTasks, mediaWatchStatus, mediaPropTask, mediaPostTask,
                   notifState, notifStopped, notifStopLock, notifWnfStamp,
                   notifWnfStatus, notifSubmitStatus, notifActiveCoros, notifActivateTask>>

\* _read_art(thumbnail) finishes; finally closes stream; checks _is_current_property_read
MediaArtCommit ==
    /\ mediaState = "Running"
    /\ mediaPropTask.pc = "FetchArt"
    /\ mediaPropTask' = TaskFinish(TaskReleaseResource(mediaPropTask), "Done")
    /\ mediaActiveTasks' = IF mediaActiveTasks > 0 THEN mediaActiveTasks - 1 ELSE 0
    /\ IF EpochValid(mediaPropTask.epoch, mediaObj) /\ mediaActiveRead = 1
       THEN mediaArtCommitStatus' = "CommittedFresh"
       ELSE IF GuardMediaGenFence
            THEN mediaArtCommitStatus' = "DroppedStale"
            ELSE mediaArtCommitStatus' = "CommittedStale"
    /\ UNCHANGED <<mediaState, mediaStopSet, mediaObj, mediaReadSeq, mediaActiveRead,
                   mediaWatchStatus, mediaPostTask,
                   notifState, notifStopped, notifStopLock, notifWnfStamp,
                   notifWnfStatus, notifSubmitStatus, notifActiveCoros, notifActivateTask>>

\* _watch() exits on _stop.wait(), unsubscribes, enters _cancel_tasks()
MediaBeginCancel ==
    /\ mediaState = "Running"
    /\ mediaStopSet
    /\ mediaState' = "Stopping"
    /\ mediaObj' = [mediaObj EXCEPT !.state = "Closing"]
    /\ mediaActiveTasks' = 0
    /\ mediaPropTask' = IF mediaPropTask.pc \in {"FetchProps", "FetchArt"}
                        THEN TaskFinish(TaskReleaseResource(mediaPropTask), "Done")
                        ELSE mediaPropTask
    /\ UNCHANGED <<mediaStopSet, mediaReadSeq, mediaActiveRead,
                   mediaArtCommitStatus, mediaWatchStatus, mediaPostTask,
                   notifState, notifStopped, notifStopLock, notifWnfStamp,
                   notifWnfStatus, notifSubmitStatus, notifActiveCoros, notifActivateTask>>

\* _spawn() -> _start_task() runs during Stopping (MNR-001)
MediaSpawnPostStop ==
    /\ mediaState = "Stopping"
    /\ mediaPostTask = "Idle"
    /\ IF GuardMediaStopTaskFence
       THEN /\ mediaPostTask' = "Rejected"
            /\ UNCHANGED mediaActiveTasks
       ELSE /\ mediaPostTask' = "LeakedPending"
            /\ mediaActiveTasks' = mediaActiveTasks + 1
    /\ UNCHANGED <<mediaState, mediaStopSet, mediaObj, mediaReadSeq, mediaActiveRead,
                   mediaArtCommitStatus, mediaWatchStatus, mediaPropTask,
                   notifState, notifStopped, notifStopLock, notifWnfStamp,
                   notifWnfStatus, notifSubmitStatus, notifActiveCoros, notifActivateTask>>

\* _cancel_tasks() finishes and _loop.close() executes
MediaClose ==
    /\ mediaState = "Stopping"
    /\ mediaState' = "Closed"
    /\ mediaObj' = [mediaObj EXCEPT !.state = "Destroyed"]
    /\ UNCHANGED <<mediaStopSet, mediaReadSeq, mediaActiveRead,
                   mediaArtCommitStatus, mediaActiveTasks, mediaWatchStatus,
                   mediaPropTask, mediaPostTask,
                   notifState, notifStopped, notifStopLock, notifWnfStamp,
                   notifWnfStatus, notifSubmitStatus, notifActiveCoros, notifActivateTask>>

(* -------------------------------------------------------------------------
   WindowsNotificationEventListener Actions (windows_notification.py)
   ------------------------------------------------------------------------- *)

\* WNF delivers newer change_stamp (0 -> 2)
NotifWnfNewer ==
    /\ notifState = "Running"
    /\ notifWnfStamp = 0
    /\ notifWnfStamp' = 2
    /\ notifWnfStatus' = "UpdatedNewer"
    /\ UNCHANGED <<mediaState, mediaStopSet, mediaObj, mediaReadSeq, mediaActiveRead,
                   mediaArtCommitStatus, mediaActiveTasks, mediaWatchStatus,
                   mediaPropTask, mediaPostTask,
                   notifState, notifStopped, notifStopLock,
                   notifSubmitStatus, notifActiveCoros, notifActivateTask>>

\* WNF delivers stale out-of-order change_stamp (1 < 2)
NotifWnfStale ==
    /\ notifState \in {"Running", "Stopping"}
    /\ notifWnfStamp = 2
    /\ notifWnfStatus = "UpdatedNewer"
    /\ IF notifStopped /\ GuardNotifStopSubmitFence
       THEN notifWnfStatus' = "DroppedStale"
       ELSE IF GuardNotifWnfStampFence
            THEN notifWnfStatus' = "DroppedStale"
            ELSE notifWnfStatus' = "EmittedStale"
    /\ UNCHANGED <<mediaState, mediaStopSet, mediaObj, mediaReadSeq, mediaActiveRead,
                   mediaArtCommitStatus, mediaActiveTasks, mediaWatchStatus,
                   mediaPropTask, mediaPostTask,
                   notifState, notifStopped, notifStopLock, notifWnfStamp,
                   notifSubmitStatus, notifActiveCoros, notifActivateTask>>

\* UI queues toast activation via _submit(_activate, item) while Running
NotifQueueActivate ==
    /\ notifState = "Running"
    /\ ~notifStopped
    /\ notifActivateTask = "Idle"
    /\ MutexCanAcquire(notifStopLock, "stop", "None")
    /\ notifActivateTask' = "Queued"
    /\ UNCHANGED <<mediaState, mediaStopSet, mediaObj, mediaReadSeq, mediaActiveRead,
                   mediaArtCommitStatus, mediaActiveTasks, mediaWatchStatus,
                   mediaPropTask, mediaPostTask,
                   notifState, notifStopped, notifStopLock, notifWnfStamp,
                   notifWnfStatus, notifSubmitStatus, notifActiveCoros>>

\* Queued _activate() runs on listener loop thread
NotifRunActivate ==
    /\ notifState \in {"Running", "Stopping"}
    /\ notifActivateTask = "Queued"
    /\ IF notifStopped
       THEN IF GuardNotifStopSubmitFence
            THEN notifActivateTask' = "Aborted"
            ELSE notifActivateTask' = "ActivatedAfterStop"
       ELSE notifActivateTask' = "Activated"
    /\ UNCHANGED <<mediaState, mediaStopSet, mediaObj, mediaReadSeq, mediaActiveRead,
                   mediaArtCommitStatus, mediaActiveTasks, mediaWatchStatus,
                   mediaPropTask, mediaPostTask,
                   notifState, notifStopped, notifStopLock, notifWnfStamp,
                   notifWnfStatus, notifSubmitStatus, notifActiveCoros>>

\* stop() acquires _stop_lock, sets _stopped = TRUE, schedules stop_event.set
NotifStop ==
    /\ notifState = "Running"
    /\ ~notifStopped
    /\ notifStopped' = TRUE
    /\ notifState' = "Stopping"
    /\ UNCHANGED <<mediaState, mediaStopSet, mediaObj, mediaReadSeq, mediaActiveRead,
                   mediaArtCommitStatus, mediaActiveTasks, mediaWatchStatus,
                   mediaPropTask, mediaPostTask,
                   notifStopLock, notifWnfStamp, notifWnfStatus,
                   notifSubmitStatus, notifActiveCoros, notifActivateTask>>

\* Concurrent caller invokes _submit(_activate, item) after stop() set _stopped (MNR-002)
NotifSubmitPostStop ==
    /\ notifState = "Stopping"
    /\ notifSubmitStatus = "Idle"
    /\ IF GuardNotifStopSubmitFence
       THEN \* Acquires _stop_lock, sees _stopped = TRUE, returns False without creating coro
            /\ notifSubmitStatus' = "RejectedStopped"
            /\ UNCHANGED notifActiveCoros
       ELSE \* Unchecked _submit schedules onto shutting-down loop and leaks coro on RuntimeError
            /\ notifSubmitStatus' = "ScheduledAfterStop"
            /\ notifActiveCoros' = notifActiveCoros + 1
    /\ UNCHANGED <<mediaState, mediaStopSet, mediaObj, mediaReadSeq, mediaActiveRead,
                   mediaArtCommitStatus, mediaActiveTasks, mediaWatchStatus,
                   mediaPropTask, mediaPostTask,
                   notifState, notifStopped, notifStopLock, notifWnfStamp,
                   notifWnfStatus, notifActivateTask>>

\* _cleanup() unsubscribes WNF, clears _loop under _stop_lock, cancels pending tasks, closes loop
NotifClose ==
    /\ notifState = "Stopping"
    /\ notifActivateTask /= "Queued"
    /\ notifState' = "Closed"
    /\ UNCHANGED <<mediaState, mediaStopSet, mediaObj, mediaReadSeq, mediaActiveRead,
                   mediaArtCommitStatus, mediaActiveTasks, mediaWatchStatus,
                   mediaPropTask, mediaPostTask,
                   notifStopped, notifStopLock, notifWnfStamp, notifWnfStatus,
                   notifSubmitStatus, notifActiveCoros, notifActivateTask>>

\* Genuine terminal self-loop so TLC does not false-deadlock
DoneStutter ==
    /\ mediaState = "Closed"
    /\ notifState = "Closed"
    /\ UNCHANGED vars

Next ==
    \/ MediaRequestStop
    \/ MediaInitFinish
    \/ MediaStartSync
    \/ MediaPropsReady
    \/ MediaForgetRetrack
    \/ MediaArtCommit
    \/ MediaBeginCancel
    \/ MediaSpawnPostStop
    \/ MediaClose
    \/ NotifWnfNewer
    \/ NotifWnfStale
    \/ NotifQueueActivate
    \/ NotifRunActivate
    \/ NotifStop
    \/ NotifSubmitPostStop
    \/ NotifClose
    \/ DoneStutter

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(MediaRequestStop)
    /\ WF_vars(MediaInitFinish)
    /\ WF_vars(MediaBeginCancel)
    /\ WF_vars(MediaClose)
    /\ WF_vars(NotifStop)
    /\ WF_vars(NotifRunActivate)
    /\ WF_vars(NotifClose)

(* -------------------------------------------------------------------------
   Invariants & Temporal Properties
   ------------------------------------------------------------------------- *)

TypeOK ==
    /\ mediaState \in MediaStates
    /\ mediaStopSet \in BOOLEAN
    /\ ObjTypeOK(mediaObj, MaxEpoch)
    /\ mediaReadSeq \in 0..1
    /\ mediaActiveRead \in 0..1
    /\ mediaArtCommitStatus \in ArtCommitStates
    /\ mediaActiveTasks \in 0..2
    /\ mediaWatchStatus \in WatchStates
    /\ mediaPropTask.pc \in MediaTaskPcs
    /\ mediaPostTask \in PostTaskStates
    /\ notifState \in NotifStates
    /\ notifStopped \in BOOLEAN
    /\ MutexTypeOK(notifStopLock, {"stop"}, NotifActors, "None")
    /\ notifWnfStamp \in {0, 2}
    /\ notifWnfStatus \in WnfStates
    /\ notifSubmitStatus \in SubmitStates
    /\ notifActiveCoros \in 0..1
    /\ notifActivateTask \in ActivateStates

NoStaleArtworkOverwriteInv ==
    mediaArtCommitStatus /= "CommittedStale"

NoStreamLeakOnMediaExitInv ==
    (mediaState = "Closed" => ~mediaPropTask.holdsResource)

NoMediaTaskLeakOnCloseInv ==
    /\ (mediaState = "Closed" => mediaActiveTasks = 0)
    /\ mediaPostTask /= "LeakedPending"
    /\ mediaWatchStatus /= "SubscribedAfterStop"

NoStaleWnfEmitInv ==
    notifWnfStatus /= "EmittedStale"

NoNotifPostStopSubmitOrActivateInv ==
    /\ (notifState = "Closed" => notifActiveCoros = 0)
    /\ notifSubmitStatus /= "ScheduledAfterStop"
    /\ notifActivateTask /= "ActivatedAfterStop"

\* Liveness: both services eventually shut down cleanly and reach Closed
EventualCleanShutdown ==
    /\ <> (mediaState = "Closed")
    /\ <> (notifState = "Closed")

=============================================================================
