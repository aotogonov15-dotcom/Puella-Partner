"""Deterministic AppClose/TTS admission boundary probes (no real worker)."""

from __future__ import annotations

from pathlib import Path
from threading import Event, Thread

from PySide6.QtCore import QProcess
from PySide6.QtWidgets import QApplication

from app.models.character_activation import (
    ActivationId,
    CharacterActivationPlan,
    ExactActivationAdmission,
)
from app.services.app_close_coordinator import AppCloseCoordinator, AppCloseState
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.tts_service import (
    ActivationOwnedTtsRequestContext,
    TtsFakeWorkerLaunch,
    TtsService,
    _QueuedPreloadRequest,
    _WorkerGenerationRecord,
)
from test_app_close_coordinator import (
    FakeOwner,
    FakeWindow,
    ManualScheduler,
    RecordingApplication,
)


def _rig(
    qapp: QApplication,
    tmp_path: Path,
    probe,
    *,
    product: CharacterActivationCoordinator | None = None,
):
    del qapp
    order: list[str] = []
    app = RecordingApplication()
    window = FakeWindow(order)
    product = product or CharacterActivationCoordinator()
    gate = product.speech_start_gate
    window.activation_coordinator = product
    pipeline = FakeOwner("pipeline", "accepts_new_interactions", order)
    original_pipeline_close = pipeline.close_admission
    probed = False

    def close_pipeline() -> None:
        nonlocal probed
        if not probed:
            probed = True
            probe()
        original_pipeline_close()

    pipeline.close_admission = close_pipeline
    queue = FakeOwner("queue", "accepts_new_items", order)
    player = FakeOwner("player", "accepts_new_playback", order)
    service = TtsService(
        **TtsFakeWorkerLaunch.contract_tests().tts_options(),
        output_dir=tmp_path / "tts",
    )
    # The matrix exercises the commit directly, with an inert synthetic worker.
    # Supply the same fixed Fake configuration as the real start preparation.
    service._process.setProgram(str(service._python_executable))
    service._process.setArguments(service._worker_arguments)
    service._process.setWorkingDirectory(str(service._worker_cwd))
    service.install_product_speech_start_gate(gate)
    scheduler = ManualScheduler()
    close = AppCloseCoordinator(
        app,  # type: ignore[arg-type]
        window,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        playback_queue=queue,  # type: ignore[arg-type]
        audio_player=player,  # type: ignore[arg-type]
        tts_service=service,
        schedule_soon=scheduler.schedule_soon,
        schedule_later=scheduler.schedule_later,
        parent=app,
    )
    return close, service, pipeline, scheduler, app


def test_a16_historical_product_wire_send_rejected_at_draining(
    qapp: QApplication, tmp_path: Path, monkeypatch
) -> None:
    writes: list[bytes] = []
    observed: list[tuple[AppCloseState, bool]] = []
    holder: dict[str, object] = {}

    def probe() -> None:
        close = holder["close"]
        service = holder["service"]
        request = holder["request"]
        assert isinstance(close, AppCloseCoordinator)
        assert isinstance(service, TtsService)
        assert isinstance(request, _QueuedPreloadRequest)
        observed.append((close.state, service.accepts_new_requests))
        service._send_active_request()

    close, service, pipeline, _scheduler, _app = _rig(qapp, tmp_path, probe)
    holder.update(close=close, service=service)
    admission = ExactActivationAdmission(ActivationId.create())
    admission.open(admission.activation_id)
    request = _QueuedPreloadRequest(
        "a16-product", None,
        activation_context=ActivationOwnedTtsRequestContext(
            admission.activation_id, admission, "a16-product"
        ),
    )
    holder["request"] = request
    service._register_request(request)
    worker = _WorkerGenerationRecord(1, service._process)
    service._current_worker = worker
    service._active = request
    monkeypatch.setattr(service._process, "write", lambda data: writes.append(data) or len(data))
    close.request_close()
    assert writes == []
    assert observed == [(AppCloseState.DRAINING, False)]
    assert not service.accepts_new_requests
    assert not pipeline.accepts_new_interactions


def test_a16_historical_legacy_process_start_rejected_at_draining(
    qapp: QApplication, tmp_path: Path, monkeypatch
) -> None:
    starts: list[bool] = []
    observed: list[tuple[AppCloseState, bool]] = []
    holder: dict[str, object] = {}

    def probe() -> None:
        close = holder["close"]
        service = holder["service"]
        assert isinstance(close, AppCloseCoordinator)
        assert isinstance(service, TtsService)
        observed.append((close.state, service.accepts_new_requests))
        service._start_process()

    close, service, _pipeline, _scheduler, _app = _rig(qapp, tmp_path, probe)
    holder.update(close=close, service=service)
    request = _QueuedPreloadRequest("a16-legacy", None)
    service._register_request(request)
    service._queue.append(request)
    monkeypatch.setattr(service._process, "state", lambda: QProcess.ProcessState.NotRunning)
    monkeypatch.setattr(service._process, "start", lambda: starts.append(True))
    close.request_close()
    assert starts == []
    assert observed == [(AppCloseState.DRAINING, False)]
    assert request.legacy_start_authority is not None
    assert not request.legacy_start_authority.is_open


def test_a16_callback_reentry_sees_exact_product_and_legacy_closure(
    qapp: QApplication, tmp_path: Path
) -> None:
    product = CharacterActivationCoordinator()
    attempt = product.accept(
        CharacterActivationPlan("a16", "A16", "test", None, None)
    ).attempt
    assert attempt is not None
    observations: list[tuple[bool, bool, bool, bool]] = []
    holder: dict[str, object] = {}

    def probe() -> None:
        service = holder["service"]
        close = holder["close"]
        legacy = holder["legacy"]
        assert isinstance(service, TtsService)
        assert isinstance(close, AppCloseCoordinator)
        assert isinstance(legacy, _QueuedPreloadRequest)
        observations.append((
            close.state is AppCloseState.DRAINING,
            product.shutdown_started,
            not attempt.admission.is_open,
            not service.accepts_new_requests and not legacy.legacy_start_authority.is_open,
        ))
        service.preload(request_id="a16-reentrant-legacy")
        service.preload(
            request_id="a16-reentrant-product",
            character_session_mode="explicit",
            lifecycle_owner_id="a16-session",
            activation_context=ActivationOwnedTtsRequestContext.capture(
                attempt,
                operation_id="a16-reentrant-product",
                character_session_id="a16-session",
            ),
        )

    close, service, _pipeline, _scheduler, _app = _rig(
        qapp, tmp_path, probe, product=product
    )
    legacy = _QueuedPreloadRequest("a16-prior-legacy", None)
    service._register_request(legacy)
    service._queue.append(legacy)
    holder.update(close=close, service=service, legacy=legacy)
    close.request_close()
    close.request_close()
    assert observations == [(True, True, True, True)]
    assert service.live_request_count == 0
    assert service.queued_request_count == 0
    assert product.shutdown_started


def test_a16_late_closer_registration_waits_for_latch_lock() -> None:
    product = CharacterActivationCoordinator()
    entered = Event()
    callback = Event()
    results: list[bool] = []

    def register() -> None:
        entered.set()
        results.append(product.register_shutdown_admission_closer(callback.set))

    with product.speech_start_gate.lock:
        assert product.latch_shutdown()
        thread = Thread(target=register)
        thread.start()
        assert entered.wait(1)
        assert not callback.wait(0.05)
    thread.join(1)
    assert not thread.is_alive()
    assert callback.is_set()
    assert results == [False]
    assert product.begin_shutdown()


def test_a16_appclose_latch_blocks_a15_cleanup_redrive(
    qapp: QApplication, tmp_path: Path
) -> None:
    from test_character_activation_orchestrator import (
        ProgressSpeechOwner,
        make_harness as make_activation_harness,
        make_plan,
    )

    activation = make_activation_harness(speech_factory=ProgressSpeechOwner)
    assert isinstance(activation.speech, ProgressSpeechOwner)
    old_id = activation.activation_a.activation_id
    activation.speech.held.add(old_id)
    waiting = activation.orchestrator.reactivate(make_plan("a"))
    assert waiting.attempt is not None
    assert activation.sessions.reserve_calls == ["a"]
    close, service, _pipeline, _scheduler, _app = _rig(
        qapp, tmp_path, lambda: None, product=activation.coordinator
    )
    close.request_close()
    activation.speech.complete(old_id)
    qapp.processEvents()
    assert activation.coordinator.shutdown_started
    assert not waiting.attempt.admission.is_open
    assert activation.sessions.reserve_calls == ["a"]
    assert service.queued_request_count == 0


def test_a16_1600_deterministic_appclose_boundary_overlaps(
    qapp: QApplication, tmp_path: Path
) -> None:
    """Eight boundaries, both winner orders, one hundred exact repetitions."""

    scenarios = (
        "product_acceptance", "product_queue_selection",
        "product_worker_allocation", "product_physical_start",
        "product_wire_send", "legacy_acceptance",
        "legacy_physical_start", "a15_redrive_callback",
    )
    attempts = 0
    forbidden_after_latch = 0
    expected_commit_first = 0
    retained_commit_first = 0
    for scenario in scenarios:
        for first in ("close", "work"):
            for index in range(100):
                product = CharacterActivationCoordinator()
                attempt = product.accept(
                    CharacterActivationPlan("a16", "A16", "test", None, None)
                ).attempt
                assert attempt is not None
                request_id = f"a16-{scenario}-{first}-{index}"
                product_request = scenario.startswith("product") or scenario.startswith("a15")
                context = (
                    ActivationOwnedTtsRequestContext.capture(
                        attempt,
                        operation_id=request_id,
                        character_session_id="a16-session",
                    )
                    if product_request else None
                )
                observed: list[bool] = []
                holder: dict[str, object] = {}

                def action() -> bool:
                    service = holder["service"]
                    assert isinstance(service, TtsService)
                    if scenario.endswith("acceptance"):
                        before = service.queued_request_count
                        service.preload(
                            request_id=request_id,
                            character_session_mode="explicit" if product_request else None,
                            lifecycle_owner_id="a16-session" if product_request else None,
                            activation_context=context,
                        )
                        return service.queued_request_count > before
                    if scenario == "a15_redrive_callback":
                        return product.can_start_activation(attempt)
                    request = holder["request"]
                    assert isinstance(request, _QueuedPreloadRequest)
                    boundary = {
                        "product_queue_selection": "queue-selection",
                        "product_worker_allocation": "worker-allocation",
                        "product_physical_start": "process-start",
                        "product_wire_send": "wire-send",
                        "legacy_physical_start": "process-start",
                    }[scenario]
                    return service._try_commit_request_start(request, boundary)

                def probe() -> None:
                    if first == "close":
                        observed.append(action())

                close, service, _pipeline, scheduler, app = _rig(
                    qapp, tmp_path / str(attempts), probe, product=product
                )
                holder["service"] = service
                if not scenario.endswith("acceptance") and scenario != "a15_redrive_callback":
                    request = _QueuedPreloadRequest(
                        request_id, None, activation_context=context
                    )
                    service._register_request(request)
                    service._queue.append(request)
                    holder["request"] = request
                    if scenario.endswith("physical_start") and first == "work":
                        worker = _WorkerGenerationRecord(1, service._process)
                        worker.startup_request = request
                        service._worker_generation = 1
                        service._current_worker = worker
                if first == "work":
                    observed.append(action())
                close.request_close()
                if scenario.endswith("physical_start") and first == "work":
                    worker = service._current_worker
                    assert worker is not None
                    assert worker.process_start_committed
                    service._on_process_error(
                        worker, QProcess.ProcessError.FailedToStart
                    )
                    worker.start_handoff_in_flight = False
                    service._resolve_committed_start_handoff(worker)
                qapp.processEvents()
                scheduler.run_all()
                attempts += 1
                assert observed == [first == "work"], (scenario, first, index)
                assert product.shutdown_started
                assert not service.accepts_new_requests
                assert service.is_quiescent(), (scenario, first, index)
                assert app.quit_calls == 1, (scenario, first, index)
                if first == "close":
                    forbidden_after_latch += int(observed[0])
                else:
                    expected_commit_first += 1
                    retained_commit_first += int(observed[0])
    assert attempts == 1_600
    assert forbidden_after_latch == 0
    assert retained_commit_first == expected_commit_first == 800
