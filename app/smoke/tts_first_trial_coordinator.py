"""One operator frame around existing preparation, source and product owners.

No source activation writer, new authority, GPU probe or cleanup worker. Real
use requires a separately approved exact recipe and externally reviewed source
transition. Default imports are stdlib only; Qt follows retained parent inputs.
"""
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone, timedelta
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import sys


class TrialStopped(RuntimeError):
    pass


def _stopped(error, phase):
    """Fixed diagnostics only; never serialize exception text or private paths."""
    from app.smoke.stage_b_diagnostics import TYPES
    trace, line = BaseException.__traceback__.__get__(error), 0
    while trace is not None:
        if trace.tb_frame.f_code.co_filename == __file__:
            line = trace.tb_lineno
        trace = trace.tb_next
    result = dict(status='STOPPED', phase=phase,
                  error_type=TYPES.get(type(error), 'OTHER'), source_line=line)
    if phase in {'runtime_inputs','runtime_parent_layout'}:
        from app.smoke.tts_runtime_inputs import CandidateFailure, safe_failure_facts
        if isinstance(error, CandidateFailure):
            try:result['runtime_inputs'] = safe_failure_facts(error.facts)
            except Exception:result['runtime_inputs'] = dict(phase='unknown',error_type='OTHER',
                diagnostic=dict(version='runtime-input-stop-diagnostic-v1',reason='UNKNOWN',status='UNKNOWN'))
    return result


def record_input_stop(stream, result):
    """One bounded record in the already-owned private log; never a receipt.

    This executes before recipe/log/Launch return. Release UNKNOWN still stays
    in the existing owner, regardless of whether this best-effort record worked.
    """
    if result.get('status') != 'STOPPED' or result.get('phase') != 'runtime_inputs' or 'runtime_inputs' not in result:
        return result
    try:
        from app.smoke.tts_runtime_inputs import safe_failure_facts
        raw = encoded(dict(version='runtime-input-stop-record-v1',status='STOPPED',phase='runtime_inputs',
                           runtime_inputs=safe_failure_facts(result['runtime_inputs']),outer_returned=False))
        if type(raw) is not bytes or len(raw)+2 > 8192:raise ValueError('fixed stop record refused')
        data = b'\n'+raw+b'\n'  # delimit from any earlier captured stdio
        if stream.write(data) != len(data):raise OSError('stop record short write')
        stream.flush()
        os.fsync(stream.fileno())
        return dict(result,diagnostic_storage='SAVED')
    except Exception:
        return dict(result,diagnostic_storage='UNKNOWN')


def record_input_success(stream, result):
    """Use the same owned log, before return; failed measurement stays STOP."""
    if result.get('status') != 'RUNTIME_INPUTS_CANDIDATE':
        return result
    from app.smoke.tts_runtime_inputs import safe_success_metrics
    metrics = safe_success_metrics(result.get('runtime_input_metrics'))
    public = dict(result, runtime_input_metrics=metrics)
    if metrics['status'] != 'RECORDED':
        public.update(status='STOPPED', phase='runtime_input_metrics')
    try:
        raw = encoded(dict(version='runtime-input-success-record-v1', status=public['status'],
                           runtime_input_metrics=metrics, outer_returned=False))
        if type(raw) is not bytes or len(raw)+2 > 8192:raise ValueError('fixed success record refused')
        data = b'\n'+raw+b'\n'
        if stream.write(data) != len(data):raise OSError('success record short write')
        stream.flush()
        os.fsync(stream.fileno())
        return dict(public, metrics_storage='SAVED')
    except Exception:
        return dict(public, status='STOPPED', phase='runtime_input_metrics', metrics_storage='UNKNOWN')


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


def pin(path, data, role='notice'):
    return dict(path=str(path), role=role, kind='raw', size=len(data),
                sha256=hashlib.sha256(data).hexdigest())


def check_dependency_sets(recipe):
    """Check filled pins against separately reviewed parent/worker inventories.

    Set equality detects omissions during filling; inventory completeness still
    requires the applicable source/stdlib/package/DLL review, not a boolean.
    """
    from app.smoke.tts_source_pin import lexical_path
    declared = recipe['dependency_sets']
    actual = dict(parent=recipe['parent_files'], worker=[p for p in recipe['plan']['files']
        if p['role'] in {'interpreter','entry','source','dependency','dll'}])
    if set(declared) != set(actual):
        raise TrialStopped()
    for kind, records in actual.items():
        paths = [lexical_path(p['path']) for p in records]
        expected = [lexical_path(p) for p in declared[kind]]
        if not expected or len(set(expected)) != len(expected) or len(set(paths)) != len(paths) or set(paths) != set(expected):
            raise TrialStopped()
    qt = Path(recipe['parent_site'])/'PySide6'
    shiboken = Path(recipe['parent_site'])/'shiboken6'
    if any(Path(p['path']).is_relative_to(root) for p in actual['worker'] for root in (qt,shiboken)):
        raise TrialStopped()  # no GUI DLL/search directories in the worker profile


MAX_RECIPE = 16*1024*1024


def decode_private_recipe(directory, raw):
    """Pure input checks shared by the one-shot writer and retained reader."""
    from app.smoke.tts_source_pin import lexical_path
    if type(raw) is not bytes or len(raw) > MAX_RECIPE:
        raise TrialStopped()
    recipe = json.loads(raw)
    if encoded(recipe) != raw:
        raise TrialStopped()
    directory = lexical_path(directory)
    if 'stage' in recipe:
        if recipe['stage'] == 'runtime-parent-layout-v1':
            from app.smoke.tts_runtime_layout import validate_spec
        else:
            from app.smoke.tts_runtime_inputs import validate_spec
        validate_spec(recipe, directory)
        return recipe
    root, evidence = (lexical_path(recipe['plan'][k]) for k in ('root','evidence'))
    if (recipe['launch_directory'] != str(directory)
            or any(directory == p or directory.is_relative_to(p) or p.is_relative_to(directory)
                   for p in (root,evidence))
            or any(recipe['plan'][k] != '' for k in ('started_utc','expires_utc'))
            or any(Path(p['path']) == directory/'recipe.json' for p in recipe['parent_files'])):
        raise TrialStopped()
    return recipe


@contextmanager
def exclusive_stream(path):
    stream = Path(path).open('xb')
    try:
        yield stream
    finally:
        try:
            stream.close()
        except BaseException:
            from app.services.fresh_private_directory import _hold_unknown
            _hold_unknown()  # same writer, never infer release or close twice


def exclusive(path, data):
    with exclusive_stream(path) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


@contextmanager
def protected_stdio(stream, *, restore=True):
    """Existing fd capture extended to Win32 standard handles, same frame.

    A NUL outer scope covers bootstrap/last release; a private file inner scope
    records product work. Never restore either boundary on UNKNOWN release.
    """
    import ctypes as c
    from ctypes import wintypes as w
    import msvcrt
    from app.services.fresh_private_directory import _hold_unknown
    kernel = c.WinDLL('kernel32', use_last_error=True)
    kernel.GetStdHandle.argtypes = [w.DWORD]
    kernel.GetStdHandle.restype = w.HANDLE
    kernel.SetStdHandle.argtypes = [w.DWORD, w.HANDLE]
    kernel.SetStdHandle.restype = w.BOOL
    saved = []
    try:
        sys.stdout.flush(); sys.stderr.flush()
        for descriptor, standard in ((1, 0xfffffff5), (2, 0xfffffff4)):
            native = kernel.GetStdHandle(standard)
            if native in (None, c.c_void_p(-1).value):
                raise TrialStopped()
            old_fd_handle = msvcrt.get_osfhandle(descriptor)
            original = os.dup(descriptor)
            saved.append((descriptor, standard, original, native, old_fd_handle))
            os.dup2(stream.fileno(), descriptor)
            if not kernel.SetStdHandle(standard, msvcrt.get_osfhandle(descriptor)):
                raise TrialStopped()
    except BaseException:
        _hold_unknown()  # possibly partial fd/native handoff; no imports follow
    try:
        yield
    finally:
        try:
            sys.stdout.flush(); sys.stderr.flush()
            for descriptor, standard, original, native, old_fd_handle in reversed(saved):
                if not restore:
                    # Production CLI keeps its process standard streams on NUL
                    # through Python atexit/module teardown. Only these saved
                    # duplicates are ours to close; fd1/2 remain process-owned.
                    os.close(original)
                    continue
                # The old CRT handle may have been closed by dup2. Temporarily
                # point to its owned duplicate, then to the restored CRT handle.
                if not kernel.SetStdHandle(standard, msvcrt.get_osfhandle(original)):
                    raise TrialStopped()
                os.dup2(original, descriptor)
                restored = msvcrt.get_osfhandle(descriptor) if native == old_fd_handle else native
                if not kernel.SetStdHandle(standard, restored):
                    raise TrialStopped()
                os.close(original)
        except BaseException:
            _hold_unknown()  # exact descriptors/stream remain in this frame


def source_item(plan):
    items = [p for p in plan['files'] if p['kind'] == 'seal']
    if len(items) != 1:
        raise TrialStopped()
    return items[0]


def check_window(plan, now):
    start, end = (datetime.strptime(plan[k], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
                  for k in ('started_utc', 'expires_utc'))
    if now.tzinfo is None or not start <= now < end or not 0 < (end-start).total_seconds() <= 3600:
        raise TrialStopped()


def publish_window(plan, now, writer=exclusive):
    """Called exactly once after confirmation; no retry/reset on partial writes."""
    from app.smoke.tts_personal_contract import record_documents
    from app.smoke.tts_source_pin import transitions, render_changes
    root, evidence = Path(plan['root']), Path(plan['evidence'])
    if (evidence/'t0.json').exists() or Path(plan['pin']).exists():
        raise TrialStopped()
    start = now.replace(microsecond=0)
    plan['started_utc'] = start.strftime('%Y-%m-%dT%H:%M:%SZ')
    plan['expires_utc'] = (start+timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M:%SZ')
    writer(evidence/'t0.json', encoded(dict(started_utc=plan['started_utc'], expires_utc=plan['expires_utc'])))
    for path, data in record_documents(plan).items():
        writer(path, data)
        plan['files'].append(pin(path, data))
    plan['activation_diff'], plan['reseal_diff'] = transitions(plan)
    sealed = Path(source_item(plan)['path']).read_bytes()
    changes = render_changes(sealed, plan)
    writer(Path(plan['pin']), encoded(plan))
    for name, data in changes.items():
        writer(evidence/(name+'.review'), data)
    return changes


def fresh_real_factory(plan_bytes):
    """No warmed from-import class, no in-memory seal assignment or CLI grant."""
    if 'app.smoke.tts_first_trial' in sys.modules:
        raise TrialStopped()
    module = importlib.reload(importlib.import_module('app.smoke.tts_real_entry'))
    launch = module.RealTtsLaunch(plan_bytes)
    if not launch.admitted():
        raise TrialStopped()
    factory = importlib.import_module('app.smoke.tts_first_trial')
    if factory.RealTtsLaunch is not type(launch):
        raise TrialStopped()
    return factory, launch


def failure_close(graph):
    """Only request the existing AppClose once; no alternative shutdown path."""
    window, close, sessions, orchestrator = graph
    tts, player = window.product_composition.tts, window.product_composition.player
    facts = dict(failed=False, close_requests=0)
    def stop(*_):
        if facts['failed']:
            return
        facts['failed'] = True
        if close.is_closing:
            return
        facts['close_requests'] += 1  # claim before synchronous callback/reentry
        close.request_close()
    for name in ('preload_failed', 'preload_cancelled', 'character_claim_failed',
                 'character_claim_cancelled', 'prepare_failed', 'prepare_cancelled',
                 'generation_failed', 'generation_cancelled', 'runtime_lost'):
        getattr(tts, name).connect(stop)
    player.playback_failed.connect(stop)
    player.source_release_failed.connect(stop)
    return facts, stop


def run_gui(plan, *, factory=None, launch=None, paths=None, drive=None,
            now=lambda: datetime.now(timezone.utc), plugin_guard=None):
    """The same live product owner handles exceptions and unexpected loop exit."""
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    captured = []
    graph = observer = None
    try:
        app = QApplication.instance() or QApplication([])
        if plugin_guard is not None:plugin_guard()
        if paths is None:
            graph, observer = factory.compose_first_trial(app, launch, composition_observer=captured.append)
        else:
            graph, observer = factory.compose_fake_first_trial(app, paths, composition_observer=captured.append)
        facts, stop = failure_close(graph)
        window, close, sessions, orchestrator = graph
        from app.services.offline_responses import FirstTtsTrialStream
        display = [False]
        def closing(state):
            if getattr(state, 'value', None) == 'draining':
                display[0] = FirstTtsTrialStream.TEXT in window.history_edit.toPlainText()
        close.state_changed.connect(closing)
        timer = QTimer(window)
        end = datetime.strptime(plan['expires_utc'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
        ticket = [None]
        def progress():
            try:
                process = window.product_composition.tts._process
                if (getattr(process, 'poll_error', None) is not None
                        or getattr(process, 'return_unknown', False)):
                    stop()
                if close.is_closing:
                    return
                startup = window.persistent_startup
                persistence = window.persistence_product
                if now() >= end or startup.error is not None:
                    stop(); return
                intent = persistence.editor._intent
                accepted = getattr(getattr(intent, 'receipt', None), 'accepted', None)
                execution = getattr(accepted, 'execution', None)
                if execution is not None:
                    ticket[0] = execution.ticket  # identity only, not the body
                if ticket[0] is not None:
                    observed = persistence.core.inspect(ticket[0])
                    semantic = observed.semantic
                    if observed.block is not None or (semantic is not None and semantic.state.value != 'SUCCEEDED'):
                        stop()
            except Exception:
                stop()
        timer.setInterval(25)
        timer.timeout.connect(progress)
        window.persistence_product.bridge.progressed.connect(progress)
        timer.start()
        window.show()
        if drive is not None:
            drive(app, graph, observer, stop)
        app.exec()
        snapshot = observer.snapshot()
        if snapshot.get('observation') != 'observed' or not snapshot.get('qt_disposed'):
            facts['failed'] = True
            # Existing factory failure loop owns every partial resource; if it
            # cannot settle, it blocks here rather than releasing caller custody.
            window.product_composition.abort_factory()
            snapshot = observer.snapshot()
        physical = all(snapshot.get(k) is True for k in (
            'qt_disposed', 'store_closed', 'settings_closed', 'persistence_settled',
            'tts_quiet', 'player_quiet', 'speech_quiet', 'queue_quiet',
            'wav_registry_closed', 'activation_retired', 'natives_disposed'))
        native = window.product_composition.tts._process
        resources = getattr(native, 'resources', None)
        native_facts = dict(process_tree_returned=True, pipes_returned=True, thread_returned=True,
                            worker_exit_code=None, return_unknown=False, poll_unknown=False,
                            native_failed=False)
        if resources is not None:
            returned, _ = resources.observe()
            native_facts = dict(process_tree_returned=returned.tree_returned,
                pipes_returned=all(not p.pending for p in resources.pipes.values()) and returned.owner_cleaned,
                thread_returned=returned.thread_returned and not resources._thread.is_alive(),
                worker_exit_code=None if resources.process is None else resources.process.returncode,
                return_unknown=getattr(native, 'return_unknown', False),
                poll_unknown=getattr(native, 'poll_error', None) is not None,
                native_failed=bool(returned.primary_failure or returned.cleanup_errors
                    or resources.process is not None and resources.process.returncode != 0))
            physical = physical and returned.complete and all(native_facts[k] for k in (
                'process_tree_returned', 'pipes_returned', 'thread_returned'))
        if any(native_facts[k] for k in ('return_unknown', 'poll_unknown', 'native_failed')):
            facts['failed'] = True
        success = (not facts['failed'] and snapshot.get('observation') == 'observed'
                   and all(snapshot.get(k) == 1 for k in ('generation_accepted', 'generated',
                       'playback_started', 'playback_finished', 'source_released'))
                   and snapshot.get('generation_failed', 0) == 0
                   and snapshot.get('generated_wavs_deleted') is True and display[0])
        if paths is None:
            success = success and snapshot.get('watermark_encode_reported') == 1
        saved = _saved_response(plan, FirstTtsTrialStream.TEXT,
                                window.product_composition.store.storage_location) if physical else False
        return dict(physical=physical, succeeded=bool(success and saved),
                    saved=saved, displayed=display[0], close_requests=facts['close_requests'],
                    **native_facts)
    except BaseException:
        if captured:
            captured[0].abort_factory()
        return dict(physical=bool(captured and captured[0].qt_disposed), succeeded=False, close_requests=0)


def _saved_response(plan, expected, path):
    """After the Store owner returned, a short read-only check, no body output."""
    import sqlite3
    # Same dedicated product path as ConversationStore, never an old user DB.
    if path is None or not Path(path).is_relative_to(Path(plan['root'])/'PuellaPartner'):
        return False
    path = Path(path)
    connection = sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)
    try:
        rows = connection.execute('SELECT status,assistant_text FROM turns ORDER BY turn_seq LIMIT 2').fetchall()
        return len(rows) == 1 and rows[0] == ('SUCCEEDED', expected)
    finally:
        try:
            connection.close()
        except BaseException:
            from app.services.fresh_private_directory import _hold_unknown
            _hold_unknown()


class NativeBindings:
    def __init__(self, confirm, publish, *, writer=exclusive):
        self.confirm, self.publish, self.writer = confirm, publish, writer

    @staticmethod
    def now():
        return datetime.now(timezone.utc)

    @staticmethod
    def creation_clock():
        return datetime.now(timezone.utc)

    @staticmethod
    def hold_unknown():
        from app.services.fresh_private_directory import _hold_unknown
        _hold_unknown()

    def launch_directory(self, path):
        # Bootstrap uses stdlib-only Privacy; no Qt or parent site is needed.
        from app.services.emergency_files import WindowsPrivacy
        from app.smoke.tts_source_pin import lexical_path
        path = lexical_path(path)
        repo = Path(__file__).resolve().parents[2]
        if path.parent != repo/'outputs':
            raise TrialStopped()
        self.privacy = WindowsPrivacy(strict_release=True)
        return self.privacy.fresh_directory(path)

    def recipe_acl(self, handle):
        self.recipe_input_acl(handle)

    def recipe_input_acl(self, handle, *, directory=False):
        from app.services.fresh_private_directory import _acl
        _acl(self.privacy, handle, directory=directory)

    @contextmanager
    def recipe_destination(self, directory):
        """Observe an existing operator-held Launch; never create/adopt a run.

        Caller still needs the live CLI's before_recipe checkpoint. Our exact
        read leases prove identity/custody, not another process's liveness.
        """
        import ctypes
        from app.smoke.paths import _kernel32
        from app.smoke.tts_entry_assets import retain_items
        from app.smoke.stage_b_dependencies import _opened, _snapshot
        from app.services.fresh_private_directory import _facts, _close, _hold_unknown
        with retain_items([], directories=(directory,)):
            try:
                handle = _kernel32.CreateFileW(str(directory),0x20080,3,None,3,0x02200000,None)
            except BaseException:
                _hold_unknown()
            if handle in (None,ctypes.c_void_p(-1).value):
                raise TrialStopped()
            try:
                before = _facts(_kernel32,handle,directory)
                self.recipe_input_acl(handle,directory=True)
                record = directory/'launch-created.json'
                with _opened(record,strict_release=True) as (record_handle, stream):
                    observed = _snapshot(record_handle,stream,record)
                    if observed[2] > 4096 or observed[4] != 1:
                        raise TrialStopped()
                    self.recipe_input_acl(record_handle)
                    raw = stream.read(4097)
                    facts = json.loads(raw)
                    if (encoded(facts) != raw or set(facts) != {
                            'created_utc','retain_until_utc','automatic_delete_authorized'}
                            or facts['automatic_delete_authorized'] is not False):
                        raise TrialStopped()
                    start,end = (datetime.strptime(facts[k],'%Y-%m-%dT%H:%M:%SZ')
                                 for k in ('created_utc','retain_until_utc'))
                    if end-start != timedelta(days=30):
                        raise TrialStopped()
                    yield
                    if _snapshot(record_handle,stream,record) != observed:
                        raise TrialStopped()
                    self.recipe_input_acl(record_handle)
                if _facts(_kernel32,handle,directory) != before:
                    raise TrialStopped()
                self.recipe_input_acl(handle,directory=True)
            finally:
                _close(self.privacy.k,handle)

    def save_recipe(self, directory, raw):
        """Cold one-shot save only; no site, fresh root, clock or authority."""
        from app.services.emergency_files import WindowsPrivacy
        from app.smoke.tts_source_pin import lexical_path
        from app.smoke.stage_b_dependencies import _opened, _snapshot
        directory = lexical_path(directory)
        repo = Path(__file__).resolve().parents[2]
        recipe = decode_private_recipe(directory,raw)
        if 'stage' not in recipe and (directory.parent != repo/'outputs' or Path(recipe['plan']['repo']) != repo
                or Path(recipe['plan']['interpreter']) != Path(sys.executable)
                or any(Path(recipe['plan'][k]).exists() for k in ('root','evidence'))):
            raise TrialStopped()
        if 'stage' not in recipe:check_dependency_sets(recipe)
        self.privacy = WindowsPrivacy(strict_release=True)
        with self.recipe_destination(directory):
            path = directory/'recipe.json'
            self.writer(path,raw)  # exclusive + flush/fsync; never repair/retry
            with _opened(path,strict_release=True) as (handle,stream):
                before = _snapshot(handle,stream,path)
                if before[2] != len(raw) or before[4] != 1:
                    raise TrialStopped()
                self.recipe_input_acl(handle)
                if stream.read(MAX_RECIPE+1) != raw or _snapshot(handle,stream,path) != before:
                    raise TrialStopped()

    @contextmanager
    def private_recipe(self, directory):
        from app.smoke.stage_b_dependencies import dependency_path, _opened, _snapshot
        path = dependency_path(directory/'recipe.json')
        with _opened(path, strict_release=True,
                     on_unknown=lambda reason: self.publish('private_recipe_' + reason)) as (handle, stream):
            before = _snapshot(handle, stream, path)
            if before[2] > MAX_RECIPE or before[4] != 1:
                raise TrialStopped()
            self.recipe_acl(handle)
            raw = stream.read(MAX_RECIPE+1)
            recipe = decode_private_recipe(directory,raw)
            if _snapshot(handle, stream, path) != before:
                raise TrialStopped()
            if 'stage' in recipe:
                import threading
                state = dict(raw=raw, directory=directory, creator=threading.get_ident(), used=False)
                if getattr(self, '_runtime_input_scope', None) is not None:raise TrialStopped()
                self._runtime_input_scope = state
                try:
                    yield recipe
                    if _snapshot(handle, stream, path) != before:raise TrialStopped()
                finally:
                    self._runtime_input_scope = None
                return
            # Bind immutable input bytes through the generated parent notice,
            # not a self-containing hash inside the input recipe itself.
            envelope=(pin(path, raw, 'dependency'),
                      pin(directory/'launch-created.json', self.launch_record, 'dependency'))
            for item in envelope:
                recipe['parent_files'].append(item)
                recipe['dependency_sets']['parent'].append(item['path'])
            if recipe['plan'].get('version')==6:
                self._recipe_envelope=(encoded(envelope),before)
            try:
                yield recipe
                if _snapshot(handle, stream, path) != before:
                    raise TrialStopped()
            finally:
                if recipe['plan'].get('version')==6:self._recipe_envelope=None

    def _parent_runtime_items(self,recipe):
        """Exclude only this live reader's two envelopes from the trust cycle.

        Both stay in parent custody and parent-inputs.json. They are not runtime
        dependencies and cannot contain their own enclosing record's digest.
        """
        current=getattr(self,'_recipe_envelope',None)
        if current is None:raise TrialStopped()
        envelope=json.loads(current[0])
        directory=Path(recipe['launch_directory'])
        expected={directory/'recipe.json',directory/'launch-created.json'}
        if (len(envelope)!=2 or {Path(p['path']) for p in envelope}!=expected
                or any(p['kind']!='raw' or p['role']!='dependency' for p in envelope)):
            raise TrialStopped()
        found=[p for p in recipe['parent_files'] if Path(p['path']) in expected]
        if sorted(found,key=lambda p:p['path'])!=sorted(envelope,key=lambda p:p['path']):
            raise TrialStopped()
        return [p for p in recipe['parent_files'] if Path(p['path']) not in expected]

    @contextmanager
    def _runtime_input_reader(self, path, *, cancelled):
        import ctypes
        import threading
        from app.smoke.tts_entry_assets import retain_items
        from app.smoke.stage_b_dependencies import _retained, _snapshot, READ_BUFFER_SIZE
        from app.smoke.tts_source_pin import lexical_path
        path = lexical_path(path)
        unknown = lambda reason: self.publish('runtime_input_custody_'+reason)
        # Keep every ancestor and the exact parent before the leaf is opened.
        with retain_items([], directories=(path.parent,), cancelled=cancelled, on_unknown=unknown):
            with _retained(path, ctypes.create_string_buffer(READ_BUFFER_SIZE), cancelled=cancelled,
                           on_unknown=unknown) as (handle, reader):
                before = _snapshot(handle, reader, path)
                creator, active = threading.get_ident(), True
                def recheck():
                    if not active or threading.get_ident() != creator or cancelled():raise TrialStopped()
                    if _snapshot(handle, reader, path) != before:raise TrialStopped()
                def read_at(offset, size):
                    recheck(); value=reader.read_at(offset,size); recheck()
                    return value
                primary = None
                try:
                    yield before, read_at, recheck
                except Exception as error:
                    primary = error
                    raise
                finally:
                    try:
                        try:recheck()
                        except Exception:
                            if primary is None:raise
                    finally:active = False

    def _runtime_input_names(self, directory, limit, *, cancelled):
        import ctypes
        from ctypes import wintypes as w
        import threading
        from app.smoke.tts_entry_assets import retain_items
        from app.smoke.paths import _kernel32
        from app.smoke.tts_source_pin import lexical_path
        from app.services.fresh_private_directory import _hold_reported
        # A CPython scandir close does not expose FindClose's BOOL. Keep the
        # search HANDLE in this same frame and observe its one close directly.
        class FindData(ctypes.Structure):
            _fields_ = [('attributes',w.DWORD),('created',w.FILETIME),('accessed',w.FILETIME),
                        ('written',w.FILETIME),('size_high',w.DWORD),('size_low',w.DWORD),
                        ('reserved0',w.DWORD),('reserved1',w.DWORD),
                        ('name',w.WCHAR*260),('alternate',w.WCHAR*14)]
        first, next_file, close = _kernel32.FindFirstFileW, _kernel32.FindNextFileW, _kernel32.FindClose
        first.argtypes, first.restype = [w.LPCWSTR,ctypes.POINTER(FindData)], w.HANDLE
        next_file.argtypes, next_file.restype = [w.HANDLE,ctypes.POINTER(FindData)], w.BOOL
        close.argtypes, close.restype = [w.HANDLE], w.BOOL
        unknown = lambda reason: self.publish('runtime_input_custody_'+reason)
        creator = threading.get_ident()
        with retain_items([], directories=(directory,), cancelled=cancelled, on_unknown=unknown):
            data = FindData()
            try:handle = first(str(directory/'*'),ctypes.byref(data))
            except BaseException:
                _hold_reported(unknown,'census_open_unknown')
                raise
            if handle == ctypes.c_void_p(-1).value:
                if ctypes.get_last_error() == 2:return  # no entries, no search HANDLE
                raise TrialStopped()
            if handle is None:_hold_reported(unknown,'census_open_unknown')
            try:
                count = 0
                while True:
                    if threading.get_ident() != creator or cancelled():raise TrialStopped()
                    if data.name not in {'.','..'}:
                        if count >= limit:raise TrialStopped()
                        if not data.name or Path(data.name).name != data.name:raise TrialStopped()
                        path = lexical_path(directory/data.name)
                        if path.parent != directory or data.attributes & (0x400|0x40):raise TrialStopped()
                        count += 1
                        yield path
                    if threading.get_ident() != creator or cancelled():raise TrialStopped()
                    try:found = next_file(handle,ctypes.byref(data))
                    except BaseException:
                        _hold_reported(unknown,'census_read_unknown')
                        raise
                    if not found:
                        if ctypes.get_last_error() != 18:raise TrialStopped()
                        break
            finally:
                try:closed = close(handle)
                except BaseException:
                    _hold_reported(unknown,'census_close_unknown')
                    raise
                if not closed:_hold_reported(unknown,'census_close_unknown')

    def prepare_runtime_inputs(self, recipe):
        """Candidate-only preparation in this live private recipe/creator frame.
        No source transition, target copy, asset operation or product admission.
        """
        import threading
        import time
        from app.smoke import tts_runtime_inputs as inputs
        from app.smoke.tts_entry_assets import retain_items
        from app.smoke.tts_source_pin import slot_span
        from app.smoke import tts_real_entry
        state = getattr(self,'_runtime_input_scope',None)
        if (state is None or state['used'] or getattr(self,'_runtime_input_attempted',False)
                or state['creator'] != threading.get_ident()
                or state['raw'] != encoded(recipe) or not isinstance(self.launch_record,bytes)):
            raise TrialStopped()
        state['used'] = True  # failed attempts never reacquire within this scope
        self._runtime_input_attempted = True  # no new recipe scope can retry this Launch
        directory = state['directory']
        paths, directories, native = inputs.validate_spec(recipe,directory)
        if tts_real_entry._APPROVED_REAL_PIN is not None:raise TrialStopped()
        start = time.monotonic()
        cancelled = lambda: time.monotonic()-start >= inputs.SECONDS
        self.host()  # existing product non-admin/AppContainer checks; not a fixed SID binding
        def closed(read_at):
            raw = read_at(Path(recipe['closed_source']['path']),0,recipe['closed_source']['size'])
            if slot_span(raw)[2] is not None or tts_real_entry._APPROVED_REAL_PIN is not None:raise TrialStopped()
        expected = [recipe['closed_source'], pin(directory/'launch-created.json',self.launch_record,'dependency')]
        with retain_items(expected, inspect=closed, cancelled=cancelled,
                          on_unknown=lambda reason:self.publish('runtime_input_source_'+reason)) as recheck:
            result, metrics = inputs.collect(recipe,paths,directories,native,
                lambda path:self._runtime_input_reader(path,cancelled=cancelled),
                lambda path,limit:self._runtime_input_names(path,limit,cancelled=cancelled), cancelled=cancelled,
                cancel_reason='PARENT_DEADLINE', with_metrics=True)
            recheck()
            if tts_real_entry._APPROVED_REAL_PIN is not None:raise TrialStopped()
            self.writer(directory/'runtime-inputs.candidate.json',encoded(result))
            recheck()
        return dict(result, success_metrics=metrics)

    @contextmanager
    def _runtime_layout_writer(self, path, *, cancelled):
        import threading
        creator,active=threading.get_ident(),True
        with exclusive_stream(path) as stream:
            def write(block):
                if not active or threading.get_ident()!=creator or cancelled():raise TrialStopped()
                return stream.write(block)
            try:
                yield write
                if cancelled():raise TrialStopped()
                stream.flush();os.fsync(stream.fileno())
            finally:active=False

    def prepare_runtime_layout(self, recipe):
        """One fixed fresh public placement; transfer equality is not trust."""
        import threading
        import time
        from app.smoke import tts_runtime_layout as layout
        from app.smoke.tts_entry_assets import retain_items
        from app.smoke.tts_source_pin import slot_span
        from app.smoke import tts_real_entry
        state=getattr(self,'_runtime_input_scope',None)
        if (state is None or state['used'] or getattr(self,'_runtime_input_attempted',False)
                or state['creator']!=threading.get_ident() or state['raw']!=encoded(recipe)
                or not isinstance(self.launch_record,bytes)):raise TrialStopped()
        state['used']=True;self._runtime_input_attempted=True
        pairs,directories=layout.validate_spec(recipe,state['directory'])
        if tts_real_entry._APPROVED_REAL_PIN is not None:raise TrialStopped()
        start=time.monotonic();cancelled=lambda:time.monotonic()-start >= layout.inputs.SECONDS
        self.host()
        def closed(read_at):
            raw=read_at(Path(recipe['closed_source']['path']),0,recipe['closed_source']['size'])
            if slot_span(raw)[2] is not None or tts_real_entry._APPROVED_REAL_PIN is not None:raise TrialStopped()
        expected=[recipe['closed_source'],pin(state['directory']/'launch-created.json',self.launch_record,'dependency')]
        with retain_items(expected,inspect=closed,cancelled=cancelled,
                          on_unknown=lambda reason:self.publish('runtime_layout_source_'+reason)) as recheck:
            with ExitStack() as held:
                for directory in directories:
                    if cancelled():raise TrialStopped()
                    held.enter_context(self.privacy.fresh_directory(directory))
                result=layout.place(recipe,pairs,lambda path:self._runtime_input_reader(path,cancelled=cancelled),
                    lambda path:self._runtime_layout_writer(path,cancelled=cancelled),cancelled=cancelled)
                recheck()
                if tts_real_entry._APPROVED_REAL_PIN is not None:raise TrialStopped()
                self.writer(state['directory']/'parent-layout.candidate.json',encoded(result))
                recheck()
        return result

    @contextmanager
    def runtime_scope(self, recipe):
        """Process-local stdio capture, same caller frame, no logging service."""
        from app.services.fresh_private_directory import _hold_unknown
        path = Path(recipe['plan']['evidence'])/'parent-runtime.private.log'
        stream = path.open('xb', buffering=0)
        try:
            with protected_stdio(stream):
                yield
        finally:
            try:
                stream.close()
            except BaseException:
                _hold_unknown()  # exact stream/descriptors stay in this frame

    @staticmethod
    def host():
        """Normal-user preflight only; no SID, ACL mutation or GPU observation."""
        import ctypes as c
        from ctypes import wintypes as w
        from app.services.fresh_private_directory import _close
        kernel, security = c.WinDLL('kernel32', use_last_error=True), c.WinDLL('advapi32', use_last_error=True)
        kernel.GetCurrentProcess.restype = w.HANDLE
        kernel.CloseHandle.argtypes = [w.HANDLE]
        security.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, c.POINTER(w.HANDLE)]
        security.GetTokenInformation.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD, c.POINTER(w.DWORD)]
        token = w.HANDLE()
        if not security.OpenProcessToken(kernel.GetCurrentProcess(), 8, c.byref(token)):
            raise TrialStopped()
        try:
            for kind in (20, 29):  # elevation, AppContainer; no identity values
                value, size = w.DWORD(), w.DWORD()
                if (not security.GetTokenInformation(token, kind, c.byref(value), c.sizeof(value), c.byref(size))
                        or value.value):
                    raise TrialStopped()
        finally:
            _close(kernel, token)

    @contextmanager
    def parent_scope(self, recipe):
        from app.smoke.tts_entry_assets import retain_items
        check_dependency_sets(recipe)
        parent = recipe['parent_files']
        if not parent or any(p['kind'] != 'raw' for p in parent):
            raise TrialStopped()
        target = Path(source_item(recipe['plan'])['path'])
        if Path(recipe['plan']['repo']) != Path(__file__).resolve().parents[2]:
            raise TrialStopped()
        if Path(sys.executable) != Path(recipe['plan']['interpreter']):
            raise TrialStopped()
        if any(Path(p['path']) == target for p in parent):
            raise TrialStopped()
        site = Path(recipe['parent_site'])
        required = {Path(sys.executable), Path(__file__),
                    Path(recipe['plan']['repo'])/'scripts/run_real_tts_first_trial.py',
                    site/'PySide6/QtCore.pyd', site/'PySide6/Qt6Core.dll'}
        if not required <= {Path(p['path']) for p in parent}:
            raise TrialStopped()
        from app.smoke.tts_runtime_dependencies import validate_runtime_ledger
        trusted=recipe['plan'].get('version')==6
        runtime=self._parent_runtime_items(recipe) if trusted else parent
        snapshots={}
        qualified=[]
        def inspect(read_at):
            if trusted:
                from app.smoke.tts_runtime_trust import validate_trusted_runtime
                if snapshots.get(Path(recipe['launch_directory'])/'recipe.json')!=self._recipe_envelope[1]:
                    raise TrialStopped()
                evidence=validate_trusted_runtime(runtime,recipe['plan']['runtime_contract']['record'],
                    read_at,scope='parent',pin_bytes=encoded(recipe['plan']),held=snapshots)
                if evidence.ledger.ledger_path != Path(recipe['launch_directory'])/'parent-runtime.json':
                    raise TrialStopped()
                evidence.check_execution((sys.executable,'-I','-S','-B',*sys.argv),Path.cwd(),dict(os.environ))
                qualified.append(evidence)
            else:
                validate_runtime_ledger(parent, Path(recipe['launch_directory'])/'parent-runtime.json',
                                        read_at, scope='parent').require_closed()
        extra=dict(snapshots=lambda values:snapshots.update(values)) if trusted else {}
        with retain_items(parent, on_unknown=lambda reason: self.publish('parent_custody_' + reason),
                          inspect=inspect,**extra) as recheck:
            self.host()
            site = recipe['parent_site']
            before = list(sys.path)
            try:
                if trusted:
                    if len(qualified)!=1:raise TrialStopped()
                    # Qualification before T0 is not source/GUI/TTS authority.
                    self._trusted_parent=(qualified[0],recheck)
                if recipe['plan'].get('runtime_contract',{}).get('id') not in {
                        'personal-local-bounded-runtime-v2', 'personal-local-bounded-runtime-v3', 'personal-local-bounded-runtime-v4', 'personal-local-bounded-runtime-v5'}:
                    sys.path.insert(0, site)
                yield
            finally:
                if trusted:self._trusted_parent=None
                sys.path[:] = before

    @contextmanager
    def prepare(self, recipe):
        from app.services.emergency_files import WindowsPrivacy
        from app.smoke.paths import SmokePaths, check_path
        from app.smoke.tts_entry_assets import asset_inventory, check_item
        from app.smoke.stage_b_dependencies import dependency_path, _opened, _snapshot
        plan = recipe['plan']
        root, evidence = Path(plan['root']), Path(plan['evidence'])
        if root.exists() or evidence.exists() or root == evidence or not evidence.is_relative_to(Path(plan['repo'])/'outputs'):
            raise TrialStopped()
        from app.smoke.tts_source_pin import slot_span
        from app.smoke.tts_source_pin import lexical_path
        for path in (root, evidence, Path(plan['repo'])):
            if lexical_path(path) != path:
                raise TrialStopped()
        if re.fullmatch('[0-9a-f]{32}', recipe['trial_id']) is None:
            raise TrialStopped()
        source = source_item(plan)
        if (Path(source['path']) != Path(plan['repo'])/'app/smoke/tts_real_entry.py'
                or Path(plan['pin']) != root/'real-tts-pin.json'):
            raise TrialStopped()
        sealed = Path(source['path']).read_bytes()
        if (slot_span(sealed)[2] is not None or len(sealed) != source['size']
                or hashlib.sha256(sealed).hexdigest() != source['sha256']):
            raise TrialStopped()
        wanted = asset_inventory(plan, inspect=False)
        copies = recipe['copies']
        destinations = {Path(p['destination']) for p in copies}
        notices = {Path(p['path']) for p in plan['files'] if p['role'] == 'notice'}
        if len(copies) != 25 or len(destinations) != 25 or not wanted <= destinations or not destinations <= wanted | notices:
            raise TrialStopped()
        pins = {Path(p['path']): p for p in plan['files']}
        if (any(not dst.is_relative_to(root) for dst in destinations)
                or any(lexical_path(p['destination']) != Path(p['destination']) for p in copies)
                or any(not lexical_path(p['source']).is_absolute() for p in copies)
                or any(Path(p['source']).is_relative_to(root) for p in copies)):
            raise TrialStopped()
        for document in recipe['documents']:
            path = lexical_path(document['path'])
            if not path.is_relative_to(root/'licenses') or path in destinations:
                raise TrialStopped()
        paths = SmokePaths(root)  # refuse product/source roots before creation
        required = sum(pins[p]['size'] for p in destinations) + 10*1024**3
        if shutil.disk_usage(root.parent).free < required:
            raise TrialStopped()
        privacy = WindowsPrivacy(strict_release=True)
        with ExitStack() as held:
            held.enter_context(privacy.fresh_directory(evidence))
            created = self.launch_created if hasattr(self, 'launch_created') else self.creation_clock().replace(microsecond=0)
            self.writer(evidence/'coordinator-started.json', encoded(dict(started=True,
                created_utc=created.strftime('%Y-%m-%dT%H:%M:%SZ'),
                retain_until_utc=(created+timedelta(days=30)).strftime('%Y-%m-%dT%H:%M:%SZ'),
                automatic_delete_authorized=False)))
            held.enter_context(privacy.fresh_directory(root))
            for rel in ('characters', 'voices', 'assets', 'wav', 'tmp', 'worker', 'diagnostics',
                        'cache/hf/hub', 'cache/torch', 'cache/numba', 'home', 'licenses'):
                (root/rel).mkdir(parents=True, exist_ok=True)
                check_path(root/rel)
            for item in copies:
                src = dependency_path(item['source'])
                dst = Path(item['destination'])
                dst.parent.mkdir(parents=True, exist_ok=True)
                check_path(dst.parent)
                expected = pins[dst]
                with _opened(src, strict_release=True) as (handle, stream):
                    before = _snapshot(handle, stream, src)
                    if before[4] != 1:
                        raise TrialStopped()
                    digest = hashlib.sha256(); size = 0
                    with exclusive_stream(dst) as target:
                        for block in iter(lambda: stream.read(4*1024*1024), b''):
                            target.write(block); digest.update(block); size += len(block)
                        target.flush(); os.fsync(target.fileno())
                    if (size != expected['size'] or digest.hexdigest() != expected['sha256']
                            or _snapshot(handle, stream, src) != before):
                        raise TrialStopped()
                with _opened(dst, strict_release=True) as (handle, stream):
                    before = _snapshot(handle, stream, dst)
                    check_item(dst, expected, b'', file=stream)
                    if before[4] != 1 or _snapshot(handle, stream, dst) != before:
                        raise TrialStopped()
            for item in recipe['documents']:
                path, data = Path(item['path']), item['text'].encode('utf-8')
                if not path.is_relative_to(root/'licenses'):
                    raise TrialStopped()
                expected = pins[path]
                if pin(path, data) != expected:
                    raise TrialStopped()
                self.writer(path, data)
            configs = self._layout(paths, recipe['trial_id'])
            recipe['prepared_parent_files'] = configs
            parent_record = root/'licenses/parent-inputs.json'
            data = encoded([*recipe['parent_files'], *configs])
            self.writer(parent_record, data)
            plan['files'].append(pin(parent_record, data))
            paths.validate()
            yield plan

    def _layout(self, paths, identity):
        from app.smoke.budget import RequestBudget
        paths.identity = identity
        RequestBudget.initialize(paths)  # layout only, NOT a TTS/real-LLM grant
        character = dict(character_id='smoke-test', display_name='Smoke Test', first_person='私',
            personality=['テスト'], speaking_style=['簡潔'], relationship='テスト',
            response_rules=['合成テスト入力だけを使用する'], voice_profile_id='smoke-voice')
        configs = [(paths.characters/'smoke-test.json', encoded(character)),
                   (paths.voices/'smoke-voice.json', encoded(dict(voice_profile_id='smoke-voice',
                       revision=1, neutral=dict(reference_audio='reference.wav'))))]
        for path, data in configs:
            self.writer(path, data)
        self.writer(paths.root/paths.MARKER, encoded(dict(format='puella-isolated-smoke-v1', id=identity)))
        return [pin(path, data, role='dependency') for path, data in configs]

    @contextmanager
    def config_scope(self, recipe):
        from app.smoke.tts_entry_assets import retain_items
        with retain_items(recipe['prepared_parent_files'],
                          on_unknown=lambda reason: self.publish('config_custody_' + reason)):
            yield

    @staticmethod
    def validate(plan, now):
        from app.smoke.tts_real_entry import validate_plan
        validate_plan(plan, now=now)

    @contextmanager
    def active_scope(self, plan):
        from app.smoke.tts_entry_assets import retain_items
        with retain_items([source_item(plan)], encoded(plan), require_active=True,
                          on_unknown=lambda reason: self.publish('active_custody_' + reason)):
            yield

    def gui(self,plan):
        if plan.get('version')==6 and plan.get('runtime_contract',{}).get('id') in {
                'personal-local-bounded-runtime-v2', 'personal-local-bounded-runtime-v3', 'personal-local-bounded-runtime-v4', 'personal-local-bounded-runtime-v5'}:
            from app.smoke.tts_bounded_runtime import BoundedRuntimeView
            # Parent qualification shares the original live retained scope.
            # No site-wide search is exposed during preparation or Qt import.
            entered=False
            try:
                current = getattr(self, '_trusted_parent', None)
                if current is None:raise TrialStopped()
                evidence, recheck = current
                factory, launch = fresh_real_factory(encoded(plan))
                self._admit_trusted_parent(plan, launch)
                with BoundedRuntimeView(evidence,recheck,authorized=launch.admitted).installed() as view:
                    view.configure_qt_plugins()
                    entered=True
                    result=run_gui(plan,factory=factory,launch=launch,plugin_guard=view.configure_qt_plugins)
            except Exception:
                if entered:raise  # Existing owner handles uncertainty after GUI entry.
                result=dict(physical=True,succeeded=False)  # No QApplication/product owner allocation.
            return dict(result,runtime_contract=plan['runtime_contract']['id'],
                        dependency_closure='UNKNOWN',windows_loader_context='UNKNOWN')
        return self._gui(plan)

    def _gui(self,plan):
        try:
            factory, launch = fresh_real_factory(encoded(plan))
            if plan.get('version')==6:
                self._admit_trusted_parent(plan,launch)
        except Exception:
            result=dict(physical=True, succeeded=False)  # before Qt allocation
        else:
            result=run_gui(plan, factory=factory, launch=launch)
        if plan.get('version')==6:
            # A successful personal trial is not a dependency-closure proof.
            result=dict(result,runtime_contract=plan['runtime_contract']['id'],
                        dependency_closure='UNKNOWN',windows_loader_context='UNKNOWN')
        return result

    def _admit_trusted_parent(self,plan,launch):
        """Same parent custody, fresh live source, before the first Qt import."""
        from app.smoke.tts_runtime_trust import parent_plan_binding
        current=getattr(self,'_trusted_parent',None)
        if current is None or launch.plan_bytes!=encoded(plan) or not launch.admitted():
            raise TrialStopped()
        evidence,recheck=current
        if (evidence.profile!='parent'
                or parent_plan_binding(json.loads(evidence.plan_bytes))!=parent_plan_binding(plan)):
            raise TrialStopped()
        recheck()
        evidence.check_execution((sys.executable,'-I','-S','-B',*sys.argv),Path.cwd(),dict(os.environ))
        if not launch.admitted():raise TrialStopped()


def coordinate(recipe, bindings):
    """Straight one-shot order, using scoped resources; no resumable state DB.

    Source changes are external operator checkpoints. Confirmations cannot
    enable a sealed launch; every real GUI still requires actual source admission.
    """
    recipe = json.loads(encoded(recipe))
    if 'stage' in recipe:
        phase='runtime_parent_layout' if recipe['stage']=='runtime-parent-layout-v1' else 'runtime_inputs'
        try:
            if phase=='runtime_parent_layout':
                bindings.publish('runtime_parent_layout_started')
                result=bindings.prepare_runtime_layout(recipe)
                bindings.publish('runtime_parent_layout_candidate_saved')
                return dict(status='RUNTIME_PARENT_LAYOUT_CANDIDATE',admission=False,real_tts='NO_GO',
                            preparation_id=result['preparation_id'])
            bindings.publish('runtime_inputs_started')
            result = bindings.prepare_runtime_inputs(recipe)
            bindings.publish('runtime_inputs_candidate_saved')
            from app.smoke.tts_runtime_inputs import safe_success_metrics
            return dict(status='RUNTIME_INPUTS_CANDIDATE', admission=False, real_tts='NO_GO',
                        preparation_id=result['preparation_id'], complete_profiles=False,
                        runtime_input_metrics=safe_success_metrics(result.get('success_metrics')))
        except Exception as error:
            return _stopped(error,phase)
    phase = 'parent_custody'
    plan = recipe['plan']
    gui = dict(physical=True, succeeded=False)
    result = None
    try:
        bindings.publish('parent_custody_started')
        with bindings.parent_scope(recipe):
            phase = 'prepare_assets'
            bindings.publish('prepare_assets_started')
            with bindings.prepare(recipe) as plan:
                phase = 'config_custody'
                bindings.publish('config_custody_started')
                with bindings.config_scope(recipe):
                    phase = 'before_t0'
                    if bindings.confirm('before_t0') is not True:
                        raise TrialStopped()
                    phase = 'publish_window'
                    changes = publish_window(plan, bindings.now(), bindings.writer)
                    bindings.validate(plan, bindings.now())
                    phase = 'review_and_source'
                    bindings.publish('review_ready')
                    # Operator performs independent full review + applies the exact
                    # reviewed source elsewhere. No review_pass bool is authority.
                    if bindings.confirm('before_source_resume') is not True:
                        raise TrialStopped()
                    check_window(plan, bindings.now())
                    if Path(source_item(plan)['path']).read_bytes() != changes['active']:
                        raise TrialStopped()
                    phase = 'gui'
                    with bindings.active_scope(plan):
                        try:
                            gui = bindings.gui(plan)
                        except BaseException:
                            bindings.publish('cleanup_unknown')
                            bindings.hold_unknown()
                            raise
                        if gui.get('physical') is not True:
                            bindings.publish('cleanup_unknown')
                            bindings.hold_unknown()  # same live caller/lease frame
                            raise TrialStopped()
                        bindings.writer(Path(plan['evidence'])/'gui-result.json', encoded(gui))
                    phase = 'reseal'
                    bindings.publish('reseal_ready')
                    if bindings.confirm('after_physical_return') is not True:
                        raise TrialStopped()
                    if Path(source_item(plan)['path']).read_bytes() != changes['resealed']:
                        raise TrialStopped()
                    result = dict(status='SUCCEEDED' if gui.get('succeeded') else 'STOPPED',
                                  physical_return=True, resealed=True)
        # Both fresh directory and every parent/source lease returned first.
        bindings.writer(Path(plan['evidence'])/'product-result.json',
                        encoded(dict(result, launch_return_pending=True)))
        return result
    except Exception as error:
        # No payload, path, exception repr or inferred cleanup success.
        result = dict(_stopped(error, phase), physical_return=False, resealed=False)
        bindings.publish('stopped')
        return result


def save_private_recipe(directory, source, *, bindings_type=NativeBindings, permanent=False):
    """Fixed stdin writer entry; protect even failures before ACL observation."""
    from app.services.fresh_private_directory import _hold_unknown
    result = dict(status='STOPPED')
    sink = open(os.devnull,'wb',buffering=0)
    try:
        with protected_stdio(sink,restore=not permanent):
            try:
                raw = source.read(MAX_RECIPE+1)
                bindings = bindings_type(None,None)
                bindings.save_recipe(Path(directory),raw)
                result = dict(status='RECIPE_SAVED')
            except Exception as error:
                frame=error.__traceback__;line=0
                while frame is not None:
                    if frame.tb_frame.f_globals is globals():line=frame.tb_lineno
                    frame=frame.tb_next
                result = dict(status='STOPPED',error_type=type(error).__name__,source_line=line)
    finally:
        try:sink.close()
        except BaseException:_hold_unknown()
    return dict(result,outer_returned=True)


def launch(directory, confirm, publish, *, bindings_type=NativeBindings, permanent=False):
    """The operator's one frame; bootstrap NUL -> private log -> NUL -> console.

    Existing fresh-directory/strict file/read scopes retain ownership. pop_all
    only transfers that exact scope so its return stays inside private capture.
    No detached thread, alternate AppClose or new execution authority is added.
    """
    from app.services.fresh_private_directory import _hold_unknown
    result = dict(status='STOPPED', outer_returned=False)
    phase = 'launch_directory'
    sink = open(os.devnull, 'wb', buffering=0)
    try:
        with protected_stdio(sink, restore=not permanent):
            try:
                bindings = bindings_type(confirm, publish)
                directory = Path(directory)
                with ExitStack() as bootstrap:
                    bootstrap.enter_context(bindings.launch_directory(directory))
                    phase = 'private_log'
                    with exclusive_stream(directory/'parent-runtime.private.log') as stream:
                        with protected_stdio(stream):
                            with bootstrap.pop_all():
                                phase = 'launch_record'
                                created = bindings.creation_clock().replace(microsecond=0)
                                bindings.launch_created = created
                                bindings.launch_record = encoded(dict(
                                    created_utc=created.strftime('%Y-%m-%dT%H:%M:%SZ'),
                                    retain_until_utc=(created+timedelta(days=30)).strftime('%Y-%m-%dT%H:%M:%SZ'),
                                    automatic_delete_authorized=False))
                                bindings.writer(directory/'launch-created.json', bindings.launch_record)
                                publish('recipe_ready')
                                phase = 'before_recipe'
                                if confirm('before_recipe') is not True:
                                    raise TrialStopped()
                                phase = 'private_recipe'
                                publish('private_recipe_started')
                                with bindings.private_recipe(directory) as recipe:
                                    phase = 'coordinate'
                                    result = coordinate(recipe, bindings)
                                    result = record_input_stop(stream,result)
                                    result = record_input_success(stream,result)
            except Exception as error:
                result = dict(_stopped(error, phase), outer_returned=False)
                publish('stopped_' + phase)
    finally:
        try:
            sink.close()
        except BaseException:
            _hold_unknown()
    # Every release, including log/fresh recipe custody and both stdio scopes,
    # has returned before this public fixed-field witness becomes possible.
    return dict(result, outer_returned=True)
