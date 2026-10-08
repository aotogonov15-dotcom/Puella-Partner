"""Dedicated runner and physical-completion tracking for chat workers."""

from __future__ import annotations

from dataclasses import dataclass
from threading import Event, Lock
from typing import Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot

from app.workers.chat_worker import ChatWorker


class ChatWorkerDispatchRejected(RuntimeError):
    """A dispatcher positively rejected the runnable before acceptance."""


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
        self.invocation_continuation_pending = False

    def request_stop(self) -> bool:
        return self.control.request_stop()

    def is_completed(self) -> bool:
        return self._completed.is_set()

    def is_return_settled(self) -> bool:
        return self.is_completed() and (self._owner is None or not self._owner.owns_execution(self))

    def _mark_completed(self) -> None:
        self._completed.set()

    def _mark_rejected(self) -> None:
        self.dispatch_rejected = True
        self._mark_completed()


class _TrackedChatRunnable(QRunnable):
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

    @Slot()
    def run(self) -> None:
        # A same-thread guard callback must not carry the outer entry locks
        # into provider code. Keep this exact runnable available for its real
        # dispatch, or pending if the dispatcher never drives it again.
        # Observe control before taking _run_lock to avoid lock inversion.
        if self._worker.control.provider_entry_in_progress:
            return
        # Same-thread/concurrent duplicate invocation of the reserved runnable
        # cannot claim the outer frame's physical return.
        with self._run_lock:
            if self._run_started:
                return
            self._run_started = True
        try:
            self._worker.run()
        finally:
            # This wrapper observes ChatWorker.run() returning; the worker's own
            # finished signal is emitted earlier, from inside that method.
            self._returned = True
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
              retain_registration: bool = False) -> ChatWorkerExecutionHandle:
        try:
            handle = ChatWorkerExecutionHandle(worker, self)
            runnable = _TrackedChatRunnable(worker, handle, self)
        except Exception:
            raise ChatWorkerDispatchRejected("execution allocation rejected dispatch") from None
        with self._lock:
            if handle.identity in self._executions:
                raise ValueError("the exact chat worker execution is already live")
            self._executions[handle.identity] = (handle, runnable)

        return self.resume(handle, on_reserved=on_reserved, retain_registration=retain_registration)

    def resume(self, handle: ChatWorkerExecutionHandle, *,
               on_reserved: Callable[[ChatWorkerExecutionHandle], None] | None = None,
               retain_registration: bool = True) -> ChatWorkerExecutionHandle:
        """Continue the same reservation, never retry accepted/uncertain dispatch."""
        with self._lock:
            live = self._executions.get(handle.identity)
            if live is None or live[0] is not handle or handle._dispatch_attempted:
                raise ValueError("no undispatched exact reservation")
            if handle._registration_in_progress:
                raise ChatWorkerRegistrationPending(handle)
            handle._registration_in_progress = True
            runnable = live[1]

        try:
            try:
                if on_reserved is not None:
                    on_reserved(handle)
            except Exception as exc:
                if retain_registration and not isinstance(exc, ChatWorkerDispatchRejected):
                    raise ChatWorkerRegistrationPending(handle) from exc
                with self._lock:
                    self._executions.pop(handle.identity, None)
                handle._mark_rejected()
                raise ChatWorkerDispatchRejected("reservation callback rejected dispatch")

            with self._lock:
                live = self._executions.get(handle.identity)
                if live is None or live[0] is not handle:
                    raise ChatWorkerDispatchRejected("exact reservation was settled before dispatch")
            try:
                self._submit_execution(handle, runnable)
            except ChatWorkerDispatchRejected:
                with self._lock:
                    self._executions.pop(handle.identity, None)
                handle._mark_rejected()
                raise
            except Exception as exc:
                if not handle._dispatch_attempted:
                    if retain_registration:
                        raise ChatWorkerRegistrationPending(handle) from exc
                    with self._lock:
                        self._executions.pop(handle.identity, None)
                    handle._mark_rejected()
                    raise ChatWorkerDispatchRejected("submission preparation rejected dispatch") from exc
                # A lost pool return is not proof of non-acceptance. Keep the
                # exact handle/runnable until physical return is observed.
                handle.request_stop()
                raise
            return handle
        finally:
            with self._lock:
                handle._registration_in_progress = False

    def _submit_execution(self, handle, runnable) -> None:
        try:
            handle._dispatch_attempted = True
        except Exception:
            handle._dispatch_attempted = False  # pool call has not been reached
            raise
        self._thread_pool.start(runnable)

    def reject_unstarted(self, handle: ChatWorkerExecutionHandle) -> None:
        """Settle a reserved handle only with positive no-dispatch evidence."""
        with self._lock:
            live = self._executions.get(handle.identity)
            if (live is None or live[0] is not handle or handle._dispatch_attempted
                    or handle._registration_in_progress):
                return
            del self._executions[handle.identity]
        handle._mark_rejected()

    def continue_invocation(self, worker: ChatWorker, handle: ChatWorkerExecutionHandle, *, can_run) -> None:
        """Next stage of the accepted exact execution, not another start/dispatch.

        Only a proven not-started invocation handoff can be delivered again.
        An uncertain pool submission retains this same continuation until return.
        """
        if (handle.control is not worker.control or handle.identity.worker_identity != id(worker)
                or handle.dispatch_rejected or not handle.is_completed()):
            raise ValueError("no exact pending invocation handoff")
        pending = worker.snapshot_invocation_pending()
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
            if job._returned:
                cleanup = True
            else:
                cleanup = False
                if job._submission_in_progress or job._submission_attempted:
                    return  # accepted or uncertain: only physical return can settle it
                job._submission_in_progress = True
        if cleanup:
            self._invocation_continuation_returned(handle, job)
            return
        try:
            # Publication/helper failures here positively precede submission.
            # Keep the same registered job and redrive only this missing stage.
            handle.invocation_continuation_pending = True
            self._submit_invocation_continuation(job)
        except ChatWorkerDispatchRejected:
            self._invocation_continuation_returned(handle, job)
            raise
        finally:
            with self._lock:
                job._submission_in_progress = False

    def _submit_invocation_continuation(self, job) -> None:
        # This bit is the external acceptance-uncertainty boundary. No callback
        # or helper lies between it and the pool call; never retry after it.
        try:
            job._submission_attempted = True
        except Exception:
            job._submission_attempted = False  # pure publication preceded the pool call
            raise
        self._thread_pool.start(job)
        job._submission_accepted = True

    def recover_invocation_continuation(self, handle) -> None:
        """Redrive returned delivery cleanup; never submit or invoke a worker."""
        with self._lock:
            held = self._continuations.get(handle.identity)
            job = held[1] if held is not None and held[0] is handle else None
        if job is not None and job._returned:
            self._invocation_continuation_returned(handle, job)

    def owns_invocation_continuation(self, handle) -> bool:
        """Canonical exact map ownership; a handle flag is only publication."""
        with self._lock:
            held = self._continuations.get(handle.identity)
            return held is not None and held[0] is handle

    def owns_execution(self, handle) -> bool:
        with self._lock:
            held = self._executions.get(handle.identity)
            return held is not None and held[0] is handle

    def recover_execution_return(self, handle) -> None:
        with self._lock:
            held = self._executions.get(handle.identity)
            returned = held is not None and held[0] is handle and held[1]._returned
        if returned:
            self._execution_returned(handle)

    def _invocation_continuation_returned(self, handle, job) -> None:
        with self._lock:
            held = self._continuations.get(handle.identity)
            if held is None or held[0] is not handle or held[1] is not job:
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
            if live is None or live[0] is not handle or not live[1]._returned:
                return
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
        self._submission_attempted = False
        self._submission_accepted = False
        self._returned = False

    @Slot()
    def run(self):
        with self._lock:
            if self._started:
                return
            self._started = True
        try:
            if not self._can_run():
                return  # this delivery returned; the unstarted invocation remains assigned
            self._worker.continue_snapshot_invocation()
        finally:
            self._owner._invocation_continuation_returned(self._handle, self)
