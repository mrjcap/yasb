--------------------------- MODULE QmlNetHwAudio ---------------------------
(*
  REFINEMENT MAPPING
  ==================
  Subsystem: qml-network-hardware-and-audio-widgets
  Source files & line anchors:
    - PowerMenu fadeOut & ScriptAction visible guard:
        src/core/qml/Yasb/Widgets/PowerMenu/PowerMenu.qml:112-114 (Component.onDestruction clears opened.pending)
        src/core/qml/Yasb/Widgets/PowerMenu/PowerMenu.qml:180-224 (pending, fadeOut.start()/stop(), onDestruction stops fadeIn/fadeOut)
        src/core/qml/Yasb/Widgets/PowerMenu/PowerMenu.qml:238-253 (fadeOut ScriptAction checks window.visible before executing pending action)
    - Network Wi-Fi popup reset & focusInput guard:
        src/core/qml/Yasb/Widgets/Network/Network.qml:208     (Component.onDestruction calls popup.hide())
        src/core/qml/Yasb/Widgets/Network/Network.qml:392-407 (onVisibleChanged clears popup.expanded)
        src/core/qml/Yasb/Widgets/Network/Network.qml:662-688 (focusInput guards popup.visible && expanded; passwordField.clear())
    - Brightness autoLightTimer teardown:
        src/core/qml/Yasb/Widgets/Brightness/Brightness.qml:117     (applyAutoLight)
        src/core/qml/Yasb/Widgets/Brightness/Brightness.qml:149-168 (Component.onDestruction stops autoLightTimer)

  Variables -> implementation state:
    pmVisible, pmFadeOutRunning, pmPendingAction, pmDestroyed -> PowerMenu overlay window, fadeOut, pending action
    pmActionAfterClose  -> PowerSession action invoked after overlay closed/destroyed
    netVisible, netExpanded, netPasswordSet, netFocusPending -> Network popup, expanded Wi-Fi card, passwordField, queued focusInput
    netBadFocusOrLeak   -> password retained across hide or focusInput executed while hidden
    brTimerRunning, brDestroyed, brTimerAfterDestroy -> Brightness autoLightTimer & teardown state

  Tests verifying modeled invariants:
    - tests/qml/test_did_qml_stateful_fixes.py (test_network_traffic_clears_hovered_index_on_points_change_hide_and_bar_destroy, test_network_closes_menus_guards_null_editor_and_cancels_focus_on_destroy, test_power_plan_and_server_monitor_clamp_height_to_screen_height)
    - tests/qml/test_check_a_e01ca820_fixes.py (test_taskbar_menu_and_power_menu_expose_owner_bar, test_battery_blink_interval_clamped_and_bar_hide_guarded, test_logitech_blink_interval_clamped_and_pauses_when_bar_hidden)
    - tests/fv/test_qml_network_hardware_and_audio_widgets_fv.py

  Boundary assumptions:
    - Qt GUI thread executes QML handlers, ScriptAction callbacks, Qt.callLater, and Timer.onTriggered atomically.
    - PowerSession.run() is destructive (shutdown/restart) and must never fire after the overlay is dismissed or destroyed.
*)
EXTENDS Integers

CONSTANTS
    FixPowerMenuFadeOutGuard,  \* QMLNHA-001: PowerMenu stops fadeOut & clears pending on hide/destruction; ScriptAction checks visible
    FixNetworkPopupResetGuard, \* QMLNHA-002: Network clears expanded/passwordField on hide & guards focusInput on popup.visible
    FixBrightnessTimerStop     \* QMLNHA-003: Brightness stops autoLightTimer in Component.onDestruction

VARIABLES
    \* PowerMenu overlay state
    pmVisible,
    pmFadeOutRunning,
    pmPendingAction,
    pmDestroyed,
    pmActionAfterClose,

    \* Network Wi-Fi popup state
    netVisible,
    netExpanded,
    netPasswordSet,
    netFocusPending,
    netBadFocusOrLeak,

    \* Brightness autoLight timer state
    brTimerRunning,
    brDestroyed,
    brTimerAfterDestroy

vars == <<
    pmVisible, pmFadeOutRunning, pmPendingAction, pmDestroyed, pmActionAfterClose,
    netVisible, netExpanded, netPasswordSet, netFocusPending, netBadFocusOrLeak,
    brTimerRunning, brDestroyed, brTimerAfterDestroy
>>

Init ==
    /\ pmVisible = TRUE
    /\ pmFadeOutRunning = FALSE
    /\ pmPendingAction = FALSE
    /\ pmDestroyed = FALSE
    /\ pmActionAfterClose = FALSE
    /\ netVisible = TRUE
    /\ netExpanded = FALSE
    /\ netPasswordSet = FALSE
    /\ netFocusPending = FALSE
    /\ netBadFocusOrLeak = FALSE
    /\ brTimerRunning = TRUE
    /\ brDestroyed = FALSE
    /\ brTimerAfterDestroy = FALSE

\* ---- PowerMenu actions ----

PowerMenuPickAction ==
    /\ pmVisible
    /\ ~pmFadeOutRunning
    /\ pmPendingAction' = TRUE
    /\ pmFadeOutRunning' = TRUE
    /\ UNCHANGED <<pmVisible, pmDestroyed, pmActionAfterClose,
                   netVisible, netExpanded, netPasswordSet, netFocusPending, netBadFocusOrLeak,
                   brTimerRunning, brDestroyed, brTimerAfterDestroy>>

PowerMenuExternalCloseOrDestroy ==
    /\ ~pmDestroyed
    /\ pmVisible
    /\ pmVisible' = FALSE
    /\ pmDestroyed' = TRUE
    /\ IF FixPowerMenuFadeOutGuard
       THEN /\ pmFadeOutRunning' = FALSE
            /\ pmPendingAction' = FALSE
       ELSE UNCHANGED <<pmFadeOutRunning, pmPendingAction>>
    /\ UNCHANGED <<pmActionAfterClose,
                   netVisible, netExpanded, netPasswordSet, netFocusPending, netBadFocusOrLeak,
                   brTimerRunning, brDestroyed, brTimerAfterDestroy>>

PowerMenuFadeOutFinish ==
    /\ pmFadeOutRunning
    /\ pmFadeOutRunning' = FALSE
    /\ IF FixPowerMenuFadeOutGuard
       THEN IF pmVisible
            THEN /\ pmVisible' = FALSE
                 /\ pmPendingAction' = FALSE
                 /\ UNCHANGED <<pmActionAfterClose>>
            ELSE UNCHANGED <<pmVisible, pmPendingAction, pmActionAfterClose>>
       ELSE /\ pmActionAfterClose' = (pmActionAfterClose \/ (~pmVisible /\ pmPendingAction))
            /\ pmVisible' = FALSE
            /\ pmPendingAction' = FALSE
    /\ UNCHANGED <<pmDestroyed,
                   netVisible, netExpanded, netPasswordSet, netFocusPending, netBadFocusOrLeak,
                   brTimerRunning, brDestroyed, brTimerAfterDestroy>>

\* ---- Network Wi-Fi popup actions ----

NetworkExpandAndTypePassword ==
    /\ netVisible
    /\ ~netExpanded
    /\ netExpanded' = TRUE
    /\ netPasswordSet' = TRUE
    /\ netFocusPending' = TRUE
    /\ UNCHANGED <<pmVisible, pmFadeOutRunning, pmPendingAction, pmDestroyed, pmActionAfterClose,
                   netVisible, netBadFocusOrLeak,
                   brTimerRunning, brDestroyed, brTimerAfterDestroy>>

NetworkClosePopup ==
    /\ netVisible
    /\ netVisible' = FALSE
    /\ IF FixNetworkPopupResetGuard
       THEN /\ netExpanded' = FALSE
            /\ netPasswordSet' = FALSE
            /\ UNCHANGED <<netBadFocusOrLeak>>
       ELSE /\ netBadFocusOrLeak' = (netBadFocusOrLeak \/ netPasswordSet)
            /\ UNCHANGED <<netExpanded, netPasswordSet>>
    /\ UNCHANGED <<pmVisible, pmFadeOutRunning, pmPendingAction, pmDestroyed, pmActionAfterClose,
                   netFocusPending,
                   brTimerRunning, brDestroyed, brTimerAfterDestroy>>

NetworkRunFocusInput ==
    /\ netFocusPending
    /\ netFocusPending' = FALSE
    /\ IF FixNetworkPopupResetGuard
       THEN UNCHANGED <<netBadFocusOrLeak>>
       ELSE netBadFocusOrLeak' = (netBadFocusOrLeak \/ (~netVisible /\ netExpanded))
    /\ UNCHANGED <<pmVisible, pmFadeOutRunning, pmPendingAction, pmDestroyed, pmActionAfterClose,
                   netVisible, netExpanded, netPasswordSet,
                   brTimerRunning, brDestroyed, brTimerAfterDestroy>>

\* ---- Brightness timer actions ----

BrightnessDestroy ==
    /\ ~brDestroyed
    /\ brDestroyed' = TRUE
    /\ brTimerRunning' = IF FixBrightnessTimerStop THEN FALSE ELSE brTimerRunning
    /\ UNCHANGED <<pmVisible, pmFadeOutRunning, pmPendingAction, pmDestroyed, pmActionAfterClose,
                   netVisible, netExpanded, netPasswordSet, netFocusPending, netBadFocusOrLeak,
                   brTimerAfterDestroy>>

BrightnessTimerFire ==
    /\ brTimerRunning
    /\ brTimerRunning' = FALSE
    /\ brTimerAfterDestroy' = (brTimerAfterDestroy \/ brDestroyed)
    /\ UNCHANGED <<pmVisible, pmFadeOutRunning, pmPendingAction, pmDestroyed, pmActionAfterClose,
                   netVisible, netExpanded, netPasswordSet, netFocusPending, netBadFocusOrLeak,
                   brDestroyed>>

Quiescent ==
    /\ ~pmVisible /\ ~pmFadeOutRunning
    /\ ~netVisible /\ ~netFocusPending
    /\ brDestroyed /\ ~brTimerRunning
    /\ UNCHANGED vars

Next ==
    \/ PowerMenuPickAction
    \/ PowerMenuExternalCloseOrDestroy
    \/ PowerMenuFadeOutFinish
    \/ NetworkExpandAndTypePassword
    \/ NetworkClosePopup
    \/ NetworkRunFocusInput
    \/ BrightnessDestroy
    \/ BrightnessTimerFire
    \/ Quiescent

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(PowerMenuFadeOutFinish)
    /\ WF_vars(NetworkRunFocusInput)
    /\ WF_vars(BrightnessTimerFire)

TypeOK ==
    /\ pmVisible \in BOOLEAN /\ pmFadeOutRunning \in BOOLEAN /\ pmPendingAction \in BOOLEAN
    /\ pmDestroyed \in BOOLEAN /\ pmActionAfterClose \in BOOLEAN
    /\ netVisible \in BOOLEAN /\ netExpanded \in BOOLEAN /\ netPasswordSet \in BOOLEAN
    /\ netFocusPending \in BOOLEAN /\ netBadFocusOrLeak \in BOOLEAN
    /\ brTimerRunning \in BOOLEAN /\ brDestroyed \in BOOLEAN /\ brTimerAfterDestroy \in BOOLEAN

InvNoPowerActionAfterClose == ~pmActionAfterClose
InvNoNetworkPasswordLeakOrHiddenFocus == ~netBadFocusOrLeak /\ (~netVisible => ~netPasswordSet)
InvNoBrightnessTimerAfterDestroy == ~brTimerAfterDestroy

LivenessPowerMenuFadeOutCompletes == [](pmFadeOutRunning => <> ~pmFadeOutRunning)
LivenessNetworkFocusDrains == [](netFocusPending => <> ~netFocusPending)
LivenessBrightnessTimerDrains == [](brTimerRunning => <> ~brTimerRunning)

=============================================================================
