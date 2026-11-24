"""S48 の一回試用。通常 GUI・保存担当・既定 Qt 出力を使う隔離入口。"""

from contextlib import closing
from dataclasses import dataclass, replace
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
from time import monotonic

from PySide6.QtCore import QEventLoop
from PySide6.QtWidgets import QApplication, QAbstractButton, QComboBox, QLabel, QPushButton

from app.llm.http_offline import SyntheticBackend
from app.llm.responses import build_payload
from app.llm.structured_reply import GUIDANCE, project_reply
from app.normal.audio import AudioPipeline, OUTPUT_LOST, PLAYBACK_FAILED, _QtPlayer, _inspect
from app.normal.catalog import _defaults
from app.normal.controller import NormalController
from app.normal.irodori_launch import VoiceSnapshot, canonical
from app.normal.managed_voice import ManagedVoiceConnection
from app.normal.reference_audio import reference_audio
from app.normal.storage import NormalTarget
from app.normal.tts_worker import TtsWorkerError
from app.normal.window import NormalWindow
from app.s1.window import SleepFilter
from app.services.windows_read_lease import ReadLeaseError, WindowsReadLease

from . import gate
from .daily_voice_operator import _digest, _guid, _require
from .gui_operator import _qt_device_snapshot
from .operator import _OWNER_FAILURE_STATES


_OFF_SECONDS = 3.0
_PROGRESS_MAX_AGE = .12
# Windows can report the sink stopping before its output list reflects the loss.
DISCONNECT_CONFIRM_SECONDS = 2.0
_LANES = ("1-A", "3-A")
_CHARACTER = "s1-akari"
_OFF_STATES = ("disconnected", "offline_turn")
_RESTORE_STATES = ("wait_restore", "off_window", "third_enable")
_DISCONNECTED_COUNTS = dict(gui_launches=1, mock_posts=2, native_launches=1, synth_attempts=1, playback_attempts=1)


@dataclass(frozen=True)
class _Phase:
    index: int
    fixture: str
    full: str
    speech: str


def _phases(scope):
    phases = []
    shapes = (("narration", "quote", "speech"), ("narration", "speech"), ("narration", "speech"))
    for index, (item, shape) in enumerate(zip(scope["phases"], shapes, strict=True), 1):
        segments = item["segments"]
        audio_count = int(index != 2)
        _require(type(item["step"]) is int and item["step"] == index
                 and item["state"] == ("connected", "disconnected", "reconnected")[index - 1]
                 and item["mock_posts"] == 1 and item["synth_attempts"] == audio_count
                 and item["playback_attempts"] == audio_count
                 and tuple(segment["kind"] for segment in segments) == shape, "s48_fixture_scope")
        fixture = canonical({"segments": segments}).decode("utf-8")
        reply = project_reply(fixture)
        _require(len(reply.speech) == 1, "s48_fixture_scope")
        phases.append(_Phase(index, fixture, reply.text, reply.speech[0]))
    return tuple(phases)


def _valid_input(text):
    if type(text) is not str or "\0" in text or not 1 <= len(text.strip()) <= 120:
        return False
    try:
        text.encode("utf-8")
    except UnicodeError:
        return False
    return True


class _FixtureBackend(SyntheticBackend):
    def __init__(self, phase, pilot):
        super().__init__(phase.fixture, delay=0)
        self.phase, self.pilot = phase, pilot
        self.attempted = False

    def connect_tcp(self, host, port, *args, **kwargs):
        _require(not self.attempted and host == "api.openai.com" and port == 443, "s48_fixture_retry_or_endpoint")
        self.attempted = True
        self.pilot.check_action()
        self.pilot.ledger.reserve("post", self.phase.index)
        self.pilot.check_action()
        return super().connect_tcp(host, port, *args, **kwargs)


class _Player:
    """Observe the default adapter and gate the exact playback at its entry."""

    disconnect_clip = 1
    outcome_unconfirmed = "s48_playback_outcome_unconfirmed"

    def __init__(self, pilot, phase, inner):
        self.pilot, self.phase, self.inner = pilot, phase, inner
        self.playback_id = self.path = self.metadata = self.last_progress = None
        self.lease = None
        self.lease_release_failed = False
        self.release_event = None
        self.pcm_backend = None
        self.pcm_drained = False
        self.pcm_output_failed = False
        self.events = []
        self.requires_lease = pilot.native.live or os.name == "nt"

    def arm_output(self):
        try:
            self.pilot.check_action()
            _require(self.pilot.route() == "connected" and self.inner.arm_output()
                     and self._exact_player_route(), "s48_arm_route_unconfirmed")
            return True
        except TtsWorkerError as error:
            self.pilot.fail(error.code)
        except Exception:
            self.pilot.fail("s48_arm_route_unconfirmed")
        return False

    def _exact_player_route(self):
        if self.pilot.route() != "connected":
            return False
        if not isinstance(self.inner, _QtPlayer):
            return True
        output = self.inner._output
        return (self.inner._device_id.hex() == self.pilot.device_id
                and (output is None or bytes(output.device().id()).hex() == self.pilot.device_id))

    def _play_state(self):
        return "first_turn" if self.phase.index == self.disconnect_clip else "third_turn"

    def _terminal_outcome(self, outcome):
        if self.phase.index == self.disconnect_clip:
            return "failed" if outcome == "failed" else "cancelled"
        return "completed"

    def _samples_progress(self):
        return self.phase.index == self.disconnect_clip

    def play(self, path, *, playback_id, start_authorized):
        pilot, phase = self.pilot, self.phase

        def authorized():
            try:
                if not start_authorized():
                    return False
                pilot.check_action()
                _require(pilot.state == self._play_state()
                         and pilot.grant is not None and pilot.grant[0] is phase
                         and self._exact_player_route(), "s48_play_route_unconfirmed")
                if self.requires_lease and self.playback_id is not None:
                    _require(self.lease is not None, "s48_play_lease_unconfirmed")
                if isinstance(self.inner, _QtPlayer):
                    # Stock AudioPlayer checks again after backend construction
                    # and before play(). Refuse its QMediaPlayer format fallback.
                    from app.services.pcm_playback import PcmPlayback
                    owner = self.inner.player
                    attempt = None if owner is None else owner._current
                    if attempt is not None:
                        _require(attempt.playback_id == playback_id and isinstance(attempt.backend, PcmPlayback),
                                 "s48_play_format_unconfirmed")
                        if self.pcm_backend is None:
                            self.pcm_backend = attempt.backend
                            self.pcm_backend.outputIdle.connect(self._pcm_drained)
                            self.pcm_backend.errorOccurred.connect(self._pcm_failed)
                return start_authorized()
            except TtsWorkerError as error:
                pilot.fail(error.code)
            except Exception:
                pilot.fail("s48_play_route_unconfirmed")
            return False

        try:
            _require(self.playback_id is None and _guid(playback_id) and authorized()
                     and len(pilot.saved) == phase.index, "s48_play_refused")
            path = gate.safe_path(path, exists=True)
            if self.requires_lease:
                self.lease = WindowsReadLease()
                self.lease.acquire(path)
            receipt = pilot.native.generation_result(phase.index)
            path_sha = _digest(str(path))
            identity, digest = _inspect(path)
            _require(receipt["clip"] == phase.index and receipt["output_path_sha256"] == path_sha
                     and receipt["wav_sha256"] == digest and receipt["file_bytes"] == identity[2],
                     "s48_play_source_mismatch")
            pilot.ledger.reserve("play", phase.index, playback_id=playback_id, wav_sha256=digest)
            self.playback_id, self.path = playback_id, path
            self.metadata = dict(clip=phase.index, generation=pilot.saved[-1]["generation"], playback_id=playback_id,
                                 wav_sha256=digest, output_path_sha256=path_sha, file_bytes=identity[2])
            _require(authorized() and self.inner.play(path, playback_id=playback_id, start_authorized=authorized),
                     "s48_play_start_unconfirmed")
            return True
        except TtsWorkerError as error:
            pilot.fail(error.code)
        except ReadLeaseError:
            pilot.fail("s48_play_lease_unconfirmed")
        except Exception:
            pilot.fail("s48_play_start_unconfirmed")
        if self.inner.is_quiescent():
            if not self._return_lease():
                self.release_event = ("released", playback_id, "")
        return False

    def _pcm_drained(self, _at):
        self.pcm_drained = True

    def _pcm_failed(self, _error, _message):
        self.pcm_output_failed = True

    def _return_lease(self):
        if self.lease is not None:
            try:
                self.lease.close()
                self.lease = None
            except ReadLeaseError:
                self.lease_release_failed = True
                return False
        self.lease_release_failed = False
        return True

    def sample(self):
        if not self._samples_progress() or self.events != [("started", "")]:
            return
        progress = self.inner.unplayed_pcm(self.playback_id)
        if progress is not None and 0 < progress[0] < progress[1]:
            self.last_progress = (*progress, self.pilot.clock())

    def poll(self):
        events = []
        for event in self.inner.poll():
            kind, playback_id, _ = event
            if kind == "released" and playback_id == self.playback_id and not self._return_lease():
                self.release_event = event
            else:
                events.append(event)
        if self.release_event is not None and self.lease is None:
            events.append(self.release_event)
            self.release_event = None
        pilot = self.pilot
        for kind, playback_id, outcome in events:
            if pilot.failure:
                break
            if playback_id != self.playback_id or self.metadata is None:
                pilot.fail("s48_playback_identity_unconfirmed")
                break
            if self.phase.index == self.disconnect_clip and kind == "terminal" and pilot.disconnect is None:
                try:
                    pilot.first_terminal(self, outcome)
                except TtsWorkerError as error:
                    pilot.fail(error.code)
                    break
            wanted_terminal = self.metadata.get("terminal", self._terminal_outcome(outcome))
            self.events.append((kind, outcome))
            expected = [("started", ""), ("terminal", wanted_terminal), ("released", "")]
            if self.events != expected[:len(self.events)]:
                pilot.fail(self.outcome_unconfirmed)
                break
            if kind == "terminal":
                self.metadata["terminal"] = outcome
            if kind == "released":
                pilot.playbacks.append(dict(self.metadata, source_released=True))
        return events

    def stop(self):
        self.inner.stop()

    def shutdown(self):
        self.inner.shutdown()

    def retry_cleanup(self):
        self.inner.retry_cleanup()
        if self.lease_release_failed and self.inner.is_quiescent():
            self._return_lease()

    def is_quiescent(self):
        return self.inner.is_quiescent() and self.lease is None and self.release_event is None

    @property
    def output_problem(self):
        return self.inner.output_problem

    @property
    def cleanup_unconfirmed(self):
        return self.inner.cleanup_unconfirmed or self.lease_release_failed

    @property
    def can_retry_cleanup(self):
        return self.inner.can_retry_cleanup or self.lease_release_failed

    @property
    def physically_closed(self):
        return self.inner.physically_closed and self.lease is None and self.release_event is None


class _Controller(NormalController):
    def __init__(self, pilot, target, connection, app):
        self.pilot = pilot
        super().__init__(target, mode="http-offline", managed_voice=connection, parent=app,
                         backend_factory=pilot.fixture_backend,
                         audio_factory=lambda root, **kwargs: AudioPipeline(
                             root, player_factory=pilot.make_player, max_clips=1, **kwargs))
        self.memory_enabled = self.memory_auto_search = False

    @property
    def can_send(self):
        return self.pilot.can_send and super().can_send

    def send(self, text):
        if not self.can_send or not _valid_input(text):
            return False
        try:
            pilot = self.pilot
            pilot.check_action()
            pilot.observe_route()
            _require(self.can_send and super().send(text.strip()), "s48_send_refused")
            pilot.inputs.append(text.strip())
            pilot.set_state({"first_ready": "first_turn", "disconnected": "offline_turn",
                             "third_ready": "third_turn"}[pilot.state], "返答を会話に保存しています。")
            return True
        except TtsWorkerError as error:
            self.pilot.fail(error.code)
            return False
        except Exception:
            self.pilot.fail("s48_send_refused")
            return False

    def enable_audio(self):
        pilot = self.pilot
        if not pilot.can_enable:
            return False
        try:
            pilot.check_action()
            pilot.observe_route()
            # A route snapshot can withdraw readiness before its Qt notification arrives.
            if not pilot.can_enable or (pilot.state == "third_enable" and not pilot.record_restore()):
                return False
            pilot.set_state("prepare_first" if pilot.state == "first_enable" else "prepare_third",
                            "登録音声を準備しています。")
            _require(super().enable_audio(), "s48_enable_refused")
            return True
        except TtsWorkerError as error:
            pilot.fail(error.code)
            return False
        except Exception:
            pilot.fail("s48_enable_refused")
            return False

    def _generation(self, request):
        self.pilot.check_request(request)
        return super()._generation(request)

    def _generation_failed(self, code):
        self.pilot.fail("s48_fixture_generation_failed")
        return super()._generation_failed(code)

    def _audio_call(self, method, *args):
        if method == "complete_speech":
            if self.pilot.held is not None:
                self.pilot.fail("s48_duplicate_speech")
            self.pilot.held = args
            return None
        if method in ("delta", "complete"):
            return None
        return super()._audio_call(method, *args)

    def poll(self):
        self.pilot.before_poll()
        super().poll()
        self.pilot.after_poll()

    def begin_close(self):
        if not self.pilot.completed and not self.closing:
            self.pilot.fail("s48_operator_closed")
        super().begin_close()

    def interrupt_resume(self):
        self.pilot.fail("s48_suspend_resume")
        super().interrupt_resume()

    def _announce(self, state, message):
        if state in _OWNER_FAILURE_STATES:
            self.pilot.fail("s48_owner_unconfirmed")
        super()._announce(state, message)

    def set_mode(self, *args):
        return False

    def enable_api(self):
        return False


class _Window(NormalWindow):
    def __init__(self, controller):
        super().__init__(controller, distinguish_audio_stop=True)
        self.pilot_notice = QLabel()
        self.pilot_notice.setWordWrap(True)
        self.pilot_notice.setAccessibleName("S48 試用の操作案内")
        self.heard_button = QPushButton("すべて確認できた")
        self.unconfirmed_button = QPushButton("確認できない項目があった")
        self.heard_button.clicked.connect(lambda: controller.pilot.listen(True))
        self.unconfirmed_button.clicked.connect(lambda: controller.pilot.listen(False))
        layout = self.conversation_page.layout()
        for control in (self.pilot_notice, self.heard_button, self.unconfirmed_button):
            layout.insertWidget(layout.indexOf(self.editor), control)

    def _accepted(self, text):
        if self.editor.toPlainText().strip() == text:
            self.editor.clear()

    def _refresh_send_availability(self):
        super()._refresh_send_availability()
        self.send_button.setEnabled(self.send_button.isEnabled() and _valid_input(self.editor.toPlainText()))

    def render(self):
        super().render()
        if not hasattr(self, "pilot_notice"):
            return
        c, pilot = self.controller, self.controller.pilot
        allowed = {self.send_button, self.audio_toggle_button, self.close_button,
                   self.heard_button, self.unconfirmed_button}
        if c.closing:
            allowed.update((self.audio_retry_button, self.retry_button))
        for button in self.findChildren(QAbstractButton):
            if button not in allowed:
                button.setEnabled(False)
        for box in self.findChildren(QComboBox):
            box.setEnabled(False)
        self.force_button.hide()
        self.editor.setReadOnly(c.closing or pilot.failure is not None or pilot.completed)
        self.editor_hint.setText("前後の空白を除いて1～120文字。個人情報は入力しないでください。")
        self.audio_toggle_button.setEnabled(pilot.can_enable)
        self._refresh_send_availability()
        for button in (self.heard_button, self.unconfirmed_button):
            button.setVisible(pilot.state == "listen" and not c.closing and not pilot.failure)
        self.close_button.setText("終了" if pilot.completed or c.closing else "試用を中断")
        self.setWindowTitle("Puella Partner — S48 音声出力の切断・復帰")
        self.pilot_notice.setText(pilot.notice)

    def _confirm_exit_drafts(self):
        return True


class _Pilot:
    def __init__(self, scope, scope_sha256, ledger, device_reader, player_factory, monitor_factory, clock):
        self.scope_sha256, self.ledger = scope_sha256, ledger
        self.device_reader, self.player_factory, self.clock = device_reader, player_factory, clock
        self.monitor_factory = monitor_factory
        self.phases = _phases(scope)
        paths = scope["paths"]
        self.root = gate.safe_path(paths["run_root"], exists=True)
        self.chat, self.evidence, self.workers = (self.root / name for name in ("chat", "evidence", "workers"))
        _require(Path(paths["normal_store"]) == self.chat and Path(paths["evidence"]) == self.evidence
                 and Path(paths["worker_root"]) == self.workers and not self.chat.exists(), "s48_gui_namespace")
        self.reference = scope["reference"]["source"]
        self.reference_path = Path(paths["private_reference_input"])
        self.device_id = scope["output"]["device_id_hex"]
        self.device_sha = sha256(bytes.fromhex(self.device_id)).hexdigest()
        _require(scope["reference"]["character_id"] == _CHARACTER and self.device_sha == scope["output"]["device_id_sha256"]
                 and scope["output"]["fallback"] is False and scope["output"]["application_gain"] == .05,
                 "s48_gui_scope")
        self.native = self.controller = self.window = self.monitor = None
        self.failure = self.main = self.held = self.grant = None
        self.disconnect = self.disconnected_save = self.reconnect_off = self.off_since = None
        self.pending_disconnect = None
        self.endpoint_seen_at = None
        self.registering = self.completed = False
        self.state = "starting"
        self.notice = "音声OFFで起動しました。会話と登録用の参照音源を確認しています。"
        self.inputs, self.saved, self.players, self.playbacks = [], [], [], []
        self.backends = {}

    @property
    def can_send(self):
        c = self.controller
        if (c is None or self.failure or not c.idle_boundary() or c.selected_character_id != _CHARACTER
                or c.selected_conversation is None or c.selected_conversation.id != self.main):
            return False
        if self.state == "disconnected":
            # Old playback and the worker can still be returning after S48 OFF.
            return not c.audio.enabled
        return self.state in ("first_ready", "third_ready") and c.audio_ready and not c.audio.busy

    @property
    def can_enable(self):
        c = self.controller
        return bool(c is not None and not self.failure and self.state in ("first_enable", "third_enable")
                    and c.idle_boundary() and c.selected_character_id == _CHARACTER
                    and c.audio_backend == "managed-irodori" and not c.audio.enabled and c.audio.physically_closed)

    def set_state(self, state, notice):
        self.state, self.notice = state, notice
        if self.window is not None:
            self.window.render()

    def check_action(self):
        _require(self.failure is None and self.clock() < self.ledger.deadline, "s48_action_cutoff")
        self.native.check()

    def fail(self, code):
        if self.failure is None:
            self.failure = code
            self.notice = "試用を中止しました。会話保存と音声資源の終了を確認しています。"
            if self.native is not None:
                self.native.fail(code)
            else:
                self.ledger.fail()

    def route(self):
        default, available = self.device_reader()
        count = available.count(self.device_id)
        if count == 1 and default == self.device_id:
            return "connected"
        if default and default != self.device_id and available.count(default) == 1:
            if count == 0:
                return "absent"
            if count == 1:
                return "waiting_default"
        return "invalid"

    def observe_route(self):
        route = self.route()
        if (self.state in _OFF_STATES
                or (self.state in ("first_turn", "confirm_disconnect") and self.disconnect is not None)):
            _require(route == "absent", "s48_required_absence_lost")
            return
        if self.state == "confirm_disconnect":
            witness, terminal_at = self.pending_disconnect
            delay = self.clock() - terminal_at
            _require(0 <= delay < DISCONNECT_CONFIRM_SECONDS, "s48_disconnect_confirmation_timeout")
            _require(route in ("connected", "waiting_default", "absent"), "s48_unexpected_output")
            if route == "absent":
                self.disconnect = dict(witness, observation_order="terminal_first",
                                       confirmation_delay_us=int(delay * 1_000_000),
                                       endpoint_absent=True, alternate_default=True)
            return
        if self.state in _RESTORE_STATES:
            if route != "connected":
                self.reset_restore_window()
            return
        if route == "connected":
            if self.state == "first_turn" and self.players:
                self.players[0].sample()
            return
        _require(route == "absent" and self.state == "first_turn" and bool(self.players), "s48_unexpected_output")
        self.endpoint_seen_at = self.clock()
        witness = self._disconnect_witness(self.players[0], self.endpoint_seen_at)
        self.disconnect = dict(witness, observation_order="endpoint_first", endpoint_absent=True, alternate_default=True)

    def first_terminal(self, player, outcome):
        _require(outcome in ("cancelled", "failed"), "s48_first_playback_ended_before_disconnect")
        _require(self.state == "first_turn" and self.pending_disconnect is None, "s48_playback_outcome_unconfirmed")
        _require((outcome == "failed" and player.pcm_output_failed)
                 or (outcome == "cancelled" and player.output_problem == OUTPUT_LOST),
                 "s48_first_playback_ended_before_disconnect")
        terminal_at = self.clock()
        self.pending_disconnect = (self._disconnect_witness(player, terminal_at), terminal_at)
        self.grant = None
        # This is called inside the audio poll, before source release can clear the clip.
        self.state = "confirm_disconnect"
        self.notice = "音声が停止しました。Windowsの出力一覧でAW920Hの切断を確認しています。"

    def _disconnect_witness(self, old, observed_at):
        c = self.controller
        progress = old.last_progress
        _require(old.events == [("started", "")] and progress is not None and not old.pcm_drained
                 and c.audio._playing is not None
                 and c.audio._playing.id == old.playback_id, "s48_active_playback_unconfirmed")
        processed, duration, at = progress
        age = observed_at - at
        age_us = int(age * 1_000_000)
        _require(0 <= age <= _PROGRESS_MAX_AGE and processed + age_us < duration, "s48_unplayed_pcm_unconfirmed")
        return dict(clip=1, playback_id=old.playback_id, pcm_processed_us=processed,
                    pcm_duration_us=duration, progress_age_us=age_us)

    def device_changed(self):
        c = self.controller
        if not self.failure and not self.completed and c is not None and not c.closing:
            try:
                # A queued change can report the same snapshot after a short excursion.
                _require(self.state not in _OFF_STATES, "s48_required_absence_lost")
                if self.state in _RESTORE_STATES:
                    self.reset_restore_window()
                else:
                    self.observe_route()
            except TtsWorkerError as error:
                self.fail(error.code)
            except Exception:
                self.fail("s48_device_observation_unconfirmed")

    def make_player(self, *, parent):
        self.check_action()
        phase_index = {"prepare_first": 1, "prepare_third": 3}.get(self.state)
        _require(phase_index is not None and len(self.players) == (0 if phase_index == 1 else 1),
                 "s48_player_scope")
        player = _Player(self, self.phases[phase_index - 1], self.player_factory(parent=parent))
        self.players.append(player)
        return player

    def authorize_generation(self, clip, frame):
        self.check_action()
        grant = self.grant
        if grant is not None and clip == grant[0].index and frame.get("text") == grant[0].speech and (
                frame.get("character_session_id") == _CHARACTER):
            return grant[1]
        return None

    def check_request(self, request):
        self.check_action()
        index = {"first_turn": 1, "offline_turn": 2, "third_turn": 3}.get(self.state)
        profile = _defaults()[_CHARACTER]
        _require(index is not None and len(self.inputs) == index and len(self.saved) == index - 1
                 and request.character_id == _CHARACTER and request.character_name == profile.display_name
                 and request.persona == profile.build_instructions() + GUIDANCE
                 and request.conversation_id == self.main and request.user == self.inputs[-1]
                 and request.provider == "openai-http-offline" and request.structured_reply
                 and request.history == tuple(zip(self.inputs[:-1], (phase.full for phase in self.phases)))
                 and request.memory_context == "", "s48_fixture_request_scope")

    def fixture_backend(self, request, _control):
        self.check_request(request)
        phase = self.phases[len(self.inputs) - 1]
        _require(phase.index not in self.backends, "s48_fixture_retry_or_endpoint")
        backend = _FixtureBackend(phase, self)
        self.backends[phase.index] = (request, backend)
        return backend

    def _check_http_return(self, phase, generation):
        request, backend = self.backends[phase.index]
        _require(request.generation == generation and backend.attempted and len(backend.streams) == 1,
                 "s48_fixture_http_count")
        stream = backend.streams[0]
        head, separator, body = b"".join(stream.writes).partition(b"\r\n\r\n")
        _require(stream.closed and separator and head.startswith(b"POST /v1/responses HTTP/1.1\r\n")
                 and len(re.findall(br"(?i)\r\ncontent-length: " + str(len(body)).encode() + br"(?:\r\n|$)", head)) == 1,
                 "s48_fixture_http_return")
        payload, expected = gate.decode(body), build_payload(request)
        _require(all(payload.get(key) == expected[key] for key in ("instructions", "input", "text", "stream", "store")),
                 "s48_fixture_http_payload")

    def _saved_rows(self, count, *, display=False, closed=False):
        c = self.controller
        database = gate.safe_path(c.storage.target.database, exists=True)
        mode = "?mode=ro&immutable=1" if closed else "?mode=ro"
        with closing(sqlite3.connect(database.as_uri() + mode, uri=True, timeout=.5)) as db:
            rows = db.execute("SELECT turn_id, turn_seq, status, user_text, assistant_text FROM turns "
                              "WHERE conversation_id=? ORDER BY turn_seq", (self.main,)).fetchall()
            roles = db.execute("SELECT conversation_id, character_id, role, main_id FROM normal_conversation_roles").fetchall()
            _require(roles == [(self.main, _CHARACTER, "MAIN", self.main)]
                     and db.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == count, "s48_conversation_scope")
        expected = tuple(zip(self.inputs[:count], (phase.full for phase in self.phases)))
        _require(len(rows) == count and len(expected) == count and all(_guid(row[0]) for row in rows)
                 and [row[1:] for row in rows] == [(seq, "SUCCEEDED", user, full)
                     for seq, (user, full) in enumerate(expected, 1)], "s48_sqlite_history_mismatch")
        if display:
            selected = c.selected_conversation
            expected_gui = "\n\n".join(f"あなた [保存済み]\n{user}\n\nキャラクター\n{full}" for user, full in expected)
            _require(selected is not None and selected.id == self.main and selected.character_id == _CHARACTER
                     and selected.role == "MAIN" and c.selected_character_id == _CHARACTER
                     and [(row.id, row.seq, row.status, row.user, row.assistant) for row in c.snapshot.turns] == rows
                     and self.window.history.toPlainText() == expected_gui, "s48_gui_history_mismatch")
        return rows

    def _check_reference(self):
        ref = reference_audio(self.chat, _CHARACTER, confirm=True)
        _require(ref is not None and ref.digest == self.reference["sha256"]
                 and ref.identity[3] == self.reference["bytes"], "s48_reference_mismatch")

    def _initialize(self):
        c = self.controller
        _require(not c.audio.enabled and c.audio.physically_closed and not self.players and not self.backends,
                 "s48_initial_audio_not_off")
        if c.selected_character_id != _CHARACTER:
            _require(c.select_character(_CHARACTER), "s48_character_selection_refused")
            return
        if c.selected_conversation is None:
            _require(c.create_main(), "s48_main_create_refused")
            return
        selected = c.selected_conversation
        _require(selected.role == "MAIN" and selected.character_id == _CHARACTER and _guid(selected.id),
                 "s48_main_unconfirmed")
        self.main = selected.id
        if not self.registering:
            pin = self.native.plan.reference_file
            _require(Path(pin.path) == self.reference_path and pin.sha256 == self.reference["sha256"]
                     and pin.bytes == self.reference["bytes"], "s48_reference_pin")
            pin.verify()
            self.registering = True
            _require(c.register_reference_audio(_CHARACTER, pin.path, None), "s48_reference_registration_refused")
            return
        _require(c.protection_result.outcome == "complete", "s48_reference_registration_unconfirmed")
        self._check_reference()
        _require(c.apply_preferences(replace(c.preferences, structured_reply=True, max_session_requests=3))
                 and c.configure_audio_backend("managed-irodori"), "s48_settings_refused")
        self._saved_rows(0, display=True)
        self.set_state("first_enable", "音声OFFを確認しました。「キャラクター音声を有効化」を押してください。"
                       "最初の返答が聞こえ始めたら、再生が終わる前に AW920H を切断してください。")

    def _observe_save(self):
        index, c = len(self.inputs), self.controller
        phase = self.phases[index - 1]
        self.check_action()
        self.observe_route()
        _require(self.held is not None and _guid(self.held[0]) and self.held[1] == (phase.speech,),
                 "s48_speech_mismatch")
        generation = self.held[0]
        row = self._saved_rows(index, display=True)[-1]
        self._check_http_return(phase, generation)
        record = dict(scope_sha256=self.scope_sha256, index=index, character="A", conversation_id=self.main,
                      turn_id=row[0], generation=generation, seq=row[1], full_sha256=_digest(phase.full),
                      speech_sha256=_digest(phase.speech))
        gate.write_once(self.evidence / f"saved-{index}.json", record)
        self.saved.append(record)
        self.held = None
        if index == 2:
            _require(not c.audio.enabled and c.audio._current is None and len(self.players) == 1
                     and self.players[0].playback_id == self.disconnect["playback_id"], "s48_offline_audio_unconfirmed")
            _require(self.ledger.counts() == _DISCONNECTED_COUNTS, "s48_offline_admission_count")
            self.disconnected_save = dict(step=2, endpoint_absent_from_acceptance_to_commit=True,
                                          synth_attempts=1, playback_attempts=1)
            gate.write_once(self.evidence / "disconnected-save.json", self.disconnected_save)
            self.set_state("wait_restore", "切断中に入力と返答が保存されました。AW920H を再接続し、Windows の既定出力に戻してください。")
            return
        _require(c.audio_ready and c.audio.enabled, "s48_voice_unprepared")
        self._check_reference()
        self.grant = (phase, sha256(canonical(record)).hexdigest())
        # The fixed plan grants a single synthesis for the full classified line,
        # including internal Japanese sentence boundaries. Release after commit.
        _require(c.audio._complete_speech_chunks(generation, (phase.speech,)), "s48_speech_release_refused")
        self.notice = "全文を保存しました。本人の台詞だけを再生します。"

    def _after_first(self):
        c, old = self.controller, self.players[0]
        if old.events == [("started", "")] and self.disconnect is None:
            self.notice = "最初の音声を再生中です。聞こえ始めたら、再生が終わる前に AW920H を切断してください。"
        if self.disconnect is None and self.pending_disconnect is None:
            _require(c.audio.enabled and c.audio.busy, "s48_first_playback_missing")
            return
        stopped = (not c.audio.enabled and c.audio._output_notice in (OUTPUT_LOST, PLAYBACK_FAILED)
                   and len(old.events) >= 2 and old.events[1][0] == "terminal")
        if self.endpoint_seen_at is not None:
            delay = self.clock() - self.endpoint_seen_at
            _require(0 <= delay < DISCONNECT_CONFIRM_SECONDS, "s48_standard_output_stop_unconfirmed")
            if not stopped:
                self.notice = "AW920Hの切断を検知しました。音声の停止を確認しています。"
                return
            self.disconnect["confirmation_delay_us"] = int(delay * 1_000_000)
        _require(stopped, "s48_standard_output_stop_unconfirmed")
        if self.disconnect is None:
            return
        gate.write_once(self.evidence / "disconnect.json", self.disconnect)
        self.pending_disconnect = None
        self.endpoint_seen_at = None
        self.grant = None
        self.set_state("disconnected", "AW920H の切断と音声OFFを確認しました。"
                       "音声が聞こえている間に切断した場合は、再接続する前に2件目を送信してください。")

    def _old_returned(self):
        c, old = self.controller, self.players[0]
        if not c.audio.physically_closed:
            return False
        _require(not c.audio.enabled and not c.audio.busy and c.audio._player is None and c.audio._worker is None
                 and c.audio._current is None and len(self.players) == 1 and len(self.playbacks) == 1
                 and old.physically_closed and old.is_quiescent() and not old.path.exists() and not c.audio._garbage
                 and tuple(self.native.lanes_returned) == (_LANES[0],), "s48_old_returns_unconfirmed")
        old.poll()  # Detect any stale or extra event even after the normal owner detached.
        _require(not self.failure, "s48_old_returns_unconfirmed")
        return True

    def _after_restore(self):
        if not self._old_returned():
            return
        if self.route() != "connected":
            self.reset_restore_window()
            return
        if self.off_since is None:
            _require(self.ledger.counts() == _DISCONNECTED_COUNTS, "s48_offline_admission_count")
            self.off_since = self.clock()
            self.set_state("off_window", "AW920H が既定出力に戻りました。音声OFFのまま3秒間、再生が始まらないことを確認します。")
        elif self.state == "off_window" and self.clock() - self.off_since >= _OFF_SECONDS:
            self.set_state("third_enable", "復帰後も音声OFFで、前の音声は再生されませんでした。"
                           "「キャラクター音声を有効化」を押してください。")

    def reset_restore_window(self):
        self.off_since = None
        if self.state != "wait_restore":
            self.set_state("wait_restore", "音声はOFFです。AW920H が既定出力で3秒間安定するまで待っています。")

    def record_restore(self):
        # The ready button is provisional. Persist only the interval used by a manual action.
        _require(self._old_returned(), "s48_old_returns_unconfirmed")
        _require(self.ledger.counts() == _DISCONNECTED_COUNTS, "s48_offline_admission_count")
        self.observe_route()
        if not self.can_enable:
            return False
        elapsed = self.clock() - self.off_since
        _require(elapsed >= _OFF_SECONDS, "s48_off_route_interval_unconfirmed")
        self.reconnect_off = dict(device_id_sha256=self.device_sha, elapsed_us=int(elapsed * 1_000_000),
                                  old_wav_absent=True, old_source_released=True, old_player_closed=True,
                                  old_worker_returned=True, playbacks_at_start=1, playbacks_at_end=1)
        gate.write_once(self.evidence / "reconnect-off.json", self.reconnect_off)
        return True

    def _after_third(self):
        c = self.controller
        old, new = self.players
        if len(self.playbacks) < 2:
            _require(c.audio.enabled and c.audio.busy, "s48_third_playback_missing")
            return
        _require(new.is_quiescent() and not new.path.exists() and not c.audio._garbage
                 and old.playback_id != new.playback_id and self.saved[0]["generation"] != self.saved[2]["generation"],
                 "s48_third_playback_return_unconfirmed")
        self.grant = None
        self.set_state("listen", "初回の台詞が聞こえている間にAW920Hを切断したこと、"
                       "再接続後の音声OFF中に前の台詞が流れなかったこと、"
                       "再有効化後に新しい台詞が聞こえたことを確認してください。")

    def listen(self, heard):
        if self.state != "listen" or self.failure:
            return
        try:
            self.check_action()
            self.observe_route()
            gate.write_once(self.evidence / "listener.json", dict(initial_speech=heard, new_speech=heard,
                                                                  disconnect_initiated_during_playback=heard,
                                                                  old_speech_absent_while_off=heard))
            _require(heard, "s48_listener_unconfirmed")
            self.completed = True
            self.set_state("close", "音声の確認を記録しました。「終了」を押してください。")
        except TtsWorkerError as error:
            self.fail(error.code)
        except Exception:
            self.fail("s48_listener_unconfirmed")

    def before_poll(self):
        c = self.controller
        if c is None or c.closing:
            return
        if not self.failure and not self.completed:
            try:
                self.check_action()
                self.observe_route()
            except TtsWorkerError as error:
                self.fail(error.code)
            except Exception:
                self.fail("s48_device_observation_unconfirmed")
        if self.failure or (self.completed and self.clock() >= self.ledger.deadline):
            c.begin_close()

    def after_poll(self):
        c = self.controller
        if c is None:
            return
        try:
            if c._audio_fault or c.audio.cleanup_faulted or c.audio.last_close_failure is not None:
                self.fail("s48_audio_owner_unconfirmed")
            if not c.closing and not self.failure and not self.completed:
                self.observe_route()
                if c.idle_boundary():
                    self._advance()
        except TtsWorkerError as error:
            self.fail(error.code)
        except Exception:
            self.fail("s48_operator_unconfirmed")
        if self.failure and not c.closing:
            c.begin_close()
        if self.window is not None:
            self.window.pilot_notice.setText(self.notice)

    def _advance(self):
        c = self.controller
        if self.state == "starting":
            self._initialize()
        elif self.state in ("prepare_first", "prepare_third"):
            if c.audio_ready:
                first = self.state == "prepare_first"
                notice = ("1件目を入力して送信してください。返答が聞こえ始めたら AW920H を切断します。"
                          if first else "3件目の新しいメッセージを入力して送信してください。")
                self.set_state("first_ready" if first else "third_ready", notice)
            else:
                _require(c.audio.enabled and c.audio.busy, "s48_prepare_unconfirmed")
        elif self.state in ("first_turn", "offline_turn", "third_turn"):
            if len(self.saved) < len(self.inputs):
                self._observe_save()
            elif self.state == "first_turn":
                self._after_first()
            elif self.state == "third_turn":
                self._after_third()
        elif self.state == "confirm_disconnect":
            self._after_first()
        elif self.state in _RESTORE_STATES:
            self._after_restore()

    def run(self, native):
        self.native = native
        _require(native.plan.device_id_hex == self.device_id, "s48_gui_scope")
        app = QApplication.instance() or QApplication(["Puella Partner"])
        old_quit = app.quitOnLastWindowClosed()
        app.setQuitOnLastWindowClosed(False)
        sleep_filter = None
        try:
            self.check_action()
            _require(self.route() == "connected", "s48_initial_route_unconfirmed")
            if self.monitor_factory is not None:
                self.monitor = self.monitor_factory(app)
                self.monitor.audioOutputsChanged.connect(self.device_changed)
            target = NormalTarget.prepare(self.chat, create=True)
            gate.safe_path(target.root / "audio").mkdir()
            connection = ManagedVoiceConnection(native.plan.launch, native.peer_factory, VoiceSnapshot(native.plan.settings))
            self.controller = c = _Controller(self, target, connection, app)
            loop = QEventLoop()
            c.closed.connect(loop.quit)
            try:
                self.window = _Window(c)
                sleep_filter = SleepFilter(c)
                app.installNativeEventFilter(sleep_filter)
                self.window.show()
                self.window.render()
            except Exception:
                self.fail("s48_window_unconfirmed")
                c.begin_close()
            if c.state != "closed":
                loop.exec()
            if self.failure:
                gate.refused(self.failure)
            _require(c.state == "closed" and self.completed and c.audio.physically_closed and c.storage.physically_closed
                     and all(player.physically_closed for player in self.players) and not c._jobs and not c.api_enabled
                     and not c.audio._garbage and len(self.saved) == len(self.backends) == c.session_requests_used == 3
                     and len(self.players) == len(self.playbacks) == 2 and self.disconnect is not None
                     and self.disconnected_save is not None and self.reconnect_off is not None, "s48_owner_return_unconfirmed")
            _require(tuple(native.verify_completed()) == _LANES, "s48_native_return_unconfirmed")
            self._saved_rows(3, closed=True)
            self._check_reference()
            _require(all(not any(part.rglob("*.wav")) for part in (self.chat / "audio", self.workers)),
                     "s48_generated_wavs_present")
            return dict(store_id=target.store_id, conversation_id=self.main, off_at_start=True, fixture_posts=3,
                        saved_turns=self.saved, playbacks=self.playbacks, disconnect=self.disconnect,
                        disconnected_save=self.disconnected_save, reconnect_off=self.reconnect_off,
                        listener_heard_initial_speech=True, listener_heard_new_speech=True,
                        disconnect_initiated_during_playback=True,
                        old_speech_absent_while_off=True, storage_closed=True,
                        audio_closed=True, player_closed=True, generated_wavs_absent=True)
        finally:
            if sleep_filter is not None:
                app.removeNativeEventFilter(sleep_filter)
            if self.monitor is not None:
                self.monitor.audioOutputsChanged.disconnect(self.device_changed)
                self.monitor.deleteLater()
            app.setQuitOnLastWindowClosed(old_quit)


def _run(scope, plans, approvals, ledger, *, scope_sha256, native_factory, device_reader,
         player_factory, monitor_factory, clock, live):
    try:
        pilot = _Pilot(scope, scope_sha256, ledger, device_reader, player_factory, monitor_factory, clock)
        with native_factory(plans, approvals, ledger, authorize_generation=pilot.authorize_generation) as native:
            _require(native.live is live, "s48_native_mode_refused")
            proof = pilot.run(native)
        _require(native.closed, "s48_native_return_unconfirmed")
        ledger.finish_launch()
        return dict(proof, native_closed=True)
    except Exception:
        ledger.fail()
        raise


def run_output_recovery_gui(scope, plans, approvals, ledger, *, scope_sha256):
    """Run with the supervisor-admitted GUI ledger and matching Native authority."""
    from PySide6.QtMultimedia import QMediaDevices

    from .output_recovery_gate import SCOPE_SHA256, approved_output_recovery_native

    _require(scope_sha256 == SCOPE_SHA256
             == sha256(canonical(scope) + b"\n").hexdigest(), "s48_gui_scope")
    return _run(scope, plans, approvals, ledger, scope_sha256=scope_sha256,
                native_factory=approved_output_recovery_native, device_reader=_qt_device_snapshot,
                player_factory=_QtPlayer, monitor_factory=QMediaDevices, clock=monotonic, live=True)


def run_output_recovery_gui_modelled(scope, plans, ledger, *, scope_sha256, native_factory, device_reader,
                                    player_factory, monitor_factory=None, clock=monotonic):
    """Run the same GUI and storage path with isolated synthetic hardware leaves."""
    return _run(scope, plans, (), ledger, scope_sha256=scope_sha256, native_factory=native_factory,
                device_reader=device_reader, player_factory=player_factory, monitor_factory=monitor_factory,
                clock=clock, live=False)
