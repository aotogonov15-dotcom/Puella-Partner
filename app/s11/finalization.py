"""固定CPython子の終了phase。観測はexact Native帰還の代替ではない。"""
import atexit
import math
import os
from pathlib import Path
import sys
import threading

from .gate import decode, read_bounded, safe_path, write_once


_OLD_PHASES = ("worker_returned", "dependencies_released", "runtime_released", "entry_returned")
_PHASES = ("thread_shutdown_entered", "atexit_entered", "atexit_tail")


def _thread_exit_registration():
    register = getattr(threading, "_register_atexit", None)
    if (sys.platform != "win32" or sys.implementation.name != "cpython"
            or sys.version_info[:2] != (3, 11) or not callable(register)):
        raise RuntimeError("s11_finalization_context_refused")
    return register


def register_finalization(session):
    """ML import前にtailを登録し、entry_returned後に呼ぶarmを返す。"""
    thread_register = _thread_exit_registration()
    root = Path(session.plan.root) / "evidence"
    plan, clock, writer, publish = session.plan.fingerprint, session.clock, write_once, os.rename
    regular_register = atexit.register
    state = dict(sequence=0, failed=False)

    def observe(phase):
        try:
            state["sequence"] += 1
            if state["failed"]:
                return
            pending = root / ("child-finalization-" + phase + ".pending")
            final = root / ("child-finalization-" + phase + ".json")
            writer(pending, dict(schema="puella-s11-finalization-v1", phase=phase,
                plan=plan, observed_at=clock(), sequence=state["sequence"]))
            # On fixed Windows os.rename cannot overwrite an existing final.
            # Final publication follows successful flush/fsync/close. No I/O
            # follows publication; a published record is independently readable.
            publish(pending, final)
        except BaseException:
            # A callback must not interrupt threading hooks, joins or atexit.
            # Missing final/pending records are rejected after physical return.
            state["failed"] = True

    try:
        regular_register(observe, "atexit_tail")
    except BaseException:
        raise RuntimeError("s11_finalization_registration_failed") from None

    def arm_late():
        try:
            thread_register(observe, "thread_shutdown_entered")
            regular_register(observe, "atexit_entered")
        except BaseException:
            raise RuntimeError("s11_finalization_registration_failed") from None

    return arm_late


def verify_finalization(session):
    """正常なexact帰還後にだけ、固定7phaseの正の観測を照合する。"""
    try:
        root = Path(session.plan.root) / "evidence"
        previous = None
        for phase in (*_OLD_PHASES, *_PHASES):
            new = phase in _PHASES
            prefix = "child-finalization-" if new else "child-close-"
            if new and safe_path(root / (prefix + phase + ".pending")).exists():
                raise ValueError()
            record = decode(read_bounded(root / (prefix + phase + ".json")))
            keys = {"schema", "phase", "plan", "observed_at"} | ({"sequence"} if new else set())
            schema = "puella-s11-finalization-v1" if new else "puella-s11-child-close-v1"
            if (type(record) is not dict or set(record) != keys or record["schema"] != schema
                    or record["phase"] != phase or record["plan"] != session.plan.fingerprint):
                raise ValueError()
            when = record["observed_at"]
            if (type(when) not in (int, float) or not math.isfinite(when) or when < 0
                    or (previous is not None and when < previous)):
                raise ValueError()
            previous = when
            if new and (type(record["sequence"]) is not int
                    or record["sequence"] != _PHASES.index(phase) + 1):
                raise ValueError()
    except BaseException:
        raise ValueError("s11_finalization_evidence_failed") from None
