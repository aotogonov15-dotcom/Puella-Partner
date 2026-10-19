"""DBを起動しない通常モードの入口。会話authorityは既存Orchestratorに残す。"""

from dataclasses import replace
from functools import wraps

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QMenu, QStackedWidget

from app.services.user_settings import SettingsWorker, StartupDestination
from app.widgets.startup_panel import StartupPanel
from app.widgets.startup_settings import StartupSettingsDialog, TitleScreen


def _action(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        self.callback_frames += 1
        try:
            return method(self, *args, **kwargs)
        finally:
            try:
                if not self._notifying:
                    self._notifying = True
                    try:
                        self.window._refresh_chat_panel_state()
                        self.window.chat_quiescence_changed.emit()
                    finally:
                        self._notifying = False
            finally:
                self.callback_frames -= 1
    return run


class ApplicationStartup(QObject):
    def __init__(self, window, close, sessions, orchestrator, *, settings_path=None):
        super().__init__(window)
        self.window, self.close = window, close
        self.sessions, self.orchestrator = sessions, orchestrator
        self.settings = None
        self.page = "preparing"
        self._closing = False
        self._routed = False
        self._title_pending = False
        self._generation = 0
        self.callback_frames = 0
        self._jobs = []
        self._driving = False
        self._notifying = False
        # Unstarted custody is installed in MainWindow's existing Chat barrier
        # before the worker can run. No Store/SQLite is constructed here.
        self.settings_worker = SettingsWorker(ini_path=settings_path, preferences_only=True, autostart=False)
        self.stack = QStackedWidget(window)
        self.chat_page = window.takeCentralWidget()
        self.panel = StartupPanel(self.stack)
        self.title_screen = TitleScreen(self.stack)
        for widget in (self.panel, self.title_screen, self.chat_page):
            self.stack.addWidget(widget)
        window.setCentralWidget(self.stack)
        self.settings_dialog = StartupSettingsDialog(window)
        self.settings_dialog.save_requested.connect(self.set_preferences)
        self.title_screen.continued.connect(self.continue_title)
        menu = QMenu("画面", window)
        window.menuBar().addMenu(menu)
        menu.addAction("ホーム").triggered.connect(self.home)
        menu.addAction("キャラクター選択").triggered.connect(self.character_selection)
        menu.addAction("アプリ設定…").triggered.connect(self.show_settings)
        window.menuBar().setEnabled(False)
        window.menuBar().hide()
        self.panel.present("起動準備中", "アプリ設定を確認しています。", [])
        self._timer = QTimer(self)
        self._timer.setInterval(25)
        self._timer.timeout.connect(self.advance)
        window.application_startup = self
        window.activation_coordinator.register_shutdown_admission_closer(self.begin_shutdown)
        self._timer.start()

    @property
    def sending_ready(self):
        return (not self._closing and not self.close.is_closing and self.settings is not None
                and self.page == "chat" and self.stack.currentWidget() is self.chat_page)

    @property
    def settled(self):
        return (self._closing and not self._jobs and not self.callback_frames
                and self.settings_worker.physically_closed)

    @_action
    def start(self):
        if self._closing or self.settings_worker._start_attempted:
            return
        try:
            self.settings_worker.start()
            self._submit("load")
        except Exception:
            self._failed()

    def _submit(self, kind, *args):
        try:
            future = self.settings_worker.submit("load" if kind == "preferences_load" else kind, *args)
            self._jobs.append((kind, future))
        except Exception:
            self._failed(preferences=kind != "load")

    def _failed(self, *, preferences=False):
        if self._closing:
            return
        if preferences:
            self.settings_dialog.completed(False)
            self.window.statusBar().showMessage("起動設定の保存・読込結果を確認できません。設定を開き直してください。")
            return
        self.page = "error"
        self.panel.present("設定を確認できません", "保存済み設定を変更せず停止しています。安全に終了して再起動してください。",
                           [("安全に終了", self.window.request_safe_close)])
        self.stack.setCurrentWidget(self.panel)

    @_action
    def advance(self):
        if self._driving:
            return
        self._driving = True
        try:
            for kind, future in tuple(self._jobs):
                if not future.done():
                    continue
                self._jobs.remove((kind, future))
                try:
                    result = future.result()
                except Exception:
                    self._failed(preferences=kind != "load")
                    continue
                if self._closing:
                    continue  # collect only; no late UI or route
                self.settings = result
                if kind == "preferences":
                    self.settings_dialog.completed(True)
                elif kind == "preferences_load":
                    self.settings_dialog.present(result)
                elif not self._routed:
                    self._routed = True
                    self._destination = result.destination
                    if result.show_title:
                        self._title_pending = True
                        self.page = "title"
                        self.stack.setCurrentWidget(self.title_screen)
                        if self._title_pending and not self._closing:
                            self.title_screen.enter.setFocus()
                    else:
                        self._route()
        finally:
            self._driving = False

    @_action
    def continue_title(self):
        if (not self._title_pending or self._closing or self.close.is_closing
                or self.stack.currentWidget() is not self.title_screen):
            return
        self._title_pending = False
        self._route()

    def _route(self):
        if self._closing:
            return
        generation = self._generation
        self.window.menuBar().setEnabled(True)
        if not self._closing and generation == self._generation:
            self.window.menuBar().show()
        if self._closing or generation != self._generation:
            return
        if self._destination is StartupDestination.CHARACTER_SELECTION:
            self.character_selection()
        else:
            self.home()
            if (not self._closing and self._generation == generation + 1 and self.page == "home"
                    and self._destination is not StartupDestination.HOME):
                self.panel.detail.setText("会話の保存・復元は無効です。前回のチャットを開くには、次回 --persistent で起動してください。")

    def _can_navigate(self):
        # Existing legacy mode has no saved Conversation. Do not hide an active
        # interaction/editor on the new home/selection pages.
        if (self._closing or self.close.is_closing or not self._routed
                or self._title_pending or self.settings is None):
            return False
        if self.page == "chat" and (self.window.message_input.text()
                or not self.window.chat_quiescent
                or self.window.speech_pipeline.live_interaction_count
                or self.window.speech_pipeline.has_pending_cancellations
                or not self.window.audio_playback_queue.is_quiescent()
                or not self.window._audio_player.is_quiescent()):
            self.window.statusBar().showMessage("入力・応答・音声を保持しています。会話を終えてから画面を切り替えてください。")
            return False
        return True

    def _present(self, page, title, detail, actions):
        if not self._can_navigate():
            return
        self._generation += 1
        generation = self._generation
        self.page = page
        self.panel.present(title, detail, actions)
        if not self._closing and generation == self._generation:
            self.stack.setCurrentWidget(self.panel)

    @_action
    def home(self):
        self._present("home", "Puella Partner", "キャラクターを選ぶと会話を始められます。",
                      [("キャラクターを選択", self.character_selection), ("アプリ設定", self.show_settings)])

    @_action
    def character_selection(self):
        self._present("characters", "キャラクター選択", "会話の保存・復元は無効です。",
                      [(f"{p.display_name} — テキストのみ", lambda _checked=False, p=p: self.select_character(p))
                       for p in self.window.character_profiles] + [("ホーム", self.home)])

    @_action
    def select_character(self, profile, *, text_only=True):
        if (self._closing or self.close.is_closing or self._title_pending or not self._routed
                or self.settings is None or not any(p is profile for p in self.window.character_profiles)):
            return
        selected = replace(profile, voice=None, voice_profile_id=None, character_lora=None) if text_only else profile
        generation = self._generation
        try:
            plan = self.sessions.resolve_activation(selected)
        except Exception:
            self.window.statusBar().showMessage("キャラクターを準備できませんでした。")
            return
        if self._closing or self.close.is_closing or generation != self._generation:
            return
        self._generation += 1
        generation = self._generation
        self.page = "chat"
        self.stack.setCurrentWidget(self.chat_page)
        if not self._closing and generation == self._generation:
            self.orchestrator.reactivate(plan)

    @_action
    def show_settings(self):
        if not self._closing and self._routed and not self._title_pending and self.settings is not None and not self._jobs:
            self._submit("preferences_load")

    @_action
    def set_preferences(self, show_title, destination):
        if not self._closing and self.settings is not None and not self._jobs:
            self._submit("preferences", show_title, destination)
        else:
            self.settings_dialog.completed(False)

    @_action
    def begin_shutdown(self):
        self._closing = True
        self._generation += 1
        self._title_pending = False
        self.title_screen.setEnabled(False)
        self.settings_dialog.hide()
        self.settings_dialog.setEnabled(False)
        self.settings_worker.close()
