"""One authorized isolated two-launch run of the ordinary Windows GUI."""
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from hashlib import sha256
from math import isfinite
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
from app.normal.metering import TokenUsage, UsageLedger
from app.s11 import gate
from app.s11.daily_voice_gate import _canonical_receipt, _digest
from app.s11.free_input_voice_gate import reviewed_reference_scope
from app.s11.reference_gate import _hex, check_retention
from app.s11.s51_daily_launch_gate import (
    ApprovedS51DailyLaunchLane, GUI_CONDITIONS, GUI_SCHEMA, LANES, REQUIRED_PINS, REQUIRED_REPO_PINS,
    SCOPE_PATH, SCOPE_SHA256, S51DailyLaunchDescriptor, S51DailyLaunchLanePlan,
    approved_s51_daily_launch_native, invocation_id, invocation_name, reference_character,
)
from app.s11.s51_daily_launch_ledger import S51DailyLaunchLedger
from app.s11.session_gate import HOST, _verify_inventory
from app.services.emergency_files import WindowsPrivacy
from scripts.prepare_s29_pcm_comparison import pin
from scripts.prepare_s38_reference_demo import copy_reference
from scripts.s47_daily_voice_trial import ANCHOR, JST, _audio_enumeration_app, _deny_external_io, _error_code
from scripts.s50_daily_voice_pilot import _runtime


BASE = "349525f87768f08bc73ae04d116346481cdbad72"
BRANCH = "codex/s51-daily-launch-voice"
RUNTIME_BASIS = {
    "prior_execution_sha": "533ad1b8231abff86130049752d09112916f2a96",
    "prior_inventory_sha256": "08f1e66ed84d59d7e0c0d41fffb0e832d07c5de393b2fd717d857d07061df797",
}
STARTUP_FILE = "startup.json"
CLOSE_RESERVE = 120
COUNTS = (
    dict(gui_launches=1, mock_posts=2, native_launches=1, reference_preparations=1,
         synth_attempts=1, playback_attempts=1),
    dict(gui_launches=2, mock_posts=3, native_launches=2, reference_preparations=2,
         synth_attempts=2, playback_attempts=2),
)


def _require(condition, code):
    if not condition:
        gate.refused(code)


def _scope():
    path = REPO / SCOPE_PATH
    raw = gate.read_bounded(path)
    _require(sha256(raw).hexdigest() == SCOPE_SHA256, "s51_scope_changed")
    return gate.decode(raw), gate.FilePin(str(path), len(raw), SCOPE_SHA256)


def _host(execution):
    _require(os.name == "nt" and os.environ.get("COMPUTERNAME") == HOST
             and Path(sys.executable) == ANCHOR / ".venv/Scripts/python.exe"
             and sys.flags.isolated and sys.dont_write_bytecode and not sys.flags.optimize
             and _hex(execution, 40) and execution != BASE and gate.repository_state() == (execution, True),
             "s51_execution_binding")
    git = ["git", "-C", str(REPO)]
    feature = subprocess.check_output([*git, "rev-parse", "refs/heads/" + BRANCH], text=True).strip()
    branch = subprocess.check_output([*git, "branch", "--show-current"], text=True).strip()
    ancestor = subprocess.run([*git, "merge-base", "--is-ancestor", BASE, execution], check=False)
    _require(feature == execution and branch in ("", BRANCH) and ancestor.returncode == 0, "s51_execution_binding")


def _window(scope, approved_on, *, start=False):
    now = datetime.now(JST)
    _require(now.date() == approved_on and (not start or
             now.time() < time.fromisoformat(scope["timing"]["latest_first_start_jst"])), "s51_trial_expired")


def _device(expected):
    from scripts.s49_free_input_voice_operator import _aw920h_snapshot

    actual, devices = _aw920h_snapshot()
    _require(actual == expected and devices.count(expected) == 1, "s51_output_mismatch")


def _source(scope):
    metadata = scope["source"]
    witness, reference, device_id = reviewed_reference_scope(ANCHOR / metadata["reviewed_scope"])
    _require(metadata["reviewed_scope_sha256"] == witness.sha256, "s51_reference_changed")
    return reference, device_id


def _projection(phase):
    return project_reply(canonical({"segments": phase["segments"]}).decode("utf-8"))


def _build_plans(root, scope, scope_pin, execution, device, original, privacy, day, runtime):
    previous, old_repo, inventory_data = runtime
    inventory_path = root / "plans" / "frozen-runtime.json"
    # The full existing Windows runtime inventory is larger than a proof frame.
    with inventory_path.open("xb") as output:
        output.write(canonical(inventory_data) + b"\n")
        output.flush()
        os.fsync(output.fileno())
    inventory = pin(inventory_path)
    _verify_inventory(SimpleNamespace(inventory=inventory, parent_python=sys.executable, launch=previous.launch),
                      execution)
    pins = {}
    for old in previous.pins:
        path = Path(old.path)
        if path.is_relative_to(old_repo):
            path = REPO / path.relative_to(old_repo)
            old = pin(path)
        pins[path] = old
    for relative in (*(f"app/{name}" for name in REQUIRED_PINS), *REQUIRED_REPO_PINS):
        path = REPO / relative
        pins[path] = pin(path)
    target = _initialize_store(root)
    private = _private(root)
    _window(scope, day, start=True)
    check_retention(scope["source"]["keep_until"])
    with privacy.fresh_directory(private):
        reference, _ = copy_reference(original, private / "reference-a.wav")
        rights_path = private / "reference-a.rights.json"
        gate.write_once(rights_path, dict(reference_sha256=reference.sha256, permission_confirmed=True,
                   scope="local S51 only", keep_until=scope["source"]["keep_until"]))
        privacy.check(reference.path, directory=False)
        privacy.check(rights_path, directory=False)
    character = reference_character(scope, ANCHOR)
    plan_pins = []
    for lane, (_, _, (clip,)) in LANES.items():
        worker = root / "workers" / lane
        launch = replace(previous.launch, output_root=str(target.root / "audio"), work_root=str(worker / "runtime"))
        speech, = _projection(scope["phases"][clip - 1]).speech
        plan = S51DailyLaunchLanePlan(
            S51DailyLaunchDescriptor(launch, str(worker), tuple(pins.values()), previous.gpu_record),
            device, previous.gain, disable_debug_heap=previous.disable_debug_heap,
            reference_file=reference, rights_record=pin(rights_path), inventory=inventory,
            parent_python=sys.executable, scope_file=scope_pin, scope_sha256=SCOPE_SHA256,
            lane=lane, character=character, clip_hashes=(_digest(speech),), store_id=target.store_id)
        plan.verify_pins()
        path = root / "plans" / f"lane-{lane}.json"
        gate.write_once(path, plan.record())
        plan_pins.append(pin(path).record())
    path = root / "plans" / "binding.json"
    gate.write_once(path, dict(schema=GUI_SCHEMA, execution_sha=execution, scope_sha256=SCOPE_SHA256, lanes=plan_pins))
    return pin(path).sha256


def _initialize_store(root):
    from app.normal.catalog import Catalog
    from app.normal.startup import StartupPreferences
    from app.normal.storage import NormalStore, NormalTarget

    target = NormalTarget.prepare(root / "chat", create=True)
    store = NormalStore(target, characters=Catalog(target.root / "characters").characters)
    try:
        _require(not store.open().conversations, "s51_initial_store_not_empty")
    finally:
        _require(store.close(), "s51_storage_return_unknown")
    (target.root / "audio").mkdir()
    preferences = StartupPreferences(root / STARTUP_FILE)
    preferences.remember(target)
    preferences.set_destination("character_selection")
    return target


def _private(root):
    return root.with_name(root.name + "-inputs")


def _bundle(root, execution, binding_hash):
    path = root / "plans" / "binding.json"
    binding, raw = _canonical_receipt(path)
    _require(sha256(raw).hexdigest() == binding_hash
             and set(binding) == {"schema", "execution_sha", "scope_sha256", "lanes"}
             and binding["schema"] == GUI_SCHEMA and binding["execution_sha"] == execution
             and binding["scope_sha256"] == SCOPE_SHA256 and type(binding["lanes"]) is list
             and len(binding["lanes"]) == len(LANES), "s51_binding_changed")
    plans = []
    for detail, lane in zip(binding["lanes"], LANES, strict=True):
        snapshot = gate.FilePin(**detail)
        _require(Path(snapshot.path) == path.with_name(f"lane-{lane}.json"), "s51_binding_changed")
        record, raw = _canonical_receipt(snapshot.path)
        _require(len(raw) == snapshot.bytes and sha256(raw).hexdigest() == snapshot.sha256, "s51_binding_changed")
        plan = S51DailyLaunchLanePlan.from_record(record)
        _require(plan.lane == lane and plan.group_root == root, "s51_binding_changed")
        plans.append(plan)
    first, second = plans
    _require((first.store_id, first.character_id, first.device_id_hex, first.inventory, first.reference_file)
             == (second.store_id, second.character_id, second.device_id_hex, second.inventory, second.reference_file),
             "s51_binding_changed")
    return tuple(plans)


@dataclass(frozen=True)
class ApprovedS51DailyLaunchPilot:
    """Construct only after the participant authorizes this exact run and candidate."""
    execution_sha: str
    scope_sha256: str
    approved_on: date
    run_id: str
    reference_approved: bool
    retention_confirmed: bool
    local_runtime_accepted: bool
    mocked_daily_launch_passed: bool
    independent_review_passed: bool

    def conditions(self):
        return {name: getattr(self, name) for name in GUI_CONDITIONS}


def _conditions_valid(flags):
    return (type(flags) is dict and set(flags) == set(GUI_CONDITIONS)
            and all(value is True for value in flags.values()))


def _proof_day(proof):
    fields = {"schema", "execution_sha", "scope_sha256", "bundle_sha256", "launch", "deadline", "slot",
              "approved_on", "lane_fingerprints", "conditions"}
    _require(type(proof) is dict and set(proof) == fields and proof["schema"] == GUI_SCHEMA
             and proof["scope_sha256"] == SCOPE_SHA256 and _hex(proof["execution_sha"], 40)
             and _hex(proof["bundle_sha256"], 64) and _hex(proof["slot"], 32)
             and type(proof["launch"]) is int and proof["launch"] in (1, 2)
             and type(proof["deadline"]) in (int, float) and isfinite(proof["deadline"])
             and type(proof["lane_fingerprints"]) is list and len(proof["lane_fingerprints"]) == 1
             and _hex(proof["lane_fingerprints"][0], 64) and _conditions_valid(proof["conditions"]),
             "s51_gui_authority_invalid")
    day = date.fromisoformat(proof["approved_on"])
    _require(day.isoformat() == proof["approved_on"], "s51_gui_authority_invalid")
    return day


def _lane_approval(plan, proof, day):
    flags = proof["conditions"]
    return ApprovedS51DailyLaunchLane(
        proof["execution_sha"], plan.fingerprint, day, flags["local_runtime_accepted"], True, True,
        flags["local_runtime_accepted"], flags["independent_review_passed"],
        real_playback_approved=True, output_device_confirmed=True,
        debug_heap_diagnostics_risk_accepted=plan.disable_debug_heap, scope_sha256=SCOPE_SHA256,
        daily_voice_approved=True, reference_permission_reviewed=flags["reference_approved"],
        retention_confirmed=flags["retention_confirmed"])


def _verify_store(root, scope, plan, result, prior):
    saved = (prior["saved_turns"] if prior is not None else []) + result["saved_turns"]
    conversation = result["conversation_id"]
    _require(_hex(conversation, 32) and result["store_id"] == plan.store_id
             and (prior is None or (prior["store_id"], prior["conversation_id"]) == (plan.store_id, conversation))
             and len({row["turn_id"] for row in saved}) == len({row["generation"] for row in saved}) == len(saved),
             "s51_main_identity_changed")
    chat = root / "chat"
    db = gate.safe_path(chat / "conversations/conversations.sqlite3", exists=True)
    _require(not any(gate.safe_path(str(db) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")),
             "s51_storage_return_unknown")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=.5)) as connection:
        integrity = connection.execute("PRAGMA quick_check").fetchall()
        store = connection.execute("SELECT store_id FROM store_meta").fetchall()
        roles = connection.execute("SELECT character_id, role, main_id FROM normal_conversation_roles").fetchall()
        turns = connection.execute("SELECT conversation_id, turn_id, turn_seq, status, user_text, assistant_text "
                                   "FROM turns ORDER BY turn_seq").fetchall()
    _require(integrity == [("ok",)] and store == [(plan.store_id,)]
             and roles == [(plan.character_id, "MAIN", conversation)], "s51_store_mismatch")
    for phase, witness, row in zip(scope["phases"][:len(saved)], saved, turns, strict=True):
        index = phase["index"]
        projection = _projection(phase)
        cid, turn, seq, status, user, answer = row
        _require(cid == conversation and _hex(turn, 32) and seq == index and status == "SUCCEEDED"
                 and user == phase["user"] and answer == projection.text and _hex(witness["generation"], 32),
                 "s51_turn_mismatch")
        expected = dict(store_id=plan.store_id, scope_sha256=SCOPE_SHA256, index=index, character="A",
                        conversation_id=cid, turn_id=turn, seq=seq, generation=witness["generation"],
                        full_sha256=_digest(answer), speech_sha256=_digest(projection.speech[0]))
        _require(witness == expected and gate.read_bounded(root / "evidence" / f"saved-{index}.json")
                 == canonical(expected) + b"\n", "s51_turn_receipt_mismatch")
    _verify_usage(chat, scope, saved, result["usage_hashes"], prior)
    from app.normal.startup import StartupPreferences

    startup = StartupPreferences(root / STARTUP_FILE)
    _require(not startup.warning and startup.destination == "last_conversation" and startup.last is not None
             and startup.recent is not None and startup.recent.root == str(chat)
             and startup.recent.store_id == plan.store_id and startup.last.character_id == plan.character_id
             and startup.last.conversation_id == conversation, "s51_startup_receipt_mismatch")


def _verify_usage(chat, scope, saved, hashes, prior):
    usage = gate.safe_path(chat / "usage", exists=True)
    names = {row["generation"] + ".json" for row in saved}
    _require(type(hashes) is dict and set(hashes) == names == {path.name for path in usage.iterdir()}
             and (prior is None or all(hashes.get(key) == value for key, value in prior["usage_hashes"].items())),
             "s51_usage_mismatch")
    for phase, turn in zip(scope["phases"][:len(saved)], saved, strict=True):
        generation = turn["generation"]
        name = generation + ".json"
        raw = gate.read_bounded(usage / name)
        record = UsageLedger._parse(raw, generation)
        incoming, outgoing = phase["input_tokens"], phase["output_tokens"]
        _require(hashes[name] == sha256(raw).hexdigest() and record["source"] == "synthetic"
                 and record["state"] == "reported" and record["outcome"] == "SUCCEEDED"
                 and TokenUsage(**record["usage"]) == TokenUsage(incoming, outgoing, incoming + outgoing),
                 "s51_usage_mismatch")


def _verify_native(plan, play, saved, admissions, prior):
    clip, = plan.clips
    evidence = Path(plan.root) / "evidence"
    parent, _ = _canonical_receipt(evidence / f"parent-generate-{clip}.json")
    child, _ = _canonical_receipt(evidence / f"child-generate-{clip}.json")
    prepared_parent, _ = _canonical_receipt(evidence / "parent-prepare_voice.json")
    prepared_child, _ = _canonical_receipt(evidence / "child-prepare_voice.json")
    generation, _ = _canonical_receipt(evidence / f"reference-generate-{clip}.json")
    returned, _ = _canonical_receipt(evidence / "lane-returned.json")
    witnesses = {(kind, index): values for kind, index, values in admissions}
    _require(play["clip"] == clip == saved["index"] and play["generation"] == saved["generation"]
             and play["terminal"] == "completed" and play["source_released"] is True
             and play["output_device_id_hex"] == plan.device_id_hex
             and _hex(play["playback_id"], 32) and _hex(play["wav_sha256"], 64)
             and _hex(play["output_path_sha256"], 64) and type(play["file_bytes"]) is int and play["file_bytes"] >= 44
             and parent == child and parent["saved_sha256"] == _digest(saved)
             and generation["clip"] == clip and generation["frame_sha256"] == parent["frame_sha256"]
             and all(generation[key] == play[key] for key in ("wav_sha256", "output_path_sha256", "file_bytes"))
             and witnesses.get(("native", clip)) == dict(lane_sha256=plan.fingerprint)
             and prepared_parent == prepared_child
             and witnesses.get(("prepare", clip)) == dict(frame_sha256=prepared_parent["frame_sha256"])
             and witnesses.get(("generate", clip)) == dict(frame_sha256=parent["frame_sha256"])
             and witnesses.get(("play", clip)) == dict(playback_id=play["playback_id"], wav_sha256=play["wav_sha256"])
             and returned["schema"] == "puella-s51-native-lane-return-v1"
             and returned["scope_sha256"] == SCOPE_SHA256 and returned["plan"] == plan.fingerprint
             and returned["lane"] == plan.lane and returned["clips"] == [clip]
             and returned["generation_sha256"] == [_digest(generation)], "s51_native_receipt_mismatch")
    if prior is not None:
        old, = prior["playbacks"]
        _require(old["output_path_sha256"] != play["output_path_sha256"] and old["playback_id"] != play["playback_id"],
                 "s51_playback_reused")


def _verify_receipt(root, scope, plan, proof, result, ledger, prior):
    launch = proof["launch"]
    size = 2 if launch == 1 else 1
    shared = ("schema", "slot", "launch", "scope_sha256", "bundle_sha256")
    closed = ("off_at_start", "connection_closed_at_start", "listener_confirmed", "connection_closed", "storage_closed",
              "audio_closed", "player_closed", "native_closed", "generated_wavs_absent")
    _require(canonical({key: result.get(key) for key in shared}) == canonical({key: proof[key] for key in shared})
             and all(result.get(key) is True for key in closed)
             and result["character_id"] == plan.character_id and type(result["fixture_posts"]) is int
             and result["fixture_posts"] == size
             and len(result["saved_turns"]) == size and len(result["playbacks"]) == 1
             and ledger.counts() == COUNTS[launch - 1]
             and all(not any(path.rglob("*.wav")) for path in (root / "workers", root / "chat" / "audio")),
             "s51_closure_unconfirmed")
    listener, _ = _canonical_receipt(root / "evidence" / f"listener-{launch}.json")
    _require(set(listener) == {"confirmed"} and listener["confirmed"] is True, "s51_listener_unconfirmed")
    plan.verify_registered()
    _verify_store(root, scope, plan, result, prior)
    _verify_native(plan, result["playbacks"][0], result["saved_turns"][-1], ledger.admissions(), prior)


def _root(day, run_id):
    return gate.safe_path(ANCHOR / "outputs" / invocation_name(day, run_id))


def _launch_gui(root, proof):
    allowed = ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "COMPUTERNAME", "PROGRAMFILES", "PROGRAMW6432")
    environment = {name: os.environ[name] for name in allowed if name in os.environ}
    with subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).absolute()), "--gui-child", invocation_id(root)],
                          cwd=REPO, env=environment, stdin=subprocess.PIPE,
                          creationflags=subprocess.CREATE_NO_WINDOW) as process:
        try:
            process.communicate(canonical(proof) + b"\n", timeout=max(0, proof["deadline"] - monotonic()))
        except subprocess.TimeoutExpired:
            try:
                gate.write_once(root / "evidence" / f"gui-expired-{proof['launch']}.json",
                                dict(slot=proof["slot"], deadline=proof["deadline"]))
            finally:
                # Keep custody of the GUI until its owners physically return.
                process.wait()
            gate.refused("s51_gui_deadline_exceeded")
        _require(process.returncode == 0, "s51_gui_process_not_returned")


def _child(proof, run_id):
    from functools import partial
    from app.s11.s51_daily_launch_operator import run_gui
    from scripts.s49_free_input_voice_operator import _aw920h_snapshot

    day = _proof_day(proof)
    execution, launch, deadline = proof["execution_sha"], proof["launch"], proof["deadline"]
    _host(execution)
    root = _root(day, run_id)
    scope, _ = _scope()
    _window(scope, day, start=launch == 1)
    _require(CLOSE_RESERVE < deadline - monotonic() <= scope["timing"]["overall_seconds"],
             "s51_gui_authority_invalid")
    privacy = WindowsPrivacy(strict_release=True)
    for path in (root, root / "evidence", root / "plans", _private(root)):
        privacy.check(gate.safe_path(path, exists=True), directory=True)
    evidence = root / "evidence"
    _require(gate.read_bounded(evidence / f"gui-authority-{launch}.json") == canonical(proof) + b"\n",
             "s51_gui_authority_invalid")
    plan = _bundle(root, execution, proof["bundle_sha256"])[launch - 1]
    _require(proof["lane_fingerprints"] == [plan.fingerprint], "s51_gui_authority_invalid")
    ledger = S51DailyLaunchLedger(root, SCOPE_SHA256)
    ledger.admit_gui(launch=launch, deadline=deadline)
    try:
        gate.write_once(evidence / f"gui-started-{launch}.json",
                        dict(slot=proof["slot"], deadline=deadline, pid=os.getpid()))
        sys.addaudithook(_deny_external_io)
        approvals = (_lane_approval(plan, proof, day),)
        native = partial(approved_s51_daily_launch_native, (plan,), approvals, ledger, launch)
        result = run_gui(scope, plan, ledger, launch=launch, native=native, device_reader=_aw920h_snapshot,
                         startup_path=root / STARTUP_FILE, store_id=plan.store_id)
        shared = ("schema", "slot", "launch", "scope_sha256", "bundle_sha256")
        gate.write_once(evidence / f"gui-closed-{launch}.json", dict(result, **{key: proof[key] for key in shared}))
        ledger.finish_launch()
    except BaseException:
        ledger.fail()
        raise


def _supervise(root, scope, plans, approval, binding_hash, deadline, ledger, *, launch_gui=_launch_gui,
               check_device=_device, verify_receipt=_verify_receipt):
    evidence = root / "evidence"
    prior = None
    for launch, plan in enumerate(plans, start=1):
        _window(scope, approval.approved_on, start=launch == 1)
        _require(monotonic() < deadline - CLOSE_RESERVE, "s51_trial_expired")
        check_device(plan.device_id_hex)
        proof = dict(schema=GUI_SCHEMA, execution_sha=approval.execution_sha, scope_sha256=SCOPE_SHA256,
                     bundle_sha256=binding_hash, launch=launch, deadline=deadline, slot=uuid4().hex,
                     approved_on=approval.approved_on.isoformat(), lane_fingerprints=[plan.fingerprint],
                     conditions=approval.conditions())
        ledger.begin_launch(launch, deadline=deadline)
        gate.write_once(evidence / f"gui-authority-{launch}.json", proof)
        ledger.check()
        launch_gui(root, proof)
        _require(monotonic() < deadline, "s51_trial_expired")
        result, raw = _canonical_receipt(evidence / f"gui-closed-{launch}.json")
        verify_receipt(root, scope, plan, proof, result, ledger, prior)
        ledger.verify_finished(launch)
        gate.write_once(evidence / f"gui-returned-{launch}.json",
                        dict(slot=proof["slot"], returncode=0, closure_sha256=sha256(raw).hexdigest()))
        prior = result


def run_approved_s51_daily_launch(approval):
    """Start only after explicit approval of a new dated run and the A copy."""
    _require(type(approval) is ApprovedS51DailyLaunchPilot and approval.scope_sha256 == SCOPE_SHA256
             and type(approval.approved_on) is date and _conditions_valid(approval.conditions()), "s51_not_authorized")
    _host(approval.execution_sha)
    scope, scope_pin = _scope()
    _window(scope, approval.approved_on, start=True)
    root = _root(approval.approved_on, approval.run_id)
    _require(not root.exists() and not gate.safe_path(_private(root)).exists(), "s51_trial_consumed")
    original, device = _source(scope)
    enumerator = _audio_enumeration_app()
    _device(device)
    runtime = _runtime(dict(runtime_basis=RUNTIME_BASIS, output={"device_id_hex": device}), approval.execution_sha)
    _window(scope, approval.approved_on, start=True)
    privacy = WindowsPrivacy(strict_release=True)
    with (privacy.fresh_directory(root), privacy.fresh_directory(root / "evidence"),
          privacy.fresh_directory(root / "plans"), privacy.fresh_directory(root / "workers")):
        ledger = S51DailyLaunchLedger(root, SCOPE_SHA256)
        result = dict(schema=GUI_SCHEMA, scope_sha256=SCOPE_SHA256, execution_sha=approval.execution_sha,
                      approved_on=approval.approved_on.isoformat(), run_id=approval.run_id,
                      real_api_posts=0, actual_credential_reads=0,
                      estimated_api_usd="0", retries=0)
        try:
            binding = _build_plans(root, scope, scope_pin, approval.execution_sha, device, original, privacy,
                                   approval.approved_on, runtime)
            result["bundle_sha256"] = binding
            plans = _bundle(root, approval.execution_sha, binding)
            _host(approval.execution_sha)
            _window(scope, approval.approved_on, start=True)
            deadline = monotonic() + scope["timing"]["overall_seconds"]
            _supervise(root, scope, plans, approval, binding, deadline, ledger)
            result.update(outcome="PASS", attempts=ledger.counts())
        except BaseException as error:
            ledger.fail()
            try:
                counts = ledger.counts()
            except Exception:
                counts = None
            result.update(outcome="UNKNOWN", reason=_error_code(error), attempts=counts,
                          launch_2="NOT_RUN" if not (root / "evidence" / "gui-authority-2.json").exists() else "UNKNOWN")
            gate.write_once(root / "evidence" / "result.json", result)
            raise
        gate.write_once(root / "evidence" / "result.json", result)
    return result


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--gui-child":
        raise SystemExit(2)
    try:
        raw = sys.stdin.buffer.readline(gate.MAX_PLAN + 1)
        proof = gate.decode(raw)
        _require(len(raw) <= gate.MAX_PLAN and raw == canonical(proof) + b"\n", "s51_gui_authority_invalid")
        _child(proof, sys.argv[2])
    except Exception as error:
        print(_error_code(error), file=sys.stderr)
        raise SystemExit(3) from None
