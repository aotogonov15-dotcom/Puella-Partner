"""Small, callback-free authority domain for one Product Speech start.

The coordinator owns this gate.  The Session manager publishes composite
readiness; TTS publishes the exact underlying realization.  Only the current
publication is retained.  Callers acquire Chat registry R before ``lock`` G;
the exact admission A is acquired last by the registry's start command.
"""

from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from typing import TYPE_CHECKING

from app.models.character_activation import ActivationId

if TYPE_CHECKING:
    from app.services.character_activation_coordinator import ActivationAttempt
    from app.models.character_session import CharacterSession
    from app.services.tts_service import PreparedVoiceBinding


@dataclass(frozen=True, slots=True)
class RealizationFact:
    binding: PreparedVoiceBinding
    reference_epoch: int
    revision: int
    source_generation: int | None = None


@dataclass(frozen=True, slots=True)
class ReadinessPublication:
    attempt: ActivationAttempt
    session: CharacterSession
    character_session_id: str
    worker_generation: int
    runtime_generation: str
    binding: PreparedVoiceBinding
    source_revision: int
    revision: int


@dataclass(frozen=True, slots=True)
class SpeechStartProvenance:
    """Immutable identities selected by one successful Product Speech start."""

    activation_id: ActivationId
    character_session_id: str
    worker_generation: int
    runtime_generation: str
    prepared_voice_id: str
    reference_revision: str
    reference_epoch: int
    source_generation: int | None
    source_revision: int
    readiness_revision: int


class ProductSpeechStartGate:
    """Protect current attempt, source, readiness and shutdown start facts."""

    def __init__(self) -> None:
        self.lock = RLock()
        self._current: ActivationAttempt | None = None
        self._candidate: ActivationAttempt | None = None
        self._source: RealizationFact | None = None
        self._session: CharacterSession | None = None
        self._readiness: ReadinessPublication | None = None
        self._revision = 0
        self._shutdown = False
        self._source_admission_open = True
        self._session_source_attached = False

    @property
    def revision(self) -> int:
        with self.lock:
            return self._revision

    @property
    def readiness(self) -> ReadinessPublication | None:
        with self.lock:
            return self._readiness

    @property
    def realization(self) -> RealizationFact | None:
        with self.lock:
            return self._source

    def attach_session_source(self) -> None:
        with self.lock:
            if self._session_source_attached:
                return
            self._session_source_attached = True
            self._revoke_locked()

    def set_current(self, attempt: ActivationAttempt | None) -> None:
        with self.lock:
            if self._current is attempt:
                return
            self._current = attempt
            if attempt is not None and self._candidate is attempt:
                self._candidate = None
            elif self._readiness is None or self._readiness.attempt is not attempt:
                self._revoke_locked()

    def set_candidate(self, attempt: ActivationAttempt) -> None:
        with self.lock:
            self._candidate = attempt
            self._revoke_locked()

    def revoke_attempt(self, attempt: ActivationAttempt) -> None:
        with self.lock:
            if (
                self._current is not attempt
                and self._candidate is not attempt
                and (
                    self._readiness is None
                    or self._readiness.attempt is not attempt
                )
            ):
                return
            if self._current is attempt:
                self._current = None
            if self._candidate is attempt:
                self._candidate = None
            self._revoke_locked()

    def revoke_attempt_readiness(self, activation_id: object) -> None:
        with self.lock:
            if (
                (self._current is not None and self._current.activation_id == activation_id)
                or (
                    self._candidate is not None
                    and self._candidate.activation_id == activation_id
                )
            ):
                self._revoke_locked()

    def shutdown(self) -> None:
        with self.lock:
            self._shutdown = True
            self._source_admission_open = False
            self._current = None
            self._candidate = None
            self._revoke_locked()

    def publish_realization(
        self,
        binding: PreparedVoiceBinding,
        reference_epoch: int,
        source_generation: int | None = None,
    ) -> RealizationFact | None:
        with self.lock:
            if self._shutdown or not self._source_admission_open:
                return None
            if (
                self._source is not None
                and self._source.binding == binding
                and self._source.reference_epoch == reference_epoch
                and self._source.source_generation == source_generation
            ):
                return self._source
            self._revoke_locked()
            fact = RealizationFact(
                binding, reference_epoch, self._revision, source_generation
            )
            self._source = fact
            return fact

    def revoke_realization(self) -> None:
        with self.lock:
            if self._source is not None or self._readiness is not None:
                self._source = None
                self._revoke_locked()

    def close_source_admission(self) -> None:
        with self.lock:
            self._source_admission_open = False
            self._source = None
            self._revoke_locked()

    def revoke_session(self, session: CharacterSession) -> None:
        with self.lock:
            if self._readiness is not None and self._readiness.session is session:
                self._revoke_locked()

    def bind_session(self, session: CharacterSession) -> None:
        with self.lock:
            if self._session is not session:
                self._session = session
                self._revoke_locked()

    def publish_ready(
        self,
        attempt: ActivationAttempt,
        session: CharacterSession,
        binding: PreparedVoiceBinding,
    ) -> ReadinessPublication | None:
        """Publish only when the exact still-current source and Session agree.

        The caller must finish callback-capable preparation before entering.
        ``session.activate`` is a bounded in-memory mutation and is performed
        here so readers never observe READY without protected Session state.
        """

        with self.lock:
            source = self._source
            if (
                self._shutdown
                or (self._current is not attempt and self._candidate is not attempt)
                or not attempt.has_authority
                or not attempt.voice_authority.permits_voice
                or attempt.voice_authority._closed
                or source is None
                or self._session is not session
                or source.binding != binding
                or session.character_session_id != binding.character_session_id
                or session.worker_generation != binding.worker_generation
                or session.runtime_generation != binding.runtime_generation
                or session.state.value not in {"initializing", "active"}
                or not session.initialization_current()
                or (
                    session.state.value == "active"
                    and session.neutral_binding != binding
                )
            ):
                return None
            with attempt.admission._scoped_start_guard(
                attempt.activation_id
            ) as open_admission:
                if not open_admission:
                    return None
                if session.state.value == "initializing":
                    try:session.activate(binding)
                    except RuntimeError:return None
                self._revision += 1
                publication = ReadinessPublication(
                    attempt,
                    session,
                    session.character_session_id,
                    binding.worker_generation,
                    binding.runtime_generation,
                    binding,
                    source.revision,
                    self._revision,
                )
                self._readiness = publication
                return publication

    def snapshot_for_draft(self, attempt: ActivationAttempt) -> int | None:
        """Observe a revision outside final commit; this grants no authority."""

        with self.lock:
            if (
                self._shutdown
                or self._current is not attempt
                or not self._session_source_attached
            ):
                return None
            return self._readiness.revision if self._readiness else None

    def allows_start_locked(
        self, attempt: ActivationAttempt, expected_revision: int | None
    ) -> bool:
        """Inspect only trusted facts while R, G and A remain held."""

        if (
            self._shutdown
            or self._current is not attempt
            or not attempt.has_authority
            or not attempt.voice_authority.permits_voice
            or attempt.voice_authority._closed
            or expected_revision is None
            or not self._session_source_attached
        ):
            return False
        publication = self._readiness
        source = self._source
        return bool(
            publication is not None
            and source is not None
            and publication.revision == expected_revision
            and publication.attempt is attempt
            and publication.source_revision == source.revision
            and publication.binding == source.binding
            and publication.session.state.value == "active"
            and publication.session.neutral_binding == publication.binding
        )

    def start_provenance_locked(
        self, attempt: ActivationAttempt, expected_revision: int | None
    ) -> SpeechStartProvenance | None:
        """Copy the same protected READY identities after the final start check.

        Caller holds G. This reads only immutable fields and never queries a
        Session manager, TTS service, or callback-capable source.
        """

        if not self.allows_start_locked(attempt, expected_revision):
            return None
        publication = self._readiness
        source = self._source
        assert publication is not None and source is not None
        binding = publication.binding
        return SpeechStartProvenance(
            activation_id=attempt.activation_id,
            character_session_id=publication.character_session_id,
            worker_generation=publication.worker_generation,
            runtime_generation=publication.runtime_generation,
            prepared_voice_id=binding.prepared_voice_id,
            reference_revision=binding.reference_revision,
            reference_epoch=source.reference_epoch,
            source_generation=source.source_generation,
            source_revision=publication.source_revision,
            readiness_revision=publication.revision,
        )

    def _revoke_locked(self) -> None:
        self._revision += 1
        self._readiness = None
