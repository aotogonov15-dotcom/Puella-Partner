"""Actual audio core composed with normal GUI/controller; synthetic devices only."""
from pathlib import Path

import pytest

from app.normal.audio import AudioPipeline
from app.normal.controller import NormalController
from app.normal.storage import NormalTarget
from app.normal.window import NormalWindow
from test_normal_window import no_live_io
from test_s1_gui import wait
from normal_test_setup import ensure_mains
from test_s8_audio import Synth, Player
from test_s8_controller import Producer


@pytest.fixture
def composition(qapp, tmp_path):
    made = []
    def make(root=None):
        synth, player = Synth(), Player()
        target = NormalTarget.prepare(root or tmp_path / str(len(made)), create=root is None)
        def audio_factory(root, **kwargs):
            return AudioPipeline(root, synthesizer_factory=lambda: synth,
                player_factory=lambda **kw: player, **kwargs)
        c = NormalController(target, audio_factory=audio_factory, close_timeout=.03)
        workers = []
        def produce(request):
            worker = Producer(request)
            workers.append(worker)
            return worker
        c.generation_factory = produce
        window = NormalWindow(c)
        made.append((c, window, synth, player, workers))
        wait(qapp, c.idle_boundary)
        ensure_mains(qapp, c)
        return c, window, synth, player
    yield make
    for c, window, synth, player, workers in made:
        synth.release.set()
        synth.close_release.set()
        synth.close_fail = False
        player.auto_release = True
        player.release_failed = False
        player.release()
        for worker in workers:
            worker.physically_finished = True
        c.timer.start()
        c.begin_close()
        c.retry_audio_cleanup()
        wait(qapp, lambda: c.state == "closed")
        window.hide()
        window.deleteLater()


def start(qapp, c, w):
    w.audio_toggle_button.click()
    wait(qapp, lambda: c.audio.ready)
    assert not c.api_enabled


def send(qapp, c, text, reply):
    assert c.send(text)
    wait(qapp, lambda: c.active is not None and c.active.worker is not None)
    worker = c.active.worker
    worker.emit("delta", reply)
    worker.emit("final", reply)
    worker.physically_finished = True
    wait(qapp, c.idle_boundary)


def test_core_gui_stream_save_switch_and_audio_only_stop(qapp, composition):
    c, w, synth, player = composition()
    start(qapp, c, w)
    first = '描写「確認用の一つ目。確認用の二つ目。」'
    send(qapp, c, "最初の合成入力", first)
    wait(qapp, lambda: len(synth.generated) == 2 and player.active is not None)
    assert c.snapshot.turns[-1].assistant == first and c.can_send
    assert w.stop_button.isEnabled()
    other = next(x.id for x in c.snapshot.conversations if x.id != c.snapshot.selected)
    old_ids = tuple(player.started)
    assert c.switch(other)
    wait(qapp, c.idle_boundary)
    send(qapp, c, "別キャラの合成入力", '描写「別キャラの確認音です。」')
    wait(qapp, lambda: len(player.started) > len(old_ids))
    assert len(synth.prepared) == 2 and synth.prepared[0] != synth.prepared[1]
    assert len(player.started) == 2  # queued old character clip never starts
    w.stop_button.click()
    wait(qapp, lambda: not c.audio.can_stop)
    assert c.snapshot.turns[-1].status == "SUCCEEDED"
    assert c.snapshot.turns[-1].assistant == '描写「別キャラの確認音です。」'
    assert not list(c.audio.root.rglob("*.wav"))


def test_playback_failure_does_not_change_saved_text(qapp, composition):
    c, w, synth, player = composition()
    start(qapp, c, w)
    reply = '描写「保存される合成返答です。」'
    send(qapp, c, "音声失敗の合成入力", reply)
    wait(qapp, lambda: player.active is not None)
    player.events.append(("terminal", player.active, "failed"))
    c.poll()
    wait(qapp, lambda: not c.audio.can_stop)
    assert c.snapshot.turns[-1].status == "SUCCEEDED"
    assert c.snapshot.turns[-1].assistant == reply and c.can_send
    assert "テキスト会話は維持" in c.audio_message


def test_close_waits_for_actual_audio_writer_before_db_close(qapp, composition):
    c, w, synth, player = composition()
    start(qapp, c, w)
    synth.block_at = 2
    send(qapp, c, "終了競合の合成入力", '「一つ目です。二つ目です。」')
    wait(qapp, lambda: len(synth.generated) == 2 and not synth.release.is_set())
    before = tuple(player.started)
    c.begin_close()
    wait(qapp, lambda: c.shutdown_unconfirmed)
    assert not c.storage.physically_closed and not c.audio.physically_closed
    assert c.snapshot.turns[-1].status == "SUCCEEDED"
    synth.release.set()
    wait(qapp, lambda: c.state == "closed")
    assert c.storage.physically_closed and c.audio.physically_closed
    assert tuple(player.started) == before and not list(c.audio.root.rglob("*.wav"))


def test_restart_keeps_text_without_restoring_audio_or_regenerating(qapp, composition):
    c, w, synth, player = composition()
    start(qapp, c, w)
    reply = '「再起動用の合成返答です。」'
    send(qapp, c, "再起動の合成入力", reply)
    wait(qapp, lambda: player.active is not None)
    root = c.audio.root
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")
    c2, w2, synth2, player2 = composition(root)
    assert c2.snapshot.turns[-1].assistant == reply
    assert not c2.audio.enabled and c2.audio.physically_closed
    assert synth2.generated == [] and player2.started == []
    assert not c2.api_enabled


def test_resume_cancels_queued_audio_result_before_any_new_playback(qapp, composition):
    from time import monotonic
    c, w, synth, player = composition()
    start(qapp, c, w)
    synth.block_at = 1
    send(qapp, c, "復帰競合の合成入力", '「復帰後に再生してはいけない音声です。」')
    wait(qapp, lambda: synth.entered.is_set() and not synth.release.is_set())
    c.timer.stop()  # Model a suspended GUI while the pure Python writer returns.
    synth.release.set()
    wait(qapp, lambda: not c.audio._worker.events.empty())
    c._last_poll = monotonic() - 31
    c.poll()
    assert player.started == []
    assert not c.audio.can_stop
    assert "中断・復帰" in c.notice
    assert c.snapshot.turns[-1].status == "SUCCEEDED"
    assert c.snapshot.turns[-1].assistant == '「復帰後に再生してはいけない音声です。」'
    c.timer.start()
