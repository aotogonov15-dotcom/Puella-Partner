"""S9 audio core contracts with injected stdlib-only synthesizers and players."""
from dataclasses import FrozenInstanceError
from threading import Event, get_ident

import pytest

import app.normal.audio as audio_module
from app.normal.audio import AudioPipeline
from test_s8_audio import Player, Synth, no_real_io, wait


class CancellableSynth(Synth):
    """Cancellation receipt and physical return are independently controllable."""
    def __init__(self):
        super().__init__()
        self.prepare_gates = {}
        self.prepare_tokens = []
        self.generation_tokens = []
        self.prepare_fail_calls = set()
        self.close_entered = Event()
        self.write_partial = False
        self.lose_ready_after_generation = False
        self._ready = False
        self.ready_checks = []

    @property
    def ready(self):
        self.ready_checks.append(get_ident())
        return self._ready

    def prepare(self, character):
        raise AssertionError("cancellable preparation must be selected")

    def generate(self, text, path):
        raise AssertionError("cancellable generation must be selected")

    def prepare_cancellable(self, character, cancel_event):
        self.prepared.append(character)
        self.thread_ids.append(get_ident())
        self.prepare_tokens.append(cancel_event)
        call = len(self.prepared)
        gate = self.prepare_gates.get(call)
        if gate is not None:
            assert gate.wait(8), "synthetic prepare gate timeout"
        if call in self.prepare_fail_calls:
            raise RuntimeError("synthetic preparation refusal")
        self._ready = True

    def generate_cancellable(self, text, path, cancel_event):
        self.generation_tokens.append(cancel_event)
        if self.write_partial:
            path.write_bytes(b"synthetic-writer-owned")
        try:
            Synth.generate(self, text, path)
        finally:
            if self.lose_ready_after_generation:
                self._ready = False

    def close(self):
        self.close_entered.set()
        super().close()


@pytest.fixture
def core(tmp_path):
    pipelines, synthesizers = [], []

    def factory(synth, before=None):
        synthesizers.append(synth)
        calls = []
        def construct():
            if before is not None:
                before()
            calls.append(get_ident())
            return synth
        construct.calls = calls
        return construct

    def make(synth=None):
        synth = CancellableSynth() if synth is None else synth
        players = []
        def player_factory(**kwargs):
            player = Player(**kwargs)
            players.append(player)
            return player
        root = tmp_path / str(len(pipelines))
        root.mkdir()
        pipeline = AudioPipeline(root, synthesizer_factory=factory(synth),
                                 player_factory=player_factory)
        pipelines.append((pipeline, players))
        return pipeline, synth, players

    make.factory = factory
    yield make
    for synth in synthesizers:
        synth.release.set()
        synth.prepare_release.set()
        synth.close_release.set()
        synth.close_fail = False
        for gate in getattr(synth, "prepare_gates", {}).values():
            gate.set()
    for pipeline, players in pipelines:
        for player in players:
            player.auto_release = True
            player.release_failed = False
            player.release()
        pipeline.begin_close()
        pipeline.retry_cleanup()
        wait(pipeline, lambda: pipeline.physically_closed)


def test_optional_cancellation_hooks_and_readiness_stay_on_one_worker(core):
    p, synth, players = core()
    owner = get_ident()
    assert p.enable("a")
    wait(p, lambda: p.ready)
    p.accepted("turn", "a")
    p.delta("turn", "「確認する合成音声。」")
    wait(p, lambda: players[-1].active is not None)
    assert len(synth.prepare_tokens) == len(synth.generation_tokens) == 1
    assert len(set(synth.thread_ids + synth.ready_checks)) == 1
    assert owner not in synth.thread_ids + synth.ready_checks
    p.cancel()
    assert p.ready  # A ready backend is retained when cancellation keeps it ready.
    assert synth.prepared == ["a"]


def test_cancelled_prepare_keeps_busy_unknown_until_return_then_same_character_prepares(core, monkeypatch):
    p, synth, players = core()
    synth.prepare_gates[1] = Event()
    clock = [100.0]
    monkeypatch.setattr(audio_module, "monotonic", lambda: clock[0])
    assert p.enable("a")
    wait(p, lambda: len(synth.prepared) == 1)
    ticket = p._preparation
    with pytest.raises(FrozenInstanceError):
        ticket.character = "different"
    p.cancel()
    assert synth.prepare_tokens[0].is_set() and not ticket.settled.is_set()
    assert p.busy and p.can_stop and not p.ready and not p.physically_closed
    assert not p.enable("a")
    assert not p.configure_synthesizer(lambda: CancellableSynth(), "new")
    clock[0] = 103.0
    p.poll()
    assert p.cleanup_unconfirmed and "終了未確認" in p.message
    synth.prepare_gates[1].set()
    wait(p, lambda: not p.busy)
    assert ticket.settled.is_set() and not p.ready and not p.cleanup_unconfirmed
    p.accepted("new-turn", "a")
    p.delta("new-turn", "「次の返答だけです。」")
    wait(p, lambda: players[-1].active is not None)
    assert synth.prepared == ["a", "a"]
    assert p._preparation.epoch > ticket.epoch
    assert [text for text, path in synth.generated] == ["次の返答だけです。"]


@pytest.mark.parametrize("late_kind", ["ready", "prepare_failed"])
def test_superseded_queue_is_skipped_and_same_character_late_preparation_cannot_win(core, late_kind):
    p, synth, players = core()
    synth.prepare_gates[1] = Event()
    synth.prepare_gates[2] = Event()
    assert p.enable("a")
    wait(p, lambda: len(synth.prepared) == 1)
    first = p._preparation
    p.accepted("middle", "b")
    middle = p._preparation
    p.accepted("latest", "a")
    latest = p._preparation
    p.delta("latest", "「現在の返答です。」")
    assert first.cancelled.is_set() and middle.cancelled.is_set()
    # Even a fabricated early notification cannot stand in for physical return.
    p._worker.events.put((late_kind, first))
    p.poll()
    assert not p.ready and p._current.mode == "active"
    synth.prepare_gates[1].set()
    wait(p, lambda: len(synth.prepared) == 2)
    assert synth.prepared == ["a", "a"] and middle.settled.is_set()
    assert not latest.settled.is_set()
    p._worker.events.put((late_kind, first))
    p.poll()
    assert not p.ready and p._current.mode == "active" and not players[-1].started
    synth.prepare_gates[2].set()
    wait(p, lambda: players[-1].active is not None)
    assert p.ready and p._preparation is latest
    assert [text for text, path in synth.generated] == ["現在の返答です。"]


@pytest.mark.parametrize("action", ["disable", "begin_close"])
def test_prepare_cancellation_does_not_release_close_barrier_or_start_another_backend(core, action):
    p, synth, players = core()
    synth.prepare_gates[1] = Event()
    synth.close_release.clear()
    assert p.enable("a")
    wait(p, lambda: len(synth.prepared) == 1)
    worker = p._worker
    replacement = core.factory(CancellableSynth())
    getattr(p, action)()
    assert synth.prepare_tokens[0].is_set()
    assert not p.ready and p.busy and not p.physically_closed
    assert not synth.close_entered.is_set()
    assert not p.configure_synthesizer(replacement, "replacement")
    assert not replacement.calls and p._worker is worker
    synth.prepare_gates[1].set()
    wait(p, synth.close_entered.is_set)
    assert not p.physically_closed and not p.ready and not replacement.calls
    synth.close_release.set()
    wait(p, lambda: p.physically_closed)
    assert not p._prepare_jobs and not players[-1].started


def test_cancelled_generation_retains_partial_file_until_writer_return_and_reuses_ready_model(core):
    p, synth, players = core()
    assert p.enable("a")
    wait(p, lambda: p.ready)
    synth.write_partial = True
    synth.release.clear()
    p.accepted("old", "a")
    p.delta("old", "「取り消す区切りです。」")
    wait(p, synth.entered.is_set)
    job = p._job
    assert job.path.exists()
    p.cancel()
    assert synth.generation_tokens[0].is_set()
    assert job.path.exists() and p._job is job and p.busy
    synth.release.set()
    wait(p, lambda: p._job is None)
    assert not job.path.exists() and not players[-1].started and p.ready
    p.accepted("new", "a")
    p.delta("new", "「次の区切りです。」")
    wait(p, lambda: players[-1].active is not None)
    assert synth.prepared == ["a"]


def test_lost_backend_readiness_after_cancel_requires_fresh_prepare_for_next_same_character(core):
    p, synth, players = core()
    assert p.enable("a")
    wait(p, lambda: p.ready)
    synth.lose_ready_after_generation = True
    synth.release.clear()
    p.accepted("old", "a")
    p.delta("old", "「取り消される返答です。」")
    wait(p, synth.entered.is_set)
    p.cancel()
    synth.release.set()
    wait(p, lambda: p._job is None)
    assert not p.ready and not players[-1].started
    synth.lose_ready_after_generation = False
    p.accepted("new", "a")
    p.delta("new", "「新しい返答です。」")
    wait(p, lambda: players[-1].active is not None)
    assert synth.prepared == ["a", "a"]
    assert [text for text, path in synth.generated] == ["取り消される返答です。", "新しい返答です。"]


def test_new_operation_accepted_before_old_cancel_return_reprepares_after_readiness_loss(core):
    p, synth, players = core()
    assert p.enable("a")
    wait(p, lambda: p.ready)
    synth.lose_ready_after_generation = True
    synth.release.clear()
    p.accepted("old", "a")
    p.delta("old", "「遅れて帰る旧区切りです。」")
    wait(p, synth.entered.is_set)
    old = p._job
    p.accepted("new", "a")
    p.delta("new", "「待機中の新しい返答です。」")
    assert old.cancelled.is_set()
    synth.prepare_gates[2] = Event()
    synth.release.set()
    wait(p, lambda: len(synth.prepared) == 2)
    assert not p.ready and not players[-1].started
    assert [text for text, path in synth.generated] == ["遅れて帰る旧区切りです。"]
    synth.lose_ready_after_generation = False
    synth.prepare_gates[2].set()
    wait(p, lambda: players[-1].active is not None)
    assert [text for text, path in synth.generated] == ["遅れて帰る旧区切りです。", "待機中の新しい返答です。"]
    assert len(players[-1].started) == 1


def test_failure_that_loses_readiness_never_retries_failed_operation(core):
    p, synth, players = core()
    assert p.enable("a")
    wait(p, lambda: p.ready)
    synth.lose_ready_after_generation = synth.fail = True
    p.accepted("failed", "a")
    p.delta("failed", "「失敗する合成区切りです。」「追加を生成しません。」")
    wait(p, lambda: p._job is None and p._current.mode == "cancelled")
    assert not p.ready and synth.prepared == ["a"]
    assert len(synth.generated) == 1 and not players[-1].started
    synth.lose_ready_after_generation = synth.fail = False
    p.accepted("new", "a")
    p.delta("new", "「失敗後の新しい返答です。」")
    wait(p, lambda: players[-1].active is not None)
    assert synth.prepared == ["a", "a"] and len(synth.generated) == 2


def test_configure_is_resource_free_revision_noop_and_rejects_enabled_state(core):
    p, original, players = core()
    assert p.synthesizer_revision == "default-fake"
    selected, ignored = CancellableSynth(), CancellableSynth()
    first, second = core.factory(selected), core.factory(ignored)
    assert p.configure_synthesizer(first, "selected-model-v1")
    assert not first.calls and not second.calls and not p.enabled
    assert p.configure_synthesizer(second, "selected-model-v1")
    assert p.synthesizer_factory is first
    assert not p.configure_synthesizer(None, "invalid")
    assert not p.configure_synthesizer(first, "")
    assert p.enable("a")
    wait(p, lambda: p.ready)
    assert not p.configure_synthesizer(second, "selected-model-v1")
    assert not p.configure_synthesizer(second, "selected-model-v2")
    assert len(first.calls) == 1 and not second.calls and not original.prepared


def test_configure_waits_for_failed_close_and_actual_player_release_then_starts_fresh_worker(core):
    p, first, players = core()
    assert p.enable("a")
    wait(p, lambda: p.ready)
    worker = p._worker
    p.accepted("finished", "a")
    p.delta("finished", "「解放を待つ再生参照です。」")
    wait(p, lambda: players[-1].active is not None)
    players[-1].auto_release = False
    first.close_fail = True
    p.disable()
    wait(p, lambda: p.cleanup_unconfirmed)
    second = CancellableSynth()
    def prior_resources_closed():
        assert first.closed and not worker.thread.is_alive()
    replacement = core.factory(second, prior_resources_closed)
    assert not p.configure_synthesizer(replacement, "next-model")
    assert p._worker is worker and not replacement.calls
    first.close_fail = False
    p.retry_cleanup()
    wait(p, lambda: p._worker is None)
    assert not p.physically_closed
    assert not p.configure_synthesizer(replacement, "next-model")
    assert not replacement.calls
    players[-1].release()
    wait(p, lambda: p.physically_closed)
    assert p.configure_synthesizer(replacement, "next-model")
    assert not replacement.calls
    assert p.enable("a")
    wait(p, lambda: p.ready)
    assert p._worker is not worker and second.prepared == ["a"]
    assert len(replacement.calls) == 1 and p.synthesizer_revision == "next-model"


def test_failed_resource_free_factory_settles_unstarted_preparation_and_can_be_replaced(core):
    p, synth, players = core()
    def broken_factory():
        raise RuntimeError("synthetic constructor refusal")
    assert p.configure_synthesizer(broken_factory, "broken")
    assert p.enable("a")
    wait(p, lambda: p._worker is None)
    assert not p.ready and not p._prepare_jobs and not p.busy
    p.disable()
    wait(p, lambda: p.physically_closed)
    assert p.configure_synthesizer(core.factory(synth), "repaired")
    assert p.enable("a")
    wait(p, lambda: p.ready)
    assert synth.prepared == ["a"]


def test_successful_file_with_lost_runtime_cancels_only_audio_instead_of_waiting_forever(core):
    p, synth, players = core()
    assert p.enable("a")
    wait(p, lambda: p.ready)
    synth.lose_ready_after_generation = True
    p.accepted("lost-runtime", "a")
    p.delta("lost-runtime", "「以後の準備を失う合成区切りです。」「生成しない続きです。」")
    wait(p, lambda: p._job is None and p._current.mode == "cancelled")
    assert not p.ready and not p.can_stop and not players[-1].started
    assert len(synth.generated) == 1 and synth.prepared == ["a"]
    assert not p._clips


def test_prepare_return_without_backend_ready_requires_explicit_retry(core, monkeypatch):
    p, synth, players = core()
    visible = [False]
    original = CancellableSynth.ready.fget
    monkeypatch.setattr(CancellableSynth, "ready", property(
        lambda backend: original(backend) and visible[0]))
    assert p.enable("a")
    wait(p, lambda: not p._preparing)
    assert not p.ready and not p.busy and "準備に失敗" in p.message
    assert not players[-1].started and not synth.generated
    visible[0] = True
    assert p.enable("a")
    wait(p, lambda: p.ready)
    assert synth.prepared == ["a", "a"]


def test_legacy_prepare_ignoring_cancel_still_cannot_publish_late_ready(core):
    legacy = Synth()
    legacy.prepare_release.clear()
    p, synth, players = core(legacy)
    assert p.enable("a")
    wait(p, lambda: legacy.prepared == ["a"])
    p.cancel()
    assert p.busy and not p.ready
    legacy.prepare_release.set()
    wait(p, lambda: not p.busy)
    assert not p.ready and not players[-1].started
    p.accepted("fresh", "a")
    p.delta("fresh", "「従来APIで生成する新しい区切りです。」")
    wait(p, lambda: players[-1].active is not None)
    assert p.ready and legacy.prepared == ["a", "a"]
    assert [text for text, path in legacy.generated] == ["従来APIで生成する新しい区切りです。"]
