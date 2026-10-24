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

from app.models.conversation import Conversation, ConversationId, ConversationState
from app.models.character_profile import CharacterProfile
from app.models.conversation_binding import (ConversationHistoryRead, ConversationRead,
                                             ConversationListRead, ConversationSummary)
from app.models.conversation_create import (AttemptDurability, CreateConversationCommand,
    CreateEvidence, CreateInterpretation, CreateReceipt, ObservedState)
from app.models.conversation_rename import RenameResult
from app.services.character_activation_coordinator import ActivationAttempt
from app.services.conversation_binding import ConversationLoad, ConversationLoadState, ConversationSelection
from app.services.conversation_store import StoragePhase
from app.services.user_settings import ConversationRef, SettingsWorker, StartupDestination
from app.widgets.startup_panel import StartupPanel
from app.widgets.conversation_list import ConversationListDialog
from app.widgets.startup_settings import DESTINATIONS, StartupSettingsDialog, TitleScreen


# A failed continuation retains its operation, not a new navigation permit.
_FAILURE_STAGES = {"history": "read_failed", "history_older": "read_failed",
                   "render": "render_failed", "remember": "settings_failed"}
_WAIT_JOBS = {"catalogue": "catalogue", "reserving_main": "reserve_main",
              "creating": "create", "history": "history", "history_older": "history_older",
              "remembering": "remember"}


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
    binding: object = field(default=None, repr=False)
    recovery: str | None = None


@dataclass(eq=False)
class _Job:
    kind: str
    navigation: _Navigation | None
    future: Future | None = None
    command: CreateConversationCommand | None = None
    submission: object = None
    receipt: CreateReceipt | None = None
    catalogue: object = None
    rename_result: RenameResult | None = None
    view_revision: int | None = None


@dataclass(frozen=True)
class _ResumeTarget:
    """Presentation-only exact target; never a saved selection/authority."""
    profile: CharacterProfile
    text_only: bool
    ref: ConversationRef


@dataclass(frozen=True)
class _Effect:
    generation: int
    navigation: _Navigation | None
    binding: object


@dataclass(eq=False)
class _Catalogue:
    effect: _Effect
    activation: ActivationAttempt
    result: ConversationListRead | None = None


@dataclass(frozen=True)
class _ViewConfirmation:
    effect: _Effect
    selection: ConversationSelection
    activation: ActivationAttempt
    history: ConversationHistoryRead
    view_revision: int


@dataclass(frozen=True)
class _NavigationPlan:
    """Decision only; execution never uses an unvalidated old observation."""
    effect: _Effect
    kind: str
    target: _ResumeTarget | None = None
    activation: ActivationAttempt | None = None
    selection: ConversationSelection | None = None


@dataclass(eq=False)
class _RecoveryEntry:
    effect: _Effect = field(repr=False)
    view_revision: int
    store: object
    owner_session_id: str
    settings_worker: object
    epoch: tuple
    certificate: str | None
    record: object = field(default=None, repr=False)
    result: object = field(default=None, repr=False)
    verification: object = field(default=None, repr=False)
    verified: bool = False
    accepted: bool = False
    transition: str = "pending"  # pending -> title / dispatched -> complete
    entering: bool = False  # synchronous delivery frame, never an ack

    @property
    def completed(self):
        return self.transition == "complete"


def _action(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        self._thread()
        if (method.__name__ not in {"advance", "begin_shutdown"}
                and getattr(getattr(self.window, "character_editing", None), "active", False)):
            return
        if getattr(self, "_entry_pending", False) and method.__name__ not in {
                "start", "continue_title", "begin_shutdown", "retry", "resume_conversation",
                "reenter_after_recovery", "open_recovered"}:
            return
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
        window.product_composition.startup = self
        self.window, self.close = window, close
        self.sessions, self.orchestrator = sessions, orchestrator
        self.store = window.conversation_binding.store
        self.profiles = {profile.character_id: profile for profile in profiles}
        # Retain the exact worker and close guard before its fallible launch.
        # A launch failure must leave a complete GUI/AppClose graph available.
        self.settings_worker = window.persistence_product.prepare_settings_worker(self.store, settings_path)
        self.settings = None
        self._thread_id = get_ident()
        self._start = starting
        self._settings_started = False
        self._start_result = None
        self._jobs = []
        self._unowned_receipts = []
        self._generation = 0
        self._nav = None
        self._view_revision = 0
        self._view_confirmation = None
        self._effect_depth = 0
        self._ready = False
        self._closing = False
        self._routed = False
        self._entry_pending = True
        self._title_pending = False
        self._title_confirmation = None
        self._startup_destination = None
        self._recovery_entry = None
        self._driving = False
        self.callback_frames = 0
        self._notifying = False
        self._reconciling = False
        self._resume_target = None
        self._recovery_target = None
        self._catalogue = None
        self.conversation_list = ConversationListDialog(window)
        self.conversation_list.refresh_requested.connect(self.show_conversations)
        self.conversation_list.conversation_requested.connect(self._select_list_row)
        self.conversation_list.create_requested.connect(self._create_list_sub)
        self.conversation_list.rename_requested.connect(self.rename_listed_conversation)
        self.page = "preparing"
        self.error = None
        self.stack = QStackedWidget(window)
        self.chat_page = window.takeCentralWidget()
        self.panel = StartupPanel(self.stack)
        self.stack.addWidget(self.panel)
        self.stack.addWidget(self.chat_page)
        self.title_screen = TitleScreen(self.stack)
        self.stack.addWidget(self.title_screen)
        self.title_screen.continued.connect(self.continue_title)
        self.settings_dialog = StartupSettingsDialog(window)
        self.settings_dialog.save_requested.connect(self.set_preferences)
        self.stack.currentChanged.connect(self._view_changed)
        window.setCentralWidget(self.stack)
        window.persistent_startup = self
        window.product_composition._selection_action.setText("Conversation IDで開く…")
        window.chat_panel.older_history_requested.connect(self.load_older_history)
        self._install_menu()
        window.menuBar().setEnabled(False)
        window.menuBar().hide()
        window.activation_coordinator.register_shutdown_admission_closer(self.begin_shutdown)
        self._timer = QTimer(self)
        self._timer.setInterval(25)
        self._timer.timeout.connect(self.advance)
        self._present("起動準備中", "Storageとアプリ設定を確認しています。")
        self._timer.start()
        window.product_composition.startup_ready = True

    def _thread(self):
        if get_ident() != self._thread_id:
            raise RuntimeError("startup requires the Qt owner thread")

    def _install_menu(self):
        menu = QMenu("画面", self.window)
        self.window.menuBar().addMenu(menu)
        menu.addAction("ホーム").triggered.connect(self.home)
        self._settings_action = menu.addAction("アプリ設定…")
        self._settings_action.triggered.connect(self.show_settings)
        menu.addAction("キャラクター選択").triggered.connect(self.character_selection)
        self._list_action = menu.addAction("保存済みConversation一覧…")
        self._list_action.setEnabled(False)
        self._list_action.triggered.connect(self.show_conversations)
        self._sub_action = menu.addAction("新しいサブConversationを作成")
        self._sub_action.setEnabled(False)
        self._sub_action.triggered.connect(lambda _checked=False: self.create_sub())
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
        try:
            self.settings_worker.start()
        except Exception:
            self._fail("アプリ設定の実行を開始できません。安全に終了してから再起動してください。")
            return
        self._settings_job("load")

    @property
    def sending_ready(self):
        nav = self._navigation
        view = self._view_confirmation
        return (self._ready and not self._closing and nav is not None
                and self.window.persistence_product.emergency.recovery_ready
                and not self._effect_depth and not self.close.is_closing
                and view is not None and self._effect_current(view.effect)
                and view.view_revision == self._view_revision
                and self.stack.currentWidget() is self.chat_page
                and view.selection is nav.selection and view.activation is nav.activation
                and view.history is nav.history
                and self.window.chat_panel.saved_history_current(nav.selection, nav.history)
                and self.store.phase is StoragePhase.READY
                and self.store.retention_healthy
                and self.window.chat_activation is nav.activation
                and self.window.activation_coordinator.current is nav.activation
                and self.window.conversation_binding.selection is not None
                and self.window.conversation_binding.selection is getattr(nav, "selection", None))

    @property
    def _navigation(self):
        return self._nav

    @_navigation.setter
    def _navigation(self, nav):
        self._generation += 1  # includes nested HOME -> HOME
        self._nav = nav
        self._view_confirmation = None

    def _view_changed(self, _index):
        self._view_revision += 1
        self._view_confirmation = None
        self._title_confirmation = None

    def _effect(self):
        return _Effect(self._generation, self._navigation, self.window.conversation_binding.navigation_identity)

    def _effect_current(self, effect):
        return (not self._closing and not self.close.is_closing
                and effect.generation == self._generation and effect.navigation is self._navigation
                and effect.binding == self.window.conversation_binding.navigation_identity)

    def _run_effect(self, effect, callback):
        """Close send entry across all callback-capable view/read effects."""
        if not self._effect_current(effect):
            return False, None
        self._effect_depth += 1
        try:
            self.window._refresh_chat_panel_state()
            if not self._effect_current(effect):
                return False, None
            result = callback()
        finally:
            self._effect_depth -= 1
            self.window._refresh_chat_panel_state()
        return self._effect_current(effect), result

    def capture_send_view(self):
        """Inert confirmation token; never a Conversation/request authority."""
        return self._view_confirmation if self.sending_ready else None

    def send_view_current(self, view):
        return view is not None and view is self._view_confirmation and self.sending_ready

    def _view(self, widget):
        effect = self._effect()
        if self.stack.currentWidget() is widget:
            # Reconciliation of an unchanged view is observation, not a native
            # transition. Closing/reopening send here cancels a held Qt button
            # before its release; genuine transitions still use the full gate.
            return self._effect_current(effect)
        current, _ = self._run_effect(effect, lambda: self.stack.setCurrentWidget(widget))
        return current

    def _confirm_view(self, nav):
        if (self._current(nav) and nav.stage == "ready"
                and self.stack.currentWidget() is self.chat_page
                and self.window.conversation_binding.selection is nav.selection
                and self.window.chat_panel.saved_history_current(nav.selection, nav.history)):
            effect = self._effect()
            self._view_confirmation = _ViewConfirmation(effect, nav.selection,
                nav.activation, nav.history, self._view_revision)
            self.window._refresh_chat_panel_state()
            return self._effect_current(effect)
        return False

    @property
    def settled(self):
        return (self._closing and not self._jobs and not self._unowned_receipts
                and not self._driving and not self.callback_frames
                and self.window.persistence_product.settings_physically_closed)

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

    def _plan_navigation(self):
        """Observe existing Owners, then decide without mutating the view."""
        effect = self._effect()
        nav, identity = effect.navigation, effect.binding
        attention = self.window.persistence_product.ux.snapshot().needs_attention
        target = self._target(nav) or self._resume_target
        if self._closing or self.close.is_closing:
            return _NavigationPlan(effect, "closing" if attention else "keep")
        selection = self.window.conversation_binding.selection
        load = identity.load
        if load is not None:
            if load.state not in (ConversationLoadState.LOADING, ConversationLoadState.READY):
                if nav is not None and nav.load is load and nav.recovery is not None:
                    return _NavigationPlan(effect, "recover_failure", target)
                return _NavigationPlan(effect, "recover" if attention or nav is not None and nav.recovery_view else "keep",
                                       self._resume_target or target)
            activation = self._reusable_activation(load.character_id)
            matches = (nav is not None and nav.ref is not None and nav.load is load
                       and nav.ref.character_id == load.character_id
                       and nav.ref.conversation_id == load.conversation_id
                       and nav.activation is activation and activation is not None)
            if matches:
                if nav.recovery is not None:
                    return _NavigationPlan(effect, "recover_failure", target, activation, selection)
                return _NavigationPlan(effect, "show" if attention else "keep", target, activation, selection)
            profile = self.profiles.get(load.character_id)
            if profile is not None:
                mode = target.text_only if target is not None and target.ref.character_id == load.character_id else True
                target = _ResumeTarget(profile, activation.plan.is_text_only if activation is not None else mode,
                    ConversationRef(self.store.store_id, load.character_id, load.conversation_id))
                if activation is not None:
                    return _NavigationPlan(effect, "adopt", target, activation, selection)
        else:
            if nav is not None and nav.recovery is not None:
                return _NavigationPlan(effect, "recover_failure", target)
            if nav is not None and nav.stage in (
                    "character", "catalogue", "missing_main", "reserving_main", "creating"):
                return _NavigationPlan(effect, "show" if attention else "keep", target)
            if not attention and (nav is None or nav.ref is None or nav.stage in ("failed", "render_failed", "read_failed")):
                return _NavigationPlan(effect, "keep")
            activation = self._reusable_activation(target.ref.character_id) if target is not None else None
            if (target is not None and activation is not None and self.store.phase is StoragePhase.READY
                    and self.settings is not None):
                return _NavigationPlan(effect, "reopen", target, activation)
        return _NavigationPlan(effect, "recover", target)

    def reconcile_navigation(self):
        """Bounded convergence through validated effects, never recursive replay.

        Every effect return is reobserved. A continually mutating callback leaves
        send closed and the next existing progress tick observes it afresh.
        """
        self._thread()
        if self._reconciling or not isValid(self.window):
            return
        self._reconciling = True
        try:
            for _ in range(4):
                plan = self._plan_navigation()
                if plan.kind == "closing":
                    # No new authority/read after shutdown; body access only.
                    self.stack.setCurrentWidget(self.chat_page)
                    break
                if not self._effect_current(plan.effect):
                    break
                nav = plan.effect.navigation
                if plan.kind == "keep":
                    if nav is not None:
                        self._confirm_view(nav)
                    break
                if plan.kind in ("show", "recover_failure"):
                    if plan.kind == "show" or self.window.persistence_product.ux.snapshot().needs_attention:
                        nav.recovery_view = True
                    if not self._view(self.chat_page if nav.recovery_view else self.panel):
                        continue
                    if plan.kind == "recover_failure":
                        self._recovery_target = plan.target
                        current, _ = self._run_effect(self._effect(), lambda: self._resume_action.setEnabled(
                            self.settings is not None and self.store.phase is StoragePhase.READY))
                        if not current:
                            continue
                        current, _ = self._run_effect(self._effect(), lambda: self.window.statusBar().showMessage(
                            "入力を保持しています。画面メニューから失敗した会話の準備を再試行できます。"))
                        if not current:
                            continue
                    elif nav.stage == "ready" and plan.selection is nav.selection and self.settings is not None:
                        self._ready, self.page = True, "chat"
                        self._confirm_view(nav)
                    break
                if plan.kind == "recover":
                    if not self._show_input_recovery(plan.target):
                        continue
                    break
                target = plan.target
                restored = _Navigation(target.profile, plan.activation.plan.is_text_only,
                    target.ref, plan.activation, load=plan.effect.binding.load,
                    selection=plan.selection, recovery_view=True,
                    stage="history" if plan.selection is not None else "opening",
                    binding=plan.effect.binding)
                self._navigation = restored
                self._recovery_target = None
                self._ready, self.page = False, "conversation_loading"
                if plan.selection is not None:
                    self._resume_target = target
                current, _ = self._run_effect(self._effect(), lambda: self._resume_action.setEnabled(False))
                if not current:
                    continue
                if not self._view(self.chat_page):
                    continue  # newest Binding/intent wins before any following read/open
                if plan.kind == "reopen":
                    self._open(restored)
                elif plan.selection is not None:
                    self._read_job("history", restored, lambda submission: self.store.read_product_history(
                        target.ref.conversation_id, character_id=target.ref.character_id, submission=submission))
                if not self._current(restored) or self.window.conversation_binding.navigation_identity.load is not restored.load:
                    continue
                break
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
        if not self._view(self.chat_page):
            return False
        current, _ = self._run_effect(self._effect(), lambda: self._resume_action.setEnabled(
            self.store.phase is StoragePhase.READY and (
                target is not None and self.settings is not None
                or self.settings is None and self.error is not None
                and not any(job.kind == "load" for job in self._jobs))))
        if not current:
            return False
        current, _ = self._run_effect(self._effect(), lambda: self.window.statusBar().showMessage(
            ("入力を保持しています。復帰先: " + target.profile.display_name + " / "
             + target.ref.conversation_id.value + "。「画面 → 保持した入力の会話を開き直す」を選んでください。")
            if target is not None else "入力を保持しています。送信できるConversationを確認できません。"))
        return current

    @_action
    def resume_conversation(self):
        """Explicit same-target recovery; no navigation/discard permission."""
        target, original = self._recovery_target, self._navigation
        if (not self._closing and not self.close.is_closing and self.store.phase is StoragePhase.READY
                and self.settings is None and self.error is not None
                and not any(job.kind == "load" for job in self._jobs)):
            self.error = None  # reserve the explicit read-only settings retry
            self._settings_job("load")
            return
        if original is not None and original.recovery is not None:
            if self._retry_failed_navigation(original):
                return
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
        nav = _Navigation(target.profile, target.text_only, target.ref, activation,
                          recovery_view=self.window.persistence_product.ux.snapshot().needs_attention)
        self._navigation = nav
        self._recovery_target = None  # duplicate/reentrant resume joins this preparation
        current, _ = self._run_effect(self._effect(), lambda: self._resume_action.setEnabled(False))
        if not current:
            return
        cleared = self._suspend()
        if (not self._current(nav) or self.close.is_closing
                or self.window.conversation_binding.navigation_identity != cleared):
            return
        nav.binding = cleared
        if activation is not None:
            if self._reusable_activation(target.ref.character_id) is activation:
                self._open(nav)
            else:
                self._navigation_failed(nav, "character", "会話の準備権限が変わりました。")
            return
        try:
            result = self.orchestrator.reactivate(plan)
        except Exception:
            if self._current(nav):
                self._navigation_failed(nav, "character", "会話の準備を確認できませんでした。")
            return  # existing owners retain any accepted activation/cleanup
        if self._current(nav):
            nav.activation = result.attempt

    def _retry_failed_navigation(self, nav):
        """Reserve once, revalidate Owners, continue only the failed operation.

        False requests the existing fresh-metadata/explicit-activation recovery;
        it never resurrects a stale selection or bypasses Input admission.
        """
        if (not self._current(nav) or self.close.is_closing or self.settings is None
                or self.store.phase is not StoragePhase.READY or nav.recovery is None):
            return True
        if (self.profiles.get(nav.profile.character_id) is not nav.profile
                or nav.ref is not None and (nav.ref.store_id != self.store.store_id
                    or nav.ref.character_id != nav.profile.character_id)):
            return True
        identity = self.window.conversation_binding.navigation_identity
        if self._reusable_activation(nav.profile.character_id) is not nav.activation or nav.activation is None:
            return False
        step = nav.recovery
        if step == "catalogue":
            if identity.load is not None:
                return False
        elif (identity.load is not nav.load or nav.selection is None
                or self.window.conversation_binding.selection is not nav.selection):
            return False
        if step in ("render", "remember") and nav.history is None:
            step = "history"
        if step == "remember" and not self.window.chat_panel.saved_history_current(nav.selection, nav.history):
            step = "render"
        if step not in ("catalogue", "history", "history_older", "render", "remember"):
            return False
        # Publish the reservation before QAction.changed or any submission.
        nav.recovery, nav.stage = None, "recovering"
        self._recovery_target = None
        effect = self._effect()
        current, _ = self._run_effect(effect, lambda: self._resume_action.setEnabled(False))
        if not current:
            return True
        self.error = None
        if step == "remember":
            nav.stage = "remembering"
            self._settings_job("remember", nav, nav.ref)
        elif step == "render":
            nav.stage = "rendering"
        elif step == "catalogue":
            nav.stage = "catalogue"
            self._read_job(step, nav, lambda submission: self.store.read_product_conversations(
                nav.profile.character_id, submission=submission))
        else:
            nav.stage = step
            before = nav.history.turns[0].turn.turn_seq if step == "history_older" else 2**63 - 1
            self._read_job(step, nav, lambda submission: self.store.read_product_history(
                nav.ref.conversation_id, character_id=nav.ref.character_id,
                before_turn_seq=before, submission=submission))
        return True

    def _present(self, title, detail, actions=()):
        if self._closing:
            return
        effect = self._effect()
        current, _ = self._run_effect(effect, lambda: self.panel.present(
            title, detail, actions, is_current=lambda: self._effect_current(effect)))
        if not current:
            return False
        nav = self._navigation
        if nav is not None and nav.recovery_view:
            if not self._view(self.chat_page):
                return False
            self.window.statusBar().showMessage(detail)
        else:
            if not self._view(self.panel):
                return False
        self.window._refresh_chat_panel_state()
        return self._effect_current(effect)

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
        generation = self._generation
        cleared = self._suspend()
        if not self._current(nav) or self._generation != generation:
            return None  # newer navigation/shutdown owns the view
        checkpoint = replace(checkpoint, binding_identity=cleared)
        if not ux.navigation_current(checkpoint, after_clear=True):
            self._cancel_navigation(nav, original)
            return None
        if nav is not None:
            nav.checkpoint = checkpoint
            nav.binding = cleared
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
        generation = self._generation
        self.page = "home"
        self._present("Puella Partner", "キャラクターのメインチャットを作成・再開できます。",
                      [("キャラクターを選択", self.character_selection),
                       *self._editing_actions(),
                       ("アプリ設定", self.show_settings)])
        if self._generation == generation and self._current(None) and not ux.navigation_current(checkpoint, after_clear=True):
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
        generation = self._generation
        self.page = "characters"
        actions = [(f"{profile.display_name} — テキストのみ",
                    lambda _checked=False, profile=profile: self.select_character(profile, text_only=True))
                   for profile in self.profiles.values()]
        for profile in self.profiles.values():
            if profile.voice_profile_id is not None or (profile.voice is not None and profile.voice.enabled):
                actions.append((f"{profile.display_name} — 音声",
                    lambda _checked=False, profile=profile: self.select_character(profile, text_only=False)))
        actions.extend(action for profile in self.profiles.values() for action in self._editing_actions(profile))
        actions.extend(self._editing_actions())
        detail = "通常の選択はメインチャットを開きます。"
        if self.window.character_profile_errors:
            detail += "\n" + "\n".join(self.window.character_profile_errors)
        self._present("キャラクター選択", detail, actions)
        if self._generation == generation and self._current(None) and not ux.navigation_current(checkpoint, after_clear=True):
            self._cancel_navigation(None, original)

    def _editing_actions(self, profile=None):
        editing = getattr(self.window, "character_editing", None)
        if editing is None or not editing.repository.available:
            return []
        return [(f"{profile.display_name}を編集" if profile is not None else "新しいキャラクターを作成",
                 lambda _checked=False: editing.open(profile))]

    def _fail(self, message, *, retry=None):
        self._ready = False
        self.error = message
        self.page = "error"
        actions = [("キャラクター選択に戻る", self.character_selection)]
        if retry is not None:
            actions.insert(0, ("再試行", retry))
        actions.append(("安全に終了", self.window.request_safe_close))
        self._present("開けませんでした", message + "\n入力は保持されています。", actions)

    def _navigation_failed(self, nav, step, message):
        """One terminal failure exit for submit, result, validation and render.

        Jobs are collected independently; failure never leaves an empty WAIT.
        The saved retry is a same-intent continuation with fresh Owner checks.
        """
        if not self._current(nav) or nav is None or self.close.is_closing:
            return
        nav.stage, nav.recovery = _FAILURE_STAGES.get(step, "failed"), step
        self._view_confirmation = None
        self._recovery_target = self._target(nav)
        self._fail(message, retry=self.resume_conversation)

    def _job_failed(self, job, message):
        if job.kind in ("preferences", "preferences_load", "destination"):
            if not self._closing:
                self.settings_dialog.completed(False)
                self.window.statusBar().showMessage("起動設定の保存・読込結果を確認できません。設定を開き直してください。")
            return
        if job.kind == "rename":
            if self._rename_current(job):
                self.window.statusBar().showMessage("タイトルの保存結果を検証できません。再送せず一覧を確認してください。")
            if self._rename_current(job):
                self._invalidate_catalogue()
            return
        if job.kind == "conversation_list":
            if self._catalogue_current(job.catalogue):
                job.catalogue.result = None
                self.conversation_list.message("会話一覧を読み込めませんでした。再読み込みできます。", retry=True)
            return
        nav = job.navigation
        if nav is not None:
            step = job.kind if job.kind in ("history", "history_older", "remember", "catalogue") else "open"
            self._navigation_failed(nav, step, message)
        elif not self._closing:
            self._fail(message, retry=self.retry)

    def _ensure_tracked_wait(self):
        """Progress-boundary audit; in-call effects are owned by their frames."""
        nav = self._navigation
        if nav is None or not self._current(nav) or self.close.is_closing or self.callback_frames != 1:
            return
        kind = _WAIT_JOBS.get(nav.stage)
        if kind is not None:
            jobs = [job for job in self._jobs if job.navigation is nav and job.kind == kind]
            tracked = [job for job in jobs if isinstance(job.future, Future)
                       or kind == "create" and type(job.command) is CreateConversationCommand]
            if not tracked:
                for job in jobs:
                    self._jobs.remove(job)  # no Future/command/frame remains at this progress boundary
                step = kind if kind in ("history", "history_older", "remember", "catalogue") else "open"
                self._navigation_failed(nav, step, "会話の準備処理を追跡できません。明示的に復帰してください。")
        elif nav.stage == "opening" and nav.load is None:
            self._navigation_failed(nav, "open", "会話の読込受付を確認できませんでした。")
        elif nav.stage == "character" and nav.activation is None:
            self._navigation_failed(nav, "character", "キャラクターの準備受付を確認できませんでした。")
        elif nav.stage == "recovering":
            self._navigation_failed(nav, "open", "会話の復帰準備が失効しました。")

    def _settings_job(self, kind, nav=None, *args):
        job = _Job(kind, nav)
        self._jobs.append(job)
        try:
            job.future = self.settings_worker.submit("load" if kind == "preferences_load" else kind, *args)
            if not isinstance(job.future, Future):
                raise ValueError("settings submission returned no tracked Future")
        except Exception:
            self._jobs.remove(job)
            job.future = None
            self._job_failed(job, "設定処理を開始できませんでした。")
        return job

    @_action
    def set_destination(self, value):
        if (not self._closing and self.settings is not None and not self._jobs
                and self.store.phase is StoragePhase.READY):
            self._settings_job("destination", None, value)

    @_action
    def show_settings(self):
        if (not self._closing and not self.close.is_closing and self.settings is not None
                and not self._jobs and self.store.phase is StoragePhase.READY):
            # Re-read after an uncertain publication; never presume the old UI
            # snapshot reflects disk. This does not change current navigation.
            self._settings_job("preferences_load")

    @_action
    def set_preferences(self, show_title, destination):
        if (not self._closing and not self.close.is_closing and self.settings is not None
                and not self._jobs and self.store.phase is StoragePhase.READY):
            self._settings_job("preferences", None, show_title, destination)
        else:
            self.settings_dialog.completed(False)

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
        from app.services.character_profiles import profile_usage_error
        error = profile_usage_error(profile)
        if error is not None:
            self._fail(error)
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
            nav.binding = self._suspend()  # explicit lower-level fence/cleanup probes
        if not self._current(nav):
            return
        if self._reusable_activation(ref.character_id) is not activation:
            self.select_character(profile, text_only=nav.text_only, ref=ref)
        else:
            self._open(nav)

    def _list_navigation(self, *, require_ready=True):
        nav = self._navigation
        if (not self._closing and not self.close.is_closing and self.settings is not None
                and (not require_ready or self.store.phase is StoragePhase.READY) and nav is not None
                and nav.stage in ("ready", "missing_main", "unresolved_main", "failed",
                                  "read_failed", "render_failed", "settings_failed")
                and self.profiles.get(nav.profile.character_id) is nav.profile
                and self._reusable_activation(nav.profile.character_id) is nav.activation):
            return nav
        return None

    def _catalogue_current(self, catalogue, *, require_ready=True):
        return (catalogue is not None and catalogue is self._catalogue
                and self.conversation_list.isVisible() and self._effect_current(catalogue.effect)
                and self._list_navigation(require_ready=require_ready) is catalogue.effect.navigation
                and self.window.chat_activation is catalogue.activation)

    def _rename_current(self, job):
        # Incident results still need a current failure notification when the
        # Store has left READY. This relaxes no read/write admission predicate.
        return (job.view_revision == self._view_revision
                and self._catalogue_current(job.catalogue, require_ready=False))

    @_action
    def show_conversations(self):
        """List viewing never clears the current binding, editor or history."""
        nav = self._list_navigation()
        if nav is None:
            self.window.statusBar().showMessage("キャラクターと会話の準備後に一覧を開いてください。")
            return
        if (self._catalogue_current(self._catalogue)
                and any(job.kind == "conversation_list" and job.catalogue is self._catalogue for job in self._jobs)):
            self.conversation_list.raise_()
            return  # repeated menu clicks join the same admitted read
        catalogue = _Catalogue(self._effect(), nav.activation)
        self._catalogue = catalogue
        self.conversation_list.message(f"{nav.profile.display_name}の会話一覧を読み込んでいます。")
        self.conversation_list.show()
        self.conversation_list.raise_()
        if not self._catalogue_current(catalogue):
            return
        try:
            submission = self.store.prepare_product_read(nav.profile.character_id, listing=True)
            if not isinstance(submission.future, Future):
                raise ValueError("list submission has no tracked Future")
        except Exception:
            if self._catalogue_current(catalogue):
                self.conversation_list.message("一覧の読み込みを開始できませんでした。", retry=True)
            return
        job = _Job("conversation_list", nav, future=submission.future,
                   submission=submission, catalogue=catalogue)
        self._jobs.append(job)  # retain before callback-capable admission/return loss
        try:
            current, result = self._run_effect(catalogue.effect, lambda: self.store.read_product_conversation_list(
                nav.profile.character_id, submission=submission))
            if not submission.accepted and (result is not submission.future or not Future.done(submission.future)):
                raise ValueError("list read was not admitted")
        except Exception as exc:
            if not submission.accepted and not Future.done(submission.future):
                submission.future.set_exception(exc)

    def _complete_catalogue(self, job, result):
        catalogue = job.catalogue
        if not self._catalogue_current(catalogue):
            return  # stale Future is collected, with no projection or settings write
        submission = job.submission
        if (type(result) is not ConversationListRead
                or (result.store_id, result.owner_session_id, result.read_id, result.character_id)
                != (self.store.store_id, self.store.owner_session_id, submission.read_id, submission.character_id)
                or type(result.conversations) is not tuple):
            raise ValueError("list identity mismatch")
        seen = set()
        for row in result.conversations:
            if (type(row) is not ConversationSummary or type(row.conversation) is not Conversation
                    or row.conversation.character_id != result.character_id
                    or row.conversation.state is not ConversationState.LIVE
                    or type(row.title_revision) is not int or not 1 <= row.title_revision <= 2**63 - 1
                    or row.conversation.conversation_id in seen):
                raise ValueError("list row identity mismatch")
            seen.add(row.conversation.conversation_id)
        main = self.settings.main_for(result.store_id, result.character_id)
        selection = self.window.conversation_binding.selection
        rendered = self.conversation_list.present(catalogue, job.navigation.profile.display_name, result.conversations,
            main.conversation_id if main else None,
            selection.conversation.conversation_id if selection else None,
            can_create=self.sending_ready)
        if rendered and self._catalogue_current(catalogue):
            catalogue.result = result
        elif self._catalogue is catalogue:
            self._invalidate_catalogue()

    def _invalidate_catalogue(self):
        self._catalogue = None
        self.conversation_list.message("キャラクターまたは会話が変わりました。一覧を開き直してください。")

    def _select_list_row(self, catalogue, conversation_id):
        self.select_listed_conversation(conversation_id, catalogue=catalogue)

    @_action
    def rename_listed_conversation(self, catalogue, conversation_id, title):
        if (not self._catalogue_current(catalogue) or catalogue.result is None
                or type(conversation_id) is not ConversationId
                or any(job.kind == "rename" for job in self._jobs)
                or not any(row.conversation.conversation_id == conversation_id for row in catalogue.result.conversations)):
            return
        source = catalogue.effect.navigation
        # Same preflight as other explicit metadata actions, without clearing
        # binding/history/editor or changing the current Conversation.
        ux = self.window.persistence_product.ux
        checkpoint = ux.navigation_checkpoint()
        if checkpoint is None or not ux.navigation_current(checkpoint) or not self._catalogue_current(catalogue):
            return
        try:
            row = next(row for row in catalogue.result.conversations if row.conversation.conversation_id == conversation_id)
            submission = self.store.prepare_rename(catalogue.result.character_id, conversation_id, title, self,
                                                   expected_title_revision=row.title_revision)
        except (ValueError, UnicodeError):
            self.conversation_list.detail.setText("タイトルは前後の空白を除いて1〜80文字です。改行・制御文字は使えません。")
            return
        job = _Job("rename", source, submission=submission, catalogue=catalogue,
                   view_revision=self._view_revision)
        self._jobs.append(job)  # retain exact command/result before fallible admission
        try:
            catalogue.result = None  # old rows cannot authorize another action during/after this write
            self.conversation_list.message("タイトルを保存しています。結果確認前の再送は行いません。")
            if not ux.navigation_current(checkpoint) or not self._catalogue_current(catalogue):
                if self._catalogue_current(catalogue):
                    self.conversation_list.message("保存前に入力または画面が変わったため中止しました。再読み込みできます。", retry=True)
                return
            self.store.submit_rename(submission)
        except Exception:
            if submission.accepted is False:
                if self._catalogue_current(catalogue):
                    self.conversation_list.message("タイトル保存を受け付けられませんでした。再読み込みして確認してください。", retry=True)
        finally:
            # The queue's canonical admission bit is published at append. Only
            # positive non-admission permits release, including pre-submit UI
            # failure. An accepted/uncertain submission keeps its exact owner.
            if submission.accepted is False and job in self._jobs:
                self._jobs.remove(job)

    def _complete_rename(self, job, result):
        command = job.submission.command
        if type(result) is not RenameResult or result.command != command:
            raise ValueError("rename result identity mismatch")
        if self._closing:
            return
        confirmed = ((result.durability is AttemptDurability.COMMITTED and result.code == "CONFIRMED")
                     or (result.durability is AttemptDurability.NOT_COMMITTED and result.code == "EXACT_PRIOR_COMMIT"))
        if not confirmed:
            message = ("タイトルの保存結果を確認できません（UNKNOWN）。再送せず、安全な終了後に一覧を確認してください。"
                       if result.durability is AttemptDurability.UNKNOWN else "タイトルを保存できませんでした。再読み込みして確認してください。")
            if result.code == "CONFLICT":
                message = "タイトルが既に変更されています。再読み込みしてから編集してください。"
            if self._rename_current(job):
                self.window.statusBar().showMessage(message)
        if (confirmed and job.view_revision == self._view_revision
                and self._effect_current(job.catalogue.effect)):
            selection = self.window.conversation_binding.selection
            if (selection is not None and selection.conversation.conversation_id == command.conversation_id
                    and selection.conversation.character_id == command.character_id):
                self._run_effect(job.catalogue.effect, lambda: self.window.chat_panel.set_conversation_title(selection, command.title)
                    if job.view_revision == self._view_revision else None)
        if not self._rename_current(job):
            return  # historical write is collected; newer view always wins
        if confirmed:
            if self._rename_current(job):
                self.window.statusBar().showMessage("会話タイトルを保存しました。")
                if self._rename_current(job):
                    self.show_conversations()
        else:
            self.conversation_list.message(message, retry=self.store.phase is StoragePhase.READY)

    def _create_list_sub(self, catalogue):
        if self._catalogue_current(catalogue) and catalogue.result is not None:
            self.create_sub(catalogue=catalogue)
            if self._catalogue is catalogue and not self._catalogue_current(catalogue):
                self._invalidate_catalogue()
                self.conversation_list.hide()

    @_action
    def create_sub(self, *, catalogue=None):
        """Explicit empty durable Conversation; main mapping is never reserved.

        Reuse the navigation checkpoint and C1B result custody. A refused or
        superseded transition cannot create a row; an admitted create survives
        later navigation, but only the exact current navigation may open it.
        """
        source = self._navigation
        if catalogue is not None and (not self._catalogue_current(catalogue) or catalogue.result is None):
            return
        if not self.sending_ready or source.stage != "ready":
            return
        ux = self.window.persistence_product.ux
        checkpoint = ux.navigation_checkpoint()
        if (checkpoint is None or self._navigation is not source or not self.sending_ready
                or self._reusable_activation(source.profile.character_id) is not source.activation):
            return
        nav = _Navigation(source.profile, source.text_only, activation=source.activation, stage="creating")
        if self._transition(checkpoint, nav) is None:
            return
        if self._reusable_activation(nav.profile.character_id) is not nav.activation:
            self._cancel_navigation(nav, source)
            return
        nav.ref = ConversationRef(self.store.store_id, nav.profile.character_id, ConversationId(uuid4().hex))
        command = CreateConversationCommand(nav.ref.store_id, nav.ref.conversation_id,
                                             nav.ref.character_id, time_ns() // 1000)
        self.page = "creating"
        self._create(_Job("create", nav, command=command))
        if self._current(nav) and nav.stage == "creating":
            self._present("サブConversation作成中", "空の会話を保存しています。")

    @_action
    def select_listed_conversation(self, conversation_id, *, catalogue=None):
        catalogue = catalogue if catalogue is not None else self._catalogue
        if (not self._catalogue_current(catalogue) or catalogue.result is None
                or type(conversation_id) is not ConversationId
                or not any(row.conversation.conversation_id == conversation_id
                           for row in catalogue.result.conversations)):
            if self._catalogue is catalogue:
                self._invalidate_catalogue()
            return
        result = catalogue.result
        # Existing fresh body/save/close preflight; a refusal retains the list
        # and current conversation, without queuing an eventual switch.
        self.open_saved(ConversationRef(result.store_id, result.character_id, conversation_id))
        if self._catalogue is catalogue and not self._catalogue_current(catalogue):
            self._invalidate_catalogue()
            self.conversation_list.hide()

    def _reusable_activation(self, character_id):
        activation = self.window.chat_activation
        if (not self._closing and activation is not None
                and self.window.activation_coordinator.current is activation
                and activation.plan.character_id == character_id
                and (getattr(self.window, "character_editing", None) is None
                     or character_id not in self.profiles
                     or activation.plan.instructions == self.profiles[character_id].build_instructions())
                and activation.has_authority and activation.admits_new_work
                and self.window.accepts_new_interactions):
            return activation
        return None

    def _read_job(self, kind, nav, read):
        if not self._current(nav) or self.close.is_closing:
            return
        identity = self.window.conversation_binding.navigation_identity
        if self._reusable_activation(nav.profile.character_id) is not nav.activation:
            return
        if kind == "catalogue":
            if identity.load is not None:
                return
        elif (identity.load is not nav.load or self.window.conversation_binding.selection is not nav.selection
              or nav.selection is None):
            return
        if any(job.kind == kind and job.navigation is nav for job in self._jobs):
            return  # existing admitted work, not a new navigation permission
        before = nav.history.turns[0].turn.turn_seq if kind == "history_older" else 2**63 - 1
        try:
            submission = self.store.prepare_product_read(nav.profile.character_id,
                None if kind == "catalogue" else nav.ref.conversation_id, before)
        except Exception:
            self._navigation_failed(nav, kind, "Conversation読込の受付を準備できませんでした。")
            return
        job = _Job(kind, nav, future=submission.future, submission=submission)
        self._jobs.append(job)
        effect = self._effect()
        try:
            current, result = self._run_effect(effect, lambda: read(submission))
            if not submission.accepted and (result is not submission.future or not Future.done(submission.future)):
                raise ValueError("display read was not admitted with its prepared identity")
        except Exception as exc:
            if not submission.accepted and not Future.done(submission.future):
                submission.future.set_exception(exc)
            # Accepted Future/result survives both inner and outer return loss.
            # Collection occurs in advance even when this navigation is stale.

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
            return
        if not self._current(nav):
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
        expected = nav.binding or self.window.conversation_binding.navigation_identity
        nav.binding = expected
        self.page = "conversation_loading"
        if nav.recovery_view:
            if not self._view(self.chat_page):
                return
        else:
            if not self._present("Conversation読込中", "保存された会話を確認しています。"):
                return
        if not self._current(nav) or self.window.conversation_binding.navigation_identity != expected:
            return
        if (nav.checkpoint is not None and not self.window.persistence_product.ux.navigation_current(
                nav.checkpoint, after_clear=True, activation=nav.activation)):
            self._cancel_navigation(nav, nav.previous)
            return
        try:
            self._effect_depth += 1
            try:
                load = self.window.open_conversation(nav.ref.conversation_id,
                    character_id=nav.ref.character_id, expected=expected)
            finally:
                self._effect_depth -= 1
            if self._current(nav) and self.window.conversation_binding.navigation_identity.load is load:
                nav.load = load
                nav.binding = self.window.conversation_binding.navigation_identity
        except Exception:
            if self._current(nav) and self.window.conversation_binding.navigation_identity == expected:
                self._navigation_failed(nav, "open", "Conversationを開けませんでした。")

    def capture_recovery_entry(self, epoch, certificate):
        """Capture correlation before asynchronous Recovery; no admission grant."""
        self._thread()
        effect = self._effect()
        if self._entry_pending and self._navigation is None:
            # Recovery records will require the existing protection view. Show
            # this operation's projection before freezing its view revision.
            if not self._show_input_recovery(None):
                return None
        if not self._effect_current(effect):
            return None
        entry = _RecoveryEntry(self._effect(), self._view_revision, self.store, self.store.owner_session_id,
                               self.settings_worker, epoch, certificate)
        self._recovery_entry = entry
        return entry

    @_action
    def reenter_after_recovery(self, entry):
        """Consume the exact settled promotion once, through ordinary Startup."""
        if entry is not self._recovery_entry:
            return False
        if entry.completed:
            return True  # completed notification return loss never routes again
        if entry.entering or not self._recovery_entry_current(entry):
            return False
        entry.accepted = True  # evidence acceptance is not a UI completion ack
        entry.entering = True
        try:
            if entry.transition == "title":
                self._present_title(entry)  # only the unfinished UI effect
            elif entry.transition == "pending":
                self._ready = False
                self._view_confirmation = None
                self._routed = True
                if entry.result.code == "UPGRADE_REQUIRED":
                    entry.transition = "dispatched"
                    self._fail("会話DBのupgrade待ちです。復旧は完了しました。通常送信は停止し、別の明示maintenance要求を待ちます。")
                    self._finish_recovery_route(entry)
                elif self._entry_pending:
                    self._enter_startup(entry)
                else:
                    entry.transition = "dispatched"
                    self.character_selection()
                    self._finish_recovery_route(entry)
            return entry.completed
        finally:
            entry.entering = False

    def _recovery_entry_current(self, entry):
        """Recheck the same promotion; allow only its single title view change."""
        if not self._effect_current(entry.effect):
            return False  # shutdown may already have disposed the native stack
        from app.models.recovery import RecoveryAction
        emergency = self.window.persistence_product.emergency
        record, result = entry.record, entry.result
        title_shown = (entry.transition == "title"
                       and self._view_revision == entry.view_revision + 1
                       and self.stack.currentWidget() is self.title_screen)
        if (self.store is not entry.store
                or self._recovery_entry is not entry
                or self._view_revision != entry.view_revision and not title_shown
                or self.store.owner_session_id != entry.owner_session_id
                or self.settings_worker is not entry.settings_worker or self.settings is None
                or self._jobs or emergency._closing() or not emergency.recovery_ready
                or not entry.verified
                or entry.epoch != (emergency._scan_epoch, emergency._action_epoch)
                or entry.certificate is None or entry.certificate != emergency._certificate
                or record is None or record["store"] is not self.store or not record["done"]):
            return False
        duties = self.window.persistence_product.core.observe()
        execution = self.window.persistence_product.adapter.observe_shutdown()
        if (any((duties.unresolved_logical_tickets, duties.pending_physical_work,
                 duties.pending_handoffs, duties.pending_private_retention))
                or execution.progress_pending or execution.pending_registry_retirements
                or emergency._worker is not None or emergency._notification is not None
                or emergency._jobs or emergency._pending is not None or emergency._capture_due
                or self.store.phase is StoragePhase.READY and not self.store.retention_healthy):
            return False
        submission = record["submission"]
        if (submission.action is not RecoveryAction.OPEN_NORMAL or not submission.accepted
                or not submission.returned.is_set() or not submission.acknowledged
                or result is None or result is not submission.result
                or result.operation_id != submission.operation_id or result.entry_digest != submission.entry_digest
                or result.store_id != self.store.store_id or result.owner_session_id != entry.owner_session_id
                or (result.code, self.store.phase) not in {
                    ("READY", StoragePhase.READY), ("UPGRADE_REQUIRED", StoragePhase.UPGRADE_REQUIRED)}):
            return False
        return True

    def _finish_recovery_route(self, entry):
        # The ordinary route owns Navigation/Binding from dispatch onwards.
        # Record its normal return inside that call, before outer return loss.
        emergency = self.window.persistence_product.emergency
        if (entry is self._recovery_entry and not self._closing and not self.close.is_closing
                and not emergency._closing() and emergency.recovery_ready
                and self.store is entry.store and self.store.owner_session_id == entry.owner_session_id
                and self.settings_worker is entry.settings_worker
                and entry.epoch == (emergency._scan_epoch, emergency._action_epoch)
                and entry.certificate == emergency._certificate):
            entry.transition = "complete"

    @_action
    def open_recovered(self, ref):
        """An explicit original-open may continue the recovered title gate."""
        emergency = self.window.persistence_product.emergency
        if (self._closing or self.close.is_closing or self.settings is None
                or self.store.phase is not StoragePhase.READY
                or emergency._closing() or not emergency.recovery_ready):
            return False
        if self._entry_pending:
            entry = self._recovery_entry
            if (entry is None or not entry.completed or not self._title_current()
                    or not self._effect_current(entry.effect)):
                return False
            self._complete_entry(lambda: self.open_saved(ref))
        else:
            self.open_saved(ref)
        nav = self._navigation
        return bool(nav is not None and nav.ref == ref and self._current(nav)
                    and nav.profile is self.profiles.get(ref.character_id))

    def _enter_startup(self, entry=None):
        self._startup_destination = self.settings.destination
        if self.settings.show_title:
            if entry is not None:
                entry.transition = "title"
            self._present_title(entry)
        else:
            self._complete_entry(self._route_startup, entry=entry)

    def _present_title(self, entry=None):
        effect = entry.effect if entry is not None else self._effect()
        revision = entry.view_revision if entry is not None else self._view_revision
        if not self._effect_current(effect):
            return
        self._title_pending = True
        self.page = "title"
        self.title_screen.setEnabled(False)  # an early click must not consume the UI latch
        if self.stack.currentWidget() is not self.title_screen:
            if self._view_revision != revision:
                return
            try:
                self._view(self.title_screen)
            except Exception:
                pass  # only the observed exact view below can recover return loss
        if (not self._effect_current(effect) or not self._title_pending
                or self.stack.currentWidget() is not self.title_screen
                or self._view_revision != revision + 1
                or entry is not None and not self._recovery_entry_current(entry)):
            return
        if (self._effect_current(effect) and self._title_pending
                and self.stack.currentWidget() is self.title_screen
                and self._view_revision == revision + 1
                and (entry is None or self._recovery_entry_current(entry))):
            self._title_confirmation = (effect, self._view_revision)
            if entry is not None:
                entry.transition = "complete"
            self.title_screen.setEnabled(True)
            if self._title_current():
                self.title_screen.enter.setFocus()

    def _title_current(self):
        confirmation = self._title_confirmation
        entry = self._recovery_entry
        return (self._title_pending and confirmation is not None
                and self._effect_current(confirmation[0])
                and self._view_revision == confirmation[1]
                and self.stack.currentWidget() is self.title_screen
                and (entry is None or not entry.accepted or entry.completed))

    def _complete_entry(self, route, *, entry=None):
        if entry is not None:
            entry.transition = "dispatched"  # never replay an ordinary Navigation
        self._title_pending = False  # before any synchronous Qt notification
        self._title_confirmation = None
        self._entry_pending = False
        effect = self._effect()
        self.window.menuBar().setEnabled(True)
        if self._effect_current(effect):
            self.window.menuBar().show()
        if self._effect_current(effect):
            route()
            if entry is not None:
                self._finish_recovery_route(entry)

    @_action
    def continue_title(self):
        if (not self._title_current() or self._closing or self.close.is_closing
                or self.store.phase is not StoragePhase.READY or self.settings is None
                or self.stack.currentWidget() is not self.title_screen):
            return
        self._complete_entry(self._route_startup)

    def _route_startup(self):
        destination = self._startup_destination
        if destination is StartupDestination.HOME:
            self.home()
        elif destination is StartupDestination.CHARACTER_SELECTION:
            self.character_selection()
        elif destination is StartupDestination.LAST_CONVERSATION:
            ref = self.settings.last_conversation
            if ref is None:
                self.character_selection()
                self.window.statusBar().showMessage("前回のチャット情報がないため、キャラクター選択を開きました。")
            else:
                self.open_saved(ref)
        else:
            profile = self.profiles.get(self.settings.last_character_id)
            if profile is None:
                self.character_selection()
                self.window.statusBar().showMessage("前回のキャラクター情報がないため、キャラクター選択を開きました。")
            else:
                self.select_character(profile)

    def _complete(self, job, result):
        nav = job.navigation
        if job.kind == "rename":
            self._complete_rename(job, result)
            return
        if job.kind == "conversation_list":
            self._complete_catalogue(job, result)
            return
        if job.kind in ("load", "reserve_main", "remember", "destination", "preferences", "preferences_load"):
            self.settings = result
            if job.kind == "preferences_load" and not self._closing:
                self.settings_dialog.present(result)
            if job.kind == "preferences" and not self._closing:
                self.settings_dialog.completed(True)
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
                self._navigation_failed(nav, "open", "Conversationの作成を確認できません。IDを保持し、追加作成は停止しました。")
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
                    or type(result.metadata) is not ConversationRead
                    or result.metadata.conversation_id != nav.ref.conversation_id
                    or type(result.metadata.revision) is not int or not 0 < result.metadata.revision <= 2**63 - 1
                    or result.metadata.store_id != selection.store_id
                    or result.metadata.owner_session_id != selection.owner_session_id
                    or result.metadata.read_id != job.submission.read_id
                    or result.metadata.conversation != selection.conversation):
                raise ValueError("history identity mismatch")
            nav.history = result
            nav.stage = "rendering"
        elif job.kind == "remember":
            if (self.window.conversation_binding.selection is not nav.selection
                    or self._reusable_activation(nav.ref.character_id) is not nav.activation):
                return
            self._resume_target = self._target(nav)
            nav.previous = None
            nav.checkpoint = None
            nav.stage = "ready"
            self._ready = True
            self.page = "chat"
            if not self._view(self.chat_page):
                return
            if not self._confirm_view(nav):
                return
            role = ("メインチャット" if self.settings.main_for(nav.ref.store_id, nav.ref.character_id) == nav.ref
                    else "サブConversation")
            current, _ = self._run_effect(self._effect(), lambda: self.window.set_chat_window_title(
                f"Puella Partner — {nav.profile.display_name} — {role}"))
            if not current:
                return
            self._run_effect(self._effect(), lambda: self.window.statusBar().showMessage(
                f"{role}: {nav.ref.conversation_id.value} | 起動先: " + DESTINATIONS[self.settings.destination]))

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
                    from app.models.recovery import StartupFailure
                    messages = {
                        StartupFailure.TRANSIENT: "保存先を一時的に利用できません。安全な再確認ができます。",
                        StartupFailure.PERMISSION: "保存先の権限が不足しています。権限を確認して再試行してください。",
                        StartupFailure.CAPACITY: "保存先の容量が不足しています。空き容量を確認して再試行してください。",
                        StartupFailure.MISSING_DATABASE: "既存の会話DBが見つかりません。新規DBへの置換は行いません。",
                        StartupFailure.VERSION: "アプリと会話DBのバージョンが一致しません。",
                        StartupFailure.CORRUPT: "会話DBの整合性を確認できません。原文の確認・書出しを利用してください。",
                        StartupFailure.SCHEMA: "会話DBの形式が一致しません。自動修復は行いません。",
                        StartupFailure.RECOVERY_REQUIRED: "退避データの復旧確認が必要です。復旧画面で確認してください。",
                    }
                    message = ("会話DBのupgrade待ちです。通常送信は停止しています。限定Recovery・原文確認・安全な終了は利用できます。自動upgradeは行いません。"
                               if self.store.phase is StoragePhase.UPGRADE_REQUIRED else
                               messages.get(self._start_result.failure, "会話の保存先を確認できません。送信を停止し、原文を保護しています。"))
                    self._fail(message)
                location = self.store.storage_location
                self.panel.location.setText("会話の保存先: " + (str(location) if location else "取得できません"))
            for job in tuple(self._jobs):
                if job.kind == "rename":
                    if not job.submission.returned.is_set():
                        continue
                    try:
                        if job.rename_result is None:
                            job.rename_result = self.store.collect_rename(job.submission, self)
                        if not job.submission.acknowledged:
                            self.store.acknowledge_rename(job.submission, self, job.rename_result)
                        result = job.rename_result
                    except Exception:
                        continue  # keep handoff/close obligation until positively collected
                elif job.kind == "create":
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
                        self._fail("Conversation作成の結果を回収できません。IDと責任を保持しています。")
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
                        self._job_failed(job, "設定またはConversationの読込・保存に失敗しました。")
                        continue
                self._jobs.remove(job)
                try:
                    self._complete(job, result)
                except Exception:
                    self._job_failed(job, "Conversationの検証または表示に失敗しました。")
            if self._closing:
                return
            if self._catalogue is not None and not self._catalogue_current(self._catalogue):
                self._invalidate_catalogue()
            if self.settings_worker.waiting_for_lock:
                self.window.statusBar().showMessage("設定の排他待機中です。画面操作と安全な終了は利用できます。")
            if (not self._routed and self._start_result is not None and self._start_result.ready
                    and self.settings is not None and self.store.phase is StoragePhase.READY):
                self._routed = True
                self._enter_startup()
            nav = self._navigation
            if nav is not None and self._current(nav):
                if nav.stage == "character" and nav.activation is not None:
                    if self.window.chat_activation is nav.activation:
                        identity = self.window.conversation_binding.navigation_identity
                        if identity.load is None and identity.selection is None:
                            # Accepted Character preparation owns its ordinary
                            # invalidation. Capture its actual empty handoff;
                            # never replace a cleanup-installed later load.
                            nav.binding = identity
                            if nav.ref is not None:
                                self._open(nav)
                            else:
                                nav.stage = "catalogue"
                                self._read_job("catalogue", nav,
                                    lambda submission: self.store.read_product_conversations(nav.profile.character_id, submission=submission))
                    elif not nav.activation.has_authority:
                        self._navigation_failed(nav, "character", "キャラクターの準備に失敗しました。")
                elif nav.stage == "opening" and nav.load is not None:
                    if nav.load.state is ConversationLoadState.READY:
                        nav.selection = self.window.conversation_binding.selection
                        nav.stage = "history"
                        self._read_job("history", nav, lambda submission: self.store.read_product_history(
                            nav.ref.conversation_id, character_id=nav.ref.character_id, submission=submission))
                    elif nav.load.state is not ConversationLoadState.LOADING:
                        self._navigation_failed(nav, "open", "指定したConversationは存在しないか、無効です。" + nav.load.state.value)
                elif nav.stage == "rendering":
                    try:
                        effect = self._effect()
                        current, rendered = self._run_effect(effect, lambda: self.window.chat_panel.apply_saved_history(
                            nav.selection, nav.history, nav.profile.display_name))
                    except Exception:
                        rendered = False
                        if self._effect_current(effect):
                            self._navigation_failed(nav, "render", "保存履歴を表示できませんでした。")
                    if rendered:
                        # A hidden native projection is not a completed open.
                        # Present it while send remains gated, then reobserve
                        # synchronous stack callbacks before remembering IDs.
                        if (current and self._view(self.chat_page) and self._current(nav)
                                and self.window.conversation_binding.selection is nav.selection
                                and self.stack.currentWidget() is self.chat_page
                                and self.window.chat_panel.saved_history_current(nav.selection, nav.history)):
                            nav.stage = "remembering"
                            self._settings_job("remember", nav, nav.ref)
            self._ensure_tracked_wait()
            if self.store.phase not in (StoragePhase.READY, StoragePhase.NOT_STARTED, StoragePhase.STARTING):
                self._ready = False
                if self._start_result is not None and self._start_result.ready and self.page != "error":
                    self._fail("Storageの利用が停止しました。保存責任を保持し、送信を停止しています。")
        finally:
            try:
                if isValid(self.window):
                    for value, action in self._destination_actions.items():
                        action.setEnabled(not self._entry_pending and not self._closing and self.settings is not None and not self._jobs
                                          and self.store.phase is StoragePhase.READY)
                        action.setChecked(self.settings is not None and self.settings.destination is value)
                    self._settings_action.setEnabled(not self._entry_pending and not self._closing
                        and self.settings is not None and not self._jobs and self.store.phase is StoragePhase.READY)
                    nav = self._navigation
                    self._list_action.setEnabled(self._list_navigation() is not None)
                    self._sub_action.setEnabled(self.sending_ready)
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
        if self.store.phase is not StoragePhase.READY:
            self.window.persistence_product.emergency.retry_storage()
            return
        if self.settings is None:
            self._settings_job("load")
        elif self._navigation is not None:
            nav = self._navigation
            if nav.recovery is not None:
                self.resume_conversation()
            else:
                self.select_character(nav.profile, text_only=nav.text_only, ref=nav.ref)
        else:
            self.character_selection()

    @_action
    def retry_history(self, nav):
        if self._current(nav) and nav.recovery == "render":
            self.resume_conversation()

    @_action
    def begin_shutdown(self):
        self._thread()
        if not self._closing:
            self._closing = True
            if self._navigation is not None:
                self._navigation.stage, self._navigation.recovery = "closing", None
            self._ready = False
            self._title_pending = False
            self._title_confirmation = None
            self.title_screen.setEnabled(False)
            self.settings_dialog.hide()
            self.settings_dialog.setEnabled(False)
            self._invalidate_catalogue()
            self.conversation_list.hide()
            self._list_action.setEnabled(False)
            self._sub_action.setEnabled(False)
            self._resume_action.setEnabled(False)
            self._create_action.setEnabled(False)
            self.settings_worker.close()  # queued writes retain their exact custody
            self.window.persistence_product.close_settings_workers()
            for button in self.panel.buttons:
                button.setEnabled(False)

    @_action
    def load_older_history(self):
        nav = self._navigation
        if not self.sending_ready or nav.stage != "ready" or not nav.history.has_older:
            return
        self._ready = False
        nav.stage = "history_older"
        self._read_job("history_older", nav, lambda submission: self.store.read_product_history(
            nav.ref.conversation_id, character_id=nav.ref.character_id,
            before_turn_seq=nav.history.turns[0].turn.turn_seq, submission=submission))
        self.window._refresh_chat_panel_state()

    def detach(self):
        if not self.settled:
            raise RuntimeError("startup ownership remains")
        self._timer.stop()
