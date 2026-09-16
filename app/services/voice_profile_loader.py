"""Load, validate, and resolve persistent voice profiles."""

from __future__ import annotations

import json
import ntpath
import re
from json import JSONDecodeError
from pathlib import Path
from typing import Any

from app.models.character_profile import VoiceConfig
from app.models.voice_profile import (
    NeutralVoiceProfile,
    ResolvedNeutralVoiceProfile,
    ResolvedVoiceProfile,
    VoiceProfile,
    freeze_mapping,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_VOICE_PROFILE_ROOT = PROJECT_ROOT / "config" / "voices"
DEFAULT_PRIVATE_ASSET_ROOT = PROJECT_ROOT / "assets" / "private"
_PROFILE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")


class VoiceProfileError(Exception):
    """Raised when voice product configuration is missing or invalid."""


class AssetPathError(VoiceProfileError):
    """Raised when a configured private asset crosses its allowed boundary."""


class AssetPathResolver:
    """Resolve profile asset paths beneath one stable private asset root."""

    def __init__(self, asset_root: Path | str = DEFAULT_PRIVATE_ASSET_ROOT) -> None:
        self.asset_root = Path(asset_root).expanduser().resolve(strict=False)

    def resolve(self, configured_path: str, *, field_name: str = "asset") -> Path:
        if not isinstance(configured_path, str) or not configured_path.strip():
            raise AssetPathError(f"{field_name}は空でない文字列にしてください。")
        value = configured_path.strip()
        drive, tail = ntpath.splitdrive(value)
        if drive and not tail.startswith(("\\", "/")):
            raise AssetPathError(
                f"{field_name}にWindows drive-relative pathは使用できません。"
            )
        if "://" in value:
            raise AssetPathError(f"{field_name}にはlocal pathを指定してください。")

        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = self.asset_root / candidate
        resolved = candidate.resolve(strict=False)
        if not resolved.is_relative_to(self.asset_root):
            raise AssetPathError(
                f"{field_name}はprivate asset root配下に配置してください。"
            )
        return resolved


class VoiceProfileLoader:
    """Load profiles by ID and freeze their effective runtime configuration."""

    def __init__(
        self,
        profile_root: Path | str = DEFAULT_VOICE_PROFILE_ROOT,
        *,
        asset_root: Path | str = DEFAULT_PRIVATE_ASSET_ROOT,
    ) -> None:
        self.profile_root = Path(profile_root).expanduser().resolve(strict=False)
        self.asset_resolver = AssetPathResolver(asset_root)

    def load(self, voice_profile_id: str) -> VoiceProfile:
        if not isinstance(voice_profile_id, str) or _PROFILE_ID_RE.fullmatch(
            voice_profile_id
        ) is None:
            raise VoiceProfileError("voice_profile_idの形式が正しくありません。")
        path = self.profile_root / f"{voice_profile_id}.json"
        data = self._read_json(path)
        return self._parse(data, path, expected_id=voice_profile_id)

    def resolve(self, profile: VoiceProfile) -> ResolvedVoiceProfile:
        reference = self.asset_resolver.resolve(
            profile.neutral.reference_audio,
            field_name="neutral.reference_audio",
        )
        return ResolvedVoiceProfile(
            voice_profile_id=profile.voice_profile_id,
            revision=profile.revision,
            neutral=ResolvedNeutralVoiceProfile(
                reference_audio=reference,
                preprocessing=freeze_mapping(profile.neutral.preprocessing),
                backend_options=freeze_mapping(profile.neutral.backend_options),
            ),
        )

    def load_resolved(self, voice_profile_id: str) -> ResolvedVoiceProfile:
        return self.resolve(self.load(voice_profile_id))

    @staticmethod
    def resolve_legacy(
        character_id: str,
        voice: VoiceConfig,
        *,
        project_root: Path | str = PROJECT_ROOT,
    ) -> ResolvedVoiceProfile:
        """Translate the temporary inline VoiceConfig into one runtime snapshot."""

        reference = voice.resolve_reference_audio(Path(project_root))
        preprocessing_names = {
            "ref_normalize_db",
            "ref_ensure_max",
            "max_ref_seconds",
        }
        preprocessing = {
            key: value for key, value in voice.settings.items() if key in preprocessing_names
        }
        backend_options = {
            key: value for key, value in voice.settings.items() if key not in preprocessing_names
        }
        return ResolvedVoiceProfile(
            voice_profile_id=f"legacy:{character_id}",
            revision=1,
            neutral=ResolvedNeutralVoiceProfile(
                reference_audio=reference,
                preprocessing=freeze_mapping(preprocessing),
                backend_options=freeze_mapping(backend_options),
            ),
        )

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any]:
        try:
            with path.open("r", encoding="utf-8") as file:
                data = json.load(file)
        except FileNotFoundError as exc:
            raise VoiceProfileError(
                f"音声profile設定ファイルが見つかりません: {path}"
            ) from exc
        except JSONDecodeError as exc:
            raise VoiceProfileError(
                f"音声profile設定ファイルのJSON形式が正しくありません: {path}"
            ) from exc
        except OSError as exc:
            raise VoiceProfileError(
                f"音声profile設定ファイルを読み込めませんでした: {path}"
            ) from exc
        if not isinstance(data, dict):
            raise VoiceProfileError("音声profile設定のrootはobjectにしてください。")
        return data

    @staticmethod
    def _parse(
        data: dict[str, Any],
        path: Path,
        *,
        expected_id: str,
    ) -> VoiceProfile:
        profile_id = data.get("voice_profile_id")
        if profile_id != expected_id:
            raise VoiceProfileError(
                f"voice_profile_idがfile名と一致しません: {path}"
            )
        revision = data.get("revision")
        if (
            not isinstance(revision, int)
            or isinstance(revision, bool)
            or revision <= 0
        ):
            raise VoiceProfileError("revisionは正の整数にしてください。")
        neutral = data.get("neutral")
        if not isinstance(neutral, dict):
            raise VoiceProfileError("neutralはobjectにしてください。")
        reference = neutral.get("reference_audio")
        if not isinstance(reference, str) or not reference.strip():
            raise VoiceProfileError("neutral.reference_audioを指定してください。")
        preprocessing = neutral.get("preprocessing", {})
        backend_options = neutral.get("backend_options", {})
        if not isinstance(preprocessing, dict):
            raise VoiceProfileError("neutral.preprocessingはobjectにしてください。")
        if not isinstance(backend_options, dict):
            raise VoiceProfileError("neutral.backend_optionsはobjectにしてください。")
        try:
            neutral_model = NeutralVoiceProfile.create(
                reference.strip(),
                preprocessing=preprocessing,
                backend_options=backend_options,
            )
        except TypeError as exc:
            raise VoiceProfileError("音声profile設定はJSON互換にしてください。") from exc
        return VoiceProfile(profile_id, revision, neutral_model)

