"""Exact worker stop responsibility across a committed start handoff."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QProcess

from app.models.character_activation import CharacterActivationPlan
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.tts_service import ActivationOwnedTtsRequestContext, TtsService
from test_tts_service import service_factory


def _submit(service: TtsService, name: str, *, activation: bool = False) -> None:
    context = None
    if activation:
        coordinator = CharacterActivationCoordinator()
        attempt = coordinator.reactivate(
            CharacterActivationPlan("a", "A", "instructions", None, None)
        ).attempt
        assert attempt is not None
        context = ActivationOwnedTtsRequestContext.capture(
            attempt, operation_id=name, character_session_id=name
        )
    service.preload_character_session(
        request_id=name,
        character_session_id=name,
        activation_context=context,
    )


@pytest.mark.parametrize("activation", [False, True])
def test_a25_01_02_timeout_stop_resumes_after_handoff(
    service_factory, monkeypatch, activation: bool
) -> None:
    service: TtsService = service_factory()
    process = service._process
    state = [QProcess.ProcessState.NotRunning]
    stops: list[int] = []
    completions: list[object] = []
    service.runtime_lost.connect(completions.append)
    service.runtime_retired.connect(completions.append)
    monkeypatch.setattr(process, "state", lambda: state[0])
    monkeypatch.setattr(process, "terminate", lambda: stops.append(1))

    def start() -> None:
        worker = service._current_worker
        assert worker is not None and worker.start_handoff_in_flight
        service._on_start_timeout(worker)
        transition = service._generation_transition
        assert transition is not None and transition.stop_required
        assert not worker.authoritatively_finalized
        assert stops == []
        state[0] = QProcess.ProcessState.Starting

    monkeypatch.setattr(process, "start", start)
    _submit(service, f"a25-timeout-{activation}", activation=activation)
    worker = service._current_worker
    assert worker is not None
    assert not worker.start_handoff_in_flight
    assert stops == [1]
    assert not worker.authoritatively_finalized
    state[0] = QProcess.ProcessState.NotRunning
    service._on_process_finished(worker, 1, QProcess.ExitStatus.CrashExit)
    assert worker.authoritatively_finalized
    assert sum(
        getattr(event, "physical_retirement_complete", True)
        for event in completions
    ) == 1
    assert service._generation_transition is None
    assert stops == [1]


def test_a25_03_session_retirement_resumes_after_handoff(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    process = service._process
    state = [QProcess.ProcessState.NotRunning]
    stops: list[int] = []
    completions: list[object] = []
    service.runtime_retired.connect(completions.append)
    monkeypatch.setattr(process, "state", lambda: state[0])
    monkeypatch.setattr(process, "terminate", lambda: stops.append(1))

    def start() -> None:
        worker = service._current_worker
        assert worker is not None
        assert service.retire_runtime(
            "character_switch",
            worker_generation=worker.generation,
            character_session_id="a25-session",
        )
        transition = service._generation_transition
        assert transition is not None and transition.stop_required
        assert not worker.authoritatively_finalized
        state[0] = QProcess.ProcessState.Starting

    monkeypatch.setattr(process, "start", start)
    _submit(service, "a25-session")
    worker = service._current_worker
    assert worker is not None and stops == [1]
    state[0] = QProcess.ProcessState.NotRunning
    service._on_process_finished(worker, 0, QProcess.ExitStatus.NormalExit)
    assert worker.authoritatively_finalized
    assert len(completions) == 1


def test_a25_04_failure_and_session_retirement_share_one_stop(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    process = service._process
    state = [QProcess.ProcessState.NotRunning]
    stops: list[int] = []
    completions: list[object] = []
    service.runtime_lost.connect(completions.append)
    service.runtime_retired.connect(completions.append)
    monkeypatch.setattr(process, "state", lambda: state[0])
    monkeypatch.setattr(process, "terminate", lambda: stops.append(1))

    def start() -> None:
        worker = service._current_worker
        assert worker is not None
        service._on_start_timeout(worker)
        assert service.retire_runtime(
            "character_switch",
            worker_generation=worker.generation,
            character_session_id="a25-both",
        )
        state[0] = QProcess.ProcessState.Starting

    monkeypatch.setattr(process, "start", start)
    _submit(service, "a25-both")
    worker = service._current_worker
    assert worker is not None and stops == [1]
    state[0] = QProcess.ProcessState.NotRunning
    service._on_process_finished(worker, 1, QProcess.ExitStatus.CrashExit)
    assert worker.authoritatively_finalized
    assert sum(
        getattr(event, "physical_retirement_complete", True)
        for event in completions
    ) == 1
    assert stops == [1]


def test_a25_05_07_completed_failed_start_is_not_stopped_again(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    process = service._process
    stops: list[int] = []
    completions: list[object] = []
    service.runtime_lost.connect(completions.append)
    service.runtime_retired.connect(completions.append)
    monkeypatch.setattr(process, "terminate", lambda: stops.append(1))

    def failed_start() -> None:
        worker = service._current_worker
        assert worker is not None
        service._on_start_timeout(worker)
        service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
        assert worker.start_handoff_in_flight
        assert not worker.authoritatively_finalized

    monkeypatch.setattr(process, "start", failed_start)
    _submit(service, "a25-failed-to-start")
    worker = service._current_worker
    assert worker is not None and worker.authoritatively_finalized
    assert not worker.start_handoff_in_flight
    assert service._generation_transition is None
    assert stops == []
    assert sum(
        getattr(event, "physical_retirement_complete", True)
        for event in completions
    ) == 1
    service._resolve_committed_start_handoff(worker)
    assert stops == [] and len(completions) == 2


def test_a25_06_handoff_stop_callback_reentry_does_not_duplicate_stop(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    process = service._process
    state = [QProcess.ProcessState.NotRunning]
    stops: list[int] = []
    monkeypatch.setattr(process, "state", lambda: state[0])

    def terminate() -> None:
        stops.append(1)
        worker = service._current_worker
        assert worker is not None
        service.shutdown()
        service._on_shutdown_timeout(worker)
        service._resolve_committed_start_handoff(worker)
        assert stops == [1]

    monkeypatch.setattr(process, "terminate", terminate)

    def start() -> None:
        worker = service._current_worker
        assert worker is not None
        service._on_start_timeout(worker)
        state[0] = QProcess.ProcessState.Starting

    monkeypatch.setattr(process, "start", start)
    _submit(service, "a25-reentry")
    worker = service._current_worker
    assert worker is not None and stops == [1]
    state[0] = QProcess.ProcessState.NotRunning
    service._on_process_finished(worker, 1, QProcess.ExitStatus.CrashExit)
    assert worker.authoritatively_finalized
    assert stops == [1]
    assert service.is_quiescent()


def test_a25_08_synchronous_start_exception_settles_pending_stop(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    process = service._process
    stops: list[int] = []
    monkeypatch.setattr(process, "terminate", lambda: stops.append(1))
    original_commit = service._try_commit_request_start

    def timeout_after_commit(request, boundary: str) -> bool:
        committed = original_commit(request, boundary)
        if committed and boundary == "process-start":
            worker = service._current_worker
            assert worker is not None
            service._on_start_timeout(worker)
            assert worker.start_handoff_in_flight
        return committed

    monkeypatch.setattr(service, "_try_commit_request_start", timeout_after_commit)

    def failed_call() -> None:
        raise RuntimeError("start failed")

    monkeypatch.setattr(process, "start", failed_call)
    _submit(service, "a25-start-exception")
    worker = service._current_worker
    assert worker is not None and worker.authoritatively_finalized
    assert not worker.start_handoff_in_flight
    assert service._generation_transition is None
    assert stops == []


def test_a25_09_revocation_before_commit_has_no_pending_stop(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    starts: list[int] = []
    original_commit = service._try_commit_request_start

    def revoke_before_commit(request, boundary: str) -> bool:
        if boundary == "process-start":
            service.close_admission()
        return original_commit(request, boundary)

    monkeypatch.setattr(service, "_try_commit_request_start", revoke_before_commit)
    monkeypatch.setattr(service._process, "start", lambda: starts.append(1))
    _submit(service, "a25-revoked")
    worker = service._current_worker
    assert worker is not None and worker.authoritatively_finalized
    assert not worker.process_start_committed
    assert not worker.start_handoff_in_flight
    assert starts == [] and service._generation_transition is None


def test_a25_10_stale_callbacks_cannot_resurrect_stop(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    process = service._process
    state = [QProcess.ProcessState.NotRunning]
    stops: list[int] = []
    completions: list[object] = []
    service.runtime_lost.connect(completions.append)
    service.runtime_retired.connect(completions.append)
    monkeypatch.setattr(process, "state", lambda: state[0])
    monkeypatch.setattr(process, "terminate", lambda: stops.append(1))

    def start() -> None:
        worker = service._current_worker
        assert worker is not None
        service._on_start_timeout(worker)
        state[0] = QProcess.ProcessState.Starting

    monkeypatch.setattr(process, "start", start)
    _submit(service, "a25-stale")
    worker = service._current_worker
    assert worker is not None and stops == [1]
    state[0] = QProcess.ProcessState.NotRunning
    service._on_process_finished(worker, 1, QProcess.ExitStatus.CrashExit)
    assert worker.authoritatively_finalized
    completion_count = len(completions)
    service._on_start_timeout(worker)
    service._on_generation_timeout(worker)
    service._on_shutdown_timeout(worker)
    service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
    service._on_process_finished(worker, 1, QProcess.ExitStatus.CrashExit)
    service._on_process_started(worker)
    service._resolve_committed_start_handoff(worker)
    assert stops == [1]
    assert len(completions) == completion_count
    assert service._generation_transition is None


def test_a25_12_pending_stop_blocks_quiescence_until_terminal(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    process = service._process
    state = [QProcess.ProcessState.NotRunning]
    monkeypatch.setattr(process, "state", lambda: state[0])
    monkeypatch.setattr(process, "terminate", lambda: None)

    def start() -> None:
        worker = service._current_worker
        assert worker is not None
        service._on_start_timeout(worker)
        service.shutdown()
        assert not service.is_quiescent()
        state[0] = QProcess.ProcessState.Starting

    monkeypatch.setattr(process, "start", start)
    _submit(service, "a25-quiescence")
    worker = service._current_worker
    assert worker is not None and not service.is_quiescent()
    state[0] = QProcess.ProcessState.NotRunning
    service._on_process_finished(worker, 1, QProcess.ExitStatus.CrashExit)
    assert worker.authoritatively_finalized
    assert service.is_quiescent()


def test_a25_11_same_character_workers_keep_distinct_stop_ownership(
    service_factory, monkeypatch
) -> None:
    first: TtsService = service_factory()
    second: TtsService = service_factory()
    first_state = [QProcess.ProcessState.NotRunning]
    stops_a: list[int] = []
    stops_b: list[int] = []
    monkeypatch.setattr(first._process, "state", lambda: first_state[0])
    monkeypatch.setattr(first._process, "terminate", lambda: stops_a.append(1))
    monkeypatch.setattr(second._process, "terminate", lambda: stops_b.append(1))
    monkeypatch.setattr(second._process, "start", lambda: None)

    def first_start() -> None:
        worker_a = first._current_worker
        assert worker_a is not None
        first._on_start_timeout(worker_a)
        _submit(second, "same-character")
        worker_b = second._current_worker
        assert worker_b is not None
        second._on_process_error(worker_b, QProcess.ProcessError.FailedToStart)
        assert worker_b.authoritatively_finalized
        assert not worker_a.authoritatively_finalized
        first_state[0] = QProcess.ProcessState.Starting

    monkeypatch.setattr(first._process, "start", first_start)
    _submit(first, "same-character")
    worker_a = first._current_worker
    worker_b = second._current_worker
    assert worker_a is not None and worker_b is not None
    assert worker_a is not worker_b
    assert stops_a == [1] and stops_b == []
    first_state[0] = QProcess.ProcessState.NotRunning
    first._on_process_finished(worker_a, 1, QProcess.ExitStatus.CrashExit)
    assert worker_a.authoritatively_finalized
    assert worker_b.authoritatively_finalized


def test_a25_1000_deterministic_handoff_stop_lifecycles(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    mode = [0]
    states: dict[int, list[QProcess.ProcessState]] = {}
    stop_counts: dict[int, int] = {}
    physical_completions: dict[int, int] = {}
    starts = 0
    committed = 0
    denied = 0
    pending = 0
    maximum_in_flight = 0
    original_connect = service._connect_process
    original_commit = service._try_commit_request_start

    def completion(event) -> None:
        if getattr(event, "physical_retirement_complete", True):
            generation = event.worker_generation
            physical_completions[generation] = physical_completions.get(generation, 0) + 1

    service.runtime_lost.connect(completion)
    service.runtime_retired.connect(completion)

    def connect(worker) -> None:
        nonlocal starts
        original_connect(worker)
        state = [QProcess.ProcessState.NotRunning]
        states[worker.generation] = state
        stop_counts[worker.generation] = 0
        monkeypatch.setattr(worker.process, "state", lambda: state[0])

        def terminate() -> None:
            stop_counts[worker.generation] += 1
            if mode[0] == 8:
                service._on_shutdown_timeout(worker)
                service._resolve_committed_start_handoff(worker)

        monkeypatch.setattr(worker.process, "terminate", terminate)

        def start() -> None:
            nonlocal starts
            starts += 1
            assert not worker.authoritatively_finalized
            current_mode = mode[0]
            if current_mode in {0, 1, 2, 4, 8, 9}:
                if current_mode == 2:
                    service._fail_and_force_stop("a25_failure", "injected failure")
                else:
                    service._on_start_timeout(worker)
                if current_mode == 9:
                    for _ in range(3):
                        service._on_start_timeout(worker)
                transition = service._generation_transition
                assert transition is not None and transition.stop_required
                assert not worker.authoritatively_finalized
            if current_mode in {3, 4}:
                assert service.retire_runtime(
                    "character_switch",
                    worker_generation=worker.generation,
                    character_session_id=f"character-{worker.generation % 3}",
                )
            if current_mode == 5:
                service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
                return
            if current_mode == 6:
                raise RuntimeError("injected start failure")
            state[0] = QProcess.ProcessState.Starting

        monkeypatch.setattr(worker.process, "start", start)

    def commit(request, boundary: str) -> bool:
        nonlocal committed, denied, pending, maximum_in_flight
        if boundary == "process-start" and mode[0] == 7:
            authority = request.legacy_start_authority
            assert authority is not None
            authority.close()
        won = original_commit(request, boundary)
        if boundary == "process-start":
            worker = service._current_worker
            assert worker is not None
            if won:
                committed += 1
                assert worker.start_handoff_in_flight
                maximum_in_flight = max(maximum_in_flight, 1)
                if mode[0] == 6:
                    service._on_start_timeout(worker)
                    pending += 1
            else:
                denied += 1
                assert not worker.start_handoff_in_flight
        return won

    monkeypatch.setattr(service, "_connect_process", connect)
    monkeypatch.setattr(service, "_try_commit_request_start", commit)
    for index in range(1000):
        mode[0] = index % 11
        name = f"character-{(service.worker_generation + 1) % 3}"
        _submit(service, name, activation=mode[0] == 1)
        worker = service._current_worker
        assert worker is not None
        if mode[0] in {0, 1, 2, 3, 4, 8, 9}:
            pending += 1
            assert stop_counts[worker.generation] == 1
        if not worker.authoritatively_finalized:
            states[worker.generation][0] = QProcess.ProcessState.NotRunning
            if mode[0] in {10, 3}:
                service._on_process_finished(
                    worker, 0, QProcess.ExitStatus.NormalExit
                )
            else:
                service._on_process_finished(
                    worker, 1, QProcess.ExitStatus.CrashExit
                )
        assert worker.authoritatively_finalized, index
        assert not worker.start_handoff_in_flight, index
        assert service._generation_transition is None, index
        assert service._runtime_retirement is None, index
        assert not service._accepted_requests, index
        assert stop_counts[worker.generation] <= 1, index
        assert physical_completions.get(worker.generation, 0) == 1, index
        service._on_start_timeout(worker)
        assert worker.authoritatively_finalized
    service.shutdown()
    assert service.is_quiescent()
    assert committed == 909
    assert denied == 91
    assert starts == committed
    assert pending > 600
    assert maximum_in_flight == 1
    # Start exceptions settle without creating a physical process.
    assert sum(stop_counts.values()) == pending - 91
    assert len(physical_completions) == 1000
