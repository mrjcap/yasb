------------------------- MODULE QmlLaunchersMedia -------------------------
(*
  REFINEMENT MAPPING
  ==================
  Subsystem: qml-launchers-and-media-widgets
  Source files & line anchors:
    - Media volumeTimer teardown & popup.visible guard:
        src/core/qml/Yasb/Widgets/Media/Media.qml:166-167 (Component.onDestruction stops volumeTimer)
        src/core/qml/Yasb/Widgets/Media/Media.qml:313-334 (volumeHovered, volumeTimer.restart()/stop())
        src/core/qml/Yasb/Widgets/Media/Media.qml:360-362 (volumeTimer.onTriggered guards popup.visible && popup.volumeHovered && media.app !== null)
    - ColorPicker & QuickLaunch destruction teardown:
        src/core/qml/Yasb/Widgets/QuickLaunch/ColorPicker.qml:21-36  (active, stop(), Component.onDestruction: stop(), Instantiator model)
        src/core/qml/Yasb/Widgets/QuickLaunch/QuickLaunch.qml:469-470 (Component.onDestruction calls colorPicker.stop())
    - Wallpapers Gallery dismiss / fadeOut guard on queued showCurrent:
        src/core/qml/Yasb/Widgets/Wallpapers/Wallpapers.qml:303-314 (enableSliding/showCurrent guard visible && !fadeOut.running; Qt.callLater)
        src/core/qml/Yasb/Widgets/Wallpapers/Wallpapers.qml:351-374 (fadeOut.stop(), onImagesChanged -> Qt.callLater(showCurrent))
        src/core/qml/Yasb/Widgets/Wallpapers/Wallpapers.qml:398     (fadeOut animation)

  Variables -> implementation state:
    medVisible, medVolumeHovered, medVolumeTimer, medVolumeShown -> Media popup & volumeTimer state
    medShownWhileHidden -> volume popover became visible while popup was hidden
    cpActive, cpDestroyed, cpActiveAfterDestroy -> ColorPicker.active & destruction lifecycle
    wpVisible, wpFadeOut, wpCallLaterPending, wpSliding -> Wallpapers gallery & queued showCurrent state
    wpMutatedDuringDismiss -> showCurrent/enableSliding mutated gallery while hidden or fading out

  Tests verifying modeled invariants:
    - tests/qml/test_did_qml_stateful_fixes.py (test_media_volume_popover_and_slider_guard_null_app, test_quick_launch_closes_menus_and_resets_current_index, test_launchpad_cancel_drag_clears_state_on_model_reset_and_popup_hide, test_wallpapers_enable_sliding_cancel_and_sync_close_on_destruction)
    - tests/qml/test_check_a_e01ca820_fixes.py (test_wallpapers_gallery_and_menu_expose_owner_bar)
    - tests/fv/test_qml_launchers_and_media_widgets_fv.py

  Boundary assumptions:
    - Qt GUI thread executes QML handlers, Timer.onTriggered, fadeOut completion, and Qt.callLater atomically.
    - Instantiator screen-window delegates are torn down synchronously when picker.active becomes false.
*)
EXTENDS Integers

CONSTANTS
    FixMediaVolumeTimerGuard,  \* QMLLM-001: Media stops volumeTimer on hide/destroy & guards onTriggered on popup.visible
    FixColorPickerTeardown,    \* QMLLM-002: ColorPicker & QuickLaunch call stop() on Component.onDestruction
    FixWallpapersDismissGuard  \* QMLLM-003: Wallpapers Gallery guards showCurrent/enableSliding against !visible/fadeOut

VARIABLES
    \* Media volumeTimer state
    medVisible,
    medVolumeHovered,
    medVolumeTimer,
    medVolumeShown,
    medShownWhileHidden,

    \* ColorPicker overlay state
    cpActive,
    cpDestroyed,
    cpActiveAfterDestroy,

    \* Wallpapers Gallery dismissal state
    wpVisible,
    wpFadeOut,
    wpCallLaterPending,
    wpSliding,
    wpMutatedDuringDismiss

vars == <<
    medVisible, medVolumeHovered, medVolumeTimer, medVolumeShown, medShownWhileHidden,
    cpActive, cpDestroyed, cpActiveAfterDestroy,
    wpVisible, wpFadeOut, wpCallLaterPending, wpSliding, wpMutatedDuringDismiss
>>

Init ==
    /\ medVisible = TRUE
    /\ medVolumeHovered = FALSE
    /\ medVolumeTimer = FALSE
    /\ medVolumeShown = FALSE
    /\ medShownWhileHidden = FALSE
    /\ cpActive = FALSE
    /\ cpDestroyed = FALSE
    /\ cpActiveAfterDestroy = FALSE
    /\ wpVisible = TRUE
    /\ wpFadeOut = FALSE
    /\ wpCallLaterPending = FALSE
    /\ wpSliding = FALSE
    /\ wpMutatedDuringDismiss = FALSE

\* ---- Media actions ----

MediaHoverVolume ==
    /\ medVisible
    /\ ~medVolumeHovered
    /\ medVolumeHovered' = TRUE
    /\ medVolumeTimer' = TRUE
    /\ UNCHANGED <<medVisible, medVolumeShown, medShownWhileHidden,
                   cpActive, cpDestroyed, cpActiveAfterDestroy,
                   wpVisible, wpFadeOut, wpCallLaterPending, wpSliding, wpMutatedDuringDismiss>>

MediaHidePopup ==
    /\ medVisible
    /\ medVisible' = FALSE
    /\ medVolumeShown' = FALSE
    /\ medVolumeTimer' = IF FixMediaVolumeTimerGuard THEN FALSE ELSE medVolumeTimer
    /\ UNCHANGED <<medVolumeHovered, medShownWhileHidden,
                   cpActive, cpDestroyed, cpActiveAfterDestroy,
                   wpVisible, wpFadeOut, wpCallLaterPending, wpSliding, wpMutatedDuringDismiss>>

MediaVolumeTimerFire ==
    /\ medVolumeTimer
    /\ medVolumeTimer' = FALSE
    /\ IF FixMediaVolumeTimerGuard
       THEN /\ medVolumeShown' = (medVisible /\ medVolumeHovered)
            /\ UNCHANGED <<medShownWhileHidden>>
       ELSE /\ medVolumeShown' = medVolumeHovered
            /\ medShownWhileHidden' = (medShownWhileHidden \/ (~medVisible /\ medVolumeHovered))
    /\ UNCHANGED <<medVisible, medVolumeHovered,
                   cpActive, cpDestroyed, cpActiveAfterDestroy,
                   wpVisible, wpFadeOut, wpCallLaterPending, wpSliding, wpMutatedDuringDismiss>>

\* ---- ColorPicker actions ----

PickerStart ==
    /\ ~cpDestroyed
    /\ ~cpActive
    /\ cpActive' = TRUE
    /\ UNCHANGED <<medVisible, medVolumeHovered, medVolumeTimer, medVolumeShown, medShownWhileHidden,
                   cpDestroyed, cpActiveAfterDestroy,
                   wpVisible, wpFadeOut, wpCallLaterPending, wpSliding, wpMutatedDuringDismiss>>

PickerDestroy ==
    /\ ~cpDestroyed
    /\ cpDestroyed' = TRUE
    /\ IF FixColorPickerTeardown
       THEN /\ cpActive' = FALSE
            /\ UNCHANGED <<cpActiveAfterDestroy>>
       ELSE /\ cpActiveAfterDestroy' = (cpActiveAfterDestroy \/ cpActive)
            /\ UNCHANGED <<cpActive>>
    /\ UNCHANGED <<medVisible, medVolumeHovered, medVolumeTimer, medVolumeShown, medShownWhileHidden,
                   wpVisible, wpFadeOut, wpCallLaterPending, wpSliding, wpMutatedDuringDismiss>>

\* ---- Wallpapers Gallery actions ----

GalleryImagesChanged ==
    /\ wpVisible
    /\ ~wpCallLaterPending
    /\ wpCallLaterPending' = TRUE
    /\ UNCHANGED <<medVisible, medVolumeHovered, medVolumeTimer, medVolumeShown, medShownWhileHidden,
                   cpActive, cpDestroyed, cpActiveAfterDestroy,
                   wpVisible, wpFadeOut, wpSliding, wpMutatedDuringDismiss>>

GalleryDismiss ==
    /\ wpVisible
    /\ ~wpFadeOut
    /\ wpFadeOut' = TRUE
    /\ UNCHANGED <<medVisible, medVolumeHovered, medVolumeTimer, medVolumeShown, medShownWhileHidden,
                   cpActive, cpDestroyed, cpActiveAfterDestroy,
                   wpVisible, wpCallLaterPending, wpSliding, wpMutatedDuringDismiss>>

GalleryRunQueuedShowCurrent ==
    /\ wpCallLaterPending
    /\ wpCallLaterPending' = FALSE
    /\ IF FixWallpapersDismissGuard
       THEN IF wpVisible /\ ~wpFadeOut
            THEN /\ wpSliding' = TRUE
                 /\ UNCHANGED <<wpMutatedDuringDismiss>>
            ELSE UNCHANGED <<wpSliding, wpMutatedDuringDismiss>>
       ELSE /\ wpSliding' = TRUE
            /\ wpMutatedDuringDismiss' = (wpMutatedDuringDismiss \/ wpFadeOut \/ ~wpVisible)
    /\ UNCHANGED <<medVisible, medVolumeHovered, medVolumeTimer, medVolumeShown, medShownWhileHidden,
                   cpActive, cpDestroyed, cpActiveAfterDestroy,
                   wpVisible, wpFadeOut>>

GalleryFinishFadeOut ==
    /\ wpVisible
    /\ wpFadeOut
    /\ wpVisible' = FALSE
    /\ wpFadeOut' = FALSE
    /\ UNCHANGED <<medVisible, medVolumeHovered, medVolumeTimer, medVolumeShown, medShownWhileHidden,
                   cpActive, cpDestroyed, cpActiveAfterDestroy,
                   wpCallLaterPending, wpSliding, wpMutatedDuringDismiss>>

Quiescent ==
    /\ ~medVisible /\ ~medVolumeTimer
    /\ cpDestroyed
    /\ ~wpVisible /\ ~wpCallLaterPending
    /\ UNCHANGED vars

Next ==
    \/ MediaHoverVolume
    \/ MediaHidePopup
    \/ MediaVolumeTimerFire
    \/ PickerStart
    \/ PickerDestroy
    \/ GalleryImagesChanged
    \/ GalleryDismiss
    \/ GalleryRunQueuedShowCurrent
    \/ GalleryFinishFadeOut
    \/ Quiescent

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(MediaVolumeTimerFire)
    /\ WF_vars(GalleryRunQueuedShowCurrent)
    /\ WF_vars(GalleryFinishFadeOut)

TypeOK ==
    /\ medVisible \in BOOLEAN /\ medVolumeHovered \in BOOLEAN /\ medVolumeTimer \in BOOLEAN
    /\ medVolumeShown \in BOOLEAN /\ medShownWhileHidden \in BOOLEAN
    /\ cpActive \in BOOLEAN /\ cpDestroyed \in BOOLEAN /\ cpActiveAfterDestroy \in BOOLEAN
    /\ wpVisible \in BOOLEAN /\ wpFadeOut \in BOOLEAN /\ wpCallLaterPending \in BOOLEAN
    /\ wpSliding \in BOOLEAN /\ wpMutatedDuringDismiss \in BOOLEAN

InvNoMediaVolumeShownWhileHidden == ~medShownWhileHidden /\ (~medVisible => ~medVolumeShown)
InvNoColorPickerActiveAfterDestroy == ~cpActiveAfterDestroy /\ (cpDestroyed => ~cpActive)
InvNoGalleryShowCurrentDuringDismiss == ~wpMutatedDuringDismiss

LivenessMediaVolumeTimerDrains == [](medVolumeTimer => <> ~medVolumeTimer)
LivenessGalleryShowCurrentDrains == [](wpCallLaterPending => <> ~wpCallLaterPending)
LivenessGalleryFadeOutCompletes == [](wpFadeOut => <> ~wpFadeOut)

=============================================================================
