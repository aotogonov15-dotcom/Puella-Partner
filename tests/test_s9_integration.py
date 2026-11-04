"""Normal GUI through a fixed stdlib Worker process; no real model or device."""
import builtins
from pathlib import Path
import subprocess

import pytest

from app.normal.audio import AudioPipeline
from app.normal.controller import NormalController
from app.normal.storage import NormalTarget
from app.normal.window import NormalWindow
from test_normal_window import no_live_io
from test_s1_gui import wait
from normal_test_setup import ensure_mains
from test_s8_audio import Player


@pytest.fixture
def worker_gui(qapp, tmp_path, monkeypatch):
    made, processes, commands = [], [], []
    real_popen = subprocess.Popen
    def fixed_fake_only(command, *args, **kwargs):
        assert isinstance(command, (list, tuple))
        assert any(Path(str(x)).name == "fake_tts_worker.py" for x in command)
        assert "-I" in command and "-S" in command and "-B" in command
        assert kwargs.get("env") is not None
        assert not any(k.upper().startswith("OPENAI_") for k in kwargs["env"])
        child=real_popen(command, *args, **kwargs)
        processes.append(child)
        commands.append(tuple(command))
        return child
    monkeypatch.setattr(subprocess,"Popen",fixed_fake_only)
    original_import=builtins.__import__
    def guarded_import(name, *args, **kwargs):
        if name.split('.')[0] in {"irodori_tts","torch","transformers","huggingface_hub","openai"}:
            raise AssertionError("real model dependency forbidden")
        return original_import(name,*args,**kwargs)
    monkeypatch.setattr(builtins,"__import__",guarded_import)
    def make(root=None):
        target=NormalTarget.prepare(root or tmp_path/str(len(made)),create=root is None)
        player=Player()
        def audio_factory(root, **kwargs):
            return AudioPipeline(root,player_factory=lambda **kw:player,**kwargs)
        c=NormalController(target,audio_factory=audio_factory,close_timeout=.05)
        w=NormalWindow(c)
        made.append((c,w,player))
        wait(qapp,c.idle_boundary)
        ensure_mains(qapp,c)
        w.show()
        return c,w,player
    make.processes,make.commands=processes,commands
    yield make
    for c,w,player in made:
        player.auto_release=True
        player.release_failed=False
        player.release()
        c.begin_close()
        wait(qapp,lambda:c.state=="closed",timeout=8)
        w.hide()
        w.deleteLater()
    assert all(p.poll() is not None for p in processes)


def select_worker(c,w,model="synthetic-a"):
    w.audio_source_box.setCurrentIndex(w.audio_source_box.findData("worker-offline"))
    w.audio_model_box.setCurrentIndex(w.audio_model_box.findData(model))
    assert w._change_audio_source()
    assert c.audio_backend=="worker-offline" and c.audio_model==model


def ready(qapp,c,w):
    w.audio_toggle_button.click()
    wait(qapp,lambda:c.audio.ready,timeout=8)
    assert not c.api_enabled


def converse(qapp,c,w,player):
    before=len(player.started)
    w.editor.setPlainText("S9の固定合成会話です。")
    w.send_button.click()
    wait(qapp,c.idle_boundary,timeout=8)
    wait(qapp,lambda:len(player.started)>before,timeout=8)
    assert c.snapshot.turns[-1].status=="SUCCEEDED"
    assert c.snapshot.turns[-1].assistant


def test_gui_selection_is_inert_until_enable_and_real_factory_is_not_selectable(qapp,worker_gui):
    c,w,player=worker_gui()
    assert c.audio_backend=="fake" and not c.audio.enabled
    assert not worker_gui.processes
    select_worker(c,w)
    assert w.audio_model_box.isVisible()
    assert not worker_gui.processes and not c.audio.ready
    assert not c.configure_audio_backend("real-irodori")
    assert not c.configure_audio_backend("worker-offline","private-model-path")
    assert not worker_gui.processes
    ready(qapp,c,w)
    assert len(worker_gui.processes)==1
    assert not w.audio_source_box.isEnabled()
    assert not w.audio_model_box.isEnabled()
    assert not c.configure_audio_backend("worker-offline","synthetic-b")
    converse(qapp,c,w,player)
    w.stop_button.click()
    wait(qapp,lambda:not c.audio.can_stop)
    assert c.can_send and c.snapshot.turns[-1].status=="SUCCEEDED"


def test_model_change_requires_full_old_return_then_new_preload(qapp,worker_gui):
    c,w,player=worker_gui()
    select_worker(c,w)
    ready(qapp,c,w)
    converse(qapp,c,w,player)
    old=worker_gui.processes[0]
    assert old.poll() is None
    assert not c.configure_audio_backend("worker-offline","synthetic-b")
    c.disable_audio()
    wait(qapp,lambda:c.can_configure_audio,timeout=8)
    assert c.audio.physically_closed and old.poll() is not None
    select_worker(c,w,"synthetic-b")
    ready(qapp,c,w)
    assert len(worker_gui.processes)==2
    assert any("synthetic-b"==str(arg) for arg in worker_gui.commands[-1])
    converse(qapp,c,w,player)
    assert c.audio.synthesizer_revision=="worker-offline:synthetic-b"


def test_character_change_releases_previous_claim_before_new_worker(qapp,worker_gui):
    c,w,player=worker_gui()
    select_worker(c,w)
    ready(qapp,c,w)
    converse(qapp,c,w,player)
    old=worker_gui.processes[0]
    other=next(x.id for x in c.snapshot.conversations if x.id!=c.snapshot.selected)
    assert c.switch(other)
    wait(qapp,c.idle_boundary)
    converse(qapp,c,w,player)
    assert len(worker_gui.processes)==2 and old.poll() is not None
    assert c.audio.ready


def test_restart_does_not_restore_worker_mode_or_audio_permission(qapp,worker_gui):
    c,w,player=worker_gui()
    select_worker(c,w,"synthetic-b")
    ready(qapp,c,w)
    converse(qapp,c,w,player)
    root=c.storage.target.root
    reply=c.snapshot.turns[-1].assistant
    c.begin_close()
    wait(qapp,lambda:c.state=="closed",timeout=8)
    count=len(worker_gui.processes)
    c2,w2,p2=worker_gui(root)
    assert c2.snapshot.turns[-1].assistant==reply
    assert c2.audio_backend=="fake" and c2.audio_model=="synthetic-a"
    assert not c2.audio.enabled and c2.audio.physically_closed
    assert len(worker_gui.processes)==count and not p2.started


def test_closed_worker_failure_keeps_text_conversation_available(qapp,worker_gui,monkeypatch):
    import app.normal.tts_worker as worker
    monkeypatch.setattr(worker,"offline_synthesizer_factory",
        lambda *a,**kw:lambda:worker.WorkerSynthesizer())
    c,w,player=worker_gui()
    select_worker(c,w)
    w.audio_toggle_button.click()
    wait(qapp,lambda:not c.audio.busy and not c.audio.ready)
    assert not worker_gui.processes
    w.editor.setPlainText("準備失敗後も保存する合成入力")
    w.send_button.click()
    wait(qapp,c.idle_boundary)
    assert c.snapshot.turns[-1].status=="SUCCEEDED" and c.snapshot.turns[-1].assistant
    assert not worker_gui.processes and c.can_send
