"""Normal GUI through a fixed stdlib Worker process; no real model or device."""
import builtins
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess

import pytest

from app.llm.http_offline import SyntheticBackend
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
    def make(root=None, *, create_mains=True, backend_factory=None):
        target=NormalTarget.prepare(root or tmp_path/str(len(made)),create=root is None)
        player=Player()
        def audio_factory(root, **kwargs):
            return AudioPipeline(root,player_factory=lambda **kw:player,**kwargs)
        c=NormalController(target,audio_factory=audio_factory,close_timeout=.05,
                           backend_factory=backend_factory)
        w=NormalWindow(c)
        made.append((c,w,player))
        wait(qapp,c.idle_boundary)
        if create_mains:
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


def test_same_main_completes_stops_and_reuses_worker_then_reopens(qapp, worker_gui, monkeypatch):
    from app.normal.tts_worker import _FixedFakePeer

    exchanges = []
    request = _FixedFakePeer.request

    def observe_request(peer, frame, cancel_event=None):
        reply = request(peer, frame, cancel_event)
        exchanges.append((peer, frame, reply))
        return reply

    monkeypatch.setattr(_FixedFakePeer, "request", observe_request)
    lines = {
        "最初の合成入力。": "最初の合成返答です。",
        "音声だけ停止する合成入力。": "少しゆっくりで大丈夫ですから机の上に置いた青いしおりを手に取って昨日読みかけた本の続きを一緒に開いてみましょう。",
        "停止の次の合成入力。": "停止後の合成返答です。",
    }

    def response(request, control):
        return SyntheticBackend("「" + lines[request.user] + "」")

    c, w, player = worker_gui(create_mains=False, backend_factory=response)
    events = []
    poll = player.poll

    def observe_player():
        batch = poll()
        events.extend(batch)
        return batch

    monkeypatch.setattr(player, "poll", observe_player)
    assert not c.snapshot.conversations and w.main_button.isEnabled()
    w.main_button.click()
    wait(qapp, lambda: c.idle_boundary() and c.can_send)
    main = c.selected_conversation
    assert main.role == "MAIN"
    assert [conversation.id for conversation in c.snapshot.conversations] == [main.id]

    select_worker(c, w)
    ready(qapp, c, w)
    assert len(worker_gui.processes) == 1
    process = worker_gui.processes[0]
    audio_thread = c.audio._worker.thread
    saved = []
    w.provider_box.setCurrentIndex(w.provider_box.findData("http-offline"))
    assert c.mode == "http-offline" and not c.api_enabled
    for index, (text, line) in enumerate(lines.items()):
        assert w.send_button.isEnabled()
        w.editor.setPlainText(text)
        w.send_button.click()
        wait(qapp, lambda: c.idle_boundary() and len(c.snapshot.turns) == index + 1, timeout=8)
        wait(qapp, lambda: len(player.started) == index + 1 and player.active is not None, timeout=8)

        turn = c.snapshot.turns[-1]
        assert c.snapshot.selected == main.id and turn.status == "SUCCEEDED"
        assert turn.user == text and turn.assistant == "「" + line + "」"
        saved.append(turn)
        playback_id = player.active
        wav = player.paths[-1]
        wait(qapp, lambda: ("started", playback_id, "") in events)
        assert wav.is_file()
        assert c.active is None and c.can_send

        if index == 1:
            player.auto_release = False
            assert w.stop_button.isEnabled()
            w.stop_button.click()
            wait(qapp, lambda: ("terminal", playback_id, "cancelled") in events)
            assert not c.audio.physically_closed and c.audio.can_stop
            assert wav.is_file() and not ("released", playback_id, "") in events
            assert not c.storage.physically_closed and c.snapshot.turns == tuple(saved)
            player.release()
            player.auto_release = True
        else:
            player.finish()

        wait(qapp, lambda: not c.audio.can_stop and not wav.exists())
        assert c.snapshot.turns == tuple(saved) and c.audio.ready
        assert worker_gui.processes == [process] and process.poll() is None

    assert len(set(player.started)) == 3 and len(set(player.paths)) == 3
    assert events == [
        event
        for playback_id, outcome in zip(player.started, ("completed", "cancelled", "completed"))
        for event in (("started", playback_id, ""), ("terminal", playback_id, outcome),
                      ("released", playback_id, ""))
    ]
    history = w.history.toPlainText()
    history_lines = history.splitlines()
    displayed_positions = [history_lines.index(line) for turn in saved
                           for line in (turn.user, turn.assistant)]
    assert displayed_positions == sorted(displayed_positions)
    target = c.storage.target
    assert w.close_button.isEnabled()
    w.close_button.click()
    wait(qapp, lambda: c.state == "closed" and not w.isVisible(), timeout=8)

    assert c.audio.physically_closed and c.storage.physically_closed and player.physically_closed
    assert not audio_thread.is_alive() and process.poll() == 0
    assert not list(target.root.rglob("*.wav"))

    peer = exchanges[0][0]
    assert all(owner is peer for owner, _, _ in exchanges)
    assert peer.process is process and peer.returned and not peer.historical_close_failure
    assert [frame["type"] for _, frame, _ in exchanges] == [
        "preload", "claim_character", "generate", "generate", "generate", "shutdown",
    ]
    runtime = exchanges[0][2]["runtime_generation"]
    character_session = exchanges[1][2]["character_session_id"]
    assert character_session == main.character_id
    for (_, frame, reply), wav, line in zip(exchanges[2:5], player.paths, lines.values()):
        assert frame["text"] == line
        assert frame["runtime_generation"] == reply["runtime_generation"] == runtime
        assert frame["character_session_id"] == character_session
        assert Path(frame["output_path"]) == Path(reply["output_path"]) == wav

    with closing(sqlite3.connect(target.database.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute(
            "SELECT conversation_id, turn_id, turn_seq, status FROM turns ORDER BY turn_seq"
        ).fetchall() == [(main.id, turn.id, turn.seq, "SUCCEEDED") for turn in saved]

    resumed, reopened, reopened_player = worker_gui(target.root, create_mains=False)
    assert resumed.selected_conversation.id == main.id and resumed.selected_conversation.role == "MAIN"
    assert resumed.snapshot.turns == tuple(saved) and reopened.history.toPlainText() == history
    assert not resumed.audio.enabled and resumed.audio.physically_closed and not resumed.api_enabled
    assert not reopened_player.started and worker_gui.processes == [process]
    assert len(exchanges) == 6
    reopened.close_button.click()
    wait(qapp, lambda: resumed.state == "closed" and not reopened.isVisible(), timeout=8)
    assert resumed.storage.physically_closed and len(exchanges) == 6
    assert not reopened_player.started and worker_gui.processes == [process]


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
