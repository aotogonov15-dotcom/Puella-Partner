"""Daily text-first Qt journey across startup, conversation, voice and backup.

Every user-facing mutation goes through the normal window/dialog controls. Only
HTTP, audio output and file pickers are substitutes; the storage owner, streaming
worker, memory preparation and Fake WAV worker are the production components.
"""
from hashlib import sha256
from pathlib import Path
from threading import Event, get_ident
import json
import sqlite3

import pytest
from PySide6.QtCore import QPoint, QRect, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QInputDialog, QMessageBox, QScrollArea

from app.llm.http_offline import SyntheticBackend
from app.normal.audio import AudioPipeline, FakeSynthesizer
from app.normal.launch import LaunchDialog, choose_initial_target
from app.normal.startup import StartupPreferences, remember_when_ready
from app.normal.storage import NormalTarget
from app.s1.model import TerminalWrite
from test_normal_window import gui, no_live_io
from test_s1_gui import wait
from test_s8_audio import Player
from test_s31_structured_reply_probe import envelope


class ObservedFakeSynthesizer(FakeSynthesizer):
    def __init__(self):
        self.prepared = []
        self.generated = []
        self.thread_ids = []
        self.closed = False

    def prepare(self, character_id):
        self.thread_ids.append(get_ident())
        self.prepared.append(character_id)
        super().prepare(character_id)

    def generate(self, text, output_path):
        self.thread_ids.append(get_ident())
        super().generate(text, output_path)
        self.generated.append((text, output_path))

    def close(self):
        self.thread_ids.append(get_ident())
        super().close()
        self.closed = True


class ObservedPlayer(Player):
    """Keep terminal/release receipts while using the S8 resource-free player."""
    def __init__(self):
        super().__init__()
        self.receipts = []

    def poll(self):
        result = super().poll()
        self.receipts.extend(result)
        return result


@pytest.fixture
def journey_audio(monkeypatch):
    import app.normal.audio as audio_module
    made = {}

    def factory(root, *, parent=None):
        synth, player = ObservedFakeSynthesizer(), ObservedPlayer()
        pipeline = AudioPipeline(root, parent=parent,
            synthesizer_factory=lambda: synth, player_factory=lambda **_: player)
        made[Path(root)] = (pipeline, synth, player)
        return pipeline

    monkeypatch.setattr(audio_module, "AudioPipeline", factory)
    return made


def settled(qapp, controller):
    wait(qapp, lambda: controller.idle_boundary() and not controller.conversation_busy
         and not controller._jobs)


def click(control):
    assert control.isVisible() and control.isEnabled(), control.text()
    control.click()


def open_settings(w, tab):
    if not w.settings_toggle.isChecked():
        click(w.settings_toggle)
    tab_bar = w.tabs.tabBar()
    assert tab_bar.isVisible() and tab_bar.isTabEnabled(tab)
    QTest.mouseClick(tab_bar, Qt.LeftButton, pos=tab_bar.tabRect(tab).center())
    assert w.tabs.currentIndex() == tab


def launch_target(monkeypatch, preferences, button_name, path=None):
    exec_dialog = LaunchDialog.exec
    operated = False

    def drive(dialog):
        nonlocal operated
        assert not operated, "unexpected return to the launcher"
        operated = True
        button = getattr(dialog, button_name)
        assert button.isEnabled()
        QTimer.singleShot(0, button.click)
        return exec_dialog(dialog)

    with monkeypatch.context() as patch:
        patch.setattr(LaunchDialog, "exec", drive)
        patch.setattr(QMessageBox, "warning", lambda *_: pytest.fail("launcher rejected the test target"))
        if button_name == "create_button":
            patch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(path), ""))
        elif button_name == "open_button":
            patch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(path))
        target, route = choose_initial_target(preferences=preferences)
    assert target is not None and route == "conversation" and operated
    return target


def create_character_and_main(qapp, c, w, name):
    open_settings(w, 1)
    click(w.new_character_button)
    assert w._new_character_draft and not w.send_button.isEnabled()
    cid = w._editing_profile.character_id
    w.character_name.setText(name)
    w.character_first_person.setText("私")
    w.character_relationship.setPlainText("合成データの会話相手")
    w.character_prompt.setPlainText("改行と日本語を保つ合成設定。\n🙂")
    click(w.save_character_button)
    settled(qapp, c)
    assert c.selected_character_id == cid and c.selected_conversation is None
    assert not any(v.character_id == cid for v in c.snapshot.conversations)
    assert w.main_button.isEnabled() and not w.send_button.isEnabled()
    click(w.main_button)
    settled(qapp, c)
    assert c.selected_conversation.role == "MAIN" and w.send_button.isEnabled()
    return cid, c.selected_conversation.id


def memory_dialog(qapp, c, w):
    click(w.memory_button)
    d = w._memory_dialog
    assert d is not None
    wait(qapp, lambda: not c.memory_busy and d._pending_operation is None)
    return d


def send_saved(qapp, c, w, text):
    count = len(c.snapshot.turns)
    w.editor.setPlainText(text)
    click(w.send_button)
    wait(qapp, lambda: c.idle_boundary() and not c._jobs and len(c.snapshot.turns) == count + 1)
    assert c.snapshot.turns[-1].status == "SUCCEEDED"
    assert c.snapshot.turns[-1].assistant and not w.editor.toPlainText()
    assert text in w.history.toPlainText()
    return c.snapshot.turns[-1]


def choose_character(qapp, c, w, character_id):
    index = w.character_box.findData(character_id)
    assert w.character_box.isVisible() and w.character_box.isEnabled() and index >= 0
    w.character_box.setCurrentIndex(index)
    settled(qapp, c)
    assert c.selected_character_id == character_id


def protection_dialog(qapp, c, w, button_name, result_code):
    click(w.data_button)
    d = w._data_dialog
    assert d is not None
    click(getattr(d, button_name))
    wait(qapp, lambda: not c.protection_busy)
    assert d.last_result is not None
    assert (d.last_result.outcome, d.last_result.code) == ("complete", result_code)
    click(d.close_button)
    assert w._data_dialog is None


def persisted_rows(target):
    # Read-only observation of all journey data, including nonselected histories.
    connection = sqlite3.connect(target.database.as_uri() + "?mode=ro", uri=True)
    try:
        assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
        return {name: sorted(connection.execute("SELECT * FROM " + name).fetchall(), key=repr)
            for name in ("conversations", "turns", "normal_conversation_roles",
                         "normal_conversation_navigation", "normal_memory_notes")}
    finally:
        connection.close()


def test_empty_namespace_to_voice_cancel_backup_restore_and_reopen(
        qapp, gui, journey_audio, tmp_path, monkeypatch):
    """A user creates two characters and carries a real saved session end to end."""
    requests = []
    speech = ("最初の合成セリフです。", "次の合成セリフです。")
    narration, quote = "合成の情景。", "別の人物の合成セリフです。"
    rendered = "「" + speech[0] + "」" + narration + "『" + quote + "』「" + speech[1] + "」"

    def backend(request, control):
        requests.append(request)
        reply = (envelope(("speech", speech[0]), ("narration", narration), ("quote", quote), ("speech", speech[1]))
                 if request.structured_reply else narration + "\n「" + speech[0] + "」\n「" + speech[1] + "」")
        return SyntheticBackend(reply)

    save_entered, save_release = Event(), Event()
    block_terminal = [False]
    gui.releases.append(save_release)
    def hook(stage, command, connection):
        if block_terminal[0] and stage == "before_commit" and isinstance(command, TerminalWrite):
            save_entered.set()
            assert save_release.wait(4), "synthetic terminal save was not released"

    startup_path = tmp_path / "startup-state" / "startup.json"
    source_path = tmp_path / "journey-source"
    assert not source_path.exists()
    preferences = StartupPreferences(startup_path)
    target = launch_target(monkeypatch, preferences, "create_button", source_path)
    assert target.root == source_path
    c, w = gui(target=target, empty=True, hook=hook, backend_factory=backend)
    remember_when_ready(c, preferences)
    assert preferences.recent.store_id == target.store_id
    pipeline, synth, player = journey_audio[c.storage.target.root]
    w.show()
    qapp.processEvents()
    assert not c.snapshot.conversations and not c.snapshot.turns
    assert not c.audio.enabled and not synth.prepared and not player.paths
    assert not c.api_enabled and not w.api_consent.isChecked()

    a, main_a = create_character_and_main(qapp, c, w, "合成のあおい")
    note_body = "合成の約束は毎月7日の読書会。\n青い栞を使う。🙂"
    d = memory_dialog(qapp, c, w)
    assert not d.notes_list.count()
    d.note_title.setText("合成の約束")
    d.note_body.setPlainText(note_body)
    click(d.save_note_button)
    wait(qapp, lambda: not c.memory_busy and d._pending_operation is None)
    assert not d.dirty and d.notes_list.count() == 1
    click(d.close_button)
    assert w._memory_dialog is None

    first = send_saved(qapp, c, w, "初回の合成メッセージ")
    assert c.memory_last_counts == (1, 0, 0) and json.loads(c.memory_last_context)["items"][0]["text"] == note_body
    w.provider_box.setCurrentIndex(w.provider_box.findData("http-offline"))
    second = send_saved(qapp, c, w, "先ほどの合成の話の続き")
    assert requests[-1].history == ((first.user, first.assistant),)
    assert json.loads(requests[-1].memory_context)["items"][0]["text"] == note_body
    assert c.memory_last_counts == (1, 0, 0)
    main_history = (first, second)

    def enter_sub_title():
        prompt = qapp.activeModalWidget()
        assert isinstance(prompt, QInputDialog)
        prompt.setTextValue("合成の寄り道")
        prompt.accept()
    QTimer.singleShot(0, enter_sub_title)
    click(w.sub_button)
    settled(qapp, c)
    sub_a = c.selected_conversation.id
    assert c.selected_conversation.role == "SUB" and not c.snapshot.turns
    d = memory_dialog(qapp, c, w)
    assert d.notes_list.count() == 1
    d.notes_list.setCurrentRow(0)
    assert d.note_body.toPlainText() == note_body
    assert d.note_body.isReadOnly() and not d.save_note_button.isEnabled()
    click(d.close_button)
    sub_turn = send_saved(qapp, c, w, "サブでも合成の約束を参照する")
    assert not requests[-1].history and json.loads(requests[-1].memory_context)["items"][0]["text"] == note_body
    send_saved(qapp, c, w, "サブの合成会話を続ける")
    assert requests[-1].history == ((sub_turn.user, sub_turn.assistant),)

    b, main_b = create_character_and_main(qapp, c, w, "合成のこはる")
    d = memory_dialog(qapp, c, w)
    assert not d.notes_list.count() and not d.note_body.toPlainText()
    click(d.close_button)
    other_turn = send_saved(qapp, c, w, "別の相手へ初めて合成で話しかける")
    assert not requests[-1].history and not requests[-1].memory_context
    assert c.memory_last_counts == (0, 0, 0)

    choose_character(qapp, c, w, a)
    click(w.main_button)
    settled(qapp, c)
    assert c.snapshot.selected == main_a and c.snapshot.turns == main_history
    assert sub_turn.user not in w.history.toPlainText()
    d = memory_dialog(qapp, c, w)
    d.notes_list.setCurrentRow(0)
    assert d.note_body.toPlainText() == note_body and not d.note_body.isReadOnly()
    click(d.close_button)

    click(w.audio_toggle_button)
    wait(qapp, lambda: pipeline.ready)
    assert synth.prepared == [a] and "READY" in w.audio_status.text()
    assert not c.api_enabled and not w.api_consent.isChecked()
    open_settings(w, 0)
    click(w.structured_reply_check)
    click(w.apply_settings_button)
    assert c.preferences.structured_reply
    voiced = send_saved(qapp, c, w, "二つの合成セリフを順に聞く")
    assert requests[-1].structured_reply
    assert requests[-1].history == tuple((turn.user, turn.assistant) for turn in main_history)
    assert voiced.assistant == rendered and rendered in w.history.toPlainText()
    wait(qapp, lambda: len(synth.generated) == 2 and len(player.paths) == 1)
    assert [text for text, path in synth.generated] == list(speech)
    assert player.paths == [synth.generated[0][1]]
    assert all(path.is_file() for text, path in synth.generated)
    first_playback = player.active
    first_path = player.paths[0]
    player.finish()
    wait(qapp, lambda: len(player.paths) == 2)
    assert player.paths == [path for text, path in synth.generated]
    assert ("terminal", first_playback, "completed") in player.receipts
    assert not first_path.exists()
    assert c.snapshot.turns[-1] == voiced and w.stop_button.isEnabled()
    second_playback = player.active
    click(w.stop_button)
    wait(qapp, lambda: not pipeline.busy)
    assert ("terminal", second_playback, "cancelled") in player.receipts
    assert all(not path.exists() for text, path in synth.generated)
    assert c.snapshot.turns == (*main_history, voiced)
    assert set(synth.thread_ids).isdisjoint({get_ident()})
    assert pipeline._worker.thread.is_alive()

    # Navigate while Fake deltas are arriving; hold only its terminal COMMIT so
    # the backup affordance is observed at the real unsettled-save boundary.
    w.provider_box.setCurrentIndex(w.provider_box.findData("fake"))
    w.editor.setPlainText("切替で取消す合成メッセージ")
    click(w.send_button)
    wait(qapp, lambda: c.active is not None and c.active.worker is not None and bool(c.partial))
    cancelled_id = c.active.initial.turn_id
    block_terminal[0] = True
    w.character_box.setCurrentIndex(w.character_box.findData(b))
    wait(qapp, save_entered.is_set)
    assert not c.idle_boundary() and not w.data_button.isEnabled()
    assert not w.open_data_protection() and w._data_dialog is None
    save_release.set()
    settled(qapp, c)
    assert c.selected_character_id == b and c.snapshot.selected == main_b
    assert c.snapshot.turns == (other_turn,)
    choose_character(qapp, c, w, a)
    click(w.main_button)
    settled(qapp, c)
    cancelled = c.snapshot.turns[-1]
    assert cancelled.id == cancelled_id and cancelled.status == "CANCELLED"
    assert cancelled.assistant is None and c.snapshot.turns[:-1] == (*main_history, voiced)

    # Save global preferences explicitly before the whole-store copy.
    open_settings(w, 0)
    w.tokens_spin.setValue(160)
    w.session_limit_spin.setValue(77)
    click(w.apply_settings_button)
    assert c.preferences.llm.max_output_tokens == 160
    assert c.preferences.max_session_requests == 77 and not w._preferences_dirty()
    click(w.audio_toggle_button)
    wait(qapp, lambda: pipeline.physically_closed and not pipeline.busy)
    assert synth.closed and pipeline._worker is None and player.physically_closed
    assert not c.audio_cleanup_unconfirmed
    settled(qapp, c)
    expected_rows = persisted_rows(c.storage.target)
    expected_profiles = {p.character_id: p for p in c.catalog.profiles}
    expected_preferences = c.preferences
    expected_usage = c.usage_ledger.records
    assert len(expected_usage) == 5 and all(r["source"] == "synthetic" for r in expected_usage)
    backup, restored = tmp_path / "journey-backup", tmp_path / "journey-restored"
    with monkeypatch.context() as patch:
        paths = iter([backup, restored])
        patch.setattr(QFileDialog, "getSaveFileName", lambda *a, **kw: (str(next(paths)), ""))
        patch.setattr(QFileDialog, "getExistingDirectory", lambda *_: str(backup))
        protection_dialog(qapp, c, w, "backup_button", "backup_complete")
        protection_dialog(qapp, c, w, "verify_button", "backup_verified")
        protection_dialog(qapp, c, w, "restore_button", "restore_complete")
    manifest = json.loads((backup / "manifest.json").read_bytes())
    assert c.storage.target.database.relative_to(source_path).as_posix() in manifest["files"]
    for name, recorded in manifest["files"].items():
        for directory in (source_path, backup / "data", restored):
            assert sha256((directory / name).read_bytes()).hexdigest() == recorded["sha256"]
    assert c.storage.target.root != restored
    assert persisted_rows(c.storage.target) == expected_rows
    w.provider_box.setCurrentIndex(w.provider_box.findData("openai"))
    click(w.api_consent)
    assert w.api_consent.isChecked() and not c.api_enabled
    click(w.close_button)
    wait(qapp, lambda: c.state == "closed")
    assert c.storage.physically_closed and pipeline.physically_closed

    # Resume the source explicitly, then open and resume the restored copy.
    for button, path in (("resume_button", source_path), ("open_button", restored), ("resume_button", restored)):
        launch = StartupPreferences(startup_path)
        reopened_target = launch_target(monkeypatch, launch, button, path)
        assert reopened_target.root == path
        reopened, view = gui(target=reopened_target, mode="openai", empty=True)
        view.show()
        settled(qapp, reopened)
        remember_when_ready(reopened, launch)
        assert Path(launch.recent.root) == path
        assert {p.character_id: p for p in reopened.catalog.profiles} == expected_profiles
        assert reopened.preferences == expected_preferences
        assert reopened.usage_ledger.records == expected_usage
        assert persisted_rows(reopened.storage.target) == expected_rows
        assert reopened.snapshot.selected == main_a
        assert reopened.snapshot.turns == (*main_history, voiced, cancelled)
        assert not reopened.api_enabled and not view.api_consent.isChecked()
        assert not reopened.audio.enabled and not reopened.audio.ready
        assert not reopened.usage_ledger.summary()["pending_count"]
        assert not view.send_button.isEnabled()
        d = memory_dialog(qapp, reopened, view)
        d.notes_list.setCurrentRow(0)
        assert d.note_body.toPlainText() == note_body
        click(d.close_button)
        click(view.close_button)
        wait(qapp, lambda: reopened.state == "closed")
        assert reopened.storage.physically_closed and reopened.audio.physically_closed


def assert_control_reachable(window, control):
    """Verify actual clipping and the widget receiving a click at its center."""
    assert control.isVisible() and control.isEnabled()
    ancestor = control.parentWidget()
    while ancestor is not None:
        rectangle = QRect(control.mapTo(ancestor, QPoint()), control.size())
        assert ancestor.rect().contains(rectangle), (
            control.objectName() or control.text(), "clipped by", type(ancestor).__name__)
        if ancestor is window:
            break
        ancestor = ancestor.parentWidget()
    assert ancestor is window
    center = control.mapTo(window, control.rect().center())
    receiver = window.childAt(center)
    assert receiver is control or control.isAncestorOf(receiver)


def test_character_actions_stay_reachable_and_new_focuses_visible_name(qapp, gui):
    """Small-window editing remains usable after scrolling the long form."""
    c, w = gui(empty=True)
    w.resize(980, 780)
    w.show()
    w.activateWindow()
    qapp.processEvents()
    QTest.mouseClick(w.settings_toggle, Qt.LeftButton)
    QTest.mouseClick(w.tabs.tabBar(), Qt.LeftButton,
        pos=w.tabs.tabBar().tabRect(1).center())
    qapp.processEvents()
    assert w.tabs.currentIndex() == 1 and w.tabs.isVisible()
    page = w.tabs.currentWidget()
    areas = [page] if isinstance(page, QScrollArea) else page.findChildren(QScrollArea)
    scroll = next(area for area in areas if area.widget().isAncestorOf(w.character_name))
    bar = scroll.verticalScrollBar()
    assert bar.maximum() > 0  # Exercise a genuinely clipped, scrollable form.
    assert_control_reachable(w, w.new_character_button)
    assert_control_reachable(w, w.save_character_button)

    bar.setValue(bar.maximum())
    qapp.processEvents()
    name_rect = QRect(w.character_name.mapTo(scroll.viewport(), QPoint()), w.character_name.size())
    assert not scroll.viewport().rect().contains(name_rect)
    assert_control_reachable(w, w.new_character_button)
    assert_control_reachable(w, w.save_character_button)
    QTest.mouseClick(w.new_character_button, Qt.LeftButton)
    qapp.processEvents()
    assert w._new_character_draft
    cid = w._editing_profile.character_id
    assert_control_reachable(w, w.character_name)
    assert w.character_name.hasFocus() and qapp.focusWidget() is w.character_name
    assert w.character_name.text() and w.character_name.selectedText() == w.character_name.text()
    QTest.keyClicks(w.character_name, "Synthetic layout character")
    assert w.character_name.text() == "Synthetic layout character"
    assert_control_reachable(w, w.save_character_button)
    QTest.mouseClick(w.save_character_button, Qt.LeftButton)
    settled(qapp, c)
    assert c.catalog.get(cid).display_name == "Synthetic layout character"
    assert c.selected_character_id == cid and c.selected_conversation is None
    assert not c.snapshot.conversations and not w._character_dirty
    assert not w.send_button.isEnabled() and w.main_button.isEnabled()
