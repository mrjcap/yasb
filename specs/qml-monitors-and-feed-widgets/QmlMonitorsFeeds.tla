-------------------------- MODULE QmlMonitorsFeeds --------------------------
(*
  REFINEMENT MAPPING
  ==================
  Subsystem: qml-monitors-and-feed-widgets
  Source files & line anchors:
    - Weather location picker focus guard:
        src/core/qml/Yasb/Widgets/Weather/Weather.qml:256-278 (choosing, Qt.callLater(weather.focusField), focusField checks popup.visible && popup.choosing)
        src/core/qml/Yasb/Widgets/Weather/Weather.qml:513-542 (choosing property & onVisibleChanged resets choosing = false)
    - ServerMonitor configureMonitor destroy fence:
        src/core/qml/Yasb/Widgets/ServerMonitor/ServerMonitor.qml:110-121 (_destroyed, configureMonitor checks _destroyed, Qt.callLater on Completed/Changed, onDestruction sets _destroyed = true)
    - Github age refresh timer bound to popup.visible:
        src/core/qml/Yasb/Widgets/Github/Github.qml:149     (age() timestamp formatting)
        src/core/qml/Yasb/Widgets/Github/Github.qml:181-184 (Timer running: popup.visible)

  Variables -> implementation state:
    wVisible, wChoosing, wFocusPending -> Weather popup visibility, choosing flag, queued Qt.callLater(focusField)
    wBadHiddenFocus -> focusField ran while popup was hidden
    smConfigurePending -> queued Qt.callLater(serverMonitor.configureMonitor)
    smDestroyed        -> ServerMonitor._destroyed
    smConfigState      -> outcome of last configureMonitor ("Idle"|"Configured"|"SkippedDestroyed"|"ConfiguredAfterDestroy")
    ghVisible, ghTimerRunning, ghTimerAfterHide -> Github popup visibility & age Timer.running

  Tests verifying modeled invariants:
    - tests/qml/test_did_qml_stateful_fixes.py (test_weather_closes_field_menu_guards_editor_cancels_focus_and_clamps_height, test_power_plan_and_server_monitor_clamp_height_to_screen_height)
    - tests/fv/test_qml_monitors_and_feed_widgets_fv.py

  Boundary assumptions:
    - Qt GUI thread executes QML handlers, Qt.callLater callbacks, and Timer.onTriggered atomically.
    - Timer binding `running: popup.visible` stops the timer synchronously when popup.visible flips false.
*)
EXTENDS Integers

CONSTANTS
    FixWeatherFocusGuard,        \* QMLMON-001: Weather resets choosing on hide & guards Qt.callLater(focusField) on popup.visible
    FixServerMonitorDestroyGuard,\* QMLMON-002: ServerMonitor fences configureMonitor() against _destroyed in Component.onDestruction
    GuardGithubTimerOnVisible    \* Verified existing guard: Github age timer running: popup.visible stops on popup.hide()

VARIABLES
    \* Weather location picker state
    wVisible,
    wChoosing,
    wFocusPending,
    wBadHiddenFocus,

    \* ServerMonitor configure teardown state
    smConfigurePending,
    smDestroyed,
    smConfigState,               \* "Idle" | "Configured" | "SkippedDestroyed" | "ConfiguredAfterDestroy"

    \* Github timer state (verified existing guard)
    ghVisible,
    ghTimerRunning,
    ghTimerAfterHide

vars == <<
    wVisible, wChoosing, wFocusPending, wBadHiddenFocus,
    smConfigurePending, smDestroyed, smConfigState,
    ghVisible, ghTimerRunning, ghTimerAfterHide
>>

Init ==
    /\ wVisible = TRUE
    /\ wChoosing = FALSE
    /\ wFocusPending = FALSE
    /\ wBadHiddenFocus = FALSE
    /\ smConfigurePending = FALSE
    /\ smDestroyed = FALSE
    /\ smConfigState = "Idle"
    /\ ghVisible = TRUE
    /\ ghTimerRunning = TRUE
    /\ ghTimerAfterHide = FALSE

\* ---- Weather actions ----

WeatherChooseLocation ==
    /\ wVisible
    /\ ~wChoosing
    /\ wChoosing' = TRUE
    /\ wFocusPending' = TRUE
    /\ UNCHANGED <<wVisible, wBadHiddenFocus,
                   smConfigurePending, smDestroyed, smConfigState,
                   ghVisible, ghTimerRunning, ghTimerAfterHide>>

WeatherHidePopup ==
    /\ wVisible
    /\ wVisible' = FALSE
    /\ wChoosing' = IF FixWeatherFocusGuard THEN FALSE ELSE wChoosing
    /\ UNCHANGED <<wFocusPending, wBadHiddenFocus,
                   smConfigurePending, smDestroyed, smConfigState,
                   ghVisible, ghTimerRunning, ghTimerAfterHide>>

WeatherRunQueuedFocus ==
    /\ wFocusPending
    /\ wFocusPending' = FALSE
    /\ IF FixWeatherFocusGuard
       THEN UNCHANGED <<wBadHiddenFocus>>
       ELSE wBadHiddenFocus' = (wBadHiddenFocus \/ ~wVisible)
    /\ UNCHANGED <<wVisible, wChoosing,
                   smConfigurePending, smDestroyed, smConfigState,
                   ghVisible, ghTimerRunning, ghTimerAfterHide>>

\* ---- ServerMonitor actions ----

ServerMonitorQueueConfigure ==
    /\ ~smDestroyed
    /\ ~smConfigurePending
    /\ smConfigurePending' = TRUE
    /\ UNCHANGED <<wVisible, wChoosing, wFocusPending, wBadHiddenFocus,
                   smDestroyed, smConfigState,
                   ghVisible, ghTimerRunning, ghTimerAfterHide>>

ServerMonitorDestroy ==
    /\ ~smDestroyed
    /\ smDestroyed' = TRUE
    /\ UNCHANGED <<wVisible, wChoosing, wFocusPending, wBadHiddenFocus,
                   smConfigurePending, smConfigState,
                   ghVisible, ghTimerRunning, ghTimerAfterHide>>

ServerMonitorRunConfigure ==
    /\ smConfigurePending
    /\ smConfigurePending' = FALSE
    /\ IF smDestroyed
       THEN IF FixServerMonitorDestroyGuard
            THEN smConfigState' = "SkippedDestroyed"
            ELSE smConfigState' = "ConfiguredAfterDestroy"
       ELSE smConfigState' = "Configured"
    /\ UNCHANGED <<wVisible, wChoosing, wFocusPending, wBadHiddenFocus,
                   smDestroyed,
                   ghVisible, ghTimerRunning, ghTimerAfterHide>>

\* ---- Github verified guard actions ----

GithubHidePopup ==
    /\ ghVisible
    /\ ghVisible' = FALSE
    /\ ghTimerRunning' = IF GuardGithubTimerOnVisible THEN FALSE ELSE ghTimerRunning
    /\ UNCHANGED <<wVisible, wChoosing, wFocusPending, wBadHiddenFocus,
                   smConfigurePending, smDestroyed, smConfigState,
                   ghTimerAfterHide>>

GithubTimerFire ==
    /\ ghTimerRunning
    /\ ghTimerRunning' = FALSE
    /\ ghTimerAfterHide' = (ghTimerAfterHide \/ ~ghVisible)
    /\ UNCHANGED <<wVisible, wChoosing, wFocusPending, wBadHiddenFocus,
                   smConfigurePending, smDestroyed, smConfigState,
                   ghVisible>>

Quiescent ==
    /\ ~wVisible /\ ~wFocusPending
    /\ smDestroyed /\ ~smConfigurePending
    /\ ~ghVisible /\ ~ghTimerRunning
    /\ UNCHANGED vars

Next ==
    \/ WeatherChooseLocation
    \/ WeatherHidePopup
    \/ WeatherRunQueuedFocus
    \/ ServerMonitorQueueConfigure
    \/ ServerMonitorDestroy
    \/ ServerMonitorRunConfigure
    \/ GithubHidePopup
    \/ GithubTimerFire
    \/ Quiescent

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(WeatherRunQueuedFocus)
    /\ WF_vars(ServerMonitorRunConfigure)
    /\ WF_vars(GithubTimerFire)

TypeOK ==
    /\ wVisible \in BOOLEAN /\ wChoosing \in BOOLEAN /\ wFocusPending \in BOOLEAN /\ wBadHiddenFocus \in BOOLEAN
    /\ smConfigurePending \in BOOLEAN /\ smDestroyed \in BOOLEAN
    /\ smConfigState \in {"Idle", "Configured", "SkippedDestroyed", "ConfiguredAfterDestroy"}
    /\ ghVisible \in BOOLEAN /\ ghTimerRunning \in BOOLEAN /\ ghTimerAfterHide \in BOOLEAN

InvNoWeatherFocusWhileHidden == ~wBadHiddenFocus /\ (~wVisible => ~wChoosing)
InvNoServerMonitorConfigureAfterDestroy == smConfigState /= "ConfiguredAfterDestroy"
InvNoGithubTimerAfterHide == ~ghTimerAfterHide

LivenessWeatherFocusDrains == [](wFocusPending => <> ~wFocusPending)
LivenessServerMonitorConfigureDrains == [](smConfigurePending => <> ~smConfigurePending)
LivenessGithubTimerDrains == [](ghTimerRunning => <> ~ghTimerRunning)

=============================================================================
