"""Opt-in永続起動とmain選択のGUI owner。既存binding/activationを再利用する。

新規createは明示操作だけ。設定にIDを先に予約し、COMMIT receiptの後も別openで
検証する。stale操作はreceiptを回収するが表示/実行を復活させない。
"""

from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from functools import wraps
from threading import get_ident
from time import time_ns
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QMenu, QStackedWidget
from shiboken6 import isValid

from app.models.conversation import ConversationId, ConversationState
from app.models.character_profile import CharacterProfile
from app.models.conversation_binding import ConversationHistoryRead
from app.models.conversation_create import (AttemptDurability, CreateConversationCommand,
    CreateEvidence, CreateInterpretation, CreateReceipt, ObservedState)
from app.services.character_activation_coordinator import ActivationAttempt
from app.services.conversation_binding import ConversationLoad, ConversationLoadState, ConversationSelection
from app.services.conversation_store import StoragePhase
from app.services.user_settings import ConversationRef, SettingsWorker, StartupDestination
from app.widgets.startup_panel import StartupPanel


DESTINATIONS = {
    StartupDestination.HOME: "ホーム画面",
    StartupDestination.LAST_CHARACTER_MAIN: "前回キャラクターのメインチャット",
    StartupDestination.LAST_CONVERSATION: "前回開いたConversation",
    StartupDestination.CHARACTER_SELECTION: "キャラクター選択画面",
}


@dataclass(eq=False)
class _Navigation:
    profile: CharacterProfile
    text_only: bool
    ref: ConversationRef | None = None
    activation: ActivationAttempt | None = None
    load: ConversationLoad | None = None
    selection: ConversationSelection | None = None
    stage: str = "character"
    history: ConversationHistoryRead | None = None
    recovery_view: bool = False
    checkpoint: object = field(default=None, repr=False)
    previous: object = field(default=None, repr=False)


@dataclass(eq=False)
class _Job:
    kind: str
    navigation: _Navigation | None
    future: Future | None = None
    command: CreateConversationCommand | None = None
    submission: object = None
    receipt: CreateReceipt | None = None


@dataclass(frozen=True)
class _ResumeTarget:
    """Presentation-only exact target; never a saved selection/authority."""
    profile: CharacterProfile
    text_only: bool
    ref: ConversationRef


def _action(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        self._thread()
        self.callback_frames += 1
        try:
            self.reconcile_navigation()
            return method(self, *args, **kwargs)
        finally:
            try:
                self._finish_action()
            finally:
                self.callback_frames -= 1
    return run


class PersistentStartup(QObject):
    def __init__(self, window, close, sessions, orchestrator, profiles, *, settings_path=None, starting=None):
        super().__init__(window)
        self.window, self.close = window, close
        self.sessions, self.orchestrator = sessions, orchestrator
        self.store = window.conversation_binding.store
        self.profiles = {profile.character_id: profile for profile in profiles}
        self.settings_worker = SettingsWorker(ini_path=settings_path, store=self.store)
        window.persistence_product.shutdown.register_storage_close_guard(
            self.store, lambda: self.settings_worker.physically_closed)
        self.settings = None
        self._thread_id = get_ident()
        self._start = starting
        self._settings_started = False
        self._start_result = None
        self._jobs = []
        self._unowned_receipts = []
        self._navigation = None
        self._ready = False
        self._closing = False
        self._routed = False
        self._driving = False
        self.callback_frames = 0
        self._notifying = False
        self._reconciling = False
        self._resume_target = None
        self._recovery_target = None
        self.page = "preparing"
        self.error = None
        self.stack = QStackedWidget(window)
        self.chat_page = window.takeCentralWidget()
        self.panel = StartupPanel(self.stack)
        self.stack.addWidget(self.panel)
        self.stack.addWidget(self.chat_page)
        window.setCentralWidget(self.stack)
        window.persistent_startup = self
        window.product_composition._selection_action.setText("別のConversationを開く…")
        window.chat_panel.older_history_requested.connect(self.load_older_history)
        self._install_menu()
        window.activation_coordinator.register_shutdown_admission_closer(self.begin_shutdown)
        self._timer = QTimer(self)
        self._timer.setInterval(25)
        self._timer.timeout.connect(self.advance)
        self._present("起動準備中", "Storageとアプリ設定を確認しています。")
        self._timer.start()

    def _thread(self):
        if get_ident() != self._thread_id:
            raise RuntimeError("startup requires the Qt owner thread")

    def _install_menu(self):
        menu = QMenu("画面", self.window)
        self.window.menuBar().addMenu(menu)
        menu.addAction("ホーム").triggered.connect(self.home)
        menu.addAction("キャラクター選択").triggered.connect(self.character_selection)
        self._resume_action = menu.addAction("保持した入力の会話を開き直す")
        self._resume_action.setEnabled(False)
        self._resume_action.triggered.connect(self.resume_conversation)
        self._create_action = menu.addAction("メインチャットを作成")
        self._create_action.setEnabled(False)
        self._create_action.triggered.connect(lambda _checked=False: self.create_main())
        destinations = QMenu("起動先", self.window)
        menu.addMenu(destinations)
        self._destination_actions = {}
        for value, label in DESTINATIONS.items():
            action = destinations.addAction(label)
            action.setCheckable(True)
            self._destination_actions[value] = action
            action.triggered.connect(
                lambda _checked=False, value=value: self.set_destination(value))

    @_action
    def start(self):
        self._thread()
        if self._closing or self._settings_started:
            return
        if self._start is None:
            self._start = self.store.start()
        self._settings_started = True
        self._settings_job("load")

    @property
    def sending_ready(self):
        nav = self._navigation
        return (self._ready and not self._closing and nav is not None
                and self.store.phase is StoragePhase.READY
                and self.window.chat_activation is nav.activation
                and self.window.activation_coordinator.current is nav.activation
                and self.window.conversation_binding.selection is not None
                and self.window.conversation_binding.selection is getattr(nav, "selection", None))

    @property
    def settled(self):
        return (self._closing and not self._jobs and not self._unowned_receipts
                and not self._driving and not self.callback_frames
                and self.settings_worker.physically_closed)

    def _current(self, nav):
        return not self._closing and self._navigation is nav

    def _finish_action(self):
        """Notification is inside the operation, followed by convergence.

        Nested legitimate navigation/Binding changes win. Reconciliation never
        emits another final notification or repeats the cancelled navigation.
        """
        if not isValid(self.window):
            return
        if not self._notifying:
            self._notifying = True
            try:
                self.window.chat_quiescence_changed.emit()
            finally:
                self._notifying = False
        self.reconcile_navigation()

    @staticmethod
    def _target(nav):
        if nav is not None and nav.ref is not None:
            return _ResumeTarget(nav.profile, nav.text_only, nav.ref)
        return None

    def _remember_source(self, nav):
        # A published proposal is not the previous conversation. In nested
        # clear/navigation, only the Owner's validated selection can replace
        # the last continuation target; an unbound proposal cannot do so.
        selection = self.window.conversation_binding.selection
        if selection is not None:
            character_id = selection.conversation.character_id
            profile = self.profiles.get(character_id)
            activation = self._reusable_activation(character_id)
            if profile is not None:
                mode = activation.plan.is_text_only if activation is not None else (
                    nav.text_only if nav is not None and nav.profile.character_id == character_id else True)
                self._resume_target = _ResumeTarget(profile, mode, ConversationRef(
                    selection.store_id, character_id, selection.conversation.conversation_id))
        elif self._resume_target is None:
            self._resume_target = self._target(nav)

    def reconcile_navigation(self):
        """Project latest owner state into a usable continuation, idempotently.

        The same contract covers rejected preflight, modal cancel/return,
        post-commit notification and async read progress. Old selections are
        never revived. A new Binding is adopted, a clear is independently read
        again, and missing runtime authority requires an explicit exact resume.
        """
        self._thread()
        if self._reconciling or not isValid(self.window):
            return
        self._reconciling = True
        try:
            attention = self.window.persistence_product.ux.snapshot().needs_attention
            if self._closing or self.close.is_closing:
                if attention:
                    self.stack.setCurrentWidget(self.chat_page)
                return
            binding = self.window.conversation_binding
            identity, selection = binding.navigation_identity, binding.selection
            nav = self._navigation
            if identity.load is not None:
                load = identity.load
                if load.state not in (ConversationLoadState.LOADING, ConversationLoadState.READY):
                    if attention or nav is not None and nav.recovery_view:
                        self._show_input_recovery(self._resume_target or self._target(nav))
                    return  # failed reads retain their ordinary error path, never auto retry
                matches = (nav is not None and nav.ref is not None and nav.load is load
                           and nav.ref.character_id == load.character_id
                           and nav.ref.conversation_id == load.conversation_id
                           and nav.activation is self._reusable_activation(load.character_id)
                           and nav.activation is not None)
                if matches:
                    if attention:
                        nav.recovery_view = True
                        self.stack.setCurrentWidget(self.chat_page)
                        if nav.stage == "ready" and selection is nav.selection and self.settings is not None:
                            self._ready = True
                            self.page = "chat"  # confirmed source can continue after an invalid outer action
                        if nav.stage == "render_failed":
                            self._recovery_target = self._target(nav)
                            self._resume_action.setEnabled(True)
                    return  # already owns this read/history/render duty
                profile = self.profiles.get(load.character_id)
                if profile is None:
                    self._show_input_recovery(self._resume_target or self._target(nav))
                    return
                previous = self._target(nav) or self._resume_target
                mode = previous.text_only if previous is not None and previous.ref.character_id == load.character_id else True
                target = _ResumeTarget(profile, mode,
                    ConversationRef(self.store.store_id, load.character_id, load.conversation_id))
                activation = self._reusable_activation(load.character_id)
                if activation is not None:
                    target = replace(target, text_only=activation.plan.is_text_only)
                    restored = _Navigation(profile, target.text_only, target.ref, activation,
                        load=load, selection=selection, stage="history" if selection is not None else "opening",
                        recovery_view=True)
                    self._navigation = restored
                    if selection is not None:
                        self._resume_target = target
                    self._recovery_target = None
                    self._resume_action.setEnabled(False)
                    self._ready = False
                    self.page = "conversation_loading"
                    self.stack.setCurrentWidget(self.chat_page)
                    if selection is not None and self._current(restored):
                        self._read_job("history", restored, lambda: self.store.read_product_history(
                            target.ref.conversation_id, character_id=target.ref.character_id))
                    return
            else:
                # Accepted character/create work can complete with raw input
                # present. It is not an invalidated old Conversation selection.
                if nav is not None and nav.stage in (
                        "character", "catalogue", "missing_main", "reserving_main", "creating"):
                    if attention:
                        nav.recovery_view = True
                        self.stack.setCurrentWidget(self.chat_page)
                    return
                if not attention and (nav is None or nav.ref is None
                                      or nav.stage in ("failed", "render_failed")):
                    return  # normal HOME, missing-main/inspection and error contracts
                target = self._target(nav) or self._resume_target
                activation = self._reusable_activation(target.ref.character_id) if target is not None else None
                if (target is not None and activation is not None and self.store.phase is StoragePhase.READY
                        and self.settings is not None):
                    restored = _Navigation(target.profile, activation.plan.is_text_only,
                        target.ref, activation, recovery_view=True)
                    self._navigation, self._resume_target = restored, target
                    self._recovery_target = None
                    self._resume_action.setEnabled(False)
                    self._ready = False
                    self.stack.setCurrentWidget(self.chat_page)
                    self._open(restored)  # fresh metadata validation, never old authority
                    return
            # Exact target retained without runtime authority. Keep editor
            # accessible; only the user's explicit resume can reactivate it.
            self._show_input_recovery(target)
        finally:
            self._reconciling = False

    def _show_input_recovery(self, target):
        self._ready = False
        if target != self._recovery_target:
            self._recovery_target = target
            if target is not None:
                self._navigation = _Navigation(target.profile, target.text_only, target.ref,
                    stage="input_recovery", recovery_view=True)
        self.page = "input_recovery"
        self.stack.setCurrentWidget(self.chat_page)
        self._resume_action.setEnabled(target is not None and self.settings is not None
                                       and self.store.phase is StoragePhase.READY)
        self.window.statusBar().showMessage(
            ("入力を保持しています。復帰先: " + target.profile.display_name + " / "
             + target.ref.conversation_id.value + "。「画面 → 保持した入力の会話を開き直す」を選んでください。")
            if target is not None else "入力を保持しています。送信できるConversationを確認できません。")
        self.window._refresh_chat_panel_state()

    @_action
    def resume_conversation(self):
        """Explicit same-target recovery; no navigation/discard permission."""
        target, original = self._recovery_target, self._navigation
        if (target is None or self._closing or self.close.is_closing
                or self.store.phase is not StoragePhase.READY or self.settings is None):
            return
        if (target.ref.store_id != self.store.store_id
                or self.profiles.get(target.ref.character_id) is not target.profile):
            return
        activation = self._reusable_activation(target.ref.character_id)
        plan = None
        if activation is None:
            profile = replace(target.profile, voice=None, voice_profile_id=None, character_lora=None) if target.text_only else target.profile
            try:
                plan = self.sessions.resolve_activation(profile)
            except Exception:
                self.window.statusBar().showMessage("会話の設定を解決できません。入力は保持しています。")
                return
        if self._navigation is not original or self._recovery_target is not target:
            return
        nav = _Navigation(target.profile, target.text_only, target.ref, activation, recovery_view=True)
        self._navigation = nav
        self._recovery_target = None  # duplicate/reentrant resume joins this preparation
        self._resume_action.setEnabled(False)
        cleared = self._suspend()
        if (not self._current(nav) or self.close.is_closing
                or self.window.conversation_binding.navigation_identity != cleared):
            return
        if activation is not None:
            if self._reusable_activation(target.ref.character_id) is activation:
                self._open(nav)
            else:
                nav.stage = "failed"
            return
        try:
            result = self.orchestrator.reactivate(plan)
        except Exception:
            if self._current(nav):
                nav.stage = "failed"
            return  # existing owners retain any accepted activation/cleanup
        if self._current(nav):
            nav.activation = result.attempt

    def _present(self, title, detail, actions=()):
        if self._closing:
            return
        self.panel.present(title, detail, actions)
        nav = self._navigation
        if nav is not None and nav.recovery_view:
            self.stack.setCurrentWidget(self.chat_page)
            self.window.statusBar().showMessage(detail)
        else:
            self.stack.setCurrentWidget(self.panel)
        self.window._refresh_chat_panel_state()

    def _suspend(self):
        self._ready = False
        cleared = self.window.clear_conversation()
        self.window._refresh_chat_panel_state()
        return cleared

    def _transition(self, checkpoint, nav):
        ux = self.window.persistence_product.ux
        if not ux.navigation_current(checkpoint):
            return None
        original = self._navigation
        self._remember_source(original)
        if nav is not None:
            nav.checkpoint, nav.previous = checkpoint, original
        self._navigation = nav  # publish before callback-capable clear
        cleared = self._suspend()
        if not self._current(nav):
            return None  # newer navigation/shutdown owns the view
        checkpoint = replace(checkpoint, binding_identity=cleared)
        if not ux.navigation_current(checkpoint, after_clear=True):
            self._cancel_navigation(nav, original)
            return None
        if nav is not None:
            nav.checkpoint = checkpoint
        return checkpoint

    def _cancel_navigation(self, cancelled, original):
        # A later legitimate navigation is never replaced by the old source.
        if self._navigation is cancelled:
            self._resume_target = self._resume_target or self._target(original)
            self._navigation = original
        self.reconcile_navigation()

    @_action
    def home(self):
        if self._closing:
            return
        ux = self.window.persistence_product.ux
        checkpoint = ux.navigation_checkpoint()
        if checkpoint is None:
            return
        original = self._navigation
        checkpoint = self._transition(checkpoint, None)
        if checkpoint is None:
            return
        self.page = "home"
        self._present("Puella Partner", "キャラクターのメインチャットを作成・再開できます。",
                      [("キャラクターを選択", self.character_selection)])
        if self._current(None) and not ux.navigation_current(checkpoint, after_clear=True):
            self._cancel_navigation(None, original)

    @_action
    def character_selection(self):
        if self._closing:
            return
        ux = self.window.persistence_product.ux
        checkpoint = ux.navigation_checkpoint()
        if checkpoint is None:
            return
        original = self._navigation
        checkpoint = self._transition(checkpoint, None)
        if checkpoint is None:
            return
        self.page = "characters"
        actions = [(f"{profile.display_name} — テキストのみ",
                    lambda _checked=False, profile=profile: self.select_character(profile, text_only=True))
                   for profile in self.profiles.values()]
        for profile in self.profiles.values():
            if profile.voice_profile_id is not None or (profile.voice is not None and profile.voice.enabled):
                actions.append((f"{profile.display_name} — 音声",
                    lambda _checked=False, profile=profile: self.select_character(profile, text_only=False)))
        detail = "通常の選択はメインチャットを開きます。"
        if self.window.character_profile_errors:
            detail += "\n" + "\n".join(self.window.character_profile_errors)
        self._present("キャラクター選択", detail, actions)
        if self._current(None) and not ux.navigation_current(checkpoint, after_clear=True):
            self._cancel_navigation(None, original)

    def _fail(self, message, *, retry=None):
        self._ready = False
        self.error = message
        self.page = "error"
        actions = [("キャラクター選択に戻る", self.character_selection)]
        if retry is not None:
            actions.insert(0, ("再試行", retry))
        actions.append(("安全に終了", self.window.request_safe_close))
        self._present("開けませんでした", message + "\n入力は保持されています。", actions)

    def _settings_job(self, kind, nav=None, *args):
        job = _Job(kind, nav)
        self._jobs.append(job)
        try:
            job.future = self.settings_worker.submit(kind, *args)
        except Exception:
            self._jobs.remove(job)
            self._fail("設定処理を開始できませんでした。")
        return job

    @_action
    def set_destination(self, value):
        if (not self._closing and self.settings is not None and not self._jobs
                and self.store.phase is StoragePhase.READY):
            self._settings_job("destination", None, value)

    @_action
    def select_character(self, profile, *, text_only=True, ref=None):
        self._thread()
        if self._closing:
            return
        ux = self.window.persistence_product.ux
        checkpoint = ux.navigation_checkpoint()
        if checkpoint is None:
            return
        if (self.settings is None or self.store.phase is not StoragePhase.READY
                or self.profiles.get(profile.character_id) is not profile):
            self._fail("Storageまたは設定が利用できません。終了して再起動で再試行してください。")
            return
        if ref is not None and (type(ref) is not ConversationRef or ref.store_id != self.store.store_id
                                or ref.character_id != profile.character_id):
            self._fail("Conversationの参照と選択したキャラクターまたはStorageが一致しません。")
            return
        reusable = self._reusable_activation(profile.character_id)
        if ref is not None and reusable is not None and reusable.plan.is_text_only == text_only:
            self._navigate_conversation(profile, ref, reusable, checkpoint=checkpoint)
            return
        selected = replace(profile, voice=None, voice_profile_id=None, character_lora=None) if text_only else profile
        try:
            plan = self.sessions.resolve_activation(selected)
        except Exception:
            if ux.navigation_current(checkpoint):
                self._fail("キャラクター設定を解決できませんでした。")
            return
        if not ux.navigation_current(checkpoint):
            return
        nav = _Navigation(profile, text_only, ref or self.settings.main_for(self.store.store_id, profile.character_id))
        original = self._navigation
        checkpoint = self._transition(checkpoint, nav)
        if checkpoint is None:
            return
        self.page = "character_loading"
        self._present("キャラクター準備中", profile.display_name)
        try:
            if not self._current(nav):
                return
            if not ux.navigation_current(checkpoint, after_clear=True):
                self._cancel_navigation(nav, original)
                return
            result = self.orchestrator.reactivate(plan)
            nav.activation = result.attempt
            # Accepted activation/create completion is an owned operation,
            # not another user navigation preflight at every async callback.
            nav.checkpoint = None
            if nav.activation is None and self._current(nav):
                self._fail("キャラクターを準備できませんでした。",
                           retry=lambda: self.select_character(profile, text_only=text_only, ref=nav.ref))
        except Exception:
            if self._current(nav):
                self._fail("キャラクター設定を解決できませんでした。",
                           retry=lambda: self.select_character(profile, text_only=text_only, ref=nav.ref))

    @_action
    def open_saved(self, ref):
        """Explicit secondary route. Never designates an existing row as main."""
        if self._closing:
            return
        ux = self.window.persistence_product.ux
        checkpoint = ux.navigation_checkpoint()
        if checkpoint is None:
            return
        profile = self.profiles.get(ref.character_id)
        activation = self._reusable_activation(ref.character_id)
        if profile is None or ref.store_id != self.store.store_id:
            self._fail("保存されたConversationのキャラクターまたはStorageが一致しません。")
        elif self.store.phase is not StoragePhase.READY or self.settings is None:
            self._fail("Storageまたは設定が利用できません。終了して再起動で再試行してください。")
        elif activation is not None:
            self._navigate_conversation(profile, ref, activation, checkpoint=checkpoint)
        else:
            self.select_character(profile, ref=ref)

    def _navigate_conversation(self, profile, ref, activation, *, checkpoint=None):
        nav = _Navigation(profile, activation.plan.is_text_only, ref, activation)
        if checkpoint is not None:
            if not self._transition(checkpoint, nav):
                return
        else:
            self._navigation = nav
            self._suspend()  # explicit lower-level fence/cleanup probes
        if not self._current(nav):
            return
        if self._reusable_activation(ref.character_id) is not activation:
            self.select_character(profile, text_only=nav.text_only, ref=ref)
        else:
            self._open(nav)

    def _reusable_activation(self, character_id):
        activation = self.window.chat_activation
        if (not self._closing and activation is not None
                and self.window.activation_coordinator.current is activation
                and activation.plan.character_id == character_id
                and activation.has_authority and activation.admits_new_work
                and self.window.accepts_new_interactions):
            return activation
        return None

    def _read_job(self, kind, nav, read):
        job = _Job(kind, nav)
        self._jobs.append(job)
        try:
            job.future = read()
        except Exception:
            self._jobs.remove(job)
            if self._current(nav):
                self._fail("Conversationを読み込めませんでした。",
                    retry=lambda: self.select_character(nav.profile, text_only=nav.text_only, ref=nav.ref))

    @_action
    def create_main(self, nav=None):
        nav = nav or self._navigation
        if not self._current(nav) or nav is None or nav.stage != "missing_main":
            return
        nav.stage = "reserving_main"  # double click/reentry cannot reserve twice
        nav.ref = ConversationRef(self.store.store_id, nav.profile.character_id, ConversationId(uuid4().hex))
        command = CreateConversationCommand(nav.ref.store_id, nav.ref.conversation_id,
                                             nav.ref.character_id, time_ns() // 1000)
        job = self._settings_job("reserve_main", nav, nav.ref)
        job.command = command
        if job.future is None:
            nav.stage = "failed"
            return
        self.page = "creating"
        self._present("メインチャット作成中", "保存先の予約を確認しています。")

    def _create(self, job):
        nav = job.navigation
        if self._closing:
            return  # shutdown does not grant new write admission
        create = _Job("create", nav, command=job.command)
        self._jobs.append(create)  # ownership before fallible storage submission
        nav.stage = "creating"
        try:
            create.submission = self.store.create_conversation(create.command)
            create.future = create.submission.future
        except Exception:
            # A lost return does not authorize another create. Collect the
            # dedicated store's retained exact result through the canonical API.
            pass

    def _open(self, nav):
        if not self._current(nav):
            return
        nav.stage = "opening"
        self.page = "conversation_loading"
        if nav.recovery_view:
            self.stack.setCurrentWidget(self.chat_page)
        else:
            self._present("Conversation読込中", "保存された会話を確認しています。")
        if not self._current(nav):
            return
        if (nav.checkpoint is not None and not self.window.persistence_product.ux.navigation_current(
                nav.checkpoint, after_clear=True, activation=nav.activation)):
            self._cancel_navigation(nav, nav.previous)
            return
        try:
            nav.load = self.window.open_conversation(nav.ref.conversation_id,
                                                     character_id=nav.ref.character_id)
        except Exception:
            if self._current(nav):
                self._fail("Conversationを開けませんでした。",
                    retry=lambda: self.select_character(nav.profile, text_only=nav.text_only, ref=nav.ref))

    def _route_startup(self):
        destination = self.settings.destination
        if destination is StartupDestination.HOME:
            self.home()
        elif destination is StartupDestination.CHARACTER_SELECTION:
            self.character_selection()
        elif destination is StartupDestination.LAST_CONVERSATION:
            ref = self.settings.last_conversation
            if ref is None:
                self.character_selection()
            else:
                self.open_saved(ref)
        else:
            profile = self.profiles.get(self.settings.last_character_id)
            if profile is None:
                self.character_selection()
            else:
                self.select_character(profile)

    def _complete(self, job, result):
        nav = job.navigation
        if job.kind in ("load", "reserve_main", "remember", "destination"):
            self.settings = result
            if job.kind == "destination" and not self._closing:
                self.window.statusBar().showMessage("起動先を保存しました: " + DESTINATIONS[result.destination])
        if job.kind == "reserve_main" and not self._closing:
            # Explicit create remains an owned historical operation even after
            # a newer navigation. Only its presentation requires currentness.
            self._create(job)
            return
        if not self._current(nav):
            return
        if job.kind == "create":
            command = job.command
            valid = (type(result) is CreateReceipt and result.expected_store_id == command.expected_store_id
                and result.actual_store_id == command.expected_store_id
                and result.owner_session_id == self.store.owner_session_id
                and result.conversation_id == command.conversation_id
                and result.character_id == command.character_id and result.created_at_us == command.created_at_us
                and result.logical_identity == command.logical_identity
                and (job.submission is None or result.attempt_id == job.submission.attempt_id)
                and result.attempt_durability is AttemptDurability.COMMITTED
                and result.interpretation in (CreateInterpretation.NEW_COMMIT, CreateInterpretation.EXACT_PRIOR_COMMIT)
                and result.create_evidence is CreateEvidence.CONFIRMED and result.observed_state is ObservedState.LIVE)
            if valid:
                self._open(nav)
            else:
                self._fail("メインチャットの作成を確認できません。IDを保持し、追加作成は停止しました。",
                           retry=lambda: self.select_character(nav.profile, text_only=nav.text_only))
        elif job.kind == "catalogue":
            if result:
                nav.stage = "unresolved_main"
                self._fail("既存Conversationがありますが、メインの対応情報がありません。自動選定・追加作成は行いません。")
            else:
                nav.stage = "missing_main"
                self.page = "create_main"
                self._present("メインチャット未作成", f"{nav.profile.display_name}のメインチャットを作成してください。",
                    [("メインチャットを作成", lambda: self.create_main(nav)),
                     ("キャラクター選択に戻る", self.character_selection)])
        elif job.kind in ("history", "history_older"):
            selection = self.window.conversation_binding.selection
            if (type(result) is not ConversationHistoryRead or selection is not nav.selection
                    or result.metadata.store_id != selection.store_id
                    or result.metadata.owner_session_id != selection.owner_session_id
                    or result.metadata.conversation != selection.conversation):
                raise ValueError("history identity mismatch")
            nav.history = result
            nav.stage = "rendering"
        elif job.kind == "remember":
            self._resume_target = self._target(nav)
            nav.previous = None
            nav.checkpoint = None
            nav.stage = "ready"
            self._ready = True
            self.page = "chat"
            self.stack.setCurrentWidget(self.chat_page)
            role = ("メインチャット" if self.settings.main_for(nav.ref.store_id, nav.ref.character_id) == nav.ref
                    else "サブConversation")
            self.window.setWindowTitle(f"Puella Partner — {nav.profile.display_name} — {role}")
            self.window.statusBar().showMessage(f"{role}: {nav.ref.conversation_id.value} | 起動先: "
                                               + DESTINATIONS[self.settings.destination])

    def advance(self):
        self._thread()
        if self._driving:
            return
        self._driving = True
        self.callback_frames += 1
        try:
            self.reconcile_navigation()
            if self._start is not None and self._start_result is None and Future.done(self._start):
                self._start_result = Future.result(self._start)
                if not self._start_result.ready or self.store.phase is not StoragePhase.READY:
                    self._fail("永続Storageを起動できません。" + self._start_result.admission.value
                               + "。データを変更せず、終了して再起動で再試行してください。")
                location = self.store.storage_location
                self.panel.location.setText("会話の保存先: " + (str(location) if location else "取得できません"))
            for job in tuple(self._jobs):
                if job.kind == "create":
                    try:
                        if job.receipt is None and job.future is not None and Future.done(job.future):
                            job.receipt = job.future.result()  # C1B receipt handoff
                        if job.receipt is None:
                            for attempt_id in self.store.pending_create_results():
                                receipt = self.store.collect_create_result(attempt_id)
                                recipient = next((pending for pending in self._jobs
                                    if pending.kind == "create" and pending.command.logical_identity == receipt.logical_identity), None)
                                if recipient is None:
                                    self._unowned_receipts.append(receipt)
                                else:
                                    recipient.receipt = receipt
                        result = job.receipt
                    except Exception:
                        self._fail("メイン作成の結果を回収できません。IDと責任を保持しています。")
                        continue
                    if result is None:
                        continue
                else:
                    if job.future is None or not Future.done(job.future):
                        continue
                    try:
                        result = Future.result(job.future)
                    except Exception:
                        self._jobs.remove(job)
                        if job.navigation is None or self._current(job.navigation):
                            self._fail("設定またはConversationの読込・保存に失敗しました。",
                                       retry=self.retry)
                        continue
                self._jobs.remove(job)
                try:
                    self._complete(job, result)
                except Exception:
                    self._fail("Conversationの検証または表示に失敗しました。", retry=self.retry)
            if self._closing:
                return
            if self.settings_worker.waiting_for_lock:
                self.window.statusBar().showMessage("設定の排他待機中です。画面操作と安全な終了は利用できます。")
            if (not self._routed and self._start_result is not None and self._start_result.ready
                    and self.settings is not None):
                self._routed = True
                self._route_startup()
            nav = self._navigation
            if nav is not None and self._current(nav):
                if nav.stage == "character" and nav.activation is not None:
                    if self.window.chat_activation is nav.activation:
                        if nav.ref is not None:
                            self._open(nav)
                        else:
                            nav.stage = "catalogue"
                            self._read_job("catalogue", nav,
                                lambda: self.store.read_product_conversations(nav.profile.character_id))
                    elif not nav.activation.has_authority:
                        nav.stage = "failed"
                        self._fail("キャラクターの準備に失敗しました。", retry=self.retry)
                elif nav.stage == "opening" and nav.load is not None:
                    if nav.load.state is ConversationLoadState.READY:
                        nav.selection = self.window.conversation_binding.selection
                        nav.stage = "history"
                        self._read_job("history", nav, lambda: self.store.read_product_history(
                            nav.ref.conversation_id, character_id=nav.ref.character_id))
                    elif nav.load.state is not ConversationLoadState.LOADING:
                        nav.stage = "failed"
                        self._fail("指定したConversationは存在しないか、無効です。" + nav.load.state.value,
                                   retry=self.retry)
                elif nav.stage == "rendering":
                    try:
                        rendered = self.window.chat_panel.apply_saved_history(nav.selection, nav.history, nav.profile.display_name)
                    except Exception:
                        rendered = False
                        if self._current(nav):
                            nav.stage = "render_failed"
                            self._fail("保存履歴を表示できませんでした。", retry=lambda: self.retry_history(nav))
                    if rendered:
                        if self._current(nav):
                            nav.stage = "remembering"
                            self._settings_job("remember", nav, nav.ref)
            if self.store.phase not in (StoragePhase.READY, StoragePhase.NOT_STARTED, StoragePhase.STARTING):
                self._ready = False
                if self._start_result is not None and self._start_result.ready and self.page != "error":
                    self._fail("Storageの利用が停止しました。保存責任を保持し、送信を停止しています。")
        finally:
            try:
                if isValid(self.window):
                    for value, action in self._destination_actions.items():
                        action.setEnabled(not self._closing and self.settings is not None and not self._jobs
                                          and self.store.phase is StoragePhase.READY)
                        action.setChecked(self.settings is not None and self.settings.destination is value)
                    nav = self._navigation
                    self._create_action.setEnabled(not self._closing and nav is not None
                                                   and nav.stage == "missing_main")
                    self.window._refresh_chat_panel_state()
                    self._finish_action()
            finally:
                self.callback_frames -= 1
                self._driving = False

    @_action
    def retry(self):
        if self._closing:
            return
        if self.settings is None:
            self._settings_job("load")
        elif self._navigation is not None:
            nav = self._navigation
            self.select_character(nav.profile, text_only=nav.text_only, ref=nav.ref)
        else:
            self.character_selection()

    @_action
    def retry_history(self, nav):
        if (self._current(nav) and nav.stage == "render_failed"
                and self.window.conversation_binding.selection is nav.selection
                and self.window.chat_activation is nav.activation):
            nav.stage = "rendering"
            self._present("Conversation読込中", "保存履歴の表示を再試行しています。")

    @_action
    def begin_shutdown(self):
        self._thread()
        if not self._closing:
            self._closing = True
            self._ready = False
            self._resume_action.setEnabled(False)
            self._create_action.setEnabled(False)
            self.settings_worker.close()  # queued writes retain their exact custody
            for button in self.panel.buttons:
                button.setEnabled(False)

    @_action
    def load_older_history(self):
        nav = self._navigation
        if not self.sending_ready or nav.stage != "ready" or not nav.history.has_older:
            return
        self._ready = False
        nav.stage = "history_older"
        self._read_job("history_older", nav, lambda: self.store.read_product_history(
            nav.ref.conversation_id, character_id=nav.ref.character_id,
            before_turn_seq=nav.history.turns[0].turn.turn_seq))
        self.window._refresh_chat_panel_state()

    def detach(self):
        if not self.settled:
            raise RuntimeError("startup ownership remains")
        self._timer.stop()
