from __future__ import annotations

import json
import random
import sys
import time
from collections import Counter, deque
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QEventLoop,
    QObject,
    QProcess,
    QTimer,
    Signal,
)
from PySide6.QtWidgets import QApplication

from app.models.character_activation import (
    ActivationCleanupStatus,
    ActivationError,
    CharacterActivationPlan,
)
from app.models.character_profile import CharacterProfile
from app.models.voice_profile import ResolvedNeutralVoiceProfile, ResolvedVoiceProfile
from app.models.character_session import (
    CharacterPreloadAttemptPhase,
    CharacterSessionState,
)
from app.services.assistant_speech_pipeline import (
    AssistantSpeechPipeline,
    SpeechChunkStatus,
    SpeechInteractionStatus,
)
from app.services.audio_playback_queue import PlaybackQueueItem, PlaybackQueueTerminal
from app.services.character_activation_coordinator import (
    ActivationAttempt,
    CharacterActivationCoordinator,
)
from app.services.character_activation_orchestrator import (
    CharacterActivationOrchestrator,
)
from app.services.character_session_manager import (
    CharacterSessionManager,
    CloseRequestResult,
    SessionBeginResult,
)
from app.services.owned_wav_registry import (
    OwnedWavFact,
    OwnedWavLimitExceeded,
    OwnedWavRegistry,
    OwnedWavState,
    OwnershipBoundaryError,
)
from app.services.tts_service import (
    ActivationOwnedTtsRequestContext,
    CHARACTER_SESSIONS_CAPABILITY,
    REQUIRED_CHARACTER_SESSION_CAPABILITIES,
    CancelPendingResult,
    PreparedVoiceBinding,
    TtsAcceptedRequestIdentity,
    TtsCancellation,
    TtsCharacterClaimCancellation,
    TtsCharacterClaimFailure,
    TtsCharacterClaimResult,
    TtsCharacterVoice,
    TtsFailure,
    TtsGenerationResult,
    TtsOutputCleanupState,
    TtsPreloadAcceptance,
    TtsPreloadCancellation,
    TtsPreloadFailure,
    TtsPreloadPhysicalState,
    TtsPreloadResult,
    TtsPreloadState,
    TtsPreloadWorkerMaterialized,
    TtsPrepareCancellation,
    TtsPrepareFailure,
    TtsPrepareResult,
    TtsPreparedVoiceBindingInvalidated,
    TtsRuntimeLost,
    TtsRuntimeRetired,
    TtsService,
    VoiceReferenceSnapshot,
    _WorkerGenerationRecord,
    _WorkerGenerationTransition,
    _WorkerLifecycle,
    _QueuedCharacterClaimRequest,
    _QueuedPrepareVoiceRequest,
)
from app.services.voice_profile_loader import VoiceProfileLoader


def test_e4_09_11_speech_tts_start_checks_exact_voice_at_each_boundary(
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    coordinator = CharacterActivationCoordinator()
    text = coordinator.reactivate(
        CharacterActivationPlan("a", "A", "text", None, None)
    ).attempt
    assert text is not None
    assert coordinator.commit(text).outcome.value == "committed"
    text_context = ActivationOwnedTtsRequestContext.capture_speech(
        text, operation_id="e4-text-tts"
    )
    assert not text_context.is_open
    service.generate(
        "forbidden speech", reference_audio, request_id="e4-text-tts",
        activation_context=text_context,
    )
    assert service.queued_request_count == 0
    assert service.live_request_count == 0
    with pytest.raises(ValueError, match="requires voice authority"):
        service.generate(
            "generic context cannot bypass voice",
            reference_audio,
            request_id="e4-generic-tts",
            activation_context=ActivationOwnedTtsRequestContext.capture(
                text, operation_id="e4-generic-tts"
            ),
        )
    assert service.queued_request_count == 0

    voice_plan = CharacterActivationPlan(
        "a", "A", "voice",
        ResolvedVoiceProfile(
            "voice-a", 1,
            ResolvedNeutralVoiceProfile(reference_audio, {}, {}),
        ),
        None,
    )
    voice = coordinator.reactivate(voice_plan).attempt
    assert voice is not None
    ready = [True]
    voice.voice_authority.bind_readiness(lambda: ready[0])
    assert coordinator.commit(voice).outcome.value == "committed"
    monkeypatch.setattr(service, "_explicit_session_is_current", lambda **_: True)
    context = ActivationOwnedTtsRequestContext.capture_speech(
        voice, operation_id="e4-voice-tts", character_session_id="e4-session"
    )
    service.generate(
        "permitted speech", reference_audio, request_id="e4-voice-tts",
        character_session_id="e4-session", worker_generation=1,
        runtime_generation="e4-runtime",
        activation_context=context,
    )
    assert service.queued_request_count == 1
    request = service._queue[0]
    assert service._try_commit_request_start(request, "queue-selection")
    assert service._try_commit_request_start(request, "worker-allocation")
    ready[0] = False
    assert not service._try_commit_request_start(request, "process-start")
    ready[0] = True
    assert coordinator.begin_shutdown()
    assert not service._try_commit_request_start(request, "wire-send")
    assert service.cancel_pending(("e4-voice-tts",)).removed_pending_ids == (
        "e4-voice-tts",
    )


def test_e4_voice_setup_uses_general_admission_before_speech_readiness(
    service_factory,
    tmp_path: Path,
) -> None:
    service = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    coordinator = CharacterActivationCoordinator()
    plan = manager.resolve_activation(profiles["a"])
    attempt = coordinator.reactivate(plan).attempt
    assert attempt is not None
    session = manager.reserve_session(plan)
    assert manager.bind_work_admission(
        session, attempt, coordinator.can_start_work
    )
    assert not attempt.voice_authority.is_open
    context = manager._activation_context(session, "setup-request")
    assert context is not None
    assert context.voice_authority is None
    assert context.is_open
    assert context.try_commit("queue-selection")


PROJECT_ROOT = Path(__file__).resolve().parents[1]
FAKE_WORKER = PROJECT_ROOT / "tests" / "fixtures" / "fake_tts_worker.py"
TEST_OPERATION_TIMEOUT_MS = 10_000
TEST_WAIT_TIMEOUT_SECONDS = 15.0
TEST_STRESS_WAIT_TIMEOUT_SECONDS = 30.0


class RecordingPlaybackQueue(QObject):
    item_started = Signal(object)
    item_released = Signal(object)
    item_terminal = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.enqueued: list[PlaybackQueueItem] = []
        self.clear_calls = 0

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
                path.expanduser().resolve(strict=False),
                artifact_ownership,  # type: ignore[arg-type]
                start_authorized,  # type: ignore[arg-type]
            )
        )
        return item_id

    def clear_and_stop(self) -> None:
        self.clear_calls += 1


class SequenceTimer:
    def __init__(self, values: list[float]) -> None:
        self._values: Iterator[float] = iter(values)

    def __call__(self) -> float:
        return next(self._values)


def wait_until(
    qapp: QApplication,
    predicate: Callable[[], bool],
    *,
    timeout: float = TEST_WAIT_TIMEOUT_SECONDS,
) -> None:
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    assert predicate(), "condition was not reached before timeout"


def wait_for_signal_condition(
    signal,
    predicate: Callable[[], bool],
    *,
    timeout_ms: int = TEST_OPERATION_TIMEOUT_MS,
) -> None:
    """Wait on Qt notifications without polling or sleeping."""

    if predicate():
        return
    loop = QEventLoop()
    timer = QTimer()
    timer.setSingleShot(True)

    def check_condition(*_args: object) -> None:
        if predicate():
            loop.quit()

    signal.connect(check_condition)
    timer.timeout.connect(loop.quit)
    timer.start(timeout_ms)
    QTimer.singleShot(0, check_condition)
    try:
        loop.exec()
    finally:
        timer.stop()
        signal.disconnect(check_condition)
    assert predicate(), "condition was not reached before signal timeout"


def service_is_quiescent(service: TtsService) -> bool:
    worker = service._current_worker
    worker_timers = () if worker is None else (
        worker.start_timer,
        worker.request_timer,
        worker.shutdown_timer,
        worker.forced_stop_timer,
    )
    return (
        service._process.state() == QProcess.ProcessState.NotRunning
        and all(
            process.state() == QProcess.ProcessState.NotRunning
            for process in service.findChildren(QProcess)
        )
        and not any(
            timer is not None and timer.isActive() for timer in worker_timers
        )
        and not any(timer.isActive() for timer in service.findChildren(QTimer))
        and service._active is None
        and not service._queue
        and not service._terminal_batches
        and not service._accepted_requests
        and not service._output_obligations
        and service._generation_transition is None
        and not service._dispatching
        and not service._dispatch_scheduled
        and not service._forced_stopping
        and service._shutdown_finished_emitted
    )


def dispatched_request_counts(stderr_chunks: list[str]) -> Counter[str]:
    request_ids: list[str] = []
    for line in "".join(stderr_chunks).splitlines():
        if not line.startswith("REQUEST:"):
            continue
        request = json.loads(line.removeprefix("REQUEST:"))
        request_id = request.get("id")
        if isinstance(request_id, str):
            request_ids.append(request_id)
    return Counter(request_ids)


def tracked_request(service: TtsService, request_id: str):
    records = [
        request
        for request in service._accepted_requests.values()
        if request.request_id == request_id
    ]
    assert len(records) == 1
    return records[0]


def block_cleanup_boundaries(
    registry: OwnedWavRegistry,
    monkeypatch: pytest.MonkeyPatch,
    blocked_ids: set[str],
) -> None:
    original_assert_owned_path = registry._assert_owned_path

    def fail_selected_owned_paths(path: Path) -> None:
        for request_id in blocked_ids:
            record = registry.get(request_id)
            if record is not None and path == record.path:
                raise OwnershipBoundaryError("temporary cleanup boundary failure")
        original_assert_owned_path(path)

    monkeypatch.setattr(registry, "_assert_owned_path", fail_selected_owned_paths)


@pytest.fixture
def reference_audio(tmp_path: Path) -> Path:
    path = tmp_path / "reference.wav"
    path.write_bytes(b"fake reference")
    return path


@pytest.fixture
def service_factory(qapp: QApplication, tmp_path: Path):
    services: list[TtsService] = []

    def make(**overrides: object) -> TtsService:
        options: dict[str, object] = {
            "tts_root": PROJECT_ROOT,
            "python_executable": Path(sys.executable),
            "output_dir": tmp_path / f"outputs-{len(services)}",
            "worker_arguments": [str(FAKE_WORKER)],
            "generation_timeout_ms": TEST_OPERATION_TIMEOUT_MS,
            "start_timeout_ms": TEST_OPERATION_TIMEOUT_MS,
            "shutdown_timeout_ms": 1_000,
        }
        options.update(overrides)
        service = TtsService(**options)
        services.append(service)
        return service

    yield make

    for service in services:
        service.shutdown_and_wait()
        wait_until(
            qapp,
            lambda owned_service=service: service_is_quiescent(owned_service),
        )
        service.deleteLater()
    services.clear()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QCoreApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_e3_01_unbound_product_speech_cannot_reach_legacy_start_authority(
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    pipeline = AssistantSpeechPipeline(
        service, RecordingPlaybackQueue(),  # type: ignore[arg-type]
    )
    interaction_id = "e3-unbound-product"
    try:
        begun = pipeline.begin_interaction(
            interaction_id, reference_audio=reference_audio,
        )
    except TypeError:
        begun = False
    pipeline.feed_delta(interaction_id, "所有権のない音声生成を拒否します。")
    pipeline.finish_interaction(interaction_id, "所有権のない音声生成を拒否します。")
    requests = tuple(service._accepted_requests.values())
    legacy_authorities = sum(
        request.legacy_start_authority is not None for request in requests
    )
    process_commits = sum(
        service._try_commit_request_start(request, "process-start")
        for request in requests
    )
    wire_sends = sum(
        service._try_commit_request_start(request, "wire-send")
        for request in requests
    )

    assert service._current_worker is None
    assert (begun, len(requests), legacy_authorities, process_commits, wire_sends) == (
        False, 0, 0, 0, 0,
    )


def test_initial_preload_state_is_not_started(service_factory) -> None:
    service = service_factory()

    assert service.preload_state == TtsPreloadState.NOT_STARTED
    assert service.last_preload_failure is None


def test_quiescence_and_registry_observation_are_read_only_and_missed_signal_safe(
    service_factory,
) -> None:
    service = service_factory()

    assert not service.is_quiescent()
    assert not service.has_owned_wav_registry
    assert service.can_close_owned_wav_registry()
    assert service.owned_wav_registry_closed
    assert not service.has_owned_wav_registry

    observations: list[bool] = []
    service.quiescence_changed.connect(
        lambda: observations.append(service.is_quiescent())
    )
    service.shutdown()

    assert service.is_quiescent()
    assert observations[-1] is True
    assert service.close_owned_wav_registry()
    assert not service.has_owned_wav_registry


def test_registry_owner_surface_reports_pending_ready_and_closed(
    service_factory,
) -> None:
    service = service_factory()
    registry = service.owned_wavs
    registry.reserve("owned")
    registry.mark_writing("owned")

    assert service.has_owned_wav_registry
    assert not service.can_close_owned_wav_registry()
    assert not service.owned_wav_registry_closed
    assert not service.close_owned_wav_registry()

    record = registry.get("owned")
    assert record is not None
    registry.acknowledge_writer_finished(record.reservation_key)
    registry.request_cleanup_ack(record.reservation_key)
    assert service.can_close_owned_wav_registry()
    assert service.close_owned_wav_registry()
    assert service.owned_wav_registry_closed


def test_tts_quiescence_excludes_media_after_formal_player_registry_handoff(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    results: list[TtsGenerationResult] = []
    service.generation_succeeded.connect(results.append)
    service.generate("handoff", reference_audio, request_id="handoff")
    assert not service.is_quiescent()
    wait_until(qapp, lambda: len(results) == 1)
    result = results[0]

    assert service.reference_generated_output(result.request_id, result.output_path)
    service.shutdown()
    wait_until(qapp, service.is_quiescent)

    assert not service.can_close_owned_wav_registry()
    assert service.release_generated_output(result.output_path)
    assert service.can_close_owned_wav_registry()


@pytest.mark.parametrize("_iteration", range(10))
def test_late_output_handoff_retry_publishes_readiness_after_shutdown_finished(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
    _iteration: int,
) -> None:
    service = service_factory()
    results: list[TtsGenerationResult] = []
    shutdowns: list[bool] = []
    readiness: list[tuple[bool, bool]] = []
    service.generation_succeeded.connect(results.append)
    service.shutdown_finished.connect(lambda: shutdowns.append(True))
    service.generate("late handoff", reference_audio, request_id="late-handoff")
    wait_until(qapp, lambda: len(results) == 1)
    result = results[0]
    assert service.reference_generated_output(result.request_id, result.output_path)

    service.shutdown()
    wait_until(qapp, service.is_quiescent)
    assert shutdowns == [True]
    assert not service.can_close_owned_wav_registry()

    registry = service.owned_wavs
    original_handoff = registry.acknowledge_media_released
    attempts = 0

    def fail_first_handoff(reservation_key: str):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("temporary Registry handoff failure")
        return original_handoff(reservation_key)

    monkeypatch.setattr(
        registry,
        "acknowledge_media_released",
        fail_first_handoff,
    )
    service.quiescence_changed.connect(
        lambda: readiness.append(
            (service.is_quiescent(), service.can_close_owned_wav_registry())
        )
    )

    assert not service.release_generated_output(result.output_path)
    assert not service.is_quiescent()
    wait_until(
        qapp,
        lambda: (
            attempts >= 2
            and service.is_quiescent()
            and service.can_close_owned_wav_registry()
        ),
    )

    assert readiness
    assert readiness[-1] == (True, True)
    assert shutdowns == [True]


@pytest.mark.parametrize("_iteration", range(10))
def test_shutdown_maintenance_re_drive_rearms_exhausted_registry_retry_budget(
    service_factory,
    monkeypatch: pytest.MonkeyPatch,
    _iteration: int,
) -> None:
    service = service_factory()
    registry = service.owned_wavs
    scheduled: deque[tuple[int, Callable[[], None]]] = deque()
    registry._cleanup_retry_scheduler = (
        lambda delay_ms, callback: scheduled.append((delay_ms, callback))
    )
    registry.reserve("owned")
    original_persist = registry._persist
    storage_available = False

    def fail_cleanup_persistence() -> None:
        record = registry.get("owned")
        if (
            record is not None
            and record.cleanup_requested
            and not storage_available
        ):
            raise OSError("manifest unavailable")
        original_persist()

    monkeypatch.setattr(registry, "_persist", fail_cleanup_persistence)
    assert not registry.request_cleanup("owned")
    while scheduled:
        _delay_ms, callback = scheduled.popleft()
        callback()

    assert registry.pending_responsibility_keys
    assert not service.can_close_owned_wav_registry()
    service.shutdown()
    assert service.is_quiescent()

    readiness: list[bool] = []
    service.quiescence_changed.connect(
        lambda: readiness.append(service.can_close_owned_wav_registry())
    )
    storage_available = True
    service.retry_shutdown_maintenance()
    service.retry_shutdown_maintenance()

    assert service.can_close_owned_wav_registry()
    assert not registry.pending_responsibility_keys
    assert readiness[-1] is True


def test_preload_transitions_to_ready_and_coalesces_duplicates(
    qapp: QApplication,
    service_factory,
) -> None:
    service = service_factory()
    states: list[TtsPreloadState] = []
    results: list[TtsPreloadResult] = []
    stderr: list[str] = []
    service.preload_state_changed.connect(states.append)
    service.preload_succeeded.connect(results.append)
    service.stderr_received.connect(stderr.append)

    first_id = service.preload(request_id="preload-1")
    duplicate_loading_id = service.preload(request_id="preload-2")

    assert first_id == "preload-1"
    assert duplicate_loading_id == first_id
    assert service.preload_state == TtsPreloadState.LOADING

    wait_until(qapp, lambda: service.preload_state == TtsPreloadState.READY)
    duplicate_ready_id = service.preload(request_id="preload-3")
    qapp.processEvents()

    assert duplicate_ready_id == first_id
    assert states == [TtsPreloadState.LOADING, TtsPreloadState.READY]
    assert results == [TtsPreloadResult(request_id=first_id, already_loaded=False)]
    assert "".join(stderr).count('"type": "preload"') == 1
    preload_request = next(
        line for line in "".join(stderr).splitlines() if '"type": "preload"' in line
    )
    assert '"output_dir"' in preload_request
    assert '"reference_audio"' not in preload_request


@pytest.mark.parametrize("same_character", [False, True])
def test_f7_loading_callback_revocation_blocks_exact_physical_worker_dispatch(
    qapp: QApplication,
    service_factory,
    same_character: bool,
) -> None:
    service = service_factory()
    coordinator = CharacterActivationCoordinator()
    plan_b = CharacterActivationPlan(
        character_id="b",
        display_name="B",
        instructions="instructions-b",
        voice_profile=None,
        character_lora=None,
    )
    plan_c = CharacterActivationPlan(
        character_id="c",
        display_name="C",
        instructions="instructions-c",
        voice_profile=None,
        character_lora=None,
    )
    accepted_b = coordinator.reactivate(plan_b)
    assert accepted_b.attempt is not None
    stale_b = accepted_b.attempt
    replacement: list[ActivationAttempt] = []
    starts: list[int] = []
    stderr: list[str] = []
    preload_results: list[TtsPreloadResult] = []
    service.process_started.connect(lambda: starts.append(service.worker_generation))
    service.stderr_received.connect(stderr.append)
    service.preload_succeeded.connect(preload_results.append)

    def replace_during_loading(state: TtsPreloadState) -> None:
        if state is not TtsPreloadState.LOADING or replacement:
            return
        result = coordinator.reactivate(plan_b if same_character else plan_c)
        assert result.attempt is not None
        replacement.append(result.attempt)

    service.preload_state_changed.connect(replace_during_loading)
    stale_acceptance = service.preload_character_session(
        request_id="f7-stale-b",
        character_session_id="f7-session-b",
        work_admission=stale_b,
    )

    assert replacement
    assert not stale_b.admits_new_work
    assert stale_acceptance.accepted is False
    assert (
        stale_acceptance.physical_state
        is TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED
    )
    assert service.worker_generation == 0
    assert starts == []
    assert not service.is_running

    fresh = replacement[0]
    fresh_acceptance = service.preload_character_session(
        request_id="f7-fresh",
        character_session_id="f7-session-fresh",
        work_admission=fresh,
    )
    assert fresh_acceptance.accepted
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(result.request_id == "f7-fresh" for result in preload_results),
    )

    assert fresh.admits_new_work
    assert starts == [1]
    assert service.worker_generation == 1
    assert dispatched_request_counts(stderr)["f7-stale-b"] == 0
    assert dispatched_request_counts(stderr)["f7-fresh"] == 1


def test_generate_after_preload_reuses_process_and_marks_first_request_warm(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    preload_results: list[TtsPreloadResult] = []
    generation_results: list[TtsGenerationResult] = []
    starts: list[bool] = []
    stderr: list[str] = []
    service.preload_succeeded.connect(preload_results.append)
    service.generation_succeeded.connect(generation_results.append)
    service.process_started.connect(lambda: starts.append(True))
    service.stderr_received.connect(stderr.append)

    service.preload()
    wait_until(qapp, lambda: len(preload_results) == 1)
    assert service.is_running
    service.generate("preload後の一回目", reference_audio)
    wait_until(qapp, lambda: len(generation_results) == 1)

    result = generation_results[0]
    assert starts == [True]
    assert service.is_running
    assert result.timing is not None
    assert result.timing.request_sequence == 1
    assert result.timing.is_first_request
    assert not result.timing.worker_startup_required
    assert service.preload_state == TtsPreloadState.READY
    request_lines = [
        line for line in "".join(stderr).splitlines() if line.startswith("REQUEST:")
    ]
    preload_request = json.loads(request_lines[0].removeprefix("REQUEST:"))
    generation_request = json.loads(request_lines[1].removeprefix("REQUEST:"))
    assert "reference_audio" not in preload_request
    assert generation_request["reference_audio"] == str(reference_audio)


@pytest.mark.parametrize(
    "revocation_source",
    ["failure", "supersession", "same_character_reactivate", "shutdown"],
)
def test_a2_all_activation_owned_queue_types_share_exact_revocation(
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
    revocation_source: str,
) -> None:
    service = service_factory()
    coordinator = CharacterActivationCoordinator()
    attempt = coordinator.reactivate(
        CharacterActivationPlan(
            character_id="a",
            display_name="A",
            instructions="instructions-a",
            voice_profile=ResolvedVoiceProfile(
                "voice-a", 1,
                ResolvedNeutralVoiceProfile(reference_audio, {}, {}),
            ),
            character_lora=None,
        )
    ).attempt
    assert attempt is not None
    attempt.voice_authority.bind_readiness(lambda: True)
    assert coordinator.commit(attempt).outcome.value == "committed"
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_explicit_session_is_current", lambda **_: True)
    cancellations: list[tuple[str, str]] = []
    service.preload_cancelled.connect(
        lambda event: cancellations.append(("preload", event.request_id))
    )
    service.prepare_cancelled.connect(
        lambda event: cancellations.append(("prepare", event.request_id))
    )
    service.generation_cancelled.connect(
        lambda event: cancellations.append(("generation", event.request_id))
    )
    service.character_claim_cancelled.connect(
        lambda event: cancellations.append(("claim", event.request_id))
    )

    preload_context = ActivationOwnedTtsRequestContext.capture(
        attempt,
        operation_id="queued-preload",
        character_session_id="queued-session",
    )
    preload = service.preload_character_session(
        request_id="queued-preload",
        character_session_id="queued-session",
        activation_context=preload_context,
    )
    prepare = _QueuedPrepareVoiceRequest(
        request_id="queued-prepare",
        reference=VoiceReferenceSnapshot.create(reference_audio),
        reference_epoch=0,
        speculative=False,
        activation_context=ActivationOwnedTtsRequestContext.capture(
            attempt,
            operation_id="queued-prepare",
        ),
    )
    service._register_request(prepare)
    service._queue.append(prepare)
    service.generate(
        "queued generation",
        reference_audio,
        request_id="queued-generation",
        activation_context=ActivationOwnedTtsRequestContext.capture_speech(
            attempt,
            operation_id="queued-generation",
            character_session_id="queued-session",
        ),
        character_session_id="queued-session",
        worker_generation=1,
        runtime_generation="1" * 32,
    )
    claim = _QueuedCharacterClaimRequest(
        request_id="queued-claim",
        character_session_id="queued-session",
        runtime_generation="1" * 32,
        required_worker_generation=1,
        character_voice=TtsCharacterVoice.base(),
        activation_context=ActivationOwnedTtsRequestContext.capture(
            attempt,
            operation_id="queued-claim",
            character_session_id="queued-session",
        ),
    )
    service._register_request(claim)
    service._queue.append(claim)
    assert [request.request_id for request in service._queue] == [
        "queued-preload",
        "queued-prepare",
        "queued-generation",
        "queued-claim",
    ]
    assert service.live_request_count == 4

    if revocation_source == "failure":
        assert coordinator.report_failure(
            attempt,
            ActivationError(code="race", stage="queue_wait"),
            cleanup_status=ActivationCleanupStatus.COMPLETE,
        )
    elif revocation_source == "shutdown":
        assert coordinator.begin_shutdown()
    else:
        replacement = coordinator.reactivate(
            CharacterActivationPlan(
                character_id=(
                    "a"
                    if revocation_source == "same_character_reactivate"
                    else "b"
                ),
                display_name="replacement",
                instructions="replacement",
                voice_profile=None,
                character_lora=None,
            )
        ).attempt
        assert replacement is not None
        assert replacement.activation_id != attempt.activation_id
        assert replacement.admission is not attempt.admission

    service._cancel_revoked_requests()
    service._cancel_revoked_requests()

    assert not attempt.admits_new_work
    assert service.queued_request_count == 0
    assert service.live_request_count == 0
    assert service.worker_generation == 0
    assert service._current_worker is None
    assert service._process.state() == QProcess.ProcessState.NotRunning
    assert sorted(cancellations) == [
        ("claim", "queued-claim"),
        ("generation", "queued-generation"),
        ("preload", "queued-preload"),
        ("prepare", "queued-prepare"),
    ]
    assert preload.completion_receipt is not None
    assert preload.completion_receipt.terminal
    assert (
        preload.completion_receipt.physical_state
        is TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED
    )


def test_a2_revocation_between_worker_allocation_and_process_start_never_spawns(
    service_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    coordinator = CharacterActivationCoordinator()
    attempt = coordinator.reactivate(
        CharacterActivationPlan("a", "A", "instructions", None, None)
    ).attempt
    assert attempt is not None
    original_connect = service._connect_process

    def revoke_after_allocation(worker) -> None:
        original_connect(worker)
        assert attempt.admission.close(attempt.activation_id)

    monkeypatch.setattr(service, "_connect_process", revoke_after_allocation)
    acceptance = service.preload_character_session(
        request_id="allocation-won-process-denied",
        character_session_id="allocation-session",
        activation_context=ActivationOwnedTtsRequestContext.capture(
            attempt,
            operation_id="allocation-won-process-denied",
            character_session_id="allocation-session",
        ),
    )

    assert service.worker_generation == 1
    assert service._process.state() == QProcess.ProcessState.NotRunning
    assert not service.is_running
    assert service.queued_request_count == 0
    assert service.live_request_count == 0
    assert acceptance.completion_receipt is not None
    assert acceptance.completion_receipt.terminal
    assert (
        acceptance.completion_receipt.physical_state
        is TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED
    )


def test_a2_process_started_reentry_revocation_blocks_preload_wire_send(
    qapp: QApplication,
    service_factory,
) -> None:
    service = service_factory()
    coordinator = CharacterActivationCoordinator()
    attempt = coordinator.reactivate(
        CharacterActivationPlan("a", "A", "instructions", None, None)
    ).attempt
    assert attempt is not None
    stderr: list[str] = []
    cancellations: list[TtsPreloadCancellation] = []
    service.stderr_received.connect(stderr.append)
    service.preload_cancelled.connect(cancellations.append)
    service.process_started.connect(
        lambda: attempt.admission.close(attempt.activation_id)
    )

    acceptance = service.preload_character_session(
        request_id="process-start-reentry",
        character_session_id="process-start-session",
        activation_context=ActivationOwnedTtsRequestContext.capture(
            attempt,
            operation_id="process-start-reentry",
            character_session_id="process-start-session",
        ),
    )
    wait_for_signal_condition(
        service.preload_cancelled,
        lambda: len(cancellations) == 1,
    )
    qapp.processEvents()

    assert [event.request_id for event in cancellations] == [
        "process-start-reentry"
    ]
    assert dispatched_request_counts(stderr)["process-start-reentry"] == 0
    assert service.queued_request_count == 0
    assert service.live_request_count == 0
    assert acceptance.completion_receipt is not None
    assert not acceptance.completion_receipt.terminal


def test_a2_generation_revoked_after_writer_reservation_never_crosses_wire(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    coordinator = CharacterActivationCoordinator()
    plan = manager.resolve_activation(profiles["a"])
    attempt = coordinator.accept(plan).attempt
    assert attempt is not None
    session = manager.reserve_session(plan)
    assert manager.bind_work_admission(session, attempt)
    assert manager.begin_session(session) is SessionBeginResult.STARTED
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    assert coordinator.commit(attempt).outcome.value == "committed"
    stderr: list[str] = []
    cancellations: list[TtsCancellation] = []
    service.stderr_received.connect(stderr.append)
    service.generation_cancelled.connect(cancellations.append)
    registry = service.owned_wavs
    original_mark_writing = registry.mark_writing_reservation

    def revoke_at_final_boundary(reservation_key: str):
        acknowledgement = original_mark_writing(reservation_key)
        attempt.admission.close(attempt.activation_id)
        return acknowledgement

    monkeypatch.setattr(
        registry,
        "mark_writing_reservation",
        revoke_at_final_boundary,
    )
    service.generate(
        "final boundary",
        plan.voice_profile.neutral.reference_audio,
        request_id="pre-wire-revoked",
        activation_context=ActivationOwnedTtsRequestContext.capture_speech(
            attempt,
            operation_id="pre-wire-revoked",
            character_session_id=session.character_session_id,
        ),
        character_session_id=session.character_session_id,
        worker_generation=session.worker_generation,
        runtime_generation=session.runtime_generation,
    )
    wait_for_signal_condition(
        service.generation_cancelled,
        lambda: len(cancellations) == 1,
    )
    qapp.processEvents()

    assert [event.request_id for event in cancellations] == ["pre-wire-revoked"]
    assert dispatched_request_counts(stderr)["pre-wire-revoked"] == 0
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service.owned_wavs.get("pre-wire-revoked").delete_confirmed


def test_a2_preload_completion_receipts_bound_live_provenance_history(
    service_factory,
) -> None:
    service = service_factory()
    coordinator = CharacterActivationCoordinator()
    attempt = coordinator.reactivate(
        CharacterActivationPlan("a", "A", "instructions", None, None)
    ).attempt
    assert attempt is not None
    assert attempt.admission.close(attempt.activation_id)
    receipts = []

    for index in range(300):
        request_id = f"receipt-{index}"
        session_id = f"receipt-session-{index}"
        acceptance = service.preload_character_session(
            request_id=request_id,
            character_session_id=session_id,
            activation_context=ActivationOwnedTtsRequestContext.capture(
                attempt,
                operation_id=request_id,
                character_session_id=session_id,
            ),
        )
        assert not acceptance.accepted
        assert acceptance.completion_receipt is not None
        assert acceptance.completion_receipt.terminal
        receipts.append(acceptance.completion_receipt)

    assert service.live_preload_provenance_count == 0
    assert (
        service.preload_receipt_history_count
        == service.preload_receipt_history_limit
        == 256
    )
    assert all(receipt.terminal for receipt in receipts)
    oldest_state, oldest_generation, oldest_matched = (
        service._character_session_preload_physical_outcome(
            request_id="receipt-0",
            character_session_id="receipt-session-0",
        )
    )
    assert not oldest_matched
    assert oldest_generation is None
    assert oldest_state is TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
    newest_state, newest_generation, newest_matched = (
        service._character_session_preload_physical_outcome(
            request_id="receipt-299",
            character_session_id="receipt-session-299",
        )
    )
    assert newest_matched
    assert newest_generation is None
    assert newest_state is TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED


@pytest.mark.parametrize(
    ("reference_name", "expected_code"),
    [
        ("__preload_error__.wav", "model_load_failed"),
        ("__preload_unknown__.wav", "unknown_request"),
    ],
)
def test_preload_application_failure_keeps_worker_for_lazy_generate(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    reference_audio: Path,
    reference_name: str,
    expected_code: str,
) -> None:
    service = service_factory(output_dir=tmp_path / reference_name)
    failures: list[TtsPreloadFailure] = []
    results: list[TtsGenerationResult] = []
    starts: list[bool] = []
    service.preload_failed.connect(failures.append)
    service.generation_succeeded.connect(results.append)
    service.process_started.connect(lambda: starts.append(True))

    service.preload()
    wait_until(qapp, lambda: len(failures) == 1)

    assert service.preload_state == TtsPreloadState.FAILED
    assert service.last_preload_failure == failures[0]
    assert failures[0].code == expected_code
    assert service.is_running

    service.generate("従来のlazy generate", reference_audio)
    wait_until(qapp, lambda: len(results) == 1)

    assert starts == [True]
    assert service.preload_state == TtsPreloadState.READY
    assert service.last_preload_failure is None


@pytest.mark.parametrize(
    ("reference_name", "expected_code", "preload_timeout_ms"),
    [
        ("__preload_timeout__.wav", "preload_timeout", 200),
        ("__preload_crash__.wav", "worker_crashed", TEST_OPERATION_TIMEOUT_MS),
    ],
)
def test_preload_transport_failure_restarts_for_next_generate(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    reference_audio: Path,
    reference_name: str,
    expected_code: str,
    preload_timeout_ms: int,
) -> None:
    service = service_factory(
        output_dir=tmp_path / reference_name,
        preload_timeout_ms=preload_timeout_ms,
    )
    failures: list[TtsPreloadFailure] = []
    results: list[TtsGenerationResult] = []
    starts: list[bool] = []
    service.preload_failed.connect(failures.append)
    service.generation_succeeded.connect(results.append)
    service.process_started.connect(lambda: starts.append(True))

    service.preload()
    wait_until(qapp, lambda: len(failures) == 1 and not service.is_running)

    assert failures[0].code == expected_code
    assert service.preload_state == TtsPreloadState.FAILED

    service.generate("新しいworkerでretry", reference_audio)
    wait_until(qapp, lambda: len(results) == 1)

    assert starts == [True, True]
    assert service.preload_state == TtsPreloadState.READY


def test_ready_state_becomes_failed_when_idle_worker_exits(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
) -> None:
    service = service_factory(output_dir=tmp_path / "__exit_after_preload__.wav")
    states: list[TtsPreloadState] = []
    failures: list[TtsPreloadFailure] = []
    service.preload_state_changed.connect(states.append)
    service.preload_failed.connect(failures.append)

    service.preload()
    wait_until(
        qapp,
        lambda: service.preload_state == TtsPreloadState.FAILED
        and not service.is_running,
    )

    assert states == [
        TtsPreloadState.LOADING,
        TtsPreloadState.READY,
        TtsPreloadState.FAILED,
    ]
    assert failures[-1].code == "worker_crashed"


def test_shutdown_during_preload_cancels_queue_and_rejects_new_requests(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    reference_audio: Path,
) -> None:
    service = service_factory(
        output_dir=tmp_path / "__preload_timeout__.wav",
        preload_timeout_ms=5_000,
        shutdown_timeout_ms=150,
    )
    generation_failures: list[TtsFailure] = []
    generation_cancellations: list[TtsCancellation] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    shutdowns: list[bool] = []
    service.generation_failed.connect(generation_failures.append)
    service.generation_cancelled.connect(generation_cancellations.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.shutdown_finished.connect(lambda: shutdowns.append(True))

    preload_id = service.preload()
    queued_id = service.generate("queued before shutdown", reference_audio)
    wait_until(qapp, lambda: service.is_running)
    service.shutdown()
    service.preload(request_id="after-shutdown-preload")
    service.generate(
        "after shutdown",
        reference_audio,
        request_id="after-shutdown-generate",
    )

    wait_until(qapp, lambda: bool(shutdowns) and not service.is_running)

    assert service.preload_state == TtsPreloadState.NOT_STARTED
    assert [failure.code for failure in generation_failures] == ["service_shutting_down"]
    assert [event.request_id for event in generation_cancellations] == [queued_id]
    assert [(event.request_id, event.reason) for event in preload_cancellations] == [
        (preload_id, "service_shutting_down")
    ]
    assert preload_failures[-1].request_id == "after-shutdown-preload"
    assert preload_failures[-1].code == "service_shutting_down"


def test_process_starts_and_utf8_request_succeeds(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    starts: list[bool] = []
    results: list[TtsGenerationResult] = []
    stderr: list[str] = []
    service.process_started.connect(lambda: starts.append(True))
    service.generation_succeeded.connect(results.append)
    service.stderr_received.connect(stderr.append)

    service.generate("こんにちは、彩りです。", reference_audio, {"seed": 4321})

    wait_until(qapp, lambda: len(results) == 1)
    assert starts == [True]
    assert results[0].output_path.is_file()
    assert "こんにちは、彩りです。" in "".join(stderr)
    assert "\\u3053" not in "".join(stderr)


def test_process_is_reused_for_multiple_requests(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    results: list[TtsGenerationResult] = []
    starts: list[bool] = []
    service.generation_succeeded.connect(results.append)
    service.process_started.connect(lambda: starts.append(True))

    service.generate("一回目", reference_audio)
    wait_until(qapp, lambda: len(results) == 1)
    first_pid = results[0].used_seed
    service.generate("二回目", reference_audio)
    wait_until(qapp, lambda: len(results) == 2)

    assert starts == [True]
    assert results[1].used_seed == first_pid


def test_single_process_handles_seventy_reentrant_full_responses(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    results: list[TtsGenerationResult] = []
    starts: list[int] = []
    stderr: list[str] = []
    service.process_started.connect(lambda: starts.append(service.worker_generation))
    service.stderr_received.connect(stderr.append)

    def accept_and_enqueue_next(result: TtsGenerationResult) -> None:
        results.append(result)
        assert service.discard_generated_output(
            result.request_id,
            reservation_key=result.reservation_key,
        )
        next_index = len(results)
        if next_index < 70:
            service.generate(
                f"full response {next_index}",
                reference_audio,
                request_id=f"stress-{next_index}",
            )

    service.generation_succeeded.connect(accept_and_enqueue_next)
    service.generate("full response 0", reference_audio, request_id="stress-0")

    wait_until(
        qapp,
        lambda: len(results) == 70,
        timeout=TEST_STRESS_WAIT_TIMEOUT_SECONDS,
    )

    assert starts == [1]
    assert service.worker_generation == 1
    assert [result.request_id for result in results] == [
        f"stress-{index}" for index in range(70)
    ]
    assert dispatched_request_counts(stderr) == Counter(
        {f"stress-{index}": 1 for index in range(70)}
    )
    assert service._accepted_requests == {}
    assert all(
        service.owned_wavs.get(f"stress-{index}").delete_confirmed
        for index in range(70)
    )


def test_timing_distinguishes_app_elapsed_worker_elapsed_and_request_sequence(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(timer=SequenceTimer([100.0, 106.0, 200.0, 202.0]))
    results: list[TtsGenerationResult] = []
    service.generation_succeeded.connect(results.append)

    first_id = service.generate(
        "一回目",
        reference_audio,
        request_id="stable-first-request",
    )
    wait_until(qapp, lambda: len(results) == 1)
    second_id = service.generate("二回目", reference_audio)
    wait_until(qapp, lambda: len(results) == 2)

    assert first_id == "stable-first-request"
    assert results[0].request_id == first_id
    assert results[1].request_id == second_id
    assert results[0].generation_seconds == pytest.approx(0.01)
    assert results[1].generation_seconds == pytest.approx(0.01)

    first_timing = results[0].timing
    second_timing = results[1].timing
    assert first_timing is not None
    assert first_timing.request_started_at == pytest.approx(100.0)
    assert first_timing.generation_completed_at == pytest.approx(106.0)
    assert first_timing.app_tts_elapsed_seconds == pytest.approx(6.0)
    assert first_timing.request_sequence == 1
    assert first_timing.is_first_request
    assert first_timing.worker_startup_required

    assert second_timing is not None
    assert second_timing.request_started_at == pytest.approx(200.0)
    assert second_timing.generation_completed_at == pytest.approx(202.0)
    assert second_timing.app_tts_elapsed_seconds == pytest.approx(2.0)
    assert second_timing.request_sequence == 2
    assert not second_timing.is_first_request
    assert not second_timing.worker_startup_required


def test_requests_are_sequential_and_output_paths_are_unique(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    results: list[TtsGenerationResult] = []
    service.generation_succeeded.connect(results.append)

    first_id = service.generate("__slow__", reference_audio)
    second_id = service.generate("すぐ終わる", reference_audio)

    wait_until(qapp, lambda: len(results) == 2)
    assert [result.request_id for result in results] == [first_id, second_id]
    assert results[0].output_path != results[1].output_path


def test_generation_keeps_qt_event_loop_responsive(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    results: list[TtsGenerationResult] = []
    event_loop_ticks: list[bool] = []
    service.generation_succeeded.connect(results.append)

    service.generate("__slow__", reference_audio)
    QTimer.singleShot(20, lambda: event_loop_ticks.append(True))

    wait_until(qapp, lambda: bool(event_loop_ticks))
    assert results == []
    wait_until(qapp, lambda: len(results) == 1)


def test_worker_error_does_not_stop_following_request(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    failures: list[TtsFailure] = []
    results: list[TtsGenerationResult] = []
    service.generation_failed.connect(failures.append)
    service.generation_succeeded.connect(results.append)

    failed_id = service.generate("__error__", reference_audio)
    service.generate("recover", reference_audio)

    wait_until(qapp, lambda: len(failures) == 1 and len(results) == 1)
    assert failures[0].code == "generation_failed"
    assert service.owned_wavs.get(failed_id).state is OwnedWavState.DELETED
    assert results[0].output_path.is_file()


@pytest.mark.parametrize(
    "text",
    ["__malformed__", "__id_mismatch__", "__invalid_utf8__"],
)
def test_protocol_failure_fails_active_request(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    text: str,
) -> None:
    service = service_factory()
    failures: list[TtsFailure] = []
    service.generation_failed.connect(failures.append)

    request_id = service.generate(text, reference_audio)

    wait_until(qapp, lambda: len(failures) == 1)
    assert failures[0].code == "protocol_error"
    wait_until(qapp, lambda: not service.is_running)
    assert service.owned_wavs.get(request_id).state is OwnedWavState.DELETED


def test_unexpected_clean_eof_fails_active_request(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    failures: list[TtsFailure] = []
    service.generation_failed.connect(failures.append)

    service.generate("__eof__", reference_audio)

    wait_until(qapp, lambda: len(failures) == 1)
    assert failures[0].code == "unexpected_eof"


def test_process_crash_fails_active_and_queued_requests(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    failures: list[TtsFailure] = []
    service.generation_failed.connect(failures.append)

    service.generate("__crash__", reference_audio)
    service.generate("queued", reference_audio)

    wait_until(qapp, lambda: len(failures) == 2)
    assert {failure.code for failure in failures} == {"worker_crashed"}


def test_stderr_is_continuously_drained_and_tail_is_bounded(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    results: list[TtsGenerationResult] = []
    service.generation_succeeded.connect(results.append)

    service.generate("__stderr__", reference_audio)

    wait_until(qapp, lambda: len(results) == 1)
    assert len(service.stderr_tail) <= 16_384


def test_generation_timeout_stops_process_and_next_request_restarts(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(generation_timeout_ms=250)
    failures: list[TtsFailure] = []
    results: list[TtsGenerationResult] = []
    starts: list[bool] = []
    service.generation_failed.connect(failures.append)
    service.generation_succeeded.connect(results.append)
    service.process_started.connect(lambda: starts.append(True))

    service.generate("__timeout__", reference_audio)
    wait_until(qapp, lambda: len(failures) == 1 and not service.is_running)
    service._generation_timeout_ms = TEST_OPERATION_TIMEOUT_MS
    service.generate("after timeout", reference_audio)
    wait_until(qapp, lambda: len(results) == 1)

    assert failures[0].code == "generation_timeout"
    assert len(starts) == 2


def test_physical_completion_waits_for_delayed_timeout_process_exit(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(generation_timeout_ms=40)
    failures: list[TtsFailure] = []
    physical_completions: list[TtsAcceptedRequestIdentity] = []
    failure_boundary: list[
        tuple[bool, bool, tuple[TtsAcceptedRequestIdentity, ...]]
    ] = []

    def observe_logical_failure(failure: TtsFailure) -> None:
        failures.append(failure)
        obligation = next(
            obligation
            for obligation in service._output_obligations.values()
            if obligation.request_id == failure.request_id
        )
        failure_boundary.append(
            (
                service.is_running,
                obligation.writer_active,
                tuple(physical_completions),
            )
        )

    service.generation_failed.connect(observe_logical_failure)
    service.request_physically_completed.connect(physical_completions.append)
    service.generate("__timeout_then_exit__", reference_audio, request_id="A")

    wait_until(qapp, lambda: len(failures) == 1)
    assert [(failure.request_id, failure.code) for failure in failures] == [
        ("A", "generation_timeout")
    ]
    assert failure_boundary == [(True, True, ())]

    wait_until(qapp, lambda: len(physical_completions) == 1)
    assert not service.is_running
    assert service.owned_wavs.get("A").writer_finished
    assert [identity.request_id for identity in physical_completions] == ["A"]
    for _ in range(3):
        qapp.processEvents()
    assert [identity.request_id for identity in physical_completions] == ["A"]


def test_application_terminal_precedes_exactly_once_physical_completion(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    events: list[tuple[str, str]] = []
    service.generation_failed.connect(
        lambda failure: events.append(("logical", failure.request_id))
    )
    service.request_physically_completed.connect(
        lambda identity: events.append(("physical", identity.request_id))
    )
    service.generate("__error__", reference_audio, request_id="application-error")

    wait_until(qapp, lambda: len(events) == 2)
    assert events == [
        ("logical", "application-error"),
        ("physical", "application-error"),
    ]


@pytest.mark.parametrize("_iteration", range(10))
def test_rejected_duplicate_cannot_complete_delayed_accepted_request(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    _iteration: int,
) -> None:
    service = service_factory(generation_timeout_ms=40)
    failures: list[TtsFailure] = []
    results: list[TtsGenerationResult] = []
    accepted_requests: list[TtsAcceptedRequestIdentity] = []
    physical_completions: list[TtsAcceptedRequestIdentity] = []
    duplicate_boundaries: list[
        tuple[tuple[TtsAcceptedRequestIdentity, ...], bool, bool]
    ] = []

    def discard_success(result: TtsGenerationResult) -> None:
        results.append(result)
        assert service.discard_generated_output(
            result.request_id,
            reservation_key=result.reservation_key,
        )

    def generate_during_delayed_exit(failure: TtsFailure) -> None:
        failures.append(failure)
        if failure.code != "generation_timeout":
            return
        service._generation_timeout_ms = TEST_OPERATION_TIMEOUT_MS
        service.generate("next B", reference_audio, request_id="B")
        old_obligation = next(
            obligation
            for obligation in service._output_obligations.values()
            if obligation.request_id == "A"
        )
        writer_before_duplicate = old_obligation.writer_active
        service.generate("rejected duplicate A", reference_audio, request_id="A")
        duplicate_boundaries.append(
            (
                tuple(physical_completions),
                writer_before_duplicate,
                old_obligation.writer_active,
            )
        )

    service.generation_succeeded.connect(discard_success)
    service.generation_failed.connect(generate_during_delayed_exit)
    service.generation_request_accepted.connect(accepted_requests.append)
    service.request_physically_completed.connect(physical_completions.append)
    service.generate("__timeout_then_exit__", reference_audio, request_id="A")

    wait_until(qapp, lambda: len(failures) == 2)
    assert [(failure.request_id, failure.code) for failure in failures] == [
        ("A", "generation_timeout"),
        ("A", "duplicate_request_id"),
    ]
    assert duplicate_boundaries == [((), True, True)]
    wait_until(qapp, lambda: [result.request_id for result in results] == ["B"])
    wait_until(qapp, lambda: len(physical_completions) == 2)

    assert service.owned_wavs.get("A").writer_finished
    assert service.owned_wavs.get("B").writer_finished
    assert [identity.request_id for identity in physical_completions] == ["A", "B"]
    assert len({identity.reservation_key for identity in physical_completions}) == 2
    assert physical_completions == accepted_requests


def test_timeout_failure_slot_can_retry_on_a_new_process(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(generation_timeout_ms=250)
    failures: list[TtsFailure] = []
    results: list[TtsGenerationResult] = []
    starts: list[bool] = []
    retry_ids: list[str] = []
    service.generation_succeeded.connect(results.append)
    service.process_started.connect(lambda: starts.append(True))

    def retry_from_failure(failure: TtsFailure) -> None:
        failures.append(failure)
        service._generation_timeout_ms = TEST_OPERATION_TIMEOUT_MS
        retry_ids.append(service.generate("retry after timeout", reference_audio))

    service.generation_failed.connect(retry_from_failure)
    original_id = service.generate("__timeout__", reference_audio)

    wait_until(qapp, lambda: len(results) == 1)
    assert [failure.request_id for failure in failures] == [original_id]
    assert results[0].request_id == retry_ids[0]
    assert len(starts) == 2


def test_forced_restart_marks_subsequent_request_as_startup_required(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(generation_timeout_ms=250)
    failures: list[TtsFailure] = []
    results: list[TtsGenerationResult] = []
    starts: list[bool] = []
    retry_ids: list[str] = []
    service.generation_succeeded.connect(results.append)
    service.process_started.connect(lambda: starts.append(True))

    service.generate("first succeeds", reference_audio)
    wait_until(qapp, lambda: len(results) == 1)

    def retry_from_failure(failure: TtsFailure) -> None:
        failures.append(failure)
        service._generation_timeout_ms = TEST_OPERATION_TIMEOUT_MS
        retry_ids.append(service.generate("after forced restart", reference_audio))

    service.generation_failed.connect(retry_from_failure)
    service.generate("__timeout__", reference_audio)

    wait_until(qapp, lambda: len(results) == 2)
    retry_result = results[1]
    assert retry_result.request_id == retry_ids[0]
    assert len(starts) == 2
    assert failures[0].code == "generation_timeout"
    assert retry_result.timing is not None
    assert retry_result.timing.request_sequence == 3
    assert not retry_result.timing.is_first_request
    assert retry_result.timing.worker_startup_required


def test_protocol_failure_fails_existing_queue_and_reentrant_retry_succeeds(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    failures: list[TtsFailure] = []
    results: list[TtsGenerationResult] = []
    starts: list[bool] = []
    retry_ids: list[str] = []
    service.generation_succeeded.connect(results.append)
    service.process_started.connect(lambda: starts.append(True))

    def retry_first_failure(failure: TtsFailure) -> None:
        failures.append(failure)
        if not retry_ids:
            retry_ids.append(service.generate("retry after protocol error", reference_audio))

    service.generation_failed.connect(retry_first_failure)
    active_id = service.generate("__malformed__", reference_audio)
    queued_id = service.generate("must fail with old process", reference_audio)

    wait_until(qapp, lambda: len(failures) == 2 and len(results) == 1)
    assert [failure.request_id for failure in failures] == [active_id, queued_id]
    assert all(failure.code == "protocol_error" for failure in failures)
    assert results[0].request_id == retry_ids[0]
    assert len(starts) == 2


def test_missing_paths_fail_without_starting_process(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    tmp_path: Path,
) -> None:
    missing_root = service_factory(tts_root=tmp_path / "missing-root")
    missing_executable = service_factory(python_executable=tmp_path / "missing-python.exe")
    failures: list[TtsFailure] = []
    missing_root.generation_failed.connect(failures.append)
    missing_executable.generation_failed.connect(failures.append)

    missing_root.generate("root", reference_audio)
    missing_executable.generate("python", reference_audio)

    assert [failure.code for failure in failures] == [
        "tts_root_not_found",
        "executable_not_found",
    ]
    assert not missing_root.is_running
    assert not missing_executable.is_running


def test_missing_reference_fails_without_starting_process(
    service_factory,
    tmp_path: Path,
) -> None:
    service = service_factory()
    failures: list[TtsFailure] = []
    service.generation_failed.connect(failures.append)

    service.generate("text remains usable", tmp_path / "missing.wav")

    assert failures[0].code == "missing_reference"
    assert not service.is_running


def test_output_directory_failure_is_reported_at_generate_not_construction(
    service_factory,
    reference_audio: Path,
    tmp_path: Path,
) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_bytes(b"file")
    service = service_factory(output_dir=blocker / "outputs")
    failures: list[TtsFailure] = []
    service.generation_failed.connect(failures.append)

    service.generate("text remains usable", reference_audio)

    assert [failure.code for failure in failures] == ["output_directory_failed"]
    assert not service.is_running


def test_unsafe_request_id_is_rejected_without_worker_start(
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    failures: list[TtsFailure] = []
    service.generation_failed.connect(failures.append)

    service.generate("text remains usable", reference_audio, request_id="../outside")

    assert [failure.code for failure in failures] == ["invalid_request_id"]
    assert not service.is_running


def test_shutdown_sends_request_and_process_exits(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    results: list[TtsGenerationResult] = []
    shutdowns: list[bool] = []
    service.generation_succeeded.connect(results.append)
    service.shutdown_finished.connect(lambda: shutdowns.append(True))
    service.generate("before shutdown", reference_audio)
    wait_until(qapp, lambda: len(results) == 1)

    service.shutdown()

    wait_until(qapp, lambda: shutdowns and not service.is_running)


def test_shutdown_ack_still_has_a_process_exit_deadline(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(shutdown_timeout_ms=150)
    results: list[TtsGenerationResult] = []
    shutdowns: list[bool] = []
    service.generation_succeeded.connect(results.append)
    service.shutdown_finished.connect(lambda: shutdowns.append(True))
    service.generate("__hang_after_shutdown_ack__", reference_audio)
    wait_until(qapp, lambda: len(results) == 1)

    service.shutdown()

    wait_until(qapp, lambda: shutdowns and not service.is_running)
    assert shutdowns == [True]


def test_cancel_pending_classifies_active_pending_unknown_and_preserves_fifo(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    results: list[TtsGenerationResult] = []
    cancellations: list[TtsCancellation] = []
    service.stderr_received.connect(stderr.append)
    service.generation_succeeded.connect(results.append)
    service.generation_cancelled.connect(cancellations.append)
    active_id = service.generate("__slow__", reference_audio, request_id="active")
    removed_id = service.generate("removed", reference_audio, request_id="removed")
    remaining_id = service.generate("remaining", reference_audio, request_id="remaining")
    wait_until(qapp, lambda: '"id": "active"' in "".join(stderr))

    outcome = service.cancel_pending(
        [removed_id, active_id, "unknown", removed_id]
    )
    duplicate = service.cancel_pending([removed_id])

    assert outcome == CancelPendingResult(
        removed_pending_ids=(removed_id,),
        active_ids=(active_id,),
        not_pending_ids=("unknown",),
    )
    assert duplicate.not_pending_ids == (removed_id,)
    assert [event.request_id for event in cancellations] == [removed_id]
    assert service.owned_wavs.get(removed_id).state is OwnedWavState.DELETED
    wait_until(qapp, lambda: len(results) == 2)
    assert [result.request_id for result in results] == [active_id, remaining_id]


def test_cancel_pending_does_not_remove_preload_and_is_reentrancy_safe(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
) -> None:
    reference = tmp_path / "__preload_timeout__.wav"
    reference.write_bytes(b"reference")
    service = service_factory(preload_timeout_ms=5_000, shutdown_timeout_ms=100)
    cancellations: list[TtsCancellation] = []
    preload_id = service.preload(reference, request_id="preload")
    pending_id = service.generate("pending", reference, request_id="pending")

    def reenter(event: TtsCancellation) -> None:
        cancellations.append(event)
        service.generate("added after cancellation", reference, request_id="reentrant")

    service.generation_cancelled.connect(reenter)
    outcome = service.cancel_pending([preload_id, pending_id])

    assert outcome.removed_pending_ids == (pending_id,)
    assert outcome.not_pending_ids == (preload_id,)
    assert [event.request_id for event in cancellations] == [pending_id]


@pytest.mark.parametrize("_iteration", range(10))
def test_accepted_callback_reentrant_cancel_registers_before_physical_completion(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    _iteration: int,
) -> None:
    service = service_factory()
    queue = RecordingPlaybackQueue()
    callback_boundaries: list[tuple[str, frozenset[TtsAcceptedRequestIdentity]]] = []
    pipeline_box: list[AssistantSpeechPipeline] = []

    def cancel_before_pipeline(identity: TtsAcceptedRequestIdentity) -> None:
        pipeline = pipeline_box[0]
        callback_boundaries.append(
            ("begin", frozenset(pipeline._physical_tts_requests))
        )
        outcome = service.cancel_pending((identity.request_id,))
        assert outcome.removed_pending_ids == (identity.request_id,)
        callback_boundaries.append(
            ("end", frozenset(pipeline._physical_tts_requests))
        )

    # Connection order is the attack: this receiver re-enters TtsService before
    # Pipeline receives the accepted identity from the same synchronous signal.
    service.generation_request_accepted.connect(cancel_before_pipeline)
    pipeline = AssistantSpeechPipeline(
        service,
        queue,  # type: ignore[arg-type]
        ahead_chunks=1,
    )
    pipeline_box.append(pipeline)
    interaction_id = f"reentrant-accept-{_iteration}"
    assert pipeline._begin_legacy_interaction(
        interaction_id,
        reference_audio=reference_audio,
    )

    pipeline.feed_delta(interaction_id, "同期再入の順序を確認する十分に長い文章です。")
    pipeline.finish_interaction(
        interaction_id,
        "同期再入の順序を確認する十分に長い文章です。",
    )

    assert callback_boundaries == [("begin", frozenset()), ("end", frozenset())]
    assert pipeline._physical_tts_requests == set()
    pipeline.shutdown()
    assert pipeline.is_quiescent()


@pytest.mark.parametrize("_iteration", range(10))
def test_accepted_callback_duplicate_rejection_cannot_fail_original_interaction(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    _iteration: int,
) -> None:
    service = service_factory()
    queue = RecordingPlaybackQueue()
    failures: list[TtsFailure] = []
    accepted: list[TtsAcceptedRequestIdentity] = []

    def reject_duplicate_before_pipeline(identity: TtsAcceptedRequestIdentity) -> None:
        accepted.append(identity)
        service.generate(
            "rejected duplicate",
            reference_audio,
            request_id=identity.request_id,
        )

    service.generation_request_accepted.connect(reject_duplicate_before_pipeline)
    service.generation_failed.connect(failures.append)
    pipeline = AssistantSpeechPipeline(
        service,
        queue,  # type: ignore[arg-type]
        ahead_chunks=1,
    )
    interaction_id = f"duplicate-during-accept-{_iteration}"
    assert pipeline._begin_legacy_interaction(
        interaction_id,
        reference_audio=reference_audio,
    )
    text = "重複拒否の順序を確認する十分に長い文章です。"
    pipeline.feed_delta(interaction_id, text)
    pipeline.finish_interaction(interaction_id, text)

    assert [failure.code for failure in failures] == ["duplicate_request_id"]
    assert pipeline.interaction_status(interaction_id) is SpeechInteractionStatus.ACTIVE
    assert pipeline._physical_tts_requests == {accepted[0]}

    # A duplicate accepted delivery is idempotent and owns no second slot.
    service.generation_request_accepted.emit(accepted[0])
    assert pipeline._physical_tts_requests == {accepted[0]}

    pipeline.shutdown()
    assert pipeline.is_quiescent()
    service.generation_request_accepted.emit(accepted[0])
    assert pipeline._physical_tts_requests == set()


@pytest.mark.parametrize("_iteration", range(10))
def test_accepted_callback_can_begin_new_interaction_without_cross_releasing_slot(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    _iteration: int,
) -> None:
    service = service_factory()
    queue = RecordingPlaybackQueue()
    pipeline_box: list[AssistantSpeechPipeline] = []
    nested_started = False

    def begin_nested_before_pipeline(_identity: TtsAcceptedRequestIdentity) -> None:
        nonlocal nested_started
        if nested_started:
            return
        nested_started = True
        pipeline = pipeline_box[0]
        nested_id = f"nested-B-{_iteration}"
        assert pipeline._begin_legacy_interaction(
            nested_id,
            reference_audio=reference_audio,
        )
        nested_text = "新しいinteractionの分離を確認する十分に長い文章です。"
        pipeline.feed_delta(nested_id, nested_text)
        pipeline.finish_interaction(nested_id, nested_text)

    service.generation_request_accepted.connect(begin_nested_before_pipeline)
    pipeline = AssistantSpeechPipeline(
        service,
        queue,  # type: ignore[arg-type]
        ahead_chunks=1,
    )
    pipeline_box.append(pipeline)
    original_id = f"original-A-{_iteration}"
    assert pipeline._begin_legacy_interaction(
        original_id,
        reference_audio=reference_audio,
    )
    original_text = "古いinteractionの完了順序を確認する十分に長い文章です。"
    pipeline.feed_delta(original_id, original_text)
    pipeline.finish_interaction(original_id, original_text)

    nested_id = f"nested-B-{_iteration}"
    nested_chunk = pipeline.chunks_for_interaction(nested_id)[0]
    assert nested_chunk.request_id is not None
    nested_identity = pipeline._requests[nested_chunk.request_id].accepted_request
    assert nested_identity is not None
    assert pipeline.interaction_status(original_id) is SpeechInteractionStatus.CANCELLED
    assert pipeline.interaction_status(nested_id) is SpeechInteractionStatus.ACTIVE
    assert pipeline._physical_tts_requests == {nested_identity}

    pipeline.shutdown()
    assert pipeline.is_quiescent()


@pytest.mark.parametrize("_iteration", range(10))
def test_reentrant_same_id_acceptance_binds_to_exact_source_pipeline(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
    _iteration: int,
) -> None:
    service = service_factory()
    queue_a = RecordingPlaybackQueue()
    queue_b = RecordingPlaybackQueue()
    accepted: list[TtsAcceptedRequestIdentity] = []
    pipelines: dict[str, AssistantSpeechPipeline] = {}

    def cancel_a_and_submit_b(identity: TtsAcceptedRequestIdentity) -> None:
        accepted.append(identity)
        if len(accepted) != 1:
            return
        pipelines["A"].cancel_interaction("A")
        assert pipelines["B"]._begin_legacy_interaction(
            "B",
            reference_audio=reference_audio,
        )
        text_b = "Bの音声だけへ帰属する十分に長い文章です。"
        pipelines["B"].feed_delta("B", text_b)
        pipelines["B"].finish_interaction("B", text_b)

    # This receiver deliberately runs before either Pipeline accepted handler.
    service.generation_request_accepted.connect(cancel_a_and_submit_b)
    pipelines["A"] = AssistantSpeechPipeline(
        service,
        queue_a,  # type: ignore[arg-type]
        ahead_chunks=1,
    )
    pipelines["B"] = AssistantSpeechPipeline(
        service,
        queue_b,  # type: ignore[arg-type]
        ahead_chunks=1,
    )
    monkeypatch.setattr(
        "app.services.assistant_speech_pipeline.uuid4",
        lambda: SimpleNamespace(hex="shared-X"),
    )

    assert pipelines["A"]._begin_legacy_interaction(
        "A",
        reference_audio=reference_audio,
    )
    text_a = "Aの取り消される音声を表す十分に長い文章です。"
    pipelines["A"].feed_delta("A", text_a)
    pipelines["A"].finish_interaction("A", text_a)

    assert len(accepted) == 2
    assert accepted[0].request_id == accepted[1].request_id == "shared-X"
    assert accepted[0].reservation_key != accepted[1].reservation_key
    record_a = pipelines["A"]._requests["shared-X"]
    record_b = pipelines["B"]._requests["shared-X"]
    assert record_a.accepted_request == accepted[0]
    assert record_b.accepted_request == accepted[1]

    wait_until(qapp, lambda: len(queue_b.enqueued) == 1)
    assert queue_a.enqueued == []
    assert len(queue_b.enqueued) == 1
    assert queue_b.enqueued[0].path == record_b.output_path
    queue_b.item_terminal.emit(
        PlaybackQueueTerminal(queue_b.enqueued[0], None, "completed")
    )

    pipelines["A"].shutdown()
    pipelines["B"].shutdown()


@pytest.mark.parametrize("_iteration", range(10))
def test_three_level_reentrant_same_id_acceptance_keeps_each_source(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
    _iteration: int,
) -> None:
    service = service_factory()
    queues = {name: RecordingPlaybackQueue() for name in ("A", "B", "C")}
    pipelines: dict[str, AssistantSpeechPipeline] = {}
    accepted: list[TtsAcceptedRequestIdentity] = []

    def submit(name: str) -> None:
        assert pipelines[name]._begin_legacy_interaction(
            name,
            reference_audio=reference_audio,
        )
        text = f"{name}のsubmissionへだけ帰属する十分に長い文章です。"
        pipelines[name].feed_delta(name, text)
        pipelines[name].finish_interaction(name, text)

    def submit_next(identity: TtsAcceptedRequestIdentity) -> None:
        accepted.append(identity)
        if len(accepted) == 1:
            pipelines["A"].cancel_interaction("A")
            submit("B")
        elif len(accepted) == 2:
            pipelines["B"].cancel_interaction("B")
            submit("C")

    service.generation_request_accepted.connect(submit_next)
    for name in ("A", "B", "C"):
        pipelines[name] = AssistantSpeechPipeline(
            service,
            queues[name],  # type: ignore[arg-type]
            ahead_chunks=1,
        )
    monkeypatch.setattr(
        "app.services.assistant_speech_pipeline.uuid4",
        lambda: SimpleNamespace(hex="shared-X"),
    )

    submit("A")

    assert len(accepted) == 3
    assert {identity.request_id for identity in accepted} == {"shared-X"}
    assert len({identity.reservation_key for identity in accepted}) == 3
    for index, name in enumerate(("A", "B", "C")):
        assert pipelines[name]._requests["shared-X"].accepted_request == accepted[index]
    assert pipelines["A"]._physical_tts_requests == set()
    assert pipelines["B"]._physical_tts_requests == set()
    assert pipelines["C"]._physical_tts_requests == {accepted[2]}

    wait_until(qapp, lambda: len(queues["C"].enqueued) == 1)
    assert queues["A"].enqueued == []
    assert queues["B"].enqueued == []
    item_c = queues["C"].enqueued[0]
    assert item_c.path == pipelines["C"]._requests["shared-X"].output_path
    queues["C"].item_terminal.emit(PlaybackQueueTerminal(item_c, None, "completed"))

    for pipeline in pipelines.values():
        pipeline.shutdown()


@pytest.mark.parametrize("_iteration", range(10))
def test_shutdown_during_accepted_callback_settles_exact_submission(
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
    _iteration: int,
) -> None:
    service = service_factory()
    queue = RecordingPlaybackQueue()
    pipeline_box: list[AssistantSpeechPipeline] = []
    accepted: list[TtsAcceptedRequestIdentity] = []

    def shutdown_before_pipeline(identity: TtsAcceptedRequestIdentity) -> None:
        accepted.append(identity)
        pipeline_box[0].shutdown()
        service.shutdown()

    service.generation_request_accepted.connect(shutdown_before_pipeline)
    pipeline = AssistantSpeechPipeline(
        service,
        queue,  # type: ignore[arg-type]
        ahead_chunks=1,
    )
    pipeline_box.append(pipeline)
    monkeypatch.setattr(
        "app.services.assistant_speech_pipeline.uuid4",
        lambda: SimpleNamespace(hex="shutdown-X"),
    )
    assert pipeline._begin_legacy_interaction("A", reference_audio=reference_audio)
    text = "accepted callback中のshutdownを確認する十分に長い文章です。"

    pipeline.feed_delta("A", text)
    pipeline.finish_interaction("A", text)

    assert len(accepted) == 1
    record = pipeline._requests["shutdown-X"]
    assert record.accepted_request == accepted[0]
    assert record.status is SpeechChunkStatus.CANCELLED
    assert pipeline._physical_tts_requests == set()
    assert pipeline.is_quiescent()
    assert not service._post_acceptance_notifications
    assert not service._draining_post_acceptance_notifications


@pytest.mark.parametrize("_iteration", range(10))
def test_post_acceptance_notification_drain_preserves_reentrant_fifo(
    service_factory,
    reference_audio: Path,
    _iteration: int,
) -> None:
    service = service_factory()
    observed: list[str] = []

    def record_cancellation(event: TtsCancellation) -> None:
        observed.append(event.request_id)
        if event.request_id == "A":
            service.generate("", reference_audio, request_id="C")

    def record_failure(event: TtsFailure) -> None:
        observed.append(event.request_id)

    def cancel_nested(identity: TtsAcceptedRequestIdentity) -> None:
        outcome = service.cancel_pending((identity.request_id,))
        assert outcome.removed_pending_ids == (identity.request_id,)
        if identity.request_id == "A":
            service.generate("queued B", reference_audio, request_id="B")

    service.generation_cancelled.connect(record_cancellation)
    service.generation_failed.connect(record_failure)
    service.generation_request_accepted.connect(cancel_nested)

    service.generate("queued A", reference_audio, request_id="A")

    assert observed == ["A", "B", "C"]
    assert not service._post_acceptance_notifications
    assert not service._draining_post_acceptance_notifications


def test_post_acceptance_notification_drain_recovers_after_callback_exception(
    service_factory,
) -> None:
    service = service_factory()
    observed: list[str] = []

    def fail_once() -> None:
        raise RuntimeError("deferred callback failed")

    service._post_acceptance_notifications.extend(
        (fail_once, lambda: observed.append("retained"))
    )

    with pytest.raises(RuntimeError, match="deferred callback failed"):
        service._drain_post_acceptance_notifications()

    assert not service._draining_post_acceptance_notifications
    assert len(service._post_acceptance_notifications) == 1
    service._drain_post_acceptance_notifications()
    assert observed == ["retained"]
    assert not service._post_acceptance_notifications
    assert not service._draining_post_acceptance_notifications


def test_reused_textual_id_keeps_each_accepted_reservation_isolated(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    queue = RecordingPlaybackQueue()
    accepted: list[TtsAcceptedRequestIdentity] = []
    service.generation_request_accepted.connect(accepted.append)
    pipeline = AssistantSpeechPipeline(
        service,
        queue,  # type: ignore[arg-type]
        ahead_chunks=1,
    )
    monkeypatch.setattr(
        "app.services.assistant_speech_pipeline.uuid4",
        lambda: SimpleNamespace(hex="reused"),
    )
    stale_identity: TtsAcceptedRequestIdentity | None = None

    for iteration in range(10):
        interaction_id = f"reused-identity-{iteration}"
        assert pipeline._begin_legacy_interaction(
            interaction_id,
            reference_audio=reference_audio,
        )
        text = f"同じ文字列IDの予約分離を確認する十分に長い文章です。{iteration}"
        pipeline.feed_delta(interaction_id, text)
        pipeline.finish_interaction(interaction_id, text)
        current_identity = accepted[-1]

        assert current_identity.request_id == "reused"
        assert current_identity != stale_identity
        assert pipeline._physical_tts_requests == {current_identity}

        if stale_identity is not None:
            service.request_physically_completed.emit(stale_identity)
        service.request_physically_completed.emit("reused")
        service.request_physically_completed.emit(
            TtsAcceptedRequestIdentity(
                "reused",
                f"rejected-or-wrong-reservation-{iteration}",
            )
        )
        assert pipeline._physical_tts_requests == {current_identity}

        outcome = service.cancel_pending(("reused",))
        assert outcome.removed_pending_ids == ("reused",)
        assert pipeline._physical_tts_requests == set()
        stale_identity = current_identity

    pipeline.shutdown()
    assert pipeline.is_quiescent()


def test_validated_generation_during_shutdown_remains_success_and_is_discarded(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(shutdown_timeout_ms=500)
    stderr: list[str] = []
    results: list[TtsGenerationResult] = []
    failures: list[TtsFailure] = []
    cancellations: list[TtsCancellation] = []
    shutdowns: list[bool] = []
    service.stderr_received.connect(stderr.append)
    service.generation_succeeded.connect(results.append)
    service.generation_failed.connect(failures.append)
    service.generation_cancelled.connect(cancellations.append)
    service.shutdown_finished.connect(lambda: shutdowns.append(True))
    request_id = service.generate("__slow__", reference_audio, request_id="active-shutdown")
    wait_until(qapp, lambda: '"id": "active-shutdown"' in "".join(stderr))

    service.shutdown()
    wait_until(qapp, lambda: shutdowns and not service.is_running)

    assert service.is_closing
    assert [result.request_id for result in results] == [request_id]
    assert failures == []
    assert cancellations == []
    assert service.owned_wavs.get(request_id).state is OwnedWavState.DELETED


def test_pipeline_discards_registered_active_success_during_shutdown(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(shutdown_timeout_ms=500)
    queue = RecordingPlaybackQueue()
    pipeline = AssistantSpeechPipeline(
        service,
        queue,  # type: ignore[arg-type]
        ahead_chunks=1,
    )
    stderr: list[str] = []
    shutdowns: list[bool] = []
    service.stderr_received.connect(stderr.append)
    service.shutdown_finished.connect(lambda: shutdowns.append(True))
    pipeline._begin_legacy_interaction("closing", reference_audio=reference_audio)
    pipeline.feed_delta("closing", "__slow__")
    pipeline.finish_interaction("closing", "__slow__")
    initial = pipeline.chunks_for_interaction("closing")
    assert len(initial) == 1
    request_id = initial[0].request_id
    assert request_id is not None
    assert initial[0].status is SpeechChunkStatus.GENERATING
    wait_until(qapp, lambda: f'"id": "{request_id}"' in "".join(stderr))

    service.shutdown()
    wait_until(qapp, lambda: bool(shutdowns) and not service.is_running)

    chunk = pipeline.chunks_for_interaction("closing")[0]
    record = service.owned_wavs.get(request_id)
    assert record is not None
    assert service.is_closing
    assert pipeline.interaction_status("closing") is SpeechInteractionStatus.CANCELLED
    assert chunk.request_id == request_id
    assert chunk.reservation_key == record.reservation_key
    assert chunk.status is SpeechChunkStatus.DISCARDED
    assert queue.enqueued == []
    assert queue.clear_calls == 0
    assert not record.referenced
    assert record.cleanup_requested
    assert record.delete_confirmed
    assert record.state is OwnedWavState.DELETED
    assert service._output_obligations == {}


def test_success_callback_shutdown_waits_for_post_notification_cleanup(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(shutdown_timeout_ms=500)
    registry = service.owned_wavs
    results: list[TtsGenerationResult] = []
    shutdown_observations: list[tuple[bool, bool]] = []
    nested_shutdown_counts: list[int] = []

    def shutdown_from_success(result: TtsGenerationResult) -> None:
        results.append(result)
        service.shutdown()
        nested = QEventLoop()
        QTimer.singleShot(150, nested.quit)
        nested.exec()
        nested_shutdown_counts.append(len(shutdown_observations))

    def close_registry_after_quiescence() -> None:
        record = registry.get("success-shutdown")
        shutdown_observations.append(
            (bool(record.cleanup_requested), bool(record.delete_confirmed))
        )
        assert service._accepted_requests == {}
        registry.close()

    service.generation_succeeded.connect(shutdown_from_success)
    service.shutdown_finished.connect(close_registry_after_quiescence)
    service.generate(
        "success callback shutdown",
        reference_audio,
        request_id="success-shutdown",
    )

    wait_until(qapp, lambda: len(shutdown_observations) == 1)

    assert [result.request_id for result in results] == ["success-shutdown"]
    assert nested_shutdown_counts == [0]
    assert shutdown_observations == [(True, True)]


def test_validated_preload_during_shutdown_remains_success(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
) -> None:
    reference = tmp_path / "__preload_slow__.wav"
    reference.write_bytes(b"reference")
    service = service_factory(shutdown_timeout_ms=500)
    stderr: list[str] = []
    results: list[TtsPreloadResult] = []
    failures: list[TtsPreloadFailure] = []
    cancellations: list[TtsPreloadCancellation] = []
    service.stderr_received.connect(stderr.append)
    service.preload_succeeded.connect(results.append)
    service.preload_failed.connect(failures.append)
    service.preload_cancelled.connect(cancellations.append)
    request_id = service.preload(reference, request_id="v3-active-preload-success")
    wait_until(
        qapp,
        lambda: '"id": "v3-active-preload-success"' in "".join(stderr),
    )

    service.shutdown()
    wait_until(qapp, lambda: not service.is_running)

    assert [result.request_id for result in results] == [request_id]
    assert failures == []
    assert cancellations == []
    assert not service.capability_negotiation_complete
    assert service.protocol_version is None
    assert service.capabilities == frozenset()
    assert service.runtime_generation is None


def test_shutdown_reentered_from_loading_signal_cancels_registered_preload_once(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    cancellations: list[TtsPreloadCancellation] = []
    failures: list[TtsPreloadFailure] = []
    shutdowns: list[bool] = []
    service.preload_cancelled.connect(cancellations.append)
    service.preload_failed.connect(failures.append)
    service.shutdown_finished.connect(lambda: shutdowns.append(True))

    def shutdown_while_loading(state: TtsPreloadState) -> None:
        if state is TtsPreloadState.LOADING:
            service.shutdown()

    service.preload_state_changed.connect(shutdown_while_loading)
    request_id = service.preload(reference_audio, request_id="loading-reentry")
    qapp.processEvents()

    assert [(event.request_id, event.reason) for event in cancellations] == [
        (request_id, "service_shutting_down")
    ]
    assert failures == []
    assert shutdowns == [True]
    assert service._active is None
    assert not service._queue


def test_active_generation_forced_shutdown_still_has_one_terminal(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(shutdown_timeout_ms=100, generation_timeout_ms=5_000)
    stderr: list[str] = []
    cancellations: list[TtsCancellation] = []
    service.stderr_received.connect(stderr.append)
    service.generation_cancelled.connect(cancellations.append)
    request_id = service.generate("__timeout__", reference_audio, request_id="forced")
    wait_until(qapp, lambda: '"id": "forced"' in "".join(stderr))

    service.shutdown()
    wait_until(qapp, lambda: not service.is_running)

    assert [(event.request_id, event.reason) for event in cancellations] == [
        (request_id, "service_shutting_down")
    ]


def test_cancel_signal_reentrancy_appends_after_preserved_queue(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    results: list[TtsGenerationResult] = []
    service.stderr_received.connect(stderr.append)
    service.generation_succeeded.connect(results.append)
    service.generate("__slow__", reference_audio, request_id="active")
    service.generate("remove", reference_audio, request_id="remove")
    service.generate("preserved", reference_audio, request_id="preserved")
    wait_until(qapp, lambda: '"id": "active"' in "".join(stderr))

    service.generation_cancelled.connect(
        lambda _event: service.generate("reentrant", reference_audio, request_id="reentrant")
    )
    service.cancel_pending(["remove"])
    wait_until(qapp, lambda: len(results) == 3)

    assert [result.request_id for result in results] == [
        "active",
        "preserved",
        "reentrant",
    ]


@pytest.mark.parametrize(
    ("scenario", "text", "expected_kind", "expected_detail"),
    [
        ("normal", "__slow__", "failed", "storage_failure"),
        ("application_error", "__slow_error__", "failed", "generation_failed"),
        ("crash", "__slow_crash__", "failed", "worker_crashed"),
        ("timeout", "__timeout__", "failed", "generation_timeout"),
        ("shutdown", "__timeout__", "cancelled", "service_shutting_down"),
        ("late_success", "__slow__", "failed", "storage_failure"),
    ],
)
def test_all_generation_endings_recover_cleanup_after_manifest_failures(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    scenario: str,
    text: str,
    expected_kind: str,
    expected_detail: str,
) -> None:
    service = service_factory(
        generation_timeout_ms=TEST_OPERATION_TIMEOUT_MS,
        shutdown_timeout_ms=100 if scenario == "shutdown" else 500,
    )
    registry = service.owned_wavs
    registry.max_files = 1
    storage_available = True
    original_persist = registry._persist
    stderr: list[str] = []
    terminal_events: list[tuple[str, str, str]] = []
    results: list[TtsGenerationResult] = []
    service.stderr_received.connect(stderr.append)
    service.generation_succeeded.connect(
        lambda event: (
            results.append(event),
            terminal_events.append(("succeeded", event.request_id, "")),
        )
    )
    service.generation_failed.connect(
        lambda event: terminal_events.append(("failed", event.request_id, event.code))
    )
    service.generation_cancelled.connect(
        lambda event: terminal_events.append(
            ("cancelled", event.request_id, event.reason)
        )
    )

    def fail_terminal_manifest_updates() -> None:
        record = registry.get("A")
        if (
            record is not None
            and not storage_available
            and (
                record.writer_finished
                or record.cleanup_requested
                or record.delete_confirmed
            )
        ):
            raise OSError("manifest unavailable")
        original_persist()

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(registry, "_persist", fail_terminal_manifest_updates)
        service.generate(text, reference_audio, request_id="A")
        wait_until(qapp, lambda: '"id": "A"' in "".join(stderr))
        if scenario == "timeout":
            worker = service._current_worker
            assert worker is not None and worker.request_timer is not None
            worker.request_timer.start(200)
        storage_available = False
        if scenario in {"shutdown", "late_success"}:
            service.shutdown()

        requires_exit = scenario in {"crash", "timeout", "shutdown", "late_success"}
        wait_until(
            qapp,
            lambda: (
                any(event[1] == "A" for event in terminal_events)
                and (not requires_exit or not service.is_running)
            ),
            timeout=5.0,
        )

        a_events = [event for event in terminal_events if event[1] == "A"]
        assert a_events == [(expected_kind, "A", expected_detail)]
        record = registry.get("A")
        assert record is not None
        assert record.writer_finished
        assert record.cleanup_requested
        assert not record.delete_confirmed

        storage_available = True
        assert registry.retry_cleanup() == ("A",)
        assert registry.get("A").delete_confirmed
        assert not record.path.exists()

        if service.is_closing:
            registry.reserve("B")
        else:
            service.generate("storage recovered", reference_audio, request_id="B")
            wait_until(qapp, lambda: any(result.request_id == "B" for result in results))
    finally:
        monkeypatch.undo()


def test_owned_wav_cleanup_uses_qt_scheduled_retry(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    results: list[TtsGenerationResult] = []
    original_unlink = Path.unlink
    original_disposition = service.owned_wavs._set_windows_delete_disposition
    wav_failures_remaining = 1

    def fail_first_wav_unlink(
        candidate: Path,
        *args: object,
        **kwargs: object,
    ) -> None:
        nonlocal wav_failures_remaining
        if candidate.suffix == ".wav" and wav_failures_remaining:
            wav_failures_remaining -= 1
            raise PermissionError("media file is temporarily busy")
        original_unlink(candidate, *args, **kwargs)

    def fail_first_wav_disposition(handle: int) -> None:
        nonlocal wav_failures_remaining
        if wav_failures_remaining:
            wav_failures_remaining -= 1
            raise PermissionError("media file is temporarily busy")
        original_disposition(handle)

    if sys.platform == "win32":
        monkeypatch.setattr(
            service.owned_wavs,
            "_set_windows_delete_disposition",
            fail_first_wav_disposition,
        )
    else:
        monkeypatch.setattr(Path, "unlink", fail_first_wav_unlink)

    def accept_success(result: TtsGenerationResult) -> None:
        results.append(result)
        assert not service.discard_generated_output(
            result.request_id,
            reservation_key=result.reservation_key,
        )

    service.generation_succeeded.connect(accept_success)
    service.generate("automatic cleanup retry", reference_audio, request_id="retry-A")

    wait_until(qapp, lambda: len(results) == 1)
    wait_until(
        qapp,
        lambda: service.owned_wavs.get("retry-A").delete_confirmed,
    )

    assert wav_failures_remaining == 0
    assert not results[0].output_path.exists()


def test_process_finished_boundary_blocks_nested_dispatch_from_failure_callback(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    failures: list[TtsFailure] = []
    results: list[TtsGenerationResult] = []
    nested_boundary_states: list[tuple[int | None, str | None]] = []
    service.generation_succeeded.connect(results.append)

    def generate_inside_old_generation_failure(failure: TtsFailure) -> None:
        failures.append(failure)
        if failure.request_id != "A":
            return
        service.generate("new generation", reference_audio, request_id="B")
        nested = QEventLoop()
        QTimer.singleShot(75, nested.quit)
        nested.exec()
        nested_boundary_states.append(
            (
                (
                    service._generation_transition.generation
                    if service._generation_transition is not None
                    else None
                ),
                service._active.request_id if service._active is not None else None,
            )
        )

    service.generation_failed.connect(generate_inside_old_generation_failure)
    service.generate("__crash__", reference_audio, request_id="A")

    wait_until(qapp, lambda: any(result.request_id == "B" for result in results))

    assert [(failure.request_id, failure.code) for failure in failures] == [
        ("A", "worker_crashed")
    ]
    assert nested_boundary_states == [(1, None)]
    assert [result.request_id for result in results] == ["B"]
    assert service.worker_generation == 2


def test_protocol_failure_transition_keeps_reentrant_requests_off_old_process(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    failures: list[TtsFailure] = []
    results: list[TtsGenerationResult] = []
    starts: list[bool] = []
    nested_states: list[tuple[bool, int, str | None, bool]] = []
    service.process_started.connect(lambda: starts.append(True))

    def accept_success(result: TtsGenerationResult) -> None:
        results.append(result)
        assert service.discard_generated_output(
            result.request_id,
            reservation_key=result.reservation_key,
        )

    def enqueue_inside_protocol_failure(failure: TtsFailure) -> None:
        failures.append(failure)
        if failure.request_id != "A":
            return
        failed_process = service._process
        service.generate("second generation", reference_audio, request_id="B")
        service.generate("third generation", reference_audio, request_id="C")
        nested = QEventLoop()
        QTimer.singleShot(25, nested.quit)
        nested.exec()
        transition = service._generation_transition
        nested_states.append(
            (
                service._process is failed_process,
                service.worker_generation,
                service._active.request_id if service._active is not None else None,
                transition is not None and transition.process is failed_process,
            )
        )

    service.generation_succeeded.connect(accept_success)
    service.generation_failed.connect(enqueue_inside_protocol_failure)
    service.generate("__malformed_then_exit__", reference_audio, request_id="A")

    wait_until(qapp, lambda: len(results) == 2)

    assert [(failure.request_id, failure.code) for failure in failures] == [
        ("A", "protocol_error")
    ]
    assert nested_states == [(True, 1, None, True)]
    assert [result.request_id for result in results] == ["B", "C"]
    assert starts == [True, True]
    assert service.worker_generation == 2
    assert all(
        service.owned_wavs.get(request_id).delete_confirmed
        for request_id in ("A", "B", "C")
    )


def test_timeout_transition_defers_reentrant_preload_until_old_process_exit(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(
        generation_timeout_ms=50,
        preload_timeout_ms=TEST_OPERATION_TIMEOUT_MS,
    )
    failures: list[TtsFailure] = []
    preload_results: list[TtsPreloadResult] = []
    starts: list[bool] = []
    nested_states: list[tuple[bool, int, str | None, bool]] = []
    service.preload_succeeded.connect(preload_results.append)
    service.process_started.connect(lambda: starts.append(True))

    def preload_inside_timeout_failure(failure: TtsFailure) -> None:
        failures.append(failure)
        if failure.request_id != "A":
            return
        failed_process = service._process
        service.preload(reference_audio, request_id="B")
        nested = QEventLoop()
        QTimer.singleShot(25, nested.quit)
        nested.exec()
        transition = service._generation_transition
        nested_states.append(
            (
                service._process is failed_process,
                service.worker_generation,
                service._active.request_id if service._active is not None else None,
                transition is not None and transition.process is failed_process,
            )
        )

    service.generation_failed.connect(preload_inside_timeout_failure)
    service.generate("__timeout_then_exit__", reference_audio, request_id="A")

    wait_until(qapp, lambda: len(preload_results) == 1)

    assert [(failure.request_id, failure.code) for failure in failures] == [
        ("A", "generation_timeout")
    ]
    assert nested_states == [(True, 1, None, True)]
    assert preload_results == [TtsPreloadResult(request_id="B", already_loaded=False)]
    assert starts == [True, True]
    assert service.worker_generation == 2
    assert service.owned_wavs.get("A").delete_confirmed


def test_timeout_late_success_does_not_expand_failure_cohort(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(generation_timeout_ms=40)
    stderr: list[str] = []
    terminal_events: list[tuple[str, str, str]] = []
    nested_queues: list[tuple[str, ...]] = []
    service.stderr_received.connect(stderr.append)

    def accept_success(result: TtsGenerationResult) -> None:
        terminal_events.append((result.request_id, "succeeded", ""))
        assert service.discard_generated_output(
            result.request_id,
            reservation_key=result.reservation_key,
        )

    def enqueue_after_timeout(failure: TtsFailure) -> None:
        terminal_events.append((failure.request_id, "failed", failure.code))
        if failure.request_id != "A":
            return
        service._generation_timeout_ms = TEST_OPERATION_TIMEOUT_MS
        service.generate("next B", reference_audio, request_id="B")
        service.generate("next C", reference_audio, request_id="C")
        nested = QEventLoop()
        QTimer.singleShot(250, nested.quit)
        nested.exec()
        nested_queues.append(tuple(request.request_id for request in service._queue))

    service.generation_succeeded.connect(accept_success)
    service.generation_failed.connect(enqueue_after_timeout)
    service.generate("__slow__", reference_audio, request_id="A")

    wait_until(qapp, lambda: len(terminal_events) == 3)

    assert terminal_events == [
        ("A", "failed", "generation_timeout"),
        ("B", "succeeded", ""),
        ("C", "succeeded", ""),
    ]
    assert nested_queues == [("B", "C")]
    assert dispatched_request_counts(stderr) == Counter({"A": 1, "B": 1, "C": 1})
    assert service.worker_generation == 2
    assert all(
        service.owned_wavs.get(request_id).delete_confirmed
        for request_id in ("A", "B", "C")
    )


def test_timeout_late_success_does_not_fail_reentrant_preload(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(
        generation_timeout_ms=40,
        preload_timeout_ms=TEST_OPERATION_TIMEOUT_MS,
    )
    stderr: list[str] = []
    failures: list[TtsFailure] = []
    preload_results: list[TtsPreloadResult] = []
    nested_queues: list[tuple[str, ...]] = []
    service.stderr_received.connect(stderr.append)
    service.preload_succeeded.connect(preload_results.append)

    def preload_after_timeout(failure: TtsFailure) -> None:
        failures.append(failure)
        if failure.request_id != "A":
            return
        service.preload(reference_audio, request_id="B")
        nested = QEventLoop()
        QTimer.singleShot(250, nested.quit)
        nested.exec()
        nested_queues.append(tuple(request.request_id for request in service._queue))

    service.generation_failed.connect(preload_after_timeout)
    service.generate("__slow__", reference_audio, request_id="A")

    wait_until(qapp, lambda: len(preload_results) == 1)

    assert [(event.request_id, event.code) for event in failures] == [
        ("A", "generation_timeout")
    ]
    assert preload_results == [TtsPreloadResult(request_id="B", already_loaded=False)]
    assert nested_queues == [("B",)]
    assert dispatched_request_counts(stderr) == Counter({"A": 1, "B": 1})
    assert service.worker_generation == 2
    assert service.owned_wavs.get("A").delete_confirmed


@pytest.mark.parametrize(
    "late_text",
    ["__slow_error__", "__slow_malformed__", "__slow_id_mismatch__"],
)
def test_late_old_generation_protocol_data_does_not_fail_new_queue(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    late_text: str,
) -> None:
    service = service_factory(generation_timeout_ms=40)
    stderr: list[str] = []
    terminal_events: list[tuple[str, str, str]] = []
    service.stderr_received.connect(stderr.append)

    def accept_success(result: TtsGenerationResult) -> None:
        terminal_events.append((result.request_id, "succeeded", ""))
        assert service.discard_generated_output(
            result.request_id,
            reservation_key=result.reservation_key,
        )

    def enqueue_after_timeout(failure: TtsFailure) -> None:
        terminal_events.append((failure.request_id, "failed", failure.code))
        if failure.request_id != "A":
            return
        service._generation_timeout_ms = TEST_OPERATION_TIMEOUT_MS
        service.generate("new generation", reference_audio, request_id="B")
        nested = QEventLoop()
        QTimer.singleShot(250, nested.quit)
        nested.exec()

    service.generation_succeeded.connect(accept_success)
    service.generation_failed.connect(enqueue_after_timeout)
    service.generate(late_text, reference_audio, request_id="A")

    wait_until(qapp, lambda: len(terminal_events) == 2)

    assert terminal_events == [
        ("A", "failed", "generation_timeout"),
        ("B", "succeeded", ""),
    ]
    assert dispatched_request_counts(stderr) == Counter({"A": 1, "B": 1})
    assert service.worker_generation == 2
    assert all(
        service.owned_wavs.get(request_id).delete_confirmed
        for request_id in ("A", "B")
    )


def test_repeated_failure_reentry_cannot_expand_transition_cohort(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(generation_timeout_ms=40)
    stderr: list[str] = []
    terminal_events: list[tuple[str, str, str]] = []
    cohort_ids: list[tuple[str, ...]] = []
    service.stderr_received.connect(stderr.append)

    def accept_success(result: TtsGenerationResult) -> None:
        terminal_events.append((result.request_id, "succeeded", ""))
        assert service.discard_generated_output(
            result.request_id,
            reservation_key=result.reservation_key,
        )

    def reenter_failure_handler(failure: TtsFailure) -> None:
        terminal_events.append((failure.request_id, "failed", failure.code))
        if failure.request_id != "A":
            return
        service._generation_timeout_ms = TEST_OPERATION_TIMEOUT_MS
        service.generate("next B", reference_audio, request_id="B")
        service.generate("next C", reference_audio, request_id="C")
        transition = service._generation_transition
        assert transition is not None
        cohort_ids.append(tuple(request.request_id for request in transition.failure_cohort))
        service._protocol_failure("late protocol event one")
        service._protocol_failure("late protocol event two")
        cohort_ids.append(tuple(request.request_id for request in transition.failure_cohort))
        nested = QEventLoop()
        QTimer.singleShot(175, nested.quit)
        nested.exec()

    service.generation_succeeded.connect(accept_success)
    service.generation_failed.connect(reenter_failure_handler)
    service.generate("__timeout__", reference_audio, request_id="A")

    wait_until(qapp, lambda: len(terminal_events) == 3)

    assert terminal_events == [
        ("A", "failed", "generation_timeout"),
        ("B", "succeeded", ""),
        ("C", "succeeded", ""),
    ]
    assert cohort_ids == [("A",), ("A",)]
    assert dispatched_request_counts(stderr) == Counter({"A": 1, "B": 1, "C": 1})
    assert service.worker_generation == 2
    assert all(
        service.owned_wavs.get(request_id).delete_confirmed
        for request_id in ("A", "B", "C")
    )


def test_buffered_success_callback_request_survives_old_worker_retirement(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    terminal_events: list[tuple[str, str]] = []
    terminal_generations: dict[str, int] = {}
    starts: list[int] = []
    service.stderr_received.connect(stderr.append)

    def disconnect_first_stdout_reader() -> None:
        starts.append(service.worker_generation)
        if len(starts) == 1:
            service._process.readyReadStandardOutput.disconnect()

    def accept_success(result: TtsGenerationResult) -> None:
        terminal_events.append((result.request_id, "succeeded"))
        request = tracked_request(service, result.request_id)
        assert request.terminal_kind == "succeeded"
        assert request.notification_state.value == "emitting"
        assert request.cleanup_handed_off
        assert request.dispatched_generation is not None
        terminal_generations[result.request_id] = request.dispatched_generation
        assert service.discard_generated_output(
            result.request_id,
            reservation_key=result.reservation_key,
        )
        if result.request_id == "A":
            service.generate("new generation", reference_audio, request_id="B")
            nested = QEventLoop()
            QTimer.singleShot(75, nested.quit)
            nested.exec()

    service.process_started.connect(disconnect_first_stdout_reader)
    service.generation_succeeded.connect(accept_success)
    service.generation_failed.connect(
        lambda event: terminal_events.append(
            (event.request_id, f"failed:{event.code}")
        )
    )
    service.generate("__success_then_exit__", reference_audio, request_id="A")

    wait_until(qapp, lambda: len(terminal_events) == 2)

    assert terminal_events == [("A", "succeeded"), ("B", "succeeded")]
    assert terminal_generations == {"A": 1, "B": 2}
    assert dispatched_request_counts(stderr) == Counter({"A": 1, "B": 1})
    assert starts == [1, 2]
    assert service._accepted_requests == {}
    assert service._terminal_batches == []
    assert all(
        service.owned_wavs.get(request_id).delete_confirmed
        for request_id in ("A", "B")
    )


def test_shutdown_waits_for_crashed_worker_failure_batch_and_cleanup_handoff(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    registry = service.owned_wavs
    terminal_ids: list[str] = []
    shutdown_observations: list[tuple[tuple[str, ...], tuple[bool, ...]]] = []

    def shutdown_from_first_failure(event: TtsFailure) -> None:
        terminal_ids.append(event.request_id)
        if event.request_id == "A":
            service.shutdown()
            nested = QEventLoop()
            QTimer.singleShot(75, nested.quit)
            nested.exec()

    def close_registry_after_quiescence() -> None:
        assert service._accepted_requests == {}
        assert service._terminal_batches == []
        assert service._generation_transition is None
        shutdown_observations.append(
            (
                tuple(terminal_ids),
                tuple(
                    bool(registry.get(request_id).cleanup_requested)
                    for request_id in ("A", "B", "C")
                ),
            )
        )
        registry.close()

    service.generation_failed.connect(shutdown_from_first_failure)
    service.shutdown_finished.connect(close_registry_after_quiescence)
    service.generate("__crash__", reference_audio, request_id="A")
    service.generate("queued B", reference_audio, request_id="B")
    service.generate("queued C", reference_audio, request_id="C")

    wait_until(qapp, lambda: len(shutdown_observations) == 1)

    assert terminal_ids == ["A", "B", "C"]
    assert shutdown_observations == [
        (("A", "B", "C"), (True, True, True))
    ]


def test_cancel_batch_finishes_before_not_running_shutdown_signal(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    registry = service.owned_wavs
    cancelled_ids: list[str] = []
    shutdown_observations: list[tuple[tuple[str, ...], tuple[bool, ...]]] = []

    def shutdown_from_first_cancellation(event: TtsCancellation) -> None:
        cancelled_ids.append(event.request_id)
        if event.request_id == "A":
            assert not service.is_running
            service.shutdown()
            nested = QEventLoop()
            QTimer.singleShot(50, nested.quit)
            nested.exec()

    def close_registry_after_quiescence() -> None:
        assert service._accepted_requests == {}
        assert service._terminal_batches == []
        assert service._generation_transition is None
        shutdown_observations.append(
            (
                tuple(cancelled_ids),
                tuple(
                    bool(registry.get(request_id).cleanup_requested)
                    for request_id in ("A", "B")
                ),
            )
        )
        registry.close()

    service.generation_cancelled.connect(shutdown_from_first_cancellation)
    service.shutdown_finished.connect(close_registry_after_quiescence)
    service.generate("pending A", reference_audio, request_id="A")
    service.generate("pending B", reference_audio, request_id="B")

    outcome = service.cancel_pending(["A", "B"])
    wait_until(qapp, lambda: len(shutdown_observations) == 1)

    assert outcome.removed_pending_ids == ("A", "B")
    assert cancelled_ids == ["A", "B"]
    assert shutdown_observations == [(("A", "B"), (True, True))]


def test_cancel_cleanup_boundary_failure_blocks_reentrant_shutdown_until_retry(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    registry = service.owned_wavs
    registry.max_files = 1
    cancelled_ids: list[str] = []
    shutdown_count = 0

    service.generate("pending A", reference_audio, request_id="A")
    blocked_ids = {"A"}
    block_cleanup_boundaries(registry, monkeypatch, blocked_ids)

    def shutdown_reentrantly(event: TtsCancellation) -> None:
        cancelled_ids.append(event.request_id)
        service.shutdown()
        nested = QEventLoop()
        QTimer.singleShot(50, nested.quit)
        nested.exec()

    def record_shutdown() -> None:
        nonlocal shutdown_count
        shutdown_count += 1

    service.generation_cancelled.connect(shutdown_reentrantly)
    service.shutdown_finished.connect(record_shutdown)

    outcome = service.cancel_pending(["A"])

    request = tracked_request(service, "A")
    record = registry.get("A")
    assert outcome.removed_pending_ids == ("A",)
    assert cancelled_ids == ["A"]
    assert request.terminal_kind == "cancelled"
    assert request.notification_state.value == "emitted"
    assert not request.cleanup_handed_off
    assert record is not None and not record.cleanup_requested
    assert shutdown_count == 0
    assert service._terminal_batches
    with pytest.raises(OwnedWavLimitExceeded):
        registry.reserve("blocked-by-A")

    blocked_ids.clear()
    wait_until(qapp, lambda: shutdown_count == 1)

    record = registry.get("A")
    assert record is not None and record.cleanup_requested
    assert record.delete_confirmed
    assert service._accepted_requests == {}
    assert service._terminal_batches == []
    registry.reserve("replacement")


def test_crash_cleanup_boundary_failure_retains_owner_until_shutdown_retry(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    registry = service.owned_wavs
    terminal_ids: list[str] = []
    shutdown_count = 0

    service.generate("__slow_crash__", reference_audio, request_id="A")
    service.generate("queued B", reference_audio, request_id="B")
    wait_until(qapp, lambda: bool(registry.get("A").writer_started))
    blocked_ids = {"A", "B"}
    block_cleanup_boundaries(registry, monkeypatch, blocked_ids)

    def shutdown_from_first_failure(event: TtsFailure) -> None:
        terminal_ids.append(event.request_id)
        if event.request_id == "A":
            service.shutdown()

    def record_shutdown() -> None:
        nonlocal shutdown_count
        shutdown_count += 1

    service.generation_failed.connect(shutdown_from_first_failure)
    service.shutdown_finished.connect(record_shutdown)

    wait_until(qapp, lambda: len(terminal_ids) == 2)

    assert terminal_ids == ["A", "B"]
    assert shutdown_count == 0
    assert {
        request.request_id
        for request in service._accepted_requests.values()
    } == {"A", "B"}
    assert all(
        not tracked_request(service, request_id).cleanup_handed_off
        for request_id in ("A", "B")
    )
    assert all(
        not registry.get(request_id).cleanup_requested
        for request_id in ("A", "B")
    )
    assert service._terminal_batches

    blocked_ids.clear()
    service.retry_cleanup_handoffs()
    wait_until(qapp, lambda: shutdown_count == 1)

    assert service._accepted_requests == {}
    assert service._terminal_batches == []
    assert all(
        registry.get(request_id).cleanup_requested
        and registry.get(request_id).delete_confirmed
        for request_id in ("A", "B")
    )


def test_partial_crash_cleanup_handoff_keeps_entire_batch_open(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    registry = service.owned_wavs
    terminal_ids: list[str] = []
    shutdown_count = 0

    service.generate("__crash__", reference_audio, request_id="A")
    service.generate("queued B", reference_audio, request_id="B")
    blocked_ids = {"B"}
    block_cleanup_boundaries(registry, monkeypatch, blocked_ids)

    def shutdown_from_first_failure(event: TtsFailure) -> None:
        terminal_ids.append(event.request_id)
        if event.request_id == "A":
            service.shutdown()

    def record_shutdown() -> None:
        nonlocal shutdown_count
        shutdown_count += 1

    service.generation_failed.connect(shutdown_from_first_failure)
    service.shutdown_finished.connect(record_shutdown)

    wait_until(qapp, lambda: len(terminal_ids) == 2)

    assert terminal_ids == ["A", "B"]
    assert shutdown_count == 0
    assert registry.get("A").cleanup_requested
    assert registry.get("A").delete_confirmed
    assert not registry.get("B").cleanup_requested
    assert {
        request.request_id
        for request in service._accepted_requests.values()
    } == {"B"}
    assert service._terminal_batches

    blocked_ids.clear()
    service.retry_cleanup_handoffs()
    wait_until(qapp, lambda: shutdown_count == 1)

    assert registry.get("B").cleanup_requested
    assert registry.get("B").delete_confirmed
    assert service._accepted_requests == {}
    assert service._terminal_batches == []


def test_cleanup_ack_survives_history_compaction_and_shutdown_settles(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    registry = service.owned_wavs
    registry.max_files = 300
    cancelled: list[str] = []
    shutdowns: list[bool] = []
    service.generation_cancelled.connect(lambda event: cancelled.append(event.request_id))
    service.shutdown_finished.connect(lambda: shutdowns.append(True))

    service.generate("old pending request", reference_audio, request_id="A")
    old_record = registry.get("A")
    assert old_record is not None
    old_key = old_record.reservation_key
    for index in range(256):
        request_id = f"history-{index}"
        registry.reserve(request_id)
        assert registry.request_cleanup(request_id)

    outcome = service.cancel_pending(["A"])
    service.shutdown()
    wait_until(qapp, lambda: shutdowns == [True])

    assert outcome.removed_pending_ids == ("A",)
    assert cancelled == ["A"]
    assert registry.get_by_reservation_key(old_key) is None
    assert service._accepted_requests == {}
    assert service._terminal_batches == []
    assert old_key not in service._output_obligations
    registry.max_files = 1
    registry.reserve("replacement")


def test_generate_survives_cleanup_retry_compaction_mutating_record_set(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    registry = service.owned_wavs
    registry.max_files = 300
    b_path = registry.reserve("B")
    original_unlink = Path.unlink
    block_b_unlink = True

    def temporarily_block_b(
        candidate: Path,
        *args: object,
        **kwargs: object,
    ) -> None:
        if candidate == b_path and block_b_unlink:
            raise PermissionError("B is temporarily busy")
        original_unlink(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", temporarily_block_b)
    assert not registry.request_cleanup("B")
    block_b_unlink = False

    a_path = registry.reserve("A")
    registry.mark_writing("A")
    a_path.write_bytes(b"wav")
    registry.mark_ready("A", a_path)
    a_key = registry.get("A").reservation_key
    for index in range(256):
        request_id = f"history-{index}"
        registry.reserve(request_id)
        assert registry.request_cleanup(request_id)

    original_persist = registry._persist
    fail_a_deleted_persist = True

    def fail_a_manifest_after_unlink() -> None:
        record = registry.get_by_reservation_key(a_key)
        if (
            record is not None
            and record.delete_confirmed
            and record.manifest_dirty
            and fail_a_deleted_persist
        ):
            raise OSError("A manifest update temporarily failed")
        original_persist()

    monkeypatch.setattr(registry, "_persist", fail_a_manifest_after_unlink)
    assert not registry.request_cleanup("A")
    fail_a_deleted_persist = False
    successes: list[TtsGenerationResult] = []
    failures: list[TtsFailure] = []

    def accept_success(result: TtsGenerationResult) -> None:
        successes.append(result)
        assert service.discard_generated_output(
            result.request_id,
            reservation_key=result.reservation_key,
        )

    service.generation_succeeded.connect(accept_success)
    service.generation_failed.connect(failures.append)
    service.generate("new request", reference_audio, request_id="new")

    new_record = registry.get("new")
    assert new_record is not None
    assert any(
        request.request_id == "new"
        for request in service._accepted_requests.values()
    )
    wait_until(qapp, lambda: len(successes) == 1)

    assert failures == []
    assert successes[0].request_id == "new"
    assert registry.get("new").delete_confirmed
    assert service._accepted_requests == {}


def test_old_output_retry_cannot_touch_reused_request_id_reservation(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    registry = service.owned_wavs
    registry.max_files = 1
    blocked_ids = {"reused"}
    block_cleanup_boundaries(registry, monkeypatch, blocked_ids)

    service.generate("old pending", reference_audio, request_id="reused")
    old_record = registry.get("reused")
    assert old_record is not None
    old_key = old_record.reservation_key
    service.cancel_pending(["reused"])
    old_obligation = service._output_obligations[old_key]
    assert old_obligation.retry_token is not None

    blocked_ids.clear()
    service.retry_cleanup_handoffs()
    assert old_key not in service._output_obligations
    service.generate("new reservation", reference_audio, request_id="reused")
    new_record = registry.get("reused")
    assert new_record is not None
    new_key = new_record.reservation_key
    assert new_key != old_key

    nested = QEventLoop()
    QTimer.singleShot(175, nested.quit)
    nested.exec()

    current = registry.get("reused")
    assert current is not None and current.reservation_key == new_key
    assert not current.cleanup_requested
    assert not current.delete_confirmed


def test_writer_finish_obligation_outlives_request_and_blocks_shutdown(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory(generation_timeout_ms=50)
    registry = service.owned_wavs
    registry.max_files = 1
    blocked_ids: set[str] = set()
    block_cleanup_boundaries(registry, monkeypatch, blocked_ids)
    failures: list[TtsFailure] = []
    shutdowns: list[bool] = []

    def block_writer_ack_and_shutdown(event: TtsFailure) -> None:
        failures.append(event)
        blocked_ids.add("A")
        service.shutdown()

    service.generation_failed.connect(block_writer_ack_and_shutdown)
    service.shutdown_finished.connect(lambda: shutdowns.append(True))
    service.generate("__timeout__", reference_audio, request_id="A")

    wait_until(
        qapp,
        lambda: len(failures) == 1 and not service.is_running,
    )

    record = registry.get("A")
    assert record is not None
    assert record.cleanup_requested
    assert not record.writer_finished
    assert service._accepted_requests == {}
    obligation = next(iter(service._output_obligations.values()))
    assert obligation.request_id == "A"
    assert obligation.pending_facts == frozenset({OwnedWavFact.WRITER_FINISHED})
    assert shutdowns == []
    with pytest.raises(OwnedWavLimitExceeded):
        registry.reserve("blocked")

    blocked_ids.clear()
    service.retry_cleanup_handoffs()
    wait_until(qapp, lambda: shutdowns == [True])

    assert registry.get("A").writer_finished
    assert registry.get("A").delete_confirmed
    assert service._output_obligations == {}
    registry.reserve("replacement")


def test_old_generation_writer_retry_does_not_finish_new_generation(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory(generation_timeout_ms=50)
    registry = service.owned_wavs
    blocked_ids: set[str] = set()
    block_cleanup_boundaries(registry, monkeypatch, blocked_ids)
    failures: list[TtsFailure] = []
    successes: list[TtsGenerationResult] = []

    def queue_new_generation(event: TtsFailure) -> None:
        failures.append(event)
        blocked_ids.add("A")
        service._generation_timeout_ms = TEST_OPERATION_TIMEOUT_MS
        service.generate("__slow__", reference_audio, request_id="B")

    def discard_success(result: TtsGenerationResult) -> None:
        successes.append(result)
        assert service.discard_generated_output(
            result.request_id,
            reservation_key=result.reservation_key,
        )

    service.generation_failed.connect(queue_new_generation)
    service.generation_succeeded.connect(discard_success)
    service.generate("__timeout__", reference_audio, request_id="A")

    wait_until(
        qapp,
        lambda: (
            registry.get("B") is not None
            and registry.get("B").writer_started
        ),
    )
    old_obligation = next(
        obligation
        for obligation in service._output_obligations.values()
        if obligation.request_id == "A"
    )
    assert old_obligation.pending_facts == frozenset(
        {OwnedWavFact.WRITER_FINISHED}
    )
    assert not registry.get("B").writer_finished

    blocked_ids.clear()
    service.retry_cleanup_handoffs()

    assert registry.get("A").delete_confirmed
    assert not registry.get("B").writer_finished
    wait_until(qapp, lambda: [result.request_id for result in successes] == ["B"])
    assert service.worker_generation == 2


def test_stale_discard_cannot_touch_reused_request_id_reservation(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    results: list[TtsGenerationResult] = []
    service.generation_succeeded.connect(results.append)

    service.generate("old output", reference_audio, request_id="reused")
    wait_until(qapp, lambda: len(results) == 1)
    old_result = results[0]
    assert service.discard_generated_output(
        old_result.request_id,
        reservation_key=old_result.reservation_key,
    )
    assert not old_result.output_path.exists()
    assert service.owned_wavs.get("reused").delete_confirmed

    service.generate("new output", reference_audio, request_id="reused")
    wait_until(qapp, lambda: len(results) == 2)
    new_result = results[1]
    assert new_result.reservation_key != old_result.reservation_key
    new_obligation = service._output_obligations[new_result.reservation_key]
    observed_before = set(new_obligation.observed_facts)
    accepted_before = set(new_obligation.accepted_facts)

    assert not service.discard_generated_output(
        old_result.request_id,
        reservation_key=old_result.reservation_key,
    )

    current = service.owned_wavs.get("reused")
    assert current is not None
    assert current.reservation_key == new_result.reservation_key
    assert not current.cleanup_requested
    assert not current.delete_confirmed
    assert new_result.output_path.exists()
    assert service._output_obligations[new_result.reservation_key] is new_obligation
    assert new_obligation.observed_facts == observed_before
    assert new_obligation.accepted_facts == accepted_before
    assert service.discard_generated_output(
        new_result.request_id,
        reservation_key=new_result.reservation_key,
    )


def test_discard_requires_matching_request_and_reservation_identity(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    results: list[TtsGenerationResult] = []
    service.generation_succeeded.connect(results.append)
    service.generate("exact output", reference_audio, request_id="exact")
    wait_until(qapp, lambda: len(results) == 1)
    result = results[0]
    obligation = service._output_obligations[result.reservation_key]

    assert not service.discard_generated_output(
        result.request_id,
        reservation_key="wrong-reservation-key",
    )
    assert not service.discard_generated_output(
        "wrong-request-id",
        reservation_key=result.reservation_key,
    )
    assert service._output_obligations[result.reservation_key] is obligation
    assert result.output_path.exists()
    assert service.discard_generated_output(
        result.request_id,
        reservation_key=result.reservation_key,
    )
    assert not result.output_path.exists()


def test_discard_obligation_outlives_success_request_until_boundary_recovers(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    registry = service.owned_wavs
    registry.max_files = 1
    blocked_ids: set[str] = set()
    block_cleanup_boundaries(registry, monkeypatch, blocked_ids)
    results: list[TtsGenerationResult] = []
    discard_results: list[bool] = []
    shutdowns: list[bool] = []

    def discard_across_boundary_failure(result: TtsGenerationResult) -> None:
        results.append(result)
        blocked_ids.add(result.request_id)
        discard_results.append(
            service.discard_generated_output(
                result.request_id,
                reservation_key=result.reservation_key,
            )
        )

    service.generation_succeeded.connect(discard_across_boundary_failure)
    service.shutdown_finished.connect(lambda: shutdowns.append(True))
    service.generate("discard after success", reference_audio, request_id="A")
    wait_until(qapp, lambda: len(results) == 1)

    assert discard_results == [False]
    assert service._accepted_requests == {}
    obligation = next(iter(service._output_obligations.values()))
    assert obligation.pending_facts == frozenset(
        {OwnedWavFact.CLEANUP_REQUESTED}
    )
    assert not registry.get("A").cleanup_requested

    service.shutdown()
    wait_until(qapp, lambda: not service.is_running)
    assert shutdowns == []

    blocked_ids.clear()
    service.retry_cleanup_handoffs()
    wait_until(qapp, lambda: shutdowns == [True])

    assert registry.get("A").delete_confirmed
    assert service._output_obligations == {}
    registry.reserve("replacement")


def test_a17_s3_s4_exact_output_receipt_survives_tts_reclamation(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    registry = service.owned_wavs
    blocked: set[str] = set()
    block_cleanup_boundaries(registry, monkeypatch, blocked)
    results: list[TtsGenerationResult] = []
    receipts = []
    initial: list[bool] = []

    def on_success(result: TtsGenerationResult) -> None:
        results.append(result)
        receipt = service.output_cleanup_receipt(result.accepted_request)
        assert receipt is not None
        receipts.append(receipt)
        if result.request_id == "A":
            blocked.add("A")
            initial.append(
                service.discard_generated_output(
                    result.request_id, reservation_key=result.reservation_key
                )
            )

    service.generation_succeeded.connect(on_success)
    service.generate("first output", reference_audio, request_id="A")
    wait_until(qapp, lambda: len(results) == 1)
    first = results[0]
    receipt_a = receipts[0]
    assert initial == [False]
    assert receipt_a.state is TtsOutputCleanupState.UNRESOLVED
    assert service.output_cleanup_receipt(first.accepted_request) is receipt_a

    blocked.clear()
    service.retry_cleanup_handoffs()
    assert receipt_a.state is TtsOutputCleanupState.COMPLETED
    assert service.output_cleanup_receipt(first.accepted_request) is None
    assert first.reservation_key not in service._output_obligations

    service.generate("second output", reference_audio, request_id="B")
    wait_until(qapp, lambda: len(results) == 2)
    second = results[1]
    receipt_b = receipts[1]
    assert receipt_b.state is TtsOutputCleanupState.UNRESOLVED
    queue = RecordingPlaybackQueue()
    speech = AssistantSpeechPipeline(service, queue)  # type: ignore[arg-type]
    discard_calls: list[str] = []
    original_discard = service.discard_generated_output

    def counted_discard(request_id: str, *, reservation_key: str) -> bool:
        discard_calls.append(request_id)
        return original_discard(request_id, reservation_key=reservation_key)

    monkeypatch.setattr(service, "discard_generated_output", counted_discard)
    assert speech._discard_exact_output(
        first.request_id, first.reservation_key, first.accepted_request, receipt_a
    )
    assert not speech._discard_exact_output(
        second.request_id, second.reservation_key, second.accepted_request, receipt_a
    )
    assert discard_calls == []
    assert receipt_b.state is TtsOutputCleanupState.UNRESOLVED
    assert speech._discard_exact_output(
        second.request_id, second.reservation_key, second.accepted_request, receipt_b
    )
    assert discard_calls == ["B"]


def test_a17_s5_output_receipts_are_consumer_owned_and_service_bounded(
    service_factory,
) -> None:
    service = service_factory()
    registry = service.owned_wavs
    for index in range(1000):
        request_id = f"receipt-{index}"
        registry.reserve(request_id)
        record = registry.get(request_id)
        assert record is not None
        obligation = service._compatibility_output_obligation(record)
        identity = TtsAcceptedRequestIdentity(request_id, record.reservation_key)
        receipt = service.output_cleanup_receipt(identity)
        assert receipt is obligation.cleanup_receipt
        assert service.discard_generated_output(
            request_id, reservation_key=record.reservation_key
        )
        assert receipt.state is TtsOutputCleanupState.COMPLETED
        assert service.output_cleanup_receipt(identity) is None
        assert not service._output_obligations


def test_shutdown_close_refuses_registry_owned_pending_persistence(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    registry = service.owned_wavs
    original_persist = registry._persist
    storage_available = False
    close_results: list[bool] = []

    def fail_cleanup_persist() -> None:
        record = registry.get("A")
        if (
            record is not None
            and record.cleanup_requested
            and not storage_available
        ):
            raise OSError("manifest unavailable")
        original_persist()

    monkeypatch.setattr(registry, "_persist", fail_cleanup_persist)
    service.shutdown_finished.connect(lambda: close_results.append(registry.close()))
    service.generate("pending A", reference_audio, request_id="A")
    service.cancel_pending(["A"])
    service.shutdown()
    wait_until(qapp, lambda: close_results == [False])

    record = registry.get("A")
    assert record is not None
    assert record.cleanup_requested
    assert record.manifest_dirty
    assert not registry.is_closed
    assert service._output_obligations == {}

    storage_available = True
    assert registry.retry_cleanup() == ("A",)
    assert registry.close()
    assert registry.is_closed


def test_fixed_seed_tts_sequences_emit_one_terminal_per_request(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    rng = random.Random(20_260_910)
    service = service_factory()
    stderr: list[str] = []
    terminal_events: list[tuple[str, str]] = []
    terminal_records: dict[str, tuple[int | None, str, str, str, bool]] = {}
    nested_states: list[tuple[int, str | None, bool]] = []
    request_ids = [f"sequence-{index}" for index in range(24)]
    generated_text = {
        request_id: (
            "__error__" if rng.randrange(4) == 0 else f"text {request_id}"
        )
        for request_id in request_ids[1:]
    }
    cancelled_ids = rng.sample(request_ids[1:], 8)
    cancelled_set = set(cancelled_ids)
    expected_outcomes = {request_ids[0]: "failed:protocol_error"}
    expected_dispatches = {request_ids[0]: 1}
    for request_id, text in generated_text.items():
        if request_id in cancelled_set:
            expected_outcomes[request_id] = "cancelled:pending_cancelled"
            expected_dispatches[request_id] = 0
        elif text == "__error__":
            expected_outcomes[request_id] = "failed:generation_failed"
            expected_dispatches[request_id] = 1
        else:
            expected_outcomes[request_id] = "succeeded"
            expected_dispatches[request_id] = 1
    service.stderr_received.connect(stderr.append)

    def record_terminal(request_id: str, outcome: str) -> None:
        request = tracked_request(service, request_id)
        terminal_events.append((request_id, outcome))
        terminal_records[request_id] = (
            request.dispatched_generation,
            request.lifecycle.value,
            request.terminal_kind or "",
            request.notification_state.value,
            request.cleanup_handed_off,
        )

    def accept_success(result: TtsGenerationResult) -> None:
        record_terminal(result.request_id, "succeeded")
        assert service.discard_generated_output(
            result.request_id,
            reservation_key=result.reservation_key,
        )

    def accept_failure(event: TtsFailure) -> None:
        record_terminal(event.request_id, f"failed:{event.code}")
        if event.request_id != request_ids[0]:
            return
        failed_process = service._process
        for request_id, text in generated_text.items():
            service.generate(text, reference_audio, request_id=request_id)
        outcome = service.cancel_pending(cancelled_ids)
        assert set(outcome.removed_pending_ids) == set(cancelled_ids)
        nested = QEventLoop()
        QTimer.singleShot(25, nested.quit)
        nested.exec()
        transition = service._generation_transition
        nested_states.append(
            (
                service.worker_generation,
                service._active.request_id if service._active is not None else None,
                transition is not None and transition.process is failed_process,
            )
        )

    service.generation_succeeded.connect(accept_success)
    service.generation_failed.connect(accept_failure)
    service.generation_cancelled.connect(
        lambda event: record_terminal(
            event.request_id,
            f"cancelled:{event.reason}",
        )
    )

    service.generate(
        "__malformed_then_exit__",
        reference_audio,
        request_id=request_ids[0],
    )

    wait_until(
        qapp,
        lambda: len(terminal_events) == len(request_ids),
        timeout=TEST_STRESS_WAIT_TIMEOUT_SECONDS,
    )
    counts = Counter(request_id for request_id, _outcome in terminal_events)
    assert set(counts) == set(request_ids)
    assert all(count == 1 for count in counts.values())
    assert dict(terminal_events) == expected_outcomes
    dispatch_counts = dispatched_request_counts(stderr)
    assert {
        request_id: dispatch_counts[request_id] for request_id in request_ids
    } == expected_dispatches
    expected_generations = {
        request_id: (
            None
            if expected_dispatches[request_id] == 0
            else 1 if request_id == request_ids[0] else 2
        )
        for request_id in request_ids
    }
    assert {
        request_id: record[0]
        for request_id, record in terminal_records.items()
    } == expected_generations
    assert all(
        lifecycle == "terminal"
        and notification == "emitting"
        and cleanup_handed_off
        for _generation, lifecycle, _terminal, notification, cleanup_handed_off
        in terminal_records.values()
    )
    assert {
        request_id: terminal
        for request_id, (_generation, _lifecycle, terminal, _notification, _cleanup)
        in terminal_records.items()
    } == {
        request_id: outcome.split(":", 1)[0]
        for request_id, outcome in expected_outcomes.items()
    }
    assert service._accepted_requests == {}
    assert nested_states == [(1, None, True)]
    assert service.worker_generation == 2
    wait_until(
        qapp,
        lambda: all(
            service.owned_wavs.get(request_id).delete_confirmed
            for request_id in request_ids
        ),
    )


def dispatched_payloads(stderr_chunks: list[str]) -> list[dict[str, object]]:
    payloads: list[dict[str, object]] = []
    for line in "".join(stderr_chunks).splitlines():
        if line.startswith("REQUEST:"):
            payload = json.loads(line.removeprefix("REQUEST:"))
            if isinstance(payload, dict):
                payloads.append(payload)
    return payloads


def test_v3_preload_captures_capabilities_and_prepare_has_no_wav_ownership(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    preload_results: list[TtsPreloadResult] = []
    prepare_results: list[TtsPrepareResult] = []
    service.stderr_received.connect(stderr.append)
    service.preload_succeeded.connect(preload_results.append)
    service.prepare_succeeded.connect(prepare_results.append)

    service.preload(request_id="v3-capability")
    wait_until(qapp, lambda: len(preload_results) == 1)

    preload = preload_results[0]
    assert preload.protocol_version == 3
    assert preload.capabilities == frozenset(
        {"no_ref", "prepared_voice_handles"}
    )
    assert preload.runtime_generation == "1" * 32
    assert preload.worker_generation == service.worker_generation == 1
    assert service.protocol_version == 3
    assert service.capability_negotiation_complete
    assert service.supports_prepared_voice_handles
    assert not service.has_owned_wav_registry

    service.prepare_voice(reference_audio, request_id="prepare-first")
    wait_until(qapp, lambda: len(prepare_results) == 1)

    first = prepare_results[0]
    assert first.binding == service.prepared_voice_binding
    assert first.binding is not None
    assert first.binding.worker_generation == service.worker_generation
    assert first.binding.runtime_generation == service.runtime_generation
    assert not first.cache_hit
    assert not service.has_owned_wav_registry
    prepare_payload = next(
        item
        for item in dispatched_payloads(stderr)
        if item.get("id") == "prepare-first"
    )
    assert prepare_payload["type"] == "prepare_voice"
    assert prepare_payload["runtime_generation"] == service.runtime_generation
    assert prepare_payload["reference"] == first.binding.reference.protocol_payload()
    assert "output_path" not in prepare_payload

    service.prepare_voice(reference_audio, request_id="prepare-cache-hit")
    wait_until(qapp, lambda: len(prepare_results) == 2)
    assert prepare_results[1].cache_hit
    assert prepare_results[1].binding == service.prepared_voice_binding
    assert not service.has_owned_wav_registry


def test_legacy_preload_keeps_reference_audio_generation_payload(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    preload_results: list[TtsPreloadResult] = []
    generation_results: list[TtsGenerationResult] = []
    service.stderr_received.connect(stderr.append)
    service.preload_succeeded.connect(preload_results.append)
    service.generation_succeeded.connect(generation_results.append)

    service.preload(request_id="legacy-preload")
    wait_until(qapp, lambda: len(preload_results) == 1)
    assert preload_results == [
        TtsPreloadResult(request_id="legacy-preload", already_loaded=False)
    ]
    assert service.capabilities == frozenset()
    assert not service.supports_prepared_voice_handles

    service.generate("legacy", reference_audio, request_id="legacy-generate")
    wait_until(qapp, lambda: len(generation_results) == 1)
    payload = next(
        item for item in dispatched_payloads(stderr) if item.get("id") == "legacy-generate"
    )
    assert payload["reference_audio"] == str(reference_audio.resolve())
    assert "reference" not in payload
    assert "prepared_voice_id" not in payload
    assert service.prepared_voice_binding is None


def test_prepare_failure_is_once_worker_local_and_allocates_no_wav(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
) -> None:
    service = service_factory()
    failures: list[TtsPrepareFailure] = []
    results: list[TtsPrepareResult] = []
    service.prepare_failed.connect(failures.append)
    service.prepare_succeeded.connect(results.append)
    service.preload(request_id="v3-prepare-failure")
    wait_until(qapp, lambda: service.preload_state is TtsPreloadState.READY)

    failing_reference = tmp_path / "__prepare_error__.wav"
    failing_reference.write_bytes(b"prepare failure")
    service.prepare_voice(failing_reference, request_id="prepare-error")
    wait_until(qapp, lambda: len(failures) == 1)
    assert failures == [
        TtsPrepareFailure("prepare-error", "prepare_failed", "fake prepare failure")
    ]
    assert not service.has_owned_wav_registry

    good_reference = tmp_path / "prepare-retry.wav"
    good_reference.write_bytes(b"prepare retry")
    service.prepare_voice(good_reference, request_id="prepare-retry")
    wait_until(qapp, lambda: len(results) == 1)
    assert results[0].binding is not None
    assert len(failures) == 1
    assert service.worker_generation == 1
    assert not service.has_owned_wav_registry


def test_valid_binding_generates_once_with_handle_runtime_and_same_request_fallback(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    prepare_results: list[TtsPrepareResult] = []
    generation_results: list[TtsGenerationResult] = []
    service.stderr_received.connect(stderr.append)
    service.prepare_succeeded.connect(prepare_results.append)
    service.generation_succeeded.connect(generation_results.append)
    service.preload(request_id="v3-handle-generate")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    service.prepare_voice(reference_audio, request_id="prepare-handle")
    wait_until(qapp, lambda: len(prepare_results) == 1)
    binding = prepare_results[0].binding
    assert binding is not None

    reference_audio.unlink()
    service.generate("resident handle", reference_audio, request_id="handle-generate")
    wait_until(qapp, lambda: len(generation_results) == 1)

    request_payloads = [
        item
        for item in dispatched_payloads(stderr)
        if item.get("id") == "handle-generate"
    ]
    assert len(request_payloads) == 1
    payload = request_payloads[0]
    assert payload["prepared_voice_id"] == binding.prepared_voice_id
    assert payload["runtime_generation"] == binding.runtime_generation
    assert payload["reference_revision"] == binding.reference_revision
    assert payload["reference"] == binding.reference.protocol_payload()
    assert "reference_audio" not in payload
    assert generation_results[0].prepared_voice_id == binding.prepared_voice_id
    assert service.prepared_voice_binding == binding


def test_reference_first_and_stale_fallback_generation_adopt_returned_handles_once(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    results: list[TtsGenerationResult] = []
    service.stderr_received.connect(stderr.append)
    service.generation_succeeded.connect(results.append)
    service.preload(request_id="v3-reference-first")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)

    service.generate("reference first", reference_audio, request_id="reference-first")
    wait_until(qapp, lambda: len(results) == 1)
    first_binding = service.prepared_voice_binding
    assert first_binding is not None
    first_payload = next(
        item
        for item in dispatched_payloads(stderr)
        if item.get("id") == "reference-first"
    )
    assert "reference" in first_payload
    assert "prepared_voice_id" not in first_payload
    assert results[0].prepared_voice_id == first_binding.prepared_voice_id

    service._prepared_voice_binding = PreparedVoiceBinding(
        worker_generation=first_binding.worker_generation,
        runtime_generation=first_binding.runtime_generation,
        prepared_voice_id="f" * 32,
        reference_revision=first_binding.reference_revision,
        reference=first_binding.reference,
    )
    service.generate("fallback", reference_audio, request_id="stale-fallback")
    wait_until(qapp, lambda: len(results) == 2)
    replacement = service.prepared_voice_binding
    assert replacement is not None
    assert replacement.prepared_voice_id == first_binding.prepared_voice_id
    assert replacement.prepared_voice_id != "f" * 32
    fallback_payloads = [
        item
        for item in dispatched_payloads(stderr)
        if item.get("id") == "stale-fallback"
    ]
    assert len(fallback_payloads) == 1
    assert fallback_payloads[0]["prepared_voice_id"] == "f" * 32
    assert fallback_payloads[0]["reference_revision"] == first_binding.reference_revision


@pytest.mark.parametrize(
    ("text", "expected_code", "binding_retained"),
    [
        ("__stale_handle__", "stale_handle", False),
        ("__error__", "generation_failed", True),
        ("__output_save_failed__", "output_save_failed", True),
    ],
)
def test_generation_errors_never_retry_an_accepted_interaction(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    text: str,
    expected_code: str,
    binding_retained: bool,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    failures: list[TtsFailure] = []
    prepare_results: list[TtsPrepareResult] = []
    service.stderr_received.connect(stderr.append)
    service.generation_failed.connect(failures.append)
    service.prepare_succeeded.connect(prepare_results.append)
    service.preload(request_id=f"v3-no-retry-{expected_code}")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    service.prepare_voice(reference_audio, request_id=f"prepare-{expected_code}")
    wait_until(qapp, lambda: len(prepare_results) == 1)
    binding = service.prepared_voice_binding
    assert binding is not None
    service.generate(text, reference_audio, request_id="one-interaction")
    wait_until(qapp, lambda: len(failures) == 1)

    assert failures[0].code == expected_code
    assert dispatched_request_counts(stderr)["one-interaction"] == 1
    assert len(failures) == 1
    if binding_retained:
        assert service.prepared_voice_binding == binding
        assert service.capability_negotiation_complete
    else:
        assert service.prepared_voice_binding is None


def test_reference_and_preprocessing_changes_reject_delayed_binding_install(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
) -> None:
    service = service_factory()
    first_reference = tmp_path / "first.wav"
    second_reference = tmp_path / "second.wav"
    first_reference.write_bytes(b"first")
    second_reference.write_bytes(b"second")
    service.preload(request_id="v3-reference-change")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    worker = service._current_worker
    assert worker is not None

    first = VoiceReferenceSnapshot.create(first_reference)
    service._activate_reference(first)
    first_epoch = service._reference_epoch
    installed = service._install_prepared_voice_binding(
        worker=worker,
        reference=first,
        reference_epoch=first_epoch,
        prepared_voice_id="a" * 32,
        runtime_generation=service.runtime_generation or "",
        reference_revision="b" * 64,
        source="test",
    )
    assert installed is not None

    changed_preprocessing = VoiceReferenceSnapshot.create(
        first_reference,
        {"ref_normalize_db": -12.0},
    )
    assert VoiceReferenceSnapshot.create(
        first_reference,
        {"ref_ensure_max": True},
    ) != VoiceReferenceSnapshot.create(
        first_reference,
        {"ref_ensure_max": 1},
    )
    service._activate_reference(changed_preprocessing)
    assert service.prepared_voice_binding is None
    assert (
        service._install_prepared_voice_binding(
            worker=worker,
            reference=first,
            reference_epoch=first_epoch,
            prepared_voice_id="c" * 32,
            runtime_generation=service.runtime_generation or "",
            reference_revision="d" * 64,
            source="delayed prepare",
        )
        is None
    )

    service._prepared_voice_binding = PreparedVoiceBinding(
        worker_generation=worker.generation,
        runtime_generation=service.runtime_generation or "",
        prepared_voice_id="e" * 32,
        reference_revision="f" * 64,
        reference=changed_preprocessing,
    )
    service._activate_reference(VoiceReferenceSnapshot.create(second_reference))
    assert service.prepared_voice_binding is None


def test_runtime_change_and_worker_retirement_invalidate_binding_and_ignore_old_response(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    results: list[TtsPrepareResult] = []
    failures: list[TtsFailure] = []
    generation_results: list[TtsGenerationResult] = []
    service.prepare_succeeded.connect(results.append)
    service.generation_failed.connect(failures.append)
    service.generation_succeeded.connect(generation_results.append)
    service.preload(request_id="v3-runtime-change")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    service.prepare_voice(reference_audio, request_id="prepare-runtime")
    wait_until(qapp, lambda: len(results) == 1)
    worker = service._current_worker
    assert worker is not None
    assert service.prepared_voice_binding is not None

    service._observe_runtime_generation(worker, "2" * 32)
    assert service.runtime_generation == "2" * 32
    assert service.prepared_voice_binding is None

    service._observe_runtime_generation(worker, "1" * 32)
    service.prepare_voice(reference_audio, request_id="prepare-before-crash")
    wait_until(qapp, lambda: len(results) == 2)
    assert service.prepared_voice_binding is not None
    old_worker = service._current_worker
    service.generate("__crash__", reference_audio, request_id="retire-worker")
    wait_until(qapp, lambda: len(failures) == 1)
    assert service.prepared_voice_binding is None
    assert old_worker is not None
    wait_until(qapp, lambda: service._generation_transition is None)
    service.generate("new worker", reference_audio, request_id="new-worker")
    wait_until(qapp, lambda: len(generation_results) == 1)
    assert service.worker_generation == 2
    assert not service._handle_response(
        {
            "id": "old-preload",
            "ok": True,
            "ready": True,
            "already_loaded": False,
            "protocol_version": 99,
            "capabilities": ["prepared_voice_handles"],
            "runtime_generation": "9" * 32,
        },
        old_worker,
    )
    assert service.protocol_version is None
    assert service.capabilities == frozenset()


def test_prepare_cancellation_and_shutdown_are_wav_free_and_cannot_adopt_late_result(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    cancellations: list[TtsPrepareCancellation] = []
    successes: list[TtsPrepareResult] = []
    service.prepare_cancelled.connect(cancellations.append)
    service.prepare_succeeded.connect(successes.append)
    service.preload(request_id="v3-prepare-cancel")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)

    service.prepare_voice(
        reference_audio,
        request_id="cancel-active-prepare",
    )
    service._run_dispatch()
    assert service.cancel_prepare("cancel-active-prepare")
    wait_until(qapp, lambda: service._active is None)
    assert cancellations == [
        TtsPrepareCancellation("cancel-active-prepare", "prepare_cancelled")
    ]
    assert successes == []
    assert service.prepared_voice_binding is None
    assert not service.has_owned_wav_registry

    service.prepare_voice(
        reference_audio,
        request_id="shutdown-unsent-prepare",
        speculative=True,
    )
    service.shutdown()
    wait_until(qapp, service.is_quiescent)
    assert cancellations[-1] == TtsPrepareCancellation(
        "shutdown-unsent-prepare",
        "service_shutting_down",
    )
    assert service.prepared_voice_binding is None
    assert not service.has_owned_wav_registry


def test_accepted_prepare_completion_during_shutdown_cannot_mutate_binding(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    results: list[TtsPrepareResult] = []
    service.prepare_succeeded.connect(results.append)
    service.preload(request_id="v3-prepare-close")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    service.prepare_voice(reference_audio, request_id="active-prepare-close")
    service._run_dispatch()
    assert service._active is not None

    service.shutdown()
    wait_until(qapp, lambda: len(results) == 1)
    assert results[0].binding is None
    assert service.prepared_voice_binding is None
    wait_until(qapp, service.is_quiescent)


def test_user_generation_precedes_unsent_speculative_prepare(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    service.preload(request_id="v3-priority")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    service.prepare_voice(
        reference_audio,
        request_id="speculative-prepare",
        speculative=True,
    )
    service.generate("user speech", reference_audio, request_id="priority-generate")

    assert [request.request_id for request in service._queue][:2] == [
        "priority-generate",
        "speculative-prepare",
    ]


def test_no_ref_is_non_contradictory_and_never_creates_binding(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    prepare_results: list[TtsPrepareResult] = []
    generation_results: list[TtsGenerationResult] = []
    failures: list[TtsFailure] = []
    service.stderr_received.connect(stderr.append)
    service.prepare_succeeded.connect(prepare_results.append)
    service.generation_succeeded.connect(generation_results.append)
    service.generation_failed.connect(failures.append)
    service.preload(request_id="v3-no-ref")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    service.prepare_voice(reference_audio, request_id="prepare-before-no-ref")
    wait_until(qapp, lambda: len(prepare_results) == 1)
    assert service.prepared_voice_binding is not None

    service.generate(
        "contradictory",
        reference_audio,
        request_id="contradictory-no-ref",
        no_ref=True,
    )
    assert [failure.code for failure in failures] == ["invalid_request"]
    assert dispatched_request_counts(stderr)["contradictory-no-ref"] == 0
    assert service.prepared_voice_binding is not None

    service.generate("unconditioned", request_id="no-ref-generate", no_ref=True)
    assert service.prepared_voice_binding is None
    wait_until(qapp, lambda: len(generation_results) == 1)
    payload = next(
        item
        for item in dispatched_payloads(stderr)
        if item.get("id") == "no-ref-generate"
    )
    assert payload["no_ref"] is True
    assert "reference" not in payload
    assert "reference_audio" not in payload
    assert "prepared_voice_id" not in payload
    assert generation_results[0].prepared_voice_id is None
    assert service.prepared_voice_binding is None


def test_restart_generation_before_negotiation_recovers_prepared_voice(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    preload_results: list[TtsPreloadResult] = []
    prepare_results: list[TtsPrepareResult] = []
    generation_results: list[TtsGenerationResult] = []
    failures: list[TtsFailure] = []
    service.stderr_received.connect(stderr.append)
    service.preload_succeeded.connect(preload_results.append)
    service.prepare_succeeded.connect(prepare_results.append)
    service.generation_succeeded.connect(generation_results.append)
    service.generation_failed.connect(failures.append)

    first_preload = service.preload(request_id="v3-initial-negotiation")
    duplicate_preload = service.preload(request_id="v3-duplicate-negotiation")
    assert duplicate_preload == first_preload
    wait_until(qapp, lambda: len(preload_results) == 1)
    assert service.capability_negotiation_complete
    assert dispatched_request_counts(stderr)["v3-initial-negotiation"] == 1
    assert dispatched_request_counts(stderr)["v3-duplicate-negotiation"] == 0

    service.prepare_voice(reference_audio, request_id="prepare-before-restart")
    wait_until(qapp, lambda: len(prepare_results) == 1)
    assert service.prepared_voice_binding is not None
    old_worker = service._current_worker
    assert old_worker is not None

    service.generate("__crash__", reference_audio, request_id="restart-worker")
    wait_until(qapp, lambda: len(failures) == 1)
    wait_until(qapp, lambda: service._generation_transition is None)
    assert service.prepared_voice_binding is None
    assert not old_worker.capability_negotiation_complete
    assert old_worker.protocol_version is None
    assert old_worker.capabilities == frozenset()
    assert old_worker.runtime_generation is None

    service.generate(
        "legacy before negotiation",
        reference_audio,
        request_id="legacy-before-negotiation",
    )
    wait_until(qapp, lambda: len(generation_results) == 1)
    worker = service._current_worker
    assert worker is not None and worker is not old_worker
    assert service.worker_generation == 2
    assert service.preload_state is TtsPreloadState.READY
    assert not service.capability_negotiation_complete
    assert service.protocol_version is None
    assert service.capabilities == frozenset()
    assert service.runtime_generation is None
    legacy_payload = next(
        item
        for item in dispatched_payloads(stderr)
        if item.get("id") == "legacy-before-negotiation"
    )
    assert legacy_payload["reference_audio"] == str(reference_audio.resolve())
    assert "prepared_voice_id" not in legacy_payload
    assert "runtime_generation" not in legacy_payload

    restart_preload = service.preload(request_id="v3-restart-negotiation")
    assert restart_preload == "v3-restart-negotiation"
    wait_until(qapp, lambda: len(preload_results) == 2)
    assert preload_results[-1].already_loaded
    assert preload_results[-1].worker_generation == 2
    assert service.capability_negotiation_complete
    assert service.supports_prepared_voice_handles
    assert dispatched_request_counts(stderr)[restart_preload] == 1

    redundant = service.preload(request_id="v3-redundant-negotiation")
    assert redundant == restart_preload
    qapp.processEvents()
    assert dispatched_request_counts(stderr)["v3-redundant-negotiation"] == 0

    service.prepare_voice(reference_audio, request_id="prepare-after-restart")
    wait_until(qapp, lambda: len(prepare_results) == 2)
    recovered_binding = service.prepared_voice_binding
    assert recovered_binding is not None
    assert recovered_binding.worker_generation == 2
    recovered_runtime = service.runtime_generation

    assert not service._handle_response(
        {
            "id": "old-runtime-error",
            "ok": False,
            "error": {
                "code": "runtime_unavailable",
                "message": "stale worker response",
                "reason": "runtime_generation_mismatch",
            },
        },
        old_worker,
    )
    assert service.prepared_voice_binding == recovered_binding
    assert service.runtime_generation == recovered_runtime
    assert service.capability_negotiation_complete


def test_pending_preload_negotiation_survives_public_ready_transition(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    preload_results: list[TtsPreloadResult] = []
    generation_results: list[TtsGenerationResult] = []
    failures: list[TtsFailure] = []
    duplicate_returns: list[str] = []
    service.stderr_received.connect(stderr.append)
    service.preload_succeeded.connect(preload_results.append)
    service.generation_succeeded.connect(generation_results.append)
    service.generation_failed.connect(failures.append)

    def request_duplicate_preload(_result: TtsGenerationResult) -> None:
        duplicate_returns.append(
            service.preload(request_id="v3-duplicate-pending-negotiation")
        )

    service.generation_succeeded.connect(request_duplicate_preload)
    service.generate(
        "readiness before negotiation",
        reference_audio,
        request_id="generation-before-negotiation",
    )
    pending_id = service.preload(request_id="v3-pending-negotiation")

    wait_until(qapp, lambda: len(preload_results) == 1)
    assert len(generation_results) == 1
    assert duplicate_returns == [pending_id]
    assert [result.request_id for result in preload_results] == [pending_id]
    counts = dispatched_request_counts(stderr)
    assert counts[pending_id] == 1
    assert counts["v3-duplicate-pending-negotiation"] == 0
    assert service.capability_negotiation_complete

    redundant = service.preload(request_id="v3-after-negotiation")
    assert redundant == pending_id
    qapp.processEvents()
    assert dispatched_request_counts(stderr)["v3-after-negotiation"] == 0

    service.generate(
        "__runtime_unavailable__",
        reference_audio,
        request_id="invalidate-negotiation",
    )
    wait_until(qapp, lambda: len(failures) == 1)
    assert not service.capability_negotiation_complete
    refreshed = service.preload(request_id="v3-renegotiate-after-invalidation")
    wait_until(qapp, lambda: len(preload_results) == 2)
    assert refreshed == "v3-renegotiate-after-invalidation"
    assert dispatched_request_counts(stderr)[refreshed] == 1
    assert service.capability_negotiation_complete


def test_old_pending_preload_does_not_block_new_worker_negotiation(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    generation_results: list[TtsGenerationResult] = []
    generation_failures: list[TtsFailure] = []
    preload_results: list[TtsPreloadResult] = []
    preload_failures: list[TtsPreloadFailure] = []
    service.stderr_received.connect(stderr.append)
    service.generation_succeeded.connect(generation_results.append)
    service.generation_failed.connect(generation_failures.append)
    service.preload_succeeded.connect(preload_results.append)
    service.preload_failed.connect(preload_failures.append)

    service.generate("start old worker", reference_audio, request_id="old-worker-ready")
    wait_until(qapp, lambda: len(generation_results) == 1)
    old_worker = service._current_worker
    assert old_worker is not None

    service.generate("__crash__", reference_audio, request_id="retire-old-worker")
    service._run_dispatch()
    assert service._active is not None
    old_pending = service.preload(request_id="v3-old-pending-negotiation")
    assert old_worker.capability_negotiation_request is not None
    assert old_worker.capability_negotiation_request.request_id == old_pending

    wait_until(qapp, lambda: len(generation_failures) == 1)
    wait_until(qapp, lambda: len(preload_failures) == 1)
    wait_until(qapp, lambda: service._generation_transition is None)
    assert old_worker.capability_negotiation_request is None
    assert dispatched_request_counts(stderr)[old_pending] == 0

    fresh = service.preload(request_id="v3-new-worker-negotiation")
    wait_until(qapp, lambda: len(preload_results) == 1)
    assert fresh == "v3-new-worker-negotiation"
    assert service.worker_generation == 2
    assert preload_results[0].worker_generation == 2
    assert dispatched_request_counts(stderr)[fresh] == 1
    assert service.capability_negotiation_complete


def test_runtime_unavailable_invalidates_binding_and_future_speech_uses_legacy(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    failures: list[TtsFailure] = []
    results: list[TtsGenerationResult] = []
    prepare_results: list[TtsPrepareResult] = []
    preload_results: list[TtsPreloadResult] = []
    service.stderr_received.connect(stderr.append)
    service.generation_failed.connect(failures.append)
    service.generation_succeeded.connect(results.append)
    service.prepare_succeeded.connect(prepare_results.append)
    service.preload_succeeded.connect(preload_results.append)

    service.preload(request_id="v3-runtime-unavailable")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    service.prepare_voice(reference_audio, request_id="prepare-old-runtime")
    wait_until(qapp, lambda: len(prepare_results) == 1)
    old_binding = service.prepared_voice_binding
    old_runtime = service.runtime_generation
    assert old_binding is not None and old_runtime is not None

    service.generate(
        "__runtime_unavailable__",
        reference_audio,
        request_id="runtime-mismatch-speech",
    )
    wait_until(qapp, lambda: len(failures) == 1)
    assert failures[0].code == "runtime_unavailable"
    assert dispatched_request_counts(stderr)["runtime-mismatch-speech"] == 1
    assert service.prepared_voice_binding is None
    assert service.runtime_generation is None
    assert service.capabilities == frozenset()
    assert not service.capability_negotiation_complete

    service.generate(
        "future independent speech",
        reference_audio,
        request_id="future-safe-speech",
    )
    wait_until(qapp, lambda: len(results) == 1)
    future_payload = next(
        item
        for item in dispatched_payloads(stderr)
        if item.get("id") == "future-safe-speech"
    )
    assert future_payload["reference_audio"] == str(reference_audio.resolve())
    assert future_payload.get("prepared_voice_id") != old_binding.prepared_voice_id
    assert future_payload.get("runtime_generation") != old_runtime
    assert dispatched_request_counts(stderr)["runtime-mismatch-speech"] == 1
    assert len(failures) == 1
    assert not service.capability_negotiation_complete

    service.preload(request_id="v3-runtime-refresh")
    wait_until(qapp, lambda: len(preload_results) == 2)
    assert preload_results[-1].already_loaded
    assert service.capability_negotiation_complete
    assert service.runtime_generation == old_runtime


def test_prepare_runtime_unavailable_invalidates_current_runtime_state(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    prepare_results: list[TtsPrepareResult] = []
    failures: list[TtsPrepareFailure] = []
    service.prepare_succeeded.connect(prepare_results.append)
    service.prepare_failed.connect(failures.append)
    service.preload(request_id="v3-prepare-runtime-unavailable")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    service.prepare_voice(reference_audio, request_id="prepare-valid-runtime")
    wait_until(qapp, lambda: len(prepare_results) == 1)
    assert service.prepared_voice_binding is not None

    service.prepare_voice(reference_audio, request_id="prepare-runtime-unavailable")
    wait_until(qapp, lambda: len(failures) == 1)
    assert failures == [
        TtsPrepareFailure(
            "prepare-runtime-unavailable",
            "runtime_unavailable",
            "fake runtime generation mismatch",
            "runtime",
            "runtime_generation_mismatch",
        )
    ]
    assert service.prepared_voice_binding is None
    assert service.runtime_generation is None
    assert not service.capability_negotiation_complete


def test_retired_prepare_runtime_unavailable_invalidates_without_second_terminal(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    cancellations: list[TtsPrepareCancellation] = []
    prepare_results: list[TtsPrepareResult] = []
    prepare_failures: list[TtsPrepareFailure] = []
    generation_results: list[TtsGenerationResult] = []
    preload_results: list[TtsPreloadResult] = []
    service.stderr_received.connect(stderr.append)
    service.prepare_cancelled.connect(cancellations.append)
    service.prepare_succeeded.connect(prepare_results.append)
    service.prepare_failed.connect(prepare_failures.append)
    service.generation_succeeded.connect(generation_results.append)
    service.preload_succeeded.connect(preload_results.append)

    service.preload(request_id="v3-retired-prepare-runtime")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    service.prepare_voice(reference_audio, request_id="prepare-initial-binding")
    wait_until(qapp, lambda: len(prepare_results) == 1)
    old_binding = service.prepared_voice_binding
    old_runtime = service.runtime_generation
    assert old_binding is not None and old_runtime is not None

    retired_id = "prepare-runtime-unavailable"
    service.prepare_voice(reference_audio, request_id=retired_id)
    service._run_dispatch()
    assert service._active is not None
    assert service.cancel_prepare(retired_id)
    assert cancellations == [
        TtsPrepareCancellation(retired_id, "prepare_cancelled")
    ]

    wait_until(qapp, lambda: service._active is None)
    assert cancellations == [
        TtsPrepareCancellation(retired_id, "prepare_cancelled")
    ]
    assert len(prepare_results) == 1
    assert prepare_failures == []
    assert service.prepared_voice_binding is None
    assert service.runtime_generation is None
    assert not service.capability_negotiation_complete
    assert dispatched_request_counts(stderr)[retired_id] == 1

    service.generate(
        "future speech after retired prepare",
        reference_audio,
        request_id="future-after-retired-prepare",
    )
    wait_until(qapp, lambda: len(generation_results) == 1)
    future_payload = next(
        item
        for item in dispatched_payloads(stderr)
        if item.get("id") == "future-after-retired-prepare"
    )
    assert future_payload["reference_audio"] == str(reference_audio.resolve())
    assert future_payload.get("prepared_voice_id") != old_binding.prepared_voice_id
    assert future_payload.get("runtime_generation") != old_runtime
    assert dispatched_request_counts(stderr)[retired_id] == 1

    refresh = service.preload(request_id="v3-after-retired-prepare")
    wait_until(qapp, lambda: len(preload_results) == 2)
    assert refresh == "v3-after-retired-prepare"
    assert service.capability_negotiation_complete


def test_retired_prepare_old_runtime_error_preserves_newer_binding(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    cancellations: list[TtsPrepareCancellation] = []
    prepare_results: list[TtsPrepareResult] = []
    service.prepare_cancelled.connect(cancellations.append)
    service.prepare_succeeded.connect(prepare_results.append)

    service.preload(request_id="v3-retired-old-runtime")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    service.prepare_voice(reference_audio, request_id="prepare-before-runtime-change")
    wait_until(qapp, lambda: len(prepare_results) == 1)
    worker = service._current_worker
    assert worker is not None

    retired_id = "prepare-runtime-unavailable"
    service.prepare_voice(reference_audio, request_id=retired_id)
    service._run_dispatch()
    retired_request = service._active
    assert retired_request is not None
    assert service.cancel_prepare(retired_id)

    new_runtime = "2" * 32
    service._observe_runtime_generation(worker, new_runtime)
    reference = VoiceReferenceSnapshot.create(reference_audio)
    new_binding = service._install_prepared_voice_binding(
        worker=worker,
        reference=reference,
        reference_epoch=service._reference_epoch,
        prepared_voice_id="2" * 32,
        runtime_generation=new_runtime,
        reference_revision="2" * 64,
        source="new runtime before retired error",
    )
    assert new_binding is not None

    service._apply_runtime_unavailable_health_signal(retired_request, worker)
    assert service.prepared_voice_binding == new_binding
    assert service.runtime_generation == new_runtime
    wait_until(qapp, lambda: service._active is None)
    assert cancellations == [
        TtsPrepareCancellation(retired_id, "prepare_cancelled")
    ]
    assert len(prepare_results) == 1
    assert service.prepared_voice_binding == new_binding
    assert service.runtime_generation == new_runtime
    assert service.capability_negotiation_complete


def test_runtime_unavailable_during_shutdown_terminalizes_once_without_resurrection(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    failures: list[TtsFailure] = []
    successes: list[TtsGenerationResult] = []
    prepare_results: list[TtsPrepareResult] = []
    service.generation_failed.connect(failures.append)
    service.generation_succeeded.connect(successes.append)
    service.prepare_succeeded.connect(prepare_results.append)
    service.preload(request_id="v3-runtime-unavailable-shutdown")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    service.prepare_voice(reference_audio, request_id="prepare-before-shutdown-error")
    wait_until(qapp, lambda: len(prepare_results) == 1)

    service.generate(
        "__runtime_unavailable__",
        reference_audio,
        request_id="runtime-unavailable-during-shutdown",
    )
    service._run_dispatch()
    assert service._active is not None
    service.shutdown()
    wait_until(qapp, service.is_quiescent)

    assert [failure.code for failure in failures] == ["runtime_unavailable"]
    assert successes == []
    assert service.prepared_voice_binding is None
    assert service.runtime_generation is None
    assert not service.capability_negotiation_complete


def test_superseded_prepare_and_generation_metadata_cannot_install_old_voice(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
) -> None:
    first_reference = tmp_path / "voice-a.wav"
    second_reference = tmp_path / "voice-b.wav"
    first_reference.write_bytes(b"voice a")
    second_reference.write_bytes(b"voice b")
    service = service_factory()
    prepare_results: list[TtsPrepareResult] = []
    generation_results: list[TtsGenerationResult] = []
    service.prepare_succeeded.connect(prepare_results.append)
    service.generation_succeeded.connect(generation_results.append)
    service.preload(request_id="v3-superseded-voice")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)

    service.prepare_voice(first_reference, request_id="prepare-voice-a")
    service.generate("voice b", second_reference, request_id="generate-voice-b")
    wait_until(qapp, lambda: len(prepare_results) == 1)
    wait_until(qapp, lambda: len(generation_results) == 1)

    assert prepare_results[0].binding is None
    assert generation_results[0].prepared_voice_id is not None
    binding = service.prepared_voice_binding
    assert binding is not None
    assert binding.reference == VoiceReferenceSnapshot.create(second_reference)
    assert binding.prepared_voice_id == generation_results[0].prepared_voice_id

    service.generate("voice a wav", first_reference, request_id="generate-voice-a")
    service.generate("voice b wav", second_reference, request_id="generate-voice-b-2")
    wait_until(qapp, lambda: len(generation_results) == 3)
    assert generation_results[1].prepared_voice_id is not None
    binding = service.prepared_voice_binding
    assert binding is not None
    assert binding.reference == VoiceReferenceSnapshot.create(second_reference)
    assert binding.prepared_voice_id == generation_results[2].prepared_voice_id
    assert binding.prepared_voice_id != generation_results[1].prepared_voice_id


def test_old_runtime_success_cannot_overwrite_new_runtime_binding(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    service.preload(request_id="v3-late-runtime-success")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    worker = service._current_worker
    assert worker is not None
    reference = VoiceReferenceSnapshot.create(reference_audio)
    service._activate_reference(reference)
    epoch = service._reference_epoch
    old_runtime = service.runtime_generation
    assert old_runtime is not None

    new_runtime = "2" * 32
    service._observe_runtime_generation(worker, new_runtime)
    new_binding = service._install_prepared_voice_binding(
        worker=worker,
        reference=reference,
        reference_epoch=epoch,
        prepared_voice_id="2" * 32,
        runtime_generation=new_runtime,
        reference_revision="2" * 64,
        source="new runtime",
    )
    assert new_binding is not None
    stale_binding = service._install_prepared_voice_binding(
        worker=worker,
        reference=reference,
        reference_epoch=epoch,
        prepared_voice_id="1" * 32,
        runtime_generation=old_runtime,
        reference_revision="1" * 64,
        source="late old runtime",
    )
    assert stale_binding is None
    assert service.prepared_voice_binding == new_binding
    assert service.runtime_generation == new_runtime


@pytest.mark.parametrize(
    "request_id",
    [
        "v3-bad-protocol-version",
        "v3-bad-capabilities-type",
        "v3-bad-capabilities-member",
        "v3-bad-runtime-generation",
    ],
)
def test_malformed_preload_b2_metadata_is_protocol_fatal(
    qapp: QApplication,
    service_factory,
    request_id: str,
) -> None:
    service = service_factory()
    failures: list[TtsPreloadFailure] = []
    service.preload_failed.connect(failures.append)
    service.preload(request_id=request_id)
    wait_until(qapp, lambda: len(failures) == 1)
    assert failures[0].code == "protocol_error"
    wait_until(qapp, lambda: service._generation_transition is None)
    assert not service.capability_negotiation_complete


@pytest.mark.parametrize(
    "request_id",
    [
        "prepare-bad-id",
        "prepare-bad-runtime",
        "prepare-bad-revision",
        "prepare-bad-cache-hit",
    ],
)
def test_malformed_prepare_b2_metadata_is_protocol_fatal(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    request_id: str,
) -> None:
    service = service_factory()
    failures: list[TtsPrepareFailure] = []
    service.prepare_failed.connect(failures.append)
    service.preload(request_id="v3-prepare-metadata")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    service.prepare_voice(reference_audio, request_id=request_id)
    wait_until(qapp, lambda: len(failures) == 1)
    assert failures[0].code == "protocol_error"
    wait_until(qapp, lambda: service._generation_transition is None)
    assert not service.capability_negotiation_complete


@pytest.mark.parametrize(
    "text",
    [
        "__bad_prepared_voice_id__",
        "__bad_runtime_generation__",
        "__bad_reference_revision__",
        "__bad_cached__",
        "__bad_cache_hit__",
    ],
)
def test_malformed_generation_b2_metadata_is_protocol_fatal(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    text: str,
) -> None:
    service = service_factory()
    failures: list[TtsFailure] = []
    service.generation_failed.connect(failures.append)
    service.preload(request_id="v3-generation-metadata")
    wait_until(qapp, lambda: service.supports_prepared_voice_handles)
    service.generate(text, reference_audio, request_id="bad-generation-metadata")
    wait_until(qapp, lambda: len(failures) == 1)
    assert failures[0].code == "protocol_error"
    wait_until(qapp, lambda: service._generation_transition is None)
    assert not service.capability_negotiation_complete


def make_real_character_manager(
    service: TtsService,
    tmp_path: Path,
) -> tuple[CharacterSessionManager, dict[str, CharacterProfile]]:
    profile_root = tmp_path / "manager-voices"
    asset_root = tmp_path / "manager-private"
    profile_root.mkdir()
    profiles: dict[str, CharacterProfile] = {}
    for character_id in ("a", "b"):
        reference = asset_root / character_id / "reference.wav"
        reference.parent.mkdir(parents=True)
        reference.write_bytes(character_id.encode())
        voice_profile_id = f"voice-{character_id}"
        (profile_root / f"{voice_profile_id}.json").write_text(
            json.dumps(
                {
                    "voice_profile_id": voice_profile_id,
                    "revision": 1,
                    "neutral": {
                        "reference_audio": f"{character_id}/reference.wav",
                        "preprocessing": {},
                        "backend_options": {},
                    },
                }
            ),
            encoding="utf-8",
        )
        profiles[character_id] = CharacterProfile(
            character_id=character_id,
            display_name=character_id,
            first_person="私",
            personality=[],
            speaking_style=[],
            relationship="partner",
            response_rules=[],
            voice_profile_id=voice_profile_id,
        )
    manager = CharacterSessionManager(
        service,
        voice_profile_loader=VoiceProfileLoader(
            profile_root,
            asset_root=asset_root,
        ),
    )
    return manager, profiles


def complete_unrelated_preload_receipts(
    service: TtsService,
    *,
    prefix: str,
    count: int,
) -> list[object]:
    """Fill diagnostic history with exact terminal receipts, without Qt timing."""

    receipts: list[object] = []
    for index in range(count):
        ownership = service._ensure_preload_physical_ownership(
            request_id=f"{prefix}-request-{index}",
            lifecycle_owner_id=f"{prefix}-session-{index}",
        )
        receipt = service._handoff_preload_completion_receipt(ownership)
        assert (
            service._mark_preload_ownership_without_physical_allocation(ownership)
            is receipt
        )
        receipts.append(receipt)
    return receipts


def test_a6_01_failure_reentry_history_eviction_keeps_exact_receipt(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    manager, profiles = make_real_character_manager(service, tmp_path)
    coordinator = CharacterActivationCoordinator()
    orchestrator = CharacterActivationOrchestrator(coordinator, manager)
    activation = orchestrator.activate(manager.resolve_activation(profiles["a"]))
    assert activation.attempt is not None
    session = manager.current_session
    assert session is not None
    assert orchestrator.cleanup_obligation_count == 1
    request_id = session.preload_attempt_id
    assert request_id is not None
    receipt = manager._preload_completion_receipts[session]
    request = service._character_session_preload_request(
        request_id=request_id,
        character_session_id=session.character_session_id,
    )
    assert request is not None
    assert request.completion_receipt is receipt
    callback_receipts: list[object] = []

    def evict_diagnostic_history(failure: TtsPreloadFailure) -> None:
        if failure.request_id != request_id:
            return
        assert receipt.terminal
        callback_receipts.extend(
            complete_unrelated_preload_receipts(
                service,
                prefix="a6-01-eviction",
                count=service.preload_receipt_history_limit + 1,
            )
        )
        assert (
            request_id,
            session.character_session_id,
        ) not in service._preload_receipt_history
        assert request.completion_receipt is receipt
        assert manager._preload_completion_receipts[session] is receipt

    service.preload_failed.connect(evict_diagnostic_history)
    service._queue = deque(item for item in service._queue if item is not request)
    service._emit_failure(
        request,
        "worker_start_failed",
        "allocation failed before physical ownership",
    )
    qapp.processEvents()

    assert len(callback_receipts) == service.preload_receipt_history_limit + 1
    assert receipt.terminal
    assert request.completion_receipt is receipt
    assert manager._preload_completion_receipts[session] is receipt
    assert session.state is CharacterSessionState.FAILED
    assert manager.runtime_retirement_complete(session)
    assert orchestrator.cleanup_obligation_count == 0
    assert orchestrator._cleanup_obligations == {}
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service.live_preload_provenance_count == 0
    assert service._preload_physical_ownership == {}
    assert service._output_obligations == {}
    assert service.preload_receipt_history_count <= service.preload_receipt_history_limit

    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service.live_preload_provenance_count == 0
    assert service._output_obligations == {}


@pytest.mark.parametrize(
    ("lifecycle_count", "reentry_count"),
    [(257, 1), (1_028, 4), (2_056, 8)],
)
def test_a6_02_repeated_history_eviction_has_no_linear_residual_growth(
    service_factory,
    monkeypatch: pytest.MonkeyPatch,
    lifecycle_count: int,
    reentry_count: int,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    canonical_receipts: list[object] = []

    for cycle in range(reentry_count):
        request_id = f"a6-02-primary-{cycle}"
        session_id = f"a6-02-primary-session-{cycle}"
        acceptance = service.preload_character_session(
            request_id=request_id,
            character_session_id=session_id,
        )
        assert acceptance.accepted
        assert acceptance.completion_receipt is not None
        receipt = acceptance.completion_receipt
        canonical_receipts.append(receipt)
        request = service._character_session_preload_request(
            request_id=request_id,
            character_session_id=session_id,
        )
        assert request is not None
        assert request.completion_receipt is receipt

        def evict_diagnostic_history(
            failure: TtsPreloadFailure,
            *,
            owned_request_id: str = request_id,
            owned_session_id: str = session_id,
            owned_cycle: int = cycle,
        ) -> None:
            if failure.request_id != owned_request_id:
                return
            assert receipt.terminal
            complete_unrelated_preload_receipts(
                service,
                prefix=f"a6-02-{owned_cycle}",
                count=service.preload_receipt_history_limit,
            )
            assert (
                owned_request_id,
                owned_session_id,
            ) not in service._preload_receipt_history

        service.preload_failed.connect(evict_diagnostic_history)
        service._queue = deque(item for item in service._queue if item is not request)
        service._emit_failure(
            request,
            "worker_start_failed",
            "allocation failed before physical ownership",
        )
        service.preload_failed.disconnect(evict_diagnostic_history)

        assert request.completion_receipt is receipt
        assert receipt.terminal
        assert service.live_request_count == 0
        assert service.queued_request_count == 0
        assert service.live_preload_provenance_count == 0
        assert service._preload_physical_ownership == {}
        assert service._output_obligations == {}
        assert (
            service.preload_receipt_history_count
            <= service.preload_receipt_history_limit
        )

    assert reentry_count * (service.preload_receipt_history_limit + 1) == (
        lifecycle_count
    )
    assert all(receipt.terminal for receipt in canonical_receipts)
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service.live_preload_provenance_count == 0
    assert service._preload_physical_ownership == {}
    assert service._output_obligations == {}
    assert service.preload_receipt_history_count == service.preload_receipt_history_limit


def test_a6_03_repeated_settlement_after_eviction_is_idempotent(
    service_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    acceptance = service.preload_character_session(
        request_id="a6-03-primary",
        character_session_id="a6-03-session",
    )
    assert acceptance.completion_receipt is not None
    receipt = acceptance.completion_receipt
    request = service._character_session_preload_request(
        request_id=acceptance.request_id,
        character_session_id="a6-03-session",
    )
    assert request is not None
    failures: list[TtsPreloadFailure] = []

    def evict_once(failure: TtsPreloadFailure) -> None:
        failures.append(failure)
        if len(failures) != 1:
            return
        complete_unrelated_preload_receipts(
            service,
            prefix="a6-03-eviction",
            count=service.preload_receipt_history_limit,
        )

    service.preload_failed.connect(evict_once)
    service._queue = deque(item for item in service._queue if item is not request)
    service._emit_failure(
        request,
        "worker_start_failed",
        "allocation failed before physical ownership",
    )
    terminal_state = receipt.physical_state
    assert (receipt.request_id, receipt.character_session_id) not in (
        service._preload_receipt_history
    )

    service._settle_request(request)
    service._emit_claimed_failure(request, failures[0])
    service._settle_request(request)

    assert len(failures) == 2
    assert request.completion_receipt is receipt
    assert receipt.physical_state is terminal_state
    assert receipt.terminal
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service.live_preload_provenance_count == 0
    assert service._preload_physical_ownership == {}
    assert service._terminal_batches == []


def test_a6_04_stale_evicted_settlement_cannot_bind_fresh_same_character(
    service_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    coordinator = CharacterActivationCoordinator()
    plan = CharacterActivationPlan("b", "B", "instructions", None, None)
    old_attempt = coordinator.reactivate(plan).attempt
    assert old_attempt is not None
    old_acceptance = service.preload_character_session(
        request_id="a6-04-old",
        character_session_id="a6-04-old-session",
        activation_context=ActivationOwnedTtsRequestContext.capture(
            old_attempt,
            operation_id="a6-04-old",
            character_session_id="a6-04-old-session",
        ),
    )
    assert old_acceptance.completion_receipt is not None
    old_receipt = old_acceptance.completion_receipt
    old_request = service._character_session_preload_request(
        request_id="a6-04-old",
        character_session_id="a6-04-old-session",
    )
    assert old_request is not None
    old_failures: list[TtsPreloadFailure] = []

    def evict_old(failure: TtsPreloadFailure) -> None:
        old_failures.append(failure)
        complete_unrelated_preload_receipts(
            service,
            prefix="a6-04-eviction",
            count=service.preload_receipt_history_limit,
        )

    service.preload_failed.connect(evict_old)
    service._queue = deque(item for item in service._queue if item is not old_request)
    service._emit_failure(
        old_request,
        "worker_start_failed",
        "old allocation failed",
    )
    service.preload_failed.disconnect(evict_old)
    assert ("a6-04-old", "a6-04-old-session") not in (
        service._preload_receipt_history
    )

    fresh_attempt = coordinator.reactivate(plan).attempt
    assert fresh_attempt is not None
    assert fresh_attempt.activation_id != old_attempt.activation_id
    fresh_acceptance = service.preload_character_session(
        request_id="a6-04-fresh",
        character_session_id="a6-04-fresh-session",
        activation_context=ActivationOwnedTtsRequestContext.capture(
            fresh_attempt,
            operation_id="a6-04-fresh",
            character_session_id="a6-04-fresh-session",
        ),
    )
    assert fresh_acceptance.completion_receipt is not None
    fresh_receipt = fresh_acceptance.completion_receipt
    fresh_request = service._character_session_preload_request(
        request_id="a6-04-fresh",
        character_session_id="a6-04-fresh-session",
    )
    assert fresh_request is not None
    fresh_ownership = service._preload_physical_ownership[
        ("a6-04-fresh", "a6-04-fresh-session")
    ]

    service._settle_request(old_request)
    service._emit_claimed_failure(old_request, old_failures[0])

    assert old_request.completion_receipt is old_receipt
    assert old_receipt.terminal
    assert fresh_request.completion_receipt is fresh_receipt
    assert not fresh_receipt.terminal
    assert service._preload_physical_ownership[
        ("a6-04-fresh", "a6-04-fresh-session")
    ] is fresh_ownership
    assert service.live_request_count == 1
    assert service.queued_request_count == 1
    assert service.live_preload_provenance_count == 1

    service._queue = deque(
        item for item in service._queue if item is not fresh_request
    )
    service._emit_failure(
        fresh_request,
        "worker_start_failed",
        "fresh allocation failed",
    )
    assert fresh_receipt.terminal
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service.live_preload_provenance_count == 0


def test_a6_05_allocated_receipt_stays_pending_until_physical_retirement(
    qapp: QApplication,
    service_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    acceptance = service.preload_character_session(
        request_id="a6-05-allocated",
        character_session_id="a6-05-session",
    )
    assert acceptance.completion_receipt is not None
    receipt = acceptance.completion_receipt
    request = service._character_session_preload_request(
        request_id="a6-05-allocated",
        character_session_id="a6-05-session",
    )
    assert request is not None
    ownership = service._preload_physical_ownership[
        ("a6-05-allocated", "a6-05-session")
    ]
    physical_generation = 605
    ownership.worker_generation = physical_generation
    ownership.physical_state = TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
    assert service._sync_preload_receipt(ownership) is receipt
    callback_states: list[TtsPreloadPhysicalState] = []

    def evict_during_failure(failure: TtsPreloadFailure) -> None:
        assert failure.request_id == request.request_id
        callback_states.append(receipt.physical_state)
        complete_unrelated_preload_receipts(
            service,
            prefix="a6-05-eviction",
            count=service.preload_receipt_history_limit + 1,
        )
        callback_states.append(receipt.physical_state)

    service.preload_failed.connect(evict_during_failure)
    service._queue = deque(item for item in service._queue if item is not request)
    service._emit_failure(
        request,
        "worker_failed",
        "allocated work still awaits physical retirement",
    )

    assert callback_states == [
        TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING,
        TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING,
    ]
    assert request.completion_receipt is receipt
    assert not receipt.terminal
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service.live_preload_provenance_count == 1
    assert service._preload_physical_ownership[
        ("a6-05-allocated", "a6-05-session")
    ] is ownership

    service._mark_preload_generation_physically_settled(physical_generation)

    assert request.completion_receipt is receipt
    assert receipt.terminal
    assert receipt.physical_state is TtsPreloadPhysicalState.PHYSICALLY_SETTLED
    assert service.live_preload_provenance_count == 0
    assert service._preload_physical_ownership == {}
    assert service.preload_receipt_history_count <= service.preload_receipt_history_limit

    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service.live_preload_provenance_count == 0
    assert service._output_obligations == {}


def test_a9_01_retired_worker_query_cannot_recreate_evicted_ownership(
    qapp: QApplication,
    service_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    results: list[TtsPreloadResult] = []
    retirements: list[TtsRuntimeRetired] = []
    service.preload_succeeded.connect(results.append)
    service.runtime_retired.connect(retirements.append)
    request_id = "a9-01-old-request"
    session_id = "a9-01-old-session"

    acceptance = service.preload_character_session(
        request_id=request_id,
        character_session_id=session_id,
    )
    request = service._character_session_preload_request(
        request_id=request_id,
        character_session_id=session_id,
    )
    assert request is not None
    assert acceptance.completion_receipt is not None
    receipt = acceptance.completion_receipt
    assert request.completion_receipt is receipt

    wait_for_signal_condition(service.preload_succeeded, lambda: len(results) == 1)
    assert service.retire_runtime(
        "character_switch",
        worker_generation=1,
        character_session_id=session_id,
    )
    wait_for_signal_condition(service.runtime_retired, lambda: len(retirements) == 1)

    worker = service._current_worker
    assert worker is not None
    assert worker.lifecycle is _WorkerLifecycle.RETIRED
    assert worker.preload_cleanup_request_id == request_id
    assert worker.preload_cleanup_owner_id == session_id
    assert receipt.terminal
    assert receipt.physical_state is TtsPreloadPhysicalState.PHYSICALLY_SETTLED
    assert service.live_preload_provenance_count == 0

    complete_unrelated_preload_receipts(
        service,
        prefix="a9-01-eviction",
        count=service.preload_receipt_history_limit + 1,
    )
    assert (request_id, session_id) not in service._preload_receipt_history

    ensure_calls = 0
    original_ensure = service._ensure_preload_physical_ownership

    def count_ensure(*args, **kwargs):
        nonlocal ensure_calls
        ensure_calls += 1
        return original_ensure(*args, **kwargs)

    monkeypatch.setattr(service, "_ensure_preload_physical_ownership", count_ensure)

    assert not service.character_session_preload_retirement_complete(
        request_id=request_id,
        character_session_id=session_id,
    )
    assert (
        service.character_session_preload_worker_generation(
            request_id=request_id,
            character_session_id=session_id,
        )
        is None
    )
    assert service._character_session_preload_physical_outcome(
        request_id=request_id,
        character_session_id=session_id,
    ) == (TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING, None, False)
    assert ensure_calls == 0
    assert service.live_preload_provenance_count == 0
    assert request.completion_receipt is receipt

    for _ in range(10):
        service._settle_request(request)

    assert request.completion_receipt is receipt
    assert receipt.terminal
    assert service.live_preload_provenance_count == 0
    assert service.live_request_count == 0
    assert service.queued_request_count == 0

    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)
    assert service.live_preload_provenance_count == 0
    assert service.live_request_count == 0
    assert service.queued_request_count == 0


def test_a9_02_all_old_status_queries_are_observational_after_eviction(
    service_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    request_id = "a9-02-old-request"
    session_id = "a9-02-old-session"
    acceptance = service.preload_character_session(
        request_id=request_id,
        character_session_id=session_id,
    )
    request = service._character_session_preload_request(
        request_id=request_id,
        character_session_id=session_id,
    )
    assert request is not None
    assert acceptance.completion_receipt is not None
    receipt = acceptance.completion_receipt
    service._queue = deque(item for item in service._queue if item is not request)
    service._emit_failure(request, "a9_terminal", "terminal before allocation")
    assert receipt.terminal
    assert service.live_preload_provenance_count == 0

    complete_unrelated_preload_receipts(
        service,
        prefix="a9-02-eviction",
        count=service.preload_receipt_history_limit + 1,
    )
    assert (request_id, session_id) not in service._preload_receipt_history

    mutation_counts = {
        "ensure": 0,
        "sync": 0,
        "mark": 0,
        "mark_owner": 0,
        "reclaim": 0,
    }

    def counted(name: str, callback: Callable):
        def wrapper(*args, **kwargs):
            mutation_counts[name] += 1
            return callback(*args, **kwargs)

        return wrapper

    monkeypatch.setattr(
        service,
        "_ensure_preload_physical_ownership",
        counted("ensure", service._ensure_preload_physical_ownership),
    )
    monkeypatch.setattr(
        service,
        "_sync_preload_receipt",
        counted("sync", service._sync_preload_receipt),
    )
    monkeypatch.setattr(
        service,
        "_mark_preload_without_physical_allocation",
        counted("mark", service._mark_preload_without_physical_allocation),
    )
    monkeypatch.setattr(
        service,
        "_mark_preload_ownership_without_physical_allocation",
        counted(
            "mark_owner",
            service._mark_preload_ownership_without_physical_allocation,
        ),
    )
    monkeypatch.setattr(
        service,
        "_maybe_reclaim_preload_physical_ownership",
        counted("reclaim", service._maybe_reclaim_preload_physical_ownership),
    )
    emitted: list[object] = []
    service.preload_succeeded.connect(emitted.append)
    service.preload_failed.connect(emitted.append)
    service.preload_cancelled.connect(emitted.append)
    service.preload_worker_materialized.connect(emitted.append)
    service.runtime_retired.connect(emitted.append)
    accepted_before = dict(service._accepted_requests)
    queue_before = tuple(service._queue)
    history_before = tuple(service._preload_receipt_history.items())

    for _ in range(2_000):
        assert not service.character_session_preload_retirement_complete(
            request_id=request_id,
            character_session_id=session_id,
        )
        assert (
            service.character_session_preload_worker_generation(
                request_id=request_id,
                character_session_id=session_id,
            )
            is None
        )
        assert service._character_session_preload_physical_outcome(
            request_id=request_id,
            character_session_id=session_id,
        ) == (TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING, None, False)

    assert mutation_counts == {
        "ensure": 0,
        "sync": 0,
        "mark": 0,
        "mark_owner": 0,
        "reclaim": 0,
    }
    assert emitted == []
    assert service._accepted_requests == accepted_before == {}
    assert tuple(service._queue) == queue_before == ()
    assert tuple(service._preload_receipt_history.items()) == history_before
    assert service.live_preload_provenance_count == 0
    assert request.completion_receipt is receipt


def test_a9_03_two_thousand_historical_lifecycles_leave_no_correctness_state(
    service_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    identities: list[tuple[str, str]] = []
    receipts = []

    for index in range(2_000):
        request_id = f"a9-03-request-{index}"
        session_id = f"a9-03-session-{index}"
        acceptance = service.preload_character_session(
            request_id=request_id,
            character_session_id=session_id,
        )
        assert acceptance.completion_receipt is not None
        receipts.append(acceptance.completion_receipt)
        identities.append((request_id, session_id))
        request = service._character_session_preload_request(
            request_id=request_id,
            character_session_id=session_id,
        )
        assert request is not None
        service._queue = deque(item for item in service._queue if item is not request)
        service._emit_failure(request, "a9_terminal", "terminal before allocation")

    assert all(receipt.terminal for receipt in receipts)
    assert service.live_preload_provenance_count == 0
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service._output_obligations == {}
    assert service._terminal_batches == []
    assert service.preload_receipt_history_count == service.preload_receipt_history_limit

    for request_id, session_id in identities:
        service.character_session_preload_retirement_complete(
            request_id=request_id,
            character_session_id=session_id,
        )
        service.character_session_preload_worker_generation(
            request_id=request_id,
            character_session_id=session_id,
        )
        service._character_session_preload_physical_outcome(
            request_id=request_id,
            character_session_id=session_id,
        )

    assert service.live_preload_provenance_count == 0
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service._output_obligations == {}
    assert service.preload_receipt_history_count == service.preload_receipt_history_limit


def test_a9_04_05_stale_settlement_and_query_cannot_touch_fresh_same_character(
    service_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    coordinator = CharacterActivationCoordinator()
    plan = CharacterActivationPlan("b", "B", "instructions", None, None)
    old_attempt = coordinator.reactivate(plan).attempt
    assert old_attempt is not None
    old_acceptance = service.preload_character_session(
        request_id="a9-04-old",
        character_session_id="a9-04-old-session",
        activation_context=ActivationOwnedTtsRequestContext.capture(
            old_attempt,
            operation_id="a9-04-old",
            character_session_id="a9-04-old-session",
        ),
    )
    assert old_acceptance.completion_receipt is not None
    old_receipt = old_acceptance.completion_receipt
    old_request = service._character_session_preload_request(
        request_id="a9-04-old",
        character_session_id="a9-04-old-session",
    )
    assert old_request is not None
    service._queue = deque(item for item in service._queue if item is not old_request)
    service._emit_failure(old_request, "a9_old_terminal", "old terminal")
    complete_unrelated_preload_receipts(
        service,
        prefix="a9-04-eviction",
        count=service.preload_receipt_history_limit,
    )
    assert ("a9-04-old", "a9-04-old-session") not in service._preload_receipt_history

    fresh_attempt = coordinator.reactivate(plan).attempt
    assert fresh_attempt is not None
    assert fresh_attempt.activation_id != old_attempt.activation_id
    fresh_acceptance = service.preload_character_session(
        request_id="a9-05-fresh",
        character_session_id="a9-05-fresh-session",
        activation_context=ActivationOwnedTtsRequestContext.capture(
            fresh_attempt,
            operation_id="a9-05-fresh",
            character_session_id="a9-05-fresh-session",
        ),
    )
    assert fresh_acceptance.completion_receipt is not None
    fresh_receipt = fresh_acceptance.completion_receipt
    fresh_request = service._character_session_preload_request(
        request_id="a9-05-fresh",
        character_session_id="a9-05-fresh-session",
    )
    assert fresh_request is not None
    fresh_ownership = service._preload_physical_ownership[
        ("a9-05-fresh", "a9-05-fresh-session")
    ]

    for _ in range(100):
        assert not service.character_session_preload_retirement_complete(
            request_id="a9-04-old",
            character_session_id="a9-04-old-session",
        )
        assert (
            service.character_session_preload_worker_generation(
                request_id="a9-04-old",
                character_session_id="a9-04-old-session",
            )
            is None
        )
        service._settle_request(old_request)
        service._emit_failure(old_request, "stale_failure", "stale callback")
        service._emit_preload_cancelled(
            old_request,
            TtsPreloadCancellation(
                request_id="a9-04-old",
                reason="stale_callback",
                worker_generation=None,
            ),
        )

    assert old_request.completion_receipt is old_receipt
    assert old_receipt.terminal
    assert fresh_request.completion_receipt is fresh_receipt
    assert not fresh_receipt.terminal
    assert service._preload_physical_ownership[
        ("a9-05-fresh", "a9-05-fresh-session")
    ] is fresh_ownership
    assert service.live_preload_provenance_count == 1
    assert service.live_request_count == 1
    assert service.queued_request_count == 1


def test_a9_06_retired_enum_does_not_terminalize_before_finalization(
    service_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    request_id = "a9-06-allocated"
    session_id = "a9-06-session"
    acceptance = service.preload_character_session(
        request_id=request_id,
        character_session_id=session_id,
    )
    assert acceptance.completion_receipt is not None
    receipt = acceptance.completion_receipt
    request = service._character_session_preload_request(
        request_id=request_id,
        character_session_id=session_id,
    )
    assert request is not None
    ownership = service._preload_physical_ownership[(request_id, session_id)]
    generation = 906
    ownership.worker_generation = generation
    ownership.physical_state = TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
    service._sync_preload_receipt(ownership)
    worker = _WorkerGenerationRecord(
        generation=generation,
        process=service._process,
        lifecycle=_WorkerLifecycle.RETIRED,
        preload_cleanup_request_id=request_id,
        preload_cleanup_owner_id=session_id,
    )
    service._worker_generation = generation
    service._current_worker = worker
    service._queue = deque(item for item in service._queue if item is not request)
    service._terminalize_frozen_cancellations(
        (request,),
        reason="allocated_before_finalization",
    )

    assert not receipt.terminal
    assert not service.character_session_preload_retirement_complete(
        request_id=request_id,
        character_session_id=session_id,
    )
    assert (
        service.character_session_preload_worker_generation(
            request_id=request_id,
            character_session_id=session_id,
        )
        == generation
    )
    assert service.live_preload_provenance_count == 1

    service._mark_preload_generation_physically_settled(generation)

    assert receipt.terminal
    assert receipt.physical_state is TtsPreloadPhysicalState.PHYSICALLY_SETTLED
    assert service.live_preload_provenance_count == 0
    assert service.character_session_preload_retirement_complete(
        request_id=request_id,
        character_session_id=session_id,
    )
    # This synthetic record has no process transition to publish the service's
    # separate authoritative worker-finalization fact.
    worker.authoritatively_finalized = True


def test_a9_08_unknown_historical_identity_is_pure_and_conservative(
    service_factory,
) -> None:
    service = service_factory()
    history_before = tuple(service._preload_receipt_history.items())

    for index in range(2_000):
        request_id = f"a9-08-unknown-{index}"
        session_id = f"a9-08-session-{index}"
        assert not service.character_session_preload_retirement_complete(
            request_id=request_id,
            character_session_id=session_id,
        )
        assert (
            service.character_session_preload_worker_generation(
                request_id=request_id,
                character_session_id=session_id,
            )
            is None
        )
        assert service._character_session_preload_physical_outcome(
            request_id=request_id,
            character_session_id=session_id,
        ) == (TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING, None, False)

    assert service.live_preload_provenance_count == 0
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert tuple(service._preload_receipt_history.items()) == history_before == ()


def test_a9_09_session_completion_is_independent_of_disabled_history(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    service._preload_receipt_history_limit = 0
    manager, profiles = make_real_character_manager(service, tmp_path)
    session = manager.start_session(profiles["a"])
    request_id = session.preload_attempt_id
    assert request_id is not None
    receipt = manager._preload_completion_receipts[session]

    assert manager.close_session(session) is CloseRequestResult.ACCEPTED
    wait_for_signal_condition(
        manager.session_event,
        lambda: (
            session.state is CharacterSessionState.CLOSED
            and manager.runtime_retirement_complete(session)
        ),
    )
    qapp.processEvents()

    assert receipt.terminal
    assert receipt.physical_state is TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED
    assert manager._preload_completion_receipts[session] is receipt
    assert manager.runtime_retirement_complete(session)
    assert service.preload_receipt_history_count == 0
    assert service.live_preload_provenance_count == 0
    assert not service.character_session_preload_retirement_complete(
        request_id=request_id,
        character_session_id=session.character_session_id,
    )
    assert service.live_preload_provenance_count == 0


@pytest.mark.parametrize(
    "handoff_source",
    ["close", "supersession", "same_character_reactivate"],
)
def test_a4_receipt_handoff_survives_terminal_provenance_reclamation(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    handoff_source: str,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    manager, profiles = make_real_character_manager(service, tmp_path)
    coordinator = CharacterActivationCoordinator()
    plan = manager.resolve_activation(profiles["a"])
    attempt = coordinator.reactivate(plan).attempt
    assert attempt is not None
    session = manager.reserve_session(plan)
    assert manager.bind_work_admission(
        session,
        attempt,
        coordinator.can_start_work,
    )
    assert manager.begin_session(session) is SessionBeginResult.STARTED
    request_id = session.preload_attempt_id
    assert request_id is not None
    receipt = manager._preload_completion_receipts[session]

    assert not receipt.terminal
    assert receipt.request_id == request_id
    assert receipt.character_session_id == session.character_session_id
    assert service.live_request_count == 1
    assert service.queued_request_count == 1
    assert service.live_preload_provenance_count == 1

    replacement: ActivationAttempt | None = None
    if handoff_source != "close":
        replacement = coordinator.reactivate(
            manager.resolve_activation(
                profiles[
                    "a"
                    if handoff_source == "same_character_reactivate"
                    else "b"
                ]
            )
        ).attempt
        assert replacement is not None
        assert replacement.activation_id != attempt.activation_id

    assert manager.close_session(session) is CloseRequestResult.ACCEPTED
    wait_for_signal_condition(
        manager.session_event,
        lambda: (
            session.state is CharacterSessionState.CLOSED
            and manager.runtime_retirement_complete(session)
        ),
    )
    qapp.processEvents()

    assert receipt.terminal
    assert (
        receipt.physical_state
        is TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED
    )
    assert manager._preload_completion_receipts[session] is receipt
    assert session.preload_attempt_id is None
    assert session.preload_attempt_phase is None
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service.live_preload_provenance_count == 0
    assert service._terminal_batches == []
    assert manager.close_session(session) is CloseRequestResult.ALREADY_TERMINAL
    if replacement is not None:
        assert replacement.admits_new_work


@pytest.mark.parametrize(
    ("terminal_source", "expected_state"),
    [
        ("allocation_failure", CharacterSessionState.FAILED),
        ("ordinary_cancellation", CharacterSessionState.FAILED),
        ("shutdown_cancellation", CharacterSessionState.FAILED),
    ],
)
def test_a4_handed_receipt_terminalizes_before_session_notification(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal_source: str,
    expected_state: CharacterSessionState,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    manager, profiles = make_real_character_manager(service, tmp_path)
    session = manager.start_session(profiles["a"])
    request_id = session.preload_attempt_id
    assert request_id is not None
    receipt = manager._preload_completion_receipts[session]
    request = service._character_session_preload_request(
        request_id=request_id,
        character_session_id=session.character_session_id,
    )
    assert request is not None
    assert not receipt.terminal
    callback_receipt_states: list[TtsPreloadPhysicalState] = []
    notifications: list[object] = []

    if terminal_source == "allocation_failure":
        service.preload_failed.connect(
            lambda event: (
                notifications.append(event),
                callback_receipt_states.append(receipt.physical_state),
            )
        )
        service._queue = deque(item for item in service._queue if item is not request)
        service._emit_failure(
            request,
            "worker_start_failed",
            "allocation failed before physical ownership",
        )
        notification_signal = service.preload_failed
    else:
        service.preload_cancelled.connect(
            lambda event: (
                notifications.append(event),
                callback_receipt_states.append(receipt.physical_state),
            )
        )
        notification_signal = service.preload_cancelled
        if terminal_source == "shutdown_cancellation":
            service.shutdown()
        else:
            service._queue = deque(
                item for item in service._queue if item is not request
            )
            service._terminalize_frozen_cancellations(
                (request,),
                reason="ordinary_cancellation",
            )

    qapp.processEvents()

    assert notifications
    assert callback_receipt_states == [
        TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED
    ]
    assert receipt.terminal
    assert manager._preload_completion_receipts[session] is receipt
    assert session.state is expected_state
    assert manager.runtime_retirement_complete(session)
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service.live_preload_provenance_count == 0

    # Duplicate delivery cannot reopen the exact terminal Session or receipt.
    notification_signal.emit(notifications[0])
    assert receipt.terminal
    assert session.state is expected_state
    assert manager.runtime_retirement_complete(session)
    assert service.live_request_count == 0
    assert service.live_preload_provenance_count == 0


def test_a4_deterministic_1000_mixed_receipt_lifecycles_stay_bounded(
    service_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    coordinator = CharacterActivationCoordinator()
    receipts = []
    delayed_generations: deque[tuple[int, object]] = deque()
    maximum = {
        "accepted": 0,
        "queue": 0,
        "provenance": 0,
        "receipt_history": 0,
    }
    history_eviction_reentries: list[int] = []

    def evict_during_terminal_notification(event: object) -> None:
        request_id = getattr(event, "request_id", "")
        if not request_id.startswith("a4-stress-"):
            return
        index = int(request_id.rsplit("-", 1)[1])
        if index % 50:
            return
        history_eviction_reentries.append(index)
        complete_unrelated_preload_receipts(
            service,
            prefix=f"a6-stress-eviction-{index}",
            count=service.preload_receipt_history_limit,
        )

    service.preload_failed.connect(evict_during_terminal_notification)
    service.preload_cancelled.connect(evict_during_terminal_notification)

    for index in range(1_000):
        source = index % 10
        character_id = "a" if index % 3 else "b"
        attempt = coordinator.reactivate(
            CharacterActivationPlan(
                character_id=character_id,
                display_name=character_id,
                instructions=f"instructions-{index}",
                voice_profile=None,
                character_lora=None,
            )
        ).attempt
        assert attempt is not None
        request_id = f"a4-stress-{index}"
        session_id = f"a4-session-{index}"
        acceptance = service.preload_character_session(
            request_id=request_id,
            character_session_id=session_id,
            activation_context=ActivationOwnedTtsRequestContext.capture(
                attempt,
                operation_id=request_id,
                character_session_id=session_id,
            ),
        )
        assert acceptance.accepted
        assert acceptance.completion_receipt is not None
        receipt = acceptance.completion_receipt
        receipts.append(receipt)
        request = service._character_session_preload_request(
            request_id=request_id,
            character_session_id=session_id,
        )
        assert request is not None

        maximum["accepted"] = max(maximum["accepted"], service.live_request_count)
        maximum["queue"] = max(maximum["queue"], service.queued_request_count)
        maximum["provenance"] = max(
            maximum["provenance"],
            service.live_preload_provenance_count,
        )

        if source in {0, 5}:
            service._queue = deque(item for item in service._queue if item is not request)
            service._emit_failure(
                request,
                "initialization_failed" if source == 0 else "provider_failed",
                "deterministic pre-allocation failure",
            )
        elif source in {1, 6}:
            service._queue = deque(item for item in service._queue if item is not request)
            service._terminalize_frozen_cancellations(
                (request,),
                reason="shutdown" if source == 1 else "ordinary_cancellation",
            )
        elif source in {2, 7}:
            replacement = coordinator.reactivate(
                CharacterActivationPlan(
                    character_id=character_id,
                    display_name="same replacement",
                    instructions="same replacement",
                    voice_profile=None,
                    character_lora=None,
                )
            ).attempt
            assert replacement is not None
            assert replacement.activation_id != attempt.activation_id
            service._cancel_revoked_requests()
        elif source in {3, 8}:
            replacement = coordinator.reactivate(
                CharacterActivationPlan(
                    character_id="b" if character_id == "a" else "a",
                    display_name="superseding replacement",
                    instructions="superseding replacement",
                    voice_profile=None,
                    character_lora=None,
                )
            ).attempt
            assert replacement is not None
            service._cancel_revoked_requests()
        else:
            ownership = service._preload_physical_ownership[
                (request_id, session_id)
            ]
            generation = index + 1
            ownership.worker_generation = generation
            ownership.physical_state = TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
            service._sync_preload_receipt(ownership)
            service._queue = deque(item for item in service._queue if item is not request)
            service._terminalize_frozen_cancellations(
                (request,),
                reason="allocated_then_cancelled",
            )
            assert not receipt.terminal
            delayed_generations.append((generation, receipt))
            if len(delayed_generations) > 3:
                settled_generation, settled_receipt = delayed_generations.popleft()
                service._mark_preload_generation_physically_settled(
                    settled_generation
                )
                assert settled_receipt.terminal

        maximum["provenance"] = max(
            maximum["provenance"],
            service.live_preload_provenance_count,
        )
        maximum["receipt_history"] = max(
            maximum["receipt_history"],
            service.preload_receipt_history_count,
        )
        assert service.live_request_count == 0
        assert service.queued_request_count == 0

    while delayed_generations:
        generation, receipt = delayed_generations.popleft()
        service._mark_preload_generation_physically_settled(generation)
        assert receipt.terminal

    assert maximum == {
        "accepted": 1,
        "queue": 1,
        "provenance": 4,
        "receipt_history": service.preload_receipt_history_limit,
    }
    assert history_eviction_reentries == list(range(0, 1_000, 50))
    assert all(receipt.terminal for receipt in receipts)
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service.live_preload_provenance_count == 0
    assert (
        service.preload_receipt_history_count
        == service.preload_receipt_history_limit
        == 256
    )
    assert service._terminal_batches == []


def install_character_session_request_ids(
    monkeypatch: pytest.MonkeyPatch,
    *tokens: str,
) -> None:
    values = iter(tokens)
    monkeypatch.setattr(
        "app.services.character_session_manager.uuid4",
        lambda: SimpleNamespace(hex=next(values)),
    )


def wait_for_session_state(
    manager: CharacterSessionManager,
    session,
    state: CharacterSessionState,
) -> None:
    wait_for_signal_condition(
        manager.session_event,
        lambda: session.state is state,
    )


@pytest.mark.parametrize(
    ("missing_component", "expected_code"),
    [
        ("tts_root", "tts_root_not_found"),
        ("python_executable", "executable_not_found"),
    ],
)
def test_manager_pre_registration_rejection_settles_and_legacy_retry_recovers(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_component: str,
    expected_code: str,
) -> None:
    missing_path = tmp_path / f"missing-{missing_component}"
    service = service_factory(**{missing_component: missing_path})
    manager, profiles = make_real_character_manager(service, tmp_path)
    acceptances = []
    original_preload = service.preload_character_session

    def capture_preload(**kwargs: str):
        acceptance = original_preload(**kwargs)
        acceptances.append(acceptance)
        return acceptance

    monkeypatch.setattr(service, "preload_character_session", capture_preload)

    rejected = manager.start_session(profiles["a"])

    assert len(acceptances) == 1
    assert acceptances[0].accepted is False
    assert acceptances[0].worker_generation is None
    assert (
        acceptances[0].physical_state
        is TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED
    )
    assert rejected.state is CharacterSessionState.FAILED
    assert rejected.failure is not None
    assert rejected.failure.code == expected_code
    assert rejected.pending_preload_request_id is None
    assert rejected.preload_attempt_id is None
    assert rejected.preload_attempt_phase is None
    assert rejected.worker_generation is None
    assert manager.runtime_retirement_complete(rejected)
    assert service._accepted_requests == {}
    assert service._current_worker is None
    assert service._process.state() == QProcess.ProcessState.NotRunning

    if missing_component == "tts_root":
        service._tts_root = PROJECT_ROOT
    else:
        service._python_executable = Path(sys.executable)

    retry = manager.start_session(profiles["b"])
    wait_for_session_state(manager, retry, CharacterSessionState.ACTIVE)

    assert retry is manager.current_session
    assert retry.character_session_id != rejected.character_session_id
    assert retry.worker_generation == service.worker_generation == 1
    assert manager.session_readiness(retry)


@pytest.mark.parametrize(
    ("missing_component", "expected_code", "close_entry_point"),
    [
        ("tts_root", "tts_root_not_found", "targeted"),
        ("python_executable", "executable_not_found", "legacy"),
    ],
)
@pytest.mark.parametrize("subscriber_order", ["before_manager", "after_manager"])
def test_manager_pre_registration_rejection_reentrant_close_settles_and_retries(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_component: str,
    expected_code: str,
    close_entry_point: str,
    subscriber_order: str,
) -> None:
    missing_path = tmp_path / f"missing-reentrant-{missing_component}"
    service = service_factory(**{missing_component: missing_path})
    owner: dict[str, CharacterSessionManager] = {}
    close_results: list[CloseRequestResult | bool] = []
    callback_snapshots: list[
        tuple[
            str,
            CharacterSessionState,
            CharacterPreloadAttemptPhase | None,
            bool,
        ]
    ] = []

    def close_before_manager_handles_failure(failure: TtsPreloadFailure) -> None:
        manager = owner["manager"]
        session = manager.current_session
        assert session is not None
        assert failure.code == expected_code
        if close_entry_point == "targeted":
            close_results.append(manager.close_session(session))
        else:
            close_results.append(manager.close_current())
        callback_snapshots.append(
            (
                failure.request_id or "",
                session.state,
                session.preload_attempt_phase,
                manager.runtime_retirement_complete(session),
            )
        )

    if subscriber_order == "before_manager":
        # Reproduce C2R4-01: close reenters before CharacterSessionManager's
        # failure slot while the exact preload attempt is still SUBMITTING.
        service.preload_failed.connect(close_before_manager_handles_failure)
    manager, profiles = make_real_character_manager(service, tmp_path)
    owner["manager"] = manager
    if subscriber_order == "after_manager":
        # The same failure must retain the same terminal precedence when the
        # lifecycle owner observes it before the reentrant close subscriber.
        service.preload_failed.connect(close_before_manager_handles_failure)
    acceptances = []
    original_preload = service.preload_character_session

    def capture_preload(**kwargs: str):
        acceptance = original_preload(**kwargs)
        acceptances.append(acceptance)
        return acceptance

    monkeypatch.setattr(service, "preload_character_session", capture_preload)
    stages: list[str] = []
    manager.session_event.connect(lambda event: stages.append(event.stage))

    rejected = manager.reserve_session(manager.resolve_activation(profiles["a"]))
    begin_result = manager.begin_session(rejected)
    request_id = callback_snapshots[0][0]

    assert begin_result is SessionBeginResult.STARTED
    assert len(acceptances) == 1
    assert acceptances[0].accepted is False
    assert acceptances[0].worker_generation is None
    assert (
        acceptances[0].physical_state
        is TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED
    )
    expected_callback_state = (
        CharacterSessionState.CLOSING
        if subscriber_order == "before_manager"
        else CharacterSessionState.FAILED
    )
    assert callback_snapshots == [
        (
            request_id,
            expected_callback_state,
            CharacterPreloadAttemptPhase.SUBMITTING,
            False,
        )
    ]
    expected_close_result: CloseRequestResult | bool = True
    if close_entry_point == "targeted":
        expected_close_result = (
            CloseRequestResult.ACCEPTED
            if subscriber_order == "before_manager"
            else CloseRequestResult.ALREADY_TERMINAL
        )
    assert close_results == [expected_close_result]

    # The authoritative preload failure wins consistently over its reentrant
    # close, while exact conclusive no-allocation evidence settles it once.
    assert rejected.state is CharacterSessionState.FAILED
    assert rejected.failure is not None
    assert rejected.failure.code == expected_code
    assert manager.is_session_terminal(rejected)
    assert manager.runtime_retirement_complete(rejected)
    assert rejected.pending_preload_request_id is None
    assert rejected.preload_attempt_id is None
    assert rejected.preload_attempt_phase is None
    assert rejected.worker_generation is None
    assert stages.count("session_closed") == 0
    assert stages.count("session_failed") == 1
    assert service._accepted_requests == {}
    assert service._current_worker is None
    assert service._process.state() == QProcess.ProcessState.NotRunning
    assert service.character_session_preload_retirement_complete(
        request_id=request_id,
        character_session_id=rejected.character_session_id,
    )
    assert manager.close_session(rejected) is CloseRequestResult.ALREADY_TERMINAL
    assert manager.close_current()

    if missing_component == "tts_root":
        service._tts_root = PROJECT_ROOT
    else:
        service._python_executable = Path(sys.executable)

    retry = manager.start_session(profiles["b"])
    wait_for_session_state(manager, retry, CharacterSessionState.ACTIVE)

    assert retry is manager.current_session
    assert retry.character_session_id != rejected.character_session_id
    assert retry.worker_generation == service.worker_generation == 1
    assert manager.session_readiness(retry)


def test_terminal_preload_retains_physical_owner_after_request_registry_settles(
    qapp: QApplication,
    service_factory,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    preload_results: list[TtsPreloadResult] = []
    retired: list[TtsRuntimeRetired] = []
    service.preload_succeeded.connect(preload_results.append)
    service.runtime_retired.connect(retired.append)

    service.preload(
        request_id="warm-terminal-owner",
        character_session_mode="explicit",
    )
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: len(preload_results) == 1,
    )
    worker = service._current_worker
    assert worker is not None
    assert worker.lifecycle.value == "running"
    assert worker.generation == 1

    acceptance = service.preload_character_session(
        request_id="terminal-owner",
        character_session_id="session-terminal-owner",
    )
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: len(preload_results) == 2,
    )

    assert acceptance.accepted
    assert acceptance.worker_generation == 1
    assert acceptance.physical_state is TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
    assert service._accepted_requests == {}
    assert service._process.state() == QProcess.ProcessState.Running
    assert (
        service.character_session_preload_worker_generation(
            request_id="terminal-owner",
            character_session_id="session-terminal-owner",
        )
        == 1
    )
    assert not service.character_session_preload_retirement_complete(
        request_id="terminal-owner",
        character_session_id="session-terminal-owner",
    )
    stale = service.retire_character_session_preload(
        "character_switch",
        request_id="terminal-owner",
        character_session_id="wrong-session",
    )
    assert stale.accepted is False
    assert stale.worker_generation is None
    assert stale.physical_state is TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING

    running = service.retire_character_session_preload(
        "character_switch",
        request_id="terminal-owner",
        character_session_id="session-terminal-owner",
    )
    assert running.accepted
    assert running.worker_generation == 1
    assert running.physical_state is TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING

    assert service.retire_runtime(
        "character_switch",
        worker_generation=1,
        character_session_id="session-terminal-owner",
    )
    transition = service._generation_transition
    assert transition is not None
    assert transition.worker is worker
    assert worker.lifecycle.value == "retiring"
    assert service._accepted_requests == {}

    retiring = service.retire_character_session_preload(
        "character_switch",
        request_id="terminal-owner",
        character_session_id="session-terminal-owner",
    )
    assert retiring.accepted
    assert retiring.worker_generation == 1
    assert retiring.physical_state is TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
    assert not service.character_session_preload_retirement_complete(
        request_id="terminal-owner",
        character_session_id="session-terminal-owner",
    )

    wait_for_signal_condition(service.runtime_retired, lambda: len(retired) == 1)

    settled = service.retire_character_session_preload(
        "character_switch",
        request_id="terminal-owner",
        character_session_id="session-terminal-owner",
    )
    assert settled.accepted is False
    assert settled.worker_generation is None
    assert settled.physical_state is TtsPreloadPhysicalState.PHYSICALLY_SETTLED
    assert service.character_session_preload_retirement_complete(
        request_id="terminal-owner",
        character_session_id="session-terminal-owner",
    )


def test_allocated_preload_provenance_survives_success_callback_reassignment(
    qapp: QApplication,
    service_factory,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    results: list[TtsPreloadResult] = []
    retired: list[TtsRuntimeRetired] = []
    accepted_b: list[TtsPreloadAcceptance] = []
    callback_snapshots: list[tuple[int | None, TtsPreloadPhysicalState, bool]] = []
    old_request_id = "r9-provenance-a"
    old_session_id = "r9-provenance-session-a"
    next_request_id = "r9-provenance-b"

    service.runtime_retired.connect(retired.append)

    def submit_b_before_a_settles(result: TtsPreloadResult) -> None:
        results.append(result)
        if result.request_id != old_request_id:
            return
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id="r9-provenance-session-b",
            )
        )
        physical = service.retire_character_session_preload(
            "character_switch",
            request_id=old_request_id,
            character_session_id=old_session_id,
        )
        callback_snapshots.append(
            (
                service.character_session_preload_worker_generation(
                    request_id=old_request_id,
                    character_session_id=old_session_id,
                ),
                physical.physical_state,
                service.character_session_preload_retirement_complete(
                    request_id=old_request_id,
                    character_session_id=old_session_id,
                ),
            )
        )

    service.preload_succeeded.connect(submit_b_before_a_settles)
    accepted_a = service.preload_character_session(
        request_id=old_request_id,
        character_session_id=old_session_id,
    )
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(result.request_id == old_request_id for result in results),
    )

    assert accepted_a.accepted
    assert accepted_a.worker_generation == 1
    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert callback_snapshots == [
        (1, TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING, False)
    ]
    assert service._process.state() == QProcess.ProcessState.Running

    assert service.retire_runtime(
        "character_switch",
        worker_generation=1,
        character_session_id=old_session_id,
    )
    wait_for_signal_condition(service.runtime_retired, lambda: len(retired) == 1)
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(result.request_id == next_request_id for result in results),
    )
    replacement = next(
        result for result in results if result.request_id == next_request_id
    )
    assert replacement.worker_generation == 2

    settled = service.retire_character_session_preload(
        "character_switch",
        request_id=old_request_id,
        character_session_id=old_session_id,
    )
    assert settled.physical_state is TtsPreloadPhysicalState.PHYSICALLY_SETTLED
    assert service.character_session_preload_retirement_complete(
        request_id=old_request_id,
        character_session_id=old_session_id,
    )


def test_manager_terminal_preload_on_reused_worker_blocks_replacement_until_exit(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "c2r3-a",
        "c2r3-b",
        "c2r3-b-claim",
        "c2r3-b-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    starts: list[int] = []
    preload_results: list[TtsPreloadResult] = []
    retirements: list[TtsRuntimeRetired] = []
    service.process_started.connect(lambda: starts.append(service.worker_generation))
    service.preload_succeeded.connect(preload_results.append)
    service.runtime_retired.connect(retirements.append)

    service.preload(
        request_id="warm-c2r3",
        character_session_mode="explicit",
    )
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: len(preload_results) == 1,
    )
    first_worker = service._current_worker
    assert first_worker is not None
    first_process = first_worker.process
    assert first_worker.generation == 1
    assert first_worker.lifecycle.value == "running"

    owner: dict[str, object] = {}
    snapshots: list[
        tuple[
            CharacterSessionState,
            bool,
            int | None,
            bool,
            bool,
            bool,
            bool,
            str,
            int,
        ]
    ] = []

    def close_before_manager_adopts_success(result: TtsPreloadResult) -> None:
        if result.request_id != "preload-c2r3-a":
            return
        manager = owner["manager"]
        assert isinstance(manager, CharacterSessionManager)
        session = manager.current_session
        assert session is not None
        request = tracked_request(service, result.request_id)
        assert request.terminal_kind == "succeeded"
        assert session.worker_generation is None

        running = service.retire_character_session_preload(
            "character_switch",
            request_id=result.request_id,
            character_session_id=session.character_session_id,
        )
        assert running.worker_generation == 1
        assert running.physical_state is TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING

        nested = QEventLoop()

        def close_inside_nested_delivery() -> None:
            assert manager.close_session(session).value == "accepted"
            transition = service._generation_transition
            assert transition is not None
            retiring = service.retire_character_session_preload(
                "character_switch",
                request_id=result.request_id,
                character_session_id=session.character_session_id,
            )
            replacement_blocked = False
            replacement_error = ""
            try:
                manager.reserve_session(owner["replacement"])
            except RuntimeError as exc:
                replacement_error = str(exc)
                replacement_blocked = "physically retired" in replacement_error
            snapshots.append(
                (
                    session.state,
                    manager.runtime_retirement_complete(session),
                    session.worker_generation,
                    replacement_blocked,
                    retiring.physical_state
                    is TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING,
                    transition.worker.preload_cleanup_request_id
                    == "preload-c2r3-a",
                    transition.worker.preload_cleanup_owner_id
                    == session.character_session_id,
                    transition.worker.lifecycle.value,
                    len(retirements),
                )
            )
            assert replacement_error == (
                "the current character session must be terminal and its Runtime "
                "physically retired first"
            )
            assert transition.process.state() == QProcess.ProcessState.Running
            nested.quit()

        QTimer.singleShot(0, close_inside_nested_delivery)
        nested.exec()
        delivery_loop = owner["delivery_loop"]
        assert isinstance(delivery_loop, QEventLoop)
        delivery_loop.quit()

    # The adversarial subscriber precedes CharacterSessionManager, so its nested
    # delivery closes A after the request is terminal but before CSM adopts it.
    service.preload_succeeded.connect(close_before_manager_adopts_success)
    original_dispatch_next = service._dispatch_next
    reentrant_delivery_started = False

    def dispatch_with_reentrant_delivery() -> None:
        nonlocal reentrant_delivery_started
        original_dispatch_next()
        if (
            reentrant_delivery_started
            or service._preload_request_id != "preload-c2r3-a"
        ):
            return
        reentrant_delivery_started = True
        delivery_loop = QEventLoop()
        owner["delivery_loop"] = delivery_loop
        delivery_loop.exec()

    monkeypatch.setattr(service, "_dispatch_next", dispatch_with_reentrant_delivery)
    manager, profiles = make_real_character_manager(service, tmp_path)
    owner["manager"] = manager
    owner["replacement"] = manager.resolve_activation(profiles["b"])

    first = manager.start_session(profiles["a"])
    wait_for_signal_condition(service.preload_succeeded, lambda: bool(snapshots))

    assert snapshots == [
        (
            CharacterSessionState.CLOSING,
            False,
            1,
            True,
            True,
            True,
            True,
            "retiring",
            0,
        )
    ]
    assert first.preload_attempt_id == "preload-c2r3-a"
    assert not manager.runtime_retirement_complete(first)
    assert starts == [1]
    assert service.worker_generation == 1

    wait_for_signal_condition(
        service.runtime_retired,
        lambda: manager.runtime_retirement_complete(first),
    )

    assert len(retirements) == 1
    assert retirements[0].worker_generation == 1
    assert retirements[0].character_session_id == first.character_session_id
    assert manager.is_session_terminal(first)
    assert manager.runtime_retirement_complete(first)
    assert service._process.state() == QProcess.ProcessState.NotRunning

    settled = service.retire_character_session_preload(
        "character_switch",
        request_id="preload-c2r3-a",
        character_session_id=first.character_session_id,
    )
    assert settled.accepted is False
    assert settled.worker_generation is None
    assert settled.physical_state is TtsPreloadPhysicalState.PHYSICALLY_SETTLED

    replacement = manager.reserve_session(owner["replacement"])
    assert manager.begin_session(replacement).value == "started"
    wait_for_session_state(manager, replacement, CharacterSessionState.ACTIVE)

    assert replacement.worker_generation == service.worker_generation == 2
    assert replacement.worker_generation != first_worker.generation
    assert service._current_worker is not None
    assert service._current_worker.process is not first_process
    assert starts == [1, 2]
    assert len(retirements) == 1
    assert manager.session_readiness(replacement)


def test_manager_real_tts_submitted_preload_adopts_late_worker_through_shutdown(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(monkeypatch, "late-materialization")
    service = service_factory(
        output_dir=tmp_path / "__preload_slow__.wav",
        shutdown_timeout_ms=200,
    )
    manager, profiles = make_real_character_manager(service, tmp_path)
    stderr: list[str] = []
    materialized: list[object] = []
    preload_states: list[CharacterSessionState] = []
    runtime_losses: list[TtsRuntimeLost] = []
    submitted: list[tuple[CharacterPreloadAttemptPhase | None, int | None]] = []
    sessions = []
    service.stderr_received.connect(stderr.append)
    service.preload_worker_materialized.connect(materialized.append)
    service.runtime_lost.connect(runtime_losses.append)
    original_pump = service._pump_queue

    def start_session_before_outer_pump() -> None:
        if not sessions:
            session = manager.start_session(profiles["a"])
            sessions.append(session)
            submitted.append(
                (session.preload_attempt_phase, session.worker_generation)
            )
        original_pump()

    monkeypatch.setattr(service, "_pump_queue", start_session_before_outer_pump)
    service._run_dispatch()
    session = sessions[0]
    request_id = "preload-late-materialization"
    service.preload_succeeded.connect(
        lambda _result: preload_states.append(session.state)
    )

    assert submitted == [(CharacterPreloadAttemptPhase.SUBMITTED, None)]
    assert len(materialized) == 1
    assert session.preload_attempt_id == request_id
    assert session.preload_attempt_phase is CharacterPreloadAttemptPhase.MATERIALIZED
    assert session.worker_generation == service.worker_generation == 1
    assert tracked_request(service, request_id).dispatched_generation is None
    assert service._active is None

    wait_for_signal_condition(
        service.stderr_received,
        lambda: dispatched_request_counts(stderr)[request_id] == 1,
    )
    service.shutdown()

    assert session.state is CharacterSessionState.CLOSING
    assert session.worker_generation == 1
    assert not manager.can_accept_speech
    wait_for_signal_condition(
        service.shutdown_finished,
        lambda: session.state is CharacterSessionState.FAILED
        and service.is_quiescent(),
    )

    assert preload_states == [CharacterSessionState.CLOSING]
    assert [event.worker_generation for event in runtime_losses] == [1]
    assert session.preload_attempt_id is None
    assert session.preload_attempt_phase is None
    assert session.worker_generation is None
    assert service._accepted_requests == {}
    assert service._queue == deque()
    assert service._active is None
    assert service._process.state() == QProcess.ProcessState.NotRunning


def test_manager_real_tts_cancel_callback_start_tracks_late_worker(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(monkeypatch, "cancel-callback")
    service = service_factory(
        output_dir=tmp_path / "__preload_slow__.wav",
        shutdown_timeout_ms=200,
    )
    manager, profiles = make_real_character_manager(service, tmp_path)
    reference = tmp_path / "cancel-reference.wav"
    reference.write_bytes(b"cancel")
    stderr: list[str] = []
    sessions = []
    callback_snapshots: list[
        tuple[CharacterPreloadAttemptPhase | None, int | None, int]
    ] = []
    service.stderr_received.connect(stderr.append)
    service.generate(
        "undispatched cancellation",
        reference,
        request_id="cancel-before-character-session",
    )

    def start_from_cancel(_event: TtsCancellation) -> None:
        session = manager.start_session(profiles["a"])
        sessions.append(session)
        callback_snapshots.append(
            (
                session.preload_attempt_phase,
                session.worker_generation,
                service.worker_generation,
            )
        )

    service.generation_cancelled.connect(start_from_cancel)
    original_pump = service._pump_queue
    cancelled = False

    def cancel_inside_dispatch() -> None:
        nonlocal cancelled
        if not cancelled:
            cancelled = True
            outcome = service.cancel_pending(
                ("cancel-before-character-session",)
            )
            assert outcome.removed_pending_ids == (
                "cancel-before-character-session",
            )
        original_pump()

    monkeypatch.setattr(service, "_pump_queue", cancel_inside_dispatch)
    service._run_dispatch()
    session = sessions[0]
    request_id = "preload-cancel-callback"

    assert callback_snapshots == [
        (CharacterPreloadAttemptPhase.SUBMITTED, None, 0)
    ]
    assert session.preload_attempt_phase is CharacterPreloadAttemptPhase.MATERIALIZED
    assert session.worker_generation == service.worker_generation == 1
    assert tracked_request(service, request_id).dispatched_generation is None

    wait_for_signal_condition(
        service.stderr_received,
        lambda: dispatched_request_counts(stderr)[request_id] == 1,
    )
    service.shutdown()
    assert session.state is CharacterSessionState.CLOSING
    wait_for_signal_condition(
        service.shutdown_finished,
        lambda: session.state is CharacterSessionState.FAILED
        and service.is_quiescent(),
    )

    assert session.preload_attempt_id is None
    assert session.preload_attempt_phase is None
    assert session.worker_generation is None
    assert service._process.state() == QProcess.ProcessState.NotRunning
    assert service._accepted_requests == {}


def test_manager_real_tts_worker_materialized_before_preload_send_closes_on_exit(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(monkeypatch, "before-send")
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    stderr: list[str] = []
    retired: list[TtsRuntimeRetired] = []
    service.stderr_received.connect(stderr.append)
    service.runtime_retired.connect(retired.append)

    session = manager.start_session(profiles["a"])
    request_id = "preload-before-send"

    assert session.preload_attempt_phase is CharacterPreloadAttemptPhase.MATERIALIZED
    assert session.worker_generation == service.worker_generation == 1
    assert tracked_request(service, request_id).dispatched_generation is None
    assert service._active is None
    assert dispatched_request_counts(stderr)[request_id] == 0

    assert manager.close_current()
    assert session.state is CharacterSessionState.CLOSING
    assert session.worker_generation == 1
    assert not session.can_accept_speech
    wait_for_signal_condition(
        service.runtime_retired,
        lambda: len(retired) == 1,
    )

    assert retired[0].worker_generation == 1
    assert session.state is CharacterSessionState.CLOSED
    assert session.preload_attempt_id is None
    assert session.preload_attempt_phase is None
    assert session.worker_generation is None
    assert dispatched_request_counts(stderr)[request_id] == 0
    assert service._process.state() == QProcess.ProcessState.NotRunning


def test_manager_real_tts_shutdown_between_allocation_and_adoption_tracks_exit(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(monkeypatch, "shutdown-in-signal")
    service = service_factory(shutdown_timeout_ms=200)
    service.preload_worker_materialized.connect(lambda _event: service.shutdown())
    manager, profiles = make_real_character_manager(service, tmp_path)
    runtime_losses: list[TtsRuntimeLost] = []
    service.runtime_lost.connect(runtime_losses.append)

    session = manager.start_session(profiles["a"])

    assert service.is_closing
    assert session.state is CharacterSessionState.CLOSING
    assert session.preload_attempt_phase is CharacterPreloadAttemptPhase.MATERIALIZED
    assert session.worker_generation == service.worker_generation == 1
    assert not session.can_accept_speech
    wait_for_signal_condition(
        service.shutdown_finished,
        lambda: session.state is CharacterSessionState.FAILED
        and service.is_quiescent(),
    )

    assert [event.worker_generation for event in runtime_losses] == [1]
    assert session.preload_attempt_id is None
    assert session.preload_attempt_phase is None
    assert session.worker_generation is None
    assert service._accepted_requests == {}
    assert service._process.state() == QProcess.ProcessState.NotRunning


def test_manager_start_timeout_during_materialization_delivery_blocks_replacement(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(monkeypatch, "allocation-gap")
    service = service_factory(shutdown_timeout_ms=200)
    owner: dict[str, object] = {}
    snapshots: list[tuple[CharacterSessionState, bool, bool, int | None, bool]] = []
    retired: list[TtsRuntimeRetired] = []
    service.runtime_retired.connect(retired.append)

    def fail_inside_nested_event_loop(_event: object) -> None:
        nested = QEventLoop()

        def expire_startup() -> None:
            manager = owner["manager"]
            assert isinstance(manager, CharacterSessionManager)
            worker = service._current_worker
            session = manager.current_session
            assert worker is not None
            assert session is not None

            service._on_start_timeout(worker)

            replacement_blocked = False
            try:
                manager.reserve_session(owner["replacement"])
            except RuntimeError as exc:
                replacement_blocked = "physically retired" in str(exc)
            snapshots.append(
                (
                    session.state,
                    manager.is_session_terminal(session),
                    manager.runtime_retirement_complete(session),
                    session.worker_generation,
                    replacement_blocked,
                )
            )
            nested.quit()

        QTimer.singleShot(0, expire_startup)
        nested.exec()

    # Connect before the manager so its materialization slot is paused behind
    # this subscriber while the nested loop delivers the startup timeout.
    service.preload_worker_materialized.connect(fail_inside_nested_event_loop)
    manager, profiles = make_real_character_manager(service, tmp_path)
    owner["manager"] = manager
    owner["replacement"] = manager.resolve_activation(profiles["b"])

    session = manager.start_session(profiles["a"])

    assert snapshots == [
        (CharacterSessionState.FAILED, True, False, 1, True)
    ]
    assert session.preload_attempt_phase is CharacterPreloadAttemptPhase.MATERIALIZED
    assert session.worker_generation == 1
    assert manager.is_session_terminal(session)
    assert not manager.runtime_retirement_complete(session)

    wait_for_signal_condition(service.runtime_retired, lambda: len(retired) == 1)

    assert retired[0].worker_generation == 1
    assert retired[0].character_session_id == session.character_session_id
    assert manager.is_session_terminal(session)
    assert manager.runtime_retirement_complete(session)
    assert service._process.state() == QProcess.ProcessState.NotRunning

    replacement = manager.reserve_session(owner["replacement"])
    assert manager.close_session(replacement).value == "accepted"


def test_manager_generationless_cancel_during_start_timeout_cannot_capture_replacement(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "ownership-race-a",
        "ownership-race-b",
        "ownership-race-b-claim",
        "ownership-race-b-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    owner: dict[str, object] = {}
    cancellations: list[TtsPreloadCancellation] = []
    nested_snapshots: list[
        tuple[CharacterSessionState, bool, int | None, bool, bool]
    ] = []
    service.preload_cancelled.connect(cancellations.append)

    def close_during_runtime_loss(event: TtsRuntimeLost) -> None:
        if event.physical_retirement_complete:
            return
        manager = owner["manager"]
        assert isinstance(manager, CharacterSessionManager)
        session = manager.current_session
        assert session is not None
        assert manager.close_session(session).value == "accepted"

        # retire_character_session_preload posts its cancellation. Deliver it
        # while the old generation transition and outer timeout frame remain.
        nested = QEventLoop()
        QTimer.singleShot(0, nested.quit)
        nested.exec()

        transition = service._generation_transition
        assert transition is not None
        replacement_blocked = False
        try:
            replacement = manager.reserve_session(owner["replacement"])
            manager.begin_session(replacement)
        except RuntimeError as exc:
            replacement_blocked = "physically retired" in str(exc)
        nested_snapshots.append(
            (
                session.state,
                manager.runtime_retirement_complete(session),
                session.worker_generation,
                replacement_blocked,
                (
                    transition.worker.preload_cleanup_request_id
                    == "preload-ownership-race-a"
                    and transition.worker.preload_cleanup_owner_id
                    == session.character_session_id
                ),
            )
        )

    # This adversarial listener runs before the lifecycle owner and requests a
    # close while CharacterSessionManager's materialization slot is paused.
    service.runtime_lost.connect(close_during_runtime_loss)

    def expire_startup_during_materialization(
        event: TtsPreloadWorkerMaterialized,
    ) -> None:
        if event.request_id != "preload-ownership-race-a":
            return
        nested = QEventLoop()

        def expire() -> None:
            worker = service._current_worker
            assert worker is not None
            service._on_start_timeout(worker)
            nested.quit()

        QTimer.singleShot(0, expire)
        nested.exec()

    service.preload_worker_materialized.connect(
        expire_startup_during_materialization
    )
    manager, profiles = make_real_character_manager(service, tmp_path)
    owner["manager"] = manager
    owner["replacement"] = manager.resolve_activation(profiles["b"])

    first = manager.start_session(profiles["a"])

    assert nested_snapshots == [
        (CharacterSessionState.CLOSING, False, 1, True, True)
    ]
    assert [event.worker_generation for event in cancellations] == [1]
    assert service.worker_generation == 1
    wait_for_signal_condition(
        service.runtime_retired,
        lambda: manager.runtime_retirement_complete(first),
    )
    assert manager.is_session_terminal(first)
    assert manager.runtime_retirement_complete(first)
    assert first.preload_attempt_id is None
    assert first.worker_generation is None
    assert service._generation_transition is None
    assert service._accepted_requests == {}

    replacement = manager.reserve_session(owner["replacement"])
    manager.begin_session(replacement)
    wait_for_session_state(manager, replacement, CharacterSessionState.ACTIVE)

    assert replacement.character_session_id != first.character_session_id
    assert replacement.worker_generation == service.worker_generation == 2
    assert manager.session_readiness(replacement)


def test_successful_generation_reinstalls_equivalent_binding_without_losing_readiness(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "binding-refresh",
        "binding-refresh-claim",
        "binding-refresh-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    results: list[TtsGenerationResult] = []
    service.generation_succeeded.connect(results.append)

    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    original = session.neutral_binding
    assert original is not None

    service.generate(
        "equivalent prepared realization",
        session.spec.neutral.reference_audio,
        session.spec.neutral.effective_settings(),
        request_id="generation-binding-refresh",
        character_session_id=session.character_session_id,
        runtime_generation=session.runtime_generation,
        worker_generation=session.worker_generation,
    )
    wait_for_signal_condition(
        service.generation_succeeded,
        lambda: len(results) == 1,
    )

    reinstalled = service.prepared_voice_binding
    assert reinstalled is not None
    assert reinstalled is not original
    assert reinstalled == original
    assert manager.session_readiness(session)
    assert manager.can_accept_speech
    assert service.discard_generated_output(
        results[0].request_id,
        reservation_key=results[0].reservation_key,
    )


def explicit_preload_and_claim(
    qapp: QApplication,
    service: TtsService,
    *,
    session_id: str = "character-session-a",
    voice: TtsCharacterVoice | None = None,
    stderr: list[str] | None = None,
) -> tuple[TtsPreloadResult, TtsCharacterClaimResult]:
    preload_results: list[TtsPreloadResult] = []
    claim_results: list[TtsCharacterClaimResult] = []
    service.preload_succeeded.connect(preload_results.append)
    service.character_claim_succeeded.connect(claim_results.append)
    if stderr is not None:
        service.stderr_received.connect(stderr.append)
    service.preload(
        request_id=f"v4-preload-{session_id}",
        character_session_mode="explicit",
    )
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: len(preload_results) == 1,
    )
    preload = preload_results[0]
    assert preload.worker_generation is not None
    assert preload.runtime_generation is not None
    service.claim_character(
        session_id,
        preload.runtime_generation,
        voice or TtsCharacterVoice.base(),
        worker_generation=preload.worker_generation,
        request_id=f"claim-{session_id}",
    )
    wait_for_signal_condition(
        service.character_claim_succeeded,
        lambda: len(claim_results) == 1,
    )
    return preload, claim_results[0]


def test_v4_explicit_preload_negotiates_pristine_character_runtime(
    qapp: QApplication,
    service_factory,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    preload, claim = explicit_preload_and_claim(qapp, service, stderr=stderr)

    preload_payload = next(
        item
        for item in dispatched_payloads(stderr)
        if item.get("id") == "v4-preload-character-session-a"
    )
    assert preload_payload["character_session_mode"] == "explicit"
    assert preload.protocol_version == 4
    assert CHARACTER_SESSIONS_CAPABILITY in preload.capabilities
    assert preload.character_session_mode == "explicit"
    assert preload.character_state == "unclaimed"
    assert service.supports_character_sessions
    assert claim.character_state == "character_locked"
    assert claim.worker_generation == preload.worker_generation
    assert claim.runtime_generation == preload.runtime_generation
    assert service.character_session_id == "character-session-a"


@pytest.mark.parametrize(
    ("missing_marker", "missing_capability"),
    [
        ("missing-character-sessions", "character_sessions"),
        ("missing-prepared-voice-handles", "prepared_voice_handles"),
        ("missing-no-ref", "no_ref"),
    ],
)
def test_explicit_preload_without_required_capability_fails_closed(
    qapp: QApplication,
    service_factory,
    missing_marker: str,
    missing_capability: str,
) -> None:
    service = service_factory()
    failures: list[TtsPreloadFailure] = []
    retired: list[TtsRuntimeRetired] = []
    service.preload_failed.connect(failures.append)
    service.runtime_retired.connect(retired.append)

    service.preload(
        request_id=f"v4-{missing_marker}",
        character_session_mode="explicit",
    )
    wait_until(qapp, lambda: len(failures) == 1)

    failure = failures[0]
    assert failure.code == "character_sessions_unsupported"
    assert failure.reason == f"missing_{missing_capability}_capability"
    assert failure.retirement_required
    assert failure.worker_generation == 1
    assert failure.runtime_generation == "1" * 32
    assert service.retire_runtime(
        "session_initialization_failed",
        worker_generation=1,
    )
    wait_until(qapp, lambda: len(retired) == 1)


def test_base_and_lora_claim_payloads_are_narrow_and_absolute(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
) -> None:
    base_service = service_factory()
    base_stderr: list[str] = []
    explicit_preload_and_claim(qapp, base_service, stderr=base_stderr)
    base_payload = next(
        item
        for item in dispatched_payloads(base_stderr)
        if item.get("type") == "claim_character"
    )
    assert base_payload["character_voice"] == {"kind": "base"}

    lora_dir = tmp_path / "private" / "character-b" / "lora"
    lora_dir.mkdir(parents=True)
    lora_voice = TtsCharacterVoice.lora(
        lora_dir,
        compatibility_backend="irodori",
        compatibility_base_model_id="Aratako/Irodori-TTS-500M-v3",
    )
    lora_service = service_factory()
    lora_stderr: list[str] = []
    explicit_preload_and_claim(
        qapp,
        lora_service,
        session_id="character-session-b",
        voice=lora_voice,
        stderr=lora_stderr,
    )
    lora_payload = next(
        item
        for item in dispatched_payloads(lora_stderr)
        if item.get("type") == "claim_character"
    )
    assert lora_payload["character_voice"] == {
        "kind": "lora",
        "path": str(lora_dir.resolve()),
        "compatibility": {
            "backend": "irodori",
            "base_model_id": "Aratako/Irodori-TTS-500M-v3",
        },
    }
    assert Path(lora_payload["character_voice"]["path"]).is_absolute()
    with pytest.raises(ValueError, match="drive-relative"):
        TtsCharacterVoice.lora(
            r"D:adapter",
            compatibility_backend="irodori",
            compatibility_base_model_id="model",
        )


@pytest.mark.parametrize(
    ("request_id", "expected_message"),
    [
        ("claim-runtime-mismatch", "correlation"),
        ("claim-session-mismatch", "correlation"),
    ],
)
def test_claim_response_identity_mismatch_is_protocol_fatal(
    qapp: QApplication,
    service_factory,
    request_id: str,
    expected_message: str,
) -> None:
    service = service_factory()
    preloads: list[TtsPreloadResult] = []
    failures: list[TtsCharacterClaimFailure] = []
    service.preload_succeeded.connect(preloads.append)
    service.character_claim_failed.connect(failures.append)
    service.preload(request_id="v4-mismatch", character_session_mode="explicit")
    wait_until(qapp, lambda: len(preloads) == 1)
    preload = preloads[0]
    assert preload.runtime_generation is not None
    assert preload.worker_generation is not None

    service.claim_character(
        "character-session",
        preload.runtime_generation,
        TtsCharacterVoice.base(),
        worker_generation=preload.worker_generation,
        request_id=request_id,
    )
    wait_until(qapp, lambda: len(failures) == 1)

    assert failures[0].code == "protocol_error"
    assert failures[0].retirement_required
    wait_until(qapp, lambda: service._generation_transition is None)
    assert expected_message == "correlation"


def test_structured_claim_failure_requires_retirement_and_never_falls_back(
    qapp: QApplication,
    service_factory,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    preloads: list[TtsPreloadResult] = []
    failures: list[TtsCharacterClaimFailure] = []
    service.stderr_received.connect(stderr.append)
    service.preload_succeeded.connect(preloads.append)
    service.character_claim_failed.connect(failures.append)
    service.preload(request_id="v4-claim-failure", character_session_mode="explicit")
    wait_until(qapp, lambda: len(preloads) == 1)
    preload = preloads[0]
    assert preload.runtime_generation is not None
    assert preload.worker_generation is not None

    service.claim_character(
        "failed-session",
        preload.runtime_generation,
        TtsCharacterVoice.base(),
        worker_generation=preload.worker_generation,
        request_id="claim-failure",
    )
    wait_until(qapp, lambda: len(failures) == 1)

    failure = failures[0]
    assert failure.code == "invalid_character_voice"
    assert failure.stage == "claim"
    assert failure.reason == "character_finalize_failed"
    assert failure.retirement_required
    assert dispatched_request_counts(stderr)["claim-failure"] == 1
    claim_payloads = [
        item for item in dispatched_payloads(stderr) if item.get("type") == "claim_character"
    ]
    assert len(claim_payloads) == 1
    assert claim_payloads[0]["character_voice"] == {"kind": "base"}


def test_same_claim_replay_is_idempotently_correlated(
    qapp: QApplication,
    service_factory,
) -> None:
    service = service_factory()
    preload, first = explicit_preload_and_claim(qapp, service)
    results: list[TtsCharacterClaimResult] = []
    service.character_claim_succeeded.connect(results.append)
    assert preload.worker_generation is not None
    assert preload.runtime_generation is not None

    service.claim_character(
        first.character_session_id,
        preload.runtime_generation,
        TtsCharacterVoice.base(),
        worker_generation=preload.worker_generation,
        request_id="claim-replay",
    )
    wait_until(qapp, lambda: len(results) == 1)

    assert results[0].already_claimed
    assert results[0].character_session_id == first.character_session_id


def test_explicit_prepare_and_all_generation_forms_carry_session_identity(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    preload, claim = explicit_preload_and_claim(qapp, service, stderr=stderr)
    prepare_results: list[TtsPrepareResult] = []
    generation_results: list[TtsGenerationResult] = []
    service.prepare_succeeded.connect(prepare_results.append)
    service.generation_succeeded.connect(generation_results.append)
    explicit = {
        "character_session_id": claim.character_session_id,
        "runtime_generation": claim.runtime_generation,
        "worker_generation": claim.worker_generation,
    }

    service.prepare_voice(
        reference_audio,
        request_id="explicit-prepare",
        **explicit,
    )
    wait_until(qapp, lambda: len(prepare_results) == 1)
    binding = prepare_results[0].binding
    assert binding is not None
    assert binding.character_session_id == claim.character_session_id

    service.generate(
        "handle generation",
        reference_audio,
        request_id="explicit-handle",
        **explicit,
    )
    wait_until(qapp, lambda: len(generation_results) == 1)
    service._prepared_voice_binding = None
    service.generate(
        "reference generation",
        reference_audio,
        request_id="explicit-reference",
        **explicit,
    )
    wait_until(qapp, lambda: len(generation_results) == 2)
    # This test isolates wire payload forms. Binding-loss retirement is covered
    # separately by the lifecycle invalidation contract tests.
    service._prepared_voice_binding = None
    service.generate(
        "no ref generation",
        None,
        request_id="explicit-no-ref",
        no_ref=True,
        **explicit,
    )
    wait_until(qapp, lambda: len(generation_results) == 3)

    payload_by_id = {
        item["id"]: item
        for item in dispatched_payloads(stderr)
        if item.get("id")
        in {
            "explicit-prepare",
            "explicit-handle",
            "explicit-reference",
            "explicit-no-ref",
        }
    }
    for payload in payload_by_id.values():
        assert payload["runtime_generation"] == claim.runtime_generation
        assert payload["character_session_id"] == claim.character_session_id
    assert "prepared_voice_id" in payload_by_id["explicit-handle"]
    assert "reference" in payload_by_id["explicit-reference"]
    assert "prepared_voice_id" not in payload_by_id["explicit-reference"]
    assert payload_by_id["explicit-no-ref"]["no_ref"] is True
    assert "reference" not in payload_by_id["explicit-no-ref"]
    assert preload.worker_generation == claim.worker_generation


def test_wrong_explicit_session_never_adopts_prepared_binding(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    _, claim = explicit_preload_and_claim(qapp, service)
    failures: list[TtsPrepareFailure] = []
    service.prepare_failed.connect(failures.append)

    service.prepare_voice(
        reference_audio,
        request_id="wrong-session-prepare",
        character_session_id="wrong-session",
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )

    assert failures[0].code == "character_session_mismatch"
    assert service.prepared_voice_binding is None


@pytest.mark.parametrize(
    "mismatch",
    ["session", "runtime", "worker"],
)
def test_rejected_explicit_prepare_is_side_effect_free_for_current_binding(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    tmp_path: Path,
    mismatch: str,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    service.stderr_received.connect(stderr.append)
    _, claim = explicit_preload_and_claim(qapp, service)
    prepared: list[TtsPrepareResult] = []
    failures: list[TtsPrepareFailure] = []
    service.prepare_succeeded.connect(prepared.append)
    service.prepare_failed.connect(failures.append)
    service.prepare_voice(
        reference_audio,
        request_id="prepare-current-binding",
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )
    wait_for_signal_condition(
        service.prepare_succeeded,
        lambda: len(prepared) == 1,
    )
    current_binding = service.prepared_voice_binding
    assert current_binding is not None
    current_reference = service._intended_reference
    current_epoch = service._reference_epoch
    current_runtime = service.runtime_generation

    stale_reference = tmp_path / f"stale-{mismatch}.wav"
    stale_reference.write_bytes(b"stale")
    identity = {
        "character_session_id": claim.character_session_id,
        "runtime_generation": claim.runtime_generation,
        "worker_generation": claim.worker_generation,
    }
    if mismatch == "session":
        identity["character_session_id"] = "stale-session"
    elif mismatch == "runtime":
        identity["runtime_generation"] = "2" * 32
    else:
        identity["worker_generation"] = claim.worker_generation + 1
    request_id = f"stale-{mismatch}-prepare"

    service.prepare_voice(
        stale_reference,
        request_id=request_id,
        **identity,
    )

    assert failures[-1].request_id == request_id
    assert failures[-1].code == "character_session_mismatch"
    assert service.prepared_voice_binding is current_binding
    assert service._intended_reference == current_reference
    assert service._reference_epoch == current_epoch
    assert service.runtime_generation == current_runtime
    assert dispatched_request_counts(stderr)[request_id] == 0

    generated: list[TtsGenerationResult] = []
    service.generation_succeeded.connect(generated.append)
    service.generate(
        "binding remains usable",
        reference_audio,
        request_id=f"generate-after-{mismatch}",
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )
    wait_for_signal_condition(
        service.generation_succeeded,
        lambda: len(generated) == 1,
    )
    assert service.discard_generated_output(
        generated[0].request_id,
        reservation_key=generated[0].reservation_key,
    )


def test_runtime_retirement_is_correlated_reusable_and_distinct_from_shutdown(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    preload, claim = explicit_preload_and_claim(qapp, service)
    prepared: list[TtsPrepareResult] = []
    retired: list[TtsRuntimeRetired] = []
    service.prepare_succeeded.connect(prepared.append)
    service.runtime_retired.connect(retired.append)
    service.prepare_voice(
        reference_audio,
        request_id="prepare-before-retire",
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )
    wait_until(qapp, lambda: len(prepared) == 1)
    assert service.prepared_voice_binding is not None

    assert not service.retire_runtime(
        "character_switch",
        worker_generation=claim.worker_generation + 1,
        character_session_id=claim.character_session_id,
    )
    assert not service.retire_runtime(
        "character_switch",
        worker_generation=claim.worker_generation,
        character_session_id="wrong-session",
    )
    assert service.retire_runtime(
        "character_switch",
        worker_generation=claim.worker_generation,
        character_session_id=claim.character_session_id,
    )
    assert service.retire_runtime(
        "character_switch",
        worker_generation=claim.worker_generation,
        character_session_id=claim.character_session_id,
    )
    wait_until(qapp, lambda: len(retired) == 1)

    assert service._process.state() == QProcess.ProcessState.NotRunning
    assert service.prepared_voice_binding is None
    assert service.runtime_generation is None
    assert not service.is_closing
    assert service.accepts_new_requests
    assert not service.runtime_retirement_in_progress

    next_results: list[TtsPreloadResult] = []
    service.preload_succeeded.connect(next_results.append)
    service.preload(request_id="v3-after-runtime-retire")
    wait_until(qapp, lambda: len(next_results) == 1)
    assert service.worker_generation == preload.worker_generation + 1

    service.shutdown()
    wait_until(qapp, service.is_quiescent)
    assert service.is_closing


def test_shutdown_during_runtime_retirement_never_starts_another_worker(
    qapp: QApplication,
    service_factory,
) -> None:
    service = service_factory()
    _, claim = explicit_preload_and_claim(qapp, service)
    events: list[str] = []
    retirement_snapshots: list[tuple[bool, int]] = []
    shutdowns: list[bool] = []

    def observe_retirement(_event: TtsRuntimeRetired) -> None:
        events.append("runtime_retired")
        service.shutdown()
        QCoreApplication.processEvents()
        retirement_snapshots.append((service.is_quiescent(), len(shutdowns)))

    def observe_quiescence() -> None:
        if service.is_quiescent() and "tts_quiescent" not in events:
            events.append("tts_quiescent")

    service.runtime_retired.connect(observe_retirement)
    service.quiescence_changed.connect(observe_quiescence)
    service.shutdown_finished.connect(lambda: shutdowns.append(True))
    assert service.retire_runtime(
        "character_switch",
        worker_generation=claim.worker_generation,
        character_session_id=claim.character_session_id,
    )
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)
    assert events == ["runtime_retired", "tts_quiescent"]
    assert retirement_snapshots == [(False, 0)]
    assert shutdowns == [True]
    assert service.worker_generation == 1
    assert service._queue == deque()


def test_binding_invalidation_nested_exit_cannot_recreate_transition(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    events: list[str] = []
    invalidations: list[TtsPreparedVoiceBindingInvalidated] = []
    losses: list[TtsRuntimeLost] = []
    nested_snapshots: list[tuple[bool, bool, int, bool, CharacterSessionState]] = []

    def observe_invalidation(event: TtsPreparedVoiceBindingInvalidated) -> None:
        invalidations.append(event)
        events.append("binding_invalidated_begin")
        transition = service._generation_transition
        assert transition is not None
        process = transition.process
        nested = QEventLoop()
        timeout = QTimer()
        timeout.setSingleShot(True)
        timed_out: list[bool] = []

        def process_finished(*_args: object) -> None:
            events.append("worker_exited")
            nested.quit()

        def nested_timeout() -> None:
            timed_out.append(True)
            nested.quit()

        process.finished.connect(process_finished)
        timeout.timeout.connect(nested_timeout)
        service.shutdown()
        events.append("nested_shutdown")
        if process.state() != QProcess.ProcessState.NotRunning:
            timeout.start(TEST_OPERATION_TIMEOUT_MS)
            nested.exec()
        timeout.stop()
        process.finished.disconnect(process_finished)

        assert not timed_out
        assert process.state() == QProcess.ProcessState.NotRunning
        nested_snapshots.append(
            (
                service._generation_transition is None,
                transition.process_finalized,
                transition.initiator_depth,
                service._forced_stopping,
                session.state,
            )
        )
        events.append("binding_invalidated_return")

    # This adversarial observer must precede CharacterSessionManager.
    service.prepared_voice_binding_invalidated.connect(observe_invalidation)
    service.runtime_lost.connect(
        lambda event: (
            losses.append(event),
            events.append("runtime_lost_physical"),
        )
        if event.physical_retirement_complete
        else None
    )
    manager, profiles = make_real_character_manager(service, tmp_path)
    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    manager.session_event.connect(
        lambda event: events.append("session_terminal")
        if event.stage in {"session_closed", "session_failed"}
        else None
    )

    def observe_quiescence() -> None:
        if service.is_quiescent() and "tts_quiescent" not in events:
            events.append("tts_quiescent")

    service.quiescence_changed.connect(observe_quiescence)
    service._protocol_failure("forced FIX-10 regression")
    wait_for_signal_condition(
        service.shutdown_finished,
        lambda: session.state is CharacterSessionState.FAILED
        and service.is_quiescent(),
    )

    assert len(invalidations) == 1
    assert [event.physical_retirement_complete for event in losses] == [True]
    assert len(nested_snapshots) == 1
    transition_cleared, process_finalized, initiator_depth, forced, nested_state = (
        nested_snapshots[0]
    )
    assert not transition_cleared
    assert process_finalized
    assert initiator_depth > 0
    assert not forced
    assert nested_state is CharacterSessionState.CLOSING
    assert events[:2] == ["binding_invalidated_begin", "nested_shutdown"]
    assert set(events[2:]) == {
        "worker_exited",
        "binding_invalidated_return",
        "runtime_lost_physical",
        "session_terminal",
        "tts_quiescent",
    }
    assert events.index("worker_exited") < events.index("binding_invalidated_return")
    assert events.index("binding_invalidated_return") < events.index(
        "runtime_lost_physical"
    )
    assert events.index("runtime_lost_physical") < events.index("session_terminal")
    assert events.index("session_terminal") < events.index("tts_quiescent")
    assert service._process.state() == QProcess.ProcessState.NotRunning
    assert service._generation_transition is None
    assert not service._forced_stopping
    assert service._accepted_requests == {}
    assert service._output_obligations == {}
    assert service._lifecycle_notification_depth == 0
    assert service._protocol_processing_depth == 0
    assert service.is_quiescent()


@pytest.mark.parametrize(
    ("generation_mode", "expected_invalidations"),
    [
        ("no_ref", 1),
        ("reference", 1),
        ("prepared_handle", 0),
    ],
)
def test_generate_binding_callback_continues_only_with_same_live_identity(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    tmp_path: Path,
    generation_mode: str,
    expected_invalidations: int,
) -> None:
    service = service_factory()
    stderr: list[str] = []
    _, claim = explicit_preload_and_claim(qapp, service, stderr=stderr)
    prepared: list[TtsPrepareResult] = []
    service.prepare_succeeded.connect(prepared.append)
    service.prepare_voice(
        reference_audio,
        request_id=f"fix-11-prepare-{generation_mode}",
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )
    wait_for_signal_condition(service.prepare_succeeded, lambda: len(prepared) == 1)
    assert prepared[0].binding is not None

    invalidations: list[TtsPreparedVoiceBindingInvalidated] = []
    accepted: list[TtsAcceptedRequestIdentity] = []
    failures: list[TtsFailure] = []
    results: list[TtsGenerationResult] = []
    service.prepared_voice_binding_invalidated.connect(invalidations.append)
    service.generation_request_accepted.connect(accepted.append)
    service.generation_failed.connect(failures.append)
    service.generation_succeeded.connect(results.append)

    changed_reference = tmp_path / f"fix-11-{generation_mode}.wav"
    changed_reference.write_bytes(b"changed")
    request_id = f"fix-11-valid-{generation_mode}"
    service.generate(
        "same lifecycle remains valid",
        (
            None
            if generation_mode == "no_ref"
            else changed_reference
            if generation_mode == "reference"
            else reference_audio
        ),
        request_id=request_id,
        no_ref=generation_mode == "no_ref",
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )
    if generation_mode == "prepared_handle":
        wait_for_signal_condition(
            service.generation_succeeded,
            lambda: len(results) == 1,
        )
    else:
        wait_for_signal_condition(
            service.generation_failed,
            lambda: len(failures) == 1,
        )
    assert len(invalidations) == expected_invalidations
    if generation_mode == "prepared_handle":
        payload = next(
            item
            for item in dispatched_payloads(stderr)
            if item.get("id") == request_id
        )
        assert failures == []
        assert len(accepted) == 1
        assert dispatched_request_counts(stderr)[request_id] == 1
        assert payload["prepared_voice_id"] == prepared[0].prepared_voice_id
        assert service.discard_generated_output(
            request_id,
            reservation_key=results[0].reservation_key,
        )
    else:
        assert [failure.code for failure in failures] == [
            "character_session_mismatch"
        ]
        assert accepted == []
        assert results == []
        assert dispatched_request_counts(stderr)[request_id] == 0


def test_prepare_voice_revalidates_after_binding_callback_shutdown(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    tmp_path: Path,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    stderr: list[str] = []
    _, claim = explicit_preload_and_claim(qapp, service, stderr=stderr)
    prepared: list[TtsPrepareResult] = []
    service.prepare_succeeded.connect(prepared.append)
    service.prepare_voice(
        reference_audio,
        request_id="fix-11-initial-prepare",
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )
    wait_for_signal_condition(service.prepare_succeeded, lambda: len(prepared) == 1)
    assert prepared[0].binding is not None

    nested_snapshots: list[tuple[bool, bool]] = []

    def shutdown_during_invalidation(
        _event: TtsPreparedVoiceBindingInvalidated,
    ) -> None:
        process = service._process
        nested = QEventLoop()
        timeout = QTimer()
        timeout.setSingleShot(True)
        timed_out: list[bool] = []

        def process_finished(*_args: object) -> None:
            nested.quit()

        def nested_timeout() -> None:
            timed_out.append(True)
            nested.quit()

        process.finished.connect(process_finished)
        timeout.timeout.connect(nested_timeout)
        service.shutdown()
        if process.state() != QProcess.ProcessState.NotRunning:
            timeout.start(TEST_OPERATION_TIMEOUT_MS)
            nested.exec()
        timeout.stop()
        process.finished.disconnect(process_finished)
        assert not timed_out
        nested_snapshots.append(
            (
                process.state() == QProcess.ProcessState.NotRunning,
                service.is_quiescent(),
            )
        )

    service.prepared_voice_binding_invalidated.connect(
        shutdown_during_invalidation
    )
    failures: list[TtsPrepareFailure] = []
    cancellations: list[TtsPrepareCancellation] = []
    service.prepare_failed.connect(failures.append)
    service.prepare_cancelled.connect(cancellations.append)
    changed_reference = tmp_path / "fix-11-changed-prepare.wav"
    changed_reference.write_bytes(b"changed")

    service.prepare_voice(
        changed_reference,
        request_id="fix-11-rejected-prepare",
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )

    # The transition remains authoritative until the invalidation notification
    # unwinds, so shutdown cannot declare quiescence inside this callback.
    assert nested_snapshots == [(True, False)]
    assert [failure.code for failure in failures] == ["service_shutting_down"]
    assert cancellations == []
    assert dispatched_request_counts(stderr)["fix-11-rejected-prepare"] == 0
    assert service._accepted_requests == {}
    assert service._queue == deque()
    assert service._active is None
    assert service._process.state() == QProcess.ProcessState.NotRunning
    assert service.is_quiescent()


def test_generate_rejects_captured_identity_retired_by_binding_callback(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    stderr: list[str] = []
    _, claim = explicit_preload_and_claim(qapp, service, stderr=stderr)
    prepared: list[TtsPrepareResult] = []
    service.prepare_succeeded.connect(prepared.append)
    service.prepare_voice(
        reference_audio,
        request_id="fix-11-retirement-prepare",
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )
    wait_for_signal_condition(service.prepare_succeeded, lambda: len(prepared) == 1)
    assert prepared[0].binding is not None

    callback_exits: list[bool] = []

    def retire_during_invalidation(
        _event: TtsPreparedVoiceBindingInvalidated,
    ) -> None:
        process = service._process
        nested = QEventLoop()
        timeout = QTimer()
        timeout.setSingleShot(True)
        timed_out: list[bool] = []

        def process_finished(*_args: object) -> None:
            nested.quit()

        def nested_timeout() -> None:
            timed_out.append(True)
            nested.quit()

        process.finished.connect(process_finished)
        timeout.timeout.connect(nested_timeout)
        assert service.retire_runtime(
            "worker_failure",
            worker_generation=claim.worker_generation,
            character_session_id=claim.character_session_id,
        )
        if process.state() != QProcess.ProcessState.NotRunning:
            timeout.start(TEST_OPERATION_TIMEOUT_MS)
            nested.exec()
        timeout.stop()
        process.finished.disconnect(process_finished)
        assert not timed_out
        callback_exits.append(
            process.state() == QProcess.ProcessState.NotRunning
        )

    service.prepared_voice_binding_invalidated.connect(retire_during_invalidation)
    accepted: list[TtsAcceptedRequestIdentity] = []
    failures: list[TtsFailure] = []
    service.generation_request_accepted.connect(accepted.append)
    service.generation_failed.connect(failures.append)

    service.generate(
        "must not retarget",
        request_id="fix-11-retired-identity",
        no_ref=True,
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )

    assert callback_exits == [True]
    assert [failure.code for failure in failures] == [
        "character_session_mismatch"
    ]
    assert failures[0].accepted_request is None
    assert accepted == []
    assert dispatched_request_counts(stderr)["fix-11-retired-identity"] == 0
    assert service.accepts_new_requests
    assert not service.is_closing
    assert service._accepted_requests == {}
    assert service._output_obligations == {}
    assert service._queue == deque()
    assert service._active is None
    assert not service.has_owned_wav_registry
    assert service._process.state() == QProcess.ProcessState.NotRunning


@pytest.mark.parametrize("reenter_shutdown", [False, True])
def test_binding_invalidation_without_nested_exit_continues_forced_stop(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
    reenter_shutdown: bool,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    _, claim = explicit_preload_and_claim(qapp, service)
    prepared: list[TtsPrepareResult] = []
    initiation_snapshots: list[tuple[bool, bool, bool]] = []
    service.prepare_succeeded.connect(prepared.append)
    service.prepare_voice(
        reference_audio,
        request_id=f"fix-10-prepare-{reenter_shutdown}",
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )
    wait_for_signal_condition(service.prepare_succeeded, lambda: len(prepared) == 1)

    def observe_invalidation(_event: TtsPreparedVoiceBindingInvalidated) -> None:
        transition = service._generation_transition
        assert transition is not None
        if reenter_shutdown:
            service.shutdown()
        initiation_snapshots.append(
            (
                service._generation_transition is transition,
                transition.process_finalized,
                transition.process.state() == QProcess.ProcessState.Running,
            )
        )

    service.prepared_voice_binding_invalidated.connect(observe_invalidation)
    service._protocol_failure("forced FIX-10 control")

    transition = service._generation_transition
    assert transition is not None
    assert transition.forced_stop_requested
    assert service._forced_stopping
    assert initiation_snapshots == [(True, False, True)]

    if not reenter_shutdown:
        service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)

    assert service._process.state() == QProcess.ProcessState.NotRunning
    assert service._generation_transition is None
    assert not service._forced_stopping
    assert service._accepted_requests == {}
    assert service._output_obligations == {}
    assert service._lifecycle_notification_depth == 0
    assert service._protocol_processing_depth == 0
    assert service.is_quiescent()


def test_nonphysical_runtime_loss_nested_exit_cannot_resurrect_forced_stop(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    events: list[str] = []
    losses: list[TtsRuntimeLost] = []
    nested_snapshots: list[tuple[bool, bool, int, bool]] = []

    def observe_runtime_loss(event: TtsRuntimeLost) -> None:
        losses.append(event)
        if event.physical_retirement_complete:
            events.append("runtime_lost_physical")
            return

        events.append("runtime_lost_nonphysical_begin")
        transition = service._generation_transition
        assert transition is not None
        assert transition.initiator_depth == 1

        process = transition.process
        nested = QEventLoop()
        timeout = QTimer()
        timeout.setSingleShot(True)
        timed_out: list[bool] = []

        def process_finished(*_args: object) -> None:
            nested.quit()

        def nested_timeout() -> None:
            timed_out.append(True)
            nested.quit()

        process.finished.connect(process_finished)
        timeout.timeout.connect(nested_timeout)
        service.shutdown()
        events.append("nested_shutdown")
        if process.state() != QProcess.ProcessState.NotRunning:
            timeout.start(TEST_OPERATION_TIMEOUT_MS)
            nested.exec()
        timeout.stop()
        process.finished.disconnect(process_finished)

        assert not timed_out
        assert process.state() == QProcess.ProcessState.NotRunning
        events.append("physical_process_exit")
        nested_snapshots.append(
            (
                service._generation_transition is transition,
                transition.process_finalized,
                transition.initiator_depth,
                service._forced_stopping,
            )
        )
        events.append("runtime_lost_nonphysical_return")

    # The adversarial listener must run before the lifecycle owner.
    service.runtime_lost.connect(observe_runtime_loss)
    manager, profiles = make_real_character_manager(service, tmp_path)
    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    manager.session_event.connect(
        lambda event: events.append("session_terminal")
        if event.stage in {"session_closed", "session_failed"}
        else None
    )

    def observe_quiescence() -> None:
        if service.is_quiescent() and "tts_quiescent" not in events:
            events.append("tts_quiescent")

    service.quiescence_changed.connect(observe_quiescence)
    service._protocol_failure("forced FIX-9 regression")
    wait_for_signal_condition(
        service.shutdown_finished,
        lambda: session.state is CharacterSessionState.FAILED
        and service.is_quiescent(),
    )

    assert [event.physical_retirement_complete for event in losses] == [False, True]
    assert nested_snapshots == [(True, True, 1, False)]
    assert events == [
        "runtime_lost_nonphysical_begin",
        "nested_shutdown",
        "physical_process_exit",
        "runtime_lost_nonphysical_return",
        "runtime_lost_physical",
        "session_terminal",
        "tts_quiescent",
    ]
    assert service._process.state() == QProcess.ProcessState.NotRunning
    assert service._generation_transition is None
    assert not service._forced_stopping
    assert service._accepted_requests == {}
    assert service._output_obligations == {}
    assert service._lifecycle_notification_depth == 0
    assert service._protocol_processing_depth == 0
    assert service.is_quiescent()
    assert session.state is CharacterSessionState.FAILED
    assert session.worker_generation is None
    assert session.runtime_generation is None


@pytest.mark.parametrize("reenter_shutdown", [False, True])
def test_nonphysical_runtime_loss_without_nested_exit_continues_forced_stop(
    qapp: QApplication,
    service_factory,
    reenter_shutdown: bool,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    preloads: list[TtsPreloadResult] = []
    initiation_snapshots: list[tuple[int, bool, bool]] = []
    service.preload_succeeded.connect(preloads.append)
    service.preload(request_id=f"fix-9-control-{reenter_shutdown}")
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: len(preloads) == 1,
    )

    def observe_runtime_loss(event: TtsRuntimeLost) -> None:
        if event.physical_retirement_complete:
            return
        transition = service._generation_transition
        assert transition is not None
        if reenter_shutdown:
            service.shutdown()
        initiation_snapshots.append(
            (
                transition.initiator_depth,
                transition.process_finalized,
                transition.forced_stop_requested,
            )
        )

    service.runtime_lost.connect(observe_runtime_loss)
    service._protocol_failure("forced FIX-9 control")

    transition = service._generation_transition
    assert transition is not None
    assert transition.forced_stop_requested
    assert service._forced_stopping
    assert initiation_snapshots == [(1, False, False)]

    if not reenter_shutdown:
        service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)

    assert service._process.state() == QProcess.ProcessState.NotRunning
    assert service._generation_transition is None
    assert not service._forced_stopping
    assert service._accepted_requests == {}
    assert service._output_obligations == {}
    assert service._lifecycle_notification_depth == 0
    assert service._protocol_processing_depth == 0
    assert service.is_quiescent()


def test_shutdown_runtime_loss_reentry_without_manager_finishes_after_delivery(
    qapp: QApplication,
    service_factory,
) -> None:
    service = service_factory()
    preloads: list[TtsPreloadResult] = []
    events: list[str] = []
    losses: list[TtsRuntimeLost] = []
    delivery_snapshots: list[tuple[bool, int]] = []
    shutdowns: list[bool] = []
    service.preload_succeeded.connect(preloads.append)
    service.preload(request_id="legacy-runtime-loss")
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: len(preloads) == 1,
    )

    def observe_runtime_loss(event: TtsRuntimeLost) -> None:
        events.append("runtime_lost")
        losses.append(event)
        service.shutdown()
        QCoreApplication.processEvents()
        delivery_snapshots.append((service.is_quiescent(), len(shutdowns)))

    def observe_quiescence() -> None:
        if service.is_quiescent() and "tts_quiescent" not in events:
            events.append("tts_quiescent")

    service.runtime_lost.connect(observe_runtime_loss)
    service.quiescence_changed.connect(observe_quiescence)
    service.shutdown_finished.connect(lambda: shutdowns.append(True))
    service.shutdown()
    wait_for_signal_condition(
        service.shutdown_finished,
        lambda: shutdowns == [True] and service.is_quiescent(),
    )

    assert len(losses) == 1
    assert delivery_snapshots == [(False, 0)]
    assert events == ["runtime_lost", "tts_quiescent"]
    assert shutdowns == [True]


def test_nested_lifecycle_notification_barriers_defer_shutdown_readiness(
    service_factory,
) -> None:
    service = service_factory()
    shutdowns: list[bool] = []
    service.shutdown_finished.connect(lambda: shutdowns.append(True))

    with service._lifecycle_notification_barrier():
        service.shutdown()
        assert not service.is_quiescent()
        assert shutdowns == []
        with service._lifecycle_notification_barrier():
            service.shutdown()
            assert not service.is_quiescent()
            assert shutdowns == []
        assert not service.is_quiescent()
        assert shutdowns == []

    assert service.is_quiescent()
    assert shutdowns == [True]


def test_retirement_terminalizes_an_inflight_claim_once_before_physical_exit(
    qapp: QApplication,
    service_factory,
) -> None:
    service = service_factory()
    preloads: list[TtsPreloadResult] = []
    cancellations: list[TtsCharacterClaimCancellation] = []
    retired: list[TtsRuntimeRetired] = []
    service.preload_succeeded.connect(preloads.append)
    service.character_claim_cancelled.connect(cancellations.append)
    service.runtime_retired.connect(retired.append)
    service.preload(request_id="v4-inflight-claim", character_session_mode="explicit")
    wait_until(qapp, lambda: len(preloads) == 1)
    preload = preloads[0]
    assert preload.worker_generation is not None
    assert preload.runtime_generation is not None
    service.claim_character(
        "inflight-session",
        preload.runtime_generation,
        TtsCharacterVoice.base(),
        worker_generation=preload.worker_generation,
        request_id="inflight-claim",
    )
    service._run_dispatch()
    assert service._active is not None

    assert service.retire_runtime(
        "character_switch",
        worker_generation=preload.worker_generation,
        character_session_id="inflight-session",
    )

    assert cancellations == [
        TtsCharacterClaimCancellation(
            "inflight-claim",
            "runtime_retired:character_switch",
            "inflight-session",
        )
    ]
    wait_until(qapp, lambda: len(retired) == 1)
    assert service._process.state() == QProcess.ProcessState.NotRunning


def test_active_generation_retirement_waits_for_physical_writer_exit(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    _, claim = explicit_preload_and_claim(qapp, service)
    cancellations: list[TtsCancellation] = []
    physical: list[TtsAcceptedRequestIdentity] = []
    retired: list[TtsRuntimeRetired] = []
    service.generation_cancelled.connect(cancellations.append)
    service.request_physically_completed.connect(physical.append)
    service.runtime_retired.connect(retired.append)
    service.generate(
        "__slow__",
        reference_audio,
        request_id="retire-active-generation",
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )
    service._run_dispatch()
    assert service._active is not None
    obligation = next(iter(service._output_obligations.values()))
    assert obligation.writer_active

    assert service.retire_runtime(
        "character_switch",
        worker_generation=claim.worker_generation,
        character_session_id=claim.character_session_id,
    )

    assert len(cancellations) == 1
    assert cancellations[0].reason == "runtime_retired:character_switch"
    assert obligation.writer_active
    assert physical == []
    wait_until(qapp, lambda: len(retired) == 1)
    wait_until(qapp, lambda: len(physical) == 1)
    assert not obligation.writer_active
    assert physical[0] == cancellations[0].accepted_request


def test_manager_close_freezes_retirement_cohort_before_binding_callback(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "f5-close-a",
        "f5-close-a-claim",
        "f5-close-a-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    generation = session.worker_generation
    runtime = session.runtime_generation
    assert generation is not None
    assert runtime is not None
    assert service.prepared_voice_binding is not None

    cancellations: list[TtsCancellation] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_results: list[TtsPreloadResult] = []
    accepted_b = []
    cohort_snapshots: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    service.generation_cancelled.connect(cancellations.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_succeeded.connect(preload_results.append)

    def accept_b_during_invalidation(
        _event: TtsPreparedVoiceBindingInvalidated,
    ) -> None:
        transition = service._generation_transition
        assert transition is not None
        assert transition.retirement_frozen
        before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        accepted_b.append(
            service.preload_character_session(
                request_id="next-preload-b",
                character_session_id="session-b",
            )
        )
        after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        cohort_snapshots.append((before, after))

    service.prepared_voice_binding_invalidated.connect(
        accept_b_during_invalidation
    )
    service.generate(
        "__slow__",
        session.spec.neutral.reference_audio,
        session.spec.neutral.effective_settings(),
        request_id="old-a-generation",
        character_session_id=session.character_session_id,
        runtime_generation=runtime,
        worker_generation=generation,
    )
    service._run_dispatch()
    assert service._active is not None

    assert manager.close_session(session) is CloseRequestResult.ACCEPTED

    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [
        (("old-a-generation",), ("old-a-generation",))
    ]
    assert [event.request_id for event in cancellations] == ["old-a-generation"]
    assert cancellations[0].reason == "runtime_retired:character_switch"
    assert not any(
        event.request_id == "next-preload-b"
        and event.reason == "runtime_retired:character_switch"
        for event in preload_cancellations
    )
    assert not any(
        event.request_id == "next-preload-b" for event in preload_failures
    )
    assert any(
        request.request_id == "next-preload-b" for request in service._queue
    )
    assert service._preload_request_id == "next-preload-b"
    assert service.preload_state is TtsPreloadState.LOADING

    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == "next-preload-b" for result in preload_results
        ),
    )
    assert session.state is CharacterSessionState.CLOSED
    assert [event.request_id for event in cancellations] == ["old-a-generation"]
    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)


def test_protocol_failure_freezes_failure_cohort_before_binding_callback(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    _, claim = explicit_preload_and_claim(qapp, service)
    prepared: list[TtsPrepareResult] = []
    service.prepare_succeeded.connect(prepared.append)
    service.prepare_voice(
        reference_audio,
        request_id="f5-failure-prepare",
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )
    wait_for_signal_condition(service.prepare_succeeded, lambda: len(prepared) == 1)
    assert service.prepared_voice_binding is not None

    generation_failures: list[TtsFailure] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    preload_results: list[TtsPreloadResult] = []
    accepted_b = []
    cohort_snapshots: list[
        tuple[str | None, tuple[str, ...], tuple[str, ...]]
    ] = []
    service.generation_failed.connect(generation_failures.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.preload_succeeded.connect(preload_results.append)

    def accept_b_during_invalidation(
        _event: TtsPreparedVoiceBindingInvalidated,
    ) -> None:
        transition = service._generation_transition
        assert transition is not None
        before = tuple(request.request_id for request in transition.failure_cohort)
        accepted_b.append(
            service.preload_character_session(
                request_id="failure-next-preload-b",
                character_session_id="failure-session-b",
            )
        )
        after = tuple(request.request_id for request in transition.failure_cohort)
        cohort_snapshots.append((transition.failure_code, before, after))

    service.prepared_voice_binding_invalidated.connect(
        accept_b_during_invalidation
    )
    service.generate(
        "__slow__",
        reference_audio,
        request_id="failure-old-a-generation",
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )
    service._run_dispatch()
    assert service._active is not None

    service._protocol_failure("forced F5 cohort regression")

    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [
        (
            "protocol_error",
            ("failure-old-a-generation",),
            ("failure-old-a-generation",),
        )
    ]
    assert [event.request_id for event in generation_failures] == [
        "failure-old-a-generation"
    ]
    assert generation_failures[0].code == "protocol_error"
    assert not any(
        event.request_id == "failure-next-preload-b" for event in preload_failures
    )
    assert not any(
        event.request_id == "failure-next-preload-b"
        for event in preload_cancellations
    )
    assert any(
        request.request_id == "failure-next-preload-b"
        for request in service._queue
    )

    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == "failure-next-preload-b"
            for result in preload_results
        ),
    )
    assert [event.request_id for event in generation_failures] == [
        "failure-old-a-generation"
    ]
    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)


@pytest.mark.parametrize(
    ("failure_text", "failure_code"),
    [
        ("__runtime_unavailable__", "runtime_unavailable"),
        ("__stale_handle__", "stale_handle"),
    ],
)
@pytest.mark.parametrize(
    "subscriber_before_manager",
    [True, False],
    ids=["subscriber-before-manager", "manager-before-subscriber"],
)
def test_health_failure_freezes_generation_before_binding_callback(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_text: str,
    failure_code: str,
    subscriber_before_manager: bool,
) -> None:
    ordering = "before" if subscriber_before_manager else "after"
    case_id = f"f6-{failure_code.replace('_', '-')}-{ordering}"
    install_character_session_request_ids(
        monkeypatch,
        case_id,
        f"{case_id}-claim",
        f"{case_id}-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    accepted_b = []
    cohort_snapshots: list[
        tuple[
            str | None,
            tuple[str, ...],
            tuple[str, ...],
            tuple[str, ...],
            tuple[str, ...],
        ]
    ] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    preload_results: list[TtsPreloadResult] = []
    generation_failures: list[TtsFailure] = []
    generation_cancellations: list[TtsCancellation] = []
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.preload_succeeded.connect(preload_results.append)
    service.generation_failed.connect(generation_failures.append)
    service.generation_cancelled.connect(generation_cancellations.append)

    old_request_id = f"{case_id}-old-a"
    next_request_id = f"{case_id}-next-b"

    def accept_b_during_invalidation(
        _event: TtsPreparedVoiceBindingInvalidated,
    ) -> None:
        transition = service._generation_transition
        assert transition is not None
        assert transition.failure_frozen
        assert transition.retirement_frozen
        failure_before = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id=f"{case_id}-session-b",
            )
        )
        failure_after = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        cohort_snapshots.append(
            (
                transition.failure_code,
                failure_before,
                failure_after,
                retirement_before,
                retirement_after,
            )
        )

    if subscriber_before_manager:
        service.prepared_voice_binding_invalidated.connect(
            accept_b_during_invalidation
        )
    manager, profiles = make_real_character_manager(service, tmp_path)
    if not subscriber_before_manager:
        service.prepared_voice_binding_invalidated.connect(
            accept_b_during_invalidation
        )

    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    old_generation = session.worker_generation
    old_runtime = session.runtime_generation
    assert old_generation is not None
    assert old_runtime is not None

    service.generate(
        failure_text,
        session.spec.neutral.reference_audio,
        session.spec.neutral.effective_settings(),
        request_id=old_request_id,
        character_session_id=session.character_session_id,
        runtime_generation=old_runtime,
        worker_generation=old_generation,
    )

    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == next_request_id for result in preload_results
        ),
    )

    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [
        (
            failure_code,
            (old_request_id,),
            (old_request_id,),
            (old_request_id,),
            (old_request_id,),
        )
    ]
    assert [
        (event.request_id, event.code) for event in generation_failures
    ] == [(old_request_id, failure_code)]
    assert not any(
        event.request_id == old_request_id for event in generation_cancellations
    )
    assert not any(
        event.request_id == next_request_id for event in preload_failures
    )
    assert not any(
        event.request_id == next_request_id for event in preload_cancellations
    )
    replacement = next(
        result
        for result in preload_results
        if result.request_id == next_request_id
    )
    assert replacement.worker_generation is not None
    assert replacement.worker_generation != old_generation
    assert service._generation_transition is None

    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)


@pytest.mark.parametrize(
    "subscriber_before_manager",
    [True, False],
    ids=["subscriber-before-manager", "manager-before-subscriber"],
)
def test_claim_failure_fences_generation_before_failure_callbacks(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subscriber_before_manager: bool,
) -> None:
    ordering = "before" if subscriber_before_manager else "after"
    case_id = f"f8-claim-{ordering}"
    old_request_id = "claim-failure"
    next_request_id = f"{case_id}-next-b"
    install_character_session_request_ids(
        monkeypatch,
        f"{case_id}-preload",
        "failure",
    )
    service = service_factory(shutdown_timeout_ms=200)
    accepted_b: list[TtsPreloadAcceptance] = []
    cohort_snapshots: list[
        tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]
    ] = []
    claim_failures: list[TtsCharacterClaimFailure] = []
    claim_cancellations: list[TtsCharacterClaimCancellation] = []
    preload_results: list[TtsPreloadResult] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    retired: list[TtsRuntimeRetired] = []
    service.character_claim_failed.connect(claim_failures.append)
    service.character_claim_cancelled.connect(claim_cancellations.append)
    service.preload_succeeded.connect(preload_results.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.runtime_retired.connect(retired.append)

    def accept_b_during_claim_failure(failure: TtsCharacterClaimFailure) -> None:
        if failure.request_id != old_request_id:
            return
        transition = service._generation_transition
        assert transition is not None
        assert transition.failure_frozen
        assert transition.retirement_frozen
        failure_before = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id=f"{case_id}-session-b",
            )
        )
        failure_after = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        cohort_snapshots.append(
            (
                failure_before,
                failure_after,
                retirement_before,
                retirement_after,
            )
        )

    if subscriber_before_manager:
        service.character_claim_failed.connect(accept_b_during_claim_failure)
    manager, profiles = make_real_character_manager(service, tmp_path)
    if not subscriber_before_manager:
        service.character_claim_failed.connect(accept_b_during_claim_failure)
    stages: list[str] = []
    manager.session_event.connect(lambda event: stages.append(event.stage))

    session = manager.start_session(profiles["a"])
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == next_request_id for result in preload_results
        ),
    )

    assert session.state is CharacterSessionState.FAILED
    assert session.runtime_retirement_complete
    assert session.failure is not None
    assert session.failure.code == "invalid_character_voice"
    assert [(failure.request_id, failure.reason) for failure in claim_failures] == [
        (old_request_id, "character_finalize_failed")
    ]
    assert claim_cancellations == []
    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [
        (
            (old_request_id,),
            (old_request_id,),
            (old_request_id,),
            (old_request_id,),
        )
    ]
    assert not any(
        failure.request_id == next_request_id for failure in preload_failures
    )
    assert not any(
        event.request_id == next_request_id for event in preload_cancellations
    )
    replacement = next(
        result for result in preload_results if result.request_id == next_request_id
    )
    assert replacement.worker_generation is not None
    assert retired and replacement.worker_generation != retired[0].worker_generation
    assert stages.count("claim") == 1
    assert stages.count("session_failed") == 1
    assert service._generation_transition is None

    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)


@pytest.mark.parametrize(
    "subscriber_before_manager",
    [True, False],
    ids=["subscriber-before-manager", "manager-before-subscriber"],
)
def test_explicit_preload_capability_failure_fences_before_callbacks(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subscriber_before_manager: bool,
) -> None:
    ordering = "before" if subscriber_before_manager else "after"
    case_id = f"f8-capability-{ordering}"
    preload_token = f"{case_id}-missing-no-ref"
    old_request_id = f"preload-{preload_token}"
    next_request_id = f"{case_id}-next-b"
    install_character_session_request_ids(monkeypatch, preload_token)
    service = service_factory(shutdown_timeout_ms=200)
    accepted_b: list[TtsPreloadAcceptance] = []
    cohort_snapshots: list[
        tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]
    ] = []
    preload_results: list[TtsPreloadResult] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    retired: list[TtsRuntimeRetired] = []
    service.preload_succeeded.connect(preload_results.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.runtime_retired.connect(retired.append)

    def accept_b_during_preload_failure(failure: TtsPreloadFailure) -> None:
        if failure.request_id != old_request_id:
            return
        transition = service._generation_transition
        assert transition is not None
        assert transition.failure_frozen
        assert transition.retirement_frozen
        failure_before = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id=f"{case_id}-session-b",
            )
        )
        failure_after = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        cohort_snapshots.append(
            (
                failure_before,
                failure_after,
                retirement_before,
                retirement_after,
            )
        )

    if subscriber_before_manager:
        service.preload_failed.connect(accept_b_during_preload_failure)
    manager, profiles = make_real_character_manager(service, tmp_path)
    if not subscriber_before_manager:
        service.preload_failed.connect(accept_b_during_preload_failure)
    stages: list[str] = []
    manager.session_event.connect(lambda event: stages.append(event.stage))

    session = manager.start_session(profiles["a"])
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == next_request_id for result in preload_results
        ),
    )

    old_failures = [
        failure for failure in preload_failures if failure.request_id == old_request_id
    ]
    assert len(old_failures) == 1
    assert old_failures[0].code == "character_sessions_unsupported"
    assert old_failures[0].reason == "missing_no_ref_capability"
    assert session.state is CharacterSessionState.FAILED
    assert session.runtime_retirement_complete
    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [
        (
            (old_request_id,),
            (old_request_id,),
            (old_request_id,),
            (old_request_id,),
        )
    ]
    assert not any(
        failure.request_id == next_request_id for failure in preload_failures
    )
    assert not any(
        event.request_id == next_request_id for event in preload_cancellations
    )
    replacement = next(
        result for result in preload_results if result.request_id == next_request_id
    )
    assert replacement.worker_generation is not None
    assert retired and replacement.worker_generation != retired[0].worker_generation
    assert stages.count("preload") == 1
    assert stages.count("session_failed") == 1
    assert service._generation_transition is None

    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)


@pytest.mark.parametrize(
    "subscriber_before_manager",
    [True, False],
    ids=["subscriber-before-manager", "manager-before-subscriber"],
)
def test_explicit_preload_normal_failure_fences_before_callbacks(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subscriber_before_manager: bool,
) -> None:
    ordering = "before" if subscriber_before_manager else "after"
    case_id = f"r9-preload-error-{ordering}"
    preload_token = f"{case_id}-a"
    old_request_id = f"preload-{preload_token}"
    next_request_id = f"{case_id}-b"
    install_character_session_request_ids(monkeypatch, preload_token)
    service = service_factory(
        output_dir=tmp_path / "__preload_error__.wav",
        shutdown_timeout_ms=200,
    )
    accepted_b: list[TtsPreloadAcceptance] = []
    cohort_snapshots: list[
        tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]
    ] = []
    preload_results: list[TtsPreloadResult] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    retired: list[TtsRuntimeRetired] = []
    service.preload_succeeded.connect(preload_results.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.runtime_retired.connect(retired.append)

    def accept_b_during_preload_failure(failure: TtsPreloadFailure) -> None:
        if failure.request_id != old_request_id:
            return
        transition = service._generation_transition
        assert transition is not None
        assert transition.generation == failure.worker_generation == 1
        assert transition.failure_frozen
        assert transition.retirement_frozen
        failure_before = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        service._output_dir = tmp_path / f"{case_id}-replacement-output"
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id=f"{case_id}-session-b",
            )
        )
        failure_after = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        cohort_snapshots.append(
            (
                failure_before,
                failure_after,
                retirement_before,
                retirement_after,
            )
        )

    if subscriber_before_manager:
        service.preload_failed.connect(accept_b_during_preload_failure)
    manager, profiles = make_real_character_manager(service, tmp_path)
    if not subscriber_before_manager:
        service.preload_failed.connect(accept_b_during_preload_failure)

    session = manager.start_session(profiles["a"])
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == next_request_id for result in preload_results
        ),
    )

    old_failures = [
        failure for failure in preload_failures if failure.request_id == old_request_id
    ]
    assert len(old_failures) == 1
    assert old_failures[0].code == "model_load_failed"
    assert old_failures[0].retirement_required
    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [
        (
            (old_request_id,),
            (old_request_id,),
            (old_request_id,),
            (old_request_id,),
        )
    ]
    assert not any(
        failure.request_id == next_request_id for failure in preload_failures
    )
    assert not any(
        event.request_id == next_request_id for event in preload_cancellations
    )
    replacement = next(
        result for result in preload_results if result.request_id == next_request_id
    )
    assert replacement.worker_generation is not None
    assert replacement.worker_generation != old_failures[0].worker_generation
    assert session.state is CharacterSessionState.FAILED
    assert session.runtime_retirement_complete
    assert len(retired) == 1
    assert retired[0].worker_generation == old_failures[0].worker_generation
    assert service._generation_transition is None

    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)


def test_correlated_explicit_prepare_rejection_fences_before_failure_callback(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    _, claim = explicit_preload_and_claim(qapp, service)
    old_request_id = "f8-local-prepare-a"
    next_request_id = "f8-local-prepare-next-b"
    accepted_b: list[TtsPreloadAcceptance] = []
    prepare_failures: list[TtsPrepareFailure] = []
    preload_results: list[TtsPreloadResult] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    retired: list[TtsRuntimeRetired] = []
    cohort_snapshots: list[
        tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]
    ] = []
    service.prepare_failed.connect(prepare_failures.append)
    service.preload_succeeded.connect(preload_results.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.runtime_retired.connect(retired.append)

    def accept_b_during_prepare_failure(failure: TtsPrepareFailure) -> None:
        if failure.request_id != old_request_id:
            return
        transition = service._generation_transition
        assert transition is not None
        assert transition.failure_frozen
        assert transition.retirement_frozen
        failure_before = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id="f8-local-prepare-session-b",
            )
        )
        failure_after = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        cohort_snapshots.append(
            (
                failure_before,
                failure_after,
                retirement_before,
                retirement_after,
            )
        )

    service.prepare_failed.connect(accept_b_during_prepare_failure)
    service.prepare_voice(
        tmp_path / "missing-reference.wav",
        request_id=old_request_id,
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == next_request_id for result in preload_results
        ),
    )

    assert [(failure.request_id, failure.code) for failure in prepare_failures] == [
        (old_request_id, "missing_reference")
    ]
    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [((), (), (), ())]
    assert not any(
        failure.request_id == next_request_id for failure in preload_failures
    )
    assert not any(
        event.request_id == next_request_id for event in preload_cancellations
    )
    replacement = next(
        result for result in preload_results if result.request_id == next_request_id
    )
    assert replacement.worker_generation is not None
    assert replacement.worker_generation != claim.worker_generation
    assert len(retired) == 1
    assert retired[0].worker_generation == claim.worker_generation
    assert service._generation_transition is None

    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)


@pytest.mark.parametrize("close_api", ["targeted", "legacy"])
def test_session_closing_callback_observes_fenced_runtime_and_frozen_cohort(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    close_api: str,
) -> None:
    case_id = f"f8-close-{close_api}"
    install_character_session_request_ids(
        monkeypatch,
        case_id,
        f"{case_id}-claim",
        f"{case_id}-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    old_generation = session.worker_generation
    old_runtime = session.runtime_generation
    assert old_generation is not None
    assert old_runtime is not None

    old_request_id = f"{case_id}-old-a"
    next_request_id = f"{case_id}-next-b"
    cancellations: list[TtsCancellation] = []
    preload_results: list[TtsPreloadResult] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    retired: list[TtsRuntimeRetired] = []
    accepted_b: list[TtsPreloadAcceptance] = []
    cohort_snapshots: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    service.generation_cancelled.connect(cancellations.append)
    service.preload_succeeded.connect(preload_results.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.runtime_retired.connect(retired.append)

    def accept_b_during_session_closing(event) -> None:
        if (
            event.character_session_id != session.character_session_id
            or event.stage != "session_closing"
        ):
            return
        transition = service._generation_transition
        assert transition is not None
        assert transition.generation == old_generation
        assert transition.retirement_frozen
        assert transition.worker.lifecycle.value == "retiring"
        before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id=f"{case_id}-session-b",
            )
        )
        after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        cohort_snapshots.append((before, after))

    manager.session_event.connect(accept_b_during_session_closing)
    service.generate(
        "__slow__",
        session.spec.neutral.reference_audio,
        session.spec.neutral.effective_settings(),
        request_id=old_request_id,
        character_session_id=session.character_session_id,
        runtime_generation=old_runtime,
        worker_generation=old_generation,
    )
    service._run_dispatch()
    assert service._active is not None

    if close_api == "targeted":
        assert manager.close_session(session) is CloseRequestResult.ACCEPTED
    else:
        assert manager.close_current()
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == next_request_id for result in preload_results
        ),
    )

    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [
        ((old_request_id,), (old_request_id,))
    ]
    assert [event.request_id for event in cancellations] == [old_request_id]
    assert cancellations[0].reason == "runtime_retired:character_switch"
    assert not any(
        failure.request_id == next_request_id for failure in preload_failures
    )
    assert not any(
        event.request_id == next_request_id for event in preload_cancellations
    )
    replacement = next(
        result for result in preload_results if result.request_id == next_request_id
    )
    assert replacement.worker_generation is not None
    assert replacement.worker_generation != old_generation
    assert session.state is CharacterSessionState.CLOSED
    assert session.runtime_retirement_complete
    assert len(retired) == 1
    assert service._generation_transition is None

    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)


@pytest.mark.parametrize(
    "notification_stage",
    ["binding_invalidated", "session_closing"],
)
def test_no_ref_binding_invalidation_fences_before_session_callbacks(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    notification_stage: str,
) -> None:
    case_id = f"r9-no-ref-{notification_stage.replace('_', '-')}"
    install_character_session_request_ids(
        monkeypatch,
        f"{case_id}-a",
        f"{case_id}-claim",
        f"{case_id}-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    old_generation = session.worker_generation
    old_runtime = session.runtime_generation
    assert old_generation is not None
    assert old_runtime is not None

    invalidating_request_id = f"{case_id}-invalidate-a"
    next_request_id = f"{case_id}-next-b"
    generation_failures: list[TtsFailure] = []
    generation_cancellations: list[TtsCancellation] = []
    preload_results: list[TtsPreloadResult] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    retired: list[TtsRuntimeRetired] = []
    accepted_b: list[TtsPreloadAcceptance] = []
    cohort_snapshots: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
    service.generation_failed.connect(generation_failures.append)
    service.generation_cancelled.connect(generation_cancellations.append)
    service.preload_succeeded.connect(preload_results.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.runtime_retired.connect(retired.append)

    def accept_b_during_session_notification(event) -> None:
        if (
            event.character_session_id != session.character_session_id
            or event.stage != notification_stage
        ):
            return
        transition = service._generation_transition
        assert transition is not None
        assert transition.generation == old_generation
        assert transition.retirement_frozen
        assert transition.worker.lifecycle.value == "retiring"
        before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id=f"{case_id}-session-b",
            )
        )
        after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        cohort_snapshots.append((before, after))

    manager.session_event.connect(accept_b_during_session_notification)
    service.generate(
        "invalidate prepared binding with no_ref",
        request_id=invalidating_request_id,
        no_ref=True,
        character_session_id=session.character_session_id,
        runtime_generation=old_runtime,
        worker_generation=old_generation,
    )
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == next_request_id for result in preload_results
        ),
    )

    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [((), ())]
    assert [failure.request_id for failure in generation_failures] == [
        invalidating_request_id
    ]
    assert generation_failures[0].code == "character_session_mismatch"
    assert generation_cancellations == []
    assert not any(
        failure.request_id == next_request_id for failure in preload_failures
    )
    assert not any(
        event.request_id == next_request_id for event in preload_cancellations
    )
    replacement = next(
        result for result in preload_results if result.request_id == next_request_id
    )
    assert replacement.worker_generation is not None
    assert replacement.worker_generation != old_generation
    assert session.state is CharacterSessionState.FAILED
    assert session.runtime_retirement_complete
    assert len(retired) == 1
    assert retired[0].worker_generation == old_generation
    assert service._generation_transition is None

    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)


@pytest.mark.parametrize(
    "subscriber_before_manager",
    [True, False],
    ids=[
        "f10-a-subscriber-before-manager",
        "f10-b-manager-before-subscriber",
    ],
)
def test_no_ref_binding_invalidation_fences_before_external_callback(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subscriber_before_manager: bool,
) -> None:
    case_id = "f10-a" if subscriber_before_manager else "f10-b"
    install_character_session_request_ids(
        monkeypatch,
        case_id,
        f"{case_id}-claim",
        f"{case_id}-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    invalidating_request_id = f"{case_id}-invalidate-a"
    next_request_id = f"{case_id}-next-b"
    accepted_b: list[TtsPreloadAcceptance] = []
    callback_transitions: list[object] = []
    cohort_snapshots: list[
        tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]
    ] = []
    generation_failures: list[TtsFailure] = []
    generation_cancellations: list[TtsCancellation] = []
    preload_results: list[TtsPreloadResult] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    retired: list[TtsRuntimeRetired] = []
    session = None

    service.generation_failed.connect(generation_failures.append)
    service.generation_cancelled.connect(generation_cancellations.append)
    service.preload_succeeded.connect(preload_results.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.runtime_retired.connect(retired.append)

    def accept_b_during_invalidation(
        event: TtsPreparedVoiceBindingInvalidated,
    ) -> None:
        assert session is not None
        assert event.character_session_id == session.character_session_id
        transition = service._generation_transition
        assert transition is not None
        assert transition.generation == session.worker_generation
        assert transition.retirement_frozen
        assert transition.worker.lifecycle.value == "retiring"
        assert not service._owns_current_runtime(transition.worker)
        retirement = service._runtime_retirement
        assert retirement is not None
        assert retirement.worker_generation == session.worker_generation
        assert retirement.character_session_id == session.character_session_id
        failure_before = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        callback_transitions.append(transition)
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id=f"{case_id}-session-b",
            )
        )
        failure_after = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        cohort_snapshots.append(
            (
                failure_before,
                failure_after,
                retirement_before,
                retirement_after,
            )
        )

    if subscriber_before_manager:
        service.prepared_voice_binding_invalidated.connect(
            accept_b_during_invalidation
        )
    manager, profiles = make_real_character_manager(service, tmp_path)
    if not subscriber_before_manager:
        service.prepared_voice_binding_invalidated.connect(
            accept_b_during_invalidation
        )

    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    old_generation = session.worker_generation
    old_runtime = session.runtime_generation
    assert old_generation is not None
    assert old_runtime is not None

    service.generate(
        "invalidate prepared binding with no_ref",
        request_id=invalidating_request_id,
        no_ref=True,
        character_session_id=session.character_session_id,
        runtime_generation=old_runtime,
        worker_generation=old_generation,
    )

    assert len(callback_transitions) == 1
    assert service._generation_transition is callback_transitions[0]
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == next_request_id for result in preload_results
        ),
    )

    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [((), (), (), ())]
    assert [failure.request_id for failure in generation_failures] == [
        invalidating_request_id
    ]
    assert generation_failures[0].code == "character_session_mismatch"
    assert generation_cancellations == []
    assert not any(
        failure.request_id == next_request_id for failure in preload_failures
    )
    assert not any(
        event.request_id == next_request_id for event in preload_cancellations
    )
    replacement = next(
        result
        for result in preload_results
        if result.request_id == next_request_id
    )
    assert replacement.worker_generation is not None
    assert replacement.worker_generation != old_generation
    assert session.state is CharacterSessionState.FAILED
    assert session.runtime_retirement_complete
    assert len(retired) == 1
    assert retired[0].worker_generation == old_generation
    assert service._generation_transition is None

    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)


@pytest.mark.parametrize(
    "subscriber_before_manager",
    [True, False],
    ids=[
        "f11-a-subscriber-before-manager",
        "f11-b-manager-before-subscriber",
    ],
)
def test_initialization_prepare_cancellation_fences_before_external_callback(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subscriber_before_manager: bool,
) -> None:
    case_id = "f11-a" if subscriber_before_manager else "f11-b"
    prepare_request_id = "prepare-admission-barrier"
    next_request_id = f"{case_id}-next-b"
    install_character_session_request_ids(
        monkeypatch,
        case_id,
        f"{case_id}-claim",
        "admission-barrier",
    )
    service = service_factory(shutdown_timeout_ms=200)
    stderr: list[str] = []
    accepted_b: list[TtsPreloadAcceptance] = []
    callback_transitions: list[object] = []
    cohort_snapshots: list[
        tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]
    ] = []
    prepare_cancellations: list[TtsPrepareCancellation] = []
    preload_results: list[TtsPreloadResult] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    retired: list[TtsRuntimeRetired] = []
    session_events = []
    session = None

    service.stderr_received.connect(stderr.append)
    service.prepare_cancelled.connect(prepare_cancellations.append)
    service.preload_succeeded.connect(preload_results.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.runtime_retired.connect(retired.append)

    def accept_b_during_prepare_cancellation(
        event: TtsPrepareCancellation,
    ) -> None:
        assert session is not None
        assert event.request_id == prepare_request_id
        transition = service._generation_transition
        assert transition is not None
        assert transition.generation == session.worker_generation
        assert transition.failure_frozen
        assert transition.retirement_frozen
        assert transition.worker.lifecycle.value == "retiring"
        assert not service._owns_current_runtime(transition.worker)
        retirement = service._runtime_retirement
        assert retirement is not None
        assert retirement.worker_generation == session.worker_generation
        assert retirement.character_session_id == session.character_session_id
        failure_before = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        callback_transitions.append(transition)
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id=f"{case_id}-session-b",
            )
        )
        failure_after = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        cohort_snapshots.append(
            (
                failure_before,
                failure_after,
                retirement_before,
                retirement_after,
            )
        )

    if subscriber_before_manager:
        service.prepare_cancelled.connect(accept_b_during_prepare_cancellation)
    manager, profiles = make_real_character_manager(service, tmp_path)
    manager.session_event.connect(session_events.append)
    if not subscriber_before_manager:
        service.prepare_cancelled.connect(accept_b_during_prepare_cancellation)

    session = manager.start_session(profiles["a"])
    wait_for_signal_condition(
        service.stderr_received,
        lambda: (
            f'"id": "{prepare_request_id}"' in "".join(stderr)
            and service._active is not None
            and service._active.request_id == prepare_request_id
        ),
    )
    old_generation = session.worker_generation
    assert old_generation is not None

    assert service.cancel_prepare(prepare_request_id)
    assert len(callback_transitions) == 1
    assert service._generation_transition is callback_transitions[0]
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == next_request_id for result in preload_results
        ),
    )

    assert prepare_cancellations == [
        TtsPrepareCancellation(prepare_request_id, "prepare_cancelled")
    ]
    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [
        (
            (prepare_request_id,),
            (prepare_request_id,),
            (prepare_request_id,),
            (prepare_request_id,),
        )
    ]
    assert next_request_id not in {
        request_id
        for snapshot in cohort_snapshots[0]
        for request_id in snapshot
    }
    assert not any(
        event.request_id == next_request_id for event in preload_failures
    )
    assert not any(
        event.request_id == next_request_id for event in preload_cancellations
    )
    replacement = next(
        result
        for result in preload_results
        if result.request_id == next_request_id
    )
    assert replacement.worker_generation is not None
    assert replacement.worker_generation != old_generation
    assert session.state is CharacterSessionState.FAILED
    assert session.runtime_retirement_complete
    assert [event.stage for event in session_events].count(
        "neutral_prepare_failed"
    ) == 1
    assert [event.stage for event in session_events].count("session_failed") == 1
    assert len(retired) == 1
    assert retired[0].worker_generation == old_generation
    assert service._generation_transition is None


@pytest.mark.parametrize(
    "subscriber_before_manager",
    [True, False],
    ids=[
        "f11-c-subscriber-before-manager",
        "f11-d-manager-before-subscriber",
    ],
)
def test_non_equivalent_binding_replacement_preserves_retirement_responsibility(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subscriber_before_manager: bool,
) -> None:
    case_id = "f11-c" if subscriber_before_manager else "f11-d"
    install_character_session_request_ids(
        monkeypatch,
        case_id,
        f"{case_id}-claim",
        f"{case_id}-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    invalidating_request_id = f"{case_id}-invalidate-a"
    next_request_id = f"{case_id}-next-b"
    accepted_b: list[TtsPreloadAcceptance] = []
    callback_transitions: list[object] = []
    cohort_snapshots: list[
        tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]
    ] = []
    prepare_results: list[TtsPrepareResult] = []
    generation_failures: list[TtsFailure] = []
    generation_cancellations: list[TtsCancellation] = []
    preload_results: list[TtsPreloadResult] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    retired: list[TtsRuntimeRetired] = []
    session = None

    service.prepare_succeeded.connect(prepare_results.append)
    service.generation_failed.connect(generation_failures.append)
    service.generation_cancelled.connect(generation_cancellations.append)
    service.preload_succeeded.connect(preload_results.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.runtime_retired.connect(retired.append)

    def accept_b_during_invalidation(
        event: TtsPreparedVoiceBindingInvalidated,
    ) -> None:
        assert session is not None
        assert event.character_session_id == session.character_session_id
        transition = service._generation_transition
        assert transition is not None
        assert transition.generation == session.worker_generation
        assert transition.retirement_frozen
        assert transition.worker.lifecycle.value == "retiring"
        assert not service._owns_current_runtime(transition.worker)
        retirement = service._runtime_retirement
        assert retirement is not None
        assert retirement.worker_generation == session.worker_generation
        assert retirement.character_session_id == session.character_session_id
        failure_before = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        callback_transitions.append(transition)
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id=f"{case_id}-session-b",
            )
        )
        failure_after = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        cohort_snapshots.append(
            (
                failure_before,
                failure_after,
                retirement_before,
                retirement_after,
            )
        )

    if subscriber_before_manager:
        service.prepared_voice_binding_invalidated.connect(
            accept_b_during_invalidation
        )
    manager, profiles = make_real_character_manager(service, tmp_path)
    if not subscriber_before_manager:
        service.prepared_voice_binding_invalidated.connect(
            accept_b_during_invalidation
        )

    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    original = session.neutral_binding
    old_generation = session.worker_generation
    old_runtime = session.runtime_generation
    assert original is not None
    assert old_generation is not None
    assert old_runtime is not None

    session.spec.neutral.reference_audio.write_bytes(b"changed realization")
    replacement_prepare_id = f"{case_id}-replacement-prepare"
    service.prepare_voice(
        session.spec.neutral.reference_audio,
        session.spec.neutral.effective_settings(),
        request_id=replacement_prepare_id,
        character_session_id=session.character_session_id,
        runtime_generation=old_runtime,
        worker_generation=old_generation,
    )
    wait_for_signal_condition(
        service.prepare_succeeded,
        lambda: any(
            result.request_id == replacement_prepare_id for result in prepare_results
        ),
    )
    replacement_binding = service.prepared_voice_binding
    assert replacement_binding is not None
    assert replacement_binding != original
    assert replacement_binding.worker_generation == original.worker_generation
    assert replacement_binding.runtime_generation == original.runtime_generation
    assert replacement_binding.character_session_id == original.character_session_id
    assert not manager.session_readiness(session)

    service.generate(
        "invalidate replacement binding with no_ref",
        request_id=invalidating_request_id,
        no_ref=True,
        character_session_id=session.character_session_id,
        runtime_generation=old_runtime,
        worker_generation=old_generation,
    )

    assert len(callback_transitions) == 1
    assert service._generation_transition is callback_transitions[0]
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == next_request_id for result in preload_results
        ),
    )

    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [((), (), (), ())]
    assert [failure.request_id for failure in generation_failures] == [
        invalidating_request_id
    ]
    assert generation_failures[0].code == "character_session_mismatch"
    assert generation_cancellations == []
    assert not any(
        event.request_id == next_request_id for event in preload_failures
    )
    assert not any(
        event.request_id == next_request_id for event in preload_cancellations
    )
    replacement = next(
        result
        for result in preload_results
        if result.request_id == next_request_id
    )
    assert replacement.worker_generation is not None
    assert replacement.worker_generation != old_generation
    assert session.state is CharacterSessionState.FAILED
    assert session.runtime_retirement_complete
    assert len(retired) == 1
    assert retired[0].worker_generation == old_generation
    assert service._generation_transition is None


@pytest.mark.parametrize(
    "subscriber_before_manager",
    [True, False],
    ids=[
        "f7-a-subscriber-before-manager",
        "f7-b-manager-before-subscriber",
    ],
)
def test_success_runtime_mismatch_freezes_generation_before_binding_callback(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subscriber_before_manager: bool,
) -> None:
    case_id = "f7-a" if subscriber_before_manager else "f7-b"
    install_character_session_request_ids(
        monkeypatch,
        case_id,
        f"{case_id}-claim",
        f"{case_id}-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    old_request_id = f"{case_id}-old-a"
    next_request_id = f"{case_id}-next-b"
    accepted_b: list[TtsPreloadAcceptance] = []
    cohort_snapshots: list[
        tuple[
            tuple[str, ...],
            tuple[str, ...],
            tuple[str, ...],
            tuple[str, ...],
        ]
    ] = []
    generation_results: list[TtsGenerationResult] = []
    generation_failures: list[TtsFailure] = []
    generation_cancellations: list[TtsCancellation] = []
    preload_results: list[TtsPreloadResult] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    physical_completions: list[TtsAcceptedRequestIdentity] = []
    cleanup_results: list[bool] = []

    service.generation_failed.connect(generation_failures.append)
    service.generation_cancelled.connect(generation_cancellations.append)
    service.preload_succeeded.connect(preload_results.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.request_physically_completed.connect(physical_completions.append)

    def accept_success(result: TtsGenerationResult) -> None:
        generation_results.append(result)
        cleanup_results.append(
            service.discard_generated_output(
                result.request_id,
                reservation_key=result.reservation_key,
            )
        )

    service.generation_succeeded.connect(accept_success)

    def accept_b_during_invalidation(
        _event: TtsPreparedVoiceBindingInvalidated,
    ) -> None:
        transition = service._generation_transition
        assert transition is not None
        assert transition.failure_frozen
        assert transition.retirement_frozen
        failure_before = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id=f"{case_id}-session-b",
            )
        )
        failure_after = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        cohort_snapshots.append(
            (
                failure_before,
                failure_after,
                retirement_before,
                retirement_after,
            )
        )

    if subscriber_before_manager:
        service.prepared_voice_binding_invalidated.connect(
            accept_b_during_invalidation
        )
    manager, profiles = make_real_character_manager(service, tmp_path)
    if not subscriber_before_manager:
        service.prepared_voice_binding_invalidated.connect(
            accept_b_during_invalidation
        )

    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    old_generation = session.worker_generation
    old_runtime = session.runtime_generation
    assert old_generation is not None
    assert old_runtime is not None

    service.generate(
        "__success_runtime_generation_mismatch__",
        session.spec.neutral.reference_audio,
        session.spec.neutral.effective_settings(),
        request_id=old_request_id,
        character_session_id=session.character_session_id,
        runtime_generation=old_runtime,
        worker_generation=old_generation,
    )

    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == next_request_id for result in preload_results
        ),
    )

    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [
        (
            (old_request_id,),
            (old_request_id,),
            (old_request_id,),
            (old_request_id,),
        )
    ]
    assert [result.request_id for result in generation_results] == [old_request_id]
    assert generation_results[0].runtime_generation == "2" * 32
    assert cleanup_results == [True]
    assert generation_failures == []
    assert generation_cancellations == []
    assert not any(
        event.request_id == next_request_id for event in preload_failures
    )
    assert not any(
        event.request_id == next_request_id for event in preload_cancellations
    )
    replacement = next(
        result
        for result in preload_results
        if result.request_id == next_request_id
    )
    assert replacement.worker_generation is not None
    assert replacement.worker_generation != old_generation
    assert [
        event.request_id
        for event in physical_completions
        if event.request_id == old_request_id
    ] == [old_request_id]
    assert service.owned_wavs.get(old_request_id).delete_confirmed
    assert service._generation_transition is None

    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)


@pytest.mark.parametrize(
    "submitter_first",
    [True, False],
    ids=["submitter-before-output-owner", "output-owner-before-submitter"],
)
def test_no_ref_runtime_mismatch_fences_before_success_callbacks(
    qapp: QApplication,
    service_factory,
    submitter_first: bool,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    _, claim = explicit_preload_and_claim(qapp, service)
    old_request_id = (
        "f8-no-ref-submit-first"
        if submitter_first
        else "f8-no-ref-output-first"
    )
    next_request_id = f"{old_request_id}-next-b"
    generation_results: list[TtsGenerationResult] = []
    generation_failures: list[TtsFailure] = []
    generation_cancellations: list[TtsCancellation] = []
    preload_results: list[TtsPreloadResult] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    physical_completions: list[TtsAcceptedRequestIdentity] = []
    runtime_losses: list[TtsRuntimeLost] = []
    cleanup_results: list[bool] = []
    accepted_b: list[TtsPreloadAcceptance] = []
    cohort_snapshots: list[
        tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]
    ] = []
    service.generation_failed.connect(generation_failures.append)
    service.generation_cancelled.connect(generation_cancellations.append)
    service.preload_succeeded.connect(preload_results.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)
    service.request_physically_completed.connect(physical_completions.append)
    service.runtime_lost.connect(runtime_losses.append)

    def accept_b_during_success(result: TtsGenerationResult) -> None:
        if result.request_id != old_request_id:
            return
        transition = service._generation_transition
        assert transition is not None
        assert transition.failure_frozen
        assert transition.retirement_frozen
        assert transition.generation == claim.worker_generation
        failure_before = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id=f"{old_request_id}-session-b",
            )
        )
        failure_after = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        cohort_snapshots.append(
            (
                failure_before,
                failure_after,
                retirement_before,
                retirement_after,
            )
        )

    def settle_success_output(result: TtsGenerationResult) -> None:
        generation_results.append(result)
        cleanup_results.append(
            service.discard_generated_output(
                result.request_id,
                reservation_key=result.reservation_key,
            )
        )

    if submitter_first:
        service.generation_succeeded.connect(accept_b_during_success)
        service.generation_succeeded.connect(settle_success_output)
    else:
        service.generation_succeeded.connect(settle_success_output)
        service.generation_succeeded.connect(accept_b_during_success)

    service.generate(
        "__success_runtime_generation_mismatch__",
        request_id=old_request_id,
        no_ref=True,
        character_session_id=claim.character_session_id,
        runtime_generation=claim.runtime_generation,
        worker_generation=claim.worker_generation,
    )
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == next_request_id for result in preload_results
        ),
    )

    assert len(generation_results) == 1
    assert generation_results[0].request_id == old_request_id
    assert generation_results[0].runtime_generation == "2" * 32
    assert generation_results[0].prepared_voice_id is None
    assert generation_results[0].reference_revision is None
    assert cleanup_results == [True]
    assert generation_failures == []
    assert generation_cancellations == []
    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [
        (
            (old_request_id,),
            (old_request_id,),
            (old_request_id,),
            (old_request_id,),
        )
    ]
    assert not any(
        failure.request_id == next_request_id for failure in preload_failures
    )
    assert not any(
        event.request_id == next_request_id for event in preload_cancellations
    )
    replacement = next(
        result for result in preload_results if result.request_id == next_request_id
    )
    assert replacement.worker_generation is not None
    assert replacement.worker_generation != claim.worker_generation
    assert [event.physical_retirement_complete for event in runtime_losses] == [
        False,
        True,
    ]
    assert all(event.reason == "runtime_unavailable" for event in runtime_losses)
    assert [
        event.request_id
        for event in physical_completions
        if event.request_id == old_request_id
    ] == [old_request_id]
    assert service.owned_wavs.get(old_request_id).delete_confirmed
    assert service.prepared_voice_binding is None
    assert service._generation_transition is None

    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)


def test_prepare_runtime_mismatch_freezes_generation_before_success_callback(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "f7-prepare",
        "f7-prepare-claim",
        "wrong-runtime",
    )
    service = service_factory(shutdown_timeout_ms=200)
    next_request_id = "f7-prepare-next-b"
    accepted_b: list[TtsPreloadAcceptance] = []
    cohort_snapshots: list[
        tuple[
            tuple[str, ...],
            tuple[str, ...],
            tuple[str, ...],
            tuple[str, ...],
        ]
    ] = []
    prepare_results: list[TtsPrepareResult] = []
    prepare_failures: list[TtsPrepareFailure] = []
    prepare_cancellations: list[TtsPrepareCancellation] = []
    preload_results: list[TtsPreloadResult] = []
    preload_failures: list[TtsPreloadFailure] = []
    preload_cancellations: list[TtsPreloadCancellation] = []
    service.prepare_failed.connect(prepare_failures.append)
    service.prepare_cancelled.connect(prepare_cancellations.append)
    service.preload_succeeded.connect(preload_results.append)
    service.preload_failed.connect(preload_failures.append)
    service.preload_cancelled.connect(preload_cancellations.append)

    def accept_b_during_prepare_success(result: TtsPrepareResult) -> None:
        prepare_results.append(result)
        if result.request_id != "prepare-wrong-runtime":
            return
        transition = service._generation_transition
        assert transition is not None
        assert transition.failure_frozen
        assert transition.retirement_frozen
        failure_before = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id="f7-prepare-session-b",
            )
        )
        failure_after = tuple(
            request.request_id for request in transition.failure_cohort
        )
        retirement_after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        cohort_snapshots.append(
            (
                failure_before,
                failure_after,
                retirement_before,
                retirement_after,
            )
        )

    # This subscriber intentionally runs before CharacterSessionManager.
    service.prepare_succeeded.connect(accept_b_during_prepare_success)
    manager, profiles = make_real_character_manager(service, tmp_path)
    session = manager.start_session(profiles["a"])

    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == next_request_id for result in preload_results
        ),
    )

    assert session.state is CharacterSessionState.FAILED
    assert session.failure is not None
    assert session.failure.code == "invalid_prepare_completion"
    assert [result.request_id for result in prepare_results] == [
        "prepare-wrong-runtime"
    ]
    assert prepare_results[0].runtime_generation == "2" * 32
    assert prepare_results[0].binding is None
    assert prepare_failures == []
    assert prepare_cancellations == []
    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert cohort_snapshots == [
        (
            ("prepare-wrong-runtime",),
            ("prepare-wrong-runtime",),
            ("prepare-wrong-runtime",),
            ("prepare-wrong-runtime",),
        )
    ]
    assert not any(
        event.request_id == next_request_id for event in preload_failures
    )
    assert not any(
        event.request_id == next_request_id for event in preload_cancellations
    )
    replacement = next(
        result
        for result in preload_results
        if result.request_id == next_request_id
    )
    assert replacement.worker_generation is not None
    assert replacement.worker_generation != 1
    assert service._generation_transition is None

    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)


def test_manager_real_tts_preload_close_retires_before_fresh_next_session(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "blocked",
        "next",
        "next-claim",
        "next-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    stderr: list[str] = []
    starts: list[int] = []
    retired: list[TtsRuntimeRetired] = []
    service.stderr_received.connect(stderr.append)
    service.process_started.connect(lambda: starts.append(service.worker_generation))
    service.runtime_retired.connect(retired.append)

    first = manager.start_session(profiles["a"])
    assert first.worker_generation == 1
    wait_for_signal_condition(
        service.stderr_received,
        lambda: '"id": "preload-blocked"' in "".join(stderr),
    )

    assert manager.close_current()
    assert first.state is CharacterSessionState.CLOSING
    assert not first.can_accept_speech
    wait_for_signal_condition(service.runtime_retired, lambda: len(retired) == 1)

    assert first.state is CharacterSessionState.CLOSED
    assert not service.is_running
    second = manager.start_session(profiles["b"])
    wait_for_session_state(manager, second, CharacterSessionState.ACTIVE)

    assert second.worker_generation == 2
    assert second.character_session_id != first.character_session_id
    assert starts == [1, 2]
    assert '"id": "preload-next"' in "".join(stderr)
    assert manager.can_accept_speech


def test_manager_real_tts_retired_generation_never_owns_next_preload(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "first",
        "first-claim",
        "first-prepare",
        "blocked",
        "third",
        "third-claim",
        "third-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    stderr: list[str] = []
    starts: list[int] = []
    retired: list[TtsRuntimeRetired] = []
    service.stderr_received.connect(stderr.append)
    service.process_started.connect(lambda: starts.append(service.worker_generation))
    service.runtime_retired.connect(retired.append)

    first = manager.start_session(profiles["a"])
    wait_for_session_state(manager, first, CharacterSessionState.ACTIVE)
    first_generation = first.worker_generation
    assert first_generation == 1
    assert manager.close_current()
    wait_for_signal_condition(service.runtime_retired, lambda: len(retired) == 1)
    assert first.state is CharacterSessionState.CLOSED
    assert not service.is_running
    assert service._current_worker is not None
    assert service._current_worker.lifecycle.value == "retired"

    second = manager.start_session(profiles["b"])
    assert second.state is CharacterSessionState.INITIALIZING
    assert second.worker_generation == 2
    assert second.worker_generation != first_generation
    assert second.preload_attempt_id == "preload-blocked"
    wait_for_signal_condition(
        service.stderr_received,
        lambda: '"id": "preload-blocked"' in "".join(stderr),
    )

    assert manager.close_current()
    assert second.state is CharacterSessionState.CLOSING
    assert second.worker_generation == 2
    wait_for_signal_condition(service.runtime_retired, lambda: len(retired) == 2)
    assert retired[-1].worker_generation == 2
    assert second.state is CharacterSessionState.CLOSED
    assert not service.is_running
    assert all(
        process.state() == QProcess.ProcessState.NotRunning
        for process in service.findChildren(QProcess)
    )

    third = manager.start_session(profiles["a"])
    wait_for_session_state(manager, third, CharacterSessionState.ACTIVE)
    assert third.worker_generation == 3
    assert third.character_session_id not in {
        first.character_session_id,
        second.character_session_id,
    }
    assert starts == [1, 2, 3]


def test_manager_real_tts_sync_loading_close_cancels_owned_start_before_spawn(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "sync-close",
        "after-close",
        "after-close-claim",
        "after-close-prepare",
    )
    service = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    snapshots: list[
        tuple[
            CharacterSessionState,
            str | None,
            CharacterPreloadAttemptPhase | None,
            int | None,
            bool,
        ]
    ] = []
    closed_loading = False

    def close_during_loading(state: TtsPreloadState) -> None:
        nonlocal closed_loading
        if state is not TtsPreloadState.LOADING or closed_loading:
            return
        closed_loading = True
        session = manager.current_session
        assert session is not None
        assert manager.close_current()
        snapshots.append(
            (
                session.state,
                session.preload_attempt_id,
                session.preload_attempt_phase,
                session.worker_generation,
                service.is_running,
            )
        )

    service.preload_state_changed.connect(close_during_loading)
    first = manager.start_session(profiles["a"])

    assert snapshots == [
        (
            CharacterSessionState.CLOSING,
            "preload-sync-close",
            CharacterPreloadAttemptPhase.SUBMITTING,
            None,
            False,
        )
    ]
    assert first.state is CharacterSessionState.CLOSED
    assert first.preload_attempt_id is None
    assert first.preload_attempt_phase is None
    assert service.worker_generation == 0
    wait_for_session_state(manager, first, CharacterSessionState.CLOSED)
    assert first.worker_generation is None
    assert first.preload_attempt_id is None
    assert first.preload_attempt_phase is None
    assert service._current_worker is None
    assert not service.is_running

    second = manager.start_session(profiles["b"])
    wait_for_session_state(manager, second, CharacterSessionState.ACTIVE)
    assert second.worker_generation == 1
    assert manager.can_accept_speech


def test_manager_real_tts_sync_loading_shutdown_never_spawns_worker(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(monkeypatch, "sync-shutdown")
    service = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    shutdown_states: list[tuple[bool, int, bool]] = []

    def shutdown_during_loading(state: TtsPreloadState) -> None:
        if state is not TtsPreloadState.LOADING or shutdown_states:
            return
        service.shutdown()
        shutdown_states.append(
            (service.is_closing, service.worker_generation, service.is_running)
        )

    service.preload_state_changed.connect(shutdown_during_loading)
    session = manager.start_session(profiles["a"])

    assert shutdown_states == [(True, 0, False)]
    assert session.state is CharacterSessionState.FAILED
    assert not manager.can_accept_speech
    assert service._current_worker is None
    assert service.is_quiescent()
    assert all(
        process.state() == QProcess.ProcessState.NotRunning
        for process in service.findChildren(QProcess)
    )


def test_manager_real_tts_shutdown_from_reserved_preload_never_submits_work(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(monkeypatch, "reserved-shutdown")
    service = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    submissions: list[dict[str, str]] = []
    original_preload = service.preload_character_session

    def record_preload(**kwargs: str):
        submissions.append(dict(kwargs))
        return original_preload(**kwargs)

    monkeypatch.setattr(service, "preload_character_session", record_preload)

    def shutdown_from_reservation(event) -> None:
        if event.stage != "base_preload_started":
            return
        session = manager.current_session
        assert session is not None
        assert (
            session.preload_attempt_phase
            is CharacterPreloadAttemptPhase.RESERVED
        )
        service.close_admission()
        service.shutdown()

    manager.session_event.connect(shutdown_from_reservation)
    session = manager.start_session(profiles["a"])

    assert submissions == []
    assert session.state is CharacterSessionState.FAILED
    assert session.preload_attempt_id is None
    assert session.preload_attempt_phase is None
    assert session.pending_preload_request_id is None
    assert session.worker_generation is None
    assert not session.can_accept_speech
    assert not manager.can_accept_speech
    assert service.worker_generation == 0
    assert service._current_worker is None
    assert service._queue == deque()
    assert service._accepted_requests == {}
    assert service._active is None
    assert service._process.state() == QProcess.ProcessState.NotRunning
    assert service.is_quiescent()


def test_manager_real_tts_shutdown_during_preload_never_starts_fresh_worker(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(monkeypatch, "blocked", "after-shutdown")
    service = service_factory(shutdown_timeout_ms=100)
    manager, profiles = make_real_character_manager(service, tmp_path)
    stderr: list[str] = []
    starts: list[int] = []
    shutdowns: list[bool] = []
    service.stderr_received.connect(stderr.append)
    service.process_started.connect(lambda: starts.append(service.worker_generation))
    service.shutdown_finished.connect(lambda: shutdowns.append(True))

    first = manager.start_session(profiles["a"])
    wait_for_signal_condition(
        service.stderr_received,
        lambda: '"id": "preload-blocked"' in "".join(stderr),
    )
    service.shutdown()
    wait_for_signal_condition(
        service.shutdown_finished,
        lambda: shutdowns == [True] and service.is_quiescent(),
    )

    assert first.state is CharacterSessionState.FAILED
    second = manager.start_session(profiles["b"])
    assert second.state is CharacterSessionState.FAILED
    assert starts == [1]
    assert service.worker_generation == 1
    assert not service.accepts_new_requests


@pytest.mark.parametrize(
    "trigger_stage",
    [
        "base_preload_completed",
        "character_claim_locked",
        "neutral_prepare_completed",
        "session_active",
    ],
)
def test_manager_real_tts_shutdown_is_a_final_activation_barrier(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trigger_stage: str,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "shutdown-barrier",
        "shutdown-barrier-claim",
        "shutdown-barrier-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    stderr: list[str] = []
    starts: list[int] = []
    shutdown_snapshots: list[tuple[CharacterSessionState, bool, bool]] = []
    stages: list[str] = []
    binding_before_shutdown: list[PreparedVoiceBinding] = []
    service.stderr_received.connect(stderr.append)
    service.process_started.connect(lambda: starts.append(service.worker_generation))

    def shutdown_during_manager_notification(event) -> None:
        stages.append(event.stage)
        if event.stage != trigger_stage or shutdown_snapshots:
            return
        session = manager.current_session
        assert session is not None
        if event.stage == "neutral_prepare_completed":
            binding = service.prepared_voice_binding
            assert binding is not None
            binding_before_shutdown.append(binding)
        service.shutdown()
        shutdown_snapshots.append(
            (session.state, service.is_closing, service.accepts_new_requests)
        )

    manager.session_event.connect(shutdown_during_manager_notification)
    session = manager.start_session(profiles["a"])

    wait_for_signal_condition(manager.session_event, lambda: bool(shutdown_snapshots))
    assert shutdown_snapshots[0][1:] == (True, False)
    assert session.state is not CharacterSessionState.ACTIVE
    assert not manager.can_accept_speech
    if trigger_stage != "session_active":
        assert "session_active" not in stages
    if binding_before_shutdown:
        stale_binding = binding_before_shutdown[0]
        service.prepare_succeeded.emit(
            TtsPrepareResult(
                request_id="prepare-shutdown-barrier-prepare",
                prepared_voice_id=stale_binding.prepared_voice_id,
                runtime_generation=stale_binding.runtime_generation,
                reference_revision=stale_binding.reference_revision,
                cache_hit=False,
                binding=stale_binding,
                worker_generation=stale_binding.worker_generation,
                character_session_id=stale_binding.character_session_id,
            )
        )
        assert session.state is not CharacterSessionState.ACTIVE
        assert not manager.can_accept_speech

    wait_for_session_state(manager, session, CharacterSessionState.FAILED)
    wait_until(qapp, service.is_quiescent)
    payloads = dispatched_payloads(stderr)
    assert starts == [1]
    assert service.worker_generation == 1
    assert not service.accepts_new_requests
    assert not manager.can_accept_speech
    if trigger_stage == "base_preload_completed":
        assert not any(item.get("type") == "claim_character" for item in payloads)
    if trigger_stage in {"base_preload_completed", "character_claim_locked"}:
        assert not any(item.get("type") == "prepare_voice" for item in payloads)


def test_manager_real_tts_active_session_closes_gate_when_shutdown_starts(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "active-shutdown",
        "active-shutdown-claim",
        "active-shutdown-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)

    service.shutdown()

    assert service.is_closing
    assert session.state is CharacterSessionState.CLOSING
    assert session.neutral_binding is None
    assert not manager.can_accept_speech
    wait_for_session_state(manager, session, CharacterSessionState.FAILED)
    wait_until(qapp, service.is_quiescent)


def test_manager_real_tts_close_admission_is_immediate_idempotent_logical_barrier(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "admission-active",
        "admission-active-claim",
        "admission-active-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    stderr: list[str] = []
    failures: list[TtsFailure] = []
    retired: list[TtsRuntimeRetired] = []
    shutdowns: list[bool] = []
    admission_snapshots: list[tuple[bool, CharacterSessionState, bool]] = []
    stages: list[str] = []
    service.stderr_received.connect(stderr.append)
    service.generation_failed.connect(failures.append)
    service.runtime_retired.connect(retired.append)
    service.shutdown_started.connect(lambda: shutdowns.append(True))
    manager.session_event.connect(lambda event: stages.append(event.stage))

    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    generation = session.worker_generation
    runtime = session.runtime_generation
    binding = session.neutral_binding
    assert generation is not None
    assert runtime is not None
    assert binding is not None
    assert manager.can_accept_speech
    assert service.is_running

    service.admission_closed.connect(
        lambda: admission_snapshots.append(
            (
                service.accepts_new_requests,
                session.state,
                manager.can_accept_speech,
            )
        )
    )
    service.close_admission()

    assert admission_snapshots == [
        (False, CharacterSessionState.CLOSING, False)
    ]
    assert session.neutral_binding is None
    assert session.worker_generation == generation
    assert session.runtime_generation == runtime
    assert service.worker_generation == generation
    assert service.prepared_voice_binding == binding
    assert service.is_running
    assert not service.is_closing
    assert not service.runtime_retirement_in_progress
    assert retired == []

    service.generate(
        "must not dispatch",
        session.spec.neutral.reference_audio,
        session.spec.neutral.effective_settings(),
        request_id="after-admission-close",
        character_session_id=session.character_session_id,
        runtime_generation=runtime,
        worker_generation=generation,
    )

    assert failures[-1].request_id == "after-admission-close"
    assert failures[-1].code == "service_shutting_down"
    assert dispatched_request_counts(stderr)["after-admission-close"] == 0

    service.close_admission()

    assert len(admission_snapshots) == 1
    assert stages.count("service_shutting_down") == 1
    assert stages.count("session_closing") == 1
    assert retired == []
    assert not service.runtime_retirement_in_progress

    service.shutdown()
    wait_for_session_state(manager, session, CharacterSessionState.FAILED)
    wait_until(qapp, service.is_quiescent)

    assert shutdowns == [True]
    assert retired == []
    assert not service.is_running
    assert not manager.can_accept_speech


def test_manager_real_tts_initializing_cannot_activate_after_admission_close(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "admission-initializing",
        "admission-initializing-claim",
        "admission-barrier",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    stderr: list[str] = []
    prepare_results: list[TtsPrepareResult] = []
    retired: list[TtsRuntimeRetired] = []
    shutdowns: list[bool] = []
    service.stderr_received.connect(stderr.append)
    service.prepare_succeeded.connect(prepare_results.append)
    service.runtime_retired.connect(retired.append)
    service.shutdown_started.connect(lambda: shutdowns.append(True))

    session = manager.start_session(profiles["a"])
    wait_for_signal_condition(
        service.stderr_received,
        lambda: '"id": "prepare-admission-barrier"' in "".join(stderr),
    )
    assert session.state is CharacterSessionState.INITIALIZING

    service.close_admission()

    assert session.state is CharacterSessionState.CLOSING
    assert not manager.can_accept_speech
    assert service.is_running
    assert retired == []
    wait_for_signal_condition(
        service.prepare_succeeded,
        lambda: len(prepare_results) == 1,
    )

    assert session.state is CharacterSessionState.CLOSING
    assert session.neutral_binding is None
    assert not manager.can_accept_speech
    assert retired == []

    service.shutdown()
    wait_for_session_state(manager, session, CharacterSessionState.FAILED)
    wait_until(qapp, service.is_quiescent)

    assert shutdowns == [True]
    assert retired == []
    assert not service.is_running


@pytest.mark.parametrize(
    ("missing_marker", "missing_capability"),
    [
        ("missing-character-sessions", "character_sessions"),
        ("missing-prepared-voice-handles", "prepared_voice_handles"),
        ("missing-no-ref", "no_ref"),
    ],
)
def test_manager_real_tts_rejects_incomplete_explicit_capabilities_and_retries_fresh(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_marker: str,
    missing_capability: str,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        missing_marker,
        "capability-retry",
        "capability-retry-claim",
        "capability-retry-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    stderr: list[str] = []
    retired: list[TtsRuntimeRetired] = []
    starts: list[int] = []
    service.stderr_received.connect(stderr.append)
    service.runtime_retired.connect(retired.append)
    service.process_started.connect(lambda: starts.append(service.worker_generation))

    incompatible = manager.start_session(profiles["a"])
    wait_for_session_state(manager, incompatible, CharacterSessionState.FAILED)

    first_payloads = dispatched_payloads(stderr)
    assert incompatible.failure is not None
    assert incompatible.failure.code == "character_sessions_unsupported"
    assert incompatible.failure.reason == f"missing_{missing_capability}_capability"
    assert incompatible.neutral_binding is None
    assert not incompatible.can_accept_speech
    assert not manager.can_accept_speech
    assert len(retired) == 1
    assert retired[0].worker_generation == 1
    assert not any(item.get("type") == "claim_character" for item in first_payloads)
    assert not any(item.get("type") == "prepare_voice" for item in first_payloads)
    assert not service.is_running

    retry = manager.start_session(profiles["a"])
    wait_for_session_state(manager, retry, CharacterSessionState.ACTIVE)

    assert retry.character_session_id != incompatible.character_session_id
    assert retry.worker_generation == 2
    assert starts == [1, 2]
    assert REQUIRED_CHARACTER_SESSION_CAPABILITIES <= service.capabilities
    assert service.prepared_voice_binding == retry.neutral_binding
    assert manager.can_accept_speech


def test_manager_real_tts_stale_handle_binding_loss_closes_gate_and_retires(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "stale-handle",
        "stale-handle-claim",
        "stale-handle-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    stderr: list[str] = []
    failures: list[TtsFailure] = []
    retired: list[TtsRuntimeRetired] = []
    invalidations: list[TtsPreparedVoiceBindingInvalidated] = []
    health_snapshots: list[tuple[CharacterSessionState, bool, bool, bool]] = []
    service.stderr_received.connect(stderr.append)
    service.generation_failed.connect(failures.append)
    service.runtime_retired.connect(retired.append)

    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    generation = session.worker_generation
    runtime = session.runtime_generation
    session_id = session.character_session_id
    assert generation is not None
    assert runtime is not None

    def observe_invalidation(event: TtsPreparedVoiceBindingInvalidated) -> None:
        invalidations.append(event)
        health_snapshots.append(
            (
                session.state,
                manager.can_accept_speech,
                session.neutral_binding is None,
                service.prepared_voice_binding is None,
            )
        )
        assert manager.close_current()

    service.prepared_voice_binding_invalidated.connect(observe_invalidation)
    service.generate(
        "__stale_handle__",
        session.spec.neutral.reference_audio,
        session.spec.neutral.effective_settings(),
        request_id="active-stale-handle",
        character_session_id=session_id,
        runtime_generation=runtime,
        worker_generation=generation,
    )
    wait_for_signal_condition(service.generation_failed, lambda: len(failures) == 1)

    assert failures[0].code == "stale_handle"
    assert dispatched_request_counts(stderr)["active-stale-handle"] == 1
    assert invalidations == [
        TtsPreparedVoiceBindingInvalidated(
            worker_generation=generation,
            runtime_generation=runtime,
            character_session_id=session_id,
            reason="worker rejected prepared voice handle",
        )
    ]
    assert health_snapshots == [
        (CharacterSessionState.CLOSING, False, True, True)
    ]
    assert session.failure is not None
    assert session.failure.code == "binding_unavailable"
    assert not manager.can_accept_speech

    wait_for_signal_condition(service.runtime_retired, lambda: len(retired) == 1)
    assert session.state is CharacterSessionState.FAILED
    assert session.worker_generation is None
    assert service.prepared_voice_binding is None
    assert not service.is_running


def test_manager_real_tts_no_ref_binding_loss_matches_session_health(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "no-ref-health",
        "no-ref-health-claim",
        "no-ref-health-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    invalidations: list[TtsPreparedVoiceBindingInvalidated] = []
    service.prepared_voice_binding_invalidated.connect(invalidations.append)
    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)
    generation = session.worker_generation
    runtime = session.runtime_generation
    assert generation is not None
    assert runtime is not None

    service.generate(
        "unconditioned",
        request_id="active-no-ref",
        no_ref=True,
        character_session_id=session.character_session_id,
        runtime_generation=runtime,
        worker_generation=generation,
    )

    assert len(invalidations) == 1
    assert invalidations[0].reason == "voice configuration changed"
    assert service.prepared_voice_binding is None
    assert session.neutral_binding is None
    assert session.state is CharacterSessionState.CLOSING
    assert not manager.can_accept_speech
    service.shutdown()
    assert session.state is CharacterSessionState.CLOSING
    assert not manager.can_accept_speech
    wait_for_session_state(manager, session, CharacterSessionState.FAILED)
    wait_until(qapp, service.is_quiescent)
    assert session.state is CharacterSessionState.FAILED
    assert not service.is_running


def test_manager_real_tts_old_binding_invalidation_cannot_affect_new_session(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "old-binding",
        "old-binding-claim",
        "old-binding-prepare",
        "new-binding",
        "new-binding-claim",
        "new-binding-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    retired: list[TtsRuntimeRetired] = []
    service.runtime_retired.connect(retired.append)
    first = manager.start_session(profiles["a"])
    wait_for_session_state(manager, first, CharacterSessionState.ACTIVE)
    old_event = TtsPreparedVoiceBindingInvalidated(
        worker_generation=first.worker_generation or 1,
        runtime_generation=first.runtime_generation or "",
        character_session_id=first.character_session_id,
        reason="delayed old invalidation",
    )
    assert manager.close_current()
    wait_for_signal_condition(service.runtime_retired, lambda: len(retired) == 1)

    second = manager.start_session(profiles["b"])
    wait_for_session_state(manager, second, CharacterSessionState.ACTIVE)
    current_binding = second.neutral_binding
    service.prepared_voice_binding_invalidated.emit(old_event)

    assert second.state is CharacterSessionState.ACTIVE
    assert second.neutral_binding is current_binding
    assert service.prepared_voice_binding is current_binding
    assert manager.can_accept_speech


def test_manager_real_tts_current_worker_loss_closes_gate_and_retry_is_fresh(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "first",
        "first-claim",
        "first-prepare",
        "retry",
        "retry-claim",
        "retry-prepare",
    )
    service = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    starts: list[int] = []
    service.process_started.connect(lambda: starts.append(service.worker_generation))
    first = manager.start_session(profiles["a"])
    wait_for_session_state(manager, first, CharacterSessionState.ACTIVE)
    first_generation = first.worker_generation
    first_runtime = first.runtime_generation
    first_session_id = first.character_session_id
    assert first_generation == 1

    service._process.kill()
    wait_for_session_state(manager, first, CharacterSessionState.FAILED)

    assert not manager.can_accept_speech
    assert first.neutral_binding is None
    second = manager.start_session(profiles["a"])
    wait_for_session_state(manager, second, CharacterSessionState.ACTIVE)
    assert second.character_session_id != first_session_id
    assert second.worker_generation == 2
    assert starts == [1, 2]

    service.runtime_lost.emit(
        TtsRuntimeLost(
            worker_generation=first_generation,
            runtime_generation=first_runtime,
            character_session_id=first_session_id,
            reason="late_old_worker_exit",
        )
    )
    assert second.state is CharacterSessionState.ACTIVE
    assert manager.can_accept_speech


def test_manager_real_tts_runtime_unavailable_retires_owned_worker_and_isolates_retry(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "runtime-loss",
        "runtime-loss-claim",
        "runtime-loss-prepare",
        "retry",
        "retry-claim",
        "retry-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    manager, profiles = make_real_character_manager(service, tmp_path)
    losses: list[TtsRuntimeLost] = []
    retired: list[TtsRuntimeRetired] = []
    health_snapshots: list[
        tuple[CharacterSessionState, bool, bool, str | None, str | None, bool]
    ] = []
    service.runtime_retired.connect(retired.append)

    first = manager.start_session(profiles["a"])
    wait_for_session_state(manager, first, CharacterSessionState.ACTIVE)
    first_generation = first.worker_generation
    first_runtime = first.runtime_generation
    first_session_id = first.character_session_id
    assert first_generation == 1
    assert first_runtime is not None
    assert service.prepared_voice_binding is not None

    def observe_runtime_loss(event: TtsRuntimeLost) -> None:
        losses.append(event)
        health_snapshots.append(
            (
                first.state,
                manager.can_accept_speech,
                first.neutral_binding is None,
                first.runtime_generation,
                service.runtime_generation,
                service.runtime_retirement_in_progress,
            )
        )

    service.runtime_lost.connect(observe_runtime_loss)
    service.generate(
        "__runtime_unavailable__",
        first.spec.neutral.reference_audio,
        first.spec.neutral.effective_settings(),
        request_id="active-runtime-unavailable",
        character_session_id=first_session_id,
        runtime_generation=first_runtime,
        worker_generation=first_generation,
    )
    wait_for_signal_condition(service.runtime_lost, lambda: len(losses) == 1)

    assert losses == [
        TtsRuntimeLost(
            worker_generation=first_generation,
            runtime_generation=first_runtime,
            character_session_id=first_session_id,
            reason="runtime_unavailable",
            physical_retirement_complete=False,
        )
    ]
    assert health_snapshots == [
        (
            CharacterSessionState.CLOSING,
            False,
            True,
            None,
            None,
            True,
        )
    ]
    assert first.worker_generation == first_generation
    assert first.failure is not None
    assert first.failure.code == "runtime_unavailable"
    assert service.prepared_voice_binding is None
    assert manager.close_current()
    service.runtime_lost.emit(losses[0])
    assert first.state is CharacterSessionState.CLOSING

    wait_for_signal_condition(service.runtime_retired, lambda: len(retired) == 1)
    assert retired[0].worker_generation == first_generation
    assert first.state is CharacterSessionState.FAILED
    assert first.worker_generation is None
    assert first.runtime_generation is None
    assert first.neutral_binding is None
    assert not service.is_running
    assert service.runtime_generation is None
    assert service.prepared_voice_binding is None

    second = manager.start_session(profiles["a"])
    wait_for_session_state(manager, second, CharacterSessionState.ACTIVE)
    second_binding = second.neutral_binding
    assert second.character_session_id != first_session_id
    assert second.worker_generation == 2
    assert second.runtime_generation is not None
    assert manager.can_accept_speech

    service.runtime_lost.emit(losses[0])
    service.runtime_lost.emit(
        TtsRuntimeLost(
            worker_generation=first_generation,
            runtime_generation=None,
            character_session_id=first_session_id,
            reason="late_old_worker_exit",
        )
    )
    service.runtime_retired.emit(
        TtsRuntimeRetired(
            worker_generation=first_generation,
            character_session_id=first_session_id,
            reason="worker_failure",
        )
    )
    assert second.state is CharacterSessionState.ACTIVE
    assert second.neutral_binding is second_binding
    assert manager.can_accept_speech
    assert len(retired) == 2


def test_manager_real_tts_stale_prepare_cannot_mutate_new_session_binding(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "first",
        "first-claim",
        "first-prepare",
        "second",
        "second-claim",
        "second-prepare",
    )
    service = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    stderr: list[str] = []
    service.stderr_received.connect(stderr.append)
    first = manager.start_session(profiles["a"])
    wait_for_session_state(manager, first, CharacterSessionState.ACTIVE)
    old_generation = first.worker_generation
    old_runtime = first.runtime_generation
    old_session_id = first.character_session_id
    retired: list[TtsRuntimeRetired] = []
    service.runtime_retired.connect(retired.append)
    assert manager.close_current()
    wait_for_signal_condition(service.runtime_retired, lambda: len(retired) == 1)

    second = manager.start_session(profiles["b"])
    wait_for_session_state(manager, second, CharacterSessionState.ACTIVE)
    current_binding = second.neutral_binding
    current_runtime = second.runtime_generation
    current_reference = service._intended_reference
    current_epoch = service._reference_epoch
    failures: list[TtsPrepareFailure] = []
    service.prepare_failed.connect(failures.append)
    stale_request_id = "stale-first-session-prepare"
    service.prepare_voice(
        first.spec.neutral.reference_audio,
        first.spec.neutral.effective_settings(),
        request_id=stale_request_id,
        character_session_id=old_session_id,
        runtime_generation=old_runtime,
        worker_generation=old_generation,
    )

    assert failures[-1].code == "character_session_mismatch"
    assert second.state is CharacterSessionState.ACTIVE
    assert second.neutral_binding is current_binding
    assert service.prepared_voice_binding is current_binding
    assert service.runtime_generation == current_runtime
    assert service._intended_reference == current_reference
    assert service._reference_epoch == current_epoch
    assert dispatched_request_counts(stderr)[stale_request_id] == 0

    generated: list[TtsGenerationResult] = []
    service.generation_succeeded.connect(generated.append)
    service.generate(
        "new session binding remains usable",
        second.spec.neutral.reference_audio,
        second.spec.neutral.effective_settings(),
        request_id="generate-with-second-binding",
        character_session_id=second.character_session_id,
        runtime_generation=second.runtime_generation,
        worker_generation=second.worker_generation,
    )
    wait_for_signal_condition(
        service.generation_succeeded,
        lambda: len(generated) == 1,
    )
    assert service.discard_generated_output(
        generated[0].request_id,
        reservation_key=generated[0].reservation_key,
    )


def test_manager_real_tts_current_invalid_prepare_completion_fails_session(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "current",
        "current-claim",
        "wrong-runtime",
    )
    service = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.FAILED)

    assert session.failure is not None
    assert session.failure.code == "invalid_prepare_completion"
    assert session.pending_prepare_request_id is None
    assert session.neutral_binding is None
    assert not manager.can_accept_speech
    assert not service.is_running


def test_session_lifecycle_owner_is_continuous_before_manager_adoption(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "c2lr1-owner",
        "c2lr1-owner-claim",
        "c2lr1-owner-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    observations: list[tuple[str, str, int, str | None]] = []

    def observe_owner(stage: str, runtime_generation: str | None = None) -> None:
        worker = service._current_worker
        assert worker is not None
        owner = worker.lifecycle_owner
        assert owner is not None
        assert owner.worker_generation == worker.generation
        if runtime_generation is not None:
            assert owner.runtime_generation == runtime_generation
        observations.append(
            (
                stage,
                owner.character_session_id,
                owner.worker_generation,
                owner.runtime_generation,
            )
        )

    service.preload_worker_materialized.connect(
        lambda _event: observe_owner("worker_materialized")
    )
    service.preload_succeeded.connect(
        lambda result: observe_owner("preload_succeeded", result.runtime_generation)
    )
    service.character_claim_succeeded.connect(
        lambda result: observe_owner("claim_succeeded", result.runtime_generation)
    )
    service.prepare_succeeded.connect(
        lambda result: observe_owner("prepare_succeeded", result.runtime_generation)
    )

    # Service observers run before CharacterSessionManager adopts each result.
    manager, profiles = make_real_character_manager(service, tmp_path)
    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)

    assert [item[0] for item in observations] == [
        "worker_materialized",
        "preload_succeeded",
        "claim_succeeded",
        "prepare_succeeded",
    ]
    assert all(
        character_session_id == session.character_session_id
        and worker_generation == session.worker_generation
        for _, character_session_id, worker_generation, _ in observations
    )
    assert observations[0][3] is None
    assert all(
        runtime_generation == session.runtime_generation
        for _, _, _, runtime_generation in observations[1:]
    )
    worker = service._current_worker
    assert worker is not None
    assert worker.lifecycle_owner is not None
    assert worker.lifecycle_owner.character_session_id == session.character_session_id


def test_unassigned_b_does_not_block_a_initialization_and_waits_for_replacement(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "c2lr1-defer-a",
        "c2lr1-defer-a-claim",
        "c2lr1-defer-a-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    accepted_b: list[TtsPreloadAcceptance] = []
    preload_results: list[TtsPreloadResult] = []
    service.preload_succeeded.connect(preload_results.append)

    def submit_b_before_manager_adopts_a(result: TtsPreloadResult) -> None:
        if result.request_id != "preload-c2lr1-defer-a" or accepted_b:
            return
        accepted_b.append(
            service.preload_character_session(
                request_id="c2lr1-defer-b",
                character_session_id="c2lr1-defer-session-b",
            )
        )

    service.preload_succeeded.connect(submit_b_before_manager_adopts_a)
    manager, profiles = make_real_character_manager(service, tmp_path)
    session = manager.start_session(profiles["a"])
    wait_for_session_state(manager, session, CharacterSessionState.ACTIVE)

    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    assert not any(
        result.request_id == "c2lr1-defer-b" for result in preload_results
    )
    assert service._current_worker is not None
    assert service._current_worker.lifecycle_owner is not None
    assert (
        service._current_worker.lifecycle_owner.character_session_id
        == session.character_session_id
    )

    assert manager.close_current()
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == "c2lr1-defer-b" for result in preload_results
        ),
    )
    replacement = next(
        result for result in preload_results if result.request_id == "c2lr1-defer-b"
    )
    assert replacement.worker_generation != session.worker_generation


@pytest.mark.parametrize(
    ("trigger", "observer_before_manager"),
    [
        ("prepare_succeeded", True),
        ("prepare_succeeded", False),
        ("neutral_prepare_completed", True),
        ("neutral_prepare_completed", False),
    ],
    ids=[
        "prepare-external-before-manager",
        "prepare-manager-before-external",
        "neutral-external-before-manager",
        "neutral-manager-before-external",
    ],
)
def test_initial_prepare_invalidation_is_protected_before_every_callback_order(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trigger: str,
    observer_before_manager: bool,
) -> None:
    token = f"c2lr1-{trigger[:7]}-{'first' if observer_before_manager else 'last'}"
    prepare_request_id = f"prepare-{token}-prepare"
    next_request_id = f"{token}-session-b"
    install_character_session_request_ids(
        monkeypatch,
        token,
        f"{token}-claim",
        f"{token}-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    accepted_b: list[TtsPreloadAcceptance] = []
    preload_results: list[TtsPreloadResult] = []
    generation_failures: list[TtsFailure] = []
    transition_snapshots: list[
        tuple[object, tuple[str, ...], tuple[str, ...]]
    ] = []
    invalidation_triggered: list[bool] = []

    service.preload_succeeded.connect(preload_results.append)
    service.generation_failed.connect(generation_failures.append)

    def observe_invalidation(
        event: TtsPreparedVoiceBindingInvalidated,
    ) -> None:
        transition = service._generation_transition
        assert transition is not None
        assert transition.worker.lifecycle.value == "retiring"
        assert transition.lifecycle_owner is not None
        assert (
            transition.lifecycle_owner.character_session_id
            == event.character_session_id
        )
        assert transition.lifecycle_owner.runtime_generation == event.runtime_generation
        assert transition.retirement_frozen
        retirement_before = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        accepted_b.append(
            service.preload_character_session(
                request_id=next_request_id,
                character_session_id=f"{token}-owner-b",
            )
        )
        retirement_after = tuple(
            request.request_id for request in transition.retirement_cohort
        )
        transition_snapshots.append(
            (transition, retirement_before, retirement_after)
        )

    def invalidate_current_binding() -> None:
        if invalidation_triggered:
            return
        binding = service.prepared_voice_binding
        assert binding is not None
        invalidation_triggered.append(True)
        service.generate(
            "invalidate initial binding",
            request_id=f"{token}-no-ref",
            no_ref=True,
            character_session_id=binding.character_session_id,
            runtime_generation=binding.runtime_generation,
            worker_generation=binding.worker_generation,
        )

    def invalidate_from_prepare(result: TtsPrepareResult) -> None:
        if result.request_id == prepare_request_id:
            invalidate_current_binding()

    if observer_before_manager:
        service.prepared_voice_binding_invalidated.connect(observe_invalidation)
        if trigger == "prepare_succeeded":
            service.prepare_succeeded.connect(invalidate_from_prepare)

    manager, profiles = make_real_character_manager(service, tmp_path)

    if not observer_before_manager:
        service.prepared_voice_binding_invalidated.connect(observe_invalidation)
        if trigger == "prepare_succeeded":
            service.prepare_succeeded.connect(invalidate_from_prepare)

    if trigger == "neutral_prepare_completed":
        manager.session_event.connect(
            lambda event: invalidate_current_binding()
            if event.stage == "neutral_prepare_completed"
            else None
        )

    session = manager.start_session(profiles["a"])
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: any(
            result.request_id == next_request_id for result in preload_results
        ),
    )

    assert invalidation_triggered == [True]
    assert len(transition_snapshots) == 1
    transition, retirement_before, retirement_after = transition_snapshots[0]
    assert retirement_before == retirement_after
    assert next_request_id not in retirement_after
    assert len(accepted_b) == 1
    assert accepted_b[0].accepted
    assert accepted_b[0].worker_generation is None
    replacement = next(
        result for result in preload_results if result.request_id == next_request_id
    )
    assert replacement.worker_generation is not None
    assert replacement.worker_generation != transition.generation
    assert session.state is CharacterSessionState.FAILED
    assert session.runtime_retirement_complete
    assert [failure.code for failure in generation_failures] == [
        "character_session_mismatch"
    ]
    assert service._generation_transition is None


def test_owned_runtime_identity_is_monotonic_and_stale_retirement_cannot_target_b(
    qapp: QApplication,
    service_factory,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    preload_results: list[TtsPreloadResult] = []
    service.preload_succeeded.connect(preload_results.append)
    accepted_a = service.preload_character_session(
        request_id="c2lr1-runtime-a",
        character_session_id="c2lr1-session-a",
    )
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: len(preload_results) == 1,
    )
    worker = service._current_worker
    assert worker is not None
    owner = worker.lifecycle_owner
    assert owner is not None
    old_runtime = owner.runtime_generation
    assert old_runtime is not None

    assert not service._observe_runtime_generation(worker, "2" * 32)
    transition = service._generation_transition
    assert transition is not None
    assert transition.lifecycle_owner == owner
    assert transition.lifecycle_owner.runtime_generation == old_runtime
    accepted_b = service.preload_character_session(
        request_id="c2lr1-runtime-b",
        character_session_id="c2lr1-session-b",
    )
    assert accepted_b.accepted
    assert accepted_b.worker_generation is None

    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: len(preload_results) == 2,
    )
    replacement = preload_results[-1]
    assert replacement.worker_generation != accepted_a.worker_generation
    replacement_worker = service._current_worker
    assert replacement_worker is not None
    replacement_owner = replacement_worker.lifecycle_owner
    assert replacement_owner is not None
    assert replacement_owner.character_session_id == "c2lr1-session-b"
    assert not service.retire_runtime(
        "worker_failure",
        worker_generation=accepted_a.worker_generation or -1,
        character_session_id="c2lr1-session-a",
    )
    assert replacement_worker.lifecycle_owner == replacement_owner


def test_exact_lifecycle_reuses_transition_across_retirement_causes(
    qapp: QApplication,
    service_factory,
) -> None:
    service = service_factory(shutdown_timeout_ms=200)
    preload_results: list[TtsPreloadResult] = []
    retired: list[TtsRuntimeRetired] = []
    service.preload_succeeded.connect(preload_results.append)
    service.runtime_retired.connect(retired.append)
    acceptance = service.preload_character_session(
        request_id="c2lr1-reuse-a",
        character_session_id="c2lr1-reuse-session-a",
    )
    wait_for_signal_condition(
        service.preload_succeeded,
        lambda: len(preload_results) == 1,
    )
    assert acceptance.worker_generation is not None

    assert service.prepare_runtime_retirement(
        "character_switch",
        worker_generation=acceptance.worker_generation,
        character_session_id="c2lr1-reuse-session-a",
    )
    transition = service._generation_transition
    retirement = service._runtime_retirement
    assert transition is not None
    assert retirement is not None
    cohort = transition.retirement_cohort

    assert service.prepare_runtime_retirement(
        "session_initialization_failed",
        worker_generation=acceptance.worker_generation,
        character_session_id="c2lr1-reuse-session-a",
    )
    assert service._generation_transition is transition
    assert service._runtime_retirement is retirement
    assert transition.retirement_cohort is cohort
    assert service.retire_runtime(
        "worker_failure",
        worker_generation=acceptance.worker_generation,
        character_session_id="c2lr1-reuse-session-a",
    )
    assert service._generation_transition is transition
    assert service._runtime_retirement is retirement
    assert transition.retirement_cohort is cohort
    wait_for_signal_condition(service.runtime_retired, lambda: len(retired) == 1)
    assert retired[0].reason == "character_switch"


A11_STALE_CALLBACKS = (
    "started",
    "success",
    "failure",
    "finished",
    "start_timeout",
    "generation_timeout",
    "shutdown_timeout",
    "forced_stop_timeout",
    "forced_stop_continuation",
    "materialization",
    "process_error",
    "stderr",
)


def deliver_a11_stale_callback(
    service: TtsService,
    worker: _WorkerGenerationRecord,
    callback: str,
) -> None:
    if callback == "started":
        service._on_process_started(worker)
    elif callback == "success":
        service._handle_response(
            {"id": "a11-old-response", "ok": True, "ready": True},
            worker,
        )
    elif callback == "failure":
        service._handle_response(
            {
                "id": "a11-old-response",
                "ok": False,
                "error": {"code": "old_failure", "message": "stale"},
            },
            worker,
        )
    elif callback == "finished":
        service._on_process_finished(
            worker,
            0,
            QProcess.ExitStatus.NormalExit,
        )
    elif callback == "start_timeout":
        service._on_start_timeout(worker)
    elif callback == "generation_timeout":
        service._on_generation_timeout(worker)
    elif callback == "shutdown_timeout":
        service._on_shutdown_timeout(worker)
    elif callback == "forced_stop_timeout":
        service._kill_process(_WorkerGenerationTransition(worker=worker))
    elif callback == "forced_stop_continuation":
        service._begin_forced_stop(_WorkerGenerationTransition(worker=worker))
    elif callback == "materialization":
        service._emit_preload_worker_materialized(worker)
    elif callback == "process_error":
        service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
    elif callback == "stderr":
        service._drain_stderr(worker)
    else:
        raise AssertionError(f"unknown A11 callback: {callback}")


def finalize_a11_synthetic_worker(
    service: TtsService,
    generation: int,
) -> _WorkerGenerationRecord:
    worker = _WorkerGenerationRecord(
        generation=generation,
        process=service._process,
    )
    service._worker_generation = generation
    service._current_worker = worker
    transition = service._enter_generation_transition(
        worker,
        acquire_initiator=True,
    )
    assert transition is not None
    transition.process_finalized = True
    transition.residual_processing_complete = True
    transition.initiator_depth -= 1
    service._try_complete_generation_transition(transition)
    assert worker.lifecycle is _WorkerLifecycle.RETIRED
    assert worker.authoritatively_finalized
    assert service._generation_transition is None
    return worker


@pytest.mark.parametrize("history_limit", [0, 256], ids=["history-0", "history-256"])
@pytest.mark.parametrize("callback", A11_STALE_CALLBACKS)
def test_a11_01_finalized_callback_is_dead_during_fresh_same_character_loading(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    callback: str,
    history_limit: int,
) -> None:
    install_character_session_request_ids(
        monkeypatch,
        "a11-old-b",
        "a11-old-b-claim",
        "a11-old-b-prepare",
        "a11-fresh-b",
        "a11-fresh-b-claim",
        "a11-fresh-b-prepare",
    )
    service = service_factory(shutdown_timeout_ms=200)
    service._preload_receipt_history_limit = history_limit
    manager, profiles = make_real_character_manager(service, tmp_path)
    runtime_losses: list[TtsRuntimeLost] = []
    materializations: list[TtsPreloadWorkerMaterialized] = []
    service.runtime_lost.connect(runtime_losses.append)
    service.preload_worker_materialized.connect(materializations.append)

    old_session = manager.start_session(profiles["b"])
    wait_for_session_state(manager, old_session, CharacterSessionState.ACTIVE)
    old_worker = service._current_worker
    assert old_worker is not None
    old_generation = old_worker.generation
    old_receipt = manager._preload_completion_receipts[old_session]
    assert manager.close_current()
    wait_for_session_state(manager, old_session, CharacterSessionState.CLOSED)

    assert old_worker.lifecycle is _WorkerLifecycle.RETIRED
    assert old_worker.authoritatively_finalized
    assert old_receipt.terminal
    assert service.live_preload_provenance_count == 0
    assert service._generation_transition is None
    assert not service._forced_stopping
    loss_count = len(runtime_losses)
    materialization_count = len(materializations)

    original_run_dispatch = service._run_dispatch
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    fresh_session = manager.start_session(profiles["b"])
    assert fresh_session.state is CharacterSessionState.INITIALIZING
    assert service._current_worker is old_worker
    assert service._worker_generation == old_generation

    deliver_a11_stale_callback(service, old_worker, callback)

    assert old_worker.lifecycle is _WorkerLifecycle.RETIRED
    assert old_worker.authoritatively_finalized
    assert service._generation_transition is None
    assert not service._forced_stopping
    assert len(runtime_losses) == loss_count
    assert len(materializations) == materialization_count
    assert fresh_session.state is CharacterSessionState.INITIALIZING

    monkeypatch.setattr(service, "_run_dispatch", original_run_dispatch)
    original_run_dispatch()
    wait_for_session_state(manager, fresh_session, CharacterSessionState.ACTIVE)
    assert fresh_session.spec.character_id == old_session.spec.character_id == "b"
    assert fresh_session.character_session_id != old_session.character_session_id
    assert fresh_session.worker_generation == old_generation + 1
    assert service._current_worker is not old_worker
    assert manager.can_accept_speech

    assert manager.close_current()
    wait_for_session_state(manager, fresh_session, CharacterSessionState.CLOSED)
    service.shutdown()
    wait_for_signal_condition(service.shutdown_finished, service.is_quiescent)


@pytest.mark.parametrize("callback", A11_STALE_CALLBACKS)
def test_a11_02_finalized_callback_before_replacement_cannot_allocate(
    service_factory,
    callback: str,
) -> None:
    service = service_factory()
    worker = finalize_a11_synthetic_worker(service, 1)
    process_started = 0

    def observe_started() -> None:
        nonlocal process_started
        process_started += 1

    service.process_started.connect(observe_started)
    deliver_a11_stale_callback(service, worker, callback)

    assert service._current_worker is worker
    assert service._worker_generation == 1
    assert worker.lifecycle is _WorkerLifecycle.RETIRED
    assert worker.authoritatively_finalized
    assert process_started == 0
    assert service._process.state() == QProcess.ProcessState.NotRunning
    assert service._generation_transition is None
    assert not service._forced_stopping
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service.live_preload_provenance_count == 0


@pytest.mark.parametrize("callback", A11_STALE_CALLBACKS)
def test_a11_03_old_callback_cannot_mutate_allocated_fresh_generation(
    service_factory,
    callback: str,
) -> None:
    service = service_factory()
    old_worker = finalize_a11_synthetic_worker(service, 1)
    fresh_worker = _WorkerGenerationRecord(
        generation=2,
        process=service._process,
        lifecycle=_WorkerLifecycle.STARTING,
        character_session_id="a11-fresh-session",
        runtime_generation="a11-fresh-runtime",
    )
    service._worker_generation = fresh_worker.generation
    service._current_worker = fresh_worker
    snapshot = (
        fresh_worker.lifecycle,
        fresh_worker.character_session_id,
        fresh_worker.runtime_generation,
        service._worker_generation,
    )

    deliver_a11_stale_callback(service, old_worker, callback)

    assert (
        fresh_worker.lifecycle,
        fresh_worker.character_session_id,
        fresh_worker.runtime_generation,
        service._worker_generation,
    ) == snapshot
    assert old_worker.lifecycle is _WorkerLifecycle.RETIRED
    assert old_worker.authoritatively_finalized
    assert service._generation_transition is None
    assert not service._forced_stopping

    transition = service._enter_generation_transition(
        fresh_worker,
        acquire_initiator=True,
    )
    assert transition is not None
    transition.process_finalized = True
    transition.residual_processing_complete = True
    transition.initiator_depth -= 1
    service._try_complete_generation_transition(transition)


def test_a11_04_retired_but_not_finalized_allows_required_finalizer(
    service_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    monkeypatch.setattr(service, "_run_dispatch", lambda: None)
    monkeypatch.setattr(service, "_dispatch_next", lambda: None)
    request_id = "a11-negative-control"
    session_id = "a11-negative-session"
    acceptance = service.preload_character_session(
        request_id=request_id,
        character_session_id=session_id,
    )
    assert acceptance.completion_receipt is not None
    receipt = acceptance.completion_receipt
    request = service._character_session_preload_request(
        request_id=request_id,
        character_session_id=session_id,
    )
    assert request is not None
    generation = 11
    ownership = service._preload_physical_ownership[(request_id, session_id)]
    ownership.worker_generation = generation
    ownership.physical_state = TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
    service._sync_preload_receipt(ownership)
    worker = _WorkerGenerationRecord(
        generation=generation,
        process=service._process,
        lifecycle=_WorkerLifecycle.RETIRED,
        preload_cleanup_request_id=request_id,
        preload_cleanup_owner_id=session_id,
    )
    service._worker_generation = generation
    service._current_worker = worker
    service._queue = deque(item for item in service._queue if item is not request)
    service._terminalize_frozen_cancellations(
        (request,),
        reason="a11_retired_before_finalization",
    )

    assert not worker.authoritatively_finalized
    assert not receipt.terminal
    service._on_process_finished(worker, 0, QProcess.ExitStatus.NormalExit)

    assert worker.lifecycle is _WorkerLifecycle.RETIRED
    assert worker.authoritatively_finalized
    assert receipt.terminal
    assert receipt.physical_state is TtsPreloadPhysicalState.PHYSICALLY_SETTLED
    assert service.live_preload_provenance_count == 0
    assert service._generation_transition is None
    assert not service._forced_stopping


def test_a11_05_repeated_finished_after_finalization_is_idempotent(
    service_factory,
) -> None:
    service = service_factory()
    runtime_losses: list[TtsRuntimeLost] = []
    service.runtime_lost.connect(runtime_losses.append)
    worker = finalize_a11_synthetic_worker(service, 1)
    loss_count = len(runtime_losses)

    for _ in range(100):
        service._on_process_finished(worker, 1, QProcess.ExitStatus.CrashExit)

    assert len(runtime_losses) == loss_count
    assert worker.lifecycle is _WorkerLifecycle.RETIRED
    assert worker.authoritatively_finalized
    assert service._generation_transition is None
    assert not service._forced_stopping
    assert service.live_request_count == 0
    assert service.queued_request_count == 0


def test_a11_06_two_thousand_finalized_lifecycles_reject_stale_callbacks(
    service_factory,
) -> None:
    service = service_factory()
    runtime_losses: list[TtsRuntimeLost] = []
    process_starts = 0
    service.runtime_lost.connect(runtime_losses.append)

    def observe_started() -> None:
        nonlocal process_starts
        process_starts += 1

    service.process_started.connect(observe_started)
    for generation in range(1, 2_001):
        worker = finalize_a11_synthetic_worker(service, generation)
        worker.character_session_id = "same-character-b"
        for callback in A11_STALE_CALLBACKS:
            deliver_a11_stale_callback(service, worker, callback)
        assert worker.lifecycle is _WorkerLifecycle.RETIRED
        assert worker.authoritatively_finalized
        assert service._generation_transition is None
        assert not service._forced_stopping

    assert service._worker_generation == 2_000
    assert process_starts == 0
    assert runtime_losses == []
    assert service._generation_transition is None
    assert not service._forced_stopping
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert service.live_preload_provenance_count == 0
    assert service._output_obligations == {}
    assert service._terminal_batches == []
    assert service.preload_receipt_history_count == 0
    assert service.preload_receipt_history_count <= service.preload_receipt_history_limit

    service.shutdown()
    assert service.is_quiescent()


def make_c6f1_failed_start(
    service: TtsService,
    manager: CharacterSessionManager,
    profile: CharacterProfile,
    monkeypatch: pytest.MonkeyPatch,
):
    """Allocate an exact preload worker, then hold QProcess at startup."""

    process = service._process
    process_state = [QProcess.ProcessState.NotRunning]
    monkeypatch.setattr(
        process,
        "start",
        lambda: process_state.__setitem__(0, QProcess.ProcessState.Starting),
    )
    monkeypatch.setattr(process, "state", lambda: process_state[0])
    session = manager.start_session(profile)
    service._run_dispatch()
    worker = service._current_worker
    assert worker is not None
    assert worker.lifecycle_owner is not None
    assert worker.lifecycle_owner.character_session_id == session.character_session_id
    assert session.worker_generation == worker.generation
    assert not session.runtime_retirement_complete
    return session, worker, process_state


@pytest.mark.parametrize(
    "timing",
    ["shutdown_close_then_failure", "failure_then_close", "shutdown_then_failure"],
    ids=["F1-01", "F1-02", "F1-03"],
)
def test_c6f1_failed_start_publishes_exact_session_completion(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timing: str,
) -> None:
    service = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    completions: list[TtsRuntimeLost | TtsRuntimeRetired] = []
    service.runtime_lost.connect(completions.append)
    service.runtime_retired.connect(completions.append)
    session, worker, process_state = make_c6f1_failed_start(
        service, manager, profiles["a"], monkeypatch
    )
    try:
        if timing == "shutdown_close_then_failure":
            service.shutdown()
            manager.close_current()
            assert session.state is CharacterSessionState.CLOSING
            assert not session.runtime_retirement_complete
        elif timing == "shutdown_then_failure":
            service.shutdown()
        process_state[0] = QProcess.ProcessState.NotRunning
        service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
        assert worker.authoritatively_finalized
        if timing == "failure_then_close":
            manager.close_session(session)
            service.shutdown()
        assert len(completions) == 1
        assert completions[0].worker_generation == worker.generation
        assert completions[0].character_session_id == session.character_session_id
        assert manager.runtime_retirement_complete(session)
        assert manager.is_session_terminal(session)
    finally:
        delattr(service._process, "start")
        delattr(service._process, "state")


def test_c6f1_failure_completion_reentry_is_exact_and_once(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    completions: list[TtsRuntimeLost | TtsRuntimeRetired] = []
    observed: list[tuple[bool, str, int]] = []
    session_holder: list[object] = []

    def reenter(event: TtsRuntimeLost | TtsRuntimeRetired) -> None:
        completions.append(event)
        session = session_holder[0]
        observed.append(
            (
                service._current_worker.authoritatively_finalized,  # type: ignore[union-attr]
                event.character_session_id,
                event.worker_generation,
            )
        )
        manager.close_session(session)  # type: ignore[arg-type]
        service.shutdown()

    service.runtime_lost.connect(reenter)
    service.runtime_retired.connect(reenter)
    session, worker, process_state = make_c6f1_failed_start(
        service, manager, profiles["a"], monkeypatch
    )
    session_holder.append(session)
    try:
        process_state[0] = QProcess.ProcessState.NotRunning
        service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
        service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
        assert observed == [(True, session.character_session_id, worker.generation)]
        assert len(completions) == 1
        assert manager.runtime_retirement_complete(session)
    finally:
        delattr(service._process, "start")
        delattr(service._process, "state")


def test_c6f1_f1_05_f1_06_old_failed_worker_is_dead_to_fresh_session(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    completions: list[TtsRuntimeLost | TtsRuntimeRetired] = []
    service.runtime_lost.connect(completions.append)
    service.runtime_retired.connect(completions.append)
    old, worker, process_state = make_c6f1_failed_start(
        service, manager, profiles["a"], monkeypatch
    )
    try:
        process_state[0] = QProcess.ProcessState.NotRunning
        service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
        assert manager.runtime_retirement_complete(old)
        assert worker.authoritatively_finalized
        fresh = manager.reserve_session(manager.resolve_activation(profiles["a"]))
        assert fresh.character_session_id != old.character_session_id
        assert fresh.state is CharacterSessionState.INITIALIZING
        assert not manager.runtime_retirement_complete(fresh)
        completion_count = len(completions)
        for callback in A11_STALE_CALLBACKS:
            deliver_a11_stale_callback(service, worker, callback)
        assert len(completions) == completion_count == 1
        assert worker.authoritatively_finalized
        assert service._generation_transition is None
        assert fresh.state is CharacterSessionState.INITIALIZING
        assert not manager.runtime_retirement_complete(fresh)
        assert manager.close_session(fresh) is CloseRequestResult.ACCEPTED
        assert manager.runtime_retirement_complete(fresh)
    finally:
        delattr(service._process, "start")
        delattr(service._process, "state")


def test_c6f1_1000_exact_failed_start_lifecycles(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts: Counter[str] = Counter()
    previous_worker: _WorkerGenerationRecord | None = None
    for batch in range(100):
        process = QProcess()
        state = [QProcess.ProcessState.NotRunning]
        with monkeypatch.context() as patch:
            patch.setattr(
                process,
                "start",
                lambda: state.__setitem__(0, QProcess.ProcessState.Starting),
            )
            patch.setattr(process, "state", lambda: state[0])
            service = service_factory(process=process)
            batch_dir = tmp_path / f"batch-{batch}"
            batch_dir.mkdir()
            manager, profiles = make_real_character_manager(service, batch_dir)
            for offset in range(10):
                scenario = (
                    "failure_then_close",
                    "close_then_failure",
                    "failure_reentry",
                    "duplicate_error",
                    "stale_callbacks",
                    "fresh_same_character",
                    "close_then_failure",
                    "failure_then_close",
                    "duplicate_error",
                    "shutdown_before_failure"
                    if batch % 2 == 0
                    else "shutdown_in_notification",
                )[offset]
                counts[scenario] += 1
                state[0] = QProcess.ProcessState.NotRunning
                session = manager.start_session(profiles["a"])
                service._run_dispatch()
                worker = service._current_worker
                assert worker is not None
                assert worker.lifecycle_owner is not None
                assert worker.lifecycle_owner.character_session_id == session.character_session_id
                assert session.worker_generation == worker.generation
                if previous_worker is not None:
                    assert previous_worker.authoritatively_finalized
                previous_worker = worker
                completions: list[TtsRuntimeLost | TtsRuntimeRetired] = []

                def observe(event: TtsRuntimeLost | TtsRuntimeRetired) -> None:
                    assert worker.authoritatively_finalized
                    completions.append(event)
                    if scenario in {"failure_reentry", "shutdown_in_notification"}:
                        manager.close_current()
                    if scenario == "shutdown_in_notification":
                        service.shutdown()

                service.runtime_lost.connect(observe)
                service.runtime_retired.connect(observe)
                if scenario == "close_then_failure":
                    assert manager.close_session(session) is CloseRequestResult.ACCEPTED
                    assert not manager.runtime_retirement_complete(session)
                if scenario == "shutdown_before_failure":
                    service.shutdown()
                    assert not manager.runtime_retirement_complete(session)
                state[0] = QProcess.ProcessState.NotRunning
                service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
                if scenario in {"failure_then_close", "fresh_same_character"}:
                    manager.close_session(session)
                if scenario in {"duplicate_error", "stale_callbacks"}:
                    service._on_process_error(
                        worker, QProcess.ProcessError.FailedToStart
                    )
                if scenario == "stale_callbacks":
                    for callback in A11_STALE_CALLBACKS:
                        deliver_a11_stale_callback(service, worker, callback)
                assert len(completions) == 1
                assert completions[0].worker_generation == worker.generation
                assert completions[0].character_session_id == session.character_session_id
                assert worker.authoritatively_finalized
                assert manager.runtime_retirement_complete(session)
                assert manager.is_session_terminal(session)
                assert service._generation_transition is None
                assert service._runtime_retirement is None
                assert not service._forced_stopping
                service.runtime_lost.disconnect(observe)
                service.runtime_retired.disconnect(observe)
            wait_until(qapp, service.is_quiescent, timeout=2)
        service.shutdown_and_wait()
    assert sum(counts.values()) == 1_000
    assert counts["shutdown_before_failure"] == 50
    assert counts["shutdown_in_notification"] == 50
