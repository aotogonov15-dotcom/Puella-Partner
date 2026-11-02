"""A5/A7/A8/A10 storage behavior using only isolated synthetic S1 sandboxes."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from app.s1.model import InitialWrite, StoreProblem, TerminalWrite, digest, identifier, now_us
from app.s1.storage import Sandbox, StorageWorker, Store
from app.services import conversation_schema_v2 as schema
from app.services import conversation_store as legacy
from app.services.store_exclusive import ExclusiveOwner, OwnershipError


pytestmark = pytest.mark.skipif(os.name != 'nt', reason='S1 uses Windows ownership')


@pytest.fixture
def store(tmp_path):
    target = Sandbox.prepare(tmp_path / 'synthetic-sandbox', create=True)
    value = Store(target)
    value.open()
    try:
        yield value
    finally:
        value.hook = lambda *_: None
        assert value.close()


def initial(store, *, text='合成テキスト😀\n二行目'):
    snapshot = store.snapshot()
    conversation = next(c for c in snapshot.conversations if c.id == snapshot.selected)
    return InitialWrite(store.target.store_id, conversation.id, conversation.character_id,
                        identifier(), conversation.next_seq, text, now_us(),
                        digest('synthetic-persona'), digest(('synthetic-context', text)))


def terminal(command):
    return TerminalWrite(command, identifier(), 'SUCCEEDED', '合成応答😀\n二行目', None,
                         max(now_us(), command.accepted_at))


def operation(store, kind):
    command = initial(store)
    if kind == 'terminal':
        assert store.write(command).outcome == 'committed'
        return terminal(command)
    return command


def counts(store):
    return (store.connection.execute('SELECT count(*) FROM turns').fetchone(),
            store.connection.execute('SELECT revision, next_turn_seq FROM conversations ORDER BY conversation_id').fetchall())


@pytest.mark.parametrize('kind', ['initial', 'terminal'])
def test_a5_after_commit_exception_is_exactly_reconciled_without_duplicate(store, kind):
    command = operation(store, kind)
    raised = []
    def hook(stage, received, _db):
        if stage == 'after_commit' and received == command and not raised:
            raised.append(stage)
            raise OSError('synthetic-lost-commit-result')
    store.hook = hook
    assert store.write(command).outcome == 'committed'
    assert raised == ['after_commit']
    assert store.unsettled is None
    before = counts(store)
    assert store.write(command).outcome == 'committed'
    assert counts(store) == before
    turns = store.snapshot().turns
    assert len(turns) == 1
    assert turns[0].user == (command.initial.user if kind == 'terminal' else command.user)
    assert turns[0].status == ('SUCCEEDED' if kind == 'terminal' else 'PENDING')
    if kind == 'terminal':
        assert turns[0].assistant == command.text


@pytest.mark.parametrize('kind', ['initial', 'terminal'])
def test_a5_before_commit_exception_proves_absence_and_retry_saves_once(store, kind):
    command = operation(store, kind)
    raised = []
    def hook(stage, received, _db):
        if stage == 'before_commit' and received == command and not raised:
            raised.append(stage)
            raise OSError('synthetic-uncommitted-write')
    store.hook = hook
    assert store.write(command).outcome == 'absent'
    assert store.unsettled is None
    assert len(store.snapshot().turns) == (1 if kind == 'terminal' else 0)
    assert store.write(command).outcome == 'committed'
    before = counts(store)
    assert store.write(command).outcome == 'committed'
    assert counts(store) == before


@pytest.mark.parametrize('kind', ['initial', 'terminal'])
@pytest.mark.parametrize('commit_happened', [False, True])
def test_a5_unfenced_write_stays_pending_until_original_connection_is_settled(store, kind, commit_happened):
    command = operation(store, kind)
    fault_stage = 'after_commit' if commit_happened else 'before_commit'
    fault = {'injected': False, 'fence_blocked': True}
    inspections = []
    original_inspect = store.inspect
    def observe_inspect(received):
        inspections.append(received)
        return original_inspect(received)
    store.inspect = observe_inspect
    def hook(stage, received, _db):
        if stage == fault_stage and received == command and not fault['injected']:
            fault['injected'] = True
            raise OSError('synthetic-uncertain-write')
        if stage == 'before_fence' and fault['fence_blocked']:
            raise OSError('synthetic-fence-unconfirmed')
    store.hook = hook
    assert store.write(command).outcome == 'pending'
    observed = len(inspections)
    assert store.reconcile(command).outcome == 'pending'
    assert len(inspections) == observed  # no inspection before physical fencing
    assert store.reconcile(replace(command)).outcome == 'pending'
    different = replace(command, op_id=identifier()) if kind == 'terminal' else replace(command, turn_id=identifier())
    assert store.reconcile(different).code == 'different_operation'
    with pytest.raises(StoreProblem):
        store.snapshot()
    with pytest.raises(StoreProblem):
        store.write(command)
    fault['fence_blocked'] = False
    assert store.reconcile(command).outcome == ('committed' if commit_happened else 'absent')
    assert store.unsettled is None
    if not commit_happened:
        assert store.write(command).outcome == 'committed'
    before = counts(store)
    assert store.write(command).outcome == 'committed'
    assert counts(store) == before


@pytest.mark.parametrize('field', ['store_id', 'conversation_id', 'character_id', 'turn_id',
                                   'seq', 'user', 'accepted_at', 'persona_hash', 'context_hash'])
def test_a5_initial_identity_mismatch_is_conflict(store, field):
    command = initial(store)
    assert store.write(command).outcome == 'committed'
    changed = command.seq + 1 if field == 'seq' else command.accepted_at + 1 if field == 'accepted_at' else identifier()
    if field in ('persona_hash', 'context_hash'):
        changed = digest('different-synthetic-value')
    mismatch = replace(command, **{field: changed})
    assert store.inspect(mismatch).outcome == 'conflict'
    before = counts(store)
    assert store.write(mismatch).outcome == 'conflict'
    assert counts(store) == before


@pytest.mark.parametrize('field', ['op_id', 'status', 'text', 'reason', 'terminal_at'])
def test_a5_terminal_identity_mismatch_is_conflict(store, field):
    command = initial(store)
    assert store.write(command).outcome == 'committed'
    complete = terminal(command)
    assert store.write(complete).outcome == 'committed'
    changed = {'op_id': identifier(), 'status': 'FAILED', 'text': 'different-synthetic-answer',
               'reason': 'provider_error', 'terminal_at': complete.terminal_at + 1}[field]
    mismatch = replace(complete, **{field: changed})
    before = counts(store)
    assert store.inspect(mismatch).outcome == 'conflict'
    assert store.write(mismatch).outcome == 'conflict'
    assert counts(store) == before


@pytest.mark.parametrize('legacy_contender', [False, True])
def test_a7_worker_close_failure_keeps_connection_and_mutex_until_retried(tmp_path, legacy_contender):
    target = Sandbox.prepare(tmp_path / 'close-sandbox', create=True)
    fault = {'block_close': True}
    def hook(stage, _command, _db):
        if stage == 'before_close' and fault['block_close']:
            raise OSError('synthetic-close-unconfirmed')
    worker = StorageWorker(target, hook=hook)
    contender = (legacy._ExclusiveOwner(legacy._resolve_target(target.root / 'PuellaPartner'))
                 if legacy_contender else ExclusiveOwner(target.database))
    expected_error = legacy._AdmissionFailure if legacy_contender else OwnershipError
    try:
        worker.startup.result(10)
        assert worker.submit('close').result(10) is False
        assert worker._store.connection is not None
        assert not worker.physically_closed
        assert contender.key == worker._store.owner.key, (contender.key, worker._store.owner.key)
        with pytest.raises(expected_error):
            contender.acquire()
        with pytest.raises(StoreProblem):
            worker.submit('snapshot').result(5)
        fault['block_close'] = False
        assert worker.submit('close').result(10) is True
        worker._thread.join(5)
        assert worker.physically_closed
        contender.acquire()
        contender.check()
        contender.release()
    finally:
        fault['block_close'] = False
        if not worker.physically_closed:
            worker.submit('close').result(10)
            worker._thread.join(5)
        contender.release()


def test_a8_hot_journal_recovery_preserves_completed_history_and_interrupts_pending(tmp_path):
    root = tmp_path / 'crash-sandbox'
    child = subprocess.run([sys.executable, str(Path(__file__).with_name('s1_storage_probe.py')), str(root)],
                           cwd=Path(__file__).resolve().parents[1], capture_output=True,
                           text=True, timeout=20)
    assert child.returncode == 29, child.stderr + child.stdout
    report = json.loads(child.stdout)
    assert report['hot_journal'] and report['journal_bytes'] > 512
    target = Sandbox.prepare(root)
    journal = Path(str(target.database) + '-journal')
    assert journal.exists() and journal.read_bytes()[:8] == bytes.fromhex('d9d505f920a163d7')
    recovered = Store(target)
    try:
        snapshot = recovered.open()
        assert [(t.status, t.user, t.assistant) for t in snapshot.turns] == [
            ('SUCCEEDED', 'synthetic-completed-user', 'synthetic-completed-answer'),
            ('INTERRUPTED', 'synthetic-pending-user', None)]
        assert not journal.exists()
        assert recovered.connection.execute("SELECT count(*) FROM conversations WHERE title LIKE 'synthetic-uncommitted-%'").fetchone() == (0,)
        assert recovered.connection.execute("SELECT count(*) FROM turns WHERE status='PENDING'").fetchone() == (0,)
        assert recovered.connection.execute("SELECT reason_code FROM turns WHERE status='INTERRUPTED'").fetchone() == ('unclean_exit',)
        schema.verify(recovered.connection, target.store_id)
    finally:
        assert recovered.close()


@pytest.mark.parametrize('kind', ['corrupt', 'unknown_schema', 'unknown_wal', 'unknown_version', 'missing'])
def test_a8_bad_or_missing_database_is_rejected_without_replacement(tmp_path, kind):
    root = tmp_path / 'invalid-sandbox'
    fresh = Sandbox.prepare(root, create=True)
    if kind in ('corrupt', 'unknown_version'):
        original = Store(fresh)
        original.open()
        assert original.close()
        if kind == 'corrupt':
            body = fresh.database.read_bytes()
            fresh.database.write_bytes(b'not-a-sqlite-db!!' + body[16:])
        else:
            with sqlite3.connect(fresh.database) as db:
                db.execute('PRAGMA user_version=99')
    elif kind != 'missing':
        fresh.database.parent.mkdir(parents=True)
        with sqlite3.connect(fresh.database) as db:
            if kind == 'unknown_wal':
                assert db.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
            db.execute('CREATE TABLE unknown_data (value TEXT)')
            db.execute("INSERT INTO unknown_data VALUES ('synthetic-preserved-value')")
    before = fresh.database.read_bytes() if fresh.database.exists() else None
    marker_before = (root / 's1-sandbox.json').read_bytes()
    opened = Store(Sandbox.prepare(root))
    try:
        with pytest.raises(Exception):
            opened.open()
    finally:
        assert opened.close()
    assert (fresh.database.read_bytes() if fresh.database.exists() else None) == before
    assert (root / 's1-sandbox.json').read_bytes() == marker_before


def test_a10_unidentified_existing_root_is_not_adopted_or_changed(tmp_path):
    root = tmp_path / 'unidentified-existing'
    root.mkdir()
    protected = root / 'synthetic-existing-data.bin'
    protected.write_bytes(b'synthetic-preserved-data')
    with pytest.raises(FileExistsError):
        Sandbox.prepare(root, create=True)
    with pytest.raises(StoreProblem):
        Sandbox.prepare(root)
    assert sorted(p.name for p in root.iterdir()) == [protected.name]
    assert protected.read_bytes() == b'synthetic-preserved-data'


def test_a10_old_backup_and_emergency_dummy_artifacts_are_preserved(tmp_path):
    root = tmp_path / 'legacy-artifact-sandbox'
    fresh = Sandbox.prepare(root, create=True)
    original = Store(fresh)
    original.open()
    assert original.close()
    paths = [root / 'legacy-backup.sqlite3',
             root / '.PuellaPartner.conversations.intent.v1',
             fresh.database.parent / 'recovery' / 'legacy-emergency.record',
             fresh.database.parent / 'maintenance' / 'legacy-backup.sqlite3']
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'synthetic-old-artifact-preserve')
    before = {path: path.read_bytes() for path in paths}
    reopened = Store(Sandbox.prepare(root))
    try:
        assert reopened.open().conversations
        assert all(path.read_bytes() == body for path, body in before.items())
    finally:
        assert reopened.close()
    assert all(path.read_bytes() == body for path, body in before.items())


@pytest.mark.parametrize('kind', ['initial', 'terminal'])
def test_a5_uncertain_commit_with_mismatched_persisted_operation_is_conflict(store, kind):
    command = operation(store, kind)
    injected = []
    different_op = identifier()
    def hook(stage, received, db):
        if stage == 'before_commit' and received == command and not injected:
            injected.append('mismatch')
            if kind == 'initial':
                db.execute('UPDATE turns SET persona_sha256=? WHERE turn_id=?',
                           (digest('synthetic-wrong-persona'), command.turn_id))
            else:
                # Inject a different valid operation after undoing the requested
                # mutation. The production verifier/constraints remain intact.
                db.rollback()
                db.execute('BEGIN IMMEDIATE')
                db.execute("UPDATE turns SET status='SUCCEEDED', assistant_text=?, assistant_utf8_bytes=?, terminal_at_us=?, terminal_op_id=? WHERE turn_id=? AND status='PENDING'",
                           (command.text, len(command.text.encode()), command.terminal_at,
                            different_op, command.initial.turn_id))
                db.execute('UPDATE conversations SET revision=revision+1, updated_at_us=max(updated_at_us, ?) WHERE conversation_id=?',
                           (command.terminal_at, command.initial.conversation_id))
        elif stage == 'after_commit' and received == command:
            raise OSError('synthetic-lost-mismatched-commit-result')
    store.hook = hook
    assert store.write(command).outcome == 'conflict'
    assert injected == ['mismatch'] and store.unsettled is None
    schema.verify(store.connection, store.target.store_id)
    before = counts(store)
    assert store.write(command).outcome == 'conflict'
    assert counts(store) == before


def test_context_keeps_recent_success_outside_display_window(store):
    first = initial(store, text='synthetic-success-before-many-cancellations')
    assert store.write(first).outcome == 'committed'
    completed = terminal(first)
    assert store.write(completed).outcome == 'committed'
    for sequence in range(2, 103):
        command = replace(first, turn_id=identifier(), seq=sequence,
                          user='synthetic-cancelled-' + str(sequence), accepted_at=now_us())
        assert store.write(command).outcome == 'committed'
        cancelled = TerminalWrite(command, identifier(), 'CANCELLED', None, 'user_cancelled',
                                  max(now_us(), command.accepted_at))
        assert store.write(cancelled).outcome == 'committed'
    snapshot = store.snapshot()
    assert len(snapshot.turns) == 100
    assert first.turn_id not in {turn.id for turn in snapshot.turns}
    assert snapshot.history == ((first.user, completed.text),)
