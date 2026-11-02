"""S3 GUI contracts over the real HTTP stack and an in-memory network backend."""
from dataclasses import replace
import gc
import json
import os
import socket
import sys
import traceback
from threading import Event

import pytest

from app.llm.credentials import MemoryCredential
from app.llm.http_client import HttpResponsesClient
from app.llm.http_offline import SyntheticBackend, SyntheticNetworkStream
from app.llm.http_transport import ControlledHTTPTransport
from app.models.llm_settings import LLMSettings
from app.s1.model import InitialWrite, TerminalWrite
from app.s1.storage import Sandbox, StorageWorker
from app.s3.composition import create_controller
from app.s3.window import HttpConversationWindow
from test_s1_gui import wait


@pytest.fixture(autouse=True)
def no_external_network_or_credentials(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("network attempt prohibited")
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    original_get, original_item = os._Environ.get, os._Environ.__getitem__
    forbidden = {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "SSLKEYLOGFILE"}
    def guarded_get(self, key, default=None):
        if key.upper().startswith("OPENAI_") or key.upper() in forbidden:
            raise AssertionError("credential/network environment lookup prohibited")
        return original_get(self, key, default)
    def guarded_item(self, key):
        if key.upper().startswith("OPENAI_") or key.upper() in forbidden:
            raise AssertionError("credential/network environment lookup prohibited")
        return original_item(self, key)
    monkeypatch.setattr(os._Environ, "get", guarded_get)
    monkeypatch.setattr(os._Environ, "__getitem__", guarded_item)


@pytest.fixture
def s3(qapp, tmp_path):
    controllers, workers, backends, gates, faults = [], [], [], [], []
    def make(*, provider="http-offline", target=None, settings=None, hook=None, backend_factory=None):
        target = target or Sandbox.prepare(tmp_path / ("s3-" + str(len(controllers))), create=True)
        storage = StorageWorker(target, hook=hook)
        def factory(options):
            def transport(control, timeout):
                backend = backend_factory() if backend_factory else SyntheticBackend(delay=0)
                backends.append(backend)
                return ControlledHTTPTransport(control, backend)
            return HttpResponsesClient(options, credential_source=lambda: MemoryCredential("synthetic-offline-token"),
                                       transport_factory=transport)
        controller = create_controller(target, provider=provider, settings=settings,
            storage=storage, client_factory=factory if provider == "http-offline" else None,
            close_timeout=.03)
        original = controller.generation_factory
        def track(request):
            worker = original(request)
            workers.append(worker)
            return worker
        controller.generation_factory = track
        controllers.append(controller)
        wait(qapp, lambda: controller.can_send)
        return controller
    make.backends, make.gates, make.faults = backends, gates, faults
    yield make
    for gate in gates:
        gate.set()
    for fault in faults:
        fault[0] = False
    for worker in workers:
        worker.stop()
        if hasattr(worker, "retry_cleanup"):
            worker.retry_cleanup()
    for worker in workers:
        wait(qapp, lambda: worker.physically_finished, timeout=5)
    for controller in controllers:
        controller.timer.stop()
        if controller.storage._store:
            controller.storage._store.hook = lambda *args: None
        if not controller.storage.physically_closed:
            if not controller.storage._closing:
                future = controller.storage.submit("close")
                wait(qapp, future.done)
            wait(qapp, lambda: controller.storage.physically_closed)


def close(qapp, controller):
    controller.begin_close()
    wait(qapp, lambda: controller.state == "closed")
    assert controller.storage.physically_closed


def payload(backend):
    wire = b"".join(backend.streams[0].writes)
    return json.loads(wire.split(b"\r\n\r\n", 1)[1])


@pytest.mark.parametrize("provider", ["fake", "openai-offline", "http-offline"])
def test_gui_provider_roundtrip_preserves_same_owner(qapp, s3, provider):
    controller = s3(provider=provider)
    window = HttpConversationWindow(controller)
    window.editor.setPlainText("合成GUIの入力\n🙂")
    window.send_button.click()
    wait(qapp, lambda: controller.can_send and len(controller.snapshot.turns) == 1)
    turn = controller.snapshot.turns[0]
    assert turn.status == "SUCCEEDED" and turn.user == "合成GUIの入力\n🙂"
    assert turn.assistant
    assert "Offline" in controller.provider_label
    if provider == "http-offline":
        assert turn.assistant.startswith("【OpenAI HTTP形式の模擬返答】")
        assert s3.backends[0].streams[0].closed
    else:
        assert not s3.backends
    close(qapp, controller)
    window.deleteLater()


def test_settings_apply_is_atomic_and_invalid_values_preserve_previous(qapp, s3):
    controller = s3()
    window = HttpConversationWindow(controller)
    original = controller.llm_settings
    window.model_edit.setText("offline-selected-model")
    window.tokens_spin.setValue(99)
    window.read_timeout_spin.setValue(.5)
    window.total_timeout_spin.setValue(2)
    window.reasoning_box.setCurrentIndex(window.reasoning_box.findData("low"))
    assert window.apply_settings()
    assert controller.llm_settings == replace(original, model="offline-selected-model", max_output_tokens=99,
        read_timeout_seconds=.5, total_timeout_seconds=2, reasoning_effort="low")
    accepted = controller.llm_settings
    window.model_edit.setText("")
    assert not window.apply_settings() and controller.llm_settings is accepted
    window.model_edit.setText("offline-selected-model")
    window.total_timeout_spin.setValue(.1)
    assert not window.apply_settings() and controller.llm_settings is accepted
    close(qapp, controller)
    window.deleteLater()


def test_settings_are_frozen_before_initial_save_and_next_send_uses_new_settings(qapp, s3):
    entered, release = Event(), Event()
    s3.gates.append(release)
    initial = []
    def hook(stage, command, connection):
        if stage == "before_commit" and isinstance(command, InitialWrite) and not initial:
            initial.append(command)
            entered.set()
            assert release.wait(4)
    controller = s3(hook=hook, settings=LLMSettings(model="offline-first"))
    window = HttpConversationWindow(controller)
    assert controller.send("初回の合成入力")
    wait(qapp, entered.is_set)
    assert not s3.backends
    assert not window.apply_settings_button.isEnabled()
    window.model_edit.setText("offline-second")
    assert not window.apply_settings()
    assert controller.active.request.llm_settings.model == "offline-first"
    release.set()
    wait(qapp, lambda: controller.can_send)
    assert payload(s3.backends[0])["model"] == "offline-first"
    assert window.apply_settings()
    assert controller.send("次の合成入力")
    wait(qapp, lambda: controller.can_send and len(controller.snapshot.turns) == 2)
    second = payload(s3.backends[1])
    assert second["model"] == "offline-second"
    assert [item["role"] for item in second["input"]] == ["user", "assistant", "user"]
    close(qapp, controller)
    window.deleteLater()


@pytest.mark.parametrize("intent", ["stop", "switch", "resume", "close"])
def test_headers_wait_cancel_prevents_late_result_and_keeps_gui_responsive(qapp, s3, intent):
    entered, release = Event(), Event()
    s3.gates.append(release)
    class BlockingStream(SyntheticNetworkStream):
        def read(self, max_bytes, timeout=None):
            if self._position == 0:
                entered.set()
                assert release.wait(4)
            return super().read(max_bytes, timeout)
    class BlockingBackend(SyntheticBackend):
        def connect_tcp(self, *args, **kwargs):
            stream = BlockingStream(self.wire, delay=0)
            self.streams.append(stream)
            return stream
    controller = s3(backend_factory=BlockingBackend)
    window = HttpConversationWindow(controller)
    assert controller.send("停止対象の合成入力")
    wait(qapp, entered.is_set)
    target = controller.snapshot.conversations[1].id
    if intent == "switch":
        controller.switch(target)
    elif intent == "resume":
        controller.interrupt_resume()
    elif intent == "close":
        controller.begin_close()
    else:
        controller.stop()
    qapp.processEvents()
    assert not controller.can_send and not window.apply_settings()
    assert not controller.active.worker.physically_finished
    release.set()
    if intent == "close":
        wait(qapp, lambda: controller.state == "closed")
    elif intent == "switch":
        wait(qapp, lambda: controller.can_send and controller.snapshot.selected == target)
        assert not controller.snapshot.turns
        controller.switch(controller.snapshot.conversations[0].id)
        wait(qapp, lambda: controller.can_send)
        assert controller.snapshot.turns[0].status == "CANCELLED"
        close(qapp, controller)
    else:
        wait(qapp, lambda: controller.can_send)
        assert controller.snapshot.turns[0].status == "CANCELLED"
        assert controller.snapshot.turns[0].assistant is None
        close(qapp, controller)
    assert all(stream.closed for stream in s3.backends[0].streams)
    window.deleteLater()


def test_completed_save_survives_cleanup_failure_and_stop_without_recalling_http(qapp, s3, monkeypatch):
    unraisable = []
    monkeypatch.setattr(sys, "unraisablehook", lambda event: unraisable.append((type(event.exc_value).__name__, [(frame.name, frame.lineno) for frame in traceback.extract_tb(event.exc_traceback)])))
    fault = [True]
    s3.faults.append(fault)
    class CloseFaultStream(SyntheticNetworkStream):
        def close(self):
            if fault[0]:
                raise OSError("synthetic private close detail")
            super().close()
    class CloseFaultBackend(SyntheticBackend):
        def connect_tcp(self, *args, **kwargs):
            stream = CloseFaultStream(self.wire, delay=0)
            self.streams.append(stream)
            return stream
    controller = s3(backend_factory=CloseFaultBackend)
    window = HttpConversationWindow(controller)
    assert controller.send("終了確認の合成入力")
    wait(qapp, lambda: controller.state == "cleanup_unconfirmed")
    assert controller.active.terminal_saved and controller.active.terminal.status == "SUCCEEDED"
    final = controller.active.completed_text
    assert final and not controller.can_send and not window.apply_settings()
    controller.stop()
    controller.begin_close()
    assert not controller.active.worker.physically_finished
    fault[0] = False
    assert controller.retry()
    wait(qapp, lambda: controller.state == "closed")
    assert len(s3.backends) == 1 and s3.backends[0].streams[0].closed
    assert final.startswith("【OpenAI HTTP形式の模擬返答】")
    reopened = s3(target=Sandbox.prepare(controller.storage.target.root))
    assert reopened.snapshot.turns[0].assistant == final
    assert len(s3.backends) == 1
    close(qapp, reopened)
    gc.collect()
    assert not unraisable
    window.deleteLater()


def test_unsaved_final_blocks_settings_retry_saves_without_new_http(qapp, s3):
    fault = [True]
    s3.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and isinstance(command, TerminalWrite) and stage == "before_commit":
            raise OSError("synthetic terminal save failure")
    controller = s3(hook=hook)
    window = HttpConversationWindow(controller)
    assert controller.send("未保存の合成入力")
    wait(qapp, lambda: controller.state == "unsaved")
    assert controller.unsaved_text
    assert not window.apply_settings_button.isEnabled() and not window.apply_settings()
    retained = controller.unsaved_text
    fault[0] = False
    assert controller.retry()
    wait(qapp, lambda: controller.can_send)
    assert len(s3.backends) == 1
    assert controller.snapshot.turns[0].assistant == retained
    assert window.apply_settings_button.isEnabled()
    close(qapp, controller)
    window.deleteLater()


def test_http_auth_failure_is_safe_and_does_not_save_body(qapp, s3):
    class ErrorBackend(SyntheticBackend):
        def __init__(self):
            super().__init__(delay=0)
            body = b"synthetic-private-provider-body"
            self.wire = (b"HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: " +
                         str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
    controller = s3(backend_factory=ErrorBackend)
    assert controller.send("失敗させる合成入力")
    wait(qapp, lambda: controller.can_send)
    assert controller.snapshot.turns[0].status == "FAILED"
    assert controller.snapshot.turns[0].assistant is None
    assert "認証" in controller.message
    assert "synthetic-private" not in controller.message
    assert not controller.partial
    close(qapp, controller)


def test_http_saved_roundtrip_reopens_without_automatic_resend(qapp, s3):
    controller = s3()
    target = controller.storage.target
    assert controller.send("再起動用の合成入力")
    wait(qapp, lambda: controller.can_send)
    final = controller.snapshot.turns[0].assistant
    close(qapp, controller)
    previous = len(s3.backends)
    reopened = s3(target=Sandbox.prepare(target.root))
    assert reopened.snapshot.turns[0].assistant == final
    assert reopened.active is None and len(s3.backends) == previous
    assert b"synthetic-offline-token" not in target.database.read_bytes()
    close(qapp, reopened)
