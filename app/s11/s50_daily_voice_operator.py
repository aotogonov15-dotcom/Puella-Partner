"""S50's two-run script for the normal GUI, store, and registered voice owners."""

from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QEventLoop
from PySide6.QtWidgets import QApplication, QAbstractButton, QComboBox, QLabel, QPushButton

from app.llm.offline import synthetic_events
from app.llm.structured_reply import GUIDANCE, project_reply
from app.normal.audio import AudioPipeline, OUTPUT_LOST, PLAYBACK_FAILED, _QtPlayer
from app.normal.catalog import _defaults
from app.normal.controller import NormalController, _SyntheticRegistry
from app.normal.irodori_launch import VoiceSnapshot, canonical
from app.normal.managed_voice import ManagedVoiceConnection
from app.normal.session_runtime import SessionRuntime
from app.normal.storage import NormalTarget
from app.normal.tts_worker import TtsWorkerError
from app.normal.window import NormalWindow
from app.s1.window import SleepFilter

from . import gate
from .daily_voice_operator import _digest, _guid, _require
from .gui_operator import _qt_device_snapshot
from .output_recovery_operator import (
    DISCONNECT_CONFIRM_SECONDS, _FixtureBackend, _Pilot as _RecoveryPilot, _Player, _PROGRESS_MAX_AGE,
)


_CHARACTER = "s1-akari"
_MODEL = "gpt-5.4-mini-2026-03-17"
_ACTIONS = (
    "OFF_TEXT_ONLY", "STOP_BY_AUDIO_BUTTON_WHILE_PLAYING", "DISCONNECT_AW920H_WHILE_PLAYING",
    "SAVE_WHILE_AW920H_ABSENT", "PLAY_NEW_REPLY_AFTER_MANUAL_REENABLE",
)
_CLIPS = {1: (2,), 2: (3, 5)}
_SPANS = {1: (0, 2), 2: (2, 5)}
_RESTORE = ("wait_restore", "off_window", "restore_enable")
_DISCONNECTED_COUNTS = {"gui_launches": 2, "mock_posts": 4, "native_launches": 2,
                        "reference_preparations": 2, "synth_attempts": 2, "playback_attempts": 2}
_STOP_TERMINALS = ("cancelled", "completed", "failed")


def verified_audio_stop(click, request, terminal, playback):
    """Require active PCM at the click and the same playback's cancellation and release."""
    if any(type(row) is not dict for row in (click, request, terminal, playback)):
        return False
    progress = click.get("progress")
    identity = playback.get("playback_id")
    if (not _guid(identity) or type(progress) is not dict
            or any(type(row.get("clip")) is not int or row["clip"] != 2 or row.get("playback_id") != identity
                   for row in (click, request, terminal, playback, progress))):
        return False
    clicked, requested, ended = (row.get("observed_at_us") for row in (click, request, terminal))
    processed, duration, age = (progress.get(key) for key in ("pcm_processed_us", "pcm_duration_us", "progress_age_us"))
    return (all(type(value) is int for value in (clicked, requested, ended, processed, duration, age))
            and 0 <= clicked <= requested <= ended and 0 <= age <= int(_PROGRESS_MAX_AGE * 1_000_000)
            and 0 < processed and processed + age + requested - clicked < duration
            and terminal.get("outcome") == playback.get("terminal") == "cancelled"
            and playback.get("source_released") is True)


@dataclass(frozen=True)
class _Phase:
    index: int
    fixture: str
    full: str
    speech: str
    user: str


def _phases(scope):
    turns = []
    for index, (row, action) in enumerate(zip(scope["phases"], _ACTIONS, strict=True), 1):
        _require((row["index"], row["launch"], row["history_pairs"], row["audio_action"],
                  row["input_tokens"], row["output_tokens"])
                 == (index, 1 if index <= 2 else 2, index - 1, action, 900, 72)
                 and tuple(part["kind"] for part in row["segments"]) == ("narration", "quote", "speech")
                 and type(row["user"]) is str and 0 < len(row["user"].encode("utf-8")) <= 240,
                 "s50_fixture_scope")
        fixture = canonical({"segments": row["segments"]}).decode("utf-8")
        reply = project_reply(fixture)
        _require(len(reply.speech) == 1 and 0 < len(reply.speech[0].encode("utf-8")) <= 240,
                 "s50_fixture_speech")
        turns.append(_Phase(index, fixture, reply.text, reply.speech[0], row["user"]))
    _require(len({row.speech for row in turns}) == len({row.user for row in turns}) == 5, "s50_fixture_scope")
    return tuple(turns)


class _UsageFixture(_FixtureBackend):
    def __init__(self, phase, pilot):
        super().__init__(phase, pilot)
        events = list(synthetic_events(phase.fixture))
        events[-1]["response"].update(model=_MODEL, service_tier="default",
            usage=dict(input_tokens=900, output_tokens=72, total_tokens=972))
        body = b"".join(b"event: " + event["type"].encode("ascii") + b"\ndata: " + canonical(event) + b"\n\n"
                        for event in events)
        self.wire = (b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\nContent-Length: "
                     + str(len(body)).encode("ascii") + b"\r\n\r\n" + body)


class _DailyPlayer(_Player):
    disconnect_clip = 3
    outcome_unconfirmed = "s50_playback_outcome_unconfirmed"

    def _play_state(self):
        return "turn"

    def _terminal_outcome(self, outcome):
        if self.phase.index == 2 and outcome in _STOP_TERMINALS:
            return outcome
        return super()._terminal_outcome(outcome)

    def _samples_progress(self):
        return self.phase.index in (2, 3)

    def poll(self):
        events = super().poll()
        if self.phase.index == 2 and self.metadata is not None and self.pilot.stop_terminal is None:
            for event, identity, outcome in events:
                if event == "terminal" and identity == self.playback_id and outcome in _STOP_TERMINALS:
                    self.pilot.record_stop_terminal(identity, outcome)
                    break
        return events


class _Controller(NormalController):
    def __init__(self, pilot, target, connection, app):
        self.pilot = pilot
        self._stop_dispatching = False
        runtime = SessionRuntime(registry_factory=_SyntheticRegistry, backend_factory=pilot.fixture_backend)
        super().__init__(target, mode="openai", managed_voice=connection, runtime=runtime, parent=app,
                         audio_factory=lambda root, **kwargs: AudioPipeline(
                             root, player_factory=pilot.make_player, max_clips=1, **kwargs))
        self.memory_enabled = self.memory_auto_search = False

    @property
    def provider_label(self):
        return "S50 試用 / 模擬HTTP・外部送信なし"

    @property
    def can_send(self):
        return self.pilot.can_send and super().can_send

    def send(self, text):
        p = self.pilot
        if not self.can_send or p.next_phase is None or p.next_phase.user != text:
            return False
        try:
            p.check_action()
            p.observe_route()
            _require(self.can_send, "s50_send_route_changed")
            p.current = p.next_phase
            _require(super().send(text), "s50_send_refused")
            p.set_state("turn", "入力と返答を保存しています。")
            return True
        except TtsWorkerError as error:
            p.fail(error.code)
        except Exception:
            p.fail("s50_send_refused")
        return False

    def enable_api(self):
        p = self.pilot
        if not p.can_consent or not p.window.api_consent.isChecked():
            return False
        try:
            p.check_action()
            _require(super().enable_api(), "s50_mock_enable_refused")
            self.notice = "模擬HTTPへの送信をこの起動中だけ有効にしました。"
            p.set_state("ready" if p.launch == 1 else "voice_enable",
                        "音声OFFのまま1件目を送信してください。" if p.launch == 1
                        else "再開した会話で「登録音源の音声を有効化」を押してください。")
            return True
        except TtsWorkerError as error:
            p.fail(error.code)
            return False

    def enable_audio(self):
        p = self.pilot
        if not p.can_enable:
            return False
        try:
            p.check_action()
            p.observe_route()
            if not p.can_enable:
                return False
            if p.state == "restore_enable":
                p.record_restore()
            p.preparing = p.next_phase
            p.set_state("prepare", "登録音声を準備しています。")
            _require(super().enable_audio(), "s50_voice_enable_refused")
            return True
        except TtsWorkerError as error:
            p.fail(error.code)
        except Exception:
            p.fail("s50_voice_enable_refused")
        return False

    def stop(self, reason="user_cancelled"):
        p = self.pilot
        if not p.can_stop:
            return
        # The product Stop must run even when the pilot cannot prove active PCM.
        # Capture the click in memory; no ledger, output, or file check precedes Stop.
        clicked = int(p.clock() * 1_000_000)
        player = p.players[0]
        playing = self.audio._playing
        identity = playing.id if playing is not None else None
        progress = None
        try:
            player.last_progress = None
            player.sample()
            progress = p.playing_witness(player)
        except Exception:
            pass  # Evidence can be inconclusive while the product still owns the audio.
        p.stop_click = dict(clip=2, playback_id=identity, observed_at_us=clicked, progress=progress)
        self._stop_dispatching = True
        try:
            super().stop(reason)
        except Exception:
            p.fail("s50_audio_stop_dispatch_unconfirmed")
        finally:
            self._stop_dispatching = False
            p.persist_stop_action()

    def _generation(self, request):
        self.pilot.check_request(request)
        return super()._generation(request)

    def _generation_failed(self, code):
        self.pilot.fail("s50_fixture_generation_failed")
        return super()._generation_failed(code)

    def _audio_call(self, method, *args):
        if method == "cancel" and self._stop_dispatching and self.pilot.stop_request is None:
            click = self.pilot.stop_click
            self.pilot.stop_request = dict(clip=2, playback_id=click["playback_id"],
                                           observed_at_us=int(self.pilot.clock() * 1_000_000))
        if method == "complete_speech":
            if self.pilot.held is not None:
                self.pilot.fail("s50_duplicate_speech")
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
            self.pilot.fail("s50_operator_closed")
        return super().begin_close()

    def interrupt_resume(self):
        self.pilot.fail("s50_suspend_resume")
        return super().interrupt_resume()

    def set_mode(self, *_):
        return False


class _Window(NormalWindow):
    def __init__(self, controller):
        super().__init__(controller, distinguish_audio_stop=True, direct_registered_voice=True)
        self.pilot_notice = QLabel()
        self.pilot_notice.setWordWrap(True)
        self.heard_button = QPushButton("すべて確認できた")
        self.unconfirmed_button = QPushButton("確認できない項目があった")
        self.heard_button.clicked.connect(lambda: controller.pilot.listen(True))
        self.unconfirmed_button.clicked.connect(lambda: controller.pilot.listen(False))
        layout = self.conversation_page.layout()
        for control in (self.pilot_notice, self.heard_button, self.unconfirmed_button):
            layout.insertWidget(layout.indexOf(self.editor), control)
        self.api_scope.setText("固定入力と会話履歴を模擬HTTPに渡します。外部送信と課金はありません。")
        self.api_scope.setToolTip("キャラクター設定と、このMAINの成功履歴を模擬通信の試験に使います。")
        self.api_consent.setText("送信範囲と模擬HTTPであることを確認した")
        self.connection_status.setToolTip("模擬HTTP・模擬キーを使用します。既存キーは読み取りません。")
        usage_banner = QLabel("この試用の利用記録は模擬HTTPの報告値です。実際の課金はUSD 0です。")
        usage_banner.setWordWrap(True)
        self.usage_status.parentWidget().layout().insertWidget(0, usage_banner)

    def _stop_available(self):
        return self.controller.pilot.can_stop

    def render(self):
        super().render()
        if not hasattr(self, "pilot_notice"):
            return
        c = self.controller
        p = c.pilot
        allowed = {self.send_button, self.stop_button, self.close_button, self.usage_button, self.settings_toggle}
        if p.can_consent:
            allowed.update((self.api_consent, self.api_button))
        if p.can_enable:
            allowed.add(self.audio_toggle_button if p.state == "restore_enable" else self.registered_audio_button)
        if p.state == "listen":
            allowed.update((self.heard_button, self.unconfirmed_button))
        if c.closing:
            allowed.update((self.audio_retry_button, self.retry_button))
        for button in self.findChildren(QAbstractButton):
            if button not in allowed:
                button.setEnabled(False)
        for box in self.findChildren(QComboBox):
            box.setEnabled(False)
        self.force_button.hide()
        self.editor.setReadOnly(True)
        next_phase = p.next_phase
        text = next_phase.user if c.can_send and next_phase is not None else ""
        if not c.active and self.editor.toPlainText() != text:
            self.editor.setPlainText(text)
        self.send_button.setEnabled(c.can_send)
        self.editor_hint.setText("固定入力は送信ボタンを押したときだけ処理します。")
        self.connection_status.setText("接続：模擬HTTP ／ " + {
            "closed": "CLOSED",
            "enabled": "有効（この起動中のみ）",
            "closing": "終了を確認中",
            "unknown": "終了未確認（UNKNOWN）",
        }[c.api_access_state] + "。外部送信・課金なし。")
        self.applied_status.setText(self.applied_status.text().partition("\n")[0] + "\n試用の実API費用：USD 0")
        self.applied_status.setToolTip("この試用の記録は模擬HTTPで受け取った使用量と推計です。")
        for button in (self.heard_button, self.unconfirmed_button):
            visible = p.state == "listen" and not c.closing and not p.failure
            button.setVisible(visible)
            button.setEnabled(visible)
        self.pilot_notice.setText(p.notice)
        self.close_button.setText("この起動を終了" if p.completed else "試用を中断")
        self.setWindowTitle(f"Puella Partner — S50 {p.launch}/2（模擬HTTP・外部送信なし）")

    def _confirm_exit_drafts(self):
        return True


class _Pilot(_RecoveryPilot):
    def __init__(self, scope, plans, ledger, launch, scope_sha256, *,
                 device_reader, player_factory, monitor_factory, clock):
        self.scope_sha256, self.ledger, self.launch = scope_sha256, ledger, launch
        self.device_reader, self.player_factory, self.clock = device_reader, player_factory, clock
        self.monitor_factory = monitor_factory
        self.phases = _phases(scope)
        self.inputs = [phase.user for phase in self.phases]
        self.start, self.end = _SPANS[launch]
        self.root = gate.safe_path(plans[0].group_root, exists=True)
        self.chat, self.evidence, self.workers = (self.root / name for name in ("chat", "evidence", "workers"))
        _require(self.root.name == Path(scope["paths"]["run_root"]).name
                 and self.chat.exists() == (launch == 2)
                 and tuple(clip for plan in plans for clip in plan.clips) == _CLIPS[launch]
                 and all(plan.character_id == _CHARACTER and plan.group_root == self.root for plan in plans),
                 "s50_gui_namespace")
        self.reference = scope["source"]
        self.device_id = scope["output"]["device_id_hex"]
        self.device_sha = sha256(bytes.fromhex(self.device_id)).hexdigest()
        self.native = self.controller = self.window = self.monitor = None
        self.failure = self.main = self.held = self.grant = self.current = self.preparing = None
        self.disconnect = self.disconnected_save = self.reconnect_off = self.off_since = None
        self.pending_disconnect = self.endpoint_seen_at = None
        self.stop_click = self.stop_request = self.stop_terminal = None
        self.registering = self.completed = False
        self.state, self.notice = "starting", "起動時の接続CLOSED、音声OFF、保存先を確認しています。"
        self.saved, self.players, self.playbacks = [], [], []
        self.prior_usage, self.backends = {}, {}

    @property
    def next_phase(self):
        return self.phases[len(self.saved)] if len(self.saved) < self.end else None

    @property
    def can_consent(self):
        c = self.controller
        return bool(c and not self.failure and self.state == "consent" and c.idle_boundary()
                    and c.api_access_state == "closed")

    @property
    def can_enable(self):
        c = self.controller
        return bool(c and not self.failure and self.state in ("voice_enable", "restore_enable")
                    and c.idle_boundary() and c.selected_character_id == _CHARACTER and c.api_enabled
                    and not c.audio.enabled and c.audio.physically_closed and self.next_phase is not None
                    and self.next_phase.index in _CLIPS[self.launch])

    @property
    def can_send(self):
        c = self.controller
        if (c is None or self.failure or not c.idle_boundary() or c._jobs or self.next_phase is None
                or c.selected_conversation is None or c.selected_conversation.id != self.main):
            return False
        if self.state == "disconnected" or (self.state == "ready" and self.next_phase.index == 1):
            return not c.audio.enabled
        return self.state == "ready" and c.audio_ready and not c.audio.busy

    @property
    def can_stop(self):
        c = self.controller
        return bool(c and not c.closing and not self.failure and self.stop_click is None and self.state == "turn"
                    and self.current.index == 2 and c.active is None and c.audio.can_stop and self.players)

    def persist_stop_action(self):
        for name, record in (("audio-stop-click", self.stop_click), ("audio-stop-request", self.stop_request)):
            if record is not None:
                try:
                    gate.write_once(self.evidence / (name + ".json"), record)
                except Exception:
                    self.fail("s50_audio_stop_record_unconfirmed")

    def record_stop_terminal(self, identity, outcome):
        self.stop_terminal = dict(clip=2, playback_id=identity, outcome=outcome,
                                  observed_at_us=int(self.clock() * 1_000_000))
        try:
            gate.write_once(self.evidence / "audio-stop-terminal.json", self.stop_terminal)
        except Exception:
            self.fail("s50_audio_stop_record_unconfirmed")

    def check_action(self):
        _require(self.failure is None and self.clock() < self.ledger.deadline - 120, "s50_action_cutoff")
        self.native.check()

    def check_request(self, request):
        self.check_action()
        phase = self.current
        profile = _defaults()[_CHARACTER]
        _require(phase is not None and len(self.saved) == phase.index - 1
                 and request.character_id == _CHARACTER and request.character_name == profile.display_name
                 and request.persona == profile.build_instructions() + GUIDANCE
                 and request.conversation_id == self.main and request.user == phase.user
                 and request.provider == "openai" and request.structured_reply and request.memory_context == ""
                 and request.history == tuple((item.user, item.full) for item in self.phases[:phase.index - 1])
                 and request.llm_settings.model == _MODEL, "s50_fixture_request_scope")

    def fixture_backend(self, request, _control):
        self.check_request(request)
        phase = self.current
        _require(phase.index not in self.backends, "s50_fixture_retry")
        backend = _UsageFixture(phase, self)
        self.backends[phase.index] = (request, backend)
        return backend

    def make_player(self, *, parent):
        self.check_action()
        phase = self.preparing
        _require(self.state == "prepare" and phase is not None
                 and phase.index == _CLIPS[self.launch][len(self.players)], "s50_player_scope")
        player = _DailyPlayer(self, phase, self.player_factory(parent=parent))
        self.players.append(player)
        return player

    def _initialize(self):
        c = self.controller
        _require(c.api_access_state == "closed" and not c.runtime.enabled and not c.session_requests_used
                 and not c.audio.enabled and c.audio.physically_closed, "s50_initial_connection")
        if self.launch == 1 and c.selected_character_id != _CHARACTER:
            _require(c.select_character(_CHARACTER), "s50_character_selection_refused")
            return
        selected = c.selected_conversation
        if selected is None and self.launch == 1:
            _require(c.create_main(), "s50_main_create_refused")
            return
        _require(selected is not None and selected.role == "MAIN" and selected.character_id == _CHARACTER
                 and _guid(selected.id), "s50_main_unconfirmed")
        self.main = selected.id
        if self.launch == 1:
            if not self.registering:
                pin = self.native.plan.reference_file
                _require(pin.sha256 == self.reference["sha256"] and pin.bytes == self.reference["bytes"],
                         "s50_reference_pin")
                pin.verify()
                self.registering = True
                _require(c.register_reference_audio(_CHARACTER, pin.path, None), "s50_reference_registration")
                return
            _require(c.protection_result.outcome == "complete", "s50_reference_registration")
        else:
            prior = gate.decode(gate.read_bounded(self.evidence / "gui-closed-1.json"))
            self.saved = [gate.decode(gate.read_bounded(self.evidence / f"saved-{index}.json"))
                          for index in range(1, self.start + 1)]
            _require(prior["store_id"] == c.storage.target.store_id and prior["conversation_id"] == self.main
                     and prior["saved_turns"] == self.saved, "s50_restarted_scope")
            self.prior_usage = prior["usage_hashes"]
        self._check_reference()
        _require(c.apply_preferences(replace(c.preferences, structured_reply=True,
                 max_session_requests=self.end - self.start, llm=replace(c.preferences.llm, model=_MODEL,
                                                                          max_output_tokens=512))),
                 "s50_settings_refused")
        rows = self._saved_rows(self.start, display=True)
        _require([row[0] for row in rows] == [item["turn_id"] for item in self.saved]
                 and self.check_usage() == self.prior_usage, "s50_restarted_receipts")
        self.set_state("consent", "接続CLOSED・音声OFFを確認しました。送信範囲を確認し、接続を有効化してください。")

    def check_usage(self):
        ledger = self.controller.usage_ledger
        records = {row["generation"]: row for row in ledger.records}
        generations = {row["generation"] for row in self.saved}
        _require(set(records) == generations and not ledger.warnings and not ledger.unconfirmed_generations,
                 "s50_usage_receipts_unconfirmed")
        hashes = {}
        for generation, row in records.items():
            path = ledger.directory / (generation + ".json")
            raw = gate.read_bounded(path)
            _require(gate.decode(raw) == row and row["state"] == "reported" and row["outcome"] == "SUCCEEDED"
                     and row["source"] == "provider" and row["model"] == _MODEL
                     and (row["usage"]["input_tokens"], row["usage"]["output_tokens"]) == (900, 72),
                     "s50_usage_receipts_unconfirmed")
            hashes[path.name] = sha256(raw).hexdigest()
        _require(all(hashes.get(name) == digest for name, digest in self.prior_usage.items()), "s50_usage_changed")
        return hashes

    def _observe_save(self):
        c, phase = self.controller, self.current
        self.check_action()
        self.observe_route()
        _require(self.held is not None and _guid(self.held[0]) and self.held[1] == (phase.speech,),
                 "s50_speech_mismatch")
        generation = self.held[0]
        row = self._saved_rows(phase.index, display=True)[-1]
        self._check_http_return(phase, generation)
        record = dict(scope_sha256=self.scope_sha256, index=phase.index, character="A", conversation_id=self.main,
                      turn_id=row[0], generation=generation, seq=row[1], full_sha256=_digest(phase.full),
                      speech_sha256=_digest(phase.speech))
        gate.write_once(self.evidence / f"saved-{phase.index}.json", record)
        self.saved.append(record)
        self.held = None
        self.check_usage()
        if phase.index == 1:
            _require(not self.players and not c.audio.enabled and c.audio.physically_closed,
                     "s50_first_turn_audio_unconfirmed")
            self.set_state("voice_enable", "1件目を音声OFFで保存しました。「登録音源の音声を有効化」を押してください。")
        elif phase.index == 4:
            self._offline_saved()
        else:
            _require(c.audio_ready and c.audio.enabled, "s50_voice_unprepared")
            self._check_reference()
            self.grant = (phase, _digest(record))
            _require(c.audio._complete_speech_chunks(generation, (phase.speech,)), "s50_speech_release_refused")
            self.notice = "全文を保存しました。本人の台詞だけを再生します。"

    def _offline_saved(self):
        c = self.controller
        old, = self.players
        _require(self.route() == "absent" and not c.audio.enabled and c.audio._current is None
                 and old.playback_id == self.disconnect["playback_id"]
                 and self.ledger.counts() == _DISCONNECTED_COUNTS, "s50_offline_audio_unconfirmed")
        self.disconnected_save = dict(step=4, endpoint_absent_from_acceptance_to_commit=True,
                                      synth_attempts=2, playback_attempts=2)
        gate.write_once(self.evidence / "disconnected-save.json", self.disconnected_save)
        self.set_state("wait_restore", "切断中に4件目を全文保存しました。AW920Hを再接続して既定の出力に戻してください。")

    def observe_route(self):
        route = self.route()
        if self.state == "disconnected" or (self.state == "turn" and self.current.index == 4):
            _require(route == "absent", "s50_required_absence_lost")
            return
        if self.state in _RESTORE:
            if route != "connected":
                self.reset_restore_window()
            return
        if self.state == "confirm_disconnect":
            witness, at = self.pending_disconnect
            delay = self.clock() - at
            _require(0 <= delay < DISCONNECT_CONFIRM_SECONDS and route != "invalid",
                     "s50_disconnect_confirmation_timeout")
            if route == "absent" and self.disconnect is None:
                self.disconnect = dict(witness, observation_order="terminal_first",
                                       confirmation_delay_us=int(delay * 1_000_000),
                                       endpoint_absent=True, alternate_default=True)
            if self.disconnect is not None:
                _require(route == "absent", "s50_required_absence_lost")
            return
        playing_old = self.state == "turn" and self.current.index == 3
        if self.disconnect is not None and playing_old:
            _require(route == "absent", "s50_required_absence_lost")
            return
        if route == "connected":
            if self.state == "turn" and self.players:
                self.players[-1].sample()
            return
        _require(route == "absent" and playing_old and bool(self.players), "s50_unexpected_output")
        self.endpoint_seen_at = self.clock()
        self.disconnect = dict(self.playing_witness(self.players[0]), observation_order="endpoint_first",
                               endpoint_absent=True, alternate_default=True)

    def playing_witness(self, player):
        c = self.controller
        progress = player.last_progress
        playing = c.audio._playing
        _require(player.events == [("started", "")] and progress is not None and not player.pcm_drained
                 and playing is not None and playing.id == player.playback_id, "s50_active_playback_unconfirmed")
        processed, duration, at = progress
        age = self.clock() - at
        age_us = int(age * 1_000_000)
        _require(0 <= age <= _PROGRESS_MAX_AGE and processed + age_us < duration, "s50_unplayed_pcm_unconfirmed")
        return dict(clip=player.phase.index, playback_id=player.playback_id, pcm_processed_us=processed,
                    pcm_duration_us=duration, progress_age_us=age_us)

    def first_terminal(self, player, outcome):
        _require(self.state == "turn" and self.current.index == 3 and self.pending_disconnect is None
                 and ((outcome == "failed" and player.pcm_output_failed)
                      or (outcome == "cancelled" and player.output_problem == OUTPUT_LOST)),
                 "s50_playback_ended_before_disconnect")
        self.pending_disconnect = (self.playing_witness(player), self.clock())
        self.grant = None
        self.state = "confirm_disconnect"
        self.notice = "音声停止後にWindowsの出力一覧でAW920Hの切断を確認しています。"

    def device_changed(self):
        c = self.controller
        if not self.failure and not self.completed and c is not None and not c.closing:
            try:
                _require(not (self.state == "turn" and self.current.index == 4), "s50_required_absence_lost")
                if self.state in _RESTORE:
                    self.reset_restore_window()
                else:
                    self.observe_route()
            except TtsWorkerError as error:
                self.fail(error.code)
            except Exception:
                self.fail("s50_device_observation_unconfirmed")

    def _after_disconnect(self):
        c = self.controller
        old, = self.players
        if self.disconnect is None:
            if self.pending_disconnect is None:
                _require(c.audio.enabled and c.audio.busy, "s50_disconnect_playback_missing")
            return
        stopped = (not c.audio.enabled and c.audio._output_notice in (OUTPUT_LOST, PLAYBACK_FAILED)
                   and len(old.events) >= 2 and old.events[1][0] == "terminal")
        if self.endpoint_seen_at is not None:
            delay = self.clock() - self.endpoint_seen_at
            _require(0 <= delay < DISCONNECT_CONFIRM_SECONDS, "s50_disconnect_confirmation_timeout")
            if not stopped:
                return
            self.disconnect["confirmation_delay_us"] = int(delay * 1_000_000)
        _require(stopped, "s50_disconnect_stop_unconfirmed")
        gate.write_once(self.evidence / "disconnect.json", self.disconnect)
        self.pending_disconnect = self.endpoint_seen_at = self.grant = None
        self.set_state("disconnected", "切断と音声OFFを確認しました。AW920Hを戻す前に4件目を送信してください。")

    def _old_returned(self):
        c = self.controller
        old, = self.players
        if not c.audio.physically_closed:
            return False
        _require(not c.audio.enabled and not c.audio.busy and c.audio._player is None and c.audio._worker is None
                 and c.audio._current is None and old.physically_closed and old.is_quiescent()
                 and old.path is not None and not old.path.exists() and not c.audio._garbage
                 and len(self.playbacks) == len(self.native.lanes_returned) == 1, "s50_old_return_unconfirmed")
        old.poll()
        _require(not self.failure, "s50_old_return_unconfirmed")
        return True

    def _after_restore(self):
        if not self._old_returned() or self.route() != "connected":
            self.reset_restore_window()
            return
        if self.off_since is None:
            _require(self.ledger.counts() == _DISCONNECTED_COUNTS, "s50_offline_audio_unconfirmed")
            self.off_since = self.clock()
            self.set_state("off_window", "旧WAV・出力・ワーカーの解放を確認しました。AW920Hの安定を3秒間確認しています。")
        elif self.state == "off_window" and self.clock() - self.off_since >= 3:
            self.set_state("restore_enable", "音声OFFのままです。「キャラクター音声を有効化」を押してください。")

    def record_restore(self):
        elapsed = self.clock() - self.off_since
        _require(self._old_returned() and self.route() == "connected" and elapsed >= 3
                 and self.ledger.counts() == _DISCONNECTED_COUNTS, "s50_recovery_unconfirmed")
        self.reconnect_off = dict(device_id_sha256=self.device_sha, elapsed_us=int(elapsed * 1_000_000),
                                  old_wav_absent=True, old_source_released=True, old_player_closed=True,
                                  old_worker_returned=True, playbacks_at_start=2, playbacks_at_end=2)
        gate.write_once(self.evidence / "reconnect-off.json", self.reconnect_off)

    def _settle_last_play(self):
        c, phase, player = self.controller, self.current, self.players[-1]
        if not self.playbacks or self.playbacks[-1]["clip"] != phase.index:
            if phase.index == 2:
                _require(c.audio.enabled and c.audio.busy, "s50_audio_stop_unconfirmed")
                if self.can_stop:
                    self.notice = "音声が聞こえている間に「音声を停止」を押してください。"
            return
        if player.path.exists() or not player.is_quiescent() or c.audio._garbage:
            return
        if phase.index == 2:
            _require(verified_audio_stop(self.stop_click, self.stop_request, self.stop_terminal, self.playbacks[-1]),
                     "s50_audio_stop_unconfirmed")
        _require(c.api_enabled and c.audio.enabled and c.selected_conversation.id == self.main,
                 "s50_audio_only_or_final_audio_unconfirmed")
        self.grant = None
        self.set_state("listen", "2件目が聞こえ、音声だけが止まったことを確認してください。" if phase.index == 2
                       else "3件目が聞こえて切断で止まり、4件目と再接続後の音声OFF中は無音で、"
                            "手動再有効化後に5件目の新しい音声だけが聞こえたことを確認してください。")

    def listen(self, heard):
        if self.state != "listen" or self.failure:
            return
        try:
            self.check_action()
            self.observe_route()
            self.check_usage()
            gate.write_once(self.evidence / f"listener-{self.launch}.json", dict(confirmed=heard))
            _require(heard, "s50_listener_unconfirmed")
            self.completed = True
            self.set_state("close", "確認を記録しました。「この起動を終了」を押してください。")
        except TtsWorkerError as error:
            self.fail(error.code)
        except Exception:
            self.fail("s50_listener_unconfirmed")

    def _advance(self):
        c = self.controller
        if self.state == "starting":
            self._initialize()
        elif self.state == "prepare":
            if c.audio_ready:
                index = self.preparing.index
                prompt = {2: "聞こえ始めたら「音声を停止」を押してください。",
                          3: "聞こえ始めたら再生中にAW920Hを切断してください。",
                          5: "新しい台詞だけが聞こえるか確認してください。"}[index]
                self.set_state("ready", f"{index}件目を送信してください。{prompt}")
            else:
                _require(c.audio.enabled and c.audio.busy, "s50_prepare_unconfirmed")
        elif self.state == "turn":
            if len(self.saved) < self.current.index:
                if not c._jobs:
                    self._observe_save()
            elif self.current.index == 3:
                self._after_disconnect()
            else:
                self._settle_last_play()
        elif self.state == "confirm_disconnect":
            self._after_disconnect()
        elif self.state in _RESTORE:
            self._after_restore()
        if self.window is not None:
            self.window.render()

    def run(self, native):
        self.native = native
        _require(native.plan.device_id_hex == self.device_id, "s50_gui_route")
        app = QApplication.instance() or QApplication(["Puella Partner"])
        old_quit = app.quitOnLastWindowClosed()
        app.setQuitOnLastWindowClosed(False)
        sleep_filter = None
        try:
            self.check_action()
            _require(self.route() == "connected", "s50_initial_route")
            if self.monitor_factory is not None:
                self.monitor = self.monitor_factory(app)
                self.monitor.audioOutputsChanged.connect(self.device_changed)
            target = NormalTarget.prepare(self.chat, create=self.launch == 1)
            if self.launch == 1:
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
                self.fail("s50_window_unconfirmed")
                c.begin_close()
            if c.state != "closed":
                loop.exec()
            if self.failure:
                gate.refused(self.failure)
            count = self.end - self.start
            _require(c.state == "closed" and self.completed and c.audio.physically_closed and c.storage.physically_closed
                     and all(player.physically_closed for player in self.players) and not c._jobs and not c.runtime.enabled
                     and c.api_access_state == "closed" and not c.audio._garbage
                     and len(self.saved) == self.end and c.session_requests_used == len(self.backends) == count
                     and tuple(row["clip"] for row in self.playbacks) == _CLIPS[self.launch],
                     "s50_owner_return_unconfirmed")
            _require(len(native.verify_completed()) == len(_CLIPS[self.launch]), "s50_native_return_unconfirmed")
            self._saved_rows(self.end, closed=True)
            self._check_reference()
            usage = self.check_usage()
            _require(all(not any(part.rglob("*.wav")) for part in (self.chat / "audio", self.workers)),
                     "s50_generated_wavs_present")
            result = dict(store_id=target.store_id, conversation_id=self.main, off_at_start=True,
                          connection_closed_at_start=True, fixture_posts=count, saved_turns=self.saved[self.start:],
                          playbacks=self.playbacks, usage_hashes=usage, listener_confirmed=True, connection_closed=True,
                          storage_closed=True, audio_closed=True, player_closed=True, generated_wavs_absent=True)
            if self.launch == 1:
                return dict(result, audio_stop_click=self.stop_click, audio_stop_request=self.stop_request,
                            audio_stop_terminal=self.stop_terminal)
            return dict(result, disconnect=self.disconnect, disconnected_save=self.disconnected_save,
                        reconnect_off=self.reconnect_off)
        finally:
            if sleep_filter is not None:
                app.removeNativeEventFilter(sleep_filter)
            if self.monitor is not None:
                self.monitor.audioOutputsChanged.disconnect(self.device_changed)
                self.monitor.deleteLater()
            app.setQuitOnLastWindowClosed(old_quit)


def _run(scope, plans, approvals, ledger, *, launch, scope_sha256, native_factory, device_reader,
         player_factory, monitor_factory, clock, live):
    try:
        pilot = _Pilot(scope, plans, ledger, launch, scope_sha256, device_reader=device_reader,
                       player_factory=player_factory, monitor_factory=monitor_factory, clock=clock)
        with native_factory(plans, approvals, ledger, launch, authorize_generation=pilot.authorize_generation) as native:
            _require(native.live is live, "s50_native_mode_refused")
            result = pilot.run(native)
        _require(native.closed, "s50_native_return_unconfirmed")
        return dict(result, native_closed=True)
    except BaseException:
        ledger.fail()
        raise


def run_s50_daily_voice_gui(scope, plans, approvals, ledger, *, launch, scope_sha256):
    from PySide6.QtMultimedia import QMediaDevices
    from .s50_daily_voice_gate import SCOPE_SHA256, approved_s50_daily_voice_native

    _require(scope_sha256 == SCOPE_SHA256 == sha256(canonical(scope) + b"\n").hexdigest(), "s50_gui_scope")
    return _run(scope, plans, approvals, ledger, launch=launch, scope_sha256=scope_sha256,
                native_factory=approved_s50_daily_voice_native, device_reader=_qt_device_snapshot,
                player_factory=_QtPlayer, monitor_factory=QMediaDevices, clock=monotonic, live=True)


def run_s50_daily_voice_gui_modelled(scope, plans, ledger, *, launch, scope_sha256, native_factory,
                                    device_reader, player_factory, monitor_factory=None, clock=monotonic):
    return _run(scope, plans, (), ledger, launch=launch, scope_sha256=scope_sha256,
                native_factory=native_factory, device_reader=device_reader, player_factory=player_factory,
                monitor_factory=monitor_factory, clock=clock, live=False)
