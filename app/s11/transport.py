"""S11 limits around the unchanged normal NativePeer and its creator."""
from pathlib import Path
from time import monotonic

from app.normal.irodori_launch import canonical, validate_launch_layout
from app.normal.native_peer import NativePeer, Win32Backend
from app.normal.tts_worker import TtsWorkerError
from .gate import require_live, refused, write_once
from .finalization import verify_finalization


class TrialSpec:
    def __init__(self, session):
        self.session = session
        self.launch = session.plan.launch

    def __getattr__(self, name):
        return getattr(self.launch, name)

    @property
    def environment(self):
        return self.session.plan.environment

    @property
    def command(self):
        entry = str(Path(__file__).with_name("entry.py").absolute())
        return (self.launch.interpreter, "-I", "-S", "-B", "-u", entry)

    @property
    def bootstrap_frame(self):
        if self.session.proof is None:
            refused()
        return canonical(self.session.proof) + b"\n"


class _Cancellation:
    def __init__(self, session, event):
        self.session, self.event = session, event

    def is_set(self):
        return self.session.cancelled or (self.event is not None and self.event.is_set())


class RestrictedPeer:
    def __init__(self, session, inner):
        self.session, self.inner = session, inner
        self._closed = False
        self._finalization_checked = False

    @property
    def returned(self):
        return self.inner.returned

    @property
    def usable(self):
        return not self._closed and not self.session.expired and self.inner.usable

    @property
    def historical_close_failure(self):
        return self.inner.historical_close_failure

    def request(self, frame, cancel_event=None):
        try:
            self.session.phase(frame)
            wire = getattr(self.session, "wire_frame", None)
            request = frame if wire is None else wire(frame)
            cancellation = _Cancellation(self.session, cancel_event)
            self.session.check_admission(cleanup=frame["type"] == "shutdown")
            reply = self.inner.request(request, cancellation)
            self.session.check()
            if reply.get("ok") is not True:
                refused("s11_worker_failed")
            observe = getattr(self.session, "observe_reply", None)
            if observe is not None:
                observe(frame, reply)
            return reply
        except BaseException:
            self.session.fail("s11_request_failed")
            self.inner.abort_and_wait()
            raise

    def abort_and_wait(self):
        # Cleanup remains available after deadline/fault; no new admission.
        return self.inner.abort_and_wait()

    def close(self):
        normal = False
        finalized = False
        try:
            if not self._closed:
                self._closed = True
                self.session.phase(dict(type="shutdown", id="parent-close"))
            result = self.inner.close()
            normal = True
            return result
        except BaseException:
            self.session.fail("s11_close_failed")
            raise
        finally:
            if getattr(self.inner, "close_observation_failed", False):
                self.session.close_evidence_failed = True
                # Native close has already returned/raised; evidence failure
                # cannot cancel a shutdown request that is still in progress.
                self.session.fail("s11_evidence_failed")
            if (normal and self.session.live and self.session.failure is None
                    and not self._finalization_checked and self.inner.returned
                    and not self.inner.historical_close_failure):
                self._finalization_checked = True
                try:
                    verify_finalization(self.session)
                    finalized = True
                except BaseException:
                    self.session.close_evidence_failed = True
                    self.session.fail("s11_evidence_failed")
            observe = getattr(self.session, "observe_peer_close", None)
            if observe is not None:
                observe(self, normal=normal, finalized=finalized)


def _close_observer(session):
    def observe(record):
        if record["phase"] == "abort_wait" and record["failure"] is not None:
            # The Native budget/fault is already known on its creator. Latch
            # before I/O while exact physical return still retains the owner.
            session.fail("s11_close_failed")
        try:
            write_once(Path(session.plan.root) / "evidence" /
                ("native-close-" + record["phase"] + ".json"),
                dict(schema="puella-s11-native-close-v1", plan=session.plan.fingerprint,
                     **record))
        except BaseException:
            session.close_evidence_failed = True
            raise
    return observe


def _allocate(session):
    with session._lock:
        session.check()
        session.check_admission()
        if getattr(session, "_peer_allocated", False):
            refused("s11_trial_consumed")
        session._peer_allocated = True
        session.close_evidence_failed = False
        write_once(Path(session.plan.root) / "evidence" / "worker.json",
                   dict(plan=session.plan.fingerprint, consumed=True))
        session.counts["worker"] = 1
        session.check_admission()


def trial_peer_factory(session, spec):
    require_live(session)
    if canonical(spec.record()) != canonical(session.plan.launch.record()):
        refused("s11_plan_mismatch")
    _allocate(session)
    wrapped = TrialSpec(session)
    def backend_factory(candidate):
        require_live(session)
        if candidate is not wrapped:
            refused()
        start_deadline = monotonic() + spec.timeouts.start
        def admitted():
            require_live(session)
            if monotonic() >= start_deadline:
                refused("s11_start_deadline")
            session.check_admission()
            return True
        validate_launch_layout(spec)
        from app.normal.native_peer import _load_win32_primitives
        return Win32Backend(wrapped, primitives=_load_win32_primitives(),
                            admission_check=admitted)
    return RestrictedPeer(session, NativePeer(wrapped, backend_factory=backend_factory,
        close_observer=_close_observer(session)))


def modelled_peer_factory(session, spec):
    """Offline seam: only the existing synthetic Native model is reachable."""
    if session.live or spec.model_id not in {"synthetic-a", "synthetic-b"}:
        refused()
    if canonical(spec.record()) != canonical(session.plan.launch.record()):
        refused("s11_plan_mismatch")
    _allocate(session)
    from app.normal.native_peer import ModelledBackend
    return RestrictedPeer(session, NativePeer(spec, backend_factory=ModelledBackend,
        close_observer=_close_observer(session)))
