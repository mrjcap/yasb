export const title = "CloudRestoreAtomicity: Lock, Crypto, Swap and Transfer Auth";

export const colors = {
  idle: "blue",
  working: "purple",
  ready: "teal",
  broken: "pink",
};

export const state = (v) => {
  if (v.workerRunning && v.lockOwner === "auto_backup") return "Auto-backup raced live restore worker";
  if (v.configState === "corrupt") return "Config directory left corrupt";
  if (v.transferAuth === "revoked_401") return "Transfer 401 left revoked session signed in";
  if (v.lockOwner === "auto_backup") return "Auto-backup holding config lock";
  if (v.restorePc === "downloading") return `Downloading ${v.blobIntegrity} snapshot`;
  if (v.restorePc === "decrypting") return `Decrypting ${v.blobIntegrity} snapshot`;
  if (v.restorePc === "swapping") return v.configState === "swapping" ? "Swapping config files" : "Preparing swap";
  if (v.restorePc === "done" && v.workerRunning) return "Cancelled restore draining worker";
  if (v.restorePc === "done") return v.configState === "restored" ? "Restore complete" : "Restore settled";
  return "Idle and bar running";
};

export const group = (v) => {
  const s = state(v);
  if (s.includes("raced") || s.includes("corrupt") || s.includes("revoked")) return "broken";
  if (v.restorePc === "idle" && v.lockOwner === "none") return "idle";
  if (v.restorePc === "done" && !v.workerRunning) return "ready";
  return "working";
};

export const step = (action, from, to) => {
  if (action === "StartRestore") return `start restore (${to.blobIntegrity})`;
  if (action === "Transfer401") return "transfer returns 401";
  if (action === "DownloadComplete") return "download finished";
  if (action === "CancelDuringDecrypt") return "cancel during decrypt";
  if (action === "DecryptAndVerify") return to.restorePc === "swapping" ? "decrypt verified" : "reject tampered blob";
  if (action === "BeginSwap") return "stop bar and begin swap";
  if (action === "CommitSwap") return "commit swap and restart bar";
  if (action === "SwapErrorRollback") return "swap error rollback";
  if (action === "AutoBackupTry") return "auto-backup acquires lock";
  if (action === "AutoBackupDone") return "auto-backup releases lock";
  if (action === "DeferredWorkerFinish") return "deferred worker exits";
  if (action === "ResetCycle") return null;
  return action;
};
