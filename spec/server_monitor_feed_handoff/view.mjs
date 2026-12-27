export const title = "ServerMonitorFeedHandoff: Multi-Widget CRUD and Atomic Persistence";

export const colors = {
  idle: "blue",
  loading: "purple",
  ready: "teal",
  broken: "pink",
};

const fmtSet = (s) => {
  if (!Array.isArray(s) || s.length === 0) return "none";
  return [...s].sort().map((n) => "S" + n).join("+");
};

export function group(v) {
  if (v.diskState === "corrupt" || v.lastEvent === "W2_CLOBBERED_FRESH") return "broken";
  if (v.feedLoading && !v.workerAlive) return "broken";
  if (v.feedLoading) return "loading";
  if (v.feedStatuses.length > 0) return "ready";
  return "idle";
}

export function state(v) {
  if (v.diskState === "corrupt") return "Corrupt JSON left on disk after crash";
  if (v.lastEvent === "W2_CLOBBERED_FRESH") return "Widget 2 clobbered fresh S2 result";
  if (v.feedLoading && !v.workerAlive) return "Loading stuck TRUE after worker crash";
  const saved = fmtSet(v.savedSet);
  const st = fmtSet(v.feedStatuses);
  if (v.feedLoading) return `Checking ${saved} (cached ${st}, w2=${v.w2Pending ? "pending" : "joined"})`;
  if (v.w2Pending) return `Ready ${saved} (cached ${st}, w2 pending)`;
  return `Idle ${saved} (cached ${st})`;
}

export function step(action) {
  const labels = {
    PopulateS1: "check S1 finishes",
    AddS2Widget1Handoff: "add S2 (widget 1 handoff)",
    RemoveS1Widget1Handoff: "remove S1 (widget 1 handoff)",
    WorkerFinish: "worker finishes S2 check",
    WorkerDispatchCrash: "run_in_worker raises",
    Widget2LateHandoff: "widget 2 joins shared feed",
    SaveDiskCrash: "crash during JSON save",
    ResetCycle: "new cycle",
  };
  return labels[action] ?? action;
}
