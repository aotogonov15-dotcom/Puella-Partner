"""Normal character conversation view over the S1 save/stop/close controls."""
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QSpinBox, QTabWidget, QVBoxLayout, QWidget)

from app.models.character_profile import CharacterProfile
from app.s1.window import ConversationWindow
from .conversation_window import ConversationNavigation
from .navigation import WindowNavigation
from .reference_audio import reference_audio


class NormalWindow(WindowNavigation, ConversationNavigation, ConversationWindow):
    """Editing settings is allowed only between fully settled requests."""
    def __init__(self, controller, *, data_destination_guard=None, startup_preferences=None,
                 startup_destination="conversation", distinguish_audio_stop=False, direct_registered_voice=False,
                 registered_voice_notice=""):
        controller.presentation_ready = False
        self._distinguish_audio_stop = distinguish_audio_stop
        self._registered_voice_notice = registered_voice_notice
        self._data_destination_guard = data_destination_guard
        self._drafts = {}
        self._draft_context = None
        self._loaded_character_id = None
        self._editing_profile = None
        self._character_dirty = False
        self._new_character_draft = False
        self._filling_character = False
        self._character_original_texts = {}
        self._api_was_enabled = False
        self._api_last_error = None
        self._api_access_revision = getattr(controller, "api_access_revision", 0)
        self._memory_dialog = None
        self._data_dialog = None
        self._management_dialog = None
        self._reference_character = None
        self._reference_available = False
        self._reference_registered = False
        super().__init__(controller)
        available = self.screen().availableGeometry()
        self.resize(min(980, max(320, available.width()-40)),
                    min(1000, max(400, available.height()-60)))
        layout = self.centralWidget().layout()
        self._conversation_header = layout.itemAt(0).widget()
        # Preserve full names without letting one long character name widen the app.
        self.conversation_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.conversation_box.setMinimumContentsLength(12)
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
        self.api_button = QPushButton("この起動中だけ接続を有効化")
        self.api_button.clicked.connect(self._toggle_api)
        controls.addWidget(self.provider_box, 1)
        controls.addWidget(self.api_button)
        self.credentials_help_button = QPushButton("APIキーの準備・参照方法")
        self.credentials_help_button.clicked.connect(self._show_credentials_help)
        controls.addWidget(self.credentials_help_button)
        row.addLayout(controls)
        self.api_scope = QLabel("OpenAIへの送信範囲：入力・キャラ設定・同じ会話の成功履歴。"
            "メモや過去会話は使用時のみ送信対象です。")
        self.api_scope.setWordWrap(True)
        self.api_scope.setToolTip("メモの使用設定と、選択・自動検索した過去会話を参照します。"
            "重複や入力上限により一部を省きます。")
        row.addWidget(self.api_scope)
        self.api_consent = QCheckBox("外部送信とAPI料金を確認し、同意する")
        self.api_consent.setAccessibleName("外部送信とAPI料金への同意")
        self.api_consent.toggled.connect(self.render)
        row.addWidget(self.api_consent)
        self.connection_status = QLabel()
        self.connection_status.setWordWrap(True)
        self.connection_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.connection_status.setToolTip("送信先：https://api.openai.com/v1/responses。既存キーは送信時のみ参照します。")
        row.addWidget(self.connection_status)
        self.applied_status = QLabel()
        self.applied_status.setWordWrap(True)
        self.applied_status.setTextFormat(Qt.PlainText)
        self.applied_status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row.addWidget(self.applied_status)
        self.safety_status = QLabel()
        self.safety_status.setWordWrap(True)
        row.addWidget(self.safety_status)
        # Voice is independent of paid API consent and of text persistence.
        # Keep the controls in one compact row so conversation space remains useful.
        source_row = QHBoxLayout()
        self.audio_source_box = QComboBox()
        self.audio_source_box.addItem("Fake確認音（同一process）", "fake")
        self.audio_source_box.addItem("Irodori Worker模擬（実モデルなし）", "worker-offline")
        self.audio_source_box.addItem("Irodori-TTS（構成未設定・CLOSED）", "irodori")
        # Explicit typed composition can bind a candidate; this item is status,
        # not a launch switch or a configuration/authorization file picker.
        self.audio_source_box.model().item(2).setEnabled(False)
        if controller.managed_voice_available:
            self.audio_source_box.addItem("キャラクター音声（登録音源）", "managed-irodori")
        self.audio_source_box.setAccessibleName("音声の接続方式")
        self.audio_source_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.audio_source_box.setMinimumContentsLength(10)
        self.audio_source_box.setToolTip("音声を無効化し、終了確認後に切り替えます。")
        self.audio_source_box.activated.connect(self._change_audio_source)
        source_row.addWidget(self.audio_source_box, 1)
        self.audio_model_box = QComboBox()
        for model in ("synthetic-a", "synthetic-b"):
            self.audio_model_box.addItem("模擬モデル / " + model, model)
        self.audio_model_box.setAccessibleName("Worker模擬モデル")
        self.audio_model_box.activated.connect(self._change_audio_source)
        source_row.addWidget(self.audio_model_box, 1)
        self.registered_audio_button = None
        if direct_registered_voice and controller.managed_voice_available:
            self.registered_audio_button = QPushButton("登録音源の音声を有効化")
            self.registered_audio_button.clicked.connect(self._enable_registered_audio)
            source_row.addWidget(self.registered_audio_button)
        row.addLayout(source_row)
        audio_row = QHBoxLayout()
        self.audio_toggle_button = QPushButton("確認音を有効化")
        self.audio_toggle_button.setAccessibleName("Fake音声の有効化・無効化")
        self.audio_toggle_button.setToolTip(
            "声を合成せず、発話ごとに確認音が鳴ります。有効化はこの起動中だけです。")
        self.audio_toggle_button.clicked.connect(self._toggle_audio)
        audio_row.addWidget(self.audio_toggle_button)
        self.audio_status = QLabel()
        self.audio_status.setWordWrap(True)
        self.audio_status.setMinimumWidth(0)
        self.audio_status.setAccessibleName("Fake音声の状態")
        audio_row.addWidget(self.audio_status, 1)
        self.audio_retry_button = QPushButton("音声の終了再確認")
        self.audio_retry_button.setAccessibleName("音声資源の終了確認を再試行")
        self.audio_retry_button.clicked.connect(self._retry_audio_cleanup)
        audio_row.addWidget(self.audio_retry_button)
        row.addLayout(audio_row)
        layout.insertWidget(2, provider)

        self.tabs = QTabWidget()
        self.tabs.setMaximumHeight(370)
        self.tabs.setMinimumHeight(140)
        self.tabs.setAccessibleName("会話設定と利用記録")
        self._build_settings_tab()
        self._build_character_tab()
        self._build_usage_tab()
        # Give the normal conversation the space; expand settings when needed.
        self.settings_toggle = QPushButton("設定・キャラクター")
        self.settings_toggle.setCheckable(True)
        self.settings_toggle.toggled.connect(self._toggle_settings)
        self.usage_button = QPushButton("利用状況")
        self.usage_button.clicked.connect(self._open_usage)
        memory_controls = QWidget()
        memory_row = QHBoxLayout(memory_controls)
        memory_row.setContentsMargins(0, 0, 0, 0)
        self.memory_button = QPushButton("記憶・過去の会話")
        self.memory_button.setAccessibleName("選択中キャラクターの記憶・過去の会話")
        self.memory_button.clicked.connect(self.open_memory)
        self.memory_status = QLabel()
        self.memory_status.setWordWrap(True)
        self.memory_status.setTextFormat(Qt.PlainText)
        memory_row.addWidget(self.settings_toggle)
        memory_row.addWidget(self.usage_button)
        memory_row.addWidget(self.memory_button)
        memory_row.addWidget(self.memory_status, 1)
        self.data_button = QPushButton("バックアップ・復元")
        self.data_button.clicked.connect(self.open_data_protection)
        memory_row.addWidget(self.data_button)
        layout.insertWidget(4, memory_controls)
        layout.insertWidget(5, self.tabs)
        controller.memory_changed.connect(self._render_memory)
        controller.management_finished.connect(self._management_finished)
        self.tabs.setVisible(False)
        self._build_conversation_navigation(layout)
        self._fill_preferences()
        self._build_navigation(startup_preferences, startup_destination)
        self.editor.textChanged.connect(self._refresh_send_availability)
        self.render()

    def _draft_text_for(self, conversation_id):
        return self.editor.toPlainText() if self._draft_context == conversation_id else self._drafts.get(conversation_id, "")

    def _management_finished(self, operation, outcome, target):
        if operation == "delete_conversation" and outcome == "committed" and target is not None:
            self._drafts.pop(target.id, None)
            if self._draft_context == target.id:
                self.editor.clear()
                self._draft_context = None

    def open_conversation_management(self):
        if self._management_dialog is not None:
            self._management_dialog.raise_()
            self._management_dialog.activateWindow()
            return False
        if (not self.controller.can_manage_conversations or self._new_character_draft
                or self._memory_dialog is not None or self._data_dialog is not None):
            return False
        from .conversation_dialog import ConversationManagementDialog
        dialog = ConversationManagementDialog(self.controller, self)
        self._management_dialog = dialog
        dialog.finished.connect(lambda *_: self._management_closed(dialog))
        dialog.open()
        self.render()
        return True

    def _management_closed(self, dialog):
        if self._management_dialog is dialog:
            self._management_dialog = None
        dialog.deleteLater()
        self.render()

    def open_data_protection(self):
        if self._data_dialog is not None:
            self._data_dialog.raise_()
            self._data_dialog.activateWindow()
            return False
        if (self._management_dialog is not None or not self.controller.can_protect_data or self._character_dirty
                or self._new_character_draft or self._memory_dialog is not None):
            return False
        from .data_dialog import DataProtectionDialog
        dialog = DataProtectionDialog(self.controller, self,
            destination_guard=self._data_destination_guard)
        self._data_dialog = dialog
        dialog.finished.connect(lambda *_: self._data_closed(dialog))
        dialog.open()
        self.render()
        return True

    def _data_closed(self, dialog):
        if self._data_dialog is dialog:
            self._data_dialog = None
        dialog.deleteLater()
        self.render()

    def open_memory(self):
        if self._memory_dialog is not None:
            self._memory_dialog.raise_()
            self._memory_dialog.activateWindow()
            return False
        if (not self._idle() or self._new_character_draft or self.controller.memory_busy
                or self._management_dialog is not None):
            return False
        character_id = self._selected_character_id()
        try:
            name = self.controller.catalog.get(character_id).display_name
        except Exception:
            return False
        from .memory_dialog import MemoryDialog
        dialog = MemoryDialog(self.controller, character_id, name, self)
        self._memory_dialog = dialog
        dialog.finished.connect(lambda *_: self._memory_closed(dialog))
        dialog.open()
        self.render()
        return True

    def _memory_closed(self, dialog):
        if self._memory_dialog is dialog:
            self._memory_dialog = None
        dialog.deleteLater()
        self.render()

    def _render_memory(self):
        c = self.controller
        self.memory_button.setEnabled(self._idle() and not self._new_character_draft
            and not c.memory_busy and self._memory_dialog is None)
        self.memory_status.setText("メモ " + ("使用" if c.memory_enabled else "不使用") +
            "／次回参照 " + str(len(c.memory_selected_ids)) + "件／自動検索 " +
            ("有効" if c.memory_auto_search else "無効"))
        self.memory_status.setToolTip("選択した過去会話は次の1回だけ参照します。" +
                                     ("\n" + c.memory_notice if c.memory_notice else ""))
        details = c.message + ("\n" + c.notice if c.notice and c.notice not in c.message else "")
        if c.memory_notice and c.memory_notice not in details:
            details += "\n" + c.memory_notice
        self.status.setText(details)

    def _toggle_settings(self, visible):
        self.tabs.setVisible(visible)
        self.settings_toggle.setText("設定を閉じる" if visible else "設定・キャラクター")

    def _open_usage(self):
        self.tabs.setCurrentWidget(self.usage_tab)
        self.settings_toggle.setChecked(True)

    def _scroll_tab(self, name, content):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(content)
        self.tabs.addTab(scroll, name)
        return scroll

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
        self.structured_reply_check = QCheckBox("構造化返答を使う（HTTP接続）")
        self.structured_reply_check.setToolTip(
            "Structured Outputs対応モデルが必要です。画面表示と音声は、返答全体の検証後に開始します。")
        self.session_limit_spin = QSpinBox()
        self.session_limit_spin.setRange(1, 10000)
        self.session_limit_spin.setAccessibleName("この起動中のLLM要求上限")
        self.apply_settings_button = QPushButton("設定を保存して次の要求へ適用")
        self.apply_settings_button.clicked.connect(self.apply_settings)
        self.repair_settings_button = QPushButton("不正な設定ファイルを保存し直す")
        self.repair_settings_button.clicked.connect(self._repair_settings)
        self.settings_status = QLabel()
        self.settings_status.setWordWrap(True)
        self.settings_draft_status = QLabel()
        self.settings_draft_status.setWordWrap(True)
        self.cost_status = QLabel()
        self.cost_status.setWordWrap(True)
        form.addRow("モデル名", self.model_edit)
        form.addRow("出力tokens上限", self.tokens_spin)
        form.addRow("入力＋文脈の上限", self.input_bytes_spin)
        form.addRow("read timeout", self.read_timeout_spin)
        form.addRow("総期限", self.total_timeout_spin)
        form.addRow("reasoning effort", self.reasoning_box)
        form.addRow(self.structured_reply_check)
        form.addRow("この起動中のLLM要求上限", self.session_limit_spin)
        form.addRow(self.apply_settings_button)
        form.addRow(self.repair_settings_button)
        form.addRow(self.settings_status)
        form.addRow(self.settings_draft_status)
        form.addRow(self.cost_status)
        self._scroll_tab("LLM設定", self.settings_group)
        self.model_edit.textChanged.connect(self._refresh_settings_draft)
        for field in (self.tokens_spin, self.input_bytes_spin, self.read_timeout_spin,
                      self.total_timeout_spin, self.session_limit_spin):
            field.valueChanged.connect(self._refresh_settings_draft)
        self.reasoning_box.currentIndexChanged.connect(self._refresh_settings_draft)
        self.structured_reply_check.toggled.connect(self._refresh_settings_draft)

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
        # Creation/save remain reachable even when the long form is scrolled.
        tab = QWidget()
        layout = QVBoxLayout(tab)
        actions = QHBoxLayout()
        actions.addWidget(self.new_character_button)
        actions.addWidget(self.save_character_button)
        layout.addLayout(actions)
        reference = QGroupBox("参照音源")
        reference_layout = QHBoxLayout(reference)
        self.reference_status = QLabel("キャラクターを選択してください。")
        self.reference_status.setTextFormat(Qt.PlainText)
        self.reference_status.setWordWrap(True)
        reference_layout.addWidget(self.reference_status, 1)
        self.reference_button = QPushButton("参照音源を登録…")
        self.reference_button.clicked.connect(self._choose_reference_audio)
        reference_layout.addWidget(self.reference_button)
        layout.addWidget(reference)
        self.controller.reference_completed.connect(self._reference_completed)
        self.character_scroll = QScrollArea()
        self.character_scroll.setWidgetResizable(True)
        self.character_scroll.setWidget(self.character_group)
        layout.addWidget(self.character_scroll, 1)
        layout.addWidget(self.character_status)
        self.tabs.addTab(tab, "キャラクター設定")

    def _render_reference_audio(self, character_id, *, refresh=False):
        if refresh or character_id != self._reference_character:
            self._reference_character = character_id
            self._reference_available = False
            self._reference_registered = False
            self.reference_button.setText("参照音源を登録…")
            if not character_id:
                self.reference_status.setText("保存済みのキャラクターを選択してください。")
            else:
                try:
                    info = reference_audio(self.controller.storage.target.root, character_id)
                except (OSError, ValueError):
                    self.reference_status.setText("参照音源を確認できません。保存先の状態を確認してください。")
                else:
                    usage = ("キャラクター音声で使用できます" if self.controller.managed_voice_available
                             else "この音源の合成・再生は無効")
                    if info is None:
                        self.reference_status.setText("未登録 ／ WAVを選んでください。")
                    else:
                        channels = "モノラル" if info.channels == 1 else "ステレオ"
                        self.reference_status.setText(
                            f"登録済み：{info.seconds:.2f}秒 · {info.sample_rate:,} Hz · {channels}\n{usage}")
                        self.reference_button.setText("参照音源を差し替え…")
                        self._reference_registered = True
                    self._reference_available = True
        self.reference_button.setEnabled(self._can_choose_reference_audio())

    def _can_choose_reference_audio(self):
        return (self._reference_available and self._reference_character == self._selected_character_id()
                and self._editing_profile is not None and not self._character_dirty
                and not self._new_character_draft and self._management_dialog is None
                and self._memory_dialog is None and self._data_dialog is None
                and self.controller.can_protect_data)

    def _choose_reference_audio(self):
        if not self._can_choose_reference_audio():
            return False
        character_id = self._reference_character
        try:
            before = reference_audio(self.controller.storage.target.root, character_id, confirm=True)
        except (OSError, ValueError):
            self._render_reference_audio(character_id, refresh=True)
            return False
        source, _ = QFileDialog.getOpenFileName(self, "参照音源のWAVを選ぶ", "", "WAV音声 (*.wav)")
        if not source or not self._can_choose_reference_audio() or self._reference_character != character_id:
            return False
        action = "差し替え" if before is not None else "登録"
        confirm = QMessageBox(self)
        confirm.setWindowTitle("参照音源の" + action)
        confirm.setTextFormat(Qt.PlainText)
        confirm.setText(f"{self._editing_profile.display_name} の参照音源を{action}しますか？\n{Path(source).name}")
        confirm.setInformativeText("使用と保管の許可を得たWAVを選んでください。現在の保存先にWAVをコピーします。"
            "元のWAVはそのままです。音源は外部へ送信されません。")
        confirm.setStandardButtons(QMessageBox.Yes | QMessageBox.Cancel)
        confirm.setDefaultButton(QMessageBox.Cancel)
        if confirm.exec() != QMessageBox.Yes or not self._can_choose_reference_audio():
            return False
        return self.controller.register_reference_audio(character_id, source, before)

    def _reference_completed(self, result):
        self._render_reference_audio(self._reference_character, refresh=True)
        self.reference_status.setText(self.reference_status.text() + "\n" + self.controller.notice)

    def _build_usage_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        self.usage_status = QLabel()
        self.usage_status.setWordWrap(True)
        self.usage_records = QPlainTextEdit()
        self.usage_records.setReadOnly(True)
        self.usage_records.setAccessibleName("API使用量と料金の推計記録")
        layout.addWidget(self.usage_status)
        layout.addWidget(QLabel("利用記録（直近10件） ／ OpenAIの請求明細：未照合"))
        layout.addWidget(self.usage_records)
        self.usage_tab = self._scroll_tab("利用状況", tab)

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
        self.structured_reply_check.setChecked(preferences.structured_reply)
        self.session_limit_spin.setValue(preferences.max_session_requests)

    def _preferences_dirty(self):
        settings = self.controller.preferences.llm
        return (self.model_edit.text() != settings.model
            or self.tokens_spin.value() != settings.max_output_tokens
            or self.input_bytes_spin.value() != settings.max_input_bytes
            or self.read_timeout_spin.value() != settings.read_timeout_seconds
            or self.total_timeout_spin.value() != settings.total_timeout_seconds
            or self.reasoning_box.currentData() != settings.reasoning_effort
            or self.structured_reply_check.isChecked() != self.controller.preferences.structured_reply
            or self.session_limit_spin.value() != self.controller.preferences.max_session_requests)

    def _refresh_settings_draft(self, *_):
        if hasattr(self, "settings_draft_status"):
            self.settings_draft_status.setText(
                "未適用の設定があります。送信には適用済み設定を使用します。OpenAI接続は設定保存後に再有効化が必要です。"
                if self._preferences_dirty() else "設定欄と適用済み設定は一致しています。")

    def _clear_api_consent(self):
        # Controller notifications may arrive during render; avoid recursive render.
        self.api_consent.blockSignals(True)
        self.api_consent.setChecked(False)
        self.api_consent.blockSignals(False)

    def _show_credentials_help(self):
        QMessageBox.information(self, "APIキーの参照方法・準備",
            "参照元は、このWindowsユーザーの HKCU\\Environment\\OPENAI_API_KEY（REG_SZ）だけです。\n"
            "起動・接続先の選択・接続の有効化ではキーを読みません。実際の送信時だけ読み、メモリ内で使用します。\n"
            "この画面ではキーの値を表示・入力・保存・検査しません。キーを会話欄やモデル名へ貼り付けないでください。\n"
            "ご自身のOpenAI Platformで、既存キーの有効性、Project・Organization・課金先、モデル利用権限を確認してください。\n"
            "有効化だけではキーや利用権限は確認されません。自動再送・fallback・確認用の追加APIは行いません。")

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
                              structured_reply=self.structured_reply_check.isChecked(),
                              max_session_requests=self.session_limit_spin.value())
            ok = self.controller.apply_preferences(updated, replace_invalid=replace_invalid)
        except (TypeError, ValueError):
            ok = False
        if ok:
            self._clear_api_consent()
        success = "設定を保存しました。次の要求から適用します。"
        if self.controller.mode == "openai":
            success += "再開する場合は、再度同意して接続を有効化してください。"
        self.settings_status.setText(success if ok else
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
                self._clear_api_consent()
        self.render()

    def _toggle_api(self):
        if self.controller.api_enabled:
            self.controller.disable_api()
            self._clear_api_consent()
            self.render()
            return True
        if not self._idle() or self.controller.mode != "openai" or not self.api_consent.isChecked():
            return False
        ok = self.controller.enable_api()
        if not ok:
            self._clear_api_consent()
        self.render()
        return bool(ok)

    def _change_audio_source(self, index=None):
        backend=self.audio_source_box.currentData()
        model=self.audio_model_box.currentData()
        # A bound Irodori candidate has an opaque ID, outside the Fake model
        # list. Choose the destination's default when leaving that candidate.
        if backend in ("fake","worker-offline") and model not in ("synthetic-a","synthetic-b"):
            model="synthetic-a"
        ok=self.controller.configure_audio_backend(backend,model)
        self.render()
        return bool(ok)

    def _toggle_audio(self):
        audio = getattr(self.controller, "audio", None)
        if audio is None or self.controller.closing:
            return False
        if audio.enabled:
            self.controller.disable_audio()
            self.render()
            return True
        if not self.controller.can_configure_audio:
            return False
        ok = self.controller.enable_audio()
        self.render()
        return bool(ok)

    def _enable_registered_audio(self):
        c = self.controller
        if self.registered_audio_button is None or self._new_character_draft or not c.can_configure_audio:
            return False
        character = c.selected_character_id
        self._render_reference_audio(character, refresh=True)
        if not self._reference_registered:
            self._render_audio()
            return False
        if not c.configure_audio_backend("managed-irodori"):
            return False
        # Changing the source emits callbacks. Recheck the selection and audio
        # ownership before enabling the newly configured backend.
        if (self._new_character_draft or not c.can_configure_audio or c.selected_character_id != character
                or c.audio_backend != "managed-irodori"):
            return False
        return c.enable_audio()

    def _retry_audio_cleanup(self):
        audio = getattr(self.controller, "audio", None)
        if audio is None or not self.controller.can_retry_audio_cleanup:
            return False
        self.controller.retry_audio_cleanup()
        self.render()
        return True

    def _stop_available(self):
        c = self.controller
        audio = getattr(c, "audio", None)
        return (super()._stop_available() or getattr(c, "memory_preparing", False)
                or (audio is not None and audio.can_stop))

    def _render_audio(self):
        c=self.controller
        self.audio_source_box.blockSignals(True)
        self.audio_model_box.blockSignals(True)
        self.audio_source_box.setCurrentIndex(self.audio_source_box.findData(c.audio_backend))
        self.audio_model_box.setCurrentIndex(self.audio_model_box.findData(c.audio_model))
        self.audio_source_box.blockSignals(False)
        self.audio_model_box.blockSignals(False)
        self.audio_source_box.setEnabled(c.can_configure_audio)
        self.audio_model_box.setVisible(c.audio_backend=="worker-offline")
        self.audio_model_box.setEnabled(c.can_configure_audio)
        if self.registered_audio_button is not None:
            registered = self._reference_character == c.selected_character_id and self._reference_registered
            self.registered_audio_button.setVisible(c.audio_backend != "managed-irodori")
            self.registered_audio_button.setEnabled(registered and c.can_configure_audio and not self._new_character_draft)
            self.registered_audio_button.setToolTip(
                "選択中のキャラクターの登録音声を、この起動中だけ有効にします。" if registered
                else "先にキャラクター設定で、選択中のキャラクターの参照音源を登録・確認してください。")
        audio = getattr(self.controller, "audio", None)
        if audio is None:
            self.audio_toggle_button.setEnabled(False)
            self.audio_status.setText(str(getattr(self.controller, "audio_message", "") or
                "Fake音声（確認音）は利用できません。"))
            self.audio_retry_button.setVisible(False)
            return
        if self.controller.audio_cleanup_unconfirmed:
            state = "終了未確認（UNKNOWN）"
        elif not audio.enabled and not audio.physically_closed:
            state = "終了待ち"
        elif audio.enabled:
            state = "有効／READY" if self.controller.audio_ready else "有効／準備未完了"
        else:
            state = "無効"
        detail = str(getattr(self.controller, "audio_message", "") or audio.message or "")
        if self._registered_voice_notice:
            detail = "\n".join(part for part in (self._registered_voice_notice, detail) if part)
        if c.audio_backend=="irodori":
            detail=c.irodori_status+"\n"+detail
            self.audio_source_box.setItemText(2,"Irodori-TTS / "+c.audio_model+"（実起動CLOSED）")
        managed = c.audio_backend == "managed-irodori"
        label = "キャラクター音声" if managed else "確認音"
        status_label = label if managed else "Fake音声（確認音）"
        if managed:
            self.audio_toggle_button.setToolTip("登録した音源を使って、キャラクター本人のセリフを読み上げます。起動時は無効です。")
        else:
            self.audio_toggle_button.setToolTip("声を合成せず、発話ごとに確認音が鳴ります。有効化はこの起動中だけです。")
        self.audio_toggle_button.setAccessibleName((label if managed else "Fake音声") + "の有効化・無効化")
        self.audio_status.setAccessibleName(status_label + "の状態")
        self.audio_status.setText(status_label+"：" + state +
            ("。有効化すると確認音が鳴ります。" if not audio.enabled and not managed else "") +
            ("\n" + detail if detail else ""))
        self.audio_toggle_button.setText(label + ("を無効化" if audio.enabled else "を有効化"))
        self.audio_toggle_button.setEnabled(not self.controller.closing and
            (audio.enabled or c.can_configure_audio))
        self.audio_retry_button.setVisible(self.controller.audio_cleanup_unconfirmed)
        self.audio_retry_button.setEnabled(self.controller.can_retry_audio_cleanup)
        # The text turn may already be saved while its audio is still playing.
        if self._distinguish_audio_stop:
            audio_only = audio.can_stop and c.active is None and not c.memory_preparing
            self.stop_button.setText("音声を停止" if audio_only else "停止")

    def _selected_character_id(self):
        return self.controller.selected_character_id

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
        self.character_scroll.ensureWidgetVisible(self.character_name)
        self.character_name.setFocus()
        self.character_name.selectAll()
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
        return self._select_conversation(index)

    def _render_usage(self):
        ledger = self.controller.usage_ledger
        unconfirmed = ledger.unconfirmed_generations
        summary = ledger.summary(saved_only=True)
        lines = []
        for source, label in (("provider", "保存済みのOpenAI報告"), ("synthetic", "保存済みの模擬応答（課金なし）")):
            saved = summary["usage_by_source"][source]
            tokens = (f"入力 {saved['input_tokens']:,} ／ 出力 {saved['output_tokens']:,} tokens"
                      if saved["reported_count"] else "使用量の報告なし")
            amount = (f"USD {summary[f'{source}_known_estimated_usd']}" if saved["estimated_count"] else "算出分なし")
            subtotal = "標準単価の既知分小計" if source == "provider" else "模擬値での参考換算"
            lines.append(f"{label}：{tokens} ／ {subtotal}：{amount}")
            if saved["unreported_count"] or saved["unpriced_count"]:
                lines.append(f"  使用量未照合：{saved['unreported_count']}件 ／ 単価未登録：{saved['unpriced_count']}件")
        unreadable = summary["unreadable_receipt_count"]
        unavailable = summary["ledger_unavailable"]
        unreadable_text = "件数不明" if unavailable else f"{unreadable + len(unconfirmed)}件"
        lines.append(f"応答待ち：{summary['pending_count']}件 ／ 読取・記録不明：{unreadable_text}")
        if ledger.warnings:
            lines.append("未照合や読取・記録不明の分は、小計に含まれません。")
        self.usage_status.setText("\n".join(lines))
        records = []
        labels = {"SUCCEEDED": "成功", "FAILED": "失敗", "CANCELLED": "中断",
                  "INTERRUPTED": "前回の記録が未完了", "PENDING": "処理中", "UNKNOWN": "不明",
                  "REJECTED": "未受付"}
        for record in ledger.records[-10:]:
            source = "模擬応答" if record["source"] == "synthetic" else "OpenAI"
            line = f"{source} / {record['model']} / {labels[record['outcome']]}"
            usage, cost = record["usage"], record["estimated_usd"]
            if record["generation"] in unconfirmed:
                line += " / 記録未確認"
            elif record["state"] == "pending":
                line += " / 使用量の確認待ち"
            elif usage is None:
                line += " / 使用量未照合"
            else:
                line += (f" / 入力 {usage['input_tokens']:,} / 出力 {usage['output_tokens']:,}"
                         f" / 合計 {usage['total_tokens']:,} tokens")
                if cost is None:
                    line += " / 単価未登録"
                else:
                    kind = "参考換算" if record["source"] == "synthetic" else "推計"
                    line += f" / {kind} USD {cost}（単価確認日 {record['price']['checked_on']}）"
            records.append(line)
        if records:
            text = "\n".join(records)
        elif unavailable or unreadable or ledger.warnings:
            text = "利用記録を読み取れないため、過去の利用がないとは確認できません。"
        else:
            text = "利用記録はまだありません。"
        if self.usage_records.toPlainText() != text:
            self.usage_records.setPlainText(text)

    def _render_conversation_selection(self, snapshot):
        if hasattr(self, "character_box"):
            self._render_conversation_navigation()
        else:
            super()._render_conversation_selection(snapshot)

    def _refresh_send_availability(self):
        c = self.controller
        self.send_button.setEnabled(c.can_send and not self._new_character_draft
            and (c.mode != "openai" or c.api_enabled)
            and (c.mode == "fake" or c.session_requests_used < c.preferences.max_session_requests))

    def render(self):
        self._restore_conversation_draft()
        super().render()
        if not hasattr(self, "settings_group"):
            return
        c = self.controller
        allowed = self._idle()
        self.data_button.setEnabled(c.can_protect_data and not self._character_dirty
            and not self._new_character_draft and self._memory_dialog is None)
        self.setWindowTitle("Puella Partner — キャラクター会話 / " + c.provider_label)
        header = self._conversation_header
        header.setText("キャラクター会話 • " + c.provider_label)
        self.provider_box.blockSignals(True)
        self.provider_box.setCurrentIndex(self.provider_box.findData(c.mode))
        self.provider_box.blockSignals(False)
        self.provider_box.setEnabled(allowed)
        api_state = getattr(c, "api_access_state", "enabled" if c.api_enabled else "closed")
        error = getattr(c, "last_error_code", None)
        revision = getattr(c, "api_access_revision", 0)
        if (revision != self._api_access_revision
                or (self._api_was_enabled and not c.api_enabled) or c.closing
                or api_state in ("closing", "unknown")
                or (error is not None and error != self._api_last_error)):
            self._clear_api_consent()
        self._api_was_enabled, self._api_last_error = c.api_enabled, error
        self._api_access_revision = revision
        self.api_scope.setVisible(c.mode == "openai")
        self.api_consent.setVisible(c.mode == "openai")
        self.api_button.setVisible(c.mode == "openai")
        self.credentials_help_button.setVisible(c.mode == "openai")
        self.api_consent.setEnabled(allowed and c.mode == "openai" and not c.api_enabled
                                   and api_state == "closed")
        self.api_button.setText("接続を無効化して停止" if c.api_enabled else "この起動中だけ接続を有効化")
        self.api_button.setEnabled(c.mode == "openai" and
            (c.api_enabled or (allowed and api_state == "closed" and self.api_consent.isChecked())))
        preview = c.cost_preview()
        amount = preview.get("estimated_request_usd")
        price_text = "金額未確認（単価未登録）" if amount is None else f"USD {amount}（標準単価）"
        checked_on = preview.get("checked_on")
        if checked_on:
            price_text += f" ／ 単価確認日 {checked_on}"
        if c.mode == "openai":
            states = {
                "enabled": "有効（この起動中のみ）。停止は現在の要求だけを中断します。",
                "closed": "無効（CLOSED）。同意して有効化後、送信ボタンを押すと外部送信します。",
                "closing": "無効化済み／終了処理中。保存・通信資源の終了を待っています。",
                "unknown": "無効／資源の終了未確認（UNKNOWN）。正常終了は確認できていません。",
            }
            self.connection_status.setText("接続：" + states.get(api_state, states["unknown"]))
            settings = c.preferences.llm
            remaining = max(0, c.preferences.max_session_requests-c.session_requests_used)
            self.applied_status.setText("適用モデル：" + settings.model + " ／ 出力上限 " +
                str(settings.max_output_tokens) + " tokens ／ この起動の残り " + str(remaining) +
                " 回（使用 " + str(c.session_requests_used) + "/" + str(c.preferences.max_session_requests) + "）"
                + (" ／ 構造化返答" if c.preferences.structured_reply else "")
                + "\n1回の料金目安：" + price_text + " ／ 請求上限の保証なし")
            self.applied_status.setToolTip(preview.get("warning", ""))
        else:
            self.connection_status.setText(
                "通信・API課金なし。" + ("Fake応答を使用します。" if c.mode == "fake" else "HTTP形式の合成応答を使用します。"))
        self.applied_status.setVisible(c.mode == "openai")
        self.status.setText(c.message + ("\n"+c.notice if c.notice and c.notice not in c.message else ""))
        guidance = {
            "authentication": "既存キーとProject・モデルの利用権限をOpenAI Platformで確認し、再度同意して有効化してください。",
            "rate_limit": "API利用制限を確認してください。自動再送はしません。再開する場合は再度同意して有効化してください。",
            "timeout": "応答期限を超えました。保存・終了状態を確認してから、必要なら再度同意して有効化してください。",
            "connection": "接続できませんでした。通信環境と保存・終了状態を確認してください。自動再送はしません。",
            "not_authorized": "接続は有効になっていません。接続状態と案内を確認してください。",
        }
        error_text = guidance.get(error, "API処理を確認できません。保存・終了状態を確認してから、必要なら再度同意して有効化してください。") if error else ""
        self.safety_status.setText("\n".join(text for text in (str(c.settings_warning or ""), error_text) if text))
        catalog_errors=tuple(getattr(c.catalog,"errors",()))
        if catalog_errors:
            self.safety_status.setText(self.safety_status.text()+
                "\n一部のキャラクター設定を確認できません。該当する設定は利用不可です（"+
                str(len(catalog_errors))+"件）。")
        for control in (self.model_edit, self.tokens_spin, self.input_bytes_spin,
                self.read_timeout_spin, self.total_timeout_spin, self.reasoning_box,
                self.structured_reply_check, self.session_limit_spin, self.apply_settings_button):
            control.setEnabled(allowed)
        self.repair_settings_button.setVisible(bool(c.settings_warning))
        self.repair_settings_button.setEnabled(allowed and bool(c.settings_warning))
        assumed = preview.get("input_tokens_assumed")
        assumptions = (f"入力 {assumed:,} tokens（設定の入力bytesに2,048を加えた仮定）、"
                       f"出力 {c.preferences.llm.max_output_tokens:,} tokens、キャッシュ割引なし。\n"
                       if assumed is not None else "")
        self.cost_status.setText(
            "適用済み設定の参考見積：" + price_text +
            f" ／ この起動中のLLM要求：{c.session_requests_used}/{c.preferences.max_session_requests}\n" + assumptions +
            "参考額・要求回数の上限は、課金額の強制上限ではありません。\n" +
            str(preview.get("warning") or "推計は確定請求額・請求上限を保証しません。"))
        self._refresh_settings_draft()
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
        self._render_reference_audio(character_id if self._editing_profile is not None
                                     and not self._new_character_draft else None)
        self._refresh_send_availability()
        self._render_usage()
        self._render_audio()
        self._render_memory()
        active = c.active
        persistence_pending = (active is not None and active.result is not None
            and active.result.outcome in ("absent", "pending", "conflict"))
        if c.can_retry_cleanup:
            self.retry_button.setText("通信資源の終了確認を再試行")
        elif c.closing and c.state == "closing_unconfirmed" and not persistence_pending:
            self.retry_button.setText("終了確認を再試行")
        else:
            self.retry_button.setText("保存し直す / 結果を照合")
        if getattr(c, "native_construction_unconfirmed", False):
            self.safety_status.setText(self.safety_status.text()+
                "\n接続/TLS構築中の資源終了を確認できません。cleanup再試行では解消できません。"
                "保存を決着し、必要なら強制終了（異常終了）を選んでください。")
            if not persistence_pending:
                self.retry_button.setEnabled(False)
        self.safety_status.setVisible(bool(self.safety_status.text()))
        self._render_conversation_navigation()
        intent = c._management_intent
        self.editor.setReadOnly(c.closing or bool(intent and intent[0] == "delete_conversation"
            and intent[1] is not None and intent[1].id == self._draft_context))
        if self._management_dialog is not None:
            self.memory_button.setEnabled(False)
            self.data_button.setEnabled(False)
        self._render_navigation()

    def closeEvent(self, event):
        if getattr(self, "_startup_dialog", None) is not None:
            self._startup_dialog.reject()
        if self._management_dialog is not None and not self._management_dialog.request_close():
            event.ignore()
            return
        if self._data_dialog is not None and not self._data_dialog.request_close():
            event.ignore()
            return
        dialog = self._memory_dialog
        if dialog is not None and dialog.isVisible() and not dialog.request_close():
            event.ignore()
            return
        if (not self.controller.closing and self.controller.state != "closed"
                and hasattr(self, "character_group") and not self._confirm_exit_drafts()):
            event.ignore()
            return
        super().closeEvent(event)


NormalConversationWindow = NormalWindow
