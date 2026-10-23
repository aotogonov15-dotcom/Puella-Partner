"""通常QtタイトルのProvider識別。隔離Storeと固定Fake/Mockのみ。"""

from dataclasses import replace
from threading import Event

import pytest
from PySide6.QtCore import QTimer
from shiboken6 import isValid

from app.services.offline_responses import FakeStream
from app.services.openai_chat_service import OpenAIChatService
from app.services.user_settings import ConversationRef, StartupDestination
from test_main import make_profile
from test_persistent_startup import (startup_product, close_startup_product, rows, wait_for)
from test_product_composition import Provider, send


def assert_title(env, character=None, role=None, *, fake=True):
    title = "Puella Partner"
    if character is not None:
        title += f" — {env.s.profiles[character].display_name} — {role}"
    if fake:
        title += " [Fake / Offline]"
    assert env.window.windowTitle() == title
    assert env.window.windowHandle().title() == title
    assert title.count("[Fake / Offline]") == int(fake)
    return title


def select_main(env, character):
    env.s.select_character(env.s.profiles[character])
    wait_for(lambda: env.s.sending_ready or env.s.page == "create_main")
    if env.s.page == "create_main":
        env.s.panel.buttons[0].click()
    wait_for(lambda: env.s.sending_ready)
    return env.p.binding.selection.conversation.conversation_id


@pytest.mark.parametrize("fake", [True, False])
def test_provider_title_survives_ready_switch_stale_callback_and_saved_sub_resume(startup_product, fake):
    profile = make_profile(voice_enabled=False)
    catalogue = ((profile, replace(profile, character_id="second", display_name="Synthetic B")), ())
    provider = OpenAIChatService.offline_fake if fake else Provider
    env = startup_product(provider=provider(), catalogue=catalogue, dismiss_title=False)
    assert env.window.isVisible() and env.s.page == "title"
    assert_title(env, fake=fake)
    titles, remember = [], []
    env.window.windowTitleChanged.connect(titles.append)
    complete = env.s._complete

    def capture(job, result):
        if job.kind == "remember":
            remember.append(job)
        return complete(job, result)

    env.s._complete = capture
    env.s.title_screen.enter.click()
    main = select_main(env, "test")
    assert_title(env, "test", "メインチャット", fake=fake)
    env.s._sub_action.trigger()
    wait_for(lambda: env.s.sending_ready)
    sub = env.p.binding.selection.conversation.conversation_id
    assert sub != main
    assert_title(env, "test", "サブConversation", fake=fake)
    old_sub_job = remember[-1]
    env.window.grab().save(str(env.directory / "sub-ready.png"))

    for target, role in ((main, "メインチャット"), (sub, "サブConversation")):
        env.s.open_saved(ConversationRef(env.store.store_id, "test", target))
        wait_for(lambda: env.s.sending_ready)
        assert_title(env, "test", role, fake=fake)
    other = select_main(env, "second")
    assert other not in (main, sub)
    assert_title(env, "second", "メインチャット", fake=fake)
    assert select_main(env, "test") == main
    current = assert_title(env, "test", "メインチャット", fake=fake)
    # A delayed completion from the old sub may collect settings, but cannot
    # repaint its title after the new Character/main navigation has won.
    delivered = []
    def delayed():
        complete(old_sub_job, env.s.settings)
        delivered.append(True)
    QTimer.singleShot(0, env.s, delayed)
    wait_for(lambda: bool(delivered))
    assert env.window.windowTitle() == current
    assert env.p.binding.selection.conversation.conversation_id == main

    metadata_query = "SELECT conversation_id, character_id, title, title_revision FROM conversations ORDER BY conversation_id"
    metadata = rows(env, metadata_query)
    assert all("Fake / Offline" not in row[2] for row in metadata)
    env.s.open_saved(ConversationRef(env.store.store_id, "test", sub))
    wait_for(lambda: env.s.sending_ready)
    last_title = assert_title(env, "test", "サブConversation", fake=fake)
    env.s.set_destination(StartupDestination.LAST_CONVERSATION)
    wait_for(lambda: not env.s._jobs)
    assert rows(env, metadata_query) == metadata
    assert all(title.count("[Fake / Offline]") == int(fake) for title in titles)
    close_startup_product(env)
    assert titles[-1] == last_title

    resumed = startup_product(directory=env.directory, provider=provider(), catalogue=catalogue)
    wait_for(lambda: resumed.s.sending_ready)
    assert resumed.p.binding.selection.conversation.conversation_id == sub
    assert_title(resumed, "test", "サブConversation", fake=fake)
    assert rows(resumed, metadata_query) == metadata
    assert not rows(resumed)  # History projection/title updates never send.
    resumed.window.grab().save(str(resumed.directory / "sub-resumed.png"))
    close_startup_product(resumed)
    if fake:
        # Provider identity comes from this composition, never the saved DB/INI.
        rejected = startup_product(directory=env.directory, provider=OpenAIChatService(), catalogue=catalogue)
        wait_for(lambda: rejected.s.sending_ready)
        assert_title(rejected, "test", "サブConversation", fake=False)
        try:
            intent = send(rejected, "synthetic unauthorized draft")
            assert intent.receipt.disposition.value == "rejected"
            assert intent.receipt.reason.value == "not_ready" and intent.receipt.accepted is None
            assert rejected.window.message_input.text() == "synthetic unauthorized draft"
            assert_title(rejected, "test", "サブConversation", fake=False)
            assert not rows(rejected) and rows(rejected, metadata_query) == metadata
        finally:
            rejected.window.message_input.clear()


def test_reentrant_title_notification_keeps_the_newer_navigation(startup_product):
    profile = make_profile(voice_enabled=False)
    catalogue = ((profile, replace(profile, character_id="second", display_name="Synthetic B")), ())
    env = startup_product(provider=OpenAIChatService.offline_fake(), catalogue=catalogue)
    first = select_main(env, "test")
    second = select_main(env, "second")
    reentered = []

    def switch(title):
        if not reentered and title == f"Puella Partner — {profile.display_name} — メインチャット [Fake / Offline]":
            reentered.append(True)
            env.s.open_saved(ConversationRef(env.store.store_id, "second", second))

    env.window.windowTitleChanged.connect(switch)
    env.s.open_saved(ConversationRef(env.store.store_id, "test", first))
    wait_for(lambda: bool(reentered) and env.s.sending_ready)
    assert env.p.binding.selection.conversation.conversation_id == second
    assert_title(env, "second", "メインチャット")
    assert second.value in env.window.statusBar().currentMessage()


@pytest.mark.parametrize("outcome", ["stop", "failure"])
def test_fake_title_survives_stop_failure_and_normal_app_close(startup_product, outcome):
    entered, release = Event(), Event()
    service = OpenAIChatService.offline_fake()

    class HeldStream(FakeStream):
        def __iter__(self):
            yield from super().__iter__()
            entered.set()
            assert release.wait(6), "synthetic response gate not released"
            if outcome == "failure":
                raise RuntimeError("synthetic provider failure")

    service._client.stream = lambda **_kwargs: HeldStream()
    env = startup_product(provider=service)
    select_main(env, "test")
    title = assert_title(env, "test", "メインチャット")
    closing_titles = []
    try:
        env.window.message_input.setText("synthetic terminal probe")
        env.window.send_button.click()
        wait_for(entered.is_set)
        assert_title(env, "test", "メインチャット")
        if outcome == "stop":
            wait_for(env.window.chat_panel.stop_button.isEnabled)
            env.window.chat_panel.stop_button.click()
            assert_title(env, "test", "メインチャット")
    finally:
        release.set()
    expected = "CANCELLED" if outcome == "stop" else "FAILED"
    wait_for(lambda: rows(env) and rows(env)[0][1] == expected)
    wait_for(lambda: not env.p.adapter.observe_shutdown().progress_pending
        and not env.p.core.observe().unresolved_logical_tickets)
    assert_title(env, "test", "メインチャット")
    env.close.state_changed.connect(lambda _state: closing_titles.append(env.window.windowTitle())
        if isValid(env.window) else None)
    close_startup_product(env)
    assert closing_titles and all(value == title for value in closing_titles)
