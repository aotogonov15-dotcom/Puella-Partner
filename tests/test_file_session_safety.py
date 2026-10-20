"""F4: canonical outcomes, queue shutdown and native-return responsibility."""
from concurrent.futures import Future
from threading import Event, Thread

import pytest

from app.services import emergency_backup as e


def start_session(root, monkeypatch=None):
    session = e._FileSession(root)
    errors = []
    def run():
        try:
            session.serve()
        except BaseException as error:
            errors.append(error)
    worker = Thread(target=run)
    worker.start()
    session.entered.result()
    return session, worker, errors


def stop(session, worker):
    session.stop()
    worker.join(5)
    assert not worker.is_alive()
    # Native thread has returned; the original notification may arrive later.
    assert not session.returned.is_set()
    session.observe_return()
    assert session.returned.is_set()


@pytest.mark.parametrize("loss", ["none", "before", "after", "exception_before", "exception_after"])
def test_operation_outcome_is_independent_of_reply_publication(tmp_path, monkeypatch, loss):
    calls, created = [], []
    class Fault(Future):
        def __init__(self):
            super().__init__()
            created.append(self)
        def set_result(self, value):
            if len(created) >= 3 and loss == "before":
                raise OSError("synthetic pre-publication failure")
            super().set_result(value)
            if len(created) >= 3 and loss == "after":
                raise OSError("synthetic publication return loss")
        def set_exception(self, error):
            if loss == "exception_before":
                raise OSError("synthetic exception pre-publication failure")
            super().set_exception(error)
            if loss == "exception_after":
                raise OSError("synthetic exception publication loss")
    monkeypatch.setattr(e, "Future", Fault)
    session, worker, errors = start_session(tmp_path / "files")
    try:
        assert session.call(lambda: calls.append("first") or 17) == 17
        def failure():
            calls.append("failure")
            raise ValueError("synthetic operation failure")
        with pytest.raises(ValueError):
            session.call(failure)
        assert session.call(lambda: calls.append("second") or 19) == 19
    finally:
        stop(session, worker)
    assert calls == ["first", "failure", "second"] and not errors
    with pytest.raises(RuntimeError, match="closed"):
        session.call(lambda: pytest.fail("operation after session return"))


def test_closing_drains_accepted_pending_and_rejects_enqueue_race(tmp_path):
    session, worker, errors = start_session(tmp_path / "files")
    active, release, values = Event(), Event(), []
    def hold():
        active.set()
        assert release.wait(5)
        values.append("active")
    first = Thread(target=lambda: session.call(hold))
    first.start()
    assert active.wait(3)
    second = Thread(target=lambda: session.call(lambda: values.append("pending")))
    second.start()
    with session.condition:
        assert session.condition.wait_for(lambda: bool(session.commands), timeout=3)
    session.stop()
    with pytest.raises(RuntimeError):
        session.call(lambda: values.append("late"))
    release.set()
    for thread in (first, second, worker):
        thread.join(5)
        assert not thread.is_alive()
    assert values == ["active", "pending"] and not errors
    assert not session.returned.is_set()
    session.observe_return()


def test_worker_failure_settles_pending_and_concurrent_enqueue(tmp_path, monkeypatch):
    session, worker, errors = start_session(tmp_path / "files")
    active, release, replies = Event(), Event(), []
    original = e._FileReply.finish
    def fatal(reply, *args, **kwargs):
        if args == ("first",):
            raise SystemExit("synthetic worker failure before canonical publication")
        return original(reply, *args, **kwargs)
    monkeypatch.setattr(e._FileReply, "finish", fatal)
    def call(operation):
        try:
            replies.append(session.call(operation))
        except BaseException as error:
            replies.append(type(error).__name__)
    def hold():
        active.set()
        assert release.wait(5)
        return "first"
    first = Thread(target=call, args=(hold,))
    first.start()
    assert active.wait(3)
    second = Thread(target=call, args=(lambda: pytest.fail("pending operation after worker failure"),))
    second.start()
    with session.condition:
        assert session.condition.wait_for(lambda: bool(session.commands), timeout=3)
    release.set()
    for thread in (first, second, worker):
        thread.join(5)
        assert not thread.is_alive()
    assert replies == ["SystemExit", "SystemExit"] and len(errors) == 1
    assert not session.running
    with pytest.raises(RuntimeError):
        session.call(lambda: None)
    session.observe_return()


def test_synchronous_reply_callback_reentry_does_not_wait_on_itself(tmp_path, monkeypatch):
    session, worker, errors = start_session(tmp_path / "files")
    original = e._FileReply.__init__
    observed = []
    def init(reply):
        original(reply)
        def reenter(_):
            try:
                session.call(lambda: pytest.fail("reentrant operation"))
            except RuntimeError:
                observed.append("rejected")
        reply.future.add_done_callback(reenter)
    monkeypatch.setattr(e._FileReply, "__init__", init)
    assert session.call(lambda: "once") == "once"
    stop(session, worker)
    assert observed == ["rejected"] and not errors


def test_completion_publication_loss_is_not_native_return_loss(tmp_path):
    session, worker, errors = start_session(tmp_path / "files")
    assert session.call(lambda: 1) == 1
    session.stop()
    worker.join(5)
    assert not worker.is_alive() and not session.returned.is_set()
    session.observe_return()
    assert session.returned.is_set() and not session.completion.done()
    # Delayed completion is still an independent owner notification.
    session.completion.set_result(None)
    assert not errors


@pytest.mark.parametrize("loss", ["before", "after"])
def test_session_queue_publication_loss_is_not_a_second_operation(tmp_path, loss):
    from types import SimpleNamespace
    queue = e._MaintenanceQueue()
    original = queue.put
    def put(item):
        if loss == "before":
            raise OSError("synthetic pre-registration failure")
        original(item)
        raise OSError("synthetic registration return loss")
    queue.put = put
    host = SimpleNamespace(_files_root=tmp_path / "files", _maintenance_files=queue)
    values, errors = [], []
    def owner():
        try:
            with e.EmergencyBackup.maintenance_file_session(host) as call:
                values.append(call(lambda: "once"))
        except BaseException as error:
            errors.append(type(error).__name__)
    thread = Thread(target=owner)
    thread.start()
    if loss == "after":
        serve, completion = queue.get(timeout=3)
        worker = Thread(target=serve)
        worker.start()
        worker.join(5)
        assert not worker.is_alive()
        serve.__self__.observe_return()  # native observation, notification lost
        assert not completion.done()
    thread.join(5)
    assert not thread.is_alive()
    assert (values, errors) == (([], ["OSError"]) if loss == "before" else (["once"], []))


def test_outer_file_session_failure_after_last_reply_reaches_owner(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    original = e.EmergencyFiles.locked
    @contextmanager
    def release_failure(files):
        with original(files):
            yield
        raise OSError("synthetic exclusion release failure")
    monkeypatch.setattr(e.EmergencyFiles,"locked",release_failure)
    host = SimpleNamespace(_files_root=tmp_path/"files",_maintenance_files=e._MaintenanceQueue())
    calls, errors, worker_errors = [], [], []
    def owner():
        try:
            with e.EmergencyBackup.maintenance_file_session(host) as call:
                calls.append(call(lambda: "once"))
        except BaseException as error:
            errors.append(type(error).__name__)
    thread=Thread(target=owner)
    thread.start()
    serve,completion=host._maintenance_files.get(timeout=3)
    def run():
        try: serve()
        except BaseException as error: worker_errors.append(type(error).__name__)
    worker=Thread(target=run)
    worker.start();worker.join(5)
    assert not worker.is_alive()
    serve.__self__.observe_return()
    thread.join(5)
    assert not thread.is_alive() and calls == ["once"]
    assert errors == worker_errors == ["OSError"]
