"""実MainWindow/editor、Qt executor、temporary SQLiteによるopt-in製品回帰。"""

import sqlite3
from threading import Event, Thread, get_ident
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject
from PySide6.QtTest import QTest
from shiboken6 import isValid

from app.main import _compose_application
from app.main_window import MainWindow
from app.models.chat_context import MAX_CURRENT_USER_UTF8_BYTES
from app.models.chat_execution import ResponseCompleteness
from app.models.chat_timing import ChatTimingMetrics
from app.models.conversation import ConversationId
from app.models.conversation_create import CreateConversationCommand
from app.services.app_close_coordinator import AppCloseState
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore
from app.services.input_admission import InputDisposition, InputPhase
from app.services.openai_chat_service import OpenAIChatResult
from app.services.tts_service import TtsService
from test_main import make_profile
from test_persistence_chat_execution import Provider
from synthetic_windows_privacy import privacy_for_root


CID = ConversationId("a" * 32)
SECOND = ConversationId("b" * 32)


def wait_for(predicate, timeout=6):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return
        QTest.qWait(5)
        # Production app.exec() releases the GIL. QTest's native wait can
        # retain it; yield to Python Storage/file workers within the same watchdog.
        sleep(.001)
    assert predicate(), "product progress did not complete"


def _install_synthetic_privacy(tmp_path, monkeypatch):
    # Before Store/composition/scan worker creation. Recovery itself remains
    # real; only native identity/ACL privacy is synthetic and root-bounded.
    from app.services import emergency_files
    monkeypatch.setattr(emergency_files, "WindowsPrivacy", privacy_for_root(tmp_path))


@pytest.fixture
def synthetic_privacy(tmp_path, monkeypatch):
    _install_synthetic_privacy(tmp_path, monkeypatch)


@pytest.fixture
def product(qapp, tmp_path, monkeypatch):
    _install_synthetic_privacy(tmp_path, monkeypatch)
    made = []

    def make(*, hook=None, provider=None):
        parent = tmp_path / str(len(made))
        parent.mkdir()
        store = ConversationStore(app_root=parent / "PuellaPartner", _test_hook=hook)
        assert store.start().result(5).ready
        for cid in (CID, SECOND):
            submission = store.create_conversation(CreateConversationCommand(store.store_id, cid, "test", 100))
            submission.future.result(5)
        tts = TtsService(output_dir=tmp_path / "outputs", parent=qapp)
        player = AudioPlayer(audio_output=QObject(), parent=qapp)
        provider = provider or Provider(OpenAIChatResult("  canonical final\n", ChatTimingMetrics(), ResponseCompleteness.COMPLETE))
        window, close, sessions, orchestrator = _compose_application(
            qapp, make_profile(voice_enabled=False), persistence_store=store,
            chat_service=provider, tts_service=tts, audio_player=player,
        )
        root = window.product_composition
        quit_calls = []
        monkeypatch.setattr(qapp, "quit", lambda: quit_calls.append(root.qt_disposed))
        activation = orchestrator.reactivate(sessions.resolve_activation(make_profile(voice_enabled=False)))
        assert window.chat_activation is not None
        env = SimpleNamespace(window=window, p=window.persistence_product, close=close, root=root,
                              store=store, provider=provider, quit_calls=quit_calls,
                              sessions=sessions, orchestrator=orchestrator, tts=tts, player=player,
                              activation=activation)
        made.append(env)
        return env

    yield make
    for env in made:
        # Fault cases deliberately retain unsaved bodies/BLOCKED. Fixture owns
        # their test-only teardown; production finalize_qt refuses this path.
        if isValid(env.window):
            env.p.bridge.begin_shutdown()
            env.tts.shutdown()
            env.player.shutdown()
            wait_for(lambda: env.p.adapter.observe_shutdown().settled)
            env.p.bridge.use_shutdown_progress()
            env.p.editor._timer.stop()
        env.store.close()
        if isValid(env.close):
            qapp.aboutToQuit.disconnect(env.close.on_about_to_quit)
        for native in (env.window, env.orchestrator, env.sessions, env.tts, env.player,
                       env.window.activation_coordinator, env.close, env.root):
            if isValid(native):
                native.deleteLater()
                QCoreApplication.sendPostedEvents(native, QEvent.Type.DeferredDelete)
        # This fixture's forced BLOCKED teardown ends its synthetic driver;
        # production keeps that driver while unsaved custody still vetoes quit.
        env.close._state = AppCloseState.QUIT_REQUESTED


def select(env, cid=CID):
    env.window.open_conversation(cid, character_id="test")
    wait_for(lambda: env.p.binding.selection is not None and env.p.emergency.recovery_ready)
    assert env.p.binding.selection.conversation.conversation_id == cid


def send(env, text):
    env.window.message_input.setText(text)
    env.window.send_current_message()
    intent = env.p.editor._intent or (env.p.admission.held.intent if env.p.admission.held is not None else None)
    if intent is not None:
        wait_for(lambda: intent.receipt is not None)
        env.p.editor.recover_acknowledgements()
    return intent


def rows(env):
    with sqlite3.connect(env.store._app_root / "conversations/conversations.sqlite3") as db:
        return db.execute("SELECT conversation_id, status, user_text, assistant_text FROM turns ORDER BY rowid").fetchall()


def test_real_editor_selection_storage_final_and_owner_thread_cleanup(product, qapp, monkeypatch):
    env = product()
    assert not env.provider.calls and env.p.binding.selection is None
    select(env)
    threads = []
    render = env.window.history_edit.setPlainText
    monkeypatch.setattr(env.window.history_edit, "setPlainText", lambda text: (threads.append(get_ident()), render(text))[-1])
    intent = send(env, "  exact raw input  ")
    # Native clear does not change the original accepted input/revision.
    assert env.window.message_input.text() == ""
    wait_for(lambda: intent.receipt.accepted.execution is not None and intent.receipt.accepted.execution.retired)
    assert rows(env) == [(CID.value, "SUCCEEDED", "  exact raw input  ", "  canonical final\n")]
    assert env.provider.calls[0].current_user_text == "  exact raw input  "
    assert env.window.chat_panel._messages[-1].text == "  canonical final\n"
    assert set(threads) == {get_ident()}
    natives = [env.window, env.window.chat_panel, env.p, env.p.bridge, env.p.editor,
               env.window._thread_pool, env.window.speech_pipeline, env.store._thread]
    destroyed = []
    for native in natives:
        native.destroyed.connect(lambda: destroyed.append(get_ident()))
    env.close.request_close()
    wait_for(lambda: bool(env.quit_calls))
    assert env.quit_calls == [True] and env.store.observe().physically_closed
    assert all(not isValid(n) for n in natives) and set(destroyed) == {get_ident()}
    assert len(destroyed) == len(natives)
    assert env.close.state is AppCloseState.QUIT_REQUESTED
    # Control owners are proven destroyed BEFORE QApplication.quit is invoked.
    assert all(not isValid(n) for n in (env.tts, env.player, env.sessions, env.orchestrator, env.close, env.root))


@pytest.mark.parametrize("text", ["  ", "x" * (MAX_CURRENT_USER_UTF8_BYTES + 1)])
def test_invalid_oversize_and_unbound_preserve_editor(product, text):
    env = product()
    intent = send(env, "unbound input")
    assert intent.receipt.disposition is InputDisposition.REJECTED
    assert env.window.message_input.text() == "unbound input"
    select(env)
    intent = send(env, text)
    assert intent.receipt.disposition is InputDisposition.REJECTED
    assert env.window.message_input.text() == text
    assert rows(env) == [] and env.provider.calls == []


def test_unselected_rejection_explicit_resend_captures_live_selection_without_edit(product):
    env = product()
    first = send(env, "synthetic unselected retry")
    assert first.receipt.disposition is InputDisposition.REJECTED and first.selection is None
    revision = env.window.chat_panel.input_revision
    select(env)
    selection = env.p.binding.selection
    env.window.send_current_message()
    retry = env.p.editor._intent or env.p.admission.held.intent
    wait_for(lambda: retry.receipt is not None)
    assert retry.receipt.disposition is InputDisposition.ACCEPTED
    assert retry.selection is selection and retry.activation is env.window.chat_activation
    assert retry.submission.input_revision == revision
    assert retry.submission.user_text == first.submission.user_text
    wait_for(lambda: retry.receipt.accepted.execution is not None and retry.receipt.accepted.execution.retired)
    assert len(env.provider.calls) == 1 and len(rows(env)) == 1


def test_accepted_input_with_failed_clear_still_coalesces_explicit_resend(product, monkeypatch):
    env = product()
    select(env)
    clear = env.window.message_input.clear
    monkeypatch.setattr(env.window.message_input, "clear", lambda: (_ for _ in ()).throw(RuntimeError("synthetic clear failure")))
    first = send(env, "synthetic duplicate accepted send")
    env.window.send_current_message()
    assert env.p.editor._intent is first and env.window.message_input.text() == first.submission.user_text
    wait_for(lambda: first.receipt.accepted.execution is not None and first.receipt.accepted.execution.retired)
    assert len(env.provider.calls) == 1 and len(rows(env)) == 1
    monkeypatch.setattr(env.window.message_input, "clear", clear)
    env.p.editor.recover_acknowledgements()
    assert env.window.message_input.text() == ""


def test_tts_qt_disposal_requires_physical_close_and_exact_own_evidence(qapp, tmp_path):
    tts = TtsService(output_dir=tmp_path / "wav", parent=qapp)
    with pytest.raises(RuntimeError, match="physical ownership remains"):
        tts.dispose_qt_resources()
    assert isValid(tts) and not tts._qt_dispose_started
    tts.shutdown()
    assert tts.is_quiescent() and tts.dispose_qt_resources()
    assert not isValid(tts) and tts.is_quiescent() and tts.dispose_qt_resources()
    tts._post_acceptance_notifications.append(lambda: None)
    assert not tts.is_quiescent()  # destruction never hides fresh Python duties


@pytest.mark.parametrize("surface", ["submit", "ack", "clear", "final_ack", "render", "presentation_ack"])
def test_return_loss_recovers_without_duplicate_input_or_final(product, monkeypatch, surface):
    env = product()
    select(env)
    target, name = {
        "submit": (env.p.admission, "submit"), "ack": (env.p.admission, "acknowledge"),
        "clear": (env.window.message_input, "clear"),
        "final_ack": (env.p.core, "acknowledge_final_reply"),
        "render": (env.window.chat_panel, "apply_bridge_presentation"),
        "presentation_ack": (env.p.adapter, "acknowledge_presentation"),
    }[surface]
    original = getattr(target, name)
    calls = []

    def lost(*args, **kwargs):
        result = original(*args, **kwargs)
        if not calls:
            calls.append(True)
            raise RuntimeError("synthetic return loss")
        return result

    monkeypatch.setattr(target, name, lost)
    try:
        intent = send(env, "one exact input")
    except RuntimeError:
        intent = env.p.editor._intent
    wait_for(lambda: not env.p.editor._pending and rows(env) and rows(env)[0][1] == "SUCCEEDED"
             and not env.p.adapter.presentation_executions(env.p.bridge))
    assert env.window.message_input.text() == "" and len(env.provider.calls) == 1
    assert len(rows(env)) == 1 and len(env.window.chat_panel._messages) == 2


def test_ack_reentry_new_revision_and_switch_never_clear_new_value(product, monkeypatch):
    env = product()
    select(env)
    advance = env.p.admission.advance
    monkeypatch.setattr(env.p.admission, "advance", lambda: None)  # pin acceptance before preparation
    original = env.p.admission.acknowledge
    called = []

    def reenter(receipt):
        result = original(receipt)
        if not called:
            called.append(True)
            env.window.message_input.setText("newer editor value")
            env.window.open_conversation(SECOND, character_id="test")
            env.window.send_current_message()
        return result

    monkeypatch.setattr(env.p.admission, "acknowledge", reenter)
    send(env, "accepted original")
    assert env.window.message_input.text() == "newer editor value"
    monkeypatch.setattr(env.p.admission, "advance", advance)
    wait_for(lambda: env.p.binding.selection is not None)
    assert env.p.binding.selection.conversation.conversation_id == SECOND
    wait_for(lambda: env.p.admission.unsaved_owner.observe()[0] == 1)
    assert env.p.admission.unsaved_owner.retained()[0].submission.user_text == "accepted original"
    assert rows(env) == []


def test_initial_wait_draft_edit_explicit_resend_and_original_target(product):
    entered, release = Event(), Event()

    def hook(event):
        if event == "before_initial_insert" and not release.is_set():
            entered.set()
            assert release.wait(6)

    env = product(hook=hook)
    select(env)
    first = send(env, "first input")
    try:
        wait_for(entered.is_set)
        assert first.receipt.accepted.execution.worker is None
        assert first.receipt.accepted.execution.snapshot is None
        draft = send(env, "draft input")
        assert draft.receipt.disposition is InputDisposition.DRAFT
        assert env.window.message_input.text() == "draft input"
        env.window.message_input.setText("edited draft")
        assert env.p.admission.draft.submission.user_text == "edited draft"
        assert not env.provider.calls
    finally:
        release.set()
    wait_for(lambda: first.receipt.accepted.execution.retired)
    assert len(rows(env)) == 1 and rows(env)[0][1] == "CANCELLED"
    QTest.qWait(100)
    assert not env.provider.calls  # storage/ack do not automatically send draft
    env.window.send_current_message()
    wait_for(lambda: bool(env.provider.calls))
    assert env.window.message_input.text() == ""
    wait_for(lambda: len(rows(env)) == 2 and rows(env)[1][1] == "SUCCEEDED")


def test_unsent_editor_and_unsaved_held_block_close_without_native_disposal(product, monkeypatch):
    env = product()
    select(env)
    advance = env.p.admission.advance
    monkeypatch.setattr(env.p.admission, "advance", lambda: None)  # exact pre-preparation window
    # Accepted preparation-before-progress is retained on Conversation switch.
    intent = send(env, "held original")
    assert intent.receipt.disposition is InputDisposition.ACCEPTED
    env.window.open_conversation(SECOND, character_id="test")
    env.window.message_input.setText("unsent editor body")
    monkeypatch.setattr(env.p.admission, "advance", advance)
    env.close.request_close()
    wait_for(lambda: env.p.admission.unsaved_owner.observe()[0] == 1)
    QTest.qWait(150)
    assert not env.quit_calls and not env.root.qt_disposed
    assert isValid(env.window) and env.window.message_input.text() == "unsent editor body"
    assert env.p.editor._shutdown_text == "unsent editor body"
    assert "input.retention" in env.close.blocking_owners or "chat" in env.close.blocking_owners


def test_opt_in_store_does_not_enable_default_mainwindow(qapp):
    with pytest.raises(ValueError):
        MainWindow(persistence_sending=True)


def test_provider_entry_held_supersede_and_draft_keep_exact_bodies(product, monkeypatch):
    entered, release = Event(), Event()
    provider = Provider()
    original = provider.stream_snapshot_with_metrics

    def blocked(snapshot, **kwargs):
        entered.set()
        assert release.wait(6)
        return original(snapshot, **kwargs)

    provider.stream_snapshot_with_metrics = blocked
    env = product(provider=provider)
    select(env)
    first = send(env, "active predecessor")
    try:
        wait_for(entered.is_set)
        advance = env.p.admission.advance
        monkeypatch.setattr(env.p.admission, "advance", lambda: None)
        second = send(env, "accepted held body")
        assert second.receipt.disposition is InputDisposition.ACCEPTED
        assert second.receipt.accepted.phase is InputPhase.WAIT_PREDECESSOR_STORAGE
        assert second.receipt.accepted.execution is None
        assert env.window.message_input.text() == ""
        third = send(env, "latest draft body")
        assert third.receipt.disposition is InputDisposition.DRAFT
        assert env.window.message_input.text() == "latest draft body"
        env.window.open_conversation(SECOND, character_id="test")
        monkeypatch.setattr(env.p.admission, "advance", advance)
    finally:
        release.set()
    wait_for(lambda: first.receipt.accepted.execution.retired, timeout=12)
    wait_for(lambda: env.p.admission.unsaved_owner.observe()[0] == 1)
    retained = env.p.admission.unsaved_owner.retained()[0]
    assert retained.submission.user_text == "accepted held body"
    assert retained.binding.conversation.conversation_id == CID
    assert env.p.admission.draft is third and third.selection.conversation.conversation_id == CID
    env.window.message_input.setText("edited after switch")
    assert env.p.editor._intent.selection is third.selection
    env.window.send_current_message()
    assert env.window.message_input.text() == "edited after switch"
    assert len(rows(env)) == 1 and rows(env)[0][:2] == (CID.value, "CANCELLED")


def test_persistent_render_failure_retries_exact_final_and_no_legacy_fallback(product, monkeypatch):
    env = product()
    select(env)
    original = env.window.history_edit.setPlainText
    fail = [True]

    def render(text):
        if fail[0]:
            raise RuntimeError("synthetic unavailable renderer")
        return original(text)

    monkeypatch.setattr(env.window.history_edit, "setPlainText", render)
    intent = send(env, "saved during renderer failure")
    wait_for(lambda: rows(env) and rows(env)[0][1] == "SUCCEEDED")
    assert env.p.bridge.observe().pending_render
    assert not intent.receipt.accepted.execution.presentation_completed
    assert env.window._chat_records == {} and len(env.provider.calls) == 1
    fail[0] = False
    env.window._thread_pool.execution_completed.emit("duplicate-notification")
    wait_for(lambda: intent.receipt.accepted.execution.retired)
    assert len(env.window.chat_panel._messages) == 2
    assert env.window.chat_panel._messages[-1].text == "  canonical final\n"


def test_shutdown_finalizer_return_loss_and_destroy_callback_cannot_bypass_barrier(product, monkeypatch):
    env = product()
    select(env)
    deleted = env.root._delete
    calls = []

    def lose(native):
        result = deleted(native)
        if not calls:
            calls.append(True)
            raise RuntimeError("synthetic native delete caller return loss")
        return result

    monkeypatch.setattr(env.root, "_delete", lose)
    env.close.request_close()
    wait_for(lambda: bool(env.quit_calls))
    assert env.quit_calls == [True] and not isValid(env.window)
    assert env.store.observe().physically_closed


def test_editor_only_blocker_is_not_discarded_at_close(product):
    env = product()
    env.window.message_input.setText("unsent UNBOUND body")
    env.close.request_close()
    QTest.qWait(200)
    assert "chat" in env.close.blocking_owners
    assert not env.quit_calls and isValid(env.window) and not env.root.qt_disposed
    assert env.p.editor._shutdown_text == "unsent UNBOUND body"


def test_native_destroy_callback_new_editor_body_revokes_provisional_quit(product):
    env = product()
    select(env)
    # QWidget.destroyed precedes deletion of its child QLineEdit. Reentrant
    # programmatic text is retained by the closed editor, never discarded.
    env.window.destroyed.connect(lambda: env.window.message_input.setText("late shutdown body"))
    env.close.request_close()
    wait_for(lambda: not isValid(env.window))
    QTest.qWait(100)
    assert env.p.editor._text == "late shutdown body"
    assert not env.quit_calls and not env.root.qt_disposed


def test_closed_editor_late_values_survive_programmatic_replace_and_clear(product):
    env = product()
    env.p.editor.latch_shutdown()
    env.window.message_input.setText("first late shutdown value")
    env.window.message_input.setText("second late shutdown value")
    env.window.message_input.clear()
    env.close.request_close()
    QTest.qWait(150)
    assert [text for _, text in env.p.editor._late_shutdown_values] == [
        "first late shutdown value", "second late shutdown value",
    ]
    assert not env.p.editor.settled and "chat" in env.close.blocking_owners
    assert not env.quit_calls and isValid(env.window)


def test_nonready_store_rejects_without_losing_editor_or_using_legacy(product):
    env = product()
    select(env)
    env.store.close()
    intent = send(env, "input after storage unavailable")
    assert intent.receipt.disposition is InputDisposition.REJECTED
    assert env.window.message_input.text() == "input after storage unavailable"
    assert env.provider.calls == [] and env.window._chat_records == {}


def test_modal_selection_callback_frame_blocks_native_teardown(product, monkeypatch):
    from app.product_composition import QInputDialog
    env = product()

    def dialog(*args):
        env.close.request_close()
        QTest.qWait(100)
        assert isValid(env.window) and not env.quit_calls
        assert env.root.callback_frames == 1
        return CID.value, True

    monkeypatch.setattr(QInputDialog, "getText", dialog)
    env.root._selection_action.trigger()
    assert env.p.binding.selection is None  # closing modal does not open a target
    wait_for(lambda: bool(env.quit_calls))
    assert env.quit_calls == [True] and env.root.callback_frames == 0


def test_storage_native_disposal_requires_physical_close_and_qt_owner_thread(product):
    env = product()
    native = env.store._thread
    with pytest.raises(RuntimeError):
        env.store.dispose_qt_resources()
    assert isValid(native) and not env.store.observe().physically_closed
    env.store.close()
    failures = []

    def foreign():
        try:
            env.store.dispose_qt_resources()
        except RuntimeError:
            failures.append(True)

    thread = Thread(target=foreign)
    thread.start()
    thread.join(2)
    assert failures == [True] and isValid(native)
    assert env.store.dispose_qt_resources() and not isValid(native)
    assert env.store.dispose_qt_resources()  # exact wrapper return-loss recovery


def test_product_factory_rejects_unstarted_and_foreign_storage_owner(qapp, tmp_path, monkeypatch, synthetic_privacy):
    import app.main as entry

    # No partial Qt product graph or default runtime owner may be allocated.
    def forbidden(*args, **kwargs):
        pytest.fail("invalid storage owner entered product allocation")

    monkeypatch.setattr(entry, "TtsService", forbidden)
    unstarted = ConversationStore(app_root=tmp_path / "unstarted" / "PuellaPartner")
    with pytest.raises(RuntimeError, match="owner is unavailable"):
        entry.compose_application(qapp, make_profile(voice_enabled=False), persistence_store=unstarted)
    unstarted.close()

    parent = tmp_path / "foreign"
    parent.mkdir()
    foreign = ConversationStore(app_root=parent / "PuellaPartner")
    started, finish = Event(), Event()
    errors = []

    def owner():
        try:
            assert foreign.start().result(5).ready
            started.set()
            assert finish.wait(6)
            foreign.close()
            assert foreign.dispose_qt_resources()
        except BaseException as exc:
            errors.append(exc)
            started.set()

    thread = Thread(target=owner)
    thread.start()
    try:
        assert started.wait(6) and not errors
        with pytest.raises(RuntimeError, match="owner thread"):
            entry.compose_application(qapp, make_profile(voice_enabled=False), persistence_store=foreign)
    finally:
        finish.set()
        thread.join(6)
    assert not thread.is_alive() and not errors
    assert foreign.observe().physically_closed and not isValid(foreign._thread)


def test_draft_resend_return_loss_with_new_editor_revision_recovers_old_ack(product, monkeypatch):
    entered, release = Event(), Event()

    def hook(event):
        if event == "before_initial_insert" and not release.is_set():
            entered.set()
            assert release.wait(6)

    env = product(hook=hook)
    select(env)
    first = send(env, "predecessor for resend")
    try:
        wait_for(entered.is_set)
        draft = send(env, "resend exact draft")
        assert draft.receipt.disposition is InputDisposition.DRAFT
    finally:
        release.set()
    wait_for(lambda: first.receipt.accepted.execution.retired)
    submit = env.p.admission.submit

    def lost(intent):
        receipt = submit(intent)
        if intent is draft.resubmission and receipt.disposition is InputDisposition.ACCEPTED:
            env.window.message_input.setText("new editor revision during resend return")
            raise RuntimeError("synthetic resend caller return loss")
        return receipt

    monkeypatch.setattr(env.p.admission, "submit", lost)
    env.window.send_current_message()
    wait_for(lambda: draft.resubmission.receipt is not None)
    assert draft.resubmission.receipt.disposition is InputDisposition.ACCEPTED
    wait_for(lambda: env.p.admission.observe().pending_acknowledgements == 0)
    assert env.window.message_input.text() == "new editor revision during resend return"
    accepted = draft.resubmission.receipt.accepted
    wait_for(lambda: accepted.execution is not None and accepted.execution.retired)
    assert len(env.provider.calls) == 1 and len(rows(env)) == 2


def test_persistent_ack_return_loss_uses_exact_retained_custody(product, monkeypatch):
    env = product()
    select(env)
    acknowledge = env.p.admission.acknowledge

    def lost(receipt):
        acknowledge(receipt)
        raise RuntimeError("synthetic persistent acknowledgement return loss")

    monkeypatch.setattr(env.p.admission, "acknowledge", lost)
    intent = send(env, "exact retained acknowledgement input")
    assert env.window.message_input.text() == "" and env.p.editor._pending == []
    assert env.p.admission.acknowledged(intent.receipt)
    # Copies/equal values never become custody evidence for another receipt.
    from app.services.input_admission import InputReceipt
    copied = InputReceipt(intent, intent.receipt.disposition, accepted=intent.receipt.accepted)
    assert not env.p.admission.acknowledged(copied)
    accepted = intent.receipt.accepted
    wait_for(lambda: accepted.execution is not None and accepted.execution.retired)
    assert len(env.provider.calls) == 1 and len(rows(env)) == 1


def test_real_mainwindow_final_only_speech_receives_exact_final(qapp, tmp_path, monkeypatch, synthetic_privacy):
    from app.services.character_activation_coordinator import CharacterActivationCoordinator
    from test_assistant_speech_pipeline import FakeTtsService, committed_voice, SENTENCES

    store = ConversationStore(app_root=tmp_path / "PuellaPartner")
    assert store.start().result(5).ready
    store.create_conversation(CreateConversationCommand(store.store_id, CID, "test", 100)).future.result(5)
    coordinator = CharacterActivationCoordinator()
    activation = committed_voice(coordinator, "test")
    tts = FakeTtsService()
    player = AudioPlayer(audio_output=QObject())
    entered, release = Event(), Event()
    final = SENTENCES[0]
    provider = Provider(OpenAIChatResult(final, ChatTimingMetrics(), ResponseCompleteness.COMPLETE))

    def stream(snapshot, *, on_delta, is_cancelled):
        provider.calls.append(snapshot)
        on_delta("different provisional stream")
        entered.set()
        assert release.wait(6)
        return provider.result

    provider.stream_snapshot_with_metrics = stream
    window = MainWindow(chat_service=provider, tts_service=tts, audio_player=player,
                        activation_coordinator=coordinator, chat_activation=activation,
                        conversation_store=store, persistence_sending=True)
    p = window.persistence_product
    env = SimpleNamespace(window=window, p=p)
    fed = []
    feed = window.speech_pipeline.feed_delta
    monkeypatch.setattr(window.speech_pipeline, "feed_delta", lambda iid, text: (fed.append(text), feed(iid, text))[-1])
    try:
        select(env)
        intent = send(env, "speech input")
        wait_for(entered.is_set)
        wait_for(lambda: bool(window.chat_panel._messages))
        assert window.chat_panel._messages[-1].provisional and fed == [] and tts.requests == []
        release.set()
        wait_for(lambda: bool(tts.requests))
        assert fed == [final] and [r["text"] for r in tts.requests] == [final]
        assert window.chat_panel._messages[-1].text == final
        # Synthetic TTS failure completes its exact physical identity; no real
        # GPU/audio runs. Semantic SUCCEEDED and the displayed final remain.
        for tid in tuple(tts.pending):
            tts.fail(tid)
        wait_for(lambda: intent.receipt.accepted.execution.retired)
        assert window.chat_panel._messages[-1].text == final
    finally:
        release.set()
        p.bridge.begin_shutdown()
        window.speech_pipeline.shutdown()
        tts.shutdown()
        player.shutdown()
        wait_for(lambda: p.adapter.observe_shutdown().settled)
        store.close()
        for native in (window, coordinator, tts, player):
            native.deleteLater()
            QCoreApplication.sendPostedEvents(native, QEvent.Type.DeferredDelete)
