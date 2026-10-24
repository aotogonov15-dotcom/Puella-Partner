import json
from pathlib import Path
import subprocess
import sys


def test_complete_wrapper_fake_windows_qt_store_speech_and_appclose(tmp_path):
    directory=tmp_path/'wrapper'
    result=subprocess.run([sys.executable,str(Path(__file__).with_name('normal_gui_wrapper_probe.py')),
        str(directory)],capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=28)
    (tmp_path/'stdout.log').write_text(result.stdout,encoding='utf-8')
    (tmp_path/'stderr.log').write_text(result.stderr,encoding='utf-8')
    assert result.returncode==0,(result.returncode,result.stdout,result.stderr)
    facts=json.loads((directory/'evidence/normal-gui-final-verification.json').read_text())
    assert facts['canonical_completed_results']==facts['store_turns']==facts['chat_workers']==1
    assert facts['succeeded_saved_body_equals_completed'] and facts['readback_connection_closed']
    assert all(facts['physical_cleanup'].values()) and all(facts['quit_boundary'].values())
    assert facts['response']['gui_contains_exact_final'] and facts['response']['speech_feed_equals_final']
    result=json.loads((directory/'probe-result.json').read_text())
    assert result['down_after_hold'] and result['send_clicks']==result['wire_calls']==1
    states=[json.loads(p.read_text()) for p in sorted((directory/'evidence').glob('gui-send-state-*.json'))]
    events=states[-1]['events']
    mouse=[event for event in events if event['event'] in {'mouse_press','mouse_release'}]
    assert len(mouse)==2 and all(event['mouse_button']=='left' and event['pointer_inside'] for event in mouse)
    assert not mouse[0]['button_down'] and mouse[1]['button_down']
    assert sum(event['event']=='clicked' for event in events)==1
    assert any(event['event']=='receipt' and event['has_request'] for event in events)
