"""Exact cleanup responsibility across late callbacks and owner reentry."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.models.character_session import CharacterSessionState
from app.services.audio_playback_queue import PlaybackQueueItem
from app.services.assistant_speech_pipeline import (
    AssistantSpeechPipeline,
    SpeechInteractionStatus,
)
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.character_activation_orchestrator import CharacterActivationOrchestrator
from app.services.character_session_manager import CloseRequestResult
from app.services.tts_service import (
    CancelPendingResult,
    TtsOutputCleanupReceipt,
    TtsRuntimeRetired,
)

from test_a15_owner_cleanup import DelayedReleaseQueue
from test_assistant_speech_pipeline import (
    FakeTtsService as SpeechTts,
    begin_owned,
    make_activation,
    make_pipeline,
    request_ids,
    stream_sentences,
)
from test_character_session import (
    activate_session,
    make_manager_environment,
    make_profile,
)
from test_character_activation_orchestrator import make_plan


def test_a17_s1_late_output_is_registered_before_failed_discard(
    qapp, monkeypatch: pytest.MonkeyPatch,
) -> None:
    speech, tts, _queue = make_pipeline(ahead_chunks=1)
    activation = make_activation("old")
    begin_owned(speech, activation, "old")
    stream_sentences(speech, 1, "old")
    request_id = request_ids(tts)[0]
    original_cancel = tts.cancel_pending
    original_discard = tts.discard_generated_output
    cancel_attempts = 0
    discard_attempts = 0

    def cancel_once(ids: tuple[str, ...]) -> CancelPendingResult:
        nonlocal cancel_attempts
        cancel_attempts += 1
        if cancel_attempts == 1:
            raise RuntimeError("cancel failed")
        return original_cancel(ids)

    def discard_once(request_id: str, *, reservation_key: str) -> bool:
        nonlocal discard_attempts
        discard_attempts += 1
        if discard_attempts == 1:
            return False
        return original_discard(request_id, reservation_key=reservation_key)

    monkeypatch.setattr(tts, "cancel_pending", cancel_once)
    monkeypatch.setattr(tts, "discard_generated_output", discard_once)
    with pytest.raises(RuntimeError, match="cancel failed"):
        speech.invalidate_activation(activation.activation_id)
    tts.succeed(request_id)
    interaction = speech._interactions["old"]
    assert interaction.status is SpeechInteractionStatus.CANCELLED
    assert interaction.cancellation is not None
    assert tuple(interaction.cancellation.ready_outputs) == (
        (request_id, f"reservation-{request_id}", tts.identities[request_id]),
    )
    assert discard_attempts == 1
    assert tts.discarded == []

    speech.invalidate_activation(activation.activation_id)
    assert interaction.cancellation is None
    assert discard_attempts == 2
    assert tts.discarded == [(request_id, f"reservation-{request_id}")]


def test_a17_s2_reentrant_late_success_keeps_exact_retry(
    qapp, monkeypatch: pytest.MonkeyPatch,
) -> None:
    speech, tts, _queue = make_pipeline(ahead_chunks=1)
    activation = make_activation("old")
    begin_owned(speech, activation, "old")
    stream_sentences(speech, 1, "old")
    request_id = request_ids(tts)[0]
    original_cancel = tts.cancel_pending
    original_discard = tts.discard_generated_output
    discard_attempts = 0
    nested: list[bool] = []

    def cancel_with_late_success(ids: tuple[str, ...]) -> CancelPendingResult:
        tts.succeed(request_id)
        operation = speech._interactions["old"].cancellation
        nested.append(bool(operation and operation.ready_outputs))
        speech.shutdown()
        return original_cancel(ids)

    def discard_once(request_id: str, *, reservation_key: str) -> bool:
        nonlocal discard_attempts
        discard_attempts += 1
        if discard_attempts == 1:
            return False
        return original_discard(request_id, reservation_key=reservation_key)

    monkeypatch.setattr(tts, "cancel_pending", cancel_with_late_success)
    monkeypatch.setattr(tts, "discard_generated_output", discard_once)
    with pytest.raises(RuntimeError, match="discard was not accepted"):
        speech.invalidate_activation(activation.activation_id)
    assert nested == [True]
    assert speech._interactions["old"].cancellation is not None
    assert discard_attempts == 1
    speech.invalidate_activation(activation.activation_id)
    assert speech._interactions["old"].cancellation is None
    assert discard_attempts == 2


def test_a17_active_generator_cannot_settle_before_late_output_decision(
    qapp, monkeypatch: pytest.MonkeyPatch,
) -> None:
    speech, tts, _queue = make_pipeline(ahead_chunks=1)
    activation = make_activation("old")
    begin_owned(speech, activation, "old")
    stream_sentences(speech, 1, "old")
    request_id = request_ids(tts)[0]
    tts.pending.remove(request_id)
    tts.active_id = request_id
    with pytest.raises(RuntimeError, match="generation result is still pending"):
        speech.invalidate_activation(activation.activation_id)
    interaction = speech._interactions["old"]
    assert interaction.cancellation is not None
    original_discard = tts.discard_generated_output
    calls = 0

    def fail_once(request_id: str, *, reservation_key: str) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            return False
        return original_discard(request_id, reservation_key=reservation_key)

    monkeypatch.setattr(tts, "discard_generated_output", fail_once)
    tts.succeed(request_id)
    assert interaction.cancellation is not None
    assert len(interaction.cancellation.ready_outputs) == 1
    speech.invalidate_activation(activation.activation_id)
    assert interaction.cancellation is None
    assert calls == 2


@pytest.mark.parametrize("outer_succeeds", [False, True])
def test_a17_se_reentrant_close_never_reports_inflight_as_accepted(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outer_succeeds: bool,
) -> None:
    tts, manager = make_manager_environment(tmp_path)
    session = manager.start_session(make_profile("a", "voice-a"))
    activate_session(tts, session)
    original_retire = tts.retire_runtime
    nested: list[CloseRequestResult] = []
    calls = 0

    def retire(reason: str, **kwargs: object) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            nested.extend(manager.close_session(session) for _ in range(5))
            assert not session.retirement_handoff_complete
            if not outer_succeeds:
                raise RuntimeError("handoff failed")
        return original_retire(reason, **kwargs)

    monkeypatch.setattr(tts, "retire_runtime", retire)
    if outer_succeeds:
        assert manager.close_session(session) is CloseRequestResult.ACCEPTED
    else:
        with pytest.raises(RuntimeError, match="handoff failed"):
            manager.close_session(session)
    assert nested == [CloseRequestResult.IN_PROGRESS] * 5
    assert session.retirement_handoff_complete is outer_succeeds
    assert not session.runtime_retirement_complete
    assert manager.close_session(session) is CloseRequestResult.ALREADY_CLOSING
    assert calls == (1 if outer_succeeds else 2)
    assert len(tts.retire_calls) == 1


@pytest.mark.parametrize("outer_succeeds", [False, True])
def test_a17_se1_se2_orchestrator_waits_for_direct_close_acceptance(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outer_succeeds: bool,
) -> None:
    tts, sessions = make_manager_environment(tmp_path)
    plan = sessions.resolve_activation(make_profile("a", "voice-a"))
    coordinator = CharacterActivationCoordinator()
    accepted = coordinator.accept(plan)
    assert accepted.attempt is not None
    activation = accepted.attempt
    assert coordinator.commit(activation).outcome.value == "committed"
    session = sessions.reserve_session(plan)
    sessions.begin_session(session)
    activate_session(tts, session)
    orchestrator = CharacterActivationOrchestrator(coordinator, sessions)
    original_retire = tts.retire_runtime
    calls = 0

    def reenter_then_fail(reason: str, **kwargs: object) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            assert coordinator.begin_shutdown()
            obligation = orchestrator._cleanup_obligations[activation.activation_id]
            assert not obligation.close_requested
            if not outer_succeeds:
                raise RuntimeError("outer handoff failed")
        return original_retire(reason, **kwargs)

    monkeypatch.setattr(tts, "retire_runtime", reenter_then_fail)
    if outer_succeeds:
        assert sessions.close_session(session) is CloseRequestResult.ACCEPTED
    else:
        with pytest.raises(RuntimeError, match="outer handoff failed"):
            sessions.close_session(session)
    obligation = orchestrator._cleanup_obligations[activation.activation_id]
    assert not obligation.close_requested
    assert session.retirement_handoff_complete is outer_succeeds
    assert calls == 1
    assert not orchestrator.drive_shutdown_cleanup()
    assert obligation.close_requested
    assert session.retirement_handoff_complete
    assert not session.runtime_retirement_complete
    assert calls == (1 if outer_succeeds else 2)
    assert len(tts.retire_calls) == 1
    tts.runtime_retired.emit(TtsRuntimeRetired(1, session.character_session_id, "app_shutting_down"))
    assert orchestrator.drive_shutdown_cleanup()
    assert orchestrator.cleanup_obligation_count == 0


def test_a17_m1_late_receipt_reentry_and_physical_barriers(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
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
    playing_item: PlaybackQueueItem = queue.current
    receipt = TtsOutputCleanupReceipt(speech_tts.identities[late])
    receipts = {speech_tts.identities[late]: receipt}
    monkeypatch.setattr(speech_tts, "output_cleanup_receipt", receipts.get, raising=False)
    original_cancel = speech_tts.cancel_pending
    original_retire = session_tts.retire_runtime
    cancel_calls = 0
    discard_calls = 0
    retire_calls = 0

    def cancel_once(ids: tuple[str, ...]) -> CancelPendingResult:
        nonlocal cancel_calls
        cancel_calls += 1
        if cancel_calls == 1:
            raise RuntimeError("cancel handoff failed")
        return original_cancel(ids)

    def discard_before_acceptance(request_id: str, *, reservation_key: str) -> bool:
        nonlocal discard_calls
        discard_calls += 1
        assert request_id == late
        assert reservation_key == speech_tts.identities[late].reservation_key
        return False

    orchestrator = CharacterActivationOrchestrator(
        coordinator, sessions, speech_owner=speech, playback_queue=queue
    )

    def retire_with_reentry(reason: str, **kwargs: object) -> bool:
        nonlocal retire_calls
        retire_calls += 1
        if retire_calls == 1:
            assert coordinator.begin_shutdown()
            assert not orchestrator._cleanup_obligations[activation.activation_id].close_requested
            raise RuntimeError("retirement handoff failed")
        return original_retire(reason, **kwargs)

    monkeypatch.setattr(speech_tts, "cancel_pending", cancel_once)
    monkeypatch.setattr(speech_tts, "discard_generated_output", discard_before_acceptance)
    monkeypatch.setattr(session_tts, "retire_runtime", retire_with_reentry)
    with pytest.raises(RuntimeError, match="retirement handoff failed"):
        sessions.close_session(session)
    obligation = orchestrator._cleanup_obligations[activation.activation_id]
    assert obligation.speech_state.value == "pending"
    assert not obligation.close_requested
    speech_tts.succeed(late)
    interaction = speech._interactions["old"]
    assert interaction.cancellation is not None
    assert len(interaction.cancellation.ready_outputs) == 1
    assert discard_calls == 1
    assert obligation.speech_state.value == "pending"

    # TTS independently finishes the exact cleanup before Speech retries.
    receipt._complete()
    receipts.clear()
    assert not orchestrator.drive_shutdown_cleanup()
    assert obligation.speech_state.value == "complete"
    assert obligation.close_requested
    assert discard_calls == 1
    assert retire_calls == 2
    assert len(session_tts.retire_calls) == 1
    assert queue.current is playing_item
    assert orchestrator.cleanup_obligation_count == 1
    assert not session.runtime_retirement_complete
    session_tts.runtime_retired.emit(
        TtsRuntimeRetired(1, session.character_session_id, "app_shutting_down")
    )
    assert session.state is CharacterSessionState.CLOSED
    assert orchestrator.cleanup_obligation_count == 1
    queue.release_current()
    assert orchestrator.drive_shutdown_cleanup()
    assert orchestrator.cleanup_obligation_count == 0
    assert session.runtime_retirement_complete
    assert not session._retirement_handoff_in_flight
    assert speech._interactions["old"].cancellation is None
    assert speech.live_request_index_count == 0
    assert speech.live_submission_index_count == 0
    assert speech.live_playback_index_count == 0
    assert not speech._physical_tts_requests


def test_a17_switch_reentry_stays_at_close_stage_until_handoff_accepted(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tts, sessions = make_manager_environment(tmp_path)
    plan = sessions.resolve_activation(make_profile("a", "voice-a"))
    coordinator = CharacterActivationCoordinator()
    accepted = coordinator.accept(plan)
    assert accepted.attempt is not None
    activation = accepted.attempt
    assert coordinator.commit(activation).outcome.value == "committed"
    session = sessions.reserve_session(plan)
    sessions.begin_session(session)
    activate_session(tts, session)
    orchestrator = CharacterActivationOrchestrator(coordinator, sessions)
    original_retire = tts.retire_runtime
    calls = 0

    def retire_with_switch(reason: str, **kwargs: object) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            orchestrator.activate(make_plan("b", text_only=True))
            assert orchestrator.operation is not None
            assert orchestrator.operation.stage.value == "closing_old_session"
            assert not orchestrator._cleanup_obligations[activation.activation_id].close_requested
            raise RuntimeError("outer handoff failed")
        return original_retire(reason, **kwargs)

    monkeypatch.setattr(tts, "retire_runtime", retire_with_switch)
    with pytest.raises(RuntimeError, match="outer handoff failed"):
        sessions.close_session(session)
    assert orchestrator.operation is not None
    assert orchestrator.operation.stage.value == "closing_old_session"
    orchestrator._request_advance()
    assert calls == 2
    assert session.retirement_handoff_complete
    assert len(tts.retire_calls) == 1


def test_a17_1000_deterministic_owner_handoff_lifecycles(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog,
) -> None:
    caplog.set_level(50, logger="app.services.character_activation_orchestrator")
    monkeypatch.setattr(
        "app.services.assistant_speech_pipeline.log_chat_timing",
        lambda *_args, **_kwargs: None,
    )
    for cycle in range(1000):
        mode = cycle % 5
        cycle_path = tmp_path / f"cycle-{cycle}"
        if mode in {0, 3, 4}:
            cycle_path.mkdir()
        with monkeypatch.context() as scoped:
            if mode == 0:
                test_a17_m1_late_receipt_reentry_and_physical_barriers(
                    qapp, cycle_path, scoped
                )
            elif mode == 1:
                test_a17_s1_late_output_is_registered_before_failed_discard(
                    qapp, scoped
                )
            elif mode == 2:
                test_a17_s2_reentrant_late_success_keeps_exact_retry(
                    qapp, scoped
                )
            else:
                test_a17_se_reentrant_close_never_reports_inflight_as_accepted(
                    qapp, cycle_path, scoped, outer_succeeds=mode == 4
                )
