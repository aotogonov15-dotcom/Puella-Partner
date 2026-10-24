"""Native calls use in-memory models only; no SID/ACL/kernel security IO."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import ctypes as c

import pytest

from app.services import fresh_private_directory as fresh
from app.services.emergency_files import check_private_dacl


SID = 'S-1-5-21-100-200-300-1001'


class NativeModel:
    def __init__(self, monkeypatch, fault=None):
        self.fault, self.entries, self.events, self.buffers = fault, {}, [], []
        self.created, self.closed, self.freed = [], [], []
        self.k = SimpleNamespace(**{name: Mock(side_effect=fn) for name, fn in {
            'CreateFileW': self.open, 'GetFileInformationByHandleEx': self.info,
            'GetFinalPathNameByHandleW': self.name, 'CloseHandle': self.close,
            'LocalFree': self.free}.items()})
        self.a = SimpleNamespace(**{name: Mock(side_effect=fn) for name, fn in {
            'ConvertStringSecurityDescriptorToSecurityDescriptorW': self.descriptor,
            'GetSecurityInfo': self.security, 'ConvertSecurityDescriptorToStringSecurityDescriptorW': self.sddl}.items()})
        self.nt = SimpleNamespace(NtCreateFile=Mock(side_effect=self.create))
        self.loader = Mock(return_value=self.nt)
        monkeypatch.setattr(fresh.c, 'WinDLL', self.loader)
        self.privacy = SimpleNamespace(k=self.k, a=self.a, sid=SID, check=Mock(side_effect=self.check))

    def add(self, path):
        handle = len(self.entries) + 100
        self.entries[handle] = Path(path)
        return handle

    def open(self, path, access, share, sa, disposition, flags, template):
        assert share == 3 and disposition == 3 and flags == 0x02200000
        assert access == 0x20081 and sa is None and template is None
        if self.fault == 'parent-open':
            return c.c_void_p(-1).value
        self.events.append('parent-open')
        return self.add(str(path)[4:])

    def info(self, handle, kind, output, size):
        assert handle.value in self.entries and handle.value not in self.closed
        if self.fault == 'identity-read':
            return False
        if kind == 9:
            output._obj.attributes = 0x410 if self.fault == 'reparse' else 0x10
        elif kind == 18:
            output._obj.volume = 7
            output._obj.identifier[0] = handle.value
            if (self.fault == 'identity-change' or
                    self.fault == 'parent-change' and handle.value not in self.created) and 'body' in self.events:
                output._obj.identifier[0] += 1
        else:
            assert kind == 1
            output._obj.links = 2 if self.fault == 'multiple-links' else 1
            output._obj.delete_pending = self.fault == 'delete-pending'
            output._obj.directory = self.fault != 'not-directory'
        return True

    def name(self, handle, buffer, size, flags):
        path = self.entries[handle.value]
        if self.fault == 'path-substitution' and self.created:
            path = Path('C:/different')
        buffer.value = '\\\\?\\' + str(path)
        return len(buffer.value)

    def descriptor(self, text, revision, output, size):
        assert text == f'D:P(A;OICI;FA;;;{SID})(A;OICI;FA;;;SY)'
        assert revision == 1
        output._obj.value = 900
        self.events.append('descriptor-private')
        return self.fault != 'descriptor'

    def create(self, output, access, attributes, status, allocation, flags, share, disposition, options, ea, length):
        a = attributes._obj
        assert a.RootDirectory in self.entries and a.Attributes == 0x40
        assert a.SecurityDescriptor == 900 and access == 0x120081
        assert disposition == 2 and options == 0x00204021 and share == 3
        assert flags == 0x10 and allocation is None and ea is None and length == 0
        assert 'descriptor-private' in self.events
        if self.fault == 'collision':
            return -1073741771  # STATUS_OBJECT_NAME_COLLISION, never open-if.
        if self.fault == 'creation-return-loss-unpublished':
            raise KeyboardInterrupt('synthetic return loss before handle handoff')
        handle = self.add(self.entries[a.RootDirectory] / a.ObjectName.contents.Buffer)
        output._obj.value = handle
        self.created.append(handle)
        self.events.append('atomic-create-with-private-descriptor')
        if self.fault == 'creation-return-loss':
            raise OSError('synthetic return loss after output handle')
        status._obj.Information = 1 if self.fault == 'unknown-disposition' else 2
        if self.fault == 'status-block':
            status._obj.StatusOrPointer = 1
        return 259 if self.fault == 'pending' else 0

    def security(self, handle, object_type, fields, owner, group, dacl, sacl, output):
        assert handle.value in self.created
        assert (object_type, fields) == (1, 4)
        output._obj.value = 901
        self.events.append('handle-acl-read')
        return 1 if self.fault == 'acl-read' else 0

    def sddl(self, descriptor, revision, fields, output, size):
        text = f'D:P(A;OICI;FA;;;{SID})(A;OICI;FA;;;SY)'
        if self.fault == 'broad-acl':
            text += '(A;OICI;FA;;;WD)'
        value = c.create_unicode_buffer(text)
        self.buffers.append(value)
        output._obj.value = c.cast(value, c.c_wchar_p).value
        return self.fault != 'acl-string'

    def check(self, path, *, directory):
        assert directory and self.created and 'handle-acl-read' in self.events
        self.events.append('path-acl-verified')
        if self.fault == 'path-acl':
            raise OSError('synthetic DACL mismatch')

    def free(self, pointer):
        self.freed.append(pointer)
        return None

    def close(self, handle):
        assert handle.value not in self.closed
        self.closed.append(handle.value)
        return self.fault != 'close-unknown'


def test_atomic_private_creation_checks_before_use_and_retains_all_handles(monkeypatch):
    m = NativeModel(monkeypatch)
    path = Path('C:/synthetic/parent/fresh')
    with fresh.fresh_directory(m.privacy, path) as created:
        assert created == path and not m.closed
        assert m.events.index('atomic-create-with-private-descriptor') < m.events.index('handle-acl-read')
        m.events.append('body')
    assert m.closed == list(reversed(m.entries))
    # Named path ACL queries have separate LocalFree custody and are redundant
    # with the locked handle facts/ACL checks. They must not enter this path.
    m.privacy.check.assert_not_called()
    assert m.events.count('handle-acl-read') == 2 and m.nt.NtCreateFile.call_count == 1
    m.loader.assert_called_once_with('ntdll.dll', use_last_error=True, winmode=0x800)


@pytest.mark.parametrize('fault', ['parent-open','identity-read','reparse','descriptor','collision',
    'unknown-disposition','status-block','acl-read','acl-string','broad-acl',
    'path-substitution','multiple-links','delete-pending','not-directory'])
def test_failure_or_creation_race_never_enters_body_or_repairs(monkeypatch, fault):
    m = NativeModel(monkeypatch, fault)
    with pytest.raises(OSError):
        with fresh.fresh_directory(m.privacy, Path('C:/synthetic/fresh')):
            pytest.fail('must refuse before data writes')
    assert m.closed == list(reversed(m.entries))
    assert m.nt.NtCreateFile.call_count <= 1
    assert not hasattr(m.a, 'SetSecurityInfo') and not hasattr(m.k, 'CreateDirectoryW')


@pytest.mark.parametrize('fault', ['identity-change', 'parent-change'])
def test_identity_change_during_initialization_refuses_success(monkeypatch, fault):
    m = NativeModel(monkeypatch, fault)
    with pytest.raises(OSError):
        with fresh.fresh_directory(m.privacy, Path('C:/synthetic/fresh')):
            m.events.append('body')
    assert m.closed == list(reversed(m.entries))


@pytest.mark.parametrize('path', ['relative', 'C:/', 'C:/parent/../fresh', 'C:/parent/fresh.',
    'C:/parent/fresh ', 'C:/parent/fresh:stream', '//server/share/fresh'])
def test_noncanonical_paths_refuse_before_native_loading(monkeypatch, path):
    m = NativeModel(monkeypatch)
    with pytest.raises(OSError):
        with fresh.fresh_directory(m.privacy, path):
            pytest.fail('invalid path accepted')
    m.loader.assert_not_called()
    assert not m.entries


def test_unknown_handle_close_retains_frame_without_second_close(monkeypatch):
    m = NativeModel(monkeypatch, 'close-unknown')
    class TestEscape(BaseException):
        pass
    def hold():
        # Production waits indefinitely. Only our fake handles escape the test.
        assert len(m.closed) == 1 and len(m.entries) > 1
        raise TestEscape()
    monkeypatch.setattr(fresh, '_hold_unknown', hold)
    with pytest.raises(TestEscape):
        with fresh.fresh_directory(m.privacy, Path('C:/synthetic/fresh')):
            pass
    assert len(m.closed) == 1


@pytest.mark.parametrize('fault', ['creation-return-loss', 'creation-return-loss-unpublished'])
def test_creation_return_loss_retains_buffers_descriptor_and_every_handle(monkeypatch, fault):
    m = NativeModel(monkeypatch, fault)
    class TestEscape(BaseException):pass
    def hold():
        # Before any unwind or cleanup, including the output-handle adoption
        # finally. Unpublished results must not cause parent/input release.
        assert not m.closed and not m.freed and not m.privacy.check.called
        assert ('atomic-create-with-private-descriptor' in m.events) == (fault == 'creation-return-loss')
        raise TestEscape()
    monkeypatch.setattr(fresh, '_hold_unknown', hold)
    with pytest.raises(TestEscape):
        with fresh.fresh_directory(m.privacy, Path('C:/synthetic/fresh')):
            pytest.fail('return loss used')
    assert m.nt.NtCreateFile.call_count == 1


@pytest.mark.parametrize('phase', ['before-use', 'after-use'])
@pytest.mark.parametrize('failure', ['return', 'exception'])
def test_handle_acl_free_unknown_retains_custody_without_path_query(monkeypatch, phase, failure):
    m = NativeModel(monkeypatch)
    class TestEscape(BaseException):pass
    failed = []
    def free(pointer):
        if pointer.value == 901 and ('body' in m.events) == (phase == 'after-use'):
            failed.append(pointer.value)
            if failure == 'exception':raise OSError('synthetic release return loss')
            return 901
        return m.free(pointer)
    m.k.LocalFree.side_effect = free
    def hold():
        assert failed == [901] and not m.closed
        assert ('body' in m.events) == (phase == 'after-use')
        m.privacy.check.assert_not_called()
        raise TestEscape()
    monkeypatch.setattr(fresh, '_hold_unknown', hold)
    with pytest.raises(TestEscape):
        with fresh.fresh_directory(m.privacy, Path('C:/synthetic/fresh')):
            m.events.append('body')
    assert failed == [901]


def test_unexpected_pending_create_retains_every_handle_without_use_or_retry(monkeypatch):
    m=NativeModel(monkeypatch,'pending')
    class TestEscape(BaseException):pass
    def hold():
        assert m.created and not m.closed and not m.privacy.check.called
        raise TestEscape()
    monkeypatch.setattr(fresh,'_hold_unknown',hold)
    with pytest.raises(TestEscape):
        with fresh.fresh_directory(m.privacy,Path('C:/synthetic/fresh')):
            pytest.fail('pending operation used')
    assert m.nt.NtCreateFile.call_count==1


@pytest.mark.parametrize('failure',['return','exception'])
def test_descriptor_release_unknown_has_no_second_free(monkeypatch,failure):
    class TestEscape(BaseException):pass
    kernel=SimpleNamespace(LocalFree=Mock(return_value=900))
    if failure=='exception':kernel.LocalFree.side_effect=OSError('synthetic return loss')
    monkeypatch.setattr(fresh,'_hold_unknown',lambda:(_ for _ in ()).throw(TestEscape()))
    with pytest.raises(TestEscape):fresh._free(kernel,c.c_void_p(900))
    assert kernel.LocalFree.call_count==1


@pytest.mark.parametrize('text', [f'D:AI(A;OICIID;FA;;;{SID})(A;OICIID;FA;;;SY)',
    f'D:P(A;OICI;FA;;;{SID})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)',
    f'D:P(A;OICI;FR;;;{SID})(A;OICI;FA;;;SY)'])
def test_inheritance_broad_access_or_partial_rights_cannot_replace_private_contract(text):
    with pytest.raises(OSError):
        check_private_dacl(SID, text, directory=True)
