"""専用trial用の読取り専用診断。受付/権限/保存/終了のownerにはならない。"""

from PySide6.QtCore import QObject, QEvent
from shiboken6 import isValid

from app.models.model_capacity import CapacityReason
from app.services.input_admission import InputReason, InputReceipt
from app.services.openai_chat_service import OpenAIChatService


class NormalGuiSendObserver(QObject):
    """Capture bounded, body-free observations; never gate, retry, acknowledge or close."""

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.records = []
        self.latest = None
        self.dropped = 0
        window.send_button.installEventFilter(self)
        window.send_button.clicked.connect(self._clicked)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.MouseButtonPress:
            self.record("mouse_press")
        elif event.type() == QEvent.Type.MouseButtonRelease:
            self.record("mouse_release")
        return False  # Diagnostics must never consume an input event.

    def _clicked(self, *_args):
        self.record("clicked")

    def record_receipt(self, receipt):
        """Pure leaf: publication may hold nonrecursive Storage/Input locks.

        Never call a UI/Startup/Recovery/Store observation here. Copy plain
        canonical slots only; timer/input snapshots collect UI state separately.
        """
        try:
            facts = dict(event="receipt", observation="observed", atomic=False, **self._receipt_facts(receipt))
        except Exception:
            facts = dict(event="receipt", observation="unknown", atomic=False)
        self._retain(facts)

    def _receipt_facts(self, receipt):
        if (type(receipt) is not InputReceipt or receipt.intent._owner is not self.window.persistence_product.admission
                or receipt.intent.receipt is not receipt):
            raise ValueError("noncanonical diagnostic receipt")
        accepted = receipt.accepted
        execution = accepted.execution if accepted is not None else None
        return dict(disposition=receipt.disposition.value,
            reason=receipt.reason.value if receipt.reason is not None else None,
            canonical_receipt_observed=True, has_request=accepted is not None,
            has_execution=execution is not None, has_ticket=execution is not None and execution.ticket is not None,
            execution_retired=bool(execution is not None and execution.retired))

    def record(self, event):
        # No text, exception value, identity/digest/path or statusBar string is copied.
        if event not in {"mouse_press", "mouse_release", "clicked", "receipt", "poll"}:
            event = "unknown"
        facts = dict(event=event, observation="unknown", atomic=False)
        try:
            window = self.window
            if not isValid(window):
                self._retain(facts)
                return
            panel, product = window.chat_panel, window.persistence_product
            editor = product.editor if product is not None else None
            startup = getattr(window, "persistent_startup", None)
            service = window._chat_service
            label = getattr(service, "provider_label", None)
            provider = ("fake" if label == "Fake / Offline" else
                        "real_bounded" if label == "OpenAI / Real (bounded trial)" else
                        "real_unauthorized" if type(service) is OpenAIChatService and service._client is None else "unknown")
            disposition, reason = editor.last_submit_status if editor is not None else (None, None)
            reasons = {item.value for item in InputReason} | {item.value for item in CapacityReason} | {
                "ui_not_ready", "draft_settlement", "building", "recovery", "startup"}
            intent = editor._intent if editor is not None else None
            receipt = intent.receipt if intent is not None else None
            accepted = receipt.accepted if receipt is not None else None
            execution = accepted.execution if accepted is not None else None
            facts.update(observation="observed", send_enabled=panel.send_button.isEnabled(),
                input_enabled=panel.message_input.isEnabled(), ui_accepting=bool(panel._accepts_messages),
                closing=bool(window._is_closing), editor_closed=bool(editor is not None and editor._closed),
                startup_ready=bool(startup is None or startup.sending_ready), provider=provider,
                disposition=disposition if disposition in {"idle", "in_progress", "accepted", "rejected", "draft"} else "unknown",
                reason=reason if reason in reasons else None,
                has_intent=intent is not None, canonical_receipt_observed=receipt is not None,
                has_request=(accepted is not None) if receipt is not None else None,
                has_execution=(execution is not None) if receipt is not None else None,
                has_ticket=(execution is not None and execution.ticket is not None) if receipt is not None else None,
                execution_retired=bool(execution is not None and execution.retired) if receipt is not None else None)
            if receipt is not None:
                facts.update(self._receipt_facts(receipt))
        except Exception:
            # Missing/inconsistent observation is UNKNOWN, never false rejection or success.
            facts = dict(event=event, observation="unknown", atomic=False)
        self._retain(facts)

    def _retain(self, facts):
        self.latest = facts
        if facts["event"] == "poll":
            return  # A long READY wait must not exhaust the actual input-event evidence.
        if len(self.records) < 128:
            self.records.append(facts)
        else:
            self.dropped += 1
