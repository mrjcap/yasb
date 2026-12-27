------------------------- MODULE ClockAlarmsLifecycle -------------------------
(*
  REFINEMENT MAPPING (verified against current workspace source & regression tests)

  1. State variables -> source locations:
     - widgets, ready    -> src/core/services/clock/alarms.py:157-175,231-249,272-274 (AlarmService.widgets, ready)
     - alarm1, alarm2    -> src/core/services/clock/alarms.py:159,316-338 (AlarmService.alarms presence & _new_id)
     - ringHead, ringTailCount -> src/core/services/clock/alarms.py:161,275-285,362-384 (AlarmService.ringing queue head/tail)
     - soundState        -> src/core/services/clock/alarms.py:399-426 (_sound timer, _play, _silence; "index_error" = ringing[0] on empty list)
     - diskState         -> src/core/services/clock/alarms.py:176-229 (alarms.json atomic temp+fsync+replace & validated _load)
     - qmlState          -> src/core/qml/Yasb/Widgets/Clock/Clock.qml:818-875 (ringWindow visibility, ring property, onRingingChanged)
     - ringingNotified   -> src/core/services/clock/alarms.py:370-384 (ringing_changed emission & _save on non-head _stop_alarm)
     - idCollided        -> src/core/services/clock/alarms.py:316-317 (_new_id includes self.alarms, self.timers, self.ringing)
     - errWidgets        -> src/core/services/clock/alarms.py:279-284,399-410 (guarded self.widgets[0] / self.ringing[0] deref)
     - errUnreg          -> src/core/services/clock/alarms.py:237-240 (membership check in unregister_widget)
     - errStopSound      -> src/core/utils/notifier.py:45-49 (try/except RuntimeError in Notifier.stopSound)
     - errLoad           -> src/core/services/clock/alarms.py:176-199 (schema validation & atomic commit in _load)

  2. Actions -> source line ranges & atomicity justification:
     - RegisterWidget / UnregisterWidget / DuplicateUnregister -> src/core/services/clock/alarms.py:231-249 (Qt main thread)
     - CheckNoWidgets / CheckDue / QueueSecondRing -> src/core/services/clock/alarms.py:250-296 (ticker QTimer callback on Qt main thread)
     - StopHead / StopHeadAudioError -> src/core/services/clock/alarms.py:362-368,423-426 & notifier.py:45-49 (Qt main thread)
     - RemoveNonHeadAlarm2 -> src/core/services/clock/alarms.py:370-384 (_stop_alarm non-head branch)
     - PlayTick -> src/core/services/clock/alarms.py:412-421 (queued _sound QTimer callback interleaving after stop/unregister)
     - OrphanAlarm1Ring / CreateAlarmNewId -> src/core/services/clock/alarms.py:316-328 (remove_alarm vs _new_id)
     - SaveAlarmsCrash / LoadMalformedJson -> src/core/services/clock/alarms.py:176-229 (disk crash/corrupt JSON boundary)
     - QmlRingingSignalSkew -> src/core/qml/Yasb/Widgets/Clock/Clock.qml:824-874 (onRingingChanged seeing stale/null alarms.ringing)
     All AlarmService methods run on the Qt main thread; QTimer callbacks and QML signals interleave across event-loop turns.

  3. External boundary assumptions & paired regression tests:
     - Empty widgets / ringing list guards & idempotent register/unregister -> tests/fv/test_clock_alarms_fv.py (test_clk001_check_stop_sound_and_ringing_with_no_widgets, test_clk002_play_stops_timer_when_ringing_is_empty, test_clk003_register_and_unregister_are_idempotent, test_f11_queued_ring_without_widgets_sounds_when_widget_registers)
     - ID allocation uniqueness against orphaned ringing alarms -> tests/fv/test_clock_alarms_fv.py (test_clk004_new_id_avoids_ringing_ids)
     - Non-head alarm stop notification & persistence -> tests/fv/test_clock_alarms_fv.py (test_clk005_stop_alarm_removes_all_non_head_matches_and_notifies, test_clk005_stop_alarm_removes_head_and_trailing_duplicates)
     - Windows filesystem atomic replace, fsync, OSError & malformed JSON -> tests/fv/test_clock_alarms_fv.py (test_clk006_save_is_atomic_and_cleans_up_on_replace_error, test_clk006_app_data_path_oserror_is_handled_in_load_and_save, test_clk007_load_rejects_invalid_data_atomically), tests/services/test_clock.py
     - winsound.PlaySound(None, 0) RuntimeError -> tests/fv/test_clock_alarms_fv.py (test_clk008_stop_sound_catches_runtime_error, test_f14_notifier_play_sound_exposes_bool_return_type_to_qt_metaobject)
     - QML null/stale alarms.ringing signal skew -> tests/fv/test_clock_alarms_fv.py (test_clk009_qml_guards_null_ring_missing_alarm_and_zero_duration)
*)
EXTENDS Naturals

CONSTANTS
    MaxWidgets,
    MaxRingTail,
    WidgetsGuardEnabled,       \* CLK-001: guard self.widgets[0], self.ready, AlarmClock.ringing
    PlayRingingGuardEnabled,   \* CLK-002: guard self.ringing in _play() and stop _sound
    SafeUnregisterEnabled,     \* CLK-003: guard widget membership in unregister_widget()
    RingingIdIncludedEnabled,  \* CLK-004: include self.ringing IDs in _new_id()
    NonHeadStopNotifyEnabled,  \* CLK-005: emit ringing_changed and _save() in _stop_alarm() non-head
    AtomicSaveEnabled,         \* CLK-006: write temp file + fsync + os.replace in _save()
    ValidateLoadEnabled,       \* CLK-007: validate JSON schema/types and commit atomically in _load()
    StopSoundTryEnabled,       \* CLK-008: catch RuntimeError in Notifier.stopSound()
    QmlNullGuardEnabled        \* CLK-009: capture and null-check alarms.ringing in Clock.qml

VARIABLES
    widgets,          \* 0..MaxWidgets active AlarmClock widgets
    ready,            \* AlarmService.ready
    alarm1,           \* alarm ID 1 present in self.alarms
    alarm2,           \* alarm ID 2 present in self.alarms
    ringHead,         \* "none" | "alarm1" | "timer1"
    ringTailCount,    \* 0..MaxRingTail queued non-head rings in self.ringing
    soundState,       \* "off" | "active" | "queued_stale" | "index_error" (CLK-002: self.ringing[0] in _play())
    diskState,        \* "ok" | "stale" | "corrupt"
    qmlState,         \* "hidden" | "showing" | "stale_true" | "crashed_null"
    ringingNotified,  \* FALSE if a non-head removal skipped ringing_changed
    idCollided,       \* TRUE if _new_id() collided with active ringing alarm ID
    errWidgets,       \* CLK-001: IndexError on self.widgets[0]
    errUnreg,         \* CLK-003: ValueError in unregister_widget()
    errStopSound,     \* CLK-008: uncaught RuntimeError in Notifier.stopSound()
    errLoad           \* CLK-007: partial or invalid data committed by _load()

vars == <<widgets, ready, alarm1, alarm2, ringHead, ringTailCount, soundState,
          diskState, qmlState, ringingNotified, idCollided,
          errWidgets, errUnreg, errStopSound, errLoad>>

TypeOK ==
    /\ widgets \in 0..MaxWidgets
    /\ ready \in BOOLEAN
    /\ alarm1 \in BOOLEAN
    /\ alarm2 \in BOOLEAN
    /\ ringHead \in {"none", "alarm1", "timer1"}
    /\ ringTailCount \in 0..MaxRingTail
    /\ soundState \in {"off", "active", "queued_stale", "index_error"}
    /\ diskState \in {"ok", "stale", "corrupt"}
    /\ qmlState \in {"hidden", "showing", "stale_true", "crashed_null"}
    /\ ringingNotified \in BOOLEAN
    /\ idCollided \in BOOLEAN
    /\ errWidgets \in BOOLEAN
    /\ errUnreg \in BOOLEAN
    /\ errStopSound \in BOOLEAN
    /\ errLoad \in BOOLEAN

Init ==
    /\ widgets = 0
    /\ ready = FALSE
    /\ alarm1 = TRUE
    /\ alarm2 = FALSE
    /\ ringHead = "none"
    /\ ringTailCount = 0
    /\ soundState = "off"
    /\ diskState = "ok"
    /\ qmlState = "hidden"
    /\ ringingNotified = TRUE
    /\ idCollided = FALSE
    /\ errWidgets = FALSE
    /\ errUnreg = FALSE
    /\ errStopSound = FALSE
    /\ errLoad = FALSE

\* ---- Widget registration lifecycle ----

RegisterWidget ==
    /\ widgets < MaxWidgets
    /\ widgets' = widgets + 1
    /\ UNCHANGED <<ready, alarm1, alarm2, ringHead, ringTailCount, soundState,
                   diskState, qmlState, ringingNotified, idCollided,
                   errWidgets, errUnreg, errStopSound, errLoad>>

UnregisterWidget ==
    /\ widgets > 0
    /\ widgets' = widgets - 1
    /\ IF widgets' = 0
       THEN /\ ready' = FALSE
            \* Models an in-flight queued _sound.timeout racing with _silence()
            /\ soundState' = (IF soundState = "active" THEN "queued_stale" ELSE soundState)
            /\ qmlState' = (IF qmlState = "showing" THEN "hidden" ELSE qmlState)
       ELSE /\ UNCHANGED <<ready, soundState, qmlState>>
    /\ UNCHANGED <<alarm1, alarm2, ringHead, ringTailCount, diskState,
                   ringingNotified, idCollided,
                   errWidgets, errUnreg, errStopSound, errLoad>>

\* CLK-003: duplicate or missing widget passed to unregister_widget()
DuplicateUnregister ==
    /\ ~errUnreg
    /\ IF SafeUnregisterEnabled
       THEN /\ UNCHANGED errUnreg
       ELSE /\ errUnreg' = TRUE
    /\ UNCHANGED <<widgets, ready, alarm1, alarm2, ringHead, ringTailCount, soundState,
                   diskState, qmlState, ringingNotified, idCollided,
                   errWidgets, errStopSound, errLoad>>

\* ---- Service check & ringing queue ----

\* CLK-001 (path A): check() invoked directly with no widgets registered
CheckNoWidgets ==
    /\ widgets = 0
    /\ alarm1
    /\ ringHead = "none"
    /\ ~errWidgets
    /\ IF WidgetsGuardEnabled
       THEN /\ UNCHANGED <<ready, ringHead, soundState, diskState, errWidgets>>
       ELSE /\ ready' = TRUE
            /\ ringHead' = "alarm1"
            /\ errWidgets' = TRUE
            \* _start_sound() raises before _save(), leaving disk stale
            /\ diskState' = "stale"
            /\ UNCHANGED soundState
    /\ UNCHANGED <<widgets, alarm1, alarm2, ringTailCount, qmlState, ringingNotified,
                   idCollided, errUnreg, errStopSound, errLoad>>

CheckDue ==
    /\ widgets > 0
    /\ ringHead = "none"
    /\ qmlState # "stale_true"
    /\ ready' = TRUE
    /\ ringHead' = (IF alarm1 THEN "alarm1" ELSE "timer1")
    /\ soundState' = "active"
    /\ diskState' = "ok"
    /\ qmlState' = "showing"
    /\ ringingNotified' = TRUE
    /\ UNCHANGED <<widgets, alarm1, alarm2, ringTailCount, idCollided,
                   errWidgets, errUnreg, errStopSound, errLoad>>

QueueSecondRing ==
    /\ widgets > 0
    /\ ringHead # "none"
    /\ ringTailCount < MaxRingTail
    /\ ringTailCount' = ringTailCount + 1
    /\ alarm2' = TRUE
    /\ soundState' = "active"
    /\ diskState' = "ok"
    /\ ringingNotified' = TRUE
    /\ UNCHANGED <<widgets, ready, alarm1, ringHead, qmlState, idCollided,
                   errWidgets, errUnreg, errStopSound, errLoad>>

\* ---- Stop / non-head stop / audio error ----

\* Models stop() when head is cleared (with optional tail promotion)
StopHead ==
    /\ ringHead # "none"
    /\ qmlState # "stale_true"
    /\ ~errWidgets
    /\ IF ringTailCount > 0
       THEN /\ ringHead' = "alarm1"
            /\ ringTailCount' = ringTailCount - 1
            /\ IF widgets = 0 /\ ~WidgetsGuardEnabled
               THEN /\ errWidgets' = TRUE
                    /\ diskState' = "stale"
                    /\ UNCHANGED <<soundState, qmlState, ringingNotified>>
               ELSE /\ soundState' = (IF widgets > 0 THEN "active" ELSE "off")
                    /\ diskState' = "ok"
                    /\ qmlState' = (IF widgets > 0 THEN "showing" ELSE "hidden")
                    /\ ringingNotified' = TRUE
                    /\ UNCHANGED errWidgets
       ELSE /\ ringHead' = "none"
            /\ ringTailCount' = 0
            /\ soundState' = (IF soundState = "active" THEN "queued_stale" ELSE soundState)
            /\ diskState' = "ok"
            /\ qmlState' = (IF qmlState = "showing" THEN "stale_true" ELSE "hidden")
            /\ ringingNotified' = TRUE
            /\ UNCHANGED errWidgets
    /\ UNCHANGED <<widgets, ready, alarm1, alarm2, idCollided,
                   errUnreg, errStopSound, errLoad>>

\* CLK-008: Notifier.stopSound() hits winsound RuntimeError during stop()
StopHeadAudioError ==
    /\ ringHead # "none"
    /\ qmlState # "stale_true"
    /\ ~errStopSound
    /\ IF StopSoundTryEnabled
       THEN /\ ringHead' = (IF ringTailCount > 0 THEN "alarm1" ELSE "none")
            /\ ringTailCount' = (IF ringTailCount > 0 THEN ringTailCount - 1 ELSE 0)
            /\ soundState' = "off"
            /\ diskState' = "ok"
            /\ qmlState' = (IF ringTailCount > 0 /\ widgets > 0 THEN "showing" ELSE "hidden")
            /\ ringingNotified' = TRUE
            /\ UNCHANGED errStopSound
       ELSE /\ errStopSound' = TRUE
            /\ diskState' = "stale"
            /\ UNCHANGED <<ringHead, ringTailCount, soundState, qmlState, ringingNotified>>
    /\ UNCHANGED <<widgets, ready, alarm1, alarm2, idCollided,
                   errWidgets, errUnreg, errLoad>>

\* CLK-005: _stop_alarm(2) removes a non-head ring without emitting ringing_changed / _save()
RemoveNonHeadAlarm2 ==
    /\ ringHead # "none"
    /\ ringTailCount > 0
    /\ ringTailCount' = ringTailCount - 1
    /\ alarm2' = (ringTailCount - 1 > 0)
    /\ IF NonHeadStopNotifyEnabled
       THEN /\ ringingNotified' = TRUE
            /\ diskState' = "ok"
       ELSE /\ ringingNotified' = FALSE
            /\ diskState' = "stale"
    /\ UNCHANGED <<widgets, ready, alarm1, ringHead, soundState, qmlState,
                   idCollided, errWidgets, errUnreg, errStopSound, errLoad>>

\* ---- Sound timer callback ----

\* CLK-002: queued _sound.timeout fires after self.ringing is emptied
PlayTick ==
    /\ soundState \in {"active", "queued_stale"}
    /\ IF ringHead = "none"
       THEN IF PlayRingingGuardEnabled
            THEN soundState' = "off"
            ELSE soundState' = "index_error"
       ELSE soundState' = "off"
    /\ UNCHANGED <<widgets, ready, alarm1, alarm2, ringHead, ringTailCount,
                   diskState, qmlState, ringingNotified, idCollided,
                   errWidgets, errUnreg, errStopSound, errLoad>>

\* ---- ID allocation with orphaned ringing alarm ----

OrphanAlarm1Ring ==
    /\ ringHead = "alarm1"
    /\ alarm1
    /\ alarm1' = FALSE
    /\ UNCHANGED <<widgets, ready, alarm2, ringHead, ringTailCount, soundState,
                   diskState, qmlState, ringingNotified, idCollided,
                   errWidgets, errUnreg, errStopSound, errLoad>>

\* CLK-004: _new_id() ignores self.ringing, colliding with active ringing ID 1
CreateAlarmNewId ==
    /\ ringHead = "alarm1"
    /\ ~alarm1
    /\ ~idCollided
    /\ IF RingingIdIncludedEnabled
       THEN /\ alarm2' = TRUE
            /\ UNCHANGED <<alarm1, idCollided>>
       ELSE /\ alarm1' = TRUE
            /\ idCollided' = TRUE
            /\ UNCHANGED alarm2
    /\ UNCHANGED <<widgets, ready, ringHead, ringTailCount, soundState,
                   diskState, qmlState, ringingNotified,
                   errWidgets, errUnreg, errStopSound, errLoad>>

\* ---- Persistence ----

\* CLK-006: crash/OSError mid-write during _save()
SaveAlarmsCrash ==
    /\ diskState # "corrupt"
    /\ IF AtomicSaveEnabled
       THEN /\ UNCHANGED diskState
       ELSE /\ diskState' = "corrupt"
    /\ UNCHANGED <<widgets, ready, alarm1, alarm2, ringHead, ringTailCount,
                   soundState, qmlState, ringingNotified, idCollided,
                   errWidgets, errUnreg, errStopSound, errLoad>>

\* CLK-007: _load() reads malformed/partial alarms.json
LoadMalformedJson ==
    /\ ~errLoad
    /\ IF ValidateLoadEnabled
       THEN /\ UNCHANGED errLoad
       ELSE /\ errLoad' = TRUE
    /\ UNCHANGED <<widgets, ready, alarm1, alarm2, ringHead, ringTailCount,
                   soundState, diskState, qmlState, ringingNotified, idCollided,
                   errWidgets, errUnreg, errStopSound>>

\* ---- QML binding/signal skew ----

\* CLK-009: Connections.onRingingChanged runs while clock.rings is still stale TRUE
QmlRingingSignalSkew ==
    /\ qmlState = "stale_true"
    /\ ringHead = "none"
    /\ IF QmlNullGuardEnabled
       THEN /\ qmlState' = "hidden"
       ELSE /\ qmlState' = "crashed_null"
    /\ UNCHANGED <<widgets, ready, alarm1, alarm2, ringHead, ringTailCount,
                   soundState, diskState, ringingNotified, idCollided,
                   errWidgets, errUnreg, errStopSound, errLoad>>

\* Reset action so disk/notified flags stay reachable cleanly in pre-fix runs
Next ==
    \/ RegisterWidget
    \/ UnregisterWidget
    \/ DuplicateUnregister
    \/ CheckNoWidgets
    \/ CheckDue
    \/ QueueSecondRing
    \/ StopHead
    \/ StopHeadAudioError
    \/ RemoveNonHeadAlarm2
    \/ PlayTick
    \/ OrphanAlarm1Ring
    \/ CreateAlarmNewId
    \/ SaveAlarmsCrash
    \/ LoadMalformedJson
    \/ QmlRingingSignalSkew

Spec == Init /\ [][Next]_vars /\ WF_vars(PlayTick) /\ WF_vars(QmlRingingSignalSkew)

\* ---- Safety Invariants ----

InvWidgetsSafe == ~errWidgets /\ (ready => widgets > 0)
InvPlayRingingSafe == soundState # "index_error"
InvUnregisterSafe == ~errUnreg
InvUniqueRingingIds == ~idCollided
InvNonHeadStopNotified == ringingNotified
InvDiskNotCorrupt == diskState # "corrupt"
InvLoadAtomicValid == ~errLoad
InvStopSoundSafe == ~errStopSound
InvQmlNoNullRing == qmlState # "crashed_null"

\* ---- Liveness Properties ----

LivenessSoundStops == [](ringHead = "none" => <> (soundState = "off"))
LivenessQmlHides == [](qmlState = "stale_true" => <> (qmlState = "hidden"))

=============================================================================
