"""Dedicated runner and physical-completion tracking for chat workers."""

from __future__ import annotations

from dataclasses import dataclass
from threading import Event, Lock
from typing import Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot

from app.workers.chat_worker import ChatWorker


class ChatWorkerDispatchRejected(RuntimeError):
    """A dispatcher positively rejected the runnable before acceptance."""


@dataclass(frozen=True)
class ChatWorkerExecutionIdentity:
    """Identity of one exact worker execution, including reused interaction IDs."""

    interaction_id: str
    worker_identity: int


class ChatWorkerExecutionHandle:
    """Control and nonblocking completion view independent of QRunnable lifetime."""

    def __init__(self, worker: ChatWorker) -> None:
        self.identity = ChatWorkerExecutionIdentity(
            interaction_id=worker.interaction_id,
            worker_identity=id(worker),
        )
        self.control = worker.control
        self._completed = Event()
        self.dispatch_rejected = False

    def request_stop(self) -> bool:
        return self.control.request_stop()

    def is_completed(self) -> bool:
        return self._completed.is_set()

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

    def start(self, worker: ChatWorker, *,
              on_reserved: Callable[[ChatWorkerExecutionHandle], None] | None = None) -> ChatWorkerExecutionHandle:
        try:
            handle = ChatWorkerExecutionHandle(worker)
            runnable = _TrackedChatRunnable(worker, handle, self)
        except Exception:
            raise ChatWorkerDispatchRejected("execution allocation rejected dispatch") from None
        with self._lock:
            if handle.identity in self._executions:
                raise ValueError("the exact chat worker execution is already live")
            self._executions[handle.identity] = (handle, runnable)

        try:
            if on_reserved is not None:
                on_reserved(handle)
        except Exception:
            with self._lock:
                self._executions.pop(handle.identity, None)
            handle._mark_rejected()
            raise ChatWorkerDispatchRejected("reservation callback rejected dispatch")

        try:
            self._thread_pool.start(runnable)
        except ChatWorkerDispatchRejected:
            with self._lock:
                self._executions.pop(handle.identity, None)
            handle._mark_rejected()
            raise
        except Exception:
            # A lost dispatch return is not proof of non-acceptance. Keep the
            # reserved exact handle/runnable until physical return is observed.
            handle.request_stop()
            raise
        return handle

    def all_executions_completed(self) -> bool:
        """Return immediately; never wait for network or worker completion."""
        with self._lock:
            return not self._executions

    @property
    def live_execution_count(self) -> int:
        with self._lock:
            return len(self._executions)

    def _execution_returned(self, handle: ChatWorkerExecutionHandle) -> None:
        with self._lock:
            live = self._executions.get(handle.identity)
            if live is None or live[0] is not handle:
                return
            del self._executions[handle.identity]
        handle._mark_completed()
        self.execution_completed.emit(handle)
