"""Application entry point for Irodori Partner."""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from app.main_window import MainWindow
from app.models.character_profile import CharacterProfile
from app.services.audio_player import AudioPlayer
from app.services.character_profile_loader import (
    CharacterProfileError,
    load_character_profile,
)
from app.services.tts_service import TtsService


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _preload_tts_for_profile(
    character_profile: CharacterProfile,
    tts_service: TtsService,
) -> None:
    """Start TTS preparation explicitly from the application lifecycle."""

    voice = character_profile.voice
    if voice is None or not voice.enabled:
        return
    tts_service.preload(voice.resolve_reference_audio(PROJECT_ROOT))


def main() -> int:
    app = QApplication(sys.argv)
    try:
        character_profile = load_character_profile()
    except CharacterProfileError as exc:
        QMessageBox.critical(
            None,
            "起動エラー",
            f"キャラクター設定を読み込めませんでした。\n{exc}",
        )
        return 1

    tts_service = TtsService(parent=app)
    audio_player = AudioPlayer(parent=app)
    app.aboutToQuit.connect(tts_service.shutdown_and_wait)

    window = MainWindow(
        character_profile=character_profile,
        tts_service=tts_service,
        audio_player=audio_player,
    )
    window.show()
    QTimer.singleShot(
        0,
        lambda: _preload_tts_for_profile(character_profile, tts_service),
    )
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
