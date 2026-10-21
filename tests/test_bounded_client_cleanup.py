"""Exact client ownership faults; SDK/HTTP Mock and existing AppClose only."""

from threading import Event, Thread
import json
from pathlib import Path
import subprocess
import sys

import httpx
import pytest

from app.services.openai_chat_service import OpenAIChatServiceError
from app.smoke.responses_transport import ResponsesTransportError
from test_bounded_live_execution import ExecutionSdkProbe, response
from test_bounded_responses_transport import no_network_or_credentials, paths, snapshot
from test_input_app_close import close, compose, pump


def pending(provider):
    states = tuple(provider._pending_attempts.values())
    assert len(states) == provider.observe_client_cleanup()[0] == 1
    return states[0]


def test_partial_sdk_instance_is_owned_before_constructor_side_effects(paths, monkeypatch):
    import openai
    provider = ExecutionSdkProbe(paths, response)
    original = openai.OpenAI
    acquired = []

    class Partial(original):
        def __init__(self, **options):
            assert pending(provider)["client"] is self
            super().__init__(**options)
            acquired.append((self, options["http_client"].close))
            options["http_client"].close = lambda: (_ for _ in ()).throw(RuntimeError("synthetic cleanup failure"))
            raise RuntimeError("synthetic SDK constructor failure")

    monkeypatch.setattr(openai, "OpenAI", Partial)
    try:
        with pytest.raises(ResponsesTransportError):
            provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
        state = pending(provider)
        assert state["client"] is acquired[0][0] and not state.get("client_ready")
        assert state["client"]._client is state["http"]
        assert not state["lease"].released and not provider.accepts_new_requests
    finally:
        for _, real_close in acquired:
            real_close()


@pytest.mark.parametrize("phase", ["normal", "sdk_constructor", "http_constructor"])
@pytest.mark.parametrize("fault", ["before", "return_loss", "transport_return_loss"])
def test_failed_close_keeps_exact_resources_lease_spend_and_gate(paths, monkeypatch, phase, fault):
    import openai
    provider = ExecutionSdkProbe(paths, response)
    original_sdk, original_init = openai.OpenAI, httpx.Client.__init__
    owned, calls, captured = [], [], []

    def attach(http):
        real_close = http.close
        transport_close = http._transport.close
        owned.append((http, real_close, transport_close))

        def failed_transport():
            calls.append(True)
            if fault != "before":
                transport_close()
            raise RuntimeError("synthetic secret cleanup return loss")

        def failed_close():
            if fault != "transport_return_loss":
                calls.append(True)
            if fault != "before":
                real_close()
            raise RuntimeError("synthetic secret cleanup failure")

        if fault == "transport_return_loss" or phase == "http_constructor":
            http._transport.close = failed_transport
        http.close = failed_close

    def construct(**options):
        attach(options["http_client"])
        captured.append(provider._attempt.get())
        if phase == "sdk_constructor":
            raise RuntimeError("synthetic secret constructor failure")
        return original_sdk(**options)

    def http_init(http, **options):
        # The partial object must already belong to this attempt.
        assert provider._attempt.get()["http"] is http
        original_init(http, **options)
        attach(http)
        captured.append(provider._attempt.get())
        raise RuntimeError("synthetic secret HTTP constructor failure")

    with monkeypatch.context() as patch:
        if phase == "http_constructor":
            patch.setattr(httpx.Client, "__init__", http_init)
        else:
            patch.setattr(openai, "OpenAI", construct)
        try:
            if phase == "normal":
                assert provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding)).reply == "canonical final"
            else:
                with pytest.raises(ResponsesTransportError):
                    provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
            state = pending(provider)
            assert state is captured[0] and state["http"] is owned[0][0]
            assert not state["lease"].released
            assert state["proof"].slot == 1 and len(provider.budget.inspect_trial()) == 1
            assert provider._attempt.get() is None  # cursor reset, owner retained
            assert not state.get("client_cleanup_confirmed")
            assert not provider.accepts_new_requests
            with pytest.raises(OpenAIChatServiceError):
                provider.admit_content("synthetic instructions", "next draft")
            with pytest.raises(OpenAIChatServiceError):
                provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding, 2))
            # Duplicate completion cannot retry close, release or spend again.
            for _ in range(2):
                provider._finish_client_attempt(state)
            assert len(provider.budget.inspect_trial()) == 1
            assert not state["lease"].released and pending(provider) is state
            assert len(calls) == 1
        finally:
            # Probe-only physical cleanup is not product evidence: even after
            # is_closed becomes true the unknown close remains in its barrier.
            for http, real_close, transport_close in owned:
                http._transport.close = transport_close
                real_close()
                transport_close()
    assert pending(provider) is state


def test_successful_close_releases_once_and_allows_next_spend(paths, monkeypatch):
    import openai
    from app.smoke.live_admission import DummyCredentialLease
    released = []
    release = DummyCredentialLease.release

    def observed(lease):
        released.append(lease)
        return release(lease)

    monkeypatch.setattr(DummyCredentialLease, "release", observed)
    provider = ExecutionSdkProbe(paths, response)
    original, states = openai.OpenAI, []

    def construct(**options):
        states.append(provider._attempt.get())
        return original(**options)

    monkeypatch.setattr(openai, "OpenAI", construct)
    for number in (1, 2):
        assert provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding, number)).reply == "canonical final"
        assert provider.observe_client_cleanup()[0] == 0
        provider._finish_client_attempt(states[-1])  # late duplicate of settled duty
        assert states[-1] == {} and provider.observe_client_cleanup()[0] == 0
        provider.admit_content("synthetic instructions", "next draft")
    assert len(released) == len({id(lease) for lease in released}) == 2
    assert len(provider.budget.inspect_trial()) == 2


@pytest.mark.parametrize("close_admission", [False, True])
def test_delayed_close_sync_reentry_and_lost_notifications_do_not_release_early(paths, monkeypatch, close_admission):
    import openai
    provider = ExecutionSdkProbe(paths, response)
    original = openai.OpenAI
    entered, proceed = Event(), Event()
    results, errors, calls = [], [], []

    def construct(**options):
        client = original(**options)
        real_close = client.close

        def delayed():
            calls.append(True)
            state = pending(provider)
            assert not state["lease"].released
            provider._close_client(client)  # synchronous duplicate callback
            provider._finish_client_attempt(state)
            with pytest.raises(OpenAIChatServiceError):
                provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding, 2))
            if close_admission:
                provider.close_admission()
            entered.set()
            assert proceed.wait(5)
            real_close()

        client.close = delayed
        return client

    monkeypatch.setattr(openai, "OpenAI", construct)

    def run():
        try:
            results.append(provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding)))
        except BaseException as error:
            errors.append(error)

    thread = Thread(target=run)
    thread.start()
    try:
        assert entered.wait(10)
        state = pending(provider)
        generation = provider.observe_client_cleanup()[1]
        assert not state["lease"].released and not results
        assert provider.observe_client_cleanup() == (1, generation)
    finally:
        proceed.set()
        thread.join(10)
    assert not thread.is_alive() and not errors
    assert len(calls) == len(results) == 1 and results[0].reply == "canonical final"
    assert provider.observe_client_cleanup()[0] == 0
    assert provider.leases[0].released
    assert provider.accepts_new_requests is not close_admission


@pytest.mark.parametrize("return_loss", [False, True])
def test_lease_release_failure_retains_owner_without_replacing_completed_result(paths, monkeypatch, return_loss):
    from app.smoke.live_admission import DummyCredentialLease
    release, calls = DummyCredentialLease.release, []

    def broken(lease):
        calls.append(lease)
        if return_loss:
            release(lease)
        raise RuntimeError("synthetic secret release failure")

    monkeypatch.setattr(DummyCredentialLease, "release", broken)
    provider = ExecutionSdkProbe(paths, response)
    assert provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding)).reply == "canonical final"
    state = pending(provider)
    assert state["client_cleanup_confirmed"] and not provider.accepts_new_requests
    provider._finish_client_attempt(state)
    assert len(calls) == 1 and pending(provider) is state


@pytest.mark.parametrize("phase", ["normal", "constructor"])
def test_failed_client_cleanup_participates_in_existing_appclose_barrier(paths, monkeypatch, compose, phase):
    import openai
    provider = ExecutionSdkProbe(paths, response)
    original = openai.OpenAI
    originals = []

    def construct(**options):
        http = options["http_client"]
        originals.append(http.close)

        def failed_close():
            close(h)  # exact AppClose synchronously reenters the active close
            h.participant.notify_progress()
            assert h.env.adapter.observe_shutdown().pending_cleanup == 1
            assert not h.app.quit_calls
            raise RuntimeError("synthetic close failure")

        http.close = failed_close
        if phase == "constructor":
            raise RuntimeError("synthetic constructor failure")
        return original(**options)

    monkeypatch.setattr(openai, "OpenAI", construct)
    h = compose()
    h.env.adapter.service = provider
    try:
        if phase == "normal":
            provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
        else:
            with pytest.raises(ResponsesTransportError):
                provider.stream_snapshot_with_metrics(snapshot(provider.transport_binding))
        assert not h.env.adapter._executions  # no worker map can hide service duty
        close(h)
        pump(h)
        observation = h.participant.observe()
        assert observation.adapters[0].pending_cleanup == 1
        assert "persistence.execution" in observation.blockers
        assert not observation.drained and not observation.settled
        assert not h.app.quit_calls and not h.env.store.close_calls
        generation = observation.obligation_generation
        for _ in range(3):
            h.participant.notify_progress()  # duplicate or missing notifications
            h.participant.drive()
        assert h.participant.observe().obligation_generation == generation
        assert not h.app.quit_calls and pending(provider)["lease"].released is False
    finally:
        for real_close in originals:
            real_close()


@pytest.mark.parametrize("mode", ["normal", "constructor", "stop", "appclose"])
def test_cleanup_fault_product_distinct_pid(paths, mode):
    repo = Path(__file__).resolve().parents[1]
    child = subprocess.run([sys.executable, "-B", str(repo / "tests/bounded_client_cleanup_probe.py"),
        mode, str(paths.root), paths.identity], cwd=repo, capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=45)
    assert child.returncode == 0, (child.returncode, child.stdout[-1500:], child.stderr[-3000:])
    facts = json.loads(child.stdout.strip().splitlines()[-1])
    assert facts["pending_cleanup"] == facts["spent"] == 1
    assert all(facts[k] for k in ("attempt_retained", "lease_retained", "registry_retired",
                                 "draft_preserved", "appclose_blocked", "worker_returned"))
