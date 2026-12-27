export const title = "CliIpcFailStop: CLI Exit Codes, Pipe Handles and Reload Lock";

export const colors = {
  idle: "blue",
  active: "teal",
  busy: "purple",
  broken: "pink",
};

export const state = (v) => {
  if (v.clientCmd !== "none" && v.clientExit === 0 && v.clientFault !== "none") {
    return `Silent exit 0 after ${v.clientFault} in ${v.clientCmd}`;
  }
  if (v.serverState === "stopped" && v.stopEventHandles > 0) {
    return `Stopped pipe server leaked ${v.stopEventHandles} Win32 event`;
  }
  if (v.barActive > 1) {
    return "Duplicate YASB bar instances active";
  }
  if (v.clientCmd !== "none") {
    if (v.clientExit === 2) return `Running ${v.clientCmd} with ${v.clientFault}`;
    return `${v.clientCmd} exited ${v.clientExit}`;
  }
  if (v.reloadState !== "idle") return `Reload ${v.reloadState}`;
  return `Pipe server ${v.serverState}`;
};

export const group = (v) => {
  const s = state(v);
  if (s.includes("Silent") || s.includes("leaked") || s.includes("Duplicate")) return "broken";
  if (v.clientCmd !== "none" || v.reloadState !== "idle" || v.serverState === "stopping") return "busy";
  return v.serverState === "listening" ? "active" : "idle";
};

export const step = (action, from, to) => {
  if (action === "ServerStart") return "start pipe server";
  if (action === "ServerStopBegin") return "stop pipe server";
  if (action === "ServerStopFinish") return "pipe server exits";
  if (action === "ClientInvoke") return `invoke ${to.clientCmd}`;
  if (action === "ClientFinish") return `cli exits ${to.clientExit}`;
  if (action === "ClientClear") return "cli returns to shell";
  if (action === "ReloadSpawnReplacement") return "spawn reload replacement";
  if (action === "ReloadWaiterTimeout") return "replacement timed out";
  if (action === "ReloadOldExitOrAbort") return to.reloadState === "idle" ? "abort reload" : "old bar exits";
  if (action === "ReloadNewAcquire") return "new bar acquires mutex";
  if (action === "ResetCycle") return null;
  return action;
};
