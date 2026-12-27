export const title = "CloudApiSession: Origin, Auth Epoch and Fail-Stop Parsing";

export const colors = {
  idle: "blue",
  signedIn: "teal",
  inFlight: "purple",
  broken: "pink",
};

const ACCT = { 0: "Signed out", 1: "Alice", 2: "Bob" };

export const state = (v) => {
  const ev = v.lastEvent;
  if (v.reqActive && v.reqOrigin === "ext" && v.reqAuthAttached) {
    return "External origin with leaked Bearer token";
  }
  if (v.acct !== 0 && v.keyOwner !== v.acct) {
    return `${ACCT[v.acct]} holding ${ACCT[v.keyOwner]} key`;
  }
  if (ev && ev[1] === "REPLY_200_SILENT_OK") {
    return "Corrupt 2xx emitted silent empty success";
  }
  if (ev && ev[1] === "AUTH_401_SIGNOUT" && ev[3] !== 0 && ev[2] !== ev[3]) {
    return "Stale 401 evicted active account";
  }
  if (v.reqActive) {
    return `${ACCT[v.acct]} with ${ACCT[v.reqCredAcct]} call in flight`;
  }
  return v.acct === 0 ? "Signed out and idle" : `${ACCT[v.acct]} signed in and idle`;
};

export const group = (v) => {
  const s = state(v);
  if (
    s.includes("leaked") ||
    s.includes("holding") ||
    s.includes("silent") ||
    s.includes("evicted")
  ) {
    return "broken";
  }
  if (v.reqActive) return "inFlight";
  return v.acct === 0 ? "idle" : "signedIn";
};

export const step = (action, from, to) => {
  if (action === "LoginAccount") return "sign in";
  if (action === "SignOutLocal") return "local sign out";
  if (action === "SendAuthRequest") return "send authenticated call";
  if (action === "ServerRedirectExternal") {
    return to.reqActive ? "302 redirect to external host" : "cross-origin redirect blocked";
  }
  if (action === "ServerReply200Json") return "200 JSON reply";
  if (action === "ServerReply200Corrupt") return "200 corrupt body";
  if (action === "ServerReply401") return "401 unauthorized";
  if (action === "AbortRequest") return "abort request";
  if (action === "ResetCycle") return null;
  return action;
};
