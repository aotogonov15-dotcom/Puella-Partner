"""実Qt・隔離SQLite/INIによる会話一覧と既存navigation barrierの回帰。"""

from concurrent.futures import Future
from dataclasses import replace
import sqlite3
from threading import Event

import pytest
from PySide6.QtCore import Qt

from app.models.conversation import ConversationId
from app.models.conversation_create import CreateConversationCommand
from test_persistent_startup import startup_product, create_main, rows, wait_for, close_startup_product
from test_product_composition import Provider


SUB = ConversationId("b" * 32)
OTHER = ConversationId("c" * 32)


def add(env, cid=SUB, character="test", created=1):
    env.store.create_conversation(CreateConversationCommand(env.store.store_id, cid, character, created)).future.result(5)


def listing(env):
    env.s._list_action.trigger()  # actual product menu entry
    dialog = env.s.conversation_list
    wait_for(lambda: env.s._catalogue is not None and env.s._catalogue.result is not None)
    return dialog


def choose(env, cid):
    dialog = env.s.conversation_list
    for index in range(dialog.rows.topLevelItemCount()):
        item = dialog.rows.topLevelItem(index)
        if item.data(0, Qt.ItemDataRole.UserRole) == cid:
            dialog.rows.setCurrentItem(item)
            dialog.open_button.click()
            return
    pytest.fail("expected saved Conversation absent from UI")


def send(env, body):
    env.window.message_input.setText(body)
    env.window.send_current_message()
    wait_for(lambda: not env.p.ux.snapshot().needs_attention)


def test_list_history_continue_isolated_and_main_default(startup_product):
    env = startup_product()
    main = create_main(env)
    add(env)
    add(env, OTHER, "other")
    send(env, "synthetic main history")
    listing(env)
    choose(env, SUB)
    wait_for(lambda: env.s.sending_ready)
    send(env, "synthetic sub history")
    env.s.select_character(env.s.profiles["test"])
    wait_for(lambda: env.s.sending_ready)
    assert env.p.binding.selection.conversation.conversation_id == main
    assert "synthetic main history" in env.window.history_edit.toPlainText()
    assert "synthetic sub history" not in env.window.history_edit.toPlainText()
    before = (env.store.storage_location.read_bytes(), (env.directory / "settings.ini").read_bytes())
    selection, activation = env.p.binding.selection, env.window.chat_activation
    dialog = listing(env)
    assert dialog.rows.topLevelItemCount() == 2
    ids = [dialog.rows.topLevelItem(i).text(3) for i in range(2)]
    assert set(ids) == {main.value, SUB.value} and OTHER.value not in ids
    item = next(dialog.rows.topLevelItem(i) for i in range(2) if ids[i] == main.value)
    assert "メインチャット" in item.text(1) and "現在" in item.text(1)
    assert env.p.binding.selection is selection and env.s.sending_ready
    assert before == (env.store.storage_location.read_bytes(), (env.directory / "settings.ini").read_bytes())
    calls = len(env.provider.calls)
    choose(env, SUB)
    wait_for(lambda: env.s.sending_ready)
    assert env.window.chat_activation is activation
    assert len(env.provider.calls) == calls
    assert "synthetic sub history" in env.window.history_edit.toPlainText()
    assert "synthetic main history" not in env.window.history_edit.toPlainText()
    send(env, "synthetic selected continuation")
    assert rows(env)[-1][0] == SUB.value
    assert env.provider.calls[-1].conversation_id == SUB
    assert [pair.user_text for pair in env.provider.calls[-1].historical_pairs] == ["synthetic sub history"]
    assert env.s.settings.main_for(env.store.store_id, "test").conversation_id == main


def test_empty_list_does_not_create_or_promote(startup_product):
    env = startup_product()
    env.s.select_character(env.s.profiles["test"])
    wait_for(lambda: env.s.page == "create_main")
    dialog = listing(env)
    assert dialog.rows.topLevelItemCount() == 0 and not dialog.open_button.isEnabled()
    assert "ありません" in dialog.detail.text()
    assert rows(env, "SELECT count(*) FROM conversations") == [(0,)]
    assert env.s._navigation.stage == "missing_main"
    dialog.close_button.click()
    env.s.create_main()
    wait_for(lambda: env.s.sending_ready)


def test_live_list_excludes_tombstone_and_keeps_main_mapping(startup_product):
    env = startup_product()
    main = create_main(env)
    add(env)
    location, directory = env.store.storage_location, env.directory
    close_startup_product(env)
    # Test-only historical fixture, mutated with no live Storage owner.
    with sqlite3.connect(location) as db:
        db.execute("UPDATE conversations SET state='DELETED', title=NULL, deleted_at_us=2, "
                   "delete_op_id=?, revision=revision+1 WHERE conversation_id=?", ("d" * 32, SUB.value))
    resumed = startup_product(directory=directory)
    resumed.s.select_character(resumed.s.profiles["test"])
    wait_for(lambda: resumed.s.sending_ready)
    dialog = listing(resumed)
    assert dialog.rows.topLevelItemCount() == 1 and dialog.rows.topLevelItem(0).text(3) == main.value
    assert len(resumed.store.read_product_conversations("test").result(5)) == 2  # old API retained
    assert resumed.s.settings.main_for(resumed.store.store_id, "test").conversation_id == main


def test_list_view_with_editor_text_refuses_switch_and_preserves_revision(startup_product):
    env = startup_product()
    main = create_main(env)
    add(env)
    env.window.message_input.setText("synthetic retained draft")
    revision = env.window.chat_panel.input_revision
    listing(env)
    choose(env, SUB)
    assert env.window.message_input.text() == "synthetic retained draft"
    assert env.window.chat_panel.input_revision == revision
    assert env.p.binding.selection.conversation.conversation_id == main
    assert env.p.ux.dialog.isVisible()
    env.p.ux.continue_button.click()
    env.window.send_current_message()
    wait_for(lambda: not env.p.ux.snapshot().needs_attention)
    assert rows(env)[0][0] == main.value
    choose(env, SUB)
    wait_for(lambda: env.s.sending_ready and env.p.binding.selection.conversation.conversation_id == SUB)


@pytest.mark.parametrize("damage", ["submit", "prepare", "future", "store", "session", "read", "character", "rows"])
def test_list_failure_keeps_current_ready_and_explicit_retry(startup_product, monkeypatch, damage):
    env = startup_product()
    main = create_main(env)
    add(env)
    selection = env.p.binding.selection
    def fail(*args, **kwargs):
        raise OSError("synthetic list failure")
    with monkeypatch.context() as patch:
        if damage == "prepare":
            patch.setattr(env.store, "prepare_product_read", fail)
        else:
            read = env.store.read_product_conversation_list
            def altered(character_id, *, submission):
                if damage == "submit":
                    return fail()
                if damage == "future":
                    submission.future.set_exception(OSError("synthetic read failure"))
                else:
                    result = read(character_id).result(5)
                    changes = {"store": dict(store_id="f" * 32), "session": dict(owner_session_id="f" * 32),
                        "read": dict(read_id="f" * 32), "character": dict(character_id="other"),
                        "rows": dict(conversations=(replace(result.conversations[0],
                            conversation=replace(result.conversations[0].conversation, character_id="other")),))}
                    submission.future.set_result(replace(result, read_id=submission.read_id, **changes[damage])
                        if damage != "read" else replace(result, **changes[damage]))
                return submission.future
            patch.setattr(env.store, "read_product_conversation_list", altered)
        env.s.show_conversations()
        wait_for(lambda: env.s.conversation_list.refresh_button.isEnabled())
        assert not env.s.conversation_list.open_button.isEnabled()
        assert env.s.sending_ready and env.p.binding.selection is selection
    env.s.conversation_list.refresh_button.click()
    wait_for(lambda: env.s._catalogue.result is not None)
    choose(env, SUB)
    wait_for(lambda: env.s.sending_ready)
    assert env.p.binding.selection.conversation.conversation_id == SUB
    assert env.s.settings.main_for(env.store.store_id, "test").conversation_id == main


def test_list_return_loss_collects_original_read_once(startup_product, monkeypatch):
    env = startup_product()
    create_main(env)
    read, calls = env.store.read_product_conversation_list, []
    def lost(character_id, *, submission):
        calls.append(submission)
        read(character_id, submission=submission)
        raise RuntimeError("synthetic return loss")
    monkeypatch.setattr(env.store, "read_product_conversation_list", lost)
    listing(env)
    assert len(calls) == 1 and calls[0].accepted
    assert not any(job.kind == "conversation_list" for job in env.s._jobs)


def test_stale_ui_delivery_after_refresh_does_not_open_or_clear_latest(startup_product):
    env = startup_product()
    create_main(env)
    add(env)
    dialog = listing(env)
    previous = env.s._catalogue
    dialog.refresh_button.click()
    wait_for(lambda: env.s._catalogue.result is not None)
    current, selection = env.s._catalogue, env.p.binding.selection
    dialog.conversation_requested.emit(previous, SUB)
    assert env.s._catalogue is current and env.p.binding.selection is selection
    choose(env, SUB)
    wait_for(lambda: env.s.sending_ready and env.p.binding.selection is not selection)


@pytest.mark.parametrize("reentry", ["return_loss", "refresh"])
def test_list_render_failure_or_reentry_retains_latest_and_chat(startup_product, monkeypatch, reentry):
    env = startup_product()
    create_main(env)
    add(env)
    dialog = env.s.conversation_list
    present = dialog.present
    fired = []
    def render(*args, **kwargs):
        result = present(*args, **kwargs)
        if not fired:
            fired.append(True)
            if reentry == "refresh":
                env.s.show_conversations()
            else:
                raise RuntimeError("synthetic render return loss")
        return result
    with monkeypatch.context() as patch:
        patch.setattr(dialog, "present", render)
        env.s.show_conversations()
        if reentry == "return_loss":
            wait_for(lambda: dialog.refresh_button.isEnabled() and not env.s._jobs)
            assert env.s._catalogue.result is None and not dialog.open_button.isEnabled()
            dialog.refresh_button.click()
        wait_for(lambda: env.s._catalogue.result is not None and not env.s._jobs)
    assert env.s.sending_ready and dialog.rows.topLevelItemCount() == 2
    choose(env, SUB)
    wait_for(lambda: env.s.sending_ready and env.p.binding.selection.conversation.conversation_id == SUB)


def test_list_order_uses_updated_created_and_binary_id_and_read_kind_is_exact(startup_product):
    env = startup_product()
    create_main(env)
    ids = [ConversationId(value * 32) for value in ("e", "d", "c", "a")]
    for cid, created in zip(ids, (2, 2, 1, 1)):
        add(env, cid, created=created)
    result = env.store.read_product_conversation_list("test").result(5)
    assert [row.conversation.conversation_id for row in result.conversations][1:] == [ids[1], ids[0], ids[3], ids[2]]
    submission = env.store.prepare_product_read("test", listing=True)
    with pytest.raises(ValueError, match="exact prepared"):
        env.store.read_product_conversations("test", submission=submission)
    assert not submission.accepted
    env.store.read_product_conversation_list("test", submission=submission).result(5)
    assert submission.accepted
    assert env.store.read_product_conversation_list("test", submission=submission) is submission.future


@pytest.mark.parametrize("invalid", [OTHER, ConversationId("d" * 32), None, "invalid"])
def test_unlisted_selection_never_navigates(startup_product, invalid):
    env = startup_product()
    create_main(env)
    add(env, OTHER, "other")
    listing(env)
    selection = env.p.binding.selection
    env.s.select_listed_conversation(invalid)
    assert env.p.binding.selection is selection and env.s.sending_ready
    assert not env.provider.calls


def test_saved_row_disappeared_is_revalidated_no_fallback(startup_product, monkeypatch):
    env = startup_product()
    main = create_main(env)
    add(env)
    listing(env)
    read = env.store.read_conversation
    def absent(cid):
        submission = read(cid)
        # Storage remains owned; inject only its metadata delivery evidence.
        result = submission.future.result(5)
        future = Future()
        future.set_result(replace(result, conversation=None, revision=None))
        return replace(submission, future=future)
    with monkeypatch.context() as patch:
        patch.setattr(env.store, "read_conversation", absent)
        choose(env, SUB)
        wait_for(lambda: env.s.page == "error")
        assert not env.s.sending_ready and env.p.binding.selection is None
        assert not env.provider.calls
    listing(env)  # a failed open must still allow choosing another saved row
    choose(env, main)
    wait_for(lambda: env.s.sending_ready)
    assert env.p.binding.selection.conversation.conversation_id == main


@pytest.mark.parametrize("gate", ["provider", "before_initial_commit", "before_terminal_commit"])
def test_selection_refused_during_chat_or_save_then_stop_continue(startup_product, gate):
    entered, release = Event(), Event()
    provider = Provider()
    def stream(snapshot, *, on_delta, is_cancelled):
        provider.calls.append(snapshot)
        on_delta("synthetic old preview")
        if gate == "provider":
            entered.set()
            assert release.wait(15)
        return provider.result
    provider.stream_snapshot_with_metrics = stream
    def hook(event):
        if event == gate:
            entered.set()
            assert release.wait(15)
    env = startup_product(provider=provider, hook=hook)
    main = create_main(env)
    add(env)
    listing(env)
    selection = env.p.binding.selection
    try:
        env.window.message_input.setText("synthetic gated input")
        env.window.send_current_message()
        wait_for(entered.is_set)
        choose(env, SUB)
        assert env.p.binding.selection is selection and env.p.ux.dialog.isVisible()
        assert env.s.conversation_list.isVisible()
        env.p.ux.continue_button.click()
        if gate == "provider":
            wait_for(env.window.chat_panel.stop_button.isEnabled)
            env.window.chat_panel.stop_button.click()
        release.set()
        wait_for(lambda: not env.p.ux.snapshot().needs_attention)
        assert rows(env)[0][0] == main.value
        assert rows(env)[0][1] == ("CANCELLED" if gate == "provider" else "SUCCEEDED")
        choose(env, SUB)  # explicit retry; refusal did not queue this switch
        wait_for(lambda: env.s.sending_ready and env.p.binding.selection is not selection)
        assert "synthetic old preview" not in env.window.history_edit.toPlainText()
        assert env.p.binding.selection.conversation.conversation_id == SUB
        send(env, "synthetic after safe switch")
        assert rows(env)[-1][0] == SUB.value
    finally:
        release.set()


@pytest.mark.parametrize("change", ["character", "close", "dismiss", "reopen", "repeat"])
def test_pending_list_stale_or_close_keeps_physical_owner(startup_product, change):
    entered, release = Event(), Event()
    armed = Event()
    def hook(event):
        if event == "before_product_read" and armed.is_set():
            armed.clear()
            entered.set()
            assert release.wait(15)
    env = startup_product(hook=hook)
    create_main(env)
    other = replace(env.s.profiles["test"], character_id="other", display_name="Other")
    env.s.profiles["other"] = other
    add(env, OTHER, "other")
    armed.set()
    try:
        env.s.show_conversations()
        wait_for(entered.is_set)
        assert any(job.kind == "conversation_list" for job in env.s._jobs)
        if change == "character":
            env.s.select_character(other)
            env.s.select_listed_conversation(OTHER)
        elif change == "close":
            env.close.request_close()
            assert not env.root.qt_disposed and not env.store.observe().physically_closed
            env.s.select_listed_conversation(OTHER)
        elif change == "dismiss":
            env.s.conversation_list.close_button.click()
        elif change == "reopen":
            env.s.conversation_list.close_button.click()
            env.s.show_conversations()
        else:
            catalogue = env.s._catalogue
            env.s.show_conversations()
            assert env.s._catalogue is catalogue
            assert len([job for job in env.s._jobs if job.kind == "conversation_list"]) == 1
        release.set()
        if change == "close":
            wait_for(lambda: env.root.qt_disposed)
            assert env.s.settled and env.store.observe().physically_closed
        elif change == "character":
            wait_for(lambda: env.s.page == "error")  # no main mapping for Other
            assert env.s._catalogue is None and env.s.conversation_list.rows.topLevelItemCount() == 0
            dialog = listing(env)
            assert dialog.rows.topLevelItemCount() == 1
            assert dialog.rows.topLevelItem(0).text(3) == OTHER.value
            choose(env, OTHER)
            wait_for(lambda: env.s.sending_ready)
            send(env, "synthetic other continuation")
            assert rows(env)[-1][0] == OTHER.value
        elif change == "dismiss":
            wait_for(lambda: not env.s._jobs)
            assert env.s._catalogue is None and not env.s.conversation_list.isVisible()
        else:
            wait_for(lambda: env.s._catalogue.result is not None)
            assert env.s.conversation_list.rows.topLevelItemCount() == 1
    finally:
        release.set()
