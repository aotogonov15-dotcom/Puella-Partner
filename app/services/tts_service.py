"""Asynchronous client for the persistent Irodori-TTS local worker."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from enum import Enum
import json
import logging
import os
from pathlib import Path
from time import perf_counter
from typing import Any, Callable, Mapping
from uuid import uuid4

from PySide6.QtCore import QObject, QProcess, QTimer, Signal


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TTS_ROOT = PROJECT_ROOT.parent / "Irodori-TTS"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "outputs" / "tts"
DEFAULT_GENERATION_TIMEOUT_MS = 600_000
DEFAULT_START_TIMEOUT_MS = 10_000
DEFAULT_SHUTDOWN_TIMEOUT_MS = 2_000
MAX_STDOUT_BUFFER_BYTES = 1_048_576
MAX_STDERR_TAIL_CHARS = 16_384

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TtsTimingMetrics:
    """Application-side timing metadata for one TTS request."""

    request_started_at: float
    generation_completed_at: float
    app_tts_elapsed_seconds: float
    request_sequence: int
    is_first_request: bool
    worker_startup_required: bool


@dataclass(frozen=True)
class TtsGenerationResult:
    """Successful result returned by the local TTS worker."""

    request_id: str
    output_path: Path
    used_seed: int
    generation_seconds: float
    timing: TtsTimingMetrics | None = None


@dataclass(frozen=True)
class TtsFailure:
    """A TTS-only failure that must not invalidate a text reply."""

    request_id: str
    code: str
    message: str
    timing: TtsTimingMetrics | None = None


class TtsPreloadState(Enum):
    """Model readiness for the persistent TTS worker."""

    NOT_STARTED = "not_started"
    LOADING = "loading"
    READY = "ready"
    FAILED = "failed"


@dataclass(frozen=True)
class TtsPreloadResult:
    """Successful preload acknowledgement returned by the local worker."""

    request_id: str
    already_loaded: bool


@dataclass(frozen=True)
class TtsPreloadFailure:
    """Failure to prepare the TTS runtime without affecting text chat."""

    request_id: str | None
    code: str
    message: str


@dataclass(frozen=True)
class _QueuedGenerationRequest:
    request_id: str
    text: str
    reference_audio: Path
    output_path: Path
    settings: dict[str, Any]
    request_started_at: float
    request_sequence: int
    is_first_request: bool
    worker_startup_required: bool


@dataclass(frozen=True)
class _QueuedPreloadRequest:
    request_id: str
    reference_audio: Path


_QueuedRequest = _QueuedGenerationRequest | _QueuedPreloadRequest


class TtsService(QObject):
    """Own a persistent QProcess and exchange UTF-8 JSON Lines with it."""

    generation_succeeded = Signal(object)
    generation_failed = Signal(object)
    preload_state_changed = Signal(object)
    preload_succeeded = Signal(object)
    preload_failed = Signal(object)
    process_started = Signal()
    stderr_received = Signal(str)
    shutdown_finished = Signal()

    def __init__(
        self,
        *,
        tts_root: Path | str | None = None,
        python_executable: Path | str | None = None,
        output_dir: Path | str = DEFAULT_OUTPUT_DIR,
        worker_arguments: list[str] | None = None,
        generation_timeout_ms: int | None = None,
        preload_timeout_ms: int | None = None,
        start_timeout_ms: int = DEFAULT_START_TIMEOUT_MS,
        shutdown_timeout_ms: int = DEFAULT_SHUTDOWN_TIMEOUT_MS,
        process: QProcess | None = None,
        timer: Callable[[], float] = perf_counter,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)

        configured_root = tts_root or os.getenv("IRODORI_TTS_ROOT") or DEFAULT_TTS_ROOT
        self._tts_root = Path(configured_root).expanduser().resolve(strict=False)
        configured_python = python_executable or os.getenv("IRODORI_TTS_PYTHON")
        self._python_executable = (
            Path(configured_python).expanduser().resolve(strict=False)
            if configured_python
            else self._tts_root / ".venv" / "Scripts" / "python.exe"
        )
        self._output_dir = Path(output_dir).expanduser().resolve(strict=False)
        self._worker_arguments = worker_arguments or ["-m", "irodori_tts.local_worker"]
        self._generation_timeout_ms = self._resolve_generation_timeout(
            generation_timeout_ms
        )
        self._preload_timeout_ms = (
            self._generation_timeout_ms
            if preload_timeout_ms is None
            else max(1, preload_timeout_ms)
        )
        self._start_timeout_ms = max(1, start_timeout_ms)
        self._shutdown_timeout_ms = max(1, shutdown_timeout_ms)
        self._timer = timer

        self._process = process or QProcess(self)
        self._process.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        self._process.started.connect(self._on_process_started)
        self._process.readyReadStandardOutput.connect(self._read_stdout)
        self._process.readyReadStandardError.connect(self._drain_stderr)
        self._process.finished.connect(self._on_process_finished)
        self._process.errorOccurred.connect(self._on_process_error)

        self._start_timer = self._make_timer(self._on_start_timeout)
        self._request_timer = self._make_timer(self._on_generation_timeout)
        self._shutdown_timer = self._make_timer(self._on_shutdown_timeout)
        self._kill_timer = self._make_timer(self._kill_process)

        self._queue: deque[_QueuedRequest] = deque()
        self._active: _QueuedRequest | None = None
        self._stdout_buffer = b""
        self._stderr_tail = ""
        self._closing = False
        self._shutdown_request_id: str | None = None
        self._shutdown_acknowledged = False
        self._shutdown_finished_emitted = False
        self._forced_stopping = False
        self._handling_process_finished = False
        self._request_sequence = 0
        self._preload_state = TtsPreloadState.NOT_STARTED
        self._preload_request_id: str | None = None
        self._last_preload_failure: TtsPreloadFailure | None = None

    @property
    def is_running(self) -> bool:
        return self._process.state() == QProcess.ProcessState.Running

    @property
    def process_id(self) -> int:
        return int(self._process.processId())

    @property
    def worker_startup_required(self) -> bool:
        """Whether the next request must wait for a worker process startup."""

        return (
            self._forced_stopping
            or self._process.state() != QProcess.ProcessState.Running
        )

    @property
    def preload_state(self) -> TtsPreloadState:
        return self._preload_state

    @property
    def last_preload_failure(self) -> TtsPreloadFailure | None:
        return self._last_preload_failure

    @property
    def stderr_tail(self) -> str:
        return self._stderr_tail

    def preload(
        self,
        reference_audio: Path | str,
        *,
        request_id: str | None = None,
    ) -> str:
        """Queue model/runtime initialization without generating audio."""

        request_id = request_id or uuid4().hex
        if self._closing:
            request = _QueuedPreloadRequest(
                request_id=request_id,
                reference_audio=Path(reference_audio).expanduser().resolve(strict=False),
            )
            self._emit_failure(
                request,
                "service_shutting_down",
                "音声生成serviceは終了処理中です。",
            )
            return request_id
        if (
            self._preload_state == TtsPreloadState.LOADING
            and self._preload_request_id is not None
        ):
            return self._preload_request_id
        if (
            self._preload_state == TtsPreloadState.READY
            and self.is_running
            and not self._forced_stopping
        ):
            return self._preload_request_id or request_id

        request = _QueuedPreloadRequest(
            request_id=request_id,
            reference_audio=Path(reference_audio).expanduser().resolve(strict=False),
        )
        self._preload_request_id = request_id

        if not request.reference_audio.is_file():
            self._emit_failure(
                request,
                "missing_reference",
                "参照音声ファイルが見つかりません。",
            )
            return request_id
        if not self._ensure_output_directory(request):
            return request_id

        self._last_preload_failure = None
        self._set_preload_state(TtsPreloadState.LOADING)
        self._queue.append(request)
        self._dispatch_next()
        return request_id

    def generate(
        self,
        text: str,
        reference_audio: Path | str,
        settings: Mapping[str, Any] | None = None,
        *,
        request_id: str | None = None,
    ) -> str:
        """Queue one generation request and return its unique request ID."""

        request_started_at = self._timer()
        self._request_sequence += 1
        request_sequence = self._request_sequence
        request_id = request_id or uuid4().hex
        output_path = self._output_dir / f"{request_id}.wav"
        request = _QueuedGenerationRequest(
            request_id=request_id,
            text=text.strip(),
            reference_audio=Path(reference_audio).expanduser().resolve(strict=False),
            output_path=output_path,
            settings=dict(settings or {}),
            request_started_at=request_started_at,
            request_sequence=request_sequence,
            is_first_request=request_sequence == 1,
            worker_startup_required=self.worker_startup_required,
        )

        if self._closing:
            self._emit_failure(
                request,
                "service_shutting_down",
                "音声生成serviceは終了処理中です。",
            )
            return request_id
        if not request.text:
            self._emit_failure(request, "empty_text", "音声化する文章がありません。")
            return request_id
        if not request.reference_audio.is_file():
            self._emit_failure(
                request,
                "missing_reference",
                "参照音声ファイルが見つかりません。",
            )
            return request_id
        if not self._ensure_output_directory(request):
            return request_id

        self._queue.append(request)
        self._dispatch_next()
        return request_id

    def shutdown(self) -> None:
        """Request graceful asynchronous worker shutdown."""

        if self._closing:
            return
        self._closing = True

        while self._queue:
            self._emit_failure(
                self._queue.popleft(),
                "service_shutting_down",
                "アプリ終了のため音声生成を中止しました。",
            )

        if self._process.state() == QProcess.ProcessState.NotRunning:
            self._set_preload_state(TtsPreloadState.NOT_STARTED)
            self._emit_shutdown_finished_once()
            return

        self._shutdown_timer.start(self._shutdown_timeout_ms)
        if self._process.state() == QProcess.ProcessState.Running and self._active is None:
            self._send_shutdown_request()

    def shutdown_and_wait(self) -> None:
        """Perform a short bounded cleanup during application teardown only."""

        self.shutdown()
        if self._process.state() == QProcess.ProcessState.NotRunning:
            return
        if self._process.waitForFinished(self._shutdown_timeout_ms):
            return
        self._process.terminate()
        if self._process.waitForFinished(750):
            return
        self._process.kill()
        self._process.waitForFinished(750)

    def _make_timer(self, callback: Any) -> QTimer:
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(callback)
        return timer

    def _resolve_generation_timeout(self, configured: int | None) -> int:
        if configured is not None:
            return max(1, configured)

        raw_seconds = os.getenv("IRODORI_TTS_TIMEOUT_SECONDS")
        if raw_seconds is None:
            return DEFAULT_GENERATION_TIMEOUT_MS
        try:
            return max(1, int(float(raw_seconds) * 1000))
        except ValueError:
            logger.warning(
                "Ignoring invalid IRODORI_TTS_TIMEOUT_SECONDS=%r", raw_seconds
            )
            return DEFAULT_GENERATION_TIMEOUT_MS

    def _ensure_output_directory(self, request: _QueuedRequest) -> bool:
        try:
            self._output_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            logger.exception("Failed to create the TTS output directory")
            self._emit_failure(
                request,
                "output_directory_failed",
                "音声出力directoryを作成できませんでした。",
            )
            return False
        return True

    def _dispatch_next(self) -> None:
        if self._handling_process_finished:
            return
        if self._closing:
            if self._active is None and self.is_running:
                self._send_shutdown_request()
            return
        if self._active is not None or not self._queue:
            return

        state = self._process.state()
        if self._forced_stopping:
            if state != QProcess.ProcessState.NotRunning:
                return
            self._forced_stopping = False
        if state == QProcess.ProcessState.NotRunning:
            self._start_process()
            return
        if state == QProcess.ProcessState.Starting:
            return

        self._active = self._queue.popleft()
        self._send_active_request()

    def _start_process(self) -> None:
        if not self._tts_root.is_dir():
            self._fail_all(
                "tts_root_not_found",
                "Irodori-TTS repositoryが見つかりません。",
            )
            return
        if not self._python_executable.is_file():
            self._fail_all(
                "executable_not_found",
                "Irodori-TTS用Python executableが見つかりません。",
            )
            return

        self._stdout_buffer = b""
        self._process.setProgram(str(self._python_executable))
        self._process.setArguments(self._worker_arguments)
        self._process.setWorkingDirectory(str(self._tts_root))
        self._start_timer.start(self._start_timeout_ms)
        self._process.start()

    def _on_process_started(self) -> None:
        self._start_timer.stop()
        self.process_started.emit()
        if self._closing:
            if self._active is None:
                self._send_shutdown_request()
            return
        self._dispatch_next()

    def _send_active_request(self) -> None:
        request = self._active
        if request is None:
            return

        if isinstance(request, _QueuedPreloadRequest):
            payload = {
                "id": request.request_id,
                "type": "preload",
                "reference_audio": str(request.reference_audio),
                "output_dir": str(self._output_dir),
            }
            timeout_ms = self._preload_timeout_ms
        else:
            payload = {
                "id": request.request_id,
                "type": "generate",
                "text": request.text,
                "reference_audio": str(request.reference_audio),
                "output_path": str(request.output_path),
                "settings": request.settings,
            }
            timeout_ms = self._generation_timeout_ms
        try:
            encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        except (TypeError, ValueError):
            logger.exception("TTS request is not JSON serializable")
            self._complete_active_failure(
                "invalid_settings",
                "音声生成settingsをJSONへ変換できませんでした。",
            )
            return

        if self._process.write(encoded) < 0:
            self._protocol_failure("TTS workerへrequestを書き込めませんでした。")
            return
        self._request_timer.start(timeout_ms)

    def _read_stdout(self) -> None:
        self._stdout_buffer += bytes(self._process.readAllStandardOutput())
        if len(self._stdout_buffer) > MAX_STDOUT_BUFFER_BYTES:
            self._protocol_failure("TTS workerのresponseが大きすぎます。")
            return

        while b"\n" in self._stdout_buffer:
            raw_line, self._stdout_buffer = self._stdout_buffer.split(b"\n", 1)
            if not raw_line:
                self._protocol_failure("TTS workerが空のresponseを返しました。")
                return
            try:
                line = raw_line.decode("utf-8", errors="strict")
                response = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._protocol_failure("TTS workerのresponse形式が正しくありません。")
                return
            if not isinstance(response, dict):
                self._protocol_failure("TTS workerのresponseはJSON objectではありません。")
                return
            if not self._handle_response(response):
                return

    def _handle_response(self, response: dict[str, Any]) -> bool:
        response_id = response.get("id")
        if self._shutdown_request_id is not None and self._active is None:
            if response_id != self._shutdown_request_id or response.get("ok") is not True:
                self._protocol_failure("TTS workerのshutdown responseが正しくありません。")
                return False
            self._shutdown_acknowledged = True
            self._shutdown_timer.start(self._shutdown_timeout_ms)
            return True

        request = self._active
        if request is None:
            self._protocol_failure("TTS workerから予期しないresponseを受信しました。")
            return False
        if response_id != request.request_id:
            self._protocol_failure("TTS workerのresponse IDが一致しません。")
            return False

        ok = response.get("ok")
        if not isinstance(ok, bool):
            self._protocol_failure("TTS workerのresponseにokがありません。")
            return False
        if not ok:
            error = response.get("error")
            if not isinstance(error, dict):
                self._protocol_failure("TTS workerのerror responseが正しくありません。")
                return False
            code = error.get("code")
            message = error.get("message")
            if not isinstance(code, str) or not isinstance(message, str):
                self._protocol_failure("TTS workerのerror responseが正しくありません。")
                return False
            self._complete_active_failure(code, message)
            return True

        if isinstance(request, _QueuedPreloadRequest):
            ready = response.get("ready")
            already_loaded = response.get("already_loaded")
            if ready is not True or not isinstance(already_loaded, bool):
                self._protocol_failure("TTS workerのpreload responseが正しくありません。")
                return False

            self._request_timer.stop()
            self._active = None
            self._last_preload_failure = None
            self._set_preload_state(TtsPreloadState.READY)
            self.preload_succeeded.emit(
                TtsPreloadResult(
                    request_id=request.request_id,
                    already_loaded=already_loaded,
                )
            )
            self._dispatch_next()
            return True

        output_path_value = response.get("output_path")
        used_seed = response.get("used_seed")
        generation_seconds = response.get("generation_seconds")
        if (
            not isinstance(output_path_value, str)
            or not isinstance(used_seed, int)
            or isinstance(used_seed, bool)
            or not isinstance(generation_seconds, (int, float))
            or isinstance(generation_seconds, bool)
        ):
            self._protocol_failure("TTS workerのsuccess responseが正しくありません。")
            return False

        output_path = Path(output_path_value).resolve(strict=False)
        if output_path != request.output_path.resolve(strict=False) or not output_path.is_file():
            self._protocol_failure("TTS workerの出力音声を確認できませんでした。")
            return False

        self._request_timer.stop()
        timing = self._complete_timing(request)
        self._active = None
        self._last_preload_failure = None
        self._set_preload_state(TtsPreloadState.READY)
        self.generation_succeeded.emit(
            TtsGenerationResult(
                request_id=request.request_id,
                output_path=output_path,
                used_seed=used_seed,
                generation_seconds=float(generation_seconds),
                timing=timing,
            )
        )
        self._dispatch_next()
        return True

    def _complete_active_failure(self, code: str, message: str) -> None:
        request = self._active
        if request is None:
            return
        self._request_timer.stop()
        self._active = None
        self._emit_failure(request, code, message)
        self._dispatch_next()

    def _send_shutdown_request(self) -> None:
        if self._shutdown_request_id is not None or not self.is_running:
            return
        self._shutdown_request_id = f"shutdown-{uuid4().hex}"
        payload = {
            "id": self._shutdown_request_id,
            "type": "shutdown",
        }
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        if self._process.write(encoded) < 0:
            self._begin_forced_stop()

    def _drain_stderr(self) -> None:
        raw = bytes(self._process.readAllStandardError())
        if not raw:
            return
        text = raw.decode("utf-8", errors="replace")
        self._stderr_tail = (self._stderr_tail + text)[-MAX_STDERR_TAIL_CHARS:]
        logger.info("Irodori-TTS worker: %s", text.rstrip())
        self.stderr_received.emit(text)

    def _on_start_timeout(self) -> None:
        self._fail_and_force_stop(
            "process_start_timeout",
            "TTS workerの起動がtimeoutしました。",
        )

    def _on_generation_timeout(self) -> None:
        if isinstance(self._active, _QueuedPreloadRequest):
            self._fail_and_force_stop(
                "preload_timeout",
                "TTS runtimeの事前読み込みがtimeoutしました。",
            )
            return
        self._fail_and_force_stop(
            "generation_timeout",
            "音声生成がtimeoutしました。",
        )

    def _on_shutdown_timeout(self) -> None:
        self._begin_forced_stop()

    def _on_process_error(self, error: QProcess.ProcessError) -> None:
        if error == QProcess.ProcessError.FailedToStart:
            self._start_timer.stop()
            self._fail_all("process_start_failed", "TTS workerを起動できませんでした。")
            return
        if error in {QProcess.ProcessError.ReadError, QProcess.ProcessError.WriteError}:
            self._protocol_failure("TTS workerとの通信に失敗しました。")

    def _on_process_finished(
        self,
        exit_code: int,
        exit_status: QProcess.ExitStatus,
    ) -> None:
        self._start_timer.stop()
        self._request_timer.stop()
        self._shutdown_timer.stop()
        self._kill_timer.stop()
        self._drain_stderr()
        self._handling_process_finished = True
        if self._process.bytesAvailable():
            self._read_stdout()
        self._handling_process_finished = False

        was_forced = self._forced_stopping
        self._forced_stopping = False
        if not was_forced and not self._closing and (self._active or self._queue):
            code = "unexpected_eof" if exit_code == 0 else "worker_crashed"
            message = (
                "TTS workerがresponseを返さず終了しました。"
                if exit_code == 0
                else "TTS workerが異常終了しました。"
            )
            self._fail_all(code, message)

        if (
            not self._closing
            and not was_forced
            and self._preload_state == TtsPreloadState.READY
        ):
            code = "unexpected_eof" if exit_code == 0 else "worker_crashed"
            message = (
                "TTS workerが終了したため、事前読み込み状態が失われました。"
                if exit_code == 0
                else "TTS workerが異常終了したため、事前読み込み状態が失われました。"
            )
            failure = TtsPreloadFailure(
                request_id=self._preload_request_id,
                code=code,
                message=message,
            )
            self._record_preload_failure(failure)
            self.preload_failed.emit(failure)

        self._active = None
        self._stdout_buffer = b""
        self._shutdown_request_id = None
        if self._closing:
            self._set_preload_state(TtsPreloadState.NOT_STARTED)
            self._emit_shutdown_finished_once()
        elif self._queue:
            QTimer.singleShot(0, self._dispatch_next)

    def _protocol_failure(self, message: str) -> None:
        self._fail_and_force_stop("protocol_error", message)

    def _fail_and_force_stop(self, code: str, message: str) -> None:
        self._forced_stopping = True
        self._fail_all(code, message)
        if self._preload_state == TtsPreloadState.READY:
            failure = TtsPreloadFailure(
                request_id=self._preload_request_id,
                code=code,
                message=message,
            )
            self._record_preload_failure(failure)
            self.preload_failed.emit(failure)
        self._begin_forced_stop()

    def _fail_all(self, code: str, message: str) -> None:
        self._request_timer.stop()
        requests: list[_QueuedRequest] = []
        if self._active is not None:
            requests.append(self._active)
            self._active = None
        requests.extend(self._queue)
        self._queue.clear()
        for request in requests:
            self._emit_failure(request, code, message)

    def _emit_failure(self, request: _QueuedRequest, code: str, message: str) -> None:
        if isinstance(request, _QueuedPreloadRequest):
            failure = TtsPreloadFailure(
                request_id=request.request_id,
                code=code,
                message=message,
            )
            self._record_preload_failure(failure)
            self.preload_failed.emit(failure)
            return

        self.generation_failed.emit(
            TtsFailure(
                request_id=request.request_id,
                code=code,
                message=message,
                timing=self._complete_timing(request),
            )
        )

    def _complete_timing(self, request: _QueuedRequest) -> TtsTimingMetrics:
        if not isinstance(request, _QueuedGenerationRequest):
            raise TypeError("Timing metrics are only available for generation requests")
        generation_completed_at = self._timer()
        return TtsTimingMetrics(
            request_started_at=request.request_started_at,
            generation_completed_at=generation_completed_at,
            app_tts_elapsed_seconds=(
                generation_completed_at - request.request_started_at
            ),
            request_sequence=request.request_sequence,
            is_first_request=request.is_first_request,
            worker_startup_required=request.worker_startup_required,
        )

    def _begin_forced_stop(self) -> None:
        self._forced_stopping = True
        if self._process.state() == QProcess.ProcessState.NotRunning:
            if self._closing:
                self._emit_shutdown_finished_once()
            return
        self._process.terminate()
        self._kill_timer.start(1_000)

    def _kill_process(self) -> None:
        if self._process.state() != QProcess.ProcessState.NotRunning:
            self._process.kill()

    def _emit_shutdown_finished_once(self) -> None:
        if self._shutdown_finished_emitted:
            return
        self._shutdown_finished_emitted = True
        self.shutdown_finished.emit()

    def _record_preload_failure(self, failure: TtsPreloadFailure) -> None:
        self._last_preload_failure = failure
        self._set_preload_state(TtsPreloadState.FAILED)

    def _set_preload_state(self, state: TtsPreloadState) -> None:
        if self._preload_state == state:
            return
        self._preload_state = state
        self.preload_state_changed.emit(state)
