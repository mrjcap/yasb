-------------------------- MODULE WallpapersIcons --------------------------
(*
  Formal specification for the YASB wallpapers-and-icon-services subsystem
  at clean upstream main @ e01ca820:
    1. WallpaperEngine & WallpaperManager (engine.py:685-758, manager.py:84-118):
       - DComp/HWND swap lifecycle, WM_DESTROY racing _ImageLoader.loaded
         (WALL-03, GUARD_ENGINE_WINDOW_DESTROYED_CHECK, existing_f35ba8f2)
       - close() clearing WallpaperManager._engine before queued _on_finished()
         fires assert engine is not None (WALL-04, GUARD_ENGINE_CLOSE_CANCELS_FINISH,
         existing_f35ba8f2)
    2. IconService (service.py:185-239):
       - Background icon loader thread <-> GUI thread _change_pending /
         _icon_loaded.emit() RuntimeError recovery
         (ICON-02, GUARD_ICON_RESET_PENDING_ON_EMIT_ERR, existing_f35ba8f2)
       - [e01ca820/41992c6f] _reload_all() clearing _cache on Windows darkChanged
         without bumping _epoch or clearing _waiting, so an in-flight light-mode
         _load() repopulates the dark-mode cache and blocks re-enqueueing
         (ICON-03, GUARD_ICON_RELOAD_EPOCH, new_e01ca820)
    3. Thumbnails atomic write (thumbnails.py:29-42):
       Unique per-thread temp file + os.replace() (no corruption; duplicate render benign).
    4. Worker signal ownership (worker.py):
       _running keeps WorkerSignals alive from creation until GUI _deliver().

  REFINEMENT MAPPING:
    Variables -> Source state (verified against repo HEAD):
      - wpState, wpCommittedCount : WallpaperEngine._committed / transition lifecycle
                                    (src/core/services/wallpapers/engine.py:627-789)
      - wpHwnd, wpWindowDestroyed : WallpaperEngine._window_destroyed & _engines[hwnd]
                                    (engine.py:541-555,627,656,741-745,786)
      - wpShowOnDestroyed         : Witness for _show() called after WM_DESTROY (engine.py:696-733)
      - wpEngineClosed, wpFinishAfterClose :
                                    WallpaperEngine._closed & WallpaperManager._engine teardown
                                    (engine.py:759-789; manager.py:44,80-106,155-166)
      - iconState, iconChangePending, iconSignalQueued, iconStopped :
                                    IconService._change_pending, _icon_loaded, _stopped
                                    (src/core/utils/icons/service.py:236-243,283-348,406-410)
      - iconEmitFaultUsed         : Fault-injection budget bounding RuntimeError on _icon_loaded.emit()
      - iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme :
                                    IconService._epoch, _waiting, _cache theme generation
                                    (service.py:203-219,250-264,283-331)
      - iconStaleCached, iconReloadBlocked : Witnesses for stale light icon / stuck _waiting after reload
      - thumbPC, thumbSaved       : Per-thread thumbnail save via unique .tmp + os.replace()
                                    (src/core/services/wallpapers/thumbnails.py:47-58)
      - workerState, workerInRunning : core.utils.worker._running membership under _running_lock
                                    (src/core/utils/worker.py:21-25,33-68)
    Atomic actions -> Source ranges:
      - WpStart / WpWindowsDestroy / WpOnImagesLoaded / WpFinishTimer / WpOnWindowDestroyed / WpCloseEarly / WpClose :
                                    GUI-thread slots & WndProc (engine.py:544-555,662-789; manager.py:80-166)
      - IconEnqueue / IconReloadAll / IconStop : Under IconService._lock (service.py:203-219,250-274,406-410)
      - IconStartLoad / IconLoadComplete : Worker thread acquiring/releasing _lock (service.py:283-335)
      - IconEmitOk / IconEmitRuntimeError / IconDeliverOnGui : Signal emit outside _lock and GUI slot
                                    (service.py:236-245,339-349)
      - ThumbEnter / ThumbSave    : Independent thread save + atomic os.replace (thumbnails.py:47-58)
      - WorkerSpawn / WorkerEmit / WorkerDeliver : _running_lock add/discard (worker.py:21-25,44-68)
    External boundary assumptions (verified empirically by tests/fv/test_wallpapers_icons_fv.py
    and tests/fv/test_addons_wallpapers_icons_e01ca820_fv.py):
      - Explorer WM_DESTROY timing and Qt 0ms _destroy_timer / _finish_timer ordering are nondeterministic.
      - DirectComposition / WinRT desktop_window_target COM calls are abstracted away.
      - os.replace() on NTFS is assumed atomic across concurrent thumbnail writers.
      - Qt queued-signal RuntimeError on deleted QObject is injected at most once (iconEmitFaultUsed).
*)
EXTENDS Naturals, AsyncAwait

CONSTANTS
    GUARD_ENGINE_WINDOW_DESTROYED_CHECK,
    GUARD_ENGINE_CLOSE_CANCELS_FINISH,
    GUARD_ICON_RESET_PENDING_ON_EMIT_ERR,
    GUARD_ICON_RELOAD_EPOCH

VARIABLES
    (* WallpaperEngine / WallpaperManager *)
    wpState,            \* "Idle" | "Loading" | "Showing" | "Committed" | "Closed"
    wpHwnd,             \* AsyncAwait ObjStates: "Alive" | "Closing" | "Destroyed"
    wpWindowDestroyed,  \* BOOLEAN: set by WM_DESTROY handler before 0ms timer fires
    wpShowOnDestroyed,  \* BOOLEAN: TRUE if _show() touched a destroyed HWND (WALL-03)
    wpCommittedCount,   \* 0..1: wallpaper committed at most once per engine
    wpEngineClosed,     \* BOOLEAN: engine.close() cleared WallpaperManager._engine
    wpFinishAfterClose, \* BOOLEAN: TRUE if _on_finished() fired after close() (WALL-04)

    (* IconService *)
    iconState,          \* "Idle" | "Queued" | "Loading" | "EmitPending" | "SignalQueued" | "Stopped"
    iconChangePending,  \* BOOLEAN: _change_pending flag
    iconSignalQueued,   \* BOOLEAN: _icon_loaded signal queued for GUI thread
    iconStopped,        \* BOOLEAN: _stopped flag
    iconEmitFaultUsed,  \* BOOLEAN: bounds RuntimeError fault injection to 1 occurrence
    iconEpoch,          \* 0..1: theme generation (0 = light, 1 = dark after _reload_all)
    iconReqEpoch,       \* 0..1: epoch captured when worker dequeued key
    iconWaiting,        \* BOOLEAN: key currently present in _waiting
    iconCacheTheme,     \* "None" | "Light" | "Dark"
    iconStaleCached,    \* BOOLEAN: TRUE if light icon written into dark-mode cache (ICON-03)
    iconReloadBlocked,  \* BOOLEAN: TRUE if post-reload get_icon() skipped enqueue due to stale _waiting (ICON-03)

    (* Thumbnails atomic write *)
    thumbPC,            \* [ThumbThreads -> {"Idle", "Rendering", "Done"}]
    thumbSaved,         \* BOOLEAN

    (* Worker signal lifecycle *)
    workerState,        \* "Init" | "Running" | "Emitted" | "Done"
    workerInRunning     \* BOOLEAN: WorkerSignals present in _running set

vars == <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
          wpEngineClosed, wpFinishAfterClose,
          iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
          iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
          thumbPC, thumbSaved,
          workerState, workerInRunning>>

ThumbThreads == {"T1", "T2"}

Init ==
    /\ wpState = "Idle"
    /\ wpHwnd = "Alive"
    /\ wpWindowDestroyed = FALSE
    /\ wpShowOnDestroyed = FALSE
    /\ wpCommittedCount = 0
    /\ wpEngineClosed = FALSE
    /\ wpFinishAfterClose = FALSE
    /\ iconState = "Idle"
    /\ iconChangePending = FALSE
    /\ iconSignalQueued = FALSE
    /\ iconStopped = FALSE
    /\ iconEmitFaultUsed = FALSE
    /\ iconEpoch = 0
    /\ iconReqEpoch = 0
    /\ iconWaiting = FALSE
    /\ iconCacheTheme = "None"
    /\ iconStaleCached = FALSE
    /\ iconReloadBlocked = FALSE
    /\ thumbPC = [t \in ThumbThreads |-> "Idle"]
    /\ thumbSaved = FALSE
    /\ workerState = "Init"
    /\ workerInRunning = FALSE

TypeOK ==
    /\ wpState \in {"Idle", "Loading", "Showing", "Committed", "Closed"}
    /\ wpHwnd \in ObjStates
    /\ wpWindowDestroyed \in BOOLEAN
    /\ wpShowOnDestroyed \in BOOLEAN
    /\ wpCommittedCount \in 0..1
    /\ wpEngineClosed \in BOOLEAN
    /\ wpFinishAfterClose \in BOOLEAN
    /\ iconState \in {"Idle", "Queued", "Loading", "EmitPending", "SignalQueued", "Stopped"}
    /\ iconChangePending \in BOOLEAN
    /\ iconSignalQueued \in BOOLEAN
    /\ iconStopped \in BOOLEAN
    /\ iconEmitFaultUsed \in BOOLEAN
    /\ iconEpoch \in 0..1
    /\ iconReqEpoch \in 0..1
    /\ iconWaiting \in BOOLEAN
    /\ iconCacheTheme \in {"None", "Light", "Dark"}
    /\ iconStaleCached \in BOOLEAN
    /\ iconReloadBlocked \in BOOLEAN
    /\ thumbPC \in [ThumbThreads -> {"Idle", "Rendering", "Done"}]
    /\ thumbSaved \in BOOLEAN
    /\ workerState \in {"Init", "Running", "Emitted", "Done"}
    /\ workerInRunning \in BOOLEAN

(* -------------------------------------------------------------------------
   1. WallpaperEngine Actions (src/core/services/wallpapers/engine.py)
   ------------------------------------------------------------------------- *)

WpStart ==
    /\ wpState = "Idle"
    /\ wpHwnd = "Alive"
    /\ wpState' = "Loading"
    /\ UNCHANGED <<wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

\* Explorer sends WM_DESTROY: _window_procedure pops _engines and starts 0ms _destroy_timer.
WpWindowsDestroy ==
    /\ wpState \in {"Loading", "Showing"}
    /\ ~wpWindowDestroyed
    /\ wpHwnd' = "Destroyed"
    /\ wpWindowDestroyed' = TRUE
    /\ UNCHANGED <<wpState, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

\* _on_images_loaded arrives on GUI thread (may race ahead of 0ms _destroy_timer).
WpOnImagesLoaded ==
    /\ wpState = "Loading"
    /\ IF GUARD_ENGINE_WINDOW_DESTROYED_CHECK /\ wpWindowDestroyed
       THEN UNCHANGED <<wpState, wpShowOnDestroyed>>
       ELSE /\ wpState' = "Showing"
            /\ wpShowOnDestroyed' = (wpHwnd = "Destroyed")
    /\ UNCHANGED <<wpHwnd, wpWindowDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

\* Normal _finish_timer timeout commits wallpaper.
WpFinishTimer ==
    /\ wpState = "Showing"
    /\ ~wpWindowDestroyed
    /\ ~wpEngineClosed
    /\ wpState' = "Committed"
    /\ wpCommittedCount' = wpCommittedCount + 1
    /\ UNCHANGED <<wpHwnd, wpWindowDestroyed, wpShowOnDestroyed,
                   wpEngineClosed, wpFinishAfterClose,
                   iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

\* 0ms _destroy_timer fires on_window_destroyed(): commits if needed and closes.
WpOnWindowDestroyed ==
    /\ wpState \in {"Loading", "Showing"}
    /\ wpWindowDestroyed
    /\ wpState' = "Closed"
    /\ wpCommittedCount' = wpCommittedCount + 1
    /\ wpEngineClosed' = TRUE
    /\ UNCHANGED <<wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpFinishAfterClose,
                   iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

\* aboutToQuit calls engine.close() while Showing, before _finish_timer fires (WALL-04).
WpCloseEarly ==
    /\ wpState = "Showing"
    /\ ~wpEngineClosed
    /\ wpEngineClosed' = TRUE
    /\ wpHwnd' = "Destroyed"
    /\ wpState' = "Closed"
    /\ UNCHANGED <<wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount, wpFinishAfterClose,
                   iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

\* Queued singleShot _on_finished() runs on same event-loop turn after close() cleared _engine.
WpLateFinishAfterClose ==
    /\ wpState = "Closed"
    /\ wpEngineClosed
    /\ wpCommittedCount = 0
    /\ ~wpFinishAfterClose
    /\ IF GUARD_ENGINE_CLOSE_CANCELS_FINISH
       THEN UNCHANGED wpFinishAfterClose
       ELSE wpFinishAfterClose' = TRUE
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount, wpEngineClosed,
                   iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

\* Engine close() after normal commit.
WpClose ==
    /\ wpState = "Committed"
    /\ wpState' = "Closed"
    /\ wpHwnd' = "Destroyed"
    /\ wpEngineClosed' = TRUE
    /\ UNCHANGED <<wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount, wpFinishAfterClose,
                   iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

(* -------------------------------------------------------------------------
   2. IconService Actions (src/core/utils/icons/service.py)
   ------------------------------------------------------------------------- *)

IconEnqueue ==
    /\ iconState = "Idle"
    /\ ~iconStopped
    /\ iconState' = "Queued"
    /\ iconWaiting' = TRUE
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

IconStartLoad ==
    /\ iconState = "Queued"
    /\ IF iconStopped
       THEN /\ iconState' = "Idle"
            /\ iconWaiting' = FALSE
            /\ UNCHANGED iconReqEpoch
       ELSE /\ iconState' = "Loading"
            /\ iconReqEpoch' = iconEpoch
            /\ UNCHANGED iconWaiting
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

\* [e01ca820/41992c6f] WindowsTheme.darkChanged -> _reload_all() clears _cache (light -> dark).
\* Unpatched: does NOT bump _epoch or clear _waiting.
IconReloadAll ==
    /\ ~iconStopped
    /\ iconEpoch = 0
    /\ iconState \in {"Queued", "Loading"}
    /\ iconEpoch' = 1
    /\ iconCacheTheme' = "None"
    /\ IF GUARD_ICON_RELOAD_EPOCH
       THEN /\ iconWaiting' = FALSE
            /\ UNCHANGED iconReloadBlocked
       ELSE /\ iconReloadBlocked' = (iconReloadBlocked \/ iconWaiting)
            /\ UNCHANGED iconWaiting
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconReqEpoch, iconStaleCached,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

\* Worker finishes _load(key) and acquires _lock.
IconLoadComplete ==
    /\ iconState = "Loading"
    /\ IF iconStopped
       THEN /\ iconState' = "Idle"
            /\ iconWaiting' = FALSE
            /\ UNCHANGED <<iconChangePending, iconCacheTheme, iconStaleCached>>
       ELSE IF GUARD_ICON_RELOAD_EPOCH /\ iconReqEpoch /= iconEpoch
            THEN \* Patched: discard stale light-mode icon; do not touch cache or newer _waiting!
                 /\ iconState' = "Idle"
                 /\ UNCHANGED <<iconChangePending, iconWaiting, iconCacheTheme, iconStaleCached>>
            ELSE /\ iconState' = "EmitPending"
                 /\ iconChangePending' = TRUE
                 /\ iconWaiting' = FALSE
                 /\ iconCacheTheme' = IF iconReqEpoch = 0 THEN "Light" ELSE "Dark"
                 /\ iconStaleCached' = (iconStaleCached \/ (iconEpoch = 1 /\ iconReqEpoch = 0))
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

IconEmitOk ==
    /\ iconState = "EmitPending"
    /\ iconState' = "SignalQueued"
    /\ iconSignalQueued' = TRUE
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconChangePending, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

\* _icon_loaded.emit() raises RuntimeError (deleted C++ QObject / teardown race).
IconEmitRuntimeError ==
    /\ iconState = "EmitPending"
    /\ ~iconEmitFaultUsed
    /\ iconEmitFaultUsed' = TRUE
    /\ iconState' = "Idle"
    /\ iconChangePending' = IF GUARD_ICON_RESET_PENDING_ON_EMIT_ERR THEN FALSE ELSE iconChangePending
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconSignalQueued, iconStopped,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

IconDeliverOnGui ==
    /\ iconState = "SignalQueued"
    /\ iconSignalQueued
    /\ iconState' = "Idle"
    /\ iconChangePending' = FALSE
    /\ iconSignalQueued' = FALSE
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

IconStop ==
    /\ ~iconStopped
    /\ iconState /= "Stopped"
    /\ iconStopped' = TRUE
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconState, iconChangePending, iconSignalQueued, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

IconThreadExit ==
    /\ iconStopped
    /\ iconState = "Idle"
    /\ ~iconSignalQueued
    /\ iconState' = "Stopped"
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerState, workerInRunning>>

(* -------------------------------------------------------------------------
   3. Thumbnails Atomic Write Actions (src/core/services/wallpapers/thumbnails.py)
   ------------------------------------------------------------------------- *)

ThumbEnter(t) ==
    /\ thumbPC[t] = "Idle"
    /\ thumbPC' = [thumbPC EXCEPT ![t] = IF thumbSaved THEN "Done" ELSE "Rendering"]
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbSaved, workerState, workerInRunning>>

ThumbSave(t) ==
    /\ thumbPC[t] = "Rendering"
    /\ thumbSaved' = TRUE
    /\ thumbPC' = [thumbPC EXCEPT ![t] = "Done"]
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   workerState, workerInRunning>>

(* -------------------------------------------------------------------------
   4. Worker Lifecycle Actions (src/core/utils/worker.py)
   ------------------------------------------------------------------------- *)

WorkerSpawn ==
    /\ workerState = "Init"
    /\ workerState' = "Running"
    /\ workerInRunning' = TRUE
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved>>

WorkerEmit ==
    /\ workerState = "Running"
    /\ workerState' = "Emitted"
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved, workerInRunning>>

WorkerDeliver ==
    /\ workerState = "Emitted"
    /\ workerState' = "Done"
    /\ workerInRunning' = FALSE
    /\ UNCHANGED <<wpState, wpHwnd, wpWindowDestroyed, wpShowOnDestroyed, wpCommittedCount,
                   wpEngineClosed, wpFinishAfterClose,
                   iconState, iconChangePending, iconSignalQueued, iconStopped, iconEmitFaultUsed,
                   iconEpoch, iconReqEpoch, iconWaiting, iconCacheTheme, iconStaleCached, iconReloadBlocked,
                   thumbPC, thumbSaved>>

AllDone ==
    /\ wpState = "Closed"
    /\ iconState = "Stopped"
    /\ \A t \in ThumbThreads : thumbPC[t] = "Done"
    /\ workerState = "Done"

DoneStutter ==
    /\ AllDone
    /\ UNCHANGED vars

Next ==
    \/ WpStart
    \/ WpWindowsDestroy
    \/ WpOnImagesLoaded
    \/ WpFinishTimer
    \/ WpOnWindowDestroyed
    \/ WpCloseEarly
    \/ WpLateFinishAfterClose
    \/ WpClose
    \/ IconEnqueue
    \/ IconStartLoad
    \/ IconReloadAll
    \/ IconLoadComplete
    \/ IconEmitOk
    \/ IconEmitRuntimeError
    \/ IconDeliverOnGui
    \/ IconStop
    \/ IconThreadExit
    \/ \E t \in ThumbThreads : ThumbEnter(t) \/ ThumbSave(t)
    \/ WorkerSpawn
    \/ WorkerEmit
    \/ WorkerDeliver
    \/ DoneStutter

Spec ==
    Init /\ [][Next]_vars
    /\ WF_vars(WpStart)
    /\ WF_vars(WpOnImagesLoaded)
    /\ WF_vars(WpFinishTimer)
    /\ WF_vars(WpOnWindowDestroyed)
    /\ WF_vars(WpClose)
    /\ WF_vars(IconStartLoad)
    /\ WF_vars(IconLoadComplete)
    /\ WF_vars(IconEmitOk)
    /\ WF_vars(IconDeliverOnGui)
    /\ WF_vars(IconStop)
    /\ WF_vars(IconThreadExit)
    /\ \A t \in ThumbThreads : WF_vars(ThumbEnter(t)) /\ WF_vars(ThumbSave(t))
    /\ WF_vars(WorkerSpawn)
    /\ WF_vars(WorkerEmit)
    /\ WF_vars(WorkerDeliver)

(* -------------------------------------------------------------------------
   Safety Invariants
   ------------------------------------------------------------------------- *)

NoDCompShowOnDestroyedHwndInv == ~wpShowOnDestroyed
WallpaperSingleCommitInv      == wpCommittedCount <= 1
NoFinishAfterEngineCloseInv   == ~wpFinishAfterClose
NoWedgedChangePendingInv      == iconChangePending => (iconState = "EmitPending" \/ iconSignalQueued)
NoStaleIconAfterThemeReloadInv == ~iconStaleCached /\ ~iconReloadBlocked
WorkerNoLeakOnDoneInv         == (workerState = "Done") => ~workerInRunning

(* -------------------------------------------------------------------------
   Temporal Liveness Properties
   ------------------------------------------------------------------------- *)

AllEventuallyClosed       == <>(wpState = "Closed")
IconEventuallyStopsCleanly == <>(iconState = "Stopped" /\ ~iconChangePending)
ThumbEventuallySaved      == <>(\A t \in ThumbThreads : thumbPC[t] = "Done" /\ thumbSaved)
WorkerEventuallyDone      == <>(workerState = "Done" /\ ~workerInRunning)

=============================================================================
