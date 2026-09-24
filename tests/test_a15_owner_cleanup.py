"""Exact owner cleanup retries across real Speech and Session owners."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.models.character_activation import ActivationCleanupStatus, ActivationError
from app.models.character_session import CharacterSessionState
from app.services.assistant_speech_pipeline import AssistantSpeechPipeline
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.character_activation_orchestrator import CharacterActivationOrchestrator
from app.services.character_session_manager import CharacterSessionManager
from app.services.tts_service import CancelPendingResult, TtsRuntimeRetired
from app.services.audio_playback_queue import PlaybackQueueItem, PlaybackQueueReleased

from test_assistant_speech_pipeline import (
    FakePlaybackQueue,
    FakeTtsService as SpeechTts,
    begin_owned,
    request_ids,
    stream_sentences,
)
from test_character_session import (
    FakeTtsService as SessionTts,
    activate_session,
    make_manager_environment,
    make_profile,
)
from test_character_activation_orchestrator import make_plan


class DelayedReleaseQueue(FakePlaybackQueue):
    def __init__(self) -> None:
        super().__init__()
        self.current: PlaybackQueueItem | None = None

    @property
    def pending(self) -> tuple[PlaybackQueueItem, ...]:
        return tuple(item for item in self.enqueued if item is not self.current)

    def start(self, position: int = 0) -> None:
        self.current = self.enqueued[position]
        super().start(position)

    def cancel_items(self, item_ids: tuple[str, ...]) -> tuple[PlaybackQueueItem, ...]:
        self.cancel_calls.append(item_ids)
        selected = tuple(item for item in self.enqueued if item.item_id in item_ids)
        self.enqueued = [item for item in self.enqueued if item not in selected]
        return selected

    def release_current(self) -> None:
        item = self.current
        assert item is not None
        self.current = None
        self.item_released.emit(PlaybackQueueReleased(item, None))


def test_a15_m1_mixed_partial_owner_cleanup_keeps_physical_barriers(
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
    assert session.state is CharacterSessionState.ACTIVE
    activation.voice_authority.bind_readiness(
        lambda: sessions.session_readiness(session)
    )

    speech_tts = SpeechTts()
    queue = DelayedReleaseQueue()
    speech = AssistantSpeechPipeline(  # type: ignore[arg-type]
        speech_tts, queue, ahead_chunks=3
    )
    begin_owned(speech, activation, "old")
    stream_sentences(speech, 3, "old")
    playing, pending, ready = request_ids(speech_tts)
    speech_tts.succeed(playing)
    queue.start()
    speech_tts.succeed(ready)
    playback_item_id = queue.current.item_id if queue.current else None
    assert playback_item_id is not None

    orchestrator = CharacterActivationOrchestrator(
        coordinator,
        sessions,
        speech_owner=speech,
        playback_queue=queue,
    )
    original_cancel = speech_tts.cancel_pending
    original_discard = speech_tts.discard_generated_output
    original_retire = session_tts.retire_runtime
    cancel_calls: list[tuple[str, ...]] = []
    discard_calls: list[str] = []
    retire_calls: list[tuple[int, str]] = []

    def cancel_once(ids: tuple[str, ...]) -> CancelPendingResult:
        cancel_calls.append(ids)
        if len(cancel_calls) == 1:
            raise RuntimeError("TTS cancel handoff failed")
        return original_cancel(ids)

    def discard_once(request_id: str, *, reservation_key: str) -> bool:
        discard_calls.append(request_id)
        if len(discard_calls) == 1:
            raise RuntimeError("READY discard handoff failed")
        return original_discard(request_id, reservation_key=reservation_key)

    def retire_twice(reason: str, **kwargs: object) -> bool:
        retire_calls.append((int(kwargs["worker_generation"]), str(kwargs["character_session_id"])))
        if len(retire_calls) <= 2:
            raise RuntimeError("Runtime handoff failed")
        return original_retire(reason, **kwargs)

    monkeypatch.setattr(speech_tts, "cancel_pending", cancel_once)
    monkeypatch.setattr(speech_tts, "discard_generated_output", discard_once)
    monkeypatch.setattr(session_tts, "retire_runtime", retire_twice)

    assert coordinator.begin_shutdown()
    obligation = orchestrator._cleanup_obligations[activation.activation_id]
    assert obligation.speech_state.value == "pending"
    assert not obligation.close_requested
    assert cancel_calls == [(pending,)]
    assert retire_calls == [(1, session.character_session_id)]
    assert session.state is CharacterSessionState.CLOSING
    assert not session.retirement_handoff_complete

    assert not orchestrator.drive_shutdown_cleanup()
    assert obligation.speech_state.value == "pending"
    assert not obligation.close_requested
    assert cancel_calls == [(pending,), (pending,)]
    assert discard_calls == [ready]
    assert retire_calls == [(1, session.character_session_id)] * 2
    assert queue.cancel_calls == []

    assert not orchestrator.drive_shutdown_cleanup()
    assert obligation.speech_state.value == "complete"
    assert obligation.close_requested
    assert cancel_calls == [(pending,), (pending,)]
    assert discard_calls == [ready, ready]
    assert speech_tts.discarded == [(ready, f"reservation-{ready}")]
    assert queue.cancel_calls == [(playback_item_id,)]
    assert len(session_tts.retire_calls) == 1
    assert session.retirement_handoff_complete
    assert not session.runtime_retirement_complete
    assert orchestrator.cleanup_obligation_count == 1
    assert obligation.playback_state.value == "pending"

    session_tts.runtime_retired.emit(
        TtsRuntimeRetired(1, session.character_session_id, "app_shutting_down")
    )
    assert session.runtime_retirement_complete
    assert orchestrator.cleanup_obligation_count == 1
    queue.release_current()
    assert orchestrator.drive_shutdown_cleanup()
    assert orchestrator.cleanup_obligation_count == 0
    assert speech._interactions["old"].cancellation is None


def test_a15_1000_partial_owner_failure_lifecycles(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(50, logger="app.services.character_activation_orchestrator")
    monkeypatch.setattr(
        "app.services.assistant_speech_pipeline.log_chat_timing",
        lambda *_args, **_kwargs: None,
    )
    _template_tts, template_manager = make_manager_environment(tmp_path)
    voice_profiles = template_manager._voice_profiles

    for cycle in range(1000):
        session_tts = SessionTts()
        sessions = CharacterSessionManager(
            session_tts,
            voice_profile_loader=voice_profiles,
        )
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
        speech = AssistantSpeechPipeline(  # type: ignore[arg-type]
            speech_tts, queue, ahead_chunks=3
        )
        begin_owned(speech, activation, "old")
        pattern = cycle % 4
        count = 3 if pattern == 3 else 2 if pattern == 1 else 1
        stream_sentences(speech, count, "old")
        ids = request_ids(speech_tts)
        ready_id: str | None = None
        if pattern == 1:
            ready_id = ids[1]
            speech_tts.succeed(ready_id)
        elif pattern == 2:
            speech_tts.succeed(ids[0])
            queue.start()
        elif pattern == 3:
            speech_tts.succeed(ids[0])
            queue.start()
            ready_id = ids[2]
            speech_tts.succeed(ready_id)

        orchestrator = CharacterActivationOrchestrator(
            coordinator,
            sessions,
            speech_owner=speech,
            playback_queue=queue,
        )
        original_cancel = speech_tts.cancel_pending
        original_discard = speech_tts.discard_generated_output
        original_playback_cancel = queue.cancel_items
        original_retire = session_tts.retire_runtime
        cancel_attempts = 0
        discard_attempts = 0
        playback_attempts = 0
        retirement_attempts = 0
        retirement_failures = cycle % 3 + 1
        nested_drives = 0

        def controlled_cancel(request_ids: tuple[str, ...]) -> CancelPendingResult:
            nonlocal cancel_attempts
            cancel_attempts += 1
            if pattern in {0, 3} and cancel_attempts == 1:
                raise RuntimeError("transient TTS cancel")
            return original_cancel(request_ids)

        def controlled_discard(request_id: str, *, reservation_key: str) -> bool:
            nonlocal discard_attempts
            discard_attempts += 1
            if pattern in {1, 3} and discard_attempts == 1:
                raise RuntimeError("transient READY discard")
            return original_discard(request_id, reservation_key=reservation_key)

        def controlled_playback_cancel(
            item_ids: tuple[str, ...],
        ) -> tuple[PlaybackQueueItem, ...]:
            nonlocal playback_attempts
            playback_attempts += 1
            if pattern in {2, 3} and playback_attempts == 1:
                raise RuntimeError("transient playback cancellation")
            return original_playback_cancel(item_ids)

        def controlled_retire(reason: str, **kwargs: object) -> bool:
            nonlocal retirement_attempts, nested_drives
            retirement_attempts += 1
            assert kwargs["worker_generation"] == 1
            assert kwargs["character_session_id"] == session.character_session_id
            if retirement_attempts == 1 and cycle % 7 == 0:
                nested_drives += 1
                orchestrator.drive_shutdown_cleanup()
            if retirement_attempts <= retirement_failures:
                raise RuntimeError("transient Runtime retirement handoff")
            return original_retire(reason, **kwargs)

        speech_tts.cancel_pending = controlled_cancel  # type: ignore[method-assign]
        speech_tts.discard_generated_output = controlled_discard  # type: ignore[method-assign]
        queue.cancel_items = controlled_playback_cancel  # type: ignore[method-assign]
        session_tts.retire_runtime = controlled_retire  # type: ignore[method-assign]

        mode = cycle % 4
        if mode == 1:
            orchestrator.activate(make_plan("b", text_only=True))
        elif mode == 2:
            orchestrator.reactivate(make_plan("a", text_only=True))
        elif mode == 3:
            assert coordinator.report_failure(
                activation,
                ActivationError("stress_failure", "stress", "transient", "stress"),
                cleanup_status=ActivationCleanupStatus.PENDING,
            )
        assert coordinator.begin_shutdown()
        maximum_obligations = orchestrator.cleanup_obligation_count
        for _ in range(8):
            maximum_obligations = max(maximum_obligations, orchestrator.cleanup_obligation_count)
            orchestrator.drive_shutdown_cleanup()
            if (
                speech._interactions["old"].cancellation is None
                and session.retirement_handoff_complete
            ):
                break

        assert speech._interactions["old"].cancellation is None, cycle
        assert session.retirement_handoff_complete, cycle
        assert not session.runtime_retirement_complete, cycle
        assert len(session_tts.retire_calls) == 1, cycle
        assert retirement_attempts == retirement_failures + 1, cycle
        assert cancel_attempts == (2 if pattern in {0, 3} else 1 if pattern == 1 else 0), cycle
        assert discard_attempts == (2 if ready_id is not None else 0), cycle
        assert len(speech_tts.discarded) == (1 if ready_id is not None else 0), cycle
        assert playback_attempts == (2 if pattern in {2, 3} else 0), cycle
        assert len(queue.cancel_calls) == (1 if queue.current is not None else 0), cycle
        assert nested_drives == (1 if cycle % 7 == 0 else 0), cycle
        assert maximum_obligations <= 2, cycle
        assert orchestrator.cleanup_obligation_count >= 1, cycle

        session_tts.runtime_retired.emit(
            TtsRuntimeRetired(1, session.character_session_id, "app_shutting_down")
        )
        if queue.current is not None:
            queue.release_current()
        assert orchestrator.drive_shutdown_cleanup(), cycle
        assert orchestrator.cleanup_obligation_count == 0, cycle
        assert not speech._live_requests, cycle
        assert not speech._submissions, cycle
        assert not speech._playback_items, cycle
        assert session.state is CharacterSessionState.CLOSED, cycle
        assert session.runtime_retirement_complete, cycle
