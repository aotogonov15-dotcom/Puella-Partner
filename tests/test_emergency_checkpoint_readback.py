"""Own-checkpoint readback evidence follows the existing recovery Owner."""

from copy import deepcopy
from pathlib import Path
import subprocess
import sys
from threading import Event

import pytest

from app.services.emergency_files import EmergencyFiles, IdentityContextIncomplete, reconcile
from app.services.unsaved_data_ux import QFileDialog
from test_emergency_observed_issues import observed
from test_emergency_request_correspondence import correspondence, forge, child_scan
from test_emergency_recovery_handoff import draft, wait_for_backup
from test_product_composition import product, wait_for


def assert_invalidated(backup, issues):
    assert backup.status == 'failed' and backup.scan_issues == issues
    assert not backup.identity_observation.complete
    assert backup.identity_observation.conflicts == 0
    assert not backup._db_matches and not backup.recovery_ready
    assert backup.comparison_results == ()
    assert 'DB保存を確認' not in backup.recovery_label.text()
    assert '不完全' in backup.recovery_label.text()
    assert f'問題: {issues}件' in backup.recovery_label.text()


def export_original(env, entry, destination, monkeypatch, qapp):
    backup, ux = env.p.emergency, env.p.ux
    backup.inspect_recovery()
    ux._select_body(next(i for i, body in enumerate(ux._dialog_bodies) if body.text == entry['user']))
    assert ux._displayed_body.text == entry['user']
    ux.copy_displayed()
    assert qapp.clipboard().text() == entry['user']
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **k: (str(destination), 'Text'))
    ux.export_displayed()
    wait_for_backup(env, lambda: backup.settled and not ux._exporting)
    assert destination.read_bytes() == entry['user'].encode('utf-8')


@pytest.mark.parametrize('fault', ['truncated', 'unreadable', 'schema', 'checksum'])
@pytest.mark.parametrize('peer_issue', [False, True])
def test_astra_checkpoint_readback_revokes_saved_gate_and_preserves_original(
        observed, monkeypatch, tmp_path, qapp, fault, peer_issue):
    from app.services import emergency_files as files_module, emergency_backup as backup_module
    env, files, prior, first, _second, _bad = observed
    backup = env.p.emergency
    prior_raw, previous_last = prior.read_bytes(), backup.last_file
    database = Path(env.store.storage_location); db_before = database.read_bytes()
    original_publish, original_read, original_encode = EmergencyFiles.publish, EmergencyFiles._read_payload, files_module.encode
    damaged, peers = [], []
    initial_revision = backup._revision

    def encode(value):
        # Inject a valid checksum/name but invalid serialized schema. This
        # exercises the real schema validator, independently of checksum loss.
        if (fault == 'schema' and type(value) is dict and value.get('type') == 'puella-emergency'
                and value['session'] == backup.session and value['revision'] > initial_revision):
            value = deepcopy(value); value['entries'][0]['state'] = 'INVALID'
        return original_encode(value)

    def publish(reader, session, revision, entries):
        original_hook = reader.hook
        def hook(event):
            original_hook(event)
            if event == 'after_publish':
                path = next(reader.root.glob(f'{session}.{revision:016d}.*.json'))
                if fault == 'truncated': path.write_bytes(path.read_bytes()[:-1])
                if fault == 'checksum':
                    value = files_module.json.loads(path.read_bytes())
                    value['entries'][0]['state'] = 'FAILED'
                    path.write_bytes(original_encode(value))
                damaged.append((path, path.read_bytes()))
                if peer_issue:
                    peer = reader.root / 'synthetic-concurrent.partial'
                    peer.write_bytes(b'synthetic interrupted peer'); peers.append((peer, peer.read_bytes()))
        reader.hook = hook
        return original_publish(reader, session, revision, entries)

    def read(reader, path):
        if fault == 'unreadable' and damaged and path == damaged[0][0]:
            raise PermissionError('synthetic own checkpoint denied')
        return original_read(reader, path)

    monkeypatch.setattr(files_module, 'encode', encode)
    monkeypatch.setattr(EmergencyFiles, 'publish', publish)
    monkeypatch.setattr(EmergencyFiles, '_read_payload', read)
    monkeypatch.setattr(backup_module, 'collect_entries', lambda _product: [first])
    assert 'DB保存を確認' in backup.recovery_label.text() and backup.recovery_ready
    backup.capture(urgent=True)
    wait_for_backup(env, lambda: backup.settled and backup.status == 'failed')
    assert len(damaged) == 1
    assert_invalidated(backup, 1 + int(peer_issue))
    assert (str(damaged[0][0]), 'record') in backup.identity_observation.problems
    assert backup.last_file == previous_last and prior.read_bytes() == prior_raw
    with pytest.raises(IdentityContextIncomplete) as rejected:
        files.read(damaged[0][0])
    assert rejected.value.observation.issues == 1 + int(peer_issue)
    assert not rejected.value.observation.complete and rejected.value.observation.conflicts == 0
    observations = []
    assert reconcile(database, first, on_observation=observations.append) == 'UNAVAILABLE'
    assert observations[0].issues == 1 + int(peer_issue) and not observations[0].complete
    recovered, count = files.scan(backup.session)
    assert count == 1 + int(peer_issue) and recovered == backup.recovery
    if fault != 'unreadable': assert child_scan(files.root) == [[first['key']], count]
    export_original(env, first, tmp_path / 'original.txt', monkeypatch, qapp)
    assert not backup.recovery_ready
    assert all(path.exists() and path.read_bytes() == raw for path, raw in damaged + peers)
    assert prior.read_bytes() == prior_raw and database.read_bytes() == db_before


def test_schema_readback_with_correct_checksum_carries_exact_problem(observed):
    _env, files, prior, first, _second, _bad = observed
    value = deepcopy(first); value['request']['turn'] = 'f' * 32
    path, _ = forge(files, [value])
    before = path.read_bytes()
    with pytest.raises(IdentityContextIncomplete) as rejected: files.read(path)
    assert rejected.value.observation.problems == frozenset({(str(path), 'record')})
    assert not rejected.value.observation.complete and rejected.value.observation.conflicts == 0
    assert path.read_bytes() == before and prior.exists()


def test_failed_checkpoint_blocks_real_editor_submission_without_db_write(observed, monkeypatch):
    from app.services import emergency_backup as module
    env, _files, _prior, first, _second, _bad = observed
    backup = env.p.emergency
    database = Path(env.store.storage_location); before = database.read_bytes()
    original = EmergencyFiles.publish
    def publish(reader, session, revision, entries):
        def hook(event):
            if event == 'after_publish':
                path = next(reader.root.glob(f'{session}.{revision:016d}.*.json'))
                path.write_bytes(path.read_bytes()[:-1])
        reader.hook = hook
        return original(reader, session, revision, entries)
    monkeypatch.setattr(EmergencyFiles, 'publish', publish)
    monkeypatch.setattr(module, 'collect_entries', lambda _product: [first])
    backup.capture(urgent=True)
    wait_for_backup(env, lambda: backup.settled and backup.status == 'failed')
    assert_invalidated(backup, 1)
    env.window.message_input.setText('synthetic blocked original')
    next_submission = env.p.editor._next_id
    env.window.send_current_message()
    assert env.p.editor._next_id == next_submission and env.p.editor._intent is None
    assert env.window.message_input.text() == 'synthetic blocked original'
    assert '退避データの検出・復旧確認が必要' in env.window.statusBar().currentMessage()
    assert database.read_bytes() == before and not backup.recovery_ready


@pytest.mark.parametrize('superseded', [False, True])
def test_transient_delayed_readback_keeps_evidence_and_obeys_latest_generation(observed, monkeypatch, superseded):
    from app.services import emergency_backup as module
    env, files, prior, first, _second, _bad = observed
    backup = env.p.emergency
    database = Path(env.store.storage_location); db_before = database.read_bytes()
    original_publish, original_read = EmergencyFiles.publish, EmergencyFiles._read_payload
    entered, release = Event(), Event()
    published, failures = [], []
    wanted = [first]
    def publish(reader, session, revision, entries):
        def hook(event):
            if event == 'after_publish' and not published:
                published.append(next(reader.root.glob(f'{session}.{revision:016d}.*.json')))
                entered.set(); assert release.wait(6)
        reader.hook = hook
        return original_publish(reader, session, revision, entries)
    def read(reader, path):
        if published and path == published[0] and not failures:
            failures.append(path); raise OSError('synthetic one-shot readback loss')
        return original_read(reader, path)
    monkeypatch.setattr(EmergencyFiles, 'publish', publish)
    monkeypatch.setattr(EmergencyFiles, '_read_payload', read)
    monkeypatch.setattr(module, 'collect_entries', lambda _product: wanted)
    try:
        backup.capture(urgent=True)
        try:
            wait_for_backup(env, entered.is_set)
        except AssertionError:
            pytest.fail(str((backup.status, backup._worker is not None, len(backup._jobs), backup._notification is not None,
                backup._pending is not None, backup._observation_failed, backup._capture_due,
                env.p.core.observe(), backup.scan_issues, backup.identity_observation)))
        old_revision = backup._revision
        if superseded:
            wanted[:] = [draft('synthetic newer canonical body')]
            backup.capture(urgent=True)
            assert backup._revision > old_revision and backup.status == 'pending'
        release.set()
        wait_for_backup(env, lambda: backup.settled)
        assert failures == published and backup.scan_issues == 1
        assert not backup.recovery_ready and not backup._db_matches
        assert 'DB保存を確認' not in backup.recovery_label.text()
        if superseded:
            assert backup.status == 'saved' and backup.last_file != published[0]
            assert files.read(backup.last_file)['entries'] == wanted
        else:
            assert_invalidated(backup, 1)
        # A later successful inventory does not erase the earlier lost read.
        assert files.read(published[0])['entries'] == [first]
        observations = []
        assert reconcile(database, first, on_observation=observations.append) == 'ALREADY_SAVED'
        assert observations[0].complete and not observations[0].issues
        backup.compare_recovery()
        wait_for_backup(env, lambda: backup.settled and backup.comparison_results)
        assert backup.comparison_results == ('ALREADY_SAVED',) and backup.identity_observation.complete
        assert backup.scan_issues == 1 and not backup.recovery_ready
        assert '保持中の観測issue: 1件' in backup.recovery_label.text()
        assert prior.exists() and database.read_bytes() == db_before
    finally:
        release.set()


def test_isolated_process_locks_own_published_readback_then_safe_comparison_resumes(observed, monkeypatch, tmp_path, qapp):
    from app.services import emergency_backup as module
    env, files, prior, first, _second, _bad = observed
    backup = env.p.emergency
    database = Path(env.store.storage_location); db_before = database.read_bytes()
    original = EmergencyFiles.publish
    children, paths = [], []
    code = """import ctypes,sys
from ctypes import wintypes as w
from app.services.emergency_files import _native_path
k=ctypes.WinDLL('kernel32',use_last_error=True)
k.CreateFileW.argtypes=[w.LPCWSTR,w.DWORD,w.DWORD,w.LPVOID,w.DWORD,w.DWORD,w.HANDLE]
k.CreateFileW.restype=w.HANDLE
k.CloseHandle.argtypes=[w.HANDLE]
h=k.CreateFileW(_native_path(sys.argv[1]),0x80000000,0,None,3,128,None)
assert h not in (None,ctypes.c_void_p(-1).value)
try:
 print('LOCKED',flush=True); assert sys.stdin.readline().strip()=='RELEASE'
finally: k.CloseHandle(h)
"""
    def publish(reader, session, revision, entries):
        def hook(event):
            if event == 'after_publish':
                path = next(reader.root.glob(f'{session}.{revision:016d}.*.json')); paths.append(path)
                # The protocol already flushes LOCKED explicitly. No extra
                # interpreter flag outside the fixed native test bootstrap.
                child = subprocess.Popen([sys.executable, '-c', code, str(path)],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                children.append(child); assert child.stdout.readline().strip() == 'LOCKED'
        reader.hook = hook
        return original(reader, session, revision, entries)
    monkeypatch.setattr(EmergencyFiles, 'publish', publish)
    monkeypatch.setattr(module, 'collect_entries', lambda _product: [first])
    try:
        backup.capture(urgent=True)
        wait_for_backup(env, lambda: backup.settled and backup.status == 'failed')
        assert_invalidated(backup, 1)
        assert child_scan(files.root) == [[first['key']], 1]
        export_original(env, first, tmp_path / 'locked-original.txt', monkeypatch, qapp)
        child = children[0]; child.stdin.write('RELEASE\n'); child.stdin.flush()
        _out, err = child.communicate(timeout=15)
        assert child.returncode == 0, err
        assert files.read(paths[0])['entries'] == [first]
        assert reconcile(database, first) == 'ALREADY_SAVED'
        backup.compare_recovery()
        wait_for_backup(env, lambda: backup.settled and backup.comparison_results)
        assert backup.comparison_results == ('ALREADY_SAVED',) and backup.identity_observation.complete
        assert backup.scan_issues == 1 and not backup.recovery_ready
        assert prior.exists() and paths[0].exists() and database.read_bytes() == db_before
    finally:
        for child in children:
            if child.poll() is None: child.kill(); child.communicate(timeout=5)


@pytest.mark.parametrize('existing', [False, True])
def test_expected_readback_mismatch_is_incomplete_without_replacing_checkpoint(tmp_path, monkeypatch, existing):
    files = EmergencyFiles(tmp_path / 'private')
    session = 'f' * 32
    entries = [draft()]
    if existing: path = files.publish(session, 1, entries)
    monkeypatch.setattr(files, 'read', lambda _path: {})
    with pytest.raises(IdentityContextIncomplete) as rejected: files.publish(session, 1, entries)
    path = next(files.root.glob('*.json')); before = path.read_bytes()
    assert rejected.value.observation.problems == frozenset({(str(path), 'record')})
    assert not rejected.value.observation.complete and rejected.value.observation.conflicts == 0
    assert EmergencyFiles(files.root).read(path)['entries'] == entries
    assert path.read_bytes() == before and len(list(files.root.iterdir())) == 1
