"""Deterministic physical-start races; no worker process is launched."""

from __future__ import annotations

from PySide6.QtCore import QProcess

from app.models.character_activation import CharacterActivationPlan
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.tts_service import (
    ActivationOwnedTtsRequestContext,
    TtsService,
    _QueuedPreloadRequest,
    _WorkerLifecycle,
)
from test_tts_service import (
    make_real_character_manager,
    service_factory,
    tracked_request,
)


def test_a21_01_shutdown_after_legacy_allocation_denies_physical_start(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    starts: list[str] = []
    cancellations: list[str] = []
    service.preload_cancelled.connect(lambda event: cancellations.append(event.request_id))
    monkeypatch.setattr(service._process, "start", lambda: starts.append("start"))
    original_connect = service._connect_process

    def shutdown_after_allocation(worker) -> None:
        original_connect(worker)
        assert worker.lifecycle is _WorkerLifecycle.STARTING
        assert worker.process.state() == QProcess.ProcessState.NotRunning
        service.shutdown()
        assert cancellations == ["a21-legacy"]
        assert service.queued_request_count == 0

    monkeypatch.setattr(service, "_connect_process", shutdown_after_allocation)
    try:
        service.preload(request_id="a21-legacy")
        service._run_dispatch()
        worker = service._current_worker
        assert worker is not None
        assert starts == []
        assert worker.authoritatively_finalized
        assert worker.lifecycle is _WorkerLifecycle.RETIRED
        assert service.is_quiescent()
    finally:
        # Keep the pre-fix reproduction from leaving the shared fixture dirty.
        worker = service._current_worker
        if worker is not None and not worker.authoritatively_finalized:
            worker.lifecycle = _WorkerLifecycle.RETIRED
            worker.authoritatively_finalized = True
            service._dispose_worker_timers(worker)
            service._maybe_finish_shutdown()


def test_a21_02_shutdown_before_legacy_allocation_never_allocates(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    starts: list[str] = []
    monkeypatch.setattr(service._process, "start", lambda: starts.append("start"))
    original_cancel = service._cancel_revoked_requests

    def shutdown_before_selection() -> None:
        service.shutdown()
        original_cancel()

    monkeypatch.setattr(service, "_cancel_revoked_requests", shutdown_before_selection)
    service.preload(request_id="a21-before-allocation")
    assert service.worker_generation == 0
    assert service._current_worker is None
    assert starts == []
    assert service.queued_request_count == 0


def test_a21_03_shutdown_after_preload_ownership_denies_start(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    starts: list[str] = []
    lost: list[object] = []
    service.runtime_lost.connect(lost.append)
    monkeypatch.setattr(service._process, "start", lambda: starts.append("start"))
    original_assign = service._assign_preload_physical_ownership

    def shutdown_after_assignment(worker, request) -> bool:
        assigned = original_assign(worker, request)
        assert assigned
        service.shutdown()
        return assigned

    monkeypatch.setattr(
        service, "_assign_preload_physical_ownership", shutdown_after_assignment
    )
    service.preload(request_id="a21-after-allocation")
    service._run_dispatch()
    worker = service._current_worker
    assert worker is not None
    assert starts == []
    assert worker.lifecycle is _WorkerLifecycle.RETIRED
    assert worker.authoritatively_finalized
    assert lost == []  # Legacy preload has no Session Runtime owner.
    assert service.is_quiescent()


def test_a21_03_explicit_session_receives_allocated_runtime_completion(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    starts: list[str] = []
    lost: list[object] = []
    service.runtime_lost.connect(lost.append)
    monkeypatch.setattr(service._process, "start", lambda: starts.append("start"))
    original_assign = service._assign_preload_physical_ownership

    def shutdown_after_assignment(worker, request) -> bool:
        assigned = original_assign(worker, request)
        assert assigned
        service.shutdown()
        return assigned

    monkeypatch.setattr(
        service, "_assign_preload_physical_ownership", shutdown_after_assignment
    )
    acceptance = service.preload_character_session(
        request_id="a21-explicit", character_session_id="a21-session"
    )
    worker = service._current_worker
    assert worker is not None
    assert starts == []
    assert worker.authoritatively_finalized
    assert acceptance.completion_receipt is not None
    assert acceptance.completion_receipt.terminal
    assert len(lost) == 1
    assert lost[0].worker_generation == worker.generation
    assert lost[0].character_session_id == "a21-session"
    assert service.is_quiescent()


def test_a21_10_real_session_closes_after_denied_legacy_start(
    service_factory, monkeypatch, tmp_path
) -> None:
    service: TtsService = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    starts: list[str] = []
    monkeypatch.setattr(service._process, "start", lambda: starts.append("start"))
    original_assign = service._assign_preload_physical_ownership

    def shutdown_after_assignment(worker, request) -> bool:
        assigned = original_assign(worker, request)
        assert assigned
        service.shutdown()
        return assigned

    monkeypatch.setattr(
        service, "_assign_preload_physical_ownership", shutdown_after_assignment
    )
    session = manager.start_session(profiles["a"])
    service._run_dispatch()
    worker = service._current_worker
    assert worker is not None
    assert starts == []
    assert worker.authoritatively_finalized
    manager.close_session(session)
    assert manager.runtime_retirement_complete(session)
    assert manager.is_session_terminal(session)
    assert service.is_quiescent()


def test_a21_04_start_commit_wins_then_shutdown_owns_worker(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    starts: list[str] = []

    def start_then_reenter() -> None:
        worker = service._current_worker
        assert worker is not None
        assert worker.process_start_committed
        starts.append("start")
        service.shutdown()
        assert not worker.authoritatively_finalized

    monkeypatch.setattr(service._process, "start", start_then_reenter)
    service.preload(request_id="a21-commit-first")
    service._run_dispatch()
    worker = service._current_worker
    assert worker is not None
    assert starts == ["start"]
    assert worker.process_start_committed
    assert not worker.authoritatively_finalized
    service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
    assert worker.authoritatively_finalized
    assert worker.lifecycle is _WorkerLifecycle.RETIRED
    assert service.is_quiescent()


def test_a21_04_shutdown_after_final_commit_retains_started_worker(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    starts: list[str] = []
    original_commit = service._try_commit_request_start

    def close_after_commit(request, boundary: str) -> bool:
        won = original_commit(request, boundary)
        if boundary == "process-start":
            assert won
            service.shutdown()
        return won

    monkeypatch.setattr(service, "_try_commit_request_start", close_after_commit)
    monkeypatch.setattr(service._process, "start", lambda: starts.append("start"))
    service.preload(request_id="a21-commit-before-close")
    service._run_dispatch()
    worker = service._current_worker
    assert worker is not None
    assert worker.process_start_committed
    assert starts == ["start"]
    assert not worker.authoritatively_finalized
    service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
    assert worker.authoritatively_finalized
    assert service.is_quiescent()


def test_a21_05_shutdown_reentry_before_final_commit_denies_start(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    starts: list[str] = []
    monkeypatch.setattr(service._process, "start", lambda: starts.append("start"))
    original_commit = service._try_commit_request_start

    def reenter_at_commit(request, boundary: str) -> bool:
        if boundary == "process-start":
            service.shutdown()
        return original_commit(request, boundary)

    monkeypatch.setattr(service, "_try_commit_request_start", reenter_at_commit)
    service.preload(request_id="a21-reentry")
    service._run_dispatch()
    worker = service._current_worker
    assert worker is not None
    assert starts == []
    assert worker.authoritatively_finalized
    assert service.is_quiescent()


def test_a21_11_admission_revocation_without_service_shutdown_denies_start(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    starts: list[str] = []
    monkeypatch.setattr(service._process, "start", lambda: starts.append("start"))
    original_assign = service._assign_preload_physical_ownership

    def close_admission_after_assignment(worker, request) -> bool:
        assigned = original_assign(worker, request)
        service.close_admission()
        return assigned

    monkeypatch.setattr(
        service, "_assign_preload_physical_ownership", close_admission_after_assignment
    )
    service.preload(request_id="a21-admission-close")
    service._run_dispatch()
    worker = service._current_worker
    assert worker is not None
    assert starts == []
    assert worker.authoritatively_finalized
    assert service.queued_request_count == 0
    service.shutdown()
    assert service.is_quiescent()


def test_a21_06_denied_worker_is_dead_to_stale_callbacks(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    starts: list[str] = []
    monkeypatch.setattr(service._process, "start", lambda: starts.append("start"))
    original_connect = service._connect_process

    def revoke(worker) -> None:
        original_connect(worker)
        service.shutdown()

    monkeypatch.setattr(service, "_connect_process", revoke)
    service.preload(request_id="a21-stale")
    service._run_dispatch()
    worker = service._current_worker
    assert worker is not None
    assert worker.authoritatively_finalized
    service._on_process_started(worker)
    service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
    service._run_dispatch()
    assert starts == []
    assert worker.authoritatively_finalized
    assert service._generation_transition is None
    assert service.is_quiescent()


def test_a21_07_same_reference_legacy_authorities_are_independent(
    service_factory
) -> None:
    service: TtsService = service_factory()
    first = _QueuedPreloadRequest("a21-a", None)
    second = _QueuedPreloadRequest("a21-b", None)
    service._register_request(first)
    service._register_request(second)
    assert first.legacy_start_authority is not second.legacy_start_authority
    assert service._try_commit_request_start(first, "worker-allocation")
    assert service._try_commit_request_start(second, "worker-allocation")
    first.legacy_start_authority.close()
    assert not service._try_commit_request_start(first, "process-start")
    assert service._try_commit_request_start(second, "process-start")
    service._terminalize_frozen_cancellations((first, second), reason="test_cleanup")
    service.shutdown()
    assert service.is_quiescent()


def test_a21_12_authority_query_is_pure(service_factory) -> None:
    service: TtsService = service_factory()
    request = _QueuedPreloadRequest("a21-query", None)
    service._register_request(request)
    authority = request.legacy_start_authority
    assert authority is not None
    before = (service.worker_generation, service.live_request_count)
    for _ in range(100):
        assert authority.is_open
        assert service._request_admission_open(request)
    assert (service.worker_generation, service.live_request_count) == before
    authority.close()
    for _ in range(100):
        assert not authority.is_open
        assert not service._request_admission_open(request)
    assert (service.worker_generation, service.live_request_count) == before
    service._terminalize_frozen_cancellations((request,), reason="test_cleanup")
    service.shutdown()
    assert service.is_quiescent()


def test_a21_1000_deterministic_start_orderings(service_factory, monkeypatch) -> None:
    service: TtsService = service_factory()
    coordinator = CharacterActivationCoordinator()
    attempt = coordinator.reactivate(
        CharacterActivationPlan("a", "A", "instructions", None, None)
    ).attempt
    assert attempt is not None
    mode = [0]
    starts: list[int] = []
    runtime_losses: list[object] = []
    shutdown_completions: list[None] = []
    service.runtime_lost.connect(runtime_losses.append)
    service.shutdown_finished.connect(lambda: shutdown_completions.append(None))
    legacy_orders: set[int] = set()
    allocations = 0
    denied = 0
    committed = 0
    finalized = 0
    original_commit = service._try_commit_request_start

    def connect_spy(worker) -> None:
        nonlocal allocations
        allocations += 1

        def start_spy() -> None:
            starts.append(worker.generation)

        monkeypatch.setattr(worker.process, "start", start_spy)
        if mode[0] == 1:
            request = worker.startup_request
            assert request is not None
            assert request.legacy_start_authority is not None
            request.legacy_start_authority.close()

    def commit_with_reentry(request, boundary: str) -> bool:
        if mode[0] == 3 and boundary == "process-start":
            authority = request.legacy_start_authority
            assert authority is not None
            authority.close()
        return original_commit(request, boundary)

    monkeypatch.setattr(service, "_connect_process", connect_spy)
    monkeypatch.setattr(service, "_try_commit_request_start", commit_with_reentry)
    for index in range(1000):
        mode[0] = index % 5
        request_id = f"a21-stress-{index}"
        if mode[0] == 4:
            service.preload_character_session(
                request_id=request_id,
                character_session_id=f"session-{index}",
                activation_context=ActivationOwnedTtsRequestContext.capture(
                    attempt,
                    operation_id=request_id,
                    character_session_id=f"session-{index}",
                ),
            )
        else:
            service.preload(request_id=request_id)
            request = tracked_request(service, request_id)
            authority = request.legacy_start_authority
            assert authority is not None
            assert authority.acceptance_order not in legacy_orders
            legacy_orders.add(authority.acceptance_order)
            if mode[0] == 0:
                authority.close()
            service._run_dispatch()
        worker = service._current_worker
        if mode[0] == 0:
            assert service.live_request_count == 0
            assert not service._queue
            continue
        assert worker is not None
        if mode[0] in {1, 3}:
            denied += 1
            assert not worker.process_start_committed
            assert worker.generation not in starts
            assert worker.authoritatively_finalized
            assert worker.lifecycle is _WorkerLifecycle.RETIRED
            service._on_process_started(worker)
            assert worker.authoritatively_finalized
        else:
            committed += 1
            assert worker.process_start_committed
            assert worker.generation in starts
            service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
            assert worker.authoritatively_finalized
        finalized += 1
        assert not service._accepted_requests
        assert not service._queue
        assert service._generation_transition is None
        assert service._output_obligations == {}
        assert worker.lifecycle is _WorkerLifecycle.RETIRED
    assert allocations == 800
    assert denied == 400
    assert committed == 400
    assert finalized == 800
    assert len(legacy_orders) == 800
    assert len(runtime_losses) == 200
    assert len(starts) == committed
    service.shutdown()
    assert service.is_quiescent()
    assert len(shutdown_completions) == 1

    # Separate service instances exercise the one-way shutdown barrier and
    # callback reentry without reopening a service after shutdown.
    for index in range(50):
        closing_service: TtsService = service_factory()
        closing_starts: list[int] = []
        closing_completions: list[None] = []
        closing_service.shutdown_finished.connect(
            lambda: closing_completions.append(None)
        )
        original_connect = closing_service._connect_process

        def close_during_allocation(worker) -> None:
            original_connect(worker)
            monkeypatch.setattr(
                worker.process,
                "start",
                lambda: closing_starts.append(worker.generation),
            )
            closing_service.shutdown()

        monkeypatch.setattr(closing_service, "_connect_process", close_during_allocation)
        closing_service.preload(request_id=f"a21-shutdown-stress-{index}")
        closing_service._run_dispatch()
        worker = closing_service._current_worker
        assert worker is not None
        assert worker.authoritatively_finalized
        assert closing_starts == []
        assert closing_service.is_quiescent()
        assert closing_service._output_obligations == {}
        assert len(closing_completions) == 1
