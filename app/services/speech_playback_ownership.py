"""Immutable product ownership carried through speech and playback."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from app.models.character_activation import ActivationId, ExactActivationAdmission
from app.services.activation_owned_chat import ActivationOwnedChatRequest
from app.services.character_activation_coordinator import ActivationAttempt
from app.services.tts_service import TtsAcceptedRequestIdentity


@dataclass(frozen=True, slots=True, eq=False)
class SpeechInteractionOwnership:
    """The exact C-C3 request and C-C1 activation owning one interaction."""

    chat_request: ActivationOwnedChatRequest = field(repr=False)
    activation: ActivationAttempt = field(init=False, repr=False)
    activation_id: ActivationId = field(init=False)
    admission: ExactActivationAdmission = field(init=False, repr=False)
    interaction_id: str = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "activation", self.chat_request.activation)
        object.__setattr__(self, "activation_id", self.chat_request.activation_id)
        object.__setattr__(self, "admission", self.chat_request.admission)
        object.__setattr__(self, "interaction_id", self.chat_request.request_id)


@dataclass(frozen=True, slots=True, eq=False)
class SpeechRequestOwnership:
    """One immutable speech request, distinct from its TTS request."""

    interaction: SpeechInteractionOwnership = field(repr=False)
    speech_request_id: str
    activation_id: ActivationId = field(init=False)
    admission: ExactActivationAdmission = field(init=False, repr=False)
    interaction_id: str = field(init=False)

    def __post_init__(self) -> None:
        if not self.speech_request_id.strip():
            raise ValueError("speech_request_id must not be empty")
        object.__setattr__(self, "activation_id", self.interaction.activation_id)
        object.__setattr__(self, "admission", self.interaction.admission)
        object.__setattr__(self, "interaction_id", self.interaction.interaction_id)


@dataclass(frozen=True, slots=True, eq=False)
class AudioArtifactOwnership:
    """The exact generated artifact produced for one speech/TTS request."""

    speech_request: SpeechRequestOwnership = field(repr=False)
    tts_request: TtsAcceptedRequestIdentity
    output_path: Path

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "output_path",
            self.output_path.expanduser().resolve(strict=False),
        )

    @property
    def activation_id(self) -> ActivationId:
        return self.speech_request.activation_id

    @property
    def admission(self) -> ExactActivationAdmission:
        return self.speech_request.admission

    @property
    def interaction_id(self) -> str:
        return self.speech_request.interaction_id

    @property
    def speech_request_id(self) -> str:
        return self.speech_request.speech_request_id


@dataclass(frozen=True, slots=True, eq=False)
class PlaybackOwnership:
    """The exact playback instance hosting one owned audio artifact."""

    artifact: AudioArtifactOwnership = field(repr=False)
    playback_item_id: str
    playback_id: str

    def __post_init__(self) -> None:
        if not self.playback_item_id.strip():
            raise ValueError("playback_item_id must not be empty")
        if not self.playback_id.strip():
            raise ValueError("playback_id must not be empty")

    @property
    def activation_id(self) -> ActivationId:
        return self.artifact.activation_id

    @property
    def admission(self) -> ExactActivationAdmission:
        return self.artifact.admission

    @property
    def interaction_id(self) -> str:
        return self.artifact.interaction_id

    @property
    def speech_request_id(self) -> str:
        return self.artifact.speech_request_id

    @property
    def output_path(self) -> Path:
        return self.artifact.output_path
