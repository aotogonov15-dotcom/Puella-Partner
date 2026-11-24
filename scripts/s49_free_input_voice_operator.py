"""Owner-thread GUI for the separately approved S49 free-input pilot."""

from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QLabel, QPlainTextEdit, QVBoxLayout

from app.normal.controller import NormalController
from app.normal.session_runtime import SessionRuntime
from app.normal.window import NormalWindow
from app.s11.free_input_voice_gate import approved_free_input_voice
from app.s11.gui_operator import _physical_player
from scripts.s46_paid_voice_trial import (
    _PaidVoiceController, _PaidVoiceOperator, _PaidVoiceWindow, _run_session, s31,
)
from scripts.s49_free_input_voice_trial import FreeInputVoiceTrial, load_plan


class _FreeVoiceWindow(_PaidVoiceWindow):
    def render(self):
        NormalWindow.render(self)
        if self.operator is None:
            return
        self.setWindowTitle("Puella Partner — S49 自由入力・登録音声の限定試用")
        self._restrict_controls({self.audio_retry_button, self.retry_button})
        if not self.operator.can_enter():
            self._disable_paid_entry()

    def _refresh_send_availability(self):
        super()._refresh_send_availability()
        if self.operator is not None and not self.operator.can_enter():
            self.send_button.setEnabled(False)

    def _confirm_exit_drafts(self):
        return NormalWindow._confirm_exit_drafts(self)


class _FreeVoiceController(_PaidVoiceController):
    def enable_api(self):
        self._owner()
        return (self.operator is not None and self.operator.can_enter() and self.operator.binding.check()
                and NormalController.enable_api(self))

    def send(self, text):
        self._owner()
        if (self.operator is None or not self.operator.can_enter() or not self.api_enabled
                or not self.can_send or type(text) is not str or not text.strip()):
            return False

        def submit():
            s31.require(self.operator.binding.check(), "s49_output_changed")
            self.operator.trial.arm_input(text)
            s31.require(NormalController.send(self, text), "s49_send_unconfirmed")

        self.operator._check_action(submit)
        return not self.closing


class _FreeVoiceOperator(_PaidVoiceOperator):
    controller_type = _FreeVoiceController
    result_schema = "puella-s49-result-v2"
    stage_roles = ("MAIN",) * 3
    retain_draft = False
    recovery_text = ""

    def _seed(self, root):
        plan, digest = load_plan()
        return s31._seed_fixture(plan, digest, root, "chat")

    def can_enter(self):
        return (not self.session.failure and not self.controller.closing and self.trial.send_ready())

    def _bind(self, stack):
        c = self.controller
        self.window = _FreeVoiceWindow(c)
        self.trial = FreeInputVoiceTrial(self.window, self.fixture, session=self.session,
                                         player_factory=lambda **_: self.sink, player=self.sink)
        self.trial.instrument(stack)
        menu = self.window.menuBar().addMenu("S49 試用")
        self.accept = menu.addAction("内容を確認し、本人発話を再生", lambda: self._check_action(self._release))
        self.reject = menu.addAction("返信が不適合", lambda: self._check_action(lambda: self._reject(False)))
        self.unknown = menu.addAction("返信を判定できない", lambda: self._check_action(lambda: self._reject(None)))
        self.stop = menu.addAction("試用を終了", self.window.close)
        for action in (self.accept, self.reject, self.unknown):
            action.setEnabled(False)
        self.window.add_trial_controls((self.accept, self.reject, self.unknown, self.stop))
        self.window.operator = c.operator = self
        self.window.trial_notice.setText(
            "架空の話題で短いメッセージを入力してください。音声を有効にし、送信範囲・料金を確認してから接続します。")
        self.last_ready = None
        self.window.show()
        self.window.render()

    def _review_notice(self):
        return ("返答を確認してください。澪らしい自然な返答か、話題が続いているか、"
                "本人の発話・描写・他者の引用が正しく分かれているかを確認してから再生します。")

    def _release(self):
        s31.require(self.binding.check(), "s49_output_changed")
        super()._release()

    def _observe(self):
        trial, c = self.trial, self.controller
        if trial.armed is not None and trial.pending is None and c.idle_boundary() and not c._jobs:
            self._abort("s49_send_unconfirmed")
            return
        self._observe_reply()
        if trial.held is not None and not trial.held[1]:
            trial.review_failed = True
            self._abort("s49_missing_own_speech")
            return
        self._update_review_actions()
        ready = self.can_enter()
        if ready != self.last_ready:
            self.last_ready = ready
            if ready and trial.results:
                self.window.trial_notice.setText(
                    f"{len(trial.results)}件の保存と再生を確認しました。"
                    "続ける場合は同じ話題で入力し、送信範囲・料金を確認して接続し直してください。")
            self.window.render()

    def _abort(self, code):
        self.retain_draft = True
        super()._abort(code)

    def _final(self):
        if self.retain_draft and self.window is not None:
            self.recovery_text = self.window.editor.toPlainText()
        return super()._final()

    def _verify_final_audio_files(self):
        self.trial.verify_registered_source()
        super()._verify_final_audio_files()


def _show_recovered_draft(text):
    dialog = QDialog()
    dialog.setWindowTitle("S49 — 入力欄の退避")
    layout = QVBoxLayout(dialog)
    layout.addWidget(QLabel("試用は終了しました。入力欄に残っていた内容を必要に応じてコピーしてください。"))
    editor = QPlainTextEdit(text)
    editor.setReadOnly(True)
    layout.addWidget(editor)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    dialog.exec()


def _aw920h_snapshot():
    from PySide6.QtMultimedia import QMediaDevices

    labels = {"ヘッドホン (AW920H BT)", "Headphones (AW920H BT)"}
    current = QMediaDevices.defaultAudioOutput()
    available = QMediaDevices.audioOutputs()
    current_id = bytes(current.id()).hex() if current.description() in labels else None
    if len([device for device in available
            if bytes(device.id()).hex() == current_id and device.description() in labels]) != 1:
        current_id = None
    return current_id, [bytes(device.id()).hex() for device in available]


def run_approved_free_input_voice_trial(plan, approval):
    """Trusted caller only. A plan or command option cannot authorize live I/O."""
    with approved_free_input_voice(plan, approval) as session:
        app = QApplication.instance() or QApplication([])
        operator = _FreeVoiceOperator(session, SessionRuntime(),
                                      lambda binding: _physical_player(session, binding), _aw920h_snapshot)
        result = _run_session(operator, app)
    if operator.recovery_text:
        _show_recovered_draft(operator.recovery_text)
    return result
