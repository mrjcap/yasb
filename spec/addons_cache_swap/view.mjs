export const title = "AddonsCacheSwap: Index Cache Fencing and Atomic Safe Swap";

export const colors = {
  idle: "blue",
  working: "purple",
  ready: "teal",
  broken: "pink",
};

export const state = (v) => {
  if (v.targetState === "new_unsafe") return "Unsafe ZIP payload installed";
  if (v.swapPhase === "idle" && v.targetState === "missing") return "Target folder destroyed without rollback";
  if (v.cacheState === "error") return "Transient error stuck in index cache";
  if (v.swapPhase === "moved_old") return "Swapping live folder";
  if (v.swapPhase === "staged") return "Archive staged";
  if (v.fPc[1] === "fetching" || v.fPc[2] === "fetching") {
    return `Fetching index epoch ${v.cacheEpoch}`;
  }
  if (v.targetState === "new_clean") return "Clean addon installed";
  return v.cacheState === "empty" ? `Cache empty epoch ${v.cacheEpoch}` : `Cache ${v.cacheState} from ${v.cacheSource}`;
};

export const group = (v) => {
  const s = state(v);
  if (s.includes("Unsafe") || s.includes("destroyed") || s.includes("error")) return "broken";
  if (v.swapPhase !== "idle" || v.fPc[1] === "fetching" || v.fPc[2] === "fetching") return "working";
  if (v.targetState === "new_clean" || v.cacheState === "fresh") return "ready";
  return "idle";
};

export const step = (action, from, to) => {
  if (action === "FetchStart") return "start index fetch";
  if (action === "ForgetIndex") return "forget index cache";
  if (action === "FetchCommit") return "finish index fetch";
  if (action === "BeginInstall") return "begin addon install";
  if (action === "StageAndValidate") return to.swapPhase === "staged" ? "stage archive" : "reject unsafe archive";
  if (action === "MoveOldToBackup") return "move old folder aside";
  if (action === "CommitSwap") return "commit new folder";
  if (action === "FailSwapAndRollback") return "swap fails and rolls back";
  if (action === "ResetCycle") return null;
  return action;
};
