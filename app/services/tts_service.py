"""Asynchronous client for the persistent Irodori-TTS local worker."""

from __future__ import annotations

import json
import logging
import ntpath
import os
import re
import sys
import time
import math
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from pathlib import Path
from threading import RLock, get_ident
from time import perf_counter
from typing import Any
from uuid import uuid4

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QProcess, QThread, QTimer, Signal
from shiboken6 import isValid

from app.models.character_activation import (
    ActivationId,
    ExactActivationAdmission,
    ExactVoiceStartAuthority,
)
from app.services.owned_wav_registry import (
    DEFAULT_CLEANUP_RETRY_DELAYS_MS,
    OwnedWavFact,
    OwnedWavHandoffAck,
    OwnedWavLimitExceeded,
    OwnedWavRecord,
    OwnedWavRegistry,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TTS_ROOT = PROJECT_ROOT.parent / "Irodori-TTS"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "outputs" / "tts"
DEFAULT_GENERATION_TIMEOUT_MS = 600_000
DEFAULT_START_TIMEOUT_MS = 10_000
DEFAULT_SHUTDOWN_TIMEOUT_MS = 2_000
MAX_STDOUT_BUFFER_BYTES = 1_048_576
MAX_STDERR_TAIL_CHARS = 16_384
PREPARED_VOICE_CAPABILITY = "prepared_voice_handles"
CHARACTER_SESSIONS_CAPABILITY = "character_sessions"
NO_REF_CAPABILITY = "no_ref"
REQUIRED_CHARACTER_SESSION_CAPABILITIES = frozenset(
    {
        CHARACTER_SESSIONS_CAPABILITY,
        PREPARED_VOICE_CAPABILITY,
        NO_REF_CAPABILITY,
    }
)
EXPLICIT_CHARACTER_SESSION_PROTOCOL_VERSION = 4
EXPLICIT_CHARACTER_SESSION_MODE = "explicit"
_REFERENCE_PREPROCESSING_DEFAULTS: dict[str, object] = {
    "ref_normalize_db": -16.0,
    "ref_ensure_max": True,
    "max_ref_seconds": 30.0,
}

logger = logging.getLogger(__name__)
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
WORKER_ADMISSION_CODE = "worker_not_admitted"
WORKER_ADMISSION_MESSAGE = "実TTS workerは未承認のため起動できません。テキストのみで利用できます。"


@dataclass(frozen=True, slots=True)
class TtsFakeWorkerLaunch:
    """Code-only recipes for the two existing first-party, stdlib-only Fakes.

    No recipe accepts an interpreter, entrypoint, or arbitrary command. Merely
    supplying matching arguments/environment to TtsService is not admission.
    Repository source and the running interpreter remain trusted dependencies;
    this is not a sandbox for hostile Python code or filesystem replacement.
    """

    kind: str
    root: Path | None = None
    environment: tuple[tuple[str, str], ...] | None = None

    @classmethod
    def contract_tests(cls) -> TtsFakeWorkerLaunch:
        return cls("contract_tests")

    @classmethod
    def native_contract_tests(cls) -> TtsFakeWorkerLaunch:
        return cls("native_contract_tests")

    @classmethod
    def prepared_native_contract_tests(cls) -> TtsFakeWorkerLaunch:
        return cls("prepared_native_contract_tests")

    @classmethod
    def isolated_smoke(cls, root: Path, environment: Mapping[str, str]) -> TtsFakeWorkerLaunch:
        return cls("isolated_smoke", root.resolve(), tuple(sorted(environment.items())))

    def tts_options(self) -> dict[str, Any]:
        if self.kind in {"native_contract_tests","prepared_native_contract_tests"} and self.root is None and self.environment is None:
            from app.services.tts_native_transport import native_fake_options
            python, arguments, cwd, environment = native_fake_options()
            options = dict(tts_root=cwd, python_executable=python, worker_arguments=arguments,
                        worker_cwd=cwd, worker_environment=environment,
                        fake_worker_launch=self, native_transport=True)
            if self.kind=='prepared_native_contract_tests':
                options.update(start_timeout_ms=10000,preload_timeout_ms=600000,generation_timeout_ms=600000)
            return options
        if self.kind == "contract_tests" and self.root is None and self.environment is None:
            source = PROJECT_ROOT / "tests" / "fixtures" / "fake_tts_worker.py"
            cwd = PROJECT_ROOT
            arguments = ["-I", "-B", "-S", str(source)]
            environment = None
        elif self.kind == "isolated_smoke" and self.root is not None and self.environment is not None:
            if not self.root.is_absolute():
                raise ValueError("absolute isolated root required")
            source = PROJECT_ROOT / "app" / "smoke" / "worker_bootstrap.py"
            cwd = self.root / "worker"
            arguments = ["-I", "-B", "-S", str(source), "--fake", str(self.root)]
            environment = dict(self.environment)
        else:
            raise ValueError("unknown Fake launch recipe")
        if not source.is_file():
            raise ValueError("first-party Fake source unavailable")
        return dict(tts_root=cwd, python_executable=Path(sys.executable).resolve(),
                    worker_arguments=arguments, worker_cwd=cwd,
                    worker_environment=environment, fake_worker_launch=self)


@dataclass(frozen=True)
class _FrozenSnapshotValue:
    kind: str
    value: object


def _freeze_snapshot_value(value: object) -> _FrozenSnapshotValue:
    """Keep supported scalar configuration immutable without validating it."""

    if value is None or isinstance(value, (bool, int, float, str)):
        return _FrozenSnapshotValue(type(value).__qualname__, value)
    return _FrozenSnapshotValue("unsupported", repr(value))


def _thaw_snapshot_value(value: object) -> object:
    # Unsupported mutable values are deliberately sent back as an invalid scalar;
    # the worker remains authoritative for reference preprocessing validation.
    if isinstance(value, _FrozenSnapshotValue):
        return value.value
    return value


def _optional_response_string(
    response: Mapping[str, Any],
    name: str,
    *,
    allow_none: bool = True,
) -> str | None:
    if name not in response:
        return None
    value = response[name]
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _optional_response_bool(
    response: Mapping[str, Any],
    name: str,
) -> bool | None:
    if name not in response:
        return None
    value = response[name]
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a boolean")
    return value


def _optional_error_string(error: Mapping[str, Any], name: str) -> str | None:
    value = error.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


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
class TtsAcceptedRequestIdentity:
    """Immutable identity assigned only after a generation request is accepted."""

    request_id: str
    reservation_key: str


class TtsOutputCleanupState(Enum):
    UNRESOLVED = "unresolved"
    ACCEPTED = "accepted"
    COMPLETED = "completed"


class TtsOutputCleanupReceipt:
    """Exact output fact retained by a consumer after TTS reclaims its record."""

    __slots__ = ("_identity", "_state")

    def __init__(self, identity: TtsAcceptedRequestIdentity) -> None:
        self._identity = identity
        self._state = TtsOutputCleanupState.UNRESOLVED

    @property
    def identity(self) -> TtsAcceptedRequestIdentity:
        return self._identity

    @property
    def state(self) -> TtsOutputCleanupState:
        return self._state

    def _accept(self) -> None:
        if self._state is TtsOutputCleanupState.UNRESOLVED:
            self._state = TtsOutputCleanupState.ACCEPTED

    def _complete(self) -> None:
        self._state = TtsOutputCleanupState.COMPLETED


@dataclass(frozen=True, eq=False)
class TtsSubmissionToken:
    """Opaque identity for one exact caller invocation of generate()."""


@dataclass(frozen=True)
class ActivationOwnedTtsRequestContext:
    """Immutable exact-attempt ownership captured by activation TTS work."""

    activation_id: ActivationId
    admission: ExactActivationAdmission
    operation_id: str
    character_session_id: str | None = None
    voice_authority: ExactVoiceStartAuthority | None = None
    chat_request: object | None = field(default=None, repr=False)
    initialization_deadline: float | None = None

    def __post_init__(self) -> None:
        if self.initialization_deadline is not None and (
                type(self.initialization_deadline) not in (int,float)
                or not math.isfinite(self.initialization_deadline)):
            raise ValueError('finite initialization deadline required')
        if self.chat_request is not None:
            from app.services.activation_owned_chat import ActivationOwnedChatRequest
            if (type(self.chat_request) is not ActivationOwnedChatRequest
                    or self.chat_request.activation_id != self.activation_id
                    or self.chat_request.admission is not self.admission):
                raise ValueError("TTS exact Chat context mismatch")
        if self.admission.activation_id != self.activation_id:
            raise ValueError("TTS activation context capability mismatch")
        if self.voice_authority is not None and (
            self.voice_authority.activation_id != self.activation_id
            or self.voice_authority.admission is not self.admission
        ):
            raise ValueError("TTS voice authority capability mismatch")
        if not isinstance(self.operation_id, str) or not self.operation_id.strip():
            raise ValueError("TTS activation operation_id must not be empty")
        if self.character_session_id is not None and (
            not isinstance(self.character_session_id, str)
            or not self.character_session_id.strip()
        ):
            raise ValueError("TTS character_session_id must not be empty")

    @classmethod
    def capture(
        cls,
        activation: object,
        *,
        operation_id: str,
        character_session_id: str | None = None,
        initialization_deadline: float | None = None,
    ) -> ActivationOwnedTtsRequestContext:
        activation_id = getattr(activation, "activation_id", None)
        admission = getattr(activation, "admission", None)
        if not isinstance(activation_id, ActivationId) or not isinstance(
            admission, ExactActivationAdmission
        ):
            raise TypeError("activation-owned TTS work requires exact admission")
        return cls(
            activation_id,
            admission,
            operation_id,
            character_session_id,
            initialization_deadline=initialization_deadline,
        )

    @classmethod
    def capture_speech(
        cls,
        activation: object,
        *,
        operation_id: str,
        character_session_id: str | None = None,
        chat_request: object | None = None,
    ) -> ActivationOwnedTtsRequestContext:
        context = cls.capture(
            activation,
            operation_id=operation_id,
            character_session_id=character_session_id,
        )
        authority = getattr(activation, "voice_authority", None)
        if not isinstance(authority, ExactVoiceStartAuthority):
            raise TypeError("speech TTS requires exact voice authority")
        return cls(
            context.activation_id,
            context.admission,
            context.operation_id,
            context.character_session_id,
            authority,
            chat_request,
        )

    @property
    def is_open(self) -> bool:
        return self.initialization_current() and self.conversation_current() and self.admission.is_open and (
            self.voice_authority is None or self.voice_authority.is_open
        ) and self.conversation_current() and self.initialization_current()

    def initialization_current(self) -> bool:
        return self.initialization_deadline is None or time.monotonic()<self.initialization_deadline

    def try_commit(self, boundary: str) -> bool:
        if not self.conversation_current() or not self.initialization_current():
            return False
        if self.voice_authority is not None:
            committed = self.voice_authority.try_commit_start(
                self.activation_id,
                f"{self.operation_id}:{boundary}",
            )
        else:
            committed = self.admission.try_commit_start(
                self.activation_id, f"{self.operation_id}:{boundary}")
        return committed and self.conversation_current() and self.initialization_current()

    def conversation_current(self) -> bool:
        """Pure monotonic veto carried to queued TTS start; grants no authority."""
        # __post_init__ verified the exact immutable request type. This leaf
        # only reads its existing irreversible fence, without importing or locking.
        return self.chat_request is None or self.chat_request.conversation_speech_current()


class _LegacyStartAuthority:
    """One-way start permission for one accepted, non-activation request."""

    __slots__ = ("request_id", "acceptance_order", "_lock", "_open")

    def __init__(self, request_id: str, acceptance_order: int) -> None:
        self.request_id = request_id
        self.acceptance_order = acceptance_order
        self._lock = RLock()
        self._open = True

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._open

    def close(self) -> None:
        with self._lock:
            self._open = False

    def try_commit(self, request_id: str, acceptance_order: int) -> bool:
        with self._lock:
            return (
                self._open
                and self.request_id == request_id
                and self.acceptance_order == acceptance_order
            )


@dataclass(frozen=True)
class TtsGenerationRequestAccepted:
    """Bind an accepted request identity to its exact generate() invocation."""

    submission_token: TtsSubmissionToken
    accepted_request: TtsAcceptedRequestIdentity

    @property
    def request_id(self) -> str:
        return self.accepted_request.request_id

    @property
    def reservation_key(self) -> str:
        return self.accepted_request.reservation_key


@dataclass(frozen=True)
class TtsGenerationResult:
    """Successful result returned by the local TTS worker."""

    request_id: str
    output_path: Path
    used_seed: int
    generation_seconds: float
    reservation_key: str
    timing: TtsTimingMetrics | None = None
    submission_token: TtsSubmissionToken | None = None
    prepared_voice_id: str | None = None
    runtime_generation: str | None = None
    reference_revision: str | None = None
    cached: bool | None = None
    cache_hit: bool | None = None

    @property
    def accepted_request(self) -> TtsAcceptedRequestIdentity:
        return TtsAcceptedRequestIdentity(self.request_id, self.reservation_key)


@dataclass(frozen=True)
class TtsFailure:
    """A TTS-only failure that must not invalidate a text reply."""

    request_id: str
    code: str
    message: str
    timing: TtsTimingMetrics | None = None
    accepted_request: TtsAcceptedRequestIdentity | None = None
    submission_token: TtsSubmissionToken | None = None
    stage: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class TtsCancellation:
    """A generation request that ended by explicit cancellation, not failure."""

    request_id: str
    reason: str
    timing: TtsTimingMetrics | None = None
    accepted_request: TtsAcceptedRequestIdentity | None = None
    submission_token: TtsSubmissionToken | None = None


@dataclass(frozen=True)
class CancelPendingResult:
    """Classification of one idempotent pending-cancellation operation."""

    removed_pending_ids: tuple[str, ...]
    active_ids: tuple[str, ...]
    not_pending_ids: tuple[str, ...]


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
    protocol_version: int | None = None
    capabilities: frozenset[str] = frozenset()
    runtime_generation: str | None = None
    worker_generation: int | None = None
    character_session_mode: str | None = None
    character_state: str | None = None


@dataclass(frozen=True)
class TtsPreloadFailure:
    """Failure to prepare the TTS runtime without affecting text chat."""

    request_id: str | None
    code: str
    message: str
    stage: str | None = None
    reason: str | None = None
    worker_generation: int | None = None
    runtime_generation: str | None = None
    retirement_required: bool = False


@dataclass(frozen=True)
class TtsPreloadCancellation:
    """A preload request cancelled by shutdown before a worker response."""

    request_id: str
    reason: str
    worker_generation: int | None = None


@dataclass(frozen=True)
class VoiceReferenceSnapshot:
    """Immutable application-side identity for prepared reference conditioning."""

    reference_audio: Path
    preprocessing: tuple[tuple[str, object], ...]

    @classmethod
    def create(
        cls,
        reference_audio: Path | str,
        settings: Mapping[str, Any] | None = None,
    ) -> VoiceReferenceSnapshot:
        configured = dict(settings or {})
        preprocessing = tuple(
            (name, _freeze_snapshot_value(configured.get(name, default)))
            for name, default in _REFERENCE_PREPROCESSING_DEFAULTS.items()
        )
        return cls(
            Path(reference_audio).expanduser().resolve(strict=False),
            preprocessing,
        )

    def protocol_payload(self) -> dict[str, object]:
        return {
            "files": [str(self.reference_audio)],
            "preprocessing": {
                name: _thaw_snapshot_value(value)
                for name, value in self.preprocessing
            },
        }


@dataclass(frozen=True)
class PreparedVoiceBinding:
    """Runtime-only opaque realization of one application voice configuration."""

    worker_generation: int
    runtime_generation: str
    prepared_voice_id: str
    reference_revision: str
    reference: VoiceReferenceSnapshot
    character_session_id: str | None = None


@dataclass(frozen=True)
class TtsPrepareResult:
    request_id: str
    prepared_voice_id: str
    runtime_generation: str
    reference_revision: str
    cache_hit: bool
    binding: PreparedVoiceBinding | None
    worker_generation: int | None = None
    character_session_id: str | None = None


@dataclass(frozen=True)
class TtsPrepareFailure:
    request_id: str
    code: str
    message: str
    stage: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class TtsPrepareCancellation:
    request_id: str
    reason: str


@dataclass(frozen=True)
class TtsCharacterVoice:
    """Narrow worker claim payload: explicit base or one resolved LoRA."""

    kind: str
    path: Path | None = None
    compatibility_backend: str | None = None
    compatibility_base_model_id: str | None = None

    @classmethod
    def base(cls) -> TtsCharacterVoice:
        return cls(kind="base")

    @classmethod
    def lora(
        cls,
        path: Path | str,
        *,
        compatibility_backend: str,
        compatibility_base_model_id: str,
    ) -> TtsCharacterVoice:
        raw_path = os.fspath(path)
        drive, tail = ntpath.splitdrive(raw_path)
        if drive and not tail.startswith(("\\", "/")):
            raise ValueError("Windows drive-relative LoRA paths are not allowed")
        resolved = Path(raw_path).expanduser().resolve(strict=False)
        if not resolved.is_absolute():  # pragma: no cover - resolve() is absolute
            raise ValueError("LoRA path must resolve to an absolute path")
        if not compatibility_backend or not compatibility_base_model_id:
            raise ValueError("LoRA compatibility values must not be empty")
        return cls(
            kind="lora",
            path=resolved,
            compatibility_backend=compatibility_backend,
            compatibility_base_model_id=compatibility_base_model_id,
        )

    def protocol_payload(self) -> dict[str, object]:
        if self.kind == "base":
            if any(
                value is not None
                for value in (
                    self.path,
                    self.compatibility_backend,
                    self.compatibility_base_model_id,
                )
            ):
                raise ValueError("base character voice cannot contain LoRA fields")
            return {"kind": "base"}
        if (
            self.kind != "lora"
            or self.path is None
            or not self.path.is_absolute()
            or self.compatibility_backend is None
            or self.compatibility_base_model_id is None
        ):
            raise ValueError("LoRA character voice is incomplete")
        return {
            "kind": "lora",
            "path": str(self.path),
            "compatibility": {
                "backend": self.compatibility_backend,
                "base_model_id": self.compatibility_base_model_id,
            },
        }


@dataclass(frozen=True)
class TtsCharacterClaimResult:
    request_id: str
    worker_generation: int
    runtime_generation: str
    character_session_id: str
    character_state: str
    voice_kind: str
    already_claimed: bool


@dataclass(frozen=True)
class TtsCharacterClaimFailure:
    request_id: str
    code: str
    message: str
    stage: str | None
    reason: str | None
    worker_generation: int | None
    runtime_generation: str
    character_session_id: str
    retirement_required: bool


@dataclass(frozen=True)
class TtsCharacterClaimCancellation:
    request_id: str
    reason: str
    character_session_id: str


@dataclass(frozen=True)
class TtsRuntimeRetired:
    worker_generation: int
    character_session_id: str | None
    reason: str


@dataclass(frozen=True)
class TtsRuntimeLost:
    worker_generation: int
    runtime_generation: str | None
    character_session_id: str | None
    reason: str
    physical_retirement_complete: bool = True


@dataclass(frozen=True)
class TtsPreparedVoiceBindingInvalidated:
    worker_generation: int
    runtime_generation: str
    character_session_id: str | None
    reason: str


class TtsPreloadPhysicalState(str, Enum):
    """Authoritative physical outcome of one explicit preload submission."""

    PHYSICAL_WORK_PENDING = "physical_work_pending"
    PHYSICALLY_SETTLED = "physically_settled"
    CONCLUSIVELY_UNALLOCATED = "conclusively_unallocated"


class TtsPreloadCompletionReceipt:
    """Consumer-owned exact physical fact after live provenance handoff."""

    __slots__ = (
        "_request_id",
        "_character_session_id",
        "_physical_state",
        "_worker_generation",
    )

    def __init__(self, request_id: str, character_session_id: str) -> None:
        self._request_id = request_id
        self._character_session_id = character_session_id
        self._physical_state = TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
        self._worker_generation: int | None = None

    @property
    def request_id(self) -> str:
        return self._request_id

    @property
    def character_session_id(self) -> str:
        return self._character_session_id

    @property
    def physical_state(self) -> TtsPreloadPhysicalState:
        return self._physical_state

    @property
    def worker_generation(self) -> int | None:
        return self._worker_generation

    @property
    def terminal(self) -> bool:
        return self._physical_state in {
            TtsPreloadPhysicalState.PHYSICALLY_SETTLED,
            TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED,
        }

    def _synchronize(
        self,
        physical_state: TtsPreloadPhysicalState,
        worker_generation: int | None,
    ) -> None:
        """Advance the service-owned fact without exposing consumer mutation."""

        if self.terminal:
            # A handed-off receipt is the consumer's exact terminal fact.  A
            # stale service callback must never downgrade or replace it after
            # the live provenance record has been reclaimed.
            return
        self._physical_state = physical_state
        self._worker_generation = (
            worker_generation
            if physical_state is TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
            else None
        )


@dataclass(frozen=True)
class TtsPreloadAcceptance:
    request_id: str
    worker_generation: int | None
    accepted: bool
    physical_state: TtsPreloadPhysicalState
    completion_receipt: TtsPreloadCompletionReceipt | None = None


@dataclass(frozen=True)
class TtsPreloadWorkerMaterialized:
    """A concrete worker generation allocated for one accepted preload."""

    request_id: str
    worker_generation: int
    character_session_id: str


class _RequestLifecycle(Enum):
    PENDING = "pending"
    DISPATCHED = "dispatched"
    TERMINAL = "terminal"


class _NotificationState(Enum):
    PENDING = "pending"
    EMITTING = "emitting"
    EMITTED = "emitted"


class _WorkerLifecycle(Enum):
    STARTING = "starting"
    RUNNING = "running"
    RETIRING = "retiring"
    RETIRED = "retired"


@dataclass
class _QueuedGenerationRequest:
    request_id: str
    text: str
    reference_audio: Path | None
    reference_snapshot: VoiceReferenceSnapshot | None
    reference_epoch: int
    source_generation: int
    no_ref: bool
    output_path: Path
    reservation_key: str | None
    settings: dict[str, Any]
    request_started_at: float
    request_sequence: int
    is_first_request: bool
    worker_startup_required: bool
    submission_token: TtsSubmissionToken | None
    activation_context: ActivationOwnedTtsRequestContext | None = None
    legacy_start_authority: _LegacyStartAuthority | None = None
    runtime_generation: str | None = None
    character_session_id: str | None = None
    required_worker_generation: int | None = None
    acceptance_order: int = 0
    lifecycle: _RequestLifecycle = _RequestLifecycle.PENDING
    dispatched_generation: int | None = None
    terminal_kind: str | None = None
    notification_state: _NotificationState = _NotificationState.PENDING
    cleanup_handed_off: bool = False
    generation_terminal_observed: bool = False
    physical_completion_emitted: bool = False

    @property
    def kind(self) -> str:
        return "generate"


@dataclass
class _QueuedPreloadRequest:
    request_id: str
    reference_audio: Path | None
    character_session_mode: str | None = None
    lifecycle_owner_id: str | None = None
    work_admission: object | None = None
    activation_context: ActivationOwnedTtsRequestContext | None = None
    legacy_start_authority: _LegacyStartAuthority | None = None
    acceptance_order: int = 0
    lifecycle: _RequestLifecycle = _RequestLifecycle.PENDING
    dispatched_generation: int | None = None
    terminal_kind: str | None = None
    notification_state: _NotificationState = _NotificationState.PENDING
    cleanup_handed_off: bool = True
    completion_receipt: TtsPreloadCompletionReceipt | None = None

    @property
    def kind(self) -> str:
        return "preload"


@dataclass
class _QueuedPrepareVoiceRequest:
    request_id: str
    reference: VoiceReferenceSnapshot
    reference_epoch: int
    speculative: bool
    source_generation: int = 0
    activation_context: ActivationOwnedTtsRequestContext | None = None
    legacy_start_authority: _LegacyStartAuthority | None = None
    acceptance_order: int = 0
    lifecycle: _RequestLifecycle = _RequestLifecycle.PENDING
    dispatched_generation: int | None = None
    runtime_generation: str | None = None
    character_session_id: str | None = None
    required_worker_generation: int | None = None
    retirement_required_on_cancel: bool = False
    terminal_kind: str | None = None
    notification_state: _NotificationState = _NotificationState.PENDING
    cleanup_handed_off: bool = True
    retired: bool = False

    @property
    def kind(self) -> str:
        return "prepare_voice"


@dataclass
class _QueuedCharacterClaimRequest:
    request_id: str
    character_session_id: str
    runtime_generation: str
    required_worker_generation: int
    character_voice: TtsCharacterVoice
    activation_context: ActivationOwnedTtsRequestContext | None = None
    legacy_start_authority: _LegacyStartAuthority | None = None
    acceptance_order: int = 0
    lifecycle: _RequestLifecycle = _RequestLifecycle.PENDING
    dispatched_generation: int | None = None
    terminal_kind: str | None = None
    notification_state: _NotificationState = _NotificationState.PENDING
    cleanup_handed_off: bool = True

    @property
    def kind(self) -> str:
        return "claim_character"


_QueuedRequest = (
    _QueuedGenerationRequest
    | _QueuedPreloadRequest
    | _QueuedPrepareVoiceRequest
    | _QueuedCharacterClaimRequest
)


@dataclass
class _OutputObligation:
    reservation_key: str
    request_id: str
    output_path: Path
    worker_generation: int | None = None
    observed_facts: set[OwnedWavFact] = field(default_factory=set)
    accepted_facts: set[OwnedWavFact] = field(default_factory=set)
    persisted_facts: set[OwnedWavFact] = field(default_factory=set)
    writer_active: bool = False
    media_active: bool = False
    awaiting_output_decision: bool = False
    logical_terminal_observed: bool = False
    physical_completion_emitted: bool = False
    retry_attempt: int = 0
    retry_token: object | None = None
    cleanup_receipt: TtsOutputCleanupReceipt = field(init=False)

    def __post_init__(self) -> None:
        self.cleanup_receipt = TtsOutputCleanupReceipt(
            TtsAcceptedRequestIdentity(self.request_id, self.reservation_key)
        )
        if OwnedWavFact.CLEANUP_REQUESTED in self.accepted_facts:
            self.cleanup_receipt._accept()

    @property
    def pending_facts(self) -> frozenset[OwnedWavFact]:
        return frozenset(self.observed_facts - self.accepted_facts)


@dataclass
class _WorkerGenerationRecord:
    generation: int
    process: QProcess
    lifecycle: _WorkerLifecycle = _WorkerLifecycle.STARTING
    authoritatively_finalized: bool = False
    process_start_committed: bool = False
    start_handoff_in_flight: bool = False
    stdout_buffer: bytes = b""
    stderr_tail: str = ""
    diagnostic_prefix: int = 0
    active_request: _QueuedRequest | None = None
    startup_request: _QueuedRequest | None = None
    request_deadline: tuple[str,float] | None = None
    readiness_state: TtsPreloadState = TtsPreloadState.NOT_STARTED
    readiness_request_id: str | None = None
    protocol_version: int | None = None
    capabilities: frozenset[str] = frozenset()
    runtime_generation: str | None = None
    character_session_mode: str | None = None
    character_state: str | None = None
    character_session_id: str | None = None
    character_voice_kind: str | None = None
    capability_negotiation_complete: bool = False
    capability_negotiation_request: _QueuedPreloadRequest | None = None
    preload_lifecycle_owner_id: str | None = None
    preload_cleanup_request_id: str | None = None
    preload_cleanup_owner_id: str | None = None
    start_timer: QTimer | None = None
    request_timer: QTimer | None = None
    shutdown_timer: QTimer | None = None
    forced_stop_timer: QTimer | None = None
    lifecycle_owner: _WorkerLifecycleOwnership | None = None


@dataclass(frozen=True)
class _WorkerLifecycleOwnership:
    """Exact Session lifecycle that exclusively owns one worker generation."""

    submission_request_id: str
    worker_generation: int
    character_session_id: str
    runtime_generation: str | None = None


@dataclass
class _PreloadPhysicalOwnershipRecord:
    """Retained physical provenance for one exact explicit preload."""

    request_id: str
    lifecycle_owner_id: str
    receipt: TtsPreloadCompletionReceipt
    worker_generation: int | None = None
    physical_state: TtsPreloadPhysicalState = (
        TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
    )
    receipt_handed_off: bool = False


@dataclass(eq=False)
class _TerminalizationBatch:
    batch_id: int
    kind: str
    requests: tuple[_QueuedRequest, ...]
    generation: int | None
    process: QProcess | None
    in_progress: bool = True


@dataclass
class _WorkerGenerationTransition:
    worker: _WorkerGenerationRecord
    lifecycle_owner: _WorkerLifecycleOwnership | None = None
    reason: str | None = None
    initiator_depth: int = 0
    finalizer_active: bool = False
    process_finalized: bool = False
    residual_processing_complete: bool = False
    stop_required: bool = False
    forced_stop_requested: bool = False
    failure_frozen: bool = False
    failure_code: str | None = None
    failure_message: str | None = None
    failure_cohort: tuple[_QueuedRequest, ...] = ()
    retirement_frozen: bool = False
    retirement_cohort: tuple[_QueuedRequest, ...] = ()
    retirement_batch: _TerminalizationBatch | None = None
    runtime_retirement_started: bool = False
    runtime_loss: TtsRuntimeLost | None = None

    @property
    def process(self) -> QProcess:
        return self.worker.process

    @property
    def generation(self) -> int:
        return self.worker.generation

    @property
    def kill_timer(self) -> QTimer | None:
        return self.worker.forced_stop_timer

    @kill_timer.setter
    def kill_timer(self, timer: QTimer | None) -> None:
        self.worker.forced_stop_timer = timer


@dataclass(frozen=True)
class _RuntimeRetirement:
    worker_generation: int
    runtime_generation: str | None
    character_session_id: str | None
    reason: str


class TtsService(QObject):
    """Own a persistent QProcess and exchange UTF-8 JSON Lines with it."""

    generation_succeeded = Signal(object)
    generation_failed = Signal(object)
    generation_cancelled = Signal(object)
    generation_request_accepted = Signal(object)
    generation_submission_accepted = Signal(object)
    request_physically_completed = Signal(object)
    preload_state_changed = Signal(object)
    preload_succeeded = Signal(object)
    preload_failed = Signal(object)
    preload_cancelled = Signal(object)
    preload_worker_materialized = Signal(object)
    prepare_succeeded = Signal(object)
    prepare_failed = Signal(object)
    prepare_cancelled = Signal(object)
    character_claim_succeeded = Signal(object)
    character_claim_failed = Signal(object)
    character_claim_cancelled = Signal(object)
    runtime_retired = Signal(object)
    runtime_lost = Signal(object)
    prepared_voice_binding_invalidated = Signal(object)
    admission_closed = Signal()
    shutdown_started = Signal()
    process_started = Signal()
    stderr_received = Signal(str)
    worker_diagnostic = Signal(object)
    shutdown_finished = Signal()
    quiescence_changed = Signal()
    startup_progress = Signal(object,str)

    def __init__(
        self,
        *,
        tts_root: Path | str | None = None,
        python_executable: Path | str | None = None,
        output_dir: Path | str = DEFAULT_OUTPUT_DIR,
        worker_arguments: list[str] | None = None,
        worker_environment: dict[str, str] | None = None,
        worker_cwd: Path | str | None = None,
        fake_worker_launch: TtsFakeWorkerLaunch | None = None,
        generation_timeout_ms: int | None = None,
        preload_timeout_ms: int | None = None,
        start_timeout_ms: int = DEFAULT_START_TIMEOUT_MS,
        shutdown_timeout_ms: int = DEFAULT_SHUTDOWN_TIMEOUT_MS,
        process: QProcess | None = None,
        native_transport: bool = False,
        real_worker_launch: object | None = None,
        local_worker_launch: object | None = None,
        timer: Callable[[], float] = perf_counter,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._qt_dispose_started = False
        self._qt_dispose_thread = None
        self._qt_disposal_resources = ()

        configured_root = tts_root or os.getenv("IRODORI_TTS_ROOT") or DEFAULT_TTS_ROOT
        self._tts_root = Path(configured_root).expanduser().resolve(strict=False)
        configured_python = python_executable or os.getenv("IRODORI_TTS_PYTHON")
        self._python_executable = (
            Path(configured_python).expanduser().resolve(strict=False)
            if configured_python
            else self._tts_root / ".venv" / "Scripts" / "python.exe"
        )
        self._output_dir = Path(output_dir).expanduser().resolve(strict=False)
        self._owned_wavs: OwnedWavRegistry | None = None
        self._worker_arguments = worker_arguments or ["-m", "irodori_tts.local_worker"]
        self._worker_environment = None if worker_environment is None else dict(worker_environment)
        self._worker_cwd = None if worker_cwd is None else Path(worker_cwd)
        self._fake_worker_launch = fake_worker_launch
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

        self._native_transport = native_transport
        self._native_generation_sequence = None
        self._real_worker_launch = real_worker_launch
        self._local_worker_launch = local_worker_launch
        self._prepared_startup = bool(type(fake_worker_launch) is TtsFakeWorkerLaunch
                                      and fake_worker_launch.kind=='prepared_native_contract_tests')
        if real_worker_launch is not None:
            from app.smoke.tts_real_entry import RealTtsLaunch
            self._prepared_startup = type(real_worker_launch) is RealTtsLaunch and real_worker_launch.prepared_startup
        if local_worker_launch is not None:
            from app.services.personal_local_trial import local_launch_types
            self._prepared_startup = type(local_worker_launch) in local_launch_types()
        self._real_phase_orders: dict[str, int] = {}
        if native_transport:
            from app.services.tts_native_transport import NativeTtsProcess
            if process is not None:
                raise ValueError("native process injection is not supported")
            self._process = NativeTtsProcess(self, real_launch=real_worker_launch,
                local_launch=local_worker_launch, prepared_startup=self._prepared_startup)
        else:
            self._process = process or QProcess(self)
        self._external_process = process is not None or native_transport
        self._worker_generation = 0
        self._current_worker: _WorkerGenerationRecord | None = None

        self._queue: deque[_QueuedRequest] = deque()
        self._stderr_tail = ""
        self._accepts_new_requests = True
        self._admission_lock = RLock()
        self._admission_closed_notified = False
        self._closing = False
        self._shutdown_request_id: str | None = None
        self._shutdown_acknowledged = False
        self._shutdown_finished_emitted = False
        self._forced_stopping = False
        self._generation_transition: _WorkerGenerationTransition | None = None
        self._runtime_retirement: _RuntimeRetirement | None = None
        self._terminal_batches: list[_TerminalizationBatch] = []
        self._batch_sequence = 0
        self._accepted_requests: dict[int, _QueuedRequest] = {}
        self._preload_physical_ownership: dict[
            tuple[str, str], _PreloadPhysicalOwnershipRecord
        ] = {}
        # Compatibility-only diagnostic lookup. Correctness lives either in
        # the live record above or in the consumer-owned receipt.
        self._preload_receipt_history: OrderedDict[
            tuple[str, str], TtsPreloadCompletionReceipt
        ] = OrderedDict()
        self._preload_receipt_history_limit = 256
        self._acceptance_sequence = 0
        self._acceptance_notification_depth = 0
        self._draining_post_acceptance_notifications = False
        self._post_acceptance_notifications: deque[Callable[[], None]] = deque()
        self._output_obligations: dict[str, _OutputObligation] = {}
        self._protocol_processing_depth = 0
        self._lifecycle_notification_depth = 0
        self._shutdown_completion_active = False
        self._dispatch_scheduled = False
        self._dispatching = False
        self._request_sequence = 0
        self._preload_state = TtsPreloadState.NOT_STARTED
        self._preload_request_id: str | None = None
        self._last_preload_failure: TtsPreloadFailure | None = None
        self._prepared_voice_binding: PreparedVoiceBinding | None = None
        self._intended_reference: VoiceReferenceSnapshot | None = None
        self._reference_epoch = 0
        # Monotonic, bounded exact-source fence. Retired preparations retain
        # their token, while only the current token is kept here.
        self._source_generation = 0
        self._source_binding_generation: int | None = None
        self._source_crashed_worker: _WorkerGenerationRecord | None = None
        self._source_retired_worker: _WorkerGenerationRecord | None = None
        self._product_speech_start_gate = None
        self._factory_initialized = True

    def install_product_speech_start_gate(self, gate: object) -> None:
        """Attach the coordinator's narrow realization publication domain."""

        existing = self._product_speech_start_gate
        if existing is not None and existing is not gate:
            raise RuntimeError("Product Speech start gate is already attached")
        self._product_speech_start_gate = gate
        if self._closing or not self._accepts_new_requests:
            gate.close_source_admission()
            return
        binding = self._prepared_voice_binding
        if binding is not None and self.is_prepared_voice_binding_current(binding):
            with gate.lock:
                if (
                    binding is self._prepared_voice_binding
                    and self._source_binding_generation == self._source_generation
                    and self._source_crashed_worker is not self._current_worker
                    and self._source_retired_worker is not self._current_worker
                ):
                    gate.publish_realization(
                        binding, self._reference_epoch, self._source_binding_generation
                    )

    @property
    def product_speech_realization(self):
        """Pure protected source snapshot; no binding mutation or signal."""

        gate = self._product_speech_start_gate
        return gate.realization if gate is not None else None

    @property
    def is_running(self) -> bool:
        return self._process.state() == QProcess.ProcessState.Running

    @property
    def _active(self) -> _QueuedRequest | None:
        worker = self._current_worker
        return worker.active_request if worker is not None else None

    @_active.setter
    def _active(self, request: _QueuedRequest | None) -> None:
        worker = self._current_worker
        if worker is None:
            if request is not None:
                raise RuntimeError("an active request requires a worker generation")
            return
        worker.active_request = request

    @property
    def process_id(self) -> int:
        return int(self._process.processId())

    @property
    def worker_generation(self) -> int:
        return self._worker_generation

    @property
    def protocol_version(self) -> int | None:
        worker = self._current_worker
        return (
            worker.protocol_version
            if self._current_capability_negotiation_complete(worker)
            else None
        )

    @property
    def capabilities(self) -> frozenset[str]:
        worker = self._current_worker
        return (
            worker.capabilities
            if self._current_capability_negotiation_complete(worker)
            else frozenset()
        )

    @property
    def runtime_generation(self) -> str | None:
        worker = self._current_worker
        return (
            worker.runtime_generation
            if self._current_capability_negotiation_complete(worker)
            else None
        )

    @property
    def capability_negotiation_complete(self) -> bool:
        return self._current_capability_negotiation_complete(self._current_worker)

    @property
    def supports_prepared_voice_handles(self) -> bool:
        return (
            PREPARED_VOICE_CAPABILITY in self.capabilities
            and self.runtime_generation is not None
        )

    @property
    def supports_character_sessions(self) -> bool:
        return (
            self.protocol_version is not None
            and self.protocol_version >= EXPLICIT_CHARACTER_SESSION_PROTOCOL_VERSION
            and REQUIRED_CHARACTER_SESSION_CAPABILITIES <= self.capabilities
            and self.runtime_generation is not None
        )

    @property
    def character_session_id(self) -> str | None:
        worker = self._current_worker
        if not self._current_capability_negotiation_complete(worker) or worker is None:
            return None
        return worker.character_session_id

    @property
    def runtime_retirement_in_progress(self) -> bool:
        return self._runtime_retirement is not None

    @property
    def prepared_voice_binding(self) -> PreparedVoiceBinding | None:
        """Observe the current binding without changing source authority."""

        gate = self._product_speech_start_gate
        if gate is not None:
            with gate.lock:
                binding = self._prepared_voice_binding
        else:
            binding = self._prepared_voice_binding
        if binding is None:
            return None
        worker = self._current_worker
        return binding if (
            self._owns_current_runtime(worker)
            and worker is not None
            and worker.capability_negotiation_complete
            and PREPARED_VOICE_CAPABILITY in worker.capabilities
            and binding.worker_generation == worker.generation
            and binding.runtime_generation == worker.runtime_generation
            and binding.character_session_id == worker.character_session_id
            and binding.reference == self._intended_reference
            and self._source_binding_generation == self._source_generation
            and self._source_crashed_worker is not worker
            and self._source_retired_worker is not worker
        ) else None

    def is_prepared_voice_binding_current(
        self,
        binding: PreparedVoiceBinding,
    ) -> bool:
        """Purely query whether an exact prepared binding is usable now.

        Unlike ``prepared_voice_binding``, this predicate never invalidates a
        binding or emits a signal.  It is safe for readiness checks that must
        not introduce a callback/reentrancy boundary.
        """

        worker = self._current_worker
        return bool(
            not self._closing
            and self._accepts_new_requests
            and self._owns_current_runtime(worker)
            and worker is not None
            and worker.capability_negotiation_complete
            and PREPARED_VOICE_CAPABILITY in worker.capabilities
            and binding == self._prepared_voice_binding
            and self._source_binding_generation == self._source_generation
            and self._source_crashed_worker is not worker
            and self._source_retired_worker is not worker
            and binding.worker_generation == worker.generation
            and binding.runtime_generation == worker.runtime_generation
            and binding.character_session_id == worker.character_session_id
            and binding.reference == self._intended_reference
        )

    def require_runtime_retirement_on_binding_invalidation(
        self,
        binding: PreparedVoiceBinding,
    ) -> bool:
        """Compatibility verification for already-authoritative ownership.

        Lifecycle retirement responsibility begins when the Session is assigned
        its worker generation.  This method intentionally cannot create,
        transfer, or restore that responsibility from PreparedVoice metadata.
        """

        worker = self._current_worker
        owner = worker.lifecycle_owner if worker is not None else None
        return bool(
            binding.character_session_id is not None
            and self.is_prepared_voice_binding_current(binding)
            and owner is not None
            and owner.worker_generation == binding.worker_generation
            and owner.runtime_generation == binding.runtime_generation
            and owner.character_session_id == binding.character_session_id
        )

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
        """Bounded private diagnostic text; never copy into ordinary logs/UI."""
        return self._stderr_tail

    @property
    def is_closing(self) -> bool:
        return self._closing

    @property
    def accepts_new_requests(self) -> bool:
        return self._accepts_new_requests

    @property
    def live_request_count(self) -> int:
        """Correctness-critical accepted requests not yet fully settled."""

        return len(self._accepted_requests)

    @property
    def queued_request_count(self) -> int:
        return len(self._queue)

    @property
    def live_preload_provenance_count(self) -> int:
        return len(self._preload_physical_ownership)

    @property
    def preload_receipt_history_count(self) -> int:
        return len(self._preload_receipt_history)

    @property
    def preload_receipt_history_limit(self) -> int:
        return self._preload_receipt_history_limit

    def close_admission(self) -> None:
        """Close normal admission and publish the one-way logical barrier."""

        self.latch_admission_closed()
        with self._admission_guard():
            if self._admission_closed_notified:
                return
            self._admission_closed_notified = True
        self.admission_closed.emit()

    def _admission_guard(self):
        """Use the Product start domain when attached, otherwise the local one."""

        gate = self._product_speech_start_gate
        return gate.lock if gate is not None else self._admission_lock

    def latch_admission_closed(self) -> None:
        """Close existing TTS authorities without callbacks or signals.

        AppClose composes this command with its DRAINING publication while
        holding the Product start gate. The later close_admission() publishes
        the notification after that protected transition has ended.
        """

        with self._admission_guard():
            if not self._accepts_new_requests:
                return
            if self._native_transport:
                self._process.close_start_gate()
            gate = self._product_speech_start_gate
            if gate is not None:
                gate.close_source_admission()
            self._accepts_new_requests = False
            # Close each accepted legacy capability before a synchronous
            # observer can reenter its pending worker-start continuation.
            for request in tuple(self._accepted_requests.values()):
                authority = request.legacy_start_authority
                if authority is not None:
                    authority.close()

    @property
    def owned_wavs(self) -> OwnedWavRegistry:
        if self._owned_wavs is None:
            self._owned_wavs = OwnedWavRegistry(
                self._output_dir,
                cleanup_retry_scheduler=self._schedule_cleanup_retry,
            )
        return self._owned_wavs

    def _schedule_cleanup_retry(
        self,
        delay_ms: int,
        callback: Callable[[], None],
    ) -> None:
        def retry_and_notify() -> None:
            try:
                callback()
            finally:
                # Registry readiness is observable through its QObject owner.
                try:
                    self.quiescence_changed.emit()
                except RuntimeError:
                    # A stale zero-delay callback may outlive QObject teardown.
                    pass

        QTimer.singleShot(delay_ms, retry_and_notify)

    def is_quiescent(self) -> bool:
        """Whether shutdown completed for every TtsService-owned responsibility."""

        return (self._shutdown_finished_emitted and not self._shutdown_completion_active
                and self._shutdown_prerequisites_met())

    def dispose_qt_resources(self) -> bool:
        """既存physical barrier後だけ、同じQt owner threadでnative寿命を回収する。"""
        if not isValid(self):
            if not self._qt_dispose_started or self._qt_dispose_thread != get_ident():
                raise RuntimeError("TTS Qt lifetime evidence unavailable")
            return True
        if QThread.currentThread() != self.thread():
            raise RuntimeError("TTS Qt cleanup requires its owner thread")
        if not self.is_quiescent() or not self.owned_wav_registry_closed:
            raise RuntimeError("TTS physical ownership remains")
        if not self._qt_dispose_started:
            worker = self._current_worker
            self._qt_disposal_resources = (self._process,) + (() if worker is None else (
                worker.start_timer, worker.request_timer, worker.shutdown_timer, worker.forced_stop_timer,
            ))
        self._qt_dispose_thread = get_ident()
        self._qt_dispose_started = True
        self.deleteLater()
        QCoreApplication.sendPostedEvents(self, QEvent.Type.DeferredDelete)
        return not isValid(self)

    @property
    def has_owned_wav_registry(self) -> bool:
        """Observe Registry construction without triggering lazy creation."""

        return self._owned_wavs is not None

    def can_close_owned_wav_registry(self) -> bool:
        """Whether the Registry is absent, closed, or safe to close now."""

        registry = self._owned_wavs
        return registry is None or registry.is_closed or registry.can_close_safely()

    @property
    def owned_wav_registry_closed(self) -> bool:
        """Whether no live Registry lock remains (including never constructed)."""

        registry = self._owned_wavs
        return registry is None or registry.is_closed

    def close_owned_wav_registry(self) -> bool:
        """Close the Registry if present, without constructing it for observation."""

        registry = self._owned_wavs
        if registry is None:
            return True
        result = registry.close()
        self.quiescence_changed.emit()
        return result

    def retry_shutdown_maintenance(self) -> None:
        """Re-drive retained output and Registry work after a close retry."""

        self.retry_cleanup_handoffs()
        registry = self._owned_wavs
        if registry is not None and not registry.is_closed:
            registry.retry_cleanup()
        self._maybe_finish_shutdown()
        # Readiness is independently observable after shutdown_finished and
        # can change more than once as physical handoffs recover.
        self.quiescence_changed.emit()

    @property
    def shutdown_maintenance_retry_needed(self) -> bool:
        """Observe retained logical handoffs without advancing shutdown."""

        registry = self._owned_wavs
        return bool(
            any(obligation.pending_facts for obligation in self._output_obligations.values())
            or (
                registry is not None
                and not registry.is_closed
                and registry.maintenance_retry_needed
            )
        )

    def _worker_launch_admitted(self, process: QProcess | None = None) -> bool:
        """Fresh, fail-closed check; never cache a positive launch verdict."""

        try:
            if self._local_worker_launch is not None:
                from app.services.personal_local_trial import local_launch_types
                recipe = self._local_worker_launch
                if (type(recipe) not in local_launch_types() or self._real_worker_launch is not None
                        or self._fake_worker_launch is not None or not recipe.admitted()
                        or self._output_dir != Path(recipe.config.root)/'wav'):
                    return False
                if (self._start_timeout_ms, self._preload_timeout_ms, self._generation_timeout_ms,
                        self._shutdown_timeout_ms) != (10000, recipe.config.operation_timeout_ms,
                            recipe.config.operation_timeout_ms, 2000):
                    return False
            elif self._real_worker_launch is not None:
                from app.smoke.tts_real_entry import RealTtsLaunch
                recipe=self._real_worker_launch
                if self._fake_worker_launch is not None or type(recipe) is not RealTtsLaunch or not recipe.admitted():return False
                plan=json.loads(recipe.plan_bytes)
                if (self._output_dir!=Path(plan['root'])/'wav'
                        or (self._start_timeout_ms,self._preload_timeout_ms,self._generation_timeout_ms,self._shutdown_timeout_ms)
                        !=tuple(plan['timeouts'][k] for k in ('start','preload','generate','shutdown'))):return False
            else:
                recipe = self._fake_worker_launch
                if type(recipe) is not TtsFakeWorkerLaunch:return False
            if type(self._worker_arguments) is not list or any(
                type(argument) is not str for argument in self._worker_arguments
            ):
                return False
            expected = recipe.tts_options()
            expected_prepared = (True if self._local_worker_launch is not None else
                                 recipe.prepared_startup if self._real_worker_launch is not None
                                 else recipe.kind=='prepared_native_contract_tests')
            if self._prepared_startup != expected_prepared:return False
            if self._native_transport != bool(expected.get("native_transport", False)):
                return False
            if not (
                self._tts_root == expected["tts_root"]
                and self._python_executable == expected["python_executable"]
                and self._worker_arguments == expected["worker_arguments"]
                and self._worker_cwd == expected["worker_cwd"]
                and self._worker_environment == expected["worker_environment"]
            ):
                return False
            return process is None or (
                process.program() == str(expected["python_executable"])
                and process.arguments() == expected["worker_arguments"]
                and process.workingDirectory() == str(expected["worker_cwd"])
                and (expected["worker_environment"] is None or {
                    key: process.processEnvironment().value(key)
                    for key in process.processEnvironment().keys()
                } == expected["worker_environment"])
            )
        except Exception:
            # Never expose exception values, paths, or environment to the UI.
            return False

    def _admit_worker_request(self, request: _QueuedRequest) -> bool:
        from app.services.personal_local_trial import is_trial
        if is_trial(self._local_worker_launch) and not self._local_worker_launch.request(request, consume=True):
            self._emit_failure(request, WORKER_ADMISSION_CODE, WORKER_ADMISSION_MESSAGE,
                               stage='worker_admission', reason='first_trial_attempt_denied')
            return False
        if self._prepared_startup and isinstance(request,_QueuedPreloadRequest):
            context=request.activation_context
            if context is None or context.initialization_deadline is None or not context.initialization_current():
                self._emit_failure(request,WORKER_ADMISSION_CODE,WORKER_ADMISSION_MESSAGE,
                                   stage='worker_admission',reason='prepared_session_deadline_required')
                return False
        if self._real_worker_launch is not None:
            if not self._worker_launch_admitted() or not self._real_request_matches(request):
                self._emit_failure(request, WORKER_ADMISSION_CODE, WORKER_ADMISSION_MESSAGE,
                                   stage="worker_admission", reason="bounded_real_request_denied")
                return False
        if self._local_worker_launch is not None and not self._local_request_matches(request):
            self._emit_failure(request, WORKER_ADMISSION_CODE, WORKER_ADMISSION_MESSAGE,
                               stage='worker_admission', reason='local_asset_or_authority_denied')
            return False
        if self._native_transport and self._local_worker_launch is None and isinstance(request, _QueuedGenerationRequest):
            if (self._native_generation_sequence is not None
                    and self._native_generation_sequence != request.request_sequence):
                self._emit_failure(request, WORKER_ADMISSION_CODE, WORKER_ADMISSION_MESSAGE,
                                   stage="worker_admission", reason="single_generation_consumed")
                return False
            self._native_generation_sequence = request.request_sequence
        # Preserve the established path failure codes for explicit Fake callers.
        # These are read-only checks, and can only reject, never grant admission.
        try:
            path_failure = None
            if type(self._fake_worker_launch) is TtsFakeWorkerLaunch:
                if not self._tts_root.is_dir():
                    path_failure = ("tts_root_not_found", "Irodori-TTS repositoryが見つかりません。")
                elif not self._python_executable.is_file():
                    path_failure = ("executable_not_found", "Irodori-TTS用Python executableが見つかりません。")
        except Exception:
            self._emit_failure(request, WORKER_ADMISSION_CODE, WORKER_ADMISSION_MESSAGE,
                               stage="worker_admission", reason="real_worker_disabled")
            return False
        if path_failure is not None:
            self._emit_failure(request, *path_failure)
            return False
        if self._worker_launch_admitted():
            return True
        self._emit_failure(request, WORKER_ADMISSION_CODE, WORKER_ADMISSION_MESSAGE,
                           stage="worker_admission", reason="real_worker_disabled")
        return False

    def _local_request_matches(self, request: _QueuedRequest) -> bool:
        from app.services.personal_local_trial import local_launch_types, is_trial
        launch = self._local_worker_launch
        if type(launch) not in local_launch_types() or not self._worker_launch_admitted():
            return False
        if is_trial(launch) and not launch.request(request):return False
        if isinstance(request, _QueuedCharacterClaimRequest):
            return request.character_voice.protocol_payload() == {'kind': 'base'}
        if isinstance(request, _QueuedPreloadRequest):
            if request.reference_audio is None:
                # Explicit model preload does not consume a reference. Asset
                # authority is checked independently at prepare/generate.
                return (request.character_session_mode == 'explicit' and bool(request.lifecycle_owner_id)
                        and request.activation_context is not None)
            reference = request.reference_audio
        else:
            snapshot = request.reference if isinstance(request, _QueuedPrepareVoiceRequest) else request.reference_snapshot
            reference = None if snapshot is None else snapshot.reference_audio
        return launch.admits_reference(reference, no_ref=getattr(request, 'no_ref', False))

    def _local_settings_valid(self, settings) -> bool:
        if self._local_worker_launch is None:
            return True
        from app.services.irodori_worker_settings import normalize_settings
        try:
            normalize_settings(settings)
            return True
        except (TypeError, ValueError, OverflowError):
            return False

    def _real_request_matches(self, request: _QueuedRequest, *, consume_order=None) -> bool:
        from app.smoke.tts_real_entry import match_request
        plan=json.loads(self._real_worker_launch.plan_bytes)
        view=dict(kind={'claim_character':'claim','prepare_voice':'prepare'}.get(request.kind,request.kind),
                  order=request.acceptance_order,explicit=request.activation_context is not None)
        if isinstance(request,_QueuedPreloadRequest):
            view.update(reference=str(request.reference_audio),explicit=view['explicit'] and request.character_session_mode=='explicit' and bool(request.lifecycle_owner_id))
        elif isinstance(request,_QueuedCharacterClaimRequest):
            view.update(base=request.character_voice.protocol_payload()=={'kind':'base'})
        else:
            snapshot=request.reference if isinstance(request,_QueuedPrepareVoiceRequest) else request.reference_snapshot
            expected=VoiceReferenceSnapshot.create(plan['voice']['reference'],plan['voice']['settings'])
            view.update(reference=str(snapshot.reference_audio) if snapshot else None,
                        settings=plan['voice']['settings'] if snapshot==expected else None,
                        fallback=request.speculative if isinstance(request,_QueuedPrepareVoiceRequest) else request.no_ref,
                        explicit=view['explicit'] and bool(request.character_session_id) and bool(request.runtime_generation)
                                 and request.required_worker_generation==1)
            if isinstance(request,_QueuedGenerationRequest):
                import hashlib
                view.update(settings=request.settings if snapshot==expected else None,
                            text_sha256=hashlib.sha256(request.text.encode('utf-8')).hexdigest())
        return match_request(plan,view,self._real_phase_orders,consume_order=consume_order)

    def _admit_worker_dispatch(self, process: QProcess | None = None) -> bool:
        if self._worker_launch_admitted(process):
            return True
        worker = self._current_worker
        if worker is not None and worker.process_start_committed and not worker.authoritatively_finalized:
            # Preserve the live generation/writer's exact cleanup responsibility.
            self._fail_and_force_stop(WORKER_ADMISSION_CODE, WORKER_ADMISSION_MESSAGE)
        else:
            self._fail_all(WORKER_ADMISSION_CODE, WORKER_ADMISSION_MESSAGE)
        return False

    def preload(
        self,
        reference_audio: Path | str | None = None,
        *,
        request_id: str | None = None,
        character_session_mode: str | None = None,
        lifecycle_owner_id: str | None = None,
        work_admission: object | None = None,
        activation_context: ActivationOwnedTtsRequestContext | None = None,
    ) -> str:
        """Queue model/runtime initialization without generating audio."""

        request_id = request_id or uuid4().hex
        if character_session_mode not in (None, EXPLICIT_CHARACTER_SESSION_MODE):
            raise ValueError("character_session_mode must be None or 'explicit'")
        if lifecycle_owner_id is not None and (
            character_session_mode != EXPLICIT_CHARACTER_SESSION_MODE
            or not isinstance(lifecycle_owner_id, str)
            or not lifecycle_owner_id.strip()
        ):
            raise ValueError(
                "lifecycle_owner_id requires an explicit character session"
            )
        if work_admission is not None and lifecycle_owner_id is None:
            raise ValueError("work_admission requires an explicit lifecycle owner")
        if activation_context is None and work_admission is not None:
            # Narrow compatibility adapter for the C-C2/C-C4 call surface.
            activation_context = ActivationOwnedTtsRequestContext.capture(
                work_admission,
                operation_id=request_id,
                character_session_id=lifecycle_owner_id,
            )
        if activation_context is not None and (
            lifecycle_owner_id is None
            or activation_context.operation_id != request_id
            or activation_context.character_session_id != lifecycle_owner_id
        ):
            raise ValueError("preload activation context correlation mismatch")
        resolved_reference = (
            Path(reference_audio).expanduser().resolve(strict=False)
            if reference_audio is not None
            else None
        )
        if self._closing or not self._accepts_new_requests:
            request = _QueuedPreloadRequest(
                request_id=request_id,
                reference_audio=resolved_reference,
                character_session_mode=character_session_mode,
                lifecycle_owner_id=lifecycle_owner_id,
                work_admission=work_admission,
                activation_context=activation_context,
            )
            self._emit_failure(
                request,
                "service_shutting_down",
                "音声生成serviceは終了処理中です。",
            )
            return request_id
        request = _QueuedPreloadRequest(
            request_id=request_id,
            reference_audio=resolved_reference,
            character_session_mode=character_session_mode,
            lifecycle_owner_id=lifecycle_owner_id,
            work_admission=work_admission,
            activation_context=activation_context,
        )
        if not self._admit_worker_request(request):
            return request_id
        pending_negotiation = self._pending_capability_negotiation(
            self._current_worker
        )
        if (
            pending_negotiation is not None
            and pending_negotiation.character_session_mode == character_session_mode
            and pending_negotiation.lifecycle_owner_id == lifecycle_owner_id
            and pending_negotiation.work_admission is work_admission
        ):
            return pending_negotiation.request_id
        if (
            self._preload_state == TtsPreloadState.LOADING
            and self._preload_request_id is not None
            and any(
                isinstance(item, _QueuedPreloadRequest)
                and item.request_id == self._preload_request_id
                and item.character_session_mode == character_session_mode
                and item.lifecycle_owner_id == lifecycle_owner_id
                and item.work_admission is work_admission
                and item.activation_context == activation_context
                for item in self._accepted_requests.values()
            )
        ):
            return self._preload_request_id
        if (
            self._preload_state == TtsPreloadState.READY
            and self.is_running
            and not self._forced_stopping
            and self.capability_negotiation_complete
            and self._current_worker is not None
            and self._current_worker.character_session_mode
            == (character_session_mode or "legacy")
            and self._current_worker.preload_lifecycle_owner_id
            == lifecycle_owner_id
        ):
            return self._preload_request_id or request_id

        from app.services.personal_local_trial import is_trial
        if not is_trial(self._local_worker_launch):
            request = _QueuedPreloadRequest(
                request_id=request_id,
                reference_audio=resolved_reference,
                character_session_mode=character_session_mode,
                lifecycle_owner_id=lifecycle_owner_id,
                work_admission=work_admission,
                activation_context=activation_context,
            )
        # First-trial consumption belongs to the original internal submission,
        # not another object reconstructed with the same public request ID.
        self._preload_request_id = request_id

        if not self._request_admission_open(request):
            self._emit_failure(
                request,
                "activation_admission_closed",
                "activation admissionが終了しています。",
            )
            return request_id

        if (
            request.reference_audio is not None
            and not request.reference_audio.is_file()
        ):
            self._emit_failure(
                request,
                "missing_reference",
                "参照音声ファイルが見つかりません。",
            )
            return request_id
        if _REQUEST_ID_RE.fullmatch(request_id) is None:
            request = _QueuedPreloadRequest(
                request_id=request_id,
                reference_audio=resolved_reference,
                character_session_mode=character_session_mode,
                lifecycle_owner_id=lifecycle_owner_id,
                work_admission=work_admission,
                activation_context=activation_context,
            )
            self._emit_failure(
                request,
                "invalid_request_id",
                "TTS preload request IDの形式が正しくありません。",
            )
            return request_id
        if not self._tts_root.is_dir():
            self._emit_failure(
                request,
                "tts_root_not_found",
                "Irodori-TTS repositoryが見つかりません。",
            )
            return request_id
        if not self._python_executable.is_file():
            self._emit_failure(
                request,
                "executable_not_found",
                "Irodori-TTS用Python executableが見つかりません。",
            )
            return request_id
        if not self._ensure_output_directory(request):
            return request_id

        self._last_preload_failure = None
        # Queue ownership must be established before the synchronous state
        # notification can reenter shutdown().
        if not self._register_request(request):
            return request_id
        if not self._request_admission_open(request):
            self._terminalize_frozen_cancellations(
                (request,),
                reason="activation_admission_closed",
            )
            return request_id
        self._queue.append(request)
        worker = self._current_worker
        if (
            worker is not None
            and self._matches_worker_identity(worker)
            and worker.lifecycle in {
                _WorkerLifecycle.STARTING,
                _WorkerLifecycle.RUNNING,
            }
            and self._generation_transition is None
            and self._request_assignment_eligible(worker, request)
        ):
            if self._assign_preload_physical_ownership(worker, request):
                worker.capability_negotiation_request = request
        self._set_preload_state(TtsPreloadState.LOADING)
        self._cancel_revoked_requests()
        if self._closing or not self._accepts_new_requests:
            return request_id
        self._dispatch_next()
        return request_id

    def preload_character_session(
        self,
        *,
        request_id: str,
        character_session_id: str,
        work_admission: object | None = None,
        activation_context: ActivationOwnedTtsRequestContext | None = None,
    ) -> TtsPreloadAcceptance:
        """Accept an explicit preload and expose its physical worker owner."""

        accepted_request_id = self.preload(
            request_id=request_id,
            character_session_mode=EXPLICIT_CHARACTER_SESSION_MODE,
            lifecycle_owner_id=character_session_id,
            work_admission=work_admission,
            activation_context=activation_context,
        )
        registered_request = self._character_session_preload_request(
            request_id=accepted_request_id,
            character_session_id=character_session_id,
        )
        accepted = bool(
            registered_request is not None
            and registered_request.terminal_kind is None
        )
        physical_state, worker_generation, _matched = (
            self._character_session_preload_physical_outcome(
                request_id=accepted_request_id,
                character_session_id=character_session_id,
            )
        )
        if accepted and worker_generation is None:
            # CharacterSession ownership must be observable before this call
            # returns, including while QProcess is still Starting.
            self._run_dispatch()
            physical_state, worker_generation, _matched = (
                self._character_session_preload_physical_outcome(
                    request_id=accepted_request_id,
                    character_session_id=character_session_id,
                )
            )
        if (
            not accepted
            and registered_request is None
            and worker_generation is None
            and physical_state is TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
        ):
            # A callback-capable pre-registration rejection returned without
            # ever making this exact submission eligible for allocation.
            ownership = self._preload_physical_ownership.get(
                (accepted_request_id, character_session_id)
            )
            if ownership is not None:
                self._mark_preload_ownership_without_physical_allocation(ownership)
                physical_state = ownership.physical_state
        ownership = self._preload_physical_ownership.get(
            (accepted_request_id, character_session_id)
        )
        completion_receipt = (
            self._handoff_preload_completion_receipt(ownership)
            if ownership is not None
            else (
                registered_request.completion_receipt
                if registered_request is not None
                else self._preload_receipt_history.get(
                    (accepted_request_id, character_session_id)
                )
            )
        )
        return TtsPreloadAcceptance(
            request_id=accepted_request_id,
            worker_generation=worker_generation,
            accepted=accepted,
            physical_state=physical_state,
            completion_receipt=completion_receipt,
        )

    def retire_character_session_preload(
        self,
        reason: str,
        *,
        request_id: str,
        character_session_id: str,
    ) -> TtsPreloadAcceptance:
        """Resolve or cancel one owned preload before Runtime realization."""

        if reason not in {"character_switch", "session_initialization_failed"}:
            raise ValueError("unsupported preload retirement reason")
        request = self._character_session_preload_request(
            request_id=request_id,
            character_session_id=character_session_id,
        )
        physical_state, physical_worker_generation, matched = (
            self._character_session_preload_physical_outcome(
                request_id=request_id,
                character_session_id=character_session_id,
            )
        )
        if physical_worker_generation is not None:
            return TtsPreloadAcceptance(
                request_id,
                physical_worker_generation,
                matched,
                TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING,
            )
        if physical_state in {
            TtsPreloadPhysicalState.PHYSICALLY_SETTLED,
            TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED,
        }:
            return TtsPreloadAcceptance(
                request_id,
                None,
                False,
                physical_state,
            )
        if request is None:
            # No exact provenance means stale/nonmatching, not physical proof.
            # ``accepted=False`` plus pending/no-generation is the conservative
            # existing-result representation of that outcome.
            return TtsPreloadAcceptance(
                request_id,
                None,
                False,
                TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING,
            )
        if request.terminal_kind is not None:
            receipt = self._mark_preload_without_physical_allocation(request)
            settled_state = (
                receipt.physical_state
                if receipt is not None
                else TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED
            )
            return TtsPreloadAcceptance(
                request_id,
                None,
                False,
                settled_state,
            )

        self._queue = deque(item for item in self._queue if item is not request)
        worker = self._current_worker
        if worker is not None and worker.capability_negotiation_request is request:
            worker.capability_negotiation_request = None
        if self._preload_request_id == request_id:
            self._preload_request_id = None
        self._set_preload_state(TtsPreloadState.NOT_STARTED)
        receipt = self._mark_preload_without_physical_allocation(request)
        settled_state = (
            receipt.physical_state
            if receipt is not None
            else TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED
        )
        if not self._claim_terminal(request, "cancelled"):
            return TtsPreloadAcceptance(
                request_id,
                None,
                False,
                settled_state,
            )
        cancellation = TtsPreloadCancellation(
            request_id=request_id,
            reason=f"runtime_retired:{reason}",
            worker_generation=None,
        )
        # Let the accepting preload call unwind before its owner can become
        # CLOSED; the terminal request remains owned until this notification.
        QTimer.singleShot(
            0,
            partial(
                self._emit_claimed_preload_cancelled,
                request,
                cancellation,
            ),
        )
        return TtsPreloadAcceptance(
            request_id,
            None,
            True,
            settled_state,
        )

    def character_session_preload_worker_generation(
        self,
        *,
        request_id: str,
        character_session_id: str,
    ) -> int | None:
        """Return the physically owned worker for an accepted preload, if any.

        This pure query intentionally includes a worker that is already retiring.
        It lets the Session owner recover correlation while a materialization
        signal is paused in another subscriber's nested event loop.
        """

        _physical_state, worker_generation, _matched = (
            self._character_session_preload_physical_outcome(
                request_id=request_id,
                character_session_id=character_session_id,
            )
        )
        return worker_generation

    def character_session_preload_retirement_complete(
        self,
        *,
        request_id: str,
        character_session_id: str,
    ) -> bool:
        """Prove settled or conclusively absent physical preload ownership."""

        physical_state, _worker_generation, matched = (
            self._character_session_preload_physical_outcome(
                request_id=request_id,
                character_session_id=character_session_id,
            )
        )
        return bool(
            matched
            and physical_state
            in {
                TtsPreloadPhysicalState.PHYSICALLY_SETTLED,
                TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED,
            }
        )

    def _character_session_preload_physical_outcome(
        self,
        *,
        request_id: str,
        character_session_id: str,
    ) -> tuple[TtsPreloadPhysicalState, int | None, bool]:
        """Observe exact physical state without creating or advancing ownership."""

        key = (request_id, character_session_id)
        ownership = self._preload_physical_ownership.get(key)
        if ownership is not None:
            return (
                ownership.physical_state,
                (
                    ownership.worker_generation
                    if ownership.physical_state
                    is TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
                    else None
                ),
                True,
            )
        receipt = self._preload_receipt_history.get(key)
        if receipt is not None:
            return receipt.physical_state, receipt.worker_generation, True
        request = self._character_session_preload_request(
            request_id=request_id,
            character_session_id=character_session_id,
        )
        if request is not None and request.completion_receipt is not None:
            receipt = request.completion_receipt
            return receipt.physical_state, receipt.worker_generation, True
        worker = self._current_worker
        if (
            worker is not None
            and self._matches_worker_identity(worker)
            and worker.preload_cleanup_request_id == request_id
            and worker.preload_cleanup_owner_id == character_session_id
        ):
            if worker.lifecycle in {
                _WorkerLifecycle.STARTING,
                _WorkerLifecycle.RUNNING,
                _WorkerLifecycle.RETIRING,
            }:
                # Exact live worker correlation is observable even if a caller
                # reaches this compatibility path before request registration.
                # A retained RETIRED enum is deliberately not completion proof:
                # finalization records that fact in live provenance/receipt.
                return (
                    TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING,
                    worker.generation,
                    True,
                )
        return TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING, None, False

    def _ensure_preload_physical_ownership(
        self,
        *,
        request_id: str,
        lifecycle_owner_id: str,
    ) -> _PreloadPhysicalOwnershipRecord:
        key = (request_id, lifecycle_owner_id)
        ownership = self._preload_physical_ownership.get(key)
        if ownership is None:
            ownership = _PreloadPhysicalOwnershipRecord(
                request_id=request_id,
                lifecycle_owner_id=lifecycle_owner_id,
                receipt=TtsPreloadCompletionReceipt(
                    request_id=request_id,
                    character_session_id=lifecycle_owner_id,
                ),
            )
            self._preload_physical_ownership[key] = ownership
        return ownership

    def _initialize_preload_physical_ownership(
        self,
        request: _QueuedPreloadRequest,
    ) -> _PreloadPhysicalOwnershipRecord | None:
        """Create and pin canonical state for one genuinely new submission."""

        lifecycle_owner_id = request.lifecycle_owner_id
        if lifecycle_owner_id is None:
            return None
        key = (request.request_id, lifecycle_owner_id)
        ownership = self._preload_physical_ownership.get(key)
        if ownership is None:
            if request.terminal_kind is not None:
                return None
            pinned_receipt = request.completion_receipt
            if pinned_receipt is None:
                ownership = self._ensure_preload_physical_ownership(
                    request_id=request.request_id,
                    lifecycle_owner_id=lifecycle_owner_id,
                )
            else:
                if (
                    pinned_receipt.request_id != request.request_id
                    or pinned_receipt.character_session_id != lifecycle_owner_id
                ):
                    raise RuntimeError("preload completion receipt identity mismatch")
                if pinned_receipt.terminal:
                    return None
                ownership = _PreloadPhysicalOwnershipRecord(
                    request_id=request.request_id,
                    lifecycle_owner_id=lifecycle_owner_id,
                    receipt=pinned_receipt,
                )
                self._preload_physical_ownership[key] = ownership
        if request.completion_receipt is None:
            request.completion_receipt = ownership.receipt
        elif request.completion_receipt is not ownership.receipt:
            raise RuntimeError("preload completion receipt was replaced")
        return ownership

    @staticmethod
    def _sync_preload_receipt(
        ownership: _PreloadPhysicalOwnershipRecord,
    ) -> TtsPreloadCompletionReceipt:
        receipt = ownership.receipt
        receipt._synchronize(
            ownership.physical_state,
            ownership.worker_generation,
        )
        return receipt

    def _handoff_preload_completion_receipt(
        self,
        ownership: _PreloadPhysicalOwnershipRecord,
    ) -> TtsPreloadCompletionReceipt:
        ownership.receipt_handed_off = True
        receipt = self._sync_preload_receipt(ownership)
        self._maybe_reclaim_preload_physical_ownership(ownership)
        return receipt

    def _maybe_reclaim_preload_physical_ownership(
        self,
        ownership: _PreloadPhysicalOwnershipRecord,
    ) -> None:
        receipt = self._sync_preload_receipt(ownership)
        if not ownership.receipt_handed_off or not receipt.terminal:
            return
        key = (ownership.request_id, ownership.lifecycle_owner_id)
        if self._preload_physical_ownership.get(key) is not ownership:
            return
        del self._preload_physical_ownership[key]
        self._preload_receipt_history[key] = receipt
        self._preload_receipt_history.move_to_end(key)
        while len(self._preload_receipt_history) > self._preload_receipt_history_limit:
            self._preload_receipt_history.popitem(last=False)

    def _assign_preload_physical_ownership(
        self,
        worker: _WorkerGenerationRecord,
        request: _QueuedPreloadRequest,
    ) -> bool:
        if not self._associate_worker_lifecycle(
            worker,
            submission_request_id=request.request_id,
            character_session_id=request.lifecycle_owner_id,
        ):
            return False
        worker.preload_lifecycle_owner_id = request.lifecycle_owner_id
        worker.preload_cleanup_request_id = request.request_id
        worker.preload_cleanup_owner_id = request.lifecycle_owner_id
        if request.lifecycle_owner_id is None:
            return True
        ownership = self._initialize_preload_physical_ownership(request)
        if ownership is None:
            return False
        ownership.worker_generation = worker.generation
        ownership.physical_state = TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
        self._sync_preload_receipt(ownership)
        return True

    def _associate_worker_lifecycle(
        self,
        worker: _WorkerGenerationRecord,
        *,
        submission_request_id: str,
        character_session_id: str | None,
        runtime_generation: str | None = None,
    ) -> bool:
        """Assign or verify the one exact Session owner of a worker generation."""

        if character_session_id is None:
            return worker.lifecycle_owner is None
        if (
            not self._matches_worker_identity(worker)
            or worker.lifecycle
            not in {_WorkerLifecycle.STARTING, _WorkerLifecycle.RUNNING}
            or self._generation_transition is not None
        ):
            return False
        owner = worker.lifecycle_owner
        if owner is None:
            worker.lifecycle_owner = _WorkerLifecycleOwnership(
                submission_request_id=submission_request_id,
                worker_generation=worker.generation,
                character_session_id=character_session_id,
                runtime_generation=runtime_generation,
            )
            return True
        if (
            owner.worker_generation != worker.generation
            or owner.character_session_id != character_session_id
        ):
            return False
        if runtime_generation is None or owner.runtime_generation == runtime_generation:
            return True
        if owner.runtime_generation is not None:
            return False
        worker.lifecycle_owner = _WorkerLifecycleOwnership(
            submission_request_id=owner.submission_request_id,
            worker_generation=owner.worker_generation,
            character_session_id=owner.character_session_id,
            runtime_generation=runtime_generation,
        )
        return True

    def _worker_lifecycle_matches(
        self,
        worker: _WorkerGenerationRecord,
        *,
        character_session_id: str,
        worker_generation: int,
        runtime_generation: str | None = None,
    ) -> bool:
        """Central assignment/retirement eligibility rule for explicit work."""

        owner = worker.lifecycle_owner
        return bool(
            self._matches_worker_identity(worker)
            and owner is not None
            and owner.worker_generation == worker_generation == worker.generation
            and owner.character_session_id == character_session_id
            and (
                runtime_generation is None
                or owner.runtime_generation == runtime_generation
            )
        )

    def _request_assignment_eligible(
        self,
        worker: _WorkerGenerationRecord,
        request: _QueuedRequest,
    ) -> bool:
        """Return whether queued work may use this physical generation."""

        if not self._request_admission_open(request):
            return False
        if isinstance(request, _QueuedPreloadRequest):
            owner_id = request.lifecycle_owner_id
            owner = worker.lifecycle_owner
            if owner_id is None:
                return owner is None
            return bool(owner is None or owner.character_session_id == owner_id)
        character_session_id = getattr(request, "character_session_id", None)
        required_generation = getattr(request, "required_worker_generation", None)
        runtime_generation = getattr(request, "runtime_generation", None)
        if character_session_id is None:
            return True
        if required_generation is None:
            return False
        return self._worker_lifecycle_matches(
            worker,
            character_session_id=character_session_id,
            worker_generation=required_generation,
            runtime_generation=runtime_generation,
        )

    def _request_allocation_eligible(self, request: _QueuedRequest) -> bool:
        """Whether this request may justify allocating a fresh worker."""

        if not self._request_admission_open(request):
            return False
        if isinstance(request, _QueuedPreloadRequest):
            return True
        # Explicit Session work is correlated to an already allocated worker
        # generation and may never manufacture a replacement Runtime.
        return getattr(request, "character_session_id", None) is None

    def _preload_work_admission_open(self, request: _QueuedPreloadRequest) -> bool:
        """Inspect the exact attempt guard without consulting product pointers."""

        return self._request_admission_open(request)

    @staticmethod
    def _validate_activation_context(
        request: _QueuedRequest,
        *,
        character_session_id: str | None,
    ) -> None:
        context = request.activation_context
        if context is None:
            # Explicit legacy adapter: C-C2 callers without product activation.
            return
        if (
            context.operation_id != request.request_id
            or context.character_session_id != character_session_id
        ):
            raise ValueError("TTS activation context correlation mismatch")
        if (
            isinstance(request, _QueuedGenerationRequest)
            and context.voice_authority is None
        ):
            raise ValueError("activation-owned generation requires voice authority")

    def _request_admission_open(self, request: _QueuedRequest) -> bool:
        if not self._accepts_new_requests or request.terminal_kind is not None:
            return False
        context = request.activation_context
        if context is not None:
            return context.is_open
        authority = request.legacy_start_authority
        if authority is not None:
            return authority.is_open
        # Validation before acceptance has no start authority yet. Such a
        # request cannot pass _try_commit_request_start.
        return request.acceptance_order == 0 and request.terminal_kind is None

    def _try_commit_request_start(
        self,
        request: _QueuedRequest,
        boundary: str,
    ) -> bool:
        if (
            not self._accepts_new_requests
            or request.acceptance_order == 0
            or request.terminal_kind is not None
        ):
            return False
        context = request.activation_context
        if context is not None and not context.initialization_current():return False
        # Exact voice readiness may invoke a bound predicate. Evaluate it
        # outside the shared gate, then commit against AppClose below.
        if context is not None and not context.try_commit(boundary):
            return False
        with self._admission_guard():
            if (
                not self._accepts_new_requests
                or request.acceptance_order == 0
                or request.terminal_kind is not None
                or (context is not None and not context.conversation_current())
                or (context is not None and not context.initialization_current())
            ):
                return False
            if self._real_worker_launch is not None and not self._real_request_matches(request):
                return False
            if self._local_worker_launch is not None and not self._local_request_matches(request):
                return False
            if boundary in {"process-start", "prepared-start", "native-resume", "wire-send"} and not self._worker_launch_admitted(
                self._process if boundary != "wire-send" else None
            ):
                return False
            if (
                not self._accepts_new_requests
                or request.terminal_kind is not None
                or (context is not None and not context.admission.is_open)
                or (context is not None and not context.initialization_current())
            ):
                return False
            if context is None:
                authority = request.legacy_start_authority
                committed = bool(
                    authority is not None
                    and authority.try_commit(request.request_id, request.acceptance_order)
                )
            else:
                committed = True
            if committed and boundary == "process-start":
                worker = self._current_worker
                if (
                    worker is not None
                    and self._matches_worker_identity(worker)
                    and worker.startup_request is request
                    and not worker.authoritatively_finalized
                ):
                    # Publish ownership before a caller can observe the successful
                    # commit or reenter retirement at the start-call boundary.
                    worker.process_start_committed = True
                    worker.start_handoff_in_flight = True
            return committed

    def _cancel_revoked_preload_requests(self) -> None:
        """Compatibility name for universal exact-attempt queue reclamation."""

        self._cancel_revoked_requests()

    def _cancel_revoked_requests(self) -> None:
        """Remove every revoked activation-owned request exactly once."""

        while True:
            request = next(
                (
                    queued
                    for queued in self._queue
                    if not self._request_admission_open(queued)
                ),
                None,
            )
            if request is None:
                return
            self._queue = deque(
                queued for queued in self._queue if queued is not request
            )
            batch = self._begin_terminal_batch("activation_revoked", (request,))
            try:
                self._terminalize_frozen_cancellations(
                    (request,),
                    reason="activation_admission_closed",
                )
            finally:
                self._finish_terminal_batch(batch)

    def _mark_preload_without_physical_allocation(
        self,
        request: _QueuedPreloadRequest,
    ) -> TtsPreloadCompletionReceipt | None:
        if request.lifecycle_owner_id is None:
            return None
        key = (request.request_id, request.lifecycle_owner_id)
        ownership = self._preload_physical_ownership.get(key)
        pinned_receipt = request.completion_receipt
        if pinned_receipt is not None:
            if (
                pinned_receipt.request_id != request.request_id
                or pinned_receipt.character_session_id != request.lifecycle_owner_id
            ):
                raise RuntimeError("preload completion receipt identity mismatch")
            if ownership is None:
                # Terminal notification may reenter long enough to evict this
                # receipt from bounded diagnostic history. The accepted request
                # still owns the canonical exact fact through settlement.
                return pinned_receipt
            if ownership.receipt is not pinned_receipt:
                raise RuntimeError("preload completion receipt was replaced")
        if ownership is None:
            # Repeated/stale settlement after authoritative reclamation has no
            # live service state to advance. The request-owned canonical receipt
            # (handled above) is the only correctness fact allowed to survive.
            return None
        receipt = self._mark_preload_ownership_without_physical_allocation(ownership)
        if request.completion_receipt is None:
            request.completion_receipt = receipt
        return receipt

    def _mark_preload_ownership_without_physical_allocation(
        self,
        ownership: _PreloadPhysicalOwnershipRecord,
    ) -> TtsPreloadCompletionReceipt:
        """Record proven non-allocation without erasing physical provenance."""

        if (
            ownership.worker_generation is not None
            or ownership.physical_state
            is TtsPreloadPhysicalState.PHYSICALLY_SETTLED
        ):
            return self._sync_preload_receipt(ownership)
        ownership.physical_state = TtsPreloadPhysicalState.CONCLUSIVELY_UNALLOCATED
        receipt = self._sync_preload_receipt(ownership)
        self._maybe_reclaim_preload_physical_ownership(ownership)
        return receipt

    def _mark_preload_generation_physically_settled(self, generation: int) -> None:
        for ownership in tuple(self._preload_physical_ownership.values()):
            if (
                ownership.worker_generation == generation
                and ownership.physical_state
                is TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
            ):
                ownership.physical_state = TtsPreloadPhysicalState.PHYSICALLY_SETTLED
                self._sync_preload_receipt(ownership)
                self._maybe_reclaim_preload_physical_ownership(ownership)

    def _terminalize_unallocated_preload_before_notification(
        self,
        request: _QueuedPreloadRequest,
    ) -> None:
        """Publish a proven no-worker outcome before its consumer callback."""

        if request.lifecycle_owner_id is None:
            return
        ownership = self._preload_physical_ownership.get(
            (request.request_id, request.lifecycle_owner_id)
        )
        if ownership is None or not ownership.receipt_handed_off:
            # Pre-registration synchronous failures have no consumer-owned
            # receipt yet and retain their existing return-time reconciliation.
            return
        if self._owned_preload_worker_generation(request) is None:
            self._mark_preload_without_physical_allocation(request)

    def claim_character(
        self,
        character_session_id: str,
        runtime_generation: str,
        character_voice: TtsCharacterVoice,
        *,
        worker_generation: int,
        request_id: str | None = None,
        activation_context: ActivationOwnedTtsRequestContext | None = None,
    ) -> str:
        """Queue one explicit immutable character claim for the current Runtime."""

        request_id = request_id or uuid4().hex
        if not isinstance(character_session_id, str) or not character_session_id.strip():
            raise ValueError("character_session_id must not be empty")
        if not isinstance(runtime_generation, str) or not runtime_generation:
            raise ValueError("runtime_generation must not be empty")
        character_voice.protocol_payload()
        request = _QueuedCharacterClaimRequest(
            request_id=request_id,
            character_session_id=character_session_id,
            runtime_generation=runtime_generation,
            required_worker_generation=worker_generation,
            character_voice=character_voice,
            activation_context=activation_context,
        )
        self._validate_activation_context(
            request,
            character_session_id=character_session_id,
        )
        if self._closing or not self._accepts_new_requests:
            self._emit_failure(
                request,
                "service_shutting_down",
                "音声生成serviceは終了処理中です。",
            )
            return request_id
        if not self._admit_worker_request(request):
            return request_id
        if not self._request_admission_open(request):
            self._emit_failure(
                request,
                "activation_admission_closed",
                "activation admissionが終了しています。",
                stage="claim",
                retirement_required=False,
            )
            return request_id
        if _REQUEST_ID_RE.fullmatch(request_id) is None:
            self._emit_failure(
                request,
                "invalid_request_id",
                "TTS claim request IDの形式が正しくありません。",
            )
            return request_id
        worker = self._current_worker
        if (
            not self._owns_current_runtime(worker)
            or worker is None
            or worker.generation != worker_generation
            or worker.runtime_generation != runtime_generation
            or worker.character_session_mode != EXPLICIT_CHARACTER_SESSION_MODE
            or not self.supports_character_sessions
        ):
            self._emit_failure(
                request,
                "runtime_unavailable",
                "character claimに利用できるexplicit Runtimeがありません。",
                stage="claim",
                reason="runtime_correlation_mismatch",
                retirement_required=False,
            )
            return request_id
        if any(
            accepted.request_id == request_id
            for accepted in self._accepted_requests.values()
        ):
            self._emit_failure(
                request,
                "duplicate_request_id",
                "TTS request IDが重複しています。",
                retirement_required=False,
            )
            return request_id
        if not self._associate_worker_lifecycle(
            worker,
            submission_request_id=request_id,
            character_session_id=character_session_id,
            runtime_generation=runtime_generation,
        ):
            self._emit_failure(
                request,
                "runtime_unavailable",
                "character claimのworker generationは別のsessionが所有しています。",
                stage="claim",
                reason="worker_lifecycle_owned_by_other_session",
                retirement_required=False,
            )
            return request_id

        if not self._register_request(request):
            return request_id
        if not self._request_admission_open(request):
            self._terminalize_frozen_cancellations(
                (request,),
                reason="activation_admission_closed",
            )
            return request_id
        self._queue.append(request)
        self._dispatch_next()
        return request_id

    def prepare_voice(
        self,
        reference_audio: Path | str,
        settings: Mapping[str, Any] | None = None,
        *,
        request_id: str | None = None,
        speculative: bool = False,
        character_session_id: str | None = None,
        runtime_generation: str | None = None,
        worker_generation: int | None = None,
        retirement_required_on_cancel: bool = False,
        activation_context: ActivationOwnedTtsRequestContext | None = None,
    ) -> str:
        """Queue reference preparation without allocating a WAV.

        Future background callers should pass ``speculative=True`` so an unsent
        prepare remains behind newly accepted user speech.
        """

        request_id = request_id or uuid4().hex
        settings_valid = self._local_settings_valid(settings)
        reference = VoiceReferenceSnapshot.create(reference_audio, settings if settings_valid else {})
        request = _QueuedPrepareVoiceRequest(
            request_id=request_id,
            reference=reference,
            reference_epoch=self._reference_epoch,
            source_generation=self._source_generation,
            speculative=speculative,
            runtime_generation=runtime_generation,
            character_session_id=character_session_id,
            required_worker_generation=worker_generation,
            retirement_required_on_cancel=retirement_required_on_cancel,
            activation_context=activation_context,
        )
        self._validate_activation_context(
            request,
            character_session_id=character_session_id,
        )
        if not settings_valid:
            self._emit_failure(request, 'invalid_settings', '音声生成settingsが不正です。', stage='settings_validation')
            return request_id
        if self._closing or not self._accepts_new_requests:
            self._emit_failure(
                request,
                "service_shutting_down",
                "音声生成serviceは終了処理中です。",
            )
            return request_id
        if not self._admit_worker_request(request):
            return request_id
        if not self._request_admission_open(request):
            self._emit_failure(
                request,
                "activation_admission_closed",
                "activation admissionが終了しています。",
            )
            return request_id
        if _REQUEST_ID_RE.fullmatch(request_id) is None:
            self._emit_failure(
                request,
                "invalid_request_id",
                "TTS prepare request IDの形式が正しくありません。",
            )
            return request_id
        if (character_session_id is None) != (runtime_generation is None):
            self._emit_failure(
                request,
                "invalid_request",
                "explicit prepareにはsession IDとRuntime generationの両方が必要です。",
            )
            return request_id
        if character_session_id is not None and worker_generation is None:
            self._emit_failure(
                request,
                "invalid_request",
                "explicit prepareにはworker generationが必要です。",
            )
            return request_id
        if retirement_required_on_cancel and character_session_id is None:
            self._emit_failure(
                request,
                "invalid_request",
                "cancel時のRuntime退役には明示session ownershipが必要です。",
            )
            return request_id

        if not self._explicit_session_is_current(
            character_session_id=character_session_id,
            runtime_generation=runtime_generation,
            worker_generation=worker_generation,
        ):
            self._emit_failure(
                request,
                "character_session_mismatch",
                "Prepared voiceのcharacter sessionが現在のRuntimeと一致しません。",
                stage="character_session",
                reason="character_session_mismatch",
            )
            return request_id

        self._activate_reference(reference)
        request.reference_epoch = self._reference_epoch
        request.source_generation = self._source_generation
        if not self._validate_request_admission_after_callbacks(
            request,
            session_mismatch_message=(
                "Prepared voiceのcharacter sessionが現在のRuntimeと一致しません。"
            ),
        ):
            return request_id
        if not reference.reference_audio.is_file():
            self._emit_failure(
                request,
                "missing_reference",
                "参照音声ファイルが見つかりません。",
            )
            return request_id
        if not self._tts_root.is_dir():
            self._emit_failure(
                request,
                "tts_root_not_found",
                "Irodori-TTS repositoryが見つかりません。",
            )
            return request_id
        if not self._python_executable.is_file():
            self._emit_failure(
                request,
                "executable_not_found",
                "Irodori-TTS用Python executableが見つかりません。",
            )
            return request_id
        if not self.supports_prepared_voice_handles:
            self._emit_failure(
                request,
                "prepared_voice_unsupported",
                "現在のTTS workerはPrepared voice handleに対応していません。",
            )
            return request_id
        if any(
            accepted.request_id == request_id
            for accepted in self._accepted_requests.values()
        ):
            self._emit_failure(
                request,
                "duplicate_request_id",
                "TTS request IDが重複しています。",
            )
            return request_id

        if not self._register_request(request):
            return request_id
        if not self._request_admission_open(request):
            self._terminalize_frozen_cancellations(
                (request,),
                reason="activation_admission_closed",
            )
            return request_id
        self._queue.append(request)
        logger.info(
            "Prepared voice requested (worker_generation=%s, request_id=%s)",
            self.worker_generation,
            request_id,
        )
        self._dispatch_next()
        return request_id

    def generate(
        self,
        text: str,
        reference_audio: Path | str | None = None,
        settings: Mapping[str, Any] | None = None,
        *,
        request_id: str | None = None,
        submission_token: TtsSubmissionToken | None = None,
        no_ref: bool = False,
        character_session_id: str | None = None,
        runtime_generation: str | None = None,
        worker_generation: int | None = None,
        activation_context: ActivationOwnedTtsRequestContext | None = None,
    ) -> str:
        """Queue one generation request and return its unique request ID."""

        request_started_at = self._timer()
        self._request_sequence += 1
        request_sequence = self._request_sequence
        request_id = request_id or uuid4().hex
        output_path = self._output_dir / f"unreserved-{uuid4().hex}.wav"
        resolved_reference = (
            Path(reference_audio).expanduser().resolve(strict=False)
            if reference_audio is not None
            else None
        )
        settings_valid = self._local_settings_valid(settings)
        reference_snapshot = (
            VoiceReferenceSnapshot.create(resolved_reference, settings if settings_valid else {})
            if resolved_reference is not None
            else None
        )
        request = _QueuedGenerationRequest(
            request_id=request_id,
            text=text.strip(),
            reference_audio=resolved_reference,
            reference_snapshot=reference_snapshot,
            reference_epoch=self._reference_epoch,
            source_generation=self._source_generation,
            no_ref=no_ref,
            output_path=output_path,
            reservation_key=None,
            settings=dict(settings or {}) if settings_valid else {},
            request_started_at=request_started_at,
            request_sequence=request_sequence,
            is_first_request=request_sequence == 1,
            worker_startup_required=self.worker_startup_required,
            submission_token=submission_token,
            activation_context=activation_context,
            runtime_generation=runtime_generation,
            character_session_id=character_session_id,
            required_worker_generation=worker_generation,
        )
        self._validate_activation_context(
            request,
            character_session_id=character_session_id,
        )

        if not settings_valid:
            self._emit_failure(request, 'invalid_settings', '音声生成settingsが不正です。', stage='settings_validation')
            return request_id

        # Explicit activation origin + missing Product provenance = reject.
        # Context-free direct callers use the legacy generation contract.
        # Optional Session metadata never changes either request's origin.
        if activation_context is not None and (
            character_session_id is None
            or worker_generation is None
            or runtime_generation is None
        ):
            self._emit_failure(
                request,
                "invalid_request",
                "activation-owned generation requires exact Session, worker, and Runtime provenance.",
            )
            return request_id

        if self._closing or not self._accepts_new_requests:
            self._emit_failure(
                request,
                "service_shutting_down",
                "音声生成serviceは終了処理中です。",
            )
            return request_id
        if not self._request_admission_open(request):
            self._emit_failure(
                request,
                "activation_admission_closed",
                "activation admissionが終了しています。",
            )
            return request_id
        if _REQUEST_ID_RE.fullmatch(request_id) is None:
            self._emit_failure(
                request,
                "invalid_request_id",
                "TTS request IDの形式が正しくありません。",
            )
            return request_id
        if (character_session_id is None) != (runtime_generation is None):
            self._emit_failure(
                request,
                "invalid_request",
                "explicit generationにはsession IDとRuntime generationの両方が必要です。",
            )
            return request_id
        if character_session_id is not None and worker_generation is None:
            self._emit_failure(
                request,
                "invalid_request",
                "explicit generationにはworker generationが必要です。",
            )
            return request_id
        if not request.text:
            self._emit_failure(request, "empty_text", "音声化する文章がありません。")
            return request_id
        if no_ref and reference_snapshot is not None:
            self._emit_failure(
                request,
                "invalid_request",
                "no_refと参照音声を同時に指定できません。",
            )
            return request_id
        if not no_ref and reference_snapshot is None:
            self._emit_failure(
                request,
                "missing_reference",
                "参照音声を指定してください。",
            )
            return request_id
        if not self._explicit_session_is_current(
            character_session_id=character_session_id,
            runtime_generation=runtime_generation,
            worker_generation=worker_generation,
        ):
            self._emit_failure(
                request,
                "character_session_mismatch",
                "generationのcharacter sessionが現在のRuntimeと一致しません。",
                stage="character_session",
                reason="character_session_mismatch",
            )
            return request_id

        if not self._admit_worker_request(request):
            return request_id
        self._activate_reference(reference_snapshot)
        request.reference_epoch = self._reference_epoch
        request.source_generation = self._source_generation
        if not self._validate_request_admission_after_callbacks(
            request,
            session_mismatch_message=(
                "generationのcharacter sessionが現在のRuntimeと一致しません。"
            ),
        ):
            return request_id
        binding = (
            self._valid_prepared_voice_binding(reference_snapshot)
            if reference_snapshot is not None
            else None
        )
        if (
            not no_ref
            and reference_snapshot is not None
            and not reference_snapshot.reference_audio.is_file()
            and binding is None
        ):
            self._emit_failure(
                request,
                "missing_reference",
                "参照音声ファイルが見つかりません。",
            )
            return request_id
        if not self._tts_root.is_dir():
            self._emit_failure(
                request,
                "tts_root_not_found",
                "Irodori-TTS repositoryが見つかりません。",
            )
            return request_id
        if not self._python_executable.is_file():
            self._emit_failure(
                request,
                "executable_not_found",
                "Irodori-TTS用Python executableが見つかりません。",
            )
            return request_id
        if not self._ensure_output_directory(request):
            return request_id

        try:
            # Registry-owned retry state is the only cleanup backlog source.
            # A recovered store can free capacity before this reservation.
            self.owned_wavs.retry_cleanup()
            output_path = self.owned_wavs.reserve(request_id)
        except OwnedWavLimitExceeded:
            self._emit_failure(
                request,
                "cleanup_backlog_exceeded",
                "音声出力fileの所有上限に達しました。",
            )
            return request_id
        except ValueError:
            self._emit_failure(
                request,
                "duplicate_request_id",
                "TTS request IDが重複しています。",
            )
            return request_id
        except OSError:
            logger.exception("Failed to persist the owned WAV reservation")
            self._emit_failure(
                request,
                "storage_failure",
                "音声出力の所有情報を保存できませんでした。",
            )
            return request_id
        except RuntimeError:
            logger.exception("Owned WAV boundary validation failed")
            self._emit_failure(
                request,
                "storage_failure",
                "音声出力の所有領域を安全に確認できませんでした。",
            )
            return request_id
        record = self.owned_wavs.get(request_id)
        if record is None:
            raise RuntimeError("owned WAV reservation disappeared after reserve")
        from app.services.personal_local_trial import is_trial
        if is_trial(self._local_worker_launch):
            request.output_path = output_path
            request.reservation_key = record.reservation_key
        else:
            request = _QueuedGenerationRequest(
                request_id=request.request_id,
                text=request.text,
                reference_audio=request.reference_audio,
                reference_snapshot=request.reference_snapshot,
                reference_epoch=request.reference_epoch,
                source_generation=request.source_generation,
                no_ref=request.no_ref,
                output_path=output_path,
                reservation_key=record.reservation_key,
                settings=request.settings,
                request_started_at=request.request_started_at,
                request_sequence=request.request_sequence,
                is_first_request=request.is_first_request,
                worker_startup_required=request.worker_startup_required,
                submission_token=request.submission_token,
                activation_context=request.activation_context,
                runtime_generation=request.runtime_generation,
                character_session_id=request.character_session_id,
                required_worker_generation=request.required_worker_generation,
            )
        self._output_obligations[record.reservation_key] = _OutputObligation(
            reservation_key=record.reservation_key,
            request_id=request.request_id,
            output_path=output_path,
        )

        if not self._register_request(request):
            return request_id
        if not self._request_admission_open(request):
            self._terminalize_frozen_cancellations(
                (request,),
                reason="activation_admission_closed",
            )
            return request_id
        self._enqueue_generation_request(request)
        self._emit_generation_request_accepted(request)
        self._dispatch_next()
        return request_id

    def cancel_pending(self, request_ids: list[str] | tuple[str, ...]) -> CancelPendingResult:
        """Remove only queued generation requests, preserving all remaining order."""

        unique_ids = tuple(dict.fromkeys(request_ids))
        requested = set(unique_ids)
        active_id = (
            self._active.request_id
            if isinstance(self._active, _QueuedGenerationRequest)
            else None
        )
        removable = {
            request.request_id
            for request in self._queue
            if isinstance(request, _QueuedGenerationRequest)
            and request.request_id in requested
        }
        removed_requests = [
            request
            for request in self._queue
            if isinstance(request, _QueuedGenerationRequest)
            and request.request_id in removable
        ]
        self._queue = deque(
            request
            for request in self._queue
            if not (
                isinstance(request, _QueuedGenerationRequest)
                and request.request_id in removable
            )
        )

        result = CancelPendingResult(
            removed_pending_ids=tuple(
                identity for identity in unique_ids if identity in removable
            ),
            active_ids=tuple(identity for identity in unique_ids if identity == active_id),
            not_pending_ids=tuple(
                identity
                for identity in unique_ids
                if identity not in removable and identity != active_id
            ),
        )
        batch = self._begin_terminal_batch(
            "pending_cancel",
            tuple(removed_requests),
        )
        cancellations: list[tuple[_QueuedGenerationRequest, TtsCancellation]] = []
        try:
            for request in removed_requests:
                request.cleanup_handed_off = self._request_generation_cleanup(request)
                if self._claim_terminal(request, "cancelled"):
                    cancellations.append(
                        (
                            request,
                            TtsCancellation(
                                request_id=request.request_id,
                                reason="pending_cancelled",
                                timing=self._complete_timing(request),
                                accepted_request=self._accepted_request_identity(request),
                                submission_token=request.submission_token,
                            ),
                        )
                    )
            for request, cancellation in cancellations:
                self._emit_claimed_generation_cancelled(request, cancellation)
        finally:
            self._finish_terminal_batch(batch)
        return result

    def cancel_prepare(self, request_id: str) -> bool:
        """Retire one prepare request without attempting GPU cancellation."""

        request = next(
            (
                item
                for item in self._queue
                if isinstance(item, _QueuedPrepareVoiceRequest)
                and item.request_id == request_id
            ),
            None,
        )
        was_queued = request is not None
        if request is None:
            active = self._active
            if (
                not isinstance(active, _QueuedPrepareVoiceRequest)
                or active.request_id != request_id
            ):
                return False
            request = active
            request.retired = True

        prepared_retirement = self._prepare_retirement_required_prepare_cancellation(
            request
        )
        transition = (
            prepared_retirement[0]
            if prepared_retirement is not None
            else None
        )
        retirement = (
            prepared_retirement[1]
            if prepared_retirement is not None
            else None
        )
        if was_queued:
            self._queue = deque(item for item in self._queue if item is not request)
        if not self._claim_terminal(request, "cancelled"):
            return False
        if transition is not None:
            # Keep the exact transition alive through every synchronous slot,
            # including a Manager-first slot that starts physical retirement.
            transition.initiator_depth += 1
        try:
            self._emit_claimed_prepare_cancelled(
                request,
                TtsPrepareCancellation(request_id, "prepare_cancelled"),
            )
        finally:
            if retirement is not None:
                self.retire_runtime(
                    retirement.reason,
                    worker_generation=retirement.worker_generation,
                    character_session_id=retirement.character_session_id,
                )
            if transition is not None:
                transition.initiator_depth -= 1
                self._try_complete_generation_transition(transition)
        if request is not self._active:
            self._dispatch_next()
        return True

    def prepare_runtime_retirement(
        self,
        reason: str,
        *,
        worker_generation: int,
        character_session_id: str | None = None,
    ) -> bool:
        """Fence one exact Runtime and freeze its cohort without completing retirement."""

        transition = self._generation_transition
        if transition is not None and transition.generation == worker_generation:
            worker = transition.worker
            if (
                not self._matches_worker_identity(worker)
                or not self._retirement_target_matches(
                    worker,
                    worker_generation=worker_generation,
                    character_session_id=character_session_id,
                    transition=transition,
                )
            ):
                return False
            # A worker-failure owner may already have established the stronger
            # fence.  Do not replace its runtime_lost lifecycle with a logical
            # Session retirement merely to satisfy this preparation barrier.
            return True
        return (
            self._prepare_runtime_retirement_transition(
                reason,
                worker_generation=worker_generation,
                character_session_id=character_session_id,
            )
            is not None
        )

    def _prepare_runtime_retirement_transition(
        self,
        reason: str,
        *,
        worker_generation: int,
        character_session_id: str | None = None,
        freeze_failure_membership: bool = False,
    ) -> _WorkerGenerationTransition | None:
        """Establish exact retirement ownership without publishing callbacks."""

        if reason not in {
            "character_switch",
            "worker_failure",
            "session_initialization_failed",
        }:
            raise ValueError("unsupported Runtime retirement reason")
        if self._closing:
            return None
        worker = self._current_worker
        if (
            worker is None
            or not self._matches_worker_identity(worker)
            or worker.generation != worker_generation
            or not self._retirement_target_matches(
                worker,
                worker_generation=worker_generation,
                character_session_id=character_session_id,
            )
        ):
            return None
        owner = worker.lifecycle_owner
        runtime_generation = (
            owner.runtime_generation if owner is not None else worker.runtime_generation
        )
        existing = self._runtime_retirement
        if existing is not None:
            if (
                existing.worker_generation != worker_generation
                or existing.runtime_generation != runtime_generation
                or existing.character_session_id != character_session_id
            ):
                return None
            retirement = existing
        else:
            retirement = _RuntimeRetirement(
                worker_generation=worker_generation,
                runtime_generation=runtime_generation,
                character_session_id=character_session_id,
                reason=reason,
            )

        transition = self._enter_generation_transition(
            worker,
            freeze_failure_membership=freeze_failure_membership,
        )
        if transition is None:
            return None
        if transition.reason == "worker_retirement":
            transition.reason = f"runtime_retirement:{retirement.reason}"
        self._runtime_retirement = retirement
        return transition

    def _retirement_target_matches(
        self,
        worker: _WorkerGenerationRecord,
        *,
        worker_generation: int,
        character_session_id: str | None,
        transition: _WorkerGenerationTransition | None = None,
    ) -> bool:
        """Match an exact saved lifecycle; ``None`` is never a Session wildcard."""

        owner = (
            transition.lifecycle_owner
            if transition is not None
            else worker.lifecycle_owner
        )
        if owner is None:
            return character_session_id is None
        return bool(
            character_session_id is not None
            and owner.worker_generation == worker_generation
            and owner.character_session_id == character_session_id
        )

    def retire_runtime(
        self,
        reason: str,
        *,
        worker_generation: int,
        character_session_id: str | None = None,
    ) -> bool:
        """Retire only the correlated worker Runtime while keeping this service reusable."""

        transition = self._prepare_runtime_retirement_transition(
            reason,
            worker_generation=worker_generation,
            character_session_id=character_session_id,
        )
        if transition is None:
            return False
        if transition.runtime_retirement_started:
            return True

        worker = transition.worker
        transition.runtime_retirement_started = True
        transition.stop_required = True
        transition.initiator_depth += 1
        try:
            # Preparation deliberately has no callbacks. Publish binding loss
            # only after exact generation and immutable cohort ownership exist.
            self._invalidate_prepared_voice_binding("worker became unusable")
            active_was_dispatched = worker.active_request is not None
            batch = self._retirement_terminal_batch(transition)
            self._terminalize_frozen_cancellations(
                transition.retirement_cohort,
                reason=f"runtime_retired:{reason}",
                process_exit_confirmed=False,
            )
            self._finish_terminal_batch(batch)
            retired_preload_ids = {
                request.request_id
                for request in transition.retirement_cohort
                if isinstance(request, _QueuedPreloadRequest)
            }
            if worker.readiness_request_id is not None:
                retired_preload_ids.add(worker.readiness_request_id)
            if self._preload_request_id in retired_preload_ids:
                self._preload_request_id = None
                self._last_preload_failure = None
                self._set_preload_state(TtsPreloadState.NOT_STARTED)

            state = worker.process.state()
            if worker.start_handoff_in_flight and state == QProcess.ProcessState.NotRunning:
                # A committed continuation can still invoke process.start().
                # The exact transition retains retirement until it returns.
                pass
            elif state == QProcess.ProcessState.NotRunning:
                transition.residual_processing_complete = True
                transition.process_finalized = True
                self._clear_worker_capability_negotiation(
                    worker, "Runtime retired"
                )
                worker.lifecycle = _WorkerLifecycle.RETIRED
            elif active_was_dispatched or state == QProcess.ProcessState.Starting:
                self._begin_forced_stop(transition)
            else:
                if worker.shutdown_timer is not None:
                    worker.shutdown_timer.start(self._shutdown_timeout_ms)
                self._send_shutdown_request()
        finally:
            transition.initiator_depth -= 1
            self._try_complete_generation_transition(transition)
        return True

    def reference_generated_output(
        self,
        request_id: str,
        output_path: Path | str,
    ) -> bool:
        """Transfer a ready owned WAV to a playback reference."""

        candidate = Path(output_path).expanduser().resolve(strict=False)
        obligation = self._find_output_obligation(
            request_id=request_id,
            output_path=candidate,
        )
        compatibility_created = obligation is None
        try:
            if obligation is None:
                record = self.owned_wavs.get(request_id)
                if (
                    record is None
                    or not self.owned_wavs.owns(candidate)
                    or record.path.resolve(strict=False) != candidate
                ):
                    return False
                obligation = self._compatibility_output_obligation(record)
            ack = self.owned_wavs.mark_referenced_reservation(
                obligation.reservation_key
            )
        except (KeyError, OSError, RuntimeError, ValueError):
            logger.exception("Failed to reference generated WAV")
            return False
        self._apply_output_ack(obligation, ack)
        obligation.awaiting_output_decision = False
        obligation.media_active = True
        if compatibility_created:
            # A recovered ready Registry record proves that its writer boundary
            # completed before this successful media handoff.
            obligation.logical_terminal_observed = True
            self._maybe_emit_request_physically_completed(obligation)
        return True

    def release_generated_output(self, output_path: Path | str) -> bool:
        """Release and clean an owned WAV after AudioPlayer detached its source."""

        candidate = Path(output_path).expanduser().resolve(strict=False)
        obligation = self._find_output_obligation(output_path=candidate)
        if obligation is None:
            try:
                request_id = self.owned_wavs.request_id_for_path(candidate)
                record = (
                    self.owned_wavs.get(request_id)
                    if request_id is not None
                    else None
                )
            except (OSError, RuntimeError):
                record = None
            if record is None:
                return False
            obligation = self._compatibility_output_obligation(record)
        # AudioPlayer emits source_released only after physical backend
        # destruction. Preserve that irreversible fact before Registry I/O.
        obligation.media_active = False
        obligation.awaiting_output_decision = False
        obligation.observed_facts.update(
            {
                OwnedWavFact.MEDIA_RELEASED,
                OwnedWavFact.CLEANUP_REQUESTED,
            }
        )
        self._retry_output_obligation(obligation)
        return {
            OwnedWavFact.MEDIA_RELEASED,
            OwnedWavFact.CLEANUP_REQUESTED,
        }.issubset(obligation.accepted_facts)

    def discard_generated_output(
        self,
        request_id: str,
        *,
        reservation_key: str,
    ) -> bool:
        """Discard only the exact immutable output named by the caller."""

        obligation = self._output_obligations.get(reservation_key)
        if obligation is None or obligation.request_id != request_id:
            return False
        if obligation.media_active:
            return False
        # Record discard responsibility before a boundary/persistence call.
        obligation.awaiting_output_decision = False
        obligation.observed_facts.add(OwnedWavFact.CLEANUP_REQUESTED)
        self._retry_output_obligation(obligation)
        return OwnedWavFact.CLEANUP_REQUESTED in obligation.accepted_facts

    def output_cleanup_receipt(
        self, identity: TtsAcceptedRequestIdentity
    ) -> TtsOutputCleanupReceipt | None:
        """Observe a live exact output without registering new ownership."""

        obligation = self._output_obligations.get(identity.reservation_key)
        if obligation is None or obligation.request_id != identity.request_id:
            return None
        return obligation.cleanup_receipt

    def retry_cleanup_handoffs(self) -> None:
        """Retry terminal requests whose cleanup owner was not established."""

        for obligation in tuple(self._output_obligations.values()):
            if obligation.pending_facts:
                obligation.retry_attempt = 0
                self._retry_output_obligation(obligation)

    def shutdown(self) -> None:
        """Request graceful asynchronous worker shutdown."""

        # The public frame still reads native process/timer state after terminal
        # batch notifications. Completion must not authorize Qt disposal there.
        with self._lifecycle_notification_barrier():
            self._shutdown_impl()

    def _shutdown_impl(self) -> None:

        if self._closing:
            self.retry_shutdown_maintenance()
            self._maybe_finish_shutdown()
            return
        self.close_admission()
        self._closing = True
        self.shutdown_started.emit()
        self._claim_unowned_outputs_for_shutdown()

        requests = tuple(self._queue)
        self._queue.clear()
        batch = self._begin_terminal_batch("shutdown_cancel", requests)
        notifications: list[tuple[_QueuedRequest, object]] = []
        try:
            for request in requests:
                if isinstance(request, _QueuedGenerationRequest):
                    request.cleanup_handed_off = (
                        self._cleanup_generation_after_terminal(request)
                    )
                    if self._claim_terminal(request, "cancelled"):
                        notifications.append(
                            (
                                request,
                                TtsCancellation(
                                    request_id=request.request_id,
                                    reason="service_shutting_down",
                                    timing=self._complete_timing(request),
                                    accepted_request=(
                                        self._accepted_request_identity(request)
                                    ),
                                    submission_token=request.submission_token,
                                ),
                            )
                        )
                elif isinstance(
                    request, _QueuedCharacterClaimRequest
                ) and self._claim_terminal(request, "cancelled"):
                    notifications.append(
                        (
                            request,
                            TtsCharacterClaimCancellation(
                                request_id=request.request_id,
                                reason="service_shutting_down",
                                character_session_id=request.character_session_id,
                            ),
                        )
                    )
                elif isinstance(
                    request, _QueuedPrepareVoiceRequest
                ) and self._claim_terminal(request, "cancelled"):
                    notifications.append(
                        (
                            request,
                            TtsPrepareCancellation(
                                request_id=request.request_id,
                                reason="service_shutting_down",
                            ),
                        )
                    )
                elif isinstance(request, _QueuedPreloadRequest):
                    worker_generation = self._owned_preload_worker_generation(
                        request
                    )
                    if self._claim_terminal(request, "cancelled"):
                        notifications.append(
                            (
                                request,
                                TtsPreloadCancellation(
                                    request_id=request.request_id,
                                    reason="service_shutting_down",
                                    worker_generation=worker_generation,
                                ),
                            )
                        )
            for request, notification in notifications:
                if isinstance(request, _QueuedGenerationRequest):
                    if not isinstance(notification, TtsCancellation):
                        raise TypeError("generation cancellation type mismatch")
                    self._emit_claimed_generation_cancelled(request, notification)
                elif isinstance(request, _QueuedCharacterClaimRequest):
                    if not isinstance(notification, TtsCharacterClaimCancellation):
                        raise TypeError("claim cancellation type mismatch")
                    self._emit_claimed_character_claim_cancelled(
                        request, notification
                    )
                elif isinstance(request, _QueuedPrepareVoiceRequest):
                    if not isinstance(notification, TtsPrepareCancellation):
                        raise TypeError("prepare cancellation type mismatch")
                    self._emit_claimed_prepare_cancelled(request, notification)
                else:
                    if not isinstance(notification, TtsPreloadCancellation):
                        raise TypeError("preload cancellation type mismatch")
                    self._emit_claimed_preload_cancelled(request, notification)
        finally:
            self._finish_terminal_batch(batch)

        worker = self._current_worker
        if self._process.state() == QProcess.ProcessState.NotRunning:
            self._set_preload_state(TtsPreloadState.NOT_STARTED)
            self._maybe_finish_shutdown()
            return

        if worker is not None and worker.shutdown_timer is not None:
            worker.shutdown_timer.start(self._shutdown_timeout_ms)
        if self._process.state() == QProcess.ProcessState.Running and self._active is None:
            self._send_shutdown_request()
        self._maybe_finish_shutdown()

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
        if not self._admit_worker_request(request):
            return False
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

    def _enqueue_generation_request(self, request: _QueuedGenerationRequest) -> None:
        """Put user speech ahead of only unsent speculative preparation."""

        queued = list(self._queue)
        for index, item in enumerate(queued):
            if isinstance(item, _QueuedPrepareVoiceRequest) and item.speculative:
                queued.insert(index, request)
                self._queue = deque(queued)
                return
        self._queue.append(request)

    def _dispatch_next(self) -> None:
        if not self._accepts_new_requests and not self._closing:
            return
        if self._dispatch_scheduled:
            return
        self._dispatch_scheduled = True
        QTimer.singleShot(0, self._run_dispatch)

    def _run_dispatch(self) -> None:
        self._dispatch_scheduled = False
        if self._dispatching:
            self._dispatch_next()
            return
        self._dispatching = True
        try:
            self._pump_queue()
        finally:
            self._dispatching = False
            self._maybe_finish_shutdown()

    def _pump_queue(self) -> None:
        if not self._accepts_new_requests and not self._closing:
            return
        if self._closing:
            if (
                self._active is None
                and self.is_running
                and not self._terminal_batches
                and self._generation_transition is None
            ):
                self._send_shutdown_request()
            return
        self._cancel_revoked_preload_requests()
        if self._closing or not self._accepts_new_requests:
            return
        if not self._can_dispatch():
            return
        if self._active is not None or not self._queue:
            return
        if not self._admit_worker_dispatch():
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

        worker = self._current_worker
        if worker is None:
            raise RuntimeError("running process has no worker generation record")
        request = next(
            (
                queued
                for queued in self._queue
                if self._request_assignment_eligible(worker, queued)
            ),
            None,
        )
        if request is None:
            return
        if not self._try_commit_request_start(request, "queue-selection"):
            self._cancel_revoked_requests()
            if self._queue:
                self._dispatch_next()
            return
        self._queue = deque(queued for queued in self._queue if queued is not request)
        request.lifecycle = _RequestLifecycle.DISPATCHED
        request.dispatched_generation = worker.generation
        if isinstance(request, _QueuedPreloadRequest):
            if not self._assign_preload_physical_ownership(worker, request):
                raise RuntimeError("preload lost worker lifecycle assignment")
        self._active = request
        self._send_active_request()

    def _can_dispatch(self) -> bool:
        if (
            self._closing
            or self._forced_stopping
            or self._protocol_processing_depth != 0
            or self._generation_transition is not None
            or self._terminal_batches
            or self._post_acceptance_notifications
        ):
            return False
        worker = self._current_worker
        state = self._process.state()
        if worker is None:
            return state == QProcess.ProcessState.NotRunning
        return (
            worker.lifecycle == _WorkerLifecycle.STARTING
            and state == QProcess.ProcessState.Starting
        ) or (
            worker.lifecycle == _WorkerLifecycle.RUNNING
            and state == QProcess.ProcessState.Running
        ) or (
            worker.lifecycle == _WorkerLifecycle.RETIRED
            and worker.authoritatively_finalized
            and state == QProcess.ProcessState.NotRunning
        )

    def _start_process(self) -> None:
        if self._native_transport and self._local_worker_launch is None and self._worker_generation != 0:
            self._fail_all(WORKER_ADMISSION_CODE, WORKER_ADMISSION_MESSAGE)
            return
        if not self._admit_worker_dispatch():
            return
        from app.services.personal_local_trial import is_trial
        if is_trial(self._local_worker_launch) and not self._local_worker_launch.begin_worker(self._process):
            self._fail_all(WORKER_ADMISSION_CODE, WORKER_ADMISSION_MESSAGE)
            return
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

        if self._current_worker is not None:
            self._clear_worker_capability_negotiation(
                self._current_worker,
                "worker generation changed",
            )
        else:
            self._invalidate_prepared_voice_binding("worker generation changed")
        # Capability/binding invalidation can synchronously reenter product
        # lifecycle code.  Revalidate the exact attempt at the final boundary
        # before a generation is allocated or a physical process is started.
        self._cancel_revoked_requests()
        if self._closing or not self._accepts_new_requests or not self._queue:
            return
        eligible_requests = tuple(
            request
            for request in self._queue
            if self._request_allocation_eligible(request)
        )
        startup_request = next(
            (
                request
                for request in eligible_requests
                if isinstance(request, _QueuedPreloadRequest)
            ),
            eligible_requests[0] if eligible_requests else None,
        )
        if startup_request is None:
            return
        if not self._admit_worker_dispatch():
            return
        if not self._try_commit_request_start(startup_request, "worker-allocation"):
            self._cancel_revoked_requests()
            return
        if self._current_worker is not None and self._local_worker_launch is not None:
            old = self._current_worker
            resources = old.process.resources
            if (not old.authoritatively_finalized or old.start_handoff_in_flight
                    or old.process.return_unknown or old.process.poll_error is not None
                    or resources is not None and not resources.observe()[0].complete):
                self._fail_all(WORKER_ADMISSION_CODE, WORKER_ADMISSION_MESSAGE)
                return
            from app.services.tts_native_transport import NativeTtsProcess
            self._process = NativeTtsProcess(self, local_launch=self._local_worker_launch, prepared_startup=True)
            old.process.deleteLater()
        elif self._current_worker is not None and not self._external_process:
            retired_process = self._process
            self._process = QProcess(self)
            retired_process.deleteLater()
        self._worker_generation += 1
        worker = _WorkerGenerationRecord(
            generation=self._worker_generation,
            process=self._process,
            startup_request=startup_request,
        )
        self._current_worker = worker
        self._source_crashed_worker = None
        self._source_retired_worker = None
        worker.start_timer = self._make_timer(
            lambda owned_worker=worker: self._on_start_timeout(owned_worker)
        )
        worker.request_timer = self._make_timer(
            lambda owned_worker=worker: self._on_generation_timeout(owned_worker)
        )
        worker.shutdown_timer = self._make_timer(
            lambda owned_worker=worker: self._on_shutdown_timeout(owned_worker)
        )
        self._connect_process(worker)

        process = worker.process
        if self._native_transport:
            process.start_domain_lock = self._admission_guard()
        process.setProgram(str(self._python_executable))
        process.setArguments(self._worker_arguments)
        process.setWorkingDirectory(str(self._tts_root if self._worker_cwd is None else self._worker_cwd))
        if self._worker_environment is not None:
            from PySide6.QtCore import QProcessEnvironment
            environment = QProcessEnvironment()
            for key, value in self._worker_environment.items():
                environment.insert(key, value)
            process.setProcessEnvironment(environment)
        if not self._try_commit_request_start(startup_request, "process-start-preparation"):
            self._finalize_denied_worker_start(worker)
            self._cancel_revoked_requests()
            if self._queue and not self._closing:
                self._dispatch_next()
            return
        if isinstance(startup_request, _QueuedPreloadRequest):
            worker.capability_negotiation_request = startup_request
            if not self._assign_preload_physical_ownership(worker, startup_request):
                self._finalize_denied_worker_start(worker)
                self._terminalize_frozen_cancellations(
                    (startup_request,),
                    reason="worker_allocation_rejected",
                )
                return
        if not self._admit_worker_dispatch(process):
            self._finalize_denied_worker_start(worker)
            return
        if not self._prepared_startup:
            worker.start_timer.start(self._start_timeout_ms)
        else:
            context=startup_request.activation_context
            deadline=None if context is None else context.initialization_deadline
            if deadline is None or not 0 < deadline-time.monotonic() <= 1200:
                self._finalize_denied_worker_start(worker)
                self._cancel_revoked_requests()
                return
            process.startup_ready_deadline=deadline
        # The successful exact-authority check records this worker's committed
        # start handoff before a reentrant observer can retire the generation.
        if not self._try_commit_request_start(startup_request, "process-start"):
            self._admit_worker_dispatch(process)
            self._finalize_denied_worker_start(worker)
            self._cancel_revoked_requests()
            if self._queue and not self._closing:
                self._dispatch_next()
            return
        try:
            process.start()
        except Exception:
            # QProcess normally reports FailedToStart through its signal, but
            # a synchronous binding/start-call failure has the same lifecycle.
            self._on_process_error(worker, QProcess.ProcessError.FailedToStart)
        finally:
            worker.start_handoff_in_flight = False
            self._resolve_committed_start_handoff(worker)
        self._emit_preload_worker_materialized(worker)
        if self._prepared_startup and self._worker_callback_may_mutate(worker):
            self.startup_progress.emit(worker.generation,'asset_preparing')

    def _resolve_committed_start_handoff(self, worker: _WorkerGenerationRecord) -> None:
        """Re-drive this generation's pending stop after the start call returns."""

        if not self._worker_callback_may_mutate(worker):
            return
        transition = self._generation_transition
        if transition is not None and transition.worker is worker:
            if transition.process_finalized:
                self._try_complete_generation_transition(transition)
            elif transition.stop_required:
                if worker.process.state() == QProcess.ProcessState.NotRunning:
                    transition.residual_processing_complete = True
                    transition.process_finalized = True
                    self._forced_stopping = False
                    self._clear_worker_capability_negotiation(
                        worker, "Runtime retired"
                    )
                    worker.lifecycle = _WorkerLifecycle.RETIRED
                    self._try_complete_generation_transition(transition)
                else:
                    self._begin_forced_stop(transition)
            return
        if self._closing:
            state = worker.process.state()
            if state == QProcess.ProcessState.Starting:
                if worker.shutdown_timer is not None:
                    worker.shutdown_timer.start(self._shutdown_timeout_ms)
            elif state == QProcess.ProcessState.Running:
                self._send_shutdown_request()

    def _finalize_denied_worker_start(self, worker: _WorkerGenerationRecord) -> None:
        """Retire an allocated generation that never crossed process start."""

        if not self._matches_worker_identity(worker) or worker.authoritatively_finalized:
            return
        if self._native_transport and worker.process.resources is not None:
            worker.process.terminate()
            return  # The same slot must publish exact physical return first.
        if worker.process_start_committed:
            raise RuntimeError("committed worker cannot be finalized as denied")
        owner = worker.lifecycle_owner
        worker.lifecycle = _WorkerLifecycle.RETIRED
        worker.authoritatively_finalized = True
        worker.startup_request = None
        worker.capability_negotiation_request = None
        worker.lifecycle_owner = None
        self._dispose_worker_timers(worker)
        self._mark_preload_generation_physically_settled(worker.generation)
        if owner is not None:
            # An explicit Session may have adopted the allocated generation.
            # Publish that exact ownership's terminal fact, without inventing
            # a QProcess.finished callback for a process that never existed.
            with self._lifecycle_notification_barrier():
                self.runtime_lost.emit(
                    TtsRuntimeLost(
                        worker_generation=worker.generation,
                        runtime_generation=owner.runtime_generation,
                        character_session_id=owner.character_session_id,
                        reason="process_start_denied",
                    )
                )
        self._maybe_finish_shutdown()

    def _connect_process(self, worker: _WorkerGenerationRecord) -> None:
        process = worker.process
        if self._native_transport:
            process.resumeRequested.connect(lambda owned=worker: self._resume_native_worker(owned))
            process.preparedRequested.connect(lambda owned=worker: self._continue_prepared_worker(owned))
        process.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        process.started.connect(
            lambda owned_worker=worker: self._on_process_started(owned_worker)
        )
        process.readyReadStandardOutput.connect(
            lambda owned_worker=worker: self._read_stdout(owned_worker)
        )
        process.readyReadStandardError.connect(
            lambda owned_worker=worker: self._drain_stderr(owned_worker)
        )
        process.finished.connect(
            lambda exit_code, exit_status, owned_worker=worker: self._on_process_finished(
                owned_worker,
                exit_code,
                exit_status,
            )
        )
        process.errorOccurred.connect(
            lambda error, owned_worker=worker: self._on_process_error(
                owned_worker,
                error,
            )
        )

    def _continue_prepared_worker(self, worker: _WorkerGenerationRecord) -> None:
        if worker.process.resources is not None and worker.process.resources._start_committed_at is not None:
            return  # Duplicate notification is not a new clock or authority.
        if (not self._worker_callback_may_mutate(worker) or worker.lifecycle is not _WorkerLifecycle.STARTING
                or worker.start_timer.isActive()):
            worker.process.close_start_gate()
            return
        started_at=time.monotonic()
        worker.start_timer.start(self._start_timeout_ms)
        def authorize():
            return (self._worker_callback_may_mutate(worker)
                    and self._try_commit_request_start(worker.startup_request,'prepared-start')
                    and self._worker_callback_may_mutate(worker)
                    and worker.lifecycle is _WorkerLifecycle.STARTING)
        if not worker.process.commit_prepared_start(started_at,authorize):
            worker.process.close_start_gate()
            return
        self.startup_progress.emit(worker.generation,'prepared_starting')

    @property
    def prepared_startup(self):
        return self._prepared_startup

    def initialization_deadline(self):
        now=time.monotonic()
        if self._local_worker_launch is not None:
            if not self._worker_launch_admitted():raise ValueError('local authorization expired')
            return now+self._local_worker_launch.config.session_ready
        remaining=1200 if self._real_worker_launch is None else min(1200,self._real_worker_launch.remaining_seconds())
        if remaining <= 0:raise ValueError('initialization window expired')
        return now+remaining

    def initialization_source_current(self):
        if self._local_worker_launch is not None:return self._worker_launch_admitted()
        if self._real_worker_launch is None:return True
        from app.smoke.tts_real_entry import RealTtsLaunch
        return type(self._real_worker_launch) is RealTtsLaunch and self._real_worker_launch.admitted()

    def startup_metrics(self, generation):
        worker=self._current_worker
        if (not self._prepared_startup or worker is None or worker.generation!=generation
                or worker.process.resources is None):return None
        return worker.process.resources.startup_metrics()

    def _resume_native_worker(self, worker: _WorkerGenerationRecord) -> None:
        # Evaluate current authority in the same owner frame immediately before
        # ResumeThread, under the existing Product admission lock. No queued bool.
        worker.process.resume(lambda: (
            self._worker_callback_may_mutate(worker)
            and self._worker_launch_admitted(worker.process)
            and self._try_commit_request_start(worker.startup_request, "native-resume")
        ))

    def _matches_worker_identity(self, worker: _WorkerGenerationRecord) -> bool:
        """Return whether *worker* is the exact current generation record."""

        return (
            worker is self._current_worker
            and worker.process is self._process
            and worker.generation == self._worker_generation
        )

    def _worker_callback_may_mutate(
        self,
        worker: _WorkerGenerationRecord,
    ) -> bool:
        """Return whether an exact worker callback still has mutation authority."""

        return (
            self._matches_worker_identity(worker)
            and not worker.authoritatively_finalized
        )

    def _owns_current_runtime(
        self,
        worker: _WorkerGenerationRecord | None,
    ) -> bool:
        return (
            worker is not None
            and self._matches_worker_identity(worker)
            and worker.lifecycle is _WorkerLifecycle.RUNNING
            and worker.process.state() == QProcess.ProcessState.Running
            and self._generation_transition is None
        )

    def _explicit_session_is_current(
        self,
        *,
        character_session_id: str | None,
        runtime_generation: str | None,
        worker_generation: int | None,
    ) -> bool:
        if character_session_id is None:
            return True
        worker = self._current_worker
        return bool(
            self._owns_current_runtime(worker)
            and worker is not None
            and worker.generation == worker_generation
            and worker.runtime_generation == runtime_generation
            and self._worker_lifecycle_matches(
                worker,
                character_session_id=character_session_id,
                worker_generation=worker_generation,
                runtime_generation=runtime_generation,
            )
            and worker.character_session_id == character_session_id
            and self.supports_character_sessions
        )

    def _validate_request_admission_after_callbacks(
        self,
        request: _QueuedGenerationRequest | _QueuedPrepareVoiceRequest,
        *,
        session_mismatch_message: str,
    ) -> bool:
        """Revalidate request ownership after synchronous lifecycle callbacks."""

        if (
            request.acceptance_order != 0
            or request.terminal_kind is not None
            or request.notification_state is not _NotificationState.PENDING
        ):
            return False
        if self._closing or not self._accepts_new_requests:
            self._emit_failure(
                request,
                "service_shutting_down",
                "音声生成serviceは終了処理中です。",
            )
            return False
        if not self._request_admission_open(request):
            self._emit_failure(
                request,
                "activation_admission_closed",
                "activation admissionが終了しています。",
            )
            return False
        if not self._explicit_session_is_current(
            character_session_id=request.character_session_id,
            runtime_generation=request.runtime_generation,
            worker_generation=request.required_worker_generation,
        ):
            self._emit_failure(
                request,
                "character_session_mismatch",
                session_mismatch_message,
                stage="character_session",
                reason="character_session_mismatch",
            )
            return False
        return True

    def _current_capability_negotiation_complete(
        self,
        worker: _WorkerGenerationRecord | None,
    ) -> bool:
        return bool(
            self._owns_current_runtime(worker)
            and worker is not None
            and worker.capability_negotiation_complete
        )

    def _pending_capability_negotiation(
        self,
        worker: _WorkerGenerationRecord | None,
    ) -> _QueuedPreloadRequest | None:
        if worker is None or not self._matches_worker_identity(worker):
            return None
        request = worker.capability_negotiation_request
        if request is None:
            return None
        if (
            request.terminal_kind is not None
            or not self._preload_work_admission_open(request)
            or self._accepted_requests.get(request.acceptance_order) is not request
            or request.dispatched_generation not in (None, worker.generation)
        ):
            worker.capability_negotiation_request = None
            return None
        return request

    def _character_session_preload_request(
        self,
        *,
        request_id: str,
        character_session_id: str,
    ) -> _QueuedPreloadRequest | None:
        return next(
            (
                item
                for item in self._accepted_requests.values()
                if isinstance(item, _QueuedPreloadRequest)
                and item.request_id == request_id
                and item.lifecycle_owner_id == character_session_id
            ),
            None,
        )

    def _owned_preload_worker_generation(
        self,
        request: _QueuedPreloadRequest,
    ) -> int | None:
        """Return the allocated generation even while it is retiring."""

        worker = self._current_worker
        if (
            worker is None
            or not self._matches_worker_identity(worker)
            or worker.lifecycle
            not in {
                _WorkerLifecycle.STARTING,
                _WorkerLifecycle.RUNNING,
                _WorkerLifecycle.RETIRING,
            }
            or (
                worker.capability_negotiation_request is not request
                and request.dispatched_generation != worker.generation
                and not (
                    worker.preload_cleanup_request_id == request.request_id
                    and worker.preload_cleanup_owner_id
                    == request.lifecycle_owner_id
                )
            )
        ):
            return None
        return worker.generation

    def _emit_preload_worker_materialized(
        self,
        worker: _WorkerGenerationRecord,
    ) -> None:
        """Publish explicit-session ownership before preload wire dispatch."""

        request = self._pending_capability_negotiation(worker)
        if (
            request is None
            or request.lifecycle_owner_id is None
            or not self._worker_callback_may_mutate(worker)
            or worker.lifecycle
            not in {_WorkerLifecycle.STARTING, _WorkerLifecycle.RUNNING}
        ):
            return
        self.preload_worker_materialized.emit(
            TtsPreloadWorkerMaterialized(
                request_id=request.request_id,
                worker_generation=worker.generation,
                character_session_id=request.lifecycle_owner_id,
            )
        )

    def _activate_reference(
        self,
        reference: VoiceReferenceSnapshot | None,
    ) -> None:
        if reference == self._intended_reference:
            return
        gate = self._product_speech_start_gate
        if gate is not None:
            with gate.lock:
                self._source_generation += 1
                gate.revoke_realization()
                self._intended_reference = reference
                self._reference_epoch += 1
        else:
            self._source_generation += 1
            self._intended_reference = reference
            self._reference_epoch += 1
        self._invalidate_prepared_voice_binding("voice configuration changed")

    def _valid_prepared_voice_binding(
        self,
        reference: VoiceReferenceSnapshot | None,
    ) -> PreparedVoiceBinding | None:
        if reference is None or reference != self._intended_reference:
            return None
        binding = self.prepared_voice_binding
        if binding is None or binding.reference != reference:
            return None
        return binding

    def _prepare_binding_invalidation_retirement(
        self,
        binding: PreparedVoiceBinding,
    ) -> _WorkerGenerationTransition | None:
        """Fence a current explicit binding before publishing its loss.

        Legacy bindings are metadata-only.  An exact explicit-session binding,
        however, is the Manager's Runtime-health authority: invalidating it
        makes that Session unusable and therefore requires a generation fence.
        A stale binding must never retire whichever generation is current now.
        """

        worker = self._current_worker
        owner = worker.lifecycle_owner if worker is not None else None
        if (
            owner is None
            or binding.worker_generation != owner.worker_generation
            or binding.runtime_generation != owner.runtime_generation
            or binding.character_session_id != owner.character_session_id
        ):
            return None
        if (
            worker is None
            or not self._matches_worker_identity(worker)
            or worker.generation != binding.worker_generation
            or worker.runtime_generation != binding.runtime_generation
            or worker.character_session_id != binding.character_session_id
        ):
            return None

        transition = self._generation_transition
        if transition is not None:
            if transition.worker is not worker:
                return None
            # A stronger failure/mismatch path already owns the exact
            # transition. Do not replace its reason, Runtime-loss ownership,
            # or frozen cohorts.
            return transition
        if not self._owns_current_runtime(worker):
            return None

        transition = self._prepare_runtime_retirement_transition(
            "worker_failure",
            worker_generation=binding.worker_generation,
            character_session_id=binding.character_session_id,
        )
        if transition is None:
            raise RuntimeError(
                "current explicit binding invalidation did not establish "
                "a generation transition"
            )
        return transition

    def _invalidate_prepared_voice_binding(self, reason: str) -> None:
        gate = self._product_speech_start_gate
        if gate is not None:
            with gate.lock:
                binding = self._prepared_voice_binding
                if binding is None:
                    return
                self._source_generation += 1
                self._source_binding_generation = None
                self._prepared_voice_binding = None
                worker = self._current_worker
                if (
                    binding.character_session_id is not None
                    and worker is not None
                    and self._matches_worker_identity(worker)
                    and binding.worker_generation == worker.generation
                    and binding.runtime_generation == worker.runtime_generation
                    and binding.character_session_id == worker.character_session_id
                ):
                    self._source_retired_worker = worker
                gate.revoke_realization()
        else:
            binding = self._prepared_voice_binding
            if binding is None:
                return
            self._source_generation += 1
            self._source_binding_generation = None
            self._prepared_voice_binding = None
            worker = self._current_worker
            if (
                binding.character_session_id is not None
                and worker is not None
                and self._matches_worker_identity(worker)
                and binding.worker_generation == worker.generation
                and binding.runtime_generation == worker.runtime_generation
                and binding.character_session_id == worker.character_session_id
            ):
                self._source_retired_worker = worker
        transition = self._prepare_binding_invalidation_retirement(binding)
        retirement = self._runtime_retirement
        if (
            retirement is not None
            and (
                retirement.worker_generation != binding.worker_generation
                or retirement.character_session_id != binding.character_session_id
            )
        ):
            retirement = None
        if transition is not None:
            transition.initiator_depth += 1
        logger.info(
            "Prepared voice binding invalidated (%s, worker_generation=%s)",
            reason,
            binding.worker_generation,
        )
        try:
            self.prepared_voice_binding_invalidated.emit(
                TtsPreparedVoiceBindingInvalidated(
                    worker_generation=binding.worker_generation,
                    runtime_generation=binding.runtime_generation,
                    character_session_id=binding.character_session_id,
                    reason=reason,
                )
            )
        finally:
            if retirement is not None:
                self.retire_runtime(
                    retirement.reason,
                    worker_generation=retirement.worker_generation,
                    character_session_id=retirement.character_session_id,
                )
            if transition is not None:
                transition.initiator_depth -= 1
                self._try_complete_generation_transition(transition)

    def _clear_worker_capability_negotiation(
        self,
        worker: _WorkerGenerationRecord,
        reason: str,
    ) -> None:
        """Detach generation-scoped B2 state without retiring the worker."""

        self._invalidate_prepared_voice_binding(reason)
        worker.protocol_version = None
        worker.capabilities = frozenset()
        worker.runtime_generation = None
        worker.character_session_mode = None
        worker.character_state = None
        worker.character_session_id = None
        worker.character_voice_kind = None
        worker.capability_negotiation_complete = False
        worker.preload_lifecycle_owner_id = None

    def _begin_runtime_mismatch_transition(
        self,
        worker: _WorkerGenerationRecord,
        reason: str,
    ) -> _WorkerGenerationTransition | None:
        """Freeze an unusable generation before publishing its invalidation."""

        if not self._owns_current_runtime(worker):
            return None
        transition = self._enter_generation_transition(
            worker,
            freeze_failure_membership=True,
            acquire_initiator=True,
        )
        if transition is not None:
            self._invalidate_prepared_voice_binding(reason)
        return transition

    def _finish_runtime_mismatch_transition_after_notification(
        self,
        transition: _WorkerGenerationTransition,
        invalidation_reason: str,
    ) -> None:
        """Retire a frozen mismatch generation after its success can settle."""

        callback = partial(
            self._finish_runtime_mismatch_transition,
            transition,
            invalidation_reason,
        )
        if self._defer_during_acceptance(callback):
            return
        callback()

    def _finish_runtime_mismatch_transition(
        self,
        transition: _WorkerGenerationTransition,
        invalidation_reason: str,
    ) -> None:
        try:
            if self._generation_transition is transition:
                self._fail_and_force_stop(
                    "runtime_unavailable",
                    "TTS workerが応答したRuntime generationが一致しません。",
                    prepared_voice_invalidation_reason=invalidation_reason,
                    publish_runtime_loss_after_failure_claims=True,
                )
        finally:
            transition.initiator_depth -= 1
            self._try_complete_generation_transition(transition)

    def _apply_runtime_unavailable_health_signal(
        self,
        request: _QueuedRequest,
        worker: _WorkerGenerationRecord,
        *,
        message: str = "TTS Runtimeが利用できません。",
        stage: str | None = None,
        failure_reason: str | None = None,
        retirement_required: bool | None = None,
    ) -> bool:
        """Apply a correlated worker health signal without adopting its result."""

        if (
            request.dispatched_generation != worker.generation
            or not self._owns_current_runtime(worker)
        ):
            return False
        if isinstance(
            request,
            (_QueuedGenerationRequest, _QueuedPrepareVoiceRequest),
        ) and request.runtime_generation != worker.runtime_generation:
            logger.info(
                "Ignored stale runtime-unavailable response "
                "(worker_generation=%s, request_id=%s)",
                worker.generation,
                request.request_id,
            )
            return False
        if worker.runtime_generation is None:
            return False
        self._fail_and_force_stop(
            "runtime_unavailable",
            message,
            prepared_voice_invalidation_reason=(
                "worker reported runtime unavailable"
            ),
            response_request=request,
            response_stage=stage,
            response_reason=failure_reason,
            response_retirement_required=retirement_required,
            publish_runtime_loss_after_failure_claims=True,
        )
        return True

    def _observe_runtime_generation(
        self,
        worker: _WorkerGenerationRecord,
        runtime_generation: str,
    ) -> bool:
        previous = worker.runtime_generation
        if previous is not None and previous != runtime_generation:
            logger.info(
                "TTS runtime generation changed (worker_generation=%s)",
                worker.generation,
            )
            self._invalidate_prepared_voice_binding("runtime generation changed")
        owner = worker.lifecycle_owner
        if previous is not None and previous != runtime_generation and owner is not None:
            # A validated Runtime identity is immutable for an exact Session
            # lifecycle. The mismatch path may retire it, but cannot retarget it.
            transition = self._prepare_runtime_retirement_transition(
                "worker_failure",
                worker_generation=owner.worker_generation,
                character_session_id=owner.character_session_id,
                freeze_failure_membership=True,
            )
            if transition is not None:
                self.retire_runtime(
                    "worker_failure",
                    worker_generation=owner.worker_generation,
                    character_session_id=owner.character_session_id,
                )
            return False
        if owner is not None:
            if (
                owner.runtime_generation is not None
                and owner.runtime_generation != runtime_generation
            ):
                logger.info(
                    "Ignored replacement Runtime identity for owned lifecycle "
                    "(worker_generation=%s)",
                    worker.generation,
                )
                self._invalidate_prepared_voice_binding("runtime generation changed")
                transition = self._prepare_runtime_retirement_transition(
                    "worker_failure",
                    worker_generation=owner.worker_generation,
                    character_session_id=owner.character_session_id,
                    freeze_failure_membership=True,
                )
                if transition is not None:
                    self.retire_runtime(
                        "worker_failure",
                        worker_generation=owner.worker_generation,
                        character_session_id=owner.character_session_id,
                    )
                return False
            if not self._associate_worker_lifecycle(
                worker,
                submission_request_id=owner.submission_request_id,
                character_session_id=owner.character_session_id,
                runtime_generation=runtime_generation,
            ):
                return False
        if worker.runtime_generation != runtime_generation:
            gate = self._product_speech_start_gate
            with gate.lock if gate is not None else nullcontext():
                self._source_generation += 1
                if gate is not None:
                    gate.revoke_realization()
                worker.runtime_generation = runtime_generation
        return True

    def _install_prepared_voice_binding(
        self,
        *,
        worker: _WorkerGenerationRecord,
        reference: VoiceReferenceSnapshot,
        reference_epoch: int,
        source_generation: int | None = None,
        prepared_voice_id: str,
        runtime_generation: str,
        reference_revision: str,
        source: str,
        character_session_id: str | None = None,
    ) -> PreparedVoiceBinding | None:
        # Direct legacy callers validate at entry; queued preparations carry
        # the token captured before their callback-capable worker round trip.
        if source_generation is None:
            source_generation = self._source_generation
        if (
            self._closing
            or source_generation != self._source_generation
            or not self._owns_current_runtime(worker)
            or not worker.capability_negotiation_complete
            or PREPARED_VOICE_CAPABILITY not in worker.capabilities
            or worker.runtime_generation != runtime_generation
            or worker.character_session_id != character_session_id
            or reference_epoch != self._reference_epoch
            or reference != self._intended_reference
            or self._source_crashed_worker is worker
            or self._source_retired_worker is worker
        ):
            logger.info(
                "Ignored stale Prepared voice result (%s, worker_generation=%s)",
                source,
                worker.generation,
            )
            return None
        binding = PreparedVoiceBinding(
            worker_generation=worker.generation,
            runtime_generation=runtime_generation,
            prepared_voice_id=prepared_voice_id,
            reference_revision=reference_revision,
            reference=reference,
            character_session_id=character_session_id,
        )
        gate = self._product_speech_start_gate
        with gate.lock if gate is not None else nullcontext():
            if (
                self._closing
                or not self._accepts_new_requests
                or source_generation != self._source_generation
                or worker is not self._current_worker
                or worker.process is not self._process
                or worker.generation != self._worker_generation
                or worker.lifecycle is not _WorkerLifecycle.RUNNING
                or self._generation_transition is not None
                or self._source_crashed_worker is worker
                or self._source_retired_worker is worker
                or not worker.capability_negotiation_complete
                or PREPARED_VOICE_CAPABILITY not in worker.capabilities
                or worker.runtime_generation != runtime_generation
                or worker.character_session_id != character_session_id
                or reference_epoch != self._reference_epoch
                or reference != self._intended_reference
            ):
                return None
            previous = self._prepared_voice_binding
            if previous == binding and self._source_binding_generation == source_generation:
                # A generation may return a fresh wrapper for the same prepared
                # realization. Keep the source token and READY publication only
                # while the protected gate still owns that exact source.
                source_fact = gate.realization if gate is not None else None
                if gate is None or (
                    source_fact is not None
                    and source_fact.binding == previous
                    and source_fact.reference_epoch == reference_epoch
                    and source_fact.source_generation == source_generation
                ):
                    self._prepared_voice_binding = binding
                    return binding
            if gate is not None and gate.publish_realization(
                binding, reference_epoch, self._source_generation + 1
            ) is None:
                return None
            self._source_generation += 1
            self._prepared_voice_binding = binding
            self._source_binding_generation = self._source_generation
        logger.info(
            "Prepared voice binding %s (%s, worker_generation=%s, handle=%s...)",
            "replaced" if previous is not None else "installed",
            source,
            worker.generation,
            prepared_voice_id[:8],
        )
        return binding

    def _on_process_started(self, worker: _WorkerGenerationRecord) -> None:
        if (
            not self._worker_callback_may_mutate(worker)
            or worker.lifecycle is not _WorkerLifecycle.STARTING
        ):
            return
        if self._prepared_startup and not worker.process.resources.accept_started_delivery():
            self._on_start_timeout(worker)
            return
        if worker.start_timer is not None:
            worker.start_timer.stop()
        worker.lifecycle = _WorkerLifecycle.RUNNING
        self.process_started.emit()
        worker.startup_request = None
        # The notification above may synchronously revoke the exact attempt.
        self._cancel_revoked_requests()
        if self._closing:
            if self._active is None:
                self._send_shutdown_request()
            return
        if not self._accepts_new_requests:
            return
        self._dispatch_next()

    def _send_active_request(self) -> None:
        request = self._active
        worker = self._current_worker
        if request is None or worker is None:
            return
        if not self._admit_worker_dispatch():
            return
        if isinstance(request, (_QueuedPrepareVoiceRequest, _QueuedGenerationRequest)):
            # The request carries the source observed before payload assembly
            # and every callback-capable wire-send preparation.
            request.source_generation = self._source_generation

        if not self._request_admission_open(request):
            self._active = None
            self._terminalize_frozen_cancellations(
                (request,),
                reason="activation_admission_closed",
            )
            self._dispatch_next()
            return

        if isinstance(request, _QueuedPreloadRequest):
            if not self._preload_work_admission_open(request):
                self._active = None
                self._emit_preload_cancelled(
                    request,
                    TtsPreloadCancellation(
                        request_id=request.request_id,
                        reason="activation_admission_closed",
                        worker_generation=self._owned_preload_worker_generation(
                            request
                        ),
                    ),
                )
                self._dispatch_next()
                return
            if not self._assign_preload_physical_ownership(worker, request):
                raise RuntimeError("preload dispatch violated lifecycle ownership")
            worker.capability_negotiation_request = request
            worker.readiness_state = TtsPreloadState.LOADING
            worker.readiness_request_id = request.request_id
            payload = {
                "id": request.request_id,
                "type": "preload",
                "output_dir": str(self._output_dir),
            }
            if request.reference_audio is not None:
                payload["reference_audio"] = str(request.reference_audio)
            if request.character_session_mode is not None:
                payload["character_session_mode"] = request.character_session_mode
            timeout_ms = self._preload_timeout_ms
        elif isinstance(request, _QueuedCharacterClaimRequest):
            if (
                not self._owns_current_runtime(worker)
                or worker.generation != request.required_worker_generation
                or worker.runtime_generation != request.runtime_generation
                or not self._worker_lifecycle_matches(
                    worker,
                    character_session_id=request.character_session_id,
                    worker_generation=request.required_worker_generation,
                    runtime_generation=request.runtime_generation,
                )
                or worker.character_session_mode
                != EXPLICIT_CHARACTER_SESSION_MODE
                or not self.supports_character_sessions
            ):
                self._complete_active_failure(
                    "runtime_unavailable",
                    "character claimに利用できるRuntimeがありません。",
                    stage="claim",
                    reason="runtime_correlation_mismatch",
                    retirement_required=False,
                )
                return
            payload = {
                "id": request.request_id,
                "type": "claim_character",
                "runtime_generation": request.runtime_generation,
                "character_session_id": request.character_session_id,
                "character_voice": request.character_voice.protocol_payload(),
            }
            timeout_ms = self._generation_timeout_ms
        elif isinstance(request, _QueuedPrepareVoiceRequest):
            if (
                not self._owns_current_runtime(worker)
                or PREPARED_VOICE_CAPABILITY not in worker.capabilities
                or worker.runtime_generation is None
            ):
                self._complete_active_failure(
                    "runtime_unavailable",
                    "Prepared voiceを作成できるTTS runtimeがありません。",
                )
                return
            if request.runtime_generation is None:
                request.runtime_generation = worker.runtime_generation
            elif (
                request.required_worker_generation != worker.generation
                or request.runtime_generation != worker.runtime_generation
                or request.character_session_id != worker.character_session_id
                or not self._worker_lifecycle_matches(
                    worker,
                    character_session_id=request.character_session_id or "",
                    worker_generation=request.required_worker_generation or -1,
                    runtime_generation=request.runtime_generation,
                )
            ):
                self._complete_active_failure(
                    "character_session_mismatch",
                    "Prepared voiceのcharacter sessionが現在のRuntimeと一致しません。",
                    stage="character_session",
                    reason="character_session_mismatch",
                )
                return
            payload = {
                "id": request.request_id,
                "type": "prepare_voice",
                "runtime_generation": request.runtime_generation,
                "reference": request.reference.protocol_payload(),
            }
            if request.character_session_id is not None:
                payload["character_session_id"] = request.character_session_id
            timeout_ms = self._generation_timeout_ms
        else:
            if request.character_session_id is None:
                request.runtime_generation = (
                    worker.runtime_generation
                    if worker.capability_negotiation_complete
                    else None
                )
            elif (
                request.required_worker_generation != worker.generation
                or request.runtime_generation != worker.runtime_generation
                or request.character_session_id != worker.character_session_id
                or not self._worker_lifecycle_matches(
                    worker,
                    character_session_id=request.character_session_id,
                    worker_generation=request.required_worker_generation or -1,
                    runtime_generation=request.runtime_generation,
                )
            ):
                self._complete_active_failure(
                    "character_session_mismatch",
                    "generationのcharacter sessionが現在のRuntimeと一致しません。",
                    stage="character_session",
                    reason="character_session_mismatch",
                )
                return
            payload = {
                "id": request.request_id,
                "type": "generate",
                "text": request.text,
                "output_path": str(request.output_path),
                "settings": request.settings,
            }
            if request.character_session_id is not None:
                payload.update(
                    {
                        "runtime_generation": request.runtime_generation,
                        "character_session_id": request.character_session_id,
                    }
                )
            if request.no_ref:
                payload["no_ref"] = True
            else:
                reference = request.reference_snapshot
                if reference is None:
                    self._complete_active_failure(
                        "missing_reference",
                        "参照音声を指定してください。",
                    )
                    return
                binding = self._valid_prepared_voice_binding(reference)
                from app.services.personal_local_trial import is_trial
                if is_trial(self._local_worker_launch) and binding is None:
                    self._complete_active_failure('stale_handle', '初回試験のprepared handleが失効しました。')
                    return
                if binding is not None:
                    payload.update(
                        {
                            "prepared_voice_id": binding.prepared_voice_id,
                            "runtime_generation": binding.runtime_generation,
                            "reference": reference.protocol_payload(),
                            "reference_revision": binding.reference_revision,
                        }
                    )
                elif self.supports_prepared_voice_handles:
                    payload["reference"] = reference.protocol_payload()
                else:
                    payload["reference_audio"] = str(reference.reference_audio)
                if is_trial(self._local_worker_launch):
                    payload.pop('reference', None)
                    payload.pop('reference_revision', None)
            timeout_ms = self._generation_timeout_ms
        if self._local_worker_launch is not None and payload['type'] in {'prepare_voice', 'generate'}:
            from app.services.irodori_worker_settings import normalize_payload
            try:
                payload = normalize_payload(payload)
            except (TypeError, ValueError, OverflowError):
                self._complete_active_failure('invalid_settings', '音声生成settingsが不正です。', stage='settings_validation')
                return
        try:
            encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        except (TypeError, ValueError):
            logger.exception("TTS request is not JSON serializable")
            self._complete_active_failure(
                "invalid_settings",
                "音声生成settingsをJSONへ変換できませんでした。",
            )
            return

        if isinstance(request, _QueuedGenerationRequest):
            obligation = self._required_output_obligation(request)
            try:
                self.owned_wavs.mark_writing_reservation(
                    obligation.reservation_key
                )
            except (OSError, RuntimeError):
                logger.exception("Failed to persist WAV writing state")
                self._complete_active_failure(
                    "storage_failure",
                    "音声出力の所有情報を保存できませんでした。",
                )
                return
            obligation.worker_generation = worker.generation
            obligation.writer_active = True

        # Final exact start commit: keep the following write callback-free.
        if not self._try_commit_request_start(request, "wire-send"):
            if not self._admit_worker_dispatch():
                return
            self._active = None
            self._terminalize_frozen_cancellations(
                (request,),
                reason="activation_admission_closed",
            )
            self._dispatch_next()
            return

        if self._prepared_startup:
            deadline=time.monotonic()+timeout_ms/1000
            context_deadline=None if request.activation_context is None else request.activation_context.initialization_deadline
            if context_deadline is not None:deadline=min(deadline,context_deadline)
            worker.request_deadline=(request.request_id,deadline)
        if worker.process.write(encoded) < 0:
            self._protocol_failure("TTS workerへrequestを書き込めませんでした。")
            return
        if worker.request_timer is not None:
            if self._prepared_startup:
                timeout_ms=max(1,int((worker.request_deadline[1]-time.monotonic())*1000))
            worker.request_timer.start(timeout_ms)
        if self._prepared_startup and isinstance(request,_QueuedPreloadRequest):
            self.startup_progress.emit(worker.generation,'base_preload_started')

    def _read_stdout(self, worker: _WorkerGenerationRecord) -> None:
        if not self._worker_callback_may_mutate(worker):
            logger.info(
                "Ignored response bytes from stale TTS worker generation %s",
                worker.generation,
            )
            return
        process = worker.process
        generation = worker.generation
        raw = bytes(process.readAllStandardOutput())
        transition = self._generation_transition
        if (
            transition is not None
            and transition.process is process
            and transition.generation == generation
            and transition.failure_code is not None
        ):
            # Once this generation owns a failure cohort, all further stdout
            # belongs to its draining process. It must not be reclassified as
            # healthy protocol corruption or affect callback-queued requests.
            return
        worker.stdout_buffer += raw
        self._protocol_processing_depth += 1
        try:
            if len(worker.stdout_buffer) > MAX_STDOUT_BUFFER_BYTES:
                self._protocol_failure("TTS workerのresponseが大きすぎます。")
                return

            while b"\n" in worker.stdout_buffer:
                raw_line, worker.stdout_buffer = worker.stdout_buffer.split(b"\n", 1)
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
                if not self._handle_response(response, worker):
                    return
        finally:
            self._protocol_processing_depth -= 1
            self._maybe_finish_shutdown()
            if (
                self._protocol_processing_depth == 0
                and self._queue
                and self._can_dispatch()
            ):
                self._dispatch_next()

    def _handle_response(
        self,
        response: dict[str, Any],
        worker: _WorkerGenerationRecord,
    ) -> bool:
        if not self._worker_callback_may_mutate(worker):
            logger.info(
                "Ignored parsed response from stale TTS worker generation %s",
                worker.generation,
            )
            return False
        response_id = response.get("id")
        if self._shutdown_request_id is not None and self._active is None:
            if response_id != self._shutdown_request_id or response.get("ok") is not True:
                self._protocol_failure("TTS workerのshutdown responseが正しくありません。")
                return False
            self._shutdown_acknowledged = True
            if worker.shutdown_timer is not None:
                worker.shutdown_timer.start(self._shutdown_timeout_ms)
            return True

        request = self._active
        if request is None:
            self._protocol_failure("TTS workerから予期しないresponseを受信しました。")
            return False
        if response_id != request.request_id:
            self._protocol_failure("TTS workerのresponse IDが一致しません。")
            return False
        if self._prepared_request_expired(request):
            self._on_generation_timeout(worker)
            return False

        if isinstance(request, _QueuedPrepareVoiceRequest) and request.retired:
            error = response.get("error")
            if (
                response.get("ok") is False
                and isinstance(error, dict)
                and error.get("code") == "runtime_unavailable"
            ):
                message = error.get("message")
                self._apply_runtime_unavailable_health_signal(
                    request,
                    worker,
                    message=(
                        message
                        if isinstance(message, str)
                        else "TTS Runtimeが利用できません。"
                    ),
                )
            if worker.request_timer is not None:
                worker.request_timer.stop()
            self._active = None
            logger.info(
                "Ignored retired prepare response (worker_generation=%s, request_id=%s)",
                worker.generation,
                request.request_id,
            )
            self._dispatch_next()
            return True

        ok = response.get("ok")
        if not isinstance(ok, bool):
            self._protocol_failure("TTS workerのresponseにokがありません。")
            return False
        from app.services.personal_local_trial import is_trial
        if ok and is_trial(self._local_worker_launch) and not self._local_worker_launch.accept_response(request, response):
            self._protocol_failure('初回試験のresponse相関が一致しません。')
            return False
        if not ok:
            from app.services.personal_local_trial import is_trial
            if is_trial(self._local_worker_launch):self._local_worker_launch.revoke()
            error = response.get("error")
            if not isinstance(error, dict):
                self._protocol_failure("TTS workerのerror responseが正しくありません。")
                return False
            code = error.get("code")
            message = error.get("message")
            if not isinstance(code, str) or not isinstance(message, str):
                self._protocol_failure("TTS workerのerror responseが正しくありません。")
                return False
            try:
                stage = _optional_error_string(error, "stage")
                reason = _optional_error_string(error, "reason")
            except ValueError:
                self._protocol_failure("TTS workerのstructured errorが正しくありません。")
                return False
            if code == "runtime_unavailable" and (
                self._apply_runtime_unavailable_health_signal(
                    request,
                    worker,
                    message=message,
                    stage=stage,
                    failure_reason=reason,
                    retirement_required=isinstance(
                        request, _QueuedCharacterClaimRequest
                    ),
                )
            ):
                return True
            if code == "stale_handle":
                self._fail_and_force_stop(
                    code,
                    message,
                    prepared_voice_invalidation_reason=(
                        "worker rejected prepared voice handle"
                    ),
                    response_request=request,
                    response_stage=stage,
                    response_reason=reason,
                    response_retirement_required=isinstance(
                        request, _QueuedCharacterClaimRequest
                    ),
                    publish_runtime_loss_after_failure_claims=True,
                )
                return True
            self._complete_active_failure(
                code,
                message,
                stage=stage,
                reason=reason,
                retirement_required=isinstance(
                    request, _QueuedCharacterClaimRequest
                ),
            )
            return True

        if isinstance(request, _QueuedPreloadRequest):
            ready = response.get("ready")
            already_loaded = response.get("already_loaded")
            if ready is not True or not isinstance(already_loaded, bool):
                self._protocol_failure("TTS workerのpreload responseが正しくありません。")
                return False

            try:
                protocol_version_value = response.get("protocol_version")
                if protocol_version_value is not None and (
                    not isinstance(protocol_version_value, int)
                    or isinstance(protocol_version_value, bool)
                ):
                    raise ValueError("protocol_version must be an integer")
                capabilities_value = response.get("capabilities")
                if capabilities_value is None:
                    capabilities = frozenset()
                elif not isinstance(capabilities_value, list) or not all(
                    isinstance(item, str) and item for item in capabilities_value
                ):
                    raise ValueError("capabilities must be a string list")
                else:
                    capabilities = frozenset(capabilities_value)
                runtime_generation = _optional_response_string(
                    response,
                    "runtime_generation",
                    allow_none=False,
                )
                character_session_mode = _optional_response_string(
                    response,
                    "character_session_mode",
                    allow_none=False,
                )
                character_state = _optional_response_string(
                    response,
                    "character_state",
                    allow_none=False,
                )
            except ValueError:
                self._protocol_failure("TTS workerのpreload metadataが正しくありません。")
                return False

            if request.character_session_mode == EXPLICIT_CHARACTER_SESSION_MODE:
                explicit_failure: tuple[str, str, str] | None = None
                missing_capabilities = (
                    REQUIRED_CHARACTER_SESSION_CAPABILITIES - capabilities
                )
                if (
                    protocol_version_value is None
                    or protocol_version_value
                    < EXPLICIT_CHARACTER_SESSION_PROTOCOL_VERSION
                    or missing_capabilities
                    or runtime_generation is None
                ):
                    missing_reason = (
                        f"missing_{next(iter(missing_capabilities))}_capability"
                        if len(missing_capabilities) == 1
                        else "missing_required_capabilities"
                    )
                    explicit_failure = (
                        "character_sessions_unsupported",
                        "TTS workerはexplicit character sessionに対応していません。",
                        missing_reason,
                    )
                elif character_session_mode != EXPLICIT_CHARACTER_SESSION_MODE:
                    explicit_failure = (
                        "character_sessions_unsupported",
                        "TTS workerがexplicit character session modeを確認できませんでした。",
                        "explicit_mode_not_confirmed",
                    )
                elif character_state != "unclaimed":
                    explicit_failure = (
                        "runtime_unavailable",
                        "TTS Runtimeは新しいcharacter claimに利用できません。",
                        "runtime_not_unclaimed",
                    )
                if explicit_failure is not None:
                    if runtime_generation is not None:
                        self._observe_runtime_generation(worker, runtime_generation)
                    worker.character_session_mode = character_session_mode
                    worker.character_state = character_state
                    self._complete_active_failure(
                        explicit_failure[0],
                        explicit_failure[1],
                        stage="preload",
                        reason=explicit_failure[2],
                        retirement_required=True,
                    )
                    return True

            if runtime_generation is not None and not self._observe_runtime_generation(
                worker,
                runtime_generation,
            ):
                self._complete_active_failure(
                    "runtime_unavailable",
                    "TTS workerが応答したRuntime generationが一致しません。",
                    stage="preload",
                    reason="runtime_generation_mismatch",
                    retirement_required=True,
                )
                return True
            if not self._claim_terminal(request, "succeeded"):
                return True
            if worker.request_timer is not None:
                worker.request_timer.stop()
            self._active = None
            adopt_negotiation = (
                not self._closing and self._owns_current_runtime(worker)
            )
            if adopt_negotiation:
                if runtime_generation is None:
                    self._invalidate_prepared_voice_binding(
                        "legacy preload has no runtime generation"
                    )
                gate = self._product_speech_start_gate
                with gate.lock if gate is not None else nullcontext():
                    self._source_generation += 1
                    if gate is not None:
                        gate.revoke_realization()
                    worker.readiness_state = TtsPreloadState.READY
                    worker.readiness_request_id = request.request_id
                    worker.protocol_version = protocol_version_value
                    worker.capabilities = capabilities
                    if runtime_generation is None:
                        worker.runtime_generation = None
                    worker.character_session_mode = (
                        character_session_mode
                        or request.character_session_mode
                        or "legacy"
                    )
                    worker.character_state = character_state or "unclaimed"
                    worker.character_session_id = None
                    worker.character_voice_kind = None
                    worker.capability_negotiation_complete = True
                if PREPARED_VOICE_CAPABILITY in capabilities:
                    logger.info(
                        "TTS Prepared voice capability detected (protocol=%s, worker_generation=%s)",
                        protocol_version_value,
                        worker.generation,
                    )
            else:
                worker.readiness_state = TtsPreloadState.NOT_STARTED
                worker.readiness_request_id = None
            self._last_preload_failure = None
            request.notification_state = _NotificationState.EMITTING
            try:
                if adopt_negotiation:
                    self._set_preload_state(TtsPreloadState.READY)
                self.preload_succeeded.emit(
                    TtsPreloadResult(
                        request_id=request.request_id,
                        already_loaded=already_loaded,
                        protocol_version=protocol_version_value,
                        capabilities=capabilities,
                        runtime_generation=runtime_generation,
                        worker_generation=(
                            worker.generation
                            if any(
                                name in response
                                for name in (
                                    "protocol_version",
                                    "capabilities",
                                    "runtime_generation",
                                )
                            )
                            else None
                        ),
                        character_session_mode=character_session_mode,
                        character_state=character_state,
                    )
                )
            finally:
                request.notification_state = _NotificationState.EMITTED
                self._settle_request(request)
            self._dispatch_next()
            return True

        if isinstance(request, _QueuedCharacterClaimRequest):
            try:
                runtime_generation = _optional_response_string(
                    response,
                    "runtime_generation",
                    allow_none=False,
                )
                character_session_id = _optional_response_string(
                    response,
                    "character_session_id",
                    allow_none=False,
                )
                character_state = _optional_response_string(
                    response,
                    "character_state",
                    allow_none=False,
                )
                voice_kind = _optional_response_string(
                    response,
                    "voice_kind",
                    allow_none=False,
                )
                already_claimed = _optional_response_bool(
                    response, "already_claimed"
                )
            except (TypeError, ValueError):
                self._protocol_failure("TTS workerのclaim responseが正しくありません。")
                return False
            if (
                runtime_generation != request.runtime_generation
                or character_session_id != request.character_session_id
                or character_state != "character_locked"
                or voice_kind != request.character_voice.kind
                or already_claimed is None
                or request.dispatched_generation != worker.generation
                or request.required_worker_generation != worker.generation
            ):
                self._protocol_failure("TTS workerのclaim correlationが一致しません。")
                return False
            if not self._claim_terminal(request, "succeeded"):
                return True
            if worker.request_timer is not None:
                worker.request_timer.stop()
            self._active = None
            gate = self._product_speech_start_gate
            with gate.lock if gate is not None else nullcontext():
                self._source_generation += 1
                if gate is not None:
                    gate.revoke_realization()
                worker.character_state = character_state
                worker.character_session_id = character_session_id
                worker.character_voice_kind = voice_kind
            self._emit_claimed_character_claim_succeeded(
                request,
                TtsCharacterClaimResult(
                    request_id=request.request_id,
                    worker_generation=worker.generation,
                    runtime_generation=runtime_generation or "",
                    character_session_id=character_session_id or "",
                    character_state=character_state or "",
                    voice_kind=voice_kind or "",
                    already_claimed=already_claimed,
                ),
            )
            self._dispatch_next()
            return True

        if isinstance(request, _QueuedPrepareVoiceRequest):
            try:
                prepared_voice_id = _optional_response_string(
                    response,
                    "prepared_voice_id",
                    allow_none=False,
                )
                runtime_generation = _optional_response_string(
                    response,
                    "runtime_generation",
                    allow_none=False,
                )
                reference_revision = _optional_response_string(
                    response,
                    "reference_revision",
                    allow_none=False,
                )
                cache_hit = _optional_response_bool(response, "cache_hit")
                if (
                    prepared_voice_id is None
                    or runtime_generation is None
                    or reference_revision is None
                    or cache_hit is None
                ):
                    raise ValueError("prepare response metadata is incomplete")
            except (TypeError, ValueError):
                self._protocol_failure("TTS workerのprepare responseが正しくありません。")
                return False

            runtime_generation_mismatch = bool(
                self._owns_current_runtime(worker)
                and request.dispatched_generation == worker.generation
                and request.runtime_generation is not None
                and worker.runtime_generation == request.runtime_generation
                and runtime_generation != request.runtime_generation
            )
            if not self._claim_terminal(request, "succeeded"):
                return True
            if worker.request_timer is not None:
                worker.request_timer.stop()
            mismatch_transition = None
            if runtime_generation_mismatch:
                mismatch_transition = self._begin_runtime_mismatch_transition(
                    worker,
                    "prepare response reported a replaced runtime",
                )
                if mismatch_transition is None:
                    raise RuntimeError(
                        "current prepare mismatch did not establish a generation transition"
                    )
            self._active = None
            binding = None
            if (
                not runtime_generation_mismatch
                and runtime_generation == request.runtime_generation
                and worker.runtime_generation == request.runtime_generation
            ):
                binding = self._install_prepared_voice_binding(
                    worker=worker,
                    reference=request.reference,
                    reference_epoch=request.reference_epoch,
                    source_generation=request.source_generation,
                    prepared_voice_id=prepared_voice_id,
                    runtime_generation=runtime_generation,
                    reference_revision=reference_revision,
                    character_session_id=request.character_session_id,
                    source="prepare cache hit" if cache_hit else "prepare",
                )
            try:
                self._emit_claimed_prepare_succeeded(
                    request,
                    TtsPrepareResult(
                        request_id=request.request_id,
                        prepared_voice_id=prepared_voice_id,
                        runtime_generation=runtime_generation,
                        reference_revision=reference_revision,
                        cache_hit=cache_hit,
                        binding=binding,
                        worker_generation=worker.generation,
                        character_session_id=request.character_session_id,
                    ),
                )
            finally:
                if mismatch_transition is not None:
                    self._finish_runtime_mismatch_transition_after_notification(
                        mismatch_transition,
                        "prepare response reported a replaced runtime",
                    )
            self._dispatch_next()
            return True

        try:
            prepared_voice_id = _optional_response_string(
                response,
                "prepared_voice_id",
            )
            runtime_generation = _optional_response_string(
                response,
                "runtime_generation",
            )
            reference_revision = _optional_response_string(
                response,
                "reference_revision",
            )
            cached = _optional_response_bool(response, "cached")
            cache_hit = _optional_response_bool(response, "cache_hit")
        except (TypeError, ValueError):
            self._protocol_failure("TTS workerのgeneration metadataが正しくありません。")
            return False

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

        obligation = self._required_output_obligation(request)
        obligation.writer_active = False
        obligation.observed_facts.add(OwnedWavFact.WRITER_FINISHED)
        try:
            inspection = {}
            from app.services.personal_local_trial import is_trial
            inspect = None
            if is_trial(self._local_worker_launch) and self._local_worker_launch.config.layout == 'hf-v1':
                from app.services.trial_wav import inspect_wave
                inspect = lambda read_at, size: inspection.update(inspect_wave(read_at, size))
            ready_ack = self.owned_wavs.acknowledge_ready(
                obligation.reservation_key,
                output_path,
                **({} if inspect is None else dict(inspect=inspect)),
            )
        except (RuntimeError, ValueError):
            self._protocol_failure("TTS workerの出力音声の所有権を確認できませんでした。")
            return False
        self._apply_output_ack(obligation, ready_ack)
        if not ready_ack.persisted(OwnedWavFact.WRITER_FINISHED):
            self._complete_active_failure(
                "storage_failure",
                "音声出力の所有情報を保存できませんでした。",
            )
            return True

        if inspect is not None:
            if not self._local_worker_launch.accept_wav_inspection(request, inspection):
                self._protocol_failure('初回WAV検証の認可が失効しました。')
                return False

        runtime_correlation_is_current = (
            not self._closing
            and self._owns_current_runtime(worker)
            and request.dispatched_generation == worker.generation
            and request.runtime_generation is not None
            and worker.runtime_generation == request.runtime_generation
            and worker.character_session_id == request.character_session_id
        )
        runtime_generation_mismatch = bool(
            runtime_correlation_is_current
            and runtime_generation is not None
            and runtime_generation != request.runtime_generation
        )
        metadata_is_current = (
            runtime_correlation_is_current
            and worker.capability_negotiation_complete
            and not request.no_ref
            and request.reference_snapshot is not None
            and request.reference_epoch == self._reference_epoch
            and request.reference_snapshot == self._intended_reference
        )
        if worker.request_timer is not None:
            worker.request_timer.stop()
        timing = self._complete_timing(request)
        if not self._claim_terminal(request, "succeeded"):
            return True

        # The WAV is already durable and A has won terminal ownership. Mark its
        # output decision boundary before any invalidation callback can retire
        # the old generation through a nested event loop.
        obligation.awaiting_output_decision = True
        request.cleanup_handed_off = True
        mismatch_transition = None
        if runtime_generation_mismatch:
            mismatch_transition = self._begin_runtime_mismatch_transition(
                worker,
                "generation reported a replaced runtime",
            )
            if mismatch_transition is None:
                raise RuntimeError(
                    "current runtime mismatch did not establish a generation transition"
                )
        self._active = None
        if metadata_is_current and runtime_generation is not None:
            if (
                not runtime_generation_mismatch
                and prepared_voice_id is not None
                and reference_revision is not None
            ):
                self._install_prepared_voice_binding(
                    worker=worker,
                    reference=request.reference_snapshot,
                    reference_epoch=request.reference_epoch,
                    source_generation=request.source_generation,
                    prepared_voice_id=prepared_voice_id,
                    runtime_generation=runtime_generation,
                    reference_revision=reference_revision,
                    character_session_id=request.character_session_id,
                    source=(
                        "generation fallback" if cache_hit is False else "generation"
                    ),
                )
        if not runtime_generation_mismatch:
            worker.readiness_state = TtsPreloadState.READY
        self._last_preload_failure = None
        try:
            self._emit_claimed_generation_succeeded(
                request,
                obligation,
                TtsGenerationResult(
                    request_id=request.request_id,
                    output_path=output_path,
                    used_seed=used_seed,
                    generation_seconds=float(generation_seconds),
                    reservation_key=obligation.reservation_key,
                    timing=timing,
                    submission_token=request.submission_token,
                    prepared_voice_id=prepared_voice_id,
                    runtime_generation=runtime_generation,
                    reference_revision=reference_revision,
                    cached=cached,
                    cache_hit=cache_hit,
                ),
                update_preload_state=not runtime_generation_mismatch,
            )
        finally:
            if mismatch_transition is not None:
                self._finish_runtime_mismatch_transition_after_notification(
                    mismatch_transition,
                    "generation reported a replaced runtime",
                )
        self._dispatch_next()
        return True

    def _register_request(self, request: _QueuedRequest) -> bool:
        if (self._local_worker_launch is not None and not self._local_request_matches(request)) or (self._real_worker_launch is not None and (
                not self._worker_launch_admitted() or not self._real_request_matches(request,consume_order=self._acceptance_sequence+1))):
            if isinstance(request,_QueuedGenerationRequest) and request.reservation_key is not None:
                # Existing batch holds the unaccepted submission across cleanup
                # and synchronous failure/close callbacks. Do not invent receipt
                # acceptance merely because a WAV reservation was made.
                batch=self._begin_terminal_batch('registration_denied',(request,))
                try:
                    failure=self._prepare_failure(request,WORKER_ADMISSION_CODE,WORKER_ADMISSION_MESSAGE,
                        stage='worker_admission',reason=('local_asset_or_authority_denied'
                            if self._local_worker_launch is not None else 'bounded_real_phase_consumed'))
                    request.cleanup_handed_off=self._cleanup_generation_after_terminal(request)
                    if failure is not None:self._emit_claimed_failure(request,failure)
                finally:self._finish_terminal_batch(batch)
            else:
                self._emit_failure(request,WORKER_ADMISSION_CODE,WORKER_ADMISSION_MESSAGE,
                                   stage="worker_admission",reason=('local_asset_or_authority_denied'
                                       if self._local_worker_launch is not None else 'bounded_real_phase_consumed'))
            return False
        self._acceptance_sequence += 1
        request.acceptance_order = self._acceptance_sequence
        if request.activation_context is None:
            request.legacy_start_authority = _LegacyStartAuthority(
                request.request_id, request.acceptance_order
            )
            if self._closing or not self._accepts_new_requests:
                request.legacy_start_authority.close()
        request.lifecycle = _RequestLifecycle.PENDING
        self._accepted_requests[request.acceptance_order] = request
        if (
            isinstance(request, _QueuedPreloadRequest)
            and request.lifecycle_owner_id is not None
        ):
            ownership = self._initialize_preload_physical_ownership(request)
            if ownership is not None:
                self._sync_preload_receipt(ownership)
        return True

    def _emit_generation_request_accepted(
        self,
        request: _QueuedGenerationRequest,
    ) -> None:
        """Publish admission before any reentrant terminal notification."""

        identity = self._accepted_request_identity(request)
        self._acceptance_notification_depth += 1
        try:
            self.generation_request_accepted.emit(identity)
            if request.submission_token is not None:
                self.generation_submission_accepted.emit(
                    TtsGenerationRequestAccepted(
                        request.submission_token,
                        identity,
                    )
                )
        finally:
            self._acceptance_notification_depth -= 1
            if self._acceptance_notification_depth == 0:
                self._drain_post_acceptance_notifications()

    def _defer_during_acceptance(self, callback: Callable[[], None]) -> bool:
        if (
            self._acceptance_notification_depth == 0
            and not self._draining_post_acceptance_notifications
        ):
            return False
        self._post_acceptance_notifications.append(callback)
        return True

    def _drain_post_acceptance_notifications(self) -> None:
        if (
            self._acceptance_notification_depth != 0
            or self._draining_post_acceptance_notifications
        ):
            return
        self._draining_post_acceptance_notifications = True
        try:
            while (
                self._acceptance_notification_depth == 0
                and self._post_acceptance_notifications
            ):
                self._post_acceptance_notifications.popleft()()
        finally:
            self._draining_post_acceptance_notifications = False
        if self._accepts_new_requests and not self._closing and self._queue:
            self._dispatch_next()
        self._maybe_finish_shutdown()

    @staticmethod
    def _accepted_request_identity(
        request: _QueuedGenerationRequest,
    ) -> TtsAcceptedRequestIdentity:
        reservation_key = request.reservation_key
        if reservation_key is None:
            raise RuntimeError("unaccepted generation request has no identity")
        return TtsAcceptedRequestIdentity(request.request_id, reservation_key)

    def _settle_request(self, request: _QueuedRequest) -> None:
        if isinstance(request, _QueuedGenerationRequest):
            self._mark_generation_logically_terminal(request)
        elif isinstance(request, _QueuedPreloadRequest):
            physical_generation = self._owned_preload_worker_generation(request)
            if physical_generation is not None:
                if request.lifecycle_owner_id is not None:
                    ownership = self._preload_physical_ownership.get(
                        (request.request_id, request.lifecycle_owner_id)
                    )
                    if ownership is not None:
                        ownership.worker_generation = physical_generation
                        ownership.physical_state = (
                            TtsPreloadPhysicalState.PHYSICAL_WORK_PENDING
                        )
                        self._sync_preload_receipt(ownership)
            else:
                self._mark_preload_without_physical_allocation(request)
        if not self._request_terminal_work_complete(request):
            self._schedule_cleanup_handoff_retry(request)
            return
        current = self._accepted_requests.get(request.acceptance_order)
        if current is request:
            self._accepted_requests.pop(request.acceptance_order, None)
        worker = self._current_worker
        if (
            isinstance(request, _QueuedPreloadRequest)
            and worker is not None
            and worker.capability_negotiation_request is request
        ):
            worker.capability_negotiation_request = None
        for batch in tuple(self._terminal_batches):
            if any(item is request for item in batch.requests):
                self._finish_terminal_batch(batch)
        transition = self._generation_transition
        if (
            transition is not None
            and request.dispatched_generation == transition.generation
        ):
            self._try_complete_generation_transition(transition)
        self._maybe_finish_shutdown()

    @staticmethod
    def _request_terminal_work_complete(request: _QueuedRequest) -> bool:
        return (
            request.lifecycle is _RequestLifecycle.TERMINAL
            and request.notification_state is _NotificationState.EMITTED
            and request.cleanup_handed_off
        )

    def _begin_terminal_batch(
        self,
        kind: str,
        requests: tuple[_QueuedRequest, ...],
    ) -> _TerminalizationBatch:
        self._batch_sequence += 1
        batch = _TerminalizationBatch(
            batch_id=self._batch_sequence,
            kind=kind,
            requests=requests,
            generation=(
                self._current_worker.generation
                if self._current_worker is not None
                else None
            ),
            process=(
                self._current_worker.process
                if self._current_worker is not None
                else None
            ),
        )
        self._terminal_batches.append(batch)
        return batch

    def _finish_terminal_batch(self, batch: _TerminalizationBatch) -> None:
        if not batch.in_progress:
            return
        incomplete = tuple(
            request
            for request in batch.requests
            if not self._request_terminal_work_complete(request)
        )
        if incomplete:
            for request in incomplete:
                self._schedule_cleanup_handoff_retry(request)
            return
        batch.in_progress = False
        if batch in self._terminal_batches:
            self._terminal_batches.remove(batch)
        self._maybe_finish_shutdown()
        if self._accepts_new_requests and not self._closing and self._queue:
            self._dispatch_next()

    def _prepare_retirement_required_failure(
        self,
        request: _QueuedRequest,
        *,
        retirement_required: bool | None,
    ) -> tuple[_WorkerGenerationTransition, _RuntimeRetirement] | None:
        """Fence the exact generation for a failure that makes it unusable."""

        worker = self._current_worker
        if worker is None or not self._matches_worker_identity(worker):
            return None
        retirement_owner_id = (
            request.character_session_id
            if isinstance(
                request,
                (_QueuedCharacterClaimRequest, _QueuedPrepareVoiceRequest),
            )
            else request.lifecycle_owner_id
            if isinstance(request, _QueuedPreloadRequest)
            else None
        )
        correlated_explicit_prepare_failure = bool(
            isinstance(request, _QueuedPrepareVoiceRequest)
            and request.character_session_id is not None
            and request.required_worker_generation == worker.generation
            and request.runtime_generation == worker.runtime_generation
            and request.character_session_id == worker.character_session_id
        )
        correlated_explicit_preload_failure = bool(
            isinstance(request, _QueuedPreloadRequest)
            and request.lifecycle_owner_id is not None
            and self._owned_preload_worker_generation(request) == worker.generation
        )
        if (
            not retirement_required
            and not correlated_explicit_prepare_failure
            and not correlated_explicit_preload_failure
        ):
            return None
        transition = self._prepare_runtime_retirement_transition(
            "session_initialization_failed",
            worker_generation=worker.generation,
            character_session_id=retirement_owner_id,
            freeze_failure_membership=True,
        )
        if transition is None:
            if not self._closing and self._generation_transition is None:
                raise RuntimeError(
                    "retirement-required failure did not establish a generation transition"
                )
            return None
        retirement = self._runtime_retirement
        if retirement is None:
            raise RuntimeError("prepared Runtime retirement lost exact ownership")
        return transition, retirement

    def _prepare_retirement_required_prepare_cancellation(
        self,
        request: _QueuedPrepareVoiceRequest,
    ) -> tuple[_WorkerGenerationTransition, _RuntimeRetirement] | None:
        """Fence an initialization-owned prepare before publishing cancellation."""

        if not request.retirement_required_on_cancel:
            return None
        worker = self._current_worker
        correlated = bool(
            request.character_session_id is not None
            and worker is not None
            and self._matches_worker_identity(worker)
            and request.required_worker_generation == worker.generation
            and request.runtime_generation == worker.runtime_generation
            and request.character_session_id == worker.character_session_id
        )
        if not correlated:
            if not self._closing and self._generation_transition is None:
                raise RuntimeError(
                    "retirement-required prepare cancellation lost exact ownership"
                )
            return None
        prepared = self._prepare_retirement_required_failure(
            request,
            retirement_required=True,
        )
        if prepared is None and not self._closing and self._generation_transition is None:
            raise RuntimeError(
                "retirement-required prepare cancellation did not establish a transition"
            )
        return prepared

    def _complete_active_failure(
        self,
        code: str,
        message: str,
        *,
        stage: str | None = None,
        reason: str | None = None,
        retirement_required: bool | None = None,
    ) -> None:
        request = self._active
        worker = self._current_worker
        if request is None:
            return
        if worker is not None and worker.request_timer is not None:
            worker.request_timer.stop()
        retirement: _RuntimeRetirement | None = None
        prepared_retirement = self._prepare_retirement_required_failure(
            request,
            retirement_required=retirement_required,
        )
        if prepared_retirement is not None:
            _transition, retirement = prepared_retirement
        self._active = None
        batch = self._begin_terminal_batch("request_failure", (request,))
        notification: object | None = None
        if isinstance(request, _QueuedGenerationRequest):
            request.cleanup_handed_off = self._cleanup_generation_after_terminal(
                request
            )
        notification = self._prepare_failure(
            request,
            code,
            message,
            stage=stage,
            reason=reason,
            retirement_required=retirement_required,
        )
        try:
            if notification is not None:
                self._emit_claimed_failure(request, notification)
        finally:
            self._finish_terminal_batch(batch)
            if retirement is not None:
                self.retire_runtime(
                    retirement.reason,
                    worker_generation=retirement.worker_generation,
                    character_session_id=retirement.character_session_id,
                )
        self._dispatch_next()

    def _freeze_retirement_cohort(
        self,
        transition: _WorkerGenerationTransition,
    ) -> tuple[_QueuedRequest, ...]:
        """Detach the old generation's immutable cohort without callbacks."""

        if transition.retirement_frozen:
            return transition.retirement_cohort

        if transition.failure_frozen:
            cohort = transition.failure_cohort
        else:
            requests: list[_QueuedRequest] = []
            active = transition.worker.active_request
            if active is not None and self._request_owned_by_transition(
                active,
                transition,
            ):
                requests.append(active)
            owned_queue = tuple(
                request
                for request in self._queue
                if self._request_owned_by_transition(request, transition)
            )
            requests.extend(owned_queue)
            owned_ids = {id(request) for request in owned_queue}
            self._queue = deque(
                request
                for request in self._queue
                if id(request) not in owned_ids
            )
            cohort = tuple(requests)

        transition.retirement_frozen = True
        transition.retirement_cohort = cohort
        return cohort

    def _request_owned_by_transition(
        self,
        request: _QueuedRequest,
        transition: _WorkerGenerationTransition,
    ) -> bool:
        """Return whether existing correlation assigns request to this worker."""

        if request.dispatched_generation is not None:
            return request.dispatched_generation == transition.generation
        if isinstance(request, _QueuedPreloadRequest):
            return bool(
                transition.worker.capability_negotiation_request is request
                or self._owned_preload_worker_generation(request)
                == transition.generation
            )
        required_generation = request.required_worker_generation
        return bool(
            required_generation is None
            or required_generation == transition.generation
        )

    def _retirement_terminal_batch(
        self,
        transition: _WorkerGenerationTransition,
    ) -> _TerminalizationBatch:
        """Return the one terminalization batch for an already-frozen cohort."""

        self._freeze_retirement_cohort(transition)
        batch = transition.retirement_batch
        if batch is None:
            batch = self._begin_terminal_batch(
                "worker_retirement",
                transition.retirement_cohort,
            )
            transition.retirement_batch = batch
        return batch

    def _terminalize_frozen_failures(
        self,
        requests: tuple[_QueuedRequest, ...],
        code: str,
        message: str,
    ) -> None:
        """Complete one already-frozen failure cohort without global lookups."""

        if self._active in requests:
            self._active = None
        notifications: list[tuple[_QueuedRequest, object]] = []
        for request in requests:
            if isinstance(request, _QueuedGenerationRequest):
                request.cleanup_handed_off = (
                    self._cleanup_generation_after_terminal(request)
                )
            notification = self._prepare_failure(request, code, message)
            if notification is not None:
                notifications.append((request, notification))
        for request, notification in notifications:
            self._emit_claimed_failure(request, notification)

    def _terminalize_frozen_cancellations(
        self,
        requests: tuple[_QueuedRequest, ...],
        *,
        reason: str,
        process_exit_confirmed: bool = True,
    ) -> None:
        """Complete one already-frozen cancellation cohort exactly once."""

        if self._active in requests:
            self._active = None
        notifications: list[tuple[_QueuedRequest, object]] = []
        for request in requests:
            if isinstance(request, _QueuedGenerationRequest):
                request.cleanup_handed_off = (
                    self._cleanup_generation_after_terminal(request)
                    if process_exit_confirmed
                    else self._request_generation_cleanup(request)
                )
                if self._claim_terminal(request, "cancelled"):
                    notifications.append(
                        (
                            request,
                            TtsCancellation(
                                request_id=request.request_id,
                                reason=reason,
                                timing=self._complete_timing(request),
                                accepted_request=(
                                    self._accepted_request_identity(request)
                                ),
                                submission_token=request.submission_token,
                            ),
                        )
                    )
            elif isinstance(
                request, _QueuedCharacterClaimRequest
            ) and self._claim_terminal(request, "cancelled"):
                notifications.append(
                    (
                        request,
                        TtsCharacterClaimCancellation(
                            request_id=request.request_id,
                            reason=reason,
                            character_session_id=request.character_session_id,
                        ),
                    )
                )
            elif isinstance(
                request, _QueuedPrepareVoiceRequest
            ) and self._claim_terminal(request, "cancelled"):
                notifications.append(
                    (
                        request,
                        TtsPrepareCancellation(
                            request_id=request.request_id,
                            reason=reason,
                        ),
                    )
                )
            elif isinstance(request, _QueuedPreloadRequest):
                worker_generation = self._owned_preload_worker_generation(request)
                if not self._claim_terminal(request, "cancelled"):
                    continue
                notifications.append(
                    (
                        request,
                        TtsPreloadCancellation(
                            request_id=request.request_id,
                            reason=reason,
                            worker_generation=worker_generation,
                        ),
                    )
                )
        for request, notification in notifications:
            if isinstance(request, _QueuedGenerationRequest):
                if not isinstance(notification, TtsCancellation):
                    raise TypeError("generation cancellation type mismatch")
                self._emit_claimed_generation_cancelled(request, notification)
            elif isinstance(request, _QueuedCharacterClaimRequest):
                if not isinstance(notification, TtsCharacterClaimCancellation):
                    raise TypeError("claim cancellation type mismatch")
                self._emit_claimed_character_claim_cancelled(request, notification)
            elif isinstance(request, _QueuedPrepareVoiceRequest):
                if not isinstance(notification, TtsPrepareCancellation):
                    raise TypeError("prepare cancellation type mismatch")
                self._emit_claimed_prepare_cancelled(request, notification)
            else:
                if not isinstance(notification, TtsPreloadCancellation):
                    raise TypeError("preload cancellation type mismatch")
                self._emit_claimed_preload_cancelled(request, notification)

    def _send_shutdown_request(self) -> None:
        worker = self._current_worker
        if (
            worker is None
            or self._shutdown_request_id is not None
            or not self.is_running
        ):
            return
        self._shutdown_request_id = f"shutdown-{uuid4().hex}"
        payload = {
            "id": self._shutdown_request_id,
            "type": "shutdown",
        }
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        if worker.process.write(encoded) < 0:
            self._begin_forced_stop()

    def _drain_stderr(self, worker: _WorkerGenerationRecord) -> None:
        if not self._worker_callback_may_mutate(worker):
            return
        raw = bytes(worker.process.readAllStandardError())
        if not raw:
            return
        text = raw.decode("utf-8", errors="replace")
        worker.stderr_tail = (worker.stderr_tail + text)[-MAX_STDERR_TAIL_CHARS:]
        self._stderr_tail = (self._stderr_tail + text)[-MAX_STDERR_TAIL_CHARS:]
        from app.smoke.tts_diagnostics import scan_marker, WorkerDiagnostic
        worker.diagnostic_prefix,count=scan_marker(worker.diagnostic_prefix,text)
        diagnostics=tuple(WorkerDiagnostic(worker.generation) for _ in range(count))
        # Worker stderr can contain request bodies, private reference paths or
        # upstream exception text. Keep the existing bounded in-memory/test
        # diagnostic surface, but publish only a count to ordinary logs.
        logger.info("Irodori-TTS worker stderr drained (bytes=%s)", len(raw))
        self.stderr_received.emit(text)
        for diagnostic in diagnostics:
            self.worker_diagnostic.emit(diagnostic)

    def _on_start_timeout(self, worker: _WorkerGenerationRecord) -> None:
        if not self._worker_callback_may_mutate(worker):
            return
        self._fail_and_force_stop(
            "process_start_timeout",
            "TTS workerの起動がtimeoutしました。",
        )

    def _on_generation_timeout(self, worker: _WorkerGenerationRecord) -> None:
        if not self._worker_callback_may_mutate(worker):
            return
        if isinstance(self._active, _QueuedPreloadRequest):
            self._fail_and_force_stop(
                "preload_timeout",
                "TTS runtimeの事前読み込みがtimeoutしました。",
            )
            return
        if isinstance(self._active, _QueuedPrepareVoiceRequest):
            self._fail_and_force_stop(
                "prepare_timeout",
                "Prepared voiceの作成がtimeoutしました。",
            )
            return
        if isinstance(self._active, _QueuedCharacterClaimRequest):
            self._fail_and_force_stop(
                "claim_timeout",
                "character claimがtimeoutしました。",
            )
            return
        self._fail_and_force_stop(
            "generation_timeout",
            "音声生成がtimeoutしました。",
        )

    def _on_shutdown_timeout(self, worker: _WorkerGenerationRecord) -> None:
        if not self._worker_callback_may_mutate(worker):
            return
        self._begin_forced_stop()

    def _on_process_error(
        self,
        worker: _WorkerGenerationRecord,
        error: QProcess.ProcessError,
    ) -> None:
        if not self._worker_callback_may_mutate(worker):
            return
        if error == QProcess.ProcessError.Crashed:
            # The error signal precedes finished. Fence starts now, while the
            # existing finished path still owns physical retirement/cleanup.
            gate = self._product_speech_start_gate
            with gate.lock if gate is not None else nullcontext():
                if self._worker_callback_may_mutate(worker) and self._source_crashed_worker is not worker:
                    self._source_crashed_worker = worker
                    self._source_generation += 1
                    if gate is not None:
                        gate.revoke_realization()
            if self._prepared_startup:
                primary=worker.process.resources.observe()[0].primary_failure
                if primary in {'asset_prepare_timeout','prepared_hold_timeout','process_start_timeout'}:
                    self._fail_and_force_stop(primary,'音声の準備または起動が制限時間を超えました。')
            return
        if error == QProcess.ProcessError.FailedToStart:
            if (self._native_transport and worker.process.resources is not None):
                # A private creator/lease may exist without an OS child. Only
                # transport's exact post-return finished can settle that slot.
                worker.process.terminate()
                return
            if worker.start_timer is not None:
                worker.start_timer.stop()
            code = "process_start_failed"
            message = "TTS workerを起動できませんでした。"
            transition = self._enter_generation_transition(
                worker,
                failure_code=code,
                failure_message=message,
            )
            if transition is None:
                return
            transition.reason = code
            transition.initiator_depth += 1
            try:
                self._fail_all(
                    code,
                    message,
                    transition=transition,
                )
                transition.residual_processing_complete = True
                transition.process_finalized = True
                worker.lifecycle = _WorkerLifecycle.RETIRED
                # FailedToStart is the physical stop boundary even when a
                # Session close already requested forced termination.
                self._forced_stopping = False
            finally:
                transition.initiator_depth -= 1
                self._try_complete_generation_transition(transition)
            return
        if error in {QProcess.ProcessError.ReadError, QProcess.ProcessError.WriteError}:
            self._protocol_failure("TTS workerとの通信に失敗しました。")

    def _on_process_finished(
        self,
        worker: _WorkerGenerationRecord,
        exit_code: int,
        exit_status: QProcess.ExitStatus,
    ) -> None:
        if not self._worker_callback_may_mutate(worker):
            return
        process = worker.process
        failure_code = "unexpected_eof" if exit_code == 0 else "worker_crashed"
        failure_message = (
            "TTS workerがresponseを返さず終了しました。"
            if exit_code == 0
            else "TTS workerが異常終了しました。"
        )
        transition = self._enter_generation_transition(
            worker,
            freeze_failure_membership=not self._closing,
        )
        if transition is None or transition.finalizer_active or transition.process_finalized:
            return
        if transition.reason == "worker_retirement":
            transition.reason = "process_finished"
        retirement_batch = self._retirement_terminal_batch(transition)
        transition.finalizer_active = True
        try:
            self._invalidate_prepared_voice_binding("worker exited")
            self._stop_worker_timers(worker)
            if transition.kill_timer is not None:
                transition.kill_timer.stop()

            # A confirmed QProcess exit is the physical boundary after which
            # no request owned by this worker generation can write again.
            for obligation in tuple(self._output_obligations.values()):
                if (
                    obligation.worker_generation == worker.generation
                    and obligation.writer_active
                ):
                    obligation.writer_active = False
                    obligation.observed_facts.add(
                        OwnedWavFact.WRITER_FINISHED
                    )
                    obligation.retry_attempt = 0
                    self._retry_output_obligation(obligation)
            self._drain_stderr(worker)
            if process.bytesAvailable() or worker.stdout_buffer:
                self._read_stdout(worker)
            transition.residual_processing_complete = True

            was_forced = self._forced_stopping
            self._forced_stopping = False
            preload_request_id = (
                worker.readiness_request_id
                if not self._closing
                and not was_forced
                and worker.readiness_state == TtsPreloadState.READY
                else None
            )
            if (
                worker.active_request is not None
                and worker.active_request.terminal_kind is not None
            ):
                worker.active_request = None
            unresolved = tuple(
                request
                for request in transition.retirement_cohort
                if request.terminal_kind is None
            )
            if unresolved:
                if self._closing:
                    self._terminalize_frozen_cancellations(
                        unresolved,
                        reason="service_shutting_down",
                    )
                else:
                    if transition.failure_code is None:
                        self._freeze_failure_cohort(
                            transition,
                            failure_code,
                            failure_message,
                        )
                    self._terminalize_frozen_failures(
                        unresolved,
                        transition.failure_code or failure_code,
                        transition.failure_message or failure_message,
                    )

            if preload_request_id is not None:
                preload_message = (
                    "TTS workerが終了したため、事前読み込み状態が失われました。"
                    if exit_code == 0
                    else "TTS workerが異常終了したため、事前読み込み状態が失われました。"
                )
                self._emit_worker_preload_failure(
                    worker,
                    preload_request_id,
                    failure_code,
                    preload_message,
                )
            worker.stdout_buffer = b""
            self._shutdown_request_id = None
            if self._closing:
                self._set_preload_state(TtsPreloadState.NOT_STARTED)
        finally:
            transition.residual_processing_complete = True
            transition.process_finalized = True
            retirement = self._runtime_retirement
            if (
                retirement is None
                or retirement.worker_generation != worker.generation
            ):
                transition.runtime_loss = TtsRuntimeLost(
                    worker_generation=worker.generation,
                    runtime_generation=worker.runtime_generation,
                    character_session_id=(
                        transition.lifecycle_owner.character_session_id
                        if transition.lifecycle_owner is not None
                        else worker.character_session_id
                    ),
                    reason=(
                        "service_shutdown"
                        if self._closing
                        else transition.failure_code
                        or ("unexpected_eof" if exit_code == 0 else "worker_crashed")
                    ),
                )
            self._clear_worker_capability_negotiation(worker, "worker exited")
            worker.lifecycle = _WorkerLifecycle.RETIRED
            for obligation in tuple(self._output_obligations.values()):
                if obligation.worker_generation == worker.generation:
                    self._maybe_complete_output_obligation(obligation)
            transition.finalizer_active = False
            if retirement_batch is not None:
                self._finish_terminal_batch(retirement_batch)
                transition.retirement_batch = None
            self._try_complete_generation_transition(transition)

    def _protocol_failure(self, message: str) -> None:
        self._fail_and_force_stop("protocol_error", message)

    def _fail_and_force_stop(
        self,
        code: str,
        message: str,
        *,
        prepared_voice_invalidation_reason: str = "worker became unusable",
        response_request: _QueuedRequest | None = None,
        response_stage: str | None = None,
        response_reason: str | None = None,
        response_retirement_required: bool | None = None,
        publish_runtime_loss_after_failure_claims: bool = False,
    ) -> None:
        worker = self._current_worker
        if worker is None:
            return
        previous_transition = self._generation_transition
        failure_already_frozen = bool(
            previous_transition is not None
            and previous_transition.worker is worker
            and previous_transition.failure_code is not None
        )
        transition = self._enter_generation_transition(
            worker,
            failure_code=code,
            failure_message=message,
        )
        if transition is None:
            return
        if transition.reason == "worker_retirement":
            transition.reason = code
        # The callback-free transition above is authoritative before binding
        # loss or Runtime loss can become externally visible.
        transition.initiator_depth += 1
        self._invalidate_prepared_voice_binding(
            prepared_voice_invalidation_reason
        )
        retirement = self._runtime_retirement
        runtime_loss = (
            TtsRuntimeLost(
                worker_generation=worker.generation,
                runtime_generation=worker.runtime_generation,
                character_session_id=(
                    transition.lifecycle_owner.character_session_id
                    if transition.lifecycle_owner is not None
                    else worker.character_session_id
                ),
                reason=code,
                physical_retirement_complete=False,
            )
            if (
                retirement is None
                or retirement.worker_generation != worker.generation
            )
            else None
        )

        # Own the initiation before publishing the logical loss. Signal
        # receivers may synchronously shut down the service and run a nested
        # event loop that finalizes this exact process.
        try:
            preload_request_id = (
                worker.readiness_request_id
                if worker.readiness_state == TtsPreloadState.READY
                else None
            )
            if failure_already_frozen:
                self._begin_forced_stop(transition)
                return

            if runtime_loss is not None and not (
                publish_runtime_loss_after_failure_claims
            ):
                with self._lifecycle_notification_barrier():
                    self.runtime_lost.emit(runtime_loss)

            # Re-read identity and physical state after the callback boundary.
            # A nested finalizer may already have made forced-stop initiation
            # obsolete; the outer frame must not restore _forced_stopping.
            if (
                self._generation_transition is not transition
                or transition.finalizer_active
                or transition.process_finalized
            ):
                return

            self._forced_stopping = True

            def before_failure_notifications() -> None:
                self._begin_forced_stop(transition)
                if (
                    publish_runtime_loss_after_failure_claims
                    and runtime_loss is not None
                ):
                    with self._lifecycle_notification_barrier():
                        self.runtime_lost.emit(runtime_loss)

            claimed = self._fail_all(
                code,
                message,
                transition=transition,
                before_notifications=before_failure_notifications,
                response_request=response_request,
                response_stage=response_stage,
                response_reason=response_reason,
                response_retirement_required=(
                    response_retirement_required
                ),
            )
            if claimed and preload_request_id is not None:
                self._emit_worker_preload_failure(
                    worker,
                    preload_request_id,
                    code,
                    message,
                )
            if not claimed:
                self._begin_forced_stop(transition)
        finally:
            transition.initiator_depth -= 1
            self._try_complete_generation_transition(transition)

    def _freeze_failure_cohort(
        self,
        transition: _WorkerGenerationTransition,
        code: str,
        message: str,
    ) -> bool:
        """Detach one generation's exact failures before any external callback."""

        if transition.failure_code is not None:
            return False
        worker = transition.worker
        if worker.request_timer is not None:
            worker.request_timer.stop()
        self._freeze_failure_membership(transition)
        transition.failure_code = code
        transition.failure_message = message
        return True

    def _freeze_failure_membership(
        self,
        transition: _WorkerGenerationTransition,
    ) -> tuple[_QueuedRequest, ...]:
        """Freeze failure membership while allowing buffered success to settle."""

        if transition.failure_frozen:
            return transition.failure_cohort
        requests = list(self._freeze_retirement_cohort(transition))
        transition.failure_frozen = True
        transition.failure_cohort = tuple(requests)
        return transition.failure_cohort

    def _fail_all(
        self,
        code: str,
        message: str,
        *,
        transition: _WorkerGenerationTransition | None = None,
        before_notifications: Callable[[], None] | None = None,
        response_request: _QueuedRequest | None = None,
        response_stage: str | None = None,
        response_reason: str | None = None,
        response_retirement_required: bool | None = None,
    ) -> bool:
        worker = self._current_worker
        if worker is not None and worker.request_timer is not None:
            worker.request_timer.stop()
        requests: list[_QueuedRequest]
        if transition is not None:
            if not transition.failure_frozen:
                raise RuntimeError("transition failure cohort must be frozen")
            requests = [
                request
                for request in transition.failure_cohort
                if request.terminal_kind is None
            ]
            if self._active in requests:
                self._active = None
        else:
            requests = []
            if self._active is not None:
                requests.append(self._active)
                self._active = None
            requests.extend(self._queue)
            self._queue.clear()
        batch = self._begin_terminal_batch("failure", tuple(requests))
        notifications: list[tuple[_QueuedRequest, object]] = []
        try:
            for request in requests:
                if isinstance(request, _QueuedGenerationRequest):
                    # If the process is still alive, Registry records cleanup
                    # intent but stalls deletion while writer_finished is false.
                    request.cleanup_handed_off = self._request_generation_cleanup(
                        request
                    )
                notification = self._prepare_failure(
                    request,
                    code,
                    message,
                    stage=(
                        response_stage if request is response_request else None
                    ),
                    reason=(
                        response_reason if request is response_request else None
                    ),
                    retirement_required=(
                        response_retirement_required
                        if request is response_request
                        else None
                    ),
                )
                if notification is not None:
                    notifications.append((request, notification))
            if before_notifications is not None:
                before_notifications()
            for request, notification in notifications:
                self._emit_claimed_failure(request, notification)
        finally:
            self._finish_terminal_batch(batch)
        return True

    def _cleanup_generation_after_terminal(
        self,
        request: _QueuedGenerationRequest,
    ) -> bool:
        request.generation_terminal_observed = True
        obligation = self._required_output_obligation(request)
        obligation.writer_active = False
        obligation.awaiting_output_decision = False
        obligation.observed_facts.update(
            {
                OwnedWavFact.WRITER_FINISHED,
                OwnedWavFact.CLEANUP_REQUESTED,
            }
        )
        self._retry_output_obligation(obligation)
        return OwnedWavFact.CLEANUP_REQUESTED in obligation.accepted_facts

    def _request_generation_cleanup(
        self,
        request: _QueuedGenerationRequest,
    ) -> bool:
        obligation = self._required_output_obligation(request)
        obligation.awaiting_output_decision = False
        obligation.observed_facts.add(OwnedWavFact.CLEANUP_REQUESTED)
        self._retry_output_obligation(obligation)
        return OwnedWavFact.CLEANUP_REQUESTED in obligation.accepted_facts

    def _schedule_cleanup_handoff_retry(self, request: _QueuedRequest) -> None:
        if not isinstance(request, _QueuedGenerationRequest):
            return
        obligation = self._find_output_obligation(
            reservation_key=request.reservation_key
        )
        if obligation is None:
            return
        self._schedule_output_obligation_retry(obligation)

    def _retry_output_obligation(self, obligation: _OutputObligation) -> None:
        if self._output_obligations.get(obligation.reservation_key) is not obligation:
            return
        try:
            if OwnedWavFact.WRITER_FINISHED in obligation.pending_facts:
                self._apply_output_ack(
                    obligation,
                    self.owned_wavs.acknowledge_writer_finished(
                        obligation.reservation_key
                    ),
                )
            if OwnedWavFact.MEDIA_RELEASED in obligation.pending_facts:
                self._apply_output_ack(
                    obligation,
                    self.owned_wavs.acknowledge_media_released(
                        obligation.reservation_key
                    ),
                )
            if OwnedWavFact.CLEANUP_REQUESTED in obligation.pending_facts:
                self._apply_output_ack(
                    obligation,
                    self.owned_wavs.request_cleanup_ack(
                        obligation.reservation_key
                    ),
                )
        except (KeyError, OSError, RuntimeError, ValueError):
            logger.exception(
                "Failed to hand off WAV output facts for reservation %s",
                obligation.reservation_key,
            )

        if obligation.pending_facts:
            self._schedule_output_obligation_retry(obligation)
        else:
            obligation.retry_attempt = 0
            obligation.retry_token = None
        self._maybe_complete_output_obligation(obligation)
        self._maybe_finish_shutdown()
        self.quiescence_changed.emit()

    def _schedule_output_obligation_retry(
        self,
        obligation: _OutputObligation,
    ) -> None:
        if (
            self._output_obligations.get(obligation.reservation_key) is not obligation
            or not obligation.pending_facts
            or obligation.retry_token is not None
            or obligation.retry_attempt >= len(DEFAULT_CLEANUP_RETRY_DELAYS_MS)
        ):
            return
        delay_ms = DEFAULT_CLEANUP_RETRY_DELAYS_MS[obligation.retry_attempt]
        obligation.retry_attempt += 1
        token = object()
        obligation.retry_token = token

        def retry_callback(
            owned_obligation: _OutputObligation = obligation,
            owned_token: object = token,
        ) -> None:
            self._run_output_obligation_retry(owned_obligation, owned_token)

        QTimer.singleShot(delay_ms, retry_callback)

    def _run_output_obligation_retry(
        self,
        obligation: _OutputObligation,
        token: object,
    ) -> None:
        if (
            self._output_obligations.get(obligation.reservation_key) is not obligation
            or obligation.retry_token is not token
        ):
            return
        obligation.retry_token = None
        self._retry_output_obligation(obligation)

    def _apply_output_ack(
        self,
        obligation: _OutputObligation,
        ack: OwnedWavHandoffAck,
    ) -> None:
        if ack.reservation_key != obligation.reservation_key:
            raise ValueError("WAV handoff acknowledgement identity mismatch")
        obligation.accepted_facts.update(ack.accepted_facts)
        obligation.persisted_facts.update(ack.persisted_facts)
        if OwnedWavFact.CLEANUP_REQUESTED in obligation.accepted_facts:
            obligation.cleanup_receipt._accept()
            retained={id(r):r for r in (*self._accepted_requests.values(),
                *(r for batch in self._terminal_batches for r in batch.requests))}
            for request in tuple(retained.values()):
                if (
                    isinstance(request, _QueuedGenerationRequest)
                    and request.reservation_key == obligation.reservation_key
                ):
                    request.cleanup_handed_off = True
                    if request.lifecycle is _RequestLifecycle.TERMINAL:
                        self._settle_request(request)

    def _claim_unowned_outputs_for_shutdown(self) -> None:
        for obligation in tuple(self._output_obligations.values()):
            if obligation.awaiting_output_decision and not obligation.media_active:
                obligation.awaiting_output_decision = False
                obligation.observed_facts.add(OwnedWavFact.CLEANUP_REQUESTED)
            if obligation.pending_facts:
                obligation.retry_attempt = 0
                self._retry_output_obligation(obligation)

    def _compatibility_output_obligation(
        self,
        record: OwnedWavRecord,
    ) -> _OutputObligation:
        existing = self._output_obligations.get(record.reservation_key)
        if existing is not None:
            return existing
        ack = self.owned_wavs.handoff_snapshot(record.reservation_key)
        obligation = _OutputObligation(
            reservation_key=record.reservation_key,
            request_id=record.request_id,
            output_path=record.path,
            accepted_facts=set(ack.accepted_facts),
            persisted_facts=set(ack.persisted_facts),
            writer_active=record.writer_started and not record.writer_finished,
            media_active=record.referenced and not record.released,
            awaiting_output_decision=(
                record.writer_finished
                and not record.referenced
                and not record.cleanup_requested
                and not record.delete_confirmed
            ),
        )
        self._output_obligations[record.reservation_key] = obligation
        return obligation

    def _required_output_obligation(
        self,
        request: _QueuedGenerationRequest,
    ) -> _OutputObligation:
        obligation = self._find_output_obligation(
            reservation_key=request.reservation_key
        )
        if obligation is None:
            raise RuntimeError("generation request lost its output obligation")
        return obligation

    def _find_output_obligation(
        self,
        *,
        reservation_key: str | None = None,
        request_id: str | None = None,
        output_path: Path | None = None,
    ) -> _OutputObligation | None:
        normalized_path = (
            output_path.expanduser().resolve(strict=False)
            if output_path is not None
            else None
        )
        for obligation in reversed(tuple(self._output_obligations.values())):
            if reservation_key is not None and obligation.reservation_key != reservation_key:
                continue
            if request_id is not None and obligation.request_id != request_id:
                continue
            if (
                normalized_path is not None
                and obligation.output_path.resolve(strict=False) != normalized_path
            ):
                continue
            return obligation
        return None

    def _maybe_complete_output_obligation(
        self,
        obligation: _OutputObligation,
    ) -> None:
        self._maybe_emit_request_physically_completed(obligation)
        accepted_request_exists = any(
            isinstance(request, _QueuedGenerationRequest)
            and request.reservation_key == obligation.reservation_key
            for request in self._accepted_requests.values()
        )
        if (
            OwnedWavFact.CLEANUP_REQUESTED not in obligation.accepted_facts
            or obligation.pending_facts
            or obligation.writer_active
            or obligation.media_active
            or obligation.awaiting_output_decision
            or (
                not obligation.physical_completion_emitted
                and (
                    obligation.logical_terminal_observed
                    or accepted_request_exists
                )
            )
        ):
            return
        obligation.retry_token = None
        obligation.cleanup_receipt._complete()
        self._output_obligations.pop(obligation.reservation_key, None)

    def _mark_generation_logically_terminal(
        self,
        request: _QueuedGenerationRequest,
    ) -> None:
        if (
            request.lifecycle is not _RequestLifecycle.TERMINAL
            or request.notification_state is not _NotificationState.EMITTED
        ):
            return
        if request.reservation_key is None or request.acceptance_order == 0:
            # A rejected submission emits no accepted physical completion.
            # A pre-registration reservation, if any, remains under the existing
            # terminal batch/Registry cleanup rather than an accepted identity.
            return
        obligation = self._find_output_obligation(
            reservation_key=request.reservation_key
        )
        if obligation is None:
            raise RuntimeError("generation request lost physical output completion")
        obligation.logical_terminal_observed = True
        self._maybe_emit_request_physically_completed(obligation)
        self._maybe_complete_output_obligation(obligation)

    def _maybe_emit_request_physically_completed(
        self,
        obligation: _OutputObligation,
    ) -> None:
        transition = self._generation_transition
        if (
            obligation.physical_completion_emitted
            or not obligation.logical_terminal_observed
            or obligation.writer_active
            or obligation.pending_facts
            or (
                transition is not None
                and obligation.worker_generation == transition.generation
                and not transition.process_finalized
            )
        ):
            return
        # Claim before notifying so duplicate/stale settlement paths are inert
        # even if a receiver synchronously re-enters TtsService.
        obligation.physical_completion_emitted = True
        identity = TtsAcceptedRequestIdentity(
            obligation.request_id,
            obligation.reservation_key,
        )
        if self._defer_during_acceptance(
            partial(self.request_physically_completed.emit, identity)
        ):
            return
        self.request_physically_completed.emit(identity)

    def _emit_claimed_generation_succeeded(
        self,
        request: _QueuedGenerationRequest,
        obligation: _OutputObligation,
        result: TtsGenerationResult,
        *,
        update_preload_state: bool = True,
        _deferred_delivery: bool = False,
    ) -> None:
        if not _deferred_delivery and self._defer_during_acceptance(
            partial(
                self._emit_claimed_generation_succeeded,
                request,
                obligation,
                result,
                update_preload_state=update_preload_state,
                _deferred_delivery=True,
            )
        ):
            return
        request.notification_state = _NotificationState.EMITTING
        try:
            if update_preload_state:
                self._set_preload_state(TtsPreloadState.READY)
            self.generation_succeeded.emit(result)
        finally:
            if self._closing:
                # The receiver may already have referenced the WAV. Otherwise
                # record cleanup intent before this request can settle and
                # shutdown completion can become externally visible.
                if obligation.media_active:
                    request.cleanup_handed_off = True
                else:
                    obligation.awaiting_output_decision = False
                    obligation.observed_facts.add(OwnedWavFact.CLEANUP_REQUESTED)
                    self._retry_output_obligation(obligation)
                    request.cleanup_handed_off = (
                        OwnedWavFact.CLEANUP_REQUESTED in obligation.accepted_facts
                    )
            request.notification_state = _NotificationState.EMITTED
            self._settle_request(request)

    def _emit_claimed_prepare_succeeded(
        self,
        request: _QueuedPrepareVoiceRequest,
        result: TtsPrepareResult,
    ) -> None:
        request.notification_state = _NotificationState.EMITTING
        try:
            logger.info(
                "Prepared voice succeeded (request_id=%s, cache_hit=%s, adopted=%s)",
                request.request_id,
                result.cache_hit,
                result.binding is not None,
            )
            self.prepare_succeeded.emit(result)
        finally:
            request.notification_state = _NotificationState.EMITTED
            self._settle_request(request)

    def _emit_claimed_character_claim_succeeded(
        self,
        request: _QueuedCharacterClaimRequest,
        result: TtsCharacterClaimResult,
    ) -> None:
        request.notification_state = _NotificationState.EMITTING
        try:
            self.character_claim_succeeded.emit(result)
        finally:
            request.notification_state = _NotificationState.EMITTED
            self._settle_request(request)

    def _emit_failure(
        self,
        request: _QueuedRequest,
        code: str,
        message: str,
        *,
        stage: str | None = None,
        reason: str | None = None,
        retirement_required: bool | None = None,
    ) -> None:
        prepared_retirement = self._prepare_retirement_required_failure(
            request,
            retirement_required=retirement_required,
        )
        transition = (
            prepared_retirement[0]
            if prepared_retirement is not None
            else None
        )
        retirement = (
            prepared_retirement[1]
            if prepared_retirement is not None
            else None
        )
        if transition is not None:
            # Pre-registration failures are not retained in _accepted_requests,
            # so keep their exact transition alive across synchronous callbacks.
            transition.initiator_depth += 1
        try:
            notification = self._prepare_failure(
                request,
                code,
                message,
                stage=stage,
                reason=reason,
                retirement_required=retirement_required,
            )
            if notification is None:
                return
            self._emit_claimed_failure(request, notification)
        finally:
            if retirement is not None:
                self.retire_runtime(
                    retirement.reason,
                    worker_generation=retirement.worker_generation,
                    character_session_id=retirement.character_session_id,
                )
            if transition is not None:
                transition.initiator_depth -= 1
                self._try_complete_generation_transition(transition)

    def _prepare_failure(
        self,
        request: _QueuedRequest,
        code: str,
        message: str,
        *,
        stage: str | None = None,
        reason: str | None = None,
        retirement_required: bool | None = None,
    ) -> (
        TtsFailure
        | TtsPreloadFailure
        | TtsPrepareFailure
        | TtsCharacterClaimFailure
        | None
    ):
        if (
            isinstance(request, _QueuedPreloadRequest)
            and request.terminal_kind is None
        ):
            # Pre-registration validation failures are still exact submission
            # lifecycles. Establish their canonical receipt before any callback
            # can observe terminality; later settlement must never invent one.
            self._initialize_preload_physical_ownership(request)
        if not self._claim_terminal(request, "failed"):
            return None
        if isinstance(request, _QueuedPreloadRequest):
            worker = self._current_worker
            worker_generation = self._owned_preload_worker_generation(request)
            if (
                worker is not None
                and request.dispatched_generation == worker.generation
            ):
                worker.readiness_state = TtsPreloadState.FAILED
                worker.readiness_request_id = request.request_id
            return TtsPreloadFailure(
                request_id=request.request_id,
                code=code,
                message=message,
                stage=stage,
                reason=reason,
                worker_generation=worker_generation,
                runtime_generation=(
                    worker.runtime_generation
                    if worker is not None
                    and worker_generation == worker.generation
                    else None
                ),
                retirement_required=bool(
                    retirement_required or worker_generation is not None
                ),
            )
        if isinstance(request, _QueuedCharacterClaimRequest):
            worker = self._current_worker
            return TtsCharacterClaimFailure(
                request_id=request.request_id,
                code=code,
                message=message,
                stage=stage,
                reason=reason,
                worker_generation=(
                    worker.generation
                    if worker is not None
                    and self._matches_worker_identity(worker)
                    else request.dispatched_generation
                ),
                runtime_generation=request.runtime_generation,
                character_session_id=request.character_session_id,
                retirement_required=(
                    True if retirement_required is None else retirement_required
                ),
            )
        if isinstance(request, _QueuedPrepareVoiceRequest):
            logger.info(
                "Prepared voice failed (request_id=%s, code=%s)",
                request.request_id,
                code,
            )
            return TtsPrepareFailure(
                request_id=request.request_id,
                code=code,
                message=message,
                stage=stage,
                reason=reason,
            )
        return TtsFailure(
            request_id=request.request_id,
            code=code,
            message=message,
            timing=self._complete_timing(request),
            accepted_request=(
                self._accepted_request_identity(request)
                if request.reservation_key is not None and request.acceptance_order > 0
                else None
            ),
            submission_token=request.submission_token,
            stage=stage,
            reason=reason,
        )

    def _emit_claimed_failure(
        self,
        request: _QueuedRequest,
        failure: object,
        *,
        _deferred_delivery: bool = False,
    ) -> None:
        if not _deferred_delivery and self._defer_during_acceptance(
            partial(
                self._emit_claimed_failure,
                request,
                failure,
                _deferred_delivery=True,
            )
        ):
            return
        request.notification_state = _NotificationState.EMITTING
        try:
            if isinstance(request, _QueuedPreloadRequest):
                if not isinstance(failure, TtsPreloadFailure):
                    raise TypeError("preload failure notification type mismatch")
                self._terminalize_unallocated_preload_before_notification(request)
                self._record_preload_failure(failure)
                self.preload_failed.emit(failure)
            elif isinstance(request, _QueuedCharacterClaimRequest):
                if not isinstance(failure, TtsCharacterClaimFailure):
                    raise TypeError("character claim failure notification type mismatch")
                self.character_claim_failed.emit(failure)
            elif isinstance(request, _QueuedPrepareVoiceRequest):
                if not isinstance(failure, TtsPrepareFailure):
                    raise TypeError("prepare failure notification type mismatch")
                self.prepare_failed.emit(failure)
            else:
                if not isinstance(failure, TtsFailure):
                    raise TypeError("generation failure notification type mismatch")
                self.generation_failed.emit(failure)
        finally:
            request.notification_state = _NotificationState.EMITTED
            self._settle_request(request)

    def _prepared_request_expired(self, request):
        worker=self._current_worker
        return (self._prepared_startup and worker is not None and worker.request_deadline is not None
                and worker.request_deadline[0]==request.request_id
                and time.monotonic()>=worker.request_deadline[1])

    def _claim_terminal(self, request: _QueuedRequest, kind: str) -> bool:
        if request.terminal_kind is not None:
            return False
        if kind=='succeeded' and self._prepared_request_expired(request):
            self._on_generation_timeout(self._current_worker)
            return False
        request.terminal_kind = kind
        request.lifecycle = _RequestLifecycle.TERMINAL
        authority = request.legacy_start_authority
        if authority is not None:
            authority.close()
        return True

    def _emit_generation_cancelled(
        self,
        request: _QueuedGenerationRequest,
        cancellation: TtsCancellation,
    ) -> None:
        if not self._claim_terminal(request, "cancelled"):
            return
        self._emit_claimed_generation_cancelled(request, cancellation)

    def _emit_claimed_generation_cancelled(
        self,
        request: _QueuedGenerationRequest,
        cancellation: TtsCancellation,
        *,
        _deferred_delivery: bool = False,
    ) -> None:
        if not _deferred_delivery and self._defer_during_acceptance(
            partial(
                self._emit_claimed_generation_cancelled,
                request,
                cancellation,
                _deferred_delivery=True,
            )
        ):
            return
        request.notification_state = _NotificationState.EMITTING
        try:
            self.generation_cancelled.emit(cancellation)
        finally:
            request.notification_state = _NotificationState.EMITTED
            self._settle_request(request)

    def _emit_preload_cancelled(
        self,
        request: _QueuedPreloadRequest,
        cancellation: TtsPreloadCancellation,
    ) -> None:
        if request.terminal_kind is None:
            self._initialize_preload_physical_ownership(request)
        if not self._claim_terminal(request, "cancelled"):
            return
        self._emit_claimed_preload_cancelled(request, cancellation)

    def _emit_claimed_preload_cancelled(
        self,
        request: _QueuedPreloadRequest,
        cancellation: TtsPreloadCancellation,
    ) -> None:
        self._terminalize_unallocated_preload_before_notification(request)
        request.notification_state = _NotificationState.EMITTING
        try:
            self.preload_cancelled.emit(cancellation)
        finally:
            request.notification_state = _NotificationState.EMITTED
            self._settle_request(request)

    def _emit_claimed_prepare_cancelled(
        self,
        request: _QueuedPrepareVoiceRequest,
        cancellation: TtsPrepareCancellation,
    ) -> None:
        request.notification_state = _NotificationState.EMITTING
        try:
            self.prepare_cancelled.emit(cancellation)
        finally:
            request.notification_state = _NotificationState.EMITTED
            self._settle_request(request)

    def _emit_claimed_character_claim_cancelled(
        self,
        request: _QueuedCharacterClaimRequest,
        cancellation: TtsCharacterClaimCancellation,
    ) -> None:
        request.notification_state = _NotificationState.EMITTING
        try:
            self.character_claim_cancelled.emit(cancellation)
        finally:
            request.notification_state = _NotificationState.EMITTED
            self._settle_request(request)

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

    def _enter_generation_transition(
        self,
        worker: _WorkerGenerationRecord,
        *,
        failure_code: str | None = None,
        failure_message: str | None = None,
        freeze_failure_membership: bool = False,
        acquire_initiator: bool = False,
    ) -> _WorkerGenerationTransition | None:
        """Close assignment and freeze cohorts without invoking callbacks."""

        if (failure_code is None) != (failure_message is None):
            raise ValueError("failure code and message must be provided together")
        if worker.authoritatively_finalized:
            return None
        transition = self._generation_transition
        if transition is None:
            gate = self._product_speech_start_gate
            process_was_running = (
                worker.process.state() != QProcess.ProcessState.NotRunning
            )
            with gate.lock if gate is not None else nullcontext():
                self._source_generation += 1
                if gate is not None:
                    gate.revoke_realization()
                worker.lifecycle = _WorkerLifecycle.RETIRING
            transition = _WorkerGenerationTransition(
                worker=worker,
                lifecycle_owner=worker.lifecycle_owner,
                reason="worker_retirement",
            )
            self._generation_transition = transition

            # Membership is fixed from exact ownership facts at transition
            # entry. External callbacks may accept replacement work, but they
            # can never add it to this old-generation tuple.
            self._freeze_retirement_cohort(transition)
            if freeze_failure_membership:
                self._freeze_failure_membership(transition)
            if failure_code is not None and failure_message is not None:
                self._freeze_failure_cohort(
                    transition,
                    failure_code,
                    failure_message,
                )
            if acquire_initiator:
                transition.initiator_depth += 1

            if not acquire_initiator and (
                transition.finalizer_active
                or transition.process_finalized
                or (
                    process_was_running
                    and transition.process.state()
                    == QProcess.ProcessState.NotRunning
                )
            ):
                return None
            return transition
        if transition.worker is worker:
            if freeze_failure_membership:
                self._freeze_failure_membership(transition)
            if (
                failure_code is not None
                and failure_message is not None
                and transition.failure_code is None
            ):
                self._freeze_failure_cohort(
                    transition,
                    failure_code,
                    failure_message,
                )
            if acquire_initiator:
                transition.initiator_depth += 1
            return transition
        return None

    def _try_complete_generation_transition(
        self,
        transition: _WorkerGenerationTransition,
    ) -> None:
        if self._generation_transition is not transition:
            return
        generation_requests = tuple(
            request
            for request in self._accepted_requests.values()
            if request.dispatched_generation == transition.generation
        )
        if (
            transition.initiator_depth != 0
            or transition.finalizer_active
            or transition.worker.start_handoff_in_flight
            or not transition.process_finalized
            or not transition.residual_processing_complete
            or transition.process.state() != QProcess.ProcessState.NotRunning
            or any(
                not self._request_terminal_work_complete(request)
                for request in generation_requests
            )
            or (
                transition.retirement_batch is not None
                and transition.retirement_batch.in_progress
            )
        ):
            return
        if transition.kill_timer is not None:
            transition.kill_timer.stop()
            transition.kill_timer.deleteLater()
            transition.kill_timer = None
        self._dispose_worker_timers(transition.worker)
        transition.worker.lifecycle = _WorkerLifecycle.RETIRED
        self._mark_preload_generation_physically_settled(transition.generation)
        # The exact owner remains attached through logical terminality and is
        # released only at authoritative physical retirement.
        transition.worker.lifecycle_owner = None
        # This exact record owns the monotonic callback-death fact. Publish it
        # before reclaiming the live transition so a reentrant late callback
        # cannot recreate retirement or forced-stop state.
        transition.worker.authoritatively_finalized = True
        self._generation_transition = None
        runtime_loss_event = transition.runtime_loss
        retirement = self._runtime_retirement
        retirement_event = None
        if (
            retirement is not None
            and retirement.worker_generation == transition.generation
        ):
            self._runtime_retirement = None
            retirement_event = TtsRuntimeRetired(
                worker_generation=retirement.worker_generation,
                character_session_id=retirement.character_session_id,
                reason=retirement.reason,
            )
        if retirement_event is not None:
            # One finalized generation has one successful physical completion,
            # even if a competing failure path also recorded a loss.
            runtime_loss_event = None
        elif runtime_loss_event is None and transition.lifecycle_owner is not None:
            # FailedToStart has no QProcess.finished callback. The frozen
            # lifecycle owner is the last exact source of the Session/Runtime
            # identity before this finalized transition is reclaimed.
            owner = transition.lifecycle_owner
            runtime_loss_event = TtsRuntimeLost(
                worker_generation=transition.generation,
                runtime_generation=owner.runtime_generation,
                character_session_id=owner.character_session_id,
                reason=transition.failure_code or transition.reason or "worker_lost",
            )
        if runtime_loss_event is not None or retirement_event is not None:
            with self._lifecycle_notification_barrier():
                if runtime_loss_event is not None:
                    self.runtime_lost.emit(runtime_loss_event)
                if retirement_event is not None:
                    self.runtime_retired.emit(retirement_event)
        else:
            self._maybe_finish_shutdown()
        # Signal delivery is synchronous, but callbacks may re-enter shutdown.
        # Dispatch only after every lifecycle owner had the opportunity to
        # consume the correlated physical completion.
        if self._accepts_new_requests and not self._closing and self._queue:
            self._dispatch_next()

    @contextmanager
    def _lifecycle_notification_barrier(self) -> Iterator[None]:
        """Defer shutdown readiness through nested lifecycle notifications."""

        self._lifecycle_notification_depth += 1
        try:
            yield
        finally:
            self._lifecycle_notification_depth -= 1
            if self._lifecycle_notification_depth == 0:
                # Re-read every completion predicate after the outermost
                # synchronous delivery, including state changed by listeners.
                self._maybe_finish_shutdown()

    @staticmethod
    def _stop_worker_timers(worker: _WorkerGenerationRecord) -> None:
        for timer in (
            worker.start_timer,
            worker.request_timer,
            worker.shutdown_timer,
            worker.forced_stop_timer,
        ):
            if timer is not None:
                timer.stop()

    def _dispose_worker_timers(self, worker: _WorkerGenerationRecord) -> None:
        for attribute in (
            "start_timer",
            "request_timer",
            "shutdown_timer",
            "forced_stop_timer",
        ):
            timer = getattr(worker, attribute)
            if timer is not None:
                timer.stop()
                timer.deleteLater()
                setattr(worker, attribute, None)

    def _begin_forced_stop(
        self,
        transition: _WorkerGenerationTransition | None = None,
    ) -> None:
        if transition is None:
            worker = self._current_worker
            if worker is None:
                self._maybe_finish_shutdown()
                return
            transition = self._enter_generation_transition(worker)
            if transition is not None:
                transition.reason = "forced_stop"
                self._invalidate_prepared_voice_binding("worker became unusable")
        if (
            transition is None
            or transition.worker.authoritatively_finalized
            or self._generation_transition is not transition
        ):
            return

        # Own the stop before the committed start barrier can defer it. The
        # resolving handoff will re-drive this exact transition once it knows
        # whether process.start() actually made a physical process.
        transition.stop_required = True
        if (
            transition.worker.start_handoff_in_flight
            and transition.process.state() == QProcess.ProcessState.NotRunning
        ):
            return

        self._forced_stopping = True
        if transition.forced_stop_requested:
            return
        transition.forced_stop_requested = True
        process = transition.process
        if process.state() == QProcess.ProcessState.NotRunning:
            self._maybe_finish_shutdown()
            self._try_complete_generation_transition(transition)
            return
        if transition.kill_timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(
                lambda owned_transition=transition: self._kill_process(
                    owned_transition
                )
            )
            transition.kill_timer = timer
        transition.kill_timer.start(1_000)
        # Timer ownership is established before terminate(), which may deliver
        # process signals through a nested event loop on some Qt backends.
        process.terminate()

    def _kill_process(self, transition: _WorkerGenerationTransition) -> None:
        if self._generation_transition is not transition:
            return
        if transition.process.state() != QProcess.ProcessState.NotRunning:
            transition.process.kill()

    def _maybe_finish_shutdown(self) -> None:
        """Emit shutdown_finished only after every lifecycle owner is quiescent."""

        if (
            self._shutdown_finished_emitted
            or self._shutdown_completion_active
            or not self._shutdown_prerequisites_met()
        ):
            return

        self._shutdown_completion_active = True
        try:
            self._set_preload_state(TtsPreloadState.NOT_STARTED)
            # Claim completion before the external callback so reentry cannot
            # emit a second terminal notification.
            self._shutdown_finished_emitted = True
            self.quiescence_changed.emit()
            self.shutdown_finished.emit()
        finally:
            self._shutdown_completion_active = False
            # A nested Qt loop can consume the earlier wake while completion's
            # synchronous callback is still active. Publish its actual return.
            self.quiescence_changed.emit()

    def _shutdown_prerequisites_met(self) -> bool:
        """Return the physical TtsService boundary, excluding handed-off media."""

        if (
            not self._closing
            or (not self._qt_resource_destroyed(self._process)
                and self._process.state() != QProcess.ProcessState.NotRunning)
            or self._protocol_processing_depth != 0
            or self._lifecycle_notification_depth != 0
            or self._active is not None
            or self._queue
            or self._terminal_batches
            or self._accepted_requests
            or any(
                obligation.pending_facts
                or obligation.writer_active
                or obligation.awaiting_output_decision
                for obligation in self._output_obligations.values()
            )
            or self._generation_transition is not None
            or self._dispatching
            or self._dispatch_scheduled
            or self._forced_stopping
            or self._acceptance_notification_depth != 0
            or self._draining_post_acceptance_notifications
            or self._post_acceptance_notifications
        ):
            return False

        worker = self._current_worker
        if worker is None:
            return True
        return (
            not worker.start_handoff_in_flight
            and worker.lifecycle is _WorkerLifecycle.RETIRED
            and worker.authoritatively_finalized
            and not any(
                timer is not None and not self._qt_resource_destroyed(timer) and timer.isActive()
                for timer in (
                    worker.start_timer,
                    worker.request_timer,
                    worker.shutdown_timer,
                    worker.forced_stop_timer,
                )
            )
        )

    def _qt_resource_destroyed(self, native) -> bool:
        # Own explicit disposal began only after physical completion. Missing
        # Qt objects without that positive custody never prove quiescence.
        return (self._qt_dispose_started and any(owned is native for owned in self._qt_disposal_resources)
                and isinstance(native, QObject) and not isValid(native))

    def _record_preload_failure(self, failure: TtsPreloadFailure) -> None:
        self._last_preload_failure = failure
        self._set_preload_state(TtsPreloadState.FAILED)

    def _emit_worker_preload_failure(
        self,
        worker: _WorkerGenerationRecord,
        request_id: str,
        code: str,
        message: str,
    ) -> None:
        failure = TtsPreloadFailure(
            request_id=request_id,
            code=code,
            message=message,
        )
        worker.readiness_state = TtsPreloadState.FAILED
        if (
            self._preload_request_id == request_id
            and self._preload_state == TtsPreloadState.READY
        ):
            self._record_preload_failure(failure)
        self.preload_failed.emit(failure)

    def _set_preload_state(self, state: TtsPreloadState) -> None:
        if self._preload_state == state:
            return
        self._preload_state = state
        self.preload_state_changed.emit(state)
