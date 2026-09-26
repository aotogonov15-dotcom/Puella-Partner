"""E3: product Speech cannot infer Chat ownership from voice or admission."""

from pathlib import Path

from PySide6.QtWidgets import QApplication

from app.models.character_activation import CharacterActivationPlan
from app.services.activation_owned_chat import (
    ActivationOwnedChatRequest,
    ActivationOwnedChatRequestRegistry,
)
from app.services.assistant_speech_pipeline import (
    AssistantSpeechPipeline,
    SpeechInteractionStatus,
)
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.tts_service import ActivationOwnedTtsRequestContext
from test_assistant_speech_pipeline import (
    FakePlaybackQueue,
    FakeTtsService,
    SENTENCES,
    committed_voice,
    request_ids,
)


class ContextTts(FakeTtsService):
    def __init__(self) -> None:
        super().__init__()
        self.contexts: list[ActivationOwnedTtsRequestContext | None] = []

    def generate(
        self,
        text: str,
        reference_audio: Path,
        settings: object,
        *,
        request_id: str,
        activation_context: ActivationOwnedTtsRequestContext | None = None,
        character_session_id: str | None = None,
        worker_generation: int | None = None,
        runtime_generation: str | None = None,
    ) -> str:
        self.contexts.append(activation_context)
        return super().generate(
            text, reference_audio, settings, request_id=request_id,
        )


def _product_without_owner(pipeline: AssistantSpeechPipeline, request_id: str) -> bool:
    try:
        return pipeline.begin_interaction(
            request_id, reference_audio=Path("voice.wav"),
        )
    except TypeError:
        return False


def _owned_voice(
    request_id: str,
) -> tuple[CharacterActivationCoordinator, ActivationOwnedChatRequestRegistry, ActivationOwnedChatRequest]:
    coordinator = CharacterActivationCoordinator()
    activation = committed_voice(coordinator, "a")
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    request = registry.accept(activation, request_id=request_id)
    assert request is not None and registry.is_authoritative(request)
    return coordinator, registry, request


def _pipeline(
    coordinator: CharacterActivationCoordinator | None = None,
) -> tuple[AssistantSpeechPipeline, FakeTtsService, FakePlaybackQueue]:
    tts = FakeTtsService()
    queue = FakePlaybackQueue()
    pipeline = AssistantSpeechPipeline(
        tts, queue,  # type: ignore[arg-type]
        activation_authorized=(
            coordinator.can_start_work if coordinator is not None else None
        ),
    )
    return pipeline, tts, queue


def _assert_no_speech(
    pipeline: AssistantSpeechPipeline, tts: FakeTtsService, request_id: str,
) -> None:
    pipeline.feed_delta(request_id, SENTENCES[0])
    pipeline.finish_interaction(request_id, SENTENCES[0])
    assert pipeline.interaction_status(request_id) is None
    assert tts.requests == []
    assert pipeline.live_request_index_count == 0
    assert pipeline._physical_tts_requests == set()


def test_e3_02_text_only_omission_rejected_before_voice_gate(qapp: QApplication) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    text = coordinator.reactivate(
        CharacterActivationPlan("a", "A", "text", None, None)
    ).attempt
    assert text is not None
    assert coordinator.commit(text).outcome.value == "committed"
    assert coordinator.can_start_work(text)
    assert not text.voice_authority.is_open
    pipeline, tts, _ = _pipeline(coordinator)
    assert not _product_without_owner(pipeline, "text-omitted")
    _assert_no_speech(pipeline, tts, "text-omitted")


def test_e3_03_voice_ready_does_not_replace_chat_owner(qapp: QApplication) -> None:
    del qapp
    coordinator, _registry, request = _owned_voice("voice-owned")
    assert coordinator.can_start_speech(request.activation)
    pipeline, tts, _ = _pipeline(coordinator)
    assert not _product_without_owner(pipeline, "voice-omitted")
    assert not pipeline.begin_interaction(
        "explicit-none", chat_request=None, reference_audio=Path("voice.wav"),
    )
    _assert_no_speech(pipeline, tts, "voice-omitted")


def test_e3_04_valid_exact_product_speech_submits_tts(qapp: QApplication) -> None:
    del qapp
    coordinator, registry, request = _owned_voice("valid")
    tts = ContextTts()
    pipeline = AssistantSpeechPipeline(
        tts, FakePlaybackQueue(),  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    assert registry.is_authoritative(request)
    assert pipeline.begin_interaction(
        "valid", chat_request=request, reference_audio=Path("voice.wav"),
    )
    pipeline.feed_delta("valid", SENTENCES[0])
    pipeline.finish_interaction("valid", SENTENCES[0])
    assert len(tts.requests) == 1
    assert len(tts.contexts) == 1
    context = tts.contexts[0]
    assert context is not None
    assert context.activation_id == request.activation_id
    assert context.admission is request.admission
    assert context.voice_authority is request.activation.voice_authority
    assert pipeline.interaction_status("valid") is SpeechInteractionStatus.ACTIVE


def test_e3_05_wrong_activation_chat_request_rejected(qapp: QApplication) -> None:
    del qapp
    coordinator, registry, old = _owned_voice("from-a")
    current = committed_voice(coordinator, "b")
    assert current is not old.activation
    assert not registry.is_authoritative(old)
    pipeline, tts, _ = _pipeline(coordinator)
    assert not pipeline.begin_interaction(
        old.request_id, chat_request=old, reference_audio=Path("voice.wav"),
    )
    _assert_no_speech(pipeline, tts, old.request_id)


def test_e3_06_same_character_stale_chat_request_rejected(qapp: QApplication) -> None:
    del qapp
    coordinator, _registry, old = _owned_voice("b1")
    current = committed_voice(coordinator, "a")
    assert current.activation_id != old.activation_id
    assert current.plan.character_id == old.character_id
    pipeline, tts, _ = _pipeline(coordinator)
    assert not pipeline.begin_interaction(
        "b1", chat_request=old, reference_audio=Path("voice.wav"),
    )
    _assert_no_speech(pipeline, tts, "b1")


def test_e3_07_stale_chat_terminal_cannot_start_speech(qapp: QApplication) -> None:
    del qapp
    coordinator, registry, old = _owned_voice("old-terminal")
    committed_voice(coordinator, "b")
    assert registry.release(old)
    pipeline, tts, _ = _pipeline(coordinator)
    assert not pipeline.begin_interaction(
        old.request_id, chat_request=old, reference_audio=Path("voice.wav"),
    )
    _assert_no_speech(pipeline, tts, old.request_id)


def test_e3_08_text_only_valid_chat_passes_chat_gate_but_not_voice(
    qapp: QApplication,
) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    text = coordinator.reactivate(
        CharacterActivationPlan("a", "A", "text", None, None)
    ).attempt
    assert text is not None
    assert coordinator.commit(text).outcome.value == "committed"
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    request = registry.accept(text, request_id="text-valid")
    assert request is not None and registry.is_authoritative(request)
    assert coordinator.can_start_work(text)
    pipeline, tts, _ = _pipeline(coordinator)
    assert not pipeline.begin_interaction(
        request.request_id, chat_request=request, reference_audio=Path("voice.wav"),
    )
    _assert_no_speech(pipeline, tts, request.request_id)


def test_e3_09_permissive_callback_cannot_authorize_unbound_product_speech(
    qapp: QApplication,
) -> None:
    del qapp
    tts = FakeTtsService()
    pipeline = AssistantSpeechPipeline(
        tts, FakePlaybackQueue(),  # type: ignore[arg-type]
        activation_authorized=lambda _activation: True,
    )
    assert not _product_without_owner(pipeline, "unbound-direct")
    assert not pipeline.begin_interaction(
        "explicit-none", chat_request=None, reference_audio=Path("voice.wav"),
    )
    _assert_no_speech(pipeline, tts, "unbound-direct")


def test_e3_10_shutdown_still_closes_general_admission(qapp: QApplication) -> None:
    del qapp
    coordinator, _registry, request = _owned_voice("shutdown")
    pipeline, tts, _ = _pipeline(coordinator)
    assert coordinator.begin_shutdown()
    pipeline.shutdown()
    assert not pipeline.begin_interaction(
        request.request_id, chat_request=request, reference_audio=Path("voice.wav"),
    )
    _assert_no_speech(pipeline, tts, request.request_id)


def test_e3_11_cleanup_after_exact_ownership_loss(qapp: QApplication) -> None:
    del qapp
    coordinator, registry, request = _owned_voice("cleanup")
    pipeline, tts, queue = _pipeline(coordinator)
    assert pipeline.begin_interaction(
        request.request_id, chat_request=request, reference_audio=Path("voice.wav"),
    )
    pipeline.feed_delta(request.request_id, SENTENCES[0])
    pipeline.finish_interaction(request.request_id, SENTENCES[0])
    tts_request_id = request_ids(tts)[0]
    committed_voice(coordinator, "b")
    assert registry.release(request)
    assert pipeline.invalidate_activation(request.activation_id) == (request.request_id,)
    pipeline.cancel_interaction(request.request_id)
    result = tts.succeed(tts_request_id)
    assert queue.enqueued == []
    assert tts.discarded == [(tts_request_id, result.reservation_key)]
    assert pipeline.interaction_status(request.request_id) is SpeechInteractionStatus.CANCELLED


def test_e3_12_test_compatibility_requires_explicit_private_entry(
    qapp: QApplication,
) -> None:
    del qapp
    pipeline, tts, _ = _pipeline()
    assert not _product_without_owner(pipeline, "omitted")
    assert pipeline._begin_legacy_interaction(
        "explicit-test-compat", reference_audio=Path("voice.wav"),
    )
    pipeline.feed_delta("explicit-test-compat", SENTENCES[0])
    pipeline.finish_interaction("explicit-test-compat", SENTENCES[0])
    assert len(tts.requests) == 1
    assert pipeline._interactions["explicit-test-compat"].ownership is None
    coordinator, _registry, _request = _owned_voice("owned")
    product_pipeline, _tts, _queue = _pipeline(coordinator)
    assert not product_pipeline._begin_legacy_interaction(
        "product-no-compat", reference_audio=Path("voice.wav"),
    )


def test_e3_deterministic_1000_product_speech_ownership_lifecycles(
    qapp: QApplication,
) -> None:
    del qapp
    counts = {
        "product_attempts": 0,
        "rejected_missing_owner": 0,
        "speech_submissions": 0,
        "tts_requests": 0,
        "legacy_authority_creations": 0,
        "worker_allocations": 0,
        "process_start_commits": 0,
        "wire_sends": 0,
        "valid_start_authorizations": 0,
        "stale_start_authorizations": 0,
        "cleanup_results": 0,
    }
    for index in range(1_000):
        scenario = index % 10
        request_id = f"e3-stress-{index}"
        coordinator = CharacterActivationCoordinator()
        tts = ContextTts()
        queue = FakePlaybackQueue()
        pipeline = AssistantSpeechPipeline(
            tts, queue,  # type: ignore[arg-type]
            activation_authorized=(
                coordinator.can_start_work if scenario != 0 else None
            ),
        )
        request: ActivationOwnedChatRequest | None = None
        if scenario in {1, 7}:
            text = coordinator.reactivate(
                CharacterActivationPlan("a", "A", "text", None, None)
            ).attempt
            assert text is not None
            assert coordinator.commit(text).outcome.value == "committed"
            if scenario == 7:
                registry = ActivationOwnedChatRequestRegistry(coordinator)
                request = registry.accept(text, request_id=request_id)
                assert request is not None and registry.is_authoritative(request)
        elif scenario != 0:
            voice = committed_voice(coordinator, "a")
            registry = ActivationOwnedChatRequestRegistry(coordinator)
            request = registry.accept(voice, request_id=request_id)
            assert request is not None
            if scenario in {4, 5, 6}:
                committed_voice(coordinator, "a" if scenario == 5 else "b")
                if scenario == 6:
                    assert registry.release(request)
            elif scenario == 8:
                assert coordinator.begin_shutdown()
                pipeline.shutdown()

        counts["product_attempts"] += 1
        if scenario in {0, 1, 2}:
            started = _product_without_owner(pipeline, request_id)
            counts["rejected_missing_owner"] += 1
        else:
            assert request is not None
            started = pipeline.begin_interaction(
                request_id,
                chat_request=request,
                reference_audio=Path("voice.wav"),
            )
        assert started == (scenario in {3, 9})
        if not started:
            _assert_no_speech(pipeline, tts, request_id)
            continue

        counts["speech_submissions"] += 1
        pipeline.feed_delta(request_id, SENTENCES[0])
        pipeline.finish_interaction(request_id, SENTENCES[0])
        counts["tts_requests"] += len(tts.requests)
        counts["legacy_authority_creations"] += sum(
            context is None for context in tts.contexts
        )
        assert len(tts.contexts) == 1
        context = tts.contexts[0]
        assert context is not None and request is not None
        assert context.activation_id == request.activation_id
        if scenario == 3:
            for boundary in ("worker-allocation", "process-start", "wire-send"):
                assert context.try_commit(boundary)
                counts["valid_start_authorizations"] += 1
            result = tts.succeed(request_ids(tts)[0])
            assert queue.enqueued
            queue.start()
            queue.finish()
            assert tts.released == [result.output_path.resolve()]
            counts["cleanup_results"] += 1
        else:
            committed_voice(coordinator, "b")
            pipeline.invalidate_activation(request.activation_id)
            if context.try_commit("process-start"):
                counts["stale_start_authorizations"] += 1
            result = tts.succeed(request_ids(tts)[0])
            assert tts.discarded == [
                (request_ids(tts)[0], result.reservation_key)
            ]
            assert queue.enqueued == []
            counts["cleanup_results"] += 1

    assert counts == {
        "product_attempts": 1_000,
        "rejected_missing_owner": 300,
        "speech_submissions": 200,
        "tts_requests": 200,
        "legacy_authority_creations": 0,
        "worker_allocations": 0,
        "process_start_commits": 0,
        "wire_sends": 0,
        "valid_start_authorizations": 300,
        "stale_start_authorizations": 0,
        "cleanup_results": 200,
    }
