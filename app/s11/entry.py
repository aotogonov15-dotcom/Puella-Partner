"""S11 child: inspect the one-off handoff before any model/runtime import.

Default normal entry stays permanently CLOSED. This entry is selected only by
the explicitly approved S11 operator, not by a GUI/setting/environment switch.
"""
import os
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).absolute().parents[2]))

from datetime import date
from time import monotonic
from types import SimpleNamespace

from app.normal.irodori_entry import _LocalRuntimeBindings, assemble_entry
from app.normal.irodori_launch import canonical
from app.s11.gate import (MAX_PLAN, DAILY_VOICE_PROOF_SCHEMA, FREE_INPUT_VOICE_PROOF_SCHEMA,
                         MANAGED_REFERENCE_GUI_PROOF_SCHEMA,
                         MANAGED_SEQUENCE_PROOF_SCHEMA, OUTPUT_RECOVERY_PROOF_SCHEMA, PAID_VOICE_PROOF_SCHEMA,
                         QUALITY_TAIL_PROOF_SCHEMA, REFERENCE_GUI_PROOF_SCHEMA, S28_PROOF_SCHEMA,
                         S50_DAILY_VOICE_PROOF_SCHEMA, S51_DAILY_LAUNCH_PROOF_SCHEMA, TrialPlan,
                         TrialSession, ApprovedTrial, TailDiagnosticPlan, ApprovedTailDiagnostic, decode, is_tail_plan,
                         read_bounded, refused, safe_path, write_once)
from app.s11.finalization import register_finalization


def child_session(stream, *, clock=monotonic, today=None):
    raw = stream.readline(MAX_PLAN + 1)
    if not raw.endswith(b"\n") or len(raw) > MAX_PLAN:
        refused("s11_record_refused")
    proof = decode(raw)
    if (type(proof) is not dict or set(proof) !=
            {"schema", "plan", "approval", "deadline", "nonce"}
            or type(proof["schema"]) is not str
            or type(proof["deadline"]) not in (int, float)
            or not 0 < proof["deadline"] - clock() <= 600
            or type(proof["nonce"]) is not str or len(proof["nonce"]) != 32):
        refused()
    plan_type, approval_type, session_type = TrialPlan, ApprovedTrial, TrialSession
    tail = proof["schema"] == TailDiagnosticPlan.proof_schema
    quality = proof["schema"] == QUALITY_TAIL_PROOF_SCHEMA
    multi = proof["schema"] == S28_PROOF_SCHEMA
    reference = proof["schema"] == REFERENCE_GUI_PROOF_SCHEMA
    managed = proof["schema"] == MANAGED_REFERENCE_GUI_PROOF_SCHEMA
    sequence = proof["schema"] == MANAGED_SEQUENCE_PROOF_SCHEMA
    free_input = proof["schema"] == FREE_INPUT_VOICE_PROOF_SCHEMA
    paid_voice = free_input or proof["schema"] == PAID_VOICE_PROOF_SCHEMA
    daily_voice = proof["schema"] == DAILY_VOICE_PROOF_SCHEMA
    output_recovery = proof["schema"] == OUTPUT_RECOVERY_PROOF_SCHEMA
    s50_voice = proof["schema"] == S50_DAILY_VOICE_PROOF_SCHEMA
    s51_launch = proof["schema"] == S51_DAILY_LAUNCH_PROOF_SCHEMA
    lane_proof = daily_voice or output_recovery or s50_voice or s51_launch
    approval_day = date.today
    gui = not (tail or quality or multi) and proof["schema"] != "puella-s11-proof-v1"
    if lane_proof:
        if raw != canonical(proof) + b"\n":
            refused("s11_record_refused")
        from app.s11.paid_voice_gate import jst_day
        if s51_launch:
            from app.s11.reference_gate import _hex
            from app.s11.s51_daily_launch_gate import (ApprovedS51DailyLaunchLane, S51DailyLaunchLanePlan,
                                                        S51DailyLaunchSession,
                                                        check_s51_daily_launch_fields as check_lane_fields)
            if not _hex(proof["nonce"], 32):
                refused("s11_record_refused")
            plan_type = S51DailyLaunchLanePlan
            approval_type, session_type = ApprovedS51DailyLaunchLane, S51DailyLaunchSession
        elif s50_voice:
            from app.s11.reference_gate import _hex
            from app.s11.s50_daily_voice_gate import (ApprovedS50DailyVoiceLane, S50DailyVoiceLanePlan,
                                                      S50DailyVoiceSession,
                                                      check_s50_daily_voice_fields as check_lane_fields)
            if not _hex(proof["nonce"], 32):
                refused("s11_record_refused")
            plan_type, approval_type, session_type = S50DailyVoiceLanePlan, ApprovedS50DailyVoiceLane, S50DailyVoiceSession
        elif output_recovery:
            from app.s11.output_recovery_gate import (ApprovedOutputRecoveryLane, OutputRecoveryLanePlan,
                                                      OutputRecoverySession,
                                                      check_output_recovery_fields as check_lane_fields)
            plan_type = OutputRecoveryLanePlan
            approval_type, session_type = ApprovedOutputRecoveryLane, OutputRecoverySession
        else:
            from app.s11.daily_voice_gate import (ApprovedDailyVoiceLane, DailyVoiceLanePlan, DailyVoiceSession,
                                                 check_daily_voice_fields as check_lane_fields)
            plan_type, approval_type, session_type = DailyVoiceLanePlan, ApprovedDailyVoiceLane, DailyVoiceSession
        approval_day = jst_day
    elif paid_voice:
        from app.s11.paid_voice_gate import jst_day
        if free_input:
            from app.s11.free_input_voice_gate import (ApprovedFreeInputVoice, FreeInputVoicePlan,
                                                       FreeInputVoiceSession,
                                                       check_free_input_voice_fields as check_paid_fields)
            from app.s11.reference_gate import _hex
            if raw != canonical(proof) + b"\n" or not _hex(proof["nonce"], 32):
                refused("s11_record_refused")
            plan_type, approval_type, session_type = FreeInputVoicePlan, ApprovedFreeInputVoice, FreeInputVoiceSession
        else:
            from app.s11.paid_voice_gate import (ApprovedPaidVoice, PaidVoicePlan, PaidVoiceSession,
                                                check_paid_voice_fields as check_paid_fields)
            plan_type, approval_type, session_type = PaidVoicePlan, ApprovedPaidVoice, PaidVoiceSession
        approval_day = jst_day
    elif sequence:
        from app.s11.managed_sequence_gate import (ApprovedManagedSequence, ManagedSequencePlan,
                                                   ManagedSequenceSession, check_managed_sequence_fields)
        plan_type, approval_type, session_type = ManagedSequencePlan, ApprovedManagedSequence, ManagedSequenceSession
    elif managed:
        from app.s11.managed_reference_gate import (ManagedReferenceGuiPlan, ManagedReferenceSession,
                                                    check_managed_reference_fields)
        from app.s11.reference_gate import ApprovedReferenceGui
        plan_type, approval_type, session_type = ManagedReferenceGuiPlan, ApprovedReferenceGui, ManagedReferenceSession
    elif reference:
        from app.s11.reference_gate import ApprovedReferenceGui, ReferenceGuiPlan, ReferenceSession, check_reference_fields
        plan_type, approval_type, session_type = ReferenceGuiPlan, ApprovedReferenceGui, ReferenceSession
    elif multi:
        from app.s11.session_gate import (ApprovedAudioSession, AudioSession,
                                          AudioSessionPlan, check_approval_fields)
        plan_type, approval_type, session_type = AudioSessionPlan, ApprovedAudioSession, AudioSession
    elif quality:
        from app.s11.quality_gate import QualityGenerationApproval, QualityTailPlan, check_generation_scope
        plan_type, approval_type = QualityTailPlan, QualityGenerationApproval
    elif tail:
        plan_type, approval_type = TailDiagnosticPlan, ApprovedTailDiagnostic
    elif gui:
        from app.s11.gui_gate import GUI_PROOF_SCHEMAS, GuiPlaybackPlan, ApprovedGuiPlayback
        if proof["schema"] not in GUI_PROOF_SCHEMAS:
            refused()
        plan_type, approval_type = GuiPlaybackPlan, ApprovedGuiPlayback
    plan = plan_type.from_record(proof["plan"])
    try:
        values = dict(proof["approval"])
        values["approved_on"] = date.fromisoformat(values["approved_on"])
        approval = approval_type(**values)
    except (ValueError, TypeError, KeyError):
        refused()
    if (free_input or s50_voice or s51_launch) and canonical(proof["approval"]) != canonical(approval.record()):
        refused("s11_record_refused")
    if gui and (proof["schema"] != plan.proof_schema
            or approval.real_playback_approved is not True or approval.output_device_confirmed is not True
            or approval.debug_heap_diagnostics_risk_accepted is not plan.disable_debug_heap):
        refused()
    if (tail or quality) and (approval.numeric_audio_tail_approved is not True
                 or approval.debug_heap_diagnostics_risk_accepted is not True):
        refused()
    if quality:
        check_generation_scope(plan, approval)
    if reference:
        check_reference_fields(plan, approval)
    if managed:
        check_managed_reference_fields(plan, approval)
    if sequence:
        check_managed_sequence_fields(plan, approval)
    if paid_voice:
        check_paid_fields(plan, approval)
    if lane_proof:
        check_lane_fields(plan, approval)
    if multi:
        check_approval_fields(plan, approval, today=date.today() if today is None else today)
    # No child Git invocation and no extra GPU query. Bind the exact reviewed
    # inventory and the parent's single-use durable handoff.
    if (approval.plan_sha256 != plan.fingerprint
            or approval.approved_on != (approval_day() if today is None else today)
            or any(v is not True for v in (approval.sony_personal_risk_accepted,
                approval.gpu_metadata_confirmed, approval.runtime_inventory_reviewed,
                approval.local_runtime_network_trust_accepted, approval.independent_review_passed))):
        refused()
    root = safe_path(plan.root, exists=True)
    stored_proof = read_bounded(root / "evidence" / "authority.json")
    if (canonical(decode(stored_proof)) != canonical(proof)
            or ((free_input or s50_voice or s51_launch) and stored_proof != raw)):
        refused("s11_plan_mismatch")
    start = decode(read_bounded(root / "evidence" / "start.json"))
    if canonical(start) != canonical(dict(plan=plan.fingerprint, live=True, deadline=proof["deadline"])):
        refused()
    write_once(root / "evidence" / "child-start.json",
               dict(plan=plan.fingerprint, nonce=proof["nonce"]))
    plan.verify_pins()
    if managed or sequence or paid_voice or lane_proof:
        plan.verify_registered()
    session = session_type(plan, live=True, clock=clock)
    session.deadline = proof["deadline"]
    session.counts["start"] = 1
    if paid_voice:
        session.proof = proof
        session.check_admission()
    if lane_proof:
        session.attach_child(proof)
    return session


class LimitedInput:
    def __init__(self, stream, session, *, tail_observer=None):
        self.stream, self.session = stream, session
        self.tail_observer = tail_observer

    def __iter__(self):
        return self

    def __next__(self):
        line = self.stream.readline(MAX_PLAN + 1)
        if not line:
            raise StopIteration
        if not line.endswith("\n") or len(line.encode("utf-8")) > MAX_PLAN:
            refused("s11_request_refused")
        frame = decode(line)
        self.session.phase(frame, side="child")
        if self.tail_observer is not None and frame["type"] == "generate":
            self.tail_observer.generation_path(frame["output_path"])
        return line


def check_cuda(spec, expected, *, importer, record):
    # Only called inside the approved child runtime scope, before model load.
    # NVML index 0 alone does not establish CUDA ordinal identity.
    torch = importer("torch")
    if torch.cuda.device_count() != 1:
        refused("s11_gpu_mismatch")
    device = torch.cuda.get_device_properties(0)
    actual_uuid = str(getattr(device, "uuid", "")).lower().removeprefix("gpu-")
    expected_uuid = expected["uuid"].lower().removeprefix("gpu-")
    if (not actual_uuid or actual_uuid != expected_uuid
            or device.name != expected["name"]
            or device.major < 8
            or torch.cuda.is_bf16_supported(including_emulation=False) is not True):
        refused("s11_gpu_mismatch")
    record(dict(cuda_ordinal=0, uuid=actual_uuid, name=device.name,
                major=device.major, minor=device.minor, bf16=True))
    # VRAM fit/peak and CUDA preemption remain unproven.


def _check_worker_debug_heap(system_root):
    if sys.platform != "win32":
        refused("s27_debug_heap_unconfirmed")
    import ctypes
    from ctypes import wintypes

    system = Path(system_root) / "System32"
    try:
        kernel = ctypes.WinDLL(str(system / "kernel32.dll"))
        query_debugger = kernel.IsDebuggerPresent
        query_debugger.argtypes = []
        query_debugger.restype = wintypes.BOOL
        query_flags = ctypes.WinDLL(str(system / "ntdll.dll")).RtlGetNtGlobalFlags
        query_flags.argtypes = []
        query_flags.restype = wintypes.ULONG
        debugger, flags = bool(query_debugger()), query_flags()
        current_process = kernel.GetCurrentProcess
        current_process.argtypes = []
        current_process.restype = wintypes.HANDLE
        process_times = kernel.GetProcessTimes
        process_times.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
        process_times.restype = wintypes.BOOL
        times = [wintypes.FILETIME() for _ in range(4)]
        identity_known = process_times(current_process(), *(ctypes.byref(time) for time in times))
    except (AttributeError, OSError):
        refused("s27_debug_heap_unconfirmed")
    # Require the debugger and the three NT debug-heap bits at the fixed worker.
    # Additional unrelated NT global flags may differ across Windows builds.
    created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    if not debugger or flags & 0x70 or not identity_known or not created:
        refused("s27_debug_heap_unconfirmed")
    return dict(worker_pid=os.getpid(), worker_creation=created,
                debugger_present=True, nt_global_flags=flags)


class TrialBindings(_LocalRuntimeBindings):
    def __init__(self, streams, session):
        super().__init__(streams)
        self.session = session
        self.tail_observer = None
        if is_tail_plan(session.plan):
            from app.s11.audio_tail import TailDiagnostic
            self.tail_observer = TailDiagnostic(session)

    def _expected_environment(self, spec):
        return self.session.plan.environment

    def runtime_scope(self, spec):
        from contextlib import contextmanager
        @contextmanager
        def scope():
            with super(TrialBindings, self).runtime_scope(spec):
                self.session.check()
                plan = self.session.plan
                if getattr(plan, "disable_debug_heap", False):
                    heap = _check_worker_debug_heap(spec.system_root)
                    write_once(Path(plan.root) / "evidence" / "worker-debug-heap.json",
                        dict(schema="puella-s27-worker-debug-heap-v1", plan=plan.fingerprint, **heap))
                    self.session.check()
                self.session.check_admission()
                check_cuda(spec, plan.gpu_record,
                    importer=super(TrialBindings, self).import_module,
                    record=lambda value: write_once(Path(self.session.plan.root) /
                        "evidence" / "cuda.json", value))
                self.session.check_admission()
                yield
        return scope()

    def import_module(self, name):
        module = super().import_module(name)
        if name != "irodori_tts.local_worker":
            return module
        def run_worker(input_stream, output_stream, error_stream, *, engine_factory):
            limited = LimitedInput(input_stream, self.session, tail_observer=self.tail_observer)
            self.session.check_admission()
            return module.run_worker(limited,
                output_stream, error_stream, engine_factory=engine_factory)
        return SimpleNamespace(run_worker=run_worker,
            _configure_standard_streams=module._configure_standard_streams)


def _child_close_observer(session):
    def observe(phase):
        write_once(Path(session.plan.root) / "evidence" / ("child-close-" + phase + ".json"),
            dict(schema="puella-s11-child-close-v1", plan=session.plan.fingerprint,
                 phase=phase, observed_at=session.clock()))
    return observe


def main():
    session = child_session(sys.stdin.buffer)
    arm_finalization = register_finalization(session)
    bindings = TrialBindings((sys.stdin, sys.stdout, sys.stderr), session)
    observer = _child_close_observer(session)
    result = assemble_entry(session.plan.launch, bindings=bindings, close_observer=observer)
    try:
        # Assembly and its final observer have returned; this marker's own I/O
        # and the caller/interpreter/OS return are still separate obligations.
        observer("entry_returned")
        arm_finalization()
    except BaseException:
        raise RuntimeError("irodori_close_evidence_failed") from None
    return result


if __name__ == "__main__":
    main()
