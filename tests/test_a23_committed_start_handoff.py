"""Deterministic committed worker-start handoff races; no worker is launched."""

from __future__ import annotations

from PySide6.QtCore import QProcess

from app.models.character_activation import CharacterActivationPlan
from app.services.character_activation_coordinator import CharacterActivationCoordinator
from app.services.tts_service import ActivationOwnedTtsRequestContext
from app.services.tts_service import TtsService
from test_tts_service import make_real_character_manager, service_factory


def test_a23_01_exact_session_close_after_commit_waits_for_start_handoff(
    service_factory, monkeypatch, tmp_path
) -> None:
    service: TtsService = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    starts: list[int] = []
    process_state = [QProcess.ProcessState.NotRunning]
    completions: list[object] = []
    service.runtime_retired.connect(completions.append)
    service.runtime_lost.connect(completions.append)
    original_commit = service._try_commit_request_start

    def commit_then_close(request, boundary: str) -> bool:
        won = original_commit(request, boundary)
        if won and boundary == "process-start":
            worker = service._current_worker
            assert worker is not None
            service.close_admission()
            manager.close_session(session)
            assert worker.process.state() == QProcess.ProcessState.NotRunning
            assert not worker.authoritatively_finalized
            assert not manager.runtime_retirement_complete(session)
            assert completions == []
        return won

    monkeypatch.setattr(service, "_try_commit_request_start", commit_then_close)
    def start() -> None:
        starts.append(1)
        process_state[0] = QProcess.ProcessState.Starting

    monkeypatch.setattr(service._process, "start", start)
    monkeypatch.setattr(service._process, "state", lambda: process_state[0])
    session = manager.reserve_session(manager.resolve_activation(profiles["a"]))
    manager.begin_session(session)
    service._run_dispatch()
    worker = service._current_worker
    assert worker is not None
    assert starts == [1]
    assert not worker.authoritatively_finalized
    process_state[0] = QProcess.ProcessState.NotRunning
    service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
    assert worker.authoritatively_finalized
    assert manager.runtime_retirement_complete(session)
    assert len(completions) == 1


def test_a23_03_07_pending_retirement_survives_repeated_observers(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    state = [QProcess.ProcessState.NotRunning]
    starts: list[int] = []
    completions: list[object] = []
    service.runtime_retired.connect(completions.append)
    process = service._process
    monkeypatch.setattr(process, "state", lambda: state[0])
    monkeypatch.setattr(process, "terminate", lambda: None)
    original_commit = service._try_commit_request_start

    def commit_then_retire(request, boundary: str) -> bool:
        won = original_commit(request, boundary)
        if won and boundary == "process-start":
            worker = service._current_worker
            assert worker is not None
            for _ in range(20):
                assert service.retire_runtime(
                    "character_switch",
                    worker_generation=worker.generation,
                    character_session_id="session-a23",
                )
                assert service._generation_transition is not None
                assert not worker.authoritatively_finalized
                assert completions == []
        return won

    def start() -> None:
        starts.append(1)
        state[0] = QProcess.ProcessState.Starting

    monkeypatch.setattr(service, "_try_commit_request_start", commit_then_retire)
    monkeypatch.setattr(process, "start", start)
    service.preload_character_session(
        request_id="a23-repeat", character_session_id="session-a23"
    )
    worker = service._current_worker
    assert worker is not None
    assert starts == [1]
    assert not worker.start_handoff_in_flight
    assert not worker.authoritatively_finalized
    assert completions == []
    state[0] = QProcess.ProcessState.NotRunning
    service._on_process_finished(worker, 0, QProcess.ExitStatus.NormalExit)
    assert worker.authoritatively_finalized
    assert len(completions) == 1
    assert service._generation_transition is None
    assert service._runtime_retirement is None


def test_a23_04_immediate_failed_to_start_waits_for_handoff(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    completions: list[object] = []
    service.runtime_retired.connect(completions.append)
    process = service._process
    original_commit = service._try_commit_request_start

    def commit_then_retire(request, boundary: str) -> bool:
        won = original_commit(request, boundary)
        if won and boundary == "process-start":
            worker = service._current_worker
            assert worker is not None
            assert service.retire_runtime(
                "character_switch",
                worker_generation=worker.generation,
                character_session_id="session-a23",
            )
        return won

    def failed_start() -> None:
        worker = service._current_worker
        assert worker is not None
        service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
        assert worker.start_handoff_in_flight
        assert not worker.authoritatively_finalized
        assert completions == []

    monkeypatch.setattr(service, "_try_commit_request_start", commit_then_retire)
    monkeypatch.setattr(process, "start", failed_start)
    service.preload_character_session(
        request_id="a23-failed", character_session_id="session-a23"
    )
    worker = service._current_worker
    assert worker is not None
    assert worker.authoritatively_finalized
    assert len(completions) == 1
    service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
    assert len(completions) == 1


def test_a23_03_reentrant_start_then_immediate_stop_reclaims_forced_state(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    state = [QProcess.ProcessState.NotRunning]
    completions: list[object] = []
    service.runtime_retired.connect(completions.append)
    process = service._process
    monkeypatch.setattr(process, "state", lambda: state[0])
    monkeypatch.setattr(
        process,
        "terminate",
        lambda: state.__setitem__(0, QProcess.ProcessState.NotRunning),
    )

    def start() -> None:
        worker = service._current_worker
        assert worker is not None
        state[0] = QProcess.ProcessState.Starting
        assert service.retire_runtime(
            "character_switch",
            worker_generation=worker.generation,
            character_session_id="session-a23",
        )
        assert worker.start_handoff_in_flight
        assert not worker.authoritatively_finalized
        assert state[0] == QProcess.ProcessState.NotRunning

    monkeypatch.setattr(process, "start", start)
    service.preload_character_session(
        request_id="a23-start-stop", character_session_id="session-a23"
    )
    worker = service._current_worker
    assert worker is not None
    assert worker.authoritatively_finalized
    assert not worker.start_handoff_in_flight
    assert not service._forced_stopping
    assert len(completions) == 1


def test_a23_05_synchronous_start_exception_resolves_handoff(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    completions: list[object] = []
    service.runtime_retired.connect(completions.append)
    process = service._process
    original_commit = service._try_commit_request_start

    def commit_then_retire(request, boundary: str) -> bool:
        won = original_commit(request, boundary)
        if won and boundary == "process-start":
            worker = service._current_worker
            assert worker is not None
            assert service.retire_runtime(
                "character_switch",
                worker_generation=worker.generation,
                character_session_id="session-a23",
            )
        return won

    def failed_call() -> None:
        raise RuntimeError("injected QProcess start failure")

    monkeypatch.setattr(service, "_try_commit_request_start", commit_then_retire)
    monkeypatch.setattr(process, "start", failed_call)
    service.preload_character_session(
        request_id="a23-exception", character_session_id="session-a23"
    )
    worker = service._current_worker
    assert worker is not None
    assert worker.authoritatively_finalized
    assert not worker.start_handoff_in_flight
    assert len(completions) == 1
    assert service._generation_transition is None


def test_a23_08_revocation_before_commit_creates_no_handoff(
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
    service.preload(request_id="a23-denied")
    service._run_dispatch()
    worker = service._current_worker
    assert worker is not None
    assert starts == []
    assert not worker.process_start_committed
    assert not worker.start_handoff_in_flight
    assert worker.authoritatively_finalized


def test_a23_09_shutdown_after_commit_cannot_finalize_early(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    state = [QProcess.ProcessState.NotRunning]
    starts: list[int] = []
    completions: list[object] = []
    service.runtime_lost.connect(completions.append)
    service.runtime_retired.connect(completions.append)
    original_commit = service._try_commit_request_start
    process = service._process
    monkeypatch.setattr(process, "state", lambda: state[0])

    def shutdown_after_commit(request, boundary: str) -> bool:
        won = original_commit(request, boundary)
        if won and boundary == "process-start":
            worker = service._current_worker
            assert worker is not None
            service.shutdown()
            assert not worker.authoritatively_finalized
            assert not service.is_quiescent()
            assert completions == []
        return won

    def start() -> None:
        starts.append(1)
        state[0] = QProcess.ProcessState.Starting

    monkeypatch.setattr(service, "_try_commit_request_start", shutdown_after_commit)
    monkeypatch.setattr(process, "start", start)
    service.preload_character_session(
        request_id="a23-shutdown", character_session_id="session-a23"
    )
    worker = service._current_worker
    assert worker is not None
    assert starts == [1]
    assert not worker.authoritatively_finalized
    state[0] = QProcess.ProcessState.NotRunning
    service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
    assert worker.authoritatively_finalized
    assert len(completions) == 1
    assert service.is_quiescent()


def test_a23_10_stale_callbacks_do_not_restart_finalized_worker(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    starts: list[int] = []
    monkeypatch.setattr(service._process, "start", lambda: starts.append(1))
    service.preload(request_id="a23-stale")
    service._run_dispatch()
    worker = service._current_worker
    assert worker is not None
    service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
    assert worker.authoritatively_finalized
    service._resolve_committed_start_handoff(worker)
    service._on_process_started(worker)
    service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
    assert starts == [1]
    assert not worker.start_handoff_in_flight
    assert service._generation_transition is None


def test_a23_11_handoff_is_exact_to_worker_and_service(
    service_factory, monkeypatch
) -> None:
    first: TtsService = service_factory()
    second: TtsService = service_factory()
    first_starts: list[int] = []
    second_starts: list[int] = []
    original_commit = first._try_commit_request_start

    def first_commit_then_retire_both(request, boundary: str) -> bool:
        won = original_commit(request, boundary)
        if won and boundary == "process-start":
            worker_a = first._current_worker
            worker_b = second._current_worker
            assert worker_a is not None and worker_b is not None
            assert first.retire_runtime(
                "character_switch",
                worker_generation=worker_a.generation,
                character_session_id="same-character",
            )
            assert second.retire_runtime(
                "character_switch",
                worker_generation=worker_b.generation,
                character_session_id="same-character",
            )
            assert worker_a.start_handoff_in_flight
            assert not worker_a.authoritatively_finalized
            assert worker_b.authoritatively_finalized
        return won

    monkeypatch.setattr(second._process, "start", lambda: second_starts.append(1))
    second.preload_character_session(
        request_id="a23-b", character_session_id="same-character"
    )
    monkeypatch.setattr(first, "_try_commit_request_start", first_commit_then_retire_both)
    monkeypatch.setattr(first._process, "start", lambda: first_starts.append(1))
    first.preload_character_session(
        request_id="a23-a", character_session_id="same-character"
    )
    worker_a = first._current_worker
    assert worker_a is not None
    assert first_starts == [1]
    assert second_starts == [1]
    assert worker_a.authoritatively_finalized
    assert second._current_worker is not worker_a


def test_a23_12_activation_owned_commit_uses_same_handoff(
    service_factory, monkeypatch
) -> None:
    service: TtsService = service_factory()
    coordinator = CharacterActivationCoordinator()
    attempt = coordinator.reactivate(
        CharacterActivationPlan("a", "A", "instructions", None, None)
    ).attempt
    assert attempt is not None
    starts: list[int] = []
    original_commit = service._try_commit_request_start

    def commit_then_retire(request, boundary: str) -> bool:
        won = original_commit(request, boundary)
        if won and boundary == "process-start":
            worker = service._current_worker
            assert worker is not None
            assert worker.start_handoff_in_flight
            assert service.retire_runtime(
                "character_switch",
                worker_generation=worker.generation,
                character_session_id="activation-session",
            )
            assert not worker.authoritatively_finalized
        return won

    monkeypatch.setattr(service, "_try_commit_request_start", commit_then_retire)
    monkeypatch.setattr(service._process, "start", lambda: starts.append(1))
    service.preload_character_session(
        request_id="a23-activation",
        character_session_id="activation-session",
        activation_context=ActivationOwnedTtsRequestContext.capture(
            attempt,
            operation_id="a23-activation",
            character_session_id="activation-session",
        ),
    )
    worker = service._current_worker
    assert worker is not None
    assert starts == [1]
    assert worker.authoritatively_finalized
    assert not worker.start_handoff_in_flight


def test_a23_1000_deterministic_committed_start_retirement_orderings(
    service_factory, monkeypatch
) -> None:
    coordinator = CharacterActivationCoordinator()
    service: TtsService = service_factory()
    starts = 0
    commits = 0
    denied = 0
    finalized = 0
    retirements = 0
    losses = 0
    maximum_in_flight = 0
    current_mode = [0]
    states: dict[int, list[QProcess.ProcessState]] = {}

    def observe_retirement(_event) -> None:
        nonlocal retirements
        retirements += 1

    def observe_loss(_event) -> None:
        nonlocal losses
        losses += 1

    def install_hooks(target: TtsService) -> None:
        original_connect = target._connect_process
        original_commit = target._try_commit_request_start
        target.runtime_retired.connect(observe_retirement)
        target.runtime_lost.connect(observe_loss)

        def retire(worker) -> None:
            for _ in range(10 if current_mode[0] == 6 else 1):
                assert target.retire_runtime(
                    "character_switch",
                    worker_generation=worker.generation,
                    character_session_id=f"character-{worker.generation % 3}",
                )
                assert not worker.authoritatively_finalized

        def connect(worker) -> None:
            nonlocal starts
            original_connect(worker)
            state = [QProcess.ProcessState.NotRunning]
            states[worker.generation] = state
            monkeypatch.setattr(worker.process, "state", lambda: state[0])
            monkeypatch.setattr(worker.process, "terminate", lambda: None)

            def start() -> None:
                nonlocal starts
                assert not worker.authoritatively_finalized
                starts += 1
                mode = current_mode[0]
                if mode == 2:
                    retire(worker)
                if mode == 4:
                    target._on_process_error(
                        worker, QProcess.ProcessError.FailedToStart
                    )
                    assert not worker.authoritatively_finalized
                elif mode == 5:
                    raise RuntimeError("injected start-call failure")
                elif mode in {2, 3, 7, 8}:
                    state[0] = QProcess.ProcessState.Starting

            monkeypatch.setattr(worker.process, "start", start)

        def commit(request, boundary: str) -> bool:
            nonlocal commits, denied, maximum_in_flight
            mode = current_mode[0]
            if mode == 0 and boundary == "process-start":
                authority = request.legacy_start_authority
                assert authority is not None
                authority.close()
            won = original_commit(request, boundary)
            if boundary == "process-start":
                worker = target._current_worker
                assert worker is not None
                if not won:
                    denied += 1
                    assert not worker.start_handoff_in_flight
                else:
                    commits += 1
                    assert worker.start_handoff_in_flight
                    maximum_in_flight = max(maximum_in_flight, 1)
                    if mode in {1, 5, 6, 7}:
                        retire(worker)
                    elif mode == 9:
                        target.shutdown()
                        assert not worker.authoritatively_finalized
                        assert not target.is_quiescent()
            return won

        monkeypatch.setattr(target, "_connect_process", connect)
        monkeypatch.setattr(target, "_try_commit_request_start", commit)

    install_hooks(service)
    for index in range(1000):
        mode = index % 10
        current_mode[0] = mode
        request_id = f"a23-stress-{index}"
        character_session_id = f"character-{(service.worker_generation + 1) % 3}"
        kwargs: dict[str, object] = {
            "request_id": request_id,
            "character_session_id": character_session_id,
        }
        if mode == 7:
            attempt = coordinator.reactivate(
                CharacterActivationPlan("a", "A", "instructions", None, None)
            ).attempt
            assert attempt is not None
            kwargs["activation_context"] = ActivationOwnedTtsRequestContext.capture(
                attempt,
                operation_id=request_id,
                character_session_id=character_session_id,
            )
        service.preload_character_session(**kwargs)
        worker = service._current_worker
        assert worker is not None
        state = states[worker.generation]
        if not worker.authoritatively_finalized:
            state[0] = QProcess.ProcessState.NotRunning
            if mode in {2, 8, 9}:
                service._on_process_finished(
                    worker, 0, QProcess.ExitStatus.NormalExit
                )
            else:
                service._on_process_error(
                    worker, QProcess.ProcessError.FailedToStart
                )
        assert worker.authoritatively_finalized
        assert not worker.start_handoff_in_flight
        assert service._generation_transition is None
        assert service._runtime_retirement is None
        assert not service._accepted_requests
        finalized += 1
        service._on_process_started(worker)
        assert worker.authoritatively_finalized
        if mode == 9:
            assert service.is_quiescent()
            service = service_factory()
            install_hooks(service)

    service.shutdown()
    assert service.is_quiescent()
    assert commits == 900
    assert denied == 100
    assert starts == 900
    assert finalized == 1000
    assert retirements + losses == 1000
    assert maximum_in_flight == 1


def test_a23_02_retirement_reentry_from_start_call_waits_for_handoff(
    service_factory, monkeypatch, tmp_path
) -> None:
    service: TtsService = service_factory()
    manager, profiles = make_real_character_manager(service, tmp_path)
    starts: list[int] = []
    process_state = [QProcess.ProcessState.NotRunning]
    completions: list[object] = []
    service.runtime_retired.connect(completions.append)
    service.runtime_lost.connect(completions.append)

    def start_with_retirement() -> None:
        worker = service._current_worker
        assert worker is not None
        starts.append(worker.generation)
        manager.close_session(session)
        assert not worker.authoritatively_finalized
        assert not manager.runtime_retirement_complete(session)
        assert completions == []
        process_state[0] = QProcess.ProcessState.Starting

    monkeypatch.setattr(service._process, "start", start_with_retirement)
    monkeypatch.setattr(service._process, "state", lambda: process_state[0])
    session = manager.reserve_session(manager.resolve_activation(profiles["a"]))
    manager.begin_session(session)
    service._run_dispatch()
    worker = service._current_worker
    assert worker is not None
    assert starts == [worker.generation]
    process_state[0] = QProcess.ProcessState.NotRunning
    service._on_process_error(worker, QProcess.ProcessError.FailedToStart)
    assert worker.authoritatively_finalized
    assert manager.runtime_retirement_complete(session)
    assert len(completions) == 1
