"""Product worker admission probes; no real backend is executed."""

from pathlib import Path
import sys

import pytest
from PySide6.QtCore import QProcess

from app.services.tts_service import (
    ActivationOwnedTtsRequestContext,
    TtsCharacterVoice,
    TtsFakeWorkerLaunch,
    TtsPreloadPhysicalState,
    TtsService,
    _QueuedPreloadRequest,
)
from test_tts_service import make_real_character_manager, service_factory, wait_until


@pytest.fixture
def guarded_service(qapp, tmp_path, monkeypatch):
    services = []
    calls = []

    class ImportProbe:
        def find_spec(self, fullname, path=None, target=None):
            if fullname.split(".")[0] in {"irodori_tts", "torch", "torchaudio", "silentcipher", "openai"}:
                calls.append("dangerous_import")
                raise AssertionError("real backend import prohibited")

    probe = ImportProbe()
    sys.meta_path.insert(0, probe)

    def make(**options):
        configuration = dict(tts_root=tmp_path, python_executable=sys.executable,
                             output_dir=tmp_path / f"output-{len(services)}")
        configuration.update(options)
        service = TtsService(**configuration)
        # This spy is mandatory even on the pre-fix code: never execute real TTS.
        monkeypatch.setattr(service._process, "start", lambda: calls.append("start"))
        services.append(service)
        return service

    yield make, calls
    sys.meta_path.remove(probe)
    for service in services:
        service.shutdown_and_wait()
        service.deleteLater()


@pytest.mark.parametrize("operation", ["preload", "generate"])
@pytest.mark.parametrize("configuration", [
    {},
    {"worker_arguments": []},
    {"worker_arguments": ["--fake"]},
    {"worker_arguments": ["-m", "unrecognized_worker"]},
    {"worker_arguments": [str(Path(__file__).parent / "fixtures/fake_tts_worker.py")]},
    {"worker_environment": {"PUELLA_TTS_BACKEND": "fake", "IRODORI_TTS_FAKE": "1"}},
])
def test_untrusted_launch_rejected_before_output_or_process(
    guarded_service, operation, configuration,
):
    make, calls = guarded_service
    service = make(**configuration)
    failures, successes = [], []
    signal = service.preload_failed if operation == "preload" else service.generation_failed
    signal.connect(failures.append)
    service.preload_succeeded.connect(successes.append)
    service.generation_succeeded.connect(successes.append)
    if operation == "preload":
        service.preload(request_id="denied")
    else:
        service.generate("synthetic", no_ref=True, request_id="denied")
    # Drive the dispatch synchronously, so absence of a start is substantive.
    service._run_dispatch()
    assert not service._output_dir.exists()
    assert calls == []
    assert len(failures) == 1
    assert failures[0].code == "worker_not_admitted"
    assert failures[0].stage == "worker_admission"
    assert successes == []
    assert service.worker_generation == 0
    assert service._current_worker is None
    assert service._owned_wavs is None
    assert service.live_request_count == 0


def test_direct_start_boundary_rejects_untrusted_queue(guarded_service):
    make, calls = guarded_service
    service = make()
    request = _QueuedPreloadRequest("direct", None)
    failures = []
    service.preload_failed.connect(failures.append)
    service._register_request(request)
    service._queue.append(request)
    service._start_process()
    assert calls == []
    assert service.worker_generation == 0
    assert len(failures) == 1
    assert failures[0].code == "worker_not_admitted"


def test_denied_preload_has_canonical_unallocated_receipt(guarded_service):
    make, calls = guarded_service
    service = make()
    failures = []
    service.preload_failed.connect(failures.append)
    acceptance = service.preload_character_session(request_id="denied", character_session_id="session")
    assert not acceptance.accepted
    assert acceptance.worker_generation is None
    assert acceptance.physical_state is TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED
    receipt = acceptance.completion_receipt
    assert receipt is not None and receipt.terminal
    assert receipt.worker_generation is None
    assert receipt.physical_state is acceptance.physical_state
    assert failures[0].worker_generation is None
    assert not failures[0].retirement_required
    assert calls == []


def test_default_product_configuration_is_denied(qapp, tmp_path, monkeypatch):
    service = TtsService(output_dir=tmp_path / "never-created")
    calls, failures = [], []
    monkeypatch.setattr(service._process, "start", lambda: calls.append("start"))
    service.preload_failed.connect(failures.append)
    service.preload()
    assert failures[0].code == "worker_not_admitted"
    assert not service._output_dir.exists()
    assert calls == [] and service.worker_generation == 0
    service.shutdown_and_wait()


@pytest.mark.parametrize("admission", [None, "fake", True, object(), TtsFakeWorkerLaunch("unknown")])
def test_missing_invalid_or_ambiguous_admission_is_closed(guarded_service, admission):
    make, calls = guarded_service
    options = TtsFakeWorkerLaunch.contract_tests().tts_options()
    options["fake_worker_launch"] = admission
    service = make(**options)
    failures = []
    service.preload_failed.connect(failures.append)
    service.preload()
    assert failures[0].code == "worker_not_admitted"
    assert not service._output_dir.exists() and calls == []


@pytest.mark.parametrize("field,value", [
    ("worker_arguments", ["-m", "irodori_tts.local_worker", "--fake"]),
    ("worker_arguments", ["-c", "import irodori_tts.local_worker"]),
    ("worker_environment", {"PUELLA_TTS_BACKEND": "fake"}),
    ("worker_cwd", Path.cwd().parent),
    ("python_executable", Path(__file__)),
])
def test_fake_recipe_cannot_authorize_modified_launch(guarded_service, field, value):
    make, calls = guarded_service
    options = TtsFakeWorkerLaunch.contract_tests().tts_options()
    options[field] = value
    service = make(**options)
    failures = []
    service.preload_failed.connect(failures.append)
    service.preload()
    assert failures[0].code == "worker_not_admitted"
    assert not service._output_dir.exists() and calls == []


def test_verdict_exception_is_closed_and_does_not_expose_values(guarded_service, monkeypatch):
    make, calls = guarded_service
    options = TtsFakeWorkerLaunch.contract_tests().tts_options()
    service = make(**options)
    failures = []
    service.preload_failed.connect(failures.append)

    def broken(_self):
        raise OSError("synthetic-secret-value")

    monkeypatch.setattr(TtsFakeWorkerLaunch, "tts_options", broken)
    service.preload()
    assert failures[0].code == "worker_not_admitted"
    assert "synthetic-secret-value" not in failures[0].message
    assert not service._output_dir.exists() and calls == []


def test_path_probe_exception_is_typed_and_closed(guarded_service, monkeypatch):
    make, calls = guarded_service
    service = make(**TtsFakeWorkerLaunch.contract_tests().tts_options())
    failures = []
    service.preload_failed.connect(failures.append)
    original = Path.is_file

    def probe(path):
        if path == service._python_executable:
            raise OSError("synthetic-private-diagnostic")
        return original(path)

    monkeypatch.setattr(Path, "is_file", probe)
    service.preload()
    assert failures[0].code == "worker_not_admitted"
    assert "synthetic-private-diagnostic" not in failures[0].message
    assert not service._output_dir.exists() and calls == []


def test_generation_rechecks_after_reference_callbacks_before_output(guarded_service, monkeypatch):
    make, calls = guarded_service
    service = make(**TtsFakeWorkerLaunch.contract_tests().tts_options())
    failures = []
    service.generation_failed.connect(failures.append)
    original = service._activate_reference

    def change_configuration(reference):
        original(reference)
        service._worker_arguments = ["-m", "irodori_tts.local_worker"]

    monkeypatch.setattr(service, "_activate_reference", change_configuration)
    service.generate("synthetic", no_ref=True)
    assert failures[0].code == "worker_not_admitted"
    assert not service._output_dir.exists() and calls == []
    assert service._owned_wavs is None


@pytest.mark.parametrize("operation", ["shutdown", "switch"])
def test_final_admission_is_followed_by_fresh_exact_authority(
    guarded_service, monkeypatch, operation,
):
    from app.models.character_activation import CharacterActivationPlan
    from app.services.character_activation_coordinator import CharacterActivationCoordinator

    make, calls = guarded_service
    service = make(**TtsFakeWorkerLaunch.contract_tests().tts_options())
    coordinator = CharacterActivationCoordinator()
    attempt = coordinator.reactivate(CharacterActivationPlan("a", "A", "test", None, None)).attempt
    assert attempt is not None
    original = service._worker_launch_admitted
    observed = []

    def verdict(process=None):
        allowed = original(process)
        if process is not None and not observed:
            observed.append(allowed)
            if operation == "shutdown":
                service.shutdown()
            else:
                attempt.admission.close(attempt.activation_id)
        return allowed

    monkeypatch.setattr(service, "_worker_launch_admitted", verdict)
    acceptance = service.preload_character_session(
        request_id="boundary", character_session_id="session",
        activation_context=ActivationOwnedTtsRequestContext.capture(
            attempt, operation_id="boundary", character_session_id="session"),
    )
    assert observed == [True]
    assert calls == []
    assert service._process.state() == QProcess.ProcessState.NotRunning
    assert acceptance.completion_receipt.terminal
    assert service.live_request_count == 0


def test_final_process_configuration_is_checked(guarded_service, monkeypatch):
    make, calls = guarded_service
    service = make(**TtsFakeWorkerLaunch.contract_tests().tts_options())
    original = service._process.setWorkingDirectory

    def tamper(cwd):
        original(cwd)
        service._process.setArguments(["-m", "irodori_tts.local_worker"])

    monkeypatch.setattr(service._process, "setWorkingDirectory", tamper)
    failures = []
    service.preload_failed.connect(failures.append)
    acceptance = service.preload_character_session(request_id="tampered", character_session_id="session")
    assert calls == []
    assert failures[0].code == "worker_not_admitted"
    assert acceptance.completion_receipt.terminal


def test_synchronous_failure_reentry_receipts_are_exact(guarded_service):
    make, calls = guarded_service
    service = make()
    failures, returns = [], []

    def reenter(failure):
        failures.append(failure)
        if failure.request_id == "outer":
            returns.append(service.preload_character_session(request_id="inner", character_session_id="new"))

    service.preload_failed.connect(reenter)
    outer = service.preload_character_session(request_id="outer", character_session_id="old")
    assert [failure.request_id for failure in failures] == ["outer", "inner"]
    assert outer.completion_receipt is not returns[0].completion_receipt
    assert all(value.completion_receipt.terminal for value in (outer, *returns))
    assert service.live_request_count == 0 and calls == []
    assert service.worker_generation == 0


def test_nonstandard_argument_equality_cannot_spoof_fake_before_output(guarded_service):
    class SpoofArguments(list):
        def __eq__(self, other):
            return True

    make, calls = guarded_service
    options = TtsFakeWorkerLaunch.contract_tests().tts_options()
    options["worker_arguments"] = SpoofArguments(["-m", "irodori_tts.local_worker"])
    service = make(**options)
    failures = []
    service.preload_failed.connect(failures.append)
    service.preload()
    assert failures[0].code == "worker_not_admitted"
    assert not service._output_dir.exists() and calls == []


def test_claim_and_prepare_are_denied_without_dispatch(guarded_service, tmp_path):
    make, calls = guarded_service
    service = make()
    failures = []
    service.character_claim_failed.connect(failures.append)
    service.prepare_failed.connect(failures.append)
    service.claim_character("session", "runtime", TtsCharacterVoice.base(), worker_generation=1)
    service.prepare_voice(tmp_path / "synthetic.wav")
    assert [failure.code for failure in failures] == ["worker_not_admitted"] * 2
    assert not service._output_dir.exists() and calls == []


def test_denial_does_not_erase_an_existing_worker_owner(qapp, service_factory):
    service = service_factory()
    successes, failures = [], []
    service.preload_succeeded.connect(successes.append)
    service.preload_failed.connect(failures.append)
    original = service.preload_character_session(request_id="owned", character_session_id="old")
    wait_until(qapp, lambda: bool(successes))
    worker = service._current_worker
    receipt = original.completion_receipt
    assert receipt.worker_generation == worker.generation
    assert receipt.physical_state is TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
    service._worker_arguments = ["-m", "irodori_tts.local_worker"]
    denied = service.preload_character_session(request_id="other", character_session_id="new")
    assert failures[-1].code == "worker_not_admitted"
    assert denied.physical_state is TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED
    assert denied.completion_receipt is not receipt
    assert service._current_worker is worker and service.is_running
    assert receipt.worker_generation == worker.generation
    assert receipt.physical_state is TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
    service.shutdown_and_wait()
    assert receipt.physical_state is TtsPreloadPhysicalState.PHYSICALLY_SETTLED


def test_ready_reuse_cannot_skip_admission(qapp, service_factory):
    service = service_factory()
    successes, failures = [], []
    service.preload_succeeded.connect(successes.append)
    service.preload_failed.connect(failures.append)
    service.preload(request_id="first")
    wait_until(qapp, lambda: bool(successes))
    worker = service._current_worker
    service._fake_worker_launch = None
    service.preload(request_id="denied-reuse")
    assert [failure.request_id for failure in failures] == ["denied-reuse"]
    assert failures[0].code == "worker_not_admitted"
    assert service._current_worker is worker and service.worker_generation == 1


def test_queued_request_rechecks_admission_before_allocation(guarded_service):
    make, calls = guarded_service
    service = make(**TtsFakeWorkerLaunch.contract_tests().tts_options())
    failures = []
    service.preload_failed.connect(failures.append)
    service.preload(request_id="queued")
    service._fake_worker_launch = None
    service._run_dispatch()
    assert calls == [] and service.worker_generation == 0
    assert failures[0].code == "worker_not_admitted"
    assert service.live_request_count == 0


@pytest.mark.parametrize("reentrant_switch", [False, True])
def test_session_denial_reaches_current_ui_and_stale_failure_cannot_replace_text_only(
    qapp, guarded_service, tmp_path, monkeypatch, reentrant_switch,
):
    from app.main_window import MainWindow
    from app.models.character_activation import CharacterActivationPlan, FailedSnapshot
    from app.models.character_session import CharacterSessionState
    from app.services.character_activation_coordinator import CharacterActivationCoordinator
    from app.services.character_activation_orchestrator import CharacterActivationOrchestrator
    from test_main_window import FakeAudioPlayer, FakeChatService, SyncThreadPool

    make, calls = guarded_service
    service = make()
    manager, profiles = make_real_character_manager(service, tmp_path)
    coordinator = CharacterActivationCoordinator()
    holder, snapshots, failed_sessions = {}, [], []
    text_plan = CharacterActivationPlan("b", "B", "synthetic", None, None)

    def before_window(snapshot):
        if isinstance(snapshot, FailedSnapshot):
            snapshots.append(snapshot)
            if reentrant_switch and len(snapshots) == 1:
                holder["orchestrator"].reactivate(text_plan)

    coordinator.state_changed.connect(before_window)
    player = FakeAudioPlayer()
    window = MainWindow(character_profile=profiles["a"], activation_coordinator=coordinator,
                        tts_service=service, audio_player=player,
                        chat_service=FakeChatService(replies=["synthetic assistant reply"]),
                        thread_pool=SyncThreadPool())
    orchestrator = CharacterActivationOrchestrator(
        coordinator, manager, chat_owner=window, speech_owner=window.speech_pipeline,
        playback_queue=window.audio_playback_queue,
    )
    holder["orchestrator"] = orchestrator
    original_reserve = manager.reserve_session

    def reserve(plan):
        session = original_reserve(plan)
        failed_sessions.append(session)
        return session

    monkeypatch.setattr(manager, "reserve_session", reserve)
    downstream = []
    monkeypatch.setattr(service, "claim_character", lambda *a, **k: downstream.append("claim"))
    monkeypatch.setattr(service, "prepare_voice", lambda *a, **k: downstream.append("prepare"))
    failures = []
    service.preload_failed.connect(failures.append)
    try:
        orchestrator.reactivate(manager.resolve_activation(profiles["a"]))
        wait_until(qapp, lambda: bool(snapshots))
        failed = failed_sessions[0]
        assert failed.failure.code == "worker_not_admitted"
        assert failed.state is CharacterSessionState.FAILED
        assert manager.runtime_retirement_complete(failed)
        assert downstream == []
        if not reentrant_switch:
            assert window.statusBar().currentMessage().startswith("a:")
            assert "未承認" in window.statusBar().currentMessage()
            orchestrator.reactivate(text_plan)
        wait_until(qapp, lambda: coordinator.current is not None)
        current = coordinator.current
        assert current.plan.character_id == "b"
        assert window.chat_activation is current
        service.preload_failed.emit(failures[0])
        service.preload_failed.emit(failures[0])
        window._on_activation_state_changed(snapshots[0])
        assert coordinator.current is current and window.chat_activation is current
        assert "未承認" not in window.statusBar().currentMessage()
        window.message_input.setText("synthetic user input")
        window.send_current_message()
        assert "synthetic assistant reply" in window.history_edit.toPlainText()
        assert window.persistence_product is None
        assert player.paths == [] and downstream == []
        assert calls == [] and service.worker_generation == 0
        assert service._owned_wavs is None and not service._output_dir.exists()
    finally:
        coordinator.begin_shutdown()
        service.shutdown_and_wait()
        window.deleteLater()


def test_configuration_change_in_exact_start_predicate_is_rejected(guarded_service, monkeypatch):
    from app.models.character_activation import CharacterActivationPlan
    from app.services.character_activation_coordinator import CharacterActivationCoordinator

    make, calls = guarded_service
    service = make(**TtsFakeWorkerLaunch.contract_tests().tts_options())
    coordinator = CharacterActivationCoordinator()
    attempt = coordinator.reactivate(CharacterActivationPlan("a", "A", "test", None, None)).attempt
    original = ActivationOwnedTtsRequestContext.try_commit

    def commit(context, boundary):
        result = original(context, boundary)
        if boundary == "process-start":
            service._worker_arguments = ["-m", "irodori_tts.local_worker"]
        return result

    monkeypatch.setattr(ActivationOwnedTtsRequestContext, "try_commit", commit)
    failures = []
    service.preload_failed.connect(failures.append)
    acceptance = service.preload_character_session(
        request_id="predicate", character_session_id="session",
        activation_context=ActivationOwnedTtsRequestContext.capture(
            attempt, operation_id="predicate", character_session_id="session"),
    )
    assert calls == []
    assert failures[0].code == "worker_not_admitted"
    assert acceptance.completion_receipt.terminal
