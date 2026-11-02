"""S0 acceptance probes through the real Qt event loop and GUI controls."""
from queue import Queue
from threading import Event
from time import monotonic

import pytest
from PySide6.QtCore import QEventLoop, QTimer, Qt
from PySide6.QtGui import QInputMethodEvent, QKeyEvent
from PySide6.QtWidgets import QMessageBox

from app.s1.controller import ConversationController
from app.s1.fake import GenerationEvent
from app.s1.model import InitialWrite, TerminalWrite
from app.s1.storage import Sandbox, StorageWorker
from app.s1.window import ConversationWindow


def wait(qapp, predicate, timeout=4):
    if predicate():
        return
    loop = QEventLoop()
    timer = QTimer()
    timer.setInterval(5)
    limit = monotonic() + timeout
    def tick():
        if predicate() or monotonic() >= limit:
            loop.quit()
    timer.timeout.connect(tick)
    timer.start()
    loop.exec()
    timer.stop()
    assert predicate(), "Qt condition did not settle"


class ControlledGeneration:
    def __init__(self, request):
        self.request = request
        self.events = Queue()
        self.stopped = False
        self.returned = False

    def emit(self, kind, text="", generation=None):
        self.events.put(GenerationEvent(generation or self.request.generation, kind, text))

    def stop(self):
        self.stopped = True

    @property
    def physically_finished(self):
        return self.returned


@pytest.fixture
def harness(qapp, tmp_path):
    controllers, generations, gates = [], [], []
    def make(hook=None, target=None, factory=None, close_timeout=.05):
        target = target or Sandbox.prepare(tmp_path / ("sandbox-" + str(len(controllers))), create=True)
        def generation_factory(request):
            generation = ControlledGeneration(request)
            generations.append(generation)
            return generation
        storage = StorageWorker(target, hook=hook)
        controller = ConversationController(target, storage=storage,
                                            generation_factory=factory or generation_factory,
                                            close_timeout=close_timeout)
        controllers.append(controller)
        wait(qapp, lambda: controller.state != "starting")
        assert controller.can_send
        return controller
    make.generations = generations
    make.gates = gates
    yield make
    for gate in gates:
        gate.set()
    for generation in generations:
        generation.returned = True
    for controller in controllers:
        controller.storage._store.hook = lambda *args: None
        controller.timer.stop()
        if not controller.storage.physically_closed:
            future = controller.storage.submit("close")
            wait(qapp, future.done)
            wait(qapp, lambda: controller.storage.physically_closed)


def finish(qapp, controller, harness, text="合成の完成返答\n二行目 🙂"):
    generation = harness.generations[-1]
    generation.emit("delta", "途中")
    generation.emit("final", text)
    generation.returned = True
    wait(qapp, lambda: controller.can_send)
    return text


def close(qapp, controller):
    controller.begin_close()
    wait(qapp, lambda: controller.state == "closed")
    assert controller.storage.physically_closed


def test_a1_gui_commits_before_acceptance_freezes_request_and_restarts(qapp, harness):
    entered, release = Event(), Event()
    harness.gates.append(release)
    def hook(stage, command, connection):
        if stage == "before_commit" and isinstance(command, InitialWrite):
            entered.set()
            assert release.wait(3)
    controller = harness(hook)
    window = ConversationWindow(controller)
    accepted = []
    controller.accepted.connect(accepted.append)
    original = "  合成入力\n二行目 🙂  "
    window.editor.setPlainText(original)
    window.send_button.click()
    wait(qapp, entered.is_set)
    assert not accepted and not harness.generations
    assert controller.snapshot.turns == ()
    # The next draft is independent of the submitted immutable request.
    window.editor.setPlainText("編集中の次の文章")
    release.set()
    wait(qapp, lambda: len(harness.generations) == 1)
    request = harness.generations[0].request
    assert request.user == original and request.provider == "fake" and request.history == ()
    assert accepted == [original] and window.editor.toPlainText() == "編集中の次の文章"
    result = finish(qapp, controller, harness)
    assert controller.snapshot.turns[-1].user == original
    assert controller.snapshot.turns[-1].assistant == result
    # New requests get succeeded pairs only; snapshots do not change underneath.
    assert controller.send("次の合成入力")
    wait(qapp, lambda: len(harness.generations) == 2)
    assert harness.generations[-1].request.history == ((original, result),)
    assert request.history == ()
    finish(qapp, controller, harness)
    selected = controller.snapshot.selected
    target = controller.storage.target
    close(qapp, controller)
    window.close()
    restarted = harness(target=Sandbox.prepare(target.root))
    assert restarted.snapshot.selected == selected and len(restarted.snapshot.turns) == 2
    assert restarted.snapshot.turns[0].assistant == result
    assert len(harness.generations) == 2  # No replay on startup.


@pytest.mark.parametrize("mode", ["failure", "stop_uncommitted", "stop_committed"])
def test_a2_initial_failure_and_stop_keep_acceptance_distinct(qapp, harness, mode):
    entered, release = Event(), Event()
    harness.gates.append(release)
    def hook(stage, command, connection):
        if not isinstance(command, InitialWrite):
            return
        if mode == "failure" and stage == "before_begin":
            raise OSError("synthetic")
        if stage == ("after_commit" if mode == "stop_committed" else "before_commit"):
            entered.set()
            assert release.wait(3)
    controller = harness(hook)
    accepted = []
    controller.accepted.connect(accepted.append)
    assert controller.send("合成の初回発言")
    if mode != "failure":
        wait(qapp, entered.is_set)
        controller.stop()
        release.set()
    wait(qapp, lambda: controller.can_send)
    assert not harness.generations
    if mode == "stop_committed":
        assert accepted == ["合成の初回発言"]
        assert controller.snapshot.turns[-1].status == "CANCELLED"
    else:
        assert accepted == [] and controller.snapshot.turns == ()


@pytest.mark.parametrize("winner", ["final", "stop"])
def test_a3_final_stop_winner_is_gui_acceptance_order(qapp, harness, winner):
    controller = harness()
    assert controller.send("合成の競合入力")
    wait(qapp, lambda: len(harness.generations) == 1)
    generation = harness.generations[-1]
    generation.emit("final", "採用順を検証する合成完成文")
    if winner == "final":
        controller.poll()  # Accept final before the later user intent.
        assert controller.active.terminal.status == "SUCCEEDED"
        controller.stop()
    else:
        controller.stop()  # Cancel before accepting the queued final.
    generation.emit("final", "重複通知")
    generation.returned = True
    wait(qapp, lambda: controller.can_send)
    turn = controller.snapshot.turns[-1]
    assert turn.status == ("SUCCEEDED" if winner == "final" else "CANCELLED")
    assert turn.assistant == ("採用順を検証する合成完成文" if winner == "final" else None)
    assert len(controller.snapshot.turns) == 1


@pytest.mark.parametrize("resolution", ["retry", "discard"])
def test_a4_unsaved_is_visible_copyable_and_blocks_send_switch_close(qapp, harness, monkeypatch, resolution):
    failures = [1]
    def hook(stage, command, connection):
        if isinstance(command, TerminalWrite) and command.status == "SUCCEEDED" and stage == "before_commit" and failures[0]:
            failures[0] -= 1
            raise OSError("synthetic")
    controller = harness(hook)
    window = ConversationWindow(controller)
    assert controller.send("保存失敗を検証する合成入力")
    wait(qapp, lambda: len(harness.generations) == 1)
    generation = harness.generations[-1]
    generation.emit("final", "未保存の合成返答\n🙂")
    generation.returned = True
    wait(qapp, lambda: controller.state == "unsaved")
    assert window.unsaved.toPlainText() == controller.unsaved_text
    window.copy_button.click()
    assert qapp.clipboard().text() == "未保存の合成返答\n🙂"
    assert not controller.send("次の合成入力")
    assert not controller.switch(controller.snapshot.conversations[-1].id)
    assert not window.send_button.isEnabled() and not window.conversation_box.isEnabled()
    controller.stop()  # Does not erase final or its obligation.
    controller.begin_close()
    wait(qapp, lambda: controller.shutdown_unconfirmed)
    assert controller.state != "closed" and controller.unsaved_text is not None
    if resolution == "retry":
        window.retry_button.click()
    else:
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.Yes)
        window.discard_button.click()
    wait(qapp, lambda: controller.state == "closed")
    assert len(harness.generations) == 1
    restarted = harness(target=Sandbox.prepare(controller.storage.target.root))
    assert restarted.snapshot.turns[-1].user == "保存失敗を検証する合成入力"
    assert restarted.snapshot.turns[-1].status == ("SUCCEEDED" if resolution == "retry" else "CANCELLED")
    qapp.clipboard().clear()
    window.close()


def test_a5_unconfirmed_initial_cannot_start_until_fenced_and_reconciled(qapp, harness):
    fence = [False]
    def hook(stage, command, connection):
        if isinstance(command, InitialWrite) and stage == "after_commit":
            raise OSError("synthetic unknown after COMMIT")
        if stage == "before_fence" and not fence[0]:
            raise OSError("synthetic fence unavailable")
    controller = harness(hook)
    assert controller.send("結果不明の合成入力")
    wait(qapp, lambda: controller.state == "pending")
    assert not harness.generations and not controller.active.accepted
    assert not controller.send("拒否する入力") and not controller.switch(controller.snapshot.conversations[-1].id)
    controller.retry()
    wait(qapp, lambda: controller.state == "pending")
    assert not harness.generations
    fence[0] = True
    controller.retry()
    wait(qapp, lambda: len(harness.generations) == 1)
    finish(qapp, controller, harness)
    assert len(controller.snapshot.turns) == 1


def test_a6_switch_waits_for_physical_generation_return_and_fences_old_events(qapp, harness):
    controller = harness()
    assert controller.send("旧会話の合成入力")
    wait(qapp, lambda: len(harness.generations) == 1)
    old = harness.generations[-1]
    destination = controller.snapshot.conversations[-1].id
    assert controller.switch(destination)
    old.emit("delta", "古いdelta")
    old.emit("final", "古いfinal")
    wait(qapp, lambda: controller.active.terminal_saved)
    assert controller.snapshot.selected != destination and not controller.can_send
    old.returned = True
    wait(qapp, lambda: controller.can_send)
    assert controller.snapshot.selected == destination and controller.snapshot.turns == ()
    assert controller.send("新会話の合成入力")
    wait(qapp, lambda: len(harness.generations) == 2)
    new = harness.generations[-1]
    new.emit("delta", "遅延delta", generation=old.request.generation)
    new.emit("final", "遅延final", generation=old.request.generation)
    final = finish(qapp, controller, harness)
    assert controller.snapshot.turns[-1].assistant == final
    assert "遅延" not in controller.partial


def test_a9_shutdown_timeout_keeps_gui_responsive_until_physical_worker_return(qapp, harness):
    controller = harness()
    window = ConversationWindow(controller)
    assert controller.send("終了遅延の合成入力")
    wait(qapp, lambda: len(harness.generations) == 1)
    generation = harness.generations[-1]
    window.close()
    wait(qapp, lambda: controller.shutdown_unconfirmed)
    assert controller.state != "closed" and generation.stopped
    assert not controller.storage.physically_closed
    assert "終了未確認" in window.status.text() and window.force_button.isVisibleTo(window)
    for _ in range(5):
        controller.poll()
        assert "終了未確認" in window.status.text()
    # Timers and UI keep receiving events while producer return is unconfirmed.
    heartbeat = []
    QTimer.singleShot(0, lambda: heartbeat.append(True))
    wait(qapp, lambda: bool(heartbeat))
    generation.returned = True
    wait(qapp, lambda: controller.state == "closed")
    assert controller.storage.physically_closed


def test_a10_resume_invalidates_old_generation_without_replay(qapp, harness):
    controller = harness()
    assert controller.send("スリープ前の合成入力")
    wait(qapp, lambda: len(harness.generations) == 1)
    generation = harness.generations[-1]
    controller.interrupt_resume()
    generation.emit("final", "復帰後の遅延結果")
    generation.returned = True
    wait(qapp, lambda: controller.can_send)
    assert controller.snapshot.turns[-1].status == "CANCELLED"
    assert len(harness.generations) == 1
    close(qapp, controller)


def test_multiline_ime_enter_does_not_submit_and_limits_are_finite(qapp, harness):
    controller = harness()
    window = ConversationWindow(controller)
    window.editor.setPlainText("合成入力")
    composition = QInputMethodEvent()
    composition.setCommitString("日本語🙂")
    qapp.sendEvent(window.editor, composition)
    qapp.sendEvent(window.editor, QKeyEvent(QKeyEvent.KeyPress, Qt.Key_Return, Qt.NoModifier))
    assert "日本語🙂" in window.editor.toPlainText() and "\n" in window.editor.toPlainText()
    assert not harness.generations and controller.can_send
    assert not controller.send("あ" * 32768)
    assert not controller.send("NUL\x00")
    assert controller.send("通常の合成入力")
    wait(qapp, lambda: len(harness.generations) == 1)
    generation = harness.generations[-1]
    generation.emit("final", "あ" * 32768)
    generation.returned = True
    wait(qapp, lambda: controller.can_send)
    assert controller.snapshot.turns[-1].status == "FAILED"
    close(qapp, controller)
    window.close()


def test_switch_during_uncommitted_initial_completes_without_stale_selection(qapp, harness):
    entered, release = Event(), Event()
    harness.gates.append(release)
    def hook(stage, command, connection):
        if stage == "before_commit" and isinstance(command, InitialWrite):
            entered.set()
            assert release.wait(3)
    controller = harness(hook)
    assert controller.send("未commit切替の合成入力")
    wait(qapp, entered.is_set)
    destination = controller.snapshot.conversations[-1].id
    assert controller.switch(destination)
    release.set()
    wait(qapp, lambda: controller.can_send and controller.snapshot.selected == destination)
    assert controller._next_selection is None and controller.snapshot.turns == ()
    assert not harness.generations
    close(qapp, controller)


@pytest.mark.parametrize("bad_selection", ["unknown-conversation", None, [], 1, {}])
def test_broken_selection_is_preserved_and_known_conversation_remains_usable(qapp, harness, bad_selection):
    import json
    controller = harness()
    target = controller.storage.target
    close(qapp, controller)
    selection = target.root / "selection.json"
    raw = json.dumps({"conversation_id": bad_selection})
    selection.write_text(raw, encoding="utf-8")
    restarted = harness(target=Sandbox.prepare(target.root))
    assert restarted.snapshot.selected in {c.id for c in restarted.snapshot.conversations}
    assert restarted.snapshot.warning
    assert selection.read_text(encoding="utf-8") == raw
    assert restarted.send("設定破損後の合成入力")
    wait(qapp, lambda: len(harness.generations) == 1)
    finish(qapp, restarted, harness)
    assert selection.read_text(encoding="utf-8") == raw
    close(qapp, restarted)


@pytest.mark.parametrize("event_kind", ["failed", "invalid", "missing_final"])
def test_provider_failure_and_malformed_result_keep_only_saved_user(qapp, harness, event_kind):
    controller = harness()
    assert controller.send("失敗時の合成入力")
    wait(qapp, lambda: len(harness.generations) == 1)
    generation = harness.generations[-1]
    if event_kind == "failed":
        generation.emit("delta", "未完成")
        generation.emit("failed")
    elif event_kind == "invalid":
        generation.emit("final", None)
    generation.returned = True
    wait(qapp, lambda: controller.can_send)
    assert controller.snapshot.turns[-1].status == "FAILED"
    assert controller.snapshot.turns[-1].assistant is None
    close(qapp, controller)


def test_a9_real_storage_close_stall_does_not_freeze_or_release_ownership(qapp, harness):
    entered, release = Event(), Event()
    harness.gates.append(release)
    def hook(stage, command, connection):
        if stage == "before_close":
            entered.set()
            assert release.wait(3)
    controller = harness(hook)
    window = ConversationWindow(controller)
    window.close()
    wait(qapp, entered.is_set)
    wait(qapp, lambda: controller.shutdown_unconfirmed)
    assert controller.storage._store.connection is not None
    assert not controller.storage.physically_closed
    from app.services.store_exclusive import ExclusiveOwner, OwnershipError
    with pytest.raises(OwnershipError):
        ExclusiveOwner(controller.storage.target.database).acquire()
    for _ in range(5):
        controller.poll()
        assert "終了未確認" in window.status.text()
    release.set()
    wait(qapp, lambda: controller.state == "closed")
    assert controller.storage.physically_closed


@pytest.mark.parametrize("notification", [4, 18, "timer_gap"])
def test_a10_native_suspend_resume_and_eventloop_gap_invalidate_result(qapp, harness, notification):
    import ctypes
    from ctypes.wintypes import MSG
    from app.s1.window import SleepFilter
    controller = harness()
    assert controller.send("中断通知前の合成入力")
    wait(qapp, lambda: len(harness.generations) == 1)
    generation = harness.generations[-1]
    if notification == "timer_gap":
        controller._last_poll = monotonic() - 31
        controller.poll()
    else:
        message = MSG()
        message.message = 0x0218
        message.wParam = notification
        SleepFilter(controller).nativeEventFilter(b"windows_generic_MSG", ctypes.addressof(message))
    generation.emit("final", "採用しない旧完成文")
    generation.returned = True
    wait(qapp, lambda: controller.can_send)
    assert controller.snapshot.turns[-1].status == "CANCELLED"
    assert len(harness.generations) == 1
    close(qapp, controller)


def test_finished_producer_with_over_256_deltas_still_accepts_queued_final(qapp, harness):
    controller = harness()
    assert controller.send("大量deltaの合成入力")
    wait(qapp, lambda: len(harness.generations) == 1)
    generation = harness.generations[-1]
    for _ in range(600):
        generation.emit("delta", "a")
    generation.emit("final", "deltaとは異なる正規完成文")
    generation.returned = True
    controller.poll()
    assert controller.active.terminal is None and controller.state == "generating"
    wait(qapp, lambda: controller.can_send)
    assert controller.snapshot.turns[-1].status == "SUCCEEDED"
    assert controller.snapshot.turns[-1].assistant == "deltaとは異なる正規完成文"
    close(qapp, controller)
