# Phase 3 lifecycle contracts

This file records contracts that cannot yet be expressed through the production
public API. It is intentionally a test specification, not an implementation.

## ChatWorker interruption

The minimum production surface needed by the next implementation task is an
idempotent, thread-safe `ChatWorker.request_stop()` plus a stop token/predicate
accepted by the streaming service. Tests must control the stream at each of
these deterministic boundaries:

1. stop before stream context entry;
2. stop immediately after context entry;
3. stop after a non-text event;
4. stop before delivery of a text delta;
5. stop after the delta callback returns;
6. stop before requesting the final response;
7. cancellation never calls `get_final_response()` and never enters an SDK
   retry path; and
8. every path emits `finished` exactly once.

The controlled fake stream must expose entry, event iteration, delta callback,
final-response, and retry counters. Tests must use barriers/hooks rather than
sleep calls.

## Worker lifetime

`ChatWorkerSignals.finished` is a logical notification emitted inside `run()`;
it does not prove that the runner has observed `run()` return. The owner needs a
runner-level completion observation (or equivalent worker handle) and a live
registry keyed by both interaction ID and exact worker identity.

The tests must hold A between its `finished` emission and runner return, start B
and then C through allowed callbacks, and prove that collecting A removes only
A's live record. A completion callback with an old interaction ID or a different
worker identity must not clear B/C state.

## Quiescence

The application is quiescent only when every lifecycle owner is physically
settled, not merely logically terminal. The next task needs read-only state with
these minimum observations:

- `AudioPlaybackQueue`: no current item and no pending item;
- `AudioPlayer`: no current attempt, no waiting play, no retired backend, and no
  release-pending attempt;
- `TtsService`: no accepted/active/queued request, no live process transition,
  no output obligation, and its own shutdown completion;
- `OwnedWavRegistry`, when constructed: no pending responsibility; an
  unconstructed registry contributes no work; and
- the coordinator: all applicable owners above are quiescent at the same
  observation point.

Required tests include a player that is logically terminal while source release
is pending (non-quiescent), a remaining source-release responsibility, an
unconstructed registry, and a TTS `shutdown_finished` signal while another
owner remains non-quiescent. No single component signal may declare whole-app
quiescence.

## Identity and stale inputs

Public enqueue/admission APIs must reject duplicate live identities. Unknown,
stale, or already-terminal item IDs, playback attempt IDs, interaction callbacks,
and request IDs must be no-ops against newer state. Identity may be retired or
reused only if an immutable generation/reservation identity also participates
in every lookup and cleanup operation.
