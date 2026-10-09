"""ADR-0005 B案: executor 配送と canonical callback/observation の境界。

private fault injection は既存 suite に残す。本 suite の callback は delivery
や bound run を capture せず、configured executor だけが delivery を実行する。
"""

import ast
from dataclasses import fields, is_dataclass
from pathlib import Path

import pytest
from PySide6.QtCore import QRunnable, Qt

from app.services.persistence_chat_execution import PersistenceChatExecution
from app.workers.chat_worker_runner import ChatWorkerExecutionHandle, ChatWorkerRegistration
from test_persistence_chat_callback_delivery import finish_real, queued
from test_persistence_chat_execution import prepare, setup
from test_persistence_chat_leaf_continuation import pending_handoff
from test_persistence_chat_registration_recovery import finish


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "app/workers/chat_worker_runner.py"


def checked(errors):
    """Qt/adapter が callback 例外を回収しても assertion を pytest に渡す。"""
    def decorate(callback):
        def call(*args, **kwargs):
            try:
                return callback(*args, **kwargs)
            except AssertionError as error:
                errors.append(error)
                raise
        return call
    return decorate


def assert_no_delivery(value, seen=None):
    """Public payload projection のみ。_owner/_candidate/maps は辿らない。

    ChatWorker は正当な execution field。runner-private physical runnable
    とその bound method を識別し、一般的な worker.run を誤検知しない。
    """
    seen = seen if seen is not None else set()
    if id(value) in seen:
        return
    seen.add(id(value))
    target = getattr(value, "__self__", value)
    assert not (isinstance(target, QRunnable)
                and type(target).__module__ == "app.workers.chat_worker_runner")
    if isinstance(value, (ChatWorkerExecutionHandle, ChatWorkerRegistration)):
        for name, item in vars(value).items():
            if not name.startswith("_"):
                assert_no_delivery(item, seen)
        for name, member in vars(type(value)).items():
            if not name.startswith("_") and isinstance(member, property):
                assert_no_delivery(getattr(value, name), seen)
    elif is_dataclass(value) and not isinstance(value, type):
        for item in fields(value):
            if not item.name.startswith("_"):
                assert_no_delivery(getattr(value, item.name), seen)
    elif isinstance(value, (tuple, list)):
        for item in value:
            assert_no_delivery(item, seen)
    elif isinstance(value, dict):
        for key, item in value.items():
            assert_no_delivery(key, seen)
            assert_no_delivery(item, seen)


HANDLE_API = {
    "request_stop", "is_completed", "is_return_settled", "rejection_confirmed",
    "worker_proven_unstarted",
}
RECEIPT_API = {"bind", "registered_handle", "acceptance_uncertain", "frame_active"}


def test_documented_handle_receipt_surface_has_no_delivery_getter(qapp):
    # 新しい public getter は契約レビューを要する。private implementation
    # fields は API として enumerate しない。
    for cls, expected in ((ChatWorkerExecutionHandle, HANDLE_API),
                          (ChatWorkerRegistration, RECEIPT_API)):
        assert {name for name in vars(cls) if not name.startswith("_")} == expected
    env = setup()
    execution = prepare(env)
    env.adapter.advance()
    receipt, handle = execution.runner_registration, execution.handle
    assert set(name for name in vars(receipt) if not name.startswith("_")) == {"handle"}
    assert set(name for name in vars(handle) if not name.startswith("_")) == {
        "identity", "control", "dispatch_rejected", "invocation_continuation_pending",
    }
    assert receipt.handle is receipt.registered_handle is handle
    assert_no_delivery(receipt)
    assert_no_delivery(handle)
    finish(env, execution)
    assert_no_delivery(receipt)
    assert_no_delivery(handle)


@pytest.mark.parametrize("stage", ["original", "continuation"])
def test_actual_callbacks_publish_canonical_payloads(qapp, monkeypatch, stage):
    terminal, reserved, completed, predicates = [], [], [], []
    errors = []

    @checked(errors)
    def on_terminal(execution, decision):
        assert isinstance(execution, PersistenceChatExecution)
        assert not type(execution).__dataclass_params__.frozen
        assert execution is target
        assert decision is env.core.inspect(execution.ticket).semantic
        assert_no_delivery((execution, decision))
        terminal.append((execution, decision))
        env.adapter.advance()

    env = setup(on_terminal=on_terminal)
    start = env.runner.start

    def start_with_observer(worker, *, on_reserved=None, **kwargs):
        @checked(errors)
        def observe(handle):
            assert isinstance(handle, ChatWorkerExecutionHandle)
            assert_no_delivery(handle)
            reserved.append(handle)
            on_reserved(handle)
        return start(worker, on_reserved=observe, **kwargs)

    monkeypatch.setattr(env.runner, "start", start_with_observer)

    @checked(errors)
    def on_completed(handle):
        assert isinstance(handle, ChatWorkerExecutionHandle)
        assert_no_delivery(handle)
        completed.append(handle)

    env.runner.execution_completed.connect(on_completed, Qt.ConnectionType.DirectConnection)
    continuation = env.runner.continue_invocation

    def continue_with_observer(worker, handle, *, can_run):
        @checked(errors)
        def predicate(*args, **kwargs):
            assert args == () and kwargs == {}
            predicates.append((args, kwargs))
            assert_no_delivery((handle, target.runner_registration))
            return can_run()
        return continuation(worker, handle, can_run=predicate)

    monkeypatch.setattr(env.runner, "continue_invocation", continue_with_observer)
    target = prepare(env)
    if stage == "continuation":
        pending_handoff(env, target, monkeypatch)
    finish(env, target)
    assert not errors
    assert reserved == [target.handle]
    assert completed == [target.handle] * (1 if stage == "original" else 2)
    assert len(terminal) == len(env.provider.calls) == 1
    assert len(predicates) == int(stage == "continuation")


def intervene(env, execution, mode):
    if mode == "cancel":
        env.adapter.cancel(execution)
    elif mode == "shutdown":
        env.adapter.shutdown()
    env.adapter.advance()
    env.runner.recover_execution_return(execution.handle)
    env.runner.recover_invocation_continuation(execution.handle)
    assert_no_delivery((execution.handle, execution.runner_registration))


@pytest.mark.parametrize("stage", ["original", "continuation"])
@pytest.mark.parametrize("mode", ["advance", "cancel", "shutdown"])
@pytest.mark.parametrize("return_loss", [False, True])
def test_configured_synchronous_executor_retains_exact_duty(
        qapp, monkeypatch, stage, mode, return_loss):
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    submissions, notified, errors = [], [], []
    env.runner.execution_completed.connect(notified.append, Qt.ConnectionType.DirectConnection)

    @checked(errors)
    def provider_callback():
        # 正規 provider callback の再入。private submitted runnable は持たない。
        assert not execution.physical_returned and not execution.retired
        intervene(env, execution, mode)
        assert not execution.physical_returned and not execution.retired
        assert env.runner.live_execution_count == 1
        assert not notified

    env.provider.hook = provider_callback

    class SynchronousExecutor:
        synchronous_delivery = True
        @checked(errors)
        def start(self, job):
            submissions.append(id(job))
            job.run()  # configured executor authority: supported
            # delivery の帰還後も、この submission frame はまだ active。
            owns = (env.runner.owns_execution if stage == "original"
                    else env.runner.owns_invocation_continuation)
            assert owns(execution.handle)
            assert not execution.physical_returned and not execution.retired
            assert not notified
            if return_loss:
                raise MemoryError("synthetic synchronous executor return loss")

    env.runner._thread_pool = SynchronousExecutor()
    finish(env, execution)
    assert not errors
    assert len(submissions) == len(set(submissions)) == len(env.provider.calls) == 1
    assert notified == [execution.handle]
    assert env.runner.all_executions_completed()
    winner = env.core.inspect(execution.ticket).semantic
    intervene(env, execution, "cancel")
    assert env.core.inspect(execution.ticket).semantic is winner
    assert len(env.provider.calls) == len(submissions) == 1


@pytest.mark.parametrize("stage", ["original", "continuation"])
@pytest.mark.parametrize("mode", ["advance", "cancel", "shutdown"])
def test_real_pool_canonical_callbacks_cannot_settle_queued_or_active_delivery(
        qapp, monkeypatch, stage, mode):
    env = setup()
    execution = prepare(env)
    if stage == "continuation":
        pending_handoff(env, execution, monkeypatch)
    completed, callbacks, errors = [], [], []
    env.runner.execution_completed.connect(completed.append, Qt.ConnectionType.DirectConnection)

    @checked(errors)
    def provider_callback():
        callbacks.append(True)
        intervene(env, execution, "advance")
        assert not execution.physical_returned and not execution.retired
        assert not completed

    env.provider.hook = provider_callback
    with queued(env) as (pool, blocker):
        env.adapter.advance()
        assert len(pool.jobs) == 1
        # 外部 observer は job/run を取得せず canonical API のみを使う。
        for _ in range(3):
            intervene(env, execution, mode)
            assert env.runner.live_execution_count == 1
            assert not execution.physical_returned and not execution.retired
            assert not completed and not env.provider.calls
        blocker.release.set()
        assert pool.waitForDone(3_000)
        finish_real(env, execution, pool)
        assert not errors
        expected = int(stage == "continuation" or mode == "advance")
        assert len(env.provider.calls) == len(callbacks) == expected
        assert len(pool.jobs) == 1 and completed == [execution.handle]


def test_old_handle_notification_and_return_do_not_settle_current_execution(qapp):
    env = setup()
    first = prepare(env)
    finish(env, first)
    env.request = env.registry.accept(env.request.activation, request_id=env.request.request_id)
    second = prepare(env)
    with queued(env) as (pool, blocker):
        env.adapter.advance()
        old_handle = first.handle
        assert old_handle.identity != second.handle.identity
        old_handle.request_stop()
        env.runner.recover_execution_return(old_handle)
        env.runner.recover_invocation_continuation(old_handle)
        # 遅延 notification の配送 probe。payload は正規の old handle。
        env.runner.execution_completed.emit(old_handle)
        env.adapter.advance()
        assert env.runner.owns_execution(second.handle)
        assert not second.handle.is_completed()
        assert not second.physical_returned and not second.retired
        assert len(env.provider.calls) == 1
        blocker.release.set()
        assert pool.waitForDone(3_000)
        finish_real(env, second, pool, provider_limit=2)
    assert len(env.provider.calls) == 2


def test_production_ast_keeps_delivery_dependency_inside_runner():
    """Private class/slot dependency を runner 内に限定する静的 tripwire。

    全 .run を禁止しない。worker.run、storage thread.run は別の契約。
    reflection/security isolation の証明ではなく現行 dependency の検証。
    """
    runner_tree = ast.parse(RUNNER.read_text(encoding="utf-8-sig"))
    delivery_classes = {
        node.name for node in runner_tree.body
        if isinstance(node, ast.ClassDef)
        and any(isinstance(base, ast.Name) and base.id == "QRunnable" for base in node.bases)
    }
    assert delivery_classes == {"_AcceptedChatDelivery", "_InvocationContinuation"}
    violations = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if path != RUNNER:
                # These slots belong exclusively to ChatWorkerRunner; do not
                # forbid unrelated _candidate/_executions in other services.
                if ((isinstance(node, ast.Name) and node.id in delivery_classes)
                        or (isinstance(node, ast.Attribute)
                            and node.attr in delivery_classes | {"_delivery", "_continuations"})
                        or (isinstance(node, ast.ImportFrom)
                            and any(item.name in delivery_classes or (
                                node.module == "app.workers.chat_worker_runner" and item.name == "*")
                                    for item in node.names))):
                    violations.append((str(path.relative_to(ROOT)), node.lineno))
            if isinstance(node, ast.Attribute) and node.attr == "run":
                # Direct/retained bound delivery.run is prohibited even inside
                # runner; worker.run remains the accepted wrapper target.
                if (isinstance(node.value, ast.Name) and node.value.id in {"delivery", "job", "runnable"}
                        or isinstance(node.value, ast.Attribute) and node.value.attr == "_delivery"):
                    violations.append((str(path.relative_to(ROOT)), node.lineno))
    assert not violations

    routes = []
    for node in ast.walk(runner_tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id == "on_reserved":
            routes.append(("reserved", ast.unparse(node)))
            assert len(node.args) == 1 and ast.unparse(node.args[0]) == "handle" and not node.keywords
        elif isinstance(node.func, ast.Attribute) and node.func.attr == "emit" and (
                isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "execution_completed"):
            routes.append(("completed", ast.unparse(node)))
            assert len(node.args) == 1 and ast.unparse(node.args[0]) == "handle" and not node.keywords
        elif isinstance(node.func, ast.Attribute) and node.func.attr == "_can_run":
            routes.append(("predicate", ast.unparse(node)))
            assert not node.args and not node.keywords
    assert {kind for kind, _ in routes} == {"reserved", "completed", "predicate"}

    adapter_tree = ast.parse((ROOT / "app/services/persistence_chat_execution.py").read_text(encoding="utf-8-sig"))
    terminal_routes = []
    for node in ast.walk(adapter_tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "call_external" and len(node.args) >= 2
                and any(isinstance(item, ast.Attribute) and item.attr == "_on_terminal"
                        for item in ast.walk(node.args[1]))):
            terminal_routes.append(node)
            assert [ast.unparse(arg) for arg in node.args[2:]] == ["execution", "action.decision"]
            assert not node.keywords
    assert len(terminal_routes) == 1
