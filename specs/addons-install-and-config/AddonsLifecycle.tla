-------------------------- MODULE AddonsLifecycle --------------------------
(*
  Formal specification of src/core/addons/ lifecycle, concurrency, and durability
  at clean upstream main @ e01ca820:
    - Install/update folder swap & rollback backup preservation (operations.py:375-429)
    - Case-insensitive busy set & config exclusivity (window.py:296-306)
    - Monotonic scan_seq fencing for _installed & epoch fencing for refresh (window.py:242-320)
    - Startup deep-link server attach (app.py:49-65,98)
    - Concurrent settings.save() unique temp-file staging (settings.py:37)
    - [e01ca820/db160cdb] Non-atomic write_files_list() (.install.json) + fail-open changed() (operations.py:86-95)
    - [e01ca820/db160cdb] changed()-to-update() TOCTOU overwriting user edits (window.py:398-408, AddonsWindow.qml:106-119)
    - [e01ca820/db160cdb] reopen() teardown pipe-vs-mutex race & --restart-wait timeout (app.py:101-116)

  Guard CONSTANTs (= FALSE matches clean e01ca820 where unfixed; = TRUE matches fix):
    - GuardPreserveBackupOnRollbackFail: operations.py:343-379 (ADDONS-001, existing_f35ba8f2)
    - GuardRefreshEpochFence:            window.py:271-344     (ADDONS-002, existing_f35ba8f2)
    - GuardBusyCasefold:                 window.py:362-364     (ADDONS-003, existing_f35ba8f2)
    - GuardConfigExclusive:              window.py:365-372     (verified TRUE in e01ca820)
    - GuardScanSeqFence:                 window.py:150-154,325-352 (ADDONS-004, existing_f35ba8f2)
    - GuardStartupLinkBuffer:            app.py:92-125,134,164 (verified TRUE in e01ca820)
    - GuardUniqueSettingsTemp:           settings.py:37-71     (ADDONS-005, existing_f35ba8f2)
    - GuardAtomicFilesList:              operations.py:120-158 (ADDONS-006, new_e01ca820)
    - GuardRecheckChangedOnUpdate:       window.py:470-508, operations.py:382-415,487-500,661-664 (ADDONS-007, new_e01ca820)
    - GuardReopenTeardownFence:          app.py:40-89,165-195  (ADDONS-008, new_e01ca820)
    - GuardAuthorEpochFence:             window.py:590-630     (ADDONS-009, upstream 19f66518 loadAuthor epoch/req fence & snapshot)
    - GuardAuthorNameSafe:               author.py:16-36       (ADDONS-010, upstream 19f66518 avatar(author) path-traversal & device-name validation)

  REFINEMENT MAPPING (verified against current workspace source & regression tests)

  1. State variables -> source locations:
     - busy, configBusy       -> src/core/addons/window.py:130-131,362-375,399-401 (Addons._busy, _config_busy)
     - reqPc                  -> src/core/addons/window.py:354-413 & operations.py:343-379 (install/update request lifecycle)
     - diskState              -> src/core/addons/operations.py:350-379 (folder/staged/backup filesystem swap state)
     - backupLost, backupPreserved -> src/core/addons/operations.py:368-379 (backup retained when swap & rollback fail)
     - folderRace, configRace -> invariant witnesses over Addons._busy / _config_busy mutual exclusion (window.py:362-375)
     - refreshPc, catalogEpoch, refEpoch, addonsState, addonsEpoch -> src/core/addons/window.py:138-139,271-344 (_readme_epoch fencing)
     - scanSeq, installedSeq, refScanSeq, refSawDisk, installedView -> src/core/addons/window.py:141-143,150-154,325-352 (_scan_seq/_installed_seq)
     - installedRegressed, catalogRegressed -> invariant witnesses for monotonic scan/epoch delivery
     - linkState, linkDropped -> src/core/addons/app.py:92-125,134,164-166 (_LinkServer._pending & attach/close)
     - settingsPc, settingsCollision -> src/core/addons/settings.py:37-71 (unique mkstemp staging file + os.replace)
     - wroteFilesList, filesListState -> src/core/addons/operations.py:120-158 (.install.json atomic write & fail-closed changed())
     - userEdited, updPc, silentOverwrite -> src/core/addons/window.py:470-514 & operations.py:382-385,661-664 & AddonsWindow.qml:102-104,509-543
     - reopenPc, reopenLinkDropped, reopenLost -> src/core/addons/app.py:51-89,165-195 (single_instance_lock, _send_to_open_window, _start_reopen)
     - authorEpoch, authorReqState, authorReqEpoch, authorShownEpoch, authorAvatarPath -> src/core/addons/window.py:590-630 & author.py:16-36 (loadAuthor fencing & avatar path safety)

  2. Actions -> source line ranges & atomicity justification:
     - StartInstall/BeginSwap/CommitSwap/SwapFailRollback* -> window.py:354-413 & operations.py:343-379 (GUI admission serialized on Qt thread; swap on worker)
     - StartRefresh/RefreshScan/RefreshDeliver -> window.py:271-352 (worker scans under _scan_lock; Qt-queued delivery checks seq & epoch)
     - ReceiveLinkBeforeAttach/AttachWindow/ReceiveLinkAfterAttach/CloseLinkServer -> app.py:92-125,134,164-166 (QLocalServer on Qt main thread)
     - StageSettings/ReplaceSettings -> settings.py:37-71 (per-writer unique mkstemp + retry loop on PermissionError)
     - WriteFilesList/UserEditAddon/CheckChanged/RunUpdateUnconfirmed/ConfirmPromptedUpdate -> operations.py:120-158,382-415,487-500,661-664 & window.py:470-514 (split check vs swap to expose TOCTOU)
     - TriggerReopen/ClosePipeBeforeUnlock/DeepLinkDuringTeardown/SpawnReopenProcess/ReopenComplete -> app.py:40-89,165-195 (split pipe close vs mutex release)

  3. External boundary assumptions & paired regression tests:
     - Same-volume rename(2) swap & rollback backup retention -> tests/fv/test_addons_fv.py (test_addons_001_install_release_preserves_backup_when_swap_and_rollback_both_fail, test_addons_001_install_repository_preserves_backup_when_swap_and_rollback_both_fail), tests/app/test_addons_lifecycle_fixes.py, tests/app/test_addons_db160cdb_fixes.py
     - Stale refresh/scan fencing across Qt worker threads -> tests/fv/test_addons_fv.py (test_addons_002_stale_refresh_does_not_clobber_newer_catalog_or_popular), tests/app/test_addons_lifecycle_fixes.py, tests/app/test_addons_db160cdb_fixes.py
     - Case-insensitive Windows filesystem colliding IDs & config exclusivity -> tests/fv/test_addons_fv.py (test_addons_003_case_insensitive_busy_guard_prevents_concurrent_same_folder_install, test_addons_003_update_all_deduplicates_case_variant_ids), tests/app/test_addons_lifecycle_fixes.py
     - Startup QLocalServer deep-link buffering -> tests/app/test_addons_lifecycle_fixes.py (test_deep_link_delivered_during_startup_window_and_buffered_until_attach)
     - Concurrent settings.save() unique temp staging & Windows PermissionError retry -> tests/app/test_addons_db160cdb_fixes.py (test_settings_save_concurrent_writers_do_not_collide_on_partial, test_settings_save_cleans_up_unique_partial_on_replace_failure)
     - Atomic .install.json & fail-closed changed() + pre-swap recheck TOCTOU -> tests/fv/test_addons_wallpapers_icons_e01ca820_fv.py (test_addons_006_write_files_list_atomic_and_cleans_up_on_replace_failure, test_addons_006_changed_fails_closed_on_corrupt_or_non_dict_install_json, test_addons_007_window_update_emits_confirm_on_toctou_edit_and_allows_consent)
     - Reopen single-instance mutex handoff & --restart-wait -> tests/fv/test_addons_wallpapers_icons_e01ca820_fv.py (test_addons_008_main_with_reopen_closes_link_server_before_addons_wait, test_addons_008_send_to_open_window_default_timeout_is_10s), tests/app/test_addons_db160cdb_fixes.py
*)
EXTENDS Naturals, FiniteSets, AsyncAwait

CONSTANTS
    GuardPreserveBackupOnRollbackFail,
    GuardRefreshEpochFence,
    GuardBusyCasefold,
    GuardConfigExclusive,
    GuardScanSeqFence,
    GuardStartupLinkBuffer,
    GuardUniqueSettingsTemp,
    GuardAtomicFilesList,
    GuardRecheckChangedOnUpdate,
    GuardReopenTeardownFence,
    GuardAuthorEpochFence,
    GuardAuthorNameSafe

ReqIds == {"w_low", "w_up", "cfg"}
WidgetIds == {"w_low", "w_up"}
RefIds == {1, 2}
SetIds == {"s1", "s2"}

NormId(r) == IF r \in WidgetIds THEN "w" ELSE "cfg"

VARIABLES
    \* Install / update concurrency & swap state (window.py + operations.py)
    busy,
    configBusy,
    reqPc,
    diskState,
    backupLost,
    backupPreserved,
    folderRace,
    configRace,
    \* Catalog refresh & installed scan fencing (window.py)
    refreshPc,
    catalogEpoch,
    refEpoch,
    refScanSeq,
    refSawDisk,
    scanSeq,
    installedSeq,
    installedView,
    installedRegressed,
    addonsState,
    addonsEpoch,
    catalogRegressed,
    \* Startup deep-link server (app.py)
    linkState,
    linkDropped,
    \* Settings atomic save (settings.py)
    settingsPc,
    settingsCollision,
    \* .install.json & changed()-to-update() TOCTOU (db160cdb)
    wroteFilesList,
    filesListState,
    userEdited,
    updPc,
    silentOverwrite,
    \* reopen() teardown race (db160cdb)
    reopenPc,
    reopenLinkDropped,
    reopenLost,
    \* author page loadAuthor() epoch/req fence & avatar(author) path validation (19f66518)
    authorEpoch,
    authorReqState,
    authorReqEpoch,
    authorShownEpoch,
    authorAvatarPath

authorVars == <<authorEpoch, authorReqState, authorReqEpoch, authorShownEpoch, authorAvatarPath>>

vars == <<
    busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
    refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
    scanSeq, installedSeq, installedView, installedRegressed,
    addonsState, addonsEpoch, catalogRegressed,
    linkState, linkDropped,
    settingsPc, settingsCollision,
    wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
    reopenPc, reopenLinkDropped, reopenLost,
    authorEpoch, authorReqState, authorReqEpoch, authorShownEpoch, authorAvatarPath
>>

TypeOK ==
    /\ busy \subseteq ReqIds
    /\ configBusy \in BOOLEAN
    /\ reqPc \in [ReqIds -> {"idle", "active", "swapping", "finished"}]
    /\ diskState \in {"v1", "moving", "v2"}
    /\ backupLost \in BOOLEAN
    /\ backupPreserved \in BOOLEAN
    /\ folderRace \in BOOLEAN
    /\ configRace \in BOOLEAN
    /\ refreshPc \in [RefIds -> {"idle", "fetching", "scanned", "done"}]
    /\ catalogEpoch \in 0..2
    /\ refEpoch \in [RefIds -> 0..2]
    /\ refScanSeq \in [RefIds -> 0..2]
    /\ refSawDisk \in [RefIds -> {"none", "v1", "missing", "v2"}]
    /\ scanSeq \in 0..2
    /\ installedSeq \in 0..2
    /\ installedView \in {"none", "v1", "missing", "v2"}
    /\ installedRegressed \in BOOLEAN
    /\ addonsState \in {"loading", "ready", "failed"}
    /\ addonsEpoch \in 0..2
    /\ catalogRegressed \in BOOLEAN
    /\ linkState \in {"listening", "buffered", "attached", "delivered", "closed"}
    /\ linkDropped \in BOOLEAN
    /\ settingsPc \in [SetIds -> {"idle", "staged", "done"}]
    /\ settingsCollision \in BOOLEAN
    /\ wroteFilesList \in BOOLEAN
    /\ filesListState \in {"valid", "partial"}
    /\ userEdited \in BOOLEAN
    /\ updPc \in {"idle", "checked_clean", "prompted", "updated"}
    /\ silentOverwrite \in BOOLEAN
    /\ reopenPc \in {"running", "quitting", "pipe_closed", "spawned", "done"}
    /\ reopenLinkDropped \in BOOLEAN
    /\ reopenLost \in BOOLEAN
    /\ authorEpoch \in 1..2
    /\ authorReqState \in {"idle", "fetching", "done"}
    /\ authorReqEpoch \in 0..2
    /\ authorShownEpoch \in 0..2
    /\ authorAvatarPath \in {"none", "safe", "escaped"}

Init ==
    /\ busy = {}
    /\ configBusy = FALSE
    /\ reqPc = [r \in ReqIds |-> "idle"]
    /\ diskState = "v1"
    /\ backupLost = FALSE
    /\ backupPreserved = FALSE
    /\ folderRace = FALSE
    /\ configRace = FALSE
    /\ refreshPc = [i \in RefIds |-> "idle"]
    /\ catalogEpoch = 0
    /\ refEpoch = [i \in RefIds |-> 0]
    /\ refScanSeq = [i \in RefIds |-> 0]
    /\ refSawDisk = [i \in RefIds |-> "none"]
    /\ scanSeq = 0
    /\ installedSeq = 0
    /\ installedView = "none"
    /\ installedRegressed = FALSE
    /\ addonsState = "loading"
    /\ addonsEpoch = 0
    /\ catalogRegressed = FALSE
    /\ linkState = "listening"
    /\ linkDropped = FALSE
    /\ settingsPc = [s \in SetIds |-> "idle"]
    /\ settingsCollision = FALSE
    /\ wroteFilesList = FALSE
    /\ filesListState = "valid"
    /\ userEdited = FALSE
    /\ updPc = "idle"
    /\ silentOverwrite = FALSE
    /\ reopenPc = "running"
    /\ reopenLinkDropped = FALSE
    /\ reopenLost = FALSE
    /\ authorEpoch = 1
    /\ authorReqState = "idle"
    /\ authorReqEpoch = 0
    /\ authorShownEpoch = 0
    /\ authorAvatarPath = "none"

-----------------------------------------------------------------------------
(* 1. Install / Update Concurrency & Staged Swap (window.py, operations.py) *)
-----------------------------------------------------------------------------

CanStartReq(r) ==
    LET isExclusive == (r = "cfg")
        idConflict ==
            (GuardBusyCasefold /\ (\E b \in busy : NormId(b) = NormId(r)))
            \/ (~GuardBusyCasefold /\ r \in busy)
        exclConflict ==
            (GuardConfigExclusive /\ (configBusy \/ (isExclusive /\ busy /= {})))
    IN /\ linkState = "delivered"
       /\ \A s \in SetIds : settingsPc[s] = "done"
       /\ reqPc[r] = "idle"
       /\ ~idConflict
       /\ ~exclConflict

StartInstall(r) ==
    /\ CanStartReq(r)
    /\ busy' = busy \cup {r}
    /\ configBusy' = (configBusy \/ r = "cfg")
    /\ reqPc' = [reqPc EXCEPT ![r] = "active"]
    /\ folderRace' = (folderRace \/ \E b \in busy : NormId(b) = NormId(r))
    /\ configRace' = (configRace \/ (r = "cfg" /\ busy /= {}) \/ (r /= "cfg" /\ "cfg" \in busy))
    /\ UNCHANGED <<
        diskState, backupLost, backupPreserved,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

BeginSwap(r) ==
    /\ reqPc[r] = "active"
    /\ reqPc' = [reqPc EXCEPT ![r] = "swapping"]
    /\ diskState' = IF r \in WidgetIds THEN "moving" ELSE diskState
    /\ UNCHANGED <<
        busy, configBusy, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

CommitSwap(r) ==
    /\ reqPc[r] = "swapping"
    /\ reqPc' = [reqPc EXCEPT ![r] = "finished"]
    /\ busy' = busy \ {r}
    /\ configBusy' = IF r = "cfg" THEN FALSE ELSE configBusy
    /\ diskState' = IF r \in WidgetIds THEN "v2" ELSE diskState
    /\ UNCHANGED <<
        backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

SwapFailRollbackOk(r) ==
    /\ reqPc[r] = "swapping"
    /\ r \in WidgetIds
    /\ reqPc' = [reqPc EXCEPT ![r] = "finished"]
    /\ busy' = busy \ {r}
    /\ diskState' = "v1"
    /\ UNCHANGED <<
        configBusy, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

SwapFailRollbackFail(r) ==
    /\ reqPc[r] = "swapping"
    /\ r \in WidgetIds
    /\ reqPc' = [reqPc EXCEPT ![r] = "finished"]
    /\ busy' = busy \ {r}
    /\ diskState' = "v1"
    /\ backupLost' = (backupLost \/ ~GuardPreserveBackupOnRollbackFail)
    /\ backupPreserved' = (backupPreserved \/ GuardPreserveBackupOnRollbackFail)
    /\ UNCHANGED <<
        configBusy, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

-----------------------------------------------------------------------------
(* 2. Catalog Refresh & Monotonic Installed Scan Fencing (window.py)       *)
-----------------------------------------------------------------------------

StartRefresh(i) ==
    /\ linkState = "delivered"
    /\ \A s \in SetIds : settingsPc[s] = "done"
    /\ refreshPc[i] = "idle"
    /\ catalogEpoch < 2
    /\ refreshPc' = [refreshPc EXCEPT ![i] = "fetching"]
    /\ catalogEpoch' = catalogEpoch + 1
    /\ refEpoch' = [refEpoch EXCEPT ![i] = catalogEpoch + 1]
    /\ addonsState' = "loading"
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

RefreshScan(i) ==
    /\ refreshPc[i] = "fetching"
    /\ scanSeq < 2
    /\ refreshPc' = [refreshPc EXCEPT ![i] = "scanned"]
    /\ scanSeq' = scanSeq + 1
    /\ refScanSeq' = [refScanSeq EXCEPT ![i] = scanSeq + 1]
    /\ refSawDisk' = [refSawDisk EXCEPT ![i] = IF diskState = "moving" THEN "missing" ELSE diskState]
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        catalogEpoch, refEpoch,
        installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

RefreshDeliver(i, outcome) ==
    /\ refreshPc[i] = "scanned"
    /\ outcome \in {"ready", "failed"}
    /\ LET canUpdateInstalled == IF GuardScanSeqFence THEN refScanSeq[i] > installedSeq ELSE TRUE
           canUpdateCatalog   == IF GuardRefreshEpochFence THEN EpochValid(refEpoch[i], [state |-> "Alive", epoch |-> catalogEpoch]) ELSE TRUE
           staleInstalled     == refScanSeq[i] < installedSeq
           staleCatalog       == refEpoch[i] < catalogEpoch
       IN /\ refreshPc' = [refreshPc EXCEPT ![i] = "done"]
          /\ refEpoch' = [refEpoch EXCEPT ![i] = 0]
          /\ refScanSeq' = [refScanSeq EXCEPT ![i] = 0]
          /\ refSawDisk' = [refSawDisk EXCEPT ![i] = "none"]
          /\ installedSeq' = IF canUpdateInstalled THEN refScanSeq[i] ELSE installedSeq
          /\ installedView' = IF canUpdateInstalled THEN refSawDisk[i] ELSE installedView
          /\ installedRegressed' = (installedRegressed \/ (canUpdateInstalled /\ staleInstalled))
          /\ addonsState' = IF canUpdateCatalog THEN outcome ELSE addonsState
          /\ addonsEpoch' = IF canUpdateCatalog THEN refEpoch[i] ELSE addonsEpoch
          /\ catalogRegressed' = (catalogRegressed \/ (canUpdateCatalog /\ staleCatalog))
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        catalogEpoch, scanSeq,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

-----------------------------------------------------------------------------
(* 3. Startup Deep-Link Server Buffering (app.py)                          *)
-----------------------------------------------------------------------------

ReceiveLinkBeforeAttach ==
    /\ linkState = "listening"
    /\ linkState' = IF GuardStartupLinkBuffer THEN "buffered" ELSE "attached"
    /\ linkDropped' = (linkDropped \/ ~GuardStartupLinkBuffer)
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

AttachWindow ==
    /\ linkState \in {"listening", "buffered"}
    /\ linkState' = IF linkState = "buffered" THEN "delivered" ELSE "attached"
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

ReceiveLinkAfterAttach ==
    /\ linkState = "attached"
    /\ linkState' = "delivered"
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

CloseLinkServer ==
    /\ linkState = "delivered"
    /\ \A r \in ReqIds : reqPc[r] = "finished"
    /\ busy = {}
    /\ \A i \in RefIds : refreshPc[i] = "done"
    /\ \A s \in SetIds : settingsPc[s] = "done"
    /\ updPc = "updated"
    /\ reopenPc = "done"
    /\ authorReqState = "done"
    /\ linkState' = "closed"
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

-----------------------------------------------------------------------------
(* 4. Concurrent Settings Atomic Save (settings.py)                        *)
-----------------------------------------------------------------------------

StageSettings(s) ==
    /\ linkState = "delivered"
    /\ settingsPc[s] = "idle"
    /\ settingsPc' = [settingsPc EXCEPT ![s] = "staged"]
    /\ settingsCollision' =
        IF GuardUniqueSettingsTemp
        THEN settingsCollision
        ELSE (settingsCollision \/ \E o \in SetIds : o /= s /\ settingsPc[o] = "staged")
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

ReplaceSettings(s) ==
    /\ settingsPc[s] = "staged"
    /\ settingsPc' = [settingsPc EXCEPT ![s] = "done"]
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

-----------------------------------------------------------------------------
(* 5. [e01ca820/db160cdb] .install.json & changed()-to-update() TOCTOU     *)
-----------------------------------------------------------------------------

\* Sequenced after core install/refresh/settings finish so the cross-product stays tiny.
CoreSettled ==
    /\ linkState = "delivered"
    /\ \A r \in ReqIds : reqPc[r] = "finished"
    /\ busy = {}
    /\ \A i \in RefIds : refreshPc[i] = "done"
    /\ \A s \in SetIds : settingsPc[s] = "done"

WriteFilesList ==
    /\ CoreSettled
    /\ ~wroteFilesList
    /\ updPc = "idle"
    /\ wroteFilesList' = TRUE
    \* Non-atomic write_text() can leave a truncated/corrupt .install.json; atomic partial+replace stays valid.
    /\ filesListState' = IF GuardAtomicFilesList THEN "valid" ELSE "partial"
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

UserEditAddon ==
    /\ CoreSettled
    /\ ~userEdited
    /\ updPc \in {"idle", "checked_clean"}
    /\ userEdited' = TRUE
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

\* operations.changed(folder) called on GUI thread / CLI before update().
CheckChanged ==
    /\ CoreSettled
    /\ updPc = "idle"
    /\ IF filesListState = "partial"
       THEN \* Unpatched: except (OSError, ValueError): return False (fail-open!)
            updPc' = IF GuardAtomicFilesList THEN "prompted" ELSE "checked_clean"
       ELSE IF userEdited
            THEN updPc' = "prompted"
            ELSE updPc' = "checked_clean"
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

\* Worker runs update() -> shutil.rmtree(folder) after changed() returned False.
RunUpdateUnconfirmed ==
    /\ updPc = "checked_clean"
    /\ LET recheckDetects ==
               GuardRecheckChangedOnUpdate /\ userEdited /\ (filesListState /= "partial" \/ GuardAtomicFilesList)
       IN IF recheckDetects
          THEN /\ updPc' = "prompted"
               /\ UNCHANGED <<filesListState, silentOverwrite>>
          ELSE /\ updPc' = "updated"
               /\ filesListState' = "valid"
               /\ silentOverwrite' = (silentOverwrite \/ userEdited)
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, userEdited,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

ConfirmPromptedUpdate ==
    /\ updPc = "prompted"
    /\ updPc' = "updated"
    /\ filesListState' = "valid"
    /\ userEdited' = FALSE
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorVars
       >>

-----------------------------------------------------------------------------
(* 6. [e01ca820/db160cdb] reopen() Teardown & --restart-wait Race (app.py) *)
-----------------------------------------------------------------------------

TriggerReopen ==
    /\ CoreSettled
    /\ updPc = "updated"
    /\ reopenPc = "running"
    /\ reopenPc' = "quitting"
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenLinkDropped, reopenLost,
        authorVars
       >>

ClosePipeBeforeUnlock ==
    /\ reopenPc = "quitting"
    /\ reopenPc' = "pipe_closed"
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenLinkDropped, reopenLost,
        authorVars
       >>

DeepLinkDuringTeardown ==
    /\ reopenPc = "pipe_closed"
    /\ ~reopenLinkDropped
    /\ IF GuardReopenTeardownFence
       THEN /\ reopenPc' = "spawned"
            /\ UNCHANGED reopenLinkDropped
       ELSE /\ reopenLinkDropped' = TRUE
            /\ reopenPc' = "spawned"
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenLost,
        authorVars
       >>

SpawnReopenProcess ==
    /\ reopenPc = "pipe_closed"
    /\ reopenPc' = "spawned"
    /\ reopenLost' = (reopenLost \/ ~GuardReopenTeardownFence)
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenLinkDropped,
        authorVars
       >>

ReopenComplete ==
    /\ reopenPc = "spawned"
    /\ reopenPc' = "done"
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenLinkDropped, reopenLost,
        authorVars
       >>

-----------------------------------------------------------------------------
(* 7. [19f66518] Author Page loadAuthor() Fencing & avatar() Path Safety   *)
-----------------------------------------------------------------------------

AuthorStartLoad ==
    /\ CoreSettled
    /\ updPc = "updated"
    /\ reopenPc = "done"
    /\ authorReqState = "idle"
    /\ authorReqState' = "fetching"
    /\ authorReqEpoch' = authorEpoch
    /\ authorAvatarPath' = IF GuardAuthorNameSafe THEN "safe" ELSE "escaped"
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorEpoch, authorShownEpoch
       >>

AuthorRefreshBump ==
    /\ authorReqState = "fetching"
    /\ authorEpoch = 1
    /\ authorEpoch' = 2
    /\ authorShownEpoch' = 2
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorReqState, authorReqEpoch, authorAvatarPath
       >>

AuthorDeliverResult ==
    /\ authorReqState = "fetching"
    /\ authorReqState' = "done"
    /\ IF (~GuardAuthorEpochFence \/ authorReqEpoch = authorEpoch)
       THEN authorShownEpoch' = authorReqEpoch
       ELSE UNCHANGED authorShownEpoch
    /\ UNCHANGED <<
        busy, configBusy, reqPc, diskState, backupLost, backupPreserved, folderRace, configRace,
        refreshPc, catalogEpoch, refEpoch, refScanSeq, refSawDisk,
        scanSeq, installedSeq, installedView, installedRegressed,
        addonsState, addonsEpoch, catalogRegressed,
        linkState, linkDropped,
        settingsPc, settingsCollision,
        wroteFilesList, filesListState, userEdited, updPc, silentOverwrite,
        reopenPc, reopenLinkDropped, reopenLost,
        authorEpoch, authorReqEpoch, authorAvatarPath
       >>

-----------------------------------------------------------------------------
(* Terminal State & Next-State Relation                                    *)
-----------------------------------------------------------------------------

AllDone ==
    /\ \A r \in ReqIds : reqPc[r] = "finished"
    /\ busy = {}
    /\ \A i \in RefIds : refreshPc[i] = "done"
    /\ linkState = "closed"
    /\ \A s \in SetIds : settingsPc[s] = "done"
    /\ updPc = "updated"
    /\ reopenPc = "done"
    /\ authorReqState = "done"

ResetCycle ==
    /\ AllDone
    /\ busy' = {}
    /\ configBusy' = FALSE
    /\ reqPc' = [r \in ReqIds |-> "idle"]
    /\ diskState' = "v1"
    /\ backupLost' = FALSE
    /\ backupPreserved' = FALSE
    /\ folderRace' = FALSE
    /\ configRace' = FALSE
    /\ refreshPc' = [i \in RefIds |-> "idle"]
    /\ catalogEpoch' = 0
    /\ refEpoch' = [i \in RefIds |-> 0]
    /\ refScanSeq' = [i \in RefIds |-> 0]
    /\ refSawDisk' = [i \in RefIds |-> "none"]
    /\ scanSeq' = 0
    /\ installedSeq' = 0
    /\ installedView' = "none"
    /\ installedRegressed' = FALSE
    /\ addonsState' = "loading"
    /\ addonsEpoch' = 0
    /\ catalogRegressed' = FALSE
    /\ linkState' = "listening"
    /\ linkDropped' = FALSE
    /\ settingsPc' = [s \in SetIds |-> "idle"]
    /\ settingsCollision' = FALSE
    /\ wroteFilesList' = FALSE
    /\ filesListState' = "valid"
    /\ userEdited' = FALSE
    /\ updPc' = "idle"
    /\ silentOverwrite' = FALSE
    /\ reopenPc' = "running"
    /\ reopenLinkDropped' = FALSE
    /\ reopenLost' = FALSE
    /\ authorEpoch' = 1
    /\ authorReqState' = "idle"
    /\ authorReqEpoch' = 0
    /\ authorShownEpoch' = 0
    /\ authorAvatarPath' = "none"

Next ==
    \/ \E r \in ReqIds :
        \/ StartInstall(r)
        \/ BeginSwap(r)
        \/ CommitSwap(r)
        \/ SwapFailRollbackOk(r)
        \/ SwapFailRollbackFail(r)
    \/ \E i \in RefIds :
        \/ StartRefresh(i)
        \/ RefreshScan(i)
        \/ \E out \in {"ready", "failed"} : RefreshDeliver(i, out)
    \/ ReceiveLinkBeforeAttach
    \/ AttachWindow
    \/ ReceiveLinkAfterAttach
    \/ CloseLinkServer
    \/ \E s \in SetIds :
        \/ StageSettings(s)
        \/ ReplaceSettings(s)
    \/ WriteFilesList
    \/ UserEditAddon
    \/ CheckChanged
    \/ RunUpdateUnconfirmed
    \/ ConfirmPromptedUpdate
    \/ TriggerReopen
    \/ ClosePipeBeforeUnlock
    \/ DeepLinkDuringTeardown
    \/ SpawnReopenProcess
    \/ ReopenComplete
    \/ AuthorStartLoad
    \/ AuthorRefreshBump
    \/ AuthorDeliverResult
    \/ ResetCycle

Fairness ==
    /\ \A r \in ReqIds :
        /\ WF_vars(StartInstall(r))
        /\ WF_vars(BeginSwap(r))
        /\ WF_vars(CommitSwap(r))
    /\ \A i \in RefIds :
        /\ WF_vars(StartRefresh(i))
        /\ WF_vars(RefreshScan(i))
        /\ WF_vars(RefreshDeliver(i, "ready"))
    /\ WF_vars(ReceiveLinkBeforeAttach)
    /\ WF_vars(AttachWindow)
    /\ WF_vars(ReceiveLinkAfterAttach)
    /\ WF_vars(CloseLinkServer)
    /\ \A s \in SetIds :
        /\ WF_vars(StageSettings(s))
        /\ WF_vars(ReplaceSettings(s))
    /\ WF_vars(WriteFilesList)
    /\ WF_vars(CheckChanged)
    /\ WF_vars(RunUpdateUnconfirmed)
    /\ WF_vars(ConfirmPromptedUpdate)
    /\ WF_vars(TriggerReopen)
    /\ WF_vars(ClosePipeBeforeUnlock)
    /\ WF_vars(SpawnReopenProcess)
    /\ WF_vars(ReopenComplete)
    /\ WF_vars(AuthorStartLoad)
    /\ WF_vars(AuthorDeliverResult)

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------
(* Safety Invariants & Liveness Properties                                 *)
-----------------------------------------------------------------------------

NoAddonBackupLossInv      == ~backupLost
NoFolderRaceInv           == ~folderRace
NoConfigRaceInv           == ~configRace
NoInstalledRegressInv     == ~installedRegressed
NoCatalogRegressInv       == ~catalogRegressed
NoStartupLinkDropInv      == ~linkDropped
NoSettingsTempCollInv     == ~settingsCollision
NoSilentUserEditOverwriteInv == ~silentOverwrite
NoReopenLinkDropInv       == ~reopenLinkDropped
NoReopenTimeoutLossInv    == ~reopenLost
NoStaleAuthorClobberInv   == (authorEpoch = 2 /\ authorShownEpoch > 0) => authorShownEpoch = 2
NoAuthorAvatarEscapeInv   == authorAvatarPath /= "escaped"

EventuallyAllSettled      == <>AllDone
EventuallyLinkDelivered   == <>(linkState \in {"delivered", "closed"})

=============================================================================
