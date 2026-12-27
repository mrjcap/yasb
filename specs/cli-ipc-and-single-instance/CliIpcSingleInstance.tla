------------------------ MODULE CliIpcSingleInstance ------------------------
(*
  Formal specification for YASB CLI IPC named-pipe server/client and
  single-instance / shutdown coordination.

  REFINEMENT MAPPING
  Variables -> Source / State:
    - lockOwner        -> CliPipeHandler._handle_lock / LogPipeServer._handle_lock
                          (src/core/cli/server.py:242,389)
    - pipe             -> Win32 named pipe kernel object created via CreateNamedPipe
                          with FILE_FLAG_OVERLAPPED (src/core/cli/server.py:293,440)
                          and torn down via DisconnectNamedPipe + CloseHandle
                          (src/core/cli/server.py:282-284,429-431)
    - srv[g]           -> server_thread generation state for CLIPipeServer / LogPipeServer
                          (src/core/cli/server.py:246-260,390-405); g in {1, 2} models
                          an overlapping start() attempt while gen 1 is live
    - handleFieldEpoch -> self.log_pipe_handle / self._pipe_handle epoch
                          (src/core/cli/server.py:245,392; cleared under _handle_lock at 280,427)
    - stopPc/stopReq   -> stop_cli_pipe_server() / stop() setting stop_event & _stop_win32_event
                          (src/core/cli/server.py:261-276,407-425)
    - stopSnapshotEpoch -> handle snapshot read before CancelIoEx (src/core/cli/server.py:272,418)
    - logAttached      -> PipeLogHandler attached to root_logger (src/core/cli/server.py:332,359)
    - logHandlerClosed -> PipeLogHandler._closed (src/core/cli/server.py:199,224-230)
    - logEmitPc/Epoch  -> PipeLogHandler.emit() in-flight write (src/core/cli/server.py:201-222)
    - serverIoMode     -> _read_overlapped/_write_overlapped mode on FILE_FLAG_OVERLAPPED handle
                          (src/core/cli/server.py:113-186)
    - logIoMode        -> PipeLogHandler.emit() _write_overlapped vs WriteFile mode
                          (src/core/cli/server.py:209-218)
    - cancelTargetState -> kernel pipe state observed by CancelIoEx(handle, NULL)
                          (src/core/cli/server.py:273-274,419-420)
    - cmdContext       -> stop_event.is_set() observed when cli_command() is invoked
                          (src/core/cli/server.py:482-490)
    - clientPc/Handle  -> CLI log client CreateFile/CloseHandle finally block
                          (src/cli.py:362-400); command client finally (src/cli.py:187-226)
    - malformedSeen    -> decode_messages() / non-UTF-8 command handling
                          (src/core/cli/pipe.py:22-46; src/core/cli/server.py:345-349,470-474)
    - single instance  -> main.py:17-24; single_instance_lock() (src/core/app/single_instance.py:47-94);
                          controller start/stop_cli_server() (src/core/app/controller.py:180-194)
  Actions -> Source:
    - ServerStartPrimary / ServerRestartAttempt -> start() / start_cli_pipe_server()
      (src/core/cli/server.py:249-259,395-405)
    - ServerCreatePipe / ServerAcceptClient     -> CreateNamedPipe + _connect_named_pipe_interruptible
      (src/core/cli/server.py:88-110,293-318,440-462)
    - ServerBeginIO / ServerStopInIO            -> _read_overlapped / _write_overlapped / _wait_overlapped
      (src/core/cli/server.py:52-85,113-186)
    - ServerHandleMalformed                     -> decode_messages() / UnicodeDecodeError handler
      (src/core/cli/pipe.py:22-46; src/core/cli/server.py:345-349,470-474)
    - ServerDispatchCmd / ServerFinishDispatch  -> _handle_client_connection() cli_command()
      (src/core/cli/server.py:465-496)
    - ServerDetachLog / ServerCloseLogHandler   -> root_logger.removeHandler + SetEvent(conn_close_event) + handler.close()
      (src/core/cli/server.py:359-364)
    - ServerCloseHandle / ServerReleaseHandleLock -> _close_pipe_handle() under _handle_lock
      (src/core/cli/server.py:277-286,426-431)
    - LogEmitStart / LogEmitFinish              -> PipeLogHandler.emit() (src/core/cli/server.py:201-222)
    - StopSignal / StopReadHandle / StopCancelIo / StopJoin -> stop() / stop_cli_pipe_server()
      (src/core/cli/server.py:261-276,407-425)
    - ClientConnect / ClientStream / ClientDisconnect -> CLIHandler log loop (src/cli.py:362-400)
  Boundary Assumptions:
    - Win32 kernel objects (named pipe handle, manual-reset events) are created/closed atomically per call.
    - I/O timeouts (_LOG_WRITE_TIMEOUT_MS=1000, thread join timeout=1.0) are abstracted to fairness (WF).
    - Message buffering, OS scheduling, and Windows handle value reuse are abstracted via monotonic pipe.epoch.
    - External process restart coordination is covered in tests/app/test_did_shutdown_cli_fixes.py.
  Regression Tests:
    - tests/app/test_did_shutdown_cli_fixes.py (DID-01, DID-02, DID-05)
*)
EXTENDS Naturals, Locks, AsyncAwait

CONSTANTS
    MaxEpoch,
    UseOverlappedIo,
    GuardHandleLock,
    OrderedLogTeardown,
    GuardSingleGeneration,
    SafeDecodeAndCleanup,
    CloseClientHandle,
    RecheckStopBeforeCmd

ASSUME MaxEpoch \in Nat /\ MaxEpoch >= 2

Gens == {1, 2}
LockNames == {"handle_lock"}
LockActors == {"srv1", "srv2", "stopper"}
None == "none"

SrvPcs == {
    "Idle",
    "Running",
    "Connected",
    "HandlingIO",
    "Dispatching",
    "DetachingLog",
    "DrainingLog",
    "ClosingHandle",
    "ClosingRelease",
    "Crashed",
    "Exited"
}

StopPcs == {"Idle", "Signaled", "ReadHandle", "Cancelled", "Done"}
LogEmitPcs == {"Idle", "InFlight"}
ClientPcs == {"Idle", "Connected", "Streaming", "Disconnected"}
PipeStates == {"None", "Created", "Connected", "Closed"}
IoModes == {"None", "Overlapped", "Sync"}
CancelTargets == {"None", "Live", "Closed"}
CmdContexts == {"None", "Running", "Stopped"}

VARIABLES
    lockOwner,
    pipe,
    srv,
    handleFieldEpoch,
    stopPc,
    stopReq,
    stopSnapshotEpoch,
    logAttached,
    logHandlerClosed,
    logEmitPc,
    logEmitEpoch,
    clientPc,
    clientHandleOpen,
    malformedSeen,
    restarted,
    cmdDone,
    serverIoMode,
    logIoMode,
    cancelTargetState,
    cmdContext

vars == <<
    lockOwner, pipe, srv, handleFieldEpoch,
    stopPc, stopReq, stopSnapshotEpoch,
    logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
    clientPc, clientHandleOpen,
    malformedSeen, restarted, cmdDone,
    serverIoMode, logIoMode, cancelTargetState, cmdContext
>>

ActorOf(g) == IF g = 1 THEN "srv1" ELSE "srv2"

LiveGen(g) ==
    srv[g].pc \notin {"Idle", "Exited", "Crashed"}

Init ==
    /\ lockOwner = MutexInit(LockNames, None)
    /\ pipe = [state |-> "None", epoch |-> 0]
    /\ srv = [g \in Gens |-> [pc |-> "Idle", stopSet |-> FALSE]]
    /\ handleFieldEpoch = 0
    /\ stopPc = "Idle"
    /\ stopReq = FALSE
    /\ stopSnapshotEpoch = 0
    /\ logAttached = FALSE
    /\ logHandlerClosed = FALSE
    /\ logEmitPc = "Idle"
    /\ logEmitEpoch = 0
    /\ clientPc = "Idle"
    /\ clientHandleOpen = FALSE
    /\ malformedSeen = FALSE
    /\ restarted = FALSE
    /\ cmdDone = FALSE
    /\ serverIoMode = "None"
    /\ logIoMode = "None"
    /\ cancelTargetState = "None"
    /\ cmdContext = "None"

(* 1. Initial start of server generation 1 *)
ServerStartPrimary ==
    /\ srv[1].pc = "Idle"
    /\ srv' = [srv EXCEPT ![1] = [pc |-> "Running", stopSet |-> FALSE]]
    /\ UNCHANGED <<
        lockOwner, pipe, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientPc, clientHandleOpen, malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 2. Duplicate/overlapping start() while generation 1 is still alive/stopping *)
ServerRestartAttempt ==
    /\ ~restarted
    /\ LiveGen(1)
    /\ srv[2].pc = "Idle"
    /\ restarted' = TRUE
    /\ IF GuardSingleGeneration
       THEN UNCHANGED srv
       ELSE srv' = [srv EXCEPT
                ![1].stopSet = FALSE,
                ![2] = [pc |-> "Running", stopSet |-> FALSE]]
    /\ UNCHANGED <<
        lockOwner, pipe, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientPc, clientHandleOpen, malformedSeen, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 3. CreateNamedPipe(FILE_FLAG_OVERLAPPED) *)
ServerCreatePipe(g) ==
    /\ srv[g].pc = "Running"
    /\ ~srv[g].stopSet
    /\ pipe.state \in {"None", "Closed"}
    /\ pipe.epoch < MaxEpoch
    /\ MutexCanAcquire(lockOwner, "handle_lock", None)
    /\ LET nextEpoch == pipe.epoch + 1 IN
       /\ pipe' = [state |-> "Created", epoch |-> nextEpoch]
       /\ handleFieldEpoch' = nextEpoch
    /\ UNCHANGED <<
        lockOwner, srv, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientPc, clientHandleOpen, malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 4. _connect_named_pipe_interruptible succeeds *)
ServerAcceptClient(g) ==
    /\ srv[g].pc = "Running"
    /\ pipe.state = "Created"
    /\ ~srv[g].stopSet
    /\ pipe' = [pipe EXCEPT !.state = "Connected"]
    /\ srv' = [srv EXCEPT ![g].pc = "Connected"]
    /\ logAttached' = TRUE
    /\ logHandlerClosed' = FALSE
    /\ UNCHANGED <<
        lockOwner, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logEmitPc, logEmitEpoch, clientPc, clientHandleOpen,
        malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 5. Begin ReadFile/WriteFile on the FILE_FLAG_OVERLAPPED pipe handle *)
ServerBeginIO(g) ==
    /\ srv[g].pc = "Connected"
    /\ IF RecheckStopBeforeCmd /\ srv[g].stopSet
       THEN /\ srv' = [srv EXCEPT ![g].pc = "DetachingLog"]
            /\ serverIoMode' = "None"
       ELSE /\ srv' = [srv EXCEPT ![g].pc = "HandlingIO"]
            /\ serverIoMode' = IF UseOverlappedIo THEN "Overlapped" ELSE "Sync"
    /\ UNCHANGED <<
        lockOwner, pipe, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientPc, clientHandleOpen, malformedSeen, restarted, cmdDone,
        logIoMode, cancelTargetState, cmdContext
       >>

(* 6. Client sends malformed non-UTF8 / non-dict JSON payload *)
ServerHandleMalformed(g) ==
    /\ srv[g].pc = "HandlingIO"
    /\ ~malformedSeen
    /\ malformedSeen' = TRUE
    /\ serverIoMode' = "None"
    /\ IF SafeDecodeAndCleanup
       THEN srv' = [srv EXCEPT ![g].pc = "DetachingLog"]
       ELSE srv' = [srv EXCEPT ![g].pc = "Crashed"]
    /\ UNCHANGED <<
        lockOwner, pipe, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientPc, clientHandleOpen, restarted, cmdDone,
        logIoMode, cancelTargetState, cmdContext
       >>

(* 7. Server decodes command and checks stop_event before cli_command() *)
ServerDispatchCmd(g) ==
    /\ srv[g].pc = "HandlingIO"
    /\ ~cmdDone
    /\ cmdDone' = TRUE
    /\ serverIoMode' = "None"
    /\ IF srv[g].stopSet
       THEN
           IF RecheckStopBeforeCmd
           THEN
               /\ srv' = [srv EXCEPT ![g].pc = "DetachingLog"]
               /\ UNCHANGED cmdContext
           ELSE
               /\ srv' = [srv EXCEPT ![g].pc = "Dispatching"]
               /\ cmdContext' = "Stopped"
       ELSE
           /\ srv' = [srv EXCEPT ![g].pc = "Dispatching"]
           /\ cmdContext' = "Running"
    /\ UNCHANGED <<
        lockOwner, pipe, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientPc, clientHandleOpen, malformedSeen, restarted,
        logIoMode, cancelTargetState
       >>

(* 8. Complete command dispatch *)
ServerFinishDispatch(g) ==
    /\ srv[g].pc = "Dispatching"
    /\ srv' = [srv EXCEPT ![g].pc = "DetachingLog"]
    /\ cmdContext' = "None"
    /\ UNCHANGED <<
        lockOwner, pipe, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientPc, clientHandleOpen, malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState
       >>

(* 8b. stop_win32_event cancels pending _read_overlapped / _write_overlapped in HandlingIO *)
ServerStopInIO(g) ==
    /\ srv[g].pc = "HandlingIO"
    /\ srv[g].stopSet
    /\ srv' = [srv EXCEPT ![g].pc = "DetachingLog"]
    /\ serverIoMode' = "None"
    /\ UNCHANGED <<
        lockOwner, pipe, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientPc, clientHandleOpen, malformedSeen, restarted, cmdDone,
        logIoMode, cancelTargetState, cmdContext
       >>

(* 9. Detach PipeLogHandler from root_logger BEFORE draining/closing (OrderedLogTeardown) *)
ServerDetachLog(g) ==
    /\ srv[g].pc = "DetachingLog"
    /\ IF OrderedLogTeardown
       THEN
           /\ logAttached' = FALSE
           /\ srv' = [srv EXCEPT ![g].pc = "DrainingLog"]
       ELSE
           /\ UNCHANGED logAttached
           /\ srv' = [srv EXCEPT ![g].pc = "ClosingHandle"]
    /\ UNCHANGED <<
        lockOwner, pipe, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logHandlerClosed, logEmitPc, logEmitEpoch, clientPc, clientHandleOpen,
        malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 9b. Signal conn_close_event and close PipeLogHandler after in-flight emit exits *)
ServerCloseLogHandler(g) ==
    /\ srv[g].pc = "DrainingLog"
    /\ logEmitPc /= "InFlight"
    /\ logHandlerClosed' = TRUE
    /\ srv' = [srv EXCEPT ![g].pc = "ClosingHandle"]
    /\ UNCHANGED <<
        lockOwner, pipe, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logEmitPc, logEmitEpoch, clientPc, clientHandleOpen,
        malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 10. Acquire _handle_lock, clear handle field, DisconnectNamedPipe + CloseHandle *)
ServerCloseHandle(g) ==
    /\ srv[g].pc = "ClosingHandle"
    /\ MutexCanAcquire(lockOwner, "handle_lock", None)
    /\ lockOwner' = MutexAcquire(lockOwner, "handle_lock", ActorOf(g))
    /\ handleFieldEpoch' = 0
    /\ pipe' = [pipe EXCEPT !.state = "Closed"]
    /\ srv' = [srv EXCEPT ![g].pc = "ClosingRelease"]
    /\ UNCHANGED <<
        stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientPc, clientHandleOpen, malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 11. Release _handle_lock after CloseHandle; late detach if ~OrderedLogTeardown *)
ServerReleaseHandleLock(g) ==
    /\ srv[g].pc = "ClosingRelease"
    /\ MutexCanRelease(lockOwner, "handle_lock", ActorOf(g))
    /\ lockOwner' = MutexRelease(lockOwner, "handle_lock", None)
    /\ logAttached' = FALSE
    /\ logHandlerClosed' = TRUE
    /\ srv' = [srv EXCEPT ![g].pc = IF srv[g].stopSet THEN "Exited" ELSE "Running"]
    /\ UNCHANGED <<
        pipe, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logEmitPc, logEmitEpoch, clientPc, clientHandleOpen,
        malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 12. Stop interrupts _run_server before client connect *)
ServerStopBeforeConnect(g) ==
    /\ srv[g].pc = "Running"
    /\ srv[g].stopSet
    /\ IF pipe.state = "Created"
       THEN srv' = [srv EXCEPT ![g].pc = "DetachingLog"]
       ELSE srv' = [srv EXCEPT ![g].pc = "Exited"]
    /\ UNCHANGED <<
        lockOwner, pipe, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientPc, clientHandleOpen, malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 13. PipeLogHandler.emit() begins writing a log record from another thread *)
LogEmitStart ==
    /\ logAttached
    /\ ~logHandlerClosed
    /\ logEmitPc = "Idle"
    /\ pipe.epoch > 0
    /\ logEmitPc' = "InFlight"
    /\ logEmitEpoch' = pipe.epoch
    /\ logIoMode' = IF UseOverlappedIo THEN "Overlapped" ELSE "Sync"
    /\ UNCHANGED <<
        lockOwner, pipe, srv, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, clientPc, clientHandleOpen,
        malformedSeen, restarted, cmdDone,
        serverIoMode, cancelTargetState, cmdContext
       >>

(* 14. PipeLogHandler.emit() finishes WriteFile *)
LogEmitFinish ==
    /\ logEmitPc = "InFlight"
    /\ logEmitPc' = "Idle"
    /\ logIoMode' = "None"
    /\ UNCHANGED <<
        lockOwner, pipe, srv, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitEpoch, clientPc, clientHandleOpen,
        malformedSeen, restarted, cmdDone,
        serverIoMode, cancelTargetState, cmdContext
       >>

(* 15. stop() sets stop_event and _stop_win32_event *)
StopSignal ==
    /\ stopPc = "Idle"
    /\ LiveGen(1)
    /\ stopReq' = TRUE
    /\ stopPc' = "Signaled"
    /\ srv' = [g \in Gens |->
        IF LiveGen(g) THEN [srv[g] EXCEPT !.stopSet = TRUE] ELSE srv[g]]
    /\ UNCHANGED <<
        lockOwner, pipe, handleFieldEpoch, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientPc, clientHandleOpen, malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 16. stop() reads self._pipe_handle / self.log_pipe_handle *)
StopReadHandle ==
    /\ stopPc = "Signaled"
    /\ stopSnapshotEpoch' = handleFieldEpoch
    /\ stopPc' = "ReadHandle"
    /\ UNCHANGED <<
        lockOwner, pipe, srv, handleFieldEpoch, stopReq,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientPc, clientHandleOpen, malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 17. stop() invokes CancelIoEx(handle, NULL) *)
StopCancelIo ==
    /\ stopPc = "ReadHandle"
    /\ IF GuardHandleLock
       THEN
           /\ MutexCanAcquire(lockOwner, "handle_lock", None)
           /\ cancelTargetState' =
                IF handleFieldEpoch = 0 THEN "None"
                ELSE IF pipe.state = "Closed" THEN "Closed"
                ELSE "Live"
       ELSE
           /\ cancelTargetState' =
                IF stopSnapshotEpoch = 0 THEN "None"
                ELSE IF pipe.state = "Closed" THEN "Closed"
                ELSE "Live"
    /\ stopPc' = "Cancelled"
    /\ UNCHANGED <<
        lockOwner, pipe, srv, handleFieldEpoch, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientPc, clientHandleOpen, malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cmdContext
       >>

(* 18. stop() finishes join once all started generations exit *)
StopJoin ==
    /\ stopPc = "Cancelled"
    /\ \A g \in Gens : srv[g].pc \in {"Idle", "Exited"}
    /\ stopPc' = "Done"
    /\ UNCHANGED <<
        lockOwner, pipe, srv, handleFieldEpoch, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientPc, clientHandleOpen, malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 19. cli.py log client connects via CreateFile *)
ClientConnect ==
    /\ clientPc = "Idle"
    /\ pipe.state = "Created"
    /\ clientPc' = "Connected"
    /\ clientHandleOpen' = TRUE
    /\ UNCHANGED <<
        lockOwner, pipe, srv, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 20. cli.py log client streams PING/DATA/PONG *)
ClientStream ==
    /\ clientPc = "Connected"
    /\ clientPc' = "Streaming"
    /\ UNCHANGED <<
        lockOwner, pipe, srv, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        clientHandleOpen, malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 21. cli.py log client disconnects / receives None / Ctrl-C *)
ClientDisconnect ==
    /\ clientPc \in {"Connected", "Streaming"}
    /\ clientPc' = "Disconnected"
    /\ IF CloseClientHandle
       THEN clientHandleOpen' = FALSE
       ELSE UNCHANGED clientHandleOpen
    /\ UNCHANGED <<
        lockOwner, pipe, srv, handleFieldEpoch, stopPc, stopReq, stopSnapshotEpoch,
        logAttached, logHandlerClosed, logEmitPc, logEmitEpoch,
        malformedSeen, restarted, cmdDone,
        serverIoMode, logIoMode, cancelTargetState, cmdContext
       >>

(* 22. Terminal stutter state to prevent false deadlock reports *)
DoneStutter ==
    /\ stopPc = "Done"
    /\ \A g \in Gens : srv[g].pc \in {"Idle", "Exited"}
    /\ logEmitPc = "Idle"
    /\ clientPc \in {"Idle", "Disconnected"}
    /\ UNCHANGED vars

Next ==
    \/ ServerStartPrimary
    \/ ServerRestartAttempt
    \/ \E g \in Gens : ServerCreatePipe(g)
    \/ \E g \in Gens : ServerAcceptClient(g)
    \/ \E g \in Gens : ServerBeginIO(g)
    \/ \E g \in Gens : ServerHandleMalformed(g)
    \/ \E g \in Gens : ServerDispatchCmd(g)
    \/ \E g \in Gens : ServerFinishDispatch(g)
    \/ \E g \in Gens : ServerStopInIO(g)
    \/ \E g \in Gens : ServerDetachLog(g)
    \/ \E g \in Gens : ServerCloseLogHandler(g)
    \/ \E g \in Gens : ServerCloseHandle(g)
    \/ \E g \in Gens : ServerReleaseHandleLock(g)
    \/ \E g \in Gens : ServerStopBeforeConnect(g)
    \/ LogEmitStart
    \/ LogEmitFinish
    \/ StopSignal
    \/ StopReadHandle
    \/ StopCancelIo
    \/ StopJoin
    \/ ClientConnect
    \/ ClientStream
    \/ ClientDisconnect
    \/ DoneStutter

Fairness ==
    /\ WF_vars(ServerStartPrimary)
    /\ \A g \in Gens : WF_vars(ServerBeginIO(g))
    /\ \A g \in Gens : WF_vars(ServerDispatchCmd(g))
    /\ \A g \in Gens : WF_vars(ServerFinishDispatch(g))
    /\ \A g \in Gens : WF_vars(ServerStopInIO(g))
    /\ \A g \in Gens : WF_vars(ServerDetachLog(g))
    /\ \A g \in Gens : WF_vars(ServerCloseLogHandler(g))
    /\ \A g \in Gens : WF_vars(ServerCloseHandle(g))
    /\ \A g \in Gens : WF_vars(ServerReleaseHandleLock(g))
    /\ \A g \in Gens : WF_vars(ServerStopBeforeConnect(g))
    /\ WF_vars(LogEmitFinish)
    /\ WF_vars(StopSignal)
    /\ WF_vars(StopReadHandle)
    /\ WF_vars(StopCancelIo)
    /\ WF_vars(StopJoin)
    /\ WF_vars(ClientDisconnect)

Spec == Init /\ [][Next]_vars /\ Fairness

TypeOK ==
    /\ MutexTypeOK(lockOwner, LockNames, LockActors, None)
    /\ pipe.state \in PipeStates
    /\ pipe.epoch \in 0..MaxEpoch
    /\ \A g \in Gens : srv[g].pc \in SrvPcs /\ srv[g].stopSet \in BOOLEAN
    /\ handleFieldEpoch \in 0..MaxEpoch
    /\ stopPc \in StopPcs
    /\ stopReq \in BOOLEAN
    /\ stopSnapshotEpoch \in 0..MaxEpoch
    /\ logAttached \in BOOLEAN
    /\ logHandlerClosed \in BOOLEAN
    /\ logEmitPc \in LogEmitPcs
    /\ logEmitEpoch \in 0..MaxEpoch
    /\ clientPc \in ClientPcs
    /\ clientHandleOpen \in BOOLEAN
    /\ malformedSeen \in BOOLEAN
    /\ restarted \in BOOLEAN
    /\ cmdDone \in BOOLEAN
    /\ serverIoMode \in IoModes
    /\ logIoMode \in IoModes
    /\ cancelTargetState \in CancelTargets
    /\ cmdContext \in CmdContexts

NoSyncOverlappedIo == serverIoMode /= "Sync" /\ logIoMode /= "Sync"
NoCancelAfterClose == cancelTargetState /= "Closed"
NoLogWriteAfterClose == ~(logEmitPc = "InFlight" /\ pipe.state = "Closed" /\ logEmitEpoch = pipe.epoch)
SingleActiveGeneration == ~(LiveGen(1) /\ LiveGen(2))
NoServerCrashLeak == \A g \in Gens : srv[g].pc /= "Crashed"
NoClientHandleLeak == (clientPc = "Disconnected") => ~clientHandleOpen
NoCommandAfterStop == cmdContext /= "Stopped"

HandleClosedCleanlyInv ==
    (stopPc = "Done") => (pipe.state \in {"None", "Closed"} /\ ~logAttached /\ handleFieldEpoch = 0)

EventuallyCleanShutdown ==
    <>(stopPc = "Done" /\ pipe.state \in {"None", "Closed"} /\ ~logAttached /\ ~clientHandleOpen)

=============================================================================
