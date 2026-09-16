from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.models.character_profile import (
    CharacterLoraCompatibility,
    CharacterLoraConfig,
    CharacterProfile,
    VoiceConfig,
)
from app.services.character_profile_loader import (
    CharacterProfileError,
    CharacterProfileLoader,
)


def valid_profile_data() -> dict[str, object]:
    return {
        "character_id": "madoka",
        "display_name": "まどか",
        "first_person": "わたし",
        "personality": ["優しい", "親しみやすい"],
        "speaking_style": ["自然な日本語で話す"],
        "relationship": "ユーザーに寄り添うパートナー",
        "response_rules": ["短めに返す"],
    }


def write_profile(path: Path, data: dict[str, object]) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_character_profile_loader_loads_valid_json(tmp_path: Path) -> None:
    path = tmp_path / "madoka.json"
    write_profile(path, valid_profile_data())

    profile = CharacterProfileLoader.load(path)

    assert profile == CharacterProfile(
        character_id="madoka",
        display_name="まどか",
        first_person="わたし",
        personality=["優しい", "親しみやすい"],
        speaking_style=["自然な日本語で話す"],
        relationship="ユーザーに寄り添うパートナー",
        response_rules=["短めに返す"],
    )


def test_character_profile_loader_rejects_invalid_json(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text("{", encoding="utf-8")

    with pytest.raises(CharacterProfileError):
        CharacterProfileLoader.load(path)


def test_character_profile_loader_rejects_missing_required_key(
    tmp_path: Path,
) -> None:
    path = tmp_path / "missing.json"
    data = valid_profile_data()
    del data["display_name"]
    write_profile(path, data)

    with pytest.raises(CharacterProfileError):
        CharacterProfileLoader.load(path)


@pytest.mark.parametrize("key", ["character_id", "display_name", "first_person"])
def test_character_profile_loader_rejects_empty_required_text(
    tmp_path: Path,
    key: str,
) -> None:
    path = tmp_path / f"{key}.json"
    data = valid_profile_data()
    data[key] = " "
    write_profile(path, data)

    with pytest.raises(CharacterProfileError):
        CharacterProfileLoader.load(path)


def test_character_profile_loader_rejects_non_string_relationship(
    tmp_path: Path,
) -> None:
    path = tmp_path / "relationship.json"
    data = valid_profile_data()
    data["relationship"] = ["友達"]
    write_profile(path, data)

    with pytest.raises(CharacterProfileError):
        CharacterProfileLoader.load(path)


@pytest.mark.parametrize("key", ["personality", "speaking_style", "response_rules"])
def test_character_profile_loader_rejects_non_list_values(
    tmp_path: Path,
    key: str,
) -> None:
    path = tmp_path / f"{key}.json"
    data = valid_profile_data()
    data[key] = "優しい"
    write_profile(path, data)

    with pytest.raises(CharacterProfileError):
        CharacterProfileLoader.load(path)


@pytest.mark.parametrize("key", ["personality", "speaking_style", "response_rules"])
def test_character_profile_loader_rejects_non_string_list_items(
    tmp_path: Path,
    key: str,
) -> None:
    path = tmp_path / f"{key}.json"
    data = valid_profile_data()
    data[key] = ["優しい", 1]
    write_profile(path, data)

    with pytest.raises(CharacterProfileError):
        CharacterProfileLoader.load(path)


def test_character_profile_build_instructions_includes_profile_content() -> None:
    profile = CharacterProfile(
        character_id="madoka",
        display_name="まどか",
        first_person="わたし",
        personality=["優しい"],
        speaking_style=["短く自然に話す"],
        relationship="ユーザーに寄り添うパートナー",
        response_rules=["長文にしすぎない"],
    )

    instructions = profile.build_instructions()

    assert "まどか" in instructions
    assert "わたし" in instructions
    assert "優しい" in instructions
    assert "短く自然に話す" in instructions
    assert "ユーザーに寄り添うパートナー" in instructions
    assert "長文にしすぎない" in instructions


def test_character_profile_loader_loads_optional_voice_config(tmp_path: Path) -> None:
    path = tmp_path / "madoka.json"
    data = valid_profile_data()
    data["voice"] = {
        "enabled": True,
        "reference_audio": "assets/private/madoka/reference.wav",
        "settings": {"seed": 4321},
    }
    write_profile(path, data)

    profile = CharacterProfileLoader.load(path)

    assert profile.voice == VoiceConfig(
        enabled=True,
        reference_audio="assets/private/madoka/reference.wav",
        settings={"seed": 4321},
    )
    assert profile.voice.resolve_reference_audio(tmp_path) == (
        tmp_path / "assets" / "private" / "madoka" / "reference.wav"
    ).resolve()


def test_character_profile_without_voice_uses_text_only(tmp_path: Path) -> None:
    path = tmp_path / "madoka.json"
    write_profile(path, valid_profile_data())

    profile = CharacterProfileLoader.load(path)

    assert profile.voice is None


def test_disabled_voice_may_omit_reference_audio(tmp_path: Path) -> None:
    path = tmp_path / "madoka.json"
    data = valid_profile_data()
    data["voice"] = {"enabled": False}
    write_profile(path, data)

    profile = CharacterProfileLoader.load(path)

    assert profile.voice == VoiceConfig(enabled=False, reference_audio="", settings={})


def test_voice_reference_audio_must_be_relative(tmp_path: Path) -> None:
    path = tmp_path / "madoka.json"
    data = valid_profile_data()
    data["voice"] = {
        "enabled": True,
        "reference_audio": str((tmp_path / "private.wav").resolve()),
    }
    write_profile(path, data)

    with pytest.raises(CharacterProfileError, match="相対path"):
        CharacterProfileLoader.load(path)


def test_voice_reference_audio_cannot_escape_project_root(tmp_path: Path) -> None:
    path = tmp_path / "madoka.json"
    data = valid_profile_data()
    data["voice"] = {
        "enabled": True,
        "reference_audio": "../private.wav",
    }
    write_profile(path, data)

    with pytest.raises(CharacterProfileError, match="project root外"):
        CharacterProfileLoader.load(path)


@pytest.mark.skipif(os.name != "nt", reason="Windows path semantics")
@pytest.mark.parametrize(
    "reference_audio",
    [r"\Windows\voice.wav", r"D:voice.wav"],
)
def test_voice_reference_rejects_windows_rooted_and_drive_relative_paths(
    tmp_path: Path,
    reference_audio: str,
) -> None:
    path = tmp_path / "madoka.json"
    data = valid_profile_data()
    data["voice"] = {
        "enabled": True,
        "reference_audio": reference_audio,
    }
    write_profile(path, data)

    with pytest.raises(CharacterProfileError, match="相対path"):
        CharacterProfileLoader.load(path)


def test_voice_reference_rejects_symlink_that_resolves_outside_root(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "project"
    outside_root = tmp_path / "outside"
    project_root.mkdir()
    outside_root.mkdir()
    (outside_root / "reference.wav").write_bytes(b"fake")
    link = project_root / "private-link"
    try:
        link.symlink_to(outside_root, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")

    voice = VoiceConfig(
        enabled=True,
        reference_audio="private-link/reference.wav",
        settings={},
    )

    with pytest.raises(ValueError, match="project root配下"):
        voice.resolve_reference_audio(project_root)


@pytest.mark.parametrize(
    ("voice", "message"),
    [
        ([], "オブジェクト"),
        ({"enabled": "yes"}, "boolean"),
        ({"enabled": True, "reference_audio": ""}, "参照音声"),
        (
            {
                "enabled": True,
                "reference_audio": "assets/private/reference.wav",
                "settings": [],
            },
            "voice.settings",
        ),
    ],
)
def test_invalid_voice_config_is_rejected(
    tmp_path: Path,
    voice: object,
    message: str,
) -> None:
    path = tmp_path / "madoka.json"
    data = valid_profile_data()
    data["voice"] = voice
    write_profile(path, data)

    with pytest.raises(CharacterProfileError, match=message):
        CharacterProfileLoader.load(path)


def test_character_profile_loads_voice_profile_and_lora_compatibility(
    tmp_path: Path,
) -> None:
    path = tmp_path / "character.json"
    data = valid_profile_data()
    data.update(
        {
            "voice_profile_id": "voice-a",
            "character_lora": {
                "asset": "character-a/lora",
                "compatibility": {
                    "backend": "irodori",
                    "base_model_id": "Aratako/Irodori-TTS-500M-v3",
                },
            },
        }
    )
    write_profile(path, data)

    profile = CharacterProfileLoader.load(path)

    assert profile.voice_profile_id == "voice-a"
    assert profile.character_lora == CharacterLoraConfig(
        asset="character-a/lora",
        compatibility=CharacterLoraCompatibility(
            backend="irodori",
            base_model_id="Aratako/Irodori-TTS-500M-v3",
        ),
    )
    assert "character_session_id" not in profile.to_persistent_dict()
    assert "runtime_generation" not in profile.to_persistent_dict()
    assert "prepared_voice_id" not in profile.to_persistent_dict()


@pytest.mark.parametrize(
    "character_lora",
    [
        {},
        {"asset": "a"},
        {"asset": "a", "compatibility": {}},
        {
            "asset": "a",
            "compatibility": {"backend": "irodori", "base_model_id": ""},
        },
    ],
)
def test_invalid_character_lora_schema_is_rejected(
    tmp_path: Path, character_lora: object
) -> None:
    path = tmp_path / "character.json"
    data = valid_profile_data()
    data["character_lora"] = character_lora
    write_profile(path, data)

    with pytest.raises(CharacterProfileError, match="character_lora"):
        CharacterProfileLoader.load(path)
