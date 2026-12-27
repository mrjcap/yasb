------------------------ MODULE CloudRestoreAtomicity ------------------------
(*
  Formal specification for YASB Cloud backup/restore mutual exclusion (cloud.lock),
  deferred QThread cleanup, STREAM AES-256-GCM verification before replace,
  safety-archive rollback, bar restart, and consistent 401 sign-out on transfer calls.

  REFINEMENT MAPPING
  Variables -> Production Code:
    - lockOwner        -> QLockFile("cloud.lock") holder ("none", "restore", "auto_backup")
                          src/core/cloud/workers.py:42-48; operations.py:210-218; run_auto_backup.py:92-95
    - workerRunning    -> Live DecryptWorker QThread (may outlive SHUTDOWN_WAIT_MS)
                          src/core/cloud/operations.py:40-100, 175-208
    - transferAuth     -> Session auth state during upload/download transfer ("valid", "revoked_401", "signed_out")
                          src/core/cloud/api.py:349-393
    - blobIntegrity    -> Downloaded .ysb blob validity ("none", "valid", "tampered")
                          src/core/cloud/encryption/stream.py:210-295
    - stagingState     -> .partial staging archive state ("none", "verified", "unverified")
                          src/core/cloud/encryption/stream.py:224-295
    - configState      -> %USERPROFILE%\.config\yasb state ("orig", "swapping", "restored", "corrupt")
                          src/core/cloud/restore.py:130-335
    - safetySaved      -> Pre-restore safety ZIP created in %LOCALAPPDATA%\YASB\cloud\safety
                          src/core/cloud/restore.py:99-128, 165-167
    - barState         -> Running state of YASB bar ("running", "stopped")
                          src/core/cloud/restore.py:390-411
    - restorePc        -> RestoreOperation phase
                          ("idle", "downloading", "decrypting", "swapping", "done")
    - lastEvent        -> Single-slot observable event (overwritten on every step; no sticky latch)

  Actions -> Production Code:
    - StartRestore(blob)       -> RestoreOperation.start() acquiring cloud.lock
    - Transfer401              -> ApiClient.download() / upload() receiving 401 Unauthorized
    - DownloadComplete         -> save_reply() writing downloaded .ysb and launching DecryptWorker
    - CancelDuringDecrypt      -> Operation.cancel() while QThread is still running
    - DecryptAndVerify         -> decrypt_snapshot() verifying all GCM frames before replace
    - BeginSwap                -> BarController.stop() + create_safety_archive() + _replace_files()
    - CommitSwap               -> _replace_files() finishes + BarController.start()
    - SwapErrorRollback        -> _replace_files() fails -> rollback from old/safety + BarController.start()
    - AutoBackupTry            -> run_auto_backup.py trying cloud.lock.tryLock(0)
    - DeferredWorkerFinish     -> _on_deferred_worker_finished() / wait_for_winding_down() unlocking lock
    - ResetCycle               -> Clean cyclic reset from quiescent state (no Stutter self-loop)

  Boundary Assumptions (verified empirically by spec/verify.py --contract):
    - Real Windows CNG bcrypt.dll AES-256-GCM encryption/decryption and tag mismatch detection.
    - Real QLockFile mutual exclusion and NTFS rename/rollback on temporary directories.
*)
EXTENDS Naturals, Sequences

CONSTANTS
    HoldLockUntilWorkerExits,
    VerifyAllFramesBeforeReplace,
    AtomicSwapWithSafetyRollback,
    WireTransferAuthFailure

LockOwners == {"none", "restore", "auto_backup"}
TransferAuths == {"valid", "revoked_401", "signed_out"}
BlobStates == {"none", "valid", "tampered"}
StagingStates == {"none", "verified", "unverified"}
ConfigStates == {"orig", "swapping", "restored", "corrupt"}
BarStates == {"running", "stopped"}
RestorePcs == {"idle", "downloading", "decrypting", "swapping", "done"}
EventTags == {
    "NONE",
    "RESTORE_START",
    "TRANSFER_401",
    "DL_DONE",
    "CANCEL_DEFER",
    "CANCEL_EARLY_UNLOCK",
    "DECRYPT_OK",
    "DECRYPT_REJECT",
    "DECRYPT_UNVERIFIED",
    "SWAP_BEGIN",
    "SWAP_COMMIT",
    "SWAP_ROLLBACK",
    "AUTO_LOCK",
    "AUTO_DONE",
    "DEFERRED_DONE"
}

VARIABLES
    lockOwner,
    workerRunning,
    transferAuth,
    blobIntegrity,
    stagingState,
    configState,
    safetySaved,
    barState,
    restorePc,
    lastEvent

vars == <<
    lockOwner, workerRunning, transferAuth, blobIntegrity, stagingState,
    configState, safetySaved, barState, restorePc, lastEvent
>>

Init ==
    /\ lockOwner = "none"
    /\ workerRunning = FALSE
    /\ transferAuth = "valid"
    /\ blobIntegrity = "none"
    /\ stagingState = "none"
    /\ configState = "orig"
    /\ safetySaved = FALSE
    /\ barState = "running"
    /\ restorePc = "idle"
    /\ lastEvent = <<"NONE", "none">>

StartRestore(blob) ==
    /\ blob \in {"valid", "tampered"}
    /\ restorePc = "idle"
    /\ lockOwner = "none"
    /\ transferAuth = "valid"
    /\ ~workerRunning
    /\ lockOwner' = "restore"
    /\ blobIntegrity' = blob
    /\ restorePc' = "downloading"
    /\ lastEvent' = <<"RESTORE_START", blob>>
    /\ UNCHANGED <<workerRunning, transferAuth, stagingState, configState, safetySaved, barState>>

(* Server answers 401 on download() or upload() transfer request *)
Transfer401 ==
    /\ restorePc = "downloading"
    /\ transferAuth = "valid"
    /\ restorePc' = "done"
    /\ lockOwner' = "none"
    /\ blobIntegrity' = "none"
    /\ transferAuth' = IF WireTransferAuthFailure THEN "signed_out" ELSE "revoked_401"
    /\ lastEvent' = <<"TRANSFER_401", transferAuth'>>
    /\ UNCHANGED <<workerRunning, stagingState, configState, safetySaved, barState>>

DownloadComplete ==
    /\ restorePc = "downloading"
    /\ restorePc' = "decrypting"
    /\ workerRunning' = TRUE
    /\ lastEvent' = <<"DL_DONE", blobIntegrity>>
    /\ UNCHANGED <<lockOwner, transferAuth, blobIntegrity, stagingState, configState, safetySaved, barState>>

(* User cancels restore while DecryptWorker QThread is still running *)
CancelDuringDecrypt ==
    /\ restorePc = "decrypting"
    /\ workerRunning
    /\ restorePc' = "done"
    /\ IF HoldLockUntilWorkerExits THEN
           /\ lastEvent' = <<"CANCEL_DEFER", lockOwner>>
           /\ UNCHANGED <<lockOwner, workerRunning, transferAuth, blobIntegrity, stagingState, configState, safetySaved, barState>>
       ELSE
           /\ lockOwner' = "none"
           /\ lastEvent' = <<"CANCEL_EARLY_UNLOCK", "none">>
           /\ UNCHANGED <<workerRunning, transferAuth, blobIntegrity, stagingState, configState, safetySaved, barState>>

(* DecryptWorker finishes decrypt_snapshot() *)
DecryptAndVerify ==
    /\ restorePc = "decrypting"
    /\ workerRunning
    /\ IF blobIntegrity = "valid" THEN
           /\ stagingState' = "verified"
           /\ restorePc' = "swapping"
           /\ lastEvent' = <<"DECRYPT_OK", "valid">>
           /\ UNCHANGED <<lockOwner, workerRunning, transferAuth, blobIntegrity, configState, safetySaved, barState>>
       ELSE IF VerifyAllFramesBeforeReplace THEN
           /\ workerRunning' = FALSE
           /\ lockOwner' = "none"
           /\ blobIntegrity' = "none"
           /\ stagingState' = "none"
           /\ restorePc' = "done"
           /\ lastEvent' = <<"DECRYPT_REJECT", "tampered">>
           /\ UNCHANGED <<transferAuth, configState, safetySaved, barState>>
       ELSE
           /\ stagingState' = "unverified"
           /\ restorePc' = "swapping"
           /\ lastEvent' = <<"DECRYPT_UNVERIFIED", "tampered">>
           /\ UNCHANGED <<lockOwner, workerRunning, transferAuth, blobIntegrity, configState, safetySaved, barState>>

BeginSwap ==
    /\ restorePc = "swapping"
    /\ configState = "orig"
    /\ barState' = "stopped"
    /\ safetySaved' = AtomicSwapWithSafetyRollback
    /\ configState' = "swapping"
    /\ lastEvent' = <<"SWAP_BEGIN", stagingState>>
    /\ UNCHANGED <<lockOwner, workerRunning, transferAuth, blobIntegrity, stagingState, restorePc>>

CommitSwap ==
    /\ restorePc = "swapping"
    /\ configState = "swapping"
    /\ configState' = IF stagingState = "verified" THEN "restored" ELSE "corrupt"
    /\ barState' = "running"
    /\ workerRunning' = FALSE
    /\ lockOwner' = "none"
    /\ stagingState' = "none"
    /\ blobIntegrity' = "none"
    /\ restorePc' = "done"
    /\ lastEvent' = <<"SWAP_COMMIT", configState'>>
    /\ UNCHANGED <<transferAuth, safetySaved>>

SwapErrorRollback ==
    /\ restorePc = "swapping"
    /\ configState = "swapping"
    /\ configState' = IF safetySaved THEN "orig" ELSE "corrupt"
    /\ barState' = "running"
    /\ workerRunning' = FALSE
    /\ lockOwner' = "none"
    /\ stagingState' = "none"
    /\ blobIntegrity' = "none"
    /\ restorePc' = "done"
    /\ lastEvent' = <<"SWAP_ROLLBACK", configState'>>
    /\ UNCHANGED <<transferAuth, safetySaved>>

AutoBackupTry ==
    /\ lockOwner = "none"
    /\ transferAuth = "valid"
    /\ lockOwner' = "auto_backup"
    /\ lastEvent' = <<"AUTO_LOCK", "auto_backup">>
    /\ UNCHANGED <<workerRunning, transferAuth, blobIntegrity, stagingState, configState, safetySaved, barState, restorePc>>

AutoBackupDone ==
    /\ lockOwner = "auto_backup"
    /\ lockOwner' = "none"
    /\ lastEvent' = <<"AUTO_DONE", "none">>
    /\ UNCHANGED <<workerRunning, transferAuth, blobIntegrity, stagingState, configState, safetySaved, barState, restorePc>>

DeferredWorkerFinish ==
    /\ restorePc = "done"
    /\ workerRunning
    /\ workerRunning' = FALSE
    /\ lockOwner' = IF lockOwner = "restore" THEN "none" ELSE lockOwner
    /\ blobIntegrity' = "none"
    /\ stagingState' = "none"
    /\ lastEvent' = <<"DEFERRED_DONE", lockOwner'>>
    /\ UNCHANGED <<transferAuth, configState, safetySaved, barState, restorePc>>

ResetCycle ==
    /\ restorePc = "done"
    /\ ~workerRunning
    /\ lockOwner = "none"
    /\ restorePc' = "idle"
    /\ transferAuth' = "valid"
    /\ configState' = "orig"
    /\ safetySaved' = FALSE
    /\ barState' = "running"
    /\ lastEvent' = <<"NONE", "none">>
    /\ UNCHANGED <<lockOwner, workerRunning, blobIntegrity, stagingState>>

Next ==
    \/ \E b \in {"valid", "tampered"} : StartRestore(b)
    \/ Transfer401
    \/ DownloadComplete
    \/ CancelDuringDecrypt
    \/ DecryptAndVerify
    \/ BeginSwap
    \/ CommitSwap
    \/ SwapErrorRollback
    \/ AutoBackupTry
    \/ AutoBackupDone
    \/ DeferredWorkerFinish
    \/ ResetCycle

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(DownloadComplete)
    /\ WF_vars(DecryptAndVerify)
    /\ WF_vars(BeginSwap)
    /\ WF_vars(CommitSwap)
    /\ WF_vars(SwapErrorRollback)
    /\ WF_vars(AutoBackupDone)
    /\ WF_vars(DeferredWorkerFinish)
    /\ WF_vars(ResetCycle)

(* ---- Safety Invariants ---- *)

TypeOK ==
    /\ lockOwner \in LockOwners
    /\ workerRunning \in BOOLEAN
    /\ transferAuth \in TransferAuths
    /\ blobIntegrity \in BlobStates
    /\ stagingState \in StagingStates
    /\ configState \in ConfigStates
    /\ safetySaved \in BOOLEAN
    /\ barState \in BarStates
    /\ restorePc \in RestorePcs
    /\ Len(lastEvent) = 2
    /\ lastEvent[1] \in EventTags

NoConcurrentConfigMutation ==
    ~(workerRunning /\ lockOwner = "auto_backup")

NoCorruptConfig ==
    configState /= "corrupt"

BarRunningWhenDone ==
    restorePc = "done" => barState = "running"

AuthFailureConsistentAcrossTransfers ==
    transferAuth /= "revoked_401"

(* ---- Temporal Liveness ---- *)

EventuallyLockReleasedAndBarUp ==
    []((lockOwner /= "none" \/ workerRunning \/ barState = "stopped") =>
       <>(lockOwner = "none" /\ ~workerRunning /\ barState = "running"))

=============================================================================
