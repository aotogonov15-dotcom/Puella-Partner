"""実Qtと一時SQLite/INI。タイトル更新だけの製品契約を検証する。"""

from dataclasses import replace
import sqlite3
from threading import Event

import pytest
from PySide6.QtCore import Qt

from app.models.conversation_create import AttemptDurability, AttemptState
from app.services.conversation_store import StoragePhase
from test_persistent_startup import startup_product, create_main, rows, wait_for
from test_conversation_list import listing, choose, send, add, SUB, OTHER
from test_product_composition import Provider


def edit(env, cid, title):
    dialog = env.s.conversation_list
    for i in range(dialog.rows.topLevelItemCount()):
        item = dialog.rows.topLevelItem(i)
        if item.data(0, Qt.ItemDataRole.UserRole) == cid:
            dialog.rows.setCurrentItem(item)
            dialog.rename_button.click()
            dialog.title_input.setText(title)
            dialog.save_title_button.click()
            return
    pytest.fail("rename target absent")


def renamed(env, cid, title):
    wait_for(lambda: not any(j.kind == "rename" for j in env.s._jobs)
             and env.s._catalogue is not None and env.s._catalogue.result is not None
             and any(r.conversation.conversation_id == cid and r.title == title
                     for r in env.s._catalogue.result.conversations))


def collect_and_ack(env, submission):
    result = env.store.collect_rename(submission, env.s)
    env.store.acknowledge_rename(submission, env.s, result)
    return result


@pytest.mark.parametrize("target", ["main", "sub"])
def test_ui_rename_unicode_preserves_identity_history_context_settings(startup_product, target):
    env = startup_product()
    main = create_main(env)
    send(env, "synthetic original history")
    add(env)
    add(env, OTHER, "other")
    if target == "sub":
        listing(env)
        choose(env, SUB)
        wait_for(lambda: env.s.sending_ready)
        send(env, "synthetic sub history")
    cid = main if target == "main" else SUB
    selection, activation, history = env.p.binding.selection, env.window.chat_activation, env.s._navigation.history
    before_turns = rows(env, "SELECT * FROM turns")
    before_settings = (env.directory / "settings.ini").read_bytes()
    before = rows(env, "SELECT * FROM conversations ORDER BY conversation_id")
    dialog = listing(env)
    edit(env, cid, "　日本語🌸の会話　")
    renamed(env, cid, "日本語🌸の会話")
    assert env.window.chat_panel.conversation_title.text() == "日本語🌸の会話"
    assert env.p.binding.selection is selection and env.window.chat_activation is activation
    assert env.s._navigation.history is history and env.s.sending_ready
    assert rows(env, "SELECT * FROM turns") == before_turns
    assert (env.directory / "settings.ini").read_bytes() == before_settings
    after = rows(env, "SELECT * FROM conversations ORDER BY conversation_id")
    for old, new in zip(before, after):
        if old[0] != cid.value:
            assert old == new
        else:
            assert new[2] == "日本語🌸の会話" and new[6:8] == (old[6] + 1, old[7] + 1)
            assert new[10] and all(old[i] == new[i] for i in (0, 1, 3, 4, 8, 9, 11))
    # Switch away and reopen through the existing history pipeline.
    choose(env, SUB if target == "main" else main)
    wait_for(lambda: env.s.sending_ready)
    listing(env)
    choose(env, cid)
    wait_for(lambda: env.s.sending_ready)
    assert env.window.chat_panel.conversation_title.text() == "日本語🌸の会話"
    send(env, "synthetic continuation")
    assert [p.user_text for p in env.provider.calls[-1].historical_pairs] == [
        "synthetic original history" if target == "main" else "synthetic sub history"]
    assert env.provider.calls[-1].conversation_id == cid


@pytest.mark.parametrize("title", ["", " \u3000\u2003", "あ" * 81, "x\nline", "x\tline", "x\x00y", "x\x85y", "x\u2028y", "\ud800", " " * 4097 + "a"])
def test_invalid_title_keeps_editor_and_does_not_write(startup_product, title):
    env = startup_product()
    main = create_main(env)
    listing(env)
    catalogue = env.s._catalogue
    before = rows(env, "SELECT * FROM conversations")
    env.s.rename_listed_conversation(catalogue, main, title)
    assert rows(env, "SELECT * FROM conversations") == before
    assert not any(j.kind == "rename" for j in env.s._jobs)
    assert env.s.sending_ready and "1〜80" in env.s.conversation_list.detail.text()


def test_boundary_duplicate_titles_and_captured_edit_target(startup_product):
    env = startup_product()
    main = create_main(env)
    add(env)
    listing(env)
    edit(env, main, "あ" * 80)
    renamed(env, main, "あ" * 80)
    edit(env, SUB, "あ" * 80)
    renamed(env, SUB, "あ" * 80)
    assert rows(env, "SELECT DISTINCT title FROM conversations") == [("あ" * 80,)]
    dialog = env.s.conversation_list
    items = {dialog.rows.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole): dialog.rows.topLevelItem(i) for i in range(2)}
    dialog.rows.setCurrentItem(items[main])
    dialog.rename_button.click()
    dialog.rows.setCurrentItem(items[SUB])
    dialog.title_input.setText("captured main")
    dialog.save_title_button.click()
    renamed(env, main, "captured main")
    assert rows(env, "SELECT title FROM conversations WHERE conversation_id='" + SUB.value + "'") == [("あ" * 80,)]


def test_cancel_and_enter_key_use_explicit_commit_without_extra_write(startup_product):
    from PySide6.QtTest import QTest
    env = startup_product()
    main = create_main(env)
    dialog = listing(env)
    dialog.rows.setCurrentItem(dialog.rows.topLevelItem(0))
    dialog.rename_button.click()
    dialog.title_input.setText("cancelled title")
    dialog.cancel_title_button.click()
    assert not dialog.title_input.isVisible()
    assert rows(env, "SELECT title_revision FROM conversations") == [(1,)]
    dialog.rename_button.click()
    dialog.title_input.setText("Enterで保存🌸")
    QTest.keyClick(dialog.title_input, Qt.Key.Key_Return)
    renamed(env, main, "Enterで保存🌸")
    assert rows(env, "SELECT title_revision FROM conversations") == [(2,)]


def test_foreign_character_and_stale_catalogue_are_rejected(startup_product):
    env = startup_product()
    main = create_main(env)
    add(env, OTHER, "other")
    listing(env)
    old = env.s._catalogue
    env.s.rename_listed_conversation(old, OTHER, "wrong character")
    other = replace(env.s.profiles["test"], character_id="other", display_name="Other")
    env.s.profiles["other"] = other
    env.s.select_character(other)
    wait_for(lambda: env.s.page == "error")  # existing unowned main catalogue
    env.s.rename_listed_conversation(old, main, "stale")
    assert rows(env, "SELECT DISTINCT title FROM conversations") == [("新しい会話",)]
    # Storage independently validates exact Character even with a forged row.
    submission = env.store.prepare_rename("test", OTHER, "forbidden", env.s, expected_title_revision=1)
    env.store.submit_rename(submission)
    wait_for(submission.returned.is_set)
    result = collect_and_ack(env, submission)
    assert result.code == "REJECTED" and result.durability is AttemptDurability.NOT_COMMITTED
    assert rows(env, "SELECT DISTINCT title FROM conversations") == [("新しい会話",)]


@pytest.mark.parametrize("change", ["duplicate", "switch", "character", "close", "hidden"])
def test_pending_rename_retains_exact_target_and_collects_after_navigation(startup_product, change):
    entered, release = Event(), Event()
    def hook(event):
        if event == "before_rename_commit":
            entered.set()
            assert release.wait(15)
    env = startup_product(hook=hook)
    main = create_main(env)
    add(env)
    listing(env)
    catalogue = env.s._catalogue
    try:
        edit(env, main, "確定タイトル")
        wait_for(entered.is_set)
        job = next(j for j in env.s._jobs if j.kind == "rename")
        assert env.store.observe().pending_handoffs > 0 and not job.submission.acknowledged
        env.s.rename_listed_conversation(catalogue, SUB, "duplicate")
        if change == "switch":
            from app.services.user_settings import ConversationRef
            env.s.open_saved(ConversationRef(env.store.store_id, "test", SUB))
        elif change == "character":
            other = replace(env.s.profiles["test"], character_id="other", display_name="Other")
            env.s.profiles["other"] = other
            env.s.select_character(other)
        elif change == "hidden":
            env.s.conversation_list.close()
        elif change == "close":
            env.close.request_close()
            assert not env.root.qt_disposed and not env.store.observe().physically_closed
        release.set()
        if change == "close":
            wait_for(lambda: env.root.qt_disposed)
            assert env.s.settled and env.store.observe().physically_closed
        else:
            wait_for(lambda: not any(j.kind == "rename" for j in env.s._jobs))
            if change == "switch":
                wait_for(lambda: env.s.sending_ready)
                assert env.p.binding.selection.conversation.conversation_id == SUB
                assert env.window.chat_panel.conversation_title.text() == "新しい会話"
            elif change == "character":
                wait_for(lambda: env.s.page == "create_main")
                assert env.p.binding.selection is None
            elif change == "hidden":
                assert env.window.chat_panel.conversation_title.text() == "確定タイトル"
        assert job.submission.acknowledged
        assert rows(env, "SELECT title, title_revision FROM conversations WHERE conversation_id='" + main.value + "'") == [("確定タイトル", 2)]
        assert rows(env, "SELECT title FROM conversations WHERE conversation_id='" + SUB.value + "'") == [("新しい会話",)]
    finally:
        release.set()


@pytest.mark.parametrize("boundary", ["before_rename_update", "before_rename_commit", "rename_commit_attempted", "after_rename_commit"])
def test_faults_never_report_unconfirmed_success_or_retry(startup_product, boundary):
    calls = []
    def hook(event):
        if event == "before_rename_transaction":
            calls.append(event)
        if event == boundary:
            raise RuntimeError("synthetic metadata fault")
    env = startup_product(hook=hook)
    main = create_main(env)
    listing(env)
    catalogue = env.s._catalogue
    edit(env, main, "fault title")
    wait_for(lambda: not any(j.kind == "rename" for j in env.s._jobs))
    env.s.rename_listed_conversation(catalogue, main, "retry forbidden")
    assert len(calls) == 1
    if boundary == "after_rename_commit":
        assert rows(env, "SELECT title FROM conversations") == [("fault title",)]
        assert "保存しました" in env.window.statusBar().currentMessage()
    else:
        assert rows(env, "SELECT title FROM conversations") == [("新しい会話",)]
        assert "保存しました" not in env.window.statusBar().currentMessage()
        assert env.store.phase is StoragePhase.FAILED
        if boundary == "rename_commit_attempted":
            assert "UNKNOWN" in env.window.statusBar().currentMessage()


def test_lost_commit_ack_is_unknown_even_if_durable(startup_product, monkeypatch):
    from app.services import conversation_store as storage
    real_connect = sqlite3.connect
    armed = Event()
    class LostAck(sqlite3.Connection):
        def commit(self):
            super().commit()
            if armed.is_set():
                armed.clear()
                raise sqlite3.OperationalError("synthetic commit ack loss")
    monkeypatch.setattr(storage.sqlite3, "connect", lambda *a, **kw: real_connect(*a, factory=LostAck, **kw))
    env = startup_product()
    main = create_main(env)
    listing(env)
    armed.set()
    edit(env, main, "保存済みだが未確認")
    wait_for(lambda: not any(j.kind == "rename" for j in env.s._jobs))
    assert env.store.phase is StoragePhase.FAILED
    assert rows(env, "SELECT title, title_revision FROM conversations") == [("保存済みだが未確認", 2)]
    assert "UNKNOWN" in env.window.statusBar().currentMessage()
    assert env.window.chat_panel.conversation_title.text() != "保存済みだが未確認"


def test_unknown_handoff_does_not_certify_physical_close(startup_product, monkeypatch):
    from app.services import conversation_store as storage
    real_connect = sqlite3.connect
    armed, entered, release = Event(), Event(), Event()
    rollbacks = []
    class SlowSettlement(sqlite3.Connection):
        def rollback(self):
            if armed.is_set():
                rollbacks.append(True)
                if len(rollbacks) == 1:
                    raise sqlite3.OperationalError("synthetic rollback failure")
                entered.set()
                assert release.wait(15)
            return super().rollback()
    monkeypatch.setattr(storage.sqlite3, "connect", lambda *a, **kw: real_connect(*a, factory=SlowSettlement, **kw))
    def hook(event):
        if armed.is_set() and event == "before_rename_commit":
            raise RuntimeError("synthetic failed mutation")
    env = startup_product(hook=hook)
    main = create_main(env)
    listing(env)
    armed.set()
    try:
        edit(env, main, "uncommitted metadata")
        wait_for(entered.is_set)
        wait_for(lambda: not any(j.kind == "rename" for j in env.s._jobs))
        assert "UNKNOWN" in env.window.statusBar().currentMessage()
        assert env.store._unknown_rename_results
        assert not env.store.observe().physically_closed
        env.close.request_close()
        assert not env.root.qt_disposed
        release.set()
        wait_for(lambda: env.root.qt_disposed)
        assert env.s.settled and env.store.observe().physically_closed
        assert rows(env, "SELECT title FROM conversations") == [("新しい会話",)]
        assert all(r.durability is AttemptDurability.UNKNOWN for r in env.store._unknown_rename_results.values())
    finally:
        release.set()


def test_return_loss_joins_exact_operation_without_resubmit(startup_product, monkeypatch):
    env = startup_product()
    main = create_main(env)
    listing(env)
    submit = env.store.submit_rename
    calls = []
    def lost(submission):
        calls.append(submission)
        submit(submission)
        raise RuntimeError("synthetic return loss")
    monkeypatch.setattr(env.store, "submit_rename", lost)
    edit(env, main, "返却喪失")
    renamed(env, main, "返却喪失")
    assert len(calls) == 1 and calls[0].acknowledged
    assert rows(env, "SELECT title_revision FROM conversations") == [(2,)]


def test_queue_append_return_loss_is_not_double_enqueued(startup_product, monkeypatch):
    env = startup_product()
    main = create_main(env)
    listing(env)
    queue = env.store._thread.commands
    original = queue._put
    def lost(job):
        original(job)
        if job is not None and type(job).__name__ == "_RenameJob":
            raise RuntimeError("synthetic post-append failure")
    monkeypatch.setattr(queue, "_put", lost)
    edit(env, main, "queue return loss")
    renamed(env, main, "queue return loss")
    assert rows(env, "SELECT title_revision FROM conversations") == [(2,)]


@pytest.mark.parametrize("field", ["character_id", "conversation_id", "owner_session_id", "store_id", "title"])
def test_mismatched_result_cannot_update_title_or_report_success(startup_product, monkeypatch, field):
    from app.models.conversation import ConversationId
    env = startup_product()
    main = create_main(env)
    listing(env)
    complete = env.s._complete
    def mismatch(job, result):
        if job.kind == "rename":
            result = replace(result, command=replace(result.command,
                **{field: ConversationId("f" * 32) if field == "conversation_id" else "wrong"}))
        return complete(job, result)
    monkeypatch.setattr(env.s, "_complete", mismatch)
    edit(env, main, "durable title")
    wait_for(lambda: not any(j.kind == "rename" for j in env.s._jobs))
    assert env.window.chat_panel.conversation_title.text() == "新しい会話"
    assert "保存しました" not in env.window.statusBar().currentMessage()
    assert rows(env, "SELECT title FROM conversations") == [("durable title",)]
    assert env.s.sending_ready


def test_success_projection_reentry_does_not_overwrite_new_conversation(startup_product, monkeypatch):
    env = startup_product()
    main = create_main(env)
    add(env)
    listing(env)
    title = env.window.chat_panel.set_conversation_title
    reentered = []
    def reenter(selection, text):
        title(selection, text)
        if text == "renamed main" and not reentered:
            reentered.append(True)
            from app.services.user_settings import ConversationRef
            env.s.open_saved(ConversationRef(env.store.store_id, "test", SUB))
    monkeypatch.setattr(env.window.chat_panel, "set_conversation_title", reenter)
    edit(env, main, "renamed main")
    wait_for(lambda: env.s.sending_ready and env.p.binding.selection.conversation.conversation_id == SUB)
    assert env.window.chat_panel.conversation_title.text() == "新しい会話"
    assert rows(env, "SELECT title FROM conversations WHERE conversation_id='" + main.value + "'") == [("renamed main",)]


def test_prepared_operation_joins_once_and_exact_owner_collects(startup_product):
    env = startup_product()
    main = create_main(env)
    submission = env.store.prepare_rename("test", main, "exact owner", env.s, expected_title_revision=1)
    env.store.submit_rename(submission)
    env.store.submit_rename(submission)
    wait_for(submission.returned.is_set)
    with pytest.raises(RuntimeError):
        env.store.collect_rename(submission, object())
    assert env.store.observe().pending_handoffs > 0
    result = collect_and_ack(env, submission)
    assert result.command is submission.command and result.durability is AttemptDurability.COMMITTED
    with pytest.raises(ValueError):
        env.store.submit_rename(submission)
    assert rows(env, "SELECT title_revision FROM conversations") == [(2,)]


def test_expected_title_revision_conflict_preserves_intervening_rename(startup_product):
    env = startup_product()
    main = create_main(env)
    listing(env)
    submission = env.store.prepare_rename("test", main, "intervening title", env.s, expected_title_revision=1)
    env.store.submit_rename(submission)
    wait_for(submission.returned.is_set)
    assert collect_and_ack(env, submission).code == "CONFIRMED"
    edit(env, main, "stale overwrite")
    wait_for(lambda: not any(j.kind == "rename" for j in env.s._jobs))
    assert rows(env, "SELECT title, title_revision FROM conversations") == [("intervening title", 2)]
    assert "既に変更" in env.window.statusBar().currentMessage()
    env.s.conversation_list.refresh_button.click()
    wait_for(lambda: env.s._catalogue.result is not None)
    edit(env, main, "fresh edit")
    renamed(env, main, "fresh edit")
    assert rows(env, "SELECT title_revision FROM conversations") == [(3,)]


def test_exact_prior_commit_is_idempotent_and_old_replay_is_superseded(startup_product):
    env = startup_product()
    main = create_main(env)
    def execute(submission):
        env.store.submit_rename(submission)
        wait_for(submission.returned.is_set)
        return collect_and_ack(env, submission)
    original = env.store.prepare_rename("test", main, "first title", env.s, expected_title_revision=1)
    assert execute(original).code == "CONFIRMED"
    def replay():
        return replace(original, returned=Event(), accepted=False, acknowledged=False, result=None)
    assert execute(replay()).code == "EXACT_PRIOR_COMMIT"
    assert rows(env, "SELECT title_revision FROM conversations") == [(2,)]
    later = env.store.prepare_rename("test", main, "later title", env.s, expected_title_revision=2)
    assert execute(later).code == "CONFIRMED"
    assert execute(replay()).code == "CONFLICT"
    assert rows(env, "SELECT title, title_revision FROM conversations") == [("later title", 3)]
    with pytest.raises(ValueError):
        env.store.submit_rename(replace(replay(), command=replace(original.command, title="reused id")))


@pytest.mark.parametrize("change", ["home", "input", "close", "duplicate"])
def test_ui_message_reentry_cannot_submit_stale_operation(startup_product, monkeypatch, change):
    env = startup_product()
    main = create_main(env)
    listing(env)
    message = env.s.conversation_list.message
    entered = []
    def reenter(text, **kw):
        message(text, **kw)
        if "保存しています" in text and not entered:
            entered.append(True)
            if change == "home":
                env.s.home()
            elif change == "input":
                env.window.message_input.setText("synthetic reentry draft")
            elif change == "duplicate":
                env.s.rename_listed_conversation(env.s._catalogue, main, "nested title")
            else:
                env.close.request_close()
    monkeypatch.setattr(env.s.conversation_list, "message", reenter)
    edit(env, main, "outer title")
    if change == "duplicate":
        # Nested navigation preflight is not reached while a rename job exists.
        renamed(env, main, "outer title")
    else:
        if change == "close":
            wait_for(lambda: env.root.qt_disposed)
        assert rows(env, "SELECT title FROM conversations") == [("新しい会話",)]
        if change == "input":
            assert env.window.message_input.text() == "synthetic reentry draft"
            env.window.message_input.clear()


@pytest.mark.parametrize("gate", ["provider", "before_initial_commit", "before_terminal_commit", "draft"])
def test_chat_save_stop_and_draft_protection_preserved(startup_product, gate):
    entered, release = Event(), Event()
    provider = Provider()
    def stream(snapshot, *, on_delta, is_cancelled):
        provider.calls.append(snapshot)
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
    listing(env)
    try:
        env.window.message_input.setText("synthetic protected body")
        if gate != "draft":
            env.window.send_current_message()
            wait_for(entered.is_set)
        edit(env, main, "must refuse")
        assert not any(j.kind == "rename" for j in env.s._jobs)
        assert rows(env, "SELECT title FROM conversations") == [("新しい会話",)]
        assert env.p.ux.dialog.isVisible()
        env.p.ux.continue_button.click()
        if gate == "provider":
            wait_for(env.window.chat_panel.stop_button.isEnabled)
            env.window.chat_panel.stop_button.click()
        release.set()
        if gate == "draft":
            assert env.window.message_input.text() == "synthetic protected body"
            env.window.message_input.clear()
        else:
            wait_for(lambda: not env.p.ux.snapshot().needs_attention)
        edit(env, main, "after safe stop")
        renamed(env, main, "after safe stop")
    finally:
        release.set()


def test_stop_during_metadata_save_keeps_rename_and_original_chat_identity(startup_product):
    entered, release = Event(), Event()
    def hook(event):
        if event == "before_rename_commit":
            entered.set()
            assert release.wait(15)
    env = startup_product(hook=hook)
    main = create_main(env)
    listing(env)
    try:
        edit(env, main, "停止しても残るタイトル")
        wait_for(entered.is_set)
        env.window.message_input.setText("synthetic stop while metadata saves")
        env.window.send_current_message()
        def initial_admitted():
            # The core's last physical observation can lag the queue. Observe
            # the existing canonical admission record at this test boundary.
            with env.store._lock:
                return any(attempt.command.conversation_id == main and attempt.state is AttemptState.QUEUED
                           for attempt in env.store._initial_attempts.values())
        # Stop before durable preparation legitimately retains NOT_MATERIALIZED
        # input. This case specifically verifies an already accepted initial
        # write queued behind metadata, which must later become CANCELLED.
        wait_for(initial_admitted)
        wait_for(env.window.chat_panel.stop_button.isEnabled)
        env.window.chat_panel.stop_button.click()
        assert not env.provider.calls
        release.set()
        renamed(env, main, "停止しても残るタイトル")
        wait_for(lambda: not env.p.ux.snapshot().needs_attention)
        assert rows(env)[0][:2] == (main.value, "CANCELLED")
        assert not env.provider.calls
        send(env, "synthetic later message")
        assert env.provider.calls[-1].conversation_id == main
        assert not env.provider.calls[-1].historical_pairs
    finally:
        release.set()
