"""S46 trial. Only a trusted caller with the exact S46 approval can launch live I/O."""

from collections import deque
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path

from PySide6.QtCore import QEventLoop, Qt, QTimer
from PySide6.QtWidgets import QAbstractButton, QApplication, QComboBox, QHBoxLayout, QLabel, QToolButton

from app.normal.audio import AudioPipeline
from app.normal.controller import NormalController
from app.normal.irodori_launch import VoiceSnapshot, canonical
from app.normal.managed_voice import ManagedVoiceConnection
from app.normal.session_runtime import SessionRuntime
from app.normal.tts_worker import TtsWorkerError
from app.normal.window import NormalWindow
from app.s1.window import SleepFilter
from app.s11 import gate
from app.s11.evidence import prepared_record
from app.s11.gui_operator import _DeviceBinding, _physical_player, _qt_device_snapshot
from app.s11.managed_sequence_operator import _SequencePlayer
from app.s11.managed_sequence_verify import _check_generated_absent
from app.s11.operator import _OWNER_FAILURE_STATES
from app.s11.paid_voice_gate import (CLOSE_START_SECONDS, INVOCATION, MAX_CLIP_BYTES, MAX_CLIPS, MAX_CLIPS_PER_TURN,
                                   OVERALL_SECONDS, PAID_PLAN_SHA256, PaidVoiceSession, approved_paid_voice)
from app.s11.session_verify import _closed_record, _record
from app.s11.transport import modelled_peer_factory, trial_peer_factory
from app.s1.model import digest
from app.services.streaming_text_chunker import StreamingTextChunker
from scripts import s31_structured_sub_trial as s31


def _paid_speech_chunks(speech, *, clips_per_turn=MAX_CLIPS_PER_TURN):
    """Keep the normal clips when possible. Coalesce only inside a typed speech segment."""
    segments = []
    for text in speech:
        chunker = StreamingTextChunker(min_chars=1)
        segments.append([chunk for chunk in chunker.feed(text) + chunker.finish() if chunk.is_speakable])
    clips = [chunk.speech_text for segment in segments for chunk in segment]
    if len(clips) <= clips_per_turn:
        return clips

    combined = []
    for text, segment in zip(speech, segments, strict=True):
        if not segment:
            continue
        start, end = segment[0].start, segment[0].end
        for chunk in segment[1:]:
            joined = text[start:chunk.end].strip()
            if len(joined.encode("utf-8")) > MAX_CLIP_BYTES:
                combined.append(text[start:end].strip())
                start = chunk.start
            end = chunk.end
        combined.append(text[start:end].strip())
    return combined


class PaidVoiceTrial(s31.Trial):
    """Hold the final document until the same saved turn is reviewed on the GUI owner."""

    _session_type = PaidVoiceSession

    @property
    def _clips_per_turn(self):
        return MAX_CLIPS_PER_TURN if self.session is None else self.session.plan.clips_per_turn

    def _expected_speech_chunks(self, speech):
        return _paid_speech_chunks(speech, clips_per_turn=self._clips_per_turn)

    def _pinned_plan(self, session):
        pinned, _ = s31.load_plan(s31.PRODUCT_SEQUENCE_PLAN)
        return pinned if session is None else dict(pinned, output_root=f"outputs/{INVOCATION}")

    def __init__(self, window, fixture, *, player_factory, session=None, player=None):
        plan, *_ = fixture
        runtime = window.controller.runtime
        s31.require(session is None or type(session) is self._session_type, "s46_scope")
        live = session is not None and session.live
        if live:
            gate.require_live(session)
            s31.require(runtime._backend_factory is None and runtime._registry_factory is None,
                        "s46_live_runtime")
        else:
            s31.require(runtime._backend_factory is not None and runtime._registry_factory is not None,
                        "s46_mock_fixture")
        s31.require(plan == self._pinned_plan(session), "s46_paid_plan")
        self._required_service_tier = "default" if session is not None else None
        self._audio_report_prefix = "registered" if session is not None else "fake"
        self.session, self.player = session, player
        self.player_factory = player_factory
        self.held = None
        self.allowed = deque()
        self.released_turn = 0
        self.preview = None
        self.clip_requested_at = []
        self.review_confirmed_at = None
        self.paid_evidence = {}
        self.stage_timing = None
        self.review_failed = False
        super().__init__(window, fixture, rehearsal=not live)
        if session is not None:
            self.started = session.deadline - self.limits["session_seconds"]
            self.clock = session.clock

    def _day_current(self):
        return self.session is None or self.session.approval_current()

    def _send_window(self):
        return (super()._send_window() and self._day_current()
                and (self.session is None or (self.session.failure is None and not self.session.expired)))

    def _install_audio(self):
        c = self.controller
        s31.require(c.configure_audio_backend("managed-irodori"), "s46_registered_audio")
        self.voice_revision = c.audio.synthesizer_revision
        c.audio.player_factory = self.player_factory
        c.audio.complete_speech = self._hold_speech

    def _voice_bound(self):
        c = self.controller
        return c.audio_backend == "managed-irodori" and c.audio.synthesizer_revision == self.voice_revision

    def _hold_speech(self, generation, speech):
        c = self.controller
        operation = c.audio._operation(generation)
        active = c.active
        if (self.failed or self.held is not None or self.pending is None
                or active is None or active.request is not self.pending[0]
                or active.request.generation != generation or operation is None or operation.finished):
            self.failed = self.failed or "s46_stale_final"
            c.audio.cancel()
            return
        self.held = generation, speech, operation, active.initial.turn_id

    def meter_pending(self):
        """Preserve the current estimate even if review or playback later stops."""
        request, context_hash, *_ = self.pending
        n = self.attempted
        report = dict(step=n, role=self.steps[n - 1]["role"], format=self.document_format,
                      completed_model_matches=self.provider_model_matches,
                      completed_service_tier_matches=self.provider_tier_matches,
                      usage_state="UNKNOWN")
        try:
            rows = s31.db_rows(self.target)
            s31.require(len(rows) == n and rows[:-1] == self.rows
                        and (rows[-1][0], rows[-1][3], rows[-1][-1]) ==
                        (request.conversation_id, request.user, context_hash), "s46_save_unknown")
            self._usage(report, request, rows[-1][2], settle=False)
            report["usage_state"] = "RECONCILED"
        except s31.TrialError as error:
            report["meter_stop_code"] = str(error)
            raise
        finally:
            report["observed_at"] = self.clock()
            s31.publish(self.evidence / f"{n}-meter.json", report)
            self.preview = report

    def _verified_speech(self, semantic_ok):
        c = self.controller
        pending, held = self.pending, self.held
        n = self.attempted
        s31.require(not self.failed and pending is not None and held is not None
                    and self.released_turn == n - 1 and semantic_ok is True, "s46_review_required")
        request, context_hash, audio_offset, _ = pending
        generation, speech, operation, accepted_turn = held
        step = self.steps[n - 1]
        s31.require(c.api_access_state == "closed" and c.idle_boundary() and not c._jobs
                    and not c.audio_cleanup_unconfirmed and not c.closing and self._selection(step)
                    and c.audio_ready and self._voice_bound() and generation == request.generation
                    and c.audio._operation(generation) is operation and not operation.finished
                    and (self.session is None or self.session.failure is None)
                    and self._day_current()
                    and self.clock() < self.started + self.limits["close_start_seconds"], "s46_settlement")
        s31.require(self.key_reads == self.dispatch_count == n and self.dispatch is not None
                    and self.dispatch.closed and self.dispatch._requests == 1
                    and self.document_format == "PASS" and self.provider_model_matches is True
                    and (self.session is None or self.provider_tier_matches is True), "s46_provider")
        rows = s31.db_rows(self.target)
        s31.require(len(rows) == n and rows[:-1] == self.rows, "s46_db_scope")
        conv, turn, status, user, reply, persona_hash, persisted_hash = rows[-1]
        s31.require((conv, turn, status, user, persona_hash, persisted_hash)
                    == (request.conversation_id, accepted_turn, "SUCCEEDED", request.user,
                        digest(request.persona), context_hash)
                    and c.snapshot.turns and c.snapshot.turns[-1].id == accepted_turn
                    and type(reply) is str and digest(reply) == self.canonical_reply
                    and len(reply.encode("utf-8")) <= self.limits["completed_reply_bytes"], "s46_canonical_reply")
        history = "\n\n".join(f"あなた [保存済み]\n{row[3]}\n\nキャラクター\n{row[4]}"
                              for row in rows if row[0] == conv)
        s31.require(self.window.history.toPlainText() == history, "s46_gui_reply")
        self._usage({}, request, status, settle=False)
        roles = s31.rendered_roles(reply)
        dialogue = roles[0]
        s31.require(tuple(dialogue) == speech
                    and self.typed_speech == [digest(text) for text in speech], "s46_typed_speech")
        try:
            self._check_quality(reply, roles, step)
            if "choose" in step:
                s31.speech_choice(reply, dialogue, step["choose"])
            if step.get("recall_choice"):
                options = self.steps[0]["choose"]
                first = self.rows[0][4]
                expected = s31.speech_choice(first, s31.rendered_roles(first)[0], options)
                s31.require(s31.speech_choice(reply, dialogue, options) == expected, "main_choice_not_recalled")
        except s31.TrialError:
            self.review_failed = True
            raise
        chunks = tuple(self._expected_speech_chunks(speech))
        max_clips = MAX_CLIPS if self.session is None else self.session.plan.max_clips
        s31.require(0 < len(chunks) <= self._clips_per_turn and len(chunks) + audio_offset <= max_clips
                    and all(len(chunk.encode("utf-8")) <= MAX_CLIP_BYTES for chunk in chunks), "s46_speech_cap")
        s31.require(not self.allowed and len(self.generated) == len(self.released) == audio_offset, "s46_audio_return")
        return conv, turn, generation, chunks

    def release_after_review(self, *, semantic_ok):
        """Record the independently checked native grant before exposing the speech."""
        confirmed_at = self.clock()
        try:
            conv, turn, generation, chunks = self._verified_speech(semantic_ok)
            if self.session is None:
                s31.publish(self.evidence / f"{self.attempted}-speech-release.json", dict(
                    execution=self.execution, conversation_id=conv, turn_id=turn, generation=generation,
                    reply_sha256=self.canonical_reply, chunk_sha256=[digest(part) for part in chunks],
                    chunk_bytes=[len(part.encode("utf-8")) for part in chunks]))
            else:
                session = self.session
                gate.write_once(self.evidence / f"saved-{self.attempted}.json", dict(
                    plan=session.plan.fingerprint, nonce=session.nonce, index=self.attempted,
                    role=self.steps[self.attempted - 1]["role"], conversation_id=conv, turn_id=turn,
                    generation=generation, reply_sha256=self.canonical_reply, observed_at=self.clock()))
                session.grant_voice(self.attempted, conversation_id=conv, turn_id=turn, generation=generation,
                                    reply_sha256=self.canonical_reply, chunks=chunks)
            s31.require(not self.failed and self.controller.audio._operation(generation) is self.held[2]
                        and self._day_current()
                        and self.clock() < self.started + self.limits["close_start_seconds"],
                        "s46_release_boundary")
            with self.lock:
                self.allowed.extend(chunks)
            self.held = None
            self.released_turn = self.attempted
            self.review_confirmed_at = confirmed_at
            s31.require(self.controller.audio._complete_speech_chunks(generation, chunks), "s46_release_boundary")
        except Exception as error:
            self.failed = self.failed or (str(error) if type(error) is s31.TrialError else "s46_release_unknown")
            self.held = None
            with self.lock:
                self.allowed.clear()
            self.controller.audio.cancel()
            raise s31.TrialError(self.failed) from None

    def consume_clip(self, text):
        with self.lock:
            if (self.failed or not self.allowed or self.allowed[0] != text
                    or not self._day_current() or (self.session is not None and self.session.failure)
                    or self.clock() >= self.started + self.limits["close_start_seconds"]):
                self.failed = self.failed or "s46_clip_scope"
                self.allowed.clear()
                raise s31.TrialError(self.failed)
            self.allowed.popleft()
            self.generated.append(text)
            self.clip_requested_at.append(self.clock())

    def assess(self, *, semantic_ok):
        s31.require(self.attempted > 0 and self.released_turn == self.attempted and not self.allowed,
                    "s46_audio_pending")
        pending = self.pending
        if self.session is not None:
            count = self.session.verify_playback()
            events = self.player.events_seen
            self.played = [event["playback_id"] for event in events if event["kind"] == "started"]
            self.completed = [(event["playback_id"], event["outcome"]) for event in events
                              if event["kind"] == "terminal"]
            self.released = [event["playback_id"] for event in events if event["kind"] == "released"]
            offset = self.pending[2]
            waits = []
            for index in range(offset, count):
                requested = self.clip_requested_at[index]
                generated = _record(self.evidence / f"reference-generate-{index + 1}.json")["observed_at"]
                started = _record(self.evidence / f"playback-{index + 1}.json")["event_times"][1]
                s31.require(self.preview["observed_at"] <= self.review_confirmed_at <= requested
                            <= generated <= started, "s46_timing_unknown")
                waits.append(dict(generate_request_to_return_seconds=round(generated - requested, 3),
                                  returned_to_playback_seconds=round(started - generated, 3)))
            self.stage_timing = self._timing(waits)
            s31.publish(self.evidence / f"{self.attempted}-timing.json", self.stage_timing)
        result = super().assess(semantic_ok=semantic_ok)
        if self.session is not None and result["outcome"] == "PASS":
            self._bind_paid_evidence(pending, result)
        return result

    def _timing(self, clips):
        return dict(step=self.attempted, review_seconds=round(self.review_confirmed_at - self.preview["observed_at"], 3),
                    clips=clips)

    def _current_paid_receipts(self, pending):
        request, context_hash, *_ = pending
        n = self.attempted
        size, body_hash = self.body_binding
        paths = {
            self.evidence / f"{n}-attempt.json": dict(
                execution=self.execution, generation=request.generation, conversation_id=request.conversation_id,
                history_pairs=len(request.history), context_sha256=context_hash, persona_sha256=digest(request.persona),
                body_bytes=size, body_sha256=body_hash),
            self.evidence / f"{n}-key-read-attempt.json": dict(
                ordinal=n, execution=self.execution, source="HKCU Environment"),
            self.evidence / f"{n}-post-dispatch.json": dict(ordinal=n, body_bytes=size, body_sha256=body_hash),
            self.evidence / f"{n}-meter.json": self.preview,
        }
        records = self.controller.usage_ledger.records
        paths[self.controller.usage_ledger.directory / f"{request.generation}.json"] = next(
            row for row in records if row["generation"] == request.generation)
        return paths

    def _paid_receipt_hashes(self, paths):
        hashes = {}
        for path, expected in paths.items():
            raw = gate.read_bounded(path)
            s31.require(canonical(gate.decode(raw)) == canonical(expected), "s46_paid_receipt_unknown")
            hashes[path] = sha256(raw).hexdigest()
        return hashes

    def _bind_paid_evidence(self, pending, result):
        n = self.attempted
        paths = self._current_paid_receipts(pending)
        paths[self.evidence / f"{n}-timing.json"] = self.stage_timing
        paths[self.evidence / f"{n}-result.json"] = result
        self.paid_evidence.update(self._paid_receipt_hashes(paths))

    def verify_paid_evidence(self):
        s31.require(len(self.paid_evidence) == 7 * len(self.results), "s46_paid_receipts_unknown")
        for path, expected in self.paid_evidence.items():
            s31.require(sha256(gate.read_bounded(path)).hexdigest() == expected, "s46_paid_receipts_unknown")


class _PaidVoicePlayer(_SequencePlayer):
    def __init__(self, session, inner, binding):
        super().__init__(session, inner, binding)
        self.terminals = ("completed",) * session.plan.max_clips

    def _authorized(self, upstream):
        return (self._permitted() and super()._authorized(upstream) and self._permitted())

    def _permitted(self):
        return _before_closing(self.session) and self.session.approval_current()


def _before_closing(session):
    return session.clock() < session.deadline - (OVERALL_SECONDS - CLOSE_START_SECONDS)


class _PaidVoiceWindow(NormalWindow):
    operator = None

    def add_trial_controls(self, actions):
        layout = self.conversation_page.layout()
        editor_index = layout.indexOf(self.editor)
        s31.require(editor_index >= 0, "s46_controls_layout")
        self.trial_notice = QLabel()
        self.trial_notice.setTextFormat(Qt.TextFormat.PlainText)
        self.trial_notice.setWordWrap(True)
        self.trial_notice.setAccessibleName("試用の操作案内")
        layout.insertWidget(editor_index, self.trial_notice)
        row = QHBoxLayout()
        self.trial_buttons = {}
        for action in actions:
            button = QToolButton()
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
            button.setDefaultAction(action)
            row.addWidget(button)
            self.trial_buttons[action] = button
        row.addStretch()
        layout.insertLayout(editor_index + 1, row)

    def render(self):
        super().render()
        if self.operator is None:
            return
        self._restrict_controls({self.audio_retry_button, self.retry_button})
        trial = self.operator.trial
        if trial.armed is None or trial.failed or self.operator.session.failure:
            self._disable_paid_entry()
        self.editor.setReadOnly(True)
        self.audio_toggle_button.setEnabled(not trial.failed and not self.controller.closing
                                           and not self.controller.audio.enabled
                                           and self.audio_toggle_button.isEnabled())

    def _restrict_controls(self, extra_buttons):
        actions = {self.audio_toggle_button, self.api_button, self.api_consent, self.send_button, self.stop_button}
        actions.update(extra_buttons)
        actions.update(self.trial_buttons.values())
        if self.controller.closing:
            for action in self.trial_buttons:
                action.setEnabled(False)
        for widget in self.findChildren(QAbstractButton):
            if widget not in actions:
                widget.setEnabled(False)
        for widget in self.findChildren(QComboBox):
            widget.setEnabled(False)
    def _disable_paid_entry(self):
        self.api_consent.setEnabled(False)
        self.send_button.setEnabled(False)
        if not self.controller.api_enabled:
            self.api_button.setEnabled(False)

    def _confirm_exit_drafts(self):
        return True  # The only draft in this window is the fixed fixture.


class _PaidVoiceController(NormalController):
    owner_failure_observed = False
    operator = None
    _prepared_send_started = False

    def enable_api(self):
        self._owner()
        return self.operator is not None and self.operator._can_use_preparation() and super().enable_api()

    def send(self, text):
        self._owner()
        if self.operator is None or not self.operator._can_use_preparation() or not self.can_send:
            return False
        self._prepared_send_started = True
        return super().send(text)

    def _announce(self, state, message):
        self.owner_failure_observed |= state in _OWNER_FAILURE_STATES
        super()._announce(state, message)

    def _audio_call(self, method, *args):
        result = super()._audio_call(method, *args)
        self.owner_failure_observed |= bool(self._audio_fault)
        return result


class _PaidVoiceOperator:
    controller_type = _PaidVoiceController
    result_schema = "puella-s46-result-v1"
    stage_roles = ("MAIN", "SUB", "MAIN")
    all_stages_done = "3件の保存と再生を確認しました。「試用を終了」を押してください。"

    def __init__(self, session, runtime, player_factory, device_reader):
        self.session, self.plan = session, session.plan
        self.runtime = runtime
        self.player_factory, self.device_reader = player_factory, device_reader
        self.loop = QEventLoop()
        self.timer = QTimer()
        self.timer.timeout.connect(self.poll)
        self.registration_handles = ExitStack()
        self.registering = self.registered = self.cleanup_rechecked = False
        self.trial = self.window = self.sink = self.startup_deadline = None
        self.selecting = False
        self.preparation_expired = False

    def _peer(self, spec):
        self.session.check()
        s31.require(self.trial is not None and not self.trial.failed and self.registered
                    and self.trial._day_current(), "s46_peer_scope")
        factory = trial_peer_factory if self.session.live else modelled_peer_factory
        peer = factory(self.session, spec)
        request = peer.request

        def observed(frame, cancellation=None):
            if frame["type"] == "generate":
                self.trial.consume_clip(frame["text"])
            return request(frame, cancellation)

        peer.request = observed
        return peer

    def _check_action(self, action):
        try:
            self.session.check()
            s31.require(self.trial._day_current() and not self.controller.closing, "s46_session_stop")
            action()
        except Exception as error:
            self._abort(str(error) if type(error) is s31.TrialError else "s46_operator_check_unknown")

    def _abort(self, code):
        self.session.fail(code)
        if self.trial is not None:
            self.trial.failed = self.trial.failed or code
            self.trial.armed = None
        if not self.controller.closing:
            self.controller.begin_close()

    def _register(self):
        c = self.controller
        self.registering = True
        self.plan.verify_reference()
        self.plan.verify_rights()
        s31.require(c.selected_character_id == self.plan.character_id, "s46_registry_scope")
        if self.session.live:
            from app.services.emergency_files import WindowsPrivacy
            self.privacy = WindowsPrivacy(strict_release=True)
            self.registration_handles.enter_context(
                self.privacy.fresh_directory(Path(self.plan.registered_pin.path).parent))
        s31.require(c.register_reference_audio(self.plan.character_id, self.plan.reference_file.path, None),
                    "s46_registration_unknown")

    def _registration_done(self, result):
        try:
            with self.registration_handles:
                s31.require(not self.controller.closing and result.outcome == "complete", "s46_registration_unknown")
                self.plan.verify_registered()
                if self.session.live:
                    self.privacy.check(Path(self.plan.registered_pin.path).parent, directory=True)
                    self.privacy.check(self.plan.registered_pin.path, directory=False)
                gate.write_once(self.evidence / "registered-source.json", self.plan.registered_evidence())
            self.session.check()
            self.registered = True
        except Exception:
            self._abort("s46_registration_unknown")

    def _bind(self, stack):
        c = self.controller
        self.window = _PaidVoiceWindow(c)
        self.window.setWindowTitle("Puella Partner — S46 登録音声の限定試用")
        self.trial = PaidVoiceTrial(self.window, self.fixture, session=self.session,
                                    player_factory=lambda **_: self.sink, player=self.sink)
        self.trial.instrument(stack)
        menu = self.window.menuBar().addMenu("S46 試用")
        self.advance = menu.addAction("次の固定入力を準備", lambda: self._check_action(self._select_step))
        self.accept = menu.addAction("内容を確認したので本人発話を再生", lambda: self._check_action(self._release))
        self.reject = menu.addAction("返信が不適合", lambda: self._check_action(lambda: self._reject(False)))
        self.unknown = menu.addAction("返信を判定できない", lambda: self._check_action(lambda: self._reject(None)))
        for action in (self.advance, self.accept, self.reject, self.unknown):
            action.setEnabled(False)
        self.stop = menu.addAction("試用を終了", self.window.close)
        self.window.add_trial_controls((self.advance, self.accept, self.reject, self.unknown, self.stop))
        self.window.operator = self
        c.operator = self
        self.window.trial_notice.setText("キャラクター音声を有効にすると、最初の入力を準備できます。")
        self.window.show()
        self.window.render()

    def _select_step(self):
        trial, c = self.trial, self.controller
        s31.require(c.api_access_state == "closed" and c.audio_ready and trial.armed is None
                    and c.idle_boundary() and not c.audio.busy and not self.selecting
                    and trial.pending is None and len(trial.results) < len(trial.steps), "s46_step_scope")
        trial.verify_paid_evidence()
        if not trial._can_arm_at(trial.clock()):
            self._update_prepare_action()
            return
        selected = trial.plan["conversations"][trial.step["role"]]["id"]
        if c.selected_conversation.id != selected:
            s31.require(c.switch(selected), "s46_selection_unknown")
        self.advance.setEnabled(False)
        self.selecting = True

    def _can_use_preparation(self):
        trial = self.trial
        # A click can arrive after the cutoff and before the next timer poll.
        return (trial.armed is not None and not trial.failed and not self.session.failure
                and not self.controller.closing and self.session.approval_current() and _before_closing(self.session)
                and not self._expire_preparation() and not self.controller._prepared_send_started)

    def _expire_preparation(self):
        trial, c = self.trial, self.controller
        if trial.armed is None or trial.clock() < trial.armed[0] + trial.limits["arm_to_send_seconds"]:
            return False
        # A failed memory lookup can already be back at idle after a send click.
        if (c._prepared_send_started or not c._memory_database_available or not c.idle_boundary()
                or c._jobs or trial.pending is not None
                or not (trial.attempted == len(trial.results) == trial.key_reads
                        == trial.dispatch_count == c.session_requests_used)):
            self._abort("s46_arm_expired")
            return True
        trial.armed = None
        c.disable_api()
        if c.api_access_state != "closed" or c.runtime.enabled:
            self._abort("s46_access_return_unknown")
            return True
        self.advance.setText("同じ固定入力を準備し直す")
        self.preparation_expired = True
        self._update_prepare_action()
        return True

    def _release(self):
        s31.require(self._review_ready(), "s46_review_unknown")
        self.accept.setEnabled(False)
        self.reject.setEnabled(False)
        self.unknown.setEnabled(False)
        self.trial.release_after_review(semantic_ok=True)
        self.window.trial_notice.setText("確認済みの本人発話を再生しています。")

    def _reject(self, decision):
        s31.require(self._review_ready(), "s46_review_unknown")
        self._abort("s46_human_review_unknown" if decision is None else "s46_human_review_fail")

    def _review_ready(self):
        c, trial = self.controller, self.trial
        return (trial.pending is not None and trial.held is not None
                and trial.preview is not None and trial.preview["step"] == trial.attempted
                and trial.released_turn < trial.attempted and c.api_access_state == "closed"
                and c.idle_boundary() and not c._jobs)

    def _update_prepare_action(self):
        trial, c = self.trial, self.controller
        between_steps = (not self.selecting and trial.armed is None and trial.pending is None
                         and len(trial.results) < len(trial.steps))
        ready = (between_steps and c.api_access_state == "closed"
                 and c.audio_ready and c.idle_boundary() and not c.audio.busy)
        have_time = trial._can_arm_at(trial.clock())
        self.advance.setEnabled(ready and have_time)
        if ready or (between_steps and not have_time):
            prefix = ""
            if self.preparation_expired:
                seconds = trial.limits["arm_to_send_seconds"]
                prefix = f"送信準備の{seconds}秒が過ぎました。この入力は未送信です。"
            if not have_time:
                message = "次の送信に必要な残り時間が足りません。「試用を終了」を押してください。"
            elif self.preparation_expired:
                message = "同じ入力を準備し直してください。"
            else:
                message = f"次は{trial.step['role']}です。固定入力を準備してください。"
            self.window.trial_notice.setText(prefix + message)

    def _observe(self):
        trial, c = self.trial, self.controller
        if self._expire_preparation() and c.closing:
            return
        if self.selecting and c.idle_boundary():
            self.selecting = False
            self.window.editor.setPlainText(trial.step["input"])
            try:
                trial.arm()
            except s31.TrialError as error:
                if str(error) != "session_deadline":
                    raise
                self.window.trial_notice.setText("次の送信に必要な残り時間が足りません。「試用を終了」を押してください。")
            else:
                c._prepared_send_started = False
                self.preparation_expired = False
                self.advance.setText("次の固定入力を準備")
                seconds = trial.limits["arm_to_send_seconds"]
                self.window.trial_notice.setText(
                    f"入力準備から{seconds}秒以内に、送信範囲と費用を確認して同意し、接続を有効にした後で送信してください。")
            self.window.render()
        self._observe_reply()
        self._update_prepare_action()
        self._update_review_actions()

    def _observe_reply(self):
        trial, c = self.trial, self.controller
        if trial.pending is not None and c.idle_boundary() and not c._jobs:
            if c.api_enabled:
                c.disable_api()
                s31.require(c.api_access_state == "closed", "s46_access_return_unknown")
            if trial.preview is None or trial.preview["step"] != trial.attempted:
                trial.meter_pending()
                s31.require(trial.provider_model_matches is True and trial.provider_tier_matches is True,
                            "s46_provider_mismatch")
                self.window.trial_notice.setText(self._review_notice())
            if trial.held is None and trial.released_turn < trial.attempted:
                self._abort("s46_document_rejected")
                return
            if trial.released_turn == trial.attempted and not c.audio.busy:
                result = trial.assess(semantic_ok=True)
                s31.require(result["outcome"] == "PASS", "s46_stage_failed")
                if trial.attempted == len(trial.steps):
                    self.window.trial_notice.setText(self.all_stages_done)

    def _review_notice(self):
        return self.trial.steps[self.trial.attempted - 1]["semantic_review"]

    def _update_review_actions(self):
        self.accept.setEnabled(self._review_ready())
        self.reject.setEnabled(self.accept.isEnabled())
        self.unknown.setEnabled(self.accept.isEnabled())

    def poll(self):
        c = self.controller
        if c.state == "closed":
            return
        try:
            failure = self.session.failure or (self.trial.failed if self.trial is not None else None)
            if not c.closing and (failure or c.owner_failure_observed or c.state in _OWNER_FAILURE_STATES
                                 or c.audio_cleanup_faulted or not self.session.approval_current()
                                 or not _before_closing(self.session)):
                self._abort(failure or "s46_owner_or_deadline_unknown")
            if c.closing:
                if c.owner_failure_observed or c.audio_cleanup_faulted:
                    self.session.fail("s46_owner_return_unknown")
                if c.audio.last_close_failure is not None:
                    self.session.fail("s46_audio_return_unknown")
                    if not self.cleanup_rechecked and c.can_retry_audio_cleanup:
                        self.cleanup_rechecked = True
                        c.retry_audio_cleanup()
                if self.session.expired and not (self.evidence / "return-wait.json").exists():
                    gate.write_once(self.evidence / "return-wait.json", dict(
                        plan=self.plan.fingerprint, owner_retained=True, observed_at=self.session.clock()))
                return
            s31.require(self.binding.check(), "s46_output_changed")
            if self.trial is not None:
                self._observe()
            elif self.registered and c.idle_boundary():
                self._bind(self.instrumentation)
            elif c.can_protect_data and not self.registering:
                self._register()
            elif self.session.clock() >= self.startup_deadline:
                self._abort("s46_startup_unknown")
        except Exception as error:
            code = error.code if type(error) is TtsWorkerError else (
                str(error) if type(error) is s31.TrialError else "s46_operator_unknown")
            self._abort(code)

    def _final(self):
        trial = self.trial
        verdict, verified_clips, closure_verified = "UNKNOWN", None, False
        if (trial is not None and trial.pending is not None
                and (trial.preview is None or trial.preview["step"] != trial.attempted)):
            try:
                trial.meter_pending()
            except Exception:
                self.session.fail("s46_final_meter_unknown")
        try:
            s31.require(trial is not None and self.sink.physically_closed, "s46_owner_return_unknown")
            trial_verdict = trial.finish()
            closure_verified = gate.decode(gate.read_bounded(self.evidence / "closure.json"))["within_deadline"] is True
            if trial_verdict == "PASS":
                trial.verify_paid_evidence()
                verified_clips = self.session.verify_playback()
                s31.require(len(self.plan.turn_roles) <= verified_clips <= self.plan.max_clips
                            and self.session.counts == dict(start=1, worker=1, preload=1, claim_character=1,
                                    prepare_voice=1, generate=verified_clips, playback=verified_clips, shutdown=1)
                            and self.sink.physically_closed and not self.sink.evidence_failed
                            and trial.attempted == trial.key_reads == trial.dispatch_count == 3
                            and not any(self.evidence.glob("*.pending")),
                            "s46_final_counts_unknown")
                _closed_record(lambda name: _record(self.evidence / (name + ".json")),
                               self.plan, self.session.live, self.session.deadline)
                self._verify_final_audio_files()
            verdict = trial_verdict
        except Exception:
            self.session.fail("s46_final_evidence_unknown")
        stage_reports = [] if trial is None else list(trial.results)
        attempts = 0 if trial is None else trial.attempted
        estimate = "0" if not attempts else None
        if attempts and trial.preview is not None and trial.preview["step"] == attempts:
            estimate = trial.preview.get("cumulative_estimated_usd_uncached")
        if len(stage_reports) < attempts:
            rejected = trial.review_failed or self.session.failure == "s46_human_review_fail"
            bad_format = trial.document_format == "FAIL"
            stopped = dict(step=attempts, role=trial.steps[attempts - 1]["role"], format=trial.document_format,
                           technical="UNKNOWN", conversation_quality="FAIL" if rejected else (
                               "NOT_EVALUATED" if bad_format else "UNKNOWN"),
                           outcome="FAIL" if rejected or bad_format else "UNKNOWN")
            stage_reports.append(stopped)
            if closure_verified and stopped["outcome"] == "FAIL":
                verdict = "FAIL"
        stage_reports.extend(dict(step=index, role=trial.steps[index - 1]["role"] if trial else role,
                                  technical="NOT_RUN", conversation_quality="NOT_RUN", format="NOT_RUN",
                                  outcome="NOT_RUN")
                             for index, role in enumerate(self.stage_roles, 1) if index > attempts)
        stages = [report["outcome"] for report in stage_reports]
        record = dict(schema=self.result_schema, plan=self.plan.fingerprint, live=self.session.live,
                      stages=stages, stage_reports=stage_reports,
                      counts=dict(self.session.counts), verified_clips=verified_clips,
                      attempt_count=attempts, credential_read_count=0 if trial is None else trial.key_reads,
                      dispatch_count=0 if trial is None else trial.dispatch_count,
                      owner_return=True, cost_usd=estimate, subjective_hearing="UNCONFIRMED")
        path = self.evidence / "result.json"
        if not self.session.failure and verdict == "PASS":
            closure_sha = sha256(gate.read_bounded(self.evidence / "closure.json")).hexdigest()
            digests = {file.relative_to(self.plan.root).as_posix(): digest for file, digest in trial.paid_evidence.items()}
            candidate = dict(record, outcome="PASS", closure_sha256=closure_sha, paid_receipt_sha256=digests)
            try:
                with prepared_record(path, candidate) as publish:
                    if not self.session.expired and self.session.approval_current():
                        publish()
                        return candidate
            except OSError:
                self.session.fail("s46_result_publish_unknown")
        if verdict == "PASS":
            verdict = "UNKNOWN"
        record.update(outcome=verdict, stop_code=self.session.failure)
        gate.write_once(path, record)
        return record

    def _verify_final_audio_files(self):
        _check_generated_absent(Path(self.plan.root), Path(self.plan.registered_pin.path))

    def _seed(self, root):
        plan, plan_hash = s31.load_plan(s31.PRODUCT_SEQUENCE_PLAN)
        s31.require(plan_hash == PAID_PLAN_SHA256, "s46_paid_plan")
        return s31._seed_fixture(dict(plan, output_root=f"outputs/{INVOCATION}"), plan_hash, root, "chat")

    def run(self, app):
        if self.session.live:
            gate.require_live(self.session)
        else:
            self.session.check()
        root = Path(self.plan.root)
        self.evidence = root / "evidence"
        self.fixture = self._seed(root)
        self.session.create_layout()
        self.binding = _DeviceBinding(self.session, self.device_reader)
        self.sink = _PaidVoicePlayer(self.session, self.player_factory(self.binding), self.binding)
        connection = ManagedVoiceConnection(self.plan.launch, self._peer, VoiceSnapshot(self.plan.settings))

        def audio_factory(root, **options):
            return AudioPipeline(root, player_factory=lambda **_: self.sink, max_clips=1, **options)

        self.controller = self.controller_type(self.fixture[1], mode="openai", runtime=self.runtime,
                                               managed_voice=connection, audio_factory=audio_factory, parent=app)
        c = self.controller
        c.closed.connect(self.loop.quit)
        c.reference_completed.connect(self._registration_done)
        sleep_filter = SleepFilter(c)
        app.installNativeEventFilter(sleep_filter)
        self.startup_deadline = self.session.clock() + 15
        try:
            with ExitStack() as self.instrumentation:
                self.timer.start(20)
                while c.state != "closed":
                    try:
                        self.loop.exec()
                    except BaseException:
                        pass
                    if c.state != "closed":
                        self._abort("s46_event_loop_interrupted")
        finally:
            self.timer.stop()
            self.registration_handles.close()
            app.removeNativeEventFilter(sleep_filter)
            self.binding.close()
            if self.window is not None:
                self.window.close()
                self.window.deleteLater()
        return self._final()


def _run_session(operator, app=None):
    app = app or QApplication.instance() or QApplication([])
    previous = app.quitOnLastWindowClosed()
    app.setQuitOnLastWindowClosed(False)
    try:
        return operator.run(app)
    finally:
        app.setQuitOnLastWindowClosed(previous)


def run_approved_paid_voice_trial(plan, approval):
    """Trusted operator entry. No plan file, command option or setting grants live access."""
    with approved_paid_voice(plan, approval) as session:
        return _run_session(_PaidVoiceOperator(session, SessionRuntime(),
                            lambda binding: _physical_player(session, binding), _qt_device_snapshot))
