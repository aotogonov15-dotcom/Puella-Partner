"""Normal-path Fake audio contracts; no speaker, model, registry or network."""
from collections import deque
from pathlib import Path
from threading import Event, get_ident
from time import monotonic, sleep
import builtins
import socket
import wave

import pytest

from app.normal.audio import AudioPipeline, FakeSynthesizer, _inspect


def wait(pipeline, predicate, timeout=4):
    stop = monotonic() + timeout
    while monotonic() < stop:
        pipeline.poll()
        if predicate():
            return
        sleep(.002)
    raise AssertionError("audio condition timeout: " + pipeline.message)


class Synth:
    def __init__(self):
        self.prepared, self.generated = [], []
        self.thread_ids = []
        self.prepare_release = Event()
        self.prepare_release.set()
        self.prepare_fail = False
        self.release = Event()
        self.release.set()
        self.entered = Event()
        self.close_release = Event()
        self.close_release.set()
        self.closed = False
        self.invalid = self.fail = self.close_fail = False
        self.block_at = None

    def prepare(self, character):
        self.prepared.append(character)
        self.thread_ids.append(get_ident())
        assert self.prepare_release.wait(4)
        if self.prepare_fail:
            raise RuntimeError("synthetic prepare failure")

    def generate(self, text, path):
        self.generated.append((text, path))
        self.thread_ids.append(get_ident())
        self.entered.set()
        if self.block_at == len(self.generated):
            self.release.clear()
        assert self.release.wait(4)
        if self.fail:
            raise RuntimeError("synthetic failure")
        if self.invalid:
            path.write_bytes(b"not a wave")
            return
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(8000)
            output.writeframes(b"\0\0" * 80)

    def close(self):
        self.thread_ids.append(get_ident())
        assert self.close_release.wait(4)
        if self.close_fail:
            raise RuntimeError("synthetic close failure")
        self.closed = True


class Player:
    def __init__(self, **kwargs):
        self.events = deque()
        self.active = None
        self.paths = []
        self.started = []
        self.stop_calls = 0
        self.auto_release = True
        self.shutdown_called = False
        self.release_failed = False
        self.on_play = None

    def play(self, path, *, playback_id, start_authorized):
        assert self.active is None
        if not start_authorized():
            return False
        if self.on_play:
            self.on_play()
        if not start_authorized():
            return False
        self.active = playback_id
        self.started.append(playback_id)
        self.paths.append(path)
        self.events.append(("started", playback_id, ""))
        return True

    def finish(self):
        assert self.active
        self.events.append(("terminal", self.active, "completed"))
        if self.auto_release:
            self.release()

    def release(self):
        if self.active:
            self.events.append(("released", self.active, ""))
            self.active = None

    def stop(self):
        self.stop_calls += 1
        if self.active:
            self.events.append(("terminal", self.active, "cancelled"))
            if self.auto_release:
                self.release()

    def poll(self):
        result = tuple(self.events)
        self.events.clear()
        return result

    def is_quiescent(self):
        return self.active is None and not self.release_failed

    def shutdown(self):
        self.shutdown_called = True
        self.stop()

    def retry_cleanup(self):
        self.release_failed = False
        self.release()

    @property
    def cleanup_unconfirmed(self):
        return self.release_failed

    @property
    def can_retry_cleanup(self):
        return self.release_failed

    @property
    def physically_closed(self):
        return self.shutdown_called and self.is_quiescent()


@pytest.fixture(autouse=True)
def no_real_io(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("real I/O prohibited")
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)
    monkeypatch.setattr(socket.socket, "connect", denied)
    previous = builtins.__import__
    def guarded(name, *args, **kwargs):
        if name == "winreg" or name in ("torch", "openai", "transformers") or "irodori" in name.lower():
            raise AssertionError("real dependency prohibited")
        return previous(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", guarded)


@pytest.fixture
def audio(tmp_path):
    objects = []
    def make(**kwargs):
        synth, player = Synth(), Player()
        root = tmp_path / str(len(objects))
        root.mkdir()
        pipeline = AudioPipeline(root, synthesizer_factory=lambda: synth,
                                 player_factory=lambda **kw: player, **kwargs)
        objects.append((pipeline, synth, player))
        return pipeline, synth, player
    yield make
    for pipeline, synth, player in objects:
        synth.release.set()
        synth.prepare_release.set()
        synth.close_release.set()
        synth.close_fail = False
        player.auto_release = True
        player.release_failed = False
        player.release()
        pipeline.begin_close()
        pipeline.retry_cleanup()
        wait(pipeline, lambda: pipeline.physically_closed)
        assert synth.closed or pipeline._worker is None


def start(audio, **kwargs):
    p, synth, player = audio(**kwargs)
    assert not p.enabled and p.physically_closed
    assert p.enable("a")
    wait(p, lambda: p.ready)
    return p, synth, player


def test_disabled_constructor_allocates_nothing(tmp_path):
    calls = []
    p = AudioPipeline(tmp_path, synthesizer_factory=lambda: calls.append("synth"),
                      player_factory=lambda **kw: calls.append("player"))
    assert calls == [] and not p.enabled and not p.ready and p.physically_closed
    assert not (tmp_path / "audio").exists()
    p.delta("unknown", "「never generate」")
    p.begin_close()
    assert calls == [] and p.physically_closed


def test_confirmation_wave_is_valid_pcm_and_text_independent(tmp_path):
    path = tmp_path / "fake.wav"
    synth = FakeSynthesizer()
    synth.prepare("a")
    synth.generate("synthetic", path)
    first = _inspect(path)
    assert path.stat().st_size > 44
    assert _inspect(path) == first
    synth.close()


def test_same_character_ready_is_reused_then_character_prepared_serially(audio):
    p, synth, player = start(audio)
    assert p.enable("a")
    assert synth.prepared == ["a"]
    assert p.enable("b")
    wait(p, lambda: p.ready)
    assert synth.prepared == ["a", "b"]
    assert not player.paths


def test_only_closed_quotes_and_fifo_generate_play(audio):
    p, synth, player = start(audio)
    p.accepted("g", "a")
    p.delta("g", "描写。「")
    assert not synth.generated
    p.delta("g", "一番です。")
    assert not synth.generated
    text = "描写。「一番です。」次の描写。「二番です。」"
    p.delta("g", "」次の描写。「二番です。」")
    p.complete("g", text)
    wait(p, lambda: len(synth.generated) == 2 and len(player.paths) == 1)
    assert [x[0] for x in synth.generated] == ["一番です。", "二番です。"]
    first = player.active
    player.finish()
    wait(p, lambda: len(player.paths) == 2)
    assert player.active != first
    assert player.paths == [x[1] for x in synth.generated]
    player.finish()
    wait(p, lambda: not p.can_stop)
    assert not p._clips


def test_reference_quote_split_across_deltas_does_not_become_speech(audio):
    p, synth, player = start(audio)
    p.accepted("g", "a")
    parts = ("描写『本の登場人物「", "引用内の台詞。」", "』を閉じた。『別の引用』「キャラの台", "詞。」")
    for fragment in parts[:-1]:
        p.delta("g", fragment)
        assert not synth.generated and not player.started and p._job is None
    p.delta("g", parts[-1])
    p.complete("g", "".join(parts))
    wait(p, lambda: player.active is not None)
    player.finish()
    wait(p, lambda: not p.can_stop)
    assert [text for text, _ in synth.generated] == ["キャラの台詞。"]


@pytest.mark.parametrize("text,malformed", [
    ("描写のみです。", False),
    ("『引用内の発話「他の人物の台詞。」』", False),
    ("「閉じていない台詞", True),
    ("『閉じていない引用「引用内の台詞。」", True),
    ("』「孤立した閉じ括弧の後の台詞。」", True),
    ("『引用『入れ子』』「壊れた記法の後の台詞。」", True),
    ("『資料「開始』「誤読される」終端」", True),
    ("『資料」』「後続」", True),
    ("『資料「外「内」終端」』「後続」", True),
])
def test_no_speech_fallback_for_narration_or_ambiguous_quotes(audio, text, malformed):
    p, synth, player = start(audio)
    p.accepted("g", "a")
    for char in text:
        p.delta("g", char)
    p.complete("g", text)
    assert p.ready and not p.can_stop
    assert not synth.generated and not player.started and not list(p.root.rglob("*.wav"))
    assert ("抽出を停止" in p.message or "読み飛ばしました" in p.message) == malformed


def test_final_without_deltas_extracts_only_completed_speech_once(audio):
    p, synth, player = start(audio)
    p.accepted("g", "a")
    text = "描写『引用「別人の発言。」』「自分の発言。」描写「閉じていない台詞"
    p.complete("g", text)
    p.complete("g", text)
    wait(p, lambda: player.active is not None)
    player.finish()
    wait(p, lambda: not p.can_stop)
    assert [text for text, _ in synth.generated] == ["自分の発言。"]
    assert "読み飛ばしました" in p.message


def test_small_clip_window_resumes_all_pending_text_without_truncation(audio):
    p, synth, player = start(audio, max_clips=2)
    text = "".join("「区切り" + str(i) + "です。」" for i in range(20))
    p.accepted("g", "a")
    p.delta("g", text)
    p.complete("g", text)
    wait(p, lambda: len(synth.generated) == 2 and player.active is not None)
    assert len(p._clips) == 2
    for expected in range(1, 21):
        wait(p, lambda: len(player.paths) == expected)
        assert len(p._clips) <= 2
        player.finish()
    wait(p, lambda: not p.can_stop)
    assert len(synth.generated) == 20
    assert [x[0] for x in synth.generated] == ["区切り" + str(i) + "です。" for i in range(20)]


def test_handover_freezes_checked_old_clips_discards_late_old_and_switches_at_new_ready(audio):
    p, synth, player = start(audio, max_clips=3)
    p.accepted("old", "a")
    synth.block_at = 3
    p.delta("old", "「旧一。」「旧二。」「旧三。」")
    wait(p, lambda: len(synth.generated) >= 2 and len(p._clips) >= 2)
    # Block the next old generation; the already checked set stays playable.
    wait(p, lambda: len(synth.generated) == 3 and p._job is not None)
    old_job = p._job
    p.accepted("new", "a")
    p.delta("new", "「新一。」")
    assert old_job.cancelled.is_set()
    assert p._drains and p._drains[0].mode == "drain"
    assert player.stop_calls == 0
    synth.release.set()
    wait(p, lambda: len(synth.generated) >= 4 and player.stop_calls > 0)
    assert old_job.id not in p._clips
    wait(p, lambda: player.active is not None and player.paths[-1] == synth.generated[-1][1])
    assert [x[0] for x in synth.generated][-1] == "新一。"


def test_new_clip_waits_for_old_player_physical_release(audio):
    p, synth, player = start(audio)
    p.accepted("old", "a")
    p.delta("old", "「旧音声。」")
    wait(p, lambda: player.active is not None)
    old = player.active
    player.auto_release = False
    p.accepted("new", "a")
    p.delta("new", "「新音声。」")
    wait(p, lambda: player.stop_calls > 0)
    assert player.active == old and len(player.paths) == 1
    assert len(p._clips) == 2
    player.release()
    wait(p, lambda: len(player.paths) == 2)
    assert player.active != old


def test_cancel_before_player_start_is_rechecked(audio):
    p, synth, player = start(audio)
    player.on_play = p.cancel
    p.accepted("g", "a")
    p.delta("g", "「開始直前取消。」")
    wait(p, lambda: synth.generated and p._job is None)
    assert not player.started and not p._clips


def test_cancelled_generation_cannot_be_resurrected_by_next_acceptance(audio):
    p, synth, player = start(audio)
    synth.release.clear()
    p.accepted("old", "a")
    p.delta("old", "「遅延旧音声。」")
    wait(p, synth.entered.is_set)
    old = p._job.operation
    p.failed("old")
    p.accepted("new", "a")
    p.delta("new", "「新音声。」")
    assert old.mode == "cancelled"
    synth.release.set()
    wait(p, lambda: player.active is not None)
    assert len(player.paths) == 1
    assert [x[0] for x in synth.generated] == ["遅延旧音声。", "新音声。"]


@pytest.mark.parametrize("fault", ["fail", "invalid"])
def test_generation_failure_never_throws_and_old_drain_may_continue(audio, fault):
    p, synth, player = start(audio, max_clips=3)
    p.accepted("old", "a")
    p.delta("old", "「旧一。」「旧二。」")
    wait(p, lambda: len(synth.generated) == 2 and p._job is None)
    old_active = player.active
    p.accepted("new", "a")
    setattr(synth, fault, True)
    p.delta("new", "「新失敗。」")
    p.complete("new", "「新失敗。」")
    wait(p, lambda: p._job is None and p._current.mode == "cancelled")
    assert player.active == old_active and player.stop_calls == 0
    assert len(player.paths) == 1
    assert "テキスト会話" in p.message


def test_llm_failure_cancels_only_current_not_old_drain(audio):
    p, synth, player = start(audio)
    p.accepted("old", "a")
    p.delta("old", "「旧音声。」")
    wait(p, lambda: player.active is not None)
    p.accepted("new", "a")
    p.delta("new", "まだ閉じない「")
    p.failed("new")
    assert player.active is not None and not player.stop_calls
    assert p._drains[0].mode == "drain"


def test_malformed_quote_keeps_confirmed_speech_but_never_reads_narration(audio):
    p, synth, player = start(audio)
    p.accepted("g", "a")
    text = "描写「確認済み。」次「入れ子「不正」以後「読まない。」"
    p.delta("g", text)
    p.complete("g", text)
    wait(p, lambda: len(synth.generated) == 1 and p._job is None)
    assert [x[0] for x in synth.generated] == ["確認済み。"]
    assert "記法" in p.message


def test_canonical_change_cancels_provisional_speech(audio):
    p, synth, player = start(audio)
    p.accepted("g", "a")
    p.delta("g", "「暫定。」")
    wait(p, lambda: player.active is not None)
    p.complete("g", "「別の正本。」")
    wait(p, lambda: not p._playing)
    assert player.stop_calls and p._current.mode == "cancelled"


def test_close_waits_for_generation_and_player_and_worker_close(audio):
    p, synth, player = start(audio)
    synth.release.clear()
    synth.close_release.clear()
    p.accepted("g", "a")
    p.delta("g", "「遅延。」")
    wait(p, synth.entered.is_set)
    p.begin_close()
    assert not p.physically_closed
    assert not p.enable("b")
    synth.release.set()
    wait(p, lambda: p._job is None)
    assert not p.physically_closed
    synth.close_release.set()
    wait(p, lambda: p.physically_closed)
    assert not player.started


def test_worker_close_failure_is_unknown_and_retry_owns_same_worker(audio):
    p, synth, player = start(audio)
    worker = p._worker
    synth.close_fail = True
    p.begin_close()
    wait(p, lambda: p.cleanup_unconfirmed)
    assert not p.physically_closed and p.can_retry_cleanup
    assert p.cleanup_faulted
    assert p._worker is worker and not p.enable("a")
    synth.close_fail = False
    p.retry_cleanup()
    wait(p, lambda: p.physically_closed)
    assert not p.cleanup_faulted


def test_elapsed_cleanup_notification_is_separate_from_fault(audio):
    p, synth, player = start(audio)
    synth.close_release.clear()
    p.begin_close()
    p._wait_started = monotonic() - 3
    assert p.cleanup_unconfirmed and not p.cleanup_faulted
    assert not p.physically_closed and not p.can_retry_cleanup
    synth.close_release.set()
    wait(p, lambda: p.physically_closed)
    assert not p.cleanup_unconfirmed and not p.cleanup_faulted


def test_player_observation_exception_is_faulted_on_first_read(audio):
    p, synth, player = start(audio)
    class Interrupted(Player):
        @property
        def cleanup_unconfirmed(self):
            raise OSError("private player observation")
    player.__class__ = Interrupted
    try:
        assert not p._player_unknown
        assert p.cleanup_faulted and p._player_unknown
    finally:
        player.__class__ = Player
    p.retry_cleanup()


def test_player_release_failure_does_not_claim_closed_or_allow_next_audio(audio):
    p, synth, player = start(audio)
    p.accepted("g", "a")
    p.delta("g", "「再生解放。」")
    wait(p, lambda: player.active is not None)
    player.release_failed = True
    player.auto_release = False
    p.begin_close()
    assert p.cleanup_unconfirmed and p.can_retry_cleanup
    assert not p.physically_closed
    p.retry_cleanup()
    wait(p, lambda: p.physically_closed)


def test_character_switch_prepares_in_same_worker_and_buffers_delta(audio):
    p, synth, player = start(audio)
    owner = get_ident()
    worker = p._worker
    synth.prepare_release.clear()
    p.accepted("b-turn", "b")
    p.delta("b-turn", "「新キャラクター。」")
    p.complete("b-turn", "「新キャラクター。」")
    wait(p, lambda: synth.prepared == ["a", "b"])
    assert not p.ready and not synth.generated and p._current.pending
    synth.prepare_release.set()
    wait(p, lambda: player.active is not None)
    assert p.ready and p._worker is worker
    assert synth.generated[0][0] == "新キャラクター。"
    assert len(set(synth.thread_ids)) == 1 and owner not in synth.thread_ids


def test_prepare_failure_cancels_only_audio_and_allows_explicit_retry(audio):
    p, synth, player = start(audio)
    synth.prepare_fail = True
    p.accepted("b-turn", "b")
    p.delta("b-turn", "「音声準備失敗。」")
    wait(p, lambda: not p._preparing)
    assert not p.ready and not synth.generated and p._current.mode == "cancelled"
    synth.prepare_fail = False
    assert p.enable("b")
    wait(p, lambda: p.ready)
    assert not synth.generated  # A retry must not revive a failed old operation.


def test_short_sentences_inside_verified_quote_split_without_count_limit(audio):
    p, synth, player = start(audio, max_clips=1)
    text = "「はい。次。終わり。」"
    p.accepted("g", "a")
    p.delta("g", text)
    p.complete("g", text)
    for count in range(1, 4):
        wait(p, lambda: len(player.paths) == count)
        player.finish()
    wait(p, lambda: not p.can_stop)
    assert [item[0] for item in synth.generated] == ["はい。", "次。", "終わり。"]


def test_text_limit_is_separate_from_clip_capacity_and_never_raises(audio):
    p, synth, player = start(audio, max_clips=1)
    text = "描" * 10922  # Below 32 KiB in UTF-8, no dialogue and no audio slots.
    p.accepted("g", "a")
    p.delta("g", text)
    assert p._current.raw == text and not synth.generated
    p.delta("g", "超")
    assert p._current.mode == "cancelled"
    assert len(p._current.raw.encode("utf-8")) <= 32768
    assert "テキスト本文・保存" in p.message


def test_late_delta_and_result_cannot_enter_new_operation(audio):
    p, synth, player = start(audio)
    synth.release.clear()
    p.accepted("old", "a")
    p.delta("old", "「旧音声。」")
    wait(p, synth.entered.is_set)
    p.accepted("new", "a")
    p.delta("old", "「後着の旧テキスト。」")
    p.complete("old", "「別の旧正本。」")
    p.delta("new", "「現在の音声。」")
    synth.release.set()
    wait(p, lambda: player.active is not None)
    assert [item[0] for item in synth.generated] == ["旧音声。", "現在の音声。"]
    assert len(player.paths) == 1


def test_modified_checked_clip_is_rejected_before_play(audio):
    p, synth, player = start(audio)
    p.accepted("g", "a")
    p.delta("g", "「第一。」「改変対象。」")
    wait(p, lambda: len(synth.generated) == 2 and p._job is None)
    queued = p._current.clips[0]
    with queued.path.open("r+b") as output:
        output.seek(44)
        output.write(b"\x01\x00")
    player.finish()
    wait(p, lambda: p._current.mode == "cancelled")
    assert len(player.paths) == 1
    assert not queued.path.exists()


def test_unlink_failure_is_warning_and_does_not_prevent_physical_close(audio, monkeypatch):
    p, synth, player = start(audio)
    p.accepted("g", "a")
    p.delta("g", "「削除失敗。」")
    wait(p, lambda: player.active is not None)
    owned = player.paths[0]
    unrelated = p._session / "unowned.wav"
    unrelated.write_bytes(b"unrelated")
    original = Path.unlink
    def fail_owned(path, *args, **kwargs):
        if path == owned:
            raise PermissionError("synthetic lock")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", fail_owned)
    p.begin_close()
    wait(p, lambda: p.physically_closed)
    assert p.can_retry_cleanup and "削除" in p.message
    assert unrelated.read_bytes() == b"unrelated"
    monkeypatch.setattr(Path, "unlink", original)
    p.retry_cleanup()
    assert not owned.exists() and unrelated.exists()


def test_enable_after_disable_waits_for_previous_player_physical_return(audio):
    p, synth, player = start(audio)
    p.accepted("g", "a")
    p.delta("g", "「停止待ち。」")
    wait(p, lambda: player.active is not None)
    player.auto_release = False
    p.disable()
    wait(p, lambda: p._worker is None)
    assert p.busy and not p.physically_closed and not p.enable("a")
    player.release()
    wait(p, lambda: p.physically_closed)
    assert p.enable("a")
    wait(p, lambda: p.ready)


def test_player_stop_exception_keeps_unknown_until_explicit_cleanup_retry(audio):
    p, synth, player = start(audio)
    p.accepted("g", "a")
    p.delta("g", "「停止例外。」")
    wait(p, lambda: player.active is not None)
    original = player.stop
    def fail():
        raise RuntimeError("synthetic player failure")
    player.stop = fail
    p.begin_close()
    assert p.cleanup_unconfirmed and p.can_retry_cleanup and not p.physically_closed
    assert not p.ready and not p.enable("a")
    player.stop = original
    p.retry_cleanup()
    wait(p, lambda: p.physically_closed)


def test_last_clip_return_changes_playing_status_without_overwriting_stop_or_error(audio):
    p, synth, player = start(audio)
    p.accepted("g", "a")
    p.delta("g", "「完了。」")
    p.complete("g", "「完了。」")
    wait(p, lambda: player.active is not None)
    player.finish()
    wait(p, lambda: not p.can_stop)
    assert "再生完了" in p.message and "再生中" not in p.message
    p.accepted("stop", "a")
    p.delta("stop", "「停止。」")
    wait(p, lambda: player.active is not None)
    p.cancel()
    p.poll()
    assert "停止しました" in p.message and "再生中" not in p.message
    p.accepted("failed", "a")
    p.delta("failed", "「LLM失敗。」")
    wait(p, lambda: player.active is not None)
    p.failed("failed")
    p.poll()
    assert "LLM失敗" in p.message and "再生中" not in p.message


def test_player_observer_exception_blocks_new_audio_until_cleanup_retry(audio):
    p, synth, player = start(audio)
    p.accepted("g", "a")
    p.delta("g", "「一。」「二。」")
    wait(p, lambda: player.active is not None)
    original = player.poll
    def fail():
        raise RuntimeError("synthetic observer failure")
    player.poll = fail
    p.poll()
    assert p.cleanup_unconfirmed and not p.ready
    p.begin_close()
    assert not p.physically_closed
    player.poll = original
    p.retry_cleanup()
    wait(p, lambda: p.physically_closed)


@pytest.mark.parametrize("close_action", ["disable", "begin_close"])
def test_disabled_status_finishes_only_after_worker_and_player_return(audio, close_action):
    p, synth, player = start(audio)
    p.accepted("g", "a")
    p.delta("g", "「終了待ち。」")
    wait(p, lambda: player.active is not None)
    synth.close_release.clear()
    player.auto_release = False
    getattr(p, close_action)()
    assert p.message == "音声：無効（終了確認中）" and not p.physically_closed
    synth.close_release.set()
    wait(p, lambda: p._worker is None)
    assert p.message == "音声：無効（終了確認中）" and not p.physically_closed
    previous = p.revision
    player.release()
    wait(p, lambda: p.physically_closed)
    assert p.message == "音声：無効" and p.revision > previous
    revision = p.revision
    p.poll()
    assert p.revision == revision  # An idle status must not publish on each poll.
