------------------------------ MODULE Channels ------------------------------
(*
  Reusable pure TLA+ channel helpers for formal-verify-repo.
  Covers:
    1. Bounded FIFO channels (Cap >= 1): tokio::sync::mpsc, Go make(chan T, N),
       Python asyncio.Queue/queue.Queue, Java BlockingQueue, Kotlin Channel
    2. Unbuffered synchronous rendezvous channels (Cap = 0): Go make(chan T),
       Java SynchronousQueue, Kotlin Channel(RENDEZVOUS)
    3. Explicit closed-channel panic modeling (send-after-close, double-close),
       closed-empty non-blocking receive, backpressure, and message conservation
*)
EXTENDS Naturals, Sequences

(* -------------------------------------------------------------------------
   1. Bounded FIFO Channel (Cap >= 1)
   State record: [buf: Seq(Msg), closed: BOOLEAN, panicked: BOOLEAN]
   ------------------------------------------------------------------------- *)

ChanInit ==
    [buf |-> <<>>, closed |-> FALSE, panicked |-> FALSE]

ChanIsFull(ch, cap) ==
    Len(ch.buf) >= cap

ChanIsEmpty(ch) ==
    Len(ch.buf) = 0

ChanCanSend(ch, cap) ==
    ~ch.closed /\ Len(ch.buf) < cap

(* Guarded send: caller must check ChanCanSend or allow closed-channel panic. *)
ChanSend(ch, msg) ==
    IF ch.closed
    THEN [ch EXCEPT !.panicked = TRUE]
    ELSE [ch EXCEPT !.buf = Append(@, msg)]

(* Unchecked send (models Go TOCTOU send-after-close when closed flag is stale). *)
ChanCanSendUnchecked(ch, cap) ==
    Len(ch.buf) < cap \/ ch.closed

ChanCanRecv(ch) ==
    Len(ch.buf) > 0

ChanPeek(ch) ==
    Head(ch.buf)

ChanRecv(ch) ==
    [ch EXCEPT !.buf = Tail(@)]

(* Models non-blocking EOF / zero-value receive on a closed, drained channel. *)
ChanCanRecvClosedEmpty(ch) ==
    ch.closed /\ Len(ch.buf) = 0

(* Models Go close(ch): closing an already-closed channel sets panicked = TRUE. *)
ChanClose(ch) ==
    IF ch.closed
    THEN [ch EXCEPT !.panicked = TRUE]
    ELSE [ch EXCEPT !.closed = TRUE]

(* Models idempotent close (e.g. Rust drop(tx) or sync.Once-guarded close). *)
ChanCloseIdempotent(ch) ==
    [ch EXCEPT !.closed = TRUE]

ChanSafetyInv(ch, cap) ==
    /\ ~ch.panicked
    /\ Len(ch.buf) <= cap

ChanConservationInv(produced, inFlight, ch, delivered) ==
    produced = inFlight + Len(ch.buf) + delivered

(* -------------------------------------------------------------------------
   2. Unbuffered Synchronous Rendezvous Channel (Cap = 0)
   State record: [pending: [sender: Actors, msg: Msg] \cup {None},
                  closed: BOOLEAN, panicked: BOOLEAN]
   ------------------------------------------------------------------------- *)

RendezvousInit(None) ==
    [pending |-> None, closed |-> FALSE, panicked |-> FALSE]

RendezvousCanOffer(rv, None) ==
    ~rv.closed /\ rv.pending = None

RendezvousOffer(rv, actor, msg) ==
    IF rv.closed
    THEN [rv EXCEPT !.panicked = TRUE]
    ELSE [rv EXCEPT !.pending = [sender |-> actor, msg |-> msg]]

RendezvousCanAccept(rv, None) ==
    rv.pending /= None

RendezvousPendingMsg(rv) ==
    rv.pending.msg

RendezvousPendingSender(rv) ==
    rv.pending.sender

RendezvousAccept(rv, None) ==
    [rv EXCEPT !.pending = None]

(* Models select! / ctx.Done() cancelling a blocked sender before receiver accepts. *)
RendezvousCancelOffer(rv, actor, None) ==
    IF rv.pending /= None /\ rv.pending.sender = actor
    THEN [rv EXCEPT !.pending = None]
    ELSE rv

RendezvousClose(rv) ==
    IF rv.closed
    THEN [rv EXCEPT !.panicked = TRUE]
    ELSE [rv EXCEPT !.closed = TRUE]

RendezvousSafetyInv(rv) ==
    ~rv.panicked

=============================================================================
