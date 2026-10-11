"""実Qt製品graph、fake provider、temporary SQLite/INIによる永続起動回帰。"""

from dataclasses import replace
import sqlite3
from hashlib import sha256
from threading import Event, get_ident
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QSettings
from shiboken6 import isValid

from app.main import compose_persistent_application
from app.models.conversation import ConversationId
from app.models.conversation_create import CreateConversationCommand
from app.services.app_close_coordinator import AppCloseState
from app.services.audio_player import AudioPlayer
from app.services.conversation_store import ConversationStore, StoragePhase
from app.services.tts_service import TtsService
from app.services.user_settings import (ConversationRef, SettingsWorker, StartupDestination,
                                       UserSettings, decode, encode)
from test_main import make_profile
from PySide6.QtTest import QTest
from test_product_composition import Provider


def wait_for(predicate, timeout=15):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if predicate():
            return
        QTest.qWait(5)
        # QTest's C++ wait can retain the GIL. app.exec() releases it in the
        # production path; yield it here so Python storage/settings can progress.
        sleep(0.001)
    assert predicate(), "product progress did not complete"


@pytest.fixture
def startup_product(qapp, tmp_path, monkeypatch):
    made = []

    def make(*, directory=None, hook=None, provider=None):
        directory = directory or tmp_path / str(len(made))
        directory.mkdir(exist_ok=True)
        store = ConversationStore(app_root=directory / "PuellaPartner", _test_hook=hook)
        provider = provider or Provider()
        tts = TtsService(output_dir=directory / "wav", parent=qapp)
        player = AudioPlayer(audio_output=QObject(), parent=qapp)
        window, close, sessions, orchestrator = compose_persistent_application(
            qapp, make_profile(voice_enabled=False), persistence_store=store,
            settings_path=directory / "settings.ini", chat_service=provider,
            tts_service=tts, audio_player=player)
        s = window.persistent_startup
        quit_calls = []
        monkeypatch.setattr(qapp, "quit", lambda: quit_calls.append(window.product_composition.qt_disposed))
        env = SimpleNamespace(window=window, close=close, s=s, store=store,
            provider=provider, tts=tts, player=player, sessions=sessions,
            orchestrator=orchestrator, root=window.product_composition,
            p=window.persistence_product, quit_calls=quit_calls, directory=directory)
        made.append(env)
        window.show()
        try:
            wait_for(lambda: s.settings is not None and s._start_result is not None)
        except AssertionError:
            pytest.fail(str((s.page, s.error, s._start_result, s._settings_started,
                             [(job.kind, job.future.done() if job.future else None) for job in s._jobs])))
        return env

    yield make
    for env in made:
        if not isValid(env.window):
            continue
        env.s.begin_shutdown()
        wait_for(lambda: not env.s._jobs and env.s.settings_worker.physically_closed)
        env.p.bridge.begin_shutdown()
        env.tts.shutdown()
        env.player.shutdown()
        wait_for(lambda: env.p.adapter.observe_shutdown().settled)
        env.p.bridge.use_shutdown_progress()
        env.p.editor._timer.stop()
        env.s._timer.stop()
        env.store.close()
        if isValid(env.close):
            qapp.aboutToQuit.disconnect(env.close.on_about_to_quit)
        for native in (env.window, env.orchestrator, env.sessions, env.tts, env.player,
                       env.window.activation_coordinator, env.close, env.root):
            if isValid(native):
                native.deleteLater()
                QCoreApplication.sendPostedEvents(native, QEvent.Type.DeferredDelete)
        env.close._state = AppCloseState.QUIT_REQUESTED


def create_main(env):
    env.s.select_character(env.s.profiles["test"])
    wait_for(lambda: env.s.page == "create_main")
    assert env.p.binding.selection is None and not env.provider.calls
    env.s.create_main()
    try:
        wait_for(lambda: env.s.sending_ready)
    except AssertionError:
        pytest.fail(str((env.s.page, env.s.error, env.s._navigation.stage,
                         getattr(env.s._navigation.load, "state", None),
                         [(job.kind, job.future.done() if job.future else None) for job in env.s._jobs],
                         env.store.phase)))
    return env.p.binding.selection.conversation.conversation_id


def rows(env, query="SELECT conversation_id, status, user_text, assistant_text FROM turns"):
    with sqlite3.connect(env.store.storage_location) as db:
        return db.execute(query).fetchall()


def test_first_explicit_main_create_send_restart_reopen_and_owner_cleanup(startup_product):
    env = startup_product()
    assert env.s.page == "home" and env.window.chat_activation is None
    assert not env.window.send_button.isEnabled() and not env.provider.calls
    cid = create_main(env)
    env.window.message_input.setText("synthetic first input")
    env.window.send_current_message()
    wait_for(lambda: rows(env) and rows(env)[0][1] == "SUCCEEDED")
    wait_for(lambda: not env.p.adapter.observe_shutdown().progress_pending)
    assert rows(env)[0][0] == cid.value and len(env.provider.calls) == 1
    env.s.set_destination(StartupDestination.LAST_CHARACTER_MAIN)
    wait_for(lambda: env.s.settings.destination is StartupDestination.LAST_CHARACTER_MAIN and not env.s._jobs)
    natives = (env.window, env.s, env.store._thread, env.tts, env.player, env.root)
    destroyed_threads = []
    for native in natives:
        native.destroyed.connect(lambda: destroyed_threads.append(get_ident()))
    env.close.request_close()
    wait_for(lambda: bool(env.quit_calls))
    assert env.quit_calls == [True] and env.s.settled and env.store.observe().physically_closed
    assert all(not isValid(native) for native in natives)
    assert set(destroyed_threads) == {get_ident()}
    resumed = startup_product(directory=env.directory)
    wait_for(lambda: resumed.s.sending_ready)
    assert resumed.p.binding.selection.conversation.conversation_id == cid
    assert "synthetic first input" in resumed.window.history_edit.toPlainText()
    assert not resumed.provider.calls
    assert rows(resumed, "SELECT count(*) FROM conversations") == [(1,)]


@pytest.mark.parametrize("destination", list(StartupDestination))
def test_all_startup_destinations_roundtrip(startup_product, destination):
    env = startup_product()
    main = create_main(env)
    sub = ConversationId("f" * 32)
    env.store.create_conversation(CreateConversationCommand(env.store.store_id, sub, "test", 1)).future.result(5)
    env.s.open_saved(ConversationRef(env.store.store_id, "test", sub))
    wait_for(lambda: env.s.sending_ready and env.p.binding.selection.conversation.conversation_id == sub)
    env.s.set_destination(destination)
    wait_for(lambda: not env.s._jobs and env.s.settings.destination is destination)
    env.close.request_close()
    wait_for(lambda: bool(env.quit_calls))
    resumed = startup_product(directory=env.directory)
    if destination is StartupDestination.HOME:
        assert resumed.s.page == "home" and resumed.window.chat_activation is None
    elif destination is StartupDestination.CHARACTER_SELECTION:
        assert resumed.s.page == "characters" and resumed.window.chat_activation is None
    else:
        wait_for(lambda: resumed.s.sending_ready)
        expected = main if destination is StartupDestination.LAST_CHARACTER_MAIN else sub
        assert resumed.p.binding.selection.conversation.conversation_id == expected
    assert not resumed.provider.calls
    assert resumed.s.settings.main_for(resumed.store.store_id, "test").conversation_id == main


def test_double_create_stale_navigation_and_input_preservation(startup_product):
    entered, release = Event(), Event()
    def hook(event):
        if event == "before_create_commit":
            entered.set()
            release.wait(5)
    env = startup_product(hook=hook)
    env.s.select_character(env.s.profiles["test"])
    wait_for(lambda: env.s.page == "create_main")
    env.window.message_input.setText("synthetic retained editor")
    revision = env.window.chat_panel.input_revision
    env.s.create_main()
    env.s.create_main()
    env.window.send_current_message()
    wait_for(lambda: entered.is_set())
    env.s.home()
    release.set()
    wait_for(lambda: not env.s._jobs)
    assert env.s.page == "home" and env.p.binding.selection is None
    assert env.window.message_input.text() == "synthetic retained editor"
    assert env.window.chat_panel.input_revision == revision and not env.provider.calls
    assert rows(env, "SELECT count(*) FROM conversations") == [(1,)]
    env.s.select_character(env.s.profiles["test"])
    wait_for(lambda: env.s.sending_ready)
    assert env.window.message_input.text() == "synthetic retained editor"


@pytest.mark.parametrize("shape", ["absent", "wrong_character", "wrong_store", "unknown_character"])
def test_invalid_last_conversation_never_falls_back_or_creates(startup_product, shape):
    env = startup_product()
    main = create_main(env)
    ref = ConversationRef(env.store.store_id, "test", ConversationId("c" * 32))
    if shape == "wrong_character":
        ref = ConversationRef(env.store.store_id, "other", main)
    elif shape == "wrong_store":
        ref = ConversationRef("b" * 32, "test", main)
    elif shape == "unknown_character":
        ref = ConversationRef(env.store.store_id, "unknown", main)
    env.s.settings_worker.submit("remember", ref).result(5)
    env.s.set_destination(StartupDestination.LAST_CONVERSATION)
    wait_for(lambda: not env.s._jobs)
    env.close.request_close()
    wait_for(lambda: bool(env.quit_calls))
    resumed = startup_product(directory=env.directory)
    wait_for(lambda: resumed.s.page == "error")
    assert resumed.p.binding.selection is None and not resumed.s.sending_ready
    assert not resumed.provider.calls and rows(resumed, "SELECT count(*) FROM conversations") == [(1,)]


def test_lost_main_registry_with_existing_rows_does_not_adopt_or_duplicate(startup_product):
    env = startup_product()
    create_main(env)
    env.close.request_close()
    wait_for(lambda: bool(env.quit_calls))
    native = QSettings(str(env.directory / "settings.ini"), QSettings.Format.IniFormat)
    native.setValue(SettingsWorker.KEY, encode(UserSettings()))
    native.sync()
    resumed = startup_product(directory=env.directory)
    resumed.s.select_character(resumed.s.profiles["test"])
    wait_for(lambda: resumed.s.page == "error")
    resumed.s.create_main()
    assert rows(resumed, "SELECT count(*) FROM conversations") == [(1,)]
    assert not resumed.s.sending_ready and not resumed.provider.calls


def test_settings_unknown_format_is_preserved_and_failed_storage_is_closed(qapp, tmp_path):
    path = tmp_path / "settings.ini"
    native = QSettings(str(path), QSettings.Format.IniFormat)
    payload = '{"version":999}'
    native.setValue(SettingsWorker.KEY, payload)
    native.sync()
    worker = SettingsWorker(ini_path=path)
    try:
        with pytest.raises(RuntimeError):
            worker.submit("load").result(5)
        with pytest.raises(RuntimeError):
            worker.submit("destination", StartupDestination.HOME).result(5)
    finally:
        worker.close()
        wait_for(lambda: worker.physically_closed)
    native.sync()
    assert native.value(SettingsWorker.KEY) == payload


def test_user_settings_strict_identity_and_duplicate_validation():
    ref = ConversationRef("a" * 32, "Exact character", ConversationId("b" * 32))
    settings = UserSettings(StartupDestination.LAST_CONVERSATION, ref.character_id, ref, (ref,))
    assert decode(encode(settings)) == settings
    with pytest.raises(ValueError):
        decode(encode(replace(settings, mains=(ref, ref))))
    with pytest.raises(ValueError):
        decode(encode(settings).replace('"version": 1', '"version": true'))


@pytest.mark.parametrize("damage", ["schema", "corrupt", "missing_primary"])
def test_startup_failure_preserves_evidence_and_has_no_fallback(startup_product, tmp_path, damage):
    directory = tmp_path / "damaged"
    directory.mkdir()
    prior = ConversationStore(app_root=directory / "PuellaPartner")
    assert prior.start().result(5).ready
    path = prior.storage_location
    prior.close()
    assert prior.dispose_qt_resources()
    if damage == "schema":
        with sqlite3.connect(path) as db:
            db.execute("PRAGMA user_version=999")
    elif damage == "corrupt":
        path.write_bytes(b"synthetic invalid SQLite")
    else:
        path.unlink()
    before = {item.relative_to(directory): sha256(item.read_bytes()).hexdigest()
              for item in directory.rglob("*") if item.is_file()}
    env = startup_product(directory=directory)
    wait_for(lambda: env.s.page == "error")
    assert not env.s._start_result.ready and env.p.binding.selection is None
    assert not env.s.sending_ready and not env.provider.calls
    after = {item.relative_to(directory): sha256(item.read_bytes()).hexdigest()
             for item in directory.rglob("*") if item.is_file()}
    assert before == after
    env.close.request_close()
    wait_for(lambda: bool(env.quit_calls))
    assert env.store.observe().physically_closed


def test_initial_commit_wait_retains_draft_and_prevents_provider(startup_product):
    entered, release = Event(), Event()
    def hook(event):
        if event == "before_initial_commit":
            entered.set()
            release.wait(5)
    env = startup_product(hook=hook)
    create_main(env)
    env.window.message_input.setText("synthetic initial")
    env.window.send_current_message()
    wait_for(lambda: entered.is_set())
    env.window.message_input.setText("synthetic latest draft")
    revision = env.window.chat_panel.input_revision
    env.window.send_current_message()
    assert not env.provider.calls and env.window.message_input.text() == "synthetic latest draft"
    release.set()
    wait_for(lambda: env.p.admission.draft is not None)
    assert env.window.chat_panel.input_revision == revision
    assert env.p.admission.draft.submission.user_text == "synthetic latest draft"


def test_history_render_reentry_does_not_reopen_old_selection_or_clear_input(startup_product, monkeypatch):
    env = startup_product()
    main = create_main(env)
    env.s.home()
    env.window.message_input.setText("synthetic newer editor")
    original = env.window.chat_panel.apply_saved_history
    fired = []
    def render(selection, page, display):
        result = original(selection, page, display)
        if not fired:
            fired.append(True)
            env.s.character_selection()
        return result
    monkeypatch.setattr(env.window.chat_panel, "apply_saved_history", render)
    env.s.select_character(env.s.profiles["test"])
    wait_for(lambda: bool(fired) and not env.s._jobs)
    assert env.s.page == "characters" and env.p.binding.selection is None
    assert not env.s.sending_ready and not env.provider.calls
    assert env.window.message_input.text() == "synthetic newer editor"
    assert env.s.settings.main_for(env.store.store_id, "test").conversation_id == main


def test_create_return_loss_collects_exact_receipt_without_resubmission(startup_product, monkeypatch):
    env = startup_product()
    create = env.store.create_conversation
    calls = []
    def lost(command):
        calls.append(command)
        create(command)
        raise RuntimeError("synthetic accepted-create return loss")
    monkeypatch.setattr(env.store, "create_conversation", lost)
    main = create_main(env)
    assert len(calls) == 1 and calls[0].conversation_id == main
    assert rows(env, "SELECT count(*) FROM conversations") == [(1,)]


def test_create_proven_failure_does_not_allocate_another_main(startup_product):
    def hook(event):
        if event == "before_create_insert":
            raise RuntimeError("synthetic noncommit")
    env = startup_product(hook=hook)
    env.s.select_character(env.s.profiles["test"])
    wait_for(lambda: env.s.page == "create_main")
    env.s.create_main()
    wait_for(lambda: env.s.page == "error" and not env.s._jobs)
    ref = env.s.settings.main_for(env.store.store_id, "test")
    env.s.create_main()
    env.s.retry()
    wait_for(lambda: env.s.page == "error")
    assert env.s.settings.main_for(env.store.store_id, "test") == ref
    assert rows(env, "SELECT count(*) FROM conversations") == [(0,)]


def test_schema_invalid_profile_still_disables_colliding_character(tmp_path, monkeypatch):
    from app import main
    monkeypatch.setattr(main, "DEFAULT_CHARACTER_PROFILE_PATH", tmp_path / "startup.json")
    (tmp_path / "invalid.json").write_text('{"character_id":"test"}', encoding="utf-8")
    profiles, errors = main._character_catalogue(make_profile(voice_enabled=False))
    assert profiles == () and errors


def test_display_history_pages_all_turns_and_keeps_context_bound_to_recent_pairs(startup_product):
    env = startup_product()
    main = create_main(env)
    env.window.message_input.setText("synthetic seed")
    env.window.send_current_message()
    wait_for(lambda: rows(env) and rows(env)[0][1] == "SUCCEEDED"
             and not env.p.adapter.observe_shutdown().progress_pending)
    env.close.request_close()
    wait_for(lambda: bool(env.quit_calls))
    # Fixture-only closed-store data: 105 canonical successful Turns exercise
    # display pagination without executing 105 LLM calls or mutating live SQL.
    from app.services.conversation_store import _TURN_COLUMNS
    with sqlite3.connect(env.store.storage_location) as db:
        template = list(db.execute(f"SELECT {_TURN_COLUMNS} FROM turns").fetchone())
        db.execute("DELETE FROM turns")
        for seq in range(1, 106):
            body = template.copy()
            body[0], body[2], body[10] = f"{seq:032x}", seq, f"{1000 + seq:032x}"
            body[4], body[6] = f"synthetic user {seq}", f"synthetic assistant {seq}"
            body[5], body[7] = len(body[4].encode()), len(body[6].encode())
            db.execute("INSERT INTO turns VALUES (" + ",".join("?" for _ in body) + ")", body)
        db.execute("UPDATE conversations SET next_turn_seq=106, revision=211")
    resumed = startup_product(directory=env.directory)
    resumed.s.select_character(resumed.s.profiles["test"])
    wait_for(lambda: resumed.s.sending_ready)
    assert resumed.s._navigation.history.has_older
    assert [turn.turn.turn_seq for turn in resumed.s._navigation.history.turns] == list(range(6, 106))
    resumed.s.load_older_history()
    wait_for(lambda: resumed.s.sending_ready)
    assert not resumed.s._navigation.history.has_older
    assert [turn.turn.turn_seq for turn in resumed.s._navigation.history.turns] == list(range(1, 6))
    text = resumed.window.history_edit.toPlainText()
    assert text.index("synthetic user 1\n") < text.index("synthetic user 6\n") < text.index("synthetic user 105\n")
    assert not resumed.provider.calls
    resumed.window.message_input.setText("synthetic continuation")
    resumed.window.send_current_message()
    wait_for(lambda: bool(resumed.provider.calls) and not resumed.p.adapter.observe_shutdown().progress_pending)
    snapshot = resumed.provider.calls[0]
    assert snapshot.conversation_id == main and len(snapshot.historical_pairs) == 12
    assert [pair.turn_seq for pair in snapshot.historical_pairs] == list(range(94, 106))


def test_history_render_return_loss_has_explicit_retry_and_no_duplicate(startup_product, monkeypatch):
    env = startup_product()
    create_main(env)
    env.window.message_input.setText("synthetic saved history")
    env.window.send_current_message()
    wait_for(lambda: rows(env) and rows(env)[0][1] == "SUCCEEDED"
             and not env.p.adapter.observe_shutdown().progress_pending)
    env.s.home()
    original = env.window.chat_panel.apply_saved_history
    failed = []
    def lost(selection, page, display):
        result = original(selection, page, display)
        if not failed:
            failed.append(True)
            raise RuntimeError("synthetic render return loss")
        return result
    monkeypatch.setattr(env.window.chat_panel, "apply_saved_history", lost)
    env.s.select_character(env.s.profiles["test"])
    wait_for(lambda: env.s.page == "error")
    assert not env.s.sending_ready
    nav = env.s._navigation
    env.s.retry_history(nav)
    wait_for(lambda: env.s.sending_ready)
    assert env.window.history_edit.toPlainText().count("synthetic saved history") == 1
    assert len(env.provider.calls) == 1


def test_unknown_create_never_retries_write_and_can_reopen_after_restart(startup_product, monkeypatch):
    from app.services import conversation_store as storage
    real_connect = sqlite3.connect
    active, commits = [], []
    class FaultConnection(sqlite3.Connection):
        def commit(self):
            if active and not commits:
                commits.append(True)
                super().commit()
                raise sqlite3.OperationalError("synthetic commit acknowledgement loss")
            return super().commit()
    monkeypatch.setattr(storage.sqlite3, "connect", lambda *args, **kwargs:
        real_connect(*args, factory=FaultConnection, **kwargs))
    env = startup_product()
    env.s.select_character(env.s.profiles["test"])
    wait_for(lambda: env.s.page == "create_main")
    active.append(True)
    env.s.create_main()
    wait_for(lambda: env.s.page == "error" and not env.s._jobs)
    ref = env.s.settings.main_for(env.store.store_id, "test")
    assert env.store.phase is StoragePhase.FAILED and not env.provider.calls
    env.s.create_main()
    assert commits == [True]
    env.close.request_close()
    wait_for(lambda: bool(env.quit_calls))
    resumed = startup_product(directory=env.directory)
    resumed.s.select_character(resumed.s.profiles["test"])
    wait_for(lambda: resumed.s.sending_ready)
    assert resumed.p.binding.selection.conversation.conversation_id == ref.conversation_id
    assert rows(resumed, "SELECT count(*) FROM conversations") == [(1,)] and commits == [True]


@pytest.mark.parametrize("destination", [StartupDestination.LAST_CHARACTER_MAIN, StartupDestination.LAST_CONVERSATION])
def test_missing_last_destination_has_safe_selection_and_no_create(startup_product, destination):
    env = startup_product()
    env.s.set_destination(destination)
    wait_for(lambda: not env.s._jobs)
    env.close.request_close()
    wait_for(lambda: bool(env.quit_calls))
    resumed = startup_product(directory=env.directory)
    assert resumed.s.page == "characters" and resumed.p.binding.selection is None
    assert rows(resumed, "SELECT count(*) FROM conversations") == [(0,)]


def test_cleanup_callback_navigation_reentry_keeps_newest_choice(startup_product, monkeypatch):
    env = startup_product()
    main = create_main(env)
    original = env.p.bridge.selection_changed
    fired = []
    def reenter(*args, **kwargs):
        result = original(*args, **kwargs)
        if not fired:
            fired.append(True)
            env.s.select_character(env.s.profiles["test"])
        return result
    monkeypatch.setattr(env.p.bridge, "selection_changed", reenter)
    env.s.home()
    wait_for(lambda: env.s.sending_ready)
    assert env.s.page == "chat" and env.p.binding.selection.conversation.conversation_id == main
