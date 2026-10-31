"""The active-TTS fixture's GUI lifetime, independently of the old AV."""
import gc
import json
import threading
import weakref

import pytest
from PySide6.QtCore import QObject, Qt
from shiboken6 import isValid

from app.services.tts_native_resources import _NativeResources
from app.services.tts_service import TtsFakeWorkerLaunch
from app.smoke.paths import IsolationError
from test_tts_service import service_factory, wait_until
import test_app_close_coordinator as existing


def native_graph(qapp, tmp_path, monkeypatch):
    constructor = existing.TtsService
    def create(**options):
        options.update(start_timeout_ms=10000, generation_timeout_ms=10000)
        return constructor(**options)
    monkeypatch.setattr(existing, 'TtsService', create)
    monkeypatch.setattr(TtsFakeWorkerLaunch, 'contract_tests', classmethod(lambda cls:cls.native_contract_tests()))
    return existing.make_active_tts_close_graph(qapp, tmp_path)


def watch(app, path):
    gui = threading.get_ident()
    roots = tuple(app.roots)
    nodes = {id(obj):obj for root in roots for obj in (root, *root.findChildren(QObject))}
    weak = [weakref.ref(obj) for obj in nodes.values()]
    events = []
    for index, obj in enumerate(nodes.values()):
        assert obj.thread() == app.gui.thread()
        def destroyed(*_args, label=index):
            event = dict(object=label, thread=threading.get_ident(), gui=gui)
            events.append(event)
            with path.open('a', encoding='utf-8') as stream:stream.write(json.dumps(event)+'\n')
        obj.destroyed.connect(destroyed, Qt.ConnectionType.DirectConnection)
    return weak, events


def collect_on_thread():
    failures = []
    def collect():
        try:gc.collect()
        except Exception as error:failures.append(error)
    worker = threading.Thread(target=collect)
    worker.start();worker.join(5)
    assert not worker.is_alive() and not failures


def assert_disposed(weak, events):
    assert all(ref() is None or not isValid(ref()) for ref in weak)
    assert len(events) == len(weak) and len({e['object'] for e in events}) == len(weak)
    assert all(e['thread'] == e['gui'] for e in events)


def start(app, qapp, tmp_path):
    lines = []
    app.tts.stderr_received.connect(lines.append)
    app.tts.generate('__slow__', tmp_path/'reference.wav', request_id='qt-life')
    wait_until(qapp, lambda:'qt-life' in ''.join(lines), timeout=12)
    return app.tts._process.resources


def test_normal_disposal_then_gc_on_next_native_creator(qapp, tmp_path, monkeypatch, service_factory):
    app = native_graph(qapp, tmp_path, monkeypatch)
    weak, events = watch(app, tmp_path/'destroyed.jsonl')
    run = start(app, qapp, tmp_path)
    app.finish_body()
    wait_until(qapp, lambda:app.qt_disposed, timeout=12)
    assert run.observe()[0].complete
    assert_disposed(weak, events)
    app.finish_body()
    assert app.dispose_roots() and len(events) == len(weak)
    app_ref = weakref.ref(app); del app
    original = _NativeResources._start_native
    collected = []
    def begin(owner):
        gc.collect();collected.append(threading.get_ident())
        return original(owner)
    monkeypatch.setattr(_NativeResources, '_start_native', begin)
    successor = service_factory(**TtsFakeWorkerLaunch.native_contract_tests().tts_options())
    success = [];successor.generation_succeeded.connect(success.append)
    successor.generate('synthetic', no_ref=True)
    wait_until(qapp, lambda:bool(success), timeout=12)
    assert successor.discard_generated_output(success[0].request_id, reservation_key=success[0].reservation_key)
    successor.shutdown();wait_until(qapp, successor.is_quiescent, timeout=12)
    assert successor._process.resources.observe()[0].complete
    assert collected and all(thread != threading.get_ident() for thread in collected)
    collect_on_thread()
    assert app_ref() is None  # no permanent native-parent pin after completion


@pytest.mark.parametrize('fault', ['body', 'shutdown'])
def test_failure_uses_same_appclose_and_gui_disposal(qapp, tmp_path, monkeypatch, fault):
    app = native_graph(qapp, tmp_path, monkeypatch)
    weak, events = watch(app, tmp_path/'destroyed.jsonl')
    if fault == 'shutdown':
        run = start(app, qapp, tmp_path)
        original = app.coordinator._shutdown_steps
        steps = []
        first = [True]
        for name, owner, callback in original:
            if name == 'tts':
                def shutdown(owned=callback):
                    if first[0]:first[0]=False;raise RuntimeError('synthetic shutdown failure')
                    return owned()
                callback = shutdown
            steps.append((name, owner, callback))
        app.coordinator._shutdown_steps = tuple(steps)
        app.finish_body()
        assert isValid(app.window) and not app.qt_disposed
    else:
        service = app.tts
        monkeypatch.setattr(existing, 'make_active_tts_close_graph', lambda *_:app)
        first = [True]
        def fail_body_wait(predicate, timeout_ms=5000):
            wait_until(qapp, predicate, timeout=12)
            if first[0]:
                first[0] = False
                raise AssertionError('synthetic body failure after actual Worker entry')
        monkeypatch.setattr(existing, 'wait_until', fail_body_wait)
        with pytest.raises(AssertionError, match='synthetic'):
            existing.test_real_qprocess_active_tts_shutdown_reaches_global_barrier(qapp, tmp_path)
        run = service._process.resources
    wait_until(qapp, lambda:app.qt_disposed, timeout=12)
    assert run.observe()[0].complete
    assert_disposed(weak, events)


def test_failed_close_request_retains_same_graph_until_retry(qapp, tmp_path, monkeypatch):
    app = native_graph(qapp, tmp_path, monkeypatch)
    weak, events = watch(app, tmp_path/'destroyed.jsonl')
    run = start(app, qapp, tmp_path)
    with monkeypatch.context() as fault:
        def unavailable():raise RuntimeError('synthetic AppClose entry failure')
        fault.setattr(app.coordinator, 'request_close', unavailable)
        with pytest.raises(RuntimeError, match='AppClose entry'):app.finish_body()
        assert not app.qt_disposed and not events
        collect_on_thread()
        assert all(ref() is not None and isValid(ref()) for ref in weak)
    app.finish_body();wait_until(qapp, lambda:app.qt_disposed, timeout=12)
    assert run.observe()[0].complete
    assert_disposed(weak, events)


@pytest.mark.parametrize('fault', ['witness', 'receipt'])
def test_unknown_retains_graph_across_gc_then_releases_after_return(qapp, tmp_path, monkeypatch, fault):
    app = native_graph(qapp, tmp_path, monkeypatch)
    weak, events = watch(app, tmp_path/'destroyed.jsonl')
    run = start(app, qapp, tmp_path)
    hold = [True]
    if fault == 'witness':
        original = run.poll_return
        def poll():
            if hold[0]:raise IsolationError('synthetic owner witness UNKNOWN')
            return original()
        monkeypatch.setattr(run, 'poll_return', poll)
    else:
        original = run.acknowledge
        monkeypatch.setattr(run, 'acknowledge', lambda sequence:None if hold[0] else original(sequence))
    app.finish_body()
    try:
        wait_until(qapp, lambda:run._owner_cleaned, timeout=12)
        assert not run.observe()[0].complete and not app.qt_disposed and not events
        assert run.thread_handle.value
        # A caller watchdog can unwind while the same cleanup owner is held.
        # This is not an extension or weakening of any Worker operation timeout.
        with pytest.raises(AssertionError, match='condition was not reached'):
            wait_until(qapp, lambda:app.qt_disposed, timeout=.02)
        app_ref = weakref.ref(app)
        del app
        collect_on_thread()
        assert app_ref() is not None and all(ref() is not None and isValid(ref()) for ref in weak)
        app = app_ref()
    finally:hold[0] = False
    wait_until(qapp, lambda:app.qt_disposed, timeout=12)
    assert run.observe()[0].complete
    assert_disposed(weak, events)


def test_delete_request_without_dispatch_is_not_complete(qapp, tmp_path, monkeypatch):
    from app.product_composition import ProductComposition
    app = native_graph(qapp, tmp_path, monkeypatch)
    weak, events = watch(app, tmp_path/'destroyed.jsonl')
    run = start(app, qapp, tmp_path)
    pending = []
    # The event loop may have ended: scheduling a callback is not its execution.
    monkeypatch.setattr(app, 'schedule_disposal', lambda *_:pending.append(app.dispose_roots))
    app.finish_body()
    wait_until(qapp, lambda:app.quit_calls == 1, timeout=12)
    assert pending and not app.qt_disposed and not events
    assert run.observe()[0].complete
    with monkeypatch.context() as fault:
        # Accept a real DeferredDelete but do not dispatch it in this GUI frame.
        def post_only(native):native.deleteLater();return False
        fault.setattr(ProductComposition, '_delete', staticmethod(post_only))
        assert not app.dispose_roots()
        assert not app.qt_disposed and not events
        collect_on_thread()
        assert all(ref() is not None and isValid(ref()) for ref in weak)
    assert app.dispose_roots()
    assert_disposed(weak, events)
    pending.clear()


@pytest.mark.parametrize('fault', ['before', 'partial', 'return_loss'])
def test_transient_disposal_failure_redrives_without_caller(qapp, tmp_path, monkeypatch, fault):
    from app.product_composition import ProductComposition
    app = native_graph(qapp, tmp_path, monkeypatch)
    weak, events = watch(app, tmp_path/'destroyed.jsonl')
    run = start(app, qapp, tmp_path)
    target = app.window if fault == 'before' else app.tts
    original = ProductComposition._delete
    first = [True];calls = []
    def flaky(native):
        calls.append(id(native))
        if native is target and first[0]:
            first[0] = False
            if fault == 'return_loss':original(native)
            raise OSError('synthetic one-time disposal return failure')
        return original(native)
    with monkeypatch.context() as injection:
        injection.setattr(ProductComposition, '_delete', staticmethod(flaky))
        app.finish_body()
        # No manual dispose/re-close: the same GUI duty must redrive itself.
        wait_until(qapp, lambda:app.qt_disposed, timeout=12)
        assert not first[0] and run.observe()[0].complete
        assert calls.count(id(target)) >= (1 if fault == 'return_loss' else 2)
        assert_disposed(weak, events)
    app_ref = weakref.ref(app)
    del target, app
    collect_on_thread()
    assert app_ref() is None


def test_wrong_thread_cannot_dispose_or_close(qapp, tmp_path, monkeypatch):
    app = native_graph(qapp, tmp_path, monkeypatch)
    weak, events = watch(app, tmp_path/'destroyed.jsonl')
    refused = []
    def attempt():
        for operation in (lambda:existing.ActiveTtsCloseApplication(qapp), app.dispose_roots, app.finish_body):
            try:operation()
            except RuntimeError:refused.append(True)
    worker = threading.Thread(target=attempt);worker.start();worker.join(5)
    assert not worker.is_alive() and refused == [True, True, True] and not events
    app.finish_body();wait_until(qapp, lambda:app.qt_disposed, timeout=12)
    assert_disposed(weak, events)
