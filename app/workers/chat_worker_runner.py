"""Dedicated runner and physical-completion tracking for chat workers."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from threading import Event, Lock
from typing import Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot

from app.workers.chat_worker import ChatWorker
from app.workers.chat_action_lifecycle import ExternalCall, call_external


class ChatWorkerDispatchRejected(RuntimeError):
    """A dispatcher positively rejected the runnable before acceptance."""

    def __init__(self, message: str, *, handle=None):
        super().__init__(message)
        # The reservation callback may reject before publishing its handle.
        # Carry the exact settlement owner even if publication also failed.
        self.handle = handle


class ChatWorkerRegistrationPending(RuntimeError):
    """Exact reservation retained; pool submission was never attempted."""

    def __init__(self, handle):
        super().__init__("exact registration continuation pending")
        self.handle = handle


@dataclass(frozen=True)
class ChatWorkerExecutionIdentity:
    """Identity of one exact worker execution, including reused interaction IDs."""

    interaction_id: str
    worker_identity: int


class ChatWorkerRegistration:
    """Caller-owned, session-local registration proof, before handle handoff.

    The fixed candidate/acceptance slots survive insertion/guard/publication
    failure. Only an authoritative runner observation can resolve uncertainty.
    This receipt grants no execution authority and is never rebound to another worker.
    """

    def __init__(self):
        self._binding = [None, None, None]  # runner, exact worker, identity
        self._candidate = [None, None]  # exact handle, runnable
        self._acceptance = bytearray(1)  # 0 proven unregistered, 1 uncertain, 2 registered
        self._frame_owner = [None]
        self.handle = None  # fallible caller publication, not acceptance proof

    def bind(self, runner, worker):
        if self._binding[0] is not None:
            if self._binding[0] is not runner or self._binding[1] is not worker:
                raise ValueError("registration receipt must retain its exact runner/worker")
            return
        identity = ChatWorkerExecutionIdentity(worker.interaction_id, id(worker))
        self._binding[1] = worker
        self._binding[2] = identity
        self._binding[0] = runner

    @property
    def registered_handle(self):
        return self._candidate[0] if self._acceptance[0] == 2 else None

    @property
    def acceptance_uncertain(self):
        return self._acceptance[0] == 1

    @property
    def frame_active(self):
        frame = self._frame_owner[0]
        return frame is not None and not frame[0]


class ChatWorkerExecutionHandle:
    """Control and nonblocking completion view independent of QRunnable lifetime."""

    def __init__(self, worker: ChatWorker, owner: ChatWorkerRunner | None = None) -> None:
        self.identity = ChatWorkerExecutionIdentity(
            interaction_id=worker.interaction_id,
            worker_identity=id(worker),
        )
        self.control = worker.control
        self._owner = owner
        self._completed = Event()
        self.dispatch_rejected = False
        self._dispatch_attempted = False
        self._registration_in_progress = False
        self._registration_owner = [None]
        self._submission_call = ExternalCall(capture=False)
        self._worker_call = ExternalCall(capture=False)
        self._runnable_return_fact = bytearray(1)
        # Explicit non-acceptance is canonical evidence, independent of both
        # fallible rejection/completion publications and runnable return.
        self._rejection_fact = bytearray(1)
        self.invocation_continuation_pending = False

    def request_stop(self) -> bool:
        return self.control.request_stop()

    def is_completed(self) -> bool:
        return self._completed.is_set()

    def is_return_settled(self) -> bool:
        return self.is_completed() and (self._owner is None or not self._owner.owns_execution(self))

    @property
    def rejection_confirmed(self) -> bool:
        return bool(self._rejection_fact[0])

    @property
    def worker_proven_unstarted(self) -> bool:
        return bool(self._runnable_return_fact[0]) and not self._worker_call.started

    def _mark_completed(self) -> None:
        self._completed.set()

    def _mark_rejected(self) -> None:
        self.dispatch_rejected = True


class _TrackedChatRunnable:
    """Registration/observation job; it is never submitted to the pool.

    Reentrant callbacks can observe entry coordination through this job, but
    cannot enter or return its accepted delivery. The pool owns a separate
    exact runnable instance for this worker/handle/submission generation.
    """

    def __init__(self, worker, handle, owner):
        self._worker = worker
        self._delivery = _AcceptedChatDelivery(worker, handle, owner)

    def run(self) -> None:
        # Observation failure/return has no delivery lifetime to publish.
        # In particular it never borrows, restores, or writes a delivery slot.
        self._worker.control.provider_entry_in_progress


class _AcceptedChatDelivery(QRunnable):
    """Only this exact pool runnable may claim/publish its physical return."""
    def __init__(
        self,
        worker: ChatWorker,
        handle: ChatWorkerExecutionHandle,
        owner: ChatWorkerRunner,
    ) -> None:
        super().__init__()
        self._worker = worker
        self._handle = handle
        self._owner = owner
        self._run_lock = Lock()
        self._run_started = False
        self._returned = False
        self._return_fact = handle._runnable_return_fact
        self._frame_active = bytearray(1)
        # This exact pool runnable is the submission generation. Observation
        # jobs/frames have no entry token or write access to this return slot.
        self._delivery_entry = deque((self._return_fact,))
        self._delivery_entered = bytearray(1)

    @Slot()
    def run(self) -> None:
        frame = None
        owned = False
        try:
            try:
                frame = self._delivery_entry.pop()
            except IndexError:
                return  # active/returned delivery; duplicates own no return fact
            self._delivery_entered[0] = 1
            # Actual delivery accounting precedes getters/locks/publications.
            # A synchronous delivery during entry coordination also physically
            # returns; its unstarted worker/invocation duty is settled later.
            if self._worker.control.provider_entry_in_progress:
                return
            # Observe control before taking _run_lock to avoid lock inversion.
            with self._run_lock:
                if self._frame_active[0] or self._return_fact[0]:
                    return
                self._frame_active[0] = 1
                owned = True
            self._run_started = True
            call_external(self._handle._worker_call, self._worker.run)
        finally:
            # The wrapper physically returned from worker.run, or positively
            # never called it. Both retain publication/cleanup duties. The
            # worker's finished signal alone proves neither fact.
            if frame is not None:
                frame[0] = 1  # ownerless return is also a physical fact
                self._frame_active[0] = 0
                # Ownerless entry failure retains the return independently of
                # runner/control/adapter locks. Recovery settles its map later.
                if owned:
                    self._owner._execution_returned(self._handle)


class ChatWorkerRunner(QObject):
    """Run chat work on an isolated pool and expose read-only completion state."""

    execution_completed = Signal(object)

    def __init__(
        self,
        *,
        parent: QObject | None = None,
        thread_pool: QThreadPool | None = None,
    ) -> None:
        super().__init__(parent)
        self._thread_pool = (
            thread_pool if thread_pool is not None else QThreadPool(self)
        )
        self._lock = Lock()
        self._executions: dict[
            ChatWorkerExecutionIdentity,
            tuple[ChatWorkerExecutionHandle, _TrackedChatRunnable],
        ] = {}
        self._continuations: dict[ChatWorkerExecutionIdentity, tuple[ChatWorkerExecutionHandle, _InvocationContinuation]] = {}

    def start(self, worker: ChatWorker, *,
              on_reserved: Callable[[ChatWorkerExecutionHandle], None] | None = None,
              retain_registration: bool = False,
              registration: ChatWorkerRegistration | None = None) -> ChatWorkerExecutionHandle:
        registration = registration if registration is not None else ChatWorkerRegistration()
        registration.bind(self, worker)
        frame = bytearray(1)  # owned before allocation/insertion; returned before any cleanup
        owned = False
        try:
            with self._lock:
                if registration.frame_active or registration.acceptance_uncertain:
                    raise ChatWorkerRegistrationPending(registration.registered_handle)
                if (registration.registered_handle is not None
                        or registration._binding[2] in self._executions):
                    raise ValueError("the exact chat worker execution is already registered")
                registration._frame_owner[0] = frame
                owned = True
            if registration._candidate[0] is None:
                try:
                    handle = ChatWorkerExecutionHandle(worker, self)
                    runnable = _TrackedChatRunnable(worker, handle, self)
                except Exception:
                    raise ChatWorkerDispatchRejected("execution allocation rejected dispatch") from None
                registration._candidate[1] = runnable
                registration._candidate[0] = handle
            handle, runnable = registration._candidate
            with self._lock:
                if handle.identity in self._executions:
                    raise ValueError("the exact chat worker execution is already live")
                # The candidate is already retained before the acceptance
                # boundary. A failing __setitem__ may have inserted it.
                registration._acceptance[0] = 1
                self._executions[handle.identity] = (handle, runnable)
                registration._acceptance[0] = 2
        finally:
            if owned:
                frame[0] = 1

        try:
            self._publish_registration(registration)
            return self.resume(handle, on_reserved=on_reserved, retain_registration=retain_registration)
        except Exception as exc:
            if handle.rejection_confirmed:
                raise ChatWorkerDispatchRejected("exact execution rejected dispatch", handle=handle) from exc
            if (retain_registration and not handle.rejection_confirmed and not handle._submission_call.started
                    and self.owns_execution(handle)):
                raise ChatWorkerRegistrationPending(handle) from exc
            raise

    @staticmethod
    def _publish_registration(registration):
        registration.handle = registration.registered_handle

    def recover_registration(self, registration: ChatWorkerRegistration) -> None:
        """Observe exact acceptance, never register/dispatch or infer from a failed lookup."""
        if registration._binding[0] is not self:
            raise ValueError("registration belongs to another runner")
        with self._lock:
            if registration.frame_active:
                return
            if registration.acceptance_uncertain:
                held = self._executions.get(registration._binding[2])
                if held is None:
                    registration._acceptance[0] = 0
                elif (held[0] is registration._candidate[0]
                      and held[1] is registration._candidate[1]):
                    registration._acceptance[0] = 2
                else:
                    raise ValueError("registration map replaced the exact candidate")
            registration._frame_owner[0] = None
        self._publish_registration(registration)

    @staticmethod
    def _recover_frame_locked(owner, target, flag):
        """Returned owner tokens are stale; active frames cannot be stolen."""
        frame = owner[0]
        if frame is not None:
            if not frame[0]:
                return False
            owner[0] = None
        setattr(target, flag, False)
        return True

    def resume(self, handle: ChatWorkerExecutionHandle, *,
               on_reserved: Callable[[ChatWorkerExecutionHandle], None] | None = None,
               retain_registration: bool = True) -> ChatWorkerExecutionHandle:
        """Continue the same reservation, never retry accepted/uncertain dispatch."""
        reservation = bytearray(1)
        owned = False
        rejection_settlement_deferred = False
        try:
            with self._lock:
                live = self._executions.get(handle.identity)
                if live is None or live[0] is not handle or handle._submission_call.started:
                    raise ValueError("no undispatched exact reservation")
                if handle.rejection_confirmed:
                    raise ChatWorkerDispatchRejected("exact reservation already rejected dispatch")
                if not self._recover_frame_locked(handle._registration_owner, handle, "_registration_in_progress"):
                    raise ChatWorkerRegistrationPending(handle)
                handle._registration_owner[0] = reservation
                owned = True
                runnable = live[1]
            try:
                handle._registration_in_progress = True
                handle._dispatch_attempted = False
            except Exception as exc:
                raise ChatWorkerRegistrationPending(handle) from exc
            try:
                if on_reserved is not None:
                    on_reserved(handle)
            except Exception as exc:
                if retain_registration and not isinstance(exc, ChatWorkerDispatchRejected):
                    raise ChatWorkerRegistrationPending(handle) from exc
                # The callback has already proved non-acceptance. Retain that
                # fact in the preallocated exact owner before any helper/lock,
                # publication, or construction of the caller's typed error.
                handle._rejection_fact[0] = 1
                self._reject_execution(handle)
                rejection_settlement_deferred = True
                raise ChatWorkerDispatchRejected("reservation callback rejected dispatch")

            with self._lock:
                live = self._executions.get(handle.identity)
                if live is None or live[0] is not handle:
                    raise ChatWorkerDispatchRejected("exact reservation was settled before dispatch")
            try:
                self._submit_execution(handle, runnable)
            except ChatWorkerDispatchRejected:
                handle._rejection_fact[0] = 1
                self._reject_execution(handle)
                rejection_settlement_deferred = True
                raise
            except Exception as exc:
                if not handle._submission_call.started:
                    if retain_registration:
                        raise ChatWorkerRegistrationPending(handle) from exc
                    handle._rejection_fact[0] = 1
                    self._reject_execution(handle)
                    rejection_settlement_deferred = True
                    raise ChatWorkerDispatchRejected("submission preparation rejected dispatch") from exc
                # A lost pool return is not proof of non-acceptance. Keep the
                # exact handle/runnable until physical return is observed.
                handle.request_stop()
                raise
            return handle
        finally:
            if owned:
                # Physical return precedes fallible runner lock/publication.
                # Keep this exact frame fact even if owner cleanup never ran.
                reservation[0] = 1
                with self._lock:
                    # Canonical frame ownership is released even if the
                    # registration flag's clear publication fails.
                    if handle._registration_owner[0] is reservation:
                        handle._registration_owner[0] = None
                        try:
                            handle._registration_in_progress = False
                        except Exception as exc:
                            if retain_registration and not handle.rejection_confirmed and not handle._submission_call.started:
                                raise ChatWorkerRegistrationPending(handle) from exc
                            raise
                # A failed rejection helper retains its existing recovery
                # boundary. Only settle here if it returned normally, or if
                # the runnable itself returned during synchronous submission.
                if rejection_settlement_deferred or handle._runnable_return_fact[0]:
                    self._execution_returned(handle)

    def _submit_execution(self, handle, runnable) -> None:
        submit = self._thread_pool.start
        delivery = runnable._delivery  # exact instance prepared before call-start
        try:
            handle._dispatch_attempted = True
        except Exception:
            handle._dispatch_attempted = False  # pool call has not been reached
            raise
        call_external(handle._submission_call, submit, delivery)

    def reject_unstarted(self, handle: ChatWorkerExecutionHandle) -> None:
        """Settle a reserved handle only with positive no-dispatch evidence."""
        with self._lock:
            live = self._executions.get(handle.identity)
            frame = handle._registration_owner[0]
            if (live is None or live[0] is not handle or handle._submission_call.started
                    or frame is not None and not frame[0]):
                return
            # Proven unsubmitted + returned/absent frame is the rejection
            # boundary. Retain it before stale-owner/flag publication can fail.
            handle._rejection_fact[0] = 1
        self._execution_returned(handle)

    def _reject_execution(self, handle: ChatWorkerExecutionHandle) -> None:
        # Retention belongs to the boundary that detected the rejection, not
        # this fallible publication helper. Recovery needs no runnable return.
        self._execution_returned(handle)

    def continue_invocation(self, worker: ChatWorker, handle: ChatWorkerExecutionHandle, *, can_run) -> None:
        """Next stage of the accepted exact execution, not another start/dispatch.

        Only a proven not-started invocation handoff can be delivered again.
        An uncertain pool submission retains this same continuation until return.
        """
        if (handle.control is not worker.control or handle.identity.worker_identity != id(worker)
                or handle.dispatch_rejected or not handle.is_completed()):
            raise ValueError("no exact pending invocation handoff")
        pending = worker.snapshot_invocation_pending()
        reservation = bytearray(1)
        owned = False
        try:
            with self._lock:
                held = self._continuations.get(handle.identity)
                if held is not None:
                    if held[0] is not handle or held[1]._worker is not worker:
                        raise ValueError("continuation identity mismatch")
                    job = held[1]
                else:
                    if not pending or worker.control.provider_entry_attempt.invocation_started:
                        raise ValueError("no exact pending invocation handoff")
                    job = _InvocationContinuation(worker, handle, self, can_run)
                    self._continuations[handle.identity] = (handle, job)
                cleanup = bool(job._return_fact[0])
                if not cleanup:
                    if (not self._recover_frame_locked(job._submission_owner, job, "_submission_in_progress")
                            or job._submission_call.started):
                        return  # live submit frame or accepted/uncertain call
                    job._submission_owner[0] = reservation
                    owned = True
            if cleanup:
                self._invocation_continuation_returned(handle, job)
                return
            job._submission_in_progress = True
            job._submission_attempted = False
            # Publication/helper failures here positively precede submission.
            # Keep the same registered job and redrive only this missing stage.
            handle.invocation_continuation_pending = True
            self._submit_invocation_continuation(job)
        except ChatWorkerDispatchRejected:
            job._return_fact[0] = 1  # explicit positive no-acceptance settlement
            self._invocation_continuation_returned(handle, job)
            raise
        finally:
            if owned:
                reservation[0] = 1
                with self._lock:
                    if job._submission_owner[0] is reservation:
                        job._submission_owner[0] = None
                        job._submission_in_progress = False
                if job._return_fact[0]:
                    self._invocation_continuation_returned(handle, job)

    def _submit_invocation_continuation(self, job) -> None:
        # The field is publication; the primitive call slot is the actual
        # acceptance-uncertainty boundary after callable/argument preparation.
        submit = self._thread_pool.start
        try:
            job._submission_attempted = True
        except Exception:
            job._submission_attempted = False  # pure publication preceded the pool call
            raise
        call_external(job._submission_call, submit, job)
        job._submission_accepted = True

    def recover_invocation_continuation(self, handle) -> None:
        """Redrive returned delivery cleanup; never submit or invoke a worker."""
        with self._lock:
            held = self._continuations.get(handle.identity)
            job = held[1] if held is not None and held[0] is handle else None
            if job is not None:
                self._recover_frame_locked(job._submission_owner, job, "_submission_in_progress")
        if job is not None and job._return_fact[0]:
            self._invocation_continuation_returned(handle, job)

    def owns_invocation_continuation(self, handle) -> bool:
        """Canonical exact map ownership; a handle flag is only publication."""
        with self._lock:
            held = self._continuations.get(handle.identity)
            return held is not None and held[0] is handle

    def invocation_continuation_needs_submission(self, handle) -> bool:
        """Only an absent or proven unsubmitted delivery needs another call."""
        with self._lock:
            held = self._continuations.get(handle.identity)
            if held is None:
                return True
            job = held[1]
            frame = job._submission_owner[0]
            return (held[0] is handle and not job._return_fact[0]
                    and (frame is None or bool(frame[0]))
                    and not job._submission_call.started)

    def owns_execution(self, handle) -> bool:
        with self._lock:
            held = self._executions.get(handle.identity)
            return held is not None and held[0] is handle

    def recover_execution_return(self, handle) -> None:
        """Redrive physical-return OR explicit rejection settlement, never run."""
        with self._lock:
            held = self._executions.get(handle.identity)
            if held is not None and held[0] is handle:
                self._recover_frame_locked(handle._registration_owner, handle, "_registration_in_progress")
            returned = (held is not None and held[0] is handle
                        and (held[1]._delivery._return_fact[0] or handle.rejection_confirmed))
        if returned:
            self._execution_returned(handle)

    def _invocation_continuation_returned(self, handle, job) -> None:
        with self._lock:
            held = self._continuations.get(handle.identity)
            if held is None or held[0] is not handle or held[1] is not job:
                return
            if not job._return_fact[0]:
                return
            if not self._recover_frame_locked(job._submission_owner, job, "_submission_in_progress"):
                return
            job._returned = True
            # Keep ownership until both publications complete. A temporary
            # pending-flag failure is cleanup work, not a reason to resubmit.
            handle.invocation_continuation_pending = False
            del self._continuations[handle.identity]
        self.execution_completed.emit(handle)

    def all_executions_completed(self) -> bool:
        """Return immediately; never wait for network or worker completion."""
        with self._lock:
            return not self._executions and not self._continuations

    @property
    def live_execution_count(self) -> int:
        with self._lock:
            return len(self._executions) + len(self._continuations)

    def _execution_returned(self, handle: ChatWorkerExecutionHandle) -> None:
        with self._lock:
            live = self._executions.get(handle.identity)
            if (live is None or live[0] is not handle
                    or not (live[1]._delivery._return_fact[0] or handle.rejection_confirmed)):
                return
            if not self._recover_frame_locked(handle._registration_owner, handle, "_registration_in_progress"):
                return
            # ACTIVE → rejection publication pending → completion publication
            # pending → settled → owner released. Already published facts are
            # acknowledgements even when their caller return was lost.
            if live[1]._delivery._return_fact[0]:
                live[1]._delivery._returned = True
            if handle.rejection_confirmed and not handle.dispatch_rejected:
                handle._mark_rejected()
            if not handle._completed.is_set():
                handle._mark_completed()
            del self._executions[handle.identity]
        self.execution_completed.emit(handle)


class _InvocationContinuation(QRunnable):
    """Retained delivery stage for an already accepted worker/handle."""

    def __init__(self, worker, handle, owner, can_run):
        super().__init__()
        self._worker, self._handle, self._owner = worker, handle, owner
        self._can_run = can_run
        self._lock = Lock()
        self._started = False
        self._submission_in_progress = False
        self._submission_owner = [None]
        self._submission_call = ExternalCall(capture=False)
        self._submission_attempted = False
        self._submission_accepted = False
        self._returned = False
        self._return_fact = bytearray(1)
        self._frame_active = bytearray(1)
        self._delivery_entry = deque((self._return_fact,))
        self._delivery_entered = bytearray(1)

    @Slot()
    def run(self):
        frame = None
        owned = False
        try:
            try:
                frame = self._delivery_entry.pop()
            except IndexError:
                return
            self._delivery_entered[0] = 1
            with self._lock:
                if self._frame_active[0] or self._return_fact[0]:
                    return
                self._frame_active[0] = 1
                owned = True
            self._started = True
            if not self._can_run():
                return  # this delivery returned; the unstarted invocation remains assigned
            self._worker.continue_snapshot_invocation()
        finally:
            if frame is not None:
                frame[0] = 1
                self._frame_active[0] = 0
                if owned:
                    self._owner._invocation_continuation_returned(self._handle, self)
