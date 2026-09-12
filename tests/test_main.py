from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from app import main as app_main
from app.models.character_profile import CharacterProfile, VoiceConfig


class RecordingTtsService:
    def __init__(self) -> None:
        self.preload_requests: list[Path] = []

    def preload(self, reference_audio: Path) -> str:
        self.preload_requests.append(reference_audio)
        return "preload-1"


class RecordingSignal:
    def __init__(self) -> None:
        self.callbacks: list[object] = []

    def connect(self, callback: object) -> None:
        self.callbacks.append(callback)


class RecordingApplication:
    def __init__(self) -> None:
        self.aboutToQuit = RecordingSignal()
        self.quit_on_last_window_closed: bool | None = None

    def setQuitOnLastWindowClosed(self, enabled: bool) -> None:
        self.quit_on_last_window_closed = enabled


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


def test_application_composes_close_coordinator_before_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = RecordingApplication()
    pipeline = object()
    queue = object()
    window = SimpleNamespace(
        speech_pipeline=pipeline,
        audio_playback_queue=queue,
    )
    tts_service = object()
    audio_player = object()
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    class RecordingCoordinator:
        def __init__(self, *args: object, **kwargs: object) -> None:
            calls.append((args, kwargs))
            self.about_to_quit_calls = 0

        def on_about_to_quit(self) -> None:
            self.about_to_quit_calls += 1

    monkeypatch.setattr(app_main, "AppCloseCoordinator", RecordingCoordinator)

    coordinator = app_main._configure_shutdown(  # type: ignore[arg-type]
        app,
        window,
        tts_service,
        audio_player,
    )

    assert app.quit_on_last_window_closed is False
    assert calls == [
        (
            (app, window),
            {
                "pipeline": pipeline,
                "playback_queue": queue,
                "audio_player": audio_player,
                "tts_service": tts_service,
                "parent": app,
            },
        )
    ]
    assert app.aboutToQuit.callbacks == [coordinator.on_about_to_quit]
