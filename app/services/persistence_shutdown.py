"""Optional storage barrier. Semantic/write policy remains in the exact owner.

Qt timers drive canonical progress. Only the dedicated close thread calls the
synchronous store API; SQLite and connection release remain on its QThread.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from math import ceil
from threading import Thread, get_ident
from time import monotonic

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from app.models.persistence import PersistenceObservation
from app.models.storage_progress import StorageObservation
from app.services.conversation_store import ConversationStore, StoragePhase
from app.services.persistence_chat_execution import (
    ChatExecutionShutdownObservation, PersistenceChatExecutionAdapter,
)
from app.services.turn_persistence import TurnPersistenceOwner
from app.services.input_admission import InputAdmissionOwner, InputAdmissionObservation
from app.services.conversation_binding import ConversationBindingObservation
from app.services.persistence_chat_bridge import PersistenceChatBridge, ChatBridgeObservation
from app.workers.chat_action_lifecycle import ExternalCall, call_external


@dataclass(frozen=True, slots=True)
class PersistenceShutdownRegistration:
    owner: TurnPersistenceOwner = field(repr=False)
    adapter: PersistenceChatExecutionAdapter | None = field(default=None, repr=False)
    admission: InputAdmissionOwner | None = field(default=None, repr=False)
    bridge: PersistenceChatBridge | None = field(default=None, repr=False)

    @property
    def driver(self):
        return self.bridge or self.admission or self.adapter or self.owner


@dataclass(frozen=True, slots=True)
class PersistenceShutdownObservation:
    shutdown_started: bool
    owners: tuple[PersistenceObservation, ...]
    adapters: tuple[ChatExecutionShutdownObservation, ...]
    stores: tuple[StorageObservation, ...]
    pending_close_jobs: int
    failed_close_jobs: int
    pending_notifications: int
    failures: tuple[str, ...]
    obligation_generation: tuple[int, ...]
    inputs: tuple[InputAdmissionObservation, ...] = ()
    bindings: tuple[ConversationBindingObservation, ...] = ()
    bridges: tuple[ChatBridgeObservation, ...] = ()

    @property
    def drained(self) -> bool:
        return (self.shutdown_started and not self.failures
                and all(o.drained for o in self.owners)
                and all(a.settled for a in self.adapters)
                and all(i.settled for i in self.inputs)
                and all(b.settled for b in self.bindings)
                and all(b.settled for b in self.bridges)
                and all(not (s.pending_physical_work or s.pending_handoffs
                             or s.pending_private_retention) for s in self.stores))

    @property
    def settled(self) -> bool:
        return (self.drained and all(o.settled for o in self.owners)
                and all(s.physically_closed for s in self.stores)
                and not self.pending_close_jobs and not self.failed_close_jobs
                and not self.pending_notifications)

    @property
    def blockers(self) -> tuple[str, ...]:
        values = []
        if not self.shutdown_started or any(not o.new_admission_closed for o in self.owners):
            values.append("persistence.admission")
        for name, field_name in (
            ("logical", "unresolved_logical_tickets"),
            ("physical", "pending_physical_work"),
            ("handoff", "pending_handoffs"),
            ("retention", "pending_private_retention"),
            ("retry_reconciliation", "retry_or_reconciliation_pending"),
        ):
            if any(getattr(o, field_name) for o in self.owners):
                values.append("persistence." + name)
        if any(not a.settled for a in self.adapters):
            values.append("persistence.execution")
        for name, field_name in (
            ("admission", "new_admission_closed"), ("held", "held_requests"),
            ("draft", "unaccepted_drafts"), ("preparation", "pending_preparations"),
            ("stop", "pending_stops"), ("handoff", "pending_handoffs"),
            ("retention", "pending_private_retention"), ("ack", "pending_acknowledgements"),
        ):
            if any((not getattr(i, field_name) if name == "admission" else getattr(i, field_name))
                   for i in self.inputs):
                values.append("input." + name)
        if any(not b.settled for b in self.bindings):
            values.append("input.binding")
        if any(not b.settled for b in self.bridges):
            values.append("input.bridge")
        if (any(not o.storage_physically_closed for o in self.owners)
                or any(not s.physically_closed or s.pending_physical_work
                       or s.pending_handoffs or s.pending_private_retention for s in self.stores)
                or self.pending_close_jobs):
            values.append("persistence.storage")
        if self.failed_close_jobs:
            values.append("persistence.close_failed")
        if self.pending_notifications:
            values.append("persistence.notification")
        values.extend("persistence." + f for f in self.failures)
        return tuple(dict.fromkeys(values))


@dataclass(eq=False)
class _CloseJob:
    store: ConversationStore = field(repr=False)
    thread: Thread | None = field(default=None, repr=False)
    launch: ExternalCall = field(default_factory=lambda: ExternalCall(capture=False), repr=False)
    call: ExternalCall = field(default_factory=lambda: ExternalCall(capture=False), repr=False)
    requested: bool = True
    accepted: bool = False
    acceptance_uncertain: bool = False
    published: bool = False
    settled: bool = False
    attempts: int = 0

    @property
    def physically_returned(self) -> bool:
        # The API's result slot precedes wrapper return. Neither it nor a
        # notification proves Thread completion; ident remains after return.
        return (self.thread is not None and self.thread.ident is not None
                and not self.thread.is_alive() and self.call.physically_returned)


def launch_store_close(job, run_close):
    """Shared physical launch protocol for AppClose and construction rollback."""
    if job.thread is not None:
        return
    job.thread = Thread(target=run_close, args=(job,), name="persistence-close", daemon=False)
    job.attempts += 1
    job.acceptance_uncertain = True
    try:
        call_external(job.launch, job.thread.start)
    finally:
        if job.thread.ident is not None:
            job.accepted = True
            job.acceptance_uncertain = False


def retry_store_close(job, launch):
    if job.physically_returned and job.published and not job.call.succeeded:
        job.thread = None
        job.call = ExternalCall(capture=False)
        job.launch = ExternalCall(capture=False)
        job.published = job.accepted = False
        launch(job)


class PersistenceShutdownParticipant(QObject):
    """Exact registrations, progress scheduling and close-job ownership only.

    Construct/bind/drive/observe on its Qt thread. notify_progress() can be used
    by another thread. No provider, retry engine, consent or recovery write.
    """

    progress_changed = Signal()
    _wake_requested = Signal()

    def __init__(self, registrations=(), *, parent=None, monotonic_clock=monotonic):
        super().__init__(parent)
        self._thread_id = get_ident()
        self._registrations: list[PersistenceShutdownRegistration] = []
        self._runtime_bound = False
        self._runtime_pipeline = None
        self._jobs: dict[ConversationStore, _CloseJob] = {}
        self._storage_close_guards = {}
        self._closing = False
        self._driving = False
        self._latches_complete = False
        self._shutdown_complete = False
        self._initializing_shutdown = False
        self._errors: set[str] = set()
        self._notification_pending = False
        self._generation = 0
        self._last_observation = None
        self._delay_ms = 50
        self._monotonic = monotonic_clock
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.drive)
        self._wake_requested.connect(self._on_wake)
        for registration in registrations:
            self.register(registration)

    def _thread(self) -> None:
        # Match Input/Bridge's construction-thread contract without adopting a
        # foreign Python thread into Qt just to reject its observation call.
        if get_ident() != self._thread_id:
            raise RuntimeError("shutdown participant must run on its owning Qt thread")

    def validate_runtime(self, pipeline) -> None:
        self._thread()
        if self._runtime_bound and self._runtime_pipeline is not pipeline:
            raise ValueError("AppClose runtime barrier is already fixed")
        for registration in self._registrations:
            if (registration.bridge is not None and registration.bridge.speech is not None
                    and registration.bridge.speech is not pipeline):
                raise ValueError("bridge Speech owner must participate in the exact AppClose runtime barrier")
        self._runtime_pipeline = pipeline
        self._runtime_bound = True

    def register(self, registration: PersistenceShutdownRegistration) -> None:
        self._thread()
        if self._closing or type(registration) is not PersistenceShutdownRegistration:
            raise ValueError("exact registration must precede shutdown")
        if registration.adapter is not None and registration.adapter.owner is not registration.owner:
            raise ValueError("adapter must belong to the exact persistence owner")
        self._validate_composition(registration)
        if registration.admission is not None:
            if registration.admission.adapter is not registration.adapter:
                raise ValueError("input admission must belong to the exact registered adapter")
            registration.admission.observe()  # enforce the input event-loop owner
        if registration.bridge is not None:
            if registration.admission is None or registration.bridge.admission is not registration.admission:
                raise ValueError("bridge must belong to the exact registered input admission")
            registration.bridge.observe()
            if (self._runtime_bound and registration.bridge.speech is not None
                    and registration.bridge.speech is not self._runtime_pipeline):
                raise ValueError("bridge Speech owner must participate in the exact AppClose runtime barrier")
        for prior in self._registrations:
            if prior.owner is registration.owner:
                if (prior.adapter is registration.adapter and prior.admission is registration.admission
                        and prior.bridge is registration.bridge):
                    return
                raise ValueError("persistence owner already has a progress driver")
        self._registrations.append(registration)
        self._generation += 1
        if registration.adapter is not None:
            registration.adapter.runner.execution_completed.connect(self.notify_progress)

    @staticmethod
    def _validate_composition(registration) -> None:
        if (registration.adapter is not None and not registration.adapter.shutdown_composition_matches(
                registration.admission, registration.bridge)):
            raise ValueError("registered input/bridge must match the exact adapter composition")

    def register_storage_close_guard(self, store, guard) -> None:
        """Pure, nonblocking product duty checked before physical Store close.

        An external metadata worker must return before its dedicated Storage
        owner can release ownership. This adds no logical settlement policy.
        """
        self._thread()
        if self._closing or store in self._storage_close_guards or not callable(guard):
            raise ValueError("storage close guard cannot be registered")
        if not any(store in r.owner.storage_owners() for r in self._registrations):
            raise ValueError("storage close guard requires an owned Store")
        self._storage_close_guards[store] = guard
        self._generation += 1

    def _storage_close_ready(self, store):
        guard = self._storage_close_guards.get(store)
        return guard is None or guard()

    def latch_shutdown(self) -> None:
        self._thread()
        if self._latches_complete:
            return
        if not self._closing:
            self._closing = True  # before any potentially reentrant owner method
            self._generation += 1
        self._latches_complete = False
        failed = False
        for registration in self._registrations:
            try:
                registration.driver.latch_shutdown()
                self._validate_composition(registration)
            except Exception:
                failed = True  # still latch every other registration before callbacks
        if failed:
            raise RuntimeError("shutdown admission closure incomplete")
        self._latches_complete = True

    def begin_shutdown(self) -> None:
        self._thread()
        if self._initializing_shutdown:
            return
        self._initializing_shutdown = True
        try:
            if not self._latches_complete:
                self.latch_shutdown()
            if not self._shutdown_complete:
                for registration in self._registrations:
                    if registration.bridge is not None:
                        registration.bridge.use_shutdown_progress()
                    if registration.admission is not None:
                        registration.driver.begin_shutdown()
                    else:
                        registration.driver.shutdown()
                self._shutdown_complete = True
        finally:
            self._initializing_shutdown = False
        self.notify_progress()

    def notify_progress(self, *_args) -> None:
        # Thread-safe Qt wakeup; the receiving slot coalesces duplicate events.
        self._wake_requested.emit()

    @Slot()
    def _on_wake(self) -> None:
        if self._closing and not self._driving:
            if not self._timer.isActive() or self._timer.remainingTime() > 0:
                self._timer.start(0)

    def _collect(self):
        for registration in self._registrations:
            self._validate_composition(registration)
        owners = tuple(r.owner.observe() for r in self._registrations)
        adapters = tuple(r.adapter.observe_shutdown() for r in self._registrations if r.adapter is not None)
        stores = tuple(dict.fromkeys(s for r in self._registrations for s in r.owner.storage_owners()))
        observations = tuple(s.observe() for s in stores)
        inputs = tuple(r.admission.observe() for r in self._registrations if r.admission is not None)
        bindings = tuple(r.admission.binding.observe() for r in self._registrations if r.admission is not None)
        bridges = tuple(r.bridge.observe() for r in self._registrations if r.bridge is not None)
        if (any(type(o) is not PersistenceObservation for o in owners)
                or any(type(a) is not ChatExecutionShutdownObservation for a in adapters)
                or any(type(s) is not StorageObservation for s in observations)
                or any(type(i) is not InputAdmissionObservation for i in inputs)
                or any(type(b) is not ConversationBindingObservation for b in bindings)
                or any(type(b) is not ChatBridgeObservation for b in bridges)):
            raise RuntimeError("persistence observation unavailable")
        return owners, adapters, stores, observations, inputs, bindings, bridges

    def observe(self) -> PersistenceShutdownObservation:
        self._thread()
        # Same common stable interval as core. No drive, receipt collection,
        # notification, close, or private runnable access in this path.
        for _ in range(3):
            first = self._collect()
            if first == self._collect():
                break
        else:
            raise RuntimeError("persistence observation unavailable")
        owners, adapters, _stores, observations, inputs, bindings, bridges = first
        jobs = tuple(self._jobs.values())
        generations = (self._generation, *(o.obligation_generation for o in owners),
                       *(a.obligation_generation for a in adapters),
                       *(a.executor_generation for a in adapters), *(s.generation for s in observations),
                       *(i.obligation_generation for i in inputs),
                       *(b.obligation_generation for b in bindings),
                       *(b.obligation_generation for b in bridges))
        return PersistenceShutdownObservation(
            self._closing and self._latches_complete and self._shutdown_complete,
            owners, adapters, observations,
            sum(not j.settled for j in jobs),
            sum(j.physically_returned and not j.call.succeeded for j in jobs),
            int(self._notification_pending), tuple(sorted(self._errors)), generations,
            inputs, bindings, bridges,
        )

    @staticmethod
    def _run_close(job: _CloseJob) -> None:
        try:
            call_external(job.call, job.store.close)
        except BaseException:
            # Body/raw exception/SQL parameters never enter diagnostics.
            pass

    def _launch_close(self, job: _CloseJob) -> None:
        launch_store_close(job, self._run_close)

    def _publish_close_result(self, job: _CloseJob) -> None:
        job.published = True

    def _settle_close(self, job: _CloseJob) -> None:
        if not job.physically_returned:
            return
        job.accepted = True
        job.acceptance_uncertain = False
        if not job.published:
            self._publish_close_result(job)
        if job.published and job.call.succeeded and job.store.observe().physically_closed:
            job.settled = True

    def _retry_failed_close(self, job: _CloseJob) -> None:
        # A positively failed and physically returned attempt can redrive the
        # same store/job. Success/return loss only redrives publication.
        retry_store_close(job, self._launch_close)

    def _publish_progress(self) -> None:
        self.progress_changed.emit()

    def _drive_mandatory_close(self) -> None:
        """Observation failure cannot erase available physical cleanup facts."""
        if not self._latches_complete or not self._shutdown_complete:
            return
        for registration in self._registrations:
            try:
                stores = registration.owner.storage_owners()
                for store in stores:
                    if (store not in self._jobs
                            and self._storage_close_ready(store)
                            and store.phase in (StoragePhase.FAILED, StoragePhase.INSPECTION, StoragePhase.CLOSING)
                            and not store.observe().write_admission_open):
                        job = _CloseJob(store)
                        self._jobs[store] = job
                        self._generation += 1
                        self._launch_close(job)
            except Exception:
                self._errors.add("observation")

    @Slot()
    def drive(self) -> None:
        self._thread()
        if not self._closing or self._driving or self._initializing_shutdown:
            return
        self._timer.stop()
        self._driving = True
        try:
            try:
                if not self._latches_complete or not self._shutdown_complete:
                    self.begin_shutdown()
                self._errors.discard("shutdown")
            except Exception:
                self._errors.add("shutdown")
            progress_failed = False
            for registration in self._registrations:
                try:
                    registration.driver.advance()
                except Exception:
                    progress_failed = True
            if progress_failed:
                self._errors.add("progress")
            else:
                self._errors.discard("progress")
            # Pending close publication is recovered before another action;
            # each exact job is owned before thread start can reenter/fail.
            close_failed = False
            for job in tuple(self._jobs.values()):
                try:
                    if job.thread is None and not job.launch.started:
                        self._launch_close(job)
                    self._retry_failed_close(job)
                    self._settle_close(job)
                except Exception:
                    close_failed = True
            if close_failed:
                self._errors.add("close_publication")
            else:
                self._errors.discard("close_publication")
            try:
                observation = self.observe()
                owners, adapters, stores, _facts, _inputs, _bindings, _bridges = self._collect()
                normal_drain = (observation.drained and all(o.drained for o in owners)
                                and all(a.settled for a in adapters))
                for store in stores:
                    if store in self._jobs:
                        continue
                    if not self._storage_close_ready(store):
                        continue
                    # Incident/inspection already closes write admission.
                    # This is mandatory physical cleanup, never logical success.
                    mandatory = store.phase in (StoragePhase.FAILED, StoragePhase.INSPECTION, StoragePhase.CLOSING)
                    fresh = self.observe()
                    normal = (normal_drain and fresh.drained
                              and observation.obligation_generation == fresh.obligation_generation)
                    if self._latches_complete and self._shutdown_complete and (normal or mandatory):
                        job = _CloseJob(store)
                        self._jobs[store] = job
                        self._generation += 1
                        self._launch_close(job)
                self._errors.discard("observation")
            except Exception:
                self._errors.add("observation")
                self._drive_mandatory_close()
            self._notification_pending = True
            try:
                self._publish_progress()
            except Exception:
                self._errors.add("notification")
            else:
                self._notification_pending = False
                self._errors.discard("notification")
        finally:
            self._driving = False
            self._schedule_progress()

    def _schedule_progress(self) -> None:
        try:
            observation = self.observe()
            guard_states = tuple((store, self._storage_close_ready(store))
                                 for store in self._storage_close_guards)
            guard_pending = any(not ready or (store not in self._jobs and (
                observation.drained or store.phase in (StoragePhase.FAILED, StoragePhase.INSPECTION, StoragePhase.CLOSING)))
                for store, ready in guard_states)
            deadline = min((d for r in self._registrations
                            if (d := (r.adapter or r.owner).next_retry_at()) is not None), default=None)
            # Generation is checked by the barrier, but repeated progress
            # calls themselves are not evidence that retry polling should reset.
            signature = (tuple(replace(o, obligation_generation=0) for o in observation.owners),
                         tuple(replace(s, generation=0) for s in observation.stores),
                         tuple(replace(a, obligation_generation=0, executor_generation=0)
                             for a in observation.adapters),
                         tuple(replace(i, obligation_generation=0) for i in observation.inputs),
                         tuple(replace(b, obligation_generation=0) for b in observation.bindings),
                         tuple(replace(b, obligation_generation=0) for b in observation.bridges),
                         observation.pending_close_jobs,
                         observation.failed_close_jobs, observation.pending_notifications, observation.failures,
                         guard_states)
            if signature != self._last_observation:
                self._delay_ms = 50
                self._last_observation = signature
            else:
                self._delay_ms = min(1000, self._delay_ms * 2)
            mechanical = (guard_pending or bool(self._errors) or bool(observation.pending_notifications)
                          or bool(observation.pending_close_jobs)
                          or any(o.pending_physical_work for o in observation.owners)
                          or any(a.progress_pending for a in observation.adapters)
                          or any(i.progress_pending for i in observation.inputs)
                          or any(b.pending_loads for b in observation.bindings)
                          or any(not b.settled for b in observation.bridges))
            if observation.settled or (not mechanical and deadline is None):
                return  # idle logical BLOCKED/retention alone does not spin
            delay = self._delay_ms
            if deadline is not None:
                until_deadline = ceil((deadline - self._monotonic()) * 1000)
                if until_deadline > 0:
                    delay = min(delay, until_deadline)
        except Exception:
            self._errors.add("observation")
            delay = self._delay_ms = min(1000, self._delay_ms * 2)
        self._timer.start(delay)
