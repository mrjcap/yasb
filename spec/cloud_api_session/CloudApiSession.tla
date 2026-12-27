------------------------ MODULE CloudApiSession ------------------------
(*
  Formal specification for YASB Cloud HTTP ApiClient + Session auth,
  cross-origin redirect confinement, session-epoch 401 fencing,
  corrupt 2xx fail-stop parsing, and paired DPAPI disk persistence.

  REFINEMENT MAPPING
  Variables -> Production Code:
    - acct            -> Session.tokens.user_id (0=signed_out, 1=alice, 2=bob)
                         src/core/cloud/session.py:72-125
    - sessionGen      -> Session auth generation counter (monotonically advanced on login/sign_out)
                         src/core/cloud/session.py, src/core/cloud/api.py
    - keyOwner        -> Owner account of Session.master_key in memory (0=none, 1=alice, 2=bob)
                         src/core/cloud/session.py:80-115
    - diskSessionAcct -> Account persisted in DPAPI session.bin (0=none, 1=alice, 2=bob)
                         src/core/cloud/session.py:137-180
    - diskVaultAcct   -> Account persisted in DPAPI vault.bin (0=none, 1=alice, 2=bob)
                         src/core/cloud/session.py:137-180
    - reqActive       -> Live tracked Call in ApiClient._calls
                         src/core/cloud/api.py:210-265
    - reqGen          -> Session generation bound when _authenticated/_request built the Call
                         src/core/cloud/api.py:248-265
    - reqCredAcct     -> Account whose Bearer token was attached to Authorization header
                         src/core/cloud/api.py:224-225
    - reqOrigin       -> Current HTTP origin of the in-flight request ("none", "api", "ext")
                         src/core/cloud/api.py:217-223
    - reqAuthAttached -> Whether Authorization: Bearer header is sent on the current hop
                         src/core/cloud/api.py:224-225
    - lastEvent       -> Observable single-slot transition event (overwritten on every step;
                         no sticky boolean latches, no dropped late-trace events)

  Actions -> Production Code:
    - LoginAccount(a, hasKey) -> Session.apply_login() + Session.save()
                                 src/core/cloud/session.py:92-180
    - SignOutLocal            -> Session.sign_out()
                                 src/core/cloud/session.py:117-135
    - SendAuthRequest         -> ApiClient._authenticated() / _request()
                                 src/core/cloud/api.py:216-265
    - ServerRedirectExternal  -> QNetworkAccessManager handling 302 to external origin
                                 src/core/cloud/api.py:220-223
    - ServerReply200Json      -> Call._on_finished() with valid JSON object body
                                 src/core/cloud/api.py:169-174
    - ServerReply200Corrupt   -> Call._on_finished() with non-empty non-JSON body
                                 src/core/cloud/api.py:169-174
    - ServerReply401          -> Call._on_finished() -> ApiClient._on_auth_failure()
                                 src/core/cloud/api.py:175-178, 258-263
    - AbortRequest            -> Call.abort() / ApiClient.abort_all()
                                 src/core/cloud/api.py:139-143, 265-271
    - ResetCycle              -> Clean cyclic reset from quiescent state (no Stutter self-loop)

  Boundary Assumptions (verified empirically by spec/verify.py --contract):
    - TLS certificate validation and Qt C++ socket I/O are tested live via real loopback
      HTTP servers with PyQt6 QNetworkAccessManager.
    - DPAPI CryptProtectData/CryptUnprotectData encryption is tested live on Windows crypt32.dll.
    - Disk save rollback on partial write failure is modeled as atomic paired write or unchanged disk;
      individual OS rename failures are tested in tests/cloud/ and tests/fv/test_cloud_sync_fv.py.
*)
EXTENDS Naturals, Sequences

CONSTANTS
    BlockCrossOriginRedirect,
    FenceAuthFailureBySession,
    RejectCorrupt2xxBody,
    IsolateAccountOnLogin

Accounts == {0, 1, 2}
RealAccounts == {1, 2}
Origins == {"none", "api", "ext"}
MaxGen == 2

EventTags == {
    "NONE",
    "LOGIN_OK",
    "LOGIN_REJECT",
    "SIGNOUT_LOCAL",
    "REQ_SEND",
    "REDIRECT_BLOCKED",
    "REDIRECT_EXT",
    "REPLY_200_JSON",
    "REPLY_200_FAIL",
    "REPLY_200_SILENT_OK",
    "AUTH_401_SIGNOUT",
    "AUTH_401_IGNORED",
    "REQ_ABORT"
}

VARIABLES
    acct,
    sessionGen,
    keyOwner,
    diskSessionAcct,
    diskVaultAcct,
    reqActive,
    reqGen,
    reqCredAcct,
    reqOrigin,
    reqAuthAttached,
    lastEvent

vars == <<
    acct, sessionGen, keyOwner, diskSessionAcct, diskVaultAcct,
    reqActive, reqGen, reqCredAcct, reqOrigin, reqAuthAttached,
    lastEvent
>>

Init ==
    /\ acct = 0
    /\ sessionGen = 0
    /\ keyOwner = 0
    /\ diskSessionAcct = 0
    /\ diskVaultAcct = 0
    /\ reqActive = FALSE
    /\ reqGen = 0
    /\ reqCredAcct = 0
    /\ reqOrigin = "none"
    /\ reqAuthAttached = FALSE
    /\ lastEvent = <<"NONE", 0, 0, "none">>

(* Login for account a in {1, 2}. hasKey = FALSE models a reply omitting master_key. *)
LoginAccount(a, hasKey) ==
    /\ a \in RealAccounts
    /\ sessionGen < MaxGen
    /\ IF IsolateAccountOnLogin THEN
           (* New/switched account MUST provide its own master_key; fallback only for same account *)
           IF hasKey \/ (acct = a /\ keyOwner = a) THEN
               /\ acct' = a
               /\ sessionGen' = sessionGen + 1
               /\ keyOwner' = a
               /\ diskSessionAcct' = a
               /\ diskVaultAcct' = a
               /\ lastEvent' = <<"LOGIN_OK", a, a, "api">>
               /\ UNCHANGED <<reqActive, reqGen, reqCredAcct, reqOrigin, reqAuthAttached>>
           ELSE
               (* Uniform guard-abort: reject login lacking key for new/switched account *)
               /\ lastEvent' = <<"LOGIN_REJECT", a, acct, "api">>
               /\ UNCHANGED <<acct, sessionGen, keyOwner, diskSessionAcct, diskVaultAcct,
                              reqActive, reqGen, reqCredAcct, reqOrigin, reqAuthAttached>>
       ELSE
           (* Pre-fix apply_login: carries over self.master_key from prior account when payload omits it *)
           IF hasKey \/ keyOwner /= 0 THEN
               /\ acct' = a
               /\ sessionGen' = sessionGen + 1
               /\ keyOwner' = IF hasKey THEN a ELSE keyOwner
               /\ diskSessionAcct' = a
               /\ diskVaultAcct' = IF hasKey THEN a ELSE keyOwner
               /\ lastEvent' = <<"LOGIN_OK", a, a, "api">>
               /\ UNCHANGED <<reqActive, reqGen, reqCredAcct, reqOrigin, reqAuthAttached>>
           ELSE
               /\ lastEvent' = <<"LOGIN_REJECT", a, acct, "api">>
               /\ UNCHANGED <<acct, sessionGen, keyOwner, diskSessionAcct, diskVaultAcct,
                              reqActive, reqGen, reqCredAcct, reqOrigin, reqAuthAttached>>

SignOutLocal ==
    /\ acct /= 0
    /\ acct' = 0
    /\ keyOwner' = 0
    /\ diskSessionAcct' = 0
    /\ diskVaultAcct' = 0
    /\ lastEvent' = <<"SIGNOUT_LOCAL", acct, 0, "none">>
    /\ UNCHANGED <<sessionGen, reqActive, reqGen, reqCredAcct, reqOrigin, reqAuthAttached>>

SendAuthRequest ==
    /\ acct /= 0
    /\ ~reqActive
    /\ reqActive' = TRUE
    /\ reqGen' = sessionGen
    /\ reqCredAcct' = acct
    /\ reqOrigin' = "api"
    /\ reqAuthAttached' = TRUE
    /\ lastEvent' = <<"REQ_SEND", acct, acct, "api">>
    /\ UNCHANGED <<acct, sessionGen, keyOwner, diskSessionAcct, diskVaultAcct>>

(* Server responds 302 Location: https://external.example/... *)
ServerRedirectExternal ==
    /\ reqActive
    /\ reqOrigin = "api"
    /\ IF BlockCrossOriginRedirect THEN
           (* ManualRedirectPolicy / same-origin guard: fail closed, never hop to ext with auth *)
           /\ reqActive' = FALSE
           /\ reqGen' = 0
           /\ reqCredAcct' = 0
           /\ reqOrigin' = "none"
           /\ reqAuthAttached' = FALSE
           /\ lastEvent' = <<"REDIRECT_BLOCKED", reqCredAcct, acct, "ext">>
           /\ UNCHANGED <<acct, sessionGen, keyOwner, diskSessionAcct, diskVaultAcct>>
       ELSE
           (* Pre-fix NoLessSafeRedirectPolicy: Qt6 follows redirect to ext WITH Authorization header *)
           /\ reqOrigin' = "ext"
           /\ reqAuthAttached' = reqAuthAttached
           /\ lastEvent' = <<"REDIRECT_EXT", reqCredAcct, acct, "ext">>
           /\ UNCHANGED <<acct, sessionGen, keyOwner, diskSessionAcct, diskVaultAcct,
                          reqActive, reqGen, reqCredAcct>>

ServerReply200Json ==
    /\ reqActive
    /\ reqActive' = FALSE
    /\ reqGen' = 0
    /\ reqCredAcct' = 0
    /\ reqOrigin' = "none"
    /\ reqAuthAttached' = FALSE
    /\ lastEvent' = <<"REPLY_200_JSON", reqCredAcct, acct, reqOrigin>>
    /\ UNCHANGED <<acct, sessionGen, keyOwner, diskSessionAcct, diskVaultAcct>>

(* Server/proxy responds 200 OK with non-empty non-JSON body (e.g. HTML error page / truncated JSON) *)
ServerReply200Corrupt ==
    /\ reqActive
    /\ reqActive' = FALSE
    /\ reqGen' = 0
    /\ reqCredAcct' = 0
    /\ reqOrigin' = "none"
    /\ reqAuthAttached' = FALSE
    /\ IF RejectCorrupt2xxBody THEN
           lastEvent' = <<"REPLY_200_FAIL", reqCredAcct, acct, reqOrigin>>
       ELSE
           (* Pre-fix Call._on_finished silently emits succeeded({}) *)
           lastEvent' = <<"REPLY_200_SILENT_OK", reqCredAcct, acct, reqOrigin>>
    /\ UNCHANGED <<acct, sessionGen, keyOwner, diskSessionAcct, diskVaultAcct>>

(* Server responds 401 Unauthorized to the in-flight request *)
ServerReply401 ==
    /\ reqActive
    /\ reqActive' = FALSE
    /\ reqGen' = 0
    /\ reqCredAcct' = 0
    /\ reqOrigin' = "none"
    /\ reqAuthAttached' = FALSE
    /\ IF FenceAuthFailureBySession THEN
           IF acct /= 0 /\ reqGen = sessionGen /\ reqCredAcct = acct THEN
               /\ acct' = 0
               /\ keyOwner' = 0
               /\ diskSessionAcct' = 0
               /\ diskVaultAcct' = 0
               /\ lastEvent' = <<"AUTH_401_SIGNOUT", reqCredAcct, acct, reqOrigin>>
               /\ UNCHANGED sessionGen
           ELSE
               (* Uniform guard-abort: ignore stale 401 belonging to an older session generation *)
               /\ lastEvent' = <<"AUTH_401_IGNORED", reqCredAcct, acct, reqOrigin>>
               /\ UNCHANGED <<acct, sessionGen, keyOwner, diskSessionAcct, diskVaultAcct>>
       ELSE
           (* Pre-fix _on_auth_failure: blindly wipes current session regardless of generation *)
           /\ acct' = 0
           /\ keyOwner' = 0
           /\ diskSessionAcct' = 0
           /\ diskVaultAcct' = 0
           /\ lastEvent' = <<"AUTH_401_SIGNOUT", reqCredAcct, acct, reqOrigin>>
           /\ UNCHANGED sessionGen

AbortRequest ==
    /\ reqActive
    /\ reqActive' = FALSE
    /\ reqGen' = 0
    /\ reqCredAcct' = 0
    /\ reqOrigin' = "none"
    /\ reqAuthAttached' = FALSE
    /\ lastEvent' = <<"REQ_ABORT", reqCredAcct, acct, reqOrigin>>
    /\ UNCHANGED <<acct, sessionGen, keyOwner, diskSessionAcct, diskVaultAcct>>

(* Clean cyclic reset once session generation reaches MaxGen and no request is in flight *)
ResetCycle ==
    /\ ~reqActive
    /\ sessionGen = MaxGen
    /\ acct' = 0
    /\ sessionGen' = 0
    /\ keyOwner' = 0
    /\ diskSessionAcct' = 0
    /\ diskVaultAcct' = 0
    /\ lastEvent' = <<"NONE", 0, 0, "none">>
    /\ UNCHANGED <<reqActive, reqGen, reqCredAcct, reqOrigin, reqAuthAttached>>

Next ==
    \/ \E a \in RealAccounts, hk \in BOOLEAN : LoginAccount(a, hk)
    \/ SignOutLocal
    \/ SendAuthRequest
    \/ ServerRedirectExternal
    \/ ServerReply200Json
    \/ ServerReply200Corrupt
    \/ ServerReply401
    \/ AbortRequest
    \/ ResetCycle

Spec ==
    /\ Init
    /\ [][Next]_vars
    /\ WF_vars(ServerReply200Json)
    /\ WF_vars(ServerReply200Corrupt)
    /\ WF_vars(ServerReply401)
    /\ WF_vars(AbortRequest)
    /\ WF_vars(ResetCycle)

(* ---- Safety Invariants ---- *)

TypeOK ==
    /\ acct \in Accounts
    /\ sessionGen \in 0..MaxGen
    /\ keyOwner \in Accounts
    /\ diskSessionAcct \in Accounts
    /\ diskVaultAcct \in Accounts
    /\ reqActive \in BOOLEAN
    /\ reqGen \in 0..MaxGen
    /\ reqCredAcct \in Accounts
    /\ reqOrigin \in Origins
    /\ reqAuthAttached \in BOOLEAN
    /\ Len(lastEvent) = 4
    /\ lastEvent[1] \in EventTags

(* Origin vs Credential isolation: Bearer auth must NEVER be attached on a cross-origin hop *)
NoCrossOriginAuthLeak ==
    ~(reqActive /\ reqOrigin = "ext" /\ reqAuthAttached)

(* Account vs Key isolation: in-memory master_key owner must always equal signed-in account *)
MasterKeyMatchesAccount ==
    (acct = 0 => keyOwner = 0) /\ (acct /= 0 => keyOwner = acct)

(* Disk persistence consistency: session.bin and vault.bin always name the same account *)
DiskSessionVaultConsistent ==
    diskSessionAcct = diskVaultAcct

(* Session-epoch fencing: a 401 emitted for account A must never evict a different active account B *)
NoStaleSessionEviction ==
    lastEvent[1] = "AUTH_401_SIGNOUT" =>
        (lastEvent[3] = 0 \/ lastEvent[2] = lastEvent[3])

(* Fail-stop 2xx parsing: non-empty corrupt 2xx body must never emit silent success *)
NoSilentCorruptSuccess ==
    lastEvent[1] /= "REPLY_200_SILENT_OK"

(* ---- Temporal Liveness ---- *)

EventuallySettled ==
    [](reqActive => <>~reqActive)

=============================================================================
