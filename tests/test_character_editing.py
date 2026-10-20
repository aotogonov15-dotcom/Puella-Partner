"""Character作成・編集の原文保存、Qt/Fake、既存identity/終了契約。"""

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QLockFile, QMimeData, QObject, QStandardPaths, Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox
from shiboken6 import isValid

from app.main import compose_persistent_application, compose_startup_application
from app.models.character_profile import PROFILE_TEXT_FIELDS
from app.services.audio_player import AudioPlayer
from app.services.character_profile_loader import CharacterProfileError, CharacterProfileLoader
from app.services.character_profiles import (CharacterProfiles, ProfileSaveResult, SaveState,
    MAX_PROFILE_FILE_BYTES, ProfileCapacityError, encode_profile, profile_filename, profile_usage_error)
from app.services.conversation_store import ConversationStore
from app.services.tts_service import TtsService
from app.services.user_settings import ConversationRef
from app.widgets.character_editor import CharacterEditor, ExactTextEdit
from test_main import make_profile
from test_main_window import FakeChatService
from test_persistent_startup import wait_for, rows
from test_product_composition import Provider


def repository(tmp_path, profile=None):
    return CharacterProfiles(tmp_path / "characters", [profile or make_profile(voice_enabled=False)])


def named(snapshot, name="新しいキャラクター"):
    data = deepcopy(snapshot.data)
    data["display_name"] = name
    return data


@pytest.mark.parametrize("size", [10_000, 50_000])
def test_long_unicode_source_roundtrip_override_and_unknown_fields(tmp_path, size):
    profile = replace(make_profile(voice_enabled=False), detailed_prompt="旧設定")
    repo = repository(tmp_path, profile)
    original = repo.entries[profile.character_id]
    data = named(original)
    unit = "日本語🌸\r\n\n記号[]{}\\\t\u00a0\u2028\u2029"
    raw = (unit * (size // len(unit) + 1))[:size]
    data.update(detailed_prompt=raw, custom_future_field={"preserved": ["値"]})
    result = repo.save(original, data)
    assert result.state is SaveState.CONFIRMED
    restored = repository(tmp_path, profile)
    entry = restored.entries[profile.character_id]
    assert entry.profile.detailed_prompt == raw and entry.data == data
    assert raw in entry.profile.build_instructions()
    assert profile_usage_error(entry.profile) is None
    assert restored.profiles == (entry.profile,) and entry.profile.character_id == profile.character_id
    assert profile.detailed_prompt == "旧設定"  # bundled data was not mutated


def test_new_minimal_profile_unique_id_and_conflict_are_not_replayed(tmp_path):
    repo = repository(tmp_path)
    original = repo.new_snapshot("new-character")
    first = repo.save(original, named(original))
    assert first.state is SaveState.CONFIRMED
    second = repo.save(original, named(original, "別の名前"))
    assert second.state is SaveState.CONFLICT
    assert repo.inspect("new-character").profile.display_name == "新しいキャラクター"
    assert repo.entries["test"].profile.character_id == "test"
    assert repo.save(first.snapshot, dict(named(first.snapshot), character_id="test")).state is SaveState.FAILED


@pytest.mark.parametrize("raw", [b"{", b'{"character_id":"test","character_id":"test"}', b'[]'])
def test_corrupt_override_fails_closed_without_bundled_fallback(tmp_path, raw):
    repo = repository(tmp_path)
    repo.root.mkdir()
    (repo.root / profile_filename("test")).write_bytes(raw)
    before = (repo.root / profile_filename("test")).read_bytes()
    repo.reload()
    assert not repo.available and not repo.profiles and repo.diagnostics
    assert (repo.root / profile_filename("test")).read_bytes() == before


def test_invalid_or_duplicate_user_identity_blocks_namespace(tmp_path):
    repo = repository(tmp_path)
    repo.root.mkdir()
    raw = json.dumps(make_profile(voice_enabled=False).to_persistent_dict()).encode()
    (repo.root / profile_filename("test")).write_bytes(raw)
    (repo.root / "duplicate.json").write_bytes(raw)
    repo.reload()
    assert not repo.available and not repo.profiles


def test_atomic_publication_failure_preserves_original_and_reports_unknown(tmp_path, monkeypatch):
    repo = repository(tmp_path)
    original = repo.entries["test"]
    first = repo.save(original, named(original))
    path = repo.root / profile_filename("test")
    before = path.read_bytes()
    import app.services.character_profiles as module
    def failed_replace(*_args):
        raise OSError("synthetic publication failure")
    monkeypatch.setattr(module.os, "replace", failed_replace)
    result = repo.save(first.snapshot, named(first.snapshot, "変更"))
    assert result.state is SaveState.UNKNOWN and path.read_bytes() == before
    assert not list(repo.root.glob(".profile-*.tmp"))


def test_two_loaded_editors_compare_exact_revision_and_preserve_unknown_fields(tmp_path):
    repo = repository(tmp_path)
    a = repo.entries["test"]
    first = repo.save(a, dict(named(a), extra="preserved"))
    other = repository(tmp_path).entries["test"]
    data = named(first.snapshot, "先に保存")
    assert repo.save(first.snapshot, data).state is SaveState.CONFIRMED
    assert repo.save(other, named(other, "遅い保存")).state is SaveState.CONFLICT
    assert repo.inspect("test").data["extra"] == "preserved"


def test_busy_process_lock_and_invalid_utf8_do_not_publish(tmp_path):
    repo = repository(tmp_path)
    original = repo.new_snapshot("new")
    invalid = dict(named(original), detailed_prompt="\ud800")
    assert repo.save(original, invalid).state is SaveState.FAILED and not repo.root.exists()
    repo.root.mkdir()
    lock = QLockFile(str(repo.root / ".profiles.lock"))
    assert lock.tryLock(0)
    try:
        assert repo.save(original, named(original)).state is SaveState.CONFLICT
        assert not list(repo.root.glob("*.json"))
    finally:
        lock.unlock()


def test_existing_voice_lora_and_future_values_survive_text_only_edit(qapp, tmp_path):
    data = make_profile(voice_enabled=True).to_persistent_dict()
    data.update(voice_profile_id="synthetic-voice", character_lora={"asset": "synthetic/lora",
        "compatibility": {"backend": "irodori", "base_model_id": "synthetic-base"}}, future={"key": ["値"]})
    profile = CharacterProfileLoader.from_data(data, tmp_path)
    repo = repository(tmp_path, profile)
    first = repo.save(repo.entries["test"], data)
    dialog = CharacterEditor(first.snapshot)
    dialog.fields["summary"].setPlainText("概要だけ変更")
    result = repo.save(first.snapshot, dialog.data())
    assert result.state is SaveState.CONFIRMED
    for key in ("voice", "voice_profile_id", "character_lora", "future"):
        assert result.snapshot.data[key] == data[key]
    dialog.deleteLater()


def test_storage_capacity_boundary_is_bytes_not_persona_or_character_count(tmp_path):
    data = {"detailed_prompt": ""}
    overhead = len(encode_profile(data))
    data["detailed_prompt"] = "a" * (MAX_PROFILE_FILE_BYTES - overhead)
    assert len(encode_profile(data)) == MAX_PROFILE_FILE_BYTES
    data["detailed_prompt"] += "日"
    with pytest.raises(ProfileCapacityError):
        encode_profile(data)
    repo = repository(tmp_path)
    repo.root.mkdir()
    path = repo.root / profile_filename("test")
    path.write_bytes(b" " * (MAX_PROFILE_FILE_BYTES + 1))
    repo.reload()
    assert not repo.available and not repo.profiles


def test_default_root_is_fixed_local_identity_and_does_not_create_files(tmp_path, monkeypatch):
    from app.services.character_profiles import user_character_root
    local = tmp_path / "AppData" / "Local"
    monkeypatch.setattr(QStandardPaths, "writableLocation", lambda _kind: str(local))
    assert user_character_root() == local / "PuellaPartner" / "characters"
    assert not local.exists()
    monkeypatch.setattr(QStandardPaths, "writableLocation", lambda _kind: str(tmp_path / "unexpected"))
    with pytest.raises(ValueError):
        user_character_root()


def test_non_finite_json_constant_is_not_accepted_as_user_profile(tmp_path):
    repo = repository(tmp_path)
    repo.root.mkdir()
    data = make_profile(voice_enabled=False).to_persistent_dict()
    data["future"] = float("nan")
    (repo.root / profile_filename("test")).write_text(json.dumps(data), encoding="utf-8")
    repo.reload()
    assert not repo.available and not repo.profiles


@pytest.mark.parametrize("key", list(PROFILE_TEXT_FIELDS))
def test_optional_text_validation_is_additive(tmp_path, key):
    data = make_profile(voice_enabled=False).to_persistent_dict()
    data[key] = ["invalid"]
    with pytest.raises(CharacterProfileError):
        CharacterProfileLoader.from_data(data, tmp_path)


def test_exact_editor_paste_native_edit_copy_and_reload(qapp):
    widget = ExactTextEdit()
    raw = "日本語🌸\r\nCR\rLF\nNBSP\u00a0区切り\u2028段落\u2029終わり"
    mime = QMimeData()
    mime.setText(raw)
    widget.insertFromMimeData(mime)
    assert widget.toPlainText() == raw
    widget.moveCursor(QTextCursor.MoveOperation.End)
    widget.textCursor().insertText(" edited")
    assert widget.toPlainText() == raw + " edited"
    widget.selectAll()
    assert widget.createMimeDataFromSelection().text() == raw + " edited"
    widget.setPlainText(raw)
    widget.moveCursor(QTextCursor.MoveOperation.Start)
    widget.textCursor().insertText("prefix ")
    assert widget.toPlainText() == "prefix " + raw
    widget.setPlainText("\r")
    widget.moveCursor(QTextCursor.MoveOperation.End)
    widget.insertPlainText("\n")
    widget.textCursor().insertText("typed")
    assert widget.toPlainText() == "\r\ntyped"
    widget.setPlainText(raw)
    widget.selectAll()
    widget.insertPlainText("replacement")
    widget.undo()
    assert widget.toPlainText() == raw
    widget.redo()
    assert widget.toPlainText() == "replacement"
    widget.undo()
    widget.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClicks(widget, "abc")
    assert widget.toPlainText() == raw + "abc"
    widget.undo()
    assert widget.toPlainText() == raw
    widget.redo()
    assert widget.toPlainText() == raw + "abc"
    widget.deleteLater()


def test_wizard_required_name_optional_skip_back_review_and_cancel(qapp, tmp_path, monkeypatch):
    repo = repository(tmp_path)
    dialog = CharacterEditor(repo.new_snapshot("new"), creating=True)
    dialog.next.click()
    assert dialog.pages.currentIndex() == 0 and "キャラクター名" in dialog.message.text()
    dialog.fields["display_name"].setText("作成")
    dialog.next.click()
    dialog.next.click()
    raw = "長文🌸\r\n" * 5_000
    dialog.fields["detailed_prompt"].setPlainText(raw)
    dialog.back.click()
    dialog.back.click()
    assert dialog.fields["detailed_prompt"].toPlainText() == raw
    dialog.go(3)
    assert "利用できません" in dialog.message.text()
    assert dialog.data()["detailed_prompt"] == raw
    dialog.go(2)
    assert dialog.fields["detailed_prompt"].toPlainText() == raw
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.No)
    dialog.show()
    dialog.reject()
    assert dialog.isVisible()
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.Yes)
    dialog.reject()
    assert not dialog.isVisible() and not repo.root.exists()
    dialog.deleteLater()


@pytest.fixture
def character_product(qapp, tmp_path, monkeypatch):
    made = []
    def make(persistent=False, *, repo=None, provider=None):
        directory = tmp_path / str(len(made))
        directory.mkdir()
        repo = repo or repository(directory)
        profile = make_profile(voice_enabled=False)
        tts = TtsService(output_dir=directory / "wav", parent=qapp)
        player = AudioPlayer(audio_output=QObject(), parent=qapp)
        provider = provider or (Provider() if persistent else FakeChatService(replies=["fake reply"] * 10))
        if not persistent:
            provider.calls = provider.requests
        options = dict(settings_path=directory / "settings.ini", character_repository=repo,
                       character_catalogue=(repo.profiles, repo.diagnostics), chat_service=provider,
                       tts_service=tts, audio_player=player)
        store = ConversationStore(app_root=directory / "PuellaPartner") if persistent else None
        factory = compose_persistent_application if persistent else compose_startup_application
        if persistent:
            options["persistence_store"] = store
        window, close, sessions, orchestrator = factory(qapp, profile, **options)
        quit_calls = []
        qapp.quit = lambda: quit_calls.append(True)
        s = getattr(window, "persistent_startup", None) or window.application_startup
        env = SimpleNamespace(window=window, close=close, sessions=sessions, orchestrator=orchestrator,
            s=s, store=store, repo=repo, editor=window.character_editing, provider=provider,
            quit_calls=quit_calls, tts=tts, player=player, p=window.persistence_product)
        made.append(env)
        window.show()
        wait_for(lambda: s.settings is not None)
        if persistent:
            wait_for(lambda: s._start_result is not None)
        if s.page == "title":
            s.continue_title()
        wait_for(lambda: s.page == "home")
        return env
    yield make
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.Yes)
    for env in reversed(made):
        if not isValid(env.window):
            continue
        env.window.message_input.clear()
        env.editor.request_close()
        qapp.quit = lambda env=env: env.quit_calls.append(True)
        env.close.request_close()
        wait_for(lambda: env.editor.settled and bool(env.quit_calls))
        if env.p is None:
            for native in (env.window, env.sessions, env.orchestrator, env.close, env.tts, env.player):
                if isValid(native):
                    native.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def open_named(env, name="新規"):
    env.editor.open()
    dialog = env.editor.dialog
    assert dialog is not None
    dialog.fields["display_name"].setText(name)
    dialog.go(3)
    return dialog


def save_dialog(env, dialog):
    identity = dialog.snapshot.profile.character_id
    dialog.save.click()
    wait_for(lambda: env.editor.dialog is None)
    return env.repo.entries[identity].profile


@pytest.mark.parametrize("persistent", [False, True])
def test_minimal_create_select_fake_conversation_and_edit_same_identity(character_product, persistent):
    env = character_product(persistent)
    dialog = open_named(env)
    identity = dialog.snapshot.profile.character_id
    profile = save_dialog(env, dialog)
    assert profile.character_id == identity != "test" and profile.first_person == "わたし"
    assert len(env.window.character_profiles) == 2
    if not persistent:
        assert env.window.persistence_product is None and env.window.conversation_binding is None
    env.s.select_character(profile)
    if persistent:
        wait_for(lambda: env.s.page == "create_main")
        env.s.create_main()
    wait_for(lambda: env.s.sending_ready if persistent else env.window.accepts_new_interactions)
    old_activation = env.window.chat_activation
    cid = env.p.binding.selection.conversation.conversation_id if persistent else None
    env.window.message_input.setText("synthetic before edit")
    env.window.send_current_message()
    wait_for(lambda: len(env.provider.calls) == 1 and env.window.chat_quiescent)
    if persistent:
        wait_for(lambda: len(rows(env)) == 1 and rows(env)[0][1] == "SUCCEEDED")
        wait_for(lambda: not env.p.ux.snapshot().needs_attention)
        assert env.provider.calls[0].instructions == profile.build_instructions()
    else:
        assert env.provider.instructions[0] == profile.build_instructions()
    env.s.character_selection()
    assert env.s.page == "characters"
    env.editor.open(profile)
    edit = env.editor.dialog
    edit.fields["detailed_prompt"].setPlainText("再編集の設定🌸\r\n原文")
    edit.fields["personality"].setPlainText("明るい\n慎重")
    edit.go(3)
    updated = save_dialog(env, edit)
    assert updated.character_id == identity and old_activation.plan.instructions == profile.build_instructions()
    if persistent:
        env.s.open_saved(ConversationRef(env.store.store_id, identity, cid))
    else:
        env.s.select_character(updated)
    wait_for(lambda: env.s.sending_ready if persistent else env.window.accepts_new_interactions)
    assert env.window.chat_activation is not old_activation
    env.window.message_input.setText("synthetic after edit")
    env.window.send_current_message()
    wait_for(lambda: len(env.provider.calls) == 2 and env.window.chat_quiescent)
    if persistent:
        wait_for(lambda: len(rows(env)) == 2 and rows(env)[1][1] == "SUCCEEDED")
        assert env.p.binding.selection.conversation.conversation_id == cid
        assert env.provider.calls[1].instructions == updated.build_instructions()
        assert len(env.provider.calls[1].historical_pairs) == 1
        assert rows(env, "SELECT character_id FROM conversations") == [(identity,)]
    else:
        assert env.provider.instructions[1] == updated.build_instructions()


def test_edit_cancel_reopen_preserves_voice_lists_unknown_data(character_product, monkeypatch):
    env = character_product()
    original = env.window.character_profiles[0]
    env.s.character_selection()
    env.editor.open(original)
    dialog = env.editor.dialog
    dialog.fields["display_name"].setText("未保存")
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.No)
    env.window.request_safe_close()
    assert env.editor.dialog is dialog and not env.close.is_closing
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.Yes)
    dialog.reject()
    env.editor.open(original)
    assert env.editor.dialog.fields["display_name"].text() == original.display_name
    env.editor.dialog.reject()
    assert env.repo.entries["test"].profile is original and not env.repo.root.exists()


@pytest.mark.parametrize("state", [SaveState.FAILED, SaveState.UNKNOWN, SaveState.CONFLICT])
def test_failed_unknown_conflict_save_retains_draft_and_no_success(character_product, monkeypatch, state):
    env = character_product()
    dialog = open_named(env)
    calls = []
    def failed(*_a):
        calls.append(True)
        return ProfileSaveResult(state)
    monkeypatch.setattr(env.repo, "save", failed)
    dialog.save.click()
    wait_for(lambda: not dialog.busy)
    assert env.editor.dialog is dialog and dialog.dirty and len(env.repo.profiles) == 1
    assert "保存しました" not in env.window.statusBar().currentMessage()
    if state is not SaveState.FAILED:
        dialog.request_save()
        QTest.qWait(50)
        assert len(calls) == 1
    assert not env.repo.root.exists()


def test_unknown_after_replace_requires_readonly_reconciliation(character_product, monkeypatch):
    env = character_product()
    original = env.repo._publish
    calls = []
    def lost(*args):
        calls.append(True)
        original(*args)
        raise OSError("synthetic return loss")
    monkeypatch.setattr(env.repo, "_publish", lost)
    dialog = open_named(env)
    identity = dialog.snapshot.profile.character_id
    dialog.save.click()
    wait_for(lambda: not dialog.busy)
    assert dialog.uncertain and identity not in env.repo.entries
    dialog.request_save()
    assert len(calls) == 1
    dialog.inspect.click()
    wait_for(lambda: env.editor.dialog is None)
    assert identity in env.repo.entries and len(calls) == 1


def test_unknown_reconciliation_preserves_newer_unsaved_edits(character_product, monkeypatch):
    env = character_product()
    publish = env.repo._publish
    def lost(*args):
        publish(*args)
        raise OSError("synthetic return loss")
    monkeypatch.setattr(env.repo, "_publish", lost)
    dialog = open_named(env)
    identity = dialog.snapshot.profile.character_id
    dialog.save.click()
    wait_for(lambda: not dialog.busy)
    dialog.fields["display_name"].setText("結果不明の後の追加変更")
    dialog.inspect.click()
    wait_for(lambda: not dialog.busy)
    assert env.editor.dialog is dialog and dialog.dirty and not dialog.uncertain
    assert env.repo.entries[identity].profile.display_name == "新規"
    assert dialog.fields["display_name"].text() == "結果不明の後の追加変更"
    monkeypatch.setattr(env.repo, "_publish", publish)
    dialog.save.click()
    wait_for(lambda: env.editor.dialog is None)
    assert env.repo.inspect(identity).profile.display_name == "結果不明の後の追加変更"
    assert len(list(env.repo.root.glob("*.json"))) == 1


@pytest.mark.parametrize("persistent", [False, True])
def test_saving_blocks_double_click_navigation_close_and_waits_exact_thread_return(character_product, monkeypatch, persistent):
    env = character_product(persistent)
    entered, release = Event(), Event()
    save = env.repo.save
    calls = []
    def gated(*args):
        calls.append(True)
        result = save(*args)
        entered.set()
        assert release.wait(10)
        return result
    monkeypatch.setattr(env.repo, "save", gated)
    dialog = open_named(env)
    dialog.save.click()
    wait_for(entered.is_set)
    try:
        dialog.request_save()
        env.s.home()
        env.s.select_character(env.window.character_profiles[0])
        env.window.request_safe_close()
        assert env.editor.dialog is dialog and dialog.busy and len(calls) == 1
        assert not env.close.is_closing and not env.window.accepts_new_interactions
        env.close.request_close()  # authoritative shutdown must retain exact worker
        QTest.qWait(50)
        assert not env.quit_calls and not env.editor.settled
    finally:
        release.set()
    wait_for(lambda: bool(env.quit_calls))
    assert env.editor.settled and len(calls) == 1


@pytest.mark.parametrize("persistent", [False, True])
def test_oversized_saved_profile_is_unusable_without_truncation(character_product, persistent):
    env = character_product(persistent)
    dialog = open_named(env)
    text = "日本語\r\n🌸" * 20_000
    dialog.go(2)
    dialog.fields["detailed_prompt"].setPlainText(text)
    dialog.go(3)
    profile = save_dialog(env, dialog)
    env.s.select_character(profile)
    assert not env.window.accepts_new_interactions and not env.provider.calls
    assert "上限" in (env.s.error if persistent else env.window.statusBar().currentMessage())
    assert env.repo.inspect(profile.character_id).profile.detailed_prompt == text


def test_stale_editor_callback_and_synchronous_save_close_cannot_reopen(character_product, monkeypatch):
    env = character_product()
    dialog = open_named(env)
    original_set = dialog.pages.setEnabled
    def reenter(value):
        original_set(value)
        if not value:
            env.window.request_safe_close()
            env.s.character_selection()
    monkeypatch.setattr(dialog.pages, "setEnabled", reenter)
    saved = save_dialog(env, dialog)
    assert saved.character_id in env.repo.entries and not env.close.is_closing
    env.editor._save(dialog, named(dialog.snapshot, "stale"))
    assert env.editor._thread is None


@pytest.mark.parametrize("persistent", [False, True])
def test_direct_close_retains_dirty_character_until_explicit_discard(character_product, monkeypatch, persistent):
    env = character_product(persistent)
    dialog = open_named(env)
    env.close.request_close()
    QTest.qWait(60)
    assert not env.quit_calls and env.editor.dialog is dialog and not env.editor.settled
    dialog.request_save()
    assert env.editor._thread is None and not env.repo.root.exists()
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.No)
    dialog.reject()
    assert env.editor.dialog is dialog
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.Yes)
    dialog.reject()
    wait_for(lambda: bool(env.quit_calls))
    assert env.editor.settled


@pytest.mark.parametrize("persistent", [False, True])
def test_corrupt_user_settings_offer_error_without_fallback_or_create(character_product, tmp_path, persistent):
    repo = repository(tmp_path)
    repo.root.mkdir()
    path = repo.root / profile_filename("test")
    path.write_bytes(b"{broken")
    repo.reload()
    env = character_product(persistent, repo=repo)
    env.s.character_selection()
    assert not env.window.character_profiles and "停止" in env.s.panel.detail.text()
    env.editor.open()
    assert env.editor.dialog is None and not env.provider.calls and path.read_bytes() == b"{broken"


def test_lost_cache_handoff_retains_draft_and_reconciles_without_second_write(character_product, monkeypatch):
    env = character_product()
    dialog = open_named(env)
    install = env.editor._install
    calls = []
    def failed(snapshot):
        calls.append(snapshot)
        raise RuntimeError("synthetic projection failure")
    monkeypatch.setattr(env.editor, "_install", failed)
    dialog.save.click()
    wait_for(lambda: not dialog.busy)
    assert dialog.uncertain and env.editor.dialog is dialog and len(calls) == 1
    monkeypatch.setattr(env.editor, "_install", install)
    dialog.inspect.click()
    wait_for(lambda: env.editor.dialog is None)
    assert len(list(env.repo.root.glob("*.json"))) == 1


def test_synchronous_close_on_finished_notification_retains_callback_frame(character_product):
    env = character_product(True)
    dialog = open_named(env)
    observed = []
    def close_after_dialog():
        if env.editor.dialog is None and not observed:
            observed.append(env.editor.settled)
            env.close.request_close()
    env.window.chat_quiescence_changed.connect(close_after_dialog)
    dialog.save.click()
    wait_for(lambda: bool(env.quit_calls))
    assert observed == [False] and env.editor.settled
