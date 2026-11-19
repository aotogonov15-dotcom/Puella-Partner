"""S28限定GUI。承認発行は行わず、通常起動にも接続しない。"""
from hashlib import sha256
from pathlib import Path

from PySide6.QtWidgets import QApplication, QAbstractButton, QComboBox

from app.normal.audio import AudioPipeline, _inspect
from app.normal.controller import NormalController
from app.normal.irodori_launch import canonical
from app.normal.storage import NormalTarget
from app.normal.window import NormalWindow

from .gate import decode, read_bounded, safe_path, write_once
from .gui_operator import _BoundPlayer, _DeviceBinding, _GuiController, _physical_player, _qt_device_snapshot
from .operator import _ImmediateGeneration, _Operator, _OWNER_FAILURE_STATES
from .session_gate import STOP_DELAY_SECONDS, TERMINALS, approved_audio_session
from .session_verify import CLOSURE_SCHEMA, RESULT_SCHEMA
from .transport import trial_peer_factory

COUNTS = dict(start=1, worker=1, preload=1, claim_character=1, generate=3, playback=3, shutdown=1)


def _witness(session, name, **record):
    write_once(Path(session.plan.root) / "evidence" / (name + ".json"),
               dict(plan=session.plan.fingerprint, **record))


class _SessionPlayer(_BoundPlayer):
    """Bound playback, with one exact terminal+release receipt per admitted turn."""
    def __init__(self, session, inner, binding):
        super().__init__(session, inner, binding)
        self.stop_id = None
        self.used_ids = set()
        self.event_times = []

    def _event(self, kind, identity, outcome=""):
        self.events_seen.append(dict(kind=kind, playback_id=identity, outcome=outcome))
        self.event_times.append(self.session.clock())

    def play(self, path, *, playback_id, start_authorized):
        session = self.session
        index = session.counts.get("playback", 0) + 1
        if (index > len(TERMINALS) or index != session.sent or session.released != index - 1
                or session.counts["generate"] != index or not playback_id or playback_id in self.used_ids):
            session.fail("s28_playback_admission_refused")
            return False
        if not self._authorized(start_authorized):
            return False
        session.counts["playback"] = index
        self.used_ids.add(playback_id)
        self.playback_id = playback_id
        self.sequence = []
        self.event_times = []
        try:
            path = safe_path(path)
            self.output_path_sha256 = sha256(canonical(str(path))).hexdigest()
            receipt = decode(read_bounded(Path(session.plan.root) / "evidence" / f"parent-generate-{index}.json"))
            if (receipt["plan"] != session.plan.fingerprint or receipt["kind"] != "generate"
                    or receipt["index"] != index or receipt["output_path_sha256"] != self.output_path_sha256):
                session.fail("s28_playback_source_refused")
                return False
            identity, digest = _inspect(path)
            self.metadata = dict(file_bytes=identity[2], sha256=digest)
            self._event("admitted", playback_id)
            if not self._authorized(start_authorized):
                return False
            accepted = self.inner.play(path, playback_id=playback_id,
                                      start_authorized=lambda: self._authorized(start_authorized))
            if accepted is False:
                session.fail("s28_playback_start_failed")
            return accepted
        except BaseException:
            session.fail("s28_playback_start_failed")
            raise

    def poll(self):
        if not self.shutdown_requested and not self.binding.check():
            self.inner.stop()
        events = self.inner.poll()
        if self.shutdown_requested and self.inner.physically_closed:
            self.binding.retire_outputs()
        index = self.session.counts.get("playback", 0)
        for kind, identity, outcome in events:
            if identity != self.playback_id:
                # Old callback cannot update evidence or the new admission.
                continue
            self._event(kind, identity, outcome)
            self.sequence.append((kind, outcome))
            expected = [("started", ""), ("terminal", TERMINALS[index - 1]), ("released", "")]
            if (self.sequence != expected[:len(self.sequence)]
                    or (index == 2 and kind == "terminal" and self.stop_id != identity)):
                self.session.fail("s28_stop_unconfirmed" if index == 2 else "s28_playback_unconfirmed")
            if self.sequence == expected and not self.session.failure:
                try:
                    _witness(self.session, f"playback-{index}", index=index, playback_id=identity,
                             events=[("admitted", ""), *self.sequence], event_times=self.event_times,
                             file_bytes=self.metadata["file_bytes"], wav_sha256=self.metadata["sha256"],
                             output_path_sha256=self.output_path_sha256)
                except BaseException:
                    self.evidence_failed = True
                    self.session.fail("s11_evidence_failed")
                else:
                    self.receipts.append(self.metadata)
                    self.session.released = index
        return events


class _SessionController(_GuiController):
    def __init__(self, target, session, peer_factory, sink, **kwargs):
        self.sink = sink
        self.saved_count = 0
        self.stop_armed_at = self.second_saved_at = None
        super().__init__(target, session, peer_factory, **kwargs)
        # Fixed synthetic replies do not need the deferred memory send path.
        self.memory_enabled = False

    @property
    def can_send(self):
        return (super().can_send and self.send_count < len(self.plan.turns)
                and self.send_count == self.saved_count == self.session.released and not self.audio.busy)

    def send(self, text):
        if not self.can_send or text != self.plan.turns[self.send_count][0]:
            return False
        if self.plan.armed_stop and self.send_count == 1:
            try:
                armed_at = self.session.clock()
                _witness(self.session, "stop-armed", index=2, observed_at=armed_at)
                self.stop_armed_at = armed_at
            except Exception:
                self.session.fail("s11_evidence_failed")
                return False
        if not NormalController.send(self, text):
            self.session.fail("s28_send_refused")
            return False
        self.send_count += 1
        self.session.sent = self.send_count
        return True

    def _generation(self, request):
        index = self.generation_count
        turns = self.plan.turns
        if (index >= len(turns) or index + 1 != self.send_count or request.character_id != self.plan.character_id
                or request.user != turns[index][0]
                or request.history != tuple((user, assistant) for user, assistant, _ in turns[:index])):
            self.session.fail("s28_generation_refused")
            raise ValueError("s28_generation_refused")
        self.generation_count += 1
        return _ImmediateGeneration(request, turns[index][1])

    def observe_saved(self):
        if not self.idle_boundary() or self.send_count == self.saved_count:
            return
        conversation = self.selected_conversation
        turns = self.snapshot.turns
        if (conversation is None or conversation.role != "MAIN" or conversation.character_id != self.plan.character_id
                or len(turns) != self.send_count or any(
                    (turn.status, turn.user, turn.assistant) != ("SUCCEEDED", user, assistant)
                    for turn, (user, assistant, _) in zip(turns, self.plan.turns))):
            self.session.fail("s28_save_unconfirmed")
            return
        turn = turns[-1]
        observed_at = self.session.clock()
        _witness(self.session, f"saved-{self.send_count}", index=self.send_count, main_id=conversation.id,
                 turn_id=turn.id, seq=turn.seq, observed_at=observed_at)
        self.saved_count = self.send_count
        if self.saved_count == 2:
            self.second_saved_at = observed_at

    def _can_stop_second(self):
        return (self._admitted() and self.send_count == self.saved_count == 2
                and self.active is None and self.session.released == 1 and self.sink.stop_id is None
                and self.session.counts.get("playback") == 2 and self.sink.sequence == [("started", "")]
                and self.audio._job is None and self.audio._playing is not None
                and self.audio._playing.id == self.sink.playback_id)

    def _accept_second_stop(self, **timing):
        # An already-observed end wins even if Stop was due before this poll.
        self.audio.poll()
        self.observe_saved()
        if not self._can_stop_second():
            self.session.fail("s28_unplanned_stop")
            return False
        identity = self.sink.playback_id
        _witness(self.session, "stop", index=2, playback_id=identity,
                 turn_id=self.snapshot.turns[1].id, observed_at=self.session.clock(), **timing)
        self.sink.stop_id = identity
        return True

    def poll_armed_stop(self):
        if self.stop_armed_at is None or not self._can_stop_second():
            return
        # The second clip still owns its reference. Use the same GUI owner and
        # stop path, after both durable text and actual playback start.
        due_at = max(self.second_saved_at, self.sink.event_times[1]) + STOP_DELAY_SECONDS
        if self.session.clock() < due_at:
            return
        try:
            if self._accept_second_stop(due_at=due_at):
                NormalController.stop(self)
        except Exception:
            self.session.fail("s11_evidence_failed")

    def stop(self, reason="user_cancelled"):
        try:
            if self._admitted():
                if self.plan.armed_stop:
                    self.session.fail("s28_operator_aborted")
                else:
                    self._accept_second_stop()
        except BaseException:
            self.session.fail("s11_evidence_failed")
        NormalController.stop(self, reason)

    def enable_audio(self):
        enabled = super().enable_audio()
        if enabled and self.session.live:
            self.irodori_status = "S28当日承認済み・この試験の固定3件まで。"
            self.changed.emit()
        return enabled

    @property
    def audio_message(self):
        return super().audio_message.replace("S27限定", "S28限定")


class _SessionWindow(NormalWindow):
    def render(self):
        super().render()
        if not hasattr(self, "settings_group"):
            return
        c = self.controller
        allowed = {self.main_button, self.audio_toggle_button, self.send_button,
                   self.stop_button, self.close_button, self.retry_button, self.copy_button,
                   self.audio_retry_button}
        for button in self.findChildren(QAbstractButton):
            if button not in allowed:
                button.setEnabled(False)
        for box in self.findChildren(QComboBox):
            box.setEnabled(False)
        self.settings_group.setEnabled(False)
        self.force_button.hide()
        self.editor.setReadOnly(True)
        upcoming = c.plan.turns[c.send_count][0] if c.send_count < len(c.plan.turns) else ""
        if self.editor.toPlainText() != upcoming:
            self.editor.setPlainText(upcoming)
        self.main_button.setEnabled(c._admitted() and not c.main_count and c.can_manage_conversations)
        self.send_button.setEnabled(c.can_send)
        if c.plan.armed_stop:
            self.send_button.setText("2件目を送信・音声停止を予約" if c.send_count == 1 else "送信")
            self.stop_button.setText("試験を中断")
        self.audio_toggle_button.setEnabled(not c.closing and (c.audio.enabled or
            (c._admitted() and not c.prepare_count and c.main_count == 1 and c.idle_boundary())))
        self.audio_toggle_button.setText("音声を無効化" if c.audio.enabled else "限定音声を準備（1回）")
        self.audio_source_box.setItemText(2, "S28限定接続")
        self.setWindowTitle("Puella Partner — S28 限定実機受入" if c.session.live else "Puella Partner — S28 無音Fake")
        self.connection_status.setText("固定応答。外部送信なし。")
        if c.session.failure:
            self.status.setText("試験 UNKNOWN / " + c.session.failure)
        elif c.completed_before_close:
            self.status.setText("3件の保存と再生参照解放を確認しました。終了してください。")
        elif c._can_stop_second():
            self.status.setText("2件目は保存済みです。音声停止を予約済みです。" if c.plan.armed_stop
                                else "2件目は保存済みです。再生中に「停止」を1回押してください。")

    def _confirm_exit_drafts(self):
        return True  # The editor contains only fixed synthetic input.


class _SessionOperator(_Operator):
    result_schema = RESULT_SCHEMA
    closure_schema = CLOSURE_SCHEMA

    def __init__(self, session, peer_factory, player_factory, device_reader):
        super().__init__(session, peer_factory)
        self.binding = _DeviceBinding(session, device_reader)
        self.sink = _SessionPlayer(session, player_factory(self.binding), self.binding)
        self.confirmed_evidence = None
        self.reopen_owner_retained = False
        self.window = None

    def result(self, state, *, deadline_exceeded, closure_details=None):
        result = super().result(state, deadline_exceeded=deadline_exceeded)
        result.update(self.closure_details() if closure_details is None else closure_details)
        result["owner_retained"] |= self.reopen_owner_retained
        return result

    def closure_details(self):
        starts = sum(event["kind"] == "started" for event in self.sink.events_seen)
        return dict(real_playback=starts if self.session.live else 0,
                    simulated_playback_started=0 if self.session.live else starts,
                    playback_events=list(self.sink.events_seen), sink_receipts=len(self.sink.receipts),
                    main_count=self.controller.main_count, confirmed_evidence_sha256=self.confirmed_evidence)

    def complete(self):
        c = self.controller
        return (self.confirmed_evidence is not None and self.saved_before_close
                and c.main_count == c.prepare_count == 1 and c.saved_count == c.send_count == c.generation_count == 3
                and self.session.counts == COUNTS and len(self.sink.receipts) == 3
                and c.storage.physically_closed and c.audio.physically_closed and self.sink.physically_closed)

    def _reopen_wait_failed(self, code, owner_retained):
        self.reopen_owner_retained = owner_retained
        self.fail(code)

    def finished(self):
        from .session_verify import reopen_session, verify_run_evidence

        self.timer.stop()
        try:
            self.binding.close()
            if (self.session.failure is None and not self.check_final_deadline()
                    and self.saved_before_close and not self.sink.evidence_failed
                    and not getattr(self.session, "close_evidence_failed", False)
                    and self.controller.storage.physically_closed and self.controller.audio.physically_closed
                    and self.session.counts == COUNTS and self.sink.physically_closed):
                reopen_session(self.plan, self.session.deadline,
                    on_timeout=lambda retained: self._reopen_wait_failed("s11_deadline", retained),
                    on_interruption=lambda retained: self._reopen_wait_failed("s28_reopen_interrupted", retained))
                self.confirmed_evidence = verify_run_evidence(self.plan, live=self.session.live)
        except BaseException:
            self.session.fail("s28_reopen_or_evidence_unconfirmed")
        finally:
            self.reopen_owner_retained = False
            super().finished()

    def poll(self):
        c = self.controller
        if c is None:
            return
        try:
            self.evidence_failed |= self.sink.evidence_failed
            if not c.closing:
                self.binding.check()
            if (self.session.expired or self.session.failure or c.owner_failure_observed
                    or c.state in _OWNER_FAILURE_STATES or c.audio_cleanup_faulted
                    or c.audio.last_close_failure is not None or c.closing):
                if c.closing:
                    self.phase = "closing"
                super().poll()  # Same-owner cleanup and immutable early UNKNOWN.
                return
            c.observe_saved()
            c.poll_armed_stop()
            if self.session.failure:
                self.fail(self.session.failure)
                return
            if c.saved_count == self.session.released == 3:
                self.saved_before_close = c.completed_before_close = True
            elif c.send_count > self.session.released and c.idle_boundary() and not c.audio.busy:
                self.fail("s28_audio_result_unconfirmed")
            elif c.prepare_count and not c.audio_ready and not c.audio.busy:
                self.fail("s11_prepare_failed")
            self.window.render()
        except Exception:
            self.fail("s28_gui_operator_failed")

    def run(self):
        self.session.check()
        target = NormalTarget.prepare(Path(self.plan.root) / "chat", create=True)
        self.session.create_layout()

        def audio_factory(root, **kwargs):
            return AudioPipeline(root, player_factory=lambda **_: self.sink, max_clips=1, **kwargs)

        self.controller = _SessionController(target, self.session, self.peer_factory,
                                             self.sink, audio_factory=audio_factory)
        try:
            self.window = _SessionWindow(self.controller)
            self.window.show()
        except BaseException:
            self.fail("s28_gui_presentation_failed")
        self.timer.start()
        self.poll()
        while self.controller.state != "closed":
            try:
                self.loop.exec()
            except BaseException:
                self.fail("s11_event_loop_interrupted")
            if self.controller.state != "closed":
                self.fail("s11_event_loop_interrupted")
        self.timer.stop()
        if self.window is not None:
            self.window.close()
            self.window.deleteLater()
        return dict(self.record, closure=self.closure)


def run_approved_audio_session(plan, approval):
    """Trusted caller API, only after the user approves this exact live plan."""
    from .session_verify import verify_audio_session

    with approved_audio_session(plan, approval) as session:
        application = QApplication.instance() or QApplication([])
        previous = application.quitOnLastWindowClosed()
        application.setQuitOnLastWindowClosed(False)
        try:
            result = _SessionOperator(session, lambda spec: trial_peer_factory(session, spec),
                lambda binding: _physical_player(session, binding), _qt_device_snapshot).run()
            if result["state"] == "PASS":
                verify_audio_session(plan, result)
            return result
        finally:
            application.setQuitOnLastWindowClosed(previous)
