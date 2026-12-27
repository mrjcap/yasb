----------------------- MODULE NetworkBrightnessAsync -----------------------
(*
  Formal verification model for `network-and-brightness-async` (main @ e01ca820):
    - src/core/services/network/wifi.py            (RadioWatch + WifiNetworks._on_radio) — NB-001 (existing_f35ba8f2)
    - src/core/services/network/connections.py     (ConnectionWatcher._on_location_changed) — NB-002 (existing_f35ba8f2)
    - src/core/services/network_traffic/monitor.py (TrafficSampler subscribe/_start_worker/stop) — NB-003 (existing_f35ba8f2)
    - src/core/services/brightness/service.py      (BrightnessService write_gen fencing + cea0d2f5 receivers() poll gate)
      — BRIGHT-1/2 (existing_f35ba8f2)

  Each domain is selected nondeterministically at Init so TLC exhaustively
  checks all four concurrent state machines without Cartesian state blow-up.
  All real code guards are parameterized as boolean CONSTANTS (all FALSE in clean e01ca820):
    - USE_RW_SEQ_FENCE        (NB-001)
    - USE_LOC_READ_UNDER_LOCK (NB-002)
    - USE_TS_START_GUARD      (NB-003)
    - USE_BRIGHT_GEN_FENCE    (BRIGHT-1/2)

  REFINEMENT MAPPING (verified against current workspace source & regression tests)

  1. State variables -> source locations:
     - watchGen, eventSeq, liveSeen, appliedSeq, uiEnabled -> src/core/services/network/wifi.py:187-190,231-266,307-309,600-626 (RadioWatch._watch_gen/_event_seq & WifiNetworks._applied_radio_seq/_enabled)
     - hwRadio, watchActive, initPc/Val/Seq/Gen, cbPc/Val/Seq/Gen -> src/core/services/network/wifi.py:213-276 (RadioWatch.start/on_changed/stop)
     - hwLoc, cwLoc, locPc/Val/Done -> src/core/services/network/connections.py:225-233 (ConnectionWatcher._location_allowed under self._lock)
     - tsSubPc, tsStopping, tsStopDone, tsWorkers, tsWorkerExiting -> src/core/services/network_traffic/monitor.py:66-70,108-221 (TrafficSampler._stopping/_thread/_worker_gen)
     - brVal, brHwVal, brWriteActive, brWriteGen -> src/core/services/brightness/service.py:120-160,270-319 (_want_brightness/_in_flight_writes/_write_gen)
     - brReaderPc, brReadSnapGen, brReadVal -> src/core/services/brightness/service.py:582-605 (_refresh_monitor snapshot & commit check)
     - brReceivers, brPollSkipped -> src/core/services/brightness/service.py:321-338 (_ddc_poll_loop receivers(brightness_changed) gate)

  2. Actions -> source line ranges & atomicity justification:
     - RadioInitRead/Check/Emit/Deliver -> src/core/services/network/wifi.py:259-267,600-626 (split lock acquisition across WinRT radio.state read)
     - RadioCbEnter/Read/Check/Emit/Deliver -> src/core/services/network/wifi.py:233-245,600-626 (split lock across sender.state read & queued Qt delivery)
     - RadioStop -> src/core/services/network/wifi.py:269-276 (increments _watch_gen & detaches token under _lock)
     - LocRead/LocCommit -> src/core/services/network/connections.py:225-233 (check_access() and _location_allowed write guarded by self._lock)
     - TsSubscribeCheck/TsStartWorker -> src/core/services/network_traffic/monitor.py:108-120,161-200 (re-checks _stopping and _thread.is_alive() under _lock)
     - TsStop/TsWorkerExit -> src/core/services/network_traffic/monitor.py:141-159,223 (sets _stopping & joins worker thread)
     - BrDetachReceiver/BrPollSkipNoReceivers -> src/core/services/brightness/service.py:321-338 (skips DDC poll when no QML receivers attached)
     - BrStartRead/BrFinishRead -> src/core/services/brightness/service.py:582-605 (snapshot _write_gen under _lock; drop stale read after DDC/WMI read)
     - BrSetBrightness/BrDrainStart/BrDrainFinish -> src/core/services/brightness/service.py:140-159,270-319 (increment _write_gen on enqueue and completion)

  3. External boundary assumptions & paired regression tests:
     - WinRT Radio state_changed re-entrant/out-of-order callbacks -> tests/fv/test_network_brightness_fv.py (test_nb001_radio_watch_initial_vs_live_cannot_invert_ui_state, test_nb001_radio_watch_stale_live_callback_superseded_by_newer_callback, test_nb001_wifi_networks_uses_sequenced_radio_watch), tests/services/test_wifi_traffic_w2_fixes.py
     - WinRT AppCapability access_changed concurrent callbacks -> tests/fv/test_network_brightness_fv.py (test_nb002_connection_watcher_location_change_reads_under_lock), tests/services/test_network_connections_fixes.py
     - Python threading.Thread start vs stop() race on TrafficSampler -> tests/fv/test_network_brightness_fv.py (test_nb003_traffic_sampler_start_worker_aborts_after_stop_and_blocks_duplicate), tests/services/test_wifi_traffic_w2_fixes.py
     - DDC/CI & WMI slow hardware reads overlapping slider writes -> tests/services/test_brightness_service_fixes.py (test_bright1_ddc_detect_does_not_overwrite_concurrent_set_brightness_after_write_completes, test_bright2_refresh_started_before_write_dropped_by_write_gen_after_write_completes)
*)
EXTENDS Naturals, FiniteSets, AsyncAwait

CONSTANTS
    USE_RW_SEQ_FENCE,
    USE_LOC_READ_UNDER_LOCK,
    USE_TS_START_GUARD,
    USE_BRIGHT_GEN_FENCE

ASSUME USE_RW_SEQ_FENCE \in BOOLEAN
ASSUME USE_LOC_READ_UNDER_LOCK \in BOOLEAN
ASSUME USE_TS_START_GUARD \in BOOLEAN
ASSUME USE_BRIGHT_GEN_FENCE \in BOOLEAN

Domains == {"radio", "location", "traffic", "brightness"}
RadioStates == {"OFF", "ON"}
CbActors == {"c1", "c2"}
LocActors == {"l1", "l2"}

VARIABLES
    domain,
    (* --- Domain 1: RadioWatch & WifiNetworks._on_radio (wifi.py) --- *)
    hwRadio,
    radioFlips,
    watchActive,
    watchGen,
    liveSeen,
    eventSeq,
    lateSeq,
    appliedSeq,
    uiEnabled,
    initPc,
    initVal,
    initSeq,
    initGen,
    cbPc,
    cbVal,
    cbSeq,
    cbGen,
    (* --- Domain 2: ConnectionWatcher._on_location_changed (connections.py) --- *)
    hwLoc,
    locFlips,
    cwLoc,
    locPc,
    locVal,
    locDone,
    (* --- Domain 3: TrafficSampler start/stop (monitor.py) --- *)
    tsSubPc,
    tsStopping,
    tsStopDone,
    tsWorkers,
    tsWorkerExiting,
    (* --- Domain 4: BrightnessService write_gen fencing + receivers() poll gate (service.py, cea0d2f5) --- *)
    brVal,
    brHwVal,
    brWriteActive,
    brWriteGen,
    brReaderPc,
    brReadSnapGen,
    brReadVal,
    brReceivers,
    brPollSkipped,
    brDone

radioVars == <<hwRadio, radioFlips, watchActive, watchGen, liveSeen, eventSeq,
               lateSeq, appliedSeq, uiEnabled, initPc, initVal, initSeq, initGen,
               cbPc, cbVal, cbSeq, cbGen>>
locVars == <<hwLoc, locFlips, cwLoc, locPc, locVal, locDone>>
tsVars == <<tsSubPc, tsStopping, tsStopDone, tsWorkers, tsWorkerExiting>>
brVars == <<brVal, brHwVal, brWriteActive, brWriteGen, brReaderPc, brReadSnapGen, brReadVal, brReceivers, brPollSkipped, brDone>>

vars == <<domain, radioVars, locVars, tsVars, brVars>>

Init ==
    /\ domain \in Domains
    (* RadioWatch *)
    /\ hwRadio = "OFF"
    /\ radioFlips = 0
    /\ watchActive = TRUE
    /\ watchGen = 1
    /\ liveSeen = FALSE
    /\ eventSeq = 0
    /\ lateSeq = 0
    /\ appliedSeq = 0
    /\ uiEnabled = "OFF"
    /\ initPc = "Idle"
    /\ initVal = "OFF"
    /\ initSeq = 0
    /\ initGen = 1
    /\ cbPc = [a \in CbActors |-> "Idle"]
    /\ cbVal = [a \in CbActors |-> "OFF"]
    /\ cbSeq = [a \in CbActors |-> 0]
    /\ cbGen = [a \in CbActors |-> 0]
    (* ConnectionWatcher location *)
    /\ hwLoc = FALSE
    /\ locFlips = 0
    /\ cwLoc = FALSE
    /\ locPc = [a \in LocActors |-> "Idle"]
    /\ locVal = [a \in LocActors |-> FALSE]
    /\ locDone = [a \in LocActors |-> FALSE]
    (* TrafficSampler *)
    /\ tsSubPc = "Idle"
    /\ tsStopping = FALSE
    /\ tsStopDone = FALSE
    /\ tsWorkers = 0
    /\ tsWorkerExiting = FALSE
    (* BrightnessService *)
    /\ brVal = 40
    /\ brHwVal = 40
    /\ brWriteActive = "None"
    /\ brWriteGen = 0
    /\ brReaderPc = "Idle"
    /\ brReadSnapGen = 0
    /\ brReadVal = 40
    /\ brReceivers = 1
    /\ brPollSkipped = FALSE
    /\ brDone = FALSE

(* =========================================================================
   Domain 1: RadioWatch + WifiNetworks._on_radio (NB-001)
   ========================================================================= *)

RadioFlip ==
    /\ domain = "radio"
    /\ radioFlips < 1
    /\ hwRadio' = "ON"
    /\ radioFlips' = 1
    /\ UNCHANGED <<domain, watchActive, watchGen, liveSeen, eventSeq, lateSeq,
                   appliedSeq, uiEnabled, initPc, initVal, initSeq, initGen,
                   cbPc, cbVal, cbSeq, cbGen, locVars, tsVars, brVars>>

RadioInitRead ==
    /\ domain = "radio"
    /\ watchActive
    /\ initPc = "Idle"
    /\ initVal' = hwRadio
    /\ initGen' = watchGen
    /\ initPc' = "ReadDone"
    /\ UNCHANGED <<domain, hwRadio, radioFlips, watchActive, watchGen, liveSeen,
                   eventSeq, lateSeq, appliedSeq, uiEnabled, initSeq,
                   cbPc, cbVal, cbSeq, cbGen, locVars, tsVars, brVars>>

RadioInitCheck ==
    /\ domain = "radio"
    /\ initPc = "ReadDone"
    /\ IF initGen /= watchGen \/ liveSeen
       THEN /\ initPc' = "Done"
            /\ UNCHANGED <<eventSeq, initSeq>>
       ELSE IF USE_RW_SEQ_FENCE
            THEN /\ eventSeq' = eventSeq + 1
                 /\ initSeq' = eventSeq + 1
                 /\ initPc' = "Checked"
            ELSE /\ initPc' = "Checked"
                 /\ UNCHANGED <<eventSeq, initSeq>>
    /\ UNCHANGED <<domain, hwRadio, radioFlips, watchActive, watchGen, liveSeen,
                   lateSeq, appliedSeq, uiEnabled, initVal, initGen,
                   cbPc, cbVal, cbSeq, cbGen, locVars, tsVars, brVars>>

RadioInitEmit ==
    /\ domain = "radio"
    /\ initPc = "Checked"
    /\ initPc' = "Queued"
    /\ IF USE_RW_SEQ_FENCE
       THEN UNCHANGED <<lateSeq, initSeq>>
       ELSE /\ lateSeq' = lateSeq + 1
            /\ initSeq' = lateSeq + 1
    /\ UNCHANGED <<domain, hwRadio, radioFlips, watchActive, watchGen, liveSeen,
                   eventSeq, appliedSeq, uiEnabled, initVal, initGen,
                   cbPc, cbVal, cbSeq, cbGen, locVars, tsVars, brVars>>

RadioInitDeliver ==
    /\ domain = "radio"
    /\ initPc = "Queued"
    /\ initPc' = "Done"
    /\ IF initSeq > appliedSeq
       THEN /\ appliedSeq' = initSeq
            /\ uiEnabled' = initVal
       ELSE UNCHANGED <<appliedSeq, uiEnabled>>
    /\ UNCHANGED <<domain, hwRadio, radioFlips, watchActive, watchGen, liveSeen,
                   eventSeq, lateSeq, initVal, initSeq, initGen,
                   cbPc, cbVal, cbSeq, cbGen, locVars, tsVars, brVars>>

RadioCbEnter(a) ==
    /\ domain = "radio"
    /\ watchActive
    /\ cbPc[a] = "Idle"
    /\ (a = "c2" => radioFlips = 1)
    /\ liveSeen' = TRUE
    /\ cbGen' = [cbGen EXCEPT ![a] = watchGen]
    /\ IF USE_RW_SEQ_FENCE
       THEN /\ eventSeq' = eventSeq + 1
            /\ cbSeq' = [cbSeq EXCEPT ![a] = eventSeq + 1]
       ELSE UNCHANGED <<eventSeq, cbSeq>>
    /\ cbPc' = [cbPc EXCEPT ![a] = "Entered"]
    /\ UNCHANGED <<domain, hwRadio, radioFlips, watchActive, watchGen,
                   lateSeq, appliedSeq, uiEnabled, initPc, initVal, initSeq, initGen,
                   cbVal, locVars, tsVars, brVars>>

RadioCbRead(a) ==
    /\ domain = "radio"
    /\ cbPc[a] = "Entered"
    /\ cbVal' = [cbVal EXCEPT ![a] = hwRadio]
    /\ cbPc' = [cbPc EXCEPT ![a] = "ReadDone"]
    /\ UNCHANGED <<domain, hwRadio, radioFlips, watchActive, watchGen, liveSeen,
                   eventSeq, lateSeq, appliedSeq, uiEnabled, initPc, initVal, initSeq, initGen,
                   cbSeq, cbGen, locVars, tsVars, brVars>>

RadioCbCheck(a) ==
    /\ domain = "radio"
    /\ cbPc[a] = "ReadDone"
    /\ IF USE_RW_SEQ_FENCE
       THEN IF cbGen[a] /= watchGen \/ cbSeq[a] /= eventSeq
            THEN cbPc' = [cbPc EXCEPT ![a] = "Done"]
            ELSE cbPc' = [cbPc EXCEPT ![a] = "Checked"]
       ELSE IF cbGen[a] /= watchGen
            THEN cbPc' = [cbPc EXCEPT ![a] = "Done"]
            ELSE cbPc' = [cbPc EXCEPT ![a] = "Checked"]
    /\ UNCHANGED <<domain, hwRadio, radioFlips, watchActive, watchGen, liveSeen,
                   eventSeq, lateSeq, appliedSeq, uiEnabled, initPc, initVal, initSeq, initGen,
                   cbVal, cbSeq, cbGen, locVars, tsVars, brVars>>

RadioCbEmit(a) ==
    /\ domain = "radio"
    /\ cbPc[a] = "Checked"
    /\ cbPc' = [cbPc EXCEPT ![a] = "Queued"]
    /\ IF USE_RW_SEQ_FENCE
       THEN UNCHANGED <<lateSeq, cbSeq>>
       ELSE /\ lateSeq' = lateSeq + 1
            /\ cbSeq' = [cbSeq EXCEPT ![a] = lateSeq + 1]
    /\ UNCHANGED <<domain, hwRadio, radioFlips, watchActive, watchGen, liveSeen,
                   eventSeq, appliedSeq, uiEnabled, initPc, initVal, initSeq, initGen,
                   cbVal, cbGen, locVars, tsVars, brVars>>

RadioCbDeliver(a) ==
    /\ domain = "radio"
    /\ cbPc[a] = "Queued"
    /\ cbPc' = [cbPc EXCEPT ![a] = "Done"]
    /\ IF cbSeq[a] > appliedSeq
       THEN /\ appliedSeq' = cbSeq[a]
            /\ uiEnabled' = cbVal[a]
       ELSE UNCHANGED <<appliedSeq, uiEnabled>>
    /\ UNCHANGED <<domain, hwRadio, radioFlips, watchActive, watchGen, liveSeen,
                   eventSeq, lateSeq, initPc, initVal, initSeq, initGen,
                   cbVal, cbSeq, cbGen, locVars, tsVars, brVars>>

RadioStop ==
    /\ domain = "radio"
    /\ watchActive
    /\ watchGen = 1
    /\ initPc \in {"ReadDone", "Checked", "Queued", "Done"}
    /\ watchActive' = FALSE
    /\ watchGen' = watchGen + 1
    /\ liveSeen' = FALSE
    /\ UNCHANGED <<domain, hwRadio, radioFlips, eventSeq, lateSeq, appliedSeq, uiEnabled,
                   initPc, initVal, initSeq, initGen, cbPc, cbVal, cbSeq, cbGen,
                   locVars, tsVars, brVars>>

(* =========================================================================
   Domain 2: ConnectionWatcher._on_location_changed (NB-002)
   ========================================================================= *)

LocFlip ==
    /\ domain = "location"
    /\ locFlips < 1
    /\ hwLoc' = TRUE
    /\ locFlips' = 1
    /\ UNCHANGED <<domain, radioVars, cwLoc, locPc, locVal, locDone, tsVars, brVars>>

LocRead(a) ==
    /\ domain = "location"
    /\ ~locDone[a]
    /\ locPc[a] = "Idle"
    /\ (a = "l2" => locFlips = 1)
    /\ locVal' = [locVal EXCEPT ![a] = hwLoc]
    /\ locPc' = [locPc EXCEPT ![a] = "Read"]
    /\ UNCHANGED <<domain, radioVars, hwLoc, locFlips, cwLoc, locDone, tsVars, brVars>>

LocCommit(a) ==
    /\ domain = "location"
    /\ locPc[a] = "Read"
    /\ IF USE_LOC_READ_UNDER_LOCK
       THEN cwLoc' = hwLoc
       ELSE IF locVal[a] /= cwLoc
            THEN cwLoc' = locVal[a]
            ELSE UNCHANGED cwLoc
    /\ locPc' = [locPc EXCEPT ![a] = "Done"]
    /\ locDone' = [locDone EXCEPT ![a] = TRUE]
    /\ UNCHANGED <<domain, radioVars, hwLoc, locFlips, locVal, tsVars, brVars>>

(* =========================================================================
   Domain 3: TrafficSampler subscribe/_start_worker/stop (NB-003)
   ========================================================================= *)

TsSubscribeCheck ==
    /\ domain = "traffic"
    /\ tsSubPc = "Idle"
    /\ IF tsStopping
       THEN tsSubPc' = "Done"
       ELSE tsSubPc' = "PassedStopping"
    /\ UNCHANGED <<domain, radioVars, locVars, tsStopping, tsStopDone, tsWorkers, tsWorkerExiting, brVars>>

TsStartWorker ==
    /\ domain = "traffic"
    /\ tsSubPc = "PassedStopping"
    /\ tsSubPc' = "Done"
    /\ IF USE_TS_START_GUARD
       THEN IF tsStopping \/ tsWorkers > 0
            THEN UNCHANGED tsWorkers
            ELSE tsWorkers' = tsWorkers + 1
       ELSE tsWorkers' = tsWorkers + 1
    /\ UNCHANGED <<domain, radioVars, locVars, tsStopping, tsStopDone, tsWorkerExiting, brVars>>

TsStop ==
    /\ domain = "traffic"
    /\ ~tsStopDone
    /\ ~tsWorkerExiting
    /\ tsStopping' = TRUE
    /\ IF tsWorkers = 0
       THEN /\ tsStopDone' = TRUE
            /\ UNCHANGED tsWorkerExiting
       ELSE /\ tsWorkerExiting' = TRUE
            /\ UNCHANGED tsStopDone
    /\ UNCHANGED <<domain, radioVars, locVars, tsSubPc, tsWorkers, brVars>>

TsWorkerExit ==
    /\ domain = "traffic"
    /\ tsWorkers > 0
    /\ tsStopping
    /\ tsWorkers' = tsWorkers - 1
    /\ tsWorkerExiting' = (tsWorkers' > 0)
    /\ tsStopDone' = (tsWorkers' = 0)
    /\ UNCHANGED <<domain, radioVars, locVars, tsSubPc, tsStopping, brVars>>

(* =========================================================================
   Domain 4: BrightnessService write_gen fencing + receivers() poll gate
   (service.py:265-266, 433-449; commit cea0d2f5)
   ========================================================================= *)

BrDetachReceiver ==
    /\ domain = "brightness"
    /\ brReceivers = 1
    /\ ~brPollSkipped
    /\ brReaderPc = "Idle"
    /\ brReceivers' = 0
    /\ UNCHANGED <<domain, radioVars, locVars, tsVars, brVal, brHwVal, brWriteActive, brWriteGen, brReaderPc, brReadSnapGen, brReadVal, brPollSkipped, brDone>>

BrPollSkipNoReceivers ==
    \* cea0d2f5: `if not self.receivers(self.brightness_changed): continue`
    /\ domain = "brightness"
    /\ brReceivers = 0
    /\ ~brPollSkipped
    /\ brPollSkipped' = TRUE
    /\ brReceivers' = 1  \* widget re-attaches on next cycle
    /\ UNCHANGED <<domain, radioVars, locVars, tsVars, brVal, brHwVal, brWriteActive, brWriteGen, brReaderPc, brReadSnapGen, brReadVal, brDone>>

BrStartRead ==
    /\ domain = "brightness"
    /\ brReceivers = 1
    /\ brReaderPc = "Idle"
    /\ brWriteActive \notin {"Want", "InFlight"}
    /\ brReaderPc' = "Reading"
    /\ brReadSnapGen' = brWriteGen
    /\ brReadVal' = brHwVal
    /\ UNCHANGED <<domain, radioVars, locVars, tsVars, brVal, brHwVal, brWriteActive, brWriteGen, brReceivers, brPollSkipped, brDone>>

BrSetBrightness ==
    /\ domain = "brightness"
    /\ brWriteActive = "None"
    /\ brVal' = 80
    /\ brWriteActive' = "Want"
    /\ brWriteGen' = brWriteGen + 1
    /\ UNCHANGED <<domain, radioVars, locVars, tsVars, brHwVal, brReaderPc, brReadSnapGen, brReadVal, brReceivers, brPollSkipped, brDone>>

BrDrainStart ==
    /\ domain = "brightness"
    /\ brWriteActive = "Want"
    /\ brWriteActive' = "InFlight"
    /\ brHwVal' = 80
    /\ UNCHANGED <<domain, radioVars, locVars, tsVars, brVal, brWriteGen, brReaderPc, brReadSnapGen, brReadVal, brReceivers, brPollSkipped, brDone>>

BrDrainFinish ==
    /\ domain = "brightness"
    /\ brWriteActive = "InFlight"
    /\ brWriteActive' = "Done"
    /\ brWriteGen' = brWriteGen + 1
    /\ UNCHANGED <<domain, radioVars, locVars, tsVars, brVal, brHwVal, brReaderPc, brReadSnapGen, brReadVal, brReceivers, brPollSkipped, brDone>>

BrFinishRead ==
    /\ domain = "brightness"
    /\ brReaderPc = "Reading"
    /\ brReaderPc' = "Done"
    /\ IF USE_BRIGHT_GEN_FENCE
       THEN IF brWriteActive \in {"Want", "InFlight"} \/ brReadSnapGen /= brWriteGen
            THEN UNCHANGED brVal
            ELSE brVal' = brReadVal
       ELSE brVal' = brReadVal
    /\ brDone' = (brWriteActive = "Done")
    /\ UNCHANGED <<domain, radioVars, locVars, tsVars, brHwVal, brWriteActive, brWriteGen, brReadSnapGen, brReadVal, brReceivers, brPollSkipped>>

(* =========================================================================
   Terminal Stutter
   ========================================================================= *)

RadioTerminal ==
    /\ domain = "radio"
    /\ \/ (watchActive /\ radioFlips = 1 /\ initPc = "Done" /\ \A a \in CbActors : cbPc[a] = "Done")
       \/ (~watchActive /\ initPc \in {"Idle", "Done"} /\ \A a \in CbActors : cbPc[a] \in {"Idle", "Done"})

IsTerminal ==
    \/ RadioTerminal
    \/ (domain = "location" /\ locFlips = 1 /\ \A a \in LocActors : locDone[a])
    \/ (domain = "traffic" /\ tsSubPc = "Done" /\ tsStopDone)
    \/ (domain = "brightness" /\ brReaderPc = "Done" /\ brWriteActive = "Done")

DoneStutter ==
    /\ IsTerminal
    /\ UNCHANGED vars

Next ==
    \/ RadioFlip
    \/ RadioInitRead
    \/ RadioInitCheck
    \/ RadioInitEmit
    \/ RadioInitDeliver
    \/ \E a \in CbActors : RadioCbEnter(a)
    \/ \E a \in CbActors : RadioCbRead(a)
    \/ \E a \in CbActors : RadioCbCheck(a)
    \/ \E a \in CbActors : RadioCbEmit(a)
    \/ \E a \in CbActors : RadioCbDeliver(a)
    \/ RadioStop
    \/ LocFlip
    \/ \E a \in LocActors : LocRead(a)
    \/ \E a \in LocActors : LocCommit(a)
    \/ TsSubscribeCheck
    \/ TsStartWorker
    \/ TsStop
    \/ TsWorkerExit
    \/ BrDetachReceiver
    \/ BrPollSkipNoReceivers
    \/ BrStartRead
    \/ BrSetBrightness
    \/ BrDrainStart
    \/ BrDrainFinish
    \/ BrFinishRead
    \/ DoneStutter

Fairness ==
    /\ WF_vars(RadioFlip)
    /\ WF_vars(RadioInitRead)
    /\ WF_vars(RadioInitCheck)
    /\ WF_vars(RadioInitEmit)
    /\ WF_vars(RadioInitDeliver)
    /\ \A a \in CbActors : WF_vars(RadioCbEnter(a))
    /\ \A a \in CbActors : WF_vars(RadioCbRead(a))
    /\ \A a \in CbActors : WF_vars(RadioCbCheck(a))
    /\ \A a \in CbActors : WF_vars(RadioCbEmit(a))
    /\ \A a \in CbActors : WF_vars(RadioCbDeliver(a))
    /\ WF_vars(LocFlip)
    /\ \A a \in LocActors : WF_vars(LocRead(a))
    /\ \A a \in LocActors : WF_vars(LocCommit(a))
    /\ WF_vars(TsSubscribeCheck)
    /\ WF_vars(TsStartWorker)
    /\ WF_vars(TsStop)
    /\ WF_vars(TsWorkerExit)
    /\ WF_vars(BrPollSkipNoReceivers)
    /\ WF_vars(BrStartRead)
    /\ WF_vars(BrSetBrightness)
    /\ WF_vars(BrDrainStart)
    /\ WF_vars(BrDrainFinish)
    /\ WF_vars(BrFinishRead)

Spec == Init /\ [][Next]_vars /\ Fairness

(* =========================================================================
   Invariants & Temporal Properties
   ========================================================================= *)

TypeOK ==
    /\ domain \in Domains
    /\ hwRadio \in RadioStates
    /\ uiEnabled \in RadioStates
    /\ watchActive \in BOOLEAN
    /\ liveSeen \in BOOLEAN
    /\ radioFlips \in 0..1
    /\ watchGen \in 1..2
    /\ eventSeq \in 0..5
    /\ lateSeq \in 0..5
    /\ appliedSeq \in 0..5
    /\ initPc \in {"Idle", "ReadDone", "Checked", "Queued", "Done"}
    /\ cbPc \in [CbActors -> {"Idle", "Entered", "ReadDone", "Checked", "Queued", "Done"}]
    /\ hwLoc \in BOOLEAN
    /\ cwLoc \in BOOLEAN
    /\ locFlips \in 0..1
    /\ locPc \in [LocActors -> {"Idle", "Read", "Done"}]
    /\ tsSubPc \in {"Idle", "PassedStopping", "Done"}
    /\ tsStopping \in BOOLEAN
    /\ tsStopDone \in BOOLEAN
    /\ tsWorkers \in 0..2
    /\ brVal \in {40, 80}
    /\ brHwVal \in {40, 80}
    /\ brWriteActive \in {"None", "Want", "InFlight", "Done"}
    /\ brWriteGen \in 0..2
    /\ brReaderPc \in {"Idle", "Reading", "Done"}
    /\ brReceivers \in 0..1
    /\ brPollSkipped \in BOOLEAN

RadioConvergesInv ==
    (domain = "radio" /\ watchActive /\ radioFlips = 1
        /\ initPc = "Done" /\ \A a \in CbActors : cbPc[a] = "Done")
    => (uiEnabled = hwRadio)

LocationConvergesInv ==
    (domain = "location" /\ locFlips = 1 /\ \A a \in LocActors : locDone[a])
    => (cwLoc = hwLoc)

NoTrafficWorkerAfterStopInv ==
    (domain = "traffic") => (tsWorkers <= 1 /\ (tsStopDone => tsWorkers = 0))

BrightnessNoStaleOverwriteInv ==
    (domain = "brightness" /\ brWriteActive \in {"Want", "InFlight", "Done"}) => (brVal = 80)

EventuallyTerminates == <>IsTerminal

=============================================================================
