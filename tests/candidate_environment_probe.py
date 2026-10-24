"""Fresh dependency import -> real reader/strict audit dispatch, without creating a Git child."""
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from scripts.pin_preparation_guard import PreparationAudit, PreparationDenied, PreparationProgress, PreparationPhase


def run(mode, directory):
    assert sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode
    assert directory.is_relative_to(Path(os.environ['PUELLA_NATIVE_FIXTURE_ROOT']))
    assert mode in {'after', 'invalid'}
    assert 'PySide6' not in sys.modules and 'app.services.emergency_files' not in sys.modules
    os.environ['PATH'] = PreparationAudit.git_environment()['PATH']
    before = os.environ['PATH']
    # Same dependency chain as helper DEPENDENCIES; no native privacy instance.
    from app.services import emergency_files
    import PySide6
    from app.smoke import local_identity_candidate as local
    from app.smoke.offline_identity_pin import read_offline_pin
    after = os.environ['PATH']
    assert after != before
    assert str(Path(PySide6.__file__).parent) + os.pathsep + before == after
    directory.mkdir()
    repo, output = directory/'synthetic-repo', directory/'synthetic-repo/outputs/diagnostics'
    output.mkdir(parents=True)
    policy = PreparationAudit(str(repo),str(output))
    model = local.LocalIdentityCandidate('proj_SYNTHETIC_FRESH_IMPORT')
    candidate = repo/local.RELATIVE_PATH
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b'{}' if mode == 'invalid' else local._bytes(model.record()))
    records={}
    progress=PreparationProgress(lambda name,record:records.setdefault(name,record))
    progress.enter(PreparationPhase.CANDIDATE)
    calls=[]
    def fake_run(command, *, env, capture_output, timeout):
        # Use the real _git arguments/env and Windows CPython audit payload
        # representation. NativeTestGuard remains active; no Popen is invoked.
        assert capture_output is True and timeout==10
        tail=tuple(command[3:])
        call=dict(read_tail=tail,env_matches_fixed=env==policy.git_environment())
        calls.append(call)
        policy('subprocess.Popen',(None,subprocess.list2cmdline(command),None,env))
        if tail==('rev-parse','--show-toplevel'):
            return SimpleNamespace(returncode=0,stdout=os.fsencode(repo)+b'\n')
        if tail==('check-ignore','-v','--',local.RELATIVE_PATH):
            return SimpleNamespace(returncode=0,stdout=b'.gitignore:6:outputs/\t'+local.RELATIVE_PATH.encode()+b'\n')
        if tail==('ls-files','--error-unmatch','--',local.RELATIVE_PATH):
            return SimpleNamespace(returncode=1,stdout=b'')
        raise AssertionError('unexpected command')
    # Replace only this module's dispatcher, not subprocess globally or a guard.
    local.subprocess=SimpleNamespace(run=fake_run,SubprocessError=subprocess.SubprocessError)
    outcome='SUCCEEDED'
    try:
        pin=read_offline_pin(repo)
        assert pin.candidate==model
    except PreparationDenied:
        outcome='PREPARATION_DENIED'
    except local.CandidateError:
        outcome='INVALID_CANDIDATE'
    facts=dict(mode=mode,first_dependency_import_changed_path=True,git_dispatches=len(calls),
        dispatch_environment_matches_fixed=[c['env_matches_fixed'] for c in calls],
        outcome=outcome,t0_state=progress.t0_state.value,clock_calls=0,
        native_git_children=0,real_helper_invocations=0,real_identity_credential_api=0,
        application_path_preserved=os.environ['PATH']==after)
    (directory/'result.json').write_text(json.dumps(facts,indent=2),encoding='utf-8')
    print(json.dumps(facts),flush=True)
    if mode=='invalid':
        assert outcome=='INVALID_CANDIDATE' and len(calls)==3 and all(c['env_matches_fixed'] for c in calls)
    else:
        assert outcome=='SUCCEEDED' and len(calls)==3 and all(c['env_matches_fixed'] for c in calls)
    assert progress.t0_state.value=='NOT_STARTED_CONFIRMED'
    return 0


if __name__=='__main__':
    raise SystemExit(run(sys.argv[1],Path(sys.argv[2])))
