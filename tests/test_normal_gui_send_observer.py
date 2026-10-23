"""診断失敗はUNKNOWN、本文の混入なし、長時間pollでも実入力の記録余地を保持。"""

import json
from types import SimpleNamespace

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QWidget, QPushButton, QLineEdit

from scripts.normal_gui_send_observer import NormalGuiSendObserver
from app.models.chat_submission import ChatSubmission
from app.services.input_admission import InputIntent, InputReceipt, InputDisposition


def test_observer_unknown_is_body_free_and_poll_cannot_exhaust_click_evidence(qapp):
    window = QWidget()
    window.send_button = QPushButton(window)
    window.chat_panel = SimpleNamespace(send_button=window.send_button, message_input=QLineEdit(window), _accepts_messages=True)
    editor = SimpleNamespace(last_submit_status=("synthetic private body", "synthetic exception value"), _intent=None, _closed=False)
    window.persistence_product = SimpleNamespace(editor=editor)
    window._is_closing = False
    window._chat_service = SimpleNamespace(provider_label="synthetic private label")
    observer = NormalGuiSendObserver(window)
    try:
        window.show()
        for _ in range(200):
            observer.record("poll")
        assert observer.records == [] and observer.dropped == 0
        QTest.mouseClick(window.send_button, Qt.MouseButton.LeftButton)
        assert [item["event"] for item in observer.records] == ["mouse_press", "mouse_release", "clicked"]
        assert observer.records[0]["provider"] == "unknown"
        assert observer.records[0]["disposition"] == "unknown" and observer.records[0]["reason"] is None
        assert observer.records[0]["has_request"] is None  # Absence of a captured receipt is not rejection.
        assert not observer.records[0]["canonical_receipt_observed"]
        editor.last_submit_status = ("accepted", None)
        observer.record("poll")
        assert observer.latest["disposition"] == "accepted" and observer.latest["has_request"] is None
        observer.record_receipt(SimpleNamespace(secret="synthetic foreign receipt"))
        assert observer.records[-1] == dict(event="receipt", observation="unknown", atomic=False)
        del window.persistence_product
        observer.record("receipt")
        assert observer.records[-1] == dict(event="receipt", observation="unknown", atomic=False)
        assert "synthetic" not in json.dumps(observer.records)
        assert not observer.latest.get("has_request")
    finally:
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)


def test_receipt_publication_observer_uses_only_plain_slots_under_owner_locks(qapp, monkeypatch):
    from threading import Lock
    from scripts import normal_gui_send_observer as module
    window = QWidget()
    window.send_button = QPushButton(window)
    owner = object()
    window.persistence_product = SimpleNamespace(admission=owner)
    intent = InputIntent(ChatSubmission(1, "synthetic receipt body", 1), None, None, owner)
    receipt = InputReceipt(intent, InputDisposition.ACCEPTED, accepted=SimpleNamespace(execution=None))
    object.__setattr__(intent, "_receipt", receipt)
    observer = NormalGuiSendObserver(window)
    def forbidden(*_args):
        raise AssertionError("UI/Startup/Store observation inside publication")
    monkeypatch.setattr(module, "isValid", forbidden)
    try:
        with Lock():
            observer.record_receipt(receipt)
        facts = observer.records[-1]
        assert facts["observation"] == "observed" and facts["canonical_receipt_observed"]
        assert facts["has_request"] and not facts["has_execution"]
        assert "synthetic" not in json.dumps(facts)
        assert observer.__dict__.keys() >= {"records", "latest", "window"}
        assert not any(value is receipt or value is intent for value in observer.__dict__.values())
    finally:
        window.deleteLater()
        QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)
