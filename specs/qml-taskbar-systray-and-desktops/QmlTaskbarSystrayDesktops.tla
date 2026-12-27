--------------------- MODULE QmlTaskbarSystrayDesktops ---------------------
(*
  REFINEMENT MAPPING
  ==================
  Subsystem: qml-taskbar-systray-and-desktops
  Source files & line anchors:
    - TaskbarPreview destruction & peek timer guards:
        src/core/qml/Yasb/Widgets/Taskbar/TaskbarPreview.qml:64-83   (hiding, _destroyed, Component.onDestruction stops timers)
        src/core/qml/Yasb/Widgets/Taskbar/TaskbarPreview.qml:166-200 (dismiss() stops timers, sets hiding, starts hideFallback)
        src/core/qml/Yasb/Widgets/Taskbar/TaskbarPreview.qml:205-248 (peekCard guards hiding/_destroyed; bounded peekRetry; stopPeek)
        src/core/qml/Yasb/Widgets/Taskbar/TaskbarPreview.qml:290-331 (peekOff, peekRetry, hideFallback Timer definitions)
        src/core/qml/Yasb/Widgets/Taskbar/TaskbarPreview.qml:637-639 (card Component.onDestruction calls peekCard(hwnd, false))
    - WindowSwitcher closing guard:
        src/core/qml/Yasb/Widgets/WindowSwitcher/WindowSwitcher.qml:99-109  (Qt.callLater(switcher.switchIfReleased))
        src/core/qml/Yasb/Widgets/WindowSwitcher/WindowSwitcher.qml:138-139 (switchIfReleased checks popup.visible && !popup.closing)
    - Taskbar & KomorebiWorkspaces timer teardown:
        src/core/qml/Yasb/Widgets/Taskbar/Taskbar.qml:353-364                       (Component.onDestruction stops leaveTimer/fileTimer, dismisses preview)
        src/core/qml/Yasb/Widgets/KomorebiWorkspaces/KomorebiWorkspaces.qml:149-157 (Component.onDestruction stops switchTimeout)

  Variables -> implementation state:
    prevVisible, prevHiding, prevPeeking, prevDestroyed -> TaskbarPreview window/state flags
    prevPeekOffTimer, prevPeekRetryTimer, prevHideFallbackTimer -> peekOff/peekRetry/hideFallback Timer.running
    prevCallbackState   -> outcome of last preview timer callback ("Idle"|"Delivered"|"AfterDestroy")
    swOpen, swClosing   -> WindowSwitcher BackdropPopup visible/closing
    swHoldMods          -> holdModifiers currently held
    swCallLaterPending  -> queued Qt.callLater(switchIfReleased)
    swSwitchedWhileClosing -> switch executed while popup.closing
    tbTimerRunning, tbDestroyed, tbTimerFiredAfterDestroy -> Taskbar/Komorebi timer teardown state

  Tests verifying modeled invariants:
    - tests/qml/test_did_qml_stateful_fixes.py (test_windows_desktops_owner_bar_bar_hide_destruction_field_menu_and_area, test_systray_owner_bar_bar_hide_and_save_state_on_destruction)
    - tests/qml/test_check_a_e01ca820_fixes.py (test_taskbar_menu_and_power_menu_expose_owner_bar)
    - tests/fv/test_qml_taskbar_systray_and_desktops_fv.py

  Boundary assumptions:
    - Qt GUI thread executes QML handlers, Timer.onTriggered, and Qt.callLater callbacks atomically.
    - DWM peek clear may fail during dismiss(), leaving peeking active and arming peekRetry.
*)
EXTENDS Integers

CONSTANTS
    FixPreviewDestruction,     \* QMLTASK-001: TaskbarPreview Component.onDestruction stops all timers, hides, clears peek without arming retries
    FixPeekCardDismissGuard,   \* QMLTASK-002: peekCard(hwnd, false) during dismiss/hiding/destroyed does not re-arm peekOff
    FixSwitcherClosingGuard,   \* QMLTASK-003: WindowSwitcher.switchIfReleased checks popup.visible /\ ~popup.closing
    FixTaskbarTimerTeardown    \* QMLTASK-004: Taskbar & KomorebiWorkspaces stop timers on destruction / bar hide

VARIABLES
    \* TaskbarPreview state
    prevVisible,
    prevHiding,
    prevPeeking,
    prevPeekOffTimer,
    prevPeekRetryTimer,
    prevHideFallbackTimer,
    prevDestroyed,
    prevCallbackState,         \* "Idle" | "Delivered" | "AfterDestroy"

    \* WindowSwitcher state
    swOpen,
    swClosing,
    swHoldMods,
    swCallLaterPending,
    swSwitchedWhileClosing,

    \* Taskbar/Komorebi timer teardown state
    tbTimerRunning,
    tbDestroyed,
    tbTimerFiredAfterDestroy

vars == <<
    prevVisible, prevHiding, prevPeeking, prevPeekOffTimer, prevPeekRetryTimer,
    prevHideFallbackTimer, prevDestroyed, prevCallbackState,
    swOpen, swClosing, swHoldMods, swCallLaterPending, swSwitchedWhileClosing,
    tbTimerRunning, tbDestroyed, tbTimerFiredAfterDestroy
>>

Init ==
    /\ prevVisible = FALSE
    /\ prevHiding = FALSE
    /\ prevPeeking = FALSE
    /\ prevPeekOffTimer = FALSE
    /\ prevPeekRetryTimer = FALSE
    /\ prevHideFallbackTimer = FALSE
    /\ prevDestroyed = FALSE
    /\ prevCallbackState = "Idle"
    /\ swOpen = FALSE
    /\ swClosing = FALSE
    /\ swHoldMods = FALSE
    /\ swCallLaterPending = FALSE
    /\ swSwitchedWhileClosing = FALSE
    /\ tbTimerRunning = FALSE
    /\ tbDestroyed = FALSE
    /\ tbTimerFiredAfterDestroy = FALSE

\* ---- TaskbarPreview actions ----

PreviewShow ==
    /\ ~prevDestroyed
    /\ ~prevVisible
    /\ prevVisible' = TRUE
    /\ prevHiding' = FALSE
    /\ UNCHANGED <<prevPeeking, prevPeekOffTimer, prevPeekRetryTimer, prevHideFallbackTimer,
                   prevDestroyed, prevCallbackState,
                   swOpen, swClosing, swHoldMods, swCallLaterPending, swSwitchedWhileClosing,
                   tbTimerRunning, tbDestroyed, tbTimerFiredAfterDestroy>>

PreviewStartPeek ==
    /\ ~prevDestroyed
    /\ prevVisible
    /\ ~prevHiding
    /\ ~prevPeeking
    /\ prevPeeking' = TRUE
    /\ UNCHANGED <<prevVisible, prevHiding, prevPeekOffTimer, prevPeekRetryTimer, prevHideFallbackTimer,
                   prevDestroyed, prevCallbackState,
                   swOpen, swClosing, swHoldMods, swCallLaterPending, swSwitchedWhileClosing,
                   tbTimerRunning, tbDestroyed, tbTimerFiredAfterDestroy>>

\* Models dismiss(): stopPeek() may fail DWM call (leaving prevPeeking=TRUE and arming peekRetry),
\* then setCards("") destroys cards whose Component.onDestruction calls peekCard(hwnd, FALSE)
PreviewDismissWithDwmFail ==
    /\ ~prevDestroyed
    /\ prevVisible
    /\ ~prevHiding
    /\ prevPeeking
    /\ prevHiding' = TRUE
    /\ prevHideFallbackTimer' = TRUE
    /\ prevPeekRetryTimer' = TRUE
    /\ prevPeekOffTimer' = IF FixPeekCardDismissGuard THEN FALSE ELSE TRUE
    /\ UNCHANGED <<prevVisible, prevPeeking, prevDestroyed, prevCallbackState,
                   swOpen, swClosing, swHoldMods, swCallLaterPending, swSwitchedWhileClosing,
                   tbTimerRunning, tbDestroyed, tbTimerFiredAfterDestroy>>

PreviewFinishHiding ==
    /\ prevHideFallbackTimer
    /\ prevHideFallbackTimer' = FALSE
    /\ IF prevDestroyed
       THEN /\ prevCallbackState' = "AfterDestroy"
            /\ UNCHANGED <<prevVisible, prevHiding>>
       ELSE /\ prevVisible' = FALSE
            /\ prevHiding' = FALSE
            /\ prevCallbackState' = "Delivered"
    /\ UNCHANGED <<prevPeeking, prevPeekOffTimer, prevPeekRetryTimer,
                   prevDestroyed,
                   swOpen, swClosing, swHoldMods, swCallLaterPending, swSwitchedWhileClosing,
                   tbTimerRunning, tbDestroyed, tbTimerFiredAfterDestroy>>

PreviewPeekRetryFire ==
    /\ prevPeekRetryTimer
    /\ prevPeekRetryTimer' = FALSE
    /\ IF prevDestroyed
       THEN /\ prevCallbackState' = "AfterDestroy"
            /\ UNCHANGED <<prevPeeking>>
       ELSE /\ prevPeeking' = FALSE
            /\ prevCallbackState' = "Delivered"
    /\ UNCHANGED <<prevVisible, prevHiding, prevPeekOffTimer, prevHideFallbackTimer,
                   prevDestroyed,
                   swOpen, swClosing, swHoldMods, swCallLaterPending, swSwitchedWhileClosing,
                   tbTimerRunning, tbDestroyed, tbTimerFiredAfterDestroy>>

PreviewDestroy ==
    /\ ~prevDestroyed
    /\ prevDestroyed' = TRUE
    /\ IF FixPreviewDestruction
       THEN /\ prevVisible' = FALSE
            /\ prevHiding' = FALSE
            /\ prevPeeking' = FALSE
            /\ prevPeekOffTimer' = FALSE
            /\ prevPeekRetryTimer' = FALSE
            /\ prevHideFallbackTimer' = FALSE
       ELSE \* Unfixed: Taskbar calls dismiss() on destruction which leaves hideFallback/peekRetry armed
            /\ prevHiding' = IF prevVisible THEN TRUE ELSE prevHiding
            /\ prevHideFallbackTimer' = IF prevVisible THEN TRUE ELSE prevHideFallbackTimer
            /\ prevPeekRetryTimer' = IF prevPeeking THEN TRUE ELSE prevPeekRetryTimer
            /\ UNCHANGED <<prevVisible, prevPeeking, prevPeekOffTimer>>
    /\ UNCHANGED <<prevCallbackState,
                   swOpen, swClosing, swHoldMods, swCallLaterPending, swSwitchedWhileClosing,
                   tbTimerRunning, tbDestroyed, tbTimerFiredAfterDestroy>>

\* ---- WindowSwitcher actions ----

SwitcherOpenWithHold ==
    /\ ~swOpen
    /\ swOpen' = TRUE
    /\ swClosing' = FALSE
    /\ swHoldMods' = TRUE
    /\ swCallLaterPending' = TRUE
    /\ UNCHANGED <<prevVisible, prevHiding, prevPeeking, prevPeekOffTimer, prevPeekRetryTimer,
                   prevHideFallbackTimer, prevDestroyed, prevCallbackState,
                   swSwitchedWhileClosing,
                   tbTimerRunning, tbDestroyed, tbTimerFiredAfterDestroy>>

SwitcherCancelClose ==
    /\ swOpen
    /\ ~swClosing
    /\ swClosing' = TRUE
    /\ UNCHANGED <<prevVisible, prevHiding, prevPeeking, prevPeekOffTimer, prevPeekRetryTimer,
                   prevHideFallbackTimer, prevDestroyed, prevCallbackState,
                   swOpen, swHoldMods, swCallLaterPending, swSwitchedWhileClosing,
                   tbTimerRunning, tbDestroyed, tbTimerFiredAfterDestroy>>

SwitcherRunIfReleased ==
    /\ swCallLaterPending
    /\ swCallLaterPending' = FALSE
    /\ IF FixSwitcherClosingGuard
       THEN IF swOpen /\ ~swClosing /\ swHoldMods
            THEN /\ swHoldMods' = FALSE
                 /\ swClosing' = TRUE
                 /\ UNCHANGED <<swSwitchedWhileClosing>>
            ELSE UNCHANGED <<swHoldMods, swClosing, swSwitchedWhileClosing>>
       ELSE IF swHoldMods
            THEN /\ swHoldMods' = FALSE
                 /\ swSwitchedWhileClosing' = (swSwitchedWhileClosing \/ swClosing)
                 /\ UNCHANGED <<swClosing>>
            ELSE UNCHANGED <<swHoldMods, swClosing, swSwitchedWhileClosing>>
    /\ UNCHANGED <<prevVisible, prevHiding, prevPeeking, prevPeekOffTimer, prevPeekRetryTimer,
                   prevHideFallbackTimer, prevDestroyed, prevCallbackState,
                   swOpen,
                   tbTimerRunning, tbDestroyed, tbTimerFiredAfterDestroy>>

SwitcherFinishClose ==
    /\ swOpen
    /\ swClosing
    /\ swOpen' = FALSE
    /\ swClosing' = FALSE
    /\ swHoldMods' = FALSE
    /\ UNCHANGED <<prevVisible, prevHiding, prevPeeking, prevPeekOffTimer, prevPeekRetryTimer,
                   prevHideFallbackTimer, prevDestroyed, prevCallbackState,
                   swCallLaterPending, swSwitchedWhileClosing,
                   tbTimerRunning, tbDestroyed, tbTimerFiredAfterDestroy>>

\* ---- Taskbar / Komorebi timer teardown actions ----

TaskbarStartTimer ==
    /\ ~tbDestroyed
    /\ ~tbTimerRunning
    /\ tbTimerRunning' = TRUE
    /\ UNCHANGED <<prevVisible, prevHiding, prevPeeking, prevPeekOffTimer, prevPeekRetryTimer,
                   prevHideFallbackTimer, prevDestroyed, prevCallbackState,
                   swOpen, swClosing, swHoldMods, swCallLaterPending, swSwitchedWhileClosing,
                   tbDestroyed, tbTimerFiredAfterDestroy>>

TaskbarDestroy ==
    /\ ~tbDestroyed
    /\ tbDestroyed' = TRUE
    /\ tbTimerRunning' = IF FixTaskbarTimerTeardown THEN FALSE ELSE tbTimerRunning
    /\ UNCHANGED <<prevVisible, prevHiding, prevPeeking, prevPeekOffTimer, prevPeekRetryTimer,
                   prevHideFallbackTimer, prevDestroyed, prevCallbackState,
                   swOpen, swClosing, swHoldMods, swCallLaterPending, swSwitchedWhileClosing,
                   tbTimerFiredAfterDestroy>>

TaskbarTimerFire ==
    /\ tbTimerRunning
    /\ tbTimerRunning' = FALSE
    /\ tbTimerFiredAfterDestroy' = (tbTimerFiredAfterDestroy \/ tbDestroyed)
    /\ UNCHANGED <<prevVisible, prevHiding, prevPeeking, prevPeekOffTimer, prevPeekRetryTimer,
                   prevHideFallbackTimer, prevDestroyed, prevCallbackState,
                   swOpen, swClosing, swHoldMods, swCallLaterPending, swSwitchedWhileClosing,
                   tbDestroyed>>

Quiescent ==
    /\ prevDestroyed /\ ~prevHideFallbackTimer /\ ~prevPeekRetryTimer /\ ~prevPeekOffTimer
    /\ ~swOpen /\ ~swCallLaterPending
    /\ tbDestroyed /\ ~tbTimerRunning
    /\ UNCHANGED vars

Next ==
    \/ PreviewShow
    \/ PreviewStartPeek
    \/ PreviewDismissWithDwmFail
    \/ PreviewFinishHiding
    \/ PreviewPeekRetryFire
    \/ PreviewDestroy
    \/ SwitcherOpenWithHold
    \/ SwitcherCancelClose
    \/ SwitcherRunIfReleased
    \/ SwitcherFinishClose
    \/ TaskbarStartTimer
    \/ TaskbarDestroy
    \/ TaskbarTimerFire
    \/ Quiescent

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(PreviewFinishHiding)
    /\ WF_vars(PreviewPeekRetryFire)
    /\ WF_vars(SwitcherRunIfReleased)
    /\ WF_vars(SwitcherFinishClose)
    /\ WF_vars(TaskbarTimerFire)

TypeOK ==
    /\ prevVisible \in BOOLEAN /\ prevHiding \in BOOLEAN /\ prevPeeking \in BOOLEAN
    /\ prevPeekOffTimer \in BOOLEAN /\ prevPeekRetryTimer \in BOOLEAN /\ prevHideFallbackTimer \in BOOLEAN
    /\ prevDestroyed \in BOOLEAN /\ prevCallbackState \in {"Idle", "Delivered", "AfterDestroy"}
    /\ swOpen \in BOOLEAN /\ swClosing \in BOOLEAN /\ swHoldMods \in BOOLEAN
    /\ swCallLaterPending \in BOOLEAN /\ swSwitchedWhileClosing \in BOOLEAN
    /\ tbTimerRunning \in BOOLEAN /\ tbDestroyed \in BOOLEAN /\ tbTimerFiredAfterDestroy \in BOOLEAN

InvNoPreviewCallbackAfterDestroy ==
    /\ prevCallbackState /= "AfterDestroy"
    /\ prevDestroyed => (~prevHideFallbackTimer /\ ~prevPeekRetryTimer)
InvNoPeekOffDuringDismiss == ~(prevHiding /\ prevPeekOffTimer)
InvNoSwitchWhileClosing == ~swSwitchedWhileClosing
InvNoTaskbarTimerAfterDestroy == ~tbTimerFiredAfterDestroy

LivenessPreviewHideCompletes == [](prevHideFallbackTimer => <> ~prevHideFallbackTimer)
LivenessPreviewPeekRetryDrains == [](prevPeekRetryTimer => <> ~prevPeekRetryTimer)
LivenessSwitcherCallLaterDrains == [](swCallLaterPending => <> ~swCallLaterPending)
LivenessSwitcherCloses == [](swClosing => <> ~swOpen)
LivenessTaskbarTimerDrains == [](tbTimerRunning => <> ~tbTimerRunning)

=============================================================================
