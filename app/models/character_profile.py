"""Character profile model used to shape AI replies."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class VoiceConfig:
    """Optional text-to-speech settings for a character."""

    enabled: bool
    reference_audio: str
    settings: dict[str, Any]

    def resolve_reference_audio(self, project_root: Path) -> Path:
        """Resolve the configured private audio path from the project root."""

        return (project_root / self.reference_audio).resolve(strict=False)


@dataclass(frozen=True)
class CharacterProfile:
    """In-app representation of a character's response profile."""

    character_id: str
    display_name: str
    first_person: str
    personality: list[str]
    speaking_style: list[str]
    relationship: str
    response_rules: list[str]
    voice: VoiceConfig | None = None

    def build_instructions(self) -> str:
        """Build OpenAI instructions from this character profile."""
        sections = [
            "あなたはIrodori Partnerのキャラクターとして応答してください。",
            f"キャラクター名: {self.display_name}",
            f"一人称: {self.first_person}",
            f"ユーザーとの関係: {self.relationship}",
            self._format_list("性格", self.personality),
            self._format_list("話し方", self.speaking_style),
            self._format_list("返答ルール", self.response_rules),
        ]
        return "\n\n".join(section for section in sections if section)

    @staticmethod
    def _format_list(title: str, values: list[str]) -> str:
        if not values:
            return ""

        items = "\n".join(f"- {value}" for value in values)
        return f"{title}:\n{items}"
