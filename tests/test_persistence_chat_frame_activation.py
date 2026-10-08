"""A1/A2: owner publication を guard exit ごと return accounting で保護する。"""

from threading import Event, Thread

import pytest

from app.services.persistence_chat_execution import InvocationPhase
import app.services.persistence_chat_execution as adapter_module
from app.services.openai_chat_service import OpenAIChatServiceCancelled
from app.workers.chat_worker import ChatWorker
from app.workers.chat_worker_runner import ChatWorkerDispatchRejected
from test_persistence_chat_execution import prepare, setup
from test_persistence_chat_leaf_continuation import pending_handoff
from test_persistence_chat_registration_recovery import finish


class ReleaseFault:
    """Release really succeeds; the exact publication guard then loses its return."""

    def __init__(self, lock, target, failures=1, callback=None):
        self.lock, self.target = lock, target
        self.failures, self.hits, self.callback = failures, 0, callback
        self.seen = []

    def _is_owned(self):
        return self.lock._is_owned()

    def __enter__(self):
        return self.lock.__enter__()

    def __exit__(self, *exc):
        frame = self.target()
        fail = self.failures and frame is not None and all(frame is not old for old in self.seen)
        if fail:
            self.seen.append(frame)
        self.lock.__exit__(*exc)
        if fail:
            self.failures -= 1
            self.hits += 1
            if self.callback is not None:
                self.callback()
            raise MemoryError("synthetic failure after actual lock release")


def action_active(action):
    # The baseline used an active byte; the corrected model uses frame identity.
    value = action.frame_active
    return bool(value[0]) if isinstance(value, bytearray) else value


def invocation_active(execution):
    if hasattr(execution, "invocation_frame_owner"):
        frame = execution.invocation_frame_owner[0]
        return frame is not None and not frame[0]
    return bool(execution.invocation_frame[0])


def action_activation_frame(action):
    if not action_active(action) or action.started:
        return None
    return action.frame_owner[0] if hasattr(action, "frame_owner") else action.frame_active


def invocation_activation_frame(execution):
    if not invocation_active(execution) or execution.invocation_phase is not InvocationPhase.ASSIGNED:
        return None
    return (execution.invocation_frame_owner[0] if hasattr(execution, "invocation_frame_owner")
            else execution.invocation_frame)


def callback(env, execution, mode):
    if mode == "cancel":
        env.adapter.cancel(execution)
    elif mode == "shutdown":
        env.adapter.shutdown()
    elif mode == "reentry":
        env.adapter.advance()
    elif mode == "concurrent":
        errors = []
        def advance():
            try:
                env.adapter.advance()
            except BaseException as error:
                errors.append(error)
        thread = Thread(target=advance)
        thread.start()
        thread.join(3)
        assert not thread.is_alive() and not errors


@pytest.mark.parametrize("stage", ["allocate", "dispatch", "continuation", "cleanup", "terminal"])
@pytest.mark.parametrize("failures", [1, 3])
@pytest.mark.parametrize("mode", [None, "reentry", "concurrent", "cancel", "shutdown"])
def test_a1_activation_guard_return_loss_redrives_exact_action(qapp, monkeypatch, stage, failures, mode):
    workers, cleanups, notifications, actions = [], [], [], []
    class ResourceWorker(ChatWorker):
        def dispose_unstarted(self):
            cleanups.append(self)
            super().dispose_unstarted()
    def factory(*a, **k):
        worker = ResourceWorker(*a, **k)
        workers.append(worker)
        if stage == "cleanup":
            env.adapter.cancel(execution)
        return worker
    env = setup(worker_factory=factory, on_terminal=lambda *a: notifications.append(a[1]))
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    elif stage == "terminal":
        env.adapter.advance()
        env.pool.run()
    run = env.adapter._run_action
    def target(action):
        if action.kind == stage:
            actions.append(action)
        return run(action)
    monkeypatch.setattr(env.adapter, "_run_action", target)
    def reentry():
        action = actions[-1]
        run(action)  # the same-thread duplicate frame must not account for this owner
        assert action_active(action) and not action.call.started
        callback(env, execution, mode)
    fault = ReleaseFault(env.adapter._lock,
                         lambda: action_activation_frame(actions[-1]) if actions else None,
                         failures, reentry)
    env.adapter._lock = fault
    for _ in range(failures):
        env.adapter.advance()
        assert fault.hits == len(actions)
        assert execution.pending_action is actions[0]
        assert not action_active(actions[0]) and not actions[0].call.started
    assert fault.hits == failures
    finish(env, execution)
    for _ in range(3):
        env.adapter.advance()
    assert all(action is actions[0] for action in actions)
    assert len(workers) <= 1 and len(env.provider.calls) <= 1
    expected_provider = stage != "cleanup" and (mode not in ("cancel", "shutdown")
                                               or stage in ("continuation", "terminal"))
    assert len(env.provider.calls) == int(expected_provider)
    assert len(notifications) == 1 and len(cleanups) <= 1
    assert execution.pending_action is None


def stage_environment(monkeypatch, stage):
    calls = dict(allocate=0, dispatch=0, continuation=0, cleanup=0, terminal=0)
    def record(name):
        assert not env.adapter._authority_scope_owned(execution)
        calls[name] += 1
    class ResourceWorker(ChatWorker):
        def dispose_unstarted(self):
            record("cleanup")
            super().dispose_unstarted()
    def factory(*a, **k):
        record("allocate")
        if stage == "cleanup":
            env.adapter.cancel(execution)
        return ResourceWorker(*a, **k)
    env = setup(worker_factory=factory, on_terminal=lambda *a: record("terminal"))
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    elif stage == "terminal":
        env.adapter.advance()
        env.pool.run()
    for name, kind in [("start", "dispatch"), ("continue_invocation", "continuation")]:
        original = getattr(env.runner, name)
        def tracked(*a, _call=original, _kind=kind, **k):
            record(_kind)
            return _call(*a, **k)
        monkeypatch.setattr(env.runner, name, tracked)
    return env, execution, calls


@pytest.mark.parametrize("stage", ["allocate", "dispatch", "continuation", "cleanup", "terminal", "invocation"])
@pytest.mark.parametrize("failures", [1, 3])
def test_return_fact_precedes_owner_cleanup_lock_failure(qapp, monkeypatch, stage, failures):
    env, execution, calls = stage_environment(monkeypatch, stage)
    if stage == "invocation":
        env.adapter.advance()
        assert env.adapter.enter(execution)
    actions = []
    run = env.adapter._run_action
    def tracked(action):
        if action.kind == stage:
            actions.append(action)
        return run(action)
    monkeypatch.setattr(env.adapter, "_run_action", tracked)
    def frame():
        return (execution.invocation_frame_owner[0] if stage == "invocation"
                else actions[-1].frame_owner[0] if actions else None)
    def target():
        return (invocation_activation_frame(execution) if stage == "invocation"
                else action_activation_frame(actions[-1]) if actions else None)
    base = env.adapter._lock
    acquire = base.acquire
    remaining = [failures]
    def cleanup_failure(*a, **k):
        token = frame()
        if token is not None and token[0] and remaining[0]:
            remaining[0] -= 1
            raise MemoryError("synthetic returned-owner cleanup acquisition failure")
        return acquire(*a, **k)
    monkeypatch.setattr(base, "acquire", cleanup_failure)
    fault = ReleaseFault(base, target)
    env.adapter._lock = fault
    if stage == "invocation":
        env.pool.run()
    else:
        try:
            env.adapter.advance()
        except MemoryError:
            pass
    token = frame()
    assert fault.hits == 1 and token is not None and token[0] == 1
    assert not (invocation_active(execution) if stage == "invocation" else actions[0].frame_active)
    assert not (execution.invocation_call.started if stage == "invocation" else actions[0].call.started)
    remaining[0] = 0
    finish(env, execution)
    assert len(env.provider.calls) <= 1
    if stage == "invocation":
        assert len(env.provider.calls) == 1
    else:
        assert calls[stage] == 1


@pytest.mark.parametrize("stage", ["allocate", "dispatch", "continuation", "cleanup", "terminal"])
@pytest.mark.parametrize("mode", [None, "reentry", "concurrent", "cancel", "shutdown"])
def test_a1_active_frame_cannot_be_stolen_after_external_return(qapp, monkeypatch, stage, mode):
    env, execution, calls = stage_environment(monkeypatch, stage)
    entered, release = Event(), Event()
    actions, errors = [], []
    execute = env.adapter._execute_action
    def blocked(action):
        execute(action)
        if action.kind == stage:
            actions.append(action)
            entered.set()
            assert release.wait(3)
            raise MemoryError("synthetic loss after exact external return")
    monkeypatch.setattr(env.adapter, "_execute_action", blocked)
    def drive():
        try:
            env.adapter.advance()
        except BaseException as error:
            errors.append(error)
    thread = Thread(target=drive)
    thread.start()
    try:
        assert entered.wait(2)
        action = actions[0]
        token = action.frame_owner[0]
        assert action.frame_active and not token[0] and action.call.physically_returned
        callback(env, execution, mode)
        with env.adapter._lock:
            assert env.adapter._advance_execution(execution, set()) is None
        env.adapter._run_action(action)
        assert action.frame_owner[0] is token and action.frame_active
        assert calls[stage] == 1
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive() and not errors
    monkeypatch.setattr(env.adapter, "_execute_action", execute)
    finish(env, execution)
    assert calls[stage] == 1 and len(env.provider.calls) <= 1


@pytest.mark.parametrize("stage", ["action", "invocation"])
def test_old_returned_frame_finally_cannot_release_replacement_owner(qapp, monkeypatch, stage):
    env = setup()
    execution = prepare(env)
    if stage == "invocation":
        env.adapter.advance()
        assert env.adapter.enter(execution)
    owners, actions, threads, errors = [], [], [], []
    entered, release = Event(), Event()
    run = env.adapter._run_action
    def tracked(action):
        if action.kind == "allocate":
            actions.append(action)
        return run(action)
    monkeypatch.setattr(env.adapter, "_run_action", tracked)
    def current():
        return (execution.invocation_frame_owner[0] if stage == "invocation"
                else actions[0].frame_owner[0] if actions else None)
    def blocked(*a, **k):
        owners.append(current())
        entered.set()
        assert release.wait(3)
        return original(*a, **k)
    if stage == "invocation":
        original = env.provider.stream_snapshot_with_metrics
        monkeypatch.setattr(env.provider, "stream_snapshot_with_metrics", blocked)
    else:
        original = env.adapter._factory
        monkeypatch.setattr(env.adapter, "_factory", blocked)
    base = env.adapter._lock
    acquire = base.acquire
    armed = [True]
    def acquire_with_reentry(*a, **k):
        token = current()
        if token is not None and token[0] and armed[0]:
            armed[0] = False
            owners.append(token)
            def redrive():
                try:
                    if stage == "invocation":
                        execution.worker.continue_snapshot_invocation()
                    else:
                        run(actions[0])
                except BaseException as error:
                    errors.append(error)
            thread = Thread(target=redrive)
            threads.append(thread)
            thread.start()
            assert entered.wait(2)
        return acquire(*a, **k)
    monkeypatch.setattr(base, "acquire", acquire_with_reentry)
    fault = ReleaseFault(base, lambda: invocation_activation_frame(execution) if stage == "invocation"
                         else action_activation_frame(actions[0]) if actions else None)
    env.adapter._lock = fault
    try:
        if stage == "invocation":
            env.pool.run()
        else:
            env.adapter.advance()
        assert fault.hits == 1 and len(owners) == 2 and owners[0][0] == 1
        assert current() is owners[1] and owners[1][0] == 0
        env.adapter.advance()
        assert current() is owners[1]
    finally:
        release.set()
        for thread in threads:
            thread.join(3)
    assert not errors and all(not thread.is_alive() for thread in threads)
    finish(env, execution)
    assert len(env.provider.calls) == 1


@pytest.mark.parametrize("boundary", ["before_call", "after_call", "provider_failure"])
@pytest.mark.parametrize("mode", [None, "reentry", "concurrent", "cancel", "shutdown"])
def test_a2_provider_call_boundary_preserves_exact_duty(qapp, monkeypatch, boundary, mode):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    assert env.adapter.enter(execution)
    attempt = execution.control.provider_entry_attempt
    invoke = adapter_module.call_external
    remaining = [3 if boundary == "before_call" else 1]
    def fault(receipt, *a, **k):
        if receipt is execution.invocation_call and remaining[0]:
            remaining[0] -= 1
            if boundary == "after_call":
                invoke(receipt, *a, **k)
            callback(env, execution, mode)
            raise MemoryError("synthetic provider wrapper boundary failure")
        return invoke(receipt, *a, **k)
    if boundary == "provider_failure":
        env.provider.error = MemoryError("synthetic provider exception")
        env.provider.hook = lambda: callback(env, execution, mode)
    else:
        monkeypatch.setattr(adapter_module, "call_external", fault)
    env.pool.run()
    assert not invocation_active(execution) and attempt.responsibility is execution
    if boundary == "before_call":
        assert execution.invocation_phase is InvocationPhase.ASSIGNED and not env.provider.calls
    else:
        assert execution.invocation_phase is InvocationPhase.RETURNED
        assert execution.invocation_call.physically_returned
    winner = env.core.inspect(execution.ticket).semantic
    finish(env, execution)
    assert len(env.provider.calls) == 1 and execution.invocation_phase is InvocationPhase.RETURNED
    if winner is not None:
        assert env.core.inspect(execution.ticket).semantic is winner


@pytest.mark.parametrize("mode", ["reentry", "concurrent", "cancel", "shutdown"])
def test_a2_running_provider_keeps_active_frame_until_physical_return(qapp, mode):
    entered, release = Event(), Event()
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    def provider_hook():
        assert not env.adapter._authority_scope_owned(execution)
        entered.set()
        assert release.wait(3)
    env.provider.hook = provider_hook
    thread = Thread(target=env.pool.run)
    thread.start()
    try:
        assert entered.wait(2)
        token = execution.invocation_frame_owner[0]
        assert invocation_active(execution) and not token[0]
        callback(env, execution, mode)
        env.adapter.advance()
        assert execution.invocation_frame_owner[0] is token and invocation_active(execution)
        assert not execution.physical_returned and len(env.provider.calls) == 1
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    finish(env, execution)
    assert not invocation_active(execution) and len(env.provider.calls) == 1


@pytest.mark.parametrize("mode", [None, "cancel", "shutdown"])
def test_a2_activation_fault_then_continuation_rejection_retains_duty(qapp, monkeypatch, mode):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    assert env.adapter.enter(execution)
    attempt = execution.control.provider_entry_attempt
    fault = ReleaseFault(env.adapter._lock, lambda: invocation_activation_frame(execution))
    env.adapter._lock = fault
    env.pool.run()
    env.pool.error = ChatWorkerDispatchRejected("synthetic continuation rejection")
    callback(env, execution, mode)
    winner = env.core.inspect(execution.ticket).semantic
    for _ in range(3):
        env.adapter.advance()
        assert not env.provider.calls and not invocation_active(execution)
        assert attempt.responsibility is execution and execution.invocation_phase is InvocationPhase.ASSIGNED
        assert not execution.physical_returned
    env.pool.error = None
    finish(env, execution)
    assert len(env.provider.calls) == 1
    assert env.core.inspect(execution.ticket).semantic is winner


@pytest.mark.parametrize("stage", ["runnable", "continuation"])
@pytest.mark.parametrize("mode", [None, "reentry", "concurrent", "cancel", "shutdown"])
def test_runner_delivery_activation_guard_return_loss_is_recoverable(qapp, monkeypatch, stage, mode):
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    env.adapter.advance()
    job = env.pool.jobs[0]
    name = "_run_lock" if stage == "runnable" else "_lock"
    def reentry():
        job.run()
        assert job._frame_active[0] and not job._return_fact[0]
        callback(env, execution, mode)
    fault = ReleaseFault(getattr(job, name), lambda: job._frame_active if job._frame_active[0] else None,
                         callback=reentry)
    setattr(job, name, fault)
    with pytest.raises(MemoryError):
        env.pool.run()
    assert fault.hits == 1 and job._return_fact[0] == 1 and not job._frame_active[0]
    assert not env.provider.calls
    job.run()  # a duplicate delivery cannot claim another return or start work
    finish(env, execution)
    assert len(env.provider.calls) == int(stage == "continuation")


@pytest.mark.parametrize("failures", [1, 3])
@pytest.mark.parametrize("mode", [None, "reentry", "concurrent", "cancel", "shutdown"])
def test_driver_activation_guard_return_loss_never_leaves_active_owner(qapp, failures, mode):
    env = setup()
    execution = prepare(env)
    def target():
        token = env.adapter._drive_owner[0]
        return token if token is not None and not token[0] else None
    fault = ReleaseFault(env.adapter._lock, target, failures, lambda: callback(env, execution, mode))
    env.adapter._lock = fault
    for _ in range(failures):
        with pytest.raises(MemoryError):
            env.adapter.advance()
        assert not env.adapter._driving and not env.provider.calls
    finish(env, execution)
    assert fault.hits == failures and len(env.provider.calls) <= 1


@pytest.mark.parametrize("stage", ["entry", "mailbox"])
@pytest.mark.parametrize("mode", [None, "reentry", "concurrent", "cancel", "shutdown"])
def test_entry_and_mailbox_guard_exit_does_not_leave_active_flags(qapp, monkeypatch, stage, mode):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    token = bytearray(1)
    drained = [False]
    drain = env.adapter._drain_events
    def observed(exact):
        drain(exact)
        drained[0] = True
    if stage == "mailbox":
        monkeypatch.setattr(env.adapter, "_drain_events", observed)
    def target():
        ready = (execution.control.provider_entry_committed and not execution.entry_coordinating
                 if stage == "entry" else drained[0] and not execution.consuming_events)
        return token if ready else None
    fault = ReleaseFault(env.adapter._lock, target, callback=lambda: callback(env, execution, mode))
    env.adapter._lock = fault
    if stage == "entry":
        with pytest.raises(MemoryError):
            env.adapter.enter(execution)
        assert execution.invocation_phase is InvocationPhase.ASSIGNED
        assert execution.control.provider_entry_attempt.responsibility is execution
    else:
        env.pool.run()  # mailbox retains/acknowledges semantic evidence despite notification return loss
    assert fault.hits == 1 and not execution.entry_coordinating and not execution.consuming_events
    winner = env.core.inspect(execution.ticket).semantic
    finish(env, execution)
    assert len(env.provider.calls) == 1
    if winner is not None:
        assert env.core.inspect(execution.ticket).semantic is winner


@pytest.mark.parametrize("failures", [1, 3])
@pytest.mark.parametrize("mode", [None, "reentry", "concurrent", "cancel", "shutdown"])
def test_a2_activation_guard_return_loss_preserves_accepted_invocation(qapp, monkeypatch, failures, mode):
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    assert env.adapter.enter(execution)
    attempt = execution.control.provider_entry_attempt
    def reentry():
        def duplicate():
            raise AssertionError("active invocation was called twice")
        with pytest.raises(OpenAIChatServiceCancelled):
            env.adapter._invoke(execution, duplicate)
        assert invocation_active(execution) and not execution.invocation_call.started
        callback(env, execution, mode)
    fault = ReleaseFault(env.adapter._lock,
                         lambda: invocation_activation_frame(execution),
                         failures, reentry)
    env.adapter._lock = fault
    for _ in range(failures):
        if env.pool.jobs:
            env.pool.run()
        else:
            env.adapter.advance()
            env.pool.run()
        assert not invocation_active(execution)
        assert not execution.invocation_call.started and not env.provider.calls
        assert attempt.responsibility is execution
        assert execution.invocation_phase is InvocationPhase.ASSIGNED
    assert fault.hits == failures
    finish(env, execution)
    assert len(env.provider.calls) == 1
    assert execution.invocation_phase is InvocationPhase.RETURNED
    assert execution.pending_action is None
