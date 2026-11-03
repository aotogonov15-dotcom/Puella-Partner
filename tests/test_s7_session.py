"""Normal-session revocation at credential/native boundaries; all I/O synthetic."""
from threading import Event, Thread
from time import monotonic
import builtins
import os
import socket

import pytest

from app.llm.control import StreamControl
from app.llm.responses import LLMFailure
from app.normal.runtime import Runtime
from app.normal.session_runtime import SessionRuntime
from app.s5.network import WitnessedNativeBackend, NativeConstructionUnconfirmed


class Registry:
    HKEY_CURRENT_USER = object()
    KEY_QUERY_VALUE = 1
    REG_SZ = 1

    def __init__(self, stage=None, entered=None, release=None):
        self.stage, self.entered, self.release = stage, entered, release
        self.opens = self.reads = self.closes = 0
        self.handle = object()
        self.close_fault = False

    def block(self, stage):
        if self.stage == stage:
            self.entered.set()
            assert self.release.wait(3), "synthetic operation was not released"

    def OpenKey(self, *args):
        self.opens += 1
        self.block("open")
        return self.handle

    def QueryValueEx(self, handle, name):
        assert handle is self.handle and name == "OPENAI_API_KEY"
        self.reads += 1
        self.block("query")
        return "synthetic-session-private-token", self.REG_SZ

    def CloseKey(self, handle):
        assert handle is self.handle
        self.closes += 1
        self.block("close")
        if self.close_fault:
            raise OSError("synthetic close")


@pytest.fixture(autouse=True)
def no_real_io(monkeypatch):
    original = builtins.__import__
    def imported(name, *args, **kwargs):
        if name == "winreg":
            raise AssertionError("real registry forbidden")
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", imported)
    def denied(*args, **kwargs):
        raise AssertionError("real native I/O forbidden")
    for name in ("create_connection", "getaddrinfo", "gethostbyname"):
        monkeypatch.setattr(socket, name, denied)
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    import app.normal.session_runtime as implementation
    monkeypatch.setattr(implementation, "WitnessedNativeBackend", denied)


def runtime(registry=None, backend=None):
    registry = Registry() if registry is None else registry
    return SessionRuntime(registry_factory=lambda: registry,
                          backend_factory=backend or (lambda request, control: None))


def bound(session, cancelled=None):
    return session.bind_request(session.require, Event() if cancelled is None else cancelled)


def test_construction_and_enable_do_not_discover_credentials_or_create_backend():
    touched = []
    session = SessionRuntime(registry_factory=lambda: touched.append("key"),
                             backend_factory=lambda *args: touched.append("backend"))
    assert not session.enabled and not touched
    with pytest.raises(LLMFailure):
        session.require()
    session.activate()
    assert session.enabled and not touched
    session.deactivate()
    with pytest.raises(LLMFailure):
        session.require()
    with pytest.raises(LLMFailure):
        Runtime().require()
    assert touched == []


@pytest.mark.parametrize("stage", ["open", "query", "close"])
def test_disable_and_reenable_cannot_publish_delayed_old_credential(stage):
    entered, release = Event(), Event()
    registry = Registry(stage, entered, release)
    session = runtime(registry)
    session.activate()
    old_guard = bound(session)
    source = session.source(old_guard)
    outcomes = []
    def acquire():
        try:
            credential = source()
            credential.clear()
            outcomes.append("published")
        except LLMFailure:
            outcomes.append("rejected")
    thread = Thread(target=acquire)
    thread.start()
    try:
        assert entered.wait(3)
        session.deactivate()
        session.activate()  # A fresh session cannot revive the old request.
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and outcomes == ["rejected"]
    assert registry.reads == (0 if stage == "open" else 1)
    source.close()
    assert source.closed and not source.pending_close
    assert registry.closes == 1
    assert not source.inner._buffer


def test_request_stop_denies_old_source_but_does_not_revoke_session():
    registry = Registry()
    session = runtime(registry)
    cancelled = Event()
    session.activate()
    old = session.source(bound(session, cancelled))
    cancelled.set()
    with pytest.raises(LLMFailure):
        old()
    old.close()
    assert registry.opens == registry.reads == 0 and session.enabled
    fresh = session.source(bound(session))
    credential = fresh()
    credential.clear()
    fresh.close()
    assert registry.reads == 1 and fresh.closed


def test_disabled_credential_handle_cleanup_retries_same_handle_without_new_read():
    registry = Registry()
    registry.close_fault = True
    session = runtime(registry)
    session.activate()
    source = session.source(bound(session))
    with pytest.raises(LLMFailure):
        source()
    assert source.pending_close and registry.reads == 1
    session.deactivate()
    registry.close_fault = False
    source.retry_close()
    assert source.closed and not source.pending_close
    assert registry.opens == registry.reads == 1 and registry.closes == 2


def test_revoked_epoch_blocks_fresh_connect_and_existing_stream_write_but_allows_close():
    from app.llm.http_offline import SyntheticBackend
    backend = SyntheticBackend()
    session = runtime(backend=lambda *args: backend)
    session.activate()
    guard = bound(session)
    control = StreamControl(Event(), monotonic()+10)
    owner = session.backend_for(None, control, guard)
    stream = owner.connect_tcp("api.openai.com", 443)
    session.deactivate()
    session.activate()
    with pytest.raises(LLMFailure):
        stream.write(b"synthetic")
    with pytest.raises(LLMFailure):
        owner.connect_tcp("api.openai.com", 443)
    stream.close()
    assert len(backend.streams) == 1 and backend.streams[0].closed
    assert backend.streams[0].writes == []


def test_native_construction_failure_remains_unknown_after_disable():
    class FailedNative:
        def connect_tcp(self, *args, **kwargs):
            raise OSError("synthetic construction failure; no real resource")
    witness = WitnessedNativeBackend(inner=FailedNative())
    session = runtime(backend=lambda *args: witness)
    session.activate()
    control = StreamControl(Event(), monotonic()+10)
    owner = session.backend_for(None, control, bound(session))
    with pytest.raises(OSError):
        owner.connect_tcp("api.openai.com", 443)
    session.deactivate()
    assert owner.construction_failed
    with pytest.raises(NativeConstructionUnconfirmed):
        owner.assert_resources_closed()
