"""S11単回GPU診断のFake回収契約。GPU/Native loaderは呼ばない。"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import scripts.s11_gpu_query as query

from scripts.s11_gpu_query import coordinate, NativeBackend, STREAM_LIMIT

CSV = b'0, GPU-01234567-89ab-cdef-0123-456789abcdef, Fake GPU, 00000000:01:00.0, 610.60, 8192, 8000\n'


class Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class FakeBackend:
    def __init__(self, root, *, code=0, hangs=False, partial_start=False,
                 verify_fail=False, cleanup_complete=True, physical_return=True, stderr=b''):
        self.root = root
        self.code, self.hangs = code, hangs
        self.partial_start, self.verify_fail = partial_start, verify_fail
        self.cleanup_complete, self.physical_return = cleanup_complete, physical_return
        self.stdout, self.stderr = bytearray(CSV), bytearray(stderr)
        self.failure = None
        self.created = False
        self.events = []
        self.holds = 0

    def verify(self):
        self.events.append('verify')
        if self.verify_fail:
            raise ValueError('private content must never appear')

    def start(self, *, deadline, clock):
        self.events.append('start')
        # durable消費がstartより前に保存済み。
        assert json.loads((self.root/'attempt.json').read_text())['consumed'] is True
        self.created = True
        if self.partial_start:
            raise ValueError('after CreateProcess')

    def poll(self):
        self.events.append('poll')
        return None if self.hangs else self.code

    def stop(self):
        self.events.append('stop')

    def finish(self, **kwargs):
        self.events.append('finish')
        return dict(physical_return=self.physical_return and self.created,
                    cleanup_complete=self.cleanup_complete, process_created=self.created,
                    exit_code=self.code, exact_return={'fake': True}, stream_eof=True,
                    loaded_nvml=True)

    def hold(self):
        self.holds += 1
        self.events.append('hold')


class SingleQueryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)/'once'
        self.clock = Clock()
        self.backends = []

    def run_query(self, **kwargs):
        def factory(root):
            backend = FakeBackend(root, **kwargs)
            self.backends.append(backend)
            return backend
        return coordinate(self.root, factory, clock=self.clock, sleep=self.clock.sleep)

    def test_success_has_independent_return_and_private_output(self):
        result = self.run_query()
        self.assertEqual(result['status'], 'OK')
        self.assertTrue(result['physical_return'])
        self.assertTrue(result['cleanup_complete'])
        self.assertEqual(result['rows'], 1)
        self.assertEqual((self.root/'stdout.csv').read_bytes(), CSV)
        self.assertNotIn('GPU-', (self.root/'result.json').read_text())
        self.assertEqual(self.backends[0].events, ['verify', 'start', 'poll', 'finish'])

    def test_timeout_stops_once_then_observes_return_without_success(self):
        result = self.run_query(hangs=True)
        backend = self.backends[0]
        self.assertEqual(result['status'], 'TIMEOUT')
        self.assertEqual(result['reason'], 'TIMEOUT')
        self.assertTrue(result['physical_return'])
        self.assertEqual(backend.events.count('start'), 1)
        self.assertEqual(backend.events.count('stop'), 1)
        self.assertLess(backend.events.index('stop'), backend.events.index('finish'))
        self.assertGreaterEqual(self.clock.value, 10)
        self.assertLess(self.clock.value, 10.003)

    def test_nonzero_consumes_root_and_never_retries(self):
        result = self.run_query(code=255, stderr=b'NVML_UNKNOWN_ERROR: private diagnostic')
        self.assertEqual(result['status'], 'FAILED')
        self.assertTrue(result['physical_return'])
        self.assertNotIn('private diagnostic', (self.root/'result.json').read_text())
        with self.assertRaises(FileExistsError):
            self.run_query()
        self.assertEqual(len(self.backends), 1)
        self.assertEqual(self.backends[0].events.count('start'), 1)

    def test_partial_start_failure_retains_cleanup_responsibility(self):
        result = self.run_query(partial_start=True)
        backend = self.backends[0]
        self.assertEqual(result['status'], 'UNKNOWN')
        self.assertTrue(result['query_start_attempted'])
        self.assertTrue(result['physical_return'])
        self.assertEqual(backend.events, ['verify', 'start', 'stop', 'finish'])

    def test_preflight_failure_consumes_slot_without_start(self):
        result = self.run_query(verify_fail=True)
        self.assertFalse(result['query_start_attempted'])
        self.assertFalse(result['physical_return'])
        self.assertTrue(result['cleanup_complete'])
        self.assertNotIn('start', self.backends[0].events)
        with self.assertRaises(FileExistsError):
            self.run_query()

    def test_unconfirmed_return_is_unknown_and_keeps_owner(self):
        result = self.run_query(cleanup_complete=False, physical_return=False)
        self.assertEqual(result['status'], 'UNKNOWN')
        self.assertFalse(result['physical_return'])
        self.assertFalse(result['cleanup_complete'])
        self.assertEqual(self.backends[0].holds, 1)
        self.assertTrue((self.root/'result.json').is_file())
        self.assertEqual(self.backends[0].events[-1], 'hold')

    def test_bad_csv_zero_exit_is_unknown(self):
        def factory(root):
            backend = FakeBackend(root)
            backend.stdout = bytearray(b'not fixed CSV')
            return backend
        result = coordinate(self.root, factory, clock=self.clock, sleep=self.clock.sleep)
        self.assertEqual(result['status'], 'UNKNOWN')
        self.assertTrue(result['physical_return'])

    def test_pipe_output_is_bounded_without_native_calls(self):
        backend = NativeBackend.__new__(NativeBackend)
        backend.stdout, backend.stderr = bytearray(), bytearray()
        backend.failure = None
        pipe = type('FakePipe', (), {'stream': 'stderr'})()
        backend._accept(pipe, ('read', STREAM_LIMIT+9, b'x'*(STREAM_LIMIT+9), 0))
        self.assertEqual(len(backend.stderr), STREAM_LIMIT)
        self.assertEqual(backend.failure, 'OUTPUT_LIMIT')


    def test_zero_exit_after_deadline_is_timeout(self):
        def factory(root):
            backend = FakeBackend(root)
            def poll():
                self.clock.value = 11
                return 0
            backend.poll = poll
            self.backends.append(backend)
            return backend
        result = coordinate(self.root, factory, clock=self.clock, sleep=self.clock.sleep)
        self.assertEqual(result['status'], 'TIMEOUT')
        self.assertTrue(result['stop_request_issued'])
        self.assertTrue(result['stop_request_returned'])
        self.assertTrue(result['physical_return'])

    def test_missing_loaded_nvml_is_unknown(self):
        def factory(root):
            backend = FakeBackend(root)
            finish = backend.finish
            backend.finish = lambda **kwargs: dict(finish(), loaded_nvml=False)
            return backend
        result = coordinate(self.root, factory, clock=self.clock, sleep=self.clock.sleep)
        self.assertEqual(result['status'], 'UNKNOWN')
        self.assertTrue(result['physical_return'])

    def test_post_return_cleanup_error_preserves_observed_return(self):
        def factory(root):
            backend = FakeBackend(root)
            def finish(**kwargs):
                backend.return_observed = True
                backend.return_evidence = {'fake': True}
                backend.exit_code = 0
                backend.cleanup_complete = False
                raise ValueError('private cleanup diagnostic')
            backend.finish = finish
            self.backends.append(backend)
            return backend
        result = coordinate(self.root, factory, clock=self.clock, sleep=self.clock.sleep)
        self.assertEqual(result['status'], 'UNKNOWN')
        self.assertTrue(result['physical_return'])
        self.assertFalse(result['cleanup_complete'])
        self.assertTrue(result['stop_request_issued'])
        self.assertEqual(self.backends[0].holds, 1)

    def test_evidence_write_failure_keeps_unreturned_owner(self):
        publish = query.publish
        def fail_stdout(path, value):
            if Path(path).name == 'stdout.csv':
                raise OSError('private write failure')
            publish(path, value)
        with patch.object(query, 'publish', side_effect=fail_stdout):
            with self.assertRaises(OSError):
                self.run_query(cleanup_complete=False, physical_return=False)
        self.assertEqual(self.backends[0].holds, 1)

    def test_overflow_observed_while_draining_is_unknown(self):
        def factory(root):
            backend = FakeBackend(root)
            finish = backend.finish
            def drain(**kwargs):
                backend.failure = 'OUTPUT_LIMIT'
                return finish()
            backend.finish = drain
            return backend
        result = coordinate(self.root, factory, clock=self.clock, sleep=self.clock.sleep)
        self.assertEqual(result['status'], 'UNKNOWN')
        self.assertEqual(result['reason'], 'OUTPUT_LIMIT')

    def test_native_lowerpart_cleanup_waits_before_handle_close(self):
        # NativeBackend.finishだけをFake OS slotsで検証し、WinDLL/Pipeは作らない。
        backend = NativeBackend.__new__(NativeBackend)
        backend.root = self.root
        backend.root.mkdir()
        backend.created = True
        backend.return_observed = False
        backend.return_evidence = backend.exit_code = None
        backend.cleanup_complete = False
        backend._stopped = False
        backend.resumed = True
        backend.nul = None
        backend.images = []
        backend.stdout, backend.stderr = bytearray(), bytearray()
        backend.failure = None
        backend.recheck = lambda: None
        events = []
        class FakeJob:
            handle = 1
            calls = 0
            return_snapshot = {'scope': 'fake-exact-handles'}
            def physical_return(self, process):
                self.calls += 1
                events.append('physical-wait')
                return self.calls >= 2
            def pump(self, timeout):
                events.append('pump')
            def exception_evidence(self):
                events.append('exceptions')
            def close(self):
                assert self.calls >= 2
                events.append('job-close')
        class FakeProcess:
            _child_created = True
            def wait(self):
                assert backend.job.calls >= 2
                events.append('process-wait')
                return 0
            def close(self):
                events.append('process-close')
        class FakePipe:
            eof = True
            pending = False
            def poll(self):
                return None
            def close_child(self):
                events.append('pipe-child-close')
            def close(self):
                assert backend.return_observed
                events.append('pipe-close')
        class FakeStack:
            def close(self):
                events.append('custody-close')
        backend.job, backend.process = FakeJob(), FakeProcess()
        backend.pipes, backend.stack = [FakePipe()], FakeStack()
        receipt = backend.finish()
        self.assertTrue(receipt['physical_return'])
        self.assertTrue(receipt['cleanup_complete'])
        self.assertTrue(backend.return_observed)
        self.assertLess(events.index('pump'), events.index('job-close'))
        self.assertLess(events.index('process-close'), events.index('custody-close'))
        self.assertLess(events.index('pipe-close'), events.index('custody-close'))



    def _fake_launch(self, create_delay=0, assign_delay=0, recheck_delay=0, resume_result=1):
        backend = NativeBackend.__new__(NativeBackend)
        backend.cwd, backend.env = self.root, {}
        backend.created = backend.resumed = False
        calls = {'create': 0, 'resume': 0}
        clock = self.clock
        def recheck():
            clock.sleep(recheck_delay)
        backend.recheck = recheck
        class FakeProcess:
            _child_created = False
            _handle = 5
            info = type('Info', (), {'thread': 7})()
            def start(self, args, cwd, env, *, stdio_handles, before_create):
                clock.sleep(create_delay)
                before_create()  # 既存DiagnosticProcessと同じCreateProcess直前checkpoint。
                calls['create'] += 1
                self._child_created = True
        class FakeKernel:
            def AssignProcessToJobObject(self, job, process):
                clock.sleep(assign_delay)
                return True
            def ResumeThread(self, thread):
                calls['resume'] += 1
                return resume_result
        backend.process = FakeProcess()
        backend.job = type('Job', (), {'handle': 1, 'assigned': False, 'kernel': FakeKernel()})()
        return backend, calls

    def test_deadline_before_create_has_zero_native_starts(self):
        backend, calls = self._fake_launch(create_delay=11)
        with self.assertRaises(TimeoutError):
            backend._create_and_resume(10, self.clock, ())
        self.assertEqual(calls, {'create': 0, 'resume': 0})
        self.assertFalse(backend.created)

    def test_slow_custody_recheck_does_not_create_after_deadline(self):
        backend, calls = self._fake_launch(recheck_delay=11)
        with self.assertRaises(TimeoutError):
            backend._create_and_resume(10, self.clock, ())
        self.assertEqual(calls, {'create': 0, 'resume': 0})

    def test_deadline_between_assignment_and_resume_never_runs_query(self):
        backend, calls = self._fake_launch(assign_delay=11)
        with self.assertRaises(TimeoutError):
            backend._create_and_resume(10, self.clock, ())
        self.assertEqual(calls, {'create': 1, 'resume': 0})
        self.assertTrue(backend.created)
        self.assertFalse(backend.resumed)
        self.assertTrue(backend.job.assigned)

    def test_early_root_exit_pending_tree_stops_at_original_deadline(self):
        backend = NativeBackend.__new__(NativeBackend)
        backend.root = self.root
        self.root.mkdir()
        backend.created = backend.resumed = True
        backend._stopped = False
        backend.stop_request_issued = backend.stop_request_returned = False
        backend.return_observed = backend.cleanup_complete = False
        backend.return_evidence = backend.exit_code = None
        backend.nul = backend.failure = None
        backend.pipes, backend.images = [], []
        backend.recheck = lambda: None
        events = []
        class FakeJob:
            handle, assigned = 1, True
            terminated = False
            return_snapshot = {'scope': 'fake-exact-tree'}
            def physical_return(self, process):
                return self.terminated
            def terminate(self):
                events.append(('stop', self_clock.value))
                self.terminated = True
            def pump(self, timeout):
                pass
            def exception_evidence(self):
                return ()
            def close(self):
                self.handle = None
        class FakeProcess:
            _child_created = True
            def wait(self):
                assert backend.job.terminated
                return 0  # root自身は元からexit0。treeの帰還とは別。
            def close(self):
                pass
        backend.job, backend.process = FakeJob(), FakeProcess()
        backend.stack = type('Stack', (), {'close': lambda self: None})()
        self_clock = self.clock
        receipt = backend.finish(deadline=1.0, clock=self.clock, sleep=self.clock.sleep)
        self.assertEqual(backend.failure, 'TIMEOUT')
        self.assertTrue(receipt['physical_return'])
        self.assertTrue(backend.stop_request_issued)
        self.assertTrue(backend.stop_request_returned)
        self.assertEqual(len(events), 1)
        self.assertGreaterEqual(events[0][1], 1.0)
        self.assertLess(events[0][1], 1.003)



    def test_fresh_suspended_resume_requires_previous_count_one(self):
        for resume_result in (0, 2, 0xffffffff):
            with self.subTest(resume_result=resume_result):
                backend, calls = self._fake_launch(resume_result=resume_result)
                with self.assertRaises(ValueError):
                    backend._create_and_resume(10, self.clock, ())
                self.assertTrue(backend.created)
                self.assertFalse(backend.resumed)
                self.assertEqual(calls, {'create': 1, 'resume': 1})
        backend, calls = self._fake_launch(resume_result=1)
        backend._create_and_resume(10, self.clock, ())
        self.assertTrue(backend.created)
        self.assertTrue(backend.resumed)
        self.assertEqual(calls, {'create': 1, 'resume': 1})



if __name__ == '__main__':
    unittest.main()