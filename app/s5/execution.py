"""Bounded connection wiring. Defaults are CLOSED and do not acquire a key."""
from dataclasses import replace
import json
import os
from pathlib import Path

from app.llm.http_client import HttpResponsesClient
from app.llm.http_transport import ControlledHTTPTransport
from app.llm.responses import LLMFailure
from app.s1.controller import ConversationController
from app.s1.storage import Sandbox
from app.s4.runner import OfflineTrial, _TrialTransport
from app.s4.plan import TrialPlan, TrialFailure
from .credentials import WindowsUserSessionCredentials, WINDOWS_USER_SOURCE
from .gate import ApprovedRun, _Session, current_session, PLAN_SHA256

CLAIM_NAME = "s5-trial-claim.json"


class _ExecutionPlan:
    """Retain the S4 wire plan/hash; identify S5's provider honestly in storage."""
    def __init__(self):
        self.fixed = TrialPlan()

    def __getattr__(self, name):
        return getattr(self.fixed, name)

    def request(self, index):
        return replace(self.fixed.request(index), provider="openai")

    def matches(self, request, index):
        return request.provider == "openai" and self.fixed.matches(
            replace(request, provider="openai-http-offline"), index)


class _S5Controller(ConversationController):
    @property
    def provider_label(self):
        return "OpenAI HTTP / S5限定試験"


class _S5Client(HttpResponsesClient):
    """A registry handle with failed close is owned until explicit cleanup."""
    def _close(self, retry):
        pending = False
        source = self.credential_source
        if source.pending_close:
            if retry:
                try:
                    source.retry_close()
                except Exception:
                    pending = True
            else:
                pending = True
        try:
            super()._close(retry)
        except Exception:
            pending = True
        if pending or source.pending_close:
            raise RuntimeError("credential_or_http_close_unconfirmed") from None


class _S5Transport(_TrialTransport):
    def assert_streams_closed(self):
        super().assert_streams_closed()
        assertion = getattr(self.backend.inner, "assert_resources_closed", None)
        if assertion is not None:
            assertion()

    @property
    def closed(self):
        if not super().closed:
            return False
        try:
            self.assert_streams_closed()
        except Exception:
            return False
        return True


class _Trial(OfflineTrial):
    _provider = "openai"
    _controller_type = _S5Controller

    def __init__(self, target, session, *, registry_factory=None, backend_factory=None,
                 storage=None, close_timeout=2.0):
        self.session = session
        self._mode = "s5-live" if session.live else "s5-offline"
        self._registry_factory = registry_factory
        super().__init__(target, plan=_ExecutionPlan(), backend_factory=backend_factory,
                         storage=storage, close_timeout=close_timeout)

    def _claim_target(self, target):
        self.session.require()
        if (type(target) is not Sandbox or not target.new
                or target.root != Path(self.session.record.sandbox)):
            raise TrialFailure()
        try:
            with (target.root / CLAIM_NAME).open("x", encoding="utf-8") as output:
                json.dump({"mode": self._mode, "execution_sha": self.session.record.execution_sha,
                           "plan_sha256": PLAN_SHA256, "max_posts": 2}, output)
                output.flush()
                os.fsync(output.fileno())
        except (OSError, ValueError, TypeError):
            raise TrialFailure() from None

    def _create_credentials(self):
        return WindowsUserSessionCredentials(self.session.require,
                                              registry_factory=self._registry_factory)

    def _transport(self, control, backend, reservation):
        return _S5Transport(control, backend, self.budget, reservation)

    def _client(self, options, *, transport_factory):
        self.session.require()
        return _S5Client(options, credential_source=self.credentials,
                         transport_factory=transport_factory)

    def _closed(self):
        # Close the capability before synchronous finished/summary observers.
        self.session.close()
        super()._closed()

    def summary(self):
        return {**super().summary(), "credential_source": WINDOWS_USER_SOURCE,
                "execution_sha": self.session.record.execution_sha,
                "native_construction_unconfirmed": any(getattr(backend, "construction_failed", False) for backend in self.backends),
                "live_gate": "ACTIVE_ONCE" if self.session.live and not self.session.closed else "CLOSED"}


def _live_backend(index, control):
    # Deferred import/construction; no default socket backend exists before grant.
    from .network import WitnessedNativeBackend
    control.check()
    return WitnessedNativeBackend()


def _build_trial(session, *, registry_factory=None, backend_factory=None,
                 storage=None, close_timeout=2.0):
    session.start()  # Burns one attempt before filesystem/credential/backend I/O.
    try:
        target = Sandbox.prepare(session.record.sandbox, create=True)
        def backend(index, control):
            session.require()
            return (backend_factory or _live_backend)(index, control)
        return _Trial(target, session, registry_factory=registry_factory, backend_factory=backend,
                      storage=storage, close_timeout=close_timeout)
    except BaseException:
        session.close()
        raise


def create_approved_trial():
    # No options, CLI/env switches, old source grants, registry or filesystem first.
    return _build_trial(current_session())


class _SyntheticRegistry:
    HKEY_CURRENT_USER = "synthetic-hkcu"
    KEY_QUERY_VALUE = 1
    REG_SZ = 1
    @staticmethod
    def OpenKey(root, path, reserved, access):
        return object()
    @staticmethod
    def QueryValueEx(handle, name):
        return "synthetic-s5-private-token", 1
    @staticmethod
    def CloseKey(handle):
        pass


def create_rehearsal(sandbox, *, backend_factory=None, storage=None, close_timeout=2.0):
    from datetime import date
    from app.llm.http_offline import SyntheticBackend
    # Synthetic-only authorization simulation; it never sets the live gate.
    record = ApprovedRun("0"*40, PLAN_SHA256, str(Path(sandbox).absolute()), date.today(),
                         True, True, True)
    session = _Session(record, live=False, state_reader=lambda: ("0"*40, True))
    return _build_trial(session, registry_factory=_SyntheticRegistry,
                        backend_factory=backend_factory or (lambda index, control: SyntheticBackend()),
                        storage=storage, close_timeout=close_timeout)
