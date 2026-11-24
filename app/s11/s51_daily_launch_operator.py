"""通常 GUI の起動設定と登録音声を、固定の HTTP 模擬返答で照合する。"""

from contextlib import closing
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
import sqlite3
from time import monotonic

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from app.llm.http_offline import SyntheticBackend
from app.llm.responses import LLMFailure, build_payload
from app.llm.structured_reply import GUIDANCE, project_reply
from app.normal.__main__ import main
from app.normal.audio import AudioPipeline, _QtPlayer
from app.normal.catalog import _defaults
from app.normal.controller import NormalController, synthetic_backend
from app.normal.irodori_launch import VoiceSnapshot
from app.normal.managed_voice import ManagedVoiceConnection
from app.normal.reference_audio import reference_audio
from app.normal.session_runtime import SessionRuntime
from app.normal.startup import StartupPreferences
from app.normal.tts_worker import TtsWorkerError
from app.normal.window import NormalWindow

from . import gate
from .daily_voice_gate import _canonical_receipt
from .daily_voice_operator import _digest, _guid, _require
from .gui_operator import _qt_device_snapshot
from .operator import _OWNER_FAILURE_STATES
from .output_recovery_operator import _Player


@dataclass(frozen=True)
class _Phase:
    index: int
    user: str
    full: str
    speech: str
    audio: bool
    tokens: tuple[int, int]


def _phases(scope):
    phases = []
    for index, item in enumerate(scope["phases"], 1):
        reply = project_reply(gate.canonical({"segments": item["segments"]}).decode("utf-8"))
        _require(item["index"] == index and item["launch"] == (1 if index < 3 else 2)
                 and item["audio"] is (index != 1) and len(reply.speech) == 1,
                 "s51_fixture_scope")
        phases.append(_Phase(index, item["user"], reply.text, reply.speech[0], item["audio"],
                             (item["input_tokens"], item["output_tokens"])))
    _require(len(phases) == 3, "s51_fixture_scope")
    return tuple(phases)


class _ClosedRuntime(SessionRuntime):
    def activate(self):
        raise LLMFailure("not_authorized")


class _OfflineBackend(SyntheticBackend):
    def __init__(self, pilot, phase, request, control):
        fixture = synthetic_backend(request, control)
        self.wire, self.delay, self.streams = fixture.wire, fixture.delay, []
        self.pilot, self.phase, self.request = pilot, phase, request
        self.attempted = False

    def connect_tcp(self, host, port, *args, **kwargs):
        _require(not self.attempted and host == "api.openai.com" and port == 443,
                 "s51_fixture_retry_or_endpoint")
        self.attempted = True
        self.pilot.check_action()
        self.pilot.ledger.reserve("post", self.phase.index)
        self.pilot.check_action()
        return super().connect_tcp(host, port, *args, **kwargs)

    def verify_return(self, generation):
        _require(self.request.generation == generation and self.attempted and len(self.streams) == 1,
                 "s51_mock_post_unconfirmed")
        stream, = self.streams
        head, separator, body = b"".join(stream.writes).partition(b"\r\n\r\n")
        _require(stream.closed and separator and head.startswith(b"POST /v1/responses HTTP/1.1\r\n")
                 and head.lower().split(b"\r\n").count(b"content-length: " + str(len(body)).encode("ascii")) == 1,
                 "s51_mock_post_unconfirmed")
        expected = build_payload(self.request)
        expected.pop("timeout")
        _require(gate.decode(body) == expected, "s51_mock_payload_mismatch")


class _PilotPlayer(_Player):
    disconnect_clip = None
    outcome_unconfirmed = "s51_playback_outcome_unconfirmed"

    def _play_state(self):
        return "turn"


class _Controller(NormalController):
    def __init__(self, pilot, target, **kwargs):
        self.pilot = pilot
        super().__init__(target, **kwargs, backend_factory=pilot.fixture_backend,
                         audio_factory=lambda root, **options: AudioPipeline(
                             root, player_factory=pilot.make_player, max_clips=1, **options))
        self.memory_enabled = self.memory_auto_search = False

    @property
    def can_send(self):
        return self.pilot.can_send() and super().can_send

    def send(self, text):
        p = self.pilot
        if not self.can_send:
            return False
        try:
            p.check_action()
            p.check_route()
            phase = p.next_phase
            _require(phase.user == text, "s51_fixed_input_mismatch")
            p.current = phase
            _require(super().send(text), "s51_send_refused")
            p.state = "turn"
            p.notice = "送信しました。返答全文の保存を確認しています。"
            return True
        except TtsWorkerError as error:
            p.fail(error.code)
        except Exception:
            p.fail("s51_send_refused")
        return False

    def set_mode(self, *_):
        return False

    def apply_preferences(self, *_args, **_kwargs):
        return False

    def configure_audio_backend(self, backend, model_id="synthetic-a"):
        if backend != "managed-irodori" or self.pilot.state != "voice_enable":
            return False
        return super().configure_audio_backend(backend, model_id)

    def enable_audio(self):
        p = self.pilot
        if not p.can_enable() or self.audio_backend != "managed-irodori":
            return False
        try:
            p.check_action()
            p.check_route()
            p.check_reference()
            p.state, p.notice = "preparing", "登録音源と出力の準備を確認しています。"
            _require(super().enable_audio(), "s51_audio_enable_unconfirmed")
            return True
        except TtsWorkerError as error:
            p.fail(error.code)
        except Exception:
            p.fail("s51_audio_enable_unconfirmed")
        return False

    def stop(self, reason="user_cancelled"):
        if reason == "user_cancelled" and not self.closing:
            self.pilot.fail("s51_user_stopped")
        super().stop(reason)

    def interrupt_resume(self):
        if not self.closing:
            self.pilot.fail("s51_interruption_detected")
        super().interrupt_resume()

    def _generation_final(self, event):
        self.pilot.final = event
        super()._generation_final(event)

    def _announce(self, state, message):
        if state in _OWNER_FAILURE_STATES:
            self.pilot.fail("s51_owner_unconfirmed")
        super()._announce(state, message)

    def _audio_call(self, method, *args):
        if method == "complete_speech" and self._voice_waits_for_save():
            # NormalController offers this once its terminal SQLite write settles.
            # Observe the reloaded history and persist the receipt before queuing.
            self.pilot.committed_speech = args
            return True
        result = super()._audio_call(method, *args)
        if self.audio_cleanup_unconfirmed:
            self.pilot.fail("s51_owner_unconfirmed")
        return result


class _Window(NormalWindow):
    def __init__(self, controller, **kwargs):
        super().__init__(controller, **kwargs)
        controls = QWidget()
        row = QHBoxLayout(controls)
        self.pilot_notice = QLabel()
        self.pilot_notice.setTextFormat(Qt.PlainText)
        self.pilot_notice.setWordWrap(True)
        row.addWidget(self.pilot_notice, 1)
        self.heard_button = QPushButton("指定の台詞を確認した")
        self.unheard_button = QPushButton("試聴を確認できない")
        self.heard_button.clicked.connect(lambda: controller.pilot.listen(True))
        self.unheard_button.clicked.connect(lambda: controller.pilot.listen(False))
        row.addWidget(self.heard_button)
        row.addWidget(self.unheard_button)
        self.centralWidget().layout().insertWidget(1, controls)
        self.render()

    def create_character_main(self, character_id):
        p = self.controller.pilot
        if not p.can_create_main() or character_id != p.character_id:
            return False
        try:
            p.check_action()
            p.check_route()
            return super().create_character_main(character_id)
        except TtsWorkerError as error:
            p.fail(error.code)
        except Exception:
            p.fail("s51_main_create_unconfirmed")
        return False

    def _refresh_picker_buttons(self, *_):
        super()._refresh_picker_buttons()
        if hasattr(self, "open_conversation_button"):
            p = self.controller.pilot
            self.open_main_button.setEnabled(False)
            self.open_conversation_button.setEnabled(False)
            self.create_main_button.setEnabled(self.create_main_button.isEnabled() and p.can_create_main()
                                               and self.character_picker.currentData() == p.character_id)

    def open_startup_settings(self):
        p = self.controller.pilot
        if p.launch != 1 or p.state != "destination" or not super().open_startup_settings():
            return False
        panel = self._startup_dialog.panel
        index = panel.destination_box.findData("last_conversation")
        for i in range(panel.destination_box.count()):
            panel.destination_box.model().item(i).setEnabled(i == index)
        panel.reload_button.hide()
        panel.destination_box.currentIndexChanged.connect(lambda current: panel.save_button.setEnabled(current == index))
        panel.save_button.setEnabled(panel.destination_box.currentIndex() == index)
        panel.save_button.clicked.disconnect(panel.save)
        panel.save_button.clicked.connect(lambda: p.save_destination(panel))
        return True

    def closeEvent(self, event):
        p = self.controller.pilot
        if p.state == "destination":
            try:
                p._check_destination()
            except TtsWorkerError as error:
                p.fail(error.code)
            except Exception:
                p.fail("s51_startup_save_unconfirmed")
        super().closeEvent(event)

    def render(self):
        super().render()
        if not hasattr(self, "pilot_notice"):
            return
        p = self.controller.pilot
        for widget in (self.provider_box, self.audio_source_box, self.character_box, self.conversation_box,
                       self.home_button, self.characters_button, self.settings_toggle, self.data_button,
                       self.memory_button, self.main_button, self.sub_button, self.adopt_button, self.manage_button):
            widget.setEnabled(False)
        for widget in (self.audio_toggle_button, self.audio_model_box, self.force_button):
            widget.hide()
        for tab in range(self.tabs.count() - 1):
            self.tabs.setTabEnabled(tab, False)
        self.registered_audio_button.setEnabled(self.registered_audio_button.isEnabled() and p.can_enable())
        self.startup_settings_button.setEnabled(self.startup_settings_button.isEnabled()
                                                and p.launch == 1 and p.state == "destination")
        self.heard_button.setVisible(p.state == "listen")
        self.unheard_button.setVisible(p.state == "listen")
        if p.notice != self.pilot_notice.text():
            self.pilot_notice.setText(p.notice)


class _Pilot:
    def __init__(self, scope, plan, ledger, *, launch, store_id, startup_path, device_reader,
                 player_factory, monitor_factory, on_window, clock):
        _require(type(launch) is int and launch in (1, 2) and _guid(store_id) and store_id == plan.store_id,
                 "s51_gui_scope")
        self.plan, self.ledger, self.launch, self.store_id = plan, ledger, launch, store_id
        self.device_reader, self.device_id = device_reader, plan.device_id_hex
        self.player_factory, self.monitor_factory, self.on_window = player_factory, monitor_factory, on_window
        self.clock = clock
        self.root = gate.safe_path(plan.group_root, exists=True)
        self.chat = gate.safe_path(Path(plan.launch.output_root).parent, exists=True)
        self.evidence = gate.safe_path(self.root / "evidence", exists=True)
        self.startup_path = gate.safe_path(startup_path, exists=True)
        _require(self.chat.is_relative_to(self.root) and self.startup_path.is_relative_to(self.root)
                 and not self.startup_path.is_relative_to(self.chat), "s51_startup_scope")
        self.character_id = plan.character_id
        self.phases = _phases(scope)
        self.start, self.end = (0, 2) if launch == 1 else (2, 3)
        self.native = self.controller = self.window = self.timer = None
        self.failure = self.current = self.final = self.committed_speech = self.grant = None
        self.main = self.settings = None
        self.players, self.playbacks, self.saved, self.backends = [], [], [], {}
        self.prior_usage = {}
        self.listener_confirmed = self.off_at_start = self.registering = False
        self.failure_recorded = False
        self.state, self.notice = "starting", "隔離した起動先と接続状態を確認しています。"

    def check_startup(self, preferences):
        expected = "character_selection" if self.launch == 1 else "last_conversation"
        recent = preferences.recent
        _require(preferences.available and not preferences.warning and recent is not None
                 and recent.root == str(self.chat) and recent.store_id == self.store_id
                 and preferences.destination == expected, "s51_startup_scope")
        if self.launch == 1:
            _require(preferences.last is None, "s51_first_startup_scope")
        else:
            prior, _ = _canonical_receipt(self.evidence / "gui-closed-1.json")
            last = preferences.last
            _require(last is not None and last.character_id == self.character_id
                     and prior.get("character_id") == self.character_id and prior.get("store_id") == self.store_id
                     and prior.get("conversation_id") == last.conversation_id and _guid(last.conversation_id)
                     and all(prior.get(key) is True for key in ("storage_closed", "audio_closed", "player_closed",
                         "native_closed", "generated_wavs_absent", "listener_confirmed")), "s51_restart_scope")
            self.main = last.conversation_id
            self.saved = [_canonical_receipt(self.evidence / f"saved-{index}.json")[0]
                          for index in range(1, self.start + 1)]
            _require(prior.get("saved_turns") == self.saved, "s51_restart_receipts")
            self.prior_usage = prior["usage_hashes"]

    def make_controller(self, target, **options):
        self.check_action()
        self.check_route()
        _require(target.root == self.chat and target.store_id == self.store_id
                 and options.get("managed_voice") is not None, "s51_target_scope")
        options["runtime"] = _ClosedRuntime()
        self.controller = c = _Controller(self, target, **options)
        self.timer = QTimer(c)
        self.timer.setInterval(75)
        self.timer.timeout.connect(self.poll)
        self.timer.start()
        return c

    def make_window(self, *args, **options):
        self.window = _Window(*args, **options)
        if self.monitor_factory is not None:
            self.monitor = self.monitor_factory(self.controller)
            self.monitor.audioOutputsChanged.connect(self.device_changed)
        if self.on_window is not None:
            QTimer.singleShot(0, self._drive_window)
        return self.window

    def _drive_window(self):
        try:
            self.on_window(self.window)
        except Exception:
            self.fail("s51_window_driver_failed")

    def route(self):
        default, available = self.device_reader()
        return "connected" if default == self.device_id and available.count(self.device_id) == 1 else "invalid"

    def check_route(self):
        _require(self.route() == "connected", "s51_output_changed")

    def device_changed(self):
        try:
            if not self.controller.closing:
                self.check_route()
        except Exception:
            self.fail("s51_output_changed")

    def check_action(self):
        _require(self.failure is None and self.clock() < self.ledger.deadline, "s51_action_cutoff")
        self.native.check()

    def fail(self, code):
        # Latch before callbacks or a retry can admit work. The GUI owner
        # requests cancellation before publishing a fault to the disk ledger.
        if self.failure is None:
            self.failure = code
            self.state = "failed"
            self.notice = "試用を中止しました。会話保存と音声資源の終了を確認しています。"

    def _record_failure(self):
        if self.failure is not None and not self.failure_recorded:
            self.failure_recorded = True
            self.native.fail(self.failure)

    def matches_main(self):
        c = self.controller
        selected = c.selected_conversation
        return (selected is not None and selected.role == "MAIN" and selected.id == self.main
                and selected.character_id == c.selected_character_id == self.character_id)

    def can_create_main(self):
        return self.launch == 1 and self.state == "create_main" and self.main is None

    def can_enable(self):
        c = self.controller
        return bool(c and self.state == "voice_enable" and c.can_configure_audio and self.matches_main())

    @property
    def next_phase(self):
        return self.phases[len(self.saved)] if len(self.saved) < self.end else None

    def can_send(self):
        c, phase = self.controller, self.next_phase
        if not c or phase is None or self.state != "send" or not c.idle_boundary() or not self.matches_main():
            return False
        if phase.audio:
            return c.audio_ready and not c.audio.busy
        return not c.audio.enabled and c.audio.physically_closed

    def fixture_backend(self, request, control):
        # Transport owner: only inspect captured values, never Qt or SQLite.
        self.check_action()
        phase = self.current
        profile = _defaults()[self.character_id]
        _require(phase is not None and phase.index not in self.backends and self.state == "turn"
                 and phase.index == len(self.saved) + 1 and request.user == phase.user
                 and request.character_id == self.character_id and request.conversation_id == self.main
                 and request.character_name == profile.display_name and request.persona == profile.build_instructions() + GUIDANCE
                 and request.structured_reply and request.provider == "openai-http-offline"
                 and request.llm_settings == self.settings and request.memory_context == ""
                 and request.history == tuple((prior.user, prior.full) for prior in self.phases[:phase.index - 1]),
                 "s51_fixture_request_scope")
        backend = _OfflineBackend(self, phase, request, control)
        self.backends[phase.index] = backend
        return backend

    def make_player(self, *, parent):
        self.check_action()
        phase = self.next_phase
        _require(self.state == "preparing" and phase is not None and phase.audio and not self.players,
                 "s51_player_scope")
        player = _PilotPlayer(self, phase, self.player_factory(parent=parent))
        self.players.append(player)
        return player

    def authorize_generation(self, clip, frame):
        self.check_action()
        grant = self.grant
        if grant is None or self.state != "turn" or clip != grant[0].index or (
                frame.get("text") != grant[0].speech or frame.get("character_session_id") != self.character_id):
            return None
        saved, _ = _canonical_receipt(self.evidence / f"saved-{clip}.json")
        _require(saved == self.saved[-1] and _digest(saved) == grant[1], "s51_generation_receipt_changed")
        return grant[1]

    def check_reference(self):
        pin = self.plan.reference_file
        ref = reference_audio(self.chat, self.character_id, confirm=True)
        _require(ref is not None and ref.digest == pin.sha256 and ref.identity[3] == pin.bytes,
                 "s51_reference_mismatch")

    def _rows(self, count, *, display=False):
        c = self.controller
        database = gate.safe_path(c.storage.target.database, exists=True)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=.5)) as db:
            rows = db.execute("SELECT turn_id, turn_seq, status, user_text, assistant_text FROM turns "
                              "WHERE conversation_id=? ORDER BY turn_seq", (self.main,)).fetchall()
            roles = db.execute("SELECT conversation_id, character_id, role, main_id FROM normal_conversation_roles").fetchall()
            _require(roles == [(self.main, self.character_id, "MAIN", self.main)]
                     and db.execute("SELECT COUNT(*) FROM turns").fetchone()[0] == count, "s51_conversation_scope")
        expected = self.phases[:count]
        _require(len(rows) == count and all(_guid(row[0]) for row in rows)
                 and [row[1:] for row in rows] == [(phase.index, "SUCCEEDED", phase.user, phase.full) for phase in expected],
                 "s51_sqlite_history_mismatch")
        if display:
            history = "\n\n".join(f"あなた [保存済み]\n{phase.user}\n\nキャラクター\n{phase.full}" for phase in expected)
            _require(self.matches_main() and self.window.page == "conversation"
                     and [(row.id, row.seq, row.status, row.user, row.assistant) for row in c.snapshot.turns] == rows
                     and self.window.history.toPlainText() == history, "s51_gui_history_mismatch")
        return rows

    def _record(self, phase, turn_id, generation):
        return dict(scope_sha256=self.plan.scope_sha256, store_id=self.store_id, index=phase.index, character="A",
                    conversation_id=self.main, turn_id=turn_id, generation=generation, seq=phase.index,
                    full_sha256=_digest(phase.full), speech_sha256=_digest(phase.speech))

    def _check_saved(self, *, display=False):
        rows = self._rows(len(self.saved), display=display)
        for phase, row, saved in zip(self.phases[:len(rows)], rows, self.saved, strict=True):
            persisted, _ = _canonical_receipt(self.evidence / f"saved-{phase.index}.json")
            generation = saved.get("generation")
            _require(_guid(generation) and persisted == saved == self._record(phase, row[0], generation),
                     "s51_saved_receipt_changed")

    def _usage_hashes(self):
        ledger = self.controller.usage_ledger
        records = {record["generation"]: record for record in ledger.records}
        _require(len(records) == len(self.saved) == len({row["generation"] for row in self.saved})
                 and not ledger.warnings and not ledger.unconfirmed_generations, "s51_usage_unconfirmed")
        hashes = {}
        for saved in self.saved:
            generation = saved["generation"]
            row = records[generation]
            filename = generation + ".json"
            raw = gate.read_bounded(ledger.directory / filename)
            tokens = self.phases[saved["index"] - 1].tokens
            _require(gate.decode(raw) == row and row["state"] == "reported" and row["outcome"] == "SUCCEEDED"
                     and row["source"] == "synthetic" and row["model"] == self.settings.model
                     and (row["usage"]["input_tokens"], row["usage"]["output_tokens"]) == tokens,
                     "s51_usage_unconfirmed")
            hashes[filename] = sha256(raw).hexdigest()
        _require(all(hashes.get(key) == value for key, value in self.prior_usage.items()), "s51_prior_usage_changed")
        return hashes

    def _check_initial_off(self):
        c = self.controller
        _require(c.mode == "http-offline" and c.api_access_state == "closed" and not c.runtime.enabled
                 and not c.session_requests_used and not c.audio.enabled and c.audio.physically_closed
                 and not self.players and not self.backends and not self.playbacks, "s51_initial_connection")

    def _initialize(self):
        c, window = self.controller, self.window
        if not c.idle_boundary() or window.navigation_pending:
            return
        self._check_initial_off()
        self.off_at_start = True
        if self.launch == 1:
            _require(window.page == "character_selection" and c.selected_conversation is None,
                     "s51_initial_character_selection")
            self.state, self.notice = "create_main", "指定キャラクターを選び、初回のメイン会話を作成してください。"
        else:
            _require(window.page == "conversation" and self.matches_main(), "s51_restart_main_unconfirmed")
            self._initialize_main()

    def _initialize_main(self):
        c = self.controller
        if self.launch == 1:
            selected = c.selected_conversation
            if selected is None:
                return
            self.main = selected.id
            _require(_guid(self.main) and self.matches_main(), "s51_main_unconfirmed")
            if not self.registering:
                pin = self.plan.reference_file
                pin.verify()
                self.check_action()
                self.registering = True
                _require(c.register_reference_audio(self.character_id, pin.path, None), "s51_reference_registration")
                return
            _require(c.protection_result is not None and c.protection_result.outcome == "complete", "s51_reference_registration")
        self._check_initial_off()
        self.check_reference()
        if self.launch == 1:
            settings = replace(c.preferences, structured_reply=True, max_session_requests=2)
            _require(NormalController.apply_preferences(c, settings), "s51_structured_settings_unconfirmed")
            self.window._fill_preferences()
        _require(c.preferences.structured_reply and c.preferences.max_session_requests == 2, "s51_settings_changed")
        self.settings = c.preferences.llm
        self._check_saved(display=True)
        _require(self._usage_hashes() == self.prior_usage, "s51_startup_usage_mismatch")
        if self.launch == 1:
            self._prompt_send()
        else:
            self.state = "voice_enable"
            self.notice = "前回の会話2件と音声OFFを確認しました。「登録音源の音声を有効化」を押してください。"

    def _prompt_send(self):
        self.state = "send"
        self.notice = f"「{self.next_phase.user}」と入力し、「送信」を押してください。"

    def _observe_save(self):
        c, phase, event = self.controller, self.current, self.final
        _require(event is not None and _guid(event.generation) and event.text == phase.full
                 and event.speech == (phase.speech,), "s51_structured_reply_mismatch")
        row = self._rows(phase.index, display=True)[-1]
        backend = self.backends[phase.index]
        backend.verify_return(event.generation)
        record = self._record(phase, row[0], event.generation)
        path = self.evidence / f"saved-{phase.index}.json"
        gate.write_once(path, record)
        _require(_canonical_receipt(path)[0] == record, "s51_saved_receipt_unconfirmed")
        self.saved.append(record)
        self._usage_hashes()
        if not phase.audio:
            _require(not self.players and not self.playbacks and not c.audio.enabled and c.audio.physically_closed,
                     "s51_first_turn_audio_unconfirmed")
            self.state, self.notice = "voice_enable", "全文を保存しました。「登録音源の音声を有効化」を押してください。"
            return
        _require(c.audio.enabled and c.audio_ready and self.committed_speech == (event.generation, event.speech),
                 "s51_save_release_unconfirmed")
        self.check_reference()
        self.grant = phase, _digest(record)
        _require(c.audio._complete_speech_chunks(event.generation, event.speech), "s51_speech_queue_unconfirmed")
        self.notice = "全文を保存しました。AW920Hで「受け取りました。」の試聴を確認してください。"

    def _settle_playback(self):
        c = self.controller
        _require(c.audio.enabled, "s51_voice_lost")
        if not self.playbacks:
            return
        player, = self.players
        if player.path.exists() or not player.is_quiescent() or c.audio._garbage or c.audio.busy:
            return
        playback, = self.playbacks
        _require(self.grant is not None and playback["clip"] == self.current.index and player._exact_player_route()
                 and (not self.native.live or player.pcm_drained), "s51_playback_release_unconfirmed")
        playback["output_device_id_hex"] = self.device_id
        self.grant = None
        self.state, self.notice = "listen", "AW920Hで指定の台詞が1回聞こえたか、記録してください。"

    def listen(self, heard):
        if self.state != "listen":
            return
        try:
            self.check_action()
            self.check_route()
            gate.write_once(self.evidence / f"listener-{self.launch}.json", dict(confirmed=heard))
            _require(heard, "s51_listener_unconfirmed")
            self.listener_confirmed = True
            self.state = "destination" if self.launch == 1 else "complete"
            self.notice = ("起動先設定を開き、「前回開いた会話」を保存してください。" if self.launch == 1
                           else "試聴を記録しました。「終了」を押してください。")
            self.window.render()
        except TtsWorkerError as error:
            self.fail(error.code)
        except Exception:
            self.fail("s51_listener_unconfirmed")

    def _destination_saved(self):
        persisted = StartupPreferences(self.startup_path)
        recent, last = persisted.recent, persisted.last
        _require(persisted.available and not persisted.warning and recent is not None
                 and recent.root == str(self.chat) and recent.store_id == self.store_id and last is not None
                 and last.character_id == self.character_id and last.conversation_id == self.main,
                 "s51_startup_save_unconfirmed")
        return persisted.destination == "last_conversation"

    def _check_destination(self):
        if self._destination_saved():
            self.state, self.notice = "complete", "起動先設定を保存しました。「終了」を押してください。"

    def save_destination(self, panel):
        try:
            self.check_action()
            self.check_route()
            _require(self.state == "destination" and panel.destination_box.currentData() == "last_conversation"
                     and panel.save(), "s51_startup_save_unconfirmed")
            self._check_destination()
        except TtsWorkerError as error:
            self.fail(error.code)
        except Exception:
            self.fail("s51_startup_save_unconfirmed")

    def _advance(self):
        c = self.controller
        if self.state == "starting":
            self._initialize()
        elif self.state == "create_main" and c.idle_boundary() and not self.window.navigation_pending:
            self._initialize_main()
        elif self.state == "preparing":
            _require(c.audio.enabled and (c.audio_ready or c.audio.busy), "s51_voice_prepare_unconfirmed")
            if c.audio_ready:
                self._prompt_send()
        elif self.state == "turn" and c.idle_boundary() and not c._jobs:
            if len(self.saved) < self.current.index:
                self._observe_save()
            else:
                self._settle_playback()
        elif self.state == "destination":
            self._check_destination()

    def poll(self):
        c = self.controller
        try:
            if self.clock() >= self.ledger.deadline and c.state != "closed":
                self.fail("s51_owner_return_unconfirmed")
            if c.state in _OWNER_FAILURE_STATES or c.audio_cleanup_unconfirmed:
                self.fail("s51_owner_unconfirmed")
            if c.closing and self.state != "complete":
                self.fail("s51_closed_before_confirmation")
            if self.failure:
                try:
                    if not c.closing:
                        c.begin_close()
                finally:
                    self._record_failure()
            elif not c.closing:
                self.check_action()
                self.check_route()
                self._advance()
            if self.window is not None:
                self.window.render()
        except TtsWorkerError as error:
            self.fail(error.code)
        except Exception:
            self.fail("s51_gui_observation_failed")

    def run(self, native):
        self.native = native
        _require(native.plan == self.plan, "s51_native_plan_mismatch")
        self.check_action()
        connection = ManagedVoiceConnection(self.plan.launch, native.peer_factory, VoiceSnapshot(self.plan.settings),
                                            store_id=self.store_id)
        try:
            status = main(["--mode", "http-offline"], managed_voice=connection, _composition=self)
        finally:
            if self.timer is not None:
                self.timer.stop()
        if self.failure:
            self._record_failure()
            gate.refused(self.failure)
        c = self.controller
        _require(status == 0 and self.state == "complete" and self.off_at_start and self.listener_confirmed
                 and self._destination_saved() and c.state == "closed" and c.storage.physically_closed
                 and c.audio.physically_closed and all(player.physically_closed for player in self.players)
                 and c.api_access_state == "closed" and not c.runtime.enabled and not c._jobs
                 and len(self.saved) == self.end and tuple(self.backends) == tuple(range(self.start + 1, self.end + 1))
                 and c.session_requests_used == self.end - self.start and len(self.playbacks) == 1,
                 "s51_owner_return_unconfirmed")
        _require(len(native.verify_completed()) == 1, "s51_native_return_unconfirmed")
        self._check_saved()
        self.check_reference()
        _require(all(not any(path.rglob("*.wav")) for path in (self.chat / "audio", Path(self.plan.launch.work_root))),
                 "s51_generated_wavs_present")
        return dict(store_id=self.store_id, character_id=self.character_id, conversation_id=self.main,
                    off_at_start=True, connection_closed_at_start=True, fixture_posts=c.session_requests_used,
                    saved_turns=self.saved[self.start:], usage_hashes=self._usage_hashes(), playbacks=self.playbacks,
                    listener_confirmed=True, connection_closed=True, storage_closed=True, audio_closed=True,
                    player_closed=True, generated_wavs_absent=True)


def run_gui(scope, plan, ledger, *, launch, native, store_id, startup_path, device_reader=_qt_device_snapshot,
            player_factory=None, monitor_factory=None, on_window=None, clock=monotonic):
    """Call the regular GUI entry with one process's bounded pilot composition."""
    modelled = player_factory is not None
    if not modelled:
        from PySide6.QtMultimedia import QMediaDevices
        _require(on_window is None and monitor_factory is None, "s51_live_gui_override_refused")
        player_factory, monitor_factory = _QtPlayer, QMediaDevices
    try:
        pilot = _Pilot(scope, plan, ledger, launch=launch, store_id=store_id, startup_path=startup_path,
                       device_reader=device_reader, player_factory=player_factory, monitor_factory=monitor_factory,
                       on_window=on_window, clock=clock)
        with native(authorize_generation=pilot.authorize_generation) as authority:
            _require(authority.live is not modelled, "s51_native_mode_refused")
            result = pilot.run(authority)
        _require(authority.closed, "s51_native_return_unconfirmed")
        return dict(result, native_closed=True)
    except BaseException:
        ledger.fail()
        raise
