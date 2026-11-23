"""S11/S27の終了証拠を完全なファイルとして公開・照合する。"""
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re

from app.normal.irodori_launch import canonical
from app.normal.tts_worker import TtsWorkerError

from .gate import (MANAGED_REFERENCE_GUI_PROOF_SCHEMA, MAX_PLAN, REFERENCE_GUI_PROOF_SCHEMA, TrialPlan,
                   decode, is_tail_plan, read_bounded, refused, safe_path)


PLAYBACK_COMPLETION = (("started", ""), ("terminal", "completed"), ("released", ""))


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _move_file = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
    _move_file.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    _move_file.restype = wintypes.BOOL
    _MOVEFILE_WRITE_THROUGH = 8


def record_bytes(value):
    raw = canonical(value) + b"\n"
    if len(raw) > MAX_PLAN:
        refused("s11_record_refused")
    return raw


def _publish(staging, path):
    if os.name == "nt":
        # Same directory, no REPLACE_EXISTING or COPY_ALLOWED.
        if not _move_file(str(staging), str(path), _MOVEFILE_WRITE_THROUGH):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        os.link(staging, path)  # Exclusive destination on non-Windows hosts.
        staging.unlink()


@contextmanager
def prepared_record(path, value):
    raw = record_bytes(value)
    path = safe_path(path)
    staging = safe_path(path.with_suffix(".pending"))
    # Acquire exclusively before taking responsibility for deleting staging.
    stream = staging.open("xb")
    published = False
    try:
        with stream:
            if stream.write(raw) != len(raw):
                raise OSError("s11_evidence_short_write")
            stream.flush()
            os.fsync(stream.fileno())
        if read_bounded(staging) != raw:
            refused("s11_final_evidence_unconfirmed")
        staged_identity = staging.stat()

        def publish():
            nonlocal published
            try:
                _publish(staging, path)
            except BaseException:
                # A move may have completed before an interruption was
                # reported. Confirm only this staging file's exact result.
                try:
                    staging.lstat()
                except FileNotFoundError:
                    final_identity = path.stat()
                    if (os.path.samestat(staged_identity, final_identity)
                            and read_bounded(path) == raw):
                        published = True
                        return
                raise
            published = True

        yield publish
    finally:
        if not published:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                pass  # A pending file grants no verdict and is never reused.


def publish_record(path, value):
    with prepared_record(path, value) as publish:
        publish()


def verify_pass_evidence(plan, operator_result):
    """Return a committed result and its closure, or refuse incomplete evidence."""
    from .gui_gate import GuiPlaybackPlan
    code = "s11_final_evidence_unconfirmed"
    schema = getattr(plan, "proof_schema", None)
    managed = schema == MANAGED_REFERENCE_GUI_PROOF_SCHEMA
    reference = schema in (REFERENCE_GUI_PROOF_SCHEMA, MANAGED_REFERENCE_GUI_PROOF_SCHEMA)
    if managed:
        from .managed_reference_gate import RESULT_PREFIX, ManagedReferenceGuiPlan
        if type(plan) is not ManagedReferenceGuiPlan:
            refused(code)
    elif reference:
        from .reference_gate import ReferenceGuiPlan
        if type(plan) is not ReferenceGuiPlan:
            refused(code)
    elif type(plan) not in (TrialPlan, GuiPlaybackPlan) and not is_tail_plan(plan):
        refused(code)
    gui = reference or type(plan) is GuiPlaybackPlan
    prefix = "puella-s27-gui" if type(plan) is GuiPlaybackPlan else "puella-s11"
    evidence = Path(plan.root) / "evidence"
    counts = dict(start=1, worker=1, preload=1, claim_character=1, generate=1, shutdown=1)
    if gui:
        counts["playback"] = 1
    if reference:
        prefix = RESULT_PREFIX if managed else "puella-s38-reference-gui"
        counts["prepare_voice"] = 1

    try:
        if any(evidence.glob("*.pending")):
            refused(code)
        result_raw = read_bounded(evidence / "result.json")
        closure_raw = read_bounded(evidence / "closure.json")
        result, closure = decode(result_raw), decode(closure_raw)
        if (type(result) is not dict or type(closure) is not dict
                or result_raw != record_bytes(result) or closure_raw != record_bytes(closure)
                or result["closure_sha256"] != sha256(closure_raw).hexdigest()
                or canonical(operator_result) != canonical(dict(result, closure=closure))
                or type(result["close_wait_observed"]) is not bool
                or type(result["live"]) is not bool):
            refused(code)

        common = dict(plan=plan.fingerprint, state="PASS", failure=None, deadline_exceeded=False,
                      counts=counts, close_wait_observed=result["close_wait_observed"])
        expected_result = dict(common, schema=prefix + "-result-v1", normal_exit=True,
                               owner_retained=False, accepted_turns=1, synthetic_generation_count=1,
                               sink_receipts=1, real_playback=int(gui and result["live"]))
        expected_closure = dict(common, schema=prefix + "-closure-v1", evidence_failed=False,
                                controller_closed=True, storage_closed=True, audio_closed=True)
        if gui:
            events = result["playback_events"]
            if type(events) is not list or not events:
                refused(code)
            playback_id = events[0]["playback_id"]
            if type(playback_id) is not str or not playback_id:
                refused(code)
            expected_events = [
                dict(kind=kind, playback_id=playback_id, outcome=outcome)
                for kind, outcome in (("admitted", ""), *PLAYBACK_COMPLETION)
            ]
            if events != expected_events:
                refused(code)
            playback = dict(real_playback=expected_result["real_playback"],
                            simulated_playback_started=int(not result["live"]),
                            playback_events=events, sink_receipts=1)
            expected_result.update(playback, device_id_hex=plan.device_id_hex, gain=plan.gain,
                                   main_count=1, playback_observation="first_verdict_snapshot",
                                   subjective_hearing="UNCONFIRMED")
            expected_closure.update(playback)
        for record, expected in ((result, expected_result), (closure, expected_closure)):
            if canonical({key: record[key] for key in expected}) != canonical(expected):
                refused(code)

        if reference:
            records = [decode(read_bounded(evidence / f"reference-{kind}.json"))
                       for kind in ("prepare_voice", "generate")]
            revision = records[0]["reference_revision"]
            bound = dict(plan=plan.fingerprint, reference_sha256=plan.reference_file.sha256, reference_revision=revision)
            if records != [bound, bound] or type(revision) is not str or re.fullmatch("[0-9a-f]{64}", revision) is None:
                refused(code)
        if managed:
            stored = decode(read_bounded(evidence / "registered-source.json"))
            if canonical(stored) != canonical(plan.registered_evidence()):
                refused(code)
            plan.verify_registered()

        receipts = result["wav_metadata"]
        if type(receipts) is not list or len(receipts) != 1:
            refused(code)
        receipt = receipts[0]
        if (type(receipt) is not dict or type(receipt["file_bytes"]) is not int
                or receipt["file_bytes"] <= 44 or type(receipt["sha256"]) is not str
                or re.fullmatch("[0-9a-f]{64}", receipt["sha256"]) is None):
            refused(code)
        if is_tail_plan(plan):
            from .audio_tail import verify_tail_evidence
            tail_sha256 = closure["audio_tail_sha256"]
            if type(tail_sha256) is not str or re.fullmatch("[0-9a-f]{64}", tail_sha256) is None:
                refused(code)
            verify_tail_evidence(plan, receipt, expected_sha256=tail_sha256)
    except (OSError, KeyError, TypeError, ValueError, RecursionError, TtsWorkerError):
        refused(code)
    return result, closure
