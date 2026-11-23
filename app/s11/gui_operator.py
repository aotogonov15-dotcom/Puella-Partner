"""固定MAIN/一文だけのS27 NormalWindow composition。通常入口はCLOSED。

`python -m app.s11.gui_operator --fake --root <unused-absolute-root>` は無音。
実model/deviceを選べるCLI・JSON・環境設定はなく、実行関数は別の当日承認後だけ。
"""
from collections import deque
from dataclasses import replace
from pathlib import Path

from PySide6.QtWidgets import QApplication, QAbstractButton, QComboBox

from app.normal.audio import AudioPipeline, _QtPlayer, _inspect
from app.normal.irodori_launch import VoiceSnapshot, synthetic_launch_spec
from app.normal.storage import NormalTarget
from app.normal.window import NormalWindow
from .evidence import PLAYBACK_COMPLETION
from .gate import TrialPlan, TrialSession, require_live, refused, write_once
from .gui_gate import GuiPlaybackPlan
from .operator import SyntheticController, _Operator, _OWNER_FAILURE_STATES


class RecordingPlayer:
    """無音Fake専用。Qt multimediaも出力deviceも構築しない。"""
    def __init__(self):
        self.events = deque()
        self.closed = False

    def play(self, path, *, playback_id, start_authorized):
        if self.closed or not start_authorized():
            return False
        self.events.extend((("started", playback_id, ""),
            ("terminal", playback_id, "completed"), ("released", playback_id, "")))
        return True

    def poll(self):
        value = tuple(self.events)
        self.events.clear()
        return value

    def stop(self):
        pass

    def is_quiescent(self):
        return True

    def shutdown(self):
        self.closed = True

    def retry_cleanup(self):
        pass

    cleanup_unconfirmed = can_retry_cleanup = False

    @property
    def physically_closed(self):
        return self.closed


class _DeviceBinding:
    def __init__(self, session, reader):
        self.session, self.reader = session, reader
        self.outputs = {}
        self.monitor = None
        self.invalidated = False
        self.on_change = lambda: None
        if session.live:
            require_live(session)
            from PySide6.QtMultimedia import QMediaDevices
            self.monitor = QMediaDevices()
            self.monitor.audioOutputsChanged.connect(self.invalidate)

    def invalidate(self, *args):
        # Even a change followed by restoration between polls remains terminal.
        self.invalidated = True
        self.session.fail("s27_output_device_changed")
        self.on_change()

    def register_output(self, output):
        key = id(output)
        self.outputs[key] = output
        output.deviceChanged.connect(self.invalidate)
        output.destroyed.connect(lambda *_: self.outputs.pop(key, None))
        # Failure closes admission, but still return this QObject to _QtPlayer
        # so its existing parent/destruction barrier can own cleanup.
        self.check()

    def retire_outputs(self):
        for output in tuple(self.outputs.values()):
            output.deleteLater()

    def close(self):
        if self.monitor is not None:
            self.monitor.audioOutputsChanged.disconnect(self.invalidate)
            self.monitor.deleteLater()
            self.monitor = None

    def check(self):
        try:
            current, available = self.reader()
            wanted = self.session.plan.device_id_hex
            valid = (not self.invalidated and current == wanted and available.count(wanted) == 1
                     and all(bytes(output.device().id()).hex() == wanted
                             for output in self.outputs.values()))
        except Exception:
            valid = False
        if not valid:
            self.session.fail("s27_output_device_changed")
        return valid


def _qt_device_snapshot():
    from PySide6.QtMultimedia import QMediaDevices
    return (bytes(QMediaDevices.defaultAudioOutput().id()).hex(),
            [bytes(device.id()).hex() for device in QMediaDevices.audioOutputs()])


def _physical_player(session, binding, *, parent=None):
    # Construction of QAudioOutput remains lazy until the exact approved clip.
    def output():
        require_live(session)
        if not binding.check():
            refused("s27_output_device_changed")
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtMultimedia import QAudioOutput, QMediaDevices
        devices = [device for device in QMediaDevices.audioOutputs()
                   if bytes(device.id()).hex() == session.plan.device_id_hex]
        if len(devices) != 1 or not binding.check():
            refused("s27_output_device_changed")
        # Until _QtPlayer reparents to AudioPlayer, retain construction failures
        # under the GUI application and wait for destroyed before DB closure.
        output = QAudioOutput(devices[0], QCoreApplication.instance())
        binding.register_output(output)
        return output
    return _QtPlayer(parent=parent, output_factory=output)


class _BoundPlayer:
    """同じ下位playerのsource/QObject所有を保持する単回境界と証拠観測。"""
    def __init__(self, session, inner, binding):
        self.session, self.inner, self.binding = session, inner, binding
        self.events_seen = []
        self.receipts = []
        self.playback_id = None
        self.metadata = None
        self.sequence = []
        self.shutdown_requested = False
        self.evidence_failed = False
        self.binding.on_change = self.stop

    def _write(self, kind, playback_id="", outcome=""):
        record = dict(kind=kind, playback_id=playback_id, outcome=outcome)
        self.events_seen.append(record)
        try:
            write_once(Path(self.session.plan.root) / "evidence" /
                ("player-%03d.json" % len(self.events_seen)),
                dict(schema="puella-s27-player-v1", plan=self.session.plan.fingerprint, **record))
        except BaseException:
            self.evidence_failed = True
            self.session.fail("s11_evidence_failed")

    def _authorized(self, upstream):
        # All callbacks can reenter Stop/close. Check the upstream identity again
        # after device/session checks, immediately before AudioPlayer starts.
        if not upstream() or not self.binding.check():
            return False
        if self.session.live:
            try:
                require_live(self.session)
            except Exception:
                return False
        return (not self.shutdown_requested and not self.session.failure
                and not self.session.expired and upstream())

    def play(self, path, *, playback_id, start_authorized):
        if self.session.counts.get("playback", 0) or not self._authorized(start_authorized):
            return False
        self.session.counts["playback"] = 1  # nonrefundable before backend/I/O
        self.playback_id = playback_id
        try:
            identity, digest = _inspect(path)
            self.metadata = dict(file_bytes=identity[2], sha256=digest)
            self._write("admitted", playback_id)
            if not self._authorized(start_authorized):
                return False
            accepted = self.inner.play(path, playback_id=playback_id,
                start_authorized=lambda: self._authorized(start_authorized))
            if accepted is False:
                self.session.fail("s27_playback_start_failed")
            return accepted
        except BaseException:
            self.session.fail("s27_playback_start_failed")
            raise

    def poll(self):
        # An output/default change closes this run even if no clip has started.
        if not self.shutdown_requested and not self.binding.check():
            self.inner.stop()
        events = self.inner.poll()
        if self.shutdown_requested and self.inner.physically_closed:
            self.binding.retire_outputs()
        expected = list(PLAYBACK_COMPLETION)
        for kind, playback_id, outcome in events:
            if playback_id != self.playback_id:
                continue  # old/foreign callbacks never establish this receipt
            self._write(kind, playback_id, outcome)
            self.sequence.append((kind, outcome))
            if self.sequence != expected[:len(self.sequence)]:
                self.session.fail("s27_playback_unconfirmed")
            if self.sequence == expected and not self.receipts:
                self.receipts.append(self.metadata)
        return events

    def stop(self):
        self.inner.stop()

    def is_quiescent(self):
        return self.inner.is_quiescent()

    def shutdown(self):
        self.shutdown_requested = True
        self.inner.shutdown()

    def retry_cleanup(self):
        self.inner.retry_cleanup()

    @property
    def cleanup_unconfirmed(self):
        return self.inner.cleanup_unconfirmed

    @property
    def can_retry_cleanup(self):
        return self.inner.can_retry_cleanup

    @property
    def physically_closed(self):
        return self.inner.physically_closed and not self.binding.outputs


class _GuiController(SyntheticController):
    def __init__(self, target, session, peer_factory, **kwargs):
        self.session, self.peer_factory = session, peer_factory
        self.main_count = self.prepare_count = 0
        self._binding_irodori = False
        self.completed_before_close = False
        self.audio_recheck_count = 0
        super().__init__(target, session.plan, **kwargs)

    def _admitted(self):
        return not self.session.failure and not self.session.expired and not self.closing

    def create_main(self):
        if not self._admitted() or self.main_count:
            return False
        accepted = super().create_main()
        if accepted:
            self.main_count += 1
        return accepted

    @property
    def can_send(self):
        return (self._admitted() and self.prepare_count == 1 and self.audio_ready
                and super().can_send)

    def configure_irodori(self, spec, voices=None, *, peer_factory=None):
        if not self._binding_irodori:
            return False
        return super().configure_irodori(spec, voices, peer_factory=peer_factory)

    def enable_audio(self):
        if (not self._admitted() or self.prepare_count or self.main_count != 1
                or not self.idle_boundary() or self.selected_conversation is None
                or self.selected_conversation.role != "MAIN"):
            return False
        self.prepare_count = 1
        if not self._bind_trial_voice():
            self.session.fail("s11_configuration_failed")
            return False
        self.irodori_status = ("S27当日承認済み・この試験の固定1件のみ。" if self.session.live
                              else "無音Fake・模擬Nativeのみ。実TTS/実再生は未承認。")
        accepted = super().enable_audio()
        if not accepted:
            self.session.fail("s11_prepare_failed")
        return accepted

    def _bind_trial_voice(self):
        self._binding_irodori = True
        try:
            voice = VoiceSnapshot(self.plan.settings, reference=getattr(self.plan, "reference", None),
                                  revision=self.plan.fingerprint)
            return self.configure_irodori(self.plan.launch, {self.plan.character_id: voice},
                                          peer_factory=self.peer_factory)
        finally:
            self._binding_irodori = False

    @property
    def audio_message(self):
        message = super().audio_message
        if self.session.live and message == "Fake確認音：READY（実TTSではありません）。":
            return "S27限定音声：READY。"
        label = "S27限定音声" if self.session.live else "無音Fake"
        return message.replace("Fake確認音", label).replace("Fake音声", label)

    def stop(self, reason="user_cancelled"):
        if not self.closing:
            self.session.fail("s27_operator_stopped")
        super().stop(reason)

    def disable_audio(self):
        if not self.completed_before_close:
            self.session.fail("s27_audio_disabled_early")
        super().disable_audio()

    def begin_close(self):
        if not self.completed_before_close:
            self.session.fail("s27_operator_closed_early")
        super().begin_close()

    def retry_audio_cleanup(self):
        if self.audio_recheck_count or not super().can_retry_audio_cleanup:
            return False
        self.audio_recheck_count = 1
        return super().retry_audio_cleanup()

    @property
    def can_retry_audio_cleanup(self):
        return not self.audio_recheck_count and super().can_retry_audio_cleanup

    # NormalWindow is reused, but provider, configuration, character and extra
    # conversation operations cannot escape this fixed local composition.
    def set_mode(self, *args): return False
    def enable_api(self): return False
    def apply_preferences(self, *args, **kwargs): return False
    def save_character(self, *args): return False
    def configure_audio_backend(self, *args, **kwargs): return False
    def create_sub(self, *args): return False
    def adopt_main(self): return False
    def select_character(self, *args): return False
    def switch(self, *args): return False


class _GuiWindow(NormalWindow):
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
        if self.editor.toPlainText() != c.plan.user:
            self.editor.setPlainText(c.plan.user)
        self.main_button.setEnabled(c._admitted() and c.main_count == 0 and c.can_manage_conversations)
        self.send_button.setEnabled(c.can_send and c.send_count == 0)
        managed = c.managed_voice_available
        series = ("S44 登録音源" if managed else "S38 参照音源" if getattr(c.plan, "reference", None) is not None else "S27")
        self.audio_toggle_button.setEnabled(not c.closing and (c.audio.enabled or
            (c._admitted() and not c.prepare_count and c.main_count == 1 and c.idle_boundary())))
        self.audio_toggle_button.setText("音声を無効化" if c.audio.enabled else "限定音声を準備（1回）")
        self.audio_toggle_button.setAccessibleName(series + "限定音声の準備・無効化")
        self.audio_toggle_button.setToolTip("固定短文1件のみ。Fake限定起動は無音で、実TTSは別の明示承認が必要です。")
        source = "managed-irodori" if managed else "irodori"
        self.audio_source_box.setItemText(self.audio_source_box.findData(source), series + "限定接続（この試験のみ）")
        self.audio_source_box.setAccessibleName(series + "限定音声の接続方式（固定）")
        self.audio_status.setText(self.audio_status.text().replace("キャラクター音声" if managed else "Fake音声（確認音）",
            series + "限定音声" if c.session.live else "無音Fake").replace(
                "。有効化すると確認音が鳴ります。", "。準備中の確認音はありません。"))
        mode = "当日承認済み限定実再生" if c.session.live else "無音Fake / 実TTS・実再生は未承認"
        self.setWindowTitle("Puella Partner — " + series + " " + mode)
        self._conversation_header.setText("固定合成キャラクター・MAIN1・送信1 • " + mode)
        self.connection_status.setText("ローカル固定応答のみ。外部APIはCLOSED。" + mode)
        self.connection_status.setText(self.connection_status.text() +
            ("\n固定出力ID：" + c.plan.device_id_hex[:16] + "… ／ アプリ音量0.05"
             if c.session.live else "\n出力deviceへの接続なし。再生通知と解放を模擬します。"))
        if c.session.failure:
            self.status.setText(c.message + "\n試験 UNKNOWN / " + c.session.failure)
        elif c.completed_before_close:
            self.status.setText("固定本文の保存と再生完了・source解放を確認。音声を無効化して終了してください。")

    def _accepted(self, text):
        super()._accepted(text)
        # The sole input remains visible, read-only, throughout the trial.
        self.editor.setPlainText(self.controller.plan.user)

    def _confirm_exit_drafts(self):
        return True  # fixed synthetic input is not an unsent user draft


class _GuiOperator(_Operator):
    result_schema = "puella-s27-gui-result-v1"
    closure_schema = "puella-s27-gui-closure-v1"
    player_type = None
    window_type = None

    def __init__(self, session, peer_factory, player_factory, device_reader):
        super().__init__(session, peer_factory)
        self.expected_counts = dict(start=1, worker=1, preload=1, claim_character=1, generate=1,
                                    playback=1, shutdown=1)
        if getattr(self.plan, "reference", None) is not None:
            prefix = self._reference_result_prefix()
            self.result_schema = prefix + "-result-v1"
            self.closure_schema = prefix + "-closure-v1"
            self.expected_counts["prepare_voice"] = 1
        self.binding = _DeviceBinding(session, device_reader)
        self.sink = (self.player_type or _BoundPlayer)(session, player_factory(self.binding), self.binding)
        self.window = None

    def _reference_result_prefix(self):
        return "puella-s38-reference-gui"

    def result(self, state, *, deadline_exceeded, closure_details=None):
        result = super().result(state, deadline_exceeded=deadline_exceeded)
        details = self.closure_details() if closure_details is None else closure_details
        result.update(**details, playback_observation="first_verdict_snapshot",
            device_id_hex=self.plan.device_id_hex, gain=self.plan.gain,
            main_count=self.controller.main_count, subjective_hearing="UNCONFIRMED")
        return result

    def closure_details(self):
        started = any(kind == "started" for kind, _ in self.sink.sequence)
        return dict(real_playback=int(self.session.live and started),
            simulated_playback_started=int(not self.session.live and started),
            playback_events=list(self.sink.events_seen), sink_receipts=len(self.sink.receipts))

    def finished(self):
        self.evidence_failed |= self.sink.evidence_failed
        super().finished()
        self.binding.close()

    def complete(self):
        c = self.controller
        return (self.saved_before_close and len(self.sink.receipts) == 1
            and c.generation_count == c.send_count == c.main_count == c.prepare_count == 1
            and self.session.counts == self.expected_counts
            and c.storage.physically_closed and c.audio.physically_closed
            and self.sink.physically_closed)

    def poll(self):
        c = self.controller
        if c is None:
            return
        try:
            self.evidence_failed |= self.sink.evidence_failed
            self.binding.check()
            if (self.session.expired or self.session.failure or c.owner_failure_observed
                    or c.state in _OWNER_FAILURE_STATES or c.audio_cleanup_faulted
                    or c.audio.last_close_failure is not None or c.closing):
                # Retain ec67399's failure latches, nonfinal close WAITING,
                # one cleanup recheck and same-owner physical-close barrier.
                if c.closing and not self.saved_before_close and self.saved() and self.sink.receipts:
                    self.saved_before_close = True
                self.phase = "closing" if c.closing else self.phase
                super().poll()
                return
            if self.saved() and self.sink.receipts:
                self.saved_before_close = c.completed_before_close = True
            elif c.send_count and c.idle_boundary() and not c.audio.busy:
                self.fail("s11_audio_result_unconfirmed")
            elif c.prepare_count and not c.audio_ready and not c.audio.busy:
                self.fail("s11_prepare_failed")
            self.window.render()
        except Exception:
            self.fail("s27_gui_operator_failed")

    def run(self):
        self.session.check()
        target = NormalTarget.prepare(Path(self.plan.root) / "chat", create=True)
        self.session.create_layout()
        def audio_factory(root, **kwargs):
            return AudioPipeline(root, player_factory=lambda **_: self.sink, max_clips=1, **kwargs)
        self.controller = self._controller(target, audio_factory)
        try:
            self.window = (self.window_type or _GuiWindow)(self.controller)
            self.window.editor.setPlainText(self.plan.user)
            self.window.show()
        except BaseException:
            self.fail("s27_gui_presentation_failed")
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

    def _controller(self, target, audio_factory):
        return _GuiController(target, self.session, self.peer_factory, audio_factory=audio_factory)


def _run_gui(session, peer_factory, player_factory, device_reader, *, operator_type=_GuiOperator):
    application = QApplication.instance() or QApplication([])
    previous = application.quitOnLastWindowClosed()
    application.setQuitOnLastWindowClosed(False)
    try:
        return operator_type(session, peer_factory, player_factory, device_reader).run()
    finally:
        application.setQuitOnLastWindowClosed(previous)


def run_fake_gui(root):
    """未使用rootだけの、模擬Native＋無音player固定の操作可能なGUI。"""
    from .transport import modelled_peer_factory
    root = Path(root)
    launch = replace(synthetic_launch_spec(output_root=root / "chat/audio"),
                     work_root=str(root / "runtime"))
    plan = GuiPlaybackPlan(TrialPlan(launch, str(root), (),
        dict(name="synthetic GPU", uuid="synthetic-uuid", pci_bus_id="synthetic-pci")), "01")
    session = TrialSession(plan)
    session.initialize()
    return _run_gui(session, lambda spec: modelled_peer_factory(session, spec),
                    lambda _: RecordingPlayer(), lambda: ("01", ["01"]))


def run_approved_gui_trial(plan, approval):
    """最終SHA/plan/device/権利/実生成・実再生の新しい承認後だけ呼ぶ。"""
    from .gui_gate import approved_gui_run
    from .transport import trial_peer_factory
    with approved_gui_run(plan, approval) as session:
        return _run_gui(session, lambda spec: trial_peer_factory(session, spec),
            lambda binding: _physical_player(session, binding), _qt_device_snapshot)


def run_approved_reference_gui_trial(plan, approval):
    """Named operator entry only, after separate approval of the exact reference and trial."""
    from .reference_gate import approved_reference_run
    from .transport import trial_peer_factory
    with approved_reference_run(plan, approval) as session:
        return _run_gui(session, lambda spec: trial_peer_factory(session, spec),
            lambda binding: _physical_player(session, binding), _qt_device_snapshot)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="S27無音Fake限定GUI。実TTS/実出力のCLIはありません。")
    parser.add_argument("--fake", required=True, action="store_true")
    parser.add_argument("--root", required=True)
    args = parser.parse_args(argv)
    return 0 if run_fake_gui(args.root)["state"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
