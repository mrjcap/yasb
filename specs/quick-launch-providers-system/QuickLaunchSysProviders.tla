---------------------- MODULE QuickLaunchSysProviders ----------------------
(*
  Formal specification for the quick-launch-providers-system subsystem:
    1. WslProvider subprocess ownership (wsl.py):
       Management commands (--set-default / --unregister) pass shutdown_event
       and must NOT be killed by on_deactivate() or _run_cmd_then_reload().
       Guarded by SeparateCmdProcs (QLSYS-001).
    2. Generation-fenced cache loading (clipboard_history.py, port_viewer.py):
       In-flight queries whose captured generation is invalidated by
       on_deactivate(), delete, clear_history, or kill must NOT return stale
       entries. Guarded by CheckGenOnReturn (QLSYS-002, QLSYS-004).
    3. WindowSwitcherProvider bridge teardown (window_switcher.py):
       Worker thread emits refresh_requested on _WindowBridge while GUI thread
       may call shutdown(). Guarded by GuardBridgeUnderLock (QLSYS-003).
    4. LaunchHistory atomic persistence (apps.py):
       Concurrent record()/remove()/save() calls must serialize snapshot
       capture and os.replace() so older snapshots never clobber newer disk
       state. Guarded by SerializeHistoryWrite (QLSYS-005).
    5. AppDescriptions singleton & AppsProvider listener lifecycle (apps.py):
       Active DescriptionResolverWorker must remain referenced in _active_desc_workers
       until finished so GC or aboutToQuit shutdown timeout cannot destroy a running
       QThread (QLSYS-006), and replaced AppsProvider instances must disconnect from
       AppDescriptions.changed on shutdown() (QLSYS-007).

  REFINEMENT MAPPING
    Variables:
      wslShutdown               <-> WslProvider._shutdown (wsl.py:209,392)
      wslLoadState              <-> Loader thread phase: Idle / Probe / Cmd (wsl.py:240-355)
      wslLoadProcs              <-> WslProvider._load_procs (wsl.py:225,280-310,382)
      wslCmdProcs               <-> WslProvider._cmd_procs (wsl.py:226,255,402)
      wslCmdState               <-> Management command subprocess lifecycle (wsl.py:246-260,373-413)
      cacheGen                  <-> _generation on ClipboardHistoryProvider / PortViewerProvider
                                    (clipboard_history.py:59,66,417,465; port_viewer.py:134,141,379)
      cacheLoadState            <-> In-flight query execution state (clipboard_history.py:140-279; port_viewer.py:206-245)
      cacheLoadGen              <-> Captured local gen before WinRT/netstat I/O
                                    (clipboard_history.py:148; port_viewer.py:207)
      cacheResultStatus         <-> Returned cache status: None/Fresh/Cancelled/StaleReturned
                                    (clipboard_history.py:272-279; port_viewer.py:235-244)
      wsBridge                  <-> WindowSwitcherProvider._bridge (window_switcher.py:48,143-156,193-201)
      wsShutdown                <-> WindowSwitcherProvider._shutdown (window_switcher.py:43,141,188)
      wsWorkerPc                <-> Worker thread get_results() bridge capture point (window_switcher.py:187-201)
      wsWorkerOutcome           <-> Worker emit() outcome (window_switcher.py:197-201)
      histMemVer                <-> LaunchHistory._history version under _lock (apps.py:39,46-68,120-123)
      histDiskVer               <-> Persisted recent.json version after os.replace() (apps.py:95-111)
      histDiskMaxVer            <-> Monotonic high-water mark of recent.json versions written
      histPending               <-> In-flight temporary snapshot files pending os.replace() (apps.py:101-111)
      appsShutdown              <-> AppDescriptions._shutdown on aboutToQuit (apps.py:306,336)
      provOldShutdown           <-> Replaced AppsProvider._shutdown (apps.py:394-404)
      provOldListener          <-> Replaced AppsProvider slot connected to AppDescriptions.changed
      descState                 <-> DescriptionResolverWorker QThread run state (apps.py:224-268,314-334)
      descPinned                <-> Membership in module-level _active_desc_workers (apps.py:271-284,328-334,362)
      descDestroyedRunningFault <-> QThread destruction while running (0xC0000409)

    Atomic Actions:
      WslStartProbe             <-> WslProvider._start_load_locked() probe phase (wsl.py:229-315)
      WslStartCmd               <-> WslProvider._run_cmd_then_reload() cmd phase (wsl.py:246-260,557-575)
      WslDeactivateOrReload     <-> WslProvider.on_deactivate() / reload kill _load_procs (wsl.py:373-388,566-573)
      WslFinishWork             <-> Loader thread completes probe or cmd (wsl.py:246-355)
      WslShutdown               <-> WslProvider.shutdown() kills all proc sets (wsl.py:390-413)
      CacheStartFetch           <-> Capture gen and begin async fetch (clipboard_history.py:148; port_viewer.py:207)
      CacheInvalidate           <-> on_deactivate()/clear_history()/delete()/kill() bumps _generation
      CacheFinishFetch          <-> Re-check gen under _lock before publish/return
      WsWorkerEnter             <-> Non-GUI worker checks/captures _bridge under _lock (window_switcher.py:187-196)
      WsWorkerEmit              <-> bridge.refresh_requested.emit() (window_switcher.py:197-201)
      WsShutdown                <-> WindowSwitcherProvider.shutdown() clears _bridge (window_switcher.py:139-157)
      HistMutate                <-> LaunchHistory.record()/remove()/save() snapshot capture (apps.py:46-68,120-123)
      HistFlushPending          <-> LaunchHistory._write_atomic() os.replace() (apps.py:95-111)
      DescStart                 <-> AppsProvider.start_description_resolution() (apps.py:351-370)
      DescFinish                <-> DescriptionResolverWorker finished / _retire_desc_worker() (apps.py:279-284)
      AppsShutdown              <-> AppsProvider.shutdown() timeout & pin retention (apps.py:316-338)

    External Boundary Assumptions:
      - Subprocess termination uses Popen.kill(); wsl.exe --set-default/--unregister mutate
        persistent WSL registry state and must survive popup deactivation.
      - Clipboard History WinRT calls execute on a daemon MTA thread; netstat runs as a
        bounded-timeout subprocess. Both are serialized on publish via provider _lock.
      - os.replace() is atomic on NTFS for same-directory temp files created via
        NamedTemporaryFile(dir=parent, delete=False).
      - QThread destruction while running terminates the process with 0xC0000409 unless
        pinned in _active_desc_workers until finished emits.
      - Regression tests: tests/fv/test_ql_providers_sys_fv.py:33-366.
*)
EXTENDS Naturals, FiniteSets

CONSTANTS
    SeparateCmdProcs,        \* QLSYS-001: TRUE when cmd procs tracked outside _load_procs
    CheckGenOnReturn,        \* QLSYS-002/004: TRUE when stale gen returns cancelled/empty
    GuardBridgeUnderLock,    \* QLSYS-003: TRUE when _bridge cleared/captured under _lock
    SerializeHistoryWrite,   \* QLSYS-005: TRUE when _write_atomic executes under _lock
    GuardPinActiveDescWorker,\* QLSYS-006: TRUE when DescriptionResolverWorker pinned until finished
    GuardDisconnectProviderOnShutdown \* QLSYS-007: TRUE when AppsProvider.shutdown disconnects AppDescriptions.changed

VARIABLES
    \* --- WslProvider ---
    wslShutdown,
    wslLoadState,           \* "Idle" | "Probe" | "Cmd"
    wslLoadProcs,           \* SUBSET {"probe", "cmd"}
    wslCmdProcs,            \* SUBSET {"cmd"}
    wslCmdState,            \* "Idle" | "Running" | "KilledByDeactivate" | "Completed" | "KilledByShutdown"

    \* --- FencedCache (clipboard_history.py & port_viewer.py) ---
    cacheGen,               \* 0..2
    cacheLoadState,         \* "Idle" | "Fetching"
    cacheLoadGen,           \* 0..2
    cacheResultStatus,      \* "None" | "Fresh" | "Cancelled" | "StaleReturned"

    \* --- WindowSwitcherProvider bridge ---
    wsBridge,               \* "Alive" | "None"
    wsShutdown,
    wsWorkerPc,             \* "Idle" | "Checked" | "Captured"
    wsWorkerOutcome,        \* "None" | "Emitted" | "BridgeNoneFault"

    \* --- LaunchHistory (apps.py) ---
    histMemVer,             \* 0..2
    histDiskVer,            \* 0..2
    histDiskMaxVer,         \* 0..2: monotonic high-water mark of versions written to disk
    histPending,            \* SUBSET (0..2): queued snapshot writes

    \* --- AppDescriptions / AppsProvider / DescriptionResolverWorker (apps.py) ---
    appsShutdown,
    provOldShutdown,
    provOldListener,
    descState,              \* "Idle" | "Running"
    descPinned,             \* TRUE while referenced by _active_desc_workers
    descDestroyedRunningFault \* Safety latch: QThread destroyed while running (0xC0000409)

vars == <<
    wslShutdown, wslLoadState, wslLoadProcs, wslCmdProcs, wslCmdState,
    cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
    wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
    histMemVer, histDiskVer, histDiskMaxVer, histPending,
    appsShutdown, provOldShutdown, provOldListener, descState, descPinned, descDestroyedRunningFault
>>

Init ==
    /\ wslShutdown = FALSE
    /\ wslLoadState = "Idle"
    /\ wslLoadProcs = {}
    /\ wslCmdProcs = {}
    /\ wslCmdState = "Idle"
    /\ cacheGen = 0
    /\ cacheLoadState = "Idle"
    /\ cacheLoadGen = 0
    /\ cacheResultStatus = "None"
    /\ wsBridge = "Alive"
    /\ wsShutdown = FALSE
    /\ wsWorkerPc = "Idle"
    /\ wsWorkerOutcome = "None"
    /\ histMemVer = 0
    /\ histDiskVer = 0
    /\ histDiskMaxVer = 0
    /\ histPending = {}
    /\ appsShutdown = FALSE
    /\ provOldShutdown = FALSE
    /\ provOldListener = "Connected"
    /\ descState = "Idle"
    /\ descPinned = FALSE
    /\ descDestroyedRunningFault = FALSE

TypeOK ==
    /\ wslShutdown \in BOOLEAN
    /\ wslLoadState \in {"Idle", "Probe", "Cmd"}
    /\ wslLoadProcs \in SUBSET {"probe", "cmd"}
    /\ wslCmdProcs \in SUBSET {"cmd"}
    /\ wslCmdState \in {"Idle", "Running", "KilledByDeactivate", "Completed", "KilledByShutdown"}
    /\ cacheGen \in 0..2
    /\ cacheLoadState \in {"Idle", "Fetching"}
    /\ cacheLoadGen \in 0..2
    /\ cacheResultStatus \in {"None", "Fresh", "Cancelled", "StaleReturned"}
    /\ wsBridge \in {"Alive", "None"}
    /\ wsShutdown \in BOOLEAN
    /\ wsWorkerPc \in {"Idle", "Checked", "Captured"}
    /\ wsWorkerOutcome \in {"None", "Emitted", "BridgeNoneFault"}
    /\ histMemVer \in 0..2
    /\ histDiskVer \in 0..2
    /\ histDiskMaxVer \in 0..2
    /\ histPending \in SUBSET (0..2)
    /\ appsShutdown \in BOOLEAN
    /\ provOldShutdown \in BOOLEAN
    /\ provOldListener \in {"Connected", "Disconnected"}
    /\ descState \in {"Idle", "Running"}
    /\ descPinned \in BOOLEAN
    /\ descDestroyedRunningFault \in BOOLEAN

\* ---------------------------------------------------------------------------
\* 1. WslProvider Actions (wsl.py)
\* ---------------------------------------------------------------------------

WslStartProbe ==
    /\ ~wslShutdown
    /\ wslLoadState = "Idle"
    /\ wslLoadState' = "Probe"
    /\ wslLoadProcs' = {"probe"}
    /\ UNCHANGED <<wslShutdown, wslCmdProcs, wslCmdState,
                   cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   appsShutdown, provOldShutdown, provOldListener, descState, descPinned, descDestroyedRunningFault>>

WslStartCmd ==
    /\ ~wslShutdown
    /\ wslLoadState = "Idle"
    /\ wslLoadState' = "Cmd"
    /\ wslCmdState' = "Running"
    /\ IF SeparateCmdProcs
       THEN /\ wslCmdProcs' = {"cmd"}
            /\ wslLoadProcs' = {}
       ELSE /\ wslLoadProcs' = {"cmd"}
            /\ wslCmdProcs' = {}
    /\ UNCHANGED <<wslShutdown,
                   cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   appsShutdown, provOldShutdown, provOldListener, descState, descPinned, descDestroyedRunningFault>>

WslDeactivateOrReload ==
    /\ ~wslShutdown
    /\ wslLoadState \in {"Probe", "Cmd"}
    /\ IF "cmd" \in wslLoadProcs
       THEN wslCmdState' = "KilledByDeactivate"
       ELSE UNCHANGED wslCmdState
    /\ wslLoadProcs' = {}
    /\ IF wslLoadState = "Probe"
       THEN wslLoadState' = "Idle"
       ELSE UNCHANGED wslLoadState
    /\ UNCHANGED <<wslShutdown, wslCmdProcs,
                   cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   appsShutdown, provOldShutdown, provOldListener, descState, descPinned, descDestroyedRunningFault>>

WslFinishWork ==
    /\ ~wslShutdown
    /\ wslLoadState \in {"Probe", "Cmd"}
    /\ IF wslLoadState = "Cmd"
       THEN wslCmdState' = "Completed"
       ELSE UNCHANGED wslCmdState
    /\ wslLoadState' = "Idle"
    /\ wslLoadProcs' = {}
    /\ wslCmdProcs' = {}
    /\ UNCHANGED <<wslShutdown,
                   cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   appsShutdown, provOldShutdown, provOldListener, descState, descPinned, descDestroyedRunningFault>>

WslShutdown ==
    /\ ~wslShutdown
    /\ wslShutdown' = TRUE
    /\ IF wslCmdState = "Running"
       THEN wslCmdState' = "KilledByShutdown"
       ELSE UNCHANGED wslCmdState
    /\ wslLoadState' = "Idle"
    /\ wslLoadProcs' = {}
    /\ wslCmdProcs' = {}
    /\ UNCHANGED <<cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   appsShutdown, provOldShutdown, provOldListener, descState, descPinned, descDestroyedRunningFault>>

\* ---------------------------------------------------------------------------
\* 2. Generation-Fenced Cache Actions (clipboard_history.py, port_viewer.py)
\* ---------------------------------------------------------------------------

CacheStartFetch ==
    /\ cacheLoadState = "Idle"
    /\ ~wslShutdown
    /\ cacheLoadState' = "Fetching"
    /\ cacheLoadGen' = cacheGen
    /\ UNCHANGED <<wslShutdown, wslLoadState, wslLoadProcs, wslCmdProcs, wslCmdState,
                   cacheGen, cacheResultStatus,
                   wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   appsShutdown, provOldShutdown, provOldListener, descState, descPinned, descDestroyedRunningFault>>

CacheInvalidate ==
    /\ cacheLoadState = "Fetching"
    /\ cacheGen < 2
    /\ cacheGen' = cacheGen + 1
    /\ UNCHANGED <<wslShutdown, wslLoadState, wslLoadProcs, wslCmdProcs, wslCmdState,
                   cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   appsShutdown, provOldShutdown, provOldListener, descState, descPinned, descDestroyedRunningFault>>

CacheFinishFetch ==
    /\ cacheLoadState = "Fetching"
    /\ cacheLoadState' = "Idle"
    /\ IF cacheLoadGen /= cacheGen
       THEN cacheResultStatus' = IF CheckGenOnReturn THEN "Cancelled" ELSE "StaleReturned"
       ELSE cacheResultStatus' = "Fresh"
    /\ UNCHANGED <<wslShutdown, wslLoadState, wslLoadProcs, wslCmdProcs, wslCmdState,
                   cacheGen, cacheLoadGen,
                   wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   appsShutdown, provOldShutdown, provOldListener, descState, descPinned, descDestroyedRunningFault>>

\* ---------------------------------------------------------------------------
\* 3. WindowSwitcherProvider Bridge Actions (window_switcher.py)
\* ---------------------------------------------------------------------------

WsWorkerEnter ==
    /\ wsWorkerPc = "Idle"
    /\ wsBridge = "Alive"
    /\ ~wsShutdown
    /\ wsWorkerPc' = IF GuardBridgeUnderLock THEN "Captured" ELSE "Checked"
    /\ UNCHANGED <<wslShutdown, wslLoadState, wslLoadProcs, wslCmdProcs, wslCmdState,
                   cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsBridge, wsShutdown, wsWorkerOutcome,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   appsShutdown, provOldShutdown, provOldListener, descState, descPinned, descDestroyedRunningFault>>

WsWorkerEmit ==
    /\ wsWorkerPc \in {"Checked", "Captured"}
    /\ wsWorkerPc' = "Idle"
    /\ IF wsWorkerPc = "Checked" /\ wsBridge = "None"
       THEN wsWorkerOutcome' = "BridgeNoneFault"
       ELSE wsWorkerOutcome' = "Emitted"
    /\ UNCHANGED <<wslShutdown, wslLoadState, wslLoadProcs, wslCmdProcs, wslCmdState,
                   cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsBridge, wsShutdown,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   appsShutdown, provOldShutdown, provOldListener, descState, descPinned, descDestroyedRunningFault>>

WsShutdown ==
    /\ ~wsShutdown
    /\ wsShutdown' = TRUE
    /\ wsBridge' = "None"
    /\ UNCHANGED <<wslShutdown, wslLoadState, wslLoadProcs, wslCmdProcs, wslCmdState,
                   cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsWorkerPc, wsWorkerOutcome,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   appsShutdown, provOldShutdown, provOldListener, descState, descPinned, descDestroyedRunningFault>>

\* ---------------------------------------------------------------------------
\* 4. LaunchHistory Atomic Write Actions (apps.py)
\* ---------------------------------------------------------------------------

HistMutate ==
    /\ ~wslShutdown
    /\ histMemVer < 2
    /\ (SerializeHistoryWrite => histPending = {})
    /\ LET nextVer == histMemVer + 1
       IN /\ histMemVer' = nextVer
          /\ histPending' = histPending \cup {nextVer}
    /\ UNCHANGED <<wslShutdown, wslLoadState, wslLoadProcs, wslCmdProcs, wslCmdState,
                   cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
                   histDiskVer, histDiskMaxVer,
                   appsShutdown, provOldShutdown, provOldListener, descState, descPinned, descDestroyedRunningFault>>

HistFlushPending ==
    /\ histPending /= {}
    /\ \E v \in histPending :
        /\ histPending' = histPending \ {v}
        /\ histDiskVer' = v
        /\ histDiskMaxVer' = IF v > histDiskMaxVer THEN v ELSE histDiskMaxVer
    /\ UNCHANGED <<wslShutdown, wslLoadState, wslLoadProcs, wslCmdProcs, wslCmdState,
                   cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
                   histMemVer,
                   appsShutdown, provOldShutdown, provOldListener, descState, descPinned, descDestroyedRunningFault>>

\* ---------------------------------------------------------------------------
\* 5. AppsProvider DescriptionResolverWorker Actions (apps.py)
\* ---------------------------------------------------------------------------

DescStart ==
    /\ ~appsShutdown
    /\ descState = "Idle"
    /\ descState' = "Running"
    /\ descPinned' = GuardPinActiveDescWorker
    /\ UNCHANGED <<wslShutdown, wslLoadState, wslLoadProcs, wslCmdProcs, wslCmdState,
                   cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   appsShutdown, provOldShutdown, provOldListener, descDestroyedRunningFault>>

ProvReloadShutdown ==
    /\ ~provOldShutdown
    /\ provOldShutdown' = TRUE
    /\ provOldListener' = IF GuardDisconnectProviderOnShutdown THEN "Disconnected" ELSE provOldListener
    /\ UNCHANGED <<wslShutdown, wslLoadState, wslLoadProcs, wslCmdProcs, wslCmdState,
                   cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   appsShutdown, descState, descPinned, descDestroyedRunningFault>>

DescFinish ==
    /\ descState = "Running"
    /\ descState' = "Idle"
    /\ descPinned' = FALSE
    /\ descDestroyedRunningFault' = (descDestroyedRunningFault \/ (appsShutdown /\ ~descPinned))
    /\ UNCHANGED <<wslShutdown, wslLoadState, wslLoadProcs, wslCmdProcs, wslCmdState,
                   cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   appsShutdown, provOldShutdown, provOldListener>>

AppsShutdown ==
    /\ ~appsShutdown
    /\ appsShutdown' = TRUE
    /\ IF descState = "Running"
       THEN /\ descPinned' = GuardPinActiveDescWorker
            /\ descDestroyedRunningFault' = (descDestroyedRunningFault \/ ~GuardPinActiveDescWorker)
       ELSE /\ UNCHANGED <<descPinned, descDestroyedRunningFault>>
    /\ UNCHANGED <<wslShutdown, wslLoadState, wslLoadProcs, wslCmdProcs, wslCmdState,
                   cacheGen, cacheLoadState, cacheLoadGen, cacheResultStatus,
                   wsBridge, wsShutdown, wsWorkerPc, wsWorkerOutcome,
                   histMemVer, histDiskVer, histDiskMaxVer, histPending,
                   provOldShutdown, provOldListener, descState>>

\* ---------------------------------------------------------------------------
\* Cyclic Reset (honest deadlock check once providers shut down & drained)
\* ---------------------------------------------------------------------------

ResetCycle ==
    /\ wslShutdown
    /\ wsShutdown
    /\ appsShutdown
    /\ provOldShutdown
    /\ descState = "Idle"
    /\ ~descPinned
    /\ cacheLoadState = "Idle"
    /\ wsWorkerPc = "Idle"
    /\ histPending = {}
    /\ wslShutdown' = FALSE
    /\ wslLoadState' = "Idle"
    /\ wslLoadProcs' = {}
    /\ wslCmdProcs' = {}
    /\ wslCmdState' = "Idle"
    /\ cacheGen' = 0
    /\ cacheLoadState' = "Idle"
    /\ cacheLoadGen' = 0
    /\ cacheResultStatus' = "None"
    /\ wsBridge' = "Alive"
    /\ wsShutdown' = FALSE
    /\ wsWorkerPc' = "Idle"
    /\ wsWorkerOutcome' = "None"
    /\ histMemVer' = 0
    /\ histDiskVer' = 0
    /\ histDiskMaxVer' = 0
    /\ histPending' = {}
    /\ appsShutdown' = FALSE
    /\ provOldShutdown' = FALSE
    /\ provOldListener' = "Connected"
    /\ descState' = "Idle"
    /\ descPinned' = FALSE
    /\ descDestroyedRunningFault' = FALSE

Next ==
    \/ WslStartProbe
    \/ WslStartCmd
    \/ WslDeactivateOrReload
    \/ WslFinishWork
    \/ WslShutdown
    \/ CacheStartFetch
    \/ CacheInvalidate
    \/ CacheFinishFetch
    \/ WsWorkerEnter
    \/ WsWorkerEmit
    \/ WsShutdown
    \/ HistMutate
    \/ HistFlushPending
    \/ DescStart
    \/ ProvReloadShutdown
    \/ DescFinish
    \/ AppsShutdown
    \/ ResetCycle

Spec ==
    Init
    /\ [][Next]_vars
    /\ WF_vars(WslShutdown)
    /\ WF_vars(WsShutdown)
    /\ WF_vars(ProvReloadShutdown)
    /\ WF_vars(AppsShutdown)
    /\ WF_vars(DescFinish)
    /\ WF_vars(CacheFinishFetch)
    /\ WF_vars(WsWorkerEmit)
    /\ WF_vars(HistFlushPending)

\* ---------------------------------------------------------------------------
\* Safety Invariants
\* ---------------------------------------------------------------------------

NoCmdKilledByDeactivateInv == wslCmdState /= "KilledByDeactivate"
NoStaleCacheReturnInv == cacheResultStatus /= "StaleReturned"
NoBridgeCrashInv == wsWorkerOutcome /= "BridgeNoneFault"
NoHistoryClobberInv == histDiskVer >= histDiskMaxVer
DiskMatchesWhenIdleInv == (histPending = {}) => (histDiskVer = histMemVer)
ShutdownDrainedInv == wslShutdown => (wslLoadState = "Idle" /\ wslLoadProcs = {} /\ wslCmdProcs = {})
NoDescDestroyedRunningInv == ~descDestroyedRunningFault
AppsShutdownDrainedInv == (appsShutdown /\ descState = "Idle") => ~descPinned
NoLeakedProviderListenerInv == provOldShutdown => provOldListener = "Disconnected"

\* ---------------------------------------------------------------------------
\* Temporal Liveness
\* ---------------------------------------------------------------------------

EventualCleanShutdown ==
    <>(wslShutdown /\ wsShutdown /\ appsShutdown /\ provOldShutdown /\ descState = "Idle" /\ ~descPinned
       /\ cacheLoadState = "Idle" /\ wsWorkerPc = "Idle"
       /\ histPending = {} /\ wslLoadProcs = {} /\ wslCmdProcs = {})

=============================================================================
