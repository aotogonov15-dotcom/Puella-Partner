"""Stable closure of exact Speech cleanup across synchronous callbacks."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.models.character_activation import ActivationId
from app.services.assistant_speech_pipeline import AssistantSpeechPipeline, SpeechInteractionStatus
from app.services.character_activation_coordinator import ActivationAttempt, CharacterActivationCoordinator
from app.services.character_activation_orchestrator import CharacterActivationOrchestrator
from app.services.tts_service import CancelPendingResult, TtsOutputCleanupReceipt, TtsRuntimeRetired

from test_a15_owner_cleanup import DelayedReleaseQueue
from test_assistant_speech_pipeline import (
    FakeTtsService as SpeechTts,
    begin_owned,
    bind_test_voice,
    make_activation,
    request_ids,
    stream_sentences,
)
from test_character_session import activate_session, make_manager_environment, make_profile


def _speech_with_playback_and_generator() -> tuple[
    AssistantSpeechPipeline, SpeechTts, DelayedReleaseQueue, str, str
]:
    tts = SpeechTts()
    queue = DelayedReleaseQueue()
    speech = AssistantSpeechPipeline(tts, queue, ahead_chunks=2)  # type: ignore[arg-type]
    activation = make_activation("old")
    begin_owned(speech, activation, "old")
    stream_sentences(speech, 2, "old")
    playing, late = request_ids(tts)
    tts.succeed(playing)
    queue.start()
    tts.pending.remove(late)
    tts.active_id = late
    return speech, tts, queue, playing, late


@pytest.mark.parametrize("discard_failure", [False, True])
@pytest.mark.parametrize("reenter", [False, True])
def test_a19_playback_callback_keeps_late_output_owned(
    qapp, monkeypatch: pytest.MonkeyPatch, discard_failure: bool, reenter: bool
) -> None:
    speech, tts, queue, _playing, late = _speech_with_playback_and_generator()
    activation_id = speech._interactions["old"].ownership.activation_id
    original_cancel = tts.cancel_pending
    original_playback_cancel = queue.cancel_items
    original_discard = tts.discard_generated_output
    cancel_attempts = 0
    discard_attempts = 0
    callback_runs = 0
    nested_pending = []

    def cancel_once(ids: tuple[str, ...]) -> CancelPendingResult:
        nonlocal cancel_attempts
        cancel_attempts += 1
        if cancel_attempts == 1:
            raise RuntimeError("cancel handoff failed")
        return original_cancel(ids)

    def discard(request_id: str, *, reservation_key: str) -> bool:
        nonlocal discard_attempts
        discard_attempts += 1
        if discard_failure and discard_attempts == 1:
            return False
        return original_discard(request_id, reservation_key=reservation_key)

    def playback_cancel(ids: tuple[str, ...]):
        nonlocal callback_runs
        callback_runs += 1
        tts.succeed(late)
        operation = speech._interactions["old"].cancellation
        assert operation is not None
        assert tuple(target[0] for target in operation.ready_outputs) == (late,)
        if reenter:
            with pytest.raises(RuntimeError, match="already in flight"):
                speech.invalidate_activation(activation_id)
            nested_pending.append(operation.work_revision)
        return original_playback_cancel(ids)

    monkeypatch.setattr(tts, "cancel_pending", cancel_once)
    monkeypatch.setattr(tts, "discard_generated_output", discard)
    monkeypatch.setattr(queue, "cancel_items", playback_cancel)
    with pytest.raises(RuntimeError, match="cancel handoff failed"):
        speech.invalidate_activation(activation_id)
    with pytest.raises(RuntimeError, match="cleanup is still pending"):
        speech.invalidate_activation(activation_id)
    operation = speech._interactions["old"].cancellation
    assert operation is not None and not operation.logical_complete
    assert operation.work_revision == 1
    assert len(operation.ready_outputs) == 1
    assert discard_attempts == 0
    assert len(queue.cancel_calls) == 1
    assert callback_runs == 1
    assert bool(nested_pending) is reenter

    if discard_failure:
        with pytest.raises(RuntimeError, match="discard was not accepted"):
            speech.invalidate_activation(activation_id)
        assert speech._interactions["old"].cancellation is operation
        assert len(operation.ready_outputs) == 1
    speech.invalidate_activation(activation_id)
    assert speech._interactions["old"].cancellation is None
    assert discard_attempts == (2 if discard_failure else 1)
    assert tts.discarded == [(late, f"reservation-{late}")]
    assert len(queue.cancel_calls) == 1
    assert cancel_attempts == 2


def test_a19_orchestrator_retains_exact_obligation_and_receipt(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_tts, sessions = make_manager_environment(tmp_path)
    plan = sessions.resolve_activation(make_profile("a", "voice-a"))
    coordinator = CharacterActivationCoordinator()
    accepted = coordinator.accept(plan)
    assert accepted.attempt is not None
    activation = accepted.attempt
    assert coordinator.commit(activation).outcome.value == "committed"
    session = sessions.reserve_session(plan)
    sessions.begin_session(session)
    activate_session(session_tts, session)
    activation.voice_authority.bind_readiness(
        lambda: sessions.session_readiness(session)
    )

    speech_tts = SpeechTts()
    queue = DelayedReleaseQueue()
    speech = AssistantSpeechPipeline(speech_tts, queue, ahead_chunks=2)  # type: ignore[arg-type]
    begin_owned(speech, activation, "old")
    stream_sentences(speech, 2, "old")
    playing, late = request_ids(speech_tts)
    speech_tts.succeed(playing)
    queue.start()
    speech_tts.pending.remove(late)
    speech_tts.active_id = late
    orchestrator = CharacterActivationOrchestrator(
        coordinator, sessions, speech_owner=speech, playback_queue=queue
    )
    receipt = TtsOutputCleanupReceipt(speech_tts.identities[late])
    monkeypatch.setattr(
        speech_tts, "output_cleanup_receipt", lambda identity: receipt if identity == receipt.identity else None,
        raising=False,
    )
    original_cancel = speech_tts.cancel_pending
    original_playback_cancel = queue.cancel_items
    cancel_calls = 0
    discard_calls = 0

    def cancel_once(ids: tuple[str, ...]) -> CancelPendingResult:
        nonlocal cancel_calls
        cancel_calls += 1
        if cancel_calls == 1:
            raise RuntimeError("cancel failed")
        return original_cancel(ids)

    def playback_cancel(ids: tuple[str, ...]):
        speech_tts.succeed(late)
        assert not orchestrator.drive_shutdown_cleanup()
        return original_playback_cancel(ids)

    def reject_discard(request_id: str, *, reservation_key: str) -> bool:
        nonlocal discard_calls
        discard_calls += 1
        assert request_id == late
        return False

    monkeypatch.setattr(speech_tts, "cancel_pending", cancel_once)
    monkeypatch.setattr(queue, "cancel_items", playback_cancel)
    monkeypatch.setattr(speech_tts, "discard_generated_output", reject_discard)
    assert coordinator.begin_shutdown()
    obligation = orchestrator._cleanup_obligations[activation.activation_id]
    assert obligation.speech_state.value == "pending"
    assert not orchestrator.drive_shutdown_cleanup()
    assert obligation.speech_state.value == "pending"
    assert speech._interactions["old"].cancellation is not None
    assert len(speech._interactions["old"].cancellation.ready_outputs) == 1
    assert discard_calls == 0
    assert orchestrator.cleanup_obligation_count == 1

    assert not orchestrator.drive_shutdown_cleanup()
    assert obligation.speech_state.value == "pending"
    assert discard_calls == 1
    assert len(queue.cancel_calls) == 1
    receipt._complete()
    assert not orchestrator.drive_shutdown_cleanup()
    assert obligation.speech_state.value == "complete"
    assert speech._interactions["old"].cancellation is None
    assert discard_calls == 1
    assert orchestrator.cleanup_obligation_count == 1
    session_tts.runtime_retired.emit(
        TtsRuntimeRetired(1, session.character_session_id, "app_shutting_down")
    )
    assert orchestrator.cleanup_obligation_count == 1
    queue.release_current()
    assert orchestrator.drive_shutdown_cleanup()
    assert orchestrator.cleanup_obligation_count == 0


def test_a19_multiple_callback_created_outputs_drain_exactly_once(
    qapp, monkeypatch: pytest.MonkeyPatch
) -> None:
    tts = SpeechTts()
    queue = DelayedReleaseQueue()
    speech = AssistantSpeechPipeline(tts, queue, ahead_chunks=3)  # type: ignore[arg-type]
    activation = make_activation("old")
    begin_owned(speech, activation, "old")
    stream_sentences(speech, 3, "old")
    playing, first, second = request_ids(tts)
    tts.succeed(playing)
    queue.start()
    for request_id in (first, second):
        tts.pending.remove(request_id)
    original_cancel = tts.cancel_pending
    original_playback_cancel = queue.cancel_items

    def cancel_with_first(ids: tuple[str, ...]) -> CancelPendingResult:
        tts.succeed(first)
        return original_cancel(ids)

    def playback_with_second(ids: tuple[str, ...]):
        tts.succeed(second)
        return original_playback_cancel(ids)

    monkeypatch.setattr(tts, "cancel_pending", cancel_with_first)
    monkeypatch.setattr(queue, "cancel_items", playback_with_second)
    with pytest.raises(RuntimeError, match="cleanup is still pending"):
        speech.invalidate_activation(activation.activation_id)
    operation = speech._interactions["old"].cancellation
    assert operation is not None
    assert operation.work_revision == 2
    assert tuple(target[0] for target in operation.ready_outputs) == (second,)
    assert tts.discarded == [(first, f"reservation-{first}")]
    speech.invalidate_activation(activation.activation_id)
    assert speech._interactions["old"].cancellation is None
    assert tts.discarded == [
        (first, f"reservation-{first}"),
        (second, f"reservation-{second}"),
    ]
    assert len(queue.cancel_calls) == 1


def test_a19_discard_callback_defers_new_work_to_next_bounded_pass(
    qapp, monkeypatch: pytest.MonkeyPatch
) -> None:
    tts = SpeechTts()
    queue = DelayedReleaseQueue()
    speech = AssistantSpeechPipeline(tts, queue, ahead_chunks=4)  # type: ignore[arg-type]
    activation = make_activation("old")
    begin_owned(speech, activation, "old")
    stream_sentences(speech, 4, "old")
    playing, _pending, ready, late = request_ids(tts)
    tts.succeed(playing)
    queue.start()
    tts.succeed(ready)
    tts.pending.remove(late)
    tts.active_id = late
    original_discard = tts.discard_generated_output
    calls = []

    def discard(request_id: str, *, reservation_key: str) -> bool:
        calls.append(request_id)
        if request_id == ready:
            tts.succeed(late)
        return original_discard(request_id, reservation_key=reservation_key)

    monkeypatch.setattr(tts, "discard_generated_output", discard)
    with pytest.raises(RuntimeError, match="cleanup is still pending"):
        speech.invalidate_activation(activation.activation_id)
    operation = speech._interactions["old"].cancellation
    assert operation is not None
    assert operation.work_revision == 1
    assert tuple(target[0] for target in operation.ready_outputs) == (late,)
    assert calls == [ready]
    speech.invalidate_activation(activation.activation_id)
    assert speech._interactions["old"].cancellation is None
    assert calls == [ready, late]


def test_a19_last_failure_signal_can_create_cleanup_work(qapp) -> None:
    tts = SpeechTts()
    queue = DelayedReleaseQueue()
    speech = AssistantSpeechPipeline(tts, queue, ahead_chunks=1)  # type: ignore[arg-type]
    activation = make_activation("old")
    begin_owned(speech, activation, "old")
    stream_sentences(speech, 1, "old")
    late = request_ids(tts)[0]
    failures = []

    def on_failure(failure: object) -> None:
        failures.append(failure)
        tts.succeed(late)

    speech.speech_failed.connect(on_failure)
    interaction = speech._interactions["old"]
    speech._stop_interaction(
        interaction, SpeechInteractionStatus.FAILED, "test_failure", "test failure"
    )
    operation = interaction.cancellation
    assert operation is not None and not operation.logical_complete
    assert len(operation.ready_outputs) == 1
    assert len(failures) == 1
    assert not tts.discarded
    speech.invalidate_activation(activation.activation_id)
    assert interaction.cancellation is None
    assert len(failures) == 1
    assert tts.discarded == [(late, f"reservation-{late}")]


def test_a19_no_new_work_finishes_without_repeating_substeps(qapp) -> None:
    tts = SpeechTts()
    queue = DelayedReleaseQueue()
    speech = AssistantSpeechPipeline(tts, queue, ahead_chunks=3)  # type: ignore[arg-type]
    activation = make_activation("old")
    begin_owned(speech, activation, "old")
    stream_sentences(speech, 3, "old")
    playing, pending, ready = request_ids(tts)
    tts.succeed(playing)
    queue.start()
    tts.succeed(ready)
    speech.invalidate_activation(activation.activation_id)
    assert speech._interactions["old"].cancellation is None
    assert pending not in tts.pending
    assert tts.discarded == [(ready, f"reservation-{ready}")]
    assert len(queue.cancel_calls) == 1
    speech.invalidate_activation(activation.activation_id)
    assert len(queue.cancel_calls) == 1
    assert tts.discarded == [(ready, f"reservation-{ready}")]


def test_a19_fresh_same_character_and_stale_callback_are_isolated(
    qapp, monkeypatch: pytest.MonkeyPatch
) -> None:
    speech, tts, queue, _playing, late = _speech_with_playback_and_generator()
    old = speech._interactions["old"].ownership.activation_id
    old_plan = speech._interactions["old"].ownership.activation.plan
    fresh = ActivationAttempt(ActivationId("fresh"), old_plan)
    fresh._open_work_admission()
    bind_test_voice(fresh)
    original_cancel = queue.cancel_items

    def callback(ids: tuple[str, ...]):
        tts.succeed(late)
        begin_owned(speech, fresh, "fresh")
        stream_sentences(speech, 1, "fresh")
        return original_cancel(ids)

    monkeypatch.setattr(queue, "cancel_items", callback)
    with pytest.raises(RuntimeError, match="cleanup is still pending"):
        speech.invalidate_activation(old)
    fresh_request = request_ids(tts)[-1]
    assert speech._interactions["fresh"].status is SpeechInteractionStatus.ACTIVE
    speech.invalidate_activation(old)
    assert speech._interactions["old"].cancellation is None
    assert speech._interactions["fresh"].status is SpeechInteractionStatus.ACTIVE
    assert fresh_request in tts.pending
    tts.succeed(late)  # Duplicate old callback after owner completion.
    assert speech._interactions["old"].cancellation is None
    assert speech._interactions["fresh"].status is SpeechInteractionStatus.ACTIVE
    assert tts.discarded == [(late, f"reservation-{late}")]


def test_a19_1000_deterministic_speech_closure_lifecycles(
    qapp, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each case uses fresh exact identities and deterministic synchronous
    # callbacks. Existing A15/A17 stress covers Session and TTS barriers.
    for cycle in range(1000):
        mode = cycle % 6
        with monkeypatch.context() as scoped:
            if mode == 0:
                test_a19_no_new_work_finishes_without_repeating_substeps(qapp)
            elif mode == 4:
                test_a19_multiple_callback_created_outputs_drain_exactly_once(qapp, scoped)
            elif mode == 5:
                test_a19_discard_callback_defers_new_work_to_next_bounded_pass(qapp, scoped)
            else:
                test_a19_playback_callback_keeps_late_output_owned(
                    qapp,
                    scoped,
                    discard_failure=mode == 2,
                    reenter=mode == 3,
                )
