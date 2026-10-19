"""Astra P2×3。結果取得/ack、受付前UI例外、旧画面への失敗通知の回帰。"""

from dataclasses import replace
from threading import Event

import pytest

from app.models.conversation_create import AttemptDurability
from app.services.user_settings import ConversationRef
from test_persistent_startup import startup_product, create_main, rows, wait_for
from test_conversation_list import listing, add, SUB
from test_conversation_rename import edit, renamed, collect_and_ack


@pytest.mark.parametrize("boundary", ["collect", "before_ack", "after_ack"])
def test_lost_result_return_retains_exact_owner_and_applies_once(startup_product, monkeypatch, boundary):
    env = startup_product()
    main = create_main(env)
    listing(env)
    collect, ack, complete = env.store.collect_rename, env.store.acknowledge_rename, env.s._complete_rename
    lost, applied, submissions = [], [], []
    submit = env.store.submit_rename

    def track_submit(submission):
        submissions.append(submission)
        return submit(submission)

    def lose_collect(submission, owner):
        result = collect(submission, owner)
        if boundary == "collect" and not lost:
            lost.append(result)
            assert not submission.acknowledged
            assert collect(submission, owner) is result
            with pytest.raises(RuntimeError):
                collect(submission, object())
            with pytest.raises(RuntimeError):
                collect(replace(submission), owner)
            raise RuntimeError("synthetic post-collect return loss")
        return result

    def lose_ack(submission, owner, result):
        if boundary == "before_ack" and not lost:
            lost.append(result)
            raise RuntimeError("synthetic pre-ack loss")
        ack(submission, owner, result)
        if boundary == "after_ack" and not lost:
            lost.append(result)
            raise RuntimeError("synthetic post-ack return loss")

    def track_apply(job, result):
        applied.append(result)
        complete(job, result)

    monkeypatch.setattr(env.store, "submit_rename", track_submit)
    monkeypatch.setattr(env.store, "collect_rename", lose_collect)
    monkeypatch.setattr(env.store, "acknowledge_rename", lose_ack)
    monkeypatch.setattr(env.s, "_complete_rename", track_apply)
    edit(env, main, "durable handoff")
    renamed(env, main, "durable handoff")
    assert len(submissions) == len(lost) == len(applied) == 1
    assert applied[0] is lost[0] is submissions[0].result
    assert submissions[0].acknowledged
    assert rows(env, "SELECT title_revision FROM conversations") == [(2,)]
    for _ in range(5):
        env.s.advance()
    assert len(applied) == 1 and env.store.observe().pending_handoffs == 0
    env.close.request_close()
    wait_for(lambda: env.root.qt_disposed)
    assert env.s.settled and env.store.observe().physically_closed


def test_ack_requires_exact_retained_publication(startup_product):
    env = startup_product()
    main = create_main(env)
    sub = env.store.prepare_rename("test", main, "exact result", env.s, expected_title_revision=1)
    env.store.submit_rename(sub)
    wait_for(sub.returned.is_set)
    result = env.store.collect_rename(sub, env.s)
    assert env.store.collect_rename(sub, env.s) is result and not sub.acknowledged
    for owner, value in ((object(), result), (env.s, replace(result))):
        with pytest.raises(RuntimeError):
            env.store.acknowledge_rename(sub, owner, value)
    assert not sub.acknowledged and env.store.observe().pending_handoffs > 0
    env.store.acknowledge_rename(sub, env.s, result)
    generation = env.store.observe().generation
    with pytest.raises(RuntimeError):
        env.store.acknowledge_rename(sub, env.s, result)
    assert env.store.observe().generation == generation


@pytest.mark.parametrize("admitted", [False, True])
def test_ui_exception_releases_only_proven_unaccepted_job(startup_product, monkeypatch, admitted):
    env = startup_product()
    main = create_main(env)
    listing(env)
    original = env.s.conversation_list.message
    jobs, submissions = [], []
    submit = env.store.submit_rename

    def track_submit(sub):
        submissions.append(sub)
        return submit(sub)

    def lose_ui(text, **kw):
        original(text, **kw)
        if "保存しています" in text:
            job = next(j for j in env.s._jobs if j.kind == "rename")
            jobs.append(job)
            if admitted:
                # Callback-capable UI cannot authorize forgetting an accepted
                # exact submission, even if control never reaches outer submit.
                env.store.submit_rename(job.submission)
            raise RuntimeError("synthetic UI failure before outer submit")

    monkeypatch.setattr(env.store, "submit_rename", track_submit)
    monkeypatch.setattr(env.s.conversation_list, "message", lose_ui)
    env.s.rename_listed_conversation(env.s._catalogue, main, "UI return loss")
    sub = jobs[0].submission
    if admitted:
        assert sub.accepted and jobs[0] in env.s._jobs
        wait_for(lambda: sub.acknowledged and jobs[0] not in env.s._jobs)
        assert rows(env, "SELECT title_revision FROM conversations") == [(2,)]
    else:
        assert not submissions and not sub.accepted and not sub.returned.is_set() and sub.result is None
        assert jobs[0] not in env.s._jobs
        assert rows(env, "SELECT title_revision FROM conversations") == [(1,)]
    env.close.request_close()
    wait_for(lambda: env.root.qt_disposed)
    assert env.s.settled and env.store.observe().physically_closed


@pytest.mark.parametrize("outcome", ["CONFLICT", "FAILED", "UNKNOWN", "display_failure", "CONFIRMED"])
@pytest.mark.parametrize("change", ["home", "conversation", "character", "hidden", "revision", "current"])
def test_failure_projection_requires_exact_current_view(startup_product, monkeypatch, outcome, change):
    entered, release, armed = Event(), Event(), Event()
    def hook(event):
        if armed.is_set() and event == "before_rename_transaction":
            entered.set()
            assert release.wait(15)
        if armed.is_set() and event == {"FAILED": "before_rename_update", "UNKNOWN": "rename_commit_attempted"}.get(outcome):
            raise RuntimeError("synthetic metadata failure")

    env = startup_product(hook=hook)
    main = create_main(env)
    add(env)
    listing(env)
    if outcome == "CONFLICT":
        prior = env.store.prepare_rename("test", main, "intervening", env.s, expected_title_revision=1)
        env.store.submit_rename(prior)
        wait_for(prior.returned.is_set)
        collect_and_ack(env, prior)
    if outcome == "display_failure":
        def fail_display(job, result):
            raise RuntimeError("synthetic result validation/display failure")
        monkeypatch.setattr(env.s, "_complete_rename", fail_display)
    messages = []
    show = env.window.statusBar().showMessage
    def track(text, *args):
        messages.append(text)
        return show(text, *args)
    monkeypatch.setattr(env.window.statusBar(), "showMessage", track)
    armed.set()
    try:
        edit(env, main, "stale title")
        wait_for(entered.is_set)
        job = next(j for j in env.s._jobs if j.kind == "rename")
        if change == "home":
            env.s.home()
        elif change == "conversation":
            env.s.open_saved(ConversationRef(env.store.store_id, "test", SUB))
        elif change == "character":
            other = replace(env.s.profiles["test"], character_id="other", display_name="Other")
            env.s.profiles["other"] = other
            env.s.select_character(other)
        elif change == "hidden":
            env.s.conversation_list.close()
        elif change == "revision":
            env.s.stack.setCurrentWidget(env.s.panel)
            env.s.stack.setCurrentWidget(env.s.chat_page)
        show("new view status")
        messages.clear()
        release.set()
        wait_for(lambda: job not in env.s._jobs)
        assert job.submission.acknowledged and job.rename_result is job.submission.result
        assert job.rename_result.code == ("CONFIRMED" if outcome == "display_failure" else outcome)
        assert job.rename_result.durability is (AttemptDurability.UNKNOWN if outcome == "UNKNOWN" else
            AttemptDurability.COMMITTED if outcome in ("display_failure", "CONFIRMED") else AttemptDurability.NOT_COMMITTED)
        failures = [text for text in messages if "タイトル" in text]
        assert bool(failures) == (change == "current"), messages
        if change in ("home", "hidden"):
            assert env.window.statusBar().currentMessage() == "new view status"
        if outcome == "CONFIRMED" and change == "revision":
            assert env.window.chat_panel.conversation_title.text() == "新しい会話"
    finally:
        release.set()


def test_title_projection_rechecks_view_revision_after_synchronous_refresh(startup_product, monkeypatch):
    env = startup_product()
    main = create_main(env)
    listing(env)
    complete, refresh = env.s._complete_rename, env.window._refresh_chat_panel_state
    completing, changed = [], []
    def during_complete(job, result):
        completing.append(True)
        try:
            complete(job, result)
        finally:
            completing.pop()
    def reenter_refresh():
        if completing and not changed:
            changed.append(True)
            env.s.stack.setCurrentWidget(env.s.panel)
            env.s.stack.setCurrentWidget(env.s.chat_page)
        refresh()
    monkeypatch.setattr(env.s, "_complete_rename", during_complete)
    monkeypatch.setattr(env.window, "_refresh_chat_panel_state", reenter_refresh)
    edit(env, main, "durable but old view")
    wait_for(lambda: changed and not any(j.kind == "rename" for j in env.s._jobs))
    assert rows(env, "SELECT title FROM conversations") == [("durable but old view",)]
    assert env.window.chat_panel.conversation_title.text() == "新しい会話"
    assert "保存しました" not in env.window.statusBar().currentMessage()


@pytest.mark.parametrize("validation_failure", [False, True])
def test_failure_status_reentry_cannot_touch_new_catalogue(startup_product, monkeypatch, validation_failure):
    env = startup_product()
    main = create_main(env)
    listing(env)
    prior = env.store.prepare_rename("test", main, "intervening", env.s, expected_title_revision=1)
    env.store.submit_rename(prior)
    wait_for(prior.returned.is_set)
    collect_and_ack(env, prior)
    if validation_failure:
        def fail(job, result):
            raise RuntimeError("synthetic display failure")
        monkeypatch.setattr(env.s, "_complete_rename", fail)
    show = env.window.statusBar().showMessage
    reentered = []
    def reenter(text, *args):
        show(text, *args)
        if "タイトル" in text and not reentered:
            env.s.show_conversations()
            reentered.append(env.s._catalogue)
            show("new catalogue status")
    monkeypatch.setattr(env.window.statusBar(), "showMessage", reenter)
    edit(env, main, "conflicting title")
    wait_for(lambda: bool(reentered) and reentered[0].result is not None)
    assert env.s._catalogue is reentered[0]
    assert env.window.statusBar().currentMessage() == "new catalogue status"
