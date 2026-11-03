"""Two-step offline rehearsal using S1 ownership and the S3 HTTP path.

This coordinator grants no live access. A fresh sandbox is claimed once, and
only synthetic credentials and an explicitly supplied in-memory backend exist.
"""
import json
import os
from time import monotonic

from PySide6.QtCore import QObject, QTimer, Signal

from app.llm.generation import ResponsesGeneration
from app.llm.http_client import HttpResponsesClient
from app.llm.http_offline import SyntheticBackend
from app.llm.http_transport import ControlledHTTPTransport
from app.llm.responses import prepare_request
from app.s1.controller import ConversationController
from app.s1.storage import Sandbox
from .budget import TrialBudget
from .credentials import SessionCredentials
from .plan import TrialFailure, TrialPlan

CLAIM_NAME = "s4-offline-claim.json"


class _TrialTransport(ControlledHTTPTransport):
    def __init__(self, control, backend, budget, reservation):
        super().__init__(control, backend)
        self.budget, self.reservation = budget, reservation

    def handle_request(self, request):
        self.budget.before_post(self.reservation, request.content)
        return super().handle_request(request)


def _claim(target, plan):
    # Never inspect/adopt an existing DB, and never reuse the original new=True
    # target object: exclusive creation also rejects a second instance/process.
    if type(target) is not Sandbox or target.new is not True:
        raise TrialFailure()
    try:
        with (target.root / CLAIM_NAME).open("x", encoding="utf-8") as output:
            json.dump({"mode": "offline", "plan_sha256": plan.fingerprint}, output)
            output.flush()
            os.fsync(output.fileno())
    except (OSError, ValueError, TypeError):
        raise TrialFailure() from None


class OfflineTrial(QObject):
    _mode = "offline"
    _provider = "openai-http-offline"
    _controller_type = ConversationController

    finished = Signal()
    changed = Signal()

    def __init__(self, target, *, plan=None, backend_factory=None, storage=None,
                 close_timeout=2.0, parent=None):
        super().__init__(parent)
        self.plan = TrialPlan() if plan is None else plan
        self.plan.validate()
        self._claim_target(target)
        self.budget = TrialBudget(self.plan)
        self.credentials = self._create_credentials()
        self.backend_factory = backend_factory or (lambda index, control: SyntheticBackend())
        self.workers, self.backends = [], []
        self.phase = "startup"
        self.step = 0
        self._conversation_ids = ()
        self._sending_index = None
        self._second_started = None
        self._phase_started = monotonic()
        self._stop_requested = False
        self._statuses = ["NOT_RUN", "NOT_RUN"]
        self._ticking = False
        self._finished = False
        self._normal_completion = False
        self._last_notice = None
        self.controller = self._controller_type(target, storage=storage,
            provider=self._provider, llm_settings=self.plan.settings,
            character_source=self._character, request_preparer=self._prepare,
            generation_factory=self._generation, close_timeout=close_timeout, parent=self)
        self.controller.changed.connect(self._changed)
        self.controller.closed.connect(self._closed)
        self.timer = QTimer(self)
        self.timer.setInterval(10)
        self.timer.timeout.connect(self.tick)
        self.timer.start()

    def _claim_target(self, target):
        _claim(target, self.plan)

    def _create_credentials(self):
        return SessionCredentials("synthetic-s4-offline-token")

    def _transport(self, control, backend, reservation):
        return _TrialTransport(control, backend, self.budget, reservation)

    def _client(self, options, *, transport_factory):
        return HttpResponsesClient(options, credential_source=self.credentials,
                                   transport_factory=transport_factory)

    def _character(self, character_id):
        for index in range(2):
            expected = self.plan.request(index)
            if character_id == expected.character_id:
                return expected.character_name, self.plan.instructions
        raise TrialFailure()

    def _prepare(self, request):
        try:
            if (self._sending_index != self.step or self.phase not in ("first_running", "second_running")
                    or len(self._conversation_ids) != 2
                    or request.conversation_id != self._conversation_ids[self.step]):
                raise TrialFailure()
            if request.history:
                raise TrialFailure()
            prepared = prepare_request(request)
            self.budget.can_prepare(self.step, prepared)
            return prepared
        except Exception:
            self.budget.halt("validation")
            raise TrialFailure() from None

    def _generation(self, request):
        if request.conversation_id != self._conversation_ids[self.step]:
            self.budget.halt("validation")
            raise TrialFailure()
        index = self.step
        reservation = self.budget.reserve(index, request)
        if index == 1:
            self._second_started = monotonic()
        def client_factory(options):
            def transport_factory(control, timeout):
                backend = self.backend_factory(index, control)
                self.backends.append(backend)
                return self._transport(control, backend, reservation)
            return self._client(options, transport_factory=transport_factory)
        worker = ResponsesGeneration(request, client_factory=client_factory)
        self.workers.append(worker)
        return worker

    def _observe_status(self):
        active = self.controller.active
        if active is not None and active.terminal_saved and active.terminal is not None:
            self._statuses[self.step] = active.terminal.status

    def _changed(self):
        self._observe_status()
        if not self._finished and self.phase not in ("closing", "closed"):
            if self.controller.state in ("unsaved", "pending", "failed"):
                self._halt("persistence")
            elif self.controller.state == "cleanup_unconfirmed" or self.controller.shutdown_unconfirmed:
                self._halt("unconfirmed")
        if self.phase == "closing" and (self.controller.shutdown_unconfirmed or self.controller.state in (
                "cleanup_unconfirmed", "closing_unconfirmed")):
            self._normal_completion = False
            self.budget.halt("unconfirmed")
        # A direct GUI-thread slot runs before the owner's next queued event.
        # S1 still decides whether completed or cancellation was accepted first.
        active = self.controller.active
        if (self.phase == "second_running" and self.controller.partial and not self._stop_requested
                and active is not None and not active.cancelled and active.terminal is None):
            self._stop_requested = True
            self.controller.stop()
        self._notify()

    def _halt(self, reason):
        self._observe_status()
        self._normal_completion = False
        self.budget.halt(reason)
        self.phase = "closing"
        self.controller.begin_close()

    def stop(self):
        self.controller._owner()
        if not self._finished:
            self._halt("stopped")

    def interrupt_resume(self):
        self.controller._owner()
        self.controller.interrupt_resume()
        self.stop()

    def _closed(self):
        self._observe_status()
        self._finished = True
        if self._normal_completion:
            self.budget.halt("complete")
        self.phase = "closed"
        self.timer.stop()
        self.credentials.close()
        self._notify()
        self.finished.emit()

    def _notify(self):
        notice = json.dumps(self.summary(), sort_keys=True)
        if notice != self._last_notice:
            self._last_notice = notice
            self.changed.emit()

    def summary(self):
        controller = self.controller
        active = controller.active
        generation_returned = all(worker.physically_finished for worker in self.workers)
        storage_closed = controller.storage.physically_closed
        physical_returned = generation_returned and storage_closed
        normal_exit = controller.state == "closed" and physical_returned
        wait_state = None
        if not normal_exit:
            if (controller.state == "pending" or (active is not None and active.result is not None
                    and active.result.outcome in ("pending", "conflict"))):
                wait_state = "awaiting_persistence"
            elif controller.state == "unsaved":
                wait_state = "awaiting_unsaved_decision"
            elif (controller.state in ("cleanup_unconfirmed", "closing_unconfirmed")
                    or (controller.closing and (controller.shutdown_unconfirmed
                        or not controller.storage.physically_closed
                        or (active is not None and active.worker is not None
                            and not active.worker.physically_finished)))):
                wait_state = "awaiting_cleanup"
        return {**self.budget.summary(), "mode": self._mode, "phase": self.phase,
                "plan_sha256": self.plan.fingerprint, "turn_statuses": list(self._statuses),
                "normal_exit": normal_exit, "wait_state": wait_state, "controller_state": controller.state,
                "trial_passed": self._finished and self._normal_completion,
                "generation_return_confirmed": generation_returned, "storage_closed": storage_closed,
                "physical_return_confirmed": physical_returned}

    def _send(self, index):
        self.step = index
        self.phase = "first_running" if index == 0 else "second_running"
        self._phase_started = monotonic()
        self._sending_index = index
        try:
            accepted = self.controller.send(self.plan.inputs[index])
        finally:
            self._sending_index = None
        if not accepted:
            self._halt("validation")

    def tick(self):
        self.controller._owner()
        if self._finished or self._ticking:
            return
        self._ticking = True
        try:
            self._tick()
        finally:
            self._ticking = False
            self._notify()

    def _tick(self):
        controller = self.controller
        self._observe_status()
        if self.phase == "closing":
            if controller.shutdown_unconfirmed or controller.state in ("cleanup_unconfirmed", "closing_unconfirmed"):
                self._normal_completion = False
                self.budget.halt("unconfirmed")
            return
        if controller.state in ("unsaved", "pending", "failed"):
            self._halt("persistence")
            return
        if controller.state == "cleanup_unconfirmed" or controller.shutdown_unconfirmed:
            self._halt("unconfirmed")
            return
        if controller.closing:
            self._halt("closed")
            return
        if self.phase == "startup":
            if not controller.can_send:
                return
            snapshot = controller.snapshot
            expected = [self.plan.request(index).character_id for index in range(2)]
            if (snapshot.warning or snapshot.turns or snapshot.history or len(snapshot.conversations) != 2
                    or sorted(c.character_id for c in snapshot.conversations) != sorted(expected)
                    or any(c.next_seq != 1 for c in snapshot.conversations)):
                self._halt("validation")
                return
            self._conversation_ids = tuple(next(c.id for c in snapshot.conversations
                                                 if c.character_id == cid) for cid in expected)
            self.phase = "select_first"
        if self.phase in ("select_first", "select_second"):
            index = 0 if self.phase == "select_first" else 1
            if not controller.can_send:
                return
            if controller.snapshot.selected != self._conversation_ids[index]:
                if not controller.switch(self._conversation_ids[index]):
                    self._halt("validation")
                return
            if controller.snapshot.turns or controller.snapshot.history:
                self._halt("validation")
                return
            self._send(index)
            return
        if self.phase not in ("first_running", "second_running"):
            return
        if (self.phase == "second_running" and self._second_started is not None
                and not self._stop_requested and controller.active is not None
                and not controller.active.cancelled and controller.active.terminal is None
                and monotonic() - self._second_started >= 2):
            self._stop_requested = True
            controller.stop()
        if monotonic() - self._phase_started >= self.plan.settings.total_timeout_seconds:
            self._halt("unconfirmed")
            return
        if not controller.can_send or controller.active is not None or controller._pending is not None:
            return
        if controller.snapshot.selected != self._conversation_ids[self.step]:
            self._halt("validation")
            return
        turns = controller.snapshot.turns
        if len(turns) != 1:
            self._halt("persistence")
            return
        self._statuses[self.step] = turns[0].status
        if not all(worker.physically_finished for worker in self.workers):
            self._halt("unconfirmed")
            return
        if self.step == 0:
            if turns[0].status != "SUCCEEDED" or not turns[0].assistant:
                self._halt("provider" if turns[0].status == "FAILED" else "stopped")
                return
            try:
                self.budget.confirm_first_saved_and_closed()
            except TrialFailure:
                self._halt("validation")
                return
            self.phase = "select_second"
            return
        if turns[0].status not in ("SUCCEEDED", "CANCELLED"):
            self._halt("provider")
            return
        if turns[0].status == "CANCELLED" and not self._stop_requested:
            self._halt("stopped")
            return
        if self.budget.post_attempt_count != 2:
            self._halt("stopped")
            return
        self._normal_completion = True
        self.phase = "closing"
        controller.begin_close()


def create_offline_trial(target, *, plan=None, backend_factory=None, storage=None,
                         close_timeout=2.0, parent=None):
    return OfflineTrial(target, plan=plan, backend_factory=backend_factory, storage=storage,
                        close_timeout=close_timeout, parent=parent)
