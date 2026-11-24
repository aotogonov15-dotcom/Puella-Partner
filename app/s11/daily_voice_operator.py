"""S47の固定2起動を通常Qt・保存・音声ownerで実行する。"""

from contextlib import closing
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
import re
import sqlite3
from time import monotonic

from PySide6.QtCore import QEventLoop
from PySide6.QtWidgets import QApplication, QAbstractButton, QComboBox, QLabel

from app.llm.http_offline import SyntheticBackend
from app.llm.responses import build_payload
from app.llm.structured_reply import GUIDANCE
from app.normal.audio import AudioPipeline, _QtPlayer, _inspect
from app.normal.catalog import _defaults
from app.normal.controller import NormalController
from app.normal.irodori_launch import VoiceSnapshot, canonical
from app.normal.managed_voice import ManagedVoiceConnection
from app.normal.reference_audio import reference_audio
from app.normal.storage import NormalTarget
from app.normal.tts_worker import TtsWorkerError
from app.normal.window import NormalWindow
from app.s1.window import SleepFilter

from . import gate
from .daily_voice_ledger import DailyVoiceLedger
from .gui_operator import _BoundPlayer, _DeviceBinding, _qt_device_snapshot
from .operator import _OWNER_FAILURE_STATES


_ORDER = ((1, "A", "audio_off"), (1, "A", "stop_audio_during_playback"),
          (1, "A", "switch_to_B_during_playback"), (1, "B", "complete"), (2, "A", "complete"))
_LANES = {1: ("1-A", "1-B"), 2: ("2-A",)}
_INTERRUPT_DELAY = 1.0
_CLOSE_MARGIN = 120


def _require(condition, code):
    if not condition:
        gate.refused(code)


def _digest(text):
    return sha256(canonical(text)).hexdigest()


def _guid(value):
    return type(value) is str and re.fullmatch(r"[0-9a-f]{32}", value) is not None


@dataclass(frozen=True)
class _Turn:
    clip: int
    session: int
    character: str
    action: str
    user: str
    full: str
    speech: str
    fixture: str

    @property
    def terminal(self):
        return "completed" if self.action == "complete" else "cancelled"


@dataclass(frozen=True)
class _VoiceGrant:
    turn: _Turn
    saved_sha256: str


def _fixed_turns(scope):
    turns = []
    for clip, (item, wanted) in enumerate(zip(scope["mock_turns"], _ORDER, strict=True)):
        session, character, action = wanted
        segments = item["segments"]
        _require((item["session"], item["character"], item["expected"]) == wanted
                 and [segment["kind"] for segment in segments] == ["narration", "quote", "speech"],
                 "s47_fixture_scope")
        narration, quote, speech = [segment["text"] for segment in segments]
        _require(item["full"] == f"{narration}『{quote}』「{speech}」" and item["user"] and speech,
                 "s47_fixture_scope")
        turns.append(_Turn(clip, session, character, action, item["user"], item["full"], speech,
                           canonical({"segments": segments}).decode("utf-8")))
    _require(len({turn.user for turn in turns}) == 5 and turns[3].speech == turns[4].speech,
             "s47_fixture_scope")
    return tuple(turns)


class _Device(_DeviceBinding):
    def __init__(self, native, reader):
        # S47's group owns several one-use S11 sessions. Its own check proves
        # admission before any Qt device is monitored or constructed.
        self.session, self.reader = native, reader
        self.outputs = {}
        self.monitor = None
        self.invalidated = False
        self.on_change = lambda: None
        if native.live:
            native.check()
            from PySide6.QtMultimedia import QMediaDevices
            self.monitor = QMediaDevices()
            self.monitor.audioOutputsChanged.connect(self.invalidate)


def _physical_player(native, binding, *, parent):
    def output():
        from PySide6.QtMultimedia import QAudioOutput, QMediaDevices
        native.check()
        _require(binding.check(), "s47_output_device_changed")
        devices = [device for device in QMediaDevices.audioOutputs()
                   if bytes(device.id()).hex() == native.plan.device_id_hex]
        _require(len(devices) == 1 and binding.check(), "s47_output_device_changed")
        value = QAudioOutput(devices[0], QApplication.instance())
        binding.register_output(value)
        return value

    return _QtPlayer(parent=parent, output_factory=output)


class _Player(_BoundPlayer):
    def __init__(self, pilot, inner, binding):
        super().__init__(pilot.native, inner, binding)
        self.pilot = pilot
        self.turn = self.path = self.started_at = None

    def _authorized(self, upstream):
        if self.shutdown_requested or not upstream() or not self.binding.check():
            return False
        self.pilot.check_action()
        return upstream()

    def play(self, path, *, playback_id, start_authorized):
        pilot = self.pilot
        try:
            _require(self._authorized(start_authorized), "s47_play_refused")
            turn = pilot.current
            _require(turn is not None and turn.clip and pilot.grant is not None and pilot.grant.turn == turn
                     and pilot.saved[-1]["index"] == turn.clip
                     and len(pilot.playbacks) == turn.clip - (1 if pilot.launch == 1 else 4), "s47_play_scope")
            path = gate.safe_path(path, exists=True)
            receipt = pilot.native.generation_result(turn.clip)
            path_sha = sha256(canonical(str(path))).hexdigest()
            identity, wav_sha = _inspect(path)
            _require(receipt["clip"] == turn.clip and receipt["output_path_sha256"] == path_sha
                     and receipt["wav_sha256"] == wav_sha and receipt["file_bytes"] == identity[2],
                     "s47_play_source_mismatch")
            pilot.ledger.reserve("play", turn.clip, playback_id=playback_id, wav_sha256=wav_sha)
            self.playback_id, self.turn, self.path = playback_id, turn, path
            self.sequence, self.started_at = [], None
            self.metadata = dict(clip=turn.clip, playback_id=playback_id, wav_sha256=wav_sha,
                                 output_path_sha256=path_sha, file_bytes=identity[2], terminal=turn.terminal)
            _require(self._authorized(start_authorized) and self.inner.play(
                path, playback_id=playback_id, start_authorized=lambda: self._authorized(start_authorized)),
                "s47_play_start_unconfirmed")
            return True
        except TtsWorkerError as error:
            pilot.fail(error.code)
        except Exception:
            pilot.fail("s47_play_start_unconfirmed")
        return False

    def poll(self):
        if not self.shutdown_requested and not self.pilot.failure and not self.binding.check():
            self.inner.stop()
        events = self.inner.poll()
        if self.shutdown_requested and self.inner.physically_closed:
            self.binding.retire_outputs()
        if self.pilot.failure:
            return events
        for kind, playback_id, outcome in events:
            if self.turn is None or playback_id != self.playback_id:
                self.pilot.fail("s47_playback_identity_unconfirmed")
                break
            if kind == "started":
                self.started_at = monotonic()
            self.sequence.append((kind, outcome))
            expected = [("started", ""), ("terminal", self.turn.terminal), ("released", "")]
            acted = self.pilot.actions and self.pilot.actions[-1]["playback_id"] == playback_id
            if self.sequence != expected[:len(self.sequence)] or (outcome == "cancelled" and not acted):
                self.pilot.fail("s47_playback_outcome_unconfirmed")
                break
            if self.sequence == expected:
                self.pilot.playbacks.append(self.metadata)
        return events


class _FixtureBackend(SyntheticBackend):
    def __init__(self, reply, check_action):
        super().__init__(reply, delay=0)
        self._check_action = check_action
        self._attempted = False

    def connect_tcp(self, *args, **kwargs):
        _require(not self._attempted, "s47_fixture_retry")
        self._attempted = True
        self._check_action()
        return super().connect_tcp(*args, **kwargs)


class _Controller(NormalController):
    def __init__(self, pilot, target, connection, app):
        self.pilot = pilot
        super().__init__(target, mode="http-offline", managed_voice=connection, parent=app,
                         backend_factory=pilot.fixture_backend,
                         audio_factory=lambda root, **kwargs: AudioPipeline(
                             root, player_factory=pilot.make_player, max_clips=1, **kwargs))
        self.memory_enabled = False

    @property
    def can_send(self):
        return self.pilot.can_send and super().can_send

    def send(self, text):
        turn = self.pilot.next_turn
        if not self.can_send or turn is None or text != turn.user:
            return False
        try:
            self.pilot.check_action()
            _require(super().send(text), "s47_send_refused")
            self.pilot.current = turn
            self.pilot.sent += 1
            return True
        except TtsWorkerError as error:
            self.pilot.fail(error.code)
            return False

    def enable_audio(self):
        if not self.pilot.can_enable:
            return False
        try:
            self.pilot.check_action()
            _require(super().enable_audio(), "s47_voice_enable_refused")
            self.pilot.enables += 1
            return True
        except TtsWorkerError as error:
            self.pilot.fail(error.code)
            return False

    def _generation(self, request):
        self.pilot.check_action()
        self.pilot.check_request(request)
        turn = self.pilot.current
        gate.write_once(self.pilot.evidence / f"fixture-{self.pilot.launch}-{turn.clip}.json",
                        dict(scope_sha256=self.pilot.scope_sha256, turn=turn.clip,
                             conversation_id=request.conversation_id, generation=request.generation,
                             user_sha256=_digest(turn.user), history_pairs=len(request.history)))
        return super()._generation(request)

    def _audio_call(self, method, *args):
        if method == "complete_speech":
            if self.pilot.held is not None:
                self.pilot.fail("s47_duplicate_speech")
            self.pilot.held = args
            return None
        if method in ("delta", "complete"):
            return None
        return super()._audio_call(method, *args)

    def poll(self):
        super().poll()
        self.pilot.poll()

    def begin_close(self):
        if not self.pilot.completed and not self.closing:
            self.pilot.fail("s47_operator_closed")
        super().begin_close()

    def interrupt_resume(self):
        self.pilot.fail("s47_suspend_resume")
        return super().interrupt_resume()

    def _announce(self, state, message):
        if state in _OWNER_FAILURE_STATES:
            self.pilot.fail("s47_owner_unconfirmed")
        return super()._announce(state, message)

    def set_mode(self, *args):
        return False

    def enable_api(self):
        return False


class _Window(NormalWindow):
    def __init__(self, controller):
        super().__init__(controller, distinguish_audio_stop=True)
        self.pilot_notice = QLabel()
        self.pilot_notice.setWordWrap(True)
        self.pilot_notice.setAccessibleName("S47 試用の操作案内")
        layout = self.conversation_page.layout()
        layout.insertWidget(layout.indexOf(self.editor), self.pilot_notice)

    def render(self):
        super().render()
        if not hasattr(self, "pilot_notice"):
            return
        c, pilot = self.controller, self.controller.pilot
        allowed = {self.send_button, self.audio_toggle_button, self.close_button}
        if c.closing:
            allowed.update((self.audio_retry_button, self.retry_button))
        for button in self.findChildren(QAbstractButton):
            if button not in allowed:
                button.setEnabled(False)
        for box in self.findChildren(QComboBox):
            box.setEnabled(False)
        self.force_button.hide()
        self.editor.setReadOnly(True)
        text = pilot.next_turn.user if c.can_send else ""
        if not c.active and self.editor.toPlainText() != text:
            self.editor.setPlainText(text)
        self.audio_toggle_button.setEnabled(pilot.can_enable)
        self.send_button.setEnabled(c.can_send)
        self.send_button.setText({"stop_audio_during_playback": "送信して音声停止を予約",
                                 "switch_to_B_during_playback": "送信してBへの切替を予約"}.get(
                                     pilot.next_turn.action if pilot.next_turn else "", "送信"))
        self.close_button.setText("この起動を終了" if pilot.completed else "試用を中断")
        self.setWindowTitle(f"Puella Partner — S47 登録音声 {pilot.launch}/2")
        self.pilot_notice.setText(pilot.notice)

    def _confirm_exit_drafts(self):
        return True


class _Pilot:
    def __init__(self, scope, scope_sha256, ledger, launch, plans, player_factory, device_reader):
        self.scope_sha256, self.ledger, self.launch = scope_sha256, ledger, launch
        self.turns = _fixed_turns(scope)
        self.sequence = tuple(turn for turn in self.turns if turn.session == launch)
        self.root = gate.safe_path(scope["run_root"], exists=True)
        self.chat, self.evidence = self.root / "chat", self.root / "evidence"
        _require(Path(scope["chat_path"]) == self.chat and Path(scope["evidence_path"]) == self.evidence,
                 "s47_gui_namespace")
        self.characters = {label: record["character_id"] for label, record in scope["references"].items()}
        _require(self.characters == {"A": "s1-akari", "B": "s1-hikari"}, "s47_character_scope")
        self.references = scope["references"]
        self.plans = tuple(plans)
        self.source = {plan.character_id: plan.reference_file for plan in self.plans}
        self.player_factory, self.device_reader = player_factory, device_reader
        self.device_id = scope["output"]["device_id_hex"]
        self.deadline = ledger.deadline
        self.native = self.controller = self.window = self.binding = None
        self.failure = self.current = self.held = self.grant = self.registering = self.saved_at = None
        self.initialized = self.completed = self.returning_a = False
        self.notice = "音声OFFで起動しました。会話と参照音源を確認しています。"
        self.sent = self.enables = 0
        self.saved, self.actions, self.playbacks, self.players = [], [], [], []
        self.backends, self.mains, self.registered = {}, {}, set()

    @property
    def next_turn(self):
        return self.sequence[self.sent] if self.sent < len(self.sequence) else None

    @property
    def can_send(self):
        turn, c = self.next_turn, self.controller
        return bool(turn and c is not None and self.initialized and not self.failure
                    and self.current is None and c.idle_boundary() and not c.audio.busy
                    and c.selected_character_id == self.characters[turn.character]
                    and (c.audio_ready if turn.clip else not c.audio.enabled))

    @property
    def can_enable(self):
        turn, c = self.next_turn, self.controller
        return bool(turn and turn.clip and c is not None and self.initialized and not self.failure
                    and self.current is None and c.idle_boundary() and c.audio.physically_closed
                    and not c.audio.enabled and c.audio_backend == "managed-irodori"
                    and c.selected_character_id == self.characters[turn.character]
                    and self.enables == (1 if self.launch == 1 and turn.character == "B" else 0))

    def check_action(self):
        _require(self.failure is None and monotonic() < self.deadline - _CLOSE_MARGIN,
                 "s47_action_cutoff")
        self.native.check()

    def fail(self, code):
        if self.failure is None:
            self.failure = code
            self.notice = "試用は未確認です。音声と会話保存の終了を待っています。"
            self.ledger.fail()
            if self.native is not None:
                self.native.fail(code)

    def authorize_generation(self, clip, frame):
        self.check_action()
        grant = self.grant
        if grant is None:
            return None
        turn = grant.turn
        if (turn.clip == clip and frame.get("text") == turn.speech
                and frame.get("character_session_id") == self.characters[turn.character]):
            return grant.saved_sha256
        return None

    def make_player(self, *, parent):
        self.check_action()
        inner = self.player_factory(self.native, self.binding, parent=parent)
        player = _Player(self, inner, self.binding)
        self.players.append(player)
        return player

    def expected(self, label, end):
        return [turn for turn in self.turns[:end] if turn.character == label]

    def check_request(self, request):
        turn = self.current
        _require(turn is not None, "s47_request_scope")
        character_id = self.characters[turn.character]
        profile = _defaults()[character_id]
        history = tuple((item.user, item.full) for item in self.expected(turn.character, turn.clip))
        _require(request.character_id == character_id and request.character_name == profile.display_name
                 and request.persona == profile.build_instructions() + GUIDANCE
                 and request.conversation_id == self.mains[turn.character] and request.user == turn.user
                 and request.provider == "openai-http-offline" and request.structured_reply
                 and request.history == history and request.memory_context == "", "s47_request_scope")

    def fixture_backend(self, request, _control):
        self.check_action()
        self.check_request(request)
        turn = self.current
        _require(turn.clip not in self.backends, "s47_fixture_retry")
        backend = _FixtureBackend(turn.fixture, self.check_action)
        self.backends[turn.clip] = (request, backend)
        return backend

    def _check_http_return(self, turn):
        request, backend = self.backends[turn.clip]
        _require(request.generation == self.held[0] and len(backend.streams) == 1, "s47_fixture_http_count")
        stream = backend.streams[0]
        head, separator, body = b"".join(stream.writes).partition(b"\r\n\r\n")
        _require(stream.closed and separator and head.startswith(b"POST /v1/responses HTTP/1.1\r\n")
                 and len(re.findall(br"(?i)\r\ncontent-length: "+str(len(body)).encode()+br"(?:\r\n|$)", head)) == 1,
                 "s47_fixture_http_return")
        payload, expected = gate.decode(body), build_payload(request)
        _require(all(payload.get(key) == expected[key] for key in ("instructions", "input", "text", "stream", "store")),
                 "s47_fixture_http_payload")

    def _saved_rows(self, label, end, *, display=False, closed=False):
        c = self.controller
        expected = self.expected(label, end)
        main = self.mains[label]
        database = gate.safe_path(c.storage.target.database, exists=True)
        mode = "?mode=ro&immutable=1" if closed else "?mode=ro"
        with closing(sqlite3.connect(database.as_uri() + mode, uri=True, timeout=.5)) as db:
            rows = db.execute("SELECT turn_id, turn_seq, status, user_text, assistant_text FROM turns "
                              "WHERE conversation_id=? ORDER BY turn_seq", (main,)).fetchall()
            roles = db.execute("SELECT conversation_id, character_id, role, main_id "
                               "FROM normal_conversation_roles").fetchall()
            _require(set(roles) == {(guid, self.characters[key], "MAIN", guid) for key, guid in self.mains.items()},
                     "s47_conversation_scope")
            total = db.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
            _require(total == end, "s47_history_count")
        _require(len(rows) == len(expected) and [(seq, status, user, full) for _, seq, status, user, full in rows]
                 == [(i, "SUCCEEDED", turn.user, turn.full) for i, turn in enumerate(expected, 1)]
                 and all(_guid(row[0]) for row in rows), "s47_sqlite_history_mismatch")
        if display:
            selected = c.selected_conversation
            expected_gui = "\n\n".join(f"あなた [保存済み]\n{turn.user}\n\nキャラクター\n{turn.full}"
                                       for turn in expected)
            _require(selected is not None and selected.id == main and selected.character_id == self.characters[label]
                     and selected.role == "MAIN" and c.selected_character_id == self.characters[label]
                     and [(turn.id, turn.seq, turn.status, turn.user, turn.assistant) for turn in c.snapshot.turns] == rows
                     and self.window.history.toPlainText() == expected_gui, "s47_gui_history_mismatch")
        return rows

    def _reference(self, label):
        spec = self.references[label]
        ref = reference_audio(self.chat, spec["character_id"], confirm=True)
        _require(ref is not None and ref.digest == spec["sha256"] and ref.identity[3] == spec["bytes"],
                 "s47_reference_mismatch")

    def _select(self, label):
        self.check_action()
        _require(NormalController.select_character(self.controller, self.characters[label]), "s47_selection_refused")

    def _initialize(self):
        c = self.controller
        _require(not c.audio.enabled and c.audio.physically_closed and not self.players and not self.backends,
                 "s47_start_audio_not_off")
        if self.launch == 1:
            for label in ("A", "B"):
                if label in self.registered:
                    continue
                if c.selected_character_id != self.characters[label]:
                    self._select(label)
                elif c.selected_conversation is None:
                    _require(NormalController.create_main(c), "s47_main_create_refused")
                else:
                    selected = c.selected_conversation
                    _require(selected.role == "MAIN" and selected.character_id == self.characters[label]
                             and _guid(selected.id) and not c.snapshot.turns, "s47_main_unconfirmed")
                    self.mains[label] = selected.id
                    if self.registering is None:
                        pin = self.source[self.characters[label]]
                        spec = self.references[label]
                        _require(pin.sha256 == spec["sha256"] and pin.bytes == spec["bytes"], "s47_reference_pin")
                        pin.verify()
                        self.registering = label
                        _require(NormalController.register_reference_audio(c, self.characters[label], pin.path, None),
                                 "s47_registration_refused")
                    else:
                        _require(self.registering == label and c.protection_result.outcome == "complete",
                                 "s47_registration_unconfirmed")
                        self._reference(label)
                        self.registered.add(label)
                        self.registering = None
                return
            if not c.preferences.structured_reply:
                _require(NormalController.apply_preferences(c, replace(c.preferences, structured_reply=True)),
                         "s47_settings_refused")
        elif not self.mains:
            prior = gate.decode(gate.read_bounded(self.evidence / "gui-closed-1.json"))
            _require(prior["launch"] == 1 and prior["scope_sha256"] == self.scope_sha256
                     and prior["store_id"] == c.storage.target.store_id
                     and all(prior[key] is True for key in ("storage_closed", "audio_closed", "player_closed", "native_closed"))
                     and set(prior["conversations"]) == {"A", "B"} and all(map(_guid, prior["conversations"].values()))
                     and c.preferences.structured_reply, "s47_restart_scope")
            self.mains.update(prior["conversations"])
            for label in ("A", "B"):
                self._reference(label)
                rows = self._saved_rows(label, 4, display=label == "B")
                prior_ids = [item["turn_id"] for item in prior["saved_turns"] if item["character"] == label]
                _require(prior_ids == [row[0] for row in rows], "s47_restart_turn_identity")
        _require(len(set(self.mains.values())) == 2, "s47_main_identity")
        if c.selected_character_id != self.characters["A"]:
            self._select("A")
            return
        self._saved_rows("A", 0 if self.launch == 1 else 4, display=True)
        _require(NormalController.configure_audio_backend(c, "managed-irodori"), "s47_registered_mode_refused")
        self.initialized = True
        self.notice = ("音声OFFを確認しました。最初の固定入力を送信してください。" if self.launch == 1
                       else "同じ会話と履歴を音声OFFで開きました。キャラクター音声を有効化してください。")

    def _observe_save(self):
        turn, c = self.current, self.controller
        _require(self.held is not None and _guid(self.held[0]) and self.held[1] == (turn.speech,),
                 "s47_speech_mismatch")
        row = self._saved_rows(turn.character, turn.clip + 1, display=True)[-1]
        self._check_http_return(turn)
        evidence = dict(index=turn.clip, character=turn.character, conversation_id=self.mains[turn.character],
                        turn_id=row[0], seq=row[1], generation=self.held[0], full_sha256=_digest(turn.full),
                        speech_sha256=_digest(turn.speech))
        record = dict(scope_sha256=self.scope_sha256, **evidence)
        gate.write_once(self.evidence / f"saved-{turn.clip}.json", record)
        self.saved.append(evidence)
        self.saved_at = monotonic()
        if turn.clip:
            self.check_action()
            _require(c.audio_ready and c.audio.enabled, "s47_registered_voice_unprepared")
            self.grant = _VoiceGrant(turn, sha256(canonical(record)).hexdigest())
            _require(c.audio._complete_speech_chunks(self.held[0], (turn.speech,)), "s47_speech_release_refused")
            self.notice = "全文を保存しました。本人発話だけを再生します。"
        else:
            _require(not c.audio.enabled and c.audio.physically_closed and not self.players,
                     "s47_start_audio_not_off")
            self.notice = "音声OFFで全文を保存しました。キャラクター音声を有効化してください。"
            self.current = None
        self.held = None

    def _interrupt(self, turn, player):
        c = self.controller
        if player.started_at is None or monotonic() < max(player.started_at, self.saved_at) + _INTERRUPT_DELAY:
            return
        if self.actions and self.actions[-1]["playback_id"] == player.playback_id:
            return
        self.check_action()
        _require(player.turn == turn and player.sequence == [("started", "")] and c.audio._job is None
                 and c.audio._playing is not None and c.audio._playing.id == player.playback_id
                 and c.audio_ready and c.selected_character_id == self.characters["A"], "s47_interrupt_scope")
        self._saved_rows("A", turn.clip + 1, display=True)
        self._reference("A")
        progress = player.inner.unplayed_pcm(player.playback_id)
        _require(progress is not None and 0 <= progress[0] < progress[1], "s47_unplayed_pcm_unconfirmed")
        action = dict(clip=turn.clip, playback_id=player.playback_id, action=turn.action,
                      pcm_processed_us=progress[0], pcm_duration_us=progress[1])
        gate.write_once(self.evidence / f"action-{turn.clip}.json", dict(scope_sha256=self.scope_sha256, **action))
        self.check_action()
        _require(player.inner.unplayed_pcm(player.playback_id) is not None, "s47_unplayed_pcm_unconfirmed")
        self.actions.append(action)
        if turn.clip == 2:
            _require(NormalController.select_character(c, self.characters["B"]), "s47_selection_refused")
        else:
            NormalController.stop(c)

    def _settle_clip(self, turn):
        c = self.controller
        player = self.players[-1]
        if not self.playbacks or self.playbacks[-1]["clip"] != turn.clip:
            if turn.terminal == "cancelled" and player.turn == turn:
                self._interrupt(turn, player)
            _require(c.audio.busy or self.playbacks and self.playbacks[-1]["clip"] == turn.clip,
                     "s47_playback_missing")
            return
        _require(player.inner.is_quiescent() and not player.path.exists() and not c.audio._garbage,
                 "s47_wav_return_unconfirmed")
        if turn.clip == 2:
            if not self.returning_a:
                self.returning_a = True
                self.notice = "Aの再生が停止しました。音声workerの帰還を待っています。"
                NormalController.disable_audio(c)
            if not c.audio.physically_closed:
                return
            _require(tuple(self.native.lanes_returned) == ("1-A",) and player.physically_closed,
                     "s47_old_lane_return_unconfirmed")
            self._saved_rows("B", 3, display=True)
            self.notice = "Aの音声資源が帰還しました。Bのキャラクター音声を有効化してください。"
        elif turn.clip == 1:
            self.notice = "音声だけを停止しました。次の固定入力を送信してください。"
        else:
            self.completed = True
            self.notice = "最後の一文の再生が完了しました。この起動を終了してください。"
        self.grant = self.current = None

    def poll(self):
        c = self.controller
        if c is None:
            return
        try:
            if c._audio_fault or c.audio.cleanup_faulted or c.audio.last_close_failure is not None:
                self.fail("s47_audio_owner_unconfirmed")
            if c.closing:
                if monotonic() >= self.deadline:
                    self.fail("s47_close_deadline")
                if self.window is not None:
                    self.window.render()
                return
            if self.completed and monotonic() >= self.deadline - _CLOSE_MARGIN:
                c.begin_close()
                return
            self.check_action()
            _require(self.binding.check(), "s47_output_device_changed")
            if c.idle_boundary():
                if not self.initialized:
                    self._initialize()
                elif self.current is not None:
                    turn = self.current
                    if len(self.saved) < self.sent:
                        self._observe_save()
                    elif turn.clip:
                        self._settle_clip(turn)
                elif c.audio.enabled and not c.audio_ready and not c.audio.busy:
                    self.fail("s47_prepare_unconfirmed")
            self.window.render()
        except TtsWorkerError as error:
            self.fail(error.code)
        except Exception:
            self.fail("s47_operator_unconfirmed")
        if self.failure and not c.closing:
            c.begin_close()

    def run(self, native):
        self.native = native
        _require(native.plan.device_id_hex == self.device_id, "s47_output_device_changed")
        app = QApplication.instance() or QApplication(["Puella Partner"])
        old_quit = app.quitOnLastWindowClosed()
        app.setQuitOnLastWindowClosed(False)
        sleep_filter = None
        try:
            self.check_action()
            self.binding = _Device(native, self.device_reader)
            _require(self.binding.check(), "s47_output_device_changed")
            target = NormalTarget.prepare(self.chat, create=self.launch == 1)
            gate.safe_path(target.root / "audio").mkdir(exist_ok=True)
            connection = ManagedVoiceConnection(native.plan.launch, native.peer_factory, VoiceSnapshot(native.plan.settings))
            self.controller = _Controller(self, target, connection, app)
            c = self.controller
            loop = QEventLoop()
            c.closed.connect(loop.quit)
            try:
                self.window = _Window(c)
                sleep_filter = SleepFilter(c)
                app.installNativeEventFilter(sleep_filter)
                self.window.show()
                self.window.render()
            except Exception:
                self.fail("s47_window_unconfirmed")
                c.begin_close()
            if c.state != "closed":
                loop.exec()
            if self.failure:
                gate.refused(self.failure)
            _require(c.state == "closed" and self.completed and c.audio.physically_closed
                     and c.storage.physically_closed and all(player.physically_closed for player in self.players)
                     and not c._jobs and not c.api_enabled and not c.audio._garbage
                     and len(self.saved) == len(self.backends) == c.session_requests_used == len(self.sequence)
                     and len(self.playbacks) == (3 if self.launch == 1 else 1)
                     and len(self.players) == self.enables == (2 if self.launch == 1 else 1)
                     and len(self.actions) == (2 if self.launch == 1 else 0), "s47_owner_return_unconfirmed")
            _require(tuple(native.verify_completed()) == _LANES[self.launch], "s47_native_return_unconfirmed")
            for label in ("A", "B"):
                self._saved_rows(label, 4 if self.launch == 1 else 5, closed=True)
                self._reference(label)
            parts = [self.chat / "audio", *(Path(plan.launch.work_root) for plan in self.plans)]
            _require(not any(any(part.rglob("*.wav")) for part in parts), "s47_generated_wavs_present")
            return dict(launch=self.launch, store_id=target.store_id, conversations=dict(self.mains), off_at_start=True,
                        saved_turns=self.saved, playbacks=self.playbacks, actions=self.actions, storage_closed=True,
                        audio_closed=True, player_closed=True, generated_wavs_absent=True, fixture_posts=len(self.backends))
        finally:
            if sleep_filter is not None:
                app.removeNativeEventFilter(sleep_filter)
            if self.binding is not None:
                self.binding.close()
            app.setQuitOnLastWindowClosed(old_quit)


def _run(scope, plans, approvals, launch, deadline, scope_sha256, native_factory, player_factory, device_reader, *, live):
    ledger = DailyVoiceLedger(scope["run_root"], scope_sha256)
    ledger.begin_launch(launch, deadline=deadline)
    try:
        pilot = _Pilot(scope, scope_sha256, ledger, launch, plans, player_factory, device_reader)
        with native_factory(plans, approvals, ledger, launch, authorize_generation=pilot.authorize_generation) as native:
            _require(native.live is live, "s47_native_mode_refused")
            proof = pilot.run(native)
        _require(native.closed and monotonic() < ledger.deadline, "s47_native_return_unconfirmed")
        ledger.finish_launch()
        return dict(proof, native_closed=True)
    except Exception:
        ledger.fail()
        raise


def run_daily_voice_gui(scope, plans, approvals, launch, deadline, *, scope_sha256):
    """承認済みの固定構成で、この起動だけを通常GUIで進める。"""
    from .daily_voice_gate import SCOPE_SHA256, approved_daily_voice_native

    _require(scope_sha256 == SCOPE_SHA256 == sha256(canonical(scope) + b"\n").hexdigest(), "s47_gui_scope")
    return _run(scope, plans, approvals, launch, deadline, scope_sha256, approved_daily_voice_native,
                _physical_player, _qt_device_snapshot, live=True)


def run_daily_voice_gui_modelled(scope, plans, launch, deadline, *, scope_sha256,
                                 native_factory, player_factory, device_reader):
    """Nativeとplayerを無音fixtureに置き換えて同じQt・保存境界を検証する。"""
    return _run(scope, plans, (), launch, deadline, scope_sha256, native_factory, player_factory, device_reader, live=False)
