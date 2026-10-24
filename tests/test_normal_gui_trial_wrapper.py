import json
from pathlib import Path
import subprocess
import sys
import pytest


@pytest.mark.parametrize('mode', ['direct', 'smoke-menu', 'smoke-delayed', 'smoke-text-only'])
def test_complete_wrapper_fake_windows_qt_store_speech_and_appclose(tmp_path, mode):
    smoke_route=mode!='direct'
    text_only=mode=='smoke-text-only'
    delayed=mode=='smoke-delayed'
    directory=tmp_path/'wrapper'
    result=subprocess.run([sys.executable,str(Path(__file__).with_name('normal_gui_wrapper_probe.py')),
        str(directory), *(['--smoke-route'] if smoke_route else []),
        *(['--text-only'] if text_only else []), *(['--delayed'] if delayed else [])],
        capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=95 if delayed else 28)
    (tmp_path/'stdout.log').write_text(result.stdout,encoding='utf-8')
    (tmp_path/'stderr.log').write_text(result.stderr,encoding='utf-8')
    assert result.returncode==0,(result.returncode,result.stdout,result.stderr)
    facts=json.loads((directory/'evidence/normal-gui-final-verification.json').read_text())
    assert facts['canonical_completed_results']==facts['store_turns']==facts['chat_workers']==1
    assert facts['succeeded_saved_body_equals_completed'] and facts['readback_connection_closed']
    assert all(facts['physical_cleanup'].values()) and all(facts['quit_boundary'].values())
    assert facts['response']['gui_contains_exact_final']
    delivery=facts['response']['speech_delivery']
    assert delivery['attempt']==1 and not delivery['exception_observed']
    assert delivery['text_only']==text_only
    if text_only:
        assert delivery['stage']=='voice_unavailable' and delivery['voice_resolved'] is False
        assert delivery['begin_returned'] is None and delivery['begin_owned'] is None
        assert not delivery['feed_returned'] and not delivery['finish_returned']
        assert facts['response']['speech_feed_calls']==facts['speech_requests']==facts['playback_starts']==0
    else:
        assert delivery['stage']=='finish_returned' and delivery['begin_owned']
        assert delivery['feed_returned'] and delivery['finish_returned']
        assert facts['response']['speech_feed_equals_final']
        assert facts['response']['speech_feed_calls']==1
        assert facts['generated_fake_wavs']==facts['speech_requests']==facts['playback_starts']>=1
    result=json.loads((directory/'probe-result.json').read_text())
    assert result['down_after_hold'] and result['send_clicks']==result['wire_calls']==1
    if smoke_route:
        assert result['reopened_seeded_main']
        assert result['ready_text_only']==result['request_text_only']==text_only
        assert result['voice_resolved']==(not text_only)
        if not text_only:
            assert result['begin_calls']==1 and result['begin_accepted']
    if delayed:
        assert result['fake_wait_seconds']>=65
    states=[json.loads(p.read_text()) for p in sorted((directory/'evidence').glob('gui-send-state-*.json'))]
    events=states[-1]['events']
    mouse=[event for event in events if event['event'] in {'mouse_press','mouse_release'}]
    assert len(mouse)==2 and all(event['mouse_button']=='left' and event['pointer_inside'] for event in mouse)
    assert not mouse[0]['button_down'] and mouse[1]['button_down']
    assert all(event['activation_text_only']==text_only for event in mouse)
    assert all(event['speech_start_ready']==(not text_only) for event in mouse)
    assert states[-1]['latest']['speech_delivery']==delivery
    assert sum(event['event']=='clicked' for event in events)==1
    assert any(event['event']=='receipt' and event['has_request'] for event in events)
