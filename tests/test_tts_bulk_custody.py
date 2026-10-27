"""Synthetic bytes/Windows HANDLEs only; no SID, ACL, models, GPU or trial."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes as w
import hashlib
import json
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
    items = items_for(tmp_path/'bulk', count)
    monkeypatch.setattr(msvcrt, 'open_osfhandle', lambda *_: pytest.fail('bulk CRT adoption'))
    buffers = []
    create = ctypes.create_string_buffer
    def allocate(size):
        buffers.append(size)
        return create(size)
    monkeypatch.setattr(ctypes, 'create_string_buffer', allocate)
    kernel = paths._kernel32
    live, opened, closed = set(), [0], [0]
    def opening(*args):
        handle = kernel.CreateFileW(*args)
        if handle not in (None, ctypes.c_void_p(-1).value):
            assert handle not in live
            live.add(handle); opened[0] += 1
        return handle
    def closing(handle):
        assert handle in live  # Also detects duplicate close of this exact scope.
        returned = kernel.CloseHandle(handle)
        if returned:
            live.remove(handle); closed[0] += 1
        return returned
    monkeypatch.setattr(paths, '_kernel32', KernelProxy(kernel, CreateFileW=opening, CloseHandle=closing))
    before = handle_count()
    started = time.perf_counter()
    state = dict(entered=0, closed=0)
    original_retain = dependencies._retained
    def progress(**extra):
        (tmp_path/'progress.json').write_text(json.dumps(dict(state, elapsed=time.perf_counter()-started, **extra)))
    @contextmanager
    def observed(*args, **kwargs):
        state['entered'] += 1
        if state['entered'] % 1024 == 0: progress()
        with original_retain(*args, **kwargs) as value: yield value
        state['closed'] += 1
        if state['closed'] % 1024 == 0: progress()
    monkeypatch.setattr(dependencies, '_retained', observed)
    progress()
    with retain_items(items, on_unknown=lambda reason: progress(unknown=reason)):
        admission_seconds = time.perf_counter()-started
        outer = handle_count()
        outer_owned = len(live)
        assert outer_owned >= count
        if count == 16673:
            with retain_items(items[:8290]):
                assert len(live) >= outer_owned + 8290
            assert len(live) == outer_owned
        with pytest.raises(OSError):
            (tmp_path/'bulk/f0.bin').write_bytes(b'forbidden')
        with pytest.raises(OSError):
            (tmp_path/'bulk').rename(tmp_path/'moved')
    elapsed = time.perf_counter()-started
    progress(completed=True)
    record_property('admission_seconds', round(admission_seconds, 6))
    record_property('exact_scope_open_calls', opened[0])
    record_property('exact_scope_close_calls', closed[0])
    assert not live and opened == closed
    assert buffers == [dependencies.READ_BUFFER_SIZE] * (2 if count == 16673 else 1)
    (tmp_path/'bulk/f0.bin').write_bytes(b'after-known-return')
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
