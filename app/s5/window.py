"""The same fixed-input trial view, with an accurate S5 connection label."""
from app.s4.window import TrialWindow as S4Window

class TrialWindow(S4Window):
    def render(self):
        super().render()
        if hasattr(self, "trial_status"):
            mode = "S5限定実通信" if self.trial.summary()["mode"] == "s5-live" else "実通信CLOSED / S5 Offline"
            self.setWindowTitle("Puella Partner — " + mode)
            self.trial_status.setText(self.trial_status.text().replace("実通信CLOSED / Offline", mode))

            if self.trial.summary().get("native_construction_unconfirmed"):
                self.trial_status.setText(self.trial_status.text()+
                    "\n接続/TLS構築中の資源終了を確認できません。cleanup再試行では解消できません。"
                    "追加送信は停止済みです。保存を決着し、必要なら強制終了（異常終了）を選んでください。")
                active=self.controller.active
                persistence_pending = (active is not None and active.result is not None
                    and active.result.outcome in ("absent", "pending", "conflict"))
                if not persistence_pending:
                    self.retry_button.setEnabled(False)
