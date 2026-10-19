"""明示サブ作成の実Qt UI、安全なnavigation、C1B結果回収の回帰。"""

from dataclasses import replace
import sqlite3
from threading import Event

import pytest

from app.models.conversation import ConversationId
from app.services.conversation_store import StoragePhase
from test_persistent_startup import startup_product, create_main, rows, wait_for
from test_conversation_list import listing, choose, send
from test_product_composition import Provider


def create_sub(env, *, via_list=False):
    if via_list:
        listing(env).create_button.click()
    else:
        env.s._sub_action.trigger()
    wait_for(lambda: env.s.sending_ready)
    return env.p.binding.selection.conversation.conversation_id


def test_ui_empty_subs_are_durable_distinct_and_main_is_default(startup_product):
    env = startup_product()
    main = create_main(env)
    activation = env.window.chat_activation
    send(env, "synthetic main history")
    first = create_sub(env, via_list=True)
    assert first != main and env.window.chat_activation is activation
    assert not env.s.conversation_list.isVisible()
    assert not env.window.history_edit.toPlainText()
    assert len(env.provider.calls) == 1 and env.tts.worker_generation == 0
    assert rows(env, "SELECT count(*) FROM conversations") == [(2,)]
    assert rows(env, "SELECT count(*) FROM turns WHERE conversation_id='" + first.value + "'") == [(0,)]
    send(env, "synthetic first sub")
    second = create_sub(env)
    assert second not in (main, first) and not env.window.history_edit.toPlainText()
    assert env.s.settings.main_for(env.store.store_id, "test").conversation_id == main
    env.s.select_character(env.s.profiles["test"])
    wait_for(lambda: env.s.sending_ready)
    assert env.p.binding.selection.conversation.conversation_id == main
    assert "synthetic main history" in env.window.history_edit.toPlainText()
    assert "synthetic first sub" not in env.window.history_edit.toPlainText()
    listing(env)
    choose(env, first)
    wait_for(lambda: env.s.sending_ready)
    send(env, "synthetic continued sub")
    assert [pair.user_text for pair in env.provider.calls[-1].historical_pairs] == ["synthetic first sub"]
    assert env.provider.calls[-1].conversation_id == first
    listing(env)
    choose(env, second)
    wait_for(lambda: env.s.sending_ready)
    assert not env.window.history_edit.toPlainText()
    assert rows(env, "SELECT count(*) FROM conversations") == [(3,)]


def test_first_main_cannot_be_bypassed_by_sub_creation(startup_product):
    env = startup_product()
    env.s.create_sub()
    env.s.select_character(env.s.profiles["test"])
    wait_for(lambda: env.s.page == "create_main")
    env.s.create_sub()
    dialog = listing(env)
    assert not dialog.create_button.isEnabled() and not env.s._sub_action.isEnabled()
    dialog.create_requested.emit(env.s._catalogue)
    assert rows(env, "SELECT count(*) FROM conversations") == [(0,)]
    env.s.create_main()
    wait_for(lambda: env.s.sending_ready)
    assert rows(env, "SELECT count(*) FROM conversations") == [(1,)]


@pytest.mark.parametrize("via_list", [False, True])
def test_unsaved_editor_refuses_creation_without_record_or_queued_intent(startup_product, via_list):
    env = startup_product()
    main = create_main(env)
    dialog = listing(env) if via_list else None
    selection = env.p.binding.selection
    env.window.message_input.setText("synthetic unsent draft")
    revision = env.p.editor.current_revision
    if via_list:
        dialog.create_button.click()
    else:
        env.s._sub_action.trigger()
    assert env.p.binding.selection is selection and env.s.sending_ready
    assert env.p.editor.current_revision == revision
    assert env.window.message_input.text() == "synthetic unsent draft"
    assert env.p.ux.dialog.isVisible()
    assert rows(env, "SELECT count(*) FROM conversations") == [(1,)]
    env.p.ux.continue_button.click()
    env.window.message_input.clear()
    env.s.advance()
    assert env.p.binding.selection.conversation.conversation_id == main
    assert rows(env, "SELECT count(*) FROM conversations") == [(1,)]


@pytest.mark.parametrize("gate", ["provider", "before_initial_commit", "before_terminal_commit"])
def test_chat_save_and_stop_keep_original_target_until_explicit_create(startup_product, gate):
    entered, release = Event(), Event()
    provider = Provider()
    def stream(snapshot, *, on_delta, is_cancelled):
        provider.calls.append(snapshot)
        on_delta("synthetic stale preview")
        if gate == "provider":
            entered.set()
            assert release.wait(15)
        return provider.result
    provider.stream_snapshot_with_metrics = stream
    def hook(event):
        if event == gate:
            entered.set()
            assert release.wait(15)
    env = startup_product(hook=hook, provider=provider)
    main = create_main(env)
    try:
        env.window.message_input.setText("synthetic saved input")
        env.window.send_current_message()
        wait_for(entered.is_set)
        env.s.create_sub()
        assert env.p.binding.selection.conversation.conversation_id == main
        assert rows(env, "SELECT count(*) FROM conversations") == [(1,)]
        assert env.p.ux.dialog.isVisible()
        env.p.ux.continue_button.click()
        if gate == "provider":
            wait_for(env.window.chat_panel.stop_button.isEnabled)
            env.window.chat_panel.stop_button.click()
        release.set()
        wait_for(lambda: not env.p.ux.snapshot().needs_attention)
        assert rows(env)[0][:2] == (main.value, "CANCELLED" if gate == "provider" else "SUCCEEDED")
        assert rows(env, "SELECT count(*) FROM conversations") == [(1,)]
        sub = create_sub(env)
        assert sub != main and "synthetic stale preview" not in env.window.history_edit.toPlainText()
        send(env, "synthetic new conversation")
        assert rows(env)[-1][0] == sub.value
    finally:
        release.set()


@pytest.mark.parametrize("change", ["duplicate", "home", "character", "close", "input"])
def test_pending_create_is_owned_once_and_stale_completion_never_switches(startup_product, change):
    armed, entered, release = Event(), Event(), Event()
    def hook(event):
        if armed.is_set() and event == "before_create_insert":
            entered.set()
            assert release.wait(15)
    env = startup_product(hook=hook)
    main = create_main(env)
    other = replace(env.s.profiles["test"], character_id="other", display_name="Other")
    env.s.profiles["other"] = other
    armed.set()
    try:
        env.s.create_sub()
        wait_for(entered.is_set)
        nav = env.s._navigation
        sub = nav.ref.conversation_id
        assert not env.s.sending_ready and env.p.binding.selection is None
        env.s.create_sub()
        assert len([j for j in env.s._jobs if j.kind == "create"]) == 1
        if change == "home":
            env.s.home()
        elif change == "character":
            env.s.select_character(other)
        elif change == "close":
            env.close.request_close()
            env.s.create_sub()
            assert not env.root.qt_disposed and not env.store.observe().physically_closed
        elif change == "input":
            env.window.message_input.setText("synthetic input during create")
        release.set()
        if change == "close":
            wait_for(lambda: env.root.qt_disposed)
            assert env.s.settled and env.store.observe().physically_closed
        elif change == "home":
            wait_for(lambda: not env.s._jobs)
            assert env.s.page == "home" and env.p.binding.selection is None
        elif change == "character":
            wait_for(lambda: env.s.page == "create_main")
            assert env.s._navigation.profile is other and env.p.binding.selection is None
        elif change == "input":
            wait_for(lambda: not env.s._jobs and env.s._navigation is not nav)
            assert env.window.message_input.text() == "synthetic input during create"
            assert not env.s.sending_ready  # original view must explicitly recover
            env.window.message_input.clear()
        else:
            wait_for(lambda: env.s.sending_ready)
            assert env.p.binding.selection.conversation.conversation_id == sub
        assert rows(env, "SELECT conversation_id, character_id FROM conversations ORDER BY created_at_us") == [
            (main.value, "test"), (sub.value, "test")]
        assert rows(env) == [] and not env.provider.calls
        assert env.s.settings.main_for(env.store.store_id, "test").conversation_id == main
    finally:
        release.set()


@pytest.mark.parametrize("change", ["input", "home", "close"])
def test_cleanup_reentry_before_admission_does_not_create(startup_product, monkeypatch, change):
    env = startup_product()
    main = create_main(env)
    clear = env.window.clear_conversation
    calls = []
    def reenter(*args, **kwargs):
        result = clear(*args, **kwargs)
        if not calls:
            calls.append(True)
            if change == "input":
                env.window.message_input.setText("synthetic cleanup input")
            elif change == "home":
                env.s.home()
            else:
                env.close.request_close()
        return result
    monkeypatch.setattr(env.window, "clear_conversation", reenter)
    env.s.create_sub()
    if change == "close":
        wait_for(lambda: env.root.qt_disposed)
    elif change == "input":
        assert env.window.message_input.text() == "synthetic cleanup input"
        env.window.message_input.clear()
    else:
        assert env.s.page == "home"
    assert rows(env, "SELECT conversation_id FROM conversations") == [(main.value,)]


def test_stale_list_create_token_cannot_create_for_new_character(startup_product):
    env = startup_product()
    main = create_main(env)
    listing(env)
    old = env.s._catalogue
    other = replace(env.s.profiles["test"], character_id="other", display_name="Other")
    env.s.profiles["other"] = other
    env.s.select_character(other)
    wait_for(lambda: env.s.page == "create_main")
    env.s.create_main()
    wait_for(lambda: env.s.sending_ready)
    other_main = env.p.binding.selection.conversation.conversation_id
    env.s.conversation_list.create_requested.emit(old)
    assert rows(env, "SELECT count(*) FROM conversations") == [(2,)]
    sub = create_sub(env, via_list=True)
    assert env.p.binding.selection.conversation.character_id == "other"
    assert rows(env, "SELECT character_id FROM conversations WHERE conversation_id='" + sub.value + "'") == [("other",)]
    env.s.select_character(env.s.profiles["test"])
    wait_for(lambda: env.s.sending_ready)
    assert env.p.binding.selection.conversation.conversation_id == main
    dialog = listing(env)
    assert dialog.rows.topLevelItemCount() == 1
    assert env.s.settings.main_for(env.store.store_id, "other").conversation_id == other_main


def test_create_return_loss_collects_once_and_opens_exact_sub(startup_product, monkeypatch):
    env = startup_product()
    main = create_main(env)
    create = env.store.create_conversation
    calls = []
    def lost(command):
        calls.append(command)
        create(command)
        raise RuntimeError("synthetic accepted create return loss")
    monkeypatch.setattr(env.store, "create_conversation", lost)
    sub = create_sub(env)
    assert len(calls) == 1 and calls[0].conversation_id == sub and sub != main
    assert rows(env, "SELECT count(*) FROM conversations") == [(2,)]


@pytest.mark.parametrize("field", ["actual_store_id", "owner_session_id", "attempt_id", "character_id", "conversation_id"])
def test_create_receipt_mismatch_never_selects_or_sends(startup_product, monkeypatch, field):
    env = startup_product()
    main = create_main(env)
    complete = env.s._complete
    def corrupt(job, result):
        if job.kind == "create":
            result = replace(result, **{field: ConversationId("f" * 32) if field == "conversation_id" else "f" * 32})
        return complete(job, result)
    monkeypatch.setattr(env.s, "_complete", corrupt)
    env.s.create_sub()
    target = env.s._navigation.ref
    wait_for(lambda: env.s.page == "error" and not env.s._jobs)
    assert env.s._navigation.ref == target and not env.s.sending_ready
    assert env.p.binding.selection is None and not env.provider.calls
    assert env.s.settings.main_for(env.store.store_id, "test").conversation_id == main
    assert rows(env, "SELECT count(*) FROM conversations") == [(2,)]
    listing(env)
    choose(env, target.conversation_id)
    wait_for(lambda: env.s.sending_ready)


@pytest.mark.parametrize("boundary", ["metadata", "history", "render", "remember"])
def test_create_is_not_ready_until_existing_view_pipeline_confirms(startup_product, monkeypatch, boundary):
    from concurrent.futures import Future
    armed, entered, release = Event(), Event(), Event()
    def hook(event):
        target = "before_conversation_read" if boundary == "metadata" else "before_product_read"
        if boundary in ("metadata", "history") and armed.is_set() and event == target:
            entered.set()
            assert release.wait(15)
    env = startup_product(hook=hook)
    main = create_main(env)
    pending = Future()
    calls = []
    if boundary == "render":
        original = env.window.chat_panel.apply_saved_history
        monkeypatch.setattr(env.window.chat_panel, "apply_saved_history", lambda *args: False)
    elif boundary == "remember":
        original = env.s.settings_worker.submit
        def hold(kind, *args):
            if kind == "remember":
                calls.append((kind, *args))
                return pending
            return original(kind, *args)
        monkeypatch.setattr(env.s.settings_worker, "submit", hold)
    armed.set()
    try:
        env.s.create_sub()
        sub = env.s._navigation.ref.conversation_id
        if boundary in ("metadata", "history"):
            wait_for(entered.is_set)
            assert not env.s.sending_ready
            release.set()
        elif boundary == "render":
            wait_for(lambda: env.s._navigation.stage == "rendering")
            assert not env.s.sending_ready
            monkeypatch.setattr(env.window.chat_panel, "apply_saved_history", original)
        else:
            wait_for(lambda: bool(calls))
            assert not env.s.sending_ready
            monkeypatch.setattr(env.s.settings_worker, "submit", original)
            pending.set_result(original(*calls[0]).result(5))
        wait_for(lambda: env.s.sending_ready)
        assert env.p.binding.selection.conversation.conversation_id == sub and sub != main
        assert not env.provider.calls
    finally:
        release.set()


def test_proven_noncommit_retains_id_without_automatic_create_or_fallback(startup_product):
    armed = Event()
    def hook(event):
        if armed.is_set() and event == "before_create_insert":
            raise RuntimeError("synthetic proven noncommit")
    env = startup_product(hook=hook)
    main = create_main(env)
    armed.set()
    env.s.create_sub()
    target = env.s._navigation.ref
    wait_for(lambda: env.s.page == "error" and not env.s._jobs)
    env.s.create_sub()
    env.s.retry()  # read-only reopen of the same failed ID
    wait_for(lambda: env.s.page == "error" and not env.s._jobs)
    assert env.s._navigation.ref == target and not env.s.sending_ready
    assert rows(env, "SELECT conversation_id FROM conversations") == [(main.value,)]
    assert env.s.settings.main_for(env.store.store_id, "test").conversation_id == main
    listing(env)
    choose(env, main)
    wait_for(lambda: env.s.sending_ready)


def test_committed_sub_with_render_failure_can_be_selected_from_list(startup_product, monkeypatch):
    env = startup_product()
    main = create_main(env)
    render = env.window.chat_panel.apply_saved_history
    def fail(*args):
        raise RuntimeError("synthetic render failure")
    monkeypatch.setattr(env.window.chat_panel, "apply_saved_history", fail)
    env.s.create_sub()
    sub = env.s._navigation.ref.conversation_id
    wait_for(lambda: env.s.page == "error" and not env.s._jobs)
    assert not env.s.sending_ready and not env.provider.calls
    assert rows(env, "SELECT count(*) FROM conversations") == [(2,)]
    monkeypatch.setattr(env.window.chat_panel, "apply_saved_history", render)
    listing(env)
    choose(env, sub)
    wait_for(lambda: env.s.sending_ready)
    assert env.p.binding.selection.conversation.conversation_id == sub
    assert env.s.settings.main_for(env.store.store_id, "test").conversation_id == main


def test_unknown_create_never_retries_or_changes_main_and_restart_lists_durable_sub(startup_product, monkeypatch):
    from app.services import conversation_store as storage
    real_connect = sqlite3.connect
    armed, commits = [], []
    class FaultConnection(sqlite3.Connection):
        def commit(self):
            if armed and not commits:
                commits.append(True)
                super().commit()
                raise sqlite3.OperationalError("synthetic commit acknowledgement loss")
            return super().commit()
    monkeypatch.setattr(storage.sqlite3, "connect", lambda *args, **kwargs:
        real_connect(*args, factory=FaultConnection, **kwargs))
    env = startup_product()
    main = create_main(env)
    armed.append(True)
    env.s.create_sub()
    sub = env.s._navigation.ref.conversation_id
    wait_for(lambda: env.s.page == "error" and not env.s._jobs)
    assert env.store.phase is StoragePhase.FAILED and not env.s.sending_ready
    env.s.create_sub()
    assert commits == [True] and not env.provider.calls
    env.close.request_close()
    wait_for(lambda: env.root.qt_disposed)
    resumed = startup_product(directory=env.directory)
    resumed.s.select_character(resumed.s.profiles["test"])
    wait_for(lambda: resumed.s.sending_ready)
    assert resumed.p.binding.selection.conversation.conversation_id == main
    listing(resumed)
    choose(resumed, sub)
    wait_for(lambda: resumed.s.sending_ready)
    assert resumed.p.binding.selection.conversation.conversation_id == sub
    assert rows(resumed, "SELECT count(*) FROM conversations") == [(2,)] and commits == [True]
