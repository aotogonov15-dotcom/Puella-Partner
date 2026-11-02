"""S3 non-secret request settings; apply only at a confirmed idle boundary."""
from dataclasses import replace

from PySide6.QtWidgets import (QComboBox, QDoubleSpinBox, QFormLayout, QGroupBox,
                               QLabel, QLineEdit, QPushButton, QSpinBox)

from app.s1.window import ConversationWindow


class HttpConversationWindow(ConversationWindow):
    def __init__(self, controller):
        super().__init__(controller)
        self.setWindowTitle("Puella Partner — S3 " + controller.provider_label)
        self.resize(840, 940)
        settings = controller.llm_settings
        self.settings_group = QGroupBox("LLM設定（次の要求へ適用・資格情報は扱いません）")
        form = QFormLayout(self.settings_group)
        self.model_edit = QLineEdit(settings.model or "offline-test-model")
        self.model_edit.setMaxLength(128)
        self.model_edit.setAccessibleName("モデル名")
        self.tokens_spin = QSpinBox()
        self.tokens_spin.setRange(1, 32768)
        self.tokens_spin.setValue(settings.max_output_tokens)
        self.tokens_spin.setAccessibleName("出力tokens上限")
        self.read_timeout_spin = QDoubleSpinBox()
        self.total_timeout_spin = QDoubleSpinBox()
        for field in (self.read_timeout_spin, self.total_timeout_spin):
            field.setDecimals(2)
            field.setRange(.01, 600)
            field.setSuffix(" 秒")
        self.read_timeout_spin.setValue(settings.read_timeout_seconds)
        self.total_timeout_spin.setValue(settings.total_timeout_seconds)
        self.reasoning_box = QComboBox()
        self.reasoning_box.addItem("指定なし", None)
        for effort in ("none", "minimal", "low", "medium", "high", "xhigh"):
            self.reasoning_box.addItem(effort, effort)
        self.reasoning_box.setCurrentIndex(self.reasoning_box.findData(settings.reasoning_effort))
        self.apply_settings_button = QPushButton("設定を次の要求へ適用")
        self.apply_settings_button.clicked.connect(self.apply_settings)
        self.settings_status = QLabel("モデルの提供・利用権限・費用はオフラインでは確認できません。")
        self.settings_status.setWordWrap(True)
        form.addRow("モデル名", self.model_edit)
        form.addRow("出力tokens上限", self.tokens_spin)
        form.addRow("read timeout", self.read_timeout_spin)
        form.addRow("総期限", self.total_timeout_spin)
        form.addRow("reasoning effort", self.reasoning_box)
        form.addRow(self.apply_settings_button)
        form.addRow(self.settings_status)
        self.centralWidget().layout().insertWidget(2, self.settings_group)
        self.settings_group.setVisible(controller.provider != "fake")
        self.render()

    def _settings_allowed(self):
        return (self.controller.can_send and self.controller.active is None
                and self.controller._pending is None and not self.controller.closing)

    def apply_settings(self):
        if not self._settings_allowed():
            return False
        try:
            updated = replace(self.controller.llm_settings, model=self.model_edit.text(),
                max_output_tokens=self.tokens_spin.value(),
                read_timeout_seconds=self.read_timeout_spin.value(),
                total_timeout_seconds=self.total_timeout_spin.value(),
                reasoning_effort=self.reasoning_box.currentData())
            updated.validate()
        except (TypeError, ValueError):
            self.settings_status.setText("設定を適用できません。モデル名・上限・期限の関係を確認してください。")
            return False
        self.controller.llm_settings = updated
        self.settings_status.setText("設定を適用しました。次の送信から使用します。")
        return True

    def render(self):
        super().render()
        if not hasattr(self, "settings_group"):
            return
        allowed = self._settings_allowed()
        for control in (self.model_edit, self.tokens_spin, self.read_timeout_spin,
                        self.total_timeout_spin, self.reasoning_box, self.apply_settings_button):
            control.setEnabled(allowed)
