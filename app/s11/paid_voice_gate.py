"""Bind paid Native requests to saved and reviewed chat turns."""
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType

from app.normal.irodori_launch import canonical
from . import gate
from .managed_reference_gate import ManagedReferenceGuiPlan, ManagedReferenceSession
from .reference_gate import ApprovedReferenceGui, _approved_reference_run, _check_reference_approval, _hex


SCHEMA = "puella-s46-paid-voice-v1"
INVOCATION = "s46-llm-registered-voice-once"
PAID_PLAN_PATH = "docs/s31-structured-product-sequence-plan.json"
PAID_PLAN_SHA256 = "ca7eb705ceaa972c7c046b103598037f6a20782ec1a6ecd36059299914e8a9eb"
REQUIRED_PINS = ("s11/paid_voice_gate.py", "s11/managed_sequence_operator.py", "llm/structured_reply.py",
                 "services/pcm_playback.py")
REQUIRED_REPOSITORY_PINS = (PAID_PLAN_PATH, "docs/s46-llm-registered-voice.md", "scripts/s31_structured_sub_trial.py",
                            "scripts/s46_paid_voice_trial.py", "scripts/prepare_s38_reference_demo.py")
CHARACTER = "s31-synthetic-mio"
TURN_ROLES = ("MAIN", "SUB", "MAIN")
CONVERSATIONS = MappingProxyType(dict(MAIN="6169a51f41244a138cc82d72feefd205",
                                      SUB="c699d9ea0df146f2a49f054d2455f154"))
MAX_CLIPS_PER_TURN = 2
MAX_CLIPS = 6
MAX_CLIP_BYTES = 240
OVERALL_SECONDS = 600
CLOSE_START_SECONDS = 540
IDENTITY_FIELDS = ("index", "conversation_id", "turn_id", "generation", "reply_sha256")
JST = timezone(timedelta(hours=9))


def invocation_root():
    return Path(__file__).absolute().parents[2] / "outputs" / INVOCATION


def jst_day():
    return datetime.now(JST).date()


@dataclass(frozen=True, repr=False)
class PaidVoicePlan(ManagedReferenceGuiPlan):
    schema = SCHEMA
    proof_schema = gate.PAID_VOICE_PROOF_SCHEMA
    reference_scope = "local_registered_paid_chat_three_turn_generate_and_play_once"
    scope_path = PAID_PLAN_PATH
    scope_sha256 = PAID_PLAN_SHA256
    required_repository_pins = REQUIRED_REPOSITORY_PINS
    turn_roles = TURN_ROLES
    conversations = CONVERSATIONS
    clips_per_turn = MAX_CLIPS_PER_TURN
    max_clips = MAX_CLIPS

    @property
    def character_id(self):
        return CHARACTER

    def _output_record(self, value):
        return dict(value, windows_volume_percent=10)

    def record(self):
        record = super().record()
        record.update(schema=self.schema, character_id=self.character_id, reference_scope=self.reference_scope,
                      paid_chat_plan=dict(path=self.scope_path, sha256=self.scope_sha256),
                      output=self._output_record(record["output"]))
        turns = len(self.turn_roles)
        record["limits"].update(main=1, sub=len(self.conversations) - 1, send=turns, post=turns,
                                credential_reads=turns, external_api=turns,
                                generate=self.max_clips, playback=self.max_clips, real_playback=self.max_clips,
                                clips_per_turn=self.clips_per_turn, clip_utf8_bytes=MAX_CLIP_BYTES,
                                overall_seconds=OVERALL_SECONDS, close_start_seconds=CLOSE_START_SECONDS)
        return record

    def verify_pins(self):
        repo = Path(__file__).absolute().parents[2]
        required = {str(repo / "app" / name) for name in REQUIRED_PINS}
        required.update(str(repo / name) for name in self.required_repository_pins)
        pins = {pin.path: pin for pin in self.pins}
        if (not required <= pins.keys() or str(repo / self.scope_path) not in pins
                or pins[str(repo / self.scope_path)].sha256 != self.scope_sha256):
            gate.refused("s11_inventory_incomplete")
        super().verify_pins()


@dataclass(frozen=True)
class ApprovedPaidVoice(ApprovedReferenceGui):
    paid_chat_approved: bool = field(kw_only=True)
    project_and_billing_confirmed: bool = field(kw_only=True)
    model_access_confirmed: bool = field(kw_only=True)
    same_day_standard_pricing_confirmed: bool = field(kw_only=True)


def check_paid_voice_fields(plan, approval):
    if (type(plan) is not PaidVoicePlan or type(approval) is not ApprovedPaidVoice
            or any(value is not True for value in (
                approval.paid_chat_approved, approval.project_and_billing_confirmed,
                approval.model_access_confirmed, approval.same_day_standard_pricing_confirmed))):
        gate.refused("s46_paid_voice_not_authorized")
    _check_reference_approval(plan, approval, invocation_root(), approval_type=ApprovedPaidVoice)


@contextmanager
def approved_paid_voice(plan, approval):
    """Use only after explicit approval of the exact paid plan and output."""
    with _approved_reference_run(plan, approval, PaidVoiceSession) as session:
        session.check_admission()
        yield session


def _digest(value):
    return sha256(canonical(value)).hexdigest()


class PaidVoiceSession(ManagedReferenceSession):
    plan_type = PaidVoicePlan

    def __init__(self, plan, *, live=False, clock=gate.monotonic):
        super().__init__(plan, live=live, clock=clock)
        self._side = None
        self._requests = set()
        self._paths = set()
        self._saved_turns = {}
        self._grants = {}
        self._clips = []
        self._playback = {}

    @property
    def nonce(self):
        return self.proof["nonce"] if self.proof is not None else None

    def _phase_limit(self, kind):
        return self.plan.max_clips if kind == "generate" else super()._phase_limit(kind)

    def _matches_generation_speech(self, text):
        return type(text) is str and bool(text.strip()) and len(text.encode("utf-8")) <= MAX_CLIP_BYTES

    def approval_current(self):
        return not self.live or (self.proof is not None
            and self.proof["approval"]["approved_on"] == jst_day().isoformat())

    def check_admission(self, *, cleanup=False):
        if cleanup:
            return
        self.check()
        if not self.approval_current():
            gate.refused("s46_approval_day_changed")
        if self.clock() >= self.deadline - (OVERALL_SECONDS - CLOSE_START_SECONDS):
            gate.refused("s46_close_start_deadline")

    def _trial_time(self, value):
        return (type(value) in (int, float) and self.deadline - OVERALL_SECONDS <= value
                <= self.clock() and value < self.deadline)

    def _read(self, name):
        raw = gate.read_bounded(Path(self.plan.root) / "evidence" / (name + ".json"))
        record = gate.decode(raw)
        if (type(record) is not dict or record.get("plan") != self.plan.fingerprint
                or raw != canonical(record) + b"\n"):
            gate.refused("s46_receipt_mismatch")
        return record

    def _prepared_witness(self):
        prepared = self._read("reference-prepare_voice")
        admitted = self._read("parent-prepare_voice")
        handle, revision = prepared.get("prepared_voice_id"), prepared.get("reference_revision")
        if (set(prepared) != {"plan", "id", "prepared_voice_id", "runtime_generation",
                             "reference_sha256", "reference_revision"}
                or prepared["id"] != admitted.get("id") or prepared["runtime_generation"] != self._runtime
                or prepared["reference_sha256"] != self.plan.reference_file.sha256
                or not _hex(handle, 32) or not _hex(revision, 64)
                or (self._prepared is not None and self._prepared != (handle, revision))):
            gate.refused("s46_prepared_mismatch")
        self._prepared = handle, revision

    def _saved(self, index):
        role = self.plan.turn_roles[index - 1]
        saved = self._read(f"saved-{index}")
        if (set(saved) != {"plan", "nonce", *IDENTITY_FIELDS, "role", "observed_at"}
                or saved["nonce"] != self.nonce or type(saved["index"]) is not int or saved["index"] != index
                or saved["role"] != role or saved["conversation_id"] != self.plan.conversations[role]
                or not _hex(saved["turn_id"], 32) or not _hex(saved["generation"], 32)
                or not _hex(saved["reply_sha256"], 64) or not self._trial_time(saved["observed_at"])
                or canonical(saved) != canonical(self._saved_turns.get(index, saved))):
            gate.refused("s46_saved_turn_mismatch")
        self._saved_turns[index] = saved
        return saved

    def grant_voice(self, index, *, conversation_id, turn_id, generation, reply_sha256, chunks):
        """Spend one turn's voice grant after the GUI verifies save, usage and review."""
        with self._lock:
            try:
                self.check_admission()
                if (self._side != "parent" or not self.counts["prepare_voice"] or self.counts["shutdown"]
                        or type(index) is not int or not 1 <= index <= len(self.plan.turn_roles)
                        or index != len(self._grants) + 1
                        or type(chunks) not in (tuple, list) or not 0 < len(chunks) <= self.plan.clips_per_turn
                        or len(self._clips) + len(chunks) > self.plan.max_clips
                        or not all(self._matches_generation_speech(chunk) for chunk in chunks)):
                    gate.refused("s46_grant_refused")
                previous_release = self._verify_playback() if index > 1 else None
                self._prepared_witness()
                saved = self._saved(index)
                if ((conversation_id, turn_id, generation, reply_sha256)
                        != (saved["conversation_id"], saved["turn_id"], saved["generation"], saved["reply_sha256"])
                        or (previous_release is not None and saved["observed_at"] < previous_release)):
                    gate.refused("s46_saved_turn_mismatch")
                record = dict(plan=self.plan.fingerprint, nonce=self.nonce,
                              **{key: saved[key] for key in IDENTITY_FIELDS},
                              chunk_sha256=[_digest(chunk) for chunk in chunks],
                              chunk_bytes=[len(chunk.encode("utf-8")) for chunk in chunks],
                              prepared_voice_id=self._prepared[0], approved_at=self.clock())
                self._check_grant_identity(index, record)
                self._grants[index] = record
                gate.write_once(Path(self.plan.root) / "evidence" / f"voice-grant-{index}.json", record)
                self.check_admission()
            except BaseException:
                self.failure = self.failure or "s46_grant_refused"
                raise

    def _check_grant_identity(self, index, record):
        if any(previous != index and (grant["turn_id"] == record["turn_id"]
                                      or grant["generation"] == record["generation"])
               for previous, grant in self._grants.items()):
            gate.refused("s46_grant_mismatch")

    def _grant(self, index):
        if not 1 <= index <= len(self.plan.turn_roles):
            gate.refused("s46_grant_mismatch")
        record = self._read(f"voice-grant-{index}")
        saved = self._saved(index)
        hashes, lengths = record.get("chunk_sha256"), record.get("chunk_bytes")
        approved = record.get("approved_at")
        previous = self._grants.get(index)
        if (set(record) != {"plan", "nonce", *IDENTITY_FIELDS, "chunk_sha256", "chunk_bytes",
                            "prepared_voice_id", "approved_at"}
                or record["nonce"] != self.nonce
                or any(canonical(record[key]) != canonical(saved[key]) for key in IDENTITY_FIELDS)
                or record["prepared_voice_id"] != self._prepared[0]
                or not self._trial_time(approved) or approved < saved["observed_at"]
                or approved >= self.deadline - (OVERALL_SECONDS - CLOSE_START_SECONDS)
                or type(hashes) is not list or type(lengths) is not list
                or not 0 < len(hashes) == len(lengths) <= self.plan.clips_per_turn
                or not all(_hex(value, 64) for value in hashes)
                or not all(type(size) is int and 0 < size <= MAX_CLIP_BYTES for size in lengths)
                or (self._side == "parent" and previous is None)
                or (previous is not None and canonical(record) != canonical(previous))):
            gate.refused("s46_grant_mismatch")
        self._check_grant_identity(index, record)
        self._grants[index] = record
        return record

    def _verified_reference_return(self, index):
        generated = self._clips[index - 1]
        if (canonical(generated) != canonical(self._read(f"parent-generate-{index}"))
                or ((self.live or self._side == "child")
                    and canonical(generated) != canonical(self._read(f"child-generate-{index}")))):
            gate.refused("s46_receipt_mismatch")
        returned = self._read(f"reference-generate-{index}")
        observed = returned.get("observed_at")
        expected = dict(plan=self.plan.fingerprint, index=index, id=generated["id"],
                        runtime_generation=self._runtime, prepared_voice_id=self._prepared[0],
                        reference_revision=self._prepared[1], reference_sha256=self.plan.reference_file.sha256,
                        output_path_sha256=generated["output_path_sha256"], cache_hit=True, cached=True,
                        observed_at=observed)
        grant = self._grant(generated["turn_index"])
        if (generated["grant_sha256"] != _digest(grant) or canonical(returned) != canonical(expected)
                or not self._trial_time(observed) or observed < grant["approved_at"]):
            gate.refused("s46_return_mismatch")
        return generated, grant, observed

    def _playback_end(self, index, generated, observed):
        playback = self._read(f"playback-{index}")
        event_times = playback.get("event_times")
        playback_id = playback.get("playback_id")
        witness = playback_id, _digest(playback)
        if (set(playback) != {"plan", "index", "playback_id", "events", "event_times",
                             "file_bytes", "wav_sha256", "output_path_sha256"}
                or type(playback["index"]) is not int or playback["index"] != index
                or not _hex(playback_id, 32)
                or any(other != index and entry[0] == playback_id for other, entry in self._playback.items())
                or self._playback.get(index, witness) != witness
                or type(playback["file_bytes"]) is not int or playback["file_bytes"] <= 44
                or not _hex(playback["wav_sha256"], 64)
                or playback["output_path_sha256"] != generated["output_path_sha256"]
                or playback["events"] != [["admitted", ""], ["started", ""], ["terminal", "completed"], ["released", ""]]
                or type(event_times) is not list or len(event_times) != 4
                or not all(self._trial_time(stamp) for stamp in event_times)
                or not observed <= event_times[0] <= event_times[1] <= event_times[2] <= event_times[3]):
            gate.refused("s46_release_mismatch")
        self._playback[index] = witness
        return event_times[3]

    def _verify_playback(self):
        if not self._clips or self._clips[-1]["turn_index"] != len(self._grants):
            gate.refused("s46_release_mismatch")
        self._prepared_witness()
        for index in range(1, len(self._clips) + 1):
            generated, grant, observed = self._verified_reference_return(index)
            released = self._playback_end(index, generated, observed)
        if generated["turn_clip"] != len(grant["chunk_sha256"]):
            gate.refused("s46_release_mismatch")
        return released

    def verify_playback(self):
        """Confirm all issued clips have played and their source was released."""
        with self._lock:
            try:
                self.check()
                self._verify_playback()
                return len(self._clips)
            except BaseException:
                self.failure = self.failure or "s46_release_mismatch"
                raise

    def _next_clip(self, index):
        if index == 1:
            return self._grant(1), 1
        generated, prior, returned = self._verified_reference_return(index - 1)
        released = self._playback_end(index - 1, generated, returned)
        turn_clip = generated["turn_clip"]
        if turn_clip < len(prior["chunk_sha256"]):
            return prior, turn_clip + 1
        turn = generated["turn_index"] + 1
        grant = self._grant(turn)
        if self._saved(turn)["observed_at"] < released:
            gate.refused("s46_saved_turn_mismatch")
        return grant, 1

    def _phase_receipt(self, frame, index, side):
        name, record = super()._phase_receipt(frame, index, side)
        if name == "shutdown":
            return name, record
        request_id = frame["id"]
        if self._side not in (None, side) or request_id in self._requests:
            gate.refused("s11_request_refused")
        self._side = side
        self._requests.add(request_id)
        record.update(id=request_id, frame_sha256=_digest(self.wire_frame(frame)))
        if name == "preload" and canonical(self._read("registered-source")) != canonical(self.plan.registered_evidence()):
            gate.refused("s46_prepared_mismatch")
        if name == "generate":
            self._prepared_witness()
            grant, clip = self._next_clip(index)
            path = gate.safe_path(frame["output_path"])
            text = frame["text"]
            if (path in self._paths or frame["prepared_voice_id"] != self._prepared[0]
                    or _digest(text) != grant["chunk_sha256"][clip - 1]
                    or len(text.encode("utf-8")) != grant["chunk_bytes"][clip - 1]):
                gate.refused("s46_clip_mismatch")
            self._paths.add(path)
            record.update(index=index, output_path_sha256=_digest(str(path)),
                          prepared_voice_id=self._prepared[0], turn_index=grant["index"], turn_clip=clip,
                          conversation_id=grant["conversation_id"], turn_id=grant["turn_id"],
                          generation=grant["generation"], grant_sha256=_digest(grant),
                          saved_sha256=_digest(self._saved_turns[grant["index"]]))
            self._clips.append(record)
            name = f"generate-{index}"
        if side == "child" and canonical(record) != canonical(self._read("parent-" + name)):
            gate.refused("s46_parent_request_mismatch")
        return name, record

    def observe_reply(self, frame, reply):
        if frame["type"] == "prepare_voice":
            parent = self._read("parent-prepare_voice")
            if (reply.get("id") != frame["id"] or parent["frame_sha256"] != _digest(frame)
                    or (self.live and canonical(parent) != canonical(self._read("child-prepare_voice")))):
                gate.refused("s46_prepared_mismatch")
        super().observe_reply(frame, reply)

    def _reference_reply_receipt(self, frame, reply):
        name, record = super()._reference_reply_receipt(frame, reply)
        if reply.get("id") != frame["id"]:
            gate.refused("s46_return_mismatch")
        record.update(id=frame["id"], prepared_voice_id=reply["prepared_voice_id"], runtime_generation=self._runtime)
        if frame["type"] == "generate":
            index = self.counts["generate"]
            name = f"reference-generate-{index}"
            generated = self._clips[index - 1]
            if (reply.get("output_path") != frame["output_path"]
                    or _digest(self.wire_frame(frame)) != generated["frame_sha256"]
                    or (self.live and canonical(generated) != canonical(self._read(f"child-generate-{index}")))):
                gate.refused("s46_return_mismatch")
            record.update(index=index, output_path_sha256=generated["output_path_sha256"],
                          cache_hit=reply["cache_hit"], cached=reply["cached"], observed_at=self.clock())
        return name, record
