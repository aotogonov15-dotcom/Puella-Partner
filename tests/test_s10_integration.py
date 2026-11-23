"""Normal GUI composition over NativePeer with explicit modelled resources only."""
from dataclasses import replace
import builtins
import subprocess
from threading import Event

import pytest

from app.normal.audio import AudioPipeline
from app.normal.controller import NormalController
from app.normal.irodori_launch import VoiceSnapshot, synthetic_launch_spec
import app.normal.native_peer as native_module
from app.normal.native_peer import offline_native_peer_factory
from app.normal.storage import NormalTarget
from app.normal.window import NormalWindow
from test_normal_window import no_live_io
from test_s1_gui import wait
from normal_test_setup import ensure_mains
from test_s8_audio import Player


@pytest.fixture
def connected(qapp,tmp_path,monkeypatch):
    def denied(*args,**kwargs):
        raise AssertionError('real Native/process/model I/O prohibited')
    monkeypatch.setattr(subprocess,'Popen',denied)
    monkeypatch.setattr(native_module,'_load_win32_primitives',denied)
    original_import=builtins.__import__
    def imported(name,*args,**kwargs):
        if name.split('.')[0] in {'irodori_tts','torch','transformers','huggingface_hub','silentcipher','audioseal'}:
            raise AssertionError('real TTS dependency prohibited')
        return original_import(name,*args,**kwargs)
    monkeypatch.setattr(builtins,'__import__',imported)
    made,peers,releases=[],[],[]
    def make(root=None, *, mode="fake", backend_factory=None, managed_voice_factory=None):
        target=NormalTarget.prepare(root or tmp_path/str(len(made)),create=root is None)
        player=Player()
        def audio_factory(root,**kwargs):
            return AudioPipeline(root,player_factory=lambda **kw:player,**kwargs)
        managed_voice = None if managed_voice_factory is None else managed_voice_factory(target)
        c=NormalController(target,mode=mode,backend_factory=backend_factory,managed_voice=managed_voice,
                           audio_factory=audio_factory,close_timeout=.03)
        w=NormalWindow(c)
        made.append((c,w,player))
        wait(qapp,c.idle_boundary)
        ensure_mains(qapp,c)
        w.show()
        return c,w,player
    def peer_factory(spec):
        peer=offline_native_peer_factory(spec)
        peers.append(peer)
        return peer
    make.peers,make.releases,make.peer_factory=peers,releases,peer_factory
    yield make
    for release in releases:
        release.set()
    for c,w,player in made:
        player.auto_release=True
        player.release_failed=False
        player.release()
        c.timer.start()
        c.begin_close()
        c.retry_audio_cleanup()
        wait(qapp,lambda:c.state=='closed',timeout=8)
        w.hide()
        w.deleteLater()
    assert all(peer.returned for peer in peers)


def bind(c,connected,*,model='synthetic-a',voices=None):
    spec=synthetic_launch_spec(model_id=model,output_root=c.storage.target.root/'audio')
    assert c.configure_irodori(spec,voices,peer_factory=connected.peer_factory)
    return spec


def ready(qapp,c,w):
    w.audio_toggle_button.click()
    wait(qapp,lambda:c.audio.ready,timeout=5)
    assert not c.api_enabled


def send(qapp,c,w,text='S10の合成会話です。'):
    w.editor.setPlainText(text)
    w.send_button.click()
    wait(qapp,c.idle_boundary,timeout=6)
    assert c.snapshot.turns[-1].status=='SUCCEEDED'
    return c.snapshot.turns[-1].assistant


def test_production_candidate_stays_closed_without_native_or_model_access(qapp,connected):
    c,w,player=connected()
    assert not w.audio_source_box.model().item(2).isEnabled()
    spec=synthetic_launch_spec(output_root=c.storage.target.root/'audio')
    assert c.configure_irodori(spec)
    assert not connected.peers and c.audio.physically_closed
    w.audio_toggle_button.click()
    wait(qapp,lambda:not c.audio.busy)
    assert not c.audio.ready and 'CLOSED' in w.audio_status.text()
    reply=send(qapp,c,w)
    assert reply and not player.started and not connected.peers and c.can_send


def test_modelled_native_stream_save_and_audio_only_stop(qapp,connected):
    c,w,player=connected()
    bind(c,connected)
    ready(qapp,c,w)
    reply=send(qapp,c,w)
    wait(qapp,lambda:player.active is not None)
    assert c.can_send and w.stop_button.isEnabled()
    w.stop_button.click()
    wait(qapp,lambda:not c.audio.can_stop)
    assert c.snapshot.turns[-1].assistant==reply
    assert c.snapshot.turns[-1].status=='SUCCEEDED'
    assert not list(c.storage.target.root.rglob('*.wav'))


def test_model_and_voice_revision_switch_wait_for_return_and_reprepare(qapp,connected):
    c,w,player=connected()
    first=bind(c,connected)
    ready(qapp,c,w)
    send(qapp,c,w)
    wait(qapp,lambda:bool(connected.peers))
    previous=connected.peers[0]
    revision=c.audio.synthesizer_revision
    second=synthetic_launch_spec(model_id='synthetic-b',output_root=c.storage.target.root/'audio')
    assert not c.configure_irodori(second,peer_factory=connected.peer_factory)
    c.disable_audio()
    wait(qapp,lambda:c.can_configure_audio,timeout=6)
    assert previous.returned
    assert c.configure_irodori(second,peer_factory=connected.peer_factory)
    assert c.audio.synthesizer_revision!=revision
    ready(qapp,c,w)
    assert len(connected.peers)==2
    send(qapp,c,w)
    assert c.audio.ready


def test_character_voice_settings_are_isolated_and_old_claim_returns(qapp,connected):
    c,w,player=connected()
    characters=[x.character_id for x in c.snapshot.conversations]
    voices={cid:VoiceSnapshot(settings={'seed':11+i},revision=str(i))
        for i,cid in enumerate(characters)}
    records=[]
    def factory(spec):
        peer=connected.peer_factory(spec)
        request=peer.request
        def recorded(frame,cancel_event=None):
            if frame['type']=='generate':
                records.append((frame['character_session_id'],frame['settings']['seed']))
            return request(frame,cancel_event)
        peer.request=recorded
        return peer
    spec=synthetic_launch_spec(output_root=c.storage.target.root/'audio')
    assert c.configure_irodori(spec,voices,peer_factory=factory)
    ready(qapp,c,w)
    send(qapp,c,w)
    wait(qapp,lambda:bool(records))
    first_peer=connected.peers[0]
    selected=c.snapshot.selected
    other=next(x for x in c.snapshot.conversations if x.id!=selected)
    assert c.switch(other.id)
    wait(qapp,c.idle_boundary)
    send(qapp,c,w)
    wait(qapp,lambda:len(connected.peers)==2 and any(cid==other.character_id for cid,seed in records))
    assert first_peer.returned
    assert all(seed==11+characters.index(cid) for cid,seed in records)


def test_shutdown_wait_keeps_gui_and_db_until_same_native_peer_returns(qapp,connected):
    c,w,player=connected()
    bind(c,connected)
    ready(qapp,c,w)
    send(qapp,c,w)
    # Inject a shutdown wait into a live, generation-idle peer. DB idle alone
    # does not imply audio generation returned; cancelling that job can already
    # retire the peer before close() is reached.
    wait(qapp,lambda:player.active is not None and c.audio._job is None
        and c.audio._current is not None and not c.audio._current.pending)
    peer=connected.peers[0]
    close=peer.close
    entered,release=Event(),Event()
    connected.releases.append(release)
    def held():
        entered.set()
        assert release.wait(4)
        return close()
    peer.close=held
    c.begin_close()
    wait(qapp,entered.is_set)
    wait(qapp,lambda:c.shutdown_unconfirmed)
    assert c.state!='closed' and not c.storage.physically_closed and not peer.returned
    release.set()
    wait(qapp,lambda:c.state=='closed',timeout=6)
    assert c.storage.physically_closed and peer.returned


def test_restart_keeps_text_but_no_candidate_or_voice_is_automatically_restored(qapp,connected):
    c,w,player=connected()
    bind(c,connected)
    ready(qapp,c,w)
    reply=send(qapp,c,w)
    root=c.storage.target.root
    c.begin_close()
    wait(qapp,lambda:c.state=='closed',timeout=6)
    count=len(connected.peers)
    c2,w2,p2=connected(root)
    assert c2.snapshot.turns[-1].assistant==reply
    assert c2.audio_backend=='fake' and not c2.audio.enabled and not p2.started
    assert len(connected.peers)==count and c2.audio.physically_closed



def test_injected_native_to_closed_candidate_rebinds_even_when_spec_is_unchanged(qapp,connected):
    c,w,player=connected()
    spec=bind(c,connected)
    ready(qapp,c,w)
    revision=c.audio.synthesizer_revision
    c.disable_audio()
    wait(qapp,lambda:c.can_configure_audio,timeout=6)
    count=len(connected.peers)
    assert c.configure_irodori(spec)
    assert c.audio.synthesizer_revision!=revision
    w.audio_toggle_button.click()
    wait(qapp,lambda:not c.audio.busy)
    assert not c.audio.ready and len(connected.peers)==count
    assert 'CLOSED' in w.audio_status.text()
    assert send(qapp,c,w) and not player.started



def test_candidate_output_namespace_must_match_normal_audio_before_binding(qapp,connected):
    c,w,player=connected()
    revision=c.audio.synthesizer_revision
    different=synthetic_launch_spec(output_root=c.storage.target.root/'different-audio')
    assert not c.configure_irodori(different,peer_factory=connected.peer_factory)
    assert c.audio.synthesizer_revision==revision and c.audio_backend=='fake'
    assert not connected.peers and c.audio.physically_closed and c.can_send



@pytest.mark.parametrize('destination',['fake','worker-offline'])
def test_opaque_closed_candidate_can_switch_back_to_gui_fake_choices(qapp,connected,destination):
    c,w,player=connected()
    spec=replace(synthetic_launch_spec(output_root=c.storage.target.root/'audio'),
        model_id='irodori-v3-local')
    assert c.configure_irodori(spec)
    assert c.can_configure_audio and w.audio_model_box.currentData() is None
    w.audio_source_box.setCurrentIndex(w.audio_source_box.findData(destination))
    assert w._change_audio_source()
    assert c.audio_backend==destination and c.audio_model=='synthetic-a'
    assert not c.audio.enabled and c.audio.physically_closed and not connected.peers
