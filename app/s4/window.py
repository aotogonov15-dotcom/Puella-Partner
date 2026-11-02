"""Read-only trial view plus the existing save/cleanup decision controls."""
from PySide6.QtWidgets import QLabel
from app.s1.window import ConversationWindow


class TrialWindow(ConversationWindow):
    def __init__(self, trial):
        self.trial = trial
        super().__init__(trial.controller)
        self.setWindowTitle("Puella Partner — S4 Offline限定試験 / 実通信CLOSED")
        self.trial_status = QLabel()
        self.trial_status.setWordWrap(True)
        self.centralWidget().layout().insertWidget(2, self.trial_status)
        self.editor.setPlainText("固定の合成入力（編集・追加送信不可）\n1: " + trial.plan.inputs[0] +
                                 "\n2: " + trial.plan.inputs[1])
        self.stop_button.clicked.disconnect()
        self.stop_button.clicked.connect(trial.stop)
        self.stop_button.setText("試験を中止")
        trial.changed.connect(self.render)
        self.render()

    def render(self):
        super().render()
        self.editor.setReadOnly(True)
        self.send_button.setEnabled(False)
        self.conversation_box.setEnabled(False)
        self.stop_button.setEnabled(self.controller.state != "closed")
        if hasattr(self, "trial_status"):
            status = self.trial.summary()
            phase = {"startup": "試験準備", "select_first": "1件目の会話確認",
                     "first_running": "1件目の接続確認", "select_second": "2件目の会話確認",
                     "second_running": "停止確認", "closing": "保存・終了の決着待ち",
                     "closed": "試験終了"}.get(status["phase"], "試験状態の確認待ち")
            waiting = {"awaiting_unsaved_decision": "未保存の完成返答の操作待ち",
                       "awaiting_persistence": "保存結果の照合待ち",
                       "awaiting_cleanup": "資源終了の確認待ち"}.get(status.get("wait_state"), "試験進行")
            self.trial_status.setText("実通信CLOSED / Offline • " + phase +
                " • HTTP試行 " + str(status["post_attempts"]) + "/2 • " +
                waiting +
                "\n未保存返答のコピー・再保存・破棄、資源終了の再試行は下の既存操作を使います。")

    def closeEvent(self, event):
        if self.controller.state == "closed":
            event.accept()
        else:
            event.ignore()
            self.trial.stop()
