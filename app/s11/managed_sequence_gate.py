"""Single-use authority for S45's registered-reference GUI sequence."""
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType

from app.llm.structured_reply import project_reply
from app.normal.irodori_launch import canonical
from app.normal.reference_audio import MAX_BYTES as MAX_BYTES
from . import gate
from .managed_reference_gate import ManagedReferenceGuiPlan, ManagedReferenceSession
from .reference_gate import ApprovedReferenceGui, _approved_reference_run, _check_reference_approval, _hex


SCHEMA = "puella-s45-managed-sequence-v1"
RESULT_PREFIX = "puella-s45-managed-sequence"
INVOCATION = "s45-managed-voice-sequence-once"
REQUIRED_PINS = ("s11/managed_sequence_gate.py", "s11/managed_sequence_operator.py",
                 "s11/managed_sequence_verify.py", "llm/structured_reply.py", "services/pcm_playback.py")
STOP_DELAY_SECONDS = 1.0
ACTIONS = MappingProxyType({2: "switch", 3: "stop", 4: "close"})
TURNS = (
    ("MAIN", "MAINの最初", (
        ("speech", "おかえりなさい。"), ("narration", "帳簿を開く。"),
        ("quote", "受付は右です。"), ("speech", "続きを始めましょう。"),
    )),
    ("SUB", "SUBだけの入力", (
        ("narration", "別の紙を取る。"),
        ("speech", "窓辺に小さな鉢が二つ並んでいたので、葉の形を見比べながらどちらを机の上に移すか考えてみましょう。"),
    )),
    ("MAIN", "MAINの続き", (
        ("quote", "ここは資料室です。"),
        ("speech", "書きかけの手紙を机に広げて、初めの挨拶から順に読み返しながら伝えたいことを一緒に確かめましょう。"),
    )),
    ("MAIN", "MAINの最後", (
        ("narration", "手を振る。"),
        ("speech", "読みかけの本には青いしおりを挟んでおきますから、また時間ができたら今日のお話の続きをこのページから始めましょう。"),
    )),
)
TERMINALS = ("completed", "completed", "cancelled", "cancelled", "cancelled")


def _project(segments):
    return project_reply(canonical(dict(segments=[dict(kind=kind, text=text) for kind, text in segments])).decode("utf-8"))


_PROJECTIONS = tuple(_project(segments) for _, _, segments in TURNS)
CLIP_TURNS = tuple(index for index, response in enumerate(_PROJECTIONS, 1) for _ in response.speech)
_SPEECHES = tuple(text for reply in _PROJECTIONS for text in reply.speech)


def invocation_root():
    return Path(__file__).absolute().parents[2] / "outputs" / INVOCATION


@dataclass(frozen=True, repr=False)
class ManagedSequencePlan(ManagedReferenceGuiPlan):
    proof_schema = gate.MANAGED_SEQUENCE_PROOF_SCHEMA
    reference_scope = "local_registered_four_turn_sequence_generate_and_play_once"

    @property
    def turns(self):
        return TURNS

    @property
    def responses(self):
        return tuple(reply.text for reply in _PROJECTIONS)

    @property
    def speeches(self):
        return _SPEECHES

    def record(self):
        record = super().record()
        record.update(schema=SCHEMA, reference_scope=self.reference_scope,
            turns=[dict(role=role, user=user, assistant=reply.text,
                        segments=[dict(kind=kind, text=text) for kind, text in segments],
                        action=ACTIONS.get(index))
                   for index, ((role, user, segments), reply) in enumerate(zip(TURNS, _PROJECTIONS), 1)],
            clip_turns=CLIP_TURNS, terminals=TERMINALS, action_delay_seconds=STOP_DELAY_SECONDS)
        record["output"]["windows_volume_percent"] = 10
        record["output"]["reserved_actions_require_pcm"] = True
        clips = len(self.speeches)
        record["limits"].update(main=1, sub=1, send=len(TURNS), generate=clips, playback=clips, real_playback=clips,
            conversation_switch=2, in_flight_switch=1, audio_only_stop=1, shutdown_during_playback=1,
            read_only_reopen=1, real_llm_post=0, real_llm_usd=0)
        return record

    def verify_pins(self):
        app = Path(__file__).absolute().parents[1]
        if not {str(app / name) for name in REQUIRED_PINS} <= {pin.path for pin in self.pins}:
            gate.refused("s11_inventory_incomplete")
        super().verify_pins()


@dataclass(frozen=True)
class ApprovedManagedSequence(ApprovedReferenceGui):
    conversation_switch_approved: bool = field(kw_only=True)
    audio_only_stop_approved: bool = field(kw_only=True)
    shutdown_during_playback_approved: bool = field(kw_only=True)
    read_only_reopen_approved: bool = field(kw_only=True)


def check_managed_sequence_fields(plan, approval):
    if (type(plan) is not ManagedSequencePlan or type(approval) is not ApprovedManagedSequence
            or any(flag is not True for flag in (approval.conversation_switch_approved,
                approval.audio_only_stop_approved, approval.shutdown_during_playback_approved,
                approval.read_only_reopen_approved))):
        gate.refused("s45_sequence_not_authorized")
    _check_reference_approval(plan, approval, invocation_root(), approval_type=ApprovedManagedSequence)


@contextmanager
def approved_managed_sequence(plan, approval):
    """The caller must separately obtain consent for this exact live plan."""
    with _approved_reference_run(plan, approval, ManagedSequenceSession) as session:
        yield session


def _time(value):
    return type(value) in (float, int) and 0 <= value < float("inf")


class ManagedSequenceSession(ManagedReferenceSession):
    plan_type = ManagedSequencePlan

    def __init__(self, plan, *, live=False, clock=gate.monotonic):
        super().__init__(plan, live=live, clock=clock)
        self._request_ids = set()
        self._output_paths = set()
        self._playback_ids = set()
        self._conversations = {}
        self._admitted_turns = {}

    def _phase_limit(self, kind):
        return len(self.plan.speeches) if kind == "generate" else super()._phase_limit(kind)

    def _generation_speech(self):
        return self.plan.speeches[self.counts["generate"]]

    def _read_receipt(self, name):
        raw = gate.read_bounded(Path(self.plan.root) / "evidence" / (name + ".json"))
        record = gate.decode(raw)
        if (type(record) is not dict or record.get("plan") != self.plan.fingerprint
                or raw != canonical(record) + b"\n"):
            gate.refused("s45_sequence_receipt_mismatch")
        return record

    def _trial_time(self, value):
        start = self.deadline - self.plan.record()["limits"]["overall_seconds"]
        return _time(value) and start <= value <= self.clock() and value < self.deadline

    def _submitted_turn(self, turn_index):
        role = TURNS[turn_index - 1][0]
        turn = self._read_receipt(f"turn-{turn_index}")
        admitted = self._admitted_turns.get(turn_index)
        if (set(turn) != {"plan", "index", "role", "conversation_id", "observed_at"}
                or type(turn["index"]) is not int or turn["index"] != turn_index or turn["role"] != role
                or not _hex(turn["conversation_id"], 32)
                or not self._trial_time(turn["observed_at"])
                or (admitted is not None and canonical(admitted) != canonical(turn))):
            gate.refused("s45_sequence_turn_mismatch")
        conversation = turn["conversation_id"]
        if (role in self._conversations and self._conversations[role] != conversation
                or role not in self._conversations and conversation in self._conversations.values()):
            gate.refused("s45_sequence_turn_mismatch")
        self._conversations[role] = conversation
        self._admitted_turns[turn_index] = turn
        return turn

    def _prepared_witness(self):
        prepared = self._read_receipt("reference-prepare_voice")
        admitted = self._read_receipt("parent-prepare_voice")
        if (set(prepared) != {"plan", "id", "prepared_voice_id", "runtime_generation",
                             "reference_sha256", "reference_revision"}
                or prepared["id"] != admitted.get("id")
                or prepared["runtime_generation"] != admitted.get("runtime_generation")
                or prepared["runtime_generation"] != self._runtime
                or prepared["reference_sha256"] != self.plan.reference_file.sha256
                or not _hex(prepared["prepared_voice_id"], 32) or not _hex(prepared["reference_revision"], 64)):
            gate.refused("s45_sequence_prepared_mismatch")
        handle = prepared["prepared_voice_id"], prepared["reference_revision"]
        if self._prepared is not None and self._prepared != handle:
            gate.refused("s45_sequence_prepared_mismatch")
        self._prepared = handle

    def _saved_at(self, turn_index, generated):
        saved = self._read_receipt(f"saved-{turn_index}")
        submitted = self._submitted_turn(turn_index)
        if (set(saved) != {"plan", "index", "role", "conversation_id", "turn_id", "seq", "observed_at", "gui_match"}
                or type(saved["index"]) is not int or saved["index"] != turn_index
                or saved["index"] != generated.get("turn_index") or saved["role"] != submitted["role"]
                or saved["conversation_id"] != submitted["conversation_id"]
                or saved["conversation_id"] != generated.get("conversation_id")
                or not _hex(saved["turn_id"], 32) or type(saved["seq"]) is not int or saved["seq"] <= 0
                or saved["gui_match"] is not True or not self._trial_time(saved["observed_at"])
                or saved["observed_at"] < submitted["observed_at"]):
            gate.refused("s45_sequence_save_mismatch")
        return saved["observed_at"]

    def _prior_action(self, turn_index, playback, returned, saved_at):
        action = self._read_receipt(f"action-{turn_index}")
        if (set(action) != {"plan", "index", "action", "playback_id", "observed_at", "due_at",
                            "pcm_processed_us", "pcm_duration_us"}
                or type(action["index"]) is not int or action["index"] != turn_index
                or action["action"] != ACTIONS[turn_index]
                or action["playback_id"] != playback["playback_id"]
                or type(action["pcm_processed_us"]) is not int or type(action["pcm_duration_us"]) is not int
                or not 0 <= action["pcm_processed_us"] < action["pcm_duration_us"]
                or not all(self._trial_time(stamp) for stamp in (action["observed_at"], action["due_at"]))):
            gate.refused("s45_sequence_action_mismatch")
        _, started, terminal, _ = playback["event_times"]
        due = max(saved_at, started, returned["observed_at"]) + STOP_DELAY_SECONDS
        if action["due_at"] != due or not due <= action["observed_at"] <= terminal:
            gate.refused("s45_sequence_action_mismatch")

    def _prior_release(self, index, side):
        generated = self._read_receipt(f"parent-generate-{index}")
        if (self.live or side == "child") and canonical(generated) != canonical(self._read_receipt(f"child-generate-{index}")):
            gate.refused("s45_sequence_receipt_mismatch")
        returned = self._read_receipt(f"reference-generate-{index}")
        observed = returned.get("observed_at")
        expected = dict(plan=self.plan.fingerprint, index=index, id=generated.get("id"),
            runtime_generation=self._runtime, prepared_voice_id=self._prepared[0], reference_revision=self._prepared[1],
            reference_sha256=self.plan.reference_file.sha256, output_path_sha256=generated.get("output_path_sha256"),
            cache_hit=True, cached=True, observed_at=observed)
        if not self._trial_time(observed) or canonical(returned) != canonical(expected):
            gate.refused("s45_sequence_reply_mismatch")
        playback = self._read_receipt(f"playback-{index}")
        terminal = TERMINALS[index - 1]
        if (set(playback) != {"plan", "index", "playback_id", "events", "event_times",
                             "file_bytes", "wav_sha256", "output_path_sha256"}
                or type(playback["index"]) is not int or playback["index"] != index
                or not _hex(playback["playback_id"], 32)
                or playback["playback_id"] in self._playback_ids
                or type(playback["file_bytes"]) is not int or playback["file_bytes"] <= 44
                or not _hex(playback["wav_sha256"], 64)
                or not _hex(playback["output_path_sha256"], 64)
                or playback["output_path_sha256"] != generated.get("output_path_sha256")
                or playback["events"] != [["admitted", ""], ["started", ""], ["terminal", terminal], ["released", ""]]
                or type(playback["event_times"]) is not list or len(playback["event_times"]) != 4
                or not all(self._trial_time(t) for t in playback["event_times"])):
            gate.refused("s45_sequence_release_mismatch")
        admitted_at, started_at, terminal_at, released_at = playback["event_times"]
        if not observed <= admitted_at <= started_at <= terminal_at <= released_at:
            gate.refused("s45_sequence_release_mismatch")
        turn_index = CLIP_TURNS[index - 1]
        ready_at = released_at
        if turn_index != CLIP_TURNS[index]:
            saved_at = self._saved_at(turn_index, generated)
            if terminal == "cancelled":
                self._prior_action(turn_index, playback, returned, saved_at)
            ready_at = max(ready_at, saved_at)
        self._playback_ids.add(playback["playback_id"])
        return ready_at

    def _phase_receipt(self, frame, index, side):
        name, record = super()._phase_receipt(frame, index, side)
        if name == "shutdown":
            return name, record
        request_id = frame["id"]
        if request_id in self._request_ids:
            gate.refused("s11_request_refused")
        self._request_ids.add(request_id)
        record.update(id=request_id, frame_sha256=sha256(canonical(frame)).hexdigest())
        if name in ("claim_character", "prepare_voice", "generate"):
            record.update(runtime_generation=frame["runtime_generation"],
                          character_session_id=frame["character_session_id"])
        if name == "generate":
            ready_at = self._prior_release(index - 1, side) if index > 1 else None
            self._prepared_witness()
            path = gate.safe_path(frame["output_path"])
            handle = frame["prepared_voice_id"]
            if path in self._output_paths or handle != self._prepared[0]:
                gate.refused("s11_request_refused")
            self._output_paths.add(path)
            turn_index = CLIP_TURNS[index - 1]
            turn = self._submitted_turn(turn_index)
            if (ready_at is not None and turn_index != CLIP_TURNS[index - 2]
                    and turn["observed_at"] < ready_at):
                gate.refused("s45_sequence_turn_mismatch")
            record.update(index=index, output_path_sha256=sha256(canonical(str(path))).hexdigest(),
                          prepared_voice_id=handle, turn_index=turn_index, conversation_id=turn["conversation_id"])
            name = f"generate-{index}"
        if side == "child" and canonical(record) != canonical(self._read_receipt("parent-" + name)):
            gate.refused("s45_sequence_parent_request_mismatch")
        return name, record

    def _reference_reply_receipt(self, frame, reply):
        name, record = super()._reference_reply_receipt(frame, reply)
        if reply.get("id") != frame["id"]:
            gate.refused("s45_sequence_reply_mismatch")
        record.update(id=frame["id"], prepared_voice_id=reply["prepared_voice_id"], runtime_generation=self._runtime)
        if frame["type"] == "generate":
            path = gate.safe_path(frame["output_path"])
            if type(reply.get("output_path")) is not str or Path(reply["output_path"]) != path:
                gate.refused("s45_sequence_reply_mismatch")
            index = self.counts["generate"]
            name = f"reference-generate-{index}"
            generated = self._read_receipt(f"parent-generate-{index}")
            if self.live and canonical(generated) != canonical(self._read_receipt(f"child-generate-{index}")):
                gate.refused("s45_sequence_receipt_mismatch")
            record.update(index=index, output_path_sha256=generated["output_path_sha256"],
                          cache_hit=reply["cache_hit"], cached=reply["cached"], observed_at=self.clock())
        return name, record
