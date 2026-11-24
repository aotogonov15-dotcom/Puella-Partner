"""Bind and supervise the fixed, mock-HTTP S50 Windows voice pilot."""
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, time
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
from app.s11.free_input_voice_gate import FreeInputVoicePlan, reviewed_reference_scope
from app.s11.reference_gate import check_retention
from app.s11.s50_daily_voice_gate import (ApprovedS50DailyVoiceLane, GUI_CONDITIONS, GUI_SCHEMA, INVOCATION,
                                          LANES, REQUIRED_PINS, SCOPE_PATH, SCOPE_SHA256,
                                          S50DailyVoiceDescriptor, S50DailyVoiceLanePlan, reference_character)
from app.s11.s50_daily_voice_ledger import S50DailyVoiceLedger
from app.s11.session_gate import HOST, _read_inventory, _verify_inventory
from app.services.emergency_files import WindowsPrivacy
from scripts.prepare_s29_pcm_comparison import pin, stamp
from scripts.prepare_s38_reference_demo import copy_reference
from scripts.s47_daily_voice_trial import (ANCHOR, JST, _audio_enumeration_app, _deny_external_io,
                                          _error_code, _hex)


BASE = "82f2f0c4e049366d61eca636186c9f73b149e3ed"
BRANCH = "codex/s50-daily-voice-entry"
EXECUTION_TREE = ANCHOR.parent / "worktrees/puella-s50-daily-voice-r2-execution/Puella-Partner"
SCOPE = ANCHOR / SCOPE_PATH
RUN_ROOT = ANCHOR / "outputs" / INVOCATION
PRIVATE = RUN_ROOT.with_name(RUN_ROOT.name + "-inputs")
EVIDENCE = RUN_ROOT / "evidence"
PRIOR = (ANCHOR.parent / "worktrees/puella-s49-free-input-voice-r2-execution/Puella-Partner"
         / "outputs/s49-free-input-voice-r2-once-preparation")
PRIOR_BINDING_SHA256 = "a9e327b712eac054f764043613b4ee6b6835fc6de69d2e57a9a74a3979dfbd79"
COUNTS = (
    dict(gui_launches=1, mock_posts=2, native_launches=1, reference_preparations=1,
         synth_attempts=1, playback_attempts=1),
    dict(gui_launches=2, mock_posts=5, native_launches=3, reference_preparations=3,
         synth_attempts=3, playback_attempts=3),
)


def _require(condition, code):
    if not condition:
        gate.refused(code)


def _scope():
    raw = gate.read_bounded(SCOPE)
    _require(sha256(raw).hexdigest() == SCOPE_SHA256, "s50_scope_changed")
    scope = gate.decode(raw)
    final = dict(COUNTS[1], actual_credential_reads=0, clip_utf8_bytes=240, estimated_api_usd="0",
                 real_api_posts=0, retries=0, speech_clips_per_audio_turn=1)
    _require(scope["schema"] == "puella-s50-daily-voice-pilot-conditions-v1"
             and scope["execution_authority"] is False and scope["product_commit"] == BASE
             and scope["limits"] == final
             and {key: ANCHOR / path for key, path in scope["paths"].items()}
             == dict(run_root=RUN_ROOT, data=RUN_ROOT / "chat", evidence=EVIDENCE), "s50_scope_changed")
    return scope, gate.FilePin(str(SCOPE), len(raw), SCOPE_SHA256)


def _host(execution):
    _require(os.name == "nt" and os.environ.get("COMPUTERNAME") == HOST
             and REPO == gate.safe_path(EXECUTION_TREE, exists=True)
             and Path(sys.executable) == ANCHOR / ".venv/Scripts/python.exe"
             and sys.flags.isolated and sys.dont_write_bytecode and not sys.flags.optimize
             and _hex(execution, 40) and execution != BASE and gate.repository_state() == (execution, True),
             "s50_execution_binding")
    command = ["git", "-C", str(REPO)]
    branch = subprocess.check_output([*command, "branch", "--show-current"]).strip()
    feature = subprocess.check_output([*command, "rev-parse", "refs/heads/" + BRANCH], text=True).strip()
    changed = subprocess.check_output([*command, "diff", "--name-only", BASE, execution,
                                       "--", "app/normal", "app/llm", "app/services"])
    ancestor = subprocess.run([*command, "merge-base", "--is-ancestor", BASE, execution], check=False)
    _require(not branch and feature == execution and not changed and ancestor.returncode == 0,
             "s50_execution_binding")


def _window(scope, *, start=False):
    now = datetime.now(JST)
    _require(now.date().isoformat() == scope["prepared_on_jst"] and (
        not start or now.time() < time.fromisoformat(scope["timing"]["latest_first_start_jst"])),
        "s50_trial_expired")
    return now


def _device(scope):
    from scripts.s49_free_input_voice_operator import _aw920h_snapshot

    actual, available = _aw920h_snapshot()
    expected = scope["output"]["device_id_hex"]
    _require(actual == expected and available.count(expected) == 1, "s50_output_mismatch")


def _runtime(scope, execution):
    basis = scope["runtime_basis"]
    binding, raw = _canonical_receipt(PRIOR / "binding.json")
    _require(sha256(raw).hexdigest() == PRIOR_BINDING_SHA256, "s50_runtime_baseline_unconfirmed")
    previous_pin = gate.FilePin(**binding["plan_file"])
    _require(Path(previous_pin.path) == PRIOR / "trial-plan.json"
             and binding["execution_sha"] == basis["prior_execution_sha"], "s50_runtime_baseline_unconfirmed")
    previous_pin.verify()
    record, _ = _canonical_receipt(previous_pin.path)
    previous = FreeInputVoicePlan.from_record(record)
    _require(previous.fingerprint == binding["plan_sha256"]
             and Path(previous.inventory.path) == PRIOR / "frozen-runtime.json"
             and previous.inventory.sha256 == basis["prior_inventory_sha256"]
             and previous.parent_python == sys.executable
             and previous.device_id_hex == scope["output"]["device_id_hex"], "s50_runtime_baseline_unconfirmed")
    inventory = _read_inventory(previous)
    old_repo = PRIOR.parents[1]
    old_app = old_repo / "app"
    _require(inventory["execution_sha"] == basis["prior_execution_sha"]
             and inventory["roots"].count(str(old_app)) == 1, "s50_runtime_baseline_unconfirmed")
    app = REPO / "app"
    tracked = {REPO / name.decode("utf-8") for name in subprocess.check_output(
        ["git", "-C", str(REPO), "ls-files", "-z", "--", "app"]).split(b"\0") if name}
    _require({path for path in app.rglob("*") if path.is_file()} == tracked, "s50_runtime_app_mismatch")
    rows = [row for row in inventory["files"] if not Path(row["path"]).is_relative_to(old_app)]
    rows.extend(dict(stamp(path), links=1) for path in sorted(tracked))
    return previous, old_repo, dict(inventory, execution_sha=execution,
        files=sorted(rows, key=lambda row: row["path"]),
        roots=[str(app) if path == str(old_app) else path for path in inventory["roots"]])


def _projection(phase):
    return project_reply(canonical(dict(segments=phase["segments"])).decode("utf-8"))


def _lane_plans(scope, scope_pin, previous, old_repo, inventory, reference, rights, character):
    pins = {}
    for item in previous.pins:
        path = Path(item.path)
        if path.is_relative_to(old_repo):
            path = REPO / path.relative_to(old_repo)
            item = pin(path)
        pins[path] = item
    for relative in (*("app/" + name for name in REQUIRED_PINS), "scripts/s50_daily_voice_pilot.py"):
        pins[REPO / relative] = pin(REPO / relative)
    for lane, (_, _, (clip,)) in LANES.items():
        root = RUN_ROOT / "workers" / lane
        spec = replace(previous.launch, work_root=str(root / "runtime"), output_root=str(RUN_ROOT / "chat/audio"))
        speech, = _projection(scope["phases"][clip - 1]).speech
        _require(0 < len(speech.encode("utf-8")) <= scope["limits"]["clip_utf8_bytes"], "s50_fixed_speech")
        yield S50DailyVoiceLanePlan(S50DailyVoiceDescriptor(spec, str(root), tuple(pins.values()), previous.gpu_record),
            scope["output"]["device_id_hex"], previous.gain, disable_debug_heap=previous.disable_debug_heap,
            reference_file=reference, rights_record=rights, inventory=inventory, parent_python=sys.executable,
            scope_file=scope_pin, scope_sha256=SCOPE_SHA256, lane=lane, character=character,
            clip_hashes=(_digest(speech),))


def _artifact(execution):
    return SCOPE.parent / ("execution-" + execution)


def prepare_execution(execution, *, reference_copy_approved):
    """Freeze the exact candidate and approved temporary A copy without starting a GUI or Native worker."""
    _require(reference_copy_approved is True, "s50_copy_not_approved")
    _host(execution)
    scope, scope_pin = _scope()
    _window(scope, start=True)
    artifact = _artifact(execution)
    _require(not any(gate.safe_path(path).exists() for path in (RUN_ROOT, PRIVATE, artifact)), "s50_trial_consumed")
    source_meta = scope["source"]
    reviewed, source, device = reviewed_reference_scope(ANCHOR / source_meta["reviewed_scope"])
    _require(reviewed.sha256 == source_meta["reviewed_scope_sha256"] and source.sha256 == source_meta["sha256"]
             and source.bytes == source_meta["bytes"] and device == scope["output"]["device_id_hex"],
             "s50_reference_a_unconfirmed")
    character = reference_character(scope, ANCHOR)
    previous, old_repo, manifest_record = _runtime(scope, execution)
    check_retention("after_review")
    privacy = WindowsPrivacy(strict_release=True)
    with privacy.fresh_directory(artifact):
        manifest = artifact / "frozen-runtime.json"
        with manifest.open("xb") as stream:
            stream.write(canonical(manifest_record) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        inventory = pin(manifest)
        count = _verify_inventory(SimpleNamespace(inventory=inventory, launch=previous.launch,
                                                  parent_python=sys.executable), execution)
        _window(scope, start=True)
        with privacy.fresh_directory(PRIVATE):
            reference, _ = copy_reference(source, PRIVATE / "reference-a.wav")
            rights = PRIVATE / "reference-a.rights.json"
            gate.write_once(rights, dict(reference_sha256=reference.sha256, permission_confirmed=True,
                                         scope="local S50 only", keep_until="after_review"))
            privacy.check(reference.path, directory=False)
            privacy.check(rights, directory=False)
            records = []
            for plan in _lane_plans(scope, scope_pin, previous, old_repo, inventory, reference, pin(rights), character):
                plan.verify_pins()
                path = artifact / ("lane-" + plan.lane + ".json")
                gate.write_once(path, plan.record())
                records.append(pin(path).record())
            _host(execution)
            binding = artifact / "binding.json"
            gate.write_once(binding, dict(schema=GUI_SCHEMA, execution_sha=execution, scope_sha256=SCOPE_SHA256,
                                          lanes=records, inventory_files=count, execution_authorized=False))
            return pin(binding)


@dataclass(frozen=True)
class ApprovedS50DailyVoicePilot:
    execution_sha: str
    binding_sha256: str
    scope_sha256: str
    approved_on_jst: str
    reference_approved: bool
    retention_confirmed: bool
    local_runtime_accepted: bool
    mocked_recovery_passed: bool
    independent_review_passed: bool

    def conditions(self):
        return {name: getattr(self, name) for name in GUI_CONDITIONS}


def _conditions_valid(value):
    return type(value) is dict and value.keys() == set(GUI_CONDITIONS) and all(flag is True for flag in value.values())


def _bundle(execution, binding_hash):
    path = _artifact(execution) / "binding.json"
    record, raw = _canonical_receipt(path)
    _require(sha256(raw).hexdigest() == binding_hash and set(record) == {
        "schema", "execution_sha", "scope_sha256", "lanes", "inventory_files", "execution_authorized"}
        and record["schema"] == GUI_SCHEMA and record["execution_sha"] == execution
        and record["scope_sha256"] == SCOPE_SHA256 and record["execution_authorized"] is False
        and type(record["inventory_files"]) is int and record["inventory_files"] > 0, "s50_binding_changed")
    plans = []
    for details, lane in zip(record["lanes"], LANES, strict=True):
        receipt = gate.FilePin(**details)
        _require(Path(receipt.path) == path.with_name("lane-" + lane + ".json"), "s50_binding_changed")
        record, raw = _canonical_receipt(receipt.path)
        _require(len(raw) == receipt.bytes and sha256(raw).hexdigest() == receipt.sha256, "s50_binding_changed")
        plan = S50DailyVoiceLanePlan.from_record(record)
        _require(plan.lane == lane, "s50_binding_changed")
        plans.append(plan)
    return tuple(plans)


def _launch_approvals(plans, proof, approved_on):
    flags = proof["conditions"]
    return tuple(ApprovedS50DailyVoiceLane(
        proof["execution_sha"], plan.fingerprint, approved_on, flags["local_runtime_accepted"], True, True,
        flags["local_runtime_accepted"], flags["independent_review_passed"],
        real_playback_approved=True, output_device_confirmed=True,
        debug_heap_diagnostics_risk_accepted=plan.disable_debug_heap,
        scope_sha256=SCOPE_SHA256, daily_voice_approved=True,
        reference_permission_reviewed=flags["reference_approved"], retention_confirmed=flags["retention_confirmed"])
        for plan in plans)


def _proof_valid(proof):
    if type(proof) is not dict or set(proof) != {"schema", "execution_sha", "scope_sha256", "bundle_sha256",
            "launch", "deadline", "slot", "approved_on", "lane_fingerprints", "conditions"}:
        return False
    launch, deadline = proof["launch"], proof["deadline"]
    fingerprints = proof["lane_fingerprints"]
    return (proof["schema"] == GUI_SCHEMA and proof["scope_sha256"] == SCOPE_SHA256
            and type(launch) is int and launch in (1, 2) and type(deadline) in (float, int) and isfinite(deadline)
            and _hex(proof["execution_sha"], 40) and _hex(proof["slot"], 32)
            and _hex(proof["bundle_sha256"], 64) and _conditions_valid(proof["conditions"])
            and type(fingerprints) is list and len(fingerprints) == launch
            and all(_hex(value, 64) for value in fingerprints) and len(set(fingerprints)) == launch)


def _verify_store(scope, character, receipt, prior):
    chat = RUN_ROOT / "chat"
    saved = (prior["saved_turns"] if prior is not None else []) + receipt["saved_turns"]
    conversation = receipt["conversation_id"]
    _require(_hex(conversation, 32) and _hex(receipt["store_id"], 32)
             and (prior is None or (prior["conversation_id"], prior["store_id"]) == (conversation, receipt["store_id"]))
             and len({row["turn_id"] for row in saved}) == len({row["generation"] for row in saved}) == len(saved),
             "s50_reopen_identity_unknown")
    db = gate.safe_path(chat / "conversations/conversations.sqlite3", exists=True)
    _require(not any(gate.safe_path(str(db) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")),
             "s50_storage_return_unknown")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=.5)) as connection:
        integrity = connection.execute("PRAGMA quick_check").fetchall()
        store = connection.execute("SELECT store_id FROM store_meta").fetchall()
        turns = connection.execute("SELECT conversation_id, turn_id, turn_seq, status, user_text, assistant_text "
                                   "FROM turns ORDER BY turn_seq").fetchall()
        roles = connection.execute("SELECT character_id, role, main_id FROM normal_conversation_roles").fetchall()
    _require(integrity == [("ok",)] and store == [(receipt["store_id"],)]
             and roles == [(character, "MAIN", conversation)], "s50_sqlite_evidence_mismatch")
    for phase, saved_row, (cid, turn, seq, status, user, answer) in zip(scope["phases"][:len(saved)], saved, turns,
                                                                    strict=True):
        index = phase["index"]
        projection = _projection(phase)
        _require(cid == conversation == saved_row["conversation_id"] and saved_row["character"] == "A"
                 and _hex(turn, 32) and _hex(saved_row["generation"], 32)
                 and saved_row["scope_sha256"] == SCOPE_SHA256 and saved_row["turn_id"] == turn
                 and saved_row["index"] == saved_row["seq"] == seq == index and status == "SUCCEEDED"
                 and user == phase["user"] and answer == projection.text and saved_row["full_sha256"] == _digest(answer)
                 and saved_row["speech_sha256"] == _digest(projection.speech[0])
                 and gate.read_bounded(EVIDENCE / f"saved-{index}.json") == canonical(saved_row) + b"\n",
                 "s50_sqlite_evidence_mismatch")
    _verify_usage(chat, scope, saved, receipt, prior)


def _verify_usage(chat, scope, saved, receipt, prior):
    usage = gate.safe_path(chat / "usage", exists=True)
    names = {row["generation"] + ".json" for row in saved}
    hashes = receipt["usage_hashes"]
    _require(type(hashes) is dict and set(hashes) == names == {path.name for path in usage.iterdir()}
             and (prior is None or all(hashes.get(key) == value for key, value in prior["usage_hashes"].items())),
             "s50_usage_reopen_mismatch")
    for phase, turn in zip(scope["phases"][:len(saved)], saved, strict=True):
        name = turn["generation"] + ".json"
        raw = gate.read_bounded(usage / name)
        record = UsageLedger._parse(raw, turn["generation"])
        incoming, outgoing = phase["input_tokens"], phase["output_tokens"]
        expected = TokenUsage(incoming, outgoing, incoming + outgoing)
        # Normal OpenAI-mode receipts track fixture-reported usage the same way as live usage.
        _require(hashes[name] == sha256(raw).hexdigest() and record["source"] == "provider"
                 and record["state"] == "reported" and record["outcome"] == "SUCCEEDED"
                 and TokenUsage(**record["usage"]) == expected, "s50_usage_reopen_mismatch")


def _verify_native(plans, receipt, admissions, prior):
    saved = {row["index"]: row for row in receipt["saved_turns"]}
    plays = receipt["playbacks"]
    all_plays = (prior["playbacks"] if prior is not None else []) + plays
    _require(all(len({row[key] for row in all_plays}) == len(all_plays)
                 for key in ("output_path_sha256", "playback_id")), "s50_playback_reused")
    witnesses = {(kind, clip): data for kind, clip, data in admissions}
    terminals = {2: ("cancelled",), 3: ("cancelled", "failed"), 5: ("completed",)}
    for plan, play in zip(plans, plays, strict=True):
        clip, = plan.clips
        evidence = Path(plan.root) / "evidence"
        parent, _ = _canonical_receipt(evidence / f"parent-generate-{clip}.json")
        child, _ = _canonical_receipt(evidence / f"child-generate-{clip}.json")
        prepared_parent, _ = _canonical_receipt(evidence / "parent-prepare_voice.json")
        prepared_child, _ = _canonical_receipt(evidence / "child-prepare_voice.json")
        generation, _ = _canonical_receipt(evidence / f"reference-generate-{clip}.json")
        returned, _ = _canonical_receipt(evidence / "lane-returned.json")
        _require(play["clip"] == clip and play["generation"] == saved[clip]["generation"]
                 and play["terminal"] in terminals[clip] and play["source_released"] is True
                 and _hex(play["playback_id"], 32) and _hex(play["wav_sha256"], 64)
                 and _hex(play["output_path_sha256"], 64) and type(play["file_bytes"]) is int
                 and play["file_bytes"] >= 44 and parent == child and parent["saved_sha256"] == _digest(saved[clip])
                 and generation["clip"] == clip and generation["frame_sha256"] == parent["frame_sha256"]
                 and all(generation[key] == play[key] for key in ("wav_sha256", "output_path_sha256", "file_bytes"))
                 and witnesses.get(("native", clip)) == dict(lane_sha256=plan.fingerprint)
                 and prepared_parent == prepared_child
                 and witnesses.get(("prepare", clip)) == dict(frame_sha256=prepared_parent["frame_sha256"])
                 and witnesses.get(("generate", clip)) == dict(frame_sha256=parent["frame_sha256"])
                 and witnesses.get(("play", clip)) == dict(playback_id=play["playback_id"], wav_sha256=play["wav_sha256"])
                 and returned["schema"] == "puella-s50-native-lane-return-v1"
                 and returned["scope_sha256"] == SCOPE_SHA256 and returned["plan"] == plan.fingerprint
                 and returned["lane"] == plan.lane and returned["clips"] == [clip]
                 and returned["generation_sha256"] == [_digest(generation)], "s50_native_evidence_mismatch")


def _verify_recovery(scope, launch, receipt):
    from app.s11.output_recovery_operator import DISCONNECT_CONFIRM_SECONDS, _PROGRESS_MAX_AGE
    from app.s11.s50_daily_voice_operator import verified_audio_stop

    playing = receipt["playbacks"][0]
    if launch == 1:
        _require(verified_audio_stop(receipt["audio_stop_click"], receipt["audio_stop_request"],
                                     receipt["audio_stop_terminal"], playing), "s50_audio_stop_unconfirmed")
        return
    stopped = receipt["disconnect"]
    processed, duration, age = (stopped[key] for key in ("pcm_processed_us", "pcm_duration_us", "progress_age_us"))
    _require(type(stopped["clip"]) is int and stopped["clip"] == playing["clip"] == launch + 1
             and stopped["playback_id"] == playing["playback_id"]
             and all(type(value) is int for value in (processed, duration, age))
             and 0 < processed and 0 <= age <= int(_PROGRESS_MAX_AGE * 1_000_000) and processed + age < duration,
             "s50_active_playback_unconfirmed")
    delay = stopped["confirmation_delay_us"]
    quiet = receipt["reconnect_off"]
    expected_device = sha256(bytes.fromhex(scope["output"]["device_id_hex"])).hexdigest()
    _require(stopped["endpoint_absent"] is True and stopped["alternate_default"] is True
             and stopped["observation_order"] in ("endpoint_first", "terminal_first")
             and type(delay) is int and 0 <= delay < DISCONNECT_CONFIRM_SECONDS * 1_000_000
             and receipt["disconnected_save"] == dict(step=4, endpoint_absent_from_acceptance_to_commit=True,
                                                      synth_attempts=2, playback_attempts=2)
             and quiet["device_id_sha256"] == expected_device and type(quiet["elapsed_us"]) is int
             and quiet["elapsed_us"] >= scope["output"]["return_stability_seconds"] * 1_000_000
             and quiet["playbacks_at_start"] == quiet["playbacks_at_end"] == 2
             and all(quiet.get(key) is True for key in ("old_wav_absent", "old_source_released", "old_player_closed",
                                                       "old_worker_returned")), "s50_recovery_evidence_mismatch")


def _verify_receipt(scope, proof, plans, receipt, ledger, prior):
    launch = proof["launch"]
    flags = ("off_at_start", "connection_closed_at_start", "connection_closed", "storage_closed", "audio_closed",
             "player_closed", "native_closed", "generated_wavs_absent", "listener_confirmed")
    _require(type(receipt["launch"]) is int and receipt["launch"] == launch
             and receipt["schema"] == GUI_SCHEMA and receipt["scope_sha256"] == SCOPE_SHA256
             and receipt["bundle_sha256"] == proof["bundle_sha256"] and receipt["slot"] == proof["slot"]
             and all(receipt.get(flag) is True for flag in flags) and receipt["fixture_posts"] == launch + 1
             and ledger.counts() == COUNTS[launch - 1]
             and [row["index"] for row in receipt["saved_turns"]] == ([1, 2] if launch == 1 else [3, 4, 5]),
             "s50_gui_return_unknown")
    _require(gate.read_bounded(EVIDENCE / f"listener-{launch}.json") == canonical(dict(confirmed=True)) + b"\n",
             "s50_listener_unconfirmed")
    stop_records = ("audio_stop_click", "audio_stop_request", "audio_stop_terminal")
    for name in (stop_records if launch == 1 else ("disconnect", "disconnected_save", "reconnect_off")):
        row = receipt[name]
        _require(type(row) is dict and row and gate.read_bounded(EVIDENCE / (name.replace("_", "-") + ".json"))
                 == canonical(row) + b"\n", "s50_recovery_evidence_mismatch")
    roots = (RUN_ROOT / "chat/audio", RUN_ROOT / "workers")
    _require(not any(any(gate.safe_path(root, exists=True).rglob("*.wav")) for root in roots),
             "s50_generated_wavs_present")
    _verify_native(plans, receipt, ledger.admissions(), prior)
    _verify_recovery(scope, launch, receipt)
    _verify_store(scope, plans[0].character_id, receipt, prior)


def _launch_gui(proof):
    allowed = ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "COMPUTERNAME", "PROGRAMFILES", "PROGRAMW6432")
    environment = {name: os.environ[name] for name in allowed if name in os.environ}
    with subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).absolute()), "--gui-child"],
                          cwd=REPO, env=environment, stdin=subprocess.PIPE,
                          creationflags=subprocess.CREATE_NO_WINDOW) as process:
        try:
            process.communicate(canonical(proof) + b"\n", timeout=max(0, proof["deadline"] - monotonic()))
        except subprocess.TimeoutExpired:
            # Preserve the process and its owners until they physically return.
            try:
                gate.write_once(EVIDENCE / f"gui-expired-{proof['launch']}.json",
                                dict(slot=proof["slot"], deadline=proof["deadline"]))
            finally:
                process.wait()
            gate.refused("s50_gui_deadline_exceeded")
        _require(process.returncode == 0, "s50_gui_process_not_returned")


def _launch_plans(plans, launch):
    return tuple(plan for plan in plans if plan.launch_number == launch)


def _closure_record(receipt, proof):
    return dict(receipt, launch=proof["launch"], schema=GUI_SCHEMA, bundle_sha256=proof["bundle_sha256"],
                scope_sha256=proof["scope_sha256"], slot=proof["slot"])


def _child(proof):
    from PySide6.QtWidgets import QApplication
    from app.s11.s50_daily_voice_operator import run_s50_daily_voice_gui

    _require(_proof_valid(proof), "s50_gui_authority_invalid")
    execution, launch, deadline = proof["execution_sha"], proof["launch"], proof["deadline"]
    _host(execution)
    scope, _ = _scope()
    now = _window(scope, start=launch == 1)
    _require(proof["approved_on"] == now.date().isoformat() and 120 < deadline - monotonic() <= 1200,
             "s50_gui_authority_invalid")
    privacy = WindowsPrivacy(strict_release=True)
    for path in (RUN_ROOT, EVIDENCE, PRIVATE):
        privacy.check(gate.safe_path(path, exists=True), directory=True)
    _require(gate.read_bounded(EVIDENCE / f"gui-authority-{launch}.json") == canonical(proof) + b"\n",
             "s50_gui_authority_invalid")
    plans = _launch_plans(_bundle(execution, proof["bundle_sha256"]), launch)
    _require(proof["lane_fingerprints"] == [plan.fingerprint for plan in plans], "s50_gui_authority_invalid")
    ledger = S50DailyVoiceLedger(RUN_ROOT, SCOPE_SHA256)
    ledger.admit_gui(launch=launch, deadline=deadline)
    try:
        gate.write_once(EVIDENCE / f"gui-started-{launch}.json",
                        dict(slot=proof["slot"], deadline=deadline, pid=os.getpid()))
        if launch == 2:
            prior, raw = _canonical_receipt(EVIDENCE / "gui-closed-1.json")
            returned, _ = _canonical_receipt(EVIDENCE / "gui-returned-1.json")
            _require(returned == dict(slot=prior["slot"], returncode=0, closure_sha256=sha256(raw).hexdigest()),
                     "s50_first_gui_not_returned")
            _verify_store(scope, plans[0].character_id, prior, None)
        app = QApplication(["Puella Partner"])
        _device(scope)
        sys.addaudithook(_deny_external_io)
        receipt = run_s50_daily_voice_gui(scope, plans, _launch_approvals(plans, proof, now.date()), ledger,
                                          launch=launch, scope_sha256=SCOPE_SHA256)
        gate.write_once(EVIDENCE / f"gui-closed-{launch}.json", _closure_record(receipt, proof))
        ledger.finish_launch()
    except BaseException:
        ledger.fail()
        raise


def _supervise(scope, plans, approval, deadline, ledger, *, launch_gui=_launch_gui, check_device=_device):
    prior = None
    for launch in (1, 2):
        _window(scope, start=launch == 1)
        _require(monotonic() < deadline - 120, "s50_trial_expired")
        check_device(scope)
        phase_plans = _launch_plans(plans, launch)
        proof = dict(schema=GUI_SCHEMA, execution_sha=approval.execution_sha, scope_sha256=SCOPE_SHA256,
                     bundle_sha256=approval.binding_sha256, launch=launch, deadline=deadline,
                     slot=uuid4().hex, approved_on=approval.approved_on_jst,
                     lane_fingerprints=[plan.fingerprint for plan in phase_plans], conditions=approval.conditions())
        ledger.begin_launch(launch, deadline=deadline)
        gate.write_once(EVIDENCE / f"gui-authority-{launch}.json", proof)
        ledger.check()
        launch_gui(proof)
        _require(monotonic() < deadline, "s50_trial_expired")
        path = EVIDENCE / f"gui-closed-{launch}.json"
        receipt, raw = _canonical_receipt(path)
        _verify_receipt(scope, proof, phase_plans, receipt, ledger, prior)
        ledger.verify_finished(launch)
        gate.write_once(EVIDENCE / f"gui-returned-{launch}.json",
                        dict(slot=proof["slot"], returncode=0, closure_sha256=sha256(raw).hexdigest()))
        prior = receipt


def run_approved_s50_daily_voice(approval):
    """Run only the one-off product candidate after separate explicit approval."""
    _require(type(approval) is ApprovedS50DailyVoicePilot and _hex(approval.binding_sha256, 64)
             and approval.scope_sha256 == SCOPE_SHA256 and _conditions_valid(approval.conditions()),
             "s50_trial_not_authorized")
    _host(approval.execution_sha)
    scope, _ = _scope()
    _require(approval.approved_on_jst == _window(scope, start=True).date().isoformat(), "s50_trial_not_authorized")
    _require(not gate.safe_path(RUN_ROOT).exists(), "s50_trial_consumed")
    enumerator = _audio_enumeration_app()
    _device(scope)
    plans = _bundle(approval.execution_sha, approval.binding_sha256)
    privacy = WindowsPrivacy(strict_release=True)
    privacy.check(PRIVATE, directory=True)
    _verify_inventory(plans[0], approval.execution_sha)
    for plan in plans:
        plan.verify_pins()
    _window(scope, start=True)
    deadline = monotonic() + scope["timing"]["overall_seconds"]
    with (privacy.fresh_directory(RUN_ROOT), privacy.fresh_directory(EVIDENCE),
          privacy.fresh_directory(RUN_ROOT / "workers")):
        ledger = S50DailyVoiceLedger(RUN_ROOT, SCOPE_SHA256)
        summary = dict(schema=GUI_SCHEMA, scope_sha256=SCOPE_SHA256, execution_sha=approval.execution_sha,
                       bundle_sha256=approval.binding_sha256, real_api_posts=0, actual_credential_reads=0,
                       retries=0, estimated_api_usd="0")
        try:
            _supervise(scope, plans, approval, deadline, ledger)
            summary.update(outcome="PASS", attempts=ledger.counts(), participant_assessment="PASS")
        except Exception as error:
            ledger.fail()
            try:
                counts = ledger.counts()
            except Exception:
                counts = None
            gate.write_once(EVIDENCE / "result.json", dict(summary, outcome="UNKNOWN", reason=_error_code(error),
                                                           attempts=counts))
            raise
        gate.write_once(EVIDENCE / "result.json", summary)
    return summary


if __name__ == "__main__":
    if sys.argv[1:] != ["--gui-child"]:
        raise SystemExit(2)
    try:
        raw = sys.stdin.buffer.readline(gate.MAX_PLAN + 1)
        proof = gate.decode(raw)
        _require(len(raw) <= gate.MAX_PLAN and raw == canonical(proof) + b"\n", "s50_gui_authority_invalid")
        _child(proof)
    except Exception as error:
        print(_error_code(error), file=sys.stderr)
        raise SystemExit(3) from None
