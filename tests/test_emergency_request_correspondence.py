"""Astra Request→Turn/ticket再現と、既存Owner上の信頼境界回帰。"""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from uuid import uuid4

import pytest

from app.services.emergency_files import (EmergencyFiles, IdentityCorrespondenceConflict, encode,
    entry_conflicts, reconcile, reconcile_groups, validate_entries)
from test_emergency_recovery_handoff import draft, saved_entry, wait_for_backup
from test_product_composition import product, select, wait_for


@pytest.fixture
def correspondence(product, monkeypatch):
    from app.services import input_admission
    monkeypatch.setattr(input_admission, 'time_ns', lambda: 1_790_000_000_000_000_000)
    env = product(); select(env)
    first = saved_entry(env, 'synthetic equal original\r\n\u2028')
    second = saved_entry(env, first['user'])
    settle_checkpoint(env)
    assert first['initial']['accepted_at_us'] == second['initial']['accepted_at_us']
    assert first['request']['session'] == second['request']['session']
    assert first['request']['turn'] != second['request']['turn']
    bad_second = deepcopy(second)
    bad_second['request']['request_id'] = first['request']['request_id']
    return env, first, second, bad_second


def settle_checkpoint(env):
    wait_for(lambda: not env.p.ux.snapshot().needs_attention)
    env.p.emergency.capture(urgent=True)
    wait_for_backup(env, lambda: env.p.emergency.settled and env.p.emergency.status == 'saved')


def forge(files, entries, *, session=None, revision=1):
    """Valid bytes/checksum/ACL with contradictory correspondence, bypass writer."""
    files.prepare()
    value = dict(type='puella-emergency', version=1, session=session or uuid4().hex,
                 revision=revision, entries=entries)
    raw = encode(value)
    path = files.root / f"{value['session']}.{revision:016d}.{sha256(raw).hexdigest()}.json"
    path.write_bytes(raw)
    return path, value


def child_scan(root):
    code = "from pathlib import Path; import sys,json; from app.services.emergency_files import EmergencyFiles; " \
           "r,i=EmergencyFiles(Path(sys.argv[1])).scan('0'*32); " \
           "print(json.dumps([[e['key'] for p,s in r for e in s['entries']],i]))"
    child = subprocess.run([sys.executable, '-c', code, str(root)], capture_output=True, text=True, timeout=15)
    assert child.returncode == 0, child.stderr
    return json.loads(child.stdout)


def test_astra_same_request_two_committed_turns_rejected_at_all_boundaries(correspondence):
    env, first, second, bad_second = correspondence
    database = env.store.storage_location
    # DB rows alone do not store runtime request/ticket IDs. Both real requests
    # are saved; the forged relationship must be checked before row comparison.
    assert reconcile(database, first) == reconcile(database, second) == 'ALREADY_SAVED'
    files = EmergencyFiles(env.p.emergency._files_root)
    with pytest.raises(ValueError):
        validate_entries([first, bad_second])
    with pytest.raises(ValueError):
        files.publish(uuid4().hex, 1, [first, bad_second])
    before = Path(database).read_bytes()
    path, snapshot = forge(files, [first, bad_second])
    with pytest.raises(IdentityCorrespondenceConflict) as rejected:
        files.read(path)
    assert rejected.value.observation.complete and rejected.value.observation.conflicts
    assert not rejected.value.observation.problems
    keys, issues = child_scan(files.root)
    assert first['key'] not in keys and second['key'] not in keys and issues
    assert reconcile(database, first) == reconcile(database, bad_second) == 'CONFLICT'
    b = env.p.emergency
    b.recovery = ((path, snapshot),)
    b.show_recovery(); b.compare_recovery()
    assert not b.recovery_ready
    wait_for_backup(env, lambda: b.settled and b.comparison_results)
    assert b.comparison_results == ('UNAVAILABLE', 'UNAVAILABLE')
    assert not b.recovery_ready and not b._db_matches and path.exists()
    assert Path(database).read_bytes() == before


@pytest.mark.parametrize('one_file', [False, True])
def test_quarantine_preserves_unrelated_records_even_in_same_file(correspondence, one_file):
    env, first, _second, bad_second = correspondence
    good = saved_entry(env, 'synthetic unrelated exact\r\n\u2029')
    settle_checkpoint(env)
    files = EmergencyFiles(env.p.emergency._files_root)
    if one_file:
        path, _ = forge(files, [first, bad_second, good])
        paths = [path]
    else:
        paths = [forge(files, [entry])[0] for entry in (first, bad_second)]
        paths.append(files.publish(uuid4().hex, 1, [good]))
    recovery, issues = files.scan('0'*32)
    assert issues and [e['key'] for _p, v in recovery for e in v['entries']] == [good['key']]
    assert child_scan(files.root) == [[good['key']], issues]
    assert all(p.exists() for p in paths)
    b = env.p.emergency; b.recovery, b.scan_issues = recovery, issues
    b.show_recovery(); b.compare_recovery()
    wait_for_backup(env, lambda: b.settled and b.comparison_results)
    assert b.comparison_results == ('ALREADY_SAVED',) and not b.recovery_ready
    assert any(body.text == good['user'] for body in b.recovery_bodies())


@pytest.mark.parametrize('revision_gap', [1, 7])
def test_old_and_late_generation_cannot_rebind_request(correspondence, tmp_path, revision_gap):
    _env, first, _second, bad_second = correspondence
    files = EmergencyFiles(tmp_path / 'private')
    session = uuid4().hex
    prior = files.publish(session, 1, [first])
    with pytest.raises(ValueError):
        files.publish(session, 1 + revision_gap, [bad_second])
    # Old source evidence participates even when latest checkpoints omit it.
    files.publish(session, 2, [])
    forged, _ = forge(files, [bad_second], session=uuid4().hex, revision=1 + revision_gap)
    with pytest.raises(ValueError):
        files.read(prior)
    assert child_scan(files.root)[1] and prior.exists() and forged.exists()


@pytest.mark.parametrize('shape', ['duplicate', 'no_terminal', 'null_request', 'null_editor'])
def test_valid_v1_progress_and_replica_copies_remain_compatible(correspondence, tmp_path, shape):
    env, first, _second, _bad = correspondence
    files = EmergencyFiles(tmp_path / 'private')
    earlier = deepcopy(first)
    if shape == 'no_terminal': earlier.update(terminal=None, assistant=None)
    elif shape == 'null_request': earlier['request']['request_id'] = None
    elif shape == 'null_editor':
        earlier = draft(); earlier['request']['revision'] = None; earlier['key'] = 'editor:None'
    a = files.publish(uuid4().hex, 1, [earlier])
    b = files.publish(uuid4().hex, 2, [first])
    assert files.read(a)['entries'] == [earlier] and files.read(b)['entries'] == [first]
    recovered, issues = files.scan('0'*32)
    assert not issues and len(recovered) == 2
    assert not entry_conflicts([(v['session'], v['entries']) for _p, v in recovered])
    results = reconcile_groups(env.store.storage_location,
        [(v['session'], v['entries']) for _p, v in recovered], files=files)
    assert results.count('ALREADY_SAVED') == (1 if shape == 'null_editor' else 2)
    if shape == 'null_editor': assert 'UNTARGETED' in results


def test_nullable_alias_cannot_hide_disputed_request(correspondence, tmp_path):
    _env, first, _second, bad_second = correspondence
    nullable = deepcopy(first); nullable['request']['request_id'] = None
    files = EmergencyFiles(tmp_path / 'private')
    paths = [forge(files, [e])[0] for e in (first, bad_second, nullable)]
    assert files.scan('0'*32)[0] == ()
    assert child_scan(files.root)[1] == 3 and all(p.exists() for p in paths)


def test_db_checks_cross_file_frozen_records_and_publication_during_sql(correspondence, monkeypatch):
    from app.services import emergency_files as module
    env, first, _second, bad_second = correspondence
    files = EmergencyFiles(env.p.emergency._files_root)
    path = files.publish(uuid4().hex, 1, [first])
    snapshots = [(files.read(path)['session'], [first])]
    real = module._reconcile_validated
    wrote = []
    def delayed(*args, **kwargs):
        result = real(*args, **kwargs)
        if not wrote:
            wrote.append(forge(files, [bad_second])[0])
        return result
    monkeypatch.setattr(module, '_reconcile_validated', delayed)
    assert reconcile_groups(env.store.storage_location, snapshots, files=files) == ('UNAVAILABLE',)
    assert path.exists() and wrote[0].exists()


def test_late_unrelated_conflict_cannot_open_global_recovery_gate(correspondence):
    env, first, _second, bad_second = correspondence
    good = saved_entry(env, 'synthetic independent normal request')
    settle_checkpoint(env)
    files = EmergencyFiles(env.p.emergency._files_root)
    path = files.publish(uuid4().hex, 1, [good])
    cached = files.read(path)
    forge(files, [first, bad_second])  # arrived after the initial scan/cache
    b = env.p.emergency; b.recovery = ((path, cached),)
    b.show_recovery(); b.compare_recovery()
    wait_for_backup(env, lambda: b.settled and b.comparison_results)
    assert b.comparison_results == ('ALREADY_SAVED',)  # normal copy still useful
    assert b.scan_issues and not b.recovery_ready


def test_input_correspondence_is_payload_only_not_inferred_turn(correspondence):
    _env, first, _second, bad_second = correspondence
    accepted = dict(key='input:1', kind='input', target=deepcopy(first['target']),
        request=dict(submission=1, revision=0, request_id=first['request']['request_id'],
                     accepted_at_us=first['initial']['accepted_at_us']),
        user=first['user'], assistant=None, initial=None, terminal=None, state='ACCEPTED_WAIT')
    validate_entries([accepted, first])
    with pytest.raises(ValueError): validate_entries([accepted, first, bad_second])
    other_input = deepcopy(accepted); other_input['key'] = 'input:2'; other_input['request']['submission'] = 2
    with pytest.raises(ValueError): validate_entries([accepted, other_input])
    other_session = deepcopy(bad_second); other_session['request']['session'] = uuid4().hex
    validate_entries([first, other_session])  # request IDs are scoped by orchestration session


@pytest.mark.parametrize('conflicting', [False, True])
def test_simultaneous_process_publication_scan_and_readback(correspondence, tmp_path, conflicting):
    _env, first, _second, bad_second = correspondence
    files = EmergencyFiles(tmp_path / 'private'); files.prepare()
    other = bad_second if conflicting else deepcopy(first)
    code = """import json,sys
from pathlib import Path
from uuid import uuid4
from app.services.emergency_files import EmergencyFiles,IdentityContextIncomplete
files=EmergencyFiles(Path(sys.argv[1]))
real=files._check_correspondence
first=True
def check(*args):
 global first
 real(*args)
 if first:
  first=False
  print('READY',flush=True)
  assert sys.stdin.readline().strip()=='GO'
files._check_correspondence=check
try:
 path=files.publish(sys.argv[2],1,[json.loads(sys.argv[3])])
 print('VERIFIED',flush=True)
except ValueError:
 print('REJECTED',flush=True)
except IdentityContextIncomplete:
 print('INCOMPLETE',flush=True)
"""
    children = [subprocess.Popen([sys.executable, '-u', '-c', code, str(files.root), uuid4().hex, json.dumps(e)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for e in (first, other)]
    try:
        # Both have passed prepublication checks; no sleep determines the race.
        for child in children: assert child.stdout.readline().strip() == 'READY'
        for child in children: child.stdin.write('GO\n'); child.stdin.flush()
        outcomes = []
        for child in children:
            out, err = child.communicate(timeout=15)
            assert child.returncode == 0, err
            outcomes.append(out.strip())
        paths = list(files.root.glob('*.json'))
        assert len(paths) == 2  # contradictory files are preserved, not deleted
        keys, issues = child_scan(files.root)
        if conflicting:
            assert 'REJECTED' in outcomes and not keys and issues == 2
            for path in paths:
                with pytest.raises(ValueError): files.read(path)
        else:
            # A concurrent partial can make one readback unverified. After
            # both physical returns, both valid immutable copies must read.
            assert 'VERIFIED' in outcomes and set(outcomes) <= {'VERIFIED', 'INCOMPLETE'}
            assert issues == 0 and keys == [first['key']] * 2
            for path in paths: assert files.read(path)['entries'] == [first]
    finally:
        for child in children:
            if child.poll() is None: child.kill(); child.communicate(timeout=5)  # isolated test watchdog only
