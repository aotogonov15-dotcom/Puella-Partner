"""Consume a verified watermarked WAV for two separately witnessed playback routes."""
from datetime import date
from functools import partial
from hashlib import sha256
from math import isfinite
from pathlib import Path
import re
from time import monotonic
from uuid import uuid4

from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError

from .audio_tail import verify_retained_wav
from .evidence import PLAYBACK_COMPLETION, publish_record, record_bytes, verify_pass_evidence
from .gate import decode, read_bounded, refused, repository_state, safe_path, write_once
from .quality_gate import (HISTORICAL_WAV_SHA, PCM_COMPARISON_ROOT, RECOMPARISON_ROOT,
    REFERENCE_IDLE_SECONDS, ROUTE_SECONDS, ROUTES, QualityGenerationApproval,
    QualityPcmComparisonPlan, QualityPlaybackApproval, QualityRecomparisonPlan,
    check_generation_scope, check_host, check_root)
from .session_gate import _verify_inventory
from .session_verify import _closed_record


def _record(path):
    raw = read_bounded(path)
    value = decode(raw)
    if type(value) is not dict or raw != record_bytes(value):
        refused("s29_evidence_unconfirmed")
    return value


def _generation(plan, execution_sha):
    evidence = Path(plan.root) / "evidence"

    def read(name):
        return _record(evidence / (name + ".json"))

    try:
        final, closure = read("result"), read("closure")
        verify_pass_evidence(plan, dict(final, closure=closure))
        authority = read("authority")
        start = read("start")
        approval = dict(authority["approval"])
        approval["approved_on"] = date.fromisoformat(approval["approved_on"])
        approval = QualityGenerationApproval(**approval)
        check_generation_scope(plan, approval)
        if (final["live"] is not True or authority["schema"] != plan.proof_schema
                or canonical(authority["plan"]) != plan.raw or approval.execution_sha != execution_sha
                or approval.plan_sha256 != plan.fingerprint
                or not all(value is True for value in (
                    approval.numeric_audio_tail_approved, approval.debug_heap_diagnostics_risk_accepted,
                    approval.sony_personal_risk_accepted, approval.gpu_metadata_confirmed,
                    approval.runtime_inventory_reviewed, approval.local_runtime_network_trust_accepted,
                    approval.independent_review_passed))
                or start != dict(plan=plan.fingerprint, live=True, deadline=authority["deadline"])
                or read("child-start") != dict(plan=plan.fingerprint, nonce=authority["nonce"])):
            refused("s29_generation_unconfirmed")
        _closed_record(read, plan, True, start["deadline"])
        tail = read("audio-tail")
        if sha256(record_bytes(tail)).hexdigest() != closure["audio_tail_sha256"]:
            refused("s29_generation_unconfirmed")
        return tail, sha256(record_bytes(final)).hexdigest()
    except (OSError, KeyError, ValueError, TypeError, OverflowError, TtsWorkerError):
        refused("s29_generation_unconfirmed")


def _recomparison_source(plan):
    tail, generation_sha = _generation(plan.source, plan.source_execution_sha)
    original = Path(plan.source.root) / "comparison"
    try:
        start = _record(original / "reference-start.json")
        result = _record(original / "reference-result.json")
        if (generation_sha != plan.generation_result_sha256
                or tail["wav"]["sha256"] != HISTORICAL_WAV_SHA
                or sha256(record_bytes(start)).hexdigest() != plan.first_reference_start_sha256
                or sha256(record_bytes(result)).hexdigest() != plan.first_reference_result_sha256
                or start["plan"] != plan.source.fingerprint or start["route"] != "reference"
                or start["generation_result_sha256"] != generation_sha or start["wav_sha256"] != HISTORICAL_WAV_SHA
                or result != dict(start, state="UNKNOWN", failure="s29_player_terminal_unconfirmed")
                or (original / "gui-start.json").exists() or (original / "gui-result.json").exists()):
            refused("s29_recomparison_source_unconfirmed")
        return tail, generation_sha
    except (OSError, KeyError, ValueError, TypeError, TtsWorkerError):
        refused("s29_recomparison_source_unconfirmed")


def _comparison_binding(plan, execution, approval_date, tail, generation_sha):
    wav = tail["stages"]["wav"]
    binding = dict(plan=plan.fingerprint, execution_sha=execution,
                   approved_on=approval_date, device_id_hex=plan.device_id_hex,
                   wav_sha256=tail["wav"]["sha256"], generation_result_sha256=generation_sha,
                   expected_duration_ms=wav["frames"] * 1000 // wav["sample_rate"])
    if type(plan) is QualityPcmComparisonPlan:
        binding["gui_idle_seconds"] = plan.record()["comparison"]["gui_idle_seconds"]
    return binding


def _verify_baseline(plan, tail, generation_sha):
    try:
        plan.baseline_plan.verify()
        baseline = QualityRecomparisonPlan.from_record(decode(read_bounded(plan.baseline_plan.path)))
        expected = Path(__file__).absolute().parents[2] / "outputs" / RECOMPARISON_ROOT
        if (Path(baseline.root) != expected or baseline.fingerprint != plan.baseline_plan_sha256
                or baseline.source.fingerprint != plan.source.fingerprint
                or baseline.source_execution_sha != plan.source_execution_sha
                or baseline.generation_result_sha256 != generation_sha
                or baseline.first_reference_start_sha256 != plan.first_reference_start_sha256
                or baseline.first_reference_result_sha256 != plan.first_reference_result_sha256):
            refused("s29_baseline_unconfirmed")
        root = expected / "comparison"
        approved_on = _record(root / "reference-start.json")["approved_on"]
        if date.fromisoformat(approved_on).isoformat() != approved_on:
            refused("s29_baseline_unconfirmed")
        binding = _comparison_binding(baseline, plan.baseline_execution_sha, approved_on, tail, generation_sha)
        reference, gui = (_completed(root, binding, route) for route in ROUTES)
        if (sha256(record_bytes(reference)).hexdigest() != plan.baseline_reference_result_sha256
                or sha256(record_bytes(gui)).hexdigest() != plan.baseline_gui_result_sha256
                or gui["observed_at"] < reference["observation"]["events"][-1]["at"]):
            refused("s29_baseline_unconfirmed")
    except (OSError, KeyError, TypeError, ValueError, TtsWorkerError):
        refused("s29_baseline_unconfirmed")


def _validate_observation(observation, start):
    events = observation["events"]
    pcm_gui = start["route"] == "gui" and "gui_idle_seconds" in start
    fields = {"events", "duration_ms", "position_ms", "owner_returned"}
    if pcm_gui:
        fields.add("pcm_idle_at")
    if (set(observation) != fields
            or observation["owner_returned"] is not True
            or type(observation["duration_ms"]) is not int
            or observation["duration_ms"] != start["expected_duration_ms"]
            or (observation["position_ms"] is not None and
                (type(observation["position_ms"]) is not int or observation["position_ms"] < 0))
            or type(events) is not list or len(events) != len(PLAYBACK_COMPLETION)):
        refused("s29_playback_unconfirmed")
    previous = start["observed_at"]
    for event, (kind, outcome) in zip(events, PLAYBACK_COMPLETION):
        at = event["at"]
        if (event != dict(kind=kind, outcome=outcome, at=at)
                or type(at) not in (int, float) or not isfinite(at)
                or not previous <= at < start["deadline"]):
            refused("s29_playback_unconfirmed")
        previous = at
    if pcm_gui:
        idle = observation["pcm_idle_at"]
        if (type(idle) not in (int, float) or not isfinite(idle)
                or observation["position_ms"] != start["expected_duration_ms"]
                or not events[0]["at"] <= idle
                or events[1]["at"] < idle + start["gui_idle_seconds"]):
            refused("s29_playback_unconfirmed")
    if start["route"] == "reference" and events[-1]["at"] < events[-2]["at"] + REFERENCE_IDLE_SECONDS:
        refused("s29_playback_unconfirmed")


def _completed(root, binding, route):
    started = _record(root / f"{route}-start.json")
    result = _record(root / f"{route}-result.json")
    at, deadline = started["observed_at"], started["deadline"]
    if (started != dict(binding, route=route, observed_at=at,
                       deadline=deadline, playback_id=started["playback_id"])
            or type(at) not in (int, float) or not isfinite(at) or deadline != at + ROUTE_SECONDS
            or re.fullmatch("[0-9a-f]{32}", started["playback_id"]) is None
            or result.get("state") != "PASS"
            or result != dict(started, state="PASS", observation=result["observation"])):
        refused("s29_playback_unconfirmed")
    _validate_observation(result["observation"], started)
    return result


def _run_route(plan, approval, route, tail, generation_sha, play, *, clock=monotonic):
    if route not in ROUTES:
        refused("s29_not_authorized")
    root = safe_path(Path(plan.root) / "comparison")
    root.mkdir(exist_ok=True)
    binding = _comparison_binding(plan, approval.execution_sha, approval.approved_on.isoformat(),
                                  tail, generation_sha)
    if route == "gui":
        try:
            reference = _completed(root, binding, "reference")
        except (OSError, KeyError, TypeError, ValueError, TtsWorkerError):
            refused("s29_reference_unconfirmed")
    path = verify_retained_wav(plan, tail)
    at = clock()
    if route == "gui" and at < reference["observation"]["events"][-1]["at"]:
        refused("s29_reference_unconfirmed")
    start = dict(binding, route=route, observed_at=at, deadline=at + ROUTE_SECONDS,
                 playback_id=uuid4().hex)
    record_path = root / f"{route}-result.json"
    if record_path.exists():
        refused("s29_route_consumed")
    write_once(root / f"{route}-start.json", start)

    def allowed():
        if clock() >= start["deadline"]:
            return False
        verify_retained_wav(plan, tail)
        return clock() < start["deadline"]

    try:
        observation = play(route, path, playback_id=start["playback_id"],
                           device_id_hex=plan.device_id_hex, allowed=allowed,
                           deadline=start["deadline"], clock=clock)
        _validate_observation(observation, start)
        if not allowed():
            refused("s29_playback_unconfirmed")
    except BaseException as error:
        code = error.code if isinstance(error, TtsWorkerError) else "s29_playback_unconfirmed"
        publish_record(record_path, dict(start, state="UNKNOWN", failure=code))
        raise
    result = dict(start, state="PASS", observation=observation)
    publish_record(record_path, result)
    return result


def run_approved_quality_playback(plan, approval, route):
    """Trusted caller only, after the exact plan and the output check are approved."""
    pcm_comparison = type(plan) is QualityPcmComparisonPlan
    recomparison = pcm_comparison or type(plan) is QualityRecomparisonPlan
    if recomparison:
        check_root(plan.source)
        name = PCM_COMPARISON_ROOT if pcm_comparison else RECOMPARISON_ROOT
        if Path(plan.root) != Path(__file__).absolute().parents[2] / "outputs" / name:
            refused("s29_not_authorized")
    else:
        check_root(plan)
    check_host(plan)
    if (type(approval) is not QualityPlaybackApproval or route not in ROUTES
            or type(approval.approved_on) is not date or approval.approved_on != date.today()
            or type(approval.execution_sha) is not str
            or re.fullmatch("[0-9a-f]{40}", approval.execution_sha) is None
            or approval.plan_sha256 != plan.fingerprint
            or approval.both_routes_approved is not True
            or approval.endpoint_and_low_volume_confirmed is not True
            or repository_state() != (approval.execution_sha, True)):
        refused("s29_not_authorized")
    if recomparison:
        plan.inventory.verify()
    else:
        plan.verify_pins()
    _verify_inventory(plan, approval.execution_sha)
    if approval.approved_on != date.today() or repository_state() != (approval.execution_sha, True):
        refused("s29_not_authorized")
    if recomparison:
        tail, generation_sha = _recomparison_source(plan)
        if pcm_comparison:
            _verify_baseline(plan, tail, generation_sha)
    else:
        tail, generation_sha = _generation(plan, approval.execution_sha)
    from PySide6.QtCore import QCoreApplication, QThread
    app = QCoreApplication.instance()
    if app is None or QThread.currentThread() != app.thread():
        refused("s29_player_owner_refused")
    from .quality_players import play_once
    if recomparison:
        root = safe_path(plan.root, exists=route == "gui")
        if route == "reference":
            root.mkdir(exist_ok=False)
    play = partial(play_once, pcm_comparison=True) if pcm_comparison else play_once
    return _run_route(plan, approval, route, tail, generation_sha, play)
