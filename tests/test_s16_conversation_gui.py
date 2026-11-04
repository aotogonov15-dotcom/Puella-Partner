"""S16 GUI navigation, request isolation, drafts and close/save races."""
from dataclasses import replace
from queue import Queue
import sqlite3

import pytest
from PySide6.QtWidgets import QMessageBox, QInputDialog

from app.normal.controller import synthetic_backend
from app.normal.startup import StartupPreferences, remember_when_ready
from app.normal.storage import NormalTarget
from app.s1.fake import GenerationEvent
from app.s1.model import TerminalWrite
from test_normal_window import gui, no_live_io
from test_s1_gui import wait


def settle(qapp, c):
    wait(qapp, lambda: c.state == "idle" and not c.conversation_busy
        and c.active is None and c._pending is None and not c.memory_busy, timeout=6)


def rows(c, conversation):
    with sqlite3.connect(c.storage.target.database.as_uri()+"?mode=ro", uri=True) as db:
        return db.execute("SELECT status,user_text,assistant_text FROM turns WHERE conversation_id=? ORDER BY turn_seq",
                          (conversation,)).fetchall()


def test_first_main_is_explicit_empty_target_resumes_and_no_paid_or_voice_access(qapp, gui, tmp_path):
    c, w = gui(empty=True)
    assert not c.snapshot.conversations and c.selected_character_id
    assert not w.send_button.isEnabled() and not w.sub_button.isEnabled()
    p = StartupPreferences(tmp_path/"launcher"/"startup.json")
    remember_when_ready(c, p)
    assert p.recent.store_id == c.storage.target.store_id
    target = c.storage.target
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")
    c, w = gui(target=NormalTarget.prepare(target.root), empty=True)
    assert not c.snapshot.conversations and w.main_button.isEnabled()
    w.main_button.click()
    settle(qapp, c)
    main = c.selected_conversation
    assert main.role == "MAIN" and w.send_button.isEnabled() and w.sub_button.isEnabled()
    w.main_button.click()
    settle(qapp, c)
    assert len(c.snapshot.conversations) == 1 and c.snapshot.selected == main.id
    assert not c.api_enabled and not w.api_consent.isChecked() and not c.audio.enabled


def test_gui_sub_creation_selection_and_per_character_restart(qapp, gui, monkeypatch):
    c, w = gui()
    main = c.snapshot.selected
    cid = c.selected_character_id
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: ("合成の試行", True))
    w.sub_button.click()
    settle(qapp, c)
    sub = c.selected_conversation
    assert sub.role == "SUB" and sub.main_id == main
    assert w.conversation_box.count() == 2
    assert w.conversation_box.currentData() == sub.id
    other = next(key for key, _, _ in c.characters if key != cid)
    w.character_box.setCurrentIndex(w.character_box.findData(other))
    settle(qapp, c)
    assert c.selected_character_id == other and w.conversation_box.count() == 1
    w.character_box.setCurrentIndex(w.character_box.findData(cid))
    settle(qapp, c)
    assert c.snapshot.selected == sub.id
    target = c.storage.target
    c.begin_close(); wait(qapp, lambda: c.state == "closed")
    restarted, view = gui(target=NormalTarget.prepare(target.root))
    assert restarted.snapshot.selected == sub.id and restarted.selected_character_id == cid
    view.main_button.click(); settle(qapp, restarted)
    assert restarted.snapshot.selected == main


def test_requests_keep_main_sub_and_other_character_success_history_separate(qapp, gui):
    seen = []
    def backend(request, control):
        seen.append(request)
        return synthetic_backend(request, control)
    c, w = gui(mode="http-offline", backend_factory=backend)
    main = c.snapshot.selected
    def send(text):
        w.editor.setPlainText(text); w.send_button.click(); settle(qapp, c)
        assert c.snapshot.turns[-1].status == "SUCCEEDED"
    send("メインだけの合成情報")
    assert c.create_sub("合成sub"); settle(qapp, c)
    sub = c.snapshot.selected
    send("サブだけの合成情報")
    send("サブの続き")
    assert c.switch(main); settle(qapp, c)
    send("メインの続き")
    other = next(v.id for v in c.snapshot.conversations if v.character_id != c.selected_character_id)
    assert c.switch(other); settle(qapp, c)
    send("別キャラクター")
    assert [len(r.history) for r in seen] == [0, 0, 1, 1, 0]
    assert seen[2].history[0][0] == "サブだけの合成情報"
    assert seen[3].history[0][0] == "メインだけの合成情報"
    assert seen[4].character_id != seen[3].character_id
    assert len(rows(c, main)) == 2 and len(rows(c, sub)) == 2


def test_unsent_drafts_follow_conversations_and_settings_stay_global(qapp, gui):
    c, w = gui()
    main = c.snapshot.selected
    w.editor.setPlainText("メインの未送信\n🙂")
    w.tokens_spin.setValue(91)
    assert c.create_sub("合成sub"); settle(qapp, c)
    sub = c.snapshot.selected
    assert not w.editor.toPlainText() and w.tokens_spin.value() == 91
    w.editor.setPlainText("サブの未送信")
    assert c.switch(main); settle(qapp, c)
    assert w.editor.toPlainText() == "メインの未送信\n🙂"
    assert c.switch(sub); settle(qapp, c)
    assert w.editor.toPlainText() == "サブの未送信" and w._preferences_dirty()


@pytest.mark.parametrize("draft", ["current", "other", "settings"])
def test_exit_draft_confirmation_can_return_without_starting_shutdown(qapp, gui, monkeypatch, draft):
    c, w = gui()
    if draft in ("current", "other"):
        w.editor.setPlainText("未送信の合成文")
        if draft == "other":
            assert c.create_sub("合成sub"); settle(qapp, c)
            assert not w.editor.toPlainText()
    else:
        w.tokens_spin.setValue(99)
    prompts = []
    monkeypatch.setattr(QMessageBox, "question", lambda *args: prompts.append(args[2]) or QMessageBox.No)
    assert not w.close() and not c.closing and c.state == "idle"
    assert len(prompts) == 1
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.Yes)
    w.close()
    wait(qapp, lambda: c.state == "closed")


def test_stream_switch_ignores_late_final_and_waits_for_worker_return(qapp, gui, monkeypatch):
    made = []
    class Worker:
        def __init__(self, request):
            self.request, self.events, self.done, self.stopped = request, Queue(), False, False
            made.append(self)
            self.events.put(GenerationEvent(request.generation, "delta", "合成partial"))
        def stop(self):
            self.stopped = True
        @property
        def physically_finished(self):
            return self.done
    monkeypatch.setattr("app.normal.controller.FakeGeneration", Worker)
    c, w = gui()
    main = c.snapshot.selected
    assert c.create_sub("合成sub"); settle(qapp, c)
    sub = c.snapshot.selected
    assert c.switch(main); settle(qapp, c)
    w.editor.setPlainText("合成stream")
    w.send_button.click()
    wait(qapp, lambda: bool(c.partial) and bool(made))
    worker = made[0]
    try:
        assert c.switch(sub)
        wait(qapp, lambda: c.active is not None and c.active.terminal_saved)
        assert c.snapshot.selected == main and worker.stopped
        worker.events.put(GenerationEvent(worker.request.generation, "final", "採用してはいけない遅延完成"))
        worker.events.put(GenerationEvent(worker.request.generation, "finished"))
        worker.done = True
        settle(qapp, c)
        assert c.snapshot.selected == sub and not c.snapshot.turns
        assert rows(c, main)[0][0] == "CANCELLED" and rows(c, main)[0][2] is None
        assert "遅延完成" not in w.history.toPlainText()
    finally:
        worker.done = True


def test_unsaved_final_blocks_all_conversation_management_until_saved(qapp, gui):
    fault = [False]
    gui.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and stage == "before_commit" and isinstance(command, TerminalWrite):
            raise OSError("synthetic final fault")
    c, w = gui(hook=hook)
    main = c.snapshot.selected
    fault[0] = True
    w.editor.setPlainText("完成保存失敗の合成文"); w.send_button.click()
    wait(qapp, lambda: c.state == "unsaved")
    text = w.unsaved.toPlainText()
    other = next(v.character_id for v in c.snapshot.conversations if v.character_id != c.selected_character_id)
    assert text and not c.select_character(other) and not c.create_sub("not-created")
    assert not w.character_box.isEnabled() and not w.main_button.isEnabled()
    assert c.snapshot.selected == main
    fault[0] = False
    w.retry_button.click(); settle(qapp, c)
    assert c.snapshot.turns[-1].assistant == text


@pytest.mark.parametrize("close", [False, True])
def test_unknown_conversation_write_is_held_until_reconcile_including_exit(qapp, gui, close):
    fault = [False]
    gui.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and stage in ("conversation_after_commit", "conversation_before_fence"):
            raise OSError("synthetic conversation uncertainty")
    c, w = gui(hook=hook)
    original = len(c.snapshot.conversations)
    fault[0] = True
    assert c.create_sub("未確認の合成sub")
    if close:
        c.begin_close()
    wait(qapp, lambda: c._conversation_unconfirmed and c._conversation_job is None)
    try:
        assert c.state != "closed" and not c.can_send
        assert w.retry_button.isEnabled()
        assert not c.create_sub("再作成しない")
    finally:
        fault[0] = False
        assert c.retry()
        if close:
            wait(qapp, lambda: c.state == "closed")
        else:
            settle(qapp, c)
            assert len(c.snapshot.conversations) == original + 1
            assert c.selected_conversation.role == "SUB"


def test_stream_status_updates_do_not_dismiss_open_conversation_menu(qapp, gui):
    c, w = gui()
    assert c.create_sub("合成sub"); settle(qapp, c)
    w.show(); qapp.processEvents()
    w.conversation_box.showPopup(); qapp.processEvents()
    assert w.conversation_box.view().isVisible()
    c.partial = "合成の途中表示"
    c.changed.emit(); qapp.processEvents()
    assert w.conversation_box.view().isVisible()
    w.conversation_box.hidePopup()
    c.partial = ""

@pytest.mark.parametrize("close", [False, True])
def test_existing_conversation_navigation_unknown_uses_same_reconcile_barrier(qapp, gui, close):
    fault = [False]
    gui.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and stage in ("conversation_after_commit", "conversation_before_fence"):
            raise OSError("synthetic navigation uncertainty")
    c, w = gui(hook=hook)
    main = c.snapshot.selected
    assert c.create_sub("合成sub"); settle(qapp, c)
    fault[0] = True
    w.main_button.click()
    wait(qapp, lambda: c._conversation_unconfirmed and c._conversation_job is None)
    if close:
        c.begin_close()
    assert c.state != "closed" and not c.can_send and w.retry_button.isEnabled()
    fault[0] = False
    assert c.retry()
    if close:
        wait(qapp, lambda: c.state == "closed")
        assert c.storage.physically_closed
    else:
        settle(qapp, c)
        assert c.snapshot.selected == main and len(c.snapshot.conversations) == 3


@pytest.mark.parametrize("close", [False, True])
def test_startup_navigation_unknown_cannot_be_closed_as_confirmed(qapp, gui, tmp_path, close):
    from app.normal.controller import NormalController
    from app.normal.window import NormalWindow
    fault = [True]
    gui.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and stage in ("conversation_after_commit", "conversation_before_fence"):
            raise OSError("synthetic startup navigation")
    from app.normal.storage import normal_storage
    from app.normal.catalog import Catalog
    target = NormalTarget.prepare(tmp_path / "initial-unknown", create=True)
    catalog = Catalog(target.root / "characters")
    owner = normal_storage(target, catalog.characters, hook=hook)
    c = NormalController(target, catalog=catalog, storage=owner, close_timeout=.03)
    gui.controllers.append(c)
    p = StartupPreferences(tmp_path / "startup-record" / "startup.json")
    remember_when_ready(c, p)
    wait(qapp, lambda: c._conversation_unconfirmed and c._conversation_job is None)
    assert p.recent is None
    w = NormalWindow(c); gui.windows.append(w)
    if close:
        c.begin_close()
    assert c.state != "closed" and not c.can_send
    fault[0] = False
    assert c.retry()
    if close:
        wait(qapp, lambda: c.state == "closed")
        assert c.storage.physically_closed and p.recent is None
    else:
        settle(qapp, c)
        assert c.snapshot.character_id == "s1-akari" and not c.snapshot.conversations
        assert p.recent.store_id == target.store_id


def test_pre_main_input_is_carried_into_first_main(qapp, gui):
    c, w = gui(empty=True)
    w.editor.setPlainText("初回作成前の合成入力\n🙂")
    w.main_button.click(); settle(qapp, c)
    assert w.editor.toPlainText() == "初回作成前の合成入力\n🙂"
    w.send_button.click(); settle(qapp, c)
    assert c.snapshot.turns[-1].user == "初回作成前の合成入力\n🙂"
    assert not w.editor.toPlainText()


def test_one_corrupt_selected_character_preserves_healthy_character_and_history(qapp, gui):
    c, w = gui()
    old = c.snapshot.selected
    cid = c.selected_character_id
    assert c.save_character(replace(c.catalog.get(cid), relationship="合成の関係"))
    w.editor.setPlainText("壊れるキャラの保存済み合成文");w.send_button.click();settle(qapp,c)
    before = rows(c, old)
    root = c.storage.target.root
    c.begin_close();wait(qapp,lambda:c.state=="closed")
    (root/"characters"/(cid+".json")).write_bytes(b"{synthetic corrupt")
    healthy, view = gui(target=NormalTarget.prepare(root))
    assert healthy.selected_character_id != cid and healthy.can_send
    assert healthy.catalog.errors and rows(healthy, old) == before
    assert "壊れるキャラ" not in view.history.toPlainText()


def test_fake_audio_can_prepare_after_character_selection_before_main(qapp, gui):
    c, w = gui(empty=True)
    assert c.selected_character_id and c.selected_conversation is None
    assert c.enable_audio()
    assert c.audio.enabled and not c.api_enabled
    c.disable_audio()
