------------------------ MODULE AddonsCacheSwap ------------------------
(*
  Formal specification for YASB Addons index cache epoch fencing,
  archive member sanitization (.exe/.dll trailing-space/dot & traversal),
  and atomic staged folder swap with rollback.

  REFINEMENT MAPPING
  Variables -> Production Code:
    - cacheEpoch      -> Monotonic epoch incremented in forget_index()
                         src/core/addons/operations.py:253-286
    - cacheState      -> Cached index state ("empty", "fresh", "stale", "error")
                         src/core/addons/operations.py:253-286
    - cacheSource     -> Global index_source ("none", "github", "mirror")
                         src/core/addons/operations.py:44, 253-286
    - cacheValEpoch   -> Epoch that produced the current cache entry (0 if empty)
    - fPc[i]          -> Concurrent fetcher worker i in {1, 2} ("idle", "fetching")
                         src/core/addons/operations.py:253-286; window.py:268-305
    - fStartEpoch[i]  -> cacheEpoch captured when fetcher i started network call
    - fVal[i]         -> Result fetched by worker i ("none", "stale", "fresh", "error")
    - fSrc[i]         -> Origin that answered worker i ("none", "github", "mirror")
    - swapPhase       -> _swap_staged / copy_builtin phase ("idle", "staged", "moved_old")
                         src/core/addons/operations.py:350-384, 553-563
    - targetState     -> Live addon folder on disk ("old", "missing", "new_clean", "new_unsafe")
                         src/core/addons/operations.py:350-563
    - backupState     -> Rollback backup folder on disk ("none", "old")
                         src/core/addons/operations.py:352-384
    - pendingZip      -> Incoming ZIP archive class ("none", "clean", "trailing_exe", "traversal")
                         src/core/addons/operations.py:400-495
    - lastEvent       -> Single-slot observable event (overwritten on every step; no sticky latch)

  Actions -> Production Code:
    - FetchStart(i, val, src) -> addons_index() / _index() cache miss starting HTTP fetch
    - ForgetIndex             -> forget_index() clearing cache and bumping cacheEpoch
    - FetchCommit(i)          -> Fetcher committing result + index_source into cache
    - BeginInstall(z)         -> install_release / install_repository / copy_builtin starting
    - StageAndValidate        -> ZIP member validation & extraction into staging directory
    - MoveOldToBackup         -> folder.rename(backup) (or pre-fix rmtree in copy_builtin)
    - CommitSwap              -> staged.rename(folder)
    - FailSwapAndRollback     -> Exception during copy/rename triggering rollback
    - ResetCycle              -> Clean cyclic reset from quiescent state (no Stutter self-loop)

  Boundary Assumptions (verified empirically by spec/verify.py --contract):
    - Windows CreateFile trailing dot/space stripping and zipfile extraction are tested live
      on real Windows NTFS in tests/ and spec/verify.py --contract.
    - FileStore.dataPath ADS colon and reserved device name rejection are tested directly in
      unit and contract tests against real PureWindowsPath/FileStore.
*)
EXTENDS Naturals, Sequences

CONSTANTS
    FenceIndexCacheEpoch,
    ValidateArchiveMembers,
    AtomicSwapWithRollback

Workers == {1, 2}
MaxEpoch == 2

CacheStates == {"empty", "fresh", "stale", "error"}
Sources == {"none", "github", "mirror"}
WorkerPcs == {"idle", "fetching"}
SwapPhases == {"idle", "staged", "moved_old"}
TargetStates == {"old", "missing", "new_clean", "new_unsafe"}
BackupStates == {"none", "old"}
ZipKinds == {"none", "clean", "trailing_exe", "traversal"}
EventTags == {
    "NONE",
    "FETCH_START",
    "FORGET_INDEX",
    "CACHE_COMMIT",
    "CACHE_DROP",
    "INSTALL_BEGIN",
    "STAGE_OK",
    "STAGE_REJECT",
    "MOVE_OLD",
    "SWAP_COMMIT",
    "SWAP_ROLLBACK"
}

VARIABLES
    cacheEpoch,
    cacheState,
    cacheSource,
    cacheValEpoch,
    fPc,
    fStartEpoch,
    fVal,
    fSrc,
    swapPhase,
    targetState,
    backupState,
    pendingZip,
    lastEvent

vars == <<
    cacheEpoch, cacheState, cacheSource, cacheValEpoch,
    fPc, fStartEpoch, fVal, fSrc,
    swapPhase, targetState, backupState, pendingZip,
    lastEvent
>>

Init ==
    /\ cacheEpoch = 1
    /\ cacheState = "empty"
    /\ cacheSource = "none"
    /\ cacheValEpoch = 0
    /\ fPc = [i \in Workers |-> "idle"]
    /\ fStartEpoch = [i \in Workers |-> 0]
    /\ fVal = [i \in Workers |-> "none"]
    /\ fSrc = [i \in Workers |-> "none"]
    /\ swapPhase = "idle"
    /\ targetState = "old"
    /\ backupState = "none"
    /\ pendingZip = "none"
    /\ lastEvent = <<"NONE", 0, "none">>

(* Worker 1 starts in epoch 1 (stale/error); worker 2 starts in epoch 2 (fresh) after ForgetIndex *)
FetchStart(i, val, src) ==
    /\ i \in Workers
    /\ fPc[i] = "idle"
    /\ cacheState = "empty"
    /\ swapPhase = "idle"
    /\ pendingZip = "none"
    /\ targetState = "old"
    /\ ((i = 1 /\ cacheEpoch = 1 /\ ((val = "stale" /\ src = "mirror") \/ (val = "error" /\ src = "none")))
        \/ (i = 2 /\ cacheEpoch = 2 /\ val = "fresh" /\ src = "github"))
    /\ fPc' = [fPc EXCEPT ![i] = "fetching"]
    /\ fStartEpoch' = [fStartEpoch EXCEPT ![i] = cacheEpoch]
    /\ fVal' = [fVal EXCEPT ![i] = val]
    /\ fSrc' = [fSrc EXCEPT ![i] = src]
    /\ lastEvent' = <<"FETCH_START", i, val>>
    /\ UNCHANGED <<cacheEpoch, cacheState, cacheSource, cacheValEpoch, swapPhase, targetState, backupState, pendingZip>>

(* forget_index() clears cache and advances epoch *)
ForgetIndex ==
    /\ cacheEpoch < MaxEpoch
    /\ (cacheState /= "empty" \/ \E i \in Workers : fPc[i] = "fetching")
    /\ cacheEpoch' = cacheEpoch + 1
    /\ cacheState' = "empty"
    /\ cacheSource' = "none"
    /\ cacheValEpoch' = 0
    /\ lastEvent' = <<"FORGET_INDEX", cacheEpoch + 1, "empty">>
    /\ UNCHANGED <<fPc, fStartEpoch, fVal, fSrc, swapPhase, targetState, backupState, pendingZip>>

(* Fetcher completes and attempts to populate cache + index_source *)
FetchCommit(i) ==
    /\ i \in Workers
    /\ fPc[i] = "fetching"
    /\ fPc' = [fPc EXCEPT ![i] = "idle"]
    /\ fStartEpoch' = [fStartEpoch EXCEPT ![i] = 0]
    /\ fVal' = [fVal EXCEPT ![i] = "none"]
    /\ fSrc' = [fSrc EXCEPT ![i] = "none"]
    /\ IF FenceIndexCacheEpoch THEN
           IF fStartEpoch[i] = cacheEpoch /\ fVal[i] /= "error" THEN
               /\ cacheState' = fVal[i]
               /\ cacheSource' = fSrc[i]
               /\ cacheValEpoch' = fStartEpoch[i]
               /\ lastEvent' = <<"CACHE_COMMIT", i, fVal[i]>>
           ELSE
               (* Uniform guard-abort: drop stale pre-forget result and never cache transient error *)
               /\ lastEvent' = <<"CACHE_DROP", i, fVal[i]>>
               /\ UNCHANGED <<cacheState, cacheSource, cacheValEpoch>>
       ELSE
           (* Pre-fix @cache + global index_source: overwrites cache even after cache_clear() and caches errors *)
           /\ cacheState' = fVal[i]
           /\ cacheSource' = IF fVal[i] = "error" THEN cacheSource ELSE fSrc[i]
           /\ cacheValEpoch' = fStartEpoch[i]
           /\ lastEvent' = <<"CACHE_COMMIT", i, fVal[i]>>
    /\ UNCHANGED <<cacheEpoch, swapPhase, targetState, backupState, pendingZip>>

(* Begin addon install / copy_builtin *)
BeginInstall(z) ==
    /\ z \in {"clean", "trailing_exe", "traversal"}
    /\ swapPhase = "idle"
    /\ targetState = "old"
    /\ pendingZip = "none"
    /\ cacheEpoch = 1
    /\ cacheState = "empty"
    /\ \A i \in Workers : fPc[i] = "idle"
    /\ pendingZip' = z
    /\ lastEvent' = <<"INSTALL_BEGIN", 0, z>>
    /\ UNCHANGED <<cacheEpoch, cacheState, cacheSource, cacheValEpoch, fPc, fStartEpoch, fVal, fSrc,
                   swapPhase, targetState, backupState>>

(* Stage and validate archive members before touching live folder *)
StageAndValidate ==
    /\ swapPhase = "idle"
    /\ pendingZip /= "none"
    /\ IF ValidateArchiveMembers THEN
           IF pendingZip = "clean" THEN
               /\ swapPhase' = "staged"
               /\ lastEvent' = <<"STAGE_OK", 0, pendingZip>>
               /\ UNCHANGED <<cacheEpoch, cacheState, cacheSource, cacheValEpoch, fPc, fStartEpoch, fVal, fSrc,
                              pendingZip, targetState, backupState>>
           ELSE
               (* Uniform guard-abort: reject trailing-space .exe/.dll or traversal archive *)
               /\ pendingZip' = "none"
               /\ lastEvent' = <<"STAGE_REJECT", 0, pendingZip>>
               /\ UNCHANGED <<cacheEpoch, cacheState, cacheSource, cacheValEpoch, fPc, fStartEpoch, fVal, fSrc,
                              swapPhase, targetState, backupState>>
       ELSE
           (* Pre-fix install_repository/install_release: accepts trailing_exe and traversal *)
           /\ swapPhase' = "staged"
           /\ lastEvent' = <<"STAGE_OK", 0, pendingZip>>
           /\ UNCHANGED <<cacheEpoch, cacheState, cacheSource, cacheValEpoch, fPc, fStartEpoch, fVal, fSrc,
                          pendingZip, targetState, backupState>>

(* Move old folder aside to backup (or pre-fix copy_builtin destructive rmtree) *)
MoveOldToBackup ==
    /\ swapPhase = "staged"
    /\ swapPhase' = "moved_old"
    /\ targetState' = "missing"
    /\ backupState' = IF AtomicSwapWithRollback THEN "old" ELSE "none"
    /\ lastEvent' = <<"MOVE_OLD", 0, pendingZip>>
    /\ UNCHANGED <<cacheEpoch, cacheState, cacheSource, cacheValEpoch, fPc, fStartEpoch, fVal, fSrc, pendingZip>>

(* Commit staged folder into live target *)
CommitSwap ==
    /\ swapPhase = "moved_old"
    /\ swapPhase' = "idle"
    /\ targetState' = IF pendingZip = "clean" THEN "new_clean" ELSE "new_unsafe"
    /\ backupState' = "none"
    /\ pendingZip' = "none"
    /\ lastEvent' = <<"SWAP_COMMIT", 0, pendingZip>>
    /\ UNCHANGED <<cacheEpoch, cacheState, cacheSource, cacheValEpoch, fPc, fStartEpoch, fVal, fSrc>>

(* Failure mid-swap: rollback restores target from backup if AtomicSwapWithRollback *)
FailSwapAndRollback ==
    /\ swapPhase = "moved_old"
    /\ swapPhase' = "idle"
    /\ targetState' = IF backupState = "old" THEN "old" ELSE "missing"
    /\ backupState' = "none"
    /\ pendingZip' = "none"
    /\ lastEvent' = <<"SWAP_ROLLBACK", 0, pendingZip>>
    /\ UNCHANGED <<cacheEpoch, cacheState, cacheSource, cacheValEpoch, fPc, fStartEpoch, fVal, fSrc>>

(* Clean cyclic reset from quiescent state *)
ResetCycle ==
    /\ swapPhase = "idle"
    /\ pendingZip = "none"
    /\ \A i \in Workers : fPc[i] = "idle"
    /\ (cacheEpoch = MaxEpoch \/ targetState /= "old" \/ cacheState /= "empty")
    /\ cacheEpoch' = 1
    /\ cacheState' = "empty"
    /\ cacheSource' = "none"
    /\ cacheValEpoch' = 0
    /\ targetState' = "old"
    /\ backupState' = "none"
    /\ lastEvent' = <<"NONE", 0, "none">>
    /\ UNCHANGED <<fPc, fStartEpoch, fVal, fSrc, swapPhase, pendingZip>>

Next ==
    \/ \E i \in Workers, val \in {"stale", "fresh", "error"}, src \in Sources : FetchStart(i, val, src)
    \/ ForgetIndex
    \/ \E i \in Workers : FetchCommit(i)
    \/ \E z \in {"clean", "trailing_exe", "traversal"} : BeginInstall(z)
    \/ StageAndValidate
    \/ MoveOldToBackup
    \/ CommitSwap
    \/ FailSwapAndRollback
    \/ ResetCycle

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ \A i \in Workers : WF_vars(FetchCommit(i))
    /\ WF_vars(StageAndValidate)
    /\ WF_vars(MoveOldToBackup)
    /\ WF_vars(CommitSwap)
    /\ WF_vars(FailSwapAndRollback)
    /\ WF_vars(ResetCycle)

(* ---- Safety Invariants ---- *)

TypeOK ==
    /\ cacheEpoch \in 1..MaxEpoch
    /\ cacheState \in CacheStates
    /\ cacheSource \in Sources
    /\ cacheValEpoch \in 0..MaxEpoch
    /\ fPc \in [Workers -> WorkerPcs]
    /\ fStartEpoch \in [Workers -> 0..MaxEpoch]
    /\ fVal \in [Workers -> {"none", "stale", "fresh", "error"}]
    /\ fSrc \in [Workers -> Sources]
    /\ swapPhase \in SwapPhases
    /\ targetState \in TargetStates
    /\ backupState \in BackupStates
    /\ pendingZip \in ZipKinds
    /\ Len(lastEvent) = 3
    /\ lastEvent[1] \in EventTags

(* Cache must never retain a transient error *)
NoTransientErrorCached ==
    cacheState /= "error"

(* Cache value and index_source must always match *)
NoSourceMismatch ==
    /\ (cacheState = "fresh" => cacheSource = "github")
    /\ (cacheState = "stale" => cacheSource = "mirror")
    /\ (cacheState = "empty" => cacheSource = "none")

(* A populated cache entry must belong to the current cacheEpoch (no pre-forget repopulation) *)
NoStaleRepopulationAfterForget ==
    cacheState /= "empty" => cacheValEpoch = cacheEpoch

(* Malicious trailing-space .exe/.dll or path-traversal ZIP must never reach live target *)
NoUnsafePayloadInstalled ==
    targetState /= "new_unsafe"

(* When swap is idle, live target folder must never be left missing/destroyed *)
NoHalfDestroyedTarget ==
    swapPhase = "idle" => targetState /= "missing"

(* ---- Temporal Liveness ---- *)

EventuallyQuiescent ==
    /\ \A i \in Workers : [](fPc[i] = "fetching" => <>(fPc[i] = "idle"))
    /\ [](swapPhase /= "idle" => <>(swapPhase = "idle"))

=============================================================================
