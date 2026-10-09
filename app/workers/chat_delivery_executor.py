"""Exact executor receipts (ADR-0006). No runtime or persistence authority.

The Qt observer publishes after draining one fixed-member pool. Its own
termination and object disposal are separate obligations, reaped by the caller.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from threading import Lock, Thread
from uuid import uuid4

from PySide6.QtCore import QThreadPool
import shiboken6


class Acceptance(str, Enum):
    RESERVED = "reserved"
    UNCERTAIN = "uncertain"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class _CleanupPhase(str, Enum):
    READY = "ready"
    DELETING = "deleting"
    UNKNOWN = "unknown"
    DELETED = "deleted"  # retained lifetime evidence; publication still pending
    COMPLETE = "complete"


@dataclass(eq=False)
class _ResourceCleanup:
    phase: _CleanupPhase = _CleanupPhase.READY
    resource: object = field(default=None, repr=False)
    delete_committed: bool = False


class ExecutorCapacity(RuntimeError):
    """No reservation/acceptance occurred; an existing duty can wait."""


class ExecutorIncompatible(TypeError):
    pass


class ExecutorRejected(RuntimeError):
    """Backend-specific positive nonacceptance, never a generic exception."""


@dataclass(frozen=True, slots=True)
class DeliveryBinding:
    request_id: str
    worker_identity: int
    handle_identity: int
    execution_generation: str
    kind: str
    delivery_generation: int


@dataclass(frozen=True, slots=True)
class PostReturnReceipt:
    session: str
    ticket_id: str
    binding: DeliveryBinding
    evidence: str


@dataclass(frozen=True, slots=True)
class DeliveryObservation:
    acceptance: Acceptance
    entered: bool
    receipt: PostReturnReceipt | None
    acknowledged: bool
    cleanup_pending: bool
    released: bool
    conflict: bool


@dataclass(frozen=True, slots=True)
class ExecutorShutdownObservation:
    new_admission_closed: bool
    pending_deliveries: int
    pending_handoffs: int
    pending_cleanup: int
    conflicts: int
    generation: int

    @property
    def settled(self):
        return not any((self.pending_deliveries, self.pending_handoffs,
                        self.pending_cleanup, self.conflicts))


@dataclass(eq=False)
class DeliveryReservation:
    """Runner-owned recovery cell, allocated before reserve's fallible return."""
    binding: DeliveryBinding
    recipient: str
    executor: object = field(default=None, repr=False)
    _ticket: object = field(default=None, repr=False)
    _receipt: PostReturnReceipt | None = field(default=None, repr=False)
    _conflict: bool = False


@dataclass(eq=False)
class _Ticket:
    session: str
    ticket_id: str
    reservation: DeliveryReservation
    binding: DeliveryBinding
    recipient: str
    target: object = field(repr=False)
    entry: bytearray = field(repr=False)
    notify: object = field(repr=False)
    acceptance: Acceptance = Acceptance.RESERVED
    receipt: PostReturnReceipt | None = None
    acknowledged: bool = False
    released: bool = False
    conflict: bool = False
    pool: object = field(default=None, repr=False)
    observer: Thread | None = field(default=None, repr=False)
    cleanup_done: bool = False
    cleanup_active: bool = False
    pool_cleanup: _ResourceCleanup = field(default_factory=_ResourceCleanup, repr=False)
    target_cleanup: _ResourceCleanup = field(default_factory=_ResourceCleanup, repr=False)
    drained: bool = False


class ReceiptExecutor:
    """Protocol v1 holder shared by compliant backends.

    Subclasses own submit and external return observation. They must never call
    publish_return from the accepted target's frame. Notifications are hints.
    Final evidence stays in the recipient's reservation after bounded release.
    """
    receipt_protocol = 1

    def __init__(self, *, capacity=8):
        if type(capacity) is not int or capacity < 1:
            raise ValueError("capacity must be a positive integer")
        self.capacity = capacity
        self.session = uuid4().hex
        self._lock = Lock()
        self._slots = [None] * capacity  # canonical, bounded retention before caller publication
        self._closed = False
        self._generation = 0

    def reserve(self, reservation, target, entry, notify):
        with self._lock:
            retained = next((t for t in self._slots if t is not None and t.reservation is reservation), None)
            if retained is not None:
                reservation.executor = self
                reservation._ticket = retained
            if reservation._ticket is not None:
                ticket = self._exact(reservation)
                if not ticket.cleanup_done and (ticket.target is not target or ticket.entry is not entry):
                    ticket.conflict = reservation._conflict = True
                    self._generation += 1
                    raise ValueError("executor reservation cannot replace its exact target")
                return
            if reservation.executor not in (None, self):
                raise ValueError("executor reservation cannot be rebound")
            # Continuations are existing invocation obligations, not user admission.
            if self._closed and reservation.binding.kind == "ORIGINAL":
                raise ExecutorCapacity("executor admission closed")
            index = next((i for i, t in enumerate(self._slots) if t is None), None)
            if index is None:
                raise ExecutorCapacity("executor capacity reached")
            ticket = _Ticket(self.session, uuid4().hex, reservation, reservation.binding,
                             reservation.recipient, target, entry, notify)
            self._slots[index] = ticket  # retained before fallible caller field publication
            reservation.executor = self
            reservation._ticket = ticket
            self._generation += 1

    @property
    def _tickets(self):
        """Private diagnostic projection, never a canonical acceptance map."""
        return {t.ticket_id: t for t in self._slots if t is not None}

    def _exact(self, reservation):
        ticket = reservation._ticket
        if (reservation.executor is not self or ticket is None
                or ticket.reservation is not reservation or ticket.session != self.session):
            raise ValueError("unknown exact executor reservation")
        return ticket

    @staticmethod
    def _conflicting(ticket):
        reservation = ticket.reservation
        return (ticket.conflict or reservation._conflict or reservation.binding != ticket.binding
                or reservation.recipient != ticket.recipient)

    def _claim(self, reservation):
        with self._lock:
            ticket = self._exact(reservation)
            if self._conflicting(ticket):
                ticket.conflict = reservation._conflict = True
                raise ValueError("conflicting executor reservation")
            if ticket.acceptance is not Acceptance.RESERVED:
                return None  # accepted/uncertain never submit again
            ticket.acceptance = Acceptance.UNCERTAIN
            self._generation += 1
            return ticket

    def _accepted(self, ticket):
        with self._lock:
            if ticket.acceptance is Acceptance.REJECTED:
                ticket.conflict = True
            else:
                ticket.acceptance = Acceptance.ACCEPTED
            self._generation += 1

    def reject(self, reservation):
        with self._lock:
            ticket = self._exact(reservation)
            if ticket.acceptance is not Acceptance.RESERVED:
                raise ValueError("only proven unsubmitted reservations may reject")
            ticket.acceptance = Acceptance.REJECTED
            self._generation += 1

    def publish_return(self, reservation):
        """Backend's external, exact post-return boundary; retains before notify."""
        with self._lock:
            ticket = self._exact(reservation)
            if not ticket.entry[0] or ticket.acceptance not in (Acceptance.ACCEPTED, Acceptance.UNCERTAIN):
                ticket.conflict = True
                self._generation += 1
                return
            ticket.acceptance = Acceptance.ACCEPTED
            if ticket.receipt is None:
                ticket.receipt = PostReturnReceipt(self.session, ticket.ticket_id,
                                                  ticket.binding, uuid4().hex)
                self._generation += 1

    def observe(self, reservation):
        with self._lock:
            ticket = self._exact(reservation)
            return DeliveryObservation(ticket.acceptance, bool(ticket.entry[0]), ticket.receipt,
                                       ticket.acknowledged, not ticket.cleanup_done,
                                       ticket.released, self._conflicting(ticket))

    def acknowledge(self, reservation, receipt, recipient):
        with self._lock:
            ticket = self._exact(reservation)
            if (recipient != ticket.recipient or receipt != ticket.receipt
                    or receipt.session != self.session or receipt.ticket_id != ticket.ticket_id
                    or receipt.binding != ticket.binding or reservation.binding != ticket.binding):
                ticket.conflict = reservation._conflict = True
                self._generation += 1
                raise ValueError("conflicting exact return evidence")
            if not ticket.acknowledged:
                ticket.acknowledged = True
                self._generation += 1

    def recover(self, reservation):
        """Reap resources without submitting, running, or acknowledging."""
        ticket = self._exact(reservation)
        if ticket.cleanup_done:
            return
        if ticket.observer is not None:
            if ticket.observer.ident is None or ticket.observer.is_alive():
                return
        if ticket.drained and ticket.receipt is None and not ticket.conflict:
            self.publish_return(reservation)  # recover retained external drain publication
        if ticket.acceptance is Acceptance.REJECTED or ticket.receipt is not None or ticket.drained:
            self._dispose(ticket)

    def _dispose(self, ticket):
        # Only after external drain and observer termination. No blocking join.
        with self._lock:
            if ticket.cleanup_done or ticket.cleanup_active:
                return  # reentry joins the exact in-flight cleanup, never deletes
            ticket.cleanup_active = True
            self._generation += 1
        try:
            if not self._dispose_resource(ticket.pool_cleanup, ticket.pool):
                return
            if not self._dispose_resource(ticket.target_cleanup, ticket.target):
                return
            self._publish_cleanup(ticket)
        finally:
            with self._lock:
                for cleanup in (ticket.pool_cleanup, ticket.target_cleanup):
                    if cleanup.phase is _CleanupPhase.DELETING:
                        cleanup.phase = _CleanupPhase.UNKNOWN
                        self._generation += 1
                ticket.cleanup_active = False

    def _dispose_resource(self, cleanup, resource):
        with self._lock:
            if cleanup.phase is _CleanupPhase.COMPLETE:
                return True
            invoke = cleanup.phase is _CleanupPhase.READY
            if invoke:
                cleanup.resource = resource  # exact wrapper survives caller return loss
                if resource is None:
                    cleanup.phase = _CleanupPhase.COMPLETE
                    self._generation += 1
                    return True
        if invoke:
            # A pre-existing invalid wrapper is not evidence of our deletion.
            # Observation failure here is retryable: no delete was committed.
            if not shiboken6.isValid(resource):
                with self._lock:
                    cleanup.phase = _CleanupPhase.UNKNOWN
                    self._generation += 1
                return False
            with self._lock:
                # Linearization point: after this, only lifetime observation and
                # publication may be redriven, even if the call never returns.
                cleanup.delete_committed = True
                cleanup.phase = _CleanupPhase.DELETING
                self._generation += 1
            self._delete_resource(cleanup)  # Qt/destruction callbacks outside lock
        if cleanup.phase in (_CleanupPhase.DELETING, _CleanupPhase.UNKNOWN):
            # UNKNOWN without a committed delete cannot supply our proof.
            if not cleanup.delete_committed:
                return False
            if shiboken6.isValid(cleanup.resource):
                return False  # call outcome unknown; never blindly delete again
            self._retain_deleted(cleanup)
        self._publish_resource_cleanup(cleanup)
        return cleanup.phase is _CleanupPhase.COMPLETE

    @staticmethod
    def _delete_resource(cleanup):
        shiboken6.delete(cleanup.resource)

    def _retain_deleted(self, cleanup):
        # Same exclusively owned wrapper, after the deletion frame unwound.
        # autoDelete=False / fixed pool membership exclude a second Qt owner.
        with self._lock:
            cleanup.phase = _CleanupPhase.DELETED
            self._generation += 1

    def _publish_resource_cleanup(self, cleanup):
        with self._lock:
            if cleanup.phase is _CleanupPhase.DELETED:
                cleanup.phase = _CleanupPhase.COMPLETE
                self._generation += 1

    def _publish_cleanup(self, ticket):
        # Retain references locally so releasing Python objects cannot invoke
        # finalizers while holding the authority lock. Observer is already dead.
        retained = (ticket.pool, ticket.target, ticket.observer, ticket.notify,
                    ticket.pool_cleanup.resource, ticket.target_cleanup.resource)
        with self._lock:
            if (ticket.pool_cleanup.phase is not _CleanupPhase.COMPLETE
                    or ticket.target_cleanup.phase is not _CleanupPhase.COMPLETE):
                return
            ticket.pool = ticket.target = ticket.observer = ticket.notify = None
            ticket.pool_cleanup.resource = ticket.target_cleanup.resource = None
            ticket.cleanup_done = True
            self._generation += 1

    def release(self, reservation):
        with self._lock:
            ticket = self._exact(reservation)
            if ticket.released:
                return
            terminal = ticket.acceptance is Acceptance.REJECTED or ticket.acknowledged
            if not terminal or not ticket.cleanup_done or self._conflicting(ticket):
                return
            # Exact final evidence remains queryable in the recipient cell. No
            # unbounded executor tombstone table, and no lost-return lookup guess.
            ticket.released = True
            for index, held in enumerate(self._slots):
                if held is ticket:
                    self._slots[index] = None
                    break
            self._generation += 1

    def close_new_admission(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                self._generation += 1

    def observe_shutdown(self):
        with self._lock:
            tickets = tuple(t for t in self._slots if t is not None)
            return ExecutorShutdownObservation(
                self._closed,
                sum(t.acceptance is not Acceptance.REJECTED and t.receipt is None for t in tickets),
                sum(t.acceptance is not Acceptance.REJECTED and not t.acknowledged for t in tickets),
                sum(not t.released for t in tickets),
                sum(self._conflicting(t) for t in tickets), self._generation)

    def notify(self, reservation):
        callback = self._exact(reservation).notify
        if callback is not None:
            callback()


class QtDeliveryExecutor(ReceiptExecutor):
    """At most capacity pools + observers; each pool receives exactly one run."""
    def __init__(self, *, capacity=8, pool_factory=QThreadPool):
        super().__init__(capacity=capacity)
        self._pool_factory = pool_factory

    def submit(self, reservation):
        ticket = self._exact(reservation)
        # Preparation failure leaves positive RESERVED evidence; recovery may
        # submit this same ticket. Pool construction precedes the call boundary.
        if ticket.acceptance is not Acceptance.RESERVED:
            return
        if ticket.pool is None:
            ticket.pool = self._pool_factory()
            ticket.pool.setMaxThreadCount(1)
            ticket.target.setAutoDelete(False)
        if ticket.observer is None:
            ticket.observer = Thread(target=self._observe_pool, args=(reservation,),
                                     name="chat-delivery-observer", daemon=False)
        ticket = self._claim(reservation)
        if ticket is None:
            return
        try:
            ticket.pool.start(ticket.target)
            self._accepted(ticket)
        finally:
            # Even a dispatch caller return loss retains the same pool/ticket.
            # Empty drain without actual entry never becomes a receipt.
            ticket.observer.start()

    def _observe_pool(self, reservation):
        ticket = self._exact(reservation)
        try:
            if ticket.pool.waitForDone(-1):
                ticket.drained = True
                self.publish_return(reservation)
                self.notify(reservation)
        except Exception:
            # Retained receipt/uncertainty is recovered by the nonblocking owner.
            pass

    def recover(self, reservation):
        ticket = self._exact(reservation)
        if (ticket.receipt is None and not ticket.drained and ticket.pool is not None
                and ticket.acceptance in (Acceptance.ACCEPTED, Acceptance.UNCERTAIN)
                and ticket.observer is not None and ticket.observer.ident is not None
                and not ticket.observer.is_alive()):
            # External observation/publication failed. Retry observation alone,
            # using the same fixed pool; never submit its accepted target again.
            ticket.observer = Thread(target=self._observe_pool, args=(reservation,),
                                     name="chat-delivery-observer", daemon=False)
            ticket.observer.start()
        super().recover(reservation)


class SynchronousDeliveryExecutor(ReceiptExecutor):
    """Explicit synchronous start contract; all exact run frames end in start.

    A legacy start may raise after the inline run. That return loss does not
    erase the outside observation. Asynchronous start must use protocol v1.
    """
    def __init__(self, start, *, capacity=8):
        super().__init__(capacity=capacity)
        self._start = start

    def submit(self, reservation):
        ticket = self._claim(reservation)
        if ticket is None:
            return
        try:
            self._start(ticket.target)
        except ExecutorRejected:
            if not ticket.entry[0]:
                with self._lock:
                    ticket.acceptance = Acceptance.REJECTED
                    self._generation += 1
            raise
        finally:
            if ticket.entry[0]:
                self.publish_return(reservation)


def require_receipt_executor(executor):
    if (getattr(executor, "receipt_protocol", None) != 1
            or not all(callable(getattr(executor, name, None)) for name in (
                "reserve", "submit", "observe", "recover", "acknowledge", "release",
                "close_new_admission", "observe_shutdown"))):
        raise ExecutorIncompatible("asynchronous executor requires exact receipt protocol v1")
    return executor
