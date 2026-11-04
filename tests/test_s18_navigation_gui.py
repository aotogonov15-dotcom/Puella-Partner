"""S18 startup destinations and navigation over synthetic normal GUI data only."""
from concurrent.futures import Future
from dataclasses import replace

import pytest

from app.llm.http_offline import SyntheticBackend
from app.normal.startup import LastConversation, StartupPreferences
from app.normal.storage import NormalTarget
from app.normal.window import NormalWindow
from app.s1.model import TerminalWrite
from test_normal_window import gui, no_live_io
from test_s1_gui import wait


def settled(qapp, controller):
    wait(qapp, lambda: controller.state == "idle" and controller._pending is None
         and not controller.conversation_busy and not controller.memory_busy and controller.active is None)


def navigation(qapp, gui, controller, *, preferences=None, destination="home"):
    window = NormalWindow(controller, startup_preferences=preferences,
                          startup_destination=destination)
    gui.windows.append(window)
    wait(qapp, lambda: not window.navigation_pending)
    return window


def remembered(tmp_path, controller, item):
    preferences = StartupPreferences(tmp_path / "launcher" / "startup.json")
    preferences.remember_conversation(controller.storage.target, item.character_id, item.id)
    return preferences


def main_for(controller, character_id):
    return next(item for item in controller.snapshot.conversations
                if item.character_id == character_id and item.role == "MAIN")


def make_sub(qapp, controller):
    assert controller.create_sub("合成の前回サブ会話")
    settled(qapp, controller)
    assert controller.selected_conversation.role == "SUB"
    return controller.selected_conversation


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("destination", ["home", "character_selection"])
def test_nonconversation_destinations_do_not_accept_send_or_create_main(qapp, gui, destination, empty):
    c, _ = gui(empty=empty)
    before = tuple(c.snapshot.conversations)
    w = navigation(qapp, gui, c, destination=destination)
    assert w.page == destination
    assert not w.navigation_stack.currentWidget().isAncestorOf(w.editor)
    assert not c.presentation_ready and not c.can_send and not w.send_button.isEnabled()
    assert not c.send("非会話画面からは未受付")
    assert c.active is None and tuple(c.snapshot.conversations) == before
    assert w.character_picker.currentIndex() == -1
    assert not w.open_main_button.isEnabled()
    assert not w.create_main_button.isEnabled()


def test_direct_fixture_remains_conversation_compatible(qapp, gui):
    c, w = gui()
    assert w.page == "conversation" and c.presentation_ready and c.can_send
    empty, direct = gui(empty=True)
    assert direct.page == "conversation" and empty.presentation_ready
    assert not empty.can_send


@pytest.mark.parametrize("destination", ["last_character_main", "last_conversation"])
def test_last_route_uses_recorded_character_or_exact_sub_instead_of_db_fallback(
        qapp, gui, tmp_path, destination):
    c, _ = gui()
    sub = make_sub(qapp, c)
    expected = main_for(c, sub.character_id) if destination == "last_character_main" else sub
    p = remembered(tmp_path, c, sub)
    other = next(item for item in c.snapshot.conversations if item.character_id != sub.character_id)
    assert c.switch(other.id)
    settled(qapp, c)
    before = tuple(c.snapshot.conversations)
    w = navigation(qapp, gui, c, preferences=p, destination=destination)
    assert w.page == "conversation" and c.selected_conversation.id == expected.id
    assert c.selected_character_id == sub.character_id
    assert c.selected_conversation.role == expected.role
    assert c.presentation_ready and c.can_send
    assert tuple(c.snapshot.conversations) == before


def test_exact_sub_restarts_with_its_saved_history_and_closed_access(qapp, gui, tmp_path):
    c, direct = gui(mode="http-offline")
    sub = make_sub(qapp, c)
    p = remembered(tmp_path, c, sub)
    p.set_destination("last_conversation")
    direct.editor.setPlainText("再起動する合成サブ会話")
    direct.send_button.click()
    settled(qapp, c)
    assert c.snapshot.turns[-1].status == "SUCCEEDED"
    expected = c.snapshot.turns
    other = next(item for item in c.snapshot.conversations if item.character_id != sub.character_id)
    assert c.switch(other.id)
    settled(qapp, c)
    target = c.storage.target
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")
    reopened, _ = gui(target=NormalTarget.prepare(target.root), mode="openai")
    loaded = StartupPreferences(p.path)
    w = navigation(qapp, gui, reopened, preferences=loaded, destination=loaded.destination)
    assert w.page == "conversation" and reopened.selected_conversation.id == sub.id
    assert reopened.snapshot.turns == expected
    assert "再起動する合成サブ会話" in w.history.toPlainText()
    assert not reopened.api_enabled and not w.api_consent.isChecked()
    assert not reopened.can_send


@pytest.mark.parametrize("invalid", ["no_last", "missing", "unknown_character", "wrong_character", "wrong_store"])
@pytest.mark.parametrize("destination", ["last_character_main", "last_conversation"])
def test_last_reference_validation_respects_each_destination(
        qapp, gui, tmp_path, invalid, destination):
    c, _ = gui()
    item = c.selected_conversation
    p = remembered(tmp_path, c, item)
    if invalid == "no_last":
        p.last = None
    elif invalid == "missing":
        p.last = LastConversation(item.character_id, "f" * 32)
    elif invalid == "unknown_character":
        p.last = LastConversation("missing-synthetic-character", item.id)
    elif invalid == "wrong_character":
        other = next(value for value in c.snapshot.conversations if value.character_id != item.character_id)
        p.last = LastConversation(other.character_id, item.id)
    else:
        p.recent = replace(p.recent, store_id="f" * 32)
    before = tuple(c.snapshot.conversations)
    w = navigation(qapp, gui, c, preferences=p, destination=destination)
    if invalid == "missing" and destination == "last_character_main":
        assert w.page == "conversation" and c.presentation_ready
        assert c.selected_conversation == main_for(c, item.character_id)
        assert tuple(c.snapshot.conversations) == before
        return
    assert w.page in ("character_selection", "home", "error")
    assert not c.presentation_ready and not c.can_send
    assert not w.send_button.isEnabled() and not c.send("別会話への誤送信を拒否")
    assert c.active is None and tuple(c.snapshot.conversations) == before


@pytest.mark.parametrize("destination", ["last_character_main", "last_conversation"])
def test_deleted_last_sub_routes_only_to_the_explicit_main_destination(qapp, gui, tmp_path, destination):
    c, _ = gui()
    sub = make_sub(qapp, c)
    p = remembered(tmp_path, c, sub)
    assert c.delete_conversation(expected=sub)
    settled(qapp, c)
    assert all(value.id != sub.id for value in c.snapshot.conversations)
    w = navigation(qapp, gui, c, preferences=p, destination=destination)
    if destination == "last_character_main":
        assert w.page == "conversation" and c.presentation_ready
        assert c.selected_conversation == main_for(c, sub.character_id)
        return
    assert w.page in ("character_selection", "home", "error")
    assert not c.presentation_ready and not c.can_send
    assert not w.send_button.isEnabled()


def test_picker_selection_is_explicit_and_uncreated_main_requires_create_action(qapp, gui):
    c, _ = gui(empty=True)
    w = navigation(qapp, gui, c, destination="character_selection")
    assert w.character_picker.currentIndex() == -1
    cid = c.characters[-1][0]
    w.character_picker.setCurrentIndex(w.character_picker.findData(cid))
    assert w.page == "character_selection" and c.snapshot.conversations == ()
    assert not c.presentation_ready and not c.can_send
    assert not w.open_main_button.isEnabled() and w.create_main_button.isEnabled()
    assert not w.open_character_main(cid)
    assert c.snapshot.conversations == () and w.page == "character_selection"
    w.create_main_button.click()
    wait(qapp, lambda: not w.navigation_pending and w.page == "conversation")
    assert c.selected_character_id == cid and c.selected_conversation.role == "MAIN"
    assert len(c.snapshot.conversations) == 1 and c.presentation_ready and c.can_send
    assert not w.create_character_main(cid)
    assert len(c.snapshot.conversations) == 1


def test_character_and_existing_conversation_controls_do_not_route_until_open(qapp, gui):
    c, _ = gui()
    sub = make_sub(qapp, c)
    w = navigation(qapp, gui, c, destination="character_selection")
    w.character_picker.setCurrentIndex(w.character_picker.findData(sub.character_id))
    w.existing_picker.setCurrentIndex(w.existing_picker.findData(sub.id))
    assert w.page == "character_selection" and not c.presentation_ready
    assert w.open_conversation_button.isEnabled()
    w.open_conversation_button.click()
    wait(qapp, lambda: not w.navigation_pending and w.page == "conversation")
    assert c.selected_conversation.id == sub.id and c.presentation_ready and c.can_send


@pytest.mark.parametrize("action", ["go_home", "show_character_selection"])
def test_unsent_input_warns_and_preserves_the_current_conversation(qapp, gui, action):
    c, w = gui()
    selected = c.snapshot.selected
    w.editor.setPlainText("保持する未送信の合成入力")
    assert not getattr(w, action)()
    assert w.page == "conversation" and c.snapshot.selected == selected
    assert w.editor.toPlainText() == "保持する未送信の合成入力"
    assert c.presentation_ready and c.can_send
    assert "未送信" in w.navigation_status.text()


def test_active_request_cannot_leave_conversation_and_stop_still_works(qapp, gui):
    c, w = gui(mode="http-offline", backend_factory=lambda *_: SyntheticBackend("合成応答" * 100, delay=.02))
    w.editor.setPlainText("進行中に画面移動を試す合成入力")
    w.send_button.click()
    wait(qapp, lambda: c.active is not None and c.active.worker is not None and bool(c.partial))
    selected = c.snapshot.selected
    assert not w.go_home() and not w.show_character_selection()
    assert w.page == "conversation" and c.snapshot.selected == selected and c.active is not None
    assert w.stop_button.isEnabled()
    w.stop_button.click()
    settled(qapp, c)
    assert c.snapshot.turns[-1].status == "CANCELLED"
    assert w.go_home() and w.page == "home" and not c.can_send


def test_unsaved_completed_text_keeps_save_actions_and_refuses_page_change(qapp, gui):
    fault = [True]
    gui.faults.append(fault)
    def hook(stage, command, connection):
        if fault[0] and stage == "before_commit" and isinstance(command, TerminalWrite):
            raise OSError("synthetic-navigation-save-fault")
    c, w = gui(mode="http-offline", hook=hook)
    w.editor.setPlainText("完成文保存失敗中の合成入力")
    w.send_button.click()
    wait(qapp, lambda: c.state == "unsaved")
    text = c.unsaved_text
    assert text and not w.go_home() and not w.show_character_selection()
    assert w.page == "conversation" and c.unsaved_text == text
    assert w.retry_button.isEnabled() and w.copy_button.isEnabled() and w.discard_button.isEnabled()
    fault[0] = False
    w.retry_button.click()
    settled(qapp, c)
    assert c.snapshot.turns[-1].status == "SUCCEEDED" and c.session_requests_used == 1
    assert w.show_character_selection() and not c.presentation_ready


@pytest.mark.parametrize("guard", ["audio_cleanup_unconfirmed", "native_construction_unconfirmed"])
def test_unsettled_resource_blocks_home_and_selection_without_hiding_chat(qapp, gui, monkeypatch, guard):
    c, w = gui()
    with monkeypatch.context() as scope:
        scope.setattr(type(c), guard, property(lambda _: True))
        w.render()
        assert not w.go_home() and not w.show_character_selection()
        assert w.page == "conversation"
    assert w.go_home() and w.page == "home" and not c.presentation_ready


def test_route_read_failure_uses_existing_owner_reconciliation_and_never_enables_send(
        qapp, gui, monkeypatch):
    c, _ = gui()
    w = navigation(qapp, gui, c, destination="character_selection")
    target = next(item for item in c.snapshot.conversations if item.id != c.snapshot.selected)
    owner = c.storage
    submit = owner.submit
    def failing(operation, *args, **kwargs):
        if operation == "snapshot":
            result = Future()
            result.set_exception(OSError("synthetic-navigation-load-fault"))
            return result
        return submit(operation, *args, **kwargs)
    with monkeypatch.context() as scope:
        scope.setattr(owner, "submit", failing)
        assert w.open_selected_conversation(target.id)
        wait(qapp, lambda: c._conversation_unconfirmed and not w.navigation_pending)
    assert c.storage is owner and not c.presentation_ready and not c.can_send
    assert w.page in ("home", "character_selection", "error")
    assert w.navigation_retry_button.isEnabled() and "再確認" in w.navigation_status.text()
    assert w.navigation_stack.currentWidget().isAncestorOf(w.navigation_retry_button)
    assert not c.send("読込失敗後の誤受付を拒否") and c.active is None
    w.navigation_retry_button.click()
    settled(qapp, c)
    assert c.storage is owner and not c._conversation_unconfirmed
    assert not c.presentation_ready and not c.can_send


@pytest.mark.parametrize("destination", ["last_character_main", "last_conversation"])
def test_invalid_selection_pointer_is_preserved_and_cannot_auto_route(qapp, gui, tmp_path, destination):
    c, _ = gui()
    item = c.selected_conversation
    p = remembered(tmp_path, c, item)
    target = c.storage.target
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")
    pointer = target.root / "selection.json"
    raw = b"{synthetic-invalid-s18-selection}"
    pointer.write_bytes(raw)
    reopened, _ = gui(target=NormalTarget.prepare(target.root))
    assert reopened.snapshot.selection_repair_needed
    w = navigation(qapp, gui, reopened, preferences=p, destination=destination)
    assert w.page in ("character_selection", "home", "error")
    assert not reopened.presentation_ready and not reopened.can_send
    assert pointer.read_bytes() == raw


def test_busy_audio_blocks_page_change_until_its_current_work_settles(qapp, gui, monkeypatch):
    c, w = gui()
    with monkeypatch.context() as scope:
        scope.setattr(type(c.audio), "busy", property(lambda _: True))
        assert not w.go_home() and not w.show_character_selection()
        assert w.page == "conversation"
    assert w.show_character_selection() and not c.presentation_ready


@pytest.mark.parametrize("page,destination", [
    ("home", "last_character_main"),
    ("character_selection", "last_conversation"),
    ("conversation", "character_selection"),
])
def test_startup_settings_save_preserves_view_selection_and_unsent_input(
        qapp, gui, tmp_path, page, destination):
    from app.normal.startup_settings import StartupSettingsPanel
    c, _ = gui()
    p = remembered(tmp_path, c, c.selected_conversation)
    w = navigation(qapp, gui, c, preferences=p, destination=page)
    selected = c.snapshot.selected
    w.editor.setPlainText("設定保存で消さない合成入力")
    assert w.open_startup_settings()
    panel = w.findChild(StartupSettingsPanel)
    assert panel is not None
    panel.destination_box.setCurrentIndex(panel.destination_box.findData(destination))
    panel.save_button.click()
    assert StartupPreferences(p.path).destination == destination
    assert w.page == page and c.snapshot.selected == selected
    assert w.editor.toPlainText() == "設定保存で消さない合成入力"
    assert c.presentation_ready == (page == "conversation")
    panel.window().close()
    w.editor.clear()


def test_startup_settings_save_failure_keeps_draft_current_view_and_saved_file(
        qapp, gui, tmp_path, monkeypatch):
    from app.normal.startup_settings import StartupSettingsPanel
    c, _ = gui()
    p = remembered(tmp_path, c, c.selected_conversation)
    w = navigation(qapp, gui, c, preferences=p, destination="conversation")
    selected, before = c.snapshot.selected, p.path.read_bytes()
    w.editor.setPlainText("設定保存失敗でも保持する合成入力")
    assert w.open_startup_settings()
    panel = w.findChild(StartupSettingsPanel)
    def fail(_):
        raise OSError("synthetic-startup-preference-save-fault")
    monkeypatch.setattr(p, "set_destination", fail)
    panel.destination_box.setCurrentIndex(panel.destination_box.findData("last_conversation"))
    assert not panel.save()
    assert panel.message.text() and not panel.save_button.isEnabled()
    assert panel.destination_box.currentData() == "last_conversation"
    assert p.path.read_bytes() == before and p.destination == "home"
    assert w.page == "conversation" and c.snapshot.selected == selected and c.presentation_ready
    assert w.editor.toPlainText() == "設定保存失敗でも保持する合成入力"
    panel.window().close()
    w.editor.clear()


@pytest.mark.parametrize("replacement", ["home", "character_selection", "close"])
def test_synchronous_stack_callback_supersedes_the_route_before_send_is_opened(
        qapp, gui, tmp_path, replacement):
    c, _ = gui()
    p = remembered(tmp_path, c, c.selected_conversation)
    w = navigation(qapp, gui, c, preferences=p, destination="character_selection")
    selected = c.snapshot.selected
    callbacks = []
    def on_page(_):
        if w.page != "conversation" or callbacks:
            return
        callbacks.append(w.page)
        if replacement == "close":
            c.begin_close()
        elif replacement == "home":
            assert w.go_home()
        else:
            assert w.show_character_selection()
    w.navigation_stack.currentChanged.connect(on_page)
    w.open_selected_conversation(selected)
    assert callbacks == ["conversation"]
    if replacement == "close":
        wait(qapp, lambda: c.state == "closed")
    else:
        assert w.page == replacement
    assert not w.navigation_pending and not c.presentation_ready and not c.can_send
    assert not c.send("古いrouteからの誤受付を拒否")


def test_close_during_pending_load_keeps_owner_barrier_and_never_revives_old_route(
        qapp, gui, monkeypatch):
    c, _ = gui()
    w = navigation(qapp, gui, c, destination="character_selection")
    target = next(item for item in c.snapshot.conversations if item.id != c.snapshot.selected)
    owner = c.storage
    submit = owner.submit
    delayed, actual = Future(), []
    def held(operation, *args, **kwargs):
        result = submit(operation, *args, **kwargs)
        if operation == "snapshot":
            actual.append(result)
            return delayed
        return result
    with monkeypatch.context() as scope:
        scope.setattr(owner, "submit", held)
        assert w.open_selected_conversation(target.id)
        assert w.navigation_pending and not c.presentation_ready and not c.can_send
        assert not c.send("読み込み中の誤受付を拒否") and c.active is None
        c.begin_close()
        assert c.closing and c.state != "closed" and c.storage is owner
        wait(qapp, lambda: actual[0].done())
        delayed.set_result(actual[0].result())
        wait(qapp, lambda: c.state == "closed")
    assert c.storage is owner and not w.navigation_pending
    assert w.page != "conversation" and not c.presentation_ready and not c.can_send


def test_last_main_without_main_shows_guide_and_requires_explicit_creation(qapp, gui, tmp_path):
    c, _ = gui(empty=True)
    cid = c.characters[-1][0]
    p = StartupPreferences(tmp_path / "launcher" / "startup.json")
    p.remember_conversation(c.storage.target, cid, "f" * 32)
    w = navigation(qapp, gui, c, preferences=p, destination="last_character_main")
    assert w.page == "character_selection" and not c.presentation_ready and not c.can_send
    assert c.snapshot.conversations == () and w.character_picker.currentData() == cid
    assert "未作成" in w.navigation_status.text() and w.create_main_button.isEnabled()
    w.create_main_button.click()
    wait(qapp, lambda: not w.navigation_pending and w.page == "conversation")
    assert len(c.snapshot.conversations) == 1 and c.selected_character_id == cid
    assert c.selected_conversation.role == "MAIN" and c.presentation_ready


def test_unrecorded_startup_never_promotes_the_db_default_to_last_exact_conversation(
        qapp, gui, tmp_path):
    from app.normal.controller import NormalController
    from app.normal.startup import remember_when_ready
    c, _ = gui()
    target = c.storage.target
    default = c.snapshot.selected
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")
    p = StartupPreferences(tmp_path / "launcher" / "startup.json")
    p.remember(target)
    p.set_destination("last_conversation")
    reopened = NormalController(NormalTarget.prepare(target.root), close_timeout=.03)
    gui.controllers.append(reopened)
    remember_when_ready(reopened, p)
    w = navigation(qapp, gui, reopened, preferences=p, destination=p.destination)
    assert reopened.snapshot.selected == default
    assert w.page == "character_selection" and not reopened.presentation_ready
    assert p.last is None and StartupPreferences(p.path).last is None
    assert not reopened.can_send and not reopened.send("fallback会話への誤送信を拒否")


@pytest.mark.parametrize('replacement', ['home', 'conversation'])
def test_picker_reset_callback_keeps_newer_navigation(qapp, gui, replacement):
    c, w = gui()
    cid, selected = c.selected_character_id, c.snapshot.selected
    assert w.show_character_selection()
    w.character_picker.setCurrentIndex(w.character_picker.findData(cid))
    assert w.go_home()
    callbacks = []
    def changed(index):
        if index != -1 or callbacks:
            return
        callbacks.append('entered')
        if replacement == 'home':
            callbacks.append(w.go_home())
        else:
            callbacks.append(w.open_selected_conversation(selected))
    w.character_picker.currentIndexChanged.connect(changed)
    result = w.show_character_selection()
    assert callbacks == ['entered', True]
    assert result is False
    assert w.page == replacement
    assert w.navigation_stack.currentWidget() is (w.home_page if replacement == 'home' else w.conversation_page)
    assert c.presentation_ready is (replacement == 'conversation')


def test_stack_callback_new_open_route_makes_progress(qapp, gui):
    c, w = gui()
    selected = c.snapshot.selected
    other = next(item for item in c.snapshot.conversations if item.id != selected)
    assert w.show_character_selection()
    callbacks = []
    def changed(_):
        if w.page != 'conversation' or callbacks:
            return
        callbacks.append('entered')
        callbacks.append(w.open_selected_conversation(other.id))
    w.navigation_stack.currentChanged.connect(changed)
    w.open_selected_conversation(selected)
    assert callbacks == ['entered', True]
    # The replaced route must arrange future progress; idle DB polling alone
    # currently does not emit changed, so no fresh render is scheduled.
    wait(qapp, lambda: not w.navigation_pending, timeout=.5)
    assert w.page == 'conversation'
    assert c.snapshot.selected == other.id
    assert c.presentation_ready


@pytest.mark.parametrize("page", ["home", "character_selection"])
def test_stalled_shutdown_from_nonchat_keeps_existing_diagnostics_and_force_ui(qapp, gui, monkeypatch, page):
    c, original = gui()
    w = navigation(qapp, gui, c, destination=page)
    w.show()
    qapp.processEvents()
    with monkeypatch.context() as scope:
        scope.setattr(type(c.audio), "physically_closed", property(lambda _: False))
        c.begin_close()
        wait(qapp, lambda: c.shutdown_unconfirmed)
        assert c.state != "closed" and w.navigation_detail_button.isVisible()
        w.navigation_detail_button.click()
        assert w.page == "conversation" and not c.presentation_ready and not c.can_send
        assert w.force_button.isVisible() and not c.storage.physically_closed
    wait(qapp, lambda: c.state == "closed")
