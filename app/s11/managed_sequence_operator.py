"""Run the fixed four-turn registered-voice trial on the normal GUI owners."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from PySide6.QtWidgets import QAbstractButton, QComboBox

from app.llm.http_offline import SyntheticBackend
from app.normal.audio import _inspect
from app.normal.controller import NormalController
from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError
from app.normal.window import NormalWindow

from . import gate
from .gui_operator import _BoundPlayer, _physical_player, _qt_device_snapshot, _run_gui
from .managed_reference_operator import _ManagedGuiController, _ManagedGuiOperator
from .managed_sequence_gate import (ACTIONS, CLIP_TURNS, RESULT_PREFIX, STOP_DELAY_SECONDS, TERMINALS,
                                    approved_managed_sequence)
from .operator import _Operator, _OWNER_FAILURE_STATES


def _record(session, name, **values):
    path = Path(session.plan.root) / "evidence" / (name + ".json")
    gate.write_once(path, dict(plan=session.plan.fingerprint, **values))


class _SequencePlayer(_BoundPlayer):
    terminals = TERMINALS

    def __init__(self, session, inner, binding):
        super().__init__(session, inner, binding)
        self.used_ids = set()
        self.event_times = []
        self.action_id = None
        self.output_path_sha256 = None

    def _event(self, kind, playback_id, outcome, *, observed_at):
        self.events_seen.append(dict(kind=kind, playback_id=playback_id, outcome=outcome))
        self.event_times.append(observed_at)

    def play(self, path, *, playback_id, start_authorized):
        session = self.session
        index = session.counts.get("playback", 0) + 1
        if (index > len(self.terminals) or len(self.receipts) != index - 1
                or session.counts["generate"] != index or not playback_id or playback_id in self.used_ids):
            session.fail("s45_playback_admission_refused")
            return False
        if not self._authorized(start_authorized):
            return False
        session.counts["playback"] = index
        self.used_ids.add(playback_id)
        self.playback_id, self.action_id = playback_id, None
        self.sequence, self.event_times = [], []
        try:
            path = gate.safe_path(path, exists=True)
            self.output_path_sha256 = sha256(canonical(str(path))).hexdigest()
            generation = (Path(session.plan.root) / "evidence" / f"reference-generate-{index}.json")
            receipt = gate.decode(gate.read_bounded(generation))
            if (receipt["plan"] != session.plan.fingerprint or receipt["index"] != index
                    or receipt["output_path_sha256"] != self.output_path_sha256):
                gate.refused("s45_playback_source_refused")
            identity, digest = _inspect(path)
            self.metadata = dict(file_bytes=identity[2], sha256=digest)
            self._event("admitted", playback_id, "", observed_at=session.clock())
            accepted = self._authorized(start_authorized) and self.inner.play(
                path, playback_id=playback_id, start_authorized=lambda: self._authorized(start_authorized))
            if not accepted:
                session.fail("s45_playback_start_failed")
            return accepted
        except Exception:
            session.fail("s45_playback_start_failed")
            return False

    def poll(self):
        if not self.shutdown_requested and not self.binding.check():
            self.inner.stop()
        events = self.inner.poll()
        if self.shutdown_requested and self.inner.physically_closed:
            self.binding.retire_outputs()
        session = self.session
        index = session.counts.get("playback", 0)
        for kind, playback_id, outcome in events:
            if playback_id != self.playback_id:
                continue
            self._event(kind, playback_id, outcome, observed_at=session.clock())
            self.sequence.append((kind, outcome))
            expected = [("started", ""), ("terminal", self.terminals[index - 1]), ("released", "")]
            if (self.sequence != expected[:len(self.sequence)]
                    or (kind == "terminal" and outcome == "cancelled" and self.action_id != playback_id)):
                session.fail("s45_playback_outcome_unconfirmed")
            if self.sequence == expected and session.failure is None:
                try:
                    _record(session, f"playback-{index}", index=index, playback_id=playback_id,
                            events=[("admitted", ""), *self.sequence], event_times=self.event_times,
                            file_bytes=self.metadata["file_bytes"], wav_sha256=self.metadata["sha256"],
                            output_path_sha256=self.output_path_sha256)
                    self.receipts.append(self.metadata)
                except Exception:
                    self.evidence_failed = True
                    session.fail("s11_evidence_failed")
        return events


class _SequenceController(_ManagedGuiController):
    def __init__(self, target, session, peer_factory, sink, **kwargs):
        self.main_id = self.sub_id = None
        self.sink = sink
        super().__init__(target, session, peer_factory, use_mock_http=True,
                         backend_factory=self._fixed_response, **kwargs)
        self.memory_enabled = False
        submit = self.storage.submit

        def observe_submission(operation, *args, **options):
            if operation == "close" and self.session.failure is None:
                try:
                    _record(self.session, "storage-close", observed_at=self.session.clock(),
                            audio_closed=self.audio.physically_closed)
                except Exception:
                    self.session.fail("s11_evidence_failed")
            return submit(operation, *args, **options)

        self.storage.submit = observe_submission

    def _fixed_response(self, request, _control):
        turn = next(turn for turn in self.plan.turns if turn[1] == request.user)
        body = canonical({"segments": [dict(kind=kind, text=text) for kind, text in turn[2]]}).decode("utf-8")
        return SyntheticBackend(body, delay=0)

    @property
    def can_send(self):
        if (self.send_count >= len(self.plan.turns) or not super().can_send
                or self.audio.busy or len(self.sink.receipts) != sum(turn <= self.send_count for turn in CLIP_TURNS)):
            return False
        role = self.plan.turns[self.send_count][0]
        wanted = self.main_id if role == "MAIN" else self.sub_id
        return wanted is not None and self.snapshot.selected == wanted

    def send(self, text):
        if not self.can_send or text != self.plan.turns[self.send_count][1]:
            return False
        index = self.send_count + 1
        try:
            selected = self.selected_conversation
            _record(self.session, f"turn-{index}", index=index, role=selected.role,
                    conversation_id=selected.id, observed_at=self.session.clock())
            if not NormalController.send(self, text):
                gate.refused("s45_send_refused")
        except Exception:
            self.session.fail("s45_send_refused")
            return False
        self.send_count = index
        return True

    def _generation(self, request):
        index = self.generation_count
        if index < len(self.plan.turns):
            role, user, _ = self.plan.turns[index]
            wanted = self.main_id if role == "MAIN" else self.sub_id
            history = tuple((self.plan.turns[i][1], self.plan.responses[i])
                            for i in range(index) if self.plan.turns[i][0] == role)
            if (self.send_count == index + 1 and self.mode == "http-offline" and request.structured_reply
                    and request.character_id == self.plan.character_id and request.conversation_id == wanted
                    and request.user == user and request.history == history):
                self.generation_count += 1
                return NormalController._generation(self, request)
        self.session.fail("s45_request_refused")
        gate.refused("s45_request_refused")

    def begin_close(self):
        if not self.closing:
            self.session.fail("s45_operator_aborted")
        NormalController.begin_close(self)


class _SequenceWindow(NormalWindow):
    def render(self):
        super().render()
        if not hasattr(self, "settings_group"):
            return
        c = self.controller
        allowed = {self.main_button, self.audio_toggle_button, self.send_button, self.close_button}
        for button in self.findChildren(QAbstractButton):
            if button not in allowed:
                button.setEnabled(False)
        for box in self.findChildren(QComboBox):
            box.setEnabled(False)
        self.settings_group.setEnabled(False)
        self.force_button.hide()
        self.editor.setReadOnly(True)
        index = c.send_count
        text = c.plan.turns[index][1] if index < len(c.plan.turns) else ""
        if self.editor.toPlainText() != text:
            self.editor.setPlainText(text)
        self.main_button.setEnabled(c._admitted() and not c.main_count and c.can_manage_conversations
                                    and c.preferences.structured_reply)
        self.audio_toggle_button.setEnabled(c._admitted() and not c.prepare_count and c.main_id is not None)
        self.audio_toggle_button.setText("登録音源を準備（1回）")
        self.send_button.setEnabled(c.can_send)
        labels = ("送信", "送信・MAIN切替を予約", "送信・音声停止を予約", "送信・終了を予約")
        self.send_button.setText(labels[index] if index < len(labels) else "送信済み")
        self.close_button.setText("試験を中断")
        mode = "限定実機" if c.session.live else "無音模擬"
        self.setWindowTitle("Puella Partner — S45 登録音源の往復 " + mode)
        self.connection_status.setText("固定応答4件。外部送信・課金なし。")
        if c.session.failure:
            self.status.setText("試験 UNKNOWN / " + c.session.failure)

    def _confirm_exit_drafts(self):
        return True  # The editor contains only fixed synthetic input.


class _SequenceOperator(_ManagedGuiOperator):
    player_type = _SequencePlayer
    window_type = _SequenceWindow

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.expected_counts.update(generate=len(CLIP_TURNS), playback=len(CLIP_TURNS))
        self.saved_times = []
        self.sub_requested = False
        self.confirmed_evidence = None

    def _reference_result_prefix(self):
        return RESULT_PREFIX

    def _controller(self, target, audio_factory):
        controller = _SequenceController(target, self.session, self.peer_factory, self.sink, audio_factory=audio_factory)
        controller.reference_completed.connect(self._registered)
        return controller

    def _observe_saved(self):
        c = self.controller
        index = c.send_count
        if index == len(self.saved_times) or not c.idle_boundary():
            return
        role = self.plan.turns[index - 1][0]
        entries = [(user, self.plan.responses[i]) for i, (target, user, _) in enumerate(self.plan.turns[:index])
                   if target == role]
        selected = c.selected_conversation
        turns = c.snapshot.turns
        history = "\n\n".join(f"あなた [保存済み]\n{user}\n\nキャラクター\n{response}"
                              for user, response in entries)
        if (index != len(self.saved_times) + 1 or selected.role != role
                or selected.id != (c.main_id if role == "MAIN" else c.sub_id)
                or [(turn.status, turn.user, turn.assistant) for turn in turns] != [
                    ("SUCCEEDED", user, response) for user, response in entries]
                or self.window.history.toPlainText() != history):
            gate.refused("s45_save_unconfirmed")
        turn = turns[-1]
        observed = self.session.clock()
        _record(self.session, f"saved-{index}", index=index, role=role, conversation_id=selected.id,
                turn_id=turn.id, seq=turn.seq, observed_at=observed, gui_match=True)
        self.saved_times.append(observed)

    def _advance_selection(self):
        c = self.controller
        if not c.idle_boundary() or c.selected_conversation is None:
            return
        selected = c.selected_conversation
        if c.main_count and c.main_id is None:
            if selected.role != "MAIN" or selected.character_id != self.plan.character_id:
                gate.refused("s45_main_unconfirmed")
            c.main_id = selected.id
        if c.send_count == 1 and len(self.saved_times) == 1 and len(self.sink.receipts) == 2 and not c.audio.busy:
            if not self.sub_requested:
                self.session.check()
                self.sub_requested = True
                if not NormalController.create_sub(c, "S45 固定SUB"):
                    gate.refused("s45_sub_create_refused")
            elif c.sub_id is None:
                if (selected.role != "SUB" or selected.main_id != c.main_id
                        or selected.character_id != self.plan.character_id or c.snapshot.turns):
                    gate.refused("s45_sub_unconfirmed")
                c.sub_id = selected.id

    def _advance_action(self):
        c, sink = self.controller, self.sink
        index = c.send_count
        action = ACTIONS.get(index)
        if action is None or len(self.saved_times) != index or not c.idle_boundary():
            return
        c.audio.poll()
        clip_index = self.session.counts.get("playback", 0)
        if (not clip_index or CLIP_TURNS[clip_index - 1] != index
                or sink.sequence != [("started", "")] or sink.action_id is not None
                or c.audio._job is not None or c.audio._playing is None
                or c.audio._playing.id != sink.playback_id):
            return
        receipt = gate.decode(gate.read_bounded(self.evidence_root / f"reference-generate-{clip_index}.json"))
        due = max(self.saved_times[-1], sink.event_times[1], receipt["observed_at"]) + STOP_DELAY_SECONDS
        observed = self.session.clock()
        if observed < due:
            return
        # Consume the action only while the exact source is still active and
        # after earlier player/cancellation events have been drained.
        self.session.check()
        progress = sink.inner.unplayed_pcm(sink.playback_id)
        if progress is None:
            gate.refused("s45_in_flight_audio_unconfirmed")
        processed, duration = progress
        sink.action_id = sink.playback_id
        _record(self.session, f"action-{index}", index=index, action=action, playback_id=sink.playback_id,
                observed_at=observed, due_at=due, pcm_processed_us=processed, pcm_duration_us=duration)
        self.session.check()
        if sink.inner.unplayed_pcm(sink.playback_id) is None:
            gate.refused("s45_in_flight_audio_unconfirmed")
        if action == "switch":
            if not NormalController.switch(c, c.main_id):
                gate.refused("s45_switch_refused")
        elif action == "stop":
            NormalController.stop(c)
        else:
            self.saved_before_close = True
            self.phase = "closing"
            NormalController.begin_close(c)

    def poll(self):
        c = self.controller
        if c is None:
            return
        try:
            self.evidence_failed |= self.sink.evidence_failed
            if not c.closing:
                self.binding.check()
            if (c.closing or self.session.expired or self.session.failure or c.owner_failure_observed
                    or c.state in _OWNER_FAILURE_STATES or c.audio_cleanup_faulted
                    or c.audio.last_close_failure is not None):
                if c.closing:
                    self.phase = "closing"
                _Operator.poll(self)  # Preserve the existing physical owner and immutable failure.
                return
            self._register_if_ready()
            if c.registration_ready and not c.preferences.structured_reply and c.idle_boundary():
                if not NormalController.apply_preferences(c, replace(c.preferences, structured_reply=True)):
                    gate.refused("s45_settings_refused")
            self._observe_saved()
            self._advance_selection()
            self._advance_action()
            if (c.prepare_count and not c.audio_ready and not c.audio.busy) or (
                    c.send_count and c.idle_boundary() and not c.audio.busy
                    and len(self.sink.receipts) < sum(turn <= c.send_count for turn in CLIP_TURNS)):
                self.fail("s45_audio_result_unconfirmed")
            self.window.render()
        except TtsWorkerError as error:
            self.fail(error.code)
        except Exception:
            self.fail("s45_operator_failed")

    def closure_details(self):
        events = self.sink.events_seen
        digest = None
        if self.confirmed_evidence is not None:
            digest, events, _, _ = self.confirmed_evidence
        starts = sum(event["kind"] == "started" for event in events)
        return dict(real_playback=starts if self.session.live else 0,
                    simulated_playback_started=0 if self.session.live else starts,
                    playback_events=list(events), sink_receipts=len(self.sink.receipts),
                    confirmed_evidence_sha256=digest)

    def result(self, state, *, deadline_exceeded, closure_details=None):
        record = _Operator.result(self, state, deadline_exceeded=deadline_exceeded)
        record.update(self.closure_details() if closure_details is None else closure_details)
        if state == "PASS" and self.confirmed_evidence is not None:
            record["wav_metadata"] = self.confirmed_evidence[2]
        return record

    def complete(self):
        c = self.controller
        return (self.confirmed_evidence is not None and self.saved_before_close
                and c.main_count == c.prepare_count == 1 and c.registration_ready
                and len(self.saved_times) == c.send_count == c.generation_count == len(self.plan.turns)
                and len(self.sink.receipts) == len(CLIP_TURNS) and self.session.counts == self.expected_counts
                and c.audio.physically_closed and c.storage.physically_closed and self.sink.physically_closed)

    def finished(self):
        from .managed_sequence_verify import verify_sequence_body

        c = self.controller
        try:
            if (self.session.failure is None and not self.check_final_deadline() and self.saved_before_close
                    and c.storage.physically_closed and c.audio.physically_closed and self.sink.physically_closed):
                verified = verify_sequence_body(self.plan, live=self.session.live)
                observed = (self.sink.events_seen, self.sink.receipts, self.close_wait_observed)
                if canonical(observed) != canonical(verified[1:]):
                    gate.refused("s45_evidence_unconfirmed")
                self.confirmed_evidence = verified
        except Exception:
            self.session.fail("s45_evidence_unconfirmed")
        finally:
            super().finished()

    def run(self):
        from .managed_sequence_verify import verify_published_sequence

        result = super().run()
        if result["state"] == "PASS":
            verify_published_sequence(self.plan, result, confirmed=self.confirmed_evidence)
        return result


def run_approved_managed_sequence(plan, approval):
    """Trusted caller after explicit authorization of this plan, date and output."""
    from .transport import trial_peer_factory

    with approved_managed_sequence(plan, approval) as session:
        return _run_gui(session, lambda spec: trial_peer_factory(session, spec),
                        lambda binding: _physical_player(session, binding), _qt_device_snapshot,
                        operator_type=_SequenceOperator)
