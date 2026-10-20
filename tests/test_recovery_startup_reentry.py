"""Recovery→Startup handoff: real isolated SQLite/Qt owners, Fake provider only."""
from dataclasses import replace
from pathlib import Path
import sqlite3
from threading import Event
from uuid import uuid4

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from app.services.conversation_store import StoragePhase
from app.services.emergency_backup import command_value
from app.services.emergency_files import EmergencyFiles
from app.services.user_settings import ConversationRef, StartupDestination
from test_persistent_startup import startup_product, wait_for
from test_recovery_completion import backend, publish, CID


def held_reentry(env, startup_product, monkeypatch):
    env.initial_write()
    publish(env)
    env.store.close()
    ui = startup_product(directory=env.root.parent, dismiss_title=False)
    emergency, startup = ui.p.emergency, ui.s
    wait_for(lambda: emergency.settled)
    resume = startup.reenter_after_recovery
    monkeypatch.setattr(startup, "reenter_after_recovery", lambda entry: False)
    assert emergency.restore_recovery()
    wait_for(lambda: emergency.recovery_ready and emergency.settled
             and emergency._startup_reentry is not None and emergency._startup_reentry.verified)
    entry = emergency._startup_reentry
    assert entry.record["done"] and entry.result.code == "READY"
    assert startup._entry_pending and startup._navigation is None
    return ui, entry, resume


@pytest.mark.parametrize("boundary", ["before", "after", "close", "reentrant"])
def test_native_title_transition_acknowledges_only_confirmed_view(
        backend, startup_product, monkeypatch, boundary):
    ui, entry, resume = held_reentry(backend, startup_product, monkeypatch)
    emergency, startup = ui.p.emergency, ui.s
    record, submission = entry.record, entry.record["submission"]
    finish = ui.p.core.finish_recovery
    sql_replays, views, deliveries, inflight, early = [], [], [], [], []
    submit = ui.store.submit_recovery
    def submit_again(token):
        sql_replays.append(token)
        return submit(token)
    monkeypatch.setattr(ui.store, "submit_recovery", submit_again)
    def finish_again(*args, **kwargs):
        sql_replays.append(True)
        return finish(*args, **kwargs)
    monkeypatch.setattr(ui.p.core, "finish_recovery", finish_again)
    set_widget = startup.stack.setCurrentWidget
    def set_current(widget):
        if widget is not startup.title_screen:
            return set_widget(widget)
        views.append(widget)  # actual product QStackedWidget call boundary
        if len(views) == 1:
            inflight.append(resume(entry))
            startup.continue_title()
            startup.title_screen.proceed()
            early.append((startup._entry_pending, startup._navigation is None, not startup.title_screen._used))
            if boundary == "before":
                raise RuntimeError("synthetic native view failure before effect")
            if boundary == "close":
                set_widget(widget)  # synchronous native currentChanged closes the app
                inflight.append(resume(entry))
                return
            set_widget(widget)
            startup.continue_title()  # currentWidget alone is not confirmation
            startup.title_screen.proceed()
            early.append((startup._entry_pending, startup._navigation is None, not startup.title_screen._used))
            if boundary == "after":
                raise RuntimeError("synthetic native view return loss")
            return
        return set_widget(widget)
    monkeypatch.setattr(startup.stack, "setCurrentWidget", set_current)
    if boundary == "close":
        startup.stack.currentChanged.connect(lambda _index:
            ui.close.request_close() if startup.stack.currentWidget() is startup.title_screen else None)
    def deliver(token):
        result = resume(token)
        deliveries.append(result)
        return result
    monkeypatch.setattr(startup, "reenter_after_recovery", deliver)
    emergency._resume_startup()
    assert entry.accepted and len(views) == 1
    # Assertions stay outside the fault callback: product exception recovery
    # must never swallow an assertion and accidentally make this test pass.
    assert inflight == ([False, False] if boundary == "close" else [False])
    assert early == [(True, True, True)] * (1 if boundary in ("before", "close") else 2)
    if boundary == "close":
        assert deliveries == [False] and not entry.completed
        wait_for(lambda: ui.root.qt_disposed)
        assert not resume(entry) and len(views) == 1
        assert ui.store.observe().physically_closed and ui.p.settings_physically_closed
        assert emergency.settled and ui.p.shutdown.observe().settled
        assert startup._navigation is None and not ui.provider.calls
        return
    if boundary == "before":
        assert deliveries == [False] and not entry.completed
        assert emergency._startup_reentry is entry and startup._entry_pending
        startup.continue_title()
        ref = ConversationRef(ui.store.store_id, "test", CID)
        assert not startup.open_recovered(ref) and startup._navigation is None
    wait_for(lambda: emergency._startup_reentry is None)
    assert entry.completed and startup.stack.currentWidget() is startup.title_screen
    assert len(views) == (2 if boundary == "before" else 1)
    assert not startup.sending_ready and not ui.window.menuBar().isEnabled()
    if boundary == "reentrant":
        startup.title_screen.enter.click()
        assert not startup._entry_pending and startup.page == "home"
    assert emergency.open_original()
    wait_for(lambda: startup.sending_ready)
    nav, selection, activation = startup._navigation, ui.p.binding.selection, ui.window.chat_activation
    assert selection.conversation.conversation_id == CID
    assert selection.conversation.character_id == "test"
    assert resume(entry) and startup._navigation is nav and ui.p.binding.selection is selection
    assert ui.window.chat_activation is activation
    assert entry.record is record and record["submission"] is submission and not sql_replays
    assert not ui.provider.calls
    with sqlite3.connect(ui.store.storage_location) as db:
        assert db.execute("SELECT COUNT(*), MAX(turn_seq) FROM turns").fetchone() == (1, 1)


def test_reentry_uses_title_then_exact_original_once_and_keeps_start_failure(backend, startup_product, monkeypatch):
    ui, entry, resume = held_reentry(backend, startup_product, monkeypatch)
    failed_start = ui.s._start_result
    assert not failed_start.ready
    assert resume(entry)
    assert ui.s._start_result is failed_start  # OPEN_NORMAL is separate evidence
    assert ui.s.page == "title" and ui.s._entry_pending and not ui.s.sending_ready
    generation = ui.s._generation
    assert resume(entry) and ui.s._generation == generation
    assert ui.p.emergency.open_original()
    wait_for(lambda: ui.s.sending_ready)
    nav, selection = ui.s._navigation, ui.p.binding.selection
    assert selection.conversation.conversation_id == CID
    assert selection.conversation.character_id == "test"
    assert backend.initial.user_text in ui.window.history_edit.toPlainText()
    assert not ui.provider.calls
    assert resume(entry) and ui.s._navigation is nav and ui.p.binding.selection is selection


@pytest.mark.parametrize("recovered", [False, True])
def test_confirmed_title_focus_allows_keyboard_continuation(
        backend, startup_product, monkeypatch, recovered):
    if recovered:
        ui, entry, resume = held_reentry(backend, startup_product, monkeypatch)
        assert resume(entry)
    else:
        ui = startup_product(dismiss_title=False)
    ui.window.activateWindow()
    wait_for(ui.window.isActiveWindow)
    assert ui.s._title_current() and ui.s.title_screen.enter.isEnabled()
    assert ui.app.focusWidget() is ui.s.title_screen.enter
    QTest.keyClick(ui.s.title_screen.enter, Qt.Key.Key_Return)
    assert ui.s.page == "home" and not ui.s._entry_pending and not ui.provider.calls


@pytest.mark.parametrize("fence", ["generation", "view_roundtrip", "rescan", "settings", "close", "core_close"])
def test_incomplete_accepted_title_cannot_reuse_expired_evidence(
        backend, startup_product, monkeypatch, fence):
    ui, entry, resume = held_reentry(backend, startup_product, monkeypatch)
    set_widget = ui.s.stack.setCurrentWidget
    views = []
    def before(widget):
        if widget is ui.s.title_screen:
            views.append(True)
            raise RuntimeError("synthetic native failure before title")
        return set_widget(widget)
    monkeypatch.setattr(ui.s.stack, "setCurrentWidget", before)
    assert not resume(entry) and entry.accepted and not entry.completed
    if fence == "generation": ui.s._navigation = None
    elif fence == "view_roundtrip":
        set_widget(ui.s.title_screen)
        set_widget(ui.s.panel)
        set_widget(ui.s.title_screen)  # a matching widget is insufficient evidence
    elif fence == "rescan": assert ui.p.emergency.rescan()
    elif fence == "settings": monkeypatch.setattr(ui.s, "settings_worker", object())
    elif fence == "core_close": ui.p.core.latch_shutdown()
    else: ui.close.request_close()
    try:
        assert not resume(entry) and not entry.completed and len(views) == 1
        ui.s.continue_title()
        assert ui.s._entry_pending and ui.s._navigation is None and not ui.provider.calls
    finally:
        if fence == "settings": monkeypatch.setattr(ui.s, "settings_worker", entry.settings_worker)


@pytest.mark.parametrize("title", [False, True])
@pytest.mark.parametrize("destination", list(StartupDestination))
def test_recovery_title_and_all_destinations_keep_one_completed_navigation(
        backend, startup_product, monkeypatch, title, destination):
    ui, entry, resume = held_reentry(backend, startup_product, monkeypatch)
    ref = ConversationRef(ui.store.store_id, "test", CID)
    ui.s.settings = replace(ui.s.settings, show_title=title, destination=destination,
        last_character_id="test", last_conversation=ref, mains=(ref,))
    enter = ui.s._enter_startup
    calls = []
    def return_loss(token=None):
        calls.append(token)
        enter(token)
        raise RuntimeError("synthetic return loss after Startup dispatch")
    monkeypatch.setattr(ui.s, "_enter_startup", return_loss)
    with pytest.raises(RuntimeError): resume(entry)
    assert entry.completed and resume(entry) and calls == [entry]
    if title:
        assert ui.s._title_current() and ui.s._entry_pending
        ui.s.continue_title()
    if destination in (StartupDestination.LAST_CHARACTER_MAIN, StartupDestination.LAST_CONVERSATION):
        wait_for(lambda: ui.s.sending_ready)
        assert ui.p.binding.selection.conversation.conversation_id == CID
    else:
        assert ui.s.page == ("home" if destination is StartupDestination.HOME else "characters")
        assert ui.s._navigation is None and not ui.s.sending_ready
    nav, selection = ui.s._navigation, ui.p.binding.selection
    assert resume(entry) and ui.s._navigation is nav and ui.p.binding.selection is selection
    assert not ui.s._entry_pending and not ui.provider.calls


@pytest.mark.parametrize("gate", ["unfinished", "unknown", "evidence_mismatch", "foreign_result",
    "operation", "digest", "owner", "unacknowledged", "inventory", "incomplete", "settings",
    "physical", "handoff"])
def test_store_ready_does_not_replace_exact_recovery_evidence(backend, startup_product, monkeypatch, gate):
    ui, entry, resume = held_reentry(backend, startup_product, monkeypatch)
    emergency, startup = ui.p.emergency, ui.s
    with monkeypatch.context() as patch:
        if gate == "unfinished": patch.setitem(entry.record, "done", False)
        elif gate in ("unknown", "evidence_mismatch", "foreign_result", "operation", "digest", "owner"):
            changes = {"unknown": dict(code="UNKNOWN"), "evidence_mismatch": dict(code="EVIDENCE_MISMATCH"),
                "foreign_result": {}, "operation": dict(operation_id="0"*32),
                "digest": dict(entry_digest="0"*64), "owner": dict(owner_session_id="0"*32)}
            patch.setattr(entry, "result", replace(entry.result, **changes[gate]))
        elif gate == "unacknowledged": patch.setattr(entry.record["submission"], "acknowledged", False)
        elif gate == "inventory": patch.setattr(emergency, "_certificate", "0"*64)
        elif gate == "incomplete": patch.setattr(emergency, "_scan_complete", False)
        elif gate == "settings": patch.setattr(startup, "settings", None)
        elif gate == "physical": patch.setattr(emergency, "_resume_physical_pending", True)
        else:
            duties = ui.p.core.observe()
            patch.setattr(ui.p.core, "observe", lambda: replace(duties, pending_handoffs=1))
        assert ui.store.phase is StoragePhase.READY
        assert not resume(entry) and not entry.accepted
        assert startup._entry_pending and startup._navigation is None
        assert not emergency.open_original() and not ui.provider.calls


@pytest.mark.parametrize("fence", ["generation", "view", "rescan", "close", "core_close", "replacement_entry"])
def test_late_reentry_cannot_override_later_generation_or_close(backend, startup_product, monkeypatch, fence):
    ui, entry, resume = held_reentry(backend, startup_product, monkeypatch)
    if fence == "generation":
        ui.s._navigation = None  # HOME→HOME is also a new generation
    elif fence == "view":
        before = ui.s._view_revision
        widget = ui.s.panel if ui.s.stack.currentWidget() is ui.s.chat_page else ui.s.chat_page
        ui.s.stack.setCurrentWidget(widget)
        assert ui.s._view_revision != before
    elif fence == "rescan":
        assert ui.p.emergency.rescan()
    elif fence == "replacement_entry":
        ui.s.capture_recovery_entry(entry.epoch, entry.certificate)
    elif fence == "core_close":
        ui.p.core.latch_shutdown()
    else:
        ui.close.request_close()
    assert not resume(entry) and not entry.accepted
    assert ui.s._entry_pending and ui.s._navigation is None and not ui.provider.calls


@pytest.mark.parametrize("loss", ["before", "after", "reentrant"])
def test_reentry_notification_retry_never_repeats_routing_or_sql(backend, startup_product, monkeypatch, loss):
    ui, entry, resume = held_reentry(backend, startup_product, monkeypatch)
    routes, calls = [], []
    enter = ui.s._enter_startup
    def routing(entry=None):
        routes.append(True)
        if loss == "reentrant": assert not resume(entry)
        return enter(entry)
    monkeypatch.setattr(ui.s, "_enter_startup", routing)
    def delivery(token):
        calls.append(token)
        if len(calls) == 1 and loss == "before": raise RuntimeError("synthetic notification loss")
        accepted = resume(token)
        if len(calls) == 1 and loss == "after": raise RuntimeError("synthetic return loss")
        return accepted
    monkeypatch.setattr(ui.s, "reenter_after_recovery", delivery)
    wait_for(lambda: ui.p.emergency._startup_reentry is None)
    assert routes == [True] and entry.accepted and ui.s.page == "title"
    assert all(token is entry for token in calls)
    assert len(calls) == (1 if loss == "reentrant" else 2)
    assert ui.p.emergency.open_original()
    wait_for(lambda: ui.s.sending_ready)
    assert not ui.provider.calls
    with sqlite3.connect(ui.store.storage_location) as db:
        assert db.execute("SELECT COUNT(*), MAX(turn_seq) FROM turns").fetchone() == (1, 1)


def test_explicit_open_during_reentry_keeps_unsent_draft(backend, startup_product, monkeypatch):
    ui, entry, resume = held_reentry(backend, startup_product, monkeypatch)
    assert resume(entry)
    monkeypatch.setattr(ui.p.ux, "_show_dialog", lambda *args: None)
    try:
        ui.window.message_input.setText("synthetic unsent draft")
        assert not ui.p.emergency.open_original()
        assert ui.window.message_input.text() == "synthetic unsent draft" and not ui.provider.calls
        assert not ui.s.sending_ready
    finally:
        ui.window.message_input.clear()


@pytest.mark.parametrize("title", [False, True])
def test_recovery_reenters_configured_destination(backend, startup_product, monkeypatch, title):
    ui, entry, resume = held_reentry(backend, startup_product, monkeypatch)
    ui.s.settings = replace(ui.s.settings, show_title=title, destination=StartupDestination.CHARACTER_SELECTION)
    assert resume(entry)
    if title:
        assert ui.s.page == "title" and ui.s._entry_pending
        ui.s.continue_title()
    assert ui.s.page == "characters" and not ui.s._entry_pending
    assert ui.s._navigation is None and not ui.s.sending_ready and not ui.provider.calls


def test_peer_after_open_normal_requires_fresh_inventory_and_new_notification(backend, startup_product, monkeypatch):
    from app.models.recovery import RecoveryAction
    from test_recovery_p1 import publish_peer
    env = backend
    env.initial_write()
    publish(env)
    env.store.close()
    ui = startup_product(directory=env.root.parent)
    emergency = ui.p.emergency
    wait_for(lambda: emergency.settled)
    finish = ui.p.core.finish_recovery
    peers, original_entries = [], []
    def handoff(record, **kwargs):
        result = finish(record, **kwargs)
        if record["submission"].action is RecoveryAction.OPEN_NORMAL and not peers:
            original_entries.append(ui.s._recovery_entry)
            peers.append(publish_peer(env.root.parent))
        return result
    monkeypatch.setattr(ui.p.core, "finish_recovery", handoff)
    assert emergency.restore_recovery()
    wait_for(lambda: peers and emergency.settled and not emergency._promoting)
    assert ui.store.phase is StoragePhase.READY and not emergency.recovery_ready
    assert not original_entries[0].accepted and ui.s._entry_pending
    assert not emergency.open_original() and not ui.provider.calls
    assert emergency.abandon_recovery(confirmed=True)
    wait_for(lambda: emergency.recovery_ready and emergency.settled
             and ui.s._recovery_entry.accepted)
    assert ui.s._recovery_entry is not original_entries[0]
    assert not ui.s.reenter_after_recovery(original_entries[0])
    assert emergency.open_original()
    wait_for(lambda: ui.s.sending_ready)
    assert ui.p.binding.selection.conversation.conversation_id == CID and not ui.provider.calls


def test_generation_change_while_recovery_sql_runs_cannot_be_recaptured(backend, startup_product):
    env = backend
    env.initial_write()
    publish(env)
    env.store.close()
    ui = startup_product(directory=env.root.parent)
    emergency = ui.p.emergency
    wait_for(lambda: emergency.settled)
    entered, release = Event(), Event()
    def pause(event):
        if event == "before_recovery_promote":
            entered.set()
            assert release.wait(10)
    ui.store._hook = pause
    try:
        assert emergency.restore_recovery()
        entry = ui.s._recovery_entry
        wait_for(entered.is_set)
        ui.s._navigation = None  # later user Navigation generation
        generation = ui.s._generation
    finally:
        release.set()
    wait_for(lambda: emergency.recovery_ready and emergency.settled)
    assert not entry.accepted and ui.s._generation == generation
    assert ui.s._entry_pending and ui.s._navigation is None and not ui.provider.calls


@pytest.mark.parametrize("loss", ["before", "after"])
def test_reentry_file_check_registration_return_loss_uses_one_job(backend, startup_product, monkeypatch, loss):
    env = backend
    env.initial_write()
    publish(env)
    env.store.close()
    ui = startup_product(directory=env.root.parent)
    emergency = ui.p.emergency
    wait_for(lambda: emergency.settled)
    enqueue = emergency._enqueue
    calls, accepted = [], []
    def losing(kind, data, callback):
        if kind == "verify_reentry":
            calls.append(data)
            if len(calls) == 1 and loss == "before": raise RuntimeError("synthetic enqueue unavailable")
        result = enqueue(kind, data, callback)
        if kind == "verify_reentry" and result:
            accepted.append(data)
            if len(calls) == 1 and loss == "after": raise RuntimeError("synthetic enqueue return loss")
        return result
    monkeypatch.setattr(emergency, "_enqueue", losing)
    assert emergency.restore_recovery()
    wait_for(lambda: emergency.recovery_ready and emergency.settled and ui.s._recovery_entry.accepted)
    assert len(accepted) == 1 and all(data is accepted[0] for data in calls)
    assert emergency.open_original()
    wait_for(lambda: ui.s.sending_ready)
    assert not ui.provider.calls


def test_duplicate_completed_notification_preserves_later_character(backend, startup_product, monkeypatch):
    ui, entry, resume = held_reentry(backend, startup_product, monkeypatch)
    assert resume(entry) and ui.p.emergency.open_original()
    wait_for(lambda: ui.s.sending_ready)
    other = replace(ui.s.profiles["test"], character_id="other")
    ui.s.profiles["other"] = other
    ui.s.select_character(other)
    wait_for(lambda: ui.s.page == "create_main")
    nav = ui.s._navigation
    assert resume(entry)  # acknowledge the old delivery without another effect
    assert ui.s._navigation is nav and nav.profile is other and not ui.provider.calls


def test_v1_product_recovery_stops_at_upgrade_without_maintenance(tmp_path, startup_product):
    from app.models.conversation_initial import InitialTurnCommand
    from app.models.conversation_terminal import TerminalTurnCommand
    from app.models.conversation import TurnState
    from test_long_character_v2 import make_v1, TID
    app, database, request = make_v1(tmp_path, pending=True)
    initial = InitialTurnCommand(request.store_id, CID, "test", TID, 1,
        "合成\r\n\u00a0", len("合成\r\n\u00a0".encode()), "recent-pairs-v1", "d"*64)
    terminal = TerminalTurnCommand(request.store_id, CID, "test", TID, "e"*32,
        TurnState.SUCCEEDED, 2, None, "合成応答", 12, "f"*64)
    entry = dict(key=f"turn:{TID.value}", kind="turn",
        target=dict(store=request.store_id, character="test", conversation=CID.value),
        request=dict(session=uuid4().hex, ticket=uuid4().hex, turn=TID.value, request_id="synthetic"),
        user=initial.user_text, assistant=terminal.assistant_text,
        initial=command_value(initial), terminal=command_value(terminal), state="FAILED")
    # Use the Store's fixed location; no user app-data namespace is consulted.
    from app.services.conversation_store import ConversationStore
    files = EmergencyFiles(ConversationStore(app_root=app).emergency_location)
    path = files.publish(uuid4().hex, 1, [entry])
    ui = startup_product(directory=app.parent)
    wait_for(lambda: ui.p.emergency.settled)
    assert ui.p.emergency.restore_recovery()
    wait_for(lambda: ui.p.emergency.recovery_ready and ui.p.emergency.settled
             and ui.s._recovery_entry is not None and ui.s._recovery_entry.accepted)
    assert ui.store.phase is StoragePhase.UPGRADE_REQUIRED
    assert ui.s._entry_pending and not ui.s.sending_ready
    assert not ui.p.emergency.open_original() and not ui.provider.calls
    assert ui.p._maintenance is None and not Path(request.backup).exists()
    assert files.read(path)["entries"] == [entry]
    with sqlite3.connect(database) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert db.execute("SELECT turn_id,turn_seq,status,context_sha256 FROM turns").fetchone() == (
            TID.value, 1, "SUCCEEDED", "f"*64)
