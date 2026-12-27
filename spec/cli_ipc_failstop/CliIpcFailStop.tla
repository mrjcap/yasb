------------------------ MODULE CliIpcFailStop ------------------------
(*
  Formal specification for YASB CLI (yasbc) fail-stop exit code semantics,
  Named Pipe server kernel-event handle lifecycle, and single-instance reload
  mutual exclusion.

  REFINEMENT MAPPING
  Variables -> Production Code:
    - serverState      -> CliPipeHandler / LogPipeServer lifecycle ("stopped", "listening", "stopping")
                          src/core/cli/server.py:240-290, 385-435
    - stopEventHandles -> Open Win32 manual-reset _stop_win32_event handles (0..2)
                          src/core/cli/server.py:244, 391 (CreateEvent / CloseHandle)
    - barActive        -> Number of active YASB bar instances holding BAR_MUTEX_NAME (0..2)
                          src/core/app/single_instance.py:47-94; src/core/app/controller.py:67-130
    - reloadState      -> Reload handshake state ("idle", "spawning", "exiting", "timed_out")
                          src/core/app/controller.py:67-130; single_instance.py:55-82
    - clientCmd        -> Active CLI subcommand ("none", "reload", "bar_ctl", "admin_op", "reset")
                          src/cli.py:310-490
    - clientFault      -> Fault condition encountered by CLI command
                          ("none", "pipe_down", "not_admin", "io_error")
                          src/cli.py:175-183, 210-245, 318-485
    - clientExit       -> Process exit status (2=pending/idle, 0=EXIT_OK, 1=EXIT_ERR)
                          src/cli.py:318-490
    - lastEvent        -> Single-slot observable transition event (no sticky guilt latch)

  Actions -> Production Code:
    - ServerStart             -> CliPipeHandler.start_cli_pipe_server() / LogPipeServer.start()
    - ServerStopBegin         -> stop_cli_pipe_server() setting stop_event & _stop_win32_event
    - ServerStopFinish        -> worker thread joined; close _stop_win32_event handle
    - ClientInvoke(cmd,fault) -> CLIHandler.parse_arguments() dispatching subcommand
    - ClientFinish            -> sys.exit(code) returning exit code to OS
    - ReloadSpawnReplacement  -> reload_application() spawning --restart-wait child
    - ReloadWaiterTimeout     -> single_instance_lock() signaling reload_timeout_event
    - ReloadOldExitOrAbort    -> _finish_reload_exit() checking reload_timeout_event vs exiting
    - ReloadNewAcquire        -> replacement process acquiring BAR_MUTEX_NAME after old exits
    - ResetCycle              -> Clean cyclic reset from quiescent state (no Stutter self-loop)

  Boundary Assumptions (verified empirically by spec/verify.py --e2e and --contract):
    - Real Win32 CreateNamedPipe/CreateFile/ReadFile/WriteFile overlapped I/O is exercised live
      on isolated \\.\pipe\yasb_e2e_* named pipes.
    - Real subprocess exit codes of `python src/cli.py ...` are verified end-to-end.
*)
EXTENDS Naturals, Sequences

CONSTANTS
    EnforceFailStopExitCodes,
    CloseStopWin32Event,
    GuardSingleInstanceReload

EXIT_OK == 0
EXIT_ERR == 1
EXIT_IDLE == 2

ServerStates == {"stopped", "listening", "stopping"}
ReloadStates == {"idle", "spawning", "exiting", "timed_out"}
Commands == {"none", "reload", "bar_ctl", "admin_op", "reset"}
Faults == {"none", "pipe_down", "not_admin", "io_error"}
EventTags == {
    "NONE",
    "SRV_START",
    "SRV_STOP_REQ",
    "SRV_STOPPED",
    "CLI_INVOKE",
    "CLI_EXIT",
    "RELOAD_SPAWN",
    "RELOAD_TIMEOUT",
    "RELOAD_ABORT",
    "RELOAD_OLD_EXIT",
    "RELOAD_NEW_UP"
}

VARIABLES
    serverState,
    stopEventHandles,
    barActive,
    reloadState,
    clientCmd,
    clientFault,
    clientExit,
    lastEvent

vars == <<
    serverState, stopEventHandles, barActive, reloadState,
    clientCmd, clientFault, clientExit, lastEvent
>>

Init ==
    /\ serverState = "stopped"
    /\ stopEventHandles = 0
    /\ barActive = 1
    /\ reloadState = "idle"
    /\ clientCmd = "none"
    /\ clientFault = "none"
    /\ clientExit = EXIT_IDLE
    /\ lastEvent = <<"NONE", "none", EXIT_IDLE>>

ServerStart ==
    /\ serverState = "stopped"
    /\ barActive = 1
    /\ reloadState = "idle"
    /\ clientCmd = "none"
    /\ stopEventHandles < 2
    /\ serverState' = "listening"
    /\ stopEventHandles' = IF stopEventHandles = 0 THEN 1 ELSE stopEventHandles + 1
    /\ lastEvent' = <<"SRV_START", "listening", stopEventHandles'>>
    /\ UNCHANGED <<barActive, reloadState, clientCmd, clientFault, clientExit>>

ServerStopBegin ==
    /\ serverState = "listening"
    /\ clientCmd = "none"
    /\ reloadState = "idle"
    /\ serverState' = "stopping"
    /\ lastEvent' = <<"SRV_STOP_REQ", "stopping", stopEventHandles>>
    /\ UNCHANGED <<stopEventHandles, barActive, reloadState, clientCmd, clientFault, clientExit>>

ServerStopFinish ==
    /\ serverState = "stopping"
    /\ serverState' = "stopped"
    /\ stopEventHandles' = IF CloseStopWin32Event /\ stopEventHandles > 0 THEN stopEventHandles - 1 ELSE stopEventHandles
    /\ lastEvent' = <<"SRV_STOPPED", "stopped", stopEventHandles'>>
    /\ UNCHANGED <<barActive, reloadState, clientCmd, clientFault, clientExit>>

ClientInvoke(cmd, fault) ==
    /\ cmd \in {"reload", "bar_ctl", "admin_op", "reset"}
    /\ fault \in Faults
    /\ clientCmd = "none"
    /\ clientExit = EXIT_IDLE
    /\ reloadState = "idle"
    /\ ((cmd \in {"reload", "bar_ctl"} /\ fault \in {"none", "pipe_down"} /\ (fault = "none" => serverState = "listening"))
        \/ (cmd = "admin_op" /\ fault \in {"none", "not_admin"})
        \/ (cmd = "reset" /\ fault \in {"none", "io_error"}))
    /\ clientCmd' = cmd
    /\ clientFault' = fault
    /\ lastEvent' = <<"CLI_INVOKE", cmd, EXIT_IDLE>>
    /\ UNCHANGED <<serverState, stopEventHandles, barActive, reloadState, clientExit>>

ClientFinish ==
    /\ clientCmd /= "none"
    /\ clientExit = EXIT_IDLE
    /\ IF clientFault = "none" THEN
           /\ clientExit' = EXIT_OK
           /\ lastEvent' = <<"CLI_EXIT", clientCmd, EXIT_OK>>
       ELSE IF EnforceFailStopExitCodes THEN
           (* Uniform guard-abort: every failed CLI command returns non-zero exit code 1 *)
           /\ clientExit' = EXIT_ERR
           /\ lastEvent' = <<"CLI_EXIT", clientCmd, EXIT_ERR>>
       ELSE
           (* Pre-fix src/cli.py: ignores failure and silently exits 0 *)
           /\ clientExit' = EXIT_OK
           /\ lastEvent' = <<"CLI_EXIT", clientCmd, EXIT_OK>>
    /\ UNCHANGED <<serverState, stopEventHandles, barActive, reloadState, clientCmd, clientFault>>

ClientClear ==
    /\ clientCmd /= "none"
    /\ clientExit /= EXIT_IDLE
    /\ clientCmd' = "none"
    /\ clientFault' = "none"
    /\ clientExit' = EXIT_IDLE
    /\ lastEvent' = <<"NONE", "none", EXIT_IDLE>>
    /\ UNCHANGED <<serverState, stopEventHandles, barActive, reloadState>>

ReloadSpawnReplacement ==
    /\ barActive = 1
    /\ reloadState = "idle"
    /\ clientCmd = "none"
    /\ serverState = "listening"
    /\ reloadState' = "spawning"
    /\ lastEvent' = <<"RELOAD_SPAWN", "spawning", barActive>>
    /\ UNCHANGED <<serverState, stopEventHandles, barActive, clientCmd, clientFault, clientExit>>

ReloadWaiterTimeout ==
    /\ reloadState = "spawning"
    /\ reloadState' = "timed_out"
    /\ lastEvent' = <<"RELOAD_TIMEOUT", "timed_out", barActive>>
    /\ UNCHANGED <<serverState, stopEventHandles, barActive, clientCmd, clientFault, clientExit>>

ReloadOldExitOrAbort ==
    /\ reloadState \in {"spawning", "timed_out"}
    /\ IF reloadState = "timed_out" THEN
           /\ reloadState' = "idle"
           /\ lastEvent' = <<"RELOAD_ABORT", "idle", barActive>>
           /\ UNCHANGED <<serverState, stopEventHandles, barActive, clientCmd, clientFault, clientExit>>
       ELSE
           /\ reloadState' = "exiting"
           /\ barActive' = IF GuardSingleInstanceReload THEN 0 ELSE 2
           /\ lastEvent' = <<"RELOAD_OLD_EXIT", "exiting", barActive'>>
           /\ UNCHANGED <<serverState, stopEventHandles, clientCmd, clientFault, clientExit>>

ReloadNewAcquire ==
    /\ reloadState = "exiting"
    /\ reloadState' = "idle"
    /\ barActive' = IF barActive = 0 THEN 1 ELSE barActive
    /\ lastEvent' = <<"RELOAD_NEW_UP", "idle", barActive'>>
    /\ UNCHANGED <<serverState, stopEventHandles, clientCmd, clientFault, clientExit>>

ResetCycle ==
    /\ serverState = "stopped"
    /\ clientCmd = "none"
    /\ clientExit = EXIT_IDLE
    /\ reloadState = "idle"
    /\ lastEvent[1] /= "NONE"
    /\ barActive' = 1
    /\ lastEvent' = <<"NONE", "none", EXIT_IDLE>>
    /\ UNCHANGED <<serverState, stopEventHandles, reloadState, clientCmd, clientFault, clientExit>>

Next ==
    \/ ServerStart
    \/ ServerStopBegin
    \/ ServerStopFinish
    \/ \E cmd \in {"reload", "bar_ctl", "admin_op", "reset"}, fault \in Faults : ClientInvoke(cmd, fault)
    \/ ClientFinish
    \/ ClientClear
    \/ ReloadSpawnReplacement
    \/ ReloadWaiterTimeout
    \/ ReloadOldExitOrAbort
    \/ ReloadNewAcquire
    \/ ResetCycle

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(ServerStopFinish)
    /\ WF_vars(ClientFinish)
    /\ WF_vars(ClientClear)
    /\ WF_vars(ReloadOldExitOrAbort)
    /\ WF_vars(ReloadNewAcquire)
    /\ WF_vars(ResetCycle)

(* ---- Safety Invariants ---- *)

TypeOK ==
    /\ serverState \in ServerStates
    /\ stopEventHandles \in 0..2
    /\ barActive \in 0..2
    /\ reloadState \in ReloadStates
    /\ clientCmd \in Commands
    /\ clientFault \in Faults
    /\ clientExit \in {EXIT_OK, EXIT_ERR, EXIT_IDLE}
    /\ Len(lastEvent) = 3
    /\ lastEvent[1] \in EventTags

(* Fail-stop CLI contract: any fault must exit non-zero (never silent 0) *)
FailStopExitSemantics ==
    (clientCmd /= "none" /\ clientExit /= EXIT_IDLE /\ clientFault /= "none") => (clientExit = EXIT_ERR)

(* Win32 kernel handle discipline: stopped pipe server leaks zero _stop_win32_event handles *)
NoKernelEventLeak ==
    serverState = "stopped" => stopEventHandles = 0

(* Single-instance mutex invariant: never more than one active YASB bar instance *)
SingleActiveBarInstance ==
    barActive <= 1

(* ---- Temporal Liveness ---- *)

EventuallyClientExits ==
    [](clientCmd /= "none" => <>(clientCmd = "none"))

EventuallyReloadSettles ==
    [](reloadState /= "idle" => <>(reloadState = "idle"))

=============================================================================
