"""明示 composition 用の UI / final-only Product Speech bridge。

通常の MainWindow 送信へ接続しない。Input/Binding/Core/Runner の authority
と物理所有権を維持し、event-loop progress から保持済み本文を回収する。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from threading import get_ident
from typing import Callable

from PySide6.QtCore import QObject, QTimer, Signal

from app.models.chat_presentation import ChatPresentation
from app.models.conversation import TurnState
from app.models.persistence import AcceptedFinalReply, FinalReplyReceipt, StopCause
from app.services.assistant_speech_pipeline import AssistantSpeechPipeline, SpeechInteractionStatus, VoiceSnapshot
from app.services.input_admission import AcceptedInput, InputAdmissionOwner
from app.services.persistence_chat_execution import PersistenceChatExecution
from app.widgets.chat_panel import ChatPanel


@dataclass(frozen=True, slots=True)
class ChatBridgeObservation:
    new_admission_closed: bool
    pending_presentations: int
    pending_final_handoffs: int
    pending_speech: int
    active_progress: bool
    obligation_generation: int
    pending_render: bool = False

    @property
    def settled(self) -> bool:
        return (self.new_admission_closed and not self.pending_presentations
                and not self.pending_final_handoffs and not self.pending_speech and not self.active_progress
                and not self.pending_render)


@dataclass(slots=True)
class _Presentation:
    execution: PersistenceChatExecution = field(repr=False)
    user_text: str = field(repr=False)
    final: AcceptedFinalReply | None = field(default=None, repr=False)
    final_receipt: FinalReplyReceipt | None = None
    final_ack: bool = False
    ui_done: bool = False
    speech_attempted: bool = False
    speech_owned: bool = False
    speech_sent: bool = False
    speech_failed: bool = False


@dataclass(frozen=True, slots=True)
class SpeechDeliveryObservation:
    """Latest final handoff attempt, never authority or generation/playback proof.

    Fixed stages and booleans only: no request identity, body, voice or exception.
    A returned feed/finish does not prove downstream acceptance or playback.
    begin_owned observes the ownership query after a normal begin return only;
    None is unobserved, including return loss. Cleanup still checks its owner.
    """

    attempt: int
    text_only: bool
    stage: str
    voice_resolved: bool | None = None
    begin_returned: bool | None = None
    begin_owned: bool | None = None
    feed_returned: bool = False
    finish_returned: bool = False
    exception_observed: bool = False


class PersistenceChatBridge(QObject):
    """One event-loop owner, attached to a fresh dedicated admission/adapter.

    Delta signals and on_terminal are hints only. UI replacements are keyed by
    exact selection/request. Speech receives only canonical accepted final text.
    Optional timer keeps progressing after signal/return loss; it is not a quit
    barrier. Composition must include Input and all existing physical owners.
    """

    progressed = Signal()

    def __init__(self, admission: InputAdmissionOwner, panel: ChatPanel, *,
                 speech: AssistantSpeechPipeline | None = None,
                 voice_for_request: Callable[[object], VoiceSnapshot | None] | None = None,
                 automatic_progress: bool = True, parent: QObject | None = None):
        super().__init__(parent)
        self.admission, self.panel, self.speech = admission, panel, speech
        self.adapter, self.binding = admission.adapter, admission.binding
        self._voice = voice_for_request
        self._thread_id = get_ident()
        self._closed = False
        self._driving = False
        self._generation = 0
        self._records: dict[PersistenceChatExecution, _Presentation] = {}
        self._speech_delivery: SpeechDeliveryObservation | None = None
        self._speech_attempts = 0
        self.adapter.attach_result_recipient(self)
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._progress)
        if automatic_progress:
            self._timer.start()

    @property
    def speech_delivery_observation(self) -> SpeechDeliveryObservation | None:
        """Read-only, bounded diagnostic. It never drives or retries Speech."""
        self._thread()
        return self._speech_delivery

    def _thread(self):
        if get_ident() != self._thread_id:
            raise RuntimeError("bridge must run on its owning event-loop thread")

    def _progress(self):
        try:
            self.advance()
        except Exception:
            # Same exact obligations remain. Never log conversation text or
            # convert mechanical progress failure into a semantic outcome.
            pass

    def cancel(self, accepted: AcceptedInput) -> None:
        self._thread()
        if (type(accepted) is not AcceptedInput or accepted.intent._owner is not self.admission
                or accepted.intent.receipt is None or accepted.intent.receipt.accepted is not accepted):
            raise ValueError("exact owned accepted input required")
        self._fence_speech(accepted.request, "user_cancelled")
        self.admission.cancel(accepted)
        self._cancel_speech(accepted.request)

    def selection_changed(self, cause: StopCause = StopCause.CONVERSATION_SWITCHED, *, expected=None):
        self._thread()
        if type(cause) is not StopCause:
            raise TypeError("typed selection stop required")
        # Pure Speech fence precedes Input's callback-capable stop delivery.
        self._fence_all_speech(cause.value)
        cleared = self.admission.selection_changed(cause, expected=expected)
        self.panel.select_bridge_view(self.binding.selection)
        self._stop_stale_speech()
        return cleared

    def latch_shutdown(self) -> None:
        self._thread()
        if not self._closed:
            self._closed = True
            self._generation += 1
        self.admission.latch_shutdown()

    def use_shutdown_progress(self) -> None:
        """Transfer timer driving to the registered shutdown participant."""
        self._thread()
        self._timer.stop()

    def begin_shutdown(self) -> None:
        self.latch_shutdown()
        self._fence_all_speech("app_shutdown")
        self.admission.begin_shutdown()
        self._stop_stale_speech()

    def _progress_signature(self):
        return (tuple(self.adapter.presentation_executions(self)),
                tuple((execution, record.final, record.final_receipt, record.final_ack,
                       record.ui_done, record.speech_attempted, record.speech_owned,
                       record.speech_sent, record.speech_failed)
                      for execution, record in self._records.items()),
                self.panel.bridge_render_pending)

    def _current_view(self, execution):
        bound = execution.request._conversation_binding
        return (bound is not None and bound.selection is self.binding.selection
                and bound.request is execution.request and bound.fence is execution.fence)

    def _live(self, execution):
        return (not self._closed and not self.admission.observe().new_admission_closed
                and execution.stop_cause is None and not execution.control.is_stop_requested()
                and self.binding.is_current(execution.request._conversation_binding)
                and self._current_view(execution) and not self._closed)

    def _cancel_speech(self, request):
        if self.speech is not None and self.speech.owns_interaction(request.request_id, request):
            self.speech.cancel_interaction(request.request_id)

    def _fence_speech(self, request, reason):
        if self.speech is not None:
            self.speech.fence_chat_interaction(request, reason=reason)

    def _fence_all_speech(self, reason):
        for execution in self.adapter.presentation_executions(self):
            self._fence_speech(execution.request, reason)

    def _stop_stale_speech(self):
        for execution in self.adapter.presentation_executions(self):
            if not self._live(execution):
                self._cancel_speech(execution.request)

    def advance(self) -> None:
        self._thread()
        if self._driving:
            return
        before = self._progress_signature()
        self._driving = True
        try:
            self.admission.advance()
            # Rendering failures must not delay exact superseded Speech cleanup.
            self._stop_stale_speech()
            if self.speech is not None and self.speech.has_pending_cancellations:
                self.speech.drive_cancellations()
            if not self.panel.select_bridge_view(self.binding.selection):
                return  # native render still active/pending; no presentation ack
            for execution in tuple(self._records):
                if execution.presentation_completed:
                    self._records.pop(execution)  # presentation ack caller return loss
            for execution in self.adapter.presentation_executions(self):
                if execution not in self._records:
                    if execution.submission is None or execution.request._conversation_binding is None:
                        raise ValueError("exact product execution and original input required")
                    self._records[execution] = _Presentation(execution, execution.submission.user_text)
                self._advance_record(self._records[execution])
            if self.speech is not None and self.speech.has_pending_cancellations:
                self.speech.drive_cancellations()
        finally:
            try:
                if before != self._progress_signature():
                    self._generation += 1
                self.progressed.emit()  # synchronous observers join this frame
            finally:
                self._driving = False

    def _advance_record(self, record):
        execution = record.execution
        request, ticket = execution.request, execution.ticket
        if ticket is None:
            return  # initial preparation/return uncertainty belongs to admission
        decision = self.adapter.owner.inspect(ticket).semantic
        if record.final is None and record.final_receipt is None and decision is not None and decision.state is TurnState.SUCCEEDED:
            final = self.adapter.owner.final_reply_for(ticket, self)
            if (final is None or final.request_owner is not request or final.receipt.ticket is not ticket
                    or final.receipt.decision is not decision
                    or len(final.text.encode("utf-8")) != decision.assistant_utf8_bytes
                    or execution.snapshot is None or execution.snapshot.context_sha256 != decision.context_sha256):
                raise ValueError("canonical accepted final handoff mismatch")
            record.final, record.final_receipt = final, final.receipt
        if record.final is not None and not record.final_ack:
            # Recipient owns the envelope before the fallible acknowledgement.
            try:
                self.adapter.owner.acknowledge_final_reply(ticket, self, record.final)
            finally:
                record.final_ack = self.adapter.owner.final_reply_acknowledged(ticket, self, record.final_receipt)
        version, preview = execution.worker.stream_preview() if execution.worker is not None else (0, "")
        if not record.ui_done:
            if self._current_view(execution):
                text = record.final.text if record.final is not None else preview
                projection = ChatPresentation(request._conversation_binding.selection, request,
                                              record.user_text, version, text, decision)
                applied = self.panel.apply_bridge_presentation(projection)
                if not applied and self._current_view(execution):
                    return  # no positive UI handoff; retain and redrive the same projection
            if decision is not None:
                record.ui_done = True
                record.user_text = ""
        if decision is None:
            if not self._live(execution):
                self._cancel_speech(request)
            return
        if decision.state is TurnState.SUCCEEDED and not record.speech_attempted:
            # Reserve before voice/Qt/TTS callbacks. Begin/feed/finish are each
            # attempted once; ambiguous Speech failure is stopped, never replayed.
            record.speech_attempted = True
            self._speech_attempts += 1
            observed = SpeechDeliveryObservation(self._speech_attempts, request.activation.plan.is_text_only,
                                                  "not_live_before_voice")
            if self.speech is None:
                observed = replace(observed, stage="speech_unavailable")
            elif self._voice is None:
                observed = replace(observed, stage="voice_resolver_unavailable")
            if self.speech is not None and self._voice is not None and self._live(execution):
                try:
                    observed = replace(observed, stage="voice_call")
                    voice = self._voice(request)
                    observed = replace(observed, stage="voice_unavailable" if voice is None else "not_live_before_begin",
                                       voice_resolved=voice is not None)
                    if voice is not None and self._live(execution):
                        observed = replace(observed, stage="begin_call")
                        returned = self.speech.begin_interaction(request.request_id, chat_request=request,
                                                                 reference_audio=voice.reference_audio, settings=voice.settings)
                        observed = replace(observed, stage="begin_ownership_check",
                                           begin_returned=returned if type(returned) is bool else None)
                        record.speech_owned = self.speech.owns_interaction(request.request_id, request)
                        observed = replace(observed, stage="not_live_before_feed" if record.speech_owned else "begin_unowned",
                                           begin_owned=record.speech_owned)
                        if record.speech_owned and self._live(execution):
                            observed = replace(observed, stage="feed_call")
                            self.speech.feed_delta(request.request_id, record.final.text)
                            observed = replace(observed, stage="not_live_before_finish", feed_returned=True)
                            if self._live(execution):
                                observed = replace(observed, stage="finish_call")
                                self.speech.finish_interaction(request.request_id, record.final.text)
                                observed = replace(observed, stage="finish_returned", finish_returned=True)
                            else:
                                record.speech_failed = True
                except Exception:
                    record.speech_failed = True
                    observed = replace(observed, exception_observed=True)
                finally:
                    try:
                        record.speech_owned = self.speech.owns_interaction(request.request_id, request)
                    finally:
                        self._speech_delivery = observed
            else:
                self._speech_delivery = observed
            record.speech_sent = True
        if record.final_ack and record.ui_done and record.speech_sent:
            record.final = None  # Speech owns text; only body-free lifecycle facts remain here
        if record.speech_owned:
            if record.speech_failed or not self._live(execution) or decision.state is not TurnState.SUCCEEDED:
                self._cancel_speech(request)
            status = self.speech.interaction_status(request.request_id)
            if status is None or status is SpeechInteractionStatus.ACTIVE:
                return
        if record.final_receipt is not None and not record.final_ack:
            return
        if record.ui_done:
            self.adapter.acknowledge_presentation(execution, self)
            # No body retention just for completed receipt identity.
            self._records.pop(execution, None)

    def observe(self) -> ChatBridgeObservation:
        """Read-only local duties; never infer Input/Speech/AppClose settlement."""
        self._thread()
        pending = self.adapter.presentation_executions(self)
        return ChatBridgeObservation(
            self._closed, len(pending),
            sum(e.ticket is not None and self.adapter.owner.final_reply_for(e.ticket, self) is not None for e in pending)
            + sum(r.final is not None and not r.final_ack for r in self._records.values()
                  if r.execution not in pending),
            sum(r.speech_owned for r in self._records.values()), self._driving, self._generation,
            self.panel.bridge_render_pending)
