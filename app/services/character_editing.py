"""既存windowの終了barrierに属するCharacter editorと保存threadの寿命。"""

from copy import deepcopy
from threading import Thread
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer

from app.services.character_profiles import ProfileSaveResult, SaveState
from app.widgets.character_editor import CharacterEditor


class CharacterEditing(QObject):
    def __init__(self, window, close, repository):
        super().__init__(window)
        self.window, self.close, self.repository = window, close, repository
        self.dialog = None
        self._thread = None
        self._result = None
        self._pending = None
        self._operation = None
        self._closing = False
        self._opening = False
        self._driving = False
        self._frames = 0
        self._timer = QTimer(self)
        self._timer.setInterval(25)
        self._timer.timeout.connect(self.advance)
        self._timer.start()
        window.activation_coordinator.register_shutdown_admission_closer(self.begin_shutdown)

    @property
    def active(self):
        return self._opening or self.dialog is not None

    @property
    def settled(self):
        return not self.active and self._thread is None and not self._frames and not self._driving

    def open(self, profile=None):
        startup = getattr(self.window, "persistent_startup", None) or getattr(self.window, "application_startup", None)
        if (self._closing or self.close.is_closing or self.active or self._thread is not None
                or startup is None or startup.page not in ("home", "characters")
                or startup.settings is None or not self.repository.available):
            return
        if profile is not None and not any(profile is p for p in self.window.character_profiles):
            return  # stale presentation cannot edit a newer profile
        self._opening = True
        try:
            if profile is None:
                snapshot = self.repository.new_snapshot(uuid4().hex)
            else:
                snapshot = self.repository.entries[profile.character_id]
                current = self.repository.inspect(profile.character_id)
                if current is not None:
                    snapshot = current
                elif snapshot.revision is not None:
                    raise ValueError("user profile disappeared; no fallback")
            if self._closing or self.close.is_closing:
                return
            dialog = CharacterEditor(snapshot, creating=profile is None, parent=self.window)
            if self._closing or self.close.is_closing:
                dialog.deleteLater()
                return
            self.dialog = dialog  # custody before any native show/enable callbacks
            dialog.save_requested.connect(lambda data: self._save(dialog, data))
            dialog.inspect_requested.connect(lambda: self._inspect(dialog))
            dialog.finished.connect(lambda _result: self._finished(dialog))
            self.window._refresh_chat_panel_state()
            if self.dialog is dialog and not self._closing:
                dialog.show()
        except Exception:
            self.window.statusBar().showMessage("Character設定を開けません。保存ファイルを確認して再起動してください。")
        finally:
            self._opening = False

    def _launch(self, dialog, operation, callback):
        if self._closing or self.close.is_closing or self.dialog is not dialog or self._thread is not None:
            return False
        self._operation = operation
        self._result = None
        def work():
            try:
                self._result = callback()
            except BaseException:
                self._result = ProfileSaveResult(SaveState.UNKNOWN) if operation == "save" else None
        thread = Thread(target=work, name="PuellaCharacterSave", daemon=False)
        self._thread = thread
        try:
            thread.start()
        except BaseException:
            # start may have published the thread before losing its return.
            if thread.ident is None:
                self._thread = None
                self._operation = None
                dialog.set_busy(False)
                dialog.message.setText("保存処理を開始できませんでした。入力を保持しています。")
            return False
        return True

    def _save(self, dialog, data):
        if self.dialog is not dialog or not dialog.busy or dialog.uncertain or self._thread is not None:
            return
        if self._closing or self.close.is_closing:
            dialog.set_busy(False)
            return
        frozen = deepcopy(data)
        self._pending = frozen
        self._launch(dialog, "save", lambda: self.repository.save(dialog.snapshot, deepcopy(frozen)))

    def _inspect(self, dialog):
        if self.dialog is not dialog or not dialog.uncertain or dialog.busy:
            return
        if self._closing or self.close.is_closing:
            return
        dialog.set_busy(True)
        self._launch(dialog, "inspect", lambda: self.repository.inspect(dialog.snapshot.profile.character_id))

    def _install(self, snapshot):
        self.repository.install(snapshot)
        self.window.character_profiles = self.repository.profiles
        startup = getattr(self.window, "persistent_startup", None)
        if startup is not None:
            startup.profiles = {p.character_id: p for p in self.window.character_profiles}
        self.window.refresh_character_menu()

    def advance(self):
        if self._driving or self._thread is None or self._thread.is_alive():
            return
        self._driving = True
        self._frames += 1
        try:
            self._thread.join(0)  # exact physical return, not merely Future publication
            self._thread = None
            operation, result = self._operation, self._result
            self._operation = self._result = None
            dialog = self.dialog
            if dialog is None:
                return
            if operation == "inspect":
                result = (ProfileSaveResult(SaveState.CONFIRMED, result)
                          if result is not None and result.data == self._pending
                          else ProfileSaveResult(SaveState.UNKNOWN))
            if type(result) is not ProfileSaveResult:
                result = ProfileSaveResult(SaveState.UNKNOWN)
            if result.state is SaveState.CONFIRMED and result.snapshot is not None:
                self._install(result.snapshot)
                # Cache installation is historical completion; shutdown never
                # authorizes navigation, activation, provider entry, or a retry.
                if dialog.data() != result.snapshot.data:
                    # The readback confirms the attempted save, not later edits
                    # made while UNKNOWN. Keep that newer draft and advance only
                    # its optimistic revision, retaining the same Character ID.
                    dialog.snapshot = result.snapshot
                    dialog.uncertain = False
                    self._pending = None
                    dialog.set_busy(False)
                    dialog.inspect.setVisible(False)
                    dialog.message.setText("前の保存を確認しました。その後の変更は未保存のまま保持しています。確認して保存してください。")
                    return
                dialog.set_busy(False)
                dialog.finish_saved()
                if not self._closing and not self.close.is_closing:
                    startup = getattr(self.window, "persistent_startup", None) or getattr(self.window, "application_startup", None)
                    if startup is not None:
                        startup.character_selection()
                    self.window.statusBar().showMessage("Character設定を保存しました。次のキャラクター選択から反映します。")
            else:
                dialog.uncertain = result.state in (SaveState.UNKNOWN, SaveState.CONFLICT)
                dialog.set_busy(False)
                dialog.inspect.setVisible(result.state is SaveState.UNKNOWN and not self._closing)
                dialog.message.setText({
                    SaveState.UNKNOWN: "保存結果が不明です。成功扱いせず入力を保持しています。「保存状態を再確認」で読み取り専用の確認ができます。",
                    SaveState.CONFLICT: "ほかの保存と競合しました。入力を保持しています。設定を開き直して変更を確認してください。",
                    SaveState.FAILED: "保存できませんでした。入力を保持しています。保存先・形式を確認してください。",
                }.get(result.state, "保存を確認できません。"))
                if self._closing:
                    dialog.message.setText(dialog.message.text() + "\n終了待機中です。内容を確認し、キャンセルする場合は明示的に破棄してください。")
        except Exception:
            # A lost UI/cache handoff after publication is not a new save permit.
            if self.dialog is not None:
                self.dialog.uncertain = True
                self.dialog.set_busy(False)
                self.dialog.inspect.setVisible(not self._closing)
                self.dialog.message.setText("保存状態の反映を確認できません。入力を保持しています。保存状態を再確認してください。")
        finally:
            try:
                self.window._refresh_chat_panel_state()
                self.window.chat_quiescence_changed.emit()
                if self._closing and not self.active and self._thread is None:
                    self._timer.stop()
            finally:
                self._frames -= 1
                self._driving = False

    def _finished(self, dialog):
        if self.dialog is not dialog:
            return
        self._frames += 1
        try:
            self.dialog = None
            self._pending = None
            dialog.deleteLater()
            self.window._refresh_chat_panel_state()
            self.window.chat_quiescence_changed.emit()
        finally:
            self._frames -= 1

    def request_close(self):
        if self._opening:
            return False
        if self.dialog is not None:
            self.dialog.reject()  # confirms dirty data; busy save cannot be dismissed
        return self.dialog is None and self._thread is None

    def begin_shutdown(self):
        self._closing = True
        if self.dialog is not None:
            self.dialog.saving_allowed = False
        if self.dialog is not None and not self.dialog.busy:
            if not self.dialog.dirty:
                self.dialog.reject()
            else:
                self.dialog.save.setEnabled(False)
                self.dialog.inspect.setEnabled(False)
                self.dialog.message.setText("終了待機中です。未保存のCharacter設定を保持しています。内容を確認してからキャンセルしてください。")
        if self.settled:
            self._timer.stop()
