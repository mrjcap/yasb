----------------------- MODULE QmlBarBackdropPopups -----------------------
(*
  REFINEMENT MAPPING
  ==================
  Subsystem: qml-bar-and-backdrop-popups
  Source files & line anchors:
    - BackdropPopup lifecycle & epoch fencing:
        src/core/qml/Yasb/Common/BackdropPopup.qml:33-38   (closing, opening, openEpoch, _destroyed)
        src/core/qml/Yasb/Common/BackdropPopup.qml:152-162 (activationTimer.onTriggered guard)
        src/core/qml/Yasb/Common/BackdropPopup.qml:165-185 (open() bumps openEpoch, Qt.callLater(finishOpening, epoch))
        src/core/qml/Yasb/Common/BackdropPopup.qml:188-196 (finishOpening checks _destroyed, epoch, closing, visible)
        src/core/qml/Yasb/Common/BackdropPopup.qml:202-215 (close() clears opening, bumps openEpoch, sets closing)
        src/core/qml/Yasb/Common/BackdropPopup.qml:227-236 (hide/Component.onDestruction sets _destroyed, bumps openEpoch)
        src/core/qml/Yasb/Common/BackdropPopup.qml:325-340 (exit animation onFinished / post-destroy guard)
    - UpdateWindow installing close guard:
        src/core/qml/Yasb/Common/UpdateWindow.qml:29-34    (onClosing blocks close when updater.state == "installing")
        src/core/qml/Yasb/Common/UpdateWindow.qml:106-114  (Close button & Escape disabled while installing)
    - MarkdownView deferred show destroy guard:
        src/core/qml/Yasb/Common/MarkdownView.qml:9,25-27  (_destroyed guard before Markdown.show)
        src/core/qml/Yasb/Common/MarkdownView.qml:52-57    (Component.onDestruction sets _destroyed; Qt.callLater(view.show))

  Variables -> implementation state:
    popVisible, popActive, popOpening, popClosing, popDestroyed -> BackdropPopup window/property flags
    popLostFocus            -> loss of focus observed while opening == true
    popTimerRunning         -> activationTimer.running
    popExitRunning          -> exit animation running
    popEpoch                -> BackdropPopup.openEpoch (bounded to MaxEpoch for model checking)
    pendingFinishEpoch      -> epoch captured by Qt.callLater(finishOpening, epoch); 0 means none queued
    popCallbackState        -> outcome of last dispatched popup callback ("Idle"|"Delivered"|"Suppressed"|"AfterDestroy")
    updState, updClosed     -> updater.state ("ready"|"downloading"|"installing") & window closed state
    mdPendingShow           -> queued Qt.callLater(view.show)
    mdDestroyed             -> MarkdownView._destroyed
    mdShowStatus            -> outcome of last queued MarkdownView.show ("Idle"|"Shown"|"SkippedDestroyed"|"ShownAfterDestroy")

  Tests verifying modeled invariants:
    - tests/bar/test_qml_bridge_popups_fixes.py (test_backdrop_popup_finish_opening_closes_when_unfocused_and_hide_stops_animations)
    - tests/qml/test_check_a_e01ca820_fixes.py (test_detail_page_and_backdrop_popup_bound_call_later_survive_destroy)
    - tests/fv/test_qml_bar_and_backdrop_popups_fv.py

  Boundary assumptions:
    - Qt GUI thread executes QML slots, Timer.onTriggered, exit onFinished, and Qt.callLater sequentially (atomic steps).
    - External updater download completes eventually unless the window is closed first.
    - MaxEpoch = 3 bounds repeated reopen cycles while exploring open/close/destroy interleavings.
*)
EXTENDS Integers

CONSTANTS
    FixOpenEpochAndClose,     \* QMLBAR-001: BackdropPopup.close() clears opening & bumps openEpoch; finishOpening checks epoch & closing
    FixPopupDestruction,      \* QMLBAR-002: BackdropPopup Component.onDestruction stops timer/animations, hides window, marks destroyed
    FixUpdateInstallingClose, \* QMLBAR-003: UpdateWindow Escape & onClosing blocked while updater.state == "installing"
    FixMarkdownDestroyGuard   \* QMLBAR-004: MarkdownView guards queued Qt.callLater(show) after Component.onDestruction

VARIABLES
    \* BackdropPopup state
    popVisible,
    popActive,
    popOpening,
    popClosing,
    popLostFocus,
    popTimerRunning,
    popExitRunning,
    popEpoch,
    pendingFinishEpoch,       \* 0 if none, else epoch of queued Qt.callLater(finishOpening)
    popDestroyed,
    staleFinishRan,
    popCallbackState,         \* "Idle" | "Delivered" | "Suppressed" | "AfterDestroy"

    \* UpdateWindow state
    updState,                 \* "ready" | "downloading" | "installing"
    updClosed,

    \* MarkdownView state
    mdPendingShow,
    mdDestroyed,
    mdShowStatus              \* "Idle" | "Shown" | "SkippedDestroyed" | "ShownAfterDestroy"

vars == <<
    popVisible, popActive, popOpening, popClosing, popLostFocus,
    popTimerRunning, popExitRunning, popEpoch, pendingFinishEpoch,
    popDestroyed, staleFinishRan, popCallbackState,
    updState, updClosed,
    mdPendingShow, mdDestroyed, mdShowStatus
>>

MaxEpoch == 3

Init ==
    /\ popVisible = FALSE
    /\ popActive = FALSE
    /\ popOpening = FALSE
    /\ popClosing = FALSE
    /\ popLostFocus = FALSE
    /\ popTimerRunning = FALSE
    /\ popExitRunning = FALSE
    /\ popEpoch = 1
    /\ pendingFinishEpoch = 0
    /\ popDestroyed = FALSE
    /\ staleFinishRan = FALSE
    /\ popCallbackState = "Idle"
    /\ updState = "ready"
    /\ updClosed = FALSE
    /\ mdPendingShow = FALSE
    /\ mdDestroyed = FALSE
    /\ mdShowStatus = "Idle"

\* ---- BackdropPopup actions ----

PopupOpen ==
    /\ ~popDestroyed
    /\ popEpoch < MaxEpoch
    /\ popVisible' = TRUE
    /\ popActive' = FALSE
    /\ popOpening' = TRUE
    /\ popClosing' = FALSE
    /\ popLostFocus' = FALSE
    /\ popTimerRunning' = FALSE
    /\ popExitRunning' = FALSE
    /\ IF FixOpenEpochAndClose
       THEN /\ popEpoch' = popEpoch + 1
            /\ pendingFinishEpoch' = popEpoch + 1
       ELSE /\ popEpoch' = popEpoch + 1
            \* Without epoch fencing, an already-queued finishOpening keeps its old epoch
            /\ pendingFinishEpoch' = IF pendingFinishEpoch = 0 THEN popEpoch + 1 ELSE pendingFinishEpoch
    /\ UNCHANGED <<popDestroyed, staleFinishRan, popCallbackState,
                   updState, updClosed,
                   mdPendingShow, mdDestroyed, mdShowStatus>>

PopupGainFocus ==
    /\ ~popDestroyed
    /\ popVisible
    /\ ~popActive
    /\ popActive' = TRUE
    /\ popLostFocus' = FALSE
    /\ popTimerRunning' = FALSE
    /\ UNCHANGED <<popVisible, popOpening, popClosing, popExitRunning, popEpoch, pendingFinishEpoch,
                   popDestroyed, staleFinishRan, popCallbackState,
                   updState, updClosed,
                   mdPendingShow, mdDestroyed, mdShowStatus>>

PopupLoseFocus ==
    /\ ~popDestroyed
    /\ popVisible
    /\ popActive
    /\ popActive' = FALSE
    /\ popLostFocus' = IF popOpening THEN TRUE ELSE popLostFocus
    /\ UNCHANGED <<popVisible, popOpening, popClosing, popTimerRunning, popExitRunning, popEpoch, pendingFinishEpoch,
                   popDestroyed, staleFinishRan, popCallbackState,
                   updState, updClosed,
                   mdPendingShow, mdDestroyed, mdShowStatus>>

PopupCloseWithExit ==
    /\ ~popDestroyed
    /\ popVisible
    /\ ~popClosing
    /\ popEpoch < MaxEpoch
    /\ popTimerRunning' = FALSE
    /\ popLostFocus' = FALSE
    /\ popClosing' = TRUE
    /\ popExitRunning' = TRUE
    /\ IF FixOpenEpochAndClose
       THEN /\ popOpening' = FALSE
            /\ popEpoch' = popEpoch + 1
       ELSE /\ popOpening' = popOpening
            /\ popEpoch' = popEpoch
    /\ UNCHANGED <<popVisible, popActive, pendingFinishEpoch,
                   popDestroyed, staleFinishRan, popCallbackState,
                   updState, updClosed,
                   mdPendingShow, mdDestroyed, mdShowStatus>>

PopupFinishOpening ==
    /\ pendingFinishEpoch > 0
    /\ pendingFinishEpoch' = 0
    /\ IF popDestroyed
       THEN /\ IF FixPopupDestruction
               THEN /\ popCallbackState' = "Suppressed"
                    /\ UNCHANGED <<popVisible, popActive, popOpening, popClosing, popLostFocus,
                                   popTimerRunning, popExitRunning, popEpoch, popDestroyed, staleFinishRan>>
               ELSE /\ popCallbackState' = "AfterDestroy"
                    /\ UNCHANGED <<popVisible, popActive, popOpening, popClosing, popLostFocus,
                                   popTimerRunning, popExitRunning, popEpoch, popDestroyed, staleFinishRan>>
       ELSE IF FixOpenEpochAndClose
            THEN IF pendingFinishEpoch # popEpoch \/ popClosing \/ ~popVisible
                 THEN /\ popCallbackState' = "Suppressed"
                      /\ UNCHANGED <<popVisible, popActive, popOpening, popClosing, popLostFocus,
                                     popTimerRunning, popExitRunning, popEpoch, popDestroyed, staleFinishRan>>
                 ELSE /\ popOpening' = FALSE
                      /\ popCallbackState' = "Delivered"
                      /\ IF popActive
                         THEN UNCHANGED <<popVisible, popActive, popClosing, popLostFocus,
                                          popTimerRunning, popExitRunning, popEpoch, popDestroyed, staleFinishRan>>
                         ELSE IF popLostFocus
                              THEN /\ popLostFocus' = FALSE
                                   /\ popClosing' = TRUE
                                   /\ popExitRunning' = TRUE
                                   /\ popTimerRunning' = FALSE
                                   /\ UNCHANGED <<popVisible, popActive, popEpoch, popDestroyed, staleFinishRan>>
                              ELSE /\ popTimerRunning' = TRUE
                                   /\ UNCHANGED <<popVisible, popActive, popClosing, popLostFocus,
                                                  popExitRunning, popEpoch, popDestroyed, staleFinishRan>>
            ELSE \* Unfixed: runs even if closing=TRUE or epoch superseded
                 /\ popOpening' = FALSE
                 /\ popCallbackState' = "Delivered"
                 /\ staleFinishRan' = (staleFinishRan \/ popClosing \/ (pendingFinishEpoch # popEpoch))
                 /\ IF ~popVisible \/ popActive
                    THEN UNCHANGED <<popVisible, popActive, popClosing, popLostFocus,
                                     popTimerRunning, popExitRunning, popEpoch, popDestroyed>>
                    ELSE IF popLostFocus
                         THEN /\ popLostFocus' = FALSE
                              /\ popTimerRunning' = FALSE
                              /\ UNCHANGED <<popVisible, popActive, popClosing, popExitRunning, popEpoch, popDestroyed>>
                         ELSE /\ popTimerRunning' = TRUE
                              /\ UNCHANGED <<popVisible, popActive, popClosing, popLostFocus,
                                             popExitRunning, popEpoch, popDestroyed>>
    /\ UNCHANGED <<updState, updClosed,
                   mdPendingShow, mdDestroyed, mdShowStatus>>

PopupActivationTimerFire ==
    /\ popTimerRunning
    /\ popTimerRunning' = FALSE
    /\ IF popDestroyed
       THEN /\ popCallbackState' = "AfterDestroy"
            /\ UNCHANGED <<popVisible, popActive, popOpening, popClosing, popLostFocus,
                           popExitRunning, popEpoch, pendingFinishEpoch, popDestroyed, staleFinishRan>>
       ELSE IF popVisible /\ ~popActive /\ ~popOpening /\ ~popClosing
            THEN /\ popClosing' = TRUE
                 /\ popExitRunning' = TRUE
                 /\ popCallbackState' = "Delivered"
                 /\ UNCHANGED <<popVisible, popActive, popOpening, popLostFocus,
                                popEpoch, pendingFinishEpoch, popDestroyed, staleFinishRan>>
            ELSE /\ popCallbackState' = "Suppressed"
                 /\ UNCHANGED <<popVisible, popActive, popOpening, popClosing, popLostFocus,
                                popExitRunning, popEpoch, pendingFinishEpoch, popDestroyed, staleFinishRan>>
    /\ UNCHANGED <<updState, updClosed,
                   mdPendingShow, mdDestroyed, mdShowStatus>>

PopupExitFinished ==
    /\ popExitRunning
    /\ popExitRunning' = FALSE
    /\ IF popDestroyed
       THEN /\ popCallbackState' = "AfterDestroy"
            /\ UNCHANGED <<popVisible, popActive, popOpening, popClosing, popLostFocus,
                           popTimerRunning, popEpoch, pendingFinishEpoch, popDestroyed, staleFinishRan>>
       ELSE /\ popVisible' = FALSE
            /\ popActive' = FALSE
            /\ popClosing' = FALSE
            /\ popCallbackState' = "Delivered"
            /\ UNCHANGED <<popOpening, popLostFocus, popTimerRunning, popEpoch, pendingFinishEpoch,
                           popDestroyed, staleFinishRan>>
    /\ UNCHANGED <<updState, updClosed,
                   mdPendingShow, mdDestroyed, mdShowStatus>>

PopupDestroy ==
    /\ ~popDestroyed
    /\ popDestroyed' = TRUE
    /\ IF FixPopupDestruction
       THEN /\ popTimerRunning' = FALSE
            /\ popExitRunning' = FALSE
            /\ popVisible' = FALSE
            /\ popActive' = FALSE
            /\ popOpening' = FALSE
            /\ popClosing' = FALSE
            /\ popLostFocus' = FALSE
            /\ popEpoch' = popEpoch + 1
       ELSE UNCHANGED <<popVisible, popActive, popOpening, popClosing, popLostFocus,
                        popTimerRunning, popExitRunning, popEpoch>>
    /\ UNCHANGED <<pendingFinishEpoch, staleFinishRan, popCallbackState,
                   updState, updClosed,
                   mdPendingShow, mdDestroyed, mdShowStatus>>

\* ---- UpdateWindow actions ----

UpdateStartDownload ==
    /\ ~updClosed
    /\ updState = "ready"
    /\ updState' = "downloading"
    /\ UNCHANGED <<popVisible, popActive, popOpening, popClosing, popLostFocus,
                   popTimerRunning, popExitRunning, popEpoch, pendingFinishEpoch,
                   popDestroyed, staleFinishRan, popCallbackState,
                   updClosed,
                   mdPendingShow, mdDestroyed, mdShowStatus>>

UpdateFinishDownload ==
    /\ ~updClosed
    /\ updState = "downloading"
    /\ updState' = "installing"
    /\ UNCHANGED <<popVisible, popActive, popOpening, popClosing, popLostFocus,
                   popTimerRunning, popExitRunning, popEpoch, pendingFinishEpoch,
                   popDestroyed, staleFinishRan, popCallbackState,
                   updClosed,
                   mdPendingShow, mdDestroyed, mdShowStatus>>

UpdatePressEscapeOrClose ==
    /\ ~updClosed
    /\ ~(FixUpdateInstallingClose /\ updState = "installing")
    /\ updClosed' = TRUE
    /\ UNCHANGED <<popVisible, popActive, popOpening, popClosing, popLostFocus,
                   popTimerRunning, popExitRunning, popEpoch, pendingFinishEpoch,
                   popDestroyed, staleFinishRan, popCallbackState,
                   updState,
                   mdPendingShow, mdDestroyed, mdShowStatus>>

\* ---- MarkdownView actions ----

MarkdownQueueShow ==
    /\ ~mdDestroyed
    /\ ~mdPendingShow
    /\ mdPendingShow' = TRUE
    /\ UNCHANGED <<popVisible, popActive, popOpening, popClosing, popLostFocus,
                   popTimerRunning, popExitRunning, popEpoch, pendingFinishEpoch,
                   popDestroyed, staleFinishRan, popCallbackState,
                   updState, updClosed,
                   mdDestroyed, mdShowStatus>>

MarkdownDestroy ==
    /\ ~mdDestroyed
    /\ mdDestroyed' = TRUE
    /\ UNCHANGED <<popVisible, popActive, popOpening, popClosing, popLostFocus,
                   popTimerRunning, popExitRunning, popEpoch, pendingFinishEpoch,
                   popDestroyed, staleFinishRan, popCallbackState,
                   updState, updClosed,
                   mdPendingShow, mdShowStatus>>

MarkdownRunShow ==
    /\ mdPendingShow
    /\ mdPendingShow' = FALSE
    /\ IF mdDestroyed
       THEN IF FixMarkdownDestroyGuard
            THEN mdShowStatus' = "SkippedDestroyed"
            ELSE mdShowStatus' = "ShownAfterDestroy"
       ELSE mdShowStatus' = "Shown"
    /\ UNCHANGED <<popVisible, popActive, popOpening, popClosing, popLostFocus,
                   popTimerRunning, popExitRunning, popEpoch, pendingFinishEpoch,
                   popDestroyed, staleFinishRan, popCallbackState,
                   updState, updClosed,
                   mdDestroyed>>

Quiescent ==
    /\ popDestroyed
    /\ pendingFinishEpoch = 0
    /\ ~popTimerRunning
    /\ ~popExitRunning
    /\ updClosed \/ updState = "installing"
    /\ mdDestroyed
    /\ ~mdPendingShow
    /\ UNCHANGED vars

Next ==
    \/ PopupOpen
    \/ PopupGainFocus
    \/ PopupLoseFocus
    \/ PopupCloseWithExit
    \/ PopupFinishOpening
    \/ PopupActivationTimerFire
    \/ PopupExitFinished
    \/ PopupDestroy
    \/ UpdateStartDownload
    \/ UpdateFinishDownload
    \/ UpdatePressEscapeOrClose
    \/ MarkdownQueueShow
    \/ MarkdownDestroy
    \/ MarkdownRunShow
    \/ Quiescent

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(PopupFinishOpening)
    /\ WF_vars(PopupActivationTimerFire)
    /\ WF_vars(PopupExitFinished)
    /\ WF_vars(UpdateFinishDownload)
    /\ WF_vars(MarkdownRunShow)

\* ---- Safety invariants ----

TypeOK ==
    /\ popVisible \in BOOLEAN
    /\ popActive \in BOOLEAN
    /\ popOpening \in BOOLEAN
    /\ popClosing \in BOOLEAN
    /\ popLostFocus \in BOOLEAN
    /\ popTimerRunning \in BOOLEAN
    /\ popExitRunning \in BOOLEAN
    /\ popEpoch \in 1..(MaxEpoch + 1)
    /\ pendingFinishEpoch \in 0..(MaxEpoch + 1)
    /\ popDestroyed \in BOOLEAN
    /\ staleFinishRan \in BOOLEAN
    /\ popCallbackState \in {"Idle", "Delivered", "Suppressed", "AfterDestroy"}
    /\ updState \in {"ready", "downloading", "installing"}
    /\ updClosed \in BOOLEAN
    /\ mdPendingShow \in BOOLEAN
    /\ mdDestroyed \in BOOLEAN
    /\ mdShowStatus \in {"Idle", "Shown", "SkippedDestroyed", "ShownAfterDestroy"}

InvNoStaleFinishOpening == ~staleFinishRan
InvNoPopupCallbackAfterDestroy == popCallbackState /= "AfterDestroy"
InvNoOpeningWhileClosing == ~(popOpening /\ popClosing)
InvNoTimerWhileClosing == ~(popTimerRunning /\ popClosing)
InvNoCloseWhileInstalling == ~(updClosed /\ updState = "installing")
InvNoMarkdownShowAfterDestroy == mdShowStatus /= "ShownAfterDestroy"

\* ---- Liveness properties ----

LivenessFinishOpeningDrains == [](pendingFinishEpoch > 0 => <> (pendingFinishEpoch = 0))
LivenessPopupTimerDrains == [](popTimerRunning => <> ~popTimerRunning)
LivenessPopupExitCompletes == [](popExitRunning => <> ~popExitRunning)
LivenessDownloadCompletes == [](updState = "downloading" => <> (updState = "installing" \/ updClosed))
LivenessMarkdownShowDrains == [](mdPendingShow => <> ~mdPendingShow)

=============================================================================
