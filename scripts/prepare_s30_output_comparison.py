"""Freeze/verify the S30 playback plan. Audible entry is for a separately approved caller."""

import argparse
from datetime import date
from hashlib import sha256
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4


REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError
from app.s11.evidence import publish_record
from app.s11.gate import FilePin, decode, read_bounded, repository_state, safe_path, write_once
from app.s11.quality_compare import _record, _validate_observation
from app.s11.quality_gate import CLEANUP_SECONDS, GAIN, HISTORICAL_WAV_SHA, ROUTE_SECONDS
from app.services.pcm_playback import PCM_SETTLE_SECONDS


BASE = "82e3ec4b9ac343b542ffa3944ca9609c3079484c"
PREP = REPO / "outputs/s30-output-comparison-preparation"
EVIDENCE = REPO / "outputs/s30-output-comparison-once"
ARCHIVE = REPO.parent.parent / "puella-s29-audio-tail-quality" / "Puella-Partner" / "outputs"
WAV = ARCHIVE / "s29-audio-tail-quality-live-once/watermarked-comparison.wav"
S29_GUI_PROOF = "s29-audio-tail-quality-recomparison-r3/comparison/gui-result.json"
HISTORY = {
    S29_GUI_PROOF: "699b51327792bc6e798e0564bd36999c121c8fbb9dddae975d744f8886f53615",
    "s29-audio-tail-quality-live-once/comparison/reference-result.json":
        "5090b11dfeb7365d9f3941e023930da164284c71d8b2e9635f56f1f8d9fa582e",
    "s29-audio-tail-quality-live-once/evidence/result.json":
        "c4866c9149706393b68e13b3a34e3d67f9cf9c69b17e24ad6787e9a2fef3b1ea",
    "s29-audio-tail-quality-preparation-r2/live-playback-completion.json":
        "3737f57eb5e3f35d6dac58bf29b90fec100070e461896855d0be509032de23c8",
    "s29-audio-tail-quality-preparation-r3/live-playback-completion.json":
        "557893de402f334d67db665600364df6e43b8c41d95584e4bcf8232127eab2d7",
}
ENDPOINTS = (
    ("bluetooth", "\u30d8\u30c3\u30c9\u30db\u30f3 (AW920H BT)", "AW920H BT headset"),
    ("wired", "Mi Monitor (NVIDIA High Definition Audio)", "wired headphones on monitor audio jack"),
)


def runtime():
    import PySide6
    from ctypes import windll
    from PySide6.QtCore import qVersion

    if (os.name != "nt" or os.environ.get("COMPUTERNAME") != "HERNEWWINGS"
            or not sys.flags.isolated or not sys.dont_write_bytecode or sys.flags.optimize
            or windll.shell32.IsUserAnAdmin()):
        raise RuntimeError("S30 runtime refused")
    return dict(host="HERNEWWINGS", python=sys.executable, qt=qVersion(), pyside=PySide6.__version__)


def bind_outputs(outputs, step=None):
    rows = []
    for role, label, listener in ENDPOINTS:
        if step is not None and role != step:
            continue
        match = [item for item in outputs if item.get("label") == label]
        if (len(match) != 1 or match[0].get("pcm") is not True
                or re.fullmatch(r"(?:[0-9a-f]{2}){1,256}", match[0].get("id", "")) is None):
            raise RuntimeError("S30 fixed PCM output unavailable: " + role)
        rows.append(dict(step=role, label=label, listener=listener, device_id_hex=match[0]["id"]))
    if len(rows) == 2 and rows[0]["device_id_hex"] == rows[1]["device_id_hex"]:
        raise RuntimeError("S30 outputs are not distinct")
    return rows


def endpoint_rows(step=None):
    from PySide6.QtMultimedia import QAudioFormat, QMediaDevices

    fmt = QAudioFormat()
    fmt.setSampleRate(48000)
    fmt.setChannelCount(1)
    fmt.setSampleFormat(QAudioFormat.SampleFormat.Int16)
    return bind_outputs([dict(label=device.description(), id=bytes(device.id()).hex(),
                              pcm=device.isFormatSupported(fmt))
                         for device in QMediaDevices.audioOutputs()], step)


def verify_sources():
    pin = FilePin(str(WAV), 249678, HISTORICAL_WAV_SHA)
    pin.verify()
    proofs = {name: read_bounded(ARCHIVE / name) for name in HISTORY}
    if any(sha256(raw).hexdigest() != HISTORY[name] for name, raw in proofs.items()):
        raise RuntimeError("S29 original proof differs")
    return pin.record(), decode(proofs[S29_GUI_PROOF])["device_id_hex"]


def plan_record(execution, *, endpoints=None):
    if repository_state() != (execution, True):
        raise RuntimeError("S30 requires a clean execution SHA")
    source, previous_bt = verify_sources()
    rows = endpoint_rows() if endpoints is None else endpoints
    if rows[0]["device_id_hex"] != previous_bt:
        raise RuntimeError("S30 Bluetooth endpoint differs from the S29 baseline")
    return dict(schema="puella-s30-output-comparison-v1", base=BASE, execution_sha=execution,
                runtime=runtime(), endpoints=rows, wav=source, s29_proofs=HISTORY,
                sample_rate=48000, channels=1, bits=16, frames=124800,
                backend="normal AudioPlayer selection / PCM required", windows_volume_percent=10,
                gain=GAIN, idle_seconds=PCM_SETTLE_SECONDS, route_seconds=ROUTE_SECONDS,
                cleanup_seconds=CLEANUP_SECONDS, starts_per_endpoint=1, generation=0, retries=0,
                external_api=0, wpr=0, evidence_root=str(safe_path(EVIDENCE)))


def fingerprint(plan):
    return sha256(canonical(plan)).hexdigest()


def verify_plan(plan, step):
    rows = plan["endpoints"]
    if canonical(plan_record(plan["execution_sha"], endpoints=rows)) != canonical(plan):
        raise RuntimeError("S30 fixed plan mismatch")
    observed = endpoint_rows(step)
    if observed != [row for row in rows if row["step"] == step]:
        raise RuntimeError("S30 endpoint differs from the fixed plan")


def plan_binding(plan):
    return dict(execution_sha=plan["execution_sha"], plan_sha256=fingerprint(plan),
                playback_approved=False, evidence_root=plan["evidence_root"])


def check_frozen(plan):
    if (_record(PREP / "trial-plan.json") != plan
            or _record(PREP / "trial-binding.json") != plan_binding(plan)):
        raise RuntimeError("S30 frozen plan did not verify")


def approval_record(plan, step):
    return dict(execution_sha=plan["execution_sha"], plan_sha256=fingerprint(plan), step=step,
                approved_on=date.today().isoformat(), playback_approved=True, default_and_low_volume_confirmed=True)


def _binding(plan, step):
    endpoint = next(item for item in plan["endpoints"] if item["step"] == step)
    return dict(plan_sha256=fingerprint(plan), execution_sha=plan["execution_sha"], step=step,
                route="gui", approved_on=date.today().isoformat(), device_id_hex=endpoint["device_id_hex"],
                wav_sha256=plan["wav"]["sha256"],
                expected_duration_ms=plan["frames"] * 1000 // plan["sample_rate"],
                gui_idle_seconds=plan["idle_seconds"])


def _require_first_exit(plan, root):
    path = root / "bluetooth-result.json"
    start = _record(root / "bluetooth-start.json")
    first = _record(path)
    returned = _record(root / "bluetooth-exit.json")
    expected = _binding(plan, "bluetooth")
    if (any(start.get(key) != value for key, value in expected.items())
            or start["deadline"] != start["observed_at"] + plan["route_seconds"]
            or first != dict(start, state="PASS", observation=first.get("observation"))
            or type(returned.get("exit_code")) is not int or returned["exit_code"] != 0
            or returned.get("process_absent") is not True
            or returned.get("exclusive_wav_read") is not True
            or returned.get("operator_pid") != start["operator_pid"]
            or start["operator_pid"] == os.getpid()
            or returned.get("result_sha256") != sha256(path.read_bytes()).hexdigest()):
        raise RuntimeError("S30 first route exit unconfirmed")
    _validate_observation(first["observation"], start)
    return first["observation"]["events"][-1]["at"]


def run_approved_output(plan, step, approval, *, clock=monotonic):
    """Called once per endpoint by the authorized same-thread Qt operator."""
    if step not in ("bluetooth", "wired") or canonical(approval) != canonical(approval_record(plan, step)):
        raise RuntimeError("S30 exact playback approval required")
    check_frozen(plan)
    verify_plan(plan, step)
    from PySide6.QtCore import QCoreApplication, QThread
    from PySide6.QtMultimedia import QMediaDevices
    from app.s11.quality_players import play_once

    app = QCoreApplication.instance()
    if app is None or QThread.currentThread() != app.thread():
        raise RuntimeError("S30 Qt owner required")
    endpoint = _binding(plan, step)
    if bytes(QMediaDevices.defaultAudioOutput().id()).hex() != endpoint["device_id_hex"]:
        raise RuntimeError("S30 default output differs")
    root = safe_path(plan["evidence_root"], exists=step == "wired")
    if step == "bluetooth":
        root.mkdir(exist_ok=False)
    elif clock() < _require_first_exit(plan, root):
        raise RuntimeError("S30 first route order unconfirmed")

    result_path = root / (step + "-result.json")
    if result_path.exists() or (root / (step + "-exit.json")).exists():
        raise RuntimeError("S30 endpoint already used")
    at = clock()
    start = dict(endpoint, playback_id=uuid4().hex, operator_pid=os.getpid(), observed_at=at,
                 deadline=at + plan["route_seconds"])
    write_once(root / (step + "-start.json"), start)
    pin = FilePin(**plan["wav"])

    def allowed():
        if clock() >= start["deadline"] or date.today().isoformat() != start["approved_on"]:
            return False
        pin.verify()
        return clock() < start["deadline"]

    try:
        observation = play_once("gui", Path(pin.path), playback_id=start["playback_id"],
                                device_id_hex=start["device_id_hex"], allowed=allowed,
                                deadline=start["deadline"], clock=clock,
                                pcm_comparison=True, normal_selection=True)
        _validate_observation(observation, start)
        if not allowed():
            raise RuntimeError("S30 post-playback source check failed")
    except BaseException as error:
        failure = error.code if isinstance(error, TtsWorkerError) else "s30_playback_unconfirmed"
        publish_record(result_path, dict(start, state="UNKNOWN", failure=failure))
        raise
    result = dict(start, state="PASS", observation=observation)
    publish_record(result_path, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("freeze", "verify"))
    parser.add_argument("execution_sha")
    parser.add_argument("--endpoint-snapshot", type=Path, help="Read-only device snapshot for freeze")
    args = parser.parse_args()
    if args.endpoint_snapshot is not None and args.action != "freeze":
        parser.error("--endpoint-snapshot only applies to freeze")
    from PySide6.QtCore import QCoreApplication

    app = QCoreApplication([])
    if safe_path(EVIDENCE).exists():
        raise RuntimeError("S30 evidence root already used")
    if args.action == "freeze":
        rows = None
        if args.endpoint_snapshot is not None:
            rows = bind_outputs(decode(read_bounded(args.endpoint_snapshot.absolute())))
        planned = plan_record(args.execution_sha, endpoints=rows)
        binding = plan_binding(planned)
        target = safe_path(PREP)
        if target.exists():
            raise RuntimeError("S30 preparation already exists")
        target.parent.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=target.parent, prefix=".s30-plan-") as scratch:
            stage = Path(scratch) / "plan"
            stage.mkdir()
            write_once(stage / "trial-plan.json", planned)
            write_once(stage / "trial-binding.json", binding)
            os.rename(stage, target)
    else:
        frozen = _record(PREP / "trial-plan.json")
        planned = plan_record(args.execution_sha, endpoints=frozen["endpoints"])
        check_frozen(planned)
        binding = plan_binding(planned)
    print(canonical(binding).decode())


if __name__ == "__main__":
    main()
