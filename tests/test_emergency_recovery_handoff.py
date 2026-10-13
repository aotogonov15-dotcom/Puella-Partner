"""Astraの4件を継続検出する実Qt/SQLite/process回帰（本文はsynthetic）。"""

import copy
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from threading import Event
from uuid import uuid4
import pytest
from PySide6.QtTest import QTest
from PySide6.QtCore import QEventLoop, QTimer
from conftest import qapp, stop_receipt_polling_at_teardown
from test_product_composition import product, select, send, wait_for, CID
from app.services.emergency_files import EmergencyFiles, IdentityContextIncomplete, reconcile, validate_entry
from app.services.unsaved_data_ux import BodySnapshot
from test_emergency_recovery import probe


def draft(text='synthetic-original'):
    return dict(key='editor:1',kind='editor',target=None,request={'revision':1},user=text,assistant=None,initial=None,terminal=None,state='UNSENT')


def wait_for_backup(env, predicate):
    """Actual Qt idle loop, exact duties; same six-second test watchdog.

    QTest.qWait's busy native loop can starve Python file workers while they
    validate multiple records. Production app.exec() gives those workers time.
    """
    if predicate():
        return
    loop, timer = QEventLoop(), QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)
    def check():
        if predicate():
            loop.quit()
    def wake():
        QTimer.singleShot(0, loop, check)  # observe outside the owner callback frame
    env.window.chat_quiescence_changed.connect(wake)
    try:
        timer.start(6000)
        loop.exec()
    finally:
        timer.stop()
        env.window.chat_quiescence_changed.disconnect(wake)
    assert predicate(), 'product progress did not complete'


def saved_entry(env, text='synthetic identity original'):
    intent=send(env,text)
    wait_for_backup(env, lambda: intent.receipt.accepted.execution is not None and intent.receipt.accepted.execution.retired)
    wait_for_backup(env, lambda: env.p.emergency.settled)  # no active partial in normal DB fixtures
    accepted = intent.receipt.accepted
    ticket = accepted.execution.ticket
    with sqlite3.connect(env.store.storage_location) as db:
        row=db.execute('SELECT turn_id,accepted_at_us,user_text,user_utf8_bytes,context_policy_version,persona_sha256,terminal_op_id,status,terminal_at_us,reason_code,assistant_text,assistant_utf8_bytes,context_sha256 FROM turns WHERE turn_id=?', (ticket.turn_id.value,)).fetchone()
    initial=dict(expected_store_id=env.store.store_id,conversation_id=CID.value,character_id='test',**dict(zip(('turn_id','accepted_at_us','user_text','user_utf8_bytes','context_policy_version','persona_sha256'),row[:6])))
    terminal=dict(expected_store_id=env.store.store_id,conversation_id=CID.value,character_id='test',turn_id=row[0],**dict(zip(('terminal_op_id','terminal_state','terminal_at_us','reason_code','assistant_text','assistant_utf8_bytes','context_sha256'),row[6:])))
    return dict(key='turn:'+row[0],kind='turn',target=dict(store=env.store.store_id,character='test',conversation=CID.value),request=dict(session=ticket.orchestration_session_id,ticket=ticket.ticket_id,turn=row[0],request_id=accepted.request.request_id),user=row[2],assistant=row[10],initial=initial,terminal=terminal,state='UNKNOWN')


def test_observation_failure_must_not_publish_queued_empty_checkpoint(product,monkeypatch):
    env=product(); select(env); b=env.p.emergency
    env.window.message_input.setText('synthetic verified original')
    b.capture(urgent=True); wait_for(lambda:b.settled and b.status=='saved')
    prior=b.last_file
    env.window.message_input.clear()
    assert b._pending is not None and b._pending[1]==[]
    def fail(): raise RuntimeError('synthetic projection unavailable')
    monkeypatch.setattr(env.p.core,'retained_bodies',fail)
    env.window.message_input.setText('synthetic new protected body')
    b.capture(urgent=True)
    assert b._observation_failed and b.status=='failed'
    wait_for(lambda:b.settled)
    recovered,issues=EmergencyFiles(b._files_root).scan('0'*32)
    assert prior.exists() and env.window.message_input.text()=='synthetic new protected body'
    child=subprocess.run([sys.executable,'-c',"from pathlib import Path; import sys,json; from app.services.emergency_files import EmergencyFiles; a,b=EmergencyFiles(Path(sys.argv[1])).scan('0'*32); print(json.dumps([len(a),b]))",str(b._files_root)],capture_output=True,text=True,timeout=10)
    assert child.returncode==0 and json.loads(child.stdout)==[len(recovered),issues]
    assert recovered, 'FAILED observation published a queued empty checkpoint; latest startup recovery hides prior verified body'


def test_conflicting_request_turn_identity_is_rejected(product):
    env=product(); select(env)
    e=saved_entry(env)
    e['request']['turn']='f'*32
    f=EmergencyFiles(env.p.emergency._files_root)
    rejected=False
    try:
        path=f.publish(uuid4().hex,1,[e])
        loaded=f.read(path)['entries'][0]
        result=reconcile(env.store.storage_location,loaded)
    except (ValueError,TypeError): rejected=True; result='REJECTED'
    assert rejected, 'Conflicting request.turn accepted and DB comparison returned '+result


def test_export_completion_does_not_claim_current_different_body(product,tmp_path,monkeypatch):
    from app.services import emergency_backup as module
    from app.services.unsaved_data_ux import QFileDialog
    env=product(); select(env); ux=env.p.ux; b=env.p.emergency
    a=BodySnapshot(('a',),'synthetic A','synthetic export A')
    other=BodySnapshot(('b',),'synthetic B','synthetic export B')
    ux.inspect_external((a,other)); ux._select_body(0)
    entered,release=Event(),Event(); original=module.export_body
    def blocked(*args):
        entered.set(); assert release.wait(8); return original(*args)
    monkeypatch.setattr(module,'export_body',blocked)
    destination=tmp_path/'export-a.txt'
    monkeypatch.setattr(QFileDialog,'getSaveFileName',lambda *a,**k:(str(destination),'Text'))
    try:
        ux.export_displayed(); wait_for(entered.is_set)
        ux._select_body(1)
        assert ux._displayed_body is other
        release.set(); wait_for(lambda:b.settled)
        assert destination.read_text() == a.text
        assert '書出しと読戻しを確認' not in ux.copy_status.text(), 'Success for A is displayed while B is selected, without source identity'
    finally: release.set()


def test_permission_recovery_does_not_leave_scan_gate_stuck(product,monkeypatch):
    original=EmergencyFiles.scan
    def denied(*a,**k): raise PermissionError('synthetic transient scan denial')
    monkeypatch.setattr(EmergencyFiles,'scan',denied)
    env=product(); b=env.p.emergency
    wait_for(lambda:b.settled)
    assert b.scan_issues and not b.recovery_ready
    monkeypatch.setattr(EmergencyFiles,'scan',original)
    b.show_recovery(); b.retry()
    QTest.qWait(600)
    # A restart currently required: record observed limitation, do not treat as a write-safety failure.
    assert b.scan_issues==1 and not b.recovery_ready and not b.compare_button.isEnabled()


def test_duplicate_revision_conflict_fails_closed_and_preserves_both(tmp_path):
    f=EmergencyFiles(tmp_path/'private'); session=uuid4().hex
    a=f.publish(session,1,[draft('synthetic A')]); b=f.publish(session,1,[draft('synthetic B')])
    recovered,issues=f.scan('0'*32)
    assert issues==1 and len(recovered)==1 and a.exists() and b.exists()


def test_real_hardlink_rejected_without_acl_repair(tmp_path):
    f=EmergencyFiles(tmp_path/'private'); path=f.publish(uuid4().hex,1,[draft()])
    alias=tmp_path/'hardlink.json'; os.link(path,alias)
    with pytest.raises(OSError): f.read(path)
    recovered,issues=f.scan('0'*32)
    assert not recovered and issues==1


def test_failed_readback_is_not_success_and_original_file_preserved(tmp_path,monkeypatch):
    f=EmergencyFiles(tmp_path/'private')
    original=f.read
    def corrupt_read(path): raise OSError('synthetic readback failure')
    monkeypatch.setattr(f,'read',corrupt_read)
    with pytest.raises(OSError): f.publish(uuid4().hex,1,[draft()])
    files=list(f.root.glob('*.json')); assert len(files)==1
    assert original(files[0])['entries'][0]['user']=='synthetic-original'

def test_native_cleanup_reentry_retains_emergency_protection(product,tmp_path):
    from shiboken6 import isValid
    env=product(); select(env); b=env.p.emergency
    injected=[]
    def late():
        injected.append(1)
        env.window.message_input.setText('synthetic late cleanup original')
    env.store._thread.destroyed.connect(late)
    env.close.request_close()
    wait_for(lambda:bool(injected) and b.settled and b.status == 'saved')
    assert not env.quit_calls and isValid(env.window)
    assert env.p.editor._text=='synthetic late cleanup original'
    assert not b._detached, 'Emergency owner detached before native callback adds retained body; backup/export now unavailable'
    assert env.store.observe().physically_closed and env.p.admission.observe().new_admission_closed
    checkpoint = EmergencyFiles(b._files_root).read(b.last_file)
    assert [e['user'] for e in checkpoint['entries']] == ['synthetic late cleanup original']
    received = []
    destination = tmp_path / 'late-export.txt'
    assert b.export(destination, BodySnapshot(('late',), 'late', env.p.editor._text),
                    lambda success, result: received.append(success))
    wait_for(lambda: b.settled and received)
    assert received == [True] and destination.read_bytes() == b'synthetic late cleanup original'
    assert not env.quit_calls and isValid(env.window) and env.store.observe().physically_closed


@pytest.mark.parametrize('event',['before_write','after_flush','after_publish'])
def test_crash_with_nonempty_payload_preserves_verified_generation(tmp_path,event):
    root=tmp_path/'private'; f=EmergencyFiles(root); session=uuid4().hex
    old=draft('synthetic published before crash'); new=draft('synthetic next revision')
    f.publish(session,1,[old])
    code="""import os,sys,json
from pathlib import Path
from app.services.emergency_files import EmergencyFiles
def stop(e):
 if e==sys.argv[2]: os._exit(39)
EmergencyFiles(Path(sys.argv[1]),hook=stop).publish(sys.argv[3],2,[json.loads(sys.argv[4])])
"""
    child=subprocess.run([sys.executable,'-c',code,str(root),event,session,json.dumps(new)],timeout=10)
    assert child.returncode==39
    recovered,issues=f.scan('0'*32)
    assert len(recovered)==1
    if event=='after_publish':
        assert not issues and recovered[0][1]['revision']==2 and recovered[0][1]['entries']==[new]
    else:
        assert issues==1 and recovered[0][1]['revision']==1 and recovered[0][1]['entries']==[old]


def test_debounce_coalesces_and_urgent_close_publishes_current_original(product):
    env=product(); select(env); b=env.p.emergency
    for i in range(3):
        env.window.message_input.setText('synthetic debounce '+str(i))
        QTest.qWait(100)
        assert b.last_file is None and b.status=='pending'
    b.capture(urgent=True)
    wait_for(lambda:b.settled and b.status=='saved')
    checkpoint=EmergencyFiles(b._files_root).read(b.last_file)
    assert [e['user'] for e in checkpoint['entries']]==['synthetic debounce 2']


@pytest.mark.parametrize('event', ['before_write', 'after_flush'])
def test_failed_observation_revokes_inflight_empty_publication(product, monkeypatch, event):
    env = product(); select(env); b = env.p.emergency
    env.window.message_input.setText('synthetic verified\r\n\u2028original')
    b.capture(urgent=True); wait_for(lambda: b.settled and b.status == 'saved')
    prior = b.last_file
    entered, release = Event(), Event()
    real_init = EmergencyFiles.__init__
    def init(files, *args, **kwargs):
        real_init(files, *args, **kwargs)
        def hook(phase):
            if phase == event:
                entered.set(); assert release.wait(8)
        files.hook = hook
    monkeypatch.setattr(EmergencyFiles, '__init__', init)
    real_projection = env.p.core.retained_bodies
    try:
        env.window.message_input.clear()
        b.capture(urgent=True); b.advance(); wait_for(entered.is_set)
        def fail(): raise RuntimeError('synthetic observation unavailable')
        monkeypatch.setattr(env.p.core, 'retained_bodies', fail)
        env.window.message_input.setText('synthetic new original')
        assert b._observation_failed and b.status == 'failed' and b._pending is None
        release.set(); wait_for(lambda: b.settled)
        assert b.last_file == prior and b.status == 'failed'
        child = subprocess.run([sys.executable, '-c',
            "from pathlib import Path; import sys,json; from app.services.emergency_files import EmergencyFiles; "
            "r,i=EmergencyFiles(Path(sys.argv[1])).scan('0'*32); print(json.dumps([r[0][1]['entries'][0]['user'],i]))",
            str(b._files_root)], capture_output=True, text=True, timeout=10)
        assert child.returncode == 0
        assert json.loads(child.stdout) == ['synthetic verified\r\n\u2028original', 0]
        # A later successful observation is new authority, even for equal raw bytes.
        monkeypatch.setattr(env.p.core, 'retained_bodies', real_projection)
        b.capture(urgent=True); wait_for(lambda: b.settled and b.status == 'saved')
        assert EmergencyFiles(b._files_root).read(b.last_file)['entries'][0]['user'] == 'synthetic new original'
        env.window.message_input.clear(); b.capture(urgent=True)
        wait_for(lambda: b.settled and b.status == 'saved')
        assert EmergencyFiles(b._files_root).scan('0'*32) == ((), 0)
        assert prior.exists()
    finally:
        release.set()


def test_projection_reentry_requires_fresh_observation(product, monkeypatch):
    env = product(); select(env); b = env.p.emergency
    real = env.p.core.retained_bodies
    called = []
    def reenter():
        if not called:
            called.append(1)
            env.window.message_input.setText('synthetic reentrant new')
        return real()
    monkeypatch.setattr(env.p.core, 'retained_bodies', reenter)
    env.window.message_input.setText('synthetic first')
    b.capture(urgent=True)
    wait_for(lambda: b.settled and b.status == 'saved')
    assert EmergencyFiles(b._files_root).read(b.last_file)['entries'][0]['user'] == 'synthetic reentrant new'


@pytest.mark.parametrize('field,value', [('turn','f'*32), ('session',False), ('ticket',''),
                                        ('request_id',7), ('request_id',''), ('turn',None)])
def test_identity_rejected_at_each_trust_boundary(product, tmp_path, field, value):
    from hashlib import sha256
    from app.services.emergency_files import encode
    env = product(); select(env)
    good = saved_entry(env)
    files = EmergencyFiles(tmp_path / 'independent-private')
    session = uuid4().hex
    prior = files.publish(session, 1, [good])
    prior_snapshot = files.read(prior)
    bad = copy.deepcopy(good); bad['request'][field] = value
    with pytest.raises((ValueError, TypeError)):
        files.publish(session, 2, [bad])
    # Forge a valid checksum/name to exercise reader/scan independently of writer.
    payload = dict(type='puella-emergency', version=1, session=session, revision=2, entries=[bad])
    raw = encode(payload)
    path = files.root / f'{session}.0000000000000002.{sha256(raw).hexdigest()}.json'
    path.write_bytes(raw)
    with pytest.raises(IdentityContextIncomplete) as rejected:
        files.read(path)
    assert rejected.value.observation.issues == 1 and not rejected.value.observation.complete
    recovered, issues = files.scan('0'*32)
    assert issues == 1 and recovered == ((prior, prior_snapshot),)
    with pytest.raises(IdentityContextIncomplete):
        files.read(prior)  # complete correspondence cannot be claimed with an unreadable peer
    with pytest.raises((ValueError, TypeError)):
        reconcile(env.store.storage_location, bad)
    assert reconcile(env.store.storage_location, good) == 'ALREADY_SAVED'


@pytest.mark.parametrize('mutate', [
    lambda e: e['request'].clear(),
    lambda e: e['request'].update(revision=True),
    lambda e: e.update(key='editor:wrong'),
    lambda e: e.update(state='UNKNOWN'),
    lambda e: e.update(kind='input'),
])
def test_draft_required_identity_fields(mutate):
    e = draft(); mutate(e)
    with pytest.raises((ValueError, TypeError)):
        validate_entry(e)


def test_valid_v1_nullable_custody_and_input_request_schema():
    from app.services.emergency_files import validate_entries
    frozen = draft(); frozen['key'] = 'editor:None'; frozen['request']['revision'] = None
    validate_entry(frozen)
    unsent = draft(); unsent.update(kind='input', key='input:1', request=dict(submission=1, revision=0))
    validate_entry(unsent)
    accepted = copy.deepcopy(unsent)
    accepted.update(state='ACCEPTED_WAIT', target=dict(store='a'*32, character='test', conversation='b'*32))
    accepted['request'].update(request_id='synthetic-request', accepted_at_us=1)
    validate_entries([frozen, unsent, accepted])
    for field, value in [('accepted_at_us', True), ('request_id', None), ('revision', '1'), ('submission', 0)]:
        bad = copy.deepcopy(accepted); bad['request'][field] = value
        with pytest.raises((ValueError, TypeError)):
            validate_entry(bad)


@pytest.mark.parametrize('conflict', ['request_target', 'request_body', 'request_timestamp', 'ticket_turn', 'turn_ticket'])
def test_snapshot_rejects_cross_entry_identity_conflicts(product, tmp_path, conflict):
    env = product(); select(env)
    good = saved_entry(env)
    other = copy.deepcopy(good)
    if conflict.startswith('request_'):
        other = dict(key='input:1', kind='input', target=copy.deepcopy(good['target']),
                     request=dict(submission=1, revision=1, request_id=good['request']['request_id'],
                                  accepted_at_us=good['initial']['accepted_at_us']),
                     user=good['user'], assistant=None, initial=None, terminal=None, state='ACCEPTED_WAIT')
        if conflict == 'request_target': other['target']['conversation'] = 'f'*32
        elif conflict == 'request_body': other['user'] = 'synthetic different request'
        else: other['request']['accepted_at_us'] += 1
    elif conflict == 'ticket_turn':
        other['key'] = 'turn:'+'f'*32
        other['request']['turn'] = other['initial']['turn_id'] = other['terminal']['turn_id'] = 'f'*32
        other['request']['request_id'] = None
    else:
        other['request']['ticket'] = uuid4().hex
    validate_entry(other)  # individually plausible evidence still conflicts as one snapshot
    files = EmergencyFiles(tmp_path / 'private-cross-entry')
    with pytest.raises(ValueError):
        files.publish(uuid4().hex, 1, [good, other])
    path = files.publish(uuid4().hex, 1, [good])
    assert files.read(path)['entries'] == [good]
    assert reconcile(env.store.storage_location, good) == 'ALREADY_SAVED'


@pytest.mark.parametrize('change', ['other', 'back', 'same_identity_new_text', 'same_text_other_identity', 'dismiss'])
@pytest.mark.parametrize('failed', [False, True])
def test_export_notification_requires_exact_display_operation(product, tmp_path, monkeypatch, change, failed):
    from app.services import emergency_backup as module
    from app.services.unsaved_data_ux import QFileDialog
    env = product(); select(env); ux = env.p.ux; b = env.p.emergency
    a = BodySnapshot(('a',), 'synthetic A', 'synthetic export A')
    other = BodySnapshot(('a',) if change == 'same_identity_new_text' else ('b',),
                         'synthetic B', a.text if change == 'same_text_other_identity' else 'synthetic B')
    ux.inspect_external((a, other)); ux._select_body(0)
    entered, release = Event(), Event(); real = module.export_body
    def blocked(*args):
        entered.set(); assert release.wait(8)
        if failed: raise OSError('synthetic export unavailable')
        return real(*args)
    monkeypatch.setattr(module, 'export_body', blocked)
    path = tmp_path / 'first.txt'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **k: (str(path), 'Text'))
    try:
        ux.export_displayed(); wait_for(entered.is_set)
        ux.export_displayed()  # duplicate while same file operation owns completion
        if change == 'dismiss': ux.dialog.reject()
        else:
            ux._select_body(1)
            if change == 'back': ux._select_body(0)
        release.set(); wait_for(lambda: b.settled)
        assert ux.copy_status.text() == '' and not ux._exporting
        if not failed: assert path.read_bytes() == a.text.encode('utf-8')
        assert len(list(tmp_path.glob('first.txt'))) == (0 if failed else 1)
    finally:
        release.set()


def test_native_dialog_switch_and_export_completion_redelivery(product, tmp_path, monkeypatch):
    from app.services.unsaved_data_ux import QFileDialog
    env = product(); select(env); ux = env.p.ux; b = env.p.emergency
    a = BodySnapshot(('a',), 'synthetic A', 'synthetic A')
    other = BodySnapshot(('b',), 'synthetic B', 'synthetic B')
    ux.inspect_external((a, other)); ux._select_body(0)
    def choose(*args, **kwargs):
        ux._select_body(1)
        ux.export_displayed()  # native dialog reentry must not start a second job
        return str(tmp_path / 'a.txt'), 'Text'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', choose)
    callbacks = []
    real = b.export
    def export(path, body, callback):
        callbacks.append(callback)
        return real(path, body, callback)
    monkeypatch.setattr(b, 'export', export)
    ux.export_displayed(); wait_for(lambda: b.settled)
    assert (tmp_path / 'a.txt').read_bytes() == a.text.encode() and ux.copy_status.text() == ''
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **k: (str(tmp_path / 'b.txt'), 'Text'))
    ux.export_displayed()
    assert ux._exporting
    callbacks[0](True, None)  # old acknowledgement cannot release operation B
    assert ux._exporting and ux.copy_status.text() == ''
    wait_for(lambda: b.settled)
    assert (tmp_path / 'b.txt').read_bytes() == other.text.encode()
    assert '書出しと読戻しを確認' in ux.copy_status.text()


@pytest.mark.parametrize('mode', ['cancelled_cleanup', 'cancelled_cleanup_failed'])
def test_real_event_loop_cancelled_cleanup_keeps_same_protection_owner(tmp_path, mode):
    out = probe(tmp_path, mode)
    assert out['gui_ticks'] >= 3 and out['body_retained'] and out['same_owner'] and out['storage_closed']
    assert out['copy_exact'] and out['export_exact'] and out['warning'] and not out['quit_called']
    assert out['backup_verified'] == (mode == 'cancelled_cleanup')
    assert out['backup_failed'] == (mode == 'cancelled_cleanup_failed')
    if mode == 'cancelled_cleanup':
        recovered, issues = EmergencyFiles(tmp_path / 'PuellaPartnerEmergency').scan('0'*32)
        assert not issues and len(recovered) == 1
        assert recovered[0][1]['entries'][0]['user'].encode() == (tmp_path / 'recovered.txt').read_bytes()


def test_export_notification_return_loss_then_body_switch_does_not_rewrite(product, tmp_path, monkeypatch):
    from app.services import emergency_backup as module
    from app.services.unsaved_data_ux import QFileDialog
    env = product(); select(env); ux = env.p.ux; b = env.p.emergency
    a, other = BodySnapshot(('a',), 'A', 'synthetic A'), BodySnapshot(('b',), 'B', 'synthetic B')
    ux.inspect_external((a, other)); ux._select_body(0)
    calls, writes = [], []
    real_text, real_export = ux.copy_status.setText, module.export_body
    def notify(text):
        calls.append(text)
        real_text(text)
        if len(calls) == 1:
            raise RuntimeError('synthetic completion return loss')
    def export(*args):
        writes.append(1); return real_export(*args)
    monkeypatch.setattr(ux.copy_status, 'setText', notify)
    monkeypatch.setattr(module, 'export_body', export)
    path = tmp_path / 'return-loss.txt'
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **k: (str(path), 'Text'))
    ux.export_displayed()
    wait_for(lambda: b._notification is not None and calls)
    assert ux._exporting and not b.settled
    ux._select_body(1)
    wait_for(lambda: b.settled)
    assert writes == [1] and len(calls) == 1 and path.read_bytes() == a.text.encode()
    assert ux.copy_status.text() == '' and not ux._exporting


@pytest.mark.parametrize('conflict', ['request_turn', 'cross_ticket'])
def test_db_comparison_revalidates_each_frozen_snapshot_without_poisoning_valid_copy(product, conflict):
    env = product(); select(env); b = env.p.emergency
    e = saved_entry(env)
    disputed = saved_entry(env, 'synthetic independent disputed request') if conflict == 'cross_ticket' else e
    wait_for(lambda: not env.p.ux.snapshot().needs_attention)
    b.capture(urgent=True)
    wait_for_backup(env, lambda: b.settled and b.status == 'saved')
    files = EmergencyFiles(b._files_root)
    first = files.publish(uuid4().hex, 1, [e])
    second = files.publish(uuid4().hex, 1, [disputed])
    good, bad = files.read(first), files.read(second)
    if conflict == 'request_turn':
        bad['entries'][0]['request']['turn'] = 'f'*32
    else:
        other = copy.deepcopy(disputed); other['request']['ticket'] = uuid4().hex
        bad['entries'].append(other)
        validate_entry(other)
    b.recovery = ((first, good), (second, bad))
    b.show_recovery(); b.compare_recovery()
    good['entries'][0]['request']['turn'] = 'e'*32  # GUI copy changed after enqueue
    wait_for_backup(env, lambda: b.settled and b.comparison_results)
    assert b.comparison_results == ('ALREADY_SAVED',) + ('UNAVAILABLE',) * len(bad['entries'])
    assert not b.recovery_ready and not b._db_matches
    assert reconcile(env.store.storage_location, files.read(first)['entries'][0]) == 'ALREADY_SAVED'
    with sqlite3.connect(env.store.storage_location) as db:
        assert db.execute('SELECT count(*) FROM turns').fetchone() == (2 if conflict == 'cross_ticket' else 1,)
