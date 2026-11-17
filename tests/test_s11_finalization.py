"""固定phaseとpublicationのFake検証。実依存・実終了hookを起動しない。"""
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


OLD_PHASES = ("worker_returned", "dependencies_released", "runtime_released", "entry_returned")
NEW_PHASES = ("thread_shutdown_entered", "atexit_entered", "atexit_tail")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    module = importlib.import_module("app.s11.finalization")
    regular, threads = [], []
    def register(target, *args):
        regular.append((target, args))
        return target
    def register_thread(target, *args):
        threads.append((target, args))
    monkeypatch.setattr(module, "atexit", SimpleNamespace(register=register))
    monkeypatch.setattr(module, "_thread_exit_registration", lambda: register_thread)
    root = tmp_path / "trial"
    (root / "evidence").mkdir(parents=True)
    session = SimpleNamespace(plan=SimpleNamespace(root=str(root), fingerprint="a" * 64),
        clock=lambda: 12.5, live=True, failure=None, close_evidence_failed=False, phase=lambda frame: None)
    def fail(code):
        session.failure = session.failure or code
    session.fail = fail
    for phase in OLD_PHASES:
        (root / "evidence" / ("child-close-" + phase + ".json")).write_text(json.dumps(dict(
            schema="puella-s11-child-close-v1", phase=phase, plan="a" * 64, observed_at=12.5)), encoding="utf-8")
    return module, session, regular, threads


def run_callbacks(callbacks):
    for callback, args in reversed(callbacks):
        callback(*args)


def publish(setup):
    module, session, regular, threads = setup
    arm = module.register_finalization(session)
    arm()
    run_callbacks(threads)
    run_callbacks(regular)


@pytest.mark.parametrize("stage", ["early", "late-thread", "late-regular"])
def test_registration_failures_surface_fixed_error_without_real_hooks(setup, monkeypatch, stage):
    import traceback
    module, session, regular, threads = setup
    def unavailable(*args):
        raise SystemExit("private registration detail")
    def register(target, *args):
        if stage == "early" or (stage == "late-regular" and regular):
            unavailable()
        regular.append((target, args))
        return target
    monkeypatch.setattr(module, "atexit", SimpleNamespace(register=register))
    if stage == "late-thread":
        monkeypatch.setattr(module, "_thread_exit_registration", lambda: unavailable)
    with pytest.raises(RuntimeError, match="^s11_finalization_registration_failed$") as caught:
        arm = module.register_finalization(session)
        arm()
    assert caught.value.__suppress_context__
    assert "private registration detail" not in "".join(traceback.format_exception(caught.value))
    assert len(regular) == (0 if stage == "early" else 1)
    assert len(threads) == (1 if stage == "late-regular" else 0)


def test_callbacks_publish_actual_order_with_same_tick_and_keep_no_session(setup):
    module, session, regular, threads = setup
    import weakref
    class Session:
        pass
    detached = Session()
    detached.plan, detached.clock = session.plan, session.clock
    reference = weakref.ref(detached)
    arm = module.register_finalization(detached)
    del detached
    assert reference() is None
    arm()
    run_callbacks(threads)
    run_callbacks(regular)
    module.verify_finalization(session)
    for sequence, phase in enumerate(NEW_PHASES, 1):
        record = json.loads((Path(session.plan.root) / "evidence" /
            ("child-finalization-" + phase + ".json")).read_text(encoding="utf-8"))
        assert record == dict(schema="puella-s11-finalization-v1", phase=phase,
            plan="a" * 64, observed_at=12.5, sequence=sequence)


@pytest.mark.parametrize("stage", ["fsync", "close"])
@pytest.mark.parametrize("interruption", [OSError, KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("target_phase", NEW_PHASES)
def test_complete_pending_bytes_do_not_publish_on_writer_failure_and_cleanup_continues(
        setup, monkeypatch, stage, interruption, target_phase):
    module, session, regular, threads = setup
    from app.s11 import gate
    progress = []
    threads.append((lambda: progress.append("other-thread-hook"), ()))
    arm = module.register_finalization(session)
    regular.append((lambda: progress.append("other-atexit-hook"), ()))
    def unavailable(*args):
        raise interruption("private observer failure")
    if stage == "fsync":
        original_fsync, count = gate.os.fsync, [0]
        def synced(fd):
            count[0] += 1
            if count[0] == NEW_PHASES.index(target_phase) + 1:
                unavailable()
            original_fsync(fd)
        monkeypatch.setattr(gate.os, "fsync", synced)
    else:
        original = Path.open
        class FailedClose:
            def __init__(self, stream):
                self.stream = stream
            def __enter__(self):
                return self.stream
            def __exit__(self, *args):
                self.stream.close()
                unavailable()
        def opened(path, *args, **kwargs):
            stream = original(path, *args, **kwargs)
            fail = path.name == "child-finalization-" + target_phase + ".pending" and args and args[0] == "xb"
            return FailedClose(stream) if fail else stream
        monkeypatch.setattr(Path, "open", opened)
    arm()
    run_callbacks(threads)
    progress.append("non-daemon-join-stage")
    run_callbacks(regular)
    assert progress == ["other-thread-hook", "non-daemon-join-stage", "other-atexit-hook"]
    pending = Path(session.plan.root) / "evidence" / ("child-finalization-" + target_phase + ".pending")
    assert json.loads(pending.read_text(encoding="utf-8"))["sequence"] == NEW_PHASES.index(target_phase) + 1
    assert len(list(pending.parent.glob("child-finalization-*.json"))) == NEW_PHASES.index(target_phase)
    with pytest.raises(ValueError, match="^s11_finalization_evidence_failed$"):
        module.verify_finalization(session)


@pytest.mark.parametrize("platform,implementation,version,available", [
    ("linux", "cpython", (3, 11), True),
    ("win32", "pypy", (3, 11), True),
    ("win32", "cpython", (3, 12), True),
    ("win32", "cpython", (3, 11), False),
])
def test_context_guard_rejects_other_interpreters_before_registration(
        monkeypatch, platform, implementation, version, available):
    module = importlib.import_module("app.s11.finalization")
    monkeypatch.setattr(module, "sys", SimpleNamespace(platform=platform,
        implementation=SimpleNamespace(name=implementation), version_info=version))
    monkeypatch.setattr(module, "threading", SimpleNamespace(
        _register_atexit=(lambda *args: None) if available else None))
    with pytest.raises(RuntimeError, match="^s11_finalization_context_refused$"):
        module._thread_exit_registration()


def test_published_tail_is_readable_if_rename_completed_before_error(setup, monkeypatch):
    module, session, regular, threads = setup
    original = module.os.rename
    def published(pending, final):
        original(pending, final)
        if final.name == "child-finalization-atexit_tail.json":
            raise KeyboardInterrupt("synthetic post-publication error")
    monkeypatch.setattr(module, "os", SimpleNamespace(rename=published))
    publish(setup)
    module.verify_finalization(session)


@pytest.mark.parametrize("fault", ["missing", "pending", "malformed", "wrong-plan", "bool-time", "nan-time", "negative-time", "backwards-time", "bool-sequence", "sequence", "extra", "old-missing"])
def test_validator_rejects_incomplete_or_conflicting_evidence(setup, fault):
    module, session, regular, threads = setup
    publish(setup)
    root = Path(session.plan.root) / "evidence"
    path = root / "child-finalization-atexit_entered.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    if fault == "missing":
        path.unlink()
    elif fault == "pending":
        path.with_suffix(".pending").write_text("{}", encoding="utf-8")
    elif fault == "malformed":
        path.write_text("{", encoding="utf-8")
    elif fault == "old-missing":
        (root / "child-close-entry_returned.json").unlink()
    else:
        if fault == "wrong-plan": record["plan"] = "b" * 64
        elif fault == "bool-time": record["observed_at"] = True
        elif fault == "nan-time": record["observed_at"] = float("nan")
        elif fault == "negative-time": record["observed_at"] = -1.0
        elif fault == "backwards-time": record["observed_at"] = 12.0
        elif fault == "bool-sequence": record["sequence"] = True
        elif fault == "sequence": record["sequence"] = 1
        elif fault == "extra": record["private"] = "must not be adopted"
        path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="^s11_finalization_evidence_failed$"):
        module.verify_finalization(session)


def test_real_callback_invocation_order_not_fixed_phase_numbers(setup):
    module, session, regular, threads = setup
    arm = module.register_finalization(session)
    arm()
    run_callbacks(regular)
    run_callbacks(threads)
    with pytest.raises(ValueError, match="^s11_finalization_evidence_failed$"):
        module.verify_finalization(session)


@pytest.mark.parametrize("normal,returned,historical,live,prior_failure,expect_checked", [
    (True, True, False, True, None, True),
    (False, True, False, True, None, False),
    (True, False, False, True, None, False),
    (True, True, True, True, None, False),
    (True, True, False, False, None, False),
    (True, True, False, True, "s11_request_failed", False),
])
def test_parent_validates_once_only_for_normal_live_pass_candidate(
        setup, monkeypatch, normal, returned, historical, live, prior_failure, expect_checked):
    module, session, regular, threads = setup
    from app.s11 import transport
    calls = []
    session.live, session.failure = live, prior_failure
    monkeypatch.setattr(transport, "verify_finalization", lambda candidate: calls.append(candidate))
    def close():
        if not normal:
            raise RuntimeError("synthetic close failure")
    inner = SimpleNamespace(close=close, returned=returned, historical_close_failure=historical)
    peer = transport.RestrictedPeer(session, inner)
    if normal:
        peer.close()
        peer.close()
    else:
        with pytest.raises(RuntimeError): peer.close()
    assert calls == ([session] if expect_checked else [])
    assert session.failure == (prior_failure or (None if normal else "s11_close_failed"))


def test_missing_finalization_markers_latch_evidence_failure_after_exact_close(setup):
    module, session, regular, threads = setup
    from app.s11.transport import RestrictedPeer
    inner = SimpleNamespace(close=lambda: None, returned=True, historical_close_failure=False)
    peer = RestrictedPeer(session, inner)
    peer.close()
    assert session.failure == "s11_evidence_failed" and session.close_evidence_failed
    assert inner.returned
    publish(setup)
    peer.close()
    assert session.failure == "s11_evidence_failed"


@pytest.mark.parametrize("fault", ["none", "missing", "tail-write"])
def test_finalization_proof_gate_controls_operator_verdict_after_normal_modelled_return(
        setup, qapp, tmp_path, monkeypatch, fault):
    from dataclasses import replace
    from app.normal.irodori_launch import synthetic_launch_spec
    from app.s11.gate import TrialPlan, TrialSession
    from app.s11.operator import _run
    from app.s11.transport import modelled_peer_factory
    module, _, regular, threads = setup
    root = tmp_path / "operator-trial"
    launch = replace(synthetic_launch_spec(output_root=root / "chat/audio"), work_root=str(root / "runtime"))
    plan = TrialPlan(launch, str(root), (),
        dict(name="synthetic GPU", uuid="synthetic-uuid", pci_bus_id="synthetic-pci"))
    session = TrialSession(plan, live=False)
    session.initialize()
    original_writer = module.write_once
    def writer(path, record):
        original_writer(path, record)
        if fault == "tail-write" and path.name == "child-finalization-atexit_tail.pending":
            raise OSError("synthetic error after complete pending bytes")
    monkeypatch.setattr(module, "write_once", writer)
    peers = []
    def factory(spec):
        # Only the explicit ModelledBackend seam is used. Fake live state enables
        # the proof gate; no approval or real Native factory is constructed.
        peer = modelled_peer_factory(session, spec)
        original_close = peer.inner.close
        def close():
            original_close()
            for phase in OLD_PHASES:
                original_writer(root / "evidence" / ("child-close-" + phase + ".json"),
                    dict(schema="puella-s11-child-close-v1", phase=phase,
                         plan=plan.fingerprint, observed_at=0.0))
            if fault != "missing":
                arm = module.register_finalization(session)
                arm()
                run_callbacks(threads)
                run_callbacks(regular)
        peer.inner.close = close
        peers.append(peer)
        session.live = True
        return peer
    result = _run(session, factory)
    assert len(peers) == 1 and peers[0].returned and not peers[0].historical_close_failure
    assert result["state"] == ("PASS" if fault == "none" else "UNKNOWN")
    assert result["failure"] == (None if fault == "none" else "s11_evidence_failed")
    assert result["closure"]["evidence_failed"] is (fault != "none")
    assert all(result["closure"][key] for key in ("audio_closed", "controller_closed", "storage_closed"))
    assert json.loads((root / "evidence/result.json").read_text(encoding="utf-8"))["state"] == result["state"]
