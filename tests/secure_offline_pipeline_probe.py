"""One synthetic pin -> fresh bootstrap child -> issuer -> normal Qt -> close.

Only test globals supply synthetic source pins. Installed source stays sealed.
Native Privacy/identity, Git dispatch, UTC and the SDK boundary are substitutes;
SQLite/Registry algorithms, bootstrap child, product owners and Qt are real.
Every Python entry runs behind the existing pre-import NativeTestGuard.
"""
import ast
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.models import model_capacity
from app.smoke import authority, live_admission, live_execution as live
from app.smoke import scoped_activation as scoped, offline_identity_pin, local_identity_candidate
from app.smoke import windows_user_credential as user
from app.smoke.budget import RequestBudget
from app.smoke.responses_transport import ResponsesTransportError
from scripts import bounded_trial_initialize, scoped_live_trial, normal_gui_trial_observer as observer
from synthetic_windows_privacy import SYNTHETIC_SID, privacy_for_root


REPO = Path(__file__).resolve().parents[1]
VALUE = 'synthetic-enrollment-and-sdk-value-only'
CLOCK_TYPE = live_admission.AdmissionClock


def setup(patch, config):
    from app.services import emergency_files
    fixture = Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT'])
    home = Path(config['home'])
    scope = scoped.ScopedTrialConditions.from_record(config['pin'])
    patch.setattr(emergency_files, 'WindowsPrivacy', privacy_for_root(fixture))
    patch.setattr(authority, 'AUTHORITY_ROOT', Path(config['authority']))
    patch.setattr(live, 'AUTHORITY_ROOT', Path(config['authority']))
    # Guard still denies the fixed real authority. Restore ONLY this method's
    # exact AST for the explicit synthetic authority; all I/O stays guarded.
    tree = ast.parse((REPO/'app/smoke/authority.py').read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='OfflineAuthority')
    begin = next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=='begin')
    namespace = dict(authority.__dict__)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[begin],type_ignores=[])),
                 'exact-synthetic-authority-begin','exec'),namespace)
    patch.setattr(authority.OfflineAuthority,'begin',namespace['begin'])
    now = datetime.fromisoformat(scope.not_before.replace('Z','+00:00')).timestamp()
    clock = lambda: CLOCK_TYPE(wall=lambda:now,steady=lambda:100)
    patch.setattr(live_admission,'AdmissionClock',clock)
    patch.setattr(live,'AdmissionClock',clock)
    model_capacity.CAPACITY_CLOCK.__init__(wall=lambda:now,steady=lambda:100)
    patch.setattr(user,'_read_windows_user_identity',lambda operation='resume':SYNTHETIC_SID)
    from scripts.pin_preparation_guard import PreparationAudit
    policy=PreparationAudit(str(home/'repo'),str(home/'repo/outputs/evidence'))
    original_run=subprocess.run
    git_calls=[]
    def dispatch(command, **kwargs):
        if command[0] != r'C:\Program Files\Git\cmd\git.exe':
            return original_run(command,**kwargs)
        policy('subprocess.Popen',(None,subprocess.list2cmdline(command),None,kwargs['env']))
        git_calls.append(tuple(command[3:]))
        tail=tuple(command[3:])
        if tail==('rev-parse','--show-toplevel'):
            return SimpleNamespace(returncode=0,stdout=os.fsencode(home/'repo')+b'\n')
        if tail==('check-ignore','-v','--','outputs/live-trial-local/identity-candidate.json'):
            return SimpleNamespace(returncode=0,stdout=b'.gitignore:1:outputs/\toutputs/live-trial-local/identity-candidate.json\n')
        if tail==('ls-files','--error-unmatch','--','outputs/live-trial-local/identity-candidate.json'):
            return SimpleNamespace(returncode=1,stdout=b'')
        raise AssertionError('unexpected synthetic Git')
    patch.setattr(subprocess,'run',dispatch)
    reader=offline_identity_pin.read_offline_pin
    patch.setattr(offline_identity_pin,'read_offline_pin',lambda _:reader(home/'repo'))
    patch.setattr(scoped,'_APPROVED_SCOPE',scope)
    patch.setattr(scoped,'_APPROVED_OPERATIONS',frozenset({'initialize'}))
    # Retain the guard's actual environment; exercise clears on test-only maps.
    patch.setattr(scoped_live_trial,'os',SimpleNamespace(environ={}))
    patch.setattr(observer,'os',SimpleNamespace(environ={},fsync=os.fsync))
    patch.setattr(bounded_trial_initialize,'os',SimpleNamespace(environ={},fsync=os.fsync))
    return scope,git_calls


def bootstrap(config_path, arguments):
    config=json.loads(config_path.read_text())
    with pytest.MonkeyPatch.context() as patch:
        scope,_=setup(patch,config)
        sys.argv=['synthetic-bootstrap',*arguments]
        result=bounded_trial_initialize.main()  # Exact restore/Store/Settings/readback.
        assert result==0
        (config_path.parent/'bootstrap-child-result.json').write_text(json.dumps(dict(
            pid=os.getpid(),result=result,synthetic_only=True,store_settings_physical_return=True)))
        return result


def run(home, mode):
    assert home.is_relative_to(Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT']))
    home.mkdir()
    from PySide6.QtCore import Qt,QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication,QFileDialog
    from test_new_gui_trial_preparation import fixture_helper
    from app.smoke import paths as path_module
    from app.services import emergency_files
    source=(REPO/'app/smoke/scoped_activation.py').read_bytes()
    facts=dict(synthetic_only=True,mode=mode,helper=0,t0=0,initialize=0,issue=0,
        gui=0,send_clicks=0,wire_calls=0,credential_registration=0,credential_send=0,
        native_dacl_verified=False,real_api_sends=0,failures=[],stage='preparation')
    with pytest.MonkeyPatch.context() as patch:
        original_run,original_audit,canonical=subprocess.run,sys.addaudithook,path_module._canonical_directory
        module,out,clock_calls,_=fixture_helper(home,patch,'none',sid=SYNTHETIC_SID,value=VALUE)
        module.TRIAL='d'*32 if mode=='completed' else 'e'*32
        confirmation=out/'current-user-management-confirmation.json'
        management=json.loads(confirmation.read_text(encoding='utf-8'))
        confirmation.write_text(json.dumps(dict(management,trial=module.TRIAL)),encoding='utf-8')
        assert module.main()==0
        facts.update(helper=1,t0=1)
        assert len(clock_calls)==2  # T0 once; management timestamp is separate.
        patch.setattr(subprocess,'run',original_run)
        patch.setattr(sys,'addaudithook',original_audit)
        patch.setattr(path_module,'_canonical_directory',canonical)
        config=dict(home=str(home),authority=str(module.AUTHORITY),pin=json.loads((out/'complete-pin.private.json').read_text()))
        config_path=home/'synthetic-config.json';config_path.write_text(json.dumps(config))
        scope,git_calls=setup(patch,config)
        observer.EVIDENCE=home/'observations';observer.EVIDENCE.mkdir()
        observer.AUTHORITY=module.AUTHORITY
        # An isolated fixture base, not the external authority or a real grant.
        a=module.AUTHORITY
        base=dict(kind=authority.KIND,real_api_authorized=False,path=str(a),
            parent_identity=authority.identity(a.parent),identity=authority.identity(a),
            registry_identity=authority.identity(a/'registry.sqlite3'))
        (a/'authority.json').write_bytes(RequestBudget._bytes(base))
        routed=subprocess.run
        bootstrap_results=[]
        def children(command,**options):
            if command[1:4]!=['-B','-m','scripts.bounded_trial_initialize']:
                return routed(command,**options)
            # Native guard bootstraps this new PID before imports. Only the
            # synthetic pin/Mock identity are supplied by this test entry.
            env=dict(options['env'])
            env.update({k:os.environ[k] for k in ('PUELLA_NATIVE_TEST_ROOT','PUELLA_NATIVE_FIXTURE_ROOT')})
            child=original_run([sys.executable,'-B',str(Path(__file__)),
                '--bootstrap',str(config_path),*command[-3:]],**{**options,'env':env})
            bootstrap_results.append(child.returncode)
            return child
        patch.setattr(subprocess,'run',children)
        def operation(name):
            # Read the helper-produced literal assignment nodes, never activate
            # the installed source. Actual operation guards do the judgement.
            text=(out/(name+'.source.py')).read_text(encoding='utf-8')
            tree=ast.parse(text)
            nodes=[n for n in tree.body if isinstance(n,ast.AnnAssign)
                   and isinstance(n.target,ast.Name) and n.target.id in {'_APPROVED_SCOPE','_APPROVED_OPERATIONS'}]
            namespace=dict(scoped.__dict__)
            exec(compile(ast.Module(body=nodes,type_ignores=[]),'synthetic-pin-only','exec'),namespace)
            assert namespace['_APPROVED_SCOPE']==scope and namespace['_APPROVED_OPERATIONS']==frozenset({name})
            patch.setattr(scoped,'_APPROVED_SCOPE',namespace['_APPROVED_SCOPE'])
            patch.setattr(scoped,'_APPROVED_OPERATIONS',namespace['_APPROVED_OPERATIONS'])
            assert scoped.require_scoped_operation(name)==scope
            for other in {'initialize','issue','resume'}-{name}:
                with pytest.raises(ResponsesTransportError):scoped.require_scoped_operation(other)
        def acquire_registration(proof,lease):
            assert proof is None
            facts['credential_registration']+=1
            return VALUE
        def acquire_send(proof,lease):
            assert proof.slot==1
            facts['credential_send']+=1
            return VALUE
        patch.setattr(user,'windows_user_enrollment_source',lambda selection:live.ScopedCredentialAdapter(
            selection,acquire_registration,source_id=scoped.WINDOWS_USER_SOURCE))
        patch.setattr(user,'windows_user_credential_source',lambda:live.ScopedCredentialAdapter(
            scope.credentials,acquire_send,source_id=scoped.WINDOWS_USER_SOURCE))
        operation('initialize')
        facts['initialize']+=1
        exceptions=[]
        def trace(frame,event,arg):
            if event=='exception' and frame.f_globals.get('__name__','').startswith(('app.smoke','scripts.')):
                exceptions.append(dict(module=frame.f_globals.get('__name__'),line=frame.f_lineno,kind=arg[0].__name__))
            return trace
        sys.settrace(trace)
        try:
            assert observer.run('initialize')==0 and bootstrap_results==[0]
        except BaseException:
            (home/'initialize-failure.json').write_text(json.dumps(dict(facts=facts,exceptions=exceptions[-35:]),indent=2))
            raise
        finally:
            sys.settrace(None)
        assert json.loads((home/'bootstrap-child-result.json').read_text())['pid']!=os.getpid()
        facts['bootstrap_child_returned']=True
        operation('issue')
        facts['issue']+=1
        exceptions.clear();sys.settrace(trace)
        try:
            assert observer.run('issue')==0
        except BaseException:
            (home/'issue-failure.json').write_text(json.dumps(dict(facts=facts,exceptions=exceptions[-35:]),indent=2))
            raise
        finally:
            sys.settrace(None)
        grant_path=a/scope.trial_id/'execution-authorization.json'
        grant_before=grant_path.read_bytes()
        with pytest.raises(ResponsesTransportError):scoped.issue_scoped_trial()
        assert grant_path.read_bytes()==grant_before
        facts['duplicate_issue_refused']=True
        operation('resume')
        from app.services.offline_responses import FakeClient
        import openai,httpx
        clients=[]
        class FakeSdk(FakeClient):
            def __init__(self,**options):
                assert options['api_key']==VALUE and options['max_retries']==0 and options['timeout']==60
                assert options['project']==scope.credentials.project_id
                super().__init__(record_requests=False)
                self.http=options['http_client'];self.closed=False;clients.append(self)
            def stream(self,**options):
                facts['wire_calls']+=1
                assert options['model']=='gpt-5-mini' and options['store'] is False
                assert options['truncation']=='disabled' and options['reasoning']=={'effort':'minimal'}
                assert options['max_output_tokens']==4096
                if mode=='timeout':
                    raise openai.APITimeoutError(request=httpx.Request('POST','https://api.openai.com/v1/responses'))
                return super().stream(**options)
            def close(self):
                self.http.close();self.closed=True
        patch.setattr(openai,'OpenAI',FakeSdk)
        app,timer,database=None,None,None  # Resume creates the only QApplication.
        owned=[]
        # Preserve the real function/code module for the wrapper's profile.
        # A second profile observes its return without replacing composition.
        original_setprofile=sys.setprofile
        def setprofile(profile):
            if profile is None:
                original_setprofile(None);return
            def both(frame,event,arg):
                nonlocal app,timer,database
                profile(frame,event,arg)
                if (event=='return' and frame.f_globals.get('__name__')=='app.smoke.scoped_activation'
                        and frame.f_code.co_name=='compose_scoped_trial' and isinstance(arg,tuple)):
                    owned.extend(arg)
                    app=arg[0].product_composition.app
                    database=arg[0].product_composition.store.storage_location
                    assert app.platformName()=='windows'
                    sys.settrace(None)
                    timer=QTimer(app);timer.setInterval(10);timer.timeout.connect(tick);timer.start()
            original_setprofile(both)
        patch.setattr(sys,'setprofile',setprofile)
        destination=home/'settled-draft.txt';draft='synthetic unsent draft after completed turn'
        patch.setattr(QFileDialog,'getSaveFileName',lambda *_:(str(destination),''))
        facts['stage']='startup'
        def tick():
            try:
                if not owned:return
                window,close=owned[:2];startup=window.persistent_startup;p=window.persistence_product
                if facts['stage']=='startup' and startup.settings is not None and startup._start_result is not None:
                    if startup.page=='title':QTest.mouseClick(startup.title_screen.enter,Qt.MouseButton.LeftButton)
                    startup.select_character(startup.profiles['smoke-test'],text_only=False)
                    facts['stage']='ready'
                elif facts['stage']=='ready' and startup.sending_ready:
                    QTest.keyClicks(window.message_input,'synthetic secure pipeline greeting')
                    QTest.mouseClick(window.send_button,Qt.MouseButton.LeftButton)
                    facts['send_clicks']+=1;facts['stage']='response'
                elif facts['stage']=='response':
                    if mode=='completed' and (observer.EVIDENCE/'gui-response-verification.json').is_file():
                        window.message_input.setText(draft)
                        window.close()
                        if not close.is_closing:QTest.mouseClick(p.ux.begin_close_button,Qt.MouseButton.LeftButton)
                        assert close.is_closing
                        p.ux.inspect();facts['stage']='draft'
                    elif (mode=='timeout' and facts['wire_calls']==1 and window.chat_quiescent
                            and window._chat_service.observe_client_cleanup()[0]==0
                            and not p.core.observe().unresolved_logical_tickets):
                        window.close()
                        if not close.is_closing:QTest.mouseClick(p.ux.begin_close_button,Qt.MouseButton.LeftButton)
                        facts['stage']='closing'
                elif facts['stage']=='draft' and p.ux.save_draft_button.isEnabled():
                    assert not window.send_button.isEnabled() and p.editor.retained_values()
                    before=p.editor._intent
                    window.send_current_message()
                    assert p.editor.last_submit_status==('rejected','closed') and p.editor._intent is before
                    facts['close_rejects_submit']=True
                    QTest.mouseClick(p.ux.save_draft_button,Qt.MouseButton.LeftButton)
                    facts['stage']='closing'
            except Exception as error:
                facts['failures'].append(dict(stage=facts['stage'],kind=type(error).__name__,line=error.__traceback__.tb_lineno))
                (home/'failure.json').write_text(json.dumps(facts));timer.stop()
        facts['gui']+=1
        exceptions.clear();sys.settrace(trace)
        try:
            result=observer.run('resume')
        except BaseException:
            (home/'resume-failure.json').write_text(json.dumps(dict(facts=facts,exceptions=exceptions[-35:]),indent=2))
            raise
        finally:
            sys.settrace(None)
        timer.stop()
        final=json.loads((observer.EVIDENCE/'normal-gui-final-verification.json').read_text())
        assert facts['send_clicks']==facts['wire_calls']==facts['credential_send']==1
        assert facts['credential_registration']==1 and all(client.closed for client in clients)
        assert all(final['physical_cleanup'].values()) and all(final['quit_boundary'].values())
        assert final['event_loop_return']==0 and not facts['failures']
        if mode=='completed':
            assert result==0 and final['succeeded_saved_body_equals_completed']
            assert destination.read_bytes()==draft.encode()
            facts.update(draft_formally_saved=True,completed_succeeded_display_saved=True,
                         final_only_fake_speech=True,normal_appclose=True)
        else:
            assert result==2 and final['canonical_completed_results']==final['speech_requests']==0
            with closing(sqlite3.connect(database.as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
                assert db.execute('SELECT status,assistant_text FROM turns').fetchall()==[('FAILED',None)]
            facts.update(simulated_timeout_no_retry=True,normal_appclose=True)
        with closing(sqlite3.connect((Path(scope.root)/'request-budget.sqlite3').as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
            assert db.execute('SELECT id,consumed FROM slots').fetchall()==[(1,1)]
            assert db.execute('SELECT count(*) FROM trial_requests').fetchone()==(1,)
        with closing(sqlite3.connect((a/scope.trial_id/'request-budget.sqlite3').as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
            assert db.execute('SELECT id,consumed FROM slots').fetchall()==[(1,1)]
        facts.update(root_external_single_slot_spent=True,all_cleanup_returned=True,
                     git_fixed_environment=True,git_read_checks=len(git_calls),source_unchanged=True)
        assert (REPO/'app/smoke/scoped_activation.py').read_bytes()==source
        (home/'result.json').write_text(json.dumps(facts,indent=2))
        print(json.dumps(facts),flush=True)
    return 0


if __name__=='__main__':
    if sys.argv[1]=='--bootstrap':
        raise SystemExit(bootstrap(Path(sys.argv[2]),sys.argv[3:]))
    raise SystemExit(run(Path(sys.argv[1]),sys.argv[2]))
