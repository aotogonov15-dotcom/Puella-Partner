"""Real Qt lifetime probes, launched in isolation by the cleanup regression.

The optional baseline flag loads only the old disposal method from the task's
expected HEAD. A crash in that diagnostic must never terminate pytest itself.
"""

import ast
import json
import os
from pathlib import Path
import subprocess
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pytest
import shiboken6
from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QApplication

from app.workers.chat_delivery_executor import QtDeliveryExecutor, ReceiptExecutor, _CleanupPhase
from test_executor_post_return_receipt import eventually
from test_persistence_chat_execution import setup, prepare
from test_persistence_chat_leaf_continuation import pending_handoff
from test_persistence_shutdown import ShutdownStore, compose, start, wait_for


def probe(stage, failure, resource_kind, baseline=False):
    app = QApplication([])
    patch = pytest.MonkeyPatch()
    env = setup(ShutdownStore())
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, patch)
    backend = QtDeliveryExecutor()
    env.runner._thread_pool = backend
    allowed, armed = [False], [True]
    callbacks, errors, resources = [], [], {}
    calls, deleted = {"pool": 0, "runnable": 0}, {"pool": 0, "runnable": 0}
    native_delete, native_valid = shiboken6.delete, shiboken6.isValid
    participant = None

    dispose = backend._dispose
    if baseline:
        source = subprocess.check_output(
            ["git", "show", "700596b270ea0ea9ba9ccf76f88baefcb1b1bcbc:app/workers/chat_delivery_executor.py"],
            cwd=ROOT, text=True)
        method = next(n for cls in ast.parse(source).body
                      if isinstance(cls, ast.ClassDef) and cls.name == "ReceiptExecutor"
                      for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_dispose")
        namespace = {"shiboken6": shiboken6}
        exec(compile(ast.Module(body=[method], type_ignores=[]), "baseline-dispose", "exec"), namespace)
        dispose = namespace["_dispose"].__get__(backend, ReceiptExecutor)
    patch.setattr(backend, "_dispose", lambda ticket: dispose(ticket) if allowed[0] else None)

    def key(resource):
        return "pool" if isinstance(resource, QThreadPool) else "runnable"

    def delete(resource):
        kind = key(resource)
        calls[kind] += 1
        assert not backend._lock.locked()
        if not baseline:
            before = dict(calls)
            env.runner.recover_executor_resources()
            assert calls == before  # runnable cleanup joins the same owner too
            assert not ticket.cleanup_done and ticket.observer is resources["observer"]
        if failure == "unknown" and kind == resource_kind and armed[0]:
            armed[0] = False
            raise MemoryError("synthetic unknown delete invocation outcome")
        native_delete(resource)
        deleted[kind] += 1
        assert not native_valid(resource)
        if not baseline:
            env.runner.recover_executor_resources()  # deleted, helper still active
            assert calls == before and not ticket.cleanup_done
        if failure == "delete_return_loss" and kind == resource_kind and armed[0]:
            armed[0] = False
            raise MemoryError("synthetic loss immediately after native deletion")
    patch.setattr(shiboken6, "delete", delete)

    if failure in ("retain_loss", "publication_loss"):
        name = "_retain_deleted" if failure == "retain_loss" else "_publish_resource_cleanup"
        actual = getattr(backend, name)
        def lost(cleanup):
            if cleanup.resource is not None and key(cleanup.resource) == resource_kind and armed[0]:
                if failure == "retain_loss":
                    armed[0] = False
                raise MemoryError("synthetic deletion evidence publication loss")
            return actual(cleanup)
        patch.setattr(backend, name, lost)
    elif failure == "finish_loss":
        actual = backend._publish_cleanup
        def lost(ticket):
            if armed[0]:
                raise MemoryError("synthetic final cleanup publication loss")
            return actual(ticket)
        patch.setattr(backend, "_publish_cleanup", lost)
    elif failure == "observation_loss":
        def valid(resource):
            if key(resource) == resource_kind and not native_valid(resource) and armed[0]:
                raise MemoryError("synthetic lifetime evidence unavailable")
            return native_valid(resource)
        patch.setattr(shiboken6, "isValid", valid)

    try:
        env.adapter.advance()
        reservation = next(r for r in env.runner._executor_reservations if r.executor is backend)
        ticket = reservation._ticket
        resources.update(pool=ticket.pool, runnable=ticket.target, observer=ticket.observer)
        eventually(lambda: ticket.receipt is not None and not ticket.observer.is_alive())
        receipt, binding = ticket.receipt, ticket.binding
        assert receipt.binding.kind == stage.upper()
        assert receipt.binding.delivery_generation == reservation.binding.delivery_generation
        participant, harness = compose(app, env.core, env.adapter)
        start(participant, harness)

        def destroyed(*args):
            callbacks.append(True)
            if baseline and failure != "reentry":
                return  # isolate return loss from the independent reentry crash
            try:
                assert not backend._lock.locked()
                if not baseline:
                    assert ticket.cleanup_active and not ticket.cleanup_done
                    assert ticket.pool_cleanup.phase is _CleanupPhase.DELETING
                assert ticket.pool is resources["pool"] and ticket.target is resources["runnable"]
                assert ticket.observer is resources["observer"] and not ticket.observer.is_alive()
                before = dict(calls)
                env.runner.recover_executor_resources()  # synchronous canonical reentry
                assert calls == before
                assert backend.observe(reservation).cleanup_pending
                assert not env.runner.all_executions_completed()
                assert not participant.observe().settled and not harness.app.quit_calls
            except Exception as error:
                errors.append(repr(error))
        resources["pool"].destroyed.connect(destroyed)
        generation = backend.observe_shutdown().generation
        allowed[0] = True
        env.runner.recover_executor_resources()
        if baseline and failure == "delete_return_loss":
            assert deleted[resource_kind] == 1 and not native_valid(resources[resource_kind])
            print("baseline native deletion succeeded; retrying lost return", flush=True)
            env.runner.recover_executor_resources()
            raise AssertionError("baseline unexpectedly survived double deletion")
        if failure != "reentry":
            assert backend.observe(reservation).cleanup_pending
            assert ticket.pool is resources["pool"] and ticket.target is resources["runnable"]
            assert ticket.observer is resources["observer"] and ticket.notify is not None
            assert not ticket.released and not harness.app.quit_calls
            assert not env.runner.all_executions_completed() and not participant.observe().settled
        if failure == "unknown":
            for _ in range(5):
                env.runner.recover_executor_resources()
                participant.drive()
                harness.scheduler.run_all()
            assert calls[resource_kind] == 1 and deleted[resource_kind] == 0
            assert native_valid(resources[resource_kind])
            assert not ticket.cleanup_done and not ticket.released and not harness.app.quit_calls
            assert backend.observe(reservation).receipt is receipt
            assert not errors
            return {"settled": False, "calls": calls, "deleted": deleted, "callbacks": len(callbacks)}
        armed[0] = False
        wait_for(participant, harness, lambda: harness.app.quit_calls == 1)
        assert not errors, errors
        assert calls == deleted == {"pool": 1, "runnable": 1}
        assert len(callbacks) == 1
        assert not native_valid(resources["pool"]) and not native_valid(resources["runnable"])
        assert ticket.pool is ticket.target is ticket.observer is ticket.notify is None
        assert ticket.cleanup_done and ticket.released and backend.observe_shutdown().settled
        assert backend.observe_shutdown().generation > generation
        assert backend.observe(reservation).receipt is receipt and ticket.binding is binding
        assert execution.physical_returned and execution.retired and len(env.provider.calls) == 1
        assert env.runner.all_executions_completed() and env.store.close_calls == 1
        return {"settled": True, "calls": calls, "deleted": deleted, "callbacks": len(callbacks)}
    finally:
        env.runner._executor_timer.stop()
        if participant is not None:
            participant._timer.stop()
        patch.undo()
        # Test fixture disposal only, after checking UNKNOWN remains blocked.
        # This cannot be used as production settlement evidence.
        for kind in ("pool", "runnable"):
            resource = resources.get(kind)
            if resource is not None and native_valid(resource):
                native_delete(resource)


if __name__ == "__main__":
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002)  # no OS crash dialog in the child
    print(json.dumps(probe(*sys.argv[1:4], baseline="--baseline" in sys.argv)), flush=True)
