export const title = "BarReloadObsLifecycle: Widget-Only Reload Rollback and OBS Audio State";

export const colors = {
  idle: "blue",
  active: "teal",
  reloaded: "purple",
  broken: "pink",
};

export function group(v) {
  if (v.barCfgVer !== v.barShownVer) return "broken";
  if ((v.micSource === 0 && v.micMuted) || (v.lastEvent === "OBS_SWITCH_MIC2" && v.micMuted)) return "broken";
  if (v.lastEvent === "OBS_FAILED_REC_RESP" && !v.recActive) return "broken";
  if (v.obsReady) return "active";
  if (v.barShownVer === 2) return "reloaded";
  return "idle";
}

export function state(v) {
  if (v.barCfgVer !== v.barShownVer) return `Diverged bar cfg v${v.barCfgVer} vs shown v${v.barShownVer}`;
  if (v.micSource === 0 && v.micMuted) return "OBS empty mic stuck muted";
  if (v.lastEvent === "OBS_SWITCH_MIC2" && v.micMuted) return "OBS Mic2 inherited stale Mic1 mute";
  if (v.lastEvent === "OBS_FAILED_REC_RESP" && !v.recActive) return "OBS failed response wiped active recording";
  const barStr = `Bar v${v.barShownVer}${v.layoutBad ? " bad-layout" : ""}`;
  if (!v.obsReady) return `${barStr}, OBS offline`;
  const mic = v.micSource === 0 ? "none" : `Mic${v.micSource}${v.micMuted ? " muted" : ""}`;
  return `${barStr}, OBS ${mic}${v.recActive ? " rec" : ""}`;
}

export function step(action) {
  const labels = {
    LayoutBreaks: "layout QML breaks",
    LayoutRepaired: "layout QML fixed",
    WidgetOnlyReloadOk: "widget-only reload succeeds",
    WidgetOnlyReloadFail: "widget-only reload fails",
    ObsIdentify: "OBS identified",
    ObsMuteMic1: "mute Mic1",
    ObsStartRec: "start recording",
    ObsSwitchMic2: "switch special input to Mic2",
    ObsRemoveMic: "remove special input",
    ObsFailedRecResponse: "failed GetRecordStatus response",
    ObsDisconnect: "OBS disconnects",
    ResetCycle: "new cycle",
  };
  return labels[action] ?? action;
}
