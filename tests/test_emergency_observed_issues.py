"""Observed peer failures stay distinct from proven correspondence conflicts."""

from copy import deepcopy
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest

from app.services.emergency_files import (EmergencyFiles, IdentityContextIncomplete,
    IdentityObservation, reconcile, reconcile_groups)
from app.services.unsaved_data_ux import QFileDialog
from test_emergency_request_correspondence import correspondence, forge, child_scan
from test_emergency_recovery_handoff import wait_for_backup
from test_product_composition import product


@pytest.fixture
def observed(correspondence):
    env, first, second, bad = correspondence
    files = EmergencyFiles(env.p.emergency._files_root)
    path = files.publish(uuid4().hex, 1, [first])
    recovered, issues = files.scan(env.p.emergency.session)
    assert not issues and recovered == ((path, files.read(path)),)
    backup = env.p.emergency
    backup.recovery, backup.scan_issues = recovered, issues
    backup.show_recovery(); backup.compare_recovery()
    wait_for_backup(env, lambda: backup.settled and backup.comparison_results)
    assert backup.recovery_ready
    return env, files, path, first, second, bad


def peer_fault(files, entry, fault, monkeypatch):
    from app.services import emergency_files as module
    value = deepcopy(entry)
    if fault == 'malformed': value['state'] = 'INVALID'
    if fault == 'partial':
        path = files.root / 'synthetic-interrupted.partial'
        path.write_bytes(b'synthetic incomplete checkpoint')
    else:
        path, _ = forge(files, [value])
    real = module.EmergencyFiles._read_payload
    def read(reader, target):
        if fault == 'unreadable' and target == path:
            raise OSError('synthetic read unavailable')
        return real(reader, target)
    monkeypatch.setattr(module.EmergencyFiles, '_read_payload', read)
    return path


@pytest.mark.parametrize('fault', ['unreadable', 'malformed', 'partial'])
def test_astra_late_peer_issue_propagates_to_every_boundary(observed, monkeypatch, fault, tmp_path, qapp):
    env, files, path, first, _second, bad = observed
    peer = peer_fault(files, bad, fault, monkeypatch)
    original = peer.read_bytes()
    database = Path(env.store.storage_location); db_before = database.read_bytes()
    records, issues, complete = files.identity_context()
    assert issues == 1 and not complete and records
    before = {p.name for p in files.root.iterdir()}
    for operation in (lambda: files.publish(uuid4().hex, 2, [first]), lambda: files.read(path)):
        with pytest.raises(IdentityContextIncomplete) as rejected:
            operation()
        assert rejected.value.observation.issues == 1 and not rejected.value.observation.complete
    assert {p.name for p in files.root.iterdir()} == before
    observations = []
    assert reconcile(database, first, on_observation=observations.append) == 'UNAVAILABLE'
    assert observations[0].issues == 1 and observations[0].conflicts == 0
    assert not observations[0].complete
    recovered, count = files.scan(env.p.emergency.session)
    assert count == 1 and recovered == env.p.emergency.recovery
    if fault != 'unreadable':
        assert child_scan(files.root) == [[first['key']], 1]
    backup = env.p.emergency
    backup.compare_recovery()
    assert not backup.recovery_ready
    wait_for_backup(env, lambda: backup.settled and backup.comparison_results)
    assert backup.comparison_results == ('UNAVAILABLE',)
    assert backup.scan_issues == 1 and not backup.recovery_ready and not backup._db_matches
    assert '不完全' in backup.recovery_label.text() and '問題: 1件' in backup.recovery_label.text()
    assert backup.identity_observation.conflicts == 0
    # The canonical normal copy remains usable while correspondence is unknown.
    backup.inspect_recovery(); ux = env.p.ux
    ux._select_body(next(i for i, body in enumerate(ux._dialog_bodies) if body.text == first['user']))
    ux.copy_displayed(); assert qapp.clipboard().text() == first['user']
    dest = tmp_path / 'canonical-original.txt'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **k: (str(dest), 'Text'))
    ux.export_displayed()
    wait_for_backup(env, lambda: backup.settled and not ux._exporting)
    assert dest.read_bytes() == first['user'].encode('utf-8')
    assert database.read_bytes() == db_before and peer.read_bytes() == original


def test_resolved_read_failure_is_not_a_conflict_and_can_be_compared_again(observed, monkeypatch):
    env, files, _path, first, second, _bad = observed
    peer, _ = forge(files, [second])
    real = EmergencyFiles._read_payload
    unavailable = [True]
    def read(reader, path):
        if path == peer and unavailable[0]: raise OSError('synthetic unavailable')
        return real(reader, path)
    monkeypatch.setattr(EmergencyFiles, '_read_payload', read)
    assert reconcile(env.store.storage_location, first) == 'UNAVAILABLE'
    unavailable[0] = False
    observations = []
    assert reconcile(env.store.storage_location, first, on_observation=observations.append) == 'ALREADY_SAVED'
    assert observations[0].complete and observations[0].issues == 0
    assert files.scan('0'*32)[1] == 0 and peer.exists()


@pytest.mark.parametrize('phase', ['before', 'during'])
def test_observed_issues_survive_sql_changes_and_are_counted_once(observed, monkeypatch, phase):
    from app.services import emergency_files as module
    env, files, path, first, second, _bad = observed
    peer, _ = forge(files, [second])
    real_read, real_compare = EmergencyFiles._read_payload, module._reconcile_validated
    reads = []
    def read(reader, target):
        if target == peer:
            reads.append(target)
            if phase == 'before' and len(reads) == 1:
                raise OSError('synthetic transient unavailable')
        return real_read(reader, target)
    monkeypatch.setattr(EmergencyFiles, '_read_payload', read)
    created = []
    def compare(*args, **kwargs):
        result = real_compare(*args, **kwargs)
        if phase == 'during' and not created:
            created.append(peer_fault(files, second, 'partial', monkeypatch))
        return result
    monkeypatch.setattr(module, '_reconcile_validated', compare)
    observations = []
    cached = env.p.emergency.recovery[0][1]
    assert reconcile_groups(env.store.storage_location, [(cached['session'], [first])], files=files,
                            on_observation=observations.append) == ('UNAVAILABLE',)
    assert observations[0].issues == 1 and not observations[0].complete
    assert observations[0].conflicts == 0 and path.exists() and peer.exists()
    if phase == 'before':
        assert reconcile(env.store.storage_location, first) == 'ALREADY_SAVED'


def test_distinct_problems_before_and_after_sql_are_not_lost(observed, monkeypatch):
    env, files, _path, first, second, _bad = observed
    peer, _ = forge(files, [second])
    real = EmergencyFiles._read_payload
    count = [0]
    def read(reader, path):
        if path == peer:
            count[0] += 1
            if count[0] == 1: raise OSError('synthetic first observation unavailable')
        return real(reader, path)
    monkeypatch.setattr(EmergencyFiles, '_read_payload', read)
    real_context = EmergencyFiles.identity_context
    contexts = [0]
    def context(reader, **kwargs):
        contexts[0] += 1
        if contexts[0] == 2:
            (files.root / 'synthetic-new.partial').write_bytes(b'synthetic interrupted')
        return real_context(reader, **kwargs)
    monkeypatch.setattr(EmergencyFiles, 'identity_context', context)
    observations = []
    assert reconcile(env.store.storage_location, first, on_observation=observations.append) == 'UNAVAILABLE'
    assert observations[0].issues == 2 and observations[0].conflicts == 0


def test_real_process_file_lock_is_incomplete_then_resolves(observed):
    env, files, _path, first, second, _bad = observed
    peer, _ = forge(files, [second]); raw = peer.read_bytes()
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
    child = subprocess.Popen([sys.executable, '-u', '-c', code, str(peer)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == 'LOCKED'
        assert reconcile(env.store.storage_location, first) == 'UNAVAILABLE'
        assert child_scan(files.root) == [[first['key']], 1]
        child.stdin.write('RELEASE\n'); child.stdin.flush()
        out, err = child.communicate(timeout=15)
        assert child.returncode == 0, err
        assert reconcile(env.store.storage_location, first) == 'ALREADY_SAVED'
        assert peer.read_bytes() == raw
    finally:
        if child.poll() is None: child.kill(); child.communicate(timeout=5)


def test_publication_issue_reaches_live_gate_and_updates_previous_saved_label(observed, monkeypatch):
    from app.services import emergency_backup as module
    env, files, _path, first, second, _bad = observed
    peer = peer_fault(files, second, 'partial', monkeypatch)
    monkeypatch.setattr(module, 'collect_entries', lambda _product: [first])
    backup = env.p.emergency
    assert 'DB保存を確認' in backup.recovery_label.text()
    backup.capture(urgent=True)
    wait_for_backup(env, lambda: backup.settled and backup.status == 'failed')
    assert backup.scan_issues == 1 and not backup.recovery_ready and not backup._db_matches
    assert 'DB保存を確認' not in backup.recovery_label.text()
    assert '問題: 1件' in backup.recovery_label.text() and '不完全' in backup.recovery_label.text()
    assert peer.exists()


def test_real_partial_publication_after_scan_cannot_certify_cached_recovery(observed):
    import json
    env, files, path, first, second, _bad = observed
    code = """import json,sys
from pathlib import Path
from app.services.emergency_files import EmergencyFiles
def hook(event):
 if event=='after_flush':
  print('PARTIAL',flush=True); assert sys.stdin.readline().strip()=='PUBLISH'
path=EmergencyFiles(Path(sys.argv[1]),hook=hook).publish(sys.argv[2],1,[json.loads(sys.argv[3])])
print('VERIFIED',flush=True)
"""
    child = subprocess.Popen([sys.executable, '-u', '-c', code, str(files.root), uuid4().hex, json.dumps(second)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == 'PARTIAL'
        partials = list(files.root.glob('*.partial')); assert len(partials) == 1
        raw = partials[0].read_bytes()
        with pytest.raises(IdentityContextIncomplete): files.read(path)
        with pytest.raises(IdentityContextIncomplete): files.publish(uuid4().hex, 2, [first])
        backup = env.p.emergency; backup.compare_recovery()
        wait_for_backup(env, lambda: backup.settled and backup.comparison_results)
        assert backup.comparison_results == ('UNAVAILABLE',) and backup.scan_issues == 1
        assert not backup.recovery_ready and partials[0].read_bytes() == raw
        child.stdin.write('PUBLISH\n'); child.stdin.flush()
        out, err = child.communicate(timeout=15)
        assert child.returncode == 0 and out.strip() == 'VERIFIED', err
        assert not list(files.root.glob('*.partial'))
        keys, issues = child_scan(files.root)
        assert len(keys) == 2 and set(keys) == {first['key'], second['key']} and issues == 0
        assert reconcile(env.store.storage_location, first) == 'ALREADY_SAVED'
        # Recomparison cannot silently forget a failed scan/observation while
        # cached recovery omits a peer published after that scan.
        backup.compare_recovery()
        wait_for_backup(env, lambda: backup.settled and backup.comparison_results)
        assert backup.comparison_results == ('ALREADY_SAVED',) and not backup.recovery_ready
        assert backup.scan_issues == 1 and '保持中の観測issue: 1件' in backup.recovery_label.text()
    finally:
        if child.poll() is None: child.kill(); child.communicate(timeout=5)


def test_fixed_database_context_does_not_treat_unreadable_root_as_absent(observed, monkeypatch):
    from app.services import emergency_files as module
    env, files, _path, first, _second, _bad = observed
    real = module.os.stat
    def stat(path, *args, **kwargs):
        if str(path) == module._native_path(files.root): raise PermissionError('synthetic root unavailable')
        return real(path, *args, **kwargs)
    monkeypatch.setattr(module.os, 'stat', stat)
    observations = []
    assert reconcile(env.store.storage_location, first, on_observation=observations.append) == 'UNAVAILABLE'
    assert len(observations) == 1 and observations[0].issues == 1
    assert not observations[0].complete and observations[0].conflicts == 0


def test_finished_scan_is_not_a_complete_identity_observation(product, monkeypatch):
    def scan(_files, _session, *, on_observation):
        on_observation(IdentityObservation(frozenset(), False))
        return (), 0
    monkeypatch.setattr(EmergencyFiles, 'scan', scan)
    env = product(); backup = env.p.emergency
    wait_for_backup(env, lambda: backup._scan_complete and backup.settled)
    assert backup.scan_issues == 0 and backup.recovery == ()
    assert not backup.recovery_ready and backup.recovery_dialog is not None
    assert '不完全' in backup.recovery_label.text()
