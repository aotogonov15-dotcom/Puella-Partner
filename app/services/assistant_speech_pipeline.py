"""Correlated sentence-level speech for streamed assistant replies."""

from __future__ import annotations

from collections import OrderedDict, deque
from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from inspect import Parameter, signature
import logging
from pathlib import Path
from time import perf_counter
from types import MappingProxyType
from typing import Any, Callable, Mapping
from uuid import uuid4

from PySide6.QtCore import QObject, Signal

from app.models.character_activation import ActivationId
from app.models.product_speech_start import SpeechStartProvenance
from app.models.chat_timing import log_chat_timing
from app.services.activation_owned_chat import (
    ActivationOwnedChatRequest,
    ActivationOwnedChatRequestRegistry,
)
from app.services.audio_playback_queue import (
    AudioPlaybackQueue,
    PlaybackQueueReleased,
    PlaybackQueueStarted,
    PlaybackQueueTerminal,
)
from app.services.quiescence import QuiescenceTracker, tracks_quiescence
from app.services.character_activation_coordinator import ActivationAttempt
from app.services.speech_playback_ownership import (
    AudioArtifactOwnership,
    SpeechInteractionOwnership,
    SpeechRequestOwnership,
)
from app.services.streaming_text_chunker import StreamingTextChunker, TextChunk
from app.services.tts_service import (
    ActivationOwnedTtsRequestContext,
    TtsCancellation,
    TtsAcceptedRequestIdentity,
    TtsFailure,
    TtsGenerationRequestAccepted,
    TtsGenerationResult,
    TtsService,
    TtsOutputCleanupReceipt,
    TtsOutputCleanupState,
    TtsSubmissionToken,
)


DEFAULT_AHEAD_CHUNKS = 2
DEFAULT_BACKLOG_CHUNKS = 64
DEFAULT_BACKLOG_CHARS = 4_096
DEFAULT_INTERACTION_CHARS = 16_384
DEFAULT_INTERACTION_CHUNKS = 256

logger = logging.getLogger(__name__)


class SpeechCleanupPending(RuntimeError):
    """Exact Speech cancellation is waiting for owned physical progress."""


class SpeechInteractionStatus(Enum):
    ACTIVE = "active"
    FAILED = "failed"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    TEXT_ONLY = "text_only"


class SpeechChunkStatus(Enum):
    BACKLOG = "backlog"
    GENERATING = "generating"
    READY = "ready"
    QUEUED = "queued"
    PLAYING = "playing"
    CONSUMED = "consumed"
    SILENT = "silent"
    CANCELLED = "cancelled"
    DISCARDED = "discarded"
    FAILED = "failed"


@dataclass(frozen=True)
class VoiceSnapshot:
    """The voice configuration fixed at interaction start."""

    reference_audio: Path
    settings: Mapping[str, Any]

    @classmethod
    def create(
        cls,
        reference_audio: Path | str,
        settings: Mapping[str, Any] | None = None,
    ) -> VoiceSnapshot:
        copied_settings = deepcopy(dict(settings or {}))
        return cls(
            Path(reference_audio).expanduser().resolve(strict=False),
            MappingProxyType(copied_settings),
        )


@dataclass(frozen=True)
class SpeechFailure:
    interaction_id: str
    code: str
    message: str
    chunk_index: int | None = None


@dataclass(frozen=True)
class SpeechPlaybackStarted:
    interaction_id: str
    chunk_index: int
    request_id: str
    output_path: Path


@dataclass(frozen=True)
class SpeechInteractionMetrics:
    """Stable terminal and user-facing playback timing for one interaction."""

    interaction_id: str
    status: SpeechInteractionStatus
    terminal_reason: str | None
    user_submitted_at: float | None
    first_playback_started_at: float | None
    user_submit_to_first_playback_ms: float | None
    final_playback_completed_at: float | None


@dataclass(frozen=True)
class SpeechChunkSnapshot:
    """Stable correlation data suitable for a future history/retention layer."""

    interaction_id: str
    chunk_index: int
    raw_text: str
    speech_text: str | None
    status: SpeechChunkStatus
    request_id: str | None
    output_path: Path | None
    reservation_key: str | None
    playback_item_id: str | None
    activation_id: ActivationId | None
    speech_request_id: str | None


@dataclass
class _SpeechChunkRecord:
    interaction_id: str
    chunk_index: int
    raw_text: str
    speech_text: str | None
    status: SpeechChunkStatus
    speech_request_id: str | None = None
    speech_ownership: SpeechRequestOwnership | None = None
    submission_token: TtsSubmissionToken | None = None
    request_id: str | None = None
    accepted_request: TtsAcceptedRequestIdentity | None = None
    # False means the exact correlation indexes are prepared but generate()
    # has not been entered.  Together with submission_resolved this
    # distinguishes PREPARED/NOT_SENT, SENT, and RESOLVED without a parallel
    # submission state machine.
    submission_started: bool = False
    submission_resolved: bool = False
    generation_terminal_observed: bool = False
    output_path: Path | None = None
    reservation_key: str | None = None
    playback_item_id: str | None = None
    artifact_ownership: AudioArtifactOwnership | None = None
    output_released: bool = False
    outstanding_accounted: bool = False
    enqueue_reservation: _EnqueueReservation | None = field(
        default=None,
        repr=False,
    )

    def snapshot(self) -> SpeechChunkSnapshot:
        return SpeechChunkSnapshot(
            interaction_id=self.interaction_id,
            chunk_index=self.chunk_index,
            raw_text=self.raw_text,
            speech_text=self.speech_text,
            status=self.status,
            request_id=self.request_id,
            output_path=self.output_path,
            reservation_key=self.reservation_key,
            playback_item_id=self.playback_item_id,
            activation_id=(
                self.speech_ownership.activation_id
                if self.speech_ownership is not None
                else None
            ),
            speech_request_id=self.speech_request_id,
        )


@dataclass
class _Interaction:
    interaction_id: str
    ownership: SpeechInteractionOwnership | None
    voice: VoiceSnapshot | None
    chunker: StreamingTextChunker
    start_provenance: SpeechStartProvenance | None = None
    status: SpeechInteractionStatus = SpeechInteractionStatus.ACTIVE
    chunks: list[_SpeechChunkRecord] = field(default_factory=list)
    backlog: deque[_SpeechChunkRecord] = field(default_factory=deque)
    outstanding_speech_chunks: int = 0
    outstanding_speech_chars: int = 0
    raw_parts: list[str] = field(default_factory=list)
    raw_chars: int = 0
    stream_finished: bool = False
    next_playback_index: int = 0
    terminal_reason: str | None = None
    user_submitted_at: float | None = None
    first_playback_started_at: float | None = None
    user_submit_to_first_playback_ms: float | None = None
    last_playback_completed_at: float | None = None
    final_playback_completed_at: float | None = None
    cancellation: _CancellationOperation | None = field(default=None, repr=False)


@dataclass(frozen=True)
class _EnqueueReservation:
    """Immutable right to hand one exact generated artifact to playback."""

    interaction: _Interaction
    record: _SpeechChunkRecord
    interaction_id: str
    chunk_index: int
    speech_request_id: str | None
    request_id: str
    accepted_request: TtsAcceptedRequestIdentity | None
    output_path: Path
    reservation_key: str | None
    artifact_ownership: AudioArtifactOwnership | None
    playback_item_id: str


@dataclass
class _CancellationOperation:
    operation_id: int
    interaction_id: str
    request_ids: tuple[str, ...]
    playback_item_ids: tuple[str, ...]
    ready_outputs: deque[tuple[str, str, TtsAcceptedRequestIdentity | None]]
    status: SpeechInteractionStatus
    code: str
    message: str
    chunk_index: int | None
    notify: bool
    pending_cancelled: bool = False
    playback_cancelled: bool = False
    logical_complete: bool = False
    terminal_logged: bool = False
    failure_emitted: bool = False
    in_flight: bool = False
    work_revision: int = 0
    output_receipts: dict[TtsAcceptedRequestIdentity, TtsOutputCleanupReceipt] = field(
        default_factory=dict
    )


class AssistantSpeechPipeline(QObject):
    """Bridge raw text deltas to bounded, ordered TTS playback."""

    speech_failed = Signal(object)
    chunk_playback_started = Signal(object)
    interaction_completed = Signal(str)
    quiescence_changed = Signal()
    activation_cleanup_progress = Signal(object)

    def __init__(
        self,
        tts_service: TtsService,
        playback_queue: AudioPlaybackQueue,
        *,
        ahead_chunks: int = DEFAULT_AHEAD_CHUNKS,
        backlog_chunks: int = DEFAULT_BACKLOG_CHUNKS,
        backlog_chars: int = DEFAULT_BACKLOG_CHARS,
        interaction_chars: int = DEFAULT_INTERACTION_CHARS,
        interaction_chunks: int = DEFAULT_INTERACTION_CHUNKS,
        timer: Callable[[], float] = perf_counter,
        activation_authorized: Callable[[ActivationAttempt], bool] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        for name, value in (
            ("ahead_chunks", ahead_chunks),
            ("backlog_chunks", backlog_chunks),
            ("backlog_chars", backlog_chars),
            ("interaction_chars", interaction_chars),
            ("interaction_chunks", interaction_chunks),
        ):
            if value < 1:
                raise ValueError(f"{name} must be positive")

        self._tts_service = tts_service
        self._playback_queue = playback_queue
        self._ahead_chunks = ahead_chunks
        self._backlog_chunks = backlog_chunks
        self._backlog_chars = backlog_chars
        self._interaction_chars = interaction_chars
        self._interaction_chunks = interaction_chunks
        self._timer = timer
        self._activation_authorized = activation_authorized
        self._product_start_gate = None
        self._current_interaction_id: str | None = None
        self._interactions: dict[str, _Interaction] = {}
        # ``_requests`` is the bounded compatibility/diagnostic view. Runtime
        # correlation uses ``_live_requests`` exclusively.
        self._requests: dict[str, _SpeechChunkRecord] = {}
        self._live_requests: dict[str, _SpeechChunkRecord] = {}
        self._submissions: dict[TtsSubmissionToken, _SpeechChunkRecord] = {}
        # Exact, bounded tombstones distinguish this pipeline's delayed
        # terminal callback from another pipeline sharing the same service.
        self._retired_submissions: OrderedDict[TtsSubmissionToken, None] = (
            OrderedDict()
        )
        self._retired_submission_limit = 256
        self._retired_request_identities: OrderedDict[
            TtsAcceptedRequestIdentity, None
        ] = OrderedDict()
        self._cleaned_output_identities: OrderedDict[
            TtsAcceptedRequestIdentity, None
        ] = OrderedDict()
        self._playback_items: dict[str, _SpeechChunkRecord] = {}
        self._speech_requests: dict[str, _SpeechChunkRecord] = {}
        self._physical_tts_requests: set[TtsAcceptedRequestIdentity] = set()
        self._interaction_history: OrderedDict[
            str, tuple[SpeechInteractionMetrics, tuple[SpeechChunkSnapshot, ...]]
        ] = OrderedDict()
        self._interaction_history_limit = 256
        self._begin_generation = 0
        self._latest_eligible_begin_generation = 0
        self._cancellation_generation = 0
        self._closing = False
        self._accepts_new_interactions = True
        self._quiescence = QuiescenceTracker(
            self.is_quiescent,
            self.quiescence_changed,
        )

        tts_service.generation_succeeded.connect(self._on_generation_succeeded)
        tts_service.generation_failed.connect(self._on_generation_failed)
        tts_service.generation_cancelled.connect(self._on_generation_cancelled)
        submission_signal = getattr(
            tts_service,
            "generation_submission_accepted",
            None,
        )
        self._uses_submission_binding = submission_signal is not None
        if submission_signal is not None:
            submission_signal.connect(self._on_generation_submission_accepted)
        else:
            accepted_signal = getattr(tts_service, "generation_request_accepted", None)
            if accepted_signal is not None:
                accepted_signal.connect(self._on_generation_request_accepted)
        tts_service.request_physically_completed.connect(
            self._on_request_physically_completed
        )
        playback_queue.item_started.connect(self._on_playback_started)
        playback_queue.item_released.connect(self._on_playback_released)
        playback_queue.item_terminal.connect(self._on_playback_terminal)

    @property
    def current_interaction_id(self) -> str | None:
        return self._current_interaction_id

    @property
    def accepts_new_interactions(self) -> bool:
        return self._accepts_new_interactions

    @property
    def live_interaction_count(self) -> int:
        return sum(
            interaction_id not in self._interaction_history
            for interaction_id in self._interactions
        )

    @property
    def live_request_index_count(self) -> int:
        return len(self._live_requests)

    @property
    def live_submission_index_count(self) -> int:
        return len(self._submissions)

    @property
    def retired_submission_count(self) -> int:
        return len(self._retired_submissions)

    @property
    def retired_submission_limit(self) -> int:
        return self._retired_submission_limit

    @property
    def retired_request_identity_count(self) -> int:
        return len(self._retired_request_identities)

    @property
    def cleaned_output_identity_count(self) -> int:
        return len(self._cleaned_output_identities)

    @property
    def live_playback_index_count(self) -> int:
        return len(self._playback_items)

    @property
    def interaction_history_count(self) -> int:
        return len(self._interaction_history)

    @property
    def interaction_history_limit(self) -> int:
        return self._interaction_history_limit

    def is_quiescent(self) -> bool:
        """Whether shutdown admission is closed and all pipeline work settled."""

        tracker = getattr(self, "_quiescence", None)
        return (
            not self._accepts_new_interactions
            and (tracker is None or not tracker.activity_in_progress)
            and not any(
                interaction.status is SpeechInteractionStatus.ACTIVE
                or interaction.cancellation is not None
                for interaction in self._interactions.values()
            )
            and not self._physical_tts_requests
            and not any(
                not record.output_released
                for record in self._playback_items.values()
            )
        )

    def close_admission(self) -> None:
        """Close normal begin/feed/refill admission without emitting signals."""

        gate = self._product_start_gate
        if gate is not None:
            with gate.lock:
                self._close_admission_unlocked()
            return
        self._close_admission_unlocked()

    def _close_admission_unlocked(self) -> None:
        if not self._accepts_new_interactions:
            return
        self._accepts_new_interactions = False
        self._begin_generation += 1
        self._latest_eligible_begin_generation = self._begin_generation

    @tracks_quiescence
    def shutdown(self) -> None:
        """Close new-work admission and cancel live pipeline responsibilities."""

        # Commit admission closure and invalidate every in-progress begin before
        # cancellation crosses an external callback boundary.
        gate = self._product_start_gate
        if gate is not None:
            with gate.lock:
                self._closing = True
                self._close_admission_unlocked()
        else:
            self._closing = True
            self._close_admission_unlocked()
        active = tuple(
            interaction
            for interaction in self._interactions.values()
            if interaction.status is SpeechInteractionStatus.ACTIVE
            or interaction.cancellation is not None
        )
        for interaction in active:
            if interaction.cancellation is not None:
                if not interaction.cancellation.in_flight:
                    self._resume_cancellation(interaction)
            else:
                self._stop_interaction(
                    interaction,
                    SpeechInteractionStatus.CANCELLED,
                    "pipeline_shutting_down",
                    "音声pipelineは終了処理中です。",
                    notify=False,
                )

    def interaction_status(
        self, interaction_id: str
    ) -> SpeechInteractionStatus | None:
        interaction = self._interactions.get(interaction_id)
        if interaction is not None:
            return interaction.status
        historical = self._interaction_history.get(interaction_id)
        return historical[0].status if historical is not None else None

    def owns_interaction(self, interaction_id: str, request: ActivationOwnedChatRequest) -> bool:
        """Recover an exact successful begin after its caller return was lost."""
        interaction = self._interactions.get(interaction_id)
        return (interaction is not None and interaction.ownership is not None
                and interaction.ownership.chat_request is request)

    def cancellation_pending_for(self, request: ActivationOwnedChatRequest) -> bool:
        """Read exact retained cleanup, independently of Chat record retirement."""
        interaction = self._interactions.get(request.request_id)
        return bool(self.owns_interaction(request.request_id, request)
                    and interaction.cancellation is not None)

    def interaction_metrics(
        self, interaction_id: str
    ) -> SpeechInteractionMetrics | None:
        interaction = self._interactions.get(interaction_id)
        if interaction is None:
            historical = self._interaction_history.get(interaction_id)
            return historical[0] if historical is not None else None
        return SpeechInteractionMetrics(
            interaction_id=interaction.interaction_id,
            status=interaction.status,
            terminal_reason=interaction.terminal_reason,
            user_submitted_at=interaction.user_submitted_at,
            first_playback_started_at=interaction.first_playback_started_at,
            user_submit_to_first_playback_ms=(
                interaction.user_submit_to_first_playback_ms
            ),
            final_playback_completed_at=interaction.final_playback_completed_at,
        )

    def chunks_for_interaction(
        self, interaction_id: str
    ) -> tuple[SpeechChunkSnapshot, ...]:
        interaction = self._interactions.get(interaction_id)
        if interaction is None:
            historical = self._interaction_history.get(interaction_id)
            return historical[1] if historical is not None else ()
        return tuple(chunk.snapshot() for chunk in interaction.chunks)

    def begin_interaction(
        self,
        interaction_id: str,
        *,
        chat_request: ActivationOwnedChatRequest,
        reference_audio: Path | str,
        settings: Mapping[str, Any] | None = None,
        user_submitted_at: float | None = None,
    ) -> bool:
        """Start product Speech for one exact Chat request and activation."""

        if not isinstance(chat_request, ActivationOwnedChatRequest):
            return False
        return self._begin_interaction(
            interaction_id,
            ownership=SpeechInteractionOwnership(chat_request),
            reference_audio=reference_audio,
            settings=settings,
            user_submitted_at=user_submitted_at,
        )

    def _begin_legacy_interaction(
        self,
        interaction_id: str,
        *,
        reference_audio: Path | str,
        settings: Mapping[str, Any] | None = None,
        user_submitted_at: float | None = None,
    ) -> bool:
        """Explicit compatibility entry for non-product Speech test harnesses."""

        if self._activation_authorized is not None:
            return False
        return self._begin_interaction(
            interaction_id,
            ownership=None,
            reference_audio=reference_audio,
            settings=settings,
            user_submitted_at=user_submitted_at,
        )

    @tracks_quiescence
    def _begin_interaction(
        self,
        interaction_id: str,
        *,
        ownership: SpeechInteractionOwnership | None,
        reference_audio: Path | str,
        settings: Mapping[str, Any] | None = None,
        user_submitted_at: float | None = None,
    ) -> bool:
        if self._closing or not self._accepts_new_interactions:
            return False
        if not interaction_id:
            raise ValueError("interaction_id must not be empty")
        if interaction_id in self._interactions:
            raise ValueError("interaction_id is already registered")
        if (
            ownership is not None
            and (
                ownership.interaction_id != interaction_id
                or not self._ownership_has_internal_activation_authority(ownership)
            )
        ):
            return False
        registry = ownership.chat_request._owning_registry if ownership is not None else None
        if ownership is not None and type(registry) is not ActivationOwnedChatRequestRegistry:
            return False

        product_gate = (
            getattr(registry._coordinator, "speech_start_gate", None)
            if registry is not None
            else None
        )
        if product_gate is not None:
            bound_gate = self._product_start_gate
            if bound_gate is not None and bound_gate is not product_gate:
                return False
            self._product_start_gate = product_gate

        # Establish request-local ordering before any callback-capable
        # authorization or settings-copy boundary. A nested newer begin (or
        # shutdown) permanently makes this operation stale.
        self._begin_generation += 1
        begin_generation = self._begin_generation
        if ownership is not None and not registry.is_authoritative(ownership.chat_request):
            return False
        if (
            ownership is not None
            and not self._ownership_has_activation_authority(ownership)
        ):
            return False
        if not self._claim_begin_eligibility(
            interaction_id,
            ownership,
            begin_generation,
        ):
            return False

        gate = (
            getattr(registry._coordinator, "speech_start_gate", None)
            if registry is not None
            else None
        )
        expected_readiness_revision = (
            gate.snapshot_for_draft(ownership.activation)
            if gate is not None and ownership is not None
            else None
        )

        voice = VoiceSnapshot.create(reference_audio, settings)
        if not self._begin_is_eligible(
            interaction_id,
            ownership,
            begin_generation,
        ):
            return False

        previous_id = self._current_interaction_id
        if previous_id is not None and previous_id != interaction_id:
            previous = self._interactions.get(previous_id)
            if previous is not None and previous.status is SpeechInteractionStatus.ACTIVE:
                self._stop_interaction(
                    previous,
                    SpeechInteractionStatus.CANCELLED,
                    "superseded",
                    "新しいinteractionが開始されました。",
                    notify=False,
                )

        # begin_interaction() can synchronously re-enter while the previous
        # interaction is notifying cancellation.  Only the newest accepted
        # begin operation may commit current state.
        if not self._begin_is_eligible(
            interaction_id,
            ownership,
            begin_generation,
        ):
            return False
        if (
            ownership is not None
            and not self._ownership_has_activation_authority(ownership)
        ):
            return False
        if not self._begin_is_eligible(
            interaction_id,
            ownership,
            begin_generation,
        ):
            return False

        interaction = _Interaction(
            interaction_id=interaction_id,
            ownership=ownership,
            voice=voice,
            chunker=StreamingTextChunker(),
            user_submitted_at=user_submitted_at,
        )
        if ownership is not None:
            request = ownership.chat_request

            def prepare_start() -> bool:
                # Readiness and policy checks may synchronously release Chat.
                return self._begin_is_eligible(
                    interaction_id, ownership, begin_generation
                )

            def commit_start() -> bool:
                # The registry lock spans this pure state commit. These reads
                # cannot call out or re-enter before Speech owns its lifecycle.
                if (
                    self._closing
                    or not self._accepts_new_interactions
                    or begin_generation != self._latest_eligible_begin_generation
                    or interaction_id in self._interactions
                ):
                    return False
                provenance = (
                    gate.start_provenance_locked(
                        ownership.activation, expected_readiness_revision
                    )
                    if gate is not None
                    else None
                )
                if gate is not None and provenance is None:
                    return False
                interaction.start_provenance = provenance
                self._interactions[interaction_id] = interaction
                self._current_interaction_id = interaction_id
                return True

            if not registry.commit_if_authoritative(
                request, prepare_start, commit_start,
                expected_readiness_revision,
            ):
                return False
        else:
            self._current_interaction_id = interaction_id
            self._interactions[interaction_id] = interaction
        log_chat_timing("speech_interaction_start", interaction_id=interaction_id)
        return True

    @tracks_quiescence
    def complete_text_only_interaction(
        self,
        interaction_id: str,
        *,
        reason: str,
        user_submitted_at: float | None = None,
    ) -> None:
        """Record a successful text reply for which speech was never started."""

        if self._closing or not self._accepts_new_interactions or not interaction_id:
            return
        existing = self._interactions.get(interaction_id)
        if existing is not None:
            if (
                existing.status is SpeechInteractionStatus.ACTIVE
                and existing.first_playback_started_at is None
            ):
                self._stop_interaction(
                    existing,
                    SpeechInteractionStatus.TEXT_ONLY,
                    reason,
                    "音声再生を開始せずテキスト応答として完了しました。",
                    notify=False,
                )
            return
        interaction = _Interaction(
            interaction_id=interaction_id,
            ownership=None,
            voice=None,
            chunker=StreamingTextChunker(),
            status=SpeechInteractionStatus.TEXT_ONLY,
            stream_finished=True,
            terminal_reason=reason,
            user_submitted_at=user_submitted_at,
        )
        self._interactions[interaction_id] = interaction
        log_chat_timing(
            "speech_interaction_terminal",
            interaction_id=interaction_id,
            outcome=SpeechInteractionStatus.TEXT_ONLY.value,
            code=reason,
        )
        self._try_reclaim_interaction(interaction)

    @tracks_quiescence
    def feed_delta(self, interaction_id: str, raw_delta: str) -> None:
        if not self._accepts_new_interactions:
            return
        interaction = self._active_current(interaction_id)
        if interaction is None or not raw_delta:
            return
        if interaction.raw_chars + len(raw_delta) > self._interaction_chars:
            self._fail_limit(
                interaction,
                "interaction_char_limit",
                "音声化する返答がinteraction文字数上限を超えました。",
            )
            return

        interaction.raw_parts.append(raw_delta)
        interaction.raw_chars += len(raw_delta)
        try:
            chunks = interaction.chunker.feed(raw_delta)
        except Exception as exc:
            logger.exception("Streaming text chunking failed")
            self._stop_interaction(
                interaction,
                SpeechInteractionStatus.FAILED,
                "chunking_failed",
                str(exc) or "音声用の文章分割に失敗しました。",
            )
            return
        self._accept_chunks(interaction, chunks)

    @tracks_quiescence
    def finish_interaction(self, interaction_id: str, final_reply: str) -> None:
        if not self._accepts_new_interactions:
            return
        interaction = self._active_current(interaction_id)
        if interaction is None or interaction.stream_finished:
            return
        interaction.stream_finished = True
        raw_reply = "".join(interaction.raw_parts)
        if raw_reply.strip() != final_reply.strip():
            logger.warning(
                "Assistant stream/final mismatch for interaction %s: raw=%d final=%d",
                interaction_id,
                len(raw_reply),
                len(final_reply),
            )
            log_chat_timing(
                "speech_stream_mismatch",
                interaction_id=interaction_id,
                raw_chars=len(raw_reply),
                final_chars=len(final_reply),
            )
            mismatch_status = (
                SpeechInteractionStatus.TEXT_ONLY
                if interaction.first_playback_started_at is None
                else SpeechInteractionStatus.CANCELLED
            )
            self._stop_interaction(
                interaction,
                mismatch_status,
                "stream_text_mismatch",
                "streamと最終応答が一致しないため未完了の音声を停止しました。",
                notify=False,
            )
            return
        try:
            chunks = interaction.chunker.finish()
        except Exception as exc:
            logger.exception("Final speech chunk flush failed")
            self._stop_interaction(
                interaction,
                SpeechInteractionStatus.FAILED,
                "chunking_failed",
                str(exc) or "音声用の文章分割に失敗しました。",
            )
            return
        self._accept_chunks(interaction, chunks)
        self._maybe_complete(interaction)

    @tracks_quiescence
    def abort_interaction(self, interaction_id: str, reason: str = "stream_error") -> None:
        interaction = self._interactions.get(interaction_id)
        if interaction is None or interaction.status is not SpeechInteractionStatus.ACTIVE:
            return
        self._stop_interaction(
            interaction,
            SpeechInteractionStatus.FAILED,
            reason,
            "streamが完了しなかったため音声を中断しました。",
            notify=False,
        )

    @tracks_quiescence
    def cancel_interaction(self, interaction_id: str) -> None:
        interaction = self._interactions.get(interaction_id)
        if interaction is None:
            return
        if interaction.cancellation is not None:
            if not interaction.cancellation.in_flight:
                self._resume_cancellation(interaction)
            return
        if interaction.status is not SpeechInteractionStatus.ACTIVE:
            return
        self._stop_interaction(
            interaction,
            SpeechInteractionStatus.CANCELLED,
            "cancelled",
            "音声interactionを取り消しました。",
            notify=False,
        )

    def fence_interactions(self, *, reason: str) -> None:
        """Freeze old exact Speech targets without service calls or signals.

        The caller can fence Conversation/Chat before driving cleanup. Speech
        keeps the cancellation operations independently of Chat registration;
        later begins are outside this snapshot, including callback reentry.
        """
        self._begin_generation += 1
        self._latest_eligible_begin_generation = self._begin_generation
        for interaction in tuple(self._interactions.values()):
            self._fence_interaction(
                interaction, SpeechInteractionStatus.CANCELLED, reason,
                "会話切替のため音声interactionを停止しました。", notify=False,
            )

    def fence_chat_interaction(self, request: ActivationOwnedChatRequest, *, reason: str) -> None:
        """Pure exact fence before callback-capable Input stop delivery."""
        interaction = self._interactions.get(request.request_id)
        if interaction is None or interaction.ownership is None or interaction.ownership.chat_request is not request:
            return
        self._fence_interaction(interaction, SpeechInteractionStatus.CANCELLED, reason,
                                "音声interactionを停止しました。", notify=False)

    @property
    def has_pending_cancellations(self) -> bool:
        return any(
            interaction.cancellation is not None
            for interaction in self._interactions.values()
        )

    @tracks_quiescence
    def drive_cancellations(self) -> bool:
        """Retry retained exact cleanup; never cancel a new active interaction."""
        for interaction in tuple(self._interactions.values()):
            operation = interaction.cancellation
            if operation is None or operation.in_flight:
                continue
            try:
                self._resume_cancellation(interaction)
            except Exception:
                # A failed handoff leaves the exact operation owned and pending.
                # Qt progress or shutdown can retry without new TTS execution.
                continue
        return not self.has_pending_cancellations

    @tracks_quiescence
    def invalidate_activation(
        self,
        activation_id: ActivationId,
        *,
        reason: str = "activation_superseded",
    ) -> tuple[str, ...]:
        """Cancel live speech for one activation after product admission closes."""

        targets = tuple(
            interaction
            for interaction in self._interactions.values()
            if (
                interaction.status is SpeechInteractionStatus.ACTIVE
                or interaction.cancellation is not None
            )
            and interaction.ownership is not None
            and interaction.ownership.activation_id == activation_id
        )
        for interaction in targets:
            if interaction.cancellation is not None:
                self._resume_cancellation(interaction)
            else:
                self._stop_interaction(
                    interaction,
                    SpeechInteractionStatus.CANCELLED,
                    reason,
                    "activation authorityを失ったため音声を停止しました。",
                    notify=False,
                )
        if any(
            record.accepted_request is not None
            and not record.generation_terminal_observed
            for interaction in targets
            for record in interaction.chunks
        ):
            raise SpeechCleanupPending("exact Speech generation result is still pending")
        if any(
            interaction.cancellation is not None
            and not interaction.cancellation.logical_complete
            for interaction in targets
        ):
            raise SpeechCleanupPending("exact Speech cleanup is still pending")
        return tuple(interaction.interaction_id for interaction in targets)

    @tracks_quiescence
    def invalidate_unauthorized_speech(self) -> tuple[str, ...]:
        """Settle active interactions whose captured activation lost authority."""

        activation_ids = tuple(
            dict.fromkeys(
                interaction.ownership.activation_id
                for interaction in self._interactions.values()
                if (
                    interaction.status is SpeechInteractionStatus.ACTIVE
                    or interaction.cancellation is not None
                )
                and interaction.ownership is not None
                and not self._ownership_has_activation_authority(
                    interaction.ownership
                )
            )
        )
        invalidated: list[str] = []
        for activation_id in activation_ids:
            invalidated.extend(self.invalidate_activation(activation_id))
        return tuple(invalidated)

    def _active_current(self, interaction_id: str) -> _Interaction | None:
        interaction = self._interactions.get(interaction_id)
        if (
            interaction is None
            or interaction_id != self._current_interaction_id
            or interaction.status is not SpeechInteractionStatus.ACTIVE
        ):
            return None
        if not self._interaction_has_activation_authority(interaction):
            self._stop_interaction(
                interaction,
                SpeechInteractionStatus.CANCELLED,
                "activation_superseded",
                "activation authorityを失ったため音声を停止しました。",
                notify=False,
            )
            return None
        return interaction

    def _ownership_has_activation_authority(
        self,
        ownership: SpeechInteractionOwnership,
    ) -> bool:
        if not self._ownership_has_internal_activation_authority(ownership):
            return False
        authorize = self._activation_authorized
        if authorize is None:
            return self._ownership_has_internal_activation_authority(ownership)
        try:
            authorized = bool(authorize(ownership.activation))
        except Exception:
            return False
        return authorized and self._ownership_has_internal_activation_authority(
            ownership
        )

    def _ownership_has_internal_activation_authority(
        self,
        ownership: SpeechInteractionOwnership,
    ) -> bool:
        return (
            ownership.activation_id == ownership.activation.activation_id
            and ownership.admission is ownership.activation.admission
            and ownership.admission.activation_id == ownership.activation_id
            and ownership.admission.is_open
            and ownership.interaction_id == ownership.chat_request.request_id
            and ownership.activation is ownership.chat_request.activation
            and ownership.activation.has_authority
            and ownership.activation.voice_authority.is_open
            and ownership.chat_request.conversation_speech_current()
        )

    def _interaction_has_activation_authority(
        self,
        interaction: _Interaction,
    ) -> bool:
        ownership = interaction.ownership
        return ownership is None or self._ownership_has_activation_authority(ownership)

    def _record_has_playback_authority(
        self,
        record: _SpeechChunkRecord,
    ) -> bool:
        if not self._record_has_internal_playback_authority(record):
            return False
        interaction = self._interactions.get(record.interaction_id)
        if interaction is None:
            return False
        ownership = interaction.ownership
        if (
            ownership is not None
            and not self._ownership_has_activation_authority(ownership)
        ):
            return False
        return self._record_has_internal_playback_authority(record)

    def _record_has_internal_playback_authority(
        self,
        record: _SpeechChunkRecord,
    ) -> bool:
        interaction = self._interactions.get(record.interaction_id)
        if (
            self._closing
            or not self._accepts_new_interactions
            or interaction is None
            or interaction.status is not SpeechInteractionStatus.ACTIVE
            or interaction.interaction_id != self._current_interaction_id
            or record.status
            not in {
                SpeechChunkStatus.GENERATING,
                SpeechChunkStatus.READY,
                SpeechChunkStatus.QUEUED,
                SpeechChunkStatus.PLAYING,
            }
            or (
                interaction.ownership is not None
                and not self._ownership_has_internal_activation_authority(
                    interaction.ownership
                )
            )
        ):
            return False
        speech_ownership = record.speech_ownership
        if speech_ownership is None:
            return True
        return (
            interaction.ownership is speech_ownership.interaction
            and record.speech_request_id == speech_ownership.speech_request_id
            and self._speech_requests.get(speech_ownership.speech_request_id) is record
        )

    def _begin_is_eligible(
        self,
        interaction_id: str,
        ownership: SpeechInteractionOwnership | None,
        begin_generation: int,
    ) -> bool:
        return (
            begin_generation == self._latest_eligible_begin_generation
            and not self._closing
            and self._accepts_new_interactions
            and interaction_id not in self._interactions
            and (
                ownership is None
                or (
                    ownership.interaction_id == interaction_id
                    and self._ownership_has_internal_activation_authority(ownership)
                )
            )
        )

    def _claim_begin_eligibility(
        self,
        interaction_id: str,
        ownership: SpeechInteractionOwnership | None,
        begin_generation: int,
    ) -> bool:
        if (
            self._closing
            or not self._accepts_new_interactions
            or interaction_id in self._interactions
            or begin_generation < self._latest_eligible_begin_generation
            or (
                ownership is not None
                and (
                    ownership.interaction_id != interaction_id
                    or not self._ownership_has_internal_activation_authority(
                        ownership
                    )
                )
            )
        ):
            return False
        self._latest_eligible_begin_generation = begin_generation
        return True

    def _accept_chunks(
        self, interaction: _Interaction, chunks: list[TextChunk]
    ) -> None:
        if interaction.status is not SpeechInteractionStatus.ACTIVE:
            return
        if self._speech_backlog_limit_exceeded(interaction):
            self._fail_limit(
                interaction,
                "speech_backlog_limit",
                "音声生成backlogの上限を超えました。",
            )
            return

        for chunk in chunks:
            if interaction.status is not SpeechInteractionStatus.ACTIVE:
                return
            if chunk.is_speakable and self._speech_backlog_limit_exceeded(
                interaction,
                extra_chunk_chars=len(chunk.raw_text),
            ):
                self._fail_limit(
                    interaction,
                    "speech_backlog_limit",
                    "音声生成backlogの上限を超えました。",
                )
                return
            if len(interaction.chunks) >= self._interaction_chunks:
                self._fail_limit(
                    interaction,
                    "interaction_chunk_limit",
                    "音声化する返答がinteraction chunk上限を超えました。",
                )
                return
            record = _SpeechChunkRecord(
                interaction_id=interaction.interaction_id,
                chunk_index=len(interaction.chunks),
                raw_text=chunk.raw_text,
                speech_text=chunk.speech_text,
                status=(
                    SpeechChunkStatus.BACKLOG
                    if chunk.is_speakable
                    else SpeechChunkStatus.SILENT
                ),
            )
            interaction.chunks.append(record)
            if chunk.is_speakable:
                self._register_outstanding(interaction, record)
                interaction.backlog.append(record)
                self._refill(interaction)
            self._enqueue_ready_in_order(interaction)

    def _speech_backlog_limit_exceeded(
        self,
        interaction: _Interaction,
        *,
        extra_chunk_chars: int | None = None,
    ) -> bool:
        extra_chunks = 1 if extra_chunk_chars is not None else 0
        return (
            interaction.outstanding_speech_chunks + extra_chunks
            > self._backlog_chunks
            or interaction.outstanding_speech_chars
            + (extra_chunk_chars or 0)
            + len(interaction.chunker.remainder)
            > self._backlog_chars
        )

    @staticmethod
    def _register_outstanding(
        interaction: _Interaction,
        record: _SpeechChunkRecord,
    ) -> None:
        if record.outstanding_accounted:
            return
        record.outstanding_accounted = True
        interaction.outstanding_speech_chunks += 1
        interaction.outstanding_speech_chars += len(record.raw_text)

    @staticmethod
    def _settle_outstanding(
        interaction: _Interaction,
        record: _SpeechChunkRecord,
    ) -> bool:
        if not record.outstanding_accounted:
            return False
        record.outstanding_accounted = False
        interaction.outstanding_speech_chunks -= 1
        interaction.outstanding_speech_chars -= len(record.raw_text)
        if (
            interaction.outstanding_speech_chunks < 0
            or interaction.outstanding_speech_chars < 0
        ):
            raise RuntimeError("speech backlog accounting became negative")
        return True

    def _ahead_count(self, interaction: _Interaction) -> int:
        count = len(self._physical_tts_requests)
        count += sum(
            1
            for chunk in interaction.chunks
            if chunk.request_id is not None
            and chunk.status
            in {
                SpeechChunkStatus.GENERATING,
                SpeechChunkStatus.READY,
                SpeechChunkStatus.QUEUED,
                SpeechChunkStatus.PLAYING,
            }
            and (
                chunk.accepted_request is None
                or chunk.accepted_request not in self._physical_tts_requests
            )
        )
        return count

    def _refill(self, interaction: _Interaction) -> None:
        while (
            self._accepts_new_interactions
            and interaction.status is SpeechInteractionStatus.ACTIVE
            and self._interaction_has_activation_authority(interaction)
            and interaction.backlog
            and self._ahead_count(interaction) < self._ahead_chunks
        ):
            record = interaction.backlog.popleft()
            speech_request_id = f"speech-{uuid4().hex}"
            request_id = uuid4().hex
            submission_token = TtsSubmissionToken()
            record.speech_request_id = speech_request_id
            if interaction.ownership is not None:
                record.speech_ownership = SpeechRequestOwnership(
                    interaction.ownership,
                    speech_request_id,
                )
            record.submission_token = submission_token
            record.request_id = request_id
            record.status = SpeechChunkStatus.GENERATING
            if interaction.voice is None:
                raise RuntimeError("active speech interaction has no voice snapshot")
            # Establish correlation before generate(), which may synchronously emit.
            self._speech_requests[speech_request_id] = record
            self._requests[request_id] = record
            self._live_requests[request_id] = record
            self._submissions[submission_token] = record
            log_chat_timing(
                "speech_chunk_request",
                interaction_id=record.interaction_id,
                chunk_index=record.chunk_index,
                tts_request_id=request_id,
                speech_request_id=speech_request_id,
            )
            if not self._record_has_playback_authority(record):
                self._stop_interaction(
                    interaction,
                    SpeechInteractionStatus.CANCELLED,
                    "speech_not_authorized",
                    "音声生成の開始前に所有権を失いました。",
                    notify=False,
                )
                return
            generate_kwargs: dict[str, object] = {
                "reference_audio": interaction.voice.reference_audio,
                "settings": interaction.voice.settings,
                "request_id": request_id,
            }
            if self._uses_submission_binding:
                generate_kwargs["submission_token"] = submission_token
            if interaction.ownership is not None:
                provenance = interaction.start_provenance
                context = ActivationOwnedTtsRequestContext.capture_speech(
                    interaction.ownership.activation,
                    operation_id=request_id,
                    chat_request=interaction.ownership.chat_request,
                    character_session_id=(
                        provenance.character_session_id if provenance is not None else None
                    ),
                )
                if provenance is not None:
                    if not self._generate_accepts_explicit_product_context():
                        self._stop_interaction(
                            interaction,
                            SpeechInteractionStatus.FAILED,
                            "tts_provenance_unsupported",
                            "Product TTS requires exact Session generation fields.",
                            notify=True,
                        )
                        return
                    generate_kwargs["activation_context"] = context
                    generate_kwargs["character_session_id"] = provenance.character_session_id
                    generate_kwargs["worker_generation"] = provenance.worker_generation
                    generate_kwargs["runtime_generation"] = provenance.runtime_generation
                elif self._generate_accepts_activation_context():
                    # Isolated Speech-only fixtures have no Product start gate.
                    generate_kwargs["activation_context"] = context
            # This is the local submission boundary.  Before it, revocation
            # can authoritatively resolve the prepared indexes as never sent;
            # after it, only TTS acceptance/terminal callbacks may resolve the
            # submission responsibility.
            record.submission_started = True
            self._tts_service.generate(
                record.speech_text or "",
                **generate_kwargs,
            )

        if (
            interaction.status is SpeechInteractionStatus.ACTIVE
            and not self._interaction_has_activation_authority(interaction)
        ):
            self._stop_interaction(
                interaction,
                SpeechInteractionStatus.CANCELLED,
                "activation_superseded",
                "activation authorityを失ったため音声を停止しました。",
                notify=False,
            )

    def _generate_accepts_activation_context(self) -> bool:
        """Keep old test/service adapters explicit without weakening production."""

        generate = self._tts_service.generate
        try:
            parameters = signature(generate).parameters
        except (TypeError, ValueError):
            return False
        return "activation_context" in parameters or any(
            parameter.kind is Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )

    def _generate_accepts_explicit_product_context(self) -> bool:
        """Require the four existing exact TTS fields for Product Speech."""

        try:
            parameters = signature(self._tts_service.generate).parameters
        except (TypeError, ValueError):
            return False
        if any(parameter.kind is Parameter.VAR_KEYWORD for parameter in parameters.values()):
            return True
        return {
            "activation_context", "character_session_id",
            "worker_generation", "runtime_generation",
        } <= parameters.keys()

    @tracks_quiescence
    def _on_generation_submission_accepted(
        self,
        event: TtsGenerationRequestAccepted,
    ) -> None:
        if not isinstance(event, TtsGenerationRequestAccepted):
            return
        record = self._submissions.get(event.submission_token)
        if record is None:
            return
        self._bind_accepted_request(record, event.accepted_request)
        interaction = self._interactions.get(record.interaction_id)
        if interaction is not None:
            self._try_reclaim_interaction(interaction)

    @tracks_quiescence
    def _on_generation_request_accepted(
        self,
        identity: TtsAcceptedRequestIdentity,
    ) -> None:
        record = self._live_requests.get(identity.request_id)
        if record is None:
            return
        self._bind_accepted_request(record, identity)
        interaction = self._interactions.get(record.interaction_id)
        if interaction is not None:
            self._try_reclaim_interaction(interaction)

    def _bind_accepted_request(
        self,
        record: _SpeechChunkRecord,
        identity: TtsAcceptedRequestIdentity,
    ) -> None:
        if record.request_id != identity.request_id:
            return
        record.submission_resolved = True
        if record.accepted_request is None:
            record.accepted_request = identity
            self._physical_tts_requests.add(identity)
        elif record.accepted_request != identity:
            return
        elif record.status is SpeechChunkStatus.GENERATING:
            # A duplicate delivery before terminal completion is idempotent.
            self._physical_tts_requests.add(identity)

    @tracks_quiescence
    def _on_generation_succeeded(self, result: TtsGenerationResult) -> None:
        record = self._record_for_tts_notification(
            result.request_id,
            result.submission_token,
        )
        if record is None:
            # Submission tokens are private source-pipeline identities. An
            # unknown token belongs to another pipeline; a retired local token
            # is a delayed callback whose exact output still needs cleanup.
            identity = result.accepted_request
            if (
                result.submission_token is None
                or result.submission_token in self._retired_submissions
                or identity in self._retired_request_identities
            ):
                self._discard_exact_output(
                    result.request_id,
                    result.reservation_key,
                    identity,
                )
            return
        record.submission_resolved = True
        identity = result.accepted_request
        if record.accepted_request is None:
            # Compatibility for simple service fakes; production establishes
            # this identity at the acceptance boundary before dispatch.
            record.accepted_request = identity
            self._physical_tts_requests.add(identity)
        elif record.accepted_request != identity:
            self._discard_exact_output(
                result.request_id,
                result.reservation_key,
                identity,
            )
            return
        record.generation_terminal_observed = True
        normalized_output = result.output_path.expanduser().resolve(strict=False)
        interaction = self._interactions.get(record.interaction_id)

        # The first accepted success fixes the artifact identity for the rest
        # of its cleanup lifetime.  Detect duplicate delivery before creating
        # or replacing that owner: queue/player callbacks retain the exact
        # first object and must remain valid until physical source release.
        success_already_accepted = (
            record.output_path is not None
            or record.reservation_key is not None
            or record.artifact_ownership is not None
        )
        if success_already_accepted:
            if (
                record.output_path == normalized_output
                and record.reservation_key == result.reservation_key
            ):
                return
            if (
                interaction is not None
                and interaction.status is SpeechInteractionStatus.ACTIVE
            ):
                self._stop_interaction(
                    interaction,
                    SpeechInteractionStatus.CANCELLED,
                    "speech_not_authorized",
                    "inconsistent duplicate TTS successを破棄しました。",
                    notify=False,
                )
            self._discard_exact_output(
                result.request_id,
                result.reservation_key,
                identity,
            )
            return

        if record.speech_ownership is not None:
            record.artifact_ownership = AudioArtifactOwnership(
                record.speech_ownership,
                identity,
                normalized_output,
            )
        if record.status is not SpeechChunkStatus.GENERATING:
            record.output_path = normalized_output
            record.reservation_key = result.reservation_key
            record.status = SpeechChunkStatus.DISCARDED
            self._register_late_output_cleanup(interaction, result)
            if (
                interaction is not None
                and interaction.status is SpeechInteractionStatus.ACTIVE
            ):
                self._stop_interaction(
                    interaction,
                    SpeechInteractionStatus.CANCELLED,
                    "speech_not_authorized",
                    "late TTS successの所有権は失効しています。",
                    notify=False,
                )
            self._discard_late_output(interaction, result)
            return
        if (
            self._closing
            or not self._accepts_new_interactions
            or self._tts_service.is_closing
        ):
            closing_interaction = (
                interaction
                if interaction is not None
                and interaction.status is SpeechInteractionStatus.ACTIVE
                and interaction.interaction_id == self._current_interaction_id
                else None
            )
            # Preserve the registered request and immutable reservation
            # correlation before crossing either shutdown boundary below.
            record.output_path = normalized_output
            record.reservation_key = result.reservation_key
            record.status = SpeechChunkStatus.DISCARDED
            self._register_late_output_cleanup(interaction, result)
            if closing_interaction is not None:
                self._stop_interaction(
                    closing_interaction,
                    SpeechInteractionStatus.CANCELLED,
                    "tts_service_closing",
                    "音声serviceの終了中に生成が完了したため再生を取り消しました。",
                    notify=False,
                )
            self._discard_late_output(interaction, result)
            return
        if (
            interaction is None
            or interaction.status is not SpeechInteractionStatus.ACTIVE
            or interaction.interaction_id != self._current_interaction_id
            or record.status is not SpeechChunkStatus.GENERATING
            or not self._record_has_playback_authority(record)
        ):
            record.output_path = normalized_output
            record.reservation_key = result.reservation_key
            record.status = SpeechChunkStatus.DISCARDED
            self._register_late_output_cleanup(interaction, result)
            if (
                interaction is not None
                and interaction.status is SpeechInteractionStatus.ACTIVE
            ):
                self._stop_interaction(
                    interaction,
                    SpeechInteractionStatus.CANCELLED,
                    "speech_not_authorized",
                    "late TTS successの所有権は失効しています。",
                    notify=False,
                )
            self._discard_late_output(interaction, result)
            return

        record.output_path = normalized_output
        record.reservation_key = result.reservation_key
        record.status = SpeechChunkStatus.READY
        log_chat_timing(
            "speech_chunk_ready",
            interaction_id=record.interaction_id,
            chunk_index=record.chunk_index,
            tts_request_id=result.request_id,
            speech_request_id=record.speech_request_id,
            app_tts_elapsed=(
                result.timing.app_tts_elapsed_seconds
                if result.timing is not None
                else None
            ),
            worker_generation_seconds=result.generation_seconds,
        )
        self._enqueue_ready_in_order(interaction)

    def _enqueue_ready_in_order(self, interaction: _Interaction) -> None:
        if (
            not self._accepts_new_interactions
            or not self._interaction_has_activation_authority(interaction)
        ):
            if interaction.status is SpeechInteractionStatus.ACTIVE:
                self._stop_interaction(
                    interaction,
                    SpeechInteractionStatus.CANCELLED,
                    "speech_not_authorized",
                    "再生準備前に音声所有権を失いました。",
                    notify=False,
                )
            return
        while interaction.next_playback_index < len(interaction.chunks):
            record = interaction.chunks[interaction.next_playback_index]
            if record.status is SpeechChunkStatus.SILENT:
                interaction.next_playback_index += 1
                continue
            if record.status is not SpeechChunkStatus.READY:
                break
            if record.request_id is None or record.output_path is None:
                raise RuntimeError("ready speech chunk has incomplete correlation")
            # Reserve the exact chunk before invoking any application callback.
            # A reentrant pump must wait at this ordered position rather than
            # consuming the same enqueue right or advancing its cursor.
            if record.enqueue_reservation is not None:
                break
            reservation = _EnqueueReservation(
                interaction,
                record,
                interaction.interaction_id,
                record.chunk_index,
                record.speech_request_id,
                record.request_id,
                record.accepted_request,
                record.output_path,
                record.reservation_key,
                record.artifact_ownership,
                uuid4().hex,
            )
            record.enqueue_reservation = reservation
            if not self._record_has_playback_authority(record):
                self._release_enqueue_reservation(record, reservation)
                self._stop_interaction(
                    interaction,
                    SpeechInteractionStatus.CANCELLED,
                    "speech_not_authorized",
                    "再生準備前に音声所有権を失いました。",
                    notify=False,
                )
                return
            referenced = self._tts_service.reference_generated_output(
                record.request_id, record.output_path
            )
            if not referenced:
                reservation_owns_failure = (
                    self._enqueue_reservation_matches_record(
                        interaction,
                        record,
                        reservation,
                    )
                    and record.status is SpeechChunkStatus.READY
                    and record.playback_item_id is None
                )
                self._release_enqueue_reservation(record, reservation)
                if (
                    reservation_owns_failure
                    and record.reservation_key is not None
                ):
                    self._discard_exact_output(
                        record.request_id,
                        record.reservation_key,
                        record.accepted_request,
                    )
                if reservation_owns_failure:
                    record.status = SpeechChunkStatus.FAILED
                    self._stop_interaction(
                        interaction,
                        SpeechInteractionStatus.FAILED,
                        "output_reference_failed",
                        "音声出力の所有権を確認できませんでした。",
                        chunk_index=record.chunk_index,
                    )
                return

            # Referencing can be callback-capable in service/test adapters. If
            # authority changed, no player has seen this exact artifact yet, so
            # release the reference directly and keep the result cleanup-only.
            if (
                not self._enqueue_reservation_is_current(
                    interaction,
                    record,
                    reservation,
                )
                or not self._record_has_playback_authority(record)
                or not self._enqueue_reservation_is_current(
                    interaction,
                    record,
                    reservation,
                )
            ):
                self._release_enqueue_reservation(record, reservation)
                record.status = SpeechChunkStatus.DISCARDED
                if not record.output_released:
                    record.output_released = True
                    self._tts_service.release_generated_output(record.output_path)
                if interaction.status is SpeechInteractionStatus.ACTIVE:
                    self._stop_interaction(
                        interaction,
                        SpeechInteractionStatus.CANCELLED,
                        "speech_not_authorized",
                        "再生開始前に音声所有権を失いました。",
                        notify=False,
                    )
                return

            # Commit is one callback-free state transition.  From this point
            # every callback observes the immutable item identity and the
            # cursor already beyond this exact chunk.
            item_id = reservation.playback_item_id
            record.playback_item_id = item_id
            record.status = SpeechChunkStatus.QUEUED
            self._playback_items[item_id] = record
            interaction.next_playback_index += 1
            self._release_enqueue_reservation(record, reservation)

            try:
                self._playback_queue.enqueue(
                    record.output_path,
                    item_id=item_id,
                    artifact_ownership=record.artifact_ownership,
                    start_authorized=(
                        lambda owned=record: self._record_has_playback_authority(
                            owned
                        )
                    ),
                )
            except RuntimeError:
                record.status = SpeechChunkStatus.DISCARDED
                record.output_released = True
                self._tts_service.release_generated_output(record.output_path)
                if interaction.status is SpeechInteractionStatus.ACTIVE:
                    self._stop_interaction(
                        interaction,
                        SpeechInteractionStatus.CANCELLED,
                        "playback_admission_closed",
                        "音声再生の受付が終了しました。",
                        notify=False,
                    )
                return

    def _enqueue_reservation_is_current(
        self,
        interaction: _Interaction,
        record: _SpeechChunkRecord,
        reservation: _EnqueueReservation,
    ) -> bool:
        return (
            self._enqueue_reservation_matches_record(
                interaction,
                record,
                reservation,
            )
            and interaction.status is SpeechInteractionStatus.ACTIVE
            and interaction.interaction_id == self._current_interaction_id
            and interaction.next_playback_index == reservation.chunk_index
            and record.status is SpeechChunkStatus.READY
            and record.playback_item_id is None
            and self._record_has_internal_playback_authority(record)
        )

    def _enqueue_reservation_matches_record(
        self,
        interaction: _Interaction,
        record: _SpeechChunkRecord,
        reservation: _EnqueueReservation,
    ) -> bool:
        return (
            record.enqueue_reservation is reservation
            and reservation.interaction is interaction
            and reservation.record is record
            and self._interactions.get(reservation.interaction_id) is interaction
            and interaction.interaction_id == reservation.interaction_id
            and reservation.chunk_index < len(interaction.chunks)
            and interaction.chunks[reservation.chunk_index] is record
            and record.chunk_index == reservation.chunk_index
            and record.speech_request_id == reservation.speech_request_id
            and record.request_id == reservation.request_id
            and record.accepted_request is reservation.accepted_request
            and record.output_path == reservation.output_path
            and record.reservation_key == reservation.reservation_key
            and record.artifact_ownership is reservation.artifact_ownership
        )

    @staticmethod
    def _release_enqueue_reservation(
        record: _SpeechChunkRecord,
        reservation: _EnqueueReservation,
    ) -> None:
        if record.enqueue_reservation is reservation:
            record.enqueue_reservation = None

    @tracks_quiescence
    def _on_generation_failed(self, failure: TtsFailure) -> None:
        record = self._record_for_tts_notification(
            failure.request_id,
            failure.submission_token,
        )
        if record is None:
            return
        record.submission_resolved = True
        if failure.accepted_request is None:
            if record.accepted_request is not None:
                return
        elif failure.accepted_request != record.accepted_request:
            return
        record.generation_terminal_observed = True
        if record.status is not SpeechChunkStatus.GENERATING:
            return
        interaction = self._interactions.get(record.interaction_id)
        if (
            interaction is None
            or interaction.status is not SpeechInteractionStatus.ACTIVE
            or interaction.interaction_id != self._current_interaction_id
            or not self._record_has_playback_authority(record)
        ):
            if (
                interaction is not None
                and interaction.status is SpeechInteractionStatus.ACTIVE
                and not self._interaction_has_activation_authority(interaction)
            ):
                self._stop_interaction(
                    interaction,
                    SpeechInteractionStatus.CANCELLED,
                    "activation_superseded",
                    "late TTS failureの所有activationは失効しています。",
                    notify=False,
                )
            return
        record.status = SpeechChunkStatus.FAILED
        self._stop_interaction(
            interaction,
            SpeechInteractionStatus.FAILED,
            failure.code,
            failure.message,
            chunk_index=record.chunk_index,
        )

    @tracks_quiescence
    def _on_generation_cancelled(self, cancellation: TtsCancellation) -> None:
        record = self._record_for_tts_notification(
            cancellation.request_id,
            cancellation.submission_token,
        )
        if record is None:
            return
        record.submission_resolved = True
        if cancellation.accepted_request is None:
            if record.accepted_request is not None:
                return
        elif cancellation.accepted_request != record.accepted_request:
            return
        record.generation_terminal_observed = True
        if record.status is not SpeechChunkStatus.GENERATING:
            return
        interaction = self._interactions.get(record.interaction_id)
        record_authorized = self._record_has_playback_authority(record)
        record.status = SpeechChunkStatus.CANCELLED
        if (
            interaction is not None
            and interaction.status is SpeechInteractionStatus.ACTIVE
            and interaction.interaction_id == self._current_interaction_id
            and record_authorized
        ):
            self._stop_interaction(
                interaction,
                SpeechInteractionStatus.FAILED,
                "tts_cancelled",
                "音声生成requestが取り消されました。",
                chunk_index=record.chunk_index,
            )

    def _record_for_tts_notification(
        self,
        request_id: str,
        submission_token: TtsSubmissionToken | None,
    ) -> _SpeechChunkRecord | None:
        if submission_token is not None:
            return self._submissions.get(submission_token)
        if self._uses_submission_binding:
            return None
        return self._live_requests.get(request_id)

    def _discard_exact_output(
        self,
        request_id: str,
        reservation_key: str,
        identity: TtsAcceptedRequestIdentity | None,
        receipt: TtsOutputCleanupReceipt | None = None,
    ) -> bool:
        """Hand off cleanup once for one immutable accepted output identity."""

        if identity is not None and (
            identity.request_id != request_id
            or identity.reservation_key != reservation_key
        ):
            return False
        if identity is not None and identity in self._cleaned_output_identities:
            return True
        if receipt is not None and receipt.identity != identity:
            return False
        discarded = bool(
            receipt is not None
            and receipt.state in {
                TtsOutputCleanupState.ACCEPTED,
                TtsOutputCleanupState.COMPLETED,
            }
        )
        if not discarded:
            discarded = self._tts_service.discard_generated_output(
                request_id,
                reservation_key=reservation_key,
            )
        if receipt is not None and receipt.state in {
            TtsOutputCleanupState.ACCEPTED,
            TtsOutputCleanupState.COMPLETED,
        }:
            discarded = True
        if discarded and identity is not None:
            self._cleaned_output_identities[identity] = None
            self._cleaned_output_identities.move_to_end(identity)
            while (
                len(self._cleaned_output_identities)
                > self._retired_submission_limit
            ):
                self._cleaned_output_identities.popitem(last=False)
        return discarded

    def _output_receipt(
        self, identity: TtsAcceptedRequestIdentity
    ) -> TtsOutputCleanupReceipt | None:
        query = getattr(self._tts_service, "output_cleanup_receipt", None)
        return query(identity) if query is not None else None

    def _register_late_output_cleanup(
        self, interaction: _Interaction | None, result: TtsGenerationResult
    ) -> None:
        if interaction is None:
            return
        operation = interaction.cancellation
        if operation is None:
            self._cancellation_generation += 1
            operation = _CancellationOperation(
                self._cancellation_generation,
                interaction.interaction_id,
                (),
                (),
                deque(),
                interaction.status,
                interaction.terminal_reason or "late_tts_success",
                "",
                None,
                False,
            )
            operation.terminal_logged = interaction.status is not SpeechInteractionStatus.ACTIVE
            interaction.cancellation = operation
        target = (result.request_id, result.reservation_key, result.accepted_request)
        if target not in operation.ready_outputs:
            operation.ready_outputs.append(target)
            operation.work_revision += 1
            operation.logical_complete = False
        receipt = self._output_receipt(result.accepted_request)
        if receipt is not None:
            operation.output_receipts[result.accepted_request] = receipt

    def _discard_late_output(
        self, interaction: _Interaction | None, result: TtsGenerationResult
    ) -> None:
        operation = interaction.cancellation if interaction is not None else None
        if operation is not None and operation.in_flight:
            return
        if operation is not None:
            operation.in_flight = True
        try:
            discarded = self._discard_exact_output(
                result.request_id,
                result.reservation_key,
                result.accepted_request,
                (
                    operation.output_receipts.get(result.accepted_request)
                    if operation is not None
                    else None
                ),
            )
            if discarded and operation is not None:
                target = (result.request_id, result.reservation_key, result.accepted_request)
                if target in operation.ready_outputs:
                    operation.ready_outputs.remove(target)
        finally:
            if operation is not None:
                operation.in_flight = False
        if (
            discarded
            and interaction is not None
            and interaction.status is not SpeechInteractionStatus.ACTIVE
            and interaction.cancellation is operation
            and operation is not None
        ):
            self._resume_cancellation(interaction)

    @tracks_quiescence
    def _on_request_physically_completed(
        self,
        identity: TtsAcceptedRequestIdentity,
    ) -> None:
        record = next(
            (
                candidate
                for candidate in self._live_requests.values()
                if candidate.accepted_request == identity
            ),
            None,
        )
        self._refill_after_physical_terminal(self._claim_physical_tts_terminal(identity))
        if record is not None:
            # TTS emits this only after the exact request has reached its
            # terminal worker boundary. No later output can emerge from it.
            record.generation_terminal_observed = True
            interaction = self._interactions.get(record.interaction_id)
            if interaction is not None:
                operation = interaction.cancellation
                if (
                    operation is not None
                    and not operation.in_flight
                    and not operation.ready_outputs
                ):
                    self._resume_cancellation(interaction)
                self._try_reclaim_interaction(interaction)

    @tracks_quiescence
    def _on_playback_started(self, event: PlaybackQueueStarted) -> None:
        record = self._playback_items.get(event.item.item_id)
        if not self._playback_event_matches(record, event):
            return
        interaction = self._interactions.get(record.interaction_id)
        if (
            interaction is not None
            and interaction.status is SpeechInteractionStatus.ACTIVE
            and interaction.interaction_id == self._current_interaction_id
            and record.status is SpeechChunkStatus.PLAYING
            and self._record_has_playback_authority(record)
        ):
            return
        if (
            interaction is None
            or interaction.status is not SpeechInteractionStatus.ACTIVE
            or interaction.interaction_id != self._current_interaction_id
            or record.status is not SpeechChunkStatus.QUEUED
            or not self._record_has_playback_authority(record)
        ):
            if (
                interaction is not None
                and interaction.status is SpeechInteractionStatus.ACTIVE
                and not self._record_has_playback_authority(record)
            ):
                self._stop_interaction(
                    interaction,
                    SpeechInteractionStatus.CANCELLED,
                    "playback_not_authorized",
                    "再生開始時に音声所有権を失っていました。",
                    notify=False,
                )
            return
        record.status = SpeechChunkStatus.PLAYING
        if interaction.first_playback_started_at is None:
            started_at = self._timer()
            interaction.first_playback_started_at = started_at
            if interaction.user_submitted_at is not None:
                interaction.user_submit_to_first_playback_ms = max(
                    0.0,
                    (started_at - interaction.user_submitted_at) * 1_000,
                )
            log_chat_timing(
                "user_submit_to_first_playback",
                interaction_id=record.interaction_id,
                elapsed_ms=(
                    f"{interaction.user_submit_to_first_playback_ms:.3f}"
                    if interaction.user_submit_to_first_playback_ms is not None
                    else None
                ),
                monotonic_at=started_at,
            )
        if record.request_id is not None:
            log_chat_timing(
                "speech_playback_start",
                interaction_id=record.interaction_id,
                chunk_index=record.chunk_index,
                tts_request_id=record.request_id,
                speech_request_id=record.speech_request_id,
            )
            self.chunk_playback_started.emit(
                SpeechPlaybackStarted(
                    record.interaction_id,
                    record.chunk_index,
                    record.request_id,
                    event.item.path,
                )
            )

    @tracks_quiescence
    def _on_playback_terminal(self, event: PlaybackQueueTerminal) -> None:
        record = self._playback_items.get(event.item.item_id)
        if not self._playback_event_matches(record, event):
            return
        if event.playback_id is None and not record.output_released:
            self._release_record_output(record, event.item.path)
        interaction = self._interactions.get(record.interaction_id)
        if (
            interaction is None
            or interaction.status is not SpeechInteractionStatus.ACTIVE
        ):
            return
        if event.outcome == "completed":
            if record.status not in {
                SpeechChunkStatus.QUEUED,
                SpeechChunkStatus.PLAYING,
            }:
                return
            playback_started = record.status is SpeechChunkStatus.PLAYING
            record.status = SpeechChunkStatus.CONSUMED
            self._settle_outstanding(interaction, record)
            if playback_started and event.completed_at is not None:
                interaction.last_playback_completed_at = event.completed_at
            self._refill(interaction)
            self._enqueue_ready_in_order(interaction)
            self._maybe_complete(interaction)
            return

        failed = event.outcome == "failed"
        record.status = (
            SpeechChunkStatus.FAILED if failed else SpeechChunkStatus.CANCELLED
        )
        if interaction.interaction_id == self._current_interaction_id:
            self._stop_interaction(
                interaction,
                (
                    SpeechInteractionStatus.FAILED
                    if failed
                    else SpeechInteractionStatus.CANCELLED
                ),
                "playback_failed" if failed else "playback_cancelled",
                event.message
                or (
                    "音声の再生に失敗しました。"
                    if failed
                    else "音声再生を取り消しました。"
                ),
                chunk_index=record.chunk_index,
                notify=failed,
            )

    @tracks_quiescence
    def _on_playback_released(self, event: PlaybackQueueReleased) -> None:
        record = self._playback_items.get(event.item.item_id)
        if (
            not self._playback_event_matches(record, event)
            or record.output_released
        ):
            return
        self._release_record_output(record, event.item.path)
        interaction = self._interactions.get(record.interaction_id)
        if interaction is not None:
            self._try_reclaim_interaction(interaction)

    @staticmethod
    def _playback_event_matches(
        record: _SpeechChunkRecord | None,
        event: PlaybackQueueStarted | PlaybackQueueTerminal | PlaybackQueueReleased,
    ) -> bool:
        if (
            record is None
            or record.output_path != event.item.path
            or record.playback_item_id != event.item.item_id
        ):
            return False
        artifact = record.artifact_ownership
        if artifact is not None and event.item.artifact_ownership is not artifact:
            return False
        ownership = event.ownership
        if ownership is None:
            return event.playback_id is None or artifact is None
        return (
            artifact is ownership.artifact
            and ownership.playback_item_id == event.item.item_id
            and ownership.playback_id == event.playback_id
            and ownership.output_path == event.item.path
        )

    def _release_record_output(
        self,
        record: _SpeechChunkRecord,
        output_path: Path,
    ) -> bool:
        if record.output_released or record.output_path != output_path:
            return False
        artifact = record.artifact_ownership
        if artifact is not None and artifact.output_path != output_path:
            return False
        record.output_released = True
        self._tts_service.release_generated_output(output_path)
        return True

    def _fail_limit(self, interaction: _Interaction, code: str, message: str) -> None:
        self._stop_interaction(
            interaction,
            SpeechInteractionStatus.FAILED,
            code,
            message,
        )

    def _stop_interaction(
        self,
        interaction: _Interaction,
        status: SpeechInteractionStatus,
        code: str,
        message: str,
        *,
        chunk_index: int | None = None,
        notify: bool = True,
    ) -> None:
        if interaction.status is not SpeechInteractionStatus.ACTIVE:
            return
        self._fence_interaction(
            interaction, status, code, message, chunk_index=chunk_index, notify=notify,
        )
        self._resume_cancellation(interaction)

    def _fence_interaction(
        self,
        interaction: _Interaction,
        status: SpeechInteractionStatus,
        code: str,
        message: str,
        *,
        chunk_index: int | None = None,
        notify: bool = True,
    ) -> None:
        if interaction.status is not SpeechInteractionStatus.ACTIVE:
            return
        self._cancellation_generation += 1
        for chunk in interaction.chunks:
            if chunk.status is SpeechChunkStatus.GENERATING:
                self._resolve_never_submitted(chunk)
        request_ids = tuple(
            chunk.request_id
            for chunk in interaction.chunks
            if chunk.request_id is not None
            and chunk.status is SpeechChunkStatus.GENERATING
            and chunk.submission_started
        )
        playback_item_ids = tuple(
            chunk.playback_item_id
            for chunk in interaction.chunks
            if chunk.playback_item_id is not None and not chunk.output_released
        )
        ready_outputs = tuple(
            (
                chunk.request_id,
                chunk.reservation_key,
                chunk.accepted_request,
            )
            for chunk in interaction.chunks
            if chunk.status is SpeechChunkStatus.READY
            and chunk.request_id is not None
            and chunk.reservation_key is not None
        )
        previous_operation = interaction.cancellation
        if previous_operation is not None:
            ready_outputs += tuple(
                target
                for target in previous_operation.ready_outputs
                if target not in ready_outputs
            )
        operation = _CancellationOperation(
            self._cancellation_generation,
            interaction.interaction_id,
            request_ids,
            playback_item_ids,
            deque(ready_outputs),
            status,
            code,
            message,
            chunk_index,
            notify,
        )
        if previous_operation is not None:
            operation.output_receipts.update(previous_operation.output_receipts)
        interaction.cancellation = operation

        # Close every logical gate and freeze every target before crossing a
        # service or signal boundary that may synchronously start new work.
        interaction.status = status
        interaction.terminal_reason = code
        if self._current_interaction_id == interaction.interaction_id:
            self._current_interaction_id = None
        interaction.chunker.abort()
        interaction.backlog.clear()

        for chunk in interaction.chunks:
            if chunk.status is SpeechChunkStatus.GENERATING:
                chunk.status = SpeechChunkStatus.CANCELLED
            elif chunk.status is SpeechChunkStatus.READY:
                chunk.status = SpeechChunkStatus.DISCARDED
            elif chunk.status is SpeechChunkStatus.BACKLOG:
                chunk.status = SpeechChunkStatus.CANCELLED
            elif chunk.status in {
                SpeechChunkStatus.QUEUED,
                SpeechChunkStatus.PLAYING,
            }:
                chunk.status = SpeechChunkStatus.CANCELLED
            self._settle_outstanding(interaction, chunk)

    def _resume_cancellation(self, interaction: _Interaction) -> None:
        """Settle the frozen exact targets, retaining unfinished work on failure."""

        operation = interaction.cancellation
        if operation is None:
            return
        if operation.in_flight:
            raise RuntimeError("speech cancellation is already in flight")
        completed_activation_id = None
        operation.in_flight = True
        try:
            if not operation.pending_cancelled:
                if operation.request_ids:
                    self._tts_service.cancel_pending(operation.request_ids)
                operation.pending_cancelled = True
            # Process one bounded snapshot. Discard callbacks may append more
            # exact outputs; the next owner drive will process those instead
            # of letting callback churn extend this pass without a bound.
            ready_revision = operation.work_revision
            for _ in range(len(operation.ready_outputs)):
                request_id, reservation_key, accepted_request = (
                    operation.ready_outputs[0]
                )
                if (
                    accepted_request is not None
                    and accepted_request not in operation.output_receipts
                ):
                    receipt = self._output_receipt(accepted_request)
                    if receipt is not None:
                        operation.output_receipts[accepted_request] = receipt
                if (
                    accepted_request is None
                    or accepted_request not in self._cleaned_output_identities
                ):
                    if not self._discard_exact_output(
                        request_id,
                        reservation_key,
                        accepted_request,
                        operation.output_receipts.get(accepted_request),
                    ):
                        raise RuntimeError(
                            f"generated output discard was not accepted: {request_id}"
                        )
                operation.ready_outputs.popleft()
            if operation.work_revision != ready_revision or operation.ready_outputs:
                return
            # The queue is drained before playback cancellation, but its
            # callbacks can register a new exact output while this owner is
            # in flight. A later completion decision must reject that view.
            observed_revision = operation.work_revision
            if not operation.playback_cancelled:
                if operation.playback_item_ids:
                    self._playback_queue.cancel_items(operation.playback_item_ids)
                operation.playback_cancelled = True
            if any(
                record.accepted_request is not None
                and not record.generation_terminal_observed
                for record in interaction.chunks
            ):
                # A successful cancel handoff can leave an active generator.
                # Its later terminal callback may still create an output to
                # discard, so the Speech owner has not settled yet.
                return
            if operation.work_revision != observed_revision or operation.ready_outputs:
                return
            if not operation.terminal_logged:
                log_chat_timing(
                    "speech_interaction_terminal",
                    interaction_id=operation.interaction_id,
                    outcome=operation.status.value,
                    code=operation.code,
                    chunk_index=operation.chunk_index,
                )
                operation.terminal_logged = True
            if (
                operation.notify
                and operation.status is SpeechInteractionStatus.FAILED
                and not operation.failure_emitted
            ):
                self.speech_failed.emit(
                    SpeechFailure(
                        operation.interaction_id,
                        operation.code,
                        operation.message,
                        operation.chunk_index,
                    )
                )
                operation.failure_emitted = True
            # Logging and the failure signal can also call back into Speech.
            # Defer newly registered work to the next external owner drive;
            # this bounds one pass even when callbacks keep producing work.
            if (
                operation.work_revision != observed_revision
                or operation.ready_outputs
                or any(
                    record.accepted_request is not None
                    and not record.generation_terminal_observed
                    for record in interaction.chunks
                )
            ):
                return
            operation.logical_complete = True
            self._try_reclaim_interaction(interaction)
            interaction.cancellation = None
            if interaction.ownership is not None:
                completed_activation_id = interaction.ownership.activation_id
        finally:
            operation.in_flight = False
        if completed_activation_id is not None:
            # Only the exact Speech cleanup fact changed. The receiver must
            # re-evaluate its own pending operation and Product authority.
            self.activation_cleanup_progress.emit(completed_activation_id)

    @staticmethod
    def _resolve_never_submitted(record: _SpeechChunkRecord) -> bool:
        """Resolve exact prepared indexes when generate() can no longer run."""

        if (
            record.request_id is None
            or record.submission_started
            or record.submission_resolved
            or record.accepted_request is not None
        ):
            return False
        record.submission_resolved = True
        return True

    def _claim_physical_tts_terminal(
        self,
        identity: TtsAcceptedRequestIdentity,
    ) -> bool:
        if not isinstance(identity, TtsAcceptedRequestIdentity):
            return False
        if identity not in self._physical_tts_requests:
            return False
        self._physical_tts_requests.remove(identity)
        return True

    def _refill_after_physical_terminal(self, released: bool) -> None:
        if not released or not self._accepts_new_interactions:
            return
        current_id = self._current_interaction_id
        if current_id is None:
            return
        interaction = self._interactions.get(current_id)
        if (
            interaction is None
            or interaction.status is not SpeechInteractionStatus.ACTIVE
        ):
            return
        self._refill(interaction)
        self._enqueue_ready_in_order(interaction)
        self._maybe_complete(interaction)

    def _maybe_complete(self, interaction: _Interaction) -> None:
        if (
            interaction.status is SpeechInteractionStatus.ACTIVE
            and interaction.stream_finished
            and not interaction.backlog
            and all(
                chunk.status
                in {SpeechChunkStatus.CONSUMED, SpeechChunkStatus.SILENT}
                for chunk in interaction.chunks
            )
        ):
            if interaction.first_playback_started_at is None:
                interaction.status = SpeechInteractionStatus.TEXT_ONLY
                interaction.terminal_reason = "no_playback_started"
            else:
                interaction.status = SpeechInteractionStatus.COMPLETED
                interaction.terminal_reason = "normal_playback_complete"
                interaction.final_playback_completed_at = (
                    interaction.last_playback_completed_at
                )
                log_chat_timing(
                    "final_playback_complete",
                    interaction_id=interaction.interaction_id,
                    monotonic_at=interaction.final_playback_completed_at,
                )
            log_chat_timing(
                "speech_interaction_terminal",
                interaction_id=interaction.interaction_id,
                outcome=interaction.status.value,
                code=interaction.terminal_reason,
                final_playback_completed_at=(
                    interaction.final_playback_completed_at
                ),
            )
            self.interaction_completed.emit(interaction.interaction_id)
            self._try_reclaim_interaction(interaction)

    def _try_reclaim_interaction(self, interaction: _Interaction) -> bool:
        """Move only fully settled correctness state into bounded diagnostics."""

        if interaction.status is SpeechInteractionStatus.ACTIVE:
            return False
        if (
            interaction.cancellation is not None
            and not interaction.cancellation.logical_complete
        ):
            return False
        for record in interaction.chunks:
            if record.enqueue_reservation is not None or record.outstanding_accounted:
                return False
            if record.request_id is not None and not record.submission_resolved:
                return False
            if (
                record.accepted_request is not None
                and record.accepted_request in self._physical_tts_requests
            ):
                return False
            if record.status in {
                SpeechChunkStatus.GENERATING,
                SpeechChunkStatus.READY,
                SpeechChunkStatus.QUEUED,
                SpeechChunkStatus.PLAYING,
            }:
                return False
            if record.playback_item_id is not None and not record.output_released:
                return False

        metrics = SpeechInteractionMetrics(
            interaction_id=interaction.interaction_id,
            status=interaction.status,
            terminal_reason=interaction.terminal_reason,
            user_submitted_at=interaction.user_submitted_at,
            first_playback_started_at=interaction.first_playback_started_at,
            user_submit_to_first_playback_ms=(
                interaction.user_submit_to_first_playback_ms
            ),
            final_playback_completed_at=interaction.final_playback_completed_at,
        )
        snapshots = tuple(record.snapshot() for record in interaction.chunks)
        self._interaction_history[interaction.interaction_id] = (metrics, snapshots)
        self._interaction_history.move_to_end(interaction.interaction_id)
        while len(self._interaction_history) > self._interaction_history_limit:
            evicted_id, _evicted = self._interaction_history.popitem(last=False)
            evicted = self._interactions.get(evicted_id)
            if (
                evicted is not None
                and evicted.status is not SpeechInteractionStatus.ACTIVE
            ):
                del self._interactions[evicted_id]
            for request_id, record in tuple(self._requests.items()):
                if record.interaction_id == evicted_id:
                    del self._requests[request_id]

        for record in interaction.chunks:
            if record.accepted_request is not None:
                self._retired_request_identities[record.accepted_request] = None
                self._retired_request_identities.move_to_end(
                    record.accepted_request
                )
                while (
                    len(self._retired_request_identities)
                    > self._retired_submission_limit
                ):
                    self._retired_request_identities.popitem(last=False)
            if (
                record.request_id is not None
                and self._live_requests.get(record.request_id) is record
            ):
                del self._live_requests[record.request_id]
            if (
                record.submission_token is not None
                and self._submissions.get(record.submission_token) is record
            ):
                del self._submissions[record.submission_token]
                self._retired_submissions[record.submission_token] = None
                self._retired_submissions.move_to_end(record.submission_token)
                while (
                    len(self._retired_submissions)
                    > self._retired_submission_limit
                ):
                    self._retired_submissions.popitem(last=False)
            if (
                record.speech_request_id is not None
                and self._speech_requests.get(record.speech_request_id) is record
            ):
                del self._speech_requests[record.speech_request_id]
            if (
                record.playback_item_id is not None
                and self._playback_items.get(record.playback_item_id) is record
            ):
                del self._playback_items[record.playback_item_id]
        # Keep the bounded object as a compatibility diagnostic view. All
        # correctness indexes above are gone, so stale callbacks cannot find it.
        return True
