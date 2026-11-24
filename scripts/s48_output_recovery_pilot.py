"""One approved S48 GUI with pinned input, code, runtime and action limits."""

from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4


REPO = Path(__file__).absolute().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(REPO))

from app.llm.structured_reply import project_reply
from app.normal.irodori_launch import canonical
from app.s11 import gate
from app.s11.daily_voice_gate import DailyVoiceLanePlan
from app.s11.output_recovery_gate import INVOCATION, SCOPE_PATH, SCOPE_SHA256
from app.s11.reference_gate import check_retention
from app.s11.session_gate import HOST, _read_inventory, _verify_inventory
from app.services.emergency_files import WindowsPrivacy
from scripts.prepare_s29_pcm_comparison import pin, stamp
from scripts.prepare_s38_reference_demo import copy_reference
from scripts.s47_daily_voice_trial import ANCHOR, JST, _audio_enumeration_app, _deny_external_io, _error_code, _hex


BASE = "1459599884cd907a57a2bce8cd008f8415cd8f08"
BRANCH = "codex/s48-normal-voice-output-recovery"
EXECUTION_TREE = ANCHOR.parent / "worktrees/puella-s48-output-recovery-r4-execution/Puella-Partner"
SCOPE = ANCHOR / SCOPE_PATH
PREPARATION = SCOPE.parent
RUN_ROOT = ANCHOR / "outputs" / INVOCATION
PRIVATE = RUN_ROOT.with_name(RUN_ROOT.name + "-inputs")
EVIDENCE = RUN_ROOT / "evidence"
SCHEMA = "puella-s48-execution-v1"
CONDITIONS = ("reference_approved", "retention_confirmed", "local_runtime_accepted",
              "mocked_recovery_passed", "independent_review_passed")
LANE_STEPS = (("1-A", 1), ("3-A", 3))
COUNTS = dict(gui_launches=1, mock_posts=3, native_launches=2, synth_attempts=2, playback_attempts=2)


def _require(condition, code):
    if not condition:
        gate.refused(code)


def _digest(value):
    return sha256(canonical(value)).hexdigest()


def _scope():
    raw = gate.read_bounded(SCOPE)
    _require(sha256(raw).hexdigest() == SCOPE_SHA256, "s48_scope_changed")
    scope = gate.decode(raw)
    limits = dict(COUNTS, real_posts=0, credential_reads=0, automatic_retries=0, usd=0)
    _require(scope["schema"] == "puella-s48-output-recovery-pilot-fixed-plan-v1"
             and scope["execution_authority"] is False and scope["limits"] == limits
             and scope["product"]["commit"] == BASE and scope["product"]["branch"] == BRANCH
             and scope["paths"] == dict(run_root=str(RUN_ROOT), normal_store=str(RUN_ROOT / "chat"),
                                        private_reference_input=str(PRIVATE / "reference-a.wav"),
                                        worker_root=str(RUN_ROOT / "workers"), evidence=str(EVIDENCE)),
             "s48_scope_changed")
    return scope, gate.FilePin(str(SCOPE), len(raw), SCOPE_SHA256)


def _host(execution):
    _require(os.name == "nt" and os.environ.get("COMPUTERNAME") == HOST
             and REPO == gate.safe_path(EXECUTION_TREE, exists=True)
             and Path(sys.executable) == ANCHOR / ".venv/Scripts/python.exe"
             and sys.flags.isolated and sys.dont_write_bytecode and not sys.flags.optimize
             and _hex(execution, 40) and execution != BASE and gate.repository_state() == (execution, True),
             "s48_execution_binding")
    branch = subprocess.check_output(["git", "-C", str(REPO), "branch", "--show-current"], text=True).strip()
    feature = subprocess.check_output(["git", "-C", str(ANCHOR), "rev-parse", "refs/heads/" + BRANCH],
                                      text=True).strip()
    diff = subprocess.check_output(["git", "-C", str(REPO), "diff", "--name-only", BASE, execution,
                                    "--", "app/normal", "app/llm", "app/services"])
    ancestry = subprocess.run(["git", "-C", str(REPO), "merge-base", "--is-ancestor", BASE, execution],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    _require(not branch and feature == execution and not diff and ancestry.returncode == 0, "s48_execution_binding")


def _window(scope, *, start=False):
    now = datetime.now(JST)
    key = "latest_start_jst" if start else "latest_new_action_jst"
    _require(now < datetime.fromisoformat(scope["deadline"][key]), "s48_trial_expired")
    return now


def _device(scope):
    from app.s11.gui_operator import _qt_device_snapshot

    device_id = scope["output"]["device_id_hex"]
    actual, available = _qt_device_snapshot()
    _require(actual == device_id and available.count(device_id) == 1, "s48_output_mismatch")


def _runtime(scope, execution):
    prior = scope["prior_material"]
    for name in ("scope", "binding", "voice_a_lane", "runtime_inventory"):
        gate.FilePin(**prior[name]).verify()
    old_lane = DailyVoiceLanePlan.from_record(gate.decode(gate.read_bounded(prior["voice_a_lane"]["path"])))
    old_inventory = _read_inventory(SimpleNamespace(inventory=gate.FilePin(**prior["runtime_inventory"])))
    _require(old_inventory["execution_sha"] == prior["execution_sha"]
             and old_lane.inventory.record() == prior["runtime_inventory"]
             and old_lane.device_id_hex == scope["output"]["device_id_hex"]
             and old_lane.parent_python == sys.executable, "s48_runtime_baseline_unconfirmed")
    app = REPO / "app"
    app_roots = [Path(path) for path in old_inventory["roots"] if Path(path).name == "app"]
    _require(len(app_roots) == 1, "s48_runtime_baseline_unconfirmed")
    old_app = app_roots[0]
    tracked = {REPO / name.decode("utf-8") for name in subprocess.check_output(
        ["git", "-C", str(REPO), "ls-files", "-z", "--", "app"]).split(b"\0") if name}
    _require({path for path in app.rglob("*") if path.is_file()} == tracked, "s48_runtime_app_mismatch")
    rows = [row for row in old_inventory["files"] if not Path(row["path"]).is_relative_to(old_app)]
    rows.extend(dict(stamp(path), links=1) for path in sorted(tracked))
    inventory = dict(old_inventory, execution_sha=execution, files=sorted(rows, key=lambda row: row["path"]),
                     roots=[str(app) if path == str(old_app) else path for path in old_inventory["roots"]])
    return old_lane, old_app, inventory


def _lane_plans(scope, scope_pin, previous, old_app, inventory, reference, rights):
    from app.s11.output_recovery_gate import REQUIRED_PINS, OutputRecoveryDescriptor, OutputRecoveryLanePlan

    pins = {}
    for item in previous.pins:
        path = Path(item.path)
        if path.is_relative_to(old_app):
            path = REPO / "app" / path.relative_to(old_app)
            item = pin(path)
        pins[path] = item
    for relative in (*("app/" + name for name in REQUIRED_PINS), "scripts/s48_output_recovery_pilot.py"):
        pins[REPO / relative] = pin(REPO / relative)
    for lane, step in LANE_STEPS:
        root = RUN_ROOT / "workers" / lane
        launch = replace(previous.launch, work_root=str(root / "runtime"),
                         output_root=str(RUN_ROOT / "chat/audio"))
        segments = scope["phases"][step - 1]["segments"]
        reply = project_reply(canonical(dict(segments=segments)).decode("utf-8"))
        _require(len(reply.speech) == 1, "s48_fixed_speech_mismatch")
        yield OutputRecoveryLanePlan(
            OutputRecoveryDescriptor(launch, str(root), tuple(pins.values()), previous.gpu_record),
            scope["output"]["device_id_hex"], scope["output"]["application_gain"],
            disable_debug_heap=previous.disable_debug_heap,
            reference_file=reference, rights_record=rights, inventory=inventory, parent_python=sys.executable,
            scope_file=scope_pin, scope_sha256=SCOPE_SHA256, lane=lane,
            character=scope["reference"]["character_id"], clip_hashes=(_digest(reply.speech[0]),))


def prepare_execution(execution):
    """Copy the approved input and bind the exact code/runtime, without launching."""
    _host(execution)
    scope, scope_pin = _scope()
    _window(scope, start=True)
    enumerator = _audio_enumeration_app()
    _device(scope)
    artifact = PREPARATION / ("execution-" + execution)
    _require(not any(gate.safe_path(path).exists() for path in (RUN_ROOT, PRIVATE, artifact)),
             "s48_trial_consumed")
    previous, old_app, manifest_record = _runtime(scope, execution)
    check_retention("after_review")
    privacy = WindowsPrivacy(strict_release=True)
    with privacy.fresh_directory(artifact) as preparation:
        manifest = preparation / "frozen-runtime.json"
        with manifest.open("xb") as stream:
            stream.write(canonical(manifest_record) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        inventory = pin(manifest)
        count = _verify_inventory(SimpleNamespace(inventory=inventory, launch=previous.launch,
                                                  parent_python=sys.executable), execution)
        source = gate.FilePin(**scope["reference"]["source"])
        with privacy.fresh_directory(PRIVATE) as inputs:
            reference, _ = copy_reference(source, inputs / "reference-a.wav")
            rights = inputs / "reference-a.rights.json"
            gate.write_once(rights, dict(reference_sha256=reference.sha256, permission_confirmed=True,
                                         scope="local S48 only", keep_until="after_review"))
            privacy.check(reference.path, directory=False)
            privacy.check(rights, directory=False)
            records = []
            for plan in _lane_plans(scope, scope_pin, previous, old_app, inventory, reference, pin(rights)):
                plan.verify_pins()
                lane_file = preparation / ("lane-" + plan.lane + ".json")
                gate.write_once(lane_file, plan.record())
                records.append(pin(lane_file).record())
            _host(execution)
            binding = preparation / "binding.json"
            gate.write_once(binding, dict(schema=SCHEMA, execution_sha=execution, scope_sha256=SCOPE_SHA256,
                                          lanes=records, inventory_files=count))
            return pin(binding)


@dataclass(frozen=True)
class ApprovedOutputRecoveryPilot:
    execution_sha: str
    binding_sha256: str
    scope_sha256: str
    reference_approved: bool
    retention_confirmed: bool
    local_runtime_accepted: bool
    mocked_recovery_passed: bool
    independent_review_passed: bool

    def conditions(self):
        return {name: getattr(self, name) for name in CONDITIONS}


def _conditions_valid(value):
    return (type(value) is dict and set(value) == set(CONDITIONS)
            and all(flag is True for flag in value.values()))


def _bundle(execution, binding_hash):
    from app.s11.output_recovery_gate import OutputRecoveryLanePlan

    binding = PREPARATION / ("execution-" + execution) / "binding.json"
    raw = gate.read_bounded(binding)
    _require(sha256(raw).hexdigest() == binding_hash, "s48_binding_changed")
    record = gate.decode(raw)
    _require(record["schema"] == SCHEMA and record["execution_sha"] == execution
             and record["scope_sha256"] == SCOPE_SHA256, "s48_binding_changed")
    plans = []
    for details, (lane, _) in zip(record["lanes"], LANE_STEPS, strict=True):
        receipt = gate.FilePin(**details)
        _require(Path(receipt.path) == binding.with_name("lane-" + lane + ".json"), "s48_binding_changed")
        raw = gate.read_bounded(receipt.path)
        _require(len(raw) == receipt.bytes and sha256(raw).hexdigest() == receipt.sha256, "s48_binding_changed")
        plan = OutputRecoveryLanePlan.from_record(gate.decode(raw))
        _require(plan.lane == lane, "s48_binding_changed")
        plans.append(plan)
    return tuple(plans)


def _launch_approvals(plans, proof, today):
    from app.s11.output_recovery_gate import ApprovedOutputRecoveryLane

    flags = proof["conditions"]
    return tuple(ApprovedOutputRecoveryLane(
        proof["execution_sha"], plan.fingerprint, today, flags["local_runtime_accepted"], True, True,
        flags["local_runtime_accepted"], flags["independent_review_passed"],
        real_playback_approved=True, output_device_confirmed=True,
        debug_heap_diagnostics_risk_accepted=plan.disable_debug_heap,
        scope_sha256=SCOPE_SHA256, daily_voice_approved=True,
        reference_permission_reviewed=flags["reference_approved"],
        retention_confirmed=flags["retention_confirmed"]) for plan in plans)


def _proof_valid(proof, deadline):
    return (type(proof) is dict and set(proof) == {"schema", "execution_sha", "scope_sha256", "bundle_sha256",
            "launch", "deadline", "slot", "approved_on", "lane_fingerprints", "conditions"}
            and proof["schema"] == SCHEMA and proof["scope_sha256"] == SCOPE_SHA256
            and type(proof["launch"]) is int and proof["launch"] == 1
            and _hex(proof["execution_sha"], 40) and _hex(proof["slot"], 32)
            and _hex(proof["bundle_sha256"], 64) and _conditions_valid(proof["conditions"])
            and type(proof["deadline"]) in (int, float) and proof["deadline"] == deadline
            and type(proof["lane_fingerprints"]) is list and len(proof["lane_fingerprints"]) == 2
            and all(_hex(value, 64) for value in proof["lane_fingerprints"])
            and len(set(proof["lane_fingerprints"])) == 2)


def _child(proof):
    from PySide6.QtWidgets import QApplication
    from app.s11.output_recovery_ledger import OutputRecoveryLedger
    from app.s11.output_recovery_operator import run_output_recovery_gui

    _require(type(proof) is dict and "deadline" in proof and _proof_valid(proof, proof["deadline"]),
             "s48_gui_authority_invalid")
    _host(proof["execution_sha"])
    scope, _ = _scope()
    now = _window(scope, start=True)
    deadline = proof["deadline"]
    _require(proof["approved_on"] == now.date().isoformat()
             and 0 < deadline - monotonic() <= scope["deadline"]["session_seconds"], "s48_gui_authority_invalid")
    privacy = WindowsPrivacy(strict_release=True)
    privacy.check(RUN_ROOT, directory=True)
    _require(gate.read_bounded(EVIDENCE / "gui-authority-1.json") == canonical(proof) + b"\n",
             "s48_gui_authority_invalid")
    ledger = OutputRecoveryLedger(RUN_ROOT, SCOPE_SHA256)
    ledger.admit_gui(deadline=deadline)
    try:
        gate.write_once(EVIDENCE / "gui-started-1.json", dict(slot=proof["slot"], deadline=deadline, pid=os.getpid()))
        plans = _bundle(proof["execution_sha"], proof["bundle_sha256"])
        _require(proof["lane_fingerprints"] == [plan.fingerprint for plan in plans], "s48_gui_authority_invalid")
        app = QApplication(["Puella Partner"])
        _device(scope)
        sys.addaudithook(_deny_external_io)
        result = run_output_recovery_gui(scope, plans, _launch_approvals(plans, proof, now.date()),
                                         ledger, scope_sha256=SCOPE_SHA256)
        gate.write_once(EVIDENCE / "gui-closed-1.json", dict(
            result, schema=SCHEMA, bundle_sha256=proof["bundle_sha256"], scope_sha256=SCOPE_SHA256,
            slot=proof["slot"]))
    except BaseException:
        ledger.fail()
        raise


def _launch_gui(proof):
    allowed = ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "COMPUTERNAME", "PROGRAMFILES", "PROGRAMW6432")
    environment = {name: os.environ[name] for name in allowed if name in os.environ}
    with subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).absolute()), "--gui-child"],
                          cwd=REPO, env=environment, stdin=subprocess.PIPE,
                          creationflags=subprocess.CREATE_NO_WINDOW) as process:
        try:
            process.communicate(canonical(proof) + b"\n", timeout=max(0, proof["deadline"] - monotonic()))
        except subprocess.TimeoutExpired:
            gate.write_once(EVIDENCE / "gui-expired-1.json", dict(slot=proof["slot"], deadline=proof["deadline"]))
            # The GUI stops admission on its own clock, then returns the exact owners.
            process.wait()
            gate.refused("s48_gui_deadline_exceeded")
        _require(process.returncode == 0, "s48_gui_process_not_returned")


def _verify_receipt(scope, proof, receipt, counts, admissions):
    from app.s11.output_recovery_operator import DISCONNECT_CONFIRM_SECONDS

    flags = ("storage_closed", "audio_closed", "player_closed", "native_closed",
             "generated_wavs_absent", "off_at_start", "listener_heard_initial_speech",
             "listener_heard_new_speech", "disconnect_initiated_during_playback", "old_speech_absent_while_off")
    _require(receipt["schema"] == SCHEMA and receipt["scope_sha256"] == SCOPE_SHA256
             and receipt["bundle_sha256"] == proof["bundle_sha256"] and receipt["slot"] == proof["slot"]
             and all(receipt.get(flag) is True for flag in flags)
             and receipt["fixture_posts"] == 3 and counts == COUNTS, "s48_gui_close_unknown")
    saved = receipt["saved_turns"]
    plays = receipt["playbacks"]
    lost = receipt["disconnect"]
    quiet = receipt["reconnect_off"]
    delay = lost["confirmation_delay_us"]
    _require(type(delay) is int and 0 <= delay < DISCONNECT_CONFIRM_SECONDS * 1_000_000
             and lost["observation_order"] in ("endpoint_first", "terminal_first"),
             "s48_output_recovery_unknown")
    _require([row["index"] for row in saved] == [1, 2, 3]
             and [row["clip"] for row in plays] == [1, 3]
             and len({row["generation"] for row in saved}) == 3
             and len({row["turn_id"] for row in saved}) == 3
             and len({row["playback_id"] for row in plays}) == 2
             and len({row["output_path_sha256"] for row in plays}) == 2
             and receipt["disconnected_save"] == dict(step=2, endpoint_absent_from_acceptance_to_commit=True,
                                                     synth_attempts=1, playback_attempts=1),
             "s48_evidence_mismatch")
    _require(lost["clip"] == 1 and lost["playback_id"] == plays[0]["playback_id"]
             and lost["endpoint_absent"] is True and lost["alternate_default"] is True
             and all(type(lost[key]) is int for key in ("pcm_processed_us", "pcm_duration_us", "progress_age_us"))
             and 0 < lost["pcm_processed_us"] and 0 <= lost["progress_age_us"] <= 120_000
             and lost["pcm_processed_us"] + lost["progress_age_us"] < lost["pcm_duration_us"]
             and quiet["device_id_sha256"] == scope["output"]["device_id_sha256"]
             and quiet["elapsed_us"] >= 3_000_000 and quiet["playbacks_at_start"] == quiet["playbacks_at_end"] == 1
             and all(quiet.get(key) is True for key in ("old_wav_absent", "old_source_released",
                                                        "old_player_closed", "old_worker_returned")),
             "s48_output_recovery_unknown")
    evidence = gate.safe_path(scope["paths"]["evidence"], exists=True)
    for name, record in (("disconnect", lost), ("disconnected-save", receipt["disconnected_save"]),
                         ("reconnect-off", quiet), ("listener", dict(initial_speech=True, new_speech=True,
                                                                   disconnect_initiated_during_playback=True,
                                                                   old_speech_absent_while_off=True))):
        _require(gate.read_bounded(evidence / (name + ".json")) == canonical(record) + b"\n",
                 "s48_evidence_mismatch")
    for row, turn, terminals in zip(plays, (saved[0], saved[2]), (("cancelled", "failed"), ("completed",)), strict=True):
        _require(row["generation"] == turn["generation"] and row["terminal"] in terminals
                 and row["source_released"] is True and _hex(row["playback_id"], 32)
                 and _hex(row["wav_sha256"], 64) and _hex(row["output_path_sha256"], 64)
                 and type(row["file_bytes"]) is int and row["file_bytes"] >= 44, "s48_playback_evidence_unknown")
    _verify_native_admissions(scope, proof, saved, plays, admissions)
    _verify_database(scope, saved)


def _ordered_record(folder, name):
    raw = gate.read_bounded(folder / (name + ".json"))
    record = gate.decode(raw)
    _require(type(record) is dict and raw == canonical(record) + b"\n", "s48_native_evidence_mismatch")
    return record


def _verify_native_admissions(scope, proof, saved, plays, admissions):
    workers = gate.safe_path(scope["paths"]["worker_root"], exists=True)
    witnesses = {(kind, phase): data for kind, phase, data in admissions}
    for (lane, clip), lane_sha, play in zip(LANE_STEPS, proof["lane_fingerprints"], plays, strict=True):
        folder = gate.safe_path(workers / lane / "evidence", exists=True)
        parent = _ordered_record(folder, f"parent-generate-{clip}")
        child = _ordered_record(folder, f"child-generate-{clip}")
        generation = _ordered_record(folder, f"reference-generate-{clip}")
        returned = _ordered_record(folder, "lane-returned")
        _require(parent == child and parent["saved_sha256"] == _digest(saved[clip - 1])
                 and generation["clip"] == clip and generation["frame_sha256"] == parent["frame_sha256"]
                 and all(generation[key] == play[key] for key in ("wav_sha256", "output_path_sha256", "file_bytes"))
                 and witnesses.get(("native", clip)) == dict(lane_sha256=lane_sha)
                 and witnesses.get(("generate", clip)) == dict(frame_sha256=parent["frame_sha256"])
                 and witnesses.get(("play", clip)) == dict(playback_id=play["playback_id"], wav_sha256=play["wav_sha256"])
                 and returned["schema"] == "puella-s48-native-lane-return-v1"
                 and returned["scope_sha256"] == SCOPE_SHA256 and returned["plan"] == lane_sha
                 and returned["lane"] == lane and returned["clips"] == [clip]
                 and returned["generation_sha256"] == [_digest(generation)], "s48_native_evidence_mismatch")


def _phase_status(admissions):
    attempted = None if admissions is None else {clip for _, clip, _ in admissions if clip is not None}
    return {str(phase): "UNKNOWN" if attempted is None or phase in attempted else "NOT_RUN"
            for phase in (1, 2, 3)}


def _verify_database(scope, saved):
    chat = gate.safe_path(scope["paths"]["normal_store"], exists=True)
    evidence = gate.safe_path(scope["paths"]["evidence"], exists=True)
    db = gate.safe_path(chat / "conversations" / "conversations.sqlite3", exists=True)
    conversation = saved[0]["conversation_id"]
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=.5)) as connection:
        rows = connection.execute(
            "SELECT conversation_id, turn_id, turn_seq, status, user_text, assistant_text "
            "FROM turns ORDER BY turn_seq").fetchall()
        role = connection.execute(
            "SELECT character_id, role, main_id FROM normal_conversation_roles WHERE conversation_id=?",
            (conversation,)).fetchall()
    _require(role == [(scope["reference"]["character_id"], "MAIN", conversation)] and len(rows) == 3,
             "s48_sqlite_evidence_mismatch")
    for phase, saved_row, (cid, turn, seq, status, user, answer) in zip(scope["phases"], saved, rows, strict=True):
        clip = phase["step"]
        projection = project_reply(canonical(dict(segments=phase["segments"])).decode("utf-8"))
        _require(cid == conversation == saved_row["conversation_id"] and saved_row["character"] == "A"
                 and _hex(cid, 32) and _hex(turn, 32) and _hex(saved_row["generation"], 32)
                 and saved_row["scope_sha256"] == SCOPE_SHA256 and saved_row["turn_id"] == turn
                 and saved_row["seq"] == seq == clip and status == "SUCCEEDED"
                 and type(user) is str and 1 <= len(user) <= 120 and user == user.strip()
                 and answer == projection.text and saved_row["full_sha256"] == _digest(answer)
                 and saved_row["speech_sha256"] == _digest(projection.speech[0])
                 and gate.read_bounded(evidence / f"saved-{clip}.json") == canonical(saved_row) + b"\n",
                 "s48_sqlite_evidence_mismatch")
    worker = gate.safe_path(scope["paths"]["worker_root"], exists=True)
    _require(not any(any(root.rglob("*.wav")) for root in (chat / "audio", worker)),
             "s48_generated_wavs_present")


def run_approved_output_recovery(approval):
    from app.s11.output_recovery_ledger import OutputRecoveryLedger

    _require(type(approval) is ApprovedOutputRecoveryPilot and approval.scope_sha256 == SCOPE_SHA256
             and _conditions_valid(approval.conditions()), "s48_trial_not_authorized")
    _host(approval.execution_sha)
    scope, _ = _scope()
    _window(scope, start=True)
    enumerator = _audio_enumeration_app()
    _device(scope)
    plans = _bundle(approval.execution_sha, approval.binding_sha256)
    _verify_inventory(plans[0], approval.execution_sha)
    for plan in plans:
        plan.verify_pins()
    now = _window(scope, start=True)
    _device(scope)
    absolute_end = datetime.fromisoformat(scope["deadline"]["latest_new_action_jst"])
    deadline = monotonic() + min(scope["deadline"]["session_seconds"], (absolute_end - now).total_seconds())
    privacy = WindowsPrivacy(strict_release=True)
    with privacy.fresh_directory(RUN_ROOT):
        EVIDENCE.mkdir()
        (RUN_ROOT / "workers").mkdir()
        ledger = OutputRecoveryLedger(RUN_ROOT, SCOPE_SHA256)
        try:
            ledger.begin_launch(1, deadline=deadline)
            proof = dict(schema=SCHEMA, execution_sha=approval.execution_sha, scope_sha256=SCOPE_SHA256,
                         bundle_sha256=approval.binding_sha256, launch=1, deadline=deadline,
                         slot=uuid4().hex, approved_on=now.date().isoformat(),
                         lane_fingerprints=[plan.fingerprint for plan in plans], conditions=approval.conditions())
            gate.write_once(EVIDENCE / "gui-authority-1.json", proof)
            ledger.check()
            _launch_gui(proof)
            ledger.verify_finished(1)
            path = EVIDENCE / "gui-closed-1.json"
            receipt = gate.decode(gate.read_bounded(path))
            counts = ledger.counts()
            _verify_receipt(scope, proof, receipt, counts, ledger.admissions())
            gate.write_once(EVIDENCE / "gui-returned-1.json",
                            dict(slot=proof["slot"], returncode=0, closure_sha256=pin(path).sha256))
        except Exception as error:
            ledger.fail()
            try:
                counts = ledger.counts()
                admissions = ledger.admissions()
            except Exception:
                counts = None
                admissions = None
            gate.write_once(EVIDENCE / "result.json", dict(schema=SCHEMA, outcome="UNKNOWN",
                            scope_sha256=SCOPE_SHA256, execution_sha=approval.execution_sha,
                            reason=_error_code(error), attempts=counts, phases=_phase_status(admissions), real_posts=0))
            raise
        summary = dict(schema=SCHEMA, outcome="PASS", scope_sha256=SCOPE_SHA256,
                       execution_sha=approval.execution_sha, attempts=counts, real_posts=0,
                       phases=dict.fromkeys(("1", "2", "3"), "PASS"), participant_assessment="PASS")
        gate.write_once(EVIDENCE / "result.json", summary)
    return summary


if __name__ == "__main__":
    if sys.argv[1:] != ["--gui-child"]:
        raise SystemExit(2)
    try:
        raw = sys.stdin.buffer.readline(gate.MAX_PLAN + 1)
        _require(raw.endswith(b"\n") and len(raw) <= gate.MAX_PLAN, "s48_gui_authority_invalid")
        _child(gate.decode(raw))
    except Exception as error:
        print(_error_code(error), file=sys.stderr)
        raise SystemExit(3) from None
