"""ADR-0007: synthetic historical payloads, real owner threads and SQLite."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.models.conversation import ConversationId, TurnId, TurnState
from app.models.conversation_create import CreateConversationCommand
from app.models.conversation_initial import InitialTurnCommand
from app.models.conversation_terminal import TerminalTurnCommand
from app.models.recovery import RecoveryAction as A, StartupFailure
from app.services.conversation_store import ConversationStore, StoragePhase
from app.services.emergency_backup import command_value
from app.services.emergency_files import EmergencyFiles
from app.services.emergency_disposition import publish_disposition, state_records, state_key, prune, RETENTION_US
from app.services.recovery_workflow import operate
from app.services.turn_persistence import TurnPersistenceOwner
from test_persistent_startup import startup_product, wait_for
from test_product_composition import product, select, send
from test_persistence_chat_execution import Provider


CID = ConversationId("a" * 32)
TID = TurnId("b" * 32)


@pytest.fixture
def backend(tmp_path):
    root = tmp_path / "PuellaPartner"
    store = ConversationStore(app_root=root)
    assert store.start().result(10).ready
    store.create_conversation(CreateConversationCommand(store.store_id, CID, "test", 100)).future.result(10)
    core = TurnPersistenceOwner(store)
    files = EmergencyFiles(store.emergency_location)
    session = uuid4().hex
    backup = SimpleNamespace(_files_root=files.root, product=SimpleNamespace(core=core), session=uuid4().hex)
    initial = InitialTurnCommand(store.store_id, CID, "test", TID, 101, " synthetic\n本文 ",
        len(" synthetic\n本文 ".encode()), "recent-pairs-v1", "1" * 64)
    terminal = TerminalTurnCommand(store.store_id, CID, "test", TID, "c" * 32,
        TurnState.SUCCEEDED, 200, None, " exact\r\n応答 ", len(" exact\r\n応答 ".encode()), "2" * 64)
    entry = dict(key=f"turn:{TID.value}", kind="turn", target=dict(store=store.store_id,
        character="test", conversation=CID.value), request=dict(session=uuid4().hex, ticket=uuid4().hex,
        turn=TID.value, request_id="historical-request"), user=initial.user_text,
        assistant=terminal.assistant_text, initial=command_value(initial), terminal=command_value(terminal), state="FAILED")
    env = SimpleNamespace(root=root, store=store, core=core, files=files, session=session,
        backup=backup, initial=initial, terminal=terminal, entry=entry, owners=[store])
    def initial_write():
        sub = store.write_initial_turn(initial)
        result = sub.future.result(10)
        store.collect_initial_history_input(sub.attempt_id)
        env.entry["order"] = dict(store.original_order_evidence(sub.attempt_id), materialization="CONFIRMED")
        return result
    env.initial_write = initial_write
    yield env
    for owner in env.owners:
        owner.close()


def snapshot(env):
    with sqlite3.connect(env.store.storage_location) as db:
        return (db.execute("SELECT * FROM conversations").fetchall(), db.execute("SELECT * FROM turns").fetchall())


def publish(env, entry=None, revision=1):
    entry = deepcopy(env.entry if entry is None else entry)
    path = env.files.publish(env.session, revision, [entry])
    return [(str(path), entry)]


def run(env, refs, action, **kwargs):
    outcomes = operate(env.backup, refs, action, **kwargs)
    for record, result, confirmed, state in outcomes:
        assert env.core.finish_recovery(record, disposition_confirmed=confirmed)
    return [(r.code, c, s) for _, r, c, s in outcomes]


def restart(env, *, new_application=True):
    env.store.close()
    store = ConversationStore(app_root=env.root)
    env.owners.append(store)
    result = store.start_recovery(env.store.store_id).result(10)
    assert store.store_id == env.store.store_id
    env.store = store
    env.core = TurnPersistenceOwner(store)
    env.backup.product.core = env.core
    if new_application:
        env.backup.session = uuid4().hex
    return result


def test_pending_restore_exact_original_id_order_and_idempotent_restart(backend):
    env = backend
    env.initial_write()
    before = snapshot(env)
    refs = publish(env)
    assert run(env, refs, A.CHECK) == [("PENDING", True, "NEEDS_REVIEW")]
    assert snapshot(env) == before
    assert run(env, refs, A.RESTORE) == [("RESTORED", True, "RESTORED")]
    restored = snapshot(env)
    row = restored[1][0]
    assert row[:6] == (TID.value, CID.value, 1, "SUCCEEDED", env.initial.user_text, env.initial.user_utf8_bytes)
    assert row[6:8] == (env.terminal.assistant_text, env.terminal.assistant_utf8_bytes)
    assert row[9:12] == (200, env.terminal.terminal_op_id, None)
    restart(env)
    assert run(env, refs, A.RESTORE) == [("DB_ALREADY_SAVED", True, "RESTORED")]
    assert snapshot(env) == restored


@pytest.mark.parametrize("state,reason", [(TurnState.SUCCEEDED, None), (TurnState.FAILED, "provider_error")])
def test_existing_exact_terminal_is_confirmed_without_any_db_change(backend, state, reason):
    env = backend
    env.initial_write()
    if state is TurnState.FAILED:
        env.terminal = TerminalTurnCommand(env.store.store_id, CID, "test", TID, "c" * 32,
            state, 200, reason, None, None, "2" * 64)
        env.entry.update(terminal=command_value(env.terminal), assistant=None)
    env.store.write_terminal_turn(env.terminal).future.result(10)
    before = snapshot(env)
    assert run(env, publish(env), A.RESTORE) == [("DB_ALREADY_SAVED", True, "DB_ALREADY_SAVED")]
    assert snapshot(env) == before


@pytest.mark.parametrize("proof", [None, "UNCONFIRMED", "CONFIRMED", "PROVEN_NONCOMMIT"])
def test_absent_requires_v2_noncommit_and_frozen_preprovider_terminal(backend, proof):
    env = backend
    env.terminal = TerminalTurnCommand(env.store.store_id, CID, "test", TID, "c" * 32,
        TurnState.REJECTED, 200, "initial_save_failed", None, None, None)
    env.entry.update(terminal=command_value(env.terminal), assistant=None)
    if proof is not None:
        env.entry["order"] = dict(revision=1, next_seq=1, prior_id=None, prior_seq=0,
            prefix_sha256=sha256(b"").hexdigest(), materialization=proof)
    refs = publish(env)
    before = snapshot(env)
    outcome = run(env, refs, A.RESTORE)
    if proof == "PROVEN_NONCOMMIT":
        assert outcome == [("RESTORED", True, "RESTORED")]
        assert snapshot(env)[1][0][:4] == (TID.value, CID.value, 1, "REJECTED")
    else:
        assert outcome == [("NEEDS_REVIEW", True, "NEEDS_REVIEW")]
        assert snapshot(env) == before


@pytest.mark.parametrize("drift", ["revision", "next_seq", "prefix", "provider"])
def test_v2_absence_order_or_provider_drift_never_inserts(backend, drift):
    env = backend
    env.entry["order"] = dict(revision=1, next_seq=1, prior_id=None, prior_seq=0,
        prefix_sha256=sha256(b"").hexdigest(), materialization="PROVEN_NONCOMMIT")
    if drift != "provider":
        env.terminal = TerminalTurnCommand(env.store.store_id, CID, "test", TID, "c" * 32,
            TurnState.CANCELLED, 200, "user_cancelled", None, None, None)
        env.entry.update(terminal=command_value(env.terminal), assistant=None)
    if drift in ("revision", "next_seq"):
        env.entry["order"][drift] += 1
    elif drift == "prefix":
        env.entry["order"]["prefix_sha256"] = "f" * 64
    before = snapshot(env)
    assert run(env, publish(env), A.RESTORE)[0][0] == "NEEDS_REVIEW"
    assert snapshot(env) == before


def test_disposition_failure_after_commit_retains_canonical_then_confirms_without_rewrite(backend, monkeypatch):
    from app.services import recovery_workflow as workflow
    env = backend
    env.initial_write()
    refs = publish(env)
    monkeypatch.setattr(workflow, "EmergencyFiles", lambda root: env.files)
    attempts = []
    def fail(event):
        if event == "before_disposition_publish":
            attempts.append(event)
            if len(attempts) == 2: raise OSError("synthetic full")
    env.files.hook = fail
    with pytest.raises(OSError):
        operate(env.backup, refs, A.RESTORE)
    committed = snapshot(env)
    assert committed[1][0][3] == "SUCCEEDED"
    assert env.core.observe().unresolved_logical_tickets == 1
    assert next(iter(state_records(env.files).values()))["state"] == "RESTORE_PENDING"
    env.files.hook = lambda _: None
    assert run(env, refs, A.RESTORE) == [("RESTORED", True, "RESTORED")]
    assert snapshot(env) == committed


def test_pending_abandon_is_durable_and_interrupts_only_next_session(backend):
    env = backend
    env.initial_write()
    refs = publish(env)
    pending = snapshot(env)
    assert run(env, refs, A.ABANDON) == [("ABANDON_AUTHORIZED", True, "ABANDON_AUTHORIZED")]
    state = next(iter(state_records(env.files).values()))
    interrupted = state["interruption"]
    assert env.store.phase is StoragePhase.RECOVERY and snapshot(env) == pending
    restart(env, new_application=False)
    assert run(env, refs, A.CHECK, automatic=True) == [("PENDING", True, "ABANDON_AUTHORIZED")]
    assert snapshot(env) == pending
    restart(env)
    assert run(env, refs, A.CHECK, automatic=True) == [("ABANDONED", True, "ABANDONED")]
    final = snapshot(env)
    assert final[1][0][3] == "INTERRUPTED"
    assert final[1][0][9:12] == (interrupted["terminal_at_us"], interrupted["terminal_op_id"], "unclean_exit")
    restart(env)
    assert run(env, refs, A.CHECK, automatic=True) == [("ABANDONED", True, "ABANDONED")]
    assert snapshot(env) == final


def test_unknown_absence_abandon_is_review_not_nonmaterialization(backend):
    env = backend
    env.entry["state"] = "UNKNOWN"
    assert run(env, publish(env), A.ABANDON) == [("NEEDS_REVIEW", True, "NEEDS_REVIEW")]
    assert not snapshot(env)[1]


def test_quota_and_retention_require_full_resolution_dead_publisher_and_thirty_days(backend, monkeypatch):
    import app.services.emergency_disposition as disposition
    env = backend
    env.initial_write()
    refs = publish(env)
    run(env, refs, A.RESTORE)
    state = next(iter(state_records(env.files).values()))
    path = env.files.root / state["source"]
    now = state["resolved_at_us"]
    assert prune(env.files, current_session=uuid4().hex, confirm=lambda *args: True, now_us=now+RETENTION_US) == ()
    monkeypatch.setattr(disposition, "publisher_identity", lambda pid: None)
    assert prune(env.files, current_session=uuid4().hex, confirm=lambda *args: True, now_us=now+RETENTION_US-1) == ()
    assert path.exists()
    assert prune(env.files, current_session=uuid4().hex, confirm=lambda *args: False, now_us=now+RETENTION_US) == ()
    assert prune(env.files, current_session=uuid4().hex, confirm=lambda *args: True, now_us=now+RETENTION_US) == (path.name,)
    assert not path.exists() and state_records(env.files)


def test_appclose_rejects_new_recovery(backend):
    env = backend
    env.core.latch_shutdown()
    with pytest.raises(Exception):
        env.core.prepare_recovery(A.RESTORE, env.entry)


def test_startup_pending_default_closed_but_typed_recovery_session_available(backend):
    env = backend
    env.initial_write()
    env.store.close()
    normal = ConversationStore(app_root=env.root)
    env.owners.append(normal)
    result = normal.start().result(10)
    assert result.failure is StartupFailure.RECOVERY_REQUIRED and not result.ready
    normal.close()
    result = restart(env)
    assert env.store.phase is StoragePhase.RECOVERY and not result.ready


def test_real_main_window_recovery_rebuilds_history_context_and_closes_qt_owners(backend, startup_product):
    env = backend
    env.initial_write()
    publish(env)
    env.store.close()
    ui = startup_product(directory=env.root.parent)
    emergency = ui.p.emergency
    wait_for(lambda: emergency._scan_complete and not emergency._worker and not emergency._jobs and not emergency._notification)
    assert not ui.s.sending_ready and not ui.provider.calls
    assert emergency.restore_recovery()
    wait_for(lambda: emergency.recovery_ready and ui.store.phase is StoragePhase.READY and not emergency._promoting)
    assert emergency.open_original()
    wait_for(lambda: ui.s.sending_ready)
    assert ui.p.binding.selection.conversation.conversation_id == CID
    assert env.initial.user_text in ui.window.history_edit.toPlainText()
    assert env.terminal.assistant_text.replace("\r\n", "\n") in ui.window.history_edit.toPlainText()
    assert any(message.text == env.terminal.assistant_text for message in ui.window.chat_panel._messages)
    ui.window.message_input.setText("synthetic next turn")
    ui.window.send_current_message()
    try:
        wait_for(lambda: len(ui.provider.calls) == 1 and not ui.p.adapter.observe_shutdown().progress_pending)
    except AssertionError:
        pytest.fail(str((len(ui.provider.calls), ui.s.page, ui.s.sending_ready, ui.p.admission.observe(), ui.p.core.observe(),
            emergency.recovery_ready, emergency.status, emergency._worker is not None, len(emergency._jobs), emergency._notification is not None)))
    context = ui.provider.calls[0]
    assert context.current_user_text == "synthetic next turn"
    assert context.historical_pairs[0].user_text == env.initial.user_text
    assert context.historical_pairs[0].assistant_text == env.terminal.assistant_text
    ui.close.request_close()
    wait_for(lambda: bool(ui.quit_calls))
    assert ui.quit_calls == [True] and ui.store.observe().physically_closed and ui.root.qt_disposed


def test_rescan_without_restart_reopens_gate_only_after_real_db_disposition_confirmation(backend, startup_product):
    env = backend
    env.initial_write()
    env.store.write_terminal_turn(env.terminal).future.result(10)
    env.store.close()
    ui = startup_product(directory=env.root.parent)
    emergency = ui.p.emergency
    wait_for(lambda: emergency.recovery_ready and emergency.settled)
    publish(env)
    assert emergency.rescan()
    assert not emergency.recovery_ready
    wait_for(lambda: emergency.recovery_ready and emergency.settled)
    assert emergency.recovery and state_records(env.files)
    assert not ui.provider.calls


@pytest.mark.parametrize("contender", ["RESTORE", "ABANDON", "prune"])
def test_isolated_process_restore_races_are_serial_and_never_replace_terminal(backend, contender):
    env = backend
    env.initial_write()
    publish(env)
    env.store.close()
    barrier = env.root.parent / "race-start"
    probe = Path(__file__).with_name("recovery_completion_probe.py")
    children = [subprocess.Popen([sys.executable, str(probe), mode, str(env.root.parent), str(barrier)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        for mode in ("RESTORE", contender)]
    barrier.touch()
    results = []
    for child in children:
        out, err = child.communicate(timeout=25)
        assert child.returncode == 0, (out, err)
        result = json.loads(out.strip().splitlines()[-1])
        assert result["closed"]
        results.append(result["codes"])
    after = snapshot(env)
    assert len(after[1]) == 1 and after[1][0][3] == "SUCCEEDED"
    assert after[1][0][6] == env.terminal.assistant_text and after[1][0][10] == env.terminal.terminal_op_id


@pytest.mark.parametrize("mutation,failure", [("version", StartupFailure.VERSION), ("schema", StartupFailure.SCHEMA),
    ("header", StartupFailure.CORRUPT), ("missing", StartupFailure.MISSING_DATABASE)])
def test_c1ax_typed_invalid_existing_database_never_bootstraps_replacement(backend, mutation, failure):
    env = backend
    env.store.close()
    path = env.store.storage_location
    if mutation in ("version", "schema"):
        with sqlite3.connect(path) as db:
            db.execute("PRAGMA user_version=2" if mutation == "version" else "CREATE TABLE unauthorized(x)")
    elif mutation == "header":
        path.write_bytes(b"synthetic corrupt database")
    else:
        path.unlink()  # only this synthetic test database
    before = path.read_bytes() if path.exists() else None
    owner = ConversationStore(app_root=env.root)
    env.owners.append(owner)
    result = owner.start(recovery=True).result(10)
    assert not result.ready and result.failure is failure
    owner.close()
    assert (path.read_bytes() if path.exists() else None) == before


def test_c1ax_live_exclusive_owner_is_typed_transient(backend):
    env = backend
    other = ConversationStore(app_root=env.root)
    env.owners.append(other)
    result = other.start(recovery=True).result(10)
    assert not result.ready and result.failure is StartupFailure.TRANSIENT


def test_prune_crash_progress_retains_unresolved_and_resumes_only_proven_session(backend, monkeypatch):
    import app.services.emergency_disposition as disposition
    env = backend
    env.initial_write()
    refs = publish(env)
    run(env, refs, A.RESTORE)
    second = publish(env, revision=2)
    run(env, second, A.CHECK)
    monkeypatch.setattr(disposition, "publisher_identity", lambda pid: None)
    def fail(event):
        if event == "after_prune_file": raise OSError("synthetic crash point")
    env.files.hook = fail
    with pytest.raises(OSError):
        prune(env.files, current_session=uuid4().hex, confirm=lambda *args: True, now_us=2**62)
    context = env.files.identity_context()
    assert context.observation.complete and len(context.records) == 1
    env.files.hook = lambda _: None
    removed = prune(env.files, current_session=uuid4().hex, confirm=lambda *args: True, now_us=2**62)
    assert len(removed) == 1 and not env.files.identity_context().records


def test_disposition_publication_return_loss_redrives_readback_without_db_retry(backend, monkeypatch):
    from app.services import recovery_workflow as workflow
    env = backend
    env.initial_write()
    refs = publish(env)
    monkeypatch.setattr(workflow, "EmergencyFiles", lambda _: env.files)
    calls = []
    def fail(event):
        if event == "after_disposition_publish":
            calls.append(event)
            if len(calls) == 2: raise OSError("synthetic return loss")
    env.files.hook = fail
    with pytest.raises(OSError): operate(env.backup, refs, A.RESTORE)
    committed = snapshot(env)
    assert next(iter(state_records(env.files).values()))["state"] == "DB_CONFIRMED"
    env.files.hook = lambda _: None
    assert run(env, refs, A.RESTORE)[0] == ("RESTORED", True, "RESTORED")
    assert snapshot(env) == committed


def test_real_editor_explicit_abandon_keeps_copy_and_allows_safe_close(product):
    ui = product()
    emergency = ui.p.emergency
    ui.window.message_input.setText("synthetic never submitted draft")
    wait_for(lambda: emergency.status == "saved" and emergency._live_source is not None)
    source = emergency.last_file
    assert emergency.abandon_recovery(confirmed=True)
    wait_for(lambda: not ui.window.message_input.text() and emergency.settled)
    assert source.exists() and not ui.provider.calls
    proof = state_records(EmergencyFiles(emergency._files_root))
    assert any(state["state"] == "ABANDONED" for state in proof.values())
    ui.close.request_close()
    wait_for(lambda: bool(ui.quit_calls))
    assert ui.quit_calls == [True]


def test_abandon_notification_loss_cannot_clear_newer_editor_value(product, monkeypatch):
    ui = product()
    emergency = ui.p.emergency
    ui.window.message_input.setText("synthetic old editor")
    wait_for(lambda: emergency.status == "saved" and emergency._live_source is not None)
    finish = ui.p.core.finish_recovery
    calls = []
    def lose(record, **kwargs):
        result = finish(record, **kwargs)
        if record.get("disposition", {}).get("state") == "ABANDONED" and not calls:
            calls.append(record)
            ui.window.message_input.setText("synthetic NEW editor")
            raise RuntimeError("synthetic notification return loss")
        return result
    monkeypatch.setattr(ui.p.core, "finish_recovery", lose)
    assert emergency.abandon_recovery(confirmed=True)
    wait_for(lambda: calls and emergency.settled)
    assert ui.window.message_input.text() == "synthetic NEW editor"
    assert not ui.provider.calls
    assert emergency.abandon_recovery(confirmed=True)
    wait_for(lambda: not ui.window.message_input.text() and emergency.settled)
    ui.close.request_close()
    wait_for(lambda: bool(ui.quit_calls))


def test_recovery_future_publication_loss_keeps_exact_result_and_does_not_redo_sql(backend, monkeypatch):
    from concurrent.futures import Future
    env = backend
    env.initial_write()
    refs = publish(env)
    original = Future.set_result
    lost = []
    def publish_lost(future, value):
        result = original(future, value)
        if getattr(value, "code", None) == "RESTORED" and not lost:
            lost.append(value)
            raise RuntimeError("synthetic publication return loss")
        return result
    monkeypatch.setattr(Future, "set_result", publish_lost)
    assert run(env, refs, A.RESTORE) == [("RESTORED", True, "RESTORED")]
    assert len(lost) == 1 and len(snapshot(env)[1]) == 1


def test_initial_partial_success_then_unknown_retains_pending_and_rechecks_after_session_return(backend):
    env = backend
    env.entry["order"] = dict(revision=1, next_seq=1, prior_id=None, prior_seq=0,
        prefix_sha256=sha256(b"").hexdigest(), materialization="PROVEN_NONCOMMIT")
    terminal = TerminalTurnCommand(env.store.store_id, CID, "test", TID, "c" * 32,
        TurnState.REJECTED, 200, "initial_save_failed", None, None, None)
    env.entry.update(terminal=command_value(terminal), assistant=None)
    refs = publish(env)
    def fail(event):
        if event == "after_recovery_initial": raise OSError("synthetic return loss")
    env.store._hook = fail
    assert run(env, refs, A.RESTORE) == [("UNKNOWN", True, "NEEDS_REVIEW")]
    pending = snapshot(env)
    assert pending[1][0][:4] == (TID.value, CID.value, 1, "PENDING")
    restart(env)
    assert run(env, refs, A.RESTORE) == [("RESTORED", True, "RESTORED")]
    assert len(snapshot(env)[1]) == 1 and snapshot(env)[1][0][3] == "REJECTED"


def test_commit_return_loss_is_unknown_until_fresh_db_match_without_second_write(backend, monkeypatch):
    from app.services import conversation_store as storage
    env = backend
    env.initial_write()
    refs = publish(env)
    env.store.close()
    connect = storage._connect
    lost = []
    class Connection:
        def __init__(self, inner): self.inner = inner
        def __getattr__(self, name): return getattr(self.inner, name)
        def commit(self):
            self.inner.commit()
            if not lost:
                lost.append(True)
                raise sqlite3.OperationalError("synthetic COMMIT return loss")
    monkeypatch.setattr(storage, "_connect", lambda *args, **kwargs: Connection(connect(*args, **kwargs)))
    restart(env)
    assert run(env, refs, A.RESTORE) == [("UNKNOWN", True, "NEEDS_REVIEW")]
    committed = snapshot(env)
    assert committed[1][0][3] == "SUCCEEDED"
    monkeypatch.setattr(storage, "_connect", connect)
    restart(env)
    assert run(env, refs, A.RESTORE) == [("DB_ALREADY_SAVED", True, "DB_ALREADY_SAVED")]
    assert snapshot(env) == committed


def test_reserved_disposition_quota_failure_happens_before_any_recovery_db_effect(backend, monkeypatch):
    import app.services.emergency_disposition as disposition
    env = backend
    env.initial_write()
    refs = publish(env)
    before = snapshot(env)
    monkeypatch.setattr(disposition, "STATE_QUOTA", 65536)
    with pytest.raises(OSError): operate(env.backup, refs, A.RESTORE)
    assert snapshot(env) == before and not env.core.observe().unresolved_logical_tickets


@pytest.mark.parametrize("return_loss", [False, True])
def test_real_c1ax_transient_retry_waits_old_settings_and_store_before_new_session(backend, startup_product, monkeypatch, return_loss):
    import errno
    env = backend
    env.store.close()
    def fail(event):
        if event == "after_existing_verification": raise OSError(errno.EIO, "synthetic transient")
    ui = startup_product(directory=env.root.parent, hook=fail)
    original = ui.store
    settings = ui.s.settings_worker
    assert ui.s._start_result.failure is StartupFailure.TRANSIENT
    adopted = []
    if return_loss:
        replace = ui.p.replace_closed_store
        def lose(replacement):
            replace(replacement)
            if not adopted:
                adopted.append(replacement)
                raise RuntimeError("synthetic session handoff return loss")
        monkeypatch.setattr(ui.p, "replace_closed_store", lose)
    wait_for(lambda: ui.p.emergency.settled and not ui.s._jobs)
    assert ui.p.emergency.retry_storage()
    wait_for(lambda: ui.p.store is not original and ui.p.store.phase is StoragePhase.READY and not ui.s._jobs and ui.s.settings is not None)
    ui.store = ui.p.store  # fixture cleanup includes the adopted owner
    assert original.observe().physically_closed and settings.physically_closed
    assert ui.p.binding.store is ui.store and ui.p.core.preparation_store is ui.store and ui.s.store is ui.store
    assert ui.s.settings_worker.store is ui.store and not ui.provider.calls
    assert len(ui.p.core.storage_owners()) == 2
    if return_loss: assert adopted == [ui.store]
    ui.close.request_close()
    wait_for(lambda: bool(ui.quit_calls))
    assert ui.quit_calls == [True]


def test_isolated_dead_publisher_restore_and_actual_prune_race_keeps_db_exact(backend):
    env = backend
    env.initial_write()
    barrier = env.root.parent / "publisher-start"
    barrier.touch()
    source = env.root.parent / "synthetic-input.json"
    source.write_text(json.dumps(dict(session=env.session, revision=1, entries=[env.entry])), encoding="utf-8")
    probe = Path(__file__).with_name("recovery_completion_probe.py")
    child = subprocess.run([sys.executable, str(probe), "publish", str(env.root.parent), str(barrier)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
    assert child.returncode == 0, child.stderr
    path = env.files.root / json.loads(child.stdout.strip())["published"]
    run(env, [(str(path), env.entry)], A.RESTORE)
    expected = snapshot(env)
    env.store.close()
    children = [subprocess.Popen([sys.executable, str(probe), mode, str(env.root.parent), str(barrier)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace") for mode in ("RESTORE", "prune")]
    for contender in children:
        out, err = contender.communicate(timeout=25)
        assert contender.returncode == 0, (out, err)
        assert json.loads(out.strip().splitlines()[-1])["closed"]
    assert snapshot(env) == expected and not path.exists()


def test_live_proven_noncommit_abandon_uses_original_owner_evidence_without_order_guess(product, monkeypatch):
    from app.services import conversation_store as storage
    def fail(event):
        if event == "before_initial_insert": raise sqlite3.OperationalError("synthetic noncommit")
    ui = product(hook=fail)
    select(ui)
    intent = send(ui, "synthetic initial never committed")
    accepted = intent.receipt.accepted
    wait_for(lambda: accepted.execution is not None and accepted.execution.ticket is not None
        and not ui.p.core.observe().pending_physical_work)
    ui.p.core.stop_saving(accepted.execution.ticket)
    monkeypatch.setattr(ui.store, "original_order_evidence", lambda _: None)
    emergency = ui.p.emergency
    emergency.capture(urgent=True)
    wait_for(lambda: emergency.status == "saved" and emergency._live_source is not None
        and any(entry["kind"] == "turn" and entry["terminal"] is not None for entry in emergency._live_source[1]["entries"]))
    assert emergency.abandon_recovery(confirmed=True)
    wait_for(lambda: accepted.execution.retired and emergency.settled)
    assert not ui.provider.calls and not ui.p.core.retained_bodies()
    ui.close.request_close()
    wait_for(lambda: bool(ui.quit_calls))
    assert ui.quit_calls == [True]


def test_accepted_normal_promotion_cannot_reactivate_after_core_appclose_latch(backend):
    env = backend
    env.initial_write()
    env.store.write_terminal_turn(env.terminal).future.result(10)
    refs = publish(env)
    restart(env)
    entered, release = Event(), Event()
    def pause(event):
        if event == "before_recovery_promote":
            entered.set()
            assert release.wait(10)
    env.store._hook = pause
    path, entry = refs[0]
    run(env, refs, A.CHECK)
    with env.files.locked():
        record = env.core.prepare_recovery(A.OPEN_NORMAL, entry)
        env.core.seal_recovery(record, env.files, Path(path), entry)
        from app.services.recovery_workflow import inventory_certificate
        env.core.seal_recovery_inventory(record, env.files, env.backup.session, refs,
            inventory_certificate(env.files, env.backup.session, refs))
        env.core.submit_recovery(record)
        assert entered.wait(10)
        env.core.latch_shutdown()
        release.set()
        assert record["submission"].returned.wait(10)
        result = env.store.collect_recovery(record["submission"], record["token"])
        assert result.code == "ADMISSION_CLOSED" and env.store.phase is StoragePhase.RECOVERY
        assert env.core.finish_recovery(record, disposition_confirmed=True)


def test_db_and_disposition_confirmed_still_wait_for_original_provider_physical_return(product):
    entered, release = Event(), Event()
    terminal_entered, terminal_release = Event(), Event()
    def provider_pause():
        entered.set()
        assert release.wait(15)
    def sql_pause(event):
        if event == "before_terminal_update":
            terminal_entered.set()
            assert terminal_release.wait(15)
    ui = product(provider=Provider(hook=provider_pause), hook=sql_pause)
    try:
        select(ui)
        intent = send(ui, "synthetic stopped provider")
        accepted = intent.receipt.accepted
        wait_for(entered.is_set)
        ui.p.admission.cancel(accepted)
        wait_for(terminal_entered.is_set)
        emergency = ui.p.emergency
        emergency.capture(urgent=True)
        wait_for(lambda: emergency.status == "saved" and emergency._live_source is not None
            and any(e["kind"] == "turn" and e["terminal"] is not None for e in emergency._live_source[1]["entries"]))
        path = emergency.last_file
        saved = EmergencyFiles(emergency._files_root).read(path)
        terminal_release.set()
        wait_for(lambda: ui.p.core.inspect(accepted.execution.ticket).retired)
        emergency.recovery = ((path, saved),)
        assert emergency.restore_recovery()
        wait_for(lambda: emergency._dispositions_confirmed and emergency.settled)
        assert not emergency.recovery_ready and not accepted.execution.physical_returned
        assert len(ui.provider.calls) == 1
        release.set()
        wait_for(lambda: emergency.recovery_ready and accepted.execution.retired)
        ui.close.request_close()
        wait_for(lambda: bool(ui.quit_calls))
        assert ui.quit_calls == [True]
    finally:
        release.set()
        terminal_release.set()


def test_same_live_turn_and_accepted_input_alias_handoff_retire_once_without_false_mismatch(product):
    def fail(event):
        if event == "before_terminal_update": raise sqlite3.OperationalError("synthetic noncommit")
    ui = product(hook=fail)
    select(ui)
    intent = send(ui, "synthetic alias recovery")
    accepted = intent.receipt.accepted
    emergency = ui.p.emergency
    wait_for(lambda: emergency.status == "saved" and emergency._live_source is not None
        and any(e["kind"] == "turn" and e["terminal"] is not None for e in emergency._live_source[1]["entries"]))
    entry = next(e for e in emergency._live_source[1]["entries"] if e["kind"] == "turn")
    alias = dict(key=f"input:{intent.submission.submission_id}", kind="input", target=entry["target"],
        request=dict(submission=intent.submission.submission_id, revision=intent.submission.input_revision,
            request_id=accepted.request.request_id, accepted_at_us=accepted.accepted_at_us), user=entry["user"],
        assistant=None, initial=None, terminal=None, state="ACCEPTED_WAIT")
    files = EmergencyFiles(emergency._files_root)
    path = files.publish(emergency.session, emergency._revision+1000, [entry, alias])
    emergency.recovery = ((path, files.read(path)),)
    ui.store._hook = lambda _: None
    assert emergency.restore_recovery()
    wait_for(lambda: emergency.recovery_ready and emergency.settled and accepted.execution.retired)
    observed = ui.p.core.inspect(accepted.execution.ticket)
    assert observed.retired and observed.block is None and len(ui.provider.calls) == 1
    with sqlite3.connect(ui.store.storage_location) as db:
        assert db.execute("SELECT COUNT(*) FROM turns").fetchone() == (1,)
    ui.close.request_close()
    wait_for(lambda: bool(ui.quit_calls))
    assert ui.quit_calls == [True]
