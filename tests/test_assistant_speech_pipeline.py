from __future__ import annotations

from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest

from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication

from app.models.character_activation import (
    ActivationCleanupStatus,
    ActivationError,
    ActivationId,
    CharacterActivationPlan,
)
from app.models.voice_profile import ResolvedNeutralVoiceProfile, ResolvedVoiceProfile
from app.models.character_profile import CharacterProfile, VoiceConfig
from app.services.activation_owned_chat import ActivationOwnedChatRequest
from app.services.activation_owned_chat import ActivationOwnedChatRequestRegistry
from app.services.assistant_speech_pipeline import (
    AssistantSpeechPipeline,
    SpeechChunkStatus,
    SpeechInteractionStatus,
)
from app.services.character_activation_coordinator import (
    ActivationAttempt,
    CharacterActivationCoordinator,
)
from app.services.audio_playback_queue import (
    AudioPlaybackQueue,
    PlaybackQueueItem,
    PlaybackQueueReleased,
    PlaybackQueueStarted,
    PlaybackQueueTerminal,
)
from app.services.audio_player import AudioPlayer
from app.services.streaming_text_chunker import StreamingTextChunker
from app.services.speech_playback_ownership import (
    PlaybackOwnership,
    SpeechInteractionOwnership,
)
from app.services.tts_service import (
    ActivationOwnedTtsRequestContext,
    CancelPendingResult,
    TtsAcceptedRequestIdentity,
    TtsCancellation,
    TtsFailure,
    TtsGenerationResult,
)


SENTENCES = (
    "これは一番目に読み上げる十分に長い文章です。",
    "これは二番目に読み上げる十分に長い文章です。",
    "これは三番目に読み上げる十分に長い文章です。",
    "これは四番目に読み上げる十分に長い文章です。",
)


class FakeTtsService(QObject):
    generation_succeeded = Signal(object)
    generation_failed = Signal(object)
    generation_cancelled = Signal(object)
    generation_request_accepted = Signal(object)
    request_physically_completed = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[dict[str, object]] = []
        self.pending: list[str] = []
        self.identities: dict[str, TtsAcceptedRequestIdentity] = {}
        self.active_id: str | None = None
        self.sync_failure: TtsFailure | None = None
        self.on_generate: object | None = None
        self.referenced: list[tuple[str, Path]] = []
        self.released: list[Path] = []
        self.discarded: list[tuple[str, str]] = []
        self.reference_result = True
        self.on_reference: object | None = None
        self._closing = False

    @property
    def is_closing(self) -> bool:
        return self._closing

    def shutdown(self) -> None:
        self._closing = True

    def generate(
        self,
        text: str,
        reference_audio: Path,
        settings: object,
        *,
        request_id: str,
        activation_context: object | None = None,
        character_session_id: str | None = None,
        worker_generation: int | None = None,
        runtime_generation: str | None = None,
    ) -> str:
        self.requests.append(
            {
                "text": text,
                "reference_audio": reference_audio,
                "settings": dict(settings),
                "request_id": request_id,
            }
        )
        if self.sync_failure is not None:
            self.generation_failed.emit(
                TtsFailure(request_id, self.sync_failure.code, self.sync_failure.message)
            )
            return request_id
        identity = TtsAcceptedRequestIdentity(
            request_id,
            f"reservation-{request_id}",
        )
        self.identities[request_id] = identity
        self.pending.append(request_id)
        self.generation_request_accepted.emit(identity)
        if callable(self.on_generate):
            self.on_generate(request_id)
        return request_id

    def cancel_pending(self, request_ids: tuple[str, ...]) -> CancelPendingResult:
        removed = tuple(request_id for request_id in request_ids if request_id in self.pending)
        self.pending = [request_id for request_id in self.pending if request_id not in removed]
        for request_id in removed:
            identity = self.identities[request_id]
            self.generation_cancelled.emit(
                TtsCancellation(
                    request_id,
                    "pending_cancelled",
                    accepted_request=identity,
                )
            )
            self.request_physically_completed.emit(identity)
        active = tuple(
            request_id for request_id in request_ids if request_id == self.active_id
        )
        return CancelPendingResult(
            removed,
            active,
            tuple(
                request_id
                for request_id in request_ids
                if request_id not in removed and request_id not in active
            ),
        )

    def succeed(self, request_id: str, path: Path | None = None) -> TtsGenerationResult:
        self.pending = [candidate for candidate in self.pending if candidate != request_id]
        if self.active_id == request_id:
            self.active_id = None
        result = TtsGenerationResult(
            request_id,
            path or Path(f"{request_id}.wav"),
            1,
            0.1,
            self.identities[request_id].reservation_key,
        )
        self.generation_succeeded.emit(result)
        self.request_physically_completed.emit(self.identities[request_id])
        return result

    def fail(
        self,
        request_id: str,
        code: str = "generation_failed",
        *,
        physically_complete: bool = True,
    ) -> None:
        self.pending = [candidate for candidate in self.pending if candidate != request_id]
        if self.active_id == request_id:
            self.active_id = None
        self.generation_failed.emit(
            TtsFailure(
                request_id,
                code,
                "fake failure",
                accepted_request=self.identities[request_id],
            )
        )
        if physically_complete:
            self.complete_physically(request_id)

    def complete_physically(self, request_id: str) -> None:
        self.request_physically_completed.emit(self.identities[request_id])

    def reference_generated_output(self, request_id: str, path: Path) -> bool:
        self.referenced.append((request_id, path))
        if callable(self.on_reference):
            self.on_reference(request_id, path)
        return self.reference_result

    def release_generated_output(self, path: Path) -> bool:
        self.released.append(path)
        return True

    def discard_generated_output(self, request_id: str, *, reservation_key: str) -> bool:
        self.discarded.append((request_id, reservation_key))
        return True


class FakePlaybackQueue(QObject):
    item_started = Signal(object)
    item_released = Signal(object)
    item_terminal = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.enqueued: list[PlaybackQueueItem] = []
        self.clear_calls = 0
        self.cancel_calls: list[tuple[str, ...]] = []

    def enqueue(
        self,
        path: Path,
        *,
        item_id: str,
        artifact_ownership: object | None = None,
        start_authorized: object | None = None,
    ) -> str:
        self.enqueued.append(
            PlaybackQueueItem(
                item_id,
                path.resolve(strict=False),
                artifact_ownership,  # type: ignore[arg-type]
                start_authorized,  # type: ignore[arg-type]
            )
        )
        return item_id

    def clear_and_stop(self) -> None:
        self.clear_calls += 1
        queued = tuple(self.enqueued)
        self.enqueued.clear()
        for item in queued:
            self.item_terminal.emit(
                PlaybackQueueTerminal(item, None, "cancelled", "queue_cleared")
            )

    def cancel_items(self, item_ids: tuple[str, ...]) -> tuple[PlaybackQueueItem, ...]:
        requested = frozenset(dict.fromkeys(item_ids))
        self.cancel_calls.append(tuple(item_ids))
        removed = tuple(
            item for item in self.enqueued if item.item_id in requested
        )
        self.enqueued = [
            item for item in self.enqueued if item.item_id not in requested
        ]
        for item in removed:
            self.item_terminal.emit(
                PlaybackQueueTerminal(item, None, "cancelled", "item_cancelled")
            )
        return removed

    def start(self, position: int = 0) -> None:
        item = self.enqueued[position]
        playback_id = f"play-{item.item_id}"
        ownership = (
            PlaybackOwnership(item.artifact_ownership, item.item_id, playback_id)
            if item.artifact_ownership is not None
            else None
        )
        self.item_started.emit(PlaybackQueueStarted(item, playback_id, ownership))

    def finish(
        self,
        position: int = 0,
        outcome: str = "completed",
        *,
        completed_at: float | None = None,
    ) -> None:
        item = self.enqueued.pop(position)
        playback_id = f"play-{item.item_id}"
        ownership = (
            PlaybackOwnership(item.artifact_ownership, item.item_id, playback_id)
            if item.artifact_ownership is not None
            else None
        )
        self.item_released.emit(
            PlaybackQueueReleased(item, playback_id, ownership)
        )
        self.item_terminal.emit(
            PlaybackQueueTerminal(
                item,
                playback_id,
                outcome,
                "playback broke" if outcome == "failed" else None,
                completed_at,
                ownership,
            )
        )


def make_pipeline(**limits: int) -> tuple[AssistantSpeechPipeline, FakeTtsService, FakePlaybackQueue]:
    tts = FakeTtsService()
    queue = FakePlaybackQueue()
    pipeline = AssistantSpeechPipeline(  # type: ignore[arg-type]
        tts, queue, **limits  # type: ignore[arg-type]
    )
    return pipeline, tts, queue


def begin(pipeline: AssistantSpeechPipeline, interaction_id: str = "A") -> None:
    pipeline._begin_legacy_interaction(
        interaction_id,
        reference_audio=Path("voice-a.wav"),
        settings={"seed": 1},
    )


def stream_sentences(
    pipeline: AssistantSpeechPipeline,
    count: int,
    interaction_id: str = "A",
) -> str:
    text = "".join(SENTENCES[:count])
    pipeline.feed_delta(interaction_id, text)
    pipeline.finish_interaction(interaction_id, text)
    return text


def request_ids(tts: FakeTtsService) -> list[str]:
    return [str(request["request_id"]) for request in tts.requests]


def physical_request_ids(pipeline: AssistantSpeechPipeline) -> set[str]:
    return {
        identity.request_id for identity in pipeline._physical_tts_requests
    }


def make_activation(name: str) -> ActivationAttempt:
    activation = ActivationAttempt(
        ActivationId(name),
        CharacterActivationPlan(
            character_id=name,
            display_name=name,
            instructions=f"instructions-{name}",
            voice_profile=ResolvedVoiceProfile(
                voice_profile_id=f"voice-{name}",
                revision=1,
                neutral=ResolvedNeutralVoiceProfile(
                    reference_audio=Path(f"voice-{name}.wav"),
                    preprocessing={},
                    backend_options={},
                ),
            ),
            character_lora=None,
        ),
    )
    activation._open_work_admission()
    activation.voice_authority.bind_readiness(lambda: True)
    return activation


def voice_plan(name: str, instructions: str = "instructions") -> CharacterActivationPlan:
    return CharacterActivationPlan(
        name,
        name.upper(),
        instructions,
        ResolvedVoiceProfile(
            f"voice-{name}",
            1,
            ResolvedNeutralVoiceProfile(Path(f"voice-{name}.wav"), {}, {}),
        ),
        None,
    )


def bind_test_voice(attempt: ActivationAttempt) -> None:
    attempt.voice_authority.bind_readiness(lambda: True)
    publish_test_readiness(attempt)


def publish_test_readiness(attempt: ActivationAttempt) -> None:
    """Give isolated Speech fixtures an explicit published source/Session."""

    gate = attempt.voice_authority._start_gate
    if gate is None:
        return

    class Session:
        def initialization_current(self) -> bool:
            return True  # Legacy fixture has no prepared-startup deadline.

        def __init__(self) -> None:
            self.character_session_id = f"fixture-{attempt.activation_id.value}"
            self.worker_generation = 1
            self.runtime_generation = "fixture-runtime"
            self.state = SimpleNamespace(value="initializing")
            self.neutral_binding = None

        def activate(self, binding) -> None:
            self.neutral_binding = binding
            self.state = SimpleNamespace(value="active")

    session = Session()
    binding = SimpleNamespace(
        worker_generation=1,
        runtime_generation="fixture-runtime",
        character_session_id=session.character_session_id,
        prepared_voice_id=f"fixture-voice-{attempt.activation_id.value}",
        reference_revision="fixture-reference",
    )
    gate.attach_session_source()
    gate.bind_session(session)
    gate.publish_realization(binding, 1)
    assert gate.publish_ready(attempt, session, binding) is not None


def committed_voice(
    coordinator: CharacterActivationCoordinator, name: str
) -> ActivationAttempt:
    attempt = coordinator.reactivate(voice_plan(name)).attempt
    assert attempt is not None
    bind_test_voice(attempt)
    assert coordinator.commit(attempt).outcome.value == "committed"
    return attempt


def begin_owned(
    pipeline: AssistantSpeechPipeline,
    activation: ActivationAttempt,
    interaction_id: str,
) -> ActivationOwnedChatRequest:
    chat_request = registered_request(activation, interaction_id)
    assert pipeline.begin_interaction(
        interaction_id,
        chat_request=chat_request,
        reference_audio=Path(f"voice-{activation.plan.character_id}.wav"),
    )
    return chat_request


def registered_request(
    activation: ActivationAttempt,
    request_id: str,
) -> ActivationOwnedChatRequest:
    """Give older Speech-only fixtures a real exact registration."""

    class FixtureCoordinator:
        def can_start_work(self, candidate: ActivationAttempt) -> bool:
            return candidate is activation and candidate.has_authority

    registry = ActivationOwnedChatRequestRegistry(FixtureCoordinator())  # type: ignore[arg-type]
    request = registry.accept(activation, request_id=request_id)
    assert request is not None and registry.is_authoritative(request)
    return request


def test_e4_direct_backend_text_only_keeps_chat_but_denies_speech(
    qapp: QApplication,
) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    attempt = coordinator.accept(
        CharacterActivationPlan("a", "A", "instructions", None, None)
    ).attempt
    assert attempt is not None
    assert coordinator.commit(attempt).outcome.value == "committed"
    assert coordinator.can_start_work(attempt)
    request = ActivationOwnedChatRequest("text-only", attempt)
    pipeline, tts, _queue = make_pipeline()
    pipeline._activation_authorized = coordinator.can_start_work

    assert not pipeline.begin_interaction(
        request.request_id,
        chat_request=request,
        reference_audio=Path("configured-static-voice.wav"),
    )
    stream_sentences(pipeline, 1, request.request_id)
    assert tts.requests == []


def test_e4_03_unbound_and_04_voice_pending_are_denied(qapp: QApplication) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    pipeline, tts, _queue = make_pipeline()
    pipeline._activation_authorized = coordinator.can_start_work
    assert not pipeline.begin_interaction(
        "no-bound-request", chat_request=None, reference_audio=Path("voice.wav")
    )
    unbound = ActivationOwnedChatRequest("unbound", make_activation("orphan"))
    assert not pipeline.begin_interaction(
        "unbound", chat_request=unbound, reference_audio=Path("voice.wav")
    )
    attempt = coordinator.reactivate(voice_plan("a")).attempt
    assert attempt is not None
    ready = [False]
    attempt.voice_authority.bind_readiness(lambda: ready[0])
    assert coordinator.commit(attempt).outcome.value == "committed"
    assert not coordinator.can_start_speech(attempt)
    assert not pipeline.begin_interaction(
        "pending",
        chat_request=ActivationOwnedChatRequest("pending", attempt),
        reference_audio=Path("voice.wav"),
    )
    assert tts.requests == []


def test_e4_02_static_voice_profile_does_not_grant_text_plan_speech(
    qapp: QApplication,
) -> None:
    del qapp
    profile = CharacterProfile(
        character_id="a",
        display_name="A",
        first_person="I",
        personality=[],
        speaking_style=[],
        relationship="partner",
        response_rules=[],
        voice=VoiceConfig(True, "assets/private/a.wav", {"seed": 1}),
    )
    coordinator = CharacterActivationCoordinator()
    attempt = coordinator.accept(
        CharacterActivationPlan.from_resolved_profile(profile, voice_profile=None)
    ).attempt
    assert attempt is not None
    assert coordinator.commit(attempt).outcome.value == "committed"
    pipeline, tts, _queue = make_pipeline()
    pipeline._activation_authorized = coordinator.can_start_work
    assert not pipeline.begin_interaction(
        "static-profile",
        chat_request=ActivationOwnedChatRequest("static-profile", attempt),
        reference_audio=Path(profile.voice.reference_audio),
    )
    assert tts.requests == []


def test_e4_05_06_07_08_ready_and_same_character_switches(qapp: QApplication) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    pipeline, tts, _queue = make_pipeline()
    pipeline._activation_authorized = coordinator.can_start_work
    text = coordinator.reactivate(
        CharacterActivationPlan("a", "A", "text", None, None)
    ).attempt
    assert text is not None
    assert coordinator.commit(text).outcome.value == "committed"
    text_chat = registry.accept(text, request_id="text-chat")
    assert text_chat is not None and registry.is_authoritative(text_chat)
    assert not pipeline.begin_interaction(
        "text-chat", chat_request=text_chat, reference_audio=Path("voice.wav")
    )
    voice = committed_voice(coordinator, "a")
    assert voice.activation_id != text.activation_id
    assert coordinator.can_start_speech(voice)
    voice_chat = registry.accept(voice, request_id="voice-chat")
    assert voice_chat is not None
    assert pipeline.begin_interaction(
        "voice-chat", chat_request=voice_chat, reference_audio=Path("voice.wav")
    )
    stream_sentences(pipeline, 1, "voice-chat")
    assert len(tts.requests) == 1
    speech_context = ActivationOwnedTtsRequestContext.capture_speech(
        voice, operation_id="voice-context"
    )
    assert speech_context.try_commit("process-start")
    next_text = coordinator.reactivate(
        CharacterActivationPlan("a", "A", "text-again", None, None)
    ).attempt
    assert next_text is not None
    assert coordinator.commit(next_text).outcome.value == "committed"
    assert not speech_context.try_commit("process-start")
    assert not registry.is_authoritative(voice_chat)
    assert not pipeline.begin_interaction(
        "stale-chat",
        chat_request=ActivationOwnedChatRequest("stale-chat", voice),
        reference_audio=Path("voice.wav"),
    )
    assert not pipeline.begin_interaction(
        "new-text-chat",
        chat_request=ActivationOwnedChatRequest("new-text-chat", next_text),
        reference_audio=Path("voice.wav"),
    )
    pipeline.feed_delta("voice-chat", SENTENCES[1])
    pipeline.finish_interaction("voice-chat", SENTENCES[0] + SENTENCES[1])
    assert len(tts.requests) == 1


def test_e4_10_11_12_14_shutdown_direct_context_chat_and_no_op(
    qapp: QApplication,
) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    text = coordinator.accept(
        CharacterActivationPlan("a", "A", "text", None, None)
    ).attempt
    assert text is not None
    assert coordinator.commit(text).outcome.value == "committed"
    registry = ActivationOwnedChatRequestRegistry(coordinator)
    chat = registry.accept(text, request_id="text-chat")
    assert chat is not None and registry.is_authoritative(chat)
    repeated = coordinator.accept(text.plan)
    assert repeated.attempt is text
    assert not text.voice_authority.is_open
    desired_coordinator = CharacterActivationCoordinator()
    desired = desired_coordinator.accept(text.plan).attempt
    assert desired is not None
    assert desired_coordinator.accept(text.plan).attempt is desired
    assert desired_coordinator.can_start_work(desired)
    assert not desired.voice_authority.is_open
    context = ActivationOwnedTtsRequestContext.capture_speech(
        text, operation_id="text-tts"
    )
    assert not context.is_open
    assert not context.try_commit("process-start")
    voice = committed_voice(coordinator, "b")
    assert coordinator.can_start_speech(voice)
    assert coordinator.begin_shutdown()
    assert not coordinator.can_start_speech(voice)
    assert not ActivationOwnedTtsRequestContext.capture_speech(
        voice, operation_id="post-shutdown"
    ).try_commit("wire-send")


def test_e4_13_late_tts_success_after_voice_revocation_is_cleanup_only(
    qapp: QApplication,
) -> None:
    del qapp
    coordinator = CharacterActivationCoordinator()
    voice = committed_voice(coordinator, "a")
    pipeline, tts, queue = make_pipeline()
    pipeline._activation_authorized = coordinator.can_start_work
    request = registered_request(voice, "late-voice")
    assert pipeline.begin_interaction(
        "late-voice", chat_request=request, reference_audio=Path("voice.wav")
    )
    stream_sentences(pipeline, 1, "late-voice")
    request_id = request_ids(tts)[0]
    replacement = coordinator.reactivate(
        CharacterActivationPlan("a", "A", "text", None, None)
    ).attempt
    assert replacement is not None
    assert coordinator.commit(replacement).outcome.value == "committed"
    pipeline.invalidate_activation(voice.activation_id)
    tts.succeed(request_id)
    assert queue.enqueued == []
    assert tts.discarded == [
        (request_id, tts.identities[request_id].reservation_key)
    ]
    assert pipeline.interaction_status("late-voice") is SpeechInteractionStatus.CANCELLED


def test_e4_deterministic_1000_exact_voice_authority_lifecycles(
    qapp: QApplication,
) -> None:
    del qapp
    counts = {
        "text_chat": 0,
        "denied_speech": 0,
        "ready_speech": 0,
        "tts_requests": 0,
        "worker_allocations": 0,
        "physical_start_commits": 0,
        "wire_sends": 0,
        "playback_starts": 0,
        "stale_start_commits": 0,
        "cleanup": 0,
    }
    activation_ids: set[ActivationId] = set()
    for index in range(1_000):
        scenario = index % 10
        coordinator = CharacterActivationCoordinator()
        pipeline, tts, queue = make_pipeline()
        pipeline._activation_authorized = coordinator.can_start_work
        registry = ActivationOwnedChatRequestRegistry(coordinator)
        if scenario == 0:
            attempt = make_activation(f"unbound-{index}")
        elif scenario in {1, 4}:
            attempt = coordinator.reactivate(
                CharacterActivationPlan("a", "A", "text", None, None)
            ).attempt
            assert attempt is not None
            assert coordinator.commit(attempt).outcome.value == "committed"
        else:
            attempt = coordinator.reactivate(voice_plan("a")).attempt
            assert attempt is not None
            attempt.voice_authority.bind_readiness(lambda: scenario != 2)
            if scenario != 2:
                publish_test_readiness(attempt)
            assert coordinator.commit(attempt).outcome.value == "committed"
        assert attempt is not None
        assert attempt.activation_id not in activation_ids
        activation_ids.add(attempt.activation_id)
        if coordinator.current is attempt:
            chat = registry.accept(attempt, request_id=f"chat-{index}")
            assert chat is not None and registry.is_authoritative(chat)
            if attempt.plan.is_text_only:
                counts["text_chat"] += 1
        else:
            chat = ActivationOwnedChatRequest(f"chat-{index}", attempt)
        started = pipeline.begin_interaction(
            chat.request_id,
            chat_request=chat,
            reference_audio=Path("static-configured-voice.wav"),
        )
        if scenario in {0, 1, 2, 4}:
            assert not started
            counts["denied_speech"] += 1
        else:
            assert started
            counts["ready_speech"] += 1
            stream_sentences(pipeline, 1, chat.request_id)
            assert len(tts.requests) == 1
            counts["tts_requests"] += 1
            context = ActivationOwnedTtsRequestContext.capture_speech(
                attempt, operation_id=f"tts-{index}"
            )
            assert context.try_commit("queue-selection")
            if scenario in {5, 6, 7, 8}:
                if scenario == 6:
                    middle = committed_voice(coordinator, "b")
                    assert middle.activation_id != attempt.activation_id
                replacement = coordinator.reactivate(
                    CharacterActivationPlan(
                        "c" if scenario == 6 else "a", "Replacement", "text", None, None
                    )
                ).attempt
                assert replacement is not None
                assert coordinator.commit(replacement).outcome.value == "committed"
                assert not context.try_commit("process-start")
                counts["stale_start_commits"] += 1
                if scenario == 7:
                    pipeline.feed_delta(chat.request_id, SENTENCES[1])
                    pipeline.finish_interaction(
                        chat.request_id, SENTENCES[0] + SENTENCES[1]
                    )
                    assert len(tts.requests) == 1
                assert not pipeline.begin_interaction(
                    f"new-text-{index}",
                    chat_request=ActivationOwnedChatRequest(
                        f"new-text-{index}", replacement
                    ),
                    reference_audio=Path("static-configured-voice.wav"),
                )
            elif scenario == 9:
                assert coordinator.begin_shutdown()
                assert not context.try_commit("process-start")
                counts["stale_start_commits"] += 1
            else:
                assert context.try_commit("worker-allocation")
                counts["worker_allocations"] += 1
                assert context.try_commit("process-start")
                counts["physical_start_commits"] += 1
                assert context.try_commit("wire-send")
                counts["wire_sends"] += 1
                tts.succeed(request_ids(tts)[0])
                queue.start()
                counts["playback_starts"] += 1
                queue.finish()
            if scenario != 3:
                pipeline.invalidate_activation(attempt.activation_id)
                counts["cleanup"] += 1
        if scenario == 4:
            voice = committed_voice(coordinator, "a")
            assert coordinator.can_start_speech(voice)
            assert not attempt.voice_authority.is_open
    assert counts == {
        "text_chat": 200,
        "denied_speech": 400,
        "ready_speech": 600,
        "tts_requests": 600,
        "worker_allocations": 100,
        "physical_start_commits": 100,
        "wire_sends": 100,
        "playback_starts": 100,
        "stale_start_commits": 500,
        "cleanup": 500,
    }


def playback_ownership_for(item: PlaybackQueueItem) -> PlaybackOwnership | None:
    if item.artifact_ownership is None:
        return None
    playback_id = f"play-{item.item_id}"
    return PlaybackOwnership(item.artifact_ownership, item.item_id, playback_id)


def outstanding_usage(
    pipeline: AssistantSpeechPipeline,
    interaction_id: str,
) -> tuple[int, int, int]:
    interaction = pipeline._interactions[interaction_id]
    return (
        interaction.outstanding_speech_chunks,
        interaction.outstanding_speech_chars,
        len(interaction.chunker.remainder),
    )


class SequenceTimer:
    def __init__(self, values: list[float]) -> None:
        self._values = iter(values)

    def __call__(self) -> float:
        return next(self._values)


def test_shutdown_reentrancy_invalidates_in_progress_and_nested_begins(
    qapp: QApplication,
) -> None:
    for iteration in range(10):
        pipeline, tts, _queue = make_pipeline(ahead_chunks=1)
        assert pipeline._begin_legacy_interaction(
            f"A-{iteration}",
            reference_audio=Path("voice-a.wav"),
        )
        stream_sentences(pipeline, 1, f"A-{iteration}")
        original_request_count = len(tts.requests)
        nested_results: list[bool] = []

        def shutdown_and_try_nested_begin(cancellation: TtsCancellation) -> None:
            if cancellation.request_id != request_ids(tts)[0]:
                return
            pipeline.shutdown()
            nested_results.append(
                pipeline._begin_legacy_interaction(
                    f"C-{iteration}",
                    reference_audio=Path("voice-c.wav"),
                )
            )

        tts.generation_cancelled.connect(shutdown_and_try_nested_begin)
        committed = pipeline._begin_legacy_interaction(
            f"B-{iteration}",
            reference_audio=Path("voice-b.wav"),
        )

        assert not committed
        assert nested_results == [False]
        assert not pipeline.accepts_new_interactions
        assert pipeline.current_interaction_id is None
        assert pipeline.interaction_status(f"B-{iteration}") is None
        assert pipeline.interaction_status(f"C-{iteration}") is None
        assert pipeline.is_quiescent()

        pipeline.feed_delta(f"B-{iteration}", SENTENCES[0])
        pipeline.finish_interaction(f"B-{iteration}", SENTENCES[0])
        pipeline.shutdown()
        assert len(tts.requests) == original_request_count
        assert pipeline.is_quiescent()


def test_logical_failure_keeps_old_physical_ahead_slot_until_completion(
    qapp: QApplication,
) -> None:
    for iteration in range(10):
        pipeline, tts, _queue = make_pipeline(ahead_chunks=2)
        a_id = f"A-{iteration}"
        b_id = f"B-{iteration}"
        assert pipeline._begin_legacy_interaction(
            a_id,
            reference_audio=Path("voice-a.wav"),
        )
        stream_sentences(pipeline, 1, a_id)
        old_request_id = request_ids(tts)[0]
        tts.pending.remove(old_request_id)
        tts.active_id = old_request_id

        assert pipeline._begin_legacy_interaction(
            b_id,
            reference_audio=Path("voice-b.wav"),
        )
        stream_sentences(pipeline, 3, b_id)
        assert len(tts.requests) == 2
        assert len(pipeline._physical_tts_requests) == 2

        tts.fail(
            old_request_id,
            code="generation_timeout",
            physically_complete=False,
        )
        assert len(tts.requests) == 2
        assert old_request_id in physical_request_ids(pipeline)
        assert pipeline.interaction_status(b_id) is SpeechInteractionStatus.ACTIVE

        tts.complete_physically(old_request_id)
        assert len(tts.requests) == 3
        assert old_request_id not in physical_request_ids(pipeline)
        assert len(pipeline._physical_tts_requests) == 2

        # Duplicate physical completion and late logical callbacks from A are
        # identity-isolated and cannot release another slot or fail B.
        tts.complete_physically(old_request_id)
        tts.generation_failed.emit(
            TtsFailure(old_request_id, "stale_failure", "late old failure")
        )
        tts.succeed(old_request_id, Path(f"late-{iteration}.wav"))
        assert len(tts.requests) == 3
        assert len(pipeline._physical_tts_requests) == 2
        assert pipeline.interaction_status(b_id) is SpeechInteractionStatus.ACTIVE

        pipeline.shutdown()
        assert pipeline.is_quiescent()


def test_duplicate_rejection_and_stale_completion_cannot_release_old_slot(
    qapp: QApplication,
) -> None:
    for iteration in range(10):
        pipeline, tts, _queue = make_pipeline(ahead_chunks=2)
        a_id = f"accepted-A-{iteration}"
        b_id = f"new-B-{iteration}"
        assert pipeline._begin_legacy_interaction(a_id, reference_audio=Path("voice-a.wav"))
        stream_sentences(pipeline, 1, a_id)
        old_request_id = request_ids(tts)[0]
        old_identity = tts.identities[old_request_id]
        tts.pending.remove(old_request_id)
        tts.active_id = old_request_id

        # A rejected request object with the same caller ID cannot fail the
        # accepted A chunk while it is still logically active.
        tts.generation_failed.emit(
            TtsFailure(
                old_request_id,
                "duplicate_request_id",
                "rejected duplicate",
            )
        )
        assert pipeline.interaction_status(a_id) is SpeechInteractionStatus.ACTIVE
        assert old_identity in pipeline._physical_tts_requests

        assert pipeline._begin_legacy_interaction(b_id, reference_audio=Path("voice-b.wav"))
        stream_sentences(pipeline, 3, b_id)
        assert len(tts.requests) == 2
        assert len(pipeline._physical_tts_requests) == 2

        # Neither the logical rejection nor a forged/stale physical identity
        # sharing the same textual ID can release accepted A's slot.
        tts.generation_failed.emit(
            TtsFailure(
                old_request_id,
                "duplicate_request_id",
                "rejected duplicate",
            )
        )
        tts.request_physically_completed.emit(
            TtsAcceptedRequestIdentity(
                old_request_id,
                f"rejected-reservation-{iteration}",
            )
        )
        assert old_identity in pipeline._physical_tts_requests
        assert len(tts.requests) == 2

        tts.complete_physically(old_request_id)
        assert old_identity not in pipeline._physical_tts_requests
        assert len(tts.requests) == 3
        assert len(pipeline._physical_tts_requests) == 2

        # Exact duplicates after settlement are inert and cannot free B.
        tts.request_physically_completed.emit(old_identity)
        assert len(tts.requests) == 3
        assert len(pipeline._physical_tts_requests) == 2
        assert pipeline.interaction_status(b_id) is SpeechInteractionStatus.ACTIVE

        pipeline.shutdown()
        assert pipeline.is_quiescent()


def test_physical_completion_requires_exact_accepted_identity(
    qapp: QApplication,
) -> None:
    for iteration in range(10):
        pipeline, tts, _queue = make_pipeline(ahead_chunks=1)
        interaction_id = f"identity-authority-{iteration}"
        assert pipeline._begin_legacy_interaction(
            interaction_id,
            reference_audio=Path("voice-a.wav"),
        )
        stream_sentences(pipeline, 1, interaction_id)
        request_id = request_ids(tts)[0]
        exact_identity = tts.identities[request_id]
        wrong_identity = TtsAcceptedRequestIdentity(
            request_id,
            f"wrong-reservation-{iteration}",
        )

        tts.request_physically_completed.emit(request_id)
        tts.request_physically_completed.emit(wrong_identity)

        assert pipeline._physical_tts_requests == {exact_identity}
        assert not pipeline.is_quiescent()

        tts.request_physically_completed.emit(exact_identity)
        tts.request_physically_completed.emit(exact_identity)

        assert pipeline._physical_tts_requests == set()
        pipeline.shutdown()
        assert pipeline.is_quiescent()


def test_quiescence_waits_for_physical_tts_and_playback_responsibilities(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline(ahead_chunks=1)
    changes: list[bool] = []
    pipeline.quiescence_changed.connect(lambda: changes.append(pipeline.is_quiescent()))

    begin(pipeline)
    stream_sentences(pipeline, 1)
    request_id = request_ids(tts)[0]
    tts.pending.remove(request_id)
    tts.active_id = request_id
    pipeline.shutdown()

    assert not pipeline.accepts_new_interactions
    assert not pipeline.is_quiescent()
    tts.succeed(request_id)
    assert pipeline.is_quiescent()
    assert changes[-1] is True

    other, other_tts, other_queue = make_pipeline(ahead_chunks=1)
    begin(other, "B")
    stream_sentences(other, 1, "B")
    other_tts.succeed(request_ids(other_tts)[0])
    assert len(other_queue.enqueued) == 1
    other.shutdown()

    assert len(other_queue.enqueued) == 0
    assert other.is_quiescent()


def test_completed_history_does_not_block_pipeline_quiescence(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=1)
    begin(pipeline)
    stream_sentences(pipeline, 1)
    tts.succeed(request_ids(tts)[0])
    queue.start()
    queue.finish()

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.COMPLETED
    assert pipeline.chunks_for_interaction("A")
    observations: list[bool] = []
    pipeline.quiescence_changed.connect(
        lambda: observations.append(pipeline.is_quiescent())
    )
    pipeline.shutdown()
    assert pipeline.is_quiescent()
    assert observations == [True]
    assert not pipeline._begin_legacy_interaction(
        "late",
        reference_audio=Path("voice-late.wav"),
    )


def test_raw_delta_chunks_and_final_text_is_not_fed_twice(qapp: QApplication) -> None:
    pipeline, tts, _queue = make_pipeline()
    begin(pipeline)
    pipeline.feed_delta("A", SENTENCES[0][:-1])
    pipeline.feed_delta("A", SENTENCES[0][-1])
    pipeline.finish_interaction("A", SENTENCES[0])

    assert [request["text"] for request in tts.requests] == [SENTENCES[0]]
    chunks = pipeline.chunks_for_interaction("A")
    assert "".join(chunk.raw_text for chunk in chunks) == SENTENCES[0]
    assert len(chunks) == 1


def test_delta_partition_does_not_change_pipeline_chunks(qapp: QApplication) -> None:
    text = "".join(SENTENCES[:2])
    first, _tts1, _queue1 = make_pipeline()
    begin(first, "whole")
    first.feed_delta("whole", text)
    first.finish_interaction("whole", text)

    second, _tts2, _queue2 = make_pipeline()
    begin(second, "parts")
    for character in text:
        second.feed_delta("parts", character)
    second.finish_interaction("parts", text)

    assert [chunk.raw_text for chunk in first.chunks_for_interaction("whole")] == [
        chunk.raw_text for chunk in second.chunks_for_interaction("parts")
    ]


def test_finish_flushes_remainder_once_and_error_does_not_flush(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline()
    begin(pipeline)
    pipeline.feed_delta("A", "まだ句点のない十分に長い途中の文章")
    pipeline.finish_interaction("A", "まだ句点のない十分に長い途中の文章")
    pipeline.finish_interaction("A", "まだ句点のない十分に長い途中の文章")
    assert len(tts.requests) == 1

    pipeline2, tts2, _queue2 = make_pipeline()
    begin(pipeline2, "B")
    pipeline2.feed_delta("B", "エラー前に残っている十分に長い途中の文章")
    pipeline2.abort_interaction("B")
    pipeline2.finish_interaction("B", "エラー前に残っている十分に長い途中の文章")
    assert tts2.requests == []


def test_request_correlation_exists_before_synchronous_failure_and_reentry(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline()
    failures = []
    pipeline.speech_failed.connect(failures.append)
    begin(pipeline)
    tts.sync_failure = TtsFailure("ignored", "sync_failure", "synchronous")

    pipeline.feed_delta("A", SENTENCES[0] + "次の")

    assert len(failures) == 1
    assert failures[0].interaction_id == "A"
    assert failures[0].chunk_index == 0
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED
    assert queue.clear_calls == 0
    assert queue.cancel_calls == []


def test_generate_callback_reentrancy_preserves_request_and_chunk_ownership(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline()
    begin(pipeline)
    observed = []

    def inspect_during_generate(request_id: str) -> None:
        chunks = pipeline.chunks_for_interaction("A")
        observed.append((chunks[0].request_id, chunks[0].status))

    tts.on_generate = inspect_during_generate
    pipeline.feed_delta("A", SENTENCES[0] + "次の")

    assert observed == [(request_ids(tts)[0], SpeechChunkStatus.GENERATING)]


def test_ready_results_are_enqueued_only_in_chunk_order(qapp: QApplication) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=3)
    begin(pipeline)
    stream_sentences(pipeline, 3)
    ids = request_ids(tts)

    tts.succeed(ids[0])
    tts.succeed(ids[2])
    assert [item.path.name for item in queue.enqueued] == [f"{ids[0]}.wav"]

    tts.succeed(ids[1])
    assert [item.path.name for item in queue.enqueued] == [
        f"{ids[0]}.wav",
        f"{ids[1]}.wav",
        f"{ids[2]}.wav",
    ]


def test_ahead_limit_waits_for_playback_terminal_before_refill(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=2)
    begin(pipeline)
    stream_sentences(pipeline, 4)
    assert len(tts.requests) == 2

    first_id = request_ids(tts)[0]
    tts.succeed(first_id)
    assert len(tts.requests) == 2
    queue.finish()
    assert len(tts.requests) == 3


def test_backlog_chunk_and_char_limits_fail_without_refill(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline(ahead_chunks=1, backlog_chunks=1)
    begin(pipeline)
    pipeline.feed_delta("A", "".join(SENTENCES[:3]) + "次の")
    assert len(tts.requests) == 1
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED

    pipeline2, tts2, _queue2 = make_pipeline(ahead_chunks=1, backlog_chars=10)
    begin(pipeline2, "B")
    pipeline2.feed_delta("B", "".join(SENTENCES[:2]) + "次の")
    assert len(tts2.requests) == 0
    assert pipeline2.interaction_status("B") is SpeechInteractionStatus.FAILED


@pytest.mark.parametrize(
    ("chunk_count", "expected_status"),
    [
        (63, SpeechInteractionStatus.ACTIVE),
        (64, SpeechInteractionStatus.ACTIVE),
        (65, SpeechInteractionStatus.FAILED),
    ],
)
def test_speech_backlog_chunk_boundary_counts_all_unconsumed_chunks(
    qapp: QApplication,
    chunk_count: int,
    expected_status: SpeechInteractionStatus,
) -> None:
    pipeline, tts, _queue = make_pipeline(
        ahead_chunks=2,
        backlog_chunks=64,
        backlog_chars=10_000,
    )
    begin(pipeline)

    pipeline.feed_delta("A", SENTENCES[0] * chunk_count + "次の")

    assert len(tts.requests) == 2
    assert pipeline.interaction_status("A") is expected_status
    if expected_status is SpeechInteractionStatus.ACTIVE:
        chunks, finalized_chars, remainder_chars = outstanding_usage(pipeline, "A")
        assert chunks == chunk_count
        assert finalized_chars == len(SENTENCES[0]) * chunk_count
        assert remainder_chars == len("次の")
    else:
        assert outstanding_usage(pipeline, "A") == (0, 0, 0)


def test_audit_reproduction_counts_two_dispatched_plus_sixty_four_queued_chunks(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline(
        ahead_chunks=2,
        backlog_chunks=64,
        backlog_chars=10_000,
    )
    begin(pipeline)
    pipeline.feed_delta("A", SENTENCES[0] * 2 + "次の")

    assert len(tts.requests) == 2
    assert len(pipeline._interactions["A"].backlog) == 0
    assert outstanding_usage(pipeline, "A")[0] == 2

    pipeline.feed_delta("A", SENTENCES[0] * 64 + "次の")

    assert len(tts.requests) == 2
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED
    assert outstanding_usage(pipeline, "A") == (0, 0, 0)


def test_ready_chunk_remains_in_interaction_backlog_accounting(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline(
        ahead_chunks=2,
        backlog_chunks=2,
        backlog_chars=10_000,
    )
    begin(pipeline)
    pipeline.feed_delta("A", SENTENCES[0] * 2 + "次の")
    ids = request_ids(tts)
    tts.succeed(ids[1])

    assert pipeline.chunks_for_interaction("A")[1].status is SpeechChunkStatus.READY
    assert outstanding_usage(pipeline, "A")[0] == 2

    pipeline.feed_delta("A", SENTENCES[0] + "次の")

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED
    assert outstanding_usage(pipeline, "A") == (0, 0, 0)


@pytest.mark.parametrize("start_playback", [False, True])
def test_queued_and_playing_chunks_remain_in_interaction_backlog_accounting(
    qapp: QApplication,
    start_playback: bool,
) -> None:
    pipeline, tts, queue = make_pipeline(
        ahead_chunks=1,
        backlog_chunks=1,
        backlog_chars=10_000,
    )
    begin(pipeline)
    pipeline.feed_delta("A", SENTENCES[0] + "次の")
    tts.succeed(request_ids(tts)[0])
    if start_playback:
        queue.start()

    expected = SpeechChunkStatus.PLAYING if start_playback else SpeechChunkStatus.QUEUED
    assert pipeline.chunks_for_interaction("A")[0].status is expected
    assert outstanding_usage(pipeline, "A")[0] == 1

    pipeline.feed_delta("A", SENTENCES[0] + "次の")

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED
    assert outstanding_usage(pipeline, "A") == (0, 0, 0)


@pytest.mark.parametrize(
    ("char_count", "expected_status"),
    [
        (4_095, SpeechInteractionStatus.ACTIVE),
        (4_096, SpeechInteractionStatus.ACTIVE),
        (4_097, SpeechInteractionStatus.FAILED),
    ],
)
def test_speech_backlog_char_boundary_includes_chunker_remainder(
    qapp: QApplication,
    char_count: int,
    expected_status: SpeechInteractionStatus,
) -> None:
    pipeline, tts, _queue = make_pipeline(
        ahead_chunks=2,
        backlog_chunks=64,
        backlog_chars=4_096,
    )
    begin(pipeline)
    pipeline._interactions["A"].chunker = StreamingTextChunker(
        min_chars=1,
        soft_max_chars=500,
        hard_max_chars=500,
    )

    pipeline.feed_delta("A", "あ" * char_count)

    assert len(tts.requests) == 2
    assert pipeline.interaction_status("A") is expected_status
    if expected_status is SpeechInteractionStatus.ACTIVE:
        chunks, finalized_chars, remainder_chars = outstanding_usage(pipeline, "A")
        assert chunks == 8
        assert finalized_chars + remainder_chars == char_count
    else:
        assert outstanding_usage(pipeline, "A") == (0, 0, 0)


def test_audit_reproduction_counts_four_thousand_finalized_plus_remainder(
    qapp: QApplication,
) -> None:
    text = "あ" * 4_201
    fixture_chunker = StreamingTextChunker(
        min_chars=1,
        soft_max_chars=500,
        hard_max_chars=500,
    )
    chunks = fixture_chunker.feed(text)
    assert sum(len(chunk.raw_text) for chunk in chunks) == 4_000
    assert len(fixture_chunker.remainder) == 201

    pipeline, _tts, _queue = make_pipeline(
        ahead_chunks=2,
        backlog_chunks=64,
        backlog_chars=4_096,
    )
    begin(pipeline)
    pipeline._interactions["A"].chunker = StreamingTextChunker(
        min_chars=1,
        soft_max_chars=500,
        hard_max_chars=500,
    )

    pipeline.feed_delta("A", text)

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED
    assert outstanding_usage(pipeline, "A") == (0, 0, 0)


def test_duplicate_playback_terminal_settles_backlog_exactly_once(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline()
    begin(pipeline)
    stream_sentences(pipeline, 1)
    tts.succeed(request_ids(tts)[0])
    item = queue.enqueued[0]
    queue.start()
    queue.finish()

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.COMPLETED
    assert outstanding_usage(pipeline, "A") == (0, 0, 0)

    queue.item_terminal.emit(
        PlaybackQueueTerminal(
            item,
            f"play-{item.item_id}",
            "completed",
            None,
        )
    )

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.COMPLETED
    assert outstanding_usage(pipeline, "A") == (0, 0, 0)


def test_duplicate_tts_terminals_do_not_release_speech_backlog(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline()
    begin(pipeline)
    stream_sentences(pipeline, 1)
    request_id = request_ids(tts)[0]
    result = tts.succeed(request_id)

    tts.generation_succeeded.emit(result)
    tts.generation_failed.emit(
        TtsFailure(
            request_id,
            "late_duplicate_failure",
            "late duplicate",
            accepted_request=tts.identities[request_id],
        )
    )

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.ACTIVE
    assert outstanding_usage(pipeline, "A")[0] == 1

    queue.start()
    queue.finish()

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.COMPLETED
    assert outstanding_usage(pipeline, "A") == (0, 0, 0)


def test_playback_consumption_releases_capacity_for_the_next_chunk(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(
        ahead_chunks=1,
        backlog_chunks=1,
        backlog_chars=10_000,
    )
    begin(pipeline)
    pipeline.feed_delta("A", SENTENCES[0] + "次の")
    tts.succeed(request_ids(tts)[0])
    queue.start()
    queue.finish()

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.ACTIVE
    assert outstanding_usage(pipeline, "A")[0] == 0

    pipeline.feed_delta("A", SENTENCES[1] + "次の")

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.ACTIVE
    assert len(tts.requests) == 2
    assert outstanding_usage(pipeline, "A")[0] == 1


def test_cancel_and_late_tts_or_playback_callbacks_do_not_touch_new_accounting(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=2)
    begin(pipeline, "A")
    pipeline.feed_delta("A", SENTENCES[0] * 2 + "次の")
    old_ids = request_ids(tts)
    tts.succeed(old_ids[0])
    old_item = queue.enqueued[0]

    pipeline.cancel_interaction("A")
    assert outstanding_usage(pipeline, "A") == (0, 0, 0)

    begin(pipeline, "B")
    pipeline.feed_delta("B", SENTENCES[1] + "次の")
    before = outstanding_usage(pipeline, "B")

    tts.succeed(old_ids[1])
    queue.item_started.emit(PlaybackQueueStarted(old_item, "late-old-playback"))
    queue.item_terminal.emit(
        PlaybackQueueTerminal(
            old_item,
            "late-old-playback",
            "completed",
            None,
        )
    )

    assert pipeline.interaction_status("B") is SpeechInteractionStatus.ACTIVE
    assert outstanding_usage(pipeline, "B") == before


def test_tts_and_playback_failures_settle_all_backlog_accounting(
    qapp: QApplication,
) -> None:
    failed_tts, tts, _queue = make_pipeline()
    begin(failed_tts, "tts")
    failed_tts.feed_delta("tts", SENTENCES[0] * 2 + "次の")
    request_id = request_ids(tts)[0]
    tts.fail(request_id)
    tts.fail(request_id)

    assert failed_tts.interaction_status("tts") is SpeechInteractionStatus.FAILED
    assert outstanding_usage(failed_tts, "tts") == (0, 0, 0)

    failed_playback, playback_tts, queue = make_pipeline()
    begin(failed_playback, "playback")
    stream_sentences(failed_playback, 1, "playback")
    playback_tts.succeed(request_ids(playback_tts)[0])
    queue.start()
    queue.finish(outcome="failed")

    assert (
        failed_playback.interaction_status("playback")
        is SpeechInteractionStatus.FAILED
    )
    assert outstanding_usage(failed_playback, "playback") == (0, 0, 0)


def test_shutdown_settles_logical_backlog_but_waits_for_physical_tts(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline(ahead_chunks=1)
    begin(pipeline)
    stream_sentences(pipeline, 1)
    request_id = request_ids(tts)[0]
    tts.pending.remove(request_id)
    tts.active_id = request_id

    pipeline.shutdown()

    assert outstanding_usage(pipeline, "A") == (0, 0, 0)
    assert not pipeline.is_quiescent()

    tts.fail(request_id)

    assert outstanding_usage(pipeline, "A") == (0, 0, 0)
    assert pipeline.is_quiescent()


def test_interaction_char_and_chunk_limits_stop_speech(qapp: QApplication) -> None:
    pipeline, tts, _queue = make_pipeline(interaction_chars=10)
    begin(pipeline)
    pipeline.feed_delta("A", "これは上限より長いraw deltaです。")
    assert tts.requests == []
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED

    pipeline2, _tts2, _queue2 = make_pipeline(
        ahead_chunks=10, interaction_chunks=1
    )
    begin(pipeline2, "B")
    pipeline2.feed_delta("B", "".join(SENTENCES[:2]) + "次の")
    assert pipeline2.interaction_status("B") is SpeechInteractionStatus.FAILED


def test_tts_failure_cancels_pending_discards_ready_and_keeps_text_independent(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=3)
    failures = []
    pipeline.speech_failed.connect(failures.append)
    begin(pipeline)
    stream_sentences(pipeline, 3)
    ids = request_ids(tts)
    tts.succeed(ids[0])
    tts.succeed(ids[2])
    tts.fail(ids[1])

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED
    assert len(failures) == 1
    assert queue.clear_calls == 0
    assert len(queue.cancel_calls) == 1
    assert (ids[2], f"reservation-{ids[2]}") in tts.discarded


def test_a15_s1_pending_cancel_retries_after_logical_invalidation(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline, tts, _queue = make_pipeline(ahead_chunks=1)
    activation = make_activation("old")
    begin_owned(pipeline, activation, "old")
    stream_sentences(pipeline, 1, "old")
    request_id = request_ids(tts)[0]
    original = tts.cancel_pending
    calls: list[tuple[str, ...]] = []

    def fail_once(ids: tuple[str, ...]) -> CancelPendingResult:
        calls.append(ids)
        if len(calls) == 1:
            raise RuntimeError("cancel handoff failed")
        return original(ids)

    monkeypatch.setattr(tts, "cancel_pending", fail_once)
    with pytest.raises(RuntimeError, match="cancel handoff failed"):
        pipeline.invalidate_activation(activation.activation_id)
    interaction = pipeline._interactions["old"]
    assert interaction.status is SpeechInteractionStatus.CANCELLED
    assert interaction.cancellation is not None
    assert request_id in tts.pending
    assert pipeline._cancellation_generation == 1

    assert pipeline.invalidate_activation(activation.activation_id) == ("old",)
    assert calls == [(request_id,), (request_id,)]
    assert interaction.cancellation is None
    assert pipeline._cancellation_generation == 1
    assert request_id not in tts.pending


def test_a15_s2_ready_discard_retries_exact_output(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline, tts, _queue = make_pipeline(ahead_chunks=2)
    activation = make_activation("old")
    begin_owned(pipeline, activation, "old")
    stream_sentences(pipeline, 2, "old")
    first, ready = request_ids(tts)
    tts.succeed(ready)
    original = tts.discard_generated_output
    calls: list[str] = []

    def fail_once(request_id: str, *, reservation_key: str) -> bool:
        calls.append(request_id)
        if len(calls) == 1:
            raise RuntimeError("discard handoff failed")
        return original(request_id, reservation_key=reservation_key)

    monkeypatch.setattr(tts, "discard_generated_output", fail_once)
    with pytest.raises(RuntimeError, match="discard handoff failed"):
        pipeline.invalidate_activation(activation.activation_id)
    assert pipeline._interactions["old"].cancellation is not None
    assert tts.discarded == []
    assert first not in tts.pending

    pipeline.invalidate_activation(activation.activation_id)
    assert calls == [ready, ready]
    assert tts.discarded == [(ready, f"reservation-{ready}")]
    assert pipeline._interactions["old"].cancellation is None


def test_a15_s3_playback_cancel_retry_keeps_physical_release_independent(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=1)
    activation = make_activation("old")
    begin_owned(pipeline, activation, "old")
    stream_sentences(pipeline, 1, "old")
    tts.succeed(request_ids(tts)[0])
    item = queue.enqueued[0]
    calls: list[tuple[str, ...]] = []

    def fail_once(ids: tuple[str, ...]) -> tuple[PlaybackQueueItem, ...]:
        calls.append(ids)
        if len(calls) == 1:
            raise RuntimeError("playback cancel failed")
        # Acceptance can precede a delayed physical release notification.
        queue.enqueued.remove(item)
        return (item,)

    monkeypatch.setattr(queue, "cancel_items", fail_once)
    with pytest.raises(RuntimeError, match="playback cancel failed"):
        pipeline.invalidate_activation(activation.activation_id)
    assert pipeline._interactions["old"].cancellation is not None
    pipeline.invalidate_activation(activation.activation_id)
    assert calls == [(item.item_id,), (item.item_id,)]
    assert pipeline._interactions["old"].cancellation is None
    assert pipeline._interactions["old"].chunks[0].output_released is False
    assert tts.released == []
    queue.item_released.emit(PlaybackQueueReleased(item, None))
    assert pipeline._interactions["old"].chunks[0].output_released is True


def test_a15_s4_partial_substeps_resume_without_duplicate_success(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=3)
    activation = make_activation("old")
    begin_owned(pipeline, activation, "old")
    stream_sentences(pipeline, 3, "old")
    playing, pending, ready = request_ids(tts)
    tts.succeed(playing)
    tts.succeed(ready)
    item_id = queue.enqueued[0].item_id
    original_cancel = tts.cancel_pending
    original_discard = tts.discard_generated_output
    cancel_calls: list[tuple[str, ...]] = []
    discard_calls = 0

    def counted_cancel(ids: tuple[str, ...]) -> CancelPendingResult:
        cancel_calls.append(ids)
        return original_cancel(ids)

    def fail_discard(request_id: str, *, reservation_key: str) -> bool:
        nonlocal discard_calls
        discard_calls += 1
        if discard_calls == 1:
            raise RuntimeError("discard failed")
        return original_discard(request_id, reservation_key=reservation_key)

    monkeypatch.setattr(tts, "cancel_pending", counted_cancel)
    monkeypatch.setattr(tts, "discard_generated_output", fail_discard)
    with pytest.raises(RuntimeError, match="discard failed"):
        pipeline.invalidate_activation(activation.activation_id)
    assert cancel_calls == [(pending,)]
    assert queue.cancel_calls == []
    pipeline.invalidate_activation(activation.activation_id)
    assert cancel_calls == [(pending,)]
    assert discard_calls == 2
    assert tts.discarded == [(ready, f"reservation-{ready}")]
    assert queue.cancel_calls == [(item_id,)]
    assert pipeline._cancellation_generation == 1


def test_a15_s5_reentry_keeps_partial_speech_resumable(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline, tts, _queue = make_pipeline(ahead_chunks=1)
    activation = make_activation("old")
    begin_owned(pipeline, activation, "old")
    stream_sentences(pipeline, 1, "old")
    original = tts.cancel_pending
    nested: list[str] = []
    calls = 0

    def reenter_then_fail(ids: tuple[str, ...]) -> CancelPendingResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            with pytest.raises(RuntimeError, match="already in flight"):
                pipeline.invalidate_activation(activation.activation_id)
            nested.append("guarded")
            raise RuntimeError("outer failure")
        return original(ids)

    monkeypatch.setattr(tts, "cancel_pending", reenter_then_fail)
    with pytest.raises(RuntimeError, match="outer failure"):
        pipeline.invalidate_activation(activation.activation_id)
    assert nested == ["guarded"]
    assert calls == 1
    pipeline.invalidate_activation(activation.activation_id)
    assert calls == 2
    assert pipeline._interactions["old"].cancellation is None


def test_a15_s6_old_retry_does_not_touch_fresh_same_character_activation(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline, tts, _queue = make_pipeline(ahead_chunks=2)
    old = make_activation("same-character")
    fresh = ActivationAttempt(ActivationId("fresh-activation"), old.plan)
    fresh._open_work_admission()
    bind_test_voice(fresh)
    begin_owned(pipeline, old, "old")
    stream_sentences(pipeline, 1, "old")
    old_request = request_ids(tts)[0]
    original = tts.cancel_pending
    calls: list[tuple[str, ...]] = []

    def fail_old_once(ids: tuple[str, ...]) -> CancelPendingResult:
        calls.append(ids)
        if len(calls) == 1:
            raise RuntimeError("old cancel failed")
        return original(ids)

    monkeypatch.setattr(tts, "cancel_pending", fail_old_once)
    with pytest.raises(RuntimeError, match="old cancel failed"):
        pipeline.invalidate_activation(old.activation_id)
    begin_owned(pipeline, fresh, "fresh")
    stream_sentences(pipeline, 1, "fresh")
    fresh_request = next(request for request in tts.pending if request != old_request)
    pipeline.invalidate_activation(old.activation_id)
    assert calls == [(old_request,), (old_request,)]
    assert fresh_request in tts.pending
    assert pipeline.interaction_status("fresh") is SpeechInteractionStatus.ACTIVE
    assert pipeline.current_interaction_id == "fresh"


def test_a15_reclamation_failure_keeps_completed_substeps_retryable(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pipeline, _tts, _queue = make_pipeline()
    activation = make_activation("old")
    begin_owned(pipeline, activation, "old")
    original = pipeline._try_reclaim_interaction
    calls = 0

    def fail_once(interaction) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("index settlement failed")
        return original(interaction)

    monkeypatch.setattr(pipeline, "_try_reclaim_interaction", fail_once)
    with pytest.raises(RuntimeError, match="index settlement failed"):
        pipeline.invalidate_activation(activation.activation_id)
    operation = pipeline._interactions["old"].cancellation
    assert operation is not None and operation.logical_complete
    assert pipeline._cancellation_generation == 1
    pipeline.invalidate_activation(activation.activation_id)
    assert calls == 2
    assert pipeline._interactions["old"].cancellation is None
    assert pipeline._cancellation_generation == 1


def test_playback_failure_stops_remaining_speech_and_releases_outputs(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=2)
    begin(pipeline)
    stream_sentences(pipeline, 2)
    for request_id in request_ids(tts):
        tts.succeed(request_id)

    queue.finish(outcome="failed")

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED
    assert len(tts.released) == 2


def test_old_playback_failure_and_release_do_not_change_new_interaction(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=1)
    failures = []

    def begin_new_interaction_on_failure(failure: object) -> None:
        failures.append(failure)
        begin(pipeline, "B")
        stream_sentences(pipeline, 1, "B")
        tts.succeed(request_ids(tts)[-1])

    pipeline.speech_failed.connect(begin_new_interaction_on_failure)
    begin(pipeline, "A")
    stream_sentences(pipeline, 1, "A")
    old_request_id = request_ids(tts)[0]
    tts.succeed(old_request_id)
    old_item = queue.enqueued[0]

    queue.item_terminal.emit(
        PlaybackQueueTerminal(
            old_item,
            f"play-{old_item.item_id}",
            "failed",
            "old playback failed",
        )
    )
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED
    assert len(failures) == 1
    assert pipeline.interaction_status("B") is SpeechInteractionStatus.ACTIVE
    assert len(queue.enqueued) == 1
    new_item = queue.enqueued[0]

    queue.item_released.emit(
        PlaybackQueueReleased(old_item, f"play-{old_item.item_id}")
    )

    assert pipeline.interaction_status("B") is SpeechInteractionStatus.ACTIVE
    assert len(failures) == 1
    assert queue.enqueued == [new_item]
    assert tts.released.count(old_item.path) == 1

    queue.start()
    queue.finish()
    assert pipeline.interaction_status("B") is SpeechInteractionStatus.COMPLETED


def test_new_interaction_isolates_late_old_success_and_failure(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline()
    begin(pipeline, "A")
    pipeline.feed_delta("A", SENTENCES[0] + "次の")
    old_id = request_ids(tts)[0]
    begin(pipeline, "B")
    pipeline.feed_delta("B", SENTENCES[1] + "次の")
    new_id = request_ids(tts)[1]

    tts.succeed(old_id)
    tts.fail(old_id)
    assert queue.enqueued == []
    assert pipeline.interaction_status("B") is SpeechInteractionStatus.ACTIVE
    assert (old_id, f"reservation-{old_id}") in tts.discarded

    tts.succeed(new_id)
    assert len(queue.enqueued) == 1


def test_cancelled_or_failed_interaction_never_refills_or_revives_on_finish(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline(ahead_chunks=1)
    begin(pipeline)
    text = "".join(SENTENCES[:3])
    pipeline.feed_delta("A", text)
    first_id = request_ids(tts)[0]
    pipeline.cancel_interaction("A")
    pipeline.feed_delta("A", "late")
    pipeline.finish_interaction("A", text + "late")
    tts.succeed(first_id)

    assert len(tts.requests) == 1
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.CANCELLED


def test_voice_is_snapshotted_per_interaction(qapp: QApplication) -> None:
    pipeline, tts, _queue = make_pipeline()
    settings = {"seed": 1, "nested": {"speed": 2}}
    pipeline._begin_legacy_interaction(
        "A", reference_audio="voice-a.wav", settings=settings
    )
    settings["seed"] = 99
    settings["nested"]["speed"] = 88
    pipeline.feed_delta("A", SENTENCES[0] + "次の")
    assert tts.requests[0]["reference_audio"] == Path("voice-a.wav").resolve()
    assert tts.requests[0]["settings"] == {"seed": 1, "nested": {"speed": 2}}

    pipeline._begin_legacy_interaction(
        "B", reference_audio="voice-b.wav", settings={"seed": 2}
    )
    pipeline.feed_delta("B", SENTENCES[1] + "次の")
    assert tts.requests[-1]["reference_audio"] == Path("voice-b.wav").resolve()
    assert tts.requests[-1]["settings"] == {"seed": 2}


def test_chunk_wav_correlation_survives_playback_and_cleanup_is_delegated(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline()
    begin(pipeline)
    stream_sentences(pipeline, 1)
    request_id = request_ids(tts)[0]
    result = tts.succeed(request_id)
    queue.start()
    queue.finish()

    snapshot = pipeline.chunks_for_interaction("A")[0]
    assert snapshot.interaction_id == "A"
    assert snapshot.chunk_index == 0
    assert snapshot.request_id == request_id
    assert snapshot.output_path == result.output_path.resolve()
    assert snapshot.reservation_key == result.reservation_key
    assert snapshot.status is SpeechChunkStatus.CONSUMED
    assert tts.released == [result.output_path.resolve()]
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.COMPLETED


def test_unknown_success_is_discarded_by_exact_reservation_identity(
    qapp: QApplication,
) -> None:
    _pipeline, tts, queue = make_pipeline()
    tts.generation_succeeded.emit(
        TtsGenerationResult("unknown", Path("unknown.wav"), 1, 0.1, "unknown-key")
    )
    assert tts.discarded == [("unknown", "unknown-key")]
    assert queue.enqueued == []


def test_registered_active_success_while_closing_is_correlated_and_discarded(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=1)
    begin(pipeline)
    stream_sentences(pipeline, 2)
    request_id = request_ids(tts)[0]
    tts.active_id = request_id

    tts.shutdown()
    result = tts.succeed(request_id)
    pipeline.feed_delta("A", "終了後のlate delta")
    pipeline.finish_interaction("A", "終了後のlate final")

    chunks = pipeline.chunks_for_interaction("A")
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.CANCELLED
    assert chunks[0].request_id == request_id
    assert chunks[0].reservation_key == result.reservation_key
    assert chunks[0].status is SpeechChunkStatus.DISCARDED
    assert chunks[1].status is SpeechChunkStatus.CANCELLED
    assert tts.referenced == []
    assert tts.discarded == [(request_id, result.reservation_key)]
    assert queue.enqueued == []
    assert len(tts.requests) == 1


def test_final_reply_exact_and_outer_whitespace_only_matches_complete_normally(
    qapp: QApplication,
) -> None:
    for interaction_id, streamed, final in (
        ("exact", SENTENCES[0], SENTENCES[0]),
        ("trim", f" {SENTENCES[0]}\n", SENTENCES[0]),
    ):
        pipeline, tts, queue = make_pipeline()
        begin(pipeline, interaction_id)
        pipeline.feed_delta(interaction_id, streamed)
        pipeline.finish_interaction(interaction_id, final)
        tts.succeed(request_ids(tts)[0])
        queue.start()
        queue.finish()

        assert (
            pipeline.interaction_status(interaction_id)
            is SpeechInteractionStatus.COMPLETED
        )
        assert (
            pipeline.interaction_metrics(interaction_id).terminal_reason
            == "normal_playback_complete"
        )


def test_substantive_stream_mismatch_cancels_pending_and_ready_tts(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=3)
    begin(pipeline)
    streamed = "".join(SENTENCES[:2]) + "次の"
    pipeline.feed_delta("A", streamed)
    ids = request_ids(tts)
    tts.succeed(ids[1])

    pipeline.finish_interaction("A", streamed.replace("二番目", "別の語"))

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.TEXT_ONLY
    assert pipeline.interaction_metrics("A").terminal_reason == "stream_text_mismatch"
    assert tts.pending == []
    assert (ids[1], f"reservation-{ids[1]}") in tts.discarded
    assert queue.enqueued == []


def test_substantive_mismatch_stops_current_and_ready_playback(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=2)
    begin(pipeline)
    streamed = "".join(SENTENCES[:2]) + "次の"
    pipeline.feed_delta("A", streamed)
    for request_id in request_ids(tts):
        tts.succeed(request_id)
    items = tuple(queue.enqueued)
    queue.start()

    pipeline.finish_interaction("A", streamed + "追加")

    assert pipeline.interaction_status("A") is SpeechInteractionStatus.CANCELLED
    assert pipeline.interaction_metrics("A").terminal_reason == "stream_text_mismatch"
    assert queue.cancel_calls == [(items[0].item_id, items[1].item_id)]
    assert queue.enqueued == []
    assert all(
        chunk.status is SpeechChunkStatus.CANCELLED
        for chunk in pipeline.chunks_for_interaction("A")
    )


def test_mismatch_late_tts_and_playback_callbacks_cannot_revive_speech(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=1)
    begin(pipeline)
    pipeline.feed_delta("A", SENTENCES[0] + "次の")
    request_id = request_ids(tts)[0]
    tts.active_id = request_id
    pipeline.finish_interaction("A", SENTENCES[0] + "次のchanged")

    result = tts.succeed(request_id)
    assert (request_id, result.reservation_key) in tts.discarded
    assert queue.enqueued == []

    late_item = PlaybackQueueItem("late-item", result.output_path.resolve())
    queue.item_started.emit(PlaybackQueueStarted(late_item, "late-playback"))
    queue.item_terminal.emit(
        PlaybackQueueTerminal(late_item, "late-playback", "completed", None)
    )

    metrics = pipeline.interaction_metrics("A")
    assert metrics.status is SpeechInteractionStatus.TEXT_ONLY
    assert metrics.first_playback_started_at is None
    assert metrics.final_playback_completed_at is None


def test_mismatch_is_targeted_and_reentrant_cancellation_accepts_new_interaction(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(ahead_chunks=1)
    begin(pipeline)
    pipeline.feed_delta("A", SENTENCES[0] + "次の")
    tts.succeed(request_ids(tts)[0])
    old_item = queue.enqueued[0]
    nested: list[bool] = []

    def begin_b(_event: object) -> None:
        if nested:
            return
        nested.append(
            pipeline._begin_legacy_interaction(
                "B",
                reference_audio=Path("voice-b.wav"),
            )
        )
        pipeline.feed_delta("B", SENTENCES[1] + "次の")

    queue.item_terminal.connect(begin_b)
    pipeline.finish_interaction("A", SENTENCES[0] + "次のchanged")

    assert nested == [True]
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.TEXT_ONLY
    assert pipeline.interaction_status("B") is SpeechInteractionStatus.ACTIVE
    assert len(tts.requests) == 2

    queue.item_started.emit(PlaybackQueueStarted(old_item, "old-late"))
    queue.item_terminal.emit(
        PlaybackQueueTerminal(old_item, "old-late", "completed", None)
    )
    assert pipeline.interaction_status("B") is SpeechInteractionStatus.ACTIVE
    assert len(tts.requests) == 2


def test_first_and_final_playback_metrics_are_correlated_and_exactly_once(
    qapp: QApplication,
) -> None:
    timer = SequenceTimer([104.0])
    pipeline, tts, queue = make_pipeline(timer=timer)
    pipeline._begin_legacy_interaction(
        "A",
        reference_audio=Path("voice-a.wav"),
        user_submitted_at=100.0,
    )
    stream_sentences(pipeline, 1)
    tts.succeed(request_ids(tts)[0])
    item = queue.enqueued[0]

    queue.start()
    first = pipeline.interaction_metrics("A")
    queue.item_started.emit(PlaybackQueueStarted(item, f"play-{item.item_id}"))
    duplicate = pipeline.interaction_metrics("A")
    queue.finish(completed_at=110.0)
    completed = pipeline.interaction_metrics("A")
    queue.item_terminal.emit(
        PlaybackQueueTerminal(
            item,
            f"play-{item.item_id}",
            "completed",
            None,
            125.0,
        )
    )
    final_duplicate = pipeline.interaction_metrics("A")

    assert first.first_playback_started_at == pytest.approx(104.0)
    assert first.user_submit_to_first_playback_ms == pytest.approx(4_000.0)
    assert duplicate == first
    assert completed.status is SpeechInteractionStatus.COMPLETED
    assert completed.final_playback_completed_at == pytest.approx(110.0)
    assert final_duplicate == completed


@pytest.mark.parametrize("final_before_end", [True, False])
def test_final_metric_uses_end_of_media_for_both_final_reply_orders(
    qapp: QApplication,
    final_before_end: bool,
) -> None:
    pipeline, tts, queue = make_pipeline(timer=SequenceTimer([100.0]))
    begin(pipeline)
    streamed = SENTENCES[0] + "、 "
    pipeline.feed_delta("A", streamed)
    assert len(tts.requests) == 1
    if final_before_end:
        pipeline.finish_interaction("A", streamed)
    tts.succeed(request_ids(tts)[0])
    item = queue.enqueued[0]
    queue.start()

    # The queue may deliver its logical terminal only after physical release,
    # but it must preserve the EndOfMedia timestamp fixed by AudioPlayer.
    queue.item_released.emit(
        PlaybackQueueReleased(item, f"play-{item.item_id}")
    )
    queue.item_terminal.emit(
        PlaybackQueueTerminal(
            item,
            f"play-{item.item_id}",
            "completed",
            None,
            110.0,
        )
    )
    if not final_before_end:
        assert pipeline.interaction_status("A") is SpeechInteractionStatus.ACTIVE
        pipeline.finish_interaction("A", streamed)

    metrics = pipeline.interaction_metrics("A")
    assert metrics.status is SpeechInteractionStatus.COMPLETED
    assert metrics.first_playback_started_at == pytest.approx(100.0)
    assert metrics.final_playback_completed_at == pytest.approx(110.0)


def test_no_started_end_of_media_completes_text_only_without_metrics(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(timer=SequenceTimer([]))
    begin(pipeline)
    stream_sentences(pipeline, 1)
    tts.succeed(request_ids(tts)[0])

    queue.finish(completed_at=110.0)

    metrics = pipeline.interaction_metrics("A")
    assert metrics.status is SpeechInteractionStatus.TEXT_ONLY
    assert metrics.terminal_reason == "no_playback_started"
    assert metrics.first_playback_started_at is None
    assert metrics.user_submit_to_first_playback_ms is None
    assert metrics.final_playback_completed_at is None


def test_stale_no_start_end_of_media_cannot_change_new_interaction_metrics(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(timer=SequenceTimer([]))
    begin(pipeline, "A")
    stream_sentences(pipeline, 1, "A")
    tts.succeed(request_ids(tts)[0])
    old_item = queue.enqueued[0]
    begin(pipeline, "B")

    queue.item_terminal.emit(
        PlaybackQueueTerminal(
            old_item,
            f"play-{old_item.item_id}",
            "completed",
            None,
            110.0,
        )
    )

    old_metrics = pipeline.interaction_metrics("A")
    new_metrics = pipeline.interaction_metrics("B")
    assert old_metrics.status is SpeechInteractionStatus.CANCELLED
    assert old_metrics.final_playback_completed_at is None
    assert new_metrics.status is SpeechInteractionStatus.ACTIVE
    assert new_metrics.first_playback_started_at is None
    assert new_metrics.final_playback_completed_at is None


def test_stale_started_cancel_and_failure_do_not_write_completion_metrics(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline(timer=SequenceTimer([101.0, 102.0]))
    pipeline._begin_legacy_interaction(
        "A", reference_audio=Path("voice-a.wav"), user_submitted_at=100.0
    )
    stream_sentences(pipeline, 1)
    tts.succeed(request_ids(tts)[0])
    old_item = queue.enqueued[0]
    begin(pipeline, "B")

    queue.item_started.emit(PlaybackQueueStarted(old_item, "stale"))
    assert pipeline.interaction_metrics("A").first_playback_started_at is None
    assert pipeline.interaction_metrics("B").first_playback_started_at is None

    pipeline.feed_delta("B", SENTENCES[1] + "次の")
    b_id = request_ids(tts)[-1]
    tts.succeed(b_id)
    queue.start()
    pipeline.cancel_interaction("B")
    assert pipeline.interaction_metrics("B").final_playback_completed_at is None

    failed, failed_tts, failed_queue = make_pipeline(
        timer=SequenceTimer([201.0])
    )
    begin(failed, "failed")
    stream_sentences(failed, 1, "failed")
    failed_tts.succeed(request_ids(failed_tts)[0])
    failed_queue.start()
    failed_queue.finish(outcome="failed")
    failed_metrics = failed.interaction_metrics("failed")
    assert failed_metrics.status is SpeechInteractionStatus.FAILED
    assert failed_metrics.final_playback_completed_at is None


def test_text_only_terminal_has_no_playback_metrics(qapp: QApplication) -> None:
    pipeline, _tts, _queue = make_pipeline()
    pipeline.complete_text_only_interaction(
        "disabled",
        reason="voice_disabled_or_unavailable",
        user_submitted_at=100.0,
    )

    metrics = pipeline.interaction_metrics("disabled")
    assert metrics.status is SpeechInteractionStatus.TEXT_ONLY
    assert metrics.terminal_reason == "voice_disabled_or_unavailable"
    assert metrics.first_playback_started_at is None
    assert metrics.user_submit_to_first_playback_ms is None
    assert metrics.final_playback_completed_at is None


def test_c4_a_late_tts_success_after_activation_loss_is_cleanup_only(
    qapp: QApplication,
) -> None:
    activation_a = make_activation("activation-a")
    activation_b = make_activation("activation-b")
    authoritative = {activation_a}
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate in authoritative
    )
    begin_owned(pipeline, activation_a, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    old_request_id = request_ids(tts)[0]
    snapshot = pipeline.chunks_for_interaction("interaction-a")[0]

    assert snapshot.activation_id == activation_a.activation_id
    assert snapshot.speech_request_id is not None
    assert snapshot.speech_request_id != snapshot.request_id

    authoritative.clear()
    authoritative.add(activation_b)
    assert pipeline.invalidate_activation(activation_a.activation_id) == (
        "interaction-a",
    )
    begin_owned(pipeline, activation_b, "interaction-b")

    result = tts.succeed(old_request_id)

    assert pipeline.interaction_status("interaction-b") is SpeechInteractionStatus.ACTIVE
    assert queue.enqueued == []
    assert tts.discarded[-1] == (old_request_id, result.reservation_key)


def test_a2_completed_speech_execution_indexes_reclaim_into_bounded_history(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline()
    maximum_live_interactions = 0
    maximum_live_requests = 0
    maximum_live_submissions = 0
    maximum_live_playback = 0

    for index in range(300):
        interaction_id = f"bounded-{index}"
        begin(pipeline, interaction_id)
        stream_sentences(pipeline, 1, interaction_id)
        maximum_live_interactions = max(
            maximum_live_interactions,
            pipeline.live_interaction_count,
        )
        maximum_live_requests = max(
            maximum_live_requests,
            pipeline.live_request_index_count,
        )
        maximum_live_submissions = max(
            maximum_live_submissions,
            pipeline.live_submission_index_count,
        )
        request_id = request_ids(tts)[-1]
        tts.succeed(request_id)
        maximum_live_playback = max(
            maximum_live_playback,
            pipeline.live_playback_index_count,
        )
        queue.start()
        queue.finish()

    qapp.processEvents()

    assert pipeline.live_interaction_count == 0
    assert pipeline.live_request_index_count == 0
    assert pipeline.live_submission_index_count == 0
    assert pipeline.live_playback_index_count == 0
    assert (
        maximum_live_interactions,
        maximum_live_requests,
        maximum_live_submissions,
        maximum_live_playback,
    ) == (1, 1, 1, 1)
    assert pipeline._speech_requests == {}
    assert not pipeline._physical_tts_requests
    assert (
        pipeline.interaction_history_count
        == pipeline.interaction_history_limit
        == 256
    )
    assert len(pipeline._interactions) == pipeline.interaction_history_limit
    assert len(pipeline._requests) == pipeline.interaction_history_limit
    assert (
        pipeline.retired_request_identity_count
        == pipeline.retired_submission_limit
        == 256
    )
    assert pipeline.interaction_status("bounded-0") is None
    assert (
        pipeline.interaction_status("bounded-299")
        is SpeechInteractionStatus.COMPLETED
    )

    stale_result = TtsGenerationResult(
        "stale-reclaimed",
        Path("stale-reclaimed.wav"),
        1,
        0.1,
        "stale-reclaimed-key",
    )
    tts.generation_succeeded.emit(stale_result)
    tts.generation_failed.emit(
        TtsFailure("stale-reclaimed", "late", "late callback")
    )

    assert tts.discarded[-1] == (
        "stale-reclaimed",
        "stale-reclaimed-key",
    )
    assert pipeline.live_interaction_count == 0
    assert pipeline.live_request_index_count == 0
    assert pipeline.live_submission_index_count == 0
    assert pipeline.live_playback_index_count == 0


@pytest.mark.parametrize(
    "revocation_source",
    ["supersession", "same_character_reactivate", "failure", "shutdown"],
)
def test_a4_never_submitted_speech_resolves_and_reclaims_exact_indexes(
    qapp: QApplication,
    revocation_source: str,
) -> None:
    coordinator = CharacterActivationCoordinator()
    initial = coordinator.reactivate(voice_plan("a", "instructions-a")).attempt
    assert initial is not None
    bind_test_voice(initial)
    assert coordinator.commit(initial).outcome.value == "committed"
    tts = FakeTtsService()
    queue = FakePlaybackQueue()
    pipeline: AssistantSpeechPipeline
    captured_records = []
    replacement: list[ActivationAttempt] = []
    revoked = False

    def authorize(candidate: ActivationAttempt) -> bool:
        nonlocal revoked
        if not revoked and pipeline.live_submission_index_count == 1:
            revoked = True
            captured_records.append(next(iter(pipeline._submissions.values())))
            if revocation_source == "failure":
                assert coordinator.report_failure(
                    initial,
                    ActivationError(code="a4_failure", stage="speech_submit"),
                    cleanup_status=ActivationCleanupStatus.COMPLETE,
                )
            elif revocation_source == "shutdown":
                assert coordinator.begin_shutdown()
                pipeline.shutdown()
            else:
                result = coordinator.reactivate(
                    voice_plan(
                        "a" if revocation_source == "same_character_reactivate" else "b",
                        "replacement",
                    )
                )
                assert result.attempt is not None
                replacement.append(result.attempt)
        return coordinator.can_start_work(candidate)

    pipeline = AssistantSpeechPipeline(  # type: ignore[arg-type]
        tts,
        queue,
        activation_authorized=authorize,
    )
    begin_owned(pipeline, initial, "never-submitted-old")
    stream_sentences(pipeline, 1, "never-submitted-old")

    assert revoked
    assert len(captured_records) == 1
    old_record = captured_records[0]
    old_request_id = old_record.request_id
    assert old_request_id is not None
    assert not old_record.submission_started
    assert old_record.submission_resolved
    assert tts.requests == []
    assert tts.pending == []
    assert pipeline.interaction_status("never-submitted-old") is (
        SpeechInteractionStatus.CANCELLED
    )
    assert pipeline.live_interaction_count == 0
    assert pipeline.live_request_index_count == 0
    assert pipeline.live_submission_index_count == 0
    assert pipeline.live_playback_index_count == 0
    assert pipeline._speech_requests == {}
    assert not pipeline._physical_tts_requests

    # A delayed callback for the locally resolved correlation is inert.  When
    # the product lifecycle admits a replacement, its fresh ActivationId and
    # interaction remain independent of that stale textual request ID.
    tts.generation_failed.emit(TtsFailure(old_request_id, "late", "late callback"))
    if revocation_source == "failure":
        retry = coordinator.retry(initial).attempt
        assert retry is not None
        bind_test_voice(retry)
        replacement.append(retry)
    if replacement:
        fresh = replacement[0]
        assert fresh.activation_id != initial.activation_id
        assert fresh.admits_new_work
        if revocation_source != "failure":
            bind_test_voice(fresh)
        assert coordinator.commit(fresh).outcome.value == "committed"
        begin_owned(pipeline, fresh, "never-submitted-fresh")
        tts.generation_cancelled.emit(
            TtsCancellation(old_request_id, "late cancellation")
        )
        assert (
            pipeline.interaction_status("never-submitted-fresh")
            is SpeechInteractionStatus.ACTIVE
        )
        pipeline.cancel_interaction("never-submitted-fresh")
        assert pipeline.live_interaction_count == 0


def test_a4_deterministic_1000_mixed_speech_lifecycles_reclaim_all_indexes(
    qapp: QApplication,
) -> None:
    maximum = {
        "interactions": 0,
        "requests": 0,
        "submissions": 0,
        "physical_tts": 0,
        "playback": 0,
        "history": 0,
    }
    scenario_counts = {index: 0 for index in range(10)}

    for index in range(1_000):
        scenario = index % 10
        scenario_counts[scenario] += 1
        coordinator = CharacterActivationCoordinator()
        attempt = coordinator.reactivate(
            voice_plan("a", f"instructions-{index}")
        ).attempt
        assert attempt is not None
        bind_test_voice(attempt)
        assert coordinator.commit(attempt).outcome.value == "committed"
        tts = FakeTtsService()
        queue = FakePlaybackQueue()
        pipeline: AssistantSpeechPipeline
        revoked_at_final_boundary = False

        def authorize(candidate: ActivationAttempt) -> bool:
            nonlocal revoked_at_final_boundary
            if (
                scenario < 4
                and not revoked_at_final_boundary
                and pipeline.live_submission_index_count == 1
            ):
                revoked_at_final_boundary = True
                maximum["interactions"] = max(
                    maximum["interactions"], pipeline.live_interaction_count
                )
                maximum["requests"] = max(
                    maximum["requests"], pipeline.live_request_index_count
                )
                maximum["submissions"] = max(
                    maximum["submissions"], pipeline.live_submission_index_count
                )
                if scenario == 0:
                    coordinator.reactivate(
                        CharacterActivationPlan(
                            "b", "B", "supersession", None, None
                        )
                    )
                elif scenario == 1:
                    coordinator.reactivate(
                        CharacterActivationPlan(
                            "a", "A", "same-character", None, None
                        )
                    )
                elif scenario == 2:
                    assert coordinator.report_failure(
                        attempt,
                        ActivationError("stress_failure", "speech_submit"),
                        cleanup_status=ActivationCleanupStatus.COMPLETE,
                    )
                else:
                    assert coordinator.begin_shutdown()
                    pipeline.shutdown()
            return coordinator.can_start_work(candidate)

        pipeline = AssistantSpeechPipeline(  # type: ignore[arg-type]
            tts,
            queue,
            activation_authorized=authorize,
        )
        interaction_id = f"a4-mixed-{index}"
        begin_owned(pipeline, attempt, interaction_id)
        stream_sentences(pipeline, 1, interaction_id)

        maximum["interactions"] = max(
            maximum["interactions"], pipeline.live_interaction_count
        )
        maximum["requests"] = max(
            maximum["requests"], pipeline.live_request_index_count
        )
        maximum["submissions"] = max(
            maximum["submissions"], pipeline.live_submission_index_count
        )
        maximum["physical_tts"] = max(
            maximum["physical_tts"], len(pipeline._physical_tts_requests)
        )

        if scenario < 4:
            assert revoked_at_final_boundary
            assert tts.requests == []
        else:
            request_id = request_ids(tts)[0]
            if scenario in {4, 9}:
                tts.succeed(request_id)
                maximum["playback"] = max(
                    maximum["playback"], pipeline.live_playback_index_count
                )
                queue.start()
                queue.finish()
            elif scenario == 5:
                tts.fail(request_id, physically_complete=False)
                assert pipeline.live_interaction_count == 1
                assert len(pipeline._physical_tts_requests) == 1
                tts.complete_physically(request_id)
            elif scenario == 6:
                pipeline.cancel_interaction(interaction_id)
            elif scenario == 7:
                coordinator.reactivate(
                    CharacterActivationPlan("b", "B", "supersession", None, None)
                )
                pipeline.invalidate_activation(attempt.activation_id)
            else:
                pipeline.shutdown()

        qapp.processEvents()
        maximum["history"] = max(
            maximum["history"], pipeline.interaction_history_count
        )
        assert pipeline.live_interaction_count == 0
        assert pipeline.live_request_index_count == 0
        assert pipeline.live_submission_index_count == 0
        assert pipeline.live_playback_index_count == 0
        assert pipeline._speech_requests == {}
        assert not pipeline._physical_tts_requests
        assert pipeline.interaction_history_count <= pipeline.interaction_history_limit

    assert scenario_counts == {index: 100 for index in range(10)}
    assert maximum == {
        "interactions": 1,
        "requests": 1,
        "submissions": 1,
        "physical_tts": 1,
        "playback": 1,
        "history": 1,
    }


def test_c4_speech_admission_requires_exact_immutable_chat_owner(
    qapp: QApplication,
) -> None:
    activation = make_activation("activation-a")
    authoritative = {activation}
    pipeline, _tts, _queue = make_pipeline(
        activation_authorized=lambda candidate: candidate in authoritative
    )

    assert not pipeline.begin_interaction(
        "missing-owner",
        chat_request=None,
        reference_audio=Path("voice.wav"),
    )
    chat_request = ActivationOwnedChatRequest("interaction-a", activation)
    ownership = SpeechInteractionOwnership(chat_request)
    with pytest.raises(FrozenInstanceError):
        ownership.interaction_id = "rewritten"  # type: ignore[misc]
    assert not pipeline.begin_interaction(
        "mismatched-interaction",
        chat_request=chat_request,
        reference_audio=Path("voice.wav"),
    )

    authoritative.clear()
    assert not pipeline.begin_interaction(
        "interaction-a",
        chat_request=chat_request,
        reference_audio=Path("voice.wav"),
    )


def test_c4_b_late_tts_failure_cannot_mutate_new_activation(
    qapp: QApplication,
) -> None:
    activation_a = make_activation("activation-a")
    activation_b = make_activation("activation-b")
    authoritative = {activation_a}
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate in authoritative
    )
    begin_owned(pipeline, activation_a, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    old_request_id = request_ids(tts)[0]

    authoritative.clear()
    authoritative.add(activation_b)
    pipeline.invalidate_activation(activation_a.activation_id)
    begin_owned(pipeline, activation_b, "interaction-b")
    tts.fail(old_request_id)

    assert pipeline.interaction_status("interaction-b") is SpeechInteractionStatus.ACTIVE
    assert pipeline.current_interaction_id == "interaction-b"
    assert queue.enqueued == []


def test_c4_c_success_reentry_rechecks_authority_before_playback_enqueue(
    qapp: QApplication,
) -> None:
    activation_a = make_activation("activation-a")
    activation_b = make_activation("activation-b")
    authoritative = {activation_a}
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate in authoritative
    )
    begin_owned(pipeline, activation_a, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    old_request_id = request_ids(tts)[0]
    nested: list[bool] = []

    def supersede_during_reference(_request_id: str, _path: Path) -> None:
        if nested:
            return
        authoritative.clear()
        authoritative.add(activation_b)
        pipeline.invalidate_activation(activation_a.activation_id)
        nested.append(
            pipeline.begin_interaction(
                "interaction-b",
                chat_request=registered_request(activation_b, "interaction-b"),
                reference_audio=Path("voice-b.wav"),
            )
        )

    tts.on_reference = supersede_during_reference
    result = tts.succeed(old_request_id)

    assert nested == [True]
    assert pipeline.current_interaction_id == "interaction-b"
    assert queue.enqueued == []
    assert result.output_path.resolve() in tts.released


def test_c4_d_playing_activation_is_logically_stopped_on_invalidation(
    qapp: QApplication,
) -> None:
    activation_a = make_activation("activation-a")
    authoritative = {activation_a}
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate in authoritative
    )
    begin_owned(pipeline, activation_a, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    tts.succeed(request_ids(tts)[0])
    item = queue.enqueued[0]
    queue.start()

    authoritative.clear()
    pipeline.invalidate_activation(activation_a.activation_id)

    assert pipeline.interaction_status("interaction-a") is SpeechInteractionStatus.CANCELLED
    assert queue.cancel_calls[-1] == (item.item_id,)
    assert pipeline.chunks_for_interaction("interaction-a")[0].status is SpeechChunkStatus.CANCELLED


def test_c4_e_late_old_finish_cannot_clear_new_playback(
    qapp: QApplication,
) -> None:
    activation_a = make_activation("activation-a")
    activation_b = make_activation("activation-b")
    authoritative = {activation_a}
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate in authoritative
    )
    begin_owned(pipeline, activation_a, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    tts.succeed(request_ids(tts)[0])
    old_item = queue.enqueued[0]
    queue.start()

    authoritative.clear()
    authoritative.add(activation_b)
    pipeline.invalidate_activation(activation_a.activation_id)
    begin_owned(pipeline, activation_b, "interaction-b")
    stream_sentences(pipeline, 1, "interaction-b")
    tts.succeed(request_ids(tts)[-1])
    new_item = queue.enqueued[0]
    queue.start()

    old_ownership = playback_ownership_for(old_item)
    queue.item_terminal.emit(
        PlaybackQueueTerminal(
            old_item,
            f"play-{old_item.item_id}",
            "completed",
            ownership=old_ownership,
        )
    )

    assert pipeline.current_interaction_id == "interaction-b"
    assert pipeline.chunks_for_interaction("interaction-b")[0].status is SpeechChunkStatus.PLAYING
    assert queue.enqueued == [new_item]


def test_c4_f_late_old_source_release_cannot_release_new_artifact(
    qapp: QApplication,
) -> None:
    activation_a = make_activation("activation-a")
    activation_b = make_activation("activation-b")
    authoritative = {activation_a}
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate in authoritative
    )
    begin_owned(pipeline, activation_a, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    old_result = tts.succeed(request_ids(tts)[0])
    old_item = queue.enqueued[0]
    queue.start()

    authoritative.clear()
    authoritative.add(activation_b)
    pipeline.invalidate_activation(activation_a.activation_id)
    begin_owned(pipeline, activation_b, "interaction-b")
    stream_sentences(pipeline, 1, "interaction-b")
    new_result = tts.succeed(request_ids(tts)[-1])
    new_item = queue.enqueued[0]
    queue.start()

    queue.item_released.emit(
        PlaybackQueueReleased(
            old_item,
            f"play-{old_item.item_id}",
            playback_ownership_for(old_item),
        )
    )

    assert old_result.output_path.resolve() in tts.released
    assert new_result.output_path.resolve() not in tts.released
    assert queue.enqueued == [new_item]
    assert pipeline.chunks_for_interaction("interaction-b")[0].status is SpeechChunkStatus.PLAYING


def test_c4_g_cancelled_active_tts_success_never_plays(
    qapp: QApplication,
) -> None:
    activation_a = make_activation("activation-a")
    authoritative = {activation_a}
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate in authoritative
    )
    begin_owned(pipeline, activation_a, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    request_id = request_ids(tts)[0]

    pipeline.cancel_interaction("interaction-a")
    result = tts.succeed(request_id)

    assert queue.enqueued == []
    assert tts.discarded[-1] == (request_id, result.reservation_key)
    assert pipeline.interaction_status("interaction-a") is SpeechInteractionStatus.CANCELLED


def test_c4_h_same_activation_old_interaction_cannot_affect_newer_playback(
    qapp: QApplication,
) -> None:
    activation = make_activation("activation-a")
    authoritative = {activation}
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate in authoritative
    )
    begin_owned(pipeline, activation, "interaction-old")
    stream_sentences(pipeline, 1, "interaction-old")
    tts.succeed(request_ids(tts)[0])
    old_item = queue.enqueued[0]
    queue.start()

    begin_owned(pipeline, activation, "interaction-new")
    stream_sentences(pipeline, 1, "interaction-new")
    tts.succeed(request_ids(tts)[-1])
    new_item = queue.enqueued[0]
    queue.start()

    queue.item_terminal.emit(
        PlaybackQueueTerminal(
            old_item,
            f"play-{old_item.item_id}",
            "completed",
            ownership=playback_ownership_for(old_item),
        )
    )

    assert pipeline.current_interaction_id == "interaction-new"
    assert pipeline.chunks_for_interaction("interaction-new")[0].status is SpeechChunkStatus.PLAYING
    assert queue.enqueued == [new_item]


def test_c4_i_shutdown_rejects_new_speech_and_late_success_is_cleanup_only(
    qapp: QApplication,
) -> None:
    activation_a = make_activation("activation-a")
    activation_b = make_activation("activation-b")
    authoritative = {activation_a, activation_b}
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate in authoritative
    )
    begin_owned(pipeline, activation_a, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    request_id = request_ids(tts)[0]

    pipeline.shutdown()
    accepted = pipeline.begin_interaction(
        "interaction-b",
        chat_request=ActivationOwnedChatRequest("interaction-b", activation_b),
        reference_audio=Path("voice-b.wav"),
    )
    result = tts.succeed(request_id)

    assert not accepted
    assert queue.enqueued == []
    assert tts.discarded[-1] == (request_id, result.reservation_key)
    assert pipeline.interaction_status("interaction-b") is None


def test_c4f2_playback_authorization_rechecks_pipeline_after_admission_close(
    qapp: QApplication,
) -> None:
    activation = make_activation("activation-a")
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate is activation
    )
    begin_owned(pipeline, activation, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    tts.succeed(request_ids(tts)[0])
    item = queue.enqueued[0]
    calls = 0

    def close_admission(_candidate: ActivationAttempt) -> bool:
        nonlocal calls
        calls += 1
        pipeline.close_admission()
        return True

    pipeline._activation_authorized = close_admission

    assert item._start_authorized is not None
    assert not item._start_authorized()
    assert calls == 1

    pipeline.shutdown()
    assert pipeline.is_quiescent()


def test_c4f2_pipeline_close_during_player_final_authorization_prevents_backend(
    qapp: QApplication,
) -> None:
    class AuthorizingPlayer(QObject):
        playback_attempt_started = Signal(object)
        playback_terminal = Signal(object)
        source_released = Signal(object)
        source_release_failed = Signal(object)

        def __init__(self) -> None:
            super().__init__()
            self.backend_play_count = 0

        def play(
            self,
            _path: Path,
            *,
            playback_id: str,
            start_authorized: object,
        ) -> bool:
            assert playback_id
            assert callable(start_authorized)
            if not start_authorized():
                return False
            self.backend_play_count += 1
            return True

        def stop(self, **_kwargs: object) -> None:
            pass

    activation = make_activation("activation-a")
    tts = FakeTtsService()
    player = AuthorizingPlayer()
    queue = AudioPlaybackQueue(player)  # type: ignore[arg-type]
    pipeline = AssistantSpeechPipeline(
        tts,
        queue,
        activation_authorized=lambda candidate: candidate is activation,
    )
    begin_owned(pipeline, activation, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    tts.succeed(request_ids(tts)[0])
    calls = 0

    def close_on_player_authorization(candidate: ActivationAttempt) -> bool:
        nonlocal calls
        calls += 1
        if calls == 2:
            pipeline.close_admission()
        return candidate is activation

    pipeline._activation_authorized = close_on_player_authorization
    qapp.processEvents()
    qapp.processEvents()

    assert calls == 2
    assert player.backend_play_count == 0
    assert queue.current is None
    assert queue.is_quiescent()
    assert pipeline.is_quiescent()


def test_c4f2_playback_authorization_rechecks_pipeline_after_shutdown(
    qapp: QApplication,
) -> None:
    activation = make_activation("activation-a")
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate is activation
    )
    begin_owned(pipeline, activation, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    tts.succeed(request_ids(tts)[0])
    item = queue.enqueued[0]

    def shutdown(_candidate: ActivationAttempt) -> bool:
        pipeline.shutdown()
        return True

    pipeline._activation_authorized = shutdown

    assert item._start_authorized is not None
    assert not item._start_authorized()
    assert pipeline.current_interaction_id is None
    assert pipeline.interaction_status("interaction-a") is SpeechInteractionStatus.CANCELLED
    assert pipeline.is_quiescent()


def test_c4f2_playback_authorization_denies_superseded_exact_speech(
    qapp: QApplication,
) -> None:
    activation = make_activation("activation-a")
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate is activation
    )
    begin_owned(pipeline, activation, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    tts.succeed(request_ids(tts)[0])
    item = queue.enqueued[0]
    entered = False
    nested: list[bool] = []

    def supersede(_candidate: ActivationAttempt) -> bool:
        nonlocal entered
        if not entered:
            entered = True
            nested.append(
                pipeline.begin_interaction(
                    "interaction-b",
                    chat_request=registered_request(activation, "interaction-b"),
                    reference_audio=Path("voice-b.wav"),
                )
            )
        return True

    pipeline._activation_authorized = supersede

    assert item._start_authorized is not None
    assert not item._start_authorized()
    assert nested == [True]
    assert pipeline.current_interaction_id == "interaction-b"
    assert pipeline.interaction_status("interaction-a") is SpeechInteractionStatus.CANCELLED
    assert pipeline.interaction_status("interaction-b") is SpeechInteractionStatus.ACTIVE


def test_c4f2_playback_authorization_allows_unchanged_exact_state(
    qapp: QApplication,
) -> None:
    activation = make_activation("activation-a")
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate is activation
    )
    begin_owned(pipeline, activation, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    tts.succeed(request_ids(tts)[0])
    item = queue.enqueued[0]
    calls = 0

    def authorize(candidate: ActivationAttempt) -> bool:
        nonlocal calls
        calls += 1
        return candidate is activation

    pipeline._activation_authorized = authorize

    assert item._start_authorized is not None
    assert item._start_authorized()
    assert calls == 1


def test_c4f2_begin_authorization_shutdown_cannot_commit_stale_interaction(
    qapp: QApplication,
) -> None:
    activation = make_activation("activation-a")
    tts = FakeTtsService()
    queue = FakePlaybackQueue()
    pipeline: AssistantSpeechPipeline

    def shutdown(_candidate: ActivationAttempt) -> bool:
        pipeline.shutdown()
        return True

    pipeline = AssistantSpeechPipeline(
        tts,
        queue,  # type: ignore[arg-type]
        activation_authorized=shutdown,
    )

    assert not pipeline.begin_interaction(
        "interaction-a",
        chat_request=registered_request(activation, "interaction-a"),
        reference_audio=Path("voice-a.wav"),
    )
    assert pipeline.current_interaction_id is None
    assert pipeline.interaction_status("interaction-a") is None
    assert pipeline.is_quiescent()

    pipeline.shutdown()
    assert pipeline.is_quiescent()


def test_c4f2_nested_same_activation_newer_begin_wins(
    qapp: QApplication,
) -> None:
    activation = make_activation("activation-a")
    tts = FakeTtsService()
    queue = FakePlaybackQueue()
    pipeline: AssistantSpeechPipeline
    entered = False
    nested: list[bool] = []

    def authorize(_candidate: ActivationAttempt) -> bool:
        nonlocal entered
        if not entered:
            entered = True
            nested.append(
                pipeline.begin_interaction(
                    "interaction-b",
                    chat_request=registered_request(activation, "interaction-b"),
                    reference_audio=Path("voice-b.wav"),
                )
            )
        return True

    pipeline = AssistantSpeechPipeline(
        tts,
        queue,  # type: ignore[arg-type]
        activation_authorized=authorize,
    )

    assert not pipeline.begin_interaction(
        "interaction-a",
        chat_request=registered_request(activation, "interaction-a"),
        reference_audio=Path("voice-a.wav"),
    )
    assert nested == [True]
    assert pipeline.current_interaction_id == "interaction-b"
    assert pipeline.interaction_status("interaction-a") is None
    assert pipeline.interaction_status("interaction-b") is SpeechInteractionStatus.ACTIVE
    assert sum(
        interaction.status is SpeechInteractionStatus.ACTIVE
        for interaction in pipeline._interactions.values()
    ) == 1


def test_c4f2_rejected_nested_different_activation_does_not_supersede_begin(
    qapp: QApplication,
) -> None:
    activation_a = make_activation("activation-a")
    activation_b = make_activation("activation-b")
    tts = FakeTtsService()
    queue = FakePlaybackQueue()
    pipeline: AssistantSpeechPipeline
    entered = False
    nested: list[bool] = []

    def authorize(candidate: ActivationAttempt) -> bool:
        nonlocal entered
        if candidate is activation_a and not entered:
            entered = True
            nested.append(
                pipeline.begin_interaction(
                    "interaction-b",
                    chat_request=registered_request(activation_b, "interaction-b"),
                    reference_audio=Path("voice-b.wav"),
                )
            )
        return candidate is activation_a

    pipeline = AssistantSpeechPipeline(
        tts,
        queue,  # type: ignore[arg-type]
        activation_authorized=authorize,
    )

    assert pipeline.begin_interaction(
        "interaction-a",
        chat_request=registered_request(activation_a, "interaction-a"),
        reference_audio=Path("voice-a.wav"),
    )
    assert nested == [False]
    assert pipeline.current_interaction_id == "interaction-a"
    assert pipeline.interaction_status("interaction-b") is None


def test_c4f2_normal_owned_begin_still_succeeds(qapp: QApplication) -> None:
    activation = make_activation("activation-a")
    pipeline, _tts, _queue = make_pipeline(
        activation_authorized=lambda candidate: candidate is activation
    )

    assert pipeline.begin_interaction(
        "interaction-a",
        chat_request=registered_request(activation, "interaction-a"),
        reference_audio=Path("voice-a.wav"),
    )
    assert pipeline.current_interaction_id == "interaction-a"
    assert pipeline.interaction_status("interaction-a") is SpeechInteractionStatus.ACTIVE


def test_c4_f1_reference_failure_has_no_phantom_playback_responsibility(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline()
    begin(pipeline)
    stream_sentences(pipeline, 1)
    request_id = request_ids(tts)[0]
    tts.reference_result = False

    result = tts.succeed(request_id)
    pipeline.shutdown()

    assert queue.enqueued == []
    assert pipeline._playback_items == {}
    assert tts.released == []
    assert tts.discarded == [(request_id, result.reservation_key)]
    assert pipeline.is_quiescent()


def test_c4f3_reference_failure_after_admission_reentry_still_discards_output(
    qapp: QApplication,
) -> None:
    pipeline, tts, queue = make_pipeline()
    begin(pipeline)
    stream_sentences(pipeline, 1)
    request_id = request_ids(tts)[0]
    tts.reference_result = False
    tts.on_reference = lambda _request_id, _path: pipeline.close_admission()

    result = tts.succeed(request_id)

    assert queue.enqueued == []
    assert tts.discarded == [(request_id, result.reservation_key)]
    assert pipeline.interaction_status("A") is SpeechInteractionStatus.FAILED
    assert pipeline.is_quiescent()


def test_c4_f1_duplicate_success_preserves_first_artifact_owner(
    qapp: QApplication,
) -> None:
    activation = make_activation("activation-a")
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate is activation
    )
    begin_owned(pipeline, activation, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    request_id = request_ids(tts)[0]

    result = tts.succeed(request_id)
    item = queue.enqueued[0]
    first_owner = item.artifact_ownership
    assert first_owner is not None

    tts.succeed(request_id, result.output_path)

    record = pipeline._interactions["interaction-a"].chunks[0]
    assert record.artifact_ownership is first_owner
    assert queue.enqueued == [item]

    queue.start()
    queue.finish()
    pipeline.shutdown()

    assert tts.released == [result.output_path.resolve()]
    assert pipeline.is_quiescent()


def test_c4_f1_cancel_duplicate_and_delayed_release_converge(
    qapp: QApplication,
) -> None:
    class DelayedReleaseQueue(FakePlaybackQueue):
        def __init__(self) -> None:
            super().__init__()
            self.current: PlaybackQueueItem | None = None

        def start(self, position: int = 0) -> None:
            self.current = self.enqueued[position]
            playback_id = f"play-{self.current.item_id}"
            self.item_started.emit(
                PlaybackQueueStarted(
                    self.current,
                    playback_id,
                    playback_ownership_for(self.current),
                )
            )

        def cancel_items(
            self,
            item_ids: tuple[str, ...],
        ) -> tuple[PlaybackQueueItem, ...]:
            self.cancel_calls.append(tuple(item_ids))
            current = self.current
            if current is None or current.item_id not in item_ids:
                return super().cancel_items(item_ids)
            playback_id = f"play-{current.item_id}"
            self.item_terminal.emit(
                PlaybackQueueTerminal(
                    current,
                    playback_id,
                    "cancelled",
                    "item_cancelled",
                    ownership=playback_ownership_for(current),
                )
            )
            return (current,)

        def release_current(self) -> None:
            current = self.current
            assert current is not None
            self.current = None
            self.enqueued.remove(current)
            self.item_released.emit(
                PlaybackQueueReleased(
                    current,
                    f"play-{current.item_id}",
                    playback_ownership_for(current),
                )
            )

    activation = make_activation("activation-a")
    tts = FakeTtsService()
    queue = DelayedReleaseQueue()
    pipeline = AssistantSpeechPipeline(
        tts,
        queue,  # type: ignore[arg-type]
        activation_authorized=lambda candidate: candidate is activation,
    )
    begin_owned(pipeline, activation, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    request_id = request_ids(tts)[0]
    result = tts.succeed(request_id)
    queue.start()
    first_owner = queue.current.artifact_ownership

    pipeline.cancel_interaction("interaction-a")
    tts.succeed(request_id, result.output_path)

    record = pipeline._interactions["interaction-a"].chunks[0]
    assert record.artifact_ownership is first_owner
    assert len(queue.enqueued) == 1
    assert tts.released == []

    queue.release_current()
    pipeline.shutdown()

    assert tts.released == [result.output_path.resolve()]
    assert pipeline.is_quiescent()


def test_c4f3_enqueue_reservation_blocks_direct_reentry(
    qapp: QApplication,
) -> None:
    activation = make_activation("activation-a")
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate is activation
    )
    begin_owned(pipeline, activation, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    request_id = request_ids(tts)[0]
    reentered = False

    def authorize(candidate: ActivationAttempt) -> bool:
        nonlocal reentered
        record = pipeline._interactions["interaction-a"].chunks[0]
        if (
            record.status is SpeechChunkStatus.READY
            and record.enqueue_reservation is not None
            and not reentered
        ):
            reentered = True
            tts.complete_physically(request_id)
        return candidate is activation

    pipeline._activation_authorized = authorize
    result = tts.succeed(request_id)
    record = pipeline._interactions["interaction-a"].chunks[0]
    committed_id = record.playback_item_id

    assert reentered
    assert len(queue.enqueued) == 1
    interaction = pipeline._interactions["interaction-a"]
    assert interaction.next_playback_index == 1
    assert committed_id == queue.enqueued[0].item_id
    assert record.enqueue_reservation is None

    queue.start()
    queue.finish()
    pipeline.shutdown()

    assert record.playback_item_id == committed_id
    assert tts.released == [result.output_path.resolve()]
    assert pipeline.is_quiescent()


def test_c4f3_real_queue_keeps_output_until_exact_playback_release(
    qapp: QApplication,
    tmp_path: Path,
) -> None:
    class HeldReleaseBackend(QObject):
        errorOccurred = Signal(object, str)
        playbackStateChanged = Signal(object)
        mediaStatusChanged = Signal(object)
        positionChanged = Signal(int)

        def setAudioOutput(self, _output: object) -> None:
            pass

        def setSource(self, _source: QUrl) -> None:
            pass

        def play(self) -> None:
            self.playbackStateChanged.emit(
                QMediaPlayer.PlaybackState.PlayingState
            )

        def stop(self) -> None:
            self.playbackStateChanged.emit(
                QMediaPlayer.PlaybackState.StoppedState
            )

        def deleteLater(self) -> None:
            pass

    activation = make_activation("activation-a")
    tts = FakeTtsService()
    backend = HeldReleaseBackend()
    release_callbacks: list[object] = []
    player = AudioPlayer(
        media_player=backend,  # type: ignore[arg-type]
        audio_output=QObject(),  # type: ignore[arg-type]
        backend_destroyed_connector=lambda _backend, callback: (
            release_callbacks.append(callback)
        ),
    )
    queue = AudioPlaybackQueue(player)
    pipeline = AssistantSpeechPipeline(
        tts,
        queue,
        activation_authorized=lambda candidate: candidate is activation,
    )
    begin_owned(pipeline, activation, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    request_id = request_ids(tts)[0]
    reentered = False

    def authorize(candidate: ActivationAttempt) -> bool:
        nonlocal reentered
        record = pipeline._interactions["interaction-a"].chunks[0]
        if (
            record.status is SpeechChunkStatus.READY
            and record.enqueue_reservation is not None
            and not reentered
        ):
            reentered = True
            tts.complete_physically(request_id)
        return candidate is activation

    pipeline._activation_authorized = authorize
    output = tmp_path / "held-exact-playback.wav"
    output.write_bytes(b"wav")
    tts.succeed(request_id, output)
    qapp.processEvents()

    record = pipeline._interactions["interaction-a"].chunks[0]
    assert reentered
    assert record.status is SpeechChunkStatus.PLAYING
    assert queue.current is not None
    assert queue.pending == ()
    assert len(release_callbacks) == 1

    pipeline.cancel_interaction("interaction-a")
    pipeline.close_admission()

    assert tts.released == []
    assert not pipeline.is_quiescent()
    assert not queue.is_quiescent()
    assert not player.is_quiescent()

    release_callback = release_callbacks[0]
    assert callable(release_callback)
    release_callback()
    qapp.processEvents()

    assert tts.released == [output.resolve()]
    assert pipeline.is_quiescent()
    assert queue.is_quiescent()
    assert player.is_quiescent()


def test_c4f3_invalidated_enqueue_reservation_aborts_without_phantom_wait(
    qapp: QApplication,
) -> None:
    activation = make_activation("activation-a")
    pipeline, tts, queue = make_pipeline(
        activation_authorized=lambda candidate: candidate is activation
    )
    begin_owned(pipeline, activation, "interaction-a")
    stream_sentences(pipeline, 1, "interaction-a")
    request_id = request_ids(tts)[0]

    def cancel_when_reserved(candidate: ActivationAttempt) -> bool:
        record = pipeline._interactions["interaction-a"].chunks[0]
        if (
            record.status is SpeechChunkStatus.READY
            and record.enqueue_reservation is not None
        ):
            pipeline.cancel_interaction("interaction-a")
        return candidate is activation

    pipeline._activation_authorized = cancel_when_reserved
    result = tts.succeed(request_id)
    record = pipeline._interactions["interaction-a"].chunks[0]

    assert queue.enqueued == []
    assert record.playback_item_id is None
    assert record.enqueue_reservation is None
    assert pipeline._interactions["interaction-a"].next_playback_index == 0
    assert tts.discarded == [(request_id, result.reservation_key)]
    assert tts.released == []

    pipeline.shutdown()
    assert pipeline.is_quiescent()


def test_warm_stream_dispatches_tts_before_final_reply_signal(
    qapp: QApplication,
) -> None:
    pipeline, tts, _queue = make_pipeline()
    begin(pipeline)

    pipeline.feed_delta("A", SENTENCES[0] + "次の")

    assert [request["text"] for request in tts.requests] == [SENTENCES[0]]
    assert not pipeline._interactions["A"].stream_finished
