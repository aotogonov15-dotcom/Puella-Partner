"""S11で別承認された単回GPU読取り診断。import/FakeテストはGPUを実行しない。

固定newrootの作成時点で枠を消費する。非zero/UNKNOWN/timeoutも再実行しない。
OS nativeはSystem32直下・WinSxS・DriverStoreを信頼範囲とし、観測DLLをprivate証拠へ保存する。
静的PE一覧は動的依存の完全性やCUDA ordinal/BF16を証明しない。
"""
from contextlib import contextmanager, ExitStack
import csv
import io
import json
import os
from pathlib import Path
import re
import sys
import time

REPO = Path(__file__).resolve().parents[1]
EXPECTED_REPO = Path('C:/Users/aotog/.codex/worktrees/puella-s11-tts-trial-prep/Puella-Partner')
ROOT = EXPECTED_REPO / 'outputs/s11-gpu-query-20261104-once'
EXE = Path('C:/Windows/System32/nvidia-smi.exe')
NVML = Path('C:/Windows/System32/nvml.dll')
ARGS = ('--query-gpu=index,uuid,name,pci.bus_id,driver_version,memory.total,memory.free',
        '--format=csv,noheader,nounits')
PINS = ((EXE, 1682152, '0389d1dbe68d9a29d06eb009af273e1da930af523311cdcd0d6a9a16bc36a073'),
        (NVML, 1408232, '0ab7aee5def2d0e51f6566c768d91c57ef268e21c7ba1b221d20bfbb4f09585b'))
SECONDS = 10.0
STREAM_LIMIT = 65536


def publish(path, value):
    """新規private証拠だけ。durableな枠消費はCreateProcessより先に完了する。"""
    raw = value if isinstance(value, bytes) else json.dumps(value, sort_keys=True).encode('utf-8')
    with Path(path).open('xb') as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())


@contextmanager
def ordinary_claim(root):
    Path(root).mkdir()  # Fake専用。exist_ok禁止、existing rootは必ず拒否。
    yield


@contextmanager
def private_claim(root):
    from app.services.emergency_files import WindowsPrivacy
    privacy = WindowsPrivacy(strict_release=True)
    with privacy.fresh_directory(root):
        yield


def query_rows(stdout, stderr):
    """本文を返さない固定CSV形式検査。NVML indexとCUDA ordinalを同一視しない。"""
    if stderr or not stdout or max(len(stdout), len(stderr)) > STREAM_LIMIT:
        raise ValueError('query output refused')
    rows = list(csv.reader(io.StringIO(stdout.decode('utf-8', errors='strict'))))
    if not 1 <= len(rows) <= 64:
        raise ValueError('query row count refused')
    indices, uuids = set(), set()
    for row in rows:
        if len(row) != 7:
            raise ValueError('query columns refused')
        index, uuid, name, pci, driver, total, free = (field.strip() for field in row)
        if (not index.isascii() or not index.isdigit() or index in indices or uuid in uuids
                or re.fullmatch(r'GPU-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', uuid) is None
                or not name or any(ord(c) < 32 for c in name)
                or re.fullmatch(r'[0-9A-Fa-f]{4,8}:[0-9A-Fa-f]{2}:[0-9A-Fa-f]{2}\.[0-7]', pci) is None
                or re.fullmatch(r'[0-9]+(?:\.[0-9]+)+', driver) is None
                or not total.isascii() or not total.isdigit() or not free.isascii() or not free.isdigit()
                or not 0 <= int(free) <= int(total) or int(total) == 0):
            raise ValueError('query fields refused')
        indices.add(index)
        uuids.add(uuid)
    return len(rows)


def coordinate(root, backend_factory, *, claim=ordinary_claim, clock=time.monotonic, sleep=time.sleep):
    """小さい同期owner。Fake注入可能で、失敗・停止要求・物理帰還を別々に記録する。"""
    root = Path(root)
    with claim(root):
        publish(root / 'attempt.json', dict(consumed=True, maximum=1, deadline_seconds=SECONDS,
                                            created_unix=time.time(), automatic_retry=False))
        backend = None
        outcome, phase, reason = 'UNKNOWN', 'verify', None
        attempted = False
        deadline = None
        stop_requested, stop_returned = False, False
        receipt = dict(physical_return=False, cleanup_complete=True, process_created=False, exit_code=None)
        try:
            backend = backend_factory(root)
            backend.verify()
            phase = 'start'
            deadline = clock() + SECONDS  # start/CreateProcessも同じ10秒枠に含める。
            attempted = True
            backend.start(deadline=deadline, clock=clock)
            phase = 'query'
            while True:
                if clock() >= deadline:
                    outcome, reason = 'TIMEOUT', 'TIMEOUT'
                    break
                code = backend.poll()
                if clock() >= deadline:
                    outcome, reason = 'TIMEOUT', 'TIMEOUT'
                    break
                if backend.failure is not None:
                    reason = backend.failure
                    break
                if code is not None:
                    outcome = 'EXITED' if code == 0 else 'FAILED'
                    reason = None if code == 0 else 'NONZERO_EXIT'
                    break
                sleep(.002)
        except TimeoutError:
            outcome, reason = 'TIMEOUT', 'TIMEOUT'
        except BaseException:
            reason = 'OPERATION_UNKNOWN'
        finally:
            if backend is not None:
                if outcome != 'EXITED' and attempted:
                    try:
                        stop_requested = True
                        backend.stop()
                        stop_returned = True
                    except BaseException:
                        reason = reason or 'STOP_UNKNOWN'
                try:
                    receipt = backend.finish(deadline=deadline, clock=clock, sleep=sleep)
                except BaseException:
                    if attempted:
                        try:
                            stop_requested = True
                            backend.stop()
                            stop_returned = True
                        except BaseException:
                            pass
                    receipt = dict(physical_return=getattr(backend, 'return_observed', False),
                                   cleanup_complete=getattr(backend, 'cleanup_complete', False),
                                   process_created=backend.created,
                                   exit_code=getattr(backend, 'exit_code', None),
                                   exact_return=getattr(backend, 'return_evidence', None))
                    if outcome == 'EXITED':
                        outcome = 'UNKNOWN'
                    reason = reason or 'FINISH_UNKNOWN'
        try:
            rows = None
            if backend is not None and backend.failure is not None:
                outcome = 'TIMEOUT' if backend.failure == 'TIMEOUT' else 'UNKNOWN'
                reason = backend.failure
            if backend is not None:
                # 本文はprivateファイルだけ。公開summary/例外へ混ぜない。
                publish(root / 'stdout.csv', bytes(backend.stdout[:STREAM_LIMIT]))
                publish(root / 'stderr.bin', bytes(backend.stderr[:STREAM_LIMIT]))
                if outcome == 'EXITED' and receipt['physical_return'] and receipt['cleanup_complete']:
                    try:
                        rows = query_rows(bytes(backend.stdout), bytes(backend.stderr))
                        if (receipt['exit_code'] != 0 or receipt.get('stream_eof') is not True
                                or receipt.get('loaded_nvml') is not True):
                            raise ValueError('exit/stream/native evidence conflict')
                        outcome = 'OK'
                    except BaseException:
                        outcome, reason = 'UNKNOWN', 'OUTPUT_OR_EXIT_UNKNOWN'
            if outcome == 'EXITED':
                outcome, reason = 'UNKNOWN', 'RETURN_UNKNOWN'
            result = dict(status=outcome, reason=reason, phase=phase, attempt_consumed=True,
                          query_start_attempted=attempted,
                          stop_request_issued=getattr(backend, 'stop_request_issued', stop_requested),
                          stop_request_returned=getattr(backend, 'stop_request_returned', stop_returned), **receipt, rows=rows,
                          cuda_ordinal='NOT_OBSERVED', bf16_support='NOT_OBSERVED',
                          real_tts='NO_GO', additional_query_authorized=False)
            publish(root / 'result.json', result)
            return result
        finally:
            if backend is not None and not receipt['cleanup_complete']:
                # 証拠write失敗時も同creatorのslotを保持する。shell timeoutで打切らない。
                backend.hold()


class NativeBackend:
    """DiagnosticJob/_DiagnosticProcess/Pipeだけを再利用。旧run/real loaderは呼ばない。"""
    def __init__(self, root):
        if os.name != 'nt' or REPO != EXPECTED_REPO or root != ROOT:
            raise ValueError('fixed Windows diagnostic scope required')
        self.root = root
        self.stdout, self.stderr = bytearray(), bytearray()
        self.failure = None
        self.job = self.process = self.nul = None
        self.pipes = []
        self.stack = ExitStack()
        self.created = False
        self.images = []
        self.held = {}
        self.recheck = lambda: None
        self._stopped = False
        self.stop_request_issued = self.stop_request_returned = False
        self.resumed = False
        self.return_observed = False
        self.return_evidence = None
        self.exit_code = None
        self.cleanup_complete = False

    def verify(self):
        from app.smoke.stage_b_dependencies import _check_pin, check_nvml, authenticode_publisher
        from app.smoke.tts_entry_assets import retain_items
        from app.smoke.tts_runtime_dependencies import inspect_pe
        signed = {}
        signed[EXE] = _check_pin(EXE, PINS[0][1], PINS[0][2], authenticate=authenticode_publisher)
        signed[NVML] = check_nvml(NVML, dict(size=PINS[1][1], sha256=PINS[1][2], publisher='NVIDIA Corporation'))
        if signed[EXE]['publisher'] != 'NVIDIA Corporation':
            raise ValueError('publisher refused')
        for name in ('cwd', 'home', 'tmp'):
            (self.root / name).mkdir()
        self.cwd = self.root / 'cwd'
        self.env = dict(SystemRoot='C:\\Windows', WINDIR='C:\\Windows', PATH='C:\\Windows\\System32',
                        TEMP=str(self.root/'tmp'), TMP=str(self.root/'tmp'),
                        HOME=str(self.root/'home'), USERPROFILE=str(self.root/'home'),
                        CUDA_VISIBLE_DEVICES='', HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1')
        items = [dict(path=str(path), role='dependency', kind='raw', size=size, sha256=digest)
                 for path, size, digest in PINS]
        static = []
        def snapshots(rows):
            self.held.update(rows)
            for path in (EXE, NVML):
                if self.held[path][:2] != tuple(signed[path]['identity']):
                    raise ValueError('signed file identity changed')
        def inspect(read):
            for path, size, digest in PINS:
                facts = inspect_pe(lambda off, count, p=path: read(p, off, count), size)
                static.append(dict(path=str(path), edges=facts.edges, symbols=facts.symbols,
                                   signed=signed[path], dynamic_dependency_completeness='NOT_PROVEN'))
        self.recheck = self.stack.enter_context(retain_items(items, directories=(self.cwd,),
                                                           snapshots=snapshots, inspect=inspect))
        publish(self.root/'static-pins.json', static)
        publish(self.root/'invocation.json', dict(exe=str(EXE), args=ARGS, cwd=str(self.cwd),
                environment=self.env, os_loader_trust_scope=['System32 direct files', 'Windows/WinSxS', 'System32/DriverStore/FileRepository'],
                loader_closed_dependency_proof=False, native_query_maximum=1))

    def _image(self, event):
        import ctypes as c
        from app.smoke.stage_b_dependencies import _snapshot
        self.recheck()
        if len(self.images) >= 2048:
            raise ValueError('image count bound')
        if event.code == 7:
            self.images.append(dict(event=7, pid=event.pid, base=event.data.unload_base))
            return
        handle = event.data.create.file if event.code == 3 else event.data.load.file
        if not handle:
            raise ValueError('image handle unknown')
        kernel = self.job.kernel
        name = c.create_unicode_buffer(32768)
        length = kernel.GetFinalPathNameByHandleW(handle, name, len(name), 0)
        if not 0 < length < len(name) or not name.value.startswith('\\\\?\\'):
            raise ValueError('image path unknown')
        path = Path(name.value[4:])
        if not (path.parent == Path('C:/Windows/System32')
                or path.is_relative_to(Path('C:/Windows/WinSxS'))
                or path.is_relative_to(Path('C:/Windows/System32/DriverStore/FileRepository'))):
            raise ValueError('native image outside OS scope')
        facts = _snapshot(handle, None, path)
        if path.name.lower() == 'nvml.dll' and (path != NVML or facts != self.held[NVML]):
            raise ValueError('resolved NVML differs')
        if event.code == 3 and (path != EXE or facts != self.held[EXE]):
            raise ValueError('unexpected child image')
        self.images.append(dict(event=event.code, pid=event.pid, path=str(path), snapshot=facts,
                                pin_match=path in self.held and facts == self.held[path]))

    def start(self, *, deadline, clock):
        import ctypes as c
        import msvcrt
        from ctypes import wintypes as w
        from app.smoke.stage_b_process import DiagnosticJob, _DiagnosticProcess
        from app.smoke.tts_native_pipe import Pipe, configure
        self.recheck()
        # 各slotをOS acquisitionより先にownerへ登録する。
        self.job = DiagnosticJob.__new__(DiagnosticJob)
        self.job.__init__(image_observer=self._image)
        configure(self.job.kernel)
        self.job.kernel.GetFinalPathNameByHandleW.argtypes = [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD]
        self.job.kernel.GetFinalPathNameByHandleW.restype = w.DWORD
        for stream in ('stdout', 'stderr'):
            pipe = Pipe(self.job.kernel, stream)
            self.pipes.append(pipe)
            pipe.prepare()
        self.nul = open(os.devnull, 'rb', buffering=0)
        nul_handle = msvcrt.get_osfhandle(self.nul.fileno())
        os.set_handle_inheritable(nul_handle, True)
        self.process = _DiagnosticProcess(self.job.kernel)
        self._create_and_resume(deadline, clock, (nul_handle, *(p.child for p in self.pipes)))
        for pipe in self.pipes:
            pipe.close_child()
        self.nul.close()
        self.nul = None

    def _create_and_resume(self, deadline, clock, handles):
        def admitted():
            if clock() >= deadline:
                raise TimeoutError('query deadline before native operation')
            self.recheck()
            if clock() >= deadline:
                raise TimeoutError('query deadline after custody recheck')
            return True
        self.process.start([str(EXE), *ARGS], self.cwd, self.env,
                           stdio_handles=handles, before_create=admitted)
        self.created = bool(self.process._child_created)
        # AssignとResumeの間でも絶対期限を検査。期限後はsuspended childを再開しない。
        if not self.job.kernel.AssignProcessToJobObject(self.job.handle, int(self.process._handle)):
            raise ValueError('diagnostic Job assignment failed')
        self.job.assigned = True
        admitted()
        if self.job.kernel.ResumeThread(self.process.info.thread) != 1:
            raise ValueError('fresh suspended root resume state unknown')
        self.resumed = True

    def _accept(self, pipe, completion):
        if completion is None or completion[0] != 'read':
            return
        target = self.stdout if pipe.stream == 'stdout' else self.stderr
        data = completion[2]
        if len(target) + len(data) > STREAM_LIMIT:
            self.failure = 'OUTPUT_LIMIT'
        target.extend(data[:max(0, STREAM_LIMIT-len(target))])

    def _io(self, *, issue=True):
        for pipe in self.pipes:
            self._accept(pipe, pipe.poll())
            if issue and not pipe.pending and not pipe.eof:
                self._accept(pipe, pipe.issue())

    def poll(self):
        self.job.pump(0)
        self._io()
        return self.process.poll()

    def stop(self):
        if self._stopped:
            return
        self._stopped = True
        self.stop_request_issued = True
        # accountingやexit-codeの成功を停止要求の前提にしない。
        error = None
        if self.job is not None and getattr(self.job, 'handle', None):
            try:
                self.job.terminate()
            except BaseException as failure:
                error = failure
        if (self.process is not None and self.process._child_created
                and (not self.job.assigned or error is not None)):
            self.process.kill()
        if error is not None:
            raise error
        self.stop_request_returned = True

    def finish(self, *, deadline=None, clock=time.monotonic, sleep=time.sleep):
        exact = None
        physical = False
        code = None
        if self.process is not None:
            self.created = bool(self.process._child_created)
        if self.job is not None and getattr(self.job, 'handle', None):
            settle_deadline = clock() + 10 if self._stopped else None
            while True:
                now = clock()
                if not self._stopped and deadline is not None and now >= deadline:
                    self.failure = 'TIMEOUT'
                    self.stop()
                    settle_deadline = clock() + 10
                if self.job.physical_return(self.process):
                    break
                if settle_deadline is not None and now >= settle_deadline:
                    raise ValueError('exact physical return pending')
                self.job.pump(0)
                self._io()
                sleep(.002)
            exact = self.job.return_snapshot
            physical = self.created
            self.return_observed, self.return_evidence = physical, exact
            if self.created:
                code = self.process.wait()
                self.exit_code = code
            self.job.exception_evidence()
            self.job.close()
        if self.process is not None:
            if self.created:
                self.process.wait()
                self.process.close()
            else:
                self.process.close_auxiliary()
        # 子のexact帰還後にstream EOFを回収。cancel要求とcompletionは別。
        if self.nul is not None:
            self.nul.close()
            self.nul = None
        for pipe in self.pipes:
            pipe.close_child()
        stream_deadline = clock() + 10
        while self.pipes and not all(p.eof for p in self.pipes):
            self._io()
            if clock() >= stream_deadline:
                for pipe in self.pipes:
                    pipe.cancel()
                break
            sleep(.002)
        while any(p.pending for p in self.pipes):
            self._io(issue=False)
            if clock() >= stream_deadline + 10:
                raise ValueError('pipe completion pending')
            sleep(.002)
        for pipe in self.pipes:
            pipe.close()
        self.recheck()
        self.stack.close()
        self.cleanup_complete = True
        publish(self.root/'resolved-images.json', self.images)
        return dict(physical_return=physical, cleanup_complete=True, process_created=self.created,
                    exit_code=code, process_resumed=self.resumed, exact_return=exact, stream_eof=all(p.eof for p in self.pipes),
                    loaded_nvml=any(row.get('path', '').lower() == str(NVML).lower() for row in self.images))

    def hold(self):
        from app.services.fresh_private_directory import _hold_unknown
        _hold_unknown()  # UNKNOWNでは同creatorのexact slotsを捨てない。


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args != ['--execute-once']:
        raise SystemExit('fixed --execute-once required; separately approved one query only')
    if REPO != EXPECTED_REPO:
        raise SystemExit('fixed diagnostic repository required')
    if not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        raise SystemExit('use Python -I -S -B')
    sys.path.insert(0, str(REPO))
    try:
        result = coordinate(ROOT, NativeBackend, claim=private_claim)
    except BaseException:
        print(json.dumps(dict(status='UNKNOWN', reason='COORDINATOR_OR_SLOT_REFUSED',
                              real_tts='NO_GO', additional_query_authorized=False)))
        return 1
    # 固定fieldだけ。stderr/CSV/GPU UUID/path/env/例外本文はdisplayしない。
    print(json.dumps({key: result[key] for key in ('status', 'reason', 'physical_return',
          'cleanup_complete', 'query_start_attempted', 'rows', 'real_tts')}))
    return 0 if result['status'] == 'OK' else 1


if __name__ == '__main__':
    raise SystemExit(main())