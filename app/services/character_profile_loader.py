"""Load and validate character profile JSON files."""

from __future__ import annotations

import json
from json import JSONDecodeError
from pathlib import Path
from typing import Any

from app.models.character_profile import CharacterProfile


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CHARACTER_PROFILE_PATH = PROJECT_ROOT / "config" / "characters" / "madoka.json"


class CharacterProfileError(Exception):
    """Raised when a character profile cannot be loaded."""


class CharacterProfileLoader:
    """Load a character profile from JSON."""

    REQUIRED_KEYS = (
        "character_id",
        "display_name",
        "first_person",
        "personality",
        "speaking_style",
        "relationship",
        "response_rules",
    )
    REQUIRED_TEXT_KEYS = ("character_id", "display_name", "first_person")
    LIST_KEYS = ("personality", "speaking_style", "response_rules")

    @classmethod
    def load(cls, path: Path | str = DEFAULT_CHARACTER_PROFILE_PATH) -> CharacterProfile:
        profile_path = Path(path)
        data = cls._read_json(profile_path)
        cls._validate(data, profile_path)
        return CharacterProfile(
            character_id=data["character_id"],
            display_name=data["display_name"],
            first_person=data["first_person"],
            personality=list(data["personality"]),
            speaking_style=list(data["speaking_style"]),
            relationship=data["relationship"],
            response_rules=list(data["response_rules"]),
        )

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any]:
        try:
            with path.open("r", encoding="utf-8") as file:
                data = json.load(file)
        except FileNotFoundError as exc:
            raise CharacterProfileError(
                f"キャラクター設定ファイルが見つかりません: {path}"
            ) from exc
        except JSONDecodeError as exc:
            raise CharacterProfileError(
                f"キャラクター設定ファイルのJSON形式が正しくありません: {path}"
            ) from exc
        except OSError as exc:
            raise CharacterProfileError(
                f"キャラクター設定ファイルを読み込めませんでした: {path}"
            ) from exc

        if not isinstance(data, dict):
            raise CharacterProfileError(
                f"キャラクター設定ファイルのルートはオブジェクトにしてください: {path}"
            )
        return data

    @classmethod
    def _validate(cls, data: dict[str, Any], path: Path) -> None:
        for key in cls.REQUIRED_KEYS:
            if key not in data:
                raise CharacterProfileError(
                    f"キャラクター設定ファイルに必須項目がありません: {key} ({path})"
                )

        for key in cls.REQUIRED_TEXT_KEYS:
            value = data[key]
            if not isinstance(value, str) or not value.strip():
                raise CharacterProfileError(
                    f"キャラクター設定項目は空でない文字列にしてください: {key} ({path})"
                )

        if not isinstance(data["relationship"], str):
            raise CharacterProfileError(
                f"キャラクター設定項目は文字列にしてください: relationship ({path})"
            )

        for key in cls.LIST_KEYS:
            value = data[key]
            if not isinstance(value, list):
                raise CharacterProfileError(
                    f"キャラクター設定項目は文字列の配列にしてください: {key} ({path})"
                )
            if not all(isinstance(item, str) for item in value):
                raise CharacterProfileError(
                    f"キャラクター設定項目は文字列の配列にしてください: {key} ({path})"
                )


def load_character_profile(path: Path | str = DEFAULT_CHARACTER_PROFILE_PATH) -> CharacterProfile:
    """Load a character profile from JSON."""
    return CharacterProfileLoader.load(path)
