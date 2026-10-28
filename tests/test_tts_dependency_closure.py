"""Synthetic evidence and intercepted guard events; no runtime/model import."""
import hashlib
import importlib.util
from datetime import datetime, timezone
import os
from pathlib import Path
import sys

import pytest

from app.smoke import tts_real_entry
from app.smoke.tts_entry_policy import ProductReadPolicy
from tts_candidate_fixture import candidate, synthetic_bytes


NOW = datetime(2020, 1, 1, 0, 30, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def synthetic_catalogue(monkeypatch):
    from dataclasses import replace
    from app.smoke import tts_entry_assets
    from app.smoke.stage_b_assets import PUBLIC_ASSETS
    monkeypatch.setattr(tts_entry_assets, 'PUBLIC_ASSETS', tuple(
        replace(a, size=len(synthetic_bytes(a)), sha256=hashlib.sha256(synthetic_bytes(a)).hexdigest())
        for a in PUBLIC_ASSETS))


@pytest.fixture
def product_guard(tmp_path, monkeypatch):
    from app.smoke.stage_b_child import install_guard
    from app.smoke.stage_b_diagnostics import GuardRefusal
    plan = candidate(tmp_path)
    native = Path(plan['root'])/'runtime/extension.pyd'
    native.parent.mkdir()
    native.write_bytes(b'synthetic PE placeholder, never loaded')
    plan['files'].append(dict(path=str(native), role='dll', kind='raw',
        size=native.stat().st_size, sha256=hashlib.sha256(native.read_bytes()).hexdigest()))
    hooks = []
    monkeypatch.setattr(sys, 'meta_path', list(sys.meta_path))
    monkeypatch.setattr(sys, 'addaudithook', hooks.append)
    monkeypatch.setattr(importlib.util, 'find_spec', importlib.util.find_spec)
    for name in list(sys.modules):
        if name == 'openai' or name.startswith('openai.'):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(ProductReadPolicy, 'authorized', lambda self: True)
    install_guard(Path(plan['root']), [Path(plan['root'])], real=True,
                  product_policy=ProductReadPolicy(tts_real_entry.canonical(plan)))
    return plan, native, hooks[0], GuardRefusal


@pytest.mark.parametrize('target', ['unlisted.dll', 'bare', 'none', 'scratch'])
def test_product_guard_refuses_unpinned_native_load_before_loader(product_guard, target):
    plan, native, audit, refused = product_guard
    value = {'unlisted.dll': str(native.with_name('unlisted.dll')), 'bare': 'kernel32.dll',
             'none': None, 'scratch': str(Path(plan['root'])/'cache/numba/derived.dll')}[target]
    with pytest.raises(refused):
        audit('ctypes.dlopen', (value,))


def test_product_guard_checks_resolved_extension_origin_and_accepts_pinned_input(product_guard):
    plan, native, audit, refused = product_guard
    audit('ctypes.dlopen', (str(native),))
    audit('import', ('synthetic_extension', str(native), None, None, None))
    # CPython's second import audit event contains the extension filename;
    # loading a .pyd need not emit the Python-level open event.
    with pytest.raises(refused):
        audit('import', ('synthetic_extension', str(native.with_name('foreign.pyd')), None, None, None))
    audit('import', ('synthetic_lazy_module', None, None, None, None))


def test_product_dll_search_cannot_expand_beyond_declared_dll_parents(product_guard):
    plan, native, audit, refused = product_guard
    audit('os.add_dll_directory', (str(native.parent),))
    with pytest.raises(refused):
        audit('os.add_dll_directory', (str(native.parent/'unlisted'),))


def test_exact_data_stub_and_metadata_reads_reject_missing_pins(product_guard):
    plan, native, audit, refused = product_guard
    for name in ('package/__init__.pyi', 'package/data.bin', 'package-1.dist-info/METADATA'):
        with pytest.raises(refused):
            audit('open', (str(native.parent/name), 'r', os.O_RDONLY))


def test_physical_validation_serializes_full_plan_once_per_scan(tmp_path, monkeypatch):
    plan = candidate(tmp_path)
    from app.smoke import tts_entry_assets
    original = tts_real_entry.canonical
    full = []
    def counted(value):
        if value is plan:
            full.append(True)
        return original(value)
    seen = []
    check = tts_entry_assets.check_item
    def checked(path, item, pin_bytes, **kwargs):
        seen.append(pin_bytes)
        return check(path, item, pin_bytes, **kwargs)
    monkeypatch.setattr(tts_real_entry, 'canonical', counted)
    monkeypatch.setattr(tts_entry_assets, 'check_item', checked)
    tts_real_entry._validate_plan(plan, now=NOW, verify_files=True)
    assert len(full) == 1
    assert len(seen) == len(plan['files'])
    assert all(value is seen[0] for value in seen)
    # Reusing immutable bytes is not a cached physical validation.
    Path(plan['files'][0]['path']).write_bytes(b'changed')
    with pytest.raises(ValueError):
        tts_real_entry._validate_plan(plan, now=NOW, verify_files=True)
