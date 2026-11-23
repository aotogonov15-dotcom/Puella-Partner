"""Run the one-turn GUI with a copy registered through the normal store."""

from contextlib import ExitStack
from pathlib import Path

from app.normal.controller import NormalController
from app.normal.irodori_launch import VoiceSnapshot
from app.normal.managed_voice import ManagedVoiceConnection
from app.normal.tts_worker import TtsWorkerError
from . import gate
from .gui_operator import (_GuiController, _GuiOperator, _physical_player, _qt_device_snapshot, _run_gui)
from .managed_reference_gate import RESULT_PREFIX, approved_managed_reference_run


class _ManagedGuiController(_GuiController):
    def __init__(self, target, session, peer_factory, **kwargs):
        self.registration_ready = False
        connection = ManagedVoiceConnection(session.plan.launch, peer_factory, VoiceSnapshot(session.plan.settings))
        super().__init__(target, session, peer_factory, managed_voice=connection, **kwargs)

    @property
    def can_manage_conversations(self):
        return self.registration_ready and super().can_manage_conversations

    def _bind_trial_voice(self):
        try:
            self.plan.verify_registered()
        except (OSError, ValueError, TtsWorkerError):
            self.session.fail("s44_registered_reference_mismatch")
            return False
        return NormalController.configure_audio_backend(self, "managed-irodori")


class _ManagedGuiOperator(_GuiOperator):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.registration_started = False
        self.registration_handles = ExitStack()
        self.registration_privacy = None
        if self.session.live:
            from app.services.emergency_files import WindowsPrivacy
            self.registration_privacy = WindowsPrivacy(strict_release=True)

    def _reference_result_prefix(self):
        return RESULT_PREFIX

    def complete(self):
        if not self.controller.registration_ready or not super().complete():
            return False
        try:
            self.plan.verify_registered()
            return True
        except (OSError, ValueError, TtsWorkerError):
            self.session.fail("s44_registered_reference_mismatch")
            return False

    def _controller(self, target, audio_factory):
        controller = _ManagedGuiController(target, self.session, self.peer_factory, audio_factory=audio_factory)
        controller.reference_completed.connect(self._registered)
        return controller

    def poll(self):
        super().poll()
        self._register_if_ready()

    def _register_if_ready(self):
        controller = self.controller
        if (controller is None or self.registration_started or not controller._admitted()
                or not controller.can_protect_data):
            return
        self.registration_started = True
        try:
            self.plan.verify_reference()
            self.plan.verify_rights()
            self.session.check()
            if controller.selected_character_id != self.plan.character_id:
                gate.refused("s44_registration_failed")
            if self.registration_privacy is not None:
                directory = Path(self.plan.registered_pin.path).parent
                self.registration_handles.enter_context(self.registration_privacy.fresh_directory(directory))
            controller._start_protection("save_reference_audio", (self.plan.character_id, self.plan.reference_file.path, None),
                                         "隔離した保存先に参照音源を登録しています。")
        except Exception:
            try:
                if not controller.protection_busy:
                    self.registration_handles.close()
            finally:
                self.fail("s44_registration_failed")

    def _registered(self, result):
        try:
            with self.registration_handles:
                if result.outcome != "complete" or not self.controller._admitted():
                    gate.refused("s44_registration_failed")
                self.plan.verify_registered()
                if self.registration_privacy is not None:
                    self.registration_privacy.check(Path(self.plan.registered_pin.path).parent, directory=True)
                    self.registration_privacy.check(self.plan.registered_pin.path, directory=False)
                gate.write_once(Path(self.plan.root) / "evidence" / "registered-source.json", self.plan.registered_evidence())
            self.session.check()
            self.controller.registration_ready = True
        except Exception:
            self.fail("s44_registration_failed")


def run_approved_managed_reference_gui_trial(plan, approval):
    """Trusted operator entry after approval of this exact S44 plan and output."""
    from .transport import trial_peer_factory

    with approved_managed_reference_run(plan, approval) as session:
        return _run_gui(session, lambda spec: trial_peer_factory(session, spec),
                        lambda binding: _physical_player(session, binding), _qt_device_snapshot,
                        operator_type=_ManagedGuiOperator)
