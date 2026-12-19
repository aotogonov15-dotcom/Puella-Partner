"""Offline checks for the character bundled with the development snapshot."""
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QMainWindow

from app.main import _install_character_selection
from app.services.character_profile_loader import CharacterProfileLoader
from app.services.character_session_manager import CharacterSessionManager
from app.widgets.character_panel import CharacterPanel
from scripts import manual_tts_smoke


def test_example_plan_needs_no_private_assets(qapp, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    profile = CharacterProfileLoader.load()
    assert profile.character_id == "akari"
    assert profile.display_name == "あかり"
    assert profile.voice_profile_id is None and profile.character_lora is None
    assert profile.voice is None or (not profile.voice.enabled and not profile.voice.reference_audio)
    tts, voices = Mock(), Mock()
    manager = CharacterSessionManager(tts, voice_profile_loader=voices)
    tts.reset_mock()
    plan = manager.resolve_activation(profile)
    assert plan.voice_profile is None
    assert profile.display_name in plan.instructions
    assert not voices.mock_calls and not tts.mock_calls


def test_menu_offers_audio_only_for_configured_profiles(qapp):
    example = CharacterProfileLoader.load()
    configured = replace(example, character_id="control", display_name="Control",
                         voice_profile_id="test-only")
    window = QMainWindow()
    try:
        _install_character_selection(
            window, example, Mock(), Mock(), SimpleNamespace(is_closing=False),
            catalogue=((example, configured), ()),
        )
        actions = [action.text() for action in window.character_menu.actions()]
        assert actions == [
            "あかり — テキストのみ",
            "Control — 音声",
            "Control — テキストのみ",
        ]
    finally:
        window.close()
        window.deleteLater()


def test_bundled_portrait_renders_outside_the_repo(qapp, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    panel = CharacterPanel()
    try:
        assert panel.image_path.is_file()
        assert not panel.text()
        assert not panel.pixmap().isNull()
    finally:
        panel.close()
        panel.deleteLater()


def test_manual_smoke_requires_an_explicit_recording(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["manual_tts_smoke"])
    app = Mock(side_effect=AssertionError("must fail before Qt or TTS starts"))
    monkeypatch.setattr(manual_tts_smoke, "QCoreApplication", app)

    with pytest.raises(SystemExit) as error:
        manual_tts_smoke.main()

    assert error.value.code == 2
    assert "--reference" in capsys.readouterr().err
    app.assert_not_called()
