"""Fixed asset layout and retained read custody, not asset acquisition/authority.

No model/dependency imports or SID/ACL calls. The entry's existing frame owns
the scope until LocalWorker returns; the native tree owner covers that return.
"""
from contextlib import contextmanager, ExitStack
import hashlib
from pathlib import Path

from app.smoke.stage_b_assets import PUBLIC_ASSETS


def asset_inventory(plan, *, inspect=True, cancelled=lambda:False):
    """No global cache/implicit revision/Sony fallback or optional ref assets."""
    root = Path(plan['root'])
    hub = root / 'cache/hf/hub'
    expected = {hub / asset.relative: asset.role for asset in PUBLIC_ASSETS}
    refs = {hub / asset.relative.parts[0] / 'refs/main': asset.revision for asset in PUBLIC_ASSETS}
    expected.update({path: 'hub_ref' for path in refs})
    sony = root / 'Models/44_1_khz/73999_iteration'
    expected.update({sony / name: 'sony' for name in ('enc_c.ckpt', 'dec_c.ckpt', 'dec_m_0.ckpt', 'hparams.yaml')})
    expected[root / 'assets/reference.wav'] = 'reference'
    actual = {Path(item['path']): item['role'] for item in plan['files']
              if item['role'] in {'base', 'codec', 'tokenizer', 'hub_ref', 'sony', 'reference'}}
    if actual != expected:
        raise ValueError('fixed asset closure mismatch')
    pins = {Path(item['path']): item for item in plan['files']}
    for asset in PUBLIC_ASSETS:
        item = pins[hub / asset.relative]
        if (item['size'], item['sha256']) != (asset.size, asset.sha256):
            raise ValueError('public asset catalogue mismatch')
    for item in plan['files']:
        path = Path(item['path'])
        if any(path.is_relative_to(directory) for directory in (hub, root / 'Models', root / 'assets')):
            if expected.get(path) != item['role']:
                raise ValueError('asset path role mismatch')
        if path.is_relative_to(root / 'licenses') and item['role'] != 'notice':
            raise ValueError('notice path role mismatch')
        if item['role'] == 'notice' and not path.is_relative_to(root / 'licenses'):
            raise ValueError('dedicated notice required')
    if not inspect:
        return frozenset(expected)
    for path, revision in refs.items():
        if cancelled():raise ValueError('verification cancelled')
        # refs are pinned too; binding is semantic, not merely an arbitrary hash.
        if path.read_bytes() != revision.encode('ascii'):
            raise ValueError('offline revision binding mismatch')
    from app.smoke.paths import check_path
    for directory in (root / name for name in ('cache/hf/hub', 'Models', 'assets', 'licenses')):
        wanted = {Path(item['path']) for item in plan['files'] if Path(item['path']).is_relative_to(directory)}
        found = set()
        for path in directory.rglob('*'):
            if cancelled():raise ValueError('verification cancelled')
            check_path(path)
            if path.is_file():
                found.add(path)
        if found != wanted:
            raise ValueError('dedicated asset inventory mismatch')
    return frozenset(expected)


def check_pin_stream(path, size, digest):
    value = hashlib.sha256()
    count = 0
    with path.open('rb') as file:
        for block in iter(lambda: file.read(4 * 1024 * 1024), b''):
            count += len(block)
            value.update(block)
    if count != size or value.hexdigest() != digest:
        raise ValueError('candidate file changed')


def check_item(path, item, pin_bytes, *, file=None, cancelled=lambda:False, require_active=False):
    """Hash retained bytes; special source slot is value-bound, never omitted."""
    if cancelled():raise ValueError('verification cancelled')
    with ExitStack() as stack:
        if file is None:file=stack.enter_context(path.open('rb'))
        value=hashlib.sha256();count=0
        if item['kind']=='seal':
            from app.smoke.tts_source_pin import normalized_source
            # Exact canonical literal + normalized body bound the maximum size.
            data=file.read(item['size']+len(repr(pin_bytes).encode('ascii'))+1)
            data=normalized_source(data,pin_bytes,require_active=require_active)
            value.update(data);count=len(data)
        else:
            while True:
                if cancelled():raise ValueError('verification cancelled')
                block=file.read(4*1024*1024)
                if not block:break
                count+=len(block);value.update(block)
        if cancelled():raise ValueError('verification cancelled')
        if count!=item['size'] or value.hexdigest()!=item['sha256']:
            raise ValueError('retained asset pin changed')


@contextmanager
def retain_inventory(plan, *, cancelled=lambda:False, require_active=False, inspect=None, snapshots=None):
    """Existing native pin primitives, held through worker/dependency teardown.

    Actual calls require the sealed production entry. Synthetic Windows tests
    use only temporary fixture files. Unknown release keeps this exact frame
    alive via the existing fail-closed primitive, never retries close/start.
    """
    import ctypes
    from app.smoke.paths import _kernel32, check_path
    from app.smoke.tts_source_pin import lexical_path
    from app.smoke.stage_b_dependencies import dependency_path, _opened, _snapshot
    from app.services.fresh_private_directory import _facts, _close, _hold_unknown
    from app.smoke.tts_real_entry import canonical
    pin_bytes=canonical(plan)
    # The plan cannot hash itself. Exact source-owned canonical bytes are the
    # independent expected value; hold this control file just like other inputs.
    items=[*plan['files'],dict(role='plan',kind='raw',path=plan['pin'],
                              size=len(pin_bytes),sha256=hashlib.sha256(pin_bytes).hexdigest())]
    # GUI used to physically validate these directories synchronously. Move the
    # whole check, not only inventory ancestors, into this retained creator scope.
    import os
    launch_dirs=[Path(plan[k]) for k in ('root','evidence','cwd','repo','upstream','site_packages')]
    launch_dirs.extend(Path(plan['environment'][k]) for k in
                       ('HOME','USERPROFILE','TEMP','TMP','HF_HOME','TORCH_HOME','NUMBA_CACHE_DIR','SystemRoot','WINDIR'))
    launch_dirs.extend(Path(p) for p in plan['environment']['PATH'].split(os.pathsep))
    os_dirs={Path(plan['environment'][k]) for k in ('SystemRoot','WINDIR')}
    with retain_items(items, pin_bytes, directories=launch_dirs, os_dirs=os_dirs,
                      cancelled=cancelled, require_active=require_active, inspect=inspect, snapshots=snapshots) as recheck:
        yield recheck


@contextmanager
def retain_items(items, pin_bytes=b'', *, directories=(), os_dirs=(),
                 cancelled=lambda:False, require_active=False, on_unknown=None, inspect=None, snapshots=None):
    """Same native custody primitive for parent inputs, without child DLL paths.

    This is a read lease, never launch authority. The caller frame retains every
    handle, including UNKNOWN releases, just as the worker inventory does.
    """
    import ctypes
    from app.smoke.paths import _kernel32, check_path
    from app.smoke.tts_source_pin import lexical_path
    from app.smoke.stage_b_dependencies import _retained, _snapshot, READ_BUFFER_SIZE
    from app.services.fresh_private_directory import _facts, _close, _hold_reported
    # Check every lexical name, then bind every ancestor top-down below. The
    # held ancestor _facts + exact leaf _snapshot supply the physical checks;
    # repeating an unretained full ancestor walk twice per file adds no lease.
    paths = [lexical_path(item['path']) for item in items]
    launch_dirs = list(directories)
    for path in launch_dirs:
        if cancelled():raise ValueError('verification cancelled')
        # OS metadata may be C:\Windows. Dedicated roots retain depth >= 3;
        # do not weaken the shared SmokePaths guard for trial/file paths.
        lexical_path(path,min_parts=2 if path in os_dirs else 3)
        check_path(path)
    parents = sorted({p for path in paths for p in path.parents}
                     | {p for path in launch_dirs for p in (path,*path.parents)}, key=lambda p: (len(p.parts), str(p)))
    with ExitStack() as stack:
        # One bounded work buffer per scope, not one buffer/file/CRT fd per pin.
        buffer = ctypes.create_string_buffer(READ_BUFFER_SIZE)
        directories = []
        for path in parents:
            if cancelled():raise ValueError('verification cancelled')
            try:
                # FILE_LIST_DIRECTORY | READ_ATTRIBUTES: attribute-only opens
                # do not participate in Windows share-access/delete exclusion.
                handle = _kernel32.CreateFileW(str(path), 0x81, 3, None, 3, 0x02200000, None)
            except BaseException:
                _hold_reported(on_unknown, 'directory_open_unknown')
            if handle in (None, ctypes.c_void_p(-1).value):
                raise OSError('asset ancestor lock unavailable')
            if on_unknown is None:
                stack.callback(_close, _kernel32, handle)
            else:
                stack.callback(_close, _kernel32, handle,
                               on_unknown=lambda _: on_unknown('directory_close_unknown'))
            directories.append((handle, path, _facts(_kernel32, handle, path)))
        retained = []
        for item, path in zip(items, paths):
            if cancelled():raise ValueError('verification cancelled')
            handle, file = stack.enter_context(_retained(path, buffer, cancelled=cancelled,
                                                        on_unknown=on_unknown))
            before = _snapshot(handle, file, path)
            # Trial assets never share another name; read-only runtime deps may.
            if item['role'] in {'base', 'codec', 'tokenizer', 'hub_ref', 'sony', 'reference', 'notice', 'plan'} and before[4] != 1:
                raise ValueError('trial asset hardlink refused')
            check_item(path,item,pin_bytes,file=file,cancelled=cancelled,require_active=require_active)
            if _snapshot(handle, file, path) != before:
                raise ValueError('asset changed during retention')
            retained.append((handle, file, path, before))
        import threading
        creator = threading.get_ident()
        active = True
        inspecting = False
        by_path = {path: (handle, file, before) for handle, file, path, before in retained}
        def read_at(path, offset, size):
            # Only this synchronous inspection may borrow the already hashed
            # HANDLE. Not usable after callback, on another thread or generation.
            if not active or not inspecting or threading.get_ident() != creator:
                raise ValueError('retained inspection is not current on its creator')
            if cancelled():raise ValueError('verification cancelled')
            path = lexical_path(path)
            handle, file, before = by_path[path]
            if (type(offset) is not int or type(size) is not int or offset < 0
                    or not 0 <= size <= 32 * 1024 * 1024 or offset + size > before[2]):
                raise ValueError('retained inspection range refused')
            if _snapshot(handle, file, path) != before:
                raise ValueError('retained asset identity changed')
            data = file.read_at(offset, size)
            if len(data) != size or _snapshot(handle, file, path) != before:
                raise ValueError('retained inspection changed/short read')
            return data
        def recheck():
            # Borrowed evidence only: no handle ownership transfer or reopen.
            if not active or threading.get_ident() != creator:
                raise ValueError('retained scope is not current on its creator')
            for handle, file, path, before in retained:
                if cancelled():raise ValueError('verification cancelled')
                if _snapshot(handle, file, path) != before:
                    raise ValueError('retained asset identity changed')
            for handle, path, before in directories:
                if cancelled():raise ValueError('verification cancelled')
                if _facts(_kernel32, handle, path) != before:
                    raise ValueError('retained ancestor identity changed')
        try:
            if snapshots is not None:
                # Immutable facts only, no HANDLE/callable/ownership export.
                # Caller must remain in this SAME creator scope to use them.
                snapshots(tuple((path, before) for _, _, path, before in retained))
                recheck()
            if inspect is not None:
                inspecting = True
                try:
                    inspect(read_at)
                finally:
                    inspecting = False
                recheck()
            yield recheck
        finally:
            active = False
            for handle, file, path, before in retained:
                if _snapshot(handle, file, path) != before:
                    raise ValueError('retained asset identity changed')
            for handle, path, before in directories:
                if _facts(_kernel32, handle, path) != before:
                    raise ValueError('retained ancestor identity changed')
