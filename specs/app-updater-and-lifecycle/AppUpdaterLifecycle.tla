------------------------- MODULE AppUpdaterLifecycle -------------------------
(*
  Formal specification for YASB app-updater-and-lifecycle subsystem:
    - src/core/app/application.py  (YASBApplication lifecycle & teardown)
    - src/core/app/controller.py   (reload_application / _finish_reload_exit / exit_application)
    - src/core/app/tray.py         (SystemTrayManager modal menu & close)
    - src/core/app/watcher.py      (ConfigWatcher & FolderWatch batch dispatch)
    - src/core/app/addon_updates.py (AddonUpdateChecker thread vs delete)
    - src/core/app/update/installer.py (download_installer / Updater cancel & uuid temp path)
    - src/core/app/update/service.py   (start_update_checker _update_callbacks iteration)

  REFINEMENT MAPPING
    Source modules & tests:
      - src/core/app/application.py
      - src/core/app/controller.py
      - src/core/app/tray.py
      - src/core/app/watcher.py
      - src/core/app/addon_updates.py
      - src/core/app/update/installer.py
      - src/core/app/update/service.py
      - tests/app/test_updater.py
      - tests/app/test_updater_reload_fixes.py
      - tests/app/test_addon_updates.py
      - tests/app/test_tray.py
    State variables:
      - appState, trayMenuOpen        -> YASBApplication run state & TrackPopupMenu loop (application.py:70-105)
      - reloadLock, reloadQueued,
        exitingEvt, timeoutEvt,
        newProc, reloadAborted        -> _reload_lock, finishReload, reload Win32 events (controller.py:19-24,66-134)
      - watcherStopped,
        watcherConnected,
        lateConfigSeen, watchHandles  -> ConfigWatcher._stopped & config_modified link (watcher.py:205-239)
      - watchClosed, batchLeft,
        cbAfterClose                  -> FolderWatch._closed & _read() batch loop (watcher.py:143-186)
      - dlState, dlCancel,
        dlTempOwner, dl2Slot,
        dlDiskState,
        dl1CleanupPending, dlLaunched -> Updater download state, cancel event, per-attempt
                                         temp dir slot & on-disk ownership (installer.py:34-61,175-236)
      - cbState, cbUsingSnapshot,
        cb1Removed, cb2Called         -> _update_callbacks iteration snapshot (service.py:429-473)
      - addonState                    -> AddonUpdateChecker worker vs delete (application.py:185-194)
      - gmStopped, windowsClosed      -> YASBApplication._cleanup_subsystems() GraphicsMemory.stop()
                                         ordering before bars.shutdown()/close_windows() (application.py:165-205)
    Atomic actions:
      - TrayOpenMenu / TrayCloseMenu  -> SystemTrayManager modal context menu loop
      - ReloadRequest                 -> reload_application() (controller.py:95-134)
      - NewProcDeadline               -> replacement process --restart-wait deadline
      - FinishReload                  -> _finish_reload_exit() Dekker handshake (controller.py:66-92)
      - RequestExit                   -> exit_application() / YASBApplication.exit() (controller.py:137-148, application.py:70-82)
      - CleanupAndDestroy             -> YASBApplication._cleanup_subsystems() (application.py:165-200)
      - WatcherReceiveBatch /
        WatcherDispatch*              -> FolderWatch._read() loop & close() (watcher.py:143-186)
      - LateConfigModified            -> config_modified firing after ConfigWatcher.stop() (watcher.py:205-239)
      - StartDownload / CancelDownload /
        ReopenAndStartSecondDownload /
        OldDownloadCleanupTemp /
        DownloadLastChunk /
        VerifyAndFinishDownload       -> Updater.download(), cancel(), _install(), download_installer()
                                         (installer.py:34-61,175-236)
      - StartCallbackIter / IterStep* /
        RemoveCb1DuringIter           -> start_update_checker() callback loop (service.py:450-452)
      - AddonStartCheck / FinishCheck -> AddonUpdateChecker thread run/emit
    External boundary assumptions:
      - Windows path.unlink(missing_ok=True) removes the file at the exact path owned by that
        download attempt; without uuid4 per-attempt directories, two attempts share slot 1.
      - TrackPopupMenu runs a nested modal loop on the Qt main thread until WM_CANCELMODE.
      - Replacement process polls Win32 manual-reset events across process boundaries.
*)
EXTENDS Naturals, Sequences, FiniteSets, AsyncAwait

CONSTANTS
    (* Code guard parameters: TRUE = guarded/patched, FALSE = unguarded/defective *)
    GuardWatcherStopDisconnect,   \* watcher.py:208,231-233 (_stopped + disconnect config_modified)
    GuardBatchStopOnClose,        \* watcher.py:171 (check self._closed inside batch loop)
    GuardSnapshotUpdateCallbacks, \* update/service.py:451 (iterate tuple(_update_callbacks))
    GuardRecheckCancelAfterLoop,  \* update/installer.py:53,229 (re-check cancelled after last chunk)
    GuardUniqueTempPath,          \* update/installer.py:183 (uuid4 temp dir per download attempt)
    GuardStopGraphicsMemBeforeClose \* application.py:165-205 (_graphics_memory.stop() before window close)

VARIABLES
    (* --- App / Tray / Reload Handshake --- *)
    appState,          \* "Running" | "Closing" | "Destroyed"
    trayMenuOpen,      \* BOOLEAN: TrackPopupMenu modal loop active on main thread
    reloadLock,        \* BOOLEAN: controller._reload_lock held
    reloadQueued,      \* BOOLEAN: finishReload queued on main thread
    exitingEvt,        \* BOOLEAN: _reload_exiting_event set
    timeoutEvt,        \* BOOLEAN: _reload_timeout_event set (replacement 10s deadline)
    newProc,           \* "None" | "Waiting" | "Extended" | "Started" | "Aborted"
    reloadAborted,     \* BOOLEAN: on_abort called after timeout

    (* --- ConfigWatcher & FolderWatch Batch --- *)
    watcherStopped,    \* BOOLEAN: ConfigWatcher.stop() has returned
    watcherConnected,  \* BOOLEAN: bar_manager.config_modified connected to _watch_outside
    lateConfigSeen,    \* BOOLEAN: a late config_modified signal arrived after watcher.stop()
    watchHandles,      \* 0..2: open FolderWatch OS handles
    watchClosed,       \* BOOLEAN: active FolderWatch._closed
    batchLeft,         \* 0..2: remaining FILE_NOTIFY_INFORMATION entries in current batch
    cbAfterClose,      \* BOOLEAN: _on_change invoked on a closed FolderWatch

    (* --- Updater Download / Cancel / Temp Path --- *)
    dlState,           \* "Ready" | "Downloading" | "Verifying" | "Installing"
    dlCancel,          \* BOOLEAN: active download cancelled Event set
    dlTempOwner,       \* 0..2: 0=none, 1=dl1, 2=dl2 (reopened UpdateWindow)
    dl2Slot,           \* 0..2: temp dir slot assigned to dl2 (0 when dl2 not started)
    dlDiskState,       \* [1..2 -> {"Absent", "Dl1", "Dl2"}]: file contents in each temp slot on disk
    dl1CleanupPending, \* BOOLEAN: cancelled dl1 worker still has except/finally unlink to run on slot 1
    dlLaunched,        \* BOOLEAN: launch_installer invoked

    (* --- Update Callback Snapshot & Addon Checker --- *)
    cbState,           \* "Idle" | "Iter1" | "Iter2" | "Done"
    cbUsingSnapshot,   \* BOOLEAN: iteration took snapshot at start
    cb1Removed,        \* BOOLEAN: tray.close() removed cb1 during iteration
    cb2Called,         \* BOOLEAN: cb2 received update notification
    addonState,        \* "Idle" | "Running" | "Deleted"
    gmStopped,         \* BOOLEAN: _graphics_memory.stop() invoked
    windowsClosed      \* BOOLEAN: bars.shutdown()/close_windows() invoked

vars == <<
    appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
    watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
    dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
    cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed
>>

Init ==
    /\ appState = "Running"
    /\ trayMenuOpen = FALSE
    /\ reloadLock = FALSE
    /\ reloadQueued = FALSE
    /\ exitingEvt = FALSE
    /\ timeoutEvt = FALSE
    /\ newProc = "None"
    /\ reloadAborted = FALSE
    /\ watcherStopped = FALSE
    /\ watcherConnected = TRUE
    /\ lateConfigSeen = FALSE
    /\ watchHandles = 1
    /\ watchClosed = FALSE
    /\ batchLeft = 0
    /\ cbAfterClose = FALSE
    /\ dlState = "Ready"
    /\ dlCancel = FALSE
    /\ dlTempOwner = 0
    /\ dl2Slot = 0
    /\ dlDiskState = [s \in 1..2 |-> "Absent"]
    /\ dl1CleanupPending = FALSE
    /\ dlLaunched = FALSE
    /\ cbState = "Idle"
    /\ cbUsingSnapshot = FALSE
    /\ cb1Removed = FALSE
    /\ cb2Called = FALSE
    /\ addonState = "Idle"
    /\ gmStopped = FALSE
    /\ windowsClosed = FALSE

TypeOK ==
    /\ appState \in {"Running", "Closing", "Destroyed"}
    /\ trayMenuOpen \in BOOLEAN
    /\ reloadLock \in BOOLEAN
    /\ reloadQueued \in BOOLEAN
    /\ exitingEvt \in BOOLEAN
    /\ timeoutEvt \in BOOLEAN
    /\ newProc \in {"None", "Waiting", "Extended", "Started", "Aborted"}
    /\ reloadAborted \in BOOLEAN
    /\ watcherStopped \in BOOLEAN
    /\ watcherConnected \in BOOLEAN
    /\ lateConfigSeen \in BOOLEAN
    /\ watchHandles \in 0..2
    /\ watchClosed \in BOOLEAN
    /\ batchLeft \in 0..2
    /\ cbAfterClose \in BOOLEAN
    /\ dlState \in {"Ready", "Downloading", "Verifying", "Installing"}
    /\ dlCancel \in BOOLEAN
    /\ dlTempOwner \in 0..2
    /\ dl2Slot \in 0..2
    /\ dlDiskState \in [1..2 -> {"Absent", "Dl1", "Dl2"}]
    /\ dl1CleanupPending \in BOOLEAN
    /\ dlLaunched \in BOOLEAN
    /\ cbState \in {"Idle", "Iter1", "Iter2", "Done"}
    /\ cbUsingSnapshot \in BOOLEAN
    /\ cb1Removed \in BOOLEAN
    /\ cb2Called \in BOOLEAN
    /\ addonState \in {"Idle", "Running", "Deleted"}
    /\ gmStopped \in BOOLEAN
    /\ windowsClosed \in BOOLEAN

(* -------------------------------------------------------------------------
   1. Tray Modal Menu, Reload Handshake (Dekker), and Shutdown
   ------------------------------------------------------------------------- *)

TrayOpenMenu ==
    /\ appState = "Running"
    /\ ~trayMenuOpen
    /\ trayMenuOpen' = TRUE
    /\ UNCHANGED <<appState, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

TrayCloseMenu ==
    /\ trayMenuOpen
    /\ trayMenuOpen' = FALSE
    /\ UNCHANGED <<appState, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

ReloadRequest ==
    /\ appState = "Running"
    /\ ~reloadLock
    /\ newProc = "None"
    /\ reloadLock' = TRUE
    /\ reloadQueued' = TRUE
    /\ exitingEvt' = FALSE
    /\ timeoutEvt' = FALSE
    /\ newProc' = "Waiting"
    /\ reloadAborted' = FALSE
    /\ UNCHANGED <<appState, trayMenuOpen,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

(* Replacement process hits 10s deadline while old instance may still be in TrackPopupMenu. *)
NewProcDeadline ==
    /\ newProc = "Waiting"
    /\ IF exitingEvt
       THEN /\ newProc' = "Extended"
            /\ timeoutEvt' = timeoutEvt
       ELSE /\ timeoutEvt' = TRUE
            /\ newProc' = "Aborted"
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

(* controller._finish_reload_exit() runs on main thread (via QueuedConnection). *)
FinishReload ==
    /\ reloadQueued
    /\ appState = "Running"
    /\ reloadQueued' = FALSE
    /\ exitingEvt' = TRUE
    /\ IF timeoutEvt
       THEN /\ exitingEvt' = FALSE
            /\ reloadLock' = FALSE
            /\ reloadAborted' = TRUE
            /\ appState' = appState
            /\ trayMenuOpen' = trayMenuOpen
       ELSE /\ reloadLock' = reloadLock
            /\ reloadAborted' = reloadAborted
            /\ appState' = "Closing"
            /\ trayMenuOpen' = FALSE  \* YASBApplication.exit() calls tray.dismiss_menu()
    /\ UNCHANGED <<timeoutEvt, newProc,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

RequestExit ==
    /\ appState = "Running"
    /\ appState' = "Closing"
    /\ trayMenuOpen' = FALSE  \* YASBApplication.exit() sends WM_CANCELMODE
    /\ reloadQueued' = FALSE
    /\ UNCHANGED <<reloadLock, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

(* CleanupAndDestroy finishes closing watcher, tray, addon checker, engine. *)
CleanupAndDestroy ==
    /\ appState = "Closing"
    /\ appState' = "Destroyed"
    /\ watcherStopped' = TRUE
    /\ watcherConnected' = IF GuardWatcherStopDisconnect THEN FALSE ELSE watcherConnected
    /\ watchHandles' = 0
    /\ watchClosed' = TRUE
    /\ addonState' = "Deleted"
    /\ cb1Removed' = TRUE
    /\ gmStopped' = IF GuardStopGraphicsMemBeforeClose THEN TRUE ELSE gmStopped
    /\ windowsClosed' = TRUE
    /\ IF newProc \in {"Waiting", "Extended"}
       THEN newProc' = "Started"
       ELSE newProc' = newProc
    /\ UNCHANGED <<trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, reloadAborted,
                   lateConfigSeen, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb2Called>>

(* -------------------------------------------------------------------------
   2. ConfigWatcher & FolderWatch Batch
   ------------------------------------------------------------------------- *)

WatcherReceiveBatch ==
    /\ appState = "Running"
    /\ ~watcherStopped
    /\ ~watchClosed
    /\ batchLeft = 0
    /\ batchLeft' = 2
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

(* Dispatch first entry of batch, which closes the FolderWatch (config change / stop). *)
WatcherDispatchClosesWatch ==
    /\ batchLeft = 2
    /\ ~watchClosed
    /\ watchClosed' = TRUE
    /\ batchLeft' = 1
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

(* Dispatch next entry of batch: guarded code breaks if _closed is TRUE. *)
WatcherDispatchNext ==
    /\ batchLeft > 0
    /\ (batchLeft = 1 \/ watchClosed)
    /\ IF GuardBatchStopOnClose /\ watchClosed
       THEN /\ batchLeft' = 0
            /\ cbAfterClose' = cbAfterClose
       ELSE /\ batchLeft' = batchLeft - 1
            /\ cbAfterClose' = (cbAfterClose \/ watchClosed)
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

(* Late config_modified signal fires after ConfigWatcher.stop().
   With GuardWatcherStopDisconnect, the signal is disconnected / ignored by _stopped.
   Without it, _watch_outside() allocates a new leaked FolderWatch handle. *)
LateConfigModified ==
    /\ watcherStopped
    /\ ~lateConfigSeen
    /\ lateConfigSeen' = TRUE
    /\ IF watcherConnected /\ watchHandles < 2
       THEN watchHandles' = watchHandles + 1
       ELSE watchHandles' = watchHandles
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

(* -------------------------------------------------------------------------
   3. Updater Download / Cancel / Reopen Temp Path
   ------------------------------------------------------------------------- *)

StartDownload ==
    /\ appState = "Running"
    /\ dlState = "Ready"
    /\ ~dlLaunched
    /\ ~dl1CleanupPending
    /\ dlState' = "Downloading"
    /\ dlCancel' = FALSE
    /\ dlTempOwner' = 1
    /\ dl2Slot' = 0
    /\ dlDiskState' = [dlDiskState EXCEPT ![1] = "Dl1"]
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

CancelDownload ==
    /\ dlState = "Downloading"
    /\ ~dlCancel
    /\ dlCancel' = TRUE
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

(* Reopen UpdateWindow after cancel while old worker still has to unlink slot 1.
   With GuardUniqueTempPath (uuid4 dir), dl2 writes to slot 2; without it, dl2 shares slot 1. *)
ReopenAndStartSecondDownload ==
    /\ appState = "Running"
    /\ dlState = "Downloading"
    /\ dlCancel
    /\ dlTempOwner = 1
    /\ LET slot == IF GuardUniqueTempPath THEN 2 ELSE 1
       IN /\ dlTempOwner' = 2
          /\ dl2Slot' = slot
          /\ dlDiskState' = [dlDiskState EXCEPT ![slot] = "Dl2"]
          /\ dl1CleanupPending' = TRUE
    /\ dlState' = "Downloading"
    /\ dlCancel' = FALSE
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

(* Cancelled dl1 worker reaches except/finally and unlinks its temp path (slot 1). *)
OldDownloadCleanupTemp ==
    /\ dl1CleanupPending
    /\ dl1CleanupPending' = FALSE
    /\ dlDiskState' = [dlDiskState EXCEPT ![1] = "Absent"]
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

DownloadLastChunk ==
    /\ dlState = "Downloading"
    /\ dlState' = "Verifying"
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

VerifyAndFinishDownload ==
    /\ dlState = "Verifying"
    /\ IF GuardRecheckCancelAfterLoop /\ dlCancel
       THEN /\ dlState' = "Ready"
            /\ LET activeSlot == IF dlTempOwner = 2 /\ dl2Slot /= 0 THEN dl2Slot ELSE 1
               IN dlDiskState' = [dlDiskState EXCEPT ![activeSlot] = "Absent"]
            /\ dlTempOwner' = 0
            /\ dl2Slot' = 0
            /\ dlLaunched' = dlLaunched
       ELSE /\ dlState' = "Installing"
            /\ dlDiskState' = dlDiskState
            /\ dlTempOwner' = dlTempOwner
            /\ dl2Slot' = dl2Slot
            /\ dlLaunched' = TRUE
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlCancel, dl1CleanupPending,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

(* -------------------------------------------------------------------------
   4. Update Callbacks Iteration & Addon Update Check
   ------------------------------------------------------------------------- *)

StartCallbackIter ==
    /\ appState = "Running"
    /\ cbState = "Idle"
    /\ ~cb1Removed
    /\ cbState' = "Iter1"
    /\ cbUsingSnapshot' = GuardSnapshotUpdateCallbacks
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

(* cb1 runs; concurrently tray.close() may remove cb1 from _update_callbacks. *)
IterStep1 ==
    /\ cbState = "Iter1"
    /\ cbState' = "Iter2"
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbUsingSnapshot, cb1Removed, cb2Called, addonState, gmStopped, windowsClosed>>

RemoveCb1DuringIter ==
    /\ cbState = "Iter1"
    /\ ~cb1Removed
    /\ cb1Removed' = TRUE
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb2Called, addonState, gmStopped, windowsClosed>>

(* Without snapshot, removing index 0 shifts cb2 to index 0 so iterator stops and skips cb2. *)
IterStep2 ==
    /\ cbState = "Iter2"
    /\ cbState' = "Done"
    /\ cb2Called' = (cbUsingSnapshot \/ ~cb1Removed)
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbUsingSnapshot, cb1Removed, addonState, gmStopped, windowsClosed>>

AddonStartCheck ==
    /\ appState = "Running"
    /\ addonState = "Idle"
    /\ addonState' = "Running"
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, gmStopped, windowsClosed>>

(* Worker finishes and calls self._found.emit(updates), catching RuntimeError if Deleted. *)
AddonFinishCheck ==
    /\ addonState = "Running"
    /\ addonState' = "Idle"
    /\ UNCHANGED <<appState, trayMenuOpen, reloadLock, reloadQueued, exitingEvt, timeoutEvt, newProc, reloadAborted,
                   watcherStopped, watcherConnected, lateConfigSeen, watchHandles, watchClosed, batchLeft, cbAfterClose,
                   dlState, dlCancel, dlTempOwner, dl2Slot, dlDiskState, dl1CleanupPending, dlLaunched,
                   cbState, cbUsingSnapshot, cb1Removed, cb2Called, gmStopped, windowsClosed>>

(* Cyclic reset from quiescent destroyed state so TLC deadlock checking stays active. *)
ResetCycle ==
    /\ appState = "Destroyed"
    /\ batchLeft = 0
    /\ lateConfigSeen
    /\ ~dl1CleanupPending
    /\ appState' = "Running"
    /\ trayMenuOpen' = FALSE
    /\ reloadLock' = FALSE
    /\ reloadQueued' = FALSE
    /\ exitingEvt' = FALSE
    /\ timeoutEvt' = FALSE
    /\ newProc' = "None"
    /\ reloadAborted' = FALSE
    /\ watcherStopped' = FALSE
    /\ watcherConnected' = TRUE
    /\ lateConfigSeen' = FALSE
    /\ watchHandles' = 1
    /\ watchClosed' = FALSE
    /\ batchLeft' = 0
    /\ cbAfterClose' = FALSE
    /\ dlState' = "Ready"
    /\ dlCancel' = FALSE
    /\ dlTempOwner' = 0
    /\ dl2Slot' = 0
    /\ dlDiskState' = [s \in 1..2 |-> "Absent"]
    /\ dl1CleanupPending' = FALSE
    /\ dlLaunched' = FALSE
    /\ cbState' = "Idle"
    /\ cbUsingSnapshot' = FALSE
    /\ cb1Removed' = FALSE
    /\ cb2Called' = FALSE
    /\ addonState' = "Idle"
    /\ gmStopped' = FALSE
    /\ windowsClosed' = FALSE

Next ==
    \/ TrayOpenMenu
    \/ TrayCloseMenu
    \/ ReloadRequest
    \/ NewProcDeadline
    \/ FinishReload
    \/ RequestExit
    \/ CleanupAndDestroy
    \/ WatcherReceiveBatch
    \/ WatcherDispatchClosesWatch
    \/ WatcherDispatchNext
    \/ LateConfigModified
    \/ StartDownload
    \/ CancelDownload
    \/ ReopenAndStartSecondDownload
    \/ OldDownloadCleanupTemp
    \/ DownloadLastChunk
    \/ VerifyAndFinishDownload
    \/ StartCallbackIter
    \/ IterStep1
    \/ RemoveCb1DuringIter
    \/ IterStep2
    \/ AddonStartCheck
    \/ AddonFinishCheck
    \/ ResetCycle

Spec ==
    Init /\ [][Next]_vars
    /\ WF_vars(FinishReload)
    /\ WF_vars(RequestExit)
    /\ WF_vars(CleanupAndDestroy)
    /\ WF_vars(WatcherDispatchClosesWatch)
    /\ WF_vars(WatcherDispatchNext)
    /\ WF_vars(OldDownloadCleanupTemp)

(* -------------------------------------------------------------------------
   Safety Invariants (over real domain state)
   ------------------------------------------------------------------------- *)

(* Stopped ConfigWatcher must never leak/re-open FolderWatch handles. *)
NoWatcherReopenAfterStop ==
    watcherStopped => watchHandles = 0

(* FolderWatch must never dispatch remaining batch entries after closing. *)
NoCallbackOnClosedWatch ==
    ~cbAfterClose

(* Cancelled download must never launch msiexec installer. *)
NoInstallAfterCancel ==
    dlCancel => ~dlLaunched

(* Reopened UpdateWindow download must keep its own temp file intact on disk. *)
NoTempPathCollision ==
    (dlTempOwner = 2 /\ dl2Slot /= 0) => dlDiskState[dl2Slot] = "Dl2"

(* Concurrent removal of cb1 during UpdateChecker iteration must never skip cb2. *)
NoSkippedUpdateCallback ==
    (cbState = "Done") => cb2Called

(* Dekker handshake: replacement never starts while old instance aborted reload and keeps running. *)
NoSplitBrainReload ==
    ~(reloadAborted /\ newProc = "Started")

(* GraphicsMemory WinEventHook and release timers must be stopped before windows close. *)
NoGraphicsMemHookDuringWindowClose ==
    windowsClosed => gmStopped

(* -------------------------------------------------------------------------
   Liveness Property
   ------------------------------------------------------------------------- *)

(* Once shutdown begins, app reaches Destroyed and all batch work drains. *)
ShutdownCompletes ==
    (appState = "Closing") ~> (appState = "Destroyed" /\ batchLeft = 0)

=============================================================================
