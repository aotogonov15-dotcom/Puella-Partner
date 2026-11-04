"""Audio observes committed/current text; it never owns text persistence."""
from queue import Queue
from threading import Event
import pytest

from app.normal.controller import NormalController
from app.normal.catalog import Catalog
from app.normal.storage import NormalTarget, normal_storage
from app.s1.fake import GenerationEvent
from app.s1.model import TerminalWrite
from test_normal_window import no_live_io
from test_s1_gui import wait
from normal_test_setup import ensure_mains


class AudioSpy:
    def __init__(self):
        self.enabled = self.ready = self.can_stop = self.busy = False
        self.physically_closed = True
        self.cleanup_unconfirmed = self.can_retry_cleanup = False
        self.message, self.revision, self.calls = "音声なし", 0, []
        self.hold_close = self.fail_complete = False

    def enable(self, character_id):
        self.enabled = self.ready = True
        self.physically_closed = False
        self.revision += 1
        return True

    def disable(self):
        self.cancel()
        self.enabled = self.ready = False
        self.begin_close()

    def accepted(self, generation, character_id):
        if self.enabled:
            self.calls.append(("accepted", generation, character_id))

    def delta(self, generation, text):
        if self.enabled:
            self.calls.append(("delta", generation, text))

    def complete(self, generation, text):
        if self.enabled:
            self.calls.append(("complete", generation, text))
            if self.fail_complete:
                raise OSError("synthetic-private-audio-error")
            self.can_stop = self.busy = True
            self.revision += 1

    def failed(self, generation):
        self.calls.append(("failed", generation))
        self.cancel()

    def cancel(self):
        self.calls.append(("cancel",))
        self.can_stop = self.busy = False
        self.revision += 1

    def poll(self):
        pass

    def begin_close(self):
        self.enabled = self.ready = False
        if not self.hold_close:
            self.physically_closed = True

    def retry_cleanup(self):
        self.begin_close()


class Producer:
    def __init__(self, request):
        self.request, self.events, self.physically_finished = request, Queue(), False
        self.stopped = False

    def stop(self):
        self.stopped = True

    def emit(self, kind, text="", generation=None):
        self.events.put(GenerationEvent(generation or self.request.generation, kind, text))


@pytest.fixture
def compose(qapp, tmp_path):
    controllers, audios, producers, releases = [], [], [], []
    def make(hook=None):
        target = NormalTarget.prepare(tmp_path/str(len(controllers)), create=True)
        catalog = Catalog(target.root/"characters")
        audio = AudioSpy()
        c = NormalController(target, storage=normal_storage(target, catalog.characters, hook=hook),
                             audio_factory=lambda *a, **kw: audio, close_timeout=.02)
        controllers.append(c)
        audios.append(audio)
        def create(request):
            assert audio.calls[-1] == ("accepted", request.generation, request.character_id)
            worker = Producer(request)
            producers.append(worker)
            return worker
        c.generation_factory = create
        wait(qapp, c.idle_boundary)
        ensure_mains(qapp, c)
        audio.calls.clear()  # Observe the tested request, not setup navigation.
        assert c.enable_audio()
        return c, audio
    make.releases = releases
    yield make
    for release in releases:
        release()
    for worker in producers:
        worker.physically_finished = True
    for c, audio in zip(controllers, audios):
        audio.hold_close = False
        if c.storage._store:
            c.storage._store.hook = lambda *_: None
        c.begin_close()
        if c.state in ("pending", "unsaved") and c._pending is None:
            c.retry()
        wait(qapp, lambda: c.state == "closed", timeout=4)


def finish(qapp, c, text="描写「完成した合成セリフ。」"):
    wait(qapp, lambda: c.active is not None and c.active.worker is not None)
    worker = c.active.worker
    worker.emit("final", text)
    worker.physically_finished = True
    wait(qapp, c.idle_boundary)
    return worker


def test_audio_starts_only_after_initial_commit_and_rejects_stale_delta(qapp, compose):
    entered, release = Event(), Event()
    compose.releases.append(release.set)
    def hook(stage, command, connection):
        if stage == "before_commit" and not isinstance(command, TerminalWrite):
            entered.set()
            assert release.wait(4)
    c, audio = compose(hook)
    assert c.send("保存順序の合成入力")
    wait(qapp, entered.is_set)
    assert audio.calls == [] and c.active.worker is None
    release.set()
    wait(qapp, lambda: c.active.worker is not None)
    worker = c.active.worker
    worker.emit("delta", "混入してはいけない", generation="retired-generation")
    worker.emit("delta", "途中「合成")
    c.poll()
    assert [x[0] for x in audio.calls] == ["accepted", "delta"]
    assert audio.calls[-1][2] == "途中「合成"
    finish(qapp, c, "保存する正本「本文。」")
    assert c.snapshot.turns[-1].assistant == "保存する正本「本文。」"
    assert [x[0] for x in audio.calls].count("complete") == 1


def test_initial_save_failure_never_admits_audio(qapp, compose):
    def hook(stage, command, connection):
        if stage == "before_begin":
            raise OSError("synthetic-fault")
    c, audio = compose(hook)
    assert c.send("未受付の合成入力")
    wait(qapp, c.idle_boundary)
    assert not c.snapshot.turns and audio.calls == []


def test_audio_observer_exception_cannot_lose_successful_text(qapp, compose):
    c, audio = compose()
    audio.fail_complete = True
    assert c.send("音声故障時の合成入力")
    finish(qapp, c)
    assert c.snapshot.turns[-1].status == "SUCCEEDED"
    assert c.snapshot.turns[-1].assistant and c.can_send
    assert "テキストは継続" in c.audio_message
    assert "synthetic-private" not in c.audio_message


def test_terminal_save_retry_does_not_repeat_audio_or_llm(qapp, compose):
    fault = [True]
    compose.releases.append(lambda: fault.__setitem__(0, False))
    def hook(stage, command, connection):
        if stage == "before_commit" and isinstance(command, TerminalWrite) and fault[0]:
            raise OSError("synthetic-fault")
    c, audio = compose(hook)
    assert c.send("再保存の合成入力")
    wait(qapp, lambda: c.active is not None and c.active.worker is not None)
    worker = c.active.worker
    worker.emit("final", "保存する合成完成文")
    worker.physically_finished = True
    wait(qapp, lambda: c.state == "unsaved")
    assert c.unsaved_text == "保存する合成完成文"
    assert [x[0] for x in audio.calls].count("complete") == 1
    fault[0] = False
    assert c.retry()
    wait(qapp, c.idle_boundary)
    assert c.snapshot.turns[-1].status == "SUCCEEDED"
    assert [x[0] for x in audio.calls].count("complete") == 1


def test_idle_audio_stop_switch_and_resume_preserve_text(qapp, compose):
    c, audio = compose()
    assert c.send("音声だけ残る合成入力")
    finish(qapp, c)
    assert c.active is None and audio.can_stop
    text = c.snapshot.turns[-1].assistant
    c.stop()
    assert not audio.can_stop and c.snapshot.turns[-1].assistant == text
    before = len(audio.calls)
    other = next(x.id for x in c.snapshot.conversations if x.id != c.snapshot.selected)
    assert c.switch(other)
    wait(qapp, c.idle_boundary)
    c.interrupt_resume()
    assert [x[0] for x in audio.calls[before:]].count("cancel") >= 2


def test_normal_close_keeps_db_owned_until_audio_returns(qapp, compose):
    c, audio = compose()
    assert c.send("終了競合の合成入力")
    finish(qapp, c)
    audio.hold_close = True
    c.begin_close()
    wait(qapp, lambda: c.shutdown_unconfirmed)
    assert c.state != "closed" and not c.storage.physically_closed
    assert "終了未確認" in c.message
    audio.hold_close = False
    wait(qapp, lambda: c.state == "closed")
    assert c.storage.physically_closed
