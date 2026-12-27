----------------------- MODULE QmlAddonsCloudSetup -----------------------
(*
  REFINEMENT MAPPING
  ==================
  Subsystem: qml-addons-cloud-and-setup
  Source files & line anchors:
    - CloudWindow searchDelay timer & sign-out/close guard:
        src/core/qml/Yasb/Cloud/CloudWindow.qml:12    (signedIn binding)
        src/core/qml/Yasb/Cloud/CloudWindow.qml:20-24 (onSearchTextChanged restarts/stops searchDelay)
        src/core/qml/Yasb/Cloud/CloudWindow.qml:48-53 (onClosing stops searchDelay & calls cloud.shutdown(); onDestruction stops searchDelay)
        src/core/qml/Yasb/Cloud/CloudWindow.qml:56-61 (searchDelay.onTriggered checks window.signedIn before cloud.search)
    - AddonPreview rest timer & motion teardown:
        src/core/qml/Yasb/Addons/AddonPreview.qml:70-82   (reset() stops rest & motion; Component.onDestruction calls reset())
        src/core/qml/Yasb/Addons/AddonPreview.qml:115-134 (rest Timer definition & trigger)
    - DetailPage copied timer reset on addon switch & destruction:
        src/core/qml/Yasb/Addons/DetailPage.qml:52-65   (onAddonChanged & Component.onDestruction stop copied timer)
        src/core/qml/Yasb/Addons/DetailPage.qml:274-285 (copied.restart() & Timer definition)

  Variables -> implementation state:
    cloudSignedIn      -> CloudWindow.signedIn
    cloudShutdown      -> cloud.shutdown() called from onClosing
    cloudSearchTimer   -> searchDelay.running
    cloudSearchState   -> outcome of last searchDelay fire ("Idle"|"Executed"|"Dropped"|"FiredInvalid")
    prevRestTimer      -> AddonPreview rest.running
    prevDestroyed      -> AddonPreview destroyed
    prevGrowAfterDestroy -> preview grow triggered after destruction
    detAddon           -> current DetailPage.addon id (1 or 2)
    detCopiedTimer     -> DetailPage copied.running
    detCopiedAddon     -> addon id for which copied indicator is armed (0 if none)
    detStaleCopiedShown -> copied indicator remained visible after switching addon

  Tests verifying modeled invariants:
    - tests/qml/test_check_a_e01ca820_fixes.py (test_addons_state_null_here_guard_and_bound_call_later, test_addons_window_dialog_guards_and_link_dialog_close_resets_checking, test_detail_page_and_backdrop_popup_bound_call_later_survive_destroy)
    - tests/fv/test_qml_addons_cloud_and_setup_fv.py

  Boundary assumptions:
    - Qt GUI thread executes QML handlers and Timer.onTriggered atomically.
    - Cloud.search() is invoked only when the user is signed in and window has not shut down.
*)
EXTENDS Integers

CONSTANTS
    FixCloudSearchTimerGuard,  \* QMLACS-001: CloudWindow stops searchDelay on close/destroy & guards on signedIn
    FixAddonPreviewTeardown,   \* QMLACS-002: AddonPreview stops rest timer & motion on reset/destruction
    FixDetailCopiedTimerReset  \* QMLACS-003: DetailPage stops copied timer on addon change & destruction

VARIABLES
    \* CloudWindow search timer state
    cloudSignedIn,
    cloudShutdown,
    cloudSearchTimer,
    cloudSearchState,          \* "Idle" | "Executed" | "Dropped" | "FiredInvalid"

    \* AddonPreview timer/animation state
    prevRestTimer,
    prevDestroyed,
    prevGrowAfterDestroy,

    \* DetailPage copied timer state
    detAddon,                  \* 1 or 2
    detCopiedTimer,
    detCopiedAddon,            \* 0 if none, else 1 or 2
    detStaleCopiedShown

vars == <<
    cloudSignedIn, cloudShutdown, cloudSearchTimer, cloudSearchState,
    prevRestTimer, prevDestroyed, prevGrowAfterDestroy,
    detAddon, detCopiedTimer, detCopiedAddon, detStaleCopiedShown
>>

Init ==
    /\ cloudSignedIn = TRUE
    /\ cloudShutdown = FALSE
    /\ cloudSearchTimer = FALSE
    /\ cloudSearchState = "Idle"
    /\ prevRestTimer = FALSE
    /\ prevDestroyed = FALSE
    /\ prevGrowAfterDestroy = FALSE
    /\ detAddon = 1
    /\ detCopiedTimer = FALSE
    /\ detCopiedAddon = 0
    /\ detStaleCopiedShown = FALSE

\* ---- CloudWindow actions ----

CloudTypeSearch ==
    /\ ~cloudShutdown
    /\ cloudSignedIn
    /\ ~cloudSearchTimer
    /\ cloudSearchTimer' = TRUE
    /\ UNCHANGED <<cloudSignedIn, cloudShutdown, cloudSearchState,
                   prevRestTimer, prevDestroyed, prevGrowAfterDestroy,
                   detAddon, detCopiedTimer, detCopiedAddon, detStaleCopiedShown>>

CloudSignOut ==
    /\ ~cloudShutdown
    /\ cloudSignedIn
    /\ cloudSignedIn' = FALSE
    \* Setting searchText="" on sign-out triggers onSearchTextChanged
    /\ cloudSearchTimer' = IF FixCloudSearchTimerGuard THEN FALSE ELSE TRUE
    /\ UNCHANGED <<cloudShutdown, cloudSearchState,
                   prevRestTimer, prevDestroyed, prevGrowAfterDestroy,
                   detAddon, detCopiedTimer, detCopiedAddon, detStaleCopiedShown>>

CloudClose ==
    /\ ~cloudShutdown
    /\ cloudShutdown' = TRUE
    /\ cloudSearchTimer' = IF FixCloudSearchTimerGuard THEN FALSE ELSE cloudSearchTimer
    /\ UNCHANGED <<cloudSignedIn, cloudSearchState,
                   prevRestTimer, prevDestroyed, prevGrowAfterDestroy,
                   detAddon, detCopiedTimer, detCopiedAddon, detStaleCopiedShown>>

CloudSearchTimerFire ==
    /\ cloudSearchTimer
    /\ cloudSearchTimer' = FALSE
    /\ IF cloudShutdown \/ ~cloudSignedIn
       THEN IF FixCloudSearchTimerGuard
            THEN cloudSearchState' = "Dropped"
            ELSE cloudSearchState' = "FiredInvalid"
       ELSE cloudSearchState' = "Executed"
    /\ UNCHANGED <<cloudSignedIn, cloudShutdown,
                   prevRestTimer, prevDestroyed, prevGrowAfterDestroy,
                   detAddon, detCopiedTimer, detCopiedAddon, detStaleCopiedShown>>

\* ---- AddonPreview actions ----

PreviewArmRest ==
    /\ ~prevDestroyed
    /\ ~prevRestTimer
    /\ prevRestTimer' = TRUE
    /\ UNCHANGED <<cloudSignedIn, cloudShutdown, cloudSearchTimer, cloudSearchState,
                   prevDestroyed, prevGrowAfterDestroy,
                   detAddon, detCopiedTimer, detCopiedAddon, detStaleCopiedShown>>

PreviewDestroy ==
    /\ ~prevDestroyed
    /\ prevDestroyed' = TRUE
    /\ prevRestTimer' = IF FixAddonPreviewTeardown THEN FALSE ELSE prevRestTimer
    /\ UNCHANGED <<cloudSignedIn, cloudShutdown, cloudSearchTimer, cloudSearchState,
                   prevGrowAfterDestroy,
                   detAddon, detCopiedTimer, detCopiedAddon, detStaleCopiedShown>>

PreviewRestFire ==
    /\ prevRestTimer
    /\ prevRestTimer' = FALSE
    /\ prevGrowAfterDestroy' = (prevGrowAfterDestroy \/ prevDestroyed)
    /\ UNCHANGED <<cloudSignedIn, cloudShutdown, cloudSearchTimer, cloudSearchState,
                   prevDestroyed,
                   detAddon, detCopiedTimer, detCopiedAddon, detStaleCopiedShown>>

\* ---- DetailPage copied timer actions ----

DetailCopyId ==
    /\ ~detCopiedTimer
    /\ detCopiedTimer' = TRUE
    /\ detCopiedAddon' = detAddon
    /\ UNCHANGED <<cloudSignedIn, cloudShutdown, cloudSearchTimer, cloudSearchState,
                   prevRestTimer, prevDestroyed, prevGrowAfterDestroy,
                   detAddon, detStaleCopiedShown>>

DetailSwitchAddon ==
    /\ detAddon = 1
    /\ detAddon' = 2
    /\ IF FixDetailCopiedTimerReset
       THEN /\ detCopiedTimer' = FALSE
            /\ detCopiedAddon' = 0
            /\ UNCHANGED <<detStaleCopiedShown>>
       ELSE /\ detStaleCopiedShown' = (detStaleCopiedShown \/ detCopiedTimer)
            /\ UNCHANGED <<detCopiedTimer, detCopiedAddon>>
    /\ UNCHANGED <<cloudSignedIn, cloudShutdown, cloudSearchTimer, cloudSearchState,
                   prevRestTimer, prevDestroyed, prevGrowAfterDestroy>>

DetailCopiedExpire ==
    /\ detCopiedTimer
    /\ detCopiedTimer' = FALSE
    /\ detCopiedAddon' = 0
    /\ UNCHANGED <<cloudSignedIn, cloudShutdown, cloudSearchTimer, cloudSearchState,
                   prevRestTimer, prevDestroyed, prevGrowAfterDestroy,
                   detAddon, detStaleCopiedShown>>

Quiescent ==
    /\ cloudShutdown /\ ~cloudSearchTimer
    /\ prevDestroyed /\ ~prevRestTimer
    /\ detAddon = 2 /\ ~detCopiedTimer
    /\ UNCHANGED vars

Next ==
    \/ CloudTypeSearch
    \/ CloudSignOut
    \/ CloudClose
    \/ CloudSearchTimerFire
    \/ PreviewArmRest
    \/ PreviewDestroy
    \/ PreviewRestFire
    \/ DetailCopyId
    \/ DetailSwitchAddon
    \/ DetailCopiedExpire
    \/ Quiescent

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(CloudSearchTimerFire)
    /\ WF_vars(PreviewRestFire)
    /\ WF_vars(DetailCopiedExpire)

TypeOK ==
    /\ cloudSignedIn \in BOOLEAN /\ cloudShutdown \in BOOLEAN
    /\ cloudSearchTimer \in BOOLEAN
    /\ cloudSearchState \in {"Idle", "Executed", "Dropped", "FiredInvalid"}
    /\ prevRestTimer \in BOOLEAN /\ prevDestroyed \in BOOLEAN /\ prevGrowAfterDestroy \in BOOLEAN
    /\ detAddon \in {1, 2} /\ detCopiedTimer \in BOOLEAN
    /\ detCopiedAddon \in {0, 1, 2} /\ detStaleCopiedShown \in BOOLEAN

InvNoCloudSearchWhenInvalid ==
    /\ cloudSearchState /= "FiredInvalid"
    /\ (cloudShutdown \/ ~cloudSignedIn) => ~cloudSearchTimer
InvNoPreviewGrowAfterDestroy == ~prevGrowAfterDestroy
InvNoStaleCopiedOnOtherAddon == ~detStaleCopiedShown /\ (detCopiedTimer => detCopiedAddon = detAddon)

LivenessCloudSearchTimerDrains == [](cloudSearchTimer => <> ~cloudSearchTimer)
LivenessPreviewRestTimerDrains == [](prevRestTimer => <> ~prevRestTimer)
LivenessDetailCopiedExpires == [](detCopiedTimer => <> ~detCopiedTimer)

=============================================================================
