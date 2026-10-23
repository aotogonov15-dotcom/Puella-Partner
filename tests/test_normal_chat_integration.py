"""通常Chatとsealed transportの製品結合。合成値のみ、実credential/APIなし。"""

from types import SimpleNamespace
from dataclasses import replace
from unittest.mock import Mock

import pytest

from app.services.openai_chat_service import OpenAIChatService, OpenAIChatServiceError
from app.smoke.live_execution import PreparedLiveExecutionTransport, ProductExecutionObserver
from app.smoke.budget import RequestBudget
from app.smoke.responses_transport import ResponsesTransportError, ResponsesWirePlan, TrialTransportBinding
from test_bounded_live_admission import contract
from test_product_composition import CID, product, rows, select, send, wait_for


def sealed_service():
    bound = TrialTransportBinding("a" * 32, "synthetic-only", "f" * 32, "test", CID.value,
                                  ResponsesWirePlan(4096, 60))
    source = Mock(side_effect=AssertionError("credential access"))
    budget = RequestBudget(None)  # No file/authority access before the closed source seal.
    budget.inspect_trial = lambda: []
    return PreparedLiveExecutionTransport(contract(bound), None, budget, source, None)


@pytest.mark.parametrize("entry", ["content", "generate", "stream", "acquire", "construct"])
def test_default_real_service_refuses_without_environment_or_sdk_lookup(monkeypatch, entry):
    import os
    import openai
    sdk = Mock(side_effect=AssertionError("SDK construction"))
    monkeypatch.setattr(openai, "OpenAI", sdk)
    getenv = os.environ.get
    def get(name, *args):
        if name in {"OPENAI_API_KEY", "OPENAI_PROJECT_ID", "OPENAI_BASE_URL"}:
            raise AssertionError("credential/environment lookup")
        return getenv(name, *args)
    monkeypatch.setattr(os.environ, "get", get)
    service = OpenAIChatService(api_key="dummy-argument-is-not-permission")
    call = dict(content=lambda: service.admit_content("synthetic", "synthetic"),
                generate=lambda: service.generate_reply("synthetic"),
                stream=lambda: service.stream_reply_with_metrics("synthetic"),
                acquire=service._acquire_client, construct=service._create_client)[entry]
    with pytest.raises(OpenAIChatServiceError, match="Real API Not Authorized"):
        call()
    sdk.assert_not_called()


def test_normal_gui_real_rejection_retains_draft_and_creates_no_turn(product):
    env = product(provider=OpenAIChatService())
    select(env)
    intent = send(env, "synthetic unauthorized draft")
    assert intent.receipt.disposition.value == "rejected"
    assert intent.receipt.reason.value == "not_ready" and intent.receipt.accepted is None
    assert env.window.message_input.text() == "synthetic unauthorized draft"
    assert rows(env) == [] and not env.p.core.observe().unresolved_logical_tickets


def test_sealed_transport_is_bound_by_normal_product_and_still_cannot_send(product):
    service = sealed_service()
    env = product(provider=service)
    assert type(service._observe) is ProductExecutionObserver
    assert service._observe.adapter is env.p.adapter
    service.bind_product_execution(env.p.adapter)  # Same graph is idempotent.
    with pytest.raises(ResponsesTransportError):
        service.bind_product_execution(SimpleNamespace(service=service))
    from copy import copy
    with pytest.raises(ResponsesTransportError):
        service.bind_product_execution(copy(env.p.adapter))
    bound = replace(service.transport_binding, store_id=env.store.store_id)
    service._transport_binding = bound
    service._admission_contract = contract(bound, env.window.chat_activation.plan.instructions)
    select(env)
    intent = send(env, "synthetic sealed request")
    wait_for(lambda: intent.receipt.accepted.execution is not None and intent.receipt.accepted.execution.retired)
    assert rows(env)[0][1] != "SUCCEEDED" and rows(env)[0][3] is None
    assert service.observe_client_cleanup()[0] == 0
    assert service._budget_blocked  # The valid request reached the closed real source entry.
    assert service._observe.adapter is env.p.adapter
    assert service._credential_source.mock_calls == []


def test_fixed_fake_uses_responses_completion_and_product_history(product):
    service = OpenAIChatService.offline_fake()
    service._client._record_requests = True  # Test-only wire observation.
    env = product(provider=service)
    select(env)
    for number in range(2):
        intent = send(env, f"synthetic input {number}")
        wait_for(lambda: intent.receipt.accepted.execution is not None and intent.receipt.accepted.execution.retired)
    assert [row[1] for row in rows(env)] == ["SUCCEEDED", "SUCCEEDED"]
    wire = service._client.calls[-1]
    assert wire["instructions"] == env.window.chat_activation.plan.instructions
    assert [message["role"] for message in wire["input"]] == ["user", "assistant", "user"]
    assert wire["store"] is False and wire["truncation"] == "disabled"


@pytest.mark.parametrize("status,text,expected", [
    ("completed", "synthetic completed final", "SUCCEEDED"),
    ("incomplete", "synthetic unfinished", "FAILED"),
    ("failed", "synthetic failed", "FAILED"),
    (None, "synthetic unverified", "FAILED"),
    ("completed", "", "FAILED"),
])
def test_normal_responses_gui_saves_only_completed_nonempty_final(product, status, text, expected):
    from app.services.offline_responses import FakeStream
    service = OpenAIChatService.offline_fake()
    def stream(**_kwargs):
        result = FakeStream()
        result.get_final_response = lambda: SimpleNamespace(status=status, output_text=text,
                                                           error=None, incomplete_details=None)
        return result
    service._client.stream = stream
    env = product(provider=service)
    select(env)
    intent = send(env, "synthetic completion probe")
    wait_for(lambda: intent.receipt.accepted.execution is not None and intent.receipt.accepted.execution.retired)
    assert rows(env) == [(CID.value, expected, "synthetic completion probe", text if expected == "SUCCEEDED" else None)]
    assert service._client.calls == []  # Normal Fake does not retain a second request-body history.


def test_provider_binding_failure_returns_all_existing_product_resources(product, qapp):
    from shiboken6 import isValid
    service = OpenAIChatService.offline_fake()
    captured = []
    def fail(adapter):
        window = next(window for window in qapp.topLevelWidgets()
                      if getattr(window, "persistence_product", None) is not None
                      and window.persistence_product.adapter is adapter)
        captured.append((window, window.product_composition, adapter.owner._store))
        raise RuntimeError("synthetic provider binding failure")
    service.bind_product_execution = fail
    with pytest.raises(RuntimeError, match="synthetic provider binding failure"):
        product(provider=service)
    window, root, store = captured[0]
    assert root.qt_disposed and store.observe().physically_closed
    assert not isValid(window) and not isValid(root)
    assert service.observe_client_cleanup()[0] == 0


def test_persistent_startup_binding_failure_returns_unstarted_store_and_runtime(qapp, tmp_path):
    from PySide6.QtCore import QObject
    from shiboken6 import isValid
    from app.main import compose_persistent_application
    from app.services.conversation_store import ConversationStore
    from app.services.tts_service import TtsService
    from app.services.audio_player import AudioPlayer
    from test_main import make_profile
    store = ConversationStore(app_root=tmp_path / "PuellaPartner")
    tts = TtsService(output_dir=tmp_path / "wav", parent=qapp)
    player = AudioPlayer(audio_output=QObject(), parent=qapp)
    service = OpenAIChatService.offline_fake()
    captured = []
    def fail(adapter):
        captured.append(next(window.product_composition for window in qapp.topLevelWidgets()
            if getattr(window, "persistence_product", None) is not None
            and window.persistence_product.adapter is adapter))
        raise RuntimeError("synthetic startup binding failure")
    service.bind_product_execution = fail
    with pytest.raises(RuntimeError, match="synthetic startup binding failure"):
        compose_persistent_application(qapp, make_profile(voice_enabled=False), persistence_store=store,
            settings_path=tmp_path / "settings.ini", character_catalogue=((make_profile(voice_enabled=False),), ()),
            chat_service=service, tts_service=tts, audio_player=player)
    assert captured[0].qt_disposed and store.observe().physically_closed
    assert all(not isValid(native) for native in (captured[0], captured[0].window, tts, player))


def test_sealed_service_requires_persistence_before_runtime_construction(qapp, monkeypatch):
    from app import main
    from test_main import make_profile
    runtime = Mock(side_effect=AssertionError("runtime constructed before rejection"))
    monkeypatch.setattr(main, "TtsService", runtime)
    with pytest.raises(ValueError, match="requires explicit persistent"):
        main.compose_application(qapp, make_profile(voice_enabled=False), chat_service=sealed_service())
    runtime.assert_not_called()


def test_arbitrary_client_cannot_enter_normal_gui_before_runtime_construction(qapp, monkeypatch):
    from app import main
    from app.main_window import MainWindow
    from test_main import make_profile
    client = Mock(side_effect=AssertionError("unapproved client use"))
    runtime = Mock(side_effect=AssertionError("runtime constructed before rejection"))
    monkeypatch.setattr(main, "TtsService", runtime)
    service = OpenAIChatService(client=client)
    for create in (lambda: main.compose_application(qapp, make_profile(voice_enabled=False), chat_service=service),
                   lambda: MainWindow(chat_service=service)):
        with pytest.raises(OpenAIChatServiceError, match="Real API Not Authorized"):
            create()
    assert client.mock_calls == [] and runtime.mock_calls == []


def test_legacy_gui_unauthorized_send_preserves_editor_without_worker(qapp):
    from PySide6.QtCore import QCoreApplication, QEvent
    from test_main import make_profile
    from test_main_window import make_activated_window, SyncThreadPool
    window = make_activated_window(character_profile=make_profile(voice_enabled=False),
        chat_service=OpenAIChatService(), thread_pool=SyncThreadPool())
    coordinator = window.activation_coordinator
    try:
        window.message_input.setText("synthetic legacy unauthorized draft")
        window.send_button.click()
        assert window.message_input.text() == "synthetic legacy unauthorized draft"
        assert window.chat_panel._messages == [] and window.chat_quiescent
        assert "Real API Not Authorized" in window.statusBar().currentMessage()
        assert window.persistence_product is None
    finally:
        window.begin_shutdown()
        for native in (window, coordinator):
            native.deleteLater()
            QCoreApplication.sendPostedEvents(native, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("persistent", [False, True])
def test_main_explicit_fake_selection_uses_existing_factory(monkeypatch, tmp_path, persistent):
    from app import main
    from app.services import character_profiles
    from test_main import make_profile
    profile = make_profile(voice_enabled=False)
    seen = []
    monkeypatch.setattr(main.sys, "argv", ["puella", "--chat-provider", "fake"] + (["--persistent"] if persistent else []))
    monkeypatch.setattr(main, "QApplication", lambda _args: SimpleNamespace(exec=lambda: 0))
    monkeypatch.setattr(main, "load_character_profile", lambda: profile)
    monkeypatch.setattr(main, "_character_catalogue", lambda _profile: ((profile,), ()))
    monkeypatch.setattr(character_profiles, "user_character_root", lambda: tmp_path)
    monkeypatch.setattr(character_profiles, "CharacterProfiles", lambda *a, **k: object())
    def factory(kind, app, selected, **owners):
        seen.append((kind, selected, owners["chat_service"]))
        return SimpleNamespace(show=lambda: None), None, None, None
    monkeypatch.setattr(main, "compose_startup_application", lambda *a, **k: factory("default", *a, **k))
    monkeypatch.setattr(main, "compose_persistent_application", lambda *a, **k: factory("persistent", *a, **k))
    assert main.main() == 0
    assert seen[0][:2] == ("persistent" if persistent else "default", profile)
    assert seen[0][2].provider_label == "Fake / Offline"
