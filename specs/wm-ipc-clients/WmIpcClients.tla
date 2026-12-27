---------------------------- MODULE WmIpcClients ----------------------------
(*
  Formal model of YASB's Window Manager IPC clients.

  REFINEMENT MAPPING
  Variables -> Source / State:
    - wsState                -> QWebSocket.state() in GlazewmClient
                                (src/core/services/glazewm/client.py:137-196)
    - wsClosed               -> GlazewmClient._closed (src/core/services/glazewm/client.py:86,138,146,162,175,198)
    - wsSnapshot             -> GlazewmClient.monitors / tiling_direction / binding_mode
                                (src/core/services/glazewm/client.py:78-80,178-181,227-244)
    - wsReconnectArmed       -> GlazewmClient._reconnect_timer active
                                (src/core/services/glazewm/client.py:93-95,147,168,183-184)
    - wsUsers                -> _SharedClient._users (src/core/services/glazewm/connection.py:21-56)
    - wsPendingConnCb        -> queued QWebSocket.connected signal after stateChanged(ConnectedState)
                                (src/core/services/glazewm/client.py:88-91,161-168)
    - wsReacquiredInClosing  -> _SharedClient.acquire() called during ClosingState
                                (src/core/services/glazewm/connection.py:42-49)
    - wsTerminated           -> _SharedClient._close() evicted from _shared and called client.close()
                                (src/core/services/glazewm/connection.py:31-39)
    - kPhase                 -> KomorebiEventListener thread lifecycle phase; "Hung" models INFINITE
                                wait in _connect_pipe() (src/core/services/komorebi/event_listener.py:181-289)
    - kUsers                 -> _WorkspaceFeed._users (src/core/services/komorebi/workspaces.py:34,60-68)
    - kStopping / kClosed    -> _WorkspaceFeed._stopping / _closed (workspaces.py:35-36,88-162)
    - kFeedState             -> _WorkspaceFeed.state (workspaces.py:32,96-109)
    - kSubExited             -> komorebi exited after wait_until_subscribed_to_pipe returned rc=0
                                (src/core/services/komorebi/event_listener.py:249-273)
    - kPaused                -> paused flag in _wait_until_komorebi_online()
                                (src/core/services/komorebi/event_listener.py:224-258)
    - kPipeOpen              -> KomorebiEventListener.pipe handle open
                                (src/core/services/komorebi/event_listener.py:57,80-86)
  Actions -> Source:
    - WsConnect / WsClose / WsFinishClose -> GlazewmClient.connect/close/_on_state_changed
      (src/core/services/glazewm/client.py:137-184)
    - WsHandshakeStateChanged / WsOnConnected -> _on_state_changed / _on_connected
      (src/core/services/glazewm/client.py:161-184)
    - WsReceiveFrame -> _handle_message (src/core/services/glazewm/client.py:197-244)
    - WsAcquireUser / WsReleaseNonLastUser / WsReacquireDuringClosing / WsReleaseAndEvict
      -> _SharedClient.acquire/release/_close (src/core/services/glazewm/connection.py:31-56)
    - KStartListener / KQueryPausedOk / KQueryPausedReturnsAfterStop / KQueryPausedTimeout
      / KResumeToSubscribe / KQuitWhilePaused / KSubscribeOk / KPipeConnected / KPipeConnectTimeout
      / KQueryOk / KQueryFail / KBrokenPipe -> KomorebiEventListener._listen/_wait_until_komorebi_online/_connect_pipe
      (src/core/services/komorebi/event_listener.py:113-291)
    - KAcquireUser / KReleaseNonLastUser / KReceiveState / KRequestClose / KFinishStop
      -> _WorkspaceFeed.acquire/release/_receive/_stop/close (src/core/services/komorebi/workspaces.py:60-163)
  Boundary Assumptions:
    - Qt signals between GlazewmClient and _SharedClient run on the Qt main thread.
    - KomorebiEventListener runs on a dedicated QThread calling blocking subprocesses (komorebic)
      and overlapped named-pipe I/O with KOMOREBI_CONNECT_TIMEOUT_MS=5000.
    - External process crashes/timeouts are modeled via nondeterministic choices (kSubExited, KQueryPausedTimeout, KBrokenPipe).
  Regression Tests:
    - tests/services/test_glazewm.py
    - tests/services/test_komorebi_listener.py
    - tests/services/test_wm_workspaces_bridge_fixes.py
*)
EXTENDS Naturals

CONSTANTS
    GuardOnConnectedClosed,      \* client.py:165-184 (WM-001, existing_f35ba8f2)
    GuardClosingReacquire,       \* client.py:142-148 (WM-002, existing_f35ba8f2)
    GuardPipeConnectTimeout,     \* event_listener.py:183-198 (WM-003, existing_f35ba8f2)
    GuardDropStaleOnStop,        \* client.py:198-243 (WM-004, existing_f35ba8f2)
    GuardPausedQueryRetry,       \* event_listener.py:228-239 (WM-005, new_e01ca820)
    GuardPausedEmitCheckRunning, \* event_listener.py:228-235 (WM-006, new_e01ca820)
    MaxUsers                     \* Bounded shared-pool subscribers per WM client

VARIABLES
    \* --- GlazeWM Client & _SharedClient pool ---
    wsState,                 \* "Unconnected" | "Connecting" | "Connected" | "Closing"
    wsClosed,                \* client._closed
    wsSnapshot,              \* "None" | "Fresh"
    wsReconnectArmed,        \* _reconnect_timer active
    wsUsers,                 \* _SharedClient._users (0..1)
    wsPendingConnCb,         \* QWebSocket connected() callback queued after stateChanged(ConnectedState)
    wsReacquiredInClosing,   \* set when _SharedClient.acquire() runs during ClosingState
    wsSentWhileClosed,       \* violation flag (WM-001)
    wsEmittedConnClosed,     \* violation flag (WM-001)
    wsTerminated,            \* pool evicted & closed

    \* --- Komorebi EventListener & _WorkspaceFeed ---
    kPhase,                  \* "Idle" | "QueryPaused" | "WaitingSub" | "ConnectingPipe" | "Hung" | "QueryingState" | "Streaming" | "Stopping" | "Closed"
    kUsers,                  \* _WorkspaceFeed._users (0..1)
    kStopping,               \* _WorkspaceFeed._stopping / _stop_event
    kClosed,                 \* _WorkspaceFeed._closed
    kFeedState,              \* "None" | "Paused" | "Fresh"
    kSubExited,              \* Komorebi exited right after komorebic subscribe succeeded
    kPaused,                 \* komorebi.exe is running and paused
    kStaleAccepted,          \* violation flag (komorebi _receive)
    kPipeOpen                \* pipe handle currently open on listener thread

wsVars == <<wsState, wsClosed, wsSnapshot, wsReconnectArmed, wsUsers,
            wsPendingConnCb, wsReacquiredInClosing, wsSentWhileClosed,
            wsEmittedConnClosed, wsTerminated>>

kVars == <<kPhase, kUsers, kStopping, kClosed, kFeedState,
           kSubExited, kPaused, kStaleAccepted, kPipeOpen>>

vars == <<wsVars, kVars>>

WsStates  == {"Unconnected", "Connecting", "Connected", "Closing"}
KPhases   == {"Idle", "QueryPaused", "WaitingSub", "ConnectingPipe", "Hung", "QueryingState", "Streaming", "Stopping", "Closed"}
Snapshots == {"None", "Paused", "Fresh"}

Init ==
    /\ wsState = "Unconnected"
    /\ wsClosed = FALSE
    /\ wsSnapshot = "None"
    /\ wsReconnectArmed = FALSE
    /\ wsUsers = 1
    /\ wsPendingConnCb = FALSE
    /\ wsReacquiredInClosing = FALSE
    /\ wsSentWhileClosed = FALSE
    /\ wsEmittedConnClosed = FALSE
    /\ wsTerminated = FALSE
    /\ kPhase = "Idle"
    /\ kUsers = 1
    /\ kStopping = FALSE
    /\ kClosed = FALSE
    /\ kFeedState = "None"
    /\ kSubExited = FALSE
    /\ kPaused = FALSE
    /\ kStaleAccepted = FALSE
    /\ kPipeOpen = FALSE

(* -------------------------------------------------------------------------
   GlazeWM Actions
   ------------------------------------------------------------------------- *)
WsConnect ==
    /\ ~wsTerminated
    /\ wsUsers > 0
    /\ wsState = "Unconnected"
    /\ ~wsPendingConnCb
    /\ wsState' = "Connecting"
    /\ wsClosed' = FALSE
    /\ wsReconnectArmed' = FALSE
    /\ wsReacquiredInClosing' = FALSE
    /\ UNCHANGED <<wsSnapshot, wsUsers, wsPendingConnCb, wsSentWhileClosed,
                   wsEmittedConnClosed, wsTerminated, kVars>>

WsHandshakeStateChanged ==
    /\ ~wsTerminated
    /\ wsState = "Connecting"
    /\ IF wsClosed /\ GuardOnConnectedClosed
       THEN UNCHANGED <<wsState, wsReconnectArmed, wsPendingConnCb, wsEmittedConnClosed>>
       ELSE /\ wsState' = "Connected"
            /\ wsReconnectArmed' = FALSE
            /\ wsPendingConnCb' = TRUE
            /\ wsEmittedConnClosed' = (wsEmittedConnClosed \/ wsClosed)
    /\ UNCHANGED <<wsClosed, wsSnapshot, wsUsers, wsReacquiredInClosing,
                   wsSentWhileClosed, wsTerminated, kVars>>

WsOnConnected ==
    /\ ~wsTerminated
    /\ wsPendingConnCb
    /\ wsPendingConnCb' = FALSE
    /\ IF GuardOnConnectedClosed
       THEN UNCHANGED <<wsState, wsClosed, wsSnapshot, wsReconnectArmed, wsUsers,
                        wsReacquiredInClosing, wsSentWhileClosed, wsEmittedConnClosed,
                        wsTerminated, kVars>>
       ELSE /\ wsSentWhileClosed' = (wsSentWhileClosed \/ wsClosed \/ wsState /= "Connected")
            /\ wsReconnectArmed' = FALSE
            /\ UNCHANGED <<wsState, wsClosed, wsSnapshot, wsUsers,
                           wsReacquiredInClosing, wsEmittedConnClosed,
                           wsTerminated, kVars>>

WsClose ==
    /\ ~wsTerminated
    /\ wsState \in {"Connecting", "Connected"}
    /\ wsClosed' = TRUE
    /\ wsReconnectArmed' = FALSE
    /\ wsSnapshot' = "None"
    /\ wsState' \in {"Closing", "Unconnected"}
    /\ UNCHANGED <<wsUsers, wsPendingConnCb, wsReacquiredInClosing, wsSentWhileClosed,
                   wsEmittedConnClosed, wsTerminated, kVars>>

WsReceiveFrame ==
    /\ ~wsTerminated
    /\ wsState \in {"Connected", "Closing", "Unconnected"}
    /\ IF wsState = "Connected" /\ ~wsClosed
       THEN wsSnapshot' = "Fresh"
       ELSE IF GuardDropStaleOnStop
            THEN UNCHANGED wsSnapshot
            ELSE wsSnapshot' = "Fresh"
    /\ UNCHANGED <<wsState, wsClosed, wsReconnectArmed, wsUsers, wsPendingConnCb,
                   wsReacquiredInClosing, wsSentWhileClosed, wsEmittedConnClosed,
                   wsTerminated, kVars>>

WsReacquireDuringClosing ==
    /\ ~wsTerminated
    /\ wsState = "Closing"
    /\ wsClosed
    /\ wsReacquiredInClosing' = TRUE
    /\ IF GuardClosingReacquire
       THEN wsClosed' = FALSE
       ELSE UNCHANGED wsClosed
    /\ wsUsers' = 1
    /\ UNCHANGED <<wsState, wsSnapshot, wsReconnectArmed, wsPendingConnCb,
                   wsSentWhileClosed, wsEmittedConnClosed,
                   wsTerminated, kVars>>

WsFinishClose ==
    /\ ~wsTerminated
    /\ wsState = "Closing"
    /\ wsState' = "Unconnected"
    /\ wsSnapshot' = "None"
    /\ wsReconnectArmed' = IF ~wsClosed /\ wsUsers > 0 THEN TRUE ELSE FALSE
    /\ UNCHANGED <<wsClosed, wsUsers, wsPendingConnCb, wsReacquiredInClosing,
                   wsSentWhileClosed, wsEmittedConnClosed,
                   wsTerminated, kVars>>

WsAcquireUser ==
    /\ ~wsTerminated
    /\ wsUsers > 0
    /\ wsUsers < MaxUsers
    /\ wsUsers' = wsUsers + 1
    /\ UNCHANGED <<wsState, wsClosed, wsSnapshot, wsReconnectArmed, wsPendingConnCb,
                   wsReacquiredInClosing, wsSentWhileClosed, wsEmittedConnClosed,
                   wsTerminated, kVars>>

WsReleaseNonLastUser ==
    /\ ~wsTerminated
    /\ wsUsers > 1
    /\ wsUsers' = wsUsers - 1
    /\ UNCHANGED <<wsState, wsClosed, wsSnapshot, wsReconnectArmed, wsPendingConnCb,
                   wsReacquiredInClosing, wsSentWhileClosed, wsEmittedConnClosed,
                   wsTerminated, kVars>>

WsReleaseAndEvict ==
    /\ ~wsTerminated
    /\ ~wsPendingConnCb
    /\ wsState = "Unconnected"
    /\ wsUsers = 1
    /\ wsUsers' = 0
    /\ wsClosed' = TRUE
    /\ wsReconnectArmed' = FALSE
    /\ wsReacquiredInClosing' = FALSE
    /\ wsSnapshot' = "None"
    /\ wsTerminated' = TRUE
    /\ UNCHANGED <<wsState, wsPendingConnCb, wsSentWhileClosed,
                   wsEmittedConnClosed, kVars>>

(* -------------------------------------------------------------------------
   Komorebi Actions (including _wait_until_komorebi_online pause loop)
   ------------------------------------------------------------------------- *)
KStartListener ==
    /\ kPhase = "Idle"
    /\ ~kClosed
    /\ kUsers > 0
    /\ kPhase' = "QueryPaused"
    /\ kStopping' = FALSE
    /\ kSubExited' = FALSE
    /\ kPaused' = FALSE
    /\ kPipeOpen' = TRUE
    /\ UNCHANGED <<wsVars, kUsers, kClosed, kFeedState, kStaleAccepted>>

\* query_state() returns is_paused=True while komorebi is paused.
\* stop() may race with the blocking query_state() subprocess (kStopping = TRUE in Stopping).
KQueryPausedOk ==
    /\ kPhase = "QueryPaused"
    /\ ~kStopping
    /\ ~kClosed
    /\ kPaused' = TRUE
    /\ kFeedState' = "Paused"
    /\ UNCHANGED <<wsVars, kPhase, kUsers, kStopping, kClosed, kSubExited,
                   kStaleAccepted, kPipeOpen>>

\* stop() happened while query_state() subprocess was running; returns is_paused=True.
KQueryPausedReturnsAfterStop ==
    /\ kPhase = "Stopping"
    /\ kStopping
    /\ kPaused
    /\ IF GuardPausedEmitCheckRunning
       THEN UNCHANGED kFeedState
       ELSE kFeedState' = "Paused"
    /\ UNCHANGED <<wsVars, kPhase, kUsers, kStopping, kClosed,
                   kSubExited, kPaused, kStaleAccepted, kPipeOpen>>

\* komorebi is paused, query_state() times out returning None.
\* Unpatched: falls through to wait_until_subscribed_to_pipe() -> rc=0 -> hangs in _connect_pipe().
KQueryPausedTimeout ==
    /\ kPhase = "QueryPaused"
    /\ ~kStopping
    /\ ~kClosed
    /\ kPaused
    /\ IF GuardPausedQueryRetry
       THEN \* Patched: stay in QueryPaused and retry instead of calling subscribe.
            UNCHANGED kPhase
       ELSE \* Unpatched: falls through to subscribe -> ignored by paused Komorebi -> rc=0 -> pipe hang.
            kPhase' = "ConnectingPipe"
    /\ UNCHANGED <<wsVars, kUsers, kStopping, kClosed, kFeedState, kSubExited, kPaused,
                   kStaleAccepted, kPipeOpen>>

\* komorebi resumes (or was not paused): proceed to wait_until_subscribed_to_pipe().
KResumeToSubscribe ==
    /\ kPhase = "QueryPaused"
    /\ ~kStopping
    /\ ~kClosed
    /\ kPaused' = FALSE
    /\ kPhase' = "WaitingSub"
    /\ UNCHANGED <<wsVars, kUsers, kStopping, kClosed, kFeedState, kSubExited,
                   kStaleAccepted, kPipeOpen>>

\* komorebi quits while paused -> emit None and remain in QueryPaused (or stop).
KQuitWhilePaused ==
    /\ kPhase = "QueryPaused"
    /\ ~kStopping
    /\ ~kClosed
    /\ kPaused
    /\ kPaused' = FALSE
    /\ kFeedState' = "None"
    /\ UNCHANGED <<wsVars, kPhase, kUsers, kStopping, kClosed, kSubExited,
                   kStaleAccepted, kPipeOpen>>

KSubscribeOk ==
    /\ kPhase = "WaitingSub"
    /\ ~kStopping
    /\ ~kClosed
    /\ kPhase' = "ConnectingPipe"
    /\ kSubExited' \in BOOLEAN
    /\ UNCHANGED <<wsVars, kUsers, kStopping, kClosed, kFeedState, kPaused,
                   kStaleAccepted, kPipeOpen>>

KPipeConnected ==
    /\ kPhase = "ConnectingPipe"
    /\ ~kStopping
    /\ ~kClosed
    /\ ~kSubExited
    /\ ~kPaused
    /\ kPhase' = "QueryingState"
    /\ UNCHANGED <<wsVars, kUsers, kStopping, kClosed, kFeedState, kSubExited, kPaused,
                   kStaleAccepted, kPipeOpen>>

KPipeConnectTimeout ==
    /\ kPhase = "ConnectingPipe"
    /\ kSubExited
    /\ IF GuardPipeConnectTimeout
       THEN /\ kPhase' = "QueryPaused"
            /\ kFeedState' = "None"
            /\ kSubExited' = FALSE
       ELSE /\ kPhase' = "Hung"
            /\ UNCHANGED <<kFeedState, kSubExited>>
    /\ UNCHANGED <<wsVars, kUsers, kStopping, kClosed, kPaused,
                   kStaleAccepted, kPipeOpen>>

KQueryOk ==
    /\ kPhase = "QueryingState"
    /\ ~kStopping
    /\ ~kClosed
    /\ kPhase' = "Streaming"
    /\ kFeedState' = "Fresh"
    /\ UNCHANGED <<wsVars, kUsers, kStopping, kClosed, kSubExited, kPaused,
                   kStaleAccepted, kPipeOpen>>

KQueryFail ==
    /\ kPhase = "QueryingState"
    /\ kPhase' = "QueryPaused"
    /\ kFeedState' = "None"
    /\ UNCHANGED <<wsVars, kUsers, kStopping, kClosed, kSubExited, kPaused,
                   kStaleAccepted, kPipeOpen>>

\* _WorkspaceFeed._receive() checks `if self._stopping or self._closed: return` (workspaces.py:88-90)
KReceiveState ==
    /\ kPhase \in {"Streaming", "Stopping"}
    /\ IF ~kStopping /\ ~kClosed /\ kPhase = "Streaming"
       THEN /\ kFeedState' = "Fresh"
            /\ UNCHANGED kStaleAccepted
       ELSE UNCHANGED <<kFeedState, kStaleAccepted>>
    /\ UNCHANGED <<wsVars, kUsers, kStopping, kClosed, kSubExited, kPaused,
                   kPipeOpen, kPhase>>

KBrokenPipe ==
    /\ kPhase = "Streaming"
    /\ kFeedState' = "None"
    /\ kPhase' = "QueryPaused"
    /\ UNCHANGED <<wsVars, kUsers, kStopping, kClosed, kSubExited, kPaused,
                   kStaleAccepted, kPipeOpen>>

KAcquireUser ==
    /\ ~kClosed
    /\ kUsers > 0
    /\ kUsers < MaxUsers
    /\ kUsers' = kUsers + 1
    /\ UNCHANGED <<wsVars, kPhase, kStopping, kClosed, kFeedState, kSubExited, kPaused,
                   kStaleAccepted, kPipeOpen>>

KReleaseNonLastUser ==
    /\ ~kClosed
    /\ kUsers > 1
    /\ kUsers' = kUsers - 1
    /\ UNCHANGED <<wsVars, kPhase, kStopping, kClosed, kFeedState, kSubExited, kPaused,
                   kStaleAccepted, kPipeOpen>>

KRequestClose ==
    /\ kPhase \in {"QueryPaused", "WaitingSub", "ConnectingPipe", "QueryingState", "Streaming"}
    /\ ~kClosed
    /\ kUsers = 1
    /\ kStopping' = TRUE
    /\ kClosed' = TRUE
    /\ kUsers' = 0
    /\ kFeedState' = "None"
    /\ kPhase' = "Stopping"
    /\ UNCHANGED <<wsVars, kSubExited, kPaused, kStaleAccepted, kPipeOpen>>

KFinishStop ==
    /\ kPhase = "Stopping"
    /\ kPipeOpen' = FALSE
    /\ kStopping' = FALSE
    /\ kPaused' = FALSE
    /\ kFeedState' = "None"
    /\ kPhase' = "Closed"
    /\ UNCHANGED <<wsVars, kUsers, kClosed, kSubExited, kStaleAccepted>>

DoneStutter ==
    /\ wsTerminated
    /\ kPhase = "Closed"
    /\ UNCHANGED vars

Next ==
    \/ WsConnect
    \/ WsHandshakeStateChanged
    \/ WsOnConnected
    \/ WsClose
    \/ WsReceiveFrame
    \/ WsReacquireDuringClosing
    \/ WsFinishClose
    \/ WsAcquireUser
    \/ WsReleaseNonLastUser
    \/ WsReleaseAndEvict
    \/ KStartListener
    \/ KAcquireUser
    \/ KReleaseNonLastUser
    \/ KQueryPausedOk
    \/ KQueryPausedReturnsAfterStop
    \/ KQueryPausedTimeout
    \/ KResumeToSubscribe
    \/ KQuitWhilePaused
    \/ KSubscribeOk
    \/ KPipeConnected
    \/ KPipeConnectTimeout
    \/ KQueryOk
    \/ KQueryFail
    \/ KReceiveState
    \/ KBrokenPipe
    \/ KRequestClose
    \/ KFinishStop
    \/ DoneStutter

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(WsFinishClose)
    /\ WF_vars(WsOnConnected)
    /\ WF_vars(KFinishStop)
    /\ WF_vars(KPipeConnectTimeout)

TypeOK ==
    /\ wsState \in WsStates
    /\ wsClosed \in BOOLEAN
    /\ wsSnapshot \in Snapshots
    /\ wsReconnectArmed \in BOOLEAN
    /\ wsUsers \in 0..MaxUsers
    /\ wsPendingConnCb \in BOOLEAN
    /\ wsReacquiredInClosing \in BOOLEAN
    /\ wsSentWhileClosed \in BOOLEAN
    /\ wsEmittedConnClosed \in BOOLEAN
    /\ wsTerminated \in BOOLEAN
    /\ kPhase \in KPhases
    /\ kUsers \in 0..MaxUsers
    /\ kStopping \in BOOLEAN
    /\ kClosed \in BOOLEAN
    /\ kFeedState \in Snapshots
    /\ kSubExited \in BOOLEAN
    /\ kPaused \in BOOLEAN
    /\ kStaleAccepted \in BOOLEAN
    /\ kPipeOpen \in BOOLEAN

NoSendWhenClosed              == ~wsSentWhileClosed /\ ~wsEmittedConnClosed
NoStaleSnapshot               == ((wsClosed \/ wsState /= "Connected") => wsSnapshot = "None") /\ ~kStaleAccepted
NoPipeConnectHang             == kPhase /= "Hung"
NoPausedSubscribeHang         == ~(kPhase = "ConnectingPipe" /\ kPaused)
NoPausedEmitAfterStop         == (kStopping \/ kClosed \/ kPhase \in {"Stopping", "Closed"}) => kFeedState = "None"
ClosingReacquireArmsReconnect == (wsReacquiredInClosing /\ wsState = "Unconnected" /\ wsUsers > 0) => wsReconnectArmed
CleanKomorebiTeardown         == (kPhase = "Closed") => (~kPipeOpen /\ kFeedState = "None")
WsActiveUsersKeepPoolAlive    == (wsUsers > 0) => ~wsTerminated
KomorebiActiveUsersKeepOpen   == (kUsers > 0) => ~kClosed

ConnectedCallbackDrains       == [](wsPendingConnCb => <>~wsPendingConnCb)
KomorebiStopCompletes         == [](kPhase = "Stopping" => <> (kPhase = "Closed" /\ ~kPipeOpen))
GlazewmClosingFinishes        == [](wsState = "Closing" => <> (wsState = "Unconnected"))
KomorebiConnectRecovers       == []((kPhase = "ConnectingPipe" /\ kSubExited) => <> (kPhase \in {"QueryPaused", "Stopping", "Closed"}))

=============================================================================
