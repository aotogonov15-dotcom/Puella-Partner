"""E11 Product Speech carries the READY publication into explicit TTS."""

from __future__ import annotations

from pathlib import Path
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from app.main_window import MainWindow
from app.models.character_activation import CharacterActivationPlan
from app.models.character_session import CharacterSessionState
from app.services.activation_owned_chat import ActivationOwnedChatRequestRegistry
from app.services.assistant_speech_pipeline import AssistantSpeechPipeline, SpeechInteractionStatus
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.character_session_manager import SessionBeginResult
from app.services.tts_service import ActivationOwnedTtsRequestContext, TtsFailure, TtsGenerationResult
from test_assistant_speech_pipeline import (
    FakePlaybackQueue, committed_voice, publish_test_readiness, voice_plan,
)
from test_main_window import (
    FakeAudioPlayer,
    FakeChatService,
    FakeTtsService,
    SyncThreadPool,
    _e3_plan,
    make_profile,
    make_voice_config,
)
from test_tts_service import (
    make_real_character_manager, service_factory,
    wait_for_session_state, wait_for_signal_condition,
)


class StrictExplicitSessionTts(FakeTtsService):
    def __init__(self) -> None:
        super().__init__()
        self.expected_session: str | None = None
        self.expected_worker: int | None = None
        self.expected_runtime: str | None = None
        self.submissions: list[tuple[object, object, object, object]] = []
        self.accepted: list[str] = []
        self.rejected: list[str] = []

    def generate(
        self,
        text: str,
        reference_audio: Path,
        settings: dict[str, object],
        *,
        request_id: str | None = None,
        character_session_id: str | None = None,
        worker_generation: int | None = None,
        runtime_generation: str | None = None,
        activation_context: ActivationOwnedTtsRequestContext | None = None,
    ) -> str:
        request_id = request_id or "strict-request"
        self.submissions.append((character_session_id, worker_generation, runtime_generation, activation_context))
        if (
            character_session_id != self.expected_session
            or worker_generation != self.expected_worker
            or runtime_generation != self.expected_runtime
            or activation_context is None
            or activation_context.character_session_id != character_session_id
        ):
            self.rejected.append(request_id)
            self.generation_failed.emit(TtsFailure(request_id, "character_session_mismatch", "missing or wrong explicit Session"))
            return request_id
        self.accepted.append(request_id)
        return super().generate(text, reference_audio, settings, request_id=request_id)


def _product_rig(name: str = "e11"):
    coordinator = CharacterActivationCoordinator()
    attempt = committed_voice(coordinator, name)
    gate = coordinator.speech_start_gate
    publication = gate.readiness
    source = gate.realization
    assert publication is not None and source is not None
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    tts = StrictExplicitSessionTts()
    tts.expected_session = publication.character_session_id
    tts.expected_worker = publication.worker_generation
    tts.expected_runtime = publication.runtime_generation
    queue = FakePlaybackQueue()
    pipeline = AssistantSpeechPipeline(
        tts, queue, activation_authorized=coordinator.can_start_work
    )
    request = registry.accept(attempt, request_id=f"chat-{name}")
    assert request is not None
    assert pipeline.begin_interaction(
        request.request_id,
        chat_request=request,
        reference_audio=Path(f"voice-{name}.wav"),
    )
    interaction = pipeline._interactions[request.request_id]
    assert interaction.start_provenance is not None
    return coordinator, attempt, registry, request, tts, queue, pipeline, interaction


def test_e11_01_main_window_strict_session_reaches_playback(qapp: QApplication) -> None:
    coordinator = CharacterActivationCoordinator()
    tts = StrictExplicitSessionTts()
    player = FakeAudioPlayer(auto_release=True)
    window = MainWindow(
        character_profile=make_profile(voice=make_voice_config()),
        activation_coordinator=coordinator,
        chat_service=FakeChatService(replies=["strict reply."]),
        tts_service=tts,
        audio_player=player,
        thread_pool=SyncThreadPool(),
    )
    attempt = coordinator.accept(_e3_plan("test", voice=True)).attempt
    assert attempt is not None
    attempt.voice_authority.bind_readiness(lambda: True)
    publish_test_readiness(attempt)
    assert coordinator.commit(attempt).outcome.value == "committed"
    assert window.bind_chat_activation(attempt)
    publication = coordinator.speech_start_gate.readiness
    assert publication is not None
    tts.expected_session = publication.character_session_id
    tts.expected_worker = publication.worker_generation
    tts.expected_runtime = publication.runtime_generation

    window.message_input.setText("speak")
    window.send_current_message()
    assert "strict reply." in window.history_edit.toPlainText()
    assert tts.accepted and not tts.rejected
    request_id = tts.accepted[0]
    identity = tts.identities[request_id]
    tts.generation_succeeded.emit(
        TtsGenerationResult(request_id, Path("strict-output.wav").resolve(), 1, 0.1, identity.reservation_key)
    )
    qapp.processEvents()
    assert player.paths
    assert tts.released
    assert window.speech_pipeline is not None
    assert window.speech_pipeline.interaction_metrics(window._chat_interaction_id).status.value == "completed"


def test_e11_01_real_service_fake_explicit_worker_main_window(
    qapp: QApplication, service_factory, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    coordinator = CharacterActivationCoordinator()
    manager.attach_product_speech_start_gate(coordinator.speech_start_gate)
    plan = manager.resolve_activation(profiles["a"])
    attempt = coordinator.accept(plan).attempt
    assert attempt is not None
    session = manager.reserve_session(plan)
    assert manager.bind_work_admission(session, attempt)
    assert manager.begin_session(session) is SessionBeginResult.STARTED
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    assert coordinator.commit(attempt).outcome.value == "committed"
    publication = coordinator.speech_start_gate.readiness
    assert publication is not None
    assert publication.character_session_id == session.character_session_id

    player = FakeAudioPlayer(auto_release=True)
    window = MainWindow(
        character_profile=profiles["a"],
        activation_coordinator=coordinator,
        chat_service=FakeChatService(replies=["strict worker reply."]),
        tts_service=service,
        audio_player=player,
        thread_pool=SyncThreadPool(),
    )
    assert window.bind_chat_activation(attempt)
    results: list[TtsGenerationResult] = []
    failures: list[TtsFailure] = []
    submitted: list[dict[str, object]] = []
    original_generate = service.generate

    def record_generate(*args: object, **kwargs: object) -> str:
        submitted.append(dict(kwargs))
        return original_generate(*args, **kwargs)

    monkeypatch.setattr(service, "generate", record_generate)
    service.generation_succeeded.connect(results.append)
    service.generation_failed.connect(failures.append)
    window.message_input.setText("speak")
    window.send_current_message()
    wait_for_signal_condition(service.generation_succeeded, lambda: bool(results))
    qapp.processEvents()
    assert not failures
    assert len(submitted) == 1
    assert submitted[0]["character_session_id"] == session.character_session_id
    assert submitted[0]["worker_generation"] == session.worker_generation
    assert submitted[0]["runtime_generation"] == session.runtime_generation
    context = submitted[0]["activation_context"]
    assert isinstance(context, ActivationOwnedTtsRequestContext)
    assert context.character_session_id == session.character_session_id
    assert player.paths
    assert window.speech_pipeline is not None
    interaction = window.speech_pipeline._interactions[window._chat_interaction_id]
    assert interaction.start_provenance is not None
    assert interaction.start_provenance.character_session_id == session.character_session_id
    assert interaction.start_provenance.worker_generation == session.worker_generation
    assert interaction.start_provenance.runtime_generation == session.runtime_generation


def test_e11_02_commit_pins_exact_ready_and_source_identity(qapp: QApplication) -> None:
    del qapp
    coordinator, attempt, _, _, _, _, _, interaction = _product_rig("pin")
    publication = coordinator.speech_start_gate.readiness
    source = coordinator.speech_start_gate.realization
    assert publication is not None and source is not None
    pinned = interaction.start_provenance
    assert pinned is not None
    assert pinned.activation_id == attempt.activation_id
    assert pinned.character_session_id == publication.character_session_id
    assert pinned.worker_generation == publication.worker_generation
    assert pinned.runtime_generation == publication.runtime_generation
    assert pinned.prepared_voice_id == publication.binding.prepared_voice_id
    assert pinned.reference_revision == publication.binding.reference_revision
    assert pinned.reference_epoch == source.reference_epoch
    assert pinned.source_generation == source.source_generation
    assert pinned.source_revision == publication.source_revision
    assert pinned.readiness_revision == publication.revision
    with pytest.raises(FrozenInstanceError):
        pinned.character_session_id = "changed"  # type: ignore[misc]


def test_e11_03_08_09_10_old_speech_never_retargets_new_realization(
    qapp: QApplication,
) -> None:
    del qapp
    coordinator, attempt, _, request, tts, _, pipeline, interaction = _product_rig("switch")
    pinned = interaction.start_provenance
    assert pinned is not None
    gate = coordinator.speech_start_gate
    successor = coordinator.reactivate(voice_plan("switch")).attempt
    assert successor is not None and successor.activation_id != attempt.activation_id
    assert successor.plan.character_id == attempt.plan.character_id
    successor.voice_authority.bind_readiness(lambda: True)
    publish_test_readiness(successor)
    assert coordinator.commit(successor).outcome.value == "committed"
    fresh = gate.readiness
    assert fresh is not None
    assert fresh.character_session_id != pinned.character_session_id
    assert interaction.start_provenance is pinned
    assert pinned.character_session_id != fresh.character_session_id
    # A strict new worker will not accept the old context, even for the same character.
    tts.expected_session = fresh.character_session_id
    tts.expected_worker = fresh.worker_generation
    tts.expected_runtime = fresh.runtime_generation
    old_context = ActivationOwnedTtsRequestContext.capture_speech(
        attempt, operation_id="old-tts", character_session_id=pinned.character_session_id
    )
    tts.generate(
        "old", Path("voice.wav"), {}, request_id="old-tts",
        character_session_id=pinned.character_session_id,
        worker_generation=pinned.worker_generation,
        runtime_generation=pinned.runtime_generation,
        activation_context=old_context,
    )
    assert tts.rejected == ["old-tts"] and not tts.accepted
    assert interaction.start_provenance is pinned
    assert pipeline.interaction_metrics(request.request_id) is not None


@pytest.mark.parametrize("session_id", [None, "wrong-session"])
def test_e11_04_05_strict_worker_rejects_missing_or_wrong_session(
    qapp: QApplication, session_id: str | None
) -> None:
    del qapp
    _, attempt, _, _, tts, _, _, interaction = _product_rig("invalid")
    pinned = interaction.start_provenance
    assert pinned is not None
    context = ActivationOwnedTtsRequestContext.capture_speech(
        attempt, operation_id="invalid-tts", character_session_id=session_id
    )
    tts.generate(
        "invalid", Path("voice.wav"), {}, request_id="invalid-tts",
        character_session_id=session_id,
        worker_generation=pinned.worker_generation,
        runtime_generation=pinned.runtime_generation,
        activation_context=context,
    )
    assert tts.rejected == ["invalid-tts"] and not tts.accepted


def test_e11_06_text_only_and_07_unbound_never_pin_session(qapp: QApplication) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    text_only = coordinator.accept(
        CharacterActivationPlan("text", "Text", "text only", None, None)
    ).attempt
    assert text_only is not None
    assert coordinator.commit(text_only).outcome.value == "committed"
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    tts = StrictExplicitSessionTts()
    pipeline = AssistantSpeechPipeline(
        tts, FakePlaybackQueue(), activation_authorized=coordinator.can_start_work
    )
    request = registry.accept(text_only, request_id="text-only")
    assert request is not None
    assert not pipeline.begin_interaction(
        request.request_id, chat_request=request, reference_audio=Path("voice.wav")
    )
    assert not pipeline.begin_interaction(
        "unbound", chat_request=None, reference_audio=Path("voice.wav")
    )
    assert pipeline._interactions == {} and not tts.submissions


def test_e11_11_equivalent_binding_keeps_pinned_product_tts(qapp: QApplication) -> None:
    del qapp
    coordinator, _, _, request, tts, _, pipeline, interaction = _product_rig("equivalent")
    gate = coordinator.speech_start_gate
    source = gate.realization
    readiness = gate.readiness
    assert source is not None and readiness is not None
    equivalent = SimpleNamespace(**vars(source.binding))
    assert equivalent == source.binding and equivalent is not source.binding
    assert gate.publish_realization(
        equivalent, source.reference_epoch, source.source_generation
    ) is source
    assert gate.readiness is readiness
    pipeline.feed_delta(request.request_id, "equivalent voice.")
    pipeline.finish_interaction(request.request_id, "equivalent voice.")
    assert len(tts.accepted) == 1 and not tts.rejected
    assert tts.submissions[0][0] == interaction.start_provenance.character_session_id


def test_e11_17_product_tts_requires_exact_context_signature(qapp: QApplication) -> None:
    del qapp
    _, _, _, request, tts, _, pipeline, interaction = _product_rig("signature")
    assert interaction.start_provenance is not None
    assert pipeline._generate_accepts_explicit_product_context()
    tts.generate = lambda text, reference_audio, settings, *, request_id: request_id  # type: ignore[method-assign]
    assert not pipeline._generate_accepts_explicit_product_context()
    pipeline.feed_delta(request.request_id, "no legacy fallback.")
    pipeline.finish_interaction(request.request_id, "no legacy fallback.")
    assert pipeline.interaction_metrics(request.request_id).status is SpeechInteractionStatus.FAILED
    assert not tts.submissions and not tts.accepted


def test_e11_20_commit_copy_holds_r_g_a_without_tts_callback(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    attempt = committed_voice(coordinator, "locks")
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    tts = StrictExplicitSessionTts()
    pipeline = AssistantSpeechPipeline(
        tts, FakePlaybackQueue(), activation_authorized=coordinator.can_start_work
    )
    gate = coordinator.speech_start_gate
    publication = gate.readiness
    assert publication is not None
    tts.expected_session = publication.character_session_id
    tts.expected_worker = publication.worker_generation
    tts.expected_runtime = publication.runtime_generation
    request = registry.accept(attempt, request_id="lock-copy")
    assert request is not None
    original = gate.start_provenance_locked
    copies = []

    def copy_under_final_guard(*args: object) -> object:
        assert registry._lock._is_owned()
        assert gate.lock._is_owned()
        assert attempt.admission._lock._is_owned()
        assert not tts.submissions
        result = original(*args)
        copies.append(result)
        return result

    monkeypatch.setattr(gate, "start_provenance_locked", copy_under_final_guard)
    assert pipeline.begin_interaction(
        request.request_id, chat_request=request,
        reference_audio=Path("voice-locks.wav"),
    )
    assert len(copies) == 1
    assert pipeline._interactions[request.request_id].start_provenance is copies[0]
    pipeline.feed_delta(request.request_id, "after commit.")
    pipeline.finish_interaction(request.request_id, "after commit.")
    assert tts.accepted
    assert not registry._lock._is_owned()
    assert not gate.lock._is_owned()
    assert not attempt.admission._lock._is_owned()


def test_e11_13_chat_release_keeps_committed_speech_provenance(qapp: QApplication) -> None:
    del qapp
    _, _, registry, request, tts, _, pipeline, interaction = _product_rig("release")
    pinned = interaction.start_provenance
    assert registry.release(request)
    pipeline.feed_delta(request.request_id, "released chat continues.")
    pipeline.finish_interaction(request.request_id, "released chat continues.")
    assert tts.accepted and not tts.rejected
    assert interaction.start_provenance is pinned
    assert tts.submissions[0][0] == pinned.character_session_id


def test_e11_14_appclose_preserves_existing_provenance_and_denies_new_speech(
    qapp: QApplication,
) -> None:
    del qapp
    coordinator, attempt, registry, request, _, _, pipeline, interaction = _product_rig("close")
    pinned = interaction.start_provenance
    coordinator.begin_shutdown()
    assert interaction.start_provenance is pinned
    fresh = registry.accept(attempt, request_id="after-close")
    assert fresh is None
    pipeline.cancel_interaction(request.request_id)
    assert pipeline.interaction_metrics(request.request_id).status is SpeechInteractionStatus.CANCELLED


def test_e11_15_cancelled_strict_success_cannot_start_playback(qapp: QApplication) -> None:
    _, _, _, request, tts, queue, pipeline, interaction = _product_rig("cancel")
    pipeline.feed_delta(request.request_id, "cancelled speech.")
    pipeline.finish_interaction(request.request_id, "cancelled speech.")
    assert len(tts.accepted) == 1
    request_id = tts.accepted[0]
    identity = tts.identities[request_id]
    pinned = interaction.start_provenance
    pipeline.cancel_interaction(request.request_id)
    tts.generation_succeeded.emit(
        TtsGenerationResult(request_id, Path("stale-strict.wav").resolve(), 1, 0.1, identity.reservation_key)
    )
    qapp.processEvents()
    assert not queue.enqueued
    assert interaction.start_provenance is pinned
    assert pipeline.interaction_metrics(request.request_id).status is SpeechInteractionStatus.CANCELLED


def test_e11_16_artifact_keeps_exact_speech_and_tts_ownership(qapp: QApplication) -> None:
    _, attempt, _, request, tts, queue, pipeline, interaction = _product_rig("artifact")
    pipeline.feed_delta(request.request_id, "owned artifact.")
    pipeline.finish_interaction(request.request_id, "owned artifact.")
    request_id = tts.accepted[0]
    identity = tts.identities[request_id]
    path = Path("owned-artifact.wav").resolve()
    tts.generation_succeeded.emit(
        TtsGenerationResult(request_id, path, 1, 0.1, identity.reservation_key)
    )
    qapp.processEvents()
    assert len(queue.enqueued) == 1
    item = queue.enqueued[0]
    artifact = item.artifact_ownership
    assert artifact is not None
    assert artifact.interaction_id == request.request_id
    assert artifact.activation_id == attempt.activation_id
    assert artifact.tts_request == identity
    assert artifact.output_path == path
    assert interaction.start_provenance.character_session_id == tts.submissions[0][0]


def test_e11_18_19_provenance_query_is_pure_and_bounded(qapp: QApplication) -> None:
    del qapp
    coordinator, _, _, request, _, _, pipeline, interaction = _product_rig("query")
    gate = coordinator.speech_start_gate
    pinned = interaction.start_provenance
    revision = gate.revision
    readiness = gate.readiness
    source = gate.realization
    for _ in range(1400):
        assert interaction.start_provenance is pinned
        assert gate.readiness is readiness
        assert gate.realization is source
    assert gate.revision == revision
    assert len(pipeline._interactions) == 1
    pipeline.cancel_interaction(request.request_id)
    assert len(pipeline._interaction_history) <= pipeline._interaction_history_limit


def test_e11_1400_mixed_exact_provenance_lifecycles(qapp: QApplication) -> None:
    def fresh_cohort():
        coordinator = CharacterActivationCoordinator()
        registry = ActivationOwnedChatRequestRegistry(coordinator)
        tts = StrictExplicitSessionTts()
        queue = FakePlaybackQueue()
        pipeline = AssistantSpeechPipeline(
            tts, queue, activation_authorized=coordinator.can_start_work
        )
        return coordinator, registry, tts, queue, pipeline

    coordinator, registry, tts, queue, pipeline = fresh_cohort()
    counters = {
        "commits": 0, "exact": 0, "rejected": 0, "playback": 0,
        "chat_release": 0, "late": 0, "source_rejected": 0,
        "appclose": 0, "cleanup": 0,
    }
    previous = None
    for index in range(1400):
        if index and index % 10 == 0:
            assert len(pipeline._interaction_history) <= pipeline._interaction_history_limit
            assert len(pipeline._interactions) <= pipeline._interaction_history_limit + 1
            coordinator, registry, tts, queue, pipeline = fresh_cohort()
            previous = None
        attempt = (
            coordinator.accept(voice_plan("stress")).attempt
            if index % 10 == 0
            else coordinator.reactivate(voice_plan("stress")).attempt
        )
        assert attempt is not None
        attempt.voice_authority.bind_readiness(lambda: True)
        publish_test_readiness(attempt)
        assert coordinator.commit(attempt).outcome.value == "committed"
        publication = coordinator.speech_start_gate.readiness
        source = coordinator.speech_start_gate.realization
        assert publication is not None and source is not None
        tts.expected_session = publication.character_session_id
        tts.expected_worker = publication.worker_generation
        tts.expected_runtime = publication.runtime_generation
        if previous is not None:
            assert previous.character_session_id != publication.character_session_id
        request = registry.accept(attempt, request_id=f"stress-{index}")
        assert request is not None
        assert pipeline.begin_interaction(
            request.request_id, chat_request=request,
            reference_audio=Path("voice-stress.wav"),
        )
        interaction = pipeline._interactions[request.request_id]
        pinned = interaction.start_provenance
        assert pinned is not None
        assert pinned.character_session_id == publication.character_session_id
        assert pinned.worker_generation == publication.worker_generation
        assert pinned.runtime_generation == publication.runtime_generation
        counters["commits"] += 1
        mode = index % 10
        if mode in {0, 6, 7}:
            if mode == 6:
                assert coordinator.speech_start_gate.publish_realization(
                    source.binding, source.reference_epoch, source.source_generation
                ) is source
            if mode == 7:
                assert registry.release(request)
                counters["chat_release"] += 1
            before_submissions = len(tts.submissions)
            pipeline.feed_delta(request.request_id, "exact generation.")
            pipeline.finish_interaction(request.request_id, "exact generation.")
            assert len(tts.submissions) == before_submissions + 1, (
                index, pipeline.interaction_metrics(request.request_id),
                interaction.status, len(pipeline._live_requests),
            )
            assert tts.submissions[-1][:3] == (
                pinned.character_session_id, pinned.worker_generation,
                pinned.runtime_generation,
            )
            context = tts.submissions[-1][3]
            assert isinstance(context, ActivationOwnedTtsRequestContext)
            assert context.character_session_id == pinned.character_session_id
            assert tts.accepted[-1] == tts.requests[-1]["request_id"]
            counters["exact"] += 1
            if mode == 0:
                request_id = tts.accepted[-1]
                identity = tts.identities[request_id]
                tts.generation_succeeded.emit(
                    TtsGenerationResult(
                        request_id, Path(f"stress-{index}.wav").resolve(),
                        1, 0.1, identity.reservation_key,
                    )
                )
                tts.request_physically_completed.emit(identity)
                qapp.processEvents()
                assert queue.enqueued
                counters["playback"] += 1
        elif mode in {1, 2, 3, 4}:
            session_id = None if mode == 1 else (
                "wrong-session" if mode == 2 else pinned.character_session_id
            )
            if mode == 3:
                tts.expected_worker = pinned.worker_generation + 1
            if mode == 4:
                tts.expected_runtime = pinned.runtime_generation + "-new"
            direct_id = f"invalid-{index}"
            context = ActivationOwnedTtsRequestContext.capture_speech(
                attempt, operation_id=direct_id,
                character_session_id=session_id,
            )
            tts.generate(
                "rejected", Path("voice.wav"), {}, request_id=direct_id,
                character_session_id=session_id,
                worker_generation=pinned.worker_generation,
                runtime_generation=pinned.runtime_generation,
                activation_context=context,
            )
            assert tts.rejected[-1] == direct_id
            counters["rejected"] += 1
        elif mode == 5:
            coordinator.speech_start_gate.revoke_realization()
            assert coordinator.speech_start_gate.readiness is None
            assert interaction.start_provenance is pinned
            counters["source_rejected"] += 1
        elif mode == 8:
            pipeline.feed_delta(request.request_id, "late result.")
            pipeline.finish_interaction(request.request_id, "late result.")
            request_id = tts.accepted[-1]
            identity = tts.identities[request_id]
            pipeline.cancel_interaction(request.request_id)
            before = len(queue.enqueued)
            tts.generation_succeeded.emit(
                TtsGenerationResult(
                    request_id, Path(f"late-{index}.wav").resolve(),
                    1, 0.1, identity.reservation_key,
                )
            )
            tts.request_physically_completed.emit(identity)
            assert len(queue.enqueued) == before
            counters["late"] += 1
        else:
            assert coordinator.begin_shutdown()
            assert coordinator.speech_start_gate.readiness is None
            assert interaction.start_provenance is pinned
            assert registry.accept(attempt, request_id=f"after-close-{index}") is None
            counters["appclose"] += 1
        pipeline.cancel_interaction(request.request_id)
        assert interaction.start_provenance is pinned
        counters["cleanup"] += 1
        previous = pinned
    assert counters == {
        "commits": 1400, "exact": 420, "rejected": 560,
        "playback": 140, "chat_release": 140, "late": 140,
        "source_rejected": 140, "appclose": 140, "cleanup": 1400,
    }
    assert len(pipeline._interaction_history) <= pipeline._interaction_history_limit
    assert len(pipeline._interactions) <= pipeline._interaction_history_limit + 1
