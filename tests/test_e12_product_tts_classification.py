"""E12: activation-owned generation never becomes legacy generation."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.models.character_activation import CharacterActivationPlan
from app.services.assistant_speech_pipeline import AssistantSpeechPipeline
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.tts_service import ActivationOwnedTtsRequestContext, TtsFailure
from test_assistant_speech_pipeline import FakePlaybackQueue, committed_voice, voice_plan
from test_tts_service import reference_audio, service_factory


def test_e12_01_sessionless_activation_owned_generation_rejected_before_worker(
    service_factory, reference_audio: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    starts: list[str] = []
    commits: list[str] = []
    sends: list[str] = []
    failures: list[TtsFailure] = []
    monkeypatch.setattr(service, "_start_process", lambda: starts.append("worker"))
    monkeypatch.setattr(
        service, "_try_commit_request_start",
        lambda _request, boundary: commits.append(boundary) or True,
    )
    monkeypatch.setattr(service, "_send_active_request", lambda: sends.append("wire"))
    service.generation_failed.connect(failures.append)
    coordinator = CharacterActivationCoordinator()
    attempt = committed_voice(coordinator, "e12-sessionless")
    request_id = "e12-sessionless"
    context = ActivationOwnedTtsRequestContext.capture_speech(
        attempt, operation_id=request_id, character_session_id=None,
    )

    service.generate(
        "malformed Product generation", reference_audio,
        request_id=request_id, activation_context=context,
    )
    service._run_dispatch()

    assert starts == []
    assert len(failures) == 1
    assert failures[0].request_id == request_id
    assert service.queued_request_count == 0
    assert service.live_request_count == 0
    assert service.worker_generation == 0
    assert commits == []
    assert sends == []
    assert service.owned_wavs.get(request_id) is None


@pytest.mark.parametrize(
    ("case", "session", "worker", "runtime"),
    [
        ("e12-02", "exact", None, "exact"),
        ("e12-03", "exact", "exact", None),
        ("e12-04", None, None, None),
        ("e12-05", "wrong", "exact", "exact"),
        ("e12-06", "exact", 999, "exact"),
        ("e12-07", "exact", "exact", "wrong"),
    ],
)
def test_e12_02_through_07_malformed_product_never_enters_legacy(
    service_factory, reference_audio: Path, monkeypatch: pytest.MonkeyPatch,
    case: str, session: object, worker: object, runtime: object,
) -> None:
    service = service_factory()
    coordinator = CharacterActivationCoordinator()
    attempt = committed_voice(coordinator, case)
    ready = coordinator.speech_start_gate.readiness
    assert ready is not None
    exact_session = ready.character_session_id
    exact_worker = ready.worker_generation
    exact_runtime = ready.runtime_generation
    session_id = exact_session if session == "exact" else session
    worker_generation = exact_worker if worker == "exact" else worker
    runtime_generation = exact_runtime if runtime == "exact" else runtime
    monkeypatch.setattr(
        service, "_explicit_session_is_current",
        lambda **fields: fields == {
            "character_session_id": exact_session,
            "worker_generation": exact_worker,
            "runtime_generation": exact_runtime,
        },
    )
    starts: list[str] = []
    legacy: list[str] = []
    failures: list[TtsFailure] = []
    original_register = service._register_request
    monkeypatch.setattr(service, "_start_process", lambda: starts.append("worker"))

    def register(request) -> None:
        original_register(request)
        if request.legacy_start_authority is not None:
            legacy.append(request.request_id)

    monkeypatch.setattr(service, "_register_request", register)
    service.generation_failed.connect(failures.append)
    request_id = f"{case}-malformed"
    context = ActivationOwnedTtsRequestContext.capture_speech(
        attempt, operation_id=request_id, character_session_id=session_id,
    )
    service.generate(
        "malformed Product", reference_audio, request_id=request_id,
        character_session_id=session_id, worker_generation=worker_generation,
        runtime_generation=runtime_generation, activation_context=context,
    )
    service._run_dispatch()

    assert len(failures) == 1
    assert failures[0].request_id == request_id
    assert not legacy and not starts
    assert service.worker_generation == 0
    assert service.live_request_count == service.queued_request_count == 0
    assert service.owned_wavs.get(request_id) is None


def test_e12_08_10_11_12_valid_product_and_explicit_legacy_are_isolated(
    service_factory, reference_audio: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    coordinator = CharacterActivationCoordinator()
    attempt = committed_voice(coordinator, "e12-isolation")
    ready = coordinator.speech_start_gate.readiness
    assert ready is not None
    exact = {
        "character_session_id": ready.character_session_id,
        "worker_generation": ready.worker_generation,
        "runtime_generation": ready.runtime_generation,
    }
    monkeypatch.setattr(
        service, "_explicit_session_is_current",
        lambda **fields: fields["character_session_id"] is None or fields == exact,
    )
    product_id = "e12-valid-product"
    product_context = ActivationOwnedTtsRequestContext.capture_speech(
        attempt, operation_id=product_id,
        character_session_id=ready.character_session_id,
    )
    service.generate(
        "valid Product", reference_audio, request_id=product_id,
        activation_context=product_context, **exact,
    )
    product = next(item for item in service._queue if item.request_id == product_id)
    assert product.activation_context is product_context
    assert product.legacy_start_authority is None

    legacy_id = "e12-explicit-legacy"
    service.generate("explicit legacy", reference_audio, request_id=legacy_id)
    legacy = next(item for item in service._queue if item.request_id == legacy_id)
    assert legacy.activation_context is None
    assert legacy.legacy_start_authority is not None
    assert legacy.character_session_id is None
    assert legacy.required_worker_generation is None
    assert legacy.runtime_generation is None
    assert service.cancel_pending((product_id, legacy_id)).removed_pending_ids == (
        product_id, legacy_id,
    )
    assert service.live_request_count == service.queued_request_count == 0


def test_e12_13_14_15_16_17_18_stale_text_unbound_shutdown_and_cleanup(
    service_factory, reference_audio: Path,
) -> None:
    service = service_factory()
    coordinator = CharacterActivationCoordinator()
    old = committed_voice(coordinator, "e12-same")
    old_ready = coordinator.speech_start_gate.readiness
    assert old_ready is not None
    fresh = coordinator.reactivate(voice_plan("e12-same")).attempt
    assert fresh is not None
    assert fresh.activation_id != old.activation_id
    fresh_context = ActivationOwnedTtsRequestContext.capture_speech(
        old, operation_id="e12-stale", character_session_id=old_ready.character_session_id,
    )
    failures: list[TtsFailure] = []
    service.generation_failed.connect(failures.append)
    service.generate(
        "stale", reference_audio, request_id="e12-stale",
        character_session_id=old_ready.character_session_id,
        worker_generation=old_ready.worker_generation,
        runtime_generation=old_ready.runtime_generation,
        activation_context=fresh_context,
    )
    assert failures[-1].request_id == "e12-stale"

    text = coordinator.reactivate(
        CharacterActivationPlan("e12-text", "Text", "text only", None, None)
    ).attempt
    assert text is not None
    assert coordinator.commit(text).outcome.value == "committed"
    text_context = ActivationOwnedTtsRequestContext.capture_speech(
        text, operation_id="e12-text",
    )
    service.generate("text only", reference_audio, request_id="e12-text",
                     activation_context=text_context)
    assert failures[-1].request_id == "e12-text"

    pipeline = AssistantSpeechPipeline(
        service, FakePlaybackQueue(), activation_authorized=coordinator.can_start_work,
    )
    assert not pipeline.begin_interaction(
        "e12-unbound", chat_request=None, reference_audio=reference_audio,
    )
    assert pipeline.live_interaction_count == 0
    assert not pipeline._begin_legacy_interaction(
        "e12-legacy-on-product", reference_audio=reference_audio,
    )

    gate_revision = coordinator.speech_start_gate.revision
    valid_coordinator = CharacterActivationCoordinator()
    valid = committed_voice(valid_coordinator, "e12-valid-close")
    valid_ready = valid_coordinator.speech_start_gate.readiness
    assert valid_ready is not None
    service.close_admission()
    service.generate(
        "valid but closed", reference_audio, request_id="e12-valid-post-close",
        activation_context=ActivationOwnedTtsRequestContext.capture_speech(
            valid, operation_id="e12-valid-post-close",
            character_session_id=valid_ready.character_session_id,
        ),
        character_session_id=valid_ready.character_session_id,
        worker_generation=valid_ready.worker_generation,
        runtime_generation=valid_ready.runtime_generation,
    )
    assert failures[-1].request_id == "e12-valid-post-close"
    close_context = ActivationOwnedTtsRequestContext.capture_speech(
        text, operation_id="e12-post-close",
    )
    service.generate("closed", reference_audio, request_id="e12-post-close",
                     activation_context=close_context)
    assert failures[-1].request_id == "e12-post-close"
    assert coordinator.speech_start_gate.revision == gate_revision
    assert service.worker_generation == 0
    assert service.live_request_count == service.queued_request_count == 0
    assert service._output_obligations == {}
    assert all(service.owned_wavs.get(name) is None for name in (
        "e12-stale", "e12-text", "e12-valid-post-close", "e12-post-close",
    ))


def test_e12_1200_controlled_request_classification_lifecycles(
    service_factory, reference_audio: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    coordinator = CharacterActivationCoordinator()
    product = committed_voice(coordinator, "e12-stress")
    ready = coordinator.speech_start_gate.readiness
    assert ready is not None
    exact = {
        "character_session_id": ready.character_session_id,
        "worker_generation": ready.worker_generation,
        "runtime_generation": ready.runtime_generation,
    }
    monkeypatch.setattr(
        service, "_explicit_session_is_current",
        lambda **fields: fields["character_session_id"] is None or fields == exact,
    )
    stale_coordinator = CharacterActivationCoordinator()
    stale = committed_voice(stale_coordinator, "e12-stale")
    stale_ready = stale_coordinator.speech_start_gate.readiness
    assert stale_ready is not None
    assert stale_coordinator.reactivate(voice_plan("e12-stale")).attempt is not None
    text_coordinator = CharacterActivationCoordinator()
    text_attempt = text_coordinator.reactivate(
        CharacterActivationPlan("e12-text", "Text", "text", None, None)
    ).attempt
    assert text_attempt is not None
    assert text_coordinator.commit(text_attempt).outcome.value == "committed"
    close_coordinator = CharacterActivationCoordinator()
    closed = committed_voice(close_coordinator, "e12-closed")
    assert close_coordinator.begin_shutdown()
    pipeline = AssistantSpeechPipeline(
        service, FakePlaybackQueue(), activation_authorized=coordinator.can_start_work,
    )

    counters = {
        "product_attempts": 0, "product_accepts": 0,
        "product_early_rejects": 0, "legacy_accepts": 0,
        "legacy_authorities": 0, "product_legacy_fallbacks": 0,
        "worker_allocations": 0, "worker_calls": 0,
        "process_start_commits": 0, "wire_sends": 0,
        "playback": 0, "cleanup": 0, "unbound_rejects": 0,
    }
    failures: list[TtsFailure] = []
    accepted: list[object] = []
    service.generation_failed.connect(failures.append)
    service.generation_request_accepted.connect(accepted.append)
    original_register = service._register_request

    def register(request) -> None:
        original_register(request)
        if request.legacy_start_authority is not None:
            counters["legacy_authorities"] += 1
            if request.activation_context is not None:
                counters["product_legacy_fallbacks"] += 1

    monkeypatch.setattr(service, "_register_request", register)
    original_start = service._start_process
    original_commit = service._try_commit_request_start
    original_send = service._send_active_request

    def start_process() -> None:
        counters["worker_allocations"] += 1
        original_start()

    def commit_start(request, boundary: str) -> bool:
        if boundary == "process-start":
            counters["process_start_commits"] += 1
        return original_commit(request, boundary)

    def send_active() -> None:
        counters["worker_calls"] += 1
        counters["wire_sends"] += 1
        original_send()

    monkeypatch.setattr(service, "_start_process", start_process)
    monkeypatch.setattr(service, "_try_commit_request_start", commit_start)
    monkeypatch.setattr(service, "_send_active_request", send_active)

    for index in range(1300):
        mode = index % 13
        request_id = f"e12-stress-{index}"
        if mode == 10:
            assert not pipeline.begin_interaction(
                request_id, chat_request=None, reference_audio=reference_audio,
            )
            counters["unbound_rejects"] += 1
            continue
        if mode == 7:
            before = len(accepted)
            service.generate("explicit legacy", reference_audio, request_id=request_id)
            assert len(accepted) == before + 1
            counters["legacy_accepts"] += 1
            assert service.cancel_pending((request_id,)).removed_pending_ids == (request_id,)
            counters["cleanup"] += 1
            continue

        counters["product_attempts"] += 1
        owner = stale if mode == 8 else (
            text_attempt if mode == 9 else closed if mode == 11 else product
        )
        fields = dict(exact)
        if mode == 1:
            fields["character_session_id"] = None
        elif mode == 2:
            fields["worker_generation"] = None
        elif mode == 3:
            fields["runtime_generation"] = None
        elif mode == 4:
            fields["character_session_id"] = "wrong-session"
        elif mode == 5:
            fields["worker_generation"] = 999
        elif mode == 6:
            fields["runtime_generation"] = "wrong-runtime"
        elif mode == 8:
            fields.update(
                character_session_id=stale_ready.character_session_id,
                worker_generation=stale_ready.worker_generation,
                runtime_generation=stale_ready.runtime_generation,
            )
        elif mode == 9:
            fields = {"character_session_id": None,
                      "worker_generation": None, "runtime_generation": None}
        context = ActivationOwnedTtsRequestContext.capture_speech(
            owner, operation_id=request_id,
            character_session_id=fields["character_session_id"],
        )
        before_accepted, before_failed = len(accepted), len(failures)
        service.generate(
            "Product classification", reference_audio, request_id=request_id,
            activation_context=context, **fields,
        )
        if mode in {0, 12}:
            assert len(accepted) == before_accepted + 1
            assert len(failures) == before_failed
            counters["product_accepts"] += 1
            assert service.cancel_pending((request_id,)).removed_pending_ids == (request_id,)
            counters["cleanup"] += 1
        else:
            assert len(accepted) == before_accepted
            assert len(failures) == before_failed + 1
            counters["product_early_rejects"] += 1
            service._run_dispatch()
            assert service.owned_wavs.get(request_id) is None

    assert counters == {
        "product_attempts": 1100, "product_accepts": 200,
        "product_early_rejects": 900, "legacy_accepts": 100,
        "legacy_authorities": 100, "product_legacy_fallbacks": 0,
        "worker_allocations": 0, "worker_calls": 0,
        "process_start_commits": 0, "wire_sends": 0,
        "playback": 0, "cleanup": 300, "unbound_rejects": 100,
    }
    assert service.worker_generation == 0
    assert service.live_request_count == service.queued_request_count == 0
    assert service._output_obligations == {}
    assert pipeline.live_interaction_count == 0
