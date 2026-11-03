"""Session use through the same S1 owner, with delayed synthetic registry I/O."""
from dataclasses import replace
from threading import Event
import pytest

from app.normal.controller import synthetic_backend
from app.normal.session_runtime import SessionRuntime
from test_normal_controller import normal, no_native_io, settle, rows
from test_s1_gui import wait
from test_s7_session import Registry


def session(registry=None, backend=synthetic_backend):
    registry = Registry() if registry is None else registry
    return SessionRuntime(registry_factory=lambda: registry, backend_factory=backend)


def test_normal_session_multi_turn_disable_settings_switch_and_restart(qapp, normal):
    registry = Registry()
    requests = []
    def backend(request, control):
        requests.append(request)
        return synthetic_backend(request, control)
    runtime = session(registry, backend)
    c = normal(mode="openai", runtime=runtime)
    assert c.api_access_state == "closed" and not c.can_send and registry.reads == 0
    assert c.enable_api() and c.api_access_state == "enabled" and registry.reads == 0
    for text in ("synthetic one", "synthetic two"):
        assert c.send(text)
        settle(qapp, c)
    assert [len(r.history) for r in requests] == [0, 1]
    c.disable_api()
    assert not c.can_send and not runtime.enabled
    assert c.enable_api()
    assert c.apply_preferences(replace(c.preferences, llm=replace(c.llm_settings, max_output_tokens=64)))
    assert not c.api_enabled and not runtime.enabled
    first = c.snapshot.selected
    other = next(x.id for x in c.snapshot.conversations if x.id != first)
    assert c.switch(other)
    settle(qapp, c)
    assert c.enable_api() and c.send("synthetic other")
    settle(qapp, c)
    assert len(requests[-1].history) == 0
    root = c.storage.target.root
    c.begin_close()
    wait(qapp, lambda: c.state == "closed")
    assert not runtime.enabled
    restarted = normal(mode="openai", runtime=session(), path=root, create=False)
    assert restarted.llm_settings.max_output_tokens == 64 and not restarted.api_enabled
    assert restarted.switch(first)
    settle(qapp, restarted)
    assert len(restarted.snapshot.history) == 2 and not restarted.can_send


def test_stop_during_openkey_does_not_read_value_or_publish_a_response(qapp, normal):
    entered, release = Event(), Event()
    registry = Registry("open", entered, release)
    c = normal(mode="openai", runtime=session(registry))
    normal.releases.append(release.set)
    assert c.enable_api() and c.send("synthetic delayed key")
    wait(qapp, entered.is_set, timeout=3)
    c.stop()
    release.set()
    settle(qapp, c)
    assert registry.reads == 0 and registry.closes == 1
    assert rows(c)[0][0] == "CANCELLED" and rows(c)[0][2] is None
    assert c.api_enabled  # Stop only affects this request; later manual send allowed.


@pytest.mark.parametrize("when", ["idle", "after_final"])
def test_resume_revokes_permission_even_without_cancellable_active_generation(qapp, normal, when):
    runtime = session()
    c = normal(mode="openai", runtime=runtime)
    observed = []
    if when == "after_final":
        write_result = c._write_result
        def after_saved(purpose, result):
            write_result(purpose, result)
            if purpose == "terminal" and result.outcome == "committed" and not observed:
                assert c.active.terminal_saved
                observed.append(c.active.terminal.status)
                c.interrupt_resume()
        c._write_result = after_saved
    assert c.enable_api() and c.send("synthetic resume")
    settle(qapp, c)
    if when == "after_final":
        assert observed == ["SUCCEEDED"] and rows(c)[0][0] == "SUCCEEDED"
    else:
        assert c.active is None
        c.interrupt_resume()
    assert not c.api_enabled and not runtime.enabled and not c.can_send
    assert c.enable_api() and c.send("synthetic after renewed consent")
    settle(qapp, c)
    assert len(rows(c)) == 2


def test_wrong_thread_close_does_not_mutate_gui_permission_or_owner_state(qapp, normal):
    from threading import Thread
    runtime = session()
    c = normal(mode="openai", runtime=runtime)
    assert c.enable_api()
    revision = c.api_access_revision
    errors = []
    def wrong_thread():
        try:
            c.begin_close()
        except RuntimeError:
            errors.append("wrong_owner")
    worker = Thread(target=wrong_thread)
    worker.start()
    worker.join(3)
    assert not worker.is_alive() and errors == ["wrong_owner"]
    assert c.api_enabled and runtime.enabled and not c.closing
    assert c.api_access_revision == revision


def test_unsaved_final_and_http_close_fault_revoke_independently_and_salvage_without_resend(qapp, normal):
    from app.llm.http_offline import SyntheticBackend, SyntheticNetworkStream
    from app.s1.model import TerminalWrite
    faults = {"save": True, "close": True}
    registry = Registry()
    backends = []
    class Stream(SyntheticNetworkStream):
        def close(self):
            if faults["close"]:
                raise OSError("synthetic close held")
            super().close()
    class Backend(SyntheticBackend):
        def connect_tcp(self, *args, **kwargs):
            stream = Stream(self.wire)
            self.streams.append(stream)
            return stream
    def backend(request, control):
        base = synthetic_backend(request, control)
        value = Backend()
        value.wire = base.wire
        backends.append(value)
        return value
    def hook(stage, command, connection):
        if stage == "before_commit" and isinstance(command, TerminalWrite) and faults["save"]:
            raise OSError("synthetic final save held")
    normal.releases.append(lambda: faults.update(save=False, close=False))
    runtime = session(registry, backend)
    c = normal(mode="openai", runtime=runtime, hook=hook)
    assert c.enable_api() and c.send("synthetic simultaneous faults")
    wait(qapp, lambda: c.state == "unsaved" and c.active.worker.cleanup_unconfirmed, timeout=4)
    c.poll()  # Observe the worker flag even while S1 is held at the unsaved barrier.
    retained = c.unsaved_text
    assert retained and not c.active.terminal_saved
    assert c.api_access_state == "unknown" and not c.api_enabled and not runtime.enabled
    assert not c.can_send and len(backends) == registry.reads == 1
    faults.update(save=False, close=False)
    assert c.retry()
    settle(qapp, c)
    assert rows(c)[0][0] == "SUCCEEDED" and rows(c)[0][2] == retained
    assert len(backends) == registry.reads == 1
    assert c.api_access_state == "closed" and not c.can_send and not runtime.enabled
    assert c.enable_api()  # A new explicit enable is required after salvage.
