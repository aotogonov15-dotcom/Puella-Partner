"""Prepare the fixed S47 pilot and supervise its two explicitly approved GUI launches."""

from dataclasses import dataclass, replace
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import os
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic
from uuid import uuid4


REPO = Path(__file__).absolute().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(REPO))

from app.normal.irodori_launch import canonical
from app.s11 import gate
from app.s11.gui_operator import _qt_device_snapshot
from app.s11.reference_gate import check_retention
from app.s11.session_gate import HOST, _read_inventory, _verify_inventory
from app.services.emergency_files import WindowsPrivacy
from scripts.prepare_s29_pcm_comparison import pin, stamp
from scripts.prepare_s38_reference_demo import copy_reference


def _anchor():
    actual = subprocess.check_output(["git", "-C", str(REPO), "rev-parse", "--path-format=absolute",
                                      "--git-common-dir"], text=True).strip()
    return Path(actual).parent


ANCHOR = _anchor()
PREPARATION = ANCHOR / "outputs/s47-daily-voice-pilot-preparation"
SCOPE = PREPARATION / "s47-fixed-plan-20261124-user-volume.json"
SCOPE_SHA256 = "717734d81eea90efe223cb6337b2d8a64ae04cd8cd401bf06615a95eda1dbbb7"
PRIOR = ANCHOR.parent / "worktrees/puella-s46-llm-registered-voice-r4/Puella-Partner"
PRIOR_PLAN = "000f87da80897995bf425f827bebe6fb563091fa73399566f4d53d16cefa56d5"
PRIOR_INVENTORY = "0601bb8477815545495d7bd7d002830dbee7151d8bc7c3dd4c667a07e2d7fe43"
RUN_ROOT = ANCHOR / "outputs/s47-daily-voice-pilot-20261124-once"
JST = timezone(timedelta(hours=9))
LANES = (("1-A", "A", (1, 2)), ("1-B", "B", (3,)), ("2-A", "A", (4,)))
REQUIRED_FILES = ("app/s11/daily_voice_gate.py", "app/s11/daily_voice_ledger.py",
                  "app/s11/daily_voice_operator.py", "scripts/s47_daily_voice_trial.py")
SCHEMA = "puella-s47-execution-v1"


def _require(condition, code):
    if not condition:
        gate.refused(code)


def _binding(scope):
    return Path(scope["run_root"]) / "evidence"


def _scope():
    scope_pin = pin(SCOPE)
    _require(scope_pin.sha256 == SCOPE_SHA256, "s47_scope_changed")
    scope = gate.decode(gate.read_bounded(SCOPE))
    _require(scope["schema"] == "puella-s47-pilot-fixed-scope-v1"
             and scope["execution_authority"] is False
             and Path(scope["run_root"]) == RUN_ROOT
             and Path(scope["chat_path"]) == RUN_ROOT / "chat"
             and Path(scope["evidence_path"]) == RUN_ROOT / "evidence"
             and scope["output"]["listening_volume_control"] == "participant"
             and scope["limits"] == dict(mock_posts=[4, 1], generate=[3, 1], playback_starts=[3, 1],
                                          total_generate=4, total_playback_starts=4,
                                          real_posts=0, credential_reads=0, retries=0, usd=0), "s47_scope_refused")
    return scope, scope_pin


def _host(execution):
    _require(os.name == "nt" and os.environ.get("COMPUTERNAME") == HOST
             and Path(sys.executable) == ANCHOR / ".venv/Scripts/python.exe"
             and sys.flags.isolated and sys.dont_write_bytecode and not sys.flags.optimize
             and gate.repository_state() == (execution, True), "s47_execution_binding")


def _window(scope, *, start=False):
    now = datetime.now(JST)
    latest = datetime.fromisoformat(scope["deadline"]["latest_first_launch" if start else "latest_close"])
    _require(now < latest, "s47_trial_expired")
    return now


def _device(scope):
    device_id = scope["output"]["device_id_hex"]
    actual, devices = _qt_device_snapshot()
    _require(actual == device_id and devices.count(device_id) == 1, "s47_output_mismatch")


def _audio_enumeration_app():
    from PySide6.QtCore import QCoreApplication

    return QCoreApplication.instance() or QCoreApplication([])


def _prior_runtime():
    from app.s11.paid_voice_gate import PaidVoicePlan

    baseline = PaidVoicePlan.from_record(gate.decode(gate.read_bounded(
        PRIOR / "outputs/s46-llm-registered-voice-preparation/trial-plan.json")))
    _require(baseline.fingerprint == PRIOR_PLAN and baseline.inventory.sha256 == PRIOR_INVENTORY,
             "s47_runtime_baseline_unconfirmed")
    inventory = _read_inventory(baseline)
    _require(inventory["execution_sha"] == "fb5bcfa87865748ea5aaad0e50642dc2a4f059dc",
             "s47_runtime_baseline_unconfirmed")
    return baseline, inventory


def _inventory(prior, execution):
    old_app = PRIOR / "app"
    app = REPO / "app"
    files = subprocess.check_output(["git", "-C", str(REPO), "ls-files", "-z", "--", "app"])
    tracked = {REPO / entry.decode("utf-8") for entry in files.split(b"\0") if entry}
    _require(str(old_app) in prior["roots"] and {p for p in app.rglob("*") if p.is_file()} == tracked,
             "s47_inventory_app_mismatch")
    rows = [row for row in prior["files"] if not Path(row["path"]).is_relative_to(old_app)]
    rows.extend(dict(stamp(path), links=1) for path in sorted(tracked))
    return dict(prior, execution_sha=execution, files=sorted(rows, key=lambda row: row["path"]),
                roots=[str(app) if path == str(old_app) else path for path in prior["roots"]])


def _source_asset(row):
    return gate.FilePin(path=row["path"], bytes=row["bytes"], sha256=row["sha256"])


def _lane_plans(scope, scope_pin, baseline, inventory, voices):
    from app.s11.daily_voice_gate import DailyVoiceDescriptor, DailyVoiceLanePlan, REQUIRED_PINS

    files = {Path(item.path): item for item in baseline.pins if not Path(item.path).is_relative_to(PRIOR)}
    for item in baseline.pins:
        path = Path(item.path)
        if path.is_relative_to(PRIOR / "app"):
            target = REPO / path.relative_to(PRIOR)
            files[target] = pin(target)
    for relative in (*REQUIRED_FILES, *("app/" + name for name in REQUIRED_PINS)):
        target = REPO / relative
        if target not in files:
            files[target] = pin(target)
    for lane, speaker, clips in LANES:
        root = RUN_ROOT / "workers" / lane
        launch = replace(baseline.launch, work_root=str(root / "runtime"),
                         output_root=str(RUN_ROOT / "chat/audio"))
        voice, rights = voices[speaker]
        character = scope["references"][speaker]["character_id"]
        speech = tuple(next(row["text"] for row in scope["mock_turns"][clip]["segments"]
                            if row["kind"] == "speech") for clip in clips)
        yield DailyVoiceLanePlan(
            DailyVoiceDescriptor(launch, str(root), tuple(files.values()), baseline.gpu_record),
            scope["output"]["device_id_hex"], scope["output"]["gain"], disable_debug_heap=baseline.disable_debug_heap,
            reference_file=voice, rights_record=rights, inventory=inventory, parent_python=str(Path(sys.executable)),
            scope_file=scope_pin, scope_sha256=scope_pin.sha256, lane=lane, character=character,
            clip_hashes=tuple(sha256(canonical(text)).hexdigest() for text in speech))


def prepare_execution(execution):
    """Freeze only the approved input copies, runtime and code. Does not arm a trial."""
    from types import SimpleNamespace
    from app.s11.daily_voice_gate import DailyVoiceLanePlan

    _host(execution)
    keep_until = "after_review"
    check_retention(keep_until)
    scope, scope_pin = _scope()
    _require(scope["copies"]["keep_until"] == "trial_and_participant_review_complete", "s47_retention_mismatch")
    _window(scope, start=True)
    enumeration_app = _audio_enumeration_app()  # Keep it alive while querying the device.
    _device(scope)
    baseline, old_inventory = _prior_runtime()
    _require(baseline.device_id_hex == scope["output"]["device_id_hex"] and baseline.parent_python == sys.executable,
             "s47_runtime_baseline_unconfirmed")
    artifact = PREPARATION / ("execution-" + execution)
    private = RUN_ROOT.with_name(RUN_ROOT.name + "-inputs")
    _require(not any(gate.safe_path(path).exists() for path in (RUN_ROOT, private, artifact)),
             "s47_trial_consumed")
    manifest_bytes = canonical(_inventory(old_inventory, execution)) + b"\n"
    privacy = WindowsPrivacy(strict_release=True)
    with privacy.fresh_directory(artifact) as preparation:
        manifest = preparation / "frozen-runtime.json"
        with manifest.open("xb") as stream:
            stream.write(manifest_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        inventory = pin(manifest)
        count = _verify_inventory(SimpleNamespace(inventory=inventory, launch=baseline.launch,
                                                  parent_python=sys.executable), execution)
        with privacy.fresh_directory(private) as inputs:
            private_copies = {}
            for speaker, source in scope["references"].items():
                character = source["character_id"]
                voice, _ = copy_reference(_source_asset(source), inputs / (character + ".wav"))
                rights = inputs / (character + ".rights.json")
                gate.write_once(rights, dict(reference_sha256=voice.sha256, permission_confirmed=True,
                    scope=DailyVoiceLanePlan.reference_scope, keep_until=keep_until))
                privacy.check(voice.path, directory=False)
                privacy.check(rights, directory=False)
                private_copies[speaker] = (voice, pin(rights))
            plans = tuple(_lane_plans(scope, scope_pin, baseline, inventory, private_copies))
            bound_lanes = []
            for plan in plans:
                plan.verify_pins()
                lane_file = preparation / f"lane-{plan.lane}.json"
                gate.write_once(lane_file, plan.record())
                bound_lanes.append(pin(lane_file).record())
            _host(execution)
            path = preparation / "binding.json"
            gate.write_once(path, dict(schema=SCHEMA, execution_sha=execution, scope_sha256=scope_pin.sha256,
                                       lanes=bound_lanes, inventory_files=count))
            return pin(path)


@dataclass(frozen=True)
class ApprovedDailyVoicePilot:
    execution_sha: str
    binding_sha256: str
    scope_sha256: str
    mocked_restart_passed: bool
    independent_review_passed: bool
    reference_approved: bool
    retention_confirmed: bool
    local_runtime_accepted: bool

    def conditions(self):
        return {field: getattr(self, field) for field in ("mocked_restart_passed", "independent_review_passed",
                "reference_approved", "retention_confirmed", "local_runtime_accepted")}


def _conditions_valid(value):
    return (type(value) is dict and set(value) == {"mocked_restart_passed", "independent_review_passed",
            "reference_approved", "retention_confirmed", "local_runtime_accepted"}
            and all(flag is True for flag in value.values()))


def _bundle(execution, binding_sha):
    from app.s11.daily_voice_gate import DailyVoiceLanePlan

    file = PREPARATION / ("execution-" + execution) / "binding.json"
    _require(pin(file).sha256 == binding_sha, "s47_bundle_changed")
    data = gate.decode(gate.read_bounded(file))
    _require(data["schema"] == SCHEMA and data["execution_sha"] == execution
             and data["scope_sha256"] == SCOPE_SHA256, "s47_bundle_changed")
    _require(len(data["lanes"]) == len(LANES), "s47_bundle_changed")
    plans = []
    for item, (lane, _, _) in zip(data["lanes"], LANES, strict=True):
        lane_pin = gate.FilePin(**item)
        _require(Path(lane_pin.path) == file.with_name(f"lane-{lane}.json"), "s47_bundle_changed")
        lane_raw = gate.read_bounded(lane_pin.path)
        _require(len(lane_raw) == lane_pin.bytes and sha256(lane_raw).hexdigest() == lane_pin.sha256,
                 "s47_bundle_changed")
        plan = DailyVoiceLanePlan.from_record(gate.decode(lane_raw))
        _require(plan.lane == lane, "s47_bundle_changed")
        plans.append(plan)
    return tuple(plans)


def _launch_approval(plans, proof, date):
    from app.s11.daily_voice_gate import ApprovedDailyVoiceLane

    flags = proof["conditions"]
    return tuple(ApprovedDailyVoiceLane(
        proof["execution_sha"], plan.fingerprint, date, flags["local_runtime_accepted"], True, True,
        flags["local_runtime_accepted"], flags["independent_review_passed"],
        real_playback_approved=True, output_device_confirmed=True,
        debug_heap_diagnostics_risk_accepted=plan.disable_debug_heap,
        scope_sha256=SCOPE_SHA256, daily_voice_approved=True,
        reference_permission_reviewed=flags["reference_approved"],
        retention_confirmed=flags["retention_confirmed"]) for plan in plans)


def _verify_gui_receipt(scope, launch, proof, receipt):
    expected_clips = [1, 2, 3] if launch == 1 else [4]
    expected_turns = [0, 1, 2, 3] if launch == 1 else [4]
    required = ("storage_closed", "audio_closed", "player_closed", "native_closed", "generated_wavs_absent",
                "off_at_start")
    _require(receipt["schema"] == SCHEMA and receipt["scope_sha256"] == SCOPE_SHA256
             and receipt["bundle_sha256"] == proof["bundle_sha256"] and receipt["slot"] == proof["slot"]
             and receipt["launch"] == launch and all(receipt.get(key) is True for key in required)
             and receipt["fixture_posts"] == scope["limits"]["mock_posts"][launch - 1]
             and [item["clip"] for item in receipt["playbacks"]] == expected_clips
             and [item["index"] for item in receipt["saved_turns"]] == expected_turns, "s47_gui_close_unknown")
    conversations = receipt["conversations"]
    _require(set(conversations) == {"A", "B"} and len(set(conversations.values())) == 2
             and _hex(receipt["store_id"], 32) and all(_hex(value, 32) for value in conversations.values()),
             "s47_gui_close_unknown")
    for saved in receipt["saved_turns"]:
        turn = scope["mock_turns"][saved["index"]]
        speaker = turn["character"]
        speech = next(row["text"] for row in turn["segments"] if row["kind"] == "speech")
        _require(saved["character"] == speaker and saved["conversation_id"] == conversations[speaker]
                 and _hex(saved["turn_id"], 32) and _hex(saved["generation"], 32)
                 and saved["full_sha256"] == sha256(canonical(turn["full"])).hexdigest()
                 and saved["speech_sha256"] == sha256(canonical(speech)).hexdigest(), "s47_gui_close_unknown")
    for play in receipt["playbacks"]:
        _require(_hex(play["playback_id"], 32) and _hex(play["wav_sha256"], 64)
                 and _hex(play["output_path_sha256"], 64)
                 and play["terminal"] == ("cancelled" if play["clip"] in (1, 2) else "completed"),
                 "s47_gui_close_unknown")
    actions = receipt["actions"]
    _require([item["clip"] for item in actions] == ([1, 2] if launch == 1 else []), "s47_gui_close_unknown")
    for action, play in zip(actions, receipt["playbacks"][:len(actions)], strict=True):
        _require(action["playback_id"] == play["playback_id"]
                 and action["action"] == scope["mock_turns"][play["clip"]]["expected"]
                 and type(action["pcm_processed_us"]) is int and type(action["pcm_duration_us"]) is int
                 and 0 <= action["pcm_processed_us"] < action["pcm_duration_us"], "s47_gui_close_unknown")


def _hex(value, size):
    return type(value) is str and re.fullmatch(f"[0-9a-f]{{{size}}}", value) is not None


def _deny_external_io(event, arguments):
    if event in ("socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto",
                 "winreg.OpenKey", "winreg.QueryValue", "winreg.QueryValueEx"):
        gate.refused("s47_external_io_refused")


def _child(proof):
    from app.s11.daily_voice_operator import run_daily_voice_gui

    _require(type(proof) is dict and set(proof) == {"schema", "execution_sha", "scope_sha256", "bundle_sha256",
                  "launch", "deadline", "slot", "approved_on", "lane_fingerprints", "conditions"} and proof["schema"] == SCHEMA
             and proof["scope_sha256"] == SCOPE_SHA256 and type(proof["launch"]) is int
             and proof["launch"] in (1, 2) and _conditions_valid(proof["conditions"]), "s47_gui_authority_invalid")
    execution = proof["execution_sha"]
    _host(execution)
    scope, _ = _scope()
    launch = proof["launch"]
    now = _window(scope, start=launch == 1)
    _require(proof["approved_on"] == now.date().isoformat()
             and type(proof["deadline"]) in (float, int)
             and 120 < proof["deadline"] - monotonic() <= 1200, "s47_gui_authority_invalid")
    evidence = _binding(scope)
    privacy = WindowsPrivacy(strict_release=True)
    privacy.check(RUN_ROOT, directory=True)
    _require(gate.decode(gate.read_bounded(evidence / f"gui-authority-{launch}.json")) == proof,
             "s47_gui_authority_invalid")
    if launch == 2:
        returned = gate.decode(gate.read_bounded(evidence / "gui-returned-1.json"))
        previous = gate.decode(gate.read_bounded(evidence / "gui-authority-1.json"))
        closure = evidence / "gui-closed-1.json"
        _require(returned == dict(slot=previous["slot"], returncode=0, closure_sha256=pin(closure).sha256),
                 "s47_first_launch_not_returned")
        _verify_gui_receipt(scope, 1, previous, gate.decode(gate.read_bounded(closure)))
    # Same launch can never be reopened, even if it exits before allocating a GUI.
    gate.write_once(evidence / f"gui-started-{launch}.json",
                    dict(slot=proof["slot"], deadline=proof["deadline"], pid=os.getpid()))
    plans = _bundle(execution, proof["bundle_sha256"])
    plans = plans[:2] if launch == 1 else plans[2:]
    _require(proof["lane_fingerprints"] == [plan.fingerprint for plan in plans], "s47_gui_authority_invalid")
    approvals = _launch_approval(plans, proof, now.date())
    sys.addaudithook(_deny_external_io)
    result = run_daily_voice_gui(scope, plans, approvals, launch, proof["deadline"], scope_sha256=SCOPE_SHA256)
    closure = dict(result, schema=SCHEMA, bundle_sha256=proof["bundle_sha256"],
                   scope_sha256=SCOPE_SHA256, slot=proof["slot"])
    _verify_gui_receipt(scope, launch, proof, closure)
    gate.write_once(evidence / f"gui-closed-{launch}.json", closure)


def _launch_gui(proof):
    allowed = ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "COMPUTERNAME", "PROGRAMFILES", "PROGRAMW6432")
    environment = {name: os.environ[name] for name in allowed if name in os.environ}
    with subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).absolute()), "--gui-child"],
                          cwd=REPO, env=environment, stdin=subprocess.PIPE,
                          creationflags=subprocess.CREATE_NO_WINDOW) as process:
        try:
            process.communicate(canonical(proof) + b"\n", timeout=max(0, proof["deadline"] - monotonic()))
        except subprocess.TimeoutExpired:
            path = RUN_ROOT / "evidence" / f"gui-expired-{proof['launch']}.json"
            gate.write_once(path, dict(slot=proof["slot"], deadline=proof["deadline"]))
            # Admission has expired in the GUI and Native child. Keep watching
            # the exact process until it returns its resources.
            process.wait()
            gate.refused("s47_gui_deadline_exceeded")
        _require(process.returncode == 0, "s47_gui_process_not_returned")


def _supervise(scope, approval, lane_fingerprints, deadline, approved_on, launch_gui, check_device):
    from app.s11.daily_voice_ledger import DailyVoiceLedger

    evidence = _binding(scope)
    observer = DailyVoiceLedger(Path(scope["run_root"]), approval.scope_sha256)
    results = []
    for launch in (1, 2):
        _window(scope, start=launch == 1)
        _require(monotonic() < deadline - scope["deadline"]["stop_new_actions_before_close_seconds"],
                 "s47_trial_expired")
        check_device(scope)
        proof = dict(schema=SCHEMA, execution_sha=approval.execution_sha, scope_sha256=approval.scope_sha256,
                     bundle_sha256=approval.binding_sha256, launch=launch, deadline=deadline,
                     slot=uuid4().hex, approved_on=approved_on, lane_fingerprints=lane_fingerprints[launch],
                     conditions=approval.conditions())
        # Spend the launch before native process I/O; a failure never earns another start.
        gate.write_once(evidence / f"gui-authority-{launch}.json", proof)
        launch_gui(proof)
        observer.verify_finished(launch)
        path = evidence / f"gui-closed-{launch}.json"
        closure = gate.decode(gate.read_bounded(path))
        _verify_gui_receipt(scope, launch, proof, closure)
        gate.write_once(evidence / f"gui-returned-{launch}.json",
                        dict(slot=proof["slot"], returncode=0, closure_sha256=pin(path).sha256))
        results.append(closure)
    _require(results[0]["store_id"] == results[1]["store_id"]
             and results[0]["conversations"] == results[1]["conversations"], "s47_reopen_identity_unknown")
    turns = [turn for result in results for turn in result["saved_turns"]]
    plays = [play for result in results for play in result["playbacks"]]
    _require(len({turn["turn_id"] for turn in turns}) == len({turn["generation"] for turn in turns}) == 5
             and len({play["playback_id"] for play in plays}) == 4, "s47_reopen_identity_unknown")


def _error_code(error):
    code = str(error)
    return code if re.fullmatch(r"s\d{2}_[a-z0-9_]{1,80}", code) else type(error).__name__


def run_approved_daily_voice(approval):
    """Trusted operator only. Each normal GUI has a separate process and one-use authority."""
    _require(type(approval) is ApprovedDailyVoicePilot and approval.scope_sha256 == SCOPE_SHA256
             and _conditions_valid(approval.conditions()),
             "s47_trial_not_authorized")
    _host(approval.execution_sha)
    scope, _ = _scope()
    _window(scope, start=True)
    enumeration_app = _audio_enumeration_app()
    _device(scope)
    plans = _bundle(approval.execution_sha, approval.binding_sha256)
    lane_fingerprints = {1: [plan.fingerprint for plan in plans[:2]], 2: [plans[2].fingerprint]}
    _verify_inventory(plans[0], approval.execution_sha)
    for plan in plans:
        plan.verify_pins()
    start = _window(scope, start=True)
    end = datetime.fromisoformat(scope["deadline"]["latest_close"])
    deadline = monotonic() + min(scope["deadline"]["overall_seconds"], (end - start).total_seconds())
    privacy = WindowsPrivacy(strict_release=True)
    with privacy.fresh_directory(RUN_ROOT):
        (RUN_ROOT / "evidence").mkdir()
        (RUN_ROOT / "workers").mkdir()
        evidence = _binding(scope)
        try:
            _supervise(scope, approval, lane_fingerprints, deadline, start.date().isoformat(), _launch_gui, _device)
        except Exception as error:
            gate.write_once(evidence / "result.json", dict(schema=SCHEMA, outcome="UNKNOWN",
                           scope_sha256=SCOPE_SHA256, execution_sha=approval.execution_sha,
                           reason=_error_code(error), real_posts=0))
            raise
        summary = dict(schema=SCHEMA, outcome="PASS", scope_sha256=SCOPE_SHA256,
                       execution_sha=approval.execution_sha, real_posts=0,
                       generated=4, playback_started=4, launches=2, participant_assessment="pending")
        gate.write_once(evidence / "result.json", summary)
    return summary


if __name__ == "__main__":
    if sys.argv[1:] != ["--gui-child"]:
        raise SystemExit(2)
    try:
        raw = sys.stdin.buffer.readline(gate.MAX_PLAN + 1)
        _require(raw.endswith(b"\n") and len(raw) <= gate.MAX_PLAN, "s47_gui_authority_invalid")
        _child(gate.decode(raw))
    except Exception as error:
        print(_error_code(error), file=sys.stderr)
        raise SystemExit(3) from None
