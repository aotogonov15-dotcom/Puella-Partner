"""Shared S1/legacy ownership tests use synthetic paths and Windows mutexes."""
from __future__ import annotations

import ctypes
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread

import pytest

from app.services import conversation_store as legacy
from app.services import store_exclusive as shared


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows ownership primitive")


def _owners(tmp_path):
    target = legacy._resolve_target(tmp_path / "PuellaPartner")
    return shared.ExclusiveOwner(target.database), legacy._ExclusiveOwner(target)


@pytest.mark.parametrize("new_first", [True, False])
def test_new_and_legacy_share_process_guard(tmp_path, new_first):
    new, old = _owners(tmp_path)
    assert legacy._local_owners is shared._local_owners
    assert legacy._local_owner_lock is shared._local_owner_lock
    assert new.key == old.key
    first, second = (new, old) if new_first else (old, new)
    expected = legacy._AdmissionFailure if new_first else shared.OwnershipError
    first.acquire()
    try:
        with pytest.raises(expected):
            second.acquire()
        second.release()
        first.check()
    finally:
        first.release()
    second.acquire()
    second.check()
    second.release()
    assert first.key not in shared._local_owners


@pytest.mark.parametrize("new_first", [True, False])
def test_new_and_legacy_share_cross_process_mutex(tmp_path, new_first):
    new, old = _owners(tmp_path)
    first = new if new_first else old
    first.acquire()
    code = """
from pathlib import Path
import sys
from app.services.store_exclusive import ExclusiveOwner, OwnershipError
from app.services.conversation_store import _ExclusiveOwner, _resolve_target, _AdmissionFailure
p = Path(sys.argv[1])
owner = _ExclusiveOwner(_resolve_target(p)) if sys.argv[2] == 'legacy' else ExclusiveOwner(p / 'conversations/conversations.sqlite3')
try:
    owner.acquire()
except (OwnershipError, _AdmissionFailure):
    print('busy')
else:
    owner.release()
    raise AssertionError('duplicate owner admitted')
"""
    try:
        child = subprocess.run([sys.executable, "-c", code, str(tmp_path / "PuellaPartner"),
                                "legacy" if new_first else "new"],
                               cwd=Path(__file__).resolve().parents[1],
                               capture_output=True, text=True, timeout=15)
        assert child.returncode == 0, child.stderr
        assert child.stdout.strip() == "busy"
        first.check()
    finally:
        first.release()


@pytest.mark.parametrize("spelling", ["case", "dots"])
def test_canonical_database_key_preserves_name(tmp_path, spelling):
    new, old = _owners(tmp_path)
    database = new.database
    alternate = Path(str(database).swapcase()) if spelling == "case" else database.parent / "unused/../conversations.sqlite3"
    assert shared.ExclusiveOwner(alternate).key == old.key
    assert new.key == str(database).casefold()


@pytest.mark.parametrize("use_legacy", [False, True])
def test_real_abandoned_mutex_keeps_new_owner_and_legacy_rejects(tmp_path, use_legacy):
    new, old = _owners(tmp_path)
    kernel = shared._kernel32()
    name = "Global\\PuellaPartner.Conversations." + sha256(new.key.encode()).hexdigest()
    # Keep an unowned native handle alive so the mutex survives child death.
    retained = kernel.CreateMutexW(None, 0, name)
    assert retained
    code = """
from pathlib import Path
import os, sys
from app.services.store_exclusive import ExclusiveOwner
owner = ExclusiveOwner(Path(sys.argv[1]))
owner.acquire()
os._exit(0)
"""
    owner = old if use_legacy else new
    try:
        child = subprocess.run([sys.executable, "-c", code, str(new.database)],
                               cwd=Path(__file__).resolve().parents[1],
                               capture_output=True, text=True, timeout=15)
        assert child.returncode == 0, child.stderr
        if use_legacy:
            with pytest.raises(legacy._AdmissionFailure):
                owner.acquire()
            assert owner.handle is None and owner.key not in shared._local_owners
            new.acquire()
            assert not new.abandoned
            new.release()
        else:
            owner.acquire()
            assert owner.abandoned
            owner.check()
            with pytest.raises(legacy._AdmissionFailure):
                old.acquire()
            owner.release()
    finally:
        owner.release()
        assert kernel.CloseHandle(ctypes.c_void_p(retained))


def test_wrong_thread_cannot_release_owner(tmp_path):
    new, _ = _owners(tmp_path)
    new.acquire()
    errors = []
    def release_elsewhere():
        try:
            new.release()
        except shared.OwnershipError as exc:
            errors.append(exc)
    thread = Thread(target=release_elsewhere)
    thread.start()
    thread.join(5)
    assert not thread.is_alive()
    try:
        assert len(errors) == 1
        new.check()
        assert new.key in shared._local_owners
    finally:
        new.release()


@pytest.mark.parametrize("failure", ["release", "close"])
def test_native_release_failure_retains_registry_until_retry(tmp_path, monkeypatch, failure):
    class Kernel:
        fail = True
        releases = 0
        def CreateMutexW(self, *_): return 123
        def WaitForSingleObject(self, *_): return 0
        def ReleaseMutex(self, *_):
            self.releases += 1
            return not (self.fail and failure == "release")
        def CloseHandle(self, *_):
            return not (self.fail and failure == "close")
    kernel = Kernel()
    monkeypatch.setattr(shared, "_kernel32", lambda: kernel)
    new, _ = _owners(tmp_path)
    new.acquire()
    with pytest.raises(shared.OwnershipError):
        new.release()
    assert new.handle == 123 and new.key in shared._local_owners
    kernel.fail = False
    new.release()
    assert new.handle is None and new.key not in shared._local_owners
    assert kernel.releases == (2 if failure == "release" else 1)


def test_canonical_database_rejects_junction_alias(tmp_path):
    import _winapi
    real = tmp_path / "real"
    alias = tmp_path / "alias"
    real.mkdir()
    try:
        _winapi.CreateJunction(str(real), str(alias))
    except OSError as exc:
        pytest.skip(f"junction creation unavailable: {exc}")
    try:
        with pytest.raises(shared.OwnershipError, match="reparse alias"):
            shared.ExclusiveOwner(alias / "conversations.sqlite3")
        assert shared.ExclusiveOwner(real / "conversations.sqlite3").database.parent == real
    finally:
        alias.rmdir()


def test_legacy_file_worker_can_observe_owner_but_cannot_release_it(tmp_path):
    from threading import Thread
    new, old = _owners(tmp_path)
    old.acquire()
    observed, release_errors = [], []
    def file_worker():
        old.check()
        observed.append(True)
        try:
            old.release()
        except shared.OwnershipError:
            release_errors.append(True)
    thread = Thread(target=file_worker)
    try:
        thread.start()
        thread.join(3)
        assert not thread.is_alive()
        assert observed == [True] and release_errors == [True]
        old.check()
        with pytest.raises(legacy._AdmissionFailure):
            legacy._ExclusiveOwner(legacy._resolve_target(tmp_path / "PuellaPartner")).acquire()
    finally:
        old.release()
