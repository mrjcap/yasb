------------------------ MODULE BarReloadObsLifecycle ------------------------
(*
 * Formal model of BarManager widget-only hot-reload rollback and OBS Studio
 * special-input mute state + failed OP_RESPONSE handling.
 *
 * REFINEMENT MAPPING:
 *   barCfgVer   <-> BarWindow.config revision (1 = old, 2 = new)
 *   barShownVer <-> BarWindow.item rendered widget revision (1 = old, 2 = new)
 *   layoutBad   <-> whether current bar layout QML fails to instantiate
 *   obsReady    <-> ObsConnection.connected (after OP_IDENTIFIED)
 *   micSource   <-> state["microphone"]["name"] (0 = none, 1 = Mic1, 2 = Mic2)
 *   micMuted    <-> state["microphone"]["muted"]
 *   recActive   <-> state["recording"]["active"]
 *   lastEvent   <-> observable transition event
 *)

CONSTANTS
    RollbackBarConfigOnRebuildFail,
    ResetMuteOnSourceChange,
    RejectFailedObsResponse

VARIABLES
    barCfgVer,
    barShownVer,
    layoutBad,
    obsReady,
    micSource,
    micMuted,
    recActive,
    lastEvent

vars == <<
    barCfgVer, barShownVer, layoutBad, obsReady,
    micSource, micMuted, recActive, lastEvent
>>

TypeOK ==
    /\ barCfgVer \in {1, 2}
    /\ barShownVer \in {1, 2}
    /\ layoutBad \in BOOLEAN
    /\ obsReady \in BOOLEAN
    /\ micSource \in {0, 1, 2}
    /\ micMuted \in BOOLEAN
    /\ recActive \in BOOLEAN
    /\ lastEvent \in {
        "INIT", "LAYOUT_BREAKS", "LAYOUT_REPAIRED",
        "WIDGET_RELOAD_OK", "WIDGET_RELOAD_FAIL",
        "OBS_IDENTIFY", "OBS_MUTE_MIC1", "OBS_START_REC",
        "OBS_SWITCH_MIC2", "OBS_REMOVE_MIC",
        "OBS_FAILED_REC_RESP", "OBS_DISCONNECT", "RESET"
       }

Init ==
    /\ barCfgVer = 1
    /\ barShownVer = 1
    /\ layoutBad = FALSE
    /\ obsReady = FALSE
    /\ micSource = 0
    /\ micMuted = FALSE
    /\ recActive = FALSE
    /\ lastEvent = "INIT"

(* Bar layout QML temporarily becomes broken before a widget-only config reload *)
LayoutBreaks ==
    /\ ~layoutBad
    /\ barShownVer = 1
    /\ layoutBad' = TRUE
    /\ lastEvent' = "LAYOUT_BREAKS"
    /\ UNCHANGED <<barCfgVer, barShownVer, obsReady, micSource, micMuted, recActive>>

(* User fixes layout QML *)
LayoutRepaired ==
    /\ layoutBad
    /\ layoutBad' = FALSE
    /\ lastEvent' = "LAYOUT_REPAIRED"
    /\ UNCHANGED <<barCfgVer, barShownVer, obsReady, micSource, micMuted, recActive>>

(* Widget-only config.yaml edit succeeds when layout is valid *)
WidgetOnlyReloadOk ==
    /\ ~layoutBad
    /\ barShownVer = 1
    /\ barCfgVer' = 2
    /\ barShownVer' = 2
    /\ lastEvent' = "WIDGET_RELOAD_OK"
    /\ UNCHANGED <<layoutBad, obsReady, micSource, micMuted, recActive>>

(* Widget-only config.yaml edit fails rebuild when layout is broken *)
WidgetOnlyReloadFail ==
    /\ layoutBad
    /\ barShownVer = 1
    /\ barCfgVer' = IF RollbackBarConfigOnRebuildFail THEN barShownVer ELSE 2
    /\ lastEvent' = "WIDGET_RELOAD_FAIL"
    /\ UNCHANGED <<barShownVer, layoutBad, obsReady, micSource, micMuted, recActive>>

(* OBS completes OP_IDENTIFIED and learns Mic1 is active *)
ObsIdentify ==
    /\ ~obsReady
    /\ obsReady' = TRUE
    /\ micSource' = 1
    /\ micMuted' = FALSE
    /\ recActive' = FALSE
    /\ lastEvent' = "OBS_IDENTIFY"
    /\ UNCHANGED <<barCfgVer, barShownVer, layoutBad>>

(* OBS reports Mic1 muted *)
ObsMuteMic1 ==
    /\ obsReady
    /\ micSource = 1
    /\ ~micMuted
    /\ micMuted' = TRUE
    /\ lastEvent' = "OBS_MUTE_MIC1"
    /\ UNCHANGED <<barCfgVer, barShownVer, layoutBad, obsReady, micSource, recActive>>

(* OBS starts recording *)
ObsStartRec ==
    /\ obsReady
    /\ ~recActive
    /\ recActive' = TRUE
    /\ lastEvent' = "OBS_START_REC"
    /\ UNCHANGED <<barCfgVer, barShownVer, layoutBad, obsReady, micSource, micMuted>>

(* GetSpecialInputs reports microphone changed from Mic1 to Mic2 *)
ObsSwitchMic2 ==
    /\ obsReady
    /\ micSource = 1
    /\ micMuted
    /\ micSource' = 2
    /\ micMuted' = IF ResetMuteOnSourceChange THEN FALSE ELSE micMuted
    /\ lastEvent' = "OBS_SWITCH_MIC2"
    /\ UNCHANGED <<barCfgVer, barShownVer, layoutBad, obsReady, recActive>>

(* GetSpecialInputs reports microphone removed (empty source) *)
ObsRemoveMic ==
    /\ obsReady
    /\ micSource = 1
    /\ micMuted
    /\ micSource' = 0
    /\ micMuted' = IF ResetMuteOnSourceChange THEN FALSE ELSE micMuted
    /\ lastEvent' = "OBS_REMOVE_MIC"
    /\ UNCHANGED <<barCfgVer, barShownVer, layoutBad, obsReady, recActive>>

(* OBS returns a failed GetRecordStatus OP_RESPONSE (requestStatus.result = false) *)
ObsFailedRecResponse ==
    /\ obsReady
    /\ recActive
    /\ recActive' = IF RejectFailedObsResponse THEN recActive ELSE FALSE
    /\ lastEvent' = "OBS_FAILED_REC_RESP"
    /\ UNCHANGED <<barCfgVer, barShownVer, layoutBad, obsReady, micSource, micMuted>>

(* OBS disconnects cleanly *)
ObsDisconnect ==
    /\ obsReady
    /\ obsReady' = FALSE
    /\ micSource' = 0
    /\ micMuted' = FALSE
    /\ recActive' = FALSE
    /\ lastEvent' = "OBS_DISCONNECT"
    /\ UNCHANGED <<barCfgVer, barShownVer, layoutBad>>

(* Clean cyclic reset from quiescent states (no Stutter self-loop) *)
ResetCycle ==
    /\ ~layoutBad
    /\ ~obsReady
    /\ (barShownVer = 2 \/ barCfgVer = 2)
    /\ barCfgVer' = 1
    /\ barShownVer' = 1
    /\ lastEvent' = "RESET"
    /\ UNCHANGED <<layoutBad, obsReady, micSource, micMuted, recActive>>

Next ==
    \/ LayoutBreaks
    \/ LayoutRepaired
    \/ WidgetOnlyReloadOk
    \/ WidgetOnlyReloadFail
    \/ ObsIdentify
    \/ ObsMuteMic1
    \/ ObsStartRec
    \/ ObsSwitchMic2
    \/ ObsRemoveMic
    \/ ObsFailedRecResponse
    \/ ObsDisconnect
    \/ ResetCycle

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(LayoutRepaired)
    /\ WF_vars(WidgetOnlyReloadOk)
    /\ WF_vars(ObsDisconnect)
    /\ WF_vars(ResetCycle)

(* --- Safety Invariants --- *)

(* BarWindow.config must always match the rendered BarWindow.item widget set *)
BarConfigMatchesRenderedItem ==
    barCfgVer = barShownVer

(* Removing or switching special audio input must never preserve stale mute state *)
NoStaleMuteOnChangedOrEmptySource ==
    /\ (micSource = 0 => ~micMuted)
    /\ (lastEvent = "OBS_SWITCH_MIC2" => ~micMuted)

(* Failed GetRecordStatus OP_RESPONSE must never wipe active recording state *)
FailedResponsePreservesRecording ==
    lastEvent = "OBS_FAILED_REC_RESP" => recActive

(* --- Temporal Liveness --- *)

EventuallyReconciled ==
    /\ [](layoutBad => <>~layoutBad)
    /\ [](obsReady => <>~obsReady)

=============================================================================
