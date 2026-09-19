"""Product-level character activation values.

The values in this module deliberately stop before CharacterSession or TTS
runtime realization.  They freeze the product inputs accepted for one
activation attempt so later callbacks never need to re-read mutable profile
configuration.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TypeAlias
from uuid import uuid4

from app.models.character_profile import CharacterProfile
from app.models.character_session import ResolvedCharacterLora
from app.models.voice_profile import (
    ResolvedNeutralVoiceProfile,
    ResolvedVoiceProfile,
    freeze_mapping,
)


@dataclass(frozen=True, slots=True)
class ActivationId:
    """Opaque runtime-only identity for one accepted activation attempt."""

    value: str

    @classmethod
    def create(cls) -> ActivationId:
        return cls(uuid4().hex)


@dataclass(frozen=True, slots=True)
class CharacterActivationPlan:
    """Immutable product inputs captured before an activation is accepted.

    ``voice_profile is None`` explicitly represents a text-only character.
    Voice/profile resolution and compatibility validation remain the
    responsibility of the existing loaders and lifecycle owners.
    """

    character_id: str
    display_name: str
    instructions: str
    voice_profile: ResolvedVoiceProfile | None
    character_lora: ResolvedCharacterLora | None

    def __post_init__(self) -> None:
        if not self.character_id.strip():
            raise ValueError("character_id must not be empty")
        if not self.display_name.strip():
            raise ValueError("display_name must not be empty")
        if self.voice_profile is None and self.character_lora is not None:
            raise ValueError("a text-only activation cannot carry a character LoRA")

        voice_profile = self.voice_profile
        if voice_profile is not None:
            object.__setattr__(
                self,
                "voice_profile",
                ResolvedVoiceProfile(
                    voice_profile_id=voice_profile.voice_profile_id,
                    revision=voice_profile.revision,
                    neutral=ResolvedNeutralVoiceProfile(
                        reference_audio=Path(
                            voice_profile.neutral.reference_audio
                        ),
                        preprocessing=freeze_mapping(
                            voice_profile.neutral.preprocessing
                        ),
                        backend_options=freeze_mapping(
                            voice_profile.neutral.backend_options
                        ),
                    ),
                ),
            )

        character_lora = self.character_lora
        if character_lora is not None:
            object.__setattr__(
                self,
                "character_lora",
                ResolvedCharacterLora(
                    path=Path(character_lora.path),
                    backend=character_lora.backend,
                    base_model_id=character_lora.base_model_id,
                ),
            )

    @classmethod
    def from_resolved_profile(
        cls,
        profile: CharacterProfile,
        *,
        voice_profile: ResolvedVoiceProfile | None,
        character_lora: ResolvedCharacterLora | None = None,
    ) -> CharacterActivationPlan:
        """Freeze an already resolved profile without doing lifecycle work."""

        return cls(
            character_id=profile.character_id,
            display_name=profile.display_name,
            instructions=profile.build_instructions(),
            voice_profile=voice_profile,
            character_lora=character_lora,
        )

    @property
    def is_text_only(self) -> bool:
        return self.voice_profile is None


@dataclass(frozen=True, slots=True)
class ActivationTarget:
    activation_id: ActivationId
    character_id: str
    display_name: str


@dataclass(frozen=True, slots=True)
class CharacterDisplay:
    character_id: str
    display_name: str


@dataclass(frozen=True, slots=True)
class ActivationOperation:
    target: ActivationTarget
    stage: str


@dataclass(frozen=True, slots=True)
class ActivationError:
    code: str
    stage: str
    reason: str | None = None
    message: str = ""


@dataclass(frozen=True, slots=True)
class ActivationFailure:
    target: ActivationTarget
    error: ActivationError

    @property
    def activation_id(self) -> ActivationId:
        return self.target.activation_id


class ActivationCleanupStatus(str, Enum):
    """Reported cleanup fact; the coordinator does not perform cleanup."""

    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    COMPLETE = "complete"


class ProductActivationState(str, Enum):
    NO_CHARACTER = "no_character"
    ACTIVATING = "activating"
    ACTIVE = "active"
    TEXT_ONLY = "text_only"
    FAILED = "failed"
    SHUTTING_DOWN = "shutting_down"


@dataclass(frozen=True, slots=True)
class NoCharacterSnapshot:
    state: ProductActivationState = field(
        default=ProductActivationState.NO_CHARACTER,
        init=False,
    )


@dataclass(frozen=True, slots=True)
class ActivatingSnapshot:
    target: ActivationTarget
    stage: str
    from_display: CharacterDisplay | None
    state: ProductActivationState = field(
        default=ProductActivationState.ACTIVATING,
        init=False,
    )


@dataclass(frozen=True, slots=True)
class ActiveSnapshot:
    character: ActivationTarget
    state: ProductActivationState = field(
        default=ProductActivationState.ACTIVE,
        init=False,
    )


@dataclass(frozen=True, slots=True)
class TextOnlySnapshot:
    character: ActivationTarget
    state: ProductActivationState = field(
        default=ProductActivationState.TEXT_ONLY,
        init=False,
    )


@dataclass(frozen=True, slots=True)
class FailedSnapshot:
    failure: ActivationFailure
    cleanup_status: ActivationCleanupStatus
    from_display: CharacterDisplay | None
    state: ProductActivationState = field(
        default=ProductActivationState.FAILED,
        init=False,
    )


@dataclass(frozen=True, slots=True)
class ShuttingDownSnapshot:
    state: ProductActivationState = field(
        default=ProductActivationState.SHUTTING_DOWN,
        init=False,
    )


ProductActivationSnapshot: TypeAlias = (
    NoCharacterSnapshot
    | ActivatingSnapshot
    | ActiveSnapshot
    | TextOnlySnapshot
    | FailedSnapshot
    | ShuttingDownSnapshot
)
