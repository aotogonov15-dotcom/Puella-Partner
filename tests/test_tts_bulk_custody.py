"""Synthetic bytes/Windows HANDLEs only; no SID, ACL, models, GPU or trial."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes as w
import hashlib
import json
import threading
import time

import pytest

from app.smoke import stage_b_dependencies as dependencies, paths
from app.smoke.tts_entry_assets import retain_items
from app.services import fresh_private_directory


@pytest.fixture(name='tmp_path')
def short_case_directory(tmp_path_factory):
    return tmp_path_factory.mktemp('b')


class KernelProxy:
    """Fault injection delegates to the unchanged, frozen native guard."""
    def __init__(self, base, **overrides):
        self.base = base
        self.__dict__.update(overrides)

    def __getattr__(self, name):
        return getattr(self.base, name)


class CustodyMetrics:
    """Test-local elapsed-time tree, not an owner, authority or profiler thread.

    A timing failure invalidates timing, never repeats/skips the delegated call.
    Only exclusive rows may be summed. Inclusive rows overlap their children.
    """
    def __init__(self, clock=time.perf_counter_ns, *, timed=True):
        self.clock, self.timed = clock, timed
        self.owner = threading.get_ident()
        self.scope, self.stage = 'case', 'setup'
        self.rows, self.stack = {}, []
        self.reason = None
        self.accounting_valid = True
        self.foreign_calls = 0
        self.root_ns = 0

    def stamp(self):
        try:
            value = self.clock()
            if type(value) is not int: raise ValueError()
            return value
        except Exception:
            self.reason = 'CLOCK_UNKNOWN'
            return None

    def begin(self, operation):
        key = (self.scope, self.stage, operation)
        try:
            row = self.rows.setdefault(key, dict(calls=0, python_exceptions=0, inclusive_ns=0,
                                                 exclusive_ns=0, requested_bytes=0,
                                                 returned_bytes=0, hashed_bytes=0))
            row['calls'] += 1
            frame = dict(row=row, start=self.stamp() if self.timed else None, children=0)
            self.stack.append(frame)
            return frame
        except Exception:
            self.accounting_valid = False
            self.reason = 'ACCOUNTING_UNKNOWN'
            return None

    def end(self, frame, *, failed=False):
        if frame is None: return
        try:
            end = self.stamp() if self.timed else None
            assert self.stack.pop() is frame
            frame['row']['python_exceptions'] += int(failed)
            if not self.timed: return
            if frame['start'] is None or end is None: return
            elapsed = end-frame['start']
            exclusive = elapsed-frame['children']
            if elapsed < 0 or exclusive < 0: raise ValueError()
            frame['row']['inclusive_ns'] += elapsed
            frame['row']['exclusive_ns'] += exclusive
            if self.stack: self.stack[-1]['children'] += elapsed
            else: self.root_ns += elapsed
        except Exception:
            self.accounting_valid = False
            self.reason = 'ACCOUNTING_UNKNOWN'

    @contextmanager
    def span(self, operation):
        frame, failed = self.begin(operation), True
        try:
            yield
            failed = False
        finally:
            self.end(frame, failed=failed)

    @contextmanager
    def phase(self, scope, stage):
        before = self.scope, self.stage
        self.scope, self.stage = scope, stage
        try:
            with self.span('phase_wall'): yield
        finally:
            self.scope, self.stage = before

    def call(self, operation, function, *args, **kwargs):
        if threading.get_ident() != self.owner:
            self.foreign_calls += 1
            return function(*args, **kwargs)
        with self.span(operation):
            return function(*args, **kwargs)

    def bytes(self, operation, field, amount):
        try:
            self.rows[(self.scope, self.stage, operation)][field] += amount
        except Exception:
            self.reason = 'BYTE_ACCOUNTING_UNKNOWN'

    def report(self):
        status = 'UNKNOWN' if self.reason or self.stack else ('MEASURED' if self.timed else 'COUNT_ONLY')
        counts_known = self.accounting_valid and not self.stack
        rows = []
        for (scope, stage, operation), values in sorted(self.rows.items()):
            row = dict(scope=scope, stage=stage, operation=operation, **values)
            if status != 'MEASURED':
                row.update(inclusive_ns='UNKNOWN', exclusive_ns='UNKNOWN')
            if not counts_known:
                row.update(calls='UNKNOWN', python_exceptions='UNKNOWN')
            applicable = ({'requested_bytes','returned_bytes'} if operation=='native.ReadFile'
                          else {'hashed_bytes'} if operation in {'hash.create','hash.update'} else set())
            for field in ('requested_bytes','returned_bytes','hashed_bytes'):
                if field not in applicable: row[field]='NOT_APPLICABLE'
                elif status=='UNKNOWN': row[field]='UNKNOWN'
            rows.append(row)
        return dict(status=status, reason=self.reason or ('UNBALANCED_STACK' if self.stack else None),
                    call_counts_status='OBSERVED' if counts_known else 'UNKNOWN', unit='elapsed_nanoseconds',
                    rows=rows, ignored_foreign_calls=self.foreign_calls,
                    measured_root_ns=self.root_ns if status=='MEASURED' else 'UNKNOWN',
                    time_kind='wall including Python/guard/FFI/wait, not kernel CPU',
                    sum_rule='exclusive only; inclusive rows contain children',
                    missing_row=('no delegated call observed in this measured thread/domain'
                                 if counts_known else 'UNKNOWN'),
                    kernel_cpu_time='UNKNOWN', output_and_pytest_flush='UNKNOWN')


class TimedNative:
    """Forward ctypes ABI assignment to the existing guarded callable."""
    def __init__(self, metrics, operation, target):
        object.__setattr__(self, '_metrics', metrics)
        object.__setattr__(self, '_operation', operation)
        object.__setattr__(self, '_target', target)

    def __getattr__(self, name): return getattr(self._target, name)
    def __setattr__(self, name, value): setattr(self._target, name, value)

    def __call__(self, *args, **kwargs):
        metric, operation = self._metrics, self._operation
        if threading.get_ident() != metric.owner:
            return metric.call(operation, self._target, *args, **kwargs)
        with metric.span('proxy_dispatch'):
            result = metric.call(operation, self._target, *args, **kwargs)
            if operation == 'native.ReadFile':
                try:
                    metric.bytes(operation, 'requested_bytes', args[2])
                    if result:
                        metric.bytes(operation, 'returned_bytes', args[3]._obj.value)
                    else:
                        metric.reason = 'READ_RESULT_BYTES_UNKNOWN'
                except Exception:
                    metric.reason = 'BYTE_ACCOUNTING_UNKNOWN'
            return result


class TimedKernel(KernelProxy):
    operations = frozenset({'CreateFileW','GetFileInformationByHandleEx',
                            'GetFinalPathNameByHandleW','ReadFile','CloseHandle'})

    def __init__(self, base, metrics):
        super().__init__(base)
        self.metrics, self.functions = metrics, {}

    def __getattr__(self, name):
        if name not in self.operations: return getattr(self.base, name)
        if name not in self.functions:
            self.functions[name] = TimedNative(self.metrics, 'native.'+name, getattr(self.base,name))
        return self.functions[name]


class TimedHash:
    def __init__(self, metrics, target): self.metrics, self.target = metrics, target
    def __getattr__(self, name): return getattr(self.target, name)
    def update(self, data):
        result = self.metrics.call('hash.update', self.target.update, data)
        try: self.metrics.bytes('hash.update', 'hashed_bytes', memoryview(data).nbytes)
        except Exception: self.metrics.reason = 'BYTE_ACCOUNTING_UNKNOWN'
        return result
    def hexdigest(self): return self.metrics.call('hash.hexdigest', self.target.hexdigest)
    def digest(self): return self.metrics.call('hash.digest', self.target.digest)


class TimedScope:
    """Time enter/exit independently; preserve original context suppression."""
    def __init__(self, metrics, scope, context):
        self.metrics, self.scope, self.context = metrics, scope, context

    def __enter__(self):
        with self.metrics.phase(self.scope, 'admission'):
            result = self.context.__enter__()
        self.previous = self.metrics.scope, self.metrics.stage
        self.metrics.scope, self.metrics.stage = self.scope, 'body'
        self.body = self.metrics.begin('phase_wall')
        return result

    def __exit__(self, *error):
        self.metrics.end(self.body, failed=error[0] is not None)
        self.metrics.scope, self.metrics.stage = self.previous
        with self.metrics.phase(self.scope, 'release'):
            return self.context.__exit__(*error)


def install_metrics(monkeypatch, metrics):
    from app.smoke import tts_entry_assets, tts_source_pin
    kernel = paths._kernel32
    monkeypatch.setattr(paths, '_kernel32', TimedKernel(kernel, metrics))
    for module, name, label in ((dependencies,'_snapshot','leaf.snapshot'),
            (fresh_private_directory,'_facts','ancestor.facts'),
            (tts_entry_assets,'check_item','content.verify'),
            (tts_source_pin,'lexical_path','path.lexical'),
            (dependencies._NativeReader,'read','reader.read')):
        target = getattr(module, name)
        def measured(*args, _target=target, _label=label, **kwargs):
            return metrics.call(_label, _target, *args, **kwargs)
        monkeypatch.setattr(module, name, measured)
    factory = hashlib.sha256
    def hashing(*args, **kwargs):
        target = metrics.call('hash.create',factory,*args,**kwargs)
        initial = args[0] if args else kwargs.get('string',b'')
        try: metrics.bytes('hash.create','hashed_bytes',memoryview(initial).nbytes)
        except Exception: metrics.reason='BYTE_ACCOUNTING_UNKNOWN'
        return TimedHash(metrics,target)
    monkeypatch.setattr(hashlib, 'sha256', hashing)


def test_metrics_nested_exclusive_times_partition_elapsed_wall():
    ticks = iter([0,10,20,40,70,100])
    metrics = CustodyMetrics(lambda:next(ticks))
    with metrics.span('root'):
        with metrics.span('parent'):
            assert metrics.call('leaf',lambda:7)==7
    report = metrics.report()
    rows = {row['operation']:row for row in report['rows']}
    assert report['status']=='MEASURED' and report['measured_root_ns']==100
    assert (rows['root']['inclusive_ns'],rows['root']['exclusive_ns'])==(100,40)
    assert (rows['parent']['inclusive_ns'],rows['parent']['exclusive_ns'])==(60,40)
    assert (rows['leaf']['inclusive_ns'],rows['leaf']['exclusive_ns'])==(20,20)
    assert sum(row['exclusive_ns'] for row in rows.values())==100


@pytest.mark.parametrize('failed_clock_call',[1,2])
def test_metrics_clock_failure_is_unknown_without_repeating_delegation(failed_clock_call):
    stamps, calls = [0], []
    def clock():
        stamps[0] += 1
        if stamps[0]==failed_clock_call: raise RuntimeError('synthetic clock')
        return stamps[0]*10
    metrics = CustodyMetrics(clock)
    result = object()
    assert metrics.call('delegate',lambda:(calls.append(1)or result)) is result
    report = metrics.report()
    assert calls==[1] and not metrics.stack and report['status']=='UNKNOWN'
    assert report['rows'][0]['inclusive_ns']=='UNKNOWN'
    assert report['rows'][0]['exclusive_ns']=='UNKNOWN'


def test_metrics_preserves_exception_identity_and_ctypes_abi():
    metrics = CustodyMetrics()
    original = ValueError('synthetic exception')
    calls = []
    class Function:
        argtypes = None
        restype = None
        def __call__(self,*args):calls.append(args);raise original
    target = Function()
    function = TimedNative(metrics,'native.CloseHandle',target)
    signature = [w.HANDLE]
    function.argtypes, function.restype = signature, w.BOOL
    assert target.argtypes is signature and target.restype is w.BOOL
    assert function.argtypes is signature and function.restype is w.BOOL
    with pytest.raises(ValueError) as failure:function(123)
    assert failure.value is original and calls==[(123,)] and not metrics.stack
    assert metrics.report()['status']=='MEASURED'


def test_metrics_missing_byte_observation_does_not_replace_native_result():
    metrics, calls = CustodyMetrics(), []
    result = object()
    function = TimedNative(metrics,'native.ReadFile',lambda *a:(calls.append(1)or result))
    assert function(123,None,7,object(),None) is result
    assert calls==[1] and metrics.report()['status']=='UNKNOWN'


def test_metrics_accounting_failure_is_unknown_without_repeating_delegation():
    metrics, calls = CustodyMetrics(), []
    class Unavailable(dict):
        def setdefault(self,*args):raise RuntimeError('synthetic accounting')
    metrics.rows = Unavailable()
    assert metrics.call('delegate',lambda:(calls.append(1)or 7))==7
    report = metrics.report()
    assert calls==[1] and report['status']=='UNKNOWN'
    assert report['call_counts_status']==report['missing_row']=='UNKNOWN'


def test_metrics_backwards_clock_invalidates_time_without_changing_result():
    ticks = iter([10,5])
    metrics = CustodyMetrics(lambda:next(ticks))
    assert metrics.call('delegate',lambda:7)==7
    report = metrics.report()
    assert report['status']=='UNKNOWN'
    assert report['rows'][0]['inclusive_ns']==report['rows'][0]['exclusive_ns']=='UNKNOWN'


def test_metrics_hash_observation_preserves_result_and_counts_buffer_bytes():
    metrics = CustodyMetrics()
    payload = memoryview(bytearray(8)).cast('I')
    target = hashlib.sha256()
    proxy = TimedHash(metrics,target)
    assert proxy.update(payload) is None
    expected = hashlib.sha256(payload).hexdigest()
    assert proxy.hexdigest()==expected and proxy.digest()==target.digest()
    rows = {r['operation']:r for r in metrics.report()['rows']}
    assert rows['hash.update']['hashed_bytes']==8
    assert rows['hash.update']['calls']==rows['hash.hexdigest']['calls']==rows['hash.digest']['calls']==1
    class Unobservable:
        def update(self,_):return 7
    assert TimedHash(metrics,Unobservable()).update(object())==7
    assert metrics.report()['status']=='UNKNOWN'


@pytest.mark.parametrize('enter_fails,suppress',[(False,False),(False,True),(True,False)])
def test_metrics_scope_preserves_enter_exit_and_suppression(enter_fails,suppress):
    metrics, calls = CustodyMetrics(), []
    original = ValueError('synthetic scope')
    class Context:
        def __enter__(self):
            calls.append('enter')
            if enter_fails:raise original
            return 7
        def __exit__(self,*error):
            calls.append(('exit',error[1]))
            return suppress
    def execute():
        with TimedScope(metrics,'outer',Context()) as value:
            assert value==7
            raise original
    if suppress:execute()
    else:
        with pytest.raises(ValueError) as failure:execute()
        assert failure.value is original
    assert calls==(['enter']if enter_fails else ['enter',('exit',original)])
    assert not metrics.stack and metrics.report()['status']=='MEASURED'


def test_metrics_overhead_pure_controls(tmp_path,record_property):
    iterations = 512
    samples = dict(direct=[],count_only=[],timed=[],proxy_timed=[],clock_pairs=[])
    def nothing():return 7
    for _ in range(3):
        for name in ('direct','count_only','timed','proxy_timed','clock_pairs'):
            metric = CustodyMetrics(timed=name!='count_only')
            proxy = TimedNative(metric,'native.CloseHandle',nothing)
            start = time.perf_counter_ns()
            for _ in range(iterations):
                if name=='direct':nothing()
                elif name=='clock_pairs':time.perf_counter_ns();time.perf_counter_ns()
                elif name=='proxy_timed':proxy()
                else:metric.call('nothing',nothing)
            samples[name].append(time.perf_counter_ns()-start)
            if name in {'count_only','timed'}:
                assert metric.report()['rows'][0]['calls']==iterations
            elif name=='proxy_timed':
                assert next(r for r in metric.report()['rows']if r['operation']=='native.CloseHandle')['calls']==iterations
    delta = (sorted(samples['timed'])[1]-sorted(samples['direct'])[1])/iterations
    proxy_delta = (sorted(samples['proxy_timed'])[1]-sorted(samples['direct'])[1])/iterations
    result = dict(iterations=iterations,samples_wall_ns=samples,
                  timed_minus_direct_ns_per_call=delta if delta>=0 else 'UNKNOWN',
                  proxy_minus_direct_ns_per_call=proxy_delta if proxy_delta>=0 else 'UNKNOWN',
                  workload='no-op only; no native API calls',
                  correction_to_native_measurements='NONE',native_workload_overhead='UNKNOWN')
    (tmp_path/'overhead-controls.json').write_text(json.dumps(result,indent=2))
    record_property('noop_control_extra_ns_per_call',result['timed_minus_direct_ns_per_call'])


def test_metrics_small_native_abba_control(tmp_path,monkeypatch,record_property):
    results = []
    for index,timed in enumerate((False,True,True,False)):
        # Separate fresh files; this still cannot remove load/cache confounding.
        items = items_for(tmp_path/('c%s'%index),16)
        metrics = CustodyMetrics(timed=timed)
        with monkeypatch.context() as patches:
            install_metrics(patches,metrics)
            with metrics.phase('control','work'):
                started = time.perf_counter_ns()
                with retain_items(items):pass
                elapsed = time.perf_counter_ns()-started
        report = metrics.report()
        assert report['status']==('MEASURED'if timed else'COUNT_ONLY')
        rows = {r['operation']:r for r in report['rows']}
        assert rows['native.CreateFileW']['calls']==rows['native.CloseHandle']['calls']
        assert rows['native.ReadFile']['returned_bytes']==16*14
        assert rows['hash.update']['hashed_bytes']==16*14
        results.append(dict(timed=timed,wall_ns=elapsed,api_calls=rows['native.ReadFile']['calls']))
    (tmp_path/'native-overhead-controls.json').write_text(json.dumps(dict(
        order='COUNT_TIMED_TIMED_COUNT',samples=results,pure_native_overhead='UNKNOWN'),indent=2))
    record_property('overhead_control_order','COUNT_TIMED_TIMED_COUNT')


def items_for(directory, count):
    directory.mkdir()
    items = []
    for number in range(count):
        data = number.to_bytes(4, 'little') + b'-synthetic'
        path = directory / ('f%s.bin' % number)
        path.write_bytes(data)
        items.append(dict(path=str(path), role='dependency', kind='raw',
                          size=len(data), sha256=hashlib.sha256(data).hexdigest()))
    return items


def handle_count():
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.GetProcessHandleCount.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
    count = w.DWORD()
    assert kernel.GetProcessHandleCount(kernel.GetCurrentProcess(), ctypes.byref(count))
    return count.value


@pytest.mark.parametrize('count', [16, 8290, 16673])
def test_bulk_native_custody_above_crt_limit_and_overlapping_scopes(tmp_path, monkeypatch, record_property, count):
    import msvcrt
    metrics = CustodyMetrics()
    buffers, live, totals = [], set(), dict(opened=0, closed=0, crt_attempts=0)
    try:
        with metrics.phase('case','case_total'):
            with metrics.phase('case','fixture'):
                items = items_for(tmp_path/'bulk', count)
            with monkeypatch.context() as patches:
                with metrics.phase('case','setup'):
                    def crt(*_):
                        totals['crt_attempts'] += 1
                        pytest.fail('bulk CRT adoption')
                    patches.setattr(msvcrt,'open_osfhandle',crt)
                    create, kernel = ctypes.create_string_buffer, paths._kernel32
                    def allocate(size):
                        buffers.append(size)
                        return metrics.call('buffer.allocate',create,size)
                    patches.setattr(ctypes,'create_string_buffer',allocate)
                    def opening(*args):
                        handle = kernel.CreateFileW(*args)
                        with metrics.span('ownership_tracking'):
                            if handle not in (None,ctypes.c_void_p(-1).value):
                                assert handle not in live
                                live.add(handle); totals['opened'] += 1
                        return handle
                    def closing(handle):
                        assert handle in live
                        returned = kernel.CloseHandle(handle)
                        with metrics.span('ownership_tracking'):
                            if returned:
                                live.remove(handle); totals['closed'] += 1
                        return returned
                    patches.setattr(paths,'_kernel32',KernelProxy(kernel,CreateFileW=opening,CloseHandle=closing))
                    install_metrics(patches,metrics)
                    before = handle_count()
                with metrics.phase('case','work'):
                    started = time.perf_counter()
                    state = dict(entered=0,closed=0)
                    original_retain = dependencies._retained
                    def write_progress(**extra):
                        (tmp_path/'progress.json').write_text(json.dumps(dict(state,
                            elapsed=time.perf_counter()-started,**extra)))
                    def progress(**extra): return metrics.call('progress.write',write_progress,**extra)
                    @contextmanager
                    def observed(*args,**kwargs):
                        with metrics.span('lease_tracking'):
                            state['entered'] += 1
                            if state['entered'] % 1024 == 0: progress()
                        with original_retain(*args,**kwargs) as value: yield value
                        with metrics.span('lease_tracking'):
                            state['closed'] += 1
                            if state['closed'] % 1024 == 0: progress()
                    patches.setattr(dependencies,'_retained',observed)
                    progress()
                    scope = retain_items(items,on_unknown=lambda reason:progress(unknown=reason))
                    with TimedScope(metrics,'outer',scope):
                        admission_seconds = time.perf_counter()-started
                        outer = handle_count()
                        outer_owned = len(live)
                        assert outer_owned >= count
                        if count == 16673:
                            with TimedScope(metrics,'overlap',retain_items(items[:8290])):
                                assert len(live) >= outer_owned+8290
                            assert len(live) == outer_owned
                        with pytest.raises(OSError): (tmp_path/'bulk/f0.bin').write_bytes(b'forbidden')
                        with pytest.raises(OSError): (tmp_path/'bulk').rename(tmp_path/'moved')
                    elapsed = time.perf_counter()-started
                    progress(completed=True)
                with metrics.phase('case','post'):
                    assert not live and totals['opened']==totals['closed']
                    assert totals['crt_attempts']==0
                    assert buffers==[dependencies.READ_BUFFER_SIZE]*(2 if count==16673 else 1)
                    (tmp_path/'bulk/f0.bin').write_bytes(b'after-known-return')
    finally:
        report = metrics.report()
        report.update(version=1,synthetic_file_bytes=14,files=count,
                      overlap_files=8290 if count==16673 else 0,
                      ownership=dict(totals,unreturned=len(live)),
                      buffer_count=len(buffers),real_model_asset_measurement=False)
        (tmp_path/'metrics.json').write_text(json.dumps(report,indent=2))
    assert report['status']=='MEASURED'
    assert report['ignored_foreign_calls']==0
    assert sum(row['exclusive_ns'] for row in report['rows'])==report['measured_root_ns']
    record_property('metrics_status',report['status'])
    record_property('metrics_version',1)
    record_property('admission_seconds',round(admission_seconds,6))
    record_property('exact_scope_open_calls',totals['opened'])
    record_property('exact_scope_close_calls',totals['closed'])
    record_property('bulk_crt_adoption_attempts',totals['crt_attempts'])
    record_property('retained_file_count', count)
    record_property('overlap_file_count', 8290 if count == 16673 else 0)
    record_property('native_handle_delta', outer-before)
    record_property('verification_and_release_seconds', round(elapsed, 6))
    record_property('timing_scope', 'synthetic custody only; excludes file creation, real assets and process startup')


@pytest.mark.parametrize('failure', ['invalid_open', 'hash', 'short_eof', 'cancel', 'allocation'])
def test_bulk_known_failure_returns_owned_handles_without_retry(tmp_path, monkeypatch, failure):
    items = items_for(tmp_path/'small', 4)
    original_create = paths._kernel32.CreateFileW
    target = items[-1]['path']
    if failure == 'invalid_open':
        def opening(path, access, *args):
            if path == target and access == 0x80000000:
                return ctypes.c_void_p(-1).value
            return original_create(path, access, *args)
        monkeypatch.setattr(paths, '_kernel32', KernelProxy(paths._kernel32, CreateFileW=opening))
    elif failure == 'hash':
        items[-1]['sha256'] = '0'*64
    elif failure == 'short_eof':
        def eof(_handle, _buffer, _count, received, _overlapped):
            ctypes.cast(received, ctypes.POINTER(w.DWORD)).contents.value = 0
            return 1
        monkeypatch.setattr(paths, '_kernel32', KernelProxy(paths._kernel32, ReadFile=eof))
    elif failure == 'allocation':
        def allocation(*_): raise MemoryError('synthetic allocation')
        monkeypatch.setattr(dependencies._NativeReader, '__init__', allocation)
    calls = [0]
    def cancelled():
        calls[0] += 1
        return failure == 'cancel' and calls[0] > 25
    before = handle_count()
    with pytest.raises((ValueError, MemoryError)):
        with retain_items(items, cancelled=cancelled):
            pytest.fail('known failure admitted')
    assert handle_count() == before
    for item in items:
        from pathlib import Path
        Path(item['path']).write_bytes(b'known-release')


class SyntheticHeld(BaseException):
    """Unit sentinel only; real UNKNOWN does not unwind/close the frame."""


@pytest.mark.parametrize('failure', ['open', 'read', 'close', 'publish'])
def test_unknown_reports_once_and_keeps_exact_frame_before_test_unwind(tmp_path, monkeypatch, failure):
    items = items_for(tmp_path/'unknown', 1)
    target = items[0]['path']
    create, close = paths._kernel32.CreateFileW, paths._kernel32.CloseHandle
    read = paths._kernel32.ReadFile
    handles, close_attempts, events = [], [], []
    def opening(path, access, *args):
        if path == target and access == 0x80000000:
            if failure == 'open': raise OSError('SYNTHETIC_PRIVATE_DO_NOT_PRINT')
            handle = create(path, access, *args)
            handles.append(handle)
            return handle
        return create(path, access, *args)
    def reading(*args):
        if failure == 'read': raise OSError('SYNTHETIC_PRIVATE_DO_NOT_PRINT')
        return read(*args)
    def closing(handle):
        if handles and handle == handles[0] and failure in {'close', 'publish'}:
            close_attempts.append(handle)
            return 0  # No real close; ownership remains provably in this fixture.
        return close(handle)
    def notify(reason):
        events.append(reason)
        if failure == 'publish': raise RuntimeError('SYNTHETIC_PRIVATE_DO_NOT_PRINT')
    def held():
        if handles:
            from pathlib import Path
            with pytest.raises(OSError): Path(target).write_bytes(b'forbidden')
        assert events == ['file_' + ('close' if failure == 'publish' else failure) + '_unknown']
        raise SyntheticHeld()
    monkeypatch.setattr(paths, '_kernel32', KernelProxy(paths._kernel32,
                        CreateFileW=opening, ReadFile=reading, CloseHandle=closing))
    monkeypatch.setattr(fresh_private_directory, '_hold_unknown', held)
    try:
        with pytest.raises(SyntheticHeld):
            with retain_items(items, on_unknown=notify): pytest.fail('UNKNOWN admitted')
        if failure in {'close', 'publish'}: assert len(close_attempts) == 1
    finally:
        # Test-only release of deliberately unclosed synthetic handles, after
        # asserting hold-before-unwind. Never a production UNKNOWN recovery.
        if failure in {'close', 'publish'}:
            for handle in handles: assert close(handle)


def test_native_snapshot_preserves_existing_metadata_and_bounded_reads(tmp_path):
    path = tmp_path/'large.bin'
    data = b'synthetic'* (dependencies.READ_BUFFER_SIZE//3)
    path.write_bytes(data)
    buffer = ctypes.create_string_buffer(65536)
    before = path.stat()
    with dependencies._retained(path, buffer) as (handle, reader):
        snapshot = dependencies._snapshot(handle, reader, path)
        assert snapshot[2:] == (before.st_size, before.st_mtime_ns, before.st_nlink)
        assert reader.read(len(data)+1) == data
        assert reader.read(1) == b''
        assert dependencies._snapshot(handle, reader, path) == snapshot
        assert not hasattr(reader, 'fileno')


@pytest.mark.parametrize('mode', ['failure', 'pending', 'oversize', 'short', 'metadata'])
def test_native_read_and_metadata_faults_preserve_custody(tmp_path, monkeypatch, mode):
    from pathlib import Path
    items = items_for(tmp_path/'fault', 1)
    kernel = paths._kernel32
    events = []
    def reading(handle, buffer, count, received, overlapped):
        if mode in {'failure', 'pending'}: return 0
        if mode == 'oversize':
            ctypes.cast(received, ctypes.POINTER(w.DWORD)).contents.value = count+1
            return 1
        return kernel.ReadFile(handle, buffer, min(count, 2), received, overlapped)
    def metadata(handle, kind, value, size):
        if kind == 0 and mode == 'metadata': return 0
        return kernel.GetFileInformationByHandleEx(handle, kind, value, size)
    monkeypatch.setattr(paths, '_kernel32', KernelProxy(kernel, ReadFile=reading,
                        GetFileInformationByHandleEx=metadata))
    monkeypatch.setattr(ctypes, 'get_last_error', lambda: 997 if mode == 'pending' else 5)
    def held():
        assert events == ['file_read_pending' if mode == 'pending' else 'file_read_unknown']
        with pytest.raises(OSError): Path(items[0]['path']).write_bytes(b'forbidden')
        raise SyntheticHeld()
    monkeypatch.setattr(fresh_private_directory, '_hold_unknown', held)
    if mode in {'pending', 'oversize'}:
        with pytest.raises(SyntheticHeld):
            with retain_items(items, on_unknown=events.append): pytest.fail('unknown read admitted')
    elif mode in {'failure', 'metadata'}:
        with pytest.raises(ValueError):
            with retain_items(items): pytest.fail('failed IO admitted')
    else:
        with retain_items(items): pass  # Short positive reads are accumulated.
    Path(items[0]['path']).write_bytes(b'after-test-unwind')


@pytest.mark.parametrize('mode', ['open', 'close'])
def test_directory_unknown_is_reported_before_any_false_return(tmp_path, monkeypatch, mode):
    items = items_for(tmp_path/'directory', 1)
    kernel, events, held_handles, close_calls = paths._kernel32, [], [], []
    def opening(path, access, *args):
        if path == str(tmp_path/'directory') and access == 0x81:
            if mode == 'open': raise OSError('SYNTHETIC_PRIVATE_DO_NOT_PRINT')
            handle = kernel.CreateFileW(path, access, *args)
            held_handles.append(handle)
            return handle
        return kernel.CreateFileW(path, access, *args)
    def closing(handle):
        if handle in held_handles:
            close_calls.append(handle)
            return 0
        return kernel.CloseHandle(handle)
    def held():
        assert events == ['directory_' + mode + '_unknown']
        if mode == 'close': assert len(close_calls) == 1
        raise SyntheticHeld()
    monkeypatch.setattr(paths, '_kernel32', KernelProxy(kernel, CreateFileW=opening, CloseHandle=closing))
    monkeypatch.setattr(fresh_private_directory, '_hold_unknown', held)
    try:
        with pytest.raises(SyntheticHeld):
            with retain_items(items, on_unknown=events.append):
                assert mode == 'close'
    finally:
        for handle in held_handles: assert kernel.CloseHandle(handle)  # Test-only sentinel unwind.


def test_outer_recipe_failure_has_fixed_phase_and_return_witness(tmp_path, capsys):
    from test_tts_first_trial_coordinator import recipe_for, FakeBindings, PRIVATE
    from app.smoke import tts_first_trial_coordinator as coordinator
    class Failing(FakeBindings):
        @contextmanager
        def private_recipe(self, directory):
            raise OSError(PRIVATE)
            yield
    recipe = recipe_for(tmp_path)
    binding = Failing(recipe)
    result = coordinator.launch(recipe['launch_directory'], binding.confirmation,
                                binding.events.append, bindings_type=lambda *_:binding)
    assert result['status'] == 'STOPPED' and result['outer_returned'] is True
    assert result['phase'] == 'private_recipe' and result['error_type'] == 'OSError'
    assert binding.clock_calls == binding.gui_calls == 0
    assert 'private_recipe_started' in binding.events and 'stopped_private_recipe' in binding.events
    assert PRIVATE not in repr(result) + capsys.readouterr().out


@pytest.mark.parametrize('mode', ['ancestor_reparse', 'leaf_reparse', 'alias', 'missing', 'directory', 'changed'])
def test_physical_checks_still_reject_reparse_alias_missing_and_changes(tmp_path, monkeypatch, mode):
    items = items_for(tmp_path/'physical', 1)
    kernel = paths._kernel32
    snapshot = dependencies._snapshot
    def information(handle, kind, value, size):
        result = kernel.GetFileInformationByHandleEx(handle, kind, value, size)
        if result and kind == 9:
            attributes = ctypes.cast(value, ctypes.POINTER(paths._FileAttributeTagInfo)).contents
            directory = bool(attributes.attributes & 0x10)
            if (mode == 'ancestor_reparse' and directory) or (mode == 'leaf_reparse' and not directory):
                attributes.attributes |= 0x400
        return result
    def final_name(handle, output, capacity, flags):
        result = kernel.GetFinalPathNameByHandleW(handle, output, capacity, flags)
        if result and mode == 'alias':
            output.value = output.value + '-alias'
            return len(output.value)
        return result
    counts = [0]
    def changing(handle, reader, path):
        value = snapshot(handle, reader, path)
        counts[0] += 1
        return (*value[:3], value[3]+100, value[4]) if mode == 'changed' and counts[0] > 2 else value
    monkeypatch.setattr(paths, '_kernel32', KernelProxy(kernel, GetFileInformationByHandleEx=information,
                        GetFinalPathNameByHandleW=final_name))
    monkeypatch.setattr(dependencies, '_snapshot', changing)
    if mode == 'missing': items[0]['path'] += '-missing'
    if mode == 'directory': items[0]['path'] = str(tmp_path/'physical')
    before = handle_count()
    with pytest.raises((OSError, ValueError)):
        with retain_items(items): pass
    assert handle_count() == before


@pytest.mark.parametrize('role,refused', [('reference', True), ('dependency', False)])
def test_role_link_count_decision_without_host_hardlink_creation(tmp_path, monkeypatch, role, refused):
    items = items_for(tmp_path/'links', 1)
    items[0]['role'] = role
    snapshot = dependencies._snapshot
    def two_links(handle, reader, path):
        value = snapshot(handle, reader, path)
        return (*value[:4], 2)
    monkeypatch.setattr(dependencies, '_snapshot', two_links)
    if refused:
        with pytest.raises(ValueError):
            with retain_items(items): pytest.fail('trial link count admitted')
    else:
        with retain_items(items): pass


@pytest.mark.parametrize('failure', ['parent', 'prepare', 'config'])
def test_preparation_failure_phase_is_public_without_t0_or_private_error(tmp_path, failure):
    from test_tts_first_trial_coordinator import recipe_for, FakeBindings, PRIVATE
    from app.smoke import tts_first_trial_coordinator as coordinator
    class Failing(FakeBindings):
        @contextmanager
        def parent_scope(self, recipe):
            if failure == 'parent': raise OSError(PRIVATE)
            with super().parent_scope(recipe): yield
        @contextmanager
        def prepare(self, recipe):
            if failure == 'prepare': raise OSError(PRIVATE)
            yield recipe['plan']  # Fixed phase unit test; no asset preparation.
        @contextmanager
        def config_scope(self, recipe):
            if failure == 'config': raise OSError(PRIVATE)
            with super().config_scope(recipe): yield
    recipe = recipe_for(tmp_path)
    binding = Failing(recipe)
    result = coordinator.coordinate(recipe, binding)
    assert result['status'] == 'STOPPED'
    assert result['phase'] == {'parent':'parent_custody', 'prepare':'prepare_assets', 'config':'config_custody'}[failure]
    assert binding.clock_calls == binding.gui_calls == 0
    assert PRIVATE not in repr(result) + repr(binding.events)
    assert result['phase'] + '_started' in binding.events
