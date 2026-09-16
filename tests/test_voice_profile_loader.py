from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.models.character_profile import VoiceConfig
from app.models.voice_profile import VoiceProfile
from app.services.voice_profile_loader import (
    AssetPathError,
    AssetPathResolver,
    VoiceProfileError,
    VoiceProfileLoader,
)


def write_voice_profile(
    root: Path,
    profile_id: str = "voice-a",
    *,
    revision: object = 1,
    reference_audio: str = "character-a/reference.wav",
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{profile_id}.json"
    path.write_text(
        json.dumps(
            {
                "voice_profile_id": profile_id,
                "revision": revision,
                "neutral": {
                    "reference_audio": reference_audio,
                    "preprocessing": {
                        "ref_normalize_db": -18.0,
                        "ref_ensure_max": True,
                    },
                    "backend_options": {"seed": 1234},
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def test_voice_profile_loads_and_resolves_valid_neutral_config(tmp_path: Path) -> None:
    profiles = tmp_path / "voices"
    assets = tmp_path / "private"
    reference = assets / "character-a" / "reference.wav"
    reference.parent.mkdir(parents=True)
    reference.write_bytes(b"voice")
    write_voice_profile(profiles)
    loader = VoiceProfileLoader(profiles, asset_root=assets)

    profile = loader.load("voice-a")
    resolved = loader.resolve(profile)

    assert isinstance(profile, VoiceProfile)
    assert profile.revision == 1
    assert resolved.neutral.reference_audio == reference.resolve()
    assert resolved.neutral.effective_settings() == {
        "seed": 1234,
        "ref_normalize_db": -18.0,
        "ref_ensure_max": True,
    }


def test_missing_voice_profile_is_rejected(tmp_path: Path) -> None:
    loader = VoiceProfileLoader(tmp_path / "voices", asset_root=tmp_path / "assets")
    with pytest.raises(VoiceProfileError, match="見つかりません"):
        loader.load("missing")


@pytest.mark.parametrize("revision", [0, -1, True, "1"])
def test_invalid_voice_profile_revision_is_rejected(
    tmp_path: Path, revision: object
) -> None:
    profiles = tmp_path / "voices"
    write_voice_profile(profiles, revision=revision)
    loader = VoiceProfileLoader(profiles, asset_root=tmp_path / "assets")
    with pytest.raises(VoiceProfileError, match="正の整数"):
        loader.load("voice-a")


def test_relative_asset_path_resolves_beneath_root(tmp_path: Path) -> None:
    root = tmp_path / "private"
    assert AssetPathResolver(root).resolve("character-a/reference.wav") == (
        root / "character-a" / "reference.wav"
    ).resolve()


def test_asset_root_traversal_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(AssetPathError, match="root配下"):
        AssetPathResolver(tmp_path / "private").resolve("../outside.wav")


def test_windows_drive_relative_asset_path_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(AssetPathError, match="drive-relative"):
        AssetPathResolver(tmp_path / "private").resolve(r"D:adapter")


def test_absolute_path_is_allowed_only_inside_asset_root(tmp_path: Path) -> None:
    root = (tmp_path / "private").resolve()
    inside = root / "voice" / "reference.wav"
    outside = (tmp_path / "outside.wav").resolve()
    assert AssetPathResolver(root).resolve(str(inside)) == inside
    with pytest.raises(AssetPathError, match="root配下"):
        AssetPathResolver(root).resolve(str(outside))


def test_persistent_profile_does_not_serialize_resolved_private_path(
    tmp_path: Path,
) -> None:
    profiles = tmp_path / "voices"
    assets = (tmp_path / "private").resolve()
    write_voice_profile(profiles)
    loader = VoiceProfileLoader(profiles, asset_root=assets)
    profile = loader.load("voice-a")
    resolved = loader.resolve(profile)

    serialized = profile.to_persistent_dict()

    assert serialized["neutral"]["reference_audio"] == "character-a/reference.wav"
    assert str(resolved.neutral.reference_audio) not in json.dumps(serialized)


def test_legacy_inline_voice_translates_to_ephemeral_resolved_profile(
    tmp_path: Path,
) -> None:
    reference = tmp_path / "assets" / "private" / "a.wav"
    reference.parent.mkdir(parents=True)
    reference.write_bytes(b"voice")
    legacy = VoiceConfig(
        enabled=True,
        reference_audio="assets/private/a.wav",
        settings={"seed": 7, "max_ref_seconds": 12.0},
    )

    resolved = VoiceProfileLoader.resolve_legacy(
        "character-a", legacy, project_root=tmp_path
    )

    assert resolved.voice_profile_id == "legacy:character-a"
    assert resolved.neutral.reference_audio == reference.resolve()
    assert resolved.neutral.effective_settings() == {
        "seed": 7,
        "max_ref_seconds": 12.0,
    }

