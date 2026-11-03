"""Normal character conversation view over the S1 save/stop/close controls."""
from dataclasses import replace
from uuid import uuid4

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QFormLayout,
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QSpinBox, QTabWidget, QVBoxLayout, QWidget)

from app.models.character_profile import CharacterProfile
from app.s1.window import ConversationWindow


class NormalWindow(ConversationWindow):
    """Editing settings is allowed only between fully settled requests."""
    def __init__(self, controller):
        self._loaded_character_id = None
        self._editing_profile = None
        self._character_dirty = False
        self._new_character_draft = False
        self._filling_character = False
        self._character_original_texts = {}
        super().__init__(controller)
        available = self.screen().availableGeometry()
        self.resize(min(980, max(320, available.width()-40)),
                    min(1000, max(400, available.height()-60)))
        layout = self.centralWidget().layout()
        # A long path must remain exactly copyable without forcing the window wide.
        old_destination = layout.itemAt(1).widget()
        layout.removeWidget(old_destination)
        old_destination.hide()
        old_destination.deleteLater()
        destination = QWidget()
        destination_row = QHBoxLayout(destination)
        destination_row.setContentsMargins(0, 0, 0, 0)
        destination_row.addWidget(QLabel("保存場所："))
        self.destination_edit = QLineEdit(str(controller.storage.target.database))
        self.destination_edit.setReadOnly(True)
        self.destination_edit.setAccessibleName("会話の保存場所")
        self.destination_edit.setCursorPosition(0)
        destination_row.addWidget(self.destination_edit, 1)
        layout.insertWidget(1, destination)

        provider = QGroupBox("会話の接続先")
        row = QVBoxLayout(provider)
        controls = QHBoxLayout()
        self.provider_box = QComboBox()
        self.provider_box.addItem("Fake（通信・課金なし）", "fake")
        self.provider_box.addItem("HTTP模擬応答（通信・課金なし）", "http-offline")
        self.provider_box.addItem("OpenAI API", "openai")
        self.provider_box.setAccessibleName("会話の接続先")
        self.provider_box.currentIndexChanged.connect(self._change_mode)
        self.api_button = QPushButton("有料APIを有効化")
        self.api_button.clicked.connect(self._toggle_api)
        controls.addWidget(self.provider_box, 1)
        controls.addWidget(self.api_button)
        row.addLayout(controls)
        self.api_scope = QLabel("OpenAIへの送信内容：入力・キャラクター設定・送信対象の成功履歴。有料APIの料金が発生します。")
        self.api_scope.setWordWrap(True)
        row.addWidget(self.api_scope)
        self.api_consent = QCheckBox("外部送信とAPI料金を確認し、同意する")
        self.api_consent.setAccessibleName("外部送信とAPI料金への同意")
        self.api_consent.toggled.connect(self.render)
        row.addWidget(self.api_consent)
        self.connection_status = QLabel()
        self.connection_status.setWordWrap(True)
        self.connection_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row.addWidget(self.connection_status)
        self.safety_status = QLabel()
        self.safety_status.setWordWrap(True)
        row.addWidget(self.safety_status)
        layout.insertWidget(2, provider)

        self.tabs = QTabWidget()
        self.tabs.setMaximumHeight(370)
        self.tabs.setAccessibleName("会話設定と利用記録")
        self._build_settings_tab()
        self._build_character_tab()
        self._build_usage_tab()
        # Give the normal conversation the space; expand settings when needed.
        self.settings_toggle = QPushButton("設定・キャラクター・利用状況を開く")
        self.settings_toggle.setCheckable(True)
        self.settings_toggle.toggled.connect(self._toggle_settings)
        layout.insertWidget(4, self.settings_toggle)
        layout.insertWidget(5, self.tabs)
        self.tabs.setVisible(False)
        self._fill_preferences()
        self.render()

    def _toggle_settings(self, visible):
        self.tabs.setVisible(visible)
        self.settings_toggle.setText("設定を閉じる" if visible else "設定・キャラクター・利用状況を開く")

    def _scroll_tab(self, name, content):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(content)
        self.tabs.addTab(scroll, name)

    def _build_settings_tab(self):
        self.settings_group = QWidget()
        form = QFormLayout(self.settings_group)
        self.model_edit = QLineEdit()
        self.model_edit.setMaxLength(128)
        self.model_edit.setAccessibleName("モデル名")
        self.tokens_spin = QSpinBox()
        self.tokens_spin.setRange(1, 32768)
        self.tokens_spin.setAccessibleName("出力tokens上限")
        self.input_bytes_spin = QSpinBox()
        self.input_bytes_spin.setRange(1024, 1048576)
        self.input_bytes_spin.setSingleStep(1024)
        self.input_bytes_spin.setSuffix(" bytes")
        self.input_bytes_spin.setAccessibleName("入力と文脈のUTF-8 bytes上限")
        self.read_timeout_spin = QDoubleSpinBox()
        self.total_timeout_spin = QDoubleSpinBox()
        for field in (self.read_timeout_spin, self.total_timeout_spin):
            field.setRange(.01, 600)
            field.setDecimals(2)
            field.setSuffix(" 秒")
        self.reasoning_box = QComboBox()
        self.reasoning_box.addItem("指定なし", None)
        for effort in ("none", "minimal", "low", "medium", "high", "xhigh"):
            self.reasoning_box.addItem(effort, effort)
        self.session_limit_spin = QSpinBox()
        self.session_limit_spin.setRange(1, 10000)
        self.session_limit_spin.setAccessibleName("この起動中のLLM要求上限")
        self.apply_settings_button = QPushButton("設定を保存して次の要求へ適用")
        self.apply_settings_button.clicked.connect(self.apply_settings)
        self.repair_settings_button = QPushButton("不正な設定ファイルを保存し直す")
        self.repair_settings_button.clicked.connect(self._repair_settings)
        self.settings_status = QLabel()
        self.settings_status.setWordWrap(True)
        self.cost_status = QLabel()
        self.cost_status.setWordWrap(True)
        form.addRow("モデル名", self.model_edit)
        form.addRow("出力tokens上限", self.tokens_spin)
        form.addRow("入力＋文脈の上限", self.input_bytes_spin)
        form.addRow("read timeout", self.read_timeout_spin)
        form.addRow("総期限", self.total_timeout_spin)
        form.addRow("reasoning effort", self.reasoning_box)
        form.addRow("この起動中のLLM要求上限", self.session_limit_spin)
        form.addRow(self.apply_settings_button)
        form.addRow(self.repair_settings_button)
        form.addRow(self.settings_status)
        form.addRow(self.cost_status)
        self._scroll_tab("LLM設定", self.settings_group)

    def _build_character_tab(self):
        self.character_group = QWidget()
        form = QFormLayout(self.character_group)
        self.character_name = QLineEdit()
        self.character_name.setAccessibleName("キャラクター名")
        self.character_first_person = QLineEdit()
        self.character_first_person.setAccessibleName("一人称")
        self.character_relationship = QPlainTextEdit()
        self.character_personality = QPlainTextEdit()
        self.character_speaking_style = QPlainTextEdit()
        self.character_rules = QPlainTextEdit()
        self.character_prompt = QPlainTextEdit()
        self.character_prompt.setAccessibleName("追加キャラクター指示")
        for field in (self.character_relationship, self.character_personality,
                      self.character_speaking_style, self.character_rules):
            field.setMaximumHeight(62)
        self.character_prompt.setMinimumHeight(95)
        self.character_prompt.setMaximumHeight(180)
        for field in (self.character_name, self.character_first_person):
            field.textChanged.connect(self._mark_character_dirty)
        for field in (self.character_relationship, self.character_personality,
                      self.character_speaking_style, self.character_rules, self.character_prompt):
            field.textChanged.connect(self._mark_character_dirty)
        self.character_status = QLabel()
        self.character_status.setWordWrap(True)
        self.save_character_button = QPushButton("キャラクター設定を保存")
        self.save_character_button.clicked.connect(self.save_character)
        self.new_character_button = QPushButton("新しいキャラクターを作成")
        self.new_character_button.clicked.connect(self.new_character)
        form.addRow("名前", self.character_name)
        form.addRow("一人称", self.character_first_person)
        form.addRow("ユーザーとの関係", self.character_relationship)
        form.addRow("性格（1行1項目）", self.character_personality)
        form.addRow("話し方（1行1項目）", self.character_speaking_style)
        form.addRow("返答ルール（1行1項目）", self.character_rules)
        form.addRow("追加指示（長文・改行可）", self.character_prompt)
        form.addRow(self.save_character_button)
        form.addRow(self.new_character_button)
        form.addRow(self.character_status)
        self._scroll_tab("キャラクター設定", self.character_group)

    def _build_usage_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        self.usage_status = QLabel()
        self.usage_status.setWordWrap(True)
        self.usage_records = QPlainTextEdit()
        self.usage_records.setReadOnly(True)
        self.usage_records.setAccessibleName("API使用量と料金の推計記録")
        layout.addWidget(self.usage_status)
        layout.addWidget(QLabel("利用記録（最大10件表示。請求書・確定課金額ではありません）"))
        layout.addWidget(self.usage_records)
        self._scroll_tab("利用状況", tab)

    def _idle(self):
        c = self.controller
        return (c.state == "idle" and c.active is None and c._pending is None
                and not c.closing and not c.shutdown_unconfirmed)

    def _fill_preferences(self):
        preferences = self.controller.preferences
        settings = preferences.llm
        self.model_edit.setText(settings.model)
        self.tokens_spin.setValue(settings.max_output_tokens)
        self.input_bytes_spin.setValue(settings.max_input_bytes)
        self.read_timeout_spin.setValue(settings.read_timeout_seconds)
        self.total_timeout_spin.setValue(settings.total_timeout_seconds)
        self.reasoning_box.setCurrentIndex(self.reasoning_box.findData(settings.reasoning_effort))
        self.session_limit_spin.setValue(preferences.max_session_requests)

    def apply_settings(self, checked=False, *, replace_invalid=False):
        if not self._idle():
            return False
        try:
            llm = replace(self.controller.preferences.llm, model=self.model_edit.text(),
                max_output_tokens=self.tokens_spin.value(),
                max_input_bytes=self.input_bytes_spin.value(),
                read_timeout_seconds=self.read_timeout_spin.value(),
                total_timeout_seconds=self.total_timeout_spin.value(),
                reasoning_effort=self.reasoning_box.currentData())
            llm.validate()
            updated = replace(self.controller.preferences, llm=llm,
                              max_session_requests=self.session_limit_spin.value())
            ok = self.controller.apply_preferences(updated, replace_invalid=replace_invalid)
        except (TypeError, ValueError):
            ok = False
        self.settings_status.setText("設定を保存しました。次の要求から適用します。" if ok else
            "設定を保存できません。モデル名・上限・期限と設定ファイルの状態を確認してください。")
        self.render()
        return bool(ok)

    def _repair_settings(self):
        if not self._idle():
            return False
        answer = QMessageBox.question(self, "設定ファイルの置換",
            "現在の設定欄の内容で既存の不正設定ファイルを置き換えて保存します。続行しますか？")
        return self.apply_settings(replace_invalid=True) if answer == QMessageBox.Yes else False

    def _change_mode(self, index):
        if not hasattr(self, "settings_group"):
            return
        mode = self.provider_box.itemData(index)
        if mode is not None and mode != self.controller.mode:
            if self.controller.set_mode(mode):
                self.api_consent.setChecked(False)
        self.render()

    def _toggle_api(self):
        if self.controller.api_enabled:
            self.controller.disable_api()
            self.api_consent.setChecked(False)
            self.render()
            return True
        if not self._idle() or self.controller.mode != "openai" or not self.api_consent.isChecked():
            return False
        ok = self.controller.enable_api()
        self.render()
        return bool(ok)

    def _selected_character_id(self):
        snapshot = self.controller.snapshot
        if snapshot is None:
            return None
        return next((c.character_id for c in snapshot.conversations if c.id == snapshot.selected), None)

    def _character_values(self):
        return {"display_name": self.character_name.text(),
                "first_person": self.character_first_person.text(),
                "relationship": self.character_relationship.toPlainText(),
                "personality": self.character_personality.toPlainText(),
                "speaking_style": self.character_speaking_style.toPlainText(),
                "response_rules": self.character_rules.toPlainText(),
                "detailed_prompt": self.character_prompt.toPlainText()}

    def _mark_character_dirty(self):
        if not self._filling_character:
            self._character_dirty = (self._new_character_draft or
                self._character_values() != self._character_original_texts)
            if hasattr(self, "character_status") and self._character_dirty:
                self.character_status.setText("未保存の設定です。保存してから会話へ適用してください。")
            self.render()

    def _fill_character(self, profile):
        self._filling_character = True
        try:
            self.character_name.setText(profile.display_name)
            self.character_first_person.setText(profile.first_person)
            self.character_relationship.setPlainText(profile.relationship)
            self.character_personality.setPlainText("\n".join(profile.personality))
            self.character_speaking_style.setPlainText("\n".join(profile.speaking_style))
            self.character_rules.setPlainText("\n".join(profile.response_rules))
            self.character_prompt.setPlainText(profile.detailed_prompt)
            self._editing_profile = profile
            self._character_original_texts = self._character_values()
            self._character_dirty = False
        finally:
            self._filling_character = False

    def _discard_character_draft(self):
        if not self._character_dirty:
            return True
        return QMessageBox.question(self, "未保存のキャラクター設定",
            "未保存のキャラクター設定を破棄して続行しますか？") == QMessageBox.Yes

    def new_character(self):
        if not self._idle() or not self._discard_character_draft():
            return False
        profile = CharacterProfile("normal-" + uuid4().hex, "新しいキャラクター", "私",
                                   [], [], "", [])
        self._fill_character(profile)
        self._new_character_draft = True
        self._character_dirty = True
        self.character_status.setText("新しいキャラクターの設定を入力し、保存してください。")
        self.tabs.setCurrentIndex(1)
        self.settings_toggle.setChecked(True)
        self.render()
        return True

    def save_character(self):
        if not self._idle() or self._editing_profile is None:
            return False
        try:
            changes = {}
            for name, value in self._character_values().items():
                if value != self._character_original_texts.get(name):
                    changes[name] = value.splitlines() if name in (
                        "personality", "speaking_style", "response_rules") else value
            updated = replace(self._editing_profile, **changes)
            ok = self.controller.save_character(updated)
        except (TypeError, ValueError):
            ok = False
        if ok:
            self._editing_profile = updated
            self._new_character_draft = False
            self._character_dirty = False
            self._character_original_texts = self._character_values()
            self.character_status.setText("保存しました。次の要求からこの設定を使用します。")
        else:
            self.character_status.setText("保存できません。入力とキャラクター設定ファイルの状態を確認してください。")
        self.render()
        return bool(ok)

    def _select(self, index):
        selected = self.conversation_box.itemData(index)
        snapshot = self.controller.snapshot
        if (hasattr(self, "character_group") and snapshot is not None
                and selected is not None and selected != snapshot.selected
                and not self._discard_character_draft()):
            self.render()
            return
        super()._select(index)

    def _render_usage(self):
        ledger = self.controller.usage_ledger
        summary = ledger.summary()
        provider_amount = summary.get("provider_known_estimated_usd")
        synthetic_amount = summary.get("synthetic_known_estimated_usd")
        def amount_text(value):
            return "未確認" if value is None else "USD " + str(value)
        unknown = summary.get("unknown_cost_count")
        pending = summary.get("pending_count")
        self.usage_status.setText(
            "OpenAI報告usageの既知分小計：" + amount_text(provider_amount) +
            " ／ 模擬応答の既知分小計：" + amount_text(synthetic_amount) +
            "\n金額未確認：" + ("不明" if unknown is None else str(unknown)) +
            "件 ／ 応答待ち：" + ("不明" if pending is None else str(pending)) +
            "件。中断・失敗・usage未取得を無料とは扱いません。")
        unreadable = summary.get("unreadable_receipt_count")
        unavailable = bool(summary.get("ledger_unavailable"))
        unreadable_text = "件数不明" if unavailable or unreadable is None else str(unreadable)+"件"
        self.usage_status.setText(self.usage_status.text()+"\n読取・記録不明："+unreadable_text)
        records = []
        labels = {"SUCCEEDED": "成功", "FAILED": "失敗", "CANCELLED": "中断",
                  "INTERRUPTED": "前回中断", "PENDING": "処理中", "UNKNOWN": "不明",
                  "REJECTED": "未受付"}
        for record in tuple(ledger.records)[-10:]:
            usage = record.get("usage")
            source = "模擬応答" if record.get("source") == "synthetic" else "OpenAI"
            line = source + " / " + str(record.get("model", "モデル未確認")) + " / " + labels.get(record.get("outcome"), "不明")
            if usage is None:
                line += " / tokens 未取得"
            else:
                line += (" / 入力 " + str(usage.get("input_tokens", "未取得")) +
                         " / 出力 " + str(usage.get("output_tokens", "未取得")) +
                         " / 合計 " + str(usage.get("total_tokens", "未取得")) + " tokens")
            cost = record.get("estimated_usd")
            line += " / 料金 未確認" if cost is None else " / 推計 USD " + str(cost)
            records.append(line)
        if records:
            text = "\n".join(records)
        elif unavailable or unreadable or summary.get("persistence_warning") or tuple(getattr(ledger, "warnings", ())):
            text = "利用記録を読み取れないため、過去の利用がないとは確認できません。"
        else:
            text = "利用記録はまだありません。"
        if self.usage_records.toPlainText() != text:
            self.usage_records.setPlainText(text)
        warnings = tuple(getattr(ledger, "warnings", ()))
        if warnings:
            self.usage_status.setText(self.usage_status.text() +
                "\n利用記録の一部を保存・確認できません。表示には未確認分が含まれます。")

    def render(self):
        super().render()
        if not hasattr(self, "settings_group"):
            return
        c = self.controller
        allowed = self._idle()
        self.setWindowTitle("Puella Partner — キャラクター会話 / " + c.provider_label)
        header = self.centralWidget().layout().itemAt(0).widget()
        header.setText("キャラクター会話 • " + c.provider_label)
        self.provider_box.blockSignals(True)
        self.provider_box.setCurrentIndex(self.provider_box.findData(c.mode))
        self.provider_box.blockSignals(False)
        self.provider_box.setEnabled(allowed)
        self.api_scope.setVisible(c.mode == "openai")
        self.api_consent.setVisible(c.mode == "openai")
        self.api_button.setVisible(c.mode == "openai")
        self.api_consent.setEnabled(allowed and c.mode == "openai" and not c.api_enabled)
        self.api_button.setText("有料APIを無効化" if c.api_enabled else "有料APIを有効化")
        self.api_button.setEnabled(c.mode == "openai" and
            (c.api_enabled or (allowed and self.api_consent.isChecked())))
        if c.mode == "openai":
            self.connection_status.setText(
                "送信先：https://api.openai.com/v1/responses\n資格情報：Windows Userの既存キーをメモリ内で使用。"
                "状態：" + ("有効" if c.api_enabled else "未有効／実通信は承認された接続環境だけで利用できます。"))
        else:
            self.connection_status.setText(
                "通信・API課金なし。" + ("Fake応答を使用します。" if c.mode == "fake" else "HTTP形式の合成応答を使用します。"))
        self.status.setText(c.message + ("\n"+c.notice if c.notice and c.notice not in c.message else ""))
        self.safety_status.setText(str(c.settings_warning or ""))
        catalog_errors=tuple(getattr(c.catalog,"errors",()))
        if catalog_errors:
            self.safety_status.setText(self.safety_status.text()+
                "\n一部のキャラクター設定を確認できません。該当する設定は利用不可です（"+
                str(len(catalog_errors))+"件）。")
        for control in (self.model_edit, self.tokens_spin, self.input_bytes_spin,
                self.read_timeout_spin, self.total_timeout_spin, self.reasoning_box,
                self.session_limit_spin, self.apply_settings_button):
            control.setEnabled(allowed)
        self.repair_settings_button.setVisible(bool(c.settings_warning))
        self.repair_settings_button.setEnabled(allowed and bool(c.settings_warning))
        preview = c.cost_preview()
        amount = preview.get("estimated_request_usd")
        self.cost_status.setText(
            "現在の設定の参考見積：" + ("金額未確認" if amount is None else "USD " + str(amount)) +
            " ／ この起動中のLLM要求：" + str(c.session_requests_used) + "/" + str(c.preferences.max_session_requests) +
            "\n" + str(preview.get("warning") or "推計は確定請求額・請求上限を保証しません。"))
        character_id = self._selected_character_id()
        if character_id != self._loaded_character_id:
            self._loaded_character_id = character_id
            self._new_character_draft = False
            try:
                profile = c.catalog.get(character_id)
            except Exception:
                self._editing_profile = None
                self._character_dirty = False
                self.character_status.setText("このキャラクターの設定を確認できません。")
            else:
                self._fill_character(profile)
                self.character_status.setText("設定は次の要求を作成するときに固定されます。")
        editor_allowed = allowed and self._editing_profile is not None
        for field in (self.character_name, self.character_first_person, self.character_relationship,
                self.character_personality, self.character_speaking_style, self.character_rules, self.character_prompt):
            field.setEnabled(editor_allowed)
        self.save_character_button.setEnabled(editor_allowed)
        self.new_character_button.setEnabled(allowed)
        self.send_button.setEnabled(c.can_send and not self._new_character_draft
            and (c.mode != "openai" or c.api_enabled)
            and (c.mode == "fake" or c.session_requests_used < c.preferences.max_session_requests))
        self._render_usage()
        # Show product names and conversation titles; internal IDs remain hidden.
        if c.snapshot:
            conversations={item.id:item for item in c.snapshot.conversations}
            for index in range(self.conversation_box.count()):
                item=conversations.get(self.conversation_box.itemData(index))
                if item is not None:
                    try:
                        name=c.catalog.get(item.character_id).display_name
                    except Exception:
                        name="利用不可（設定確認不可）"
                    self.conversation_box.setItemText(index,name+" — "+item.title)
        if getattr(c, "native_construction_unconfirmed", False):
            self.safety_status.setText(self.safety_status.text()+
                "\n接続/TLS構築中の資源終了を確認できません。cleanup再試行では解消できません。"
                "保存を決着し、必要なら強制終了（異常終了）を選んでください。")
            active = c.active
            persistence_pending = (active is not None and active.result is not None
                and active.result.outcome in ("absent", "pending", "conflict"))
            if not persistence_pending:
                self.retry_button.setEnabled(False)

    def closeEvent(self, event):
        if (not self.controller.closing and self.controller.state != "closed"
                and hasattr(self, "character_group") and not self._discard_character_draft()):
            event.ignore()
            return
        super().closeEvent(event)


NormalConversationWindow = NormalWindow
