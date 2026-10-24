"""Scoped initialization hooks with synthetic privacy and isolated files only."""
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import emergency_files
from app.smoke import live_execution as live, scoped_activation as scoped
from app.smoke.responses_transport import ResponsesTransportError
from synthetic_windows_privacy import privacy_for_root
from test_credential_enrollment_wiring import mock_scope
from test_live_scoped_activation import source_policy


def fixture(tmp_path,monkeypatch):
    _,scope=mock_scope()
    scope=replace(scope,root=str(tmp_path/'fresh'))
    source_policy(monkeypatch,scope,('initialize',))
    paths=live.PreparedRealTrialPaths(scope.root,trial_id=scope.trial_id,
        model=scope.wire.model,max_output_tokens=scope.wire.max_output_tokens,scope=scope)
    a=live.PreparedRealAuthority(paths);a.directory=tmp_path/'synthetic-authority-trial'
    monkeypatch.setattr(paths,'authority',lambda:a)
    monkeypatch.setattr(emergency_files,'WindowsPrivacy',privacy_for_root(tmp_path))
    return paths,a


def test_formal_hooks_exclusively_create_both_paths_inside_same_custody(tmp_path,monkeypatch):
    paths,a=fixture(tmp_path,monkeypatch)
    assert not paths.root.exists() and not a.directory.exists()
    with paths._initialization_directories():
        a._create_directory()
        paths._create_root()
        assert paths.root.is_dir() and a.directory.is_dir() and paths._private_creation is not None
        with pytest.raises(ResponsesTransportError):
            with paths._initialization_directories():pytest.fail('reentry')
    assert paths._private_creation is None
    with pytest.raises(ResponsesTransportError):
        paths._create_root()  # No directory creation outside formal custody.


def test_existing_root_refused_before_native_privacy_or_mutation(tmp_path,monkeypatch):
    paths,_=fixture(tmp_path,monkeypatch)
    paths.root.mkdir();marker=paths.root/'existing';marker.write_bytes(b'preserved')
    constructor=Mock(side_effect=AssertionError('no native observation'))
    monkeypatch.setattr(emergency_files,'WindowsPrivacy',constructor)
    with pytest.raises(ResponsesTransportError):
        with paths._initialization_directories():pytest.fail('adoption')
    constructor.assert_not_called();assert marker.read_bytes()==b'preserved'


def test_existing_authority_directory_never_adopted_or_repaired(tmp_path,monkeypatch):
    paths,a=fixture(tmp_path,monkeypatch)
    a.directory.mkdir();marker=a.directory/'existing';marker.write_bytes(b'preserved')
    with pytest.raises(FileExistsError):
        with paths._initialization_directories():a._create_directory()
    assert marker.read_bytes()==b'preserved' and not paths.root.exists()


def test_partial_creation_or_unknown_acl_keeps_root_and_refuses_reentry(tmp_path,monkeypatch):
    paths,_=fixture(tmp_path,monkeypatch)
    base=privacy_for_root(tmp_path)
    class Failed(base):
        @contextmanager
        def fresh_directory(self,path):
            with super().fresh_directory(path):
                raise OSError('synthetic ACL readback unknown')
                yield  # pragma: no cover
    monkeypatch.setattr(emergency_files,'WindowsPrivacy',Failed)
    with pytest.raises(OSError):
        with paths._initialization_directories():paths._create_root()
    assert paths.root.exists() and list(paths.root.iterdir())==[]
    with pytest.raises(ResponsesTransportError):
        with paths._initialization_directories():pytest.fail('partial root adopted')


def test_closed_source_refuses_before_privacy_and_fresh_creation(tmp_path,monkeypatch):
    paths,_=fixture(tmp_path,monkeypatch)
    monkeypatch.setattr(scoped,'_APPROVED_OPERATIONS',frozenset())
    constructor=Mock(side_effect=AssertionError('sealed before native'))
    monkeypatch.setattr(emergency_files,'WindowsPrivacy',constructor)
    with pytest.raises(ResponsesTransportError):
        with paths._initialization_directories():pytest.fail('unsealed')
    constructor.assert_not_called();assert not paths.root.exists()


def test_synthetic_user_mismatch_and_other_destination_refused(tmp_path,monkeypatch):
    paths,_=fixture(tmp_path,monkeypatch)
    monkeypatch.setattr(emergency_files,'WindowsPrivacy',lambda **_:SimpleNamespace(sid='S-1-5-21-9'))
    with pytest.raises(ResponsesTransportError):
        with paths._initialization_directories():pytest.fail('user mismatch')
    monkeypatch.setattr(emergency_files,'WindowsPrivacy',privacy_for_root(tmp_path))
    with paths._initialization_directories():
        with pytest.raises(ResponsesTransportError):paths._create_private_directory(tmp_path/'other')
    assert not (tmp_path/'other').exists()
