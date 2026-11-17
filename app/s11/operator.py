"""S11専用の一文operator。実入口の呼出しは別途本人承認後だけ。

このmoduleのimport、CLI、環境変数、JSON読取では承認を発行しない。
準備・テストは _run と非live session／模擬Nativeだけを使用する。
"""
from collections import deque
from copy import deepcopy
from pathlib import Path
from queue import Queue

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from app.models.character_profile import CharacterProfile
from app.normal.audio import AudioPipeline, _inspect
from app.normal.controller import NormalController
from app.normal.irodori_launch import VoiceSnapshot
from app.normal.storage import NormalTarget
from app.s1.fake import GenerationEvent
from app.services.trial_wav import inspect_wave

from .gate import safe_path, write_once


_OWNER_FAILURE_STATES = frozenset(("failed", "pending", "conversation_pending", "unsaved",
    "cleanup_unconfirmed", "closing_unconfirmed", "conversation_closing_unconfirmed"))


class SyntheticCatalog:
    """実Characterファイルや既定catalogを読まない固定の合成profile。"""
    def __init__(self, plan):
        self.profile = CharacterProfile(plan.character_id, "あかり", "私",
            ["音声の動作確認用の合成キャラクター"], ["自然な日本語で話す"],
            "合成の対話相手", ["固定の確認文だけを返す"])

    @property
    def characters(self):
        p = self.profile
        return ((p.character_id, p.display_name, p.build_instructions()),)

    def get(self, character_id):
        if character_id != self.profile.character_id:
            raise ValueError("s11_character_refused")
        return deepcopy(self.profile)


class _ImmediateGeneration:
    """thread、LLM client、credentialを持たない固定producer。"""
    def __init__(self, request, text):
        self.events = Queue()
        for kind in ("delta", "final", "finished"):
            self.events.put(GenerationEvent(request.generation, kind,
                text if kind in ("delta", "final") else ""))

    def stop(self):
        pass

    @property
    def physically_finished(self):
        return True


class SyntheticController(NormalController):
    def __init__(self, target, plan, **kwargs):
        self.plan = plan
        self.generation_count = 0
        self.send_count = 0
        self.audio_observer_failed = False
        self.owner_failure_observed = False
        super().__init__(target, mode="fake", catalog=SyntheticCatalog(plan), **kwargs)

    def _announce(self, state, message):
        self.owner_failure_observed |= state in _OWNER_FAILURE_STATES
        super()._announce(state, message)

    def _audio_call(self, method, *args):
        result = super()._audio_call(method, *args)
        # The normal GUI may resolve its current fault at physical close in
        # this same call stack. A trial must retain that observed failure.
        self.audio_observer_failed |= bool(self._audio_fault)
        return result

    @property
    def audio_cleanup_faulted(self):
        return self.audio_observer_failed or super().audio_cleanup_faulted

    def send(self, text):
        if text != self.plan.user or self.send_count:
            return False
        accepted = super().send(text)
        if accepted:
            self.send_count += 1
        return accepted

    def _generation(self, request):
        if (self.generation_count or request.character_id != self.plan.character_id
                or request.user != self.plan.user or request.history):
            raise ValueError("s11_generation_refused")
        self.generation_count += 1
        return _ImmediateGeneration(request, self.plan.assistant)


class SafeSink:
    """WAV構造とfingerprintだけを記録し、音声deviceへ一切接続しない。"""
    def __init__(self, output_root, *, parent=None):
        self.output_root = Path(output_root)
        self.receipts = []
        self.events = deque()
        self._shutdown = False

    def play(self, path, *, playback_id, start_authorized):
        path = Path(path)
        if self._shutdown or self.receipts or not start_authorized():
            return False
        if not safe_path(path).is_relative_to(self.output_root):
            raise ValueError("s11_sink_path_refused")
        fingerprint = _inspect(path)
        with path.open("rb") as source:
            def read_at(offset, size):
                source.seek(offset)
                value = source.read(size)
                if len(value) != size:
                    raise ValueError("s11_sink_short")
                return value
            metadata = inspect_wave(read_at, fingerprint[0][2])
        if _inspect(path) != fingerprint:
            raise ValueError("s11_sink_changed")
        if not start_authorized():
            return False
        self.receipts.append(dict(metadata, sha256=fingerprint[1]))
        self.events.extend((("started", playback_id, ""),
            ("terminal", playback_id, "completed"), ("released", playback_id, "")))
        return True

    def poll(self):
        events = tuple(self.events)
        self.events.clear()
        return events

    def stop(self):
        pass

    def is_quiescent(self):
        return True

    def shutdown(self):
        self._shutdown = True

    def retry_cleanup(self):
        pass

    @property
    def cleanup_unconfirmed(self):
        return False

    @property
    def can_retry_cleanup(self):
        return False

    @property
    def physically_closed(self):
        return self._shutdown


class _Operator:
    result_schema = "puella-s11-result-v1"
    closure_schema = "puella-s11-closure-v1"
    def __init__(self, session, peer_factory):
        self.session, self.plan = session, session.plan
        self.peer_factory = peer_factory
        self.loop = QEventLoop()
        self.controller = None
        self.sink = SafeSink(self.plan.launch.output_root)
        self.phase = "startup"
        self.record = None
        self.closure = None
        self.evidence_failed = False
        self.close_failure_recorded = self.close_recheck_used = False
        self.close_wait_observed = self.saved_before_close = False
        self.timer = QTimer()
        self.timer.setInterval(10)
        self.timer.timeout.connect(self.poll)

    def result(self, state):
        c = self.controller
        return dict(schema=self.result_schema, plan=self.plan.fingerprint,
            live=self.session.live, state=state, failure=self.session.failure,
            deadline_exceeded=self.session.expired,
            counts=dict(self.session.counts), synthetic_generation_count=c.generation_count,
            accepted_turns=c.send_count, sink_receipts=len(self.sink.receipts),
            wav_metadata=list(self.sink.receipts), real_playback=0,
            close_wait_observed=self.close_wait_observed,
            normal_exit=state == "PASS", owner_retained=c.state != "closed")

    def write_result(self):
        try:
            self.session.write_result(self.record)
        except Exception:
            # Evidence I/O cannot release or abandon a live owner.
            self.evidence_failed = True
            self.session.fail("s11_evidence_failed")
            self.record.update(state="UNKNOWN", normal_exit=False,
                               failure=self.session.failure)

    def fail(self, code):
        self.session.fail(code)
        if self.record is None:
            # UNKNOWN is durable before waiting. Its observation is never
            # replaced by a later successful physical-close witness.
            self.record = self.result("UNKNOWN")
            self.write_result()
        if not self.controller.closing:
            self.controller.begin_close()

    def saved(self):
        c = self.controller
        return (c.idle_boundary() and c.snapshot is not None
            and len(c.snapshot.turns) == 1
            and c.snapshot.turns[0].status == "SUCCEEDED"
            and c.snapshot.turns[0].user == self.plan.user
            and c.snapshot.turns[0].assistant == self.plan.assistant)

    def finished(self):
        c = self.controller
        self.timer.stop()
        if getattr(self.session, "close_evidence_failed", False):
            self.evidence_failed = True
            self.session.fail("s11_evidence_failed")
        if self.session.expired:
            self.session.fail("s11_deadline")
        complete = self.complete()
        if not complete and self.session.failure is None:
            self.session.fail("s11_result_unconfirmed")
        if self.record is None:
            self.record = self.result("PASS" if complete and not self.session.failure else "UNKNOWN")
            self.write_result()
        self.closure = dict(schema=self.closure_schema, plan=self.plan.fingerprint,
            controller_closed=True, storage_closed=c.storage.physically_closed,
            audio_closed=c.audio.physically_closed, counts=dict(self.session.counts),
            state=self.record["state"], failure=self.session.failure,
            close_wait_observed=self.close_wait_observed,
            evidence_failed=self.evidence_failed, deadline_exceeded=self.session.expired,
            **self.closure_details())
        try:
            write_once(Path(self.plan.root) / "evidence" / "closure.json", self.closure)
        except Exception:
            self.evidence_failed = True
            self.session.fail("s11_evidence_failed")
            self.record.update(state="UNKNOWN", normal_exit=False,
                               failure=self.session.failure)
            self.closure.update(state="UNKNOWN", failure=self.session.failure)
        self.closure["evidence_failed"] = self.evidence_failed
        self.loop.quit()

    def complete(self):
        c = self.controller
        return (self.saved_before_close and len(self.sink.receipts) == 1
            and c.generation_count == c.send_count == 1
            and self.session.counts == dict(start=1, worker=1, preload=1,
                claim_character=1, generate=1, shutdown=1)
            and c.storage.physically_closed and c.audio.physically_closed)

    def closure_details(self):
        return {}

    def recheck_audio_close(self):
        c = self.controller
        failure = c.audio.last_close_failure
        if failure is None:
            return  # A live Native wait is never given a second close command.
        if not self.close_failure_recorded:
            self.close_failure_recorded = True
            self.write_close_observation("audio-close-failed", failure)
        if not self.close_recheck_used and c.can_retry_audio_cleanup:
            # Spend before evidence I/O/queueing. The same worker is rechecked
            # once; neither preparation nor generation is admitted again.
            self.close_recheck_used = True
            self.write_close_observation("audio-close-recheck", failure)
            c.retry_audio_cleanup()

    def write_close_observation(self, phase, failure):
        c = self.controller
        try:
            record = dict(schema="puella-s11-audio-close-v1", plan=self.plan.fingerprint,
                    phase=phase, failure=failure, controller_state=c.state,
                    storage_closed=c.storage.physically_closed,
                    audio_closed=c.audio.physically_closed,
                    cleanup_recheck_used=self.close_recheck_used)
            if phase == "close-wait":
                record.update(schema="puella-s11-close-wait-v1", observation="WAITING", final_verdict=False,
                    shutdown_unconfirmed=c.shutdown_unconfirmed,
                    audio_cleanup_unconfirmed=c.audio_cleanup_unconfirmed)
            write_once(Path(self.plan.root) / "evidence" / (phase + ".json"), record)
        except BaseException:
            # A diagnostic interruption must not consume the sole recheck
            # without queueing cleanup on the existing audio owner.
            self.evidence_failed = True
            self.session.fail("s11_evidence_failed")

    def poll(self):
        c = self.controller
        if c is None:
            return
        try:
            if getattr(self.session, "close_evidence_failed", False):
                self.evidence_failed = True
                self.session.fail("s11_evidence_failed")
            if self.session.expired:
                self.fail("s11_deadline")
            elif self.session.failure:
                self.fail(self.session.failure)
            elif (c.owner_failure_observed or c.state in _OWNER_FAILURE_STATES
                    or c.audio_cleanup_faulted or c.audio.last_close_failure is not None):
                self.fail("s11_owner_unconfirmed")
            if c.state == "closed":
                self.finished()
                return
            if c.shutdown_unconfirmed or c.audio_cleanup_unconfirmed:
                if (self.phase == "closing" and self.saved_before_close and c.closing
                        and c.state in ("audio_closing", "closing") and self.session.failure is None):
                    # The normal two-second UI notification is not a Native
                    # deadline or a final verdict. Keep the same owners waiting.
                    if not self.close_wait_observed:
                        self.close_wait_observed = True
                        self.write_close_observation("close-wait", None)
                else:
                    self.fail("s11_owner_unconfirmed")
            if c.closing:
                self.recheck_audio_close()
                return
            if self.phase == "startup" and c.idle_boundary():
                # Current normal stores require an explicit MAIN. Use the GUI's
                # same asynchronous DB-owner operation, once, before TTS starts.
                self.phase = "main"
                if not c.create_main():
                    self.fail("s11_main_creation_failed")
            elif self.phase == "main" and c.idle_boundary():
                conversation = c.selected_conversation
                if (conversation is None or conversation.role != "MAIN"
                        or conversation.character_id != self.plan.character_id or not c.can_send):
                    self.fail("s11_main_creation_failed")
                    return
                voice = VoiceSnapshot(self.plan.settings, reference=None,
                                      revision=self.plan.fingerprint)
                if not c.configure_irodori(self.plan.launch,
                        {self.plan.character_id: voice}, peer_factory=self.peer_factory):
                    self.fail("s11_configuration_failed")
                    return
                if not c.enable_audio():
                    self.fail("s11_prepare_failed")
                    return
                self.phase = "ready"
            elif self.phase == "ready":
                if c.audio_ready:
                    self.phase = "turn"
                    if not c.send(self.plan.user):
                        self.fail("s11_send_failed")
                elif not c.audio.busy:
                    self.fail("s11_prepare_failed")
            elif self.phase == "turn":
                if self.saved() and len(self.sink.receipts) == 1:
                    self.saved_before_close = True
                    self.phase = "closing"
                    c.begin_close()
                elif c.idle_boundary() and not c.audio.busy and not self.sink.receipts:
                    self.fail("s11_audio_result_unconfirmed")
        except Exception:
            # No exception body, conversation or private path enters evidence.
            self.fail("s11_operator_failed")

    def run(self):
        self.session.check()
        # approved_run has already created root and spent the start record.
        # NormalTarget must create chat before create_layout creates chat/audio.
        target = NormalTarget.prepare(Path(self.plan.root) / "chat", create=True)
        self.session.create_layout()
        self.saved_before_close = False
        def audio_factory(root, **kwargs):
            return AudioPipeline(root, player_factory=lambda **_: self.sink,
                                 max_clips=1, **kwargs)
        self.controller = SyntheticController(target, self.plan, audio_factory=audio_factory)
        self.timer.start()
        self.poll()
        while self.controller.state != "closed":
            try:
                self.loop.exec()
            except BaseException:
                self.fail("s11_event_loop_interrupted")
            if self.controller.state != "closed":
                self.fail("s11_event_loop_interrupted")
        # An interrupted event loop never bypasses the same owner's close barrier.
        self.timer.stop()
        return dict(self.record, closure=self.closure)


def _run(session, peer_factory):
    """非live session + injected modelled peerによる同じcompositionのテストseam。"""
    if not callable(peer_factory):
        raise TypeError("s11_peer_factory_required")
    application = QApplication.instance() or QApplication([])
    quit_on_close = application.quitOnLastWindowClosed()
    application.setQuitOnLastWindowClosed(False)
    try:
        operator = _Operator(session, peer_factory)
        return operator.run()
    finally:
        application.setQuitOnLastWindowClosed(quit_on_close)


def run_approved_trial(plan, approval):
    """本人がfinal SHA/planを明示承認した後だけ、trusted operatorが一度呼ぶ。

    準備Task・CLI・環境変数・JSON loader・テストからは呼び出さない。
    """
    from .gate import approved_run
    from .transport import trial_peer_factory
    with approved_run(plan, approval) as session:
        return _run(session, lambda spec: trial_peer_factory(session, spec))
