"""Only synthetic registry/credentials; these tests never access Windows keys."""
from concurrent.futures import ThreadPoolExecutor
import builtins
import traceback

import pytest

from app.llm.responses import LLMFailure
from app.s5.credentials import WINDOWS_USER_SOURCE, WindowsUserSessionCredentials

SECRET = "synthetic-s5-credential-do-not-log"


class Registry:
    HKEY_CURRENT_USER = object()
    KEY_QUERY_VALUE = 1
    REG_SZ = 1
    REG_EXPAND_SZ = 2

    def __init__(self, value=SECRET, *, kind=1, fault=None, close_failures=0):
        self.value, self.kind, self.fault = value, kind, fault
        self.close_failures = close_failures
        self.handle = object()
        self.calls = []

    def OpenKey(self, hive, path, reserved, access):
        self.calls.append(("open", hive, path, reserved, access))
        if self.fault == "open":
            raise RuntimeError(SECRET)
        return self.handle

    def QueryValueEx(self, handle, name):
        self.calls.append(("query", handle, name))
        if self.fault == "query":
            raise RuntimeError(SECRET)
        return self.value, self.kind

    def CloseKey(self, handle):
        self.calls.append(("close", handle))
        if self.close_failures:
            self.close_failures -= 1
            raise RuntimeError(SECRET)


def source_for(registry, guard=lambda: None):
    return WindowsUserSessionCredentials(guard, registry_factory=lambda: registry)


def count(registry, operation):
    return sum(call[0] == operation for call in registry.calls)


def test_source_selection_and_construction_do_not_import_registry_or_read():
    seen = []
    source = WindowsUserSessionCredentials(lambda: seen.append("guard"),
                                          registry_factory=lambda: seen.append("factory"))
    assert seen == []
    assert WINDOWS_USER_SOURCE == "windows-user-environment:OPENAI_API_KEY"
    assert not source.closed and not source.pending_close
    source.close()
    assert source.closed and seen == []
    with pytest.raises(LLMFailure):
        source()
    assert seen == []


def test_denied_guard_precedes_even_winreg_import(monkeypatch):
    imports = []
    original = builtins.__import__
    def guarded_import(name, *args, **kwargs):
        if name == "winreg":
            imports.append(name)
            raise AssertionError("native registry forbidden")
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", guarded_import)
    def denied():
        raise RuntimeError(SECRET)
    source = WindowsUserSessionCredentials(denied)
    with pytest.raises(LLMFailure, match="not_authorized") as failure:
        source()
    assert SECRET not in "".join(traceback.format_exception(failure.type, failure.value, failure.tb))
    assert imports == [] and not source._read_attempted
    with pytest.raises(LLMFailure):
        source()
    source.close()
    assert source.closed


def test_exact_user_scope_one_read_two_independent_copies_and_close():
    registry, guards = Registry(), []
    source = source_for(registry, lambda: guards.append(True))
    first = source()
    assert registry.calls == [("open", registry.HKEY_CURRENT_USER, "Environment", 0, 1),
                              ("query", registry.handle, "OPENAI_API_KEY"),
                              ("close", registry.handle)]
    assert not source.pending_close and not source.closed
    second = source()
    assert len(guards) == 2 and count(registry, "query") == 1
    assert first is not second
    assert first.authorization_header() == second.authorization_header() == "Bearer " + SECRET
    first.clear()
    assert second.authorization_header() == "Bearer " + SECRET
    assert SECRET not in repr(source) + str(source) + repr(second)
    with pytest.raises(LLMFailure, match="authentication"):
        source()
    assert count(registry, "query") == 1 and len(guards) == 2
    owned = source._buffer
    source.close()
    assert owned == bytearray() and source.closed and not source.pending_close
    assert second.authorization_header() == "Bearer " + SECRET
    second.clear()
    with pytest.raises(LLMFailure):
        second.authorization_header()


@pytest.mark.parametrize("value", [None, 7, b"synthetic-bytes", "", " ", "with space",
                                    "line\nbreak", "nonascii-あ", "\x00", "x" * 1025])
def test_invalid_value_is_redacted_closed_and_cannot_be_retried(value):
    registry = Registry(value)
    source = source_for(registry)
    with pytest.raises(LLMFailure, match="authentication"):
        source()
    assert not source._buffer and not source.pending_close
    with pytest.raises(LLMFailure):
        source()
    assert count(registry, "query") == count(registry, "close") == 1
    source.close()
    assert source.closed


@pytest.mark.parametrize("kind", [0, 2, 3, 4, 7, True, "1", None])
def test_other_registry_types_are_not_expanded_or_fallback(kind):
    registry = Registry(kind=kind)
    source = source_for(registry)
    with pytest.raises(LLMFailure, match="authentication"):
        source()
    assert count(registry, "open") == count(registry, "query") == count(registry, "close") == 1
    assert not source._buffer and not source.pending_close
    source.close()


@pytest.mark.parametrize("fault", ["factory", "open", "query"])
def test_read_failure_is_final_and_never_exposes_exception_value(fault):
    registry = Registry(fault=fault)
    factories = []
    def factory():
        factories.append(True)
        if fault == "factory":
            raise RuntimeError(SECRET)
        return registry
    source = WindowsUserSessionCredentials(lambda: None, registry_factory=factory)
    with pytest.raises(LLMFailure) as failure:
        source()
    formatted = "".join(traceback.format_exception(failure.type, failure.value, failure.tb))
    assert SECRET not in formatted and failure.value.code == "authentication"
    with pytest.raises(LLMFailure):
        source()
    assert len(factories) == 1
    assert count(registry, "open") == int(fault != "factory")
    assert count(registry, "query") == int(fault == "query")
    assert count(registry, "close") == int(fault == "query")
    source.close()
    assert source.closed


def test_failed_close_blocks_publication_retains_handle_and_requires_explicit_retry():
    registry = Registry(close_failures=2)
    source = source_for(registry)
    with pytest.raises(LLMFailure, match="provider"):
        source()
    assert source.pending_close and not source.closed and not source._buffer
    assert source._handle is registry.handle and source._issued == 0
    for operation in (source, source.close, source.close):
        with pytest.raises(LLMFailure):
            operation()
    assert count(registry, "close") == count(registry, "query") == 1
    with pytest.raises(LLMFailure, match="provider"):
        source.retry_close()
    assert source.pending_close and not source.closed and source._handle is registry.handle
    source.retry_close()
    assert source.closed and not source.pending_close and not source._buffer
    assert count(registry, "close") == 3 and count(registry, "query") == 1
    source.retry_close()
    source.close()
    assert count(registry, "close") == 3
    with pytest.raises(LLMFailure):
        source()


def test_query_and_close_failure_keeps_exact_resource_without_a_second_query():
    registry = Registry(fault="query", close_failures=1)
    source = source_for(registry)
    with pytest.raises(LLMFailure, match="provider"):
        source()
    assert source.pending_close and source._handle is registry.handle
    with pytest.raises(LLMFailure):
        source()
    source.retry_close()
    assert source.closed and count(registry, "query") == 1 and count(registry, "close") == 2


def test_guard_is_rechecked_before_second_copy_and_denial_scrubs_shared_memory():
    registry, guards = Registry(), []
    def guard():
        guards.append(True)
        if len(guards) == 2:
            raise RuntimeError(SECRET)
    source = source_for(registry, guard)
    first = source()
    owned = source._buffer
    with pytest.raises(LLMFailure, match="not_authorized"):
        source()
    assert owned == bytearray() and count(registry, "query") == 1
    assert first.authorization_header() == "Bearer " + SECRET
    first.clear()
    source.close()


def test_concurrent_success_still_reads_once_and_issues_exactly_two_copies():
    registry = Registry()
    source = source_for(registry)
    def acquire(_):
        try:
            return source()
        except LLMFailure:
            return None
    with ThreadPoolExecutor(max_workers=8) as pool:
        copies = [item for item in pool.map(acquire, range(16)) if item is not None]
    assert len(copies) == 2 and copies[0] is not copies[1]
    assert count(registry, "query") == count(registry, "close") == 1
    for copy in copies:
        copy.clear()
    source.close()
    assert source.closed and not source._buffer


def test_concurrent_failed_read_is_not_repeated():
    registry = Registry(fault="query")
    source = source_for(registry)
    def acquire(_):
        try:
            source()
        except LLMFailure:
            return False
        return True
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert not any(pool.map(acquire, range(16)))
    assert count(registry, "query") == count(registry, "close") == 1
    source.close()


@pytest.mark.parametrize("guard,factory", [(None, None), (False, None), (lambda: None, False)])
def test_noncallable_gate_or_factory_is_rejected(guard, factory):
    with pytest.raises(LLMFailure, match="not_authorized"):
        WindowsUserSessionCredentials(guard, registry_factory=factory)

def test_falsey_callable_factory_is_not_replaced_with_native_registry():
    registry = Registry()
    class Factory:
        def __bool__(self):
            return False
        def __call__(self):
            return registry
    source = WindowsUserSessionCredentials(lambda: None, registry_factory=Factory())
    copy = source()
    assert count(registry, "query") == 1
    copy.clear()
    source.close()