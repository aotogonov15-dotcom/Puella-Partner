"""Real parent stdout/stderr pipes and Win32 handles; no real private data."""
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

SENTINEL=b'SYNTHETIC_PRIVATE_BOUNDARY_SENTINEL'


@pytest.fixture(name='tmp_path')
def short_case_directory(tmp_path_factory):
    return tmp_path_factory.mktemp('l')


@pytest.mark.parametrize('case',['success','shutdown','cli_shutdown','import_error','partial','timeout','return_error','unknown','capture_unknown','setup_unknown'])
def test_cold_parent_console_and_inherited_child_are_protected(tmp_path,case):
    probe=Path(__file__).with_name('tts_launch_boundary_probe.py')
    directory=tmp_path/case
    with subprocess.Popen([sys.executable,'-B',str(probe),case,str(directory)],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE) as child:
        unknown=case in {'unknown','capture_unknown','setup_unknown'}
        if unknown:
            deadline=time.monotonic()+20
            while not(directory/'unknown-ready').exists() and child.poll()is None and time.monotonic()<deadline:
                time.sleep(.01)
            blocked=child.poll()is None and (directory/'unknown-ready').exists()
            (directory/'end-fixture').write_bytes(b'controller ends synthetic fixture')
            out,err=child.communicate(timeout=10)
            (tmp_path/(case+'-stdout.bin')).write_bytes(out)
            (tmp_path/(case+'-stderr.bin')).write_bytes(err)
            assert blocked and not(directory/'facts.json').exists()
            assert child.returncode==2
            assert b'PUBLIC_FINAL_WITNESS'not in out+err
        else:
            try:out,err=child.communicate(input=b'CONFIRM\n',timeout=25)
            except subprocess.TimeoutExpired:
                child.kill();out,err=child.communicate(timeout=10)
                (tmp_path/(case+'-stdout.bin')).write_bytes(out)
                (tmp_path/(case+'-stderr.bin')).write_bytes(err)
                pytest.fail('boundary fixture TIMEOUT, killed and reaped')
            (tmp_path/(case+'-stdout.bin')).write_bytes(out)
            (tmp_path/(case+'-stderr.bin')).write_bytes(err)
            assert child.returncode==0
            facts=json.loads((directory/'facts.json').read_bytes())
            assert facts['private_recorded'] and facts['outer_custody_returned']
            assert facts['qt_imported']==(case!='import_error')
            assert facts['result']['outer_returned']
            assert facts['result']['status']==('SUCCEEDED'if case in {'success','shutdown','cli_shutdown'}else'STOPPED')
            assert facts['real_sid_acl_gpu_model']==0
            public_only=out in (b'PUBLIC_NATIVE_WITNESS\nPUBLIC_FINAL_WITNESS\r\n',
                                b'PUBLIC_NATIVE_WITNESS\nPUBLIC_FINAL_WITNESS\n')
            if case=='cli_shutdown':
                lines=out.splitlines()
                records=[json.loads(line)for line in lines[:-2]]
                public_only=(lines[-2:]==[b'PUBLIC_NATIVE_WITNESS',b'PUBLIC_FINAL_WITNESS']
                    and records==[dict(phase='recipe_ready'),dict(phase='before_recipe'),
                                  dict(phase='private_recipe_started'),
                                  dict(status='SUCCEEDED',physical_return=True,resealed=True,outer_returned=True)])
            no_errors=not err
            assert public_only and no_errors, 'unexpected output retained privately'
            if case in {'shutdown','cli_shutdown'}:assert (directory/'shutdown-observed').read_bytes()==b'callback completed'
        # Never include private buffers in an assertion message or tool output.
        (tmp_path/(case+'-stdout.bin')).write_bytes(out)
        (tmp_path/(case+'-stderr.bin')).write_bytes(err)
        no_private_output=SENTINEL not in out+err and b'SYNTHETIC_PRIVATE_CHILD_BOUNDARY'not in out+err
        assert no_private_output, 'boundary violation retained privately'
        readers=[getattr(child,key,None)for key in ('_stdout_thread','_stderr_thread')]
        assert all(t is None or not t.is_alive()for t in readers)
    assert child.stdin.closed and child.stdout.closed and child.stderr.closed


def test_reviewed_dependency_sets_cannot_lose_files_or_add_gui_to_worker(tmp_path):
    from app.smoke.tts_first_trial_coordinator import check_dependency_sets,TrialStopped
    parent=tmp_path/'QtCore.pyd';worker=tmp_path/'worker.py'
    recipe=dict(parent_site=str(tmp_path),parent_files=[dict(path=str(parent))],
        plan=dict(files=[dict(path=str(worker),role='source')]),
        dependency_sets=dict(parent=[str(parent)],worker=[str(worker)]))
    check_dependency_sets(recipe)
    recipe['plan']['files']=[]
    with pytest.raises(TrialStopped):check_dependency_sets(recipe)
    path=tmp_path/'PySide6/Qt6Core.dll'
    recipe['plan']['files']=[dict(path=str(path),role='dll')]
    recipe['dependency_sets']['worker']=[str(path)]
    with pytest.raises(TrialStopped):check_dependency_sets(recipe)


def test_cli_rejects_ordinary_python_before_recipe_or_resources(monkeypatch,capsys):
    import importlib.util
    from types import SimpleNamespace
    path=Path(__file__).resolve().parents[1]/'scripts/run_real_tts_first_trial.py'
    spec=importlib.util.spec_from_file_location('launch_entry_unit',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    monkeypatch.setattr(module,'sys',SimpleNamespace(flags=SimpleNamespace(isolated=0,no_site=0),
                                                    dont_write_bytecode=True))
    assert module.main()==2
    assert json.loads(capsys.readouterr().out)['status']=='ISOLATED_NO_SITE_NO_BYTECODE_REQUIRED'
