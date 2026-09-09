from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
import sys
import time

import pytest
from PySide6.QtCore import QCoreApplication, QTimer
from PySide6.QtWidgets import QApplication

from app.services.tts_service import (
    TtsFailure,
    TtsGenerationResult,
    TtsPreloadFailure,
    TtsPreloadResult,
    TtsPreloadState,
    TtsService,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
FAKE_WORKER = PROJECT_ROOT / "tests" / "fixtures" / "fake_tts_worker.py"


class SequenceTimer:
    def __init__(self, values: list[float]) -> None:
        self._values: Iterator[float] = iter(values)

    def __call__(self) -> float:
        return next(self._values)


def wait_until(
    qapp: QApplication,
    predicate: Callable[[], bool],
    *,
    timeout: float = 3.0,
) -> None:
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    assert predicate(), "condition was not reached before timeout"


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
            "generation_timeout_ms": 2_000,
            "start_timeout_ms": 2_000,
            "shutdown_timeout_ms": 1_000,
        }
        options.update(overrides)
        service = TtsService(**options)
        services.append(service)
        return service

    yield make

    for service in services:
        service.shutdown_and_wait()
        QCoreApplication.processEvents()


def test_initial_preload_state_is_not_started(service_factory) -> None:
    service = service_factory()

    assert service.preload_state == TtsPreloadState.NOT_STARTED
    assert service.last_preload_failure is None


def test_preload_transitions_to_ready_and_coalesces_duplicates(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    states: list[TtsPreloadState] = []
    results: list[TtsPreloadResult] = []
    stderr: list[str] = []
    service.preload_state_changed.connect(states.append)
    service.preload_succeeded.connect(results.append)
    service.stderr_received.connect(stderr.append)

    first_id = service.preload(reference_audio, request_id="preload-1")
    duplicate_loading_id = service.preload(reference_audio, request_id="preload-2")

    assert first_id == "preload-1"
    assert duplicate_loading_id == first_id
    assert service.preload_state == TtsPreloadState.LOADING

    wait_until(qapp, lambda: service.preload_state == TtsPreloadState.READY)
    duplicate_ready_id = service.preload(reference_audio, request_id="preload-3")
    qapp.processEvents()

    assert duplicate_ready_id == first_id
    assert states == [TtsPreloadState.LOADING, TtsPreloadState.READY]
    assert results == [TtsPreloadResult(request_id=first_id, already_loaded=False)]
    assert "".join(stderr).count('"type": "preload"') == 1


def test_generate_after_preload_reuses_process_and_marks_first_request_warm(
    qapp: QApplication,
    service_factory,
    reference_audio: Path,
) -> None:
    service = service_factory()
    preload_results: list[TtsPreloadResult] = []
    generation_results: list[TtsGenerationResult] = []
    starts: list[bool] = []
    service.preload_succeeded.connect(preload_results.append)
    service.generation_succeeded.connect(generation_results.append)
    service.process_started.connect(lambda: starts.append(True))

    service.preload(reference_audio)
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
    reference_name: str,
    expected_code: str,
) -> None:
    reference = tmp_path / reference_name
    reference.write_bytes(b"fake reference")
    service = service_factory()
    failures: list[TtsPreloadFailure] = []
    results: list[TtsGenerationResult] = []
    starts: list[bool] = []
    service.preload_failed.connect(failures.append)
    service.generation_succeeded.connect(results.append)
    service.process_started.connect(lambda: starts.append(True))

    service.preload(reference)
    wait_until(qapp, lambda: len(failures) == 1)

    assert service.preload_state == TtsPreloadState.FAILED
    assert service.last_preload_failure == failures[0]
    assert failures[0].code == expected_code
    assert service.is_running

    service.generate("従来のlazy generate", reference)
    wait_until(qapp, lambda: len(results) == 1)

    assert starts == [True]
    assert service.preload_state == TtsPreloadState.READY
    assert service.last_preload_failure is None


@pytest.mark.parametrize(
    ("reference_name", "expected_code"),
    [
        ("__preload_timeout__.wav", "preload_timeout"),
        ("__preload_crash__.wav", "worker_crashed"),
    ],
)
def test_preload_transport_failure_restarts_for_next_generate(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
    reference_name: str,
    expected_code: str,
) -> None:
    reference = tmp_path / reference_name
    reference.write_bytes(b"fake reference")
    service = service_factory(preload_timeout_ms=200)
    failures: list[TtsPreloadFailure] = []
    results: list[TtsGenerationResult] = []
    starts: list[bool] = []
    service.preload_failed.connect(failures.append)
    service.generation_succeeded.connect(results.append)
    service.process_started.connect(lambda: starts.append(True))

    service.preload(reference)
    wait_until(qapp, lambda: len(failures) == 1 and not service.is_running)

    assert failures[0].code == expected_code
    assert service.preload_state == TtsPreloadState.FAILED

    service.generate("新しいworkerでretry", reference)
    wait_until(qapp, lambda: len(results) == 1)

    assert starts == [True, True]
    assert service.preload_state == TtsPreloadState.READY


def test_ready_state_becomes_failed_when_idle_worker_exits(
    qapp: QApplication,
    service_factory,
    tmp_path: Path,
) -> None:
    reference = tmp_path / "__exit_after_preload__.wav"
    reference.write_bytes(b"fake reference")
    service = service_factory()
    states: list[TtsPreloadState] = []
    failures: list[TtsPreloadFailure] = []
    service.preload_state_changed.connect(states.append)
    service.preload_failed.connect(failures.append)

    service.preload(reference)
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
) -> None:
    reference = tmp_path / "__preload_timeout__.wav"
    reference.write_bytes(b"fake reference")
    service = service_factory(preload_timeout_ms=5_000, shutdown_timeout_ms=150)
    generation_failures: list[TtsFailure] = []
    preload_failures: list[TtsPreloadFailure] = []
    shutdowns: list[bool] = []
    service.generation_failed.connect(generation_failures.append)
    service.preload_failed.connect(preload_failures.append)
    service.shutdown_finished.connect(lambda: shutdowns.append(True))

    service.preload(reference)
    service.generate("queued before shutdown", reference)
    wait_until(qapp, lambda: service.is_running)
    service.shutdown()
    service.preload(reference, request_id="after-shutdown-preload")
    service.generate("after shutdown", reference, request_id="after-shutdown-generate")

    wait_until(qapp, lambda: bool(shutdowns) and not service.is_running)

    assert service.preload_state == TtsPreloadState.NOT_STARTED
    assert [failure.code for failure in generation_failures] == [
        "service_shutting_down",
        "service_shutting_down",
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

    service.generate("__error__", reference_audio)
    service.generate("recover", reference_audio)

    wait_until(qapp, lambda: len(failures) == 1 and len(results) == 1)
    assert failures[0].code == "generation_failed"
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

    service.generate(text, reference_audio)

    wait_until(qapp, lambda: len(failures) == 1)
    assert failures[0].code == "protocol_error"
    wait_until(qapp, lambda: not service.is_running)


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
    service.generate("after timeout", reference_audio)
    wait_until(qapp, lambda: len(results) == 1)

    assert failures[0].code == "generation_timeout"
    assert len(starts) == 2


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
