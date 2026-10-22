"""Synthetic token buffers, Dummy values and Mock registry only; no native IO."""

import ctypes
from ctypes import wintypes
from dataclasses import asdict
import sys
from unittest.mock import Mock

import pytest

from app.smoke import credential_enrollment as enrollment
from app.smoke import live_execution as live
from app.smoke import scoped_activation as scoped
from app.smoke import windows_user_credential as user
from app.smoke.responses_transport import ResponsesTransportError
from test_bounded_responses_transport import no_network_or_credentials
from test_credential_enrollment import VALUE
from test_credential_enrollment_wiring import SID
from test_real_registration_pin import bootstrap, registration_fixture, real_resume_fixture
from test_product_composition import product


@pytest.mark.parametrize("sid", [None, "", "S-2-5-21-1", "S-1-05-21-1", "S-1-5",
    "S-1-281474976710656-1", "S-1-5-4294967296", "S-1-5" + "-1" * 16, SID + "\n"])
def test_incomplete_or_noncanonical_user_pin_is_refused(tmp_path, monkeypatch, sid):
    f = registration_fixture(monkeypatch, tmp_path)
    record = asdict(f.caller._registration_scope)
    record["windows_user_identity"] = sid
    with pytest.raises(ResponsesTransportError):
        scoped.ScopedTrialConditions.from_record(record)
    del record["windows_user_identity"]
    with pytest.raises(ResponsesTransportError):
        scoped.ScopedTrialConditions.from_record(record)
    assert not f.acquired


def token_query(fault=None):
    """GetTokenInformation Mock writes only our in-memory ctypes buffer."""
    parts = (21, 100, 200, 300, 1001)
    binary = bytes((1, len(parts))) + (5).to_bytes(6, "big")
    binary += b"".join(n.to_bytes(4, "little") for n in parts)
    calls = []
    def query(token, info, output, capacity, size):
        assert token.value == wintypes.HANDLE(-6).value
        calls.append(info)
        if fault == "exception":
            raise OSError("synthetic native failure")
        if info == 8:
            output._obj.value = 2 if fault == "impersonation" else 1
            size._obj.value = 1 if fault == "kind_size" else 4
            return fault != "kind_failure"
        assert info == 1 and capacity == 256
        address = ctypes.addressof(output)
        offset = 16
        ctypes.c_void_p.from_buffer(output).value = address + offset
        ctypes.memmove(address + offset, binary, len(binary))
        size._obj.value = offset + len(binary)
        if fault == "user_failure":
            return False
        if fault == "null":
            ctypes.c_void_p.from_buffer(output).value = None
        elif fault == "pointer_before":
            ctypes.c_void_p.from_buffer(output).value = address - 1
        elif fault == "pointer_header":
            ctypes.c_void_p.from_buffer(output).value = address + 4
        elif fault == "pointer_after":
            ctypes.c_void_p.from_buffer(output).value = address + 256
        elif fault == "short":
            size._obj.value -= 1
        elif fault == "oversize":
            size._obj.value = 257
        elif fault in {"revision", "count_zero", "count_large"}:
            output[offset + (0 if fault == "revision" else 1)] = bytes([
                {"revision": 2, "count_zero": 0, "count_large": 16}[fault]])
        return True
    return query, calls


@pytest.mark.parametrize("fault", [None, "exception", "impersonation", "kind_failure", "kind_size",
    "user_failure", "null", "pointer_before", "pointer_header", "pointer_after", "short", "oversize",
    "revision", "count_zero", "count_large"])
def test_native_identity_parser_uses_mock_buffers_and_refuses_partial_or_impersonated_tokens(fault):
    query, calls = token_query(fault)
    if fault is None:
        assert user._query_windows_user_identity(query) == SID
    else:
        with pytest.raises(ResponsesTransportError):
            user._query_windows_user_identity(query)
    assert calls == ([8] if fault in {"exception", "impersonation", "kind_failure", "kind_size"} else [8, 1])


def test_sealed_native_wrapper_binds_only_system_dll_with_mock_query(monkeypatch):
    query, calls = token_query()
    api = Mock(GetTokenInformation=query)
    loader = Mock(return_value=api)
    monkeypatch.setattr(live, "_require_real_entry", lambda *_: None)
    monkeypatch.setattr(ctypes, "WinDLL", loader)
    assert user._read_windows_user_identity() == SID
    loader.assert_called_once_with("advapi32.dll", use_last_error=True, winmode=0x800)
    assert calls == [8, 1] and len(query.argtypes) == 5 and query.restype is wintypes.BOOL


def test_both_seals_deny_before_native_identity_key_or_candidate_observation(monkeypatch):
    forbidden = Mock(side_effect=AssertionError("actual native/registry/candidate IO"))
    monkeypatch.setattr(ctypes, "WinDLL", forbidden)
    monkeypatch.setattr(scoped, "require_scoped_conditions", forbidden)
    monkeypatch.setitem(sys.modules, "winreg", forbidden)
    for operation in (user._read_windows_user_identity,
                      lambda: user._read_windows_user_value(object()),
                      user.windows_user_credential_source,
                      lambda: user.windows_user_enrollment_source(object()),
                      live._require_real_issuance, live._require_real_entry):
        with pytest.raises(ResponsesTransportError):
            operation()
    forbidden.assert_not_called()


@pytest.mark.parametrize("identity", ["match", "other", "changed", "exception"])
def test_owned_registration_checks_native_mock_before_key_and_before_digest(tmp_path, monkeypatch, identity):
    f = registration_fixture(monkeypatch, tmp_path, lambda _c, _s, lease: user._read_windows_user_value(lease))
    from test_live_scoped_activation import source_policy
    source_policy(monkeypatch, f.caller._registration_scope, ("initialize",))
    registry = Mock(HKEY_CURRENT_USER=object(), KEY_QUERY_VALUE=1, REG_SZ=1)
    registry.QueryValueEx.return_value = (VALUE, 1)
    monkeypatch.setitem(sys.modules, "winreg", registry)
    observations = [SID, SID] if identity == "match" else [SID, SID + "0"]
    if identity == "other":
        observations = [SID + "0"]
    observer = Mock(side_effect=OSError("synthetic identity failure") if identity == "exception" else observations)
    monkeypatch.setattr(user, "_read_windows_user_identity", observer)
    digest = Mock(wraps=enrollment.prepare_credential_scope)
    monkeypatch.setattr(enrollment, "prepare_credential_scope", digest)
    if identity == "match":
        result = bootstrap(f)
        assert result.scope.windows_user_identity == SID
        digest.assert_called_once()
        f.bootstrap.assert_called_once()
    else:
        with pytest.raises(ResponsesTransportError):
            bootstrap(f)
        f.bootstrap.assert_not_called()
        digest.assert_not_called()
    assert registry.QueryValueEx.call_count == registry.CloseKey.call_count == (identity in {"match", "changed"})
    assert len(f.acquired) == 1 and f.caller.observe_client_cleanup()[0] == 0
    with pytest.raises(ResponsesTransportError):
        bootstrap(f)
    assert len(f.acquired) == 1  # Failed identity observation never grants a retry.


def test_matching_caller_claims_cannot_replace_source_pinned_user(tmp_path, monkeypatch):
    f = registration_fixture(monkeypatch, tmp_path)
    with pytest.raises(ResponsesTransportError):
        f.caller.bootstrap_credential_registration(f.pin, f.record,
            approved_windows_user=SID + "0", observed_windows_user=SID + "0")
    assert not f.acquired
    f.bootstrap.assert_not_called()


def test_changed_registration_user_is_refused_before_acquisition(tmp_path, monkeypatch):
    f = registration_fixture(monkeypatch, tmp_path)
    f.record["windows_user_identity"] = SID + "0"
    with pytest.raises(ResponsesTransportError):
        bootstrap(f)
    assert not f.acquired
    f.bootstrap.assert_not_called()


@pytest.mark.parametrize("fault", ["missing", "changed", "invalid"])
def test_registry_pin_requires_original_user_identity_on_load(tmp_path, monkeypatch, fault):
    scope, f = real_resume_fixture(tmp_path, monkeypatch, [(n, f"mock-{n}", "c" * 32, "store") for n in (1, 2)])
    record = f.preparation["contract"]["scoped_conditions"]
    if fault == "missing":
        del record["windows_user_identity"]
    else:
        record["windows_user_identity"] = SID + "0" if fault == "changed" else ""
    with pytest.raises(ResponsesTransportError):
        live.ExecutionIssuer.resume_real(f.paths, clock=f.clock)
    assert len(f.rows) == 2 and scope.windows_user_identity == SID
    f.forbidden.assert_not_called()


def test_source_inputs_use_independent_complete_pin_without_observing_user_or_key(tmp_path, monkeypatch):
    from app.smoke import offline_identity_pin
    from test_credential_enrollment_wiring import fixed_clock
    f = registration_fixture(monkeypatch, tmp_path)
    monkeypatch.setattr(offline_identity_pin, "read_offline_pin", lambda _: f.pin)
    monkeypatch.setattr(user, "windows_user_enrollment_source", lambda selection: f.source)
    monkeypatch.setattr(live, "AdmissionClock", fixed_clock)
    forbidden = Mock(side_effect=AssertionError("preparation must not observe actual user/key"))
    monkeypatch.setattr(user, "_read_windows_user_identity", forbidden)
    monkeypatch.setattr(user, "_read_windows_user_value", forbidden)
    caller, pin, record = scoped.scoped_registration_inputs()
    assert caller is not f.caller and caller._registration_scope == f.caller._registration_scope
    assert pin is f.pin and record == f.record
    assert caller._execution_gate is None and caller.observe_client_cleanup()[0] == 0
    assert not f.acquired and "credential_sha256" not in record
    forbidden.assert_not_called()


@pytest.mark.parametrize("failure", [None, "identity", "bootstrap"])
def test_launcher_retains_caller_before_observation_and_bootstrap(tmp_path, monkeypatch, failure):
    from scripts import scoped_live_trial as launcher
    f = registration_fixture(monkeypatch, tmp_path)
    monkeypatch.setattr(scoped, "scoped_runtime_guard", Mock())
    monkeypatch.setattr(scoped, "scoped_registration_inputs", lambda: (f.caller, f.pin, f.record))
    observed = []
    def observe(operation):
        assert operation == "initialize"
        assert f.caller.observe_client_cleanup()[0] == 0 and not f.acquired
        observed.append(True)
        return SID + "0" if failure == "identity" else SID
    monkeypatch.setattr(user, "_read_windows_user_identity", observe)
    if failure == "bootstrap":
        f.bootstrap.side_effect = OSError("synthetic registration return loss")
    if failure is None:
        assert launcher.main(["initialize"]) == 0
    else:
        with pytest.raises(SystemExit) as error:
            launcher.main(["initialize"])
        assert error.value.code == 2
    assert observed == [True] and not f.caller.accepts_new_requests
    assert f.caller.observe_client_cleanup()[0] == 0
    assert len(f.acquired) == (failure != "identity")


def test_launcher_unknown_keeps_same_attempt_and_never_exits_or_releases_again(tmp_path, monkeypatch):
    from scripts import scoped_live_trial as launcher
    f = registration_fixture(monkeypatch, tmp_path)
    monkeypatch.setattr(scoped, "scoped_runtime_guard", Mock())
    monkeypatch.setattr(scoped, "scoped_registration_inputs", lambda: (f.caller, f.pin, f.record))
    monkeypatch.setattr(user, "_read_windows_user_identity", lambda operation: SID)
    released = []
    release = live.SelectedCredentialLease.release
    def unknown(lease):
        released.append(lease)
        release(lease)
        raise OSError("synthetic release return loss")
    monkeypatch.setattr(live.SelectedCredentialLease, "release", unknown)
    class ProbeStop(BaseException):
        pass
    waits = []
    def pause(_):
        state = next(iter(f.caller._pending_attempts.values()))
        assert state["lease"] is released[0] and state["release_unknown"]
        assert not f.caller.accepts_new_requests
        waits.append(True)
        if len(waits) == 1:
            raise KeyboardInterrupt()  # Not normal-return evidence.
        raise ProbeStop()  # Test-only escape; production keeps this frame alive.
    monkeypatch.setattr(launcher.time, "sleep", pause)
    with pytest.raises(ProbeStop):
        launcher.main(["initialize"])
    assert len(released) == 1 and len(waits) == 2
    assert f.caller.observe_client_cleanup()[0] == 1
    f.bootstrap.assert_not_called()


def test_exhausted_three_slots_preserves_fourth_draft_until_explicit_withdrawal(product):
    from test_credential_enrollment_wiring import owned_source
    from test_product_composition import select, send, rows, wait_for
    f = owned_source()
    caller = f[4]["caller"]
    caller._finish_client_attempt(f[4])
    caller._attempt.set(None)
    caller._wire_request.set(None)
    # Explicit Mock budget observation. Actual reserve/readback and 2+1 are
    # independently exercised by the existing registry/transport regressions.
    caller._known_consumed = 3
    env = product(provider=caller)
    select(env)
    draft = "  synthetic unsent fourth\u00a0 "
    intent = send(env, draft)
    assert intent.receipt.accepted is None
    assert env.window.message_input.text() == draft and rows(env) == []
    assert caller._known_consumed == 3 and env.p.adapter.pending_worker_count() == 0
    f[5].OpenKey.assert_not_called()
    # Confirm the exact retained draft before the explicit UI withdrawal.
    assert env.p.editor.protected_values()
    env.window.message_input.clear()
    env.close.request_close()
    wait_for(lambda: bool(env.quit_calls))
    assert env.quit_calls == [True] and env.store.observe().physically_closed


@pytest.mark.parametrize("phase", ["admission", "observation"])
@pytest.mark.parametrize("failure", [KeyboardInterrupt, OSError])
def test_registration_wait_retains_unknown_caller_on_interrupted_or_failed_observation(monkeypatch, phase, failure):
    from types import SimpleNamespace
    from scripts import scoped_live_trial as launcher
    class ProbeStop(BaseException):
        pass
    caller = SimpleNamespace(close_admission=Mock(), observe_client_cleanup=Mock(return_value=(1, 7)))
    faulted = caller.close_admission if phase == "admission" else caller.observe_client_cleanup
    faulted.side_effect = failure("synthetic observation unavailable")
    pauses = []
    def pause(_):
        pauses.append(True)
        if len(pauses) == 2:
            raise ProbeStop()  # A real UNKNOWN has no successful-return escape.
    monkeypatch.setattr(launcher.time, "sleep", pause)
    with pytest.raises(ProbeStop):
        launcher._await_registration_cleanup(caller)
    assert len(pauses) == faulted.call_count == 2
    assert set(vars(caller)) == {"close_admission", "observe_client_cleanup"}
