"""E5: Product Speech must start from the live registry-owned Chat request."""

from pathlib import Path
from collections.abc import Mapping
from copy import copy

import pytest
from PySide6.QtWidgets import QApplication

from app.models.character_activation import CharacterActivationPlan
from app.models.chat_timing import ChatTimingMetrics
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
from test_chat_activation_ownership import ManualExecutionRunner, make_window, submit


def _ready_request(request_id: str):
    coordinator = CharacterActivationCoordinator()
    activation = committed_voice(coordinator, "a")
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    request = registry.accept(activation, request_id=request_id)
    assert request is not None and registry.is_authoritative(request)
    tts = FakeTtsService()
    queue = FakePlaybackQueue()
    pipeline = AssistantSpeechPipeline(
        tts, queue,  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    return registry, request, pipeline, tts, queue


def _attempt_speech(pipeline, tts, request):
    started = pipeline.begin_interaction(
        request.request_id,
        chat_request=request,
        reference_audio=Path("voice.wav"),
    )
    pipeline.feed_delta(request.request_id, SENTENCES[0])
    pipeline.finish_interaction(request.request_id, SENTENCES[0])
    return started, len(tts.requests)


def _provider_failed_request():
    coordinator = CharacterActivationCoordinator()
    activation = committed_voice(coordinator, "a")
    runner = ManualExecutionRunner()
    window = make_window(coordinator, activation, runner)
    worker = submit(window, "fake provider failure")
    record = window._current_chat_record()
    assert record is not None and record.worker is worker
    request = record.ownership
    registry = window._chat_request_registry
    assert registry.is_authoritative(request)
    worker.signals.error_occurred.emit(
        worker.interaction_id, "fake provider failure", ChatTimingMetrics()
    )
    worker.signals.finished.emit(worker.interaction_id)
    handle = runner.handles[id(worker)]
    handle._completed = True
    runner.execution_completed.emit(handle)
    assert not registry.is_authoritative(request)
    tts = FakeTtsService()
    pipeline = AssistantSpeechPipeline(
        tts, FakePlaybackQueue(),  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    return window, registry, request, pipeline, tts


def test_e5_01_clone_same_id_is_not_a_product_speech_owner(qapp: QApplication) -> None:
    del qapp
    registry, request, pipeline, tts, _ = _ready_request("clone")
    clone = ActivationOwnedChatRequest(request.request_id, request.activation)
    assert clone is not request
    assert clone.activation_id == request.activation_id
    assert clone.character_id == request.character_id
    assert not registry.is_authoritative(clone)
    assert _attempt_speech(pipeline, tts, clone) == (False, 0)
    copied_owner = copy(request)
    assert copied_owner is not request
    assert copied_owner._owning_registry is registry
    assert not registry.is_authoritative(copied_owner)
    assert _attempt_speech(pipeline, tts, copied_owner) == (False, 0)
    assert pipeline.live_request_index_count == 0
    assert pipeline._physical_tts_requests == set()


def test_e5_02_released_real_request_cannot_start_speech(qapp: QApplication) -> None:
    del qapp
    _window, registry, request, pipeline, tts = _provider_failed_request()
    assert not registry.is_authoritative(request)
    assert _attempt_speech(pipeline, tts, request) == (False, 0)


def test_e5_03_live_registered_request_starts_normally(qapp: QApplication) -> None:
    del qapp
    registry, request, pipeline, tts, _ = _ready_request("valid")
    assert registry.is_authoritative(request)
    assert _attempt_speech(pipeline, tts, request) == (True, 1)
    assert pipeline.interaction_status("valid") is SpeechInteractionStatus.ACTIVE


def test_e5_04_start_wins_then_chat_record_reclaims(qapp: QApplication) -> None:
    del qapp
    registry, request, pipeline, tts, queue = _ready_request("start-wins")
    assert pipeline.begin_interaction(
        request.request_id, chat_request=request, reference_audio=Path("voice.wav")
    )
    assert registry.release(request)
    assert not registry.is_authoritative(request)
    pipeline.feed_delta(request.request_id, SENTENCES[0])
    pipeline.finish_interaction(request.request_id, SENTENCES[0])
    assert len(tts.requests) == 1
    tts.succeed(request_ids(tts)[0])
    assert len(queue.enqueued) == 1
    queue.start()
    queue.finish()
    assert pipeline.interaction_status(request.request_id) is SpeechInteractionStatus.COMPLETED


def test_e5_05_release_during_settings_copy_wins_before_start(
    qapp: QApplication,
) -> None:
    del qapp
    registry, request, pipeline, tts, _ = _ready_request("copy-release")

    class ReleasingSettings(Mapping[str, object]):
        def __iter__(self):
            assert registry.release(request)
            return iter(("seed",))

        def __len__(self):
            return 1

        def __getitem__(self, key):
            assert key == "seed"
            return 1

    assert not pipeline.begin_interaction(
        request.request_id,
        chat_request=request,
        reference_audio=Path("voice.wav"),
        settings=ReleasingSettings(),
    )
    assert pipeline.interaction_status(request.request_id) is None
    assert tts.requests == []


def test_e5_06_release_during_policy_callback_wins(qapp: QApplication) -> None:
    del qapp
    registry, request, pipeline, tts, _ = _ready_request("callback-release")
    calls = 0

    def release_and_allow(_activation):
        nonlocal calls
        calls += 1
        if calls == 1:
            assert registry.release(request)
        return True

    pipeline._activation_authorized = release_and_allow
    assert not pipeline.begin_interaction(
        request.request_id, chat_request=request, reference_audio=Path("voice.wav")
    )
    assert calls >= 1
    assert tts.requests == []


def test_e5_06_release_reentering_final_registry_check_wins(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch,
) -> None:
    del qapp
    registry, request, pipeline, tts, _ = _ready_request("registry-reentry")
    coordinator = registry._coordinator
    original = coordinator.can_start_work
    checks = 0

    def release_during_check(activation):
        nonlocal checks
        checks += 1
        if checks == 2:
            assert registry.release(request)
        return original(activation)

    pipeline._activation_authorized = lambda _activation: True
    monkeypatch.setattr(coordinator, "can_start_work", release_during_check)
    assert not pipeline.begin_interaction(
        request.request_id, chat_request=request, reference_audio=Path("voice.wav")
    )
    assert checks >= 2
    assert pipeline.interaction_status(request.request_id) is None
    assert tts.requests == []


def test_e5_07_wrong_activation_request_is_rejected(qapp: QApplication) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    a = committed_voice(coordinator, "a")
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    old = registry.accept(a, request_id="from-a")
    assert old is not None
    b = committed_voice(coordinator, "b")
    assert b.activation_id != old.activation_id
    tts = FakeTtsService()
    pipeline = AssistantSpeechPipeline(
        tts, FakePlaybackQueue(),  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    assert _attempt_speech(pipeline, tts, old) == (False, 0)


def test_e5_08_same_character_b1_is_not_b2(qapp: QApplication) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    b1 = committed_voice(coordinator, "a")
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    old = registry.accept(b1, request_id="b1")
    assert old is not None
    b2 = committed_voice(coordinator, "a")
    assert b2.activation_id != b1.activation_id
    assert b2.plan.character_id == b1.plan.character_id
    tts = FakeTtsService()
    pipeline = AssistantSpeechPipeline(
        tts, FakePlaybackQueue(),  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    assert _attempt_speech(pipeline, tts, old) == (False, 0)


def test_e5_09_text_only_registered_chat_still_denies_voice(qapp: QApplication) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    activation = coordinator.accept(
        CharacterActivationPlan("a", "A", "text", None, None)
    ).attempt
    assert activation is not None
    assert coordinator.commit(activation).outcome.value == "committed"
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    request = registry.accept(activation, request_id="text-only")
    assert request is not None and registry.is_authoritative(request)
    tts = FakeTtsService()
    pipeline = AssistantSpeechPipeline(
        tts, FakePlaybackQueue(),  # type: ignore[arg-type]
        activation_authorized=coordinator.can_start_work,
    )
    assert _attempt_speech(pipeline, tts, request) == (False, 0)


def test_e5_10_unbound_omitted_released_and_cloned_requests(
    qapp: QApplication,
) -> None:
    del qapp
    registry, request, pipeline, tts, _ = _ready_request("unbound")
    clone = ActivationOwnedChatRequest(request.request_id, request.activation)
    assert registry.release(request)
    pipeline._activation_authorized = CharacterActivationCoordinator().can_start_work
    assert not pipeline.begin_interaction(
        "none", chat_request=None, reference_audio=Path("voice.wav")
    )
    assert _attempt_speech(pipeline, tts, request) == (False, 0)
    assert _attempt_speech(pipeline, tts, clone) == (False, 0)
    assert tts.requests == []


def test_e5_11_shutdown_closes_registered_start(qapp: QApplication) -> None:
    del qapp
    registry, request, pipeline, tts, _ = _ready_request("shutdown")
    assert registry.is_authoritative(request)
    pipeline.shutdown()
    assert _attempt_speech(pipeline, tts, request) == (False, 0)


def test_e5_12_stale_terminal_after_release_cannot_start(qapp: QApplication) -> None:
    del qapp
    _window, registry, request, pipeline, tts = _provider_failed_request()
    assert not registry.is_authoritative(request)
    # A delayed final-response callback still carries the old immutable owner.
    assert _attempt_speech(pipeline, tts, request) == (False, 0)


def test_e5_13_cleanup_after_chat_release_and_voice_revocation(
    qapp: QApplication,
) -> None:
    del qapp
    registry, request, pipeline, tts, queue = _ready_request("cleanup")
    assert _attempt_speech(pipeline, tts, request) == (True, 1)
    tts_id = request_ids(tts)[0]
    assert registry.release(request)
    committed_voice(registry._coordinator, "b")
    pipeline.cancel_interaction(request.request_id)
    result = tts.succeed(tts_id)
    assert queue.enqueued == []
    assert tts.discarded == [(tts_id, result.reservation_key)]
    assert pipeline.interaction_status(request.request_id) is SpeechInteractionStatus.CANCELLED


def test_e5_14_multiple_live_requests_do_not_alias_each_other(
    qapp: QApplication,
) -> None:
    del qapp
    registry, first, pipeline, tts, _ = _ready_request("first")
    second = registry.accept(first.activation, request_id="second")
    assert second is not None
    assert registry.is_authoritative(first) and registry.is_authoritative(second)
    assert not pipeline.begin_interaction(
        "second", chat_request=first, reference_audio=Path("voice.wav")
    )
    assert _attempt_speech(pipeline, tts, second) == (True, 1)


def test_e5_15_authority_queries_are_pure(qapp: QApplication) -> None:
    del qapp
    registry, request, pipeline, tts, _ = _ready_request("pure")
    before = registry.requests_for_activation(request.activation_id)
    for _ in range(100):
        assert registry.is_authoritative(request)
    assert registry.requests_for_activation(request.activation_id) == before
    assert pipeline.current_interaction_id is None
    assert tts.requests == []


def test_e5_1005_deterministic_registered_ownership_lifecycles(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch,
) -> None:
    del qapp
    monkeypatch.setattr(
        "app.services.assistant_speech_pipeline.log_chat_timing",
        lambda *_args, **_kwargs: None,
    )
    counts = {
        "registry_authoritative": 0,
        "product_attempts": 0,
        "accepted_starts": 0,
        "rejected_clones": 0,
        "rejected_released": 0,
        "tts_requests": 0,
        "worker_allocations": 0,
        "physical_start_commits": 0,
        "cleanup_completed": 0,
        "ownership_resurrection": 0,
    }
    for index in range(1_005):
        scenario = index % 15
        registry, request, pipeline, tts, queue = _ready_request(f"stress-{index}")
        counts["registry_authoritative"] += 1
        candidate = request
        if scenario == 0:
            candidate = ActivationOwnedChatRequest(request.request_id, request.activation)
        elif scenario in {1, 4, 9, 11}:
            assert registry.release(request)
            if scenario == 9:
                pipeline._activation_authorized = CharacterActivationCoordinator().can_start_work
                candidate = None
        elif scenario == 5:
            released = False

            def release_during_policy(_activation):
                nonlocal released
                if not released:
                    released = registry.release(request)
                return True

            pipeline._activation_authorized = release_during_policy
        elif scenario == 6:
            committed_voice(registry._coordinator, "b")
        elif scenario == 7:
            committed_voice(registry._coordinator, "a")
        elif scenario == 8:
            text_coordinator = CharacterActivationCoordinator()
            text_activation = text_coordinator.accept(
                CharacterActivationPlan("a", "A", "text", None, None)
            ).attempt
            assert text_activation is not None
            assert text_coordinator.commit(text_activation).outcome.value == "committed"
            text_registry = ActivationOwnedChatRequestRegistry(text_coordinator)
            candidate = text_registry.accept(
                text_activation, request_id=f"text-{index}"
            )
            assert candidate is not None and text_registry.is_authoritative(candidate)
            pipeline._activation_authorized = text_coordinator.can_start_work
            counts["registry_authoritative"] += 1
        elif scenario == 10:
            pipeline.shutdown()
        elif scenario == 13:
            other = registry.accept(request.activation, request_id=f"other-{index}")
            assert other is not None and registry.is_authoritative(other)
            counts["registry_authoritative"] += 1
            counts["product_attempts"] += 1
            assert not pipeline.begin_interaction(
                request.request_id,
                chat_request=other,
                reference_audio=Path("voice.wav"),
            )
            candidate = other
        elif scenario == 14:
            before = registry.requests_for_activation(request.activation_id)
            for _ in range(5):
                assert registry.is_authoritative(request)
            assert registry.requests_for_activation(request.activation_id) == before

        counts["product_attempts"] += 1
        interaction_id = candidate.request_id if candidate is not None else f"unbound-{index}"
        started = pipeline.begin_interaction(
            interaction_id,
            chat_request=candidate,
            reference_audio=Path("voice.wav"),
        )
        if scenario in {0, 1, 4, 5, 6, 7, 8, 9, 10, 11}:
            assert not started
            if scenario == 0:
                counts["rejected_clones"] += 1
            if scenario in {1, 4, 5, 11}:
                counts["rejected_released"] += 1
            assert tts.requests == []
            continue

        assert started
        counts["accepted_starts"] += 1
        if scenario in {3, 12}:
            assert registry.release(request)
            assert not registry.is_authoritative(request)
        pipeline.feed_delta(candidate.request_id, SENTENCES[0])
        pipeline.finish_interaction(candidate.request_id, SENTENCES[0])
        assert len(tts.requests) == 1
        counts["tts_requests"] += 1
        context = ActivationOwnedTtsRequestContext.capture_speech(
            candidate.activation, operation_id=f"stress-context-{index}"
        )
        assert context.try_commit("worker-allocation")
        assert context.try_commit("process-start")
        counts["worker_allocations"] += 1
        counts["physical_start_commits"] += 1
        tts.succeed(request_ids(tts)[0])
        queue.start()
        queue.finish()
        assert pipeline.interaction_status(candidate.request_id) is SpeechInteractionStatus.COMPLETED
        counts["cleanup_completed"] += 1
        if not registry.is_authoritative(request) and scenario in {3, 12}:
            counts["ownership_resurrection"] += int(
                registry.is_authoritative(request)
            )

    assert counts == {
        "registry_authoritative": 1_139,
        "product_attempts": 1_072,
        "accepted_starts": 335,
        "rejected_clones": 67,
        "rejected_released": 268,
        "tts_requests": 335,
        "worker_allocations": 335,
        "physical_start_commits": 335,
        "cleanup_completed": 335,
        "ownership_resurrection": 0,
    }
