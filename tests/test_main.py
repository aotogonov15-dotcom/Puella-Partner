from __future__ import annotations

from pathlib import Path

from app import main as app_main
from app.models.character_profile import CharacterProfile, VoiceConfig


class RecordingTtsService:
    def __init__(self) -> None:
        self.preload_requests: list[Path] = []

    def preload(self, reference_audio: Path) -> str:
        self.preload_requests.append(reference_audio)
        return "preload-1"


def make_profile(*, voice_enabled: bool) -> CharacterProfile:
    return CharacterProfile(
        character_id="test",
        display_name="彩音",
        first_person="わたし",
        personality=[],
        speaking_style=[],
        relationship="パートナー",
        response_rules=[],
        voice=VoiceConfig(
            enabled=voice_enabled,
            reference_audio="assets/private/test/reference.wav",
            settings={},
        ),
    )


def test_application_lifecycle_preloads_enabled_voice() -> None:
    service = RecordingTtsService()

    app_main._preload_tts_for_profile(make_profile(voice_enabled=True), service)

    assert service.preload_requests == [
        (app_main.PROJECT_ROOT / "assets/private/test/reference.wav").resolve()
    ]


def test_application_lifecycle_does_not_preload_disabled_voice() -> None:
    service = RecordingTtsService()

    app_main._preload_tts_for_profile(make_profile(voice_enabled=False), service)

    assert service.preload_requests == []
